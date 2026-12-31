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


@pytest.mark.parametrize("kind", ["cpu", "traffic"])
def test_collector_cannot_reassign_a_running_sample_during_stop(runtime, kind):
    from mobileperf.android.cpu_top import CpuCollector

    device = SimpleNamespace(adb=Mock())
    device.adb.get_sdk_version.return_value = 28
    factory, slot = (
        (CpuCollector, "collect_package_cpu_thread") if kind == "cpu"
        else (TrafficCollecor, "collect_traffic_thread")
    )
    collector = factory(device, ["com.example.app"])
    worker = Mock()
    worker.is_alive.return_value = True
    setattr(collector, slot, worker)
    collector.stop()
    with pytest.raises(RuntimeError, match="尚未退出"):
        collector.start("unused")
    assert getattr(collector, slot) is worker
    assert collector._stop_event.is_set()
    device.adb.run_shell_cmd.assert_not_called()


def test_cpu_first_top_is_the_first_saved_sample_and_each_run_starts_in_batch_mode(
    monkeypatch, runtime, tmp_path,
):
    from mobileperf.android import cpu_top

    adb = Mock()
    adb.get_sdk_version.return_value = 28
    adb.run_shell_cmd.return_value = ""
    collector = cpu_top.CpuCollector(SimpleNamespace(adb=adb), ["com.example.app"], interval=5)
    adb.run_shell_cmd.assert_not_called()
    collector._stop_event.wait = lambda _delay: collector._stop_event.set()
    responses = iter([
        'Invalid argument "-b"',
        "PID USER CPU% NAME\n123 shell 7 com.example.app\n",
        "PID USER CPU% NAME\n456 shell 3 com.example.app\n",
    ])
    cancellations = []

    def respond(command, *, timeout, cancelled):
        if len(adb.run_shell_cmd.call_args_list) == 3:
            previous = adb.run_shell_cmd.call_args_list[0].kwargs["cancelled"]
            cancellations.append((previous(), cancelled()))
        return next(responses)

    adb.run_shell_cmd.side_effect = respond
    for index, (pid, cpu) in enumerate([("123", "7"), ("456", "3")]):
        directory = tmp_path / str(index)
        directory.mkdir()
        RuntimeData.begin_run()
        RuntimeData.package_save_path = str(directory)
        timestamp = f"2026-12-30 12-00-0{index}"
        monkeypatch.setattr(cpu_top.TimeUtils, "getCurrentTime", lambda stamp=timestamp: stamp)
        collector.start("unused")
        try:
            worker = collector.collect_package_cpu_thread
            worker.join(timeout=2)
            assert not worker.is_alive()
        finally:
            collector.stop()
        with (directory / "cpuinfo.csv").open() as stream:
            row, = csv.DictReader(stream)
        assert (row["datetime"], row["pid"], row["pid_cpu%"]) == (timestamp, pid, cpu)
        raw = (directory / "top.txt").read_text()
        assert raw.count("top info:") == 1 and f"{pid} shell {cpu} com.example.app" in raw
        assert "Invalid argument" not in raw
    assert [call.args[0] for call in adb.run_shell_cmd.call_args_list] == [
        "top -b -n 1 -d 5", "top -n 1 -d 5", "top -b -n 1 -d 5",
    ]
    assert cancellations == [(True, False)]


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


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("uid", ["u0_a1", "u10_a1"])
def test_conflicting_unselected_name_prevents_status_and_traffic_reads(runtime, reverse, uid):
    """在投影到目标名称之前识别冲突，不能让非目标行消失后只剩一个假候选。"""
    from mobileperf.android.process_status import ProcessStatusSampler

    adb = ADB.__new__(ADB)
    adb._sdk_version = 34
    lines = ["u0_a1 41 app", f"{uid} 41 other", "u0_a1 43 app:worker", "u0_a1 43 app:worker"]
    if reverse:
        lines.reverse()
    adb.run_shell_cmd = Mock(return_value="USER PID ARGS\n" + "\n".join(lines))
    assert ProcessStatusSampler(adb, "app", 1).read() is None
    assert [c.args for c in adb.run_shell_cmd.call_args_list] == [("ps -A",)]
    collector = TrafficCollecor(SimpleNamespace(adb=adb), ["app", "app:worker"])
    assert collector._snapshot_pids(float("inf")) == {"app:worker": 43}
    assert [c.args for c in adb.run_shell_cmd.call_args_list] == [("ps -A",)] * 2
    assert adb.get_process_pids("app") == [41]
    assert adb.get_process_pids("app:worker") == [43, 43]
    assert adb.get_pckinfo_from_ps("app") == [
        {"uid": "u0_a1", "pid": 41, "ppid": 0, "status": "", "proc_name": "app"},
    ]
    adb.run_shell_cmd.return_value += "\nu0_a1 44 app"
    assert adb.get_pid_from_pck("app") is None
    adb.run_shell_cmd.return_value = "USER PID ARGS\nu0_a1 41 app\n"
    assert adb.get_pid_from_pck("app") == 41


def test_process_snapshot_without_projection_keeps_the_full_table():
    """未限定名称时保留冲突两侧，交由完整快照的消费端判断。"""
    adb = ADB.__new__(ADB)
    adb._sdk_version = 34
    adb.run_shell_cmd = Mock(return_value="USER PID ARGS\nu0_a1 41 app\nu0_a1 41 other")
    rows = adb.list_process(_conflicts=set())
    assert [(r["pid"], r["proc_name"]) for r in rows] == [(41, "app"), (41, "other")]
    adb.run_shell_cmd.assert_called_once_with("ps -A")


def test_traffic_retains_identity_conflicts_from_full_table_adapters(runtime):
    class Adapter:
        def get_sdk_version(self):
            return 34

        def list_process(self, *, timeout, cancelled):
            return [
                {"pid": 41, "uid": "user", "proc_name": "other"},
                {"pid": 41, "uid": "user", "proc_name": "app"},
                {"pid": 42, "uid": "user", "proc_name": "app:ok"},
            ]

    collector = TrafficCollecor(SimpleNamespace(adb=Adapter()), ["app", "app:ok"])
    assert collector._snapshot_pids(float("inf")) == {"app:ok": 42}


def test_traffic_limits_one_ps_to_requested_names_before_resolving_profiles(monkeypatch, runtime):
    from mobileperf.android import trafficstats

    monkeypatch.setattr(trafficstats, "time", SimpleNamespace(time=lambda: 2.0))
    adb = ADB.__new__(ADB)
    adb._sdk_version = 34
    adb.run_shell_cmd = Mock(return_value=(
        "USER PID PPID VSZ RSS WCHAN ADDR S NAME\n"
        "u0_a1 41 1 0 0 0 0 S app\nu10_a1 42 1 0 0 0 0 S app\n"
        "u0_a1 43 1 0 0 0 0 S app:worker\nu0_a1 44 1 0 0 0 0 S app:worker2\n"
    ))
    candidates = []
    read = adb.list_process

    def observe(**options):
        rows = read(**options)
        candidates.append((options.get("names"), [row["pid"] for row in rows]))
        return rows

    adb.list_process = observe
    packages = ("app", "app:worker")
    collector = TrafficCollecor(SimpleNamespace(adb=adb), packages)
    assert collector._snapshot_pids(5.0) == {"app:worker": 43}
    assert candidates == [(list(packages), [41, 42, 43])]
    adb.run_shell_cmd.assert_called_once_with("ps -A", timeout=3, cancelled=collector._cancelled)


def test_traffic_retains_adapters_without_process_name_filter(runtime):
    class Adapter:
        def get_sdk_version(self):
            return 34

        def list_process(self, *, timeout, cancelled):
            assert 0 < timeout <= 10 and not cancelled()
            return [{"pid": 42, "uid": "u0_a1", "proc_name": "app"}]

    collector = TrafficCollecor(SimpleNamespace(adb=Adapter()), ["app"])
    assert collector._snapshot_pids(float("inf")) == {"app": 42}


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
    collector.device.adb.run_shell_cmd = lambda _command: (
        "wlan0: 50 0 0 0 0 0 0 0 50 0 0 0 0 0 0 0\n"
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
    collector.device.adb.run_shell_cmd = lambda _command: (
        "wlan0: 50 0 0 0 0 0 0 0 50 0 0 0 0 0 0 0\n"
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


def test_legacy_traffic_retries_missing_uid_on_next_tick_and_keeps_real_zero(
    monkeypatch, runtime, tmp_path,
):
    from mobileperf.android import trafficstats

    clock = [0.0]
    monkeypatch.setattr(trafficstats, "time", SimpleNamespace(time=lambda: clock[0]))
    commands = []

    def query(command):
        commands.append((clock[0], command))
        if command.startswith("dumpsys"):
            return "" if not clock[0] else "  userId=10123 gids=[3003]\r\n"
        return "2 wlan0 0x0 10123 0 0 0 0 0" if clock[0] == 1 else "2 wlan0 0x0 10123 1 512 1 0 0"

    collector = TrafficCollecor(SimpleNamespace(adb=SimpleNamespace(
        get_sdk_version=lambda: 28, run_shell_cmd=query,
    )), ["com.example.app"], interval=1, timeout=3, traffic_queue=queue.Queue())
    collector._stop_event.wait = lambda seconds: clock.__setitem__(0, clock[0] + seconds)
    collector.get_traffic_with_stats()
    lookup = "dumpsys package 'com.example.app'"
    read = "cat /proc/net/xt_qtaguid/stats"
    assert commands == [(0, lookup), (1, lookup), (1, read), (2, read)]
    header, first, second = collector.traffic_queue.queue
    assert header == {"traffic_file": str(tmp_path / "traffics_uid.csv")}
    assert first == [1, "com.example.app", "10123", 0, 0, 0, 0, 0, 0, 0, 0, 0]
    assert second == [2, "com.example.app", "10123", 0.5, 1, 0.5, 1, 0, 0, 0.5, 0, 0]


def test_legacy_traffic_restarts_with_fresh_uid_and_baseline(monkeypatch, runtime, tmp_path):
    from mobileperf.android import trafficstats

    clock = [0.0]
    monkeypatch.setattr(trafficstats, "time", SimpleNamespace(time=lambda: clock[0]))
    adb = Mock()
    adb.get_sdk_version.return_value = 28
    adb.run_shell_cmd.side_effect = [
        "userId=10123", "2 wlan0 0x0 10123 0 1024 1 0 0",
        "userId=10456", "2 wlan0 0x0 10456 0 102400 10 0 0",
    ]
    collector = TrafficCollecor(SimpleNamespace(adb=adb), ["com.example.app"], timeout=1)
    collector._stop_event.wait = lambda seconds: clock.__setitem__(0, clock[0] + seconds)
    for uid in ("10123", "10456"):
        directory = tmp_path / uid
        directory.mkdir()
        RuntimeData.begin_run()
        RuntimeData.package_save_path = str(directory)
        collector.start("unused")
        try:
            worker = collector.collect_traffic_thread
            worker.join(timeout=2)
            assert not worker.is_alive()
        finally:
            collector.stop()
        with (directory / "traffics_uid.csv").open() as stream:
            row, = csv.DictReader(stream)
        assert row["uid"] == uid
        assert row["uid_total(KB)"] == "0.0"
    assert adb.run_shell_cmd.call_count == 4


@pytest.mark.parametrize("stage", ["uid", "stats"])
def test_legacy_traffic_stop_during_read_cannot_publish_or_submit_followup(
    runtime, stage, monkeypatch,
):
    from mobileperf.android import trafficstats

    backend = trafficstats.native_backend()
    step = Mock(wraps=backend.samples.uid_step)
    monkeypatch.setattr(trafficstats, "native_backend", lambda: SimpleNamespace(
        samples=SimpleNamespace(uid_step=step), package_snapshot=backend.package_snapshot,
    ))
    calls = []

    def query(command):
        calls.append(command)
        if command.startswith("dumpsys"):
            if stage == "uid":
                collector.stop()
            return "userId=10123"
        collector.stop()
        return "2 wlan0 0x0 10123 0 1024 1 2048 1"

    collector = TrafficCollecor(SimpleNamespace(adb=SimpleNamespace(
        get_sdk_version=lambda: 28, run_shell_cmd=query,
    )), ["com.example.app"], traffic_queue=queue.Queue())
    collector.get_traffic_with_stats()
    assert len(calls) == (1 if stage == "uid" else 2)
    assert not any(isinstance(item, list) for item in collector.traffic_queue.queue)
    step.assert_not_called()  # 取消发生在建立任何 UID 基线之前。


def test_traffic_collector_restarts_with_new_device_baseline(monkeypatch, runtime):
    from mobileperf.android import trafficstats

    clock = [0.0]
    monkeypatch.setattr(trafficstats, "time", SimpleNamespace(time=lambda: clock[0]))
    collector = TrafficCollecor(SimpleNamespace(adb=SimpleNamespace(
        get_sdk_version=lambda: 34,
        get_pid_from_pck=lambda _package: 42,
    )), ["com.example.app"], interval=1, timeout=2, traffic_queue=queue.Queue())
    collector.device.adb.run_shell_cmd = lambda _command: (
        f"wlan0: {int(clock[0] * 500)} 0 0 0 0 0 0 0 {int(clock[0] * 500)} 0 0 0 0 0 0 0\n"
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
    collector.device.adb.run_shell_cmd = sample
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
        fields=["com.example.app", "42", "1"], next_pids=[42],
        pid_row=["com.example.app", "42"], changed=[],
        totalmem=4096, freemem=1024, total_pss=1,
    )]
    reads = [0]

    def system_snapshot(previous=None):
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


def test_memory_samples_keep_pid_identity_across_gaps_and_pull_once_per_cycle(
    monkeypatch, tmp_path, runtime,
):
    from mobileperf.android import meminfos

    packages = ["com.example", "com.example:worker"]
    pids = [("41", "42"), ("43", ""), ("43", "42"), ("44", "45"), ("044", "045")]
    start = "2026_09_29_10_00_00"
    clock = [meminfos.TimeUtils.getTimeStamp(start, meminfos.TimeUtils.UnderLineFormatter)]
    rounds = []

    def query(command):
        if command != "dumpsys meminfo":
            return ""
        pair = pids[len(rounds)]
        rounds.append(pair)
        data = "".join(
            f"1,024K: {name} (pid {pid})\n" for name, pid in zip(packages, pair) if pid
        )
        return f"Total RAM: 4,194,304K\nFree RAM: 524,288K\nTotal PSS by process:\n{data}"

    pulls = []
    adb = SimpleNamespace(
        run_shell_cmd=query, cleanup_owned_heapdumps=Mock(), dumpheap=Mock(),
        pull_file=lambda src, dst: pulls.append((len(rounds), src, dst)),
    )
    collector = MemInfoPackageCollector(SimpleNamespace(adb=adb), packages, interval=1, timeout=40)
    collector._stop_event.wait = lambda delay: clock.__setitem__(0, clock[0] + delay)
    RuntimeData.config_dic = {"dumpheap_freq": 3600, "pid_change_focus_package": packages}
    monkeypatch.setattr(meminfos, "time", SimpleNamespace(time=lambda: clock[0]))
    collector._collect_memory_thread(start)
    assert rounds == pids
    with (tmp_path / "meminfo.csv").open(encoding="utf-8") as stream:
        assert [tuple(row[4:9:3]) for row in list(csv.reader(stream))[1:]] == pids
    with (tmp_path / "pid_change.csv").open(encoding="utf-8") as stream:
        rows = [tuple(row[2::2]) for row in list(csv.reader(stream))[1:]]
    assert rows == [pids[0], pids[1], pids[3]]
    assert pulls == [(i, "/data/vendor/tombstones", str(tmp_path)) for i in (2, 4)]


def test_traffic_queue_does_not_publish_duplicate_uid_counts(monkeypatch, runtime):
    from mobileperf.android import trafficstats

    clock = [0.0]
    monkeypatch.setattr(trafficstats, "time", SimpleNamespace(time=lambda: clock[0]))
    row = "2 wlan0 0x0 10123 0 1024 1 2048 1"
    replies = iter(["userId=10123", row, row + "\n" + row, row])
    collector = TrafficCollecor(SimpleNamespace(adb=SimpleNamespace(
        get_sdk_version=lambda: 28, run_shell_cmd=lambda _: next(replies),
    )), ["com.example.app"], interval=1, timeout=3, traffic_queue=queue.Queue())
    collector._stop_event.wait = lambda seconds: clock.__setitem__(0, clock[0] + seconds)
    collector.get_traffic_with_stats()
    header, *samples = collector.traffic_queue.queue
    assert header["traffic_file"].endswith("traffics_uid.csv")
    assert [(sample[0], sample[3]) for sample in samples] == [(0, 0), (2, 0)]
