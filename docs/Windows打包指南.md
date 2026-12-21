# ShiftScope Windows 打包指南

## 背景

ShiftScope 是 PySide6 桌面程序，依赖 PySide6 / pandas / numpy / asammdf / python-can /
cantools / openpyxl。**PyInstaller 不支持跨平台打包**——在 macOS / Linux 上无法产出
Windows 的 `.exe`，必须在 Windows 机器上执行打包。

本目录已提供完整的打包资产，经实测 spec 配置可完整走通 Analysis → PYZ → EXE → COLLECT
全流程，打包产物可正常启动、无模块缺失。

## 打包资产清单

| 文件 | 作用 |
|---|---|
| `build_windows.bat` | 一键打包脚本（检测 Python → 装依赖 → 清理 → 打包 → 提示） |
| `ShiftScope.spec` | onedir 模式配置（**推荐**，启动快），产出 `dist\ShiftScope\` 文件夹 |
| `ShiftScope_onefile.spec` | onefile 模式配置（单 exe，首次启动慢），产出 `dist\ShiftScope.exe` |
| `requirements.txt` | 运行依赖清单 |

## 一键打包步骤（Windows 云桌面）

### 1. 准备环境
- 安装 **Python 3.10 ~ 3.12，64 位**（推荐 3.11/3.12；3.13 部分依赖缺少 wheel）。
  下载地址：https://www.python.org/downloads/
- 安装时**务必勾选 "Add Python to PATH"**。
- 把项目文件夹放到**无中文的路径**，例如 `D:\ShiftScope\`（PyInstaller 对中文路径兼容性差）。

### 2. 执行打包
双击 `build_windows.bat`。脚本会自动：
1. 检测 Python；
2. 用阿里云镜像安装/升级 pip 及全部依赖（含 PyInstaller）；
3. 清理旧构建；
4. 运行 PyInstaller 打包；
5. 成功后打印输出路径。

打包耗时约 2~5 分钟（取决于机器性能和网络）。

### 3. 选择打包模式
- **默认（onedir）**：直接双击 `build_windows.bat`。
  产物 `dist\ShiftScope\ShiftScope.exe`，需**整个文件夹一起拷贝**到其他机器。
  优点：启动快、体积略小、排错容易。
- **单文件（onefile）**：命令行执行 `build_windows.bat onefile`。
  产物 `dist\ShiftScope.exe`，单个文件便于分发。
  缺点：首次启动需解压到临时目录，约慢 10~30 秒。

如需换成国外镜像（不在中国网络环境），编辑 bat 里的
`-i https://mirrors.aliyun.com/pypi/simple` 为 `-i https://pypi.org/simple`。

## 分发到目标机器

- onedir：拷贝整个 `dist\ShiftScope` 文件夹，双击里面的 `ShiftScope.exe`。
- onefile：拷贝单个 `ShiftScope.exe`。
- 目标机器**无需安装 Python**。

## 常见问题

**Q1：首次启动很慢 / 双击后没反应？**
PySide6 + pandas 首次加载需十几秒（单文件模式还要解压）， antivirus 扫描也会拖慢。
等待 10~30 秒即可。若始终无反应，用命令行运行 exe 看报错。

**Q2：Windows Defender 报病毒 / SmartScreen 拦截？**
PyInstaller 打包的未签名程序常被误报（false positive）。选择「允许在设备上运行」/
「更多信息 → 仍要运行」即可。如需彻底消除，可对 exe 做代码签名。

**Q3：提示「无法识别文件格式」？**
目标机器若有 DLP 透明加密且 exe 不在白名单，读数据文件时会拿到密文。
把 exe 加入 DLP 白名单，或关闭该目录的透明加密。

**Q4：`ModuleNotFoundError` / 缺 DLL？**
通常是依赖没装全。确认 bat 里 `pip install -r requirements.txt pyinstaller` 成功执行。
本 spec 已显式收集 python-can 接口后端、cantools 格式解析器、asammdf 内部模块等隐式导入，
正常不应出现。若确实缺某个模块，在 spec 的 `hiddenimports` 列表里补上后重新打包。

**Q5：打包失败，`pip install` 报错？**
- 确认 Python 是 64 位且版本在 3.10~3.12；
- 以管理员身份运行 bat；
- 检查网络 / 镜像地址是否可达。

## spec 配置说明

`ShiftScope.spec` 关键点：
- `pathex=["src"]`：让 PyInstaller 找到 `shiftscope` 包。
- `hiddenimports`：显式收集动态导入的模块——
  `can.interfaces`（CAN 硬件后端）、`cantools.database`（DBC/SYM/KCD/ARXML 解析器）、
  `asammdf`（MDF3/MDF4 读取器）、`PySide6.QtCore/Gui/Widgets`、pandas/numpy/openpyxl。
- `excludes`：排除未使用的大型 Qt 模块（WebEngine/3D/Charts/Quick 等）与 scipy/matplotlib
  等，减小体积。
- `console=False`：GUI 程序，不弹控制台窗口。
- PySide6 的 Qt 平台插件由 PyInstaller hook 自动收集（Windows 上为 `qwindows.dll`）。

## 手动打包（不用 bat）

```powershell
pip install -r requirements.txt pyinstaller
pyinstaller --clean --noconfirm ShiftScope.spec
# 产物：dist\ShiftScope\ShiftScope.exe
```
