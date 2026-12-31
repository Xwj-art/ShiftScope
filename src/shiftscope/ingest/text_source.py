"""ingest.text_source —— CSV 与 ETAS ASCI 文本数据源（契约 §4）。

解析引擎：PyArrow C++ CSV reader 是唯一引擎（pyarrow 为必需依赖，缺失时抛出
明确的 ShiftScopeError）；文件头预读 64KB 不足以定位编码/表头时自动改为读全文
探测；遇非法字节等解析异常时用 errors="replace" 容错清洗后重试同一 Arrow 引擎。

- 编码探测：utf-8-sig → utf-16 → gbk（见 sniff.detect_encoding）。
- 分隔符：按表头行统计候选（逗号/分号/Tab）取最多者。
- ETAS ASCI：前 60 行内找首字段为 time（忽略大小写）的行作表头，
  跳过后续非数值行（类型行/单位行）找数据起点。
- ffill 语义：空单元格 / NaN / "-" → 沿用该列上一有效值；列首无前值可填时，
  该信号从自己首个有效采样开始（不因某信号晚启动而丢弃其他信号的前段数据）。
- 混合列懒兜底：默认按数值列一次 Arrow cast 直接得 float64；只有 cast 失败
  （字符串枚举 / 数值列混入异常标记）才物化该列对象数组走旧逻辑，
  数值多数时非数值按缺失 ffill 覆盖，字符串多数保持字符串枚举。
- 时间回退：稳定排序后同时间戳保留最后值。
- 时间列（秒）不进 catalog；每列一个信号，eager 解析。
  毫秒时间列启发式转换按契约标注为"保守可不加"，v1 不启用。
"""

from __future__ import annotations

import csv
import io
import logging
import os
import time

import numpy as np

from ..core.errors import FormatNotRecognizedError, ShiftScopeError
from ..core.models import DataBundle, Recording, SignalMeta, SignalSeries
from ..core.values import norm_value
from .sniff import (
    _ASCI_SCAN_LINES,
    _SNIFF_HEAD_BYTES as _HEAD_SCAN_BYTES,
    _TIME_KEYWORDS,
    detect_delimiter,
    detect_encoding,
)
from .values import meta_kwargs

LOG = logging.getLogger(__name__)

# 被视为"空"的单元格字面量（小写比较）
_MISSING_TOKENS = frozenset({"", "-", "nan"})
_MISSING_TOKEN_LIST = tuple(sorted(_MISSING_TOKENS))
# 整列缺失 token 匹配用的正则（与 _MISSING_TOKENS 等价，RE2 语法）
_MISSING_TOKEN_REGEX = "^(" + "|".join(_MISSING_TOKEN_LIST) + ")$"
assert _MISSING_TOKENS == {"", "-", "nan"}
# ShiftScope 编码名 → PyArrow CSV Reader encoding 参数
_ARROW_ENCODINGS = {
    "utf-8-sig": "utf8",
    "utf-16": "utf-16",
    "gbk": "gbk",
}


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


def _dedupe_keep_last(t: np.ndarray) -> np.ndarray:
    """时间轴去重掩码：重复时间戳保留后值（前提是时间轴单调不减）。"""
    if t.size <= 1:
        return np.ones(t.shape, dtype=bool)
    mask = np.empty(t.shape, dtype=bool)
    mask[:-1] = np.diff(t) != 0
    mask[-1] = True
    return mask


# ---------------------------------------------------------------------------
# PyArrow 快路径
# ---------------------------------------------------------------------------


def _probe_header_fulltext(path: str, fmt: str) -> tuple[str, int, str]:
    """读入整份文本探测编码与表头（仅当 64KB 文件头不足以判定时调用）。"""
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
    text = raw.decode(encoding, errors="replace")
    del raw
    header_idx, header_line = _locate_header(text, fmt, path)
    return encoding, header_idx, header_line


def _probe_header_arrow(path: str, fmt: str) -> tuple[str, int, str]:
    """只读文件头定位编码与表头行；文件头不足（超长表头/空白前缀等）时读全文兜底。"""
    try:
        with open(path, "rb") as fh:
            head = fh.read(_HEAD_SCAN_BYTES)
    except OSError as exc:
        raise ShiftScopeError(f"无法读取文件 {path}: {exc}") from exc
    encoding = detect_encoding(head)
    if encoding is not None:
        text = head.decode(encoding, errors="replace")
        try:
            header_idx, header_line = _locate_header(text, fmt, path)
        except FormatNotRecognizedError:
            pass
        else:
            truncated = len(head) >= _HEAD_SCAN_BYTES and not head.endswith(
                (b"\n", b"\r")
            )
            if not (truncated and header_idx >= len(text.split("\n")) - 1):
                return encoding, header_idx, header_line
    if len(head) < _HEAD_SCAN_BYTES:
        # 已读到文件尾仍无法识别编码/表头 → 抛出明确错误，不再重复读全文
        if encoding is None:
            hex_head = head[:32].hex(" ")
            raise FormatNotRecognizedError(
                f"文本编码无法识别: {path}（前 32 字节 hex: {hex_head}）"
            )
        text = head.decode(encoding, errors="replace")
        _locate_header(text, fmt, path)  # 必然抛 FormatNotRecognizedError
        raise AssertionError("不可达：_locate_header 未抛出异常")
    LOG.debug("文件头预读不足以定位表头，读取全文探测: %s", os.path.basename(path))
    return _probe_header_fulltext(path, fmt)


def _read_table_arrow(path: str, encoding: str, header_idx: int, ncols: int, delim: str):
    """PyArrow C++ CSV reader：全部列先按 string 原样读入（不做类型推断/空值转换）。

    解析异常（典型是文件头之后混入非法 UTF-8 字节）时，用 errors="replace"
    容错清洗整份文本后重试同一 Arrow 引擎，语义与旧 pandas 兜底的
    ``decode(encoding, errors="replace")`` 一致，但不再需要第二套解析实现。
    """
    import pyarrow as pa
    import pyarrow.csv as pacsv

    arrow_encoding = _ARROW_ENCODINGS.get(encoding)
    if arrow_encoding is None:
        raise ShiftScopeError(f"不支持的文本编码: {encoding}")

    col_names = [f"c{j}" for j in range(ncols)]
    skipped: list[str] = []

    def _invalid_row(row):
        # 列数与表头不一致的畸形行：与原 pandas on_bad_lines="skip" 一致，跳过
        skipped.append(str(row.text))
        return "skip"

    parse_options = pacsv.ParseOptions(
        delimiter=delim,
        quote_char='"',
        double_quote=True,
        escape_char=False,
        newlines_in_values=False,
        ignore_empty_lines=True,
        invalid_row_handler=_invalid_row,
        pad_short_rows=True,
    )
    convert_options = pacsv.ConvertOptions(
        column_types={name: pa.string() for name in col_names},
        strings_can_be_null=False,
        null_values=[],
        quoted_strings_can_be_null=False,
        check_utf8=True,
    )

    def _run(source, enc: str):
        read_options = pacsv.ReadOptions(
            use_threads=True,
            block_size=4 * 1024 * 1024,
            skip_rows=header_idx + 1,
            column_names=col_names,
            encoding=enc,
        )
        return pacsv.read_csv(
            source,
            read_options=read_options,
            parse_options=parse_options,
            convert_options=convert_options,
        )

    try:
        table = _run(path, arrow_encoding)
    except Exception as exc:
        LOG.warning(
            "PyArrow 解析 %s 失败(%s)，改用容错解码 errors=replace 重试",
            os.path.basename(path), exc,
        )
        try:
            with open(path, "rb") as fh:
                raw = fh.read()
        except OSError as oexc:
            raise ShiftScopeError(f"无法读取文件 {path}: {oexc}") from oexc
        cleaned = raw.decode(encoding, errors="replace").encode("utf-8")
        del raw
        try:
            table = _run(io.BytesIO(cleaned), "utf8")
        except Exception as exc2:
            raise ShiftScopeError(f"文本解析失败 {path}: {exc2}") from exc2
        finally:
            del cleaned
    if table.num_columns != ncols:
        raise ShiftScopeError(
            f"文本解析列数不一致 {path}: 期望 {ncols}, 实际 {table.num_columns}"
        )
    if skipped:
        LOG.warning(
            "文本 %s: 跳过 %d 行列数与表头不一致（例: %r）",
            os.path.basename(path), len(skipped), skipped[0][:120],
        )
    return table


def _arrow_bool_to_numpy(col, *, null_as: bool = False) -> np.ndarray:
    """Arrow BooleanArray/ChunkedArray → numpy bool，不触发 pandas 导入。

    null_as: null 位置视为 False（默认）或 True。
    """
    import pyarrow as pa

    chunks = col.chunks if isinstance(col, pa.ChunkedArray) else [col]
    parts: list[np.ndarray] = []
    for ch in chunks:
        n = len(ch)
        if n == 0:
            parts.append(np.empty(0, dtype=bool))
            continue
        buf = ch.buffers()[1]
        assert buf is not None and len(buf) >= (n + 7) // 8
        bits = np.unpackbits(np.frombuffer(buf, dtype=np.uint8), bitorder="little")
        out = bits[:n].astype(bool, copy=True)
        if ch.null_count:
            vbuf = ch.buffers()[0]
            assert vbuf is not None and vbuf.size >= (n + 7) // 8
            valid = np.unpackbits(
                np.frombuffer(vbuf, dtype=np.uint8), bitorder="little"
            )[:n].astype(bool, copy=False)
            if null_as:
                out |= ~valid
            else:
                out &= valid
        parts.append(out)
    if len(parts) == 1:
        return parts[0]
    return np.concatenate(parts)


def _arrow_float_to_numpy(col) -> np.ndarray:
    """Arrow DoubleArray/ChunkedArray → float64（null → NaN），不触发 pandas 导入。"""
    import pyarrow as pa

    chunks = col.chunks if isinstance(col, pa.ChunkedArray) else [col]
    parts: list[np.ndarray] = []
    for ch in chunks:
        n = len(ch)
        assert pa.types.is_float64(ch.type), f"期望 float64，实际 {ch.type}"
        if n == 0:
            parts.append(np.empty(0, dtype=np.float64))
            continue
        data_buf = ch.buffers()[1]
        assert data_buf is not None and data_buf.size >= n * 8
        data = np.frombuffer(data_buf, dtype=np.float64, count=n)
        if ch.null_count == 0:
            parts.append(data.copy())
            continue
        out = np.full(n, np.nan, dtype=np.float64)
        valid_buf = ch.buffers()[0]
        assert valid_buf is not None and valid_buf.size >= (n + 7) // 8
        valid = np.unpackbits(
            np.frombuffer(valid_buf, dtype=np.uint8), bitorder="little"
        )[:n].astype(bool, copy=False)
        out[valid] = data[valid]
        parts.append(out)
    if len(parts) == 1:
        return parts[0]
    return np.concatenate(parts)


def _arrow_object_to_numpy(col) -> np.ndarray:
    """Arrow 字符串列 → object 数组（null → None），不触发 pandas 导入。"""
    import pyarrow as pa

    if isinstance(col, pa.ChunkedArray):
        out = np.empty(len(col), dtype=object)
        pos = 0
        for ch in col.chunks:
            vals = np.asarray(ch.to_pylist(), dtype=object)
            out[pos:pos + vals.size] = vals
            pos += vals.size
        assert pos == len(col)
        return out
    return np.asarray(col.to_pylist(), dtype=object)


def _ffill_nan(arr: np.ndarray) -> np.ndarray:
    """float64 数组按前值填充 NaN；列首无前值的 NaN 保留。"""
    assert arr.dtype == np.float64 and arr.ndim == 1
    if arr.size == 0:
        return arr
    mask = np.isnan(arr)
    if not bool(mask.any()):
        return arr
    idx = np.where(~mask, np.arange(arr.size), 0)
    np.maximum.accumulate(idx, out=idx)
    out = arr[idx]
    # 列首连续 NaN 必须保持 NaN（不能拿 arr[0] 覆盖 NaN）
    assert np.array_equal(np.isnan(out), np.isnan(arr) & (np.cumsum(~mask) == 0))
    return out


def _to_numeric_object_array(arr: np.ndarray) -> np.ndarray:
    """object 字符串数组 → float64（不可解析为 NaN），等价 pd.to_numeric(errors="coerce")。

    不依赖 pandas：仅在兜底列调用，避免为了字符串枚举列在冷启动时引入 pandas 导入。
    首字符预筛掉普通枚举字符串（On/Off/Idle…），避免逐元素触发 float() 异常。
    """
    assert arr.dtype == object, f"期望 object 数组，实际 {arr.dtype}"
    out = np.full(arr.size, np.nan, dtype=np.float64)
    starts = "0123456789+-.iInN"
    for i, x in enumerate(arr):
        if x is None:
            continue
        if type(x) is str:
            if not x or x[0] not in starts or "_" in x:
                continue  # 常见字符串枚举 / 缺失 / pandas 不接受的 1_000 直接跳过
            try:
                out[i] = float(x)
            except ValueError:
                out[i] = np.nan
            continue
        try:
            out[i] = float(x)
        except (TypeError, ValueError):
            out[i] = np.nan
    return out


def _parse_time_arrow(table, time_col: int) -> tuple[np.ndarray, np.ndarray]:
    """时间列转 float64：非数值行（ASCI 类型/单位行、残行）对应位置为 NaN。"""
    import pyarrow as pa
    import pyarrow.compute as pc

    col = table.column(time_col)
    vals = None
    try:
        # 干净数值时间列：直接 cast，不 trim 不物化字符串
        vals = _arrow_float_to_numpy(pc.cast(col, pa.float64()))
    except Exception:
        vals = None
    if vals is None or bool(np.isnan(vals).any()):
        trimmed = pc.utf8_trim_whitespace(col)
        try:
            vals = _arrow_float_to_numpy(pc.cast(trimmed, pa.float64()))
        except Exception:
            # 含空串/类型行等 → 懒兜底（仅时间一列，纯 Python 循环足够快且免 pandas 导入）
            obj = _arrow_object_to_numpy(trimmed)
            vals = _to_numeric_object_array(np.asarray(obj, dtype=object))
    vals = np.asarray(vals, dtype=np.float64)
    nrows = table.num_rows
    assert vals.shape == (nrows,), f"时间列长度异常: {vals.shape} vs {nrows}"
    valid = ~np.isnan(vals)
    return vals, valid


def _ffill_object_token(arr: np.ndarray, token_missing: np.ndarray) -> np.ndarray:
    """object 字符串数组按 token 缺失掩码做 ffill（等价 pandas Series.mask().ffill()）。"""
    n = arr.size
    assert arr.dtype == object and token_missing.shape == (n,)
    valid = ~token_missing
    if not bool(valid.any()):
        return np.full(n, np.nan, dtype=object)
    idx = np.where(valid, np.arange(n, dtype=np.int64), 0)
    np.maximum.accumulate(idx, out=idx)
    out = arr[idx].astype(object, copy=True)
    # 列首没有前值的缺失位置保持 NaN
    leading = np.cumsum(valid) == 0
    out[leading] = np.nan
    assert out.shape == (n,) and out.dtype == object
    return out


def _fallback_column(trimmed, token_missing: np.ndarray) -> tuple[str, np.ndarray, np.ndarray]:
    """混合列 / 字符串枚举列懒兜底：仅对这一列物化对象数组并做字符串 ffill。"""
    obj = _arrow_object_to_numpy(trimmed)
    nrows = token_missing.size
    assert obj.shape == (nrows,), f"列长度异常: {obj.shape} vs {nrows}"
    if obj.dtype != object:
        obj = np.asarray(obj, dtype=object)
    ff = _ffill_object_token(obj, token_missing)
    assert ff.shape == (nrows,)
    occ = np.maximum.accumulate(~token_missing)
    assert occ.dtype == np.bool_ and occ.shape == (nrows,)
    return ("obj", ff, occ)


def _process_data_columns_arrow(table, data_cols: list[int]):
    """逐列解析：纯数值列走 Arrow cast 快路径，失败/混合列才物化对象兜底。

    返回与 data_cols 等长的列表，每项 (kind, ffilled_values, occupancy)：
    - kind="num": ffilled_values 为 float64（缺失位置已按前值填充，列首仍 NaN）
    - kind="obj": ffilled_values 为 object 字符串数组（token 缺失已去掉并 ffill）
    - occupancy: 该列从首行起「是否已有值」的布尔数组（字符串 ffill 后的 notna 等价），
      用于全局丢弃「所有数据列都为空」的行与各信号独立起点。
    """
    import pyarrow as pa
    import pyarrow.compute as pc

    nrows = table.num_rows
    ones = np.ones(nrows, dtype=bool)  # 干净数值列共享同一全 True 占用掩码
    out: list[tuple[str, np.ndarray, np.ndarray]] = []
    for j in data_cols:
        col = table.column(j)
        raw = None
        # 先用前 4096 行探测「是否可能整列直接 cast 为 float64」：
        # 35D 稀疏列 2/3 单元格为空，整列直接 cast 会用 ~0.18s×2 失败两次
        # 才走到缺失 token 路径；小样本探测 ~1ms，失败就直接跳过这两次
        # 整列失败 cast，单文件解析从 ~1.4s 降到 ~0.4s。
        sample_n = min(nrows, 4096)
        probe_ok = False
        if sample_n:
            try:
                pc.cast(col.slice(0, sample_n), pa.float64())
                probe_ok = True
            except Exception:
                probe_ok = False
        if probe_ok:
            try:
                raw = _arrow_float_to_numpy(pc.cast(col, pa.float64()))
            except Exception:
                raw = None
            if raw is not None and raw.shape == (nrows,) and not bool(np.isnan(raw).any()):
                out.append(("num", raw, ones))
                continue

        trimmed = pc.utf8_trim_whitespace(col)
        if probe_ok or sample_n == 0:
            # 小样本已通过说明只是尾部个别空白/脏值：再试一次 trim 后的整列 cast
            raw = None
            try:
                raw = _arrow_float_to_numpy(pc.cast(trimmed, pa.float64()))
            except Exception:
                raw = None
            if raw is not None and raw.shape == (nrows,) and not bool(np.isnan(raw).any()):
                # 仅有多余空白：trim 后纯数值，无缺失 token
                out.append(("num", raw, ones))
                continue

        lower = pc.utf8_lower(trimmed)
        # 缺失 token 用单个正则整列匹配（RE2，不用 Python scalar/数组转换，避免触发
        # PyArrow 内部 pandas 导入）；短行补齐产生的 null 位置由 null_as=True 记为缺失。
        miss_pa = pc.match_substring_regex(lower, _MISSING_TOKEN_REGEX)
        token_missing = _arrow_bool_to_numpy(miss_pa, null_as=True)
        assert token_missing.shape == (nrows,), (
            f"第 {j} 列缺失掩码长度异常: {token_missing.shape} vs {nrows}"
        )
        # 数值路径：把缺失 token 置 null 后整列尝试 cast double。
        # 全部为数值（或空）时一次 C++ 转换完成，不物化 Python 字符串对象。
        masked = pc.if_else(miss_pa, pa.nulls(nrows, type=pa.string()), trimmed)
        try:
            num_pa = pc.cast(masked, pa.float64())
        except Exception:
            num_pa = None  # 含非数值 token（字符串枚举/异常标记）→ 懒兜底
        if num_pa is not None:
            raw = _arrow_float_to_numpy(num_pa)
            assert raw.shape == (nrows,), f"第 {j} 列数值长度异常: {raw.shape}"
            raw_ok = ~np.isnan(raw)
            if np.array_equal(raw_ok, ~token_missing):
                # 非缺失 token 全部解析为有限/无穷数值（允许 inf；不含 NaN 异常字面量）
                ff = _ffill_nan(raw)
                occ = np.maximum.accumulate(~token_missing)
                assert ff.shape == occ.shape == (nrows,)
                # ffill 后：从该列首个有效 token 起不再有 NaN
                if bool(occ.any()):
                    first = int(np.argmax(occ))
                    assert not bool(np.isnan(ff[first:]).any()), (
                        f"第 {j} 列数值 ffill 后仍存在 NaN"
                    )
                out.append(("num", ff, occ))
                continue
            LOG.debug(
                "第 %d 列非缺失 token 解析出 NaN（异常字面量），转字符串兜底", j
            )
        out.append(_fallback_column(trimmed, token_missing))
    assert len(out) == len(data_cols)
    return out


def _classify_fallback_segment(
    s_seg: np.ndarray, t_seg: np.ndarray
) -> tuple[np.ndarray, np.ndarray]:
    """字符串/混合列切片 → 最终 SignalSeries 值数组（与旧 pandas 实现逐分支一致）。"""
    n = int(s_seg.size)
    assert n == int(t_seg.size)
    if n == 0:
        return np.empty(0, dtype=np.float64), t_seg
    numeric = _to_numeric_object_array(np.asarray(s_seg, dtype=object))
    ok = ~np.isnan(numeric)
    assert ok.shape == (n,)
    if bool(ok.all()):
        assert numeric.shape == (n,)
        return numeric, t_seg
    if bool(ok.any()):
        if float(ok.mean()) < 0.5:
            # 字符串多数：视为字符串枚举列（偶发数字不刷掉枚举值）
            # 字符串已由 Arrow utf8_trim_whitespace 去空白，这里直接复用对象数组
            v = np.asarray(s_seg, dtype=object)
            assert v.shape == (n,)
            return v, t_seg
        # 数值多数：异常标记按缺失用前值覆盖；列首无前值则从首个有效数值开始
        lead = int(np.argmax(ok))
        if lead:
            t_seg = t_seg[lead:]
            numeric = numeric[lead:]
            s_seg = s_seg[lead:]
        v = _ffill_nan(numeric)
        assert v.shape == t_seg.shape, f"数值 ffill 后长度不一致: {v.shape} vs {t_seg.shape}"
        assert not bool(np.isnan(v).any()), "数值多数混合列 ffill 后仍有 NaN"
        return v, t_seg
    # 整列没有数值 → 纯字符串枚举列，原样保留（已 trim 的字符串无需逐元素 norm_value）
    v = np.asarray(s_seg, dtype=object)
    assert v.shape == (n,)
    return v, t_seg


def _open_text_arrow(path: str, fmt: str) -> DataBundle:
    """PyArrow 解析：对外输出与既有文件语义完全一致（含逐信号独立起点）。"""
    t0 = time.perf_counter()
    abspath = os.path.abspath(path)
    encoding, header_idx, header_line = _probe_header_arrow(abspath, fmt)
    delim = detect_delimiter(header_line)
    if delim is None:
        raise FormatNotRecognizedError(f"{abspath} 表头行无可用分隔符: {header_line!r}")
    header = [
        cell.strip()
        for cell in next(csv.reader(io.StringIO(header_line), delimiter=delim))
    ]
    ncols = len(header)
    assert ncols >= 1, "表头至少应有一列"
    time_col = _find_time_column(header)
    data_cols = [j for j in range(ncols) if j != time_col]

    table = _read_table_arrow(abspath, encoding, header_idx, ncols, delim)
    raw_rows = table.num_rows
    time_vals, valid_time = _parse_time_arrow(table, time_col)
    assert time_vals.shape == (raw_rows,) and valid_time.shape == (raw_rows,)
    if bool(valid_time.any()):
        if not bool(valid_time.all()):
            # 时间非数值行（ASCI 类型/单位行、残行）必须先剔除：旧语义先按有效时间
            # 筛行再做逐列 ffill；否则元数据行文字（如 "string"）会作为前值漏进字符串列。
            import pyarrow as pa

            keep_idx = np.flatnonzero(valid_time).astype(np.int64, copy=False)
            keep_rows = pa.Int64Array.from_buffers(
                pa.int64(), keep_idx.size, [None, pa.py_buffer(keep_idx)]
            )
            table = table.take(keep_rows)
            time_vals = time_vals[valid_time]
        nrows = table.num_rows
        assert nrows == time_vals.size and nrows > 0
        processed = _process_data_columns_arrow(table, data_cols)
    else:
        nrows = 0
        time_vals = np.empty(0, dtype=np.float64)
        processed = []
    del table

    if nrows == 0:
        # 全空/全非法时间：返回空信号（每列仍建目录项），避免后续崩溃
        row_idx = np.empty(0, dtype=np.int64)
        t_arr = np.empty(0, dtype=np.float64)
    else:
        row_idx = np.arange(nrows, dtype=np.int64)
        if data_cols:
            assert len(processed) == len(data_cols)
            # 所有数据列都为空的时刻没有任何信号采样，直接丢弃（不丢单列缺失的行）
            occ_any = np.zeros(nrows, dtype=bool)
            for _kind, _ff, occ in processed:
                occ_any |= occ
            row_idx = row_idx[occ_any]
        t_arr = time_vals[row_idx].astype(np.float64, copy=False)
        # 时间回退：稳定排序后同时间戳保留最后值（与 sort_and_dedupe 一致）
        if t_arr.size > 1:
            order = np.argsort(t_arr, kind="stable")
            row_idx = row_idx[order]
            t_arr = t_arr[order]
            keep = _dedupe_keep_last(t_arr)
            row_idx = row_idx[keep]
            t_arr = t_arr[keep]
        # 不变式：最终时间轴严格递增，且与行索引一一对应
        assert row_idx.shape == t_arr.shape
        assert t_arr.size <= 1 or bool((np.diff(t_arr) > 0).all()), (
            "时间轴去重后仍非严格递增"
        )

    series: dict[str, SignalSeries] = {}
    catalog: list[SignalMeta] = []
    for out_i, j in enumerate(data_cols):
        name = header[j]
        if nrows == 0:
            t_seg = np.empty(0, dtype=np.float64)
            v_arr = np.empty(0, dtype=np.float64)
        else:
            kind, ff, occ = processed[out_i]
            occ_rows = occ[row_idx]
            if occ_rows.any():
                start = int(np.argmax(occ_rows))
                t_seg = t_arr[start:]
                rows_seg = row_idx[start:]
                if kind == "num":
                    v_arr = ff[rows_seg]
                    assert v_arr.dtype == np.float64
                    assert v_arr.shape == t_seg.shape
                    assert not bool(np.isnan(v_arr).any()), f"数值列 {name} 切片残留 NaN"
                else:
                    s_seg = ff[rows_seg]
                    v_arr, t_seg = _classify_fallback_segment(s_seg, t_seg)
            else:
                t_seg = np.empty(0, dtype=np.float64)
                v_arr = np.empty(0, dtype=np.float64)
        assert v_arr.shape == t_seg.shape, f"信号 {name} t/v 长度不一致"
        assert t_seg.ndim == 1 and t_seg.dtype == np.float64
        assert t_seg.size <= 1 or bool((np.diff(t_seg) > 0).all())
        series[name] = SignalSeries(name, t_seg, v_arr, source=abspath)
        catalog.append(
            SignalMeta(
                name=name,
                source=abspath,
                sample_count=int(t_seg.size),
                t_min=float(t_seg[0]) if t_seg.size else 0.0,
                t_max=float(t_seg[-1]) if t_seg.size else 0.0,
                **meta_kwargs(v_arr, name=name),
            )
        )
    assert len(series) == len(catalog) == len(data_cols)
    recording = Recording(file=abspath, format=fmt, catalog=catalog, series=series)
    LOG.info(
        "文本解析[arrow] %s(%s): %d 行 × %d 列 → %d 信号, %.2fs",
        os.path.basename(abspath), fmt, nrows, ncols, len(series),
        time.perf_counter() - t0,
    )
    return DataBundle([recording])


def open_text(path: str, fmt: str) -> DataBundle:
    """打开 CSV / ASCI 文本文件，返回单个 Recording 的 DataBundle（eager）。

    对外契约不变；PyArrow 是唯一解析引擎（缺失时抛明确的 ShiftScopeError）。
    文件头预读不足时读取全文定位编码/表头；遇到非法字节等解析异常时，
    以 errors="replace" 容错清洗后重试同一 Arrow 引擎。
    """
    try:
        import pyarrow  # noqa: F401
    except ImportError as exc:
        raise ShiftScopeError(
            "CSV/ASCI 解析需要 pyarrow，请安装 pyarrow>=14"
        ) from exc
    return _open_text_arrow(path, fmt)
