"""core.models —— 数据模型（契约 §1）。

语义：采样点 (t[i], v[i]) 表示信号在 [t[i], t[i+1]) 内取值为 v[i]（zero-order hold）。
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Callable

import numpy as np

from .errors import ShiftScopeError, UnknownSignalError
from .values import Value, norm_value, value_key


#: 单信号最多向 UI 暴露多少个「出现过的值」（连续量信号不列全，避免 F8 教训）
MAX_OBSERVED_VALUES = 200


@dataclass(frozen=True)
class SignalMeta:
    """信号目录项：open() 返回时即可用，供 UI 展示、勾选与「值语义标注」。"""

    name: str
    unit: str = ""
    source: str = ""
    channel_group: str = ""
    comment: str = ""
    sample_count: int = 0
    t_min: float = 0.0
    t_max: float = 0.0
    observed_values: tuple[Value, ...] = ()  # 该信号中出现过的离散值（按需加载后填充）
    # 历史字段（启发式估计）；连续/离散以用户声明为准，见 EngineConfig.discrete_signals
    is_continuous: bool = False
    value_counts: tuple[tuple[Value, int], ...] = ()  # (值, 出现次数)，与 observed_values 对应
    # 字符串枚举值 → 原始数值码（来自 MDF3 转换表 param_val；仅用于显示「真实值」）
    value_codes: tuple[tuple[Value, float], ...] = ()


class SignalSeries:
    """一条信号的时间序列。t 严格递增，v 与 t 等长。"""

    __slots__ = ("name", "unit", "source", "t", "v")

    def __init__(self, name, t, v, unit: str = "", source: str = "") -> None:
        self.name = str(name)
        self.unit = unit
        self.source = source
        t_arr = np.asarray(t, dtype=np.float64).ravel()
        v_arr = np.asarray(v).ravel()
        if t_arr.shape != v_arr.shape:
            raise ValueError(
                f"SignalSeries({self.name}): t 与 v 长度不一致 {t_arr.shape} vs {v_arr.shape}"
            )
        if t_arr.size >= 2 and np.any(np.diff(t_arr) <= 0):
            raise ValueError(f"SignalSeries({self.name}): 时间轴必须严格递增")
        self.t = t_arr
        self.v = v_arr

    def __len__(self) -> int:
        return int(self.t.size)

    def __repr__(self) -> str:  # pragma: no cover
        return f"SignalSeries({self.name!r}, n={len(self)})"

    @property
    def t_start(self) -> float:
        if len(self) == 0:
            raise ShiftScopeError(f"信号 {self.name} 为空")
        return float(self.t[0])

    @property
    def t_end(self) -> float:
        if len(self) == 0:
            raise ShiftScopeError(f"信号 {self.name} 为空")
        return float(self.t[-1])

    def value_at(self, ts: float) -> float:
        """阶跃保持：返回满足 t[i] <= ts 的最后一个 v[i]；ts 早于首采样时返回 v[0]。"""
        if len(self) == 0:
            raise ShiftScopeError(f"信号 {self.name} 为空，无法取值")
        idx = int(np.searchsorted(self.t, ts, side="right")) - 1
        if idx < 0:
            idx = 0
        raw = self.v[idx].item() if hasattr(self.v[idx], "item") else self.v[idx]
        return norm_value(raw)

    def slice(self, t0: float, t1: float) -> "SignalSeries":
        """截取 [t0, t1) 区间样本。"""
        m = (self.t >= t0) & (self.t < t1)
        return SignalSeries(self.name, self.t[m], self.v[m], self.unit, self.source)


class Recording:
    """一个源文件的全部信号。支持惰性加载：loader(name) -> SignalSeries。"""

    __slots__ = ("file", "format", "catalog", "_loader", "_cache")

    def __init__(
        self,
        file: str,
        format: str,
        catalog,
        loader: Callable[[str], SignalSeries] | None = None,
        series: dict[str, SignalSeries] | None = None,
    ) -> None:
        self.file = str(file)
        self.format = format
        self.catalog = tuple(catalog)
        self._cache: dict[str, SignalSeries] = dict(series or {})
        if loader is None and series is None:
            raise ValueError("Recording 需要 loader 或 series 之一")
        self._loader = loader

    def signal_names(self) -> list[str]:
        return [m.name for m in self.catalog]

    def get(self, name: str) -> SignalSeries:
        if name in self._cache:
            return self._cache[name]
        if self._loader is None:
            raise UnknownSignalError(f"{self.file} 中不存在信号 {name}")
        try:
            s = self._loader(name)
        except KeyError as exc:
            raise UnknownSignalError(f"{self.file} 中不存在信号 {name}") from exc
        self._cache[name] = s
        return s

    def update_meta(self, meta: SignalMeta) -> None:
        """惰性加载完成后回填该信号的目录项（出现值/连续量/真实时间范围）。"""
        self.catalog = tuple(meta if m.name == meta.name else m for m in self.catalog)

    def __repr__(self) -> str:  # pragma: no cover
        return f"Recording({self.file!r}, format={self.format}, signals={len(self.catalog)})"


class DataBundle:
    """一次分析的输入：若干 Recording。引擎逐 Recording 独立分析。"""

    __slots__ = ("recordings",)

    def __init__(self, recordings) -> None:
        recs = tuple(recordings)
        if not recs:
            raise ValueError("DataBundle 至少包含一个 Recording")
        self.recordings = recs

    def all_signal_names(self) -> list[str]:
        seen: dict[str, None] = {}
        for r in self.recordings:
            for n in r.signal_names():
                seen.setdefault(n, None)
        return list(seen)

    def common_signal_names(self) -> list[str]:
        names = [set(r.signal_names()) for r in self.recordings]
        if not names:
            return []
        common = set.intersection(*names)
        return [n for n in self.recordings[0].signal_names() if n in common]

    def __repr__(self) -> str:  # pragma: no cover
        return f"DataBundle(recordings={len(self.recordings)})"


def merge_signal_metas(recordings) -> dict[str, SignalMeta]:
    """合并多个文件里同名信号的目录项（关键：出现值取并集，不能只用第一个文件）。

    用于「多文件共用一套标注」：UI 出现值目录与输出表「真实值」列都必须看到
    所有文件出现过的值；样本数累加、时间范围取并集、枚举码表取并集。
    超过 MAX_OBSERVED_VALUES 时标记为连续量并截断，避免目录爆炸。
    """
    merged: dict[str, SignalMeta] = {}
    for rec in recordings:
        for meta in rec.catalog:
            prev = merged.get(meta.name)
            if prev is None:
                merged[meta.name] = meta
                continue

            values: list[Value] = []
            seen: set[tuple[str, object]] = set()
            for v in (*prev.observed_values, *meta.observed_values):
                key = value_key(v)
                if key not in seen:
                    seen.add(key)
                    values.append(v)

            counts = {value_key(v): int(n) for v, n in prev.value_counts}
            for v, n in meta.value_counts:
                k = value_key(v)
                counts[k] = counts.get(k, 0) + int(n)
            for v in values:
                counts.setdefault(value_key(v), 0)

            codes = {value_key(v): (v, code) for v, code in prev.value_codes}
            for v, code in meta.value_codes:
                codes.setdefault(value_key(v), (v, code))

            starts = [float(m.t_min) for m in (prev, meta)]
            t_min = min(starts)
            t_max = max(float(prev.t_max), float(meta.t_max))
            continuous = bool(prev.is_continuous or meta.is_continuous or len(values) > MAX_OBSERVED_VALUES)
            values = values[:MAX_OBSERVED_VALUES]

            merged[meta.name] = replace(
                prev,
                unit=prev.unit or meta.unit,
                source=prev.source or meta.source,
                channel_group=prev.channel_group or meta.channel_group,
                comment=prev.comment or meta.comment,
                sample_count=int(prev.sample_count) + int(meta.sample_count),
                t_min=t_min,
                t_max=t_max,
                observed_values=tuple(values),
                is_continuous=continuous,
                value_counts=tuple((v, counts[value_key(v)]) for v in values),
                value_codes=tuple(codes.values()),
            )
    return merged
