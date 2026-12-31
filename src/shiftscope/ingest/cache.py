"""ingest.cache —— 解析结果磁盘缓存（列式存储，按信号按需加载）。

场景：同一 CSV/ASCI 文件在多次分析、多次调参中被反复打开，每次重新解析
全量文本耗时较长。旧实现把整个 DataBundle（含全部信号数组）pickle 成一个
大文件，命中时需要一次性反序列化全部数组；本实现改为列式缓存：

- 目录布局：``<cache_dir>/<key>.col/``
  - ``manifest.pkl``：版本、各 Recording 文件/格式/catalog、信号→数组文件映射；
  - ``t_<i>.npy`` / ``v_<i>.npy``：每个信号的时间轴与值数组分别存 ``.npy``。
    多个信号共享同一时间轴切片（同一底层存储/偏移/形状）时只写一份 ``t``。
- 命中时返回带 loader 的惰性 Recording：只读 manifest，访问哪个信号才
  ``np.load`` 哪个信号的数组（不会把整份文件的 100 列一次性解码进内存）。
- key = 文件签名(path, mtime_ns, size) + DBC 签名 + 格式 + 缓存版本；
  文件/DBC 任一变化自动失效。
- 原子写：先写临时目录，再替换正式目录；manifest 最后写入。
- 缓存失败（目录不可写、磁盘满、数据损坏）一律静默回退到正常解析，不影响功能。
- 只缓存 eager 格式的 DataBundle（CSV/ASCI）；BLF/ASC/MDF 为惰性数据源
  （Recording 含 loader），打开很快、不写缓存。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import pickle
import shutil
import uuid
from pathlib import Path

import numpy as np

from ..core.errors import ShiftScopeError
from ..core.models import DataBundle, Recording, SignalSeries

LOG = logging.getLogger(__name__)

_CACHE_VERSION = 4
_MANIFEST = "manifest.pkl"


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


def _entry_dir(key: str) -> Path:
    return _cache_dir() / f"{key}.col"


def _array_view_key(arr: np.ndarray):
    """同一底层存储、同一偏移/形状/步长/类型的数组视为可共享同一 .npy 文件。"""
    try:
        ai = arr.__array_interface__
        return (ai["data"][0], tuple(arr.shape), tuple(arr.strides), arr.dtype.str)
    except Exception:
        return None


def _save_npy(path: Path, arr: np.ndarray) -> None:
    """写 .npy（对象数组由 numpy 自行 pickle；数值数组纯二进制）。"""
    with path.open("wb") as f:
        np.save(f, arr, allow_pickle=(arr.dtype == object))


def _make_loader(rec_dir: Path, entries: dict[str, dict], catalog):
    """为缓存的 Recording 构造按信号惰性加载的 loader。"""
    meta_by_name = {m.name: m for m in catalog}
    base = str(rec_dir)

    def loader(name: str) -> SignalSeries:
        e = entries.get(name)
        if e is None:
            raise KeyError(name)
        try:
            t_path = rec_dir / e["t_file"]
            v_path = rec_dir / e["v_file"]
            t = np.load(t_path, allow_pickle=False)
            v = np.load(v_path, allow_pickle=bool(e.get("needs_pickle", False)))
        except Exception as exc:
            raise ShiftScopeError(f"缓存数据损坏 {base}: {exc}") from exc
        assert isinstance(t, np.ndarray) and isinstance(v, np.ndarray)
        assert t.ndim == 1 and t.shape == v.shape, (
            f"缓存信号 {name} t/v 形状不一致: {t.shape} vs {v.shape}"
        )
        meta = meta_by_name.get(name)
        return SignalSeries(
            name, t, v,
            unit=str(e.get("unit", meta.unit if meta else "")),
            source=str(e.get("source", meta.source if meta else "")),
        )

    return loader


def _load_from_dir(entry: Path) -> DataBundle | None:
    manifest_path = entry / _MANIFEST
    if not manifest_path.is_file():
        return None
    try:
        with manifest_path.open("rb") as f:
            manifest = pickle.load(f)
        if not isinstance(manifest, dict) or manifest.get("version") != _CACHE_VERSION:
            return None
        rec_manifests = manifest.get("recordings")
        if not isinstance(rec_manifests, list) or not rec_manifests:
            return None

        recordings: list[Recording] = []
        # 目录只 scandir 一次拿到全部文件大小（Windows 上逐文件 is_file/open 数百次
        # 实测 ~0.6s，scandir 复用目录项元数据 <0.01s），校验 manifest 记录的大小。
        present_sizes: dict[str, int] = {}
        with os.scandir(entry) as it:
            for de in it:
                try:
                    if de.is_file():
                        present_sizes[de.name] = int(de.stat().st_size)
                except OSError:
                    return None
        for rd in rec_manifests:
            catalog = tuple(rd["catalog"])
            entries = {e["name"]: e for e in rd["signals"]}
            if len(entries) != len(catalog):
                return None  # catalog 与信号清单不一致 → 视为损坏
            for meta in catalog:
                e = entries.get(meta.name)
                if e is None:
                    return None
                t_file, v_file = e["t_file"], e["v_file"]
                if present_sizes.get(t_file) != int(e["t_size"]):
                    return None  # 数组缺失或被截断/改动 → 视为缓存损坏
                if present_sizes.get(v_file) != int(e["v_size"]):
                    return None
                assert int(meta.sample_count) >= 0
            loader = _make_loader(entry, entries, catalog)
            recordings.append(Recording(
                rd["file"], rd["format"], catalog, loader=loader,
            ))
        if not recordings:
            return None
        return DataBundle(recordings)
    except Exception as exc:  # 缓存损坏/不可读 → 静默回退
        LOG.debug("缓存读取失败: %s", exc)
        return None


def get_cached(key: str) -> DataBundle | None:
    """命中缓存返回 DataBundle（信号按需惰性加载）；未命中或损坏返回 None。"""
    try:
        entry = _entry_dir(key)
        if not entry.is_dir():
            return None
        bundle = _load_from_dir(entry)
        if bundle is not None:
            LOG.debug("列式缓存命中 %s", key[:12])
        return bundle
    except Exception as exc:
        LOG.debug("缓存读取失败: %s", exc)
        return None


def _write_column_cache(dest: Path, bundle: DataBundle) -> None:
    """把 DataBundle 写成列式目录（manifest 最后落盘）。"""
    rec_manifests: list[dict] = []
    t_files: dict[object, tuple[str, int]] = {}
    t_counter = 0
    v_counter = 0
    for rec in bundle.recordings:
        assert isinstance(rec, Recording)
        signals: list[dict] = []
        catalog = tuple(rec.catalog)
        for meta in catalog:
            s = rec.get(meta.name)
            assert isinstance(s, SignalSeries), f"缓存写入遇到非 SignalSeries: {meta.name}"
            assert s.t.ndim == 1 and s.t.shape == s.v.shape
            # 时间轴共享：CSV/ASCI 多信号共用同一 t 数组的切片，只写一份
            view_key = _array_view_key(s.t)
            shared = t_files.get(view_key) if view_key is not None else None
            if shared is None:
                t_file = f"t_{t_counter}.npy"
                t_counter += 1
                _save_npy(dest / t_file, np.ascontiguousarray(s.t))
                shared = (t_file, int((dest / t_file).stat().st_size))
                if view_key is not None:
                    t_files[view_key] = shared
            t_file, t_size = shared
            v_file = f"v_{v_counter}.npy"
            v_counter += 1
            needs_pickle = s.v.dtype == object
            _save_npy(dest / v_file, np.ascontiguousarray(s.v))
            v_size = int((dest / v_file).stat().st_size)
            assert t_size > 0 and v_size > 0
            signals.append({
                "name": meta.name,
                "t_file": t_file,
                "v_file": v_file,
                "t_size": t_size,
                "v_size": v_size,
                "needs_pickle": needs_pickle,
                "unit": s.unit,
                "source": s.source,
            })
        rec_manifests.append({
            "file": rec.file,
            "format": rec.format,
            "catalog": catalog,
            "signals": signals,
        })
    manifest = {"version": _CACHE_VERSION, "recordings": rec_manifests}
    with (dest / _MANIFEST).open("wb") as f:
        pickle.dump(manifest, f, protocol=pickle.HIGHEST_PROTOCOL)
    assert (dest / _MANIFEST).is_file()


def put_cached(key: str, bundle: DataBundle) -> None:
    """写入列式缓存（临时目录写完后原子替换）。失败静默忽略。"""
    if any(getattr(rec, "_loader", None) is not None for rec in bundle.recordings):
        return  # 惰性加载的 Recording 含闭包，不重复缓存
    tmp: Path | None = None
    backup: Path | None = None
    try:
        d = _cache_dir()
        d.mkdir(parents=True, exist_ok=True)
        final = _entry_dir(key)
        tmp = d / f"{key}.tmp-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        tmp.mkdir()
        _write_column_cache(tmp, bundle)
        if final.exists():
            backup = d / f"{key}.old-{os.getpid()}-{uuid.uuid4().hex[:8]}"
            os.replace(final, backup)
        os.replace(tmp, final)
        tmp = None
        if backup is not None:
            shutil.rmtree(backup, ignore_errors=True)
            backup = None
        LOG.debug("列式缓存写入完成 %s", key[:12])
    except Exception as exc:
        LOG.debug("缓存写入失败: %s", exc)
        if tmp is not None:
            shutil.rmtree(tmp, ignore_errors=True)
        if backup is not None and not _entry_dir(key).exists():
            try:
                os.replace(backup, _entry_dir(key))
            except Exception:
                pass
        elif backup is not None:
            shutil.rmtree(backup, ignore_errors=True)
