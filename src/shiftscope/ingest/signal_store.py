"""ingest.signal_store —— 解码信号的 memmap 磁盘列式缓存（有界匿名内存）。

动机：eager 全信号预缓存后，单 BLF 842 信号的 ``v`` 数组占 201MB，8 文件占
1.39GB，55 文件外推约 9.6GB 匿名内存，会挤占系统页缓存并可能 OOM。

做法：eager 解码完成后立即把每个信号的 ``t``（同报文共享一份）与 ``v``
按 4096 字节对齐连续写入一个二进制文件，再把 ``Recording._cache`` 中的数组
替换为该文件的 ``np.memmap`` 只读视图：

* 每文件只持有 **一个** memmap 基对象（55 文件仅 55 个映射句柄，不会耗尽
  Windows 句柄），各信号 t/v 为基对象的切片视图，物理内存完全交给 OS 页缓存
  按需调页；进程内匿名内存与文件数、信号数基本解耦。
* 同一文件（路径 + mtime_ns + size + DBC 签名 + 版本）再次打开时直接命中
  manifest + mmap，跳过读帧/解析/解码，加载接近瞬时。
* 磁盘容量有上限（默认 8192MB，``SHIFTSCOPE_SIGNAL_DISK_CACHE_MB`` 可调，
  设为 0 关闭本缓存），超限时按访问时间淘汰；当前进程仍映射的文件跳过。
* 任何磁盘异常一律静默回退到纯内存 eager 缓存，不影响功能与精度（float64 原样落盘）。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import pickle
import threading
import time
import uuid
from pathlib import Path

import numpy as np

from ..core.models import Recording, SignalSeries

LOG = logging.getLogger(__name__)

_VERSION = 3
_ALIGN = 4096
_DTYPE = np.dtype("<f8")
_DEFAULT_BUDGET_MB = 16384

# 当前进程仍持有 memmap 的缓存（prune 时不可 unlink，Windows 会拒绝删除）
_OPEN_STORES: dict[str, "SignalDiskStore"] = {}
# 文件级并行加载时保护 _OPEN_STORES、预算检查与磁盘淘汰
_STORE_LOCK = threading.RLock()


def _budget_bytes() -> int:
    try:
        mb = float(os.environ.get("SHIFTSCOPE_SIGNAL_DISK_CACHE_MB", _DEFAULT_BUDGET_MB))
    except (TypeError, ValueError):
        mb = _DEFAULT_BUDGET_MB
    return max(0, int(mb * 1024 * 1024))


def enabled() -> bool:
    return _budget_bytes() > 0


def _store_dir() -> Path:
    from .cache import _cache_dir

    return _cache_dir() / "signals"


def _file_sig(path: str) -> list:
    try:
        st = os.stat(path)
        return [os.path.abspath(path), st.st_mtime_ns, st.st_size]
    except OSError:
        return [os.path.abspath(path), None, None]


def make_key(path: str, fmt: str, dbc_paths: list[str] | None = None) -> str:
    """源文件签名 + DBC 签名 + 格式 + 版本 → 稳定缓存键。"""
    payload = {
        "v": _VERSION,
        "fmt": fmt,
        "file": _file_sig(path),
        "dbc": [_file_sig(p) for p in (dbc_paths or [])],
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _bin_path(key: str) -> Path:
    return _store_dir() / f"{key}.bin"


def _manifest_path(key: str) -> Path:
    return _store_dir() / f"{key}.pkl"


def _align_pos(pos: int) -> int:
    return (pos + _ALIGN - 1) // _ALIGN * _ALIGN


def _prune() -> None:
    """超过磁盘预算时按 mtime 淘汰最旧条目（跳过当前进程已映射的）。"""
    with _STORE_LOCK:
        _prune_locked()


def _prune_locked() -> None:
    budget = _budget_bytes()
    if budget <= 0:
        return
    d = _store_dir()
    try:
        entries = []
        with os.scandir(d) as it:
            for de in it:
                if de.is_file() and de.name.endswith((".bin", ".pkl")):
                    st = de.stat()
                    entries.append((st.st_mtime_ns, st.st_size, de.name, de.path))
    except OSError:
        return
    by_key: dict[str, dict] = {}
    for mtime, size, name, path in entries:
        key = name.rsplit(".", 1)[0]
        rec = by_key.setdefault(key, {"mtime": mtime, "size": 0, "paths": []})
        rec["mtime"] = min(rec["mtime"], mtime)
        rec["size"] += size
        rec["paths"].append(path)
    total = sum(r["size"] for r in by_key.values())
    if total <= budget:
        return
    for key, rec in sorted(by_key.items(), key=lambda kv: kv[1]["mtime"]):
        if total <= budget:
            break
        if key in _OPEN_STORES:
            continue
        ok = True
        for p in rec["paths"]:
            try:
                os.unlink(p)
            except OSError:
                ok = False
        if ok:
            total -= rec["size"]
    LOG.info("信号磁盘缓存淘汰: 当前 %.1fMB / 预算 %.0fMB",
             total / 1e6, budget / 1e6)


class SignalDiskStore:
    """一份源文件的 memmap 信号存储。每文件一个 mmap 基对象。"""

    def __init__(self, key: str, bin_path: Path, manifest: dict) -> None:
        self.key = key
        self.bin_path = bin_path
        self.manifest = manifest
        self.file = manifest["file"]
        self.format = manifest["format"]
        self.catalog = tuple(manifest["catalog"])
        self._entries: dict[str, dict] = manifest["signals"]
        self._base: np.memmap | None = None

    def _mmap(self) -> np.memmap:
        if self._base is None:
            self._base = np.memmap(self.bin_path, dtype=np.uint8, mode="r")
        return self._base

    def _view(self, off: int, n: int) -> np.ndarray:
        base = self._mmap()
        return base[off: off + n * _DTYPE.itemsize].view(_DTYPE)

    def series(self, name: str) -> SignalSeries:
        e = self._entries.get(name)
        if e is None:
            raise KeyError(name)
        t = self._view(int(e["t_off"]), int(e["t_len"]))
        v = self._view(int(e["v_off"]), int(e["v_len"]))
        return SignalSeries(
            name, t, v, unit=str(e.get("unit", "")),
            source=str(e.get("source", "")), validate=False,
        )

    def to_recording(self) -> Recording:
        """还原带 memmap 信号缓存的 Recording（_cache 全量就位，无匿名数组）。"""
        rec = Recording(self.file, self.format, self.catalog, loader=self.series)
        for meta in self.catalog:
            try:
                rec._cache[meta.name] = self.series(meta.name)
            except KeyError:
                pass
        with _STORE_LOCK:
            _OPEN_STORES[self.key] = self
            _touch(self.key)
        return rec

    def close(self) -> None:
        self._base = None
        with _STORE_LOCK:
            _OPEN_STORES.pop(self.key, None)


def _touch(key: str) -> None:
    try:
        now = time.time()
        for p in (_bin_path(key), _manifest_path(key)):
            if p.is_file():
                os.utime(p, (now, now))
    except OSError:
        pass


def load(key: str, path: str, fmt: str, dbc_paths: list[str] | None = None) -> SignalDiskStore | None:
    """命中返回 SignalDiskStore；失效/损坏/关闭返回 None。"""
    with _STORE_LOCK:
        return _load_locked(key, path, fmt, dbc_paths)


def _load_locked(key: str, path: str, fmt: str, dbc_paths: list[str] | None = None) -> SignalDiskStore | None:
    if not enabled():
        return None
    if key in _OPEN_STORES:
        return _OPEN_STORES[key]
    mp, bp = _manifest_path(key), _bin_path(key)
    if not (mp.is_file() and bp.is_file()):
        return None
    try:
        with mp.open("rb") as f:
            manifest = pickle.load(f)
        if not isinstance(manifest, dict) or manifest.get("version") != _VERSION:
            return None
        # 源文件 / DBC 任一变动即失效
        if manifest.get("file_sig") != _file_sig(path):
            return None
        if manifest.get("dbc_sig") != [_file_sig(p) for p in (dbc_paths or [])]:
            return None
        if manifest.get("format") != fmt:
            return None
        if bp.stat().st_size != int(manifest["nbytes"]):
            return None
        store = SignalDiskStore(key, bp, manifest)
        store._mmap()  # 尽早暴露损坏
        _OPEN_STORES[key] = store
        _touch(key)
        LOG.info("信号 memmap 缓存命中: %s (%d 信号)",
                 os.path.basename(path), len(store.catalog))
        return store
    except Exception as exc:  # 缓存损坏 → 静默回退
        LOG.debug("信号磁盘缓存读取失败(%s): %s", key[:12], exc)
        _OPEN_STORES.pop(key, None)
        return None


def materialize(key: str, rec: Recording, *, dbc_paths: list[str] | None = None) -> SignalDiskStore | None:
    """把已解码的 Recording._cache 落盘为 memmap 并原地替换缓存数组。

    返回 SignalDiskStore；若关闭缓存、无信号或写盘失败则返回 None，
    原有内存缓存保持不变（功能不受影响）。
    """
    if not enabled():
        return None
    with _STORE_LOCK:
        if key in _OPEN_STORES:
            return _OPEN_STORES[key]
    if not rec._cache:
        return None
    d = _store_dir()
    bp, mp = _bin_path(key), _manifest_path(key)
    tmp_bin = d / f"{key}.{uuid.uuid4().hex[:8]}.tmpbin"
    tmp_mp = d / f"{key}.{uuid.uuid4().hex[:8]}.tmppkl"
    try:
        d.mkdir(parents=True, exist_ok=True)
        entries: dict[str, dict] = {}
        t_blocks: dict[tuple, tuple[int, int]] = {}
        pos = 0
        plan: list[tuple[str, tuple, tuple]] = []
        for meta in rec.catalog:
            s = rec._cache.get(meta.name)
            if s is None or s.t.dtype != _DTYPE or s.v.dtype != _DTYPE:
                continue  # 非 float64 信号保留内存路径
            t, v = s.t, s.v
            if not (t.flags.c_contiguous and v.flags.c_contiguous):
                t, v = np.ascontiguousarray(t, dtype=_DTYPE), np.ascontiguousarray(v, dtype=_DTYPE)
            ai = t.__array_interface__
            t_key = (ai["data"][0], tuple(t.shape), tuple(t.strides))
            if t_key in t_blocks:
                t_off, t_len = t_blocks[t_key]
            else:
                t_off, t_len = _align_pos(pos), int(t.size)
                pos = t_off + t_len * _DTYPE.itemsize
                t_blocks[t_key] = (t_off, t_len)
                plan.append(("t", t, t_off))
            v_off, v_len = _align_pos(pos), int(v.size)
            pos = v_off + v_len * _DTYPE.itemsize
            plan.append(("v", v, v_off))
            entries[meta.name] = {
                "t_off": t_off, "t_len": t_len,
                "v_off": v_off, "v_len": v_len,
                "unit": s.unit, "source": s.source,
            }
        if not entries:
            return None
        nbytes = _align_pos(pos)
        # 预算硬约束：先淘汰未映射旧缓存；若仍超预算则该文件回退纯内存，
        # 避免磁盘无限增长（当前进程已映射的文件在 Windows 上无法删除）。
        with _STORE_LOCK:
            _prune_locked()
            try:
                cur = sum(pp.stat().st_size for pp in d.glob("*.bin") if pp.is_file())
            except OSError:
                cur = 0
            budget = _budget_bytes()
        if cur + nbytes > budget:
            LOG.warning("信号 memmap 缓存超出预算（%.1f + %.1f > %.0fMB），本文件回退内存缓存: %s",
                        cur / 1e6, nbytes / 1e6, budget / 1e6, os.path.basename(rec.file))
            return None
        with tmp_bin.open("wb") as f:
            f.truncate(nbytes)
            for _kind, arr, off in plan:
                f.seek(off)
                arr.tofile(f)
            f.flush()
        manifest = {
            "version": _VERSION,
            "file": rec.file,
            "format": rec.format,
            "file_sig": _file_sig(rec.file),
            "dbc_sig": [_file_sig(p) for p in (dbc_paths or [])],
            "nbytes": nbytes,
            "catalog": tuple(rec.catalog),
            "signals": entries,
        }
        with tmp_mp.open("wb") as f:
            pickle.dump(manifest, f, protocol=pickle.HIGHEST_PROTOCOL)
        os.replace(tmp_bin, bp)
        os.replace(tmp_mp, mp)
        tmp_bin = tmp_mp = None
        store = SignalDiskStore(key, bp, manifest)
        store._mmap()
        # 原地替换：旧匿名数组随引用归零立即释放
        for name, e in entries.items():
            s = rec._cache.get(name)
            if s is None:
                continue
            rec._cache[name] = store.series(name)
        rec._loader = None
        with _STORE_LOCK:
            _OPEN_STORES[key] = store
            _touch(key)
            _prune_locked()
        LOG.info("信号 memmap 落盘: %s | %d 信号, %.1fMB（t 共享 %d 块）",
                 os.path.basename(rec.file), len(entries), nbytes / 1e6, len(t_blocks))
        return store
    except Exception as exc:
        LOG.warning("信号 memmap 落盘失败（回退内存缓存）: %s | %s",
                    os.path.basename(rec.file), exc)
        for p in (tmp_bin, tmp_mp):
            if p is not None:
                try:
                    p.unlink(missing_ok=True)
                except OSError:
                    pass
        return None
