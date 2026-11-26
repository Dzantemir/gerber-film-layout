@echo off
chcp 65001 >nul
py -3 -m pip install --upgrade pywin32
if errorlevel 1 (
  echo Could not install pywin32. Check Python and your internet connection.
  pause
  exit /b 1
)
echo Direct-print support installed. Restart Gerber Film Layout.
pause
