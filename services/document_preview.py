"""从 Office Open XML 的固定本地部件提取有界的只读文字，不解释公式或外部关系。"""

from __future__ import annotations

import io
import re
import tempfile
from collections.abc import Callable, Iterable, Iterator
from xml.etree import ElementTree as ET
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile
from zlib import error as ZlibError

from utils.archive import validate_zip_archive

MAX_DOCUMENT_BYTES = 16 * 1024 * 1024
MAX_XML_BYTES = 8 * 1024 * 1024
MAX_TEXT = 128 * 1024
MAX_LINES = 4096
OFFICE_TYPES = {"docx", "xlsx", "pptx"}


class _BoundedTree:
    """检查整份 XML。工作表只在完整的一行之内构建树，其余部件按原层级读取。"""

    def __init__(self, target: ET.TreeBuilder | Callable[[ET.Element], bool]):
        self.depth = self.nodes = self._start = 0
        self._row = None if isinstance(target, ET.TreeBuilder) else target
        self._tree = target if isinstance(target, ET.TreeBuilder) else None

    def doctype(self, *_):
        raise ValueError("不支持 DTD")

    def start(self, tag, attrs):
        self.depth += 1
        self.nodes += 1
        if self.depth > 96 or self.nodes > 200_000:
            raise ValueError("文档层次或节点数超限")
        local = tag.rpartition("}")[2]
        if self._tree is None:
            if self._row is None or local != "row":
                return
            self._tree = ET.TreeBuilder()
            self._start = self.depth
        self._tree.start(local, attrs)

    def data(self, text):
        if self._tree is not None:
            self._tree.data(text)

    def end(self, tag):
        if self._tree is not None:
            self._tree.end(tag.rpartition("}")[2])
            if self.depth == self._start and self._row is not None:
                if not self._row(self._tree.close()):
                    self._row = None
                self._tree = None
        self.depth -= 1


def _read(archive: ZipFile, name: str, cancelled: Callable[[], bool], target: _BoundedTree) -> None:
    if archive.getinfo(name).file_size > MAX_XML_BYTES:
        raise ValueError("文档部件过大")
    parser = ET.XMLParser(target=target)
    with archive.open(name) as part:
        while block := part.read(64 * 1024):
            if cancelled():
                raise InterruptedError
            parser.feed(block)
    parser.close()


def _xml(archive: ZipFile, name: str, cancelled: Callable[[], bool]) -> ET.Element:
    tree = ET.TreeBuilder()
    _read(archive, name, cancelled, _BoundedTree(tree))
    return tree.close()


def _paragraphs(root: ET.Element) -> Iterator[str]:
    separators = {"tab": "\t", "br": "\n", "cr": "\n"}
    for paragraph in root.iter("p"):
        yield "".join(
            (node.text or "") if node.tag == "t" else separators.get(node.tag, "")
            for node in paragraph.iter()
        )


_CELL = re.compile(r"([A-Z]{1,3})([1-9][0-9]{0,6})")


def _cell_text(item: ET.Element) -> str:
    """只读单元格正文和富文本。rPh 中的注音不能作为正文重复显示。"""
    return "".join(node.text or "" for node in item.findall("t") + item.findall("r/t"))


def _sheet(root: ET.Element, strings: list[str]) -> Iterator[str]:
    # 跳过的列仍留出制表符。只取现有单元格值，不计算公式或自动打开链接。
    for row in root.iter("row"):
        columns: list[str] = []
        size = 0
        row_id = row.get("r")
        for cell in row.iterfind("c"):
            if len(columns) >= 16_384:
                raise ValueError("无效列号")
            if (reference := cell.get("r")) is not None:
                address = _CELL.fullmatch(reference)
                if not address or int(address[2]) > 1_048_576:
                    raise ValueError("无效单元格坐标")
                if row_id is not None and row_id != address[2]:
                    raise ValueError("单元格行号与当前行不符")
                row_id = address[2]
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
                value = _cell_text(item) if (item := cell.find("is")) is not None else ""
            columns.append(value)
            size += len(value)
            if size > MAX_TEXT:
                break
        yield "\t".join(columns)


def _excerpt(archive: ZipFile, kind: str, cancelled: Callable[[], bool]) -> str:
    lines: list[str] = []
    remaining = MAX_TEXT
    clipped = False

    def write(blocks: Iterable[str]) -> bool:
        nonlocal remaining, clipped
        for block in blocks:
            if cancelled():
                raise InterruptedError
            # 单元格内的换行和段落换行同样占用显示行，省略号也计入上限。
            for line in re.split(r"\r\n?|[\n\u2028\u2029]", block, maxsplit=MAX_LINES):
                if len(lines) >= MAX_LINES or len(line) > remaining:
                    if len(lines) < MAX_LINES and remaining > 0:
                        lines.append(line[:remaining])
                    clipped = True
                    return False
                lines.append(line)
                remaining -= len(line) + 1
        return True

    strings: list[str] = []
    if kind == "xlsx" and "xl/sharedStrings.xml" in archive.namelist():
        shared = _xml(archive, "xl/sharedStrings.xml", cancelled)
        strings = [_cell_text(item) for item in shared.iter("si")]

    def include_row(row: ET.Element) -> bool:
        return write(_sheet(row, strings))

    if kind == "docx":
        write(_paragraphs(_xml(archive, "word/document.xml", cancelled)))
    else:
        prefix = "xl/worksheets/sheet" if kind == "xlsx" else "ppt/slides/slide"
        pages = re.compile(prefix + r"(\d{1,8})\.xml")
        parts = sorted((int(m[1]), p) for p in archive.namelist() if (m := pages.fullmatch(p)))
        for index, (_, name) in enumerate(parts):
            if clipped or (index and not write(("",))):
                break
            if kind == "xlsx":
                # 截断后仍读完当前部件，核对尾部结构、资源上限与 ZIP 完整性。
                _read(archive, name, cancelled, _BoundedTree(include_row))
            else:
                write(_paragraphs(_xml(archive, name, cancelled)))
    if not lines:
        raise ValueError("文档没有可预览的文字")
    text = "\n".join(lines)
    return text[:MAX_TEXT - 1] + "…" if clipped else text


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
            return _excerpt(archive, kind, cancelled)
    except (BadZipFile, KeyError, ET.ParseError, LookupError, ZlibError, EOFError) as exc:
        raise ValueError("无法读取文档") from exc
