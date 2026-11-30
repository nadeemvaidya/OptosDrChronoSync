@echo off
REM Builds dist\OptosDrChronoSync.exe (run on any Windows PC with Python 3.10+ installed)
py -3 -m pip install -r requirements.txt pyinstaller
py -3 -m PyInstaller --onefile --noconsole --name OptosDrChronoSync ^
  --hidden-import pystray._win32 --hidden-import comtypes.stream ^
  --collect-submodules pywinauto --collect-data tzdata optos_sync.py
echo.
echo Built: dist\OptosDrChronoSync.exe
pause
