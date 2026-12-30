"""从 Office Open XML 的固定本地部件提取有界的只读文字，不解释公式或外部关系。"""

from __future__ import annotations

import io
import re
import tempfile
from collections.abc import Callable, Iterator
from xml.etree import ElementTree as ET
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile
from zlib import error as ZlibError

from utils.archive import validate_zip_archive

MAX_DOCUMENT_BYTES = 16 * 1024 * 1024
MAX_XML_BYTES = 8 * 1024 * 1024
MAX_TEXT = 128 * 1024
MAX_LINES = 4096
OFFICE_TYPES = {"docx", "xlsx", "pptx"}


class _BoundedTree(ET.TreeBuilder):
    """限制单个 XML 的深度和节点数，在解析器展开实体之前拒绝 DTD。"""

    def __init__(self):
        super().__init__()
        self.depth = self.nodes = 0

    def doctype(self, *_):
        raise ValueError("不支持 DTD")

    def start(self, tag, attrs):
        self.depth += 1
        self.nodes += 1
        if self.depth > 96 or self.nodes > 200_000:
            raise ValueError("文档层次或节点数超限")
        return super().start(tag.rsplit("}", 1)[-1], attrs)

    def end(self, tag):
        self.depth -= 1
        return super().end(tag.rsplit("}", 1)[-1])


def _xml(archive: ZipFile, name: str, cancelled: Callable[[], bool]) -> ET.Element:
    if archive.getinfo(name).file_size > MAX_XML_BYTES:
        raise ValueError("文档部件过大")
    parser = ET.XMLParser(target=_BoundedTree())
    with archive.open(name) as part:
        while block := part.read(64 * 1024):
            if cancelled():
                raise InterruptedError
            parser.feed(block)
    return parser.close()


def _paragraphs(root: ET.Element) -> Iterator[str]:
    separators = {"tab": "\t", "br": "\n", "cr": "\n"}
    for paragraph in root.iter("p"):
        yield "".join(
            (node.text or "") if node.tag == "t" else separators.get(node.tag, "")
            for node in paragraph.iter()
        )


def _sheet(root: ET.Element, strings: list[str]) -> Iterator[str]:
    # 跳过的列仍留出制表符。只取现有单元格值，不计算公式或自动打开链接。
    for row in root.iter("row"):
        columns: list[str] = []
        size = 0
        for cell in row.iterfind("c"):
            address = re.fullmatch(r"([A-Z]{1,3})[0-9]+", cell.get("r", ""))
            if address:
                column = 0
                for digit in address[1]:
                    column = column * 26 + ord(digit) - 64
                if column > 16_384 or column <= len(columns):
                    raise ValueError("无效列号")
                columns.extend([""] * (column - len(columns) - 1))
            value = cell.findtext("v") or ""
            if cell.get("t") == "s" and value:
                if not value.isdecimal() or int(value) >= len(strings):
                    raise ValueError("无效共享文本")
                value = strings[int(value)]
            elif cell.get("t") == "inlineStr":
                value = "".join(t.text or "" for t in cell.iter("t"))
            columns.append(value)
            size += len(value)
            if size > MAX_TEXT:
                break
        yield "\t".join(columns)


def _lines(archive: ZipFile, kind: str, cancelled: Callable[[], bool]) -> Iterator[str]:
    if kind == "docx":
        yield from _paragraphs(_xml(archive, "word/document.xml", cancelled))
        return
    strings = []
    if kind == "xlsx" and "xl/sharedStrings.xml" in archive.namelist():
        shared = _xml(archive, "xl/sharedStrings.xml", cancelled)
        strings = ["".join(t.text or "" for t in item.iter("t")) for item in shared.iter("si")]
    prefix = "xl/worksheets/sheet" if kind == "xlsx" else "ppt/slides/slide"
    pages = re.compile(prefix + r"(\d{1,8})\.xml")
    parts = sorted((int(m[1]), name) for name in archive.namelist() if (m := pages.fullmatch(name)))
    for index, (_, name) in enumerate(parts):
        if index:
            yield ""
        root = _xml(archive, name, cancelled)
        yield from _sheet(root, strings) if kind == "xlsx" else _paragraphs(root)


def office_text(
    data: bytes, kind: str, *, cancelled: Callable[[], bool] = lambda: False,
) -> str:
    """只打开固定 XML 部件。截断提示属于只读显示，绝不能当作原文写回。"""
    if cancelled():
        raise InterruptedError
    if len(data) > MAX_DOCUMENT_BYTES or kind not in OFFICE_TYPES:
        raise ValueError("不支持的文档大小或格式")
    try:
        with ZipFile(io.BytesIO(data)) as archive:
            parts = archive.infolist()
            if (len(parts) > 2048 or len(set(archive.namelist())) != len(parts)
                    or sum(p.file_size for p in parts) > 64 * 1024 * 1024):
                raise ValueError("文档条目超限或重复")
            if any(p.flag_bits & 1 or p.compress_type not in (ZIP_DEFLATED, ZIP_STORED)
                   or p.filename.lower().endswith("vbaproject.bin") for p in parts):
                raise ValueError("不支持加密、宏或特殊压缩方式")
            with tempfile.TemporaryDirectory(prefix="adblab-doc-") as directory:
                validate_zip_archive(archive, directory)
            lines = []
            remaining = MAX_TEXT
            for block in _lines(archive, kind, cancelled):
                if cancelled():
                    raise InterruptedError
                # 段内换行与表格单元格的换行同样计入显示行数。省略号也占一个字符。
                for line in re.split(r"\r\n?|[\n\u2028\u2029]", block, maxsplit=MAX_LINES):
                    if len(lines) >= MAX_LINES or len(line) > remaining:
                        if len(lines) < MAX_LINES and remaining > 0:
                            lines.append(line[:remaining])
                        return "\n".join(lines)[:MAX_TEXT - 1] + "…"
                    lines.append(line)
                    remaining -= len(line) + 1
            if not lines:
                raise ValueError("文档没有可预览的文字")
            return "\n".join(lines)
    except (BadZipFile, KeyError, ET.ParseError, LookupError, ZlibError, EOFError) as exc:
        raise ValueError("无法读取文档") from exc
