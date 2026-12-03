"""远控行内设备选择、任务来源定位和其他工作区之间的隔离。"""

from unittest.mock import Mock

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QAbstractButton

from tests import test_global_device_context
from tests.ui_geometry_helpers import mapped_rect, wait_for_stable_geometry

pytestmark = pytest.mark.ui
frame = test_global_device_context.frame


def _open_remote(frame):
    frame.show()
    frame._on_devices_updated(["demo-a", "demo-b"])
    frame._open_workspace_feature("devices", "remote")
    return frame.left_panel.remote_panel, frame._global_device_bar


def test_empty_mirror_shortcut_focuses_first_device_and_scrolls_to_it(frame, qt_application):
    remote, bar = _open_remote(frame)
    frame._on_devices_updated([f"demo-{n}" for n in range(18)])
    assert remote.selected_devices == []
    assert not bar.targets_button.isVisibleTo(frame)
    bar.open_picker()
    assert not bar.is_selector_expanded
    scroll = frame.left_panel._tab_scroll_areas[2]
    wait_for_stable_geometry(qt_application, (frame, scroll, remote.settings_toggle))
    frame.activateWindow()
    qt_application.setActiveWindow(frame)
    remote.settings_toggle.setFocus()
    scrollbar = scroll.verticalScrollBar()
    scrollbar.setValue(scrollbar.maximum())
    before = scrollbar.value()
    assert before > 0
    QTest.keyClick(remote.settings_toggle, Qt.Key.Key_Return, Qt.KeyboardModifier.ControlModifier)
    qt_application.processEvents()
    first = remote.device_list.rows["demo-0"].check_box
    assert frame.focusWidget() is first
    assert scrollbar.value() < before
    assert scroll.viewport().rect().contains(mapped_rect(first, scroll.viewport()))
    assert not bar.is_selector_expanded
    assert remote.selected_devices == []


def test_only_individual_device_rows_change_remote_targets(frame, qt_application):
    remote, bar = _open_remote(frame)
    assert bar.page_title.isVisibleTo(frame)
    assert not bar.targets_button.isVisibleTo(frame)
    assert not any(
        button.text() == "全选" and button.isVisibleTo(frame)
        for parent in (bar, remote.device_list)
        for button in parent.findChildren(QAbstractButton)
    )
    first_row, second_row = remote.device_list.rows.values()
    first, second = first_row.check_box, second_row.check_box
    wait_for_stable_geometry(qt_application, (first_row, first_row.name_label, second_row))
    title = first_row.name_label
    QTest.mouseClick(frame.windowHandle(), Qt.MouseButton.LeftButton,
                     pos=title.mapTo(frame, title.rect().center()))
    assert frame.left_panel.selected_devices == ["demo-a"]
    QTest.keyClick(second, Qt.Key.Key_Space)
    assert frame.left_panel.selected_devices == ["demo-a", "demo-b"]
    assert all(row.operation_button.isEnabled() for row in (first_row, second_row))
    QTest.keyClick(first, Qt.Key.Key_Space)
    assert frame.left_panel.selected_devices == ["demo-b"]
    assert not first_row.operation_button.isEnabled() and second_row.operation_button.isEnabled()
    assert not bar.is_selector_expanded

    frame._open_workspace_feature("apps", "overview")
    bar.open_picker()
    assert bar._picker.select_all_button.isVisibleTo(frame)
    bar._picker.select_all_button.click()
    assert frame.left_panel.selected_devices == ["demo-a", "demo-b"]
    frame._open_workspace_feature("devices", "remote")
    assert not bar.is_selector_expanded and first.isChecked() and second.isChecked()


def test_remote_task_source_locates_original_row_without_changing_targets(frame, qt_application):
    from gui.panels.remote_panel_scrcpy import RemoteDeviceSession
    from services.remote import ScrcpyConfig

    remote, bar = _open_remote(frame)
    frame.left_panel.set_selected_devices(["demo-b"])
    config = ScrcpyConfig("", "", "demo-a", "1024", "30", "4M", "auto", "0", "")
    session = RemoteDeviceSession(config, state="stopped")
    remote._device_sessions = {"demo-a": session}
    frame._on_nav_requested("tasks")
    assert frame._open_session_task_source(f"session:{session.task_key}")
    qt_application.processEvents()
    assert not bar.is_selector_expanded
    assert frame.focusWidget() is remote.device_list.rows["demo-a"].check_box
    assert frame.left_panel.selected_devices == ["demo-b"]
    assert remote._device_sessions["demo-a"] is session
    assert not remote.locate_device("missing-device")
    assert frame.left_panel.selected_devices == ["demo-b"]


def test_remote_operations_follow_visible_page_without_changing_targets(
    frame, qt_application, monkeypatch,
):
    from gui.panels.remote_panel_scrcpy import RemoteDeviceSession
    from services.remote import ScrcpyConfig

    remote, bar = _open_remote(frame)
    frame.left_panel.set_selected_devices(["demo-b"])
    config = ScrcpyConfig("", "", "demo-a", "1024", "30", "4M", "auto", "0", "")
    remote._device_sessions = {
        "demo-a": RemoteDeviceSession(config, state="ready", resource_owned=True),
    }
    stop = Mock()
    monkeypatch.setattr(remote, "_stop_device_scrcpy", stop)
    remote._refresh_mirror_presentation()
    qt_application.processEvents()
    row = remote.device_list.rows["demo-a"]
    assert row.status_label.text() == "镜像中"
    row.operation_button.click()
    stop.assert_called_once_with("demo-a")
    assert frame.left_panel.selected_devices == ["demo-b"]

    frame._open_workspace_feature("apps", "overview")
    remote.device_operations_changed.emit()
    bar.open_picker()
    assert bar._picker._rows["demo-a"].operation_button.isHidden()
    assert bar._picker._rows["demo-a"].status_label.text() != "镜像中"
    bar.device_operation_requested.emit("demo-a", "stop")
    remote.device_targets_requested.emit(["demo-a"])
    assert frame.left_panel.selected_devices == ["demo-b"]
    assert stop.call_count == 1
    frame._open_workspace_feature("devices", "remote")
    assert not bar.is_selector_expanded
    assert row is remote.device_list.rows["demo-a"]
    assert row.status_label.text() == "镜像中"


def test_preparing_mirror_locks_selection_but_discovery_still_updates(
    frame, monkeypatch, qt_application,
):
    remote, _bar = _open_remote(frame)
    frame.left_panel.set_selected_devices(["demo-a"])
    locked = True
    monkeypatch.setattr(remote, "is_mirror_selection_locked", lambda: locked)
    remote.device_operations_changed.emit()
    qt_application.processEvents()
    device_list = remote.device_list
    assert device_list.selection_focus_target() is device_list
    assert not device_list.rows["demo-b"].check_box.isEnabled()
    remote.device_targets_requested.emit([])
    frame._select_operation_devices(["demo-b"])
    assert frame.left_panel.selected_devices == ["demo-a"]
    frame._on_devices_updated(["demo-b"])
    assert remote.selected_devices == []
    locked = False
    remote.device_operations_changed.emit()
    device_list.rows["demo-b"].check_box.click()
    assert frame.left_panel.selected_devices == ["demo-b"]
    assert device_list.rows["demo-b"].check_box.checkState() == Qt.CheckState.Checked


def test_remote_selection_lock_does_not_leak_into_other_pages(frame, monkeypatch):
    remote, bar = _open_remote(frame)
    frame.left_panel.set_selected_devices(["demo-a"])
    monkeypatch.setattr(remote, "is_mirror_selection_locked", lambda: True)
    remote.device_operations_changed.emit()
    assert all(not row.check_box.isEnabled() for row in remote.device_list.rows.values())
    frame._open_workspace_feature("apps", "overview")
    remote.device_operations_changed.emit()
    bar.open_picker()
    assert bar._picker.clear_button.isEnabled()
    bar._picker.clear_button.click()
    assert frame.left_panel.selected_devices == []
    bar.collapse_selector()
    remote.device_selection_requested.emit()
    assert not bar.is_selector_expanded


def test_row_retry_recovers_after_synchronous_configuration_failure(
    frame, monkeypatch, qt_application,
):
    from gui.panels.remote_panel_scrcpy import RemoteDeviceSession
    from services.remote import ScrcpyConfig

    remote, _bar = _open_remote(frame)
    frame.left_panel.set_selected_devices(["demo-a"])
    config = ScrcpyConfig("", "", "demo-a", "1024", "30", "4M", "auto", "0", "")
    session = RemoteDeviceSession(config, state="failed", error_type="TimeoutError")
    remote._device_sessions = {"demo-a": session}
    remote._refresh_mirror_presentation()
    failed_config = Mock(side_effect=FileNotFoundError("synthetic tool unavailable"))
    monkeypatch.setattr(remote, "_scrcpy_config", failed_config)
    monkeypatch.setattr(remote, "_log", Mock())
    row = remote.device_list.rows["demo-a"]
    assert row.operation_button.isEnabled()
    row.operation_button.click()
    qt_application.processEvents()
    assert remote._device_sessions["demo-a"] is session
    assert remote.selected_devices == ["demo-a"]
    assert row.operation_button.isEnabled()
    row.operation_button.click()
    assert failed_config.call_count == 2


def test_inline_metadata_uses_cache_and_preserves_other_device_details(frame, monkeypatch):
    from models.device_store import DeviceStore

    monkeypatch.setattr(DeviceStore, "get_full_devices_info", lambda devices: [
        {"ip": device, "Model": "Phone", "Aversion": "15", "Resolution": "1080x2400"}
        for device in devices
    ])
    remote, bar = _open_remote(frame)
    frame.left_panel.set_selected_devices(["demo-a"])
    first, second = remote.device_list.rows.values()
    targets = QSignalSpy(remote.device_targets_requested)
    for _ in range(2):
        frame._on_device_info_updated("demo-a", {"Battery Level": "72%", "SDK Version": "35"})
    assert first is remote.device_list.rows["demo-a"]
    assert second is remote.device_list.rows["demo-b"]
    assert first.number_label.text() == "设备 1" and second.number_label.text() == "设备 2"
    assert "72%" in [label.text() for _, _, label, _ in first.summary.cells]
    assert "1080x2400" in [label.text() for _, _, label, _ in second.summary.cells]
    assert first.check_box.isChecked() and not second.check_box.isChecked()
    assert targets.count() == 0
    assert bar.device_label("demo-a") == "设备 1 · Phone"


def test_scanning_preserves_inline_selection_and_rejects_new_targets(frame):
    remote, bar = _open_remote(frame)
    label_before = bar.device_label("demo-b")
    frame.left_panel.set_selected_devices(["demo-b"])
    frame.left_panel.set_device_discovery_state("scanning")
    assert remote.selected_devices == []
    assert remote.device_list.rows["demo-b"].check_box.isChecked()
    assert all(not row.check_box.isEnabled() for row in remote.device_list.rows.values())
    remote.device_targets_requested.emit(["demo-a"])
    assert frame.left_panel.device_context_snapshot().selected_devices == ("demo-b",)
    frame.left_panel.set_device_discovery_state("ready")
    assert remote.selected_devices == ["demo-b"]
    assert all(row.check_box.isEnabled() for row in remote.device_list.rows.values())
    assert bar.device_label("demo-b") == label_before
    assert label_before.count("设备 2") == 1
