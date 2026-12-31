"""report.formatters —— 单元格值格式化规则（契约 §9）。

集中存放 None / float / int / str 的转换规则与显示宽度估算，
便于独立单元测试。渲染层不得在此重新计算任何业务数字。
"""

from __future__ import annotations

# None 的占位显示
NONE_PLACEHOLDER = "/"
# float 保留的小数位数上限（去尾零）
FLOAT_MAX_DECIMALS = 3
# 列宽上限（字符）
MAX_COLUMN_WIDTH = 40
# 列宽下限（字符）
MIN_COLUMN_WIDTH = 6
# 列宽留白
COLUMN_PADDING = 2


def format_cell(value: object) -> str | int | float:
    """把 StatTable 单元格的值转换为写入 xlsx 的形式。

    规则（契约 §9）：
    - None  -> "/"
    - float -> 最多 3 位小数（四舍五入，写回数值，尾零自然不显示）
    - int   -> 原样整数（bool 视为引擎已转字符串，原样写出）
    - str   -> 原样（长数字串保持字符串，绝不转科学计数）
    - 其他  -> str(value) 兜底
    """
    if value is None:
        return NONE_PLACEHOLDER
    if isinstance(value, bool):
        # 契约约定引擎已把布尔转成 "Y"/"N" 字符串；此处兜底原样写出
        return str(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return round(value, FLOAT_MAX_DECIMALS)
    if isinstance(value, str):
        return value
    return str(value)


def display_width(text: object) -> int:
    """估算文本显示宽度：中文等宽字符按 2 计，其余按 1 计。"""
    s = str(text)
    # 纯 ASCII 直接取长度，避免逐字符 Python 循环（大表列宽扫描的热路径）
    if s.isascii():
        return len(s)
    width = 0
    for ch in s:
        # 东亚宽字符（中文/全角）占 2 个半角宽度
        width += 2 if ord(ch) > 0x2E7F else 1
    return width


def column_width(values: list[object]) -> int:
    """按一列内容（表头+数据）估算自适应列宽，上下限截断。"""
    best = 0
    for v in values:
        best = max(best, display_width(v))
    return max(MIN_COLUMN_WIDTH, min(MAX_COLUMN_WIDTH, best + COLUMN_PADDING))
