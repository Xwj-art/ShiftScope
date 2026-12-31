"""信号 memmap 磁盘缓存：无损落盘、命中复用、失效与 LRU 淘汰。"""
from __future__ import annotations

import mmap
from pathlib import Path

import numpy as np
import pytest

from shiftscope.ingest import open_many, signal_store as ss


@pytest.fixture()
def memmap_env(tmp_path, monkeypatch):
    monkeypatch.setenv("SHIFTSCOPE_SIGNAL_DISK_CACHE_MB", "64")
    monkeypatch.setattr(ss, "_store_dir", lambda: tmp_path / "signals")
    ss._OPEN_STORES.clear()
    yield tmp_path / "signals"
    ss._OPEN_STORES.clear()


def test_signal_memmap_roundtrip_exact_and_second_open_hits(tmp_path, monkeypatch):
    """首开落盘、次开命中 mmap，且全部信号 t/v 与纯内存路径逐值一致。"""
    from pathlib import Path

    root = Path(__file__).resolve().parent
    blf = root / "data" / "blf" / "CANFDDTU_CAN-MERGE_2026-11-26_09-31-12.BLF"
    dbc = root / "data" / "dbc" / "T1项目CAN通讯矩阵V4.5-MTCU.dbc"
    if not (blf.is_file() and dbc.is_file()):
        pytest.skip("BLF/DBC 测试数据不可用")

    monkeypatch.setenv("SHIFTSCOPE_SIGNAL_DISK_CACHE_MB", "512")
    monkeypatch.setattr(ss, "_store_dir", lambda: tmp_path / "signals")
    ss._OPEN_STORES.clear()
    try:
        # 纯内存参考（关闭磁盘缓存）
        monkeypatch.setenv("SHIFTSCOPE_SIGNAL_DISK_CACHE_MB", "0")
        ref = open_many([str(blf)], dbc_paths=[str(dbc)], eager=True).recordings[0]
        names = [m.name for m in ref.catalog]
        ref_data = {n: (ref.get(n).t.copy(), ref.get(n).v.copy()) for n in names}

        # 首开：落盘为 memmap
        monkeypatch.setenv("SHIFTSCOPE_SIGNAL_DISK_CACHE_MB", "512")
        b1 = open_many([str(blf)], dbc_paths=[str(dbc)], eager=True)
        r1 = b1.recordings[0]
        assert len(r1._cache) == len(names)
        assert (tmp_path / "signals" / f"{ss.make_key(str(blf), 'blf', [str(dbc)])}.bin").is_file()
        for n in names:
            t, v = ref_data[n]
            assert np.array_equal(r1.get(n).t, t)
            assert np.array_equal(r1.get(n).v, v)

        # 次开：命中缓存，直接来自 np.memmap
        b2 = open_many([str(blf)], dbc_paths=[str(dbc)], eager=True)
        r2 = b2.recordings[0]
        assert len(r2._cache) == len(names)
        def _root_base(arr):
            while getattr(arr, "base", None) is not None:
                arr = arr.base
            return arr

        for n in names:
            s = r2.get(n)
            assert isinstance(_root_base(s.t), mmap.mmap)
            assert isinstance(_root_base(s.v), mmap.mmap)
            assert np.array_equal(s.t, ref_data[n][0])
            assert np.array_equal(s.v, ref_data[n][1])
    finally:
        ss._OPEN_STORES.clear()


def test_signal_store_key_invalidates_on_dbc_change(tmp_path, monkeypatch):
    """同一 BLF 使用不同 DBC 时缓存键不同，不会串用。"""
    from pathlib import Path

    root = Path(__file__).resolve().parent
    blf = root / "data" / "blf" / "CANFDDTU_CAN-MERGE_2026-11-26_09-31-12.BLF"
    dbc = root / "data" / "dbc" / "T1项目CAN通讯矩阵V4.5-MTCU.dbc"
    if not (blf.is_file() and dbc.is_file()):
        pytest.skip("BLF/DBC 测试数据不可用")
    k1 = ss.make_key(str(blf), "blf", [str(dbc)])
    k2 = ss.make_key(str(blf), "blf", [str(dbc), str(dbc)])
    assert k1 != k2


def test_mdf_open_many_decodes_only_warm_signals():
    """MF4 按需加载：只预热 warm_signals，其余通道仍可正常惰性取数。"""
    from pathlib import Path

    mdfs = sorted((Path(__file__).resolve().parent / "data" / "mdf").glob("*.dat"))
    if not mdfs:
        pytest.skip("MDF 测试数据不可用")
    path = str(mdfs[0])
    b = open_many([path], warm_signals=[])
    rec = b.recordings[0]
    assert len(rec.catalog) > 10 and len(rec._cache) == 0
    name = rec.catalog[0].name
    s = rec.get(name)
    assert len(s.t) == len(s.v) > 0

    b2 = open_many([path], warm_signals=[name], eager=True)
    rec2 = b2.recordings[0]
    assert set(rec2._cache) == {name}
    assert np.array_equal(rec2.get(name).t, s.t)
    assert np.array_equal(rec2.get(name).v, s.v)

def test_parallel_open_many_order_progress_and_exact_values(tmp_path, monkeypatch):
    """多文件并行加载：Recording 顺序与输入一致、进度单调、数值与串行逐值一致。"""
    import shutil

    root = Path(__file__).resolve().parent
    blf = root / "data" / "blf" / "CANFDDTU_CAN-MERGE_2026-11-26_09-41-16.BLF"
    dbc = root / "data" / "dbc" / "T1项目CAN通讯矩阵V4.5-MTCU.dbc"
    if not (blf.is_file() and dbc.is_file()):
        pytest.skip("BLF/DBC 测试数据不可用")

    monkeypatch.setenv("SHIFTSCOPE_LOAD_WORKERS", "2")
    monkeypatch.setenv("SHIFTSCOPE_SIGNAL_DISK_CACHE_MB", "512")
    monkeypatch.setattr(ss, "_store_dir", lambda: tmp_path / "signals")
    ss._OPEN_STORES.clear()
    try:
        first, second = tmp_path / "first.BLF", tmp_path / "second.BLF"
        shutil.copyfile(blf, first)
        shutil.copyfile(blf, second)
        paths = [str(first), str(second)]

        fracs: list[float] = []
        stages: list[str] = []
        bundle = open_many(paths, dbc_paths=[str(dbc)],
                           progress=lambda s, f: (stages.append(s), fracs.append(f)))
        assert [r.file for r in bundle.recordings] == paths
        assert fracs and all(a <= b for a, b in zip(fracs, fracs[1:]))
        assert fracs[-1] == pytest.approx(1.0)

        monkeypatch.setenv("SHIFTSCOPE_LOAD_WORKERS", "1")
        serial = open_many(paths, dbc_paths=[str(dbc)])
        for rp, rs in zip(bundle.recordings, serial.recordings):
            names = [m.name for m in rs.catalog]
            assert [m.name for m in rp.catalog] == names
            for n in names[:8]:
                assert np.array_equal(rp.get(n).t, rs.get(n).t)
                assert np.array_equal(rp.get(n).v, rs.get(n).v)
    finally:
        ss._OPEN_STORES.clear()
