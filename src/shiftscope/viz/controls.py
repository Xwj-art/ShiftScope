"""控件层：多选下拉、上下界统计条。"""
from __future__ import annotations

from PySide6.QtCore import QSize, Qt, QPoint, QTimer, Signal
from PySide6.QtWidgets import (
    QFrame, QGridLayout, QHBoxLayout, QLabel, QLayout, QPushButton, QScrollArea, QSizePolicy,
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


class _CardGrid(QWidget):
    """多行卡片网格：卡片按可用宽度自动换行，全部铺开显示。

    整个可视化页放在纵向滚动容器里（像长页面一样上下滚动），卡片区自身
    不再设置内部滚动条、也不再固定为一行高度：列数随宽度变化，高度随
    行数增长，由外层页面统一滚动。
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.cards = self
        self.grid = QGridLayout(self)
        self.grid.setContentsMargins(0, 0, 0, 0)
        self.grid.setHorizontalSpacing(8)
        self.grid.setVerticalSpacing(8)
        self.grid.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        # 不把网格的最小宽度当作外层控件的下限：宽度变窄时卡片应重新换行
        self.grid.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
        self._items: list[QWidget] = []
        self._cols = 0
        self._relayouting = False

    def clear(self) -> None:
        for card in self._items:
            self.grid.removeWidget(card)
            card.setParent(None)
            card.deleteLater()
        self._items = []
        self._cols = 0
        if self.height() != 0:
            self.setFixedHeight(0)

    def add(self, card: QWidget) -> None:
        self._items.append(card)

    def finish(self) -> None:
        self._relayout()

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        # 宽度不设下限：窄屏时通过减少每行列数换行，而不是把整页撑宽
        return QSize(self._card_width(), self.height())

    def _card_width(self) -> int:
        widths = [c.minimumWidth() for c in self._items if c.minimumWidth() > 0]
        return max(widths) if widths else 210

    def _relayout(self) -> None:
        if self._relayouting:
            return
        self._relayouting = True
        try:
            n = len(self._items)
            vw = self.width()
            spacing = self.grid.horizontalSpacing()
            if vw > 0 and n:
                cols = max(1, (vw + spacing) // (self._card_width() + spacing))
                cols = min(cols, n)
            else:
                cols = 1
            row_h = 0
            for c in self._items:
                c.ensurePolished()
                row_h = max(row_h, c.sizeHint().height(), c.minimumSizeHint().height())
            rows = (n + cols - 1) // cols if n else 0
            v_space = self.grid.verticalSpacing()
            h = rows * row_h + max(0, rows - 1) * v_space if n else 0
            if cols != self._cols or self.grid.count() != n:
                self._cols = cols
                while self.grid.count():
                    self.grid.takeAt(0)
                for i, card in enumerate(self._items):
                    self.grid.addWidget(card, i // cols, i % cols)
                for c in range(max(cols, self.grid.columnCount())):
                    self.grid.setColumnStretch(c, 1 if c < cols else 0)
            if self.height() != h:
                self.setFixedHeight(h)
        finally:
            self._relayouting = False

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._relayout()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        QTimer.singleShot(0, self._relayout)


class HLineStatsBar(QWidget):
    """区间统计卡片：每个信号一张卡，均值/超上界/低于下界分列，避免富文本错位。

    卡片按可用宽度自动换行、全部铺开显示；整页上下滚动，不再有内部滚动条。
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self._root = QVBoxLayout(self)
        self._root.setContentsMargins(0, 0, 0, 0)
        self._root.setSpacing(4)
        self._range_label = QLabel(self)
        self._range_label.setTextFormat(Qt.TextFormat.PlainText)
        self._root.addWidget(self._range_label)
        self._strip = _CardGrid(self)
        self._root.addWidget(self._strip)
        self.clear_stats()

    def clear_stats(self):
        self._strip.clear()
        self._strip.setToolTip("")
        self._range_label.clear()
        self.hide()

    def update_stats(self, items, upper: float, lower: float, out_view: bool):
        if not items:
            self.clear_stats()
            return
        c = colors()
        self._strip.clear()
        range_text = (
            f"上界 {fmt_ms(upper)} ms　下界 {fmt_ms(lower)} ms"
            "　（仅用于可视化区间统计，不替代参数页异常阈值）"
        )
        if out_view:
            range_text += "　线在视野外，统计仍按设定值"
        self._range_label.setText(range_text)
        self._range_label.setStyleSheet(f"color:{c['muted']};font-size:11px;")

        for it in items:
            card = QFrame(self._strip.cards)
            card.setObjectName("statCard")
            card.setMinimumWidth(210)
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
            self._strip.add(card)
        self._strip.setToolTip(f"共 {len(items)} 张统计卡；卡片多行铺开显示")
        self._strip.finish()
        self.show()


class TotalTimeStats(QWidget):
    """换挡总时间卡片：按换挡类型汇总「时长(ms)」，每个类型一张卡。

    卡片显示类型名、事件数、总时间、平均时长；顶部给出合计。
    与 HLineStatsBar 分开，避免把「整段时长」和「阶段耗时」混在一处统计；
    卡片按宽度自动换行、全部铺开显示，整页上下滚动。
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self._root = QVBoxLayout(self)
        self._root.setContentsMargins(0, 0, 0, 0)
        self._root.setSpacing(4)
        self._sum_label = QLabel(self)
        self._sum_label.setTextFormat(Qt.TextFormat.PlainText)
        self._root.addWidget(self._sum_label)
        self._strip = _CardGrid(self)
        self._root.addWidget(self._strip)
        self.clear_stats()

    def clear_stats(self):
        self._strip.clear()
        self._strip.setToolTip("")
        self._sum_label.clear()
        self.hide()

    def update_stats(self, items, grand_total: float | None, grand_count: int,
                     has_total_column: bool):
        if not items:
            self.clear_stats()
            return
        c = colors()
        self._strip.clear()
        if has_total_column:
            self._sum_label.setText(
                f"换挡总时间合计 {fmt_ms(grand_total)} ms　·　共 {grand_count} 次换挡"
                f"　·　{len(items)} 种类型"
            )
            self._sum_label.setStyleSheet(f"color:{c['text']};font-size:11px;font-weight:600;")
        else:
            self._sum_label.setText(
                "换挡总时间：当前表无「时长(ms)」列，无法统计整段总时长"
            )
            self._sum_label.setStyleSheet(f"color:{c['muted']};font-size:11px;")

        for it in items:
            card = QFrame(self._strip.cards)
            card.setObjectName("totalTimeCard")
            card.setMinimumWidth(236)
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
            self._strip.add(card)
        self._strip.setToolTip(
            f"共 {len(items)} 种换挡类型；卡片多行铺开显示，随页面上下滚动"
        )
        self._strip.finish()
        self.show()
