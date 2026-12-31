"""core 契约自测（v2.0 值语义模型）。"""

from __future__ import annotations

import numpy as np
import pytest

from shiftscope.core import (
    ChannelConfig,
    ConfigError,
    DataBundle,
    EngineConfig,
    KIND_GEAR,
    KIND_IDLE,
    KIND_IGNORE,
    KIND_PHASE,
    Recording,
    SignalMeta,
    SignalSeries,
    UnknownSignalError,
    ValueDef,
)


# ---- SignalSeries ----

def test_series_rejects_mismatched_length():
    with pytest.raises(ValueError):
        SignalSeries("a", [0.0, 0.1], [1.0])


def test_series_rejects_non_increasing_time():
    with pytest.raises(ValueError):
        SignalSeries("a", [0.0, 0.0], [1.0, 2.0])


def test_value_at_step_hold():
    s = SignalSeries("a", [0.0, 1.0, 2.0], [10, 20, 30])
    assert s.value_at(-1.0) == 10
    assert s.value_at(0.999) == 10
    assert s.value_at(1.0) == 20
    assert s.value_at(99.0) == 30


def test_slice_half_open():
    s = SignalSeries("a", np.arange(0, 1.0, 0.1), np.arange(10))
    assert list(np.round(s.slice(0.3, 0.6).t, 6)) == [0.3, 0.4, 0.5]


# ---- Recording / DataBundle ----

def test_recording_lazy_loader():
    calls = []

    def loader(name):
        calls.append(name)
        if name != "sig":
            raise KeyError(name)
        return SignalSeries("sig", [0.0, 1.0], [1, 2])

    rec = Recording("f.csv", "csv", [SignalMeta("sig", source="f.csv")], loader=loader)
    assert rec.signal_names() == ["sig"]
    assert rec.get("sig") is rec.get("sig") and calls == ["sig"]
    with pytest.raises(UnknownSignalError):
        rec.get("nope")


def test_signal_meta_observed_values():
    m = SignalMeta("s", observed_values=(0.0, 1.0), value_counts=((0.0, 3), (1.0, 5)))
    assert m.observed_values == (0.0, 1.0) and not m.is_continuous


def test_bundle_signal_name_sets():
    s = SignalSeries("a", [0.0], [1])
    r1 = Recording("f1", "csv", [SignalMeta("a"), SignalMeta("b")], series={"a": s})
    r2 = Recording("f2", "csv", [SignalMeta("a")], series={"a": s})
    b = DataBundle([r1, r2])
    assert b.all_signal_names() == ["a", "b"]
    assert b.common_signal_names() == ["a"]


# ---- EngineConfig ----

def test_config_json_roundtrip(tmp_path):
    cfg = EngineConfig(
        name="往返",
        channels=[ChannelConfig("桥", "Cur", "Tgt", state_signal="St")],
        values=[
            ValueDef("Tgt", 1, KIND_GEAR, "1档", 1),
            ValueDef("St", 3, KIND_PHASE, "进档", axis="2轴", is_failure=True),
            ValueDef("St", 0, KIND_IDLE, "空闲"),
        ],
        
        abnormal_gear_pairs=[("1档", "2档")],
    )
    # 配置序列化往返（不落盘；预设已移除，只保留内存 to_dict/from_dict）
    assert EngineConfig.from_dict(cfg.to_dict()).to_dict() == cfg.to_dict()


def test_config_from_dict_tolerates_unknown_and_missing():
    cfg = EngineConfig.from_dict({"name": "x", "future_field": 123})
    assert cfg.name == "x" and cfg.event_gap_s == 0.5 and cfg.values == []


def test_config_validate_errors():
    with pytest.raises(ConfigError):
        EngineConfig().validate()
    with pytest.raises(ConfigError):
        EngineConfig(
            channels=[ChannelConfig("c")],
            values=[ValueDef("s", 1, KIND_GEAR, "1档", 1), ValueDef("s", 1, KIND_GEAR, "1档", 1)],
        ).validate()
    with pytest.raises(ConfigError):
        EngineConfig(channels=[ChannelConfig("c")], values=[ValueDef("s", 1, KIND_GEAR, "1档")]).validate()


def test_value_semantics_queries():
    cfg = EngineConfig(
        channels=[ChannelConfig("c", "Cur", "Tgt", state_signal="St")],
        values=[
            ValueDef("Tgt", 120, KIND_GEAR, "1档", 1),
            ValueDef("Cur", -1, KIND_GEAR, "1档(倒)", 1),
            ValueDef("St", 21, KIND_PHASE, "降扭"),
            ValueDef("St", 22, KIND_PHASE, "摘档", axis="2轴"),
            ValueDef("St", 22.5, KIND_PHASE, "摘档", axis="4轴"),
            ValueDef("St", 0, KIND_IDLE, "空闲"),
        ],
    )
    cfg.validate()
    assert cfg.gear_label("Tgt", 120) == "1档"
    assert cfg.gear_ordinal("Tgt", 120) == 1
    assert cfg.gear_label("Cur", -1) == "1档(倒)"
    assert cfg.gear_label("St", 21) == "未标注"
    assert cfg.gear_ordinal("Tgt", 999) is None
    assert cfg.phase_columns() == [("降扭", ""), ("摘档", "2轴"), ("摘档", "4轴")]
    assert cfg.annotated_signals() == ["Tgt", "Cur", "St"]
    assert cfg.value_def("St", 0).kind == KIND_IDLE


def test_unlabelled_value_is_ignore():
    vd = ValueDef("s", 9, KIND_IGNORE, "")
    assert vd.kind == KIND_IGNORE


# ---- ShiftEvent ----

def test_event_phase_total_and_sequence():
    from shiftscope.core import PhaseSegment, ShiftEvent

    ev = ShiftEvent(1, "桥", "f", 1.0, 1.5, "1档", "2档")
    ev.phases = [
        PhaseSegment("摘档", label="摘档", t0=1.0, t1=1.2),
        PhaseSegment("调速", label="调速", t0=1.2, t1=1.4),
        PhaseSegment("进档失败", label="进档失败", t0=1.4, t1=1.5),
    ]
    assert ev.total_ms == pytest.approx(500.0)
    assert ev.phase_total_ms("调速") == pytest.approx(200.0)
    assert ev.phase_total_ms("降扭") is None
    assert ev.state_sequence() == "摘档→调速→进档失败"


def test_output_tables_use_relative_time():
    """分段统计/换挡事件的时间列按文件相对首采样（0 起点），并写明基准。"""
    from shiftscope.core import AnalysisResult, PhaseSegment, ShiftEvent
    from shiftscope.engine.stats import build_event_table, build_segment_table

    seg = PhaseSegment(
        phase="进档", channel="桥", file="a.dat", t0=1795685472.885,
        t1=1795685475.885, source_signal="St", label="进档", kind="phase",
    )
    cfg = EngineConfig(
        channels=[ChannelConfig("桥", state_signal="St")],
        values=[ValueDef("St", 2, KIND_PHASE, "进档", axis="2轴")],
    )
    origins = {"a.dat": 1795685472.0}
    seg_table = build_segment_table([seg], cfg, time_origins=origins)
    assert seg_table.columns[4:6] == ["起始(相对s)", "结束(相对s)"]
    assert seg_table.rows[0][4:6] == [0.885, 3.885]
    assert "相对" in seg_table.note

    ev = ShiftEvent(
        index=1, channel="桥", file="a.dat", t0=1795685472.885,
        t1=1795685475.885, from_gear="空档", to_gear="1档", phases=[seg],
    )
    ev_table = build_event_table([ev], cfg, time_origins=origins)
    assert ev_table.rows[0][3:5] == [0.885, 3.885]


def test_merge_signal_metas_unions_values_across_files():
    """同名信号跨文件合并：出现值取并集，不能只取第一个文件。"""
    from shiftscope.core import merge_signal_metas

    a = Recording("a.csv", "csv", [
        SignalMeta("S", sample_count=100, t_min=1.0, t_max=2.0,
                   observed_values=(0.0, 1.0), value_counts=((0.0, 60), (1.0, 40)),
                   value_codes=(("zero", 0.0),))
    ], series={"S": SignalSeries("S", [1.0, 2.0], [0, 1])})
    b = Recording("b.csv", "csv", [
        SignalMeta("S", unit="", sample_count=200, t_min=3.0, t_max=4.0,
                   observed_values=(1.0, 2.0, 3.0),
                   value_counts=((1.0, 50), (2.0, 80), (3.0, 70)),
                   value_codes=(("two", 2.0),))
    ], series={"S": SignalSeries("S", [3.0, 4.0], [1, 2])})
    m = merge_signal_metas([a, b])["S"]
    assert m.observed_values == (0.0, 1.0, 2.0, 3.0)
    assert m.sample_count == 300
    assert (m.t_min, m.t_max) == (1.0, 4.0)
    assert dict(m.value_counts)[1.0] == 90
    assert dict(m.value_codes)["two"] == 2.0


def test_event_window_uses_phase_bounds_and_excludes_other():
    """事件起止取降扭起点→进档终点；「其他」静置段不进入事件。"""
    from shiftscope.core import PhaseSegment, ShiftEvent
    from shiftscope.engine.assembler import finalize_events

    def seg(t0, t1, value, label, axis="2轴"):
        return PhaseSegment(
            "St", channel="桥", file="a.dat", t0=t0, t1=t1, raw_value=value,
            label=label, kind=KIND_PHASE, axis=axis,
        )

    segs = [
        seg(100.0, 100.010, 8, "降扭"),
        seg(100.010, 100.140, 4, "摘档"),
        seg(100.140, 100.540, 6, "调速"),
        seg(100.540, 100.650, 3, "进档"),
        seg(100.650, 101.750, 0, "其他"),
    ]
    cfg = EngineConfig(
        channels=[ChannelConfig("桥", state_signal="St")],
        values=[
            ValueDef("St", 8, KIND_PHASE, "降扭", axis="2轴"),
            ValueDef("St", 4, KIND_PHASE, "摘档", axis="2轴"),
            ValueDef("St", 6, KIND_PHASE, "调速", axis="2轴"),
            ValueDef("St", 3, KIND_PHASE, "进档", axis="2轴"),
        ],
    )
    ev = ShiftEvent(1, "桥", "a.dat", 100.0, 101.0, "1档", "2档")
    finalize_events([ev], segs, cfg, [], 100.0, 110.0)
    assert ev.t0 == pytest.approx(100.0)
    assert ev.t1 == pytest.approx(100.650)
    assert ev.total_ms == pytest.approx(650.0)
    assert "其他" not in ev.state_sequence()
    assert ev.assigned_ms() == pytest.approx(ev.total_ms)


def test_split_event_when_two_phase_groups():
    """一个事件里出现两次换挡（阶段组之间有空档）时拆成两个事件。"""
    from shiftscope.core import PhaseSegment, ShiftEvent
    from shiftscope.engine.assembler import split_events_by_phase_gaps
    from shiftscope.engine.resolver import Resolver

    def seg(t0, t1, label):
        return PhaseSegment("St", channel="桥", file="a.dat", t0=t0, t1=t1,
                            raw_value=label, label=label, kind=KIND_PHASE)

    cfg = EngineConfig(
        channels=[ChannelConfig("桥", state_signal="St")],
        values=[ValueDef("St", "降扭", KIND_PHASE, "降扭"),
                ValueDef("St", "进档", KIND_PHASE, "进档")],
        min_phase_ms=20.0, glitch_ms=5.0,
    )
    ev = ShiftEvent(1, "桥", "a.dat", 1.0, 1.9, "1档", "3档")
    ev.phases = [seg(1.0, 1.1, "降扭"), seg(1.1, 1.3, "进档"),
                 seg(1.4, 1.5, "降扭"), seg(1.5, 1.7, "进档")]
    out = split_events_by_phase_gaps([ev], cfg, Resolver(cfg, []), {})
    assert len(out) == 2
    assert (out[0].t0, out[0].t1) == (1.0, 1.3)
    assert (out[1].t0, out[1].t1) == (1.4, 1.7)


def test_target_change_without_gear_change_is_not_a_shift():
    """只有目标档请求变化、当前档位没变（取消/未到位）：不产生换挡事件，记 TARGET_ONLY_CHANGE。"""
    from shiftscope.engine import DefaultEngine

    t = np.arange(0.0, 2.0, 0.1)
    state = SignalSeries("St", t, np.array(["idle"] * len(t), dtype=object))
    target = SignalSeries("Tgt", t,
                          np.array(["free"] * 5 + ["locked"] * 15, dtype=object))
    current = SignalSeries("Cur", t, np.array(["free"] * len(t), dtype=object))
    rec = Recording("a.dat", "csv", [
        SignalMeta("St", sample_count=len(t), t_min=0.0, t_max=1.9,
                   observed_values=("idle",), value_counts=(("idle", len(t)),)),
        SignalMeta("Tgt", sample_count=len(t), t_min=0.0, t_max=1.9,
                   observed_values=("free", "locked"),
                   value_counts=(("free", 5), ("locked", 15))),
        SignalMeta("Cur", sample_count=len(t), t_min=0.0, t_max=1.9,
                   observed_values=("free",), value_counts=(("free", len(t)),)),
    ], series={"St": state, "Tgt": target, "Cur": current})
    cfg = EngineConfig(
        channels=[ChannelConfig("桥", "Cur", "Tgt", state_signal="St")],
        values=[
            ValueDef("St", "idle", KIND_IGNORE, "其他"),
            ValueDef("Tgt", "free", KIND_GEAR, "空档", 0),
            ValueDef("Tgt", "locked", KIND_GEAR, "1档", 1),
            ValueDef("Cur", "free", KIND_GEAR, "空档", 0),
        ],
    )
    result = DefaultEngine().analyze(DataBundle([rec]), cfg)
    assert result.events == []
    assert any(i.code == "TARGET_ONLY_CHANGE" for i in result.issues)


def test_relative_time_allows_zero_and_negative_origins():
    """文件最早采样为 0 或负数时，相对时间仍按真实差值计算。"""
    from shiftscope.core import PhaseSegment
    from shiftscope.engine.stats import build_segment_table

    seg = PhaseSegment(
        "St", channel="桥", file="a.dat", t0=-4.0, t1=-3.0,
        raw_value=1, label="进档", kind=KIND_PHASE,
    )
    cfg = EngineConfig(
        channels=[ChannelConfig("桥", state_signal="St")],
        values=[ValueDef("St", 1, KIND_PHASE, "进档")],
    )
    tbl = build_segment_table([seg], cfg, time_origins={"a.dat": -5.0})
    assert tbl.rows[0][4:6] == [1.0, 2.0]


def test_abnormal_threshold_is_per_signal_not_first_match():
    """同一含义不同信号/轴时，阈值必须按各自信号精确匹配。"""
    from shiftscope.core import PhaseSegment, ShiftEvent, abnormal_key
    from shiftscope.engine.assembler import finalize_events

    s1 = PhaseSegment("S1", channel="桥", file="a.dat", t0=0.05, t1=0.15,
                      raw_value=1, label="进档", kind=KIND_PHASE,
                      source_signal="S1", axis="2轴")
    s2 = PhaseSegment("S2", channel="桥", file="a.dat", t0=0.20, t1=0.50,
                      raw_value=1, label="进档", kind=KIND_PHASE,
                      source_signal="S2", axis="4轴")
    cfg = EngineConfig(
        channels=[ChannelConfig(
            "桥", state_signal="S1",
            abnormal_signal_thresholds={
                abnormal_key("S1", "进档"): 50.0,
                abnormal_key("S2", "进档"): 500.0,
            },
        )],
        values=[
            ValueDef("S1", 1, KIND_PHASE, "进档", axis="2轴"),
            ValueDef("S2", 1, KIND_PHASE, "进档", axis="4轴"),
        ],
    )
    ev = ShiftEvent(1, "桥", "a.dat", 0.05, 0.50, "1档", "2档")
    finalize_events([ev], [s1, s2], cfg, [], 0.0, 1.0)
    assert any("S1" in x and "100.0ms > 50ms" in x for x in ev.abnormal)
    assert not any("S2" in x for x in ev.abnormal)


def test_single_sample_signal_is_not_silently_dropped():
    """单采样信号给名义时长，不能因为 t1==t0 被毛刺过滤静默丢弃。"""
    from shiftscope.core import SignalSeries
    from shiftscope.engine.segmenter import rle_segments

    s = SignalSeries("S", [1.0], [2.0])
    segs = rle_segments(s, gap_threshold_s=2.0, single_sample_ms=20.0)
    assert len(segs) == 1
    assert segs[0].t0 == 1.0
    assert segs[0].duration_ms == pytest.approx(20.0)


def test_config_discrete_signals_roundtrip():
    """discrete_signals 随配置保存/恢复；旧配置有值标注的信号仍按离散处理。"""
    from shiftscope.core import ChannelConfig, EngineConfig

    cfg = EngineConfig(
        channels=[ChannelConfig("C", other_signals=["A", "B"])],
        discrete_signals=["A"],
    )
    cfg.validate()
    d = cfg.to_dict()
    assert d["discrete_signals"] == ["A"]
    cfg2 = EngineConfig.from_dict(d)
    assert cfg2.discrete_signals == ["A"]
    assert cfg2.is_discrete("A") and not cfg2.is_discrete("B")

    # 旧配置（无 discrete_signals 字段）：已逐值标注的信号仍按离散处理
    d.pop("discrete_signals")
    d["values"] = [
        {"signal": "B", "value": 1.0, "kind": "ignore", "label": "开"}
    ]
    cfg3 = EngineConfig.from_dict(d)
    assert cfg3.discrete_signals == []
    assert cfg3.is_discrete("B") and not cfg3.is_discrete("A")
