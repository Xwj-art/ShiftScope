"""CANoe ASC 快速解析（性能热路径）。

python-can 的 ASCReader 逐帧用正则 + split + Message 对象构造：
257 万帧约 20s，是打开 ASC 的主要瓶颈。本模块用 C 扩展按固定列格式
批量解析文本，产出与 BLF 相同的 (fids, timestamps, datas, lengths)，
复用 can_source 的向量化去重解码路径，跳过逐帧 Python 循环。

C 扩展不可用时回退 python-can ASCReader，行为完全一致。
"""
from __future__ import annotations

import numpy as np

try:
    from . import _asc_fast_c as _C_EXT
except Exception:  # pragma: no cover
    _C_EXT = None

MAX_DATA_LEN = 64


class ASCFastError(Exception):
    """快速解析失败（格式不符），调用方应回退 python-can。"""


def extract_frames(path: str):
    """返回 (fids: int64[], timestamps: float64[], datas: uint8[N,64], lengths: int64[])。

    与 python-can Message 等价：arbitration_id 去掉扩展标志，data 定长矩阵，
    lengths 给出每帧有效字节数。仅支持经典 CAN 数据帧（CANoe ASC 的 'd' 行），
    其余帧类型（FD/错误帧/远程帧）在 can_source 中回退 python-can 全量解析。
    """
    if _C_EXT is None:
        raise ASCFastError("ASC C 扩展不可用")
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError as exc:
        raise ASCFastError(f"读取 ASC 失败: {exc}") from exc
    try:
        return _C_EXT.parse(text)
    except (ValueError, TypeError, MemoryError) as exc:
        raise ASCFastError(f"ASC C 扩展解析失败: {exc}") from exc


def supported(path: str) -> bool:
    """快速路径是否支持该文件：抽样确认全部数据行都是经典 CAN 'd' 帧。"""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for i, line in enumerate(fh):
                if i < 4:  # 跳过元数据头
                    continue
                parts = line.split()
                if not parts or parts[0].startswith(("/", ";")):
                    continue
                # 经典 CAN 行 >=6 字段且字段5（索引4）为 'd'；
                # 错误帧（如 "0.045428 5 ErrorFrame"）C 扩展也产出占位帧，允许
                if len(parts) < 6:
                    if len(parts) == 3 and "error" in parts[2].lower():
                        continue
                    return False
                if parts[4] != "d":
                    return False
                if i > 8192:  # 抽样前 8192 行足够判断文件整体类型
                    break
        return True
    except OSError:
        return False
