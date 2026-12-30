"""将性能采集 CSV 数据写入 Excel 工作簿并生成趋势图。"""

import csv
import os
import re
import traceback

from core.native_backend import native_backend
from mobileperf.android.excel_stream import ReportWorkbook, write_sheet
from mobileperf.common.log import logger

_INVALID_WORKSHEET_CHARS = re.compile(r"[\[\]:*?/\\]")
_WORKSHEET_NAME_LIMIT = 31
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
    if kind == "width":
        return ReportError(f"Excel 第 {number} 列未能完整写入，已保留 CSV。")
    if kind == "url":
        return ReportError(f"Excel 第 {number} 行的超链接无效或数量超限，已保留 CSV。")
    return ReportError("Excel 报告无法读取 CSV，请检查字段长度和格式。")


class Excel:
    """封装工作簿、工作表名称归一化和趋势图生成。"""

    def __init__(self, excel_file, *, temp_directory=None):
        """由调用方持有输出流及可选临时目录，报告失败时仍能统一回收文件。"""
        self.excel_file = excel_file
        self._backend = native_backend()
        self.workbook = ReportWorkbook(excel_file, {"tmpdir": temp_directory})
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

    def csv_to_xlsx(self, csv_file, sheet_name, x_axis, y_axis, y_fields=()):
        """将 CSV 数据写入工作表，并为指定纵轴字段生成趋势图。

        ``csv_file`` 是 CSV 文件路径，``sheet_name`` 是图表名称，
        ``x_axis`` 和 ``y_axis`` 分别是坐标轴名称，``y_fields`` 是需要展示的字段列表。
        """
        try:
            self._add_table(csv_file, sheet_name, x_axis, y_axis, y_fields)
        except BaseException:
            self.workbook.discard()
            raise

    def _add_table(self, csv_file, sheet_name, x_axis, y_axis, y_fields):
        worksheet_name = self._safe_sheet_name(os.path.splitext(os.path.basename(csv_file))[0])
        limits = (
            _MAX_SHEET_ROWS, _MAX_SHEET_COLUMNS, _MAX_CELL_CHARS, max(0, csv.field_size_limit()),
        )
        url_style = self.workbook.link_style()
        reader = self._backend.report_reader(list(y_fields), limits, url_style)
        with open(csv_file, encoding="utf-8-sig", newline="") as stream:
            try:
                worksheet = write_sheet(self.workbook, worksheet_name, reader, stream, url_style)
            except ValueError as exc:
                if len(exc.args) != 2 or exc.args[0] not in (
                    "rows", "columns", "cell", "csv", "url", "width",
                ):
                    raise
                raise _limit_error(*exc.args) from exc
        rows, columns = worksheet.row_count, worksheet.column_count
        self.has_samples |= worksheet.has_samples
        if columns <= 1 or rows <= 2 or not worksheet.series:
            return
        chart = self.workbook.add_chart({"type": "line"})
        if chart is None:
            raise RuntimeError("性能报告图表创建失败。")
        for index, location, label in worksheet.series:
            options = {
                "name": [worksheet_name, *location] if location else label,
                "categories": [worksheet_name, 1, 0, rows - 1, 0],
                "values": [worksheet_name, 1, index, rows - 1, index],
                "line": {"color": self.color_list[index % len(self.color_list)]},
                "categories_data": worksheet.caches[0],
                "values_data": worksheet.caches[index],
            }
            if location:
                options["name_data"] = [label]
            chart.add_series(options)
        chart.set_title({"name": sheet_name})
        chart.set_x_axis({"name": x_axis})
        chart.set_y_axis({"name": y_axis})
        # 窄表沿用 L3。最右侧放不下双倍宽图表时，优先放在数据下方，避免锚点越界。
        row, col = 2, max(11, columns + 1)
        if col + 16 >= _MAX_SHEET_COLUMNS:
            row, col = min(rows + 1, _MAX_SHEET_ROWS - 32), 11
        if worksheet.insert_chart(row, col, chart, {"x_scale": 2, "y_scale": 2}):
            raise ReportError("Excel 图表插入失败，已保留 CSV。")

    def is_number(self, s):
        """保留独立工作簿调用方的数值判定入口，与 CSV 编码共用有限值规则。"""
        return self._backend.report_reader.is_number(str(s))
