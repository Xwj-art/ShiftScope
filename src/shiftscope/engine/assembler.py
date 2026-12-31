"""engine.assembler —— 统一事件组装（契约 §5.2/§5.3/§5.4）。

**没有版本/模式分支**：所有输入（目标档、当前档、状态信号）都是可选的，
一条规则链按数据实际形态自然退化：

起点 = 目标档序号变化点 ∪ 阶段段组起点（相距 < event_gap_s 合并）
终点 = min(下一事件起点, max(阶段组末段 t1, 当前档追上目标档时刻, 起点))
阶段归属 = 段中点落入相邻事件边界的中点窗口
"""

from __future__ import annotations

import numpy as np

from shiftscope.core import (
    KIND_PHASE,
    PHASE_LABELS,
    UNLABELLED,
    abnormal_key,
    ChannelConfig,
    EngineConfig,
    PhaseSegment,
    ShiftEvent,
    ValidationIssue,
    Value,
    format_value,
    norm_value,
    value_key,
)

from .resolver import Resolver

_EPS = 1e-9

#: 不是换挡阶段的标签：不进事件、不参与状态序列、不发 SHORT_PHASE
_NON_PHASE_LABELS = {"其他", "空闲", UNLABELLED}


def _phase_groups(segs: list[PhaseSegment], gap: float) -> list[list[PhaseSegment]]:
    """阶段段按间隔 ≤ gap 分组（Tep 脉冲分组语义的通用化）。"""
    ordered = sorted([s for s in segs if s.kind == KIND_PHASE], key=lambda s: (s.t0, s.t1))
    groups: list[list[PhaseSegment]] = []
    cur: list[PhaseSegment] = []
    cur_max_t1 = 0.0
    for s in ordered:
        if cur and s.t0 - cur_max_t1 > gap + _EPS:
            groups.append(cur)
            cur = []
            cur_max_t1 = 0.0
        cur.append(s)
        cur_max_t1 = max(cur_max_t1, s.t1) if len(cur) > 1 else s.t1
    if cur:
        groups.append(cur)
    return groups


def _normalized_values(v):
    """整列归一：有限数值列走向量化 round(6)，其余回退逐样本 norm_value。"""
    if isinstance(v, np.ndarray) and np.issubdtype(v.dtype, np.number) and not np.issubdtype(
        v.dtype, np.bool_
    ):
        vf = np.asarray(v, dtype=np.float64)
        if bool(np.isfinite(vf).all()):
            return np.round(vf, 6).tolist()
    return [norm_value(x) for x in v]


def _cached_ord(resolver: Resolver, signal: str, cache: dict, v):
    if v not in cache:
        cache[v] = resolver.gear_ordinal(signal, v)
    return cache[v]


def _target_changes(target, resolver: Resolver) -> list[tuple[float, int | None, str]]:
    if target is None:
        return []
    vals = _normalized_values(target.v)  # 数值或字符串枚举
    cache: dict = {}
    ords = [_cached_ord(resolver, target.name, cache, v) for v in vals]
    out: list[tuple[float, int | None, str]] = []
    for i in range(1, len(ords)):
        if ords[i] != ords[i - 1]:
            out.append((float(target.t[i]), ords[i], resolver.gear_label(target.name, vals[i])))
    return out


def _current_ords(current, resolver: Resolver) -> tuple[np.ndarray, list[int | None]]:
    if current is None:
        return np.array([], dtype=np.float64), []
    vals = _normalized_values(current.v)
    cache: dict = {}
    return current.t, [_cached_ord(resolver, current.name, cache, v) for v in vals]


def assemble_events(
    file: str,
    ch: ChannelConfig,
    cfg: EngineConfig,
    resolver: Resolver,
    issues: list[ValidationIssue],
    segs: list[PhaseSegment],
    series: dict[str, object],
    file_start: float,
    file_end: float,
) -> list[ShiftEvent]:
    """统一算法链：候选起点 → 终点 → 事件对象（阶段归属在 finalize_events）。"""
    target = series.get(ch.target_gear_signal) if ch.target_gear_signal else None
    current = series.get(ch.current_gear_signal) if ch.current_gear_signal else None
    changes = _target_changes(target, resolver)
    ct, c_ords = _current_ords(current, resolver)
    groups = _phase_groups(segs, cfg.event_gap_s)

    # ---- 候选起点合并 ----
    # 目标档变化点彼此不合并（密集换挡要各自成事件）；
    # 阶段段组起点若邻近某个目标档变化点，则并入该变化点（取更早者）。
    change_times = [c[0] for c in changes]
    starts_set: set[float] = {round(t, 9) for t in change_times}
    for g in groups:
        near = [t for t in change_times if abs(g[0].t0 - t) <= cfg.event_gap_s + _EPS]
        starts_set.add(round(min(near), 9) if near else round(g[0].t0, 9))
    starts = sorted(starts_set)

    events: list[ShiftEvent] = []
    prev_to: str | None = None
    uncovered_noted: set[str] = set()

    def note_uncovered(signal_name: str, t: float) -> None:
        """档位信号尚未开始采样：不向前外推 v[0]，档位记未标注并记一次 INFO。"""
        if signal_name not in uncovered_noted:
            uncovered_noted.add(signal_name)
            issues.append(
                ValidationIssue(
                    "GEAR_UNCOVERED", "INFO",
                    f"事件起点 t={t:.3f}s 早于档位信号 {signal_name} 的首个采样，"
                    "档位记为未标注（不向前外推）",
                    {"file": file, "channel": ch.name, "signal": signal_name, "t": t},
                )
            )

    for k, s in enumerate(starts):
        next_start = starts[k + 1] if k + 1 < len(starts) else None
        cap = next_start if next_start is not None else file_end

        # ---- to / from ----
        to_ord: int | None = None
        to_label = UNLABELLED
        for tc, oc, lc in changes:
            if tc <= s + _EPS:
                to_ord, to_label = oc, lc
        if to_ord is None and target is not None:
            if target.covered(s):
                tv = target.value_at(s)  # value_at 已返回归一值（数值或字符串）
                to_ord = resolver.gear_ordinal(target.name, tv)
                to_label = resolver.gear_label(target.name, tv)
            else:
                note_uncovered(target.name, s)

        if current is not None:
            if current.covered(s):
                cv = current.value_at(s)
                from_ord = resolver.gear_ordinal(current.name, cv)
                from_label = resolver.gear_label(current.name, cv)
            else:
                from_ord = None
                from_label = prev_to or UNLABELLED
                note_uncovered(current.name, s)
        else:
            from_ord = None
            from_label = prev_to or UNLABELLED

        if to_ord is not None and from_ord is not None and to_ord == from_ord:
            issues.append(
                ValidationIssue(
                    "DISCARDED_GEAR_JUMP", "WARN",
                    f"t={s:.3f}s 候选事件起终点同档（{from_label}），未形成事件",
                    {"file": file, "channel": ch.name, "t": s},
                )
            )
            continue

        # ---- 终点规则链 ----
        group = next(
            (g for g in groups if g[0].t0 >= s - cfg.event_gap_s - _EPS and g[0].t0 < cap - _EPS),
            None,
        )
        phase_end = max(x.t1 for x in group) if group else None
        gear_end: float | None = None
        if to_ord is not None and ct.size:
            lo = int(np.searchsorted(ct, s - _EPS, side="left"))
            hi = int(np.searchsorted(ct, cap - _EPS, side="left"))
            for i in range(lo, hi):
                if c_ords[i] == to_ord:
                    gear_end = float(ct[i])
                    break

        if phase_end is None and gear_end is None:
            end = cap  # 无任何收尾依据 → 延伸到边界，标未完成
        else:
            end = min(cap, max(s, phase_end or s, gear_end or s))
        done = (phase_end is not None or gear_end is not None) and end < cap - _EPS
        if not done and phase_end is None and gear_end is None:
            issues.append(
                ValidationIssue(
                    "UNCLOSED_EVENT", "WARN", "事件无阶段段且档位未追上，按文件边界收尾",
                    {"file": file, "channel": ch.name, "t0": s},
                )
            )
        elif next_start is not None and end >= next_start - _EPS:
            done = False

        events.append(
            ShiftEvent(
                index=len(events) + 1,
                channel=ch.name,
                file=file,
                t0=s,
                t1=end,
                from_gear=from_label,
                to_gear=to_label,
                done=done,
            )
        )
        prev_to = to_label
    return events


def _assign_phases(
    events: list[ShiftEvent],
    segs: list[PhaseSegment],
    cfg: EngineConfig,
    file_start: float,
    file_end: float,
) -> None:
    """阶段归属（中点窗口）+ 事件窗口重写；不产生 issues。"""
    phase_segs = [s for s in segs if s.kind == KIND_PHASE]
    for k, ev in enumerate(events):
        prev_t1 = events[k - 1].t1 if k > 0 else file_start
        next_t0 = events[k + 1].t0 if k + 1 < len(events) else file_end
        w0 = max((prev_t1 + ev.t0) / 2.0, ev.t0 - cfg.event_gap_s)
        w1 = min((ev.t1 + next_t0) / 2.0, ev.t1 + cfg.event_gap_s)
        assigned = sorted(
            (s for s in phase_segs if w0 - _EPS <= (s.t0 + s.t1) / 2.0 < w1 - _EPS),
            key=lambda s: (s.t0, s.t1),
        )
        # 「其他/空闲/未标注」不是换挡阶段（例如换挡结束后长时间回到 0 的静置段），
        # 不参与事件时间口径，也不进入状态序列。
        ev.phases = [s for s in assigned if s.label not in _NON_PHASE_LABELS]
        if ev.phases:
            # 事件窗口严格取归属阶段的首尾（含降扭/升扭；通用规则链口径）。
            ev.t0 = min(s.t0 for s in ev.phases)
            ev.t1 = max(s.t1 for s in ev.phases)
            ev.done = True


def _decorate_events(
    events: list[ShiftEvent],
    segs: list[PhaseSegment],
    cfg: EngineConfig,
    issues: list[ValidationIssue],
    file_start: float,
    file_end: float,
) -> None:
    """失败/重复/异常/校验；issues 可传空列表以便重算时忽略重复告警。"""
    phase_segs = [
        s for s in segs
        if s.kind == KIND_PHASE and s.label not in _NON_PHASE_LABELS
    ]
    ch_map = {c.name: c for c in cfg.channels}
    for ev in events:
        ev.failed = False
        ev.failure_reasons = []
        ev.repeated = False
        ev.repeated_detail = ""
        ev.abnormal = []
        # 失败（raw_value 可为数值或字符串枚举）
        counts: dict[tuple[str, tuple[str, Value]], int] = {}
        display: dict[tuple[str, tuple[str, Value]], str] = {}
        for s in ev.phases:
            if s.is_failure:
                vk = value_key(s.raw_value if s.raw_value is not None else 0)
                key = (s.label, vk)
                counts[key] = counts.get(key, 0) + 1
                display[key] = format_value(s.raw_value if s.raw_value is not None else 0)
        if counts:
            ev.failed = True
            ev.failure_reasons = [
                f"{lab}({display[key]}) 出现 {n} 次" for key, n in counts.items()
                for lab in (key[0],)
            ]

        # 重复段
        by_label: dict[tuple[str, str], list[PhaseSegment]] = {}
        for s in ev.phases:
            by_label.setdefault((s.axis, s.label), []).append(s)
        parts = [
            f"{axis}{lab}{i}:{round(s.duration_ms, 1):g}"
            for (axis, lab), group in by_label.items()
            if len(group) > 1
            for i, s in enumerate(sorted(group, key=lambda x: (x.t0, x.t1)), 1)
        ]
        if parts:
            ev.repeated = True
            ev.repeated_detail = ", ".join(parts)

        # 异常（阈值按通道）
        ch_cfg = ch_map.get(ev.channel)
        pair_ok = not cfg.abnormal_gear_pairs or (ev.from_gear, ev.to_gear) in cfg.abnormal_gear_pairs
        if pair_ok and ch_cfg is not None:
            sig_thresholds = ch_cfg.abnormal_signal_thresholds
            ch_thresholds = ch_cfg.abnormal_thresholds_ms

            def _threshold(signal: str | None, label: str) -> float | None:
                """阈值优先级：信号|含义 细粒度 → 通道级含义 → 通用 max_phase_ms 兜底。"""
                thr = None
                if signal:
                    thr = sig_thresholds.get(abnormal_key(signal, label))
                if thr is None:
                    thr = ch_thresholds.get(label)
                if thr is None and cfg.max_phase_ms and cfg.max_phase_ms > 0:
                    # max_phase_ms 作为未单独配置阈值时的阶段超时上限
                    thr = float(cfg.max_phase_ms)
                return thr

            for label, axis in cfg.phase_columns():
                if label in _NON_PHASE_LABELS:
                    continue
                group = [s for s in ev.phases if s.label == label and s.axis == axis]
                if not group:
                    continue
                # 阈值按「信号 → 含义」精确匹配；同一含义的不同信号互不串味。
                by_signal: dict[str, list[PhaseSegment]] = {}
                for seg in group:
                    if seg.source_signal:
                        by_signal.setdefault(seg.source_signal, []).append(seg)
                for signal, segs in by_signal.items():
                    thr = _threshold(signal, label)
                    if thr is None:
                        continue
                    total = sum(
                        max(0.0, (min(s.t1, ev.t1) - max(s.t0, ev.t0)) * 1000.0)
                        for s in segs
                    )
                    if total > thr:
                        ev.abnormal.append(
                            f"{signal}·{axis}{label} {total:.1f}ms > {thr:g}ms"
                        )
                # 没有源信号的段（合成数据）仍按通道级口径汇总
                if any(not s.source_signal for s in group):
                    thr = _threshold(None, label)
                    total = ev.phase_total_ms(label, axis)
                    if thr is not None and total is not None and total > thr:
                        ev.abnormal.append(f"{axis}{label} {total:.1f}ms > {thr:g}ms")
        if not ev.done:
            ev.abnormal.append("未完成")

        # 校验
        # 无阶段证据且窗口宽度为 0 的“瞬时档位切换”（如 1档↔倒档 同帧直接翻转）：
        # 0ms 是缺少换挡过程记录的结果而非异常短换挡，不报 SHORT_EVENT
        instant = not ev.phases and ev.t1 - ev.t0 <= 1e-9
        if ev.total_ms < cfg.min_shift_ms and not instant:
            issues.append(
                ValidationIssue("SHORT_EVENT", "WARN",
                                f"事件时长 {ev.total_ms:.1f}ms < {cfg.min_shift_ms:g}ms",
                                {"file": ev.file, "channel": ev.channel, "t0": ev.t0})
            )
        phase_sum = sum(s.duration_ms for s in ev.phases)
        # 无阶段证据的档位事件（按当前档变化识别）阶段和天然为 0，不做失配告警
        if ev.phases and abs(phase_sum - ev.total_ms) > 30.0:
            issues.append(
                ValidationIssue("PHASE_SUM_MISMATCH", "WARN",
                                f"阶段和 {phase_sum:.1f}ms 与事件时长 {ev.total_ms:.1f}ms 不符",
                                {"file": ev.file, "channel": ev.channel, "t0": ev.t0})
            )
    for s in phase_segs:
        if s.duration_ms < cfg.min_phase_ms:
            issues.append(
                ValidationIssue("SHORT_PHASE", "WARN",
                                f"阶段 {s.label} 时长 {s.duration_ms:.1f}ms < {cfg.min_phase_ms:g}ms",
                                {"file": s.file, "signal": s.source_signal, "t0": s.t0})
            )


def finalize_events(
    events: list[ShiftEvent],
    segs: list[PhaseSegment],
    cfg: EngineConfig,
    issues: list[ValidationIssue],
    file_start: float,
    file_end: float,
) -> None:
    """阶段归属（中点窗口）+ 失败/重复/异常/校验。"""
    _assign_phases(events, segs, cfg, file_start, file_end)
    _decorate_events(events, segs, cfg, issues, file_start, file_end)


def split_events_by_phase_gaps(
    events: list[ShiftEvent],
    cfg: EngineConfig,
    resolver: Resolver,
    series: dict[str, object],
) -> list[ShiftEvent]:
    """同一事件里出现两次换挡（阶段组之间有明显空档）时拆成两个事件。

    空档阈值取「最短阶段 / 毛刺」的较大者，避免把采样抖动误判成新换挡。
    """
    gap_s = max(cfg.min_phase_ms, cfg.glitch_ms) / 1000.0
    ch_map = {c.name: c for c in cfg.channels}
    out: list[ShiftEvent] = []
    for ev in events:
        ordered = sorted(ev.phases, key=lambda s: (s.t0, s.t1))
        if len(ordered) < 2:
            out.append(ev)
            continue
        groups: list[list[PhaseSegment]] = []
        cur = [ordered[0]]
        cur_max_t1 = ordered[0].t1
        for s in ordered[1:]:
            if s.t0 - cur_max_t1 >= gap_s - _EPS:
                groups.append(cur)
                cur = []
                cur_max_t1 = 0.0
            cur.append(s)
            cur_max_t1 = max(cur_max_t1, s.t1) if len(cur) > 1 else s.t1
        groups.append(cur)
        if len(groups) == 1:
            out.append(ev)
            continue
        ch = ch_map.get(ev.channel)
        for i, group in enumerate(groups):
            if i == 0:
                new_ev = ev
            else:
                t = group[0].t0
                from_label = ev.from_gear
                to_label = ev.to_gear
                if ch is not None:
                    cur_series = series.get(ch.current_gear_signal) if ch.current_gear_signal else None
                    tgt_series = series.get(ch.target_gear_signal) if ch.target_gear_signal else None
                    # 拆出的新事件起点早于档位信号首采样时保持原标签，不向前外推 v[0]
                    if cur_series is not None and cur_series.covered(t):
                        from_label = resolver.gear_label(cur_series.name, cur_series.value_at(t))
                    if tgt_series is not None and tgt_series.covered(t):
                        to_label = resolver.gear_label(tgt_series.name, tgt_series.value_at(t))
                new_ev = ShiftEvent(
                    index=ev.index, channel=ev.channel, file=ev.file,
                    t0=t, t1=group[-1].t1, from_gear=from_label, to_gear=to_label,
                )
            new_ev.phases = group
            new_ev.t0 = min(s.t0 for s in group)
            new_ev.t1 = max(s.t1 for s in group)
            out.append(new_ev)
    return out
