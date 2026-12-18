"""验证 USB 枚举不会把身份、信任或操作目标关联到另一台设备。"""

from unittest.mock import Mock

from PySide6.QtTest import QSignalSpy

from core.exec import CommandResult
from gui.pages.device_hub import DeviceHubPage

PHONE = "0" * 8 + "-" + "1" * 16
PAD = "2" * 40


def test_usb_scan_matches_each_device_and_never_infers_trust_from_enumeration():
    from services.devices.ios_discovery import discover_ios_devices

    def run(args, **kwargs):
        assert kwargs["native_only"]
        if args[0] == "idevice_id":
            assert args[1:] == ["-l"]
            return CommandResult(True, f"{PHONE}\n{PAD}\n{PHONE}")
        target = args[args.index("-u") + 1]
        if args[0] == "idevicepair":
            assert args[-1] == "validate"
            if target == PAD:
                return CommandResult(False, error="Device is not paired with this host")
            return CommandResult(True)
        assert target == PHONE
        value = {"DeviceName": "实验设备", "ProductType": "iPhone15,2", "ProductVersion": "18.2"}
        if args[-1] in value:
            assert "-s" in args
            return CommandResult(True, value[args[-1]])
        return CommandResult(False, error="property unavailable")

    snapshot = discover_ios_devices(resolve=lambda name: name, run=run)
    assert snapshot.state == "ready"
    records = snapshot.records()
    assert len(records) == 2
    phone, pad = records.values()
    assert phone["name"] == "实验设备" and phone["system"] == "iOS 18.2"
    assert phone["trust"] == "trusted" and pad["trust"] == "untrusted"
    assert PHONE not in str(phone["ip"]) and PAD not in str(pad["ip"])
    assert phone["ip"] != pad["ip"] and PAD not in repr(snapshot)


def test_invalid_list_or_transport_failure_does_not_publish_usb_disconnect():
    from services.devices.ios_discovery import discover_ios_devices

    for result in (CommandResult(False, error="daemon unavailable"),
                   CommandResult(True, "not a USB identifier")):
        run = Mock(return_value=result)
        snapshot = discover_ios_devices(resolve=lambda name: name, run=run)
        assert snapshot.state == "unavailable" and run.call_count == 1
    assert discover_ios_devices(resolve=lambda _: None).state == "tools_missing"


def test_hub_keeps_apple_cards_separate_from_android_selection(qt_application):
    page = DeviceHubPage()
    target = "ios:fake"
    record = {"ip": target, "name": "实验设备", "platform": "ios", "trust": "trusted",
              "system": "iPadOS 18.2", "Model": "iPad13,4", "Brand": "Apple", "udid": PAD}
    actions = QSignalSpy(page.mirror_operation_requested)
    selection = QSignalSpy(page.selection_requested)
    try:
        page.set_device_context(["android"], ["android"], "ready")
        page.set_ios_devices({target: record}, "ready")
        android, apple = page.device_cards
        assert apple.name_label.text() == "实验设备"
        assert apple.summary_fields["system"].full_value() == "iPadOS 18.2"
        assert not apple.selection.isHidden() and apple.files_button.isHidden()
        assert not apple.remote_button.isEnabled()
        page.set_ios_selection((target,), False)
        assert apple.remote_button.isEnabled()
        apple.remote_button.click()
        assert list(actions.at(0)) == [target, "start"]
        assert selection.count() == 0
        page.set_device_context([], ["android"], "unavailable")
        assert apple.remote_button.isEnabled() and not android.remote_button.isEnabled()
        page.set_ios_devices({target: record}, "unavailable")
        assert "连接待确认" in apple.status_label.text() and not apple.remote_button.isEnabled()
        page.set_ios_devices({}, "ready")
        assert page.device_cards == (android,)
    finally:
        page.close()


def test_main_frame_only_publishes_successful_disconnect_and_rejects_wrong_action():
    from types import SimpleNamespace

    from gui.main_frame import MainFrame
    from services.devices.ios_discovery import IOSDiscoverySnapshot, IOSUSBDevice

    frame = SimpleNamespace(_closing=False, _ios_state="", _ios_records={}, _device_hub=Mock(),
                            _ios_log_target=None, _global_device_bar=Mock(),
                            _sync_log_device_context=Mock(),
                            _sync_device_labels=Mock(), left_panel=Mock(),
                            _open_workspace_feature=Mock(return_value=True))
    device = IOSUSBDevice(PHONE, "trusted", "测试手机", "iPhone15,2", "18.2")
    MainFrame._on_ios_discovery(frame, IOSDiscoverySnapshot("ready", (device,)))
    key = device.record()["ip"]
    remote = frame.left_panel.remote_panel
    assert set(remote.set_ios_devices.call_args.args[0]) == {key}
    frame.left_panel.device_context_snapshot.return_value = SimpleNamespace(
        discovery_state="ready", selected_devices=("pixel",),
    )
    MainFrame._open_device_tool(frame, "apps", "manager", key)
    frame._open_workspace_feature.assert_not_called()
    assert frame._device_hub.set_ios_devices.call_args == remote.set_ios_devices.call_args
    MainFrame._on_ios_discovery(frame, IOSDiscoverySnapshot("unavailable"))
    assert set(remote.set_ios_devices.call_args.args[0]) == {key}
    MainFrame._on_ios_discovery(frame, IOSDiscoverySnapshot("ready"))
    assert remote.set_ios_devices.call_args.args == ({}, "ready")


def test_scan_stop_waits_for_inflight_and_no_snapshot_after_shutdown(monkeypatch, qt_application):
    from threading import Event

    from gui.workers import ios_discovery
    from services.devices.ios_discovery import IOSDiscoverySnapshot

    entered = Event()
    release = Event()

    def query(cancelled, **_options):
        entered.set()
        release.wait(2)
        assert cancelled()
        return IOSDiscoverySnapshot("ready")

    monkeypatch.setattr(ios_discovery, "discover_ios_devices", query)
    monitor = ios_discovery.IOSDiscoveryMonitor(None)
    received = QSignalSpy(monitor.snapshot_ready)
    monitor.request_refresh()
    assert entered.wait(1)
    monitor.stop()
    monitor.request_refresh()
    release.set()
    assert monitor.wait(1)
    qt_application.processEvents()
    assert received.count() == 0


def test_usb_display_fields_do_not_publish_embedded_identifier():
    from services.devices.ios_discovery import IOSUSBDevice

    row = IOSUSBDevice(PHONE, "trusted", "机房-" + PHONE, "iPhone" + PHONE, PHONE).record()
    assert all(PHONE not in value for key, value in row.items() if key != "udid")


def test_equivalent_usb_ids_share_a_row_and_only_original_spelling_reaches_tools():
    from services.devices.ios_discovery import IOSUSBDevice, discover_ios_devices
    from services.devices.ios_identity import normalize_udid

    canonical = PHONE.replace("-", "")
    assert normalize_udid(PHONE) == normalize_udid(canonical) == canonical
    assert normalize_udid("f" * 40) == "f" * 40
    for bad in ("bad", "-" + canonical, "x" * 24, canonical + "\n", None):
        assert normalize_udid(bad) == ""
    run = Mock(side_effect=[CommandResult(True, f"{PHONE}\n{canonical}"),
                            CommandResult(False, error="not paired")])
    snapshot = discover_ios_devices(resolve=lambda name: name, run=run)
    assert len(snapshot.devices) == 1
    assert run.call_args.args[0] == ["idevicepair", "-u", PHONE, "validate"]
    assert snapshot.devices[0].record()["ip"] == IOSUSBDevice(canonical).record()["ip"]


def test_unchanged_ios_snapshot_keeps_device_rows_and_mirror_selection():
    from types import SimpleNamespace

    from gui.main_frame import MainFrame
    from services.devices.ios_discovery import IOSDiscoverySnapshot, IOSUSBDevice

    frame = SimpleNamespace(_closing=False, _ios_state="", _ios_records={}, _device_hub=Mock(),
                            _ios_log_target=None, _global_device_bar=Mock(),
                            _sync_log_device_context=Mock(),
                            _sync_device_labels=Mock(), left_panel=Mock())
    snapshot = IOSDiscoverySnapshot("ready", (IOSUSBDevice(PHONE, "trusted", "手机"),))
    MainFrame._on_ios_discovery(frame, snapshot)
    MainFrame._on_ios_discovery(frame, snapshot)
    frame._device_hub.set_ios_devices.assert_called_once_with(snapshot.records(), "ready")
    remote = frame.left_panel.remote_panel
    remote.set_ios_devices.assert_called_once_with(snapshot.records(), "ready")
    frame._sync_device_labels.assert_called_once_with()


def test_capture_identity_check_only_reads_usb_list_and_preserves_enumeration_failure():
    from services.devices.ios_discovery import list_usb_udids

    probe = Mock(side_effect=[CommandResult(True, PHONE), CommandResult(True, ""),
                              CommandResult(False, error="backend unavailable"),
                              CommandResult(True, "invalid id")])
    def resolver(name):
        return name

    assert list_usb_udids(resolve=resolver, run=probe) == {PHONE.replace("-", "")}
    assert list_usb_udids(resolve=resolver, run=probe) == frozenset()
    assert list_usb_udids(resolve=resolver, run=probe) is None
    assert list_usb_udids(resolve=resolver, run=probe) is None
    assert all(call.args[0] == ["idevice_id", "-l"] for call in probe.call_args_list)
