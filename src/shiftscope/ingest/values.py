"""ingest.values —— 由采样值计算「出现过的值」目录（契约 §1/§4）。

UI 依赖 SignalMeta.observed_values 逐值让用户填语义；连续量信号不逐值列出，
避免历史教训 F8（辅助列生成上百万个段/条目）。
"""

from __future__ import annotations

import numpy as np

from ..core.models import MAX_OBSERVED_VALUES
from ..core.values import Value, norm_value, value_key


def observed(v_arr) -> tuple[tuple[Value, ...], bool, tuple[tuple[Value, int], ...]]:
    """返回 (observed_values, is_continuous, value_counts)。

    支持数值与字符串枚举：逐样本 norm_value 归一后统计。
    排序规则：数值升序在前，字符串按字典序在后（类型分组，稳定可复现）。
    """
    arr = np.asarray(v_arr)
    if arr.size == 0:
        return (), False, ()

    # 先用 numpy 向量化求唯一值与计数（避免对百万样本做 Python 循环）。
    # 数值：round 到 6 位；字符串/bytes：按原始字节去重后再 norm_value。
    is_numeric = np.issubdtype(arr.dtype, np.number) and not np.issubdtype(
        arr.dtype, np.bool_
    )
    if is_numeric:
        uniq, counts = np.unique(np.round(arr.astype(np.float64), 6), return_counts=True)
        pairs = [(float(u), int(c)) for u, c in zip(uniq, counts)]
        pairs.sort(key=lambda p: p[0])
    else:
        uniq, counts = np.unique(arr, return_counts=True)
        # 归一后可能合并（如 b'x' 与 'x'），用 dict 聚合
        agg: dict[tuple[str, Value], list] = {}
        for u, c in zip(uniq, counts):
            nv = norm_value(u)
            k = value_key(nv)
            if k not in agg:
                agg[k] = [nv, 0]
            agg[k][1] += int(c)
        pairs = [(v, n) for v, n in agg.values()]
        pairs.sort(key=lambda p: (0, p[0]) if isinstance(p[0], float) else (1, str(p[0])))

    is_continuous = len(pairs) > MAX_OBSERVED_VALUES
    head = pairs[:MAX_OBSERVED_VALUES]
    return (
        tuple(v for v, _ in head),
        is_continuous,
        tuple((v, c) for v, c in head),
    )


def meta_kwargs(v_arr) -> dict:
    """构造 SignalMeta 时展开的关键字参数。"""
    vals, continuous, counts = observed(v_arr)
    return {
        "observed_values": vals,
        "is_continuous": continuous,
        "value_counts": counts,
    }


def sort_and_dedupe(t, v):
    """按时间稳定升序排列并对相同时间戳保留最后值。

    CANoe 日志中多路总线帧交错时，同一信号的时间戳可能局部回退
    （真实 ND02513 日志中有 52 次回退）。SignalSeries 要求时间轴严格递增，
    因此先稳定排序（相同时间保留原始先后顺序），再去掉重复时刻的旧值。
    """
    t_arr = np.asarray(t, dtype=np.float64)
    v_arr = np.asarray(v)
    if t_arr.size <= 1:
        return t_arr, v_arr
    order = np.argsort(t_arr, kind="stable")
    t_arr, v_arr = t_arr[order], v_arr[order]
    mask = np.empty(t_arr.shape, dtype=bool)
    mask[:-1] = np.diff(t_arr) != 0
    mask[-1] = True
    return t_arr[mask], v_arr[mask]
