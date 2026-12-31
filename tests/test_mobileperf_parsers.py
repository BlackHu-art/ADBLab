"""mobileperf 解析器对空/畸形输入的健壮性契约测试（对应 B1/B2/B4 修复）。"""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from mobileperf.android.cpu_top import PckCpuinfo
from mobileperf.android.fps import SurfaceStatsCollector
from mobileperf.android.process_status import ProcessStatusSampler
from mobileperf.android.tools.androiddevice import ADB
from mobileperf.android.trafficstats import NetDevInfo, TrafficSnapshot


@pytest.mark.parametrize("rows", [
    "u0_a1 17 1 512 32 f S cat org.example.app",
    "u0_a1 17 1 512 32 f S org.example.app\nu10_a1 28 1 512 32 f S org.example.app --service",
    "u0_a1 17 1 512 32 f S org.example.app\nu10_a1 bad 1 512 32 f S org.example.app",
    "u0_a1 17 1 512 32 f S org.example.app\nu10_a1 28 1 512 32 f S",
])
def test_process_status_never_reads_an_argument_or_an_ambiguous_target(rows):
    """错误或残缺的第二条不能让第一条变成唯一可信进程。"""
    adb = ADB.__new__(ADB)
    adb._sdk_version = 34
    adb.run_shell_cmd = Mock(return_value="USER PID PPID VSZ RSS WCHAN S ARGS\n" + rows)
    assert ProcessStatusSampler(adb, "org.example.app", 1).read() is None
    assert [call.args for call in adb.run_shell_cmd.call_args_list] == [("ps -A",)]


@pytest.mark.parametrize("sdk,header,row,ppid,state", [
    (25, "USER PID PPID VSIZE RSS WCHAN PC NAME", "u0_a1 17 2 9 8 f 0 S app:worker", 2, "S"),
    (25, "PID USER VSZ STAT COMMAND", "17 u0_a1 30 S N {wrapper} app:worker -v", 0, "S N"),
    (34, "PID PPID USER VSZ STAT COMMAND", "17 2 u0_a1 30 S< app:worker --arg", 2, "S<"),
    (34, "PID USER TIME COMMAND", "17 u0_a1 0:01 app:worker --arg", 0, ""),
    (34, "USER PID PPID VSZ RSS WCHAN S NAME", "u0_a1 17 2 9 8 f S app:worker -f", 2, "S"),
])
def test_process_table_keeps_identity_and_state_by_header(sdk, header, row, ppid, state):
    adb = ADB.__new__(ADB)
    adb._sdk_version = sdk
    adb.run_shell_cmd = Mock(return_value=f"  {header}\r\n{row}\r\n")
    assert adb.list_process() == [{
        "pid": 17, "ppid": ppid, "uid": "u0_a1", "status": state, "proc_name": "app:worker",
    }]
    adb.run_shell_cmd.assert_called_once_with("ps" if sdk < 26 else "ps -A")


def test_installed_packages_rejects_partial_records_without_losing_legal_rows():
    adb = ADB.__new__(ADB)
    adb.run_shell_cmd = Mock(return_value=(
        "package:android\r\npackage:org.example\npackage:other:partial\n"
        "warning: bad package\npackage:\npackage"
    ))
    assert adb.list_installed_app() == ["android", "org.example"]
    adb.run_shell_cmd.assert_called_once_with("pm list packages")


def test_traffic_snapshot_matches_uid_exactly_not_substring():
    source = (
        "2 wlan0 0x0 10123 0 100 10 200 20 0 0 0 0 0 0 0 0 0 0 0 0\n"
        "3 wlan0 0x0 101234 0 999 90 999 90 0 0 0 0 0 0 0 0 0 0 0 0\n"
        "4 rmnet0 0x0 10123 1 300 30 400 40 0 0 0 0 0 0 0 0 0 0 0 0\n"
    )
    snap = TrafficSnapshot(source, "com.example", "10123")

    # 仅 uid 完全等于 10123 的两行被统计，101234 行被排除。
    assert snap.rx_uid_bytes == 100 + 300
    assert snap.tx_uid_bytes == 200 + 400
    assert snap.total_uid_bytes == 1000
    # 第一行 cnt_set=0 记后台，第三行 cnt_set=1 记前台。
    assert snap.bg_bytes == 100 + 200
    assert snap.fg_bytes == 300 + 400


def test_traffic_snapshot_skips_short_malformed_lines():
    source = (
        "2 wlan0 0x0 10123 0 100 10 200\n"  # 列数不足 9
        "broken\n"
        "3 rmnet0 0x0 10123 0 50 5 60 6 0 0 0 0 0 0 0 0 0 0 0 0\n"
    )
    snap = TrafficSnapshot(source, "com.example", "10123")

    assert snap.rx_uid_bytes == 50
    assert snap.tx_uid_bytes == 60
    assert not snap.available


def test_traffic_snapshots_keep_exact_large_counters_and_interface_order():
    maximum = (1 << 64) - 1
    source = (f"2 lo 0x0 12 0 {maximum} 2 100 3\r\n"
              "3 wlan0 0x0 12 1 1 4 2 5\n4 wlan0 0x9 12 1 888 1 888 2")
    snapshot = TrafficSnapshot(source, "app", "12")
    assert snapshot.available and snapshot.total_uid_bytes == maximum + 103
    assert snapshot.fg_bytes == 3 and snapshot.bg_bytes == snapshot.lo_uid_bytes == maximum + 100
    assert snapshot.total_uid_packets == 14
    device = NetDevInfo(f"rmnet1: {maximum} 0 0 0 0 0 0 0 3\nwlan0: 8 0 0 0 0 0 0 0 5")
    assert device.available and device.total == maximum + 16
    assert list(device.interfaces.items()) == [("rmnet1", (maximum, 3)), ("wlan0", (8, 5))]


def test_netdev_info_mobile_total_uses_mobile_counters():
    source = (
        "wlan0: 100 0 0 0 0 0 0 0 200 0 0 0 0 0 0 0\n"
        "rmnet0: 300 0 0 0 0 0 0 0 400 0 0 0 0 0 0 0\n"
    )
    info = NetDevInfo(source)

    assert info.wifi_total == 100 + 200
    assert info.mobile_total == 300 + 400
    assert info.total == info.wifi_total + info.mobile_total


def test_cpu_device_only_and_unrepresentable_process_sum_are_not_fake_zeroes():
    source = "User 31%, System 4%, IOW 0%, IRQ 0%\n"
    device = PckCpuinfo(None, source, sdkversion=25)
    assert device.device_cpu_rate == 35 and not device.package_list
    info = PckCpuinfo(["app", "app:worker"], (
        source + "PID CPU% ARGS\n1 1e308 app\n2 1e308 app:worker\n"
    ), sdkversion=25)
    assert info.device_cpu_rate == 35
    assert [row["pid_cpu"] for row in info.package_list] == ["1e308", "1e308"]
    assert info.total_pid_cpu == ""


def test_pck_cpuinfo_short_line_without_cpu_column_does_not_crash():
    # 无 CPU% 表头时 get_cpucol_index 回退为默认 2，目标行不足 3 列导致 CPU 字段为空。
    source = "123 com.example.app\n"
    info = PckCpuinfo(["com.example.app"], source, sdkversion=26)

    assert info.pid == "123"
    assert info.total_pid_cpu == 0


@pytest.mark.parametrize("reverse", [False, True])
def test_cpu_fields_belong_to_the_exact_process_even_when_rows_are_short(reverse):
    packages = ["app", "app:worker", "app:missing", "app:empty"]
    if reverse:
        packages.reverse()
    info = PckCpuinfo(packages, (
        "PID USER CPU% ARGS\n"
        "1 other 92% app:other\n"
        "123 u0_a1 17% app\n"
        "456 app:worker\n"
        "789 u0_a2 app:empty\n"
    ), 26)
    assert [p["package"] for p in info.package_list] == packages
    fields = {p["package"]: (p["pid"], p.get("uid", ""), p["pid_cpu"]) for p in info.package_list}
    assert fields == {
        "app": ("123", "u0_a1", "17"), "app:worker": ("456", "", ""),
        "app:missing": ("", "", ""), "app:empty": ("789", "u0_a2", ""),
    }
    assert info.total_pid_cpu == 17


@pytest.mark.parametrize("columns", ["S[%CPU]", "S [%CPU]", "S %CPU"])
def test_cpu_toybox_sort_marker_keeps_column_position_and_rejects_missing_values(columns):
    info = PckCpuinfo(["app", "app:worker"], (
        f"PID UID {columns} %MEM ARGS\n"
        "123 shell R 12.5 70 app\n"
        "456 other S NaN 20 app:worker\n"
    ), 26)
    assert [row["pid_cpu"] for row in info.package_list] == ["12.5", ""]
    assert info.total_pid_cpu == 12.5


@pytest.mark.parametrize(("header", "row", "uid"), [
    ("PID[%CPU] %MEM ARGS", "123 17 2 app", ""),
    ("[PID] USER PR CPU% ARGS", "123 u0_a1 20 17 app", "u0_a1"),
])
def test_cpu_sort_marker_on_first_columns_does_not_read_memory_or_priority(header, row, uid):
    info = PckCpuinfo(["app"], f"{header}\n{row}\n", 26)
    assert info.package_list == [{"package": "app", "pid": "123", "uid": uid, "pid_cpu": "17"}]
    assert info.total_pid_cpu == 17


@pytest.mark.parametrize("other", ["42 u0_a1", "42 u10_a1", "41 u10_a1"])
@pytest.mark.parametrize("reverse", [False, True])
def test_cpu_does_not_pick_a_profile_by_row_order(other, reverse):
    rows = ["41 u0_a1 5 app", f"{other} 95 app"]
    if reverse:
        rows.reverse()
    info = PckCpuinfo(["app", "app:worker", "app"], (
        f"PID USER %CPU NAME\n{rows[0]}\n43 u0_a1 0 app:worker\n"
        f"44 u0_a1 71 App\n{rows[1]}\n"
    ), 34)
    absent = {"package": "app", "pid": "", "uid": "", "pid_cpu": ""}
    assert info.package_list == [
        absent, {"package": "app:worker", "pid": "43", "uid": "u0_a1", "pid_cpu": "0"}, absent,
    ]
    assert info.total_pid_cpu == 0


@pytest.mark.parametrize("position", ["before", "after", "missing"])
def test_cpu_does_not_count_a_meminfo_argument_as_the_target(position):
    rows = ["99 shell 1 dumpsys meminfo app"]
    if position != "missing":
        rows.insert(int(position == "after"), "41 u0_a1 5 app")
    info = PckCpuinfo(["app"], "PID USER %CPU ARGS\n" + "\n".join(rows), 34)
    expected = ("", "", "") if position == "missing" else ("41", "u0_a1", "5")
    assert (info.pid, info.uid, info.pck_cpu_rate) == expected


def test_cpu_keeps_the_header_of_each_row_and_rejects_late_duplicates():
    info = PckCpuinfo(["app", "app:worker", "helper"], (
        "PID USER %CPU NAME\n41 u0_a1 5 app\n43 u0_a1 7 app:worker\n"
        "[PID] PR CPU% UID NAME\n44 20 13% shell helper\n42 20 95% u10_a1 app\n"
    ), 34)
    assert [(r["pid"], r["uid"], r["pid_cpu"]) for r in info.package_list] == [
        ("", "", ""), ("43", "u0_a1", "7"), ("44", "shell", "13"),
    ]
    assert info.total_pid_cpu == 20


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("owner", ["other", "app:worker"])
def test_cpu_rejects_conflicting_pid_before_filtering_targets(owner, reverse):
    rows = ["41 u0_a1 5 app", f"41 u0_a1 95 {owner}", "43 u0_a1 7 app:ok"]
    if reverse:
        rows.reverse()
    info = PckCpuinfo(["app", "app:worker", "app:ok"],
                      "PID USER %CPU ARGS\n" + "\n".join(rows), 34)
    assert [(r["pid"], r["uid"], r["pid_cpu"]) for r in info.package_list] == [
        ("", "", ""), ("", "", ""), ("43", "u0_a1", "7"),
    ]
    assert info.total_pid_cpu == 7


@pytest.mark.parametrize("column", ["CMDLINE", "COMM", "UNKNOWN"])
def test_cpu_does_not_guess_a_process_or_summary_from_command_arguments(column):
    output = (
        f"PID USER CPU% {column}\n41 shell 95 dumpsys meminfo app\n"
        "42 shell 2 echo 400%cpu 56%user 1%nice 46%sys 285%idle 0%iow 10%irq 2%sirq 0%host\n"
    )
    reading = PckCpuinfo(["app"], output, 34)
    assert (reading.device_cpu_rate, reading.pid, reading.pck_cpu_rate) == ("", "", "")
    assert reading.has_cpu_header


def test_cpu_invalid_owner_cannot_promote_another_pid_or_erase_an_unrelated_row():
    output = (
        "PID USER CPU% CMDLINE\n41 u0 5 app\n４１ shell NaN other\n42 u0 50 app\n"
        "43 u0 2 ok\n43 u0 2 ok\n43 u0\n0 shell 77 ignored\n"
    )
    reading = PckCpuinfo(["app", "ok", "ignored"], output, 34)
    assert [r["pid"] for r in reading.package_list] == ["", "43", ""]
    assert reading.total_pid_cpu == 2


def test_netdev_info_short_wlan0_line_does_not_crash():
    # wlan0 行字段不足 10 时跳过，不再 items[9] IndexError。
    info = NetDevInfo("wlan0: 100 0 0 0\n")

    assert info.wifi_total == 0
    assert info.total == 0


def test_meminfo_package_short_or_non_numeric_total_is_skipped():
    from mobileperf.android.meminfos import MemInfoPackage

    assert MemInfoPackage("TOTAL\n").totalAllocHeap == 0
    assert MemInfoPackage("TOTAL abc\n").totalAllocHeap == 0


@pytest.mark.parametrize("detail", [
    "Warning: Activity not started: intent delivered to existing instance",
    "Error: Permission Denial: cannot start activity",
    "Starting: Intent { cmp=com.example/.Main note=source: preview }",
])
def test_start_activity_preserves_values_containing_colon_separators(detail):
    adb = ADB.__new__(ADB)
    adb.run_shell_cmd = Mock(return_value=f"{detail}\nStatus: ok\nComplete\n")

    result = adb.start_activity("com.example/.Main")

    key, value = detail.split(": ", 1)
    assert result == {key: value, "Status": "ok"}
    assert adb.run_shell_cmd.call_args.kwargs["timeout"] == 30


def test_start_activity_keeps_empty_and_unstructured_output_compatible():
    adb = ADB.__new__(ADB)
    adb.run_shell_cmd = Mock(side_effect=["", "Starting an activity\nComplete"])

    assert adb.start_activity("com.example/.Main") == {}
    assert adb.start_activity("com.example/.Main", wait=False) == {}


@pytest.mark.parametrize("body", [
    "abc u0 com.example/.Main", "abc u10 com.example/.Main",
    "abc u123 com.example/.Main", "abc com.example/.Main",
    "abc   u10\tcom.example/.Main",
])
def test_focus_activity_extracts_component_with_optional_android_user(body):
    adb = ADB.__new__(ADB)
    adb.run_shell_cmd = Mock(return_value=f"  mCurrentFocus=Window{{{body}}}\n")

    assert adb.get_focus_activity() == "com.example/.Main"
    assert adb.get_foreground_process() == "com.example"


@pytest.mark.parametrize("output", [
    "", "   \n", "mCurrentFocus=null", "mCurrentFocus=Window{abc}",
    "mCurrentFocus=Window{abc u0}", "mCurrentFocus=Window{abc u10}",
    "mCurrentFocus=Window{abc u-1 com.example/.Main}",
    "mCurrentFocus=Window{abc ux com.example/.Main}",
    "mCurrentFocus=Window{abc u10 com.example/.Main", "mCurrentFocus=Window{",
])
def test_focus_activity_missing_or_malformed_window_is_unavailable(output):
    adb = ADB.__new__(ADB)
    adb.run_shell_cmd = Mock(return_value=output)

    assert adb.get_focus_activity() == ""
    assert adb.get_foreground_process() == ""


@pytest.mark.parametrize("second", [
    "u10 com.example/.Main", "u0 com.other/.Main", "u0 com.example/.Dialog",
])
def test_foreground_window_rejects_ambiguous_component_or_user(second):
    adb = ADB.__new__(ADB)
    lines = ["mCurrentFocus=Window{a u0 com.example/.Main}", f"mCurrentFocus=Window{{b {second}}}"]
    adb.run_shell_cmd = Mock(side_effect=["\n".join(lines), "\n".join(reversed(lines))])
    assert adb.get_focus_activity() == ""
    assert adb.get_foreground_process() == ""
    assert adb.run_shell_cmd.call_count == 2


@pytest.mark.parametrize("user", ["u0", "u10"])
@pytest.mark.parametrize("has_target", [True, False])
def test_focus_component_drives_actual_gfxinfo_window_matching(user, has_target):
    def query(command):
        if command == "dumpsys window windows":
            return f"mCurrentFocus=Window{{abc {user} com.example/.Main}}"
        if command == "dumpsys SurfaceFlinger --latency 'com.example/.Main'":
            return "16666666\n"
        assert command == "dumpsys gfxinfo 'com.example' framestats"
        other = (
            "Window: com.example/.MainPopup\n---PROFILEDATA---\n"
            "Flags,IntendedVsync,Vsync,FrameCompleted\n"
            "0,2000000000,2001000000,2015000000\n---PROFILEDATA---\n"
        )
        target = (
            "Window: com.example/.Main\n---PROFILEDATA---\n"
            "Flags,IntendedVsync,Vsync,FrameCompleted\n"
            "0,1000000000,1001000000,1015000000\n---PROFILEDATA---\n"
        )
        return other + (target if has_target else "")

    adb = ADB.__new__(ADB)
    adb.run_shell_cmd = query
    adb.get_sdk_version = lambda: 34
    collector = SurfaceStatsCollector(SimpleNamespace(adb=adb), 1, "com.example", None, 166)
    collector.focus_window = collector.get_focus_activity()

    result = collector._get_surfaceflinger_frame_data()

    assert result == ((0.016666666, [[1.0, 1.001, 1.015]]) if has_target else (None, None))


@pytest.mark.parametrize("data", [
    "note\u2028package:org.example", "package:org.example\nError: bad",
])
def test_install_preflight_rejects_diagnostic_package_lists(data):
    adb = ADB.__new__(ADB)
    adb.run_shell_cmd = Mock(return_value=data)
    assert not adb.is_app_installed("org.example")
    adb.run_shell_cmd.assert_called_once_with("pm list packages")
