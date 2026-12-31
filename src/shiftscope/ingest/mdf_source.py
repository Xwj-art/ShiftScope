"""ingest.mdf_source —— MDF/MF4 数据源（asammdf 实现，契约 §4）。

catalog 来自 channels_db（SignalMeta 填 name/unit/channel_group/source）；
Recording 用惰性 loader：get() 时才 mdf.get()，时间轴转秒（float64）。
asammdf 通道可能重名：重名时在 catalog 名后加 "#组号" 后缀并保证 get 可取。
"""

from __future__ import annotations

import logging
import os
import time

import numpy as np

from ..core.errors import ShiftScopeError
from ..core.models import DataBundle, Recording, SignalMeta, SignalSeries
from .text_source import _dedupe_keep_last

LOG = logging.getLogger(__name__)


def _iter_channel_entries(mdf) -> list[tuple[str, str, int, int]]:
    """枚举 (catalog名, 通道名, 组号, 通道索引)，跳过主时间通道。

    重名通道（多组出现同名）按 "#组号" 加后缀区分。
    MDF3 的 ``\\XCP:1`` 通道常在 channels_db 同时注册带后缀与去后缀别名：
    仅保留一个（优先去后缀名），并过滤 ``$`` 开头的元数据通道，
    避免在信号树里出现 378 条重复行。
    """
    masters = getattr(mdf, "masters_db", {}) or {}
    channels_db = mdf.channels_db
    entries: list[tuple[str, str, int, int]] = []
    for name, occurrences in channels_db.items():
        if name.startswith("$"):
            continue
        if name.endswith("\\XCP:1") and name[:-6] in channels_db:
            continue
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
    """每个 group 只读组头 cycles_nr + master 首尾两个采样，不把整组读入内存。

    过去调用 ``mdf.get_master(group)`` 会把 83,206 cycles 的时间轴全部读入
    并常驻，打开一次真实 65MB 文件 rss +66MB；这里用 record_offset/record_count
    只读首尾时间戳（实测 <1ms），样本数直接取 channel_group.cycles_nr。
    """
    spans: dict[int, tuple[int, float, float]] = {}
    for group in groups:
        try:
            cg = mdf.groups[group].channel_group
            count = int(cg.cycles_nr)
            if count <= 0:
                continue
            t0 = np.asarray(mdf.get_master(group, record_count=1), dtype=np.float64)
            t1 = np.asarray(
                mdf.get_master(group, record_offset=count - 1, record_count=1),
                dtype=np.float64,
            )
            if t0.size and t1.size:
                spans[group] = (count, float(t0[0]), float(t1[-1]))
            else:
                spans[group] = (count, 0.0, 0.0)
        except Exception:
            continue
    return spans


def open_mdf(path: str) -> DataBundle:
    """打开 MF4/MDF3：只读 header/catalog，信号采样在首次 get() 时按需加载。

    以前打开时会把 759 个通道全部 get 一遍并计算出现值，真实 194MB 日志约 20 秒；
    现在打开只读组级 master 时间范围，用户选择离散或分析用到某信号时才解析该通道。
    """
    import asammdf

    t0 = time.perf_counter()
    abspath = os.path.abspath(path)
    try:
        mdf = asammdf.MDF(abspath)
    except Exception as exc:
        LOG.exception("打开 MDF 失败: %s", abspath)
        raise ShiftScopeError(f"MF4 打开失败 {abspath}: {exc}") from exc
    t_parse = time.perf_counter()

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
    LOG.info("打开 MDF: %s | 解析 %.2fs + 目录 %d 信号 %.2fs | 合计 %.2fs",
             abspath, t_parse - t0, len(catalog), time.perf_counter() - t_parse,
             time.perf_counter() - t0)
    if not catalog:
        LOG.warning("MDF 目录为空（没有可用通道）: %s", abspath)
    return DataBundle([recording])
