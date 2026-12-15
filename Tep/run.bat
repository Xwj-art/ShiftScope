@echo off
chcp 936 >nul 2>nul
setlocal
cd /d "%~dp0"

echo ============================================================
echo  Tep V4 - SHIFT PHASE STATISTICS
echo  (out gear / adjust motor speed / in gear)
echo ------------------------------------------------------------
echo  Input : all .csv / .ascii / .txt in this folder
echo  Output: xlsx (events + summary + file list + data check)
echo  Log   : signal_stats_v4.log
echo  NOTE  : close Excel before running; cipher files auto-transcribe via Excel
echo ============================================================
echo.

powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0signal_stats_v4.ps1" %*
set RC=%ERRORLEVEL%

echo.
echo ------------------------------------------------------------
echo  Exit code: %RC%
echo ------------------------------------------------------------
pause
