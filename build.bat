@echo off
rem Builds dist\8TrackMixer.exe. Songs already in dist\songs are kept.
cd /d "%~dp0"
if not exist .venv\Scripts\python.exe python -m venv .venv || exit /b 1
.venv\Scripts\python -m pip install -q -r requirements.txt || exit /b 1
.venv\Scripts\python -m PyInstaller --noconfirm --onefile --windowed --name 8TrackMixer --exclude-module PIL main.py || exit /b 1
if not exist dist\songs mkdir dist\songs
echo.
echo Done: dist\8TrackMixer.exe
