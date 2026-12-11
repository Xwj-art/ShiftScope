@echo off
chcp 936 >nul 2>nul
echo ============================================================
echo  结束所有残留的 EXCEL.EXE 进程
echo ------------------------------------------------------------
echo  适用场景：
echo    上一次运行没退干净，Excel 进程锁着 CSV / xlsx，
echo    导致转写失败、读到旧内容、或输出文件写不进去。
echo.
echo  注意：会关闭你当前打开的所有 Excel 窗口（未保存的会丢）
echo ============================================================
echo.
set /p YN=确认结束? (Y/N):
if /i not "%YN%"=="Y" goto :eof
echo.
taskkill /F /IM EXCEL.EXE >nul 2>nul
if errorlevel 1 (
  echo  没有找到 EXCEL.EXE，或已全部退出
) else (
  echo  已结束所有 EXCEL.EXE
)
echo.
timeout /t 2 >nul
pause
