"""文件页嵌入标题、图标类型列及保留的浏览语义回归。"""

import shlex
from pathlib import Path
from unittest.mock import Mock

import pytest
from PySide6.QtCore import QAbstractAnimation, QPersistentModelIndex, QPoint, QSize, Qt
from PySide6.QtGui import QFont, QFontMetrics, QPixmap
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QScrollArea, QStyleOptionViewItem
from qfluentwidgets import CommandBar, RoundMenu

from gui.features.file_explorer import FileExplorerPage
from gui.features.file_explorer.list import file_explorer_icon
from gui.i18n import install_translators, tr
from gui.styles import BaseStyles
from tests.icon_cleanup_probe import assert_icon_cleanup
from tests.test_main_window_layout import _FakeScreen, _FakeScreenAdapter, build_main_frame
from tests.ui_geometry_helpers import (
    activate_test_window,
    mapped_rect,
    wait_for_stable_geometry,
    wait_until,
)

LISTING = "\n".join([
    "drwxr-xr-x 2 shell shell 4096 Sep 05 Documents",
    "-rw-r--r-- 1 shell shell 2048 Sep 05 sample.apk",
    "-rw-r--r-- 1 shell shell 4096 Sep 05 demo.png",
    "-rw-r--r-- 1 shell shell 1024 Sep 05 notes.txt",
])


@pytest.fixture
def file_menu_page(qt_application, monkeypatch, tmp_path):
    """保留真实页面、菜单及结果连接，仅截住外部传输和系统保存窗口。"""
    submitted = []
    for worker_type in ("ADBWorker", "TransferWorker"):
        monkeypatch.setattr(
            f"models.file_explorer_worker.{worker_type}.start",
            lambda worker: submitted.append(worker),
        )
    monkeypatch.setattr(
        "gui.features.file_explorer.ops.FileExplorerOps._global_save_dir",
        staticmethod(lambda: str(tmp_path)),
    )
    monkeypatch.setattr(
        "gui.features.file_explorer.ops.QFileDialog.getSaveFileName",
        lambda _parent, _title, path: (path, ""),
    )
    page = FileExplorerPage(device_ip="demo-a")
    page.resize(900, 700)
    page._on_ls_result(LISTING, False)
    page.show()
    qt_application.processEvents()
    try:
        yield page, submitted
    finally:
        page.close()
        qt_application.processEvents()


def _double_click_file(page, name):
    row = next(row for row in range(page.table.rowCount()) if page._file_name_at(row) == name)
    point = page.table.visualRect(page.table.model().index(row, page.NAME_COL)).center()
    QTest.mouseClick(page.table.viewport(), Qt.MouseButton.LeftButton, pos=point)
    QTest.mouseDClick(page.table.viewport(), Qt.MouseButton.LeftButton, pos=point)
    QTest.mouseRelease(page.table.viewport(), Qt.MouseButton.LeftButton, pos=point)


@pytest.mark.parametrize(("name", "command"), [
    ("notes.txt", "exec-out"), ("demo.png", "shell"), ("sample.apk", None),
])
def test_double_click_previews_once_without_a_menu(file_menu_page, qt_application, name, command):
    page, submitted = file_menu_page
    _double_click_file(page, name)
    qt_application.processEvents()
    assert not any(menu.isVisible() for menu in page.findChildren(RoundMenu))
    if command is None:
        assert not submitted and not page._preview_active
        return
    assert page._preview_active and page.preview_stack.currentWidget() is page.preview_loading_page
    assert len(submitted) == 1 and submitted[0].args[0] == command
    page._on_double_click(page.table.currentRow(), page.NAME_COL)
    assert len(submitted) == 1


def _file_action(menu, action_index):
    text = tr("Pull") if action_index == 0 else tr("View")
    items = [
        menu.view.item(i) for i in range(menu.view.count())
        if menu.view.item(i).text().strip() == text
    ]
    assert len(items) == 1
    return items[0]


def _open_file_menu(page, name, qt_application):
    row = next(row for row in range(page.table.rowCount()) if page._file_name_at(row) == name)
    point = page.table.visualRect(page.table.model().index(row, page.NAME_COL)).center()
    QTest.mouseClick(page.table.viewport(), Qt.MouseButton.RightButton, pos=point)
    if not any(menu.isVisible() for menu in page.findChildren(RoundMenu)):
        page.table.customContextMenuRequested.emit(point)
    menus = [menu for menu in page.findChildren(RoundMenu) if menu.isVisible()]
    assert len(menus) == 1
    menu = menus[0]
    wait_until(
        qt_application, lambda: menu.aniManager.ani.state() == QAbstractAnimation.State.Stopped,
    )
    return menu


@pytest.mark.parametrize("name, action_index", [
    ("notes.txt", 0), ("sample.apk", 0), ("notes.txt", 1), ("demo.png", 1),
])
@pytest.mark.parametrize("failed", [False, True])
def test_file_context_menu_reaches_transfer_or_inline_preview(
    file_menu_page, qt_application, tmp_path, name, action_index, failed,
):
    page, submitted = file_menu_page
    menu = _open_file_menu(page, name, qt_application)
    actions = [menu.view.item(i).text().strip() for i in range(menu.view.count())]
    assert actions.count(tr("Pull")) == 1 and actions.count(tr("View")) == 1
    assert actions.count(tr("Install APK")) == int(name == "sample.apk")
    assert submitted == []
    point = menu.view.visualItemRect(_file_action(menu, action_index)).center()
    QTest.mouseClick(menu.view.viewport(), Qt.MouseButton.LeftButton, pos=point)
    assert len(submitted) == 1
    worker = submitted[0]
    assert worker.device_ip == "demo-a"
    remote_path = f"/storage/emulated/0/{name}"
    if action_index == 0:
        assert worker.args == ["pull", remote_path, str(tmp_path / name)]
        worker.result_ready.emit("permission denied" if failed else "OK", failed, worker.args[-1])
        qt_application.processEvents()
        assert len(submitted) == 1  # 下载只写本地，不刷新远端目录。
        if failed:
            assert "permission denied" in page.status_bar.text()
        else:
            assert not page._directory_loading
        worker.finished.emit()
        qt_application.processEvents()
        assert not page._workers
    elif name == "notes.txt":
        assert worker.args[:-1] == ["exec-out"]
        command = shlex.split(worker.args[-1])
        assert command[:4] == ["head", "-c", "2097153", remote_path]
        assert command[4:7] == ["&&", "printf", "%s"]
        assert command[7].startswith("ADBLAB_TEXT_END_")
        worker.result_ready.emit("permission denied" if failed else b"file contents", failed)
        qt_application.processEvents()
        expected = page.preview_output if failed else page.preview_text_page
        assert page.preview_stack.currentWidget() is expected
        if not failed:
            assert page.preview_text_edit.toPlainText() == "file contents"
    else:
        assert worker.args[0] == "shell"
        assert shlex.split(worker.args[1]) == [
            "stat", "-c", "%s|%i|%y|%z", "-L", "--", remote_path,
        ]
        # 不支持精细 stat 的设备仍能查看图片，缓存旁路后按真实终态续发下载。
        worker.result_ready.emit("stat: bad format", True)
        worker.finished.emit()
        qt_application.processEvents()
        assert len(submitted) == 2
        worker = submitted[1]
        assert worker.args[:2] == ["pull", remote_path]
        local_path = worker.args[-1]
        image = QPixmap(24, 16)
        image.fill(Qt.GlobalColor.blue)
        assert image.save(local_path)
        worker.result_ready.emit("permission denied" if failed else "OK", failed, local_path)
        worker.finished.emit()
        expected = page.preview_output if failed else page.preview_image
        wait_until(
            qt_application,
            lambda: page.preview_stack.currentWidget() is expected and not page._workers,
        )
        if not failed:
            assert not page.preview_image._source_pixmap.isNull()
        assert not Path(local_path).exists()
    if failed and action_index == 1:
        assert page.preview_output.property("previewError")
        assert "permission denied" in page.preview_output.toPlainText()


@pytest.mark.parametrize("action_index", [0, 1])
@pytest.mark.parametrize("revoke", ["selection", "close"])
def test_file_context_menu_rechecks_admission_after_open(
    file_menu_page, qt_application, action_index, revoke,
):
    page, submitted = file_menu_page
    menu = _open_file_menu(page, "notes.txt", qt_application)
    action = _file_action(menu, action_index).data(Qt.ItemDataRole.UserRole)
    if revoke == "selection":
        page.set_device_selected(False)
    else:
        page.close()
    action.trigger()
    assert submitted == []


def test_file_context_menu_dismissal_does_not_start_work(file_menu_page, qt_application):
    page, submitted = file_menu_page
    menu = _open_file_menu(page, "notes.txt", qt_application)
    menu.close()
    assert submitted == []


def test_file_context_menu_cancel_save_does_not_download(
    file_menu_page, qt_application, monkeypatch,
):
    page, submitted = file_menu_page
    save_dialog = Mock(return_value=("", ""))
    monkeypatch.setattr("gui.features.file_explorer.ops.QFileDialog.getSaveFileName", save_dialog)
    menu = _open_file_menu(page, "notes.txt", qt_application)
    _file_action(menu, 0).data(Qt.ItemDataRole.UserRole).trigger()
    save_dialog.assert_called_once()
    assert submitted == []


@pytest.mark.integration
def test_file_explorer_lifecycle_process_exits_cleanly(tmp_path):
    """覆盖断言已完成、解释器释放图标时仍可能崩溃的独立进程边界。"""
    assert_icon_cleanup(tmp_path, "files")


def _paint_option(page, row, column):
    option = QStyleOptionViewItem()
    page.table.itemDelegate().initStyleOption(option, page.table.model().index(row, column))
    return option


def test_file_list_font_changes_keep_readable_rows_widths_and_selection(
    qt_application, monkeypatch,
):
    """字号往返切换须影响实际文字绘制，且不重建列表或覆盖用户列宽。"""
    font_size = 12
    monkeypatch.setattr(BaseStyles, "font_for_role", classmethod(
        lambda _cls, role, size=None: QFont("Arial", size or font_size),
    ))
    qt_application.setFont(QFont("Arial", font_size))
    page = FileExplorerPage(device_ip="demo-a")
    page.resize(1100, 700)
    page._on_ls_result(LISTING, False)
    page.show()
    qt_application.processEvents()
    try:
        header = page.table.horizontalHeader()
        widths = (100, 330, 120)
        for column, width in enumerate(widths):
            page.table.setColumnWidth(column, width)
        row = next(row for row in range(page.table.rowCount())
                   if page._file_name_at(row) == "notes.txt")
        selected = QPersistentModelIndex(page.table.model().index(row, page.NAME_COL))
        page.table.selectRow(row)
        original_height = None
        for font_size in (12, 22, 12):
            qt_application.setFont(QFont("Arial", font_size))
            BaseStyles.fonts_changed.emit(BaseStyles.current_font_config())
            qt_application.processEvents()
            option = _paint_option(page, row, page.NAME_COL)
            assert option.font.pointSize() == font_size
            assert option.font.family() == "Arial"
            assert page.table.font().pointSize() == font_size
            assert header.font().pointSize() == font_size
            assert page.table.rowHeight(row) >= QFontMetrics(option.font).height() + 12
            assert option.fontMetrics.height() == QFontMetrics(option.font).height()
            assert tuple(page.table.columnWidth(column) for column in range(3)) == widths
            assert page.table.model().index(row, page.NAME_COL) == selected
            assert page.table.selectionModel().isSelected(selected)
            assert header.length() == page.table.viewport().width()
            if original_height is None:
                original_height = page.table.rowHeight(row)
            elif font_size == 22:
                assert page.table.rowHeight(row) > original_height
            else:
                assert page.table.rowHeight(row) == original_height
    finally:
        page.close()


@pytest.mark.parametrize("font_size", [12, 22])
def test_long_directory_status_does_not_widen_workspace(
    qt_application, monkeypatch, font_size,
):
    """长目录摘要保持单行可省略，完整路径仍可悬停读取且不撑宽功能页。"""
    monkeypatch.setattr(BaseStyles, "font_for_role", classmethod(
        lambda _cls, role, size=None: QFont("Arial", size or font_size),
    ))
    page = FileExplorerPage(device_ip="demo-a")
    page.prepare_for_workspace()
    workspace = QScrollArea()
    workspace.setWidgetResizable(True)
    workspace.setWidget(page)
    workspace.resize(500, 650)
    workspace.show()
    try:
        long_directory = "/sdcard/" + "directory_name_" * 16
        for directory in (long_directory, "/sdcard", long_directory):
            page.current_path = directory
            page._on_ls_result(LISTING, False)
            qt_application.processEvents()
            qt_application.processEvents()
            assert page.width() <= workspace.viewport().width()
            assert workspace.horizontalScrollBar().maximum() == 0
            assert directory in page.status_bar.text()
            assert directory in page.status_bar.toolTip()
            assert directory in page.status_bar.accessibleDescription()
            assert page.status_bar.height() < page.status_bar.fontMetrics().height() * 2
    finally:
        workspace.close()
        page.close()


def test_file_explorer_name_column_drag_survives_refresh_and_window_resize(qt_application):
    """名称列可拖宽和拖窄，列表刷新及窗口缩放不能覆盖手动宽度。"""
    page = FileExplorerPage(device_ip="demo-a")
    page.resize(980, 690)
    page._on_ls_result(LISTING, False)
    page.show()
    qt_application.processEvents()
    try:
        header = page.table.horizontalHeader()
        for delta in (-60, 100):
            before = page.table.columnWidth(page.NAME_COL)
            edge = QPoint(
                header.sectionViewportPosition(page.NAME_COL) + before - 1,
                header.height() // 2,
            )
            QTest.mouseMove(header.viewport(), edge)
            QTest.mousePress(header.viewport(), Qt.MouseButton.LeftButton, pos=edge)
            QTest.mouseMove(header.viewport(), edge + QPoint(delta, 0))
            QTest.mouseRelease(
                header.viewport(), Qt.MouseButton.LeftButton, pos=edge + QPoint(delta, 0),
            )
            qt_application.processEvents()
            assert page.table.columnWidth(page.NAME_COL) == before + delta
            assert header.length() == page.table.viewport().width()

        adjusted_width = page.table.columnWidth(page.NAME_COL)
        page._on_ls_result(LISTING, False)
        page.resize(1100, 690)
        qt_application.processEvents()
        assert page.table.columnWidth(page.NAME_COL) == adjusted_width
        assert header.length() == page.table.viewport().width()
    finally:
        page.close()


def test_file_explorer_columns_fill_window_and_preview_panel(qt_application):
    """表格随可用面板填满宽度，预览关闭后不在右侧留下空白。"""
    page = FileExplorerPage(device_ip="demo-a")
    page._on_ls_result(LISTING, False)
    page.show()
    try:
        for width in (980, 1400, 750, 1600):
            page.resize(width, 700)
            qt_application.processEvents()
            assert page.table.horizontalHeader().length() == page.table.viewport().width()

        page._show_text_preview("notes.txt", "hello", "/sdcard/notes.txt")
        qt_application.processEvents()
        assert page.preview_panel.isVisible()
        for browser_width in (800, 1000):
            page.content_splitter.setSizes([browser_width, 1600 - browser_width])
            qt_application.processEvents()
            assert page.table.horizontalHeader().length() == page.table.viewport().width()

        QTest.mouseClick(page.preview_close_btn, Qt.MouseButton.LeftButton)
        qt_application.processEvents()
        assert not page.preview_panel.isVisible()
        assert page.table.horizontalHeader().length() == page.table.viewport().width()
    finally:
        page.close()


def _icon_lightness(icon):
    pixels = icon.pixmap(QSize(24, 24)).toImage()
    colors = [
        pixels.pixelColor(x, y)
        for x in range(pixels.width())
        for y in range(pixels.height())
        if pixels.pixelColor(x, y).alpha() >= 128
    ]
    assert len(colors) >= 8, "图标必须具有实际可见的前景像素"
    return sum(color.lightnessF() for color in colors) / len(colors)


def test_file_explorer_theme_round_trip_refreshes_icons_without_replacing_rows(qt_application):
    BaseStyles.switch_theme("Light")
    page = FileExplorerPage(device_ip="demo-a")
    page._on_ls_result(LISTING, False)
    page.show()
    row = next(row for row in range(page.table.rowCount())
               if page._file_name_at(row) == "notes.txt")
    page.table.selectRow(row)
    item = QPersistentModelIndex(page.table.model().index(row, page.TYPE_COL))
    names = [page._file_name_at(index) for index in range(page.table.rowCount())]
    try:
        for theme in ("Light", "Dark", "Light"):
            BaseStyles.switch_theme(theme)
            qt_application.processEvents()
            icons = [page.windowIcon(), item.data(Qt.ItemDataRole.DecorationRole)]
            icons.extend(button.icon() for button in (
                page.back_btn, page.fwd_btn, page.up_btn, page.refresh_action, page.mkdir_action,
                page.touch_action, page.pull_action, page.push_action, page.delete_action,
                page.preview_back_btn, page.preview_close_btn, page.preview_image.image_close,
            ))
            for icon in icons:
                lightness = _icon_lightness(icon)
                assert lightness > 0.8 if theme == "Dark" else lightness < 0.2
            assert page.table.model().index(row, page.TYPE_COL) == item
            assert page.table.selectionModel().isSelected(item)
            assert [page._file_name_at(index) for index in range(page.table.rowCount())] == names
            assert page._file_type_at(row) == "TXT"
    finally:
        page.close()


@pytest.mark.parametrize("refresh_kind", ["theme", "font"])
def test_localized_file_type_icons_survive_style_refresh(
    qt_application, monkeypatch, refresh_kind,
):
    """中文类型标签不能改变目录和链接图标，样式刷新须保留选择及原始类型。"""
    translators = install_translators(qt_application, "zh_CN")
    page = FileExplorerPage(device_ip="visual-demo")
    try:
        page._on_ls_result("\n".join([
            "drwxr-xr-x 2 shell shell 4096 Sep 05 Documents",
            "lrwxrwxrwx 1 shell shell 12 Sep 05 alias -> Documents",
            "-rw-r--r-- 1 shell shell 1024 Sep 05 notes.txt",
        ]), False)
        page.show()
        qt_application.processEvents()
        items = {
            page._file_name_at(row): QPersistentModelIndex(
                page.table.model().index(row, page.TYPE_COL)
            )
            for row in range(page.table.rowCount())
        }
        selected_row = next(row for row in range(page.table.rowCount())
                            if page._file_name_at(row) == "Documents")
        page.table.selectRow(selected_row)
        assert items["Documents"].data() != "Folder"
        assert items["alias"].data() != "Link"
        if refresh_kind == "theme":
            BaseStyles.switch_theme("Light" if BaseStyles.current_theme() == "Dark" else "Dark")
        else:
            monkeypatch.setattr(BaseStyles, "font_for_role", classmethod(
                lambda cls, role, size=None: QFont("Microsoft YaHei", size or 22),
            ))
            BaseStyles.fonts_changed.emit(BaseStyles.current_font_config())
        qt_application.processEvents()
        for name, icon_name, raw_type in (
            ("..", "arrow-u-up-left.svg", "Folder"),
            ("Documents", "folder.svg", "Folder"),
            ("alias", "link.svg", "Link"),
            ("notes.txt", "file-txt.svg", "TXT"),
        ):
            item = items[name]
            assert page.table.model().index(item.row(), page.TYPE_COL) == item
            assert item.data(Qt.ItemDataRole.UserRole) == raw_type
            actual = item.data(Qt.ItemDataRole.DecorationRole).pixmap(QSize(24, 24)).toImage()
            expected = file_explorer_icon(icon_name).pixmap(QSize(24, 24)).toImage()
            assert not actual.isNull() and actual == expected
        assert page.table.selectionModel().isSelected(items["Documents"])
        assert page.current_path == "/storage/emulated/0"
        assert page.history == [] and page.forward_stack == []
    finally:
        page.close()
        for translator in translators:
            qt_application.removeTranslator(translator)
            translator.deleteLater()


def test_file_explorer_workspace_has_one_header_and_keeps_standalone_title(
    qt_application, monkeypatch
):
    monkeypatch.setattr(FileExplorerPage, "_refresh", Mock())
    frame = build_main_frame(
        screen_adapter=_FakeScreenAdapter(_FakeScreen("files", QSize(1600, 1100)))
    )
    try:
        frame.show()
        host = frame._workspace_feature_hosts["devices"]
        host.set_device_context(["demo-a"], ["demo-a"])
        assert frame._open_workspace_feature("devices", "files", device_id="demo-a")
        qt_application.processEvents()
        page = host.stack.currentWidget()
        assert page.property("workspace_embedded") is True
        assert not page.header_card.isVisibleTo(frame)
        assert page.path_field.isVisibleTo(frame)
        assert page.table.isVisibleTo(frame)
        assert page.status_bar.isVisibleTo(frame)
        page.set_workspace_embedded(False)
        assert page.header_card.isVisibleTo(frame)
        assert page.dialog_title.text() == "File Explorer"
    finally:
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()


@pytest.mark.parametrize("order", [Qt.SortOrder.AscendingOrder, Qt.SortOrder.DescendingOrder])
def test_file_explorer_icon_types_preserve_string_sort_and_accessibility(qt_application, order):
    page = FileExplorerPage(device_ip="demo-a")
    page._on_ls_result(LISTING, False)
    page.table.sortByColumn(page.TYPE_COL, order)
    types = [page._file_type_at(row) for row in range(page.table.rowCount())]
    assert types == sorted(["Folder", "Folder", "APK", "PNG", "TXT"],
                           reverse=order == Qt.SortOrder.DescendingOrder)
    for row, file_type in enumerate(types):
        item = QPersistentModelIndex(page.table.model().index(row, page.TYPE_COL))
        assert _paint_option(page, row, page.TYPE_COL).text == ""
        assert _paint_option(page, row, page.NAME_COL).text == page._file_name_at(row)
        assert not item.data(Qt.ItemDataRole.DecorationRole).isNull()
        assert not item.data(Qt.ItemDataRole.ToolTipRole)
        assert item.data(Qt.ItemDataRole.AccessibleTextRole) == file_type
    page.close()


def test_file_explorer_icon_only_rows_keep_parent_folder_symlink_and_file_navigation(
    qt_application, monkeypatch
):
    page = FileExplorerPage(device_ip="demo-a")
    page._on_ls_result(LISTING, False)
    go_parent = Mock()
    navigate = Mock()
    view_or_pull = Mock()
    monkeypatch.setattr(page._list_controller, "_go_parent", go_parent)
    monkeypatch.setattr(page._list_controller, "_navigate", navigate)
    monkeypatch.setattr(page, "_view_or_pull", view_or_pull)
    for name in ("..", "Documents", "notes.txt"):
        row = next(row for row in range(page.table.rowCount())
                   if page._file_name_at(row) == name)
        assert _paint_option(page, row, page.TYPE_COL).text == ""
        page._on_double_click(row, page.TYPE_COL)
    go_parent.assert_called_once_with()
    navigate.assert_called_once_with("/storage/emulated/0/Documents")
    view_or_pull.assert_called_once_with("notes.txt")
    page.symlink_targets["Documents"] = "/shared/documents"
    row = next(row for row in range(page.table.rowCount())
               if page._file_name_at(row) == "Documents")
    page._on_double_click(row, page.NAME_COL)
    navigate.assert_called_with("/shared/documents")
    page.close()


@pytest.mark.parametrize("theme", ["Light", "Dark"])
@pytest.mark.parametrize("font_size", [12, 22])
def test_file_explorer_type_icons_stay_visible_in_narrow_theme_and_font_changes(
    qt_application, monkeypatch, theme, font_size
):
    monkeypatch.setattr(BaseStyles, "font_for_role", classmethod(
        lambda _cls, role, size=None: QFont("Microsoft YaHei", size or font_size)
    ))
    page = FileExplorerPage(device_ip="demo-a")
    page.prepare_for_workspace()
    workspace = QScrollArea()
    workspace.setWidgetResizable(True)
    workspace.setWidget(page)
    workspace.resize(480, 700)
    page._on_ls_result(LISTING, False)
    workspace.show()
    BaseStyles.switch_theme("Dark" if theme == "Light" else "Light")
    BaseStyles.switch_theme(theme)
    qt_application.processEvents()
    header = page.table.horizontalHeader()
    assert page.table.columnWidth(page.TYPE_COL) < 92
    assert page.table.columnWidth(page.TYPE_COL) >= page.table.iconSize().width() + 16
    assert page.table.columnWidth(page.TYPE_COL) >= header.fontMetrics().horizontalAdvance("Type")
    item = page.table.model().index(0, page.TYPE_COL)
    cell = page.table.visualRect(item)
    assert page.table.viewport().rect().contains(cell)
    assert not item.data(Qt.ItemDataRole.DecorationRole).pixmap(page.table.iconSize()).isNull()
    assert _paint_option(page, 0, page.TYPE_COL).text == ""
    assert workspace.width() == 480
    right = page.table.mapTo(workspace.viewport(), cell.topRight()).x()
    assert right < workspace.viewport().width()
    page.close()
    workspace.close()


@pytest.mark.parametrize("width", [700, 1100])
@pytest.mark.parametrize("content", ["loading", "text", "image", "output", "error"])
def test_file_preview_close_restores_full_file_list_and_can_reopen(
    qt_application, width, content
):
    page = FileExplorerPage(device_ip="demo-a")
    page.resize(width, 700)
    page._on_ls_result(LISTING, False)
    page.show()
    # Cocoa 在 show 之后异步激活宿主，先等焦点能进入页面，再验证关闭预览的焦点归还。
    activate_test_window(page)
    wait_until(qt_application, page.isActiveWindow)
    names = [page._file_name_at(row) for row in range(page.table.rowCount())]
    image = QPixmap(90, 160)
    image.fill(Qt.GlobalColor.blue)
    try:
        if content == "loading":
            page._begin_preview_request("notes.txt")
        elif content == "text":
            page._show_text_preview("notes.txt", "hello", "/sdcard/notes.txt")
        elif content == "image":
            page._show_image_preview("demo.png", image)
        elif content == "output":
            page._show_script_output("demo.sh", "done", False)
        else:
            page._show_preview_error("notes.txt", "Unable to read file")
        qt_application.processEvents()
        assert page.preview_panel.isVisible()
        close_button = page.preview_back_btn if width < 880 else page.preview_close_btn
        assert close_button.isVisible()
        QTest.mouseClick(close_button, Qt.MouseButton.LeftButton)
        qt_application.processEvents()

        assert not page.preview_panel.isVisible()
        assert page.table.isVisible()
        assert page.table.hasFocus()
        assert abs(page.browser_panel.width() - page.content_splitter.width()) <= 2
        assert [page._file_name_at(row) for row in range(page.table.rowCount())] == names
        assert page.preview_image._source_pixmap.isNull()
        assert not page.preview_image._fit_timer.isActive()

        for resized_width in (700, 1100, width):
            page.resize(resized_width, 700)
            qt_application.processEvents()
            assert not page.preview_panel.isVisible()
            assert page.table.isVisible()
            assert abs(page.browser_panel.width() - page.content_splitter.width()) <= 2

        page._show_image_preview("demo.png", image)
        qt_application.processEvents()
        assert page.preview_panel.isVisible()
        assert page.preview_image.isVisible()
        assert page.browser_panel.isVisible() is (width >= 880)
        assert close_button.isVisible()
        QTest.mouseClick(close_button, Qt.MouseButton.LeftButton)
        qt_application.processEvents()
        assert not page.preview_panel.isVisible()
        assert page.table.isVisible()
    finally:
        page.close()


@pytest.mark.parametrize("width", [952, 500])
@pytest.mark.parametrize("font_size", [12, 22])
def test_file_explorer_command_bar_keeps_root_inline_and_narrow_actions_reachable(
    qt_application, monkeypatch, width, font_size
):
    monkeypatch.setattr(BaseStyles, "font_for_role", classmethod(
        lambda _cls, role, size=None: QFont("Microsoft YaHei", size or font_size)
    ))
    page = FileExplorerPage(device_ip="demo-a")
    page.prepare_for_workspace()
    page.resize(width, 800)
    page.show()
    qt_application.processEvents()
    try:
        assert page.width() == width
        bar = page.command_bar
        assert isinstance(bar, CommandBar)
        assert len(bar.actions()) == 6
        assert len(bar.commandButtons) == 6
        assert page.root_cb.parentWidget() is not bar
        assert abs(page.root_cb.geometry().center().y() - bar.geometry().center().y()) <= 2
        assert page.root_cb.geometry().left() > bar.geometry().right()
        assert page.rect().contains(page.root_cb.geometry())
        path_y = page.path_field.mapTo(page, page.path_field.rect().center()).y()
        for button in (page.back_btn, page.fwd_btn, page.up_btn):
            assert abs(button.mapTo(page, button.rect().center()).y() - path_y) <= 2
        for button in (*bar.commandButtons, bar.moreButton):
            assert button.height() >= button.fontMetrics().height() + 12
            if button.isVisible():
                assert bar.rect().contains(button.geometry())
        assert bar.height() <= max(button.height() for button in bar.commandButtons) + 2
        if width == 500:
            assert bar.moreButton.isVisible()
            menus = []
            monkeypatch.setattr(
                "qfluentwidgets.components.widgets.command_bar.CommandMenu.exec",
                lambda menu, *_args, **_kwargs: menus.append(menu),
            )
            QTest.mouseClick(bar.moreButton, Qt.MouseButton.LeftButton)
            assert len(menus) == 1
            visible_actions = {
                button.action() for button in bar.commandButtons if button.isVisible()
            }
            assert set(menus[0].actions()) | visible_actions == set(bar.actions())
            assert set(menus[0].actions()).isdisjoint(visible_actions)
    finally:
        page.close()


def test_file_explorer_overflow_actions_follow_selection_and_loading(qt_application, monkeypatch):
    submitted = []
    monkeypatch.setattr(
        "models.file_explorer_worker.ADBWorker.start", lambda worker: submitted.append(worker)
    )
    monkeypatch.setattr(
        "models.file_explorer_worker.TransferWorker.start", lambda worker: submitted.append(worker)
    )
    monkeypatch.setattr("core.exec.CommandRunner.run", Mock(side_effect=AssertionError("real ADB")))
    monkeypatch.setattr(
        "core.exec.ProcessRunner.start", Mock(side_effect=AssertionError("real process"))
    )
    page = FileExplorerPage(device_ip="demo-a")
    page.prepare_for_workspace()
    page.resize(500, 700)
    page.show()
    qt_application.processEvents()
    menus = []
    monkeypatch.setattr(
        "qfluentwidgets.components.widgets.command_bar.CommandMenu.exec",
        lambda menu, *_args, **_kwargs: menus.append(menu),
    )
    try:
        page.set_device_selected(True)
        assert all(action.isEnabled() for action in page.command_bar.actions())
        QTest.mouseClick(page.command_bar.moreButton, Qt.MouseButton.LeftButton)
        assert menus and menus[0].actions()
        page.set_device_selected(False)
        assert all(not action.isEnabled() for action in menus[0].actions())
        for action in page.command_bar.actions():
            action.trigger()
        assert submitted == []
        page.set_device_selected(True)
        page._set_directory_loading(True)
        assert page.refresh_action.isEnabled()
        assert all(not action.isEnabled() for action in page.command_bar.actions()
                   if action is not page.refresh_action)
        page._set_directory_loading(False)
        page.refresh_action.trigger()
        assert len(submitted) == 1
        assert submitted[0].device_ip == "demo-a"
    finally:
        page.close()


def test_file_explorer_main_window_toolbar_does_not_force_horizontal_scroll(
    qt_application, monkeypatch
):
    monkeypatch.setattr(FileExplorerPage, "_refresh", Mock())
    monkeypatch.setattr("core.exec.CommandRunner.run", Mock(side_effect=AssertionError("real ADB")))
    monkeypatch.setattr(
        "core.exec.ProcessRunner.start", Mock(side_effect=AssertionError("real process"))
    )
    frame = build_main_frame(
        screen_adapter=_FakeScreenAdapter(_FakeScreen("files", QSize(1600, 1100)))
    )
    try:
        frame._on_devices_updated(["demo-a"])
        frame._global_device_bar.selection_requested.emit(["demo-a"])
        frame.show()
        frame.navigationInterface.widget("filesPage").click()
        wait_until(qt_application, lambda: (
            frame.navigationInterface.panel.expandAni.state() == QAbstractAnimation.State.Stopped
            and frame._page_transition.animation.state() == QAbstractAnimation.State.Stopped
        ))
        host = frame._workspace_feature_hosts["devices"]
        page = host.stack.currentWidget()
        for window_width in (1048, 860, 1048):
            frame.resize(window_width, 900)
            qt_application.processEvents()
            frame.navigationInterface.panel.collapse()
            wait_until(qt_application, lambda: (
                frame.navigationInterface.panel.expandAni.state()
                == QAbstractAnimation.State.Stopped
                and frame.navigationInterface.width() == 42
            ))
            wait_for_stable_geometry(qt_application, (frame, page, page.command_bar, page.table))
            assert frame.size() == QSize(window_width, 900)
            assert frame.navigationInterface.width() == 42
            assert page.width() == window_width - 42
            assert host.content_scroll.horizontalScrollBar().maximum() == 0
            assert mapped_rect(page.command_bar, frame).left() == 42 + 10
            assert mapped_rect(page.root_cb, page).bottom() < mapped_rect(page.table, page).top()
            for selected in (False, True):
                frame._global_device_bar.selection_requested.emit(["demo-a"] if selected else [])
                qt_application.processEvents()
                assert host.content_scroll.horizontalScrollBar().maximum() == 0
                assert page.command_bar.height() == page.command_bar.commandButtons[0].height()
                assert all(action.isEnabled() == selected for action in page.command_bar.actions())
    finally:
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()


@pytest.mark.parametrize("error", [False, True])
def test_file_preview_ignores_dismissed_results_and_accepts_new_request(qt_application, error):
    page = FileExplorerPage(device_ip="demo-a")
    page.resize(1100, 700)
    page.show()
    try:
        previous_request = page._begin_preview_request("old.txt")
        qt_application.processEvents()
        QTest.mouseClick(page.preview_close_btn, Qt.MouseButton.LeftButton)
        page._view_controller._show_text_viewer(
            "old.txt", "late text", error, "/sdcard/old.txt", request_id=previous_request
        )
        page._show_script_output("old.sh", "late output", error, request_id=previous_request)
        qt_application.processEvents()
        assert not page.preview_panel.isVisible()
        assert page.table.isVisible()

        current_request = page._begin_preview_request("current.txt")
        page._view_controller._show_text_viewer(
            "current.txt", "current text", False, "/sdcard/current.txt", request_id=current_request
        )
        page._view_controller._show_text_viewer(
            "old.txt", "late text", error, "/sdcard/old.txt", request_id=previous_request
        )
        qt_application.processEvents()
        assert page.preview_panel.isVisible()
        assert page.preview_title.text() == "current.txt"
        assert page.preview_text_edit.toPlainText() == "current text"
        assert page.preview_stack.currentWidget() is page.preview_text_page
    finally:
        page.close()


@pytest.mark.parametrize("error", [False, True])
def test_file_preview_closed_image_result_cleans_temporary_download(
    qt_application, tmp_path, error
):
    page = FileExplorerPage(device_ip="demo-a")
    page.resize(1100, 700)
    page.show()
    image_path = tmp_path / "preview.png"
    image = QPixmap(90, 160)
    image.fill(Qt.GlobalColor.blue)
    assert image.save(str(image_path))
    page._view_controller._temporary_files.add(str(image_path))
    try:
        request = page._begin_preview_request("preview.png")
        qt_application.processEvents()
        QTest.mouseClick(page.preview_close_btn, Qt.MouseButton.LeftButton)
        page._show_image(request, "preview.png", str(image_path), "", error=error)
        qt_application.processEvents()
        assert not page.preview_panel.isVisible()
        assert page.table.isVisible()
        assert not image_path.exists()
        assert page.preview_image._source_pixmap.isNull()
    finally:
        page.close()


pytestmark = pytest.mark.usefixtures("isolated_settings_client_detection")
