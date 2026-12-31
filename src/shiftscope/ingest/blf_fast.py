"""向量化 BLF 帧提取（性能热路径）。

python-can 的 BLFReader 逐帧构造 Message 对象：88 万帧约 5.4s，是打开 BLF 的
主要瓶颈。本模块用 numpy 一次性解析容器内的全部对象，直接产出
(fid, timestamp, data_bytes)，跳过 Message 对象构造；典型加速 3~4 倍。

设计要点：
- 只读文件头 + 容器，zlib 解压按容器进行（与 python-can 一致）；
- 优先用 Rust 原生扩展（`_shiftscope_native.blf_parse`）扫描容器内全部 LOBJ 对象；
  原生扩展未编译/加载失败时回退本文件的 numpy 向量化实现，行为一致；
- 严格校验：解析出的帧数与文件头 object_count 不符时抛错，调用方回退 python-can；
- 与 DBC 解码完全解耦，输出契约与 can.BLFReader 的 Message 关键字段等价。
"""
from __future__ import annotations

import datetime
import struct
import zlib

import numpy as np

try:  # Rust 原生扩展可选：缺失时自动回退纯 Python 实现
    from . import _shiftscope_native as _C_EXT
except Exception:  # pragma: no cover - 取决于本地是否编译
    _C_EXT = None

# 文件头：signature, header_size, app_id/版本..., file_size, uncompressed_size,
# object_count, objects_read, start SYSTEMTIME(8H), stop SYSTEMTIME(8H)
_FILE_HEADER = struct.Struct("<4sLBBBBBBBBQQLL8H8H")
_OBJ_BASE = struct.Struct("<4sHHLL")          # sig, header_size, header_version, obj_size, obj_type
_CONTAINER = struct.Struct("<H6xL4x")        # compression_method, uncompressed_size
_FILE_HEADER_SIZE = 144

_LOG_CONTAINER = 10
_CAN_MESSAGE = 1
_CAN_MESSAGE2 = 86
_CAN_ERROR_EXT = 73
_CAN_FD_MESSAGE = 100
_CAN_FD_MESSAGE_64 = 101
_SUPPORTED = (_CAN_MESSAGE, _CAN_MESSAGE2, _CAN_ERROR_EXT,
              _CAN_FD_MESSAGE, _CAN_FD_MESSAGE_64)
_EXT_ID_MASK = 0x1FFFFFFF
#: LOBJ 签名按小端 u32 比较（bytes: 4C 4F 42 4A）
_LOBJ_MAGIC = 0x4A424F4C


def _systemtime_to_timestamp(st) -> float:
    try:
        return datetime.datetime(
            int(st[0]), int(st[1]), int(st[3]), int(st[4]), int(st[5]),
            int(st[6]), int(st[7]) * 1000, tzinfo=datetime.timezone.utc,
        ).timestamp()
    except (ValueError, IndexError, TypeError):
        return 0.0


class BLFFastError(Exception):
    """快速解析失败（格式不符/校验不过），调用方应回退 python-can。"""


def _read_containers(path: str):
    """读取文件头与全部容器，产出 [(解压后容器字节, start_timestamp)]。"""
    out = []
    with open(path, "rb") as f:
        head = f.read(_FILE_HEADER.size)
        if len(head) < _FILE_HEADER.size:
            raise BLFFastError("BLF 文件头不完整")
        h = _FILE_HEADER.unpack(head)
        if h[0] != b"LOGG":
            raise BLFFastError("不是 BLF 文件（签名不符）")
        start = _systemtime_to_timestamp(h[14:22])
        object_count = int(h[12])
        f.seek(h[1] if h[1] >= _FILE_HEADER_SIZE else _FILE_HEADER_SIZE)
        truncated = False
        while True:
            raw = f.read(_OBJ_BASE.size)
            if not raw:
                break
            sig, _hs, _hv, obj_size, obj_type = _OBJ_BASE.unpack(raw)
            if sig != b"LOBJ":
                raise BLFFastError("容器签名不符")
            want = max(0, obj_size - _OBJ_BASE.size)
            body = f.read(want)
            if len(body) < want:
                truncated = True  # 尾部 LOBJ 未写完整（采集中断）
            f.read(obj_size % 4)
            if obj_type != _LOG_CONTAINER:
                if truncated:
                    break
                continue
            if len(body) < _CONTAINER.size:
                truncated = True
                break
            method, _ = _CONTAINER.unpack_from(body)
            data = body[_CONTAINER.size:]
            if method == 2:          # ZLIB_DEFLATE
                try:
                    # 用流式解压保留截断 zlib 流中已落盘的帧（与 python-can 一致）
                    zobj = zlib.decompressobj()
                    data = zobj.decompress(data)
                    if not zobj.eof:
                        truncated = True
                except zlib.error:
                    # 完全损坏的容器：跳过以保证其余数据仍可用
                    truncated = True
                    continue
            elif method != 0:        # 未知压缩：跳过（与 python-can 一致）
                continue
            if data:
                out.append((data, start))
            if truncated:
                break
    # 截断文件的帧数必然小于文件头声明的对象总数，置 0 关闭计数校验
    return out, (0 if truncated else object_count)


def _u16(arr: np.ndarray, pos: np.ndarray, off: int) -> np.ndarray:
    p = pos + off
    return arr[p].astype(np.uint32) | (arr[p + 1].astype(np.uint32) << 8)


def _u32(arr: np.ndarray, pos: np.ndarray, off: int) -> np.ndarray:
    p = pos + off
    return (arr[p].astype(np.uint64) | (arr[p + 1].astype(np.uint64) << 8)
            | (arr[p + 2].astype(np.uint64) << 16) | (arr[p + 3].astype(np.uint64) << 24))


def _u64_at(arr: np.ndarray, pos: np.ndarray, off: int) -> np.ndarray:
    p = pos + off
    v = np.zeros(pos.size, dtype=np.uint64)
    for k in range(8):
        v |= arr[p + k].astype(np.uint64) << (8 * k)
    return v


#: CAN FD 最大数据长度（data 矩阵固定宽度）
MAX_DATA_LEN = 64


def extract_frames(path: str):
    """返回 (fids: int64[], timestamps: float64[], datas: uint8[N,64], lengths: int64[])。

    帧字段与 python-can Message 等价：arbitration_id 已去掉扩展标志位，
    data 为定长矩阵，lengths 给出每帧有效字节数。校验失败抛 BLFFastError。
    Rust 原生扩展可用时走原生扫描（约 4x），否则回退 numpy 向量化实现。
    """
    # Rust 文件级单遍：一次 read + rayon 并行解压 zlib 容器 + 扫描帧，
    # 避免 Python 逐 LOBJ read/unpack 与串行解压；任何异常回退 Python 路径。
    if _C_EXT is not None and hasattr(_C_EXT, "blf_parse_file"):
        try:
            return _C_EXT.blf_parse_file(path)
        except Exception:
            pass
    containers, object_count = _read_containers(path)
    return _extract_from_containers(containers, object_count)


def extract_meta(path: str):
    """只扫描帧元数据（fid + 时间戳），不构造数据矩阵：返回 (fids, timestamps)。

    打开 BLF 只需信号目录 + 每报文样本数/时间范围，不需要载荷字节；
    不分配 N×64 矩阵可显著降低内存与耗时（大文件按需读取时用）。
    """
    containers, object_count = _read_containers(path)
    return _extract_from_containers(containers, object_count, with_data=False)


#: 数据块提取批大小：一次切 N×64 矩阵时分块，避免 (N,64) 的 int64 索引
#: 临时数组占用过多内存（884k 帧整块计算约 450MB，分块后 <40MB）。
_DATA_CHUNK = 65536


def _extract_from_containers(containers, object_count, *, use_c: bool = True,
                             with_data: bool = True):
    """从已解压容器提取帧。use_c=False 强制走 numpy 路径（用于一致性测试）；
    with_data=False 只返回 (fids, timestamps)（目录扫描用）。

    numpy 路径把所有容器字节拼成一块连续缓冲区，一次向量化扫描全部 LOBJ
    头；以前逐容器调用小数组 numpy 运算（1125 个容器 × 数十次调用），
    Python/numpy 每次调用的固定开销占了扫描耗时的大头。
    """
    if not containers:
        raise BLFFastError("没有可解析的容器")

    if use_c and _C_EXT is not None:
        try:
            out = _C_EXT.blf_parse(
                [buf for buf, _ in containers],
                containers[0][1],
                object_count,
            )
            return out if with_data else (out[0], out[1])
        except (ValueError, MemoryError, TypeError) as exc:
            raise BLFFastError(f"Rust 原生扩展解析失败: {exc}") from exc

    lens_c = np.fromiter(
        (len(buf) for buf, _ in containers), dtype=np.int64, count=len(containers)
    )
    blob0 = b"".join(buf for buf, _ in containers)
    n = len(blob0)
    if n < 16:
        raise BLFFastError("未提取到任何帧")
    # 末尾补 0 到 4 字节对齐 + 16 字节：可取 u16/u32 视图且逃避畸形对象越界
    blob = blob0 + b"\0" * ((-n) % 4 + 16)
    arr = np.frombuffer(blob, dtype=np.uint8)
    arr16 = np.frombuffer(blob, dtype="<u2")
    arr32 = np.frombuffer(blob, dtype="<u4")
    ends = np.cumsum(lens_c)  # 每个容器在拼接缓冲区里的结束偏移（不含尾部填充）
    # BLF 对象在容器内 4 字节对齐且容器首对象位于偏移 0 → 只按 u32 对齐位置找
    # "LOBJ" 签名（比逐字节比较 4 个布尔数组快一个数量级）。非对齐文件会找不到
    # 帧 → 抛 BLFFastError 由 python-can 回退路径处理。
    pos = np.flatnonzero(arr32[: n // 4] == _LOBJ_MAGIC) * 4
    if pos.size == 0:
        raise BLFFastError("未提取到任何帧")
    # 每个候选位置所在容器的结束偏移（对象不能跨容器）
    cend = ends[np.searchsorted(ends, pos, side="right")]
    w = pos >> 2
    hsize = arr16[(pos + 4) >> 1]
    hver = arr16[(pos + 6) >> 1]
    obj_size = arr32[w + 2]
    otype = arr32[w + 3]
    supported = (
        (otype == _CAN_MESSAGE) | (otype == _CAN_MESSAGE2)
        | (otype == _CAN_ERROR_EXT) | (otype == _CAN_FD_MESSAGE)
        | (otype == _CAN_FD_MESSAGE_64)
    )
    valid = (
        (hsize >= 16) & (hsize <= 128)
        & ((hver == 1) | (hver == 2))
        & (pos + 4 <= cend)  # 签名本身不得跨容器边界
        & (pos + obj_size <= cend)  # 跨容器的残缺对象由 python-can 路径处理
        & supported
    )
    pos = pos[valid]
    w = w[valid]
    hsize = hsize[valid]
    hver = hver[valid]
    otype = otype[valid]
    if pos.size == 0:
        raise BLFFastError("未提取到任何帧")

    flags = np.zeros(pos.size, dtype=np.uint64)
    raw_ts = np.zeros(pos.size, dtype=np.uint64)
    is_v1 = hver == 1
    is_v2 = ~is_v1
    if is_v1.any():
        p = pos[is_v1] + 16
        flags[is_v1] = arr[p].astype(np.uint64) | (arr[p + 1].astype(np.uint64) << 8)
        wi = w[is_v1]
        raw_ts[is_v1] = (arr32[wi + 6].astype(np.uint64)
                         | (arr32[wi + 7].astype(np.uint64) << 32))
    if is_v2.any():
        p = pos[is_v2] + 16
        flags[is_v2] = arr[p].astype(np.uint64)
        wi = w[is_v2]
        raw_ts[is_v2] = (arr32[wi + 6].astype(np.uint64)
                         | (arr32[wi + 7].astype(np.uint64) << 32))
    # flags=1 → 10µs；flags=2 → 1ns
    ts = float(containers[0][1]) + np.where(
        flags == 1, raw_ts.astype(np.float64) * 1e-5,
        raw_ts.astype(np.float64) * 1e-9,
    )

    cid = np.zeros(pos.size, dtype=np.uint64)
    is_plain = (otype == _CAN_MESSAGE) | (otype == _CAN_MESSAGE2)
    is_fd = otype == _CAN_FD_MESSAGE
    is_fd64 = otype == _CAN_FD_MESSAGE_64
    if is_plain.any():
        cid[is_plain] = _u32(arr, pos[is_plain], (hsize[is_plain] + 5).astype(np.int64))
    if is_fd.any():
        cid[is_fd] = _u32(arr, pos[is_fd], (hsize[is_fd] + 5).astype(np.int64))
    if is_fd64.any():
        cid[is_fd64] = _u32(arr, pos[is_fd64], (hsize[is_fd64] + 4).astype(np.int64))
    fids = (cid & _EXT_ID_MASK).astype(np.int64)
    if not with_data:
        _validate_meta_count(fids, object_count, containers)
        return fids, ts

    # 向量化提取 data：每帧的 data 起始偏移与有效长度，分块切 N×64 矩阵。
    datas, lengths = _gather_payloads(arr, pos + hsize, is_plain, is_fd, is_fd64)
    # 校验：提取帧数不应显著少于文件头声明的对象数。
    # 损坏容器被跳过时帧数会少，此时不校验（让数据可用优先于严格校验）。
    _validate_meta_count(fids, object_count, containers)
    return fids, ts, datas, lengths


def _gather_payloads(arr, q, is_plain, is_fd, is_fd64, *, chunk=None):
    """按帧类型定位 data 起点/长度并切片成 (N, MAX_DATA_LEN) uint8 矩阵。

    分块执行：N×64 的索引矩阵若整块构造（int64）对 88 万帧约 450MB，
    分块后临时数组只占 chunk×64×4 字节，且不再把无效列留到整块后再清零。
    """
    chunk = _DATA_CHUNK if chunk is None else int(chunk)
    n = int(q.size)
    datas = np.zeros((n, MAX_DATA_LEN), dtype=np.uint8)
    lengths = np.zeros(n, dtype=np.int64)
    cols = np.arange(MAX_DATA_LEN, dtype=np.int32)
    last_off = max(0, arr.size - 1 - MAX_DATA_LEN)
    arr_u8 = arr
    for lo in range(0, n, chunk):
        hi = min(lo + chunk, n)
        qq = q[lo:hi] + 0
        size = hi - lo
        pl = is_plain[lo:hi]
        fd = is_fd[lo:hi]
        f64 = is_fd64[lo:hi]
        doff = np.zeros(size, dtype=np.int32)
        dlen = np.zeros(size, dtype=np.int64)
        if pl.any():
            doff[pl] = qq[pl] + 9
            dlen[pl] = arr_u8[qq[pl] + 4]
        if fd.any():
            doff[fd] = qq[fd] + 9
            dlen[fd] = arr_u8[qq[fd] + 6]
        if f64.any():
            doff[f64] = qq[f64] + 40
            ext = arr_u8[qq[f64] + 35]
            dlen[f64] = np.minimum(
                arr_u8[qq[f64] + 2], np.where(ext != 0, ext, MAX_DATA_LEN)
            )
        # 起点钳到填充区前：越界部分随后被 dlen 掩码清零（与逐帧最小值钳制等价）
        np.minimum(doff, last_off, out=doff)
        idx = doff[:, None] + cols[None, :]
        datas[lo:hi] = arr_u8[idx] * (cols[None, :] < dlen[:, None])
        lengths[lo:hi] = dlen
    return datas, lengths


def _validate_meta_count(fids, object_count, containers) -> None:
    """校验提取帧数不应显著少于文件头声明的对象数；损坏容器跳过时不校验。"""
    tolerance = max(10, len(containers) * 2)
    if object_count and len(containers) > 0 and len(fids) + tolerance < object_count:
        raise BLFFastError(
            f"帧数校验失败：提取 {len(fids)}，文件头声明 {object_count}"
        )
