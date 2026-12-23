"""新增功能回归：数值范围异常、事件信号首末值、BLF快速解析。"""
from __future__ import annotations

import os

import pytest

from _data import DATA_ROOT, data_path

BLF = DATA_ROOT / "blf" / "CANFDDTU_CAN-MERGE_2026-11-26_09-31-12.BLF"
DBC = DATA_ROOT / "dbc" / "EP35D4_KT5P_DFCV.dbc"


def _blf_path() -> str | None:
    return str(BLF) if BLF.exists() else None


def test_blf_fast_matches_python_can():
    """BLF 快速解析：fid/时间戳/data 与 python-can 全量一致。"""
    import numpy as np
    import can
    from shiftscope.ingest.blf_fast import extract_frames

    p = _blf_path()
    if not p:
        pytest.skip("测试 BLF 文件不可用")
    f, ts, dmat, dlen = extract_frames(p)
    msgs = list(can.BLFReader(p))
    assert len(f) == len(msgs)
    assert f.tolist() == [m.arbitration_id for m in msgs]
    for i, m in enumerate(msgs):
        assert dmat[i, :dlen[i]].tobytes() == bytes(m.data)
    assert np.allclose(ts, [m.timestamp for m in msgs], rtol=0, atol=1e-9)


def test_blf_c_extension_matches_numpy():
    """C 扩展与 numpy 向量化实现逐字段全量一致。"""
    import numpy as np
    from shiftscope.ingest import blf_fast as bf

    if bf._C_EXT is None:
        pytest.skip("C 扩展未编译")
    p = _blf_path()
    if not p:
        pytest.skip("测试 BLF 文件不可用")
    containers, object_count = bf._read_containers(p)
    ref = bf._extract_from_containers(containers, object_count, use_c=False)
    got = bf._extract_from_containers(containers, object_count, use_c=True)
    assert len(ref) == len(got) == 4
    for a, b in zip(ref, got):
        assert np.array_equal(a, b), "C 扩展与 numpy 实现结果不一致"


def test_blf_fallback_without_c_extension(monkeypatch):
    """C 扩展不可用时，extract_frames 自动回退 numpy 实现。"""
    from shiftscope.ingest import blf_fast as bf

    p = _blf_path()
    if not p:
        pytest.skip("测试 BLF 文件不可用")
    monkeypatch.setattr(bf, "_C_EXT", None)
    f, ts, dmat, dlen = bf.extract_frames(p)
    assert f.size > 0
    assert dmat.shape == (f.size, bf.MAX_DATA_LEN)
    assert dlen.shape == f.shape


def _bundle_with_phase():
    """构造含目标档/阶段/转速的合成 bundle 与配置。"""
    from tests.fixtures import make_series, make_recording, _gear_values
    from shiftscope.core import (ChannelConfig, DataBundle, EngineConfig,
                                 KIND_PHASE, ValueDef)
    gear = make_series("Gear", [(0.0, 0), (0.2, 1)], 0.6)
    phase = make_series("Phase", [(0.0, 0), (0.1, 3), (0.25, 0)], 0.6)
    spd = make_series("Spd", [(0.0, 100), (0.15, 1500), (0.3, 200)], 0.6)
    rec = make_recording("f", {"Gear": gear, "Phase": phase, "Spd": spd})
    cfg = EngineConfig(
        channels=[ChannelConfig(
            name="ch1", target_gear_signal="Gear", state_signal="Phase",
            other_signals=["Spd"],
        )],
        values=[
            *_gear_values("Gear"),
            ValueDef("Phase", 0, KIND_PHASE, "降扭"),
            ValueDef("Phase", 3, KIND_PHASE, "进档"),
        ],
    )
    return DataBundle([rec]), cfg


def test_value_range_abnormal():
    """数值范围异常：事件窗口内任意采样点越界即写入异常项。"""
    from shiftscope.engine import DefaultEngine
    bundle, cfg = _bundle_with_phase()
    cfg.channels[0].abnormal_value_ranges = {"Spd": (None, 1200.0)}
    result = DefaultEngine().analyze(bundle, cfg)
    assert any("Spd" in a and "max" in a for ev in result.events for a in ev.abnormal)


def test_event_signal_endpoints():
    """换挡事件表：其他信号增加起始值/结束值两列，位于异常项之前。"""
    from shiftscope.engine import DefaultEngine
    bundle, cfg = _bundle_with_phase()
    result = DefaultEngine().analyze(bundle, cfg)
    assert result.events, "应产出至少一个换挡事件"
    table = result.stat_tables[1]
    assert "Spd起始值" in table.columns and "Spd结束值" in table.columns
    assert table.columns.index("Spd起始值") < table.columns.index("异常项")
    assert "Spd" in result.events[0].signal_endpoints


def test_continuous_classification():
    """连续量判定：量化速度判连续，档位/状态码/布尔量保持离散。"""
    import numpy as np
    from shiftscope.ingest.values import observed

    def chk(values, name, unit, expected):
        vals, cont, _ = observed(np.array(values), name=name, unit=unit)
        assert cont is expected, f"{name}: expected continuous={expected}, got {cont}"

    # 用户反馈场景：TS3_MOTO_speed_rpm 量化后仅 13 个值，但语义是连续量
    chk([90, 145, 176, 231, 232, 254, 927, 963, 997, 1032, 1061, 1084, 1160] * 40,
        "TS3_MOTO_speed_rpm", "", True)
    # 单位提示命中（即使名字不含关键词）
    chk([1.2, 2.3, 3.4, 4.5, 5.6, 6.7, 7.8, 8.9] * 20, "AIR1_Press", "bar", True)
    # 档位信号：唯一值 33 但占比低、无连续关键词 → 离散
    chk(list(range(-122, -125, -1)) * 200 + list(range(32, 63)) * 200,
        "ETC2_TargetGear", "", False)
    # 状态码/布尔：值少 → 离散
    chk([0, 1, 2] * 200, "MDM1_LampSt", "", False)
    chk([0, 1] * 300, "Flag", "", False)
    # 字符串枚举永远是离散
    chk(["a", "b", "c"] * 100, "Mode", "", False)
    # 超 200 唯一值 → 连续（原判据）
    chk(list(range(300)) * 3, "RawADC", "", True)
    # 高频量化、无名称提示：占比 ≥2% 且 ≥32 唯一值 → 连续
    chk(list(range(40)) * 20, "ADC_Chan", "", True)


def test_continuous_end_to_end_via_meta_kwargs():
    """端到端：meta_kwargs 传 name/unit 后 SignalMeta 正确标记连续量。"""
    import numpy as np
    from shiftscope.ingest.values import meta_kwargs
    v = np.array([90, 145, 176, 231, 232, 254, 927, 963, 997, 1032, 1061, 1084, 1160] * 40)
    kw = meta_kwargs(v, name="TS3_MOTO_speed_rpm", unit="")
    assert kw["is_continuous"] is True
    # 同样数值、离散名字（无关键词、占比低）→ 离散
    kw2 = meta_kwargs(v, name="State_Code", unit="")
    assert kw2["is_continuous"] is False


def test_discrete_state_signals_not_misclassified():
    """真实数据场景：状态/档位信号即使含 current/position 等词也不得判为连续。"""
    import numpy as np
    from shiftscope.ingest.values import observed

    cases = [
        ("ETC2_CurrentGear", [0, 1, 2, 3, 4, 5, 6, 7] * 500, False),
        ("GearPosition", [0, 1, 2, 3, 4, 5, 6, 7] * 400, False),
        ("PowerMode", [0, 1, 2, 3] * 500, False),
        ("TS5_TCU_Shift_exp_step", [0, 1, 2, 3, 4, 5] * 500, False),
        ("GSEQve_e_GearShiftState", [0, 1, 2, 3, 4, 5, 6, 7, 8] * 400, False),
        # 以下应判连续
        ("TS3_MOTO_speed_rpm",
         [90, 145, 176, 231, 232, 254, 927, 963, 997, 1032, 1061, 1084, 1160] * 40, True),
        ("TCFCve_T_OilTemp", list(range(14, 28)) * 100, True),
        ("SWINve_n_tran1_OPCCurrentSpd",
         [0, 24, 207, 354, 410, 424, 462, 484, 487, 489, 500, 510] * 100, True),
    ]
    for name, vals, expected in cases:
        _, cont, _ = observed(np.array(vals), name=name, unit="")
        assert cont is expected, f"{name}: expected {expected}, got {cont}"


def test_disk_cache_hit_and_invalidation(tmp_path, monkeypatch):
    """磁盘缓存：二次加载命中缓存（数据一致）；文件变化后自动失效。"""
    import shutil
    from shiftscope.ingest import open_any
    import shiftscope.ingest.cache as cache_mod

    src = str(BLF)
    dbc = str(DBC)
    if not BLF.exists():
        pytest.skip("测试 BLF 不可用")
    # 用临时缓存目录，避免污染真实缓存
    monkeypatch.setattr(cache_mod, "_cache_dir", lambda: tmp_path / "cache")
    f = tmp_path / "data.BLF"
    shutil.copy(src, f)
    b1 = open_any(str(f), dbc_paths=[dbc])
    b2 = open_any(str(f), dbc_paths=[dbc])
    r1, r2 = b1.recordings[0], b2.recordings[0]
    assert r1.catalog[0].name == r2.catalog[0].name
    assert (r1.get("ETC2_TargetGear").v == r2.get("ETC2_TargetGear").v).all()
    # 缓存 key 随文件签名变化
    k1 = cache_mod.cache_key(str(f), "blf", [dbc])
    f.touch()
    import os
    os.utime(f, (2e9, 2e9))
    k2 = cache_mod.cache_key(str(f), "blf", [dbc])
    assert k1 != k2, "文件 mtime 变化后缓存 key 应失效"


def test_asc_c_extension_matches_python_can():
    """ASC C 扩展与 python-can 逐字段一致（抽样对照，257 万帧全量已手动验证）。"""
    import numpy as np
    import can
    from shiftscope.ingest import asc_fast

    if asc_fast._C_EXT is None:
        pytest.skip("ASC C 扩展不可用（先运行 python build_blf_ext.py）")
    p = str(data_path("asc/ND02513_20261201_083339_277_002.asc", extract=True))
    if not os.path.exists(p):
        pytest.skip("ASC 测试数据不可用")
    assert asc_fast.supported(p)
    f, ts, dmat, dlen = asc_fast.extract_frames(p)
    msgs = []
    with can.ASCReader(p) as reader:
        for m in reader:
            msgs.append(m)
    assert len(f) == len(msgs)
    idxs = range(0, len(msgs), max(1, len(msgs) // 500))
    for i in idxs:
        assert f[i] == msgs[i].arbitration_id
        assert abs(ts[i] - msgs[i].timestamp) < 1e-6
        assert dmat[i, :dlen[i]].tobytes() == bytes(msgs[i].data)


def test_dbc_parsed_once_per_session(monkeypatch):
    """一次加载会话中 DBC 只解析一次：共享映射注入后命中缓存。"""
    import cantools.database
    from shiftscope.ingest import can_source as cs

    dbc = str(DBC)
    if not DBC.exists():
        pytest.skip("DBC 测试数据不可用")
    cs._DBC_CACHE.clear()
    shared = cs.prime_dbc_cache([dbc])
    assert shared is not None

    # 模拟子进程：清空缓存后只注入共享映射
    cs._DBC_CACHE.clear()
    cs.set_shared_dbc_messages(shared)

    def boom(*a, **k):
        raise AssertionError("DBC 被重复解析")

    monkeypatch.setattr(cantools.database, "load_file", boom)
    msgs = cs._load_dbc_messages([dbc])
    assert len(msgs) > 0

    # 不同 DBC 集合（签名不匹配）必须拒绝共享 → 触发解析（这里应抛 AssertionError）
    with pytest.raises(Exception):
        cs._load_dbc_messages([dbc, dbc])


def test_can_open_is_lazy_and_decodes_on_demand():
    """BLF 打开只读帧建目录（不出现值）；get() 只解该信号，结果与逐帧参考一致。"""
    import numpy as np

    from shiftscope.ingest import blf_fast, open_any
    from shiftscope.ingest.can_source import _export_signal_names, _load_dbc_messages
    from shiftscope.ingest.values import sort_and_dedupe

    p = _blf_path()
    dbc_path = DATA_ROOT / "dbc" / "T1项目CAN通讯矩阵V4.5-MTCU.dbc"
    if not p or not dbc_path.exists():
        pytest.skip("BLF/DBC 测试数据不可用")
    dbc = str(dbc_path)
    rec = open_any(p, dbc_paths=[dbc]).recordings[0]
    # 打开后目录齐全，但没有任何信号的出现值（说明未解码）
    assert len(rec.catalog) > 100
    assert all(not m.observed_values and not m.value_counts for m in rec.catalog)
    assert all(m.sample_count > 0 and m.t_max >= m.t_min for m in rec.catalog)

    name = "TCO1_TachoVehSpd"
    series = rec.get(name)
    assert len(series) > 0
    # 只加载了被点名的信号
    assert set(rec._cache) == {name}

    # 逐帧参考解码（仅该信号的报文）对照
    msg_by_id = _load_dbc_messages([dbc])
    name_map = _export_signal_names(msg_by_id)
    msg = next(
        m for m in msg_by_id.values()
        if any(name_map[(m.frame_id, s.name)] == name for s in m.signals)
    )
    db_sig = next(
        s.name for s in msg.signals if name_map[(msg.frame_id, s.name)] == name
    )
    fids, ts, datas, dlen = blf_fast.extract_frames(p)
    sel = np.flatnonzero(fids == msg.frame_id)
    ref_t, ref_v = [], []
    for i in sel:
        try:
            d = msg.decode(datas[i, : dlen[i]].tobytes(), decode_choices=False)
        except Exception:
            continue
        if db_sig in d:
            ref_t.append(float(ts[i]))
            ref_v.append(float(d[db_sig]))
    ref_t, ref_v = sort_and_dedupe(ref_t, ref_v)
    assert len(series.t) == len(ref_t)
    assert np.allclose(series.t, ref_t)
    assert np.allclose(series.v, ref_v)


def test_discrete_signals_config_drives_columns():
    """连续/离散由配置 discrete_signals 决定：离散拆「值+含义」，连续一列数值。"""
    from shiftscope.core import ChannelConfig, EngineConfig
    from shiftscope.engine.stats import _other_signals

    cfg = EngineConfig(
        channels=[ChannelConfig("C", other_signals=["A", "B"])],
        discrete_signals=["A"],
    )
    got = {sig: is_cont for sig, _disp, is_cont, _is_gear in _other_signals(cfg)}
    assert got == {"A": False, "B": True}


def test_phase_thresholds_from_channel_config_mark_abnormal():
    """通道级阶段阈值（顶部三阶段输入框写入的 abnormal_thresholds_ms）参与异常判定。"""
    from shiftscope.engine import DefaultEngine

    bundle, cfg = _bundle_with_phase()
    cfg.channels[0].abnormal_thresholds_ms = {"进档": 50.0}
    result = DefaultEngine().analyze(bundle, cfg)
    abnormal = [a for ev in result.events for a in ev.abnormal]
    assert any("进档" in a and "> 50ms" in a for a in abnormal), abnormal

    # 阈值调大后不再报异常
    cfg.channels[0].abnormal_thresholds_ms = {"进档": 5000.0}
    result2 = DefaultEngine().analyze(bundle, cfg)
    assert not any("进档" in a for ev in result2.events for a in ev.abnormal)


def test_continuous_other_signal_not_segmented_or_warned():
    """连续量「其他信号」只按段取首值，不逐值分段、不产生 UNLABELLED_VALUE 噪音。"""
    from shiftscope.core import KIND_PHASE
    from shiftscope.engine import DefaultEngine

    bundle, cfg = _bundle_with_phase()
    result = DefaultEngine().analyze(bundle, cfg)
    assert result.segments, "阶段段仍应正常产出"
    assert all(s.kind == KIND_PHASE for s in result.segments)
    assert all(s.source_signal != "Spd" for s in result.segments)
    assert not any(
        i.code == "UNLABELLED_VALUE" and i.context.get("signal") == "Spd"
        for i in result.issues
    )


def test_value_range_signal_not_in_channel_roles_is_checked():
    """数值范围异常引用的信号即使不在通道角色里，也要加载并参与判定。"""
    from shiftscope.engine import DefaultEngine

    bundle, cfg = _bundle_with_phase()
    # Spd 不放进 other_signals，只配数值范围异常
    cfg.channels[0].other_signals = []
    cfg.channels[0].abnormal_value_ranges = {"Spd": (None, 1200.0)}
    result = DefaultEngine().analyze(bundle, cfg)
    assert any("Spd" in a and "max" in a for ev in result.events for a in ev.abnormal)


def test_can_message_cache_reused_for_same_message_signals(monkeypatch):
    """同一报文的多个信号只解码一次；缓存结果与不缓存路径完全一致。"""
    import numpy as np

    from shiftscope.ingest import open_any
    from shiftscope.ingest import can_source as cs

    p = _blf_path()
    dbc = DATA_ROOT / "dbc" / "T1项目CAN通讯矩阵V4.5-MTCU.dbc"
    if not p or not dbc.exists():
        pytest.skip("BLF/DBC 测试数据不可用")
    dbc = str(dbc)
    names = ("ETC2_T1_TrsmCurrGr", "ETC2_T1_TrsmSeldGr")

    calls = []
    orig = cs._CanSignalLoader._decode_unique_frames

    def wrapped(self, fid):
        calls.append(fid)
        return orig(self, fid)

    monkeypatch.setattr(cs._CanSignalLoader, "_decode_unique_frames", wrapped)
    rec = open_any(p, dbc_paths=[dbc]).recordings[0]
    a = rec.get(names[0])
    b = rec.get(names[1])
    assert calls and len(calls) == 1, "同报文第二个信号应复用缓存，不再解码"
    assert len(a) and len(b)
    assert 418383107 in rec._loader._msg_cache

    # 关闭缓存走原路径，结果必须逐值一致
    ref = open_any(p, dbc_paths=[dbc]).recordings[0]
    ref._loader._CACHE_MAX_CELLS = 0
    for name, got in zip(names, (a, b)):
        exp = ref.get(name)
        assert np.array_equal(got.t, exp.t)
        assert np.array_equal(got.v, exp.v)


def test_multiple_continuous_other_signals_both_get_endpoint_columns():
    """两个连续量「其他信号」都必须在换挡事件表出现起始值/结束值两列。"""
    from tests.fixtures import make_series, make_recording, _gear_values
    from shiftscope.core import (
        ChannelConfig, DataBundle, EngineConfig, KIND_PHASE, ValueDef,
    )
    from shiftscope.engine import DefaultEngine

    gear = make_series("Gear", [(0.0, 0), (0.2, 1)], 0.6)
    phase = make_series("Phase", [(0.0, 0), (0.1, 3), (0.25, 0)], 0.6)
    spd = make_series("Spd", [(0.0, 100), (0.15, 1500), (0.3, 200)], 0.6)
    trq = make_series("Trq", [(0.0, 10), (0.15, 300), (0.3, 20)], 0.6)
    rec = make_recording("f", {"Gear": gear, "Phase": phase, "Spd": spd, "Trq": trq})
    cfg = EngineConfig(
        channels=[ChannelConfig(
            name="ch1", target_gear_signal="Gear", state_signal="Phase",
            other_signals=["Spd", "Trq"],
        )],
        values=[
            *_gear_values("Gear"),
            ValueDef("Phase", 0, KIND_PHASE, "降扭"),
            ValueDef("Phase", 3, KIND_PHASE, "进档"),
        ],
        signal_labels={"Spd": "电机转速", "Trq": "电机扭矩"},
    )
    result = DefaultEngine().analyze(DataBundle([rec]), cfg)
    cols = result.stat_tables[1].columns
    for label in ("电机转速起始值", "电机转速结束值", "电机扭矩起始值", "电机扭矩结束值"):
        assert label in cols, cols
    assert cols.index("电机扭矩结束值") < cols.index("异常项")
    assert "电机扭矩" in result.stat_tables[0].columns


def test_event_table_average_rows_per_shift_type():
    """换挡事件表末尾追加各类「档位切换」的平均值行：跨文件合并、另起一行。"""
    from shiftscope.core import (
        KIND_PHASE, ChannelConfig, EngineConfig, PhaseSegment, ShiftEvent, ValueDef,
    )
    from shiftscope.engine.stats import build_event_table

    cfg = EngineConfig(
        channels=[ChannelConfig("ch", state_signal="St")],
        values=[
            ValueDef("St", 1, KIND_PHASE, "摘档"),
            ValueDef("St", 2, KIND_PHASE, "进档"),
        ],
    )

    def seg(t0, t1, label, val):
        return PhaseSegment(
            phase=label, channel="ch", file="f", t0=t0, t1=t1,
            source_signal="St", raw_value=val, label=label, kind=KIND_PHASE,
        )

    def ev(idx, file, t0, t1, frm, to, phases):
        return ShiftEvent(
            index=idx, channel="ch", file=file, t0=t0, t1=t1,
            from_gear=frm, to_gear=to, phases=phases,
        )

    events = [
        ev(1, "a", 0.0, 0.1, "1档", "2档", [seg(0.0, 0.1, "进档", 2)]),
        ev(2, "b", 0.0, 0.3, "1档", "2档", [seg(0.0, 0.3, "进档", 2)]),
        ev(3, "a", 1.0, 1.2, "2档", "1档", [seg(1.0, 1.2, "摘档", 1)]),
    ]
    table = build_event_table(events, cfg)
    assert len(table.rows) == len(events) + 2  # 3 条明细 + 2 类档位切换各一行平均
    avg_rows = table.rows[-2:]
    assert all(r[0] == "平均" for r in avg_rows)
    assert all(r[2] == "全部文件" for r in avg_rows)  # 不分文件
    by_gear = {r[table.columns.index("档位切换")]: r for r in avg_rows}
    up = by_gear["1档→2档"]
    assert up[table.columns.index("时长(ms)")] == pytest.approx(200.0)
    assert up[table.columns.index("进档(ms)")] == pytest.approx(200.0)
    assert up[table.columns.index("未归属(ms)")] == pytest.approx(0.0)
    down = by_gear["2档→1档"]
    assert down[table.columns.index("时长(ms)")] == pytest.approx(200.0)
    assert down[table.columns.index("摘档(ms)")] == pytest.approx(200.0)
    # 没有发生过的阶段平均为 None（显示 /）
    assert down[table.columns.index("进档(ms)")] is None
