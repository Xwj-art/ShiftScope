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


def open_can(path: str, fmt: str, dbc_paths: list[str] | None) -> DataBundle:
    """打开 BLF/ASC 文件并用 DBC 解码，返回单个 Recording 的 DataBundle（eager）。"""
    if not dbc_paths:
        raise ConfigError(f"解析 {fmt} 文件 {path} 必须提供 dbc_paths")

    # 延迟 import can：BLF 快速路径完全不用 python-can，而 `import can` 会
    # 连带加载 can.io.mf4 → asammdf（实测 0.6~0.8s）。只在回退路径/ASC 时导入。
    abspath = os.path.abspath(path)
    msg_by_id = _load_dbc_messages(dbc_paths)
    name_map = _export_signal_names(msg_by_id)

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

    def _consume_vectorized(fids, timestamps, datas, dlen, frame_plan, samples, units, groups) -> None:
        """向量化解码：只对唯一的 (fid,data) 调用 cantools，再广播回所有帧。

        结构（按 fid 分组，替代旧的「全信号 × 全唯一帧 NaN 大数组 + 标量写」）：
        1. lexsort 去重：把 payload 按 8 字节打包成 int64 列，lexsort + 边界
           检测替代 structured np.unique（实测 2.2x，分组结果完全一致）；
        2. 唯一帧按 fid 天然连续（fid 是主排序键），逐 fid 解码其唯一帧；
        3. 每个信号列用列表推导一次成型（per-fid 小数组），fancy 索引广播回
           该 fid 的全部帧——消除旧实现 N_unique × N_signals 的 NaN 数组
           （BLF 842 信号 × 9.8 万唯一帧 ≈ 660MB）与 174 万次标量写。
        """
        if fids.size == 0:
            return
        # 1. 只保留 DBC 定义的报文
        valid_ids = np.fromiter(frame_plan.keys(), dtype=np.int64)
        keep = np.isin(fids, valid_ids)
        if not keep.any():
            return
        fids = fids[keep]
        timestamps = timestamps[keep]
        datas = datas[keep]
        dlen = dlen[keep]

        # 2. 联合去重 (fid, data payload)：lexsort + 边界检测。
        #    关键裁剪：只用实际有效数据宽度（经典 CAN=8），不拿满 64 列去排。
        #    超出有效长度的字节清零，确保同值不同 padding 视为同一帧。
        n = fids.size
        width = int(dlen.max()) if dlen.size else 0
        if width <= 0:
            return
        mask = np.arange(width)[None, :] < dlen[:, None]
        payload = (datas[:, :width] * mask).astype(np.uint8)
        # 打包成 8 字节 int64 列（不足补零），fid 为主排序键
        kcols = (width + 7) // 8
        if kcols * 8 != width:
            padded = np.zeros((n, kcols * 8), dtype=np.uint8)
            padded[:, :width] = payload
            payload = padded
        cols = np.ascontiguousarray(payload).view("<i8")  # (n, kcols)
        order = np.lexsort(
            tuple(cols[:, j] for j in range(kcols - 1, -1, -1)) + (fids,)
        )
        sf = fids[order]
        sc = cols[order]
        is_new = np.diff(sf) != 0
        for j in range(kcols):
            is_new |= np.diff(sc[:, j]) != 0
        starts = np.concatenate(([0], np.nonzero(is_new)[0] + 1))
        n_uniq = int(starts.size)
        inverse = np.empty(n, dtype=np.int64)
        inverse[order] = np.repeat(
            np.arange(n_uniq), np.diff(np.concatenate((starts, [n])))
        )
        u_fid = sf[starts]
        u_data = payload[order[starts]]  # (n_uniq, kcols*8) uint8
        # 每个唯一帧的有效长度（组内最大，供 decode 切片）
        u_len = np.zeros(n_uniq, dtype=np.int64)
        np.maximum.at(u_len, inverse, dlen)

        # 3. 逐 fid 解码其唯一帧，按信号列向量化广播回帧。
        #    唯一帧按 fid 有序 → fid 组是连续切片；帧侧先按 fid 稳定排序一次，
        #    各 fid 的帧索引也是连续切片（避免逐 fid 全表 nonzero 扫描）。
        fid_bounds = np.concatenate(
            ([0], np.nonzero(np.diff(u_fid) != 0)[0] + 1, [n_uniq])
        )
        fr_order = np.argsort(fids, kind="stable")
        fr_fid = fids[fr_order]
        fr_bounds = np.concatenate(
            ([0], np.nonzero(np.diff(fr_fid) != 0)[0] + 1, [n])
        )
        # 帧侧 fid → (fr_start, fr_end) 快速定位（fr_fid 升序）
        fr_fid_vals = fr_fid[fr_bounds[:-1]]
        fr_pos = {int(fv): i for i, fv in enumerate(fr_fid_vals)}

        for bi in range(fid_bounds.size - 1):
            u0, u1 = int(fid_bounds[bi]), int(fid_bounds[bi + 1])
            fid = int(u_fid[u0])
            plan = frame_plan.get(fid)
            if plan is None:
                continue
            message, sig_plan, msg_name = plan
            m = u1 - u0
            # 解码该 fid 的全部唯一帧（cantools 逐帧，次数=唯一帧数，无法避免）
            decoded_list: list = []
            for ui in range(u0, u1):
                raw = u_data[ui, : int(u_len[ui])].tobytes()
                try:
                    decoded_list.append(message.decode(raw, decode_choices=False))
                except Exception:
                    decoded_list.append(None)
            # 帧侧：该 fid 的全部帧 → 局部唯一索引
            fi = fr_pos.get(fid)
            if fi is None:
                continue
            fr = fr_order[int(fr_bounds[fi]): int(fr_bounds[fi + 1])]
            loc = inverse[fr] - u0
            t_fr = timestamps[fr]
            for sig_name, export_name, unit in sig_plan:
                # 快路径：cantools decode_choices=False 返回数值，直接成列；
                # 罕见的不可转 float 值走慢路径逐项兜底（与旧实现语义一致：
                # 解码失败/信号缺失/不可转 → 该点 NaN，不进 samples）。
                try:
                    col = np.array(
                        [
                            d[sig_name] if (d is not None and sig_name in d) else np.nan
                            for d in decoded_list
                        ],
                        dtype=np.float64,
                    )
                except (TypeError, ValueError):
                    col = np.empty(m, dtype=np.float64)
                    for i, d in enumerate(decoded_list):
                        try:
                            col[i] = (
                                float(d[sig_name])
                                if (d is not None and sig_name in d)
                                else np.nan
                            )
                        except (TypeError, ValueError):
                            col[i] = np.nan
                v = col[loc]
                ok = ~np.isnan(v)
                if not ok.any():
                    continue
                samples[export_name] = (t_fr[ok], v[ok])
                units[export_name] = unit
                groups[export_name] = msg_name

    def _consume(fid: int, timestamp: float, data: bytes) -> None:
        """把一帧解码后追加到各信号的时间/值列表（解码缓存跨帧复用）。"""
        plan = frame_plan.get(fid)
        if plan is None:
            return  # DBC 未定义的报文跳过
        message, sig_plan, msg_name = plan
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
            return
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

    try:
        if fmt == "blf":
            # 快速路径：向量化解析 BLF + 向量化去重解码，跳过逐帧 Python 循环。
            # 该路径已全量校验 fid/时间戳/data 与 python-can 一致；格式异常时回退。
            try:
                from .blf_fast import BLFFastError, extract_frames

                fids, timestamps, datas, dlen = extract_frames(abspath)
                _consume_vectorized(fids, timestamps, datas, dlen, frame_plan, samples, units, groups)
            except BLFFastError:
                # 快速路径格式异常 → 清空已产出数据，用 python-can 重来
                import can

                samples.clear()
                units.clear()
                groups.clear()
                decode_cache.clear()
                with can.BLFReader(abspath) as reader:
                    for frame in reader:
                        _consume(
                            frame.arbitration_id,
                            float(frame.timestamp),
                            bytes(frame.data),
                        )
        elif fmt == "asc":
            # ASC 快速路径：C 扩展批量解析 + 向量化去重解码，跳过逐帧 Python 循环。
            # 已全量校验 257 万帧 fid/时间戳/data 与 python-can 一致；格式异常回退。
            fast_ok = False
            try:
                from .asc_fast import ASCFastError, extract_frames, supported as asc_supported

                if asc_supported(abspath):
                    fids, timestamps, datas, dlen = extract_frames(abspath)
                    _consume_vectorized(fids, timestamps, datas, dlen, frame_plan, samples, units, groups)
                    fast_ok = True
            except (ASCFastError, ImportError, OSError, ValueError):
                pass
            if not fast_ok:
                import can

                with can.ASCReader(abspath) as reader:
                    for frame in reader:
                        _consume(
                            frame.arbitration_id,
                            float(frame.timestamp),
                            bytes(frame.data),
                        )
        else:
            import can

            reader_cls = getattr(can, _READERS[fmt])
            with reader_cls(abspath) as reader:
                for frame in reader:
                    _consume(
                        frame.arbitration_id,
                        float(frame.timestamp),
                        bytes(frame.data),
                    )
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
                **meta_kwargs(v_arr, name=name, unit=units[name]),
            )
        )

    recording = Recording(file=abspath, format=fmt, catalog=catalog, series=series)
    return DataBundle([recording])
