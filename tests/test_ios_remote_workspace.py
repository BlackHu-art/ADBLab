"""主窗展示同一份 USB 和 ADB 列表；苹果设备投屏选择与 ADB 操作目标独立。"""

import sys

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtTest import QTest
from shiboken6 import isValid

from gui.features.logcat.ios_worker import IOSLogWorker
from gui.i18n import tr
from services.devices.ios_discovery import IOSDiscoverySnapshot, IOSUSBDevice
from tests import test_global_device_context
from tests.ui_geometry_helpers import mapped_rect, wait_for_stable_geometry, wait_until

frame = test_global_device_context.frame


@pytest.mark.parametrize("android_selected,expanded", [(False, True), (True, False), (True, True)])
def test_checking_iphone_preserves_device_positions_and_scroll(
    frame, qt_application, android_selected, expanded,
):
    frame.resize(1050, 640)
    frame.show()
    frame._open_workspace_feature("devices", "overview")
    frame._on_devices_updated(["pixel"])
    phones = tuple(IOSUSBDevice(str(i) * 40, "trusted", f"手机 {i}", "iPhone", "18")
                   for i in range(1, 7))
    frame._on_ios_discovery(IOSDiscoverySnapshot("ready", phones))
    hub = frame._device_hub
    remote = frame.left_panel.remote_panel
    if android_selected:
        hub.device_cards[0].selection.click()
    if expanded:
        remote.settings_toggle.click()
        remote.settings_reveal.finish()
    viewport = frame._device_scroll_area.viewport()
    bar = frame._device_scroll_area.verticalScrollBar()
    tracked = (hub.connect_button, hub.cards_container, *hub.device_cards)
    wait_until(qt_application, lambda: bar.maximum() > 0
               and frame.left_panel._responsive_coordinator.diagnostics.stable)
    bar.setValue(bar.maximum())
    wait_for_stable_geometry(qt_application, tracked)

    def positions():
        bounds = tuple(mapped_rect(widget, viewport) for widget in tracked)
        return bounds, bar.value(), bar.maximum()

    resting = positions()
    phone = hub.device_cards[-1]
    for checked in (True, False, True):
        phone.selection.click()
        QTest.qWait(35)
        wait_for_stable_geometry(qt_application, tracked)
        assert phone.selection.isChecked() == checked
        assert phone.remote_button.isEnabled() == checked
        assert positions() == resting
        assert remote.settings_toggle.isVisible() and remote.settings_toggle.isChecked() == expanded
        assert remote._mirror_session_controls.isHidden()
        if not expanded:
            gap = hub.cards_container.y() - hub.toolbar.geometry().bottom() - 1
            assert 0 <= gap <= 8


def test_apple_usb_snapshot_before_entering_mirror_page_keeps_local_selection(frame):
    first = IOSUSBDevice("a" * 40, "trusted", "同名手机", "iPhone", "18")
    second = IOSUSBDevice("b" * 40, "trusted", "同名手机", "iPhone", "18")
    first_key = first.record()["ip"]
    second_key = second.record()["ip"]
    frame._on_devices_updated(["pixel"])
    frame._on_ios_discovery(IOSDiscoverySnapshot("ready", (first, second)))
    hub = frame._device_hub
    first_card = next(card for card in hub.device_cards if card.device_id == first_key)
    first_card.selection.click()
    assert first_card.selection.isChecked() and first_card.remote_button.isEnabled()
    assert not hub.disconnect_button.isEnabled()
    frame._open_workspace_feature("devices", "overview")
    second_card = next(card for card in hub.device_cards if card.device_id == second_key)
    assert {card.device_id for card in hub.device_cards} == {"pixel", first_key, second_key}
    assert first_card.remote_button.isEnabled()
    assert not second_card.remote_button.isEnabled()
    first_card.selection.click()
    assert not first_card.selection.isChecked() and not first_card.remote_button.isEnabled()
    second_card.selection.click()
    assert frame.left_panel.selected_devices == []
    assert second_card.selection.isChecked()
    frame._open_workspace_feature("apps", "overview")
    assert set(frame.left_panel.device_context_snapshot().connected_devices) == {"pixel"}
    frame._open_workspace_feature("devices", "overview")
    assert second_card.selection.isChecked()
    frame._on_ios_discovery(IOSDiscoverySnapshot("ready", (first,)))
    frame._on_ios_discovery(IOSDiscoverySnapshot("ready", (first, second)))
    restored = next(card for card in hub.device_cards if card.device_id == second_key)
    assert not restored.selection.isChecked()
    assert frame.left_panel.selected_devices == []


def test_log_device_selection_reconnect_and_android_workspace_isolation(frame):
    """实际顶部选择器只给日志页提供受信任的 iPhone，断连保留原会话。"""
    iphone = IOSUSBDevice("a" * 40, "trusted", "日志测试机", "iPhone11,8", "18")
    untrusted = IOSUSBDevice("b" * 40, "untrusted", "待信任手机", "iPhone", "17")
    key = iphone.record()["ip"]
    frame._on_devices_updated(["ios:5555"])
    frame._on_ios_discovery(IOSDiscoverySnapshot("ready", (iphone, untrusted)))
    frame._open_workspace_feature("system", "logcat")
    bar = frame._global_device_bar
    bar.open_picker()
    picker = bar._picker
    assert set(picker._rows) == {"ios:5555", key}
    assert picker._rows[key].name_label.toolTip() == "iPhone XR"
    picker._rows[key].check_box.click()
    host = frame._workspace_feature_hosts["system"]
    page = host.stack.currentWidget()
    assert page.device_ip == key and page.ios_udid == iphone.udid and page._can_operate_device()
    assert bar.targets_button.accessibleName().startswith("当前设备 · iPhone XR")
    assert "iOS 18" in picker._rows[key].toolTip()
    assert frame.left_panel.selected_devices == []
    assert not frame.left_panel.remote_panel.ios_selection

    frame._open_workspace_feature("system", "performance")
    assert host.current_device_id != key
    bar.open_picker()
    assert set(bar._picker._rows) == {"ios:5555"}
    assert not frame._open_workspace_feature("devices", "files", device_id=key)
    frame._on_ios_discovery(IOSDiscoverySnapshot("ready"))
    frame._open_workspace_feature("system", "logcat", device_id=key)
    assert host.stack.currentWidget() is page and not page._can_operate_device()

    frame._on_ios_discovery(IOSDiscoverySnapshot("ready", (iphone,)))
    assert host.stack.currentWidget() is page and not page._can_operate_device()
    bar.open_picker()
    bar._picker._rows[key].check_box.click()
    assert page._can_operate_device()


def test_close_ios_log_from_device_row_waits_for_selection_in_logs(
    frame, qt_application, monkeypatch,
):
    monkeypatch.setattr(IOSLogWorker, "_capture_command", lambda self: [
        sys.executable, "-u", "-c", "import time; print('Dec 7 10:00:01 App[1] <Info>: test');"
        "time.sleep(15)",
    ])
    phone = IOSUSBDevice("a" * 40, "trusted", "测试手机", "iPhone11,8", "18")
    target = phone.record()["ip"]
    snapshot = IOSDiscoverySnapshot("ready", (phone,))
    frame.show()
    frame._on_devices_updated(["pixel"])
    frame._on_ios_discovery(snapshot)
    frame._open_workspace_feature("system", "logcat", device_id="pixel")
    host = frame._workspace_feature_hosts["system"]
    android_key = host.registry.current_key
    android_page = host.stack.currentWidget()
    bar = frame._global_device_bar
    bar.open_picker()
    picker = bar._picker
    picker._rows[target].check_box.click()
    key = host.registry.current_key
    page = host.stack.currentWidget()
    page.start_action.trigger()
    wait_until(qt_application, lambda: bool(page.entries))
    assert picker.close_button.isVisible() and picker.close_button.isEnabled()

    QTest.mouseClick(picker.close_button, Qt.MouseButton.LeftButton)
    wait_until(qt_application, lambda: host.registry.get(key) is None)
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert not isValid(page)
    frame._on_ios_discovery(snapshot)
    host.deactivate()
    assert host.activate_route(host.pending_route)
    assert frame.isVisible() and not frame._close_started
    assert host.current_feature == "logcat" and host.current_device_id == ""
    assert host.stack.currentWidget() is host.no_device_page
    assert host.registry.current_key is None
    assert host.registry.get(android_key) is android_page
    assert not picker.close_button.isVisible()
    assert not picker._rows[target].check_box.isChecked()

    bar.open_picker()
    picker._rows[target].check_box.click()
    assert host.registry.current_key.generation == key.generation + 1
    assert host.registry.current_key.device_id == target
    assert host.stack.currentWidget().worker is None


def test_log_picker_keeps_failed_platform_visible_but_rejects_new_selection(frame):
    """单平台枚举失败不覆盖另一平台的选择，也不能让缓存行呈现假勾选。"""
    phone = IOSUSBDevice("a" * 40, "trusted", "测试手机", "iPhone11,8", "18")
    key = phone.record()["ip"]
    ready = IOSDiscoverySnapshot("ready", (phone,))
    frame._on_devices_updated(["android"])
    frame._on_ios_discovery(ready)
    frame._open_workspace_feature("system", "logcat")
    bar = frame._global_device_bar
    bar.open_picker()
    picker = bar._picker
    host = frame._workspace_feature_hosts["system"]
    frame._on_ios_discovery(IOSDiscoverySnapshot("unavailable"))
    apple = picker._rows[key].check_box
    assert not apple.isEnabled()
    assert bar.status_label.text() == tr("在线 {count} 台").format(count=1)
    frame._select_operation_devices([key])
    assert host.current_device_id != key
    apple.click()
    assert not apple.isChecked() and host.current_device_id != key
    picker._rows["android"].check_box.click()
    assert host.current_device_id == "android"

    frame._on_ios_discovery(ready)
    frame.left_panel.set_device_discovery_state("unavailable")
    assert not picker._rows["android"].check_box.isEnabled()
    assert bar.status_label.text() == tr("在线 {count} 台").format(count=1)
    picker._rows[key].check_box.click()
    assert host.current_device_id == key
    page = host.stack.currentWidget()
    assert page._can_operate_device()
    frame._on_ios_discovery(IOSDiscoverySnapshot("tools_missing"))
    assert host.stack.currentWidget() is page and not page._can_operate_device()
    assert not picker._rows[key].check_box.isEnabled()
    frame._on_ios_discovery(ready)
    assert page._can_operate_device()
    frame.left_panel.set_device_discovery_state("ready")
    assert bar.status_label.text() == tr("在线 {count} 台").format(count=2)
    assert picker._rows["android"].check_box.isEnabled()
