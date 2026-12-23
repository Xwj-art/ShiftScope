"""app.signal_picker —— 信号勾选 + 值语义标注 + 通道角色映射（契约 §6/§10）。

界面分三块，块间用 QSplitter（可拖动分隔条放大任一区块），每块标题右侧 ▾/▸ 可折叠：
- ① 信号列表：可勾选、可搜索（默认正则）、右键复制信号名、全选只作用于当前筛选；
  「值类型」列是 2 选 1 下拉（连续 / 离散，默认连续）：
  · 连续：不读信号值，出现值目录只列一行填含义（分析用到时才加载）
  · 离散：才加载该信号的出现值，逐值标注语义
- ② 出现值目录：语义三档（档位/阶段/其他）+ 含义 + 档序号(下拉 -1~8) + 轴
  · 档位：只填档序号（下拉 -1~8），含义固定 /（档位名由档序号自动生成）
  · 阶段：含义从 6 项中选（降扭/摘档/调速/进档/升扭/其他）；轴受表头开关控制
  · 其他：含义自由填写
  · 连续量信号（温度等）：只一行，含义自由填写（如"温度"）
  · 真实值列：显示枚举对应的数值码（MDF3 转换表 param_val）
- ③ 通道与角色：当前档/目标档/状态信号（均单选）+ 其他信号（可多选）

同一信号的语义类型统一：改一个值 → 该信号所有值一起变。
"""

from __future__ import annotations

import re
from dataclasses import replace

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QToolButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from shiftscope.core import (
    KIND_GEAR,
    KIND_IGNORE,
    KIND_PHASE,
    KIND_UNLABELLED,
    PHASE_LABELS,
    ChannelConfig,
    DataBundle,
    Value,
    ValueDef,
    format_value,
    kind_cn,
    merge_signal_metas,
    norm_value,
    value_key,
)
from .wheel_guard import install_wheel_guard

NO_SELECTION = "（未选择）"

# 出现值目录的列索引（单一来源，避免散落的魔法数字）
(COL_SIGNAL, COL_ROLE, COL_VALUE, COL_CODE,
 COL_KIND, COL_LABEL, COL_ORDINAL, COL_AXIS) = range(8)
VALUE_COLUMNS = ["信号", "角色", "值", "真实值", "语义类型", "含义", "档序号", "轴"]

# 信号列表列：值为 2 选 1 下拉（连续 / 离散，默认连续）
TREE_CONT_COL = 5
TREE_HEADERS = ["信号名", "单位", "样本数(合计)", "时长(s)", "文件数", "值类型"]

# 语义三档（不要失败状态）
KIND_CHOICES: list[tuple[str, tuple[str, bool]]] = [
    (kind_cn(KIND_UNLABELLED), (KIND_UNLABELLED, False)),
    (kind_cn(KIND_GEAR), (KIND_GEAR, False)),
    (kind_cn(KIND_PHASE), (KIND_PHASE, False)),
    ("其他", (KIND_IGNORE, False)),
]

_ORDINAL_MIN, _ORDINAL_MAX = -1, 8
_CONTINUOUS_HINT = "（连续值）"


class _Section(QWidget):
    """可折叠区块：标题行（标题 + ▾/▸ 按钮）+ 内容区。"""

    toggled = Signal(bool)

    def __init__(self, title: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(4, 2, 4, 4)
        lay.setSpacing(2)
        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        head.setSpacing(8)
        self.title_label = QLabel(title, self)
        self.title_label.setStyleSheet("font-weight: 500; padding: 1px 2px;")
        self.title_label.setMinimumHeight(24)
        self.toggle_btn = QToolButton(self)
        self.toggle_btn.setText("▾")
        self.toggle_btn.setAutoRaise(True)
        self.toggle_btn.setFixedSize(26, 22)
        self.toggle_btn.setStyleSheet(
            "QToolButton { border: 1px solid palette(mid); border-radius: 4px; }"
        )
        self.toggle_btn.clicked.connect(self.toggle)
        head.addWidget(self.title_label)
        head.addStretch(1)
        head.addWidget(self.toggle_btn)
        lay.addLayout(head)
        self.content = QWidget(self)
        self.content_layout = QVBoxLayout(self.content)
        self.content_layout.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self.content)
        self._collapsed = False

    @property
    def header_height(self) -> int:
        return self.title_label.sizeHint().height() + 14

    def toggle(self) -> None:
        self._collapsed = not self._collapsed
        self.content.setVisible(not self._collapsed)
        self.toggle_btn.setText("▸" if self._collapsed else "▾")
        if self._collapsed:
            self._expanded_min = self.minimumHeight()
            self.setMinimumHeight(self.header_height)
            self.setMaximumHeight(self.header_height)
        else:
            self.setMinimumHeight(getattr(self, "_expanded_min", 90))
            self.setMaximumHeight(16777215)
        self.toggled.emit(self._collapsed)


class SignalPickerPanel(QWidget):
    """步骤②：勾选信号 → 逐值标注语义 → 组通道选角色。"""

    mapping_changed = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        install_wheel_guard()
        self._channels: list[ChannelConfig] = []
        self._combos: dict[tuple[str, str], QComboBox] = {}
        self._state_combos: dict[str, QComboBox] = {}
        self._other_lists: dict[str, QListWidget] = {}
        self._name_edits: dict[str, QLineEdit] = {}
        self._annotations: dict[tuple[str, tuple[str, Value]], dict] = {}
        self._discrete: set[str] = set()  # 用户声明为「离散」的信号（默认全部连续）
        self._axis_enabled = False  # 轴列表头下拉：无 / 有（2轴/4轴）
        self._bundle: DataBundle | None = None
        self._merged_metas: dict = {}
        self._updating = False
        self._in_values_rebuild = False

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        self._split = QSplitter(Qt.Orientation.Vertical, self)
        self._split.setHandleWidth(6)
        self._split.setChildrenCollapsible(False)
        self._split.setStyleSheet(
            "QSplitter::handle { background: palette(mid); }"
            "QSplitter::handle:hover { background: palette(highlight); }"
        )
        # stretch=1：让分隔条始终占满信号页，折叠后标题条贴顶而不是被布局居中。
        root.addWidget(self._split, 1)

        # ============ ① 信号列表 ============
        self._top_sec = _Section("信号列表", self)
        top_l = self._top_sec.content_layout
        row = QHBoxLayout()
        self.btn_all = QPushButton("全选(当前筛选)", self._top_sec.content)
        self.btn_none = QPushButton("全不选(当前筛选)", self._top_sec.content)
        self.btn_all.setToolTip("只勾选当前搜索可见的信号")
        self.btn_none.setToolTip("只取消勾选当前搜索可见的信号")
        self.btn_all.clicked.connect(lambda: self.set_all_checked(True))
        self.btn_none.clicked.connect(lambda: self.set_all_checked(False))
        row.addWidget(self.btn_all)
        row.addWidget(self.btn_none)
        row.addStretch(1)
        row.addWidget(QLabel("勾选后，下方列出该信号出现过的值", self._top_sec.content))
        top_l.addLayout(row)

        search_row = QHBoxLayout()
        self.chk_regex = QCheckBox("正则", self._top_sec.content)
        self.chk_regex.setToolTip(
            "勾选：按正则搜索（如 ETC2.*Gear）；非法正则时自动按 *targetG* 通配兜底\n"
            "取消勾选：按普通字面量搜索"
        )
        self.chk_regex.setChecked(True)
        self.chk_case = QCheckBox("区分大小写", self._top_sec.content)
        self.chk_case.setChecked(False)
        self.search_edit = QLineEdit(self._top_sec.content)
        self.search_edit.textChanged.connect(self._apply_tree_filter)
        self.chk_regex.stateChanged.connect(self._on_search_mode_changed)
        self.chk_case.stateChanged.connect(self._on_search_mode_changed)
        self._update_search_placeholder()
        search_row.addWidget(QLabel("查找", self._top_sec.content))
        search_row.addWidget(self.search_edit, 1)
        search_row.addWidget(self.chk_regex)
        search_row.addWidget(self.chk_case)
        top_l.addLayout(search_row)

        self.tree = QTreeWidget(self._top_sec.content)
        # 所有文件共用一套 DBC/标注：信号只列一次（多文件合并样本数/时长）
        self.tree.setColumnCount(len(TREE_HEADERS))
        self.tree.setHeaderLabels(TREE_HEADERS)
        self.tree.headerItem().setToolTip(
            TREE_CONT_COL,
            "默认「连续」：不加载信号值，下方只列一行填含义；\n"
            "改成「离散」才加载出现过的值，并逐值填含义。",
        )
        self.tree.setAlternatingRowColors(True)
        self.tree.itemChanged.connect(self._on_item_changed)
        self.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._on_tree_context_menu)
        top_l.addWidget(self.tree)
        self._split.addWidget(self._top_sec)

        # ============ ② 出现值目录 ============
        self._mid_sec = _Section("出现值目录", self)
        mid_l = self._mid_sec.content_layout
        head = QHBoxLayout()
        head.addWidget(QLabel("改一个值的语义类型，同信号所有值统一", self._mid_sec.content))
        head.addStretch(1)
        mid_l.addLayout(head)
        self.values_table = QTableWidget(0, len(VALUE_COLUMNS), self._mid_sec.content)
        self.values_table.setHorizontalHeaderLabels(VALUE_COLUMNS)
        self.values_table.horizontalHeaderItem(COL_CODE).setToolTip(
            "MDF3 枚举在这里显示真实数值码；CSV 字符串枚举没有码表时显示字符串本身。"
        )
        self.values_table.setAlternatingRowColors(True)
        self.values_table.itemChanged.connect(self._on_value_item_changed)
        self.values_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.values_table.verticalHeader().setVisible(False)
        self.values_table.horizontalHeader().setSectionResizeMode(
            QHeaderView.ResizeMode.Interactive
        )
        for col, width in (
            (COL_SIGNAL, 220), (COL_ROLE, 62), (COL_VALUE, 170), (COL_CODE, 76),
            (COL_KIND, 92), (COL_LABEL, 110), (COL_ORDINAL, 82), (COL_AXIS, 96),
        ):
            self.values_table.setColumnWidth(col, width)
        self.values_table.horizontalHeader().setStretchLastSection(True)
        self.values_table.horizontalHeader().setStyleSheet(
            "QHeaderView::section { font-weight: 500; padding: 4px 6px; }"
        )
        # 轴列表头文字清空，用下拉框覆盖（见 _position_axis_header_combo）
        self.values_table.horizontalHeaderItem(COL_AXIS).setText("")
        mid_l.addWidget(self.values_table)

        self.axis_header_combo = QComboBox(self.values_table.horizontalHeader())
        self.axis_header_combo.addItem("轴：无", False)
        self.axis_header_combo.addItem("轴：有", True)
        self.axis_header_combo.setToolTip(
            "选「无」：轴列全填 /；选「有」：每行可选 2轴 / 4轴"
        )
        self.axis_header_combo.currentIndexChanged.connect(self._on_axis_header_changed)
        self.values_table.horizontalHeader().sectionResized.connect(
            lambda *_: self._position_axis_header_combo()
        )
        self._split.addWidget(self._mid_sec)

        # ============ ③ 通道与角色 ============
        self._bot_sec = _Section("通道与角色（一个通道=一套机构，如中桥/后桥）", self)
        bot_l = self._bot_sec.content_layout
        brow = QHBoxLayout()
        btn_add = QPushButton("添加通道", self._bot_sec.content)
        btn_add.clicked.connect(lambda: self.add_channel())
        brow.addStretch(1)
        brow.addWidget(btn_add)
        bot_l.addLayout(brow)
        self._map_scroll = QScrollArea(self._bot_sec.content)
        self._map_scroll.setWidgetResizable(True)
        self._map_scroll.setMinimumHeight(90)
        self._map_container = QWidget()
        self._map_layout = QVBoxLayout(self._map_container)
        self._map_layout.addStretch(1)
        self._map_scroll.setWidget(self._map_container)
        bot_l.addWidget(self._map_scroll)
        self._split.addWidget(self._bot_sec)

        self._top_sec.setMinimumHeight(90)
        self._mid_sec.setMinimumHeight(90)
        self._bot_sec.setMinimumHeight(80)
        self._split.setStretchFactor(0, 2)
        self._split.setStretchFactor(1, 3)
        self._split.setStretchFactor(2, 2)
        for sec in (self._top_sec, self._mid_sec, self._bot_sec):
            sec.toggled.connect(lambda: QTimer.singleShot(0, self._reflow_splitter))

        # 默认建一个通道（无需预设也能直接配置）
        self.set_channels([])

    # ------------------------------------------------------------ 折叠布局
    def _reflow_splitter(self, *_args) -> None:
        """折叠区块只占标题条高度；展开区块保留原高度或最小高度。

        QSplitter 默认会把折叠省出的空白继续分给各窗格，导致三个标题条
        漂在页面中间。这里显式重算每格尺寸，让标题条贴顶紧凑排列。
        """
        sections = (self._top_sec, self._mid_sec, self._bot_sec)
        current = self._split.sizes()
        fallback = (160, 220, 120)
        sizes = []
        for i, sec in enumerate(sections):
            if sec._collapsed:
                sizes.append(sec.header_height)
            else:
                sizes.append(max(current[i] if i < len(current) else 0,
                                 sec.minimumHeight(), fallback[i]))
        # QSplitter 会继承子窗格的最大高度：全折叠时把分隔条本身也收起来，
        # 只留标题条总高；否则会把标题条均摊到页面中部。有展开区块时放开。
        if all(sec._collapsed for sec in sections):
            self._split.setMaximumHeight(
                sum(sizes) + self._split.handleWidth() * (len(sections) - 1)
            )
            self.layout().setAlignment(self._split, Qt.AlignmentFlag.AlignTop)
        else:
            self._split.setMaximumHeight(16777215)
            self.layout().setAlignment(self._split, Qt.AlignmentFlag(0))
        self._split.setSizes(sizes)

    # ------------------------------------------------------------ 定位
    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._position_axis_header_combo()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._position_axis_header_combo()

    def _position_axis_header_combo(self) -> None:
        hh = self.values_table.horizontalHeader()
        if hh.count() <= COL_AXIS:
            return
        x = hh.sectionPosition(COL_AXIS)
        w = hh.sectionSize(COL_AXIS)
        if w <= 0:
            return
        self.axis_header_combo.setGeometry(x + 1, 1, max(56, w - 2), hh.height() - 2)
        self.axis_header_combo.show()

    # ---------------------------------------------------------------- 信号树
    def set_bundle(self, bundle: DataBundle) -> None:
        """载入全部文件的信号并集；同名信号只出现一次，标注对全部文件生效。"""
        previously_checked = set(self.checked_names())
        previously_checked |= {sig for sig, _k in self._annotations}
        self._bundle = bundle
        self._updating = True
        try:
            self.tree.clear()
            metas = merge_signal_metas(bundle.recordings)
            self._merged_metas = metas
            file_counts: dict[str, int] = {}
            for rec in bundle.recordings:
                for meta in rec.catalog:
                    file_counts[meta.name] = file_counts.get(meta.name, 0) + 1
            for name, meta in metas.items():
                duration = max(0.0, float(meta.t_max) - float(meta.t_min))
                child = QTreeWidgetItem([
                    name, meta.unit, str(meta.sample_count),
                    f"{duration:.3f}", str(file_counts.get(name, 1)),
                ])
                child.setFlags(child.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                child.setCheckState(
                    0,
                    Qt.CheckState.Checked if name in previously_checked
                    else Qt.CheckState.Unchecked,
                )
                child.setData(0, Qt.ItemDataRole.UserRole, name)
                self.tree.addTopLevelItem(child)
                self.tree.setItemWidget(
                    child, TREE_CONT_COL, self._make_continuity_combo(name)
                )
            for col, width in ((0, 360), (1, 70), (2, 100), (3, 80), (4, 70), (5, 92)):
                self.tree.setColumnWidth(col, width)
        finally:
            self._updating = False
        self._apply_tree_filter()
        if previously_checked:
            self._load_signal_values(previously_checked)
        self._rebuild_values_table()
        self._refresh_combo_items()

    def clear_bundle(self) -> None:
        """清空当前数据（删除全部文件后）：只重置数据相关区域，保留用户标注。"""
        self._bundle = None
        self._merged_metas = {}
        self._updating = True
        try:
            self.tree.clear()
            self.values_table.setRowCount(0)
        finally:
            self._updating = False
        self._refresh_combo_items()

    def _make_continuity_combo(self, name: str) -> QComboBox:
        """信号列表的「值类型」下拉：连续（默认）/ 离散，2 选 1。"""
        combo = QComboBox()
        combo.addItem("连续", False)
        combo.addItem("离散", True)
        combo.setCurrentIndex(1 if name in self._discrete else 0)
        combo.setToolTip(
            "连续（默认）：不加载信号值，下方只列一行填含义；\n"
            "离散：加载出现过的值并逐值填含义。"
        )
        combo.currentIndexChanged.connect(
            lambda _i, n=name, c=combo: self._on_continuity_changed(
                n, bool(c.currentData())
            )
        )
        return combo

    # ------------------------------------------------------------ 信号名搜索
    def _update_search_placeholder(self) -> None:
        """提示文字跟「正则」开关一致，避免 `*targetG*` 与正则语义打架。"""
        if self.chk_regex.isChecked():
            self.search_edit.setPlaceholderText(
                "搜索信号名…（正则，如 ETC2.*Gear；忽略大小写）"
            )
        else:
            self.search_edit.setPlaceholderText(
                "搜索信号名…（字面量搜索；忽略大小写）"
            )

    def _on_search_mode_changed(self) -> None:
        self._update_search_placeholder()
        self._apply_tree_filter()

    def _apply_tree_filter(self) -> None:
        text = self.search_edit.text()
        flags = 0 if self.chk_case.isChecked() else re.IGNORECASE
        regex = None
        if text:
            if self.chk_regex.isChecked():
                try:
                    regex = re.compile(text, flags)
                except re.error:
                    glob = re.escape(text).replace(r"\*", ".*").replace(r"\?", ".")
                    try:
                        regex = re.compile(glob, flags)
                    except re.error:
                        regex = re.compile(re.escape(text), flags)
            else:
                regex = re.compile(re.escape(text), flags)

        for i in range(self.tree.topLevelItemCount()):
            item = self.tree.topLevelItem(i)
            item.setHidden(not (regex is None or bool(regex.search(item.text(0)))))

    def _visible_signal_items(self) -> list[QTreeWidgetItem]:
        return [
            self.tree.topLevelItem(i)
            for i in range(self.tree.topLevelItemCount())
            if not self.tree.topLevelItem(i).isHidden()
        ]

    def checked_names(self) -> list[str]:
        return [
            self.tree.topLevelItem(i).data(0, Qt.ItemDataRole.UserRole)
            for i in range(self.tree.topLevelItemCount())
            if self.tree.topLevelItem(i).checkState(0) == Qt.CheckState.Checked
        ]

    def set_all_checked(self, checked: bool) -> None:
        """全选/全不选：只作用于当前搜索可见的信号，带进度条。"""
        self._read_annotations()
        items = self._visible_signal_items()
        state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
        progress = QProgressBar(self)
        progress.setRange(0, max(1, len(items)))
        progress.setValue(0)
        progress.setFormat("处理信号 %v / %m")
        progress.show()
        self._updating = True
        try:
            for i, child in enumerate(items):
                child.setCheckState(0, state)
                progress.setValue(i + 1)
                if (i + 1) % 20 == 0:
                    QApplication.processEvents()
        finally:
            self._updating = False
            progress.hide()
            progress.deleteLater()
        if checked:
            self._load_signal_values(self.checked_names())
        self._rebuild_values_table()
        self._refresh_combo_items()

    def _on_item_changed(self, item, _column) -> None:
        if self._updating or item.data(0, Qt.ItemDataRole.UserRole) is None:
            return
        name = item.data(0, Qt.ItemDataRole.UserRole)
        if item.checkState(0) == Qt.CheckState.Checked:
            self._load_signal_values({name})
        self._read_annotations()
        self._rebuild_values_table()
        self._refresh_combo_items()

    def _on_tree_context_menu(self, pos) -> None:
        item = self.tree.itemAt(pos)
        if item is None or item.data(0, Qt.ItemDataRole.UserRole) is None:
            return
        name = item.data(0, Qt.ItemDataRole.UserRole)
        menu = QMenu(self)
        act = menu.addAction("复制信号名")
        act.triggered.connect(lambda: QApplication.clipboard().setText(name))
        menu.exec(self.tree.mapToGlobal(pos))

    # ------------------------------------------------------- 出现值目录/语义标注
    def _on_continuity_changed(self, name: str, discrete: bool) -> None:
        """切换「值类型」下拉：离散才加载出现值；切回连续恢复单行。"""
        if self._updating:
            return
        self._read_annotations()
        self.values_table.setRowCount(0)  # 防止 rebuild 时从旧表回读已丢弃的标注
        if discrete:
            self._discrete.add(name)
            self._load_signal_values({name})
        else:
            self._discrete.discard(name)
            hint_key = (name, value_key(_CONTINUOUS_HINT))
            self._annotations = {
                k: v for k, v in self._annotations.items()
                if k[0] != name or k == hint_key
            }
        self._updating = True
        try:
            self._rebuild_values_table()
        finally:
            self._updating = False
        self._refresh_combo_items()

    def _load_signal_values(self, names) -> None:
        """只为「离散」信号加载出现值：按需解码该信号并回填出现值目录。

        连续信号不读值（分析真正用时由引擎按需加载）；已从目录里带出现值的
        （如 CSV 直接解析出的）也无需再读。
        """
        if self._bundle is None:
            return
        wanted = set(names) & self._discrete
        if not wanted:
            return
        from shiftscope.ingest.values import observed

        changed = False
        for rec in self._bundle.recordings:
            for meta in list(rec.catalog):
                if meta.name not in wanted or meta.observed_values:
                    continue
                try:
                    series = rec.get(meta.name)
                except Exception:
                    continue
                vals, _cont, counts = observed(series.v)
                rec.update_meta(replace(
                    meta,
                    sample_count=len(series),
                    t_min=float(series.t[0]) if len(series) else 0.0,
                    t_max=float(series.t[-1]) if len(series) else 0.0,
                    observed_values=vals,
                    value_counts=counts,
                ))
                changed = True
        if changed:
            self._merged_metas = merge_signal_metas(self._bundle.recordings)

    def _signal_meta(self, name: str):
        # 必须用跨文件合并后的目录：否则同名信号只会显示第一个文件出现过的值
        meta = self._merged_metas.get(name)
        if meta is not None:
            return meta
        if self._bundle is None:
            return None
        for rec in self._bundle.recordings:
            for meta in rec.catalog:
                if meta.name == name:
                    return meta
        return None

    def _code_of(self, signal: str, value: Value) -> str:
        """枚举文本 → 真实数值码（MDF3 转换表）；无则返回原值格式化。"""
        meta = self._signal_meta(signal)
        if meta is not None:
            k = value_key(value)
            for v, code in meta.value_codes:
                if value_key(v) == k:
                    return format_value(code)
        return format_value(value)

    def _signal_roles(self) -> dict[str, str]:
        # 以当前控件状态为准（self._channels 只是导入时的初始配置，规范化后会过期）
        roles: dict[str, set[str]] = {}
        for (ch_name, role), combo in self._combos.items():
            current = (
                combo.currentData() if combo.count()
                else combo.property("saved_value")
            )
            if current:
                label = "当前档" if role == "current_gear_signal" else "目标档"
                roles.setdefault(current, set()).add(label)
        for combo in self._state_combos.values():
            cur = combo.currentData() if combo.count() else combo.property("saved_value")
            if cur:
                roles.setdefault(cur, set()).add("状态")
        for lst in self._other_lists.values():
            for i in range(lst.count()):
                it = lst.item(i)
                if it.checkState() == Qt.CheckState.Checked:
                    roles.setdefault(it.text(), set()).add("其他")
        order = ("当前档", "目标档", "状态", "其他")
        return {
            sig: "·".join(r for r in order if r in rs) or "—"
            for sig, rs in roles.items()
        }

    def _refresh_value_roles(self) -> None:
        roles = self._signal_roles()
        for r in range(self.values_table.rowCount()):
            sig = self.values_table.item(r, COL_SIGNAL)
            role = self.values_table.item(r, COL_ROLE)
            if sig is not None and role is not None:
                role.setText(roles.get(sig.text(), "—"))

    # ------------------------------------------------ 角色互斥与连续量自动归类
    def _clear_signal_from_other_roles(
        self, channel: str, name: str, keep=None
    ) -> None:
        """同一通道内一个信号只能占一个角色：把 name 从其他角色上清掉。"""
        for role in ("current_gear_signal", "target_gear_signal"):
            combo = self._combos.get((channel, role))
            if (combo is not None and combo is not keep
                    and combo.currentData() == name):
                combo.blockSignals(True)
                combo.setCurrentIndex(0)
                combo.blockSignals(False)
        state = self._state_combos.get(channel)
        if (state is not None and state is not keep
                and state.currentData() == name):
            state.blockSignals(True)
            state.setCurrentIndex(0)
            state.blockSignals(False)
        lst = self._other_lists.get(channel)
        if lst is not None and lst is not keep:
            touched = False
            for i in range(lst.count()):
                it = lst.item(i)
                if it.text() == name and it.checkState() == Qt.CheckState.Checked:
                    if not touched:
                        lst.blockSignals(True)
                        touched = True
                    it.setCheckState(Qt.CheckState.Unchecked)
            if touched:
                lst.blockSignals(False)

    def _on_role_combo_changed(self, channel: str, role: str, combo=None) -> None:
        if self._updating:
            return
        name = combo.currentData() if combo is not None else None
        if name:
            self._clear_signal_from_other_roles(channel, name, keep=combo)
        self._refresh_value_roles()

    def _on_state_combo_changed(self, channel: str, combo=None) -> None:
        if self._updating:
            return
        name = combo.currentData() if combo is not None else None
        if name:
            self._clear_signal_from_other_roles(channel, name, keep=combo)
        self._refresh_value_roles()

    def _on_other_list_item_changed(self, channel: str, lst, item) -> None:
        if self._updating:
            return
        if item.checkState() == Qt.CheckState.Checked:
            self._clear_signal_from_other_roles(channel, item.text(), keep=lst)
        self._refresh_value_roles()

    def _normalize_role_conflicts(self) -> None:
        """导入配置/重建控件后兜底：同通道信号只保留优先级最高的一个角色
        （当前档 > 目标档 > 状态 > 其他）。"""
        for ch_name in list(self._other_lists):
            used: set[str] = set()
            for role in ("current_gear_signal", "target_gear_signal"):
                combo = self._combos.get((ch_name, role))
                if combo is None:
                    continue
                sig = combo.currentData()
                if not sig:
                    continue
                if sig in used:
                    combo.blockSignals(True)
                    combo.setCurrentIndex(0)
                    combo.blockSignals(False)
                else:
                    used.add(sig)
            state = self._state_combos.get(ch_name)
            if state is not None:
                sig = state.currentData()
                if sig:
                    if sig in used:
                        state.blockSignals(True)
                        state.setCurrentIndex(0)
                        state.blockSignals(False)
                    else:
                        used.add(sig)
            lst = self._other_lists.get(ch_name)
            if lst is not None:
                touched = False
                for i in range(lst.count()):
                    it = lst.item(i)
                    if it.checkState() == Qt.CheckState.Checked and it.text() in used:
                        if not touched:
                            lst.blockSignals(True)
                            touched = True
                        it.setCheckState(Qt.CheckState.Unchecked)
                if touched:
                    lst.blockSignals(False)

    def _auto_include_labelled_others(self) -> None:
        """填了含义的连续量信号自动归入各通道「其他信号」（不占档位/状态角色）。

        连续量信号只有一行「（连续值）」，用户填的「含义」就是它进入输出表的
        显示名。以前填了含义但忘记勾「其他信号」时，它不会出现在任何输出列
        （如电机扭矩缺少起始值/结束值两列）；这里把已填含义且未占其他角色的
        连续量信号自动勾进「其他信号」。
        """
        labels = self.build_signal_labels()
        if not labels or not self._other_lists:
            return
        changed = False
        for ch_name, lst in self._other_lists.items():
            role_sigs: set[str] = set()
            for role in ("current_gear_signal", "target_gear_signal"):
                combo = self._combos.get((ch_name, role))
                if combo is not None and combo.currentData():
                    role_sigs.add(combo.currentData())
            state = self._state_combos.get(ch_name)
            if state is not None and state.currentData():
                role_sigs.add(state.currentData())
            for sig in labels:
                if sig in role_sigs:
                    continue
                for i in range(lst.count()):
                    it = lst.item(i)
                    if it.text() != sig:
                        continue
                    if it.checkState() != Qt.CheckState.Checked:
                        lst.blockSignals(True)
                        it.setCheckState(Qt.CheckState.Checked)
                        lst.blockSignals(False)
                        changed = True
                    break
        if changed:
            self._refresh_value_roles()

    def _on_value_item_changed(self, item) -> None:
        if (self._updating or self._in_values_rebuild
                or item is None or item.column() != COL_LABEL):
            return
        if not self._values_table_row_continuous(item.row()):
            return
        sig_item = self.values_table.item(item.row(), COL_SIGNAL)
        label = item.text().strip()
        if sig_item is None or not label or label == "/":
            return
        self._auto_include_labelled_others()

    def _rebuild_values_table(self) -> None:
        self._read_annotations()
        self.values_table.setRowCount(0)
        if self._bundle is None:
            return
        checked = self.checked_names()
        roles = self._signal_roles()
        rows: list[tuple[str, Value, int]] = []
        for name in checked:
            meta = self._signal_meta(name)
            if meta is None:
                continue
            if name not in self._discrete:
                rows.append((name, None, -1))  # 连续量：只一行
                continue
            counts = {value_key(v): n for v, n in meta.value_counts}
            for v in meta.observed_values:
                nv = norm_value(v)
                rows.append((name, nv, counts.get(value_key(nv), 0)))

        progress = QProgressBar(self)
        progress.setRange(0, max(1, len(rows)))
        progress.setValue(0)
        progress.setFormat("生成目录 %v / %m")
        if len(rows) > 500:
            progress.show()

        self.values_table.setUpdatesEnabled(False)
        self.values_table.setRowCount(len(rows))
        for r, (name, value, _count) in enumerate(rows):
            sig_item = QTableWidgetItem(name)
            sig_item.setFlags(sig_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            self.values_table.setItem(r, COL_SIGNAL, sig_item)
            role_item = QTableWidgetItem(roles.get(name, "—"))
            role_item.setFlags(role_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            self.values_table.setItem(r, COL_ROLE, role_item)
            if value is None:
                hint = QTableWidgetItem(_CONTINUOUS_HINT)
                hint.setFlags(hint.flags() & ~Qt.ItemFlag.ItemIsEditable)
                self.values_table.setItem(r, COL_VALUE, hint)
                code_item = QTableWidgetItem("—")
                code_item.setFlags(code_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                self.values_table.setItem(r, COL_CODE, code_item)
            else:
                val_item = QTableWidgetItem(format_value(value))
                val_item.setFlags(val_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                val_item.setData(Qt.ItemDataRole.UserRole, value)
                self.values_table.setItem(r, COL_VALUE, val_item)
                code_item = QTableWidgetItem(self._code_of(name, value))
                code_item.setFlags(code_item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                self.values_table.setItem(r, COL_CODE, code_item)
            combo = QComboBox()
            for text, data in KIND_CHOICES:
                combo.addItem(text, data)
            combo.currentIndexChanged.connect(lambda _i, rw=r: self._on_kind_changed(rw))
            self.values_table.setCellWidget(r, COL_KIND, combo)
            for c in (COL_LABEL, COL_ORDINAL, COL_AXIS):
                self.values_table.setItem(r, c, QTableWidgetItem(""))
            if len(rows) > 500 and r % 100 == 0:
                progress.setValue(r)
                QApplication.processEvents()

        if len(rows) > 500:
            progress.setValue(len(rows))
        # 未显式 hide 的 QProgressBar 会随父窗口 show() 一起显示，遮住按钮
        progress.hide()
        progress.deleteLater()

        self._in_values_rebuild = True
        try:
            self._apply_annotations_to_table()
            self._apply_column_applicability()
        finally:
            self._in_values_rebuild = False
        self.values_table.setUpdatesEnabled(True)
        self.values_table.viewport().update()
        self._position_axis_header_combo()

    def _effective_kind(self, row: int) -> str:
        if self._values_table_row_continuous(row):
            return KIND_IGNORE
        combo = self.values_table.cellWidget(row, COL_KIND)
        data = combo.currentData() if combo is not None else None
        return data[0] if isinstance(data, tuple) and data else KIND_IGNORE

    def _values_table_row_continuous(self, row: int) -> bool:
        v = self.values_table.item(row, COL_VALUE)
        return v is not None and v.text() == _CONTINUOUS_HINT

    def _clear_cell(self, row: int, col: int, text: str) -> None:
        """清掉单元格里的控件并设为只读文本。"""
        w = self.values_table.cellWidget(row, col)
        if w is not None:
            self.values_table.removeCellWidget(row, col)
        item = self.values_table.item(row, col)
        if item is None:
            item = QTableWidgetItem()
            self.values_table.setItem(row, col, item)
        item.setText(text)
        item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)

    def _apply_column_applicability(self) -> None:
        """按语义类型设列可用性。"""
        for r in range(self.values_table.rowCount()):
            kind = self._effective_kind(r)
            continuous = self._values_table_row_continuous(r)

            # 语义类型：连续量固定为「其他」不可改
            kind_combo = self.values_table.cellWidget(r, COL_KIND)
            if continuous and kind_combo is not None:
                kind_combo.blockSignals(True)
                kind_combo.setCurrentIndex(
                    next((i for i in range(kind_combo.count())
                          if kind_combo.itemData(i) == (KIND_IGNORE, False)), 0)
                )
                kind_combo.setEnabled(False)
                kind_combo.blockSignals(False)

            # ---- 含义列 ----
            # 档位：固定 /；阶段：6 选 1 下拉；其他/连续量：自由填写
            if kind in (KIND_GEAR, KIND_UNLABELLED):
                self._clear_cell(r, COL_LABEL, "/")
            elif kind == KIND_PHASE and not continuous:
                if not isinstance(self.values_table.cellWidget(r, COL_LABEL), QComboBox):
                    combo = QComboBox()
                    for lab in PHASE_LABELS:
                        combo.addItem(lab, lab)
                    key = self._row_key(r)
                    saved = self._annotations.get(key, {}).get("label", "") if key else ""
                    idx = combo.findData(saved) if saved else -1
                    if idx < 0 and saved:
                        combo.addItem(saved, saved)
                        idx = combo.count() - 1
                    # 不替用户默认选「降扭」：未选含义就是未标注
                    combo.setCurrentIndex(idx)
                    self.values_table.setCellWidget(r, COL_LABEL, combo)
                item = self.values_table.item(r, COL_LABEL)
                if item is not None:
                    item.setText("")
            else:
                w = self.values_table.cellWidget(r, COL_LABEL)
                if isinstance(w, QComboBox):
                    self.values_table.removeCellWidget(r, COL_LABEL)
                item = self.values_table.item(r, COL_LABEL)
                if item is None:
                    item = QTableWidgetItem("")
                    self.values_table.setItem(r, COL_LABEL, item)
                item.setFlags(item.flags() | Qt.ItemFlag.ItemIsEditable)
                if item.text() == "/":
                    item.setText("")

            # ---- 档序号：仅档位 → 下拉 -1~8；否则 / ----
            if kind == KIND_GEAR and not continuous:
                self._ensure_ordinal_combo(r)
            else:
                self._clear_cell(r, COL_ORDINAL, "/")

            # ---- 轴：仅阶段 且 表头轴开关=有 → 2轴/4轴 下拉；否则 / ----
            if kind == KIND_PHASE and self._axis_enabled and not continuous:
                if not isinstance(self.values_table.cellWidget(r, COL_AXIS), QComboBox):
                    axis_item = self.values_table.item(r, COL_AXIS)
                    if axis_item is not None:
                        axis_item.setText("")  # 避免 "/" 与 combo 叠加渲染
                    combo = QComboBox()
                    combo.addItem("2轴", "2轴")
                    combo.addItem("4轴", "4轴")
                    key = self._row_key(r)
                    saved = self._annotations.get(key, {}).get("axis", "") if key else ""
                    idx = combo.findData(saved) if saved else -1
                    if idx >= 0:
                        combo.setCurrentIndex(idx)
                    self.values_table.setCellWidget(r, COL_AXIS, combo)
            else:
                self._clear_cell(r, COL_AXIS, "/")

    def _ensure_ordinal_combo(self, row: int) -> None:
        saved = None
        key = self._row_key(row)
        if key and key in self._annotations:
            v = self._annotations[key].get("ordinal")
            if isinstance(v, int) and _ORDINAL_MIN <= v <= _ORDINAL_MAX:
                saved = v
        existing = self.values_table.cellWidget(row, COL_ORDINAL)
        if isinstance(existing, QComboBox):
            if saved is not None:
                existing.blockSignals(True)
                existing.setCurrentIndex(existing.findData(saved))
                existing.blockSignals(False)
            return
        # 先清空底层 item 文本：曾为「/」时 QTableWidget 会把 item 文本与
        # cellWidget 叠加渲染，出现「/1」「/2」这种错误显示。
        item = self.values_table.item(row, COL_ORDINAL)
        if item is not None:
            item.setText("")
        combo = QComboBox()
        for n in range(_ORDINAL_MIN, _ORDINAL_MAX + 1):
            combo.addItem(str(n), n)
        combo.setCurrentIndex(combo.findData(saved if saved is not None else 0))
        self.values_table.setCellWidget(row, COL_ORDINAL, combo)

    def _on_axis_header_changed(self) -> None:
        self._read_annotations()
        self._axis_enabled = bool(self.axis_header_combo.currentData())
        self._apply_column_applicability()

    def _on_kind_changed(self, row: int) -> None:
        """改一个值的语义类型 → 同信号名所有值统一。"""
        combo = self.values_table.cellWidget(row, COL_KIND)
        data = combo.currentData() if combo is not None else None
        if not isinstance(data, tuple):
            return
        sig_item = self.values_table.item(row, COL_SIGNAL)
        if sig_item is None:
            return
        sig = sig_item.text()
        # 切换语义后旧的含义/档序号/轴一律作废，避免把旧标签带进新类型
        for key, ann in list(self._annotations.items()):
            if key[0] == sig:
                ann["label"] = ""
                ann["axis"] = ""
                ann["ordinal"] = None
        self._updating = True
        try:
            for r in range(self.values_table.rowCount()):
                it = self.values_table.item(r, COL_SIGNAL)
                if it is None or it.text() != sig:
                    continue
                other = self.values_table.cellWidget(r, COL_KIND)
                if other is None:
                    continue
                idx = next(
                    (i for i in range(other.count()) if other.itemData(i) == data), -1
                )
                if idx >= 0 and other.currentIndex() != idx:
                    other.setCurrentIndex(idx)
        finally:
            self._updating = False
        self._apply_column_applicability()

    def _read_annotations(self) -> None:
        for r in range(self.values_table.rowCount()):
            key = self._row_key(r)
            if key is None:
                continue
            combo = self.values_table.cellWidget(r, COL_KIND)
            data = combo.currentData() if combo is not None else None
            if isinstance(data, tuple) and len(data) == 2:
                kind, is_failure = data
            else:
                kind, is_failure = (data or KIND_IGNORE), False
            if kind == "idle":
                kind = KIND_IGNORE

            # 含义：阶段是下拉；其他是文本
            label_widget = self.values_table.cellWidget(r, COL_LABEL)
            if isinstance(label_widget, QComboBox):
                label = str(label_widget.currentData() or "")
            else:
                label_item = self.values_table.item(r, COL_LABEL)
                label = label_item.text().strip() if label_item else ""
                if label == "/":
                    label = ""

            ord_widget = self.values_table.cellWidget(r, COL_ORDINAL)
            if isinstance(ord_widget, QComboBox):
                ord_val = ord_widget.currentData()
            else:
                ord_item = self.values_table.item(r, COL_ORDINAL)
                txt = ord_item.text().strip() if ord_item else ""
                if txt in ("", "/"):
                    ord_val = None
                else:
                    try:
                        ord_val = int(txt)
                    except ValueError:
                        ord_val = None
            if kind == KIND_GEAR and ord_val is None:
                ord_val = 0

            axis_widget = self.values_table.cellWidget(r, COL_AXIS)
            if isinstance(axis_widget, QComboBox):
                axis = str(axis_widget.currentData() or "")
            else:
                axis_item = self.values_table.item(r, COL_AXIS)
                txt = axis_item.text().strip() if axis_item else ""
                axis = "" if txt == "/" else txt

            self._annotations[key] = {
                "kind": kind,
                "label": label,
                "ordinal": ord_val,
                "axis": axis,
                "is_failure": bool(is_failure),
            }

    def _row_key(self, row: int) -> tuple[str, tuple[str, Value]] | None:
        sig = self.values_table.item(row, COL_SIGNAL)
        val = self.values_table.item(row, COL_VALUE)
        if sig is None or val is None:
            return None
        raw = val.data(Qt.ItemDataRole.UserRole)
        if raw is None:
            txt = val.text()
            if txt == _CONTINUOUS_HINT:
                return (sig.text(), ("s", _CONTINUOUS_HINT))
            try:
                raw = float(txt)
            except ValueError:
                raw = txt
        return (sig.text(), value_key(raw))

    def _apply_annotations_to_table(self) -> None:
        for r in range(self.values_table.rowCount()):
            key = self._row_key(r)
            if key is None or key not in self._annotations:
                continue
            a = self._annotations[key]
            combo = self.values_table.cellWidget(r, COL_KIND)
            if combo is not None:
                wanted = (a["kind"], bool(a.get("is_failure", False)))
                if a["kind"] == "idle":
                    wanted = (KIND_IGNORE, False)
                idx = next(
                    (i for i in range(combo.count()) if combo.itemData(i) == wanted), -1
                )
                if idx >= 0:
                    combo.blockSignals(True)
                    combo.setCurrentIndex(idx)
                    combo.blockSignals(False)
            label_widget = self.values_table.cellWidget(r, COL_LABEL)
            if isinstance(label_widget, QComboBox):
                idx = label_widget.findData(a["label"])
                if idx < 0 and a["label"]:
                    label_widget.addItem(a["label"], a["label"])
                    idx = label_widget.count() - 1
                if idx >= 0:
                    label_widget.setCurrentIndex(idx)
            else:
                label_item = self.values_table.item(r, COL_LABEL)
                if label_item is not None:
                    label_item.setText(a["label"])

    def build_values(self) -> list[ValueDef]:
        """回读表格 → ValueDef 列表（连续量信号不产出 ValueDef）。"""
        self._read_annotations()
        out: list[ValueDef] = []
        for r in range(self.values_table.rowCount()):
            key = self._row_key(r)
            if key is None:
                continue
            a = self._annotations.get(key)
            if a is None or self._values_table_row_continuous(r):
                continue
            if a["kind"] in (KIND_UNLABELLED, KIND_IGNORE) and not a["label"]:
                continue
            if a["kind"] == KIND_PHASE and not a["label"]:
                continue
            label = a["label"]
            if a["kind"] == KIND_GEAR and not label:
                label = _auto_gear_label(a["ordinal"])
            out.append(
                ValueDef(
                    signal=key[0], value=key[1][1], kind=a["kind"], label=label,
                    ordinal=a["ordinal"], axis=a["axis"], is_failure=a["is_failure"],
                )
            )
        return out

    def annotation_issues(self) -> list[str]:
        """运行前预检：列出未标注 / 阶段未选含义的数量。"""
        self._read_annotations()
        used = {
            name
            for ch in self.build_channels()
            for name in (ch.current_gear_signal, ch.target_gear_signal,
                         ch.state_signal, *ch.other_signals)
            if name
        }
        unlabelled = sum(1 for (sig, _v), a in self._annotations.items()
                         if sig in used and a.get("kind") == KIND_UNLABELLED)
        no_phase_label = sum(1 for (sig, _v), a in self._annotations.items()
                             if sig in used and a.get("kind") == KIND_PHASE
                             and not a.get("label"))
        out: list[str] = []
        if unlabelled:
            out.append(f"{unlabelled} 个出现值仍是「未标注」，不会参与统计")
        if no_phase_label:
            out.append(f"{no_phase_label} 个阶段值还没选含义，不会参与事件判定")
        return out

    def phase_labels(self) -> list[str]:
        """出现值目录里标为「阶段」的含义（去重，按出现顺序）。"""
        self._read_annotations()
        out: list[str] = []
        for (_sig, _key), a in self._annotations.items():
            if a.get("kind") == KIND_PHASE and a.get("label"):
                if a["label"] not in out:
                    out.append(a["label"])
        return out

    def signal_phase_labels(self, signal: str) -> list[str]:
        """某信号在出现值目录里已标注的阶段含义（去重，按目录顺序）。"""
        self._read_annotations()
        out: list[str] = []
        for (sig, _key), a in self._annotations.items():
            if sig == signal and a.get("kind") == KIND_PHASE and a.get("label"):
                if a["label"] not in out:
                    out.append(a["label"])
        return out

    def is_continuous_signal(self, signal: str) -> bool:
        """信号是否按连续量处理（默认连续，用户在值类型列改成离散才为 False）。"""
        return signal not in self._discrete

    def discrete_signals(self) -> list[str]:
        """用户声明为「离散」的信号名列表（供配置保存/引擎决定输出列）。"""
        return sorted(self._discrete)

    def continuous_label(self, signal: str) -> str:
        """连续量信号在「含义」列填的文本（如 温度）；不可在下拉里改。"""
        return self.build_signal_labels().get(signal, "")

    def build_signal_labels(self) -> dict[str, str]:
        """连续量信号的含义（如 温度）：signal → label。"""
        self._read_annotations()
        out: dict[str, str] = {}
        for r in range(self.values_table.rowCount()):
            if not self._values_table_row_continuous(r):
                continue
            key = self._row_key(r)
            if key is None:
                continue
            label = self._annotations.get(key, {}).get("label", "")
            if label:
                out[key[0]] = label
        return out

    # ---------------------------------------------------------------- 通道/角色
    def set_channels(self, channels: list[ChannelConfig]) -> None:
        self._channels = list(channels)
        self._combos.clear()
        self._state_combos.clear()
        self._other_lists.clear()
        self._name_edits.clear()
        while self._map_layout.count():
            item = self._map_layout.takeAt(0)
            w = item.widget()
            if w is not None:
                w.deleteLater()
        if not self._channels:
            self._channels = [ChannelConfig("通道1")]
        for ch in self._channels:
            self._add_channel_widget(ch)
        self._map_layout.addStretch(1)
        self._refresh_combo_items()

    def apply_config(self, cfg) -> None:
        """导入用户主动选择的配置：**先清空当前全部信号信息**，再只保留配置里的内容。"""
        self._annotations = {}
        for v in cfg.values:
            self._annotations[(v.signal, value_key(v.value))] = {
                "kind": v.kind,
                "label": v.label,
                "ordinal": v.ordinal,
                "axis": v.axis,
                "is_failure": bool(v.is_failure),
            }
        for sig, label in getattr(cfg, "signal_labels", {}).items():
            self._annotations[(sig, value_key(_CONTINUOUS_HINT))] = {
                "kind": KIND_IGNORE,
                "label": label,
                "ordinal": None,
                "axis": "",
                "is_failure": False,
            }
        self._discrete = set(getattr(cfg, "discrete_signals", ()) or ())
        # 兼容旧配置：已逐值标注但未声明离散的信号按离散处理
        self._discrete.update(v.signal for v in cfg.values)
        wanted = (
            {v.signal for v in cfg.values}
            | set(getattr(cfg, "signal_labels", {}))
            | set(self._discrete)
        )
        # 通道角色引用的信号（如没标语义的连续量/其他信号）也要保留勾选
        for ch in cfg.channels:
            for sig in (
                ch.current_gear_signal, ch.target_gear_signal,
                ch.state_signal, *ch.other_signals,
            ):
                if sig:
                    wanted.add(sig)
        self._updating = True
        try:
            for i in range(self.tree.topLevelItemCount()):
                item = self.tree.topLevelItem(i)
                name = item.data(0, Qt.ItemDataRole.UserRole) or item.text(0)
                # 导入 = 完全替换：配置里没有的信号一律取消勾选（不改表里其它信号）
                item.setCheckState(
                    0, Qt.CheckState.Checked if name in wanted else Qt.CheckState.Unchecked
                )
                combo = self.tree.itemWidget(item, TREE_CONT_COL)
                if isinstance(combo, QComboBox):
                    combo.blockSignals(True)
                    combo.setCurrentIndex(1 if name in self._discrete else 0)
                    combo.blockSignals(False)
        finally:
            self._updating = False

        self._load_signal_values(wanted)
        self._axis_enabled = any(bool(v.axis) for v in cfg.values)
        idx = self.axis_header_combo.findData(self._axis_enabled)
        self.axis_header_combo.blockSignals(True)
        if idx >= 0:
            self.axis_header_combo.setCurrentIndex(idx)
        self.axis_header_combo.blockSignals(False)

        self.set_channels(cfg.channels)
        self.values_table.setRowCount(0)  # 防止 _rebuild 时读回旧表格覆盖导入值
        self._rebuild_values_table()
        self._in_values_rebuild = True
        try:
            self._apply_annotations_to_table()
            self._apply_column_applicability()
        finally:
            self._in_values_rebuild = False
        # 每通道角色互斥；连续量已填含义的自动归入「其他信号」
        self._normalize_role_conflicts()
        self._auto_include_labelled_others()
        self._refresh_value_roles()

    def add_channel(self, name: str | None = None) -> None:
        ch = ChannelConfig(name or f"通道{len(self._channels) + 1}")
        self._channels.append(ch)
        self._add_channel_widget(ch)
        self._refresh_combo_items()

    def _add_channel_widget(self, ch: ChannelConfig) -> None:
        box = QWidget(self._map_container)
        box.setStyleSheet("QGroupBox { font-weight: 500; }")
        form = QFormLayout(box)
        name_edit = QLineEdit(ch.name, box)
        self._name_edits[ch.name] = name_edit
        form.addRow("通道名", name_edit)
        name_edit.setToolTip("如：中桥 / 后桥 / TCU1。输出表会带这个名称。")
        self._add_role_combo(form, ch.name, "current_gear_signal", ch.current_gear_signal, "当前档信号")
        self._add_role_combo(form, ch.name, "target_gear_signal", ch.target_gear_signal, "目标档信号")
        # 换挡状态信号：单选下拉
        state_combo = QComboBox(box)
        state_combo.currentIndexChanged.connect(
            lambda *_, c=state_combo, name=ch.name: self._on_state_combo_changed(name, c)
        )
        self._state_combos[ch.name] = state_combo
        if ch.state_signal:
            state_combo.setProperty("saved_value", ch.state_signal)
        form.addRow("换挡状态信号（单选）", state_combo)
        # 其他信号：可多选
        lst = QListWidget(box)
        lst.setMaximumHeight(90)
        lst.setProperty("saved_values", list(ch.other_signals))
        lst.itemChanged.connect(
            lambda it, c=ch.name, w=lst: self._on_other_list_item_changed(c, w, it)
        )
        self._other_lists[ch.name] = lst
        form.addRow("其他信号（可多选，如温度/扭矩）", lst)
        btn = QPushButton("删除本通道", box)
        btn.clicked.connect(lambda: self._remove_channel(ch.name, box))
        form.addRow("", btn)
        idx = self._map_layout.count()
        if idx and not self._map_layout.itemAt(idx - 1).widget():
            self._map_layout.insertWidget(idx - 1, box)
        else:
            self._map_layout.addWidget(box)

    def _remove_channel(self, name: str, box: QWidget) -> None:
        self._channels = [c for c in self._channels if c.name != name]
        self._combos = {k: v for k, v in self._combos.items() if k[0] != name}
        self._state_combos.pop(name, None)
        self._other_lists.pop(name, None)
        self._name_edits.pop(name, None)
        box.setParent(None)
        box.deleteLater()

    def _add_role_combo(self, form, channel, role, selected, label) -> QComboBox:
        combo = QComboBox()
        combo.currentIndexChanged.connect(
            lambda *_, c=combo, ch=channel, r=role: self._on_role_combo_changed(ch, r, c)
        )
        self._combos[(channel, role)] = combo
        form.addRow(label, combo)
        if selected:
            combo.setProperty("saved_value", selected)
        return combo

    def role_combo(self, channel: str, role: str) -> QComboBox:
        return self._combos[(channel, role)]

    def state_combo(self, channel: str) -> QComboBox:
        return self._state_combos[channel]

    def other_list(self, channel: str) -> QListWidget:
        return self._other_lists[channel]

    def _refresh_combo_items(self) -> None:
        names = self.checked_names()
        for combo in self._combos.values():
            current = (
                combo.currentData() if combo.count()
                else combo.property("saved_value")
            )
            combo.blockSignals(True)
            combo.clear()
            combo.addItem(NO_SELECTION, None)
            for n in names:
                combo.addItem(n, n)
            idx = combo.findData(current) if current else -1
            combo.setCurrentIndex(idx if idx >= 0 else 0)
            combo.blockSignals(False)
        for combo in self._state_combos.values():
            current = (
                combo.currentData() if combo.count()
                else combo.property("saved_value")
            )
            combo.blockSignals(True)
            combo.clear()
            combo.addItem(NO_SELECTION, None)
            for n in names:
                combo.addItem(n, n)
            idx = combo.findData(current) if current else -1
            combo.setCurrentIndex(idx if idx >= 0 else 0)
            combo.blockSignals(False)
        for lst in self._other_lists.values():
            old = {
                lst.item(i).text()
                for i in range(lst.count())
                if lst.item(i).checkState() == Qt.CheckState.Checked
            }
            if lst.count() == 0:  # 刚由 set_channels 重建：使用配置里保存的其他信号
                old |= set(lst.property("saved_values") or [])
            lst.blockSignals(True)
            lst.clear()
            for n in names:
                it = QListWidgetItem(n)
                it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                it.setCheckState(Qt.CheckState.Checked if n in old else Qt.CheckState.Unchecked)
                lst.addItem(it)
            lst.blockSignals(False)
        self._refresh_value_roles()
        self.mapping_changed.emit()

    def build_channels(self) -> list[ChannelConfig]:
        out: list[ChannelConfig] = []
        for ch in self._channels:
            name = self._name_edits[ch.name].text().strip() if ch.name in self._name_edits else ch.name
            lst = self._other_lists.get(ch.name)
            others = [
                lst.item(i).text()
                for i in range(lst.count())
                if lst.item(i).checkState() == Qt.CheckState.Checked
            ] if lst is not None else []
            out.append(
                ChannelConfig(
                    name=name or ch.name,
                    current_gear_signal=self._combo_value(ch.name, "current_gear_signal"),
                    target_gear_signal=self._combo_value(ch.name, "target_gear_signal"),
                    state_signal=self._state_value(ch.name),
                    other_signals=others,
                )
            )
        return out

    def _combo_value(self, channel: str, role: str) -> str | None:
        combo = self._combos.get((channel, role))
        if combo is None:
            return None
        value = combo.currentData()
        return str(value) if value else None

    def _state_value(self, channel: str) -> str | None:
        combo = self._state_combos.get(channel)
        if combo is None:
            return None
        value = combo.currentData()
        return str(value) if value else None


def _auto_gear_label(ordinal: int | None) -> str:
    """档位名由档序号自动生成。"""
    if ordinal is None:
        return ""
    if ordinal < 0:
        return "倒档"
    if ordinal == 0:
        return "空档"
    return f"{ordinal}档"
