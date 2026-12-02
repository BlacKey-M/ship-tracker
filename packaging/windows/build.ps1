$ErrorActionPreference = 'Stop'
Set-Location (Join-Path $PSScriptRoot '..\..')
python -m pip install --upgrade pip
pip install -r requirements.txt pyinstaller
if (Test-Path 'settings.json') { throw 'settings.json must not be present when packaging' }
python -m PyInstaller --noconfirm --clean --onefile --windowed `
  --name '船舶点位距离跟踪' `
  --collect-all rapidocr_onnxruntime `
  --collect-data matplotlib `
  --hidden-import ais_ocr `
  --hidden-import geographiclib `
  --hidden-import geographiclib.geodesic `
  ship_tracker.py
Get-ChildItem dist | Format-Table Name, Length
