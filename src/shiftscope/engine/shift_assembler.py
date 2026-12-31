"""engine.shift_assembler —— 换挡事件组装（当前档位变化驱动口径）。

口径（2026-12-31 确认）：
- 事件由「当前档有效档位的一次实际跳变」定义：from = 跳变前当前档，to = 跳变后当前档。
  档位信号里的「忽略/未标注」值不产生跳变，保持上一有效档；短于 glitch_ms 的毛刺丢弃。
- 阶段证据只用于确定事件窗口：优先取与本次跳变对应的阶段组（按轴分别成组，间隙 ≤
  event_gap_s 归为同一组），窗口 = 归属阶段首尾（含降扭/升扭；涉及空档的换挡同样
  按阶段首尾，不再硬性只取摘档或调速+进档）。
- 没有阶段证据时仍按档位识别（不再丢弃）：窗口 = [本次请求的目标档跳变时刻, 当前档
  跳变时刻]；没有目标档跳变可用时 t0 = t1。
- 没有阶段证据且窗口宽度为 0 的瞬时档位翻转（目标档/当前档同帧直接翻转，如 1档↔倒档，
  无任何换挡过程）：不列为换挡事件，也不产生平均行/异常提示。
- 有阶段动作但当前档始终没变：
  * 阶段组在文件末尾（被截断）→ 一条 done=False 的未完成事件 + UNCLOSED_EVENT，
    异常项写「未完成」，不计入平均值；
  * 在文件中途（换挡未到位/被打断）→ 不形成事件，记 PHASE_NO_GEAR_CHANGE。
- 一段连续阶段组可能跨越两次当前档跳变（1→空、空→倒）：阶段段按「首个不早于其中点的
  跳变」分配；进档/升扭这类收尾阶段若已越过跳变时刻仍归本次换挡（不甩给下一次）。
- 阶段按时间连续地组成「动作串」（跨轴合并：一个轴的动作结束、另一个轴紧接着开始
  属于同一次换挡，例如 2档↔3档 会依次变 2轴 和 4轴 两套阶段）。动作串与当前档
  跳变的对应：串内含跳变 → 按段中点分给串内各次跳变（跨 1→空→倒 连续阶段）；否则
  归到串结束后最近的下一次跳变。跳变前彼此间隔 ≤ event_gap_s 的连续动作串（进档
  重试）合并成同一次换挡；被其他轴动作隔开的两个动作串不会因为轴分组合并到一起。
- 失败标注沿用 is_failure 兼容字段（界面不提供标注入口），由 _decorate_events 计算。
"""

from __future__ import annotations

import logging
from bisect import bisect_right
from dataclasses import dataclass

from shiftscope.core import (
    KIND_PHASE,
    UNLABELLED,
    ChannelConfig,
    EngineConfig,
    PhaseSegment,
    ShiftEvent,
    ValidationIssue,
)

from .assembler import _NON_PHASE_LABELS, _decorate_events, _phase_groups
from .resolver import Resolver
from .segmenter import rle_segments

LOG = logging.getLogger(__name__)
_EPS = 1e-9

# 用户口语里「摘挡/进挡/调试」与配置标签「摘档/进档/调速」的别名
_LABEL_ALIASES = {
    "摘挡": "摘档",
    "进挡": "进档",
    "调试": "调速",
    "摘档": "摘档",
    "进档": "进档",
    "调速": "调速",
    "降扭": "降扭",
    "升扭": "升扭",
}
# 换挡收尾阶段：出现在档位切换之后时仍属于本次换挡（进档后紧接的升扭尾巴）
_TRAILING_PHASES = ("升扭",)


@dataclass(frozen=True)
class _Jump:
    t: float
    from_ord: int
    to_ord: int
    from_label: str
    to_label: str


@dataclass
class _Group:
    axis: str
    segs: list[PhaseSegment]
    t0: float
    t1: float


def _canon(label: str) -> str:
    return _LABEL_ALIASES.get(label, label)


def _neutral_ords(cfg: EngineConfig) -> set[int]:
    """空档档序号集合（默认 0；用户标注含「空档/空挡」的档位值也算）。"""
    from shiftscope.core import KIND_GEAR

    out = {0}
    for v in cfg.values:
        if v.kind == KIND_GEAR and (
            "空档" in v.label or "空挡" in v.label or v.ordinal == 0
        ):
            if v.ordinal is not None:
                out.add(int(v.ordinal))
    return out


def _effective_gears(series, resolver: Resolver, cfg: EngineConfig):
    """有效档位时间线与跳变。

    返回 (states, jumps)：
    - states: [(t_start, ordinal, label)]，忽略/未标注值保持上一有效档（不产生状态）；
      短于 glitch_ms 的毛刺段先丢弃。
    - jumps: 相邻有效档位之间的每次跳变（时刻取新档位首次出现的时刻）。
    """
    if series is None or len(series) == 0:
        return [], []
    raws = rle_segments(
        series, cfg.gap_threshold_s,
        max(float(cfg.glitch_ms), float(cfg.min_phase_ms), 1.0),
    )
    states: list[tuple[float, int, str]] = []
    jumps: list[_Jump] = []
    prev: tuple[int, str] | None = None
    for r in raws:
        if r.duration_ms < cfg.glitch_ms - _EPS:
            continue
        o = resolver.gear_ordinal(series.name, r.value)
        if o is None:
            # 忽略/未标注值：保持上一有效档；开头就没有有效档则继续等第一个有效值
            continue
        lab = resolver.gear_label(series.name, r.value)
        if prev is None:
            states.append((r.t0, o, lab))
            prev = (o, lab)
            continue
        if o != prev[0] or lab != prev[1]:
            jumps.append(_Jump(r.t0, prev[0], o, prev[1], lab))
            states.append((r.t0, o, lab))
            prev = (o, lab)
    return states, jumps


def _state_at(states, times, t: float):
    """t 时刻的有效档位（阶跃保持）；早于首个有效档返回未标注且 covered=False。"""
    if not states or t + _EPS < states[0][0]:
        return None, UNLABELLED, False
    idx = bisect_right(times, t) - 1
    idx = max(0, min(idx, len(states) - 1))
    _, o, lab = states[idx]
    return o, lab, True


def _build_bursts(phase_segs: list[PhaseSegment], tol: float) -> list[_Group]:
    """按时间把阶段段切成连续动作串（跨轴）：相邻段间隔 ≤ tol 视为同一次动作。

    与旧实现按轴分别成组不同：2档↔3档 会先变一个轴、紧接着变另一个轴，两轴的阶段
    在时间上首尾相接（间隔 0），必须合成同一串；若按轴分组会把两轴拆开并漏掉一半。
    不同换挡之间一般隔着「其他」空档（> tol），会切成两串分别归属各自的档位跳变。
    """
    ordered = sorted(phase_segs, key=lambda x: (x.t0, x.t1))
    bursts: list[_Group] = []
    cur: list[PhaseSegment] = []
    cur_t1 = 0.0
    for s in ordered:
        if cur and s.t0 - cur_t1 > tol + _EPS:
            bursts.append(_Group(
                axis="/".join(sorted({x.axis for x in cur if x.axis})),
                segs=sorted(cur, key=lambda x: (x.t0, x.t1)),
                t0=min(x.t0 for x in cur),
                t1=max(x.t1 for x in cur),
            ))
            cur = []
        cur.append(s)
        cur_t1 = max(cur_t1, s.t1) if len(cur) > 1 else s.t1
    if cur:
        bursts.append(_Group(
            axis="/".join(sorted({x.axis for x in cur if x.axis})),
            segs=sorted(cur, key=lambda x: (x.t0, x.t1)),
            t0=min(x.t0 for x in cur),
            t1=max(x.t1 for x in cur),
        ))
    bursts.sort(key=lambda g: (g.t0, g.t1))
    return bursts


def _attach_bursts(
    jumps: list[_Jump], bursts: list[_Group], chain_gap: float,
) -> tuple[dict[int, list[_Group]], set[int]]:
    """为每次当前档跳变分配阶段动作串（可多个串 / 跨轴串按跳变拆分）。

    主规则：动作串归到「串结束后最近的一次当前档跳变」；同一跳变前彼此间隔
    ≤ chain_gap 的连续串（进档重试）合并成同一次换挡，更早的孤立串留给
    PHASE_NO_GEAR_CHANGE 告警。
    补充：连续阶段串跨过尚未被任何串认领的跳变（如 1→空→倒 一段连续阶段），
    也挂到该跳变，稍后按段中点拆分。已被前面动作串认领的跳变（当前档状态更新
    滞后、下一次换挡阶段已经开始）不再抢走后一个串（避免两连换挡被并成一条）。
    """
    attached: dict[int, list[_Group]] = {i: [] for i in range(len(jumps))}
    pending: dict[int, list[_Group]] = {i: [] for i in range(len(jumps))}
    end_next: dict[int, int | None] = {}
    for g in bursts:
        nxt = next(
            (i for i, j in enumerate(jumps) if j.t >= g.t1 - _EPS), None
        )
        end_next[id(g)] = nxt
        if nxt is not None:
            pending[nxt].append(g)

    selected: dict[int, list[_Group]] = {}
    for i, lst in pending.items():
        if not lst:
            continue
        lst.sort(key=lambda g: (g.t1, g.t0))
        chosen = [lst[-1]]
        for g in reversed(lst[:-1]):
            if chosen[-1].t0 - g.t1 <= chain_gap + _EPS:
                chosen.append(g)
            else:
                break
        chosen.reverse()
        selected[i] = chosen
        for g in chosen:
            attached[i].append(g)

    for g in bursts:
        nxt = end_next[id(g)]
        for i, j in enumerate(jumps):
            if i == nxt:
                continue
            if g.t0 - _EPS <= j.t <= g.t1 + _EPS and not selected.get(i):
                attached[i].append(g)

    attached_ids = {id(g) for gs in attached.values() for g in gs}
    return attached, attached_ids


def _split_group_phases(
    jumps: list[_Jump], attachments: dict[int, list[_Group]],
) -> dict[int, list[PhaseSegment]]:
    """把动作串的段分给引用它的跳变：段中点落在哪次跳变之前（首个 >= 中点的跳变）。

    一个动作串可同时被多个跳变引用（连续阶段跨越 1→空、空→倒 两次跳变）：按中点
    拆分；只被一次跳变引用时整串归该跳变。
    """
    per_jump: dict[int, list[PhaseSegment]] = {i: [] for i in range(len(jumps))}
    refs: dict[int, list[int]] = {}
    by_id: dict[int, _Group] = {}
    for i, gs in attachments.items():
        for g in gs:
            gid = id(g)
            by_id[gid] = g
            lst = refs.setdefault(gid, [])
            if i not in lst:
                lst.append(i)
    for gid, idxs in refs.items():
        g = by_id[gid]
        idxs.sort(key=lambda i: jumps[i].t)
        if len(idxs) == 1:
            per_jump[idxs[0]].extend(g.segs)
            continue
        for s in g.segs:
            mid = (s.t0 + s.t1) / 2.0
            if _canon(s.label) in _TRAILING_PHASES:
                # 收尾阶段（升扭）若已越过本次跳变，仍归本次换挡，不甩给下一次
                before = [i for i in idxs if jumps[i].t <= mid + _EPS]
                chosen = before[-1] if before else next(
                    (i for i in idxs if jumps[i].t >= mid - _EPS), idxs[-1]
                )
            else:
                # 起始/中段阶段（降扭/摘档/调速）归「首个不早于段中点的跳变」
                chosen = next(
                    (i for i in idxs if jumps[i].t >= mid - _EPS), idxs[-1]
                )
            per_jump[chosen].append(s)
    for idxs in per_jump.values():
        idxs.sort(key=lambda s: (s.t0, s.t1))
    return per_jump


def assemble_shift_events(
    file: str,
    ch: ChannelConfig,
    cfg: EngineConfig,
    resolver: Resolver,
    issues: list[ValidationIssue],
    segs: list[PhaseSegment],
    series: dict,
    file_start: float,
    file_end: float,
) -> list[ShiftEvent]:
    """按当前档位实际变化产出换挡事件，并完成阶段归属与装饰。"""
    target = series.get(ch.target_gear_signal) if ch.target_gear_signal else None
    current = series.get(ch.current_gear_signal) if ch.current_gear_signal else None
    cur_states, C = _effective_gears(current, resolver, cfg)
    tgt_states, T = _effective_gears(target, resolver, cfg)
    cur_times = [x[0] for x in cur_states]
    tgt_times = [x[0] for x in tgt_states]
    phase_segs = [
        s for s in segs
        if s.kind == KIND_PHASE
        and (not ch.state_signal or s.source_signal == ch.state_signal)
        and _canon(s.label) not in _NON_PHASE_LABELS
    ]
    # 同一动作串内允许极短的「其他」采样抖动（短于最小阶段即视为抖动）；
    # 更长的空档则是两次换挡的分界（如 2档↔3档 连换之间约 10ms 的空档）。
    burst_tol = max(float(cfg.glitch_ms), float(cfg.min_phase_ms), 1.0) / 1000.0
    groups = _build_bursts(phase_segs, burst_tol)
    attachments, attached_ids = _attach_bursts(C, groups, cfg.event_gap_s)
    per_jump = _split_group_phases(C, attachments)
    LOG.debug(
        "换挡组装: 文件=%s 通道=%s | 当前档跳变 %d 次, 目标档跳变 %d 次, 阶段组 %d 个",
        file, ch.name, len(C), len(T), len(groups),
    )

    events: list[ShiftEvent] = []
    instant_skips: list[float] = []
    prev_end = float("-inf")  # 上一条已产出事件（或被跳过的瞬时翻转）的结束时刻
    for i, c in enumerate(C):
        sel = list(per_jump.get(i, []))
        if sel:
            t0 = min(s.t0 for s in sel)
            t1 = max(s.t1 for s in sel)
            if t0 < prev_end - _EPS:
                # 与上一条事件重叠（极高频率连换）：裁到上一条事件结束之后
                trimmed = [s for s in sel if (s.t0 + s.t1) / 2.0 >= prev_end - _EPS]
                if trimmed:
                    sel = trimmed
                    t0 = min(s.t0 for s in sel)
                    t1 = max(s.t1 for s in sel)
            ev = ShiftEvent(
                index=0, channel=ch.name, file=file, t0=t0, t1=t1,
                from_gear=c.from_label, to_gear=c.to_label, done=True,
            )
            ev.phases = sorted(sel, key=lambda s: (s.t0, s.t1))
            reason = f"当前档跳变（阶段窗口 {len(ev.phases)} 段）"
        else:
            anchors = [
                tj.t for tj in T
                if prev_end + _EPS < tj.t <= c.t + _EPS
            ]
            t0 = min(anchors) if anchors else c.t
            if c.t - t0 <= _EPS:
                # 瞬时翻转：无阶段证据且窗口宽度为 0，没有明确换挡过程，不列为事件。
                # 该次跳变对应的目标档跳变随即视为已消费，避免被下一次跳变误当作锚点。
                instant_skips.append(c.t)
                prev_end = max(prev_end, c.t)
                LOG.debug(
                    "跳过 0ms 无阶段瞬时档位翻转: %s | %s | %.3fs | %s→%s",
                    ch.name, file, c.t, c.from_label, c.to_label,
                )
                continue
            ev = ShiftEvent(
                index=0, channel=ch.name, file=file, t0=t0, t1=c.t,
                from_gear=c.from_label, to_gear=c.to_label, done=True,
            )
            reason = "当前档跳变（无阶段证据，按目标档请求→当前档切换）"
        LOG.info(
            "换挡事件判定: %s | %s | %.3f~%.3f (%.1fms) | %s→%s | %s",
            ch.name, file, ev.t0, ev.t1, ev.total_ms,
            ev.from_gear, ev.to_gear, reason,
        )
        events.append(ev)
        prev_end = ev.t1

    # 没有被任何当前档跳变消费的阶段动作串
    mid_attempts: list[_Group] = []
    for g in groups:
        if id(g) in attached_ids:
            continue
        if g.t1 >= file_end - 1e-6:
            f_ord, f_lab, f_cov = _state_at(cur_states, cur_times, g.t0)
            t_ord, t_lab, t_cov = _state_at(tgt_states, tgt_times, g.t1)
            from_label = f_lab if f_cov and f_lab != UNLABELLED else UNLABELLED
            to_label = (
                t_lab
                if (t_cov and t_lab != UNLABELLED and (f_ord is None or t_ord != f_ord))
                else UNLABELLED
            )
            ev = ShiftEvent(
                index=0, channel=ch.name, file=file, t0=g.t0, t1=g.t1,
                from_gear=from_label, to_gear=to_label, done=False,
            )
            ev.phases = sorted(g.segs, key=lambda s: (s.t0, s.t1))
            events.append(ev)
            issues.append(
                ValidationIssue(
                    "UNCLOSED_EVENT", "WARN",
                    f"文件末尾存在未完成的换挡阶段（{g.t0:.3f}~{g.t1:.3f}s，{from_label}→{to_label}），"
                    "未等到当前档切换，标为未完成且不计入平均值",
                    {"file": file, "channel": ch.name, "t0": g.t0, "t1": g.t1},
                )
            )
        else:
            mid_attempts.append(g)
    if mid_attempts:
        issues.append(
            ValidationIssue(
                "PHASE_NO_GEAR_CHANGE", "INFO",
                f"有 {len(mid_attempts)} 段阶段动作后当前档位未变化（换挡未到位/被取消），不形成事件",
                {"file": file, "channel": ch.name,
                 "times": [round(g.t0, 3) for g in mid_attempts]},
            )
        )

    if instant_skips:
        LOG.info(
            "跳过 %d 个 0ms 无阶段瞬时档位翻转（不列为换挡事件）: %s | %s",
            len(instant_skips), ch.name, file,
        )
    explained_tol = max(cfg.event_gap_s, 0.0)
    unexplained = [
        tj for tj in T
        if not any(
            ev.t0 - explained_tol - _EPS <= tj.t <= ev.t1 + explained_tol + _EPS
            for ev in events
        )
        # 被跳过的瞬时翻转是目标档与当前档同时跳变，不算「只有目标档变化」
        and not any(abs(tj.t - ts) <= explained_tol + _EPS for ts in instant_skips)
    ]
    if unexplained:
        issues.append(
            ValidationIssue(
                "TARGET_ONLY_CHANGE", "INFO",
                f"目标档有 {len(unexplained)} 次跳变未伴随当前档位变化（取消/未到位），不产生事件",
                {"file": file, "channel": ch.name,
                 "times": [round(tj.t, 3) for tj in unexplained]},
            )
        )

    events.sort(key=lambda e: (e.t0, e.t1))
    _decorate_events(events, segs, cfg, issues, file_start, file_end)
    return events
