"""等价类参考数据的「加载性能/目录完整性」体检脚本。

对照 BLF 已修复的问题清单，用参考数据逐项测量其它格式是否也存在同类问题：
  C1 打开成本：open 时间 / 内存是否随文件体积线性增长（是否只读元数据）
  C2 首次取信号：get() 是否再次全量读文件
  C3 多文件：open_many 耗时、内存增量、目录是否完整（对比单开各文件的并集）
  C4 单文件多信号读取的内存增长
  C5 目录规模/重复项异常

每个场景在独立子进程中测量（避免 import 副作用互相污染）。
用法：
  PYTHONPATH=src .venv/Scripts/python scripts/check_format_loading.py
  PYTHONPATH=src .venv/Scripts/python scripts/check_format_loading.py --corpus <dir>
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DEFAULT_CORPUS = os.path.join(ROOT, "tests", "data", "ref")
DEFAULT_DBC_DIR = os.path.join(ROOT, "tests", "data", "dbc")
DBC_KT5P = os.path.join(DEFAULT_DBC_DIR, "EP35D4_KT5P_DFCV.dbc")
DBC_KL = os.path.join(DEFAULT_DBC_DIR, "EP35D4_KL_V6(1).dbc")


def _rss_mb() -> float:
    import psutil

    return psutil.Process().memory_info().rss / 1e6


def _emit(tag: str, payload: dict) -> None:
    print("RESULT:" + json.dumps({"tag": tag, **payload}, ensure_ascii=False))


# ---------------------------------------------------------------------------
# 子进程场景
# ---------------------------------------------------------------------------


def _scenario_can_single(args) -> None:
    # 预热 import 与 DBC（冷 import 耗时单列，不混进 open 计时）
    t_imp = time.perf_counter()
    from shiftscope.ingest import can_source as cs

    dt_import = time.perf_counter() - t_imp
    t_dbc = time.perf_counter()
    cs._load_dbc_messages([args.dbc])
    dt_dbc = time.perf_counter() - t_dbc
    r0 = _rss_mb()
    t0 = time.perf_counter()
    b = cs.open_can(args.file, args.fmt, [args.dbc])
    dt_open = time.perf_counter() - t0
    rec = b.recordings[0]
    r1 = _rss_mb()
    frames_loaded_after_open = bool(rec._loader.frames_loaded)
    cat_n = len(rec.catalog)
    if not rec.catalog:
        _emit(args.tag, {"error": "empty catalog"})
        return
    name = max(rec.catalog, key=lambda m: m.sample_count).name
    t0 = time.perf_counter()
    s = rec.get(name)
    dt_get = time.perf_counter() - t0
    r2 = _rss_mb()
    frames_loaded_after_get = bool(rec._loader.frames_loaded)
    # 同文件第二个信号（frames 已在内存，应快）
    second = [m.name for m in rec.catalog if m.name != name]
    dt_get2 = None
    if second:
        t0 = time.perf_counter()
        rec.get(second[0])
        dt_get2 = time.perf_counter() - t0
    _emit(
        args.tag,
        {
            "import_s": round(dt_import, 2),
            "dbc_warm_s": round(dt_dbc, 2),
            "open_s": round(dt_open, 3),
            "get_s": round(dt_get, 3),
            "get2_s": round(dt_get2, 3) if dt_get2 is not None else None,
            "catalog": cat_n,
            "signals_after_get": len(s),
            "frames_loaded_after_open": frames_loaded_after_open,
            "frames_loaded_after_get": frames_loaded_after_get,
            "rss_open_delta_mb": round(r1 - r0, 1),
            "rss_get_delta_mb": round(r2 - r1, 1),
        },
    )


def _scenario_can_multi(args) -> None:
    from shiftscope.ingest import can_source as cs, open_many

    cs._load_dbc_messages([args.dbc])
    # 先单开每个文件记录目录（用于检查多开时模板是否漏信号；不计入 open_many 计时）
    alone_counts = {}
    alone_checks = {}
    for p in args.files:
        try:
            rec = cs.open_can(p, args.fmt, [args.dbc]).recordings[0]
            alone_counts[p] = len(rec.catalog)
            # 记录一个「仅该文件独有」的候选信号验证（catalog 名字集合）
            alone_checks[p] = set(rec.signal_names() if hasattr(rec, "signal_names") else [m.name for m in rec.catalog])
        except Exception:
            alone_counts[p] = -1
    r0 = _rss_mb()
    t0 = time.perf_counter()
    b = open_many(args.files, dbc_paths=[args.dbc])
    dt = time.perf_counter() - t0
    r1 = _rss_mb()
    per = []
    missing = {}
    for rec, p in zip(b.recordings, args.files):
        names = {m.name for m in rec.catalog}
        miss = sorted(alone_checks.get(p, set()) - names)
        per.append({"file": os.path.basename(rec.file), "catalog": len(names), "missing_vs_alone": len(miss)})
        if miss:
            missing[os.path.basename(rec.file)] = miss[:5]
    _emit(
        args.tag,
        {
            "open_many_s": round(dt, 2),
            "rss_delta_mb": round(r1 - r0, 1),
            "per_file": per,
            "alone": {os.path.basename(k): v for k, v in alone_counts.items()},
            "missing_examples": missing,
        },
    )


def _scenario_mdf_single(args) -> None:
    r_start = _rss_mb()
    t0 = time.perf_counter()
    import asammdf  # noqa: F401

    dt_import = time.perf_counter() - t0
    r_import = _rss_mb()
    from shiftscope.ingest import mdf_source

    t0 = time.perf_counter()
    b = mdf_source.open_mdf(args.file)
    dt_open = time.perf_counter() - t0
    rec = b.recordings[0]
    r_after_open = _rss_mb()
    cat_n = len(rec.catalog)
    names = [m.name for m in rec.catalog]
    xcp = [n for n in names if "\\XCP:1" in n]
    dup = [n for n in xcp if n.endswith("\\XCP:1") and n[:-6] in names]
    # 取一个数值通道（非枚举）
    pick = next((m for m in rec.catalog if m.sample_count > 100 and not m.value_codes), None)
    t0 = time.perf_counter()
    s = rec.get(pick.name) if pick else None
    dt_get = time.perf_counter() - t0
    r_after_get = _rss_mb()
    _emit(
        args.tag,
        {
            "import_asammdf_s": round(dt_import, 2),
            "import_rss_delta_mb": round(r_import - r_start, 1),
            "open_s": round(dt_open, 3),
            "get_s": round(dt_get, 3),
            "catalog": cat_n,
            "xcp_named": len(xcp),
            "xcp_alias_duplicates": len(dup),
            "rss_open_delta_mb": round(r_after_open - r_import, 1),
            "rss_get_delta_mb": round(r_after_get - r_after_open, 1),
            "get_samples": len(s) if s is not None else 0,
        },
    )


def _scenario_mdf_multi(args) -> None:
    t0 = time.perf_counter()
    import asammdf  # noqa: F401

    dt_import = time.perf_counter() - t0
    from shiftscope.ingest import open_many

    r0 = _rss_mb()
    t0 = time.perf_counter()
    b = open_many(args.files)
    dt = time.perf_counter() - t0
    r1 = _rss_mb()
    _emit(
        args.tag,
        {
            "import_s": round(dt_import, 2),
            "open_many_s": round(dt, 2),
            "rss_delta_mb": round(r1 - r0, 1),
            "files": len(b.recordings),
            "catalog_each": [len(r.catalog) for r in b.recordings][:4],
        },
    )


def _scenario_csv_single(args) -> None:
    t_imp = time.perf_counter()
    import pyarrow  # noqa: F401
    import pyarrow.compute  # noqa: F401
    import pyarrow.csv  # noqa: F401
    from shiftscope.ingest.text_source import open_text

    dt_import = time.perf_counter() - t_imp
    r0 = _rss_mb()
    t0 = time.perf_counter()
    b = open_text(args.file, "csv")
    dt = time.perf_counter() - t0
    rec = b.recordings[0]
    r1 = _rss_mb()
    # 是否 eager：打开后 _cache 已持有全部信号点
    eager_points = sum(len(s.v) for s in rec._cache.values())
    _emit(
        args.tag,
        {
            "import_s": round(dt_import, 2),
            "open_s": round(dt, 3),
            "rss_delta_mb": round(r1 - r0, 1),
            "catalog": len(rec.catalog),
            "series_points_after_open": eager_points,
        },
    )


def _scenario_csv_multi(args) -> None:
    import pyarrow  # noqa: F401
    import pyarrow.compute  # noqa: F401
    import pyarrow.csv  # noqa: F401
    from shiftscope.ingest import open_many

    r0 = _rss_mb()
    t0 = time.perf_counter()
    b = open_many(args.files)
    dt = time.perf_counter() - t0
    r1 = _rss_mb()
    eager_points = sum(
        sum(len(s.v) for s in rec._cache.values()) for rec in b.recordings
    )
    _emit(
        args.tag,
        {
            "open_many_s": round(dt, 2),
            "rss_delta_mb": round(r1 - r0, 1),
            "files": len(b.recordings),
            "series_points_after_open": eager_points,
        },
    )


_SCENARIOS = {
    "can_single": _scenario_can_single,
    "can_multi": _scenario_can_multi,
    "mdf_single": _scenario_mdf_single,
    "mdf_multi": _scenario_mdf_multi,
    "csv_single": _scenario_csv_single,
    "csv_multi": _scenario_csv_multi,
}


def _run_child(args, tag: str, scenario: str, **kw) -> dict:
    cmd = [sys.executable, os.path.abspath(__file__), "--measure", scenario, "--tag", tag]
    for k, v in kw.items():
        if isinstance(v, (list, tuple)):
            cmd += [f"--{k}", *v]
        else:
            cmd += [f"--{k}", str(v)]
    env = dict(os.environ)
    env["PYTHONPATH"] = os.path.join(ROOT, "src")
    proc = subprocess.run(
        cmd, capture_output=True, text=True, env=env, timeout=900,
        encoding="utf-8", errors="replace",
    )
    for line in proc.stdout.splitlines():
        if line.startswith("RESULT:"):
            return json.loads(line[len("RESULT:"):])
    return {"tag": tag, "error": (proc.stdout + proc.stderr)[-500:]}


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--corpus", default=DEFAULT_CORPUS)
    ap.add_argument("--measure", default=None, help="内部使用：子进程场景名")
    ap.add_argument("--tag", default="")
    ap.add_argument("--file", default="")
    ap.add_argument("--fmt", default="asc")
    ap.add_argument("--dbc", default="")
    ap.add_argument("--files", nargs="*", default=[])
    args = ap.parse_args(argv)

    if args.measure:
        _SCENARIOS[args.measure](args)
        return 0

    corpus = os.path.abspath(args.corpus)
    if not os.path.isdir(corpus):
        print("找不到参考数据目录:", corpus, "（先运行 scripts/gen_equivalence_data.py）")
        return 2

    def f(name: str) -> str:
        return os.path.join(corpus, name)

    out: dict[str, dict] = {}

    # --- ASC 单文件（大文件等价类） ---
    nd = f("asc_nd_like.asc")
    if os.path.exists(nd):
        out["asc_single"] = _run_child(args, "asc_single", "can_single", file=nd, fmt="asc", dbc=DBC_KT5P)
        print("[ASC 单文件]", json.dumps(out["asc_single"], ensure_ascii=False))

    rx, tx = f("asc_2ch_rx.asc"), f("asc_2ch_tx.asc")
    if os.path.exists(rx) and os.path.exists(tx):
        out["asc_multi_hetero"] = _run_child(
            args, "asc_multi_hetero", "can_multi", fmt="asc", dbc=DBC_KL, files=[rx, tx]
        )
        print("[ASC 多文件(异构ID集)]", json.dumps(out["asc_multi_hetero"], ensure_ascii=False))

    # --- MDF3 单文件 / 多文件 ---
    mdf = f("mdf3_real_like.dat")
    if os.path.exists(mdf):
        out["mdf_single"] = _run_child(args, "mdf_single", "mdf_single", file=mdf)
        print("[MDF3 单文件]", json.dumps(out["mdf_single"], ensure_ascii=False))
        tmp = tempfile.mkdtemp(prefix="ss_mdf_multi_")
        try:
            copies = []
            for i in range(4):
                p = os.path.join(tmp, f"copy_{i}.dat")
                shutil.copyfile(mdf, p)
                copies.append(p)
            out["mdf_multi4"] = _run_child(args, "mdf_multi4", "mdf_multi", files=copies)
            print("[MDF3 多文件×4]", json.dumps(out["mdf_multi4"], ensure_ascii=False))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    # --- CSV 单文件 / 多文件 ---
    csvs = sorted(glob.glob(os.path.join(corpus, "csv_sparse_*.csv")))
    if csvs:
        out["csv_single"] = _run_child(args, "csv_single", "csv_single", file=csvs[0])
        print("[CSV 单文件]", json.dumps(out["csv_single"], ensure_ascii=False))
        tmp = tempfile.mkdtemp(prefix="ss_csv_multi_")
        try:
            copies = []
            for i in range(6):
                p = os.path.join(tmp, f"c{i}.csv")
                shutil.copyfile(csvs[i % len(csvs)], p)
                copies.append(p)
            out["csv_multi6"] = _run_child(args, "csv_multi6", "csv_multi", files=copies)
            print("[CSV 多文件×6]", json.dumps(out["csv_multi6"], ensure_ascii=False))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    # --- 若存在真实数据，再做 4 小 ASC 多开对照 ---
    return 0


if __name__ == "__main__":
    sys.exit(main())
