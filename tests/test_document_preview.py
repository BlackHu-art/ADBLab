"""只读文档预览使用本地合成数据，不解析关系或运行设备命令。"""

import io
import re
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import pytest


def _office(parts):
    data = io.BytesIO()
    with ZipFile(data, "w") as archive:
        for path, value in parts.items():
            archive.writestr(path, value)
    return data.getvalue()


def test_document_text_uses_only_local_content_and_cached_values():
    from services.document_preview import office_text

    word = _office({
        "word/document.xml": '<w:document xmlns:w="w"><w:p><w:r><w:t>你好</w:t>'
                             '<w:tab/><w:t>ab</w:t></w:r></w:p><w:tbl><w:p>'
                             '<w:t>cd</w:t></w:p></w:tbl></w:document>',
        "word/_rels/document.xml.rels": "not read",
    })
    assert office_text(word, "docx") == "你好\tab\ncd"
    slides = _office({
        f"ppt/slides/slide{i}.xml": f"<s><p><t>{i}</t><t> 页</t></p></s>" for i in (10, 2)
    })
    assert office_text(slides, "pptx").splitlines() == ["2 页", "", "10 页"]
    sheet = _office({
        "xl/sharedStrings.xml": "<sst><si><r><t>A</t></r><r><t>B</t></r></si></sst>",
        "xl/worksheets/sheet1.xml": (
            '<worksheet><sheetData><row><c r="A1" t="s"><v>0</v></c>'
            '<c r="C1" t="inlineStr"><is><t>中文</t></is></c>'
            '<c r="D1"><f>EXTERNAL(1)</f><v>0</v></c></row></sheetData></worksheet>'
        ),
    })
    assert office_text(sheet, "xlsx") == "AB\t\t中文\t0"


@pytest.mark.parametrize("additions", [
    {"../outside": "x"}, {"word/vbaProject.bin": "macro"}, {"word/document.xml": "<bad>"},
    {"word/document.xml": '<!DOCTYPE p [<!ENTITY e "x">]><p><t>&e;</t></p>'},
    {"word/document.xml": "<p>" * 128 + "</p>" * 128},
])
def test_office_rejects_untrusted_or_invalid_parts(additions):
    from services.document_preview import office_text

    with pytest.raises(ValueError):
        office_text(_office({"word/document.xml": "<p><t>ok</t></p>", **additions}), "docx")


def test_office_refuses_excess_data_and_cancelled_read(monkeypatch):
    from services import document_preview as docs

    data = _office({"word/document.xml": "<p><t>text</t></p>"})
    with pytest.raises(InterruptedError):
        docs.office_text(data, "docx", cancelled=lambda: True)
    monkeypatch.setattr(docs, "MAX_XML_BYTES", 12)
    with pytest.raises(ValueError):
        docs.office_text(data, "docx")
    with pytest.raises(ValueError):
        docs.office_text(b"corrupt", "docx")


def test_office_excerpt_counts_embedded_breaks_and_truncation_mark():
    from services.document_preview import MAX_TEXT, office_text

    def show(body):
        document = _office({"word/document.xml": f"<body>{body}</body>"})
        return office_text(document, "docx")

    assert show("<p><t>" + "文" * MAX_TEXT + "</t></p>") == "文" * MAX_TEXT
    assert show("<p><t>" + "文" * (MAX_TEXT + 1) + "</t></p>") == "文" * (MAX_TEXT - 1) + "…"
    assert show("<p><t>行</t></p>" * 4096) == "行\n" * 4095 + "行"
    assert show("<p><t>行</t></p>" * 4097) == "行\n" * 4095 + "行…"
    assert show("<p>" + "<br/>" * 4096 + "<t>尾</t></p>") == "\n" * 4095 + "…"


def test_worksheet_releases_rows_and_still_checks_the_tail(monkeypatch):
    from services import document_preview as docs

    monkeypatch.setattr(docs, "MAX_LINES", 3)
    rows = []
    parse = docs._sheet

    def observe(root, strings):
        rows.append(root.tag)
        yield from parse(root, strings)

    monkeypatch.setattr(docs, "_sheet", observe)
    body = (
        '<worksheet xmlns="urn:test"><sheetData>'
        '<row><c r="A1"><v>0</v></c><c r="C1" t="inlineStr"><is><t>X\nY</t></is></c></row>'
        '<row><c r="B2"><v>7</v></c></row><row/><row/></sheetData>'
    )
    tail = " " * 131072 + "</worksheet>"

    def data(suffix):
        return _office({"xl/worksheets/sheet1.xml": body + suffix})

    assert docs.office_text(data(tail), "xlsx") == "0\t\tX\nY\n\t7…"
    assert rows == ["row"] * 3
    for invalid in ("</broken>", "<a>" * 98 + "</a>" * 98 + tail, "<v/>" * 200000 + tail):
        with pytest.raises(ValueError):
            docs.office_text(data(invalid), "xlsx")
    # 只改变尾部空白，XML 仍合法。归档不能因摘录已满而跳过 CRC。
    corrupt = data(tail).replace(b" </worksheet>", b"\t</worksheet>", 1)
    with pytest.raises(ValueError):
        docs.office_text(corrupt, "xlsx")
    rows.clear()
    # 第三行在预览达到上限时触发一次检查，后续只剩 XML 尾部可供读取。
    checks = iter([False, True])
    with pytest.raises(InterruptedError):
        docs.office_text(
            data(tail), "xlsx", cancelled=lambda: len(rows) >= 3 and next(checks),
        )


def test_worksheet_keeps_numeric_sheet_order_and_rejects_bad_visible_values():
    from services.document_preview import office_text

    def show(cell):
        return office_text(_office({
            "xl/worksheets/sheet10.xml": "<worksheet><row><c><v>10</v></c></row></worksheet>",
            "xl/worksheets/sheet2.xml": f"<worksheet><row>{cell}</row></worksheet>",
        }), "xlsx")

    assert show('<c r="B1"><v>2</v></c>') == "\t2\n\n10"
    for bad in ('<c t="s"><v>0</v></c>', '<c r="A1"/><c r="A1"/>', '<c r="XFE1"/>'):
        with pytest.raises(ValueError):
            show(bad)


@pytest.mark.ui
def test_read_only_documents_reuse_pdf_bytes_and_drop_them_on_close(
    qt_application, tmp_path, monkeypatch,
):
    from PySide6.QtGui import QColor, QPainter, QPdfWriter

    from core.exec import CommandRunner
    from gui.features.file_explorer import FileExplorerPage
    from tests.ui_geometry_helpers import wait_until

    sample = tmp_path / "book.pdf"
    writer = QPdfWriter(str(sample))
    painter = QPainter(writer)
    painter.fillRect(0, 0, 2048, 2048, QColor("red"))
    assert writer.newPage()
    painter.fillRect(0, 0, 2048, 2048, QColor("blue"))
    painter.end()
    del painter, writer
    data = sample.read_bytes()
    calls = []

    def capture(command, filename, **_):
        calls.append(command)
        assert command[:4] == ["adb", "-s", "demo", "exec-out"]
        tail = re.search("ADBLAB_TEXT_END_[a-z0-9]+", command[-1])
        Path(filename).write_bytes(data + tail.group().encode())
        return SimpleNamespace(success=True)

    monkeypatch.setattr(CommandRunner, "run_to_file", capture)
    page = FileExplorerPage(device_ip="demo")
    page.resize(1120, 650)
    page.show()
    try:
        page._view_file("book.pdf")
        page._view_file("book.pdf")
        wait_until(qt_application, lambda: not page._workers)
        assert page.preview_image.isVisible()
        first = page.preview_image._source_pixmap.toImage()
        assert not first.isNull() and page.preview_next_btn.isEnabled()
        assert page.preview_title.text() == "book.pdf"
        assert page.preview_image.image_info.text() == "PDF  ·  1 / 2"
        assert not page.preview_previous_btn.isEnabled()
        page.preview_next_btn.click()
        wait_until(qt_application, lambda: not page._workers)
        assert not page.preview_next_btn.isEnabled() and page.preview_previous_btn.isEnabled()
        assert page.preview_image._source_pixmap.toImage() != first
        assert page.preview_image.image_info.text() == "PDF  ·  2 / 2"
        assert page.preview_image.image_info.toolTip() == page.preview_image.image_info.text()
        assert len(calls) == 1
        page._close_preview()
        assert page._view_controller.pdf_source is None
        data = _office({"word/document.xml": "<p><t>proof</t></p>"})
        page._view_file("memo.docx")
        wait_until(qt_application, lambda: not page._workers)
        assert page.preview_output.isReadOnly() and page.preview_output.toPlainText() == "proof"
        assert not page.preview_previous_btn.isVisible() and page._preview_bytes() is None
        data = b"%PDF-broken"
        page._view_file("bad.pdf")
        wait_until(qt_application, lambda: not page._workers)
        assert page.preview_output.property("previewError") and len(calls) == 3
        assert not page._transfers.is_running()
    finally:
        page.close()
        qt_application.processEvents()


@pytest.mark.ui
def test_late_document_cannot_replace_new_selection_or_retain_cancelled_bytes(
    qt_application, monkeypatch,
):
    """即使旧文档解码不能立即中断，取消后不得交付给新预览或继续占用原文件。"""
    from threading import Event

    from core.exec import CommandRunner
    from gui.features.file_explorer import FileExplorerPage, preview_tasks
    from tests.ui_geometry_helpers import wait_until

    started, release = Event(), Event()
    opened = []

    def capture(command, filename, **_):
        opened.append(command[-1])
        marker = re.search("ADBLAB_TEXT_END_[a-z0-9]+", command[-1])
        Path(filename).write_bytes(b"new text" + marker.group().encode())
        return SimpleNamespace(success=True)

    def delayed(*_, **__):
        started.set()
        if not release.wait(5):
            raise RuntimeError("等待切换文件超时")
        return "old document"

    monkeypatch.setattr(CommandRunner, "run_to_file", capture)
    monkeypatch.setattr(preview_tasks, "office_text", delayed)
    page = FileExplorerPage(device_ip="synthetic")
    page.show()
    try:
        page._view_file("old.docx")
        wait_until(qt_application, started.is_set)
        old = next(w for w in page._workers if isinstance(w, preview_tasks.DocumentReadWorker))
        page._view_file("current.txt")
        release.set()
        wait_until(qt_application, lambda: not page._workers)
        assert len(opened) == 2 and "current.txt" in opened[1]
        assert page._preview_name == "current.txt" and page._preview_bytes() == b"new text"
        assert old.source is None and not old.text and old.image.isNull()
        assert not page._transfers.is_running()
    finally:
        release.set()
        page.close()
        qt_application.processEvents()


@pytest.mark.parametrize("cancel", [False, True])
def test_oversized_and_cancelled_pdf_release_source_before_render(cancel, monkeypatch):
    """翻页被取消或快照超限时，不能重新拉取，也不能留下上一页文件数据。"""
    from gui.features.file_explorer.preview_tasks import DocumentReadWorker

    worker = DocumentReadWorker("synthetic", "/book.pdf", False, "pdf", source=b"document")
    monkeypatch.setattr(worker, "_render", lambda _: pytest.fail("不应尝试渲染"))
    if cancel:
        worker.abort()
    else:
        worker.byte_limit = 4
    worker.run()
    assert worker.error == ("" if cancel else "size")
    assert worker.source is None and worker.image.isNull() and not worker.text


@pytest.mark.parametrize("reference", ["", "A0", "AAAA1", "B1048577", "C2", "a1:Z1"])
def test_explicit_bad_address_never_shifts_a_cell(reference):
    from services.document_preview import office_text

    sheet = f'<worksheet><row r="1"><c r="{reference}"><v>1</v></c></row></worksheet>'
    with pytest.raises(ValueError):
        office_text(_office({"xl/worksheets/sheet1.xml": sheet}), "xlsx")


def test_inline_and_shared_strings_skip_phonetics_and_keep_implicit_cells():
    from services.document_preview import office_text

    rich = "<r><t>東京</t></r><rPh><t>とうきょう</t></rPh><r><t>市</t></r>"
    data = _office({
        "xl/sharedStrings.xml": f"<sst><si>{rich}</si></sst>",
        "xl/worksheets/sheet1.xml": (
            '<worksheet><row r="1"><c t="s"><v>0</v></c>'
            f'<c r="C1" t="inlineStr"><is>{rich}</is></c></row></worksheet>'
        ),
    })
    assert office_text(data, "xlsx") == "東京市\t\t東京市"
