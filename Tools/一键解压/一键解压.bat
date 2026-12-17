@echo off
chcp 936 >nul 2>nul
setlocal
set "TARGET=%~1"
if "%TARGET%"=="" set "TARGET=%CD%"
powershell -NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File "%~dp0unzip_all.ps1" -Dir "%TARGET%"
set RC=%ERRORLEVEL%
echo.
echo Exit code: %RC%
if "%~1"=="" pause
