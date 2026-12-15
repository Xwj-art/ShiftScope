@echo off
chcp 936 >nul 2>nul
setlocal
set "TARGET=%~1"
if "%TARGET%"=="" set "TARGET=%CD%"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0merge_asc.ps1" -Dir "%TARGET%" -BatchSize 5 -ChunkSec 30 -ChunkLines 500000
set RC=%ERRORLEVEL%
echo.
echo Exit code: %RC%
pause
