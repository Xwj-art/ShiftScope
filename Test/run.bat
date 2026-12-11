@echo off
chcp 936 >nul 2>nul
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0signal_stats_v2.ps1" %*
echo.
pause
