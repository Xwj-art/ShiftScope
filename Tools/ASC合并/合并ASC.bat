@echo off
chcp 936 >nul 2>nul
setlocal
set "TARGET=%~1"
set "LISTFILE=%~2"
if "%TARGET%"=="" set "TARGET=%CD%"
if "%LISTFILE%"=="" (
  powershell -NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File "%~dp0merge_asc.ps1" -Dir "%TARGET%"
) else (
  powershell -NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File "%~dp0merge_asc.ps1" -Dir "%TARGET%" -ListFile "%LISTFILE%"
)
set RC=%ERRORLEVEL%
echo.
echo Exit code: %RC%
if "%~1"=="" pause
