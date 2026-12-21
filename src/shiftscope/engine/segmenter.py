"""engine.segmenter —— 等值分段 + 贴用户值语义（契约 §5.1）。

- 段结束 = 下一跳变点；末段结束 = 末采样时刻 + 末采样间隔
- 段内相邻采样间隔 > gap_threshold_s → spans_gap
- 段 < glitch_ms → 丢弃（不进分段统计表、不进事件）
- 每段贴 cfg.value_def(signal, value) 的用户语义；未标注 → ignore + "未标注"
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from shiftscope.core import (
    KIND_GEAR,
    KIND_IDLE,
    KIND_IGNORE,
    KIND_PHASE,
    UNLABELLED,
    EngineConfig,
    PhaseSegment,
    SignalSeries,
    Value,
    kind_cn,
    norm_value,
    value_key,
)

from .resolver import Resolver


@dataclass
class RawSegment:
    """一段等值原始段（尚未贴语义）。"""

    t0: float
    t1: float
    value: Value
    spans_gap: bool = False

    @property
    def duration_ms(self) -> float:
        return (self.t1 - self.t0) * 1000.0


def rle_segments(
    series: SignalSeries,
    gap_threshold_s: float,
    single_sample_ms: float = 1.0,
) -> list[RawSegment]:
    """对信号做等值分段。空信号返回空列表；单采样信号给一个名义时长。"""
    n = len(series)
    if n == 0:
        return []
    t = series.t
    # 逐样本归一成 Value；用 value_key 判定跳变（兼容数值与字符串枚举）
    keys = [value_key(norm_value(raw)) for raw in series.v]
    starts = [0] + [i for i in range(1, n) if keys[i] != keys[i - 1]]
    vals = [norm_value(raw) for raw in series.v]
    # 单采样信号没有下一个采样可定义结束时刻，给一个名义时长，避免被静默丢弃。
    last_interval = (
        float(t[-1] - t[-2]) if n >= 2 else max(0.0, float(single_sample_ms)) / 1000.0
    )
    out: list[RawSegment] = []
    for k, s in enumerate(starts):
        e = int(starts[k + 1]) if k + 1 < len(starts) else n
        if e < n:
            t1 = float(t[e])
            ts = t[s : e + 1]
        else:
            t1 = float(t[-1]) + last_interval
            ts = t[s:n]
        spans = bool(ts.size >= 2 and np.any(np.diff(ts) > gap_threshold_s))
        out.append(RawSegment(t0=float(t[s]), t1=t1, value=vals[s], spans_gap=spans))
    return out


def _segment_kind_label(vd, cfg: EngineConfig) -> tuple[str, str, str, bool]:
    """返回 (phase, label, kind, is_failure)。"""
    if vd is None:
        return KIND_IGNORE, UNLABELLED, KIND_IGNORE, False
    kind = vd.kind
    label = vd.label or kind_cn(kind) or UNLABELLED
    phase = vd.label if kind == KIND_PHASE and vd.label else kind_cn(kind)
    return phase, label, kind, bool(vd.is_failure and kind == KIND_PHASE)


def semantic_segments(
    file: str,
    channel: str,
    signal: str,
    series: SignalSeries,
    target_series: SignalSeries | None,
    current_series: SignalSeries | None,
    cfg: EngineConfig,
    resolver: Resolver,
) -> list[PhaseSegment]:
    """一个信号 → 全部语义段（分段统计表的数据源）。"""
    segs: list[PhaseSegment] = []
    single_sample_ms = max(float(cfg.glitch_ms), float(cfg.min_phase_ms), 1.0)
    for rs in rle_segments(series, cfg.gap_threshold_s, single_sample_ms):
        if rs.duration_ms < cfg.glitch_ms:
            continue
        vd = resolver.value_def(signal, rs.value)
        phase, label, kind, is_failure = _segment_kind_label(vd, cfg)
        axis = vd.axis if vd else ""
        segs.append(
            PhaseSegment(
                phase=phase,
                axis=axis,
                channel=channel,
                file=file,
                t0=rs.t0,
                t1=rs.t1,
                source_signal=signal,
                raw_value=rs.value,
                label=label,
                kind=kind,
                target_gear=(
                    resolver.gear_label(target_series.name, target_series.value_at(rs.t0))
                    if target_series is not None
                    else ""
                ),
                current_gear=(
                    resolver.gear_label(current_series.name, current_series.value_at(rs.t0))
                    if current_series is not None
                    else ""
                ),
                spans_gap=rs.spans_gap,
                is_failure=is_failure,
            )
        )
    return segs
