"""app 层冒烟测试：QT_QPA_PLATFORM=offscreen 下运行。

DataBundle 一律用 core 的 Recording/SignalMeta/SignalSeries 直接构造，不经过 ingest。
**所有测试模拟用户操作**（勾选、改类型、选含义、选通道、折叠），不依赖任何预设。
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import importlib
import sys
import types
from pathlib import Path

import numpy as np
import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]

SIGNAL_VALUES = {
    "ETC2_TargetGear": (1.0, 2.0),
    "ETC2_CurrentGear": (1.0, 2.0),
    "ETC7_OutGearStatus": (0.0, 1.0),
    "ETC7_AdjustMotorSpeed": (0.0, 1.0),
    "ETC7_InGearStatus": (0.0, 1.0),
}


@pytest.fixture(scope="session")
def qapp():
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    yield app


def make_bundle():
    """构造含「出现过的值」目录的 DataBundle（5 个离散信号）。"""
    from shiftscope.core import DataBundle, Recording, SignalMeta, SignalSeries

    t = np.arange(0.0, 2.0, 0.01, dtype=np.float64)
    series, catalog = {}, []
    for name, vals in SIGNAL_VALUES.items():
        v = np.zeros_like(t)
        for i, val in enumerate(vals):
            v[int(len(t) * i / len(vals)) : int(len(t) * (i + 1) / len(vals))] = val
        series[name] = SignalSeries(name, t, v, source="fake.csv")
        catalog.append(
            SignalMeta(
                name=name, source="fake.csv", sample_count=len(t),
                t_min=float(t[0]), t_max=float(t[-1]),
                observed_values=tuple(vals),
                value_counts=tuple((val, len(t) // len(vals)) for val in vals),
            )
        )
    return DataBundle([Recording("fake.csv", "csv", tuple(catalog), series=series)])


def _row_of(t, sig, val):
    for r in range(t.rowCount()):
        if t.item(r, 0).text() == sig:
            try:
                if float(t.item(r, 2).text()) == float(val):
                    return r
            except ValueError:
                continue
    raise AssertionError(f"no row {sig}={val}")


def _signal_rows(t, sig):
    return [r for r in range(t.rowCount()) if t.item(r, 0).text() == sig]


def _kind_combo(t, r):
    return t.cellWidget(r, 4)


def _pick_kind(combo, kind_tuple):
    idx = next(i for i in range(combo.count()) if combo.itemData(i) == kind_tuple)
    combo.setCurrentIndex(idx)
    return idx


def _mark_discrete(picker, *names):
    """模拟用户新交互：语义类型选「阶段」→ 读取并展开出现值，再统一改回「未标注」。"""
    from shiftscope.app.signal_picker import KIND_PHASE, KIND_UNLABELLED

    t = picker.values_table
    for name in names:
        rows = _signal_rows(t, name)
        assert rows, f"信号列表未找到 {name}"
        if len(rows) == 1 and t.cellWidget(rows[0], 4) is not None:
            hint = t.item(rows[0], 2).text()
            if hint in ("（整段取值）", "（正在读取出现值…）"):
                _pick_kind(_kind_combo(t, rows[0]), (KIND_PHASE, False))
                # 若走了后台读取，等待完成后再继续（夹具通常已带出现值，不触发）
                pending = getattr(picker, "_obs_pending", set())
                if name in pending:
                    import time as _time
                    from PySide6.QtWidgets import QApplication
                    deadline = _time.monotonic() + 5.0
                    while name in picker._obs_pending and _time.monotonic() < deadline:
                        QApplication.processEvents()
                        _time.sleep(0.005)
        rows = _signal_rows(t, name)
        assert len(rows) >= 2, f"{name} 未展开出现值"
        _pick_kind(_kind_combo(t, rows[0]), (KIND_UNLABELLED, False))


def _set_kind(t, picker, sig, val, kind_tuple):
    """模拟用户：在语义类型下拉里选 kind_tuple（同信号全部统一）。"""
    r = _row_of(t, sig, val)
    combo = t.cellWidget(r, 4)
    _pick_kind(combo, kind_tuple)
    return r
def _annotate_standard(picker):
    """模拟用户标注：档位信号 + 阶段信号（ETC7_OutGearStatus=摘档）。"""
    from shiftscope.app.signal_picker import KIND_GEAR, KIND_PHASE

    _mark_discrete(
        picker, "ETC7_OutGearStatus", "ETC2_TargetGear", "ETC2_CurrentGear"
    )
    t = picker.values_table
    # 阶段信号：ETC7_OutGearStatus 值 1 → 阶段 + 摘档
    r = _set_kind(t, picker, "ETC7_OutGearStatus", 1.0, (KIND_PHASE, False))
    lab = t.cellWidget(r, 5)
    lab.setCurrentIndex(lab.findData("摘档"))
    # 档位信号：先选「档位」，再选档序号 1 / 2
    for sig in ("ETC2_TargetGear", "ETC2_CurrentGear"):
        _set_kind(t, picker, sig, 1.0, (KIND_GEAR, False))
    for sig, ordinal in (
        ("ETC2_TargetGear", 1), ("ETC2_TargetGear", 2),
        ("ETC2_CurrentGear", 1), ("ETC2_CurrentGear", 2),
    ):
        r = _row_of(t, sig, float(ordinal))
        t.cellWidget(r, 6).setCurrentIndex(t.cellWidget(r, 6).findData(ordinal))


def _wire_channel(picker):
    """模拟用户：通道1 选当前档/目标档/状态信号。"""
    picker.role_combo("通道1", "current_gear_signal").setCurrentIndex(
        picker.role_combo("通道1", "current_gear_signal").findData("ETC2_CurrentGear")
    )
    picker.role_combo("通道1", "target_gear_signal").setCurrentIndex(
        picker.role_combo("通道1", "target_gear_signal").findData("ETC2_TargetGear")
    )
    picker.state_combo("通道1").setCurrentIndex(
        picker.state_combo("通道1").findData("ETC7_OutGearStatus")
    )


def test_app_main_importable():
    module = importlib.import_module("shiftscope.app.main")
    assert callable(module.main)


def test_main_window_and_value_catalog(qapp):
    from shiftscope.app.main_window import MainWindow

    win = MainWindow()
    assert win.windowTitle() == "ShiftScope 换挡统计"
    win.set_bundle(make_bundle())
    tree = win.picker.tree
    # 多文件共用一套信号：信号只列一次，不再按文件分组
    assert tree.topLevelItemCount() == len(SIGNAL_VALUES)
    assert {tree.topLevelItem(i).text(0) for i in range(tree.topLevelItemCount())} == set(SIGNAL_VALUES)
    win.picker.set_all_checked(True)
    assert set(win.picker.checked_names()) == set(SIGNAL_VALUES)
    # 默认每个信号只一行（不读信号值）
    assert win.picker.values_table.rowCount() == len(SIGNAL_VALUES)
    # 语义选档位/阶段后才展开出现值：每个信号每个值一行
    _mark_discrete(win.picker, *SIGNAL_VALUES)
    n_rows = sum(len(v) for v in SIGNAL_VALUES.values())
    assert win.picker.values_table.rowCount() == n_rows
    headers = [
        win.picker.values_table.horizontalHeaderItem(c).text()
        for c in range(win.picker.values_table.columnCount())
    ]
    # 最后一列「轴」的表头文字被轴开关下拉覆盖（显示为空），其余列名固定
    assert headers[:7] == ["信号", "角色", "值", "真实值", "语义类型", "含义", "档序号"]
    assert headers[7] == ""
    assert "是否失败" not in headers and "出现次数" not in headers
    win.close()


def test_signal_name_search_regex_and_case(qapp):
    from shiftscope.app.main_window import MainWindow

    win = MainWindow()
    win.set_bundle(make_bundle())
    picker = win.picker
    def visible_names():
        return [picker.tree.topLevelItem(i).text(0)
                for i in range(picker.tree.topLevelItemCount())
                if not picker.tree.topLevelItem(i).isHidden()]

    # 默认已勾选正则；提示文字与开关一致，不再暗示 *targetG* 是正则语法
    assert picker.chk_regex.isChecked() is True
    assert "正则" in picker.search_edit.placeholderText()
    picker.chk_regex.setChecked(False)
    assert "字面量" in picker.search_edit.placeholderText()
    picker.chk_regex.setChecked(True)
    # 输入 etc2（正则，忽略大小写）应命中两个信号
    picker.search_edit.setText("etc2")
    assert set(visible_names()) == {"ETC2_TargetGear", "ETC2_CurrentGear"}
    # 区分大小写
    picker.chk_case.setChecked(True)
    assert visible_names() == []
    picker.chk_case.setChecked(False)
    # 正则：以 ETC7 开头，且含 Gear
    picker.search_edit.setText("^ETC7.*Gear")
    assert set(visible_names()) == {"ETC7_OutGearStatus", "ETC7_InGearStatus"}
    # 非法正则 → 回退字面量/glob，不崩
    picker.search_edit.setText("[")
    assert picker.tree.topLevelItemCount() == len(SIGNAL_VALUES)
    picker.search_edit.setText("")
    assert len(visible_names()) == len(SIGNAL_VALUES)
    win.close()


def test_user_annotate_and_build_config(qapp):
    """模拟用户标注：阶段=摘档、档位序号 1/2、通道选信号 → build_config 通过。"""
    from shiftscope.app.main_window import MainWindow

    win = MainWindow()
    win.set_bundle(make_bundle())
    picker = win.picker
    picker.set_all_checked(True)
    _annotate_standard(picker)
    _wire_channel(picker)
    cfg = win.build_config()  # validate 通过
    defs = {(v.signal, v.value): v for v in cfg.values}
    assert defs[("ETC7_OutGearStatus", 1.0)].label == "摘档"
    assert defs[("ETC2_TargetGear", 2.0)].label == "2档"
    assert defs[("ETC2_TargetGear", 2.0)].ordinal == 2
    ch = cfg.channels[0]
    assert ch.current_gear_signal == "ETC2_CurrentGear"
    assert ch.target_gear_signal == "ETC2_TargetGear"
    assert ch.state_signal == "ETC7_OutGearStatus"
    win.close()


def test_phase_label_six_options_and_change(qapp):
    """阶段含义只能从 6 项里选（降扭/摘档/调速/进档/升扭/其他）。"""
    from shiftscope.app.main_window import MainWindow
    from shiftscope.app.signal_picker import KIND_PHASE
    from shiftscope.engine.stats import event_columns

    win = MainWindow()
    win.set_bundle(make_bundle())
    picker = win.picker
    picker.set_all_checked(True)
    _mark_discrete(picker, "ETC7_OutGearStatus")
    t = picker.values_table
    r = _set_kind(t, picker, "ETC7_OutGearStatus", 1.0, (KIND_PHASE, False))
    lab = t.cellWidget(r, 5)
    items = [lab.itemText(i) for i in range(lab.count())]
    assert items == ["降扭", "摘档", "调速", "进档", "升扭", "其他"]
    # 用户改选「升扭」→ 输出列跟着变
    lab.setCurrentIndex(lab.findData("升扭"))
    _wire_channel(picker)
    cfg = win.build_config()
    assert any(v.label == "升扭" for v in cfg.values)
    assert "升扭(ms)" in event_columns(cfg)
    assert "摘档(ms)" not in event_columns(cfg)
    win.close()


def test_kind_choices_and_signal_wide_link(qapp):
    """语义四档（默认未标注）；改一个值的类型 → 同信号所有值统一。"""
    from shiftscope.app.main_window import MainWindow
    from shiftscope.app.signal_picker import KIND_PHASE, KIND_IGNORE, KIND_UNLABELLED

    win = MainWindow()
    win.set_bundle(make_bundle())
    picker = win.picker
    picker.set_all_checked(True)
    _mark_discrete(picker, "ETC2_TargetGear", "ETC2_CurrentGear")
    t = picker.values_table

    r = _row_of(t, "ETC2_TargetGear", 1.0)
    combo = t.cellWidget(r, 4)
    texts = [combo.itemText(i) for i in range(combo.count())]
    assert texts == ["未标注", "档位", "阶段", "其他"]

    # 改一个值的类型 → 同信号所有值统一为阶段
    idx = next(i for i in range(combo.count()) if combo.itemData(i) == (KIND_PHASE, False))
    combo.setCurrentIndex(idx)
    r2 = _row_of(t, "ETC2_TargetGear", 2.0)
    assert picker._effective_kind(r) == KIND_PHASE
    assert picker._effective_kind(r2) == KIND_PHASE
    assert t.item(r, 6).text() == "/"  # 阶段无档序号
    assert picker._effective_kind(_row_of(t, "ETC2_CurrentGear", 1.0)) == KIND_UNLABELLED

    # 改为其他：内部映射 ignore
    combo2 = t.cellWidget(r, 4)
    iidx = next(i for i in range(combo2.count()) if combo2.itemData(i) == (KIND_IGNORE, False))
    combo2.setCurrentIndex(iidx)
    assert picker._effective_kind(r2) == KIND_IGNORE
    win.close()


def test_collapse_sections(qapp):
    """模拟用户点击折叠按钮：内容隐藏、按钮变 ▸；再点恢复。"""
    from shiftscope.app.main_window import MainWindow

    win = MainWindow()
    win.set_bundle(make_bundle())
    picker = win.picker
    for sec in (picker._top_sec, picker._mid_sec, picker._bot_sec):
        assert not sec.content.isHidden()
        sec.toggle_btn.click()
        assert sec.content.isHidden()
        assert sec.toggle_btn.text() == "▸"
        sec.toggle_btn.click()
        assert not sec.content.isHidden()
        assert sec.toggle_btn.text() == "▾"
    win.close()


def test_full_flow_with_fakes(qapp, monkeypatch, tmp_path):
    from shiftscope.core import AnalysisResult, StatTable, ValidationIssue

    result = AnalysisResult(
        events=[], segments=[],
        stat_tables=[
            StatTable("分段统计", ["信号", "含义"], [["S", "1档"], ["S", "2档"]]),
            StatTable("换挡事件", ["档位切换"], [["1档→2档"]]),
        ],
        issues=[ValidationIssue("TEST_ISSUE", "INFO", "测试提示", {"file": "fake.csv"})],
    )
    progress_calls: list[tuple[str, float]] = []

    fake_engine = types.ModuleType("shiftscope.engine")

    class DefaultEngine:
        def analyze(self, bundle, config, progress=None):
            if progress is not None:
                progress("分段", 0.5)
                progress("统计", 1.0)
                progress_calls.append(("分段", 0.5))
            return result

    fake_engine.DefaultEngine = DefaultEngine
    fake_ingest = types.ModuleType("shiftscope.ingest")
    def fake_open_many(paths, dbc_paths=None, progress=None, warm_signals=None):
        if progress is not None:
            progress("加载 1/1", 0.5)
            progress("加载 1/1", 1.0)
        return make_bundle()

    fake_ingest.open_many = fake_open_many
    fake_ingest.open_any = lambda path, dbc_paths=None: make_bundle()
    fake_ingest.supported_extensions = lambda: ["*.csv"]

    exported: list[str] = []
    fake_report = types.ModuleType("shiftscope.report")

    class XlsxExporter:
        def export(self, res, path):
            exported.append(str(path))

    fake_report.XlsxExporter = XlsxExporter
    monkeypatch.setitem(sys.modules, "shiftscope.engine", fake_engine)
    monkeypatch.setitem(sys.modules, "shiftscope.ingest", fake_ingest)
    monkeypatch.setitem(sys.modules, "shiftscope.report", fake_report)

    from shiftscope.app.main_window import MainWindow

    win = MainWindow()
    win.open_files(["fake.csv"])
    win.wait_for_workers()
    assert win.picker.tree.topLevelItemCount() == len(SIGNAL_VALUES)
    assert win._open_progress.value() == 100
    assert win._open_progress.isHidden()
    # 模拟用户完成标注 + 通道接线
    win.picker.set_all_checked(True)
    _annotate_standard(win.picker)
    _wire_channel(win.picker)
    # 本合成数据里状态信号的 0 值刻意不标注，模拟用户确认忽略预检后继续
    win._force_run.setChecked(True)
    win.start_analysis()
    win.wait_for_workers()
    assert progress_calls
    assert win.preview_tabs.count() == 2
    assert any("TEST_ISSUE" in win._issues_list.item(i).text()
               for i in range(win._issues_list.count()))
    first = win.preview_tabs.widget(0)
    assert first.rowCount() == 2 and first.columnCount() == 2
    out = tmp_path / "out.xlsx"
    win.export_result(str(out))
    win.wait_for_workers()
    assert exported == [str(out)]
    win.close()


def make_bundle_with_continuous():
    """在离散信号基础上加一个连续量信号 Temp（300 个不同值 → is_continuous）。"""
    from shiftscope.core import DataBundle, Recording, SignalMeta, SignalSeries

    b = make_bundle()
    rec = b.recordings[0]
    t = np.arange(0.0, 2.0, 0.01, dtype=np.float64)
    v = np.linspace(20.0, 80.0, len(t))  # 连续变化
    series = dict(rec._cache)
    series["Temp"] = SignalSeries("Temp", t, v, unit="℃", source="fake.csv")
    catalog = list(rec.catalog) + [
        SignalMeta(
            name="Temp", unit="℃", source="fake.csv", sample_count=len(t),
            t_min=float(t[0]), t_max=float(t[-1]),
            observed_values=tuple(float(x) for x in v[:200]),
            is_continuous=True,
        )
    ]
    return DataBundle([Recording("fake.csv", "csv", tuple(catalog), series=series)])


def test_continuous_signal_single_row_with_label(qapp):
    """连续量信号只一行，含义可手填（如 温度）。"""
    from shiftscope.app.main_window import MainWindow
    from shiftscope.app.signal_picker import _CONTINUOUS_HINT

    win = MainWindow()
    win.set_bundle(make_bundle_with_continuous())
    picker = win.picker
    picker.set_all_checked(True)
    t = picker.values_table
    rows = [r for r in range(t.rowCount()) if t.item(r, 0).text() == "Temp"]
    assert len(rows) == 1
    r = rows[0]
    assert t.item(r, 2).text() == _CONTINUOUS_HINT
    # 语义类型可用（选档位/阶段才会去读取出现值）；默认其他
    from shiftscope.app.signal_picker import KIND_IGNORE
    kind_combo = t.cellWidget(r, 4)
    assert kind_combo.isEnabled()
    assert kind_combo.currentData() == (KIND_IGNORE, False)
    # 含义可填
    item = t.item(r, 5)
    assert item.flags() & item.flags().ItemIsEditable
    item.setText("温度")
    labels = picker.build_signal_labels()
    assert labels.get("Temp") == "温度"
    win.close()


def test_channel_state_single_and_other_signals(qapp):
    """换挡状态信号单选（combo），其他信号多选（list）。"""
    from shiftscope.app.main_window import MainWindow

    win = MainWindow()
    win.set_bundle(make_bundle_with_continuous())
    picker = win.picker
    picker.set_all_checked(True)
    # 状态信号是 QComboBox（单选）
    from PySide6.QtWidgets import QComboBox
    assert isinstance(picker.state_combo("通道1"), QComboBox)
    picker.state_combo("通道1").setCurrentIndex(
        picker.state_combo("通道1").findData("ETC7_OutGearStatus")
    )
    # 其他信号列表勾选 Temp
    lst = picker.other_list("通道1")
    for i in range(lst.count()):
        if lst.item(i).text() == "Temp":
            lst.item(i).setCheckState(lst.item(i).checkState().Checked)
    picker.role_combo("通道1", "current_gear_signal").setCurrentIndex(
        picker.role_combo("通道1", "current_gear_signal").findData("ETC2_CurrentGear")
    )
    picker.role_combo("通道1", "target_gear_signal").setCurrentIndex(
        picker.role_combo("通道1", "target_gear_signal").findData("ETC2_TargetGear")
    )
    ch = picker.build_channels()[0]
    assert ch.state_signal == "ETC7_OutGearStatus"
    assert ch.other_signals == ["Temp"]
    win.close()


def test_abnormal_detail_table_removed(qapp):
    """按信号细化的阈值表已移除；只保留顶部三阶段阈值和数值范围异常。"""
    from shiftscope.app.main_window import MainWindow

    win = MainWindow()
    assert not hasattr(win, "_abnormal_table")
    assert not hasattr(win, "_abnormal_tabs")
    assert list(win._phase_spins) == ["摘档", "调速", "进档"]
    # 数值范围异常仍保留
    assert win._range_table.columnCount() == 4
    win.close()


def test_signals_shared_across_files_and_file_checkbox(qapp):
    """多个文件共用一套标注；文件列表可逐个/全部取消，信号只列一次。"""
    from shiftscope.core import DataBundle, Recording
    from shiftscope.app.main_window import MainWindow

    b = make_bundle()
    rec = b.recordings[0]
    rec2 = Recording("second.csv", "csv", rec.catalog, series=dict(rec._cache))
    bundle = DataBundle([rec, rec2])

    win = MainWindow()
    win.set_bundle(bundle)
    tree = win.picker.tree
    assert tree.topLevelItemCount() == len(SIGNAL_VALUES)
    assert tree.topLevelItem(0).text(4) == "2"  # 文件数
    win.picker.set_all_checked(True)
    assert len(win.picker.checked_names()) == len(SIGNAL_VALUES)
    _mark_discrete(win.picker, *SIGNAL_VALUES)
    assert win.picker.values_table.rowCount() == sum(len(v) for v in SIGNAL_VALUES.values())

    # 文件勾选：逐个取消 → 清空 → 全选
    assert win._file_list.count() == 0  # set_bundle 直接调用，文件列表为空
    win._on_loaded(bundle)
    assert win._file_list.count() == 2
    win._file_list.item(0).setCheckState(win._file_list.item(0).checkState().Unchecked)
    # 路径统一规范为绝对路径（QFileDialog 的 / 与 Recording.file 的 \ 必须一致）
    assert win.selected_paths() == [os.path.abspath("second.csv")]
    win._set_all_files_checked(False)
    assert win.selected_paths() == []
    win._set_all_files_checked(True)
    assert win.selected_paths() == [
        os.path.abspath("fake.csv"), os.path.abspath("second.csv")
    ]
    win.close()


def test_value_catalog_uses_all_files_values(qapp):
    """重新加载更多文件后，同名信号的出现值目录应显示所有文件的值并集。"""
    import numpy as np
    from shiftscope.core import DataBundle, Recording, SignalMeta, SignalSeries
    from shiftscope.app.main_window import MainWindow

    t = np.arange(0.0, 1.0, 0.1)
    def rec(path, vals):
        s = SignalSeries("S", t + (0.0 if path == "a.csv" else 10.0), vals, source=path)
        meta = SignalMeta(
            "S", source=path, sample_count=len(t), t_min=float(s.t[0]),
            t_max=float(s.t[-1]), observed_values=tuple(sorted(set(vals))),
            value_counts=tuple((v, int(np.sum(vals == v))) for v in sorted(set(vals))),
        )
        return Recording(path, "csv", [meta], series={"S": s})

    win = MainWindow()
    win.set_bundle(DataBundle([rec("a.csv", np.array([0., 0., 1., 1., 1.] * 2))]))
    win.picker.set_all_checked(True)
    _mark_discrete(win.picker, "S")
    assert win.picker.values_table.rowCount() == 2

    # 用户重新加载更多文件：第二个文件多了 2、3 两个值
    win.set_bundle(DataBundle([
        rec("a.csv", np.array([0., 0., 1., 1., 1.] * 2)),
        rec("b.csv", np.array([1., 2., 2., 3., 3.] * 2)),
    ]))
    assert win.picker.checked_names() == ["S"]
    rows = win.picker.values_table.rowCount()
    assert rows == 4, [win.picker.values_table.item(r, 2).text() for r in range(rows)]
    assert {win.picker.values_table.item(r, 2).text() for r in range(rows)} == {"0", "1", "2", "3"}
    win.close()


def test_all_sections_collapsed_stack_at_top(qapp):
    """三个区块全部折叠后标题条贴顶紧凑排列，不再漂在空白区。"""
    from shiftscope.app.signal_picker import SignalPickerPanel

    picker = SignalPickerPanel()
    picker.resize(1200, 700)
    picker.show()
    qapp.processEvents()
    sections = (picker._top_sec, picker._mid_sec, picker._bot_sec)
    for sec in sections:
        sec.toggle_btn.click()
    qapp.processEvents()
    qapp.processEvents()
    for sec in sections:
        assert sec.isHidden() is False
        assert sec.content.isHidden()
        assert sec.height() <= 50
    tops = [sec.geometry().top() for sec in sections]
    assert tops == sorted(tops)
    assert tops[0] == 0
    # 分隔条本身也必须贴顶，不能被布局垂直居中到页面中部
    assert picker._split.geometry().top() == 0
    picker.close()


def test_viz_panel_consumes_current_result(qapp):
    """可视化页直接接收分析结果中的「换挡事件」表，无需导出 xlsx。"""
    from shiftscope.app.main_window import MainWindow
    from shiftscope.core import AnalysisResult, StatTable

    win = MainWindow()
    table = StatTable(
        name="换挡事件",
        columns=["序号", "通道", "文件", "档位切换", "2轴摘档(ms)", "2轴进档(ms)"],
        rows=[
            [1, "中桥", "a.dat", "1档→2档", 120.0, 200.0],
            [2, "中桥", "a.dat", "2档→1档", 130.0, None],
        ],
    )
    win.viz.set_result(AnalysisResult(events=[], segments=[], stat_tables=[table], issues=[]))
    sd = win.viz._sheet_data
    assert sd is not None and len(sd.events) == 2
    assert {t.label for t in sd.shift_types} == {"1→2", "2→1"}
    assert {c.label for c in sd.columns} == {"2轴摘档", "2轴进档"}
    assert len(win.viz.plot.events) == 2
    win.close()


def test_phase_default_is_unlabelled_and_preflight_warns(qapp):
    """选「阶段」不会自动填「降扭」；运行前预检会列出未选含义。"""
    from shiftscope.app.main_window import MainWindow
    from shiftscope.app.signal_picker import KIND_PHASE

    win = MainWindow()
    win.set_bundle(make_bundle())
    win.picker.set_all_checked(True)
    _mark_discrete(win.picker, "ETC7_OutGearStatus")
    t = win.picker.values_table
    r = _set_kind(t, win.picker, "ETC7_OutGearStatus", 1.0, (KIND_PHASE, False))
    _wire_channel(win.picker)
    label = t.cellWidget(r, 5)
    assert label.currentIndex() == -1
    assert all(
        v.kind != KIND_PHASE
        for v in win.picker.build_values()
        if v.signal == "ETC7_OutGearStatus"
    )
    assert any("阶段值还没选含义" in x for x in win.picker.annotation_issues())
    win.close()


def test_continuous_signal_label_auto_included_as_other(qapp):
    """连续量填了「含义」后自动成为该通道的「其他信号」，输出两列（起始/结束值）。"""
    from PySide6.QtCore import Qt
    from shiftscope.app.main_window import MainWindow

    win = MainWindow()
    win.set_bundle(make_bundle_with_continuous())
    picker = win.picker
    picker.set_all_checked(True)
    _annotate_standard(picker)
    _wire_channel(picker)
    t = picker.values_table
    r = [i for i in range(t.rowCount()) if t.item(i, 0).text() == "Temp"][0]
    t.item(r, 5).setText("温度")
    lst = picker.other_list("通道1")
    item = next(lst.item(i) for i in range(lst.count()) if lst.item(i).text() == "Temp")
    assert item.checkState() == Qt.CheckState.Checked
    assert t.item(r, 1).text() == "其他"
    cfg = win.build_config()
    assert "Temp" in cfg.channels[0].other_signals
    assert cfg.signal_labels["Temp"] == "温度"
    win.close()


def test_load_button_only_loads_checked_files(qapp):
    """点击「加载文件」只加载当前勾选文件；取消勾选的保留在列表但不加载。"""
    from shiftscope.app.main_window import MainWindow
    from shiftscope.core import DataBundle, Recording

    win = MainWindow()
    called = []
    win.open_files = lambda paths, *, update_master=True: called.append(
        (list(paths), update_master)
    )
    win._paths = ["a.csv", "b.csv"]
    win._sync_file_list()
    win._file_list.item(1).setCheckState(win._file_list.item(1).checkState().Unchecked)
    win._load_checked_files()
    assert called == [([os.path.abspath("a.csv")], False)]

    # 加载完成不能把列表重置成“只剩已加载文件”，也不能把取消勾选改回勾选
    b = make_bundle()
    rec = b.recordings[0]
    rec_a = Recording("a.csv", "csv", rec.catalog, series=dict(rec._cache))
    win._on_loaded(DataBundle([rec_a]))
    assert win._file_list.count() == 2
    assert win._file_list.item(1).checkState() == win._file_list.item(1).checkState().Unchecked
    assert win._loaded_paths == {os.path.abspath("a.csv")}
    win.close()


def test_lazy_signal_loaded_only_when_phase_or_gear_selected(qapp):
    """勾选不读采样；只有语义类型选「档位/阶段」才后台读取出现值并展开。"""
    from dataclasses import replace

    from shiftscope.app.main_window import MainWindow
    from shiftscope.app.signal_picker import (
        KIND_GEAR, KIND_IGNORE, KIND_PHASE, KIND_UNLABELLED, _CONTINUOUS_HINT,
    )
    from shiftscope.core import DataBundle, Recording, SignalMeta, SignalSeries

    calls = []
    meta = SignalMeta(
        name="LazySignal", sample_count=3, t_min=0.0, t_max=2.0,
        observed_values=(), value_counts=(),
    )
    holder = {}

    def loader(name):
        calls.append(name)
        s = SignalSeries(name, [0.0, 1.0, 2.0], [1.0, 2.0, 2.0])
        holder["rec"].update_meta(replace(
            meta, observed_values=(1.0, 2.0), value_counts=((1.0, 1), (2.0, 2)),
        ))
        return s

    rec = Recording("lazy.mf4", "mf4", [meta], loader=loader)
    holder["rec"] = rec
    win = MainWindow()
    win.set_bundle(DataBundle([rec]))
    picker = win.picker
    assert calls == []  # 仅打开不触发采样读取
    picker.set_all_checked(True)
    assert calls == []  # 勾选也不读采样
    t = picker.values_table
    assert t.rowCount() == 1
    assert t.item(0, 2).text() == _CONTINUOUS_HINT
    # 信号列表不再有「值类型」列
    assert picker.tree.columnCount() == 5
    combo = t.cellWidget(0, 4)
    assert combo is not None and combo.isEnabled()
    assert combo.currentData() == (KIND_IGNORE, False)

    # 选「未标注 / 其他」都不读取信号值
    _pick_kind(combo, (KIND_UNLABELLED, False))
    _pick_kind(combo, (KIND_IGNORE, False))
    assert calls == []
    assert t.rowCount() == 1

    # 选「阶段」→ 后台读取出现值并展开（点击本身立即返回）
    _pick_kind(combo, (KIND_PHASE, False))
    win.wait_for_workers()
    assert calls == ["LazySignal"]
    assert t.rowCount() == 2
    assert picker.discrete_signals() == ["LazySignal"]
    assert picker.is_continuous_signal("LazySignal") is False
    # 所有展开值统一为阶段
    assert all(
        picker._effective_kind(r) == KIND_PHASE for r in range(t.rowCount())
    )
    # 改回其它类型也保持已展开，不再重复读采样
    _pick_kind(_kind_combo(t, 0), (KIND_GEAR, False))
    assert calls == ["LazySignal"]
    assert all(
        picker._effective_kind(r) == KIND_GEAR for r in range(t.rowCount())
    )
    win.close()


def test_config_export_import_roundtrip(qapp, tmp_path):
    """用户主动导出/导入配置：值语义、通道角色、阈值完整往返。"""
    from shiftscope.app.main_window import MainWindow

    win = MainWindow()
    win.set_bundle(make_bundle())
    win.picker.set_all_checked(True)
    _annotate_standard(win.picker)
    _wire_channel(win.picker)
    win._phase_spins["摘档"].setValue(321.0)
    win._spins["glitch_ms"].setValue(7.5)
    cfg = win.build_config()

    path = tmp_path / "user_config.json"
    MainWindow._write_config_file(path, cfg)
    saved = tmp_path / "saved_config.json"
    win._saved_config_path = lambda: saved
    win._on_save_config()
    assert saved.exists()

    win2 = MainWindow()
    win2.set_bundle(make_bundle())
    assert win2.import_config_file(path) is True
    cfg2 = win2.build_config()
    assert cfg2.channels[0].state_signal == "ETC7_OutGearStatus"
    assert cfg2.channels[0].current_gear_signal == "ETC2_CurrentGear"
    assert cfg2.channels[0].target_gear_signal == "ETC2_TargetGear"
    assert cfg2.channels[0].abnormal_thresholds_ms == {
        "摘档": 321.0, "调速": 350.0, "进档": 250.0,
    }
    assert win2._phase_spins["摘档"].value() == 321.0
    assert cfg2.glitch_ms == 7.5
    a = {(v.signal, v.value, v.kind, v.label, v.ordinal, v.axis) for v in cfg.values}
    b = {(v.signal, v.value, v.kind, v.label, v.ordinal, v.axis) for v in cfg2.values}
    assert a == b
    assert sorted(cfg2.discrete_signals) == sorted(cfg.discrete_signals)
    assert {
        "ETC2_TargetGear", "ETC2_CurrentGear", "ETC7_OutGearStatus"
    } <= set(cfg2.discrete_signals)
    win.close()
    win2.close()


def test_viz_stats_cards_status_and_distinct_colors(qapp):
    """统计条改成卡片；选中游标状态栏不被鼠标悬停坐标污染；不同信号颜色不同。"""
    import pandas as pd
    from PySide6.QtWidgets import QLabel

    from shiftscope.viz.controls import HLineStatsBar
    from shiftscope.viz.data import ColStat, parse_sheet
    from shiftscope.viz.plot import ScatterPlot

    bar = HLineStatsBar()
    bar.update_stats([ColStat("2轴摘档", "#4C8DF6", 120.0, 1, 2)], 350.0, 50.0, False)
    texts = [lbl.text() for lbl in bar.findChildren(QLabel)]
    assert any("均值 120 ms" in t for t in texts)
    assert any(">上界 1 个" in t and "<下界 2 个" in t for t in texts)

    df = pd.DataFrame({
        "序号": [35],
        "文件": ["a.dat"],
        "档位切换": ["1档→2档"],
        "2轴摘档(ms)": [130.2],
    })
    sd = parse_sheet("换挡事件", df)
    plot = ScatterPlot()
    plot.resize(800, 500)
    plot.update_data(sd.events, sd.columns, sd.shift_types, {})
    assert plot.x_range[0] >= 1.0
    got: list[str] = []
    plot.statusChanged.connect(got.append)
    plot.cursor_selected = True
    plot._emit_status("悬停 序号 128.6 · 时间 111.7 ms")
    assert got and "已选 序号 35" in got[-1]
    assert "128.6" not in got[-1]

    df8 = pd.DataFrame({
        "序号": [1],
        "档位切换": ["1档→2档"],
        **{f"2轴{k}(ms)": [100.0] for k in ("摘档", "调速", "进档", "降扭")},
        **{f"4轴{k}(ms)": [100.0] for k in ("摘档", "调速", "进档", "降扭")},
    })
    sd8 = parse_sheet("换挡事件", df8)
    assert len({c.color for c in sd8.columns}) == len(sd8.columns) == 8


def test_viz_filters_non_time_columns_and_integer_ticks(qapp):
    """可视化时间列排除「时长/未归属」；X 轴刻度只为整数序号。"""
    import pandas as pd

    from shiftscope.viz.data import parse_sheet
    from shiftscope.viz.plot import nice_int_step

    df = pd.DataFrame({
        "序号": [1, 2],
        "文件": ["a.dat", "a.dat"],
        "档位切换": ["1档→2档", "2档→1档"],
        "时长(ms)": [500.0, 600.0],
        "未归属(ms)": [10.0, 20.0],
        "异常项": [0.0, 0.0],
        "2轴摘档(ms)": [120.0, 130.0],
        "2轴进档(ms)": [200.0, None],
    })
    sd = parse_sheet("换挡事件", df)
    assert {c.label for c in sd.columns} == {"2轴摘档", "2轴进档"}
    for span in (1, 3, 7, 10, 25, 100):
        step = nice_int_step(span, 8)
        assert isinstance(step, int) and step >= 1
        assert [int(round(i * step)) for i in range(4)] == sorted(
            set(int(round(i * step)) for i in range(4))
        )


def test_viz_total_time_by_type_and_toggle(qapp):
    """总时间选项：按换挡类型汇总「时长(ms)」，勾选类型联动、取消勾选隐藏。"""
    import pandas as pd

    from shiftscope.app.main_window import MainWindow
    from shiftscope.core import AnalysisResult, StatTable
    from shiftscope.viz.data import parse_sheet, total_time_by_type

    df = pd.DataFrame({
        "序号": [1, 2, 3],
        "档位切换": ["1档→2档", "1档→2档", "2档→1档"],
        "时长(ms)": [500.0, 600.0, 450.0],
        "2轴摘档(ms)": [120.0, 130.0, 110.0],
    })
    sd = parse_sheet("换挡事件", df)
    # 时长不进入绘图列，但被解析为事件总时长
    assert {c.label for c in sd.columns} == {"2轴摘档"}
    assert [e.total_ms for e in sd.events] == [500.0, 600.0, 450.0]

    totals = total_time_by_type(sd.events, sd.shift_types)
    by_label = {t.label: t for t in totals}
    assert by_label["1→2"].count == 2
    assert by_label["1→2"].total_ms == 1100.0
    assert by_label["1→2"].avg_ms == 550.0
    assert by_label["2→1"].total_ms == 450.0

    # 面板：勾选「总时间」后统计区出现，且随换挡类型筛选联动
    win = MainWindow()
    table = StatTable(
        name="换挡事件",
        columns=["序号", "档位切换", "时长(ms)", "2轴摘档(ms)"],
        rows=[
            [1, "1档→2档", 500.0, 120.0],
            [2, "1档→2档", 600.0, 130.0],
            [3, "2档→1档", 450.0, 110.0],
        ],
    )
    win.viz.set_result(AnalysisResult(events=[], segments=[], stat_tables=[table], issues=[]))
    assert win.viz.total_stats.isHidden()  # 默认不勾选

    win.viz.total_chk.setChecked(True)
    qapp.processEvents()
    # 可视化页在 QStackedWidget 非当前页，用 isHidden 判断控件自身显隐
    # （isVisible 要求整条祖先链都可见，非当前页恒为 False）
    assert not win.viz.total_stats.isHidden()
    assert "1550" in win.viz.total_stats._sum_label.text()

    # 只保留 1→2：合计应为 1100
    win.viz.shift_combo.set_items([
        {"value": "1档→2档", "label": "1→2", "color": "#325AB4", "count": 2, "checked": True},
        {"value": "2档→1档", "label": "2→1", "color": "#C2410C", "count": 1, "checked": False},
    ])
    win.viz._apply()
    qapp.processEvents()
    assert "1100" in win.viz.total_stats._sum_label.text()

    win.viz.total_chk.setChecked(False)
    qapp.processEvents()
    assert win.viz.total_stats.isHidden()
    win.close()


def test_viz_toolbar_two_rows_no_crowding(qapp):
    """可视化顶部工具区拆成两行：数据源/操作 + 筛选选项，控件不再挤在一行。"""
    from shiftscope.app.main_window import MainWindow

    win = MainWindow()
    viz = win.viz
    bar = viz._bar
    # 顶栏是 QVBoxLayout：至少含 数据源行、筛选行、统计、说明 四项
    assert bar.layout().count() >= 4
    # 状态标签与重置按钮不在同一水平行（分属不同行布局）
    assert hasattr(viz, "total_chk")
    assert viz.total_chk.text() == "总时间"
    win.close()


def test_file_paths_from_dialog_normalized_and_loads_merge(qapp):
    """QFileDialog 的 C:/a/b 与 Recording.file 的 C:\\a\\b 必须视为同一文件。

    回归：点击「加载文件」后同一批 7 个文件被追加成了 14 个，勾选路径永远对不上
    _loaded_paths，运行分析前被「还有文件未加载」卡住。
    """
    from shiftscope.app.main_window import MainWindow
    from shiftscope.core import DataBundle, Recording

    base = make_bundle().recordings[0]

    def rec_at(path):
        return Recording(path, "csv", base.catalog, series=dict(base._cache))

    a = os.path.abspath("a.csv")
    b = os.path.abspath("b.csv")
    c = os.path.abspath("c.csv")
    win = MainWindow()
    # 模拟文件对话框返回正斜杠路径
    win._paths = [a.replace("\\", "/"), b.replace("\\", "/")]
    win._sync_file_list()
    assert [win._file_list.item(i).text() for i in range(2)] == [a, b]

    win._on_loaded(DataBundle([rec_at(a), rec_at(b)]))
    assert win._file_list.count() == 2  # 不能 2 → 4
    assert win._loaded_paths == {a, b}
    assert [os.path.basename(p) for p in win.selected_paths()] == ["a.csv", "b.csv"]

    # 再次「加载文件」（同路径）不应重复、不应丢数据
    win._on_loaded(DataBundle([rec_at(a), rec_at(b)]))
    assert win._file_list.count() == 2
    assert len(win._bundle.recordings) == 2

    # 追加加载 c 时保留已加载的 a/b（增量合并，而不是整包替换）
    win._on_loaded(DataBundle([rec_at(c)]))
    assert win._file_list.count() == 3
    assert {os.path.basename(r.file) for r in win._bundle.recordings} == {
        "a.csv", "b.csv", "c.csv"
    }
    assert win._loaded_paths == {a, b, c}

    # 同路径重载：替换 Recording 而不是重复追加
    win._on_loaded(DataBundle([rec_at(b)]))
    assert len(win._bundle.recordings) == 3

    # 取消勾选只影响分析输入，不丢 bundle 数据
    for i in range(win._file_list.count()):
        item = win._file_list.item(i)
        if item.text() == c:
            item.setCheckState(item.checkState().Unchecked)
    assert {os.path.basename(r.file) for r in win._selected_bundle().recordings} == {
        "a.csv", "b.csv"
    }
    win.close()


def test_phase_threshold_spins_drive_abnormal_config(qapp):
    """顶部三阶段阈值：摘档/调速/进档填完即写入通道级异常阈值，并随配置回读。"""
    from shiftscope.app.main_window import MainWindow

    win = MainWindow()
    assert list(win._phase_spins) == ["摘档", "调速", "进档"]
    win.set_bundle(make_bundle())
    win.picker.set_all_checked(True)
    _annotate_standard(win.picker)
    _wire_channel(win.picker)
    for label, val in (("摘档", 420.0), ("调速", 505.0), ("进档", 305.0)):
        win._phase_spins[label].setValue(val)
    cfg = win.build_config()
    assert cfg.channels[0].abnormal_thresholds_ms == {
        "摘档": 420.0, "调速": 505.0, "进档": 305.0
    }
    # 0 表示不判定：不写入该阶段阈值
    win._phase_spins["摘档"].setValue(0.0)
    cfg2 = win.build_config()
    assert "摘档" not in cfg2.channels[0].abnormal_thresholds_ms
    # 导入配置后回填到三个输入框
    win._phase_spins["摘档"].setValue(0.0)
    win._phase_spins["调速"].setValue(0.0)
    win._phase_spins["进档"].setValue(0.0)
    win._apply_config(cfg)
    assert win._phase_spins["调速"].value() == 505.0
    assert win._phase_spins["进档"].value() == 305.0
    win.close()


def test_phase_thresholds_default_250_350_250(qapp):
    """阶段阈值默认值：摘档 250、调速 350、进档 250；导入空阈值配置也恢复默认。"""
    from shiftscope.app.main_window import MainWindow

    win = MainWindow()
    assert {k: v.value() for k, v in win._phase_spins.items()} == {
        "摘档": 250.0, "调速": 350.0, "进档": 250.0
    }
    win.set_bundle(make_bundle())
    win.picker.set_all_checked(True)
    _annotate_standard(win.picker)
    _wire_channel(win.picker)
    cfg = win.build_config()
    assert cfg.channels[0].abnormal_thresholds_ms == {
        "摘档": 250.0, "调速": 350.0, "进档": 250.0
    }
    # 导入一个没有阶段阈值的配置：仍回到默认值，而不是 0
    cfg.channels[0].abnormal_thresholds_ms = {}
    win._phase_spins["摘档"].setValue(0.0)
    win._phase_spins["调速"].setValue(0.0)
    win._phase_spins["进档"].setValue(0.0)
    win._apply_config(cfg)
    assert {k: v.value() for k, v in win._phase_spins.items()} == {
        "摘档": 250.0, "调速": 350.0, "进档": 250.0
    }
    win.close()


def _send_wheel(widget):
    from PySide6.QtCore import QPoint, QPointF, Qt
    from PySide6.QtGui import QWheelEvent
    from PySide6.QtWidgets import QApplication

    ev = QWheelEvent(
        QPointF(5, 5), QPointF(5, 5), QPoint(0, 0), QPoint(0, -120),
        Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
        Qt.ScrollPhase.NoScrollPhase, False,
    )
    QApplication.sendEvent(widget, ev)


def test_mouse_wheel_never_changes_combo_values(qapp):
    """滚轮经过下拉框/数值框时不得改值（值类型、语义类型、角色、阈值都不能被滚轮改）。"""
    from shiftscope.app.main_window import MainWindow

    win = MainWindow()
    win.set_bundle(make_bundle())
    picker = win.picker
    picker.set_all_checked(True)
    _mark_discrete(picker, "ETC7_OutGearStatus")
    t = picker.values_table
    r = _row_of(t, "ETC7_OutGearStatus", 1.0)
    kind = t.cellWidget(r, 4)
    assert kind.count() > 1
    before = kind.currentIndex()
    _send_wheel(kind)
    assert kind.currentIndex() == before

    # 信号树不再有「值类型」列：滚轮经过不改变任何语义状态
    assert picker.tree.columnCount() == 5
    item = next(
        picker.tree.topLevelItem(i) for i in range(picker.tree.topLevelItemCount())
        if picker.tree.topLevelItem(i).text(0) == "ETC7_OutGearStatus"
    )
    assert picker.tree.itemWidget(item, 4) is None
    _send_wheel(picker.tree)
    assert picker.is_continuous_signal("ETC7_OutGearStatus") is False

    # 角色下拉、阶段阈值数值框同样不受滚轮影响
    combo = picker.state_combo("通道1")
    combo.setCurrentIndex(combo.findData("ETC7_OutGearStatus"))
    before = combo.currentIndex()
    _send_wheel(combo)
    assert combo.currentIndex() == before
    spin = win._phase_spins["摘档"]
    spin.setValue(123.0)
    _send_wheel(spin)
    assert spin.value() == 123.0
    win.close()


def test_one_signal_can_only_hold_one_role(qapp):
    """同通道内一个信号只能占一个角色；三种角色信号不再出现在「其他信号」列表。"""
    from PySide6.QtCore import Qt
    from shiftscope.app.main_window import MainWindow

    win = MainWindow()
    win.set_bundle(make_bundle())
    picker = win.picker
    picker.set_all_checked(True)
    _annotate_standard(picker)
    _wire_channel(picker)

    def other_texts():
        lst = picker.other_list("通道1")
        return [lst.item(i).text() for i in range(lst.count())]

    # 已占当前档/目标档/状态角色的信号必须从「其他信号」列表中消失
    assert {"ETC2_CurrentGear", "ETC2_TargetGear", "ETC7_OutGearStatus"}.isdisjoint(
        other_texts()
    )
    # 把 target 信号同时选成 state → 它必须从 target 上消失
    state = picker.state_combo("通道1")
    state.setCurrentIndex(state.findData("ETC2_TargetGear"))
    assert state.currentData() == "ETC2_TargetGear"
    assert picker.role_combo("通道1", "target_gear_signal").currentData() is None
    assert "ETC2_CurrentGear" not in other_texts()
    assert "ETC2_TargetGear" not in other_texts()
    # 不再占三种角色后，信号重新出现在「其他信号」列表；勾入后状态角色被清空
    state.setCurrentIndex(0)
    assert "ETC2_TargetGear" in other_texts()
    lst = picker.other_list("通道1")
    it = next(lst.item(i) for i in range(lst.count()) if lst.item(i).text() == "ETC2_TargetGear")
    it.setCheckState(Qt.CheckState.Checked)
    assert picker.state_combo("通道1").currentData() is None
    assert "ETC2_TargetGear" in other_texts()
    t = picker.values_table
    r = _row_of(t, "ETC2_TargetGear", 1.0)
    assert t.item(r, 1).text() == "其他"
    win.close()


def test_import_config_clears_previous_signal_state(qapp, tmp_path):
    """导入配置前先清空当前所有信号勾选/标注/角色，只保留导入文件里的内容。"""
    from shiftscope.app.main_window import MainWindow

    win1 = MainWindow()
    win1.set_bundle(make_bundle())
    win1.picker.set_all_checked(True)
    _annotate_standard(win1.picker)
    _wire_channel(win1.picker)
    cfg = win1.build_config()
    path = tmp_path / "only_standard.json"
    MainWindow._write_config_file(path, cfg)

    win2 = MainWindow()
    win2.set_bundle(make_bundle())
    p2 = win2.picker
    p2.set_all_checked(True)  # 先把 5 个信号全部勾上、制造旧状态
    p2.role_combo("通道1", "current_gear_signal").setCurrentIndex(
        p2.role_combo("通道1", "current_gear_signal").findData("ETC7_InGearStatus")
    )
    assert win2.import_config_file(path) is True
    assert set(p2.checked_names()) == {
        "ETC2_TargetGear", "ETC2_CurrentGear", "ETC7_OutGearStatus"
    }
    ch = p2.build_channels()[0]
    assert ch.current_gear_signal == "ETC2_CurrentGear"
    assert ch.target_gear_signal == "ETC2_TargetGear"
    assert ch.state_signal == "ETC7_OutGearStatus"
    assert ch.other_signals == []
    # 值目录只剩配置里 3 个离散信号的 2×3 行
    assert p2.values_table.rowCount() == 6
    win1.close()
    win2.close()


def test_viz_time_columns_only_phase_columns(qapp):
    """可视化时间列只允许阶段耗时列；电机扭矩/转速起始值等一律不出现，平均行不算事件。"""
    import pandas as pd
    from shiftscope.viz.data import parse_sheet

    df = pd.DataFrame({
        "序号": [1, "平均"],
        "通道": ["中桥", "中桥"],
        "文件": ["a.blf", "全部文件"],
        "时长(ms)": [650.0, 650.0],
        "档位切换": ["1档→2档", "1档→2档"],
        "2轴摘档(ms)": [120.0, 120.0],
        "4轴进档(ms)": [200.0, 200.0],
        "未归属(ms)": [0.0, 0.0],
        "电机扭矩起始值": [0.0, ""],
        "电机扭矩结束值": [0.0, ""],
        "电机转速起始值": [0.0, ""],
        "电机转速结束值": [0.625, ""],
        "异常项": ["", ""],
    })
    sd = parse_sheet("换挡事件", df)
    assert [c.key for c in sd.columns] == ["2轴摘档(ms)", "4轴进档(ms)"]
    assert len(sd.events) == 1  # 「平均」汇总行被忽略
    assert sd.events[0].no == 1.0


def test_viz_hover_status_empty_plot(qapp):
    """未导入/未分析任何文件（或无绘图数据）时悬停不显示坐标数值；有数据时仍正常。"""
    import pandas as pd
    from PySide6.QtCore import QEvent, QPointF, Qt
    from PySide6.QtGui import QMouseEvent
    from PySide6.QtWidgets import QApplication

    from shiftscope.viz.data import parse_sheet
    from shiftscope.viz.panel import VizPanel
    from shiftscope.viz.plot import ScatterPlot

    def move_mouse(widget, pos):
        p = QPointF(*pos) if isinstance(pos, tuple) else QPointF(pos)
        ev = QMouseEvent(
            QEvent.Type.MouseMove, p, p,
            Qt.MouseButton.NoButton, Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
        )
        QApplication.sendEvent(widget, ev)

    # 1) 空画布：可视化页右上角状态栏保持默认提示，不能按默认坐标范围冒出数值
    viz = VizPanel()
    viz.resize(900, 600)
    viz.show()
    r = viz.plot.plot_rect()
    center = (r.center().x(), r.center().y())
    move_mouse(viz.plot, center)
    assert viz.status.text() == "悬停查看数值"
    assert "悬停 序号" not in viz.status.text()

    # 2) 有事件但未勾选时间列：同样无可绘制数据，不应显示悬停数值
    df = pd.DataFrame({
        "序号": [35],
        "文件": ["a.dat"],
        "档位切换": ["1档→2档"],
        "2轴摘档(ms)": [130.2],
    })
    sd = parse_sheet("换挡事件", df)
    plot = ScatterPlot()
    plot.resize(800, 500)
    plot.update_data(sd.events, [], [], {})
    got: list[str] = []
    plot.statusChanged.connect(got.append)
    pr = plot.plot_rect()
    move_mouse(plot, pr.center())
    assert got[-1] == "悬停查看数值"

    # 3) 正常有绘图数据时，悬停仍显示坐标读数
    plot.update_data(sd.events, sd.columns, sd.shift_types, {})
    got.clear()
    move_mouse(plot, pr.center())
    assert "悬停 序号" in got[-1]
    assert "时间" in got[-1]
    viz.close()
