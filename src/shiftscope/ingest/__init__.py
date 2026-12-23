"""shiftscope.ingest —— 数据接入层公开入口（契约 §4 / §8）。

只依赖 core 中定义的类型；按文件头签名识别格式后分发到各数据源插件。
第三方库（asammdf / python-can / cantools）在对应格式命中时才惰性 import。
"""

from __future__ import annotations

from ..core.errors import ConfigError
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

    BLF/ASC/MDF 都是惰性数据源（打开只读帧或目录，信号值按需解码），Recording
    含 loader 不写磁盘缓存；CSV/ASCI 仍为 eager 解析，启用磁盘缓存避免重复解析。
    """
    fmt = sniff_format(path)
    cacheable = fmt in ("csv", "asci")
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


def open_many(
    paths: list[str],
    *,
    dbc_paths: list[str] | None = None,
    progress: ProgressCB | None = None,
) -> DataBundle:
    """打开多个数据文件；一个文件 = 一个 Recording，不跨文件拼接。

    逐文件顺序打开：BLF/ASC/MDF 已是惰性数据源（打开只读帧/目录、不解码信号），
    单文件很快，且顺序加载避免把大帧数组跨进程 pickle 回传（实测比进程池更快）。
    DBC 在进程内只解析一次（_load_dbc_messages 带缓存）。
    """
    if not paths:
        raise ConfigError("open_many 需要至少一个文件路径")
    total = len(paths)
    recordings: list = []
    for i, path in enumerate(paths):
        if progress is not None:
            progress(f"加载 {i + 1}/{total}", i / total)
        recordings.extend(open_any(path, dbc_paths=dbc_paths).recordings)
        if progress is not None:
            progress(f"加载 {i + 1}/{total}", (i + 1) / total)
    return DataBundle(recordings)


__all__ = ["open_any", "open_many", "supported_extensions", "sniff_format"]
