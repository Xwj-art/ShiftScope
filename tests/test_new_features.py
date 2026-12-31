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
    """Rust 原生扩展与 numpy 向量化实现逐字段全量一致。"""
    import numpy as np
    from shiftscope.ingest import blf_fast as bf

    if bf._C_EXT is None:
        pytest.skip("Rust 原生扩展未编译（先运行 python build_native.py）")
    p = _blf_path()
    if not p:
        pytest.skip("测试 BLF 文件不可用")
    containers, object_count = bf._read_containers(p)
    ref = bf._extract_from_containers(containers, object_count, use_c=False)
    got = bf._extract_from_containers(containers, object_count, use_c=True)
    assert len(ref) == len(got) == 4
    for a, b in zip(ref, got):
        assert np.array_equal(a, b), "Rust 原生扩展与 numpy 实现结果不一致"


def test_blf_fallback_without_c_extension(monkeypatch):
    """原生扩展不可用时，extract_frames 自动回退 numpy 实现。"""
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


def test_asc_native_extension_matches_python_can():
    """ASC Rust 原生扩展与 python-can 逐字段一致（抽样对照，257 万帧全量已手动验证）。"""
    import numpy as np
    import can
    from shiftscope.ingest import asc_fast

    if asc_fast._C_EXT is None:
        pytest.skip("ASC Rust 原生扩展不可用（先运行 python build_native.py）")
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


def test_asc_python_fast_fallback_matches_python_can():
    """无原生扩展时纯 Python/numpy 快速路径与 python-can 严格逐帧等价，且拒绝 FD/远程帧。"""
    import numpy as np
    import can
    from shiftscope.ingest import asc_fast

    p = str(data_path("asc/自学习三.asc"))
    if not os.path.exists(p):
        pytest.skip("ASC 测试数据不可用")
    assert asc_fast.supported(p)
    f, ts, dmat, dlen = asc_fast.extract_frames(p)
    msgs = []
    with can.ASCReader(p) as reader:
        for m in reader:
            msgs.append(m)
    assert len(f) == len(msgs)
    assert np.array_equal(f, [m.arbitration_id for m in msgs])
    assert np.array_equal(ts, [m.timestamp for m in msgs])
    assert np.array_equal(dlen, [len(m.data) for m in msgs])
    for i in range(0, len(msgs), max(1, len(msgs) // 200)):
        assert dmat[i, :dlen[i]].tobytes() == bytes(msgs[i].data)

    # 出现 CAN FD / 远程帧时必须拒绝快速路径，交由 python-can 兜底
    with pytest.raises(asc_fast.ASCFastError):
        asc_fast._extract_frames_py(
            "0.000000 2 18fe5be8x Rx d 8 57 ff ff 7d 7d ff 04 ff\n"
            "0.001000 2 18fe5be8x Rx r 8\n"
        )


def test_dbc_parsed_once_per_session(monkeypatch):
    """同一 DBC 在多次加载中只解析一次：命中 _DBC_CACHE 文件签名缓存。"""
    import cantools.database
    from shiftscope.ingest import can_source as cs

    dbc = str(DBC)
    if not DBC.exists():
        pytest.skip("DBC 测试数据不可用")
    cs._DBC_CACHE.clear()
    msgs1 = cs._load_dbc_messages([dbc])
    assert len(msgs1) > 0

    def boom(*a, **k):
        raise AssertionError("DBC 被重复解析")

    monkeypatch.setattr(cantools.database, "load_file", boom)
    msgs2 = cs._load_dbc_messages([dbc])
    assert msgs2 is not None
    assert len(msgs2) == len(msgs1)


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
    """同一报文的多个信号共享去重帧，各自只解自己一列，逐值等于整报文解码参考。"""
    import numpy as np

    from shiftscope.ingest import blf_fast, open_any
    from shiftscope.ingest import can_source as cs
    from shiftscope.ingest.can_source import _load_dbc_messages
    from shiftscope.ingest.values import sort_and_dedupe

    p = _blf_path()
    dbc = DATA_ROOT / "dbc" / "T1项目CAN通讯矩阵V4.5-MTCU.dbc"
    if not p or not dbc.exists():
        pytest.skip("BLF/DBC 测试数据不可用")
    dbc = str(dbc)
    names = ("ETC2_T1_TrsmCurrGr", "ETC2_T1_TrsmSeldGr")

    calls = []
    orig = cs._CanSignalLoader._unique_from_frame_arrays

    def wrapped(self, *args, **kwargs):
        calls.append(args)
        return orig(self, *args, **kwargs)

    monkeypatch.setattr(cs._CanSignalLoader, "_unique_from_frame_arrays", wrapped)
    rec = open_any(p, dbc_paths=[dbc]).recordings[0]
    a = rec.get(names[0])
    b = rec.get(names[1])
    assert calls and len(calls) == 1, "同报文第二个信号应复用按索引读出的去重帧，不再重复读帧去重"
    assert len(a) and len(b)
    assert set(rec._cache) == set(names)

    # 参考：整报文 message.decode 逐帧取同名信号
    msg = next(
        m for m in _load_dbc_messages([dbc]).values()
        if any(s.name == names[0] for s in m.signals)
    )
    fids, ts, datas, dlen = blf_fast.extract_frames(p)
    sel = np.flatnonzero(fids == msg.frame_id)
    for name, got in ((names[0], a), (names[1], b)):
        rt, rv = [], []
        for i in sel:
            try:
                d = msg.decode(datas[i, : dlen[i]].tobytes(), decode_choices=False)
            except Exception:
                continue
            if name in d:
                rt.append(float(ts[i]))
                rv.append(float(d[name]))
        ref_t, ref_v = sort_and_dedupe(rt, rv)
        assert len(got) == len(ref_t)
        assert np.allclose(got.t, ref_t)
        assert np.allclose(got.v, ref_v)


def test_can_single_signal_decode_matches_full_decode_on_huge_message():
    """253 信号的大报文：单信号解码与整报文解码逐值一致（只解请求的那一列）。"""
    import numpy as np

    from shiftscope.ingest import blf_fast, open_any
    from shiftscope.ingest.can_source import _load_dbc_messages
    from shiftscope.ingest.values import sort_and_dedupe

    p = _blf_path()
    dbc = DATA_ROOT / "dbc" / "T1项目CAN通讯矩阵V4.5-MTCU.dbc"
    if not p or not dbc.exists():
        pytest.skip("BLF/DBC 测试数据不可用")
    dbc = str(dbc)
    msg_by_id = _load_dbc_messages([dbc])
    fids, ts, datas, dlen = blf_fast.extract_frames(p)
    # 选测试 BLF 中真实出现、且所属报文信号数最多的那个信号
    counts = np.unique(fids, return_counts=True)
    present = dict(zip(counts[0].tolist(), counts[1].tolist()))
    cand = [m for m in msg_by_id.values() if m.frame_id in present]
    msg = max(cand, key=lambda m: len(m.signals))
    assert len(msg.signals) > 100, "测试数据应覆盖超大报文"
    name = msg.signals[0].name
    rec = open_any(p, dbc_paths=[dbc]).recordings[0]
    # 导出名：多条报文同名信号带「报文名.」前缀（与 can_source 一致）
    from shiftscope.ingest.can_source import _export_signal_names

    export = _export_signal_names(msg_by_id)[(msg.frame_id, name)]
    got = rec.get(export)

    sel = np.flatnonzero(fids == msg.frame_id)
    rt, rv = [], []
    for i in sel:
        try:
            d = msg.decode(datas[i, : dlen[i]].tobytes(), decode_choices=False)
        except Exception:
            continue
        if name in d:
            rt.append(float(ts[i]))
            rv.append(float(d[name]))
    ref_t, ref_v = sort_and_dedupe(rt, rv)
    assert len(got) == len(ref_t) > 0
    assert np.allclose(got.t, ref_t)
    assert np.allclose(got.v, ref_v)


def test_can_multiplexed_message_decodes_via_full_path():
    """多路复用报文：不能套单信号格式，按复用器选择信号组的整报文路径解码。"""
    import numpy as np
    import cantools

    from shiftscope.ingest import can_source as cs

    db = cantools.database.load_string(
        'VERSION ""\n\nNS_ :\n\tNS_DESC_\n\nBS_:\n\nBU_: ECU\n\n'
        'BO_ 256 MuxMsg: 8 ECU\n'
        ' SG_ Mux M : 0|8@1+ (1,0) [0|255] "" ECU\n'
        ' SG_ SigA m0 : 8|8@1+ (1,0) [0|255] "" ECU\n'
        ' SG_ SigB m1 : 8|16@1+ (0.1,0) [0|6553] "" ECU\n',
        database_format="dbc",
    )
    msg = db.messages[0]
    assert msg.is_multiplexed()
    raw0 = msg.encode({"Mux": 0, "SigA": 42})
    raw1 = msg.encode({"Mux": 1, "SigB": 1234})
    payloads, lens = [raw0, raw1], np.array([len(raw0), len(raw1)], dtype=np.int64)
    got_a = cs._CanSignalLoader._decode_signal_column(msg, "SigA", payloads, lens)
    got_b = cs._CanSignalLoader._decode_signal_column(msg, "SigB", payloads, lens)
    assert got_a[0] == 42.0 and np.isnan(got_a[1])
    assert np.isnan(got_b[0]) and abs(got_b[1] - 1234.0) < 1e-9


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


def test_can_open_many_catalog_mode_scans_only_and_decodes_on_demand():
    """目录模式加载：只扫描建索引，不解码任何信号；取信号时才按索引解码并缓存。"""
    from shiftscope.ingest import open_many
    from shiftscope.ingest import can_source as cs

    p = _blf_path()
    dbc = str(DBC)
    if not p or not DBC.exists():
        pytest.skip("BLF/DBC 测试数据不可用")
    cs._frame_cache_reset()
    b = open_many([p, p], dbc_paths=[dbc])
    assert len(b.recordings) == 2
    r0, r1 = b.recordings
    n_sig = len(r0.catalog)
    # 加载阶段不缓存任何信号、不读全文件帧数组
    assert len(r0._cache) == 0 and len(r1._cache) == 0
    assert r0.cache_misses == 0 and r1.cache_misses == 0
    assert not r0._loader.frames_loaded and not r1._loader.frames_loaded
    # 扫描索引已就绪，目录统计直接来自扫描结果
    assert r0._loader.frame_index_loaded and r1._loader.frame_index_loaded
    m0 = next(m for m in r0.catalog if m.sample_count > 0)
    m1 = next(m for m in r1.catalog if m.name == m0.name)
    assert m1.sample_count == m0.sample_count and m1.t_min == m0.t_min
    # 取信号时按索引只读目标报文帧并解码，结果缓存进 Recording
    s0 = r0.get(m0.name)
    assert len(s0) > 0 and r0.get(m0.name) is s0 and r0.cache_misses == 1
    assert not r0._loader.frames_loaded  # 没有回退到整文件读帧
    s1 = r1.get(m1.name)
    assert len(s1) == len(s0)
    assert cs.frame_cache_stats()["misses"] == 0


def test_can_open_many_eager_option_still_decodes_all_signals():
    """eager=True 保留给工具/测试：加载阶段解出全部信号并释放帧数组。"""
    from shiftscope.ingest import open_many
    from shiftscope.ingest import can_source as cs

    p = _blf_path()
    dbc = str(DBC)
    if not p or not DBC.exists():
        pytest.skip("BLF/DBC 测试数据不可用")
    cs._frame_cache_reset()
    b = open_many([p, p], dbc_paths=[dbc], eager=True)
    r0, r1 = b.recordings
    assert len(r0._cache) == len(r0.catalog) > 0
    assert len(r1._cache) == len(r1.catalog) > 0
    assert not r0._loader.frames_loaded and not r1._loader.frames_loaded


def test_can_open_many_lazy_option_still_available_for_internal_tests():
    """eager=False（默认）为目录扫描：不读帧数组、不缓存信号。"""
    from shiftscope.ingest import open_many

    p = _blf_path()
    dbc = str(DBC)
    if not p or not DBC.exists():
        pytest.skip("BLF/DBC 测试数据不可用")
    b = open_many([p, p], dbc_paths=[dbc], eager=False)
    r0, r1 = b.recordings
    assert not r0._loader.frames_loaded and not r1._loader.frames_loaded
    assert not r0._cache and not r1._cache


def test_default_min_phase_ms_is_8():
    from shiftscope.core import EngineConfig

    assert EngineConfig().min_phase_ms == 8.0
