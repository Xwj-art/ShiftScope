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
    """对信号做等值分段。空信号返回空列表；单采样信号给一个名义时长。

    数值信号（有限值）走向量化快路径：norm_value(float) 即 round(f, 6)，
    用 round 后的 diff 一次找出全部跳变点，避免逐样本 Python 循环
    （真实日志 887k 采样 × 逐样本 norm_value 是引擎最大热点）。
    含 NaN/Inf 或字符串枚举的信号回退逐样本路径（语义与快路径一致）。
    """
    n = len(series)
    if n == 0:
        return []
    # 无损行程压缩缓存（SignalSeries.runs）：等值段只算一次；
    # 同一信号再次分析/调阈值时直接复用，避免重复扫全量采样。
    starts, seg_vals = series.runs()
    return _build_segments(series, series.t, starts, seg_vals,
                           gap_threshold_s, single_sample_ms, n)


def _build_segments(series, t, starts, seg_vals, gap_threshold_s, single_sample_ms, n):
    """由段首索引与段值构造 RawSegment 列表（向量化路径共用）。

    时间缺口判定一次性算好（前缀和），避免每段都调用 np.diff/np.any
    （6.4 万段 × 两次 numpy 小数组调用曾是主要开销）。
    """
    last_interval = (
        float(t[-1] - t[-2]) if n >= 2 else max(0.0, float(single_sample_ms)) / 1000.0
    )
    ends = np.append(starts[1:], n)
    # gap_prefix[k] = t[1..k] 之间超过阈值的间隔数；段 [s, e) 的缺口数即差
    gap_prefix = np.zeros(n, dtype=np.int64)
    if n >= 2:
        np.cumsum(np.diff(t) > gap_threshold_s, out=gap_prefix[1:])
    last_prefix = int(gap_prefix[-1])
    last_t = float(t[-1])
    tt = t
    out: list[RawSegment] = []
    append = out.append
    vals = seg_vals.tolist() if hasattr(seg_vals, "tolist") else seg_vals
    for s, e, v in zip(starts.tolist(), ends.tolist(), vals):
        if e < n:
            t1 = float(tt[e])
            prefix_at_e = int(gap_prefix[e])
        else:
            t1 = last_t + last_interval
            prefix_at_e = last_prefix
        append(
            RawSegment(
                t0=float(tt[s]),
                t1=t1,
                value=float(v) if isinstance(v, (int, float, np.number)) else v,
                spans_gap=prefix_at_e - int(gap_prefix[s]) > 0,
            )
        )
    return out


def _build_segments_slow(series, t, gap_threshold_s, single_sample_ms, n):
    """逐样本路径：字符串枚举/含 NaN/Inf 的数值信号（保留原始语义）。"""
    keys = [value_key(norm_value(raw)) for raw in series.v]
    starts = [0] + [i for i in range(1, n) if keys[i] != keys[i - 1]]
    vals = [norm_value(raw) for raw in series.v]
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


def _batch_values_at(series: SignalSeries, t0s) -> list:
    """批量阶跃保持取值：对一组时刻返回归一值（等价逐个 value_at，向量化）。

    value_at 语义：searchsorted(t, ts, "right") - 1，再 norm_value；
    但**早于首采样的时刻返回 None**（不向前外推 v[0]），与输出表缺失占位一致。
    数值且全有限时 round(raw, 6) 向量化；否则逐元素 norm_value 兜底。
    6.4 万段 × 逐次 value_at（searchsorted+norm_value）是引擎热点，批量后
    一次 searchsorted + 一次 round。
    """
    ts = np.asarray(t0s, dtype=np.float64)
    if ts.size == 0:
        return []
    if series.t.size == 0:
        return [None] * int(ts.size)
    idx = np.searchsorted(series.t, ts, side="right") - 1
    covered = (idx >= 0) & (ts >= float(series.t[0]))
    assert np.array_equal(covered, ts >= float(series.t[0])), "覆盖判定必须与首采样一致"
    idx_safe = np.where(covered, idx, 0)
    raw = series.v[idx_safe]
    is_numeric = np.issubdtype(series.v.dtype, np.number) and not np.issubdtype(
        series.v.dtype, np.bool_
    )
    if is_numeric:
        rf = np.asarray(raw, dtype=np.float64)
        if bool(np.isfinite(rf).all()):
            vals = np.round(rf, 6).tolist()
        else:
            vals = [norm_value(x) for x in raw]
    else:
        vals = [norm_value(x) for x in raw]
    if bool(covered.all()):
        return vals
    return [v if ok else None for v, ok in zip(vals, covered.tolist())]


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
    raws = rle_segments(series, cfg.gap_threshold_s,
                        max(float(cfg.glitch_ms), float(cfg.min_phase_ms), 1.0))
    if not raws:
        return []
    # 批量预取目标档/当前档在每段 t0 的归一值，避免逐段 value_at 调用
    t0s = [rs.t0 for rs in raws]
    tgt_vals = _batch_values_at(target_series, t0s) if target_series is not None else None
    cur_vals = _batch_values_at(current_series, t0s) if current_series is not None else None

    segs: list[PhaseSegment] = []
    # 局部缓存：段值重复率很高（连续信号唯一值远少于段数），且 rs.value / 批量
    # 取值已是归一值，可直接当缓存 key，避免每个段重复走 resolver 的 norm_value。
    vd_cache: dict = {}
    tgt_labels: dict = {}
    cur_labels: dict = {}
    missing = object()
    value_def = resolver.value_def
    gear_label = resolver.gear_label
    tgt_name = target_series.name if target_series is not None else ""
    cur_name = current_series.name if current_series is not None else ""
    for i, rs in enumerate(raws):
        if rs.duration_ms < cfg.glitch_ms:
            continue
        v = rs.value
        meta = vd_cache.get(v, missing)
        if meta is missing:
            vd = value_def(signal, v)
            phase, label, kind, is_failure = _segment_kind_label(vd, cfg)
            meta = (phase, label, kind, is_failure, vd.axis if vd else "")
            vd_cache[v] = meta
        phase, label, kind, is_failure, axis = meta
        if target_series is not None:
            tv = tgt_vals[i]
            if tv is None:
                # 阶段早于目标档信号首采样：档位未知，留空（输出表显示 "/"）
                target_gear = ""
            else:
                target_gear = tgt_labels.get(tv, missing)
                if target_gear is missing:
                    target_gear = gear_label(tgt_name, tv)
                    tgt_labels[tv] = target_gear
        else:
            target_gear = ""
        if current_series is not None:
            cv = cur_vals[i]
            if cv is None:
                current_gear = ""
            else:
                current_gear = cur_labels.get(cv, missing)
                if current_gear is missing:
                    current_gear = gear_label(cur_name, cv)
                    cur_labels[cv] = current_gear
        else:
            current_gear = ""
        segs.append(
            PhaseSegment(
                phase=phase,
                axis=axis,
                channel=channel,
                file=file,
                t0=rs.t0,
                t1=rs.t1,
                source_signal=signal,
                raw_value=v,
                label=label,
                kind=kind,
                target_gear=target_gear,
                current_gear=current_gear,
                spans_gap=rs.spans_gap,
                is_failure=is_failure,
            )
        )
    return segs
