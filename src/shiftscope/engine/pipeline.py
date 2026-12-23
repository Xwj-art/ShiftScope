"""engine.pipeline —— DefaultEngine（契约 §5 公开入口）。

逐 Recording × Channel 独立分析；输出恰好两张表：分段统计、换挡事件。
校验问题在 AnalysisResult.issues 中，由 UI 固定面板展示，并另写 xlsx「校验问题」sheet。
"""

from __future__ import annotations

import numpy as np

from shiftscope.core import (
    AnalysisResult,
    ChannelConfig,
    DataBundle,
    EngineConfig,
    KIND_PHASE,
    Recording,
    ShiftEvent,
    merge_signal_metas,
    ValidationIssue,
)
from shiftscope.core.protocols import ProgressCB

from .assembler import (
    _assign_phases,
    _decorate_events,
    assemble_events,
    finalize_events,
    split_events_by_phase_gaps,
)
from .resolver import Resolver
from .segmenter import semantic_segments
from .stats import build_event_table, build_segment_table


def _file_time_origins(bundle: DataBundle) -> dict[str, float]:
    """每个文件的最早采样时刻：输出表用它把绝对时间戳换算成文件内相对秒。"""
    origins: dict[str, float] = {}
    for rec in bundle.recordings:
        # 时间原点就是本文件最早采样，不受 0 / 负数影响
        starts = [float(m.t_min) for m in rec.catalog]
        origins[rec.file] = min(starts) if starts else 0.0
    return origins


def _channel_signals(ch: ChannelConfig) -> list[str]:
    """通道引用的全部信号（去重、保序）。"""
    names = [
        ch.current_gear_signal,
        ch.target_gear_signal,
        ch.state_signal,
        *ch.other_signals,
        *ch.abnormal_value_ranges,
    ]
    return [n for n in dict.fromkeys(names) if n]


class DefaultEngine:
    """值语义驱动的统一引擎；没有版本/模式分支。"""

    def analyze(
        self,
        bundle: DataBundle,
        config: EngineConfig,
        progress: ProgressCB | None = None,
    ) -> AnalysisResult:
        config.validate()
        issues: list[ValidationIssue] = []
        resolver = Resolver(config, issues)
        if len(bundle.recordings) > 1:
            issues.append(
                ValidationIssue("MULTI_FILE", "INFO",
                                f"共 {len(bundle.recordings)} 个文件，逐文件独立分析",
                                {"file_count": len(bundle.recordings)})
            )

        def notify(stage: str, frac: float) -> None:
            if progress is not None:
                progress(stage, max(0.0, min(1.0, frac)))

        all_events: list[ShiftEvent] = []
        all_segments = []
        string_signals: set[str] = set()
        units = [(rec, ch) for rec in bundle.recordings for ch in config.channels]
        n_units = max(1, len(units))

        for i, (rec, ch) in enumerate(units):
            missing = _missing_signals(rec, ch)
            if missing:
                for name in missing:
                    issues.append(
                        ValidationIssue("MISSING_SIGNAL", "ERROR",
                                        f"配置引用的信号 {name} 在文件 {rec.file} 中不存在，通道 {ch.name} 跳过",
                                        {"file": rec.file, "channel": ch.name, "signal": name})
                    )
                continue  # 不中断其他通道/文件

            notify("分段", (i + 0.4) / n_units)
            series = _load_series(rec, ch)
            empty = [n for n, s in series.items() if len(s) == 0]
            for n in empty:
                issues.append(
                    ValidationIssue("EMPTY_SIGNAL", "WARN",
                                    f"信号 {n} 没有采样，已跳过（文件 {rec.file}）",
                                    {"file": rec.file, "channel": ch.name, "signal": n})
                )
                series.pop(n)
            for name, s in series.items():
                if not np.issubdtype(np.asarray(s.v).dtype, np.number):
                    string_signals.add(name)
            target = series.get(ch.target_gear_signal) if ch.target_gear_signal else None
            current = series.get(ch.current_gear_signal) if ch.current_gear_signal else None
            file_start, file_end = _time_span(series)

            for name, s in series.items():
                if len(s) == 1:
                    issues.append(
                        ValidationIssue(
                            "SINGLE_SAMPLE", "INFO",
                            f"信号 {name} 只有 1 个采样，段长按 max(glitch_ms, min_phase_ms) 估计",
                            {"file": rec.file, "channel": ch.name, "signal": name},
                        )
                    )
            # 只有标注过「阶段」值的信号才可能产出阶段段；其余信号（档位/连续量/
            # 普通其他量）既不进入事件，也不进入两张表。过去对通道的全部信号逐值
            # 分段会让温度/转速等连续量产生数万条无用段和 UNLABELLED_VALUE 告警，
            # 因此这里只对阶段信号分段，并只保留阶段段。
            phase_signals = {
                v.signal for v in config.values if v.kind == KIND_PHASE
            }
            segs = []
            for name, s in series.items():
                if name not in phase_signals:
                    continue
                segs.extend(
                    seg
                    for seg in semantic_segments(
                        rec.file, ch.name, name, s, target, current, config, resolver
                    )
                    if seg.kind == KIND_PHASE
                )
            # 其他信号（当前档/目标档/other_signals）在每段 t0 时刻的值（分段统计附加列）
            other_names = [ch.current_gear_signal, ch.target_gear_signal, *ch.other_signals]
            other_names = [n for n in dict.fromkeys(other_names) if n]
            # 批量取值：每信号一次 searchsorted，替代 段数×信号数 次 value_at
            if segs:
                from .segmenter import _batch_values_at

                t0s = [seg.t0 for seg in segs]
                for oname in other_names:
                    s = series.get(oname)
                    if s is None or len(s) == 0:
                        continue
                    vals = _batch_values_at(s, t0s)
                    for seg, v in zip(segs, vals):
                        seg.extra[oname] = v
            events = assemble_events(rec.file, ch, config, resolver, issues, segs,
                                     series, file_start, file_end)
            finalize_events(events, segs, config, issues, file_start, file_end)
            # 配置了状态信号却没有归属阶段 → 只是目标档请求变化，并非真实换挡；
            # 这类事件没有阶段证据，窗口无法与分段统计对齐，直接剔除后重算邻居窗口。
            if ch.state_signal and any(not ev.phases for ev in events):
                kept = [ev for ev in events if ev.phases]
                dropped = len(events) - len(kept)
                issues.append(
                    ValidationIssue(
                        "NO_PHASE_EVENT", "INFO",
                        f"剔除 {dropped} 个无阶段段的目标档变化（无换挡证据）",
                        {"file": rec.file, "channel": ch.name, "count": dropped},
                    )
                )
                events = kept
            if ch.state_signal:
                events = split_events_by_phase_gaps(events, config, resolver, series)
                _assign_phases(events, segs, config, file_start, file_end)
                _decorate_events(events, segs, config, [], file_start, file_end)
            # 数值范围异常（阶段时长异常已在 _decorate_events 中写入）
            # + 事件窗口内其他信号首值/末值（供换挡事件表附加列）
            endpoint_names = [n for n in dict.fromkeys(ch.other_signals) if n]
            for ev in events:
                _check_value_ranges([ev], ch, series)
                for name in endpoint_names:
                    s = series.get(name)
                    if s is None or len(s) == 0:
                        continue
                    try:
                        ev.signal_endpoints[name] = (s.value_at(ev.t0), s.value_at(ev.t1))
                    except Exception:
                        continue
            notify("事件", (i + 0.8) / n_units)
            for ev in events:
                ev.index = len([e for e in all_events if e.channel == ch.name]) + 1
                all_events.append(ev)
            all_segments.extend(segs)

        # 合并元信息（真实值码表等）供输出表使用
        metas = merge_signal_metas(bundle.recordings)
        for name in sorted(string_signals):
            issues.append(
                ValidationIssue(
                    "STRING_ENUM", "INFO",
                    f"信号 {name} 是字符串枚举；出现值目录按字符串标注，"
                    "「真实值」列没有 MDF3 数值码时显示字符串本身",
                    {"signal": name},
                )
            )

        # 时间缺口提示（按 file+signal 去重）
        for f, sig in {(s.file, s.source_signal) for s in all_segments if s.spans_gap}:
            issues.append(
                ValidationIssue("TIME_GAP", "INFO", f"信号 {sig} 存在时间缺口",
                                {"file": f, "signal": sig})
            )

        notify("统计", 0.5)
        origins = _file_time_origins(bundle)
        tables = [
            build_segment_table(all_segments, config, metas, origins),
            build_event_table(all_events, config, origins, metas),
        ]
        notify("统计", 1.0)
        return AnalysisResult(
            events=all_events,
            segments=all_segments,
            stat_tables=tables,
            issues=issues,
            config_echo=config.to_dict(),
        )


def _check_value_ranges(
    events: list[ShiftEvent],
    ch: ChannelConfig,
    series: dict[str, object],
) -> None:
    """数值范围异常：事件窗口内任意采样点越界即写入异常项。

    单位随信号本身（不要求 ms）。每个信号每个越界方向只记一条，附首个越界值。
    """
    if not ch.abnormal_value_ranges or not events:
        return
    for sig, (lo, hi) in ch.abnormal_value_ranges.items():
        s = series.get(sig)
        if s is None or len(s) == 0 or (lo is None and hi is None):
            continue
        t = np.asarray(s.t, dtype=np.float64)
        v = np.asarray(s.v)
        for ev in events:
            # 事件窗口内的采样点（含左边界，右边界开区间）
            lo_idx = int(np.searchsorted(t, ev.t0, side="left"))
            hi_idx = int(np.searchsorted(t, ev.t1, side="left"))
            vals = v[lo_idx:hi_idx]
            if vals.size == 0:
                single = s.value_at(ev.t0)
                vals = np.array([single])
            try:
                nums = vals.astype(np.float64)
            except (TypeError, ValueError):
                continue
            if lo is not None:
                below = nums[nums < lo]
                if below.size:
                    ev.abnormal.append(f"{sig} {below[0]:g} < min {lo:g}")
            if hi is not None:
                above = nums[nums > hi]
                if above.size:
                    ev.abnormal.append(f"{sig} {above[0]:g} > max {hi:g}")


def _missing_signals(rec: Recording, ch: ChannelConfig) -> list[str]:
    names = set(rec.signal_names())
    return [s for s in _channel_signals(ch) if s not in names]


def _load_series(rec: Recording, ch: ChannelConfig) -> dict:
    return {n: rec.get(n) for n in _channel_signals(ch)}


def _time_span(series: dict) -> tuple[float, float]:
    usable = [s for s in series.values() if len(s) > 0]
    if not usable:
        return 0.0, 0.0
    return (min(s.t_start for s in usable), max(s.t_end for s in usable))
