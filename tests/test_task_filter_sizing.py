"""任务中心页头只保留文字搜索，字号、语言和主题变化后仍与工作区对齐。"""

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QPoint
from PySide6.QtTest import QSignalSpy
from PySide6.QtWidgets import QAbstractButton
from qfluentwidgets import ComboBox, SearchLineEdit

from core.settings_manager import AppSettings
from gui.i18n import install_translators, tr
from gui.pages.device_hub import DeviceHubPage
from gui.pages.tasks_page import TaskCenterPage
from gui.pages.workspace_containers import WorkspaceSectionPage
from gui.styles import BaseStyles
from services.tasks.operations import OperationManager
from tests.ui_geometry_helpers import assert_text_fits, wait_for_stable_geometry, wait_until


def _assert_header_fits(page):
    for control in (page.search_edit, page.title_label):
        assert control.isVisibleTo(page)
        assert page.page_header.rect().contains(control.geometry())
        assert control.height() >= control.fontMetrics().height()
    assert not page.search_edit.geometry().intersects(page.title_label.geometry())
    assert page._scroll.horizontalScrollBar().maximum() == 0


@pytest.fixture
def make_filter_page(qt_application, monkeypatch):
    pages, installed = [], []

    def create(language="zh_CN", font_size=12, width=700):
        settings = {"ui_font_size": font_size, "font_family": "Arial", "log_font_size": 11}
        monkeypatch.setattr(AppSettings, "instance", classmethod(lambda _cls: settings))
        BaseStyles.reload_from_settings()
        installed.extend(install_translators(qt_application, language))
        page = TaskCenterPage()
        pages.append(page)
        page.move(0, 0)
        page.resize(width, 650)
        page.show()
        wait_for_stable_geometry(qt_application, (page, page.page_header))
        return page

    yield create
    for page in pages:
        page.shutdown()
        page.close()
        page.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    for translator in installed:
        qt_application.removeTranslator(translator)


@pytest.mark.parametrize("language", ["zh_CN", "zh_HK", "en_US"])
@pytest.mark.parametrize("font_size", [12, 22])
def test_typing_keeps_header_and_search_geometry_stable(
    qt_application, make_filter_page, language, font_size,
):
    page = make_filter_page(language, font_size)
    assert not page.page_header.findChildren(ComboBox)
    assert page.page_header.findChildren(SearchLineEdit) == [page.search_edit]
    assert page.search_edit.accessibleName() == tr("搜索任务")
    hint = tr("搜索任务、设备、应用或日期")
    assert page.search_edit.toolTip() == hint
    stacked = page.search_edit.y() > page.title_label.geometry().bottom()
    assert page.search_edit.placeholderText() == (tr("搜索任务") if stacked else hint)
    controls = (page.title_label, page.search_edit)
    geometry = tuple(widget.geometry() for widget in controls)
    for query in ("Shell", "Pixel", "2026-11-04", ""):
        page.search_edit.setText(query)
        wait_for_stable_geometry(qt_application, (page.page_header, *controls))
        assert tuple(widget.geometry() for widget in controls) == geometry
        assert page.search_edit.text() == query
        assert_text_fits(page.title_label)


@pytest.mark.parametrize("width", [220, 360, 700])
def test_resize_preserves_query_and_fits_current_viewport(qt_application, make_filter_page, width):
    page = make_filter_page("en_US", 22)
    page.search_edit.setText("performance")
    changed = QSignalSpy(page.search_edit.textChanged)
    page.resize(width, 650)
    wait_for_stable_geometry(qt_application, (page, page.page_header, page.search_edit))
    assert page.page_header.rect().contains(page.search_edit.geometry())
    assert not page.search_edit.geometry().intersects(page.title_label.geometry())
    assert page.search_edit.text() == "performance"
    assert changed.count() == 0
    assert page._scroll.horizontalScrollBar().maximum() == 0


def test_font_round_trip_keeps_query_and_restores_compact_size(qt_application, make_filter_page):
    page = make_filter_page()
    page.activateWindow()
    wait_until(qt_application, page.isActiveWindow)
    page.search_edit.setText("shell")
    controls = (page.search_edit, page.title_label)
    initial = tuple(control.size() for control in controls)
    settings = AppSettings.instance()
    for size in (22, 12):
        settings["ui_font_size"] = size
        BaseStyles.reload_from_settings()
        wait_for_stable_geometry(qt_application, (page, page.page_header))
        assert page.search_edit.text() == "shell"
        assert page.search_edit.hasFocus()
        if size == 12:
            assert tuple(control.size() for control in controls) == initial


@pytest.mark.parametrize("language", ["zh_CN", "zh_HK", "en_US"])
@pytest.mark.parametrize("font_size,width", [(12, 360), (22, 360), (22, 700)])
def test_search_fits_without_status_controls(
    qt_application, make_filter_page, language, font_size, width,
):
    page = make_filter_page(language, font_size, width)
    page.search_edit.setText("synthetic")
    wait_for_stable_geometry(qt_application, (page, page.page_header, page.search_edit))
    _assert_header_fits(page)
    if width == 360:
        assert page.search_edit.y() > page.title_label.geometry().bottom()
    assert page.search_edit.text() == "synthetic"
    assert not page.page_header.findChildren(ComboBox)
    assert not any(
        button.isVisibleTo(page) and not page.search_edit.isAncestorOf(button)
        for button in page.page_header.findChildren(QAbstractButton)
    )


@pytest.mark.parametrize("width,font_size", [(360, 12), (360, 22), (900, 12), (900, 22)])
@pytest.mark.parametrize("theme", ["Light", "Dark"])
def test_task_header_aligns_with_workspace_without_clipping(
    qt_application,
    monkeypatch,
    width,
    font_size,
    theme,
):
    settings = {"ui_font_size": font_size, "font_family": "Arial", "log_font_size": 11}
    monkeypatch.setattr(AppSettings, "instance", classmethod(lambda _cls: settings))
    BaseStyles.reload_from_settings()
    BaseStyles.switch_theme(theme)
    device_hub = DeviceHubPage()
    reference_page = WorkspaceSectionPage("deviceSpacingReference", device_hub)
    reference_page.resize(width, 650)
    reference_page.show()
    manager = OperationManager()
    manager.begin("install")
    page = TaskCenterPage(manager)
    page.resize(width, 650)
    page.show()
    try:
        wait_for_stable_geometry(
            qt_application,
            (page, page.page_header, page.table, reference_page, device_hub.toolbar),
        )
        table_origin = page.table.mapTo(page._scroll.viewport(), QPoint())
        toolbar_origin = device_hub.toolbar.mapTo(reference_page, QPoint())
        assert table_origin == toolbar_origin == QPoint(20, 8)
        assert page.title_label.mapTo(page, QPoint()).x() == table_origin.x()
        assert page.count_label.isHidden()
        _assert_header_fits(page)
    finally:
        page.shutdown()
        page.close()
        reference_page.close()
