"""验证固定会话的全部新操作服从当前设备选择，已启动资源仍可收尾。"""

from unittest.mock import Mock

import pytest
from PySide6.QtCore import QPersistentModelIndex, QPoint, Qt
from PySide6.QtGui import QContextMenuEvent, QFont
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QPushButton, QWidget
from qfluentwidgets import FluentIcon, RoundMenu

from gui.dialogs.app_manager import AppManagerPage
from gui.dialogs.file_explorer import FileExplorerPage
from gui.dialogs.fluent_dialog import FluentDialog
from gui.pages.workspace_features import WorkspaceFeatureHost
from models.app_manager_worker import AppManagerWorker
from models.file_explorer_worker import ADBWorker, TransferWorker
from tests.ui_geometry_helpers import mapped_rect, wait_for_stable_geometry


@pytest.fixture
def submitted_workers(monkeypatch):
    submitted = []
    for worker_class in (ADBWorker, TransferWorker, AppManagerWorker):
        monkeypatch.setattr(worker_class, "start", lambda worker: submitted.append(worker))
    monkeypatch.setattr("core.exec.CommandRunner.run", Mock(side_effect=AssertionError("real ADB")))
    monkeypatch.setattr(
        "core.exec.ProcessRunner.start", Mock(side_effect=AssertionError("real process"))
    )
    return submitted


def _host_page(page_class):
    host = WorkspaceFeatureHost("audit", "Audit", QWidget())
    host.register_feature("feature", "Feature", FluentIcon.FOLDER,
                          lambda key: page_class(device_ip=key.device_id))
    host.set_device_context(["device-a"], ["device-a", "device-b"])
    host.open_feature("feature")
    page = host.stack.currentWidget()
    if isinstance(page, FileExplorerPage):
        page._on_ls_result("", False, request_id=page._refresh_request_id,
                           requested_path=page.current_path)
        page._show_text_preview("note.txt", "cached content", page.current_path + "/note.txt")
    else:
        page._accept_android_user(0)
        page._populate([("Demo", "com.example.demo", "Enabled", "User")],
                       request_id=page._active_load_request)
        page._on_load_worker_finished(page._active_load_request)
        page.selected_packages.add("com.example.demo")
        page._sync_selection_views()
        page.open_details("com.example.demo")
        page.details_page._op([], ["android.permission.CAMERA"], [])
        page.details_page.requested_list.item(0).setCheckState(Qt.CheckState.Checked)
    return host, page


@pytest.mark.parametrize("selected,connected", [
    ([], ["device-a", "device-b"]),
    (["device-b"], ["device-a", "device-b"]),
    (["device-a"], ["device-b"]),
])
@pytest.mark.parametrize("page_class", [FileExplorerPage, AppManagerPage])
def test_fixed_page_rejects_new_operations_without_selected_online_target(
    page_class, selected, connected, submitted_workers
):
    host, page = _host_page(page_class)
    assert submitted_workers
    host.set_device_context(selected, connected)
    submitted_workers.clear()
    assert page.device_ip == "device-a"
    if isinstance(page, FileExplorerPage):
        assert not page.refresh_action.isEnabled()
        assert not page.preview_save_device_btn.isEnabled()
        assert page.preview_save_as_btn.isEnabled()
        page.preview_save_device_btn.click()
        page.path_field.setText("/sdcard/other")
        page.path_field.returnPressed.emit()
        page._save_preview_to_device()
        page._view_file("note.txt")
        page._delete_item("note.txt")
        page._install_apk("demo.apk")
        page._exec_script("demo.sh")
        page._show_props("note.txt", False)
        assert page._run_adb("shell", "id") is None
        assert page._run_transfer("pull", "/sdcard/note.txt", "unused") is None
        assert page.preview_text_edit.toPlainText() == "cached content"
    else:
        assert not page.refresh_btn.isEnabled()
        page._launch("com.example.demo")
        page._modify_one("clear", "com.example.demo")
        page._modify_selected("disable")
        page._load_apps()
        page._load_visible_details()
        page._view_mode = True
        page._icons_controller._visible_packages = lambda: ["com.example.demo"]
        page._icons_controller._load_visible()
        page.details_page._mp("grant")
        page.details_page._rp()
        assert page.model.rowCount() == 1
        assert not page.details_page.grant_btn.isEnabled()
    assert submitted_workers == []


@pytest.mark.parametrize("selected,connected", [
    ([], ["device-a", "device-b"]),
    (["device-a"], ["device-b"]),
])
def test_cached_file_rows_remain_scrollable_without_operation_access(
    qt_application, submitted_workers, selected, connected,
):
    """失选和离线仍能读到缓存末行，真实交互不能越过设备命令准入。"""
    host, page = _host_page(FileExplorerPage)
    page._close_preview()
    page._on_ls_result("\n".join(
        f"drwxr-xr-x 2 shell shell 4096 Sep 05 folder-{index:03}"
        for index in range(100)
    ), False)
    host.resize(800, 650)
    host.show()
    qt_application.processEvents()
    try:
        table = page.table
        table.setCurrentCell(0, page.NAME_COL)
        cached_items = tuple(
            QPersistentModelIndex(table.model().index(row, page.NAME_COL))
            for row in range(table.rowCount())
        )
        assert len(cached_items) == 101
        host.set_device_context(selected, connected)
        submitted_workers.clear()
        table.setFocus()
        if qt_application.platformName() == "cocoa":
            # macOS 表格按页移动；每次按键必须确实推进当前行，直至缓存末尾。
            for _ in range(table.rowCount()):
                before = table.currentRow()
                if before == table.rowCount() - 1:
                    break
                QTest.keyClick(table, Qt.Key.Key_PageDown)
                assert table.currentRow() > before
        else:
            QTest.keyClick(table, Qt.Key.Key_End, Qt.KeyboardModifier.ControlModifier)
        qt_application.processEvents()
        assert table.currentRow() == table.rowCount() - 1
        assert table.verticalScrollBar().value() > 0
        assert table.viewport().rect().intersects(table.visualRect(cached_items[-1]))
        assert page._file_name_at(table.currentRow()) == "folder-099"

        point = table.visualRect(cached_items[-1]).center()
        double_clicked = QSignalSpy(table.doubleClicked)
        context_requested = QSignalSpy(table.customContextMenuRequested)
        QTest.mouseClick(table.viewport(), Qt.MouseButton.LeftButton, pos=point)
        QTest.mouseDClick(table.viewport(), Qt.MouseButton.LeftButton, pos=point)
        QTest.mouseRelease(table.viewport(), Qt.MouseButton.LeftButton, pos=point)
        context_event = QContextMenuEvent(
            QContextMenuEvent.Reason.Mouse, point, table.viewport().mapToGlobal(point),
        )
        qt_application.sendEvent(table.viewport(), context_event)
        assert double_clicked.count() == 1
        assert context_requested.count() == 1
        QTest.keyClick(table, Qt.Key.Key_Return)
        page.path_field.setText("/sdcard/other")
        QTest.keyClick(page.path_field, Qt.Key.Key_Return)
        qt_application.processEvents()
        assert submitted_workers == []
        assert not any(menu.isVisible() for menu in page.findChildren(RoundMenu))
        assert not page.path_field.isEnabled()
        assert not page.refresh_action.isEnabled()
        assert all(not action.isEnabled() for action in page.command_bar.actions())
        assert tuple(
            table.model().index(row, page.NAME_COL) for row in range(table.rowCount())
        ) == cached_items
        page._set_directory_loading(True)
        assert not table.isEnabled()
        page._set_directory_loading(False)
        assert table.isEnabled()
        page.request_dispose("test")
        assert not table.isEnabled()
    finally:
        host.shutdown()
        host.close()


@pytest.mark.parametrize("page_class", [FileExplorerPage, AppManagerPage])
def test_fixed_page_uses_only_its_selected_device_in_multi_selection(page_class, submitted_workers):
    host, page = _host_page(page_class)
    host.set_device_context(["device-a", "device-b"], ["device-a", "device-b"])
    submitted_workers.clear()
    if isinstance(page, FileExplorerPage):
        page._save_preview_to_device()
    else:
        page._launch("com.example.demo")
    assert len(submitted_workers) == 1
    assert submitted_workers[0].device_ip == "device-a"


@pytest.mark.parametrize("page_class,action,args,dialog_path,result", [
    (FileExplorerPage, "_push_file", (),
     "gui.dialogs.file_explorer_ops.QFileDialog.getOpenFileNames",
     (["demo.txt"], "")),
    (FileExplorerPage, "_mkdir", (), "gui.dialogs.file_explorer_ops.FluentInputDialog.getText",
     ("new-folder", True)),
    (AppManagerPage, "_restore_apps", (),
     "gui.dialogs.app_manager_batch.QFileDialog.getOpenFileNames",
     (["demo.zip"], "")),
    (AppManagerPage, "_backup_selected", (),
     "gui.dialogs.app_manager_batch.QFileDialog.getExistingDirectory", "unused"),
    (AppManagerPage, "_backup_one", ("com.example.demo",),
     "gui.dialogs.app_manager_batch.QFileDialog.getExistingDirectory", "unused"),
])
def test_modal_submission_rechecks_device_after_dialog_returns(
    page_class, action, args, dialog_path, result, submitted_workers, monkeypatch
):
    host, page = _host_page(page_class)
    submitted_workers.clear()

    def choose(*_args, **_kwargs):
        host.set_device_context([], ["device-a", "device-b"])
        return result

    monkeypatch.setattr(dialog_path, choose)
    if isinstance(page, AppManagerPage):
        monkeypatch.setattr(page, "_global_save_dir", lambda: "unused")
    getattr(page, action)(*args)
    assert submitted_workers == []


def test_root_pull_stops_next_transfer_but_cleans_prepared_file(submitted_workers):
    host, page = _host_page(FileExplorerPage)
    host.set_device_context([], ["device-a", "device-b"])
    submitted_workers.clear()
    page._finish_root_pull("", False, "note.txt", "/data/local/tmp/note.txt", "unused")
    assert len(submitted_workers) == 1
    worker = submitted_workers[0]
    assert isinstance(worker, ADBWorker)
    assert worker.device_ip == "device-a"
    assert "rm " in worker.args[1]


def test_started_transfer_finishes_on_original_device_without_refresh_after_deselection(
    submitted_workers
):
    host, page = _host_page(FileExplorerPage)
    submitted_workers.clear()
    page._finish_root_pull("", False, "note.txt", "/data/local/tmp/note.txt", "unused")
    transfer = submitted_workers[-1]
    assert isinstance(transfer, TransferWorker)
    callback = page._worker_ui_bindings[transfer][-1][1]
    host.set_device_context(["device-b"], ["device-a", "device-b"])
    submitted_workers.clear()
    callback("", False, "unused")
    assert submitted_workers == []
    page._prune_worker(transfer)
    assert len(submitted_workers) == 1
    cleanup = submitted_workers[0]
    assert cleanup.device_ip == "device-a"
    assert "rm " in cleanup.args[1]
    assert not transfer._aborted.is_set()


def test_finished_app_batch_does_not_schedule_unselected_device_refresh(submitted_workers):
    host, page = _host_page(AppManagerPage)
    submitted_workers.clear()
    page._modify_selected("disable")
    worker = submitted_workers[-1]
    host.set_device_context(["device-b"], ["device-a", "device-b"])
    assert not worker._aborted.is_set()
    submitted_workers.clear()
    page._on_batch_worker_finished(worker)
    assert page._batch_workers == set()
    assert submitted_workers == []


def test_embedded_pages_wait_for_host_selection_before_initial_load(submitted_workers):
    for page_class in (FileExplorerPage, AppManagerPage):
        page = page_class(device_ip="device-a")
        page.prepare_for_workspace()
        page.activate()
    assert submitted_workers == []


@pytest.mark.parametrize("page_class", [FileExplorerPage, AppManagerPage])
def test_open_context_menu_rechecks_before_action_trigger(
    page_class, submitted_workers, monkeypatch
):
    host, page = _host_page(page_class)
    menu = page._create_context_menu()
    monkeypatch.setattr(page, "_create_context_menu", lambda: menu)
    if isinstance(page, FileExplorerPage):
        page._on_ls_result("-rw-r--r-- 1 shell shell 1 Sep 05 note.txt", False)
        monkeypatch.setattr(page.table, "indexAt", lambda _pos: page.table.model().index(1, 0))
        action_text = "Delete"
    else:
        monkeypatch.setattr(page.tree, "indexAt", lambda _pos: page.proxy.index(0, 0))
        action_text = "卸载"

    def execute(_pos):
        action = next(action for action in menu.actions() if action.text() == action_text)
        host.set_device_context(["device-b"], ["device-a", "device-b"])
        action.trigger()

    monkeypatch.setattr(menu, "exec", execute)
    submitted_workers.clear()
    page._context_menu(QPoint())
    assert submitted_workers == []


def _change_file_context(page, change):
    if change in ("navigate", "refresh"):
        path = "/another" if change == "navigate" else page.current_path
        page._refresh(requested_path=path, navigation_action="push")
        page._on_ls_result(
            "-rw-r--r-- 1 shell shell 42 Sep 05 note.txt", False,
            request_id=page._refresh_request_id, requested_path=path,
        )
        assert page.current_path == path
    elif change == "reconnect":
        page.set_device_connected(False)
        page.set_device_connected(True)
    elif change == "reselect":
        page.set_device_selected(False)
        page.set_device_selected(True)
    elif change == "root":
        page.root_cb.setChecked(True)
    elif change == "leave":
        page.deactivate()
        page.activate()
    else:
        page.set_device_connected(True)
        page.set_device_selected(True)
    assert page._can_use_directory_snapshot()


@pytest.mark.parametrize("change", [
    "unchanged", "navigate", "refresh", "reconnect", "reselect", "root", "leave",
])
def test_file_menu_delete_keeps_original_directory_and_access(
    change, submitted_workers, monkeypatch,
):
    """即使新目录有同名文件或原设备恢复在线，旧菜单也不能重新取得删除资格。"""
    _host, page = _host_page(FileExplorerPage)
    page._on_ls_result("-rw-r--r-- 1 shell shell 1 Sep 05 note.txt", False)
    row = next(i for i in range(page.table.rowCount()) if page._file_name_at(i) == "note.txt")
    menu = page._create_context_menu()
    monkeypatch.setattr(page, "_create_context_menu", lambda: menu)
    monkeypatch.setattr(page.table, "indexAt", lambda _pos: page.table.model().index(row, 0))
    monkeypatch.setattr(menu, "exec", lambda _pos: None)
    page._context_menu(QPoint())
    delete = next(action for action in menu.actions() if action.text() == "Delete")
    _change_file_context(page, change)
    assert page._file_name_at(row) == "note.txt"
    submitted_workers.clear()
    delete.trigger()
    if change == "unchanged":
        worker, = submitted_workers
        assert worker.device_ip == "device-a"
        assert worker.args[1] == "rm -rf '/storage/emulated/0/note.txt'"
    else:
        assert submitted_workers == []


@pytest.mark.parametrize("change", ["unchanged", "navigate", "reconnect"])
def test_file_rename_rechecks_directory_after_input(change, submitted_workers, monkeypatch):
    """输入框中的嵌套事件循环不能将重命名重定向到另一份目录快照。"""
    _host, page = _host_page(FileExplorerPage)

    def choose(*_args, **_kwargs):
        _change_file_context(page, change)
        submitted_workers.clear()
        return "renamed.txt", True

    monkeypatch.setattr("gui.dialogs.file_explorer_ops.FluentInputDialog.getText", choose)
    page._rename_item("note.txt")
    if change == "unchanged":
        worker, = submitted_workers
        assert worker.device_ip == "device-a"
        assert (
            "mv -nT -- '/storage/emulated/0/note.txt' '/storage/emulated/0/renamed.txt'"
            in worker.args[1]
        )
    else:
        assert submitted_workers == []


@pytest.mark.parametrize("page_class", [FileExplorerPage, AppManagerPage])
def test_double_click_does_not_start_unselected_session_and_reselection_restores_actions(
    page_class, submitted_workers
):
    host, page = _host_page(page_class)
    host.set_device_context([], ["device-a", "device-b"])
    submitted_workers.clear()
    if isinstance(page, FileExplorerPage):
        page._on_ls_result("drwxr-xr-x 2 shell shell 4096 Sep 05 folder", False)
        page.table.doubleClicked.emit(page.table.model().index(1, 0))
    else:
        page.close_details()
        page._icon_double_click(page.icon_list.topLevelItem(0))
        assert not page._details_open
    assert submitted_workers == []
    host.set_device_context(["device-a"], ["device-a", "device-b"])
    if isinstance(page, FileExplorerPage):
        assert page.refresh_action.isEnabled()
        page.refresh_action.trigger()
    else:
        assert page.refresh_btn.isEnabled()
        page.refresh_btn.click()
    assert len(submitted_workers) == 1
    assert submitted_workers[0].device_ip == "device-a"


def test_permission_dialog_tracks_access_change_and_rejects_stale_apply(
    submitted_workers, monkeypatch
):
    host, page = _host_page(FileExplorerPage)
    submitted_workers.clear()

    def execute(dialog):
        worker = submitted_workers[-1]
        callback = page._worker_ui_bindings[worker][0][1]
        callback("644", False)
        apply = next(button for button in dialog.findChildren(QPushButton)
                     if button.text() == "Apply")
        assert apply.isEnabled()
        host.set_device_context([], ["device-a", "device-b"])
        assert not apply.isEnabled()
        submitted_workers.clear()
        apply.clicked.emit()
        assert submitted_workers == []
        return 0

    monkeypatch.setattr(FluentDialog, "exec", execute)
    page._show_chmod("note.txt", False)


@pytest.mark.parametrize("page_class", [FileExplorerPage, AppManagerPage])
def test_page_badge_distinguishes_selection_from_connection_across_theme_refresh(
    page_class, submitted_workers
):
    page = page_class(device_ip="device-a")
    assert page.status_badge.text() == "就绪"
    page.prepare_for_workspace()
    assert page.status_badge.text() == "未选为操作目标"
    for connected, selected, expected in (
        (True, True, "就绪"),
        (True, False, "未选为操作目标"),
        (False, False, "离线"),
        (True, False, "未选为操作目标"),
        (True, True, "就绪"),
        (False, True, "离线"),
    ):
        page.set_device_selected(selected)
        page.set_device_connected(connected)
        assert page.status_badge.text() == expected
        page._apply_theme()
        assert page.status_badge.text() == expected
    assert submitted_workers == []


def test_app_manager_unselected_activation_does_not_show_load_failure(submitted_workers):
    page = AppManagerPage(device_ip="device-a")
    page.prepare_for_workspace()
    page.activate()
    assert submitted_workers == []
    assert page.load_state == "idle"
    assert page.load_error_panel.isHidden()
    assert not page.refresh_btn.isEnabled()
    assert "勾选" in page.status_bar.text()
    page.set_device_selected(True)
    page.refresh_btn.click()
    assert len(submitted_workers) == 1
    assert page.load_state == "loading"


def test_app_manager_rejected_refresh_preserves_actual_load_error(submitted_workers):
    page = AppManagerPage(device_ip="device-a")
    page._set_load_state("error", "Demo load failure")
    page.set_device_selected(False)
    assert page._load_apps() is False
    assert page.load_state == "error"
    assert page.load_error_label.text() == "Demo load failure"
    assert not page.load_error_panel.isHidden()
    assert submitted_workers == []


@pytest.mark.parametrize("attempt_refresh", [False, True])
def test_app_manager_reselection_replaces_only_stale_admission_hint(
    submitted_workers, attempt_refresh
):
    page = AppManagerPage(device_ip="device-a")
    page.prepare_for_workspace()
    if attempt_refresh:
        assert page._load_apps() is False
    assert "勾选" in page.status_bar.text()
    page.set_device_selected(True)
    assert page.status_bar.text() == "就绪"
    assert page.refresh_btn.isEnabled()
    assert submitted_workers == []


@pytest.mark.parametrize("state,message", [
    ("error", "Demo load failure"),
    ("loading", "正在加载已安装应用…"),
    ("batch", "正在执行批量操作，请等待完成。"),
])
def test_app_manager_reselection_recovers_existing_work_status(submitted_workers, state, message):
    page = AppManagerPage(device_ip="device-a")
    if state == "batch":
        page._batch_workers.add(Mock())
    else:
        page._set_load_state(state, message)
        page._load_in_progress = state == "loading"
    page.set_device_selected(False)
    assert "勾选" in page.status_bar.text()
    page.set_device_selected(True)
    assert page.status_bar.text() == message
    assert page.load_error_panel.isHidden() is (state != "error")
    assert submitted_workers == []
    page._batch_workers.clear()
    page._load_in_progress = False


@pytest.mark.parametrize("message", [
    "Demo load failure", "正在加载已安装应用…", "正在执行批量操作，请等待完成。", "操作已完成",
])
def test_app_manager_reselection_keeps_current_non_admission_message(submitted_workers, message):
    page = AppManagerPage(device_ip="device-a")
    page.prepare_for_workspace()
    page.status_bar.setText(message)
    page.set_device_selected(True)
    assert page.status_bar.text() == message
    assert submitted_workers == []


@pytest.mark.parametrize("width", [404, 748, 952, 1200])
def test_app_manager_selection_preserves_filter_geometry_without_duplicate_badge(
    qt_application, submitted_workers, width
):
    """设备状态留在宿主页头与辅助说明，选择变更不再挤压应用筛选和列表。"""
    page = AppManagerPage(device_ip="device-a")
    page.prepare_for_workspace()
    page.resize(width, 800)
    page.show()
    controls = (*page._top_controls, page.stack)
    initial = None
    for selected in (True, False, True):
        page.set_device_selected(selected)
        page._reflow_top_controls()
        wait_for_stable_geometry(qt_application, (page, *controls))
        geometry = tuple(mapped_rect(control, page) for control in page._top_controls)
        signature = (geometry, mapped_rect(page.stack, page).top())
        if initial is None:
            initial = signature
        assert signature == initial
        assert not page.status_badge.isVisibleTo(page)
        assert page.status_badge.text() in page.search_input.accessibleDescription()
        assert page.search_input.toolTip() == page.search_input.accessibleDescription()
        assert page.load_error_panel.isHidden()
    assert submitted_workers == []


def test_app_manager_large_font_selection_keeps_rows_at_fit_boundary(
    qt_application, submitted_workers
):
    """临界宽度只由应用筛选控件决定，选中或未选状态不会改变行数。"""
    page = AppManagerPage(device_ip="device-a")
    page.prepare_for_workspace()
    font = QFont(page.font())
    font.setPixelSize(32)
    for control in page._top_controls:
        control.setFont(font)
    required_width = sum(
        max(
            control.minimumWidth(), control.minimumSizeHint().width(),
            control.sizeHint().width() if control is page.search_input else 0,
        )
        for control in page._top_controls
    )
    required_width += page._top_layout.spacing() * (len(page._top_controls) - 1)
    margins = page._master_panel.layout().contentsMargins()
    page_margins = page._page_layout.contentsMargins()
    outer_width = page_margins.left() + page_margins.right()
    control_margins = page._top_layout.contentsMargins()
    outer_width += control_margins.left() + control_margins.right()
    page.resize(required_width + margins.left() + margins.right() + outer_width - 1, 900)
    page.show()
    initial = None
    for selected in (True, False, True):
        page.set_device_selected(selected)
        page._reflow_top_controls()
        wait_for_stable_geometry(qt_application, (page, *page._top_controls, page.stack))
        assert len({
            page._top_layout.getItemPosition(page._top_layout.indexOf(control))[0]
            for control in page._top_controls
        }) > 1
        row_positions = tuple(
            mapped_rect(control, page).top() for control in (*page._top_controls, page.stack)
        )
        if initial is None:
            initial = row_positions
        assert row_positions == initial
        assert not page.status_badge.isVisibleTo(page)
    page.resize(required_width + margins.left() + margins.right() + outer_width, 900)
    page._reflow_top_controls()
    wait_for_stable_geometry(qt_application, (page, *page._top_controls, page.stack))
    assert {
        page._top_layout.getItemPosition(page._top_layout.indexOf(control))[0]
        for control in page._top_controls
    } == {0}
    assert submitted_workers == []


@pytest.mark.ui
def test_file_properties_use_root_wrapper(qt_application):
    from types import SimpleNamespace

    page = FileExplorerPage.__new__(FileExplorerPage)
    page.current_path = "/sdcard"
    page._can_operate = lambda: True
    page._list_controller = SimpleNamespace(populating=False)
    page._dpath = lambda *parts: "/".join(parts)
    page._root = Mock(side_effect=lambda command: f"ROOT({command})")
    worker = SimpleNamespace(start=Mock(), result_ready=Mock())
    page._run_adb = Mock(return_value=worker)
    page._connect_worker_ui = Mock()

    page._show_props("note.txt", False)

    command = page._run_adb.call_args.args[1]
    assert command.startswith("ROOT(")
    assert "note.txt" in command
    worker.start.assert_called_once()
