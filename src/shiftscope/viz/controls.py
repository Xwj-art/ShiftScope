"""控件层：多选下拉、上下界统计条。"""
from __future__ import annotations

from PySide6.QtCore import Qt, QPoint, Signal
from PySide6.QtWidgets import (
    QFrame, QGridLayout, QHBoxLayout, QLabel, QPushButton, QScrollArea,
    QVBoxLayout, QCheckBox, QWidget,
)

from .data import fmt_count, fmt_ms
from .theme import colors


class _CheckItem(QWidget):
    def __init__(self, item: dict, parent=None):
        super().__init__(parent)
        self.item = item
        lay = QHBoxLayout(self)
        lay.setContentsMargins(6, 3, 6, 3)
        lay.setSpacing(7)
        self.cb = QCheckBox()
        self.cb.setChecked(bool(item.get("checked")))
        dot = QLabel()
        dot.setFixedSize(7, 7)
        color = item.get("color") or "#86909C"
        dot.setStyleSheet(f"background-color:{color};border-radius:3px;")
        label = QLabel(str(item.get("label", "")))
        count = QLabel(str(item.get("count", "")))
        count.setStyleSheet(f"color:{colors()['muted']};font-size:11px;")
        count.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        lay.addWidget(self.cb)
        lay.addWidget(dot)
        lay.addWidget(label, 1)
        if item.get("count") is not None:
            lay.addWidget(count)

    def mousePressEvent(self, e):
        self.cb.setChecked(not self.cb.isChecked())


class _Popup(QFrame):
    def __init__(self, owner: "MultiSelectCombo"):
        super().__init__(None, Qt.WindowType.Popup)
        self.owner = owner
        self.setObjectName("msPopup")
        c = colors()
        self.setStyleSheet(
            f"#msPopup{{background:{c['surface']};border:1px solid {c['border']};border-radius:4px;}}"
            f"QPushButton{{height:24px;border:1px solid {c['border']};border-radius:3px;"
            f"background:{c['surface']};color:{c['text']};}}"
            f"QPushButton:hover{{border-color:{c['accent']};color:{c['accent']};}}"
            "QLabel{background:transparent;}"
        )
        lay = QVBoxLayout(self)
        lay.setContentsMargins(5, 5, 5, 5)
        lay.setSpacing(3)
        acts = QWidget()
        al = QHBoxLayout(acts)
        al.setContentsMargins(0, 0, 0, 0)
        al.setSpacing(8)
        all_btn, none_btn = QPushButton("全选"), QPushButton("清空")
        al.addWidget(all_btn)
        al.addWidget(none_btn)
        lay.addWidget(acts)
        hint = QLabel("选择要显示的项目")
        hint.setStyleSheet(f"color:{colors()['muted']};font-size:11px;")
        lay.addWidget(hint)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.inner = QWidget()
        self.inner_lay = QVBoxLayout(self.inner)
        self.inner_lay.setContentsMargins(0, 0, 0, 0)
        self.inner_lay.setSpacing(0)
        self.scroll.setWidget(self.inner)
        lay.addWidget(self.scroll)
        all_btn.clicked.connect(lambda: self._set_all(True))
        none_btn.clicked.connect(lambda: self._set_all(False))

    def rebuild(self, items: list[dict]):
        while self.inner_lay.count():
            w = self.inner_lay.takeAt(0).widget()
            if w:
                w.deleteLater()
        for it in items:
            row = _CheckItem(it)
            row.cb.toggled.connect(lambda checked, i=it: self._on_toggle(i, checked))
            self.inner_lay.addWidget(row)
        self.inner_lay.addStretch(1)

    def _on_toggle(self, item: dict, checked: bool):
        item["checked"] = checked
        self.owner._sync_text()
        self.owner.changed.emit()

    def _set_all(self, value: bool):
        for it in self.owner._items:
            it["checked"] = value
        for row in self.findChildren(_CheckItem):
            row.cb.blockSignals(True)
            row.cb.setChecked(value)
            row.cb.blockSignals(False)
        self.owner._sync_text()
        self.owner.changed.emit()


class MultiSelectCombo(QWidget):
    """带颜色圆点与数量的多选下拉，行为对齐原前端的 dd 组件。"""

    changed = Signal()

    def __init__(self, title: str, parent=None):
        super().__init__(parent)
        self._title = title
        self._items: list[dict] = []
        self._btn = QPushButton()
        self._btn.setMinimumWidth(138)
        self._btn.clicked.connect(self._toggle)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self._btn)
        self._popup = _Popup(self)
        self._sync_text()

    def set_items(self, items: list[dict]):
        self._items = items
        self._popup.rebuild(items)
        self._sync_text()

    def checked_values(self) -> set:
        return {i["value"] for i in self._items if i.get("checked")}

    def checked_count(self) -> int:
        return sum(1 for i in self._items if i.get("checked"))

    def _sync_text(self):
        total = len(self._items)
        n = self.checked_count()
        if total == 0:
            self._btn.setText(f"{self._title} · 无")
        elif n == total:
            self._btn.setText(f"{self._title} · 全部")
        elif n == 0:
            self._btn.setText(f"{self._title} · 未选")
        else:
            self._btn.setText(f"{self._title} · {n}/{total}")

    def _toggle(self):
        if self._popup.isVisible():
            self._popup.hide()
            return
        pos = self.mapToGlobal(QPoint(0, self.height()))
        self._popup.setGeometry(pos.x(), pos.y(), max(240, self.width()), 320)
        self._popup.show()


class HLineStatsBar(QWidget):
    """区间统计卡片：每个信号一张卡，均值/超上界/低于下界分列，避免富文本错位。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._root = QVBoxLayout(self)
        self._root.setContentsMargins(0, 0, 0, 0)
        self._root.setSpacing(4)
        self._range_label = QLabel(self)
        self._range_label.setTextFormat(Qt.TextFormat.PlainText)
        self._root.addWidget(self._range_label)
        self._cards = QWidget(self)
        self._grid = QGridLayout(self._cards)
        self._grid.setContentsMargins(0, 0, 0, 0)
        self._grid.setHorizontalSpacing(8)
        self._grid.setVerticalSpacing(6)
        self._root.addWidget(self._cards)
        self.clear_stats()

    def _clear_grid(self) -> None:
        while self._grid.count():
            item = self._grid.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()

    def clear_stats(self):
        self._clear_grid()
        self._range_label.clear()
        self.hide()

    def update_stats(self, items, upper: float, lower: float, out_view: bool):
        if not items:
            self.clear_stats()
            return
        c = colors()
        self._clear_grid()
        range_text = (
            f"上界 {fmt_ms(upper)} ms　下界 {fmt_ms(lower)} ms"
            "　（仅用于可视化区间统计，不替代参数页异常阈值）"
        )
        if out_view:
            range_text += "　线在视野外，统计仍按设定值"
        self._range_label.setText(range_text)
        self._range_label.setStyleSheet(f"color:{c['muted']};font-size:11px;")

        cols = min(4, max(1, len(items)))
        for i, it in enumerate(items):
            card = QFrame(self._cards)
            card.setObjectName("statCard")
            card.setStyleSheet(
                f"QFrame#statCard{{background:{c['card_bg']};"
                f"border:1px solid {c['border']};border-radius:6px;}}"
                "QLabel{background:transparent;}"
            )
            lay = QVBoxLayout(card)
            lay.setContentsMargins(9, 6, 9, 6)
            lay.setSpacing(3)
            top = QHBoxLayout()
            top.setSpacing(6)
            dot = QLabel(card)
            dot.setFixedSize(9, 9)
            dot.setStyleSheet(f"background:{it.color};border-radius:4px;")
            label = QLabel(it.label, card)
            label.setStyleSheet(f"color:{c['text']};font-weight:600;")
            top.addWidget(dot)
            top.addWidget(label, 1)
            lay.addLayout(top)
            metrics = QLabel(
                f"均值 {fmt_ms(it.avg)} ms　>上界 {fmt_count(it.above)}"
                f"　<下界 {fmt_count(it.below)}",
                card,
            )
            metrics.setStyleSheet(f"color:{c['muted']};font-size:11px;")
            lay.addWidget(metrics)
            self._grid.addWidget(card, i // cols, i % cols)
        for col in range(cols):
            self._grid.setColumnStretch(col, 1)
        self.show()


class TotalTimeStats(QWidget):
    """换挡总时间卡片：按换挡类型汇总「时长(ms)」，每个类型一张卡。

    卡片显示类型名、事件数、总时间、平均时长；顶部给出合计。
    与 HLineStatsBar 分开，避免把「整段时长」和「阶段耗时」混在一处统计。
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self._root = QVBoxLayout(self)
        self._root.setContentsMargins(0, 0, 0, 0)
        self._root.setSpacing(4)
        self._sum_label = QLabel(self)
        self._sum_label.setTextFormat(Qt.TextFormat.PlainText)
        self._root.addWidget(self._sum_label)
        self._cards = QWidget(self)
        self._grid = QGridLayout(self._cards)
        self._grid.setContentsMargins(0, 0, 0, 0)
        self._grid.setHorizontalSpacing(8)
        self._grid.setVerticalSpacing(6)
        self._root.addWidget(self._cards)
        self.clear_stats()

    def _clear_grid(self) -> None:
        while self._grid.count():
            item = self._grid.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()

    def clear_stats(self):
        self._clear_grid()
        self._sum_label.clear()
        self.hide()

    def update_stats(self, items, grand_total: float | None, grand_count: int,
                     has_total_column: bool):
        if not items:
            self.clear_stats()
            return
        c = colors()
        self._clear_grid()
        if has_total_column:
            self._sum_label.setText(
                f"换挡总时间合计 {fmt_ms(grand_total)} ms　·　共 {grand_count} 次换挡"
            )
            self._sum_label.setStyleSheet(f"color:{c['text']};font-size:11px;font-weight:600;")
        else:
            self._sum_label.setText(
                "换挡总时间：当前表无「时长(ms)」列，无法统计整段总时长"
            )
            self._sum_label.setStyleSheet(f"color:{c['muted']};font-size:11px;")

        cols = min(4, max(1, len(items)))
        for i, it in enumerate(items):
            card = QFrame(self._cards)
            card.setObjectName("totalTimeCard")
            card.setStyleSheet(
                f"QFrame#totalTimeCard{{background:{c['card_bg']};"
                f"border:1px solid {c['border']};border-radius:6px;}}"
                "QLabel{background:transparent;}"
            )
            lay = QVBoxLayout(card)
            lay.setContentsMargins(9, 6, 9, 6)
            lay.setSpacing(3)
            top = QHBoxLayout()
            top.setSpacing(6)
            dot = QLabel(card)
            dot.setFixedSize(9, 9)
            dot.setStyleSheet(f"background:{it.color};border-radius:4px;")
            label = QLabel(it.label, card)
            label.setStyleSheet(f"color:{c['text']};font-weight:600;")
            top.addWidget(dot)
            top.addWidget(label, 1)
            count = QLabel(f"{it.count} 次", card)
            count.setStyleSheet(f"color:{c['muted']};font-size:11px;")
            count.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            top.addWidget(count)
            lay.addLayout(top)
            total = QLabel(
                f"总时间 {fmt_ms(it.total_ms)} ms　平均 {fmt_ms(it.avg_ms)} ms",
                card,
            )
            total.setStyleSheet(f"color:{c['muted']};font-size:11px;")
            lay.addWidget(total)
            self._grid.addWidget(card, i // cols, i % cols)
        for col in range(cols):
            self._grid.setColumnStretch(col, 1)
        self.show()
