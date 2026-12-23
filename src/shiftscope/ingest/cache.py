"""ingest.cache —— 解析结果磁盘缓存（数量级降低重复加载耗时）。

场景：同一 BLF/MDF/CSV 文件在多次分析、多次调参中被反复打开，而每次都
重新解析 88 万帧耗时 ~0.86s。缓存把「解析后的 DataBundle」持久化到磁盘，
命中时只需一次 pickle 反序列化（~372KB / <0.01s），提速两个数量级。

设计：
- key = 文件签名(path, mtime_ns, size) + DBC 签名 + 格式 + 缓存版本；
  文件/DBC 任一变化自动失效，不缓存陈旧数据。
- 缓存目录用平台应用数据目录（Windows: %APPDATA%/ShiftScope/cache），
  与配置保存目录一致；不写入用户数据文件所在目录。
- 缓存失败（目录不可写、pickle 异常）一律静默回退到正常解析，不影响功能。
- 只缓存 eager 格式的 DataBundle（BLF/ASC/CSV/ASCI）；MDF 惰性加载的
  Recording 含 loader 闭包不可 pickle，跳过缓存。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import pickle
from pathlib import Path

from ..core.models import DataBundle

LOG = logging.getLogger(__name__)

_CACHE_VERSION = 1


def _cache_dir() -> Path:
    """缓存目录：优先系统应用数据目录，失败回退用户主目录。"""
    try:
        from PySide6.QtCore import QStandardPaths

        loc = QStandardPaths.writableLocation(
            QStandardPaths.StandardLocation.AppDataLocation
        )
        if loc:
            return Path(loc) / "cache"
    except Exception:
        pass
    return Path.home() / ".shiftscope" / "cache"


def _file_sig(path: str) -> list:
    try:
        st = os.stat(path)
        return [os.path.abspath(path), st.st_mtime_ns, st.st_size]
    except OSError:
        return [os.path.abspath(path), None, None]


def cache_key(path: str, fmt: str, dbc_paths: list[str] | None = None) -> str:
    """由文件签名 + DBC 签名 + 格式 + 版本生成稳定 key。"""
    payload = {
        "v": _CACHE_VERSION,
        "fmt": fmt,
        "file": _file_sig(path),
        "dbc": [_file_sig(p) for p in (dbc_paths or [])],
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def get_cached(key: str) -> DataBundle | None:
    """命中缓存返回 DataBundle；未命中或损坏返回 None。"""
    try:
        p = _cache_dir() / f"{key}.pkl"
        if not p.exists():
            return None
        with p.open("rb") as f:
            bundle = pickle.load(f)
        if isinstance(bundle, DataBundle):
            LOG.debug("缓存命中 %s", key[:12])
            return bundle
    except Exception as exc:  # 缓存损坏/不可读 → 静默回退
        LOG.debug("缓存读取失败: %s", exc)
    return None


def put_cached(key: str, bundle: DataBundle) -> None:
    """写入缓存（原子替换，避免半写文件）。失败静默忽略。"""
    if any(getattr(rec, "_loader", None) is not None for rec in bundle.recordings):
        return  # 惰性加载的 Recording 含闭包，不可 pickle
    try:
        d = _cache_dir()
        d.mkdir(parents=True, exist_ok=True)
        tmp = d / f"{key}.pkl.tmp"
        final = d / f"{key}.pkl"
        with tmp.open("wb") as f:
            pickle.dump(bundle, f, protocol=pickle.HIGHEST_PROTOCOL)
        os.replace(tmp, final)
    except Exception as exc:
        LOG.debug("缓存写入失败: %s", exc)
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass
