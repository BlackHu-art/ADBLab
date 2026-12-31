"""验证采集内核的双后端结果、启动隔离和取消收尾契约。"""

import os
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core.adb_transport import ExecutionResult
from mobileperf.android import adb_execution
from mobileperf.android.adb_execution import MobilePerfAdbExecutor
from mobileperf.android.globaldata import RuntimeData
from mobileperf.android.tools import androiddevice
from mobileperf.android.tools.androiddevice import ADB


@pytest.fixture
def execution(monkeypatch):
    monkeypatch.delenv("MOBILEPERF_ADB_MODE", raising=False)
    monkeypatch.delenv("MOBILEPERF_ADB_MODE_FILE", raising=False)
    runtime = Mock()
    runtime.try_run.return_value = ExecutionResult(b"fast\n")
    runtime.wait.return_value = True
    monkeypatch.setattr(adb_execution, "AdbRuntime", Mock(return_value=runtime))
    instance = MobilePerfAdbExecutor(lambda: "fake-adb", "device-test", threading.Event())
    yield instance
    instance.close()


@pytest.fixture
def adb(monkeypatch):
    RuntimeData.begin_run()
    monkeypatch.setattr(ADB, "get_adb_path", staticmethod(lambda: "fake-adb"))
    instance = ADB("device-test")
    yield instance
    RuntimeData.end_run()


@pytest.mark.parametrize("result, expected", [
    (ExecutionResult(b" a\r\nb \n", b"warning", 7), "a\r\nb"),
    (ExecutionResult(b"", b"denied\n", 1), "denied"),
    (ExecutionResult(b"\xff"), "b'\\xff'"),
    (ExecutionResult(kind="timeout"), ""),
    (ExecutionResult(kind="cancelled"), ""),
    (ExecutionResult(stderr=b"ADB connection failed", kind="transport"), ""),
])
def test_adb_preserves_raw_result_conversion(adb, monkeypatch, result, expected):
    executor = Mock()
    executor.run.return_value = result
    adb._execution = executor
    popen = Mock(side_effect=AssertionError("unexpected native replay"))
    monkeypatch.setattr(androiddevice.subprocess, "Popen", popen)

    assert adb.run_shell_cmd("printf output") == expected
    executor.run.assert_called_once_with(
        ["fake-adb", "-s", "device-test", "shell", "printf output"], 10, None
    )
    popen.assert_not_called()


def test_device_failure_preserves_connection_state(adb):
    adb._execution = Mock()
    adb._execution.run.return_value = ExecutionResult(stderr=b"device not found", returncode=1)
    assert adb.run_shell_cmd("getprop") == ""
    assert not adb.before_connect and not adb.after_connect


def test_transport_failure_then_reconnect_records_uptime(adb, tmp_path):
    RuntimeData.package_save_path = str(tmp_path)
    adb._execution = Mock()
    adb._execution.run.side_effect = [
        ExecutionResult(kind="protocol"), ExecutionResult(b"recovered"),
        ExecutionResult(b"100.00"), ExecutionResult(b"next"),
    ]
    assert adb.run_shell_cmd("getprop") == ""
    assert not adb.before_connect and not adb.after_connect
    assert adb.run_shell_cmd("getprop") == "recovered"
    assert adb.run_shell_cmd("getprop") == "next"
    assert "100.00" in (tmp_path / "uptime.txt").read_text()
    assert adb.before_connect and adb.after_connect


def test_reconnect_before_output_is_ready_defers_uptime_without_losing_query(adb, tmp_path):
    adb.before_connect, adb.after_connect = False, True
    calls = []

    def query(command, *_args):
        calls.append(command[-1])
        return ExecutionResult(b"100.00" if command[-1] == "/proc/uptime" else b"ready")

    adb._execution = SimpleNamespace(run=query)
    assert adb.run_shell_cmd("getprop") == "ready"
    assert calls == ["getprop"]
    RuntimeData.package_save_path = str(tmp_path)
    assert adb.run_shell_cmd("top") == "ready"
    assert calls == ["getprop", "/proc/uptime", "top"]
    assert "100.00" in (tmp_path / "uptime.txt").read_text()


def test_cancelled_reconnect_does_not_query_or_write_uptime(adb, tmp_path):
    RuntimeData.package_save_path = str(tmp_path)
    adb.before_connect, adb.after_connect = False, True
    adb._execution = Mock()
    adb._execution.run.return_value = ExecutionResult(b"100.00")

    assert adb.run_shell_cmd("getprop", cancelled=lambda: True) == ""
    adb._execution.run.assert_not_called()
    assert not (tmp_path / "uptime.txt").exists()
    assert not adb.before_connect


@pytest.mark.parametrize("uptime_elapsed", [0.4, 1.0])
def test_reconnect_uptime_and_main_query_share_deadline(adb, tmp_path, monkeypatch, uptime_elapsed):
    RuntimeData.package_save_path = str(tmp_path)
    adb.before_connect, adb.after_connect = False, True
    now = [0.0]
    monkeypatch.setattr(androiddevice, "time", SimpleNamespace(
        monotonic=lambda: now[0], time=lambda: now[0],
    ))
    budgets = []

    def run(_cmd, timeout, _cancelled):
        budgets.append(timeout)
        if len(budgets) == 1:
            now[0] += uptime_elapsed
            return ExecutionResult(b"100.00")
        return ExecutionResult(b" next\r\nline \n")

    adb._execution = SimpleNamespace(run=run)
    result = adb.run_shell_cmd("getprop", timeout=1)

    if uptime_elapsed < 1:
        assert result == "next\r\nline"
        assert budgets == pytest.approx([1, 0.6])
        assert "100.00" in (tmp_path / "uptime.txt").read_text()
    else:
        assert result == ""
        assert budgets == [1]


def test_cancellation_during_reconnect_uptime_stops_main_query(adb, tmp_path):
    RuntimeData.package_save_path = str(tmp_path)
    adb.before_connect, adb.after_connect = False, True
    stopped = threading.Event()
    observed_cancel = []

    def run(_cmd, _timeout, cancelled):
        stopped.set()
        observed_cancel.append(cancelled is not None and cancelled())
        return ExecutionResult(kind="cancelled")

    adb._execution = SimpleNamespace(run=run)
    assert adb.run_shell_cmd("getprop", timeout=1, cancelled=stopped.is_set) == ""
    assert observed_cancel == [True]
    assert not (tmp_path / "uptime.txt").exists()


def test_async_reconnect_returns_process_without_blocking_uptime(adb, tmp_path, monkeypatch):
    RuntimeData.package_save_path = str(tmp_path)
    adb.before_connect, adb.after_connect = False, True
    adb._execution = Mock()
    adb._execution.run.return_value = ExecutionResult(b"100.00")
    process = Mock()
    monkeypatch.setattr(androiddevice.subprocess, "Popen", Mock(return_value=process))

    assert adb.run_shell_cmd("top", sync=False, cancelled=lambda: True) is process
    adb._execution.run.assert_not_called()
    process.communicate.assert_not_called()
    assert not (tmp_path / "uptime.txt").exists()
    assert not adb.before_connect


@pytest.mark.parametrize("timeout", [None, 0, -1])
def test_reconnect_preserves_infinite_native_wait(adb, tmp_path, monkeypatch, timeout):
    RuntimeData.package_save_path = str(tmp_path)
    adb.before_connect, adb.after_connect = False, True
    adb._execution = Mock()
    adb._execution.run.return_value = ExecutionResult(b"100.00")
    process = Mock()
    process.communicate.side_effect = [(b"100.00", b""), (b"native", b"")]
    process.poll.return_value = 0
    monkeypatch.setattr(androiddevice.subprocess, "Popen", Mock(return_value=process))

    assert adb.run_shell_cmd("top", timeout=timeout) == "native"
    adb._execution.run.assert_not_called()
    assert [call.kwargs["timeout"] for call in process.communicate.call_args_list] == [None, None]


def test_reconnect_keeps_executor_cleanup_thread_permission(adb, execution, tmp_path):
    RuntimeData.package_save_path = str(tmp_path)
    adb.before_connect, adb.after_connect = False, True
    adb._execution = execution
    execution._exit_event.set()
    execution.begin_cleanup()
    execution.runtime.try_run.side_effect = [
        ExecutionResult(b"100.00"), ExecutionResult(b"cleanup"),
    ]

    assert adb.run_shell_cmd("getprop", timeout=1) == "cleanup"
    assert "100.00" in (tmp_path / "uptime.txt").read_text()
    assert adb.before_connect and adb.after_connect


@pytest.mark.parametrize("options", [
    {"sync": False}, {"sync": False, "merge_stderr": True},
    {"merge_stderr": True}, {"timeout": None}, {"timeout": 0},
])
def test_special_calls_preserve_native_process_contract(adb, monkeypatch, options):
    executor = Mock()
    adb._execution = executor
    process = Mock()
    process.communicate.return_value = (b"native", b"")
    process.poll.return_value = 0
    popen = Mock(return_value=process)
    monkeypatch.setattr(androiddevice.subprocess, "Popen", popen)

    result = adb.run_shell_cmd("top", **options)
    assert result is process if options.get("sync") is False else result == "native"
    executor.run.assert_not_called()
    assert popen.call_args.kwargs["stderr"] == (
        subprocess.STDOUT if options.get("merge_stderr") else subprocess.PIPE
    )


def test_logcat_client_cannot_block_on_or_consume_host_diagnostics(adb, monkeypatch):
    """模拟客户端先写满错误管道再输出设备日志，读取方只消费标准输出。"""
    def local_client(_cmd, *, stdin, stdout, stderr, **kwargs):
        script = (
            "import sys; sys.stderr.buffer.write(b'x' * 1048576); "
            "sys.stderr.flush(); sys.stdout.buffer.write(b'device line')"
        )
        return subprocess.Popen(
            [sys.executable, "-I", "-c", script], stdin=stdin, stdout=stdout, stderr=stderr,
        )

    monkeypatch.setattr(androiddevice, "popen_native", local_client)
    with adb._open_logcat(" -b all") as client:
        try:
            assert client.wait(timeout=3) == 0
            assert client.stdout.read() == b"device line"
        finally:
            if client.poll() is None:
                client.kill()


def test_file_transfer_keeps_native_boundary(adb, monkeypatch):
    adb._execution = Mock()
    process = Mock()
    process.communicate.return_value = (b"copied", b"")
    process.poll.return_value = 0
    monkeypatch.setattr(androiddevice.subprocess, "Popen", Mock(return_value=process))
    assert adb.run_adb_cmd("pull", "/device/file", "local-file") == "copied"
    adb._execution.run.assert_not_called()


def test_native_file_transfer_requests_isolated_client(adb, monkeypatch):
    process = Mock()
    process.communicate.return_value = (b"copied\n", b"")
    process.poll.return_value = 0
    launch = Mock(return_value=process)
    monkeypatch.setattr(androiddevice, "popen_native", launch, raising=False)
    monkeypatch.setattr(
        androiddevice.subprocess, "Popen",
        Mock(side_effect=AssertionError("native client bypassed isolation")),
    )

    assert adb.run_adb_cmd("pull", "/device/file", "local file") == "copied"
    launch.assert_called_once_with(
        ["fake-adb", "-s", "device-test", "pull", "/device/file", "local file"],
        isolate=True,
        owned_client=False,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        shell=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    process.communicate.assert_called_once_with(timeout=10)


def test_native_device_listing_requests_isolation_and_keeps_online_filter(adb, monkeypatch):
    launch = Mock(return_value=subprocess.CompletedProcess(
        ["fake-adb", "devices"], 0,
        b"List of devices attached\na\tdevice\nb\toffline\nc\tunauthorized\n", b"",
    ))
    monkeypatch.setattr(androiddevice, "run_native", launch, raising=False)
    monkeypatch.setattr(
        androiddevice.subprocess, "run",
        Mock(side_effect=AssertionError("native client bypassed isolation")),
    )

    assert ADB.list_device() == ["a"]
    launch.assert_called_once_with(
        ["fake-adb", "devices"], isolate=True, capture_output=True, timeout=10,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


@pytest.mark.parametrize("method, arguments", [
    ("kill_server", ["kill-server"]),
    ("start_server", ["fork-server", "server", "-a"]),
])
def test_explicit_server_control_requests_isolated_client(adb, monkeypatch, method, arguments):
    launch = Mock(return_value=subprocess.CompletedProcess(["fake-adb", *arguments], 0))
    monkeypatch.setattr(androiddevice, "run_native", launch, raising=False)
    monkeypatch.setattr(ADB, "killOccupy5037Process", Mock())
    monkeypatch.setattr(
        androiddevice.subprocess, "run",
        Mock(side_effect=AssertionError("native client bypassed isolation")),
    )

    getattr(ADB, method)()
    launch.assert_called_once_with(
        ["fake-adb", *arguments], isolate=True,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), check=False,
    )


def test_devices_uses_session_and_preserves_online_filter(adb, monkeypatch):
    RuntimeData.adb_execution = Mock()
    RuntimeData.adb_execution.run.return_value = ExecutionResult(
        b"List of devices attached\na\tdevice\nb\toffline\nc\tunauthorized\n"
    )
    monkeypatch.setattr(androiddevice.subprocess, "run", Mock(side_effect=AssertionError))
    assert ADB.list_device() == ["a"]
    RuntimeData.adb_execution.run.return_value = ExecutionResult(kind="cancelled")
    assert ADB.list_device() == []


@pytest.mark.parametrize("kind", ["completed", "protocol", "transport", "timeout", "cancelled"])
def test_runtime_result_never_replayed(execution, monkeypatch, kind):
    raw = ExecutionResult(returncode=7, kind=kind)
    execution.runtime.try_run.return_value = raw
    native = Mock(side_effect=AssertionError("unexpected replay"))
    monkeypatch.setattr(execution.runtime, "run_native", native)
    assert execution.run(["fake-adb", "shell", "cmd"], 10) is raw
    native.assert_not_called()


def test_native_selection_uses_remaining_deadline(execution, monkeypatch):
    now = [0.0]
    monkeypatch.setattr(adb_execution, "time", SimpleNamespace(monotonic=lambda: now[0]))

    def select(*_args):
        now[0] = 0.4
        return None

    execution.runtime.try_run.side_effect = select
    native = Mock(return_value=ExecutionResult(b"native"))
    monkeypatch.setattr(execution.runtime, "run_native", native)
    assert execution.run(["fake-adb", "shell", "cmd"], 1).stdout == b"native"
    assert native.call_args.args[1] == pytest.approx(0.6)


def test_stop_file_cancels_wait_and_allows_only_cleanup_thread(execution, tmp_path):
    stop_path = tmp_path / "stop"
    execution._stop_file = str(stop_path)
    entered = threading.Event()
    results = []

    def capture(_cmd, _timeout, cancelled):
        entered.set()
        deadline = time.monotonic() + 2
        while not cancelled() and time.monotonic() < deadline:
            time.sleep(0.01)
        return ExecutionResult(kind="cancelled" if cancelled() else "timeout")

    execution.runtime.try_run.side_effect = capture
    worker = threading.Thread(target=lambda: results.append(execution.run(["adb"], 5)))
    worker.start()
    assert entered.wait(1)
    stop_path.write_text("stop")
    worker.join(1)
    assert not worker.is_alive() and results[0].kind == "cancelled"
    execution.begin_cleanup()
    execution.runtime.try_run.side_effect = None
    execution.runtime.try_run.return_value = ExecutionResult(b"cleanup")
    assert execution.run(["adb"], 1).stdout == b"cleanup"
    worker = threading.Thread(target=lambda: results.append(execution.run(["adb"], 1)))
    worker.start()
    worker.join(1)
    assert results[-1].kind == "cancelled"
    assert execution.close()
    assert execution.run(["adb"], 1).kind == "cancelled"


def test_close_waits_for_native_request(execution, monkeypatch):
    execution.runtime.try_run.return_value = None
    entered = threading.Event()

    def native(_cmd, _timeout, cancelled):
        entered.set()
        while not cancelled():
            time.sleep(0.01)
        return ExecutionResult(kind="cancelled")

    monkeypatch.setattr(execution.runtime, "run_native", native)
    worker = threading.Thread(target=lambda: execution.run(["adb"], 10))
    worker.start()
    assert entered.wait(1)
    assert execution.close(1)
    worker.join(1)
    assert not worker.is_alive()


class PendingNativeProcess:
    """模拟取消后仍无法确认退出的客户端，不启动外部进程。"""

    def __init__(self):
        self.returncode = None

    def poll(self):
        return self.returncode

    def kill(self):
        pass

    def wait(self, timeout):
        if self.returncode is None:
            raise subprocess.TimeoutExpired("synthetic-client", timeout)
        return self.returncode

    def communicate(self, timeout=None):
        if self.returncode is None:
            raise subprocess.TimeoutExpired("synthetic-client", timeout)
        return b"", b""


@pytest.fixture
def native_sessions(monkeypatch):
    from core import adb_runtime as runtime_module

    monkeypatch.setenv("MOBILEPERF_ADB_MODE", "native")
    monkeypatch.delenv("MOBILEPERF_ADB_MODE_FILE", raising=False)
    processes = {}
    cancellations = {}
    sessions = []

    def spawn(command, **_kwargs):
        serial = command[2]
        cancellations[serial].set()
        return processes[serial]

    monkeypatch.setattr(runtime_module, "popen_native", spawn)

    def create(serial):
        processes[serial] = PendingNativeProcess()
        cancellations[serial] = threading.Event()
        instance = MobilePerfAdbExecutor(lambda: "synthetic-client", serial, threading.Event())
        sessions.append(instance)
        result = instance.run(
            ["synthetic-client", "-s", serial, "shell", "getprop"], 1,
            cancellations[serial].is_set,
        )
        assert result.kind == "transport"
        return instance, processes[serial]

    yield create
    for process in processes.values():
        process.returncode = -9
    for instance in sessions:
        assert instance.close(0.1)
    assert runtime_module.wait_for_native_cleanup(0.1)


def test_close_keeps_failed_native_cleanup_until_process_is_released(native_sessions):
    execution, process = native_sessions("session-one")
    assert execution.close(0.01) is False
    process.returncode = -9
    assert execution.close(0.1) is True


def test_native_cleanup_waits_only_for_own_mobileperf_session(native_sessions):
    first, first_process = native_sessions("session-one")
    second, _second_process = native_sessions("session-two")
    first_process.returncode = -9
    assert first.close(0.1) is True
    assert second.close(0.01) is False


def test_forced_native_skips_environment_probe(monkeypatch):
    monkeypatch.setenv("MOBILEPERF_ADB_MODE", "native")
    runtime = Mock()
    runtime.try_run.return_value = None
    monkeypatch.setattr(adb_execution, "AdbRuntime", Mock(return_value=runtime))
    native = Mock(return_value=ExecutionResult(b"native"))
    monkeypatch.setattr(runtime, "run_native", native)
    execution = MobilePerfAdbExecutor(lambda: "adb", "device-test", threading.Event())
    try:
        execution.start()
        assert execution.run(["adb"], 1).stdout == b"native"
        runtime.start.assert_not_called()
        runtime.request_device_check.assert_not_called()
        runtime.set_mode.assert_called_once_with("native")
    finally:
        execution.close()


@pytest.fixture
def live_execution(monkeypatch, tmp_path):
    """保留真实策略与文件读取，仅替换对外执行边界。"""
    from core import adb_runtime as runtime_module

    for key in (
        "ADB_SERVER_SOCKET", "ANDROID_ADB_SERVER_ADDRESS",
        "ANDROID_ADB_SERVER_PORT", "ANDROID_SERIAL",
    ):
        monkeypatch.delenv(key, raising=False)
    mode_path = tmp_path / "mode"
    mode_path.write_text("auto", encoding="utf-8")
    monkeypatch.setenv("MOBILEPERF_ADB_MODE", "auto")
    monkeypatch.setenv("MOBILEPERF_ADB_MODE_FILE", str(mode_path))
    calls = []
    listing = ExecutionResult(b"List of devices attached\ndevice-test\tdevice transport_id:1\n")
    probe = ExecutionResult(b"ADBLAB_OUT", b"ADBLAB_ERR", 7)

    def capture(command, args, **_kwargs):
        if command == "devices":
            return listing
        if args == [runtime_module.AdbRuntime.PROBE_COMMAND]:
            return probe
        calls.append("fast")
        return ExecutionResult(b"fast")

    def native(cmd, _timeout, _cancelled, **_kwargs):
        if "devices" in cmd:
            return listing
        if cmd[-1] == runtime_module.AdbRuntime.PROBE_COMMAND:
            return probe
        calls.append("native")
        return ExecutionResult(b"native")

    monkeypatch.setattr(runtime_module, "capture", capture)
    monkeypatch.setattr(runtime_module, "native_capture", native)
    instance = MobilePerfAdbExecutor(lambda: "fake-adb", "device-test", threading.Event())
    yield instance, mode_path, calls
    assert instance.close()


def test_live_mode_changes_apply_to_next_command_and_restore_auto(live_execution):
    execution, mode_path, calls = live_execution
    execution.start()
    assert execution.runtime.wait(2)
    command = ["fake-adb", "-s", "device-test", "shell", "getprop"]

    for mode, expected in (("auto", b"native"), ("fast", b"fast"),
                           ("native", b"native"), ("auto", b"native")):
        mode_path.write_text(mode, encoding="utf-8")
        assert execution.run(command, 1).stdout == expected
    assert calls == ["native", "fast", "native", "native"]


@pytest.mark.parametrize("invalid", [
    b"", b"invalid", b"native\nfast", b"\xff", b"native" + b" " * 16 + b"fast",
])
def test_invalid_live_mode_preserves_previous_valid_choice(live_execution, invalid):
    execution, mode_path, calls = live_execution
    execution.start()
    assert execution.runtime.wait(2)
    command = ["fake-adb", "-s", "device-test", "shell", "getprop"]
    mode_path.write_text("fast", encoding="utf-8")
    assert execution.run(command, 1).stdout == b"fast"
    mode_path.write_bytes(invalid)
    assert execution.run(command, 1).stdout == b"fast"
    mode_path.unlink()
    assert execution.run(command, 1).stdout == b"fast"
    assert calls == ["fast", "fast", "fast"]


def test_initial_fast_mode_starts_only_after_executor_start(live_execution, monkeypatch):
    execution, mode_path, calls = live_execution
    execution.close()
    mode_path.write_text("fast", encoding="utf-8")
    monkeypatch.setenv("MOBILEPERF_ADB_MODE", "fast")
    instance = MobilePerfAdbExecutor(lambda: "fake-adb", "device-test", threading.Event())
    try:
        assert instance.runtime._thread is None
        instance.start()
        assert instance.runtime.wait(2)
        command = ["fake-adb", "-s", "device-test", "shell", "getprop"]
        assert instance.run(command, 1).stdout == b"fast"
        assert calls == ["fast"]
    finally:
        assert instance.close()


def test_preexisting_stop_never_starts_fast_mode_probe(live_execution, monkeypatch):
    execution, mode_path, calls = live_execution
    execution.close()
    mode_path.write_text("fast", encoding="utf-8")
    monkeypatch.setenv("MOBILEPERF_ADB_MODE", "fast")
    stopped = threading.Event()
    stopped.set()
    instance = MobilePerfAdbExecutor(lambda: "fake-adb", "device-test", stopped)
    try:
        instance.start()
        assert instance.run(["fake-adb"], 1).kind == "cancelled"
        assert instance.runtime._thread is None
        assert calls == []
    finally:
        assert instance.close()


def test_native_session_checks_capability_after_switch_to_fast(live_execution, monkeypatch):
    execution, mode_path, calls = live_execution
    execution.close()
    mode_path.write_text("native", encoding="utf-8")
    monkeypatch.setenv("MOBILEPERF_ADB_MODE", "native")
    instance = MobilePerfAdbExecutor(lambda: "fake-adb", "device-test", threading.Event())
    command = ["fake-adb", "-s", "device-test", "shell", "getprop"]
    try:
        instance.start()
        assert instance.runtime._thread is None
        assert instance.run(command, 1).stdout == b"native"
        mode_path.write_text("fast", encoding="utf-8")
        instance.run(command, 1)
        assert instance.runtime.wait(2)
        assert instance.run(command, 1).stdout == b"fast"
        assert instance.runtime.snapshot().checked_devices == 1
        assert calls[0] == "native" and calls[-1] == "fast"
    finally:
        assert instance.close()


def test_live_mode_switch_does_not_cancel_or_replay_inflight_command(
    live_execution, monkeypatch,
):
    from core import adb_runtime as runtime_module

    execution, mode_path, calls = live_execution
    execution.start()
    assert execution.runtime.wait(2)
    mode_path.write_text("fast", encoding="utf-8")
    entered, release = threading.Event(), threading.Event()
    results = []
    command = ["fake-adb", "-s", "device-test", "shell", "getprop"]

    def capture(_command, _args, *, cancelled, **_kwargs):
        calls.append("fast")
        entered.set()
        assert release.wait(2)
        assert not cancelled()
        return ExecutionResult(kind="transport")

    monkeypatch.setattr(runtime_module, "capture", capture)
    worker = threading.Thread(target=lambda: results.append(execution.run(command, 3)))
    worker.start()
    try:
        assert entered.wait(1)
        mode_path.write_text("native", encoding="utf-8")
        assert execution.run(command, 1).stdout == b"native"
    finally:
        release.set()
        worker.join(2)
    assert not worker.is_alive()
    assert len(results) == 1 and results[0].kind == "transport"
    assert calls == ["fast", "native"]


def test_device_instances_keep_original_session(adb):
    old_execution = Mock()
    RuntimeData.adb_execution = old_execution
    old_adb = ADB("device-test")
    RuntimeData.end_run()
    RuntimeData.begin_run()
    RuntimeData.adb_execution = Mock()
    new_adb = ADB("device-test")
    assert old_adb._execution is old_execution
    assert new_adb._execution is RuntimeData.adb_execution
    assert old_adb._execution is not new_adb._execution


@pytest.mark.parametrize("outcome", ["success", "preflight_failure", "exception", "stopped"])
def test_startup_owns_executor_on_every_exit(monkeypatch, tmp_path, outcome):
    from mobileperf.android import startup as module
    from services.mobileperf_runner import MobilePerfRunConfig

    executor = Mock()
    executor.stop_requested.return_value = outcome == "stopped"
    monkeypatch.setattr(module, "MobilePerfAdbExecutor", Mock(return_value=executor))
    monkeypatch.setattr(ADB, "get_adb_path", staticmethod(lambda: "fake-adb"))
    config_path = MobilePerfRunConfig(
        device_id="test-device", package="com.example.app"
    ).write_config(tmp_path)
    startup = module.StartUp(config_path=config_path)
    if outcome == "preflight_failure":
        startup.clear_heapdump = Mock()
        startup.device.adb.is_connected = Mock(return_value=True)
        startup.device.adb.is_app_installed = Mock(return_value=False)
    else:
        run = Mock(side_effect=RuntimeError("simulated") if outcome == "exception" else None)
        monkeypatch.setattr(startup, "_run_collection", run)
    if outcome == "exception":
        with pytest.raises(RuntimeError, match="simulated"):
            startup.run()
    else:
        startup.run()
    executor.start.assert_called_once()
    executor.close.assert_called_once()
    assert startup.device.adb._execution is executor
    assert RuntimeData._instance is None
    if outcome == "stopped":
        run.assert_not_called()


def test_cpu_stop_cancels_inflight_query_and_interval_wait(monkeypatch, tmp_path):
    from mobileperf.android.cpu_top import CpuCollector

    RuntimeData.begin_run()
    RuntimeData.package_save_path = str(tmp_path)
    device = SimpleNamespace(adb=Mock())
    device.adb.get_sdk_version.return_value = 30
    device.adb.run_shell_cmd.return_value = ""
    collector = CpuCollector(device, ["com.example.app"], interval=30)
    entered = threading.Event()

    def query(_cmd, *, timeout, cancelled):
        entered.set()
        deadline = time.monotonic() + 2
        while not cancelled() and time.monotonic() < deadline:
            time.sleep(0.01)
        return ""

    device.adb.run_shell_cmd.side_effect = query
    try:
        collector.start("unused")
        assert entered.wait(1)
        collector.stop()
        assert not collector.collect_package_cpu_thread.is_alive()
        collector.stop()
        assert (tmp_path / "cpuinfo.csv").read_text().count("\n") == 1
    finally:
        collector._stop_event.set()
        collector.collect_package_cpu_thread.join(2)
        RuntimeData.end_run()


@pytest.mark.integration
@pytest.mark.parametrize("entry", ["source", "worker"])
def test_child_entry_honors_preexisting_stop_without_qt_or_probe(tmp_path, entry):
    from services.mobileperf_runner import MobilePerfRunConfig

    config = MobilePerfRunConfig(device_id="test-device", package="com.example.app")
    path = config.write_config(tmp_path)
    stop_file = tmp_path / "stop"
    stop_file.write_text("stop")
    env = os.environ.copy()
    env.update(
        MOBILEPERF_STOP_FILE=str(stop_file),
        MOBILEPERF_LOG_DIR=str(tmp_path / "logs"),
        MOBILEPERF_ADB_MODE="auto",
        ADB_PATH="nonexistent-adb-must-not-start",
    )
    script = """
import runpy, sys, threading
from mobileperf.android.globaldata import RuntimeData
if sys.argv[1] == 'worker':
    import main
    assert main._dispatch_cli(['--mobileperf-worker', '--config', sys.argv[2]]) == 0
else:
    sys.argv = ['startup', '--config', sys.argv[2]]
    runpy.run_module('mobileperf.android.startup', run_name='__main__')
assert RuntimeData._instance is None
assert not any(name.startswith('PySide6') for name in sys.modules)
assert not any(t.name == 'adblab-adb-probe' for t in threading.enumerate())
print('worker-clean')
"""
    result = subprocess.run(
        [sys.executable, "-c", script, entry, path],
        env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert "worker-clean" in result.stdout


def test_cpu_sample_uses_cancellable_finite_query(tmp_path, monkeypatch):
    from mobileperf.android.cpu_top import CpuCollector

    RuntimeData.begin_run()
    RuntimeData.package_save_path = str(tmp_path)
    device = SimpleNamespace(adb=Mock())
    device.adb.get_sdk_version.return_value = 30
    device.adb.run_shell_cmd.return_value = ""
    collector = CpuCollector(device, ["com.example.app"], interval=2)
    output = (
        "400%cpu 10%user 0%nice 20%sys 370%idle\n"
        "PID USER CPU% NAME\n123 shell 1 com.example.app\n"
    )
    device.adb.run_shell_cmd.return_value = output
    try:
        sample = collector._top_cpuinfo()
        assert sample is not None and sample.source == output
        options = device.adb.run_shell_cmd.call_args.kwargs
        assert options["timeout"] == 10
        assert not options["cancelled"]()
        before = (tmp_path / "top.txt").read_bytes()
        collector._stop_event.set()
        assert options["cancelled"]()
        assert collector._top_cpuinfo() is None
        assert (tmp_path / "top.txt").read_bytes() == before
    finally:
        RuntimeData.end_run()


_BATCH_TOP = "top -b -n 1 -d 5"
_LEGACY_TOP = "top -n 1 -d 5"
_TOP_SAMPLE = "PID USER CPU% NAME\n123 shell 7 com.example.app\n"


@pytest.fixture
def cpu_query(tmp_path):
    from mobileperf.android.cpu_top import CpuCollector

    RuntimeData.begin_run()
    RuntimeData.package_save_path = str(tmp_path)
    adb = Mock()
    adb.get_sdk_version.return_value = 28
    adb.run_shell_cmd.return_value = ""
    try:
        collector = CpuCollector(SimpleNamespace(adb=adb), ["com.example.app"], interval=5)
        yield collector, adb.run_shell_cmd
    finally:
        RuntimeData.end_run()


@pytest.mark.parametrize("diagnostic", ['Invalid argument "-b"', b'top: Invalid argument "-b"\r\n'])
def test_cpu_unsupported_batch_spends_only_remaining_budget_and_reuses_success(
    cpu_query, tmp_path, monkeypatch, diagnostic,
):
    from mobileperf.android import cpu_top

    collector, query = cpu_query
    clock = [0.0]
    monkeypatch.setattr(cpu_top, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    calls = []

    def respond(command, *, timeout, cancelled):
        calls.append((command, timeout, cancelled))
        clock[0] += 2.25
        return diagnostic if len(calls) == 1 else _TOP_SAMPLE

    query.side_effect = respond
    first = collector._top_cpuinfo()
    second = collector._top_cpuinfo()
    assert [(cmd, budget) for cmd, budget, _ in calls] == [
        (_BATCH_TOP, 10), (_LEGACY_TOP, 7.75), (_LEGACY_TOP, 10),
    ]
    assert first.source == second.source == _TOP_SAMPLE
    raw = (tmp_path / "top.txt").read_text()
    assert raw.count(_TOP_SAMPLE) == 2
    assert "Invalid argument" not in raw
    assert not any(cancelled() for _, _, cancelled in calls)
    collector.stop()
    assert all(cancelled() for _, _, cancelled in calls)


@pytest.mark.parametrize("outcome", [
    "empty", "other-error", "quoted-text", "deadline", "stop", "owner-change", "timeout",
])
def test_cpu_does_not_replay_unconfirmed_or_expired_batch(
    cpu_query, tmp_path, monkeypatch, outcome,
):
    from mobileperf.android import cpu_top

    collector, query = cpu_query
    clock = [0.0]
    monkeypatch.setattr(cpu_top, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    calls = []

    def respond(command, *, timeout, cancelled):
        calls.append(command)
        if outcome == "empty":
            return ""
        if outcome == "other-error":
            return 'Invalid argument "-d"'
        if outcome == "quoted-text":
            return 'PID USER CPU% ARGS\n123 shell 7 com.example.app Invalid argument "-b"'
        if outcome == "timeout":
            raise subprocess.TimeoutExpired(command, timeout)
        if outcome == "deadline":
            clock[0] += timeout
        if outcome == "stop":
            collector.stop()
        if outcome == "owner-change":
            RuntimeData.begin_run()
            RuntimeData.package_save_path = str(tmp_path / "next")
        return 'Invalid argument "-b"'

    query.side_effect = respond
    if outcome == "timeout":
        with pytest.raises(subprocess.TimeoutExpired):
            collector._top_cpuinfo()
    else:
        sample = collector._top_cpuinfo()
        if outcome == "quoted-text":
            assert sample.package_list[0]["pid_cpu"] == "7"
        else:
            assert sample is None
    assert calls == [_BATCH_TOP]
    assert collector.top_cmd == _BATCH_TOP


@pytest.mark.parametrize("failure", ["", 'Invalid argument "-b"', "Permission denied"])
def test_cpu_failed_legacy_attempt_keeps_next_tick_in_batch_mode(cpu_query, failure):
    collector, query = cpu_query
    query.side_effect = ['Invalid argument "-b"', failure, _TOP_SAMPLE]
    assert collector._top_cpuinfo() is None
    assert collector._top_cpuinfo().source == _TOP_SAMPLE
    assert [call.args[0] for call in query.call_args_list] == [
        _BATCH_TOP, _LEGACY_TOP, _BATCH_TOP,
    ]


@pytest.mark.parametrize("reply", [
    ExecutionResult(b"package:org.example", returncode=1),
    ExecutionResult(b"", b"package:org.example"),
    ExecutionResult(b"package:org.example", b"Error: query failed"),
    ExecutionResult(b"package:org.example\rpackage:org.other"),
    ExecutionResult(b"package:org.example\xff"),
    ExecutionResult(kind="timeout"),
])
def test_unavailable_app_inventory_does_not_decide_installation(adb, reply):
    adb._execution = Mock()
    adb._execution.run.return_value = reply
    assert adb.is_app_installed("org.example") is None
    assert adb._execution.run.call_count == 1


@pytest.mark.parametrize("reply", [
    ExecutionResult(stderr=b"List of devices attached\na\tdevice\n"),
    ExecutionResult(b"List of devices attached\na\tdevice\n", returncode=1),
    ExecutionResult(b"List of devices attached\na\xff\tdevice\n"),
])
def test_device_listing_requires_intact_successful_stdout(adb, monkeypatch, reply):
    executor = Mock()
    executor.run.return_value = reply
    monkeypatch.setattr(RuntimeData, "adb_execution", executor)
    assert ADB.list_device() == []
    executor.run.assert_called_once()
