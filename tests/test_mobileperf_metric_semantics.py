"""验证内存与网络采集值的归属，防止把其他指标当作目标进程数据。"""

import csv
from types import SimpleNamespace

import pytest

from mobileperf.android import trafficstats
from mobileperf.android.globaldata import RuntimeData
from mobileperf.android.meminfos import MemInfoDevice, MemInfoPackage, MemInfoPackageCollector
from mobileperf.android.trafficstats import TrafficCollecor
from services.perf_chart_data import load_result_metrics


@pytest.mark.parametrize("pss_line, expected", [
    ("102,400K: com.example.app (pid 123 / activities)", "100.0"),
    ("243786 kB: 0 kB: com.example.app (pid 123 / activities)", "238.07"),
])
def test_memory_uses_pss_section_even_when_rss_precedes_it(pss_line, expected):
    source = (
        "Total RSS by process:\n"
        "  409,600K: com.example.app (pid 123 / activities)\n"
        "Total PSS by process:\n"
        f"  {pss_line}\n"
        "Total PSS by OOM adjustment:\n"
        "  819,200K: com.example.app (pid 456 / activities)\n"
    )

    sample = MemInfoDevice(source, ["com.example.app"])

    assert sample.package_pid_pss_list == [
        {"package": "com.example.app", "pid": "123", "pss": expected},
    ]
    assert sample.total_pss == float(expected)


@pytest.mark.parametrize("source", [
    "Total RSS by process:\n  409,600K: com.example.app (pid 123)\n",
    "Total PSS by process:\n  ,,,K: com.example.app (pid 123)\n",
    "Total PSS by process:\n  1,,024K: com.example.app (pid 123)\n",
    "Total PSS by process:\n  1K: com.other.app (pid 456)\n"
    "Total PSS by OOM adjustment:\n  409,600K: com.example.app (pid 123)\n",
])
def test_memory_does_not_substitute_other_sections_when_process_pss_is_missing(source):
    sample = MemInfoDevice(source + " Free RAM: 1,024K\n", ["com.example.app"])

    assert sample.package_pid_pss_list == [
        {"package": "com.example.app", "pid": "", "pss": ""},
    ]
    assert sample.total_pss == ""
    assert sample.freemem == 1.0


@pytest.mark.parametrize(("free_line", "expected"), [
    ("Free RAM: 524,288K (cached)", 512.0),
    ("\tFree RAM: 524288 kB", 512.0),
    ("  Free RAM: 0K", 0.0),
    ("", ""),
    (" Free RAM:\n  524,288K: other (pid 42)", ""),
])
def test_free_ram_is_independent_of_partial_process_samples(free_line, expected):
    sample = MemInfoDevice(
        f"Total RAM: 4,194,304K\n{free_line}\nTotal PSS by process:\n"
        "  1,024K: app:worker (pid 42)\n", ["app", "app:worker"],
    )
    assert sample.freemem == expected
    assert sample.total_pss == 1.0
    assert [entry["pss"] for entry in sample.package_pid_pss_list] == ["", "1.0"]


@pytest.mark.parametrize("line, expected", [
    ("102400K: com.example.app (pid 123)", "100.0"),
    ("102400 kB: com.example.app (pid 123 / activities)", "100.0"),
    ("243786 kB: 0 kB: com.example.app (pid 123 / activities)", "238.07"),
])
def test_memory_keeps_legacy_single_and_double_column_pss(line, expected):
    sample = MemInfoDevice(line, ["com.example.app"])

    assert sample.package_pid_pss_list == [
        {"package": "com.example.app", "pid": "123", "pss": expected},
    ]


def test_memory_collector_never_borrows_fields_or_pid_from_other_sections(tmp_path):
    package = "com.example.app"
    main = f"** MEMINFO in pid 41 [{package}] **\r TOTAL 2048 0 512 128\r System: 0\r"
    child = (
        f"** MEMINFO in pid 42 [{package}:worker] **\r TOTAL 8192 0 3072 128\r"
        " Java Heap: 4096\r Native Heap: 2048\r"
    )
    adb = SimpleNamespace(run_shell_cmd=lambda command: output)
    collector = MemInfoPackageCollector(SimpleNamespace(adb=adb), [package, package + ":worker"])
    collector._result_dir = str(tmp_path)
    for output in (main + child, child + main):
        sample = collector._dumpsys_process_meminfo(package)
        assert (sample.pid, sample.totalPSS, sample.totalAllocHeap) == ("41", 2.0, 0.5)
        assert (sample.javaHeap, sample.nativeHeap, sample.system) == ("", "", 0.0)
        sample = collector._dumpsys_process_meminfo(package + ":worker")
        assert (sample.pid, sample.totalPSS, sample.javaHeap, sample.system) == ("42", 8.0, 4.0, "")
    for output in (child, main + main, main + main.replace("41", "43")):
        assert not collector._dumpsys_process_meminfo(package).totalPSS
    output = "TOTAL 1024 0 256 512\r"
    assert collector._dumpsys_process_meminfo(package).totalPSS == 1.0


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("other", ["2048K: app:worker", "1,,024K: unselected"])
def test_device_pss_rejects_pid_collision_even_when_the_counter_is_bad(other, reverse):
    lines = ["1024K: app (pid 41)", f"{other} (pid ４１)", "3072K: app:ok (pid 43)"]
    if reverse:
        lines.reverse()
    sample = MemInfoDevice("Total PSS by process:\n" + "\n".join(lines),
                           ["app", "app:worker", "app:ok"])
    assert [(r["pid"], r["pss"]) for r in sample.package_pid_pss_list] == [
        ("", ""), ("", ""), ("43", "3.0"),
    ]
    assert sample.total_pss == 3


def test_device_pss_does_not_promote_a_second_pid_or_accept_zero_as_an_owner():
    sample = MemInfoDevice(
        "1024K: app (pid 41)\n1,,024K: app (pid 42)\n2048K: other (pid 0)\n"
        "１０２４K: live (pid ４３)\n", ["app", "other", "live"],
    )
    assert [r["pid"] for r in sample.package_pid_pss_list] == ["", "", "４３"]
    assert sample.total_pss == 1


def test_process_detail_checks_pid_in_its_own_response_only():
    first = "** MEMINFO in pid 41 [app] **\rTOTAL 1024\r"
    second = "** MEMINFO in pid 41 [app:worker] **\rTOTAL 2048\r"
    for name, section, total in (("app", first, 1), ("app:worker", second, 2)):
        for output in (first + second, second + first):
            sample = MemInfoPackage(output, process=name)
            assert (sample.pid, sample.totalPSS, sample.dump) == (0, 0, "")
        assert MemInfoPackage(section, process=name).totalPSS == total
    assert MemInfoPackage(first.replace("41", "0"), process="app").totalPSS == 0


def test_incomplete_process_header_is_still_a_section_boundary():
    broken = "** MEMINFO in pid ? [other] **\rTOTAL 3072\rJava Heap: 2048\r"
    target = "** MEMINFO in pid 12 [main] **\rTOTAL 1024\r"
    assert MemInfoPackage(broken, process="main").totalPSS == 0
    for dump in (target + broken, broken + target):
        sample = MemInfoPackage(dump, process="main")
        assert sample.totalPSS == 1.0 and sample.javaHeap == ""


def test_memory_device_preserves_cr_and_ignores_ambiguous_or_nonfinite_samples(tmp_path):
    huge = "9" * 310
    output = (
        f"Total RAM: 4096K\rFree RAM: {huge}K\rTotal PSS by process:\r"
        f"1024K: main (pid 1)\r{huge}K: bad (pid 2)\r"
        "512K: same (pid 3)\r3072K: same (pid 4)\r0K: zero (pid 5)\r"
    )
    collector = MemInfoPackageCollector(
        SimpleNamespace(adb=SimpleNamespace(run_shell_cmd=lambda cmd: output)),
        ["main", "bad", "same", "zero"],
    )
    collector._result_dir = str(tmp_path)
    sample = collector._dumpsys_meminfo()
    assert (sample.totalmem, sample.freemem, sample.total_pss) == (4.0, "", 1.0)
    assert [row["pss"] for row in sample.package_pid_pss_list] == ["1.0", "", "", "0.0"]
    assert not sample.package_pid_pss_list[2]["pid"]


def test_memory_matches_complete_process_names_without_regex_wildcards():
    source = (
        "Total PSS by process:\n"
        "  409,600K: comXexampleYapp (pid 111)\n"
        "  204,800K: com.example.app:remote (pid 222)\n"
        "  102,400K: com.example.app (pid 333)\n"
    )

    sample = MemInfoDevice(source, ["com.example.app", "com.example.app:remote"])

    assert sample.package_pid_pss_list == [
        {"package": "com.example.app", "pid": "333", "pss": "100.0"},
        {"package": "com.example.app:remote", "pid": "222", "pss": "200.0"},
    ]
    assert sample.total_pss == 300.0


@pytest.mark.parametrize("packages", [["com.example.app"],
                                     ["com.example.app", "com.example.other"]])
def test_modern_traffic_csv_keeps_device_values_and_marks_process_bytes_unavailable(
    monkeypatch, tmp_path, packages,
):
    clock = [0.0]
    monkeypatch.setattr(trafficstats, "time", SimpleNamespace(time=lambda: clock[0]))
    commands = []

    def query(command):
        commands.append(command)
        # 同一网络命名空间中的所有 /proc/<pid>/net/dev 都返回同一份接口计数。
        received = 1024 + int(clock[0]) * 102400
        return f"wlan0: {received} 0 0 0 0 0 0 0 2048 0 0 0 0 0 0 0\n"

    collector = TrafficCollecor(SimpleNamespace(adb=SimpleNamespace(
        get_sdk_version=lambda: 34,
        get_pid_from_pck=lambda package: 42 if package == "com.example.app" else 43,
        run_shell_cmd=query,
    )), packages, interval=1, timeout=2)
    collector._stop_event.wait = lambda seconds: clock.__setitem__(0, clock[0] + seconds)
    RuntimeData.begin_run()
    RuntimeData.package_save_path = str(tmp_path)
    try:
        collector._collect_traffic_thread("unused-start")
    finally:
        RuntimeData.end_run()

    with (tmp_path / "traffic.csv").open(encoding="utf-8", newline="") as stream:
        header, baseline, sample = list(csv.reader(stream))
    expected_header = ["datetime", "device_total(KB)", "device_receive(KB)",
                       "device_transport(KB)"]
    for _package in packages:
        expected_header.extend(["package", "pid", "pid_rx(KB)", "pid_tx(KB)", "pid_total(KB)"])
    if len(packages) > 1:
        expected_header.append("total_proc_traffic(kB)")
    assert header == expected_header
    assert len(baseline) == len(sample) == len(header)
    assert baseline[1:4] == ["0.0", "0.0", "0.0"]
    assert sample[1:4] == ["100.0", "100.0", "0.0"]
    assert sample[4:9] == ["com.example.app", "42", "", "", ""]
    if len(packages) > 1:
        assert sample[9:] == ["com.example.other", "43", "", "", "", ""]
    assert commands == ["cat /proc/net/dev", "cat /proc/net/dev"]
    metrics = load_result_metrics(str(tmp_path))
    assert metrics["traffic_total"].values == [(0.0, 0.0), (1.0, 100.0)]
    assert metrics["traffic_rx"].values == [(0.0, 0.0), (1.0, 100.0)]
    assert metrics["traffic_tx"].values == [(0.0, 0.0), (1.0, 0.0)]


def test_legacy_traffic_csv_preserves_uid_scoped_increments(monkeypatch, tmp_path):
    clock = [0.0]
    monkeypatch.setattr(trafficstats, "time", SimpleNamespace(time=lambda: clock[0]))

    def query(command):
        if command == "dumpsys package 'com.example.app'":
            return "userId=10123\n"
        assert command == "cat /proc/net/xt_qtaguid/stats"
        received = 1024 + int(clock[0]) * 102400
        return (
            f"2 wlan0 0x0 10123 0 {received} 1 2048 1\n"
            "3 wlan0 0x0 101234 0 999999 1 999999 1\n"
        )

    collector = TrafficCollecor(SimpleNamespace(adb=SimpleNamespace(
        get_sdk_version=lambda: 28, run_shell_cmd=query,
    )), ["com.example.app"], interval=1, timeout=2)
    collector._stop_event.wait = lambda seconds: clock.__setitem__(0, clock[0] + seconds)
    RuntimeData.begin_run()
    RuntimeData.package_save_path = str(tmp_path)
    try:
        collector._collect_traffic_thread("unused-start")
    finally:
        RuntimeData.end_run()

    with (tmp_path / "traffics_uid.csv").open(encoding="utf-8", newline="") as stream:
        baseline, sample = list(csv.DictReader(stream))
    assert baseline["uid_total(KB)"] == "0.0"
    assert sample["uid"] == "10123"
    assert sample["uid_total(KB)"] == sample["rx(KB)"] == "100.0"
    assert sample["tx(KB)"] == "0.0"


def _legacy_traffic_rows(monkeypatch, tmp_path, snapshots, uid_reply="userId=10123"):
    clock = [0.0]
    monkeypatch.setattr(trafficstats, "time", SimpleNamespace(time=lambda: clock[0]))
    commands = []

    def query(command):
        commands.append(command)
        if command == "dumpsys package 'com.example.app'":
            return uid_reply
        assert command == "cat /proc/net/xt_qtaguid/stats"
        return snapshots[int(clock[0])]

    collector = TrafficCollecor(SimpleNamespace(adb=SimpleNamespace(
        get_sdk_version=lambda: 28, run_shell_cmd=query,
    )), ["com.example.app"], interval=1, timeout=len(snapshots))
    collector._stop_event.wait = lambda seconds: clock.__setitem__(0, clock[0] + seconds)
    RuntimeData.begin_run()
    RuntimeData.package_save_path = str(tmp_path)
    try:
        collector._collect_traffic_thread("unused")
    finally:
        RuntimeData.end_run()

    with (tmp_path / "traffics_uid.csv").open(encoding="utf-8", newline="") as stream:
        header, *rows = csv.reader(stream)
    assert header == [
        "datetime", "packagename", "uid", "uid_total(KB)", "uid_total_packets", "rx(KB)",
        "rx_packets", "tx(KB)", "tx_packets", "fg(KB)", "bg(KB)", "lo(KB)",
    ]
    return rows, commands


@pytest.mark.parametrize("reply", [
    "", "Unable to find package: com.example.app", "userId=10123bad",
    "userId=10123\nuserId=10124", "Unable to find package: com.example.app\nuserId=10123",
    "adb: Permission denied\nuserId=10123",
    "userId=10123\ncmd: Unable to find package: com.example.app",
    "Packages:\n  Package [com.example.app.extra] (a):\n    userId=10123",
    "Hidden system packages:\n  Package [com.example.app] (a):\n    userId=10123",
    "Package [com.example.app] (a):\n    User 10:\n      userId=10123",
])
def test_legacy_traffic_without_unique_uid_does_not_read_or_publish_counters(
    monkeypatch, tmp_path, reply,
):
    rows, commands = _legacy_traffic_rows(
        monkeypatch, tmp_path, ["2 wlan0 0x0 10123 0 1024 1 2048 1"], reply,
    )
    assert rows == []
    assert commands == ["dumpsys package 'com.example.app'"]


@pytest.mark.parametrize("unavailable", [
    "", "cat: /proc/net/xt_qtaguid/stats: Permission denied",
    "idx iface acct_tag_hex uid_tag_int cnt_set rx_bytes rx_packets tx_bytes tx_packets",
    "2 wlan0 0x0 101234 0 1024 0 2048 0", "2 wlan0 0x123 10123 0 1024 0 2048 0",
    "2 wlan0 0x0 10123 0 1024 0 2048", "2 wlan0 0x0 10123 0 -1 1 10 1",
    "2 wlan0 0x0 10123 0 x 1 10 1", "2 wlan0 0x0 10123 2 1024 0 2048 0",
    "2 wlan0 0x0 10123 0 1024 1 0 0\n3 lo 0x0 10123 0 123 1",
    "2 wlan0 0x0 10123 0 1024 1 0 0\nPermission denied",
    f"2 wlan0 0x0 10123 0 {1 << 128} 1 0 0",
], ids=["empty", "denied", "header", "other-uid", "tagged", "short", "negative",
        "non-numeric", "unknown-set", "partial", "diagnostic", "overflow"])
def test_legacy_traffic_only_first_complete_uid_sample_establishes_baseline(
    monkeypatch, tmp_path, unavailable,
):
    rows, commands = _legacy_traffic_rows(monkeypatch, tmp_path, [
        unavailable,
        "2 wlan0 0x0 10123 0 102400 8 2048 2",
        "2 wlan0 0x0 10123 0 103424 9 2048 2\n3 lo 0x0 10123 1 1024 1 2048 1",
    ])
    assert [row[1:] for row in rows] == [
        ["com.example.app", "10123", "0.0", "0", "0.0", "0", "0.0", "0", "0.0", "0.0", "0.0"],
        ["com.example.app", "10123", "4.0", "3", "2.0", "2", "2.0", "1", "3.0", "1.0", "3.0"],
    ]
    assert commands[0] == "dumpsys package 'com.example.app'"
    assert commands[1:] == ["cat /proc/net/xt_qtaguid/stats"] * 3


def test_duplicate_uid_index_skips_only_bad_tick_and_preserves_baseline(monkeypatch, tmp_path):
    first = "2 wlan0 0x0 10123 0 1024 1 2048 1"
    rows, _ = _legacy_traffic_rows(monkeypatch, tmp_path, [
        first, first + "\n" + first, first,
        first + "\r3 rmnet0 0x0 10123 1 1024 0 0 0",
        first + "\n2 rmnet0 0x0 10124 1 1024 0 0 0\n2 wlan0 0x1 10123 1 512 0 0 0",
    ])
    assert [float(row[3]) for row in rows] == [0, 0, 1, 0]


def test_legacy_traffic_real_zero_gap_and_decrease_keep_initial_field_baselines(
    monkeypatch, tmp_path,
):
    # 接口消失、短时缺样或部分计数下降均不能推断 UID 已重新开始计数。
    rows, _ = _legacy_traffic_rows(monkeypatch, tmp_path, [
        "2 wlan0 0x0 10123 0 102400 8 0 0\n3 lo 0x0 10123 1 0 0 0 0",
        "2 wlan0 0x0 10123 0 133120 12 1024 1",
        "Permission denied",
        "2 wlan0 0x0 10123 0 1024 1 2048 2",
        "2 wlan0 0x0 10123 0 2048 2 3072 3",
        "2 wlan0 0x0 10123 0 0 0 0 0",
        "2 wlan0 0x0 10123 0 4096 1 0 0",
    ])
    assert [(row[3], row[5], row[7]) for row in rows] == [
        ("0.0", "0.0", "0.0"), ("31.0", "30.0", "1.0"), ("0.0", "0.0", "2.0"),
        ("0.0", "0.0", "3.0"), ("0.0", "0.0", "0.0"), ("0.0", "0.0", "0.0"),
    ]


@pytest.mark.parametrize("counter", ["+10", "1_000", "１０", str(1 << 64)])
def test_device_traffic_rejects_invalid_unsigned_counters(counter):
    assert not trafficstats.NetDevInfo(f"wlan0: {counter} 0 0 0 0 0 0 0 1").available
    assert not trafficstats.NetDevInfo(f"rmnet_data0: 0 0 0 0 0 0 0 0 {counter}").available


@pytest.mark.parametrize("snapshots, expected", [
    ([{"wlan0": (1, 0)}, "wlan0: 8192 0 0 0 0 0 0 0 0\ncat: /proc/net/dev: Permission denied",
      {"wlan0": (15, 0)}, {"wlan0": (16, 0)}],
     [(0, 0, 0), (0, 0, 0), (1, 1, 0)]),
    (["wlan0: 0 0 0 0 0 0 0 0 0\rrmnet0: 0 0 0 0 0 0 0 0 0",
      "wlan0: 1024 0 0 0 0 0 0 0 0\rrmnet0: 1024 0 0 0 0 0 0 0 0"],
     [(0, 0, 0), (2, 2, 0)]),
    *[([{"wlan0": (100, 0)}, {"wlan0": (a, 0), " wlan0": (b, 0)},
        {"wlan0": (110, 0)}, {"wlan0": (111, 0)}],
       [(0, 0, 0), (0, 0, 0), (1, 1, 0)]) for a, b in [(101, 108), (108, 101)]],
    ([{"wlan0": (1000, 500)}, {"wlan0": (10, 5)}, {"wlan0": (20, 10)}],
     [(0, 0, 0), (0, 0, 0), (15, 10, 5)]),
    ([{"wlan0": (100, 0), "rmnet_data0": (900, 0)}, {"wlan0": (110, 0)},
      {"wlan0": (120, 0), "rmnet_data0": (910, 0)},
      {"wlan0": (130, 0), "rmnet_data0": (920, 0)}],
     [(0, 0, 0), (10, 10, 0), (20, 20, 0), (40, 40, 0)]),
    ([{"wlan0": (100, 0)}, {"wlan0": (110, 0), "rmnet_data0": (900, 0)},
      {"wlan0": (120, 0), "rmnet_data0": (910, 0)}],
     [(0, 0, 0), (10, 10, 0), (30, 30, 0)]),
    ([{"wlan0": (100, 50)}, {"wlan0": (110, 60)}, {},
      {"wlan0": (1000, 500)}, {"wlan0": (1010, 510)}],
     [(0, 0, 0), (20, 10, 10), (20, 10, 10), (40, 20, 20)]),
    ([{"wlan0": (100, 50)}, {"wlan0": (110, 60)}, {"wlan0": (120, 5)},
      {"wlan0": (130, 10)}],
     [(0, 0, 0), (20, 10, 10), (20, 10, 10), (35, 20, 15)]),
], ids=["mixed-failure", "cr", "duplicate", "duplicate-reversed",
        "counter-reset", "removed-and-returned",
        "interface-added", "missing-sample",
        "one-counter-reset"])
def test_device_traffic_accumulates_only_continuous_interface_epochs(
    monkeypatch, tmp_path, snapshots, expected,
):
    clock = [0.0]
    monkeypatch.setattr(trafficstats, "time", SimpleNamespace(time=lambda: clock[0]))

    def query(command):
        assert command == "cat /proc/net/dev"
        counters = snapshots[int(clock[0])]
        if isinstance(counters, str):
            return counters
        return "".join(
            f"{name}: {rx * 1024} 0 0 0 0 0 0 0 {tx * 1024} 0 0 0 0 0 0 0\n"
            for name, (rx, tx) in counters.items()
        )

    collector = TrafficCollecor(SimpleNamespace(adb=SimpleNamespace(
        get_sdk_version=lambda: 34, run_shell_cmd=query, get_pid_from_pck=lambda package: 42,
    )), ["com.example.app"], interval=1, timeout=len(snapshots))
    collector._stop_event.wait = lambda seconds: clock.__setitem__(0, clock[0] + seconds)
    RuntimeData.begin_run()
    RuntimeData.package_save_path = str(tmp_path)
    try:
        collector._collect_traffic_thread("unused")
    finally:
        RuntimeData.end_run()

    with (tmp_path / "traffic.csv").open() as stream:
        rows = list(csv.DictReader(stream))
    assert [tuple(float(row[key]) for key in (
        "device_total(KB)", "device_receive(KB)", "device_transport(KB)",
    )) for row in rows] == expected
    assert all(row["pid_total(KB)"] == "" for row in rows)
    metrics = load_result_metrics(str(tmp_path))
    assert [value for _when, value in metrics["traffic_total"].values] == [
        total for total, _rx, _tx in expected
    ]
