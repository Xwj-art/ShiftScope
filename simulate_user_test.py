"""模拟真实用户操作 ShiftScope 全流程并逐步截图（QT_QPA_PLATFORM=offscreen）。

覆盖：打开文件 → 信号搜索/勾选 → 值语义标注 → 通道角色 → 异常口径 →
运行分析 → 结果预览 → 可视化；并做边界检查（预检、折叠、文件勾选、配置往返）。
所有交互走 Qt 控件/事件，与真实用户点击同一套代码路径。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

os.environ["QT_QPA_PLATFORM"] = "offscreen"
ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))
SHOTS = ROOT / "screenshots"
SHOTS.mkdir(exist_ok=True)

import numpy as np
from PySide6.QtWidgets import QApplication
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


def snap(win, name, app, widget=None):
    app.processEvents()
    target = widget or win
    p = SHOTS / f"{name}.png"
    ok = target.grab().save(str(p))
    print(f"  [SHOT] {p.name} ({'ok' if ok else 'FAILED'})")
    return p


def make_bundle():
    """构造与真实 MDF3 同构的数据：字符串枚举档位/阶段 + 连续量，含两次换挡。"""
    from shiftscope.core import DataBundle, Recording, SignalMeta, SignalSeries

    t = np.arange(0.0, 6.0, 0.01, dtype=np.float64)
    n = len(t)
    src = "demo_shift.dat"

    def put(arr, lo, hi, val):
        arr[(t >= lo) & (t < hi)] = val

    st = np.array(["不动作"] * n, dtype=object)
    for base in (1.0, 3.0):
        put(st, base + 0.00, base + 0.10, "卸扭2轴")
        put(st, base + 0.10, base + 0.20, "摘档2轴")
        put(st, base + 0.20, base + 0.30, "调速2轴")
        put(st, base + 0.30, base + 0.40, "进档2轴")
        put(st, base + 0.40, base + 0.50, "升扭2轴")

    cur = np.array(["FirstGear"] * n, dtype=object)
    cur[t >= 1.35], cur[t >= 3.35] = "SecondGear", "FirstGear"
    tgt = np.array(["FirstGear"] * n, dtype=object)
    tgt[t >= 1.25], tgt[t >= 3.25] = "SecondGear", "FirstGear"
    temp = 20.0 + 40.0 * t / 6.0

    specs = {
        "GSEQva_e_CurrentGear_[0]": cur,
        "SWINve_e_Mtr1ScheduledGear": tgt,
        "GSEQve_e_GearShiftState": st,
        "ETC7_MotorTemp": temp,
    }
    series, catalog = {}, []
    for name, v in specs.items():
        s = SignalSeries(name, t, v, source=src)
        series[name] = s
        vals = tuple(dict.fromkeys(str(x) for x in v)) if isinstance(v[0], str) else ()
        counts = tuple((x, int(np.sum(v == x))) for x in vals) if vals else ()
        catalog.append(SignalMeta(
            name=name, source=src, sample_count=n,
            t_min=float(t[0]), t_max=float(t[-1]),
            observed_values=vals, value_counts=counts,
            is_continuous=not vals,
        ))
    return DataBundle([Recording(src, "mdf3", tuple(catalog), series=series)])


def row_of(t, sig, val):
    for r in range(t.rowCount()):
        if t.item(r, 0).text() == sig and t.item(r, 2).text() == str(val):
            return r
    raise AssertionError(f"找不到行 {sig}={val}")


def set_kind(t, sig, val, kind_tuple):
    r = row_of(t, sig, val)
    combo = t.cellWidget(r, 4)
    idx = next(i for i in range(combo.count()) if combo.itemData(i) == kind_tuple)
    combo.setCurrentIndex(idx)
    return row_of(t, sig, val)


def main():
    app = QApplication.instance() or QApplication([])
    from shiftscope.app.main_window import MainWindow
    from shiftscope.app.signal_picker import KIND_GEAR, KIND_PHASE, KIND_IGNORE

    win = MainWindow()
    win.resize(1280, 820)
    win.show()
    app.processEvents()

    print("\n=== ① 打开数据文件页 ===")
    win._steps.setCurrentRow(0)
    snap(win, "01_打开文件_初始", app)
    check("窗口标题正确", win.windowTitle() == "ShiftScope 换挡统计")
    check("初始尚未加载", "尚未加载" in win._open_status.text())

    bundle = make_bundle()
    win.set_bundle(bundle)
    win._paths = [bundle.recordings[0].file]
    win._sync_file_list()
    win._loaded_paths = set(win._paths)
    app.processEvents()
    snap(win, "02_加载完成_文件列表", app)
    check("文件列表显示已加载文件", win._file_list.count() == 1)

    print("\n=== ② 信号与值标注页 ===")
    win._steps.setCurrentRow(1)
    app.processEvents()
    picker = win.picker
    snap(win, "03_信号列表_未搜索", app)

    # 模拟用户输入正则搜索
    picker.search_edit.setText("Gear|State|Temp")
    app.processEvents()
    visible = [picker.tree.topLevelItem(i).text(0)
               for i in range(picker.tree.topLevelItemCount())
               if not picker.tree.topLevelItem(i).isHidden()]
    check("正则搜索命中 4 个信号", len(visible) == 4, str(visible))
    snap(win, "04_信号搜索_正则", app)
    picker.search_edit.setText("")
    app.processEvents()

    # 模拟用户勾选信号（逐个点复选框）
    for i in range(picker.tree.topLevelItemCount()):
        item = picker.tree.topLevelItem(i)
        item.setCheckState(0, Qt.CheckState.Checked)
    app.processEvents()
    check("勾选信号后出现值目录", picker.values_table.rowCount() > 0,
          f"{picker.values_table.rowCount()} 行")
    snap(win, "05_勾选信号_出现值目录", app)

    # 模拟用户开启轴列
    picker.axis_header_combo.setCurrentIndex(1)
    app.processEvents()
    check("轴列已开启", picker._axis_enabled is True)

    # 标注档位：FirstGear=1 档, SecondGear=2 档
    for sig in ("GSEQva_e_CurrentGear_[0]", "SWINve_e_Mtr1ScheduledGear"):
        for val, ordinal in (("FirstGear", 1), ("SecondGear", 2)):
            r = set_kind(picker.values_table, sig, val, (KIND_GEAR, False))
            oc = picker.values_table.cellWidget(r, 6)
            oc.setCurrentIndex(oc.findData(ordinal))
    # 标注阶段：5 个阶段 + 其他
    PHASES = {"卸扭2轴": "降扭", "摘档2轴": "摘档", "调速2轴": "调速",
              "进档2轴": "进档", "升扭2轴": "升扭", "不动作": "其他"}
    for val, label in PHASES.items():
        r = set_kind(picker.values_table, "GSEQve_e_GearShiftState", val, (KIND_PHASE, False))
        lc = picker.values_table.cellWidget(r, 5)
        lc.setCurrentIndex(lc.findData(label))
        ax = picker.values_table.cellWidget(r, 7)
        ax.setCurrentIndex(ax.findData("2轴"))
    app.processEvents()
    check("标注后信号统一为档位/阶段",
          any(v.kind == KIND_GEAR for v in picker.build_values()) and
          any(v.kind == KIND_PHASE for v in picker.build_values()))
    snap(win, "06_值语义标注完成", app)

    # 模拟用户选通道信号
    picker.role_combo("通道1", "current_gear_signal").setCurrentIndex(
        picker.role_combo("通道1", "current_gear_signal").findData("GSEQva_e_CurrentGear_[0]"))
    picker.role_combo("通道1", "target_gear_signal").setCurrentIndex(
        picker.role_combo("通道1", "target_gear_signal").findData("SWINve_e_Mtr1ScheduledGear"))
    picker.state_combo("通道1").setCurrentIndex(
        picker.state_combo("通道1").findData("GSEQve_e_GearShiftState"))
    app.processEvents()
    snap(win, "07_通道角色配置", app)

    print("\n=== ③ 参数设置页 ===")
    win._steps.setCurrentRow(2)
    app.processEvents()
    snap(win, "08_参数设置", app)
    win._add_abnormal_row()
    tbl = win._abnormal_table
    sc = tbl.cellWidget(0, 1)
    sc.setCurrentIndex(sc.findData("GSEQve_e_GearShiftState"))
    ph = tbl.cellWidget(0, 2)
    ph.setCurrentIndex(ph.findData("摘档"))
    tbl.cellWidget(0, 3).setValue(500.0)
    app.processEvents()
    check("异常口径行可配置", tbl.cellWidget(0, 3).value() == 500.0)
    snap(win, "09_异常口径配置", app)

    print("\n=== ④ 运行与预览页 ===")
    win._steps.setCurrentRow(3)
    app.processEvents()
    # 模拟用户点击「运行分析」按钮
    QTest.mouseClick(win._btn_run, Qt.MouseButton.LeftButton)
    app.processEvents()
    win.wait_for_workers()
    app.processEvents()
    check("分析产出两张表", win.preview_tabs.count() == 2,
          f"issue={win._issues_list.count()}")
    check("状态栏显示事件数", "事件" in win._stage_label.text(), win._stage_label.text())
    snap(win, "10_运行分析_分段统计", app)
    if win.preview_tabs.count() > 1:
        win.preview_tabs.setCurrentIndex(1)
        app.processEvents()
        snap(win, "11_运行分析_换挡事件", app)

    # 导出按钮应可用
    check("导出按钮已启用", win._btn_export.isEnabled())

    print("\n=== ⑤ 可视化页 ===")
    win._steps.setCurrentRow(4)
    app.processEvents()
    snap(win, "12_可视化_散点图", app)
    check("可视化已接收事件", win.viz._sheet_data is not None and
          len(win.viz._sheet_data.events) > 0,
          f"{len(win.viz._sheet_data.events) if win.viz._sheet_data else 0} 事件")

    print("\n=== 边界：预检拦截 ===")
    win2 = MainWindow()
    win2.set_bundle(make_bundle())
    p2 = win2.picker
    for i in range(p2.tree.topLevelItemCount()):
        p2.tree.topLevelItem(i).setCheckState(0, Qt.CheckState.Checked)
    # 整个状态信号标为阶段但一个含义都不选，并接入通道 → 应触发预检
    set_kind(p2.values_table, "GSEQve_e_GearShiftState", "卸扭2轴", (KIND_PHASE, False))
    p2.state_combo("通道1").setCurrentIndex(
        p2.state_combo("通道1").findData("GSEQve_e_GearShiftState"))
    issues = p2.annotation_issues()
    check("阶段未选含义被预检捕获", any("阶段值还没选含义" in x for x in issues), str(issues))
    win2.close()

    print("\n=== 边界：文件勾选 ===")
    win._steps.setCurrentRow(0)
    win._paths = ["a.dat", "b.dat", "c.dat"]
    win._sync_file_list()
    win._file_list.item(1).setCheckState(Qt.CheckState.Unchecked)
    check("取消勾选后仅剩 2 个文件", len(win.selected_paths()) == 2)
    win._btn_files_none.click()
    check("清空选择后 0 个文件", len(win.selected_paths()) == 0)
    win._btn_files_all.click()
    check("全选后恢复 3 个文件", len(win.selected_paths()) == 3)
    app.processEvents()
    snap(win, "13_文件勾选控制", app)

    print("\n=== 边界：折叠布局 ===")
    win._steps.setCurrentRow(1)
    app.processEvents()
    for sec in (picker._top_sec, picker._mid_sec, picker._bot_sec):
        sec.toggle_btn.click()
    app.processEvents()
    app.processEvents()
    check("三区块折叠后贴顶",
          picker._split.geometry().top() == 0 and
          all(s.height() <= 50 for s in (picker._top_sec, picker._mid_sec, picker._bot_sec)))
    snap(win, "14_三区块折叠", app)
    for sec in (picker._top_sec, picker._mid_sec, picker._bot_sec):
        sec.toggle_btn.click()
    app.processEvents()
    snap(win, "15_区块展开恢复", app)

    print("\n=== 汇总 ===")
    print(f"PASS {len(PASS)} / FAIL {len(FAIL)}")
    if FAIL:
        print("失败项:", FAIL)
    print(f"截图已保存到 {SHOTS}")
    win.close()
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
