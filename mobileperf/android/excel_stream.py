"""把原生生成的行和曲线缓存接到现有工作簿，临时文件均归本次报告目录所有。"""

from __future__ import annotations

import shutil
import tempfile
import zipfile
from codecs import StreamReaderWriter
from collections.abc import Sequence
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import IO, TYPE_CHECKING, BinaryIO, TextIO

from mobileperf.extlib.xlsxwriter.chart_line import ChartLine
from mobileperf.extlib.xlsxwriter.workbook import Workbook
from mobileperf.extlib.xlsxwriter.worksheet import Worksheet

if TYPE_CHECKING:
    from _adblab_native import ReportLink, ReportReader, ReportSeries


def _xml_file(handle: TextIO | StreamReaderWriter | None) -> TextIO | StreamReaderWriter:
    """工作簿使用带 UTF-8 编码的二进制暂存文件，tell 返回字节偏移。"""
    if handle is None:
        raise RuntimeError("性能报告的 XML 文件尚未打开。")
    return handle


def _copy_xml(path: Path, target: IO[bytes]) -> None:
    """将已编码的 UTF-8 片段原样写入工作簿，不拼接临时整表或转换换行符。"""
    with path.open("rb") as source:
        shutil.copyfileobj(source, target, length=256 * 1024)


def _write_member(
    archive: zipfile.ZipFile, name: str, template: Path,
    inserts: Sequence[tuple[int, Path]], allow_zip64: bool,
) -> None:
    """按 UTF-8 文件的字节偏移合并，不将表格载入内存。保留标准库对超大成员的限制。"""
    size = template.stat().st_size + sum(path.stat().st_size for _, path in inserts)
    large = size * 1.05 > zipfile.ZIP64_LIMIT
    if large and not allow_zip64:
        raise zipfile.LargeZipFile("工作表或图表超过 ZIP 文件大小上限。")
    with template.open("rb") as source, archive.open(name, "w", force_zip64=large) as target:
        for offset, part in inserts:
            remaining = offset - source.tell()
            if remaining < 0:
                raise ValueError("报告 XML 片段顺序错误。")
            while remaining:
                chunk = source.read(min(256 * 1024, remaining))
                if not chunk:
                    raise ValueError("报告 XML 结构不完整。")
                target.write(chunk)
                remaining -= len(chunk)
            _copy_xml(part, target)
        shutil.copyfileobj(source, target, length=256 * 1024)
    # 同一个时间轴可被多条曲线引用，整个成员写完并关闭后才能移除。
    template.unlink()
    for part in {path for _, path in inserts}:
        part.unlink()


@dataclass(frozen=True, slots=True)
class _Column:
    path: Path
    count: int
    text: bool
    numeric_path: Path | None


class _LineChart(ChartLine):
    """按片段输出缓存，系列名、标题和图表结构由工作簿管理。"""

    def _get_data_type(self, data):
        if isinstance(data, _Column):
            return "str" if data.text else "num"
        return super()._get_data_type(data)

    def _assemble_xml_file(self):
        self._insertions: list[tuple[int, Path]] = []
        super()._assemble_xml_file()

    def _write_num_cache(self, data):
        if not isinstance(data, _Column):
            return super()._write_num_cache(data)
        self._xml_start_tag("c:numCache")
        self._write_format_code("General")
        self._write_pt_count(data.count)
        self._insertions.append((_xml_file(self.fh).tell(), data.numeric_path or data.path))
        self._xml_end_tag("c:numCache")

    def _write_str_cache(self, data):
        if not isinstance(data, _Column):
            return super()._write_str_cache(data)
        self._xml_start_tag("c:strCache")
        self._write_pt_count(data.count)
        self._insertions.append((_xml_file(self.fh).tell(), data.path))
        self._xml_end_tag("c:strCache")


class ReportWorkbook(Workbook):
    line_chart_class = _LineChart

    def __init__(self, filename, options):
        super().__init__(filename, options)
        self._fragments = ExitStack()

    def sheet_directory(self) -> Path:
        """每张表独占暂存目录。无图表时剩余片段随工作簿关闭清理。"""
        # 独立导出没有外层报告目录，未完成的工作簿也须能归还暂存空间。
        return Path(self._fragments.enter_context(tempfile.TemporaryDirectory(dir=self.tmpdir)))

    def _write_package_files(self, xlsx_file, xml_files):
        """沿用工作簿的样式与关系生成顺序，仅在封装时合入行和曲线缓存。"""
        inserts = {
            _xml_file(part.fh).name: part._insertions
            for part in [*self.worksheets(), *self.charts]
            if isinstance(part, (StreamSheet, _LineChart)) and part._insertions
        }
        for member in xml_files:
            filename, name, _ = member
            parts = inserts.pop(filename, None)
            if parts:
                _write_member(xlsx_file, name, Path(filename), parts, self.allow_zip64)
            else:
                super()._write_package_files(xlsx_file, [member])
        if inserts:
            raise ValueError("报告存在未封装的数据片段。")

    def link_style(self) -> int:
        """工作簿只使用默认格式时，首个非默认样式编号为 1。无链接时不登记多余格式。"""
        if not self.xf_format_indices:
            return 1
        return self.get_default_url_format()._get_xf_index()

    def discard(self):
        """任意一张表失败后整个工作簿作废，立即回收各表的片段。"""
        self._fragments.close()

    def close(self):
        with self._fragments:
            sheets = self.worksheets()
            # 含公式或链接的报告保留原压缩级别，避免改用内联字符串后文件明显变大。
            if sheets and all(isinstance(s, StreamSheet) and not s.formulas and not s.hlink_count
                              for s in sheets):
                self.zip_compresslevel = 2
            super().close()


class StreamSheet(Worksheet):
    """写入工作表结构并记录数据起点，归档前无需创建第二份完整 XML。"""

    formulas: int
    has_samples: bool
    row_count: int
    column_count: int
    series: list[ReportSeries]
    _insertions: Sequence[tuple[int, Path]] = ()
    row_path: Path
    caches: dict[int, _Column]

    def _write_rows(self):
        self._insertions = [(_xml_file(self.fh).tell(), self.row_path)]


_CHUNK_CHARS = 64 * 1024
_OPEN_COLUMN_LIMIT = 48


def _write_fragments(
    row_path: Path, reader: ReportReader, source: TextIO,
) -> tuple[int, list[ReportLink]]:
    """超宽表额外的列逐批短开。返回前关闭全部句柄，允许 Windows 读取或清理。"""
    streams: dict[int, BinaryIO] = {}
    links: list[ReportLink] = []
    count = 0
    with ExitStack() as stack:
        output = stack.enter_context(row_path.open("wb"))
        while True:
            chunk = source.read(_CHUNK_CHARS)
            for xml, points, relations, rows in reader.feed(chunk, eof=not chunk):
                output.write(xml)
                count += rows
                links.extend(relations)
                for slot, data in enumerate(points):
                    if not data:
                        continue
                    if slot not in streams:
                        path = row_path.parent / f"column-{slot}.xml"
                        if len(streams) >= _OPEN_COLUMN_LIMIT:
                            with path.open("ab") as part:
                                part.write(data)
                            continue
                        streams[slot] = stack.enter_context(path.open("wb"))
                    streams[slot].write(data)
            if not chunk:
                break
    return count, links


def write_sheet(
    workbook: ReportWorkbook, name: str, reader: ReportReader, source: TextIO, link_style: int,
) -> StreamSheet:
    """在原生读取器确认 EOF 后一次登记工作表、图表索引和链接，不重新读取 CSV。"""
    folder = workbook.sheet_directory()
    row_path = folder / "rows.xml"
    count, links = _write_fragments(row_path, reader, source)
    rows, columns, widths, series, slots, bounds, samples, text_axis, formulas = reader.summary()
    if rows != count:
        raise RuntimeError("报告行块不完整，已保留 CSV。")
    sheet = workbook.add_worksheet(name, worksheet_class=StreamSheet)
    if not isinstance(sheet, StreamSheet):
        raise RuntimeError("性能报告工作表创建失败。")
    sheet.row_path = row_path
    sheet.formulas = formulas
    sheet.has_samples = samples
    sheet.row_count, sheet.column_count = rows, columns
    sheet.series = series
    if links and workbook.get_default_url_format()._get_xf_index() != link_style:
        raise RuntimeError("工作簿链接样式与原生编码不一致。")
    parts = {}
    for slot, column in enumerate(slots):
        path = folder / f"column-{slot}.xml"
        # 有表头且整列缺样时仍须提交正确点数的空缓存。
        if not path.exists():
            path.touch(exist_ok=False)
        parts[column] = path
    sheet.caches = {
        col: _Column(path, rows - 1, col == 0 and text_axis, parts.get(None) if col == 0 else None)
        for col, path in parts.items() if col is not None
    }
    if bounds is not None:
        sheet._check_dimensions(bounds[0], bounds[1])
        sheet._check_dimensions(bounds[2], bounds[3])
    for column, width in enumerate(widths):
        if sheet.set_column(column, column, width):
            raise ValueError("width", column + 1)
    for row, column, kind, url, location in links:
        sheet.hyperlinks[row][column] = {
            "link_type": kind, "url": url, "str": location, "tip": None,
        }
    sheet.hlink_count = len(links)
    return sheet
