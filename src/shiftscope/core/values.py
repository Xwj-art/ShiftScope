"""core.values —— 信号取值的统一规范化（值语义的唯一定点）。

真实数据来源不同，取值形态也不同：
- CSV / CANoe ASC / DBC 解码 → 数值（int / float / numpy 标量）
- INCA / ETAS MDF3（本例 .dat）→ 字符串枚举（numpy.bytes_，如 b'GSEQce_e_DecreaseLoad'）

契约把值抽象为 ``Value = float | str``。本模块提供三个函数：

- ``norm_value(v)``  → 把任意原始采样值归一成 ``float`` 或 ``str``（可哈希、可比较）
- ``value_key(v)``   → 归一值再包一层类型标签，避免 ``1`` 与 ``"1"`` 撞 key
- ``format_value(v)``→ 供 UI / 日志展示的可读文本

设计要点：
- 归一化必须是**幂等**的：norm_value(norm_value(v)) == norm_value(v)
- 数值统一保留 6 位小数（与旧契约 round(float(v), 6) 一致）
- 字符串去掉首尾空白；bytes 按 utf-8 解码，解码失败用 latin-1 兜底（不丢字节）
"""

from __future__ import annotations

import math

import numpy as np

#: 值类型别名：数值或字符串枚举
Value = float | str


def norm_value(v) -> Value:
    """把任意采样值归一成 float 或 str。幂等。"""
    # 热路径：Python float/str 是引擎里 99% 的取值，直接用 math.isfinite，
    # 避开 isinstance 链与 numpy 标量判定（实测快 ~3x，语义严格一致）。
    if type(v) is float:
        return round(v, 6) if math.isfinite(v) else str(v)
    if type(v) is str:
        return v.strip()
    if isinstance(v, (bytes, bytearray, np.bytes_)):
        raw = bytes(v)
        try:
            return raw.decode("utf-8").strip()
        except UnicodeDecodeError:
            return raw.decode("latin-1").strip()
    if isinstance(v, (str, np.str_)):
        return str(v).strip()
    if isinstance(v, (bool, np.bool_)):
        return float(bool(v))
    if isinstance(v, (int, float, np.integer, np.floating)):
        f = float(v)
        # NaN / Inf 视为字符串，避免污染数值比较
        if not np.isfinite(f):
            return str(v)
        return round(f, 6)
    # 其他类型（如 enum）→ 字符串兜底
    return str(v).strip()


def value_key(v) -> tuple[str, Value]:
    """带类型标签的归一 key，供 dict / set 使用。

    类型标签确保数值 1.0 与字符串 "1" 不冲突。
    """
    # 热路径：与 norm_value 的快路径保持一致，省掉一次函数调用。
    if type(v) is float:
        return ("n", round(v, 6)) if math.isfinite(v) else ("s", str(v))
    if type(v) is str:
        return ("s", v.strip())
    nv = norm_value(v)
    return ("n", nv) if isinstance(nv, float) else ("s", nv)


def format_value(v) -> str:
    """供 UI / issue 展示的可读文本。"""
    nv = norm_value(v)
    if isinstance(nv, float):
        # 整数值不带小数点，更易读
        return str(int(nv)) if nv.is_integer() else f"{nv:g}"
    return nv
