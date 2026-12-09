@echo off
chcp 936 >nul 2>nul
setlocal
cd /d "%~dp0"

echo ============================================================
echo  CANoe signal segment statistics
echo ------------------------------------------------------------
echo  Input : Graphics.csv (this folder, or D:\UserData\...)
echo  Output: Graphics_detail.xlsx
echo            sheet 1: segments
echo            sheet 2: dynamic shifts (gear1 ^<^-^> gear2)
echo            sheet 3: static shifts  (gear  ^<^-^> neutral)
echo            sheet 4: abnormal shifts
echo            sheet 5: value dictionary
echo            sheet 6: angle clusters
echo            sheet 7: DATA SELF-CHECK  ^<-- look here first
echo.
echo  Logs  : signal_stats.log          (structured, send this back)
echo          signal_stats_console.log  (full console transcript)
echo.
echo  A hidden Excel window reads the encrypted CSV.
echo  Do NOT close that Excel process. Expected 20-90 seconds.
echo ============================================================
echo.

powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0signal_stats.ps1" %*
set RC=%ERRORLEVEL%

echo.
echo ------------------------------------------------------------
echo  Exit code: %RC%
echo  If the console shows DATA SELF-CHECK problems,
echo  please send the signal_stats.log plus sheet 7 screenshot.
echo ------------------------------------------------------------
pause
