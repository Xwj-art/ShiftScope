"""ingest.frame_disk_cache —— CAN(BLF/ASC) 帧与元数据磁盘缓存。

解决「第一次打开慢可以理解，但之后每次都要高速」：
- 元数据扫描（fid + timestamp）与整文件帧数组（fid + timestamp + datas + dlen）
  按文件签名（绝对路径 + mtime_ns + size + 格式 + 版本）缓存为 .npz；
- 同一路径文件再次打开 / 再次首次取数时直接 np.load，跳过几十秒的文本解析；
- 文件被改动（mtime/size 变化）缓存自动失效；
- 总容量上限（默认 2048MB，SHIFTSCOPE_FRAME_DISK_CACHE_MB 可调；0 关闭），
  超限时按访问时间淘汰最旧的缓存文件；
- 任何磁盘/缓存读写异常一律静默回退到正常解析，不影响功能。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from pathlib import Path

import numpy as np

from .cache import _cache_dir

LOG = logging.getLogger(__name__)

_VERSION = 1
_META_SUFFIX = ".meta.npz"
_FRAME_SUFFIX = ".frames.npz"
_INDEX_SUFFIX = ".index.npz"


def _budget_bytes() -> int:
    try:
        return max(0, int(float(os.environ.get("SHIFTSCOPE_FRAME_DISK_CACHE_MB", "2048")) * 1024 * 1024))
    except (TypeError, ValueError):
        return 2048 * 1024 * 1024


def _cache_subdir() -> Path:
    return _cache_dir() / "frames"


def make_key(path: str, fmt: str, kind: str) -> str:
    """文件签名 + 格式 + 类型 → 稳定缓存键。"""
    try:
        st = os.stat(path)
        sig = [os.path.abspath(path), st.st_mtime_ns, st.st_size]
    except OSError:
        sig = [os.path.abspath(path), None, None]
    raw = json.dumps(
        [_VERSION, fmt, kind, sig], sort_keys=True, ensure_ascii=False
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _entry(key: str, kind: str) -> Path:
    suffix = (
        _META_SUFFIX if kind == "meta"
        else _INDEX_SUFFIX if kind == "index"
        else _FRAME_SUFFIX
    )
    return _cache_subdir() / f"{key}{suffix}"


def _prune() -> None:
    """超过预算时按 mtime 淘汰最旧的缓存文件。"""
    budget = _budget_bytes()
    if budget <= 0:
        return
    d = _cache_subdir()
    try:
        entries = [
            (de.stat().st_mtime_ns, de.stat().st_size, de.path)
            for de in os.scandir(d)
            if de.is_file() and de.name.endswith((_META_SUFFIX, _FRAME_SUFFIX, _INDEX_SUFFIX))
        ]
    except OSError:
        return
    total = sum(e[1] for e in entries)
    if total <= budget:
        return
    entries.sort(key=lambda e: e[0])
    for _mtime, size, path in entries:
        if total <= budget:
            break
        try:
            os.unlink(path)
            total -= size
        except OSError:
            continue
    LOG.info("帧磁盘缓存淘汰: 当前 %.1fMB / 预算 %.0fMB",
             total / 1e6, budget / 1e6)


def load(key: str, kind: str):
    """命中返回 npz 里的数组元组；未命中/损坏返回 None。"""
    if _budget_bytes() <= 0:
        return None
    path = _entry(key, kind)
    if not path.is_file():
        return None
    t0 = time.perf_counter()
    try:
        with np.load(path, allow_pickle=False) as z:
            if kind == "index":
                out = {name: z[name] for name in z.files}
            else:
                names = ("fids", "timestamps") if kind == "meta" else (
                    "fids", "timestamps", "datas", "dlen"
                )
                out = tuple(z[n] for n in names)
        # 命中时更新 mtime 作为 LRU 依据
        try:
            now = time.time()
            os.utime(path, (now, now))
        except OSError:
            pass
        LOG.info("%s磁盘缓存命中: %s | %.2fs",
                 "元数据" if kind == "meta" else ("索引" if kind == "index" else "帧"),
                 path.name[:16], time.perf_counter() - t0)
        return out
    except Exception as exc:
        LOG.debug("帧磁盘缓存读取失败(%s): %s", path.name, exc)
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        return None


def save(key: str, kind: str, arrays: tuple) -> None:
    """原子写入缓存；失败静默忽略。"""
    budget = _budget_bytes()
    if budget <= 0:
        return
    d = _cache_subdir()
    dest = _entry(key, kind)
    tmp = dest.with_name(f"{dest.name}.{os.getpid()}.tmp")
    t0 = time.perf_counter()
    try:
        d.mkdir(parents=True, exist_ok=True)
        if kind == "index":
            payload = dict(arrays)
        else:
            names = ("fids", "timestamps") if kind == "meta" else (
                "fids", "timestamps", "datas", "dlen"
            )
            payload = dict(zip(names, arrays))
        with tmp.open("wb") as fh:
            np.savez(fh, **payload)
        os.replace(tmp, dest)
        LOG.info("%s磁盘缓存写入: %s | %.1fMB, %.2fs",
                 "元数据" if kind == "meta" else ("索引" if kind == "index" else "帧"),
                 dest.name[:16], dest.stat().st_size / 1e6, time.perf_counter() - t0)
        _prune()
    except Exception as exc:
        LOG.debug("帧磁盘缓存写入失败(%s): %s", dest.name, exc)
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
