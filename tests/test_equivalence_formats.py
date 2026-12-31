"""等价类参考数据（tests/data/ref）回归测试。

参考数据由 scripts/gen_equivalence_data.py 生成，结构与比例来自
scripts/profile_real_data.py 对用户真实数据的画像；这些用例确认每类
格式在各类等价分支上的解析行为，并标记已知的加载/目录问题（xfail）。
"""
from __future__ import annotations

import os

import numpy as np
import pytest

from _data import DATA_ROOT

REF = DATA_ROOT / "ref"
DBC_KT5P = DATA_ROOT / "dbc" / "EP35D4_KT5P_DFCV.dbc"
DBC_KL = DATA_ROOT / "dbc" / "EP35D4_KL_V6(1).dbc"


def _need(*names: str) -> list[str]:
    paths = [str(REF / n) for n in names]
    for p in paths:
        if not os.path.exists(p):
            pytest.skip(f"等价类参考数据缺失: {p}（先运行 scripts/gen_equivalence_data.py）")
    return paths


# ---------------------------------------------------------------------------
# ASC
# ---------------------------------------------------------------------------


def test_ref_asc_nd_like_matches_python_can():
    """ND 大文件类（含 ErrorFrame/重复与回退时间戳/混合标准帧）逐帧等价 python-can。"""
    import can

    from shiftscope.ingest import asc_fast

    (p,) = _need("asc_nd_like.asc")
    assert asc_fast.supported(p)
    f, ts, dmat, dlen = asc_fast.extract_frames(p)
    msgs = list(can.ASCReader(p))
    assert len(f) == len(msgs) == 51200
    assert np.array_equal(f, [m.arbitration_id for m in msgs])
    assert np.array_equal(ts, [m.timestamp for m in msgs])
    assert np.array_equal(dlen, [len(m.data) for m in msgs])
    for i, m in enumerate(msgs):
        assert dmat[i, : dlen[i]].tobytes() == bytes(m.data)
    # 等价类覆盖：既有 ErrorFrame 占位帧，又有标准帧与扩展帧
    assert (dlen == 0).any()
    assert ((f < 0x800) & (dlen > 0)).any()
    assert (f > 0x10000).any()


def test_ref_asc_boundary_classes_fall_back_to_python_can():
    """FD/远程帧/base dec 边界类必须拒绝快速路径并回退 python-can（结果一致）。"""
    import can

    from shiftscope.ingest import asc_fast
    from shiftscope.ingest.can_source import _read_frames

    fd, remote, dec = _need(
        "asc_fd_boundary.asc", "asc_remote_boundary.asc", "asc_dec_boundary.asc"
    )
    assert not asc_fast.supported(fd)
    assert not asc_fast.supported(remote)
    for p in (fd, remote, dec):
        with pytest.raises(asc_fast.ASCFastError):
            asc_fast.extract_frames(p)

    msgs = list(can.ASCReader(fd))
    assert [m.arbitration_id for m in msgs] == [0x123, 0x124, 0x125]
    assert [m.is_fd for m in msgs] == [False, True, False]

    msgs = list(can.ASCReader(remote))
    assert [m.is_remote_frame for m in msgs] == [False, True]

    # _read_frames 对不支持类型自动回退 python-can
    f, ts, datas, dlen = _read_frames(fd, "asc")
    assert f.tolist() == [0x123, 0x124, 0x125]


def test_ref_asc_local_fast_path_classes():
    """2 通道小文件类（全扩展帧、Rx/Tx 混合）快速路径结果与 python-can 一致。"""
    import can

    from shiftscope.ingest import asc_fast

    rx, tx = _need("asc_2ch_rx.asc", "asc_2ch_tx.asc")
    for p in (rx, tx):
        assert asc_fast.supported(p)
        f, ts, dmat, dlen = asc_fast.extract_frames(p)
        msgs = list(can.ASCReader(p))
        assert len(f) == len(msgs) == 16384
        assert np.array_equal(f, [m.arbitration_id for m in msgs])
        assert np.array_equal(ts, [m.timestamp for m in msgs])
        # 小文件类全为扩展帧（真实数据里这些 ID 均带 x 后缀，数值可小于 0x800）
        assert all(m.is_extended_id for m in msgs)
        assert len(set(f.tolist())) <= 16
        assert all(f >= 0x200)
    # tx 文件含 Tx 方向帧；rx 文件不含
    with open(rx, "r", encoding="utf-8") as fh:
        assert " Tx " not in fh.read()
    with open(tx, "r", encoding="utf-8") as fh:
        assert " Tx " in fh.read()


def test_ref_asc_multi_keeps_signals_unique_to_later_file():
    from shiftscope.ingest import open_many

    rx, tx = _need("asc_2ch_rx.asc", "asc_2ch_tx.asc")
    dbc = [str(DBC_KL)]
    alone = open_many([tx], dbc_paths=dbc).recordings[0]
    multi = open_many([rx, tx], dbc_paths=dbc).recordings
    later_catalog = {m.name for m in multi[1].catalog}
    alone_catalog = {m.name for m in alone.catalog}
    missing = alone_catalog - later_catalog
    assert not missing, f"多文件加载漏掉后文件独有信号: {sorted(missing)[:6]}"


# ---------------------------------------------------------------------------
# MDF3
# ---------------------------------------------------------------------------


def test_ref_mdf3_structure_and_enum_conversion():
    """参考 MDF3 复现真实文件的结构比例：8 组、365 通道大组、76 枚举通道。"""
    import asammdf
    from shiftscope.ingest import mdf_source

    (p,) = _need("mdf3_real_like.dat")
    mdf = asammdf.MDF(p)
    assert len(mdf.groups) == 8
    assert [len(g.channels) for g in mdf.groups] == [3, 2, 2, 2, 11, 365, 2, 2]
    cycles = [g.channel_group.cycles_nr for g in mdf.groups]
    assert cycles == [2, 9, 0, 0, 230, 1664, 46, 46]

    rec = mdf_source.open_mdf(p).recordings[0]
    enum_metas = [m for m in rec.catalog if m.value_codes]
    # 76 个 TABX 枚举通道（\XCP:1 别名已去重）
    assert len(enum_metas) == 76
    meta = enum_metas[0]
    assert meta.value_codes
    series = rec.get(meta.name)
    assert len(series) == 1664
    texts = {t for t, _ in meta.value_codes}
    got_texts = {v.decode() if isinstance(v, (bytes, bytearray)) else str(v) for v in series.v}
    assert got_texts <= texts and got_texts, "枚举值应落在转换表内"


def test_ref_mdf3_catalog_has_no_alias_duplicates():
    from shiftscope.ingest import mdf_source

    (p,) = _need("mdf3_real_like.dat")
    rec = mdf_source.open_mdf(p).recordings[0]
    names = [m.name for m in rec.catalog]
    dup_pairs = [n for n in names if n.endswith("\\XCP:1") and n[:-6] in names]
    assert not dup_pairs, f"目录里存在 {len(dup_pairs)} 个重复别名通道"
    assert not any(n.startswith("$") for n in names), "目录不应包含 $ 元数据通道"
    assert len(names) == 376


def test_ref_mdf3_open_reads_only_metadata(monkeypatch):
    """打开 MDF3 只读组头 + master 首尾两采样，不把整组数据读入常驻。"""
    import asammdf
    from shiftscope.ingest import mdf_source

    (p,) = _need("mdf3_real_like.dat")
    calls = []
    orig = asammdf.MDF.get_master

    def spy(self, index, *args, **kwargs):
        calls.append((index, kwargs.get("record_count"), kwargs.get("record_offset")))
        return orig(self, index, *args, **kwargs)

    monkeypatch.setattr(asammdf.MDF, "get_master", spy)
    rec = mdf_source.open_mdf(p).recordings[0]
    # 每个非空组最多两次 master 读取（首尾各 1 个采样）
    assert calls and all(c[1] == 1 for c in calls), f"存在整组读取: {calls}"
    assert len(rec.catalog) == 376
    val = rec.get(rec.catalog[0].name)
    assert len(val) >= 0


# ---------------------------------------------------------------------------
# CSV
# ---------------------------------------------------------------------------


def test_ref_csv_sparse_35d_like():
    """35D 稀疏 CSV：4 列、每行仅 1 个信号有值（2/3 空），ffill 后各信号铺满全时间轴。"""
    import csv

    from shiftscope.ingest.text_source import open_text

    (p,) = _need("csv_sparse_01.csv")
    with open(p, "r", encoding="utf-8", newline="") as fh:
        rows = list(csv.reader(fh))
    n_rows = len(rows) - 1
    assert len(rows[0]) == 4
    empty = sum(1 for r in rows[1:] for v in r[1:] if v == "")
    assert abs(empty / (n_rows * 3) - 2 / 3) < 0.01

    rec = open_text(p, "csv").recordings[0]
    assert len(rec.catalog) == 3
    names = [m.name for m in rec.catalog]
    assert names[0].startswith("EP35D4_KL_V6::TS1_TCU::TS1_TC1_shiftgeartarget")
    assert names[2].endswith("TS6_TCU_motor_Curret_Gear[rpm]")
    expect_vals = [
        {-1.0, 0.0, 1.0, 2.0},
        {0.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 9.0},
        {-2.0, -1.0, 0.0, 1.0, 2.0, 9.0},
    ]
    first_valid = []
    for col in range(1, 4):
        first_valid.append(next(i for i, r in enumerate(rows[1:]) if r[col] != ""))
    for meta, exp, first in zip(rec.catalog, expect_vals, first_valid):
        s = rec.get(meta.name)
        # 列首缺失不外推：信号从自己首个有效采样开始，之后 ffill 铺满
        assert meta.sample_count == n_rows - first
        assert set(float(v) for v in meta.observed_values) == exp
        assert s.v.dtype == np.float64
        assert np.all(np.diff(s.t) > 0)
    # 第一列信号从自己的首个有效值开始（列首缺失不外推）
    s0 = rec.get(names[0])
    assert s0.v[0] in {-1.0, 0.0, 1.0, 2.0}


def test_ref_csv_boundary_classes():
    """稠密数值 / 字符串枚举 / 缺失 token / 乱序重复时间 / GBK 编码。"""
    from shiftscope.ingest.text_source import open_text

    dense, enum, miss, unsorted, gbk = _need(
        "csv_dense_numeric.csv", "csv_enum_strings.csv", "csv_missing_tokens.csv",
        "csv_unsorted_dup.csv", "csv_gbk.csv",
    )

    rec = open_text(dense, "csv").recordings[0]
    assert [m.name for m in rec.catalog] == ["Speed", "Accel", "State"]
    assert all(m.sample_count == 2048 for m in rec.catalog)
    assert all(rec.get(m.name).v.dtype == np.float64 for m in rec.catalog)

    rec = open_text(enum, "csv").recordings[0]
    gear = rec.get("GearName")
    assert set(str(v) for v in np.unique(gear.v)) <= {"Off", "Idle", "Drive", "Reverse"}
    assert rec.get("Mode").v.dtype == object

    rec = open_text(miss, "csv").recordings[0]
    for name in ("A", "B"):
        s = rec.get(name)
        assert s.v.dtype == np.float64 and len(s) > 0
        assert np.all(np.diff(s.t) > 0)

    rec = open_text(unsorted, "csv").recordings[0]
    for m in rec.catalog:
        s = rec.get(m.name)
        assert np.all(np.diff(s.t) > 0)
    # 重复时间戳保留最后值：A 列最后一行值 511 应可见（在 511 的去重时间点上）
    a_vals = rec.get("A").v
    assert 511.0 in a_vals

    rec = open_text(gbk, "csv").recordings[0]
    assert [m.name for m in rec.catalog] == ["目标档位", "当前档位"]
    assert set(rec.get("目标档位").v.tolist()) == {0.0, 1.0, 2.0}
