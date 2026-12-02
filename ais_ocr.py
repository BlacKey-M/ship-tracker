# -*- coding: utf-8 -*-
"""离线识别船讯网等 AIS 信息截图中的经纬度与航速。"""
from __future__ import annotations

import math
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional, Union

# 纬度/经度：度、分、半球。容忍 OCR 把 ° 认成 o/O/0/º/度/- 以及多余空格。
_COORD_RE = re.compile(
    r"(?P<deg>\d{1,3})\s*"
    r"(?:°|º|˚|度|[oO]|-(?=\d)|0(?=\s*\d{1,2}(?:[.,]\d+)?\s*[NSEW北南东西nsew]))\s*"
    r"(?P<minute>\d{1,2})\s*(?:[.,]\s*(?P<frac>\d+))?\s*"
    r"[′'’`\"]?\s*"
    r"(?P<hemi>[NSEW北南东西nsew])",
    re.UNICODE,
)

# 无度数符号、用空格或减号分隔度与分
_COORD_SPACE_RE = re.compile(
    r"(?P<deg>\d{1,3})\s*[-\s]\s*(?P<minute>\d{1,2})\s*(?:[.,]\s*(?P<frac>\d+))?\s*"
    r"[′'’`\"]?\s*(?P<hemi>[NSEW北南东西nsew])",
    re.UNICODE,
)

_SPEED_INLINE_RE = re.compile(
    r"(?:航\s*速|SOG)[^\d]{0,16}(?P<spd>\d+(?:\.\d+)?)(?![\d.])(?!\s*[°º˚度])",
    re.IGNORECASE,
)

_FULLWIDTH = str.maketrans(
    "０１２３４５６７８９ＮＳＥＷｎｓｅｗ。．Ｏｏ－—（）∶",
    "0123456789NSEWnsew..Oo--():",
)

_ENGINE = None
_ENGINE_LOCK = threading.Lock()
_ENGINE_ERROR: Optional[str] = None


@dataclass
class OcrFix:
    lat: Optional[float] = None
    lon: Optional[float] = None
    speed: Optional[float] = None
    name: Optional[str] = None
    mmsi: Optional[str] = None
    heading: Optional[float] = None
    raw_texts: list[str] = field(default_factory=list)
    error: Optional[str] = None

    @property
    def lat_text(self) -> Optional[str]:
        return _format_dm(self.lat, "lat") if self.lat is not None else None

    @property
    def lon_text(self) -> Optional[str]:
        return _format_dm(self.lon, "lon") if self.lon is not None else None

    def ok(self) -> bool:
        return self.lat is not None and self.lon is not None


def _format_dm(val: float, kind: str) -> str:
    hemi = ("N" if val >= 0 else "S") if kind == "lat" else ("E" if val >= 0 else "W")
    av = abs(val)
    deg = int(math.floor(av + 1e-12))
    minutes = (av - deg) * 60.0
    if minutes >= 59.9995:
        deg += 1
        minutes = 0.0
    return f"{deg}°{minutes:.3f}{hemi}"


def _norm_text(s: str) -> str:
    s = (s or "").translate(_FULLWIDTH)
    s = s.replace("º", "°").replace("˚", "°").replace("deg", "°")
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _hemi_kind(hemi: str) -> Optional[str]:
    h = hemi.upper()
    if h in ("N", "S", "北", "南"):
        return "lat"
    if h in ("E", "W", "东", "西"):
        return "lon"
    return None


def _hemi_sign(hemi: str) -> int:
    return -1 if hemi.upper() in ("S", "W", "南", "西") else 1


def _hemi_letter(hemi: str, kind: str) -> str:
    h = hemi.upper()
    mapping = {"北": "N", "南": "S", "东": "E", "西": "W"}
    if h in mapping:
        return mapping[h]
    if kind == "lat":
        return "N" if h in ("N",) else "S"
    return "E" if h in ("E",) else "W"


def _match_to_val(m: re.Match) -> tuple[float, str, str]:
    deg = int(m.group("deg"))
    minute = int(m.group("minute"))
    frac = m.group("frac") or "0"
    minutes = float(f"{minute}.{frac}")
    hemi = m.group("hemi")
    kind = _hemi_kind(hemi)
    if kind is None:
        raise ValueError("bad hemi")
    if kind == "lat" and not (0 <= deg <= 90):
        raise ValueError("lat range")
    if kind == "lon" and not (0 <= deg <= 180):
        raise ValueError("lon range")
    if not (0 <= minutes < 60):
        raise ValueError("minute range")
    dec = _hemi_sign(hemi) * (deg + minutes / 60.0)
    letter = _hemi_letter(hemi, kind)
    text = f"{deg}°{minutes:.3f}{letter}"
    return dec, kind, text


def iter_coord_matches(text: str):
    t = _norm_text(text)
    for cre in (_COORD_RE, _COORD_SPACE_RE):
        for m in cre.finditer(t):
            try:
                dec, kind, formatted = _match_to_val(m)
            except ValueError:
                continue
            yield dec, kind, formatted, m.start()


def parse_coord_string(text: str, kind: Optional[str] = None) -> Optional[tuple[float, str]]:
    for dec, k, formatted, _ in iter_coord_matches(text):
        if kind is None or k == kind:
            return dec, formatted
    return None


def _result_items(result) -> list[dict]:
    items = []
    for row in result or []:
        if not row or len(row) < 2:
            continue
        box, text = row[0], str(row[1]).strip()
        if not text:
            continue
        try:
            xs = [float(p[0]) for p in box]
            ys = [float(p[1]) for p in box]
        except Exception:
            xs, ys = [0.0], [0.0]
        items.append({
            "text": text,
            "norm": _norm_text(text),
            "x": sum(xs) / len(xs),
            "y": sum(ys) / len(ys),
            "x0": min(xs), "x1": max(xs),
            "y0": min(ys), "y1": max(ys),
        })
    return items


def _same_row(a: dict, b: dict) -> bool:
    h = max(a["y1"] - a["y0"], b["y1"] - b["y0"], 8.0)
    return abs(a["y"] - b["y"]) <= h * 0.7


def _x_overlap(a: dict, b: dict, min_px: float = 2.0) -> bool:
    return min(a["x1"], b["x1"]) - max(a["x0"], b["x0"]) > min_px


def _label_matches(text: str, lab: str) -> bool:
    t = (text or "").strip()
    if not t:
        return False
    if t == lab or t.startswith(lab):
        return True
    # 「航速(节)」「纬度:」等
    if t.replace(" ", "").startswith(lab):
        return True
    return False


# 船讯网信息页常见字段名，用于判断「同一列的下一个标签」
_FIELD_LABELS = (
    "纬度", "经度", "航速", "船首向", "航迹向", "航向",
    "MMSI", "IMO", "呼号", "船舶类型", "航行状态",
    "吃水", "目的地", "预到时间", "船长", "船宽",
    "英文船名", "中文船名", "船名", "更新时间", "状态",
    "LAT", "LON", "LNG", "SOG", "COG", "HDG", "NAME",
    "AIS信息", "微档案", "气象", "航线",
)


def _is_field_label(it: dict) -> bool:
    return any(
        _label_matches(it["text"], lab) or _label_matches(it["norm"], lab)
        for lab in _FIELD_LABELS
    )


def _value_below(items: list[dict], label_it: dict) -> Optional[dict]:
    """取标签正下方、横轴与标签重叠、且不超过同一列下一标签的最近文本框。"""
    next_y = float("inf")
    for o in items:
        if o is label_it:
            continue
        if o["y0"] <= label_it["y0"]:
            continue
        if _is_field_label(o) and _x_overlap(label_it, o):
            next_y = min(next_y, o["y0"])
    cands = []
    for o in items:
        if o is label_it:
            continue
        # 必须在标签下方
        if o["y0"] < label_it["y1"] - 2:
            continue
        if o["y0"] >= next_y:
            continue
        if not _x_overlap(label_it, o):
            continue
        if _is_field_label(o):
            continue
        cands.append(o)
    if not cands:
        return None
    cands.sort(key=lambda o: (o["y0"], o["x"]))
    return cands[0]


def _value_for_label(items: list[dict], labels: tuple[str, ...]) -> Optional[str]:
    for it in items:
        hit = next((lab for lab in labels if _label_matches(it["text"], lab) or _label_matches(it["norm"], lab)), None)
        if not hit:
            continue
        rest = it["text"]
        rest = rest.replace(hit, " ", 1)
        rest = rest.strip(" :：|-")
        # 「航速(节)」去掉标签后会剩下「(节)」，这是单位不是数值
        if rest and re.fullmatch(r"[（(]?(节|kn|knots|度|°|海里)[)）]?", rest, flags=re.I):
            rest = ""
        if rest:
            return rest
        # 1) 优先取正下方（船讯网 App 两列：标签在上、数值在下）
        below = _value_below(items, it)
        if below:
            return below["text"]
        # 2) 退回同一行右侧（左标签右数值的布局）
        cands = [o for o in items if o is not it and _same_row(it, o) and o["x"] > it["x"] + 4]
        if cands:
            cands.sort(key=lambda o: o["x"])
            return cands[0]["text"]
    return None


def _parse_speed_text(text: str) -> Optional[float]:
    """航速：拒绝带角度符号的值（那是航向），并限制在 0–40 节。"""
    t = _norm_text(text or "")
    if any(ch in t for ch in ("°", "º", "˚", "度")):
        return None
    m = re.search(r"(\d+(?:\.\d+)?)", t)
    if not m:
        return None
    try:
        val = float(m.group(1))
    except ValueError:
        return None
    if val < 0 or val > 40:
        return None
    return val


def parse_ais_items(items: list[dict], raw_texts: Optional[list[str]] = None) -> OcrFix:
    fix = OcrFix(raw_texts=list(raw_texts or [it["text"] for it in items]))
    blob = "  ".join(it["norm"] for it in items)

    # 1) 标签右侧的值（船讯网信息页常见左右两列）
    lat_v = _value_for_label(items, ("纬度", "LAT", "Lat"))
    lon_v = _value_for_label(items, ("经度", "LON", "Lng", "LNG", "Lon"))
    if lat_v:
        got = parse_coord_string(lat_v, "lat")
        if got:
            fix.lat = got[0]
    if lon_v:
        got = parse_coord_string(lon_v, "lon")
        if got:
            fix.lon = got[0]

    # 2) 全文兜底
    if fix.lat is None or fix.lon is None:
        for dec, kind, formatted, _ in iter_coord_matches(blob):
            if kind == "lat" and fix.lat is None:
                fix.lat = dec
            elif kind == "lon" and fix.lon is None:
                fix.lon = dec

    spd_v = _value_for_label(items, ("航速", "SOG", "sog"))
    if spd_v:
        fix.speed = _parse_speed_text(spd_v)
    if fix.speed is None:
        # 全文兜底时拒绝带度符号的航向，只接受航速数字，并限制在 0–40 节
        for m in re.finditer(
            r"(?:航\s*速|SOG)[^\d]{0,16}(?P<spd>\d+(?:\.\d+)?)(?![\d.])(?!\s*[°º˚度])",
            blob,
            flags=re.IGNORECASE,
        ):
            val = _parse_speed_text(m.group("spd"))
            if val is not None:
                fix.speed = val
                break

    head_v = _value_for_label(items, ("船首向", "航向", "HDG", "COG"))
    if head_v:
        m = re.search(r"(\d+(?:\.\d+)?)", _norm_text(head_v))
        if m:
            try:
                fix.heading = float(m.group(1))
            except ValueError:
                pass

    name = _value_for_label(items, ("英文船名", "NAME", "Name"))
    if name and name not in ("—", "-", "无"):
        fix.name = name.strip()
    if not fix.name:
        cn = _value_for_label(items, ("中文船名", "船名"))
        if cn and cn not in ("—", "-", "无"):
            fix.name = cn.strip()

    mmsi = _value_for_label(items, ("MMSI", "mmsi"))
    if mmsi:
        m = re.search(r"(\d{9})", mmsi)
        if m:
            fix.mmsi = m.group(1)
    if not fix.mmsi:
        m = re.search(r"\b(\d{9})\b", blob)
        if m:
            fix.mmsi = m.group(1)

    return fix


def parse_ais_text(text: str) -> OcrFix:
    """仅用纯文本（可含换行）解析，便于自检。"""
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    items = []
    for i, ln in enumerate(lines):
        items.append({
            "text": ln, "norm": _norm_text(ln),
            "x": 0.0, "y": float(i * 20), "x0": 0, "x1": 10, "y0": i * 20, "y1": i * 20 + 16,
        })
    # 若一行里同时有标签和值，已由 _value_for_label 的 rest 分支处理
    # 再把「标签」与「下一行值」看成同一行的左右结构：对纯文本把同行拆开
    split_items = []
    y = 0
    for ln in lines:
        # 一行里同时有标签和坐标时，按冒号或连续空格拆开
        parts = re.split(r"[：:]\s*|\s{2,}", ln, maxsplit=1)
        if len(parts) == 2 and parts[0] and parts[1]:
            split_items.append({"text": parts[0], "norm": _norm_text(parts[0]),
                                "x": 0.0, "y": float(y), "x0": 0, "x1": 40, "y0": y, "y1": y + 16})
            split_items.append({"text": parts[1], "norm": _norm_text(parts[1]),
                                "x": 200.0, "y": float(y), "x0": 200, "x1": 400, "y0": y, "y1": y + 16})
        else:
            split_items.append({"text": ln, "norm": _norm_text(ln),
                                "x": 0.0, "y": float(y), "x0": 0, "x1": 200, "y0": y, "y1": y + 16})
        y += 20
    return parse_ais_items(split_items, raw_texts=lines)


def get_ocr_engine():
    """懒加载 RapidOCR，模型只初始化一次。"""
    global _ENGINE, _ENGINE_ERROR
    if _ENGINE is not None:
        return _ENGINE
    with _ENGINE_LOCK:
        if _ENGINE is not None:
            return _ENGINE
        try:
            from rapidocr_onnxruntime import RapidOCR
            _ENGINE = RapidOCR()
        except Exception as e:
            _ENGINE_ERROR = f"无法初始化离线识别引擎：{e}"
            raise RuntimeError(_ENGINE_ERROR) from e
        return _ENGINE


def ocr_ais_image(source: Union[str, Path, Any]) -> OcrFix:
    """对图片路径、PIL Image 或 numpy 数组做 OCR 并解析 AIS 字段。"""
    try:
        engine = get_ocr_engine()
    except Exception as e:
        return OcrFix(error=str(e))

    img = source
    # PIL Image → numpy RGB
    try:
        from PIL import Image
        if isinstance(source, Image.Image):
            import numpy as np
            img = np.asarray(source.convert("RGB"))
    except Exception:
        pass
    if isinstance(source, (str, Path)):
        p = Path(source)
        if not p.is_file():
            return OcrFix(error=f"找不到图片：{source}")
        img = str(p)

    try:
        result, _elapse = engine(img)
    except Exception as e:
        return OcrFix(error=f"识别失败：{e}")

    items = _result_items(result)
    if not items:
        return OcrFix(error="截图中没有识别到文字，请换一张更清晰的 AIS 信息页截图。")
    fix = parse_ais_items(items)
    if not fix.ok():
        fix.error = "未能从截图中解析出纬度和经度。请确认截图包含带半球的度分或十进制度坐标。"
    return fix


_IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".bmp", ".webp", ".tif", ".tiff", ".jfif", ".gif"}


def preload_ocr_engine() -> tuple[bool, Optional[str]]:
    """在后台线程中预加载识别引擎。返回 (成功, 错误信息)。"""
    try:
        get_ocr_engine()
        return True, None
    except Exception as e:
        return False, str(e)


def grab_clipboard_image():
    """读取剪贴板中的图片。

    可能返回 PIL Image，或在失败/为空时返回 None。
    若剪贴板是文件路径列表（资源管理器复制的文件），取其中第一张能打开的图片。
    出错时把原因放在 grab_clipboard_image.last_error 上，不会在这里导入 OCR 引擎。
    """
    grab_clipboard_image.last_error = None  # type: ignore[attr-defined]
    try:
        from PIL import ImageGrab, Image
    except Exception as e:
        grab_clipboard_image.last_error = f"无法读取剪贴板（缺少 Pillow）：{e}"  # type: ignore[attr-defined]
        return None
    try:
        data = ImageGrab.grabclipboard()
    except Exception as e:
        grab_clipboard_image.last_error = f"读取剪贴板失败：{e}"  # type: ignore[attr-defined]
        return None
    if data is None:
        return None
    try:
        if isinstance(data, Image.Image):
            return data.convert("RGB")
    except Exception as e:
        grab_clipboard_image.last_error = f"剪贴板图片无法打开：{e}"  # type: ignore[attr-defined]
        return None
    if isinstance(data, (list, tuple)):
        candidates = [Path(str(x)) for x in data if str(x).strip()]
        # 优先扩展名像图片的路径
        ordered = [q for q in candidates if q.suffix.lower() in _IMAGE_SUFFIXES] + [
            q for q in candidates if q.suffix.lower() not in _IMAGE_SUFFIXES
        ]
        for q in ordered:
            try:
                if q.is_file():
                    return Image.open(q).convert("RGB")
            except Exception:
                continue
        if candidates:
            grab_clipboard_image.last_error = "剪贴板中的文件不是可打开的图片"  # type: ignore[attr-defined]
        return None
    return None


def format_ocr_report(fix: OcrFix) -> str:
    lines = []
    if fix.lat_text:
        lines.append(f"纬度: {fix.lat_text}")
    if fix.lon_text:
        lines.append(f"经度: {fix.lon_text}")
    if fix.speed is not None:
        spd = fix.speed
        lines.append(f"航速: {spd:.1f}" if abs(spd - round(spd, 1)) < 1e-9 else f"航速: {spd:g}")
        # keep 0.0
        if spd == 0:
            lines[-1] = "航速: 0.0"
    if fix.name:
        lines.append(f"船名: {fix.name}")
    if fix.mmsi:
        lines.append(f"MMSI: {fix.mmsi}")
    if fix.heading is not None:
        lines.append(f"船首向: {fix.heading:g}")
    if fix.error:
        lines.append(f"说明: {fix.error}")
    return "\n".join(lines)
