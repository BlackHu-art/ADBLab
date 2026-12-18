"""混合设备快照中的候选、选择、可用平台与操作目标。"""

from services.devices.device_catalog import combined_context, ios_log_context
from services.devices.device_context import DeviceContextSnapshot
from services.devices.device_selection import mirror_targets, selectable


def test_log_override_does_not_modify_mirror_selection_or_admit_untrusted_devices():
    records = {"a": {"trust": "trusted", "udid": "demo"},
               "b": {"trust": "untrusted"}, "c": {"trust": "trusted"}}
    selection = ("a", "b", "c")
    assert ios_log_context(records, "ready", selection, None).selected_devices == ("a",)
    assert ios_log_context(records, "ready", selection, "").selected_devices == ()
    assert ios_log_context(records, "ready", (), "a").selected_devices == ("a",)
    assert ios_log_context(records, "ready", (), "b").connected_devices == ("a",)
    assert ios_log_context(records, "unavailable", selection, None).selected_devices == ()


def test_cross_platform_failures_keep_cached_rows_but_mask_only_affected_targets():
    for adb_state in ("ready", "unavailable", "scanning"):
        for ios_state in ("ready", "unavailable", "tools_missing"):
            adb = DeviceContextSnapshot(("a",), ("a",), adb_state)
            ios = DeviceContextSnapshot(("i",), ("i",), ios_state)
            merged = combined_context(adb, ios)
            assert merged.connected_devices == ("a", "i")
            assert selectable(merged, "a") == (adb_state != "unavailable")
            assert selectable(merged, "i") == (ios_state == "ready")
            assert merged.selected_devices == tuple(
                key for key in ("a", "i") if selectable(merged, key)
            )
            assert mirror_targets(adb) == (["a"] if adb_state == "ready" else [])
