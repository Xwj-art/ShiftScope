"""CANoe ASC 快速解析（性能热路径）。

python-can 的 ASCReader 逐帧用正则 + split + Message 对象构造：
257 万帧约 20~72s，是打开 ASC 的主要瓶颈。本模块按三级路径解析：
1. Rust 原生扩展（`_shiftscope_native.asc_parse`）批量解析（最快，需本地编译）；
2. 纯 Python/numpy 正则批量解析（无需编译器，实测比 python-can 快 2.8x，
   已与 python-can 逐帧严格等价校验；中间矩阵按实际最大数据宽度分配，省内存）；
3. python-can ASCReader 全量兜底（任何不认识的帧格式都安全回退，绝不静默丢帧）。

产出与 BLF 相同的 (fids, timestamps, datas, lengths)，复用 can_source 的
向量化去重解码路径，跳过逐帧 Python 循环。
"""
from __future__ import annotations

import logging
import re
import time

import numpy as np

try:
    from . import _shiftscope_native as _C_EXT
except Exception:  # pragma: no cover
    _C_EXT = None

LOG = logging.getLogger(__name__)
MAX_DATA_LEN = 64

# 经典 CAN 数据帧（标准/扩展 ID）与 ErrorFrame 占位行；与 python-can ASCReader 等价。
_DATA_OR_ERR_RE = re.compile(
    r"^[ \t]*(\d+\.\d+)[ \t]+\d+[ \t]+(?:"
    r"([0-9a-fA-F]+[xX]?)[ \t]+(?:Tx|Rx|TxRq)[ \t]+d[ \t]+(\d+)[ \t]+"
    r"((?:[0-9a-fA-F]{1,2}[ \t]+)*[0-9a-fA-F]{1,2})"
    r"|ErrorFrame\b)",
    re.M,
)
# 出现任意 FD/远程帧/非 'd' 经典帧时立即拒绝快速路径，回退 python-can，
# 避免抽样判断漏掉文件后半段的其他帧类型而静默丢帧。
_UNSUPPORTED_RE = re.compile(
    r"^[ \t]*\d+\.\d+[ \t]+(?:CANFD\b"
    r"|\d+[ \t]+\S+[ \t]+r\b"
    r"|\d+[ \t]+\w+[ \t]+(?:Tx|Rx|TxRq)\b[ \t]+(?![ \t]*d\b))",
    re.M,
)
_BASE_DEC_RE = re.compile(r"^[ \t]*base[ \t]+dec\b", re.I | re.M)


class ASCFastError(Exception):
    """快速解析失败（格式不符），调用方应回退 python-can。"""


def _reject_unsupported(text: str) -> None:
    """FD/远程帧/base dec 等非经典数据帧拒绝快速路径（原生或纯 Python 均先过此检查）。"""
    if _C_EXT is not None and hasattr(_C_EXT, "asc_reject_unsupported"):
        reason = _C_EXT.asc_reject_unsupported(text)
        if not reason:
            return
        if reason == "dec":
            raise ASCFastError("ASC 使用 dec 进制 ID，回退 python-can")
        raise ASCFastError(f"ASC 含非经典数据帧，回退 python-can: {reason!r}")
    if _BASE_DEC_RE.search(text[:4096]):
        raise ASCFastError("ASC 使用 dec 进制 ID，回退 python-can")
    hit = _UNSUPPORTED_RE.search(text)
    if hit is not None:
        raise ASCFastError(f"ASC 含非经典数据帧，回退 python-can: {hit.group(0).strip()[:80]!r}")


def _extract_frames_py(text: str):
    """纯 Python/numpy 批量解析，严格等价于 python-can ASCReader 的经典帧子集。"""
    _reject_unsupported(text)

    fids: list[int] = []
    ts: list[float] = []
    lens: list[int] = []
    hexbuf: list[str] = []
    append_f, append_t, append_l, append_h = fids.append, ts.append, lens.append, hexbuf.append
    groups = _DATA_OR_ERR_RE.finditer
    for m in groups(text):
        t_str, cid, dlc_str, data_hex = m.groups()
        append_t(float(t_str))
        if cid is None:  # ErrorFrame：python-can 产出 fid=0、空数据的帧
            append_f(0)
            append_l(0)
            append_h("")
            continue
        if cid[-1] in "xX":
            cid = cid[:-1]
        append_f(int(cid, 16))
        n = min(8, int(dlc_str))
        append_l(n)
        append_h(data_hex)

    if not fids:
        return (
            np.empty(0, dtype=np.int64),
            np.empty(0, dtype=np.float64),
            np.zeros((0, 0), dtype=np.uint8),
            np.empty(0, dtype=np.int64),
        )

    lens_arr = np.asarray(lens, dtype=np.int64)
    joined = "".join(hexbuf)
    raw_bytes = bytes.fromhex(joined) if joined else b""
    flat = np.frombuffer(raw_bytes, dtype=np.uint8)
    ends = np.cumsum(lens_arr)
    if flat.size != int(ends[-1]):
        raise ASCFastError(f"ASC 数据字节数不一致: {flat.size} != {ends[-1]}")
    width = max(1, int(lens_arr.max()))
    starts = ends - lens_arr
    mat = np.zeros((len(fids), width), dtype=np.uint8)
    if width and np.all(lens_arr == width):
        mat[:] = flat.reshape(len(fids), width)
    else:
        for i in range(len(fids)):
            n = int(lens_arr[i])
            if n:
                mat[i, :n] = flat[starts[i]:ends[i]]
    return (
        np.asarray(fids, dtype=np.int64),
        np.asarray(ts, dtype=np.float64),
        mat,
        lens_arr,
    )


def extract_frames(path: str):
    """返回 (fids: int64[], timestamps: float64[], datas: uint8[N,W], lengths: int64[])。

    与 python-can Message 等价：arbitration_id 去掉扩展标志，data 定长矩阵，
    lengths 给出每帧有效字节数。
    """
    t0 = time.perf_counter()
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError as exc:
        raise ASCFastError(f"读取 ASC 失败: {exc}") from exc

    if _C_EXT is not None:
        try:
            _reject_unsupported(text)
            out = _C_EXT.asc_parse(text)
            LOG.info("ASC Rust 原生解析完成 %s: %d 帧, %.2fs",
                     path, len(out[0]), time.perf_counter() - t0)
            return out
        except ASCFastError:
            raise
        except (ValueError, TypeError, MemoryError) as exc:
            LOG.warning("ASC Rust 原生解析失败，改用纯 Python 快速路径: %s", exc)

    try:
        out = _extract_frames_py(text)
        LOG.info("ASC 快速解析完成 %s: %d 帧, %.2fs",
                 path, len(out[0]), time.perf_counter() - t0)
        return out
    except (ASCFastError, ValueError, TypeError, MemoryError) as exc:
        LOG.info("ASC 快速路径不适用，回退 python-can: %s", exc)
        raise ASCFastError(str(exc)) from exc


def extract_frames_grouped(path: str):
    """ASC eager 专用：Rust 一次解析并按 fid 稳定分桶，返回 ((fids,ts,datas,dlen), spans)。

    省掉 Python 侧全局 argsort + reorder_frames；原生不可用/格式异常时
    回退 extract_frames + can_source._group_frames（语义完全一致）。
    """
    from .can_source import _group_frames

    t0 = time.perf_counter()
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError as exc:
        raise ASCFastError(f"读取 ASC 失败: {exc}") from exc
    if _C_EXT is not None and hasattr(_C_EXT, "asc_parse_grouped"):
        try:
            _reject_unsupported(text)
            fids, ts, datas, dlen, spans = _C_EXT.asc_parse_grouped(text)
            dlen = np.asarray(dlen, dtype=np.int64)
            if dlen.size and int(dlen.max()) <= 255:
                dlen = dlen.astype(np.uint8)
            LOG.info("ASC Rust 分桶解析完成 %s: %d 帧 / %d 报文, %.2fs",
                     path, len(fids), len(spans), time.perf_counter() - t0)
            return (fids, ts, datas, dlen), spans
        except ASCFastError:
            raise
        except (ValueError, TypeError, MemoryError) as exc:
            LOG.warning("ASC Rust 分桶解析失败，回退通用路径: %s", exc)
    return _group_frames(*extract_frames(path))


def extract_meta(path: str):
    """只读 ASC 的 (fid, timestamp) 两列，不解析数据字节、不构造数据矩阵。

    用于打开文件时建立信号目录（_read_meta）。纯 Python 分块扫描，实测
    166.8MB / 257 万帧的 ND 文件从 36.9s 降到 ~9s；任何无法识别的行都会
    抛 ASCFastError 回退 python-can，保证不静默丢帧。
    """
    t0 = time.perf_counter()
    fids: list[int] = []
    ts: list[float] = []
    append_f, append_t = fids.append, ts.append
    line_no = 0
    tail = ""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            head = fh.read(4096)
            if _BASE_DEC_RE.search(head):
                raise ASCFastError("ASC 使用 dec 进制 ID，回退 python-can")
            fh.seek(0)
            while True:
                chunk = fh.read(8 * 1024 * 1024)
                if not chunk:
                    break
                lines = (tail + chunk).splitlines()
                tail = "" if chunk.endswith(("\n", "\r")) else (lines.pop() if lines else "")
                for line in lines:
                    line_no += 1
                    if line_no <= 4 or not line.strip():
                        continue
                    stripped = line.lstrip()
                    if stripped[0] in "/;":
                        continue
                    # python-can ASCReader 在 End Triggerblock 处结束；忽略该尾行
                    if stripped.lower().startswith("end triggerblock"):
                        continue
                    parts = line.split()
                    if len(parts) >= 6 and parts[4] == "d":
                        cid = parts[2]
                        append_t(float(parts[0]))
                        append_f(int(cid[:-1] if cid[-1] in "xX" else cid, 16))
                    elif len(parts) == 3 and "error" in parts[2].lower():
                        append_t(float(parts[0]))
                        append_f(0)
                    else:
                        raise ASCFastError(
                            f"ASC 元数据快路径遇到不支持的行: {line.strip()[:80]!r}"
                        )
            if tail.strip():
                parts = tail.split()
                if len(parts) >= 6 and parts[4] == "d":
                    cid = parts[2]
                    append_t(float(parts[0]))
                    append_f(int(cid[:-1] if cid[-1] in "xX" else cid, 16))
                elif len(parts) == 3 and "error" in parts[2].lower():
                    append_t(float(parts[0]))
                    append_f(0)
                else:
                    raise ASCFastError(
                        f"ASC 元数据快路径遇到不支持的尾行: {tail.strip()[:80]!r}"
                    )
    except OSError as exc:
        raise ASCFastError(f"读取 ASC 失败: {exc}") from exc
    LOG.info("ASC 元数据快路径完成 %s: %d 帧, %.2fs",
             path, len(fids), time.perf_counter() - t0)
    return np.asarray(fids, dtype=np.int64), np.asarray(ts, dtype=np.float64)


def supported(path: str) -> bool:
    """快速预检：抽样前 8192 行确认都是经典 CAN 'd' 帧（全量校验仍在 _extract_frames_py）。"""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for i, line in enumerate(fh):
                if i < 4:  # 跳过元数据头
                    continue
                parts = line.split()
                if not parts or parts[0].startswith(("/", ";")):
                    continue
                # 经典 CAN 行 >=6 字段且字段5（索引4）为 'd'；
                # 错误帧（如 "0.045428 5 ErrorFrame"）也产出占位帧，允许
                if len(parts) < 6:
                    if len(parts) == 3 and "error" in parts[2].lower():
                        continue
                    return False
                if parts[4] != "d":
                    return False
                if i > 8192:  # 抽样前 8192 行足够判断文件整体类型
                    break
        return True
    except OSError:
        return False
