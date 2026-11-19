@echo off
cd /d "%~dp0"
echo ============================================================
echo   Himawari-9 latest product (all projections)
echo ============================================================
python run.py --sat h9 --time latest --proj all --open
if errorlevel 1 pause
