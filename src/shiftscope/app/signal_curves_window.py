"""信号曲线独立窗口：左侧信号列表 + 右侧多分栏曲线。

性能设计：
- 曲线解码完全在后台 CurveLoaderWorker 队列中逐信号进行，主线程只接收
  采样点压缩数组并按点连线绘制，不影响继续搜索/勾选/删除；
- 每个信号只解码一次，结果缓存在 canvas.data，取消勾选不丢缓存，重新勾选立即显示；
- 搜索弹窗复用 signal_picker 的正则/字面量筛选函数，且与主窗口保持一致的配色。
"""
from __future__ import annotations

import logging
import queue
import threading
import time

import numpy as np
from PySide6.QtCore import QRectF, QThread, Qt, Signal
from PySide6.QtGui import (
    QColor, QFont, QIcon, QPainter, QPainterPath, QPalette, QPen, QPixmap,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QColorDialog,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSplitter,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QVBoxLayout,
    QWidget,
)

from shiftscope.viz.signal_curves import (
    CurveData,
    CurveSegment,
    SignalCurvesCanvas,
    active_recordings,
    build_file_spans,
)
from shiftscope.viz.theme import is_dark, series_color

from .signal_picker import compile_signal_filter, signal_search_placeholder

LOG = logging.getLogger(__name__)
CURVE_WINDOW_TITLE = "信号曲线"
# 列表项自定义数据：色块颜色 + 游标时刻值（值列与信号列同一行）
COLOR_ROLE = Qt.ItemDataRole.UserRole + 1
VALUE_ROLE = Qt.ItemDataRole.UserRole + 2
VALUE_COL_W = 84


CHECK_BOX_SIZE = 14.0


def _draw_check_box(painter: QPainter, box: QRectF, checked: bool) -> None:
    """自绘信号行勾选框：红色勾 + 始终可见的灰色边框（选中/悬停行也不隐藏）。

    默认控件样式在选中行用高亮文字色画勾（浅底上白勾几乎看不见）、
    悬停/选中时边框也被背景吞掉，这里固定自绘以保证两种状态下都清晰。
    """
    dark = is_dark()
    border = QColor("#93A0B4" if dark else "#8A94A6")
    fill = QColor("#242B36" if dark else "#FFFFFF")
    mark = QColor("#FF6B6B" if dark else "#E5484D")
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(QPen(border, 1.4))
    painter.setBrush(fill)
    painter.drawRoundedRect(box, 3.0, 3.0)
    if checked:
        w, h = box.width(), box.height()
        path = QPainterPath()
        path.moveTo(box.left() + w * 0.22, box.top() + h * 0.52)
        path.lineTo(box.left() + w * 0.43, box.top() + h * 0.74)
        path.lineTo(box.left() + w * 0.80, box.top() + h * 0.28)
        painter.setPen(QPen(mark, 2.0, Qt.PenStyle.SolidLine,
                            Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPath(path)
    painter.restore()


class _SignalRowDelegate(QStyledItemDelegate):
    """信号行：勾选框 + 色块 + 信号名 + 右侧「值」列（游标时刻读数）。"""

    def paint(self, painter: QPainter, option, index) -> None:
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        name = opt.text
        color = index.data(COLOR_ROLE) or "#4C8DF6"
        value = index.data(VALUE_ROLE) or "—"
        checked = opt.checkState == Qt.CheckState.Checked
        style = opt.widget.style() if opt.widget is not None else QApplication.style()
        opt.text = ""
        opt.icon = QIcon()
        # 不让默认样式画勾选框（白勾/边框不可见）：背景仍由样式画，勾选框自绘
        opt.features = opt.features & ~QStyleOptionViewItem.ViewItemFeature.HasCheckIndicator
        opt.checkState = Qt.CheckState.Unchecked
        style.drawControl(QStyle.ControlElement.CE_ItemViewItem, opt, painter, opt.widget)

        rect = QRectF(option.rect)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        box = QRectF(rect.left() + 9.0, rect.center().y() - CHECK_BOX_SIZE / 2.0,
                     CHECK_BOX_SIZE, CHECK_BOX_SIZE)
        _draw_check_box(painter, box, checked)

        # 勾选框右侧色块
        sw_left = box.right() + 8.0
        sw = QRectF(sw_left, rect.center().y() - 5, 10, 10)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(color))
        painter.drawRoundedRect(sw, 2, 2)

        # 值列（右对齐），信号名在剩余宽度内省略
        val_rect = QRectF(rect.right() - VALUE_COL_W + 4, rect.top(), VALUE_COL_W - 10, rect.height())
        name_rect = QRectF(sw.right() + 6, rect.top(),
                           max(12.0, val_rect.left() - sw.right() - 10), rect.height())
        font = QFont(option.font)
        painter.setFont(font)
        painter.setPen(option.palette.color(QPalette.ColorRole.Text))
        fm = painter.fontMetrics()
        painter.drawText(
            name_rect,
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
            fm.elidedText(name, Qt.TextElideMode.ElideRight, int(name_rect.width())),
        )

        vfont = QFont(font)
        vfont.setBold(value != "—")
        painter.setFont(vfont)
        painter.setPen(option.palette.color(
            QPalette.ColorRole.Text if value != "—" else QPalette.ColorRole.PlaceholderText
        ))
        vfm = painter.fontMetrics()
        painter.drawText(
            val_rect,
            int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter),
            vfm.elidedText(str(value), Qt.TextElideMode.ElideLeft, int(val_rect.width())),
        )
        painter.restore()

    def sizeHint(self, option, index):
        s = super().sizeHint(option, index)
        s.setWidth(s.width() + VALUE_COL_W)
        return s


def _swatch_icon(color: str) -> QIcon:
    pix = QPixmap(14, 14)
    pix.fill(QColor(color))
    return QIcon(pix)


def compress_step(
    t: np.ndarray, v: np.ndarray,
) -> tuple[np.ndarray, np.ndarray, dict[int, str]]:
    """合并连续相同的采样值，保留每段等值的首尾点（线性连线形状不变）；

    字符串枚举映射为整数码，返回 (t, v_float64, labels)，labels 仅在字符串枚举时非空。
    保留等值段末点：仅留首点会让下一段斜率提前开始，按点连线时与原始采样不符。
    """
    assert isinstance(t, np.ndarray), "compress_step 需要 numpy 时间轴"
    if t.size == 0:
        return t, np.empty(0, dtype=np.float64), {}
    labels: dict[int, str] = {}
    try:
        vals = np.asarray(v, dtype=np.float64)
    except (TypeError, ValueError):
        uniques, codes = np.unique(v.astype(str), return_inverse=True)
        vals = codes.astype(np.float64)
        labels = {int(i): str(s) for i, s in enumerate(uniques)}
    # 等值段只留首尾；NaN/非有限值单独保留，避免跨越缺口连线
    nan_mask = ~np.isfinite(vals)
    changed = np.r_[True, (vals[1:] != vals[:-1]) | (nan_mask[1:] != nan_mask[:-1])]
    # 每段等值补上末点：按真实采样点连线时等值段保持水平、斜率从段尾开始
    changed = changed | np.r_[changed[1:], True]
    return t[changed], vals[changed], labels


class CurveLoaderWorker(QThread):
    """后台队列：一次性解码并预计算全部曲线数据，结果通过 Signal 送回主线程。

    「一次性加载全部曲线」：队列里当前待解码的信号全部合并成一批（不再分批
    慢慢出曲线），外层遍历 Recording（文件）、内层遍历信号：同批信号同文件的
    帧只读一次，解码后一次性完成压缩（等值段首尾）与多分辨率 min/max 包络
    金字塔预计算，主线程拿到的就是可直接绘制的成品，交互期不再做任何重计算。
    慢就慢在加载阶段，可以接受；换来平移/缩放/悬停的流畅。
    """

    ready = Signal(str, object)   # (name, CurveData)
    failed = Signal(str, str)     # (name, error)

    #: 单批最多合并多少个待解码信号（一次勾选/添加的全部信号合并为一批）
    _MAX_BATCH = 128
    #: 拿到第一个信号后最多再等这么久收集同批到达的其他信号：
    #: 主线程在循环里逐个 enqueue（间隔约 1ms），若无此合并窗口 worker
    #: 会在第一个信号入队后立刻醒来，把一批拆成 N 批、每个文件被遍历 N 遍。
    _COALESCE_S = 0.03

    def __init__(self, bundle, spans, parent=None, recordings=None,
                 step_signals=None) -> None:
        super().__init__(parent)
        self._recordings = list(recordings) if recordings is not None else (
            list(bundle.recordings) if bundle is not None else []
        )
        self._spans = list(spans)
        # 明确为档位/阶段（离散语义）的信号名集合，Window 与 worker 共享同一对象
        self._step_signals: set[str] = (
            step_signals if step_signals is not None else set()
        )
        self._queue: queue.Queue[str | None] = queue.Queue()
        self._stopped = False
        self._paused = False
        self._cond = threading.Condition()

    def enqueue(self, name: str) -> None:
        if not self._stopped:
            LOG.debug("曲线入队: %s", name)
            self._queue.put(name)

    def set_paused(self, paused: bool) -> None:
        """暂停/继续曲线解码（类似 CANoe 的暂停/运行）：暂停时队列不再消费，已绘曲线保留。"""
        with self._cond:
            self._paused = bool(paused)
            if not self._paused:
                self._cond.notify_all()

    def is_paused(self) -> bool:
        with self._cond:
            return self._paused

    def _wait_if_paused(self) -> None:
        with self._cond:
            while self._paused and not self._stopped:
                self._cond.wait(0.2)

    def stop(self) -> None:
        with self._cond:
            self._stopped = True
            self._cond.notify_all()
        self._queue.put(None)
        if self.isRunning():
            t0 = time.perf_counter()
            self.wait(3000)
            LOG.debug("曲线 worker 停止等待 %.2fs", time.perf_counter() - t0)

    def run(self) -> None:
        while True:
            self._wait_if_paused()
            if self._stopped:
                return
            name = self._queue.get()
            if name is None or self._stopped:
                return
            batch = [name]
            stop_after = False
            while len(batch) < self._MAX_BATCH:
                try:
                    # 短暂等待合并同一轮勾选/批量入队的信号，避免退化成逐信号批次
                    nxt = self._queue.get(timeout=self._COALESCE_S)
                except queue.Empty:
                    break
                if nxt is None:
                    stop_after = True
                    break
                if nxt not in batch:
                    batch.append(nxt)
            self._wait_if_paused()
            if self._stopped:
                return
            t0 = time.perf_counter()
            try:
                results = self._load_batch(batch)
            except Exception as exc:  # noqa: BLE001 - 后台线程不允许崩溃，交主线程提示
                LOG.exception("曲线批量解码异常: %s", batch)
                for n in batch:
                    self.failed.emit(n, f"{type(exc).__name__}: {exc}")
                if stop_after:
                    return
                continue
            for n in batch:
                data = results.get(n)
                if data is None:
                    self.failed.emit(n, "没有可用数据")
                elif data.error:
                    LOG.warning("曲线信号 %s 解码失败: %s", n, data.error)
                    self.failed.emit(n, data.error)
                else:
                    LOG.info("曲线信号 %s 解码完成: %d 段, %.2fs",
                             n, len(data.segments), time.perf_counter() - t0)
                    self.ready.emit(n, data)
            LOG.info("曲线批量完成: %d 个信号, 批次耗时 %.2fs", len(batch),
                     time.perf_counter() - t0)
            if stop_after:
                return

    def _load_batch(self, batch: list[str]) -> dict[str, CurveData]:
        """按「文件 → 信号」顺序取数并压缩，保证每个文件的帧只加载一次。"""
        from shiftscope.core import UnknownSignalError

        collected: dict[str, list[tuple[int, object]]] = {n: [] for n in batch}
        errors: dict[str, str] = {}
        for idx, (rec, span) in enumerate(zip(self._recordings, self._spans)):
            if self._stopped:
                break
            names: set[str] | None = None
            t_file = time.perf_counter()
            present: list[str] = []
            for name in batch:
                if name in errors:
                    continue
                if names is None:
                    names = set(rec.signal_names())
                if name in names:
                    present.append(name)
            if present:
                t0 = time.perf_counter()
                # 同文件的多个目标报文单遍读帧（Rust blf_read_fids），批量结果走缓存
                try:
                    got = rec.get_many(present)
                except Exception:  # noqa: BLE001 - 批量失败逐个回退，不拖垮其余信号
                    got = {}
                    for name in present:
                        try:
                            got[name] = rec.get(name)
                        except UnknownSignalError:
                            continue
                        except Exception as exc:  # noqa: BLE001
                            LOG.exception("曲线信号 %s 在 %s 读取失败", name, rec.file)
                            errors[name] = f"{type(exc).__name__}: {exc}"
                t_batch = time.perf_counter() - t0
                LOG.debug("曲线批量取数: %s | %d 个信号 | %.3fs",
                          rec.file, len(present), t_batch)
                for name in present:
                    series = got.get(name)
                    if series is None:
                        continue
                    if len(series):
                        collected[name].append((idx, series))
            LOG.debug("曲线遍历文件完成: %s | 本批 %d 个信号 | %.2fs",
                      rec.file, len(batch), time.perf_counter() - t_file)

        out: dict[str, CurveData] = {}
        for name in batch:
            if name in errors:
                out[name] = CurveData(name, error=errors[name])
                continue
            segments: list[CurveSegment] = []
            unit = ""
            for idx, series in collected.get(name, ()):
                span = self._spans[idx]
                if not unit:
                    unit = series.unit
                t_rel = np.maximum(
                    0.0, np.asarray(series.t, dtype=np.float64) - span.origin
                )
                t_c, v_c, labels = compress_step(t_rel, series.v)
                seg = CurveSegment(idx, t_c, v_c, labels)
                # 一次性预计算多分辨率包络：之后任意缩放/平移都只切片取点
                seg.ensure_levels()
                segments.append(seg)
            out[name] = CurveData(
                name, segments, unit, step=name in self._step_signals
            )
        return out


class SignalSearchDialog(QDialog):
    """非模态信号搜索弹窗：与主窗口「② 信号与值标注」完全一致的搜索语义。"""

    add_requested = Signal(list)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("搜索添加信号")
        self.resize(430, 480)
        lay = QVBoxLayout(self)

        top = QHBoxLayout()
        self.btn_all = QPushButton("全选(当前筛选)", self)
        self.btn_none = QPushButton("全不选(当前筛选)", self)
        self.btn_all.clicked.connect(lambda: self._set_all_visible(True))
        self.btn_none.clicked.connect(lambda: self._set_all_visible(False))
        top.addWidget(self.btn_all)
        top.addWidget(self.btn_none)
        top.addStretch(1)
        lay.addLayout(top)

        search_row = QHBoxLayout()
        self.chk_regex = QCheckBox("正则", self)
        self.chk_regex.setChecked(True)
        self.chk_regex.setToolTip(
            "勾选：按正则搜索（如 ETC2.*Gear）；非法正则时自动按 *targetG* 通配兜底\n"
            "取消勾选：按普通字面量搜索"
        )
        self.chk_case = QCheckBox("区分大小写", self)
        self.chk_case.setChecked(False)
        self.search_edit = QLineEdit(self)
        self.search_edit.textChanged.connect(self._apply_filter)
        self.chk_regex.stateChanged.connect(self._on_mode_changed)
        self.chk_case.stateChanged.connect(self._on_mode_changed)
        search_row.addWidget(QLabel("查找", self))
        search_row.addWidget(self.search_edit, 1)
        search_row.addWidget(self.chk_regex)
        search_row.addWidget(self.chk_case)
        lay.addLayout(search_row)

        self.list = QListWidget(self)
        self.list.setAlternatingRowColors(True)
        lay.addWidget(self.list, 1)

        bottom = QHBoxLayout()
        self.btn_add = QPushButton("添加信号", self)
        self.btn_add.clicked.connect(self._on_add)
        self.btn_close = QPushButton("关闭", self)
        self.btn_close.clicked.connect(self.hide)
        bottom.addStretch(1)
        bottom.addWidget(self.btn_add)
        bottom.addWidget(self.btn_close)
        lay.addLayout(bottom)
        self._apply_filter()

    def set_signals(self, names: list[str]) -> None:
        self.list.clear()
        for name in names:
            item = QListWidgetItem(name, self.list)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Unchecked)
        self._apply_filter()

    def _on_mode_changed(self) -> None:
        self.search_edit.setPlaceholderText(
            signal_search_placeholder(self.chk_regex.isChecked())
        )
        self._apply_filter()

    def _apply_filter(self) -> None:
        pattern = compile_signal_filter(
            self.search_edit.text(),
            self.chk_regex.isChecked(),
            self.chk_case.isChecked(),
        )
        for i in range(self.list.count()):
            item = self.list.item(i)
            item.setHidden(not (pattern is None or bool(pattern.search(item.text()))))

    def _visible_items(self) -> list[QListWidgetItem]:
        return [self.list.item(i) for i in range(self.list.count())
                if not self.list.item(i).isHidden()]

    def _set_all_visible(self, checked: bool) -> None:
        state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
        for item in self._visible_items():
            item.setCheckState(state)

    def _on_add(self) -> None:
        names = [
            self.list.item(i).text() for i in range(self.list.count())
            if self.list.item(i).checkState() == Qt.CheckState.Checked
        ]
        if not names:
            return
        for i in range(self.list.count()):
            item = self.list.item(i)
            if item.checkState() == Qt.CheckState.Checked:
                item.setCheckState(Qt.CheckState.Unchecked)
        self.add_requested.emit(names)


def _window_qss() -> str:
    """曲线工作台的局部样式表：与主程序调色板联动，限定 objectName 不污染主窗口。"""
    from shiftscope.viz.theme import is_dark

    if is_dark():
        border, chip, muted = "#343E4D", "#2A3442", "#8B98AB"
        hover, accent, surface = "#263040", "#6C9BFF", "#1D232C"
    else:
        border, chip, muted = "#DCE4EF", "#EAF0F9", "#7B8798"
        hover, accent, surface = "#EEF3FB", "#2563EB", "#F7F9FC"
    return f"""
    QMainWindow {{ background: palette(window); }}
    QWidget#curve-root {{ background: palette(window); }}
    QFrame#curve-sidebar {{ background: {surface}; border-right: 1px solid {border}; }}
    QFrame#curve-toolbar {{ background: palette(window); border-bottom: 1px solid {border}; }}
    QLabel#curve-heading {{ font-size: 14px; font-weight: 700; color: palette(text); }}
    QLabel#curve-count {{ color: {muted}; font-size: 10px; }}
    QLineEdit#curve-filter {{
        background: palette(base); color: palette(text);
        border: 1px solid {border}; border-radius: 6px; padding: 5px 9px;
        selection-background-color: {accent};
    }}
    QListWidget#curve-signals {{
        background: transparent; border: none; outline: none; padding: 2px; font-size: 11px;
    }}
    QListWidget#curve-signals::item {{
        padding: 7px 8px; border-bottom: 1px solid {border};
    }}
    QListWidget#curve-signals::item:hover {{ background: {hover}; }}
    QListWidget#curve-signals::item:selected {{ background: {chip}; color: palette(text); }}
    QPushButton#curve-tool {{
        background: palette(base); color: palette(text);
        border: 1px solid {border}; border-radius: 6px; padding: 5px 10px;
    }}
    QPushButton#curve-tool:hover {{ background: {hover}; }}
    QPushButton#curve-tool:checked {{
        background: {chip}; border-color: {accent}; color: {accent}; font-weight: 600;
    }}
    QPushButton#curve-primary {{
        background: {accent}; color: #FFFFFF; border: none; border-radius: 6px;
        padding: 6px 12px; font-weight: 600;
    }}
    QToolButton#curve-fit-btn, QToolButton#curve-diff-btn {{
        background: {surface}; color: {muted};
        border: 1px solid {border}; border-radius: 4px; padding: 2px 7px; font-size: 9px;
    }}
    QToolButton#curve-fit-btn:hover, QToolButton#curve-diff-btn:hover {{
        color: {accent}; border-color: {accent};
    }}
    QToolButton#curve-diff-btn:checked {{
        color: {accent}; border-color: {accent}; background: {chip}; font-weight: 600;
    }}
    QScrollArea#curve-scroll {{ background: transparent; border: none; }}
    QLabel#curve-status {{ color: {muted}; font-size: 10px; }}
    QLabel#curve-cursor {{ color: {accent}; font-size: 10px; font-weight: 600; }}
    """


class SignalCurvesWindow(QMainWindow):
    """信号波形工作台：左侧信号通道栏，右侧多文件分段轨道卡视图。"""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle(CURVE_WINDOW_TITLE)
        self.resize(1360, 800)
        self.setStyleSheet(_window_qss())
        self._bundle = None
        self._spans = []
        self._active_recs = []
        self._selected_files: set[str] | None = None
        self._colors: dict[str, str] = {}
        self._updating = False

        central = QWidget(self)
        central.setObjectName("curve-root")
        lay = QHBoxLayout(central)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        split = QSplitter(Qt.Orientation.Horizontal, central)
        split.setChildrenCollapsible(False)
        split.setHandleWidth(1)
        lay.addWidget(split, 1)

        # 左侧：信号通道栏
        left = QFrame(split)
        left.setObjectName("curve-sidebar")
        left.setMinimumWidth(280)
        left_lay = QVBoxLayout(left)
        left_lay.setContentsMargins(12, 12, 12, 10)
        left_lay.setSpacing(8)

        head = QHBoxLayout()
        title = QLabel("信号通道", left)
        title.setObjectName("curve-heading")
        self.count_label = QLabel("0 个", left)
        self.count_label.setObjectName("curve-count")
        head.addWidget(title)
        head.addStretch(1)
        head.addWidget(self.count_label)
        left_lay.addLayout(head)

        self.filter_edit = QLineEdit(left)
        self.filter_edit.setObjectName("curve-filter")
        self.filter_edit.setPlaceholderText("快速筛选已添加信号…")
        self.filter_edit.textChanged.connect(self._apply_quick_filter)
        left_lay.addWidget(self.filter_edit)

        bar = QHBoxLayout()
        bar.setSpacing(6)
        self.btn_add = QPushButton("添加", left)
        self.btn_add.setObjectName("curve-primary")
        self.btn_add.setToolTip("搜索并添加信号")
        self.btn_add.clicked.connect(self._open_search)
        self.btn_del = QPushButton("删除", left)
        self.btn_del.setObjectName("curve-tool")
        self.btn_del.clicked.connect(self.remove_selected)
        self.btn_color = QPushButton("颜色", left)
        self.btn_color.setObjectName("curve-tool")
        self.btn_color.setToolTip("给当前选中的信号选择曲线颜色（也可右键列表项）")
        self.btn_color.clicked.connect(self.choose_color_for_selected)
        bar.addWidget(self.btn_add, 1)
        bar.addWidget(self.btn_del, 1)
        bar.addWidget(self.btn_color, 1)
        left_lay.addLayout(bar)

        cols = QHBoxLayout()
        cols.setContentsMargins(8, 0, 10, 0)
        col_sig = QLabel("信号", left)
        col_sig.setObjectName("curve-status")
        col_val = QLabel("值", left)
        col_val.setObjectName("curve-status")
        col_val.setFixedWidth(VALUE_COL_W - 10)
        col_val.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        cols.addWidget(col_sig)
        cols.addStretch(1)
        cols.addWidget(col_val)
        left_lay.addLayout(cols)

        self.signal_list = QListWidget(left)
        self.signal_list.setObjectName("curve-signals")
        self.signal_list.setItemDelegate(_SignalRowDelegate(self.signal_list))
        self.signal_list.setUniformItemSizes(True)
        self.signal_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.signal_list.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.signal_list.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.signal_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.signal_list.customContextMenuRequested.connect(self._on_context_menu)
        self.signal_list.itemChanged.connect(self._on_item_changed)
        left_lay.addWidget(self.signal_list, 1)
        self._hint = QLabel("游标悬停/锁定后，值列显示各信号在该时刻的读数", left)
        self._hint.setObjectName("curve-status")
        self._hint.setWordWrap(True)
        left_lay.addWidget(self._hint)
        split.addWidget(left)

        # 右侧：工具栏 + 波形画布 + 游标状态栏
        right = QWidget(split)
        right_lay = QVBoxLayout(right)
        right_lay.setContentsMargins(0, 0, 0, 0)
        right_lay.setSpacing(0)

        toolbar = QFrame(right)
        toolbar.setObjectName("curve-toolbar")
        tb = QHBoxLayout(toolbar)
        tb.setContentsMargins(12, 8, 12, 8)
        tb.setSpacing(8)
        heading = QLabel("波形视图", toolbar)
        heading.setObjectName("curve-heading")
        self.info_label = QLabel("未添加信号", toolbar)
        self.info_label.setObjectName("curve-count")
        tb.addWidget(heading)
        tb.addWidget(self.info_label)
        tb.addStretch(1)
        self.btn_pause = QPushButton("暂停", toolbar)
        self.btn_pause.setObjectName("curve-tool")
        self.btn_pause.setCheckable(True)
        self.btn_pause.setToolTip("暂停/继续后台解码与绘制（已绘曲线保留）")
        self.btn_pause.toggled.connect(self._on_pause_toggled)
        tb.addWidget(self.btn_pause)
        self.btn_reset = QPushButton("重置", toolbar)
        self.btn_grid = QPushButton("网格", toolbar)
        self.btn_zoom_out = QPushButton("－", toolbar)
        self.btn_zoom_in = QPushButton("＋", toolbar)
        for btn in (self.btn_reset, self.btn_grid, self.btn_zoom_out, self.btn_zoom_in):
            btn.setObjectName("curve-tool")
            tb.addWidget(btn)
        self.btn_reset.setToolTip("恢复全量时间范围 (R)")
        self.btn_grid.setToolTip("显示/隐藏网格 (G)")
        self.btn_grid.setCheckable(True)
        self.btn_grid.setChecked(True)
        self.btn_zoom_out.setToolTip("缩小时间轴")
        self.btn_zoom_in.setToolTip("放大时间轴")
        right_lay.addWidget(toolbar)

        self.scroll = QScrollArea(right)
        self.scroll.setObjectName("curve-scroll")
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.canvas = SignalCurvesCanvas(self.scroll)
        self.btn_reset.clicked.connect(self.canvas.reset_zoom)
        self.btn_grid.clicked.connect(self.canvas.set_grid)
        self.btn_zoom_out.clicked.connect(lambda: self.canvas._zoom(1.25, self.canvas.px_to_t(
            (self.canvas._plot_rect().left() + self.canvas._plot_rect().right()) / 2)))
        self.btn_zoom_in.clicked.connect(lambda: self.canvas._zoom(0.8, self.canvas.px_to_t(
            (self.canvas._plot_rect().left() + self.canvas._plot_rect().right()) / 2)))
        self.canvas.cursor_changed.connect(self._on_cursor_changed)
        self.scroll.setWidget(self.canvas)
        right_lay.addWidget(self.scroll, 1)

        status = QFrame(right)
        status.setObjectName("curve-toolbar")
        sb = QHBoxLayout(status)
        sb.setContentsMargins(12, 5, 12, 5)
        self.cursor_label = QLabel("悬停查看数值 · 点击锁定游标", status)
        self.cursor_label.setObjectName("curve-cursor")
        tips = QLabel("滚轮缩放 · 拖拽平移 · 点击文件段跳转 · R 重置 / F 适配Y / G 网格 / D 差分线", status)
        tips.setObjectName("curve-status")
        sb.addWidget(self.cursor_label)
        sb.addStretch(1)
        sb.addWidget(tips)
        right_lay.addWidget(status)
        split.addWidget(right)
        split.setStretchFactor(1, 1)
        split.setSizes([300, 1080])
        self.setCentralWidget(central)

        self._pending: set[str] = set()  # 已入队、尚未解码完成的信号，避免重复解码
        self._paused = False
        # 明确为档位/阶段（离散语义）的信号：曲线画阶梯（与 worker 共享同一集合对象）
        self._step_signals: set[str] = set()
        self.search_dialog = SignalSearchDialog(self)
        self.search_dialog.add_requested.connect(self._add_from_search)
        self._worker: CurveLoaderWorker | None = None
        self._start_worker()

    def _on_cursor_changed(self, text: str) -> None:
        self.cursor_label.setText(text or "悬停查看数值 · 点击锁定游标")
        self._refresh_values()

    def _refresh_values(self) -> None:
        """把游标时刻各信号的读数写到左侧列表「值」列（无游标时显示「—」）。"""
        ax = self.canvas.active_x
        self._updating = True
        try:
            for i in range(self.signal_list.count()):
                item = self.signal_list.item(i)
                name = item.text()
                txt = self.canvas.value_text_at(name, ax) if ax is not None else "—"
                if item.data(VALUE_ROLE) != txt:
                    item.setData(VALUE_ROLE, txt)
        finally:
            self._updating = False

    def _apply_quick_filter(self) -> None:
        """侧栏即时筛选（字面量，大小写不敏感）；高级正则搜索仍走搜索弹窗。"""
        kw = self.filter_edit.text().strip().lower()
        for i in range(self.signal_list.count()):
            item = self.signal_list.item(i)
            item.setHidden(bool(kw) and kw not in item.text().lower())

    def _start_worker(self, recordings=None) -> None:
        self._worker = CurveLoaderWorker(
            self._bundle, self._spans, self, recordings,
            step_signals=self._step_signals,
        )
        self._worker.ready.connect(self._on_curve_ready)
        self._worker.failed.connect(self._on_curve_failed)
        if self._paused:
            self._worker.set_paused(True)
        self._worker.start()

    def set_step_signals(self, names) -> None:
        """设置画阶梯的信号（档位/阶段语义）：同步给后台 worker 与画布。"""
        new = set(names or ())
        if new == self._step_signals:
            return
        self._step_signals.clear()
        self._step_signals.update(new)
        self.canvas.set_step_signals(new)

    def _on_pause_toggled(self, paused: bool) -> None:
        """暂停/继续：控制后台解码队列，界面已绘曲线保持不动。"""
        self._paused = bool(paused)
        self.btn_pause.setText("继续" if self._paused else "暂停")
        self.btn_pause.setToolTip(
            "点击继续后台解码与绘制" if self._paused else "暂停/继续后台解码与绘制（已绘曲线保留）"
        )
        if self._worker is not None:
            self._worker.set_paused(self._paused)
        self._update_info()

    # ------------------------------------------------------------ 数据源
    def set_bundle(self, bundle, selected_files: set[str] | None = None) -> None:
        """更新数据源（重新加载/新增文件后调用），保留已添加信号与勾选状态。"""
        new_selected = set(selected_files) if selected_files is not None else None
        new_spans = build_file_spans(bundle, new_selected)
        new_active = active_recordings(bundle, new_selected)
        # 「同源」只看数据对象与参与绘制的文件对象是否未变：懒加载文件解码后
        # 会把目录里的 t_min/t_max 回填成真实帧时间（跨度只差几毫秒），不能因为
        # 这种毫秒级修正就把已绘曲线清空重画（用户会看到「加载中…」反复闪烁）。
        same_source = (
            bundle is self._bundle
            and [id(r) for r in new_active] == [id(r) for r in self._active_recs]
        )
        spans_changed = new_spans != self._spans
        LOG.info(
            "曲线数据源更新: 文件 %d 个, 已勾选文件 %s, 同源复用=%s, 时间跨度变化=%s, 已勾选信号=%d",
            len(new_active),
            "自动" if new_selected is None else len(new_selected),
            same_source, spans_changed, len(self.checked_signals()),
        )
        if not same_source:
            LOG.info(
                "曲线数据源重建原因: bundle对象相同=%s, 活动文件相同=%s",
                bundle is self._bundle,
                [id(r) for r in new_active] == [id(r) for r in self._active_recs],
            )
        self._bundle = bundle
        self._selected_files = new_selected
        self._spans = new_spans
        self._active_recs = new_active
        names = bundle.all_signal_names() if bundle is not None else []
        old_colors = dict(self._colors)
        self._colors = {
            n: old_colors.get(n, series_color(i)) for i, n in enumerate(names)
        }
        if same_source:
            # 数据源对象/文件集合没变：不清空已绘曲线、不重建 worker，
            # 只刷新时间轴跨度，并补发尚未解码的勾选信号（已解码的直接命中缓存）。
            if spans_changed:
                self.canvas.set_spans(new_spans)
            for name in self.checked_signals():
                self._enqueue(name)
            return
        self.canvas.set_spans(self._spans)
        self.canvas.clear_data()
        self._pending.clear()
        self.search_dialog.set_signals(names)
        if self._worker is not None:
            self._worker.stop()
        self._start_worker(self._active_recs)
        # 已勾选的信号重新请求解码
        for name in self.checked_signals():
            self._enqueue(name)
        self._update_info()

    def set_selected_files(self, selected_files: set[str] | None) -> None:
        """文件勾选变化时同步时间跨度与曲线。"""
        if self._bundle is None:
            return
        self.set_bundle(self._bundle, selected_files)

    def closeEvent(self, event) -> None:
        if self._worker is not None:
            self._worker.stop()
        self.search_dialog.hide()
        super().closeEvent(event)

    # ------------------------------------------------------------ 左侧列表
    def add_signals(self, names: list[str], *, checked: bool = False) -> None:
        """添加信号到左列；「添加信号」按钮默认未勾选，搜索选择则立即勾选出曲线。"""
        existing = {
            self.signal_list.item(i).text(): self.signal_list.item(i)
            for i in range(self.signal_list.count())
        }
        self._updating = True
        try:
            for name in names:
                item = existing.get(name)
                if item is None:
                    item = QListWidgetItem(name, self.signal_list)
                    item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                    item.setCheckState(Qt.CheckState.Unchecked)
                    item.setIcon(_swatch_icon(self._colors.get(name, "#4C8DF6")))
                    item.setData(COLOR_ROLE, self._colors.get(name, "#4C8DF6"))
                    item.setData(VALUE_ROLE, "—")
                    item.setToolTip(name)
                    existing[name] = item
                if checked:
                    item.setCheckState(Qt.CheckState.Checked)
        finally:
            self._updating = False
        if checked:
            self._sync_checked_curves()
        self._update_info()

    def _add_from_search(self, names: list[str]) -> None:
        """右键搜索选中信号后立刻加入并勾选，曲线随后台解码异步出现。"""
        self.add_signals(names, checked=True)

    def _enqueue(self, name: str) -> None:
        if self._worker is None:
            return
        if name in self._pending:
            LOG.debug("曲线请求跳过（解码中）: %s", name)
            return
        if name in self.canvas.data:
            LOG.debug("曲线请求跳过（已有数据）: %s", name)
            return
        self._pending.add(name)
        self.canvas.set_color(name, self._colors.get(name, "#4C8DF6"))
        self._worker.enqueue(name)

    def _sync_checked_curves(self) -> None:
        checked_names = self.checked_signals()
        self.canvas.set_signals(checked_names)
        for name in checked_names:
            self._enqueue(name)

    def _open_search(self) -> None:
        """非模态显示搜索弹窗：添加信号的同时仍可继续与主窗口交互。"""
        self.search_dialog.show()
        self.search_dialog.raise_()
        self.search_dialog.activateWindow()

    def _on_context_menu(self, pos) -> None:
        menu = QMenu(self)
        menu.addAction("搜索添加信号…", self._open_search)
        item = self.signal_list.itemAt(pos)
        if item is not None:
            menu.addSeparator()
            menu.addAction("设置曲线颜色…", lambda: self.choose_color(item.text()))
            menu.addAction("删除", self.remove_selected)
        menu.exec(self.signal_list.mapToGlobal(pos))

    def choose_color_for_selected(self) -> None:
        """工具栏「曲线颜色…」：给当前选中的信号改颜色。"""
        item = self.signal_list.currentItem()
        if item is None:
            items = self.signal_list.selectedItems()
            item = items[0] if items else None
        if item is None:
            self._hint.setText("请先在左侧选中一个信号，再点「曲线颜色…」")
            return
        self.choose_color(item.text())

    def choose_color(self, name: str) -> None:
        """弹出颜色选择框，确认后同步更新列表色块与画布曲线颜色。"""
        current = QColor(self._colors.get(name, "#4C8DF6"))
        col = QColorDialog.getColor(current, self, f"选择曲线颜色 - {name}")
        if col.isValid():
            self.set_signal_color(name, col.name())

    def set_signal_color(self, name: str, color: str) -> None:
        """设置某信号曲线颜色（供颜色对话框与测试调用）。"""
        self._colors[name] = str(color)
        for i in range(self.signal_list.count()):
            item = self.signal_list.item(i)
            if item.text() == name:
                item.setIcon(_swatch_icon(self._colors[name]))
                item.setData(COLOR_ROLE, self._colors[name])
                break
        self.canvas.set_color(name, self._colors[name])

    def checked_signals(self) -> list[str]:
        return [
            self.signal_list.item(i).text()
            for i in range(self.signal_list.count())
            if self.signal_list.item(i).checkState() == Qt.CheckState.Checked
        ]

    def _on_item_changed(self, item: QListWidgetItem) -> None:
        if self._updating:
            return
        self._sync_checked_curves()
        self._update_info()

    def remove_selected(self) -> None:
        """删除选中信号；若包含已勾选信号，先弹确认框，确认后曲线消失。"""
        rows = sorted(
            {idx.row() for idx in self.signal_list.selectedIndexes()}, reverse=True
        )
        if not rows:
            return
        names = [self.signal_list.item(r).text() for r in rows]
        checked = [
            r for r in rows
            if self.signal_list.item(r).checkState() == Qt.CheckState.Checked
        ]
        if checked:
            reply = QMessageBox.question(
                self, "确认删除信号",
                "选中的信号中有已勾选的，删除后对应曲线会消失。\n确认删除吗？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                return
        self._updating = True
        try:
            for r in rows:
                self.signal_list.takeItem(r)
        finally:
            self._updating = False
        for name in names:
            self.canvas.data.pop(name, None)
            self._pending.discard(name)
        self.canvas.set_signals(self.checked_signals())
        self._update_info()

    def _update_info(self) -> None:
        total = self.signal_list.count()
        checked = len(self.checked_signals())
        ready = sum(1 for n in self.checked_signals() if n in self.canvas.data)
        self.count_label.setText(f"{total} 个")
        suffix = " · 已暂停" if self._paused else ""
        self.info_label.setText(
            (f"已勾选 {checked} 个 · 曲线 {ready}/{checked} 就绪{suffix}"
             if total else f"未添加信号（点「添加」搜索）{suffix}")
        )

    def _on_curve_ready(self, name: str, data: CurveData) -> None:
        self._pending.discard(name)
        if name not in self.canvas.signals:
            return
        data.step = name in self._step_signals
        self.canvas.set_data(name, data)
        self._refresh_values()
        self._update_info()

    def _on_curve_failed(self, name: str, msg: str) -> None:
        self._pending.discard(name)
        if name not in self.canvas.signals:
            return
        self.canvas.set_data(name, CurveData(name, error=msg))
        self._refresh_values()
        self._update_info()


__all__ = ["SignalCurvesWindow", "SignalSearchDialog", "CurveLoaderWorker", "compress_step"]
