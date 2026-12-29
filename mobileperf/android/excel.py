"""将性能采集 CSV 数据写入 Excel 工作簿并生成趋势图。"""

import csv
import math
import os
import re
import traceback
from itertools import chain

from core.native_backend import NativeBackend, native_backend
from mobileperf.android.excel_stream import ReportWorkbook, StreamSheet, _batches, write_sheet
from mobileperf.common.log import logger
from mobileperf.extlib import xlsxwriter

_INVALID_WORKSHEET_CHARS = re.compile(r"[\[\]:*?/\\]")
_WORKSHEET_NAME_LIMIT = 31
_MAX_COLUMN_WIDTH = 60
_MAX_SHEET_ROWS = 1_048_576
_MAX_SHEET_COLUMNS = 16_384
_MAX_CELL_CHARS = 32_767


class ReportError(RuntimeError):
    """表示采集数据已保留，但最终报告无法完整发布。"""


def _limit_error(kind: str, number: int) -> ReportError:
    if kind == "rows":
        return ReportError(f"Excel 工作表超过 {_MAX_SHEET_ROWS} 行（含表头），已保留 CSV。")
    if kind == "columns":
        return ReportError(f"Excel 第 {number} 行超过 {_MAX_SHEET_COLUMNS} 列，已保留 CSV。")
    if kind == "cell":
        return ReportError(
            f"Excel 第 {number} 行的单元格超过 {_MAX_CELL_CHARS} 个字符，已保留 CSV。"
        )
    return ReportError("Excel 报告无法读取 CSV，请检查字段长度和格式。")


def _checked_rows(stream, previous=0):
    """两种写入器在提交每批前共用同一边界，包含表头、空行和不等宽的记录。"""
    try:
        for number, row in enumerate(csv.reader(stream), previous + 1):
            if number > _MAX_SHEET_ROWS:
                raise _limit_error("rows", number)
            if len(row) > _MAX_SHEET_COLUMNS:
                raise _limit_error("columns", number)
            if max(map(len, row), default=0) > _MAX_CELL_CHARS:
                raise _limit_error("cell", number)
            yield row
    except csv.Error as exc:
        raise _limit_error("csv", 0) from exc


class _CsvTable:
    """两种写入器共用的列选择、有效指标判定和进程名称定位。"""

    def __init__(self, stream, fields):
        self._stream = stream
        first = next(_checked_rows(stream), None)
        self.headings = first or []
        self.rows = int(first is not None)
        self.indices = [
            i for field in fields for i, name in enumerate(self.headings) if name == field
        ]
        self.metrics = [
            i > 0 and (name not in ("package", "packagename", "pid") or name in fields)
            for i, name in enumerate(self.headings)
        ]
        self.columns = len(self.headings)
        self.packages: dict[int, tuple[int, str]] = {}
        self._missing = {
            i: name for i, name in enumerate(self.headings) if name in ("package", "packagename")
        }

    def __iter__(self):
        if not self.rows:
            return
        yield self.headings
        yield from self._records(self._stream)

    def _records(self, source):
        for line in _checked_rows(source, self.rows):
            if self._missing:
                # 各进程首次出现的行可能不同，不能借用相邻进程的名字。
                for col in tuple(self._missing):
                    if col < len(line) and line[col].strip() and line[col] != self.headings[col]:
                        self.packages[col] = (self.rows, line[col])
                        del self._missing[col]
            self.rows += 1
            self.columns = max(self.columns, len(line))
            yield line

    def _encode_records(self, records, backend, columns):
        for rows in _batches(records):
            yield backend.report_batch(self.rows - len(rows), rows, self.metrics, columns)

    def encoded_batches(self, backend: NativeBackend, columns: list[int]):
        """普通物理行直接编码。遇到引号时从当前记录起连同预读余量交还标准解析器。"""
        if not self.rows:
            return
        if not backend.use_csv_blocks:
            yield from self._encode_records(self, backend, columns)
            return
        yield backend.report_batch(0, [self.headings], self.metrics, columns)
        limits = (
            _MAX_SHEET_ROWS, _MAX_SHEET_COLUMNS, _MAX_CELL_CHARS, max(0, csv.field_size_limit()),
        )
        # readlines 在完整物理行处停止，只有最后一行可能超过本块的字符预算。
        while lines := self._stream.readlines(64 * 1024):
            offset = 0
            while offset < len(lines):
                try:
                    result = backend.report_csv_batch(
                        self.rows, lines[offset:offset + 1024], self.metrics, columns,
                        list(self._missing.items()), limits,
                    )
                except ValueError as exc:
                    if len(exc.args) != 2 or exc.args[0] not in ("rows", "columns", "cell", "csv"):
                        raise
                    raise _limit_error(*exc.args) from exc
                if result is None:
                    yield None
                    return
                batch, consumed, width, packages = result
                if not consumed:
                    source = chain(lines[offset:], self._stream)
                    yield from self._encode_records(self._records(source), backend, columns)
                    return
                for col, row, name in packages:
                    self.packages[col] = row, name
                    del self._missing[col]
                self.rows += consumed
                self.columns = max(self.columns, width)
                offset += consumed
                yield batch

    def set_widths(self, worksheet):
        for column, heading in enumerate(self.headings):
            # 时间戳固定为 19 个字符，避免被后面的指标列截断。
            width = max(21 if column == 0 else 10, len(heading) + 2)
            if column in self.packages:
                width = max(14, len(self.packages[column][1]) + 2)
            worksheet.set_column(column, column, min(width, _MAX_COLUMN_WIDTH))


class Excel:
    """封装工作簿、工作表名称归一化和趋势图生成。"""

    def __init__(self, excel_file, *, temp_directory=None):
        """由调用方持有输出流及可选临时目录，报告失败时仍能统一回收文件。"""
        self.excel_file = excel_file
        # 仅报告入口提供有明确清理责任的暂存目录，独立调用仍可直接写入文件。
        self._backend = native_backend() if temp_directory is not None else None
        workbook = ReportWorkbook if self._backend else xlsxwriter.Workbook
        self.workbook = workbook(excel_file, {"tmpdir": temp_directory})
        self.color_list = ["blue", "green", "red", "yellow", "purple"]
        self._worksheet_names = set()
        self.has_samples = False

    def _safe_sheet_name(self, sheet_name):
        """返回符合 Excel 限制且在当前工作簿内唯一的工作表名称。"""
        raw_name = str(sheet_name or "Sheet")
        clean_name = _INVALID_WORKSHEET_CHARS.sub("_", raw_name).strip("'").strip()
        base_name = (clean_name or "Sheet")[:_WORKSHEET_NAME_LIMIT]
        candidate = base_name
        suffix_index = 1

        while candidate.lower() in self._worksheet_names:
            suffix = f"_{suffix_index}"
            keep = _WORKSHEET_NAME_LIMIT - len(suffix)
            candidate = (
                f"{base_name[:keep]}{suffix}" if keep > 0 else suffix[-_WORKSHEET_NAME_LIMIT:]
            )
            suffix_index += 1

        self._worksheet_names.add(candidate.lower())
        if candidate != raw_name:
            logger.debug(f"worksheet name normalized: {raw_name} -> {candidate}")
        return candidate

    def save(self):
        """关闭工作簿并将内容保存到目标文件。"""
        try:
            self.workbook.close()
        except Exception as error:
            # 写 XML 中断时这些对象仍由工作簿持有，Windows 不能删除尚未关闭的文件。
            for member in (self.workbook, *self.workbook.worksheets(), *self.workbook.charts):
                if member.internal_fh and member.fh is not None and not member.fh.closed:
                    try:
                        member._xml_close()
                    except OSError as close_error:
                        error.add_note(f"关闭报告 XML 失败：{close_error}")
            # 清理封装栈中的暂存对象引用，保留原始异常与栈位置。
            traceback.clear_frames(error.__traceback__)
            raise

    def csv_to_xlsx(self, csv_file, sheet_name, x_axis, y_axis, y_fields=[]):
        """将 CSV 数据写入工作表，并为指定纵轴字段生成趋势图。

        ``csv_file`` 是 CSV 文件路径，``sheet_name`` 是图表名称，
        ``x_axis`` 和 ``y_axis`` 分别是坐标轴名称，``y_fields`` 是需要展示的字段列表。
        """
        filename = os.path.splitext(os.path.basename(csv_file))[0]
        logger.debug("filename:" + filename)
        worksheet_name = self._safe_sheet_name(filename)
        with open(csv_file, encoding="utf-8-sig", newline="") as stream:
            worksheet, table = self._write_table(stream, worksheet_name, y_fields)
        table.set_widths(worksheet)
        if table.columns <= 1 or table.rows <= 2 or not table.indices:
            return
        chart = self.workbook.add_chart({"type": "line"})
        if chart is None:
            raise RuntimeError("性能报告图表创建失败。")
        for ordinal, index in enumerate(table.indices, start=1):
            label = table.headings[index]
            name = [worksheet_name, 0, index]
            if label in ("pid", "pid_cpu%", "pid_pss(MB)"):
                package = index - 1
                if package > 0 and table.headings[package] == "pid":
                    package -= 1
                if package in table.packages:
                    row, label = table.packages[package]
                    name = [worksheet_name, row, package]
                else:
                    name = f"{label} #{ordinal}"
            options = {
                "name": name,
                "categories": [worksheet_name, 1, 0, table.rows - 1, 0],
                "values": [worksheet_name, 1, index, table.rows - 1, index],
                "line": {"color": self.color_list[index % len(self.color_list)]},
            }
            if isinstance(worksheet, StreamSheet):
                options["categories_data"] = worksheet.caches[0]
                options["values_data"] = worksheet.caches[index]
                if isinstance(name, list):
                    options["name_data"] = [
                        f"{float(label):.16g}" if self.is_number(label) else label
                    ]
            chart.add_series(options)
        chart.set_title({"name": sheet_name})
        chart.set_x_axis({"name": x_axis})
        chart.set_y_axis({"name": y_axis})
        # 窄表沿用 L3。最右侧放不下双倍宽图表时，优先放在数据下方，避免锚点越界。
        row, col = 2, max(11, table.columns + 1)
        if col + 16 >= _MAX_SHEET_COLUMNS:
            row, col = min(table.rows + 1, _MAX_SHEET_ROWS - 32), 11
        if worksheet.insert_chart(row, col, chart, {"x_scale": 2, "y_scale": 2}):
            raise ReportError("Excel 图表插入失败，已保留 CSV。")

    def _write_table(self, stream, name, fields):
        table = _CsvTable(stream, fields)
        if self._backend and isinstance(self.workbook, ReportWorkbook):
            result = write_sheet(self._backend, self.workbook, name, table)
            if result is not None:
                worksheet, samples = result
                self.has_samples |= samples
                return worksheet, table
            # 未向工作簿注册任何内容，用同一个输入句柄从表头重读特殊单元格。
            stream.seek(0)
            table = _CsvTable(stream, fields)

        worksheet = self.workbook.add_worksheet(name)
        for row, line in enumerate(table):
            for column, value in enumerate(line):
                numeric = self.is_number(value)
                if worksheet.write(row, column, float(value) if numeric else value):
                    raise ReportError(
                        f"Excel 第 {row + 1} 行第 {column + 1} 列未能完整写入，已保留 CSV。"
                    )
                if numeric and row and column < len(table.metrics) and table.metrics[column]:
                    self.has_samples = True
        return worksheet, table

    def is_number(self, s):
        """只允许写入器支持的有限数值，保留原始缺样标记。"""
        try:
            return math.isfinite(float(s))
        except ValueError:
            return False
