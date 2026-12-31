"""Rust 原生扩展（native/）与纯 Python / cantools 参考实现的等价性测试。

Rust 扩展缺失时整组跳过（运行时本来就会自动回退纯 Python 实现）。
"""
from __future__ import annotations

import os

import numpy as np
import pytest

from _data import data_path

try:
    from shiftscope.ingest import _shiftscope_native as NATIVE
except Exception:  # pragma: no cover - 取决于本地是否编译
    NATIVE = None

pytestmark = pytest.mark.skipif(NATIVE is None, reason="Rust 原生扩展未编译（python build_native.py）")


def _allclose_nan(a: np.ndarray, b: np.ndarray) -> bool:
    return a.shape == b.shape and np.array_equal(a, b, equal_nan=True)


def test_native_blf_parse_matches_numpy_path():
    from shiftscope.ingest import blf_fast

    p = str(data_path("blf/CANFDDTU_CAN-MERGE_2026-11-26_09-31-12.BLF", extract=True))
    if not os.path.exists(p):
        pytest.skip("BLF 测试数据不可用")
    containers, cnt = blf_fast._read_containers(p)
    py = blf_fast._extract_from_containers(containers, cnt, use_c=False)
    rs = blf_fast._extract_from_containers(containers, cnt, use_c=True)
    assert NATIVE is not None and len(rs[0]) > 0
    for i, name in enumerate(("fids", "timestamps", "data", "lengths")):
        a, b = py[i], rs[i]
        if a.ndim == 2:
            # 数据矩阵可能按各自最大宽度分配，只比较有效列
            assert a.shape[0] == b.shape[0]
            w = a.shape[1]
            assert np.array_equal(a, b[:, :w]) and not b[:, w:].any(), name
        else:
            assert _allclose_nan(np.asarray(a, dtype=np.float64), np.asarray(b, dtype=np.float64)), name


def test_native_asc_parse_matches_python_path():
    from shiftscope.ingest import asc_fast

    p = str(data_path("asc/ND02513_20261201_083339_277_002.asc", extract=True))
    if not os.path.exists(p):
        pytest.skip("ASC 测试数据不可用")
    assert asc_fast.supported(p)
    text = open(p, "r", encoding="utf-8", errors="replace").read()
    py = asc_fast._extract_frames_py(text)
    rs = NATIVE.asc_parse(text)
    assert len(py[0]) == len(rs[0]) > 0
    assert np.array_equal(py[0], rs[0])
    assert _allclose_nan(py[1], rs[1])
    assert np.array_equal(py[3], rs[3])
    w = py[2].shape[1]
    assert np.array_equal(py[2], rs[2][:, :w]) and not rs[2][:, w:].any()


def test_native_decode_signal_matches_cantools():
    """小端/大端、有符号/无符号、缩放、IEEE 浮点、截断帧 → 与 cantools 逐值相同。"""
    cantools = pytest.importorskip("cantools")
    from cantools.database.utils import create_encode_decode_formats, decode_data

    dbc_text = """VERSION ""

NS_ :
    CM_
    BA_DEF_
    BA_
    VAL_
    SIG_VALTYPE_

BS_:

BU_: ECU

BO_ 512 MsgA: 8 ECU
 SG_ le_unsigned : 0|12@1+ (0.25,-5) [0|1000] "" ECU
 SG_ be_unsigned : 23|8@0+ (1,0) [0|255] "" ECU
 SG_ le_signed : 24|16@1- (1,0) [-32768|32767] "" ECU
 SG_ be_signed : 47|8@0- (1,0) [-128|127] "" ECU

BO_ 513 MsgF: 8 ECU
 SG_ f32le : 0|32@1+ (1,0) [0|0] "" ECU
 SG_ f32be : 39|32@0+ (1,0) [0|0] "" ECU

SIG_VALTYPE_ 513 f32le : 1;
SIG_VALTYPE_ 513 f32be : 1;
"""
    db = cantools.database.load_string(dbc_text, database_format="dbc")
    rng = np.random.default_rng(7)
    n = 4000
    data = rng.integers(0, 256, size=(n, 8), dtype=np.uint8)
    lens = np.full(n, 8, dtype=np.int64)
    lens[::17] = 4  # 截断帧 → 位域越界，参考实现解不出记 NaN

    for msg in db.messages:
        for sig in msg.signals:
            big = sig.byte_order == "big_endian"
            off = 8 * (sig.start // 8) + (7 - sig.start % 8) if big else sig.start
            sc, of = sig.conversion.scale, sig.conversion.offset
            sc_ok = isinstance(sc, int) or (isinstance(sc, float) and sc.is_integer())
            of_ok = isinstance(of, int) or (isinstance(of, float) and of.is_integer())
            integral = bool(not sig.conversion.is_float and sc_ok and of_ok)
            col = np.asarray(
                NATIVE.decode_signal(
                    data, lens, int(msg.length), off, int(sig.length), big,
                    bool(sig.is_signed), bool(sig.conversion.is_float), integral,
                    float(sc), float(of),
                ),
                dtype=np.float64,
            )
            fmt = create_encode_decode_formats([sig], int(msg.length))
            ref = []
            for i in range(n):
                raw = data[i, : int(lens[i])].tobytes()
                try:
                    v = decode_data(raw, int(msg.length), [sig], fmt, False, True, False, True).get(sig.name)
                    ref.append(float(v) if v is not None else np.nan)
                except Exception:
                    ref.append(np.nan)
            assert np.array_equal(col, np.asarray(ref, dtype=np.float64), equal_nan=True), (
                f"{msg.name}.{sig.name}"
            )


def test_native_assemble_values_matches_python_on_rollback_and_duplicates():
    """时间轴回退/重复时：Rust 取值 + 时间选择下标与 sort_and_dedupe 逐值一致。"""
    from shiftscope.ingest import can_source as cs
    from shiftscope.ingest.values import sort_and_dedupe

    t = np.array([0.0, 0.2, 0.1, 0.2, 0.3, 0.3, 0.5, 0.7, 0.6, 0.9], dtype=np.float64)
    v = np.array([10.0, 20.0, 30.0, 40.0, 50.0, 60.0, 70.0, 80.0, 90.0, 100.0])

    class _UF:
        pass

    uf = _UF()
    uf.t = t
    plan_loader = cs._CanSignalLoader.__new__(cs._CanSignalLoader)
    plan_loader._time_plans = {}
    t_shared, idx = cs._CanSignalLoader._time_plan(plan_loader, 1, uf)
    assert idx is not None
    loc = np.arange(len(t), dtype=np.int64)
    got_v = NATIVE.assemble_values(loc, v, idx)
    ref_t, ref_v = sort_and_dedupe(t, v)
    assert np.array_equal(t_shared, ref_t)
    assert np.array_equal(got_v, ref_v)

    # 严格递增：idx 为 None，共享 t 即原始数组，按 loc 展开
    t2 = np.array([0.1, 0.2, 0.4], dtype=np.float64)
    uf2 = _UF()
    uf2.t = t2
    t_shared2, idx2 = cs._CanSignalLoader._time_plan(plan_loader, 2, uf2)
    assert idx2 is None and t_shared2 is t2
    loc2 = np.array([0, 1, 0, 2], dtype=np.int64)
    col2 = np.array([7.5, 8.5, 9.5], dtype=np.float64)
    got2 = NATIVE.assemble_values(loc2, col2, None)
    assert np.array_equal(got2, np.array([7.5, 8.5, 7.5, 9.5]))


def test_native_unique_frames_matches_python_reference():
    """Rust 唯一帧去重：分组、组内最大长度、代表负载矩阵与 Python 参考语义一致。"""
    rng = np.random.default_rng(7)
    n, row_width, width = 300, 6, 5
    data = rng.integers(0, 3, size=(n, row_width), dtype=np.uint8)
    lens = rng.integers(1, width + 1, size=n, dtype=np.int64)
    payload = np.ascontiguousarray(data[:, :width])
    loc, uniq_lens, matrix = NATIVE.unique_frames(payload, lens, width)
    loc = np.asarray(loc)
    uniq_lens = np.asarray(uniq_lens)
    norm = np.zeros((n, width), dtype=np.uint8)
    for i in range(n):
        norm[i, : lens[i]] = payload[i, : lens[i]]
    u = int(loc.max()) + 1
    assert len(uniq_lens) == u and matrix.shape == (u, width)
    seen: dict[bytes, int] = {}
    for i in range(n):
        g = int(loc[i])
        key = norm[i].tobytes()
        assert seen.setdefault(key, g) == g
        assert np.array_equal(matrix[g], norm[i])
    for g in range(u):
        rows = norm[loc == g]
        assert (rows == rows[0]).all()
        assert int(uniq_lens[g]) == int(lens[loc == g].max())


def test_native_asc_unsupported_precheck_matches_regex():
    """Rust 版 ASC 非经典帧预检与 Python 正则判定一致（含 dec/CANFD/远程/非数据帧）。"""
    from shiftscope.ingest import asc_fast as af

    samples = [
        "base dec\n",
        "base hex\n0.1 1 100 Rx d 2 00 11\n",
        "0.1 CANFD 1 Rx 1 0 8 00 11 22 33 44 55 66 77\n",
        "0.1 1 100 r\n",
        "0.1 1 100 Tx d 2 00 11\n",
        "0.1 1 100 Tx 8 00 11\n",
        "0.1 1 100 TxRq 1 2 00 11\n",
        "0.1 1 100 ErrorFrame\n",
        "  base   dec   \n",
        "0.1 1 100 Rx d 8 00 11 22 33 44 55 66 77\n",
    ]
    for s in samples:
        py_bad = bool(af._BASE_DEC_RE.search(s[:4096]) or af._UNSUPPORTED_RE.search(s))
        reason = NATIVE.asc_reject_unsupported(s)
        assert bool(reason) == py_bad, (s, reason, py_bad)


def test_native_blf_parse_file_matches_python_path():
    """Rust 文件级单遍解析（并行解压容器）与容器路径逐元素一致。"""
    from shiftscope.ingest import blf_fast

    p = str(data_path("blf/CANFDDTU_CAN-MERGE_2026-11-26_09-31-12.BLF", extract=True))
    if not os.path.exists(p):
        pytest.skip("BLF 测试数据不可用")
    containers, cnt = blf_fast._read_containers(p)
    ref = blf_fast._extract_from_containers(containers, cnt, use_c=True)
    got = NATIVE.blf_parse_file(p)
    assert len(ref[0]) == len(got[0]) > 0
    for name, a, b in zip(("fids", "timestamps", "data", "lengths"), ref, got):
        assert a.shape == b.shape, name
        assert np.array_equal(a, b), name


def test_native_asc_parse_grouped_matches_group_frames():
    """Rust ASC 按 fid 分桶与 Python _group_frames 逐值一致。"""
    from shiftscope.ingest import asc_fast, can_source as cs

    p = str(data_path("asc/ND02513_20261201_083339_277_002.asc", extract=True))
    if not os.path.exists(p):
        pytest.skip("ASC 测试数据不可用")
    with open(p, "r", encoding="utf-8", errors="replace") as fh:
        text = fh.read()
    (ef, et, ed, el), espans = cs._group_frames(*asc_fast.extract_frames(p))
    gf, gt, gd, gl, gspans = NATIVE.asc_parse_grouped(text)
    assert len(ef) == len(gf) > 0
    for a, b in zip((ef, et, ed, el), (gf, gt, gd, gl)):
        assert a.shape == b.shape and np.array_equal(a, b)
    assert gspans == espans

def test_native_blf_truncated_file_matches_python_can():
    """尾部 LOBJ/zlib 被截断时，Rust 与 python-can 都应保留已落盘的完整帧。"""
    import can

    from shiftscope.ingest import blf_fast

    p = str(data_path("blf/CANFDDTU_CAN-MERGE_2026-11-26_13-19-19.BLF", extract=True))
    if not os.path.exists(p):
        pytest.skip("BLF 测试数据不可用")
    got = NATIVE.blf_parse_file(p)
    msgs = list(can.BLFReader(p))
    assert len(got[0]) == len(msgs) > 0
    ref_fids = np.array([m.arbitration_id for m in msgs], dtype=np.int64)
    ref_ts = np.array([m.timestamp for m in msgs], dtype=np.float64)
    ref_len = np.array([len(m.data) for m in msgs], dtype=np.int64)
    ref_data = np.zeros((len(msgs), 64), dtype=np.uint8)
    for i, m in enumerate(msgs):
        ref_data[i, :len(m.data)] = np.frombuffer(bytes(m.data), dtype=np.uint8)
    for a, b in zip(got, (ref_fids, ref_ts, ref_data, ref_len)):
        assert np.array_equal(a, b)
    out = blf_fast.extract_frames(p)
    assert np.array_equal(out[0], ref_fids)


def test_native_blf_frame_index_read_matches_full_parse():
    """BLF 帧索引：按报文只读目标容器的帧，与全量解析逐帧一致（fid/ts/data/len）。"""
    from shiftscope.ingest import frame_index

    p = str(data_path("blf/CANFDDTU_CAN-MERGE_2026-11-26_09-31-12.BLF", extract=True))
    if not os.path.exists(p):
        pytest.skip("BLF 测试数据不可用")
    idx = frame_index.build_index(p, "blf")
    assert idx is not None and idx.n_frames > 0
    full = NATIVE.blf_parse_file(p)
    assert idx.n_frames == int(full[0].size)
    # 取出现帧数最多与最少的两个报文验证
    fids_sorted = sorted(idx._spans, key=lambda f: idx._spans[f][1])
    for fid in {fids_sorted[0], fids_sorted[-1], fids_sorted[len(fids_sorted) // 2]}:
        fc, fi = idx.blf_positions(fid)
        got = NATIVE.blf_read_fid(
            p,
            np.ascontiguousarray(idx.c_off, dtype=np.uint64),
            np.ascontiguousarray(idx.c_len, dtype=np.uint64),
            np.ascontiguousarray(idx.c_method, dtype=np.uint8),
            np.ascontiguousarray(fc, dtype=np.uint32),
            np.ascontiguousarray(fi, dtype=np.uint32),
        )
        sel = np.flatnonzero(full[0] == fid)
        assert np.array_equal(got[0], full[0][sel])
        assert np.array_equal(got[1], full[1][sel])
        assert np.array_equal(got[3], full[3][sel])
        w = int(full[3][sel].max()) if sel.size else 0
        assert np.array_equal(got[2][:, :w], full[2][sel][:, :w])


def test_native_asc_frame_index_read_matches_full_parse():
    """ASC 帧索引：按报文行偏移只读该报文的行，与全量解析逐帧一致。"""
    from shiftscope.ingest import frame_index

    p = str(data_path("asc/自学习三.asc", extract=True))
    if not os.path.exists(p):
        pytest.skip("ASC 测试数据不可用")
    idx = frame_index.build_index(p, "asc")
    if idx is None:
        pytest.skip("ASC 不支持索引快路径")
    with open(p, "r", encoding="utf-8", errors="replace") as fh:
        full = NATIVE.asc_parse(fh.read())
    assert idx.n_frames == int(full[0].size)
    fids_sorted = sorted(idx._spans, key=lambda f: idx._spans[f][1])
    for fid in {fids_sorted[0], fids_sorted[-1], fids_sorted[len(fids_sorted) // 2]}:
        offs = idx.asc_offsets(fid)
        got = NATIVE.asc_read_at(p, np.ascontiguousarray(offs, dtype=np.uint64))
        sel = np.flatnonzero(full[0] == fid)
        assert np.array_equal(got[0], full[0][sel])
        assert np.array_equal(got[1], full[1][sel])
        assert np.array_equal(got[3], full[3][sel])
        w = int(full[3][sel].max()) if sel.size else 0
        assert np.array_equal(got[2][:, :w], full[2][sel][:, :w])
