"""字符串枚举信号值（INCA/ETAS MDF3）的端到端能力回归。

真实触发：用户新增的 .dat（MDF 3.0）信号值是 b'GSEQce_e_DecreaseLoad'
这类字符串枚举，而旧契约全链路假设 float。本测试锁定修复后的行为。
"""

from __future__ import annotations

import numpy as np

from shiftscope.core import (
    DataBundle,
    EngineConfig,
    KIND_GEAR,
    KIND_IDLE,
    KIND_PHASE,
    Recording,
    SignalMeta,
    SignalSeries,
    ValueDef,
    ValidationIssue,
    format_value,
    norm_value,
    value_key,
)
from shiftscope.core.config import ChannelConfig
from shiftscope.engine import DefaultEngine
from shiftscope.engine.resolver import Resolver
from shiftscope.ingest.values import observed, meta_kwargs

ST = "GSEQve_e_GearShiftState"
CUR = "GSEQva_e_CurrentGear_[0]"
TGT = "GSEQve_e_Mtr1ScheduledGear"


def test_norm_value_bytes_enum():
    assert norm_value(b"GSEQce_e_DecreaseLoad") == "GSEQce_e_DecreaseLoad"
    assert norm_value(np.bytes_(b"GSEQce_e_NoShift")) == "GSEQce_e_NoShift"
    assert norm_value(2.0) == 2.0
    nv = norm_value(b"GSEQce_e_DecreaseLoad")  # 幂等
    assert norm_value(nv) == nv
    assert value_key(1.0) != value_key("1")  # 数值与字符串不撞 key
    assert format_value(b"GSEQce_e_DecreaseLoad") == "GSEQce_e_DecreaseLoad"
    assert format_value(2.0) == "2"


def test_observed_string_enum():
    arr = np.array(
        [b"GSEQce_e_NoShift"] * 5
        + [b"GSEQce_e_DecreaseLoad"] * 2
        + [b"GSEQce_e_SpeedSync"] * 3
    )
    vals, continuous, counts = observed(arr)
    assert not continuous
    assert set(vals) == {
        "GSEQce_e_NoShift", "GSEQce_e_DecreaseLoad", "GSEQce_e_SpeedSync"
    }
    assert dict(counts) == {
        "GSEQce_e_NoShift": 5,
        "GSEQce_e_DecreaseLoad": 2,
        "GSEQce_e_SpeedSync": 3,
    }
    # meta_kwargs 完整保留字符串目录
    mk = meta_kwargs(arr)
    assert set(mk["observed_values"]) == set(vals)


def test_resolver_string_enum():
    cfg = EngineConfig()
    cfg.values = [ValueDef(ST, "GSEQce_e_DecreaseLoad", KIND_PHASE, "降扭")]
    issues: list[ValidationIssue] = []
    res = Resolver(cfg, issues)
    assert res.value_def(ST, b"GSEQce_e_DecreaseLoad").label == "降扭"
    assert res.value_def(ST, "GSEQce_e_DecreaseLoad").label == "降扭"
    assert res.value_def(ST, "GSEQce_e_Unknown") is None
    assert any(i.code == "UNLABELLED_VALUE" for i in issues)


def _series(name: str, pairs: list[tuple[float, str]], t_end: float) -> SignalSeries:
    """pairs=[(起点, 枚举值)]，阶跃保持到 t_end。"""
    t = np.arange(0.0, t_end, 0.01, dtype=np.float64)
    v = np.empty(len(t), dtype=object)
    for i, ts in enumerate(t):
        cur = pairs[0][1]
        for start, val in pairs:
            if ts >= start - 1e-9:
                cur = val
        v[i] = cur
    return SignalSeries(name, t, v)


def test_engine_string_enum_end_to_end():
    """字符串枚举信号跑通 分段统计 + 换挡事件 两张表，未归属非负。"""
    tgt = _series(TGT, [(0.0, "GSEQce_e_FirstGear"), (1.0, "GSEQce_e_NeutralGear")], 3.0)
    cur = _series(CUR, [(0.0, "GSEQce_e_FirstGear"), (1.3, "GSEQce_e_NeutralGear")], 3.0)
    st = _series(
        ST,
        [
            (0.0, "GSEQce_e_NoShift"),
            (0.9, "GSEQce_e_DecreaseLoad"),
            (1.1, "GSEQce_e_DisengageGear"),
            (1.5, "GSEQce_e_SpeedSync"),
            (1.9, "GSEQce_e_NoShift"),
        ],
        3.0,
    )
    series = {TGT: tgt, CUR: cur, ST: st}
    catalog = [
        SignalMeta(
            name=s.name, sample_count=len(s), t_min=s.t_start, t_max=s.t_end,
            **meta_kwargs(s.v),
        )
        for s in series.values()
    ]
    bundle = DataBundle([Recording("mdf3.dat", "mf4", catalog, series=series)])

    cfg = EngineConfig(name="字符串枚举测试")
    cfg.channels = [ChannelConfig(
        name="C", current_gear_signal=CUR, target_gear_signal=TGT, state_signal=ST
    )]
    cfg.values = [
        ValueDef(TGT, "GSEQce_e_FirstGear", KIND_GEAR, "1档", 1),
        ValueDef(TGT, "GSEQce_e_NeutralGear", KIND_GEAR, "空档", 0),
        ValueDef(CUR, "GSEQce_e_FirstGear", KIND_GEAR, "1档", 1),
        ValueDef(CUR, "GSEQce_e_NeutralGear", KIND_GEAR, "空档", 0),
        ValueDef(ST, "GSEQce_e_DecreaseLoad", KIND_PHASE, "降扭"),
        ValueDef(ST, "GSEQce_e_DisengageGear", KIND_PHASE, "摘档"),
        ValueDef(ST, "GSEQce_e_SpeedSync", KIND_PHASE, "调速"),
        ValueDef(ST, "GSEQce_e_NoShift", KIND_IDLE, "空闲"),
    ]
    cfg.validate()

    res = DefaultEngine().analyze(bundle, cfg)
    assert len(res.events) >= 1
    assert len(res.stat_tables) == 2
    seg_tbl, ev_tbl = res.stat_tables
    # 分段统计表出现字符串枚举的 label
    assert any(r[8] in ("降扭", "摘档", "调速") for r in seg_tbl.rows)
    # 事件表有字符串映射来的动态阶段列
    assert any(col.startswith("降扭") for col in ev_tbl.columns)
    # 未归属非负
    ua = ev_tbl.columns.index("未归属(ms)")
    assert all(r[ua] >= 0 for r in ev_tbl.rows)


def test_segment_table_phase_centric_with_other_signals():
    """分段统计以阶段为主体：其他信号在阶段后加列（离散=值+含义，连续=数值）。"""
    from shiftscope.engine.stats import build_segment_table
    from shiftscope.core import KIND_IGNORE

    t = np.arange(0.0, 3.0, 0.01, dtype=np.float64)
    # 状态：0-1 NoShift，1-2 摘档，2-3 NoShift
    st_v = np.where((t >= 1.0) & (t < 2.0), "GSEQce_e_DisengageGear", "GSEQce_e_NoShift")
    st = SignalSeries(ST, t, st_v.astype(object))
    # 档位：1档 直到 1.5 变 空档
    gear_v = np.where(t < 1.5, "GSEQce_e_FirstGear", "GSEQce_e_NeutralGear")
    cur = SignalSeries(CUR, t, gear_v.astype(object))
    tgt = SignalSeries(TGT, t, np.full(len(t), "GSEQce_e_NeutralGear", dtype=object))
    temp = SignalSeries("Temp", t, np.linspace(20.0, 30.0, len(t)))
    aux = SignalSeries("Aux", t, np.where(t < 1.5, "A", "B").astype(object))

    series = {ST: st, CUR: cur, TGT: tgt, "Temp": temp, "Aux": aux}
    catalog = [
        SignalMeta(name=s.name, sample_count=len(s), t_min=s.t_start, t_max=s.t_end, **meta_kwargs(s.v))
        for s in series.values()
    ]
    bundle = DataBundle([Recording("mdf3.dat", "mf4", catalog, series=series)])

    cfg = EngineConfig(name="分段主体测试")
    cfg.channels = [ChannelConfig(
        name="中桥", current_gear_signal=CUR, target_gear_signal=TGT,
        state_signal=ST, other_signals=["Temp", "Aux"],
    )]
    cfg.signal_labels = {"Temp": "温度", "Aux": "辅助"}
    cfg.values = [
        ValueDef(CUR, "GSEQce_e_FirstGear", KIND_GEAR, "1档", 1),
        ValueDef(CUR, "GSEQce_e_NeutralGear", KIND_GEAR, "空档", 0),
        ValueDef(TGT, "GSEQce_e_NeutralGear", KIND_GEAR, "空档", 0),
        ValueDef(ST, "GSEQce_e_DisengageGear", KIND_PHASE, "摘档"),
        ValueDef(ST, "GSEQce_e_NoShift", KIND_IGNORE, "其他"),
        ValueDef("Aux", "A", KIND_IGNORE, "状态A"),
        ValueDef("Aux", "B", KIND_IGNORE, "状态B"),
    ]
    cfg.validate()
    res = DefaultEngine().analyze(bundle, cfg)
    seg = res.stat_tables[0]
    # 以阶段为主体：只有 摘档 一段（NoShift 是其他类型，不列）
    assert len(seg.rows) == 1
    cols = seg.columns
    for c in (
        "当前档值", "当前档含义", "目标档值", "目标档含义",
        "温度", "辅助值", "辅助含义",
    ):
        assert c in cols, cols
    row = seg.rows[0]
    assert row[cols.index("阶段")] == "摘档"
    assert row[cols.index("当前档含义")] == "1档"
    assert row[cols.index("目标档含义")] == "空档"
    # 档位附加列的「值」写用户标注的档名，不写原始信号码
    assert row[cols.index("当前档值")] == "1档"
    assert row[cols.index("目标档值")] == "空档"
    assert row[cols.index("温度")] != "/"
    # 离散「其他信号」必须拆成「值 + 含义」两列，不能当连续量只给一列
    assert row[cols.index("辅助值")] == "A"
    assert row[cols.index("辅助含义")] == "状态A"
    assert any(i.code == "STRING_ENUM" for i in res.issues)


def test_csv_string_enum_and_time_rollback(tmp_path):
    """CSV：字符串枚举列不能被静默清空；时间回退要先排序再去重。"""
    from shiftscope.ingest.text_source import open_text

    path = tmp_path / "enum.csv"
    path.write_text(
        "time,State,Temp\n"
        "0.0,GSEQce_e_NoShift,20\n"
        "1.0,GSEQce_e_DisengageGear,21\n"
        "0.5,GSEQce_e_SpeedSync,22\n"
        "1.0,GSEQce_e_Advance,23\n",
        encoding="utf-8",
    )
    bundle = open_text(str(path), "csv")
    rec = bundle.recordings[0]
    state = rec.get("State")
    assert list(state.t) == [0.0, 0.5, 1.0]
    assert list(state.v) == [
        "GSEQce_e_NoShift", "GSEQce_e_SpeedSync", "GSEQce_e_Advance"
    ]
    meta = next(m for m in rec.catalog if m.name == "State")
    assert set(meta.observed_values) == {
        "GSEQce_e_NoShift", "GSEQce_e_SpeedSync", "GSEQce_e_Advance"
    }
    temp_meta = next(m for m in rec.catalog if m.name == "Temp")
    assert all(isinstance(v, float) for v in temp_meta.observed_values)


def test_csv_ffill_and_ascii_type_rows(tmp_path):
    """CSV ffill 语义保留；ASCI 类型行/单位行按非数值时间跳过。"""
    from shiftscope.ingest.text_source import open_text

    csv_path = tmp_path / "ffill.csv"
    csv_path.write_text(
        "time,A,State\n0,1,X\n1,,X\n2,3,\n", encoding="utf-8"
    )
    rec = open_text(str(csv_path), "csv").recordings[0]
    assert list(rec.get("A").v) == [1.0, 1.0, 3.0]
    assert list(rec.get("State").v) == ["X", "X", "X"]

    asci_path = tmp_path / "sample.asci"
    asci_path.write_text(
        "ETAS ASCI\nTime\tA\tState\ndouble\tfloat\tstring\n"
        "0\t1\tX\n1\t2\tY\n",
        encoding="utf-8",
    )
    rec2 = open_text(str(asci_path), "asci").recordings[0]
    assert list(rec2.get("A").t) == [0.0, 1.0]
    assert list(rec2.get("A").v) == [1.0, 2.0]
    assert list(rec2.get("State").v) == ["X", "Y"]


def test_csv_late_start_signal_does_not_drop_other_signals(tmp_path):
    """列首缺失（信号晚开始）不再整行丢弃：各信号从自己首个有效采样开始。"""
    from shiftscope.ingest.text_source import open_text

    path = tmp_path / "late.csv"
    path.write_text(
        "time,A,State,B\n"
        "0,1,,10\n"
        "1,2,,\n"       # B 为空 → ffill 沿用 10
        "2,3,X,30\n"
        "3,4,,40\n",
        encoding="utf-8",
    )
    rec = open_text(str(path), "csv").recordings[0]
    # A 从 t=0 开始，不含缺失值、不因 State 晚开始而丢行
    assert list(rec.get("A").t) == [0.0, 1.0, 2.0, 3.0]
    assert list(rec.get("A").v) == [1.0, 2.0, 3.0, 4.0]
    # State 第 3 行才开始有值，从 t=2 起
    st = rec.get("State")
    assert list(st.t) == [2.0, 3.0]
    assert list(st.v) == ["X", "X"]
    # B 第 2 行为空（ffill 自 10），第 3 行为 30
    assert list(rec.get("B").v) == [10.0, 10.0, 30.0, 40.0]
    # catalog 元信息按各信号自己的采样计算
    meta_state = next(m for m in rec.catalog if m.name == "State")
    assert meta_state.sample_count == 2
    assert meta_state.t_min == 2.0 and meta_state.t_max == 3.0


def test_csv_all_empty_column_does_not_empty_file(tmp_path):
    """整列全空的信号只让该信号为空，不影响其他信号。"""
    from shiftscope.ingest.text_source import open_text

    path = tmp_path / "empty_col.csv"
    path.write_text(
        "time,A,Empty\n"
        "0,1,\n"
        "1,2,-\n"
        "2,3,nan\n",
        encoding="utf-8",
    )
    rec = open_text(str(path), "csv").recordings[0]
    assert list(rec.get("A").t) == [0.0, 1.0, 2.0]
    assert list(rec.get("A").v) == [1.0, 2.0, 3.0]
    assert len(rec.get("Empty")) == 0
    meta_empty = next(m for m in rec.catalog if m.name == "Empty")
    assert meta_empty.sample_count == 0


def test_csv_mixed_numeric_string_enum_column(tmp_path):
    """数值列混入非数值异常标记时按缺失用 ffill 覆盖，不崩也不把整列变 object。"""
    from shiftscope.ingest.text_source import open_text

    path = tmp_path / "mixed.csv"
    path.write_text(
        "time,Gear,Mode\n"
        "0,1,On\n"
        "1,2,Off\n"
        "2,Err,On\n"
        "3,,Off\n"
        "4,3,On\n",
        encoding="utf-8",
    )
    rec = open_text(str(path), "csv").recordings[0]
    gear = rec.get("Gear")
    assert gear.v.dtype == np.float64
    assert list(gear.v) == [1.0, 2.0, 2.0, 2.0, 3.0]
    meta = next(m for m in rec.catalog if m.name == "Gear")
    assert meta.observed_values == (1.0, 2.0, 3.0)
    # 纯字符串枚举列不受影响（非数值但整列无数字 → 保留为字符串枚举）
    assert list(rec.get("Mode").v) == ["On", "Off", "On", "Off", "On"]


def test_csv_mixed_leading_abnormal_starts_at_first_number(tmp_path):
    """混合列开头就是异常标记：无前值可 ffill，从首个有效数值开始。"""
    from shiftscope.ingest.text_source import open_text

    path = tmp_path / "mixed_lead.csv"
    path.write_text(
        "time,A,Gear\n"
        "0,10,Err\n"
        "1,20,1\n"
        "2,30,2\n",
        encoding="utf-8",
    )
    rec = open_text(str(path), "csv").recordings[0]
    gear = rec.get("Gear")
    assert list(gear.t) == [1.0, 2.0]
    assert list(gear.v) == [1.0, 2.0]
    # 其他信号不受影响
    assert list(rec.get("A").t) == [0.0, 1.0, 2.0]


def test_observed_mixed_object_array_lazy_fallback():
    """observed() 默认按同质列走 np.unique，混合 object 数组抛出后兜底聚合。"""
    from shiftscope.ingest.values import observed

    arr = np.array([1.0, "D", 2.0, "D", 1.0], dtype=object)
    vals, _cont, counts = observed(arr)
    assert vals == (1.0, 2.0, "D")
    assert dict(counts) == {1.0: 2, 2.0: 1, "D": 2}


def test_csv_string_enum_with_stray_number_stays_string(tmp_path):
    """字符串枚举列偶发一个数字（多数是字符串）不应被当成数值列刷掉枚举值。"""
    from shiftscope.ingest.text_source import open_text

    path = tmp_path / "enum_stray.csv"
    path.write_text(
        "time,State\n"
        "0,On\n"
        "1,Off\n"
        "2,1\n"
        "3,On\n",
        encoding="utf-8",
    )
    rec = open_text(str(path), "csv").recordings[0]
    state = rec.get("State")
    assert list(state.v) == ["On", "Off", "1", "On"]
