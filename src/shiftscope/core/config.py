"""core.config —— 配置模型 v2.1（值语义驱动，契约 §2）。

设计原则：**没有"版本/模式"概念**。用户给「信号 → 出现过的值 → 语义标签」打标，
算法只认语义，输出表的列由用户输入的标签动态编排。

语义 kind：
- gear    档位值（当前档/目标档信号的值），label=显示名，ordinal=档序号
- phase   阶段值（换挡状态信号的值），label=阶段名（降扭/摘档/调速/进档/升扭/其他），axis 可选
- idle    空闲/不动作（兼容旧数据；UI 已不再提供）
- ignore  其他（不参与事件判定）
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .errors import ConfigError
from .values import Value, value_key

KIND_GEAR = "gear"
KIND_PHASE = "phase"
KIND_IDLE = "idle"
KIND_IGNORE = "ignore"
KIND_UNLABELLED = "unlabelled"   # 未标注：不产出 ValueDef，不参与统计
ALL_KINDS = (KIND_GEAR, KIND_PHASE, KIND_IDLE, KIND_IGNORE, KIND_UNLABELLED)

_KIND_CN = {
    KIND_GEAR: "档位",
    KIND_PHASE: "阶段",
    KIND_IDLE: "空闲",
    KIND_IGNORE: "其他",
    KIND_UNLABELLED: "未标注",
}

#: 阶段含义的固定选项（UI 下拉）
PHASE_LABELS = ("降扭", "摘档", "调速", "进档", "升扭", "其他")

UNLABELLED = "未标注"


def kind_cn(kind: str) -> str:
    return _KIND_CN.get(kind, kind)


def abnormal_key(signal: str, phase: str) -> str:
    """「信号 → 含义」级异常阈值的键（信号名/阶段名不再含 |）。"""
    return f"{signal}|{phase}"


@dataclass(frozen=True)
class ValueDef:
    """用户对某信号某个出现值打的语义标签。"""

    signal: str
    value: Value  # 数值或字符串枚举（如 GSEQce_e_DecreaseLoad）
    kind: str = KIND_IGNORE
    label: str = ""                    # 含义：档位名自动生成 / 阶段名 / 其他类型自由填写
    ordinal: int | None = None         # kind=gear：档序号（空档 0，1档 1…）
    axis: str = ""                     # 可选轴标签（"2轴"/"4轴"）
    is_failure: bool = False           # kind=phase：出现即判失败（兼容旧数据）


@dataclass
class ChannelConfig:
    """一条统计通道 = 一套机构（如中桥/后桥）。"""

    name: str
    current_gear_signal: str | None = None
    target_gear_signal: str | None = None
    state_signal: str | None = None          # 换挡状态信号（单选）
    other_signals: list[str] = field(default_factory=list)  # 其他信号（温度/扭矩等）
    abnormal_thresholds_ms: dict[str, float] = field(default_factory=dict)  # 本通道：阶段名 → 阈值（兼容旧配置）
    # 「先选信号再选含义」的细粒度阈值：abnormal_key(signal, phase) → 阈值
    abnormal_signal_thresholds: dict[str, float] = field(default_factory=dict)
    # 数值范围异常：signal → (min, max)。事件窗口内任意采样点越界即异常；
    # 任一侧为 None 表示该侧不限制。单位随信号本身（不要求 ms）。
    abnormal_value_ranges: dict[str, tuple[float | None, float | None]] = field(default_factory=dict)


@dataclass
class EngineConfig:
    name: str = "未命名配置"
    channels: list[ChannelConfig] = field(default_factory=list)
    values: list[ValueDef] = field(default_factory=list)
    # 连续量信号显示名（如 温度）：signal → label（分段统计表列名用）
    signal_labels: dict[str, str] = field(default_factory=dict)
    # 用户声明为「离散」的信号：signal 名称列表；未列入的信号一律按连续处理
    discrete_signals: list[str] = field(default_factory=list)
    # 通用阈值
    event_gap_s: float = 0.5        # 阶段段分组间隔 / 起点合并窗口 / 空闲收尾判据
    glitch_ms: float = 5.0          # 毛刺段丢弃阈值
    min_shift_ms: float = 30.0      # 过短事件提示
    min_phase_ms: float = 8.0       # 过短阶段提示
    max_phase_ms: float = 800.0     # 阶段超时兜底阈值（未单独配置 信号|含义 / 通道级阈值时使用；0 关闭）
    gap_threshold_s: float = 2.0    # 采样间隔超此值 → 时间缺口
    abnormal_gear_pairs: list[tuple[str, str]] = field(default_factory=list)  # 空=全部切换

    # ------------------------------------------------------------------ 校验
    def validate(self) -> None:
        if not self.channels:
            raise ConfigError("配置至少需要一个通道（channels 为空）")
        seen: set[tuple[str, tuple[str, Value]]] = set()
        for v in self.values:
            key = (v.signal, value_key(v.value))
            if key in seen:
                raise ConfigError(f"值标注重复: 信号={v.signal} 值={v.value}")
            seen.add(key)
            if v.kind not in ALL_KINDS:
                raise ConfigError(f"未知语义类型: {v.kind}（信号={v.signal} 值={v.value}）")
            if v.kind == KIND_GEAR and v.ordinal is None:
                raise ConfigError(f"档位值必须给档序号: 信号={v.signal} 值={v.value}")
            if v.kind == KIND_PHASE and not v.label:
                raise ConfigError(f"阶段值必须选含义: 信号={v.signal} 值={v.value}")
        for ch in self.channels:
            if not (
                ch.target_gear_signal
                or ch.current_gear_signal
                or ch.state_signal
                or ch.other_signals
            ):
                raise ConfigError(f"通道 {ch.name}: 未选任何信号")

    # -------------------------------------------------------------- 语义查询
    def is_discrete(self, signal: str) -> bool:
        """信号是否按离散量处理：显式声明为离散，或已对它逐值标注（兼容旧配置）。"""
        if signal in self.discrete_signals:
            return True
        return any(v.signal == signal for v in self.values)

    def value_def(self, signal: str, value: Value) -> ValueDef | None:
        key = value_key(value)
        for v in self.values:
            if v.signal == signal and value_key(v.value) == key:
                return v
        return None

    def gear_label(self, signal: str, value: Value) -> str:
        vd = self.value_def(signal, value)
        if vd and vd.kind == KIND_GEAR and vd.label:
            return vd.label
        return UNLABELLED

    def gear_ordinal(self, signal: str, value: Value) -> int | None:
        vd = self.value_def(signal, value)
        return vd.ordinal if vd and vd.kind == KIND_GEAR else None

    def phase_columns(self) -> list[tuple[str, str]]:
        """输出表的动态阶段列：[(label, axis)]，按用户标注声明顺序去重。"""
        out: list[tuple[str, str]] = []
        for v in self.values:
            if v.kind == KIND_PHASE and v.label:
                key = (v.label, v.axis)
                if key not in out:
                    out.append(key)
        return out

    def annotated_signals(self) -> list[str]:
        """用户标注过的信号，保持声明顺序。"""
        out: list[str] = []
        for v in self.values:
            if v.signal not in out:
                out.append(v.signal)
        return out

    # -------------------------------------------------------------- 序列化
    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "channels": [
                {
                    "name": c.name,
                    "current_gear_signal": c.current_gear_signal,
                    "target_gear_signal": c.target_gear_signal,
                    "state_signal": c.state_signal,
                    "other_signals": list(c.other_signals),
                    "abnormal_thresholds_ms": dict(c.abnormal_thresholds_ms),
                    "abnormal_signal_thresholds": dict(c.abnormal_signal_thresholds),
                    "abnormal_value_ranges": {
                        k: list(v) for k, v in c.abnormal_value_ranges.items()
                    },
                }
                for c in self.channels
            ],
            "values": [
                {
                    "signal": v.signal,
                    "value": v.value,
                    "kind": v.kind,
                    "label": v.label,
                    "ordinal": v.ordinal,
                    "axis": v.axis,
                    "is_failure": v.is_failure,
                }
                for v in self.values
            ],
            "signal_labels": dict(self.signal_labels),
            "discrete_signals": list(self.discrete_signals),
            "event_gap_s": self.event_gap_s,
            "glitch_ms": self.glitch_ms,
            "min_shift_ms": self.min_shift_ms,
            "min_phase_ms": self.min_phase_ms,
            "max_phase_ms": self.max_phase_ms,
            "gap_threshold_s": self.gap_threshold_s,
            "abnormal_gear_pairs": [list(p) for p in self.abnormal_gear_pairs],
        }

    @classmethod
    def from_dict(cls, d: dict) -> "EngineConfig":
        """缺字段用默认值，未知字段忽略。"""
        cfg = cls(name=d.get("name", "未命名配置"))
        cfg.channels = [
            ChannelConfig(
                name=c["name"],
                current_gear_signal=c.get("current_gear_signal"),
                target_gear_signal=c.get("target_gear_signal"),
                state_signal=c.get("state_signal"),
                other_signals=list(c.get("other_signals") or []),
                abnormal_thresholds_ms={
                    k: float(v) for k, v in (c.get("abnormal_thresholds_ms") or {}).items()
                },
                abnormal_signal_thresholds={
                    k: float(v) for k, v in (c.get("abnormal_signal_thresholds") or {}).items()
                },
                abnormal_value_ranges={
                    str(k): (
                        (float(v[0]) if v[0] is not None else None,
                         float(v[1]) if v[1] is not None else None)
                        if isinstance(v, (list, tuple)) and len(v) == 2 else (None, None)
                    )
                    for k, v in (c.get("abnormal_value_ranges") or {}).items()
                },
            )
            for c in d.get("channels", [])
        ]
        cfg.values = [
            ValueDef(
                signal=v["signal"],
                value=(v["value"] if isinstance(v["value"], str) else float(v["value"])),
                kind=v.get("kind", KIND_IGNORE),
                label=str(v.get("label", "")),
                ordinal=(int(v["ordinal"]) if v.get("ordinal") is not None else None),
                axis=str(v.get("axis", "")),
                is_failure=bool(v.get("is_failure", False)),
            )
            for v in d.get("values", [])
        ]
        cfg.signal_labels = {str(k): str(v) for k, v in (d.get("signal_labels") or {}).items()}
        cfg.discrete_signals = [str(s) for s in (d.get("discrete_signals") or [])]
        for attr in (
            "event_gap_s", "glitch_ms", "min_shift_ms", "min_phase_ms",
            "max_phase_ms", "gap_threshold_s",
        ):
            if attr in d:
                setattr(cfg, attr, float(d[attr]))
        cfg.abnormal_gear_pairs = [tuple(p) for p in d.get("abnormal_gear_pairs", [])]
        return cfg
