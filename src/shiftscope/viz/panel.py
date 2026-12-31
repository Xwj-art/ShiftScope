"""内嵌到 ShiftScope 的可视化面板。

数据来源有两种：
1. 当前分析结果（分析完成后自动载入，无需导出 xlsx）；
2. 外部 xlsx 的「换挡事件」工作表（手动打开）。

绘图/交互逻辑复用本包内的 data/controls/plot 模块。
"""
from __future__ import annotations

from pathlib import Path

import pandas as pd
from PySide6.QtCore import QEvent, Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from shiftscope.core import AnalysisResult, StatTable

from .controls import HLineStatsBar, MultiSelectCombo, TotalTimeStats
from .data import (
    TOTAL_COLOR,
    TOTAL_KEY,
    TOTAL_LABEL,
    Column,
    ShiftWorkbook,
    interval_stats,
    parse_sheet,
    plottable_events,
    total_time_by_type,
    visible_events,
)
from .plot import ScatterPlot
from .theme import colors


class VizPanel(QWidget):
    """⑤ 可视化：直接读当前 AnalysisResult，也支持外部 xlsx。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._result: AnalysisResult | None = None
        self._sheet_data = None
        self._prev_checked: dict[str, bool] | None = None
        self._gear_colors: dict[str, str] = {}
        self._source = "当前分析结果"
        self._threshold_note_text = (
            "上下界仅用于可视化区间统计；异常判定以「③ 参数设置」的阈值区为准。"
        )
        self._build_ui()

    #: 散点图在整页里的固定高度（卡片铺开后页面变长，由外层滚动查看）
    PLOT_HEIGHT = 400

    def _build_ui(self) -> None:
        # 整个可视化页像长页面一样上下滚动：卡片全部铺开，不再用内部滚动条
        # 把统计区压成一行/一屏；散点图保持固定高度，位于卡片下方。
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self._scroll = QScrollArea(self)
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._scroll.setStyleSheet(
            "QScrollArea{background:transparent;border:none;}"
            "QScrollArea>QWidget>QWidget{background:transparent;}"
        )
        content = QWidget()
        content.setObjectName("vizContent")
        content.setStyleSheet("QWidget#vizContent{background:transparent;}")
        self._content = content
        root = QVBoxLayout(content)
        root.setContentsMargins(8, 8, 8, 8)
        root.setSpacing(8)

        bar = QFrame(content)
        bar.setObjectName("vizBar")
        self._bar = bar
        lay = QVBoxLayout(bar)
        lay.setContentsMargins(12, 10, 12, 10)
        lay.setSpacing(8)

        # 第一行：数据源与操作。状态标签占据剩余空间并右对齐，避免与其他控件挤在一起。
        top = QHBoxLayout()
        top.setSpacing(10)
        self.btn_current = QPushButton("使用当前分析结果", bar)
        self.btn_current.clicked.connect(self._on_current)
        self.btn_xlsx = QPushButton("打开 xlsx…", bar)
        self.btn_xlsx.clicked.connect(self._on_open_xlsx)
        self.source_label = QLabel("数据源：当前分析结果", bar)
        self.reset_btn = QPushButton("重置缩放", bar)
        self.status = QLabel("悬停查看数值", bar)
        self.status.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.status.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        top.addWidget(self.btn_current)
        top.addWidget(self.btn_xlsx)
        top.addWidget(self.source_label)
        top.addStretch(1)
        top.addWidget(self.reset_btn)
        top.addWidget(self.status, 1)
        lay.addLayout(top)

        # 第二行：筛选控件与总时间选项。控件之间留出间距，下拉框不再挤在状态文字旁。
        filt = QHBoxLayout()
        filt.setSpacing(10)
        self.col_combo = MultiSelectCombo("时间列", bar)
        self.shift_combo = MultiSelectCombo("换挡类型", bar)
        self.total_chk = QCheckBox("总时间", bar)
        self.total_chk.setToolTip("整次换挡的「时长(ms)」：按类型汇总卡片，并作为独立序列画进散点图")
        filt.addWidget(self.col_combo)
        filt.addWidget(self.shift_combo)
        filt.addWidget(self.total_chk)
        filt.addStretch(1)
        lay.addLayout(filt)

        self.stats = HLineStatsBar(bar)
        lay.addWidget(self.stats)
        self.total_stats = TotalTimeStats(bar)
        lay.addWidget(self.total_stats)
        self._threshold_note = QLabel(self._threshold_note_text, bar)
        self._threshold_note.setToolTip(self._threshold_note_text)
        self.stats.setToolTip(self._threshold_note_text)
        lay.addWidget(self._threshold_note)
        root.addWidget(bar)

        self.plot = ScatterPlot(content)
        self.plot.setFixedHeight(self.PLOT_HEIGHT)
        self.plot.empty_text = "运行分析后自动显示；也可打开 xlsx"
        self.reset_btn.clicked.connect(self.plot.reset_zoom)
        self.plot.statusChanged.connect(self.status.setText)
        self.plot.hLinesChanged.connect(self._update_stats)
        self.col_combo.changed.connect(self._apply)
        self.shift_combo.changed.connect(self._apply)
        self.total_chk.toggled.connect(self._on_total_toggled)
        root.addWidget(self.plot)
        self._hint_label = QLabel(
            "点击并左右拖动竖线读数 · 拖动横线划分区间 · 滚轮以鼠标为中心缩放",
            content,
        )
        root.addWidget(self._hint_label)
        root.addStretch(1)
        self._scroll.setWidget(content)
        outer.addWidget(self._scroll)
        self._apply_theme()

    def _apply_theme(self) -> None:
        """跟随主程序浅/深色调色板，避免可视化页独立一块白底。"""
        c = colors()
        self._bar.setStyleSheet(
            f"QFrame#vizBar{{background:{c['surface']};border:1px solid {c['border']};"
            "border-radius:6px;}"
            f"QPushButton{{height:30px;padding:0 12px;border:1px solid {c['border']};"
            f"border-radius:4px;background:{c['card_bg']};color:{c['text']};}}"
            f"QPushButton:hover{{border-color:{c['accent']};color:{c['accent']};}}"
        )
        muted = f"color:{c['muted']};"
        self.source_label.setStyleSheet(muted)
        self.status.setStyleSheet(muted)
        self._threshold_note.setStyleSheet(muted + "font-size:11px;")
        self._hint_label.setStyleSheet(muted + "font-size:11px;")
        self.total_chk.setStyleSheet(f"color:{c['text']};")
        self.plot.update()
        if getattr(self, "_sheet_data", None) is not None:
            self._update_stats()
            self._update_total_stats()

    def changeEvent(self, event) -> None:  # noqa: N802
        super().changeEvent(event)
        if event.type() == QEvent.Type.PaletteChange and hasattr(self, "_bar"):
            self._apply_theme()

    # ------------------------------------------------------------ 数据源
    def set_config(self, cfg) -> None:
        """把当前参数阈值带进可视化页：上下界只统计，不替代异常判定。"""
        parts: list[str] = []
        for ch in getattr(cfg, "channels", []):
            kvs: list[str] = []
            for label, val in getattr(ch, "abnormal_thresholds_ms", {}).items():
                kvs.append(f"{label} {val:g}ms")
            for key, val in getattr(ch, "abnormal_signal_thresholds", {}).items():
                sig, _, label = str(key).partition("|")
                kvs.append(f"{sig}·{label} {val:g}ms")
            if kvs:
                parts.append(f"{ch.name}：" + "，".join(kvs))
        detail = self._threshold_note_text
        if parts:
            detail += "\n当前异常阈值：" + "；".join(parts)
        self._threshold_note.setToolTip(detail)
        self.stats.setToolTip(detail)

    def set_result(self, result: AnalysisResult | None) -> None:
        """分析完成后调用：直接把「换挡事件」表送进可视化，不经过 xlsx。"""
        self._result = result
        if result is None:
            self._clear("尚未运行分析")
            return
        table = next((t for t in result.stat_tables if t.name == "换挡事件"), None)
        if table is None:
            self._clear("结果中没有「换挡事件」表")
            return
        self._source = "当前分析结果"
        self.set_table(table)

    def set_table(self, table: StatTable) -> None:
        """用 StatTable 构建绘图模型（列/类型自动枚举）。"""
        df = pd.DataFrame(table.rows, columns=table.columns)
        self._load_sheet(parse_sheet(table.name, df, self._prev_checked))

    def load_xlsx(self, path: str | Path) -> None:
        """打开外部 xlsx 的「换挡事件」表。"""
        try:
            book = ShiftWorkbook(path)
            name = book.target_sheet
            if not name:
                raise ValueError("未找到「换挡事件」工作表")
            sd = book.sheet(name, self._prev_checked)
        except Exception as exc:
            QMessageBox.warning(self, "读取失败", f"{Path(path).name}：{exc}")
            return
        self._source = Path(path).name
        self._load_sheet(sd)

    def _on_current(self) -> None:
        self._prev_checked = None
        self.set_result(self._result)

    def _on_open_xlsx(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, "选择换挡统计 xlsx", "", "Excel 文件 (*.xlsx *.xls)"
        )
        if path:
            self._prev_checked = None
            self.load_xlsx(path)

    def _load_sheet(self, sd) -> None:
        self._sheet_data = sd
        self.source_label.setText(f"数据源：{self._source}")
        if sd.error:
            self._clear("未能读取数据")
            self.status.setText(f"读取失败：{sd.error}")
            return
        self._prev_checked = {c.key: c.checked for c in sd.columns}
        self._gear_colors = {t.value: t.color for t in sd.shift_types}
        self.shift_combo.set_items([
            {"value": t.value, "label": t.label, "color": t.color,
             "count": t.count, "checked": t.checked}
            for t in sd.shift_types
        ])
        self.col_combo.set_items([
            {"value": c.key, "label": c.label, "color": c.color, "checked": c.checked}
            for c in sd.columns
        ])
        self._apply()

    # ------------------------------------------------------------ 筛选/统计
    def _apply(self) -> None:
        if self._sheet_data is None:
            return
        sd = self._sheet_data
        cols = [c for c in sd.columns if c.key in self.col_combo.checked_values()]
        types = [t for t in sd.shift_types if t.value in self.shift_combo.checked_values()]
        total_on = self.total_chk.isChecked()
        has_total = any(e.total_ms is not None for e in sd.events)
        # 勾选「总时间」后，整次换挡「时长(ms)」作为一条独立序列进入散点图
        # 与上下界统计：不勾选任何阶段时间列也能看到总时间图。
        plot_cols = list(cols)
        if total_on and has_total:
            plot_cols.append(Column(TOTAL_KEY, TOTAL_LABEL, TOTAL_COLOR, True))
        rows = plottable_events(visible_events(sd.events, types), plot_cols)
        if not types and sd.shift_types:
            self.plot.empty_text = "未选择换挡类型 · 请在「换挡类型」下拉框中勾选"
        elif not plot_cols:
            if total_on and not has_total and sd.columns:
                self.plot.empty_text = "当前表无「时长(ms)」列，无法显示总时间 · 可勾选「时间列」"
            elif sd.columns:
                self.plot.empty_text = "未选择时间列 · 请在「时间列」下拉框中勾选（或勾选「总时间」）"
            else:
                self.plot.empty_text = "没有可显示的数据"
        else:
            self.plot.empty_text = "没有可显示的数据"
        self.plot.update_data(rows, plot_cols, types, self._gear_colors)
        self._update_stats()
        self._update_total_stats()

    def _on_total_toggled(self) -> None:
        """切换总时间：同时更新总时间图序列、统计卡片与区间统计。"""
        self._apply()

    def _update_total_stats(self) -> None:
        """按当前勾选的换挡类型汇总整次换挡的「时长(ms)」。"""
        if (self._sheet_data is None or not self.total_chk.isChecked()
                or not self._sheet_data.shift_types):
            self.total_stats.clear_stats()
            return
        sd = self._sheet_data
        types = [t for t in sd.shift_types if t.value in self.shift_combo.checked_values()]
        totals = total_time_by_type(sd.events, types)
        grand = sum(it.total_ms for it in totals if it.total_ms is not None)
        grand = grand if any(it.total_ms is not None for it in totals) else None
        grand_count = sum(it.count for it in totals)
        has_total = any(e.total_ms is not None for e in sd.events)
        self.total_stats.update_stats(totals, grand, grand_count, has_total)

    def _update_stats(self) -> None:
        if self._sheet_data is None or not self.plot.columns:
            self.stats.clear_stats()
            return
        items = interval_stats(
            self.plot.events, self.plot.columns, self.plot.upper, self.plot.lower
        )
        r = self.plot.plot_rect()
        out_view = any(
            not (r.top() - 1 <= self.plot.y_to_px(v) <= r.bottom() + 1)
            for v in (self.plot.upper, self.plot.lower)
        )
        self.stats.update_stats(items, self.plot.upper, self.plot.lower, out_view)

    def _clear(self, tip: str) -> None:
        self.plot.update_data([], [], [], {})
        self.plot.empty_text = tip
        self.stats.clear_stats()
        self.total_stats.clear_stats()
