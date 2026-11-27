@echo off
chcp 65001 >nul
cd /d "%~dp0"
if "%~1"=="" (
  py -3 diptrace_print.py
) else (
  py -3 diptrace_print.py "%~1"
)
if errorlevel 1 (
  echo.
  echo Could not start Gerber Film Layout.
  echo Make sure Python 3.10+ with Tkinter is installed.
  echo Drag-and-drop is bundled. Install Pillow and printer support with: py -3 -m pip install -r requirements.txt
  pause
)
