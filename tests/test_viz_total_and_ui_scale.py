"""可视化总时间序列、统计卡片条高度与跨机界面缩放回归测试。"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import pytest

from _data import data_path


@pytest.fixture(scope="session")
def qapp():
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    yield app


def _make_table(n_types: int = 4, n_events: int = 12):
    from shiftscope.core import StatTable

    cols = ["序号", "文件", "档位切换", "是否重复", "桥", "2轴摘档(ms)", "时长(ms)"]
    rows = []
    for i in range(1, n_events + 1):
        t = i % n_types
        rows.append([
            i, "a.blf", f"{t + 1}档→{t + 2}档", "N", "", 100.0 + i, 500.0 + i * 3,
        ])
    return StatTable("换挡事件", cols, rows)


def test_total_time_plotted_without_time_columns(qapp):
    """只勾选「总时间」、未勾选任何时间列时，散点图应画出总时间序列。"""
    from shiftscope.viz.data import TOTAL_KEY, event_value
    from shiftscope.viz.panel import VizPanel

    viz = VizPanel()
    viz.resize(1100, 720)
    viz.show()
    viz.set_table(_make_table(n_types=3, n_events=9))
    viz.col_combo._popup._set_all(False)
    viz.total_chk.setChecked(True)
    qapp.processEvents()

    assert [c.key for c in viz.plot.columns] == [TOTAL_KEY]
    assert viz.plot.columns[0].label == "总时间"
    assert len(viz.plot.events) == 9
    assert all(event_value(e, TOTAL_KEY) == e.total_ms for e in viz.plot.events)
    # 上下界统计同样基于总时间序列
    items = viz.plot.events
    assert items and items[0].total_ms == 503.0
    assert viz.status.text() != ""
    viz.close()


def test_total_time_missing_column_keeps_clear_hint(qapp):
    """表里没有「时长(ms)」列时勾选总时间不应崩溃，并给出明确提示。"""
    from shiftscope.core import StatTable
    from shiftscope.viz.panel import VizPanel

    table = StatTable(
        "换挡事件",
        ["序号", "文件", "档位切换", "2轴摘档(ms)"],
        [[1, "a.blf", "1档→2档", 120.0]],
    )
    viz = VizPanel()
    viz.resize(900, 600)
    viz.show()
    viz.set_table(table)
    viz.col_combo._popup._set_all(False)
    viz.total_chk.setChecked(True)
    qapp.processEvents()
    assert viz.plot.columns == []
    assert "时长(ms)" in viz.plot.empty_text
    viz.close()


def test_total_stats_expanded_and_page_scrolls_with_many_types(qapp):
    """类型很多时卡片多行铺开、整页纵向滚动，散点图高度保持不变。"""
    from PySide6.QtWidgets import QScrollArea

    from shiftscope.viz.panel import VizPanel

    viz = VizPanel()
    viz.resize(1100, 720)
    viz.show()
    viz.set_table(_make_table(n_types=30, n_events=120))
    viz.total_chk.setChecked(True)
    qapp.processEvents()
    qapp.processEvents()

    strip = viz.total_stats._strip
    # 多行网格铺开：每行列数 > 1，行数 > 1，卡片区高度随行数增长
    assert strip._cols > 1
    assert strip.grid.rowCount() > 1
    assert strip.height() > 100
    # 卡片区自身不再有内部滚动条（由整页统一上下滚动）
    assert not strip.findChildren(QScrollArea)
    # 整页出现纵向滚动条，散点图固定高度不随类型数量变化
    assert viz._scroll.verticalScrollBar().maximum() > 0
    assert viz._scroll.horizontalScrollBar().maximum() == 0
    assert viz.plot.height() == VizPanel.PLOT_HEIGHT
    # 再次切换总时间后不累积旧卡片
    viz.total_chk.setChecked(False)
    viz.total_chk.setChecked(True)
    qapp.processEvents()
    qapp.processEvents()
    assert strip.grid.count() == 30
    assert viz.plot.height() == VizPanel.PLOT_HEIGHT
    # 类型很少时页面变短，散点图高度仍不变
    viz.set_table(_make_table(n_types=2, n_events=8))
    qapp.processEvents()
    qapp.processEvents()
    assert viz.plot.height() == VizPanel.PLOT_HEIGHT
    viz.close()


def test_hline_stats_cards_expand_in_grid(qapp):
    """区间统计卡片同样多行铺开（不再单行横向滚动）。"""
    from PySide6.QtWidgets import QScrollArea

    from shiftscope.viz.controls import HLineStatsBar
    from shiftscope.viz.data import ColStat

    bar = HLineStatsBar()
    bar.resize(1000, 200)
    bar.show()
    items = [ColStat(f"信号{i}", "#325AB4", 100.0 + i, 1, 2) for i in range(12)]
    bar.update_stats(items, 350.0, 50.0, False)
    qapp.processEvents()
    qapp.processEvents()
    strip = bar._strip
    assert strip._cols > 1
    assert strip.grid.rowCount() > 1
    assert strip.grid.count() == 12
    assert not strip.findChildren(QScrollArea)
    # 列数随宽度变化：窗口变窄后每行卡片减少
    cols_wide = strip._cols
    bar.resize(400, 200)
    qapp.processEvents()
    qapp.processEvents()
    assert strip._cols < cols_wide
    bar.close()


def test_total_series_points_and_legend_colored_by_shift_type(qapp):
    """多类型总时间：散点按换挡类型配色，图例按类型各给一个对应颜色的圆点。"""
    from shiftscope.viz.data import TOTAL_KEY, TOTAL_LABEL
    from shiftscope.viz.panel import VizPanel

    viz = VizPanel()
    viz.resize(1100, 720)
    viz.show()
    viz.set_table(_make_table(n_types=3, n_events=9))
    viz.col_combo._popup._set_all(False)
    viz.total_chk.setChecked(True)
    qapp.processEvents()

    plot = viz.plot
    types = plot.shift_types
    assert len(types) == 3
    # 每个事件的「总时间」点取自己类型的颜色，而不是同一个深灰
    colors = {plot._series_color(e, plot.columns[0]).name() for e in plot.events}
    assert colors == {t.color.lower() for t in types}
    # 图例：每种勾选类型一项，颜色与类型一致，标签带类型名
    items = plot._legend_items()
    assert len(items) == 3
    assert {c.lower() for c, _ in items} == {t.color.lower() for t in types}
    assert all(label.startswith(TOTAL_LABEL) and t.label in label
               for (_, label), t in zip(items, types))
    # 仅剩一种类型时图例退化为单个「总时间」项，仍用该类型颜色
    viz.shift_combo._popup._set_all(False)
    for it in viz.shift_combo._items:
        if it["label"] == types[0].label:
            it["checked"] = True
    viz.shift_combo.changed.emit()
    qapp.processEvents()
    items = plot._legend_items()
    assert items == [(types[0].color, TOTAL_LABEL)]
    assert plot.columns[0].key == TOTAL_KEY
    viz.close()


def test_ui_scale_follows_screen_resolution():
    """跨电脑按逻辑屏幕相对设计基准缩放，保持与设计机相同的比例。"""
    from shiftscope.app.main import compute_ui_scale

    assert compute_ui_scale(1280, 720) == pytest.approx(1.0)
    assert compute_ui_scale(1920, 1080) == pytest.approx(1.5)
    assert compute_ui_scale(2560, 1440) == pytest.approx(2.0)
    assert compute_ui_scale(3840, 2160) == pytest.approx(3.0)
    assert compute_ui_scale(0, 0) == pytest.approx(1.0)


def test_configure_ui_scale_respects_env_and_sets_factor(monkeypatch):
    from shiftscope.app import main as app_main

    monkeypatch.delenv("QT_SCALE_FACTOR", raising=False)
    monkeypatch.delenv("SHIFTSCOPE_UI_SCALE", raising=False)
    monkeypatch.setattr(app_main, "_system_logical_screen", lambda: (1920, 1080))
    assert app_main.configure_ui_scale() == pytest.approx(1.5)
    assert os.environ["QT_SCALE_FACTOR"] == "1.5000"

    # 显式覆盖优先于自动计算
    monkeypatch.setenv("QT_SCALE_FACTOR", "1.25")
    assert app_main.configure_ui_scale() == pytest.approx(1.25)
    monkeypatch.delenv("QT_SCALE_FACTOR")
    monkeypatch.setenv("SHIFTSCOPE_UI_SCALE", "1.75")
    assert app_main.configure_ui_scale() == pytest.approx(1.75)
    assert os.environ["QT_SCALE_FACTOR"] == "1.7500"
    monkeypatch.delenv("QT_SCALE_FACTOR", raising=False)
    monkeypatch.delenv("SHIFTSCOPE_UI_SCALE", raising=False)


def test_recording_get_many_matches_single_get_and_single_pass():
    """批量读帧（BLF 多报文单遍解压）与逐信号读取逐值一致。"""
    from shiftscope.ingest import _shiftscope_native as native
    from shiftscope.ingest.can_source import open_can

    if not hasattr(native, "blf_read_fids"):
        pytest.skip("原生扩展未包含 blf_read_fids")
    path = str(data_path("blf/CANFDDTU_CAN-MERGE_2026-11-26_09-31-12.BLF", extract=True))
    if not os.path.exists(path):
        pytest.skip("BLF 测试数据不可用")
    dbc = str(data_path("dbc/T1项目CAN通讯矩阵V4.5-MTCU.dbc"))
    b1 = open_can(path, "blf", [dbc])
    b2 = open_can(path, "blf", [dbc])
    rec1, rec2 = b1.recordings[0], b2.recordings[0]
    names = [m.name for m in rec1.catalog][:8]
    got_many = rec2.get_many(names)
    for name in names:
        a = rec1.get(name)
        b = got_many[name]
        assert np.array_equal(a.t, b.t), name
        assert np.array_equal(a.v, b.v, equal_nan=True), name
