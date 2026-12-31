"""ingest.can_source —— BLF 与 CANoe ASC 共用数据源（契约 §4）。

采用「目录优先 + 三级按需读取」的懒加载设计（避免多文件一次性读帧卡死）：

1. **打开文件**：只扫描帧元数据（fid + 时间戳）或 BLF 文件头，建立信号目录
   （名称/单位来自 DBC，样本数与时间范围来自帧统计），**不保留帧数据**；
   多文件加载时只有第一个文件做元数据扫描，其余文件只读头部时间范围，
   共享同一份由 DBC 决定的信号目录（同一数据集报文集合一致）。
2. **选离散信号**：用户把信号标记为「离散」时，才逐文件读取该信号出现值
   （由 UI 后台线程调用 Recording.get，只解该信号所属报文的帧）。
3. **运行分析**：引擎逐文件调用 Recording.get 取通道信号值；每个文件
   只在需要时读一次帧（按需解码），读完即被下一个文件替换，内存恒定。

帧级缓存（`_FRAME_CACHE`）按「文件个数上限 + 内存字节预算」做 LRU：多文件
可同时驻留，超出预算才淘汰最久未用的文件（`SHIFTSCOPE_FRAME_CACHE_MB`
可调，默认 768MB）；`Recording._cache` 保存已解码的信号序列（每个信号
几千~几万点，体积小），二次访问不再读文件、也不再解码。
"""

from __future__ import annotations

import hashlib
import logging
import os
import pickle
import threading
import time
from collections import Counter, OrderedDict
from dataclasses import replace
from pathlib import Path

import numpy as np

from ..core.errors import ConfigError, ShiftScopeError
from ..core.models import DataBundle, Recording, SignalMeta, SignalSeries
from .values import sort_and_dedupe

LOG = logging.getLogger(__name__)

try:  # Rust 原生扩展（帧扫描 + 信号解码内核）；缺失时回退纯 Python / cantools
    from . import _shiftscope_native as _NATIVE
except Exception:  # pragma: no cover - 取决于本地是否已构建 .pyd
    _NATIVE = None


class _UniqueFrames:
    """报文去重后的唯一帧集合（供解码内核与 cantools 回退共用）。

    - matrix: uint8[N, width] 唯一帧负载矩阵（行连续、行内按最大宽度零填充）
    - lens:   int64[N] 唯一帧有效字节数
    - t/loc:  逐帧时间戳与「逐帧→唯一帧」下标（用于解码结果展开回逐帧）
    """

    __slots__ = ("t", "loc", "lens", "message", "matrix", "_payloads")

    def __init__(self, t, loc, lens, message, matrix):
        self.t = t
        self.loc = loc
        self.lens = lens
        self.message = message
        self.matrix = matrix
        self._payloads = None

    @property
    def payloads(self):
        """bytes 列表（仅 cantools 回退路径需要，首次访问时惰性截断构造）。"""
        if self._payloads is None:
            m = self.matrix
            self._payloads = [
                m[i, : int(n)].tobytes() for i, n in enumerate(self.lens)
            ]
        return self._payloads


# 支持的 CAN 日志格式 → python-can Reader 类名（仅回退路径使用）
_READERS = {"blf": "BLFReader", "asc": "ASCReader"}


def _env_frame_cache_mb() -> float:
    try:
        return max(16.0, float(os.environ.get("SHIFTSCOPE_FRAME_CACHE_MB", "768")))
    except (TypeError, ValueError):
        return 768.0


# 帧数组缓存：LRU，保留多个文件直到「文件数或字节预算」超限。
# 以前固定只保留 1 个文件（打开第二个文件就释放第一个）：曲线窗口按信号
# 逐个跨文件取数时，每换一个信号，所有文件都要重新读一遍
# （3 文件 × 2 信号 = 6 次整文件解析），表现为「先访问过的信号/文件又要重读」。
_FRAME_CACHE_MAX_FILES = 64
_FRAME_CACHE_BUDGET = int(_env_frame_cache_mb() * 1024 * 1024)
_FRAME_CACHE: "OrderedDict[int, _CanSignalLoader]" = OrderedDict()
_FRAME_CACHE_BYTES = 0
_FRAME_CACHE_STATS = {"hits": 0, "misses": 0, "evictions": 0}
# 全局缓存字典的锁（帧 LRU / DBC 内存缓存）；解码本身按 loader 独立加锁，
# 使文件级并行加载时不同文件可以真正并发读帧与解码。
_CACHE_LOCK = threading.RLock()


# DBC 解析缓存：key = (绝对路径, mtime, size) → frame_id → Message
# 避免多文件加载、重新配置信号时重复解析同一个 DBC。
_DBC_CACHE: dict[tuple, dict[int, object]] = {}
_DBC_LOAD_LOCK = threading.Lock()  # 多文件并行打开时同一 DBC 只解析一次（双检锁）
_DBC_DISK_VERSION = 1


def _dbc_cache_key(dbc: str) -> tuple:
    try:
        st = os.stat(dbc)
        return (os.path.abspath(dbc), st.st_mtime_ns, st.st_size)
    except OSError:
        return (os.path.abspath(dbc), None, None)


def _dbc_disk_path(dbc: str, key: tuple) -> Path | None:
    """DBC 解析结果的磁盘缓存路径（cantools 解析 900 信号约 3.8s，pickle 读回 0.03s）。"""
    try:
        import cantools

        version = getattr(cantools, "__version__", "")
        from .cache import _cache_dir

        raw = repr(("dbc", _DBC_DISK_VERSION, version, key)).encode("utf-8")
        digest = hashlib.sha256(raw).hexdigest()
        return _cache_dir() / "dbc" / f"{digest}.pkl"
    except Exception:
        return None


def _load_dbc_disk(path: Path | None):
    if path is None or not path.is_file():
        return None
    try:
        with path.open("rb") as fh:
            data = pickle.load(fh)
        if isinstance(data, dict) and data.get("version") == _DBC_DISK_VERSION:
            messages = data.get("messages")
            if isinstance(messages, dict) and messages:
                return messages
    except Exception:
        pass
    return None


def _save_dbc_disk(path: Path | None, messages: dict[int, object]) -> bool:
    if path is None:
        return False
    tmp: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(f".{os.getpid()}.tmp")
        with tmp.open("wb") as fh:
            pickle.dump(
                {"version": _DBC_DISK_VERSION, "messages": messages},
                fh, protocol=pickle.HIGHEST_PROTOCOL,
            )
        os.replace(tmp, path)
        return True
    except Exception:
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except Exception:
                pass
        return False


def _load_dbc_messages(dbc_paths: list[str]):
    """加载全部 DBC，返回 frame_id → cantools Message 的映射（先加载者优先）。

    带内存缓存 + 磁盘缓存：同一 DBC 文件（路径+mtime+大小不变）只解析一次。
    """
    import cantools

    msg_by_id: dict[int, object] = {}
    for dbc in dbc_paths:
        key = _dbc_cache_key(dbc)
        with _CACHE_LOCK:
            cached = _DBC_CACHE.get(key)
        if cached is not None:
            LOG.debug("DBC 内存缓存命中: %s（%d 个报文）", dbc, len(cached))
        if cached is None:
            # 并行加载多个 BLF/ASC 时多个线程会同时遇到冷 DBC：串行化后双检，
            # 只让第一个线程真正解析/读盘，其余线程直接复用结果。
            with _DBC_LOAD_LOCK:
                with _CACHE_LOCK:
                    cached = _DBC_CACHE.get(key)
                if cached is None:
                    t0 = time.perf_counter()
                    disk_path = _dbc_disk_path(dbc, key)
                    cached = _load_dbc_disk(disk_path)
                    if cached is not None:
                        LOG.info("DBC 磁盘缓存命中: %s（%d 个报文，%.3fs）",
                                 dbc, len(cached), time.perf_counter() - t0)
                    else:
                        try:
                            db = cantools.database.load_file(dbc)
                        except Exception as exc:  # cantools 异常类型不一，统一包装为 ConfigError
                            LOG.error("DBC 解析失败: %s: %s", dbc, exc)
                            raise ConfigError(f"DBC 加载失败 {dbc}: {exc}") from exc
                        cached = {m.frame_id: m for m in db.messages}
                        LOG.info("DBC 解析完成: %s（%d 个报文，%.2fs，%s）",
                                 dbc, len(cached), time.perf_counter() - t0,
                                 "写入磁盘缓存" if _save_dbc_disk(disk_path, cached) else "磁盘缓存不可用")
                    with _CACHE_LOCK:
                        _DBC_CACHE[key] = cached
        for frame_id, message in cached.items():
            msg_by_id.setdefault(frame_id, message)
    if not msg_by_id:
        raise ConfigError(f"DBC 中没有任何报文定义: {dbc_paths}")
    LOG.debug("DBC 合并完成: %d 个文件 → %d 个报文", len(dbc_paths), len(msg_by_id))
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


def _frame_plan(msg_by_id: dict[int, object]) -> dict[int, tuple]:
    """frame_id → (报文名, [(DBC信号名, 导出名, 单位)])。"""
    name_map = _export_signal_names(msg_by_id)
    plan: dict[int, tuple] = {}
    for fid, message in msg_by_id.items():
        plan[fid] = (
            message.name,
            [
                (sig.name, name_map[(fid, sig.name)], sig.unit or "")
                for sig in message.signals
                if (fid, sig.name) in name_map
            ],
        )
    return plan


def _read_frames(path: str, fmt: str):
    """读取全部原始帧：返回 (fids, timestamps, datas[N, W], dlen)。

    先查磁盘缓存（按文件签名失效），未命中才解析并回写，保证同一文件
    二次运行/二次打开时无需再付整文件解析成本。
    """
    from . import frame_disk_cache as fdc

    key = fdc.make_key(path, fmt, "frames")
    hit = fdc.load(key, "frames")
    if hit is not None:
        return hit
    out = _read_frames_uncached(path, fmt)
    fdc.save(key, "frames", out)
    return out


def _read_frames_uncached(path: str, fmt: str):
    """真正解析原始帧（不走磁盘缓存）。"""
    if fmt == "blf":
        # 快速路径：Rust 原生扩展/向量化解析 BLF；格式异常时回退 python-can。
        try:
            from .blf_fast import BLFFastError, extract_frames

            out = extract_frames(path)
            LOG.debug("读帧完成(BLF 快速路径): %s | %d 帧", path, out[0].size)
            return out
        except BLFFastError as exc:
            LOG.warning("BLF 快速解析失败，回退 python-can: %s | %s", path, exc)
        return _read_frames_fallback(path, fmt)
    if fmt == "asc":
        # 快速路径：Rust 原生扩展批量解析经典 CAN ASC；不支持或异常时回退 python-can。
        try:
            from .asc_fast import ASCFastError, extract_frames, supported

            if supported(path):
                out = extract_frames(path)
                LOG.debug("读帧完成(ASC 快速路径): %s | %d 帧", path, out[0].size)
                return out
            LOG.debug("ASC 不满足快速路径条件，走 python-can: %s", path)
        except (ASCFastError, ImportError, OSError, ValueError) as exc:
            LOG.warning("ASC 快速解析失败，回退 python-can: %s | %s", path, exc)
        return _read_frames_fallback(path, fmt)
    return _read_frames_fallback(path, fmt)


def _read_meta(path: str, fmt: str):
    """只读帧元数据 (fids, timestamps)：目录扫描用，不构造数据矩阵。

    磁盘缓存 → 格式快路径（BLF extract_meta / ASC extract_meta）→ 整文件解析；
    任何不认识的帧格式都安全回退，保证目录与 python-can 逐帧等价。
    """
    from . import frame_disk_cache as fdc

    key = fdc.make_key(path, fmt, "meta")
    hit = fdc.load(key, "meta")
    if hit is not None:
        return hit
    out = _read_meta_uncached(path, fmt)
    fdc.save(key, "meta", out)
    return out


def _read_meta_uncached(path: str, fmt: str):
    """真正扫描元数据（不走磁盘缓存）。"""
    if fmt == "blf":
        try:
            from .blf_fast import BLFFastError, extract_meta

            out = extract_meta(path)
            LOG.debug("元数据扫描完成(BLF 头部快速路径): %s | %d 帧", path, out[0].size)
            return out
        except BLFFastError as exc:
            LOG.warning("BLF 元数据快速扫描失败，回退整文件解析: %s | %s", path, exc)
    if fmt == "asc":
        try:
            from .asc_fast import ASCFastError, extract_meta, supported

            if supported(path):
                out = extract_meta(path)
                LOG.debug("元数据扫描完成(ASC 快路径): %s | %d 帧", path, out[0].size)
                return out
        except (ASCFastError, OSError, ValueError) as exc:
            LOG.warning("ASC 元数据快路径失败，回退整文件解析: %s | %s", path, exc)
    LOG.debug("元数据扫描走整文件解析: %s (%s)", path, fmt)
    raw = _read_frames(path, fmt)
    return raw[0], raw[1]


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


def _scan_meta_stats(fids: np.ndarray, timestamps: np.ndarray):
    """目录扫描：按 fid 统计 (count, t_min, t_max)；全部帧只保留统计量。"""
    if fids.size == 0:
        return {}
    order = np.argsort(fids, kind="stable")
    f_sorted = fids[order]
    t_sorted = timestamps[order]
    uf, starts, counts = np.unique(f_sorted, return_index=True, return_counts=True)
    tmin = np.minimum.reduceat(t_sorted, starts)
    tmax = np.maximum.reduceat(t_sorted, starts)
    return {
        int(f): (int(c), float(lo), float(hi))
        for f, c, lo, hi in zip(uf, counts, tmin, tmax)
    }


def _time_hint(path: str, fmt: str) -> tuple[float, float]:
    """不读帧数据，仅从文件头/尾部拿时间范围（懒加载文件的目录时间占位）。"""
    try:
        if fmt == "blf":
            from .blf_fast import _FILE_HEADER, _FILE_HEADER_SIZE, _systemtime_to_timestamp

            with open(path, "rb") as fh:
                head = fh.read(max(_FILE_HEADER.size, _FILE_HEADER_SIZE))
            if len(head) < _FILE_HEADER.size:
                return 0.0, 0.0
            h = _FILE_HEADER.unpack(head[:_FILE_HEADER.size])
            if h[0] != b"LOGG":
                return 0.0, 0.0
            start = _systemtime_to_timestamp(h[14:22])
            stop = _systemtime_to_timestamp(h[22:30])
            if stop < start:
                stop = start
            return float(start), float(stop)
        if fmt == "asc":
            # ASC 时间戳是文件内相对秒；读文件头/尾各 8KB 取首末数据行时间
            from .asc_fast import _DATA_OR_ERR_RE

            size = os.path.getsize(path)
            with open(path, "rb") as fh:
                head = fh.read(8192).decode("utf-8", errors="replace")
                if size > 16384:
                    fh.seek(-8192, os.SEEK_END)
                    tail = fh.read().decode("utf-8", errors="replace")
                else:
                    tail = head
            m0 = _DATA_OR_ERR_RE.search(head)
            ms = list(_DATA_OR_ERR_RE.finditer(tail))
            t0 = float(m0.group(1)) if m0 else 0.0
            t1 = float(ms[-1].group(1)) if ms else t0
            return t0, max(t0, t1)
    except Exception:
        pass
    return 0.0, 0.0


def _frame_cache_bytes_of(loader: "_CanSignalLoader") -> int:
    return int(loader._frames_nbytes())


def _frame_cache_evict_if_needed(keep: "_CanSignalLoader | None" = None) -> None:
    """按 LRU 淘汰帧数组：超文件数上限或内存预算时释放最久未用的文件。"""
    global _FRAME_CACHE_BYTES
    with _CACHE_LOCK:
        _evict_if_needed_locked(keep)


def _evict_if_needed_locked(keep: "_CanSignalLoader | None" = None) -> None:
    global _FRAME_CACHE_BYTES
    while _FRAME_CACHE and (
        len(_FRAME_CACHE) > _FRAME_CACHE_MAX_FILES
        or (_FRAME_CACHE_BYTES > _FRAME_CACHE_BUDGET and len(_FRAME_CACHE) > 1)
    ):
        key, old = next(iter(_FRAME_CACHE.items()))
        if old is keep and len(_FRAME_CACHE) > 1:
            # 刚加载的文件不能被自己挤掉：把它移到队尾再淘汰下一个
            _FRAME_CACHE.move_to_end(key)
            continue
        _FRAME_CACHE.pop(key, None)
        freed = _frame_cache_bytes_of(old)
        old._release_frames()
        _FRAME_CACHE_BYTES = max(0, _FRAME_CACHE_BYTES - freed)
        _FRAME_CACHE_STATS["evictions"] += 1
        LOG.info("帧缓存淘汰: %s | 释放 %.1fMB | 当前 %d 个文件 %.1fMB（预算 %.0fMB）",
                 old._source, freed / 1e6, len(_FRAME_CACHE),
                 _FRAME_CACHE_BYTES / 1e6, _FRAME_CACHE_BUDGET / 1e6)


def _frame_cache_register(loader: "_CanSignalLoader") -> None:
    """把刚读入帧数组的 loader 放进 LRU 队尾（已在队中则移动到队尾）。"""
    global _FRAME_CACHE_BYTES
    with _CACHE_LOCK:
        key = id(loader)
        old = _FRAME_CACHE.pop(key, None)
        if old is not None:
            _FRAME_CACHE_BYTES = max(0, _FRAME_CACHE_BYTES - _frame_cache_bytes_of(old))
        _FRAME_CACHE[key] = loader
        _FRAME_CACHE_BYTES += _frame_cache_bytes_of(loader)
        _evict_if_needed_locked(keep=loader)


def _frame_cache_touch(loader: "_CanSignalLoader") -> bool:
    """命中已驻留的帧数组时移到队尾；返回是否命中。"""
    with _CACHE_LOCK:
        key = id(loader)
        if key in _FRAME_CACHE and _FRAME_CACHE[key] is loader:
            _FRAME_CACHE.move_to_end(key)
            _FRAME_CACHE_STATS["hits"] += 1
            return True
    return False


def _frame_cache_release(loader: "_CanSignalLoader") -> None:
    """主动释放某 loader 的帧数组并从帧缓存注销（全部信号已缓存后调用）。"""
    global _FRAME_CACHE_BYTES
    with _CACHE_LOCK:
        key = id(loader)
        old = _FRAME_CACHE.pop(key, None)
        if old is None:
            freed = 0
        else:
            freed = _frame_cache_bytes_of(old)
            _FRAME_CACHE_BYTES = max(0, _FRAME_CACHE_BYTES - freed)
    loader._release_frames()


def _frame_cache_reset() -> None:
    """清空帧缓存并归零命中/未命中统计（测试/显存紧张时调用）。"""
    global _FRAME_CACHE_BYTES
    with _CACHE_LOCK:
        loaders = list(_FRAME_CACHE.values())
        _FRAME_CACHE.clear()
        _FRAME_CACHE_BYTES = 0
        for key in _FRAME_CACHE_STATS:
            _FRAME_CACHE_STATS[key] = 0
    for loader in loaders:
        loader._release_frames()


def frame_cache_stats() -> dict:
    """诊断用：帧缓存命中/未命中/淘汰次数与内存占用。"""
    with _CACHE_LOCK:
        return {
            **_FRAME_CACHE_STATS,
            "files": len(_FRAME_CACHE),
            "bytes": _FRAME_CACHE_BYTES,
            "budget": _FRAME_CACHE_BUDGET,
        }


class _CanSignalLoader:
    """按需解码单个信号：打开时不持有帧，首次 get() 才读该文件帧。

    只保存 numpy 数组与普通字典，可 pickle：多进程加载返回主进程后仍可用。
    """

    #: 唯一帧（去重后的负载字节）缓存条数上限：同报文的第二个信号复用去重结果
    _CACHE_MAX_MESSAGES = 2

    def __init__(
        self, source: str, fmt: str, dbc_paths: list[str],
        frame_plan: dict[int, tuple], index: dict[str, tuple[int, str, str]],
        recording: Recording | None = None,
        messages: dict[int, object] | None = None,
    ) -> None:
        self._source = source
        self._fmt = fmt
        self._dbc_paths = list(dbc_paths)
        self._frame_plan = frame_plan
        self._index = index              # 导出信号名 → (fid, DBC 信号名, 单位)
        self._messages = messages        # fid → cantools Message（避免重复合并 DBC）
        self._recording = recording
        # 以下帧数组在首次 get() 时加载（_ensure_frames）
        self._fids: np.ndarray | None = None
        self._timestamps: np.ndarray | None = None
        self._datas: np.ndarray | None = None
        self._dlen: np.ndarray | None = None
        self._spans: dict[int, tuple[int, int, int, float, float]] = {}
        # fid → (t, loc, payload_bytes, payload_lens, message)：报文帧去重结果。
        # 同报文的多个信号（如 ETC2_CurrentGear 与 ETC2_TargetGear 同属
        # ETC2_TCU1）共享去重结果，但每个信号只解码自己那一列。
        self._unique_cache: dict[int, tuple] = {}
        # 轻量帧索引路径：按报文只读该报文的帧（_fid_cache 按 fid 缓存去重帧）
        self._frame_idx = None
        self._frame_idx_loaded = False
        self._fid_cache: dict[int, tuple] = {}
        # fid → (共享时间轴 t_out, 时间选择下标 idx 或 None)：
        # 同一报文的所有信号时间戳序列相同，只保留一份，降低缓存内存约一半。
        self._time_plans: dict[int, tuple] = {}
        # 每个 loader 独立锁：不同文件的读帧/解码可真正并行
        self._lock = threading.RLock()

    def __getstate__(self):
        state = self.__dict__.copy()
        state.pop("_lock", None)
        state.pop("_frame_idx", None)  # 索引数组较大，反序列化后按需重建/命中磁盘缓存
        return state

    def __setstate__(self, state):
        self.__dict__.update(state)
        self.__dict__.setdefault("_frame_idx", None)
        self.__dict__.setdefault("_frame_idx_loaded", False)
        self.__dict__.setdefault("_fid_cache", {})
        self._lock = threading.RLock()

    #: 是否已把本文件的帧数组读入内存（懒加载文件打开时为 False）
    @property
    def frames_loaded(self) -> bool:
        return self._fids is not None

    #: 是否已加载轻量帧索引（按报文只读帧路径）
    @property
    def frame_index_loaded(self) -> bool:
        return self._frame_idx is not None

    def bind_recording(self, recording: Recording) -> None:
        self._recording = recording

    def __call__(self, name: str) -> SignalSeries:
        fid, sig_name, unit = self._index[name]  # KeyError → UnknownSignalError
        with self._lock:
            if self._fids is not None:
                # eager 加载已把整份帧数组读入内存：直接从内存分组去重解码。
                # 以前这里仍走磁盘索引路径，按报文把整个文件重新解压一遍（113 个报文
                # ≈ 37s/文件），内存里的帧数组反而闲置；改为内存路径后同一文件
                # 全部信号解码只需秒级，且不再重复磁盘 I/O。
                t, v = self._decode(fid, sig_name)
            elif self._ensure_frame_index():
                uf = self._fid_unique_frames(fid)
                if uf is None:
                    t = np.empty(0, dtype=np.float64)
                    v = np.empty(0, dtype=np.float64)
                else:
                    t, v = self._decode_uf(fid, sig_name, uf)
            else:
                # 索引不可用（原生扩展缺失/特殊帧格式）：回退整文件读帧
                self._ensure_frames()
                t, v = self._decode(fid, sig_name)
        # 解码/时间轴选择已保证 t 严格递增且长度与 v 一致，跳过重复校验
        return SignalSeries(name, t, v, unit=unit, source=self._source, validate=False)

    def get_many(self, names: list[str]) -> dict[str, SignalSeries]:
        """批量解码多个信号（同一文件多报文只读一次源文件）。

        - BLF：把本批目标报文的容器位置拼成组交给 Rust `blf_read_fids`，单遍读取并
          解压，再逐个 fid 去重/解码（旧实现按 fid 逐个调用会把整份 BLF 的容器解压
          一遍：113 个报文 × 0.33s ≈ 37s/文件）。
        - ASC：把本批目标报文的行偏移合并成一次 `asc_read_at`，只读源文件一遍并按
          返回帧的 fid 分组（旧实现每个信号各自整读一遍 167MB 源文件）。
        - eager 内存帧、无原生扩展/函数、索引不可用等情况回退逐信号解码。
        """
        names = list(dict.fromkeys(names))
        out: dict[str, SignalSeries] = {}
        todo = [n for n in names if n in self._index]
        if not todo:
            return out
        try:
            from . import _shiftscope_native as nat
        except Exception:
            nat = None
        if nat is None or self._fids is not None or self._fmt not in ("blf", "asc"):
            for n in todo:
                out[n] = self(n)
            return out
        if self._fmt == "blf" and not hasattr(nat, "blf_read_fids"):
            for n in todo:
                out[n] = self(n)
            return out
        if self._fmt == "asc" and not hasattr(nat, "asc_read_at"):
            for n in todo:
                out[n] = self(n)
            return out
        with self._lock:
            if not self._ensure_frame_index():
                for n in todo:
                    out[n] = self(n)
                return out
            idx = self._frame_idx
            by_fid: dict[int, list[tuple[str, str, str]]] = {}
            for n in todo:
                fid, sig_name, unit = self._index[n]
                by_fid.setdefault(fid, []).append((n, sig_name, unit))

            def emit(fid: int, items, uf) -> None:
                if uf is None:
                    for n, _sn, unit in items:
                        out[n] = SignalSeries(
                            n, np.empty(0, dtype=np.float64),
                            np.empty(0, dtype=np.float64),
                            unit=unit, source=self._source, validate=False,
                        )
                    return
                if len(self._fid_cache) >= self._CACHE_MAX_MESSAGES:
                    self._fid_cache.pop(next(iter(self._fid_cache)), None)
                self._fid_cache[fid] = uf
                for n, sn, unit in items:
                    t, v = self._decode_uf(fid, sn, uf)
                    out[n] = SignalSeries(
                        n, t, v, unit=unit, source=self._source, validate=False,
                    )

            missing: list[tuple[int, object, object, list]] = []
            for fid, items in by_fid.items():
                uf = self._fid_cache.get(fid)
                if uf is not None:
                    emit(fid, items, uf)
                    continue
                if idx is None:
                    emit(fid, items, None)
                    continue
                if self._fmt == "asc":
                    offs = idx.asc_offsets(fid)
                    if offs is None or int(offs.size) == 0:
                        emit(fid, items, None)
                        continue
                    missing.append((fid, offs, None, items))
                else:
                    pos = idx.blf_positions(fid)
                    if pos is None:
                        emit(fid, items, None)
                        continue
                    fc, fi = pos
                    missing.append((fid, fc, fi, items))

            c_off = np.ascontiguousarray(idx.c_off, dtype=np.uint64) if idx.c_off is not None else None
            c_len = np.ascontiguousarray(idx.c_len, dtype=np.uint64) if idx.c_len is not None else None
            c_meth = np.ascontiguousarray(idx.c_method, dtype=np.uint8) if idx.c_method is not None else None

            def flush(batch) -> bool:
                if not batch:
                    return True
                if self._fmt == "asc":
                    parts, meta = [], []
                    for fid, offs, _pad, items in batch:
                        arr = np.ascontiguousarray(offs, dtype=np.uint64)
                        parts.append(arr)
                        meta.append((fid, items))
                    try:
                        res = nat.asc_read_at(
                            self._source, np.ascontiguousarray(np.concatenate(parts)),
                        )
                    except Exception:
                        LOG.warning("ASC 批量读帧失败，回退逐个信号解码: %s",
                                    self._source, exc_info=True)
                        return False
                    _f_all, ts_all, data_all, lens_all = res
                    for fid, items in meta:
                        mask = _f_all == fid
                        uf = None
                        if bool(mask.any()):
                            uf = self._unique_from_frame_arrays(
                                ts_all[mask], data_all[mask], lens_all[mask],
                                self._message_for(fid),
                            )
                        emit(fid, items, uf)
                    return True

                parts_c, parts_i, starts, meta = [], [], [0], []
                total = 0
                for fid, fc, fi, items in batch:
                    fc = np.ascontiguousarray(fc, dtype=np.uint32)
                    fi = np.ascontiguousarray(fi, dtype=np.uint32)
                    parts_c.append(fc)
                    parts_i.append(fi)
                    total += int(fc.size)
                    starts.append(total)
                    meta.append((fid, items))
                try:
                    res = nat.blf_read_fids(
                        self._source, c_off, c_len, c_meth,
                        np.ascontiguousarray(np.concatenate(parts_c)),
                        np.ascontiguousarray(np.concatenate(parts_i)),
                        np.asarray(starts, dtype=np.uint32),
                    )
                except Exception:
                    LOG.warning("批量读帧失败，回退逐个信号解码: %s",
                                self._source, exc_info=True)
                    return False
                for (fid, items), (_f, ts, data, lens) in zip(meta, res):
                    uf = None
                    if ts.size:
                        uf = self._unique_from_frame_arrays(
                            ts, data, lens, self._message_for(fid),
                        )
                    emit(fid, items, uf)
                return True

            batch: list[tuple[int, object, object, list]] = []
            batch_frames = 0
            for grp in missing:
                nf = int(grp[1].size)
                if batch and (len(batch) >= 16 or batch_frames + nf > 250_000):
                    if not flush(batch):
                        for fid, _fc, _fi, items in batch:
                            for n, _sn, _unit in items:
                                out[n] = self(n)
                    batch, batch_frames = [], 0
                batch.append(grp)
                batch_frames += nf
            if batch and not flush(batch):
                for fid, _fc, _fi, items in batch:
                    for n, _sn, _unit in items:
                        out[n] = self(n)
            return out

    def _ensure_frame_index(self) -> bool:
        """加载/构建本文件的轻量帧索引；不可用时返回 False（走整文件读帧回退）。"""
        if self._frame_idx_loaded:
            return self._frame_idx is not None
        with self._lock:
            if self._frame_idx_loaded:
                return self._frame_idx is not None
            from . import frame_index as fi

            t0 = time.perf_counter()
            idx = fi.load_or_build(self._source, self._fmt)
            self._frame_idx = idx
            self._frame_idx_loaded = True
            if idx is None:
                LOG.info("帧索引不可用，回退整文件读帧: %s [%s]", self._source, self._fmt)
            else:
                LOG.info("帧索引就绪: %s [%s] | %d 帧 | %.2fs",
                         self._source, self._fmt, idx.n_frames,
                         time.perf_counter() - t0)
            return idx is not None

    def _fid_unique_frames(self, fid: int):
        """按索引只读取目标报文的帧并去重，返回 _UniqueFrames；无帧返回 None。"""
        cached = self._fid_cache.get(fid)
        if cached is not None:
            return cached
        idx = self._frame_idx
        if idx is None:
            return None
        message = self._message_for(fid)
        from . import _shiftscope_native as nat

        t0 = time.perf_counter()
        if idx.fmt == "asc":
            offs = idx.asc_offsets(fid)
            if offs is None:
                return None
            _f, ts, data, lens = nat.asc_read_at(
                self._source, np.ascontiguousarray(offs, dtype=np.uint64)
            )
        else:
            pos = idx.blf_positions(fid)
            if pos is None:
                return None
            fc, fi = pos
            _f, ts, data, lens = nat.blf_read_fid(
                self._source,
                np.ascontiguousarray(idx.c_off, dtype=np.uint64),
                np.ascontiguousarray(idx.c_len, dtype=np.uint64),
                np.ascontiguousarray(idx.c_method, dtype=np.uint8),
                np.ascontiguousarray(fc, dtype=np.uint32),
                np.ascontiguousarray(fi, dtype=np.uint32),
            )
        if ts.size == 0:
            return None
        uf = self._unique_from_frame_arrays(ts, data, lens, message)
        if uf is None:
            return None
        if len(self._fid_cache) >= self._CACHE_MAX_MESSAGES:
            self._fid_cache.pop(next(iter(self._fid_cache)))
        self._fid_cache[fid] = uf
        LOG.debug("按索引读报文帧: %s | fid=0x%x | %d 帧 | %.3fs",
                  self._source, fid, len(uf.t), time.perf_counter() - t0)
        return uf

    def _frames_nbytes(self) -> int:
        """当前驻留的帧数组 + 去重缓存占用（字节，估算）。"""
        if self._fids is None:
            return 0
        total = int(self._fids.nbytes + self._timestamps.nbytes
                    + self._datas.nbytes + self._dlen.nbytes)
        for entry in self._unique_cache.values():
            try:
                total += int(entry.matrix.nbytes + entry.lens.nbytes
                             + entry.loc.nbytes + entry.t.nbytes)
            except Exception:
                pass
        return total

    def _ensure_frames(self) -> None:
        """首次取信号值时读取本文件帧并分组；同时把真实样本数/时间回填目录。"""
        if self._fids is not None:
            if _frame_cache_touch(self):
                LOG.debug("帧数组命中缓存: %s（%d 帧，%d 个报文）",
                          self._source, self._fids.size, len(self._spans))
            return
        with _CACHE_LOCK:
            _FRAME_CACHE_STATS["misses"] += 1
        LOG.info("开始读取帧数组: %s [%s]", self._source, self._fmt)
        t0 = time.perf_counter()
        raw = _read_frames(self._source, self._fmt)
        t_read = time.perf_counter() - t0
        n_rows = int(raw[0].size)
        t1 = time.perf_counter()
        (fids, timestamps, datas, dlen), spans = _group_frames(*raw)
        t_group = time.perf_counter() - t1
        del raw
        self._fids = fids
        self._timestamps = timestamps
        self._datas = datas
        self._dlen = dlen
        self._spans = spans
        self._unique_cache.clear()
        _frame_cache_register(self)
        self._refresh_catalog_stats()
        LOG.info(
            "帧数组读取完成: %s | %d 帧 / %d 个报文 | 读帧 %.2fs + 分组 %.2fs | "
            "文件帧占用 %.1fMB | 缓存 %d 个文件 %.1fMB",
            self._source, n_rows, len(spans), t_read, t_group,
            self._frames_nbytes() / 1e6, len(_FRAME_CACHE), _FRAME_CACHE_BYTES / 1e6,
        )

    def _adopt_frames(self, fids, timestamps, datas, dlen, spans) -> None:
        """接管已解析并分组好的帧数组（eager 单遍路径，无需再次读帧/分组）。"""
        self._fids = fids
        self._timestamps = timestamps
        self._datas = datas
        self._dlen = dlen
        self._spans = spans
        self._unique_cache.clear()
        self._time_plans.clear()
        _frame_cache_register(self)
        self._refresh_catalog_stats()

    def _release_frames(self) -> None:
        """释放帧数组与报文去重缓存（LRU 淘汰时调用；不丢弃已解码信号缓存）。"""
        if self._fids is not None:
            LOG.debug("释放帧数组: %s", self._source)
        self._fids = None
        self._timestamps = None
        self._datas = None
        self._dlen = None
        self._spans = {}
        self._unique_cache.clear()
        self._time_plans.clear()

    def _refresh_catalog_stats(self) -> None:
        """把扫描到的真实样本数与时间范围回填 Recording.catalog（不触发解码）。"""
        rec = self._recording
        if rec is None or not self._spans:
            return
        updated = []
        for meta in rec.catalog:
            info = self._index.get(meta.name)
            span = self._spans.get(info[0]) if info else None
            if span is None:
                updated.append(meta)
                continue
            _s0, _s1, count, t_min, t_max = span
            if (meta.sample_count == count and meta.t_min == t_min
                    and meta.t_max == t_max):
                updated.append(meta)
            else:
                updated.append(replace(
                    meta, sample_count=count, t_min=t_min, t_max=t_max,
                ))
        rec.catalog = tuple(updated)

    def _message_for(self, fid: int):
        """取报文定义：优先用构造时缓存的映射，避免每个报文重新合并全部 DBC。"""
        if self._messages is not None:
            msg = self._messages.get(fid)
            if msg is not None:
                return msg
        return _load_dbc_messages(self._dbc_paths)[fid]

    def _time_plan(self, fid: int, uf):
        """计算并缓存该报文共享的时间轴与选择下标。

        返回 (t_out, idx)：idx 为 None 表示逐帧时间原始顺序即严格递增，
        t_out 就是 uf.t 的视图（所有信号共享同一基础数组）；否则
        t_out = uf.t[idx]，同时所有信号用同一个 idx 对齐各自的 v。
        选择规则与 values.sort_and_dedupe 完全一致（稳定排序、同刻保留最后值）。
        """
        plan = self._time_plans.get(fid)
        if plan is not None:
            return plan
        t = uf.t
        n = int(t.size)
        if n <= 1:
            plan = (t, None)
        else:
            diff = np.diff(t)
            if not bool(np.any(diff < 0)):
                if bool(np.all(diff != 0)):
                    plan = (t, None)
                else:
                    mask = np.empty(n, dtype=bool)
                    mask[:-1] = diff != 0
                    mask[-1] = True
                    idx = np.flatnonzero(mask).astype(np.int64, copy=False)
                    plan = (t[idx], idx)
            else:
                order = np.argsort(t, kind="stable")
                ts = t[order]
                mask = np.empty(n, dtype=bool)
                mask[:-1] = np.diff(ts) != 0
                mask[-1] = True
                idx = order[mask].astype(np.int64, copy=False)
                plan = (t[idx], idx)
        self._time_plans[fid] = plan
        return plan

    def _decode(self, fid: int, sig_name: str):
        """解码指定报文里的单个信号（整文件帧路径）：去重帧后只解请求信号那一列。

        以前对每帧调用 message.decode() 会同时解出报文内全部信号：真实
        DBC 里一条 64 字节报文可含 253 个信号，只要 1 个也要付 253 倍的
        缩放/位解包成本。改为只用该信号的位定义（cantools decode_data
        单信号格式）解码，结果与整报文解码逐值一致；多路复用报文仍走
        整报文解码路径（需按复用器选择信号组）。
        """
        entry = self._unique_cache.get(fid)
        if entry is None and not self._spans.get(fid):
            return np.empty(0, dtype=np.float64), np.empty(0, dtype=np.float64)
        if entry is None:
            entry = self._unique_frames(fid)
            if entry is None:
                return np.empty(0, dtype=np.float64), np.empty(0, dtype=np.float64)
            if len(self._unique_cache) >= self._CACHE_MAX_MESSAGES:
                self._unique_cache.pop(next(iter(self._unique_cache)))
            self._unique_cache[fid] = entry
        return self._decode_uf(fid, sig_name, entry)

    def _decode_uf(self, fid: int, sig_name: str, uf):
        """对已去重的报文帧解出目标信号一列（索引路径与整文件路径共用）。"""
        message = uf.message
        t0 = time.perf_counter()
        col = self._decode_signal_column(message, sig_name, uf)
        assert col.size == len(uf.lens), "信号列长度必须等于唯一帧数"
        t_shared, idx = self._time_plan(fid, uf)
        has_nan = bool(np.isnan(col).any())
        if not has_nan:
            # 常见路径：值全部有效，按共享时间轴的选择下标取值，
            # 同报文所有信号复用同一个 t 数组，不再各自复制一份时间戳。
            if _NATIVE is not None and hasattr(_NATIVE, "assemble_values"):
                v_ok = _NATIVE.assemble_values(uf.loc, col, idx)
            else:
                v_ok = col[uf.loc]
                if idx is not None:
                    v_ok = v_ok[idx]
                if v_ok.dtype != np.float64:
                    v_ok = v_ok.astype(np.float64, copy=False)
            t_ok = t_shared
        else:
            # 存在 NaN（截断帧/无效位）：按信号各自的非 NaN 掩码走完整路径，
            # 保证时间轴与值严格对齐。
            v = col[uf.loc]
            ok = ~np.isnan(v)
            t_ok, v_ok = sort_and_dedupe(uf.t[ok], v[ok])
            v_ok = v_ok.astype(np.float64, copy=False)
        LOG.debug("单信号解码: %s.%s | fid=0x%x | 唯一帧=%d | 有效点=%d | %.3fs",
                  getattr(message, "name", "?"), sig_name, fid, len(uf.lens),
                  int(t_ok.size), time.perf_counter() - t0)
        return t_ok, v_ok

    @staticmethod
    def _decode_signal_column(message, sig_name: str, uf, lens_legacy=None) -> np.ndarray:
        """解码单个信号在每帧唯一负载下的数值列；解不出的帧记 NaN。

        兼容旧调用形式 (message, sig_name, payloads, lens)：传入 4 个参数时
        直接走 cantools 回退路径（仅测试使用）。
        """
        if lens_legacy is not None:
            payloads, lens = uf, lens_legacy
        elif _NATIVE is not None:
            col = _native_decode_column(message, sig_name, uf)
            if col is not None:
                return col
            payloads, lens = uf.payloads, uf.lens
        else:
            payloads, lens = uf.payloads, uf.lens
        from cantools.database.utils import create_encode_decode_formats, decode_data

        name = getattr(message, "name", "")
        try:
            signal = message.get_signal_by_name(sig_name)
        except Exception:  # 信号不在报文中（索引与 DBC 不一致）
            return np.full(len(payloads), np.nan, dtype=np.float64)
        is_mux = bool(message.is_multiplexed()) or message.is_container
        fmt = None
        if not is_mux:
            # 单信号解码格式挂在报文对象上：55 个文件共享同一 message 实例，
            # 无需每个文件重建格式表。
            cache = getattr(message, "_shiftscope_sig_fmt", None)
            if cache is None:
                cache = {}
                try:
                    message._shiftscope_sig_fmt = cache
                except Exception:
                    cache = {}
            fmt = cache.get(sig_name)
            if fmt is None:
                fmt = create_encode_decode_formats([signal], message.length)
                cache[sig_name] = fmt

        vals = np.full(len(payloads), np.nan, dtype=np.float64)
        for i, (raw, ln) in enumerate(zip(payloads, lens)):
            raw = raw[: int(ln)]
            try:
                if fmt is not None:
                    decoded = decode_data(
                        raw, message.length, [signal], fmt,
                        False, True, False, True,
                    )
                else:
                    decoded = message.decode(raw, decode_choices=False)
            except Exception:  # DecodeError/截断帧/缩放异常：该帧记 NaN，不拖垮整个信号
                continue
            val = decoded.get(sig_name)
            if val is None:
                continue
            try:
                vals[i] = float(val)
            except (TypeError, ValueError):
                pass
        return vals

    def _unique_frames(self, fid: int):
        """去重后返回 (t, loc, payload_bytes, payload_lens, message)（整文件帧路径）。

        loc[i] 第 i 帧所属的唯一帧序号；解出的唯一帧列再按 loc 展开回逐帧。
        原生扩展可用时按负载字节哈希/排序去重（Rust），否则走 numpy lexsort。
        """
        span = self._spans.get(fid)
        if span is None:
            return None
        s0, s1 = span[0], span[1]
        if s1 <= s0:
            return None
        return self._unique_from_frame_arrays(
            self._timestamps[s0:s1], self._datas[s0:s1], self._dlen[s0:s1],
            self._message_for(fid),
        )

    def _unique_from_frame_arrays(self, t, datas, lens, message):
        """对某报文的帧数组做负载去重，得到 _UniqueFrames（索引路径与整文件路径共用）。"""
        lens = np.asarray(lens, dtype=np.int64)
        if t is None or len(t) == 0:
            return None
        width = int(lens.max()) if lens.size else 0
        if width <= 0:
            return None
        if _NATIVE is not None and hasattr(_NATIVE, "unique_frames"):
            d = np.ascontiguousarray(datas[:, :width])
            loc, uniq_lens, matrix = _NATIVE.unique_frames(d, lens, width)
            loc = loc.astype(np.int64, copy=False)
            uniq_lens = uniq_lens.astype(np.int64, copy=False)
        else:
            d = datas[:, :width]
            n = int(lens.size)
            mask = np.arange(width)[None, :] < lens[:, None]
            payload = np.where(mask, d, 0).astype(np.uint8)
            kcols = (width + 7) // 8
            if kcols * 8 != width:
                padded = np.zeros((n, kcols * 8), dtype=np.uint8)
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
            matrix = np.ascontiguousarray(sp[starts])
        return _UniqueFrames(t, loc, uniq_lens, message, matrix)


def _native_decode_column(message, sig_name: str, uf) -> np.ndarray | None:
    """用 Rust 内核解码单信号列；不适用（复用报文/异常位定义/内核缺失）返回 None。"""
    try:
        if bool(message.is_multiplexed()) or bool(getattr(message, "is_container", False)):
            return None
        try:
            signal = message.get_signal_by_name(sig_name)
        except Exception:
            return None
        length = int(getattr(message, "length", 0) or 0)
        blen = int(signal.length)
        if length <= 0 or blen <= 0 or blen > 64:
            return None
        if signal.byte_order == "big_endian":
            start = int(signal.start)
            bit_offset = 8 * (start // 8) + (7 - start % 8)
        else:
            bit_offset = int(signal.start)
        if bit_offset < 0 or bit_offset + blen > length * 8:
            return None
        conv = signal.conversion
        is_float = bool(conv.is_float)
        scale_raw, offset_raw = conv.scale, conv.offset
        scale, offset = float(scale_raw), float(offset_raw)
        integral = False
        if not is_float:
            sc_ok = isinstance(scale_raw, int) or (
                isinstance(scale_raw, float) and scale_raw.is_integer())
            of_ok = isinstance(offset_raw, int) or (
                isinstance(offset_raw, float) and offset_raw.is_integer())
            integral = sc_ok and of_ok and abs(scale) < 1e12 and abs(offset) < 1e12
        return _NATIVE.decode_signal(
            uf.matrix, uf.lens, length, bit_offset, blen,
            signal.byte_order == "big_endian", bool(signal.is_signed),
            is_float, integral, scale, offset,
        )
    except Exception:
        LOG.exception("原生解码失败，回退 cantools: %s.%s", getattr(message, "name", "?"), sig_name)
        return None


def _group_frames(fids, timestamps, datas, dlen):
    """按 fid 稳定排序并裁剪数据宽度；返回 (frames, spans)。

    spans: fid → (start, end, count, t_min, t_max)。排序后同 fid 帧连续，
    且保持原文件内的先后顺序（t 轴单调性由 sort_and_dedupe 兜底）。
    原生扩展可用时由 Rust 一次循环按 order 重排并裁到 width 列，替代
    numpy 花式索引（887k×64 字节矩阵 ~0.5s → 几十毫秒）。
    """
    if fids.size == 0:
        return (
            (fids, timestamps, np.zeros((0, 0), dtype=np.uint8), dlen.astype(np.int64)),
            {},
        )
    order = np.argsort(fids, kind="stable")
    width = int(dlen.max())
    if (
        width > 0
        and _NATIVE is not None
        and hasattr(_NATIVE, "reorder_frames")
        and fids.dtype == np.int64
        and timestamps.dtype == np.float64
        and dlen.dtype == np.int64
        and datas.dtype == np.uint8
        and datas.flags.c_contiguous
        and width <= datas.shape[1]
    ):
        fids, timestamps, datas, dlen = _NATIVE.reorder_frames(
            order, fids, timestamps, datas, dlen, width,
        )
        fids = np.asarray(fids, dtype=np.int64)
        timestamps = np.asarray(timestamps, dtype=np.float64)
        dlen = np.asarray(dlen, dtype=np.int64)
    else:
        fids = fids[order]
        timestamps = timestamps[order]
        datas = datas[order]
        dlen = dlen[order].astype(np.int64, copy=False)
        if 0 < width < datas.shape[1]:
            datas = np.ascontiguousarray(datas[:, :width])
    if width <= 255:
        # 帧长最多 64 字节：用 uint8 存储省内存（887k 帧约省 6MB/文件）
        dlen = dlen.astype(np.uint8)
    n = int(fids.size)
    changes = np.empty(n, dtype=bool)
    changes[0] = True
    changes[1:] = fids[1:] != fids[:-1]
    starts = np.flatnonzero(changes)
    counts = np.diff(np.append(starts, n))
    uf = fids[starts]
    tmin = np.minimum.reduceat(timestamps, starts)
    tmax = np.maximum.reduceat(timestamps, starts)
    spans = {
        int(f): (int(s), int(s + c), int(c), float(lo), float(hi))
        for f, s, c, lo, hi in zip(uf, starts, counts, tmin, tmax)
    }
    return (fids, timestamps, datas, dlen), spans


def _build_catalog(
    source: str, frame_plan: dict[int, tuple], stats: dict[int, tuple],
):
    """按「存在帧的报文」构建信号目录；stats: fid → (count, t_min, t_max)。"""
    catalog: list[SignalMeta] = []
    index: dict[str, tuple[int, str, str]] = {}
    for fid, (msg_name, sig_plan) in frame_plan.items():
        stat = stats.get(fid)
        if stat is None:
            continue
        count, t_min, t_max = stat
        for sig_name, export_name, unit in sig_plan:
            catalog.append(
                SignalMeta(
                    name=export_name,
                    unit=unit,
                    source=source,
                    channel_group=msg_name,
                    sample_count=count,
                    t_min=t_min,
                    t_max=t_max,
                )
            )
            index[export_name] = (fid, sig_name, unit)
    return catalog, index


def open_can(path: str, fmt: str, dbc_paths: list[str] | None) -> DataBundle:
    """打开 BLF/ASC：只扫描帧元数据建目录，不保留帧；信号值 get() 时按需读帧。"""
    if not dbc_paths:
        raise ConfigError(f"解析 {fmt} 文件 {path} 必须提供 dbc_paths")

    abspath = os.path.abspath(path)
    t0 = time.perf_counter()
    msg_by_id = _load_dbc_messages(dbc_paths)
    plan = _frame_plan(msg_by_id)
    t1 = time.perf_counter()
    idx_obj = None
    try:
        from . import frame_index as _frame_index

        idx_obj = _frame_index.load_or_build(abspath, fmt)
    except Exception:  # 索引只是加速层：任何异常都回退元数据扫描
        LOG.debug("帧索引构建异常，回退元数据扫描: %s", abspath, exc_info=True)
        idx_obj = None
    if idx_obj is not None:
        t2 = time.perf_counter()
        stats = idx_obj.stats()
        n_frames = idx_obj.n_frames
    else:
        try:
            fids, timestamps = _read_meta(abspath, fmt)
        except ConfigError:
            raise
        except ShiftScopeError:
            raise
        except Exception as exc:
            LOG.exception("读取 %s 文件失败: %s", fmt, abspath)
            raise ShiftScopeError(f"读取 {fmt} 文件失败 {abspath}: {exc}") from exc
        t2 = time.perf_counter()
        stats = _scan_meta_stats(fids, timestamps)
        n_frames = int(fids.size)
        del fids, timestamps
    catalog, index = _build_catalog(abspath, plan, stats)

    loader = _CanSignalLoader(abspath, fmt, list(dbc_paths), plan, index,
                              messages=msg_by_id)
    if idx_obj is not None:
        loader._frame_idx = idx_obj
        loader._frame_idx_loaded = True
    # 供 open_many 后续文件比对报文集合：只为「确实出现新报文」的文件补目录，
    # 同文件/同报文集合的文件完全复用模板，不额外增加信号树条目。
    loader._template_fids = set(stats)
    recording = Recording(file=abspath, format=fmt, catalog=catalog, loader=loader)
    loader.bind_recording(recording)
    LOG.info(
        "打开 %s: %s | DBC %.3fs | 扫描建索引 %.2fs（%d 帧 / %d 个报文）| 目录 %d 个信号 | 合计 %.2fs",
        fmt.upper(), abspath, t1 - t0, t2 - t1, n_frames, len(stats),
        len(catalog), time.perf_counter() - t0,
    )
    if not catalog:
        LOG.warning("打开 %s 得到 0 个信号：文件中的报文 ID 与所选 DBC 不匹配？%s",
                    fmt.upper(), abspath)
    return DataBundle([recording])


def open_can_eager(path: str, fmt: str, dbc_paths: list[str] | None) -> DataBundle:
    """eager 专用单遍打开：直接读全帧并分组，用帧本身生成目录。

    BLF/ASC 的元数据扫描本身就要扫全文件；eager 加载阶段反正会读全帧，
    这里跳过一次独立的 meta 扫描，避免同一文件解析两遍。返回的 loader
    已持有分组帧数组，后续逐信号解码直接使用，全部解完即释放。
    """
    if not dbc_paths:
        raise ConfigError(f"解析 {fmt} 文件 {path} 必须提供 dbc_paths")
    abspath = os.path.abspath(path)
    t0 = time.perf_counter()
    msg_by_id = _load_dbc_messages(dbc_paths)
    plan = _frame_plan(msg_by_id)
    t1 = time.perf_counter()
    if fmt == "asc":
        from . import asc_fast

        try:
            raw, spans = asc_fast.extract_frames_grouped(abspath)
            (fids, timestamps, datas, dlen) = raw
        except asc_fast.ASCFastError:
            raw = _read_frames(abspath, fmt)
            (fids, timestamps, datas, dlen), spans = _group_frames(*raw)
    else:
        try:
            raw = _read_frames(abspath, fmt)
        except ConfigError:
            raise
        except ShiftScopeError:
            raise
        except Exception as exc:
            LOG.exception("读取 %s 文件失败: %s", fmt, abspath)
            raise ShiftScopeError(f"读取 {fmt} 文件失败 {abspath}: {exc}") from exc
        (fids, timestamps, datas, dlen), spans = _group_frames(*raw)
    del raw
    t3 = time.perf_counter()
    stats = {
        fid: (count, lo, hi)
        for fid, (_s0, _s1, count, lo, hi) in spans.items()
    }
    catalog, index = _build_catalog(abspath, plan, stats)
    loader = _CanSignalLoader(abspath, fmt, list(dbc_paths), plan, index,
                              messages=msg_by_id)
    loader._adopt_frames(fids, timestamps, datas, dlen, spans)
    loader._template_fids = set(spans)
    recording = Recording(file=abspath, format=fmt, catalog=catalog, loader=loader)
    loader.bind_recording(recording)
    LOG.info(
        "打开 %s(eager 单遍): %s | DBC %.3fs | 读帧+分组 %.2fs"
        "（%d 帧 / %d 个报文）| 目录 %d 个信号 | 合计 %.2fs",
        fmt.upper(), abspath, t1 - t0, t3 - t1,
        int(fids.size), len(spans), len(catalog), time.perf_counter() - t0,
    )
    if not catalog:
        LOG.warning("打开 %s 得到 0 个信号：文件中的报文 ID 与所选 DBC 不匹配？%s",
                    fmt.upper(), abspath)
    return DataBundle([recording])


def open_can_lazy(
    path: str, fmt: str, dbc_paths: list[str] | None, template: Recording,
    *, scan_extra_fids: bool = True,
) -> DataBundle:
    """打开同类 CAN 数据集的后续文件：只读文件头时间，不扫描帧数据。

    信号目录沿用数据集首个已扫描文件；若本文件与模板不是同一路径，且允许
    补查，则扫一次元数据（带磁盘缓存，命中 <0.1s）比对报文 ID，仅把
    **本文件独有的报文信号**补入目录。这样既不会给同构文件平白增加大量
    空信号，也不会裁掉异构文件的独有信号。
    """
    if not dbc_paths:
        raise ConfigError(f"解析 {fmt} 文件 {path} 必须提供 dbc_paths")
    abspath = os.path.abspath(path)
    t0 = time.perf_counter()
    t_loader = template._loader
    plan = t_loader._frame_plan
    index = dict(t_loader._index)
    t0_hint, t1_hint = _time_hint(abspath, fmt)
    catalog = [
        replace(
            meta, source=abspath, sample_count=0, t_min=t0_hint, t_max=t1_hint,
            observed_values=(), value_counts=(),
        )
        for meta in template.catalog
    ]
    extras = 0
    template_fids = getattr(t_loader, "_template_fids", set())
    if scan_extra_fids and abspath != template.file:
        fids, _ = _read_meta(abspath, fmt)
        extra_fids = set(np.unique(fids).tolist()) - template_fids
        del fids
        if extra_fids:
            dbc_plan = _frame_plan(_load_dbc_messages(list(dbc_paths)))
            for fid in extra_fids:
                for sig_name, export_name, unit in dbc_plan.get(fid, ("", ()))[1]:
                    if export_name in index:
                        continue
                    index[export_name] = (fid, sig_name, unit)
                    catalog.append(
                        SignalMeta(
                            name=export_name, unit=unit, source=abspath,
                            channel_group=dbc_plan[fid][0], sample_count=0,
                            t_min=t0_hint, t_max=t1_hint,
                        )
                    )
                    extras += 1
            LOG.info("懒加载补齐异构文件独有信号: %s | 新报文 %d 个 → %d 个信号",
                     abspath, len(extra_fids), extras)
    loader = _CanSignalLoader(abspath, fmt, list(dbc_paths), plan, index,
                              messages=getattr(t_loader, "_messages", None))
    recording = Recording(file=abspath, format=fmt, catalog=catalog, loader=loader)
    loader.bind_recording(recording)
    LOG.info("打开 %s(懒加载): %s | 时间范围 %.3f~%.3f | 目录 %d 个信号（补 %d 个）| %.3fs",
             fmt.upper(), abspath, t0_hint, t1_hint, len(catalog), extras,
             time.perf_counter() - t0)
    return DataBundle([recording])
