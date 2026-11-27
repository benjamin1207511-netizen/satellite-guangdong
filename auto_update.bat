@echo off
cd /d "%~dp0"
echo ============================================================
echo   GEOcolor auto updater - Himawari-9
echo   Infrared cloud imagery, 6 frames / 30 minutes.
echo   Keep this window open. Close it to stop.
echo ============================================================
python prewarm.py --sat h9 --products night --step 30 --count 6 --interval 5 --delay 0
echo.
echo Auto updater stopped.
pause
