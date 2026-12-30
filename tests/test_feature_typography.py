"""验证内嵌功能页统一使用应用字体角色，并响应运行时字体变更。"""

from contextlib import contextmanager
from unittest.mock import patch

import pytest
from PySide6.QtCore import QPersistentModelIndex, Qt
from PySide6.QtGui import QFont, QFontDatabase, QFontMetrics
from PySide6.QtWidgets import (
    QLabel,
    QPushButton,
    QScrollArea,
    QStyleOptionViewItem,
)
from qfluentwidgets import HeaderCardWidget

from core.settings_manager import AppSettings
from gui.features import AboutPanel
from gui.features.app_manager import AppDetailsPage, AppManagerPage
from gui.features.file_explorer import FileExplorerPage
from gui.features.logcat import LiveLogcatPage
from gui.features.media import ScreenshotPage
from gui.features.performance import PerformancePage
from gui.styles import BaseStyles
from gui.styles.typography import FontRole
from gui.widgets.action_result_view import ActionResultView
from tests.ui_geometry_helpers import assert_scroll_target_reachable


def _font_size(font) -> int:
    return font.pointSize() if font.pointSize() > 0 else font.pixelSize()


def _assert_role(widget_or_font, role: FontRole, *, size: int | None = None) -> None:
    expected = BaseStyles.font_for_role(role, size=size)
    actual = widget_or_font if isinstance(widget_or_font, QFont) else widget_or_font.font()
    assert actual.family() == expected.family()
    assert _font_size(actual) == expected.pointSize()


@contextmanager
def _feature_page_set(qt_application):
    previous_application_font = QFont(qt_application.font())
    qt_application.setFont(BaseStyles.font_for_role(FontRole.UI))
    with (
        patch.object(AppDetailsPage, "_load_data"),
        patch.object(AppManagerPage, "_load_apps"),
        patch.object(FileExplorerPage, "_refresh"),
    ):
        pages = {
            "about": AboutPanel(),
            "details": AppDetailsPage(None, "test-device", "com.example.app"),
            "apps": AppManagerPage(device_ip="test-device"),
            "files": FileExplorerPage(device_ip="test-device"),
            "logcat": LiveLogcatPage(device_ip="test-device"),
            "performance": PerformancePage(device_ip="test-device"),
            "screenshots": ScreenshotPage([]),
        }
        try:
            yield pages
        finally:
            for page in reversed(tuple(pages.values())):
                dispose = getattr(page, "request_dispose", None)
                if callable(dispose):
                    dispose("test_cleanup")
                page.close()
            qt_application.processEvents()
            qt_application.setFont(previous_application_font)


def test_performance_font_fallback_refresh_keeps_fractional_system_size(
    qt_application, monkeypatch,
):
    """系统小数字号变化时，定时外观兜底仍能发现并刷新，不能按整数缓存。"""
    from types import SimpleNamespace
    from unittest.mock import Mock

    monkeypatch.setattr(BaseStyles, "DEFAULT_FONT_SIZE", 12.0)
    owner = SimpleNamespace(
        _closing=False,
        _applied_theme_signature=PerformancePage._theme_signature(),
        _theme_signature=PerformancePage._theme_signature,
        _apply_theme=Mock(),
    )
    monkeypatch.setattr(BaseStyles, "DEFAULT_FONT_SIZE", 12.5)
    PerformancePage._sync_theme_state(owner)
    owner._apply_theme.assert_called_once_with(BaseStyles.current_theme())


def test_permission_lists_refresh_font_without_losing_choices(qt_application, monkeypatch):
    """权限列表实际绘制跟随字号往返变化，选中和勾选状态不被重建丢失。"""
    font_size = 12
    monkeypatch.setattr(BaseStyles, "font_for_role", classmethod(
        lambda _cls, role, size=None: QFont("Arial", size or font_size),
    ))
    qt_application.setFont(QFont("Arial", font_size))
    page = AppDetailsPage(device_ip="demo-a", package_name="com.example.app")
    page._op(["android.permission.CAMERA"], ["android.permission.CAMERA"], [
        ("android.permission.CAMERA", False),
    ])
    page.tabs.setCurrentIndex(1)
    page.resize(900, 700)
    page.show()
    lists = (page.declared_list, page.requested_list, page.runtime_list)
    items = tuple(widget.item(0) for widget in lists)
    for item in items[1:]:
        item.setCheckState(Qt.CheckState.Checked)
        item.setSelected(True)
    try:
        initial_heights = []
        for font_size in (12, 22, 12):
            qt_application.setFont(QFont("Arial", font_size))
            BaseStyles.fonts_changed.emit(BaseStyles.current_font_config())
            qt_application.processEvents()
            for index, (widget, item) in enumerate(zip(lists, items, strict=True)):
                option = QStyleOptionViewItem()
                widget.itemDelegate().initStyleOption(option, widget.model().index(0, 0))
                assert option.font.pointSize() == font_size
                assert option.font.family() == "Arial"
                assert widget.font().pointSize() == font_size
                assert option.fontMetrics.height() == QFontMetrics(option.font).height()
                height = widget.visualItemRect(item).height()
                assert height >= QFontMetrics(option.font).height() + 12
                assert widget.item(0) is item
                assert item.data(Qt.ItemDataRole.UserRole) == "android.permission.CAMERA"
                if index:
                    assert item.isSelected()
                    assert item.checkState() == Qt.CheckState.Checked
                else:
                    assert not item.flags() & Qt.ItemFlag.ItemIsUserCheckable
                if len(initial_heights) < len(lists):
                    initial_heights.append(height)
                elif font_size == 22:
                    assert height > initial_heights[index]
                else:
                    assert height == initial_heights[index]
    finally:
        page.close()


def test_feature_pages_use_semantic_font_roles(qt_application):
    with _feature_page_set(qt_application) as pages:
        about = pages["about"]
        details = pages["details"]
        apps = pages["apps"]
        files = pages["files"]
        logcat = pages["logcat"]
        performance = pages["performance"]
        screenshots = pages["screenshots"]

        for widget in (
            about,
            apps.search_input,
            files.search_field,
            logcat.level_combo,
            performance.frequency_combo,
            screenshots,
        ):
            _assert_role(widget, FontRole.UI)

        for widget in (
            details.detail_text,
            files.path_field,
            logcat.pkg_input,
            performance.package_edit,
            performance.exception_edit,
            performance.phone_log_edit,
            performance.save_path_edit,
            performance.serialnum_label,
            screenshots._path_label,
        ):
            _assert_role(widget, FontRole.MONO)

        results = ActionResultView(apps)
        for widget in (results.output, logcat.output, performance.log_view):
            _assert_role(widget, FontRole.LOG)
            _assert_role(widget.document().defaultFont(), FontRole.LOG)

        _assert_role(screenshots._info_label, FontRole.UI_SMALL)
        for control in (
            screenshots._command_bar,
            *screenshots._command_bar.commandButtons,
            screenshots._command_bar.moreButton,
        ):
            _assert_role(control, FontRole.UI)
        _assert_role(
            about.title_label,
            FontRole.UI,
        )
        _assert_role(about.titleLabel, FontRole.UI)


@pytest.mark.parametrize(
    ("role", "initial_text_size", "updated_text_size"),
    [(FontRole.MONO, 14, 18), (FontRole.LOG, 12, 16)],
)
def test_file_explorer_inline_preview_refreshes_font(
    monkeypatch,
    qt_application,
    role,
    initial_text_size,
    updated_text_size,
):
    class SignalStub:
        def __init__(self):
            self.callbacks = []

        def connect(self, callback):
            self.callbacks.append(callback)

        def disconnect(self, callback):
            self.callbacks.remove(callback)

        def emit(self, value):
            for callback in tuple(self.callbacks):
                callback(value)

    sizes = {
        FontRole.UI: 17,
        FontRole.TITLE: 19,
        FontRole.MONO: 14,
        FontRole.LOG: 12,
    }
    sizes[role] = initial_text_size
    signal = SignalStub()
    monkeypatch.setattr(BaseStyles, "fonts_changed", signal)
    monkeypatch.setattr(
        BaseStyles,
        "font_for_role",
        classmethod(
            lambda _cls, role, size=None: QFont(
                "Arial",
                size or sizes.get(FontRole(role), sizes[FontRole.UI]),
            )
        ),
    )
    page = FileExplorerPage(device_ip="device-1")
    editor = page.preview_text_edit if role is FontRole.MONO else page.preview_output

    assert _font_size(page.font()) == 17
    assert _font_size(editor.font()) == initial_text_size
    assert _font_size(editor.document().defaultFont()) == initial_text_size

    sizes.update({FontRole.UI: 20, role: updated_text_size})
    signal.emit(None)
    assert _font_size(page.font()) == 20
    assert _font_size(editor.font()) == updated_text_size
    assert _font_size(editor.document().defaultFont()) == updated_text_size

    assert page.request_dispose("test") is True
    assert signal.callbacks == []


def test_loaded_feature_pages_refresh_fonts_and_text_constraints(qt_application, monkeypatch):
    original = BaseStyles.current_font_config()
    settings = {
        "font_family": original.ui_family,
        "ui_font_size": 20,
        "log_font_size": 15,
    }

    class _Settings:
        save_directory = "."

        def get(self, key, default=None):
            return settings.get(key, default)

    monkeypatch.setattr(AppSettings, "instance", staticmethod(lambda: _Settings()))

    with _feature_page_set(qt_application) as pages:
        qr_size_before = pages["about"].support_qr.size()
        try:
            BaseStyles.reload_from_settings()
            qt_application.processEvents()
            apps = pages["apps"]
            logcat = pages["logcat"]
            performance = pages["performance"]
            about = pages["about"]

            _assert_role(apps.search_input, FontRole.UI)
            _assert_role(logcat.pkg_input, FontRole.MONO)
            _assert_role(performance.log_view, FontRole.LOG)
            _assert_role(pages["screenshots"]._info_label, FontRole.UI_SMALL)
            screenshots = pages["screenshots"]
            _assert_role(screenshots._path_label, FontRole.MONO)
            for button in screenshots._command_bar.commandButtons:
                _assert_role(button, FontRole.UI)
                assert button.height() >= button.fontMetrics().height() + 16

            adaptive_buttons = [
                button
                for button in apps.findChildren(QPushButton)
                if button.property("adaptiveBaseHeight") is not None
            ]
            assert adaptive_buttons
            assert all(
                button.minimumHeight() >= button.sizeHint().height() for button in adaptive_buttons
            )
            assert all(button.maximumHeight() > 1_000_000 for button in adaptive_buttons)

            assert qr_size_before.width() == qr_size_before.height() > 0
            assert about.support_qr.size() == qr_size_before
            assert about.maximumWidth() > 1_000_000
            assert logcat.btn_get_pkg.minimumWidth() >= logcat.btn_get_pkg.sizeHint().width()
            assert logcat.btn_get_pkg.width() >= logcat.btn_get_pkg.sizeHint().width()
            ring = performance.progress_bar
            assert ring.width() == ring.height()
            assert ring.width() >= ring.fontMetrics().horizontalAdvance("100%") + 16
            performance.resize(900, 700)
            performance.show()
            qt_application.processEvents()
            assert performance._configuration_sections
            for section in performance._configuration_sections:
                assert isinstance(section, HeaderCardWidget)
                _assert_role(section.headerLabel, FontRole.UI)
            _assert_role(performance.dialog_title, FontRole.TITLE)
            _assert_role(performance._results_group.headerLabel, FontRole.UI)
            diagnostic_labels = {
                label.property("configurationKey"): label
                for label in performance._diagnostic_tools.findChildren(QLabel, "fieldLabel")
            }
            assert set(diagnostic_labels) == {"dumpheap_freq", "exceptionlog", "phone_log_path"}
            for label in diagnostic_labels.values():
                assert label.isVisibleTo(performance)
                assert label.text() and label.buddy() is not None
                _assert_role(label, FontRole.UI)
            assert performance._results_group not in performance._configuration_sections
        finally:
            settings.update(
                {
                    "font_family": original.ui_family,
                    "ui_font_size": original.ui_size,
                    "log_font_size": original.log_size,
                }
            )
            BaseStyles.reload_from_settings()
            qt_application.processEvents()


@pytest.mark.parametrize("theme", ["Light", "Dark"])
@pytest.mark.parametrize("initial_size", [12, 22])
def test_file_labels_and_preview_actions_follow_font_settings_without_losing_state(
    qt_application, monkeypatch, theme, initial_size,
):
    """初建和已打开预览都跟随字体往返变化，不重建目录或丢失未保存编辑。"""
    families = [family for family in QFontDatabase.families() if not family.startswith("@")]
    assert len(families) >= 2, "font change coverage requires two available font families"
    initial_family, changed_family = families[:2]
    settings = {
        "font_family": initial_family, "ui_font_size": initial_size, "log_font_size": 9,
    }

    class Settings:
        def get(self, key, default=None):
            return settings.get(key, default)

    monkeypatch.setattr(AppSettings, "instance", staticmethod(lambda: Settings()))
    monkeypatch.setattr(FileExplorerPage, "_refresh", lambda _self: pytest.fail("unexpected I/O"))
    BaseStyles.switch_theme(theme)
    BaseStyles.reload_from_settings()
    page = FileExplorerPage(device_ip="test-device")
    page.resize(1500, 850)
    page._on_ls_result("-rw-r--r-- 1 shell shell 1 Sep 05 notes.txt", False)
    selected = QPersistentModelIndex(page.table.model().index(1, page.NAME_COL))
    assert selected.data() == "notes.txt"
    page.table.selectRow(1)
    page.table.setColumnWidth(page.NAME_COL, 320)
    page._show_text_preview("notes.txt", "original", "/storage/emulated/0/notes.txt")
    page.preview_text_edit.appendPlainText("unsaved change")
    document = page.preview_text_edit.document()
    cursor = page.preview_text_edit.textCursor()
    cursor.setPosition(2)
    page.preview_text_edit.setTextCursor(cursor)
    page.show()
    qt_application.processEvents()
    try:
        for family, size in [(initial_family, initial_size), (changed_family, 22),
                             (initial_family, 12)]:
            settings.update(font_family=family, ui_font_size=size)
            BaseStyles.reload_from_settings()
            qt_application.processEvents()
            for widget, expected_size in (
                (page._path_label, size), (page.status_bar, size - 1),
                (page.preview_save_as_btn, size), (page.preview_save_device_btn, size),
            ):
                assert widget.isVisibleTo(page)
                assert widget.font().family() == family
                assert widget.font().pointSize() == expected_size
            for button in (page.preview_save_as_btn, page.preview_save_device_btn):
                assert button.height() >= button.fontMetrics().height() + 10
                assert button.isEnabled()
            assert page.current_path == "/storage/emulated/0"
            assert page.table.columnWidth(page.NAME_COL) == 320
            assert page.table.model().index(1, page.NAME_COL) == selected
            assert page.table.selectionModel().isSelected(selected)
            assert page.preview_text_edit.document() is document
            assert document.isModified()
            assert page.preview_text_edit.toPlainText() == "original\nunsaved change"
            assert page.preview_text_edit.textCursor().position() == 2
    finally:
        assert page.request_dispose("test")
        page.close()


def test_performance_large_font_keeps_bounded_scrollable_content(
    qt_application,
    monkeypatch,
):
    original = BaseStyles.current_font_config()
    settings = {
        "font_family": original.ui_family,
        "ui_font_size": 22,
        "log_font_size": original.log_size,
    }

    class _Settings:
        save_directory = "."

        def get(self, key, default=None):
            return settings.get(key, default)

    monkeypatch.setattr(AppSettings, "instance", staticmethod(lambda: _Settings()))
    page = None
    try:
        BaseStyles.reload_from_settings()
        qt_application.processEvents()
        page = PerformancePage(device_ip="test-device")
        page.resize(640, 720)
        page.show()
        qt_application.processEvents()

        assert page.minimumSize().width() == 0
        assert page.minimumSize().height() == 0
        assert page.findChildren(QScrollArea) == [
            page._config_scroll, page.chart_view._chart_scroll,
        ]
        assert not page.chart_view._chart_scroll.isVisibleTo(page)
        assert page.chart_view._chart_scroll.widget() is page.chart_view._chart_view
        assert page._config_scroll.verticalScrollBar().maximum() > 0
        assert_scroll_target_reachable(page._config_scroll, page.package_edit)
        qt_application.processEvents()
        assert page.phone_log_edit.isVisibleTo(page)
        assert_scroll_target_reachable(page._config_scroll, page.phone_log_edit)
        assert page._config_scroll.horizontalScrollBar().maximum() == 0
        assert page.log_view.viewport().height() >= page.log_view.fontMetrics().height() * 8
        assert_scroll_target_reachable(page._config_scroll, page.log_view)
    finally:
        if page is not None:
            page._theme_sync_timer.stop()
            page.close()
        settings.update(
            {
                "font_family": original.ui_family,
                "ui_font_size": original.ui_size,
                "log_font_size": original.log_size,
            }
        )
        BaseStyles.reload_from_settings()
        qt_application.processEvents()
