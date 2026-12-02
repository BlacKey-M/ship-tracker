# 船舶点位距离跟踪

船舶点位距离跟踪：显示船只到各点位的航线与距离

根据您填写的船位，计算到各个点位的大圆距离、方位角、纬度/经度差和预估航行时间，并生成航线图。提供图形界面与命令行两种用法。

程序**不预置**点位名称、港口、船名或任何坐标。启动后看到的「示例点位1」「示例点位2」「示例点位3」「示例港」「示例船」只是空标签，需要您自己改名并填写坐标。填写的内容只保存在你电脑上的 settings.json，不会上传到仓库。

## 功能

- **从截图识别**：点击「从截图识别」，或按 **Ctrl+V** 粘贴 AIS 信息页截图，也可选择图片文件。程序用离线 OCR 识别纬度、经度和航速，弹出确认框后再测算。识别在本机完成。航速为 0 时会保留已填的计划航速。命令行：`python ship_tracker.py --ocr 您的截图.jpg`。
- **获取实时位置**：在「航线与数据设置」中填写您自己的 MMSI，以及船讯网或自定义接口的密钥。密钥只保存在本机 `settings.json`。
- 支持度分、度分秒、十进制度等常见坐标写法（带 N/S/E/W 或北/南/东/西）。
- 计划航线：当前位置 → 您填写的各个点位 → 返航港。去程为实线，返航为虚线。
- 进入到达半径（默认 0.5 海里）后自动前进，也可手动「上一站 / 下一站」。
- 按给定航速（默认 12 节，只用于估算时间）估算各段用时。
- 每次成功「更新位置」可自动保存 PNG；也可导出历史 CSV。CSV 里的点位列使用您填写的名称。

## 安装

需要 Python 3.9 或更高版本。

```bash
python -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

`geographiclib` 为可选依赖。安装后使用 WGS84 测地线；未安装时回退为 haversine。

界面与航线图使用简体中文。若 `fonts/NotoSansSC-subset.otf` 不在本目录，请安装系统中文字体（Windows 微软雅黑、macOS 苹方，Linux 可 `sudo apt install fonts-noto-cjk`）。

## 第一次使用

```bash
python ship_tracker.py
```

1. 点「修改航线」。
2. 把「示例点位1」「示例点位2」「示例点位3」改成您自己的名称，并填写纬度、经度。可以添加或删除点位。
3. 填写返航港的名称和坐标。两项都留空表示还没填；填了一项就必须把另一项也填上。
4. 点「应用」。这些内容会写入本机 `settings.json`，不会写进程序。
5. 在主窗口填写船名、纬度、经度和计划航速，点「更新位置」。

没有填完坐标就点「更新位置」时，程序会提示缺哪一项，不会用占位数字代替。

「重置航线」只把进度回到起点并重新勾选全部站点，**不会清掉**您已经填写的名称和坐标。

## 命令行

必须自己提供纬度和经度，并且 `settings.json` 里已经有带坐标的点位与返航港（可先在图形界面里保存一次）：

```bash
python ship_tracker.py --lat "您的纬度" --lon "您的经度" --name "示例船" --out report.png
```

| 参数 | 说明 |
|------|------|
| `--lat` / `--lon` | 船位。不提供预设值 |
| `--name` | 船名，默认 `示例船` |
| `--speed` | 平均航速（节），默认 `12` |
| `--out` | 输出 PNG |
| `--port-lat` / `--port-lon` | 临时覆盖返航港。不填则用设置里的港口 |

## 坐标怎么写

度、分、秒可以用 `°` `'` `"` 或中文「度分秒」，半球写在前或后均可。未写半球时，纬度按北纬、经度按东经理解。请填写您自己的数值。这些坐标只留在你电脑上，不会上传到仓库。

## 打包

已打包的 Windows 可执行文件见 [v1.3.1 Release](https://github.com/BlacKey-M/ship-tracker/releases/tag/v1.3.1)。需要中文文件名时，请下载 `ship-tracker-windows-v1.3.1.zip`，解压后得到「船舶点位距离跟踪.exe」。也可直接下载 `ship-tracker-windows-v1.3.1.exe`（同一程序；GitHub Release 无法保存中文附件名，会改成 default.exe）。因文件超过 100 MB，放在 Release 中，而不是源码目录里。

如需做成独立程序，可使用 PyInstaller。不要把含有真实船位的 `settings.json`、截图或历史 CSV 打进发布包。

```bash
pip install pyinstaller
pyinstaller --noconfirm --onefile --name "船舶点位距离跟踪" ship_tracker.py
```

Windows 上若附带字体文件，`--add-data` 的分隔符用分号。只做图形界面时可加 `--windowed`。

## 说明

- 距离是两点间的大圆 / 测地线距离，不是实际航道里程。
- 图上方的岸线只是当前视野北侧的示意带，不是任何真实海岸，不能用于航行。
- 时间默认标注北京时间（Asia/Shanghai）。
- 本工具不能替代海图、AIS 或正式航海计算。
