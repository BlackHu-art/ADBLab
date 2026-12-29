"""从任务卡取消真实线程池上的模拟设备命令，校验执行许可和逐项终态。"""

import threading
from collections import Counter
from types import MethodType, SimpleNamespace
from unittest.mock import Mock

import pytest
from PySide6.QtCore import Qt, QThreadPool

from controllers.action_catalog import ACTION_SIGNALS
from core import exec as execution
from core.exec import CommandResult, CommandRunner
from gui.action_feedback import ActionFeedbackPresenter
from gui.main_frame import MainFrame
from gui.pages.tasks_page import TaskCenterPage
from models.adb_app import ADBApp
from services.devices.device_batch import DeviceBatchUseCase
from services.tasks.action_results import ActionResults
from services.tasks.operations import OperationState
from tests.test_phase2_install_batch_gate import _controller

pytestmark = pytest.mark.ui
_run_command = CommandRunner.run


@pytest.fixture
def batch_ui(qt_application, monkeypatch):
    """保留提交、线程投递和任务卡，隔离设备命令及主窗口全局资源。"""
    monkeypatch.setattr(CommandRunner, "run", Mock(side_effect=AssertionError("禁止设备命令")))
    controller = _controller()
    controller._build_handler_map()
    model = controller.app_model = ADBApp()
    model.thread_pool = QThreadPool()
    pools = (model.thread_pool, model.long_pool)
    model.command_finished.connect(
        controller._handle_async_response, Qt.ConnectionType.QueuedConnection,
    )
    controller.log_service.diagnostics.private_values = ()
    frame = SimpleNamespace(
        adb_controller=controller, _closing=False, log_service=controller.log_service,
        _device_metadata={}, _global_device_bar=SimpleNamespace(device_label=str),
    )
    page = TaskCenterPage(
        controller.operation_manager,
        stop_hook=lambda key: MainFrame._stop_operation_from_task_center(frame, key),
    )
    controller.action_results = ActionResults(page.present_action_result)
    presenter = SimpleNamespace(frame=frame)
    presenter.pending_request = MethodType(ActionFeedbackPresenter.pending_request, presenter)
    page.resize(820, 560)
    page.show()
    qt_application.processEvents()

    def submit(entry, targets, *args):
        spec = next(item for item in ACTION_SIGNALS.values() if item.key == entry)
        ActionFeedbackPresenter.dispatch(
            presenter, spec, getattr(controller, entry), (targets, *args),
        )
        return controller.action_results.recent()[0]

    try:
        yield controller, page, submit
    finally:
        for pool in pools:
            assert pool.waitForDone(5000)
        qt_application.processEvents()
        page.shutdown()
        page.close()
        page.deleteLater()


def _cancel_only_card(page, request, app):
    page.refresh()
    app.processEvents()
    key = f"action:{request.request_id}"
    assert set(page.table.rows) == {key}
    row = page.table.rows[key]
    assert row.cancel.isVisible() and row.cancel.isEnabled()
    row.cancel.click()
    assert not row.cancel.isEnabled()
    assert row.data.state == "正在取消"
    row.cancel.click()


@pytest.mark.parametrize("entry", [
    "batch_install_apk", "uninstall_apk", "clear_app_data", "restart_app",
])
@pytest.mark.parametrize("stop", ["cancel", "shutdown"])
def test_write_waiting_for_native_client_is_still_cancellable(
    batch_ui, qt_application, monkeypatch, entry, stop,
):
    """线程已获批次许可但原生客户端仍在排队时，设备尚未收到写命令。"""
    controller, page, submit = batch_ui
    model = controller.app_model
    waiting = threading.Event()
    acquire = execution.acquire_adb_client

    def acquire_client(*args, **kwargs):
        waiting.set()
        return acquire(*args, **kwargs)

    launch = Mock(return_value=SimpleNamespace(returncode=0, stdout="Success", stderr=""))
    monkeypatch.setattr(CommandRunner, "run", staticmethod(_run_command))
    monkeypatch.setattr(execution, "_adb_runtime", None)
    monkeypatch.setattr(execution, "resolve_command", list)
    monkeypatch.setattr(execution, "acquire_adb_client", acquire_client)
    monkeypatch.setattr(execution, "run_native", launch)
    monkeypatch.setattr(execution, "native_capture", Mock(side_effect=AssertionError))
    controller.apk_picker.select_many.return_value = ("demo.apk",)
    install = entry == "batch_install_apk"
    pool = model.long_pool if install else model.thread_pool
    args = () if install else ("com.example.demo",)
    with execution.adb_client_lock:
        request = submit(entry, ["target-a"], *args)
        assert waiting.wait(2)
        if stop == "shutdown":
            model.begin_shutdown()
        else:
            _cancel_only_card(page, request, qt_application)
        stopped_while_queued = pool.waitForDone(1200)
    assert pool.waitForDone(3000)
    qt_application.processEvents()
    launch.assert_not_called()
    assert stopped_while_queued
    result = controller.action_results.recent()[0]
    assert result.state == "cancelled" and result.items[0].state == "cancelled"
    assert controller.operation_manager.terminal(request.operation_ids[0]).state is (
        OperationState.CANCELLED
    )


@pytest.mark.parametrize("entry,kind", [
    ("uninstall_apk", "uninstall"), ("clear_app_data", "clear_data"),
    ("restart_app", "restart_app"), ("get_current_activity", "current_activity"),
])
def test_only_one_task_card_cancels_pending_device_commands(
    batch_ui, qt_application, entry, kind,
):
    controller, page, submit = batch_ui
    controller.cancel_install_batch = Mock()
    published_rows = []

    def publish(result):
        page.present_action_result(result)
        published_rows.append(tuple(page.table.rows))

    controller.action_results = ActionResults(publish)
    model = controller.app_model
    model.thread_pool.setMaxThreadCount(1)
    started, release = threading.Event(), threading.Event()
    commands = []

    def execute(argv, **_options):
        commands.append(argv)
        started.set()
        assert release.wait(5)
        return {"success": True, "output": "Success"}

    model._run = execute
    args = () if kind == "current_activity" else ("com.example.demo",)
    try:
        request = submit(entry, ["target-a", "target-b", "target-c"], *args)
        assert started.wait(3)
        operation_id = controller._batch_starts[kind].operation_id
        _cancel_only_card(page, request, qt_application)
        assert request.operation_ids == (operation_id,)
        assert all(keys == (f"action:{request.request_id}",) for keys in published_rows)
        controller.cancel_install_batch.assert_not_called()
        assert controller.operation_manager.get(operation_id).cancel_requested
    finally:
        release.set()
        assert model.thread_pool.waitForDone(5000)
    qt_application.processEvents()
    assert [command[2] for command in commands] == ["target-a"]
    result = controller.action_results.recent()[0]
    first = "cancelled" if kind in {"restart_app", "current_activity"} else "succeeded"
    assert {item.target: item.state for item in result.items} == {
        "target-a": first, "target-b": "cancelled", "target-c": "cancelled",
    }
    if kind == "restart_app":
        detail = next(item.detail for item in result.items if item.target == "target-a")
        assert "已停止" in detail and "手动" in detail
    terminal = controller.operation_manager.terminal(operation_id)
    assert terminal.state.value == result.state
    assert Counter(item.state.value for item in terminal.unit_results) == Counter(
        item.state for item in result.items
    )
    assert kind not in controller._batch_starts
    assert not any(
        call.args[0] == "ERROR" for call in controller.log_service.log.call_args_list
    )
    assert not page.allows_automatic_details(f"action:{result.request_id}")


def test_install_cancel_waits_for_started_commands_and_retains_their_outcomes(
    batch_ui, qt_application,
):
    controller, page, submit = batch_ui
    model = controller.app_model
    model.long_pool.setMaxThreadCount(5)
    paths = tuple(f"demo-{i}.apk" for i in range(7))
    controller.apk_picker.select_many.return_value = paths
    commands = []
    lock, ready, release = threading.Lock(), threading.Event(), threading.Event()

    def execute(argv, **fields):
        with lock:
            commands.append(argv[-1])
            if len(commands) == 5:
                ready.set()
        assert release.wait(5)
        if argv[-1] == paths[0]:
            return {**fields, "success": False, "error": "INSTALL_FAILED"}
        return {**fields, "success": True, "output": "Success"}

    model._run = execute
    try:
        request = submit("batch_install_apk", ["target-a"])
        assert ready.wait(3)
        operation_id, = request.operation_ids
        _cancel_only_card(page, request, qt_application)
        active = controller.operation_manager.get(operation_id)
        assert active is not None and active.cancel_requested
        assert controller.action_results.install_retry_labels(request.request_id) == ()
        controller.signals.operation_completed.emit.assert_not_called()
    finally:
        release.set()
        assert model.long_pool.waitForDone(5000)
    qt_application.processEvents()
    assert sorted(commands) == sorted(paths[:5])
    terminal = controller.operation_manager.terminal(operation_id)
    assert terminal.state is OperationState.PARTIAL
    assert Counter(item.state.value for item in terminal.unit_results) == {
        "succeeded": 4, "failed": 1, "cancelled": 2,
    }
    result = controller.action_results.recent()[0]
    assert result.state == "partial"
    assert {item.package_file: item.state for item in result.items} == {
        paths[0]: "failed", **dict.fromkeys(paths[1:5], "succeeded"),
        **dict.fromkeys(paths[5:], "cancelled"),
    }
    controller.signals.operation_completed.emit.assert_called_once()
    assert controller.action_results.install_retry_labels(request.request_id) == ()


def test_install_timeout_is_explicit_and_never_replayed(batch_ui, qt_application, monkeypatch):
    controller, _page, submit = batch_ui
    controller.apk_picker.select_many.return_value = ("demo.apk",)
    execute = Mock(return_value=CommandResult(False, outcome="timed_out", error="Timeout(120s)"))
    monkeypatch.setattr(CommandRunner, "run", execute)
    request = submit("batch_install_apk", ["target-a"])
    assert controller.app_model.long_pool.waitForDone(5000)
    qt_application.processEvents()
    store = controller.action_results
    result = store.recent()[0]
    assert result.state == "failed"
    assert "结果待确认" in result.items[0].detail
    assert "Timeout(120s)" in result.items[0].detail
    assert not store.install_retry_labels(request.request_id)
    assert store.retry_install(request.request_id, controller.retry_failed_install_batch) is None
    execute.assert_called_once()


def test_install_unconfirmed_native_cleanup_does_not_offer_retry(
    batch_ui, qt_application, monkeypatch,
):
    """客户端已收到写操作但清理未确认，保留清理错误且不能直接重复安装。"""
    from core import native_process
    from tests.test_native_command_scope import ControlledProcess

    controller, _, submit = batch_ui
    process = ControlledProcess()
    process.communicate_timeout = True
    process.exit_on_kill = False
    spawn = Mock(return_value=process)
    monkeypatch.setattr(CommandRunner, "run", staticmethod(_run_command))
    monkeypatch.setattr(execution, "_adb_runtime", None)
    monkeypatch.setattr(execution, "resolve_command", list)
    monkeypatch.setattr(native_process, "popen_native", spawn)
    controller.apk_picker.select_many.return_value = ("demo.apk",)
    store = controller.action_results
    try:
        request = submit("batch_install_apk", ["target-a"])
        assert controller.app_model.long_pool.waitForDone(3000)
        qt_application.processEvents()
        assert process.kill_count == 1 and process.poll() is None
        result = store.recent()[0]
        assert result.state == "failed"
        assert "尚未确认客户端退出" in result.items[0].detail
        assert "结果待确认" in result.items[0].detail
        assert not store.install_retry_labels(request.request_id)
        retry = store.retry_install(request.request_id, controller.retry_failed_install_batch)
        assert retry is None
        spawn.assert_called_once()
    finally:
        process.returncode = -9
        assert native_process.wait_for_native_cleanup(1)


def test_timeout_and_confirmed_failure_on_same_device_retry_only_confirmed_apk(
    batch_ui, qt_application, monkeypatch,
):
    controller, _page, submit = batch_ui
    controller.apk_picker.select_many.return_value = ("unknown.apk", "denied.apk")

    def execute(argv, **_options):
        if argv[-1] == "unknown.apk":
            return CommandResult(False, outcome="timed_out", error="Timeout(120s)")
        return CommandResult(False, error="INSTALL_FAILED")

    runner = Mock(side_effect=execute)
    monkeypatch.setattr(CommandRunner, "run", runner)
    request = submit("batch_install_apk", ["target-a"])
    assert controller.app_model.long_pool.waitForDone(5000)
    qt_application.processEvents()
    store = controller.action_results
    assert store.install_retry_labels(request.request_id) == ("target-a · denied.apk",)
    assert store.retry_install(request.request_id, controller.retry_failed_install_batch)
    assert controller.app_model.long_pool.waitForDone(5000)
    qt_application.processEvents()
    assert Counter(call.args[0][-1] for call in runner.call_args_list) == {
        "unknown.apk": 1, "denied.apk": 2,
    }


def test_old_worker_and_result_cannot_reuse_device_batch_generation(batch_ui):
    controller, _page, _submit = batch_ui
    model = controller.app_model
    commands, tasks, events = [], [], []
    model._run = lambda argv, **_: commands.append(argv) or {"success": True, "output": "ok"}
    model.thread_pool = SimpleNamespace(start=tasks.append)
    model.command_finished.disconnect(controller._handle_async_response)
    model.command_finished.connect(lambda method, result: events.append((method, result)))
    ids = iter(("same-id", "same-unit", "same-id", "same-unit"))
    controller.device_batches = DeviceBatchUseCase(
        controller.operation_manager, id_factory=lambda: next(ids),
    )
    controller.clear_app_data(["target-a"], "com.example.demo")
    first = controller._batch_starts["clear_data"]
    controller.device_batches.record_unit_result(
        first.units[0].unit_id, "target-a", False, cancelled=True,
    )
    controller.clear_app_data(["target-a"], "com.example.demo")
    second = controller._batch_starts["clear_data"]
    assert second.generation is not first.generation
    tasks[0].run()
    assert not commands
    controller._handle_async_response(*events[0])
    assert controller.operation_manager.get(second.operation_id).unit_results == ()
    tasks[1].run()
    controller._handle_async_response(*events[1])
    assert len(commands) == 1
    terminal = controller.operation_manager.terminal(second.operation_id)
    assert terminal.state is OperationState.SUCCEEDED


def test_install_completed_before_gui_delivery_is_not_reclassified_by_cancel(
    batch_ui, qt_application,
):
    controller, _page, submit = batch_ui
    controller.apk_picker.select_many.return_value = ("done.apk",)
    model = controller.app_model
    model._run = lambda _argv, **fields: {**fields, "success": True, "output": "Success"}
    request = submit("batch_install_apk", ["target-a"])
    operation_id, = request.operation_ids
    assert model.long_pool.waitForDone(5000)
    assert controller.cancel_install_batch(operation_id)
    assert controller.operation_manager.get(operation_id).cancel_requested
    qt_application.processEvents()
    result = controller.action_results.recent()[0]
    assert result.state == "succeeded" and result.items[0].state == "succeeded"
    assert controller.operation_manager.terminal(operation_id).state is OperationState.SUCCEEDED
    assert not controller.cancel_install_batch(operation_id)
