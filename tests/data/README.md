# 真实测试数据

本目录是 ShiftScope 的真实工况案例，用于回归、性能验证和界面演示。
**不要在这些文件上做修改**，测试只读使用。

## 目录

| 路径 | 内容 | 说明 |
|---|---|---|
| `blf/` | 7 个 CANoe BLF 文件 | CAN-FD 原始帧，配合 DBC 使用 |
| `dbc/` | 3 个 DBC 矩阵 | `EP35D4_KL_V6(1).dbc`、`EP35D4_KT5P_DFCV.dbc`、`T1项目CAN通讯矩阵V4.5-MTCU.dbc` |
| `asc/自学习三.asc` | 小型 ASC（3.2MB，65k 帧） | 用于快速端到端/真实信号用例 |
| `asc/ND02513_20261201_083339_277_002.asc.gz` | 大型 ASC（解压后 159MB，257 万帧） | 与 `EP35D4_KT5P_DFCV.dbc` 配套；真实时间回退案例 |
| `mdf/261116...dat.gz` | MDF3 字符串枚举（解压后 62MB） | 40D 数据示例，配合 `run_dat_e2e.py` |

| `ref/`（8.4MB，18 个文件） | 等价类参考数据：ASC 6 / MDF3 1 / CSV 11 | 由 `scripts/gen_equivalence_data.py` 按真实数据画像比例生成，供 `tests/test_equivalence_formats.py` 使用；细节见 `docs/真实数据等价类与问题判定.md` |

## 大文件为什么是 .gz

GitHub 单文件硬上限 100MB，ND02513 ASC 原始文件 166MB，MSCFGSEQ MDF3 原始文件
62MB，因此两者以 gzip 入库，原始文件被 `.gitignore` 忽略。首次克隆后运行：

```bash
python scripts/unpack_test_data.py
```

测试 `tests/test_new_features.py` 在需要 ASC 大文件时会自动按需解压。
其余 BLF / DBC / 小 ASC 直接入库，可直接使用。

## 典型用法

```python
# 在 tests/ 中运行时（pytest 会把 tests 加入 sys.path）
from _data import DATA_ROOT, data_path

blf = DATA_ROOT / "blf" / "CANFDDTU_CAN-MERGE_2026-11-26_09-31-12.BLF"
dbc = DATA_ROOT / "dbc" / "EP35D4_KT5P_DFCV.dbc"
asc = data_path("asc/ND02513_20261201_083339_277_002.asc", extract=True)
```

原 `tests/` 根目录的旧数据路径已迁移到这里；测试和脚本不再引用 `/tmp/perfdata`
或 U 盘路径。
