@echo off
cd /d "%~dp0"
echo Installing dependencies...
where python >nul 2>nul
if errorlevel 1 goto use_py
python install.py
goto done
:use_py
py -3 install.py
:done
