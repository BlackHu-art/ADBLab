"""已信任的 USB 设备只按单键读取可展示的硬件属性。"""

from core.exec import CommandResult
from services.devices import ios_discovery

_PHONE = "a" * 40
_ROOT = {"DeviceName": "测试机", "ProductType": "iPhone11,8", "ProductVersion": "18.7.12",
         "CPUArchitecture": "arm64e", "BuildVersion": "22H390"}
_DOMAINS = {
    "com.apple.mobile.battery": {"BatteryCurrentCapacity": "0", "BatteryIsCharging": "false"},
    "com.apple.disk_usage": {"TotalDiskCapacity": "64000000000", "TotalDataAvailable": "0"},
}


def _scan(overrides=None, on_query=None, cancelled=lambda: False):
    def run(args, **kwargs):
        assert kwargs["native_only"]
        if args[0] == "idevice_id":
            return CommandResult(True, _PHONE)
        if args[0] == "idevicepair":
            return CommandResult(True)
        key = args[-1]
        if "-q" in args:
            domain = args[args.index("-q") + 1]
            assert args == ["ideviceinfo", "-u", _PHONE, "-q", domain, "-k", key]
            value = _DOMAINS[domain][key]
        else:
            assert args == ["ideviceinfo", "-s", "-u", _PHONE, "-k", key]
            value = _ROOT[key]
        if on_query:
            on_query(key, kwargs["timeout"])
        return (overrides or {}).get(key, CommandResult(True, value))

    return ios_discovery.discover_ios_devices(cancelled, resolve=lambda name: name, run=run)


def test_allowed_fields_are_read_with_the_required_session_and_zero_is_preserved():
    row, = _scan().records().values()
    assert row["Model"] == "iPhone11,8"
    assert row["model_name"] == "iPhone XR"
    assert row["Battery Level"] == "0%" and row["Battery Status"] == "未充电"
    assert row["Storage Total"] == "64 GB" and row["Storage Available"] == "0 GB"
    assert row["CPU Architecture"] == "arm64e" and row["build_version"] == "22H390"


def test_unavailable_or_malformed_properties_do_not_hide_independent_values():
    row, = _scan({
        "ProductType": CommandResult(True, "iPad999,1"),
        "BatteryCurrentCapacity": CommandResult(True, "101"),
        "BatteryIsCharging": CommandResult(True, "TRUE"),
        "TotalDataAvailable": CommandResult(False, error="not available"),
        "BuildVersion": CommandResult(True, "version-" + _PHONE),
    }).records().values()
    assert row["Model"] == "iPad999,1" and "model_name" not in row
    assert row["Battery Status"] == "充电中" and row["Storage Total"] == "64 GB"
    assert row["CPU Architecture"] == "arm64e" and row["system"] == "iPadOS 18.7.12"
    for absent in ("Battery Level", "Storage Available", "build_version"):
        assert absent not in row


def test_cancelling_between_hardware_properties_does_not_commit_partial_snapshot():
    keys = []

    def on_query(key, _timeout):
        keys.append(key)

    snapshot = _scan(on_query=on_query, cancelled=lambda: "BatteryCurrentCapacity" in keys)
    assert keys[-1] == "BatteryCurrentCapacity"
    assert snapshot.state == "cancelled" and snapshot.devices == ()


def test_slow_optional_properties_share_one_budget_and_keep_the_basic_record(monkeypatch):
    elapsed = 0.0
    calls = []

    def on_query(key, timeout):
        nonlocal elapsed
        if key not in ("DeviceName", "ProductType", "ProductVersion"):
            calls.append(key)
            elapsed += timeout

    monkeypatch.setattr(ios_discovery, "monotonic", lambda: elapsed)
    row, = _scan(on_query=on_query).records().values()
    assert 0 < len(calls) < 6 and 0 < elapsed <= 3
    assert row["system"] == "iOS 18.7.12" and row["trust"] == "trusted"


def test_storage_units_and_partial_capacity_reads():
    def storage(total, free):
        row, = _scan({"TotalDiskCapacity": CommandResult(True, total),
                      "TotalDataAvailable": CommandResult(True, free)}).records().values()
        return row.get("Storage Total"), row.get("Storage Available")

    assert storage("64000000000", "12500000000") == ("64 GB", "12.5 GB")
    assert storage("64000000000", "65000000000") == ("64 GB", None)
    assert storage("unavailable", "12500000000") == (None, "12.5 GB")


def test_two_devices_identified_before_details_and_cache_only_static_values():
    """两台设备可同时验证信任，详情前先交付完整名单，失败指标不会沿用旧值。"""
    from threading import Barrier

    other = "b" * 40
    barrier = Barrier(2)
    basic = []
    keys = []
    stale = False

    def run(args, **kwargs):
        if args[0] == "idevice_id":
            return CommandResult(True, f"{_PHONE}\n{other}")
        if args[0] == "idevicepair":
            barrier.wait(2)
            return CommandResult(True)
        key = args[-1]
        keys.append(key)
        if key == "CPUArchitecture":
            assert len(basic) == 1
        if key == "BatteryCurrentCapacity":
            return CommandResult(False) if stale else CommandResult(True, "82")
        return CommandResult(True, _ROOT.get(key, ""))

    def scan(previous=None):
        return ios_discovery.discover_ios_devices(
            resolve=lambda name: name, run=run, on_basic=basic.append, previous=previous,
        )

    first = scan()
    assert [d.udid for d in basic[0].devices] == [_PHONE, other]
    assert all(d.battery_level == "82" for d in first.devices)
    keys.clear()
    stale = True
    refreshed = scan(first)
    assert len(basic) == 1
    assert "CPUArchitecture" not in keys and "BuildVersion" not in keys
    assert all(not d.battery_level and d.cpu_arch == "arm64e" for d in refreshed.devices)
