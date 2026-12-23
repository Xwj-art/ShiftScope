"""tests/fixtures.py —— 合成数据生成器（各层测试共用的唯一造数入口）。

G1 / P1 两个场景的期望值经过手算，测试直接断言这些期望值。
配置全部用 v2.0 值语义标注（ValueDef），不含任何"版本/模式"字段。
"""

from __future__ import annotations

import numpy as np

from shiftscope.core import (
    ChannelConfig,
    DataBundle,
    EngineConfig,
    KIND_GEAR,
    KIND_IDLE,
    KIND_PHASE,
    Recording,
    SignalMeta,
    SignalSeries,
    ValueDef,
)

DT = 0.01  # 10ms 采样


def make_series(name: str, segments: list[tuple[float, float]], t_end: float, dt: float = DT) -> SignalSeries:
    """按 [(起始, 值), ...] 生成阶跃信号。"""
    t = np.arange(0.0, t_end, dt, dtype=np.float64)
    v = np.full(t.shape, np.nan)
    for start, val in segments:
        v[t >= start - 1e-9] = val
    if np.isnan(v).any():
        first = next((val for _, val in segments), 0.0)
        v = np.where(np.isnan(v), first, v)
    return SignalSeries(name, t, v)


def make_recording(file: str, series: dict[str, SignalSeries], format: str = "csv") -> Recording:
    catalog = []
    for s in series.values():
        vals, counts = np.unique(np.round(s.v.astype(np.float64), 6), return_counts=True)
        catalog.append(
            SignalMeta(
                name=s.name, source=file, sample_count=len(s),
                t_min=s.t_start, t_max=s.t_end,
                observed_values=tuple(float(x) for x in vals[:200]),
                is_continuous=vals.size > 200,
                value_counts=tuple((float(a), int(b)) for a, b in zip(vals[:200], counts[:200])),
            )
        )
    return Recording(file=file, format=format, catalog=tuple(catalog), series=series)


def _gear_values(signal: str) -> list[ValueDef]:
    return [
        ValueDef(signal, -1, KIND_GEAR, "倒档", -1),
        ValueDef(signal, 0, KIND_GEAR, "空档", 0),
        ValueDef(signal, 1, KIND_GEAR, "1档", 1),
        ValueDef(signal, 2, KIND_GEAR, "2档", 2),
    ]


# ---------------------------------------------------------------------------
# G1：目标档 1→2 (1.00)、当前档 1→2 (1.50)、状态 摘档/调速/进档
# 期望：1 事件，起点 1.00、终点 1.50、500ms；摘档200 / 调速200 / 进档100
# ---------------------------------------------------------------------------

G1_T_END = 3.0
G1_EVENT = dict(t0=1.00, t1=1.50, from_gear="1档", to_gear="2档", total_ms=500.0)
G1_PHASES_MS = {"摘档": 200.0, "调速": 200.0, "进档": 100.0}


def g1_bundle() -> DataBundle:
    series = {
        "TargetGear": make_series("TargetGear", [(0.0, 1), (1.0, 2)], G1_T_END),
        "CurrentGear": make_series("CurrentGear", [(0.0, 1), (1.5, 2)], G1_T_END),
        "ShiftState": make_series(
            "ShiftState", [(0.0, 0), (1.0, 1), (1.2, 2), (1.4, 3), (1.5, 0)], G1_T_END
        ),
    }
    return DataBundle([make_recording("g1.csv", series)])


def g1_config() -> EngineConfig:
    return EngineConfig(
        name="G1",
        channels=[ChannelConfig("测试桥", "CurrentGear", "TargetGear", ["ShiftState"])],
        values=[
            *_gear_values("TargetGear"), *_gear_values("CurrentGear"),
            ValueDef("ShiftState", 0, KIND_IDLE, "无换挡"),
            ValueDef("ShiftState", 1, KIND_PHASE, "摘档"),
            ValueDef("ShiftState", 2, KIND_PHASE, "调速"),
            ValueDef("ShiftState", 3, KIND_PHASE, "进档"),
            ValueDef("ShiftState", 13, KIND_PHASE, "进档失败", is_failure=True),
        ],
        min_shift_ms=0, min_phase_ms=0,
    )


# ---------------------------------------------------------------------------
# P1：目标档 1→2 (0.95)、当前档 1→2 (1.45)、三个独立 0/1 阶段信号
#   摘档 1.00~1.30 / 调速 1.35~1.70 / 进档 1.75~2.05；3ms 毛刺应被丢弃
# 期望：1 事件，起点 0.95（目标档跳变与阶段组起点合并）、终点 2.05
# ---------------------------------------------------------------------------

P1_T_END = 4.0
P1_EVENT = dict(t0=0.95, t1=2.05, from_gear="1档", to_gear="2档")
P1_PHASES_MS = {"摘档": 300.0, "调速": 350.0, "进档": 300.0}


def p1_bundle() -> DataBundle:
    series = {
        "ETC2_TargetGear": make_series("ETC2_TargetGear", [(0.0, 1), (0.95, 2)], P1_T_END),
        "ETC2_CurrentGear": make_series("ETC2_CurrentGear", [(0.0, 1), (1.45, 2)], P1_T_END),
        "ETC7_OutGearStatus": make_series(
            "ETC7_OutGearStatus", [(0.0, 0), (1.0, 1), (1.3, 0), (3.0, 1), (3.003, 0)], P1_T_END
        ),
        "ETC7_AdjustMotorSpeed": make_series(
            "ETC7_AdjustMotorSpeed", [(0.0, 0), (1.35, 1), (1.7, 0)], P1_T_END
        ),
        "ETC7_InGearStatus": make_series(
            "ETC7_InGearStatus", [(0.0, 0), (1.75, 1), (2.05, 0)], P1_T_END
        ),
    }
    return DataBundle([make_recording("p1.csv", series)])


def p1_config() -> EngineConfig:
    return EngineConfig(
        name="P1",
        channels=[ChannelConfig(
            "Tep", "ETC2_CurrentGear", "ETC2_TargetGear",
            ["ETC7_OutGearStatus", "ETC7_AdjustMotorSpeed", "ETC7_InGearStatus"],
        )],
        values=[
            *_gear_values("ETC2_TargetGear"), *_gear_values("ETC2_CurrentGear"),
            ValueDef("ETC7_OutGearStatus", 0, KIND_IDLE, "空闲"),
            ValueDef("ETC7_OutGearStatus", 1, KIND_PHASE, "摘档"),
            ValueDef("ETC7_AdjustMotorSpeed", 0, KIND_IDLE, "空闲"),
            ValueDef("ETC7_AdjustMotorSpeed", 1, KIND_PHASE, "调速"),
            ValueDef("ETC7_InGearStatus", 0, KIND_IDLE, "空闲"),
            ValueDef("ETC7_InGearStatus", 1, KIND_PHASE, "进档"),
        ],
        glitch_ms=5.0, min_shift_ms=0, min_phase_ms=0,
    )
