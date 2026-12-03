"""主窗展示同一份 USB 和 ADB 列表；苹果设备投屏选择与 ADB 操作目标独立。"""

import pytest
from PySide6.QtTest import QTest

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
