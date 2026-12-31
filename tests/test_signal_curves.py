"""信号曲线独立窗口与渲染层测试（QT_QPA_PLATFORM=offscreen）。"""
from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import pytest

from shiftscope.core import DataBundle, Recording, SignalMeta, SignalSeries
from shiftscope.viz.signal_curves import (
    SignalCurvesCanvas,
    build_file_spans,
    curve_colors,
    decimate_step,
    inverse_bg,
    pick_annotation_indices,
)


@pytest.fixture()
def qapp():
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    yield app


def make_bundle(files=("a.csv", "b.csv"), name="SIG_A", t_end=3.0):
    recs = []
    for path in files:
        t = np.arange(0.0, t_end, 0.01)
        v = (np.sin(t) > 0).astype(float)
        s = SignalSeries(name, t, v)
        meta = SignalMeta(name, t_min=0.0, t_max=float(t[-1]), sample_count=len(t))
        recs.append(Recording(path, "csv", [meta], series={name: s}))
    return DataBundle(recs)


def wait_worker(win, timeout_ms=3000):
    from PySide6.QtWidgets import QApplication

    worker = win._worker
    if worker is not None and worker.isRunning():
        worker.wait(timeout_ms)
    QApplication.processEvents()
    QApplication.processEvents()


def test_signal_search_shared_filter_and_dialog(qapp):
    """搜索弹窗复用主窗口的正则/字面量筛选与「全选(当前筛选)」。"""
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QListWidgetItem

    from shiftscope.app.signal_curves_window import SignalSearchDialog
    from shiftscope.app.signal_picker import compile_signal_filter, signal_search_placeholder

    assert compile_signal_filter("etc2.*gear").search("ETC2_CurrentGear")
    assert compile_signal_filter("etc2.*gear", regex=False).search("ETC2_CurrentGear") is None
    assert compile_signal_filter("etc2.*gear", regex=False).search("xetc2.*gear")
    assert compile_signal_filter("ETC2.*Gear", regex=True, case_sensitive=True).search("etc2_gear") is None
    assert compile_signal_filter("*Gear").search("ETC2_CurrentGear")  # 非法正则通配兜底
    assert "正则" in signal_search_placeholder(True)
    assert "字面量" in signal_search_placeholder(False)

    dlg = SignalSearchDialog()
    dlg.set_signals(["ETC2_TargetGear", "ETC2_CurrentGear", "Motor_Temp"])
    dlg.search_edit.setText("ETC2.*Gear")
    visible = [dlg.list.item(i).text() for i in range(dlg.list.count())
               if not dlg.list.item(i).isHidden()]
    assert visible == ["ETC2_TargetGear", "ETC2_CurrentGear"]

    dlg.btn_all.click()
    checked = [dlg.list.item(i).text() for i in range(dlg.list.count())
               if dlg.list.item(i).checkState() == Qt.CheckState.Checked]
    assert checked == visible
    got = []
    dlg.add_requested.connect(got.append)
    dlg.btn_add.click()
    assert got == [visible]
    # 添加后复选框复位，便于继续搜索选择
    assert all(dlg.list.item(i).checkState() == Qt.CheckState.Unchecked
               for i in range(dlg.list.count()))
    dlg.close()


def test_curves_entry_blue_and_add_unchecked_then_toggle(qapp):
    """蓝色无序号入口打开独立窗口；新添加默认未勾选，勾选后异步出曲线，取消即消失。"""
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QColor

    from shiftscope.app.main_window import MainWindow

    win = MainWindow()
    win.set_bundle(make_bundle())
    row = win._curves_step_row
    item = win._steps.item(row)
    assert item.text() == "信号曲线"
    assert "⑥" not in item.text()
    assert item.background().color() == QColor("#1565C0")
    # 真正渲染的像素也必须是蓝底（QSS ::item 会覆盖 item brush，靠 delegate 保证）
    win._steps.show()
    qapp.processEvents()
    rect = win._steps.visualItemRect(item)
    img = win._steps.grab().toImage()
    dpr = img.width() / max(1, win._steps.width())
    assert img.pixelColor(int(rect.center().x() * dpr),
                          int(rect.center().y() * dpr)) == QColor("#1565C0")

    win._steps.setCurrentRow(row)
    cw = win.curves_window
    assert cw is not None and cw.isVisible()
    assert win._steps.currentRow() == 0  # 主窗口步骤页不变
    assert cw.signal_list.count() == 0
    assert cw.canvas.signals == []

    # 「添加信号」按钮 → 默认未勾选、无曲线
    cw.add_signals(["SIG_B"])
    assert cw.signal_list.item(0).checkState() == Qt.CheckState.Unchecked
    assert cw.canvas.signals == []

    # 右键搜索选中 → 立即勾选，后台解码完成后曲线出现（每文件一段）
    cw.search_dialog.add_requested.emit(["SIG_A"])
    assert cw.signal_list.count() == 2
    assert cw.signal_list.item(1).checkState() == Qt.CheckState.Checked
    assert cw.canvas.signals == ["SIG_A"]
    qapp.processEvents()
    wait_worker(cw)
    assert "SIG_A" in cw.canvas.data
    assert len(cw.canvas.data["SIG_A"].segments) == 2

    # 取消勾选 → 曲线消失，但缓存保留（再次勾选立即显示）
    cw.signal_list.item(1).setCheckState(Qt.CheckState.Unchecked)
    assert cw.canvas.signals == []
    cw.signal_list.item(1).setCheckState(Qt.CheckState.Checked)
    assert cw.canvas.signals == ["SIG_A"]
    assert "SIG_A" in cw.canvas.data
    win.close()


def test_curves_delete_confirm_when_checked(qapp, monkeypatch):
    """删除已勾选信号需弹确认框；未勾选信号直接删除。"""
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QMessageBox

    from shiftscope.app.main_window import MainWindow

    win = MainWindow()
    win.set_bundle(make_bundle())
    cw = win.open_signal_curves_window()
    cw.add_signals(["SIG_A", "SIG_B"])
    cw.signal_list.item(0).setCheckState(Qt.CheckState.Checked)
    qapp.processEvents()
    wait_worker(cw)
    assert cw.canvas.signals == ["SIG_A"]

    asked = []
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: (asked.append(1), QMessageBox.StandardButton.No)[1])
    cw.signal_list.selectAll()
    cw.remove_selected()
    assert asked and cw.signal_list.count() == 2
    assert cw.canvas.signals == ["SIG_A"]

    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
    cw.remove_selected()
    assert cw.signal_list.count() == 0
    assert cw.canvas.signals == []
    assert "SIG_A" not in cw.canvas.data

    # 未勾选信号删除不再弹窗
    asked.clear()
    cw.add_signals(["SIG_B"])
    cw.signal_list.item(0).setSelected(True)
    cw.remove_selected()
    assert not asked and cw.signal_list.count() == 0
    win.close()


def test_file_spans_reset_zero_and_inverse_background(qapp):
    """多文件按文件顺序拼接、各自从 0 计时；分隔线为背景完全反色。"""
    from PySide6.QtGui import QColor

    bundle = make_bundle(("first.csv", "second.csv", "third.csv"))
    spans = build_file_spans(bundle)
    assert len(spans) == 3
    assert spans[0].start == 0.0
    assert spans[1].start == pytest.approx(spans[0].duration)
    assert spans[2].start == pytest.approx(spans[1].end)

    canvas = SignalCurvesCanvas()
    canvas.set_spans(spans)
    canvas.set_signals(["SIG_A"])
    # 每个文件内部坐标从 0 开始（time_axis 的刻度基于 span.start + rel）
    assert canvas.span_at(0.1) is spans[0]
    assert canvas.span_at(spans[1].start + 0.1) is spans[1]
    assert inverse_bg("#FFFFFF") == QColor(0, 0, 0)
    assert inverse_bg("#242424") == QColor(219, 219, 219)

    curve, coord = curve_colors("#4C8DF6", "#FFFFFF")
    lum = lambda col: 0.299 * col.red() + 0.587 * col.green() + 0.114 * col.blue()
    assert lum(curve) < lum(coord)  # 曲线深、坐标浅


def test_decimate_and_annotations_keep_spikes(qapp):
    """降采样保留峰值且点数受限；逐点标注不重叠且包含首尾。"""
    t = np.arange(0.0, 100.0, 0.001)
    v = np.sin(t)
    v[45678] = 50.0  # 单采样尖峰
    st, sv = decimate_step(t, v, 0.0, 100.0, 8.0, 800)
    assert st.size < 4000
    assert sv.max() == 50.0
    assert st[0] == pytest.approx(t[0]) and st[-1] == pytest.approx(t[-1])

    px = np.linspace(96.0, 896.0, st.size)
    py = np.zeros_like(px)
    chosen = pick_annotation_indices(px, py, 78.0, 32)
    assert chosen[0] == 0 and chosen[-1] == st.size - 1
    assert all(px[b] - px[a] >= 78.0 - 1e-6 for a, b in zip(chosen, chosen[1:]))


def test_curve_points_connected_and_batched_drawpath(qapp, monkeypatch):
    """曲线按真实采样点直接连线：每文件一条子路径，整轨单次 drawPath。"""
    from PySide6.QtGui import QPainter

    from shiftscope.viz.signal_curves import CurveData, CurveSegment

    bundle = make_bundle(files=("f1.csv", "f2.csv"), name="SIG_A", t_end=3.0)
    canvas = SignalCurvesCanvas()
    canvas.resize(900, 320)
    canvas.set_spans(build_file_spans(bundle))
    canvas.set_signals(["SIG_A"])
    canvas.set_data("SIG_A", CurveData("SIG_A", [
        CurveSegment(0, np.array([0.0, 1.0, 2.9]), np.array([1.0, 1.0, 3.0])),
        CurveSegment(1, np.array([0.0, 2.9]), np.array([2.0, 2.0])),
    ]))
    calls = []
    orig = QPainter.drawPath
    monkeypatch.setattr(QPainter, "drawPath",
                        lambda self, path: (calls.append(path), orig(self, path))[1])
    canvas.grab()
    # 两个文件子路径合并为一次曲线 drawPath（圆角卡片用 CurveTo，不计入）；
    # 直线连接：第一段 3 点 = 1 MoveTo + 2 LineTo，第二段 2 点 = 1 MoveTo + 1 LineTo
    curves = [
        path for path in calls
        if all(path.elementAt(i).type.name != "CurveToElement"
               for i in range(path.elementCount()))
        and path.elementCount() >= 4
    ]
    assert len(curves) == 1
    assert sum(
        curves[0].elementAt(i).type.name == "MoveToElement"
        for i in range(curves[0].elementCount())
    ) == 2


def test_compress_step_numeric_and_enum(qapp):
    """压缩等值段但保留每段首尾（线性连线形状不变）；字符串枚举映射为码 + 标签。"""
    from shiftscope.app.signal_curves_window import compress_step

    t = np.arange(6, dtype=np.float64)
    v = np.array([1, 1, 1, 2, 2, 1], dtype=np.float64)
    tc, vc, labels = compress_step(t, v)
    # 等值段首尾都保留：跳变发生在 t=3 与 t=5，斜率必须从真实采样点开始
    assert tc.tolist() == [0.0, 2.0, 3.0, 4.0, 5.0]
    assert vc.tolist() == [1.0, 1.0, 2.0, 2.0, 1.0]
    assert labels == {}

    te, ve, labels = compress_step(t, np.array(["A", "A", "B", "B", "A", "A"]))
    assert ve.size == 6  # A|A、B|B、A|A 三段等值段各保留首尾（=全部采样点）
    assert set(labels.values()) == {"A", "B"}


def test_single_point_keeps_line_and_y_axis_not_live_autoscale(qapp):
    """孤立单点仍按零阶保持画水平线；平移不实时改纵轴，放大镜按钮才按视口适配。"""
    from PySide6.QtCore import QRectF

    from shiftscope.viz.signal_curves import CurveData, CurveSegment

    bundle = make_bundle(files=("a.csv",), name="SIG_A", t_end=3.0)
    canvas = SignalCurvesCanvas()
    canvas.resize(900, 300)
    canvas.set_spans(build_file_spans(bundle))
    canvas.set_signals(["SIG_A"])
    lane = QRectF(96, 14, 700, 190)

    # 整个文件只有一个采样点：视口内、视口左侧(保持段)都要给出这个点，不能为空
    single = CurveData("SIG_A", [CurveSegment(0, np.array([1.0]), np.array([5.0]))])
    canvas.set_data("SIG_A", single)
    segs = canvas._lane_segments(single, lane, 0.9, 1.5, 700.0)
    assert len(segs) == 1 and segs[0][0].tolist() == [1.0]
    segs_after = canvas._lane_segments(single, lane, 2.0, 3.0, 700.0)
    assert len(segs_after) == 1 and segs_after[0][0].tolist() == [1.0]

    # 多点：保留视口左边界前最近的前驱点与右边界后最近的后继点
    # （左侧连线接得进来、右侧连线/等值长段延伸得出去，缩放后曲线不会截断）
    multi = CurveData(
        "SIG_A", [CurveSegment(0, np.array([0.0, 1.0, 2.0]), np.array([1.0, 2.0, 3.0]))]
    )
    canvas.set_data("SIG_A", multi)
    segs2 = canvas._lane_segments(multi, lane, 0.5, 1.5, 700.0)
    assert segs2[0][0].tolist() == [0.0, 1.0, 2.0]

    # 纵轴：初始为全量范围；视口缩小后平移不改变纵轴，点放大镜按钮才按视口重算
    spike = CurveData(
        "SIG_A",
        [CurveSegment(0, np.array([0.0, 1.0, 2.0]), np.array([1.0, 2.0, 100.0]))],
    )
    canvas.set_data("SIG_A", spike)
    canvas.view_t = (0.0, 3.0)
    canvas.fit_btn.click()
    full_y = canvas._y_ranges["SIG_A"]
    assert full_y[1] > 100.0

    # 视口右边界切在 1→2 的上升斜坡中段：边界插值 51 必须计入，曲线不会被裁出轨道
    canvas.view_t = (0.0, 1.5)
    canvas.fit_btn.click()
    zoom_y = canvas._y_ranges["SIG_A"]
    assert 50.0 < zoom_y[1] < 60.0

    canvas.view_t = (0.0, 1.0)
    canvas.fit_btn.click()
    early_y = canvas._y_ranges["SIG_A"]
    assert early_y[1] < 10.0  # 尖峰与上升斜坡都还没进入视口
    canvas.view_t = (0.0, 3.0)  # 平移/缩放不实时自适应
    assert canvas._y_ranges["SIG_A"] == early_y

    # 放大镜按钮位于画布右上角
    assert "适配" in canvas.fit_btn.text()
    assert canvas.fit_btn.x() > canvas.width() // 2


def test_curve_color_can_be_changed(qapp):
    """信号曲线窗口可给曲线选颜色：列表色块与画布颜色同步更新。"""
    from shiftscope.app.main_window import MainWindow

    win = MainWindow()
    win.set_bundle(make_bundle())
    cw = win.open_signal_curves_window()
    cw.add_signals(["SIG_A"])
    cw.set_signal_color("SIG_A", "#FF3366")
    assert cw._colors["SIG_A"] == "#FF3366"
    assert cw.canvas.colors["SIG_A"] == "#FF3366"
    item = cw.signal_list.item(0)
    assert not item.icon().isNull()
    # 重新 set_bundle 不丢用户自选颜色
    cw.set_bundle(win._bundle)
    assert cw._colors["SIG_A"] == "#FF3366"
    assert hasattr(cw, "choose_color") and hasattr(cw, "btn_color")
    win.close()


def test_all_signals_fit_same_window_and_label_strip(qapp):
    """勾选多条信号时全部同窗可见（按可用高度均分）；信号过多才出现滚动。"""
    import shiftscope.viz.signal_curves as sc

    bundle = make_bundle(files=("a.csv",), name="SIG_A", t_end=3.0)
    canvas = SignalCurvesCanvas()
    canvas.resize(900, 660)
    canvas.set_spans(build_file_spans(bundle))
    names = [f"SIG_{i}" for i in range(5)]
    canvas.set_signals(names)

    r = canvas._plot_rect()
    n = len(names)
    lane_h = max(float(sc.MIN_LANE_H), (r.height() - (n - 1) * sc.LANE_GAP) / n)
    pitch = lane_h + sc.LANE_GAP
    # 5 条信号全部落在可见画布内，不需要滚动
    assert sc.TOP_PAD + (n - 1) * pitch + lane_h <= canvas.height() - sc.FOOTER_H + 0.01
    assert lane_h > sc.MIN_LANE_H  # 视口够高时均分拉伸，不再固定 190px/栏

    # 信号极多时最小高度增大，QScrollArea 才会出现纵向滚动条
    canvas.set_signals([f"SIG_{i}" for i in range(40)])
    assert canvas.minimumHeight() == canvas._content_height()
    assert canvas.minimumHeight() > 660
    assert canvas.minimumSizeHint().height() > 660


def test_hover_shows_coord_label_beside_curve(qapp):
    """悬停竖线处返回该点 (相对时间, 值) 文本：枚举用原始标签，数值用格式化值。"""
    from shiftscope.viz.signal_curves import CurveData, CurveSegment, fmt_v

    canvas = SignalCurvesCanvas()
    canvas.resize(900, 300)
    canvas.set_spans(build_file_spans(make_bundle(files=("a.csv",))))
    canvas.set_signals(["SIG_A"])
    seg_num = CurveSegment(0, np.array([0.0, 1.0]), np.array([1.0, 2.0]))
    canvas.set_data("SIG_A", CurveData("SIG_A", [seg_num]))
    sp = canvas.spans[0]
    assert canvas._label_at(canvas.data["SIG_A"], sp, 0.4, 1.0) == fmt_v(1.0)
    assert canvas._label_at(canvas.data["SIG_A"], sp, 1.4, 2.0) == fmt_v(2.0)
    # 枚举标签：值码映射回原始枚举名
    seg_enum = CurveSegment(
        0, np.array([0.0, 2.0]), np.array([4.0, 5.0]), labels={4: "FirstGear", 5: "ThirdGear"}
    )
    canvas.set_data("SIG_A", CurveData("SIG_A", [seg_enum]))
    assert canvas._label_at(canvas.data["SIG_A"], sp, 2.5, 5.0) == "ThirdGear"


def test_file_boundary_line_light_and_name_under_axis(qapp):
    """文件分隔竖线用淡色（非背景反色深线）；多文件时间轴下按 t=0 位置标文件名。"""
    from PySide6.QtGui import QColor

    from shiftscope.viz.signal_curves import CurveData, CurveSegment
    from shiftscope.viz.theme import colors

    bundle = make_bundle(files=("first_long_name.csv", "second_long_name.csv"))
    canvas = SignalCurvesCanvas()
    canvas.resize(900, 400)
    canvas.set_spans(build_file_spans(bundle))
    canvas.set_signals(["SIG_A"])
    canvas.set_data(
        "SIG_A",
        CurveData("SIG_A", [CurveSegment(0, np.array([0.0, 1.0]), np.array([1.0, 2.0]))]),
    )
    img = canvas.grab().toImage()
    # 在分隔线位置（第二个文件起点）取一列像素，不应出现与背景完全反色的深线颜色
    x = int(round(canvas.t_to_px(canvas.spans[1].start)))
    bg = QColor(colors()["bg"])
    deep = QColor(255 - bg.red(), 255 - bg.green(), 255 - bg.blue())
    column = [img.pixelColor(x, y).name() for y in range(20, canvas.height() - 60)]
    assert deep.name() not in column
    # 时间轴下方应绘制文件名像素（非纯背景）
    axis_y = canvas._plot_rect().bottom()
    strip = img.copy(0, axis_y + 18, canvas.width(), 18)
    found = any(
        strip.pixelColor(px, py).name() != bg.name()
        for px in range(0, canvas.width(), 2)
        for py in range(0, strip.height(), 2)
    )
    assert found


def test_multi_file_curves_stay_in_own_span_no_bleed(qapp):
    """多文件曲线各占自己的时间区间：前一个文件的末值不能水平拖进后面的文件。"""
    from PySide6.QtGui import QColor

    from shiftscope.viz.signal_curves import CurveData, CurveSegment
    from shiftscope.viz.theme import colors

    bundle = make_bundle(files=("f1.csv", "f2.csv"), name="SIG_A", t_end=3.0)
    spans = build_file_spans(bundle)
    assert len(spans) == 2 and spans[1].start == spans[0].end

    canvas = SignalCurvesCanvas()
    canvas.resize(900, 320)
    canvas.set_spans(spans)
    canvas.set_signals(["SIG_A"])
    # f1 全程 97（避开 0/50/100 网格线），f2 全程 0
    seg0 = CurveSegment(0, np.array([0.0, 2.9]), np.array([97.0, 97.0]))
    seg1 = CurveSegment(1, np.array([0.0, 2.9]), np.array([0.0, 0.0]))
    canvas.set_data("SIG_A", CurveData("SIG_A", [seg0, seg1]))

    lane = canvas._plot_rect()
    t0, t1 = canvas.view_t
    px_per_s = lane.width() / (t1 - t0)
    segs = canvas._lane_segments(canvas.data["SIG_A"], lane, t0, t1, px_per_s)
    assert len(segs) == 2
    # 第一段保持线止于 f1 结束位置（不是分栏右边界），第二段才到右边界
    x_end0 = lane.left() + (spans[0].end - t0) * px_per_s
    assert abs(segs[0][3] - x_end0) < 1e-6
    assert abs(segs[1][3] - lane.right()) < 0.5

    # 像素校验：f2 区间内 y=97 的高度处应是背景色，不能有 f1 拖过来的横线
    img = canvas.grab().toImage()
    bg = QColor(colors()["bg"]).name()
    ymin, ymax = canvas._y_ranges["SIG_A"]
    y_hi = lane.bottom() - (97.0 - ymin) / (ymax - ymin) * lane.height()
    x_mid = lane.left() + (spans[1].start + 1.2 - t0) * px_per_s
    bleed = [
        img.pixelColor(int(round(x_mid)), int(round(y_hi + dy))).name()
        for dy in (-2, -1, 0, 1, 2)
    ]
    assert all(c == bg for c in bleed), f"f1 曲线串到了 f2 区间: {bleed}"

    # 视口完全落在 f2 内（放大后）：f1 的段不应被返回，否则会从左侧拖一条横线进视口
    canvas.view_t = (spans[1].start + 0.5, spans[1].start + 2.0)
    t0, t1 = canvas.view_t
    segs_f2 = canvas._lane_segments(
        canvas.data["SIG_A"], lane, t0, t1, lane.width() / (t1 - t0)
    )
    assert len(segs_f2) == 1 and segs_f2[0][0][0] >= spans[1].start


def test_ui_quick_filter_band_navigation_and_cursor_lock(qapp):
    """改版工作台：侧栏即时筛选、文件段点击跳转、网格开关与游标锁定。"""
    from PySide6.QtCore import QPointF, Qt
    from PySide6.QtGui import QMouseEvent

    from shiftscope.app.main_window import MainWindow

    win = MainWindow()
    win.set_bundle(make_bundle(files=("a.csv", "b.csv"), name="SIG_A", t_end=3.0))
    cw = win.open_signal_curves_window()
    cw.add_signals(["SIG_A", "SIG_B"], checked=True)
    cw.filter_edit.setText("sig_b")
    visible = [cw.signal_list.item(i).text() for i in range(cw.signal_list.count())
               if not cw.signal_list.item(i).isHidden()]
    assert visible == ["SIG_B"]
    cw.filter_edit.clear()

    cw.canvas.grab()
    assert len(cw.canvas._band_rects) == 2
    spans = cw.canvas.spans
    cw.canvas.zoom_to_span(1)
    assert spans[1].start - 0.1 <= cw.canvas.view_t[0] <= spans[1].start
    assert cw.canvas.view_t[1] >= spans[1].end

    cw.btn_grid.click()
    assert cw.canvas.show_grid is False
    cw.btn_grid.click()
    assert cw.canvas.show_grid is True

    cursors: list[str] = []
    cw.canvas.cursor_changed.connect(cursors.append)
    r = cw.canvas._plot_rect()
    pt = QPointF(r.left() + r.width() * 0.4, r.top() + 30)
    cw.canvas.mouseMoveEvent(QMouseEvent(
        QMouseEvent.Type.MouseMove, pt, pt, Qt.MouseButton.NoButton,
        Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier))
    assert cursors and "t =" in cursors[-1]
    cw.canvas.mousePressEvent(QMouseEvent(
        QMouseEvent.Type.MouseButtonPress, pt, pt, Qt.MouseButton.LeftButton,
        Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier))
    cw.canvas.mouseReleaseEvent(QMouseEvent(
        QMouseEvent.Type.MouseButtonRelease, pt, pt, Qt.MouseButton.LeftButton,
        Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier))
    assert cw.canvas._locked_x is not None
    assert "已锁定" in cursors[-1]
    win.close()

def test_curve_path_cache_reused_on_hover(qapp, monkeypatch):
    """悬停仅重绘游标，不重复跑降采样与路径构建。"""
    from PySide6.QtCore import QPointF, Qt
    from PySide6.QtGui import QMouseEvent

    from shiftscope.viz import signal_curves as sc

    canvas = sc.SignalCurvesCanvas()
    canvas.resize(760, 260)
    canvas.set_spans([
        sc.FileSpan("a.BLF", 100.0, 0.0, 10.0),
        sc.FileSpan("b.BLF", 200.0, 10.0, 10.0),
    ])
    canvas.set_signals(["SIG_A"])
    canvas.set_data("SIG_A", sc.CurveData("SIG_A", [
        sc.CurveSegment(0, np.array([0.0, 3.0, 9.0]), np.array([1.0, 2.0, 1.0])),
        sc.CurveSegment(1, np.array([0.0, 5.0]), np.array([2.0, 3.0])),
    ]))
    canvas.grab()
    assert len(canvas._path_cache) == 1
    path = next(iter(canvas._path_cache.values()))

    r = canvas._plot_rect()
    pt = QPointF(r.left() + r.width() * 0.35, r.top() + 20)
    canvas.mouseMoveEvent(QMouseEvent(
        QMouseEvent.Type.MouseMove, pt, pt, Qt.MouseButton.NoButton,
        Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier))
    canvas.grab()
    # 悬停后路径仍是同一个缓存对象（未重建）
    assert next(iter(canvas._path_cache.values())) is path
def test_sidebar_value_column_replaces_canvas_header(qapp):
    """画布不再有轨道头列（左侧只剩纵轴刻度带），值列并入左侧信号栏并随游标更新。"""
    from PySide6.QtCore import QPointF, Qt
    from PySide6.QtGui import QMouseEvent

    from shiftscope.app.main_window import MainWindow
    from shiftscope.app.signal_curves_window import VALUE_ROLE
    from shiftscope.viz import signal_curves as sc

    assert sc.GRID_LEFT <= 64

    win = MainWindow()
    win.set_bundle(make_bundle())
    win._steps.setCurrentRow(win._curves_step_row)
    cw = win.curves_window
    cw.resize(1200, 700)
    cw.add_signals(["SIG_A"], checked=True)
    wait_worker(cw)
    assert cw.signal_list.item(0).data(VALUE_ROLE) == "—"

    r = cw.canvas._plot_rect()
    pt = QPointF(r.left() + r.width() * 0.35, r.top() + 20)
    cw.canvas.mouseMoveEvent(QMouseEvent(
        QMouseEvent.Type.MouseMove, pt, pt, Qt.MouseButton.NoButton,
        Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier))
    qapp.processEvents()
    val = cw.signal_list.item(0).data(VALUE_ROLE)
    assert val and val != "—"
    win.close()


def test_curve_loader_pause_and_resume(qapp):
    """暂停时后台解码队列不消费、已绘曲线保留；继续后补出曲线。"""
    import time

    from PySide6.QtCore import Qt

    from shiftscope.app.main_window import MainWindow

    win = MainWindow()
    win.set_bundle(make_bundle(files=("a.csv",), t_end=2.0))
    cw = win.open_signal_curves_window()
    # 暂停后再添加/勾选信号：任务入队但不解码
    cw.btn_pause.setChecked(True)
    assert cw.btn_pause.text() == "继续" and cw._worker.is_paused()
    assert "已暂停" in cw.info_label.text()
    cw.add_signals(["SIG_A"])
    cw.signal_list.item(0).setCheckState(Qt.CheckState.Checked)
    deadline = time.time() + 0.3
    while time.time() < deadline:
        qapp.processEvents()
        time.sleep(0.01)
    assert "SIG_A" not in cw.canvas.data
    assert cw._worker.is_paused()

    # 继续：队列恢复消费，曲线出现
    cw.btn_pause.setChecked(False)
    assert cw.btn_pause.text() == "暂停" and not cw._worker.is_paused()
    deadline = time.time() + 3.0
    while time.time() < deadline and "SIG_A" not in cw.canvas.data:
        qapp.processEvents()
        time.sleep(0.01)
    assert "SIG_A" in cw.canvas.data
    assert "已暂停" not in cw.info_label.text()
    win.close()


def test_many_file_segments_decimated_to_pixels_and_painted_with_1px_pen(qapp, monkeypatch):
    """55 个文件铺满一屏：每段按实际像素宽抽稀、曲线用 1px cosmetic 画笔，单帧毫秒级。"""
    import time

    from PySide6.QtGui import QPainter

    from shiftscope.viz import signal_curves as sc

    n_files = 55
    spans = [sc.FileSpan(f"f{i}.BLF", 0.0, i * 100.0, 100.0) for i in range(n_files)]
    canvas = sc.SignalCurvesCanvas()
    canvas.resize(960, 320)
    canvas.set_spans(spans)
    canvas.set_signals(["SIG_A"])
    x = np.linspace(0.0, 100.0, 200)
    canvas.set_data("SIG_A", sc.CurveData("SIG_A", [
        sc.CurveSegment(i, x, np.sin(x * (i + 1)) * 10 + i) for i in range(n_files)
    ]))
    widths: list[float] = []
    orig_draw = QPainter.drawPath

    def rec(self, path):
        widths.append(self.pen().widthF())
        return orig_draw(self, path)

    monkeypatch.setattr(QPainter, "drawPath", rec)
    t0 = time.perf_counter()
    canvas.grab()
    elapsed = time.perf_counter() - t0
    # 每段在屏上仅约 16px → 每段最多 4 点/像素，不再保留全部 200 点
    cached = next(iter(canvas._lane_cache.values()))
    total_pts = sum(int(st.size) for st, _sv, _lbl, _x in cached)
    assert 0 < total_pts <= n_files * 80, f"每段点过多: {total_pts}"
    # 线宽 != 1 会让 Qt 光栅为每个顶点造描边多边形，单轨从 1ms 变成上百 ms
    assert widths and all(w == pytest.approx(1.0) for w in widths), widths
    assert elapsed < 1.0, f"单帧绘制过慢: {elapsed:.3f}s"


def test_set_data_only_invalidates_its_own_lane_cache(qapp):
    """新信号解码回来时只失效自己的缓存，不连带清空其它轨道的路径/抽稀缓存。"""
    from shiftscope.viz import signal_curves as sc

    canvas = sc.SignalCurvesCanvas()
    canvas.resize(800, 300)
    canvas.set_spans([sc.FileSpan("a.BLF", 0.0, 0.0, 10.0)])
    canvas.set_signals(["A", "B"])
    for name in ("A", "B"):
        canvas.set_data(name, sc.CurveData(name, [
            sc.CurveSegment(0, np.array([0.0, 5.0]), np.array([1.0, 2.0]))
        ]))
    canvas.grab()
    b_lane = [k for k in canvas._lane_cache if k[0] == "B"]
    b_path = [k for k in canvas._path_cache if k[0][0] == "B"]
    assert any(k[0] == "A" for k in canvas._lane_cache)
    assert any(k[0][0] == "A" for k in canvas._path_cache)
    assert b_lane and b_path

    canvas.set_data("A", sc.CurveData("A", [
        sc.CurveSegment(0, np.array([0.0, 5.0]), np.array([3.0, 4.0]))
    ]))
    assert not [k for k in canvas._lane_cache if k[0] == "A"]
    assert not [k for k in canvas._path_cache if k[0][0] == "A"]
    assert all(k in canvas._lane_cache for k in b_lane)
    assert all(k in canvas._path_cache for k in b_path)


def test_time_axis_tick_granularity_follows_zoom(qapp, monkeypatch):
    """底部时间轴刻度步长随视口缩放自适应：放大后刻度更细、落在整秒上。"""
    import re

    from PySide6.QtGui import QPainter

    from shiftscope.viz import signal_curves as sc

    assert sc.fmt_tick(0.5, 0.5) == "0.5"
    assert sc.fmt_tick(2.0, 2.5) == "2"
    assert sc.fmt_tick(0.25, 0.25) == "0.25"
    assert sc.fmt_tick(100.0, 100.0) == "100"

    canvas = sc.SignalCurvesCanvas()
    canvas.resize(980, 320)
    canvas.set_spans([sc.FileSpan("a.BLF", 0.0, 0.0, 600.0)])
    canvas.set_signals(["SIG_A"])
    canvas.set_data("SIG_A", sc.CurveData("SIG_A", [
        sc.CurveSegment(0, np.array([0.0, 600.0]), np.array([1.0, 2.0])),
    ]))
    orig = QPainter.drawText
    tick_y = canvas._plot_rect().bottom() + 15
    for view, expect in (((0.0, 600.0), "100"), ((200.0, 300.0), "10"), ((250.0, 252.0), "0.2")):
        labels: list[str] = []

        def rec(self, *args, _orig=orig, _labels=labels):
            if (
                len(args) >= 2 and isinstance(args[1], str)
                and hasattr(args[0], "y") and abs(args[0].y() - tick_y) < 0.01
            ):
                _labels.append(args[1])
            return _orig(self, *args)

        monkeypatch.setattr(QPainter, "drawText", rec)
        canvas.view_t = view
        labels.clear()
        canvas.grab()
        monkeypatch.setattr(QPainter, "drawText", orig)
        ticks = [t for t in labels if re.fullmatch(r"-?\d+(?:\.\d+)?", t)]
        nums = [float(t) for t in ticks]
        assert len(ticks) >= 4, (view, ticks)
        assert all(view[0] - 1e-6 <= x <= view[1] + 1e-6 for x in nums), (view, ticks)
        diffs = {round(b - a, 6) for a, b in zip(nums, nums[1:])}
        assert diffs == {float(expect)}, (view, ticks)


def test_all_signals_drawn_as_point_to_point_polyline(qapp, monkeypatch):
    """所有信号都按真实采样点直接连线（不画阶梯）：斜线经过每个采样点。"""
    from PySide6.QtGui import QPainter

    from shiftscope.viz import signal_curves as sc

    canvas = sc.SignalCurvesCanvas()
    canvas.resize(900, 320)
    canvas.set_spans([sc.FileSpan("a.BLF", 0.0, 0.0, 2.0)])
    canvas.set_signals(["SIG_A"])
    canvas.set_data("SIG_A", sc.CurveData("SIG_A", [
        sc.CurveSegment(0, np.array([0.0, 1.0, 2.0]), np.array([0.0, 10.0, 20.0])),
    ]))
    calls = []
    orig = QPainter.drawPath
    monkeypatch.setattr(
        QPainter, "drawPath", lambda self, path: (calls.append(path), orig(self, path))[1]
    )
    canvas.grab()
    curve = next(path for path in calls if path.elementCount() == 3)  # MoveTo + 2 LineTo
    r = canvas._plot_rect()
    lane_h, _ = canvas._lane_geometry(r)
    lane_bottom = sc.TOP_PAD + lane_h
    ymin, ymax = canvas._y_ranges["SIG_A"]
    y10 = lane_bottom - (10.0 - ymin) / (ymax - ymin) * lane_h
    mid = curve.elementAt(1)
    assert mid.x == pytest.approx(canvas.t_to_px(1.0), abs=0.5)
    assert mid.y == pytest.approx(y10, abs=0.5)


def test_compress_keeps_run_ends_for_line_shape(qapp):
    """压缩只去掉等值段中间点，保留首尾，按点连线的斜率与原始采样一致。"""
    from shiftscope.app.signal_curves_window import compress_step

    t = np.arange(5, dtype=np.float64)
    v = np.array([0.0, 0.0, 0.0, 10.0, 20.0])
    tc, vc, _ = compress_step(t, v)
    assert tc.tolist() == [0.0, 2.0, 3.0, 4.0]
    assert vc.tolist() == [0.0, 0.0, 10.0, 20.0]

def test_signal_row_checkbox_red_check_and_visible_border(qapp):
    """信号行勾选框：红勾、选中/未选中都保留可见边框，不依赖默认白勾样式。"""
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QColor
    from PySide6.QtWidgets import QListWidget, QListWidgetItem

    from shiftscope.app.signal_curves_window import (
        CHECK_BOX_SIZE, COLOR_ROLE, VALUE_ROLE, _SignalRowDelegate,
    )

    lst = QListWidget()
    lst.resize(240, 90)
    lst.setItemDelegate(_SignalRowDelegate(lst))
    for checked in (True, False):
        item = QListWidgetItem("SIG_A")
        item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
        item.setCheckState(Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked)
        item.setData(COLOR_ROLE, "#4C8DF6")
        item.setData(VALUE_ROLE, "—")
        lst.addItem(item)
    lst.setCurrentRow(0)          # 选中行（浅色高亮底）也不应把勾/边框吃掉
    lst.show()
    qapp.processEvents()
    img = lst.viewport().grab().toImage()

    def red_hits(item):
        rect = lst.visualItemRect(item)
        hits = 0
        for x in range(rect.left(), rect.left() + 9 + int(CHECK_BOX_SIZE) + 1):
            for y in range(rect.top(), rect.bottom() + 1):
                c = img.pixelColor(x, y)
                if c.red() > 170 and c.green() < 130 and c.blue() < 130:
                    hits += 1
        return hits

    def border_hits(item):
        rect = lst.visualItemRect(item)
        hits = 0
        x0 = rect.left() + 9
        for x in range(x0 - 1, x0 + int(CHECK_BOX_SIZE) + 1):
            for y in range(rect.top(), rect.bottom() + 1):
                c = img.pixelColor(x, y)
                if max(c.red(), c.green(), c.blue()) < 200:
                    hits += 1
        return hits

    item_checked, item_unchecked = lst.item(0), lst.item(1)
    assert red_hits(item_checked) >= 4, "勾选行应有红色勾"
    assert red_hits(item_unchecked) == 0, "未勾选行不应出现红勾"
    assert border_hits(item_checked) >= 4, "勾选行边框不应隐藏"
    assert border_hits(item_unchecked) >= 4, "未勾选行边框不应隐藏"
    lst.close()


def test_hover_draws_axis_time_label_at_line_bottom(qapp):
    """悬停/锁定游标时，竖线最底端（时间轴处）显示当前横坐标时间标签。"""
    from PySide6.QtGui import QPainter

    from shiftscope.viz import signal_curves as sc

    canvas = sc.SignalCurvesCanvas()
    canvas.resize(900, 320)
    canvas.set_spans([sc.FileSpan("a.BLF", 0.0, 0.0, 4.0)])
    canvas.set_signals(["SIG_A"])
    canvas.set_data("SIG_A", sc.CurveData("SIG_A", [
        sc.CurveSegment(0, np.array([0.0, 4.0]), np.array([1.0, 2.0])),
    ]))
    x = canvas.t_to_px(1.5)
    canvas._locked_x = x   # 锁定游标（悬停/锁定共用同一绘制路径）
    axis_y = canvas._plot_rect().bottom()
    seen: list[tuple[float, str]] = []
    orig = QPainter.drawText

    def rec(self, *args):
        # 胶囊用 drawText(QRectF, Alignment, text) 绘制，矩形底边在时间轴下方
        if len(args) == 3 and isinstance(args[2], str) and hasattr(args[0], "top"):
            seen.append((args[0].top(), args[2]))
        return orig(self, *args)

    QPainter.drawText = rec
    try:
        canvas.grab()
    finally:
        QPainter.drawText = orig
    axis_labels = [txt for top, txt in seen if top >= axis_y]
    assert "1.5s" in axis_labels, axis_labels
    # 竖线底端标签使用相对文件起点的时间（0.0~4.0 内）
    assert all(float(t.rstrip("s")) <= 4.0 for t in axis_labels)


def test_diff_mode_two_cursors_values_and_delta(qapp):
    """差分线：按钮在适配 Y 旁；打开后两条竖线，各信号给出 值1/值2/差值，可拖动并显示在面板。"""
    from PySide6.QtCore import QEvent, QPointF, Qt
    from PySide6.QtGui import QMouseEvent, QPainter

    from shiftscope.viz import signal_curves as sc

    canvas = sc.SignalCurvesCanvas()
    canvas.resize(900, 320)
    canvas.set_spans([sc.FileSpan("a.BLF", 0.0, 0.0, 4.0)])
    canvas.set_signals(["SIG_A"])
    canvas.set_color("SIG_A", "#4C8DF6")
    canvas.set_data("SIG_A", sc.CurveData("SIG_A", [
        sc.CurveSegment(0, np.array([0.0, 2.0, 4.0]), np.array([0.0, 100.0, 200.0])),
    ]))
    canvas.show()
    qapp.processEvents()

    # 差分线按钮紧挨在「适配 Y」左侧
    assert canvas.diff_btn.text() == "差分线"
    assert canvas.fit_btn.x() > canvas.diff_btn.x()
    assert abs(canvas.fit_btn.x() - (canvas.diff_btn.x() + canvas.diff_btn.width())) <= 8

    canvas.diff_btn.click()
    qapp.processEvents()
    assert canvas.diff_mode is True and canvas.diff_btn.isChecked()
    ta, tb = canvas._diff_t
    assert 0.0 < ta < tb < 4.0

    # 读数：值1/值2/差值 = 线性曲线在两条线时刻的取值及差
    rows = canvas.diff_rows()
    assert len(rows) == 1
    name, v1, v2, dv, color = rows[0]
    assert name == "SIG_A" and color == "#4C8DF6"
    exp1 = 50.0 * ta
    exp2 = 50.0 * tb
    assert float(v1) == pytest.approx(exp1, abs=0.5)
    assert float(v2) == pytest.approx(exp2, abs=0.5)
    assert float(dv) == pytest.approx(exp2 - exp1, abs=1.0)

    # 拖动线 1 到右侧，时间/差值跟着变
    r = canvas._plot_rect()
    x1 = canvas.t_to_px(ta)
    new_x = canvas.t_to_px(min(3.5, tb + 0.3))
    canvas._diff_drag = canvas._diff_line_hit(x1)
    assert canvas._diff_drag == 0
    ev = QMouseEvent(QEvent.Type.MouseMove, QPointF(new_x, r.center().y()),
                     QPointF(new_x, r.center().y()), Qt.MouseButton.LeftButton,
                     Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    canvas.mouseMoveEvent(ev)
    canvas._diff_drag = None
    assert canvas._diff_t[0] == pytest.approx(canvas.px_to_t(new_x), abs=1e-6)
    assert float(canvas.diff_rows()[0][3]) == pytest.approx(
        50.0 * (canvas._diff_t[1] - canvas._diff_t[0]), abs=1.0)

    # 绘制包含两条线/读数（值1/值2/差值/Δt）且不报错
    seen: list[str] = []
    orig = QPainter.drawText

    def rec(self, *args):
        if len(args) == 3 and isinstance(args[2], str):
            seen.append(args[2])
        elif len(args) == 2 and isinstance(args[1], str):
            seen.append(args[1])
        return orig(self, *args)

    QPainter.drawText = rec
    try:
        canvas.grab()
    finally:
        QPainter.drawText = orig
    joined = " | ".join(seen)
    assert "值1" in joined and "值2" in joined and "差值" in joined
    assert "差分线" in joined and "Δt" in joined

    # 状态栏文本包含两条线时间与 Δt；Esc 退出差分模式
    got: list[str] = []
    canvas.cursor_changed.connect(got.append)
    canvas._emit_cursor()
    assert got and "值1" in got[-1] and "值2" in got[-1] and "Δt" in got[-1]
    canvas.setFocus()
    canvas.keyPressEvent(__import__("PySide6.QtGui", fromlist=["QKeyEvent"]).QKeyEvent(
        QEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier))
    assert canvas.diff_mode is False and not canvas.diff_btn.isChecked()
    canvas.close()


def test_fit_y_ignores_files_outside_viewport(qapp):
    """多文件：适配 Y 只统计视口内相交的文件段，不被前序文件最后一个采样点污染。"""
    from shiftscope.viz import signal_curves as sc

    canvas = sc.SignalCurvesCanvas()
    canvas.resize(900, 320)
    canvas.set_spans([
        sc.FileSpan("a.BLF", 0.0, 0.0, 5.0),
        sc.FileSpan("b.BLF", 0.0, 5.0, 5.0),
    ])
    canvas.set_signals(["SIG"])
    canvas.set_data("SIG", sc.CurveData("SIG", [
        sc.CurveSegment(0, np.linspace(0, 5, 100), np.linspace(0, 100000, 100)),
        sc.CurveSegment(1, np.linspace(0, 5, 100), np.linspace(500, 600, 100)),
    ]))
    canvas.view_t = (6.0, 8.0)   # 只看 b.BLF 的 1~3 秒（520~560）
    canvas.fit_view_y()
    lo, hi = canvas._y_ranges["SIG"]
    assert 515.0 <= lo <= 522.0
    assert 558.0 <= hi <= 565.0
    # 视口落在两个文件之间的空隙前段（不与 a 相交）：不会被 a 的 100000 拉爆
    canvas.view_t = (5.2, 6.5)
    canvas.fit_view_y()
    lo2, hi2 = canvas._y_ranges["SIG"]
    assert hi2 < 700.0


def test_fit_y_follows_boundary_interpolation_and_step_hold(qapp):
    """适配 Y 计入跨视口边界的插值/阶跃保持值：曲线不被裁出轨道，离散信号保持整数刻度。"""
    from shiftscope.viz import signal_curves as sc

    canvas = sc.SignalCurvesCanvas()
    canvas.resize(900, 320)
    canvas.set_spans([sc.FileSpan("a", 0.0, 0.0, 10.0)])
    canvas.set_signals(["S", "G"])
    canvas.set_data("S", sc.CurveData("S", [
        sc.CurveSegment(0, np.array([0.0, 10.0]), np.array([0.0, 100.0])),
    ]))
    canvas.set_data("G", sc.CurveData("G", [
        sc.CurveSegment(0, np.array([0.0, 2.0, 4.0]), np.array([1.0, 8.0, 2.0])),
    ], step=True))
    canvas.view_t = (4.0, 6.0)  # 连续信号两端点都在视口外，视口内是连线中段 40~60
    canvas.fit_view_y()
    lo, hi = canvas._y_ranges["S"]
    assert lo < 40.0 and hi > 60.0
    assert (lo + hi) / 2 == pytest.approx(50.0, abs=1e-6)
    # 阶跃信号在 2~4s 保持 8：视口 [2.5, 3.5] 内只有保持值 8，不把 0~2s 的 1 拉进来
    canvas.view_t = (2.5, 3.5)
    canvas.fit_view_y()
    glo, ghi = canvas._y_ranges["G"]
    assert glo <= 8.0 <= ghi and (ghi - glo) < 2.0


def test_axis_tick_step_and_labels_stay_distinct(qapp):
    """纵轴刻度：步长接近目标格数（离散信号取整数），大数值标签保留精度不折叠。"""
    from shiftscope.viz import signal_curves as sc

    assert sc.fmt_axis(1495.0, 5.0) != sc.fmt_axis(1500.0, 5.0) != sc.fmt_axis(1505.0, 5.0)
    assert sc.fmt_axis(1500.0, 5.0) == "1500"
    assert sc.fmt_axis(1.25, 0.25) == "1.25"
    assert sc.fmt_axis(0.5, 0.1) == "0.5"
    assert sc.fmt_v(1500.0) == "1500"
    assert sc.fmt_v(1499.0) != sc.fmt_v(1500.0) != sc.fmt_v(1501.0)
    assert sc.fmt_v(1512.5) == "1512.5"
    assert sc.nice_axis_step(12.4, 3) == 5.0
    assert sc.nice_axis_step(7.84, 3) == 2.5
    assert sc.nice_axis_step(7.84, 3, integers_only=True) == 2.0
    # 常量信号：给对称可读窗口，不出现除零/空白轨
    canvas = sc.SignalCurvesCanvas()
    canvas.resize(900, 320)
    canvas.set_spans([sc.FileSpan("a", 0.0, 0.0, 10.0)])
    canvas.set_signals(["C"])
    canvas.set_data("C", sc.CurveData("C", [
        sc.CurveSegment(0, np.linspace(0, 10, 50), np.full(50, 1500.0)),
    ]))
    canvas.fit_view_y()
    lo, hi = canvas._y_ranges["C"]
    assert lo < 1500.0 < hi and (hi - lo) < 3.0
    # 首次打开（未手动点适配）也要按当前视口算范围，而不是固定 0..1
    canvas2 = sc.SignalCurvesCanvas()
    canvas2.resize(900, 320)
    canvas2.set_spans([sc.FileSpan("a", 0.0, 0.0, 10.0)])
    canvas2.set_signals(["S"])
    canvas2.set_data("S", sc.CurveData("S", [
        sc.CurveSegment(0, np.array([0.0, 10.0]), np.array([1000.0, 1100.0])),
    ]))
    canvas2.grab()
    lo2, hi2 = canvas2._y_ranges["S"]
    assert lo2 < 1000.0 and hi2 > 1100.0
    # 先缩放再收到数据：首次绘制直接按当前视口适配（不是全量 1000..1100）
    canvas3 = sc.SignalCurvesCanvas()
    canvas3.resize(900, 320)
    canvas3.set_spans([sc.FileSpan("a", 0.0, 0.0, 10.0)])
    canvas3.set_signals(["S"])
    canvas3.view_t = (4.0, 6.0)
    canvas3.set_data("S", sc.CurveData("S", [
        sc.CurveSegment(0, np.array([0.0, 10.0]), np.array([1000.0, 1100.0])),
    ]))
    canvas3.grab()
    lo3, hi3 = canvas3._y_ranges["S"]
    assert lo3 < 1040.0 and hi3 > 1060.0
    assert lo3 > 1000.0 and hi3 < 1100.0
