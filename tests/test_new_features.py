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
