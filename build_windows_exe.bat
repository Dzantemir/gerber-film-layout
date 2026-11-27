@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo Installing application and build dependencies...
py -3 -m pip install --upgrade -r requirements.txt -r requirements-build.txt
if errorlevel 1 goto failed

echo Building GerberFilmLayout.exe...
py -3 -m PyInstaller --noconfirm --clean --onefile --windowed --name GerberFilmLayout --hidden-import=gerber_x2 --paths vendor --add-data "vendor;vendor" diptrace_print.py
if errorlevel 1 goto failed

echo.
echo BUILD COMPLETE: dist\GerberFilmLayout.exe
pause
exit /b 0
:failed
echo.
echo Build failed. Check Python, pip, and your internet connection.
pause
exit /b 1
