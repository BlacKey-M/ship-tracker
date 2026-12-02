#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
船舶点位距离跟踪 v1.3.1

测算船舶到用户自行填写的点位的大圆距离，并按
「当前位置 → 各点位 → 返航港」展示计划航线。
程序不预置点位名称、地点或坐标；请在界面中填写您自己的数据。
支持手动输入、船讯网 / 自定义 HTTP 自动更新位置。图形界面与无界面命令行均可使用。
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
import re
import sys
import threading
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field, asdict, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable, Optional
from zoneinfo import ZoneInfo

try:
    import ais_ocr  # noqa: F401  — 便于 PyInstaller 收集离线识别模块
except Exception:
    ais_ocr = None  # type: ignore

# ---------------------------------------------------------------------------
# 路径与可选依赖
# ---------------------------------------------------------------------------

def _app_dir() -> Path:
    """Resources directory: PyInstaller unpack dir (sys._MEIPASS) when frozen."""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS)
    return Path(__file__).resolve().parent


def _is_writable_dir(path: Path) -> bool:
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe = path / ".write_probe"
        probe.write_bytes(b"ok")
        probe.unlink()
        return True
    except Exception:
        return False


def _windows_documents_dir() -> Optional[Path]:
    """Windows「文档」文件夹（含 Wine）。"""
    try:
        import ctypes

        buf = ctypes.create_unicode_buffer(260)
        if ctypes.windll.shell32.SHGetFolderPathW(None, 5, None, 0, buf) == 0 and buf.value:
            return Path(buf.value)
    except Exception:
        pass
    return None


def _exe_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def get_user_dir() -> Path:
    """存放输出与设置的可写目录：优先 exe 旁边，否则用户「文档」。"""
    if not getattr(sys, "frozen", False):
        return Path(__file__).resolve().parent

    exe_dir = _exe_dir()
    if _is_writable_dir(exe_dir / "outputs"):
        return exe_dir

    candidates: list[Path] = []
    docs = _windows_documents_dir()
    if docs:
        candidates.append(docs / "船舶点位距离跟踪")
    home = Path.home()
    userprofile = os.environ.get("USERPROFILE") or os.environ.get("HOME")
    for base in filter(None, [Path(userprofile) if userprofile else None, home]):
        for name in ("Documents", "文档", "My Documents"):
            candidates.append(base / name / "船舶点位距离跟踪")
    seen: set[Path] = set()
    for c in candidates:
        try:
            key = c.resolve()
        except Exception:
            key = c
        if key in seen:
            continue
        seen.add(key)
        if _is_writable_dir(c / "outputs"):
            return c

    tmp_base = Path(os.environ.get("TEMP") or os.environ.get("TMP") or "/tmp") / "船舶点位距离跟踪"
    _is_writable_dir(tmp_base / "outputs")
    return tmp_base


def get_output_dir() -> Path:
    d = get_user_dir() / "outputs"
    d.mkdir(parents=True, exist_ok=True)
    return d



def get_settings_path() -> Path:
    return get_user_dir() / "settings.json"


def get_error_log_path() -> Path:
    """error.log 写在 exe 旁（或「文档」回退目录）。"""
    return get_user_dir() / "error.log"


def log_exception(context: str, exc: Optional[BaseException] = None) -> Path:
    """把完整 traceback 追加到 error.log，返回日志路径。"""
    import traceback

    path = get_error_log_path()
    if exc is not None:
        tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    else:
        tb = traceback.format_exc()
        if not tb or tb.strip() in ("NoneType: None", "None"):
            tb = "(无 traceback)\n"
    stamp = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %z")
    block = f"\n==== {stamp}  {context} ====\n{tb}\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(block)
    return path


def log_message(context: str, detail: str) -> Path:
    path = get_error_log_path()
    stamp = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %z")
    block = f"\n==== {stamp}  {context} ====\n{detail}\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(block)
    return path


def install_exception_handlers(root=None) -> None:
    """全局 sys.excepthook 与 Tk report_callback_exception：弹窗 + 写 error.log。"""

    def _hook(exc_type, exc, tb):
        if exc_type is KeyboardInterrupt:
            return
        try:
            log_exception(f"未捕获异常：{getattr(exc_type, '__name__', exc_type)}: {exc}", exc)
        except Exception:
            pass
        try:
            from tkinter import messagebox
            path = get_error_log_path()
            messagebox.showerror(
                "程序出错",
                f"{getattr(exc_type, '__name__', exc_type)}: {exc}\n\n详细信息已写入：\n{path}",
                parent=root if root is not None else None,
            )
        except Exception:
            pass

    sys.excepthook = _hook
    if root is not None:
        def _tk_hook(exc_type, exc, tb):
            _hook(exc_type, exc, tb)
        root.report_callback_exception = _tk_hook  # type: ignore[attr-defined]


_IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".bmp", ".webp", ".tif", ".tiff", ".jfif", ".gif"}


def probe_clipboard_image():
    """只使用 Pillow 检查剪贴板，不导入 OCR 引擎。

    返回 (image_or_none, error_or_none)。剪贴板为空时两者都是 None。
    若是文件路径列表，取第一张能打开的图片。
    """
    try:
        from PIL import ImageGrab, Image
    except Exception as e:
        return None, f"无法读取剪贴板（缺少 Pillow）：{e}"
    try:
        data = ImageGrab.grabclipboard()
    except Exception as e:
        return None, f"读取剪贴板失败：{e}"
    if data is None:
        return None, None
    try:
        if isinstance(data, Image.Image):
            return data.convert("RGB"), None
    except Exception as e:
        return None, f"剪贴板图片无法打开：{e}"
    if isinstance(data, (list, tuple)):
        candidates = [Path(str(x)) for x in data if str(x).strip()]
        ordered = [q for q in candidates if q.suffix.lower() in _IMAGE_SUFFIXES] + [
            q for q in candidates if q.suffix.lower() not in _IMAGE_SUFFIXES
        ]
        last_err = None
        for q in ordered:
            try:
                if q.is_file():
                    return Image.open(q).convert("RGB"), None
            except Exception as e:
                last_err = e
                continue
        if last_err is not None:
            return None, f"剪贴板中的文件不是可打开的图片：{last_err}"
        return None, None
    return None, None




def _enable_windows_dpi_awareness() -> None:
    """在创建窗口前启用 DPI 感知，避免 150%/125% 缩放下发糊、尺寸错乱。"""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        try:
            # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2
            if ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
                return
        except Exception:
            pass
        try:
            # 2 = PROCESS_PER_MONITOR_DPI_AWARE
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
            return
        except Exception:
            pass
        try:
            # 1 = PROCESS_SYSTEM_DPI_AWARE
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
            return
        except Exception:
            pass
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass
    except Exception:
        pass


def _screen_work_area(root) -> tuple[int, int, int, int]:
    """工作区 (x, y, width, height)。Windows 上用 SPI_GETWORKAREA 扣除任务栏。"""
    if sys.platform == "win32":
        try:
            import ctypes

            class RECT(ctypes.Structure):
                _fields_ = [
                    ("left", ctypes.c_long),
                    ("top", ctypes.c_long),
                    ("right", ctypes.c_long),
                    ("bottom", ctypes.c_long),
                ]

            rect = RECT()
            if ctypes.windll.user32.SystemParametersInfoW(48, 0, ctypes.byref(rect), 0):
                return (
                    int(rect.left),
                    int(rect.top),
                    int(rect.right - rect.left),
                    int(rect.bottom - rect.top),
                )
        except Exception:
            pass
    return 0, 0, int(root.winfo_screenwidth()), int(root.winfo_screenheight())


def fit_root_to_work_area(root) -> tuple[int, int, bool]:
    """把窗口限制在可用工作区内；小屏幕则最大化。返回 (工作区宽, 高, 是否紧凑布局)。"""
    root.update_idletasks()
    x, y, ww, wh = _screen_work_area(root)
    compact = wh < 800 or ww < 1200
    margin = 0 if compact else 8
    menu_h = 0
    try:
        ry = int(root.winfo_rooty())
        extra = ry - y
        if 0 < extra < 80:
            menu_h = extra
    except Exception:
        menu_h = 0
    avail_w = max(640, ww - margin * 2)
    avail_h = max(480, wh - margin * 2 - menu_h)
    w = min(1500, avail_w)
    h = min(960, avail_h)
    px = x + max(0, (ww - w) // 2)
    py = y + max(0, min(24, (wh - h) // 5))
    px = min(max(x, px), x + max(0, ww - w))
    py = min(max(y, py), y + max(0, wh - h))
    root.geometry(f"{w}x{h}+{px}+{py}")
    root.minsize(min(800, avail_w), min(500, avail_h))
    if compact:
        zoomed = False
        try:
            root.state("zoomed")
            zoomed = True
        except Exception:
            try:
                root.attributes("-zoomed", True)
                zoomed = True
            except Exception:
                pass
        # Windows 上最大化即可避开任务栏；Linux/无窗口管理器时 state('zoomed') 可能无效，改铺满工作区
        if sys.platform != "win32" or not zoomed:
            root.geometry(f"{avail_w}x{avail_h}+{x + margin}+{y + margin}")
    return ww, wh, compact



def _enable_windows_console_for_cli() -> None:
    """windowed/noconsole 打包时，命令行参数仍尽量把输出打到控制台。"""
    if sys.platform != "win32":
        return

    cli_flags = {
        "--out", "--self-test", "--help", "-h", "--version",
        "--simulate-track", "--simulate_track", "--ocr",
    }
    is_cli = any(
        a in cli_flags
        or a.startswith("--out=")
        or a.startswith("--simulate-track=")
        or a.startswith("--ocr=")
        for a in sys.argv[1:]
    )
    if "--lat" in sys.argv and "--lon" in sys.argv and "--gui-screenshot" not in sys.argv:
        if any(a == "--out" or a.startswith("--out=") for a in sys.argv[1:]):
            is_cli = True

    if not is_cli:
        if sys.stdout is None:
            sys.stdout = open(os.devnull, "w", encoding="utf-8")
        if sys.stderr is None:
            sys.stderr = open(os.devnull, "w", encoding="utf-8")
        return

    attached = False
    if getattr(sys, "frozen", False):
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32
            ATTACH_PARENT_PROCESS = 0xFFFFFFFF
            if kernel32.AttachConsole(ATTACH_PARENT_PROCESS) == 0:
                kernel32.AllocConsole()
            sys.stdout = open("CONOUT$", "w", encoding="utf-8", errors="replace", buffering=1)
            sys.stderr = open("CONOUT$", "w", encoding="utf-8", errors="replace", buffering=1)
            try:
                sys.stdin = open("CONIN$", "r", encoding="utf-8", errors="replace")
            except Exception:
                pass
            attached = True
        except Exception:
            attached = False
    if (sys.stdout is None or sys.stderr is None) and not attached:
        try:
            log_path = get_output_dir() / "cli_log.txt"
            fh = open(log_path, "a", encoding="utf-8", errors="replace")
            if sys.stdout is None:
                sys.stdout = fh
            if sys.stderr is None:
                sys.stderr = fh
        except Exception:
            if sys.stdout is None:
                sys.stdout = open(os.devnull, "w", encoding="utf-8")
            if sys.stderr is None:
                sys.stderr = open(os.devnull, "w", encoding="utf-8")


APP_DIR = _app_dir()
USER_DIR = get_user_dir()
OUTPUT_DIR = USER_DIR / "outputs"
BUNDLED_FONT = APP_DIR / "fonts" / "NotoSansSC-subset.otf"

APP_TITLE = "船舶点位距离跟踪"
APP_VERSION = "1.3.1"

LOCAL_TZ = ZoneInfo("Asia/Shanghai")
LOCAL_TZ_LABEL = "北京时间"

NM_IN_METERS = 1852.0
EARTH_RADIUS_M = 6_371_008.8

try:
    from geographiclib.geodesic import Geodesic as _Geodesic

    _HAS_GEODESIC = True
except ImportError:  # pragma: no cover
    _Geodesic = None
    _HAS_GEODESIC = False


# ---------------------------------------------------------------------------
# 点位、返航港与示例
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Station:
    name: str
    lat: Optional[float]
    lon: Optional[float]
    lat_dms: str
    lon_dms: str
    color: str
    number: str  # ①②③


# 仅作界面占位。不含坐标，用户在「修改航线」里填写自己的点位。
_GENERIC_STATION_SPECS = (
    ("示例点位1", "#1b7f74", "①"),
    ("示例点位2", "#c47b1a", "②"),
    ("示例点位3", "#3b5bdb", "③"),
)


def default_station_list() -> list[Station]:
    return [
        Station(name, None, None, "", "", color, number)
        for name, color, number in _GENERIC_STATION_SPECS
    ]


EXAMPLE_SHIP_NAME = "示例船"
EXAMPLE_LAT_TEXT = ""
EXAMPLE_LON_TEXT = ""
EXAMPLE_SPEED_KN = 12.0
EXAMPLE_MMSI = ""

DEFAULT_PORT_NAME = "示例港"
DEFAULT_PORT_LAT: Optional[float] = None
DEFAULT_PORT_LON: Optional[float] = None


def _as_coord(value: Any) -> Optional[float]:
    """把设置里的坐标读成浮点数。空值保持为空，不用 0 顶替。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        return float(text)
    if isinstance(value, (int, float)):
        return float(value)
    return None
DEFAULT_ARRIVAL_RADIUS_NM = 0.5
DEFAULT_AIS_INTERVAL_SEC = 300
DEFAULT_REMIND_INTERVAL_MIN = 10.0
REMIND_INTERVAL_MIN_MIN = 0.5
REMIND_INTERVAL_MIN_MAX = 180.0
REMIND_POPUP_MS = 30_000

# 现行船讯网开放接口（文档：https://apidocs.shipxy.com/475744018e0 ）
SHIPXY_V3_URL = "https://api.shipxy.com/apicall/v3/GetSingleShip?key={key}&mmsi={mmsi}"

COMPASS_8 = ["北", "东北", "东", "东南", "南", "西南", "西", "西北"]
CIRCLED = ["①", "②", "③", "④", "⑤", "⑥", "⑦", "⑧"]

PORT_COLOR = "#7a3e0c"
SHIP_COLOR = "#c0392b"
SEA_COLOR = "#cfe6f3"
LAND_COLOR = "#efe4cc"
COAST_COLOR = "#8a7350"
FIG_FACE = "#f3efe6"
GRID_COLOR = "#ffffff"
DONE_COLOR = "#8a8680"


# ---------------------------------------------------------------------------
# 坐标解析（与 v1.0 相同的灵活格式）
# ---------------------------------------------------------------------------

_SYMBOL_MAP = str.maketrans({
    "˚": "°", "º": "°", "∘": "°", "◦": "°",
    "′": "'", "’": "'", "‘": "'", "´": "'", "＇": "'",
    "″": '"', "“": '"', "”": '"', "＂": '"',
})
_CHINESE_HEMI = (("北纬", "N"), ("南纬", "S"), ("东经", "E"), ("西经", "W"))


class CoordinateError(ValueError):
    pass


class SetupError(CoordinateError):
    """船位或航点还没有坐标，不能测算。"""


def parse_coordinate(text: str, kind: str = "lat") -> float:
    """将多种格式的纬度/经度解析为有符号十进制度。"""
    if text is None:
        raise CoordinateError("坐标为空")
    raw = unicodedata.normalize("NFKC", str(text)).strip()
    if not raw:
        raise CoordinateError("坐标为空")

    s = raw.translate(_SYMBOL_MAP)
    s = s.replace("度", "°").replace("分", "'").replace("秒", '"')
    for cn, en in _CHINESE_HEMI:
        s = s.replace(cn, en)
    s = s.replace("北", "N").replace("南", "S").replace("东", "E").replace("西", "W")
    s = s.upper().replace("LAT", "").replace("LON", "").replace("LONG", "")
    s = s.replace(",", " ").strip()

    hemi = None
    letters = re.findall(r"[NSEW]", s)
    if letters:
        hemi = letters[-1]
        s = re.sub(r"[NSEW]", " ", s)

    s = s.replace("°", " ").replace("'", " ").replace('"', " ")
    s = re.sub(r"[^0-9+.\-\s]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    if not s:
        raise CoordinateError(f"无法解析坐标：{raw}")

    nums = [float(x) for x in s.split()]
    if len(nums) == 1:
        value = nums[0]
    elif len(nums) == 2:
        deg, minutes = nums
        if not (0 <= abs(minutes) < 60):
            raise CoordinateError(f"分的取值应在 0（含）到 60（不含）之间：{raw}")
        value = math.copysign(abs(deg) + abs(minutes) / 60.0, deg if deg != 0 else 1)
        if deg < 0:
            value = -abs(value)
    elif len(nums) == 3:
        deg, minutes, seconds = nums
        if not (0 <= abs(minutes) < 60):
            raise CoordinateError(f"分的取值应在 0（含）到 60（不含）之间：{raw}")
        if not (0 <= abs(seconds) < 60):
            raise CoordinateError(f"秒的取值应在 0（含）到 60（不含）之间：{raw}")
        value = abs(deg) + abs(minutes) / 60.0 + abs(seconds) / 3600.0
        if deg < 0:
            value = -value
    else:
        raise CoordinateError(f"无法解析坐标：{raw}")

    if hemi in {"S", "W"}:
        value = -abs(value)
    elif hemi in {"N", "E"}:
        value = abs(value)

    if kind == "lat":
        if hemi in {"E", "W"}:
            raise CoordinateError(f"纬度应使用 N/S（北/南），而不是 {hemi}：{raw}")
        if not -90.0 <= value <= 90.0:
            raise CoordinateError(f"纬度超出范围（-90~90）：{raw}")
    else:
        if hemi in {"N", "S"}:
            raise CoordinateError(f"经度应使用 E/W（东/西），而不是 {hemi}：{raw}")
        if value > 180.0 and value <= 360.0:
            value -= 360.0
        if not -180.0 <= value <= 180.0:
            raise CoordinateError(f"经度超出范围（-180~180）：{raw}")
    return value


def format_dm(lat: Optional[float] = None, lon: Optional[float] = None) -> str:
    def _one(val: float, pos: str, neg: str) -> str:
        hemi = pos if val >= 0 else neg
        av = abs(val)
        deg = int(math.floor(av))
        minutes = (av - deg) * 60.0
        return f"{deg}°{minutes:.3f}{hemi}"

    parts = []
    if lat is not None:
        parts.append(_one(lat, "N", "S"))
    if lon is not None:
        parts.append(_one(lon, "E", "W"))
    return " ".join(parts)


# ---------------------------------------------------------------------------
# 大地测量
# ---------------------------------------------------------------------------

def geodesic_inverse(lat1: float, lon1: float, lat2: float, lon2: float) -> tuple[float, float]:
    """返回 (距离米, 起始方位角 0-360°)。优先 WGS84 测地线，否则 haversine。"""
    if _HAS_GEODESIC:
        g = _Geodesic.WGS84.Inverse(lat1, lon1, lat2, lon2)
        return float(g["s12"]), (float(g["azi1"]) + 360.0) % 360.0
    return _haversine_inverse(lat1, lon1, lat2, lon2)


def _haversine_inverse(lat1: float, lon1: float, lat2: float, lon2: float) -> tuple[float, float]:
    rlat1, rlon1, rlat2, rlon2 = map(math.radians, (lat1, lon1, lat2, lon2))
    dlat = rlat2 - rlat1
    dlon = rlon2 - rlon1
    a = math.sin(dlat / 2) ** 2 + math.cos(rlat1) * math.cos(rlat2) * math.sin(dlon / 2) ** 2
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1 - a)))
    dist = EARTH_RADIUS_M * c
    x = math.sin(dlon) * math.cos(rlat2)
    y = math.cos(rlat1) * math.sin(rlat2) - math.sin(rlat1) * math.cos(rlat2) * math.cos(dlon)
    azi = (math.degrees(math.atan2(x, y)) + 360.0) % 360.0
    return dist, azi


def meters_to_nm(meters: float) -> float:
    return meters / NM_IN_METERS


def meters_to_km(meters: float) -> float:
    return meters / 1000.0


def compass_word(bearing_deg: float) -> str:
    idx = int((bearing_deg + 22.5) // 45.0) % 8
    return COMPASS_8[idx]


def format_eta(distance_nm: float, speed_kn: float) -> str:
    if speed_kn is None or speed_kn <= 0:
        return "—"
    hours = distance_nm / speed_kn
    if hours < 0:
        return "—"
    total_min = int(round(hours * 60.0))
    if total_min < 1:
        return "不足 1 分"
    days, rem = divmod(total_min, 24 * 60)
    hrs, mins = divmod(rem, 60)
    parts = []
    if days:
        parts.append(f"{days}天")
    if hrs:
        parts.append(f"{hrs}小时")
    if mins or not parts:
        parts.append(f"{mins}分")
    return "".join(parts)


def format_when(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=LOCAL_TZ)
    local = dt.astimezone(LOCAL_TZ)
    # Windows 的 C strftime 不能在格式串里使用非 ASCII
    return f"{local:%Y}年{local:%m}月{local:%d}日 {local:%H:%M:%S}（{LOCAL_TZ_LABEL}）"


def format_when_short(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=LOCAL_TZ)
    local = dt.astimezone(LOCAL_TZ)
    return f"{local:%Y}年{local:%m}月{local:%d}日 {local:%H:%M}（{LOCAL_TZ_LABEL}）"


def sanitize_filename_stem(name: str) -> str:
    """把船名整理成文件名安全的片段（空格与非法字符改成下划线）。"""
    text = unicodedata.normalize("NFKC", name or "").strip()
    text = re.sub(r'[\\/:*?"<>|\s]+', "_", text)
    text = re.sub(r"_+", "_", text).strip("._")
    return text or "ship"


def chart_export_filename(ship_name: str, when: Optional[datetime] = None) -> str:
    """例如 示例船_年月日_时分秒.png（北京时间）。"""
    when = when or datetime.now(LOCAL_TZ)
    if when.tzinfo is None:
        when = when.replace(tzinfo=LOCAL_TZ)
    local = when.astimezone(LOCAL_TZ)
    return f"{sanitize_filename_stem(ship_name)}_{local:%Y%m%d_%H%M%S}.png"


def format_delta(dlat_min: float, dlon_min: float) -> tuple[str, str]:
    ns = "北" if dlat_min >= 0 else "南"
    ew = "东" if dlon_min >= 0 else "西"
    return (
        f"Δ纬度 {abs(dlat_min):.2f}′（{ns}）",
        f"Δ经度 {abs(dlon_min):.2f}′（{ew}）",
    )


# ---------------------------------------------------------------------------
# 设置（JSON，不含默认密钥）
# ---------------------------------------------------------------------------

def default_settings() -> dict:
    return {
        "version": APP_VERSION,
        "port_name": DEFAULT_PORT_NAME,
        "port_lat": None,
        "port_lon": None,
        "arrival_radius_nm": DEFAULT_ARRIVAL_RADIUS_NM,
        "target_index": 0,
        "remind_interval_min": DEFAULT_REMIND_INTERVAL_MIN,
        "ais": {
            "source": "manual",  # manual | shipxy | custom
            "api_key": "",
            "mmsi": "",
            "interval_sec": DEFAULT_AIS_INTERVAL_SEC,
            "auto_refresh": False,
            "custom_url": "https://api.example.com/ais/{mmsi}",
            "lat_path": "data.lat",
            "lon_path": "data.lng",
        },
    }


def load_settings(path: Optional[Path] = None) -> dict:
    path = path or get_settings_path()
    base = default_settings()
    try:
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                ais = base["ais"].copy()
                ais.update(data.get("ais") or {})
                base.update({k: v for k, v in data.items() if k != "ais"})
                base["ais"] = ais
    except Exception:
        pass
    return base


def port_from_settings(settings: Optional[dict]) -> tuple[str, Optional[float], Optional[float]]:
    settings = settings or {}
    name = str(settings.get("port_name") or DEFAULT_PORT_NAME)
    return name, _as_coord(settings.get("port_lat")), _as_coord(settings.get("port_lon"))


def save_settings(settings: dict, path: Optional[Path] = None) -> Path:
    path = path or get_settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    payload = dict(settings)
    payload["version"] = APP_VERSION
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)
    return path


# ---------------------------------------------------------------------------
# 航线
# ---------------------------------------------------------------------------

# replacement for RouteTarget through build_route_plan

TEMP_COLOR = "#7b2d8e"
SKIP_COLOR = "#b0aaa0"


def circled_number(n: int) -> str:
    """1 → ①，最多到 ⑳，再往后用 (21) 这种形式。"""
    if 1 <= n <= 20:
        return chr(0x2460 + n - 1)
    return f"({n})"


@dataclass
class Waypoint:
    id: str
    kind: str  # station | port | temp
    name: str
    lat: Optional[float]
    lon: Optional[float]
    included: bool = True
    color: str = "#555555"
    number: str = ""
    lat_dms: str = ""
    lon_dms: str = ""

    def display_label(self) -> str:
        if self.kind == "port":
            return f"返 {self.name}"
        if self.kind == "temp":
            return f"临 {self.name}"
        return f"{self.number}{self.name}"

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "kind": self.kind,
            "name": self.name,
            "lat": self.lat,
            "lon": self.lon,
            "included": bool(self.included),
            "color": self.color,
            "number": self.number,
            "lat_dms": self.lat_dms,
            "lon_dms": self.lon_dms,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Waypoint":
        kind = str(data.get("kind") or "temp")
        lat = _as_coord(data.get("lat"))
        lon = _as_coord(data.get("lon"))
        name = str(data.get("name") or "").strip() or "未命名"
        lat_dms = str(data.get("lat_dms") or "")
        lon_dms = str(data.get("lon_dms") or "")
        if lat is not None and not lat_dms:
            lat_dms = format_dm(lat=lat)
        if lon is not None and not lon_dms:
            lon_dms = format_dm(lon=lon)
        if lat is None:
            lat_dms = ""
        if lon is None:
            lon_dms = ""
        return cls(
            id=str(data.get("id") or f"temp:{name}"),
            kind=kind,
            name=name,
            lat=lat,
            lon=lon,
            included=bool(data.get("included", True)) if kind != "port" else True,
            color=str(data.get("color") or (PORT_COLOR if kind == "port" else TEMP_COLOR)),
            number=str(data.get("number") or ("返" if kind == "port" else "")),
            lat_dms=lat_dms,
            lon_dms=lon_dms,
        )


def _port_waypoint(port_name: str, port_lat: Optional[float], port_lon: Optional[float]) -> Waypoint:
    lat = _as_coord(port_lat)
    lon = _as_coord(port_lon)
    return Waypoint(
        id="port",
        kind="port",
        name=port_name or DEFAULT_PORT_NAME,
        lat=lat,
        lon=lon,
        included=True,
        color=PORT_COLOR,
        number="返",
        lat_dms=format_dm(lat=lat) if lat is not None else "",
        lon_dms=format_dm(lon=lon) if lon is not None else "",
    )


def _station_waypoint(st: "Station") -> Waypoint:
    return Waypoint(
        id=f"station:{st.name}",
        kind="station",
        name=st.name,
        lat=st.lat,
        lon=st.lon,
        included=True,
        color=st.color,
        number=st.number,
        lat_dms=st.lat_dms,
        lon_dms=st.lon_dms,
    )


def default_waypoints(port_name: str = DEFAULT_PORT_NAME, port_lat: Optional[float] = DEFAULT_PORT_LAT,
                      port_lon: Optional[float] = DEFAULT_PORT_LON) -> list[Waypoint]:
    return [_station_waypoint(st) for st in default_station_list()] + [_port_waypoint(port_name, port_lat, port_lon)]


def new_temp_waypoint(name: str, lat: float, lon: float, color: str = TEMP_COLOR) -> Waypoint:
    import uuid
    label = (name or "").strip() or "临时目的地"
    return Waypoint(
        id=f"temp:{uuid.uuid4().hex[:10]}",
        kind="temp",
        name=label,
        lat=lat,
        lon=lon,
        included=True,
        color=color or TEMP_COLOR,
        number="临",
        lat_dms=format_dm(lat=lat),
        lon_dms=format_dm(lon=lon),
    )


@dataclass
class RouteSpec:
    waypoints: list[Waypoint] = field(default_factory=list)
    target_index: int = 0
    snapshot: Optional[dict] = None

    def copy(self) -> "RouteSpec":
        return RouteSpec(
            waypoints=[Waypoint.from_dict(w.to_dict()) for w in self.waypoints],
            target_index=self.target_index,
            snapshot=json.loads(json.dumps(self.snapshot)) if self.snapshot else None,
        )

    def normalize(self) -> None:
        if not self.waypoints:
            self.waypoints = default_waypoints()
        # 返航港始终在最后，且不可跳过
        ports = [w for w in self.waypoints if w.kind == "port"]
        others = [w for w in self.waypoints if w.kind != "port"]
        if not ports:
            ports = [_port_waypoint(DEFAULT_PORT_NAME, DEFAULT_PORT_LAT, DEFAULT_PORT_LON)]
        port = ports[-1]
        port.included = True
        port.kind = "port"
        port.id = "port"
        self.waypoints = others + [port]
        self._assign_station_numbers()
        n = len([w for w in self.waypoints if w.included])
        self.target_index = max(0, min(int(self.target_index), n))

    def _assign_station_numbers(self) -> None:
        palette = ("#1b7f74", "#c47b1a", "#3b5bdb")
        n = 0
        for w in self.waypoints:
            if w.kind != "station":
                continue
            n += 1
            w.number = circled_number(n)
            if not w.color:
                w.color = palette[(n - 1) % len(palette)]

    def port(self) -> Waypoint:
        self.normalize()
        return self.waypoints[-1]

    def sync_port(self, name: str, lat: Optional[float], lon: Optional[float], *, overwrite_coords: bool = True) -> None:
        self.normalize()
        p = self.waypoints[-1]
        p.name = name or p.name
        lat_v = _as_coord(lat)
        lon_v = _as_coord(lon)
        if lat_v is None or lon_v is None:
            if overwrite_coords:
                p.lat = None
                p.lon = None
                p.lat_dms = ""
                p.lon_dms = ""
            return
        p.lat = lat_v
        p.lon = lon_v
        p.lat_dms = format_dm(lat=p.lat)
        p.lon_dms = format_dm(lon=p.lon)

    def active(self) -> list[Waypoint]:
        self.normalize()
        return [w for w in self.waypoints if w.included]

    def skipped(self) -> list[Waypoint]:
        self.normalize()
        return [w for w in self.waypoints if (not w.included) and w.kind != "port"]

    def take_snapshot(self) -> None:
        self.snapshot = {
            "waypoints": [w.to_dict() for w in self.waypoints],
            "target_index": self.target_index,
        }

    def restore_snapshot(self) -> bool:
        if not self.snapshot:
            return False
        wps = [Waypoint.from_dict(d) for d in (self.snapshot.get("waypoints") or [])]
        if not wps:
            return False
        self.waypoints = wps
        self.target_index = int(self.snapshot.get("target_index") or 0)
        self.snapshot = None
        self.normalize()
        return True

    def has_snapshot(self) -> bool:
        return bool(self.snapshot)

    def to_dict(self) -> dict:
        self.normalize()
        return {
            "waypoints": [w.to_dict() for w in self.waypoints],
            "target_index": self.target_index,
            "snapshot": self.snapshot,
        }

    @classmethod
    def from_dict(cls, data: Optional[dict], *, port_name: str = DEFAULT_PORT_NAME,
                  port_lat: Optional[float] = DEFAULT_PORT_LAT, port_lon: Optional[float] = DEFAULT_PORT_LON) -> "RouteSpec":
        if not data or not isinstance(data, dict) or not data.get("waypoints"):
            spec = cls(waypoints=default_waypoints(port_name, port_lat, port_lon),
                       target_index=int((data or {}).get("target_index") or 0))
            spec.normalize()
            return spec
        spec = cls(
            waypoints=[Waypoint.from_dict(d) for d in data.get("waypoints") or []],
            target_index=int(data.get("target_index") or 0),
            snapshot=data.get("snapshot"),
        )
        if port_name and port_lat is not None and port_lon is not None:
            spec.sync_port(port_name, port_lat, port_lon)
        else:
            spec.normalize()
            if port_name:
                spec.waypoints[-1].name = port_name
        spec.normalize()
        return spec


def default_route_spec(port_name: str = DEFAULT_PORT_NAME, port_lat: Optional[float] = DEFAULT_PORT_LAT,
                       port_lon: Optional[float] = DEFAULT_PORT_LON, target_index: int = 0) -> RouteSpec:
    spec = RouteSpec(waypoints=default_waypoints(port_name, port_lat, port_lon), target_index=target_index)
    spec.normalize()
    return spec


def route_spec_from_settings(settings: Optional[dict] = None) -> RouteSpec:
    settings = settings or {}
    port_name, port_lat, port_lon = port_from_settings(settings)
    raw = settings.get("route")
    if raw and isinstance(raw, dict) and raw.get("waypoints"):
        spec = RouteSpec.from_dict(raw, port_name=port_name, port_lat=port_lat, port_lon=port_lon)
        if settings.get("target_index") is not None and raw.get("target_index") is None:
            spec.target_index = int(settings.get("target_index") or 0)
            spec.normalize()
        return spec
    tidx = int(settings.get("target_index") or 0)
    return default_route_spec(port_name, port_lat, port_lon, tidx)


def save_route_spec_to_settings(settings: dict, spec: RouteSpec) -> None:
    spec.normalize()
    settings["route"] = spec.to_dict()
    settings["target_index"] = spec.target_index
    port = spec.port()
    settings["port_name"] = port.name
    settings["port_lat"] = port.lat
    settings["port_lon"] = port.lon


def immediate_return(spec: RouteSpec) -> str:
    """把尚未到达的站点全部标为已跳过，目标改为返航港。返回历史说明文字。"""
    spec.normalize()
    active = spec.active()
    visited_ids = {w.id for w in active[: spec.target_index]}
    last = None
    for w in reversed(active[: spec.target_index]):
        if w.kind != "port":
            last = w
            break
    pending = [w for w in active[spec.target_index :] if w.kind != "port"]
    if not pending:
        return ""
    spec.take_snapshot()
    for w in spec.waypoints:
        if w.kind != "port" and w.included and w.id not in visited_ids:
            w.included = False
    new_active = spec.active()
    spec.target_index = sum(1 for w in new_active if w.id in visited_ids)
    spec.normalize()
    if last:
        return f"航线变更：{last.number or last.name}后返航"
    return "航线变更：立即返航"


@dataclass
class RouteTarget:
    name: str
    lat: float
    lon: float
    kind: str  # station | port | temp
    number: str
    color: str
    lat_dms: str = ""
    lon_dms: str = ""
    id: str = ""
    included: bool = True


@dataclass
class Leg:
    index: int
    title: str
    start_name: str
    end_name: str
    start_lat: float
    start_lon: float
    end_lat: float
    end_lon: float
    distance_nm: float
    bearing: float
    is_return: bool
    is_done: bool
    is_current: bool

    def duration_text(self, speed_kn: float) -> str:
        return format_eta(self.distance_nm, speed_kn)


def route_targets(port_name: str, port_lat: float, port_lon: float) -> list[RouteTarget]:
    """兼容旧接口：返回默认预定航线（全部点位 + 返航港）。"""
    items = []
    for w in default_waypoints(port_name, port_lat, port_lon):
        items.append(RouteTarget(w.name, w.lat, w.lon, w.kind, w.number, w.color, w.lat_dms, w.lon_dms, w.id, w.included))
    return items


def auto_advance_on_waypoints(
    ship_lat: float, ship_lon: float, target_index: int,
    waypoints: list[Waypoint], arrival_radius_nm: float,
) -> tuple[int, list[str]]:
    """当船舶进入当前（有效）目标到达半径时自动前进。"""
    msgs: list[str] = []
    n = len(waypoints)
    idx = max(0, min(int(target_index), n))
    while idx < n:
        t = waypoints[idx]
        dist_nm = meters_to_nm(geodesic_inverse(ship_lat, ship_lon, t.lat, t.lon)[0])
        if dist_nm <= arrival_radius_nm:
            label = "已返港" if t.kind == "port" else f"已到达 {t.display_label()}"
            msgs.append(label)
            idx += 1
        else:
            break
    return idx, msgs


def auto_advance_target(
    ship_lat: float, ship_lon: float, target_index: int,
    port_name: str, port_lat: float, port_lon: float,
    arrival_radius_nm: float,
) -> tuple[int, list[str]]:
    """兼容旧接口。"""
    return auto_advance_on_waypoints(
        ship_lat, ship_lon, target_index,
        default_waypoints(port_name, port_lat, port_lon),
        arrival_radius_nm,
    )


def _pair_distance(a_lat, a_lon, b_lat, b_lon) -> tuple[float, float]:
    d, azi = geodesic_inverse(a_lat, a_lon, b_lat, b_lon)
    return meters_to_nm(d), azi


@dataclass
class RoutePlan:
    port_name: str
    port_lat: float
    port_lon: float
    arrival_radius_nm: float
    target_index: int
    legs: list[Leg]
    remaining_to_next_nm: float
    remaining_total_nm: float
    remaining_eta_text: str
    eta_back: Optional[datetime]
    target_name: str
    complete: bool
    advance_messages: list[str] = field(default_factory=list)
    spec: Optional["RouteSpec"] = None
    skipped: list[Waypoint] = field(default_factory=list)

    @property
    def planned_total_nm(self) -> float:
        return sum(lg.distance_nm for lg in self.legs if not lg.is_done)

    @property
    def current_is_port(self) -> bool:
        if self.complete or not self.spec:
            return self.complete
        active = self.spec.active()
        if 0 <= self.target_index < len(active):
            return active[self.target_index].kind == "port"
        return False


def _missing_active_labels(spec: RouteSpec) -> list[str]:
    spec.normalize()
    missing = []
    for w in spec.active():
        if w.lat is None or w.lon is None:
            missing.append(w.display_label())
    return missing


def build_route_plan(
    ship_lat: float,
    ship_lon: float,
    speed_kn: float,
    when: datetime,
    port_name: str = DEFAULT_PORT_NAME,
    port_lat: Optional[float] = DEFAULT_PORT_LAT,
    port_lon: Optional[float] = DEFAULT_PORT_LON,
    arrival_radius_nm: float = DEFAULT_ARRIVAL_RADIUS_NM,
    target_index: int = 0,
    auto_advance: bool = True,
    route_spec: Optional[RouteSpec] = None,
) -> RoutePlan:
    if route_spec is not None:
        spec = route_spec.copy()
        if port_lat is not None and port_lon is not None:
            spec.sync_port(port_name or spec.port().name, port_lat, port_lon)
        else:
            spec.normalize()
            if port_name:
                spec.waypoints[-1].name = port_name
        # target_index argument wins only when route_spec was defaulted? Keep spec's index
        # unless caller passed a different one via the explicit arg after constructing a fresh spec.
        # For backward compat, if the caller also passed target_index, prefer the explicit one
        # when route_spec.target_index was not the source. We'll use spec.target_index unless
        # the caller is the old path (route_spec is None).
    else:
        spec = default_route_spec(port_name, port_lat, port_lon, target_index)

    missing = _missing_active_labels(spec)
    if missing:
        raise SetupError(
            "以下位置还没有坐标，请在「修改航线」中填写后再测算：" + "、".join(missing)
        )

    port = spec.port()
    port_name, port_lat, port_lon = port.name, port.lat, port.lon
    targets = spec.active()
    n = len(targets)
    idx = spec.target_index
    msgs: list[str] = []
    if auto_advance:
        idx, msgs = auto_advance_on_waypoints(ship_lat, ship_lon, idx, targets, arrival_radius_nm)
    idx = max(0, min(int(idx), n))
    spec.target_index = idx
    complete = idx >= n

    legs: list[Leg] = []
    for i, tgt in enumerate(targets):
        is_return = tgt.kind == "port"
        is_done = i < idx
        is_current = (not complete) and (i == idx)
        prev_name, prev_lat, prev_lon = (
            ("当前位置", ship_lat, ship_lon) if i == 0 else (targets[i - 1].name, targets[i - 1].lat, targets[i - 1].lon)
        )
        if is_current:
            s_name, s_lat, s_lon = "当前位置", ship_lat, ship_lon
        else:
            s_name, s_lat, s_lon = prev_name, prev_lat, prev_lon
        e_name, e_lat, e_lon = tgt.name, tgt.lat, tgt.lon
        dist, azi = _pair_distance(s_lat, s_lon, e_lat, e_lon)
        if is_done and i == 0 and dist > max(arrival_radius_nm * 4, 2.0):
            dist, azi = 0.0, 0.0
            s_name, s_lat, s_lon = e_name, e_lat, e_lon
        prefix = f"第{i + 1}段"
        title_s = s_name
        # 当前段虽然从船位画线，标题用上一有效站点，便于读成「①→返航港」
        if is_current and i > 0:
            title_s = targets[i - 1].name
        if is_return:
            title = f"{prefix} 返航 {title_s}→{e_name}"
        else:
            title = f"{prefix} {title_s}→{e_name}"
        if is_done:
            plan_s = "当前位置" if i == 0 else targets[i - 1].name
            title = f"{prefix}{' 返航' if is_return else ''} {plan_s}→{e_name}"
        legs.append(Leg(
            index=i + 1, title=title,
            start_name=s_name, end_name=e_name,
            start_lat=s_lat, start_lon=s_lon, end_lat=e_lat, end_lon=e_lon,
            distance_nm=dist, bearing=azi,
            is_return=is_return, is_done=is_done, is_current=is_current,
        ))

    if complete:
        rem_next, rem_total = 0.0, 0.0
        target_name = "已返港"
        eta_txt = "—"
        eta_back = None
    else:
        cur = targets[idx]
        rem_next, _ = _pair_distance(ship_lat, ship_lon, cur.lat, cur.lon)
        rem_total = rem_next
        for j in range(idx + 1, n):
            a, b = targets[j - 1], targets[j]
            rem_total += _pair_distance(a.lat, a.lon, b.lat, b.lon)[0]
        target_name = cur.display_label() if cur.kind != "port" else f"返航 {cur.name}"
        eta_txt = format_eta(rem_total, speed_kn)
        eta_back = None
        if speed_kn and speed_kn > 0:
            eta_back = when + timedelta(hours=rem_total / speed_kn)

    return RoutePlan(
        port_name=port_name, port_lat=port_lat, port_lon=port_lon,
        arrival_radius_nm=arrival_radius_nm, target_index=idx,
        legs=legs, remaining_to_next_nm=rem_next, remaining_total_nm=rem_total,
        remaining_eta_text=eta_txt, eta_back=eta_back, target_name=target_name,
        complete=complete, advance_messages=msgs,
        spec=spec, skipped=spec.skipped(),
    )


# ---------------------------------------------------------------------------
# AIS 数据源（船讯网 / 自定义 HTTP / 手动）
# ---------------------------------------------------------------------------

class AisError(Exception):
    pass


@dataclass
class AisFix:
    lat: float
    lon: float
    name: Optional[str] = None
    sog: Optional[float] = None
    last_time: Optional[str] = None
    source: str = ""


def _json_dig(obj: Any, path: str) -> Any:
    """按点/下标路径取值，如 data.lat、data[0].lng、result.ships.0.lat。"""
    if not path or not str(path).strip():
        raise AisError("未填写 JSON 路径")
    cur = obj
    for part in re.findall(r"[^.\[\]]+", str(path).strip()):
        if cur is None:
            raise AisError(f"JSON 路径无效：{path}")
        if isinstance(cur, list):
            try:
                cur = cur[int(part)]
            except Exception as e:
                raise AisError(f"JSON 路径无效：{path}") from e
        elif isinstance(cur, dict):
            if part in cur:
                cur = cur[part]
            else:
                lowered = {str(k).lower(): k for k in cur.keys()}
                key = lowered.get(part.lower())
                if key is None:
                    raise AisError(f"JSON 中没有字段 {part}（路径 {path}）")
                cur = cur[key]
        else:
            raise AisError(f"JSON 路径无效：{path}")
    return cur


def normalize_ais_latlon(lat: Any, lon: Any) -> tuple[float, float]:
    """将 AIS 经纬度转为十进制度。

    船讯网接口有时给十进制度，旧接口则给整数（单位为百万分之一度）。
    绝对值超出合法范围时按百万分之一度换算，否则按十进制度使用。
    """
    try:
        lat_f, lon_f = float(lat), float(lon)
    except (TypeError, ValueError) as e:
        raise AisError(f"经纬度不是数字：lat={lat!r}, lon={lon!r}") from e
    if abs(lat_f) > 90.0 or abs(lon_f) > 180.0:
        lat_f, lon_f = lat_f / 1_000_000.0, lon_f / 1_000_000.0
    if not -90.0 <= lat_f <= 90.0 or not -180.0 <= lon_f <= 180.0:
        raise AisError(f"经纬度超出范围：{lat_f}, {lon_f}")
    return lat_f, lon_f


def _http_get_json(url: str, timeout: float = 20.0) -> Any:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": f"ShipTracker/{APP_VERSION}", "Accept": "application/json"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            if resp.status and resp.status >= 400:
                raise AisError(f"HTTP {resp.status}")
    except urllib.error.HTTPError as e:
        raise AisError(f"HTTP {e.code}：{e.reason}") from e
    except urllib.error.URLError as e:
        raise AisError(f"网络错误：{e.reason}") from e
    except TimeoutError as e:
        raise AisError("请求超时") from e
    try:
        text = raw.decode("utf-8", errors="replace")
        return json.loads(text)
    except json.JSONDecodeError as e:
        raise AisError("返回内容不是有效 JSON") from e


def fetch_shipxy(api_key: str, mmsi: str) -> AisFix:
    key = (api_key or "").strip()
    mid = (mmsi or "").strip()
    if not key:
        raise AisError("未填写船讯网 API Key")
    if not mid:
        raise AisError("未填写 MMSI")
    url = SHIPXY_V3_URL.format(key=urllib.parse.quote(key, safe=""), mmsi=urllib.parse.quote(mid, safe=""))
    payload = _http_get_json(url)
    if not isinstance(payload, dict):
        raise AisError("船讯网返回格式无法识别")
    status = payload.get("status")
    if status not in (0, "0", None):
        msg = payload.get("msg") or payload.get("message") or f"status={status}"
        raise AisError(f"船讯网返回错误：{msg}")
    data = payload.get("data")
    if isinstance(data, list):
        data = data[0] if data else None
    if not isinstance(data, dict):
        raise AisError("船讯网未返回 data 船位")
    lat = data.get("lat", data.get("latitude"))
    lon = data.get("lng", data.get("lon", data.get("longitude")))
    if lat is None or lon is None:
        raise AisError("船讯网 data 中没有 lat/lng")
    lat_f, lon_f = normalize_ais_latlon(lat, lon)
    sog = data.get("sog", data.get("speed"))
    try:
        sog_f = float(sog) if sog is not None and float(sog) >= 0 else None
        if sog_f is not None and sog_f < 0:
            sog_f = None
    except (TypeError, ValueError):
        sog_f = None
    name = data.get("ship_name") or data.get("ship_cnname") or data.get("name")
    last_time = data.get("last_time") or data.get("lasttime")
    return AisFix(lat=lat_f, lon=lon_f, name=str(name) if name else None,
                  sog=sog_f, last_time=str(last_time) if last_time else None, source="shipxy")


def fetch_custom_url(url_template: str, mmsi: str, api_key: str, lat_path: str, lon_path: str) -> AisFix:
    mid = (mmsi or "").strip()
    key = (api_key or "").strip()
    if not url_template or not url_template.strip():
        raise AisError("未填写自定义 URL")
    try:
        url = url_template.format(mmsi=urllib.parse.quote(mid, safe=""), key=urllib.parse.quote(key, safe=""),
                                  MMSI=urllib.parse.quote(mid, safe=""), KEY=urllib.parse.quote(key, safe=""))
    except Exception as e:
        raise AisError(f"URL 模板无效：{e}") from e
    payload = _http_get_json(url)
    lat = _json_dig(payload, lat_path or "data.lat")
    lon = _json_dig(payload, lon_path or "data.lng")
    lat_f, lon_f = normalize_ais_latlon(lat, lon)
    name = None
    sog = None
    last_time = None
    try:
        name = _json_dig(payload, "data.ship_name")
    except AisError:
        pass
    return AisFix(lat=lat_f, lon=lon_f, name=str(name) if name else None,
                  sog=sog, last_time=last_time, source="custom")


def fetch_ais(settings: dict) -> AisFix:
    ais = (settings or {}).get("ais") or {}
    source = str(ais.get("source") or "manual").lower()
    if source == "shipxy":
        return fetch_shipxy(ais.get("api_key") or "", ais.get("mmsi") or "")
    if source == "custom":
        return fetch_custom_url(
            ais.get("custom_url") or "",
            ais.get("mmsi") or "",
            ais.get("api_key") or "",
            ais.get("lat_path") or "data.lat",
            ais.get("lon_path") or "data.lng",
        )
    raise AisError("当前为手动输入模式，请填写坐标或改选数据源")



# ---------------------------------------------------------------------------
# 中文字体
# ---------------------------------------------------------------------------

_CJK_PROP = None
_CJK_NAME = None


def _candidate_font_files() -> Iterable[Path]:
    yield BUNDLED_FONT
    home = Path.home()
    for pth in (
        Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
        Path("/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc"),
        Path("/usr/share/fonts/opentype/noto/NotoSansCJKsc-Regular.otf"),
        Path("C:/Windows/Fonts/msyh.ttc"),
        Path("C:/Windows/Fonts/msyh.ttf"),
        Path("C:/Windows/Fonts/simhei.ttf"),
        Path("C:/Windows/Fonts/simsun.ttc"),
        Path("/System/Library/Fonts/PingFang.ttc"),
        Path("/System/Library/Fonts/STHeiti Light.ttc"),
        Path("/Library/Fonts/Arial Unicode.ttf"),
        home / "Library/Fonts/NotoSansCJKsc-Regular.otf",
    ):
        yield pth


def setup_cjk_font():
    global _CJK_PROP, _CJK_NAME
    if _CJK_PROP is not None:
        return _CJK_PROP
    import matplotlib
    matplotlib.rcParams["axes.unicode_minus"] = False
    from matplotlib.font_manager import FontProperties, fontManager

    chosen = None
    for path in _candidate_font_files():
        if path and path.is_file():
            chosen = path
            break
    if chosen is not None:
        try:
            if chosen.suffix.lower() != ".ttc":
                fontManager.addfont(str(chosen))
        except Exception:
            pass
        _CJK_PROP = FontProperties(fname=str(chosen))
        try:
            _CJK_NAME = _CJK_PROP.get_name()
            matplotlib.rcParams["font.family"] = "sans-serif"
            matplotlib.rcParams["font.sans-serif"] = [
                _CJK_NAME, "Noto Sans CJK SC", "Microsoft YaHei", "SimHei",
                "PingFang SC", "Source Han Sans SC", "WenQuanYi Micro Hei",
                "Arial Unicode MS", "DejaVu Sans",
            ]
        except Exception:
            pass
        return _CJK_PROP
    _CJK_PROP = FontProperties()
    matplotlib.rcParams["font.sans-serif"] = [
        "Noto Sans CJK SC", "Microsoft YaHei", "SimHei", "PingFang SC",
        "Source Han Sans SC", "WenQuanYi Micro Hei", "Arial Unicode MS", "DejaVu Sans",
    ]
    return _CJK_PROP


def fp(size: float, weight: str = "normal"):
    prop = setup_cjk_font().copy()
    prop.set_size(size)
    try:
        prop.set_weight(weight)
    except Exception:
        pass
    return prop


# ---------------------------------------------------------------------------
# 测算报告
# ---------------------------------------------------------------------------

@dataclass
class StationResult:
    station: Station
    distance_m: float
    bearing: float
    dlat_min: float
    dlon_min: float
    is_nearest: bool = False
    is_visited: bool = False
    is_target: bool = False
    is_skipped: bool = False

    @property
    def distance_nm(self) -> float:
        return meters_to_nm(self.distance_m)

    @property
    def distance_km(self) -> float:
        return meters_to_km(self.distance_m)


@dataclass
class FixReport:
    ship_name: str
    ship_lat: float
    ship_lon: float
    speed_kn: float
    when: datetime
    results: list[StationResult] = field(default_factory=list)
    route: Optional[RoutePlan] = None

    @property
    def nearest(self) -> Optional[StationResult]:
        for r in self.results:
            if r.is_nearest:
                return r
        return self.results[0] if self.results else None


def compute_report(
    ship_lat: float,
    ship_lon: float,
    speed_kn: float = EXAMPLE_SPEED_KN,
    ship_name: str = EXAMPLE_SHIP_NAME,
    when: Optional[datetime] = None,
    port_name: str = DEFAULT_PORT_NAME,
    port_lat: Optional[float] = DEFAULT_PORT_LAT,
    port_lon: Optional[float] = DEFAULT_PORT_LON,
    arrival_radius_nm: float = DEFAULT_ARRIVAL_RADIUS_NM,
    target_index: int = 0,
    auto_advance: bool = True,
    route_spec: Optional[RouteSpec] = None,
) -> FixReport:
    when = when or datetime.now(LOCAL_TZ)
    route = build_route_plan(
        ship_lat, ship_lon, speed_kn, when,
        port_name, port_lat, port_lon, arrival_radius_nm, target_index, auto_advance,
        route_spec=route_spec,
    )
    results: list[StationResult] = []
    for w in (route.spec.waypoints if route.spec else []):
        if w.kind != "station" or w.lat is None or w.lon is None:
            continue
        st = Station(
            w.name, w.lat, w.lon,
            w.lat_dms or format_dm(lat=w.lat),
            w.lon_dms or format_dm(lon=w.lon),
            w.color, w.number,
        )
        dist_m, azi = geodesic_inverse(ship_lat, ship_lon, st.lat, st.lon)
        results.append(StationResult(
            station=st, distance_m=dist_m, bearing=azi,
            dlat_min=(st.lat - ship_lat) * 60.0,
            dlon_min=(st.lon - ship_lon) * 60.0,
        ))
    if results:
        nearest = min(results, key=lambda r: r.distance_m)
        nearest.is_nearest = True
    active = route.spec.active() if route.spec else []
    id_to_idx = {w.id: i for i, w in enumerate(active)}
    for r in results:
        wp = None
        if route.spec:
            wp = next((w for w in route.spec.waypoints if w.kind == "station" and w.name == r.station.name), None)
        if wp is not None and not wp.included:
            r.is_skipped = True
            r.is_visited = False
            r.is_target = False
        elif wp is not None and wp.id in id_to_idx:
            i = id_to_idx[wp.id]
            r.is_skipped = False
            r.is_visited = i < route.target_index
            r.is_target = (not route.complete) and (i == route.target_index)
        else:
            # 不在计划中的固定点位：按旧逻辑仅作距离参考
            r.is_skipped = False
    return FixReport(
        ship_name=ship_name.strip() or EXAMPLE_SHIP_NAME,
        ship_lat=ship_lat, ship_lon=ship_lon, speed_kn=speed_kn, when=when,
        results=results, route=route,
    )


# ---------------------------------------------------------------------------
# 航线图
# ---------------------------------------------------------------------------

def _chart_pixel_size(fig) -> tuple[float, float]:
    dpi = float(fig.get_dpi() or 100.0)
    return fig.get_figwidth() * dpi, fig.get_figheight() * dpi


def _chart_should_be_compact(fig) -> bool:
    pw, ph = _chart_pixel_size(fig)
    return ph < 580 or pw < 820


def _chart_font_scale(fig, compact: bool) -> float:
    pw, ph = _chart_pixel_size(fig)
    if compact:
        return max(0.68, min(1.05, min(pw / 880.0, ph / 400.0)))
    return max(0.90, min(1.20, min(pw / 1200.0, ph / 800.0)))


def _fit_geo_axes(ax, lats: list[float], lons: list[float]) -> tuple[float, float, float, float]:
    """把地图范围调到填满坐标轴，同时保持测地线长宽比（不在右侧留白）。"""
    pad_lat = max(0.10, (max(lats) - min(lats)) * 0.18)
    pad_lon = max(0.12, (max(lons) - min(lons)) * 0.35)
    ymin, ymax = min(lats) - pad_lat, max(lats) + pad_lat
    mean_lat = (ymin + ymax) / 2.0
    geo_aspect = 1.0 / max(0.2, math.cos(math.radians(mean_lat)))
    clon = (min(lons) + max(lons)) / 2.0
    lon_span0 = max((max(lons) - min(lons)) + 2 * pad_lon, 0.55)
    ax.set_xlim(clon - lon_span0 / 2.0, clon + lon_span0 / 2.0)
    ax.set_ylim(ymin, ymax)
    ax.set_aspect(geo_aspect, adjustable="datalim")
    xmin, xmax = ax.get_xlim()
    ymin, ymax = ax.get_ylim()
    return xmin, xmax, ymin, ymax


def show_placeholder_chart(fig) -> None:
    """启动时没有坐标，画说明文字，不放任何经纬度。"""
    setup_cjk_font()
    fig.clear()
    fig.set_facecolor(FIG_FACE)
    ax = fig.add_subplot(111)
    ax.set_axis_off()
    ax.set_xlim(0, 1)
    ax.set_ylim(0, 1)
    ax.text(
        0.5, 0.55,
        "请填写您自己的船位、点位和返航港\n程序不预置任何地点或坐标",
        ha="center", va="center", fontproperties=fp(14), color="#3a342c",
    )
    ax.text(
        0.5, 0.34,
        "点「修改航线」填写点位与返航港，再点「更新位置」。",
        ha="center", va="center", fontproperties=fp(10), color="#6a6258",
    )


def render_chart(fig, report: FixReport, compact: Optional[bool] = None) -> None:
    from matplotlib.patches import FancyArrowPatch, Polygon
    from matplotlib.ticker import FuncFormatter
    from matplotlib.gridspec import GridSpec

    setup_cjk_font()
    if compact is None:
        compact = _chart_should_be_compact(fig)
    scale = _chart_font_scale(fig, compact)
    dpi = float(fig.get_dpi() or 100.0)
    pw, ph = _chart_pixel_size(fig)

    fig.clear()
    fig.set_facecolor(FIG_FACE)
    try:
        fig.set_layout_engine("none")
    except Exception:
        pass

    def S(size: float) -> float:
        return max(5.5, size * scale)

    # 标题占位：按像素留出行距，避免标题与副标题叠在一起
    title_pt = S(13.0 if compact else 16.0)
    sub_pt = S(8.0 if compact else 9.5)
    method_pt = S(7.0 if compact else 8.0)
    title_px = title_pt * dpi / 72.0 * 1.35
    sub_px = sub_pt * dpi / 72.0 * 1.35
    gap_px = 3.0 if compact else 4.0
    pad_top_px = 5.0 if compact else 8.0
    header_px = pad_top_px + title_px + gap_px + sub_px + 4.0
    header_frac = min(0.28, max(0.11, header_px / max(ph, 1.0)))
    y_title = 1.0 - pad_top_px / max(ph, 1.0)
    y_sub = y_title - (title_px + gap_px) / max(ph, 1.0)
    axes_top = 1.0 - header_frac

    nlegs = len(report.route.legs) if report.route else 0
    if compact:
        ax = fig.add_subplot(111)
        card_axes = []
        ax_total = None
    else:
        ncols = max(1, min(6, nlegs or 1))
        gs = GridSpec(
            3, ncols, figure=fig,
            height_ratios=[5.15, 1.05, 0.48],
            hspace=0.16, wspace=0.05,
            left=0.07, right=0.985, top=min(0.88, axes_top - 0.01), bottom=0.045,
        )
        ax = fig.add_subplot(gs[0, :])
        card_axes = [fig.add_subplot(gs[1, i]) for i in range(ncols)]
        ax_total = fig.add_subplot(gs[2, :])

    ship_lat, ship_lon = report.ship_lat, report.ship_lon
    route = report.route
    points: list[tuple[float, float]] = [(ship_lat, ship_lon)]
    for r in report.results:
        if r.station.lat is not None and r.station.lon is not None:
            points.append((r.station.lat, r.station.lon))
    if route:
        if route.port_lat is not None and route.port_lon is not None:
            points.append((route.port_lat, route.port_lon))
        if route.spec:
            for w in route.spec.waypoints:
                if w.lat is not None and w.lon is not None:
                    points.append((w.lat, w.lon))
    lats = [p[0] for p in points]
    lons = [p[1] for p in points]

    ax.set_facecolor(SEA_COLOR)
    ax.set_xlabel("经度", fontproperties=fp(S(9 if compact else 10)))
    ax.set_ylabel("纬度", fontproperties=fp(S(9 if compact else 10)))

    def _fmt_lon(x, _pos):
        return f"{abs(x):.2f}°{'E' if x >= 0 else 'W'}"

    def _fmt_lat(y, _pos):
        return f"{abs(y):.2f}°{'N' if y >= 0 else 'S'}"

    ax.xaxis.set_major_formatter(FuncFormatter(_fmt_lon))
    ax.yaxis.set_major_formatter(FuncFormatter(_fmt_lat))
    tick_pt = S(7.2 if compact else 8.5)
    for label in ax.get_xticklabels() + ax.get_yticklabels():
        label.set_fontproperties(fp(tick_pt))
    ax.tick_params(axis="both", which="major", labelsize=tick_pt, pad=2 if compact else 3)

    if compact:
        # 明确边距，让地图横向铺满画布（tight_layout 往往会在右侧留下空白）
        fig.subplots_adjust(left=0.08, right=0.98, top=max(0.62, axes_top - 0.01), bottom=0.13)
        try:
            fig.tight_layout(rect=(0.0, 0.0, 1.0, axes_top), pad=0.15)
        except Exception:
            pass
        # 再次拉满右侧，避免 set_aspect 或 tight_layout 收缩后留白
        pos = ax.get_position()
        ax.set_position([pos.x0, pos.y0, max(0.20, 0.98 - pos.x0), pos.height])

    xmin, xmax, ymin, ymax = _fit_geo_axes(ax, lats, lons)

    # 只在当前视野北侧画一条示意带，不使用任何真实岸线坐标。
    lat_span = max(ymax - ymin, 1e-6)
    coast_y = ymax - lat_span * 0.18
    land_xy = [(xmin, ymax), (xmin, coast_y), (xmax, coast_y), (xmax, ymax)]
    ax.add_patch(Polygon(land_xy, closed=True, facecolor=LAND_COLOR, edgecolor="none", zorder=0, clip_on=True))
    ax.plot([xmin, xmax], [coast_y, coast_y], color=COAST_COLOR, lw=1.3 if compact else 1.6, zorder=2, solid_capstyle="round")
    ax.annotate(
        "岸线（示意）" if compact else "岸线（示意，非精确）",
        xy=((xmin + xmax) / 2.0, coast_y), xytext=(0, 8 if compact else 10),
        textcoords="offset points", ha="center", va="bottom", color=COAST_COLOR,
        fontproperties=fp(S(7 if compact else 8)), zorder=3,
        bbox=dict(boxstyle="round,pad=0.12", fc=LAND_COLOR, ec="none", alpha=0.9),
    )

    ax.grid(True, color=GRID_COLOR, linewidth=0.8, alpha=0.9, zorder=1)
    ax.set_axisbelow(True)
    for spine in ax.spines.values():
        spine.set_color("#b0a48d")
        spine.set_linewidth(0.8)

    # 计划航线：实线去程、虚线返航，编号航段
    if route:
        for lg in route.legs:
            color = DONE_COLOR if lg.is_done else ("#1a1a1a" if lg.is_current else "#4a4a4a")
            lw = (2.0 if compact else 2.4) if lg.is_current else (1.05 if lg.is_done else 1.5)
            ls = (0, (6, 3.5)) if lg.is_return else "-"
            ax.plot(
                [lg.start_lon, lg.end_lon], [lg.start_lat, lg.end_lat],
                color=color, lw=lw, ls=ls, zorder=4, solid_capstyle="round",
            )
            arrow = FancyArrowPatch(
                (lg.start_lon, lg.start_lat), (lg.end_lon, lg.end_lat),
                arrowstyle="-|>", mutation_scale=11 if lg.is_current else 9,
                lw=0, color=color, shrinkA=4, shrinkB=8, zorder=5,
            )
            ax.add_patch(arrow)
            mx = lg.start_lon * 0.45 + lg.end_lon * 0.55
            my = lg.start_lat * 0.45 + lg.end_lat * 0.55
            ax.annotate(
                f"{circled_number(lg.index)}", xy=(mx, my), xytext=(7, 3), textcoords="offset points",
                fontproperties=fp(S(7.5 if compact else 8), "bold"), color=color, zorder=6,
                bbox=dict(boxstyle="round,pad=0.1", fc="#f7fafc", ec="none", alpha=0.85),
            )

    for i, r in enumerate(report.results):
        st = r.station
        if r.is_skipped:
            ax.scatter(
                [st.lon], [st.lat], s=48 if compact else 64, facecolors="none",
                edgecolors=SKIP_COLOR, linewidths=1.5, zorder=7, alpha=0.9,
            )
            mark = f"{st.number}{st.name}  已跳过"
            lab_color, lab_ec = SKIP_COLOR, "#d4d0c8"
        else:
            color = DONE_COLOR if r.is_visited else st.color
            ax.scatter([st.lon], [st.lat], s=48 if compact else 64, c=color, edgecolors="white", linewidths=1.0, zorder=7)
            mark = f"{st.number}{st.name}"
            if r.is_visited:
                mark = f"{st.number}{st.name}  已到达"
            elif r.is_target:
                mark = f"{st.number}{st.name}  当前目标"
            lab_color = DONE_COLOR if r.is_visited else "#1f1f1f"
            lab_ec = "#c9a227" if r.is_target else ("#d0d0d0" if r.is_visited else "#e0d8c8")
        ox, oy = (8, 10 if i % 2 == 0 else -14)
        ax.annotate(
            mark, xy=(st.lon, st.lat), xytext=(ox, oy), textcoords="offset points",
            fontproperties=fp(S(8 if compact else 9), "medium"), color=lab_color,
            zorder=8,
            bbox=dict(boxstyle="round,pad=0.15", fc="white", ec=lab_ec, alpha=0.9),
        )

    # 临时目的地（菱形，紫色）
    if route and route.spec:
        for w in route.spec.waypoints:
            if w.kind != "temp":
                continue
            is_cur = False
            is_vis = False
            if w.included:
                act = route.spec.active()
                try:
                    wi = next(i for i, a in enumerate(act) if a.id == w.id)
                    is_vis = wi < route.target_index
                    is_cur = (not route.complete) and wi == route.target_index
                except StopIteration:
                    pass
            if not w.included:
                ax.scatter(
                    [w.lon], [w.lat], s=56 if compact else 72, marker="D",
                    facecolors="none", edgecolors=SKIP_COLOR, linewidths=1.4, zorder=7,
                )
                mark, lab_color, lab_ec = f"临 {w.name}  已跳过", SKIP_COLOR, "#d4d0c8"
            else:
                ax.scatter(
                    [w.lon], [w.lat], s=56 if compact else 72, marker="D",
                    c=DONE_COLOR if is_vis else TEMP_COLOR, edgecolors="white", linewidths=1.1, zorder=7,
                )
                mark = f"临 {w.name}"
                if is_vis:
                    mark += "  已到达"
                elif is_cur:
                    mark += "  当前目标"
                lab_color = DONE_COLOR if is_vis else TEMP_COLOR
                lab_ec = "#c9a227" if is_cur else ("#d0d0d0" if is_vis else "#e0d0f0")
            ax.annotate(
                mark, xy=(w.lon, w.lat), xytext=(10, -14), textcoords="offset points",
                fontproperties=fp(S(8 if compact else 9), "medium"), color=lab_color,
                zorder=8,
                bbox=dict(boxstyle="round,pad=0.15", fc="white", ec=lab_ec, alpha=0.9),
            )

    if route:
        ax.scatter(
            [route.port_lon], [route.port_lat], s=70 if compact else 90, marker="s",
            c=PORT_COLOR if not route.complete else DONE_COLOR,
            edgecolors="white", linewidths=1.1, zorder=8,
        )
        port_label = f"{route.port_name}  出发/返回"
        if route.complete:
            port_label += "  已到达"
        elif route.current_is_port:
            port_label += "  当前目标"
        ax.annotate(
            port_label, xy=(route.port_lon, route.port_lat),
            xytext=(-14, 10), textcoords="offset points", ha="right", va="bottom",
            fontproperties=fp(S(8 if compact else 9), "medium"), color=PORT_COLOR, zorder=9,
            bbox=dict(boxstyle="round,pad=0.16", fc="white", ec="#e6d2b8", alpha=0.9),
        )

    ax.scatter(
        [ship_lon], [ship_lat], s=72 if compact else 90, c=SHIP_COLOR, marker="o",
        edgecolors="white", linewidths=1.3, zorder=10,
    )
    ax.annotate(
        report.ship_name, xy=(ship_lon, ship_lat), xytext=(10, -14),
        textcoords="offset points", fontproperties=fp(S(8.5 if compact else 9.5), "medium"),
        color=SHIP_COLOR, zorder=11,
        bbox=dict(boxstyle="round,pad=0.16", fc="white", ec="#f0d0d0", alpha=0.9),
    )

    _draw_north_arrow(ax, scale=scale, compact=compact)

    title = f"{report.ship_name}  —  点位航线图"
    x0 = 0.06 if compact else 0.07
    method = "WGS84 测地线" if _HAS_GEODESIC else "大圆（haversine）"
    # 标题与方法都靠左/跟在标题后，避免右对齐文字被裁切
    fig.text(x0, y_title, title, fontproperties=fp(title_pt, "bold"), color="#1c1c1c", ha="left", va="top")
    sub = format_when(report.when)
    if not compact:
        sub += f"    {method}"
    if route:
        sub += f"    当前目标：{route.target_name}    剩余 {route.remaining_total_nm:.1f} 海里"
    fig.text(x0, y_sub, sub, fontproperties=fp(sub_pt), color="#5a564c", ha="left", va="top")

    if not compact:
        if route:
            for i, ax_c in enumerate(card_axes):
                if i < len(route.legs):
                    _draw_leg_card(ax_c, route.legs[i], report.speed_kn)
                else:
                    ax_c.axis("off")
            _draw_total_banner(ax_total, route, report.speed_kn)
        else:
            for ax_c in card_axes:
                ax_c.axis("off")
            if ax_total is not None:
                ax_total.axis("off")
        speed_txt = f"{report.speed_kn:g}"
        footnote = (
            f"测算口径：平均航速 {speed_txt} 节；距离为坐标间大圆距离，"
            "未计靠离泊、海况及实际航道影响。岸线为示意。"
        )
        fig.text(0.07, 0.008, footnote, fontproperties=fp(S(6.8)), color="#6a655c", ha="left", va="bottom")

    def _align_edge_ticks(_event=None):
        # 对落在坐标轴范围内的首、末刻度向内对齐（locator 常会多出一个轴外刻度）
        xmin, xmax = ax.get_xlim()
        labs = list(ax.get_xticklabels())
        ticks = list(ax.get_xticks())
        visible = []
        for lab, tick in zip(labs, ticks):
            lab.set_fontproperties(fp(tick_pt))
            lab.set_horizontalalignment("center")
            if xmin - 1e-8 <= float(tick) <= xmax + 1e-8:
                visible.append(lab)
        if not visible:
            return
        visible[0].set_horizontalalignment("left")
        if len(visible) > 1:
            visible[-1].set_horizontalalignment("right")

    _align_edge_ticks()
    fig.canvas.mpl_connect("draw_event", _align_edge_ticks)


def _draw_north_arrow(ax, scale: float = 1.0, compact: bool = False) -> None:
    """在地图坐标轴内部（axes 比例坐标）绘制指北针，避免 inset 超出被裁切。"""
    from matplotlib.patches import FancyBboxPatch, Polygon

    # 略离开上、右边缘，保证完整落在框内
    x0, y0, w, h = (0.78, 0.68, 0.12, 0.27) if compact else (0.86, 0.70, 0.10, 0.26)
    ax.add_patch(FancyBboxPatch(
        (x0, y0), w, h, boxstyle="round,pad=0.008,rounding_size=0.015",
        facecolor="white", edgecolor="#c9c2b4", linewidth=0.7, alpha=0.92,
        transform=ax.transAxes, zorder=20, clip_on=True,
    ))
    cx = x0 + w / 2.0
    top = y0 + h * 0.78
    mid = y0 + h * 0.38
    bot = y0 + h * 0.18
    left, right = x0 + w * 0.22, x0 + w * 0.78
    ax.add_patch(Polygon(
        [[cx, top], [left, mid], [cx, mid + 0.02]], closed=True,
        facecolor="#222222", edgecolor="#222222", lw=0.4,
        transform=ax.transAxes, zorder=21, clip_on=True,
    ))
    ax.add_patch(Polygon(
        [[cx, top], [right, mid], [cx, mid + 0.02]], closed=True,
        facecolor="#f7f4ee", edgecolor="#222222", lw=0.5,
        transform=ax.transAxes, zorder=21, clip_on=True,
    ))
    ax.plot([cx, cx], [bot, mid + 0.02], color="#222222", lw=1.2, solid_capstyle="round",
            transform=ax.transAxes, zorder=21, clip_on=True)
    ax.text(cx, y0 + h * 0.82, "北", ha="center", va="bottom", transform=ax.transAxes,
            fontproperties=fp(max(6.0, 7.5 * scale), "bold"), color="#222222", zorder=22, clip_on=True)



def _draw_leg_card(ax_c, leg: Leg, speed_kn: float) -> None:
    from matplotlib.patches import FancyBboxPatch

    ax_c.set_xlim(0, 1)
    ax_c.set_ylim(0, 1)
    ax_c.axis("off")
    ax_c.set_facecolor(FIG_FACE)
    if leg.is_current:
        face, edge, lw = "#fff8e8", "#c9a227", 2.0
        title_color = "#8a5a00"
    elif leg.is_done:
        face, edge, lw = "#f3f3f1", "#c0bcb4", 1.2
        title_color = DONE_COLOR
    else:
        face, edge, lw = "#ffffff", "#8a7350" if leg.is_return else "#4a4a4a", 1.3
        title_color = PORT_COLOR if leg.is_return else "#222222"

    ax_c.add_patch(FancyBboxPatch(
        (0.03, 0.06), 0.94, 0.88, boxstyle="round,pad=0.02,rounding_size=0.08",
        facecolor=face, edgecolor=edge, linewidth=lw,
        transform=ax_c.transAxes, clip_on=False,
    ))
    ax_c.text(0.08, 0.74, leg.title, fontproperties=fp(7.6, "bold"), color=title_color,
              va="center", ha="left", transform=ax_c.transAxes)
    if leg.is_done:
        line2 = "已到达"
        if leg.distance_nm > 0.05:
            line2 = f"已到达  ·  {leg.distance_nm:.1f} 海里"
    else:
        eta = leg.duration_text(speed_kn)
        line2 = f"{leg.distance_nm:.1f} 海里"
        if eta != "—":
            line2 += f"  ·  {eta}"
        else:
            line2 += "  ·  航速为 0，未估时"
    ax_c.text(0.08, 0.36, line2, fontproperties=fp(8.8), color="#222222" if not leg.is_done else DONE_COLOR,
              va="center", ha="left", transform=ax_c.transAxes)
    style = "返航（虚线）" if leg.is_return else "去程"
    ax_c.text(0.08, 0.16, style, fontproperties=fp(6.8), color="#888888",
              va="center", ha="left", transform=ax_c.transAxes)


def _draw_total_banner(ax_t, route: RoutePlan, speed_kn: float) -> None:
    from matplotlib.patches import FancyBboxPatch

    ax_t.set_xlim(0, 1)
    ax_t.set_ylim(0, 1)
    ax_t.axis("off")
    ax_t.set_facecolor(FIG_FACE)
    ax_t.add_patch(FancyBboxPatch(
        (0.0, 0.12), 1.0, 0.78, boxstyle="round,pad=0.01,rounding_size=0.08",
        facecolor="#fffdf7", edgecolor="#c9a227", linewidth=1.3,
        transform=ax_t.transAxes, clip_on=False,
    ))
    if route.complete:
        text = "全程已完成  ·  已返港"
    else:
        parts = [f"全程剩余 {route.remaining_total_nm:.1f} 海里"]
        if route.remaining_eta_text != "—":
            parts.append(f"预计用时 {route.remaining_eta_text}")
        if route.eta_back is not None:
            parts.append(f"预计返港 {format_when_short(route.eta_back)}")
        parts.append(f"距下一站 {route.remaining_to_next_nm:.1f} 海里（{route.target_name}）")
        text = "  ·  ".join(parts)
    ax_t.text(0.02, 0.50, text, fontproperties=fp(9, "bold"), color="#3a2a10",
              va="center", ha="left", transform=ax_t.transAxes)


def save_chart(report: FixReport, path: Path, dpi: int = 150, figsize=(12.0, 8.8)) -> Path:
    from matplotlib.figure import Figure

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fig = Figure(figsize=figsize, dpi=dpi)
    render_chart(fig, report, compact=False)
    fig.savefig(path, dpi=dpi, facecolor=fig.get_facecolor())
    return path


# ---------------------------------------------------------------------------
# 历史记录
# ---------------------------------------------------------------------------

HISTORY_FIELDS = [
    "时间", "时区", "船名", "纬度", "经度", "纬度十进制度", "经度十进制度", "航速_节",
    "最近点位", "当前目标", "距下一站_海里", "剩余全程_海里",
]


def history_fieldnames(rows: list[dict]) -> list[str]:
    """固定列在前，各点位距离列按当次记录里的名称追加，不预置点位名。"""
    fields = list(HISTORY_FIELDS)
    seen = set(fields)
    for row in rows:
        for key in row:
            if key not in seen:
                seen.add(key)
                fields.append(key)
    return fields



def _dib_bytes_from_image(im) -> bytes:
    """PIL Image → CF_DIB 所需的 DIB（BITMAPINFOHEADER + 像素，不含 BMP 文件头）。"""
    import io
    from PIL import Image
    if not isinstance(im, Image.Image):
        raise TypeError("需要 PIL Image")
    buf = io.BytesIO()
    im.convert("RGB").save(buf, format="BMP")
    data = buf.getvalue()
    if len(data) <= 14:
        raise ValueError("BMP 数据过短")
    return data[14:]


def copy_image_to_windows_clipboard(im) -> None:
    """把图片以 CF_DIB 放入 Windows 剪贴板（只用 ctypes，不依赖 pywin32）。"""
    import ctypes
    from ctypes import wintypes

    dib = _dib_bytes_from_image(im)
    CF_DIB = 8
    GMEM_MOVEABLE = 0x0002

    kernel32 = ctypes.windll.kernel32
    user32 = ctypes.windll.user32

    kernel32.GlobalAlloc.restype = ctypes.c_void_p
    kernel32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
    user32.OpenClipboard.argtypes = [ctypes.c_void_p]
    user32.OpenClipboard.restype = ctypes.c_int
    user32.EmptyClipboard.restype = ctypes.c_int
    user32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
    user32.SetClipboardData.restype = ctypes.c_void_p
    user32.CloseClipboard.restype = ctypes.c_int

    handle = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(dib))
    if not handle:
        raise OSError("GlobalAlloc 失败")
    locked = kernel32.GlobalLock(handle)
    if not locked:
        kernel32.GlobalFree(handle)
        raise OSError("GlobalLock 失败")
    ctypes.memmove(locked, dib, len(dib))
    kernel32.GlobalUnlock(handle)
    if not user32.OpenClipboard(None):
        kernel32.GlobalFree(handle)
        raise OSError("OpenClipboard 失败")
    try:
        user32.EmptyClipboard()
        if not user32.SetClipboardData(CF_DIB, handle):
            kernel32.GlobalFree(handle)
            raise OSError("SetClipboardData 失败")
        handle = None  # 剪贴板接管内存
    finally:
        user32.CloseClipboard()


def copy_image_to_clipboard(im) -> None:
    """复制到系统剪贴板：Windows 用 CF_DIB，其它平台尽量用 xclip/wl-copy。"""
    if sys.platform == "win32":
        copy_image_to_windows_clipboard(im)
        return
    import shutil
    import subprocess
    import tempfile
    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
        path = tmp.name
    try:
        im.save(path, format="PNG")
        if shutil.which("xclip"):
            subprocess.run(
                ["xclip", "-selection", "clipboard", "-t", "image/png", "-i", path],
                check=True, timeout=10,
            )
            return
        if shutil.which("wl-copy"):
            subprocess.run(["wl-copy", "--type", "image/png"], stdin=open(path, "rb"), check=True, timeout=10)
            return
    finally:
        try:
            Path(path).unlink(missing_ok=True)
        except Exception:
            pass
    raise RuntimeError("当前系统无法写入图片剪贴板（需要 Windows 或 xclip/wl-copy）。")


def _windows_window_rect(root) -> Optional[tuple[int, int, int, int, int]]:
    """返回 (hwnd, left, top, right, bottom)，屏幕物理像素。失败则 None。"""
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.windll.user32
        hwnd = 0
        try:
            hwnd = int(root.wm_frame(), 16)
        except Exception:
            hwnd = 0
        if not hwnd:
            hwnd = int(root.winfo_id())
        rect = wintypes.RECT()
        if not user32.GetWindowRect(ctypes.c_void_p(hwnd), ctypes.byref(rect)):
            return None
        return hwnd, int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)
    except Exception:
        return None


def _grab_window_printwindow(hwnd: int, width: int, height: int):
    """用 PrintWindow 抓取窗口客户区/整窗位图。"""
    import ctypes
    from ctypes import wintypes
    from PIL import Image

    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32

    class BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [
            ("biSize", wintypes.DWORD),
            ("biWidth", ctypes.c_long),
            ("biHeight", ctypes.c_long),
            ("biPlanes", wintypes.WORD),
            ("biBitCount", wintypes.WORD),
            ("biCompression", wintypes.DWORD),
            ("biSizeImage", wintypes.DWORD),
            ("biXPelsPerMeter", ctypes.c_long),
            ("biYPelsPerMeter", ctypes.c_long),
            ("biClrUsed", wintypes.DWORD),
            ("biClrImportant", wintypes.DWORD),
        ]

    hwnd_dc = user32.GetWindowDC(ctypes.c_void_p(hwnd))
    if not hwnd_dc:
        return None
    mem_dc = gdi32.CreateCompatibleDC(ctypes.c_void_p(hwnd_dc))
    hbmp = gdi32.CreateCompatibleBitmap(ctypes.c_void_p(hwnd_dc), width, height)
    prev = gdi32.SelectObject(ctypes.c_void_p(mem_dc), ctypes.c_void_p(hbmp))
    try:
        PW_RENDERFULLCONTENT = 2
        ok = user32.PrintWindow(ctypes.c_void_p(hwnd), ctypes.c_void_p(mem_dc), PW_RENDERFULLCONTENT)
        if not ok:
            ok = user32.PrintWindow(ctypes.c_void_p(hwnd), ctypes.c_void_p(mem_dc), 0)
        if not ok:
            SRCCOPY = 0x00CC0020
            screen_dc = user32.GetDC(None)
            try:
                wr = wintypes.RECT()
                user32.GetWindowRect(ctypes.c_void_p(hwnd), ctypes.byref(wr))
                gdi32.BitBlt(
                    ctypes.c_void_p(mem_dc), 0, 0, width, height,
                    ctypes.c_void_p(screen_dc), wr.left, wr.top, SRCCOPY,
                )
            finally:
                user32.ReleaseDC(None, ctypes.c_void_p(screen_dc))
        bmi = BITMAPINFOHEADER()
        bmi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.biWidth = width
        bmi.biHeight = -height
        bmi.biPlanes = 1
        bmi.biBitCount = 32
        bmi.biCompression = 0
        buf = ctypes.create_string_buffer(width * height * 4)
        # BITMAPINFO = header + optional palette; header is enough for 32bpp
        got = gdi32.GetDIBits(
            ctypes.c_void_p(mem_dc), ctypes.c_void_p(hbmp),
            0, height, buf, ctypes.byref(bmi), 0,
        )
        if not got:
            return None
        im = Image.frombuffer("RGBX", (width, height), buf, "raw", "BGRX", 0, 1)
        return im.convert("RGB")
    finally:
        gdi32.SelectObject(ctypes.c_void_p(mem_dc), ctypes.c_void_p(prev))
        gdi32.DeleteObject(ctypes.c_void_p(hbmp))
        gdi32.DeleteDC(ctypes.c_void_p(mem_dc))
        user32.ReleaseDC(ctypes.c_void_p(hwnd), ctypes.c_void_p(hwnd_dc))


def grab_app_window_image(root):
    """截取整个程序窗口（含标题栏，若可得）。返回 PIL Image。"""
    from PIL import ImageGrab, Image
    try:
        root.update_idletasks()
        root.update()
    except Exception:
        pass
    if sys.platform == "win32":
        info = _windows_window_rect(root)
        if info:
            hwnd, left, top, right, bottom = info
            w, h = max(1, right - left), max(1, bottom - top)
            im = None
            try:
                im = _grab_window_printwindow(hwnd, w, h)
            except Exception:
                im = None
            if im is None:
                try:
                    im = ImageGrab.grab(bbox=(left, top, right, bottom))
                except Exception:
                    im = None
            if im is not None:
                return im.convert("RGB")
        # 回退：winfo + DPI 比例
        try:
            x, y = int(root.winfo_rootx()), int(root.winfo_rooty())
            w, h = int(root.winfo_width()), int(root.winfo_height())
            scale = 1.0
            try:
                import ctypes
                dpi = ctypes.windll.user32.GetDpiForWindow(ctypes.c_void_p(int(root.winfo_id())))
                if dpi:
                    scale = float(dpi) / 96.0
            except Exception:
                try:
                    scale = float(root.tk.call("tk", "scaling")) / (96.0 / 72.0)
                except Exception:
                    scale = 1.0
            # 若 GetWindowRect 已失败，按缩放校正逻辑像素
            if scale and abs(scale - 1.0) > 0.05:
                x, y, w, h = int(x * scale), int(y * scale), int(w * scale), int(h * scale)
            im = ImageGrab.grab(bbox=(x, y, x + w, y + h))
            if im is not None:
                return im.convert("RGB")
        except Exception as e:
            raise RuntimeError(f"截取窗口失败：{e}") from e
    # Linux / 其它：用 ImageGrab 或 mss 风格的 bbox
    x, y = int(root.winfo_rootx()), int(root.winfo_rooty())
    w, h = int(root.winfo_width()), int(root.winfo_height())
    try:
        im = ImageGrab.grab(bbox=(x, y, x + w, y + h))
        if im is not None:
            return im.convert("RGB")
    except Exception:
        pass
    # X11 回退：ffmpeg（抓取区域必须落在屏幕内）
    import shutil
    import subprocess
    import tempfile
    sw = int(root.winfo_screenwidth() or 0)
    sh = int(root.winfo_screenheight() or 0)
    if sw and sh:
        x = max(0, min(x, sw - 2))
        y = max(0, min(y, sh - 2))
        w = min(w, sw - x)
        h = min(h, sh - y)
    if shutil.which("ffmpeg"):
        display = os.environ.get("DISPLAY", ":0")
        w2, h2 = max(2, w - w % 2), max(2, h - h % 2)
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
            path = tmp.name
        try:
            subprocess.run(
                [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-f", "x11grab", "-draw_mouse", "0",
                    "-video_size", f"{w2}x{h2}", "-i", f"{display}+{x},{y}",
                    "-frames:v", "1", path,
                ],
                check=True, timeout=15,
            )
            return Image.open(path).convert("RGB")
        finally:
            try:
                Path(path).unlink(missing_ok=True)
            except Exception:
                pass
    raise RuntimeError("无法截取窗口图像。")


def render_chart_image(report: "FixReport"):
    """按导出分辨率把完整航线图渲染成 PIL Image。"""
    import io
    from matplotlib.figure import Figure
    from PIL import Image
    fig = Figure(figsize=(12.0, 8.8), dpi=150)
    render_chart(fig, report, compact=False)
    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=150, facecolor=fig.get_facecolor())
    buf.seek(0)
    im = Image.open(buf).convert("RGB")
    try:
        import matplotlib.pyplot as plt  # noqa: F401
    except Exception:
        pass
    return im


def report_to_row(report: FixReport) -> dict:
    row = {
        "时间": report.when.astimezone(LOCAL_TZ).strftime("%Y-%m-%d %H:%M:%S"),
        "时区": LOCAL_TZ_LABEL,
        "船名": report.ship_name,
        "纬度": format_dm(lat=report.ship_lat),
        "经度": format_dm(lon=report.ship_lon),
        "纬度十进制度": f"{report.ship_lat:.6f}",
        "经度十进制度": f"{report.ship_lon:.6f}",
        "航速_节": f"{report.speed_kn:g}",
        "最近点位": report.nearest.station.name if report.nearest else "",
        "当前目标": report.route.target_name if report.route else "",
        "距下一站_海里": f"{report.route.remaining_to_next_nm:.3f}" if report.route else "",
        "剩余全程_海里": f"{report.route.remaining_total_nm:.3f}" if report.route else "",
    }
    for r in report.results:
        row[f"{r.station.name}_海里"] = f"{r.distance_nm:.3f}"
        row[f"{r.station.name}_公里"] = f"{r.distance_km:.3f}"
        row[f"{r.station.name}_方位角"] = f"{r.bearing:.1f}（{compass_word(r.bearing)}）"
    return row


def export_history_csv(rows: list[dict], path: Path) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fields = history_fieldnames(rows)
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        for row in rows:
            writer.writerow({k: row.get(k, "") for k in fields})
    return path


# ---------------------------------------------------------------------------
# 命令行
# ---------------------------------------------------------------------------

def parse_track_sequence(text: str) -> list[tuple[float, float]]:
    """解析隐藏/开发用的航迹序列：用分号或换行分隔，每点为「纬度,经度」或「纬度 经度」。"""
    raw = (text or "").strip()
    if not raw:
        raise CoordinateError("航迹序列为空")
    if Path(raw).is_file():
        raw = Path(raw).read_text(encoding="utf-8")
    chunks = re.split(r"[;\n]+", raw)
    pts: list[tuple[float, float]] = []
    for ch in chunks:
        item = ch.strip()
        if not item or item.startswith("#"):
            continue
        # 优先按逗号一分为二；若只有空白则按空白分成两个字段
        if "," in item:
            # 度分格式通常不含逗号，AIS 少用逗号分隔度分
            parts = [p.strip() for p in item.split(",") if p.strip()]
        else:
            parts = item.split()
        if len(parts) < 2:
            raise CoordinateError(f"无法解析航迹点：{item}")
        lat = parse_coordinate(parts[0], "lat")
        lon = parse_coordinate(parts[1], "lon")
        pts.append((lat, lon))
    if not pts:
        raise CoordinateError("航迹序列为空")
    return pts


def _build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="船舶点位距离跟踪：计划航线、点位距离与航线图。")
    p.add_argument("--lat", help="纬度。支持度分、度分秒或十进制度，需自填，程序不提供预设坐标")
    p.add_argument("--lon", help="经度。支持度分、度分秒或十进制度，需自填，程序不提供预设坐标")
    p.add_argument("--name", default=EXAMPLE_SHIP_NAME, help="船名")
    p.add_argument("--speed", type=float, default=EXAMPLE_SPEED_KN, help="平均航速（节），用于估算抵达时间")
    p.add_argument("--out", help="无界面导出 PNG 路径")
    p.add_argument("--gui-screenshot", dest="gui_screenshot", help="启动界面并截图后退出（用于验证）")
    p.add_argument("--self-test", action="store_true", help="运行内置解析与距离自检后退出")
    p.add_argument("--version", action="version", version=f"%(prog)s {APP_VERSION}")
    p.add_argument("--port-lat", dest="port_lat", help="返航港纬度。不填则使用设置中的港口；初始设置为空")
    p.add_argument("--port-lon", dest="port_lon", help="返航港经度。不填则使用设置中的港口；初始设置为空")
    p.add_argument("--arrival-radius", dest="arrival_radius", type=float, default=None, help="到达半径（海里），默认 0.5")
    p.add_argument("--target-index", dest="target_index", type=int, default=None, help="当前目标站序号 0-3（或 4 表示已返港）")
    p.add_argument("--no-auto-advance", dest="no_auto_advance", action="store_true", help="禁用到达半径自动前进")
    p.add_argument(
        "--simulate-track", dest="simulate_track", default=None,
        help="[开发/自检] 按顺序喂入多个船位以验证自动前进。格式：lat,lon;lat,lon 或文件路径",
    )
    p.add_argument(
        "--ocr", dest="ocr", default=None, metavar="IMAGE",
        help="离线识别 AIS 截图中的纬度/经度/航速并打印结果后退出（不需要联网）",
    )
    p.add_argument(
        "--gui-selftest", dest="gui_selftest", nargs="?", const="AUTO", metavar="IMAGE",
        help="启动界面并用与「从截图识别」相同的路径识别指定截图（无剪贴板/对话框），写结果后退出",
    )
    p.add_argument(
        "--remind-test", dest="remind_test", nargs="?", const="5", metavar="SECONDS",
        help="启动界面并以较短间隔试运行报时提醒（默认 5 秒），验证弹窗、倒计时和历史后退出",
    )
    p.add_argument(
        "--tk-scaling", dest="tk_scaling", type=float, default=None,
        help="测试用：设置 Tk scaling（如 1.25、1.5），用于模拟系统缩放",
    )
    p.add_argument(
        "--clipboard-selftest", dest="clipboard_selftest", action="store_true",
        help="启动界面后把航线图/窗口截图复制到剪贴板并读回，写结果后退出",
    )
    p.add_argument(
        "--demo-route", dest="demo_route", default=None, metavar="NAME",
        help="测试场景：normal / return-after-1 / skip-2 / temp",
    )
    return p


def _port_from_args(args, settings: dict) -> tuple[str, Optional[float], Optional[float], float, int]:
    name, plat, plon = port_from_settings(settings)
    if getattr(args, "port_lat", None):
        plat = parse_coordinate(str(args.port_lat), "lat")
    if getattr(args, "port_lon", None):
        plon = parse_coordinate(str(args.port_lon), "lon")
    radius = args.arrival_radius if args.arrival_radius is not None else float(settings.get("arrival_radius_nm") or DEFAULT_ARRIVAL_RADIUS_NM)
    tidx = args.target_index if args.target_index is not None else int(settings.get("target_index") or 0)
    return name, plat, plon, radius, tidx


def _testdata_path(name: str) -> Optional[Path]:
    here = Path(__file__).resolve().parent
    cands = [here / "testdata" / name, Path.cwd() / "testdata" / name]
    if getattr(sys, "frozen", False):
        cands.append(Path(sys.executable).resolve().parent / "testdata" / name)
        mei = getattr(sys, "_MEIPASS", None)
        if mei:
            cands.append(Path(mei) / "testdata" / name)
    for p in cands:
        if p.is_file():
            return p
    return None


def _synthetic_route() -> RouteSpec:
    """仅供自检。数字不是默认值，也不对应任何地点。"""
    spec = RouteSpec(waypoints=[
        Waypoint("s1", "station", "示例点位1", 4.0, 8.0, True, "#1b7f74", "①", format_dm(lat=4.0), format_dm(lon=8.0)),
        Waypoint("s2", "station", "示例点位2", 4.4, 8.4, True, "#c47b1a", "②", format_dm(lat=4.4), format_dm(lon=8.4)),
        Waypoint("s3", "station", "示例点位3", 4.8, 8.8, True, "#3b5bdb", "③", format_dm(lat=4.8), format_dm(lon=8.8)),
        _port_waypoint("示例港", 5.2, 9.2),
    ])
    spec.normalize()
    return spec


def run_self_test() -> int:
    failed = 0

    def check(ok: bool, label: str) -> None:
        nonlocal failed
        print(("OK   " if ok else "FAIL ") + label)
        if not ok:
            failed += 1

    try:
        parse_coordinate(EXAMPLE_LAT_TEXT, "lat")
        check(False, "empty default latitude rejected")
    except CoordinateError:
        check(True, "empty default latitude rejected")
    check(EXAMPLE_SHIP_NAME == "示例船" and EXAMPLE_MMSI == "", "generic ship defaults")
    check(DEFAULT_PORT_NAME == "示例港" and DEFAULT_PORT_LAT is None and DEFAULT_PORT_LON is None, "port has no coordinates")
    stations = default_station_list()
    check(
        len(stations) == 3 and all(s.lat is None and s.lon is None and s.name.startswith("示例点位") for s in stations),
        "stations are unnamed placeholders",
    )
    try:
        compute_report(4.0, 8.0, EXAMPLE_SPEED_KN, EXAMPLE_SHIP_NAME)
        check(False, "unconfigured default route rejected")
    except SetupError:
        check(True, "unconfigured default route rejected")

    lat_s = format_dm(lat=4.5)
    lon_s = format_dm(lon=8.5)
    check(abs(parse_coordinate(lat_s, "lat") - 4.5) < 1e-8, "latitude format round-trip")
    check(abs(parse_coordinate(lon_s, "lon") - 8.5) < 1e-8, "longitude format round-trip")
    check(abs(parse_coordinate(lat_s.replace("°", " "), "lat") - 4.5) < 1e-6, "space-separated latitude")
    try:
        parse_coordinate(format_dm(lon=4.5), "lat")
        check(False, "latitude rejects east/west")
    except CoordinateError:
        check(True, "latitude rejects east/west")

    lat_i, lon_i = normalize_ais_latlon(4_500_000, 8_500_000)
    check(abs(lat_i - 4.5) < 1e-8 and abs(lon_i - 8.5) < 1e-8, "millionths scaled into degrees")
    lat_d, lon_d = normalize_ais_latlon(4.5, 8.5)
    check(abs(lat_d - 4.5) < 1e-8 and abs(lon_d - 8.5) < 1e-8, "decimal degrees kept")
    try:
        normalize_ais_latlon(100 * 1_000_000, 8.5)
        check(False, "out-of-range coordinate rejected")
    except AisError:
        check(True, "out-of-range coordinate rejected")

    spec = _synthetic_route()
    report = compute_report(3.6, 7.6, EXAMPLE_SPEED_KN, EXAMPLE_SHIP_NAME, route_spec=spec, auto_advance=False)
    check(report.route is not None and report.route.target_index == 0 and len(report.results) == 3, "route starts at first station")
    check(report.ship_name == "示例船", "report uses generic ship name")

    first = spec.waypoints[0]
    advanced = compute_report(first.lat, first.lon, EXAMPLE_SPEED_KN, auto_advance=True, target_index=0, route_spec=spec.copy())
    check(advanced.route is not None and advanced.route.target_index == 1, "auto-advance past first station")

    when = datetime(2026, 1, 2, 3, 4, tzinfo=LOCAL_TZ)
    held = compute_report(first.lat, first.lon, EXAMPLE_SPEED_KN, when=when, route_spec=spec.copy(), auto_advance=True)
    msg = immediate_return(held.route.spec)
    after = compute_report(first.lat, first.lon, EXAMPLE_SPEED_KN, when=when, route_spec=held.route.spec, auto_advance=False)
    upcoming = [lg for lg in after.route.legs if not lg.is_done]
    check(msg.endswith("后返航") and len(upcoming) == 1 and after.route.current_is_port, "immediate return keeps only the port leg")

    skipped = spec.copy()
    skipped.waypoints[1].included = False
    skipped_report = compute_report(3.6, 7.6, EXAMPLE_SPEED_KN, when=when, route_spec=skipped)
    check(
        len(skipped_report.route.legs) == 3 and any(w.name == "示例点位2" for w in skipped_report.route.skipped),
        "skipping the second station",
    )

    with_temp = spec.copy()
    with_temp.waypoints.insert(-1, new_temp_waypoint("临时会合点", 4.2, 8.2))
    with_temp.normalize()
    temp_report = compute_report(3.6, 7.6, EXAMPLE_SPEED_KN, when=when, route_spec=with_temp)
    check(any("临时会合点" in lg.title for lg in temp_report.route.legs), "temporary waypoint")

    from ais_ocr import parse_ais_text
    base = f"纬度 {lat_s}\n经度 {lon_s}\n航速(节) 5"
    for text in (base, base.replace("°", "o"), base.replace("°", "º"), base.replace("°", "-"), base.replace("°", "0")):
        fix = parse_ais_text(text)
        ok = (
            fix.lat is not None and abs(fix.lat - 4.5) < 1e-6
            and fix.lon is not None and abs(fix.lon - 8.5) < 1e-6
            and fix.speed is not None and abs(fix.speed - 5) < 1e-6
        )
        check(ok, "ocr text parse")

    return 0 if failed == 0 else 1


def _print_report(report: FixReport) -> None:
    print(f"{report.ship_name}  {format_dm(report.ship_lat, report.ship_lon)}")
    print(f"时间：{format_when(report.when)}")
    print(f"航速假设：{report.speed_kn:g} 节")
    print(f"算法：{'WGS84 测地线（geographiclib）' if _HAS_GEODESIC else 'haversine 大圆'}")
    for r in report.results:
        d1, d2 = format_delta(r.dlat_min, r.dlon_min)
        extra = []
        if r.is_visited:
            extra.append("已到达")
        if r.is_target:
            extra.append("当前目标")
        if r.is_nearest:
            extra.append("最近")
        mark = ("  ←" + "，".join(extra)) if extra else ""
        print(
            f"  {r.station.number}{r.station.name}: {r.distance_nm:.2f} 海里（{r.distance_km:.2f} 公里），"
            f"方位 {r.bearing:.1f}°（{compass_word(r.bearing)}），{d1}，{d2}{mark}"
        )
    if report.route:
        rt = report.route
        print(f"返航港：{rt.port_name}  {format_dm(rt.port_lat, rt.port_lon)}")
        print(f"当前目标：{rt.target_name}    到达半径 {rt.arrival_radius_nm:g} 海里")
        if rt.advance_messages:
            print("自动前进：" + "；".join(rt.advance_messages))
        for lg in rt.legs:
            flag = "已到达" if lg.is_done else ("进行中" if lg.is_current else "未开始")
            print(f"  {lg.title}: {lg.distance_nm:.2f} 海里 · {lg.duration_text(report.speed_kn)}  [{flag}]")
        back = format_when_short(rt.eta_back) if rt.eta_back else "—"
        print(
            f"全程剩余 {rt.remaining_total_nm:.2f} 海里（距下一站 {rt.remaining_to_next_nm:.2f} 海里），"
            f"预计用时 {rt.remaining_eta_text}，预计返港 {back}"
        )


def _build_report_from_args(args, settings: dict, lat: float, lon: float, target_index: Optional[int] = None) -> FixReport:
    name, plat, plon, radius, tidx = _port_from_args(args, settings)
    if target_index is not None:
        tidx = target_index
    spec = route_spec_from_settings(settings)
    spec.sync_port(name, plat, plon)
    spec.target_index = tidx
    return compute_report(
        lat, lon, args.speed, args.name,
        port_name=name, port_lat=plat, port_lon=plon,
        arrival_radius_nm=radius, target_index=tidx,
        auto_advance=not args.no_auto_advance,
        route_spec=spec,
    )


def run_simulate_track(args, settings: dict) -> int:
    pts = parse_track_sequence(args.simulate_track)
    tidx = args.target_index if args.target_index is not None else 0
    report = None
    for i, (lat, lon) in enumerate(pts, start=1):
        report = _build_report_from_args(args, settings, lat, lon, target_index=tidx)
        tidx = report.route.target_index if report.route else tidx
        adv = (" | " + "；".join(report.route.advance_messages)) if report.route and report.route.advance_messages else ""
        print(
            f"[{i}] {format_dm(lat, lon)}  目标={report.route.target_name if report.route else '?'}  "
            f"index={tidx}  剩余={report.route.remaining_total_nm:.2f} 海里{adv}"
        )
    if report is not None:
        _print_report(report)
        if args.out:
            out = Path(args.out)
            save_chart(report, out)
            get_output_dir()
            latest = OUTPUT_DIR / "latest.png"
            if out.resolve() != latest.resolve():
                save_chart(report, latest)
            print(f"已保存：{out}")
    return 0


def run_cli(args: argparse.Namespace, settings: dict) -> int:
    if args.simulate_track:
        return run_simulate_track(args, settings)
    lat = parse_coordinate(args.lat, "lat")
    lon = parse_coordinate(args.lon, "lon")
    report = _build_report_from_args(args, settings, lat, lon)
    out = Path(args.out)
    save_chart(report, out)
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    if out.resolve() != (OUTPUT_DIR / "latest.png").resolve():
        save_chart(report, OUTPUT_DIR / "latest.png")
    try:
        _print_report(report)
        print(f"已保存：{out}")
    except UnicodeEncodeError:
        sys.stderr.write(f"Saved: {out}\n")
    return 0


# ---------------------------------------------------------------------------
# 图形界面
# ---------------------------------------------------------------------------

def _tk_cjk_font(root, size: int = 10, weight: str = "normal"):
    import tkinter.font as tkfont

    families = set(tkfont.families(root))
    for name in (
        "Noto Sans CJK SC", "Noto Sans CJK JP", "Microsoft YaHei", "微软雅黑",
        "SimHei", "PingFang SC", "Source Han Sans SC", "WenQuanYi Micro Hei", "Arial Unicode MS",
    ):
        if name in families:
            return tkfont.Font(root=root, family=name, size=size, weight=weight)
    return tkfont.Font(root=root, size=size, weight=weight)


class SettingsDialog:
    def __init__(self, master, settings: dict, on_test=None, hint: str | None = None):
        import tkinter as tk
        from tkinter import ttk

        self.result = None
        self._on_test = on_test
        self.top = tk.Toplevel(master)
        self.top.title("航线与数据设置")
        self.top.transient(master)
        self.top.grab_set()
        self.top.geometry("620x560")
        pad = {"padx": 10, "pady": 4}

        frm = ttk.Frame(self.top, padding=12)
        frm.pack(fill=tk.BOTH, expand=True)

        ttk.Label(frm, text="返航港与到达判定", font=_tk_cjk_font(self.top, 10, "bold")).grid(row=0, column=0, sticky="w", **pad)
        ttk.Label(frm, text="港口名称").grid(row=1, column=0, sticky="e")
        self.var_port_name = tk.StringVar(value=str(settings.get("port_name") or DEFAULT_PORT_NAME))
        ttk.Entry(frm, textvariable=self.var_port_name, width=28).grid(row=1, column=1, sticky="w")
        ttk.Label(frm, text="港口纬度").grid(row=2, column=0, sticky="e")
        _plat = _as_coord(settings.get("port_lat"))
        _plon = _as_coord(settings.get("port_lon"))
        self.var_port_lat = tk.StringVar(value=format_dm(lat=_plat) if _plat is not None else "")
        ttk.Entry(frm, textvariable=self.var_port_lat, width=28).grid(row=2, column=1, sticky="w")
        ttk.Label(frm, text="港口经度").grid(row=3, column=0, sticky="e")
        self.var_port_lon = tk.StringVar(value=format_dm(lon=_plon) if _plon is not None else "")
        ttk.Entry(frm, textvariable=self.var_port_lon, width=28).grid(row=3, column=1, sticky="w")
        ttk.Label(frm, text="到达半径（海里）").grid(row=4, column=0, sticky="e")
        self.var_radius = tk.StringVar(value=str(settings.get("arrival_radius_nm") or DEFAULT_ARRIVAL_RADIUS_NM))
        ttk.Entry(frm, textvariable=self.var_radius, width=12).grid(row=4, column=1, sticky="w")
        ttk.Label(frm, text="进入该半径即视为到达并自动前进到下一站。", foreground="#666").grid(row=5, column=1, sticky="w")

        ttk.Separator(frm).grid(row=6, column=0, columnspan=3, sticky="ew", pady=8)
        ttk.Label(frm, text="自动船位（AIS）", font=_tk_cjk_font(self.top, 10, "bold")).grid(row=7, column=0, sticky="w", **pad)

        ais = settings.get("ais") or {}
        ttk.Label(frm, text="数据源").grid(row=8, column=0, sticky="e")
        self.var_source = tk.StringVar(value=str(ais.get("source") or "manual"))
        src = ttk.Combobox(frm, textvariable=self.var_source, width=26, state="readonly",
                           values=("manual", "shipxy", "custom"))
        src.grid(row=8, column=1, sticky="w")
        ttk.Label(frm, text="manual=手动输入；shipxy=船讯网；custom=自定义 URL").grid(row=9, column=1, sticky="w")

        ttk.Label(frm, text="MMSI").grid(row=10, column=0, sticky="e")
        self.var_mmsi = tk.StringVar(value=str(ais.get("mmsi") or ""))
        ttk.Entry(frm, textvariable=self.var_mmsi, width=28).grid(row=10, column=1, sticky="w")

        ttk.Label(frm, text="API Key").grid(row=11, column=0, sticky="e")
        self.var_key = tk.StringVar(value=str(ais.get("api_key") or ""))
        ttk.Entry(frm, textvariable=self.var_key, width=40, show="*").grid(row=11, column=1, sticky="w")
        ttk.Label(frm, text="密钥只保存在本地 settings.json，不会写进程序。", foreground="#666").grid(row=12, column=1, sticky="w")

        ttk.Label(frm, text="刷新间隔（分钟）").grid(row=13, column=0, sticky="e")
        interval = int(ais.get("interval_sec") or DEFAULT_AIS_INTERVAL_SEC)
        self.var_interval = tk.StringVar(value=str(max(1, interval // 60)))
        ttk.Entry(frm, textvariable=self.var_interval, width=12).grid(row=13, column=1, sticky="w")

        self.var_auto = tk.BooleanVar(value=bool(ais.get("auto_refresh")))
        ttk.Checkbutton(frm, text="自动刷新", variable=self.var_auto).grid(row=14, column=1, sticky="w")

        ttk.Label(frm, text="自定义 URL").grid(row=15, column=0, sticky="e")
        self.var_url = tk.StringVar(value=str(ais.get("custom_url") or "https://api.example.com/ais/{mmsi}"))
        ttk.Entry(frm, textvariable=self.var_url, width=50).grid(row=15, column=1, sticky="w")
        ttk.Label(frm, text="可用占位符 {mmsi}、{key}").grid(row=16, column=1, sticky="w")

        ttk.Label(frm, text="纬度 JSON 路径").grid(row=17, column=0, sticky="e")
        self.var_lat_path = tk.StringVar(value=str(ais.get("lat_path") or "data.lat"))
        ttk.Entry(frm, textvariable=self.var_lat_path, width=28).grid(row=17, column=1, sticky="w")
        ttk.Label(frm, text="经度 JSON 路径").grid(row=18, column=0, sticky="e")
        self.var_lon_path = tk.StringVar(value=str(ais.get("lon_path") or "data.lng"))
        ttk.Entry(frm, textvariable=self.var_lon_path, width=28).grid(row=18, column=1, sticky="w")

        self.var_msg = tk.StringVar(value=hint or "")
        ttk.Label(frm, textvariable=self.var_msg, foreground="#844").grid(row=19, column=0, columnspan=3, sticky="w", **pad)

        btns = ttk.Frame(frm)
        btns.grid(row=20, column=0, columnspan=3, pady=10, sticky="e")
        ttk.Button(btns, text="测试连接", command=self._test).pack(side=tk.LEFT, padx=6)
        ttk.Button(btns, text="取消", command=self._cancel).pack(side=tk.LEFT, padx=6)
        ttk.Button(btns, text="保存", command=self._ok).pack(side=tk.LEFT, padx=6)

        for i in range(3):
            frm.columnconfigure(i, weight=1 if i == 1 else 0)

    def _collect(self) -> dict:
        lat_txt = self.var_port_lat.get().strip()
        lon_txt = self.var_port_lon.get().strip()
        if not lat_txt and not lon_txt:
            plat = plon = None
        elif lat_txt and lon_txt:
            try:
                plat = parse_coordinate(lat_txt, "lat")
                plon = parse_coordinate(lon_txt, "lon")
            except CoordinateError as e:
                raise ValueError(str(e)) from e
        else:
            raise ValueError("港口纬度和经度需要同时填写，或都留空")
        try:
            radius = float(self.var_radius.get().strip())
            if radius <= 0:
                raise ValueError("到达半径须大于 0")
        except ValueError as e:
            raise ValueError("到达半径请输入正数（海里）") from e
        try:
            minutes = float(self.var_interval.get().strip() or "5")
            if minutes <= 0:
                raise ValueError
            interval = int(round(minutes * 60))
        except ValueError as e:
            raise ValueError("刷新间隔请输入正数（分钟）") from e
        return {
            "port_name": self.var_port_name.get().strip() or DEFAULT_PORT_NAME,
            "port_lat": plat,
            "port_lon": plon,
            "arrival_radius_nm": radius,
            "ais": {
                "source": self.var_source.get().strip() or "manual",
                "api_key": self.var_key.get(),
                "mmsi": self.var_mmsi.get().strip(),
                "interval_sec": interval,
                "auto_refresh": bool(self.var_auto.get()),
                "custom_url": self.var_url.get().strip(),
                "lat_path": self.var_lat_path.get().strip() or "data.lat",
                "lon_path": self.var_lon_path.get().strip() or "data.lng",
            },
        }

    def _test(self):
        try:
            data = self._collect()
        except ValueError as e:
            self.var_msg.set(str(e))
            return
        src = data["ais"]["source"]
        if src == "manual":
            self.var_msg.set("当前是手动输入，没有可测试的接口。")
            return
        self.var_msg.set("正在请求…")
        self.top.update_idletasks()
        if self._on_test:
            self._on_test(data, self.var_msg)
            return
        try:
            fix = fetch_ais({**default_settings(), **data})
            self.var_msg.set(f"成功：{format_dm(fix.lat, fix.lon)}" + (f"  {fix.name}" if fix.name else ""))
        except AisError as e:
            self.var_msg.set(str(e))
        except Exception as e:
            self.var_msg.set(f"测试失败：{e}")

    def _ok(self):
        try:
            self.result = self._collect()
        except ValueError as e:
            self.var_msg.set(str(e))
            return
        self.top.destroy()

    def _cancel(self):
        self.result = None
        self.top.destroy()

    def wait(self):
        self.top.wait_window()
        return self.result


class RouteEditorDialog:
    """勾选、排序、添加临时目的地；返航港始终在最后。"""

    def __init__(self, parent, spec: "RouteSpec", font=None, font_b=None, small_font=None):
        import tkinter as tk
        from tkinter import ttk, messagebox

        self._tk = tk
        self.messagebox = messagebox
        self.result: Optional[RouteSpec] = None
        self.spec = spec.copy()
        self.spec.normalize()
        self._font = font
        self._font_b = font_b
        self._small = small_font

        win = tk.Toplevel(parent)
        self.win = win
        win.title("修改航线")
        win.configure(bg="#ece7dc")
        try:
            win.transient(parent)
            win.grab_set()
        except Exception:
            pass
        try:
            win.geometry("860x560")
        except Exception:
            pass
        self._field_vars = []

        ttk.Label(
            win,
            text="直接修改点位名称和坐标，勾选要前往的站点，并用上移/下移调整顺序。返航港始终在最后。坐标留空表示尚未填写。",
            font=small_font,
        ).pack(anchor="w", padx=12, pady=(10, 4))

        self.list_wrap = ttk.Frame(win, padding=(8, 4))
        self.list_wrap.pack(fill=tk.BOTH, expand=True)
        self._rows_host = None
        self._rebuild_rows()

        add = ttk.LabelFrame(win, text="添加临时目的地", padding=8)
        add.pack(fill=tk.X, padx=12, pady=6)
        frm = ttk.Frame(add)
        frm.pack(fill=tk.X)
        self.var_tname = tk.StringVar(value="临时会合点")
        self.var_tlat = tk.StringVar()
        self.var_tlon = tk.StringVar()
        ttk.Label(frm, text="名称").pack(side=tk.LEFT)
        ttk.Entry(frm, textvariable=self.var_tname, width=14).pack(side=tk.LEFT, padx=(4, 8))
        ttk.Label(frm, text="纬度").pack(side=tk.LEFT)
        ttk.Entry(frm, textvariable=self.var_tlat, width=16).pack(side=tk.LEFT, padx=(4, 8))
        ttk.Label(frm, text="经度").pack(side=tk.LEFT)
        ttk.Entry(frm, textvariable=self.var_tlon, width=16).pack(side=tk.LEFT, padx=(4, 8))
        pos_fr = ttk.Frame(add)
        pos_fr.pack(fill=tk.X, pady=(6, 0))
        ttk.Label(pos_fr, text="插入位置").pack(side=tk.LEFT)
        self.var_insert = tk.StringVar()
        self.cmb_insert = ttk.Combobox(pos_fr, textvariable=self.var_insert, width=36, state="readonly")
        self.cmb_insert.pack(side=tk.LEFT, padx=6)
        ttk.Button(pos_fr, text="添加点位", command=self._add_station).pack(side=tk.LEFT, padx=8)
        ttk.Button(pos_fr, text="添加临时目的地", command=self._add_temp).pack(side=tk.LEFT, padx=8)
        self._refresh_insert_choices()

        btns = ttk.Frame(win, padding=(12, 6, 12, 12))
        btns.pack(fill=tk.X)
        ttk.Button(btns, text="应用", command=self._apply).pack(side=tk.RIGHT, padx=(6, 0))
        ttk.Button(btns, text="取消", command=self._cancel).pack(side=tk.RIGHT)
        win.protocol("WM_DELETE_WINDOW", self._cancel)
        try:
            win.focus_set()
        except Exception:
            pass

    def _refresh_insert_choices(self) -> None:
        self.spec.normalize()
        labels = []
        for i, w in enumerate(self.spec.waypoints):
            labels.append(f"在「{w.display_label()}」之前")
        labels.append("在末尾（返航港之前）")
        self._insert_labels = labels
        try:
            self.cmb_insert["values"] = labels
            if not self.var_insert.get() or self.var_insert.get() not in labels:
                self.var_insert.set(labels[-1])
        except Exception:
            pass

    def _rebuild_rows(self) -> None:
        import tkinter as tk
        from tkinter import ttk

        if self._rows_host is not None:
            self._rows_host.destroy()
        host = ttk.Frame(self.list_wrap)
        host.pack(fill=tk.BOTH, expand=True)
        self._rows_host = host
        canvas = tk.Canvas(host, highlightthickness=0, bg="#ece7dc")
        vsb = ttk.Scrollbar(host, orient="vertical", command=canvas.yview)
        inner = ttk.Frame(canvas)
        inner.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.create_window((0, 0), window=inner, anchor="nw")
        canvas.configure(yscrollcommand=vsb.set)
        canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        vsb.pack(side=tk.RIGHT, fill=tk.Y)
        self.spec.normalize()
        self._field_vars = []
        headers = ttk.Frame(inner)
        headers.pack(fill=tk.X, pady=(0, 2))
        ttk.Label(headers, text="前往", width=6, font=self._font_b).pack(side=tk.LEFT)
        ttk.Label(headers, text="名称", width=16, font=self._font_b).pack(side=tk.LEFT)
        ttk.Label(headers, text="纬度", width=16, font=self._font_b).pack(side=tk.LEFT)
        ttk.Label(headers, text="经度", font=self._font_b).pack(side=tk.LEFT, expand=True, fill=tk.X)
        port = self.spec.port()
        self._port_name = tk.StringVar(value=port.name)
        self._port_lat = tk.StringVar(value=port.lat_dms or (format_dm(lat=port.lat) if port.lat is not None else ""))
        self._port_lon = tk.StringVar(value=port.lon_dms or (format_dm(lon=port.lon) if port.lon is not None else ""))
        for i, w in enumerate(self.spec.waypoints):
            row = ttk.Frame(inner, padding=(0, 2))
            row.pack(fill=tk.X)
            var = tk.BooleanVar(value=bool(w.included))

            def _toggle(wp=w, v=var):
                if wp.kind == "port":
                    v.set(True)
                    wp.included = True
                    return
                wp.included = bool(v.get())

            cb = ttk.Checkbutton(row, variable=var, command=_toggle, width=4)
            cb.pack(side=tk.LEFT)
            if w.kind == "port":
                try:
                    cb.state(["disabled"])
                except Exception:
                    pass
                ttk.Label(row, text="返", width=4).pack(side=tk.LEFT)
                ttk.Entry(row, textvariable=self._port_name, width=14).pack(side=tk.LEFT, padx=2)
                ttk.Entry(row, textvariable=self._port_lat, width=16).pack(side=tk.LEFT, padx=2)
                ttk.Entry(row, textvariable=self._port_lon, width=16).pack(side=tk.LEFT, padx=2)
            else:
                name_var = tk.StringVar(value=w.name)
                lat_var = tk.StringVar(value=w.lat_dms or (format_dm(lat=w.lat) if w.lat is not None else ""))
                lon_var = tk.StringVar(value=w.lon_dms or (format_dm(lon=w.lon) if w.lon is not None else ""))
                self._field_vars.append((w, name_var, lat_var, lon_var))
                ttk.Entry(row, textvariable=name_var, width=14).pack(side=tk.LEFT, padx=2)
                ttk.Entry(row, textvariable=lat_var, width=16).pack(side=tk.LEFT, padx=2)
                ttk.Entry(row, textvariable=lon_var, width=16).pack(side=tk.LEFT, padx=2)
            btnf = ttk.Frame(row)
            btnf.pack(side=tk.RIGHT)
            if w.kind != "port":
                ttk.Button(btnf, text="上移", width=4, command=lambda idx=i: self._move(idx, -1)).pack(side=tk.LEFT, padx=1)
                ttk.Button(btnf, text="下移", width=4, command=lambda idx=i: self._move(idx, 1)).pack(side=tk.LEFT, padx=1)
                ttk.Button(btnf, text="删除", width=4, command=lambda idx=i: self._delete(idx)).pack(side=tk.LEFT, padx=1)
        self._refresh_insert_choices()

    def _write_fields(self) -> None:
        for w, name_var, lat_var, lon_var in self._field_vars:
            fallback = "临时目的地" if w.kind == "temp" else "未命名点位"
            name = name_var.get().strip() or fallback
            lat_txt = lat_var.get().strip()
            lon_txt = lon_var.get().strip()
            w.name = name
            if not lat_txt and not lon_txt:
                w.lat = None
                w.lon = None
                w.lat_dms = ""
                w.lon_dms = ""
                continue
            if not lat_txt or not lon_txt:
                raise ValueError(f"{name} 的纬度和经度需要同时填写，或都留空")
            try:
                w.lat = parse_coordinate(lat_txt, "lat")
                w.lon = parse_coordinate(lon_txt, "lon")
            except CoordinateError as e:
                raise ValueError(f"{name}：{e}") from e
            w.lat_dms = format_dm(lat=w.lat)
            w.lon_dms = format_dm(lon=w.lon)

    def _commit_open_fields(self) -> bool:
        try:
            self._write_fields()
            self._sync_port_fields()
        except ValueError as e:
            self.messagebox.showerror("坐标无效", str(e), parent=self.win)
            return False
        return True

    def _move(self, i: int, delta: int) -> None:
        if not self._commit_open_fields():
            return
        self.spec.normalize()
        j = i + delta
        port_i = len(self.spec.waypoints) - 1
        if i >= port_i or j < 0 or j >= port_i:
            return
        self.spec.waypoints[i], self.spec.waypoints[j] = self.spec.waypoints[j], self.spec.waypoints[i]
        self._rebuild_rows()

    def _delete(self, i: int) -> None:
        if not self._commit_open_fields():
            return
        self.spec.normalize()
        if i < 0 or i >= len(self.spec.waypoints):
            return
        if self.spec.waypoints[i].kind == "port":
            return
        del self.spec.waypoints[i]
        self.spec.normalize()
        self._rebuild_rows()

    def _insert_index(self) -> int:
        self.spec.normalize()
        idx = len(self.spec.waypoints) - 1
        try:
            choice = self.var_insert.get()
            if choice in getattr(self, "_insert_labels", []):
                ci = self._insert_labels.index(choice)
                if ci < len(self.spec.waypoints):
                    idx = ci
        except Exception:
            pass
        return max(0, min(idx, len(self.spec.waypoints) - 1))

    def _add_station(self) -> None:
        if not self._commit_open_fields():
            return
        import uuid
        n = sum(1 for w in self.spec.waypoints if w.kind == "station") + 1
        palette = ("#1b7f74", "#c47b1a", "#3b5bdb")
        wp = Waypoint(
            id=f"station:{uuid.uuid4().hex[:10]}",
            kind="station",
            name=f"示例点位{n}",
            lat=None,
            lon=None,
            included=True,
            color=palette[(n - 1) % len(palette)],
            number=circled_number(n),
            lat_dms="",
            lon_dms="",
        )
        self.spec.waypoints.insert(self._insert_index(), wp)
        self.spec.normalize()
        self._rebuild_rows()

    def _add_temp(self) -> None:
        if not self._commit_open_fields():
            return
        name = self.var_tname.get().strip() or "临时目的地"
        lat_txt = self.var_tlat.get().strip()
        lon_txt = self.var_tlon.get().strip()
        if not lat_txt or not lon_txt:
            self.messagebox.showerror("坐标无效", "添加临时目的地时请同时填写纬度和经度。", parent=self.win)
            return
        try:
            lat = parse_coordinate(lat_txt, "lat")
            lon = parse_coordinate(lon_txt, "lon")
        except Exception as e:
            self.messagebox.showerror("坐标无效", str(e), parent=self.win)
            return
        wp = new_temp_waypoint(name, lat, lon)
        self.spec.waypoints.insert(self._insert_index(), wp)
        self.spec.normalize()
        self.var_tlat.set("")
        self.var_tlon.set("")
        self._rebuild_rows()

    def _sync_port_fields(self) -> None:
        name = self._port_name.get().strip() or DEFAULT_PORT_NAME
        lat_txt = self._port_lat.get().strip()
        lon_txt = self._port_lon.get().strip()
        if not lat_txt and not lon_txt:
            self.spec.sync_port(name, None, None, overwrite_coords=True)
            return
        if not lat_txt or not lon_txt:
            raise ValueError("返航港纬度和经度需要同时填写，或都留空")
        try:
            lat = parse_coordinate(lat_txt, "lat")
            lon = parse_coordinate(lon_txt, "lon")
        except Exception as e:
            raise ValueError(f"返航港坐标无效：{e}") from e
        self.spec.sync_port(name, lat, lon)

    def _apply(self) -> None:
        if not self._commit_open_fields():
            return
        self.spec.normalize()
        self.spec.snapshot = None  # 手工改航线后不再用旧的「立即返航」快照
        self.result = self.spec
        self.win.destroy()

    def _cancel(self) -> None:
        self.result = None
        self.win.destroy()

    def wait(self) -> Optional["RouteSpec"]:
        try:
            self.win.wait_window()
        except Exception:
            pass
        return self.result




class AisWorker:
    def __init__(self, on_success, on_error):
        self._on_success = on_success
        self._on_error = on_error
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._settings: dict = default_settings()
        self._enabled = False
        self._interval = DEFAULT_AIS_INTERVAL_SEC

    def update(self, settings: dict) -> None:
        with self._lock:
            self._settings = settings
            ais = settings.get("ais") or {}
            self._enabled = bool(ais.get("auto_refresh")) and str(ais.get("source") or "manual") != "manual"
            try:
                self._interval = max(15, int(ais.get("interval_sec") or DEFAULT_AIS_INTERVAL_SEC))
            except (TypeError, ValueError):
                self._interval = DEFAULT_AIS_INTERVAL_SEC
        if self._enabled:
            self.start()
            self._wake.set()
        else:
            # 保留线程，但循环会跳过请求
            pass

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="ais-worker", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def trigger_once(self, settings: Optional[dict] = None) -> None:
        if settings is not None:
            with self._lock:
                self._settings = settings
        threading.Thread(target=self._one_shot, name="ais-once", daemon=True).start()

    def _copy_settings(self) -> dict:
        with self._lock:
            return json.loads(json.dumps(self._settings))

    def _loop(self) -> None:
        # 启动后先拉一次，再按间隔
        while not self._stop.is_set():
            enabled = False
            with self._lock:
                enabled = self._enabled
                interval = self._interval
            if enabled:
                self._one_shot()
            self._wake.clear()
            self._wake.wait(timeout=max(15, interval))

    def _one_shot(self) -> None:
        try:
            fix = fetch_ais(self._copy_settings())
            self._on_success(fix)
        except Exception as e:
            self._on_error(str(e))



class FlowBar:
    """从左到右排列子控件，宽度不够时自动折行。"""

    def __init__(self, master, padx: int = 3, pady: int = 2, **kw):
        import tkinter as tk
        from tkinter import ttk

        self._padx = int(padx)
        self._pady = int(pady)
        self._items: list[tuple] = []
        self._reflowing = False
        self._last = (-1, -1)
        self.frame = ttk.Frame(master, **kw)
        # 对外表现得像一个 Frame（pack / bind / winfo_*）
        self.pack = self.frame.pack
        self.grid = self.frame.grid
        self.place = self.frame.place
        self.bind = self.frame.bind
        self.winfo_width = self.frame.winfo_width
        self.winfo_height = self.frame.winfo_height
        self.winfo_id = self.frame.winfo_id
        self.update_idletasks = self.frame.update_idletasks
        self.configure = self.frame.configure
        self.config = self.frame.config
        self.tk = self.frame.tk
        self._w = self.frame._w  # 兼容部分 Tk 调用
        # 不在自身 <Configure> 里改 height，避免循环；由父级工具栏触发 reflow。

    def __getattr__(self, name):
        return getattr(self.frame, name)

    def add(self, widget, padx=None, pady=None):
        def _px(v, default):
            if v is None:
                return default
            if isinstance(v, (tuple, list)):
                v = v[0]
            return int(v)
        self._items.append((widget, _px(padx, self._padx), _px(pady, self._pady)))
        return widget

    def reflow(self, width: int | None = None) -> None:
        if self._reflowing:
            return
        try:
            w = int(width if width is not None else self.frame.winfo_width())
        except Exception:
            return
        if w <= 1:
            return
        self._reflowing = True
        try:
            x = 0
            y = 0
            row_h = 0
            for widget, padx, pady in self._items:
                try:
                    if not widget.winfo_exists():
                        continue
                except Exception:
                    continue
                try:
                    ww = int(widget.winfo_reqwidth())
                    hh = int(widget.winfo_reqheight())
                except Exception:
                    continue
                if ww < 1:
                    ww = 1
                if x > 0 and x + ww > w:
                    x = 0
                    y += row_h + max(pady, 1)
                    row_h = 0
                try:
                    widget.place(in_=self.frame, x=x, y=y)
                except Exception:
                    continue
                x += ww + padx
                row_h = max(row_h, hh)
            new_h = y + row_h
            if new_h < 1:
                new_h = 1
            key = (w, new_h)
            if key != self._last:
                self._last = key
                try:
                    self.frame.pack_propagate(False)
                    self.frame.configure(height=new_h)
                except Exception:
                    pass
        finally:
            self._reflowing = False


class ShipTrackerApp:
    def __init__(self, root, preset: Optional[argparse.Namespace] = None, settings: Optional[dict] = None):
        import tkinter as tk
        from tkinter import ttk, messagebox
        from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
        from matplotlib.figure import Figure

        self.root = root
        self.history: list[dict] = []
        self.current: Optional[FixReport] = None
        self._tk = tk
        self.messagebox = messagebox
        self.settings = settings or load_settings()
        self._preset = preset

        root.title(f"{APP_TITLE}  v{APP_VERSION}")
        root.configure(bg="#ece7dc")
        self._work_w, self._work_h, self._compact = fit_root_to_work_area(root)

        if self._compact:
            self.ui_font = _tk_cjk_font(root, 9)
            self.ui_font_b = _tk_cjk_font(root, 9, "bold")
            self.title_font = _tk_cjk_font(root, 11, "bold")
            self.small_font = _tk_cjk_font(root, 8)
            btn_pad, tree_h, tree_row = (5, 1), 3, 18
        else:
            self.ui_font = _tk_cjk_font(root, 10)
            self.ui_font_b = _tk_cjk_font(root, 10, "bold")
            self.title_font = _tk_cjk_font(root, 14, "bold")
            self.small_font = _tk_cjk_font(root, 9)
            btn_pad, tree_h, tree_row = (10, 5), 4, 24
        root.option_add("*Font", self.ui_font)
        self._tree_height = tree_h
        self._resize_after = None
        self._sash_done = False
        self._ocr_busy = False
        self._selftest_mode = False
        self._selftest_ok = False
        self._ocr_preload_error = None
        self._remind_running = False
        self._remind_after_id = None
        self._remind_tick_after_id = None
        self._remind_popup = None
        self._remind_popup_close_id = None
        self._remind_next_dt = None
        self._remind_test_interval_sec = None
        self._remind_fire_count = 0

        style = ttk.Style(root)
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure(".", font=self.ui_font, background="#ece7dc")
        style.configure("TFrame", background="#ece7dc")
        style.configure("TLabel", background="#ece7dc", foreground="#222")
        style.configure("TLabelframe", background="#ece7dc")
        style.configure("TLabelframe.Label", background="#ece7dc", font=self.ui_font_b)
        style.configure("Accent.TButton", font=self.ui_font_b, padding=btn_pad)
        style.configure("TButton", padding=(4, 1) if self._compact else (8, 4))
        style.configure("Treeview", font=self.small_font, rowheight=tree_row)
        style.configure("Treeview.Heading", font=self.ui_font_b)

        # ----- 顶部工具栏（分组 + 自动折行） -----
        self.var_name = tk.StringVar(value=(preset.name if preset and preset.name else EXAMPLE_SHIP_NAME))
        self.var_lat = tk.StringVar(value=(preset.lat if preset and preset.lat else EXAMPLE_LAT_TEXT))
        self.var_lon = tk.StringVar(value=(preset.lon if preset and preset.lon else EXAMPLE_LON_TEXT))
        self.var_speed = tk.StringVar(
            value=str(preset.speed if preset and preset.speed is not None else EXAMPLE_SPEED_KN)
        )
        self.var_auto = tk.BooleanVar(value=bool((self.settings.get("ais") or {}).get("auto_refresh")))
        self.var_status = tk.StringVar(value="请填写船位，并在「修改航线」中填写您自己的点位与返航港。程序不预置地点或坐标。")
        self.var_ais_status = tk.StringVar(value="数据源：手动输入")
        self.var_remind_status = tk.StringVar(value="")
        _rmin = self.settings.get("remind_interval_min")
        try:
            _rmin_f = float(_rmin if _rmin is not None else DEFAULT_REMIND_INTERVAL_MIN)
        except (TypeError, ValueError):
            _rmin_f = DEFAULT_REMIND_INTERVAL_MIN
        _rmin_f = min(REMIND_INTERVAL_MIN_MAX, max(REMIND_INTERVAL_MIN_MIN, _rmin_f))
        if abs(_rmin_f - round(_rmin_f)) < 1e-9:
            _rmin_s = str(int(round(_rmin_f)))
        else:
            _rmin_s = f"{_rmin_f:g}"
        self.var_remind_min = tk.StringVar(value=_rmin_s)
        self._route_spec = route_spec_from_settings(self.settings)
        self._target_index = self._route_spec.target_index

        def _labeled_entry(parent, label, var, width, hint=""):
            box = ttk.Frame(parent)
            ttk.Label(box, text=label).pack(side=tk.LEFT, padx=(0, 4))
            entry = ttk.Entry(box, textvariable=var, width=width, font=self.ui_font)
            entry.pack(side=tk.LEFT)
            entry.bind("<Return>", lambda _e: self.update_position(autosave=True))
            if hint and not self._compact:
                ttk.Label(box, text=hint, foreground="#7a7468", font=self.small_font).pack(side=tk.LEFT, padx=(4, 0))
            return box, entry

        # 先铺底栏，保证任务栏/小屏幕下状态栏不被挤出
        status = ttk.Frame(root, padding=(8, 2, 8, 6))
        status.pack(side=tk.BOTTOM, fill=tk.X)
        ttk.Label(status, textvariable=self.var_status, foreground="#4a4650", font=self.small_font).pack(side=tk.LEFT)
        ttk.Label(status, textvariable=self.var_remind_status, foreground="#8a5a00", font=self.small_font).pack(side=tk.LEFT, padx=(12, 0))
        ttk.Checkbutton(status, text="自动刷新", variable=self.var_auto, command=self._on_toggle_auto).pack(side=tk.RIGHT, padx=8)
        ttk.Label(status, textvariable=self.var_ais_status, foreground="#3b5bdb", font=self.small_font).pack(side=tk.RIGHT, padx=(8, 0))

        pad_x = 2 if self._compact else 3
        bar_pad = (6, 4, 6, 2) if self._compact else (8, 6, 8, 2)
        self._toolbar = ttk.Frame(root, padding=bar_pad)
        self._toolbar.pack(side=tk.TOP, fill=tk.X)

        # 第 1 行：船位输入 + 最常用的「更新位置」「从截图识别」（宽度不够时自动折行）
        self._bar_input = FlowBar(self._toolbar, padx=pad_x, pady=2)
        self._bar_input.pack(fill=tk.X)
        # 小屏幕上标题已在窗口标题栏里，工具栏不再占位，把位置留给关键按钮
        if not self._compact:
            self._bar_input.add(ttk.Label(self._bar_input.frame, text=APP_TITLE, font=self.title_font), padx=(0, 8))
        name_w, coord_w, spd_w = (13, 11, 5) if self._compact else (14, 14, 5)
        box, self.ent_name = _labeled_entry(self._bar_input.frame, "船名", self.var_name, name_w)
        self._bar_input.add(box)
        box, self.ent_lat = _labeled_entry(self._bar_input.frame, "纬度", self.var_lat, coord_w, "请填写")
        self._bar_input.add(box)
        box, self.ent_lon = _labeled_entry(self._bar_input.frame, "经度", self.var_lon, coord_w, "请填写")
        self._bar_input.add(box)
        box, self.ent_speed = _labeled_entry(self._bar_input.frame, "航速（节）", self.var_speed, spd_w)
        self._bar_input.add(box)
        self.btn_update = ttk.Button(
            self._bar_input.frame, text="更新位置", style="Accent.TButton",
            command=lambda: self.update_position(autosave=True),
        )
        self._bar_input.add(self.btn_update, padx=6 if not self._compact else 4)
        self.btn_ocr = ttk.Button(
            self._bar_input.frame, text="从截图识别", style="Accent.TButton",
            command=self.recognize_from_screenshot,
        )
        self._bar_input.add(self.btn_ocr)

        # 第 2 行：报时
        self._bar_remind = FlowBar(self._toolbar, padx=pad_x, pady=2)
        self._bar_remind.pack(fill=tk.X, pady=(2, 0))
        self.btn_remind_start = ttk.Button(self._bar_remind.frame, text="开始报时", command=self.start_remind)
        self._bar_remind.add(self.btn_remind_start)
        self.btn_remind_stop = ttk.Button(self._bar_remind.frame, text="结束报时", command=self.stop_remind, state=tk.DISABLED)
        self._bar_remind.add(self.btn_remind_stop)
        self._bar_remind.add(ttk.Label(self._bar_remind.frame, text="间隔(分钟)"), padx=(8, 2))
        self.spn_remind = ttk.Spinbox(
            self._bar_remind.frame,
            from_=REMIND_INTERVAL_MIN_MIN,
            to=REMIND_INTERVAL_MIN_MAX,
            increment=0.5,
            width=5 if self._compact else 6,
            textvariable=self.var_remind_min,
            command=self._on_remind_interval_commit,
        )
        self._bar_remind.add(self.spn_remind, padx=(0, 4))
        self.spn_remind.bind("<Return>", self._on_remind_interval_commit)
        self.spn_remind.bind("<FocusOut>", self._on_remind_interval_commit)
        self.btn_return_now = ttk.Button(self._bar_remind.frame, text="立即返航", command=self.return_now)
        self._bar_remind.add(self.btn_return_now, padx=(10, 2))
        self.btn_restore_route = ttk.Button(self._bar_remind.frame, text="恢复原航线", command=self.restore_original_route, state=tk.DISABLED)
        self._bar_remind.add(self.btn_restore_route)
        self.btn_edit_route = ttk.Button(self._bar_remind.frame, text="修改航线", command=self.edit_route)
        self._bar_remind.add(self.btn_edit_route)

        # 第 3 行：导出 / 复制 / 设置（窄屏自动折行；全部功能也可从菜单进入）
        self._bar_tools = FlowBar(self._toolbar, padx=pad_x, pady=2)
        self._bar_tools.pack(fill=tk.X, pady=(2, 0))
        self.btn_fetch = ttk.Button(self._bar_tools.frame, text="获取实时位置", command=self.fetch_live_position)
        self._bar_tools.add(self.btn_fetch)
        self.btn_export = ttk.Button(self._bar_tools.frame, text="导出图片", command=self.export_image)
        self._bar_tools.add(self.btn_export)
        self.btn_csv = ttk.Button(self._bar_tools.frame, text="导出历史 CSV", command=self.export_csv)
        self._bar_tools.add(self.btn_csv)
        self.btn_copy_win = ttk.Button(self._bar_tools.frame, text="复制界面截图", command=self.copy_window_screenshot)
        self._bar_tools.add(self.btn_copy_win)
        self.btn_copy_chart = ttk.Button(self._bar_tools.frame, text="复制航线图", command=self.copy_chart_image)
        self._bar_tools.add(self.btn_copy_chart)
        self.btn_settings = ttk.Button(self._bar_tools.frame, text="航线与数据设置", command=self.open_settings)
        self._bar_tools.add(self.btn_settings)
        self._flow_bars = (self._bar_input, self._bar_remind, self._bar_tools)
        self._toolbar.bind("<Configure>", self._on_toolbar_configure, add="+")
        self.root.after_idle(self._reflow_toolbars)

        root.bind_all("<Control-v>", self._paste_screenshot)
        root.bind_all("<Control-V>", self._paste_screenshot)
        root.bind_all("<Control-Shift-C>", self.copy_window_screenshot)
        root.bind_all("<Control-Shift-c>", self.copy_window_screenshot)

        # ----- 可拖动分割：上图+侧栏，下历史 -----
        self._vpaned = ttk.Panedwindow(root, orient=tk.VERTICAL)
        self._vpaned.pack(fill=tk.BOTH, expand=True, padx=6, pady=(0, 4))

        upper = ttk.Frame(self._vpaned)
        self._hpaned = ttk.Panedwindow(upper, orient=tk.HORIZONTAL)
        self._hpaned.pack(fill=tk.BOTH, expand=True)

        chart_frame = ttk.Frame(self._hpaned)
        self._chart_frame = chart_frame
        self.fig = Figure(figsize=(6.0, 4.0) if self._compact else (9.4, 7.0), dpi=100)
        self.fig.set_facecolor(FIG_FACE)
        self.canvas = FigureCanvasTkAgg(self.fig, master=chart_frame)
        self._canvas_widget = self.canvas.get_tk_widget()
        try:
            self._canvas_widget.configure(background=FIG_FACE, highlightthickness=0, borderwidth=0)
        except Exception:
            pass
        self._canvas_widget.pack(fill=tk.BOTH, expand=True)
        # add='+' 保留 matplotlib 自带的 resize（会按 DPI 调整 PhotoImage，避免图被裁切或右侧留白）
        self._canvas_widget.bind("<Configure>", self._on_chart_configure, add="+")

        # 右侧可滚动面板（点位与返航港等在小屏幕上也可滚到）
        side_wrap = ttk.Frame(self._hpaned)
        self._side_canvas = tk.Canvas(side_wrap, highlightthickness=0, bg="#ece7dc", width=260 if self._compact else 300)
        side_vsb = ttk.Scrollbar(side_wrap, orient="vertical", command=self._side_canvas.yview)
        self._side_inner = ttk.Frame(self._side_canvas)
        self._side_win = self._side_canvas.create_window((0, 0), window=self._side_inner, anchor="nw")
        self._side_canvas.configure(yscrollcommand=side_vsb.set)
        self._side_inner.bind("<Configure>", lambda _e: self._side_canvas.configure(scrollregion=self._side_canvas.bbox("all")))
        self._side_canvas.bind("<Configure>", self._on_side_canvas_configure)
        self._side_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        side_vsb.pack(side=tk.RIGHT, fill=tk.Y)
        side_wrap.bind("<Enter>", self._bind_side_wheel)
        side_wrap.bind("<Leave>", self._unbind_side_wheel)

        self._hpaned.add(chart_frame, weight=4)
        self._hpaned.add(side_wrap, weight=1)

        side = self._side_inner
        prog = ttk.LabelFrame(side, text="航线进度", padding=8)
        prog.pack(fill=tk.X, pady=(4, 6), padx=4)
        self.var_target = tk.StringVar(value="当前目标站：—")
        self.var_remain = tk.StringVar(value="距下一站：—    剩余全程：—")
        self.var_eta = tk.StringVar(value="预计返港：—")
        self.lbl_target = ttk.Label(prog, textvariable=self.var_target, font=self.ui_font_b, justify="left", wraplength=200)
        self.lbl_target.pack(anchor="w")
        self.lbl_remain = ttk.Label(prog, textvariable=self.var_remain, font=self.small_font, justify="left", wraplength=200)
        self.lbl_remain.pack(anchor="w", pady=2)
        self.lbl_eta = ttk.Label(prog, textvariable=self.var_eta, font=self.small_font, justify="left", wraplength=200)
        self.lbl_eta.pack(anchor="w")
        nav = ttk.Frame(prog)
        nav.pack(fill=tk.X, pady=(6, 0))
        nav_a = ttk.Frame(nav)
        nav_a.pack(fill=tk.X)
        ttk.Button(nav_a, text="上一站", command=self.prev_target).pack(side=tk.LEFT, padx=2)
        ttk.Button(nav_a, text="下一站", command=self.next_target).pack(side=tk.LEFT, padx=2)
        ttk.Button(nav, text="重置航线", command=self.reset_route).pack(anchor="w", padx=2, pady=(4, 0))

        ttk.Label(side, text="航段明细", font=self.ui_font_b).pack(anchor="w", pady=(2, 4), padx=4)
        self.detail_frame = ttk.Frame(side)
        self.detail_frame.pack(fill=tk.X, expand=False, padx=4)

        ref = ttk.LabelFrame(side, text="点位与返航港（在「修改航线」中填写）", padding=8)
        ref.pack(fill=tk.X, pady=(6, 8), padx=4)
        self.var_ref = tk.StringVar()
        self.lbl_ref = ttk.Label(ref, textvariable=self.var_ref, font=self.small_font, justify="left", wraplength=200)
        self.lbl_ref.pack(anchor="w")
        self._refresh_ref_text()

        bottom = ttk.LabelFrame(self._vpaned, text="历史记录", padding=(8, 4))
        cols = ("时间", "船名", "纬度", "经度", "航速", "当前目标", "距下一站", "剩余全程", "最近点位")
        self.tree = ttk.Treeview(bottom, columns=cols, show="headings", height=self._tree_height)
        widths = (180, 100, 100, 110, 48, 100, 72, 72, 86)
        for c, w in zip(cols, widths):
            self.tree.heading(c, text=c)
            self.tree.column(c, width=w, anchor="center", minwidth=48, stretch=True)
        vsb = ttk.Scrollbar(bottom, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        vsb.pack(side=tk.RIGHT, fill=tk.Y)

        self._vpaned.add(upper, weight=4)
        self._vpaned.add(bottom, weight=1)

        root.bind("<Return>", lambda _e: self.update_position(autosave=True))
        root.protocol("WM_DELETE_WINDOW", self._on_close)
        root.bind("<Configure>", self._on_root_configure)

        self.worker = AisWorker(self._ais_success_threadsafe, self._ais_error_threadsafe)
        self.worker.update(self.settings)
        self._sync_ais_status_label()
        if getattr(preset, "target_index", None) is not None:
            self._target_index = preset.target_index
            self._route_spec.target_index = preset.target_index
        root.after(80, self._startup_prompt)
        root.after(200, self._apply_sashes)
        demo = getattr(preset, "demo_route", None) if preset is not None else None
        if demo:
            root.after(400, lambda: self.apply_demo_route(demo))
        self._build_menubar()
        # 窗口先显示出来，再在后台预加载识别模型，避免点「从截图识别」时卡住
        root.after(400, self._preload_ocr_engine)

    def _build_menubar(self) -> None:
        import tkinter as tk

        font = getattr(self, "ui_font", None)
        menubar = tk.Menu(self.root, font=font) if font else tk.Menu(self.root)
        kw = {"tearoff": 0}
        if font:
            kw["font"] = font

        file_menu = tk.Menu(menubar, **kw)
        file_menu.add_command(label="导出图片", command=self.export_image)
        file_menu.add_command(label="导出历史 CSV", command=self.export_csv)
        file_menu.add_separator()
        file_menu.add_command(label="复制界面截图", command=self.copy_window_screenshot, accelerator="Ctrl+Shift+C")
        file_menu.add_command(label="复制航线图", command=self.copy_chart_image)
        file_menu.add_separator()
        file_menu.add_command(label="退出", command=self._on_close)
        menubar.add_cascade(label="文件", menu=file_menu)

        tool_menu = tk.Menu(menubar, **kw)
        tool_menu.add_command(label="更新位置", command=lambda: self.update_position(autosave=True))
        tool_menu.add_command(label="从截图识别", command=self.recognize_from_screenshot, accelerator="Ctrl+V")
        tool_menu.add_command(label="获取实时位置", command=self.fetch_live_position)
        tool_menu.add_separator()
        tool_menu.add_command(label="航线与数据设置", command=self.open_settings)
        menubar.add_cascade(label="工具", menu=tool_menu)

        route_menu = tk.Menu(menubar, **kw)
        route_menu.add_command(label="立即返航", command=self.return_now)
        route_menu.add_command(label="恢复原航线", command=self.restore_original_route, state=tk.DISABLED)
        route_menu.add_command(label="修改航线", command=self.edit_route)
        route_menu.add_separator()
        route_menu.add_command(label="上一站", command=self.prev_target)
        route_menu.add_command(label="下一站", command=self.next_target)
        route_menu.add_command(label="重置航线", command=self.reset_route)
        self._menu_route = route_menu
        menubar.add_cascade(label="航线", menu=route_menu)

        remind_menu = tk.Menu(menubar, **kw)
        remind_menu.add_command(label="开始报时", command=self.start_remind)
        remind_menu.add_command(label="结束报时", command=self.stop_remind, state=tk.DISABLED)
        self._menu_remind = remind_menu
        menubar.add_cascade(label="报时", menu=remind_menu)

        help_menu = tk.Menu(menubar, **kw)
        help_menu.add_command(label="打开日志文件夹", command=self.open_log_folder)
        help_menu.add_separator()
        help_menu.add_command(label="关于", command=self._show_about)
        menubar.add_cascade(label="帮助", menu=help_menu)

        self._menubar = menubar
        self.root.config(menu=menubar)
        # 菜单栏会占掉一部分高度，需再次限制在工作区内，避免底部被裁切
        try:
            self._work_w, self._work_h, compact = fit_root_to_work_area(self.root)
            if compact:
                self._compact = True
        except Exception:
            pass
        self.root.after_idle(self._reflow_toolbars)
        self._sync_route_controls()

    def _on_toolbar_configure(self, event) -> None:
        if event.widget is not getattr(self, "_toolbar", None):
            return
        aid = getattr(self, "_toolbar_reflow_after", None)
        if aid is not None:
            try:
                self.root.after_cancel(aid)
            except Exception:
                pass
        self._toolbar_reflow_after = self.root.after(40, self._reflow_toolbars)

    def _reflow_toolbars(self) -> None:
        self._toolbar_reflow_after = None
        for bar in getattr(self, "_flow_bars", ()):
            try:
                bar.reflow()
            except Exception:
                pass

    def _sync_side_wraplength(self, width: int | None = None) -> None:
        try:
            w = int(width if width is not None else self._side_canvas.winfo_width())
        except Exception:
            return
        if w <= 1:
            return
        wrap = max(80, w - 28)
        self._side_wraplength = wrap
        for lbl in (getattr(self, "lbl_target", None), getattr(self, "lbl_remain", None),
                    getattr(self, "lbl_eta", None), getattr(self, "lbl_ref", None)):
            if lbl is None:
                continue
            try:
                lbl.configure(wraplength=wrap)
            except Exception:
                pass

    def _sync_remind_controls(self) -> None:
        tk = self._tk
        running = bool(self._remind_running)
        start_st = tk.DISABLED if running else tk.NORMAL
        stop_st = tk.NORMAL if running else tk.DISABLED
        try:
            self.btn_remind_start.configure(state=start_st)
            self.btn_remind_stop.configure(state=stop_st)
        except Exception:
            pass
        menu = getattr(self, "_menu_remind", None)
        if menu is not None:
            try:
                menu.entryconfig("开始报时", state=start_st)
                menu.entryconfig("结束报时", state=stop_st)
            except Exception:
                pass

    def open_log_folder(self) -> None:
        import subprocess

        d = get_user_dir()
        d.mkdir(parents=True, exist_ok=True)
        logp = get_error_log_path()
        if not logp.exists():
            try:
                logp.write_text("（尚无错误记录。若识别或程序出错，详细追踪会写在这里。）\n", encoding="utf-8")
            except Exception:
                pass
        path = str(d)
        try:
            if sys.platform == "win32":
                os.startfile(path)  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.Popen(["open", path])
            else:
                subprocess.Popen(["xdg-open", path])
        except Exception as e:
            self.messagebox.showinfo("日志文件夹", f"日志位于：\n{path}\n\n打开失败：{e}")

    def _show_about(self) -> None:
        self.messagebox.showinfo(
            "关于",
            f"{APP_TITLE}  v{APP_VERSION}\n\n"
            "离线识别 AIS 截图中的经纬度与航速，测算到您填写的点位的距离并绘制航线图。\n"
            "程序不预置点位、地点或坐标。请在「修改航线」中填写您自己的数据。\n\n"
            f"日志目录：{get_user_dir()}",
        )

    def _preload_ocr_engine(self) -> None:
        def worker():
            try:
                from ais_ocr import preload_ocr_engine
                ok, err = preload_ocr_engine()
                if not ok:
                    self._ocr_preload_error = err
                    try:
                        log_message("预加载识别引擎失败", str(err))
                    except Exception:
                        pass
            except Exception as e:
                self._ocr_preload_error = str(e)
                try:
                    log_exception("预加载识别引擎失败", e)
                except Exception:
                    pass

        threading.Thread(target=worker, name="ocr-preload", daemon=True).start()

    def _on_side_canvas_configure(self, event) -> None:
        try:
            self._side_canvas.itemconfigure(self._side_win, width=max(1, event.width))
        except Exception:
            pass
        self._sync_side_wraplength(event.width)

    def _bind_side_wheel(self, _event=None) -> None:
        self.root.bind_all("<MouseWheel>", self._on_side_wheel)
        self.root.bind_all("<Button-4>", self._on_side_wheel)
        self.root.bind_all("<Button-5>", self._on_side_wheel)

    def _unbind_side_wheel(self, _event=None) -> None:
        self.root.unbind_all("<MouseWheel>")
        self.root.unbind_all("<Button-4>")
        self.root.unbind_all("<Button-5>")

    def _on_side_wheel(self, event):
        if getattr(event, "num", None) == 4 or getattr(event, "delta", 0) > 0:
            self._side_canvas.yview_scroll(-1, "units")
        else:
            self._side_canvas.yview_scroll(1, "units")
        return "break"

    def _on_root_configure(self, event) -> None:
        if event.widget is not self.root:
            return
        # 仅首次定位分割条，之后尊重用户拖动
        if not self._sash_done and event.width > 100 and event.height > 100:
            self.root.after_idle(self._apply_sashes)

    def _apply_sashes(self) -> None:
        if self._sash_done:
            return
        try:
            self.root.update_idletasks()
            H = int(self._vpaned.winfo_height())
            W = int(self._hpaned.winfo_width())
            if H < 80 or W < 80:
                return
            # 小屏幕上历史区略矮一些，把空间留给右侧「重置航线」等按钮
            if self._compact:
                hist = min(max(int(H * 0.20), 72), 140)
            else:
                hist = min(max(int(H * 0.22), 88), 200)
            self._vpaned.sashpos(0, max(80, H - hist))
            side = 250 if self._compact else 310
            self._hpaned.sashpos(0, max(160, W - side))
            self._sash_done = True
        except Exception:
            pass

    def _on_chart_configure(self, event) -> None:
        if event.widget is not getattr(self, "_canvas_widget", None):
            return
        if event.width < 40 or event.height < 40:
            return
        if self._resize_after is not None:
            try:
                self.root.after_cancel(self._resize_after)
            except Exception:
                pass
        # 图幅与 PhotoImage 交给 matplotlib 的 resize；这里只在尺寸稳定后重排布局
        self._resize_after = self.root.after(120, self._relayout_chart)

    def _relayout_chart(self) -> None:
        self._resize_after = None
        widget = getattr(self, "_canvas_widget", None)
        if widget is None or self.current is None:
            return
        try:
            w, h = int(widget.winfo_width()), int(widget.winfo_height())
        except Exception:
            return
        if w < 40 or h < 40:
            return
        try:
            render_chart(self.fig, self.current)
        except Exception:
            return
        try:
            self.canvas.draw_idle()
        except Exception:
            pass

    def _refresh_ref_text(self) -> None:
        lines = []
        spec = getattr(self, "_route_spec", None)
        if spec is None:
            spec = route_spec_from_settings(self.settings)
        for w in spec.waypoints:
            tag = ""
            if not w.included:
                tag = "  （已跳过）"
            if w.lat is None or w.lon is None or not w.lat_dms or not w.lon_dms:
                coord = "待填写坐标"
            else:
                coord = f"{w.lat_dms}  {w.lon_dms}"
            lines.append(f"{w.display_label()}{tag}  {coord}")
        self.var_ref.set("\n".join(lines) or "请点「修改航线」添加点位并填写坐标。")

    def _sync_ais_status_label(self) -> None:
        ais = self.settings.get("ais") or {}
        src = str(ais.get("source") or "manual")
        names = {"manual": "手动输入", "shipxy": "船讯网", "custom": "自定义 URL"}
        extra = ""
        if src != "manual":
            extra = f"  MMSI {ais.get('mmsi') or '—'}"
            if self.var_auto.get():
                extra += f"  间隔 {max(1, int(ais.get('interval_sec') or 300) // 60)} 分钟"
        self.var_ais_status.set("数据源：" + names.get(src, src) + extra)

    def _on_toggle_auto(self) -> None:
        self.settings.setdefault("ais", {})
        self.settings["ais"]["auto_refresh"] = bool(self.var_auto.get())
        if self.var_auto.get() and str(self.settings["ais"].get("source") or "manual") == "manual":
            self.var_auto.set(False)
            self.settings["ais"]["auto_refresh"] = False
            self.messagebox.showinfo("提示", "请先在「航线与数据设置」中选择船讯网或自定义 URL，并填写 Key / MMSI。")
            return
        try:
            save_settings(self.settings)
        except Exception:
            pass
        self.worker.update(self.settings)
        self._sync_ais_status_label()
        if self.var_auto.get():
            self.var_status.set("已开启自动刷新，正在按设定间隔获取船位。")

    def _paste_screenshot(self, event=None):
        # 只查剪贴板（Pillow），不在这里导入 OCR 引擎；无图片则放行给输入框粘贴文字
        im, err = probe_clipboard_image()
        if im is None:
            return None
        self._run_ocr(im, source_name="剪贴板")
        return "break"

    def recognize_from_screenshot(self, path: Optional[str] = None, *, auto_apply: bool = False, on_done=None) -> None:
        """从截图识别。剪贴板检查与文件对话框立即执行，不先导入识别引擎。"""
        if getattr(self, "_ocr_busy", False):
            self.var_status.set("正在识别，请稍候…")
            return
        try:
            if path:
                self._run_ocr(path, source_name="文件", auto_apply=auto_apply, on_done=on_done)
                return
            self.var_status.set("正在检查剪贴板…")
            try:
                self.root.update_idletasks()
            except Exception:
                pass
            im, err = probe_clipboard_image()
            if err and im is None:
                # 读取剪贴板本身出错：记日志并继续走文件选择，不要被误认为没反应
                try:
                    log_message("读取剪贴板", err)
                except Exception:
                    pass
                self.var_status.set(err + " 请选择截图文件…")
            elif im is not None:
                self._run_ocr(im, source_name="剪贴板")
                return
            else:
                self.var_status.set("剪贴板中没有图片，正在打开文件选择窗口…")
            try:
                self.root.update_idletasks()
                self.root.update()
            except Exception:
                pass
            chosen = self._ask_screenshot_file()
            if chosen:
                self._run_ocr(chosen, source_name="文件")
            else:
                self.var_status.set("已取消选择截图。")
        except Exception as e:
            try:
                log_exception("从截图识别", e)
            except Exception:
                pass
            self._show_logged_error("从截图识别失败", e)
            self.var_status.set(f"从截图识别失败：{e}")

    def _ask_screenshot_file(self) -> str:
        from tkinter import filedialog

        # 父窗口 + 短暂置顶，避免文件对话框跑到窗口后面
        try:
            self.root.lift()
            self.root.focus_force()
            self.root.attributes("-topmost", True)
            self.root.update_idletasks()
        except Exception:
            pass
        try:
            path = filedialog.askopenfilename(
                parent=self.root,
                title="选择船讯网 AIS 信息截图",
                filetypes=[
                    ("图片", "*.jpg *.jpeg *.png *.bmp *.webp *.tif *.tiff"),
                    ("所有文件", "*.*"),
                ],
            )
        finally:
            try:
                self.root.attributes("-topmost", False)
                self.root.lift()
            except Exception:
                pass
        return path or ""

    def _open_ocr_progress(self):
        import tkinter as tk
        from tkinter import ttk

        win = tk.Toplevel(self.root)
        win.title("正在识别")
        win.transient(self.root)
        win.resizable(False, False)
        try:
            win.attributes("-topmost", True)
        except Exception:
            pass
        frm = ttk.Frame(win, padding=20)
        frm.pack(fill=tk.BOTH, expand=True)
        ttk.Label(
            frm,
            text="正在识别…（首次需加载模型，约10-30秒）",
            font=self.ui_font,
        ).pack(pady=(0, 12))
        bar = ttk.Progressbar(frm, mode="indeterminate", length=280)
        bar.pack()
        bar.start(12)
        win.update_idletasks()
        # 居中于主窗口
        try:
            win.update_idletasks()
            rw, rh = self.root.winfo_width(), self.root.winfo_height()
            rx, ry = self.root.winfo_rootx(), self.root.winfo_rooty()
            ww, wh = win.winfo_reqwidth(), win.winfo_reqheight()
            win.geometry(f"+{rx + max(0, (rw - ww) // 2)}+{ry + max(0, (rh - wh) // 3)}")
        except Exception:
            pass
        try:
            win.grab_set()
        except Exception:
            pass
        return win

    def _show_logged_error(self, title: str, exc) -> None:
        if getattr(self, "_selftest_mode", False):
            return
        path = get_error_log_path()
        self.messagebox.showerror(
            title,
            f"{exc}\n\n详细信息已写入：\n{path}",
            parent=self.root,
        )

    def _run_ocr(self, source, source_name: str = "截图", *, auto_apply: bool = False, on_done=None) -> None:
        """在后台线程中识别，主线程只负责进度窗口与结果弹窗。"""
        if getattr(self, "_ocr_busy", False):
            self.var_status.set("正在识别，请稍候…")
            return
        self._ocr_busy = True
        self.var_status.set(f"正在识别{source_name}中的位置信息，请稍候…")
        try:
            self.root.update_idletasks()
        except Exception:
            pass

        # 将剪贴板 PIL 图落到文件，便于在工作线程中安全打开
        work_source = source
        try:
            from PIL import Image
            if isinstance(source, Image.Image):
                tmp = get_user_dir() / "_clipboard_ocr.png"
                source.convert("RGB").save(tmp)
                work_source = tmp
        except Exception:
            work_source = source

        progress = None
        if not getattr(self, "_selftest_mode", False):
            try:
                progress = self._open_ocr_progress()
            except Exception as e:
                try:
                    log_exception("打开识别进度窗口", e)
                except Exception:
                    pass

        def worker():
            err = None
            fix = None
            try:
                from ais_ocr import ocr_ais_image
                fix = ocr_ais_image(work_source)
            except Exception as e:
                err = e
                try:
                    log_exception(f"识别{source_name}失败", e)
                except Exception:
                    pass

            def finish():
                self._ocr_busy = False
                try:
                    if progress is not None:
                        progress.destroy()
                except Exception:
                    pass
                try:
                    if err is not None:
                        self.var_status.set(f"识别失败：{err}")
                        self._show_logged_error("识别失败", err)
                    elif fix is None:
                        self.var_status.set("识别失败：无结果")
                    elif not fix.ok():
                        detail = fix.error or "未能解析出经纬度"
                        try:
                            log_message("未能识别坐标", detail + ("" if not fix.raw_texts else "\n" + "\n".join(fix.raw_texts[:20])))
                        except Exception:
                            pass
                        extra = ""
                        if fix.raw_texts:
                            extra = "\n\n识别到的文字：\n" + "\n".join(fix.raw_texts[:20])
                        if not getattr(self, "_selftest_mode", False):
                            self.messagebox.showerror("未能识别坐标", detail + extra, parent=self.root)
                        self.var_status.set(detail)
                    elif auto_apply or getattr(self, "_selftest_mode", False):
                        self._apply_ocr_fix(fix)
                    else:
                        if not self._confirm_ocr_fix(fix):
                            self.var_status.set("已取消应用识别结果。")
                        else:
                            self._apply_ocr_fix(fix)
                except Exception as e2:
                    try:
                        log_exception("处理识别结果", e2)
                    except Exception:
                        pass
                    self._show_logged_error("处理识别结果失败", e2)
                finally:
                    if on_done is not None:
                        try:
                            on_done(fix, err)
                        except Exception as e3:
                            try:
                                log_exception("识别完成回调", e3)
                            except Exception:
                                pass

            try:
                self.root.after(0, finish)
            except Exception:
                finish()

        threading.Thread(target=worker, name="ocr-worker", daemon=True).start()

    def _confirm_ocr_fix(self, fix) -> bool:
        """弹出可编辑的确认框，用户确认后再写入。"""
        import tkinter as tk
        from tkinter import ttk

        result = {"ok": False}
        win = tk.Toplevel(self.root)
        win.title("确认识别结果")
        win.transient(self.root)
        win.resizable(False, False)
        frm = ttk.Frame(win, padding=16)
        frm.pack(fill=tk.BOTH, expand=True)
        ttk.Label(frm, text="请核对从截图识别出的数据，确认或修改后再应用：", font=self.ui_font).grid(
            row=0, column=0, columnspan=2, sticky="w", pady=(0, 10)
        )
        var_lat = tk.StringVar(value=fix.lat_text or "")
        var_lon = tk.StringVar(value=fix.lon_text or "")
        var_name = tk.StringVar(value=fix.name or self.var_name.get())
        # 识别航速为 0（在泊）时，确认框预填当前计划航速，避免测算用时变成无效
        recognized_speed = fix.speed
        if recognized_speed is not None and recognized_speed > 0:
            var_speed = tk.StringVar(value=f"{recognized_speed:g}")
            speed_hint = ""
        else:
            var_speed = tk.StringVar(value=self.var_speed.get() or "12")
            if recognized_speed is not None and recognized_speed == 0:
                speed_hint = "识别到航速 0.0（在泊）。已填入当前计划航速用于测算，可修改。"
            else:
                speed_hint = "截图中未识别出航速，已保留当前计划航速。"

        def row(r, label, var, width=22):
            ttk.Label(frm, text=label).grid(row=r, column=0, sticky="e", padx=(0, 8), pady=4)
            ttk.Entry(frm, textvariable=var, width=width, font=self.ui_font).grid(row=r, column=1, sticky="w", pady=4)

        row(1, "纬度", var_lat)
        row(2, "经度", var_lon)
        row(3, "航速（节）", var_speed, width=10)
        row(4, "船名", var_name)
        if speed_hint:
            ttk.Label(frm, text=speed_hint, foreground="#6a5a1a", wraplength=360).grid(
                row=5, column=0, columnspan=2, sticky="w", pady=(4, 8)
            )
        if fix.mmsi:
            ttk.Label(frm, text=f"MMSI：{fix.mmsi}", foreground="#555").grid(
                row=6, column=0, columnspan=2, sticky="w"
            )

        def apply():
            fix.lat_text_override = var_lat.get().strip()
            fix.lon_text_override = var_lon.get().strip()
            fix.name_override = var_name.get().strip()
            fix.speed_override = var_speed.get().strip()
            result["ok"] = True
            win.destroy()

        btns = ttk.Frame(frm)
        btns.grid(row=7, column=0, columnspan=2, pady=(12, 0), sticky="e")
        ttk.Button(btns, text="应用并更新", style="Accent.TButton", command=apply).pack(side=tk.LEFT, padx=4)
        ttk.Button(btns, text="取消", command=win.destroy).pack(side=tk.LEFT, padx=4)
        win.protocol("WM_DELETE_WINDOW", win.destroy)
        win.grab_set()
        win.wait_window()
        return bool(result["ok"])

    def _apply_ocr_fix(self, fix) -> None:
        lat_s = getattr(fix, "lat_text_override", None) or fix.lat_text
        lon_s = getattr(fix, "lon_text_override", None) or fix.lon_text
        name_s = getattr(fix, "name_override", None)
        if name_s is None:
            name_s = fix.name
        speed_s = getattr(fix, "speed_override", None)
        self.var_lat.set(lat_s or "")
        self.var_lon.set(lon_s or "")
        if name_s:
            self.var_name.set(name_s)
        applied_speed = None
        if speed_s is not None and str(speed_s).strip() != "":
            try:
                applied_speed = float(str(speed_s).strip())
            except ValueError:
                applied_speed = None
        if applied_speed is not None and applied_speed > 0:
            self.var_speed.set(str(speed_s).strip())
        # 0 或无效则保留原计划航速
        stamp = format_when(datetime.now(LOCAL_TZ))
        sog = ""
        if fix.speed is not None:
            sog = f"  识别航速 {fix.speed:g} 节"
            if fix.speed == 0:
                sog += "（在泊，测算使用计划航速）"
        self.var_ais_status.set(f"已从截图识别 {stamp}{sog}")
        self.update_position(autosave=True)

    def open_settings(self, hint: str | None = None, retry_fetch: bool = False) -> None:
        dlg = SettingsDialog(self.root, self.settings, on_test=self._settings_test, hint=hint)
        result = dlg.wait()
        if not result:
            return
        self.settings.update({k: result[k] for k in ("port_name", "port_lat", "port_lon", "arrival_radius_nm")})
        self.settings["ais"] = result["ais"]
        self.var_auto.set(bool(result["ais"].get("auto_refresh")))
        try:
            plat = _as_coord(self.settings.get("port_lat"))
            plon = _as_coord(self.settings.get("port_lon"))
            self._route_spec.sync_port(self.settings.get("port_name") or DEFAULT_PORT_NAME, plat, plon)
            self._persist_route()
        except Exception as e:
            try:
                save_settings(self.settings)
            except Exception:
                pass
            self.messagebox.showerror("无法保存设置", str(e))
        self._refresh_ref_text()
        self.worker.update(self.settings)
        self._sync_ais_status_label()
        if retry_fetch and (self.settings.get("ais") or {}).get("api_key", "").strip():
            self.fetch_live_position()
            return
        if self.var_lat.get().strip() and self.var_lon.get().strip():
            self.update_position()
        else:
            self.var_status.set("设置已保存。填写船位，并在「修改航线」中补全点位与返航港后再测算。")

    def fetch_live_position(self) -> None:
        """一次性从已配置的 AIS 源（默认船讯网）拉取船位并刷新界面。"""
        self.settings.setdefault("ais", {})
        ais = self.settings["ais"]
        source = str(ais.get("source") or "manual").lower()
        key = str(ais.get("api_key") or "").strip()
        # 未单独选择数据源时，本按钮默认走船讯网
        if source == "manual":
            source = "shipxy"
        if source == "shipxy" and not key:
            self.open_settings(
                hint="要获取实时位置，请先填写船讯网开放平台的 API Key（在 https://api.shipxy.com 控制台创建应用后获得），并确认 MMSI。密钥只保存在本机 settings.json，不会写入程序。",
                retry_fetch=True,
            )
            return
        if source == "custom" and not str(ais.get("custom_url") or "").strip():
            self.open_settings(
                hint="请填写自定义 URL（可用占位符 {mmsi}、{key}）以及经纬度的 JSON 路径。",
                retry_fetch=True,
            )
            return
        self.var_status.set("正在获取实时位置…")
        self.root.update_idletasks()
        cfg = json.loads(json.dumps(self.settings))
        cfg.setdefault("ais", {})["source"] = source
        self._ais_oneshot_autosave = True
        self.worker.trigger_once(cfg)

    def _settings_test(self, data: dict, var_msg) -> None:
        def _done(text):
            var_msg.set(text)

        def _work():
            try:
                fix = fetch_ais({**default_settings(), **data})
                msg = f"成功：{format_dm(fix.lat, fix.lon)}" + (f"  {fix.name}" if fix.name else "")
            except Exception as e:
                msg = str(e)
            self.root.after(0, lambda: _done(msg))

        threading.Thread(target=_work, daemon=True).start()

    def _ais_success_threadsafe(self, fix: AisFix) -> None:
        self.root.after(0, lambda: self._apply_ais_fix(fix))

    def _ais_error_threadsafe(self, message: str) -> None:
        self.root.after(0, lambda: self._show_ais_error(message))

    def _apply_ais_fix(self, fix: AisFix, *, autosave: bool = False) -> None:
        self.var_lat.set(format_dm(lat=fix.lat))
        self.var_lon.set(format_dm(lon=fix.lon))
        if fix.name:
            self.var_name.set(fix.name)
        # AIS 对地航速大于 0 时写入航速框；在泊（0）则保留用户填写的计划航速
        if fix.sog is not None and fix.sog > 0:
            self.var_speed.set(f"{fix.sog:g}")
        stamp = format_when(datetime.now(LOCAL_TZ))
        sog = f"  AIS航速 {fix.sog:g} 节" if fix.sog is not None else ""
        src_time = f"  报文时间 {fix.last_time}" if fix.last_time else ""
        self.var_ais_status.set(f"数据源已更新 {stamp}{sog}{src_time}")
        if getattr(self, "_ais_oneshot_autosave", False):
            autosave = True
            self._ais_oneshot_autosave = False
        self.update_position(autosave=autosave)

    def _show_ais_error(self, message: str) -> None:
        self.var_ais_status.set(f"获取位置失败：{message}")
        self.var_status.set(f"获取实时位置失败：{message}")

    def _persist_route(self) -> None:
        try:
            save_route_spec_to_settings(self.settings, self._route_spec)
            save_settings(self.settings)
        except Exception:
            pass
        self._sync_route_controls()

    def _sync_route_controls(self) -> None:
        tk = self._tk
        has = bool(getattr(self, "_route_spec", None) and self._route_spec.has_snapshot())
        st = tk.NORMAL if has else tk.DISABLED
        try:
            self.btn_restore_route.configure(state=st)
        except Exception:
            pass
        menu = getattr(self, "_menu_route", None)
        if menu is not None:
            try:
                menu.entryconfig("恢复原航线", state=st)
            except Exception:
                pass

    def _log_route_change(self, message: str) -> None:
        if not message:
            return
        now = datetime.now(LOCAL_TZ)
        row = {
            "时间": now.strftime("%Y-%m-%d %H:%M:%S"),
            "时区": LOCAL_TZ_LABEL,
            "船名": self.var_name.get().strip() or EXAMPLE_SHIP_NAME,
            "纬度": self.var_lat.get().strip(),
            "经度": self.var_lon.get().strip(),
            "航速_节": self.var_speed.get().strip(),
            "当前目标": message,
            "距下一站_海里": "",
            "剩余全程_海里": "",
            "最近点位": "",
        }
        self.history.append(row)
        try:
            self.tree.insert("", 0, values=(
                f"{row['时间']}（{row['时区']}）",
                row["船名"], row["纬度"], row["经度"], row["航速_节"],
                row["当前目标"], row["距下一站_海里"], row["剩余全程_海里"], row["最近点位"],
            ))
        except Exception:
            pass
        try:
            self.var_status.set(message)
        except Exception:
            pass

    def return_now(self) -> None:
        msg = immediate_return(self._route_spec)
        if not msg:
            if not getattr(self, "_selftest_mode", False):
                self.messagebox.showinfo("立即返航", "当前已经没有未到达的站点，目标就是返航港。", parent=self.root)
            return
        self._target_index = self._route_spec.target_index
        self._persist_route()
        self._log_route_change(msg)
        self.update_position(auto_advance=False, autosave=True)

    def restore_original_route(self) -> None:
        if not self._route_spec.restore_snapshot():
            if not getattr(self, "_selftest_mode", False):
                self.messagebox.showinfo("恢复原航线", "没有可恢复的航线（先使用「立即返航」后才能恢复）。", parent=self.root)
            return
        self._target_index = self._route_spec.target_index
        self._persist_route()
        self._log_route_change("航线变更：恢复原航线")
        self.update_position(auto_advance=False, autosave=True)

    def edit_route(self) -> None:
        dlg = RouteEditorDialog(
            self.root, self._route_spec,
            font=self.ui_font, font_b=self.ui_font_b, small_font=self.small_font,
        )
        result = dlg.wait()
        if result is None:
            return
        self._route_spec = result
        # 若当前目标已被跳过，前进到下一个仍保留的点
        self._route_spec.normalize()
        self._target_index = self._route_spec.target_index
        self._persist_route()
        self._log_route_change("航线变更：已应用修改后的航线")
        self._refresh_ref_text()
        self.update_position(auto_advance=False, autosave=True)

    def apply_demo_route(self, name: str) -> None:
        """测试用：在用户已经填写的航线上切换进度，不写入任何预设坐标。"""
        key = (name or "").strip().lower()
        self._route_spec.normalize()
        if key in ("normal", "default", ""):
            self.reset_route()
            return
        if key in ("return-after-1", "return_after_1", "2"):
            stations = [w for w in self._route_spec.waypoints if w.kind == "station" and w.lat is not None and w.lon is not None]
            if not stations:
                self.var_status.set("请先在「修改航线」中填写点位坐标。")
                return
            self.var_lat.set(format_dm(lat=stations[0].lat))
            self.var_lon.set(format_dm(lon=stations[0].lon))
            self._target_index = 0
            self._route_spec.target_index = 0
            self.update_position(auto_advance=True)
            self.return_now()
            return
        if key in ("skip-2", "skip_2", "3"):
            stations = [w for w in self._route_spec.waypoints if w.kind == "station"]
            if len(stations) >= 2:
                stations[1].included = False
            self._target_index = 0
            self._route_spec.target_index = 0
            self._persist_route()
            self._log_route_change("航线变更：跳过第2个点位")
            self.update_position(auto_advance=False)
            return
        if key in ("temp", "temp-point", "4"):
            self.var_status.set("请使用「修改航线」添加临时目的地，并填写您自己的坐标。")
            return

    def prev_target(self) -> None:
        self._target_index = max(0, self._target_index - 1)
        self._route_spec.target_index = self._target_index
        self._persist_route()
        self.update_position(auto_advance=False)

    def next_target(self) -> None:
        n = len(self._route_spec.active())
        self._target_index = min(n, self._target_index + 1)
        self._route_spec.target_index = self._target_index
        self._persist_route()
        self.update_position(auto_advance=False)

    def reset_route(self) -> None:
        self._route_spec.normalize()
        for w in self._route_spec.waypoints:
            w.included = True
        self._route_spec.snapshot = None
        self._route_spec.target_index = 0
        self._target_index = 0
        self._persist_route()
        self._log_route_change("航线变更：已回到起点，并保留已填写的点位")
        self._refresh_ref_text()
        self.update_position(auto_advance=False)

    def _parse_inputs(self, auto_advance: bool = True) -> FixReport:
        lat_text = self.var_lat.get().strip()
        lon_text = self.var_lon.get().strip()
        name = self.var_name.get().strip() or EXAMPLE_SHIP_NAME
        speed_raw = self.var_speed.get().strip() or str(EXAMPLE_SPEED_KN)
        try:
            speed = float(speed_raw)
        except ValueError as e:
            raise CoordinateError("航速请输入数字（节）") from e
        if speed < 0:
            raise CoordinateError("航速不能为负数")
        lat = parse_coordinate(lat_text, "lat")
        lon = parse_coordinate(lon_text, "lon")
        port_name, port_lat, port_lon = port_from_settings(self.settings)
        return compute_report(
            lat, lon, speed, name,
            port_name=port_name,
            port_lat=port_lat,
            port_lon=port_lon,
            arrival_radius_nm=float(self.settings.get("arrival_radius_nm") or DEFAULT_ARRIVAL_RADIUS_NM),
            target_index=self._target_index,
            auto_advance=auto_advance,
            route_spec=self._route_spec,
        )

    def _startup_prompt(self) -> None:
        self._refresh_ref_text()
        try:
            show_placeholder_chart(self.fig)
            self.canvas.draw_idle()
        except Exception:
            pass
        if self.var_lat.get().strip() and self.var_lon.get().strip():
            self.update_position()
            return
        self.var_status.set("请填写船位，并在「修改航线」中填写您自己的点位与返航港。程序不预置地点或坐标。")

    def update_position(self, auto_advance: bool = True, *, autosave: bool = False) -> Optional[FixReport]:
        if not self.var_lat.get().strip() or not self.var_lon.get().strip():
            self.var_status.set("请先填写纬度和经度。")
            self._refresh_ref_text()
            return None
        try:
            report = self._parse_inputs(auto_advance=auto_advance)
        except CoordinateError as e:
            self.var_status.set(str(e))
            if not getattr(self, "_selftest_mode", False):
                title = "请先填写坐标" if isinstance(e, SetupError) else "无法解析坐标"
                self.messagebox.showerror(title, str(e))
            return None
        except Exception as e:
            self.var_status.set(f"计算失败：{e}")
            self.messagebox.showerror("计算失败", str(e))
            return None

        if report.route:
            self._target_index = report.route.target_index
            if report.route.spec is not None:
                # 保留立即返航快照（compute 里 copy 时会带上）
                snap = self._route_spec.snapshot
                self._route_spec = report.route.spec
                if snap and not self._route_spec.snapshot:
                    self._route_spec.snapshot = snap
            self._persist_route()

        self.current = report
        render_chart(self.fig, report)
        self.canvas.draw_idle()
        self._refresh_details(report)
        self._append_history(report)

        saved = ""
        if autosave:
            saved = self._autosave_chart(report)

        adv = ""
        if report.route and report.route.advance_messages:
            adv = "  " + "；".join(report.route.advance_messages)
        if report.route:
            extra = f"  ·  {saved}" if saved else ""
            self.var_status.set(
                f"{format_when(report.when)}  当前目标：{report.route.target_name}  "
                f"剩余 {report.route.remaining_total_nm:.1f} 海里{extra}{adv}"
            )
        elif saved:
            self.var_status.set(saved)
        return report

    def _autosave_chart(self, report: FixReport) -> str:
        """写入 outputs/latest.png 以及带北京时间戳的副本。返回状态栏文字。"""
        try:
            out_dir = get_output_dir()
            latest = out_dir / "latest.png"
            stamped = out_dir / chart_export_filename(report.ship_name, datetime.now(LOCAL_TZ))
            save_chart(report, latest)
            save_chart(report, stamped)
            return f"已自动保存 {stamped}"
        except Exception as e:
            try:
                log_exception("自动保存航线图", e)
            except Exception:
                pass
            return f"自动保存失败：{e}"

    def _refresh_details(self, report: FixReport) -> None:
        tk = self._tk
        for child in self.detail_frame.winfo_children():
            child.destroy()
        route = report.route
        if route:
            if route.complete:
                self.var_target.set("当前目标站：已返港")
            else:
                self.var_target.set(f"当前目标站：{route.target_name}")
            self.var_remain.set(
                f"距下一站：{route.remaining_to_next_nm:.2f} 海里    剩余全程：{route.remaining_total_nm:.2f} 海里"
            )
            if route.eta_back:
                self.var_eta.set(f"预计返港：{format_when_short(route.eta_back)}    用时 {route.remaining_eta_text}")
            else:
                self.var_eta.set("预计返港：—")
            for lg in route.legs:
                if lg.is_current:
                    bg, fg, border = "#fff8e8", "#8a5a00", "#c9a227"
                    tag = "  ·  进行中"
                elif lg.is_done:
                    bg, fg, border = "#f0f0ee", DONE_COLOR, "#c0bcb4"
                    tag = "  ·  已到达"
                else:
                    bg, fg, border = "#f7f4ee", "#222", "#c8c0b0"
                    tag = ""
                card = tk.Frame(self.detail_frame, bg=bg, highlightbackground=border, highlightthickness=2, bd=0)
                card.pack(fill=tk.X, pady=3, padx=1)
                wrap = int(getattr(self, "_side_wraplength", 0) or 0)
                if wrap < 80:
                    try:
                        wrap = max(80, int(self._side_canvas.winfo_width()) - 28)
                    except Exception:
                        wrap = 200
                tk.Label(card, text=lg.title + tag, bg=bg, fg=fg, font=self.ui_font_b, anchor="w",
                         wraplength=wrap, justify="left").pack(fill=tk.X, padx=6, pady=(4, 0))
                eta = lg.duration_text(report.speed_kn)
                body = "已到达" if lg.is_done and lg.distance_nm <= 0.05 else f"{lg.distance_nm:.2f} 海里 · {eta}"
                tk.Label(card, text=body, bg=bg, fg="#333", font=self.small_font, anchor="w").pack(fill=tk.X, padx=6, pady=(0, 4))

            for w in (route.skipped or []):
                bg, fg, border = "#f3f1ef", SKIP_COLOR, "#d0ccc4"
                card = tk.Frame(self.detail_frame, bg=bg, highlightbackground=border, highlightthickness=1, bd=0)
                card.pack(fill=tk.X, pady=3, padx=1)
                tk.Label(
                    card, text=f"{w.display_label()}  ·  已跳过", bg=bg, fg=fg,
                    font=self.small_font, anchor="w", wraplength=wrap, justify="left",
                ).pack(fill=tk.X, padx=6, pady=4)
        # 各点位 / 临时点距离摘要
        from tkinter import ttk
        for r in report.results:
            d1, d2 = format_delta(r.dlat_min, r.dlon_min)
            flags = []
            if r.is_skipped:
                flags.append("已跳过")
            if r.is_visited:
                flags.append("已到达")
            if r.is_target:
                flags.append("当前目标")
            suffix = ("  " + " · ".join(flags)) if flags else ""
            color = SKIP_COLOR if r.is_skipped else (DONE_COLOR if r.is_visited else r.station.color)
            ttk.Label(
                self.detail_frame,
                text=f"{r.station.number}{r.station.name}{suffix}\n"
                     f"  {r.distance_nm:.2f} 海里（{r.distance_km:.2f} 公里）  {r.bearing:.1f}°（{compass_word(r.bearing)}）\n"
                     f"  {d1}  {d2}",
                font=self.small_font, justify="left",
                foreground=color,
            ).pack(anchor="w", pady=2)
        if route and route.spec:
            for w in route.spec.waypoints:
                if w.kind != "temp":
                    continue
                dist_m, azi = geodesic_inverse(report.ship_lat, report.ship_lon, w.lat, w.lon)
                flags = []
                if not w.included:
                    flags.append("已跳过")
                suffix = ("  " + " · ".join(flags)) if flags else ""
                color = SKIP_COLOR if not w.included else TEMP_COLOR
                ttk.Label(
                    self.detail_frame,
                    text=f"临 {w.name}{suffix}\n"
                         f"  {meters_to_nm(dist_m):.2f} 海里（{meters_to_km(dist_m):.2f} 公里）  {azi:.1f}°（{compass_word(azi)}）\n"
                         f"  {w.lat_dms}  {w.lon_dms}",
                    font=self.small_font, justify="left",
                    foreground=color,
                ).pack(anchor="w", pady=2)

    def _append_history(self, report: FixReport) -> None:
        row = report_to_row(report)
        self.history.append(row)
        values = (
            f"{row['时间']}（{row['时区']}）",
            row["船名"], row["纬度"], row["经度"], row["航速_节"],
            row["当前目标"], row["距下一站_海里"], row["剩余全程_海里"], row["最近点位"],
        )
        self.tree.insert("", 0, values=values)

    def export_image(self) -> None:
        from tkinter import filedialog

        if self.current is None:
            self.messagebox.showinfo("提示", "请先更新位置再导出图片。")
            return
        initialdir = get_output_dir()
        initialfile = chart_export_filename(self.current.ship_name, datetime.now(LOCAL_TZ))
        path = filedialog.asksaveasfilename(
            title="导出航线图", defaultextension=".png", initialfile=initialfile,
            initialdir=str(initialdir),
            filetypes=[("PNG 图片", "*.png"), ("所有文件", "*.*")],
        )
        if not path:
            return
        try:
            save_chart(self.current, Path(path))
            self.var_status.set(f"已导出图片：{path}")
        except Exception as e:
            self.messagebox.showerror("导出失败", str(e))


    def copy_window_screenshot(self, event=None):
        """截取整个程序窗口，复制到剪贴板，并保存到 outputs/screenshots。"""
        try:
            im = grab_app_window_image(self.root)
        except Exception as e:
            try:
                log_exception("复制界面截图", e)
            except Exception:
                pass
            self.var_status.set(f"截取界面失败：{e}")
            if not getattr(self, "_selftest_mode", False):
                self.messagebox.showerror("复制界面截图失败", str(e), parent=self.root)
            return "break"
        saved = None
        try:
            dest_dir = get_output_dir() / "screenshots"
            dest_dir.mkdir(parents=True, exist_ok=True)
            name = self.current.ship_name if self.current else (self.var_name.get() if hasattr(self, "var_name") else "界面")
            saved = dest_dir / chart_export_filename(f"{sanitize_filename_stem(name)}_界面", datetime.now(LOCAL_TZ))
            # chart_export_filename already adds timestamp; avoid double .png issues
            im.save(saved, format="PNG")
        except Exception as e:
            try:
                log_exception("保存界面截图", e)
            except Exception:
                pass
            saved = None
        try:
            copy_image_to_clipboard(im)
            if saved is not None:
                self.var_status.set(f"已复制到剪贴板，可直接 Ctrl+V 粘贴。  已保存 {saved}")
            else:
                self.var_status.set("已复制到剪贴板，可直接 Ctrl+V 粘贴")
        except Exception as e:
            try:
                log_exception("复制界面到剪贴板", e)
            except Exception:
                pass
            if saved is not None:
                self.var_status.set(f"截图已保存 {saved}，但复制到剪贴板失败：{e}")
            else:
                self.var_status.set(f"复制到剪贴板失败：{e}")
                if not getattr(self, "_selftest_mode", False):
                    self.messagebox.showerror("复制失败", str(e), parent=self.root)
        return "break"

    def copy_chart_image(self, event=None):
        """把完整高分辨率航线图复制到剪贴板。"""
        if self.current is None:
            self.var_status.set("请先更新位置再复制航线图。")
            if not getattr(self, "_selftest_mode", False):
                self.messagebox.showinfo("提示", "请先更新位置再复制航线图。", parent=self.root)
            return "break"
        try:
            im = render_chart_image(self.current)
            copy_image_to_clipboard(im)
            self.var_status.set("已复制到剪贴板，可直接 Ctrl+V 粘贴")
        except Exception as e:
            try:
                log_exception("复制航线图", e)
            except Exception:
                pass
            self.var_status.set(f"复制航线图失败：{e}")
            if not getattr(self, "_selftest_mode", False):
                self.messagebox.showerror("复制航线图失败", str(e), parent=self.root)
        return "break"

    def export_csv(self) -> None:
        from tkinter import filedialog

        if not self.history:
            self.messagebox.showinfo("提示", "暂无历史记录可导出。")
            return
        path = filedialog.asksaveasfilename(
            title="导出历史记录", defaultextension=".csv", initialfile="点位距离历史.csv",
            initialdir=str(OUTPUT_DIR if OUTPUT_DIR.exists() else USER_DIR),
            filetypes=[("CSV 文件", "*.csv"), ("所有文件", "*.*")],
        )
        if not path:
            return
        try:
            export_history_csv(self.history, Path(path))
            self.var_status.set(f"已导出历史：{path}")
        except Exception as e:
            self.messagebox.showerror("导出失败", str(e))

    def _format_remind_min(self, val: float) -> str:
        if abs(val - round(val)) < 1e-9:
            return str(int(round(val)))
        return f"{val:g}"

    def _parse_and_save_remind_interval(self) -> float:
        raw = (self.var_remind_min.get() or "").strip()
        try:
            val = float(raw)
        except ValueError:
            raise ValueError("请输入 0.5～180 之间的分钟数（例如 10 或 0.5）。")
        if val < REMIND_INTERVAL_MIN_MIN or val > REMIND_INTERVAL_MIN_MAX:
            raise ValueError(
                f"间隔须在 {REMIND_INTERVAL_MIN_MIN:g}～{REMIND_INTERVAL_MIN_MAX:g} 分钟之间。"
            )
        shown = self._format_remind_min(val)
        if self.var_remind_min.get() != shown:
            self.var_remind_min.set(shown)
        self.settings["remind_interval_min"] = val
        try:
            save_settings(self.settings)
        except Exception:
            pass
        return val

    def _on_remind_interval_commit(self, event=None):
        try:
            minutes = self._parse_and_save_remind_interval()
        except ValueError:
            last = self.settings.get("remind_interval_min") or DEFAULT_REMIND_INTERVAL_MIN
            try:
                self.var_remind_min.set(self._format_remind_min(float(last)))
            except Exception:
                self.var_remind_min.set("10")
            return
        if self._remind_running:
            self._schedule_next_remind()
            self.var_status.set(
                f"已按新的间隔（{self._format_remind_min(minutes)} 分钟）重新开始倒计时。"
            )

    def _remind_interval_sec(self) -> float:
        if self._remind_test_interval_sec:
            return max(1.0, float(self._remind_test_interval_sec))
        try:
            return self._parse_and_save_remind_interval() * 60.0
        except ValueError:
            return DEFAULT_REMIND_INTERVAL_MIN * 60.0

    def start_remind(self) -> None:
        try:
            minutes = self._parse_and_save_remind_interval()
        except ValueError as e:
            if not getattr(self, "_selftest_mode", False) and not self._remind_test_interval_sec:
                self.messagebox.showerror("间隔无效", str(e), parent=self.root)
            return
        if self.current is None:
            try:
                self.update_position()
            except Exception:
                pass
        self._remind_running = True
        self._sync_remind_controls()
        self._schedule_next_remind()
        if self._remind_test_interval_sec:
            self.var_status.set(f"已开始报时（测试间隔 {self._remind_test_interval_sec:g} 秒）。")
        else:
            self.var_status.set(f"已开始报时，每 {self._format_remind_min(minutes)} 分钟提醒一次。")

    def stop_remind(self, silent: bool = False) -> None:
        self._remind_running = False
        self._cancel_remind_timers()
        self._close_remind_popup()
        self._remind_next_dt = None
        self._sync_remind_controls()
        try:
            self.var_remind_status.set("")
        except Exception:
            pass
        if not silent:
            try:
                self.var_status.set("已结束报时。")
            except Exception:
                pass

    def _cancel_remind_timers(self) -> None:
        for attr in ("_remind_after_id", "_remind_tick_after_id"):
            aid = getattr(self, attr, None)
            if aid is not None:
                try:
                    self.root.after_cancel(aid)
                except Exception:
                    pass
                setattr(self, attr, None)

    def _schedule_next_remind(self) -> None:
        self._cancel_remind_timers()
        sec = self._remind_interval_sec()
        self._remind_next_dt = datetime.now(LOCAL_TZ) + timedelta(seconds=sec)
        delay_ms = max(200, int(round(sec * 1000)))
        self._remind_after_id = self.root.after(delay_ms, self._fire_remind)
        self._tick_remind_countdown()

    def _tick_remind_countdown(self) -> None:
        self._remind_tick_after_id = None
        if not self._remind_running or self._remind_next_dt is None:
            return
        now = datetime.now(LOCAL_TZ)
        remain = (self._remind_next_dt - now).total_seconds()
        hhmm = self._remind_next_dt.strftime("%H:%M")
        if remain < 0:
            remain = 0
        mins, secs = divmod(int(remain), 60)
        if mins >= 1:
            text = f"下次报时 {hhmm}（还剩 {mins}分{secs:02d}秒）"
        else:
            text = f"下次报时 {hhmm}（还剩 {secs}秒）"
        try:
            self.var_remind_status.set(text)
        except Exception:
            pass
        self._remind_tick_after_id = self.root.after(1000, self._tick_remind_countdown)

    def _fire_remind(self) -> None:
        self._remind_after_id = None
        if not self._remind_running:
            return
        report = None
        try:
            old = self.current
            report = self._parse_inputs(auto_advance=True)
            # 船位未变时保留上次定位时间，避免「更新时间」被报时时刻覆盖
            if (
                old is not None
                and abs(old.ship_lat - report.ship_lat) < 1e-8
                and abs(old.ship_lon - report.ship_lon) < 1e-8
            ):
                report.when = old.when
            self.current = report
            if report.route:
                self._target_index = report.route.target_index
            self._refresh_details(report)
        except Exception:
            report = self.current
        self._remind_fire_count = int(getattr(self, "_remind_fire_count", 0)) + 1
        try:
            self._append_remind_history(report)
        except Exception as e:
            try:
                log_exception("写入报时历史", e)
            except Exception:
                pass
        if report is not None:
            try:
                saved = self._autosave_chart(report)
                if saved and not getattr(self, "_selftest_mode", False):
                    self.var_status.set(saved)
            except Exception as e:
                try:
                    log_exception("报时自动保存", e)
                except Exception:
                    pass
        try:
            self._play_remind_sound()
        except Exception:
            pass
        try:
            self._show_remind_popup(report)
        except Exception as e:
            try:
                log_exception("显示报时弹窗", e)
            except Exception:
                pass
        if self._remind_running:
            self._schedule_next_remind()

    def _play_remind_sound(self) -> None:
        if sys.platform == "win32":
            try:
                import winsound
                winsound.MessageBeep(winsound.MB_ICONASTERISK)
                return
            except Exception:
                pass
        try:
            self.root.bell()
        except Exception:
            pass

    def _remind_popup_text(self, report: Optional[FixReport], when: datetime) -> str:
        lines = [f"报时：{format_when(when)}"]
        if report is None:
            lines.append("尚无最新船位。请先更新位置或从截图识别。")
            return "\n".join(lines)
        lines.append(f"船名：{report.ship_name}")
        lines.append(f"最新船位：{format_dm(lat=report.ship_lat)}  {format_dm(lon=report.ship_lon)}")
        lines.append(f"更新时间：{format_when(report.when)}")
        route = report.route
        if route:
            if route.complete:
                lines.append("当前目标：已返港")
                lines.append("距下一站：—")
                lines.append("剩余全程：0 海里")
            else:
                lines.append(f"当前目标：{route.target_name}")
                lines.append(f"距下一站：{route.remaining_to_next_nm:.2f} 海里")
                lines.append(f"剩余全程：{route.remaining_total_nm:.2f} 海里")
            if route.eta_back:
                lines.append(f"预计返港：{format_when_short(route.eta_back)}    用时 {route.remaining_eta_text}")
            else:
                lines.append("预计返港：—")
        else:
            lines.append("当前目标：—")
        return "\n".join(lines)

    def _close_remind_popup(self) -> None:
        aid = getattr(self, "_remind_popup_close_id", None)
        if aid is not None:
            try:
                self.root.after_cancel(aid)
            except Exception:
                pass
            self._remind_popup_close_id = None
        win = getattr(self, "_remind_popup", None)
        self._remind_popup = None
        if win is not None:
            try:
                win.destroy()
            except Exception:
                pass

    def _show_remind_popup(self, report: Optional[FixReport]) -> None:
        import tkinter as tk
        from tkinter import ttk

        self._close_remind_popup()
        when = datetime.now(LOCAL_TZ)
        body = self._remind_popup_text(report, when)
        win = tk.Toplevel(self.root)
        self._remind_popup = win
        win.title("报时提醒")
        win.resizable(False, False)
        try:
            win.transient(self.root)
        except Exception:
            pass
        try:
            win.attributes("-topmost", True)
        except Exception:
            pass
        frm = ttk.Frame(win, padding=18)
        frm.pack(fill=tk.BOTH, expand=True)
        ttk.Label(frm, text="报时提醒", font=self.title_font).pack(anchor="w", pady=(0, 8))
        ttk.Label(frm, text=body, font=self.ui_font, justify="left").pack(anchor="w")
        ttk.Label(frm, text="点击窗口任意处或等待约 30 秒后自动关闭", foreground="#6a655c", font=self.small_font).pack(
            anchor="w", pady=(10, 0)
        )

        def _close(_event=None):
            self._close_remind_popup()
            return "break"

        win.bind("<Button-1>", _close)
        frm.bind("<Button-1>", _close)
        for child in frm.winfo_children():
            try:
                child.bind("<Button-1>", _close)
            except Exception:
                pass
        win.protocol("WM_DELETE_WINDOW", lambda: self._close_remind_popup())
        win.update_idletasks()
        try:
            ww, wh = win.winfo_reqwidth(), win.winfo_reqheight()
            sw, sh = win.winfo_screenwidth(), win.winfo_screenheight()
            win.geometry(f"+{max(8, (sw - ww) // 2)}+{max(8, (sh - wh) // 4)}")
        except Exception:
            pass
        # 非模态：不 grab_set，以免挡住主窗口操作
        self._remind_popup_close_id = self.root.after(REMIND_POPUP_MS, self._close_remind_popup)
        try:
            win.lift()
            win.focus_force()
        except Exception:
            pass

    def _append_remind_history(self, report: Optional[FixReport]) -> None:
        when = datetime.now(LOCAL_TZ)
        if report is not None:
            row = report_to_row(report)
        else:
            row = {k: "" for k in HISTORY_FIELDS}
            row["船名"] = self.var_name.get() if hasattr(self, "var_name") else ""
        row["时间"] = "报时 " + when.strftime("%Y-%m-%d %H:%M:%S")
        row["时区"] = LOCAL_TZ_LABEL
        self.history.append(row)
        values = (
            f"{row['时间']}（{row['时区']}）",
            row.get("船名") or "",
            row.get("纬度") or "",
            row.get("经度") or "",
            row.get("航速_节") or "",
            row.get("当前目标") or "",
            row.get("距下一站_海里") or "",
            row.get("剩余全程_海里") or "",
            row.get("最近点位") or "",
        )
        self.tree.insert("", 0, values=values)

    def _on_close(self) -> None:
        try:
            self.stop_remind(silent=True)
        except Exception:
            pass
        try:
            self.settings["target_index"] = self._target_index
            save_settings(self.settings)
        except Exception:
            pass
        try:
            self.worker.stop()
        except Exception:
            pass
        self.root.destroy()


def capture_window(root, path: Path, delay_ms: int = 2000) -> None:
    def _do():
        root.update_idletasks()
        root.update()
        root.lift()
        try:
            root.attributes("-topmost", True)
        except Exception:
            pass
        root.update()
        path.parent.mkdir(parents=True, exist_ok=True)
        ok = False
        try:
            im = grab_app_window_image(root)
            im.save(path, format="PNG")
            ok = path.is_file() and path.stat().st_size > 0
        except Exception as e:
            print(f"窗口截图失败，改抓整屏：{e}", file=sys.stderr)
        if not ok:
            try:
                from PIL import ImageGrab
                im = ImageGrab.grab()
                if im is not None:
                    im.convert("RGB").save(path, format="PNG")
                    ok = path.is_file() and path.stat().st_size > 0
            except Exception as e:
                print(f"整屏截图失败：{e}", file=sys.stderr)
        if not ok:
            import shutil
            import subprocess
            x, y = int(root.winfo_rootx()), int(root.winfo_rooty())
            w, h = int(root.winfo_width()), int(root.winfo_height())
            sw, sh = int(root.winfo_screenwidth() or 0), int(root.winfo_screenheight() or 0)
            if sw and sh:
                x = max(0, min(x, sw - 2))
                y = max(0, min(y, sh - 2))
                w = min(w, sw - x)
                h = min(h, sh - y)
            w = max(2, w - w % 2)
            h = max(2, h - h % 2)
            display = os.environ.get("DISPLAY", ":0")
            if shutil.which("ffmpeg"):
                cmd = [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-f", "x11grab", "-draw_mouse", "0",
                    "-video_size", f"{w}x{h}", "-i", f"{display}+{x},{y}",
                    "-frames:v", "1", str(path),
                ]
                try:
                    subprocess.run(cmd, check=True, timeout=20)
                    ok = path.is_file() and path.stat().st_size > 0
                except Exception as e:
                    print(f"ffmpeg 截图失败：{e}", file=sys.stderr)
        print(f"截图已保存：{path}" if ok else "截图未成功")
        root.after(200, root.destroy)

    root.after(delay_ms, _do)


def _resolve_gui_selftest_image(args) -> Path:
    raw = getattr(args, "gui_selftest", None)
    if not raw or raw == "AUTO":
        raise FileNotFoundError("请用 --gui-selftest 指定您自己的截图路径。仓库不附带含真实船位的图片。")
    path = Path(raw)
    if not path.is_file():
        raise FileNotFoundError(f"找不到自检图片：{raw}")
    return path


def _write_gui_selftest_report(image: Path, fix, err) -> Path:
    from ais_ocr import format_ocr_report

    lines: list[str] = []
    if err is not None:
        lines.append(f"ERROR: {err}")
    if fix is not None:
        lines.append(format_ocr_report(fix))
        lines.append("OK" if fix.ok() else "FAIL")
    elif err is None:
        lines.append("FAIL")
        lines.append("无识别结果")
    text = "\n".join(lines) + "\n"
    targets = [image.with_name(image.stem + ".gui-selftest.txt"), get_user_dir() / "gui-selftest.txt"]
    written = targets[-1]
    for dest in targets:
        try:
            dest.write_text(text, encoding="utf-8")
            written = dest
        except Exception:
            continue
    try:
        print(text)
        print(f"已写入：{written}")
    except Exception:
        pass
    return written


def _gui_selftest_success(fix) -> bool:
    return fix is not None and bool(fix.ok())


def run_gui(args: argparse.Namespace, settings: dict) -> int:
    import tkinter as tk
    import matplotlib

    _enable_windows_dpi_awareness()
    try:
        matplotlib.use("TkAgg")
    except Exception:
        pass
    setup_cjk_font()
    root = tk.Tk()
    if getattr(args, "tk_scaling", None):
        try:
            root.tk.call("tk", "scaling", float(args.tk_scaling))
        except Exception:
            pass
    install_exception_handlers(root)
    app = ShipTrackerApp(root, preset=args, settings=settings)
    try:
        app.canvas._update_device_pixel_ratio()
    except Exception:
        pass
    if args.gui_screenshot:
        capture_window(root, Path(args.gui_screenshot), delay_ms=2800)
    if getattr(args, "gui_selftest", None):
        try:
            image = _resolve_gui_selftest_image(args)
        except Exception as e:
            try:
                log_exception("gui-selftest 图片", e)
            except Exception:
                pass
            try:
                print(f"gui-selftest 失败：{e}", file=sys.stderr)
            except Exception:
                pass
            try:
                root.destroy()
            except Exception:
                pass
            return 2
        app._selftest_mode = True

        def _on_selftest_done(fix, err):
            try:
                _write_gui_selftest_report(image, fix, err)
            except Exception as e:
                try:
                    log_exception("写入 gui-selftest 报告", e)
                except Exception:
                    pass
            app._selftest_ok = _gui_selftest_success(fix) and err is None
            try:
                app.var_status.set("界面自检完成，即将退出。")
            except Exception:
                pass
            root.after(400, root.destroy)

        def _kickoff():
            # 与按钮相同的识别路径（指定文件，跳过剪贴板和对话框）
            app.recognize_from_screenshot(path=str(image), auto_apply=True, on_done=_on_selftest_done)

        root.after(1200, _kickoff)
    if getattr(args, "remind_test", None) is not None and not getattr(args, "gui_selftest", None):
        raw = str(args.remind_test).strip() or "5"
        try:
            sec = float(raw)
        except ValueError:
            sec = 5.0
        sec = max(1.0, min(30.0, sec))
        app._remind_test_interval_sec = sec
        app._remind_test_ok = False
        app._selftest_mode = True  # 避免测试中弹出阻塞对话框

        def _finish_remind_test():
            lines = [
                f"interval_sec: {sec:g}",
                f"fired: {app._remind_fire_count}",
                f"running: {app._remind_running}",
                f"countdown: {app.var_remind_status.get()}",
            ]
            hist = [r for r in app.history if str(r.get("时间") or "").startswith("报时")]
            lines.append(f"history_rows: {len(hist)}")
            if hist:
                lines.append("history0: " + " | ".join(str(hist[-1].get(k, "")) for k in ("时间", "船名", "当前目标", "距下一站_海里")))
            popup_alive = False
            try:
                popup_alive = bool(app._remind_popup) and bool(app._remind_popup.winfo_exists())
            except Exception:
                popup_alive = False
            lines.append(f"popup: {'yes' if popup_alive or app._remind_fire_count else 'no'}")
            ok = app._remind_fire_count >= 1 and len(hist) >= 1
            lines.append("OK" if ok else "FAIL")
            text = "\n".join(lines) + "\n"
            dests = [get_user_dir() / "remind-test.txt"]
            written = dests[0]
            for d in dests:
                try:
                    d.write_text(text, encoding="utf-8")
                    written = d
                except Exception:
                    continue
            try:
                print(text)
                print(f"已写入：{written}")
            except Exception:
                pass
            app._remind_test_ok = ok
            try:
                app.stop_remind(silent=True)
            except Exception:
                pass
            root.after(300, root.destroy)

        def _kickoff_remind():
            app.start_remind()
            # 等待首轮报时 + 少许余量
            root.after(int(sec * 1000) + 2500, _finish_remind_test)

        root.after(1500, _kickoff_remind)
    if getattr(args, "clipboard_selftest", False) and not getattr(args, "gui_selftest", None) and getattr(args, "remind_test", None) is None:
        app._selftest_mode = True
        app._clipboard_test_ok = False

        def _finish_clipboard_test():
            from PIL import Image, ImageGrab
            lines = []
            chart_ok = False
            window_ok = False
            try:
                app.copy_chart_image()
                grabbed = ImageGrab.grabclipboard()
                if isinstance(grabbed, Image.Image) and grabbed.size[0] > 20 and grabbed.size[1] > 20:
                    chart_ok = True
                    lines.append(f"chart: OK {grabbed.size[0]}x{grabbed.size[1]}")
                else:
                    lines.append(f"chart: FAIL {type(grabbed).__name__} {getattr(grabbed, 'size', None)}")
            except Exception as e:
                lines.append(f"chart: ERROR {e}")
                try:
                    log_exception("clipboard-selftest 航线图", e)
                except Exception:
                    pass
            try:
                app.copy_window_screenshot()
                grabbed = ImageGrab.grabclipboard()
                if isinstance(grabbed, Image.Image) and grabbed.size[0] > 20 and grabbed.size[1] > 20:
                    window_ok = True
                    lines.append(f"window: OK {grabbed.size[0]}x{grabbed.size[1]}")
                else:
                    lines.append(f"window: FAIL {type(grabbed).__name__} {getattr(grabbed, 'size', None)}")
            except Exception as e:
                lines.append(f"window: ERROR {e}")
                try:
                    log_exception("clipboard-selftest 窗口", e)
                except Exception:
                    pass
            # 航线图复制是硬指标；窗口截图在部分环境下可能失败，一并记录
            ok = chart_ok
            lines.append("OK" if ok else "FAIL")
            text = "\n".join(lines) + "\n"
            dest = get_user_dir() / "clipboard-selftest.txt"
            try:
                dest.write_text(text, encoding="utf-8")
            except Exception:
                dest = None
            try:
                print(text)
                if dest:
                    print(f"已写入：{dest}")
            except Exception:
                pass
            app._clipboard_test_ok = ok
            root.after(300, root.destroy)

        root.after(2000, _finish_clipboard_test)
    root.mainloop()
    if getattr(args, "gui_selftest", None):
        return 0 if getattr(app, "_selftest_ok", False) else 2
    if getattr(args, "remind_test", None) is not None:
        return 0 if getattr(app, "_remind_test_ok", False) else 2
    if getattr(args, "clipboard_selftest", False):
        return 0 if getattr(app, "_clipboard_test_ok", False) else 2
    return 0


def _reconfigure_stdio_utf8() -> None:
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name, None)
        if stream is None:
            continue
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
            continue
        except Exception:
            pass
        try:
            import io

            buf = getattr(stream, "buffer", None)
            if buf is not None:
                setattr(sys, name, io.TextIOWrapper(buf, encoding="utf-8", errors="replace", line_buffering=True))
        except Exception:
            pass


def run_ocr_cli(image_path: str) -> int:
    """离线识别一张 AIS 截图并打印解析结果。"""
    from ais_ocr import ocr_ais_image, format_ocr_report
    path = Path(image_path)
    if not path.is_file():
        try:
            print(f"找不到图片：{image_path}", file=sys.stderr)
        except Exception:
            pass
        return 2
    fix = ocr_ais_image(path)
    text = format_ocr_report(fix)
    if fix.raw_texts and (not fix.ok() or "--verbose" in sys.argv):
        text += "\n识别文本：\n" + "\n".join(f"  {line}" for line in fix.raw_texts)
    # windowed 打包时控制台可能看不到打印，同时把结果写到图片旁的 .ocr.txt
    out_txt = path.with_name(path.stem + ".ocr.txt")
    try:
        out_txt.write_text(text + "\n", encoding="utf-8")
    except Exception:
        try:
            out_txt = get_user_dir() / (path.stem + ".ocr.txt")
            out_txt.write_text(text + "\n", encoding="utf-8")
        except Exception:
            out_txt = None
    try:
        print(text)
        if out_txt is not None:
            print(f"已写入：{out_txt}")
    except Exception:
        pass
    return 0 if fix.ok() else 2


def main(argv: Optional[list[str]] = None) -> int:
    if argv is None:
        _enable_windows_console_for_cli()
    _reconfigure_stdio_utf8()
    install_exception_handlers()
    global USER_DIR, OUTPUT_DIR
    USER_DIR = get_user_dir()
    OUTPUT_DIR = get_output_dir()
    args = _build_arg_parser().parse_args(argv if argv is not None else None)
    settings = load_settings()
    if args.self_test:
        return run_self_test()
    if getattr(args, "ocr", None):
        return run_ocr_cli(args.ocr)
    if args.simulate_track and not args.gui_screenshot:
        import matplotlib
        matplotlib.use("Agg")
        try:
            return run_simulate_track(args, settings)
        except CoordinateError as e:
            print(f"坐标错误：{e}", file=sys.stderr)
            return 2
    if args.out and not args.gui_screenshot:
        import matplotlib
        matplotlib.use("Agg")
        if not args.lat or not args.lon:
            print("命令行导出需要同时提供 --lat 与 --lon。", file=sys.stderr)
            return 2
        try:
            return run_cli(args, settings)
        except CoordinateError as e:
            print(f"坐标错误：{e}", file=sys.stderr)
            return 2
    if args.lat is None:
        args.lat = EXAMPLE_LAT_TEXT
    if args.lon is None:
        args.lon = EXAMPLE_LON_TEXT
    return run_gui(args, settings)


if __name__ == "__main__":
    sys.exit(main())
