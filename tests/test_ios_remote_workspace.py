"""主窗以独立 USB 快照打开已选苹果设备；两页共享勾选并与 ADB 目标隔离。"""

from services.devices.ios_discovery import IOSDiscoverySnapshot, IOSUSBDevice
from tests import test_global_device_context

frame = test_global_device_context.frame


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
    frame._open_workspace_feature("devices", "remote")
    remote = frame.left_panel.remote_panel
    assert set(remote.device_list.rows) == {"pixel", first_key, second_key}
    assert remote.device_list.rows[first_key].operation_button.isEnabled()
    assert not remote.device_list.rows[second_key].operation_button.isEnabled()
    remote.device_list.rows[first_key].check_box.click()
    assert not first_card.selection.isChecked() and not first_card.remote_button.isEnabled()
    remote.device_list.rows[second_key].check_box.click()
    assert frame.left_panel.selected_devices == []
    assert remote.device_list.rows[second_key].check_box.isChecked()
    frame._open_workspace_feature("apps", "overview")
    assert set(frame.left_panel.device_context_snapshot().connected_devices) == {"pixel"}
    frame._open_workspace_feature("devices", "remote")
    assert remote.device_list.rows[second_key].check_box.isChecked()
    frame._on_ios_discovery(IOSDiscoverySnapshot("ready", (first,)))
    frame._on_ios_discovery(IOSDiscoverySnapshot("ready", (first, second)))
    assert not remote.device_list.rows[second_key].check_box.isChecked()
    assert frame.left_panel.selected_devices == []
