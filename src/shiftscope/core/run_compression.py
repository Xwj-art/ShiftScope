"""core.run_compression —— 行程压缩（默认严格无损；有损近似仅显式评估用）。

生产契约：连续信号只有两个用途——① 换挡起止时刻的精确数值；② 曲线绘图。
两者都要求精度不丢失，因此 ``SignalSeries.compressed_runs()`` / ``state_segments()``
**只返回无损行程**（严格复用 ``SignalSeries.runs()``，逐点复原与原始序列一致），
有损容差压缩绝不进入分析或曲线路径。

本模块保留的 ``approximate_runs()`` 是显式可选的有损评估算法（默认关闭），
供需要「状态段粗粒度视图」时单独调用，不参与任何业务路径：

1. 读一遍全量是必要的一次性成本：先复用 ``SignalSeries.runs()`` 的无损 RLE
   （严格 round(v, 6) 等值合并，零精度损失）。
2. **触发阈值（变化频率）**：无损段密度 > ``trigger_runs_per_s``（默认 5 段/秒）
   且无损段数 > ``min_runs``（默认 32）才进入有损压缩。离散状态、稳定连续量
   无损 RLE 已压到 0.03%~0.6%，不触发；高频抖动的连续量才触发。
3. **目标预算（时间分辨率）**：``budget = max(min_budget, ceil(duration_s * target_runs_per_s))``
   （默认 2 段/秒 ≈ 500ms 一个状态），且不超过无损段数。
4. **容差阈值 ε 的自动反解**：用稳健值域 ``R = P99 - P1`` 定上界
   ``eps_max = max(eps_floor, max_range_frac * R)``（默认 5%），在
   ``[eps_floor, eps_max]`` 上几何二分，求「使摆动门限段数 ≤ budget 的最小 ε」。
   ε 随信号单位/量纲/工况自适应，无需按信号手调。
5. **摆动门限（Swinging Door Trending, SDT）**：从段首维护窗口 ``[lo, hi]``，
   加入新采样后窗口宽 > ``2ε`` 时先关段（已关段窗口宽 ≤ 2ε），以窗口内
   **最接近中值的真实采样值**作为代表值（段内任意采样与代表值偏差 ≤ 2ε），
   触发点开启新段。相比固定 anchor 死区，对斜坡/缓慢漂移压缩率更高。

环境变量（仅影响显式 ``approximate_runs()``，不影响无损默认路径）：
    SHIFTSCOPE_COMPRESS_TRIGGER_RPS    触发频率阈值（默认 5）
    SHIFTSCOPE_COMPRESS_TARGET_RPS     目标段频率（默认 2）
    SHIFTSCOPE_COMPRESS_MAX_RANGE_FRAC ε 上限占稳健值域比例（默认 0.05）
"""

from __future__ import annotations

import logging
import math
import os
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

import numpy as np

from .values import Value

if TYPE_CHECKING:  # pragma: no cover
    from .models import SignalSeries

LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class CompressionConfig:
    """行程压缩参数（阈值由算法按信号特征自动计算，这里只给策略边界）。"""

    enabled: bool = False             # 有损近似默认关闭；生产路径一律严格无损
    trigger_runs_per_s: float = 5.0   # 无损段密度超过此值才压缩
    min_runs: int = 32                # 无损段数太少时不压缩
    target_runs_per_s: float = 2.0    # 压缩后目标段密度（约 500ms/段）
    min_budget: int = 16              # 段数预算下限
    max_range_frac: float = 0.05      # ε 上限 = 5% 稳健值域 (P99-P1)
    min_range_frac: float = 0.001     # ε 搜索下界 = 0.1% 稳健值域
    eps_floor: float = 1e-6           # 与 norm_value 的 6 位小数契约对齐
    bisect_steps: int = 6             # 几何二分次数（区间比 ≤50 → 精度 ~6.5%）

    @classmethod
    def from_env(cls) -> "CompressionConfig":
        def _float(key: str, default: float) -> float:
            try:
                return float(os.environ.get(key, default))
            except ValueError:
                return default

        enabled = os.environ.get("SHIFTSCOPE_COMPRESS_CONTINUOUS", "0").strip().lower() not in (
            "0", "false", "no", "off"
        )
        return cls(
            enabled=enabled,
            trigger_runs_per_s=_float("SHIFTSCOPE_COMPRESS_TRIGGER_RPS", 5.0),
            target_runs_per_s=_float("SHIFTSCOPE_COMPRESS_TARGET_RPS", 2.0),
            max_range_frac=_float("SHIFTSCOPE_COMPRESS_MAX_RANGE_FRAC", 0.05),
        )


@dataclass(frozen=True)
class CompressedRuns:
    """行程压缩结果。

    ``starts`` 为段首采样索引（与 ``SignalSeries.runs()`` 同构：相邻段共享
    时间边界，第 k 段自 ``t[starts[k]]`` 到 ``t[starts[k+1]]``，末段到
    信号末端），``values`` 为各段代表值（真实出现过的采样值）。
    """

    starts: np.ndarray
    values: list[Value]
    eps: float = 0.0
    lossless_runs: int = 0
    trigger_runs_per_s: float = 0.0
    budget: int = 0
    max_error: float = 0.0
    approx: bool = False
    budget_met: bool = True
    elapsed_s: float = 0.0
    reason: str = ""

    @property
    def n_runs(self) -> int:
        return int(self.starts.size)

    def state_segments(self, t: np.ndarray, last_interval: float = 0.0) -> list[tuple[float, float, Value]]:
        """展开成「(起始时间, 终止时间, 信号值)」三元组视图。"""
        n = len(t)
        ends = np.append(self.starts[1:], n)
        out: list[tuple[float, float, Value]] = []
        last_t = float(t[-1]) if n else 0.0
        for s, e, v in zip(self.starts.tolist(), ends.tolist(), self.values):
            t1 = float(t[e]) if e < n else last_t + last_interval
            out.append((float(t[s]), t1, v))
        return out


def _sdt_starts(xs: list[float], eps: float) -> list[int]:
    """摆动门限：只求段首索引（二分阶段用，避免构造代表值/误差）。"""
    starts = [0]
    lo = hi = xs[0]
    two_eps = 2.0 * eps
    for i in range(1, len(xs)):
        x = xs[i]
        if x > hi:
            hi = x
        elif x < lo:
            lo = x
        if hi - lo > two_eps:
            starts.append(i)
            lo = hi = x
    return starts


def _sdt_compress(vf: np.ndarray, xs: list[float], eps: float) -> tuple[np.ndarray, list[float], float]:
    """摆动门限最终扫描：返回 (starts, 代表值, 实测最大偏差)。

    关段时窗口 [lo, hi] 的宽度 ≤ 2ε；代表值取段内最接近窗口中值 (lo+hi)/2 的
    真实采样值，因此段内任意采样与代表值偏差 ≤ 2ε，且代表值一定是实测值。
    """
    n = vf.size
    starts = [0]
    reps: list[float] = []
    lo = hi = xs[0]
    two_eps = 2.0 * eps
    seg_start = 0
    max_error = 0.0
    for i in range(1, n):
        x = xs[i]
        if x > hi:
            hi = x
        elif x < lo:
            lo = x
        if hi - lo > two_eps:
            seg = vf[seg_start:i]
            mid = 0.5 * (lo + hi)
            rep = float(seg[int(np.argmin(np.abs(seg - mid)))])
            err = float(np.max(np.abs(seg - rep)))
            if err > max_error:
                max_error = err
            reps.append(round(rep, 6))
            starts.append(i)
            lo = hi = x
            seg_start = i
    seg = vf[seg_start:n]
    mid = 0.5 * (lo + hi)
    rep = float(seg[int(np.argmin(np.abs(seg - mid)))])
    err = float(np.max(np.abs(seg - rep)))
    if err > max_error:
        max_error = err
    reps.append(round(rep, 6))
    return np.asarray(starts, dtype=np.int64), reps, max_error


def _lossless_result(starts: np.ndarray, values: list, reason: str) -> CompressedRuns:
    return CompressedRuns(
        starts=starts,
        values=values,
        eps=0.0,
        lossless_runs=int(starts.size),
        budget=int(starts.size),
        max_error=0.0,
        approx=False,
        budget_met=True,
        reason=reason,
    )


def lossless_compressed_runs(series: "SignalSeries") -> CompressedRuns:
    """严格无损行程压缩：逐点复原与原始序列完全一致，零误差。

    仅复用 ``SignalSeries.runs()`` 的等值行程缓存，不额外扫全量采样；
    供换挡端点数值、曲线等要求精度的场景使用。
    """
    starts, values = series.runs()
    return CompressedRuns(
        starts=starts,
        values=values,
        eps=0.0,
        lossless_runs=int(starts.size),
        budget=int(starts.size),
        max_error=0.0,
        approx=False,
        budget_met=True,
        reason="lossless_rle",
    )


def approximate_runs(
    series: "SignalSeries",
    cfg: CompressionConfig | None = None,
) -> CompressedRuns:
    """显式有损近似压缩（仅评估用，不参与分析/曲线）。

    仅对「有限数值 + 高频变化」信号启用有损近似；离散状态、字符串枚举、含
    NaN/Inf 的信号回退无损 RLE，误差严格为 0。
    """
    if cfg is None:
        cfg = CompressionConfig.from_env()
    t0 = time.perf_counter()
    starts, values = series.runs()
    n_runs = int(starts.size)
    n = len(series)
    if n == 0 or not cfg.enabled:
        return _lossless_result(starts, values, "disabled" if not cfg.enabled else "empty")
    v = series.v
    if not (np.issubdtype(v.dtype, np.number) and not np.issubdtype(v.dtype, np.bool_)):
        return _lossless_result(starts, values, "non_numeric")
    vf = np.round(np.asarray(v, dtype=np.float64), 6)
    if not bool(np.isfinite(vf).all()):
        return _lossless_result(starts, values, "non_finite")
    if n_runs <= cfg.min_runs:
        return _lossless_result(starts, values, "few_runs")

    duration = float(series.t[-1] - series.t[0])
    if duration <= 0:
        return _lossless_result(starts, values, "zero_duration")
    density = n_runs / duration
    if density <= cfg.trigger_runs_per_s:
        return _lossless_result(starts, values, "below_trigger")

    budget = min(n_runs, max(cfg.min_budget, int(math.ceil(duration * cfg.target_runs_per_s))))
    p1, p99 = np.percentile(vf, [1.0, 99.0])
    robust_range = float(p99 - p1)
    eps_max = max(cfg.eps_floor, cfg.max_range_frac * robust_range)
    if eps_max <= cfg.eps_floor:
        return _lossless_result(starts, values, "zero_range")
    # 低于 0.1% 稳健值域的容差对「状态段」没有实际意义（只会保留噪声抖动），
    # 把下界抬到该值可把二分区间比压到 50 以内，6 次迭代即可收敛到 ~6.5%。
    eps_min = min(eps_max, max(cfg.eps_floor, cfg.min_range_frac * robust_range))
    xs = vf.tolist()

    # 几何二分求使段数 <= budget 的最小 ε（对数尺度，适合跨量纲）
    lo, hi = eps_min, eps_max
    best_eps = eps_max
    for _ in range(max(1, cfg.bisect_steps)):
        mid = math.sqrt(lo * hi)
        if len(_sdt_starts(xs, mid)) > budget:
            lo = mid
        else:
            hi = mid
            best_eps = mid
    final_starts, final_values, max_error = _sdt_compress(vf, xs, best_eps)
    # 极端情况下二分末点仍在预算外，取实际 ε_max 的结果，绝不比无损差
    if final_starts.size > n_runs:
        return _lossless_result(starts, values, "fallback_lossless")
    budget_met = final_starts.size <= budget
    elapsed = time.perf_counter() - t0
    LOG.info(
        "行程压缩: 信号=%s | 采样=%d 无损段=%d → 压缩段=%d (%.1f%%) | "
        "触发密度=%.1f段/s | 目标预算=%d | ε=%.6g | 最大偏差=%.6g | "
        "预算达成=%s | 耗时=%.3fs",
        series.name, n, n_runs, final_starts.size, final_starts.size / max(n, 1) * 100.0,
        density, budget, best_eps, max_error, budget_met, elapsed,
    )
    return CompressedRuns(
        starts=final_starts,
        values=final_values,
        eps=best_eps,
        lossless_runs=n_runs,
        trigger_runs_per_s=density,
        budget=budget,
        max_error=max_error,
        approx=True,
        budget_met=budget_met,
        elapsed_s=elapsed,
        reason="adaptive_sdt" if budget_met else "eps_cap",
    )
