"""按用户口径的换挡事件组装规则回归测试。

覆盖：摘档开始/进档结束、进档失败重试、第二次目标档跳变（新摘档拆分 /
无新摘档合并）、涉及空档的特例、1→倒档按当前档是否经过空档拆分。
"""
from __future__ import annotations

import numpy as np

from shiftscope.core import (
    KIND_GEAR,
    KIND_PHASE,
    PhaseSegment,
    SignalSeries,
    ValueDef,
    ChannelConfig,
    EngineConfig,
)
from shiftscope.engine.pipeline import DefaultEngine
from shiftscope.core import DataBundle, Recording, SignalMeta

STEP = "St"
TGT = "Tgt"
CUR = "Cur"


def _cfg():
    values = [
        ValueDef(TGT, -1, KIND_GEAR, "倒档", ordinal=-1),
        ValueDef(TGT, 0, KIND_GEAR, "空档", ordinal=0),
        ValueDef(TGT, 1, KIND_GEAR, "1档", ordinal=1),
        ValueDef(TGT, 2, KIND_GEAR, "2档", ordinal=2),
        ValueDef(TGT, 3, KIND_GEAR, "3档", ordinal=3),
        ValueDef(CUR, -1, KIND_GEAR, "倒档", ordinal=-1),
        ValueDef(CUR, 0, KIND_GEAR, "空档", ordinal=0),
        ValueDef(CUR, 1, KIND_GEAR, "1档", ordinal=1),
        ValueDef(CUR, 2, KIND_GEAR, "2档", ordinal=2),
        ValueDef(CUR, 3, KIND_GEAR, "3档", ordinal=3),
        ValueDef(STEP, "摘档", KIND_PHASE, "摘档"),
        ValueDef(STEP, "调速", KIND_PHASE, "调速"),
        ValueDef(STEP, "进档", KIND_PHASE, "进档"),
        ValueDef(STEP, "空闲", KIND_PHASE, "其他"),
    ]
    return EngineConfig(
        channels=[ChannelConfig("桥", current_gear_signal=CUR,
                                target_gear_signal=TGT, state_signal=STEP)],
        values=values,
        event_gap_s=0.5, glitch_ms=1.0, min_shift_ms=10.0, min_phase_ms=5.0,
    )


def _series(name, points, dtype=float):
    t = np.array([p[0] for p in points], dtype=np.float64)
    v = np.array([p[1] for p in points], dtype=object if dtype is object else np.float64)
    return SignalSeries(name, t, v)


def _phase_series(phase_pts):
    """[(t0, t1, label)] → 阶跃保持字符串序列（间隙填「空闲」）。"""
    ordered = sorted(phase_pts, key=lambda p: p[0])
    marks: dict[float, str] = {}
    for i, (t0, t1, label) in enumerate(ordered):
        marks[t0] = label
        nxt = ordered[i + 1][0] if i + 1 < len(ordered) else None
        if nxt is None or abs(nxt - t1) > 1e-9:
            marks[t1] = "空闲"
    ts = sorted(marks)
    return SignalSeries(
        STEP, np.array(ts, dtype=np.float64),
        np.array([marks[t] for t in ts], dtype=object),
    )


def _run(target_pts, current_pts, phase_pts, cfg=None):
    """phase_pts: [(t0, t1, label)]，返回 (events, segments)。"""
    cfg = cfg or _cfg()
    series = {
        TGT: _series(TGT, target_pts),
        CUR: _series(CUR, current_pts),
        STEP: _phase_series(phase_pts),
    }
    catalog = [
        SignalMeta(name=s.name, sample_count=len(s), t_min=s.t_start, t_max=s.t_end,
                   observed_values=tuple(sorted(set(str(x) for x in s.v))))
        for s in series.values()
    ]
    rec = Recording("synthetic.csv", "csv", tuple(catalog), series=series)
    result = DefaultEngine().analyze(DataBundle([rec]), cfg)
    return result.events, result.segments, result.issues


def test_non_neutral_uses_disengage_start_and_engage_end():
    """非空档目标跳变：摘档开始为起点、进档结束为终点（降扭/空闲不参与）。"""
    events, _segs, _issues = _run(
        [(0.0, 1), (1.0, 2)],
        [(0.0, 1), (2.0, 2)],
        [(0.0, 0.85, "空闲"), (0.85, 1.0, "空闲"),
         (1.0, 1.1, "摘档"), (1.1, 1.8, "调速"), (1.8, 2.0, "进档"),
         (2.0, 3.0, "空闲")],
    )
    assert len(events) == 1
    ev = events[0]
    assert (ev.t0, ev.t1) == (1.0, 2.0)
    assert (ev.from_gear, ev.to_gear) == ("1档", "2档")
    assert [s.label for s in ev.phases] == ["摘档", "调速", "进档"]


def test_engage_retry_stays_one_event():
    """进档结束后目标/当前档未跳变，但调速与进档重复 → 上次进档失败重试，仍一次事件。"""
    events, _segs, _issues = _run(
        [(0.0, 1), (0.5, 2)],
        [(0.0, 1)] + [(3.0, 2)],
        [(0.5, 0.7, "摘档"),
         (0.7, 0.9, "调速"), (0.9, 1.0, "进档"), (1.0, 1.1, "空闲"),
         (1.1, 1.3, "调速"), (1.3, 1.4, "进档"), (1.4, 1.5, "空闲"),
         (1.5, 1.9, "调速"), (1.9, 2.0, "进档"), (2.0, 3.0, "空闲")],
    )
    assert len(events) == 1
    assert (events[0].t0, events[0].t1) == (0.5, 2.0)
    assert (events[0].from_gear, events[0].to_gear) == ("1档", "2档")
    assert events[0].repeated is True


def test_second_target_jump_with_new_disengage_makes_two_events():
    """第二次目标档跳变 + 当前档未跳变 + 新摘档 → 开启第二个换挡事件。"""
    events, _segs, _issues = _run(
        [(0.0, 1), (0.5, 2), (3.0, 3)],
        [(0.0, 1), (1.0, 2), (4.0, 3)],
        [(0.5, 0.7, "摘档"), (0.7, 0.9, "调速"), (0.9, 1.0, "进档"),
         (1.0, 2.9, "空闲"),
         (3.0, 3.2, "摘档"), (3.2, 3.8, "调速"), (3.8, 4.0, "进档")],
    )
    assert len(events) == 2
    assert [(e.t0, e.t1) for e in events] == [(0.5, 1.0), (3.0, 4.0)]
    assert [(e.from_gear, e.to_gear) for e in events] == [
        ("1档", "2档"), ("2档", "3档")
    ]


def test_second_target_jump_without_new_disengage_merges_to_final_gear():
    """目标档 1→2→3、当前档直接 1→3（无新摘档）→ 合并为一次 1→3。"""
    events, _segs, _issues = _run(
        [(0.0, 1), (0.5, 2), (1.2, 3)],
        [(0.0, 1), (1.6, 3)],
        [(0.5, 0.7, "摘档"), (0.7, 1.0, "调速"), (1.0, 1.1, "进档"),
         (1.1, 1.3, "调速"), (1.3, 1.6, "进档")],
    )
    assert len(events) == 1
    assert (events[0].t0, events[0].t1) == (0.5, 1.6)
    assert (events[0].from_gear, events[0].to_gear) == ("1档", "3档")


def test_into_neutral_only_disengage():
    """1档→空档：只看摘档这一段。"""
    events, _segs, _issues = _run(
        [(0.0, 1), (0.5, 0)],
        [(0.0, 1), (0.8, 0)],
        [(0.4, 0.5, "空闲"), (0.5, 0.65, "摘档"), (0.65, 0.8, "空闲")],
    )
    assert len(events) == 1
    assert (events[0].t0, events[0].t1) == (0.5, 0.65)
    assert (events[0].from_gear, events[0].to_gear) == ("1档", "空档")
    assert [s.label for s in events[0].phases] == ["摘档"]


def test_from_neutral_only_speed_and_engage():
    """空档→1档：只看调速+进档。"""
    events, _segs, _issues = _run(
        [(0.0, 0), (0.3, 1)],
        [(0.0, 0), (0.8, 1)],
        [(0.3, 0.4, "空闲"), (0.4, 0.55, "调速"),
         (0.55, 0.8, "进档"), (0.8, 1.0, "空闲")],
    )
    assert len(events) == 1
    assert (events[0].t0, events[0].t1) == (0.4, 0.8)
    assert (events[0].from_gear, events[0].to_gear) == ("空档", "1档")
    assert [s.label for s in events[0].phases] == ["调速", "进档"]


def test_1_to_reverse_via_neutral_current_gear_splits_two():
    """1档→倒档且当前档经过空档 → 视为两次换挡。"""
    events, _segs, _issues = _run(
        [(0.0, 1), (0.5, -1)],
        [(0.0, 1), (0.7, 0), (1.4, -1)],
        [(0.5, 0.7, "摘档"), (0.7, 1.2, "调速"), (1.2, 1.4, "进档")],
    )
    assert len(events) == 2
    assert [(e.from_gear, e.to_gear) for e in events] == [
        ("1档", "空档"), ("空档", "倒档")
    ]


def test_1_to_reverse_without_neutral_current_gear_is_one():
    """1档→倒档且当前档直接跳变不经过空档 → 视为一次 1→倒。"""
    events, _segs, _issues = _run(
        [(0.0, 1), (0.5, -1)],
        [(0.0, 1), (1.4, -1)],
        [(0.5, 0.7, "摘档"), (0.7, 1.2, "调速"), (1.2, 1.4, "进档")],
    )
    assert len(events) == 1
    assert (events[0].from_gear, events[0].to_gear) == ("1档", "倒档")


def test_neutral_retarget_mid_shift_merges_to_one_event():
    """空档→8档→1档（前一目标未到达、当前档最终到 1 档）只算一次 空档→1档，阶段按首尾全取。"""
    cfg = _cfg()
    cfg.values = [*cfg.values, ValueDef(TGT, 8, KIND_GEAR, "8档", ordinal=8)]
    events, _segs, _issues = _run(
        [(0.0, 0), (1.0, 8), (1.1, 1)],
        [(0.0, 0), (1.305, 1)],  # 进档结束(1.3)比当前档更新晚几毫秒
        [(0.0, 1.0, "空闲"),
         (1.0, 1.01, "摘档"), (1.01, 1.2, "调速"), (1.2, 1.3, "进档"),
         (1.3, 2.0, "空闲")],
        cfg=cfg,
    )
    assert len(events) == 1
    ev = events[0]
    assert (ev.t0, ev.t1) == (1.0, 1.3)
    assert (ev.from_gear, ev.to_gear) == ("空档", "1档")
    assert [s.label for s in ev.phases] == ["摘档", "调速", "进档"]


def test_later_phase_less_instant_flips_are_not_listed():
    """当前档到达后，后续无阶段的目标/当前档同帧瞬时翻转（0ms）不列为事件，
    也不拉长上一次事件。"""
    events, _segs, _issues = _run(
        [(0.0, 3), (0.5, 1), (5.0, -1), (8.0, 1)],
        [(0.0, 3), (0.6, 1), (5.0, -1), (8.0, 1)],
        [(0.0, 0.5, "空闲"),
         (0.5, 0.52, "摘档"), (0.52, 0.59, "调速"), (0.59, 0.6, "进档"),
         (0.6, 9.0, "空闲")],
    )
    assert len(events) == 1
    ev = events[0]
    assert (ev.t0, ev.t1) == (0.5, 0.6)
    assert (ev.from_gear, ev.to_gear) == ("3档", "1档")
    assert [s.label for s in ev.phases] == ["摘档", "调速", "进档"]
    # 5.0s 的 1档→倒档 与 8.0s 的 倒档→1档 无阶段且窗口宽度为 0，不列事件
    assert not any(e.to_gear in ("倒档",) for e in events)
