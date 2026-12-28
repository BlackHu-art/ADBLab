"""按界面入口核对混合投屏的设备、会话和任务归属。"""

from unittest.mock import Mock

from PySide6.QtCore import QObject, Signal
from PySide6.QtTest import QSignalSpy

from tests import test_remote_sessions
from tests.mirror_hub_helpers import device_cards, mirror_hub, select_targets, show_ios_devices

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

    show_ios_devices(remote, devices(), "ready")
    monkeypatch.setattr(remote._ios_mirrors, "create_process", create)
    return opened


def test_mixed_batch_only_passes_android_to_scrcpy(remote_session, monkeypatch, qt_application):
    remote, service = remote_session
    opened = setup_preview(remote, monkeypatch)
    select_targets(remote, ["pixel"])
    signals = QSignalSpy(mirror_hub(remote).selection_requested)
    device_cards(remote)[APPLE_A].selection.click()
    assert remote.selected_devices == ["pixel"]
    assert not signals.count()
    section = remote._form_controller._settings_section
    assert "Android" in section.accessibleName()
    remote._form_controller.refresh_control_metrics()
    assert "Android" in remote.settings_toggle.accessibleName()
    remote._start_scrcpy()
    assert test_remote_sessions._wait(qt_application, lambda: service.started == ["pixel"])
    assert set(opened) == {"private-0"}
    assert opened["private-0"].product_type == devices()[APPLE_A]["Model"]
    assert set(remote.get_remote_session_devices()) == {"pixel", APPLE_A}
    assert device_cards(remote)[APPLE_A].mirror_status.text() == "连接中"
    opened["private-0"].ready.emit()
    assert device_cards(remote)[APPLE_A].mirror_status.text() == "镜像中"
    assert len(remote.task_snapshots()) == 2
    assert all("private-" not in repr(task) for task in remote.task_snapshots())
    show_ios_devices(remote, {}, "unavailable")
    assert section.isVisibleTo(remote.mirror_controls) and "Android" in section.accessibleName()
    assert not remote.chk_noplayback.isEnabled()


def test_android_settings_follow_connected_platforms_and_keep_their_values(
    remote_session, monkeypatch,
):
    remote, _service = remote_session
    toggle = remote.settings_toggle
    assert toggle.isVisibleTo(mirror_hub(remote))
    toggle.click()
    remote.preset.setCurrentIndex(remote.preset.findData("Quality"))
    remote.chk_noplayback.click()

    opened = setup_preview(remote, monkeypatch)
    assert not toggle.isVisibleTo(mirror_hub(remote))
    remote.set_ios_selection([APPLE_A])
    remote.request_device_operation(APPLE_A, "start")
    opened["private-0"].ready.emit()
    assert "仅录制" not in remote._status_label.toolTip()
    select_targets(remote, [], ["pixel"])
    assert toggle.isVisibleTo(mirror_hub(remote)) and toggle.isChecked()

    select_targets(remote, ["pixel"])
    select_targets(remote, ["pixel"], ["pixel"])
    assert toggle.isVisibleTo(mirror_hub(remote)) and toggle.isChecked()
    assert remote.chk_noplayback.isEnabled() and remote.chk_noplayback.isChecked()
    assert remote.preset.currentData() == "Quality"
    assert "Android 设备仅录制" in remote._status_label.toolTip()
    select_targets(remote, [])
    select_targets(remote, [], ["pixel"])
    assert toggle.isVisibleTo(mirror_hub(remote)) and toggle.isChecked()
    remote.set_ios_selection([])
    assert toggle.isVisibleTo(mirror_hub(remote))
    select_targets(remote, [], [])
    assert not toggle.isVisibleTo(mirror_hub(remote))
    opened["private-0"].finished.emit()
    show_ios_devices(remote, {}, "ready")
    assert toggle.isVisibleTo(mirror_hub(remote)) and toggle.isChecked()


def test_apple_mirror_row_uses_current_device_info_and_preserves_open_details(remote_session):
    remote, _service = remote_session
    record = dict(devices()[APPLE_A], name="iPhone", Model="iPhone11,8", model_name="iPhone XR",
                  system="iOS 18.7.12", build_version="22H390")
    record.update({"CPU Architecture": "arm64e", "Battery Level": "0%",
                   "Storage Total": "64 GB", "Storage Available": "49.9 GB"})
    show_ios_devices(remote, {APPLE_A: record}, "ready")
    row = device_cards(remote)[APPLE_A]
    assert row.name_label.text() == "iPhone XR"
    assert row.stop_button.isHidden() and row.identifier_field.isHidden()
    assert row.summary_fields["system"].full_value() == "iOS 18.7.12"
    assert row.summary_fields["storage"].full_value() == "64 GB"
    assert "0%" in row.battery_label.text()
    row.details_button.click()
    for key, expected in (("Model", "iPhone11,8"), ("CPU Architecture", "arm64e"),
                          ("build_version", "22H390"), ("Storage Available", "49.9 GB")):
        assert row.detail_fields[key].full_value() == expected
    del record["Storage Available"]
    show_ios_devices(remote, {APPLE_A: record}, "ready")
    assert device_cards(remote)[APPLE_A] is row and row.details_button.isChecked()
    assert not row.detail_fields["Storage Available"].full_value()
    record["name"] = "测试手机"
    show_ios_devices(remote, {APPLE_A: record}, "ready")
    assert row.name_label.text() == "测试手机"
    assert row.summary_fields["model_name"].full_value() == "iPhone XR"


def test_wait_for_first_frame_is_cancellable_and_scoped_to_its_device(remote_session, monkeypatch):
    remote, _service = remote_session
    opened = setup_preview(remote, monkeypatch)
    remote.set_ios_selection([APPLE_A, APPLE_B])
    for key in (APPLE_A, APPLE_B):
        remote.request_device_operation(key, "start")
    a, b = opened.values()
    row_a, row_b = (device_cards(remote)[key] for key in (APPLE_A, APPLE_B))
    a.waiting_for_frame.emit()
    hint = "请点亮设备屏幕，画面会自动出现。"
    assert row_a.mirror_status.text() == "等待画面"
    assert row_a.mirror_status.toolTip() == row_a.remote_button.toolTip() == hint
    assert row_a.remote_button.text() == "停止投屏" and row_a.remote_button.isEnabled()
    assert row_b.mirror_status.text() == "连接中" and remote.btn_stop.isEnabled()
    remote.request_device_operation(APPLE_A, "focus")
    a.focus.assert_not_called()
    task_a = next(t for t in remote.task_snapshots() if remote.task_device(t.key) == APPLE_A)
    assert task_a.state == "starting" and task_a.busy and task_a.stop_enabled
    assert task_a.detail == hint
    assert remote.request_task_snapshot_stop(task_a.key, task_a.revision)
    a.stop.assert_called_once()
    a.waiting_for_frame.emit()
    a.ready.emit()
    assert row_a.mirror_status.text() == "正在停止…"
    assert row_a.mirror_status.toolTip() != hint
    b.waiting_for_frame.emit()
    b.ready.emit()
    b.waiting_for_frame.emit()
    assert row_b.mirror_status.text() == "镜像中"
    row_b.remote_button.click()
    b.focus.assert_called_once()
    for proc in (a, b):
        proc.finished.emit()


def test_direct_open_focus_stop_and_retry_are_owned_by_one_generation(remote_session, monkeypatch):
    remote, service = remote_session
    opened = setup_preview(remote, monkeypatch)
    first, second = (device_cards(remote)[key] for key in (APPLE_A, APPLE_B))
    assert first.device_id != second.device_id
    assert "USB" in first.status_label.text()
    assert not first.remote_button.isEnabled() and not second.remote_button.isEnabled()
    remote.request_device_operation(APPLE_A, "start")
    remote._ios_mirrors.start(APPLE_A, "测试手机")
    assert not opened
    first.selection.click()
    assert first.remote_button.isEnabled() and not second.remote_button.isEnabled()
    second.selection.click()
    first.remote_button.click()
    second.remote_button.click()
    a, b = opened.values()
    a.ready.emit()
    b.ready.emit()
    first.selection.click()
    assert first.remote_button.isEnabled() and first.stop_button.isEnabled()
    first.remote_button.click()
    a.focus.assert_called_once()
    b.focus.assert_not_called()
    old = next(t for t in remote.task_snapshots() if remote.task_device(t.key) == APPLE_A)
    assert remote.request_task_snapshot_stop(old.key, old.revision)
    a.stop.assert_called_once()
    b.stop.assert_not_called()
    a.ready.emit()
    assert first.mirror_status.text() == "正在停止…"
    a.finished.emit()
    assert not first.remote_button.isEnabled()
    first.selection.click()
    first.remote_button.click()
    assert opened[a.udid] is not a
    assert not remote.request_task_snapshot_stop(old.key, old.revision)
    a.failed.emit("晚到错误")
    assert first.mirror_status.text() == "连接中"
    remote.btn_stop.click()
    b.stop.assert_called_once()
    opened[a.udid].stop.assert_called_once()
    assert not service.started


def test_discovery_fault_keeps_session_until_confirmed_detach(remote_session, monkeypatch):
    monkeypatch.setattr("gui.panels.remote_panel_ios._USB_REENUMERATES", False)
    remote, _service = remote_session
    opened = setup_preview(remote, monkeypatch)
    remote.set_ios_selection([APPLE_A])
    device_cards(remote)[APPLE_A].remote_button.click()
    a = opened["private-0"]
    show_ios_devices(remote, devices(), "unavailable")
    a.stop.assert_not_called()
    assert not device_cards(remote)[APPLE_B].remote_button.isEnabled()
    records = devices()
    del records[APPLE_A]
    records[APPLE_B]["trust"] = "untrusted"
    original_name = device_cards(remote)[APPLE_A].accessibleName()
    show_ios_devices(remote, records, "ready")
    assert device_cards(remote)[APPLE_A].accessibleName() == original_name
    a.stop.assert_called_once()
    row = device_cards(remote)[APPLE_B]
    assert not row.remote_button.isEnabled() and "信任" in row.mirror_status.toolTip()
    a.finished.emit()
    assert APPLE_A not in device_cards(remote)


def test_ios_selection_remains_usable_during_adb_failure(remote_session, monkeypatch):
    remote, service = remote_session
    opened = setup_preview(remote, monkeypatch)
    select_targets(remote, [])
    select_targets(remote, [], ["pixel"], state="unavailable")
    assert not remote.settings_toggle.isVisibleTo(mirror_hub(remote))
    row = device_cards(remote)[APPLE_A]
    row.selection.click()
    assert remote.ios_selection == (APPLE_A,) and row.remote_button.isEnabled()
    assert not device_cards(remote)["pixel"].selection.isEnabled()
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
    select_targets(remote, [])
    hub = mirror_hub(remote)
    normal_tip = hub.refresh_button.toolTip()
    show_ios_devices(remote, {}, "tools_missing")
    assert "libimobiledevice" in hub.ios_hint.text()
    assert hub.ios_hint.isHidden()
    select_targets(remote, ["pixel"])
    show_ios_devices(remote, {}, "tools_missing")
    assert hub.ios_hint.isHidden()
    assert hub.refresh_button.toolTip().count("libimobiledevice") == 1
    assert "libimobiledevice" in hub.refresh_button.accessibleDescription()
    show_ios_devices(remote, devices(), "tools_missing")
    assert not hub.ios_hint.isHidden()
    assert "libimobiledevice" in hub.ios_hint.text()
    show_ios_devices(remote, {}, "unavailable")
    assert not hub.ios_hint.isHidden()
    assert "USB" in hub.ios_hint.text()
    show_ios_devices(remote, {}, "ready")
    assert "libimobiledevice" not in hub.ios_hint.text()
    assert hub.ios_hint.isHidden()
    assert hub.refresh_button.toolTip() == normal_tip
    assert "libimobiledevice" not in hub.refresh_button.accessibleDescription()


def test_windows_reenumeration_keeps_target_until_capture_exits(remote_session, monkeypatch):
    from gui.panels import remote_panel_ios

    monkeypatch.setattr(remote_panel_ios, "_USB_REENUMERATES", True)
    remote, service = remote_session
    opened = setup_preview(remote, monkeypatch)
    remote.set_ios_selection([APPLE_A])
    target = device_cards(remote)[APPLE_A]
    name = target.accessibleName()
    target.remote_button.click()
    process = opened["private-0"]
    show_ios_devices(remote, {}, "ready")
    process.stop.assert_not_called()
    process.ready.emit()
    assert target.mirror_status.text() == "镜像中"
    assert not target.selection.isEnabled() and target.accessibleName() == name
    target.remote_button.click()
    process.focus.assert_called_once()
    show_ios_devices(remote, devices(), "ready")
    assert device_cards(remote)[APPLE_A] is target and target.selection.isEnabled()
    assert not service.prepared
    show_ios_devices(remote, {}, "ready")
    process.failed.emit("设备已断开")
    process.finished.emit()
    assert APPLE_A not in device_cards(remote)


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
    row = device_cards(remote)[APPLE_A]
    assert row.mirror_status.text() == "停止失败"
    assert "释放失败" in remote._mirror_hint.text()
    assert row.remote_button.text() == "重试"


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
