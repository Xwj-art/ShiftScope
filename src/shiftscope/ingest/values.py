"""ingest.values —— 由采样值计算「出现过的值」目录（契约 §1/§4）。

UI 依赖 SignalMeta.observed_values 逐值让用户填语义；连续量信号不逐值列出，
避免历史教训 F8（辅助列生成上百万个段/条目）。
"""

from __future__ import annotations

import re

import numpy as np

from ..core.models import MAX_OBSERVED_VALUES
from ..core.values import Value, norm_value, value_key

# 离散语义词：命中这些词的信号名几乎都是枚举/档位/状态/计数，
# 优先级高于连续关键词，避免 CurrentGear（含 current）、GearPosition（含 position）
# 这类状态信号被误判为连续量。
_DISCRETE_HINT_RE = re.compile(
    r"gear|state|status|\bst\b|\bsts\b|step|phase|mode|position|"
    r"flag|req|request|cmd|command|select|enable|\bcnt\b|count|index|"
    r"enum|code|switch|level|type|kind|档|状态|模式|阶段|步|序号|计数|标志|开关|请求",
    re.IGNORECASE,
)
# 连续量信号名关键词：仅限明确的物理量，避免与离散词重叠。
# 注意：current 只用于「电流」语义（I_/Amp/Curr 等），不单独匹配 CurrentGear。
_CONTINUOUS_HINT_RE = re.compile(
    r"speed|rpm|temp|press|torque|voltag|flow|angle|"
    r"accel|force|freq|\bcurr(ent)?\b|ampere|velocity|"
    r"\bt\b(?=$|_)|oil|_n_|spd|速度|转速|温度|压力|扭矩|"
    r"电压|电流|流量|功率|角度|加速度|频率|载荷|油压|水温",
    re.IGNORECASE,
)
# 连续量单位：带这些单位的值几乎必为物理量
_CONTINUOUS_UNIT_RE = re.compile(
    r"rpm|r/min|km/h|m/s|deg|°|kpa|bar|mpa|n\.?m|nm|℃|°c|"
    r"volt|v$|a$|kw|w$|hz|%",
    re.IGNORECASE,
)

#: 连续量最小唯一值数：名称/单位命中关键词时，至少这么多个不同值才判连续，
#: 避免把只有 1~2 个状态值的信号（如 St=0/1）误判。
_CONTINUOUS_MIN_UNIQUE = 8
#: 无名称提示时，唯一值占比超过此值且数量足够 → 连续（高频量化连续量）
_CONTINUOUS_RATIO = 0.02
_CONTINUOUS_RATIO_MIN_UNIQUE = 32


def _looks_continuous(
    uniq_values: np.ndarray, total: int, name: str, unit: str,
) -> bool:
    """判定数值信号是否为连续量（uniq_values 为 np.unique 返回的升序数值数组）。

    判据按优先级（离散优先，避免状态信号误判）：
    1. 唯一值 > MAX_OBSERVED_VALUES → 连续（目录爆炸保护）；
    2. 名称命中离散语义词（Gear/State/Step/Mode/Flag/Cnt…）→ 离散，直接返回 False；
    3. 名称/单位命中连续物理量词（speed/rpm/temp/油压/车速…）且唯一值 ≥ 8 → 连续；
       量化连续量（TS3_MOTO_speed_rpm 只有 13 个值）靠此判据识别；
    4. 数值特征：非整数（浮点）且唯一值 ≥ 8 → 连续；
       或唯一值占比 ≥ 2% 且唯一值 ≥ 32 → 连续（高频量化连续量）；
    5. 其余（小整数集合：档位/状态码/布尔）→ 离散。
    """
    uniq_count = int(uniq_values.size)
    if uniq_count > MAX_OBSERVED_VALUES:
        return True

    nm = name or ""
    if _DISCRETE_HINT_RE.search(nm):
        # 档位/状态/模式等语义词优先：即使名字里也有 current/position 也不判连续。
        # 唯一值极多时（>200）已在第 1 步判连续，这里不会再误伤。
        return False

    hinted = bool(_CONTINUOUS_HINT_RE.search(nm)) or bool(
        _CONTINUOUS_UNIT_RE.search(unit or "")
    )
    if hinted and uniq_count >= _CONTINUOUS_MIN_UNIQUE:
        return True

    # 数值特征：非整数值说明是物理量（电压/温度/压力等带小数）；向量化判断
    finite = uniq_values[np.isfinite(uniq_values)]
    non_integer = bool(np.any(finite != np.floor(finite)))
    if non_integer and uniq_count >= _CONTINUOUS_MIN_UNIQUE:
        return True
    if (
        uniq_count >= _CONTINUOUS_RATIO_MIN_UNIQUE
        and total > 0
        and uniq_count / total >= _CONTINUOUS_RATIO
    ):
        return True
    return False


def observed(
    v_arr, *, name: str = "", unit: str = "",
) -> tuple[tuple[Value, ...], bool, tuple[tuple[Value, int], ...]]:
    """返回 (observed_values, is_continuous, value_counts)。

    支持数值与字符串枚举：逐样本 norm_value 归一后统计。
    排序规则：数值升序在前，字符串按字典序在后（类型分组，稳定可复现）。
    name/unit 用于辅助判定连续量（速度/温度等物理量不逐值列出）。
    """
    arr = np.asarray(v_arr)
    if arr.size == 0:
        return (), False, ()

    # 数值：np.unique 已返回升序去重值，直接取前 MAX_OBSERVED_VALUES 项。
    # 不再把所有唯一值（可能上百万个）构造成 Python 列表再排序——大 CSV 实测该步
    # 曾是 open_text 的最大热点，而目录最多只展示 200 项。
    is_numeric = np.issubdtype(arr.dtype, np.number) and not np.issubdtype(
        arr.dtype, np.bool_
    )
    if is_numeric:
        uniq, counts = np.unique(
            np.round(arr.astype(np.float64), 6), return_counts=True
        )
        is_continuous = _looks_continuous(uniq, arr.size, name, unit)
        n = min(int(uniq.size), MAX_OBSERVED_VALUES)
        return (
            tuple(float(u) for u in uniq[:n]),
            is_continuous,
            tuple((float(u), int(c)) for u, c in zip(uniq[:n], counts[:n])),
        )

    # 字符串/混合枚举：归一后可能合并（如 b'x' 与 'x'），用 dict 聚合。
    # 懒判定：默认按可比较的同质列走 np.unique 快路径；只有 object 数组里
    # 数值与字符串混排、排序比较抛 TypeError 时才回退逐样本聚合（不预先全扫探测）。
    agg: dict[tuple[str, Value], list] = {}
    try:
        uniq, counts = np.unique(arr, return_counts=True)
    except (TypeError, ValueError):
        uniq = None
    if uniq is None:
        for sample in arr:
            nv = norm_value(sample)
            k = value_key(nv)
            bucket = agg.get(k)
            if bucket is None:
                agg[k] = [nv, 1]
            else:
                bucket[1] += 1
    else:
        for u, c in zip(uniq, counts):
            nv = norm_value(u)
            k = value_key(nv)
            bucket = agg.get(k)
            if bucket is None:
                agg[k] = [nv, int(c)]
            else:
                bucket[1] += int(c)
    pairs = [(v, n) for v, n in agg.values()]
    pairs.sort(key=lambda p: (0, p[0]) if isinstance(p[0], float) else (1, str(p[0])))
    head = pairs[:MAX_OBSERVED_VALUES]
    return tuple(v for v, _ in head), False, tuple((v, c) for v, c in head)


def meta_kwargs(v_arr, *, name: str = "", unit: str = "") -> dict:
    """构造 SignalMeta 时展开的关键字参数。"""
    vals, continuous, counts = observed(v_arr, name=name, unit=unit)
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

    快速路径：CAN 日志帧本身按时间序写出，单信号采样子序列几乎总是
    单调不减（257 万帧 ASC 实测仅 52 次回退）。先 O(n) 判定单调性，
    无回退则跳过 stable argsort（O(n log n)，大文件实测 1.6s）；
    严格递增且无重复时连去重掩码也跳过。
    """
    t_arr = np.asarray(t, dtype=np.float64)
    v_arr = np.asarray(v)
    if t_arr.size <= 1:
        return t_arr, v_arr
    diff = np.diff(t_arr)
    if not bool(np.any(diff < 0)):
        # 已单调不减：仅需去掉重复时间戳的旧值（保留最后值）
        if bool(np.all(diff != 0)):
            return t_arr, v_arr  # 严格递增：无需任何处理
        mask = np.empty(t_arr.shape, dtype=bool)
        mask[:-1] = diff != 0
        mask[-1] = True
        return t_arr[mask], v_arr[mask]
    order = np.argsort(t_arr, kind="stable")
    t_arr, v_arr = t_arr[order], v_arr[order]
    mask = np.empty(t_arr.shape, dtype=bool)
    mask[:-1] = np.diff(t_arr) != 0
    mask[-1] = True
    return t_arr[mask], v_arr[mask]
