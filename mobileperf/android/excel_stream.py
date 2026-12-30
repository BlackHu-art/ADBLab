"""把原生生成的行和曲线缓存接到现有工作簿，临时文件均归本次报告目录所有。"""

from __future__ import annotations

import shutil
import tempfile
from codecs import StreamReaderWriter
from collections.abc import Iterable
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, TextIO

from core.native_backend import NativeBackend
from mobileperf.extlib.xlsxwriter.chart_line import ChartLine
from mobileperf.extlib.xlsxwriter.workbook import Workbook
from mobileperf.extlib.xlsxwriter.worksheet import Worksheet

if TYPE_CHECKING:
    from mobileperf.android.excel import _CsvTable


def _copy_xml(path: Path, target: TextIO | StreamReaderWriter | None) -> None:
    """不转换换行符。Windows 上先关闭暂存写句柄再打开文件读取。"""
    if target is None:
        raise RuntimeError("性能报告的 XML 文件尚未打开。")
    with path.open(encoding="utf-8", newline="") as source:
        shutil.copyfileobj(source, target, length=256 * 1024)


@dataclass(frozen=True, slots=True)
class _Column:
    path: Path
    count: int
    text: bool


class _LineChart(ChartLine):
    """仅替换大列缓存的写入，系列名、标题和兼容工作表继续使用原写入器。"""

    def _get_data_type(self, data):
        if isinstance(data, _Column):
            return "str" if data.text else "num"
        return super()._get_data_type(data)

    def _assemble_xml_file(self):
        super()._assemble_xml_file()
        # 时间轴由多条曲线共用，整张图完成后才能释放，避免与完整封装文件同时占用空间。
        for data in self.formula_data:
            if isinstance(data, _Column):
                data.path.unlink()

    def _write_num_cache(self, data):
        if not isinstance(data, _Column):
            return super()._write_num_cache(data)
        self._xml_start_tag("c:numCache")
        self._write_format_code("General")
        self._write_pt_count(data.count)
        _copy_xml(data.path, self.fh)
        self._xml_end_tag("c:numCache")

    def _write_str_cache(self, data):
        if not isinstance(data, _Column):
            return super()._write_str_cache(data)
        self._xml_start_tag("c:strCache")
        self._write_pt_count(data.count)
        _copy_xml(data.path, self.fh)
        self._xml_end_tag("c:strCache")


class ReportWorkbook(Workbook):
    line_chart_class = _LineChart

    def __init__(self, filename, options):
        super().__init__(filename, options)
        self._fragments = ExitStack()

    def sheet_directory(self) -> Path:
        """每张表独占暂存目录。无图表或提前回退的剩余片段随工作簿关闭清理。"""
        # 独立导出没有外层报告目录，未完成的工作簿也须能归还暂存空间。
        return Path(self._fragments.enter_context(tempfile.TemporaryDirectory(dir=self.tmpdir)))

    def close(self):
        with self._fragments:
            # 兼容表使用共享字符串，降低压缩等级会显著增大成品。仅全流式报告采用快速封装。
            sheets = self.worksheets()
            if sheets and all(isinstance(sheet, StreamSheet) for sheet in sheets):
                self.zip_compresslevel = 2
            super().close()


class StreamSheet(Worksheet):
    """表格和图表在同一批计算中生成，发布时按工作簿要求的顺序分别读回。"""

    row_path: Path
    caches: dict[int, _Column]

    def _write_rows(self):
        _copy_xml(self.row_path, self.fh)
        self.row_path.unlink()


def _batches(rows: Iterable[list[str]]):
    """同时限制行数、字段数及字符数，只允许单条完整记录超过批量预算。"""
    batch = []
    size = 0
    for row in rows:
        batch.append(row)
        size += sum(map(len, row)) + 16 * len(row)
        if len(batch) >= 1024 or size >= 256 * 1024:
            yield batch
            batch = []
            size = 0
    if batch:
        yield batch


def write_sheet(
    backend: NativeBackend, workbook: ReportWorkbook, name: str, table: _CsvTable,
) -> tuple[StreamSheet, bool] | None:
    """整表确认可写后再注册工作表。兼容输入可重读，磁盘或编码错误必须原样上抛。"""
    series = table.indices
    columns = list(dict.fromkeys([0, *series])) if series else []
    # 每列一份缓存，限制同时持有的文件数，避免超宽表耗尽进程可用句柄。
    if len(columns) > 64 or 0 in series:
        return None
    folder = workbook.sheet_directory()
    row_path = folder / "rows.xml"
    paths = [folder / f"column-{column}.xml" for column in columns]
    has_samples = text_axis = False
    bounds = None
    with ExitStack() as stack:
        output = stack.enter_context(row_path.open("w", encoding="utf-8", newline=""))
        caches = [stack.enter_context(path.open("w", encoding="utf-8", newline=""))
                  for path in paths]
        for result in table.encoded_batches(backend, columns):
            if result is None:
                # 回退时先关闭全部句柄，及时归还本表的暂存空间，避免两份大表同时占用磁盘。
                stack.close()
                for part in [row_path, *paths]:
                    part.unlink()
                return None
            xml, points, area, samples, strings = result
            output.write(xml)
            for stream, data in zip(caches, points, strict=True):
                stream.write(data)
            has_samples |= samples
            text_axis |= strings
            if area is not None:
                if bounds is None:
                    bounds = area
                else:
                    bounds = (bounds[0], min(bounds[1], area[1]), area[2], max(bounds[3], area[3]))

    sheet = workbook.add_worksheet(name, worksheet_class=StreamSheet)
    if not isinstance(sheet, StreamSheet):
        raise RuntimeError("性能报告工作表创建失败。")
    sheet.row_path = row_path
    sheet.caches = {
        col: _Column(path, table.rows - 1, col == 0 and text_axis)
        for col, path in zip(columns, paths, strict=True)
    }
    if bounds is not None:
        sheet._check_dimensions(bounds[0], bounds[1])
        sheet._check_dimensions(bounds[2], bounds[3])
    return sheet, has_samples
