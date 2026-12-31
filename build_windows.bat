@echo off
chcp 65001 >nul
setlocal enabledelayedexpansion
title ShiftScope Windows Build

echo ============================================================
echo   ShiftScope - Windows one-click build
echo ============================================================
echo.
echo   This script will:
echo     1. Check Python installation
echo     2. Install dependencies (from a fast China mirror)
echo     3. Build a Windows .exe with PyInstaller
echo.
echo   Output: dist\ShiftScope\ShiftScope.exe   (onedir, recommended)
echo           or dist\ShiftScope.exe           (onefile, if you pass: onefile)
echo.
echo ============================================================
echo.

cd /d "%~dp0"

REM ---- 1. Check Python ----
where python >nul 2>nul
if errorlevel 1 (
    echo [ERROR] Python not found in PATH.
    echo Please install Python 3.11-3.12 (64-bit) from https://www.python.org/downloads/
    echo Remember to check "Add Python to PATH" during installation.
    goto :fail
)

python --version
echo.

REM ---- 2. Choose mode ----
set "SPEC=ShiftScope.spec"
set "MODE=onedir"
if /i "%~1"=="onefile" (
    set "SPEC=ShiftScope_onefile.spec"
    set "MODE=onefile"
)
echo [INFO] Build mode: %MODE%  (spec: %SPEC%)
echo.

REM ---- 3. Install / upgrade dependencies ----
echo [STEP 1/4] Installing dependencies...
echo   Using Aliyun mirror (fast in China). If you are outside China,
echo   edit the -i URL below to https://pypi.org/simple
echo.
python -m pip install --upgrade pip -i https://mirrors.aliyun.com/pypi/simple
if errorlevel 1 goto :fail

python -m pip install -r requirements.txt pyinstaller -i https://mirrors.aliyun.com/pypi/simple
if errorlevel 1 goto :fail

echo.
echo [OK] Dependencies installed.
echo.

REM ---- 3.5 Build optional Rust native extension (BLF/ASC scan + signal decode) ----
echo [STEP 2/4] Building Rust native extension...
where cargo >nul 2>nul
if errorlevel 1 (
    echo [WARN] Rust toolchain not found - BLF/ASC/decode will use pure-Python fallback.
    echo        To enable it, install Rust from https://rustup.rs and run this script again.
) else (
    python build_native.py
    if errorlevel 1 (
        echo [WARN] Rust extension build failed - pure-Python fallback will be used.
    ) else (
        echo [OK] Rust native extension built.
    )
)
echo.

REM ---- 4. Clean old build ----
echo [STEP 3/4] Cleaning old build...
if exist build rmdir /s /q build
if "%MODE%"=="onedir" (
    if exist dist\ShiftScope rmdir /s /q dist\ShiftScope
) else (
    if exist dist\ShiftScope.exe del /q dist\ShiftScope.exe
)
echo [OK] Clean done.
echo.

REM ---- 5. Build ----
echo [STEP 4/4] Building with PyInstaller (this may take several minutes)...
echo.
python -m PyInstaller --clean --noconfirm %SPEC%
if errorlevel 1 goto :fail

echo.
echo ============================================================
echo   BUILD SUCCESS
echo ============================================================
if "%MODE%"=="onedir" (
    echo   Executable: dist\ShiftScope\ShiftScope.exe
    echo   Copy the ENTIRE "dist\ShiftScope" folder to other machines.
) else (
    echo   Executable: dist\ShiftScope.exe
    echo   This is a single self-contained file (slower first launch).
)
echo.
echo   Notes:
echo   - First launch may take 10-30s (antivirus scanning / extraction).
echo   - If Windows Defender flags it, choose "Allow on device" (false positive
echo     caused by PyInstaller bootloader, common for unsigned apps).
echo   - DLP-encrypted machines: add the exe to whitelist, or it may read
echo     ciphertext and report "unrecognized file format".
echo ============================================================
echo.
pause
exit /b 0

:fail
echo.
echo [BUILD FAILED] See the error messages above.
echo Common fixes:
echo   - Use Python 3.11-3.12 64-bit (3.13 may lack some wheels)
echo   - Run this .bat as Administrator if pip install is blocked
echo   - Check your network / mirror URL
echo.
pause
exit /b 1
