"""按界面入口核对混合投屏的设备、会话和任务归属。"""

from unittest.mock import Mock

from PySide6.QtCore import QObject, Signal
from PySide6.QtTest import QSignalSpy

from tests import test_remote_sessions

remote_session = test_remote_sessions.remote_session
APPLE_A, APPLE_B = "ios:aaaaaaaa", "ios:bbbbbbbb"


class Preview(QObject):
    waiting_for_frame = Signal()
    ready = Signal()
    failed = Signal(str)
    cleanup_failed = Signal(str)
    finished = Signal()

    def __init__(self, udid, parent):
        super().__init__(parent)
        self.udid = udid
        self.start = Mock()
        self.focus = Mock()
        self.stop = Mock()
        self.is_running = Mock(return_value=True)
        self.wait = Mock(return_value=True)
        self.cleanup_error_type = Mock(return_value="")


def devices():
    return {
        device: {"udid": f"private-{index}", "platform": "ios", "name": "测试手机",
                 "Model": "iPhone", "system": "iOS 18", "trust": "trusted", "connection": "USB"}
        for index, device in enumerate((APPLE_A, APPLE_B))
    }


def setup_preview(remote, monkeypatch):
    opened = {}

    def create(udid, product_type):
        preview = Preview(udid, None)
        preview.product_type = product_type
        opened[udid] = preview
        return preview

    remote.set_ios_devices(devices(), "ready")
    monkeypatch.setattr(remote._ios_mirrors, "create_process", create)
    return opened


def test_mixed_batch_only_passes_android_to_scrcpy(remote_session, monkeypatch, qt_application):
    remote, service = remote_session
    opened = setup_preview(remote, monkeypatch)
    remote.set_target_devices(["pixel"])
    signals = QSignalSpy(remote.device_targets_requested)
    remote.device_list.rows[APPLE_A].check_box.click()
    assert remote.selected_devices == ["pixel"]
    assert not signals.count()
    section = remote._form_controller._settings_section
    assert "Android" in section.accessibleName()
    remote._form_controller.refresh_control_metrics()
    assert "Android" in section.headerLabel.accessibleName()
    remote._start_scrcpy()
    assert test_remote_sessions._wait(qt_application, lambda: service.started == ["pixel"])
    assert set(opened) == {"private-0"}
    assert opened["private-0"].product_type == devices()[APPLE_A]["Model"]
    assert set(remote.get_remote_session_devices()) == {"pixel", APPLE_A}
    assert remote.device_list.rows[APPLE_A].status_label.text() == "连接中"
    opened["private-0"].ready.emit()
    assert remote.device_list.rows[APPLE_A].status_label.text() == "镜像中"
    assert len(remote.task_snapshots()) == 2
    assert all("private-" not in repr(task) for task in remote.task_snapshots())
    remote.set_ios_devices({}, "unavailable")
    assert section.isVisibleTo(remote.category_stack) and "Android" in section.accessibleName()
    assert not remote.chk_noplayback.isEnabled()


def test_android_settings_follow_platform_selection_and_keep_their_values(
    remote_session, monkeypatch,
):
    remote, _service = remote_session
    toggle = remote.settings_toggle
    assert toggle.isVisibleTo(remote.category_stack)
    toggle.click()
    remote.preset.setCurrentIndex(remote.preset.findData("Quality"))
    remote.chk_noplayback.click()

    opened = setup_preview(remote, monkeypatch)
    assert not toggle.isVisibleTo(remote.category_stack)
    remote.set_ios_selection([APPLE_A])
    remote.request_device_operation(APPLE_A, "start")
    opened["private-0"].ready.emit()
    assert "仅录制" not in remote._status_label.toolTip()
    remote.set_device_list_context(["pixel"], [], {}, {})
    assert not toggle.isVisibleTo(remote.category_stack)

    remote.set_target_devices(["pixel"])
    remote.set_device_list_context(["pixel"], ["pixel"], {}, {})
    assert toggle.isVisibleTo(remote.category_stack) and toggle.isChecked()
    assert remote.chk_noplayback.isEnabled() and remote.chk_noplayback.isChecked()
    assert remote.preset.currentData() == "Quality"
    assert "Android 设备仅录制" in remote._status_label.toolTip()
    remote.set_target_devices([])
    remote.set_device_list_context(["pixel"], [], {}, {})
    assert not toggle.isVisibleTo(remote.category_stack)
    remote.set_ios_selection([])
    assert toggle.isVisibleTo(remote.category_stack)
    remote.set_device_list_context([], [], {}, {})
    assert not toggle.isVisibleTo(remote.category_stack)
    opened["private-0"].finished.emit()
    remote.set_ios_devices({}, "ready")
    assert toggle.isVisibleTo(remote.category_stack) and toggle.isChecked()


def test_apple_mirror_row_uses_current_device_info_and_preserves_open_details(remote_session):
    remote, _service = remote_session
    record = dict(devices()[APPLE_A], name="iPhone", Model="iPhone11,8", model_name="iPhone XR",
                  system="iOS 18.7.12", build_version="22H390")
    record.update({"CPU Architecture": "arm64e", "Battery Level": "0%",
                   "Storage Total": "64 GB", "Storage Available": "49.9 GB"})
    remote.set_ios_devices({APPLE_A: record}, "ready")
    row = remote.device_list.rows[APPLE_A]
    assert row.name_label.text() == "iPhone XR"
    assert row.number_label.isHidden() and row.stop_button.isHidden()
    assert [label.text() for _, _, label, _ in row.summary.cells] == [
        "iOS 18.7.12", "64 GB", "49.9 GB", "0%",
    ]
    assert not any(key in row._meta for key in ("udid", "ip"))
    row.details_button.click()
    assert [label.text() for cell, _, label, _ in row.details.cells if not cell.isHidden()] == [
        "iPhone11,8", "arm64e", "22H390",
    ]
    del record["Storage Available"]
    remote.set_ios_devices({APPLE_A: record}, "ready")
    assert remote.device_list.rows[APPLE_A] is row and row.details_button.isChecked()
    assert row.summary.cells[2][0].isHidden()
    record["name"] = "测试手机"
    remote.set_ios_devices({APPLE_A: record}, "ready")
    assert row.name_label.text() == "测试手机"
    assert row.details.cells[0][2].text() == "iPhone XR" and not row.details.cells[0][0].isHidden()


def test_wait_for_first_frame_is_cancellable_and_scoped_to_its_device(remote_session, monkeypatch):
    remote, _service = remote_session
    opened = setup_preview(remote, monkeypatch)
    remote.set_ios_selection([APPLE_A, APPLE_B])
    for key in (APPLE_A, APPLE_B):
        remote.request_device_operation(key, "start")
    a, b = opened.values()
    row_a, row_b = (remote.device_list.rows[key] for key in (APPLE_A, APPLE_B))
    a.waiting_for_frame.emit()
    hint = "请点亮设备屏幕，画面会自动出现。"
    assert row_a.status_label.text() == "等待画面"
    assert row_a.status_label.toolTip() == row_a.operation_button.toolTip() == hint
    assert row_a.operation_button.text() == "停止投屏" and row_a.operation_button.isEnabled()
    assert row_b.status_label.text() == "连接中" and remote.btn_stop.isEnabled()
    remote.request_device_operation(APPLE_A, "focus")
    a.focus.assert_not_called()
    task_a = next(t for t in remote.task_snapshots() if remote.task_device(t.key) == APPLE_A)
    assert task_a.state == "starting" and task_a.busy and task_a.stop_enabled
    assert task_a.detail == hint
    assert remote.request_task_snapshot_stop(task_a.key, task_a.revision)
    a.stop.assert_called_once()
    a.waiting_for_frame.emit()
    a.ready.emit()
    assert row_a.status_label.text() == "正在停止…"
    assert row_a.status_label.toolTip() != hint
    b.waiting_for_frame.emit()
    b.ready.emit()
    b.waiting_for_frame.emit()
    assert row_b.status_label.text() == "镜像中"
    row_b.operation_button.click()
    b.focus.assert_called_once()
    for proc in (a, b):
        proc.finished.emit()


def test_direct_open_focus_stop_and_retry_are_owned_by_one_generation(remote_session, monkeypatch):
    remote, service = remote_session
    opened = setup_preview(remote, monkeypatch)
    first, second = (remote.device_list.rows[key] for key in (APPLE_A, APPLE_B))
    assert first.number_label.text() != second.number_label.text()
    assert first.connection_label.text() == "USB"
    assert not first.operation_button.isEnabled() and not second.operation_button.isEnabled()
    remote.request_device_operation(APPLE_A, "start")
    remote._ios_mirrors.start(APPLE_A, "测试手机")
    assert not opened
    first.check_box.click()
    assert first.operation_button.isEnabled() and not second.operation_button.isEnabled()
    second.check_box.click()
    first.operation_button.click()
    second.operation_button.click()
    a, b = opened.values()
    a.ready.emit()
    b.ready.emit()
    first.check_box.click()
    assert first.operation_button.isEnabled() and first.stop_button.isEnabled()
    first.operation_button.click()
    a.focus.assert_called_once()
    b.focus.assert_not_called()
    old = next(t for t in remote.task_snapshots() if remote.task_device(t.key) == APPLE_A)
    assert remote.request_task_snapshot_stop(old.key, old.revision)
    a.stop.assert_called_once()
    b.stop.assert_not_called()
    a.ready.emit()
    assert first.status_label.text() == "正在停止…"
    a.finished.emit()
    assert not first.operation_button.isEnabled()
    first.check_box.click()
    first.operation_button.click()
    assert opened[a.udid] is not a
    assert not remote.request_task_snapshot_stop(old.key, old.revision)
    a.failed.emit("晚到错误")
    assert first.status_label.text() == "连接中"
    remote.btn_stop.click()
    b.stop.assert_called_once()
    opened[a.udid].stop.assert_called_once()
    assert not service.started


def test_discovery_fault_keeps_session_until_confirmed_detach(remote_session, monkeypatch):
    monkeypatch.setattr("gui.panels.remote_panel_ios._USB_REENUMERATES", False)
    remote, _service = remote_session
    opened = setup_preview(remote, monkeypatch)
    remote.set_ios_selection([APPLE_A])
    remote.device_list.rows[APPLE_A].operation_button.click()
    a = opened["private-0"]
    remote.set_ios_devices(devices(), "unavailable")
    a.stop.assert_not_called()
    assert not remote.device_list.rows[APPLE_B].operation_button.isEnabled()
    records = devices()
    del records[APPLE_A]
    records[APPLE_B]["trust"] = "untrusted"
    original_name = remote.device_list.rows[APPLE_A].accessibleName()
    remote.set_ios_devices(records, "ready")
    assert remote.device_list.rows[APPLE_A].accessibleName() == original_name
    a.stop.assert_called_once()
    row = remote.device_list.rows[APPLE_B]
    assert not row.operation_button.isEnabled() and "信任" in row.status_label.toolTip()
    a.finished.emit()
    assert APPLE_A not in remote.device_list.rows


def test_ios_selection_remains_usable_during_adb_failure(remote_session, monkeypatch):
    remote, service = remote_session
    opened = setup_preview(remote, monkeypatch)
    remote.set_target_devices([])
    remote.set_device_list_context(["pixel"], [], {}, {}, discovery_state="unavailable")
    assert not remote.settings_toggle.isVisibleTo(remote.category_stack)
    row = remote.device_list.rows[APPLE_A]
    row.check_box.click()
    assert remote.remote_status_badge.text() == "可启动"
    assert not remote.device_list.rows["pixel"].check_box.isEnabled()
    remote._start_scrcpy()
    assert set(opened) == {"private-0"}
    assert not service.prepared
    assert not remote._can_operate_device()


def test_closing_supervisor_waits_for_each_owned_preview(remote_session, monkeypatch):
    from core.tasks.supervision import TaskSupervisor

    remote, _service = remote_session
    opened = setup_preview(remote, monkeypatch)
    remote.set_ios_selection([APPLE_A, APPLE_B])
    for key in (APPLE_A, APPLE_B):
        remote.request_device_operation(key, "start")
    previews = list(opened.values())
    for preview in previews:
        preview.wait.return_value = False
    supervisor = TaskSupervisor()
    assert remote.register_shutdown_task(supervisor, owner_id="remote", task_id="mirrors")
    result, = supervisor.stop_owner("remote", deadline=0.03)
    assert not result.stopped
    for preview in previews:
        assert preview.stop.called
        preview.wait.return_value = True
    released, = supervisor.stop_owner("remote", deadline=1)
    assert released.stopped


def test_mirror_empty_state_explains_missing_ios_tools(remote_session):
    remote, _service = remote_session
    remote.set_target_devices([])
    remote.set_ios_devices({}, "tools_missing")
    assert "libimobiledevice" in remote.device_list.empty_label.text()
    remote.set_ios_devices({}, "ready")
    assert "libimobiledevice" not in remote.device_list.empty_label.text()


def test_windows_reenumeration_keeps_target_until_capture_exits(remote_session, monkeypatch):
    from gui.panels import remote_panel_ios

    monkeypatch.setattr(remote_panel_ios, "_USB_REENUMERATES", True)
    remote, service = remote_session
    opened = setup_preview(remote, monkeypatch)
    remote.set_ios_selection([APPLE_A])
    target = remote.device_list.rows[APPLE_A]
    name = target.accessibleName()
    target.operation_button.click()
    process = opened["private-0"]
    remote.set_ios_devices({}, "ready")
    process.stop.assert_not_called()
    process.ready.emit()
    assert target.status_label.text() == "镜像中"
    assert not target.check_box.isEnabled() and target.accessibleName() == name
    target.operation_button.click()
    process.focus.assert_called_once()
    remote.set_ios_devices(devices(), "ready")
    assert remote.device_list.rows[APPLE_A] is target and target.check_box.isEnabled()
    assert not service.prepared
    remote.set_ios_devices({}, "ready")
    process.failed.emit("设备已断开")
    process.finished.emit()
    assert APPLE_A not in remote.device_list.rows


def test_stop_keeps_native_cleanup_failure_after_process_exit(remote_session, monkeypatch):
    remote, _service = remote_session
    opened = setup_preview(remote, monkeypatch)
    remote.set_ios_selection([APPLE_A])
    remote.request_device_operation(APPLE_A, "start")
    process = opened["private-0"]
    remote.request_device_operation(APPLE_A, "stop")
    process.cleanup_failed.emit("USB 恢复失败")
    process.finished.emit()
    snapshot, = remote.task_snapshots()
    assert snapshot.state == "failed" and not snapshot.resource_owned
    assert snapshot.detail == "USB 恢复失败"
    row = remote.device_list.rows[APPLE_A]
    assert row.status_label.text() == "停止失败"
    assert "释放失败" in remote._mirror_hint.text()
    assert row.operation_button.text() == "重试"


def test_close_budget_covers_owned_apple_touch_and_windows_usb_restore(remote_session, monkeypatch):
    from types import SimpleNamespace

    from gui.close_controller import CloseController

    remote, _service = remote_session
    opened = setup_preview(remote, monkeypatch)
    remote.set_ios_selection([APPLE_A, APPLE_B])
    frame = SimpleNamespace(left_panel=SimpleNamespace(remote_panel=remote),
                            SHUTDOWN_DEADLINE_SECONDS=6)
    close = CloseController(frame)
    monkeypatch.setattr("gui.panels.remote_panel_ios._USB_REENUMERATES", True)
    assert close._shutdown_budget_seconds() == 6
    remote.request_device_operation(APPLE_A, "start")
    first = close._shutdown_budget_seconds()
    assert first > 60
    remote.request_device_operation(APPLE_B, "start")
    assert close._shutdown_budget_seconds() - first == first - 6
    monkeypatch.setattr("gui.panels.remote_panel_ios._USB_REENUMERATES", False)
    assert 9 < close._shutdown_budget_seconds() < first
    for process in opened.values():
        process.finished.emit()
    monkeypatch.setattr("gui.panels.remote_panel_ios._USB_REENUMERATES", True)
    assert close._shutdown_budget_seconds() == 6


def test_shutdown_reports_restore_error_before_gui_delivery(remote_session, monkeypatch):
    from core.tasks.supervision import TaskSupervisor

    remote, _service = remote_session
    opened = setup_preview(remote, monkeypatch)
    remote.set_ios_selection([APPLE_A])
    remote.request_device_operation(APPLE_A, "start")
    process = opened["private-0"]
    process.cleanup_error_type.return_value = "IOSMirrorCleanupFailed"
    supervisor = TaskSupervisor()
    assert remote.register_shutdown_task(supervisor, owner_id="remote", task_id="mirrors")
    failure, = supervisor.stop_owner("remote", deadline=1)
    assert failure.error_type == "IOSMirrorCleanupFailed" and not failure.stopped
