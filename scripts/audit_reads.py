"""scripts/audit_reads.py —— 各功能全量读取次数与性能审计。

覆盖用户完整操作链路：打开 → 出现值 → 曲线批量加载 → 运行分析 → 导出 →
同源 set_bundle → 再看新信号 → 再分析再导出。通过插桩统计：

* 每个 (文件, 信号) 真正解码的次数（``Recording.get`` cache_misses 增量）
* 每个文件真正从磁盘全量读帧的次数（``_read_frames_uncached``）
* 磁盘帧缓存命中/未命中、各阶段耗时

判定标准：同一 (文件, 信号) 全量解码次数必须 ≤1；同一文件全量读帧次数
在同一批次内必须 =1（磁盘缓存命中不算重复读取源文件）。

用法：
    python scripts/audit_reads.py [--scenario blf|mdf|asc|csv|all] [--json out.json]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(ROOT / "src"))

from shiftscope.core import (  # noqa: E402
    ChannelConfig, EngineConfig, ValueDef, KIND_GEAR, KIND_IGNORE, KIND_PHASE,
)
from shiftscope.core.models import Recording  # noqa: E402
from shiftscope.engine import DefaultEngine  # noqa: E402
from shiftscope.ingest import can_source, open_any, open_many  # noqa: E402
from shiftscope.report import XlsxExporter  # noqa: E402

DATA = ROOT / "tests" / "data"


class ReadAuditor:
    """统计全量读取次数，不改动被测逻辑。"""

    def __init__(self) -> None:
        self.get_calls: dict[tuple[str, str], dict] = defaultdict(
            lambda: {"decode": 0, "hit": 0, "decode_s": 0.0}
        )
        self.frame_reads: dict[str, dict] = defaultdict(lambda: {"count": 0, "s": 0.0})
        self.group_calls: dict[str, int] = defaultdict(int)
        self.disk_cache: dict[str, int] = defaultdict(int)
        self._orig_get = Recording.get
        self._orig_read_frames = can_source._read_frames_uncached
        self._orig_group = can_source._group_frames
        self._installed = False

    def install(self) -> None:
        if self._installed:
            return
        auditor = self

        def get(self, name):
            before = self.cache_misses
            t0 = time.perf_counter()
            try:
                return auditor._orig_get(self, name)
            finally:
                key = (os.path.basename(self.file), name)
                rec = auditor.get_calls[key]
                if self.cache_misses > before:
                    rec["decode"] += 1
                    rec["decode_s"] += time.perf_counter() - t0
                else:
                    rec["hit"] += 1

        def read_frames(path, fmt):
            t0 = time.perf_counter()
            try:
                return auditor._orig_read_frames(path, fmt)
            finally:
                rec = auditor.frame_reads[os.path.basename(path)]
                rec["count"] += 1
                rec["s"] += time.perf_counter() - t0

        def group_frames(*args, **kwargs):
            auditor.group_calls["total"] += 1
            return auditor._orig_group(*args, **kwargs)

        Recording.get = get
        can_source._read_frames_uncached = read_frames
        can_source._group_frames = group_frames
        self._installed = True

    def uninstall(self) -> None:
        if not self._installed:
            return
        Recording.get = self._orig_get
        can_source._read_frames_uncached = self._orig_read_frames
        can_source._group_frames = self._orig_group
        self._installed = False

    def snapshot(self) -> dict:
        return {
            "get_calls": {f"{f}::{n}": dict(v) for (f, n), v in self.get_calls.items()},
            "frame_reads": {f: dict(v) for f, v in self.frame_reads.items()},
            "group_calls": dict(self.group_calls),
        }

    def violations(self) -> list[str]:
        out = []
        for (f, n), v in self.get_calls.items():
            if v["decode"] > 1:
                out.append(f"信号重复解码: {f}::{n} ×{v['decode']}")
        for f, v in self.frame_reads.items():
            if v["count"] > 1:
                out.append(f"文件重复全量读帧: {f} ×{v['count']}")
        return out


def _run_step(steps, auditor, label, fn):
    t0 = time.perf_counter()
    before = auditor.snapshot()
    res = fn()
    dt = time.perf_counter() - t0
    after = auditor.snapshot()
    decodes = {}
    for k, v in after["get_calls"].items():
        old = before["get_calls"].get(k, {"decode": 0})
        if v["decode"] - old["decode"] > 0:
            decodes[k] = v["decode"] - old["decode"]
    frames = {}
    for k, v in after["frame_reads"].items():
        old = before["frame_reads"].get(k, {"count": 0})
        if v["count"] - old["count"] > 0:
            frames[k] = v["count"] - old["count"]
    steps.append({
        "step": label,
        "s": round(dt, 3),
        "new_decodes": decodes,
        "new_frame_reads": frames,
        "group_calls": after["group_calls"].get("total", 0) - before["group_calls"].get("total", 0),
    })
    return res


def _curve_batch(bundle, names):
    from types import SimpleNamespace
    from shiftscope.app.signal_curves_window import CurveLoaderWorker

    spans = [SimpleNamespace(origin=0.0) for _ in bundle.recordings]
    worker = CurveLoaderWorker(None, spans, recordings=bundle.recordings)
    return worker._load_batch(names)


def _observed_values(bundle, names):
    from dataclasses import replace
    from shiftscope.core.models import MAX_OBSERVED_VALUES
    from shiftscope.ingest.values import observed

    for rec in bundle.recordings:
        for name in names:
            meta = next((m for m in rec.catalog if m.name == name), None)
            if meta is None or meta.observed_values:
                continue
            series = rec.get(name)
            vals, _, counts = observed(series.v)
            rec.update_meta(replace(meta, observed_values=vals, value_counts=counts))
            if len(vals) >= MAX_OBSERVED_VALUES:
                break


def scenario_blf(auditor: ReadAuditor) -> dict:
    can_source._frame_cache_reset()
    dbc = [str(DATA / "dbc" / "T1项目CAN通讯矩阵V4.5-MTCU.dbc")]
    paths = [str(DATA / "blf" / p) for p in sorted(os.listdir(DATA / "blf")) if p.endswith(".BLF")][:3]
    steps: list[dict] = []
    bundle = _run_step(steps, auditor, "① open_many(3×BLF)",
                       lambda: open_many(paths, dbc_paths=dbc))
    recs = bundle.recordings
    common = set(recs[0].signal_names())
    for r in recs[1:]:
        common &= set(r.signal_names())
    common = sorted(common)
    state_sig = next(n for n in common if "TrsmSftProc" in n or "GearShiftState" in n)
    cont_sig = next(n for n in common if "MotActSpd" in n)
    target_sig = next(n for n in common if "TrsmSeldGr" in n or "ScheduledGear" in n)
    sigs = [state_sig, cont_sig, target_sig, common[0]]

    _run_step(steps, auditor, "② 出现值(2信号)", lambda: _observed_values(bundle, [state_sig, common[0]]))
    _run_step(steps, auditor, "③ 曲线首绘(2信号×3文件)", lambda: _curve_batch(bundle, sigs[:2]))
    _run_step(steps, auditor, "④ 同源 set_bundle + 复绘", lambda: _curve_batch(bundle, sigs[:2]))

    cfg = EngineConfig(
        name="audit_blf",
        channels=[ChannelConfig("ch", target_sig, state_sig, other_signals=[cont_sig])],
        values=[ValueDef(state_sig, 0.0, KIND_PHASE, "摘档"),
                ValueDef(state_sig, 1.0, KIND_PHASE, "进档")],
        event_gap_s=0.5, glitch_ms=5.0, min_shift_ms=30.0, min_phase_ms=8.0,
    )
    result = _run_step(steps, auditor, "⑤ 运行分析", lambda: DefaultEngine().analyze(bundle, cfg))
    with tempfile.TemporaryDirectory() as td:
        out = os.path.join(td, "audit.xlsx")
        _run_step(steps, auditor, "⑥ 导出 xlsx", lambda: XlsxExporter().export(result, out))
        _run_step(steps, auditor, "⑦ 再分析+再导出", lambda: (
            DefaultEngine().analyze(bundle, cfg),
            XlsxExporter().export(result, out),
        ))
    _run_step(steps, auditor, "⑧ 曲线再看新信号", lambda: _curve_batch(bundle, sigs[2:]))
    _run_step(steps, auditor, "⑨ 出现值复查", lambda: _observed_values(bundle, sigs))
    return {"scenario": "blf", "files": [os.path.basename(p) for p in paths],
            "steps": steps, "stats": auditor.snapshot(),
            "frame_cache": can_source.frame_cache_stats(),
            "violations": auditor.violations()}


def scenario_mdf(auditor: ReadAuditor) -> dict:
    path = next(DATA.glob("mdf/*.dat"))
    steps: list[dict] = []
    bundle = _run_step(steps, auditor, "① open_any(MDF3 40D)", lambda: open_any(str(path)))
    rec = bundle.recordings[0]
    names = rec.signal_names()
    state_sig = next(n for n in names if "GearShiftState" in n)
    cont_sig = next(n for n in names if "n_Speed_M1" in n)
    torque_sig = next(n for n in names if "SpdCntrlTrqMot2" in n)
    gear_sig = next(n for n in names if "CurrentGear_[0]" in n)
    _run_step(steps, auditor, "② 出现值(档位枚举)", lambda: _observed_values(bundle, [gear_sig, state_sig]))
    _run_step(steps, auditor, "③ 曲线首绘(连续量)", lambda: _curve_batch(bundle, [cont_sig, torque_sig]))
    _run_step(steps, auditor, "④ 曲线复绘", lambda: _curve_batch(bundle, [cont_sig, torque_sig]))

    # 与 run_dat_e2e.py 相同的 40D 标注口径（内联，避免 import 触发整个脚本）
    cur0, cur1 = 'GSEQva_e_CurrentGear_[0]', 'GSEQva_e_CurrentGear_[1]'
    tgt0, tgt1 = 'SWINve_e_Mtr1ScheduledGear', 'SWINve_e_Mtr2ScheduledGear'
    st0, st1 = 'GSEQve_e_GearShiftState', 'GSEQve_e_GearShiftState_CV'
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
    code_of = lambda sig, enum_text: next(
        (int(c) for v, c in next(m for m in rec.catalog if m.name == sig).value_codes
         if v == enum_text), None
    )
    values = []
    for sig in (cur0, cur1, tgt0, tgt1):
        meta = next(m for m in rec.catalog if m.name == sig)
        for v, _code in meta.value_codes:
            c = code_of(sig, v)
            if c in gear_map:
                label, ordinal = gear_map[c]
                values.append(ValueDef(sig, v, KIND_GEAR, label, ordinal=ordinal))
    for sig in (st0, st1):
        meta = next(m for m in rec.catalog if m.name == sig)
        for v, _code in meta.value_codes:
            c = code_of(sig, v)
            if c is None:
                continue
            label, axis, fail = state_map.get(c, ("其他", "", False))
            values.append(ValueDef(sig, v, KIND_IGNORE, "其他") if label == "其他"
                          else ValueDef(sig, v, KIND_PHASE, label, axis=axis, is_failure=fail))
    cfg = EngineConfig(
        name="40D口径手工标注",
        channels=[
            ChannelConfig("中桥", cur0, tgt0, state_signal=st0,
                          other_signals=[cont_sig, torque_sig]),
            ChannelConfig("后桥", cur1, tgt1, state_signal=st1),
        ],
        values=values,
        event_gap_s=0.5, glitch_ms=5.0, min_shift_ms=30.0, min_phase_ms=20.0,
    )
    result = _run_step(steps, auditor, "⑤ 运行分析(40D)", lambda: DefaultEngine().analyze(bundle, cfg))
    with tempfile.TemporaryDirectory() as td:
        out = os.path.join(td, "audit_mdf.xlsx")
        _run_step(steps, auditor, "⑥ 导出 xlsx", lambda: XlsxExporter().export(result, out))
        _run_step(steps, auditor, "⑦ 再分析", lambda: DefaultEngine().analyze(bundle, cfg))
    return {"scenario": "mdf", "files": [path.name], "steps": steps,
            "stats": auditor.snapshot(), "violations": auditor.violations()}


def scenario_asc(auditor: ReadAuditor) -> dict:
    can_source._frame_cache_reset()
    path = DATA / "asc" / "ND02513_20261201_083339_277_002.asc"
    dbc = [str(DATA / "dbc" / "T1项目CAN通讯矩阵V4.5-MTCU.dbc")]
    steps: list[dict] = []
    bundle = _run_step(steps, auditor, "① open_any(ND ASC 166MB)",
                       lambda: open_any(str(path), dbc_paths=dbc))
    rec = bundle.recordings[0]
    common = rec.signal_names()
    state_sig = next((n for n in common if "GearShiftState" in n or "SeldGr" in n), common[0])
    cont_sig = next((n for n in common if "VehSpd" in n or "MotActSpd" in n or "Spd" in n),
                    common[min(1, len(common) - 1)])
    _run_step(steps, auditor, "② 曲线首绘(2信号)", lambda: _curve_batch(bundle, [state_sig, cont_sig]))
    _run_step(steps, auditor, "③ 曲线复绘", lambda: _curve_batch(bundle, [state_sig, cont_sig]))
    _run_step(steps, auditor, "④ 出现值", lambda: _observed_values(bundle, [state_sig]))
    return {"scenario": "asc", "files": [path.name], "steps": steps,
            "stats": auditor.snapshot(), "frame_cache": can_source.frame_cache_stats(),
            "violations": auditor.violations()}


def scenario_csv(auditor: ReadAuditor) -> dict:
    paths = sorted(str(p) for p in (DATA / "ref").glob("csv_sparse_*.csv"))
    steps: list[dict] = []
    bundle = _run_step(steps, auditor, f"① open_many({len(paths)}×CSV)", lambda: open_many(paths))
    rec = bundle.recordings[0]
    names = rec.signal_names()
    _run_step(steps, auditor, "② 曲线首绘(2信号)", lambda: _curve_batch(bundle, names[:2]))
    _run_step(steps, auditor, "③ 曲线复绘", lambda: _curve_batch(bundle, names[:2]))
    cfg = EngineConfig(
        name="audit_csv",
        channels=[ChannelConfig("ch", names[2], names[1], other_signals=[names[0]])],
        values=[ValueDef(names[1], 0.0, KIND_PHASE, "摘档"),
                ValueDef(names[1], 1.0, KIND_PHASE, "进档")],
        event_gap_s=0.5, glitch_ms=5.0, min_shift_ms=30.0, min_phase_ms=8.0,
    )
    result = _run_step(steps, auditor, "④ 运行分析", lambda: DefaultEngine().analyze(bundle, cfg))
    with tempfile.TemporaryDirectory() as td:
        _run_step(steps, auditor, "⑤ 导出 xlsx",
                  lambda: XlsxExporter().export(result, os.path.join(td, "audit_csv.xlsx")))
    return {"scenario": "csv", "files": [os.path.basename(p) for p in paths],
            "steps": steps, "stats": auditor.snapshot(), "violations": auditor.violations()}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--scenario", choices=["blf", "mdf", "asc", "csv", "all"], default="all")
    ap.add_argument("--json", default="")
    args = ap.parse_args()
    # 预热 GUI 曲线与导出依赖（cold import pandas 等约 7s，与信号读取无关）
    from shiftscope.app.signal_curves_window import CurveLoaderWorker  # noqa: F401
    from shiftscope.report import XlsxExporter  # noqa: F401

    scenarios = ["blf", "mdf", "asc", "csv"] if args.scenario == "all" else [args.scenario]
    runners = {"blf": scenario_blf, "mdf": scenario_mdf, "asc": scenario_asc, "csv": scenario_csv}
    reports = []
    for name in scenarios:
        auditor = ReadAuditor()
        auditor.install()
        try:
            rep = runners[name](auditor)
        finally:
            auditor.uninstall()
        reports.append(rep)
        print(f"\n=== {name} ===")
        for s in rep["steps"]:
            print(f"  {s['step']:34s} {s['s']:7.3f}s  解码={sum(s['new_decodes'].values()):2d} "
                  f"读帧={sum(s['new_frame_reads'].values())} 分组={s['group_calls']}")
        print(f"  违规: {rep['violations'] or '无'}")
        dups = [(k, v["decode"]) for k, v in rep["stats"]["get_calls"].items() if v["decode"] > 1]
        print(f"  重复解码信号: {dups or '无'}  总解码={sum(v['decode'] for v in rep['stats']['get_calls'].values())} "
              f"总命中={sum(v['hit'] for v in rep['stats']['get_calls'].values())}")
    if args.json:
        Path(args.json).write_text(json.dumps(reports, ensure_ascii=False, indent=2), encoding="utf-8")
    bad = [v for r in reports for v in r["violations"]]
    print("\n结论:", "全部通过（无多次全量读取信号值）" if not bad else f"发现 {len(bad)} 处重复全量读取")
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
