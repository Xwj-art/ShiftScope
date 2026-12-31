"""信号曲线画布：多文件分段的「轨道卡」式波形工作台。

产品设计：
- 顶部文件段带：每个文件一枚胶囊（序号 + 文件名 + 时长），点击可一键缩放到该文件；
- 左侧轨道头：色条 + 横向信号名 + 单位/值域 + 游标时刻实时值，避免竖排小字；
- 右侧波形区：普通信号按真实采样点直接连线（与 CANoe 一致），档位/阶段信号画
  阶梯（零阶保持）；克制虚线网格、淡色文件分隔；曲线不跨文件连笔；
- 底部共享时间轴：按文件内部相对时间标注，文件名放在各自 t=0 的下方；
- 游标：悬停竖线 + 交点圆点 + 读数胶囊；点击锁定，拖动平移，滚轮缩放。

性能（一次性加载 + 交互期零重计算）：
- 数据源在加载阶段一次性压缩并预计算 2^k 步长的 min/max 包络金字塔；
- 每次 paintEvent 只按当前视口宽度任选一层金字塔，直接切片出约 1~2 点/像素的
  屏幕折线（含左右邻点，长等值段/跨边界连线不会截断），O(可见像素)、不排序、
  不随原始点数增长；
- 折线整轨单次 QPainterPath 描线（1px cosmetic 画笔）；
- 静态内容（网格/坐标轴/曲线）按状态指纹缓存成 QPixmap，悬停移动游标只重绘
  上方游标层，不重画曲线与文字。
"""
from __future__ import annotations

import math
import os
from bisect import bisect_right
from collections.abc import Iterable
from dataclasses import dataclass, field

import numpy as np
from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import (
    QColor, QFont, QFontDatabase, QFontMetrics, QPainter, QPainterPath, QPen,
    QPixmap,
)
from PySide6.QtWidgets import QToolButton, QWidget

from .theme import colors, is_dark

# 8px 栅格下的布局令牌
GRID_LEFT = 56         # 仅保留左侧纵轴刻度带（轨道头已并入左侧信号栏）
GRID_RIGHT = 18
BAND_H = 30            # 顶部文件段带高度
TOP_PAD = BAND_H + 6   # 波形区顶部留白
MIN_LANE_H = 56        # 每轨最小可读高度
LANE_GAP = 8
FOOTER_H = 58          # 底部时间轴 + 状态行
MIN_LABEL_GAP = 78.0   # pick_annotation_indices 默认间距（保留给外部调用）
MAX_LABELS_PER_LANE = 32


@dataclass(frozen=True)
class FileSpan:
    """一个文件在拼接时间轴上的区间；每个文件内部从 0 计时。"""

    name: str
    origin: float      # 该文件原始时间起点（用于换算相对时间）
    start: float       # 在拼接时间轴上的起点
    duration: float    # 文件时长（秒）

    @property
    def end(self) -> float:
        return self.start + self.duration


def build_envelope_levels(t: np.ndarray, v: np.ndarray) -> list:
    """预计算多分辨率 min/max 包络金字塔（加载阶段一次性做，不在交互期重复算）。

    levels[0] 恒为 None（原始点）；levels[k]（k>=1）把相邻 2^k 个采样并成一格，
    每格只存 (最小值时刻, 最小值, 最大值时刻, 最大值) 四条等长数组。
    非有限值不参与极值（整格皆非有限时记 +inf / -inf，渲染时丢弃）。
    层总格数约等于原始点数，渲染时按视口像素宽度选一层直接切片即可。
    """
    t = np.asarray(t, dtype=np.float64)
    v = np.asarray(v, dtype=np.float64)
    levels: list = [None]
    if t.size < 4:
        return levels
    finite = np.isfinite(v)
    cur_tmin = t.copy()
    cur_vmin = np.where(finite, v, np.inf)
    cur_tmax = t.copy()
    cur_vmax = np.where(finite, v, -np.inf)
    while cur_vmin.size > 2:
        p = cur_vmin.size
        m = p // 2
        e = slice(0, 2 * m, 2)
        o = slice(1, 2 * m, 2)
        a_min, b_min = cur_vmin[e], cur_vmin[o]
        take_a = a_min <= b_min
        n_vmin = np.where(take_a, a_min, b_min)
        n_tmin = np.where(take_a, cur_tmin[e], cur_tmin[o])
        a_max, b_max = cur_vmax[e], cur_vmax[o]
        take_a = a_max >= b_max
        n_vmax = np.where(take_a, a_max, b_max)
        n_tmax = np.where(take_a, cur_tmax[e], cur_tmax[o])
        if p & 1:
            n_vmin = np.append(n_vmin, cur_vmin[-1])
            n_tmin = np.append(n_tmin, cur_tmin[-1])
            n_vmax = np.append(n_vmax, cur_vmax[-1])
            n_tmax = np.append(n_tmax, cur_tmax[-1])
        cur_tmin, cur_vmin, cur_tmax, cur_vmax = n_tmin, n_vmin, n_tmax, n_vmax
        levels.append((cur_tmin, cur_vmin, cur_tmax, cur_vmax))
        if m <= 2:
            break
    return levels


@dataclass
class CurveSegment:
    """单文件内一条信号的采样点（t 为相对文件起点的秒数）。"""

    file_index: int
    t: np.ndarray
    v: np.ndarray
    labels: dict[int, str] = field(default_factory=dict)  # 字符串枚举：数值码 → 原文
    # 加载时预计算的多分辨率包络（build_envelope_levels）；未预计算时首次用到会补算
    levels: list | None = field(default=None, repr=False, compare=False)
    _levels_key: int = field(default=0, repr=False, compare=False)

    def ensure_levels(self) -> list:
        key = id(self.t) ^ id(self.v)
        if self.levels is None or self._levels_key != key:
            self.levels = build_envelope_levels(self.t, self.v)
            self._levels_key = key
        return self.levels


@dataclass
class CurveData:
    """一条信号在全部文件中的曲线数据。"""

    name: str
    segments: list[CurveSegment] = field(default_factory=list)
    unit: str = ""
    error: str = ""
    # True：档位/阶段等明确离散语义的信号，画阶梯（零阶保持）；False：按采样点直接连线
    step: bool = False


def active_recordings(bundle, selected_files: set[str] | None = None):
    """按文件顺序取当前参与绘制的 Recording（路径键Windows下大小写不敏感）。"""
    keys = (
        {os.path.normcase(os.path.abspath(p)) for p in selected_files}
        if selected_files is not None else None
    )
    if keys is None:
        return list(bundle.recordings)
    return [
        r for r in bundle.recordings
        if os.path.normcase(os.path.abspath(r.file)) in keys
    ]


def build_file_spans(bundle, selected_files: set[str] | None = None) -> list[FileSpan]:
    """按文件顺序计算时间跨度，使用 catalog 元数据，不需要解码任何信号。"""
    spans: list[FileSpan] = []
    cursor = 0.0
    for rec in active_recordings(bundle, selected_files):
        if rec.catalog:
            origin = min(float(m.t_min) for m in rec.catalog)
            duration = max(0.0, max(float(m.t_max) for m in rec.catalog) - origin)
        else:
            origin, duration = 0.0, 0.0
        spans.append(FileSpan(
            name=rec.file.replace("\\", "/").rsplit("/", 1)[-1],
            origin=origin,
            start=cursor,
            duration=duration,
        ))
        cursor += duration
    return spans


def _mix(a: QColor, b: QColor, ratio: float) -> QColor:
    """按比例把 a 混向 b（ratio=0 保留 a，ratio=1 变成 b）。"""
    return QColor(
        int(round(a.red() + (b.red() - a.red()) * ratio)),
        int(round(a.green() + (b.green() - a.green()) * ratio)),
        int(round(a.blue() + (b.blue() - a.blue()) * ratio)),
    )


def curve_colors(base_hex: str, bg_hex: str) -> tuple[QColor, QColor]:
    """返回 (深色曲线, 浅色坐标/标注)。深浅相对当前主题背景保持对比。"""
    base, bg = QColor(base_hex), QColor(bg_hex)
    if is_dark():
        return _mix(base, QColor("#FFFFFF"), 0.08), _mix(base, bg, 0.48)
    return _mix(base, QColor("#000000"), 0.22), _mix(base, bg, 0.55)


def inverse_bg(bg_hex: str) -> QColor:
    """与背景颜色完全相反的颜色（保留给分隔线对拍测试）。"""
    bg = QColor(bg_hex)
    return QColor(255 - bg.red(), 255 - bg.green(), 255 - bg.blue())


def canvas_palette() -> dict[str, str]:
    """曲线工作台语义色：基于主题色扩展，保证浅/深两套一致的设计层级。"""
    c = colors()
    if is_dark():
        return {
            **c,
            "canvas_bg": c["bg"],
            "gutter_bg": "#1D232C",
            "band_bg": "#202732",
            "lane_alt": "#1B212A",
            "grid": "#2E3745",
            "zero": "#4C586B",
            "border": "#343E4D",
            "text": "#E6EDF5",
            "muted": "#8B98AB",
            "accent": "#6C9BFF",
            "hover": "#A8C5FF",
            "chip": "#2A3442",
        }
    return {
        **c,
        "canvas_bg": c["bg"],
        "gutter_bg": "#F7F9FC",
        "band_bg": "#F2F5FA",
        "lane_alt": "#FAFBFD",
        "grid": "#E8EDF5",
        "zero": "#C7D2E3",
        "border": "#DCE4EF",
        "text": "#1F2937",
        "muted": "#7B8798",
        "accent": "#2563EB",
        "hover": "#2563EB",
        "chip": "#EAF0F9",
    }


def fmt_t(v: float) -> str:
    """相对时间显示：秒，最多 3 位小数去尾零。"""
    a = abs(v)
    if a >= 1000:
        s = f"{v:.1f}"
    elif a >= 100:
        s = f"{v:.2f}"
    else:
        s = f"{v:.3f}"
    return s.rstrip("0").rstrip(".") if "." in s else s


def fmt_tick(rel: float, step: float) -> str:
    """时间轴刻度文本：小数位随刻度步长自适应（步长 0.5 → 1 位，0.25 → 2 位）。"""
    d = 0
    if step > 0:
        d = max(0, -int(math.floor(math.log10(step))))
        while d < 6 and abs(round(step * 10 ** d) - step * 10 ** d) > 1e-6:
            d += 1
    if d == 0:
        return fmt_t(rel)
    s = f"{rel:.{d}f}".rstrip("0").rstrip(".")
    return s if s not in ("", "-0") else "0"


def fmt_v(v: float) -> str:
    """数值显示：保留 6 位有效数字。

    旧实现 >=1000 用 3g（1499/1500/1501 全变成 1.5e+03），读数/刻度无法区分。
    """
    if not math.isfinite(v):
        return "—"
    if v == 0:
        return "0"
    a = abs(v)
    if a >= 1e7 or a < 1e-4:
        s = f"{v:.6g}"
    else:
        s = f"{v:.6g}"
    if "e" in s:
        m, e = s.split("e")
        if "." in m:
            m = m.rstrip("0").rstrip(".")
        return f"{m}e{e}"
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return "0" if s == "-0" else s


def fmt_axis(v: float, step: float) -> str:
    """纵轴刻度文本：小数位随刻度步长定，相邻刻度不会折叠成同一串。"""
    if not math.isfinite(v):
        return ""
    if step <= 0:
        return fmt_v(v)
    d = 0
    if step < 1:
        d = max(0, -int(math.floor(math.log10(step))))
        while d < 9 and abs(round(step * 10 ** d) - step * 10 ** d) > 1e-6:
            d += 1
    if abs(v) >= 1e7:
        # 超大数：科学计数法，按步长补足能区分相邻刻度的尾数
        exp10 = int(math.floor(math.log10(abs(v))))
        step_exp = int(math.floor(math.log10(step)))
        keep = max(1, min(9, exp10 - step_exp))
        s = f"{v:.{keep}e}"
        m, e = s.split("e")
        if "." in m:
            m = m.rstrip("0").rstrip(".")
        return f"{m}e{e}"
    s = f"{v:.{d}f}"
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return "0" if s in ("", "-0") else s


def nice_step(span: float, target: int = 8) -> float:
    if span <= 0:
        return 1.0
    rough = span / max(1, target)
    mag = 10.0 ** math.floor(math.log10(rough))
    for m in (1, 2, 2.5, 5, 10):
        if m * mag >= rough:
            return m * mag
    return 10 * mag


def nice_axis_step(span: float, target: int = 4, integers_only: bool = False) -> float:
    """纵轴刻度步长：在 1/2/2.5/5/10 里选让刻度数最接近 target 的那个。

    旧实现直接用 >= rough 的候选，步长常偏大一档（如跨度 12.4 选 5，只剩 2~3 格）。
    integers_only=True 用于档位/阶段等离散信号：步长取正整数，不出现 2.5 档。
    """
    if span <= 0:
        return 1.0
    target = max(1, int(target))
    rough = span / target
    if rough <= 0:
        return 1.0
    if integers_only:
        cands = []
        mag = 10.0 ** max(0, math.floor(math.log10(max(1.0, span))))
        while mag >= 1.0:
            for k in (1, 2, 5):
                cands.append(k * mag)
            mag /= 10.0
        cands = sorted({c for c in cands if c >= 1.0})
        if not cands:
            return 1.0
    else:
        mag = 10.0 ** math.floor(math.log10(rough))
        cands = [k * mag for k in (1.0, 2.0, 2.5, 5.0, 10.0)]
    return min(cands, key=lambda st: (abs(span / st - target), -st))


def _select_points(
    seg: CurveSegment, ra: float, rb: float, width_px: float,
) -> tuple[np.ndarray, np.ndarray] | None:
    """取 [ra, rb] 视口内用于绘制的点（相对时间）。

    - 带左前驱点（视口左边界连线接进来）与右后继点（跨出视口右边界的连线/等值长段
      延伸出去，缩放后曲线不会在最后一个采样点处凭空截断）；
    - 可见原始点不多时直接用原始点（斜率/阶梯完全精确）；
    - 点多时按 2^k 选一层预计算包络，每格按时间序给出极小/极大两点：约 1~2 点/像素，
      峰值不丢，耗时只与像素宽度有关、与原始点数无关。
    """
    t, v = seg.t, seg.v
    n = t.size
    if n == 0:
        return None
    lo = int(np.searchsorted(t, ra, side="left"))
    hi = int(np.searchsorted(t, rb, side="right"))
    lo = max(0, lo - 1)
    hi = min(n, hi + 1)
    if hi <= lo:
        return None
    n_sel = hi - lo
    levels = seg.ensure_levels()
    if n_sel <= 2 or len(levels) <= 1 or n_sel <= max(48.0, width_px * 2.2):
        ts, vs = t[lo:hi], v[lo:hi]
        finite = np.isfinite(vs)
        if not bool(finite.all()):
            ts, vs = ts[finite], vs[finite]
        return ts, vs
    k = int(math.ceil(math.log2(n_sel / max(1.0, width_px))))
    k = max(1, min(k, len(levels) - 1))
    stride = 1 << k
    tmin, vmin, tmax, vmax = levels[k]
    m = tmin.size
    c0 = max(0, lo // stride - 1)
    c1 = min(m, (hi - 1) // stride + 2)
    if c1 <= c0:
        return None
    tmin, vmin = tmin[c0:c1], vmin[c0:c1]
    tmax, vmax = tmax[c0:c1], vmax[c0:c1]
    swap = tmin > tmax
    t_first = np.where(swap, tmax, tmin)
    v_first = np.where(swap, vmax, vmin)
    t_second = np.where(swap, tmin, tmax)
    v_second = np.where(swap, vmin, vmax)
    cnt = tmin.size
    ts = np.empty(cnt * 2, dtype=np.float64)
    vs = np.empty(cnt * 2, dtype=np.float64)
    ts[0::2] = t_first
    ts[1::2] = t_second
    vs[0::2] = v_first
    vs[1::2] = v_second
    finite = np.isfinite(vs)
    if not bool(finite.all()):
        ts, vs = ts[finite], vs[finite]
    return ts, vs


def decimate_step(
    t: np.ndarray, v: np.ndarray, t0: float, t1: float, px_per_s: float, max_px: int,
    *, keep_left: bool = False,
) -> tuple[np.ndarray, np.ndarray]:
    """把可视区间内的采样点压到每像素最多 4 个点（首/末/最小/最大）。

    t 必须严格递增；返回的时间仍为全局时间，值保持原顺序，不丢毛刺峰值。
    keep_left=True 时把 t0 之前最近的一个采样点也保留下来（视口左边界处
    的连线由它接进来，避免曲线从边界处断开）。
    """
    if t.size == 0 or t1 <= t0:
        return np.empty(0, dtype=np.float64), np.empty(0, dtype=np.float64)
    if keep_left:
        lo = max(0, int(np.searchsorted(t, t0, side="right")) - 1)
    else:
        lo = int(np.searchsorted(t, t0, side="left"))
    hi = int(np.searchsorted(t, t1, side="right"))
    if hi <= lo:
        return np.empty(0, dtype=np.float64), np.empty(0, dtype=np.float64)
    ts, vs = t[lo:hi], v[lo:hi]
    finite = np.isfinite(vs)
    if not np.any(finite):
        return np.empty(0, dtype=np.float64), np.empty(0, dtype=np.float64)
    ts, vs = ts[finite], vs[finite]
    if ts.size <= max(4, max_px * 4):
        return ts, vs

    buckets = np.floor((ts - t0) * px_per_s).astype(np.int64)
    buckets = np.clip(buckets, 0, max(0, max_px - 1))
    edges = np.r_[0, np.flatnonzero(np.diff(buckets)) + 1, buckets.size]
    order = np.lexsort((vs, buckets))
    min_idx = order[edges[:-1]]
    max_idx = order[edges[1:] - 1]
    first_idx = edges[:-1]
    last_idx = edges[1:] - 1
    keep = np.unique(np.concatenate((first_idx, last_idx, min_idx, max_idx)))
    return ts[keep], vs[keep]


def pick_annotation_indices(
    px: np.ndarray,
    py: np.ndarray | None = None,
    min_gap: float = MIN_LABEL_GAP,
    max_labels: int = MAX_LABELS_PER_LANE,
) -> list[int]:
    """从已降采样点中挑出间距足够的标注点：优先保留首尾和极值点。"""
    n = px.size
    if n == 0:
        return []
    if n == 1 or px[n - 1] - px[0] < min_gap:
        return [0, n - 1] if n > 1 else [0]
    extrema: list[int] = []
    if py is not None and py.size == n:
        for i in range(1, n - 1):
            if (py[i] >= py[i - 1] and py[i] >= py[i + 1]) or (
                py[i] <= py[i - 1] and py[i] <= py[i + 1]
            ):
                extrema.append(i)
    limit_x = px[n - 1] - min_gap
    chosen = [0]
    last_x = px[0]
    for i in extrema + list(range(1, n - 1)):
        if len(chosen) >= max_labels - 1:
            break
        if px[i] <= limit_x and px[i] - last_x >= min_gap:
            chosen.append(i)
            last_x = px[i]
    chosen.append(n - 1)
    return chosen


def _rounded(p: QPainter, rect: QRectF, radius: float,
             fill: QColor | None = None, border: QColor | None = None) -> None:
    path = QPainterPath()
    path.addRoundedRect(rect, radius, radius)
    if fill is not None:
        p.fillPath(path, fill)
    if border is not None:
        p.setPen(QPen(border, 1))
        p.drawPath(path)


def _elide(text: str, fm: QFontMetrics, max_w: float) -> str:
    if fm.horizontalAdvance(text) <= max_w:
        return text
    return fm.elidedText(text, Qt.TextElideMode.ElideRight, int(max_w))


class SignalCurvesCanvas(QWidget):
    """多分栏波形画布，横轴共享，每个文件重新从 0 计时。"""

    cursor_changed = Signal(str)  # 游标文本（供窗口状态栏展示）
    diff_mode_changed = Signal(bool)  # 差分线开关（供窗口同步按钮/提示）

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.CrossCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

        self.spans: list[FileSpan] = []
        self._span_ends: list[float] = []
        self.signals: list[str] = []
        self.colors: dict[str, str] = {}
        self.data: dict[str, CurveData] = {}
        self.view_t: tuple[float, float] = (0.0, 1.0)
        self._hover_x: float | None = None
        self._locked_x: float | None = None      # 点击锁定的游标（像素）
        # 差分线：两条竖线（存全局时间，缩放/平移后仍对准同一时刻）
        self.diff_mode: bool = False
        self._diff_t: tuple[float, float] | None = None
        self._diff_drag: int | None = None       # 正在拖动的差分线序号 0/1
        self._pan_anchor: tuple[float, float, float] | None = None  # (起始px, 起始t0, 按下px)
        self.show_grid: bool = True
        self._lane_cache: dict[tuple, list[tuple]] = {}
        self._path_cache: dict[tuple, QPainterPath] = {}
        self._y_ranges: dict[str, tuple[float, float]] = {}
        self._band_rects: list[tuple[QRectF, int]] = []
        # 明确为档位/阶段（离散语义）的信号：画阶梯；其余按采样点直接连线
        self.step_signals: set[str] = set()
        # 静态层缓存（背景/网格/坐标轴/曲线）：悬停移动游标时只重绘游标层
        self._base_layer: QPixmap | None = None
        self._base_key: tuple | None = None
        self._base_epoch: int = 0
        # 右上角适配按钮：融入文件段带右侧
        self.fit_btn = QToolButton(self)
        self.fit_btn.setText("适配 Y")
        self.fit_btn.setToolTip("精细适配：按当前视口内实际曲线范围重新适配各轨纵轴 (F)")
        self.fit_btn.setAutoRaise(True)
        self.fit_btn.setObjectName("curve-fit-btn")
        self.fit_btn.clicked.connect(self.fit_view_y)
        self.diff_btn = QToolButton(self)
        self.diff_btn.setText("差分线")
        self.diff_btn.setToolTip(
            "差分测量：两条竖线，显示各信号在两条线处的 值1 / 值2 / 差值 (D)；拖动竖线移动"
        )
        self.diff_btn.setAutoRaise(True)
        self.diff_btn.setCheckable(True)
        self.diff_btn.setObjectName("curve-diff-btn")
        self.diff_btn.toggled.connect(self.set_diff_mode)

    def _position_fit_btn(self) -> None:
        self.fit_btn.adjustSize()
        self.diff_btn.adjustSize()
        fit_x = max(2, self.width() - GRID_RIGHT - self.fit_btn.width() - 4)
        self.fit_btn.move(fit_x, 3)
        self.diff_btn.move(max(2, fit_x - self.diff_btn.width() - 4), 3)

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._position_fit_btn()
        self._invalidate_base()

    def _invalidate_base(self) -> None:
        """标记静态层失效（下一帧重画背景/网格/坐标轴/曲线）。"""
        self._base_epoch += 1

    def _clear_cache(self) -> None:
        self._lane_cache.clear()
        self._path_cache.clear()
        self._y_ranges.clear()
        self._invalidate_base()

    def fit_view_y(self) -> None:
        """按当前视口内实际画出的曲线精细适配各轨纵轴（按钮 / F 键）。"""
        t0, t1 = self.view_t
        for name in self.signals:
            data = self.data.get(name)
            rng = self._compute_y_range(data, (t0, t1))
            if rng is not None:
                self._y_ranges[name] = rng
            elif data is None or data.error:
                self._y_ranges[name] = (0.0, 1.0)
            elif name not in self._y_ranges:
                full = self._compute_y_range(data, None)
                self._y_ranges[name] = full if full is not None else (0.0, 1.0)
        self._invalidate_base()
        self.update()

    def set_grid(self, on: bool) -> None:
        self.show_grid = bool(on)
        self._invalidate_base()
        self.update()

    # ------------------------------------------------------------ 差分线
    def _default_diff_times(self) -> tuple[float, float]:
        t0, t1 = self.view_t
        span = max(1e-9, t1 - t0)
        return (t0 + span * 0.35, t0 + span * 0.65)

    def set_diff_mode(self, on: bool) -> None:
        """开关差分线：打开时在视图内放两条竖线（可拖动），显示值1/值2/差值。"""
        on = bool(on)
        if on and (
            self._diff_t is None
            or not (self.view_t[0] <= self._diff_t[0] <= self.view_t[1])
            or not (self.view_t[0] <= self._diff_t[1] <= self.view_t[1])
        ):
            self._diff_t = self._default_diff_times()
        if on == self.diff_mode:
            self._sync_diff_btn()
            return
        self.diff_mode = on
        self._diff_drag = None
        self.setCursor(Qt.CursorShape.CrossCursor)
        self._sync_diff_btn()
        self.diff_mode_changed.emit(on)
        self._emit_cursor()
        self.update()

    def _sync_diff_btn(self) -> None:
        if self.diff_btn.isChecked() != self.diff_mode:
            self.diff_btn.blockSignals(True)
            self.diff_btn.setChecked(self.diff_mode)
            self.diff_btn.blockSignals(False)

    def toggle_diff_mode(self) -> bool:
        self.set_diff_mode(not self.diff_mode)
        return self.diff_mode

    def _diff_line_hit(self, px: float) -> int | None:
        """鼠标落在哪条差分线附近（7px 内），返回序号；否则 None。"""
        if not self.diff_mode or self._diff_t is None:
            return None
        r = self._plot_rect()
        if not (r.left() - 1 <= px <= r.right() + 1):
            return None
        best: int | None = None
        best_d = 7.0
        for i, t in enumerate(self._diff_t):
            x = self.t_to_px(t)
            d = abs(px - x)
            if d <= best_d:
                best_d = d
                best = i
        return best

    def _diff_value_at(self, name: str, t_global: float) -> tuple[float | None, FileSpan | None]:
        """差分线取值：离散/阶梯信号阶跃保持；连续折线在采样点之间线性插值。"""
        data = self.data.get(name)
        if data is None:
            return None, None
        sp = self.span_at(t_global)
        if sp is None:
            return None, None
        rel = max(0.0, t_global - sp.start)
        for seg in data.segments:
            if seg.file_index >= len(self.spans) or self.spans[seg.file_index] is not sp:
                continue
            v = seg.v
            if v.size == 0:
                return None, sp
            idx = int(np.searchsorted(seg.t, rel, side="right")) - 1
            if idx < 0:
                val = float(v[0])
            elif idx >= v.size - 1:
                val = float(v[-1])
            elif data.step or seg.labels:
                val = float(v[idx])
            else:
                t0, t1 = float(seg.t[idx]), float(seg.t[idx + 1])
                v0, v1 = float(v[idx]), float(v[idx + 1])
                frac = 0.0 if t1 <= t0 else (rel - t0) / (t1 - t0)
                val = v0 + (v1 - v0) * frac
            return (val if math.isfinite(val) else None), sp
        return None, sp

    def diff_rows(self) -> list[tuple[str, str, str, str, str]]:
        """差分线读数：[(信号名, 值1文本, 值2文本, 差值文本, 颜色)]，供绘制与测试。"""
        if self._diff_t is None:
            return []
        ta, tb = self._diff_t
        rows: list[tuple[str, str, str, str, str]] = []
        for name in self.signals:
            data = self.data.get(name)
            if data is None or data.error:
                continue
            va, spa = self._diff_value_at(name, ta)
            vb, spb = self._diff_value_at(name, tb)
            ta_txt = self._label_at(data, spa, ta, va) if va is not None and spa is not None else "—"
            tb_txt = self._label_at(data, spb, tb, vb) if vb is not None and spb is not None else "—"
            if va is not None and vb is not None:
                d_val = vb - va
                d_txt = "0" if d_val == 0 else (fmt_v(d_val) if d_val > 0 else f"-{fmt_v(-d_val)}")
            else:
                d_txt = "—"
            rows.append((name, ta_txt, tb_txt, d_txt, self.colors.get(name, "#4C8DF6")))
        return rows

    def _diff_status_text(self) -> str:
        if not self.diff_mode or self._diff_t is None:
            return ""
        ta, tb = self._diff_t
        return (
            f"差分线: 值1 t = {fmt_t(ta)}s  ·  值2 t = {fmt_t(tb)}s  ·  "
            f"Δt = {fmt_t(abs(tb - ta))}s  （拖动两条竖线移动，D/Esc 关闭）"
        )

    def set_step_signals(self, names: Iterable[str]) -> None:
        """设置按阶梯（零阶保持）绘制的信号：档位/阶段等明确离散语义的信号。"""
        new = set(names or ())
        if new == self.step_signals:
            return
        changed = new ^ self.step_signals
        self.step_signals = new
        for name in changed:
            data = self.data.get(name)
            if data is not None:
                data.step = name in new
                self._clear_cache_for(name)
        self._invalidate_base()
        self.update()

    def toggle_grid(self) -> bool:
        self.set_grid(not self.show_grid)
        return self.show_grid

    # ------------------------------------------------------------ 数据入口
    def set_spans(self, spans: list[FileSpan]) -> None:
        self.spans = list(spans)
        self._span_ends = [sp.end for sp in self.spans]
        self._locked_x = None
        self._diff_t = None
        self._clear_cache()
        self._position_fit_btn()
        self.reset_zoom()
        if self.diff_mode:
            self._diff_t = self._default_diff_times()
            self._emit_cursor()

    def set_signals(self, names: list[str]) -> None:
        self.signals = list(names)
        self._clear_cache()
        self._position_fit_btn()
        self.setMinimumHeight(self._content_height())
        self.updateGeometry()
        self.update()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._position_fit_btn()

    def set_color(self, name: str, color: str) -> None:
        self.colors[name] = color
        self._invalidate_base()
        self.update()

    def _clear_cache_for(self, name: str) -> None:
        """只失效某一条信号的缓存（降采样段 / 路径 / 纵轴范围）。"""
        for k in [k for k in self._lane_cache if k[0] == name]:
            self._lane_cache.pop(k, None)
        for k in [k for k in self._path_cache if k[0][0] == name]:
            self._path_cache.pop(k, None)
        self._y_ranges.pop(name, None)
        self._invalidate_base()

    def set_data(self, name: str, data: CurveData) -> None:
        self.data[name] = data
        # 只清这一条信号的缓存：多信号依次解码回来时，不再互相触发其它轨道的重建
        self._clear_cache_for(name)
        self.update()

    def clear_data(self) -> None:
        self.data.clear()
        self._clear_cache()
        self.update()

    @property
    def total_duration(self) -> float:
        return self.spans[-1].end if self.spans else 0.0

    @property
    def active_x(self) -> float | None:
        """当前游标横坐标（锁定优先于悬停）。"""
        return self._locked_x if self._locked_x is not None else self._hover_x

    def _emit_cursor(self) -> None:
        if self.diff_mode and self._diff_t is not None:
            self.cursor_changed.emit(self._diff_status_text())
            return
        x = self.active_x
        if x is None or not (self._plot_rect().left() <= x <= self._plot_rect().right()):
            self.cursor_changed.emit("")
            return
        t = self.px_to_t(x)
        sp = self.span_at(t)
        suffix = "" if sp is None else f"  ·  {sp.name} 内 {fmt_t(max(0.0, t - sp.start))}s"
        self.cursor_changed.emit(
            f"t = {fmt_t(t)}s{suffix}" + ("  ·  已锁定 (Esc 解除)" if self._locked_x is not None else "")
        )

    def value_text_at(self, name: str, x: float) -> str:
        """游标像素位置处该信号的显示文本（枚举用标签，数值用 fmt_v）；无数据返回「—」。"""
        data = self.data.get(name)
        if data is None or data.error:
            return "—"
        t = self.px_to_t(x)
        val, sp = self.value_at(name, t)
        if val is None or sp is None:
            return "—"
        return self._label_at(data, sp, t, val)

    def _content_height(self) -> int:
        n = max(1, len(self.signals))
        return max(280, int(TOP_PAD + n * (MIN_LANE_H + LANE_GAP) + FOOTER_H))

    def sizeHint(self):
        from PySide6.QtCore import QSize
        return QSize(560, self._content_height())

    def minimumSizeHint(self):
        from PySide6.QtCore import QSize
        return QSize(0, self._content_height())

    # ------------------------------------------------------------ 视口操作
    def reset_zoom(self) -> None:
        self.view_t = (0.0, max(1.0, self.total_duration))
        self._y_ranges.clear()
        self._emit_cursor()
        self.update()

    def zoom_to_span(self, index: int) -> None:
        """一键缩放到指定文件段（点击顶部文件段胶囊）。"""
        if not (0 <= index < len(self.spans)):
            return
        sp = self.spans[index]
        pad = max(0.01, sp.duration * 0.02)
        self.view_t = (max(0.0, sp.start - pad), min(self.total_duration, sp.end + pad))
        self._emit_cursor()
        self.update()

    def _zoom(self, factor: float, anchor_t: float) -> None:
        t0, t1 = self.view_t
        span = t1 - t0
        new_span = min(max(self.total_duration, 1.0), max(0.02, span * factor))
        frac = (anchor_t - t0) / span if span > 0 else 0.5
        nt0 = max(0.0, min(anchor_t - frac * new_span, self.total_duration - new_span))
        self.view_t = (nt0, nt0 + new_span)
        self._emit_cursor()
        self.update()

    def span_at(self, t_global: float) -> FileSpan | None:
        if not self.spans:
            return None
        i = bisect_right(self._span_ends, t_global)
        return self.spans[i] if i < len(self.spans) else self.spans[-1]

    def value_at(self, name: str, t_global: float) -> tuple[float | None, FileSpan | None]:
        """取某信号在全局时间 t 的阶跃保持值，返回 (值, 所属文件跨度)。"""
        data = self.data.get(name)
        if data is None:
            return None, None
        sp = self.span_at(t_global)
        if sp is None:
            return None, None
        rel = max(0.0, t_global - sp.start)
        for seg in data.segments:
            if seg.file_index >= len(self.spans) or self.spans[seg.file_index] is not sp:
                continue
            idx = int(np.searchsorted(seg.t, rel, side="right")) - 1
            if idx < 0:
                idx = 0
            if idx < seg.v.size:
                val = float(seg.v[idx])
                return (val if math.isfinite(val) else None), sp
        return None, sp

    # ------------------------------------------------------------ 交互
    def wheelEvent(self, e):
        r = self._plot_rect()
        p = e.position()
        t = self.px_to_t(min(max(p.x(), r.left()), r.right()))
        self._zoom(1.25 if e.angleDelta().y() < 0 else 0.8, t)

    def mousePressEvent(self, e):
        pos = e.position()
        if e.button() != Qt.MouseButton.LeftButton:
            return
        hit = self._diff_line_hit(pos.x())
        if hit is not None:
            self._diff_drag = hit
            self.setCursor(Qt.CursorShape.SizeHorCursor)
            return
        for rect, idx in self._band_rects:
            if rect.contains(pos):
                self.zoom_to_span(idx)
                return
        if self._plot_rect().contains(pos):
            self._pan_anchor = (pos.x(), self.view_t[0], pos.x())
            self.setCursor(Qt.CursorShape.ClosedHandCursor)

    def mouseMoveEvent(self, e):
        p = e.position()
        r = self._plot_rect()
        if self._diff_drag is not None and self._diff_t is not None and self._plot_rect_valid(r):
            x = min(max(p.x(), r.left()), r.right())
            t = self.px_to_t(x)
            ta, tb = self._diff_t
            self._diff_t = (t, tb) if self._diff_drag == 0 else (ta, t)
            self._emit_cursor()
            self.update()
            return
        if self.diff_mode and self._diff_line_hit(p.x()) is not None:
            if self._pan_anchor is None:
                self.setCursor(Qt.CursorShape.SizeHorCursor)
        elif self._diff_drag is None and self.cursor().shape() == Qt.CursorShape.SizeHorCursor:
            self.setCursor(Qt.CursorShape.CrossCursor)
        if self._pan_anchor is not None and self._plot_rect_valid(r):
            px, t0, down_x = self._pan_anchor
            if abs(p.x() - down_x) >= 4:
                self._locked_x = None  # 真正拖动则结束游标锁定
                dt = (px - p.x()) / r.width() * (self.view_t[1] - self.view_t[0])
                span = self.view_t[1] - self.view_t[0]
                nt0 = max(0.0, min(t0 + dt, max(0.0, self.total_duration - span)))
                self.view_t = (nt0, nt0 + span)
            self._emit_cursor()
            self.update()
        else:
            self._hover_x = p.x() if r.left() <= p.x() <= r.right() else None
            self._emit_cursor()
            self.update()

    def mouseReleaseEvent(self, e):
        if self._diff_drag is not None:
            self._diff_drag = None
            self.setCursor(Qt.CursorShape.CrossCursor)
            self._emit_cursor()
            self.update()
            return
        if self._pan_anchor is not None:
            px, _t0, down_x = self._pan_anchor
            r = self._plot_rect()
            if abs(e.position().x() - down_x) < 4 and r.left() <= e.position().x() <= r.right():
                # 轻点锁定/解锁游标，方便长时间比对某一时刻
                self._locked_x = None if self._locked_x is not None else e.position().x()
            self._pan_anchor = None
        self.setCursor(Qt.CursorShape.CrossCursor)
        self._emit_cursor()
        self.update()

    def leaveEvent(self, e):
        self._hover_x = None
        self._emit_cursor()
        self.update()

    def keyPressEvent(self, e):
        if e.key() == Qt.Key.Key_R:
            self.reset_zoom()
        elif e.key() == Qt.Key.Key_F:
            self.fit_view_y()
        elif e.key() == Qt.Key.Key_G:
            self.toggle_grid()
        elif e.key() == Qt.Key.Key_D:
            self.toggle_diff_mode()
        elif e.key() == Qt.Key.Key_Escape:
            if self.diff_mode:
                self.set_diff_mode(False)
            self._locked_x = None
            self.update()
        else:
            super().keyPressEvent(e)

    # ------------------------------------------------------------ 坐标换算
    @staticmethod
    def _plot_rect_valid(r: QRectF) -> bool:
        return r.width() > 1 and r.height() > 1

    def _plot_rect(self) -> QRectF:
        return QRectF(
            GRID_LEFT, TOP_PAD,
            max(1.0, self.width() - GRID_LEFT - GRID_RIGHT),
            max(1.0, self.height() - TOP_PAD - FOOTER_H),
        )

    def px_to_t(self, px: float) -> float:
        r, (a, b) = self._plot_rect(), self.view_t
        return a + (px - r.left()) / r.width() * (b - a)

    def t_to_px(self, t: float) -> float:
        r, (a, b) = self._plot_rect(), self.view_t
        return r.left() + (t - a) / (b - a) * r.width()

    def _lane_geometry(self, r: QRectF) -> tuple[float, float]:
        n = max(1, len(self.signals))
        lane_h = max(float(MIN_LANE_H), (r.height() - (n - 1) * LANE_GAP) / n)
        return lane_h, lane_h + LANE_GAP

    # ------------------------------------------------------------ 绘制
    def _base_state_key(self) -> tuple:
        """静态层内容指纹：状态/视口/尺寸/纵轴任一变化都必须重画静态层，悬停不算。"""
        return (
            self._base_epoch, self.width(), self.height(),
            round(float(self.devicePixelRatioF()), 4), self.view_t, self.show_grid,
            tuple(self.signals),
            tuple(self._y_ranges.get(n) for n in self.signals),
        )

    def _render_base(self, c: dict, key: tuple) -> None:
        """把背景/网格/坐标轴/曲线一次性渲染进 QPixmap（静态层缓存）。"""
        dpr = max(1.0, float(self.devicePixelRatioF()))
        pm = QPixmap(
            max(1, int(round(self.width() * dpr))),
            max(1, int(round(self.height() * dpr))),
        )
        pm.setDevicePixelRatio(dpr)
        p = QPainter(pm)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.fillRect(QRectF(0, 0, self.width(), self.height()), QColor(c["canvas_bg"]))
        r = self._plot_rect()
        t0, t1 = self.view_t
        px_per_s = r.width() / max(1e-9, t1 - t0)
        lane_h, pitch = self._lane_geometry(r)

        self._draw_file_band(p, r, c)
        for i, name in enumerate(self.signals):
            lane = QRectF(r.left(), TOP_PAD + i * pitch, r.width(), lane_h)
            # 轨道底部分隔线（仅跨波形区，左侧刻度带保持干净）
            p.setPen(QPen(QColor(c["grid"]), 1))
            p.drawLine(QPointF(r.left(), lane.bottom() + LANE_GAP / 2),
                       QPointF(self.width() - GRID_RIGHT, lane.bottom() + LANE_GAP / 2))
            base = self.colors.get(name, "#4C8DF6")
            curve_col, coord_col = curve_colors(base, c["canvas_bg"])
            self._draw_lane(p, lane, name, t0, t1, px_per_s, curve_col, coord_col, c)

        self._draw_boundaries(p, r, c)
        self._draw_time_axis(p, r, c)
        p.end()
        self._base_layer = pm
        self._base_key = key

    def paintEvent(self, event):
        c = canvas_palette()
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)

        if not self.signals:
            p.fillRect(self.rect(), QColor(c["canvas_bg"]))
            p.setFont(self._font(12))
            p.setPen(QColor(c["muted"]))
            p.drawText(
                self.rect(), Qt.AlignmentFlag.AlignCenter,
                "在左侧添加并勾选信号，即可查看多文件波形",
            )
            p.end()
            return

        r = self._plot_rect()
        if not self._plot_rect_valid(r):
            p.fillRect(self.rect(), QColor(c["canvas_bg"]))
            p.end()
            return

        key = self._base_state_key()
        if self._base_layer is None or self._base_key != key:
            self._render_base(c, key)
        p.drawPixmap(0, 0, self._base_layer)
        if self.diff_mode and self._diff_t is not None:
            clip = event.rect()
            lane_h, pitch = self._lane_geometry(r)
            first = max(0, int((clip.top() - TOP_PAD) // pitch))
            last = min(len(self.signals), int((clip.bottom() - TOP_PAD) // pitch) + 2)
            self._draw_diff(p, r, c, first, last)
        elif self.active_x is not None:
            clip = event.rect()
            lane_h, pitch = self._lane_geometry(r)
            first = max(0, int((clip.top() - TOP_PAD) // pitch))
            last = min(len(self.signals), int((clip.bottom() - TOP_PAD) // pitch) + 2)
            self._draw_hover(p, r, c, first, last)
        p.end()

    _CJK_FAMILY: str | None = None

    @classmethod
    def _font(cls, size: float, bold: bool = False) -> QFont:
        # 显式选择支持中文的字体族，避免不同平台默认字体缺字显示成方块
        if cls._CJK_FAMILY is None:
            fams = set(QFontDatabase.families())
            cls._CJK_FAMILY = next(
                (f for f in ("Microsoft YaHei UI", "Microsoft YaHei",
                             "PingFang SC", "Noto Sans CJK SC", "SimHei")
                 if f in fams),
                "",
            )
        f = QFont()
        if cls._CJK_FAMILY:
            f.setFamily(cls._CJK_FAMILY)
        f.setPointSizeF(size)
        f.setBold(bold)
        return f

    def _draw_file_band(self, p: QPainter, r: QRectF, c: dict) -> None:
        """顶部文件段带：每段一枚胶囊，点击即可缩放到该文件。"""
        self._band_rects = []
        t0, t1 = self.view_t
        font = self._font(8.5, True)
        fm = QFontMetrics(font)
        p.setFont(font)
        # 右侧留出「适配 Y」按钮位置，避免文件名胶囊与按钮重叠
        band = QRectF(r.left(), 3, r.width() - 76, BAND_H - 4)
        _rounded(p, band, 6, QColor(c["band_bg"]))
        x = r.left() + 4
        right = band.right() - 4
        for idx, sp in enumerate(self.spans):
            if sp.end < t0 or sp.start > t1:
                continue
            left = max(x, self.t_to_px(sp.start))
            end = min(right, self.t_to_px(sp.end))
            if end - left < 26:
                continue
            rect = QRectF(left + 2, band.top() + 3, end - left - 4, band.height() - 6)
            is_active = self.view_t[0] >= sp.start - 1e-6 and self.view_t[1] <= sp.end + 1e-6
            _rounded(
                p, rect, 4,
                QColor(c["chip"]) if is_active else None,
                QColor(c["border"]) if is_active else None,
            )
            label = f"{idx + 1}. {sp.name}  ·  {fmt_t(sp.duration)}s"
            txt = _elide(label, fm, rect.width() - 12)
            p.setPen(QColor(c["accent"] if is_active else c["muted"]))
            p.drawText(QPointF(rect.left() + 6, rect.center().y() + fm.ascent() / 2 - 1), txt)
            self._band_rects.append((rect, idx))
            x = end

    def _compute_y_range(
        self, data: CurveData | None, window: tuple[float, float] | None,
    ) -> tuple[float, float] | None:
        """算纵轴范围：window=None 用全量数据；否则只统计视口内实际画出的曲线。

        精度修复（旧实现的问题）：
        - 以前对每个文件段都取「视口起点前一个采样点」，导致前面所有文件的最后
          一个采样点也被算进来（多文件时纵轴被其它文件的值拉爆）；
        - 只取视口内的采样点，跨视口边界的折线段/阶跃保持值未计入，曲线会被裁到
          轨道外；现在按绘制语义把交叠区间左右端点的值（连续插值 / 离散保持）计入；
        - 留白从 12% 收紧到 6%，曲线占满轨道。
        """
        if data is None or data.error:
            return None
        step_mode = bool(data.step)
        lo = math.inf
        hi = -math.inf

        def take(val: float) -> None:
            nonlocal lo, hi
            if not math.isfinite(val):
                return
            if val < lo:
                lo = val
            if val > hi:
                hi = val

        w0, w1 = window if window is not None else (None, None)
        for seg in data.segments:
            if seg.file_index >= len(self.spans):
                continue
            n = seg.t.size
            if n == 0:
                continue
            sp = self.spans[seg.file_index]
            t = seg.t
            v = seg.v
            # 该文件段实际参与绘制的时间范围（相对文件起点；单点段按渲染语义延伸到文件末尾）
            ra = float(t[0])
            rb = float(t[-1]) if n > 1 else max(ra, sp.duration)
            if w0 is not None:
                ra = max(ra, w0 - sp.start)
                rb = min(rb, w1 - sp.start)
                if rb < ra - 1e-12:
                    continue
            if n == 1:
                take(float(v[0]))
                continue
            i0 = int(np.searchsorted(t, ra, side="left"))
            i1 = int(np.searchsorted(t, rb, side="right"))
            if i1 > i0:
                vv = v[i0:i1]
                finite = vv[np.isfinite(vv)]
                if finite.size:
                    take(float(finite.min()))
                    take(float(finite.max()))
            # 左端点：有前驱采样点时按绘制方式取边界值（连续插值 / 离散保持）
            if ra > float(t[0]):
                j = int(np.searchsorted(t, ra, side="right")) - 1
                if j >= n - 1:
                    take(float(v[-1]))
                elif step_mode:
                    take(float(v[j]))
                else:
                    v0_, v1_ = float(v[j]), float(v[j + 1])
                    if math.isfinite(v0_) and math.isfinite(v1_):
                        t0_, t1_ = float(t[j]), float(t[j + 1])
                        frac = 0.0 if t1_ <= t0_ else (ra - t0_) / (t1_ - t0_)
                        take(v0_ + (v1_ - v0_) * frac)
            else:
                take(float(v[0]))
            # 右端点
            if rb < float(t[-1]):
                j = int(np.searchsorted(t, rb, side="right")) - 1
                if j < 0:
                    take(float(v[0]))
                elif step_mode:
                    take(float(v[j]))
                else:
                    v0_, v1_ = float(v[j]), float(v[j + 1])
                    if math.isfinite(v0_) and math.isfinite(v1_):
                        t0_, t1_ = float(t[j]), float(t[j + 1])
                        frac = 0.0 if t1_ <= t0_ else (rb - t0_) / (t1_ - t0_)
                        take(v0_ + (v1_ - v0_) * frac)
            else:
                take(float(v[-1]))

        if not math.isfinite(lo) or not math.isfinite(hi):
            return None
        if lo == hi:
            if float(lo).is_integer():
                lo, hi = lo - 0.5, hi + 0.5
            else:
                d = max(abs(lo) * 0.005, 1e-9)
                lo, hi = lo - d, hi + d
        pad = (hi - lo) * 0.06
        return lo - pad, hi + pad


    def _lane_segments(
        self, data: CurveData | None, lane: QRectF,
        t0: float, t1: float, px_per_s: float,
    ) -> list[tuple]:
        """按当前视口取每条文件段要画的点（加载期预计算包络，O(可见像素)）。"""
        if data is None or data.error:
            return []
        segments: list[tuple] = []
        for seg in data.segments:
            if seg.file_index >= len(self.spans):
                continue
            sp = self.spans[seg.file_index]
            if sp.end < t0:
                continue
            if seg.t.size == 0:
                continue
            win0 = max(t0, sp.start)
            win1 = min(t1, sp.end)
            if win1 < win0:
                continue
            ra = win0 - sp.start
            rb = win1 - sp.start
            if seg.t[0] > rb:
                continue
            # 按「该文件段在屏幕上的实际像素宽度」选包络层：多文件铺满整屏时每段只有
            # 十几像素，按段自己的像素宽度选层，点数与像素数同阶（约 1~2 点/px）。
            seg_px = max(1.0, (win1 - win0) * px_per_s)
            picked = _select_points(seg, ra, rb, seg_px)
            if picked is None:
                continue
            rt, rv = picked
            if rt.size:
                x_end = lane.left() + (win1 - t0) * px_per_s
                segments.append((rt + sp.start, rv, seg.labels, x_end))
        return segments

    def _draw_lane(
        self, p: QPainter, lane: QRectF, name: str,
        t0: float, t1: float, px_per_s: float,
        curve_col: QColor, coord_col: QColor, c: dict,
    ) -> None:
        data = self.data.get(name)
        font = self._font(7.5)
        fm = QFontMetrics(font)
        p.setFont(font)

        yrange = self._y_ranges.get(name)
        if yrange is None:
            yrange = self._compute_y_range(data, self.view_t)
            if yrange is None:
                yrange = self._compute_y_range(data, None)
            if yrange is None:
                yrange = (0.0, 1.0)
            self._y_ranges[name] = yrange
        ymin, ymax = yrange

        def y_to_py(v: float) -> float:
            return lane.bottom() - (v - ymin) / (ymax - ymin) * lane.height()

        # 克制虚线网格：弱对比，不抢曲线；刻度步长按轨高自适应、标签按步长定小数位
        if self.show_grid:
            target = max(2, min(7, int(round(lane.height() / 18.0))))
            integers_only = bool(data is not None and getattr(data, "step", False))
            gstep = nice_axis_step(ymax - ymin, target, integers_only)
            k = math.ceil(ymin / gstep - 1e-9)
            v = k * gstep
            while v <= ymax + 1e-9:
                py = y_to_py(v)
                if lane.top() - 0.5 <= py <= lane.bottom() + 0.5:
                    p.setPen(QPen(QColor(c["grid"]), 1, Qt.PenStyle.DashLine))
                    p.drawLine(QPointF(lane.left(), py), QPointF(lane.right(), py))
                    txt = fmt_axis(v, gstep)
                    if txt:
                        p.setPen(QPen(coord_col, 1))
                        p.drawText(
                            QPointF(lane.left() - 6 - fm.horizontalAdvance(txt),
                                    py + 3), txt
                        )
                k += 1
                v = k * gstep
        if ymin <= 0 <= ymax:
            p.setPen(QPen(QColor(c["zero"]), 1))
            p.drawLine(QPointF(lane.left(), y_to_py(0)),
                       QPointF(lane.right(), y_to_py(0)))

        if data is None:
            p.setFont(self._font(8.5))
            p.setPen(QColor(c["muted"]))
            p.drawText(
                QRectF(lane.left(), lane.top(), lane.width(), 20),
                Qt.AlignmentFlag.AlignRight, "加载中…",
            )
            return
        if data.error:
            p.setFont(self._font(8.5))
            p.setPen(QColor(c["muted"]))
            p.drawText(
                QRectF(lane.left(), lane.top(), lane.width(), 20),
                Qt.AlignmentFlag.AlignRight, f"加载失败：{data.error}",
            )
            return
        # 折线路径缓存（带左右半屏余量）：普通信号按采样点直接连线；档位/阶段信号
        # 按阶梯（零阶保持）。一次构建覆盖 [t0-0.5屏, t1+0.5屏] 的视口窗口，
        # 拖动平移时只要新视口仍落在窗口内就直接复用路径 + 水平平移绘制（不重选点、
        # 不重建路径）；只有缩放或拖出余量范围才重建。
        step = bool(data.step)
        span = max(1e-12, t1 - t0)
        akey = (
            name, round(span, 9), int(lane.width()), lane.left(), lane.top(),
            lane.height(), ymin, ymax, step, id(data),
        )
        entry = self._path_cache.get(akey)
        if entry is None or not (entry[0] - 1e-12 <= t0 and t1 <= entry[1] + 1e-12):
            pad = span * 0.5
            A0 = max(0.0, t0 - pad)
            A1 = min(self.total_duration, t1 + pad)
            if A0 > t0:
                A0 = t0
            if A1 < t1:
                A1 = t1
            lkey = (name, A0, A1, int(lane.width()), len(self.spans), id(data))
            segments = self._lane_cache.get(lkey)
            if segments is None:
                segments = self._lane_segments(data, lane, A0, A1, px_per_s)
                if len(self._lane_cache) > 64:
                    self._lane_cache.clear()
                self._lane_cache[lkey] = segments
            if not segments:
                p.setFont(self._font(8.5))
                p.setPen(QColor(c["muted"]))
                p.drawText(
                    QRectF(lane.left(), lane.top(), lane.width(), 20),
                    Qt.AlignmentFlag.AlignRight, "无数据",
                )
                return
            path = QPainterPath()
            for st, sv, _labels, x_end in segments:
                if st.size == 0:
                    continue
                px = lane.left() + (st - A0) * px_per_s
                py = lane.bottom() - (sv - ymin) / (ymax - ymin) * lane.height()
                xs = px.tolist()
                ys = py.tolist()
                path.moveTo(xs[0], ys[0])
                if step:
                    # 阶梯：先水平保持上一值到下一采样时刻，再垂直到新值
                    prev_y = ys[0]
                    for x, y in zip(xs[1:], ys[1:]):
                        path.lineTo(x, prev_y)
                        path.lineTo(x, y)
                        prev_y = y
                else:
                    for x, y in zip(xs[1:], ys[1:]):
                        path.lineTo(x, y)
                if st.size == 1:
                    # 文件只有孤立一个采样点：水平延伸到该段末尾，避免整段不可见
                    path.lineTo(min(float(lane.right()), float(x_end)), ys[0])
            entry = (A0, A1, path)
            if len(self._path_cache) > 96:
                self._path_cache.clear()
            self._path_cache[akey] = entry
        dx = (entry[0] - t0) * px_per_s
        p.save()
        p.setClipRect(lane.adjusted(0, -1, 0, 1))
        if abs(dx) > 1e-9:
            p.translate(dx, 0.0)
        # 线宽必须是 1.0（cosmetic 快速路径）：Qt 光栅引擎在线宽 != 1 时会为每个
        # 顶点生成描边多边形，单轨 8 千点 1.6px 需 ~58ms、1.8px 圆角需 ~220ms，
        # 而 1px 只需 ~1ms——悬停/拖动时每帧都要重描全部可见轨道，这是曲线的卡顿根因。
        p.setPen(QPen(curve_col, 1.0, Qt.PenStyle.SolidLine,
                      Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        p.drawPath(entry[2])
        p.restore()

    def _draw_boundaries(self, p: QPainter, r: QRectF, c: dict) -> None:
        """每个文件开头用淡色虚线隔开（表示该文件的 0 时刻）。"""
        if len(self.spans) <= 1:
            return
        col = QColor(c["muted"])
        col.setAlpha(130)
        t0, t1 = self.view_t
        p.setPen(QPen(col, 1, Qt.PenStyle.DashLine))
        for sp in self.spans[1:]:
            if not (t0 <= sp.start <= t1):
                continue
            x = self.t_to_px(sp.start)
            p.drawLine(QPointF(x, TOP_PAD), QPointF(x, r.bottom()))

    def _draw_time_axis(self, p: QPainter, r: QRectF, c: dict) -> None:
        """共享底部时间轴：各文件内部从 0 标刻度，文件名标在 t=0 下方。

        刻度步长随当前视口自适应：只按可见区间长度与可见像素宽度选步长
        （缩放越深步长越细、拉远越粗），并对齐到步长整数倍，缩放时始终落在整秒上。
        """
        t0, t1 = self.view_t
        axis_y = r.bottom()
        p.setPen(QPen(QColor(c["border"]), 1))
        p.drawLine(QPointF(r.left(), axis_y), QPointF(r.right(), axis_y))
        font = self._font(8)
        fm = QFontMetrics(font)
        p.setFont(font)
        base_col = QColor(c["muted"])
        tick_col = base_col
        px_per_s = r.width() / max(1e-9, t1 - t0)

        last_tick_right = -1e9
        for sp in self.spans:
            if sp.end < t0 or sp.start > t1:
                continue
            rel0 = max(0.0, t0 - sp.start)
            rel1 = min(sp.duration, t1 - sp.start)
            if rel1 < rel0 - 1e-9:
                continue
            vis_span = max(rel1 - rel0, 1e-9)
            vis_px = vis_span * px_per_s
            # 目标刻度数按可见像素宽度定（每 ~76px 一格），缩放时粒度跟着变
            step = nice_step(vis_span, max(2, int(vis_px / 76.0)))
            n = math.ceil((rel0 - 1e-9) / step)
            while True:
                rel = n * step
                if rel > rel1 + 1e-9:
                    break
                n += 1
                gt = sp.start + rel
                if not (t0 - 1e-9 <= gt <= t1 + 1e-9):
                    continue
                x = self.t_to_px(gt)
                txt = fmt_tick(rel, step)
                half = fm.horizontalAdvance(txt) / 2.0
                if x - half >= last_tick_right + 8:
                    p.setPen(QPen(tick_col, 1))
                    p.drawLine(QPointF(x, axis_y), QPointF(x, axis_y + 4))
                    p.setPen(tick_col)
                    p.drawText(QPointF(x - half, axis_y + 15), txt)
                    last_tick_right = x + half

        # 文件名：放到各文件起点（t=0）下方，淡色小字
        last_right = -1e9
        for sp in self.spans:
            if not (t0 - 1e-9 <= sp.start <= t1):
                continue
            x = self.t_to_px(sp.start)
            tw = fm.horizontalAdvance(sp.name)
            tx = max(x + 3, r.left() + 2)
            if tx + tw > r.right() - 2:
                tx = max(r.left() + 2, r.right() - tw - 2)
            if tx < last_right + 8:
                continue
            p.setPen(base_col)
            p.drawText(QPointF(tx, axis_y + 29), sp.name)
            last_right = tx + tw

        info = (f"总时长 {fmt_t(self.total_duration)}s"
                + (f"  ·  {len(self.spans)} 个文件（各自从 0 计时）" if len(self.spans) > 1 else "")
                + "  ·  滚轮缩放 / 拖拽平移 / 点击锁定游标")
        p.setPen(QColor(c["muted"]))
        p.drawText(QPointF(r.left(), self.height() - 6), info)
        p.drawText(QPointF(r.right() - fm.horizontalAdvance("(s)"), axis_y + 15), "(s)")

    def _label_at(self, data: CurveData, sp: FileSpan, t_global: float, val: float) -> str:
        """悬停时刻该信号的显示文本：枚举用原始标签，数值用 fmt_v。"""
        rel = max(0.0, t_global - sp.start)
        for seg in data.segments:
            if seg.file_index >= len(self.spans) or self.spans[seg.file_index] is not sp:
                continue
            if not seg.labels:
                return fmt_v(val)
            idx = int(np.searchsorted(seg.t, rel, side="right")) - 1
            idx = max(0, idx)
            if idx < seg.v.size:
                return seg.labels.get(int(round(float(seg.v[idx]))), fmt_v(val))
        return fmt_v(val)

    def _draw_hover(self, p: QPainter, r: QRectF, c: dict,
                    first: int = 0, last: int | None = None) -> None:
        """游标竖线：顶部时间胶囊 + 各轨交点圆点与克制读数标签。"""
        x = self.active_x
        if x is None or not (r.left() <= x <= r.right()):
            return
        t = self.px_to_t(x)
        locked = self._locked_x is not None
        line_col = QColor(c["hover"] if locked else c["muted"])
        line_col.setAlpha(190 if locked else 140)
        p.setPen(QPen(line_col, 1.2 if locked else 1, Qt.PenStyle.DashLine))
        p.drawLine(QPointF(x, TOP_PAD), QPointF(x, r.bottom()))

        # 游标竖线最底端（时间轴处）显示当前横坐标：与底部时间轴一致，按本文件内相对秒
        sp = self.span_at(t)
        rel = max(0.0, t - sp.start) if sp is not None else t
        axis_txt = f"{fmt_t(rel)}s"
        afont = self._font(8, True)
        afm = QFontMetrics(afont)
        atw = afm.horizontalAdvance(axis_txt) + 12
        abh = afm.height() + 4
        ax = min(max(x - atw / 2, r.left()), max(r.left(), r.right() - atw))
        ay = r.bottom() + 1
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(c["accent"]))
        p.drawRoundedRect(QRectF(ax, ay, atw, abh), 3, 3)
        p.setFont(afont)
        p.setPen(QColor("#FFFFFF"))
        p.drawText(QRectF(ax, ay, atw, abh), Qt.AlignmentFlag.AlignCenter, axis_txt)

        n = len(self.signals)
        if n == 0:
            return
        lane_h, pitch = self._lane_geometry(r)
        font = self._font(8, True)
        fm = QFontMetrics(font)
        p.setFont(font)
        stop = n if last is None else min(n, last)
        for i in range(max(0, first), stop):
            name = self.signals[i]
            lane_top = TOP_PAD + i * pitch
            lane_bottom = lane_top + lane_h
            if lane_bottom < TOP_PAD or lane_top > r.bottom():
                continue
            data = self.data.get(name)
            if data is None or data.error:
                continue
            val, v_sp = self.value_at(name, t)
            if val is None or v_sp is None:
                continue
            yrange = self._y_ranges.get(name)
            if yrange is None:
                yrange = self._compute_y_range(data, self.view_t)
                if yrange is None:
                    yrange = self._compute_y_range(data, None)
                if yrange is None:
                    yrange = (0.0, 1.0)
                self._y_ranges[name] = yrange
            ymin, ymax = yrange
            py = lane_bottom - (val - ymin) / (ymax - ymin) * lane_h
            py = min(max(py, lane_top + 2.0), lane_bottom - 2.0)
            base = self.colors.get(name, "#4C8DF6")
            curve_col, coord_col = curve_colors(base, c["canvas_bg"])
            txt = self._label_at(data, v_sp, t, val)
            tw = fm.horizontalAdvance(txt) + 8
            tx = x + 7
            if tx + tw > r.right() - 2:
                tx = x - tw - 7
            tx = min(max(tx, r.left() + 2), max(r.left() + 2, r.right() - tw - 2))
            ty = py - 5
            if ty - fm.ascent() < lane_top + 2:
                ty = py + fm.ascent() + 3
            ty = min(max(ty, lane_top + fm.ascent() + 2), lane_bottom - 2)
            # 交点：外圈背景 + 实心圆点
            p.setPen(QPen(QColor(c["canvas_bg"]), 2))
            p.setBrush(curve_col)
            p.drawEllipse(QPointF(x, py), 3.2, 3.2)
            p.setBrush(Qt.BrushStyle.NoBrush)
            # 读数胶囊
            _rounded(p, QRectF(tx - 4, ty - fm.ascent() - 1, tw, fm.height() + 1), 3,
                     QColor(c["canvas_bg"]), QColor(c["border"]))
            p.setPen(curve_col)
            p.drawText(QPointF(tx, ty), txt)


    def _draw_diff(self, p: QPainter, r: QRectF, c: dict,
                   first: int = 0, last: int | None = None) -> None:
        """差分线：两条竖线（1 琥珀 / 2 天蓝）+ 底部时间 + 右上读数面板（值1/值2/差值）。"""
        if self._diff_t is None:
            return
        ta, tb = self._diff_t
        cols = (QColor("#F59E0B"), QColor("#0EA5E9"))
        # 竖线 + 顶部序号圆标 + 底部时间胶囊
        for idx, (t, col) in enumerate(zip((ta, tb), cols)):
            x = self.t_to_px(t)
            if not (r.left() - 1 <= x <= r.right() + 1):
                continue
            x = min(max(x, r.left()), r.right())
            line_col = QColor(col)
            line_col.setAlpha(210)
            p.setPen(QPen(line_col, 1.3, Qt.PenStyle.DashLine))
            p.drawLine(QPointF(x, TOP_PAD), QPointF(x, r.bottom()))
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(col)
            p.drawEllipse(QPointF(x, TOP_PAD + 9), 7.5, 7.5)
            p.setPen(QColor("#FFFFFF"))
            p.setFont(self._font(7.5, True))
            p.drawText(QRectF(x - 7.5, TOP_PAD + 9 - 7, 15, 14),
                       Qt.AlignmentFlag.AlignCenter, str(idx + 1))
            sp = self.span_at(t)
            rel = max(0.0, t - sp.start) if sp is not None else t
            txt = f"{idx + 1} {fmt_t(rel)}s"
            font = self._font(7.5, True)
            fm = QFontMetrics(font)
            tw = fm.horizontalAdvance(txt) + 10
            th = fm.height() + 3
            tx = min(max(x - tw / 2, r.left()), max(r.left(), r.right() - tw))
            ty = r.bottom() + 1
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(col)
            p.drawRoundedRect(QRectF(tx, ty, tw, th), 3, 3)
            p.setFont(font)
            p.setPen(QColor("#FFFFFF"))
            p.drawText(QRectF(tx, ty, tw, th), Qt.AlignmentFlag.AlignCenter, txt)

        # 右上读数面板：信号名 + 值1 + 值2 + 差值
        rows = self.diff_rows()
        if last is not None and self.signals:
            names_visible = set(self.signals[max(0, first):min(len(self.signals), last)])
            rows = [row for row in rows if row[0] in names_visible]
        panel_font = self._font(8)
        pfm = QFontMetrics(panel_font)
        row_h = pfm.height() + 4
        head_txt = f"差分线  Δt = {fmt_t(abs(tb - ta))}s"
        name_w = min(130, max([pfm.horizontalAdvance(row[0]) for row in rows] + [40]))
        v_w = max([pfm.horizontalAdvance(row[1]) for row in rows] + [pfm.horizontalAdvance("值1 —")])
        v2_w = max([pfm.horizontalAdvance(row[2]) for row in rows] + [pfm.horizontalAdvance("值2 —")])
        d_w = max([pfm.horizontalAdvance(row[3]) for row in rows] + [pfm.horizontalAdvance("差值 —")])
        gap = 12
        panel_w = min(
            r.width() - 16,
            16 + name_w + gap + v_w + gap + v2_w + gap + d_w + 12,
        )
        max_rows = max(1, int((r.height() - row_h * 2 - 8) // row_h))
        shown = rows
        extra = 0
        if len(rows) > max_rows:
            shown = rows[: max(0, max_rows - 1)]
            extra = len(rows) - len(shown)
        n_rows = len(shown) + (1 if extra else 0)
        panel_h = row_h * (n_rows + 1) + 10
        px = r.right() - panel_w - 8
        py = r.top() + 8
        p.setPen(QPen(QColor(c["border"]), 1))
        p.setBrush(QColor(c["canvas_bg"]))
        p.drawRoundedRect(QRectF(px, py, panel_w, panel_h), 5, 5)
        p.setFont(panel_font)
        p.setPen(QColor(c["muted"]))
        p.drawText(QRectF(px + 8, py + 5, panel_w - 16, row_h),
                   Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, head_txt)
        base_y = py + 5 + row_h
        for ri, (name, v1, v2, dv, color) in enumerate(shown):
            ry = base_y + ri * row_h
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(color))
            p.drawEllipse(QPointF(px + 11, ry + row_h / 2), 3, 3)
            cx = px + 18
            p.setPen(QColor(c["text"]))
            p.drawText(QRectF(cx, ry, name_w, row_h),
                       Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                       _elide(name, pfm, name_w))
            cx += name_w + gap
            p.setPen(QColor(c["text"]))
            p.drawText(QRectF(cx, ry, v_w, row_h),
                       Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                       f"值1 {v1}")
            cx += v_w + gap
            p.drawText(QRectF(cx, ry, v2_w, row_h),
                       Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                       f"值2 {v2}")
            cx += v2_w + gap
            p.setPen(QColor("#F59E0B"))
            p.drawText(QRectF(cx, ry, d_w, row_h),
                       Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                       f"差值 {dv}")
        if extra:
            ry = base_y + len(shown) * row_h
            p.setPen(QColor(c["muted"]))
            p.drawText(QRectF(px + 18, ry, panel_w - 26, row_h),
                       Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                       f"… 其余 {extra} 个信号（缩放视野/减少轨数查看）")


__all__ = [
    "FileSpan", "CurveSegment", "CurveData", "SignalCurvesCanvas",
    "active_recordings", "build_file_spans", "curve_colors", "decimate_step",
    "pick_annotation_indices", "fmt_t", "fmt_v",
    "canvas_palette", "inverse_bg",
]
