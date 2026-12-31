"""shiftscope.ingest —— 数据接入层公开入口（契约 §4 / §8）。

只依赖 core 中定义的类型；按文件头签名识别格式后分发到各数据源实现。
第三方库（asammdf / python-can / cantools）在对应格式命中时才惰性 import。
"""

from __future__ import annotations

import logging
import os
import threading
import time

from ..core.errors import ConfigError
from ..core.models import DataBundle
from ..core.protocols import ProgressCB
from .sniff import sniff_format

LOG = logging.getLogger(__name__)

# 契约 §4 支持的五种格式（识别按文件头，不看扩展名）
_FORMATS = ("mf4", "blf", "asc", "asci", "csv")


def supported_extensions() -> list[str]:
    """供 UI 文件对话框过滤的扩展名清单。

    MF4/MDF3 在测量设备里常见 .mdf / .dat 扩展名（识别仍按文件头），
    一并列出，避免用户在文件对话框里选不中 .dat。
    """
    return [f".{fmt}" for fmt in _FORMATS] + [".mdf", ".dat"]


def open_any(path: str, *, dbc_paths: list[str] | None = None) -> DataBundle:
    """按文件头签名识别并打开单个数据文件。

    BLF/ASC/MDF 都是惰性数据源（打开只读帧或目录，信号值按需解码），Recording
    含 loader 不写磁盘缓存；CSV/ASCI 仍为 eager 解析，启用磁盘缓存避免重复解析。
    """
    t0 = time.perf_counter()
    LOG.debug("open_any: %s（DBC: %s）", path, dbc_paths)
    try:
        fmt = sniff_format(path)
    except Exception:
        LOG.exception("格式识别失败: %s", path)
        raise
    cacheable = fmt in ("csv", "asci")
    key = None
    if cacheable:
        from .cache import cache_key, get_cached, put_cached

        key = cache_key(path, fmt, dbc_paths)
        hit = get_cached(key)
        if hit is not None:
            LOG.info("打开 %s (%s) 命中缓存: %.2fs",
                     os.path.basename(path), fmt, time.perf_counter() - t0)
            return hit

    if fmt == "mf4":
        from .mdf_source import open_mdf

        bundle = open_mdf(path)
    elif fmt in ("blf", "asc"):
        from .can_source import open_can

        bundle = open_can(path, fmt, dbc_paths)
    else:
        from .text_source import open_text

        bundle = open_text(path, fmt)

    if cacheable:
        put_cached(key, bundle)
    LOG.info("打开 %s (%s): %d 信号, %.2fs",
             os.path.basename(path), fmt,
             sum(len(r.catalog) for r in bundle.recordings), time.perf_counter() - t0)
    return bundle


def eager_cache_bundle(
    bundle: DataBundle,
    *,
    progress: ProgressCB | None = None,
    frac0: float = 0.0,
    frac1: float = 1.0,
    only: set[str] | None = None,
) -> None:
    """打开后立即把每个文件的全部信号解码进 Recording 内存缓存（不再按需懒加载）。

    之后曲线、出现值、分析、导出对任何信号的访问都直接命中 `Recording._cache`，
    不会再触发读帧/解码。全部信号解完后释放该文件的帧数组（只是解码中间产物）。
    """
    recs = list(bundle.recordings)
    name_lists = [
        [m.name for m in r.catalog] if only is None else [m.name for m in r.catalog if m.name in only]
        for r in recs
    ]
    total_sigs = sum(len(ns) for ns in name_lists)
    if total_sigs <= 0:
        return
    done = 0
    t_all = time.perf_counter()
    for i, rec in enumerate(recs):
        names = name_lists[i]
        n = len(names)
        t_file = time.perf_counter()
        failed = 0
        for k, name in enumerate(names):
            if progress is not None and (k % 16 == 0 or k == n - 1):
                frac = frac0 + (frac1 - frac0) * ((done + k + 1) / total_sigs)
                progress(
                    f"读取并缓存信号 {i + 1}/{len(recs)}："
                    f"{os.path.basename(rec.file)} {k + 1}/{n}",
                    frac,
                )
            try:
                rec.get(name)
            except Exception as exc:  # 单个信号异常不拖垮整批加载
                failed += 1
                LOG.warning("预读信号失败: %s | %s | %s", name, rec.file, exc)
        done += n
        # 全部信号已缓存：释放帧数组，避免帧缓存白占内存（需要时可由磁盘缓存快速重读）
        loader = getattr(rec, "_loader", None)
        if loader is not None and hasattr(loader, "_release_frames"):
            try:
                from .can_source import _frame_cache_release

                _frame_cache_release(loader)
            except Exception:
                LOG.debug("释放帧数组失败: %s", rec.file, exc_info=True)
        LOG.info(
            "预读缓存: %s | %d/%d 信号 | %.2fs",
            rec.file, n - failed, n, time.perf_counter() - t_file,
        )
    LOG.info(
        "全部信号预读缓存完成: %d 个文件, %d 个信号, 耗时 %.2fs",
        len(recs), total_sigs, time.perf_counter() - t_all,
    )


def _load_workers() -> int:
    """文件级并行度：默认随 CPU 减半且不超过 3，避免多文件同时驻留帧数组。"""
    try:
        v = int(os.environ.get("SHIFTSCOPE_LOAD_WORKERS", "0"))
        if v > 0:
            return min(8, v)
    except (TypeError, ValueError):
        pass
    return min(3, max(1, (os.cpu_count() or 2) // 2))


class _MonotonicProgress:
    """并行加载时串行化进度回调并保证进度条不回退。"""

    def __init__(self, cb: ProgressCB | None) -> None:
        self._cb = cb
        self._lock = threading.Lock()
        self._last = 0.0

    def __call__(self, stage: str, frac: float) -> None:
        if self._cb is None:
            return
        with self._lock:
            self._last = max(self._last, min(1.0, float(frac)))
            self._cb(stage, self._last)


def _open_eager_one(
    i: int, path: str, total: int, fmt: str,
    dbc_paths: list[str] | None, warm: set[str], progress: ProgressCB | None,
    open_span: float,
) -> list:
    """单文件 eager 加载（BLF/ASC 单遍 + memmap；MF4 按需预热）。供串行/并行共用。"""
    ts = time.perf_counter()
    frac0 = open_span + (1.0 - open_span) * (i / total)
    frac1 = open_span + (1.0 - open_span) * ((i + 1) / total)
    if fmt in ("blf", "asc"):
        from . import signal_store as ss
        from .can_source import open_can_eager

        key = ss.make_key(path, fmt, dbc_paths)
        store = ss.load(key, path, fmt, dbc_paths)
        if store is not None:
            recs = [store.to_recording()]
            if progress is not None:
                progress(f"读取信号缓存 {i + 1}/{total}：{os.path.basename(path)}", frac1)
            LOG.info("open_many [%d/%d] %s (%s) memmap 缓存命中 %.2fs → %d 条 Recording",
                     i + 1, total, path, fmt, time.perf_counter() - ts, len(recs))
        else:
            recs = open_can_eager(path, fmt, dbc_paths).recordings
            eager_cache_bundle(
                DataBundle(recs), progress=progress, frac0=frac0, frac1=frac1,
            )
            for rec in recs:
                ss.materialize(key, rec, dbc_paths=dbc_paths)
            LOG.info("open_many [%d/%d] %s (%s) 单遍解析+memmap %.2fs → %d 条 Recording",
                     i + 1, total, path, fmt, time.perf_counter() - ts, len(recs))
        return recs
    if fmt == "mf4":
        recs = open_any(path).recordings
        if warm:
            eager_cache_bundle(DataBundle(recs), only=warm)
        LOG.info("open_many [%d/%d] %s (mf4) 按需加载 %.2fs → %d 条 Recording（预热 %d 通道）",
                 i + 1, total, path, time.perf_counter() - ts, len(recs), len(warm))
        return recs
    if progress is not None:
        progress(f"打开文件 {i + 1}/{total}", frac0)
    recs = open_any(path, dbc_paths=dbc_paths).recordings
    if progress is not None:
        progress(f"打开文件 {i + 1}/{total}", frac1)
    LOG.info("open_many [%d/%d] %s (%s) %.2fs → %d 条 Recording",
             i + 1, total, path, fmt, time.perf_counter() - ts, len(recs))
    return recs


def _attach_column_cache(bundle: DataBundle) -> DataBundle:
    """懒加载结果套上按 (文件, 信号) 粒度的磁盘列缓存（只缓存真正取过的信号）。"""
    try:
        from .column_cache import attach_to_bundle

        attach_to_bundle(bundle)
    except Exception:
        LOG.debug("挂载信号列缓存失败（忽略）", exc_info=True)
    return bundle


def _open_catalog_one(
    i: int, path: str, total: int, fmt: str,
    dbc_paths: list[str] | None, progress: ProgressCB | None,
) -> list:
    """单文件目录模式加载：只扫描元数据/建索引，不解码任何信号。"""
    ts = time.perf_counter()
    if progress is not None:
        progress(f"扫描文件建立目录 {i + 1}/{total}：{os.path.basename(path)}",
                 i / max(1, total))
    recs = open_any(path, dbc_paths=dbc_paths).recordings
    if progress is not None:
        progress(f"扫描文件建立目录 {i + 1}/{total}：{os.path.basename(path)}",
                 (i + 1) / max(1, total))
    LOG.info("open_many [%d/%d] %s (%s) 目录模式 %.2fs → %d 条 Recording",
             i + 1, total, path, fmt, time.perf_counter() - ts, len(recs))
    return recs


def open_many(
    paths: list[str],
    *,
    dbc_paths: list[str] | None = None,
    progress: ProgressCB | None = None,
    eager: bool = False,
    warm_signals: set[str] | list[str] | None = None,
) -> DataBundle:
    """打开多个数据文件；一个文件 = 一个 Recording，不跨文件拼接。

    默认目录模式（`eager=False`）：只扫描每个文件建立信号目录（BLF/ASC 一次
    扫描同时产出轻量帧索引并落盘缓存），不解码任何信号；出现值、分析、曲线
    真正需要某个信号时再按索引只读取该报文的帧并解码，解码结果按 (文件, 信号)
    落列缓存。多个文件由有界线程池并行扫描，结果严格按输入顺序拼接。

    `eager=True` 仅保留给需要“一次性解出全部信号”的工具/测试：加载阶段把全部
    信号解码进内存缓存并写 memmap（旧行为，体积大，不作为应用路径）。
    """
    if not paths:
        raise ConfigError("open_many 需要至少一个文件路径")
    total = len(paths)
    t0 = time.perf_counter()
    warm = set(warm_signals or ())
    LOG.info("open_many: 共 %d 个文件，模式=%s，DBC=%s，MF4 预热通道=%d",
             total, "eager(全量解码)" if eager else "目录扫描",
             dbc_paths, len(warm))

    if total == 1:
        path = paths[0]
        ts = time.perf_counter()
        fmt = sniff_format(path)
        if eager:
            recs = _open_eager_one(0, path, 1, fmt, dbc_paths, warm, progress, 0.2)
        else:
            recs = _open_catalog_one(0, path, 1, fmt, dbc_paths, progress)
        bundle = DataBundle(recs)
        if not eager:
            _attach_column_cache(bundle)
        LOG.info("加载 1 个文件完成: %.2fs（%s %s）", time.perf_counter() - ts,
                 fmt, "全量解码" if eager else "目录扫描")
        return bundle

    fmts = [sniff_format(path) for path in paths]
    cb = _MonotonicProgress(progress)
    from concurrent.futures import ThreadPoolExecutor

    workers = min(_load_workers(), total)
    recordings: list = []
    with ThreadPoolExecutor(max_workers=workers,
                            thread_name_prefix="shiftscope-ingest") as pool:
        if eager:
            futures = [
                pool.submit(_open_eager_one, i, path, total, fmts[i],
                            dbc_paths, warm, cb, 0.2)
                for i, path in enumerate(paths)
            ]
        else:
            futures = [
                pool.submit(_open_catalog_one, i, path, total, fmts[i],
                            dbc_paths, cb)
                for i, path in enumerate(paths)
            ]
        for fut in futures:  # 按提交顺序收集，保证 Recording 与输入文件一一对应
            recordings.extend(fut.result())
    bundle = DataBundle(recordings)
    if not eager:
        _attach_column_cache(bundle)
    LOG.info("加载 %d 个文件完成: %.2fs（%d 线程并行，%s）", total,
             time.perf_counter() - t0, workers,
             "全量解码+缓存" if eager else "只扫描建目录/索引")
    return bundle


__all__ = [
    "eager_cache_bundle", "open_any", "open_many", "supported_extensions", "sniff_format",
]
