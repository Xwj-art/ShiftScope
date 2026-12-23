"""ingest.can_source —— BLF 与 CANoe ASC 共用数据源（契约 §4）。

打开时只读取原始帧（fid / 时间戳 / 数据）并建立信号目录，不解码任何信号：
- 信号目录（SignalMeta）的名称、单位、报文组来自 DBC；
- 样本数与时间范围由帧按报文统计（无需解码）；
- 信号值真正用到时才按需解码：Recording.get(name) 只解该信号所属报文的帧。

因此打开大文件不再做「全量信号解码 + 回填」，耗时只与读帧有关。
信号名用 DBC 信号名；多条报文含同名信号时加 "报文名." 前缀区分。
时间轴取 msg.timestamp（float 秒）。
"""

from __future__ import annotations

import os
from collections import Counter

import numpy as np

from ..core.errors import ConfigError, ShiftScopeError
from ..core.models import DataBundle, Recording, SignalMeta, SignalSeries
from .values import sort_and_dedupe

# 支持的 CAN 日志格式 → python-can Reader 类名（仅回退路径使用）
_READERS = {"blf": "BLFReader", "asc": "ASCReader"}


# DBC 解析缓存：key = (绝对路径, mtime, size) → frame_id → Message
# 避免多文件加载、重新配置信号时重复解析同一个 DBC。
_DBC_CACHE: dict[tuple, dict[int, object]] = {}


def _dbc_cache_key(dbc: str) -> tuple:
    try:
        st = os.stat(dbc)
        return (os.path.abspath(dbc), st.st_mtime_ns, st.st_size)
    except OSError:
        return (os.path.abspath(dbc), None, None)


def _load_dbc_messages(dbc_paths: list[str]):
    """加载全部 DBC，返回 frame_id → cantools Message 的映射（先加载者优先）。

    带缓存：同一 DBC 文件（路径+mtime+大小不变）只解析一次。
    一次加载会话中主进程预解析并注入的共享映射若签名匹配，直接复用。
    """
    # 进程池子进程：主进程已预解析同签名 DBC → 不 import cantools、不解析文件
    shared = _DBC_CACHE.get(_SHARED_DBC_KEY)
    if shared is not None and _SHARED_DBC_SIGNATURE == _dbc_signature(dbc_paths):
        return shared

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


def prime_dbc_cache(dbc_paths: list[str] | None) -> dict[int, object] | None:
    """主进程预解析一次 DBC，供整个加载会话复用。

    一次加载会话（可能含多个数据文件）中，同一 DBC 只应解析一次。
    并行加载时子进程无法共享主进程内存，但 cantools Message 对象可 pickle
    （已实测 122KB/50 报文、decode 结果一致），因此主进程预解析后通过
    ProcessPoolExecutor initializer 注入每个子进程即可，避免每进程重复
    import cantools（0.66s）+ 解析 DBC。

    返回 (signature, msg_by_id)，供进程池 initializer 注入；无 DBC 时返回 None。
    """
    if not dbc_paths:
        return None
    paths = list(dbc_paths)
    return (_dbc_signature(paths), _load_dbc_messages(paths))


_SHARED_DBC_KEY = ("__shared_dbc_messages__", None, None)
_SHARED_DBC_SIGNATURE: tuple | None = None


def set_shared_dbc_messages(shared: tuple | None) -> None:
    """子进程 initializer：接收主进程预解析的 DBC 映射及其签名。

    shared = (signature, msg_by_id)。signature 为 DBC 路径+mtime+size 的
    元组；只有请求签名匹配时才使用共享映射，避免不同 DBC 集合串味。
    """
    global _SHARED_DBC_SIGNATURE
    if shared is None:
        return
    sig, msg_by_id = shared
    _SHARED_DBC_SIGNATURE = sig
    _DBC_CACHE[_SHARED_DBC_KEY] = msg_by_id


def _dbc_signature(dbc_paths: list[str]) -> tuple:
    return tuple(_dbc_cache_key(p) for p in dbc_paths)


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


def _read_frames(path: str, fmt: str):
    """读取全部原始帧：返回 (fids, timestamps, datas[N, W], dlen)。"""
    if fmt == "blf":
        # 快速路径：C 扩展/向量化解析 BLF；格式异常时回退 python-can。
        try:
            from .blf_fast import BLFFastError, extract_frames

            return extract_frames(path)
        except BLFFastError:
            pass
        return _read_frames_fallback(path, fmt)
    if fmt == "asc":
        # 快速路径：C 扩展批量解析经典 CAN ASC；不支持或异常时回退 python-can。
        try:
            from .asc_fast import ASCFastError, extract_frames, supported

            if supported(path):
                return extract_frames(path)
        except (ASCFastError, ImportError, OSError, ValueError):
            pass
        return _read_frames_fallback(path, fmt)
    return _read_frames_fallback(path, fmt)


def _read_frames_fallback(path: str, fmt: str):
    """python-can 逐帧回退读取，结果与快速路径同构（datas 定宽 uint8 矩阵）。"""
    import can

    reader_cls = getattr(can, _READERS[fmt])
    fids: list[int] = []
    stamps: list[float] = []
    rows: list[bytes] = []
    with reader_cls(path) as reader:
        for frame in reader:
            fids.append(int(frame.arbitration_id))
            stamps.append(float(frame.timestamp))
            rows.append(bytes(frame.data))
    if not fids:
        return (
            np.empty(0, dtype=np.int64),
            np.empty(0, dtype=np.float64),
            np.zeros((0, 0), dtype=np.uint8),
            np.empty(0, dtype=np.int64),
        )
    widths = [len(r) for r in rows]
    datas = np.zeros((len(rows), max(1, max(widths))), dtype=np.uint8)
    for i, row in enumerate(rows):
        if row:
            datas[i, : len(row)] = np.frombuffer(row, dtype=np.uint8)
    return (
        np.asarray(fids, dtype=np.int64),
        np.asarray(stamps, dtype=np.float64),
        datas,
        np.asarray(widths, dtype=np.int64),
    )


class _CanSignalLoader:
    """按需解码单个信号：只解析该信号所属报文的帧，不碰其他报文。

    只保存 numpy 数组与普通字典，可 pickle：多进程加载返回主进程后仍可用。
    """

    #: 只缓存「信号数不多」的报文解码结果（唯一帧×信号矩阵），防止 250+ 信号的
    #: 大报文（如 TCU 状态帧）把上百 MB 长期留在内存里。
    _CACHE_MAX_SIGNALS = 64
    _CACHE_MAX_CELLS = 120_000  # 矩阵元素上限（约 1 MB / 报文）
    _CACHE_MAX_MESSAGES = 2

    def __init__(
        self, source: str, dbc_paths: list[str],
        fids: np.ndarray, timestamps: np.ndarray, datas: np.ndarray, dlen: np.ndarray,
        spans: dict[int, tuple[int, int, int, float, float]],
        index: dict[str, tuple[int, str, str]],
    ) -> None:
        self._source = source
        self._dbc_paths = list(dbc_paths)
        self._fids = fids                # 已按 fid 稳定排序（同 fid 内保持原文件顺序）
        self._timestamps = timestamps
        self._datas = datas
        self._dlen = dlen
        self._spans = spans              # fid → (start, end, count, t_min, t_max)
        self._index = index              # 导出信号名 → (fid, DBC 信号名, 单位)
        # fid → (t, loc, signal_names, 唯一帧解码矩阵)。同报文的多个信号只需
        # 解码一次（如 ETC2_CurrentGear 与 ETC2_TargetGear 同属 ETC2_TCU1）。
        self._msg_cache: dict[int, tuple] = {}

    def __call__(self, name: str) -> SignalSeries:
        fid, sig_name, unit = self._index[name]  # KeyError → UnknownSignalError
        t, v = self._decode(fid, sig_name)
        return SignalSeries(name, t, v, unit=unit, source=self._source)

    def _decode(self, fid: int, sig_name: str):
        """解码指定报文的全部帧并抽出单个信号：去重后只对唯一帧调 cantools。

        同一报文的第二个信号直接复用已解码的唯一帧矩阵，不再重复解析帧。
        """
        cached = self._msg_cache.get(fid)
        if cached is not None:
            return self._column_from_matrix(cached, sig_name)

        built = self._decode_unique_frames(fid)
        if built is None:
            return np.empty(0, dtype=np.float64), np.empty(0, dtype=np.float64)
        t, loc, decoded, message = built

        if (len(message.signals) <= self._CACHE_MAX_SIGNALS
                and len(decoded) * len(message.signals) <= self._CACHE_MAX_CELLS):
            names = [sig.name for sig in message.signals]
            mat = np.full((len(decoded), len(names)), np.nan, dtype=np.float64)
            col_of = {name: i for i, name in enumerate(names)}
            for ui, dd in enumerate(decoded):
                if not dd:
                    continue
                for nm, val in dd.items():
                    j = col_of.get(nm)
                    if j is None:
                        continue
                    try:
                        mat[ui, j] = float(val)
                    except (TypeError, ValueError):
                        pass
            entry = (t, loc, names, mat)
            if len(self._msg_cache) >= self._CACHE_MAX_MESSAGES:
                self._msg_cache.pop(next(iter(self._msg_cache)))
            self._msg_cache[fid] = entry
            return self._column_from_matrix(entry, sig_name)

        # 信号很多的大报文：只构造本次请求的那一列，不缓存整张矩阵
        try:
            col = np.array(
                [
                    dd[sig_name] if (dd is not None and sig_name in dd) else np.nan
                    for dd in decoded
                ],
                dtype=np.float64,
            )
        except (TypeError, ValueError):
            col = np.empty(len(decoded), dtype=np.float64)
            for i, dd in enumerate(decoded):
                try:
                    col[i] = (
                        float(dd[sig_name])
                        if (dd is not None and sig_name in dd)
                        else np.nan
                    )
                except (TypeError, ValueError):
                    col[i] = np.nan
        v = col[loc]
        ok = ~np.isnan(v)
        t_ok, v_ok = sort_and_dedupe(t[ok], v[ok])
        return t_ok, v_ok.astype(np.float64, copy=False)

    @staticmethod
    def _column_from_matrix(cached, sig_name: str):
        t, loc, names, mat = cached
        j = names.index(sig_name)
        v = mat[:, j][loc]
        ok = ~np.isnan(v)
        t_ok, v_ok = sort_and_dedupe(t[ok], v[ok])
        return t_ok, v_ok.astype(np.float64, copy=False)

    def _decode_unique_frames(self, fid: int):
        """去重后只对唯一帧调 cantools，返回 (t, loc, decoded, message)。"""
        span = self._spans.get(fid)
        if span is None:
            return None
        s0, s1 = span[0], span[1]
        if s1 <= s0:
            return None
        t = self._timestamps[s0:s1]
        lens = self._dlen[s0:s1].astype(np.int64)
        width = int(lens.max())
        if width <= 0:
            return None
        d = self._datas[s0:s1, :width]
        mask = np.arange(width)[None, :] < lens[:, None]
        payload = np.where(mask, d, 0).astype(np.uint8)
        kcols = (width + 7) // 8
        if kcols * 8 != width:
            padded = np.zeros((s1 - s0, kcols * 8), dtype=np.uint8)
            padded[:, :width] = payload
        else:
            padded = np.ascontiguousarray(payload)
        cols = padded.view("<i8")
        order = np.lexsort(tuple(cols[:, j] for j in range(kcols - 1, -1, -1)))
        sp = padded[order]
        is_new = np.ones(sp.shape[0], dtype=bool)
        if sp.shape[0] > 1:
            is_new[1:] = np.any(sp[1:] != sp[:-1], axis=1)
        starts = np.flatnonzero(is_new)
        uniq_lens = np.maximum.reduceat(lens[order], starts)
        loc = np.empty(sp.shape[0], dtype=np.int64)
        loc[order] = np.cumsum(is_new) - 1

        message = _load_dbc_messages(self._dbc_paths)[fid]
        decoded: list = []
        for ui, st in enumerate(starts):
            raw = sp[st, : int(uniq_lens[ui])].tobytes()
            try:
                decoded.append(message.decode(raw, decode_choices=False))
            except Exception:
                decoded.append(None)
        return t, loc, decoded, message


def _group_frames(fids, timestamps, datas, dlen):
    """按 fid 稳定排序并裁剪数据宽度；返回 (frames, spans)。

    spans: fid → (start, end, count, t_min, t_max)。排序后同 fid 帧连续，
    且保持原文件内的先后顺序（t 轴单调性由 sort_and_dedupe 兜底）。
    """
    if fids.size == 0:
        return (
            (fids, timestamps, np.zeros((0, 0), dtype=np.uint8), dlen.astype(np.int64)),
            {},
        )
    order = np.argsort(fids, kind="stable")
    fids = fids[order]
    timestamps = timestamps[order]
    datas = datas[order]
    dlen = dlen[order].astype(np.int64, copy=False)
    width = int(dlen.max())
    if 0 < width < datas.shape[1]:
        datas = np.ascontiguousarray(datas[:, :width])
    uf, starts, counts = np.unique(fids, return_index=True, return_counts=True)
    tmin = np.minimum.reduceat(timestamps, starts)
    tmax = np.maximum.reduceat(timestamps, starts)
    spans = {
        int(f): (int(s), int(s + c), int(c), float(lo), float(hi))
        for f, s, c, lo, hi in zip(uf, starts, counts, tmin, tmax)
    }
    return (fids, timestamps, datas, dlen), spans


def open_can(path: str, fmt: str, dbc_paths: list[str] | None) -> DataBundle:
    """打开 BLF/ASC：只读帧 + 建立信号目录；信号值在 get() 时按需解码。"""
    if not dbc_paths:
        raise ConfigError(f"解析 {fmt} 文件 {path} 必须提供 dbc_paths")

    abspath = os.path.abspath(path)
    msg_by_id = _load_dbc_messages(dbc_paths)
    name_map = _export_signal_names(msg_by_id)

    # frame_id → (报文名, [(DBC信号名, 导出名, 单位)])
    frame_plan: dict[int, tuple] = {}
    for fid, message in msg_by_id.items():
        plan = [
            (sig.name, name_map[(fid, sig.name)], sig.unit or "")
            for sig in message.signals
            if (fid, sig.name) in name_map
        ]
        frame_plan[fid] = (message.name, plan)

    try:
        raw = _read_frames(abspath, fmt)
    except ConfigError:
        raise
    except ShiftScopeError:
        raise
    except Exception as exc:
        raise ShiftScopeError(f"读取 {fmt} 文件失败 {abspath}: {exc}") from exc
    (fids, timestamps, datas, dlen), spans = _group_frames(*raw)
    del raw

    catalog: list[SignalMeta] = []
    index: dict[str, tuple[int, str, str]] = {}  # 导出名 → (fid, DBC 信号名, 单位)
    for fid, (msg_name, sig_plan) in frame_plan.items():
        span = spans.get(fid)
        if span is None:
            continue
        _s0, _s1, count, t_min, t_max = span
        for sig_name, export_name, unit in sig_plan:
            catalog.append(
                SignalMeta(
                    name=export_name,
                    unit=unit,
                    source=abspath,
                    channel_group=msg_name,
                    sample_count=count,
                    t_min=t_min,
                    t_max=t_max,
                )
            )
            index[export_name] = (fid, sig_name, unit)

    loader = _CanSignalLoader(
        abspath, list(dbc_paths), fids, timestamps, datas, dlen, spans, index
    )
    recording = Recording(file=abspath, format=fmt, catalog=catalog, loader=loader)
    return DataBundle([recording])
