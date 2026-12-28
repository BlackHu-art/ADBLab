import json
import os
import subprocess
import sys
import threading
import time
from itertools import pairwise
from pathlib import Path
from queue import Empty, SimpleQueue
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QRunnable, Qt, QThread, Signal
from PySide6.QtWidgets import QApplication, QWidget

from core.tasks.qt_supervisor import QtTaskSupervisor
from core.tasks.supervision import StopDisposition, TaskStopResult, TaskSupervisor
from gui.features import FeatureSessionKey, FeatureSessionRegistry
from gui.features.logcat import LiveLogcatPage
from gui.features.performance import PerformancePage
from gui.main_frame import MainFrame
from services.tasks.action_results import ActionResults


class CloseEvent:
    def __init__(self):
        self.accepted = 0
        self.ignored = 0

    def accept(self):
        self.accepted += 1

    def ignore(self):
        self.ignored += 1


class ScanThread(QThread):
    def __init__(self):
        super().__init__()
        self._stop = threading.Event()
        self.stop_requests = 0

    def stop(self):
        self.stop_requests += 1
        self._stop.set()

    def run(self):
        while not self._stop.wait(0.005):
            pass


class FakeLeftPanel:
    def __init__(self, events=None):
        self.events = events if events is not None else []
        self.shutdown_calls = 0

    def register_shutdown_tasks(self, supervisor, *, owner_id):
        running = {"one": True, "two": True}
        for name in running:
            supervisor.register(
                f"{owner_id}-{name}",
                owner_id=owner_id,
                kind="panel_test",
                request_stop=lambda name=name: (
                    self.events.append(("request", name)),
                    running.__setitem__(name, False),
                ),
                wait=lambda _timeout, name=name: (
                    self.events.append(("wait", name)) is None and not running[name]
                ),
                is_running=lambda name=name: running[name],
            )
        return tuple(running)

    def shutdown(self):
        self.shutdown_calls += 1


@pytest.fixture
def gui_owned_command_logger(qt_application, monkeypatch):
    """慢命令探针保留真实诊断，但不能在后台首次构造跨用例的 Qt 单例。"""
    from PySide6.QtCore import QCoreApplication, QEvent

    from core.log_service import LogService

    monkeypatch.setattr(LogService, "_instance", None)
    logger = LogService()
    assert logger.thread() == qt_application.thread()
    yield logger
    logger.shutdown()
    logger._timer.deleteLater()
    logger.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def _frame(controller_shutdown, *, scan_thread=None, deadline=0.5, left_panel=None):
    frame = MainFrame.__new__(MainFrame)
    frame.findChildren = Mock(return_value=[])
    frame.task_supervisor = QtTaskSupervisor()
    frame._test_signal_queue = SimpleQueue()
    frame.task_supervisor.application_stopped.connect(
        lambda results, residual: frame._test_signal_queue.put(
            (frame._on_application_stopped, (results, residual))
        ),
        Qt.ConnectionType.DirectConnection,
    )
    frame.task_supervisor.application_finalized.connect(
        lambda result, residual: frame._test_signal_queue.put(
            (frame._on_application_finalized, (result, residual))
        ),
        Qt.ConnectionType.DirectConnection,
    )
    frame._shutdown_owner_id = f"test-application-{id(frame)}"
    frame._shutdown_handles = []
    frame._shutdown_results = ()
    frame._shutdown_residual = ()
    frame._shutdown_finalizer_started = False
    frame._close_started = False
    frame._close_ready = False
    frame._closing = False
    frame.SHUTDOWN_DEADLINE_SECONDS = deadline
    frame._scan_thread = scan_thread
    frame._initial_refresh_timer = Mock()
    frame._initial_refresh_timer.isActive.return_value = False
    frame._scan_refresh_timer = Mock()
    frame._scan_refresh_timer.isActive.return_value = False
    frame._panel_size_save_timer = Mock()
    frame._panel_size_save_timer.isActive.return_value = False
    frame._save_pending_panel_sizes = Mock()
    # 此工厂绕过 QMainWindow.__init__，只验证应用关闭编排；真实窗口布局快照由
    # test_main_window_layout.py 使用完整 MainFrame 独立覆盖。
    frame._flush_pending_layout_state = Mock()
    frame.left_panel = left_panel or FakeLeftPanel()
    frame.adb_controller = Mock()
    frame.adb_controller.action_results = ActionResults(lambda _result: None)
    frame.adb_controller.shutdown.side_effect = controller_shutdown
    frame.log_service = Mock()
    frame._workspace_feature_hosts = {}
    frame.setEnabled = Mock()
    frame.setWindowTitle = Mock()
    frame.close = Mock()
    return frame


def _bind_settings_finalizer(frame, settings):
    """让关机用例只保存自身设置，避免共享事件队列命中其他用例的全局补丁。"""

    def flush():
        if settings.close() is False:
            raise RuntimeError("应用设置未能完成保存")

    frame._flush_shutdown_state = flush


def _drain_frame_signals(frame):
    while True:
        try:
            handler, args = frame._test_signal_queue.get_nowait()
        except Empty:
            return
        if handler == frame._on_application_finalized:
            with patch(
                "gui.main_frame.QTimer.singleShot",
                side_effect=lambda *args: args[-1](),
            ):
                handler(*args)
        else:
            handler(*args)


def _drive_until(_app, predicate, timeout=2.0, *, frame, heartbeat=None):
    deadline = time.perf_counter() + timeout
    while not predicate() and time.perf_counter() < deadline:
        _drain_frame_signals(frame)
        if heartbeat is not None:
            heartbeat()
        time.sleep(0.003)
    _drain_frame_signals(frame)


def test_application_stop_broadcasts_across_owners_before_any_wait():
    supervisor = TaskSupervisor()
    events = []
    running = {"one": True, "two": True}
    for name, owner in (("one", "owner-a"), ("two", "owner-b")):
        supervisor.register(
            name,
            owner_id=owner,
            kind="test",
            request_stop=lambda name=name: events.append(("request", name)),
            wait=lambda _timeout, name=name: (
                events.append(("wait", name)) is None and not running[name]
            ),
            is_running=lambda name=name: running[name],
            force_stop=lambda _timeout, name=name: (running.__setitem__(name, False) is None),
        )

    results = supervisor.stop_all(deadline=0.05)

    first_wait = next(index for index, item in enumerate(events) if item[0] == "wait")
    assert events[:first_wait] == [("request", "one"), ("request", "two")]
    assert {result.disposition for result in results} == {StopDisposition.FORCED}
    assert supervisor.active_count == 0


def test_controller_supervision_retains_unfinished_native_short_command(
    monkeypatch, qt_application, gui_owned_command_logger,
):
    from core import exec as execution

    entered = threading.Event()
    release = threading.Event()

    def native(*_args, **_kwargs):
        entered.set()
        release.wait(2)
        return SimpleNamespace(stdout="", stderr="", returncode=0)

    monkeypatch.setattr(execution, "_adb_runtime", None)
    monkeypatch.setattr(execution, "run_native", native)
    worker = threading.Thread(target=lambda: execution.CommandRunner.run(["test-client"]))
    frame = _frame(lambda: None)
    try:
        worker.start()
        assert entered.wait(1)
        frame._register_application_shutdown_tasks()
        supervisor = frame.task_supervisor.supervisor
        results = supervisor.stop_all(deadline=0.03)
        result = next(item for item in results if item.task_id.endswith("-controller"))
        assert result.disposition == StopDisposition.TIMED_OUT
        assert supervisor.active_count == 1
        release.set()
        worker.join(1)
        completed = supervisor.stop_all(deadline=0.1)
        assert completed[0].disposition == StopDisposition.ALREADY_STOPPED
        assert supervisor.active_count == 0
    finally:
        release.set()
        worker.join(2)


@pytest.mark.parametrize("operation", ["connect", "disconnect"])
@pytest.mark.parametrize("client_state", ["running", "spawn_pending", "refuses_exit"])
def test_close_accounts_for_inflight_device_connection_client(
    qt_application, monkeypatch, operation, client_state, gui_owned_command_logger,
):
    import io
    import subprocess

    from PySide6.QtCore import QThreadPool

    from controllers._base import _ADBControllerBase
    from core import adb_runtime as runtime_module
    from core import exec as execution
    from models.adb_device import ADBDevice

    entered = threading.Event()
    release = threading.Event()
    spawn_release = threading.Event()
    completed = threading.Event()
    commands, results, clients = [], [], []

    class Client:
        def __init__(self, command, **_kwargs):
            self.returncode = None
            self.stdin = None
            self.stdout = io.BytesIO()
            self.stderr = io.BytesIO()
            self.stops = 0
            self.exit_on_kill = client_state != "refuses_exit"
            commands.append(command)
            clients.append(self)
            entered.set()
            if client_state == "spawn_pending":
                assert spawn_release.wait(1), "测试必须释放关闭期间晚到的客户端句柄"

        def communicate(self, timeout=None):
            if not release.wait(timeout):
                raise subprocess.TimeoutExpired("synthetic-client", timeout)
            return b"", b""

        def poll(self):
            return self.returncode

        def kill(self):
            self.stops += 1
            if self.exit_on_kill:
                self.returncode = -9
                release.set()

        def wait(self, timeout=None):
            if not release.wait(timeout):
                raise subprocess.TimeoutExpired("synthetic-client", timeout)
            return self.returncode

    def uncancellable_native(command, **_kwargs):
        commands.append(command)
        entered.set()
        assert release.wait(2), "测试清理必须释放尚未接入取消的原生调用"
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(execution, "_adb_runtime", None)
    monkeypatch.setattr(execution, "resolve_command", lambda command: command)
    monkeypatch.setattr(execution, "run_native", uncancellable_native)
    monkeypatch.setattr(runtime_module, "popen_native", Client)
    model = ADBDevice()
    model.thread_pool = QThreadPool(model)
    controller = _ADBControllerBase.__new__(_ADBControllerBase)
    controller.device_model = model
    controller.app_model = SimpleNamespace()
    controller.testing_model = SimpleNamespace()
    controller.advanced_model = SimpleNamespace()
    controller.action_results = Mock()
    controller.log_service = Mock()
    controller.executor = Mock()

    def finished(_method, result):
        results.append(result)
        completed.set()

    model.command_finished.connect(finished, Qt.ConnectionType.DirectConnection)
    frame = _frame(controller.shutdown, deadline=2 if client_state == "refuses_exit" else 0.5)
    settings = Mock()
    _bind_settings_finalizer(frame, settings)
    try:
        getattr(model, f"{operation}_device_async")("192.0.2.1:5555")
        assert entered.wait(1)
        assert execution.CommandRunner.active_count() == 1

        frame.closeEvent(CloseEvent())
        if client_state == "spawn_pending":
            _drive_until(qt_application, model.is_shutting_down, frame=frame)
            assert model.is_shutting_down() and not frame._close_ready
            assert execution.CommandRunner.active_count() == 1
            assert clients[0].poll() is None and clients[0].stops == 0
            spawn_release.set()
        _drive_until(qt_application, lambda: frame._close_ready, frame=frame)

        assert frame._close_ready
        if client_state == "refuses_exit":
            controller_result = next(
                item for item in frame._shutdown_results if item.task_id.endswith("-controller")
            )
            assert controller_result.disposition == StopDisposition.FAILED
            assert any(item.kind == "controller_shutdown" for item in frame._shutdown_residual)
            assert frame.task_supervisor.supervisor.active_count == 1
            assert clients[0].poll() is None and clients[0].stops >= 1
        else:
            assert not any(item.kind == "controller_shutdown" for item in frame._shutdown_residual)
            assert frame.task_supervisor.supervisor.active_count == 0
            assert len(clients) == 1 and clients[0].stops == 1
            assert clients[0].poll() is not None
        assert execution.CommandRunner.active_count() == 0
        assert model.thread_pool.activeThreadCount() == 0
        assert all(not handle.is_running() for handle in frame._shutdown_handles)
        assert commands == [["adb", operation, "192.0.2.1:5555"]]
        assert len(clients) == 1
        assert completed.is_set() and len(results) == 1 and results[0]["success"] is False
        assert model.is_shutting_down()
    finally:
        spawn_release.set()
        for client in clients:
            if client.poll() is None:
                client.exit_on_kill = True
                client.kill()
        release.set()
        model.begin_shutdown()
        assert model.thread_pool.waitForDone(1000)
        for handle in frame._shutdown_handles:
            assert handle.wait(1)
        model.wait_for_commands()
        assert all(client.poll() is not None for client in clients)
        frame.task_supervisor._pool.waitForDone(1000)
        model.deleteLater()

    from core.log_service import LogService
    if LogService._instance is not None:
        assert LogService._instance.thread() == qt_application.thread()


def test_application_stop_uses_one_wall_clock_deadline_for_many_slow_tasks():
    supervisor = TaskSupervisor()
    for index in range(5):
        supervisor.register(
            f"slow-{index}",
            owner_id="application",
            kind="slow",
            request_stop=lambda: None,
            wait=lambda timeout: (time.sleep(timeout), False)[1],
            is_running=lambda: True,
        )

    started = time.perf_counter()
    results = supervisor.stop_all(deadline=0.06)
    elapsed = time.perf_counter() - started

    assert elapsed < 0.14
    assert len(results) == 5
    assert {result.disposition for result in results} == {StopDisposition.TIMED_OUT}
    assert supervisor.active_count == 5


def test_preclaimed_task_remains_visible_to_application_residual_snapshot():
    supervisor = TaskSupervisor()
    entered = threading.Event()
    release = threading.Event()
    running = {"value": True}

    def wait(_timeout):
        entered.set()
        release.wait(1)
        running["value"] = False
        return True

    supervisor.register(
        "preclaimed",
        owner_id="dialog",
        kind="worker",
        request_stop=lambda: None,
        wait=wait,
        is_running=lambda: running["value"],
    )
    owner_stop = threading.Thread(
        target=lambda: supervisor.stop(
            "preclaimed",
            graceful_timeout=1,
            force_timeout=0,
        ),
        daemon=True,
    )
    owner_stop.start()
    assert entered.wait(0.5)

    assert supervisor.stop_all(deadline=0.01) == ()
    snapshot = supervisor.active_snapshot()
    assert len(snapshot) == 1
    assert snapshot[0].task_id == "preclaimed"
    release.set()
    owner_stop.join(1)


def test_application_shutdown_lane_is_not_starved_by_owner_cleanup_pool():
    _app = QApplication.instance() or QApplication([])
    adapter = QtTaskSupervisor()
    pool_release = threading.Event()

    class BlockingRunnable(QRunnable):
        def run(self):
            pool_release.wait(0.4)

    blocking_runnables = [BlockingRunnable(), BlockingRunnable()]
    for runnable in blocking_runnables:
        adapter._pool.start(runnable)
    emitted = []
    stopped = threading.Event()

    def record_stopped(results, residual):
        emitted.append((results, residual, time.perf_counter()))
        stopped.set()

    adapter.application_stopped.connect(
        record_stopped,
        Qt.ConnectionType.DirectConnection,
    )
    adapter.supervisor.register(
        "application-task",
        owner_id="application",
        kind="test",
        request_stop=lambda: None,
        wait=lambda timeout: (time.sleep(timeout), False)[1],
        is_running=lambda: True,
    )

    started = time.perf_counter()
    adapter.stop_all_async(deadline=0.05)
    assert stopped.wait(0.25)
    pool_release.set()
    adapter._pool.waitForDone(1000)

    assert emitted
    assert emitted[0][2] - started < 0.16
    assert emitted[0][1]


def test_application_shutdown_releases_live_logcat_feature_session():
    """全局停止接管页面 owner 后仍须完成资源屏障并移除会话。"""

    app = QApplication.instance() or QApplication([])
    adapter = QtTaskSupervisor()
    stop_requested = threading.Event()

    class BlockingLogcatWorker(QThread):
        lines_ready = Signal(object)
        dropped_ready = Signal(int)
        status_changed = Signal(str)
        terminated = Signal(object)

        def __init__(self, _device_ip: str, package: str = ""):
            super().__init__()
            self.package = package

        def run(self):
            stop_requested.wait(1.0)

        def request_stop(self):
            stop_requested.set()

        def wait_for_stop(self, timeout: float) -> bool:
            return self.wait(max(0, int(timeout * 1000))) and not self.isRunning()

        def force_stop(self, _timeout: float) -> bool:
            stop_requested.set()
            return True

        def is_active(self) -> bool:
            return self.isRunning()

    registry = FeatureSessionRegistry()
    key = FeatureSessionKey("logcat", "device-1")
    page, _ = registry.get_or_create(
        key,
        lambda _key: LiveLogcatPage(
            device_ip="device-1",
            task_supervisor=adapter,
        ),
    )
    emitted = []
    page.dispose_ready.connect(emitted.append)
    with patch("gui.dialogs.live_logcat.LogcatWorker", BlockingLogcatWorker):
        page._start()
    worker = page.worker
    assert worker is not None
    start_deadline = time.perf_counter() + 1.0
    while not worker.isRunning() and time.perf_counter() < start_deadline:
        app.processEvents()
        time.sleep(0.002)
    assert worker.isRunning()

    assert adapter.begin_application_shutdown() is True
    assert registry.request_dispose(key, "application_shutdown") is False
    assert page._application_cleanup_fallback is True
    assert adapter.stop_all_async(deadline=1.0) is True

    deadline = time.perf_counter() + 2.0
    while registry.get(key) is not None and time.perf_counter() < deadline:
        app.processEvents()
        time.sleep(0.005)
    app.processEvents()

    assert emitted
    assert registry.get(key) is None
    assert page.worker is None
    assert adapter.supervisor.active_count == 0
    adapter._pool.waitForDone(1000)


@pytest.mark.ui
def test_application_close_waits_for_logcat_export(qt_application):
    release = threading.Event()

    class Export(QThread):
        def run(self):
            release.wait(3)

    frame = _frame(lambda: None, deadline=1.5)
    _bind_settings_finalizer(frame, Mock())
    registry = FeatureSessionRegistry()
    key = FeatureSessionKey("logcat", "synthetic")
    page, _ = registry.get_or_create(key, lambda _key: LiveLogcatPage(
        device_ip="synthetic", task_supervisor=frame.task_supervisor,
    ))
    worker = Export(page)
    page._stream_controller._export_worker = worker
    page._stream_controller._export_in_progress = True
    worker.finished.connect(page._stream_controller._on_export_finished)

    class Host:
        def register_shutdown_tasks(self, *args, **kwargs):
            return registry.register_shutdown_tasks(*args, **kwargs)

        def shutdown(self):
            registry.request_dispose_all()

    host = Host()
    host.registry = registry
    frame._workspace_feature_hosts = {"system": host}
    worker.start()
    try:
        frame.closeEvent(CloseEvent())
        _drive_until(qt_application, lambda: frame._close_ready or bool(
            frame.task_supervisor.supervisor.active_snapshot()
            and any(item.kind == "logcat_export" for item in
                    frame.task_supervisor.supervisor.active_snapshot())
        ), frame=frame)
        assert not frame._close_ready
        assert worker.isRunning()
        release.set()
        assert worker.wait(2000)
        _drive_until(qt_application, lambda: frame._close_ready, frame=frame)
        assert not frame._shutdown_residual
    finally:
        release.set()
        worker.wait(2000)
        frame.task_supervisor._pool.waitForDone(2000)
        qt_application.processEvents()


@pytest.mark.ui
@pytest.mark.parametrize("unparented_scan", [False, True])
def test_native_child_join_blocks_close_after_deadline_without_repeating_finalizer(
    qt_application, unparented_scan,
):
    release = threading.Event()

    class Export(QThread):
        def run(self):
            release.wait(3)

    worker = Export()
    frame = _frame(lambda: None, scan_thread=worker if unparented_scan else None)
    frame._close_started = True
    frame.findChildren.return_value = [] if unparented_scan else [worker]
    frame._handoff = Mock(prepared=True)
    pending = []
    residual = (SimpleNamespace(kind="logcat_export"),)
    result = TaskStopResult("synthetic-finalizer", "synthetic", StopDisposition.GRACEFUL)
    worker.start()
    try:
        with patch("gui.close_controller.QTimer.singleShot",
                   side_effect=lambda *args: pending.append(args[-1])):
            frame._on_application_finalized(result, residual)
            assert not frame._close_ready
            assert len(pending) == 1
            frame._handoff.mark_shutdown_success.assert_not_called()
            frame._on_application_finalized(result, residual)
            assert len(pending) == 1
            assert frame._shutdown_results == (result,)
            release.set()
            assert worker.wait(2000)
            pending.pop(0)()
            assert frame._close_ready
            assert len(pending) == 1
            pending.pop(0)()
            frame.close.assert_called_once()
            assert frame._shutdown_residual == residual
            assert frame._shutdown_results == (result,)
            frame._handoff.mark_shutdown_success.assert_called_once_with(False)
            frame._handoff.abort.assert_called_once()
    finally:
        release.set()
        worker.wait(2000)


def test_logcat_export_real_main_window_native_exit(tmp_path):
    """子进程继承隔离路径，真实主窗和页面必须在原生线程 join 后销毁。"""
    env = os.environ.copy()
    for name in ("LOCALAPPDATA", "APPDATA", "USERPROFILE", "XDG_CONFIG_HOME", "XDG_CACHE_HOME"):
        directory = tmp_path / name
        directory.mkdir()
        env[name] = str(directory)
    env.update(PYTHONDONTWRITEBYTECODE="1",
               QT_QPA_PLATFORM="cocoa" if sys.platform == "darwin" else "offscreen")
    probe = Path(__file__).with_name("logcat_export_close_probe.py")
    result = subprocess.run(
        [sys.executable, "-B", str(probe)], env=env, cwd=probe.parent.parent,
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20,
    )
    (tmp_path / "probe-result.json").write_text(json.dumps({
        "exit_code": result.returncode, "stdout": result.stdout, "stderr": result.stderr,
    }), encoding="utf-8")
    details = f"exit={result.returncode}\n{result.stdout}\n{result.stderr}"
    assert result.returncode == 0, details
    assert "QThread: Destroyed while thread" not in details
    assert "Fatal Python error" not in details
    state = json.loads(result.stdout.strip().splitlines()[-1])
    assert state == {
        "main_destroyed": True, "page_destroyed": True,
        "blocked_before_join": True, "blocked_after_deadline": True,
    }


def test_performance_page_dispose_delegates_running_stop_without_waiting():
    _app = QApplication.instance() or QApplication([])
    page = PerformancePage(device_ip="target")
    page._runner = Mock()
    page._runner.is_running.return_value = True
    page._runner.has_active_resources.return_value = True
    page._runner.is_current_run_complete.return_value = False
    page._runner.wait.return_value = False
    page.stop_mobileperf = Mock()

    started = time.perf_counter()
    ready = page.request_dispose("test")
    elapsed = time.perf_counter() - started

    assert ready is False
    assert elapsed < 0.1
    page.stop_mobileperf.assert_called_once()
    page._runner.stop.assert_not_called()


def test_performance_page_application_shutdown_does_not_start_second_stop_thread():
    _app = QApplication.instance() or QApplication([])
    page = PerformancePage(device_ip="target")
    page._runner = Mock()
    page._runner.is_running.return_value = True
    page._runner.has_active_resources.return_value = True
    page._runner.is_current_run_complete.return_value = False
    page._runner.wait.return_value = False
    page._shutdown_registered = True
    page.stop_mobileperf = Mock()

    page._begin_dispose()

    page._runner.request_stop.assert_called_once_with()
    page.stop_mobileperf.assert_not_called()
    page._runner.is_running.return_value = False
    page._runner.has_active_resources.return_value = False
    page._runner.is_current_run_complete.return_value = True
    page._runner.wait.return_value = True
    page._poll_dispose_ready()
    page.deleteLater()


def test_mainframe_two_stage_close_is_nonblocking_broadcast_first_and_idempotent():
    app = QApplication.instance() or QApplication([])
    scan = ScanThread()
    scan.start()
    events = []
    controller_threads = []

    def controller_shutdown():
        controller_threads.append(threading.get_ident())
        time.sleep(0.08)

    frame = _frame(
        controller_shutdown,
        scan_thread=scan,
        deadline=0.5,
        left_panel=FakeLeftPanel(events),
    )
    settings = Mock()
    shutdown_events = []
    frame.log_service.shutdown.side_effect = lambda: shutdown_events.append(
        ("log_shutdown", threading.get_ident())
    )
    settings.close.side_effect = lambda: shutdown_events.append(
        ("settings_save", threading.get_ident())
    )
    _bind_settings_finalizer(frame, settings)
    ticks = []
    first_event = CloseEvent()
    gui_thread = threading.get_ident()

    started = time.perf_counter()
    frame.closeEvent(first_event)
    elapsed = time.perf_counter() - started
    frame.closeEvent(CloseEvent())
    _drive_until(
        app,
        lambda: frame._close_ready,
        frame=frame,
        heartbeat=lambda: ticks.append(time.perf_counter()),
    )
    observation_end = time.perf_counter() + 0.1
    while time.perf_counter() < observation_end:
        ticks.append(time.perf_counter())
        time.sleep(0.003)

    assert elapsed < 0.1
    assert first_event.ignored == 1
    assert frame.left_panel.shutdown_calls == 1
    first_wait = next(index for index, item in enumerate(events) if item[0] == "wait")
    assert events[:first_wait] == [("request", "one"), ("request", "two")]
    assert controller_threads and controller_threads[0] != gui_thread
    assert not scan.isRunning()
    assert scan.stop_requests == 1
    assert frame.task_supervisor.supervisor.active_count == 0
    assert frame._shutdown_residual == ()
    assert len(ticks) >= 5
    assert max(b - a for a, b in pairwise(ticks)) < 0.1
    settings.close.assert_called_once()
    frame.log_service.shutdown.assert_called_once()
    assert [name for name, _thread_id in shutdown_events] == [
        "log_shutdown",
        "settings_save",
    ]
    assert shutdown_events[0][1] == gui_thread
    assert shutdown_events[1][1] != gui_thread
    frame.close.assert_called_once()

    second_event = CloseEvent()
    frame.closeEvent(second_event)
    assert second_event.accepted == 1


def test_shutdown_callable_failure_is_failed_and_remains_residual():
    app = QApplication.instance() or QApplication([])

    def broken_shutdown():
        raise RuntimeError("injected cleanup failure")

    frame = _frame(broken_shutdown, deadline=0.3)
    settings = Mock()
    _bind_settings_finalizer(frame, settings)

    frame.closeEvent(CloseEvent())
    _drive_until(app, lambda: frame._close_ready, frame=frame)

    controller_results = [
        result for result in frame._shutdown_results if result.task_id.endswith("-controller")
    ]
    assert len(controller_results) == 1
    assert controller_results[0].disposition == StopDisposition.FAILED
    assert controller_results[0].error_type == "RuntimeError"
    assert any(item.kind == "controller_shutdown" for item in frame._shutdown_residual)
    assert frame.log_service.log.called


def test_slow_shutdown_finalizer_does_not_block_gui_and_is_reported_residual():
    app = QApplication.instance() or QApplication([])
    finalizer_release = threading.Event()
    frame = _frame(lambda: None, deadline=0.09)
    settings = Mock()
    settings.close.side_effect = lambda: finalizer_release.wait(1)
    _bind_settings_finalizer(frame, settings)
    ticks = []

    started = time.perf_counter()
    frame.closeEvent(CloseEvent())
    _drive_until(
        app,
        lambda: frame._close_ready,
        timeout=0.4,
        frame=frame,
        heartbeat=lambda: ticks.append(time.perf_counter()),
    )
    elapsed = time.perf_counter() - started

    assert frame._close_ready
    assert elapsed < 0.22
    assert len(ticks) >= 5
    assert any(item.kind == "shutdown_finalizer" for item in frame._shutdown_residual)
    finalizer_release.set()


def test_late_scan_notifications_are_ignored_after_close_starts():
    frame = _frame(lambda: None)
    frame._closing = True
    frame._pending_scanned_devices = ["before"]

    frame._schedule_scan_refresh(["late"])
    frame._publish_scanned_devices()

    assert frame._pending_scanned_devices == ["before"]
    frame._scan_refresh_timer.start.assert_not_called()
    frame.adb_controller.publish_detected_devices.assert_not_called()


def test_feature_tasks_are_registered_before_host_shutdown():
    app = QApplication.instance() or QApplication([])
    events = []
    blocker = threading.Event()

    class FeatureHost:
        registry = Mock()
        registry.pages.return_value = ()

        def register_shutdown_tasks(self, supervisor, *, owner_id, task_prefix):
            events.append("register")
            supervisor.register(
                f"{task_prefix}-worker",
                owner_id=owner_id,
                kind="feature_worker",
                request_stop=lambda: events.append("request"),
                wait=lambda timeout: blocker.wait(timeout),
                is_running=lambda: not blocker.is_set(),
            )

        def shutdown(self):
            events.append("shutdown")

    frame = _frame(lambda: None, deadline=0.06)
    host = FeatureHost()
    frame._workspace_feature_hosts = {"system": host}
    settings = Mock()
    _bind_settings_finalizer(frame, settings)

    frame.closeEvent(CloseEvent())
    _drive_until(app, lambda: frame._close_ready, frame=frame)

    assert events.index("register") < events.index("shutdown")
    assert events.index("shutdown") < events.index("request")
    assert frame._workspace_feature_hosts == {"system": host}
    assert any(item.kind == "feature_worker" for item in frame._shutdown_residual)
    blocker.set()


@pytest.mark.ui
def test_pairing_tasks_are_registered_before_ui_and_coordinator_shutdown(qt_application):
    events = []
    frame = _frame(lambda: None, deadline=0.3)
    frame._adb_pairing = SimpleNamespace(
        register_shutdown_tasks=lambda supervisor: events.append("register_pairing"),
        prepare_shutdown=lambda: events.append("stop_pairing"),
    )
    frame._connection_panel = SimpleNamespace(
        prepare_shutdown=lambda: events.append("hide_pairing_secrets"),
    )
    settings = Mock()
    _bind_settings_finalizer(frame, settings)
    frame.closeEvent(CloseEvent())
    _drive_until(qt_application, lambda: frame._close_ready, frame=frame)
    assert events == ["register_pairing", "hide_pairing_secrets", "stop_pairing"]


@pytest.mark.ui
@pytest.mark.ui
def test_panel_registration_failure_still_schedules_stop_and_reports(qt_application):
    events = []

    class FailingPanel(FakeLeftPanel):
        def register_shutdown_tasks(self, supervisor, *, owner_id):
            events.append("register_panel")
            raise ValueError("private device details")

        def shutdown(self):
            events.append("shutdown_panel")
            self.shutdown_calls += 1

    frame = _frame(lambda: None, left_panel=FailingPanel())
    settings = Mock()
    _bind_settings_finalizer(frame, settings)

    frame.closeEvent(CloseEvent())
    _drive_until(qt_application, lambda: frame._close_ready, frame=frame)

    assert frame._close_ready
    assert events == ["register_panel", "shutdown_panel"]
    frame.adb_controller.shutdown.assert_called_once()
    failures = [
        item for item in frame._shutdown_results if item.disposition == StopDisposition.FAILED
    ]
    assert any(item.task_id.endswith("-panel_registration") for item in failures)
    assert any(item.error_type == "ValueError" for item in failures)
    errors = [str(call) for call in frame.log_service.log.call_args_list if call.args[0] == "ERROR"]
    assert errors
    assert all("private device details" not in message for message in errors)


@pytest.mark.parametrize("stage", ["registration", "dispose"])
def test_feature_shutdown_failure_is_reported_and_other_hosts_still_stop(stage):
    app = QApplication.instance() or QApplication([])
    events = []

    class FeatureHost:
        registry = SimpleNamespace(pages=lambda: ())

        def __init__(self, name):
            self.name = name

        def register_shutdown_tasks(self, *_args, **_kwargs):
            events.append((self.name, "registration"))
            if self.name == "first" and stage == "registration":
                raise ValueError("private device details")

        def shutdown(self):
            events.append((self.name, "dispose"))
            if self.name == "first" and stage == "dispose":
                raise RuntimeError("private device details")

    frame = _frame(lambda: None)
    frame._workspace_feature_hosts = {name: FeatureHost(name) for name in ("first", "second")}
    settings = Mock()
    _bind_settings_finalizer(frame, settings)

    frame.closeEvent(CloseEvent())
    _drive_until(app, lambda: frame._close_ready, frame=frame)

    assert frame._close_ready
    assert ("second", "dispose") in events
    failures = [
        item for item in frame._shutdown_results if item.disposition == StopDisposition.FAILED
    ]
    assert len(failures) == 1
    assert failures[0].error_type == ("ValueError" if stage == "registration" else "RuntimeError")
    frame.adb_controller.archive_finished_monkey_runs.assert_called_once_with(resources_stopped=False)
    errors = [str(call) for call in frame.log_service.log.call_args_list if call.args[0] == "ERROR"]
    assert errors
    assert all("private device details" not in message for message in errors)


def test_mainframe_deadline_closes_with_residual_without_claiming_resource_zero():
    app = QApplication.instance() or QApplication([])
    blocker = threading.Event()

    def controller_shutdown():
        blocker.wait(1)

    frame = _frame(
        controller_shutdown,
        deadline=0.05,
        left_panel=FakeLeftPanel(),
    )
    settings = Mock()
    event = CloseEvent()
    _bind_settings_finalizer(frame, settings)

    frame.closeEvent(event)
    _drive_until(app, lambda: frame._close_ready, frame=frame)

    assert event.ignored == 1
    assert frame._close_ready is True
    assert frame._shutdown_residual
    assert any(item.kind == "controller_shutdown" for item in frame._shutdown_residual)
    assert frame.task_supervisor.supervisor.active_count >= 1
    settings.close.assert_called_once()
    frame.log_service.shutdown.assert_called_once()
    blocker.set()


def test_close_controller_flush_shutdown_state_persists_pending_settings(tmp_path, monkeypatch):
    """真实落盘：取消防抖计时器后原子保存待写设置，而非仅调用被注入的 stub。"""

    import json

    from core import settings_manager
    from gui.close_controller import CloseController

    previous_instance = settings_manager.AppSettings._instance
    settings_file = tmp_path / "config" / "app_settings.json"
    monkeypatch.setattr(settings_manager, "SETTINGS_FILE", str(settings_file))
    monkeypatch.setattr(
        settings_manager,
        "LEGACY_SETTINGS_FILE",
        str(tmp_path / "legacy" / "app_settings.json"),
    )
    settings_manager.AppSettings._instance = None
    try:
        controller = CloseController(None)
        settings = settings_manager.AppSettings.instance()
        settings.update({"theme": "Dark"})
        assert settings._save_timer is not None

        controller._flush_shutdown_state()

        stored = json.loads(settings_file.read_text(encoding="utf-8"))
        assert stored["theme"] == "Dark"
    finally:
        current = settings_manager.AppSettings._instance
        if current is not None and current is not previous_instance:
            current.close()
        settings_manager.AppSettings._instance = previous_instance


@pytest.mark.parametrize("closing", [True, False])
def test_closing_window_ignores_late_theme_signal(
    qt_application, isolated_app_settings, monkeypatch, closing,
):
    """真实主题信号仅在关闭窗口被拒绝，正常窗口仍保存并刷新。"""
    import sys

    from gui.styles import BaseStyles

    settings = isolated_app_settings
    if closing:
        assert settings.close()
    class ThemeWindow(QWidget):
        _on_theme_changed = MainFrame._on_theme_changed

    frame = ThemeWindow()
    frame._closing = closing
    frame._refresh_save_path = Mock()
    frame._sync_mac_material = Mock()
    frame._sync_sidebar_toggle = Mock()
    frame._refresh_window_chrome_theme = Mock()
    frame._sync_title_bar_typography = Mock()
    frame._theme_navigation_widget = Mock()
    frame.left_panel = Mock()
    errors = []
    monkeypatch.setattr(sys, "excepthook", lambda *args: errors.append(args))

    BaseStyles.theme_changed.connect(frame._on_theme_changed)
    try:
        BaseStyles.theme_changed.emit("Dark")
        assert not errors
        assert settings.get("theme") == ("System" if closing else "Dark")
        assert frame._refresh_save_path.call_count == (0 if closing else 1)
        assert frame._sync_mac_material.call_count == (0 if closing else 1)
        assert frame._sync_sidebar_toggle.call_count == (0 if closing else 1)
        assert settings._save_timer is None if closing else settings._save_timer is not None
    finally:
        BaseStyles.theme_changed.disconnect(frame._on_theme_changed)
        frame.deleteLater()


def test_real_settings_timer_is_retained_by_timed_out_finalizer(
    qt_application, isolated_app_settings, monkeypatch,
):
    """阻塞旧 Timer 时 finalizer 持续持有资源，监督超时不阻塞 GUI 心跳。"""
    from gui.close_controller import CloseController
    from tests.test_settings_save_lifecycle import WriteGate

    settings = isolated_app_settings
    gate = WriteGate()
    settings._write_lock = gate
    frame = _frame(lambda: None, deadline=0.09)
    frame._flush_shutdown_state = CloseController(frame)._flush_shutdown_state
    ticks = []
    finalizer_threads = []
    actual_close = settings.close

    def observed_close():
        finalizer_threads.append(threading.current_thread())
        return actual_close()

    monkeypatch.setattr(settings, "close", observed_close)
    try:
        settings.set("theme", "Dark")
        old_timer = settings._save_timer
        assert gate.entered.wait(2)
        settings.set("theme", "Light")
        latest_timer = settings._save_timer
        frame.closeEvent(CloseEvent())
        frame.closeEvent(CloseEvent())
        _drive_until(
            qt_application, lambda: frame._close_ready, timeout=0.4, frame=frame,
            heartbeat=lambda: ticks.append(time.perf_counter()),
        )
        assert frame._close_ready
        assert len(ticks) >= 5
        assert any(item.kind == "shutdown_finalizer" for item in frame._shutdown_residual)
        finalizers = [
            task for task in frame._shutdown_handles
            if task._name == "adblab-shutdown-finalizer"
        ]
        assert len(finalizers) == 1
        assert finalizers[0].is_running()
        assert old_timer.is_alive()
        gate.release.set()
        assert finalizers[0].wait(3)
        assert len(finalizer_threads) == 1
        finalizer_threads[0].join(3)
        assert not finalizer_threads[0].is_alive()
        assert not old_timer.is_alive()
        assert not latest_timer.is_alive()
    finally:
        gate.release.set()
        for task in frame._shutdown_handles:
            task.wait(3)
        for thread in finalizer_threads:
            thread.join(3)
