"""ingest.frame_index —— BLF/ASC 轻量帧索引（扫描一次，之后按报文只读该报文的帧）。

索引内容：
- 按报文 ID 分组：该报文每帧在文件里的位置（ASC=行字节偏移；BLF=容器号+容器内字节偏移）；
- 每组只存条数 / 时间范围，供目录统计与按需读取使用；
- 不存载荷字节，也不存每帧完整时间（时间随帧读取时从文件帧头/行内取出）。

磁盘缓存落 frame_disk_cache 的 kind="index"（按文件签名失效 + LRU 预算）；
原生扩展不可用、格式不支持或解析异常时返回 None，调用方回退到整文件读帧路径。
"""
from __future__ import annotations

import logging
import os
import re
import time

import numpy as np

from . import frame_disk_cache as fdc

LOG = logging.getLogger(__name__)

_INDEX_VERSION = 1
_ASC_BASE_DEC_RE = re.compile(r"^[ \t]*base[ \t]+dec\b", re.I | re.M)

_BLF_KEYS = ("s_fid", "s_start", "s_count", "s_tmin", "s_tmax",
             "f_cont", "f_inner", "c_off", "c_len", "c_method")
_ASC_KEYS = ("s_fid", "s_start", "s_count", "s_tmin", "s_tmax", "f_pos")


class FrameIndex:
    """按报文 ID 分组的帧位置索引（数组只读，可 memmap 式按需切片）。"""

    __slots__ = (
        "fmt", "s_fid", "s_start", "s_count", "s_tmin", "s_tmax",
        "f_cont", "f_inner", "c_off", "c_len", "c_method", "f_pos",
        "_spans", "n_frames",
    )

    def __init__(self, fmt: str, arrays: dict) -> None:
        self.fmt = fmt
        for name in _BLF_KEYS if fmt == "blf" else _ASC_KEYS:
            setattr(self, name, arrays[name])
        for name in ("f_cont", "f_inner", "c_off", "c_len", "c_method", "f_pos"):
            if not hasattr(self, name):
                setattr(self, name, None)
        self.n_frames = int(self.f_pos.size) if fmt == "asc" else int(self.f_cont.size)
        self._spans = {
            int(f): (int(st), int(cnt), float(lo), float(hi))
            for f, st, cnt, lo, hi in zip(
                self.s_fid.tolist(), self.s_start.tolist(), self.s_count.tolist(),
                self.s_tmin.tolist(), self.s_tmax.tolist(),
            )
        }

    def span(self, fid: int):
        """(start, count, t_min, t_max)，该报文不在文件中返回 None。"""
        return self._spans.get(int(fid))

    def stats(self) -> dict[int, tuple[int, float, float]]:
        """目录统计：fid → (count, t_min, t_max)，与 _scan_meta_stats 同构。"""
        return {
            fid: (cnt, lo, hi)
            for fid, (_st, cnt, lo, hi) in self._spans.items()
        }

    def asc_offsets(self, fid: int) -> np.ndarray | None:
        sp = self._spans.get(int(fid))
        if sp is None or sp[1] <= 0:
            return None
        return self.f_pos[sp[0]:sp[0] + sp[1]]

    def blf_positions(self, fid: int):
        sp = self._spans.get(int(fid))
        if sp is None or sp[1] <= 0:
            return None
        s, c = sp[0], sp[1]
        return self.f_cont[s:s + c], self.f_inner[s:s + c]

    @property
    def nbytes(self) -> int:
        total = 0
        for name in _BLF_KEYS if self.fmt == "blf" else _ASC_KEYS:
            arr = getattr(self, name)
            if arr is not None:
                total += int(arr.nbytes)
        return total

    def to_arrays(self) -> dict:
        keys = _BLF_KEYS if self.fmt == "blf" else _ASC_KEYS
        out = {name: np.ascontiguousarray(getattr(self, name)) for name in keys}
        out["v"] = np.asarray([_INDEX_VERSION], dtype=np.int64)
        return out


def _native():
    try:
        from . import _shiftscope_native as nat
    except Exception:  # pragma: no cover - 取决于本地是否编译
        return None
    return nat


def _asc_head_supported(path: str) -> bool:
    """ASC 能否走索引快路径：base dec 拒绝，其余交给 asc_fast.supported 抽样校验。"""
    try:
        with open(path, "rb") as fh:
            head = fh.read(4096).decode("utf-8", errors="replace")
        if _ASC_BASE_DEC_RE.search(head):
            return False
        from . import asc_fast

        return bool(asc_fast.supported(path))
    except Exception:
        return False


def build_index(path: str, fmt: str) -> FrameIndex | None:
    """扫描文件一次构建索引；原生扩展缺失/格式不支持/异常时返回 None（调用方回退）。"""
    nat = _native()
    if nat is None:
        return None
    t0 = time.perf_counter()
    try:
        if fmt == "blf":
            if not hasattr(nat, "blf_index_file"):
                return None
            vals = nat.blf_index_file(path)
            keys = _BLF_KEYS
        elif fmt == "asc":
            if not hasattr(nat, "asc_index_file") or not _asc_head_supported(path):
                return None
            vals = nat.asc_index_file(path)
            keys = _ASC_KEYS
        else:
            return None
        arrays = {k: np.ascontiguousarray(v) for k, v in zip(keys, vals)}
    except Exception as exc:  # 解析不了就走整文件读帧回退，保证功能不丢
        LOG.info("帧索引构建失败（回退整文件读取）: %s [%s] %s", path, fmt, exc)
        return None
    idx = FrameIndex(fmt, arrays)
    LOG.info("帧索引构建: %s [%s] | %d 帧 / %d 个报文 | %.2fs | %.1fMB",
             os.path.basename(path), fmt, idx.n_frames, len(idx._spans),
             time.perf_counter() - t0, idx.nbytes / 1e6)
    return idx


def load_or_build(path: str, fmt: str) -> FrameIndex | None:
    """先查磁盘索引缓存，未命中再扫描构建并回写。"""
    abspath = os.path.abspath(path)
    key = fdc.make_key(abspath, fmt, "index")
    hit = fdc.load(key, "index")
    if isinstance(hit, dict):
        try:
            need = _BLF_KEYS if fmt == "blf" else _ASC_KEYS
            ver = int(hit["v"][0]) if "v" in hit else 0
            if ver == _INDEX_VERSION and all(k in hit for k in need):
                return FrameIndex(fmt, hit)
        except Exception as exc:
            LOG.debug("索引缓存损坏，忽略: %s", exc)
    idx = build_index(abspath, fmt)
    if idx is not None:
        fdc.save(key, "index", idx.to_arrays())
    return idx
