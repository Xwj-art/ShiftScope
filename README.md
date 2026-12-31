# ShiftScope

**换挡统计桌面软件**：把散落的换挡统计脚本整合成一个由「值语义」驱动的桌面工具。
没有预设、没有版本识别、没有 if-else 模式分支——用户对信号的每个出现值标注语义，
软件按标注动态生成两张统计表。

- GitHub 仓库：<https://github.com/Xwj-art/ShiftScope>
- 技术栈：Python 3.11+ / PySide6 / numpy / pandas / cantools / asammdf
- 用户使用说明：[docs/用户指南.md](docs/用户指南.md)
- 架构与接口契约：[docs/架构设计.md](docs/架构设计.md)、[docs/接口契约.md](docs/接口契约.md)

> 本 README 面向**项目维护者和后续 Agent**。修改 core 前必须先读 `docs/接口契约.md`。

---

## 一、当前状态（2026-12-23）

- 源码已整理到本仓库；项目名统一为 **ShiftScope**（Python 包名/导入名保持 `shiftscope`）。
- 回归：全量 pytest 通过（已编译 Rust 原生扩展且本地数据齐全时）。未编译扩展时原生相关测试会自动 skip。
- 真实测试数据已归入 `tests/data/`，见 [tests/data/README.md](tests/data/README.md)。
- Windows 打包：2026-12-21 曾构建过 `ShiftScope-Windows-x64.zip`（onedir，1121 个文件，
  `ShiftScope.exe` 约 12.6MB，未入库）。该包早于 12-22/23 的性能与功能改动；
  最新包可通过 GitHub Actions（见“打包与发布”）或 Windows 本机 `build_windows.bat` 重新构建。
- 两个历史测试文件 `tests/test_engine.py`、`tests/test_ingest.py` 在本轮整理前已含 null 字节
  损坏（工作区与 git 历史均不可恢复），已从测试收集中移出，本地副本留在 `.workbuddy/corrupt_tests/`。
  其余测试覆盖 engine/ingest 的主要路径；若找到完好副本，建议重新加入。
- 本轮已完成的性能优化见 [docs/性能优化报告.md](docs/性能优化报告.md)。
- 2026-12-23 修复：QFileDialog 的正斜杠路径与 `Recording.file` 的反斜杠路径不一致导致
  点击「加载文件」后文件 7→14、勾选路径永远对不上已加载集合（已在入口统一规范为绝对路径并按路径键去重）；
  多次加载改为合并（同路径替换、其余保留），不再整包覆盖。
- 2026-12-23 新增：参数页顶部**阶段时长阈值 (ms)** 直接填写摘档 / 调速 / 进档三个阶段的阈值，
  超过即记入「异常项」；已移除「按信号细化阈值」表格（用户不需要），异常口径只保留数值范围异常。
- 2026-12-23 优化：引擎只对标注过「阶段」的信号分段（段数 96023→263，校验问题 8233→78，输出事件不变）；
  同一 CAN 报文的多个信号只解码一次；数值范围异常引用的信号也会被加载参与判定。
- 2026-12-23 修复：导入配置时先清空当前全部信号勾选/标注/角色，再按配置恢复；同一通道一个信号只能占
  一个角色（选择新角色时自动从旧角色移除）；鼠标滚轮经过下拉框/数值框/标签栏时不再改值；
  连续量只要填了「含义」就自动归入该通道「其他信号」，输出表出现对应两列（如 电机扭矩起始值/结束值）。
- 2026-12-24：三阶段阈值默认 **摘档 250 / 调速 350 / 进档 250 ms**；换挡事件表末尾按「档位切换」
  追加平均值行（跨文件合并，不分文件）；可视化时间列只保留阶段耗时列（`...(ms)`），
  电机扭矩/转速起始值/结束值等非阶段列不进入可视化；参数页异常口径区去掉大片空白、按内容紧凑布局。

---

## 二、快速开始

```bash
# 建议 Python 3.11 或 3.12
python -m venv .venv
source .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -r requirements.txt

# 首次克隆：解压两个大测试数据（ASC 大文件、MDF3）
python scripts/unpack_test_data.py

# 可选：编译 Rust 原生扩展（BLF/ASC 帧扫描/索引/单遍批量读帧 + CAN 信号批量解码；需 Rust 工具链，
# 不编译会自动回退纯 Python，结果一致但更慢）
python build_native.py

# 启动图形界面
python run_app.py
```

无界面示例（40D MDF3 数据，需先解压）：

```bash
python run_dat_e2e.py     # 产物写到根目录 40d_dat_result.xlsx
```

---

## 三、目录结构

```text
.
├── src/shiftscope/          # 应用代码
│   ├── core/                # 冻结契约：数据模型、EngineConfig、ValueDef、异常/进度回调类型
│   ├── ingest/              # 数据接入：BLF/ASC/MDF/CSV/ASCI、去重、缓存、Rust 扩展接口
│   ├── engine/              # 单一算法链：RLE 分段、语义标注、事件组装、统计表
│   ├── report/              # 输出 xlsx（分段统计 / 换挡事件 / 校验问题）
│   ├── viz/                 # 可视化面板（散点图、总时间统计）
│   └── app/                 # PySide6 界面（五步向导、信号/值标注、通道配置）
├── tests/
│   ├── data/                # 真实测试数据（BLF/DBC/ASC/MDF）
│   ├── _data.py             # 测试数据路径与 .gz 按需解压
│   └── test_*.py
├── docs/                    # 架构、接口契约、用户指南、打包指南、性能报告
├── screenshots/             # 文档截图（loop_test 为运行输出，已被 gitignore）
├── scripts/unpack_test_data.py
├── .github/workflows/       # Windows 打包 CI
├── run_app.py               # GUI 入口
├── run_dat_e2e.py           # 40D 无界面示例
├── simulate_user_test.py / simulate_loop_test.py   # 用户流程/加载环路模拟
├── build_windows.bat        # Windows 一键打包脚本
├── ShiftScope.spec / ShiftScope_onefile.spec       # PyInstaller（onedir / onefile）
├── native/                  # Rust crate（PyO3）：BLF/ASC 帧扫描 + CAN 信号批量解码
├── build_native.py          # 编译 Rust 原生扩展并复制到 ingest/_shiftscope_native.pyd
├── 40D.json / ly_35D.json   # 已保存的配置样例
├── 用户测试_*_换挡统计.xlsx  # 真实数据期望结果（断言基准）
├── 40d_dat_result.xlsx / shiftscope_result.xlsx    # 参考导出产物
└── 功能清单与测试用例.md     # 功能清单 + 截图实证测试用例
```

`build/`、`dist/`、`*.so`、`*.pyd`、`screenshots/loop_test/`、`.workbuddy/`、
`tests/data` 中的大文件原始件均不入库（原文件以 `.gz` 入库）。

---

## 四、架构与数据流

```text
原始文件 (BLF / ASC / MDF / CSV / ASCI)
  → 格式识别与帧解析（BLF/ASC 有可选 Rust 原生快速路径）
  → (fid, data) 去重 → cantools 逐唯一帧解码 → 信号序列
  → sort_and_dedupe（时间严格递增、同时刻保留最后值）
  → SignalSeries / catalog（含每个信号的“出现值”）
  → 可选磁盘缓存（.pkl，key 含文件签名 + DBC 签名 + 版本）
  → 引擎：RLE 等值分段 → ValueDef 语义 → 阶段/档位批量取值
          → 换挡事件组装 → 分段统计表 + 换挡事件表
  → xlsx / 界面预览 / 可视化
```

分层依赖规则（来自 `docs/架构设计.md`）：

- `core` 只依赖标准库 + numpy，是冻结层；层间数据结构变更必须先改 `docs/接口契约.md`。
- `ingest` / `engine` / `report` 只依赖 `core`，彼此不 import。
- `app` 只依赖 `core` 与三层公开入口（重依赖在函数内延迟 import）。
- 所有阈值走 `EngineConfig`；代码内禁止硬编码业务常数或版本分支。
- 输出恰好两张表：`分段统计`、`换挡事件`。

---

## 五、测试与真实数据

```bash
pip install pytest
QT_QPA_PLATFORM=offscreen python -m pytest -q
```

当前基线：**221 passed**（本机已编译 Rust 原生扩展、测试数据已解压）。
没有原生扩展时原生相关测试会 skip，其余测试仍可运行。

真实数据位置与压缩策略见 [tests/data/README.md](tests/data/README.md)。
测试/脚本请统一通过 `tests/_data.py` 的 `DATA_ROOT` / `data_path()` 取路径，
不要再写死 `/tmp/perfdata`、U 盘或桌面绝对路径。

- `tests/test_new_features.py`：BLF 快速解析与 python-can 对照、C 扩展与 numpy 对照、
  缓存失效、数值范围异常、事件首末值、连续量判定等。
- `tests/test_core_contract.py`：值语义、RLE、事件模型、阈值等契约测试。
- `tests/test_app_smoke.py`：PySide6 界面离屏冒烟与交互测试。
- `tests/test_viz_total_and_ui_scale.py`：总时间散点、统计卡片条限高横滚、跨机缩放系数、`Recording.get_many` 逐值一致。
- `tests/_data.py` + `scripts/unpack_test_data.py`：大文件按需解压。

大文件为什么是 `.gz`：GitHub 单文件硬上限 100MB。ND02513 ASC 原始 166MB，
MSCFGSEQ `.dat` 原始 62MB，均以 gzip 入库；解压后回到原文件名，原始件被 `.gitignore` 忽略。

---

## 六、打包与发布

### Windows（主要分发目标）

- **CI**：`.github/workflows/build-windows.yml`
  - `workflow_dispatch` 手动触发、推 main 分支、推 `v*` tag 都会构建；
  - 产物：`dist/ShiftScope.exe`（onefile，artifact `ShiftScope-windows-onefile`）
    和 `dist/ShiftScope/`（onedir，artifact `ShiftScope-windows-onedir`）；
  - 构建前会尝试编译 Rust 原生扩展（失败不阻塞，运行时会回退）。
- **本地 Windows**：双击 `build_windows.bat`（默认 onedir；`build_windows.bat onefile` 单 exe）。
  PyInstaller 不能跨平台打包，必须在 Windows 上执行。
- 现有本机旧包：`~/Desktop/ShiftScope-Windows-x64.zip`（2026-12-21，未入库）。
  如需要包含最新改动的包，请用 CI 或重新运行 `build_windows.bat`。

### macOS/Linux

从源码运行 `python run_app.py` 即可；PyInstaller spec 当前按 Windows 分发配置。

---

## 七、性能与已知瓶颈

优化后的实测（同机 Python 3.13、numpy 2.5.5、cantools 46）：

- 加载（冷磁盘缓存、预热进程）：BLF 842 信号 **2.36–2.54s**；ASC 大 159MB **2.56–2.62s**；
  ASC 小 **0.075s**。
- 引擎 `analyze`（ASC 大真实配置）：**0.313s**（改前同口径 9.43s）。
- 关键实现：lexsort 去重 + 按 fid 分组向量化回填、RLE/批量取值向量化、`norm_value` 快路径、
  resolver O(1) 索引、事件组装 O(n²) 修复。

报告见 [docs/性能优化报告.md](docs/性能优化报告.md)。已知未做：

- 全信号 eager 解码（用户只选 3~5 个信号但加载会解码 DBC 全部信号）；懒加载需改缓存/UI/多格式接入。
- cantools 逐唯一帧 Python 解码仍约 0.5s。
- 两个历史测试文件损坏（见“当前状态”）。

---

## 八、维护约定（给后续 Agent / 贡献者）

1. **先读契约**：核心数据结构或引擎行为改动前看 `docs/接口契约.md` 与 `docs/架构设计.md`。
2. **不加预设/版本分支**：所有语义由用户在配置中标注，代码只认 `EngineConfig`。
3. **测试不写死外部路径**：用 `tests/_data.py`；大数据放 `tests/data/`，>50MB 原始件用 `.gz`。
4. **不要提交**：`build/`、`dist/`、`.so/.pyd`、`.workbuddy/`、`screenshots/loop_test/`、
   除参考产物外的 `*.xlsx`、`tests/data` 下被 ignore 的大文件原始件。
5. **改 UI 后**：跑 `QT_QPA_PLATFORM=offscreen python -m pytest -q`，并注意 `simulate_user_test.py` /
   `simulate_loop_test.py` 依赖离屏 Qt。
6. **改加载/引擎后**：用真实 ASC 大文件跑一遍事件/分段指纹，确认输出未变；
   性能报告里记录了基线指纹 `5b2f15b4…a06a3`（9 事件 / 64,475 段 / 10,842 issues）。
7. **不要自动套用配置**：配置只有用户主动导入时才恢复；不要内置 40D/35D 预设。
8. **命名**：仓库/产品名为 ShiftScope；Python 包导入名是 `shiftscope`，不要改。
9. **提交/推送**：默认分支 `main`；推送后 GitHub Actions 自动构建 Windows 包。
   旧的私有构建仓库 `Xwj-art/ShiftScope-windows-build` 可作为历史参考，日常维护在 `ShiftScope`。
10. **数据隐私/体积**：不要在未确认的情况下提交更大的原始数据或用户私密数据；优先 `.gz`。

---

## 九、文档索引

| 文档 | 内容 |
|---|---|
| [docs/接口契约.md](docs/接口契约.md) | 层间数据契约（唯一权威，改 core 前必读） |
| [docs/架构设计.md](docs/架构设计.md) | 分层、数据流、单一算法链设计 |
| [docs/用户指南.md](docs/用户指南.md) | 用户操作步骤、支持格式、输出口径 |
| [docs/Windows打包指南.md](docs/Windows打包指南.md) | Windows PyInstaller 打包细节与排障 |
| [docs/性能优化报告.md](docs/性能优化报告.md) | 瓶颈盘点、优化方案、实测数据与正确性验证 |
| [tests/data/README.md](tests/data/README.md) | 真实测试数据清单与使用方式 |
| [功能清单与测试用例.md](功能清单与测试用例.md) | 功能清单 + 真实截图实证测试用例 |
