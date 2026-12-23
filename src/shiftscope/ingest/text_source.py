"""ingest.text_source —— CSV 与 ETAS ASCI 文本数据源（契约 §4）。

- 编码探测：utf-8-sig → utf-16 → gbk（见 sniff.detect_encoding）。
- 分隔符：按表头行统计候选（逗号/分号/Tab）取最多者。
- ETAS ASCI：前 60 行内找首字段为 time（忽略大小写）的行作表头，
  跳过后续非数值行（类型行/单位行）找数据起点。
- ffill 语义：空单元格 / NaN / "-" → 沿用该列上一有效值；首行即空 → 该样本丢弃。
- 时间列（秒）不进 catalog；每列一个信号，eager 解析。
  毫秒时间列启发式转换按契约标注为"保守可不加"，v1 不启用。
"""

from __future__ import annotations

import csv
import io
import os

import numpy as np

from ..core.errors import FormatNotRecognizedError, ShiftScopeError
from ..core.models import DataBundle, Recording, SignalMeta, SignalSeries
from ..core.values import Value, norm_value
from .sniff import (
    _ASCI_SCAN_LINES,
    detect_delimiter,
    detect_encoding,
)
from .values import meta_kwargs

# 被视为"空"的单元格字面量（小写比较）
_MISSING_TOKENS = frozenset({"", "-", "nan"})
# 时间列名关键字（小写匹配）
_TIME_KEYWORDS = ("time", "时间")


def _read_text(path: str) -> str:
    """读入文本文件并按契约顺序探测编码。"""
    try:
        with open(path, "rb") as fh:
            raw = fh.read()
    except OSError as exc:
        raise ShiftScopeError(f"无法读取文件 {path}: {exc}") from exc
    encoding = detect_encoding(raw)
    if encoding is None:
        hex_head = raw[:32].hex(" ")
        raise FormatNotRecognizedError(
            f"文本编码无法识别: {path}（前 32 字节 hex: {hex_head}）"
        )
    return raw.decode(encoding, errors="replace")


def _iter_lines(text: str):
    """逐行迭代文本（不物化整份 splitlines 列表，避免大文件多一份字符串对象）。"""
    pos = 0
    while pos < len(text):
        nl = text.find("\n", pos)
        if nl < 0:
            yield text[pos:]
            return
        yield text[pos:nl]
        pos = nl + 1


def _locate_header(text: str, fmt: str, path: str) -> tuple[int, str]:
    """定位表头行：asci 在前 60 行内找 Tab 首字段为 time 的行；csv 取首个非空行。

    返回 (行号, 表头文本)。只扫描所需行，不复制整份文件。
    """
    if fmt == "asci":
        for idx, line in enumerate(_iter_lines(text)):
            if idx >= _ASCI_SCAN_LINES:
                break
            if line.split("\t")[0].strip().lower() == "time":
                return idx, line
        raise FormatNotRecognizedError(
            f"ASCI 文件 {path} 前 {_ASCI_SCAN_LINES} 行内未找到 time 表头行"
        )
    for idx, line in enumerate(_iter_lines(text)):
        if line.strip():
            return idx, line
    raise FormatNotRecognizedError(f"CSV 文件 {path} 为空")


def _find_time_column(header: list[str]) -> int:
    """时间列 = 首个列名含 time/时间 关键字的列；找不到退回首列。"""
    for idx, name in enumerate(header):
        lowered = name.strip().lower()
        if any(kw in lowered for kw in _TIME_KEYWORDS):
            return idx
    return 0


def _parse_cell(raw: str) -> Value | None:
    """解析单元格：数值转 float；字符串枚举原样保留；空 / NaN / "-" → None。

    CSV/ASCI 里也可能出现阶段枚举字符串（如 GSEQce_e_DisengageGear）。
    过去不可解析文本被静默当缺失并 ffill/丢样本，会把枚举列清空；现在保留字符串，
    由 core.values.norm_value 统一进入语义标注链路。
    """
    text = raw.strip()
    if text.lower() in _MISSING_TOKENS:
        return None
    try:
        value = float(text)
    except ValueError:
        return text
    if value != value:  # NaN
        return None
    return value


def _dedupe_keep_last(t: np.ndarray) -> np.ndarray:
    """时间轴去重掩码：重复时间戳保留后值（前提是时间轴单调不减）。"""
    if t.size <= 1:
        return np.ones(t.shape, dtype=bool)
    mask = np.empty(t.shape, dtype=bool)
    mask[:-1] = np.diff(t) != 0
    mask[-1] = True
    return mask


def open_text(path: str, fmt: str) -> DataBundle:
    """打开 CSV / ASCI 文本文件，返回单个 Recording 的 DataBundle（eager）。

    解析走 pandas C 引擎，避免大数据逐行 Python csv.reader/float 解析；
    ffill、缺失行丢弃、字符串枚举、时间回退排序去重语义与原实现保持一致。
    """
    import pandas as pd

    abspath = os.path.abspath(path)
    text = _read_text(abspath)
    header_idx, header_line = _locate_header(text, fmt, abspath)
    delim = detect_delimiter(header_line)
    if delim is None:
        raise FormatNotRecognizedError(f"{abspath} 表头行无可用分隔符: {header_line!r}")
    header = [
        cell.strip()
        for cell in next(csv.reader(io.StringIO(header_line), delimiter=delim))
    ]
    time_col = _find_time_column(header)
    ncols = len(header)
    data_cols = [j for j in range(ncols) if j != time_col]

    # 直接从原文切出「表头行起的剩余文本」，不再 splitlines+join 两份全量副本
    pos = 0
    for _ in range(header_idx):
        pos = text.find("\n", pos) + 1
    body = text[pos:]
    del text  # 释放解码后的整份文本，pandas 读取期间只保留 body 一份
    try:
        df = pd.read_csv(
            io.StringIO(body),
            sep=delim,
            header=0,
            dtype=str,
            keep_default_na=False,
            na_filter=False,
            engine="c",
            on_bad_lines="skip",
        )
    except Exception as exc:
        raise ShiftScopeError(f"文本解析失败 {abspath}: {exc}") from exc

    # pandas 可能把尾部空列裁掉/重名列改名；统一按位置补足到表头列数
    if df.shape[1] < ncols:
        for j in range(df.shape[1], ncols):
            df[j] = ""
    df = df.iloc[:, :ncols]

    # 时间列：非数值行（ASCI 类型行/单位行、残行）直接跳过
    time_vals = pd.to_numeric(df.iloc[:, time_col].astype(str).str.strip(), errors="coerce")
    valid_time = time_vals.notna().to_numpy()
    if not np.any(valid_time):
        # 全空/全非法时间：返回空 catalog 信号，避免后续崩溃
        t_arr = np.asarray([], dtype=np.float64)
        data_df = pd.DataFrame(columns=range(len(data_cols)))
    else:
        df = df.loc[valid_time].reset_index(drop=True)
        t_arr = time_vals.loc[valid_time].astype(np.float64).to_numpy()
        data_df = pd.DataFrame(index=range(len(t_arr)))
        missing_tokens = _MISSING_TOKENS
        for out_i, j in enumerate(data_cols):
            s = df.iloc[:, j].astype(str).str.strip()
            s = s.mask(s.str.lower().isin(missing_tokens), np.nan).ffill()
            data_df[out_i] = s.to_numpy()
        if data_cols:
            # 首行即缺且无法 ffill 的样本：整行丢弃（与原实现 sample_ok=False 一致）
            keep = data_df.notna().all(axis=1).to_numpy()
            data_df = data_df.loc[keep].reset_index(drop=True)
            t_arr = t_arr[keep]

    # 时间回退：稳定排序后同时间戳保留最后值（与 sort_and_dedupe 一致）
    if t_arr.size > 1:
        order = np.argsort(t_arr, kind="stable")
        t_arr = t_arr[order]
        data_df = data_df.iloc[order].reset_index(drop=True)
        keep_mask = np.ones(t_arr.size, dtype=bool)
        keep_mask[:-1] = np.diff(t_arr) != 0
        keep_mask[-1] = True
        t_arr = t_arr[keep_mask]
        data_df = data_df.iloc[keep_mask].reset_index(drop=True)

    series: dict[str, SignalSeries] = {}
    catalog: list[SignalMeta] = []
    for out_i, j in enumerate(data_cols):
        name = header[j]
        s = data_df[out_i] if out_i in data_df.columns else pd.Series(dtype=object)
        numeric = pd.to_numeric(s, errors="coerce")
        if len(s) == 0:
            v_arr = np.asarray([], dtype=np.float64)
        elif numeric.notna().all():
            v_arr = numeric.to_numpy(dtype=np.float64)
        else:
            # 混合列：数值按 float、非数值保留字符串枚举
            obj = numeric.astype(object).where(numeric.notna(), s)
            v_arr = np.asarray([norm_value(x) for x in obj], dtype=object)
        series[name] = SignalSeries(name, t_arr, v_arr, source=abspath)
        catalog.append(
            SignalMeta(
                name=name,
                source=abspath,
                sample_count=int(t_arr.size),
                t_min=float(t_arr[0]) if t_arr.size else 0.0,
                t_max=float(t_arr[-1]) if t_arr.size else 0.0,
                **meta_kwargs(v_arr, name=name),
            )
        )
    recording = Recording(file=abspath, format=fmt, catalog=catalog, series=series)
    return DataBundle([recording])
