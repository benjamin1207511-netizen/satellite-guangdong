@echo off
cd /d "%~dp0"
echo ============================================================
echo   GEO Night GEOcolor Generator
echo   Region: 15-25N, 105-120E
echo ============================================================
where python >nul 2>nul
if errorlevel 1 goto use_py
python run.py
goto done
:use_py
py -3 run.py
:done
if errorlevel 1 pause
