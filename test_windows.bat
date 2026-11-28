@echo off
chcp 65001 >nul
cd /d "%~dp0"
py -3 -m py_compile diptrace_print.py gerber_x2.py windows_print.py selftest.py gui_smoke_test.py test_audit_regressions.py gui_audit_test.py gui_raster_interaction_test.py gui_layout_overflow_test.py gui_grid_copies_test.py
if errorlevel 1 goto failed
py -3 selftest.py
if errorlevel 1 goto failed
py -3 test_audit_regressions.py
if errorlevel 1 goto failed
echo.
echo All self-tests passed.
pause
exit /b 0
:failed
echo.
echo Self-test failed. Copy the complete error output.
pause
exit /b 1
