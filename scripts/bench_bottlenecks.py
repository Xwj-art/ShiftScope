"""scripts/bench_bottlenecks.py —— 大数据性能瓶颈定位。

对四类真实大数据分别做阶段计时：
* ND ASC（166.8MB / 257 万帧）
* 40D MDF3（65.2MB / 376 信号 / 83,206 采样）
* 3×BLF + DBC（13~14MB/个）
并单独测：重依赖冷导入、曲线压缩、离屏绘制、xlsx 导出、峰值内存。

用法：python scripts/bench_bottlenecks.py [--json out.json] [--skip-cold]
"""
from __future__ import annotations

import argparse
import ctypes
import gc
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
DATA = ROOT / "tests" / "data"

ROWS: list[dict] = []


def rec(group: str, item: str, seconds: float, note: str = "") -> float:
    ROWS.append({"group": group, "item": item, "s": round(seconds, 3), "note": note})
    print(f"  [{group:6s}] {item:38s} {seconds:8.3f}s  {note}", flush=True)
    return seconds


def timed(group: str, item: str, fn, note: str = ""):
    t0 = time.perf_counter()
    out = fn()
    rec(group, item, time.perf_counter() - t0, note)
    return out


def note(group: str, text: str) -> None:
    print(f"  [{group:6s}] {text}", flush=True)


def rss_mb() -> float:
    import psutil

    return psutil.Process().memory_info().rss / 1048576.0


def peak_rss_mb() -> float:
    from ctypes import wintypes

    class PMC(ctypes.Structure):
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

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    psapi = ctypes.WinDLL("psapi", use_last_error=True)
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(PMC), wintypes.DWORD]
    psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
    pmc = PMC()
    pmc.cb = ctypes.sizeof(PMC)
    psapi.GetProcessMemoryInfo(kernel32.GetCurrentProcess(), ctypes.byref(pmc), pmc.cb)
    return pmc.PeakWorkingSetSize / 1048576.0


def cold_imports() -> None:
    """每个包在全新子进程里 import，测冷启动导入成本。"""
    print("== 依赖冷导入（每包独立子进程）", flush=True)
    for mod in ("numpy", "pandas", "asammdf", "cantools", "openpyxl", "PySide6.QtWidgets"):
        code = (
            "import time,sys;t=time.perf_counter();"
            f"__import__('{mod}');"
            "print(round(time.perf_counter()-t,3))"
        )
        t0 = time.perf_counter()
        out = subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True, cwd=str(ROOT)
        )
        wall = time.perf_counter() - t0
        try:
            val = float(out.stdout.strip().splitlines()[-1])
        except Exception:
            val = wall
        rec("import", f"import {mod}", val, f"子进程墙钟 {wall:.2f}s")


def bench_asc() -> None:
    print("== ASC 166.8MB / 2.57M 帧", flush=True)
    from shiftscope.ingest import asc_fast, can_source, frame_disk_cache as fdc, open_any

    path = str(DATA / "asc" / "ND02513_20261201_083339_277_002.asc")
    print(f"  RSS 起始 {rss_mb():.0f}MB", flush=True)
    # 冷路径：元数据扫描 + 整文件帧解析（直接调解析器，绕开磁盘缓存）
    meta = timed("asc", "冷·元数据全扫描", lambda: asc_fast.extract_meta(path),
                 "纯 Python 逐行分块，2 列")
    del meta
    gc.collect()
    frames = timed("asc", "冷·整文件帧解析", lambda: asc_fast.extract_frames(path),
                   "读 166MB 文本+正则+hex 转 uint8 矩阵")
    n_frames = len(frames[0])
    del frames
    gc.collect()
    note("asc", f"冷解析后 RSS {rss_mb():.0f}MB（{n_frames} 帧）")

    dbc = [str(DATA / "dbc" / "T1项目CAN通讯矩阵V4.5-MTCU.dbc")]
    bundle = timed("asc", "open_any（元数据磁盘缓存）",
                   lambda: open_any(path, dbc_paths=dbc))
    recobj = bundle.recordings[0]
    names = recobj.signal_names()
    state_sig = next((n for n in names if "GearShiftState" in n or "SeldGr" in n), names[0])
    cont_sig = next((n for n in names if "VehSpd" in n or "MotActSpd" in n or "Spd" in n),
                    names[min(1, len(names) - 1)])

    # 首次取数：磁盘帧缓存加载 + 分组 + 解码
    grp = [0.0]
    orig_group = can_source._group_frames

    def wrapped_group(*a, **k):
        t0 = time.perf_counter()
        try:
            return orig_group(*a, **k)
        finally:
            grp[0] += time.perf_counter() - t0

    can_source._group_frames = wrapped_group
    try:
        t0 = time.perf_counter()
        s1 = recobj.get(state_sig)
        t_get = time.perf_counter() - t0
    finally:
        can_source._group_frames = orig_group
    rec("asc", f"首次取数 {state_sig[:24]}", t_get,
        f"{len(s1)} 点；其中分组 {grp[0]:.2f}s")
    s2 = timed("asc", f"二次取数（命中内存）{cont_sig[:20]}",
               lambda: recobj.get(cont_sig), f"{len(recobj.get(cont_sig))} 点")
    key = fdc.make_key(path, "asc", "frames")
    try:
        loaded = timed("asc", "帧磁盘缓存 np.load 单独计时",
                       lambda: fdc.load(key, "frames"), "78MB npz")
        del loaded
        gc.collect()
    except Exception as exc:  # noqa: BLE001
        rec("asc", "帧磁盘缓存 np.load 单独计时", 0.0, f"无缓存: {exc}")
    note("asc", f"本段峰值 RSS {peak_rss_mb():.0f}MB")


def _mdf_40d_config(recobj):
    from shiftscope.core import ChannelConfig, EngineConfig, ValueDef, KIND_GEAR, KIND_IGNORE, KIND_PHASE

    cur0, cur1 = "GSEQva_e_CurrentGear_[0]", "GSEQva_e_CurrentGear_[1]"
    tgt0, tgt1 = "SWINve_e_Mtr1ScheduledGear", "SWINve_e_Mtr2ScheduledGear"
    st0, st1 = "GSEQve_e_GearShiftState", "GSEQve_e_GearShiftState_CV"
    cont_sig = next(n for n in recobj.signal_names() if "n_Speed_M1" in n)
    torque_sig = next(n for n in recobj.signal_names() if "SpdCntrlTrqMot2" in n)
    state_map = {
        0: ("其他", "", False), 2: ("进档", "2轴", False), 3: ("摘档", "2轴", False),
        4: ("其他", "2轴", False), 5: ("调速", "2轴", False), 6: ("其他", "2轴", False),
        7: ("降扭", "2轴", False), 10: ("调速", "4轴", False), 11: ("进档", "4轴", False),
        12: ("其他", "4轴", False), 19: ("其他", "4轴", False), 20: ("降扭", "4轴", False),
        21: ("摘档", "4轴", False),
    }
    gear_map = {
        0: ("未定义", -1), 1: ("P档", -1), 2: ("R档", -1), 3: ("空档", 0),
        4: ("1档", 1), 5: ("2档", 2), 6: ("3档", 3), 7: ("4档", 4),
    }
    def code_of(sig, text):
        meta = next(m for m in recobj.catalog if m.name == sig)
        return next((int(c) for v, c in meta.value_codes if v == text), None)

    values = []
    for sig in (cur0, cur1, tgt0, tgt1):
        for v, _code in next(m for m in recobj.catalog if m.name == sig).value_codes:
            if code_of(sig, v) in gear_map:
                label, ordinal = gear_map[code_of(sig, v)]
                values.append(ValueDef(sig, v, KIND_GEAR, label, ordinal=ordinal))
    for sig in (st0, st1):
        for v, _code in next(m for m in recobj.catalog if m.name == sig).value_codes:
            c = code_of(sig, v)
            if c is None:
                continue
            label, axis, fail = state_map.get(c, ("其他", "", False))
            values.append(ValueDef(sig, v, KIND_IGNORE, "其他") if label == "其他"
                          else ValueDef(sig, v, KIND_PHASE, label, axis=axis, is_failure=fail))
    return EngineConfig(
        name="40D口径手工标注",
        channels=[
            ChannelConfig("中桥", cur0, tgt0, state_signal=st0,
                          other_signals=[cont_sig, torque_sig]),
            ChannelConfig("后桥", cur1, tgt1, state_signal=st1),
        ],
        values=values, event_gap_s=0.5, glitch_ms=5.0,
        min_shift_ms=30.0, min_phase_ms=20.0,
    ), cont_sig, torque_sig


def bench_mdf() -> None:
    print("== MDF3 40D 65.2MB / 376 信号", flush=True)
    import tempfile
    from shiftscope.app.signal_curves_window import CurveLoaderWorker
    from shiftscope.engine import DefaultEngine
    from shiftscope.ingest import open_any
    from shiftscope.report import XlsxExporter

    path = next(DATA.glob("mdf/*.dat"))
    bundle = timed("mdf", "open_any（解析+目录）", lambda: open_any(str(path)), "376 信号")
    recobj = bundle.recordings[0]
    names = recobj.signal_names()
    cont = next(n for n in names if "n_Speed_M1" in n)
    torque = next(n for n in names if "SpdCntrlTrqMot2" in n)
    gear = next(n for n in names if "CurrentGear_[0]" in n)
    state = next(n for n in names if "GearShiftState" in n and "_CV" not in n)
    for label, name in (("首解码 连续量1", cont), ("首解码 连续量2", torque),
                        ("首解码 枚举档位", gear), ("首解码 状态", state)):
        t0 = time.perf_counter()
        s = recobj.get(name)
        rec("mdf", label, time.perf_counter() - t0, f"{len(s)} 点 {name[:28]}")

    cfg, cont_sig, torque_sig = _mdf_40d_config(recobj)
    engine = DefaultEngine()
    result = timed("mdf", "运行分析（首次）", lambda: engine.analyze(bundle, cfg),
                   "")
    note("mdf", f"事件 {len(result.events)} 个, 阶段 {len(result.segments)} 个")
    timed("mdf", "运行分析（缓存后二次）", lambda: engine.analyze(bundle, cfg), "行程/解码已缓存")
    with tempfile.TemporaryDirectory() as td:
        out = os.path.join(td, "bench.xlsx")
        timed("mdf", "导出 xlsx", lambda: XlsxExporter().export(result, out),
              "")
        note("mdf", f"xlsx {os.path.getsize(out)/1024:.1f}KB")

    # 曲线：批量取数 + 压缩 5 信号
    from shiftscope.viz.signal_curves import build_file_spans
    from shiftscope.viz.signal_curves import SignalCurvesCanvas

    spans = build_file_spans(bundle)
    worker = CurveLoaderWorker(None, spans, recordings=[recobj])
    five = [cont, torque, gear, state, cont_sig]
    five = list(dict.fromkeys(five))
    data = timed("curve", f"曲线批量压缩 {len(five)} 信号", lambda: worker._load_batch(five),
                 "仅 compress_step，不含解码")
    total_pts = sum(len(seg.t) for d in data.values() for seg in d.segments)
    note("curve", f"压缩后绘制点合计 {total_pts}（原始 {sum(len(recobj.get(n)) for n in five)}）")
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    canvas = SignalCurvesCanvas()
    canvas.resize(1400, 900)
    canvas.set_spans(spans)
    canvas.set_signals(five)
    for n, d in data.items():
        canvas.set_data(n, d)
    canvas.grab()  # 预热字体/缓存
    t0 = time.perf_counter()
    for _ in range(5):
        canvas.grab()
    rec("curve", "离屏绘制 1400×900（5 条均摊）", (time.perf_counter() - t0) / 5,
        f"{len(five)} 条曲线同窗")
    canvas._hover_x = 600.0
    t0 = time.perf_counter()
    for _ in range(5):
        canvas.grab()
    rec("curve", "悬停竖线重绘", (time.perf_counter() - t0) / 5, "含交点坐标标注")
    note("mdf", f"本段峰值 RSS {peak_rss_mb():.0f}MB")


def bench_blf() -> None:
    print("== 3×BLF（13~14MB/个）+ DBC", flush=True)
    from shiftscope.ingest import blf_fast, open_any, open_many
    from shiftscope.app.signal_curves_window import CurveLoaderWorker

    dbc = str(DATA / "dbc" / "T1项目CAN通讯矩阵V4.5-MTCU.dbc")
    paths = [str(DATA / "blf" / p) for p in sorted(os.listdir(DATA / "blf")) if p.endswith(".BLF")][:3]
    import cantools

    timed("blf", "DBC 解析单独计时", lambda: cantools.database.load_file(dbc), "842 信号")
    frames = timed("blf", "单文件冷·BLF 帧解析", lambda: blf_fast.extract_frames(paths[0]),
                   f"{os.path.getsize(paths[0])/1048576:.1f}MB")
    note("blf", f"帧数 {len(frames[0])}")
    del frames
    gc.collect()
    bundle = timed("blf", "open_many（3 文件元数据）", lambda: open_many(paths, dbc_paths=[dbc]),
                   "含 3 文件目录 + DBC 匹配")
    recs = bundle.recordings
    common = set(recs[0].signal_names())
    for r in recs[1:]:
        common &= set(r.signal_names())
    common = sorted(common)
    state_sig = next(n for n in common if "TrsmSftProc" in n or "GearShiftState" in n)
    cont_sig = next(n for n in common if "MotActSpd" in n)
    spans = [SimpleNamespace(origin=0.0, start=i * 100.0, end=i * 100.0 + 100.0,
                             duration=100.0, name=f"f{i}") for i in range(len(recs))]
    worker = CurveLoaderWorker(None, spans, recordings=recs)
    timed("blf", "曲线批量首取 2 信号×3 文件",
          lambda: worker._load_batch([state_sig, cont_sig]), "首次解码")
    timed("blf", "曲线批量复取（命中缓存）",
          lambda: worker._load_batch([state_sig, cont_sig]), "")
    note("blf", f"本段峰值 RSS {peak_rss_mb():.0f}MB")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", default="")
    ap.add_argument("--skip-cold", action="store_true")
    ap.add_argument("--only", default="")
    args = ap.parse_args()
    t_all = time.perf_counter()
    # 预导入（不计入各节），避免把首次 import 算进业务阶段
    import PySide6.QtWidgets  # noqa: F401
    import asammdf  # noqa: F401
    import cantools  # noqa: F401
    import pandas  # noqa: F401
    from shiftscope.engine import DefaultEngine  # noqa: F401
    from shiftscope.report import XlsxExporter  # noqa: F401

    if not args.skip_cold:
        cold_imports()
    only = set(args.only.split(",")) if args.only else None
    if not only or "asc" in only:
        bench_asc()
    if not only or "mdf" in only:
        bench_mdf()
    if not only or "blf" in only:
        bench_blf()
    rec("all", "总墙钟", time.perf_counter() - t_all, "")
    if args.json:
        Path(args.json).write_text(json.dumps(ROWS, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
