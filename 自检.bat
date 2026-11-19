@echo off
cd /d "%~dp0"
echo Running offline self-test...
where python >nul 2>nul
if errorlevel 1 goto use_py
python run.py --selftest
goto done
:use_py
py -3 run.py --selftest
:done
pause
