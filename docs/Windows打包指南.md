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
- 安装 **Python 3.11 ~ 3.12，64 位**（推荐 3.11/3.12；3.13 部分依赖缺少 wheel）。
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
- 确认 Python 是 64 位且版本在 3.11~3.12；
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

---

## 2026-12-22 补充：本机打包要点与磁盘缓存

### Python 版本（重要）
- 开发机用 Python 3.13，但代码只用 3.10+ 语法（`X | None`、`list[str]`），**要求 Python 3.11+**。
- Windows 打包机**推荐装 Python 3.11 或 3.12（64 位）**：3.13 的部分依赖（PySide6/asammdf）wheel 不全，易装失败。
- 装依赖时务必用国内镜像绕开代理（若在国内网络）：
  ```powershell
  python -m pip install --proxy "" -i https://mirrors.aliyun.com/pypi/simple -r requirements.txt pyinstaller
  ```

### VC++ 运行库（分发前确认）
- `ShiftScope_onefile.spec` 已过滤内置的 `VCRUNTIME140.dll`/`MSVCP140.dll`，避免与系统版本混用导致 0xc0000005 崩溃。
- 目标机器需预装 **VC++ 2015-2022 x64 运行库**（微软官网免费下载）。若目标机本来装过 CANoe/Office 等，通常已具备。

### 想要「一个文件 + 秒开」
- onefile：单 exe，但每次启动解压 80MB 到临时目录，慢 10~30s。
- onedir：秒开，但是文件夹（exe + _internal）。
- 折中方案：用 **Inno Setup** 把 onedir 文件夹打成安装包，用户装完得到单个开始菜单快捷方式，启动秒开、分发仍是一个 exe 安装程序。

### 磁盘缓存（已内置，数量级提速）
- `ingest/cache.py` 把解析后的 DataBundle 缓存到应用数据目录
  （Windows: `%APPDATA%\ShiftScope\cache`）。
- 同一文件 + DBC 未变时，二次加载从 ~0.86s 降到 **~0.001s**（实测 1800x）；
  文件 mtime/size 或 DBC 变化自动失效，不会读到陈旧数据。
- 缓存失败静默回退到正常解析，不影响功能。
- **分发提示**：缓存目录不在项目目录，随用户账户隔离；卸载软件时若想清理，删除该 cache 目录即可。

### Rust 原生扩展（BLF/ASC 帧扫描 + CAN 信号批量解码，2026-12-30 起）

原 BLF/ASC 两个 C 扩展（`_blf_fast_c.c` / `_asc_fast_c.c`）已统一用 Rust + PyO3
重写为一个 crate：`native/`（模块名 `_shiftscope_native`），并新增 CAN 信号批量
解码内核。项目只需 Python + Rust 两套工具链，不再维护 C 扩展。

- **构建**：`python build_native.py`（等价 `cargo build --release` 并复制
  `native/target/release/_shiftscope_native.dll` →
  `src/shiftscope/ingest/_shiftscope_native.pyd`）；`--clean` 清理产物。
  需安装 Rust（<https://rustup.rs>），Windows 还需 MSVC Build Tools（或 GNU 工具链）。
- **打包**：`build_windows.bat` 在检测到 `cargo` 时自动构建；CI 用
  `dtolnay/rust-toolchain@stable`。两个 spec 均已把 `shiftscope.ingest._shiftscope_native`
  写入 hiddenimports，产物 `.pyd` 随包分发。
- **缺失不影响使用**：`blf_fast.py` / `asc_fast.py` / `can_source.py` 在扩展缺失
  或异常时自动回退纯 Python/numpy/cantools，结果一致。
- **三层能力**：
  1. `blf_parse`：一次性扫描容器内全部 LOBJ，产出 fids/timestamps/data/lengths；
  2. `asc_parse`：按固定列格式批量解析 CANoe ASC（调用前仍先做 FD/远程帧/dec 进制预检）；
  3. `decode_signal`：按 DBC 信号描述（位偏移/位长/字节序/有符号/浮点/scale/offset）
     批量解出一列 float64，截断帧越界记 NaN；复用报文（multiplexed）仍走 cantools。
     实测 842 信号全量解码由 ~30s（cantools 逐帧）降到秒级，与 cantools 逐值比对零差异。
- 一致性测试：`tests/test_native_extension.py`（BLF/ASC/解码三类对拍）、
  `tests/test_new_features.py::test_asc_native_extension_matches_python_can`。

### 加载期冗余数据清除（2026-12-22）
对加载管线逐段 profile 后，清掉两类「处理后用不到」的中间数据：
- **去重键的 padding 字节**：C 扩展为 CAN FD 保留 64 列定长 data，但经典
  CAN 帧只有 8 字节有效。去重前按实际最大长度裁剪（`datas[:, :width]`），
  257 万帧 ×64B → ×8B，`np.unique` 省 ~0.8s。
- **Python list 中转**：原路径把 778 万采样点 `.tolist()` 成 Python list，
  末尾再 `np.asarray` 转回 numpy。改为直接存 numpy 数组（`sort_and_dedupe`
  对 ndarray 零拷贝），省 ~1.5s 与大量临时内存。
- 实测 ASC 端到端 7.9s → **6.4s**；与 python-can 回退路径全量比对
  （202 信号 / 778 万采样点）零差异。
- 保留而不能删的：连续量信号的完整采样点（引擎在勾选为 other_signals 时
  需要）、磁盘缓存的 t/v 数组（引擎必需）。磁盘缓存 119MB 是这份数据的
  持久化，压缩会拖慢热加载（当前 0.1s），故不压缩。
