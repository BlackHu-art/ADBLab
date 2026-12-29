"""覆盖 MobilePerf 首次清理和异常采样路径的节拍与归属。"""

import csv
import queue
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core.adb_transport import ExecutionResult
from mobileperf.android import startup as startup_module
from mobileperf.android.fps import SurfaceStatsCollector
from mobileperf.android.globaldata import RuntimeData
from mobileperf.android.heap_ownership import HeapOwnership
from mobileperf.android.meminfos import MemInfoPackageCollector
from mobileperf.android.startup import StartUp
from mobileperf.android.tools.androiddevice import ADB
from mobileperf.android.trafficstats import TrafficCollecor


@pytest.fixture
def runtime(tmp_path):
    RuntimeData.begin_run()
    RuntimeData.package_save_path = str(tmp_path)
    yield
    RuntimeData.end_run()


def test_first_startup_cleans_only_owned_heap_after_result_directory_exists(monkeypatch, tmp_path):
    RuntimeData.begin_run()
    try:
        old_dir = tmp_path / "com.example.app" / "test-start"
        previous = HeapOwnership(str(old_dir), "test-device")
        previous.mark_pulled(previous.reserve("com.example.app"))
        old_rows = previous.entries()
        old_rows[0]["created"] = 0
        previous._write(old_rows)
        expected = []
        RuntimeData.package_save_path = None
        RuntimeData.top_dir = str(tmp_path)

        adb = ADB.__new__(ADB)
        adb._device_id = "test-device"
        adb._execution = None
        adb._owned_heap_command = Mock(return_value=ExecutionResult(kind="completed", returncode=0))
        adb.is_connected = Mock(return_value=True)
        adb.is_app_installed = Mock(return_value=True)
        monkeypatch.setattr(
            startup_module.TimeUtils, "getCurrentTimeUnderline", lambda: "test-start",
        )
        for name in ("CpuMonitor", "MemMonitor", "TrafficMonitor", "FPSMonitor",
                     "FdMonitor", "ThreadNumMonitor"):
            monkeypatch.setattr(startup_module, name, Mock(return_value=SimpleNamespace(
                start=Mock(), stop=Mock(),
            )))
        startup = StartUp.__new__(StartUp)
        startup.serialnum = "test-device"
        startup.packages = ["com.example.app"]
        startup.frequency = 1
        startup.timeout = 10
        startup.config_dic = {"monkey": "false", "main_activity": "", "activity_list": "",
                              "save_path": str(tmp_path)}
        startup.exceptionlog_list = []
        startup.monitors = []
        startup.logcat_monitor = None
        startup._adb_execution = None
        startup.device = SimpleNamespace(adb=adb)
        clear_heapdump = startup.clear_heapdump

        def seed_owned_manifest():
            # 每次采集独占目录。只为本次清理注入已拉取条目，保留相邻历史目录。
            directory = Path(RuntimeData.package_save_path)
            assert directory.is_dir() and directory != old_dir
            owned = HeapOwnership(str(directory), "test-device")
            remote = owned.reserve("com.example.app")
            owned.mark_pulled(remote)
            rows = owned.entries()
            rows[0]["created"] = 0
            owned._write(rows)
            expected.append((owned, remote))
            clear_heapdump()

        startup.clear_heapdump = seed_owned_manifest
        startup.save_device_info = lambda: RuntimeData.exit_event.set()
        startup.stop = Mock()
        startup._run_collection(time_out=10)

        (owned, remote), = expected
        adb._owned_heap_command.assert_called_once_with(["shell", f"rm -f -- '{remote}'"], 10)
        assert owned.entries() == []
        assert previous.entries() == old_rows
    finally:
        RuntimeData.end_run()


def test_late_top_never_rotates_the_next_runs_raw_file(runtime, tmp_path):
    from mobileperf.android.cpu_top import CpuCollector

    adb = Mock()
    adb.get_sdk_version.return_value = 34
    adb.run_shell_cmd.return_value = ""
    collector = CpuCollector(SimpleNamespace(adb=adb), ["com.example.app"])
    next_dir = tmp_path / "next"
    next_dir.mkdir()

    def late_output(*_args, **_options):
        RuntimeData.end_run()
        RuntimeData.begin_run()
        RuntimeData.package_save_path = str(next_dir)
        return "400%cpu 10%user 0%nice 20%sys 370%idle\nPID USER CPU% NAME\n123 shell 1 app\n"

    adb.run_shell_cmd.side_effect = late_output
    collector._top_cpuinfo()
    assert "400%cpu" in (tmp_path / "top.txt").read_text()
    assert not (next_dir / "top.txt").exists()


def test_activity_during_stop_stays_in_csv_without_relaunch(monkeypatch, runtime, tmp_path):
    from mobileperf.android import devicemonitor

    adb = Mock()
    monkeypatch.setattr(devicemonitor, "AndroidDevice", lambda _: SimpleNamespace(adb=adb))
    monitor = devicemonitor.DeviceMonitor(
        "test-device", "com.example.app", main_activity=[".Main"], activity_list=["allowed"],
    )

    def query():
        monitor.stop_event.set()
        return "com.example.other/.Main"

    adb.get_current_activity.side_effect = query
    monitor._activity_monitor_thread()
    adb.start_activity.assert_not_called()
    assert "com.example.other/.Main" in (tmp_path / "current_activity.csv").read_text()


@pytest.mark.parametrize("reverse", [False, True])
def test_process_status_rejects_ambiguous_pid_without_breaking_multi_pid_queries(reverse):
    from mobileperf.android.process_status import ProcessStatusSampler

    adb = ADB.__new__(ADB)
    adb._sdk_version = 34
    rows = ["u0_a1 41 1 0 0 0 0 S app", "u10_a1 42 1 0 0 0 0 S app"]
    if reverse:
        rows.reverse()
    adb.run_shell_cmd = Mock(return_value=(
        "USER PID PPID VSZ RSS WCHAN ADDR S NAME\n" + "\n".join(rows)
        + "\nu0_a1 43 1 0 0 0 0 S app:worker\n"
    ))
    assert ProcessStatusSampler(adb, "app", 1).read() is None
    assert [call.args for call in adb.run_shell_cmd.call_args_list] == [("ps -A",)]
    assert adb.get_pid_from_pck("app:worker") == 43
    assert sorted(adb.get_process_pids("app")) == [41, 42]
    assert len(adb.get_pckinfo_from_ps("app")) == 2


@pytest.mark.parametrize("outcome", ["ok", "empty", "failed", "cancelled"])
def test_traffic_uses_one_ps_per_snapshot_and_keeps_device_deltas(runtime, outcome):
    adb = ADB.__new__(ADB)
    adb._sdk_version = 34
    target = ["app", "app:worker", "app:missing"]
    collector = TrafficCollecor(SimpleNamespace(adb=adb), target, traffic_queue=queue.Queue())
    commands = []
    samples = 0

    def query(command, **options):
        nonlocal samples
        commands.append(command)
        if command == "cat /proc/net/dev":
            samples += 1
            return f"wlan0: {samples * 1024} 0 0 0 0 0 0 0 2048\n"
        if samples == 2:
            if outcome == "cancelled":
                collector.stop()
            if outcome == "failed":
                raise RuntimeError("ps unavailable")
            if outcome == "empty":
                return ""
        return (
            "USER PID PPID VSZ RSS WCHAN ADDR S NAME\n"
            "u0_a1 41 1 0 0 0 0 S app\nu10_a1 42 1 0 0 0 0 S app\n"
            f"u0_a1 {50 + samples} 1 0 0 0 0 S app:worker\n"
        )

    adb.run_shell_cmd = query
    collector._wait_for_next_sample = lambda *_: collector.stop() if samples >= 2 else None
    collector.get_traffic_with_dev()
    assert commands == ["cat /proc/net/dev", "ps -A"] * 2
    first, second = collector.traffic_queue.queue
    assert first[1:4] == [0, 0, 0] and second[1:4] == [1, 1, 0]
    for row, pid in [(first, 51), (second, 52 if outcome == "ok" else "")]:
        assert row[4:] == [
            "app", "", "", "", "", "app:worker", pid, "", "", "", "app:missing", "", "", "", "", "",
        ]


def test_stopped_traffic_keeps_measured_bytes_but_skips_remaining_pids(runtime):
    adb = Mock()
    adb.get_sdk_version.return_value = 34
    adb.run_shell_cmd.return_value = "wlan0: 50 0 0 0 0 0 0 0 50 0 0 0 0 0 0 0\n"
    packages = ["com.example.app", "com.example.other"]
    collector = TrafficCollecor(SimpleNamespace(adb=adb), packages, traffic_queue=queue.Queue())

    def first_pid(_package):
        collector.stop()
        return 42

    adb.get_pid_from_pck.side_effect = first_pid
    collector.get_traffic_with_dev()
    adb.get_pid_from_pck.assert_called_once_with(packages[0])
    row, = collector.traffic_queue.queue
    assert row[4:] == [packages[0], 42, "", "", "", packages[1], "", "", "", "", ""]


def test_legacy_fps_waits_each_cycle_and_limits_backlog():
    collector = SurfaceStatsCollector(SimpleNamespace(adb=Mock()), 1, "com.example.app", None, 166,
                                      use_legacy=True)
    samples = []
    waits = []

    def sample():
        samples.append(True)
        return {"page_flip_count": len(samples)}

    collector._get_surface_stats_legacy = sample
    collector.stop_event = SimpleNamespace(
        is_set=lambda: len(samples) >= 5,
        wait=lambda seconds: waits.append(seconds),
    )
    collector._collector_thread()
    assert len(waits) == 5
    assert all(0 < seconds <= 1 for seconds in waits)
    assert collector.data_queue.maxsize > 0
    assert collector.data_queue.qsize() <= collector.data_queue.maxsize
    assert collector.data_queue.get_nowait() == "Stop"


def test_traffic_missing_pid_keeps_package_columns_across_process_restart(monkeypatch, runtime):
    from mobileperf.android import trafficstats

    clock = [0.0]
    waits = []
    monkeypatch.setattr(trafficstats, "time", SimpleNamespace(time=lambda: clock[0]))
    pids = [None, 42, 42, 77, 77]
    lookup_count = [0]

    def pid(package):
        assert package == "com.example.app"
        index = lookup_count[0]
        lookup_count[0] += 1
        if index >= len(pids):
            collector._stop_event.set()
            return None
        return pids[index]

    collector = TrafficCollecor(SimpleNamespace(adb=SimpleNamespace(
        get_sdk_version=lambda: 34, get_pid_from_pck=pid,
    )), ["com.example.app"], interval=1, timeout=5, traffic_queue=queue.Queue())
    collector._cat_traffic_device_dev = lambda: trafficstats.NetDevInfo(
        "wlan0: 50 0 0 0 0 0 0 0 50 0 0 0 0 0 0 0\n",
    )
    original_wait = collector._stop_event.wait

    def wait(seconds):
        waits.append(seconds)
        clock[0] += seconds
        return original_wait(0)

    collector._stop_event.wait = wait
    collector.get_traffic_with_dev()
    rows = list(collector.traffic_queue.queue)
    assert len(waits) >= 5
    assert len(rows) == 5
    assert all(len(row) == 9 for row in rows)
    assert [row[5] for row in rows] == ["", 42, 42, 77, 77]
    assert all(row[6:] == ["", "", ""] for row in rows)


def test_traffic_missing_first_package_keeps_sampling_and_columns(monkeypatch, runtime):
    from mobileperf.android import trafficstats

    clock = [0.0]
    waits = []
    monkeypatch.setattr(trafficstats, "time", SimpleNamespace(time=lambda: clock[0]))
    lookups = [0]

    def pid(package):
        lookups[0] += 1
        if lookups[0] > 12:
            collector._stop_event.set()
        return None if package == "com.example.first" else 42

    collector = TrafficCollecor(SimpleNamespace(adb=SimpleNamespace(
        get_sdk_version=lambda: 34, get_pid_from_pck=pid,
    )), ["com.example.first", "com.example.second"], interval=1, timeout=3,
        traffic_queue=queue.Queue())
    collector._cat_traffic_device_dev = lambda: trafficstats.NetDevInfo(
        "wlan0: 50 0 0 0 0 0 0 0 50 0 0 0 0 0 0 0\n",
    )
    original_wait = collector._stop_event.wait

    def wait(seconds):
        waits.append(seconds)
        clock[0] += seconds
        return original_wait(0)

    collector._stop_event.wait = wait
    collector.get_traffic_with_dev()
    rows = list(collector.traffic_queue.queue)
    assert len(waits) == 3
    assert len(rows) == 3
    assert all(len(row) == 15 for row in rows)
    assert all(row[5:9] == ["", "", "", ""] for row in rows)
    assert all(row[9:] == ["com.example.second", 42, "", "", "", ""] for row in rows)


def test_traffic_collector_restarts_with_new_device_baseline(monkeypatch, runtime):
    from mobileperf.android import trafficstats

    clock = [0.0]
    monkeypatch.setattr(trafficstats, "time", SimpleNamespace(time=lambda: clock[0]))
    collector = TrafficCollecor(SimpleNamespace(adb=SimpleNamespace(
        get_sdk_version=lambda: 34,
        get_pid_from_pck=lambda _package: 42,
    )), ["com.example.app"], interval=1, timeout=2, traffic_queue=queue.Queue())
    collector._cat_traffic_device_dev = lambda: trafficstats.NetDevInfo(
        f"wlan0: {int(clock[0] * 500)} 0 0 0 0 0 0 0 {int(clock[0] * 500)} 0 0 0 0 0 0 0\n",
    )
    original_wait = collector._stop_event.wait

    def wait(seconds):
        clock[0] += seconds
        return original_wait(0)

    collector._stop_event.wait = wait
    collector.get_traffic_with_dev()
    collector.get_traffic_with_dev()
    rows = list(collector.traffic_queue.queue)
    assert len(rows) == 4
    assert [row[1] for row in rows] == [0.0, 0.98, 0.0, 0.98]


@pytest.mark.parametrize("failure", [RuntimeError("device offline"), ValueError("bad sample")])
def test_traffic_repeated_failure_waits_and_remains_cancellable(monkeypatch, runtime, failure):
    from mobileperf.android import trafficstats

    clock = [0.0]
    waits = []
    monkeypatch.setattr(trafficstats, "time", SimpleNamespace(time=lambda: clock[0]))
    collector = TrafficCollecor(SimpleNamespace(adb=SimpleNamespace(
        get_sdk_version=lambda: 34,
    )), ["com.example.app"], interval=1, timeout=10)
    sample = Mock(side_effect=failure)
    collector._cat_traffic_device_dev = sample
    original_wait = collector._stop_event.wait

    def wait(seconds):
        waits.append(seconds)
        clock[0] += seconds
        if len(waits) == 3:
            collector._stop_event.set()
        return original_wait(0)

    collector._stop_event.wait = wait
    collector.get_traffic_with_dev()
    assert sample.call_count == 3
    assert waits == [1, 1, 1]


def test_invalid_system_meminfo_waits_and_dumps_heap_once(monkeypatch, runtime, tmp_path):
    from mobileperf.android import meminfos

    clock = [0.0]
    waits = []
    monkeypatch.setattr(meminfos, "time", SimpleNamespace(time=lambda: clock[0]))
    RuntimeData.config_dic = {"dumpheap_freq": 3600, "pid_change_focus_package": []}
    adb = SimpleNamespace(run_shell_cmd=Mock(), cleanup_owned_heapdumps=Mock(), dumpheap=Mock())
    collector = MemInfoPackageCollector(SimpleNamespace(adb=adb), ["com.example.app"],
                                        interval=1, timeout=10)
    collector._dumpsys_process_meminfo = lambda _package: SimpleNamespace(
        totalPSS=1, pid=42, javaHeap=1, nativeHeap=1, system=1,
    )
    results = [None, None, SimpleNamespace(
        package_pid_pss_list=[{"package": "com.example.app", "pid": 42, "pss": 1}],
        totalmem=4096, freemem=1024, total_pss=1,
    )]
    reads = [0]

    def system_snapshot():
        reads[0] += 1
        if reads[0] > 8:
            collector._stop_event.set()
            return None
        return results.pop(0) if results else None

    collector._dumpsys_meminfo = system_snapshot
    original_wait = collector._stop_event.wait

    def wait(seconds):
        waits.append(seconds)
        clock[0] += seconds
        if len(waits) == 3:
            collector._stop_event.set()
        return original_wait(0)

    collector._stop_event.wait = wait
    collector._collect_memory_thread("2026_09_26_00_00_00")
    assert len(waits) == 3
    adb.dumpheap.assert_called_once_with("com.example.app", RuntimeData.package_save_path)
    with (tmp_path / "meminfo.csv").open(encoding="utf-8", newline="") as stream:
        header, sample = csv.reader(stream)
    assert len(header) == len(sample) == 6 and header[-1] == "pid_pss(MB)"
    assert sample[2:] == ["1024", "com.example.app", "42", "1"]


@pytest.mark.parametrize("stop_at", ["process", "cleanup", "dump", "system"])
def test_memory_stop_keeps_inflight_sample_in_its_run_without_more_device_work(
    runtime, tmp_path, stop_at,
):
    packages = ["com.example.app", "com.example.app:worker"]
    RuntimeData.config_dic = {"dumpheap_freq": 3600, "pid_change_focus_package": []}
    next_dir = tmp_path / "next"
    next_dir.mkdir()
    calls = []

    def observe(action):
        calls.append(action)
        if action == stop_at and calls.count(action) == 1:
            collector.stop()
            if action in ("process", "system"):
                RuntimeData.end_run()
                RuntimeData.begin_run()
                RuntimeData.package_save_path = str(next_dir)
                RuntimeData.config_dic = {"dumpheap_freq": 3600, "pid_change_focus_package": []}

    def query(command):
        if command.startswith("mkdir "):
            return ""
        if command == "dumpsys meminfo":
            observe("system")
            return "Total RAM: 4096\n Free RAM: 1024\n 2048K: com.example.app (pid 42)"
        observe("process")
        return "** MEMINFO in pid 42 [com.example.app] **\nTOTAL 2048\n"

    adb = SimpleNamespace(
        run_shell_cmd=query, cleanup_owned_heapdumps=lambda *_: observe("cleanup"),
        dumpheap=lambda *_: observe("dump"),
    )
    collector = MemInfoPackageCollector(SimpleNamespace(adb=adb), packages, interval=1, timeout=1)
    collector._collect_memory_thread("2026_09_26_00_00_00")

    order = ["process", "process", "cleanup", "dump", "dump", "system"]
    assert calls == order[:order.index(stop_at) + 1]
    assert not list(next_dir.iterdir())
    with (tmp_path / "pss_com.example.app.csv").open(encoding="utf-8") as stream:
        assert [float(row["pss"]) for row in csv.DictReader(stream)] == [2.0]
    if stop_at == "system":
        with (tmp_path / "meminfo.csv").open(encoding="utf-8") as stream:
            assert [float(row["total_ram(MB)"]) for row in csv.DictReader(stream)] == [4.0]
