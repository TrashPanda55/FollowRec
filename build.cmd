@echo off
rem Builds dist\FollowRec\FollowRec.exe with PyInstaller inside the venv. No admin needed.
rem Run setup first (see README): the venv must exist with requirements.txt installed.
rem Set DIST to build somewhere else, e.g. while the old FollowRec.exe is still open:
rem   set DIST=dist_new ^& build.cmd
setlocal
cd /d "%~dp0"
set PY=.venv\Scripts\python.exe
if "%DIST%"=="" set DIST=dist
if not exist %PY% (
  echo The venv is missing. Create it first; see README.md.
  exit /b 1
)
%PY% -m pip install -q pyinstaller==6.22.3 || exit /b 1
if not exist followrec.ico %PY% make_icon.py || exit /b 1
%PY% build_pyi.py --noconfirm --clean --onedir --windowed --name FollowRec ^
  --distpath "%DIST%" ^
  --icon followrec.ico --add-data "followrec.ico;." --add-data "ui;ui" ^
  --collect-all imageio_ffmpeg --collect-submodules dxcam ^
  --collect-all webview --collect-all clr_loader --collect-all pythonnet ^
  --collect-all sounddevice --collect-data _sounddevice_data ^
  --exclude-module pytest --exclude-module tkinter ^
  followrec_app.py || exit /b 1
echo.
echo Built: %CD%\%DIST%\FollowRec\FollowRec.exe
