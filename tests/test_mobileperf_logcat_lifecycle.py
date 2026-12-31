"""验证 MobilePerf logcat 采集停止时的尾部补写、回收顺序与空闲重启边界。

测试只连接假 adb 进程，不访问真实设备；同步手段使用 Event 与有界 join，
不把固定 sleep 当作等待条件。
"""

from __future__ import annotations

import csv
import io
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from mobileperf.android import logcat as logcat_module
from mobileperf.android.globaldata import RuntimeData
from mobileperf.android.logcat import LogcatMonitor
from mobileperf.android.tools import androiddevice
from mobileperf.android.tools.androiddevice import ADB
from services.performance.config import MobilePerfRunConfig


class _LogcatProcess:
    """假 adb logcat 客户端：先交出缓冲行，之后按需阻塞或立即报告 EOF。

    poll() 在被 terminate/kill 之前始终返回 None，用于表达"客户端仍然存活"；
    block=True 时缓冲耗尽后阻塞读取，只有终止信号才能释放。
    """

    def __init__(self, lines=(), *, block=True):
        payload = "".join(f"{line}\n" for line in lines).encode("utf-8")
        self.returncode = None
        self.terminated = 0
        self.killed = 0
        self._released = threading.Event()
        process = self

        class Output(io.BytesIO):
            def readline(self, *args):
                value = super().readline(*args)
                if value:
                    return value
                if block and not process._released.is_set():
                    # 缓冲耗尽后模拟真实客户端阻塞在管道读取上，只有终止才释放。
                    if not process._released.wait(2):
                        raise RuntimeError("test process was not stopped")
                    value = super().readline(*args)
                return value

        self.stdout = Output(payload)
        self.stdin = io.BytesIO()
        self.stderr = io.BytesIO()

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminated += 1
        self.returncode = -15
        self._released.set()

    def kill(self):
        self.killed += 1
        self.returncode = -9
        self._released.set()

    def wait(self, timeout=None):
        if self.returncode is None:
            raise subprocess.TimeoutExpired("fake-adb", timeout)
        return self.returncode


class _ShellStub:
    """替代 ADB.run_shell_cmd：同步命令返回空文本，异步命令返回同一个假进程。"""

    def __init__(self, process):
        self.process = process
        self.calls = []

    def __call__(self, cmd, **kwds):
        self.calls.append((cmd, kwds))
        if kwds.get("sync", True):
            return ""
        return self.process

    @property
    def spawns(self):
        """异步 spawn 记录，对应 logcat 客户端的实际启动次数。"""
        return [call for call in self.calls if call[1].get("sync") is False]


class _LineProbe:
    """作为 logcat handler 记录收到的行，并在收满预期行数时置位事件。"""

    def __init__(self, expected):
        self.lines = []
        self.done = threading.Event()
        self._expected = expected

    def __call__(self, line):
        self.lines.append(line)
        if len(self.lines) >= self._expected:
            self.done.set()


def _install_fast_clock(monkeypatch, on_sleep=None):
    """把模块内的 1 秒空转压缩到毫秒级，避免测试被固定 sleep 拖慢。

    on_sleep 在每次空转前执行，用于确定性地注入"停止恰好落在空转窗口内"的时序。
    """
    real_sleep = time.sleep

    def sleep(seconds):
        if on_sleep is not None:
            on_sleep()
        real_sleep(min(seconds, 0.001))

    clock = SimpleNamespace(time=time.time, monotonic=time.monotonic, sleep=sleep)
    monkeypatch.setattr(androiddevice, "time", clock)
    monkeypatch.setattr(logcat_module, "time", clock)


@pytest.fixture
def runtime(tmp_path):
    RuntimeData.begin_run()
    RuntimeData.package_save_path = str(tmp_path)
    yield tmp_path
    RuntimeData.end_run()


@pytest.fixture
def logcat_device(monkeypatch):
    """构造只连假进程的 ADB，走真实的 start_logcat/stop_logcat 生命周期。"""
    monkeypatch.setattr(ADB, "get_adb_path", staticmethod(lambda: "adb"))

    def build(lines=(), **kwds):
        process = _LogcatProcess(lines, **kwds)
        shell = _ShellStub(process)
        adb = ADB("demo-device")
        adb.run_shell_cmd = shell
        return adb, shell

    return build


def _read_log_content(directory, expected_lines):
    """断言只生成一个 logcat 文件，且内容与已读行完全一致。"""
    files = list(Path(directory).glob("logcat_*.log"))
    assert len(files) == 1
    assert "None" not in files[0].name
    assert files[0].read_text(encoding="utf-8") == "".join(
        f"{line}\n" for line in expected_lines
    )
    return files[0]


@pytest.mark.parametrize("line_count", [3, 100, 101])
def test_stop_flushes_unflushed_tail_without_duplicating(
    logcat_device, runtime, monkeypatch, line_count
):
    """停止时必须补写内存中的日志；已按 100 行阈值落盘的部分不得重复写。"""
    _install_fast_clock(monkeypatch)
    lines = [f"{index:03d} log line" for index in range(line_count)]
    adb, shell = logcat_device(lines)
    probe = _LineProbe(line_count)
    adb._logcat_handle.append(probe)

    adb.start_logcat(str(runtime), [], " -b all")
    thread = adb._logcat_thread
    assert probe.done.wait(2), "reader 未读入预期行数"

    adb.stop_logcat()

    assert not thread.is_alive()
    assert adb._log_pipe.terminated == 1
    assert adb._log_pipe.killed == 0
    _read_log_content(runtime, lines)
    assert len(shell.spawns) == 1


def test_stop_terminates_client_once_and_closes_streams(logcat_device, runtime, monkeypatch):
    """正常停止路径只 terminate 一次，并在 reader 退出后才关闭管道流。"""
    _install_fast_clock(monkeypatch)
    adb, shell = logcat_device(["only line"])
    probe = _LineProbe(1)
    adb._logcat_handle.append(probe)

    adb.start_logcat(str(runtime), [], " -b all")
    assert probe.done.wait(2), "reader 未读入预期行数"

    adb.stop_logcat()
    adb.stop_logcat()  # 重复停止必须安全

    process = adb._log_pipe
    assert process.terminated == 1
    assert process.killed == 0
    assert process.stdout.closed and process.stderr.closed
    assert not adb._logcat_thread.is_alive()
    assert len(shell.spawns) == 1
    _read_log_content(runtime, ["only line"])


def test_stop_logcat_is_safe_before_start(logcat_device):
    """从未启动或重复调用 stop_logcat 都不得抛错。"""
    adb, _shell = logcat_device()

    adb.stop_logcat()
    adb.stop_logcat()

    assert getattr(adb, "_log_pipe", None) is None
    assert adb._logcat_running is False


def test_performance_logcat_never_clears_device_history(logcat_device, runtime):
    adb, shell = logcat_device(["new entry"])
    probe = _LineProbe(1)
    adb._logcat_handle.append(probe)
    adb.start_logcat(str(runtime), [], " -b all")
    try:
        assert probe.done.wait(2)
    finally:
        adb.stop_logcat()
    assert shell.calls == shell.spawns
    assert len(shell.spawns) == 1
    command = shell.spawns[0][0].split()
    assert "-c" not in command
    assert command[command.index("-T") + 1] == "1"
    assert command[command.index("-b") + 1] == "all"


def test_dead_logcat_reopens_at_tail_without_replaying_last_record(
    logcat_device, runtime, monkeypatch,
):
    line = "12-27 09:00:00.002  100  101 E App: event"
    adb, shell = logcat_device([line], block=False)
    first = shell.process
    first.returncode = 1
    next_client = _LogcatProcess([line, "after reconnect"])
    delays = []

    def wait(seconds):
        delays.append(seconds)
        if len(delays) >= 4:
            adb._logcat_running = False
        return False

    monkeypatch.setattr(adb._logcat_stop, "wait", wait)
    adb.run_shell_cmd = Mock(side_effect=[first, next_client])
    probe = _LineProbe(2)
    adb._logcat_handle.append(probe)
    adb.start_logcat(str(runtime))
    try:
        assert probe.done.wait(1)
        assert delays == [1]
        assert first.stdout.closed
        assert adb.run_shell_cmd.call_count == 2
        assert probe.lines == [line, "after reconnect"]
    finally:
        adb.stop_logcat()
    _read_log_content(runtime, [line, "after reconnect"])
    assert next_client.terminated == 1 and next_client.stdout.closed


@pytest.mark.parametrize("phase", ["waiting", "spawning"])
def test_stop_during_reconnect_reclaims_inflight_spawn(logcat_device, runtime, monkeypatch, phase):
    adb, shell = logcat_device([], block=False)
    first = shell.process
    first.returncode = 1
    delayed = _LogcatProcess(["not for this run"])
    pending = threading.Event()
    release = threading.Event()
    wait = adb._logcat_stop.wait

    def backoff(seconds):
        if phase == "waiting":
            pending.set()
            return wait(2)
        return False

    def launch(*args, **kwargs):
        if not first.stdout.closed:
            return first
        pending.set()
        assert release.wait(2)
        return delayed

    monkeypatch.setattr(adb._logcat_stop, "wait", backoff)
    adb.run_shell_cmd = Mock(side_effect=launch)
    probe = Mock()
    adb._logcat_handle.append(probe)
    adb.start_logcat(str(runtime))
    stop = threading.Thread(target=adb.stop_logcat)
    try:
        assert pending.wait(2)
        stop.start()
        assert wait(1)
    finally:
        release.set()
        if stop.is_alive():
            stop.join(3)
    assert not stop.is_alive() and not adb._logcat_thread.is_alive()
    probe.assert_not_called()
    assert adb.run_shell_cmd.call_count == (1 if phase == "waiting" else 2)
    if phase == "spawning":
        assert delayed.terminated == 1 and delayed.stdout.closed


def test_logcat_steady_stream_does_not_poll_execution_files_per_line(logcat_device, runtime):
    adb, _ = logcat_device([str(index) for index in range(500)])
    executor = Mock()
    executor._cancelled.return_value = False
    adb._execution = executor
    probe = _LineProbe(500)
    adb._logcat_handle.append(probe)
    adb.start_logcat(str(runtime))
    try:
        assert probe.done.wait(2)
    finally:
        adb.stop_logcat()
    assert executor._cancelled.call_count <= 1
    _read_log_content(runtime, probe.lines)


@pytest.mark.parametrize("failure", ["read", "save"])
def test_logcat_io_failure_bounds_pending_lines_and_reaps_client(
    logcat_device, runtime, monkeypatch, failure,
):
    adb, shell = logcat_device([f"entry {n}" for n in range(300)])
    process = shell.process
    # 即使旧代码吞掉异常也有上限，反例不进入无限循环。
    failures = []

    def fail(*args):
        failures.append(len(args[-1]) if args else 0)
        if len(failures) == 2:
            adb._logcat_running = False
        raise OSError("sample.private.path")

    if failure == "read":
        monkeypatch.setattr(process.stdout, "readline", fail)
    else:
        monkeypatch.setattr(adb, "save", fail)
    diagnostics = Mock()
    monkeypatch.setattr(androiddevice, "logger", diagnostics)
    adb.start_logcat(str(runtime))
    try:
        adb._logcat_thread.join(1)
        assert not adb._logcat_thread.is_alive()
        assert failures == ([0] if failure == "read" else [101])
        assert not adb._logcat_running and process.terminated == 1
        assert process.stdout.closed
        assert diagnostics.error.called and "sample.private.path" not in str(diagnostics.mock_calls)
    finally:
        adb.stop_logcat()


def test_timed_out_reader_keeps_its_pipe_until_reaped(logcat_device, runtime):
    adb, shell = logcat_device([])
    process = shell.process
    reader = Mock()
    reader.is_alive.return_value = True
    adb._log_pipe, adb._logcat_thread = process, reader
    adb.stop_logcat()
    assert process.terminated == 1 and not process.stdout.closed
    with pytest.raises(RuntimeError, match="上一次日志读取"):
        adb.start_logcat(str(runtime))
    assert not shell.calls
    reader.is_alive.return_value = False
    adb.stop_logcat()
    assert process.stdin.closed and process.stdout.closed and process.stderr.closed


def test_delayed_logcat_handler_releases_pipes_without_a_second_stop(
    logcat_device, runtime, monkeypatch,
):
    adb, shell = logcat_device(["tail"])
    entered, release = threading.Event(), threading.Event()

    def slow_handler(_line):
        entered.set()
        release.wait(3)

    adb._logcat_handle.append(slow_handler)
    adb.start_logcat(str(runtime))
    reader = adb._logcat_thread
    try:
        assert entered.wait(2)
        # 暂停在回调中并模拟两次 join 均超时，停止线程不得越过 reader 关闭管道。
        with monkeypatch.context() as patch:
            patch.setattr(reader, "join", lambda timeout: None)
            adb.stop_logcat()
        assert not shell.process.stdout.closed
    finally:
        release.set()
        reader.join(2)
    assert not reader.is_alive()
    process = shell.process
    assert process.stdout.closed and process.stdin.closed and process.stderr.closed
    _read_log_content(runtime, ["tail"])


def test_idle_restart_does_not_rebuild_client_after_stop(logcat_device, runtime, monkeypatch):
    """停止落在 1 秒空转窗口内时，空闲重启分支不得再 spawn 无人终止的客户端。"""
    adb, shell = logcat_device([], block=False)
    idle_sleeps = []
    stop_window_entered = threading.Event()

    def on_sleep():
        idle_sleeps.append(True)
        if len(idle_sleeps) == 1000:
            # 第 1000 次空转正好是 log_is_none 达到重启判定点的那一次：
            # 此时 reader 已通过循环条件检查，停止流程只能靠分支内守卫兜住。
            adb._logcat_running = False
            stop_window_entered.set()

    _install_fast_clock(monkeypatch, on_sleep)
    adb.start_logcat(str(runtime), [], " -b all")
    thread = adb._logcat_thread

    assert stop_window_entered.wait(5), "reader 未进入空闲重启判定点"
    thread.join(2)

    assert not thread.is_alive()
    assert len(shell.spawns) == 1
    adb.stop_logcat()
    assert adb._log_pipe.terminated == 1


def _build_monitor(monkeypatch, lines):
    """构造接入假进程的 LogcatMonitor，其设备侧 ADB 仍是真实实现。"""
    monkeypatch.setattr(ADB, "get_adb_path", staticmethod(lambda: "adb"))
    monitor = LogcatMonitor("demo-device", "com.example.app")
    process = _LogcatProcess(lines)
    monitor.device.adb.run_shell_cmd = _ShellStub(process)
    return monitor, process


def test_logcat_start_is_idempotent_and_shutdown_skips_idle_wait(runtime, monkeypatch):
    waits = []
    _install_fast_clock(monkeypatch, lambda: waits.append(True))
    monitor, process = _build_monitor(monkeypatch, ["first"])
    adb = monitor.device.adb
    probe = _LineProbe(1)
    monitor.add_log_handle(probe)
    monitor.start("first")
    try:
        assert probe.done.wait(2)
        monitor.start("second")
    finally:
        monitor.stop()

    assert len(adb.run_shell_cmd.spawns) == 1
    assert adb._logcat_handle == [probe]
    assert not waits
    assert process.stdin.closed and process.stdout.closed and process.stderr.closed


@pytest.mark.parametrize("failure", ["spawn", "reader"])
def test_logcat_failed_start_releases_resources_and_allows_retry(runtime, monkeypatch, failure):
    _install_fast_clock(monkeypatch)
    monitor, process = _build_monitor(monkeypatch, [])
    adb = monitor.device.adb
    probe = _LineProbe(1)
    monitor.add_log_handle(probe)
    with monkeypatch.context() as patch:
        if failure == "spawn":
            patch.setattr(adb, "run_shell_cmd", Mock(side_effect=OSError("spawn")))
        else:
            patch.setattr(threading.Thread, "start", Mock(side_effect=RuntimeError("reader")))
        with pytest.raises((OSError, RuntimeError), match=failure):
            monitor.start("failed")

    assert not monitor.running and not adb._logcat_running
    assert adb._logcat_handle == [probe]
    if failure == "reader":
        assert process.terminated == 1
        assert process.stdin.closed and process.stdout.closed and process.stderr.closed
    retry = _LogcatProcess(["retry"])
    adb.run_shell_cmd = _ShellStub(retry)
    monitor.start("retry")
    try:
        assert probe.done.wait(2)
    finally:
        monitor.stop()
    assert probe.lines == ["retry"]
    assert retry.terminated == 1 and adb._logcat_handle == [probe]


def test_logcat_monitor_stop_terminates_client_and_clears_handlers(runtime, monkeypatch):
    """Monitor.stop 走完整停止链路：终止客户端、补写尾部并摘除回调。"""
    _install_fast_clock(monkeypatch)
    monitor, process = _build_monitor(monkeypatch, ["monitor line"])
    probe = _LineProbe(1)
    monitor.add_log_handle(probe)

    monitor.start("2026_09_19_00_00_00")
    assert probe.done.wait(2), "reader 未读入预期行数"
    thread = monitor.device.adb._logcat_thread

    monitor.stop()

    assert not thread.is_alive()
    assert process.terminated == 1
    # stop 只摘除自己注册的回调，测试探针保持不动。
    assert monitor.device.adb._logcat_handle == [probe]
    assert monitor.running is False
    _read_log_content(runtime, ["monitor line"])


def test_logcat_cancel_during_warmup_removes_only_registered_callbacks(runtime, monkeypatch):
    monitor, process = _build_monitor(monkeypatch, [])
    observer = Mock()
    monitor.add_log_handle(observer)
    monitor.set_exception_list(["fatal"])
    monitor.add_log_handle(monitor.handle_exception)

    monitor.stop()
    monitor.stop()

    assert not monitor.running
    assert process.terminated == 0
    assert monitor.device.adb._logcat_handle == [observer]


def test_logcat_monitor_stop_still_terminates_when_handler_removal_fails(runtime, monkeypatch):
    """handler 移除失败（重复 stop 的既有语义）不得让 adb logcat 客户端漏停。"""
    _install_fast_clock(monkeypatch)
    monitor, process = _build_monitor(monkeypatch, [])
    monitor.start("2026_09_19_00_00_00")
    # 目标回调已被移除时仍应停止客户端，且不重复移除。
    monitor.device.adb._logcat_handle.remove(monitor.launchtime.handle_launchtime)

    monitor.stop()

    assert process.terminated == 1


def test_exception_handler_bounds_stack_query_and_honors_stop(runtime, monkeypatch):
    """异常堆栈查询必须带超时，并在采集停止后放弃发起设备查询。"""
    monitor, _process = _build_monitor(monkeypatch, [])
    monitor.device.adb.get_process_stack_from_pid = Mock()
    monitor.set_exception_list(["fatal exception"])
    RuntimeData.old_pid = 4321

    monitor.handle_exception("09-19 00:00:00.000  1000  1000 E AndroidRuntime: fatal exception")

    call = monitor.device.adb.get_process_stack_from_pid.call_args
    assert call.args[0] == 4321
    assert call.kwargs["timeout"] == 2
    cancelled = call.kwargs["cancelled"]
    monitor.device.adb._logcat_running = True
    assert cancelled() is False
    monitor.device.adb._logcat_running = False
    assert cancelled() is True


def test_delayed_logcat_callbacks_cannot_use_the_next_session(runtime, monkeypatch):
    monitor, _ = _build_monitor(monkeypatch, [])
    monitor.set_exception_list(["fatal"])
    monitor.device.adb.get_process_stack_from_pid = Mock()
    next_dir = runtime / "next"
    next_dir.mkdir()
    RuntimeData.end_run()
    RuntimeData.begin_run()
    RuntimeData.package_save_path = str(next_dir)
    RuntimeData.old_pid = 4321

    monitor.handle_exception("fatal exception")
    monitor.launchtime.handle_launchtime("am_activity_launch_time: [0,1,com.example/.Main,10,20]")

    assert not list(next_dir.iterdir())
    monitor.device.adb.get_process_stack_from_pid.assert_not_called()


def test_overlapping_exception_keywords_capture_only_one_stack_per_line(runtime, monkeypatch):
    monitor, _ = _build_monitor(monkeypatch, [])
    monitor.set_exception_list(["fatal", "fatal exception", "exception"])
    capture = Mock()
    monitor.device.adb.get_process_stack_from_pid = capture
    RuntimeData.old_pid = 1234
    line = "E Example: fatal exception in worker"
    monitor.handle_exception(line)
    assert (runtime / "exception.log").read_text(encoding="utf-8").splitlines() == [line]
    capture.assert_called_once()
    monitor.device.adb._logcat_running = True
    RuntimeData.begin_run()
    assert capture.call_args.kwargs["cancelled"]()


@pytest.mark.parametrize("fail_first", [False, True])
def test_default_exceptions_keep_every_same_second_stack_in_reader(
    runtime, monkeypatch, fail_first,
):
    lines = ["E AndroidRuntime: FATAL EXCEPTION: main", "fatal exception one",
             "fatal exception two", "Fatal Exception: app HAS DIED", "app HAS DIED", "unrelated"]
    monitor, process = _build_monitor(monkeypatch, lines)
    stamp = "2026_12_30_18_10_00"
    monkeypatch.setattr(logcat_module.TimeUtils, "getCurrentTimeUnderline", lambda: stamp)
    adb = monitor.device.adb
    shell = adb.run_shell_cmd
    queries = []

    def query(command, **kwargs):
        if command.startswith("debuggerd "):
            queries.append((command, kwargs["timeout"], threading.current_thread()))
            return f"stack {len(queries)}"
        return shell(command, **kwargs)

    def save(path, mode, **kwargs):
        if fail_first and len(queries) == 1 and Path(path).name.startswith("process_stack_"):
            raise OSError("full disk")
        return open(path, mode, **kwargs)

    monkeypatch.setattr(androiddevice, "open", save, raising=False)
    adb.run_shell_cmd = query
    RuntimeData.old_pid = 41
    monitor.set_exception_list(MobilePerfRunConfig().exception_keywords)
    monitor.add_log_handle(monitor.handle_exception)
    probe = _LineProbe(len(lines))
    monitor.add_log_handle(probe)
    monitor.start(stamp)
    try:
        thread = adb._logcat_thread
        assert probe.done.wait(2)
    finally:
        monitor.stop()
    assert process.stdout.closed and not thread.is_alive() and adb._logcat_handle == [probe]
    _read_log_content(runtime, lines)
    assert (runtime / "exception.log").read_text(encoding="utf-8").splitlines() == lines[:-1]
    assert queries == [("debuggerd -b 41", 2, thread)] * 5
    files = sorted(runtime.glob("process_stack_*.log"))
    assert files[0].name == f"process_stack_com.example.app_{stamp}.log"
    assert [file.read_text(encoding="utf-8") for file in files] == [
        "stack 1", "stack 2", "stack 3", "stack 4", "stack 5",
    ][int(fail_first):]


def test_custom_exception_list_preserves_exact_case_even_for_one_default_word(runtime, monkeypatch):
    monitor, _ = _build_monitor(monkeypatch, [])
    monitor.set_exception_list(["fatal exception", "OnlyMe"])
    for line in ("FATAL EXCEPTION", "onlyme", "fatal exception OnlyMe", "OnlyMe"):
        monitor.handle_exception(line)
    assert (runtime / "exception.log").read_text(encoding="utf-8").splitlines() == [
        "fatal exception OnlyMe", "OnlyMe",
    ]


@pytest.mark.parametrize("stop", ["monitor", "exit"])
def test_exception_after_stop_does_not_write_or_query(runtime, monkeypatch, stop):
    monitor, _ = _build_monitor(monkeypatch, [])
    RuntimeData.old_pid = 41
    monitor.set_exception_list(["fatal"])
    capture = monitor.device.adb.get_process_stack_from_pid = Mock()
    if stop == "monitor":
        monitor.stop()
    else:
        RuntimeData.exit_event.set()
    monitor.handle_exception("fatal")
    capture.assert_not_called()
    assert not list(runtime.iterdir())


@pytest.mark.parametrize("when", ["before", "during", "empty"])
def test_stack_capture_rejects_cancelled_or_empty_result(runtime, logcat_device, when):
    adb, _ = logcat_device()
    cancelled = threading.Event()
    if when == "before":
        cancelled.set()

    def query(command, **kwargs):
        if when == "during":
            cancelled.set()
        return "" if when == "empty" else "late stack"

    adb.run_shell_cmd = Mock(side_effect=query)
    result = adb.get_process_stack_from_pid(41, runtime / "stack.log", cancelled=cancelled.is_set)
    assert adb.run_shell_cmd.call_count == (0 if when == "before" else 1)
    assert not result and not list(runtime.iterdir())


def test_stack_collision_budget_does_not_repeat_device_query(runtime, logcat_device, monkeypatch):
    adb, _ = logcat_device()
    adb.run_shell_cmd = Mock(return_value="new stack")
    attempts = []

    def occupied(path, mode, **kwargs):
        assert mode == "x" and len(attempts) < 128
        attempts.append(Path(path))
        raise FileExistsError("occupied")

    monkeypatch.setattr(androiddevice, "open", occupied, raising=False)
    with pytest.raises(FileExistsError):
        adb.get_process_stack_from_pid(41, runtime / "stack.log")
    assert 1 < len(attempts) == len(set(attempts))
    adb.run_shell_cmd.assert_called_once()


@pytest.mark.parametrize("replaced", [False, True])
def test_stack_write_failure_keeps_existing_evidence_and_no_partial(
    runtime, logcat_device, monkeypatch, replaced,
):
    adb, _ = logcat_device()
    adb.run_shell_cmd = Mock(return_value="new stack")
    existing = runtime / "stack.log"
    existing.write_text("first stack", encoding="utf-8")

    def full_disk(path, mode, **kwargs):
        stream = open(path, mode, **kwargs)
        write = stream.write

        def fail(text):
            write(text[:2])
            if replaced:
                # 文件关闭后路径可能已属另一份证据，失败收尾不得仅凭路径删除。
                stream.close()
                other = runtime / "other.log"
                other.write_text("other stack", encoding="utf-8")
                other.replace(path)
            raise OSError("full disk")

        stream.write = fail
        return stream

    with monkeypatch.context() as patch:
        patch.setattr(androiddevice, "open", full_disk, raising=False)
        with pytest.raises(OSError, match="full disk"):
            adb.get_process_stack_from_pid(41, existing)
    expected = ["first stack", "other stack"] if replaced else ["first stack"]
    assert sorted(file.read_text(encoding="utf-8") for file in runtime.iterdir()) == expected
    assert existing.read_text(encoding="utf-8") == "first stack"
    assert adb.get_process_stack_from_pid(41, existing) == "new stack"
    assert sorted(file.read_text(encoding="utf-8") for file in runtime.iterdir()) == sorted(
        [*expected, "new stack"],
    )


def test_device_log_text_stays_in_selected_files_not_diagnostics(runtime, monkeypatch):
    monitor, _ = _build_monitor(monkeypatch, [])
    logger = Mock()
    monkeypatch.setattr(logcat_module, "logger", logger)
    marker = "sample.private.marker"
    monitor.set_exception_list(["fatal"])
    monitor.handle_exception(f"fatal {marker}")
    for duration in ("20", marker):
        monitor.launchtime.handle_launchtime(
            f"am_activity_launch_time: [0,1,{marker}/.Example,10,{duration}]"
        )
    assert marker in (runtime / "exception.log").read_text(encoding="utf-8")
    assert marker in (runtime / "launch_logcat.csv").read_text(encoding="utf-8")
    assert marker not in str(logger.mock_calls)


def test_launch_history_restart_keeps_one_header_and_only_finite_samples(runtime, monkeypatch):
    line = "am_activity_launch_time: [0,1,example/.Example,10,{}]"
    for duration in ("20", "NaN", "30"):
        monitor, _ = _build_monitor(monkeypatch, [])
        monitor.launchtime.handle_launchtime(line.format(duration))
    with (runtime / "launch_logcat.csv").open(encoding="utf-8") as source:
        rows = list(csv.reader(source))
    assert rows[0][0] == "datetime"
    assert [row[3] for row in rows[1:]] == ["0.02", "0.03"]


def test_launch_history_handles_one_or_two_timings_and_ignores_unrelated_logs(runtime):
    launch = logcat_module.LaunchTime("synthetic")
    prefix = "12-01 10:10:10.345   225   622 I "
    for line in (
        "wm_activity_launch_time: [10,42,org.example/.Main,450]",
        "am_activity_launch_time: [0, 5, org.example/.Next, 0]",
        "am_activity_fully_drawn_time: [0,5,org.example/.Next,250,600]",
        "other_am_activity_launch_time: [0,1,org.example/.Other,20,40]",
        "Other: message I wm_activity_launch_time: [0,1,org.example/.Other,200]",
        "wm_activity_launch_time: [0,1,org.example/.Other,20,40]",
        "am_activity_launch_time: [0,1,org.example/.Invalid,-1,200]",
        "wm_activity_launch_time: [0,1,org.example/.Invalid,inf]",
        "wm_activity_launch_time: [0,1,org.example/.Invalid]",
    ):
        launch.handle_launchtime(prefix + line)
    with (runtime / "launch_logcat.csv").open(encoding="utf-8") as source:
        rows = list(csv.reader(source))
    assert [row[1:] for row in rows[1:]] == [
        ["org.example/.Main", "0.45", "", "normal launch"],
        ["org.example/.Next", "0.0", "", "normal launch"],
        ["org.example/.Next", "0.25", "0.6", "fullydrawn launch"],
    ]
