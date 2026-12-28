"""性能启动准备的事件循环、取消和资源归属回归。"""

import os
import threading
from concurrent.futures import CancelledError
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PySide6.QtCore import QTimer

from gui.dialogs.performance_launcher import PerformancePage
from services.mobileperf_runner import MobilePerfRunConfig, MobilePerfRunner
from tests.ui_geometry_helpers import wait_until

pytestmark = pytest.mark.ui


class ControlledRunner:
    """仅通过测试事件控制准备与停止，不启动设备命令或进程。"""

    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()
        self.running = False
        self.fail = False
        self.ignore_cancel_during_spawn = False
        self.calls = []
        self.stop_calls = []
        self.callbacks = []
        self.last_config = None
        self.last_exit_code = 0

    def start(self, config, *, on_log, on_finished, cancelled=lambda: False):
        self.calls.append((config, threading.get_ident()))
        self.callbacks.append((on_log, on_finished))
        self.last_config = config
        self.entered.set()
        assert self.release.wait(1), "test did not release startup"
        if cancelled() and not self.ignore_cancel_during_spawn:
            raise CancelledError
        if self.fail:
            raise OSError("synthetic startup failure")
        self.running = True

    def is_running(self):
        return self.running

    def has_active_resources(self):
        return self.running

    def is_current_run_complete(self):
        return not self.running

    def wait(self, timeout):
        return not self.running

    def stop(self):
        self.stop_calls.append(threading.get_ident())
        self.running = False

    def force_stop(self, timeout=0):
        self.stop()
        return True

    def latest_result_dir(self):
        return ""

    def latest_report_file(self, **_kwargs):
        return ""


@pytest.fixture
def start_page(qt_application, tmp_path):
    page = PerformancePage("synthetic-device", "com.example.synthetic")
    page.save_path_edit.setText(str(tmp_path))
    runner = ControlledRunner()
    page._runner = runner
    yield page, runner
    runner.release.set()
    runner.running = False
    page.request_dispose()
    wait_until(qt_application, lambda: page._dispose_ready_state)
    page.close()


@pytest.fixture
def default_output(qt_application, tmp_path, monkeypatch, isolated_app_settings):
    """替换仅作用于默认输出目录的访问，避免接触真实设备和用户目录。"""
    configured = str(tmp_path / "offline share ")
    isolated_app_settings.set("save_directory", configured)
    checks = []
    real_isdir = os.path.isdir

    def probe(path):
        if os.fspath(path) == configured:
            checks.append(threading.get_ident())
            return False
        return real_isdir(path)

    monkeypatch.setattr(os.path, "isdir", probe)
    page = PerformancePage("192.0.2.2:5555", "com.example.synthetic")
    runner = ControlledRunner()
    runner.release.set()
    page._runner = runner
    library = Mock()
    page._library_controller._library = library
    yield page, runner, configured, checks, library
    runner.running = False
    page.request_dispose()
    wait_until(qt_application, lambda: page._dispose_ready_state)
    page.close()


def test_default_output_probes_once_in_worker_and_archives_actual_base(
    default_output, qt_application, isolated_app_settings, tmp_path,
):
    page, runner, configured, checks, library = default_output
    displayed = Path(configured) / "mobileperf" / "192.0.2.2_5555"
    assert checks == []
    assert Path(page.save_path_edit.text()) == displayed
    assert Path(page.capture_run_parameters()["save_path"]) == displayed.parent
    assert checks == []
    isolated_app_settings.set("save_directory", str(tmp_path))
    page.start_mobileperf()
    wait_until(qt_application, lambda: page._status_state == "running")
    actual = Path.home() / "ADBLab" / "mobileperf" / "192.0.2.2_5555"
    assert checks == [runner.calls[0][1]] and checks[0] != threading.get_ident()
    assert Path(runner.last_config.save_path) == actual
    runner.running = False
    page._mark_runner_finished()
    archived = library.record_run.call_args.args[0].parameters
    assert archived["save_path"] == str(actual.parent)
    assert "device_id" not in archived
    assert isolated_app_settings.get("save_directory") == str(tmp_path)


@pytest.mark.parametrize("cancel", [False, True])
def test_cleared_output_freezes_latest_setting_and_remains_cancellable(
    default_output, qt_application, isolated_app_settings, monkeypatch, tmp_path, cancel,
):
    page, runner, _configured, _checks, library = default_output
    page.save_path_edit.clear()
    latest = str(tmp_path / "available ")
    isolated_app_settings.set("save_directory", latest)
    entered, release = threading.Event(), threading.Event()
    real_isdir = os.path.isdir
    caller = threading.get_ident()
    checked = []

    def slow_check(path):
        if os.fspath(path) == latest:
            checked.append(threading.get_ident())
            entered.set()
            assert release.wait(3)
            return True
        return real_isdir(path)

    monkeypatch.setattr(os.path, "isdir", slow_check)
    try:
        page.start_mobileperf()
        wait_until(qt_application, entered.is_set)
        pulse = threading.Event()
        QTimer.singleShot(0, pulse.set)
        wait_until(qt_application, pulse.is_set)
        assert not runner.calls and checked and caller not in checked
        isolated_app_settings.set("save_directory", str(tmp_path / "newer"))
        page.save_path_edit.setText("edited")
        if cancel:
            page.stop_mobileperf()
    finally:
        release.set()
    wait_until(qt_application, lambda: not page._run_controller.starting)
    assert len(checked) == 1
    assert page.save_path_edit.text() == "edited"
    if cancel:
        assert not runner.calls and page._status_state == "cancelled"
        assert library.record_run.call_args.args[0].state == "cancelled"
    else:
        assert runner.last_config.save_path == str(Path(latest) / "mobileperf" / "192.0.2.2_5555")
        assert runner.last_config.device_id == "192.0.2.2:5555"


@pytest.mark.parametrize("source", ["manual", "preset", "picker", "relative", "missing", "spaces"])
def test_explicit_output_never_falls_back_even_when_equal_to_displayed_default(
    default_output, qt_application, monkeypatch, source,
):
    page, runner, configured, checks, library = default_output
    base = Path(configured) / "mobileperf"
    explicit = str(base / page._device_tag())
    if source == "manual":
        page.save_path_edit.clear()
        page.save_path_edit.setText(explicit)
    elif source == "preset":
        page.apply_run_parameters({"save_path": explicit})
    elif source == "picker":
        real_isdir = os.path.isdir

        def forbid_direct_check(path):
            assert os.fspath(path) != explicit
            return real_isdir(path)

        def choose(_owner, _title, current):
            assert current == explicit
            return str(base)

        monkeypatch.setattr(os.path, "isdir", forbid_direct_check)
        monkeypatch.setattr(
            "gui.features.performance.page.QFileDialog.getExistingDirectory", choose,
        )
        page._pick_save_path()
    elif source == "relative":
        base = Path("relative") / "output"
        page.apply_run_parameters({"save_path": str(base)})
    elif source == "spaces":
        base = Path(configured) / " named directory "
        page.save_path_edit.setText(str(base))
    else:
        page.apply_run_parameters({"package": "com.example.changed"})
        base = Path.home() / "ADBLab" / "mobileperf"
    assert checks == []
    page.start_mobileperf()
    wait_until(qt_application, lambda: page._status_state == "running")
    assert runner.last_config.save_path == str(base / page._device_tag())
    assert checks == ([runner.calls[0][1]] if source == "missing" else [])
    runner.running = False
    page._mark_runner_finished()
    assert library.record_run.call_args.args[0].parameters["save_path"] == str(base)


def test_default_output_start_failure_cannot_archive_previous_run_path(
    default_output, qt_application, monkeypatch,
):
    page, runner, configured, _checks, library = default_output
    runner.last_config = MobilePerfRunConfig(save_path="old-run/path")
    monkeypatch.setattr(runner, "start", Mock(side_effect=OSError("failed before spawn")))
    page.start_mobileperf()
    wait_until(qt_application, lambda: page._status_state == "failed")
    record = library.record_run.call_args.args[0]
    assert record.state == "failed"
    assert record.parameters["save_path"] == str(Path(configured) / "mobileperf")
    assert not record.artifacts


@pytest.mark.parametrize("base", [" selected ", "  /external/mounted", ".", "   "])
def test_output_round_trip_matches_runner_root(
    default_output, qt_application, base, isolated_app_settings, tmp_path,
):
    page, runner, _, _, library = default_output
    isolated_app_settings.set("save_directory", str(tmp_path))
    page.save_path_edit.setText(base)
    page.start_mobileperf()
    wait_until(qt_application, lambda: page._status_state == "running")
    expected = Path(base) if base.strip() else tmp_path / "mobileperf"
    root = Path.home() / "ADBLab" / expected / page._device_tag()
    resolver = MobilePerfRunner()
    assert resolver.expected_result_root(runner.last_config) == str(root)
    runner.running = False
    page._mark_runner_finished()
    parameters = library.record_run.call_args.args[0].parameters
    assert parameters["save_path"] == str(expected)
    page.apply_run_parameters(parameters)
    assert resolver.expected_result_root(page.build_config()) == str(root)


def test_default_output_confirmation_does_not_update_another_run(default_output, qt_application):
    page, runner, _configured, _checks, _library = default_output
    runner.release.clear()
    try:
        page.start_mobileperf()
        wait_until(qt_application, runner.entered.is_set)
        controller = page._library_controller
        controller.begin(MobilePerfRunConfig(
            package="com.example.new", save_path=str(Path("new") / page._device_tag()),
        ))
        newer = controller._active
    finally:
        runner.release.set()
    wait_until(qt_application, lambda: page._status_state == "running")
    assert controller._active is newer
    assert newer.parameters["save_path"] == "new"


def test_default_output_retries_original_directory_after_reconnect(
    default_output, qt_application, monkeypatch,
):
    page, runner, configured, _checks, library = default_output
    page.start_mobileperf()
    wait_until(qt_application, lambda: page._status_state == "running")
    runner.running = False
    page._mark_runner_finished()
    original = Path(configured) / "mobileperf"
    assert library.record_run.call_args.args[0].parameters["save_path"] != str(original)
    real_isdir = os.path.isdir
    monkeypatch.setattr(
        os.path, "isdir", lambda path: os.fspath(path) == configured or real_isdir(path),
    )
    page.start_mobileperf()
    wait_until(qt_application, lambda: page._status_state == "running")
    assert Path(runner.last_config.save_path) == original / page._device_tag()
    runner.running = False
    page._mark_runner_finished()
    assert library.record_run.call_count == 2
    assert library.record_run.call_args.args[0].parameters["save_path"] == str(original)


def test_report_and_dispose_wait_for_current_readers(qt_application, tmp_path):
    """进程退出可重启，但本代结果和页面释放必须等双管道收尾。"""
    from tests.test_mobileperf_runner_concurrency import (
        _DelayedStream,
        _StoppableProcess,
        _TrackingProcessRunner,
    )

    stdout, stderr = _DelayedStream([]), _DelayedStream([])
    process = _StoppableProcess(stdout, stderr)
    runner = MobilePerfRunner(
        process_runner=_TrackingProcessRunner([process]), project_root=tmp_path,
    )
    page = PerformancePage("synthetic-device", "com.example.synthetic")
    page._runner = runner
    runner.start(MobilePerfRunConfig(save_path=str(tmp_path / "results")))
    context = runner._active_context
    assert context is not None
    page._runner_finished_handled = False
    page._configuration_locked = True
    registrations = []
    supervisor = SimpleNamespace(register=lambda _task_id, **fields: registrations.append(fields))
    try:
        assert stdout.started.wait(1) and stderr.started.wait(1)
        process.returncode = 0
        assert context.mode_done.wait(1)
        context.mode_thread.join(1)
        assert not runner.is_running()
        page._poll_runner()
        assert not page._runner_finished_handled
        assert page._configuration_locked
        page.register_shutdown_tasks(supervisor, owner_id="owner", task_prefix="perf")
        task = next(item for item in registrations if item["kind"] == "mobileperf_runner")
        assert task["is_running"]()
        assert not page.request_dispose()
        assert not page._dispose_ready_state
        stdout.release.set()
        stderr.release.set()
        assert runner.wait(2)
        wait_until(qt_application, lambda: page._dispose_ready_state)
    finally:
        stdout.release.set()
        stderr.release.set()
        runner.stop(timeout=1)
        page.request_dispose()
        wait_until(qt_application, lambda: page._dispose_ready_state)
        page.close()


@pytest.mark.parametrize("finishing_thread", ["stdout", "mode"])
def test_stop_notification_tail_restarts_poll_and_delivers_report(
    qt_application, tmp_path, finishing_thread,
):
    """停止通知先到但 reader 尚未返回时，轮询继续到本代实际退出。"""
    from tests.test_mobileperf_runner_concurrency import (
        _DelayedStream,
        _StoppableProcess,
        _TrackingProcessRunner,
    )

    stdout = _DelayedStream([])
    process = _StoppableProcess(stdout, None)
    runner = MobilePerfRunner(
        process_runner=_TrackingProcessRunner([process]), project_root=tmp_path,
    )
    page = PerformancePage("synthetic-device", "com.example.synthetic")
    page._runner = runner
    entered, release = threading.Event(), threading.Event()

    def finished_tail():
        page.runner_finished.emit()
        entered.set()
        assert release.wait(3), "测试未放行 reader 完成回调尾部"

    runner.start(
        MobilePerfRunConfig(save_path=str(tmp_path / "results")), on_finished=finished_tail,
    )
    context = runner._active_context
    assert context is not None
    page._runner_finished_handled = False
    page._set_running(True)
    page._stopping = True
    page._poll_timer.stop()
    try:
        assert stdout.started.wait(1)
        if finishing_thread == "stdout":
            process.returncode = 0
            assert context.mode_done.wait(1)
            context.mode_thread.join(1)
            assert not context.mode_thread.is_alive()
            stdout.release.set()
        else:
            stdout.release.set()
            assert context.stdout_done.wait(1)
            process.returncode = 0
        assert entered.wait(1)
        qt_application.processEvents()
        assert not page._runner_finished_handled
        assert page._configuration_locked
        assert page._stopping
        assert page._poll_timer.isActive(), "停止流程已停表，尾部等待必须恢复轮询"
        release.set()
        assert runner.wait(1)
        wait_until(qt_application, lambda: page._runner_finished_handled)
        assert not page._stopping
        assert not page._configuration_locked
        assert not page._poll_timer.isActive()
    finally:
        release.set()
        stdout.release.set()
        runner.stop(timeout=1)
        page.request_dispose()
        wait_until(qt_application, lambda: page._dispose_ready_state)
        page.close()


def test_slow_result_baseline_does_not_block_qt_heartbeat(monkeypatch, qt_application, tmp_path):
    page = PerformancePage("synthetic-device", "com.example.synthetic")
    page.save_path_edit.setText(str(tmp_path / "output"))
    runner = MobilePerfRunner(process_runner=Mock(), project_root=tmp_path)
    page._runner = runner
    entered, finished, release = threading.Event(), threading.Event(), threading.Event()
    heartbeat = []

    def baseline(_config):
        entered.set()
        release.wait(0.35)
        finished.set()
        raise OSError("synthetic directory failure")

    monkeypatch.setattr(runner, "_capture_result_baseline", baseline)
    timer = QTimer(page)
    timer.setInterval(10)
    timer.timeout.connect(lambda: heartbeat.append(entered.is_set() and not finished.is_set()))
    timer.start()
    try:
        page.start_mobileperf()
        wait_until(qt_application, lambda: bool(heartbeat))
        assert any(heartbeat), "启动目录扫描阻塞了 Qt 心跳"
        assert page._configuration_locked
        assert page._status_state == "starting"
    finally:
        release.set()
        timer.stop()
        page.request_dispose()
        wait_until(qt_application, lambda: page._dispose_ready_state)
        page.close()


def test_start_success_freezes_config_and_rejects_repeated_clicks(start_page, qt_application):
    page, runner = start_page
    main_thread = threading.get_ident()
    page.start_mobileperf()
    page.start_mobileperf()
    wait_until(qt_application, runner.entered.is_set)
    assert len(runner.calls) == 1
    assert runner.calls[0][1] != main_thread
    assert page._configuration_locked and page.stop_btn.isEnabled()
    assert page._status_state == "starting"
    assert page._run_started_at is None
    page.package_edit.setText("com.example.changed")
    runner.release.set()
    wait_until(qt_application, lambda: page._status_state == "running")
    assert runner.calls[0][0].package == "com.example.synthetic"
    assert page._run_started_at is not None


def test_start_failure_unlocks_and_finishes_once(start_page, qt_application, monkeypatch):
    page, runner = start_page
    runner.fail = True
    finish = Mock(wraps=page._library_controller.finish)
    monkeypatch.setattr(page._library_controller, "finish", finish)
    page.start_mobileperf()
    runner.release.set()
    wait_until(qt_application, lambda: page._status_state == "failed")
    assert not page._configuration_locked
    assert page.start_btn.isEnabled() and not page.stop_btn.isEnabled()
    assert finish.call_count == 1
    assert not runner.running


@pytest.mark.parametrize("reason", ["stop", "close", "deselect", "offline"])
def test_cancel_start_never_launches_after_context_is_revoked(start_page, qt_application, reason):
    page, runner = start_page
    page.start_mobileperf()
    wait_until(qt_application, runner.entered.is_set)
    if reason == "stop":
        page.stop_mobileperf()
    elif reason == "close":
        assert not page.request_dispose()
    elif reason == "deselect":
        page.set_device_selected(False)
    else:
        page.set_device_connected(False)
    assert page._configuration_locked
    assert not page.start_btn.isEnabled()
    runner.release.set()
    wait_until(qt_application, lambda: page._runner_finished_handled)
    assert not runner.running
    assert not runner.stop_calls
    if reason != "close":
        assert page._status_state == "cancelled"


def test_cancel_during_process_creation_stops_spawned_process_off_gui(start_page, qt_application):
    page, runner = start_page
    runner.ignore_cancel_during_spawn = True
    page.start_mobileperf()
    wait_until(qt_application, runner.entered.is_set)
    assert not page.request_dispose()
    runner.release.set()
    wait_until(qt_application, lambda: page._dispose_ready_state)
    assert runner.stop_calls == [runner.calls[0][1]]
    assert not runner.running


def test_old_run_callbacks_do_not_change_new_start(start_page, qt_application):
    page, runner = start_page
    runner.release.set()
    page.start_mobileperf()
    wait_until(qt_application, lambda: page._status_state == "running")
    old_log, old_finished = runner.callbacks[0]
    runner.running = False
    old_finished()
    wait_until(qt_application, lambda: not page._configuration_locked)
    runner.release.clear()
    page.start_mobileperf()
    wait_until(qt_application, lambda: len(runner.calls) == 2)
    old_log("obsolete output")
    old_finished()
    qt_application.processEvents()
    assert page._status_state == "starting"
    assert page._configuration_locked
    assert "obsolete output" not in "\n".join(page._pending_log_rows)


def test_real_runner_cancellation_after_baseline_never_spawns(
    monkeypatch, qt_application, tmp_path,
):
    page = PerformancePage("synthetic-device", "com.example.synthetic")
    page.save_path_edit.setText(str(tmp_path / "output"))
    processes = Mock()
    processes.start.side_effect = AssertionError("cancelled startup launched a process")
    runner = MobilePerfRunner(process_runner=processes, project_root=tmp_path)
    page._runner = runner
    entered, release = threading.Event(), threading.Event()

    def baseline(_config):
        entered.set()
        assert release.wait(1)

    monkeypatch.setattr(runner, "_capture_result_baseline", baseline)
    try:
        page.start_mobileperf()
        wait_until(qt_application, entered.is_set)
        page.stop_mobileperf()
        heartbeat = threading.Event()
        QTimer.singleShot(0, heartbeat.set)
        wait_until(qt_application, heartbeat.is_set)
        assert not release.is_set()
        release.set()
        wait_until(qt_application, lambda: page._runner_finished_handled)
        processes.start.assert_not_called()
        assert page._status_state == "cancelled"
    finally:
        release.set()
        page.request_dispose()
        wait_until(qt_application, lambda: page._dispose_ready_state)
        page.close()


def test_shutdown_registration_keeps_startup_until_cancelled_and_joined(start_page, qt_application):
    page, runner = start_page
    registrations = []
    supervisor = SimpleNamespace(register=lambda task_id, **fields: registrations.append(fields))
    page.start_mobileperf()
    wait_until(qt_application, runner.entered.is_set)
    page.register_shutdown_tasks(supervisor, owner_id="synthetic-owner", task_prefix="performance")
    task = next(item for item in registrations if item["kind"] == "performance_start_worker")
    task["request_stop"]()
    assert task["is_running"]()
    assert not task["wait"](0)
    assert not page.request_dispose()
    runner.release.set()
    wait_until(qt_application, lambda: page._dispose_ready_state)
    assert task["wait"](0.1)
    assert not task["is_running"]()
    assert not runner.running


def test_cancel_after_start_thread_returns_before_gui_completion(start_page, qt_application):
    page, runner = start_page
    page.start_mobileperf()
    worker = page._run_controller._start_worker
    runner.release.set()
    assert worker.wait(1000)
    assert runner.running
    page.stop_mobileperf()
    wait_until(qt_application, lambda: not page._configuration_locked)
    assert not runner.running
    assert len(runner.stop_calls) == 1
    assert page._status_state == "cancelled"


def test_shutdown_snapshot_stops_process_even_after_startup_handoff(start_page, qt_application):
    page, runner = start_page
    registrations = []
    supervisor = SimpleNamespace(register=lambda task_id, **fields: registrations.append(fields))
    page.start_mobileperf()
    wait_until(qt_application, runner.entered.is_set)
    page.register_shutdown_tasks(supervisor, owner_id="synthetic-owner", task_prefix="performance")
    task = next(item for item in registrations if item["kind"] == "performance_start_worker")
    runner.release.set()
    wait_until(qt_application, lambda: page._status_state == "running")
    task["request_stop"]()
    assert task["wait"](1)
    assert not task["is_running"]()
    assert not runner.running
    assert len(runner.stop_calls) == 1


def test_close_keeps_start_worker_until_actual_join(start_page, qt_application, monkeypatch):
    page, runner = start_page
    page.start_mobileperf()
    worker = page._run_controller._start_worker
    original_wait = worker.wait
    joined = threading.Event()
    monkeypatch.setattr(worker, "wait", lambda timeout: joined.is_set() and original_wait(timeout))
    try:
        runner.release.set()
        assert original_wait(1000)
        qt_application.processEvents()
        assert page._status_state == "starting"
        assert not page.request_dispose()
        assert not page._dispose_ready_state
        joined.set()
        wait_until(qt_application, lambda: page._dispose_ready_state)
        assert not runner.running
    finally:
        joined.set()


def test_navigation_package_supersedes_queued_probe(start_page, monkeypatch, qt_application):
    """导航传入的包名应优先于已排队的前台应用查询，采集仍需主动启动。"""
    from gui.features.performance.page import CurrentPackageWorker

    page, runner = start_page
    monkeypatch.setattr(
        CurrentPackageWorker, "run", lambda worker: worker.package_ready.emit("com.example.old"),
    )
    page.fetch_current_package()
    assert page._package_worker.wait(1000)
    page.activate({"package_name": "com.example.new"})
    wait_until(qt_application, lambda: page._package_worker is None)
    assert page.package_edit.text() == "com.example.new"
    assert not runner.calls
    assert page.get_package_btn.isEnabled() and page.package_feedback.isHidden()
    runner.release.set()
    page.start_mobileperf()
    wait_until(qt_application, lambda: page._status_state == "running")
    assert runner.calls[0][0].package == "com.example.new"


@pytest.mark.parametrize("closing", [False, True])
def test_stop_thread_creation_failure_retains_runner_and_allows_retry(
    start_page, monkeypatch, qt_application, closing,
):
    """停止线程无法启动时仍保留采集归属，关闭中自动重试，正常页面可手动重试。"""
    page, runner = start_page
    runner.release.set()
    page.start_mobileperf()
    wait_until(qt_application, lambda: page._status_state == "running")
    with monkeypatch.context() as patch:
        patch.setattr(threading.Thread, "start", Mock(side_effect=RuntimeError("no thread")))
        if closing:
            assert not page.request_dispose()
        else:
            page.stop_mobileperf()
    assert runner.running and not runner.stop_calls
    assert page._configuration_locked and not page.start_btn.isEnabled()
    if closing:
        wait_until(qt_application, lambda: page._dispose_ready_state)
    else:
        assert page.stop_btn.isEnabled() and page._poll_timer.isActive()
        assert not page._run_cancel_requested and not page._library_controller._active.cancelled
        page.stop_mobileperf()
        wait_until(qt_application, lambda: page._status_state == "cancelled")
        page.start_mobileperf()
        wait_until(qt_application, lambda: page._status_state == "running")
        assert len(runner.calls) == 2
    assert len(runner.stop_calls) == 1 and runner.stop_calls[0] != threading.get_ident()


def test_start_thread_creation_failure_restores_actions(start_page, monkeypatch):
    from gui.dialogs.performance_launcher_run import PerformanceStartWorker

    page, runner = start_page

    def fail_start(_worker):
        raise RuntimeError("synthetic QThread creation failure")

    monkeypatch.setattr(PerformanceStartWorker, "start", fail_start)
    page.start_mobileperf()
    assert not runner.calls
    assert page._status_state == "failed"
    assert not page._configuration_locked
    assert page.start_btn.isEnabled()


def test_cancel_before_start_worker_runs_does_not_call_runner(
    start_page, monkeypatch, qt_application,
):
    from gui.dialogs.performance_launcher_run import PerformanceStartWorker

    page, runner = start_page
    delayed = []
    original_start = PerformanceStartWorker.start
    monkeypatch.setattr(PerformanceStartWorker, "start", lambda worker: delayed.append(worker))
    page.start_mobileperf()
    page.stop_mobileperf()
    original_start(delayed[0])
    wait_until(qt_application, lambda: page._runner_finished_handled)
    assert not runner.calls
    assert page._status_state == "cancelled"


def test_cancelled_spawn_preserves_report_created_during_stop(
    start_page, qt_application, monkeypatch, tmp_path,
):
    from tests.test_performance_library import _Library

    page, runner = start_page
    library = _Library()
    page.set_run_library(library)
    report = tmp_path / "summary_synthetic.xlsx"
    report.write_bytes(b"synthetic partial report")
    monkeypatch.setattr(runner, "latest_result_dir", lambda: str(tmp_path))
    monkeypatch.setattr(runner, "latest_report_file", lambda **_kwargs: str(report))
    runner.ignore_cancel_during_spawn = True
    page.start_mobileperf()
    wait_until(qt_application, runner.entered.is_set)
    assert not page.request_dispose()
    runner.release.set()
    wait_until(qt_application, lambda: page._dispose_ready_state)
    assert len(library.records) == 1
    assert library.records[0].state == "cancelled"
    assert str(report) in {artifact.path for artifact in library.records[0].artifacts}
