"""report.xlsx_exporter —— AnalysisResult -> xlsx（契约 §9）。

只依赖 core 与 openpyxl；渲染层不重新计算任何业务数字，
StatTable 给什么写什么。
"""

from __future__ import annotations

import re

from openpyxl import Workbook
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter

from shiftscope.core.errors import ShiftScopeError
from shiftscope.core.events import AnalysisResult, StatTable

from shiftscope.report.formatters import column_width, format_cell

# 单 sheet 行数上限（Excel 实际上限 1,048,576，留余量）
_MAX_ROWS = 1_048_000

# sheet 名最大长度（Excel 限制）
_SHEET_NAME_MAX = 31

# sheet 名非法字符（Excel 禁止）
_INVALID_SHEET_CHARS = re.compile(r"[\[\]\:\*\?\/\\]")

# 表头加粗字体
_HEADER_FONT = Font(bold=True)


class XlsxExporter:
    """把 AnalysisResult.stat_tables 逐表写成 xlsx 工作簿。"""

    def export(self, result: AnalysisResult, path: str) -> None:
        """按 stat_tables 顺序逐表写 sheet 并保存到 path。

        path 已存在且被占用（PermissionError）时抛 ShiftScopeError。
        绝不写任何输入数据文件路径，只写 path 指定的输出。
        """
        wb = Workbook()
        # 去掉默认空 sheet
        wb.remove(wb.active)

        used_names: set[str] = set()
        for table in result.stat_tables:
            self._write_table(wb, table, used_names)

        # 校验问题固定导出：用户无需再从状态栏逐条抄录
        if result.issues:
            name = self._unique_sheet_name("校验问题", "", used_names)
            ws = wb.create_sheet(title=name)
            headers = ["级别", "代码", "消息", "详情"]
            for col_idx, header in enumerate(headers, start=1):
                cell = ws.cell(row=1, column=col_idx, value=header)
                cell.font = _HEADER_FONT
            ws.freeze_panes = "A2"
            for row_idx, issue in enumerate(result.issues, start=2):
                detail = "; ".join(f"{k}={v}" for k, v in issue.context.items())
                ws.cell(row=row_idx, column=1, value=str(issue.level))
                ws.cell(row=row_idx, column=2, value=str(issue.code))
                ws.cell(row=row_idx, column=3, value=str(issue.message))
                ws.cell(row=row_idx, column=4, value=detail)
            for col_idx, width in enumerate((10, 22, 80, 48), start=1):
                ws.column_dimensions[get_column_letter(col_idx)].width = width

        # 空结果也保证工作簿可保存（至少一个可见 sheet）
        if not wb.sheetnames:
            wb.create_sheet("空结果")

        try:
            wb.save(path)
        except PermissionError as exc:
            raise ShiftScopeError(
                f"输出文件被占用，请先关闭后重试：{path}"
            ) from exc

    # ------------------------------------------------------------------
    # 内部实现
    # ------------------------------------------------------------------

    def _write_table(
        self, wb: Workbook, table: StatTable, used_names: set[str]
    ) -> None:
        """写一张 StatTable；行数超 _MAX_ROWS 时拆分成多个续页 sheet。"""
        # 估算整表占用行数：表头 1 行 + 数据行 + 备注（空行+备注行 共 2 行）
        note_rows = 2 if table.note else 0
        total_rows = 1 + len(table.rows) + note_rows

        if total_rows <= _MAX_ROWS:
            chunks = [table.rows]
        else:
            # 拆分时每页预留：表头 1 行 + 续页备注 2 行
            capacity = _MAX_ROWS - 3
            chunks = [
                table.rows[i : i + capacity]
                for i in range(0, len(table.rows), capacity)
            ]

        total_pages = len(chunks)
        for page, chunk in enumerate(chunks, start=1):
            if page == 1:
                suffix = ""
                note = table.note
            else:
                suffix = f"_{page}"
                split_note = f"行数超 {_MAX_ROWS} 行拆分：第 {page}/{total_pages} 页（续前页）"
                note = f"{table.note}；{split_note}" if table.note else split_note
            sheet_name = self._unique_sheet_name(table.name, suffix, used_names)
            ws = wb.create_sheet(title=sheet_name)
            self._fill_sheet(ws, table.columns, chunk, note)

    def _fill_sheet(
        self, ws, columns: list[str], rows: list[list], note: str
    ) -> None:
        """填充单个 sheet：表头加粗、冻结首行、格式化数据、自适应列宽。"""
        # 表头
        for col_idx, header in enumerate(columns, start=1):
            cell = ws.cell(row=1, column=col_idx, value=str(header))
            cell.font = _HEADER_FONT
        ws.freeze_panes = "A2"

        # 数据行（按列对齐；缺列补 None，多列截断，保持表结构整齐）
        formatted_rows: list[list[str | int | float]] = []
        for row in rows:
            padded = list(row[: len(columns)]) + [None] * (len(columns) - len(row))
            formatted_rows.append([format_cell(v) for v in padded])

        for row_idx, frow in enumerate(formatted_rows, start=2):
            for col_idx, value in enumerate(frow, start=1):
                ws.cell(row=row_idx, column=col_idx, value=value)

        # 备注：数据区下方空一行后写「备注：...」
        if note:
            note_row = 2 + len(formatted_rows) + 1
            ws.cell(row=note_row, column=1, value=f"备注：{note}")

        # 列宽自适应（表头 + 已格式化数据，上限在 formatters 中定义）
        for col_idx, header in enumerate(columns, start=1):
            values: list[object] = [str(header)]
            values.extend(r[col_idx - 1] for r in formatted_rows)
            ws.column_dimensions[get_column_letter(col_idx)].width = column_width(
                values
            )

    @staticmethod
    def _unique_sheet_name(name: str, suffix: str, used_names: set[str]) -> str:
        """生成合法且唯一的 sheet 名：清洗非法字符、超 31 字符截断、重名加后缀。"""
        base = _INVALID_SHEET_CHARS.sub("_", name).strip() or "表"
        # 先按「不含后缀」截断到 31 字符（契约：表名超长即截断）
        base = base[:_SHEET_NAME_MAX]

        candidate = f"{base[: _SHEET_NAME_MAX - len(suffix)]}{suffix}"
        if candidate not in used_names:
            used_names.add(candidate)
            return candidate

        # 重名：追加数字后缀直到唯一
        counter = 2
        while True:
            extra = f"_{counter}"
            candidate = f"{base[: _SHEET_NAME_MAX - len(extra)]}{extra}"
            if candidate not in used_names:
                used_names.add(candidate)
                return candidate
            counter += 1
