"""shiftscope.ingest —— 数据接入层公开入口（契约 §4 / §8）。

只依赖 core 中定义的类型；按文件头签名识别格式后分发到各数据源插件。
第三方库（asammdf / python-can / cantools）在对应格式命中时才惰性 import。
"""

from __future__ import annotations

from ..core.errors import ConfigError, ShiftScopeError
from ..core.models import DataBundle
from ..core.protocols import ProgressCB
from .sniff import sniff_format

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

    对 eager 格式（BLF/ASC/CSV/ASCI）启用磁盘缓存：同一文件+DBC 未变化时
    直接反序列化上次结果，避免重复解析大文件（数量级提速）。
    """
    fmt = sniff_format(path)
    # MDF 惰性加载含闭包不可 pickle，不缓存
    cacheable = fmt in ("blf", "asc", "csv", "asci")
    key = None
    if cacheable:
        from .cache import cache_key, get_cached, put_cached

        key = cache_key(path, fmt, dbc_paths)
        hit = get_cached(key)
        if hit is not None:
            return hit

    if fmt == "mf4":
        from .mdf_source import open_mdf

        return open_mdf(path)
    if fmt in ("blf", "asc"):
        from .can_source import open_can

        bundle = open_can(path, fmt, dbc_paths)
    else:
        from .text_source import open_text

        bundle = open_text(path, fmt)

    if cacheable:
        put_cached(key, bundle)
    return bundle


def _init_worker(shared_dbc) -> None:
    """进程池 initializer：注入主进程预解析的 DBC（每个子进程仅一次）。

    cantools Message 对象可 pickle；避免每个子进程重复 import cantools
    （~0.66s）与重复解析同一 DBC。
    """
    from .can_source import set_shared_dbc_messages

    set_shared_dbc_messages(shared_dbc)


def _load_one(path: str, dbc_paths: list[str] | None):
    """子进程入口：打开单文件，返回 recordings（可 pickle）。"""
    bundle = open_any(path, dbc_paths=dbc_paths)
    return bundle.recordings


def open_many(
    paths: list[str],
    *,
    dbc_paths: list[str] | None = None,
    progress: ProgressCB | None = None,
) -> DataBundle:
    """打开多个数据文件；一个文件 = 一个 Recording，不跨文件拼接。

    一次加载会话中 DBC 只解析一次：主进程预解析后注入各子进程，
    避免「每个数据文件都重新 import cantools + 解析同一 DBC」的浪费
    （实测单次 import 0.66s，多文件放大 N 倍）。

    多文件（≥3 且总量足够大）用进程池并行解析：BLF/ASC 解析是 CPU 密集
    + GIL 受限；小文件/少文件进程池开销大于收益，走串行。
    """
    if not paths:
        raise ConfigError("open_many 需要至少一个文件路径")
    total = len(paths)

    # 一次加载会话只解析一次 DBC（跨文件、跨进程共享）
    shared_dbc = None
    if dbc_paths:
        from .can_source import prime_dbc_cache

        shared_dbc = prime_dbc_cache(dbc_paths)

    if total == 1:
        if progress is not None:
            progress("加载 1/1", 0.0)
        recs = list(open_any(paths[0], dbc_paths=dbc_paths).recordings)
        if progress is not None:
            progress("加载 1/1", 1.0)
        return DataBundle(recs)

    import os
    from concurrent.futures import ProcessPoolExecutor, as_completed

    # 进程池有固定启动开销（子进程重新 import + DBC 解析）。小文件/少文件
    # 场景串行更快，只有总数据量足够大时才并行。
    total_size = 0
    for p in paths:
        try:
            total_size += os.path.getsize(p)
        except OSError:
            pass
    if total < 3 or total_size < 6 * 1024 * 1024:
        if shared_dbc is not None:
            from .can_source import set_shared_dbc_messages

            set_shared_dbc_messages(shared_dbc)
        recordings = []
        for i, path in enumerate(paths):
            recordings.extend(open_any(path, dbc_paths=dbc_paths).recordings)
            if progress is not None:
                progress(f"加载 {i + 1}/{total}", (i + 1) / total)
        return DataBundle(recordings)

    workers = max(1, min(total, (os.cpu_count() or 2) - 1))
    recordings: list = []
    done = 0
    if progress is not None:
        progress(f"并行加载 {total} 个文件（{workers} 进程）", 0.0)
    try:
        with ProcessPoolExecutor(
            max_workers=workers,
            initializer=_init_worker,
            initargs=(shared_dbc,),
        ) as pool:
            futures = {pool.submit(_load_one, p, dbc_paths): p for p in paths}
            for fut in as_completed(futures):
                path = futures[fut]
                try:
                    recs = fut.result()
                except Exception as exc:
                    raise ShiftScopeError(f"并行加载文件失败 {path}: {exc}") from exc
                recordings.extend(recs)
                done += 1
                if progress is not None:
                    progress(f"已加载 {done}/{total}", done / total)
    except ShiftScopeError:
        raise
    except Exception as exc:
        # 进程池不可用（如受限环境）→ 回退串行
        if shared_dbc is not None:
            from .can_source import set_shared_dbc_messages

            set_shared_dbc_messages(shared_dbc)
        recordings = []
        for i, path in enumerate(paths):
            recordings.extend(open_any(path, dbc_paths=dbc_paths).recordings)
            if progress is not None:
                progress(f"加载 {i + 1}/{total}", (i + 1) / total)
    # 按输入顺序排列，保证输出可复现
    order = {p: i for i, p in enumerate(paths)}
    recordings.sort(key=lambda r: order.get(r.file, len(paths)))
    return DataBundle(recordings)


__all__ = ["open_any", "open_many", "supported_extensions", "sniff_format"]
