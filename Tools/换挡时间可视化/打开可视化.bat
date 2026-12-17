@echo off
chcp 65001 >nul 2>nul
cd /d "%~dp0"
if "%~1"=="" (
  start "" "index.html"
  exit /b 0
)
if /i "%~x1"==".xlsx" goto single
if /i "%~x1"==".xls" goto single
powershell -NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File "%~dp0open_view.ps1" -ListFile "%~1"
exit /b %ERRORLEVEL%
:single
powershell -NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File "%~dp0open_view.ps1" -Xlsx "%~1"
exit /b %ERRORLEVEL%
