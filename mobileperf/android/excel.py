"""将性能采集 CSV 数据写入 Excel 工作簿并生成趋势图。"""

import csv
import math
import os
import re
import traceback

from mobileperf.common.log import logger
from mobileperf.extlib import xlsxwriter

_INVALID_WORKSHEET_CHARS = re.compile(r"[\[\]:*?/\\]")
_WORKSHEET_NAME_LIMIT = 31
_MAX_COLUMN_WIDTH = 60


class Excel:
    """封装工作簿、工作表名称归一化和趋势图生成。"""

    def __init__(self, excel_file, *, temp_directory=None):
        """由调用方持有输出流及可选临时目录，报告失败时仍能统一回收文件。"""
        self.excel_file = excel_file
        self.workbook = xlsxwriter.Workbook(excel_file, {"tmpdir": temp_directory})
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
            # 旧版写入器异常栈持有未关闭的 ZIP；先释放退出栈中的局部引用，
            # 使句柄在调用方关闭输出流、清理临时目录前归还，仍保留原始异常与栈位置。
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
        worksheet = self.workbook.add_worksheet(worksheet_name)
        with open(csv_file, encoding="utf-8-sig", newline="") as f:
            read = csv.reader(f)
            row = 0
            headings = []
            columns = 0
            package_rows: dict[int, int] = {}
            missing_names: set[int] = set()
            for line in read:
                columns = max(columns, len(line))
                if row == 0:
                    headings = line
                    for column, heading in enumerate(headings):
                        if heading in ("package", "packagename"):
                            missing_names.add(column)
                        # 时间戳固定为 19 个字符，避免被后面的指标列截断。
                        width = max(21 if column == 0 else 10, len(heading) + 2)
                        worksheet.set_column(column, column, min(width, _MAX_COLUMN_WIDTH))
                elif missing_names:
                    # 各进程首次出现的行可能不同。只查找尚未取得名称的列，无需再读 CSV。
                    for column in tuple(missing_names):
                        if column >= len(line):
                            continue
                        if not line[column].strip() or line[column] == headings[column]:
                            continue
                        package_rows[column] = row
                        missing_names.remove(column)
                        width = min(max(14, len(line[column]) + 2), _MAX_COLUMN_WIDTH)
                        worksheet.set_column(column, column, width)
                for column, value in enumerate(line):
                    if not self.is_number(value):
                        worksheet.write(row, column, value)
                        continue
                    worksheet.write(row, column, float(value))
                    if row and 0 < column < len(headings):
                        # 只有实际指标才证明采样成功。进程号仅在 PID 变更表中本身就是指标。
                        heading = headings[column]
                        if heading not in ("package", "packagename", "pid") or heading in y_fields:
                            self.has_samples = True
                row = row + 1
        # 根据表头定位需要绘制的字段及系列名称。
        indices = [
            i for field in y_fields for i, heading in enumerate(headings) if heading == field
        ]
        if columns > 1 and row > 2 and indices:
            chart = self.workbook.add_chart({"type": "line"})
            if chart is None:
                raise RuntimeError("性能报告图表创建失败。")
            for ordinal, index in enumerate(indices, start=1):
                name = [worksheet_name, 0, index]
                if headings[index] in ("pid", "pid_cpu%", "pid_pss(MB)"):
                    # 相邻的 package、可选 pid 与指标为一组，缺列时不能借用下一个进程的名称。
                    package = index - 1
                    if package > 0 and headings[package] == "pid":
                        package -= 1
                    if package in package_rows:
                        name = [worksheet_name, package_rows[package], package]
                    else:
                        name = f"{headings[index]} #{ordinal}"
                chart.add_series(
                    {
                        "name": name,
                        "categories": [worksheet_name, 1, 0, row - 1, 0],
                        "values": [worksheet_name, 1, index, row - 1, index],
                        "line": {"color": self.color_list[index % len(self.color_list)]},
                    }
                )
            chart.set_title({"name": sheet_name})
            chart.set_x_axis({"name": x_axis})
            chart.set_y_axis({"name": y_axis})
            # 窄表沿用 L3，宽表在最后一列之外留一格空隙。
            worksheet.insert_chart(2, max(11, columns + 1), chart, {"x_scale": 2, "y_scale": 2})

    def is_number(self, s):
        """只允许写入器支持的有限数值，保留原始缺样标记。"""
        try:
            return math.isfinite(float(s))
        except ValueError:
            return False
