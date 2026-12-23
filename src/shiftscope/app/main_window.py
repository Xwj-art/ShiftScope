"""主窗口（契约 §10）：打开文件 → 信号勾选/角色映射 → 参数 → 运行与预览。

模块级只依赖 core 与 PySide6；ingest / engine / report 走 workers.py 的
函数内延迟 import。任何 ShiftScopeError 一律 QMessageBox 展示，不静默崩溃。
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

from PySide6.QtCore import QStandardPaths, Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from shiftscope.core import AnalysisResult, EngineConfig, ShiftScopeError, StatTable
from shiftscope.viz import VizPanel

from .signal_picker import SignalPickerPanel
from .workers import AnalyzeWorker, ExportWorker, LoadWorker

WINDOW_TITLE = "ShiftScope 换挡统计"

# 阈值区（属性名, 中文标签, 小数位, 说明）
# 界面只显示通俗中文名；英文变量名放到 tooltip，供需要对照配置键的用户查看。
THRESHOLD_FIELDS: tuple[tuple[str, str, int, str], ...] = (
    ("event_gap_s", "事件间隔 (s)", 3, "相邻阶段段相隔多久算同一次换挡（event_gap_s）"),
    ("min_shift_ms", "最短换挡 (ms)", 1, "短于此值的换挡只提示、不丢弃（min_shift_ms）"),
    ("min_phase_ms", "最短阶段 (ms)", 1, "短于此值的阶段只提示、不丢弃（min_phase_ms）"),
    ("glitch_ms", "毛刺过滤 (ms)", 1, "短于此值的段当作毛刺丢弃（glitch_ms）"),
    ("gap_threshold_s", "采样缺口 (s)", 3, "采样间隔超此值算时间缺口（gap_threshold_s）"),
)

_DBC_SUFFIXES = (".blf", ".asc")  # 这两种格式必须选择 DBC（契约 §4）

# 阶段时长阈值（ms）：直接填「摘档/调速/进档」三个阶段，时长超过阈值即记入异常项。
PHASE_THRESHOLD_LABELS: tuple[str, ...] = ("摘档", "调速", "进档")


def _abs_path(path: str) -> str:
    """规范成绝对路径（统一分隔符）；文件列表与 Recording.file 必须用同一形式。

    QFileDialog 在 Windows 返回 ``C:/a/b.blf``，而 ingest 的 Recording.file 是
    ``os.path.abspath``（``C:\\a\\b.blf``）。若直接比较/去重，同一文件会被当成
    两个文件：文件列表 7→14，并且「已加载」永远对不上勾选路径。
    """
    return os.path.normpath(os.path.abspath(os.fspath(path)))


def _path_key(path: str) -> str:
    """路径比较键：Windows 下大小写不敏感。"""
    return os.path.normcase(_abs_path(path))


def _merge_paths(existing: list[str], new: list[str]) -> list[str]:
    """按路径键追加去重，保留已有顺序。"""
    out = list(existing)
    seen = {_path_key(p) for p in out}
    for p in new:
        key = _path_key(p)
        if key not in seen:
            seen.add(key)
            out.append(_abs_path(p))
    return out


def _fmt_cell(value) -> str:
    """StatTable 单元格渲染：None→"/"；float 最多 3 位小数去尾零。"""
    if value is None:
        return "/"
    if isinstance(value, float):
        text = f"{value:.3f}".rstrip("0").rstrip(".")
        return text if text else "0"
    return str(value)


class MainWindow(QMainWindow):
    """ShiftScope 主窗口：左侧四步流程 + 右侧内容区。"""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(WINDOW_TITLE)
        self.resize(1100, 720)

        self._paths: list[str] = []            # 文件列表中的全部文件
        self._loaded_paths: set[str] = set()   # 实际已解析进 bundle 的文件
        self._dbc_paths: list[str] = []
        self._bundle = None
        self.current_result: AnalysisResult | None = None

        self._load_worker: LoadWorker | None = None
        self._analyze_worker: AnalyzeWorker | None = None
        self._export_worker: ExportWorker | None = None

        central = QWidget(self)
        layout = QHBoxLayout(central)
        layout.setContentsMargins(4, 4, 4, 4)

        self._steps = QListWidget(central)
        self._steps.setObjectName("steps")
        self._steps.addItems([
            "① 打开数据文件", "② 信号与值标注", "③ 参数设置",
            "④ 运行与预览", "⑤ 可视化",
        ])
        self._steps.setFixedWidth(170)
        self._steps.setSpacing(0)
        self._steps.setStyleSheet(
            "QListWidget#steps { background: palette(window); color: palette(text);"
            " border: none; border-right: 1px solid palette(mid); font-size: 13px; }"
            "QListWidget#steps::item { padding: 10px 8px;"
            " border-bottom: 1px solid palette(mid); }"
            "QListWidget#steps::item:selected { background: palette(highlight);"
            " color: palette(highlighted-text); font-weight: 500; }"
            "QListWidget#steps::item:hover:!selected { background: palette(alternate-base); }"
        )
        layout.addWidget(self._steps)

        self._stack = QStackedWidget(central)
        self._stack.addWidget(self._build_page_open())
        self._stack.addWidget(self._build_page_signals())
        self._stack.addWidget(self._build_page_params())
        self._stack.addWidget(self._build_page_run())
        self._stack.addWidget(self._build_page_viz())
        layout.addWidget(self._stack, 1)

        self._steps.currentRowChanged.connect(self._stack.setCurrentIndex)
        self._steps.setCurrentRow(0)
        self.setCentralWidget(central)
        self.statusBar().showMessage("就绪")

    # ------------------------------------------------------------ ① 打开数据文件
    def _build_page_open(self) -> QWidget:
        page = QWidget(self)
        lay = QVBoxLayout(page)
        row = QHBoxLayout()
        self._btn_pick_files = QPushButton("选择数据文件（可多选）…", page)
        self._btn_pick_files.clicked.connect(self._on_pick_files)
        self._btn_pick_dbc = QPushButton("选择 DBC 文件（BLF/ASC 需要）…", page)
        self._btn_pick_dbc.clicked.connect(self._on_pick_dbc)
        self._btn_load = QPushButton("加载文件", page)
        self._btn_load.setToolTip("只加载当前勾选的文件；取消勾选的文件不会解析")
        self._btn_load.clicked.connect(self._load_checked_files)
        row.addWidget(self._btn_pick_files)
        row.addWidget(self._btn_pick_dbc)
        row.addWidget(self._btn_load)
        row.addStretch(1)
        lay.addLayout(row)
        file_row = QHBoxLayout()
        self._btn_files_all = QPushButton("全选文件", page)
        self._btn_files_all.clicked.connect(lambda: self._set_all_files_checked(True))
        self._btn_files_none = QPushButton("清空文件选择", page)
        self._btn_files_none.clicked.connect(lambda: self._set_all_files_checked(False))
        self._btn_files_remove = QPushButton("删除勾选文件", page)
        self._btn_files_remove.setToolTip("从列表中移除勾选的文件（不只是取消勾选）")
        self._btn_files_remove.clicked.connect(self._remove_checked_files)
        file_row.addWidget(QLabel("数据文件（勾选=参与加载与分析，取消勾选=排除）", page))
        file_row.addStretch(1)
        file_row.addWidget(self._btn_files_all)
        file_row.addWidget(self._btn_files_none)
        file_row.addWidget(self._btn_files_remove)
        lay.addLayout(file_row)
        self._file_list = QListWidget(page)
        self._file_list.itemChanged.connect(self._on_file_check_changed)
        lay.addWidget(self._file_list)
        self._dbc_label = QLabel("DBC：未选择", page)
        lay.addWidget(self._dbc_label)
        self._open_status = QLabel("尚未加载数据文件", page)
        lay.addWidget(self._open_status)
        self._open_progress = QProgressBar(page)
        self._open_progress.setRange(0, 100)
        self._open_progress.setValue(0)
        self._open_progress.setFormat("加载文件 %p%")
        self._open_progress.hide()
        lay.addWidget(self._open_progress)
        return page

    def _on_pick_files(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(self, "选择数据文件", "", self._file_filter())
        if not paths:
            return
        paths = list(dict.fromkeys(_abs_path(p) for p in paths))
        # 再次选择是追加：只加载本次新选的文件，不动已取消勾选的旧文件
        known = {_path_key(p) for p in self._paths}
        fresh = [p for p in paths if _path_key(p) not in known]
        if not fresh:
            self.statusBar().showMessage("所选文件已在列表中，未重复加载。")
            return
        self.open_files(fresh)

    def _on_pick_dbc(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(self, "选择 DBC 文件", "", "DBC 文件 (*.dbc)")
        if not paths:
            return
        paths = list(dict.fromkeys(_abs_path(p) for p in paths))
        self._dbc_paths = list(paths)
        self._dbc_label.setText(f"DBC：已选 {len(paths)} 个")
        # 只有当前勾选的数据文件里含需要 DBC 的格式（BLF/ASC）时才重载。
        selected = self.selected_paths()
        if any(p.lower().endswith(_DBC_SUFFIXES) for p in selected):
            self.open_files(selected, update_master=False)
        else:
            self.statusBar().showMessage(
                "DBC 已选择；当前数据文件不需要 DBC（仅 BLF/ASC 需要）"
            )

    @staticmethod
    def _file_filter() -> str:
        """文件对话框过滤器：来自 ingest.supported_extensions()（延迟 import）。"""
        try:
            from shiftscope.ingest import supported_extensions

            exts = []
            for e in supported_extensions():
                e = str(e)
                exts.append(e if e.startswith("*.") else f"*.{e.lstrip('.')}")
            return f"数据文件 ({' '.join(exts)});;所有文件 (*)"
        except Exception:
            return "所有文件 (*)"

    def _load_checked_files(self) -> None:
        """点击「加载文件」：只加载当前勾选的文件。"""
        selected = self.selected_paths()
        if not selected:
            self._show_error("未选择文件", "请至少勾选一个数据文件后再加载。")
            return
        self.open_files(selected, update_master=False)

    def _sync_file_list(self) -> None:
        """重建文件列表但保留每个文件的勾选状态。"""
        states = {
            _path_key(self._file_list.item(i).text()): self._file_list.item(i).checkState()
            for i in range(self._file_list.count())
        }
        paths = list(dict.fromkeys(_abs_path(p) for p in self._paths))
        self._paths = paths
        self._file_list.clear()
        for path in paths:
            item = QListWidgetItem(path, self._file_list)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(states.get(_path_key(path), Qt.CheckState.Checked))

    def open_files(self, paths: list[str], *, update_master: bool = True) -> None:
        """加载指定文件（后台线程调 ingest.open_many）。

        update_master=True 表示这是新选择的文件：追加到文件列表并默认勾选；
        update_master=False 表示用户点击「加载文件」：只加载当前勾选的文件。
        """
        if self._load_worker is not None and self._load_worker.isRunning():
            self._show_error("任务进行中", "正在加载文件，请稍候。")
            return
        load_paths = list(dict.fromkeys(_abs_path(p) for p in paths))
        if update_master:
            self._paths = _merge_paths(self._paths, load_paths)
        self._sync_file_list()
        if not load_paths:
            self._open_status.setText("请至少勾选一个数据文件。")
            return
        if any(p.lower().endswith(_DBC_SUFFIXES) for p in load_paths) and not self._dbc_paths:
            dbc, _ = QFileDialog.getOpenFileNames(
                self, "检测到 BLF/ASC 文件，请选择 DBC", "", "DBC 文件 (*.dbc)"
            )
            if dbc:
                self._dbc_paths = list(dbc)
                self._dbc_label.setText(f"DBC：已选 {len(dbc)} 个")
            else:
                self._show_error("缺少 DBC", "BLF/ASC 文件必须提供 DBC 文件才能解析。")
                return
        self._open_status.setText("正在加载勾选文件…（大文件请稍候，进度显示逐文件完成度）")
        self._open_progress.setValue(0)
        self._open_progress.show()
        self._load_worker = LoadWorker(load_paths, self._dbc_paths, self)
        self._load_worker.succeeded.connect(self._on_loaded)
        self._load_worker.progress.connect(self._on_load_progress)
        self._load_worker.failed.connect(self._on_load_failed)
        self._load_worker.start()

    def _on_load_progress(self, stage: str, frac: float) -> None:
        self._open_progress.setValue(int(max(0.0, min(1.0, frac)) * 100))
        self._open_status.setText(stage)

    def _on_load_failed(self, msg: str) -> None:
        self._open_progress.hide()
        self._open_status.setText("加载失败")
        self._show_error("打开文件失败", msg)

    def _on_loaded(self, bundle) -> None:
        self._open_progress.setValue(100)
        self._open_progress.hide()
        from shiftscope.core import DataBundle

        loaded = list(dict.fromkeys(_abs_path(rec.file) for rec in bundle.recordings))
        # 增量加载/重载 DBC 时不能丢掉之前已加载的文件：同路径的新 Recording 替换旧
        # 的，其余旧 Recording 保留，再把结果灌回 picker（勾选与标注会保留）。
        new_keys = {_path_key(rec.file) for rec in bundle.recordings}
        kept: list = []
        if self._bundle is not None:
            kept = [rec for rec in self._bundle.recordings
                    if _path_key(rec.file) not in new_keys]
        merged = DataBundle([*kept, *bundle.recordings])
        self.set_bundle(merged)
        names = merged.all_signal_names()
        self._loaded_paths |= set(loaded)
        if not self._paths:  # 测试/脚本直接调 set_bundle 后走 _on_loaded 的情况
            self._paths = list(loaded)
        else:
            self._paths = _merge_paths(self._paths, loaded)
        self._sync_file_list()
        selected = self.selected_paths()
        loaded_keys = {_path_key(p) for p in self._loaded_paths}
        pending = [p for p in selected if _path_key(p) not in loaded_keys]
        msg = (
            f"本次加载 {len(loaded)} 个文件，当前共 {len(merged.recordings)} 个已加载文件、"
            f"{len(names)} 个信号；"
            f"文件列表 {len(self._paths)} 个，当前勾选 {len(selected)} 个。"
            "信号标注对所有已加载文件生效，文件只在输出表「文件」列区分。"
        )
        if pending:
            msg += f" 有 {len(pending)} 个新勾选文件尚未加载，请点击「加载文件」。"
        self._open_status.setText(msg)
        self._steps.setCurrentRow(1)

    # ---- 文件级勾选（单文件/全文件取消） ----
    def _set_all_files_checked(self, checked: bool) -> None:
        state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
        for i in range(self._file_list.count()):
            self._file_list.item(i).setCheckState(state)

    def _remove_checked_files(self) -> None:
        """从列表移除勾选的文件：同步 _paths 与已加载 bundle，不只是取消勾选。"""
        removing = {
            self._file_list.item(i).text()
            for i in range(self._file_list.count())
            if self._file_list.item(i).checkState() == Qt.CheckState.Checked
        }
        if not removing:
            self.statusBar().showMessage("没有勾选的文件可删除。")
            return
        removing_keys = {_path_key(p) for p in removing}
        self._paths = [p for p in self._paths if _path_key(p) not in removing_keys]
        self._loaded_paths = {
            p for p in self._loaded_paths if _path_key(p) not in removing_keys
        }
        bundle = getattr(self, "_bundle", None)
        if bundle is not None:
            kept = [
                rec for rec in bundle.recordings
                if _path_key(rec.file) not in removing_keys
            ]
            if kept:
                from shiftscope.core import DataBundle
                self.set_bundle(DataBundle(kept))
            else:
                self._bundle = None
                self.picker.clear_bundle()
        self._sync_file_list()
        self._on_file_check_changed()
        self.statusBar().showMessage(f"已从列表删除 {len(removing)} 个文件。")

    def _on_file_check_changed(self, _item=None) -> None:
        total = self._file_list.count()
        if not total:
            self._open_status.setText("尚未加载数据文件")
            return
        selected = self.selected_paths()
        loaded_keys = {_path_key(p) for p in self._loaded_paths}
        pending = [p for p in selected if _path_key(p) not in loaded_keys]
        msg = (
            f"文件列表 {total} 个，当前勾选 {len(selected)} 个，"
            f"已加载 {len(self._loaded_paths)} 个；未勾选的文件不参与加载与分析。"
        )
        if pending:
            msg += f" 有 {len(pending)} 个新勾选文件尚未加载，请点击「加载文件」。"
        self._open_status.setText(msg)

    def selected_paths(self) -> list[str]:
        return [
            self._file_list.item(i).text()
            for i in range(self._file_list.count())
            if self._file_list.item(i).checkState() == Qt.CheckState.Checked
        ]

    def _selected_bundle(self):
        """按文件勾选过滤 bundle；所有文件共用同一份信号标注。"""
        from shiftscope.core import DataBundle

        if self._file_list.count() == 0:  # 直接 set_bundle 的调用方（测试/脚本）
            return self._bundle
        selected = set(self.selected_paths())
        selected_keys = {_path_key(p) for p in selected}
        recs = [
            r for r in self._bundle.recordings
            if _path_key(r.file) in selected_keys
        ]
        if not recs:
            raise ShiftScopeError("请至少勾选一个数据文件。")
        return DataBundle(recs)

    # ------------------------------------------------------------ ② 信号与角色映射
    def _build_page_signals(self) -> QWidget:
        page = QWidget(self)
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        cfg_row = QHBoxLayout()
        self._btn_save_cfg = QPushButton("保存配置", page)
        self._btn_save_cfg.setToolTip(
            "把当前标注/通道/阈值保存到本机应用数据目录（不会自动套用，需主动导入）"
        )
        self._btn_save_cfg.clicked.connect(self._on_save_config)
        self._btn_export_cfg = QPushButton("导出配置为文件…", page)
        self._btn_export_cfg.setToolTip("导出为 JSON 文件，便于备份或换机")
        self._btn_export_cfg.clicked.connect(self._on_export_config)
        self._btn_import_cfg = QPushButton("导入配置…", page)
        self._btn_import_cfg.setToolTip("从 JSON 文件恢复标注、通道角色和阈值")
        self._btn_import_cfg.clicked.connect(self._on_import_config)
        self._cfg_label = QLabel("配置只在主动导入时生效，不内置任何预设", page)
        cfg_row.addWidget(self._btn_save_cfg)
        cfg_row.addWidget(self._btn_export_cfg)
        cfg_row.addWidget(self._btn_import_cfg)
        cfg_row.addWidget(self._cfg_label)
        cfg_row.addStretch(1)
        lay.addLayout(cfg_row)
        self.picker = SignalPickerPanel(page)
        # 直接用 picker 内部的 QSplitter 分区（可拖动分隔条放大任一区块）。
        lay.addWidget(self.picker, 1)
        return page

    def set_bundle(self, bundle) -> None:
        """灌入 DataBundle（测试可直接调用，不经过 ingest）。"""
        self._bundle = bundle
        self.picker.set_bundle(bundle)

    # ------------------------------------------------------------ ③ 参数设置
    def _build_page_params(self) -> QWidget:
        page = QWidget(self)
        lay = QVBoxLayout(page)

        # 阶段时长阈值：直接填摘档/调速/进档三个阶段；超过阈值即计入「异常项」（0=不判定）
        ph_box = QGroupBox("阶段时长阈值 (ms)", page)
        ph_grid = QGridLayout(ph_box)
        ph_grid.setHorizontalSpacing(18)
        ph_grid.setVerticalSpacing(6)
        self._phase_spins: dict[str, QDoubleSpinBox] = {}
        for i, label in enumerate(PHASE_THRESHOLD_LABELS):
            spin = QDoubleSpinBox(ph_box)
            spin.setRange(0.0, 1e6)
            spin.setDecimals(1)
            spin.setValue(0.0)
            tip = f"{label}阶段耗时超过此值即计入「异常项」；0 表示不判定"
            spin.setToolTip(tip)
            lbl = QLabel(f"{label}阈值 (ms)", ph_box)
            lbl.setToolTip(tip)
            ph_grid.addWidget(lbl, 0, i * 2)
            ph_grid.addWidget(spin, 0, i * 2 + 1)
            self._phase_spins[label] = spin
        lay.addWidget(ph_box)

        # 通用阈值区：两列网格（3 行），减少纵向占用
        th_box = QGroupBox("阈值区", page)
        th_grid = QGridLayout(th_box)
        th_grid.setHorizontalSpacing(18)
        th_grid.setVerticalSpacing(6)
        self._spins: dict[str, QDoubleSpinBox] = {}
        for i, (attr, label, decimals, tip) in enumerate(THRESHOLD_FIELDS):
            spin = QDoubleSpinBox(th_box)
            spin.setRange(0.0, 1e6)
            spin.setDecimals(decimals)
            spin.setValue(float(getattr(EngineConfig(), attr)))
            spin.setToolTip(tip)
            lbl = QLabel(label, th_box)
            lbl.setToolTip(tip)
            row, col = divmod(i, 2)
            th_grid.addWidget(lbl, row, col * 2)
            th_grid.addWidget(spin, row, col * 2 + 1)
            self._spins[attr] = spin
        lay.addWidget(th_box)

        # 异常口径：一张 QTabWidget 切换两类规则，同一时刻只显示一张表
        ab_outer = QVBoxLayout()
        ab_outer.setContentsMargins(0, 0, 0, 0)
        tip = QLabel(
            "标记换挡过程中的问题：上方三阶段阈值对所有通道生效；"
            "下表可按信号细化（优先级更高），或给信号设数值正常范围。",
            page,
        )
        tip.setWordWrap(True)
        ab_outer.addWidget(tip)
        self._abnormal_tabs = QTabWidget(page)

        # ---- 阶段时长阈值表 ----
        tab_dur = QWidget(self._abnormal_tabs)
        dur_lay = QVBoxLayout(tab_dur)
        dur_lay.setContentsMargins(4, 4, 4, 4)
        self._abnormal_table = QTableWidget(0, 4, tab_dur)
        self._abnormal_table.setHorizontalHeaderLabels(
            ["通道", "信号", "含义", "阈值 (ms)"]
        )
        self._abnormal_table.setSelectionBehavior(
            QTableWidget.SelectionBehavior.SelectRows
        )
        self._abnormal_table.verticalHeader().setVisible(False)
        for col, width in ((0, 110), (1, 240), (2, 110)):
            self._abnormal_table.setColumnWidth(col, width)
        self._abnormal_table.horizontalHeader().setStretchLastSection(True)
        self._abnormal_table.setMinimumHeight(100)
        self._abnormal_table.setMaximumHeight(180)
        dur_lay.addWidget(self._abnormal_table)
        dur_row = QHBoxLayout()
        btn_add = QPushButton("添加", tab_dur)
        btn_add.clicked.connect(self._add_abnormal_row)
        btn_del = QPushButton("删除选中", tab_dur)
        btn_del.clicked.connect(self._on_abnormal_del)
        dur_row.addWidget(btn_add)
        dur_row.addWidget(btn_del)
        dur_row.addStretch(1)
        dur_lay.addLayout(dur_row)
        self._abnormal_tabs.addTab(tab_dur, "按信号细化阈值（可选）")

        # ---- 数值范围异常表 ----
        tab_rng = QWidget(self._abnormal_tabs)
        rng_lay = QVBoxLayout(tab_rng)
        rng_lay.setContentsMargins(4, 4, 4, 4)
        self._range_table = QTableWidget(0, 4, tab_rng)
        self._range_table.setHorizontalHeaderLabels(
            ["通道", "信号", "最小值", "最大值"]
        )
        self._range_table.setSelectionBehavior(
            QTableWidget.SelectionBehavior.SelectRows
        )
        self._range_table.verticalHeader().setVisible(False)
        for col, width in ((0, 110), (1, 240)):
            self._range_table.setColumnWidth(col, width)
        self._range_table.horizontalHeader().setStretchLastSection(True)
        self._range_table.setMinimumHeight(100)
        self._range_table.setMaximumHeight(180)
        rng_lay.addWidget(self._range_table)
        rng_row = QHBoxLayout()
        btn_range_add = QPushButton("添加", tab_rng)
        btn_range_add.clicked.connect(self._add_range_row)
        btn_range_del = QPushButton("删除选中", tab_rng)
        btn_range_del.clicked.connect(self._on_range_del)
        rng_row.addWidget(btn_range_add)
        rng_row.addWidget(btn_range_del)
        rng_row.addStretch(1)
        rng_lay.addLayout(rng_row)
        self._abnormal_tabs.addTab(tab_rng, "数值范围异常")
        ab_outer.addWidget(self._abnormal_tabs, 1)

        ab_box = QGroupBox("异常口径", page)
        ab_box.setLayout(ab_outer)
        lay.addWidget(ab_box, 1)
        lay.addStretch(1)
        return page

    def _channel_names(self) -> list[str]:
        return [ch.name for ch in self.picker.build_channels()]

    def _abnormal_row_of(self, widget) -> int:
        """从发送者反查行号：增删行后 lambda 捕获的旧行号会失效。"""
        for r in range(self._abnormal_table.rowCount()):
            for c in range(4):
                if self._abnormal_table.cellWidget(r, c) is widget:
                    return r
        return -1

    def _signals_for_channel(self, channel: str) -> list[str]:
        for ch in self.picker.build_channels():
            if ch.name == channel:
                names = [
                    ch.current_gear_signal, ch.target_gear_signal,
                    ch.state_signal, *ch.other_signals,
                ]
                return [n for n in dict.fromkeys(names) if n]
        return []

    def _fill_abnormal_signals(self, row: int) -> None:
        ch_combo = self._abnormal_table.cellWidget(row, 0)
        sig_combo = self._abnormal_table.cellWidget(row, 1)
        if ch_combo is None or sig_combo is None:
            return
        current = sig_combo.currentData()
        sig_combo.blockSignals(True)
        sig_combo.clear()
        sig_combo.addItem("（未选择）", None)
        for name in self._signals_for_channel(str(ch_combo.currentData() or "")):
            sig_combo.addItem(name, name)
        idx = sig_combo.findData(current) if current else -1
        sig_combo.setCurrentIndex(idx if idx >= 0 else 0)
        sig_combo.blockSignals(False)
        self._fill_abnormal_phases(row)

    def _fill_abnormal_phases(self, row: int) -> None:
        sig_combo = self._abnormal_table.cellWidget(row, 1)
        ph_combo = self._abnormal_table.cellWidget(row, 2)
        spin = self._abnormal_table.cellWidget(row, 3)
        if sig_combo is None or ph_combo is None:
            return
        signal = str(sig_combo.currentData() or "")
        current = ph_combo.currentData()
        continuous = bool(signal) and self.picker.is_continuous_signal(signal)
        labels = (
            [self.picker.continuous_label(signal)] if continuous
            else self.picker.signal_phase_labels(signal)
        )
        labels = [lab for lab in labels if lab]
        ph_combo.blockSignals(True)
        ph_combo.clear()
        ph_combo.addItem("（未选择）", None)
        for lab in labels:
            ph_combo.addItem(lab, lab)
        enabled = bool(signal) and bool(labels) and not continuous
        ph_combo.setEnabled(enabled)
        if continuous:
            if labels:
                ph_combo.setCurrentIndex(1)  # 连续量：展示目录里的含义，但不参与阈值
            ph_combo.setToolTip("连续量信号没有离散阶段，不能用阶段时长判异常")
        else:
            idx = ph_combo.findData(current) if current else -1
            ph_combo.setCurrentIndex(idx if idx >= 0 else 0)
            ph_combo.setToolTip("选择该信号下用户标注过的阶段含义")
        ph_combo.blockSignals(False)
        if spin is not None:
            spin.setEnabled(enabled)
            spin.setToolTip(
                "超过该时长的阶段计入异常项" if enabled
                else "连续量或未标注阶段时，阈值不适用"
            )

    def _add_abnormal_row(self) -> None:
        row = self._abnormal_table.rowCount()
        self._abnormal_table.insertRow(row)
        ch_combo = QComboBox()
        for name in (self._channel_names() or ["通道1"]):
            ch_combo.addItem(name, name)
        sig_combo = QComboBox()
        ph_combo = QComboBox()
        spin = QDoubleSpinBox()
        spin.setRange(0.0, 1e6)
        spin.setDecimals(1)
        spin.setValue(500.0)
        spin.setToolTip("超过该时长的阶段计入异常项")
        ch_combo.currentTextChanged.connect(
            lambda _text, w=ch_combo: self._fill_abnormal_signals(self._abnormal_row_of(w))
        )
        sig_combo.currentTextChanged.connect(
            lambda _text, w=sig_combo: self._fill_abnormal_phases(self._abnormal_row_of(w))
        )
        self._abnormal_table.setCellWidget(row, 0, ch_combo)
        self._abnormal_table.setCellWidget(row, 1, sig_combo)
        self._abnormal_table.setCellWidget(row, 2, ph_combo)
        self._abnormal_table.setCellWidget(row, 3, spin)
        self._fill_abnormal_signals(row)

    def _on_abnormal_del(self) -> None:
        rows = sorted({i.row() for i in self._abnormal_table.selectedIndexes()}, reverse=True)
        for r in rows:
            self._abnormal_table.removeRow(r)

    # ---- 数值范围异常表 ----
    def _range_row_of(self, widget) -> int:
        for r in range(self._range_table.rowCount()):
            for c in range(4):
                if self._range_table.cellWidget(r, c) is widget:
                    return r
        return -1

    def _fill_range_signals(self, row: int) -> None:
        ch_combo = self._range_table.cellWidget(row, 0)
        sig_combo = self._range_table.cellWidget(row, 1)
        if ch_combo is None or sig_combo is None:
            return
        current = sig_combo.currentData()
        # 优先用该通道已接线的信号；通道未接线时退回全部已加载信号，
        # 这样用户在③步也能直接给任意信号设范围异常。
        names = self._signals_for_channel(str(ch_combo.currentData() or ""))
        if not names:
            bundle = getattr(self, "_bundle", None)
            names = bundle.all_signal_names() if bundle is not None else []
        sig_combo.blockSignals(True)
        sig_combo.clear()
        sig_combo.addItem("（未选择）", None)
        for name in names:
            sig_combo.addItem(name, name)
        idx = sig_combo.findData(current) if current else -1
        sig_combo.setCurrentIndex(idx if idx >= 0 else 0)
        sig_combo.blockSignals(False)

    def _add_range_row(self) -> None:
        row = self._range_table.rowCount()
        self._range_table.insertRow(row)
        ch_combo = QComboBox()
        for name in (self._channel_names() or ["通道1"]):
            ch_combo.addItem(name, name)
        sig_combo = QComboBox()
        lo = QDoubleSpinBox(); lo.setRange(-1e9, 1e9); lo.setDecimals(3)
        hi = QDoubleSpinBox(); hi.setRange(-1e9, 1e9); hi.setDecimals(3)
        # 用 -1e9 表示「不限制」，避免引入三态控件的复杂度
        lo.setValue(-1e9); hi.setValue(1e9)
        lo.setToolTip("最小值；-1e9 表示不限制下界")
        hi.setToolTip("最大值；1e9 表示不限制上界")
        ch_combo.currentTextChanged.connect(
            lambda _t, w=ch_combo: self._fill_range_signals(self._range_row_of(w))
        )
        self._range_table.setCellWidget(row, 0, ch_combo)
        self._range_table.setCellWidget(row, 1, sig_combo)
        self._range_table.setCellWidget(row, 2, lo)
        self._range_table.setCellWidget(row, 3, hi)
        self._fill_range_signals(row)

    def _on_range_del(self) -> None:
        rows = sorted({i.row() for i in self._range_table.selectedIndexes()}, reverse=True)
        for r in rows:
            self._range_table.removeRow(r)

    # ---- 配置回读 ----
    def build_config(self) -> EngineConfig:
        """把界面状态整理成 EngineConfig（阈值/异常口径/角色映射），并 validate。"""
        cfg = EngineConfig()
        for attr, spin in self._spins.items():
            setattr(cfg, attr, float(spin.value()))
        cfg.channels = self.picker.build_channels()
        cfg.values = self.picker.build_values()
        cfg.signal_labels = self.picker.build_signal_labels()
        cfg.discrete_signals = self.picker.discrete_signals()
        # 异常阈值：通道级 + 「信号→含义」级
        ab = self._abnormal_from_table()
        ranges = self._ranges_from_table()
        for ch in cfg.channels:
            entry = ab.get(ch.name, {})
            ch.abnormal_thresholds_ms = dict(entry.get("global", {}))
            ch.abnormal_signal_thresholds = dict(entry.get("signal", {}))
            ch.abnormal_value_ranges = dict(ranges.get(ch.name, {}))
            # 上方三阶段阈值：对所有通道生效；>0 时覆盖通道级的同名阶段阈值。
            for label, spin in self._phase_spins.items():
                val = float(spin.value())
                if val > 0:
                    ch.abnormal_thresholds_ms[label] = val
        cfg.validate()  # 不合法抛 ConfigError（ShiftScopeError 子类），由调用方弹窗
        return cfg

    def _abnormal_from_table(self) -> dict[str, dict]:
        """回读「通道 → 信号 → 含义 → 阈值」，同时保留通道级键供旧配置使用。"""
        from shiftscope.core import abnormal_key

        out: dict[str, dict] = {}
        for row in range(self._abnormal_table.rowCount()):
            ch_w = self._abnormal_table.cellWidget(row, 0)
            sig_w = self._abnormal_table.cellWidget(row, 1)
            ph_w = self._abnormal_table.cellWidget(row, 2)
            spin = self._abnormal_table.cellWidget(row, 3)
            if spin is not None and not spin.isEnabled():
                continue  # 连续量信号 / 未标注阶段：该行不参与异常判定
            ch_name = str(ch_w.currentData() or "").strip() if ch_w is not None else ""
            signal = str(sig_w.currentData() or "").strip() if sig_w is not None else ""
            phase = str(ph_w.currentData() or "").strip() if ph_w is not None else ""
            if not ch_name or not signal or not phase:
                continue
            entry = out.setdefault(ch_name, {"global": {}, "signal": {}})
            val = float(spin.value()) if spin is not None else 500.0
            entry["global"][phase] = val
            entry["signal"][abnormal_key(signal, phase)] = val
        return out

    def _ranges_from_table(self) -> dict[str, dict[str, tuple[float | None, float | None]]]:
        """回读「通道 → 信号 → (最小值, 最大值)」；±1e9 表示不限制。"""
        out: dict[str, dict[str, tuple[float | None, float | None]]] = {}
        for row in range(self._range_table.rowCount()):
            ch_w = self._range_table.cellWidget(row, 0)
            sig_w = self._range_table.cellWidget(row, 1)
            lo_w = self._range_table.cellWidget(row, 2)
            hi_w = self._range_table.cellWidget(row, 3)
            ch_name = str(ch_w.currentData() or "").strip() if ch_w else ""
            signal = str(sig_w.currentData() or "").strip() if sig_w else ""
            if not ch_name or not signal:
                continue
            lo = float(lo_w.value()) if lo_w else -1e9
            hi = float(hi_w.value()) if hi_w else 1e9
            lo = None if lo <= -1e9 + 1e-6 else lo
            hi = None if hi >= 1e9 - 1e-6 else hi
            if lo is None and hi is None:
                continue
            out.setdefault(ch_name, {})[signal] = (lo, hi)
        return out

    # ---- 用户配置保存 / 导出 / 导入（不自动套用） ----
    @staticmethod
    def _config_dir() -> Path:
        loc = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppDataLocation)
        return Path(loc) if loc else Path.home() / ".shiftscope"

    def _saved_config_path(self) -> Path:
        return self._config_dir() / "last_config.json"

    @staticmethod
    def _write_config_file(path: str | Path, cfg: EngineConfig) -> None:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema": "shiftscope.config",
            "version": 1,
            "saved_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "config": cfg.to_dict(),
        }
        p.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    @staticmethod
    def _read_config_file(path: str | Path) -> EngineConfig:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("配置文件格式不正确：根节点必须是对象")
        raw = data.get("config", data)
        if not isinstance(raw, dict):
            raise ValueError("配置文件格式不正确：缺少 config 对象")
        cfg = EngineConfig.from_dict(raw)
        cfg.validate()
        return cfg

    def _on_save_config(self) -> None:
        try:
            cfg = self.build_config()
            self._write_config_file(self._saved_config_path(), cfg)
        except ShiftScopeError as exc:
            self._show_error("配置不完整", str(exc))
            return
        except OSError as exc:
            self._show_error("保存配置失败", str(exc))
            return
        path = self._saved_config_path()
        self._cfg_label.setText(f"已保存配置：{path}")
        self.statusBar().showMessage(f"配置已保存：{path}")

    def _on_export_config(self) -> None:
        path, _ = QFileDialog.getSaveFileName(
            self, "导出配置为文件", "shiftscope_config.json", "ShiftScope 配置 (*.json)"
        )
        if not path:
            return
        if not path.lower().endswith(".json"):
            path += ".json"
        try:
            cfg = self.build_config()
            self._write_config_file(path, cfg)
        except ShiftScopeError as exc:
            self._show_error("配置不完整", str(exc))
            return
        except OSError as exc:
            self._show_error("导出配置失败", str(exc))
            return
        self._cfg_label.setText(f"已导出配置：{Path(path).name}")
        self.statusBar().showMessage(f"配置已导出：{path}")

    def _on_import_config(self) -> None:
        default_dir = self._config_dir()
        start = str(default_dir) if default_dir.exists() else ""
        path, _ = QFileDialog.getOpenFileName(
            self, "导入配置", start, "ShiftScope 配置 (*.json);;所有文件 (*)"
        )
        if path:
            self.import_config_file(path)

    def import_config_file(self, path: str | Path) -> bool:
        try:
            cfg = self._read_config_file(path)
        except (OSError, ValueError, KeyError, json.JSONDecodeError, ShiftScopeError) as exc:
            self._show_error("导入配置失败", str(exc))
            return False
        self._apply_config(cfg)
        self._cfg_label.setText(f"已导入配置：{Path(path).name}")
        self.statusBar().showMessage(f"配置已导入：{path}")
        return True

    def _apply_config(self, cfg: EngineConfig) -> None:
        self.picker.apply_config(cfg)
        for attr, spin in self._spins.items():
            spin.setValue(float(getattr(cfg, attr)))
        # 回填上方三阶段阈值（旧配置里只有 abnormal_thresholds_ms 时也能显示）
        for label, spin in self._phase_spins.items():
            vals = {
                float(ch.abnormal_thresholds_ms.get(label, 0.0))
                for ch in cfg.channels
            }
            vals.discard(0.0)
            spin.blockSignals(True)
            spin.setValue(max(vals) if vals else 0.0)
            spin.blockSignals(False)
        self._load_abnormal_table(cfg)
        self.viz.set_config(cfg)

    def _load_abnormal_table(self, cfg: EngineConfig) -> None:
        self._abnormal_table.setRowCount(0)
        for ch in cfg.channels:
            for key, val in ch.abnormal_signal_thresholds.items():
                signal, sep, phase = str(key).partition("|")
                if not sep or not signal or not phase:
                    continue
                self._add_abnormal_row()
                row = self._abnormal_table.rowCount() - 1
                ch_combo = self._abnormal_table.cellWidget(row, 0)
                if ch_combo is not None:
                    idx = ch_combo.findData(ch.name)
                    if idx >= 0:
                        ch_combo.setCurrentIndex(idx)
                self._fill_abnormal_signals(row)
                sig_combo = self._abnormal_table.cellWidget(row, 1)
                if sig_combo is not None:
                    idx = sig_combo.findData(signal)
                    if idx >= 0:
                        sig_combo.setCurrentIndex(idx)
                self._fill_abnormal_phases(row)
                ph_combo = self._abnormal_table.cellWidget(row, 2)
                if ph_combo is not None:
                    idx = ph_combo.findData(phase)
                    if idx >= 0:
                        ph_combo.setCurrentIndex(idx)
                spin = self._abnormal_table.cellWidget(row, 3)
                if spin is not None:
                    spin.setValue(float(val))
        # 数值范围表
        self._range_table.setRowCount(0)
        for ch in cfg.channels:
            for sig, (lo, hi) in ch.abnormal_value_ranges.items():
                self._add_range_row()
                row = self._range_table.rowCount() - 1
                ch_combo = self._range_table.cellWidget(row, 0)
                if ch_combo is not None:
                    idx = ch_combo.findData(ch.name)
                    if idx >= 0:
                        ch_combo.setCurrentIndex(idx)
                self._fill_range_signals(row)
                sig_combo = self._range_table.cellWidget(row, 1)
                if sig_combo is not None:
                    idx = sig_combo.findData(sig)
                    if idx >= 0:
                        sig_combo.setCurrentIndex(idx)
                lo_w = self._range_table.cellWidget(row, 2)
                hi_w = self._range_table.cellWidget(row, 3)
                if lo_w is not None:
                    lo_w.setValue(-1e9 if lo is None else float(lo))
                if hi_w is not None:
                    hi_w.setValue(1e9 if hi is None else float(hi))

    # ------------------------------------------------------------ ⑤ 可视化
    def _build_page_viz(self) -> QWidget:
        page = QWidget(self)
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        self.viz = VizPanel(page)
        lay.addWidget(self.viz)
        return page

    # ------------------------------------------------------------ ④ 运行与预览
    def _build_page_run(self) -> QWidget:
        page = QWidget(self)
        lay = QVBoxLayout(page)
        row = QHBoxLayout()
        self._btn_run = QPushButton("运行分析", page)
        self._btn_run.clicked.connect(self.start_analysis)
        self._btn_export = QPushButton("导出 xlsx…", page)
        self._btn_export.setEnabled(False)
        self._btn_export.clicked.connect(self._on_export_clicked)
        self.progress = QProgressBar(page)
        self.progress.setRange(0, 100)
        self._stage_label = QLabel("未运行", page)
        self._force_run = QCheckBox("忽略标注预检，仍要运行", page)
        self._force_run.setToolTip("仅在确认未标注数据可忽略时勾选")
        self._force_run.hide()
        row.addWidget(self._btn_run)
        row.addWidget(self._btn_export)
        row.addWidget(self.progress, 1)
        row.addWidget(self._stage_label)
        row.addWidget(self._force_run)
        lay.addLayout(row)
        lay.addWidget(QLabel(
            "时间基准：起始/结束均为相对时间，以每个文件的最早采样为 0（单文件从 0 开始）；"
            "「段号」是文件内段序号，表格左侧不再重复显示行号。",
            page,
        ))
        issues_box = QGroupBox("校验问题（分析后固定显示，并随 xlsx 导出）", page)
        issues_lay = QVBoxLayout(issues_box)
        self._issues_list = QListWidget(issues_box)
        self._issues_list.setMaximumHeight(120)
        self._issues_list.addItem("尚未运行分析")
        issues_lay.addWidget(self._issues_list)
        lay.addWidget(issues_box)
        self.preview_tabs = QTabWidget(page)
        lay.addWidget(self.preview_tabs, 1)
        return page

    def start_analysis(self) -> None:
        """构建配置 → 校验 → 后台线程跑 engine.analyze。"""
        if self._bundle is None:
            self._show_error("缺少数据", "请先在「① 打开数据文件」加载数据文件。")
            return
        if self._analyze_worker is not None and self._analyze_worker.isRunning():
            self._show_error("任务进行中", "分析正在运行，请稍候。")
            return
        if self._file_list.count():
            loaded_keys = {_path_key(p) for p in self._loaded_paths}
            pending = [
                p for p in self.selected_paths()
                if _path_key(p) not in loaded_keys
            ]
            if pending:
                self._show_error(
                    "还有文件未加载",
                    f"有 {len(pending)} 个已勾选文件尚未加载，请先点击「加载文件」。",
                )
                return
        try:
            cfg = self.build_config()
            bundle = self._selected_bundle()
        except ShiftScopeError as exc:
            self._show_error("配置不合法", str(exc))
            return
        self.viz.set_config(cfg)
        preflight = self.picker.annotation_issues()
        if preflight and not self._force_run.isChecked():
            self._force_run.setVisible(True)
            self._stage_label.setText(
                "标注未完成：" + "；".join(preflight) + "（勾选「仍要运行」后重试）"
            )
            return
        self._force_run.setVisible(False)
        self._btn_run.setEnabled(False)
        self.progress.setValue(0)
        self._stage_label.setText("开始分析…")
        self._analyze_worker = AnalyzeWorker(bundle, cfg, self)
        self._analyze_worker.progress.connect(self._on_progress)
        self._analyze_worker.succeeded.connect(self._on_analyzed)
        self._analyze_worker.failed.connect(self._on_analyze_failed)
        self._analyze_worker.finished.connect(lambda: self._btn_run.setEnabled(True))
        self._analyze_worker.start()

    def _on_progress(self, stage: str, frac: float) -> None:
        self.progress.setValue(int(max(0.0, min(1.0, frac)) * 100))
        self._stage_label.setText(f"{stage}…")

    def _on_analyzed(self, result: AnalysisResult) -> None:
        self.current_result = result
        self.progress.setValue(100)
        n_err = sum(1 for i in result.issues if i.level == "ERROR")
        n_warn = sum(1 for i in result.issues if i.level == "WARN")
        self._stage_label.setText(
            f"完成：{len(result.events)} 个事件，两张表（分段统计/换挡事件），"
            f"校验 {n_err} 错 / {n_warn} 警"
        )
        if result.issues:
            head = "; ".join(f"[{i.level}] {i.message}" for i in result.issues[:5])
            self.statusBar().showMessage(f"校验提示：{head}")
        self._render_issues(result)
        self._render_result(result)
        self.viz.set_result(result)
        self._btn_export.setEnabled(True)
        self._steps.setCurrentRow(3)

    def _on_analyze_failed(self, msg: str) -> None:
        self._stage_label.setText("分析失败")
        self._show_error("分析失败", msg)

    def _render_issues(self, result: AnalysisResult) -> None:
        """把全部校验问题固定列在运行页，避免只闪烁状态栏第一行。"""
        self._issues_list.clear()
        if not result.issues:
            self._issues_list.addItem("无校验问题")
            return
        for issue in result.issues:
            context = (
                " ".join(f"{k}={v}" for k, v in issue.context.items())
                if issue.context else ""
            )
            text = f"[{issue.level}] {issue.code}：{issue.message}"
            if context:
                text += f"（{context}）"
            self._issues_list.addItem(text)

    def _render_result(self, result: AnalysisResult) -> None:
        """QTabWidget + QTableWidget 渲染 stat_tables（None→"/"）。"""
        self.preview_tabs.clear()
        for table in result.stat_tables:
            self.preview_tabs.addTab(self._render_table(table), table.name)
        if result.stat_tables:
            self.preview_tabs.setCurrentIndex(0)

    @staticmethod
    def _render_table(table: StatTable) -> QTableWidget:
        w = QTableWidget(len(table.rows), len(table.columns))
        w.setHorizontalHeaderLabels([str(c) for c in table.columns])
        w.verticalHeader().setVisible(False)  # 与「段号/序号」列作用重复，去掉左侧行号
        if table.note:
            w.setToolTip(table.note)
        for r, row in enumerate(table.rows):
            for c, value in enumerate(row):
                w.setItem(r, c, QTableWidgetItem(_fmt_cell(value)))
        w.resizeColumnsToContents()
        for c, name in enumerate(table.columns):
            min_width = 170 if name in ("文件", "信号", "状态序列", "异常项") else 0
            if min_width:
                w.setColumnWidth(c, max(w.columnWidth(c), min_width))
        return w

    # ---- 导出 ----
    def _on_export_clicked(self) -> None:
        if self.current_result is None:
            return
        path, _ = QFileDialog.getSaveFileName(
            self, "导出 xlsx", "shiftscope_result.xlsx", "Excel 文件 (*.xlsx)"
        )
        if path:
            self.export_result(path)

    def export_result(self, path: str) -> None:
        """后台线程调 report.XlsxExporter（测试可直接调用）。"""
        if self.current_result is None:
            self._show_error("没有结果", "请先运行分析，再导出。")
            return
        if self._export_worker is not None and self._export_worker.isRunning():
            self._show_error("任务进行中", "正在导出，请稍候。")
            return
        self._btn_export.setEnabled(False)
        self.statusBar().showMessage("正在导出…")
        self._export_worker = ExportWorker(self.current_result, path, self)
        self._export_worker.succeeded.connect(self._on_exported)
        self._export_worker.failed.connect(
            lambda msg: self._show_error("导出失败", msg)
        )
        self._export_worker.finished.connect(lambda: self._btn_export.setEnabled(True))
        self._export_worker.start()

    def _on_exported(self, path: str) -> None:
        self.statusBar().showMessage(f"导出完成：{path}")

    # ------------------------------------------------------------ 公共工具
    def _show_error(self, title: str, message: str) -> None:
        """任何层抛出的错误统一弹窗展示（契约 §10：不允许静默崩溃）。"""
        self.statusBar().showMessage(f"{title}：{message}")
        QMessageBox.critical(self, title, message)

    def wait_for_workers(self, timeout_ms: int = 10000) -> None:
        """等待全部后台 worker 结束并分发已排队的 Signal（主要供测试使用）。"""
        from PySide6.QtWidgets import QApplication

        deadline = time.monotonic() + timeout_ms / 1000.0
        for w in (self._load_worker, self._analyze_worker, self._export_worker):
            if w is not None and w.isRunning():
                remaining = max(1, int((deadline - time.monotonic()) * 1000))
                w.wait(remaining)
        QApplication.processEvents()
        QApplication.processEvents()
