"""ingest.can_source —— BLF 与 CANoe ASC 共用数据源（契约 §4）。

python-can 读报文 + cantools DBC 解码；eager 单遍解码全部报文。
信号名用 DBC 信号名；多条报文含同名信号时加 "报文名." 前缀区分。
时间轴取 msg.timestamp（float 秒）。

性能要点（真实 ASC 文件可达 257 万帧）：
- DBC 解析结果按路径缓存，多文件/换 DBC 时不重复解析；
- 解码缓存 (frame_id, data) → 值字典：日志中大量重复帧（空闲/心跳帧）只解码一次；
- 预处理帧 ID → 信号名映射，热循环内不做字典二次查找。
"""

from __future__ import annotations

import os
from collections import Counter

import numpy as np

from ..core.errors import ConfigError, ShiftScopeError
from ..core.models import DataBundle, Recording, SignalMeta, SignalSeries
from .values import meta_kwargs, sort_and_dedupe

# 支持的 CAN 日志格式 → python-can Reader 类名
_READERS = {"blf": "BLFReader", "asc": "ASCReader"}

# DBC 解析缓存：key = (绝对路径, mtime, size) → frame_id → Message
# 避免多文件加载、重新配置信号时重复解析同一个 DBC。
_DBC_CACHE: dict[tuple, dict[int, object]] = {}

# 单帧解码结果缓存上限（防止高熵数据把内存吃满）
_DECODE_CACHE_MAX = 200_000


def _dbc_cache_key(dbc: str) -> tuple:
    try:
        st = os.stat(dbc)
        return (os.path.abspath(dbc), st.st_mtime_ns, st.st_size)
    except OSError:
        return (os.path.abspath(dbc), None, None)


def _load_dbc_messages(dbc_paths: list[str]):
    """加载全部 DBC，返回 frame_id → cantools Message 的映射（先加载者优先）。

    带缓存：同一 DBC 文件（路径+mtime+大小不变）只解析一次。
    """
    import cantools

    msg_by_id: dict[int, object] = {}
    for dbc in dbc_paths:
        key = _dbc_cache_key(dbc)
        cached = _DBC_CACHE.get(key)
        if cached is None:
            try:
                db = cantools.database.load_file(dbc)
            except Exception as exc:  # cantools 异常类型不一，统一包装为 ConfigError
                raise ConfigError(f"DBC 加载失败 {dbc}: {exc}") from exc
            cached = {m.frame_id: m for m in db.messages}
            _DBC_CACHE[key] = cached
        for frame_id, message in cached.items():
            msg_by_id.setdefault(frame_id, message)
    if not msg_by_id:
        raise ConfigError(f"DBC 中没有任何报文定义: {dbc_paths}")
    return msg_by_id


def _export_signal_names(msg_by_id: dict[int, object]) -> dict[tuple[int, str], str]:
    """(frame_id, DBC信号名) → 导出信号名；多条报文同名时加 "报文名." 前缀。"""
    name_count: Counter[str] = Counter(
        signal.name for message in msg_by_id.values() for signal in message.signals
    )
    mapping: dict[tuple[int, str], str] = {}
    for frame_id, message in msg_by_id.items():
        for signal in message.signals:
            if name_count[signal.name] > 1:
                export_name = f"{message.name}.{signal.name}"
            else:
                export_name = signal.name
            mapping[(frame_id, signal.name)] = export_name
    return mapping


def open_can(path: str, fmt: str, dbc_paths: list[str] | None) -> DataBundle:
    """打开 BLF/ASC 文件并用 DBC 解码，返回单个 Recording 的 DataBundle（eager）。"""
    if not dbc_paths:
        raise ConfigError(f"解析 {fmt} 文件 {path} 必须提供 dbc_paths")

    import can

    abspath = os.path.abspath(path)
    msg_by_id = _load_dbc_messages(dbc_paths)
    name_map = _export_signal_names(msg_by_id)

    reader_cls = getattr(can, _READERS[fmt])

    # 预处理：frame_id → (message, [(信号名, 导出名, 单位)], 报文名)
    # 热循环内不再重复查 name_map / 读 signal.unit。
    frame_plan: dict[int, tuple] = {}
    for fid, message in msg_by_id.items():
        plan = [
            (sig.name, name_map[(fid, sig.name)], sig.unit or "")
            for sig in message.signals
            if (fid, sig.name) in name_map
        ]
        frame_plan[fid] = (message, plan, message.name)

    # export_name -> (时间列表, 值列表)；catalog 顺序按首次出现
    samples: dict[str, tuple[list[float], list[float]]] = {}
    units: dict[str, str] = {}
    groups: dict[str, str] = {}

    # 解码缓存：相同 (frame_id, data) 只解码一次。真实日志里空闲/心跳帧
    # 的 data 大量重复，能显著减少 cantools 的 Python 解码调用次数。
    decode_cache: dict[tuple[int, bytes], dict[str, object] | None] = {}

    try:
        with reader_cls(abspath) as reader:
            for frame in reader:
                fid = frame.arbitration_id
                plan = frame_plan.get(fid)
                if plan is None:
                    continue  # DBC 未定义的报文跳过
                message, sig_plan, msg_name = plan

                data = bytes(frame.data)
                cache_key = (fid, data)
                if cache_key in decode_cache:
                    decoded = decode_cache[cache_key]
                else:
                    try:
                        decoded = message.decode(data, decode_choices=False)
                    except Exception:
                        decoded = None  # 长度不符等坏帧跳过
                    if len(decode_cache) < _DECODE_CACHE_MAX:
                        decode_cache[cache_key] = decoded
                if not decoded:
                    continue

                timestamp = float(frame.timestamp)
                for sig_name, export_name, unit in sig_plan:
                    if sig_name not in decoded:
                        continue
                    try:
                        value = float(decoded[sig_name])
                    except (TypeError, ValueError):
                        continue  # 非数值信号值跳过
                    entry = samples.get(export_name)
                    if entry is None:
                        entry = ([], [])
                        samples[export_name] = entry
                        units[export_name] = unit
                        groups[export_name] = msg_name
                    entry[0].append(timestamp)
                    entry[1].append(value)
    except ConfigError:
        raise
    except Exception as exc:
        raise ShiftScopeError(f"读取 {fmt} 文件失败 {abspath}: {exc}") from exc

    series: dict[str, SignalSeries] = {}
    catalog: list[SignalMeta] = []
    for name, (t_list, v_list) in samples.items():
        # 真实 CANoe 日志多路帧交错会造成时间戳局部回退，需稳定排序后再去重
        t_arr, v_arr = sort_and_dedupe(t_list, v_list)
        v_arr = v_arr.astype(np.float64, copy=False)
        series[name] = SignalSeries(
            name, t_arr, v_arr, unit=units[name], source=abspath
        )
        catalog.append(
            SignalMeta(
                name=name,
                unit=units[name],
                source=abspath,
                channel_group=groups[name],
                sample_count=int(t_arr.size),
                t_min=float(t_arr[0]) if t_arr.size else 0.0,
                t_max=float(t_arr[-1]) if t_arr.size else 0.0,
                **meta_kwargs(v_arr),
            )
        )

    recording = Recording(file=abspath, format=fmt, catalog=catalog, series=series)
    return DataBundle([recording])
