@echo off
cd /d "%~dp0"
echo ============================================================
echo   GEOcolor rolling prewarm - Himawari-9
echo   Infrared cloud imagery, day and night
echo   Latest 6 frames, one every 30 minutes.
echo   Checks every 5 minutes. Keep this window open.
echo ============================================================
python prewarm.py --sat h9 --products night --step 30 --count 6 --interval 5 --delay 10
echo.
echo Prewarm stopped.
pause
