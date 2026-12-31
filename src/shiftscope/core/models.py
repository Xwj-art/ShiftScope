"""core.models —— 数据模型（契约 §1）。

语义：采样点 (t[i], v[i]) 表示信号在 [t[i], t[i+1]) 内取值为 v[i]（zero-order hold）。
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, replace
from typing import Callable

import numpy as np

from .errors import ShiftScopeError, UnknownSignalError
from .values import Value, norm_value, value_key

LOG = logging.getLogger(__name__)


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

    __slots__ = ("name", "unit", "source", "t", "v", "_runs", "_compressed_runs", "_runs_lock")

    def __init__(self, name, t, v, unit: str = "", source: str = "",
                 *, validate: bool = True) -> None:
        self._runs = None
        self._compressed_runs = None
        self._runs_lock = threading.RLock()
        self.name = str(name)
        self.unit = unit
        self.source = source
        t_arr = np.asarray(t, dtype=np.float64).ravel()
        v_arr = np.asarray(v).ravel()
        if t_arr.shape != v_arr.shape:
            raise ValueError(
                f"SignalSeries({self.name}): t 与 v 长度不一致 {t_arr.shape} vs {v_arr.shape}"
            )
        if validate and t_arr.size >= 2 and np.any(np.diff(t_arr) <= 0):
            raise ValueError(f"SignalSeries({self.name}): 时间轴必须严格递增")
        assert isinstance(t_arr, np.ndarray) and isinstance(v_arr, np.ndarray)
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

    def covered(self, ts: float) -> bool:
        """ts 是否处于信号的采样覆盖范围（不早于首个采样）。

        契约：信号在 [t[i], t[i+1]) 内按零阶保持取值，末采样之后保持末值，
        但**早于首采样**表示该信号尚未开始记录，值未知（不能拿 v[0] 向前外推）。
        """
        return bool(self.t.size > 0 and ts >= float(self.t[0]))

    def value_at_or_none(self, ts: float) -> float | str | None:
        """覆盖范围内等价 value_at；早于首采样返回 None（不编造数值）。"""
        if not self.covered(ts):
            return None
        return self.value_at(ts)

    def value_at(self, ts: float) -> float:
        """阶跃保持：返回满足 t[i] <= ts 的最后一个 v[i]；ts 早于首采样时返回 v[0]。

        注意：早于首采样的左外推仅为兼容旧调用方保留；引擎/输出边界应先用
        ``covered(ts)`` / ``value_at_or_none(ts)`` 判断覆盖，避免把未知档位
        当成首采样值参与判定。
        """
        if len(self) == 0:
            raise ShiftScopeError(f"信号 {self.name} 为空，无法取值")
        idx = int(np.searchsorted(self.t, ts, side="right")) - 1
        if idx < 0:
            idx = 0
        raw = self.v[idx].item() if hasattr(self.v[idx], "item") else self.v[idx]
        return norm_value(raw)

    def runs(self) -> tuple[np.ndarray, list]:
        """无损行程压缩（RLE）缓存，返回 (starts, values)。

        相邻行程共享时间边界：第 k 段自 ``starts[k]`` 起，到 ``starts[k+1]``
        （末段到信号末尾）止，取值 ``values[k]``。三个量（起点/终点/值）中
        终点不另存，只需 2 个 float64 而非 3 个，**不丢失任何精度**。
        对离散状态与稳定连续量（如长时间为 0 / 稳定角度）压缩比可达 99% 以上；
        曲线绘图仍走完整 ``t/v``，分析分段直接复用本缓存，避免重复扫描全量采样。
        """
        cached = self._runs
        if cached is not None:
            return cached
        n = len(self)
        if n == 0:
            out = (np.empty(0, dtype=np.float64), [])
            self._runs = out
            return out
        v = self.v
        if np.issubdtype(v.dtype, np.number) and not np.issubdtype(v.dtype, np.bool_):
            vf = np.asarray(v, dtype=np.float64)
            if bool(np.isfinite(vf).all()):
                nv = np.round(vf, 6)
                starts = np.concatenate(([0], np.nonzero(nv[1:] != nv[:-1])[0] + 1))
                self._runs = (starts, nv[starts].tolist())
                return self._runs
        elif v.dtype.kind == "S" and bool(np.array_equal(np.char.strip(v), v)):
            # MDF3 字符串枚举：先做定长 bytes 向量化比较，再只解码每段首值
            # （83,206 采样 / 87 段从 ~0.3s 降到 ~0.03s，结果与逐样本 norm_value 一致）
            starts = np.concatenate(([0], np.nonzero(v[1:] != v[:-1])[0] + 1))
            self._runs = (starts, [norm_value(v[i]) for i in starts.tolist()])
            return self._runs
        keys = [norm_value(x) for x in v]
        starts = np.array(
            [0] + [i for i in range(1, n) if keys[i] != keys[i - 1]], dtype=np.int64
        )
        self._runs = (starts, [keys[int(i)] for i in starts])
        return self._runs

    def compressed_runs(self):
        """严格无损行程缓存，返回 CompressedRuns（起始+终止+值，零误差）。

        直接复用 ``runs()`` 的等值行程，逐点复原与原始序列逐值一致；
        换挡端点数值、曲线等要求精度的场景只用本接口。
        """
        cached = self._compressed_runs
        if cached is not None:
            return cached
        from .run_compression import lossless_compressed_runs

        with self._runs_lock:
            if self._compressed_runs is None:
                self._compressed_runs = lossless_compressed_runs(self)
            return self._compressed_runs

    def approximate_runs(self, cfg=None):
        """显式有损近似压缩（仅评估用，不参与分析与曲线）。

        需要「状态段粗粒度视图」时才调用；要求精度的场景请使用
        ``compressed_runs()`` 或 ``value_at()``。
        """
        from .run_compression import CompressionConfig, approximate_runs as _approx

        return _approx(self, cfg if cfg is not None else CompressionConfig(enabled=True))

    def state_segments(self) -> list[tuple[float, float, Value]]:
        """展开为严格无损的「(起始时间, 终止时间, 信号值)」三元组列表。"""
        cr = self.compressed_runs()
        n = len(self)
        last_interval = (
            float(self.t[-1] - self.t[-2]) if n >= 2 else 0.0
        )
        return cr.state_segments(self.t, last_interval)

    def slice(self, t0: float, t1: float) -> "SignalSeries":
        """截取 [t0, t1) 区间样本。"""
        m = (self.t >= t0) & (self.t < t1)
        return SignalSeries(self.name, self.t[m], self.v[m], self.unit, self.source)


class Recording:
    """一个源文件的全部信号。支持惰性加载：loader(name) -> SignalSeries。

    信号级缓存（`_cache`）：任一信号成功解码一次后，后续任何入口
    （曲线、出现值、分析引擎、导出）再访问同一信号都直接命中内存缓存，
    不会再次读文件或重新解码；`_lock` 保证并发请求同一信号只解码一次
    （曲线线程与引擎/出现值线程可能同时取同一信号）。
    """

    __slots__ = ("file", "format", "catalog", "_loader", "_cache", "_lock",
                 "cache_hits", "cache_misses")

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
        self._lock = threading.RLock()
        self.cache_hits = 0
        self.cache_misses = 0

    def signal_names(self) -> list[str]:
        return [m.name for m in self.catalog]

    def get(self, name: str) -> SignalSeries:
        cached = self._cache.get(name)
        if cached is not None:
            self.cache_hits += 1
            LOG.debug("信号缓存命中: %s | %s（累计命中 %d / 未命中 %d）",
                      name, self.file, self.cache_hits, self.cache_misses)
            return cached
        if self._loader is None:
            raise UnknownSignalError(f"{self.file} 中不存在信号 {name}")
        with self._lock:
            # 双检：等锁期间可能已有其它线程（曲线/引擎）解出同一信号
            cached = self._cache.get(name)
            if cached is not None:
                self.cache_hits += 1
                LOG.debug("信号缓存命中(等锁后): %s | %s", name, self.file)
                return cached
            t0 = time.perf_counter()
            try:
                s = self._loader(name)
            except KeyError as exc:
                raise UnknownSignalError(f"{self.file} 中不存在信号 {name}") from exc
            assert isinstance(s, SignalSeries), f"loader 契约破坏: {name} → {type(s)!r}"
            self._cache[name] = s
            self.cache_misses += 1
            LOG.info("信号解码: %s | 文件=%s | 点数=%d | 耗时=%.3fs（累计命中 %d / 未命中 %d）",
                     name, self.file, len(s), time.perf_counter() - t0,
                     self.cache_hits, self.cache_misses)
            return s

    def get_many(self, names) -> dict[str, "SignalSeries"]:
        """批量解码多个信号：loader 支持批量时一次读取（BLF 多报文单遍解压）。

        返回值按请求顺序包含全部成功信号；不存在的信号抛 UnknownSignalError，
        其余异常由调用方按单信号失败处理。命中的已缓存信号直接复用。
        """
        names = list(dict.fromkeys(names))
        out: dict[str, SignalSeries] = {}
        with self._lock:
            pending: list[str] = []
            for n in names:
                c = self._cache.get(n)
                if c is not None:
                    self.cache_hits += 1
                    out[n] = c
                else:
                    pending.append(n)
            if not pending:
                return out
            batch_fn = getattr(self._loader, "get_many", None)
            if batch_fn is None:
                for n in pending:
                    out[n] = self.get(n)
                return out
            try:
                got = batch_fn(pending)
            except KeyError as exc:
                raise UnknownSignalError(f"{self.file} 中不存在信号 {names}") from exc
            for n in pending:
                s = got.get(n)
                if s is None:
                    raise UnknownSignalError(f"{self.file} 中不存在信号 {n}")
                self._cache[n] = s
                self.cache_misses += 1
                out[n] = s
            return out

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
        assert all(isinstance(r, Recording) for r in recs), "DataBundle 只能包含 Recording"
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

    多文件懒加载（55 文件 × 842 信号 = 4.6 万项）下合并发生在 UI 线程，
    因此最常见的「两端都没有出现值/码表」走快速路径：直接构造 SignalMeta，
    不做并集/字典归并（比 dataclasses.replace 省掉字段反射与多次临时容器）。
    """
    merged: dict[str, SignalMeta] = {}
    for rec in recordings:
        for meta in rec.catalog:
            prev = merged.get(meta.name)
            if prev is None:
                merged[meta.name] = meta
                continue

            t_min = min(float(prev.t_min), float(meta.t_min))
            t_max = max(float(prev.t_max), float(meta.t_max))
            unit = prev.unit or meta.unit
            source = prev.source or meta.source
            group = prev.channel_group or meta.channel_group
            comment = prev.comment or meta.comment
            if (not prev.observed_values and not meta.observed_values
                    and not prev.value_codes and not meta.value_codes):
                merged[meta.name] = SignalMeta(
                    name=prev.name,
                    unit=unit,
                    source=source,
                    channel_group=group,
                    comment=comment,
                    sample_count=int(prev.sample_count) + int(meta.sample_count),
                    t_min=t_min,
                    t_max=t_max,
                    observed_values=prev.observed_values,
                    is_continuous=bool(prev.is_continuous or meta.is_continuous),
                    value_counts=prev.value_counts,
                    value_codes=prev.value_codes,
                )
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

            continuous = bool(prev.is_continuous or meta.is_continuous or len(values) > MAX_OBSERVED_VALUES)
            values = values[:MAX_OBSERVED_VALUES]

            merged[meta.name] = SignalMeta(
                name=prev.name,
                unit=unit,
                source=source,
                channel_group=group,
                comment=comment,
                sample_count=int(prev.sample_count) + int(meta.sample_count),
                t_min=t_min,
                t_max=t_max,
                observed_values=tuple(values),
                is_continuous=continuous,
                value_counts=tuple((v, counts[value_key(v)]) for v in values),
                value_codes=tuple(codes.values()),
            )
    return merged
