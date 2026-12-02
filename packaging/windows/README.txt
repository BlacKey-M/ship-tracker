已发布的 Windows 可执行文件在仓库 Release 页面下载（v1.3.1）：
https://github.com/BlacKey-M/ship-tracker/releases/tag/v1.3.1
文件名：ship-tracker-windows-v1.3.1.exe（约 117 MB），双击即可运行。
因超过 GitHub 单个源码文件 100 MB 的限制，放在 Release 中，而不是源码目录里。

Windows 可执行文件在 GitHub Actions 的 Windows 云主机上，用当前仓库的干净源码打包，不包含 settings.json、截图或历史记录。

本地若要自行打包：

  python -m pip install -r requirements.txt pyinstaller
  python -m PyInstaller --noconfirm --clean --onefile --windowed --name "船舶点位距离跟踪" --collect-all rapidocr_onnxruntime --collect-data matplotlib --hidden-import ais_ocr --hidden-import geographiclib --hidden-import geographiclib.geodesic ship_tracker.py

生成的文件在 dist\船舶点位距离跟踪.exe。请不要把含有真实船位的 settings.json 打进发布包。
