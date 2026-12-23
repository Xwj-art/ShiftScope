"""ingest.mdf_source —— MDF/MF4 数据源（asammdf 实现，契约 §4）。

catalog 来自 channels_db（SignalMeta 填 name/unit/channel_group/source）；
Recording 用惰性 loader：get() 时才 mdf.get()，时间轴转秒（float64）。
asammdf 通道可能重名：重名时在 catalog 名后加 "#组号" 后缀并保证 get 可取。
"""

from __future__ import annotations

import os

import numpy as np

from ..core.errors import ShiftScopeError
from ..core.models import DataBundle, Recording, SignalMeta, SignalSeries
from .text_source import _dedupe_keep_last


def _iter_channel_entries(mdf) -> list[tuple[str, str, int, int]]:
    """枚举 (catalog名, 通道名, 组号, 通道索引)，跳过主时间通道。

    重名通道（多组出现同名）按 "#组号" 加后缀区分。
    """
    masters = getattr(mdf, "masters_db", {}) or {}
    entries: list[tuple[str, str, int, int]] = []
    for name, occurrences in mdf.channels_db.items():
        # 只保留数据通道；主时间通道（每组的 master）不进 catalog
        occurrences = tuple(
            (group, index)
            for group, index in occurrences
            if masters.get(group) != index
        )
        if not occurrences:
            continue
        if len(occurrences) == 1:
            group, index = occurrences[0]
            entries.append((name, name, group, index))
        else:
            for group, index in occurrences:
                entries.append((f"{name}#{group}", name, group, index))
    return entries


def _channel_unit(mdf, group: int, index: int) -> str:
    """从通道块读取单位；失败容忍为空串。"""
    try:
        return str(mdf.groups[group].channels[index].unit or "")
    except Exception:
        return ""


def _channel_value_codes(mdf, group: int, index: int) -> tuple[tuple[str, float], ...]:
    """从 MDF3 文本表转换（conversion_type=11）提取 枚举文本 → 数值码。

    只用于 UI 显示「真实值（数字）」；枚举文本本身的语义以用户标注为准。
    """
    try:
        ch = mdf.groups[group].channels[index]
        conv = getattr(ch, "conversion", None)
        if conv is None:
            return ()
        pairs: list[tuple[str, float]] = []
        i = 0
        while True:
            text = getattr(conv, f"text_{i}", None)
            val = getattr(conv, f"param_val_{i}", None)
            if text is None or val is None:
                break
            if isinstance(text, (bytes, bytearray)):
                s = bytes(text).split(b"\x00")[0].decode("utf-8", errors="ignore").strip()
            else:
                s = str(text).strip("\x00").strip()
            if s:
                try:
                    pairs.append((s, float(val)))
                except (TypeError, ValueError):
                    pass
            i += 1
        return tuple(pairs)
    except Exception:
        return ()


def _group_time_spans(mdf, groups: set[int]) -> dict[int, tuple[int, float, float]]:
    """每个 group 只读一次 master，得到该组所有通道共享的样本数/时间范围。"""
    spans: dict[int, tuple[int, float, float]] = {}
    for group in groups:
        try:
            t = np.asarray(mdf.get_master(group), dtype=np.float64)
            if t.size:
                spans[group] = (int(t.size), float(t[0]), float(t[-1]))
        except Exception:
            continue
    return spans


def open_mdf(path: str) -> DataBundle:
    """打开 MF4/MDF3：只读 header/catalog，信号采样在首次 get() 时按需加载。

    以前打开时会把 759 个通道全部 get 一遍并计算出现值，真实 194MB 日志约 20 秒；
    现在打开只读组级 master 时间范围，用户选择离散或分析用到某信号时才解析该通道。
    """
    import asammdf

    abspath = os.path.abspath(path)
    try:
        mdf = asammdf.MDF(abspath)
    except Exception as exc:
        raise ShiftScopeError(f"MF4 打开失败 {abspath}: {exc}") from exc

    entries = _iter_channel_entries(mdf)
    entry_map = {disp: (name, group, index) for disp, name, group, index in entries}
    spans = _group_time_spans(mdf, {group for _d, _n, group, _i in entries})

    catalog: list[SignalMeta] = []
    for disp, _, group, index in entries:
        count, t_min, t_max = spans.get(group, (0, 0.0, 0.0))
        meta = SignalMeta(
            name=disp,
            unit=_channel_unit(mdf, group, index),
            source=abspath,
            channel_group=str(group),
            sample_count=count,
            t_min=t_min,
            t_max=t_max,
            value_codes=_channel_value_codes(mdf, group, index),
        )
        catalog.append(meta)

    def _loader(display_name: str) -> SignalSeries:
        ch_name, group, index = entry_map[display_name]  # KeyError → UnknownSignalError
        sig = mdf.get(ch_name, group=group, index=index)
        t_arr = np.asarray(sig.timestamps, dtype=np.float64)  # asammdf 时间轴单位即秒
        v_arr = np.asarray(sig.samples)
        mask = _dedupe_keep_last(t_arr)
        return SignalSeries(
            display_name,
            t_arr[mask],
            v_arr[mask],
            unit=str(sig.unit or ""),
            source=abspath,
        )

    recording = Recording(
        file=abspath,
        format="mf4",
        catalog=catalog,
        loader=_loader,
    )
    return DataBundle([recording])
