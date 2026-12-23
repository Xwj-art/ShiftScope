"""core.events —— 结果模型（契约 §3）。引擎产出，report/app 消费。"""

from __future__ import annotations

from dataclasses import dataclass, field

from .values import Value


@dataclass
class PhaseSegment:
    """一段等值阶段段（状态段或激活脉冲段）。"""

    phase: str
    axis: str = ""
    channel: str = ""
    file: str = ""
    t0: float = 0.0
    t1: float = 0.0
    source_signal: str = ""
    raw_value: Value | None = None
    label: str = ""
    kind: str = ""
    target_gear: str = ""
    current_gear: str = ""
    spans_gap: bool = False
    is_failure: bool = False
    # 其他信号在该段 t0 时刻的值：signal → Value（分段统计表附加列）
    extra: dict = field(default_factory=dict)

    @property
    def duration_ms(self) -> float:
        return (self.t1 - self.t0) * 1000.0


@dataclass
class ShiftEvent:
    """一次换挡事件。"""

    index: int
    channel: str
    file: str
    t0: float
    t1: float
    from_gear: str
    to_gear: str
    done: bool = True
    failed: bool = False
    failure_reasons: list[str] = field(default_factory=list)
    phases: list[PhaseSegment] = field(default_factory=list)
    repeated: bool = False
    repeated_detail: str = "N"
    abnormal: list[str] = field(default_factory=list)
    # 事件窗口内各信号的首值/末值：signal → (起始值, 结束值)
    signal_endpoints: dict[str, tuple] = field(default_factory=dict)

    @property
    def total_ms(self) -> float:
        return (self.t1 - self.t0) * 1000.0

    def phase_total_ms(self, phase: str, axis: str = "") -> float | None:
        """该阶段在本事件窗口内的累计时长；从未发生返回 None。

        段按「中点落入窗口」归属，可能跨越窗口边界；这里只计 [t0, t1] 与
        事件窗口的交集，避免阶段合计超过事件时长、未归属出现负值。
        """
        segs = [s for s in self.phases if s.phase == phase and s.axis == axis]
        if not segs:
            return None
        return sum(
            max(0.0, (min(s.t1, self.t1) - max(s.t0, self.t0)) * 1000.0)
            for s in segs
        )

    def assigned_ms(self) -> float:
        """全部阶段段与事件窗口的交集时长之和（不会超过事件时长）。"""
        return sum(
            max(0.0, (min(s.t1, self.t1) - max(s.t0, self.t0)) * 1000.0)
            for s in self.phases
        )

    def phase_names(self) -> list[str]:
        """按时间序的状态序列（label 相邻同名合并）。"""
        labels: list[str] = []
        for s in sorted(self.phases, key=lambda x: (x.t0, x.t1)):
            text = f"{s.axis}{s.label}" if s.axis else s.label
            if not labels or labels[-1] != text:
                labels.append(text)
        return labels

    def state_sequence(self) -> str:
        seq = self.phase_names()
        return "→".join(seq) if seq else "/"


@dataclass
class StatTable:
    """一张统计表 = 一个 sheet 的数据源。渲染层不得修改内容。"""

    name: str
    columns: list[str]
    rows: list[list]
    note: str = ""


@dataclass(frozen=True)
class ValidationIssue:
    """数据校验问题。code 取值见契约 §7。"""

    code: str
    level: str  # "INFO" | "WARN" | "ERROR"
    message: str
    context: dict = field(default_factory=dict)


@dataclass
class AnalysisResult:
    """一次 analyze 的全部产出。"""

    events: list[ShiftEvent]
    segments: list[PhaseSegment]
    stat_tables: list[StatTable]
    issues: list[ValidationIssue]
    config_echo: dict = field(default_factory=dict)
