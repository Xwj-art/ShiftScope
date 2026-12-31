"""绘图与交互层：PySide6 自绘散点图，复刻原前端 index.html 的交互行为。

X 轴为事件序号，Y 轴为时间(ms)。支持：
- 档位切换标注（多换挡类型时显示，按类型配色、防重叠）
- 竖线游标（按下即抓取，左右拖动吸附最近事件，圆点+读数框）
- 上下界横线拖动与区间统计（频率统计由 app 层计算）
- 滚轮以鼠标位置为中心同时缩放 X/Y
"""
from __future__ import annotations

import math

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPen
from PySide6.QtWidgets import QWidget

from .data import (
    TOTAL_KEY,
    TOTAL_LABEL,
    Column,
    Event,
    ShiftType,
    event_value,
    fmt_ms,
    js_round1,
    short_gear,
)
from .theme import colors, UPPER_COLOR, LOWER_COLOR

GRID_LEFT, GRID_RIGHT, GRID_TOP, GRID_BOTTOM = 68, 24, 64, 46
DEFAULT_UPPER, DEFAULT_LOWER = 350.0, 50.0


def nice_step(span: float, target: int = 6) -> float:
    if span <= 0:
        return 1.0
    rough = span / max(1, target)
    mag = 10.0 ** math.floor(math.log10(rough))
    for m in (1, 2, 2.5, 5, 10):
        if m * mag >= rough:
            return m * mag
    return 10 * mag


def nice_int_step(span: float, target: int = 8) -> int:
    """X 轴是事件序号：刻度步长必须是正整数，避免 2.5 步长取整后重复/跳号。"""
    if span <= 0:
        return 1
    rough = max(1.0, span / max(1, target))
    mag = 10.0 ** math.floor(math.log10(rough))
    for m in (1, 2, 5, 10):
        step = int(m * mag)
        if step >= rough:
            return max(1, step)
    return max(1, int(10 * mag))


def nice_ceil(v: float) -> float:
    if v <= 0:
        return 1.0
    step = nice_step(v, 5)
    return math.ceil(v / step) * step


class ScatterPlot(QWidget):
    statusChanged = Signal(str)
    hLinesChanged = Signal()
    cursorChanged = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.CrossCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)

        self.events: list[Event] = []
        self.columns: list[Column] = []          # 已勾选的时间列
        self.shift_types: list[ShiftType] = []   # 已勾选的换挡类型（用于是否标注）
        self.gear_colors: dict[str, str] = {}
        self.empty_text = "选择 xlsx 文件后显示曲线"

        self.x_range = (0.0, 1.0)
        self.y_range = (0.0, 1.0)
        self._base_x = self.x_range
        self._base_y = self.y_range

        self.upper = DEFAULT_UPPER
        self.lower = DEFAULT_LOWER
        self.cursor_no: float | None = None
        self.cursor_selected = False
        self.cursor_dragging = False
        self.cursor_hover = False
        self._hover_hline: str | None = None
        self._drag_hline: str | None = None
        self._sel_hline: str | None = None
        self._mouse_pos: QPointF | None = None
        self._tooltip: dict | None = None
        # _plottable() 在 hover / paint / 命中检测中高频调用，缓存筛选结果避免
        # 每次鼠标移动都重建列表（O(N_events × N_columns)）。
        self._plottable_cache: list[Event] = []

    # ---------- 数据入口 ----------
    def update_data(self, events, columns, shift_types, gear_colors):
        self.events = events
        self.columns = columns
        self.shift_types = shift_types
        self.gear_colors = gear_colors
        self._plottable_cache = [
            e for e in events
            if any(event_value(e, c.key) is not None for c in columns)
        ]
        self._recalc_range()
        self.x_range, self.y_range = self._base_x, self._base_y
        self.reset_hlines()
        self.cursor_no = None
        self.cursor_selected = False
        self.cursor_dragging = False
        self.cursor_hover = False
        self._ensure_cursor()
        self._emit_status()
        self.update()

    def _plottable(self) -> list[Event]:
        return self._plottable_cache

    def _series_color(self, e: Event, col: Column) -> QColor:
        """数据点颜色：总时间序列按换挡类型着色，其余时间列用列配色。"""
        if col.key == TOTAL_KEY:
            return QColor(self.gear_colors.get(e.gear, col.color))
        return QColor(col.color)

    def _recalc_range(self):
        nos = [e.no for e in self.events]
        if nos:
            xmin, xmax = min(nos), max(nos)
            if xmin == xmax:
                xmin, xmax = xmin - 1, xmax + 1
            xmin = max(1.0, xmin)
            if xmax <= xmin:
                xmax = xmin + 1.0
            self._base_x = (xmin, xmax)
        else:
            self._base_x = (1.0, 2.0)
        vals = [
            v for e in self.events for c in self.columns
            if (v := event_value(e, c.key)) is not None
        ]
        if vals:
            ymin = max(0.0, math.floor(min(vals)))
            ymax = nice_ceil(max(vals) * 1.02)
            if ymax <= ymin:
                ymax = ymin + 1.0
            self._base_y = (ymin, ymax)
        else:
            self._base_y = (0.0, 1.0)

    def reset_hlines(self):
        self.upper, self.lower = DEFAULT_UPPER, DEFAULT_LOWER
        self._sel_hline = self._drag_hline = self._hover_hline = None

    def reset_zoom(self):
        self.x_range, self.y_range = self._base_x, self._base_y
        self.update()

    # ---------- 坐标换算 ----------
    def plot_rect(self) -> QRectF:
        top = GRID_TOP + self._legend_extra_top()
        return QRectF(
            GRID_LEFT, top,
            max(1.0, self.width() - GRID_LEFT - GRID_RIGHT),
            max(1.0, self.height() - top - GRID_BOTTOM),
        )

    def x_to_px(self, v: float) -> float:
        r, (a, b) = self.plot_rect(), self.x_range
        return r.left() if b == a else r.left() + (v - a) / (b - a) * r.width()

    def y_to_px(self, v: float) -> float:
        r, (a, b) = self.plot_rect(), self.y_range
        return r.bottom() if b == a else r.bottom() - (v - a) / (b - a) * r.height()

    def px_to_x(self, px: float) -> float:
        r, (a, b) = self.plot_rect(), self.x_range
        return a + (px - r.left()) / r.width() * (b - a)

    def px_to_y(self, py: float) -> float:
        r, (a, b) = self.plot_rect(), self.y_range
        return a + (r.bottom() - py) / r.height() * (b - a)

    def _event_at_cursor(self) -> Event | None:
        if self.cursor_no is None:
            return None
        for e in self.events:
            if e.no == self.cursor_no:
                return e
        return None

    def _ensure_cursor(self):
        lst = self._plottable()
        if not lst:
            self.cursor_no = None
            return
        if self.cursor_no is None or not any(e.no == self.cursor_no for e in lst):
            self.cursor_no = lst[len(lst) // 4].no

    def _cursor_status(self) -> str:
        """选中游标时的状态栏文本：显示游标事件，不混入鼠标悬停坐标。"""
        e = self._event_at_cursor()
        if e is None:
            return "悬停查看数值"
        vals = []
        for c in self.columns:
            v = event_value(e, c.key)
            if v is not None:
                vals.append(f"{c.label} {fmt_ms(v)}ms")
        parts = [f"已选 序号 {fmt_ms(e.no)}", e.gear]
        if vals:
            parts.extend(vals[:2])
            if len(vals) > 2:
                parts.append(f"等 {len(vals)} 列")
        return " · ".join(parts)

    def _emit_status(self, hover_text: str | None = None) -> None:
        if self.cursor_selected or self.cursor_dragging:
            self.statusChanged.emit(self._cursor_status())
        elif hover_text is not None:
            self.statusChanged.emit(hover_text)
        else:
            self.statusChanged.emit("悬停查看数值")

    # ---------- 命中检测 ----------
    def _hit_hline(self, p: QPointF) -> str | None:
        if not self._plottable():
            return None
        r = self.plot_rect()
        if p.x() < r.left() - 4 or p.x() > r.right() + 4:
            return None
        best, best_d = None, 8.0
        for name, val in (("upper", self.upper), ("lower", self.lower)):
            y = self.y_to_px(val)
            if r.top() - 2 <= y <= r.bottom() + 2:
                d = abs(p.y() - y)
                if d <= best_d:
                    best_d, best = d, name
        return best

    def _hit_cursor(self, p: QPointF) -> bool:
        if not self._plottable() or self.cursor_no is None:
            return False
        px = self.x_to_px(self.cursor_no)
        r = self.plot_rect()
        if px < r.left() - 6 or px > r.right() + 6:
            return False
        return abs(p.x() - px) <= 7 and r.top() - 28 <= p.y() <= r.bottom() + 4

    def _hit_point(self, p: QPointF):
        """命中散点则返回 tooltip 数据（对齐原 ECharts formatter）。"""
        best, best_d = None, 7.0
        for e in self.events:
            px = self.x_to_px(e.no)
            if abs(px - p.x()) > 7:
                continue
            for c in self.columns:
                v = event_value(e, c.key)
                if v is None:
                    continue
                d = math.hypot(px - p.x(), self.y_to_px(v) - p.y())
                if d <= best_d:
                    best_d = d
                    best = {
                        "label": c.label, "no": e.no, "gear": e.gear, "value": v,
                        "axle": e.axle, "file": e.file, "dup": e.dup,
                    }
        return best

    def _move_cursor_to_px(self, px: float):
        lst = self._plottable()
        if not lst:
            return
        r = self.plot_rect()
        px = min(max(px, r.left()), r.right())
        xv = self.px_to_x(px)
        best = min(lst, key=lambda e: abs(e.no - xv))
        self.cursor_no = best.no
        self.cursorChanged.emit()
        self._emit_status()
        self.update()

    def _move_hline_to_py(self, line: str, py: float):
        r = self.plot_rect()
        py = min(max(py, r.top()), r.bottom())
        v = max(0.0, js_round1(self.px_to_y(py)))
        if line == "upper":
            self.upper = max(v, js_round1(self.lower + 0.1))
        else:
            self.lower = min(v, js_round1(self.upper - 0.1))
        self.hLinesChanged.emit()
        self.update()

    # ---------- 鼠标交互 ----------
    def mousePressEvent(self, e):
        if e.button() != Qt.MouseButton.LeftButton:
            return
        p = e.position()
        r = self.plot_rect()
        if not (r.left() <= p.x() <= r.right() and r.top() <= p.y() <= r.bottom()):
            return
        hit = self._hit_hline(p)
        if hit:
            self._drag_hline = self._sel_hline = hit
            self._hover_hline = None
            self.cursor_hover = False
            self.setCursor(Qt.CursorShape.SizeVerCursor)
            self.update()
            return
        if self._plottable():
            self.cursor_dragging = self.cursor_selected = True
            self.cursor_hover = False
            self._sel_hline = self._hover_hline = None
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            self._move_cursor_to_px(p.x())
            self.update()

    def mouseMoveEvent(self, e):
        p = e.position()
        self._mouse_pos = p
        if self._drag_hline:
            self._tooltip = None
            self._move_hline_to_py(self._drag_hline, p.y())
            return
        if self.cursor_dragging:
            self._tooltip = None
            self._move_cursor_to_px(p.x())
            return
        h = self._hit_hline(p)
        v = bool(not h and self._hit_cursor(p))
        if h != self._hover_hline or v != self.cursor_hover:
            self._hover_hline, self.cursor_hover = h, v
            self.setCursor(
                Qt.CursorShape.SizeVerCursor if h
                else Qt.CursorShape.SizeHorCursor if v
                else Qt.CursorShape.CrossCursor
            )
            self.update()
        tip = self._hit_point(p)
        if tip != self._tooltip:
            self._tooltip = tip
            self.update()
        r = self.plot_rect()
        # 没有可绘制数据时（未导入/未分析，或未勾选时间列/换挡类型），
        # 画布只显示空态提示，不应按默认坐标范围发出悬停数值。
        if self._plottable() and r.left() <= p.x() <= r.right() and r.top() <= p.y() <= r.bottom():
            self._emit_status(
                f"悬停 序号 {self.px_to_x(p.x()):.1f} · 时间 {self.px_to_y(p.y()):.1f} ms"
            )
        else:
            self._emit_status()

    def mouseReleaseEvent(self, e):
        if self._drag_hline:
            self._drag_hline = None
            self.setCursor(Qt.CursorShape.SizeVerCursor)
            self.update()
            return
        if self.cursor_dragging:
            self.cursor_dragging = False
            self.setCursor(Qt.CursorShape.SizeHorCursor)
            self._emit_status()
            self.update()

    def leaveEvent(self, e):
        changed = False
        if self.cursor_hover:
            self.cursor_hover = False
            changed = True
        if self._hover_hline:
            self._hover_hline = None
            changed = True
        if self._tooltip:
            self._tooltip = None
            changed = True
        if changed and not self.cursor_dragging and not self._drag_hline:
            self.setCursor(Qt.CursorShape.CrossCursor)
            self.update()
        if not self.cursor_dragging and not self._drag_hline:
            self._emit_status()

    def wheelEvent(self, e):
        if not self._plottable():
            return
        p, r = e.position(), self.plot_rect()
        px = min(max(p.x(), r.left()), r.right())
        py = min(max(p.y(), r.top()), r.bottom())
        xL, xR = self.px_to_x(r.left()), self.px_to_x(r.right())
        yB, yT = self.px_to_y(r.bottom()), self.px_to_y(r.top())
        atX, atY = self.px_to_x(px), self.px_to_y(py)
        dy = -e.angleDelta().y()
        factor = 1.22 if dy > 0 else 0.82
        nxL = max(1.0, atX - (atX - xL) * factor)
        nxR = atX + (xR - atX) * factor
        nyB = max(0.0, atY - (atY - yB) * factor)
        nyT = atY + (yT - atY) * factor
        if nxR - nxL < 0.5 or nyT - nyB < 0.5:
            return
        self.x_range, self.y_range = (nxL, nxR), (nyB, nyT)
        self.update()

    # ---------- 绘制 ----------
    def _font(self, size: int, bold: bool = False) -> QFont:
        f = QFont(self.font())
        f.setPointSize(size)
        f.setBold(bold)
        return f

    def paintEvent(self, event):
        c = colors()
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.fillRect(self.rect(), QColor(c["bg"]))
        r = self.plot_rect()
        if not self._plottable():
            p.setFont(self._font(11))
            p.setPen(QColor(c["muted"]))
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, self.empty_text)
            p.end()
            return
        self._draw_grid(p, r)
        self._draw_band(p, r)
        self._draw_series(p, r)
        self._draw_legend(p)
        self._draw_hlines(p, r)
        self._draw_cursor(p, r)
        self._draw_readout(p)
        self._draw_tooltip(p)
        p.end()

    def _draw_grid(self, p: QPainter, r: QRectF):
        c = colors()
        grid_pen = QPen(QColor(c["grid"]), 1)
        p.setFont(self._font(8))
        fm = QFontMetrics(p.font())
        xmin, xmax = self.x_range
        ymin, ymax = self.y_range

        p.setPen(grid_pen)
        xstep = nice_int_step(xmax - xmin, 8)
        seen_x: set[int] = set()
        v = max(1, math.ceil(xmin / xstep) * xstep)
        while v <= xmax + 1e-9:
            ix = int(round(v))
            px = self.x_to_px(ix)
            if r.left() - 0.5 <= px <= r.right() + 0.5:
                p.drawLine(QPointF(px, r.top()), QPointF(px, r.bottom()))
            if ix >= 1 and ix not in seen_x:  # 序号从 1 起；整数步长 + 去重
                seen_x.add(ix)
                label = str(ix)
                p.setPen(QColor(c["muted"]))
                p.drawText(
                    QPointF(px - fm.horizontalAdvance(label) / 2, r.bottom() + 17),
                    label,
                )
                p.setPen(grid_pen)
            v += xstep

        ystep = nice_step(ymax - ymin, 6)
        v = math.ceil(ymin / ystep) * ystep
        while v <= ymax + 1e-9:
            py = self.y_to_px(v)
            if r.top() - 0.5 <= py <= r.bottom() + 0.5:
                p.drawLine(QPointF(r.left(), py), QPointF(r.right(), py))
            label = fmt_ms(v)
            p.setPen(QColor(c["muted"]))
            p.drawText(QPointF(r.left() - 8 - fm.horizontalAdvance(label), py + 4), label)
            p.setPen(grid_pen)
            v += ystep

        p.setPen(QPen(QColor(c["border"]), 1))
        p.drawLine(QPointF(r.left(), r.bottom()), QPointF(r.right(), r.bottom()))

        p.setPen(QColor(c["muted"]))
        p.setFont(self._font(9))
        fmx = QFontMetrics(p.font())
        p.drawText(
            QPointF(r.left() + r.width() / 2 - fmx.horizontalAdvance("序号") / 2, self.height() - 6),
            "序号",
        )
        p.save()
        p.translate(14, r.top() + r.height() / 2 + fmx.horizontalAdvance("时间 (ms)") / 2)
        p.rotate(-90)
        p.drawText(QPointF(0, 0), "时间 (ms)")
        p.restore()

    def _draw_band(self, p: QPainter, r: QRectF):
        th = colors()
        yu, yl = self.y_to_px(self.upper), self.y_to_px(self.lower)
        if r.top() - 1 <= yu <= r.bottom() + 1 and r.top() - 1 <= yl <= r.bottom() + 1 and yl - yu >= 1:
            band = QColor(th["band"])
            band.setAlpha(28 if th["bg"] != "#FFFFFF" else 16)
            p.fillRect(QRectF(r.left(), yu, r.width(), yl - yu), band)

    def _draw_series(self, p: QPainter, r: QRectF):
        th = colors()
        # 点多时隐藏逐点档位标签，避免 172 个标签堆在底部；筛选到少量事件再显示
        show_label = (
            sum(1 for t in self.shift_types if t.checked) > 1
            and len(self._plottable()) <= 40
        )
        placed: list[QRectF] = []
        font = self._font(8, True)
        fm = QFontMetrics(font)
        for ci, col in enumerate(self.columns):
            is_total = col.key == TOTAL_KEY
            color = QColor(col.color)
            label_on = show_label and ci == 0
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(color)
            for e in self.events:
                v = event_value(e, col.key)
                if v is None:
                    continue
                px, py = self.x_to_px(e.no), self.y_to_px(v)
                if not (r.left() <= px <= r.right() and r.top() <= py <= r.bottom()):
                    continue
                if is_total:
                    # 总时间点按换挡类型配色，与卡片/下拉圆点颜色一致
                    p.setBrush(self._series_color(e, col))
                p.drawEllipse(QPointF(px, py), 4, 4)
                if label_on:
                    txt = short_gear(e.gear)
                    tw, tht = fm.horizontalAdvance(txt), fm.height()
                    rect = QRectF(px - tw / 2, py - 12 - tht, tw, tht)
                    if any(rect.intersects(x) for x in placed):
                        continue
                    placed.append(rect)
                    p.setFont(font)
                    p.setPen(QColor(th["bg"]))
                    for dx, dy in ((-1, 0), (1, 0), (0, -1), (0, 1), (-1, -1), (1, 1)):
                        p.drawText(rect.translated(dx, dy), txt)
                    p.setPen(QColor(self.gear_colors.get(e.gear, th["muted"])))
                    p.drawText(rect, txt)
                    p.setPen(Qt.PenStyle.NoPen)

    def _legend_items(self) -> list[tuple[str, str]]:
        """图例项：普通时间列一项；总时间按勾选的换挡类型各一项（类型配色）。"""
        items: list[tuple[str, str]] = []
        for col in self.columns:
            if col.key == TOTAL_KEY:
                tlist = [t for t in self.shift_types if getattr(t, "checked", True)]
                if not tlist:
                    tlist = list(self.shift_types)
                if not tlist:
                    items.append((col.color, col.label))
                elif len(tlist) == 1:
                    items.append((tlist[0].color or col.color, col.label))
                else:
                    for t in tlist:
                        items.append((t.color or col.color, f"{TOTAL_LABEL}·{t.label}"))
                continue
            items.append((col.color, col.label))
        return items

    def _legend_layout(self) -> list[list[tuple[str, str, int]]]:
        """按当前宽度把图例排成多行（每项 (颜色, 文案, 宽度)），带缓存。"""
        items = self._legend_items()
        if not items:
            return []
        key = (self.width(), tuple(items))
        if getattr(self, "_legend_cache_key", None) == key:
            return self._legend_cache_rows
        fm = QFontMetrics(self._font(9))
        gap, dot = 18, 9
        max_w = max(120.0, self.width() - GRID_LEFT - 12.0)
        rows: list[list[tuple[str, str, int]]] = []
        cur: list[tuple[str, str, int]] = []
        cur_w = 0.0
        for color, label in items:
            w = dot + 6 + fm.horizontalAdvance(label)
            add = w if not cur else gap + w
            if cur and cur_w + add > max_w:
                rows.append(cur)
                cur, cur_w = [], 0.0
                add = w
            cur.append((color, label, w))
            cur_w += add
        if cur:
            rows.append(cur)
        self._legend_cache_key = key
        self._legend_cache_rows = rows
        return rows

    def _legend_extra_top(self) -> float:
        """图例超过默认 3 行时把绘图区整体下移，避免图例被裁掉。"""
        rows = self._legend_layout()
        return max(0, len(rows) - 3) * 18.0

    def _draw_legend(self, p: QPainter):
        rows = self._legend_layout()
        if not rows:
            return
        th = colors()
        font = self._font(9)
        gap, dot = 18, 9
        p.setFont(font)
        for ri, row in enumerate(rows):
            base_y = 22 + ri * 18
            if base_y > self.height():
                break
            total = sum(w for _, _, w in row) + gap * (len(row) - 1)
            x = max(GRID_LEFT, (self.width() - total) / 2)
            for color, label, w in row:
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(QColor(color))
                p.drawEllipse(QPointF(x + dot / 2, base_y - 4), dot / 2, dot / 2)
                p.setPen(QColor(th["text"]))
                p.drawText(QPointF(x + dot + 6, base_y), label)
                x += w + gap

    def _draw_hlines(self, p: QPainter, r: QRectF):
        theme = colors()
        font = self._font(8, True)
        fm = QFontMetrics(font)
        for name, val, base in (("upper", self.upper, UPPER_COLOR), ("lower", self.lower, LOWER_COLOR)):
            y = self.y_to_px(val)
            if not (r.top() - 1 <= y <= r.bottom() + 1):
                continue
            active = self._sel_hline == name or self._drag_hline == name
            hover = self._hover_hline == name
            width = 4 if active else (3 if hover else 2)
            p.setPen(QPen(QColor(base), width))
            p.drawLine(QPointF(r.left(), y), QPointF(r.right(), y))

            txt = f"{'上界' if name == 'upper' else '下界'} {fmt_ms(val)} ms"
            tw, box_h = fm.horizontalAdvance(txt), fm.height()
            box = QRectF(
                r.right() - 32 - tw - 12,
                y - box_h - 4 if name == "upper" else y + 4,
                tw + 12,
                box_h + 4,
            )
            p.setBrush(QColor(base) if active else QColor(theme["surface"]))
            p.setPen(QPen(QColor(base), 1))
            p.drawRoundedRect(box, 3, 3)
            p.setFont(font)
            p.setPen(QColor(theme["accent_fg"]) if active else QColor(base))
            p.drawText(box, Qt.AlignmentFlag.AlignCenter, txt)

    def _draw_cursor(self, p: QPainter, r: QRectF):
        theme = colors()
        e = self._event_at_cursor()
        if e is None:
            return
        px = self.x_to_px(self.cursor_no)
        if not (r.left() - 1 <= px <= r.right() + 1):
            return
        active = self.cursor_selected or self.cursor_dragging
        width = 4 if active else (3 if self.cursor_hover else 2)
        accent = QColor(theme["accent"])
        if not active:
            accent.setAlpha(190)
        p.setPen(QPen(accent, width))
        p.drawLine(QPointF(px, r.top()), QPointF(px, r.bottom()))

        if active or self.cursor_hover:
            font = self._font(8, True)
            fm = QFontMetrics(font)
            txt = fmt_ms(self.cursor_no) if not float(self.cursor_no).is_integer() else str(int(self.cursor_no))
            tw, box_h = fm.horizontalAdvance(txt), fm.height()
            box = QRectF(px - tw / 2 - 7, max(2.0, r.top() - 28), tw + 14, box_h + 6)
            p.setBrush(QColor(theme["accent"]))
            p.setPen(Qt.PenStyle.NoPen)
            p.drawRoundedRect(box, 3, 3)
            p.setFont(font)
            p.setPen(QColor(theme["accent_fg"]))
            p.drawText(box, Qt.AlignmentFlag.AlignCenter, txt)
            for col in self.columns:
                v = event_value(e, col.key)
                if v is None:
                    continue
                py = self.y_to_px(v)
                if r.top() - 1 <= py <= r.bottom() + 1:
                    p.setPen(QPen(QColor(theme["bg"]), 2))
                    p.setBrush(self._series_color(e, col))
                    p.drawEllipse(QPointF(px, py), 4.5, 4.5)

    def _draw_readout(self, p: QPainter):
        if not (self.cursor_selected or self.cursor_dragging):
            return
        theme = colors()
        e = self._event_at_cursor()
        if e is None:
            return
        font = self._font(9)
        fm = QFontMetrics(font)
        header = f"序号 {fmt_ms(e.no)}" + (f" · {e.axle}" if e.axle else "") + f" · {e.gear}"
        rows = []
        for col in self.columns:
            v = event_value(e, col.key)
            rows.append((self._series_color(e, col).name(), col.label,
                         "—" if v is None else f"{fmt_ms(v)} ms"))
        max_w = max([fm.horizontalAdvance(header)] + [
            fm.horizontalAdvance(label) + fm.horizontalAdvance(val) + 34 for _, label, val in rows
        ])
        h = 30 + 19 * len(rows)
        x, y = self.width() - 14 - max_w - 24, 12
        box = QRectF(x, y, max_w + 24, h)
        p.setBrush(QColor(theme["tooltip_bg"]))
        p.setPen(QPen(QColor(theme["border"]), 1))
        p.drawRoundedRect(box, 4, 4)
        p.setFont(font)
        p.setPen(QColor(theme["text"]))
        p.drawText(QRectF(x + 12, y + 6, max_w, 18), header)
        p.setPen(QColor(theme["border"]))
        p.drawLine(QPointF(x + 12, y + 27), QPointF(x + max_w + 12, y + 27))
        for i, (color, label, val) in enumerate(rows):
            ly = y + 31 + 19 * i
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(color))
            p.drawEllipse(QPointF(x + 15, ly + 8), 3, 3)
            p.setPen(QColor(theme["muted"]))
            p.drawText(QPointF(x + 24, ly + 12), label)
            p.setPen(QColor(theme["text"]))
            p.drawText(QRectF(x + 24, ly, max_w - 24, 18), Qt.AlignmentFlag.AlignRight, val)

    def _draw_tooltip(self, p: QPainter):
        if not self._tooltip or self._mouse_pos is None:
            return
        theme = colors()
        t = self._tooltip
        lines = [
            t["label"],
            f"序号 {fmt_ms(t['no'])}　档位 {t['gear']}",
            f"时间 {fmt_ms(t['value'])} ms",
        ]
        if t["axle"]:
            lines.append(f"桥 {t['axle']}")
        if t["file"]:
            lines.append(f"文件 {t['file']}")
        if t["dup"] and t["dup"] != "N":
            lines.append(f"重复 {t['dup']}")

        font = self._font(8)
        fm = QFontMetrics(font)
        w = max(fm.horizontalAdvance(s) for s in lines) + 24
        h = 8 + 17 * len(lines) + 6
        mx, my = self._mouse_pos.x(), self._mouse_pos.y()
        x, y = mx + 14, my + 14
        if x + w > self.width() - 6:
            x = mx - w - 14
        if y + h > self.height() - 6:
            y = my - h - 14
        box = QRectF(max(2.0, x), max(2.0, y), w, h)
        p.setBrush(QColor(theme["tooltip_bg"]))
        p.setPen(QPen(QColor(theme["border"]), 1))
        p.drawRoundedRect(box, 4, 4)
        bold = self._font(8, True)
        for i, line in enumerate(lines):
            p.setFont(bold if i == 0 else font)
            p.setPen(QColor(theme["text"]))
            p.drawText(QRectF(box.left() + 12, box.top() + 7 + 17 * i, w - 20, 16), line)


__all__ = ["ScatterPlot", "GRID_LEFT", "GRID_RIGHT", "GRID_TOP", "GRID_BOTTOM"]
