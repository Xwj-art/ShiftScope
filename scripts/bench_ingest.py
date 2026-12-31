#!/usr/bin/env python3
"""CSV/ASCI 解析与列式缓存压力测试（可反复运行，不污染真实缓存）。

用途
----
- 压测 PyArrow 唯一解析引擎解析大 CSV/ASCI 的耗时与内存；
- 验证列式缓存：首次打开写缓存、二次命中只读 manifest、按信号惰性加载；
- 压测 ASC 批量解析（C 扩展 / 纯 Python 快速路径），可选对比 python-can。

示例
----
    # 默认：40 万行 × 100 列 CSV，Arrow 解析 + 列式缓存 + 按需加载
    .venv/Scripts/python scripts/bench_ingest.py

    # 追加 100 万帧 ASC 解析压测（--with-can 同时跑 python-can 对照）
    .venv/Scripts/python scripts/bench_ingest.py --asc-frames 1000000 --with-can

    # 保留生成的文件用于反复测试
    .venv/Scripts/python scripts/bench_ingest.py --workdir D:/tmp/shiftscope_bench --keep

所有临时文件默认放在系统临时目录，结束后自动清理；列式缓存目录被重定向到
``<workdir>/cache``，不会写入用户真实缓存。
"""
from __future__ import annotations

import argparse
import gc
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

import numpy as np  # noqa: E402

import shiftscope.ingest.cache as cache_mod  # noqa: E402
from shiftscope.ingest import open_any  # noqa: E402


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------


def rss_mb() -> float | None:
    """当前进程 RSS（MB）。psutil 优先，没有则用标准库近似。"""
    try:
        import psutil

        return psutil.Process().memory_info().rss / 1e6
    except Exception:
        pass
    try:
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes

            class _PMC(ctypes.Structure):
                _fields_ = [
                    ("cb", wintypes.DWORD),
                    ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            pmc = _PMC()
            pmc.cb = ctypes.sizeof(_PMC)
            h = ctypes.windll.kernel32.GetCurrentProcess()
            if ctypes.windll.psapi.GetProcessMemoryInfo(
                h, ctypes.byref(pmc), pmc.cb
            ):
                return pmc.WorkingSetSize / 1e6
        else:
            import resource

            return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0
    except Exception:
        return None
    return None


def _fmt_rss(base: float | None) -> str:
    cur = rss_mb()
    if cur is None or base is None:
        return "rss n/a"
    return f"rss {cur - base:+.0f}MB"


def dir_size_mb(path: Path) -> float:
    total = 0
    for p in path.rglob("*"):
        try:
            if p.is_file():
                total += p.stat().st_size
        except OSError:
            pass
    return total / 1e6


# ---------------------------------------------------------------------------
# 合成数据生成
# ---------------------------------------------------------------------------


def gen_csv(path: str, rows: int, cols: int, seed: int = 0) -> None:
    """生成 rows × cols 的 CSV：time + (cols-2) 个整数数值列 + 1 个字符串 State 列。"""
    if cols < 3:
        raise SystemExit("--cols 至少为 3（time + 1 数值列 + State）")
    n_num = cols - 2
    rng = np.random.default_rng(seed)
    chunk = 5000
    t0 = time.perf_counter()
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write("time," + ",".join(f"S{i}" for i in range(n_num)) + ",State\n")
        for start in range(0, rows, chunk):
            n = min(chunk, rows - start)
            vals = rng.integers(0, 1000, size=(n, n_num))
            lines = []
            for k in range(n):
                i = start + k
                # 时间单调递增，保留 3 位小数，与真实 CSV 形态接近
                ts = f"{i * 0.002:.3f}"
                state = "On" if (i % 3) else "Off"
                lines.append(f"{ts}," + ",".join(str(x) for x in vals[k]) + f",{state}\n")
            f.writelines(lines)
    size = os.path.getsize(path) / 1e6
    print(
        f"[gen] {Path(path).name}: {rows} 行 × {cols} 列, {size:.1f}MB, "
        f"生成 {time.perf_counter() - t0:.1f}s"
    )


def gen_asc(path: str, frames: int, seed: int = 0) -> None:
    """生成 frames 帧经典 CAN 数据帧的 ASC 文件（6 个轮询 ID，8 字节负载）。"""
    rng = np.random.default_rng(seed)
    ids = [0x100, 0x101, 0x102, 0x103, 0x200, 0x201]
    t0 = time.perf_counter()
    chunk = 20000
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("date Thu Dec 28 10:00:00.000 am 2026\n")
        f.write("base hex  timestamps absolute\n")
        f.write("internal events logged\n")
        f.write("// version 9.0.0\n")
        f.write("Begin Triggerblock Thu Dec 28 10:00:00.000 am 2026\n")
        f.write("   0.000000 Start of measurement\n")
        for start in range(0, frames, chunk):
            n = min(chunk, frames - start)
            payloads = rng.integers(0, 256, size=(n, 8))
            lines = []
            for k in range(n):
                i = start + k
                cid = ids[i % len(ids)]
                t = i * 0.0005
                data = " ".join(f"{b:02x}" for b in payloads[k])
                lines.append(f"  {t:.6f} 1  {cid:03x}  Rx   d 8 {data}\n")
            f.writelines(lines)
        f.write("End TriggerBlock\n")
    print(
        f"[gen] {Path(path).name}: {frames} 帧, {os.path.getsize(path) / 1e6:.1f}MB, "
        f"生成 {time.perf_counter() - t0:.1f}s"
    )


# ---------------------------------------------------------------------------
# 基准测试
# ---------------------------------------------------------------------------


def bench_text(path: str, rows: int, cols: int) -> None:
    from shiftscope.ingest.text_source import _open_text_arrow

    print("\n== CSV 解析 + 列式缓存压力测试 ==")
    gc.collect()
    base = rss_mb()

    # 1) 首次打开（Arrow 解析 + 写列式缓存）
    t = time.perf_counter()
    b1 = open_any(path)
    dt1 = time.perf_counter() - t
    r1 = b1.recordings[0]
    names = list(r1.signal_names())
    assert len(names) == cols - 1, f"信号数应为 {cols - 1}，实际 {len(names)}"
    s0 = r1.get("S0")
    assert len(s0) == rows, f"S0 应有 {rows} 个采样，实际 {len(s0)}"
    assert r1.get("State").v.dtype == object
    print(
        f"[first open arrow+cache] {dt1:.2f}s | {len(names)} 信号 | "
        f"{len(s0)} 采样 | {_fmt_rss(base)}"
    )

    # 缓存目录检查
    entries = list(cache_mod._cache_dir().iterdir())
    assert len(entries) == 1, f"应生成 1 个缓存目录，实际 {len(entries)}"
    entry = entries[0]
    manifest_mb = (entry / "manifest.pkl").stat().st_size / 1e6
    print(
        f"[cache dir] {entry.name} | {len(list(entry.iterdir()))} 个文件 | "
        f"{dir_size_mb(entry):.1f}MB (manifest {manifest_mb:.2f}MB)"
    )

    # 记录首次结果，后面校验缓存命中一致性
    s0_first = s0.t.copy(), s0.v.copy()
    state_first = r1.get("State").v.copy()
    del b1, r1, s0
    gc.collect()

    # 2) 二次打开：只读 manifest，不加载数组
    t = time.perf_counter()
    b2 = open_any(path)
    dt2 = time.perf_counter() - t
    r2 = b2.recordings[0]
    assert r2._loader is not None, "缓存命中应返回带 loader 的惰性 Recording"
    print(f"[cache hit manifest] {dt2:.3f}s | 未加载任何信号数组 | {_fmt_rss(base)}")

    # 3) 按信号惰性加载（取中间一个数值信号）
    mid_name = f"S{min(10, cols - 3)}"
    t = time.perf_counter()
    sig = r2.get(mid_name)
    dt3 = time.perf_counter() - t
    dt_first = dt1 / (cols - 1)
    print(
        f"[lazy get {mid_name}] {dt3:.3f}s | len {len(sig)} | {_fmt_rss(base)} "
        f"(首次全列平均 {dt_first:.2f}s/信号)"
    )

    t = time.perf_counter()
    st = r2.get("State")
    dt4 = time.perf_counter() - t
    assert st.v.dtype == object
    print(f"[lazy get State] {dt4:.3f}s | dtype {st.v.dtype} | {_fmt_rss(base)}")

    # 校验缓存数据与首次解析一致
    s0b = r2.get("S0")
    assert np.array_equal(s0b.t, s0_first[0]) and np.array_equal(s0b.v, s0_first[1])
    assert np.array_equal(st.v, state_first)
    assert r2.get("State").t.tolist() == st.t.tolist()
    print("[check] 缓存命中数据与首次解析一致")

    # 4) 加载全部信号
    t = time.perf_counter()
    loaded = 0
    for nm in r2.signal_names():
        if r2.get(nm) is not None:
            loaded += 1
    dt5 = time.perf_counter() - t
    assert loaded == cols - 1
    print(f"[lazy all signals] {dt5:.2f}s | {loaded} 信号 | {_fmt_rss(base)}")

    del b2, r2
    gc.collect()

    # 5) 仅解析（不写缓存）的纯解析耗时
    gc.collect()
    base2 = rss_mb()
    t = time.perf_counter()
    ba = _open_text_arrow(path, "csv")
    dta = time.perf_counter() - t
    print(f"[parse only arrow] {dta:.2f}s | {_fmt_rss(base2)}")
    del ba
    gc.collect()


def bench_asc(path: str, frames: int, with_can: bool) -> None:
    from shiftscope.ingest import asc_fast

    print("\n== ASC 批量解析压力测试 ==")
    gc.collect()
    base = rss_mb()
    t = time.perf_counter()
    fids, ts, dmat, dlen = asc_fast.extract_frames(path)
    dt = time.perf_counter() - t
    assert len(fids) == frames, f"应解析 {frames} 帧，实际 {len(fids)}"
    assert dmat.shape[0] == frames and dmat.shape[1] == 8
    assert np.all(dlen == 8)
    used_c = asc_fast._C_EXT is not None
    print(
        f"[asc_fast{' C-ext' if used_c else ' py-fast'}] {dt:.2f}s | "
        f"{frames} 帧 | {frames / max(dt, 1e-9) / 1e6:.2f}M 帧/s | {_fmt_rss(base)}"
    )
    del fids, ts, dmat, dlen
    gc.collect()

    if with_can:
        import can

        gc.collect()
        base = rss_mb()
        t = time.perf_counter()
        n = 0
        with can.ASCReader(path) as reader:
            for _m in reader:
                n += 1
        dtc = time.perf_counter() - t
        assert n == frames, f"python-can 应解析 {frames} 帧，实际 {n}"
        print(
            f"[python-can ASCReader] {dtc:.2f}s | {n} 帧 | {_fmt_rss(base)} "
            f"(asc_fast 加速 {dtc / max(dt, 1e-9):.1f}x)"
        )


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="CSV/ASCI 解析与列式缓存压力测试")
    ap.add_argument("--rows", type=int, default=400_000, help="CSV 行数")
    ap.add_argument("--cols", type=int, default=100, help="CSV 列数（含 time 与 State）")
    ap.add_argument("--workdir", default="", help="生成文件与缓存目录（默认系统临时目录）")
    ap.add_argument("--keep", action="store_true", help="保留生成文件与缓存")
    ap.add_argument("--asc-frames", type=int, default=0, help="ASC 压测帧数（0 跳过）")
    ap.add_argument("--with-can", action="store_true", help="ASC 压测同时跑 python-can 对照")
    args = ap.parse_args(argv)

    if args.workdir:
        work = Path(args.workdir).resolve()
        work.mkdir(parents=True, exist_ok=True)
    else:
        work = Path(tempfile.mkdtemp(prefix="shiftscope_bench_"))

    # 重定向缓存目录，避免污染用户真实缓存
    cache_root = work / "cache"
    cache_mod._cache_dir = lambda: cache_root  # type: ignore[method-assign]
    if cache_root.exists():
        shutil.rmtree(cache_root, ignore_errors=True)
    cache_root.mkdir(parents=True, exist_ok=True)

    print(f"[workdir] {work}")

    # 预热第三方库导入并单独计时：避免首次打开的耗时被库导入放大
    t = time.perf_counter()
    import pyarrow  # noqa: F401

    dt_pa = time.perf_counter() - t
    print(f"[warmup] import pyarrow {dt_pa:.2f}s")

    csv_path = str(work / f"bench_{args.rows}x{args.cols}.csv")
    try:
        t0 = time.perf_counter()
        gen_csv(csv_path, args.rows, args.cols)
        bench_text(csv_path, args.rows, args.cols)

        if args.asc_frames > 0:
            asc_path = str(work / f"bench_{args.asc_frames}f.asc")
            gen_asc(asc_path, args.asc_frames)
            bench_asc(asc_path, args.asc_frames, args.with_can)

        print(f"\n[done] total {time.perf_counter() - t0:.1f}s")
    finally:
        if not args.keep and not args.workdir:
            shutil.rmtree(work, ignore_errors=True)
            print("[cleanup] 已删除临时目录")
        else:
            print(f"[keep] 文件保留在 {work}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
