@echo off
chcp 936 >nul 2>nul
setlocal
cd /d "%~dp0"

echo ============================================================
echo  LEGACY: 35D angle-driven version
echo  Use run.bat for the current gear-signal version.
echo ============================================================
echo.

powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0signal_stats_angle_legacy.ps1" %*
set RC=%ERRORLEVEL%
echo.
echo  Exit code: %RC%
pause
