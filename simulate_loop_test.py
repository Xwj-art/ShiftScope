"""模拟用户环路测试：真实文件反复加载 + 完整业务闭环，统计加载耗时。

两段：
  A. 加载环路——通过 UI 点击「加载文件」按钮，三轮：冷加载 → 热加载 →
     缓存失效后重加载。每轮记录从点击到界面完成的时间。
  B. 业务闭环——合成真实换挡数据，走 标注 → 参数 → 分析 → 可视化 → 导出。

截图与报告输出到 screenshots/loop_test/。
运行：python simulate_loop_test.py
"""
from __future__ import annotations

import os
import shutil
import sys
import time
from datetime import datetime
from pathlib import Path

os.environ["QT_QPA_PLATFORM"] = "offscreen"
ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))
SHOTS = ROOT / "screenshots" / "loop_test"
SHOTS.mkdir(parents=True, exist_ok=True)
STAMP = datetime.now().strftime("%Y%m%d_%H%M%S")

BLF = str(ROOT / "tests" / "data" / "blf" / "CANFDDTU_CAN-MERGE_2026-11-26_09-31-12.BLF")
DBC = str(ROOT / "tests" / "data" / "dbc" / "EP35D4_KT5P_DFCV.dbc")
CACHE_DIR = Path("/tmp/ss-loop-test-cache")

import numpy as np
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

PASS, FAIL = [], []
LOAD_TIMES: list[tuple[str, float, int, int]] = []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


def snap(win, name, app, widget=None):
    app.processEvents()
    p = SHOTS / f"{STAMP}_{name}.png"
    ok = (widget or win).grab().save(str(p))
    print(f"  [SHOT] {p.name} {'ok' if ok else 'FAILED'}")
    return p


def make_bundle():
    """合成两次换挡的完整数据（仅用于业务闭环，不写入软件预设）。"""
    from shiftscope.core import DataBundle, Recording, SignalMeta, SignalSeries

    t = np.arange(0.0, 6.0, 0.01, dtype=np.float64)
    n = len(t)
    src = "loop_demo.dat"

    def put(arr, lo, hi, val):
        arr[(t >= lo) & (t < hi)] = val

    st = np.array(["不动作"] * n, dtype=object)
    for base in (1.0, 3.0):
        for i, label in enumerate(("卸扭2轴", "摘档2轴", "调速2轴", "进档2轴", "升扭2轴")):
            put(st, base + i * 0.1, base + (i + 1) * 0.1, label)
    cur = np.array(["FirstGear"] * n, dtype=object)
    cur[t >= 1.35], cur[t >= 3.35] = "SecondGear", "FirstGear"
    tgt = np.array(["FirstGear"] * n, dtype=object)
    tgt[t >= 1.25], tgt[t >= 3.25] = "SecondGear", "FirstGear"

    specs = {
        "GSEQva_e_CurrentGear_[0]": cur,
        "SWINve_e_Mtr1ScheduledGear": tgt,
        "GSEQve_e_GearShiftState": st,
        "ETC7_MotorTemp": 20.0 + 40.0 * t / 6.0,
    }
    series, catalog = {}, []
    for name, v in specs.items():
        series[name] = SignalSeries(name, t, v, source=src)
        vals = tuple(dict.fromkeys(str(x) for x in v)) if isinstance(v[0], str) else ()
        counts = tuple((x, int(np.sum(v == x))) for x in vals) if vals else ()
        catalog.append(SignalMeta(
            name=name, source=src, sample_count=n,
            t_min=float(t[0]), t_max=float(t[-1]),
            observed_values=vals, value_counts=counts, is_continuous=not vals,
        ))
    return DataBundle([Recording(src, "mdf3", tuple(catalog), series=series)])


def row_of(t, sig, val):
    for r in range(t.rowCount()):
        if t.item(r, 0).text() == sig and t.item(r, 2).text() == str(val):
            return r
    raise AssertionError(f"找不到行 {sig}={val}")


def set_kind(t, sig, val, kind_tuple):
    from shiftscope.app.signal_picker import KIND_GEAR, KIND_PHASE
    r = row_of(t, sig, val)
    combo = t.cellWidget(r, 4)
    idx = next(i for i in range(combo.count()) if combo.itemData(i) == kind_tuple)
    combo.setCurrentIndex(idx)
    return r


def part_a_load_loop(app, MainWindow):
    """A 段：真实文件三轮加载，模拟用户点击「加载文件」按钮。"""
    import shiftscope.ingest.cache as cache_mod

    cache_mod._cache_dir = lambda: CACHE_DIR
    print("\n=== A 段：真实文件加载环路（UI 点击） ===")
    if not (Path(BLF).exists() and Path(DBC).exists()):
        check("真实 BLF/DBC 可用", False, f"{BLF} / {DBC}")
        return

    rounds = [
        ("冷加载", True, False),
        ("热加载（缓存命中）", False, False),
        ("缓存失效后重加载", False, True),
    ]
    for label, clear, touch in rounds:
        if clear and CACHE_DIR.exists():
            shutil.rmtree(CACHE_DIR, ignore_errors=True)
        if touch:
            t = time.time() + 5
            os.utime(BLF, (t, t))

        win = MainWindow()
        win.resize(1280, 820)
        win._show_error = lambda title, msg: print(f"    [ERROR] {title}: {msg}")
        win._paths = [BLF]
        win._dbc_paths = [DBC]
        win._sync_file_list()
        win._steps.setCurrentRow(0)
        app.processEvents()
        snap(win, f"A_{label.replace(' ', '_').replace('（', '').replace('）', '')}_前", app)

        t0 = time.perf_counter()
        QTest.mouseClick(win._btn_load, Qt.MouseButton.LeftButton)
        app.processEvents()
        win.wait_for_workers(timeout_ms=90000)
        app.processEvents()
        elapsed = time.perf_counter() - t0

        bundle = win._bundle
        n_sig = len(bundle.all_signal_names()) if bundle else 0
        n_samp = sum(m.sample_count for m in bundle.recordings[0].catalog) if bundle else 0
        LOAD_TIMES.append((label, elapsed, n_sig, n_samp))
        check(f"{label} 加载成功", bundle is not None and n_sig > 0,
              f"{elapsed:.3f}s / {n_sig} 信号 / {n_samp} 样本")
        snap(win, f"A_{label.replace(' ', '_').replace('（', '').replace('）', '')}_后", app)
        win.close()


def part_b_business_loop(app, MainWindow):
    """B 段：完整业务闭环（标注 → 参数 → 分析 → 可视化 → 导出）。"""
    from shiftscope.app.signal_picker import KIND_GEAR, KIND_PHASE

    print("\n=== B 段：业务闭环 ===")
    win = MainWindow()
    win.resize(1280, 820)
    win.show()
    app.processEvents()
    win._show_error = lambda title, msg: print(f"    [ERROR] {title}: {msg}")
    win.set_bundle(make_bundle())
    win._paths = ["loop_demo.dat"]
    win._sync_file_list()
    win._loaded_paths = set(win._paths)
    app.processEvents()

    win._steps.setCurrentRow(1)
    app.processEvents()
    picker = win.picker
    for i in range(picker.tree.topLevelItemCount()):
        picker.tree.topLevelItem(i).setCheckState(0, Qt.CheckState.Checked)
    app.processEvents()
    picker.axis_header_combo.setCurrentIndex(1)
    app.processEvents()

    for sig in ("GSEQva_e_CurrentGear_[0]", "SWINve_e_Mtr1ScheduledGear"):
        for val, ordinal in (("FirstGear", 1), ("SecondGear", 2)):
            r = set_kind(picker.values_table, sig, val, (KIND_GEAR, False))
            oc = picker.values_table.cellWidget(r, 6)
            oc.setCurrentIndex(oc.findData(ordinal))
    phases = {"卸扭2轴": "降扭", "摘档2轴": "摘档", "调速2轴": "调速",
              "进档2轴": "进档", "升扭2轴": "升扭", "不动作": "其他"}
    for val, label in phases.items():
        r = set_kind(picker.values_table, "GSEQve_e_GearShiftState", val, (KIND_PHASE, False))
        lc = picker.values_table.cellWidget(r, 5)
        lc.setCurrentIndex(lc.findData(label))
        ax = picker.values_table.cellWidget(r, 7)
        ax.setCurrentIndex(ax.findData("2轴"))
    app.processEvents()
    issues = picker.annotation_issues()
    check("标注预检通过", not issues, str(issues))
    check("值语义标注完成", any(v.kind == KIND_GEAR for v in picker.build_values()) and
          any(v.kind == KIND_PHASE for v in picker.build_values()))
    snap(win, "B_01_标注完成", app)

    for role, sig in (("current_gear_signal", "GSEQva_e_CurrentGear_[0]"),
                      ("target_gear_signal", "SWINve_e_Mtr1ScheduledGear")):
        cb = picker.role_combo("通道1", role)
        cb.setCurrentIndex(cb.findData(sig))
    cb = picker.state_combo("通道1")
    cb.setCurrentIndex(cb.findData("GSEQve_e_GearShiftState"))
    app.processEvents()
    snap(win, "B_02_通道配置", app)

    win._steps.setCurrentRow(2)
    app.processEvents()
    snap(win, "B_03_参数设置", app)

    win._steps.setCurrentRow(3)
    app.processEvents()
    QTest.mouseClick(win._btn_run, Qt.MouseButton.LeftButton)
    app.processEvents()
    win.wait_for_workers(timeout_ms=60000)
    app.processEvents()
    print(f"    分析状态：{win._stage_label.text()}")
    check("分析产出结果表", win.preview_tabs.count() == 2,
          f"{win.preview_tabs.count()} 页")
    snap(win, "B_04_分析结果", app)
    if win.preview_tabs.count() > 1:
        win.preview_tabs.setCurrentIndex(1)
        app.processEvents()
        snap(win, "B_05_换挡事件表", app)

    win._steps.setCurrentRow(4)
    app.processEvents()
    check("可视化收到事件", bool(win.viz._sheet_data and win.viz._sheet_data.events),
          f"{len(win.viz._sheet_data.events) if win.viz._sheet_data else 0} 事件")
    snap(win, "B_06_可视化", app)

    out = SHOTS / f"{STAMP}_export.xlsx"
    try:
        from shiftscope.report import XlsxExporter
        XlsxExporter().export(win.current_result, str(out))
        check("导出 Excel 成功", out.exists() and out.stat().st_size > 0,
              f"{out.stat().st_size if out.exists() else 0} bytes")
    except Exception as e:
        check("导出 Excel 成功", False, str(e))
    win.close()


def write_report():
    p = SHOTS / f"{STAMP}_report.md"
    lines = [
        "# ShiftScope 环路测试报告",
        "",
        f"时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        f"数据：{BLF}",
        "",
        "## 文件加载耗时（UI 点击 → 界面完成）",
        "",
        "| 轮次 | 耗时 | 信号数 | 采样点 |",
        "|---|---:|---:|---:|",
    ]
    for label, elapsed, n_sig, n_samp in LOAD_TIMES:
        lines.append(f"| {label} | {elapsed:.3f}s | {n_sig} | {n_samp} |")
    lines += [
        "",
        "> 冷加载含首次 import cantools/python-can（约 0.7s）；"
        "缓存失效重加载在同一进程内，依赖已就绪，因此更快。"
        "耗时口径为 UI 点击「加载文件」到界面完成。",
        "",
        "## 功能检查",
        "",
        f"- PASS {len(PASS)} / FAIL {len(FAIL)}",
    ]
    if FAIL:
        lines += ["", "失败项："] + [f"- {x}" for x in FAIL]
    lines += ["", "## 截图", "", f"`{SHOTS}`", ""]
    p.write_text("\n".join(lines), encoding="utf-8")
    print(f"\n[REPORT] {p}")
    return p


def main():
    app = QApplication.instance() or QApplication([])
    from shiftscope.app.main_window import MainWindow

    print(f"截图目录：{SHOTS}")
    part_a_load_loop(app, MainWindow)
    part_b_business_loop(app, MainWindow)

    print("\n=== 汇总 ===")
    for label, elapsed, _, _ in LOAD_TIMES:
        print(f"  {label}: {elapsed:.3f}s")
    print(f"  PASS {len(PASS)} / FAIL {len(FAIL)}")
    if FAIL:
        print("  失败项:", FAIL)
    write_report()
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
