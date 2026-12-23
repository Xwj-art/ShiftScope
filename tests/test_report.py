"""tests/test_report.py —— report 层（契约 §9）测试。

合成 AnalysisResult 导出 xlsx 后用 openpyxl 读回逐格断言，
禁止"以输出对输出"。
"""

from __future__ import annotations

import openpyxl
import pytest
from openpyxl.workbook.workbook import Workbook

from shiftscope.core.errors import ShiftScopeError
from shiftscope.core.events import AnalysisResult, StatTable, ValidationIssue
from shiftscope.report import XlsxExporter
from shiftscope.report import xlsx_exporter
from shiftscope.report.formatters import NONE_PLACEHOLDER, format_cell


def _make_result(tables: list[StatTable]) -> AnalysisResult:
    """合成最小 AnalysisResult（report 层只消费 stat_tables）。"""
    return AnalysisResult(
        events=[],
        segments=[],
        stat_tables=tables,
        issues=[],
        config_echo={},
    )


def _export_and_read(tmp_path, result: AnalysisResult):
    """导出到临时文件并读回 workbook。"""
    out = tmp_path / "out.xlsx"
    XlsxExporter().export(result, str(out))
    return openpyxl.load_workbook(out)


# ---------------------------------------------------------------------------
# ① 基本导出：None/float/int/str 混合 + 表头加粗 + 冻结首行
# ---------------------------------------------------------------------------


def test_export_mixed_values_and_header_style(tmp_path):
    table1 = StatTable(
        name="换挡事件",
        columns=["序号", "时长(ms)", "说明", "缺失"],
        rows=[
            [1, 3.14159265, "正常", None],
            [2, 500.0, "Y", None],
        ],
    )
    table2 = StatTable(
        name="数据校验",
        columns=["级别", "代码"],
        rows=[["WARN", "SHORT_EVENT"]],
    )
    wb = _export_and_read(tmp_path, _make_result([table1, table2]))

    # sheet 顺序与 stat_tables 一致
    assert wb.sheetnames == ["换挡事件", "数据校验"]

    ws = wb["换挡事件"]
    # None -> "/"
    assert ws.cell(row=2, column=4).value == NONE_PLACEHOLDER == "/"
    assert ws.cell(row=3, column=4).value == "/"
    # float -> 最多 3 位小数
    assert ws.cell(row=2, column=2).value == pytest.approx(3.142)
    # float 去尾零：500.0 -> 500
    assert ws.cell(row=3, column=2).value == pytest.approx(500.0)
    # int 原样
    assert ws.cell(row=2, column=1).value == 1
    # str 原样
    assert ws.cell(row=3, column=3).value == "Y"
    # 表头加粗
    for col in range(1, 5):
        assert ws.cell(row=1, column=col).font.bold is True
    # 冻结首行
    assert ws.freeze_panes == "A2"


def test_format_cell_rules():
    """格式化规则单测（None/float/int/str）。"""
    assert format_cell(None) == "/"
    assert format_cell(3.14159265) == pytest.approx(3.142)
    assert format_cell(0.0004) == pytest.approx(0.0)  # 超出 3 位小数舍去
    assert format_cell(2.0) == pytest.approx(2.0)
    assert format_cell(7) == 7 and isinstance(format_cell(7), int)
    assert format_cell("进档") == "进档"


# ---------------------------------------------------------------------------
# ② sheet 名超 31 字符截断
# ---------------------------------------------------------------------------


def test_sheet_name_truncated_to_31_chars(tmp_path):
    long_name = "过程时长汇总" + "X" * 40  # 远超 31 字符
    result = _make_result(
        [StatTable(name=long_name, columns=["a"], rows=[[1]])]
    )
    wb = _export_and_read(tmp_path, result)
    assert len(wb.sheetnames) == 1
    assert wb.sheetnames[0] == long_name[:31]
    assert len(wb.sheetnames[0]) == 31


def test_duplicate_sheet_names_get_suffix(tmp_path):
    # 截断后重名的两张表应加后缀区分
    name = "N" * 40
    tables = [
        StatTable(name=name, columns=["a"], rows=[[1]]),
        StatTable(name=name, columns=["a"], rows=[[2]]),
    ]
    wb = _export_and_read(tmp_path, _make_result(tables))
    assert len(wb.sheetnames) == 2
    assert wb.sheetnames[0] != wb.sheetnames[1]
    assert all(len(n) <= 31 for n in wb.sheetnames)


# ---------------------------------------------------------------------------
# ③ 行数超 _MAX_ROWS 拆分（monkeypatch 成小值验证）
# ---------------------------------------------------------------------------


def test_row_split_by_max_rows(tmp_path, monkeypatch):
    # 阈值压到 8 行：每页 = 表头 1 + 数据 5 + 备注预留 2
    monkeypatch.setattr(xlsx_exporter, "_MAX_ROWS", 8)
    table = StatTable(
        name="状态分段",
        columns=["通道", "值"],
        rows=[["桥", i] for i in range(12)],
        note="原始备注",
    )
    wb = _export_and_read(tmp_path, _make_result([table]))

    # 12 行数据，每页容量 8-3=5 行 -> 3 页
    assert wb.sheetnames == ["状态分段", "状态分段_2", "状态分段_3"]

    # 数据连续且不丢不重
    collected: list[int] = []
    for name in wb.sheetnames:
        ws = wb[name]
        assert ws.cell(row=1, column=1).value == "通道"  # 每页都有表头
        assert ws.freeze_panes == "A2"
        row = 2
        while isinstance(ws.cell(row=row, column=2).value, int):
            collected.append(ws.cell(row=row, column=2).value)
            row += 1
    assert collected == list(range(12))

    # 第二张表的 note 说明拆分
    ws2 = wb["状态分段_2"]
    note_values = [
        ws2.cell(row=r, column=1).value for r in range(1, ws2.max_row + 1)
    ]
    assert any(
        isinstance(v, str) and "拆分" in v and "第 2/3 页" in v
        for v in note_values
    )


# ---------------------------------------------------------------------------
# ④ 输出文件被占用 -> ShiftScopeError
# ---------------------------------------------------------------------------


def test_permission_error_wrapped(tmp_path, monkeypatch):
    """独占锁在部分平台拿不到，直接 monkeypatch save 抛 PermissionError 验证转换。"""

    def _raise_permission(self, filename, *args, **kwargs):
        raise PermissionError(13, "Permission denied", str(filename))

    monkeypatch.setattr(Workbook, "save", _raise_permission)

    out = tmp_path / "locked.xlsx"
    out.write_bytes(b"placeholder")  # 文件已存在
    result = _make_result([StatTable(name="t", columns=["a"], rows=[[1]])])
    with pytest.raises(ShiftScopeError, match="输出文件被占用"):
        XlsxExporter().export(result, str(out))


# ---------------------------------------------------------------------------
# ⑤ 长数字字符串保持字符串（不转科学计数）
# ---------------------------------------------------------------------------


def test_long_digit_string_stays_string(tmp_path):
    long_digits = "123456789012345678901234567890"
    table = StatTable(
        name="文件清单",
        columns=["文件", "样本数"],
        rows=[["a.csv", long_digits]],
    )
    wb = _export_and_read(tmp_path, _make_result([table]))
    value = wb["文件清单"].cell(row=2, column=2).value
    assert isinstance(value, str)
    assert value == long_digits


# ---------------------------------------------------------------------------
# ⑥ 校验问题随 xlsx 导出
# ---------------------------------------------------------------------------


def test_export_validation_issues_sheet(tmp_path):
    result = _make_result([StatTable(name="换挡事件", columns=["序号"], rows=[[1]])])
    result.issues = [
        ValidationIssue("SHORT_EVENT", "WARN", "事件过短", {"file": "a.dat"}),
        ValidationIssue("STRING_ENUM", "INFO", "字符串枚举", {"signal": "St"}),
    ]
    wb = _export_and_read(tmp_path, result)
    assert "校验问题" in wb.sheetnames
    ws = wb["校验问题"]
    assert [ws.cell(row=1, column=c).value for c in range(1, 5)] == [
        "级别", "代码", "消息", "详情"
    ]
    assert ws.cell(row=2, column=1).value == "WARN"
    assert ws.cell(row=2, column=2).value == "SHORT_EVENT"
    assert ws.cell(row=2, column=4).value == "file=a.dat"
    assert ws.cell(row=3, column=2).value == "STRING_ENUM"
