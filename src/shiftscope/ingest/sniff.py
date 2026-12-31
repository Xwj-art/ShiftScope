"""ingest.sniff —— 按文件头签名识别数据格式（契约 §4 识别表）。

识别顺序严格按契约：mf4 → blf → asc → asci → csv；
全部不匹配抛 FormatNotRecognizedError（消息含前 32 字节 hex）。
"""

from __future__ import annotations

import logging
import os

from ..core.errors import FormatNotRecognizedError, ShiftScopeError

LOG = logging.getLogger(__name__)

# 读取用于嗅探的文件头长度（字节）；覆盖 ASCI 前 60 行元数据的常见规模
_SNIFF_HEAD_BYTES = 65536

# MDF4 二进制签名："MDF" + 4 个空格
_MDF4_MAGIC = b"MDF    "
# BLF 二进制签名
_BLF_MAGIC = b"LOGG"

# 文本编码探测顺序（契约 §4）：utf-8-sig → utf-16 → gbk
_ENCODING_CANDIDATES = ("utf-8-sig", "utf-16", "gbk")

# 文本分隔符候选：逗号 / 分号 / Tab
_DELIMITER_CANDIDATES = (",", ";", "\t")

# ASC（CANoe）头部标志行前缀
_ASC_MARKERS = ("date ", "base ")
# ASC 头部扫描行数
_ASC_SCAN_LINES = 5
# ASCI 头部扫描行数
_ASCI_SCAN_LINES = 60
# 时间列名关键字（小写匹配）
_TIME_KEYWORDS = ("time", "时间")


def _read_head(path: str, size: int = _SNIFF_HEAD_BYTES) -> bytes:
    """读取文件头字节；读不到包装为 ShiftScopeError。"""
    try:
        with open(path, "rb") as fh:
            return fh.read(size)
    except OSError as exc:
        raise ShiftScopeError(f"无法读取文件 {path}: {exc}") from exc


def _decode_head(raw: bytes, encoding: str) -> str | None:
    """尝试用指定编码解码文件头（容忍截断造成的尾部半个字符）。"""
    for trim in range(0, 5):
        chunk = raw[: len(raw) - trim] if trim else raw
        try:
            return chunk.decode(encoding)
        except (UnicodeDecodeError, ValueError):
            continue
    return None


def detect_encoding(raw: bytes) -> str | None:
    """按 utf-8-sig → utf-16 → gbk 顺序探测文本编码。

    以前两行（此处用文件头整体）可解码性判定；utf-16 额外要求解码结果
    含有 ASCII 数字与分隔符——否则 GBK 字节流会被误判成 utf-16 乱码。
    """
    for enc in _ENCODING_CANDIDATES:
        text = _decode_head(raw, enc)
        if text is None:
            continue
        if enc == "utf-16":
            has_digit = any(ch.isascii() and ch.isdigit() for ch in text)
            has_delim = any(d in text for d in _DELIMITER_CANDIDATES)
            if not (has_digit and has_delim):
                continue
        return enc
    return None


def detect_delimiter(header_line: str) -> str | None:
    """按表头行中各候选分隔符出现次数取最多者；全无则返回 None。"""
    best: str | None = None
    best_count = 0
    for d in _DELIMITER_CANDIDATES:
        count = header_line.count(d)
        if count > best_count:
            best, best_count = d, count
    return best


def _is_asc(lines: list[str]) -> bool:
    """前 5 行内含 date / base 开头行（CANoe ASC 日志）。"""
    for line in lines[:_ASC_SCAN_LINES]:
        stripped = line.lstrip()
        if any(stripped.startswith(marker) for marker in _ASC_MARKERS):
            return True
    return False


def _is_asci(lines: list[str]) -> bool:
    """前 60 行内存在某行首字段（Tab 分隔）等于 time（ETAS ASCI）。"""
    for line in lines[:_ASCI_SCAN_LINES]:
        first_field = line.split("\t")[0].strip().lower()
        if first_field == "time":
            return True
    return False


def _is_csv(lines: list[str]) -> bool:
    """首个非空行为表头行：含分隔符且首字段含 time/时间 关键字。"""
    header = next((ln for ln in lines if ln.strip()), "")
    if not header:
        return False
    delim = detect_delimiter(header)
    if delim is None:
        return False
    first_field = header.split(delim)[0].strip().lower()
    return any(kw in first_field for kw in _TIME_KEYWORDS)


def _looks_binary(raw: bytes, encoding: str | None) -> bool:
    """文件头是否像二进制/密文（不是可读文本）。

    仅当「按文本完全无法解码」还不够：随机密文字节偶尔能按 GBK 解出控制字符。
    因此再看前 512 字节解码后的可打印字符占比（<85% 视为二进制）。
    """
    head = raw[:512]
    if not head:
        return False
    if b"\x00" in head:
        return True
    if encoding is None:
        return True
    try:
        text = head.decode(encoding, errors="replace")
    except Exception:
        return True
    if not text:
        return False
    printable = sum(1 for ch in text if ch.isprintable() or ch in "\r\n\t")
    return printable / len(text) < 0.85


def sniff_format(path: str) -> str:
    """按文件头签名识别格式，返回 "mf4"|"blf"|"asc"|"asci"|"csv"。

    禁止只看扩展名；全部不匹配抛 FormatNotRecognizedError（附前 32 字节 hex）。
    """
    raw = _read_head(path)
    head_hex = raw[:32].hex(" ")
    if raw[: len(_MDF4_MAGIC)] == _MDF4_MAGIC:
        LOG.debug("格式识别: mf4 | %s", path)
        return "mf4"
    if raw[: len(_BLF_MAGIC)] == _BLF_MAGIC:
        LOG.debug("格式识别: blf | %s", path)
        return "blf"

    encoding = detect_encoding(raw)
    if encoding is not None:
        text = raw.decode(encoding, errors="replace")
        lines = text.splitlines()
        if _is_asc(lines):
            LOG.debug("格式识别: asc (%s) | %s", encoding, path)
            return "asc"
        if _is_asci(lines):
            LOG.debug("格式识别: asci (%s) | %s", encoding, path)
            return "asci"
        if _is_csv(lines):
            LOG.debug("格式识别: csv (%s) | %s", encoding, path)
            return "csv"

    hex_head = head_hex
    # 二进制/随机字节（不匹配已知签名且头字节基本不是可读文本）：常见于文件
    # 被 DLP/加密沙箱按密文呈现给未授权进程（同目录下其它程序能正常读明文）。
    looks_binary = _looks_binary(raw, encoding)
    hint = ""
    if looks_binary:
        hint = (
            "；文件头不是可识别文本，疑似被加密/DLP 保护——请把 ShiftScope "
            "加入安全软件白名单，或改用源码方式运行（run_app.py）"
        )
    LOG.warning("格式识别失败: %s | 前 32 字节 hex: %s%s", path, hex_head, hint)
    raise FormatNotRecognizedError(
        f"无法识别文件格式: {os.fspath(path)}（前 32 字节 hex: {hex_head}）{hint}"
    )
