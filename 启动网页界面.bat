@echo off
cd /d "%~dp0"
echo ============================================================
echo   GEOcolor local web UI
echo   Keep this window open while using the page.
echo   Closing this window stops the server.
echo   A separate window keeps the auto updater running.
echo ============================================================
start "GEOcolor Auto Update" "%~dp0auto_update.bat"
where python >nul 2>nul
if errorlevel 1 goto use_py
python web_app.py
goto done
:use_py
py -3 web_app.py
:done
echo.
echo Server stopped. If the browser did not open, copy the URL above.
pause
