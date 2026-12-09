@echo off
chcp 936 >nul 2>nul
setlocal
cd /d "%~dp0"

echo ============================================================
echo  40D - SHIFT STATISTICS (gear signals driven)
echo ------------------------------------------------------------
echo  Input : all .csv / .ascii in this folder (MDA export)
echo  Output: 换挡统计.xlsx
echo            sheet 1/2: 中桥/后桥 换挡事件
echo                       序号/文件/起止/时长/起始档/目标档
echo                       /2轴动作次数/4轴动作次数/完成/含失败/状态序列
echo            sheet 3  : 切换统计 (1升2 / 2升3 / ...)
echo            sheet 4  : 状态分段
echo            sheet 5  : 文件清单
echo            sheet 6  : 数据校验
echo.
echo  Log   : signal_stats_40d.log
echo  NOTE  : close Excel before running
echo ============================================================
echo.

powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0signal_stats_40d.ps1" %*
set RC=%ERRORLEVEL%

echo.
echo ------------------------------------------------------------
echo  Exit code: %RC%
echo ------------------------------------------------------------
pause
