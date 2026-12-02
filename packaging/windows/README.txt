Windows 可执行文件在 GitHub Actions 的 Windows 云主机上，用当前仓库的干净源码打包，不包含 settings.json、截图或历史记录。

本地若要自行打包：

  python -m pip install -r requirements.txt pyinstaller
  python -m PyInstaller --noconfirm --clean --onefile --windowed --name "船舶点位距离跟踪" --collect-all rapidocr_onnxruntime --collect-data matplotlib --hidden-import ais_ocr --hidden-import geographiclib --hidden-import geographiclib.geodesic ship_tracker.py

生成的文件在 dist\船舶点位距离跟踪.exe。请不要把含有真实船位的 settings.json 打进发布包。
