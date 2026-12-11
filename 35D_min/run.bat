@echo off
chcp 936 >nul 2>nul
setlocal
cd /d "%~dp0"

echo ============================================================
echo  35D SHIFT STATISTICS  (gear-signal driven)
echo ------------------------------------------------------------
echo  Input : all .csv / .ascii / .txt in this folder
echo  Output: xlsx with 7 sheets
echo           1/2 : middle / rear bridge shift events
echo           3   : switch statistics
echo           4   : phase duration summary (avg / max / min)
echo           5   : state segments
echo           6   : file list
echo           7   : data self-check  ^<-- look here first
echo.
echo  Log   : signal_stats_35d.log
echo  NOTE  : close Excel before running
echo ============================================================
echo.

powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0signal_stats_35d.ps1" %*
set RC=%ERRORLEVEL%

echo.
echo ------------------------------------------------------------
echo  Exit code: %RC%
echo ------------------------------------------------------------
pause
