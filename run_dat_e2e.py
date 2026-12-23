"""无预设：参考 40D 配置（config.txt StateMap / gear_map.csv）标注 dat 并跑完整链路。

40D StateMap（数值 → 含义）：
  0 不动作 | 2 2轴进档 | 3 2轴摘档 | 4 2轴进档失败 | 5 2轴调速 | 6 2轴摘档失败 | 7 2轴卸扭
  10 4轴调速 | 11 4轴进档 | 12 4轴进档失败 | 19 4轴(未用) | 20 4轴卸扭 | 21 4轴摘档
40D gear_map（数值 → 档位/档序号）：
  3 空档(0) | 4 1档(1) | 5 2档(2) | 6 3档(3) | 7 4档(4)；0 未定义 / 1 P档 / 2 R档 = -1
"""
import sys, time
from pathlib import Path
ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / 'src'))
from shiftscope.core import ChannelConfig, EngineConfig, ValueDef
from shiftscope.core import KIND_GEAR, KIND_PHASE, KIND_IGNORE
from shiftscope.ingest import open_any
from shiftscope.engine import DefaultEngine
from shiftscope.report import XlsxExporter

DAT = str(ROOT / 'tests/data/mdf/261116更新MSCFGSEQ新软件动态换挡-进挡阈值50-70_速差补偿值28-44-128-203_二轴滤波频率80_稍颠簸路段动态升降档1升2 2降1打齿声不明显.dat')
CUR0, CUR1 = 'GSEQva_e_CurrentGear_[0]', 'GSEQva_e_CurrentGear_[1]'
TGT0, TGT1 = 'SWINve_e_Mtr1ScheduledGear', 'SWINve_e_Mtr2ScheduledGear'
ST0, ST1 = 'GSEQve_e_GearShiftState', 'GSEQve_e_GearShiftState_CV'

# ---- 40D StateMap（数值码 → 阶段/轴；标签限定在 UI 六选项内）----
STATE_40D = {
    0: ("其他", "", False),      # 不动作
    2: ("进档", "2轴", False),
    3: ("摘档", "2轴", False),
    4: ("其他", "2轴", False),    # 2轴进档失败
    5: ("调速", "2轴", False),
    6: ("其他", "2轴", False),    # 2轴摘档失败
    7: ("降扭", "2轴", False),    # 2轴卸扭
    10: ("调速", "4轴", False),
    11: ("进档", "4轴", False),
    12: ("其他", "4轴", False),   # 4轴进档失败
    19: ("其他", "4轴", False),   # 未用
    20: ("降扭", "4轴", False),   # 4轴卸扭
    21: ("摘档", "4轴", False),
}
# ---- 40D gear_map（数值码 → 档位名/档序号）----
GEAR_40D = {
    0: ("未定义", -1), 1: ("P档", -1), 2: ("R档", -1),
    3: ("空档", 0), 4: ("1档", 1), 5: ("2档", 2), 6: ("3档", 3), 7: ("4档", 4),
}

t0 = time.time()
bundle = open_any(DAT)
print(f'① 加载 {time.time()-t0:.1f}s, {len(bundle.recordings[0].catalog)} 信号')
rec = bundle.recordings[0]

def code_of(sig, enum_text):
    meta = next((m for m in rec.catalog if m.name == sig), None)
    if meta:
        for v, code in meta.value_codes:
            if v == enum_text:
                return int(code)
    return None

values = []
# 档位信号：用 meta.value_codes 反查数值码 → gear_map
for sig in (CUR0, CUR1, TGT0, TGT1):
    meta = next(m for m in rec.catalog if m.name == sig)
    for v, _code in meta.value_codes:
        c = code_of(sig, v)
        if c in GEAR_40D:
            label, ordinal = GEAR_40D[c]
            values.append(ValueDef(sig, v, KIND_GEAR, label, ordinal=ordinal))

# 状态信号：数值码 → 40D StateMap
for sig in (ST0, ST1):
    meta = next(m for m in rec.catalog if m.name == sig)
    for v, _code in meta.value_codes:
        c = code_of(sig, v)
        if c is None:
            continue
        label, axis, fail = STATE_40D.get(c, ("其他", "", False))
        if label == "其他":
            values.append(ValueDef(sig, v, KIND_IGNORE, "其他"))
        else:
            values.append(ValueDef(sig, v, KIND_PHASE, label, axis=axis, is_failure=fail))

cfg = EngineConfig(
    name='40D口径手工标注',
    channels=[
        ChannelConfig('中桥', CUR0, TGT0, state_signal=ST0),
        ChannelConfig('后桥', CUR1, TGT1, state_signal=ST1),
    ],
    values=values,
    event_gap_s=0.5, glitch_ms=5.0, min_shift_ms=30.0, min_phase_ms=20.0,
)
cfg.validate()
print(f'② 标注 {len(values)} 条, 2 通道')

t1 = time.time()
result = DefaultEngine().analyze(bundle, cfg)
print(f'③ 分析 {time.time()-t1:.1f}s: {len(result.events)} 事件, {len(result.segments)} 段')
err = sum(1 for i in result.issues if i.level == 'ERROR')
warn = sum(1 for i in result.issues if i.level == 'WARN')
print(f'   校验 {err} 错 / {warn} 警')

out = str(ROOT / '40d_dat_result.xlsx')
XlsxExporter().export(result, out)
print(f'④ 导出 {out}')
for tbl in result.stat_tables:
    print(f'   表「{tbl.name}」: {len(tbl.rows)} 行, {len(tbl.columns)} 列')
    print('     列:', tbl.columns)
