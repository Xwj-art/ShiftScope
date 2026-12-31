"""换挡事件等价类回归（2026-12-31 口径：当前档位实际变化驱动）。

覆盖本轮确认的四个口径与等价类边界：
- 降扭/升扭纳入事件窗口；
- 无阶段证据的档位变化照常识别（按当前档实际变到的档位定 from/to）；
- 忽略/未标注档位值保持上一有效档；
- 取消请求（目标跳走又跳回、当前档未变）不产生事件；
- 文件尾部截断 → 未完成事件（done=False、异常项「未完成」、不进平均值）；
- 同一信号不同轴（2轴/4轴）的阶段按轴隔离，不混进同一事件；
- 「其他/空闲」短段不再报 SHORT_PHASE；
- max_phase_ms 作为未单独配置阈值时的阶段超时上限；
- 缺少目标档信号时退化处理不崩溃。
"""
from __future__ import annotations

import numpy as np
import pytest

from shiftscope.core import (
    KIND_GEAR,
    KIND_IGNORE,
    KIND_PHASE,
    ChannelConfig,
    DataBundle,
    EngineConfig,
    PhaseSegment,
    Recording,
    ShiftEvent,
    SignalMeta,
    SignalSeries,
    ValueDef,
)
from shiftscope.engine import DefaultEngine
from shiftscope.engine.stats import build_event_table

TGT = "Tgt"
CUR = "Cur"
ST = "St"


def _values():
    vs = []
    for sig in (TGT, CUR):
        for v, lab, o in [(-1, "倒档", -1), (0, "空档", 0), (1, "1档", 1), (2, "2档", 2), (3, "3档", 3)]:
            vs.append(ValueDef(sig, v, KIND_GEAR, lab, ordinal=o))
    for lab in ("降扭", "摘档", "调速", "进档", "升扭", "其他"):
        vs.append(ValueDef(ST, lab, KIND_PHASE, lab))
    return vs


def _cfg(values=None, channel=None, **kw):
    ch = channel or ChannelConfig(
        "桥", current_gear_signal=CUR, target_gear_signal=TGT, state_signal=ST
    )
    opts = dict(event_gap_s=0.5, glitch_ms=1.0, min_shift_ms=10.0, min_phase_ms=5.0)
    opts.update(kw)
    return EngineConfig(channels=[ch], values=list(values or _values()), **opts)


def _steps(name, pairs, as_object=False):
    t = np.array([p[0] for p in pairs], dtype=np.float64)
    v = np.array([p[1] for p in pairs], dtype=object if as_object else np.float64)
    return SignalSeries(name, t, v)


def _phase_series(spans, gap_label="其他"):
    """spans: [(t0, t1, label)]；间隙与末尾用 gap_label 补齐。"""
    ordered = sorted(spans, key=lambda p: p[0])
    marks: dict[float, str] = {}
    for i, (t0, t1, lab) in enumerate(ordered):
        marks[t0] = lab
        nxt = ordered[i + 1][0] if i + 1 < len(ordered) else None
        if nxt is None or abs(nxt - t1) > 1e-9:
            marks[t1] = gap_label
    ts = sorted(marks)
    return _steps(ST, [(t, marks[t]) for t in ts], as_object=True)


def _analyze(cfg, series):
    catalog = [
        SignalMeta(
            name=s.name, sample_count=len(s), t_min=s.t_start, t_max=s.t_end,
            observed_values=tuple(sorted({str(x) for x in s.v})),
        )
        for s in series.values()
    ]
    rec = Recording("synthetic.csv", "csv", tuple(catalog), series=series)
    return DefaultEngine().analyze(DataBundle([rec]), cfg)


def _run(target_pts, current_pts, spans, cfg=None, gap_label="其他"):
    series = {
        TGT: _steps(TGT, target_pts),
        CUR: _steps(CUR, current_pts),
        ST: _phase_series(spans, gap_label),
    }
    return _analyze(cfg or _cfg(), series)


def test_transition_window_includes_decrease_torque_and_increase_torque():
    """降扭起点 → 升扭终点：窗口/时长/阶段列都包含降扭与升扭。"""
    res = _run(
        [(0.0, 1), (0.4, 2)],
        [(0.0, 1), (1.08, 2)],
        [(0.0, 0.4, "其他"),
         (0.4, 0.5, "降扭"), (0.5, 0.65, "摘档"), (0.65, 0.9, "调速"),
         (0.9, 1.0, "进档"), (1.0, 1.1, "升扭"),
         (1.1, 2.0, "其他")],
    )
    assert len(res.events) == 1
    ev = res.events[0]
    assert (ev.t0, ev.t1) == pytest.approx((0.4, 1.1))
    assert ev.total_ms == pytest.approx(700.0)
    assert (ev.from_gear, ev.to_gear) == ("1档", "2档")
    assert [s.label for s in ev.phases] == ["降扭", "摘档", "调速", "进档", "升扭"]
    assert ev.phase_total_ms("降扭") == pytest.approx(100.0)
    assert ev.phase_total_ms("升扭") == pytest.approx(100.0)

    tbl = res.stat_tables[1]
    row = next(r for r in tbl.rows if r[0] != "平均")
    assert row[tbl.columns.index("降扭(ms)")] == pytest.approx(100.0)
    assert row[tbl.columns.index("升扭(ms)")] == pytest.approx(100.0)
    assert row[tbl.columns.index("未归属(ms)")] == pytest.approx(0.0, abs=1.0)
    assert row[tbl.columns.index("状态序列")] == "降扭→摘档→调速→进档→升扭"


def test_phase_less_gear_change_identified_by_target_request_to_current_change():
    """MSCFGSEQ 场景：全程没有可识别阶段，仍按档位识别，窗口=目标请求→当前档切换。"""
    res = _run(
        [(0.0, 1), (0.5, 2)],
        [(0.0, 1), (1.2, 2)],
        [(0.0, 3.0, "其他")],
    )
    assert len(res.events) == 1
    ev = res.events[0]
    assert (ev.t0, ev.t1) == pytest.approx((0.5, 1.2))
    assert ev.total_ms == pytest.approx(700.0)
    assert (ev.from_gear, ev.to_gear) == ("1档", "2档")
    assert ev.phases == [] and ev.state_sequence() == "/"
    assert ev.done is True
    # 无阶段事件不报阶段和失配、也无不必要的短阶段噪声
    assert not any(i.code == "PHASE_SUM_MISMATCH" for i in res.issues)


def test_cancel_request_back_to_same_gear_produces_no_event():
    """目标档 1→2→1 取消（当前档始终 1档）：不产生事件，更不能出现 1档→1档。"""
    res = _run(
        [(0.0, 1), (0.5, 2), (1.2, 1)],
        [(0.0, 1), (3.0, 1)],
        [(0.0, 3.0, "其他")],
    )
    assert res.events == []
    assert any(i.code == "TARGET_ONLY_CHANGE" for i in res.issues)
    assert not any(i.code == "DISCARDED_GEAR_JUMP" for i in res.issues)


def test_gear_ignore_value_holds_previous_valid_gear():
    """档位信号里的「忽略」值（如无效码 9）不产生跳变，保持上一有效档。"""
    vals = _values()
    vals.append(ValueDef(CUR, 9, KIND_IGNORE, "无效"))
    vals.append(ValueDef(TGT, 9, KIND_IGNORE, "无效"))
    res = _run(
        [(0.0, 1), (0.3, 2)],
        [(0.0, 1), (0.6, 9), (1.0, 2)],
        [(0.0, 0.3, "其他"),
         (0.3, 0.45, "摘档"), (0.45, 0.7, "调速"), (0.7, 0.95, "进档"),
         (0.95, 2.0, "其他")],
        cfg=_cfg(vals),
    )
    assert len(res.events) == 1
    ev = res.events[0]
    assert (ev.from_gear, ev.to_gear) == ("1档", "2档")
    assert (ev.t0, ev.t1) == pytest.approx((0.3, 0.95))
    assert all("未标注" not in g for g in (ev.from_gear, ev.to_gear))
    assert not any(i.code == "TARGET_ONLY_CHANGE" for i in res.issues)


def test_current_gear_actual_transitions_decide_events_not_target():
    """目标直接 1→3，但当前档实际 1→2→3：按当前档实际变化产出两次事件（1→2、2→3）。"""
    res = _run(
        [(0.0, 1), (0.3, 3)],
        [(0.0, 1), (0.7, 2), (1.5, 3)],
        [(0.0, 0.3, "其他"),
         (0.3, 0.4, "摘档"), (0.4, 0.6, "调速"), (0.6, 0.7, "进档"),
         (0.7, 1.0, "其他"),
         (1.0, 1.1, "摘档"), (1.1, 1.35, "调速"), (1.35, 1.5, "进档"),
         (1.5, 2.0, "其他")],
    )
    assert len(res.events) == 2
    e1, e2 = res.events
    assert (e1.from_gear, e1.to_gear, e1.t0, e1.t1) == pytest.approx(("1档", "2档", 0.3, 0.7))
    assert (e2.from_gear, e2.to_gear, e2.t0, e2.t1) == pytest.approx(("2档", "3档", 1.0, 1.5))
    assert e1.state_sequence() == "摘档→调速→进档"
    assert e2.state_sequence() == "摘档→调速→进档"


def test_truncated_shift_at_file_end_is_unfinished_and_excluded_from_average():
    """文件末尾阶段已走完但当前档未切换：done=False、异常项「未完成」、不进平均值。"""
    series = {
        TGT: _steps(TGT, [(0.0, 1), (0.2, 2)], as_object=False),
        CUR: _steps(CUR, [(0.0, 1), (0.3, 1)]),
        ST: _steps(ST, [(0.0, "其他"), (0.1, "其他"), (0.5, "摘档"),
                        (0.7, "调速"), (0.9, "调速")], as_object=True),
    }
    res = _analyze(_cfg(), series)
    assert len(res.events) == 1
    ev = res.events[0]
    assert ev.done is False
    assert (ev.from_gear, ev.to_gear) == ("1档", "2档")
    assert ev.state_sequence() == "摘档→调速"
    assert "未完成" in ev.abnormal
    assert any(i.code == "UNCLOSED_EVENT" for i in res.issues)

    # 事件表：异常项含「未完成」；平均值行不统计未完成事件（此切换档对无平均行）
    tbl = res.stat_tables[1]
    data_rows = [r for r in tbl.rows if r[0] != "平均"]
    assert data_rows and data_rows[0][tbl.columns.index("异常项")] == "未完成"
    assert not any(r[0] == "平均" for r in tbl.rows)


def test_average_rows_only_include_finished_events():
    """跨文件平均：完成事件 100ms 与未完成事件 1000ms 同档对 → 平均=100ms。"""
    cfg = _cfg()
    seg1 = PhaseSegment("摘档", channel="桥", file="a", t0=0.0, t1=0.1,
                        raw_value="摘档", label="摘档", kind=KIND_PHASE)
    seg2 = PhaseSegment("摘档", channel="桥", file="b", t0=0.0, t1=1.0,
                        raw_value="摘档", label="摘档", kind=KIND_PHASE)
    done = ShiftEvent(1, "桥", "a", 0.0, 0.1, "1档", "2档", done=True, phases=[seg1])
    unfinished = ShiftEvent(2, "桥", "b", 0.0, 1.0, "1档", "2档", done=False, phases=[seg2])
    tbl = build_event_table([done, unfinished], cfg, {"a": 0.0, "b": 0.0})
    avg = next(r for r in tbl.rows if r[0] == "平均")
    assert avg[tbl.columns.index("时长(ms)")] == pytest.approx(100.0)


def test_axes_are_isolated_in_one_event():
    """同一状态字上 2轴/4轴 阶段：一次跳变只取重叠最多的轴，不把另一轴的阶段混进事件。"""
    st_vals = [ValueDef(ST, 1, KIND_PHASE, "其他")]
    for v, lab in [(4, "摘档"), (5, "调速"), (6, "进档")]:
        st_vals.append(ValueDef(ST, v, KIND_PHASE, lab, axis="2轴"))
    for v, lab in [(24, "摘档"), (25, "调速"), (26, "进档")]:
        st_vals.append(ValueDef(ST, v, KIND_PHASE, lab, axis="4轴"))
    vals = [v for v in _values() if v.signal != ST] + st_vals
    series = {
        TGT: _steps(TGT, [(0.0, 1), (0.3, 2)]),
        CUR: _steps(CUR, [(0.0, 1), (0.68, 2)]),
        ST: _steps(ST, [(0.0, 1), (0.5, 4), (0.55, 5), (0.65, 6), (0.7, 1),
                        (0.72, 24), (0.8, 25), (0.85, 26), (0.9, 1), (2.0, 1)]),
    }
    res = _analyze(_cfg(vals), series)
    assert len(res.events) == 1
    ev = res.events[0]
    assert ev.state_sequence() == "2轴摘档→2轴调速→2轴进档"
    assert {s.axis for s in ev.phases} == {"2轴"}
    assert ev.phase_total_ms("摘档", "4轴") is None
    tbl = res.stat_tables[1]
    row = next(r for r in tbl.rows if r[0] != "平均")
    assert row[tbl.columns.index("2轴摘档(ms)")] == pytest.approx(50.0)
    assert row[tbl.columns.index("4轴摘档(ms)")] is None


def test_other_and_idle_short_segments_do_not_emit_short_phase_noise():
    """「其他」短段（< min_phase_ms）不再报 SHORT_PHASE；真实阶段短段仍报。"""
    series = {
        TGT: _steps(TGT, [(0.0, 1), (0.4, 2)]),
        CUR: _steps(CUR, [(0.0, 1), (0.78, 2)]),
        ST: _steps(ST, [(0.0, "其他"), (0.5, "摘档"), (0.6, "其他"),
                        (0.604, "调速"), (0.7, "进档"), (0.8, "其他")], as_object=True),
    }
    res = _analyze(_cfg(), series)
    assert len(res.events) == 1
    short_issues = [i for i in res.issues if i.code == "SHORT_PHASE"]
    assert not any("其他" in i.message for i in short_issues)


def test_max_phase_ms_is_fallback_phase_timeout():
    """未单独配置阈值时 max_phase_ms 作为阶段超时上限；显式阈值优先。"""
    spans = [(0.0, 0.1, "其他"), (0.1, 1.0, "降扭"), (1.0, 1.1, "摘档"),
             (1.1, 1.15, "调速"), (1.15, 1.2, "进档"), (1.2, 2.0, "其他")]
    res = _run([(0.0, 1), (0.1, 2)], [(0.0, 1), (1.19, 2)], spans)
    ev = res.events[0]
    assert any("降扭" in a and "800" in a for a in ev.abnormal), ev.abnormal

    cfg = _cfg(max_phase_ms=1000.0)
    res2 = _run([(0.0, 1), (0.1, 2)], [(0.0, 1), (1.19, 2)], spans, cfg=cfg)
    assert res2.events[0].abnormal == []


def test_phase_burst_without_gear_change_mid_file_is_not_an_event():
    """文件中途只有阶段动作、档位始终没变（换挡未到位）：不形成事件，只记 INFO。"""
    res = _run(
        [(0.0, 1), (0.3, 2)],
        [(0.0, 1), (3.0, 1)],
        [(0.0, 0.3, "其他"),
         (0.3, 0.4, "摘档"), (0.4, 0.7, "调速"), (0.7, 0.9, "进档"),
         (0.9, 3.0, "其他")],
    )
    assert res.events == []
    assert any(i.code == "PHASE_NO_GEAR_CHANGE" for i in res.issues)
    assert any(i.code == "TARGET_ONLY_CHANGE" for i in res.issues)


def test_missing_target_signal_falls_back_gracefully():
    """只配置当前档+状态信号（无目标档）：有阶段按阶段窗口；
    无阶段且窗口为 0 的瞬时翻转不列为事件，也不崩溃。"""
    ch = ChannelConfig("桥", current_gear_signal=CUR, state_signal=ST)
    series = {
        CUR: _steps(CUR, [(0.0, 1), (0.78, 2), (1.5, 3)]),
        ST: _steps(ST, [(0.0, "其他"), (0.5, "摘档"), (0.6, "调速"),
                        (0.7, "进档"), (0.8, "其他")], as_object=True),
    }
    res = _analyze(_cfg(channel=ch), series)
    assert len(res.events) == 1
    e1 = res.events[0]
    assert (e1.from_gear, e1.to_gear) == ("1档", "2档")
    assert (e1.t0, e1.t1) == pytest.approx((0.5, 0.8))
    assert e1.state_sequence() == "摘档→调速→进档"
    # 2档→3档（1.5s）既无阶段证据、窗口宽度又为 0：瞬时翻转，不列事件
    assert not any(e.to_gear == "3档" for e in res.events)


def test_instant_phase_less_gear_flip_is_not_listed_as_event():
    """目标档/当前档同帧直接翻转（无阶段，如 1档↔倒档，0ms）：没有明确换挡过程，
    不列为换挡事件；也不误报 SHORT_EVENT / TARGET_ONLY_CHANGE，不生成平均值行。"""
    spans = [(0.0, 2.0, "其他")]
    res = _run(
        [(0.0, 1), (0.5, -1), (1.5, 1)],
        [(0.0, 1), (0.5, -1), (1.5, 1)],
        spans,
    )
    assert res.events == []
    assert not any(i.code == "SHORT_EVENT" for i in res.issues)
    assert not any(i.code == "TARGET_ONLY_CHANGE" for i in res.issues)
    tbl = res.stat_tables[1]
    assert not any(r[0] == "平均" for r in tbl.rows)
    assert [r for r in tbl.rows if r[0] != "平均"] == []


def test_file_column_uses_index_and_basename_like_curve_window():
    """两张表的「文件」列 = 曲线窗口同款「序号. 文件名」，不写绝对路径；平均行仍为「全部文件」。"""
    paths = [r"D://路谱//can//first.BLF", "D:/another/second.BLF"]
    recs = []
    for path in paths:
        series = {
            TGT: _steps(TGT, [(0.0, 1), (0.4, 2)]),
            CUR: _steps(CUR, [(0.0, 1), (0.78, 2)]),
            ST: _phase_series([(0.0, 0.4, "其他"), (0.4, 0.5, "降扭"),
                               (0.5, 0.6, "摘档"), (0.6, 0.7, "调速"),
                               (0.7, 0.78, "进档"), (0.78, 1.0, "其他")]),
        }
        catalog = [
            SignalMeta(name=ser.name, sample_count=len(ser), t_min=ser.t_start,
                       t_max=ser.t_end,
                       observed_values=tuple(sorted({str(x) for x in ser.v})))
            for ser in series.values()
        ]
        recs.append(Recording(path, "blf", tuple(catalog), series=series))
    res = DefaultEngine().analyze(DataBundle(recs), _cfg())
    seg_tbl, ev_tbl = res.stat_tables
    f_seg = seg_tbl.columns.index("文件")
    assert {r[f_seg] for r in seg_tbl.rows} == {"1. first.BLF", "2. second.BLF"}
    f_ev = ev_tbl.columns.index("文件")
    detail = [r[f_ev] for r in ev_tbl.rows if r[0] != "平均"]
    assert detail == ["1. first.BLF", "2. second.BLF"]
    avg = [r for r in ev_tbl.rows if r[0] == "平均"]
    assert avg and all(r[f_ev] == "全部文件" for r in avg)


def _dual_axis_values():
    """状态字上 2轴 / 4轴 两套阶段值（40D 实测：2↔3 档会连续变两个轴）。"""
    st_vals = [ValueDef(ST, 1, KIND_PHASE, "其他")]
    for v, lab in [(3, "降扭"), (4, "摘档"), (5, "调速"), (6, "进档")]:
        st_vals.append(ValueDef(ST, v, KIND_PHASE, lab, axis="2轴"))
    for v, lab in [(23, "降扭"), (24, "摘档"), (25, "调速"), (26, "进档")]:
        st_vals.append(ValueDef(ST, v, KIND_PHASE, lab, axis="4轴"))
    return [v for v in _values() if v.signal != ST] + st_vals


def test_two_axis_shift_includes_both_axes_contiguous_bursts():
    """2档→3档：4轴阶段后紧接 2轴阶段（首尾相接）属于同一次换挡，两轴阶段都要计入。"""
    series = {
        TGT: _steps(TGT, [(0.0, 1), (0.3, 2)]),
        CUR: _steps(CUR, [(0.0, 1), (1.2, 2)]),
        ST: _steps(ST, [
            (0.0, 1), (0.4, 23), (0.5, 24), (0.7, 25), (0.9, 26),
            (1.0, 3), (1.02, 4), (1.1, 5), (1.15, 6),
            (1.2, 1), (2.0, 1),
        ], as_object=True),
    }
    res = _analyze(_cfg(_dual_axis_values()), series)
    assert len(res.events) == 1
    ev = res.events[0]
    assert (ev.from_gear, ev.to_gear) == ("1档", "2档")
    assert ev.t0 == pytest.approx(0.4) and ev.t1 == pytest.approx(1.2)
    assert ev.total_ms == pytest.approx(800.0, abs=1.0)
    assert {s.axis for s in ev.phases} == {"2轴", "4轴"}
    assert ev.state_sequence() == (
        "4轴降扭→4轴摘档→4轴调速→4轴进档→"
        "2轴降扭→2轴摘档→2轴调速→2轴进档"
    )
    assert sum(s.duration_ms for s in ev.phases) == pytest.approx(ev.total_ms, abs=1.0)
    assert not any(i.code == "PHASE_NO_GEAR_CHANGE" for i in res.issues)
    tbl = res.stat_tables[1]
    row = next(r for r in tbl.rows if r[0] != "平均")
    assert row[tbl.columns.index("4轴进档(ms)")] == pytest.approx(100.0, abs=1.0)
    assert row[tbl.columns.index("2轴进档(ms)")] == pytest.approx(50.0, abs=1.0)
    assert row[tbl.columns.index("未归属(ms)")] == pytest.approx(0.0, abs=1.0)


def test_back_to_back_two_axis_shifts_split_by_phase_gap_not_jump_time():
    """2→3 后紧接着 3→2（各自含两个轴、两串之间仅 10ms 空档、当前档更新滞后）：
    两次换挡按动作串空档分开，各自完整包含两轴阶段，不合并、不丢轴。"""
    series = {
        TGT: _steps(TGT, [(0.0, 1), (0.08, 2), (0.91, 3)]),
        CUR: _steps(CUR, [(0.0, 1), (0.94, 2), (1.75, 3)]),
        ST: _steps(ST, [
            (0.0, 1),
            # 第一串（1→2）：2轴整轮 + 4轴整轮
            (0.10, 3), (0.12, 4), (0.30, 5), (0.42, 6),
            (0.50, 23), (0.52, 24), (0.70, 25), (0.82, 26),
            (0.90, 1),  # 9~10ms 其他空档：两次换挡的分界
            # 第二串（2→3）：4轴整轮 + 2轴整轮
            (0.91, 23), (0.93, 24), (1.11, 25), (1.21, 26),
            (1.31, 3), (1.33, 4), (1.51, 5), (1.63, 6),
            (1.71, 1), (2.2, 1),
        ], as_object=True),
    }
    res = _analyze(_cfg(_dual_axis_values()), series)
    assert len(res.events) == 2
    e1, e2 = res.events
    assert (e1.from_gear, e1.to_gear, e1.t0, e1.t1) == pytest.approx(
        ("1档", "2档", 0.10, 0.90))
    assert {s.axis for s in e1.phases} == {"2轴", "4轴"}
    assert e1.state_sequence().startswith("2轴降扭")
    assert (e2.from_gear, e2.to_gear, e2.t0, e2.t1) == pytest.approx(
        ("2档", "3档", 0.91, 1.71))
    assert {s.axis for s in e2.phases} == {"2轴", "4轴"}
    assert e2.state_sequence().startswith("4轴降扭")
    for ev in res.events:
        assert sum(s.duration_ms for s in ev.phases) == pytest.approx(
            ev.total_ms, abs=1.0)
    assert not any(i.code == "PHASE_NO_GEAR_CHANGE" for i in res.issues)
