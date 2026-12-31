"""ingest.column_cache —— 按 (文件签名, 格式, 信号名) 缓存解码后的信号列。

懒加载模式下只有在信号真正被需要时（出现值 / 分析 / 曲线）才解码；解码结果
按信号粒度落盘，下次打开同一文件、再次分析/看曲线直接命中，避免重复扫描与解码。
与旧的「整文件全信号 memmap」不同：只写被请求过的信号，体积与所选信号数成正比。

- 目录：`<cache_dir>/signals/<sha256>.sig.npz`，含 t / v / unit / source；
- 文件签名（绝对路径 + mtime_ns + size）变化自动失效；
- 总容量上限默认 1024MB（SHIFTSCOPE_SIGNAL_CACHE_MB 可调，0 关闭），超限按 LRU 淘汰；
- 任何读写异常静默回退到重新解码，不影响功能。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from pathlib import Path

import numpy as np

from ..core.models import SignalSeries
from . import cache as _cache_mod

LOG = logging.getLogger(__name__)

_VERSION = 1
_SUFFIX = ".sig.npz"


def _budget_bytes() -> int:
    try:
        return max(
            0,
            int(float(os.environ.get("SHIFTSCOPE_SIGNAL_CACHE_MB", "1024")) * 1024 * 1024),
        )
    except (TypeError, ValueError):
        return 1024 * 1024 * 1024


def _subdir() -> Path:
    return _cache_mod._cache_dir() / "signals"


def _key(path: str, fmt: str, name: str) -> str:
    try:
        st = os.stat(path)
        sig = [os.path.abspath(path), st.st_mtime_ns, st.st_size]
    except OSError:
        sig = [os.path.abspath(path), None, None]
    raw = json.dumps(
        [_VERSION, fmt, sig, str(name)], sort_keys=True, ensure_ascii=False
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _entry(path: str, fmt: str, name: str) -> Path:
    return _subdir() / f"{_key(path, fmt, name)}{_SUFFIX}"


def _prune() -> None:
    budget = _budget_bytes()
    if budget <= 0:
        return
    d = _subdir()
    try:
        entries = [
            (de.stat().st_mtime_ns, de.stat().st_size, de.path)
            for de in os.scandir(d)
            if de.is_file() and de.name.endswith(_SUFFIX)
        ]
    except OSError:
        return
    total = sum(e[1] for e in entries)
    if total <= budget:
        return
    entries.sort(key=lambda e: e[0])
    for _m, size, p in entries:
        if total <= budget:
            break
        try:
            os.unlink(p)
            total -= size
        except OSError:
            continue


def load(path: str, fmt: str, name: str, *, source: str = "") -> SignalSeries | None:
    """命中返回信号序列；未命中/损坏/关闭缓存返回 None。"""
    if _budget_bytes() <= 0:
        return None
    f = _entry(path, fmt, name)
    if not f.is_file():
        return None
    t0 = time.perf_counter()
    try:
        with np.load(f, allow_pickle=False) as z:
            t = np.asarray(z["t"], dtype=np.float64)
            v = np.asarray(z["v"])
            unit = str(z["unit"].item()) if "unit" in z.files else ""
            src = str(z["source"].item()) if "source" in z.files else source
        s = SignalSeries(name, t, v, unit=unit, source=src or source, validate=False)
        try:
            now = time.time()
            os.utime(f, (now, now))
        except OSError:
            pass
        LOG.debug("信号列缓存命中: %s | %s | %d 点 | %.3fs",
                  name, os.path.basename(path), len(s), time.perf_counter() - t0)
        return s
    except Exception as exc:
        LOG.debug("信号列缓存读取失败(%s): %s", f.name, exc)
        try:
            f.unlink(missing_ok=True)
        except OSError:
            pass
        return None


def save(path: str, fmt: str, name: str, series: SignalSeries) -> bool:
    """把一条已解码信号写入磁盘缓存；不可缓存的 dtype / 异常返回 False。"""
    budget = _budget_bytes()
    if budget <= 0:
        return False
    v = np.asarray(series.v)
    if v.dtype == object:
        return False
    dest = _entry(path, fmt, name)
    tmp = dest.with_name(f"{dest.name}.{os.getpid()}.tmp")
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        with tmp.open("wb") as fh:
            np.savez(
                fh,
                t=np.asarray(series.t, dtype=np.float64),
                v=v,
                unit=np.asarray(str(series.unit or "")),
                source=np.asarray(str(series.source or path)),
            )
        os.replace(tmp, dest)
        _prune()
        return True
    except Exception as exc:
        LOG.debug("信号列缓存写入失败(%s): %s", dest.name, exc)
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        return False


class _CachedLoader:
    """给 loader 套一层磁盘列缓存：命中直接返回，未命中解码并回写。

    其余属性（帧索引/缓存状态等）透传给内层 loader，避免破坏外部检查。
    """

    __slots__ = ("_inner", "_file", "_fmt", "_pending")

    def __init__(self, inner, file: str, fmt: str) -> None:
        self._inner = inner
        self._file = str(file)
        self._fmt = str(fmt)
        self._pending: set[str] = set()

    def __getattr__(self, item):
        inner = object.__getattribute__(self, "_inner")
        if inner is None:
            raise AttributeError(item)
        return getattr(inner, item)

    def __call__(self, name: str) -> SignalSeries:
        hit = load(self._file, self._fmt, name)
        if hit is not None:
            return hit
        s = self._inner(name)
        save(self._file, self._fmt, name, s)
        return s

    def get_many(self, names) -> dict[str, SignalSeries]:
        """批量路径同样走磁盘列缓存：先读命中项，只把未命中的交给内层批量解码。

        否则 Recording.get_many 会经 __getattr__ 直接穿透到内层 get_many，
        既不复用上次落盘的列缓存，也不把本次解码结果写回缓存。
        """
        out: dict[str, SignalSeries] = {}
        missing: list[str] = []
        for name in names:
            hit = load(self._file, self._fmt, name)
            if hit is not None:
                out[name] = hit
            else:
                missing.append(name)
        if not missing:
            return out
        inner = object.__getattribute__(self, "_inner")
        batch = getattr(inner, "get_many", None)
        if batch is not None:
            got = batch(missing)
        else:
            got = {name: inner(name) for name in missing}
        for name in missing:
            s = got.get(name)
            if s is None:
                continue
            save(self._file, self._fmt, name, s)
            out[name] = s
        return out

    def __getstate__(self):
        return {"inner": self._inner, "file": self._file, "fmt": self._fmt}

    def __setstate__(self, state):
        self._inner = state["inner"]
        self._file = state["file"]
        self._fmt = state["fmt"]
        self._pending = set()


def attach_to_bundle(bundle) -> None:
    """给懒加载 Recording 套上按信号列缓存（CSV/ASCI 已有整文件列缓存，跳过）。"""
    for rec in getattr(bundle, "recordings", ()):
        if rec.format in ("csv", "asci"):
            continue
        loader = getattr(rec, "_loader", None)
        if loader is None or isinstance(loader, _CachedLoader):
            continue
        rec._loader = _CachedLoader(loader, rec.file, rec.format)
