"""验证媒体职责归位后的旧入口、注册和完整协议链。"""

import os
import threading
from collections import Counter
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from controllers import ADBController
from controllers._base import _ADBControllerBase
from controllers._media import ADBMediaMixin
from controllers.action_catalog import ACTION_SIGNALS
from models.adb_advanced import ADBAdvanced
from services.screen_record import ScreenRecordUseCase
from services.tasks.action_results import ActionEnvelope
from services.tasks.envelope import OperationMetadata
from services.tasks.operations import OperationManager, OperationState

MEDIA_HANDLERS = {
    "start_screen_record": "_process_start_screen_record_result",
    "stop_screen_record": "_process_stop_screen_record_result",
    "pull_recorded_video": "_process_pull_recorded_video_result",
    "dumpsys_meminfo": "_process_dumpsys_meminfo_result",
    "dumpsys_cpuinfo": "_process_dumpsys_cpuinfo_result",
    "dumpsys_battery": "_process_dumpsys_battery_result",
    "top_snapshot": "_process_top_snapshot_result",
    "gfxinfo": "_process_gfxinfo_result",
    "wakelocks": "_process_wakelocks_result",
    "netstats_detail": "_process_netstats_detail_result",
    "battery_set_level": "_process_battery_set_level_result",
    "battery_set_status": "_process_battery_set_status_result",
    "battery_reset": "_process_battery_reset_result",
    "logcat_filtered": "_process_logcat_filtered_result",
    "list_processes": "_process_list_processes_result",
    "kill_process": "_process_kill_process_result",
    "get_device_uptime": "_process_get_device_uptime_result",
}


def _uninitialized(klass):
    controller = klass.__new__(klass)
    controller.log_service = Mock()
    return controller


@pytest.fixture
def recording_controller(isolated_app_settings, qt_application):
    """保留真实命令信封和结果分派，受控队列与假进程阻断一切设备调用。"""
    factory = Mock()
    model = factory.return_value.advanced_model = ADBAdvanced()
    model.thread_pool = Mock()
    model._record_pool = Mock()
    model._rec_procs = Mock()
    model._rec_procs.start.return_value = SimpleNamespace(pid=123, poll=lambda: 0)
    blocked = model._run = Mock(side_effect=AssertionError("No device commands expected"))
    controller = ADBController(
        Mock(), load_device_history=False, model_factory=factory,
        apk_picker=Mock(), device_lifecycle=Mock(),
    )
    try:
        yield controller
    finally:
        controller.action_results.close()
        controller.executor.shutdown(wait=True, cancel_futures=True)
        blocked.assert_not_called()


def _record_action(controller, devices, batch, *, stop=False):
    signal = "stop_screen_record_batch_requested" if stop else "screen_record_batch_requested"
    handler = controller.stop_screen_record if stop else controller.start_screen_record
    controller.action_results.run(
        ACTION_SIGNALS[signal], tuple(devices), lambda: handler(devices, batch_id=batch),
    )


def _worker(task):
    thread = threading.Thread(target=task.run)
    thread.start()
    return thread


def _complete(thread, app):
    thread.join(2)
    assert not thread.is_alive()
    app.processEvents()


def test_recording_uses_current_output_directory_and_preserves_running_owner(
    recording_controller, qt_application,
    isolated_app_settings, monkeypatch, tmp_path,
):
    """新任务读取最新目录，在途录屏仍交付到启动时的目录。"""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    first, second, fallback = tmp_path / "first", tmp_path / "second", tmp_path / "ADBLab"
    first.mkdir()
    second.mkdir()
    controller = recording_controller
    model = controller.advanced_model

    def start(device, expected):
        _record_action(controller, [device], device)
        _complete(_worker(model.thread_pool.start.call_args.args[0]), qt_application)
        info = controller.screen_records.active(device)
        assert info["save_dir"] == str(expected) and info["batch_id"] == device
        pull = model._record_pool.start.call_args.args[0]
        assert pull.args == (device, info["remote_path"], str(expected), info["filename"])
        assert pull.kwargs["batch_id"] == device
        assert expected.is_dir()

    isolated_app_settings.set("save_directory", str(first))
    start("before", first)
    isolated_app_settings.set("save_directory", str(second))
    start("after", second)
    isolated_app_settings.reset(deferred=True)
    start("reset", fallback)
    external = tmp_path / "external"
    isolated_app_settings.set("save_directory", str(external))
    start("offline", fallback)
    external.mkdir()
    start("reconnected", external)
    assert controller.screen_records.active("before")["save_dir"] == str(first)
    assert controller.screen_records.active("after")["save_dir"] == str(second)


def test_recording_resolves_frozen_directory_once_off_gui_and_reuses_it_for_retry(
    recording_controller, qt_application, isolated_app_settings, tmp_path, monkeypatch,
):
    controller = recording_controller
    model = controller.advanced_model
    folder = tmp_path / "recordings"
    folder.mkdir()
    isolated_app_settings.set("save_directory", str(folder))
    original = os.path.isdir
    probes = []

    def isdir(path):
        if path == str(folder):
            probes.append(threading.get_ident())
        return original(path)

    monkeypatch.setattr(os.path, "isdir", isdir)
    _record_action(controller, ["a", "b"], "batch")
    assert not probes
    isolated_app_settings.set("save_directory", str(tmp_path))
    queued = model.thread_pool.start.call_args_list
    assert len(queued) == 2
    threads = [_worker(call.args[0]) for call in queued]
    for thread in threads:
        _complete(thread, qt_application)
    assert len(probes) == 1 and probes[0] != threading.get_ident()
    assert model._rec_procs.start.call_count == 2
    assert model._record_pool.start.call_count == 2
    for call in list(model._record_pool.start.call_args_list):
        pull = call.args[0]
        assert pull.args[2] == str(folder)
        failed = {"success": False, "retryable": True, "error": "mock failure",
                  "device_ip": pull.args[0], "batch_id": "batch"}
        controller._handle_async_response(
            "pull_recorded_video_async", ActionEnvelope(failed, pull.action_job),
        )
        controller.stop_screen_record([pull.args[0]], "batch")
        retry = model._record_pool.start.call_args.args[0]
        assert retry is not pull and retry.args == pull.args
        assert retry.kwargs["batch_id"] == "batch"
    assert model._record_pool.start.call_count == 4 and len(probes) == 1


@pytest.mark.parametrize("action", ["stop", "shutdown", "failed"])
def test_recording_directory_blocked_does_not_start_after_cancel_or_strand_batch(
    recording_controller, qt_application, monkeypatch, action, tmp_path,
):
    controller = recording_controller
    model = controller.advanced_model
    finished = []
    controller.signals.record_target_finished.connect(lambda *target: finished.append(target))
    entered, release = threading.Event(), threading.Event()
    private = str(tmp_path / "sensitive-folder")

    def slow(_configured):
        entered.set()
        assert release.wait(3)
        if action == "failed":
            raise PermissionError(private)
        return str(tmp_path)

    monkeypatch.setattr("services.media_directory.resolve_save_directory", slow)
    _record_action(controller, ["a", "b"], "batch")
    jobs = model.thread_pool.start.call_args_list
    first = _worker(jobs[0].args[0])
    second = None
    try:
        assert entered.wait(1)
        second = _worker(jobs[1].args[0])
        if action == "stop":
            _record_action(controller, ["a", "b"], "batch", stop=True)
            controller.stop_screen_record(["a", "b"], "batch")
            assert len(jobs) == 2
        elif action == "shutdown":
            model.begin_shutdown()
        if action != "failed":
            _complete(second, qt_application)
            assert finished == [("batch", "b")]
            assert first.is_alive()
    finally:
        release.set()
        _complete(first, qt_application)
        if second is not None:
            _complete(second, qt_application)
    model._rec_procs.start.assert_not_called()
    model._record_pool.start.assert_not_called()
    assert sorted(finished) == [("batch", "a"), ("batch", "b")]
    assert not controller.screen_records.active_devices()
    assert not any(controller.screen_records.stop_requested(ip, "batch") for ip in ("a", "b"))
    results = {row.spec.key: row for row in controller.action_results.recent()}
    assert private not in str(results)
    assert results["start_screen_record"].state == ("failed" if action == "failed" else "cancelled")
    if action == "stop":
        assert results["stop_screen_record"].state == "succeeded"
        assert len(results["stop_screen_record"].items) == 2


def test_recording_queued_cancel_is_final_and_next_batch_starts(
    recording_controller, qt_application, monkeypatch,
):
    controller = recording_controller
    model = controller.advanced_model
    probe = Mock(return_value="mock-output")
    monkeypatch.setattr("services.media_directory.resolve_save_directory", probe)
    _record_action(controller, ["a"], "queued")
    controller.stop_screen_record(["a"], "old")
    _record_action(controller, ["a"], "queued", stop=True)
    assert model.thread_pool.start.call_count == 1
    _complete(_worker(model.thread_pool.start.call_args.args[0]), qt_application)
    probe.assert_not_called()
    model._rec_procs.start.assert_not_called()
    assert controller.screen_records.active("a") is None

    _record_action(controller, ["a"], "next")
    _complete(_worker(model.thread_pool.start.call_args.args[0]), qt_application)
    assert model._rec_procs.start.call_count == 1
    assert controller.screen_records.active("a")["batch_id"] == "next"
    probe.assert_called_once()


@pytest.mark.parametrize("fail", [True, False])
def test_recording_stop_during_process_creation_never_blocks_or_waits_on_failed_start(
    recording_controller, qt_application, fail, tmp_path,
):
    controller = recording_controller
    model = controller.advanced_model
    entered, release = threading.Event(), threading.Event()
    private = str(tmp_path / "private" / "adb")
    timed_out = []

    def create(*_args, **_kwargs):
        entered.set()
        if not release.wait(2):
            timed_out.append(True)
        if fail:
            raise OSError(private)
        return SimpleNamespace(pid=123, poll=lambda: 0)

    model._rec_procs.start.side_effect = create
    model._shutdown_started.wait = Mock(side_effect=AssertionError("unexpected registration wait"))
    _record_action(controller, ["a"], "batch")
    jobs = model.thread_pool.start.call_args_list
    first = _worker(jobs[0].args[0])
    stop = None
    try:
        assert entered.wait(1)
        _record_action(controller, ["a"], "batch", stop=True)
        controller.stop_screen_record(["a"], "batch")
        assert len(jobs) == 2 and first.is_alive()
        stop = _worker(jobs[1].args[0])
    finally:
        release.set()
        _complete(first, qt_application)
        if stop is not None:
            _complete(stop, qt_application)
    assert not timed_out
    model._shutdown_started.wait.assert_not_called()
    results = {row.spec.key: row for row in controller.action_results.recent()}
    assert private not in str(results)
    for action in ("start_screen_record", "stop_screen_record"):
        assert results[action].state == ("failed" if fail else "succeeded")
    if fail:
        assert controller.screen_records.active("a") is None
        model._record_pool.start.assert_not_called()
    else:
        assert controller.screen_records.active("a")["batch_id"] == "batch"
        assert model._record_pool.start.call_count == 1
        assert model._record_pool.start.call_args.args[0].kwargs["batch_id"] == "batch"


def test_recording_submission_rejection_releases_devices_once(recording_controller, tmp_path):
    controller = recording_controller
    model = controller.advanced_model
    private = str(tmp_path / "private")
    model.thread_pool.start.side_effect = RuntimeError(private)
    finished = []
    controller.signals.record_target_finished.connect(lambda *target: finished.append(target))
    _record_action(controller, ["a", "b"], "batch")
    assert finished == [("batch", "a"), ("batch", "b")]
    assert not controller.screen_records.active_devices()
    assert controller.action_results.recent()[0].state == "failed"
    assert private not in str(controller.action_results.recent())


@pytest.mark.parametrize("next_action", ["new", "retry"])
def test_recording_late_stop_preserves_failed_save_until_user_decides(
    recording_controller, qt_application, monkeypatch, next_action,
):
    """设备自然结束后，保存失败可以先于已提交的停止回执抵达。"""
    controller = recording_controller
    model = controller.advanced_model
    retryable = []
    controller.signals.record_target_retryable.connect(lambda *target: retryable.append(target))
    _record_action(controller, ["a"], "batch")
    _complete(_worker(model.thread_pool.start.call_args.args[0]), qt_application)
    first_save = model._record_pool.start.call_args.args[0]
    _record_action(controller, ["a"], "batch", stop=True)
    stop = model.thread_pool.start.call_args.args[0]
    with monkeypatch.context() as disk:
        disk.setattr("models.adb_advanced.tempfile.mkstemp", Mock(side_effect=PermissionError))
        _complete(_worker(first_save), qt_application)
    assert retryable == [("batch", "a")]
    _complete(_worker(stop), qt_application)
    assert model._record_pool.start.call_count == 1
    assert controller.screen_records.is_stop_succeeded("a", "batch")
    assert controller.screen_records.active("a")["retryable"]
    assert {r.spec.key: r.state for r in controller.action_results.recent()} == {
        "start_screen_record": "succeeded",
        "save_recording:batch:a": "failed",
        "stop_screen_record": "succeeded",
    }
    if next_action == "new":
        _record_action(controller, ["a"], "new")
        _complete(_worker(model.thread_pool.start.call_args.args[0]), qt_application)
        assert model._record_sessions["a"].batch_id == "new"
        assert model._rec_procs.start.call_count == 2
    else:
        controller.stop_screen_record(["a"], "batch")
        controller.stop_screen_record(["a"], "batch")
        assert model._record_pool.start.call_args.args[0].args == first_save.args
        assert model._rec_procs.start.call_count == 1
    assert model._record_pool.start.call_count == 2


@pytest.mark.parametrize("next_action", ["new", "retry"])
def test_recording_save_rejection_keeps_stop_until_verified_then_allows_recovery(
    recording_controller, qt_application, tmp_path, next_action,
):
    controller = recording_controller
    model = controller.advanced_model
    private = str(tmp_path / "private location")
    model._record_pool.start.side_effect = RuntimeError(private)
    finished, retryable = [], []
    controller.signals.record_target_finished.connect(lambda *target: finished.append(target))
    controller.signals.record_target_retryable.connect(lambda *target: retryable.append(target))
    _record_action(controller, ["a"], "batch")
    _complete(_worker(model.thread_pool.start.call_args.args[0]), qt_application)
    info = controller.screen_records.active("a")
    assert info and not info.get("retryable") and not info.get("pull_submitted")
    assert not retryable and not finished
    assert model._record_pool.start.call_count == 1
    results = {row.spec.key: row for row in controller.action_results.recent()}
    assert private not in str(results)
    assert results["start_screen_record"].state == "succeeded"
    assert results["save_recording:batch:a"].state == "failed"

    _record_action(controller, ["a"], "batch", stop=True)
    controller.stop_screen_record(["a"], "batch")
    assert model.thread_pool.start.call_count == 2
    _complete(_worker(model.thread_pool.start.call_args.args[0]), qt_application)
    assert model._record_pool.start.call_count == 2
    assert not finished and retryable == [("batch", "a")]
    assert controller.screen_records.active("a")["retryable"]
    assert private not in str(controller.action_results.recent())
    assert next(r for r in controller.action_results.recent()
                if r.spec.key == "stop_screen_record").state == "succeeded"
    model._record_pool.start.side_effect = None
    if next_action == "new":
        _record_action(controller, ["a"], "new")
        _complete(_worker(model.thread_pool.start.call_args.args[0]), qt_application)
        assert model._rec_procs.start.call_count == 2
        assert model._record_sessions["a"].batch_id == "new"
    else:
        _record_action(controller, ["a"], "batch", stop=True)
        controller.stop_screen_record(["a"], "batch")
        assert model._rec_procs.start.call_count == 1
        assert model._record_pool.start.call_args.args[0].args[1] == info["remote_path"]
    assert model._record_pool.start.call_count == 3


@pytest.mark.parametrize("immediate", [False, True])
def test_recording_rejected_save_and_failed_stop_release_only_exited_process(
    recording_controller, qt_application, monkeypatch, immediate,
):
    controller = recording_controller
    model = controller.advanced_model
    model._record_pool.start.side_effect = RuntimeError("rejected")
    exited = threading.Event()
    if immediate:
        model._rec_procs.stop.side_effect = lambda _key: exited.set()
    model._rec_procs.start.return_value.poll = lambda: 1 if exited.is_set() else None
    attempt = Mock(return_value={"success": False, "error": "failed stop"})
    monkeypatch.setattr(model, "_run", attempt)
    finished = []
    controller.signals.record_target_finished.connect(lambda *target: finished.append(target))
    _record_action(controller, ["a"], "batch")
    _complete(_worker(model.thread_pool.start.call_args.args[0]), qt_application)
    _record_action(controller, ["a"], "batch", stop=True)
    _complete(_worker(model.thread_pool.start.call_args.args[0]), qt_application)
    if not immediate:
        assert not finished and controller.screen_records.active("a")
        exited.set()
        _record_action(controller, ["a"], "batch", stop=True)
        _complete(_worker(model.thread_pool.start.call_args.args[0]), qt_application)
    assert finished == [("batch", "a")]
    assert controller.screen_records.active("a") is None
    assert attempt.call_count == 1 and model._record_pool.start.call_count == 1
    assert all(r.state == "failed" for r in controller.action_results.recent()
               if r.spec.key == "stop_screen_record")
    assert "a" not in model._record_sessions


def test_media_facade_routes_each_registered_result_once():
    controller = _uninitialized(ADBMediaMixin)
    for name in (*MEDIA_HANDLERS.values(), "_process_screenshot_operation_result"):
        setattr(controller, name, Mock())
    controller._build_handler_map()
    assert set(controller._handler_map) == set(MEDIA_HANDLERS)
    assert set(controller._operation_handler_map) == {"take_screenshot"}
    payload, metadata = object(), object()
    for key, name in MEDIA_HANDLERS.items():
        controller._handler_map[key](payload)
        getattr(controller, name).assert_called_once_with(payload)
    controller._operation_handler_map["take_screenshot"](payload, metadata)
    controller._process_screenshot_operation_result.assert_called_once_with(payload, metadata)
    controller.log_service.log.assert_not_called()


def test_full_controller_keeps_media_and_install_registration_without_collisions():
    from controllers.media.diagnostics import ADBDiagnosticsMixin
    from controllers.media.recording import ADBRecordingMixin
    from controllers.media.screenshot import ADBScreenshotMixin

    controller = _uninitialized(ADBController)
    controller._build_handler_map()
    for key, name in MEDIA_HANDLERS.items():
        handler = controller._handler_map[key]
        assert handler.__self__ is controller
        assert handler.__func__ is getattr(ADBMediaMixin, name)
    assert set(controller._operation_handler_map) == {"take_screenshot", "install_apk"}
    for key, name in {
        "take_screenshot": "_process_screenshot_operation_result",
        "install_apk": "_process_install_operation_result",
    }.items():
        assert controller._operation_handler_map[key] == getattr(controller, name)
    for table in ("_handlers", "_operation_handlers"):
        counts = Counter(
            key for klass in ADBController.__mro__ for key in klass.__dict__.get(table, {})
        )
        assert set(counts.values()) == {1}
        assert table not in ADBMediaMixin.__dict__
    mro = ADBController.__mro__
    offset = mro.index(ADBMediaMixin)
    assert mro[offset + 1:offset + 4] == (
        ADBScreenshotMixin, ADBRecordingMixin, ADBDiagnosticsMixin,
    )
    assert mro.count(_ADBControllerBase) == 1
    for klass in (ADBMediaMixin, ADBScreenshotMixin, ADBRecordingMixin, ADBDiagnosticsMixin):
        assert "__init__" not in klass.__dict__
    controller.log_service.log.assert_not_called()


@pytest.mark.parametrize(
    "kind,op_type,method,metadata_kind,generation,claimed,expected",
    [
        ("screenshot", "take_screenshot", "take_screenshot", "screenshot", "none", False, False),
        ("screenshot", "take_screenshot", "take_screenshot", "screenshot", "same", False, True),
        ("screenshot", "take_screenshot", "take_screenshot", "screenshot", "same", True, False),
        ("install", "install_apk", "install_apk", "install", "same", True, True),
        ("install", "install_apk", "install_apk", "install", "other", True, False),
        ("screenshot", "take_screenshot", "wrong", "screenshot", "same", False, False),
        ("screenshot", "take_screenshot", "take_screenshot", "generic", "same", False, False),
        ("screenshot", "take_screenshot", "take_screenshot", "screenshot", "other", False, False),
        ("generic", "generic", "generic", "generic", "none", False, True),
    ],
)
def test_screenshot_protocol_still_reaches_install_and_base(
    kind, op_type, method, metadata_kind, generation, claimed, expected,
):
    controller = _uninitialized(ADBController)
    controller.operation_manager = OperationManager()
    snapshot = controller.operation_manager.begin(kind)
    tokens = {"none": None, "same": snapshot.generation_token, "other": object()}
    metadata = OperationMetadata(
        1, snapshot.operation_id, metadata_kind, method, "task-1",
        generation_token=tokens[generation],
    )
    assert controller._operation_metadata_matches(
        op_type, metadata, snapshot, object() if claimed else None,
    ) is expected


@pytest.mark.parametrize("kind", ["screenshot", "install", "batch_install", "generic"])
def test_protocol_failure_reaches_correct_terminal_owner(kind):
    controller = _uninitialized(ADBController)
    controller.operation_manager = OperationManager()
    snapshot = controller.operation_manager.begin(kind)
    screenshot_terminal, owner, install_terminal = object(), object(), object()
    controller._fail_screenshot_operation = Mock(return_value=screenshot_terminal)
    controller.install_batch_use_case = SimpleNamespace(
        fail_snapshot=Mock(return_value=(True, owner, install_terminal)),
    )
    controller._publish_install_terminal = Mock()
    terminal = controller._fail_operation_protocol(snapshot, "invalid protocol")
    if kind == "screenshot":
        assert terminal is screenshot_terminal
        controller._fail_screenshot_operation.assert_called_once_with(
            snapshot.operation_id, "invalid protocol",
            expected_generation=snapshot.generation_token,
        )
    else:
        controller._fail_screenshot_operation.assert_not_called()
    if kind in {"install", "batch_install"}:
        assert terminal is install_terminal
        controller.install_batch_use_case.fail_snapshot.assert_called_once_with(
            snapshot, "invalid protocol",
        )
        controller._publish_install_terminal.assert_called_once_with(install_terminal, owner)
    else:
        controller.install_batch_use_case.fail_snapshot.assert_not_called()
        controller._publish_install_terminal.assert_not_called()
    if kind == "generic":
        assert terminal.state is OperationState.FAILED
        assert terminal.operation_id == snapshot.operation_id
        assert terminal.generation_token is snapshot.generation_token
        assert terminal.message == "invalid protocol"
        assert controller.operation_manager.get(snapshot.operation_id) is None
    else:
        assert controller.operation_manager.get(snapshot.operation_id) == snapshot


@pytest.mark.parametrize("entry", ["old", "new"])
def test_new_screenshot_owner_preserves_old_entry_delivery(entry):
    if entry == "new":
        from controllers.media.screenshot import ADBScreenshotMixin
        klass = ADBScreenshotMixin
    else:
        klass = ADBMediaMixin
    controller = _uninitialized(klass)
    controller.signals = Mock()
    controller._emit_screenshot_batch(["", "image.png"])
    controller.signals.screenshot_batch_ready.emit.assert_called_once_with(["image.png"])
    controller._shutting_down = True
    controller._emit_screenshot_batch(["late.png"])
    controller.signals.screenshot_batch_ready.emit.assert_called_once_with(["image.png"])


@pytest.mark.parametrize("entry", ["old", "new"])
@pytest.mark.parametrize("batch_id", ["", "batch-1"])
def test_recording_owner_submits_deduplicated_capture_with_batch_identity(
    entry, batch_id, tmp_path,
):
    if entry == "new":
        from controllers.media.recording import ADBRecordingMixin
        klass = ADBRecordingMixin
    else:
        klass = ADBMediaMixin
    controller = _uninitialized(klass)
    controller.screen_records = ScreenRecordUseCase()
    controller.advanced_model = Mock()
    controller.signals = Mock()
    controller._require_devices = lambda *_args: True
    controller._settings = {"save_directory": str(tmp_path)}
    controller._emit_operation = Mock()
    controller.start_screen_record(["mock-device", "mock-device"], 30, batch_id)
    active = controller.screen_records.active("mock-device")
    assert active is not None
    if batch_id:
        assert active["batch_id"] == batch_id
    else:
        assert len(active["batch_id"]) == 32
        assert all(char in "0123456789abcdef" for char in active["batch_id"])
    controller.advanced_model.start_screen_record_async.assert_called_once_with(
        "mock-device", str(tmp_path), 30, batch_id=active["batch_id"],
        launch=active["launch"],
        _result_context={"device_ip": "mock-device", "batch_id": active["batch_id"]},
    )
    controller._emit_operation.assert_not_called()


@pytest.mark.parametrize("entry", ["old", "new"])
def test_new_recording_owner_preserves_old_entry_retry(entry, tmp_path):
    if entry == "new":
        from controllers.media.recording import ADBRecordingMixin
        klass = ADBRecordingMixin
    else:
        klass = ADBMediaMixin
    records = ScreenRecordUseCase()
    assert records.start("mock-device", "batch-1", str(tmp_path), 30)
    records.mark_started("mock-device", "batch-1", "/sdcard/owned.mp4", "owned.mp4")
    assert records.mark_pull_submitted("mock-device", "batch-1")
    controller = SimpleNamespace(
        screen_records=records, advanced_model=Mock(), _require_devices=lambda *_args: True,
        _emit_operation=Mock(), signals=Mock(),
    )
    failed = {
        "device_ip": "mock-device", "batch_id": "batch-1", "success": False, "retryable": True,
    }
    klass._process_pull_recorded_video_result(controller, failed)
    controller.signals.record_target_retryable.emit.assert_called_once_with(
        "batch-1", "mock-device",
    )
    controller.signals.record_target_finished.emit.assert_not_called()
    controller.signals.record_finished.emit.assert_not_called()
    klass.stop_screen_record(controller, ["mock-device"], "batch-1")
    klass.stop_screen_record(controller, ["mock-device"], "batch-1")
    controller.advanced_model.stop_screen_record_async.assert_not_called()
    controller.advanced_model.pull_recorded_video_async.assert_called_once_with(
        "mock-device", "/sdcard/owned.mp4", str(tmp_path), "owned.mp4", batch_id="batch-1",
    )
    klass._process_pull_recorded_video_result(controller, {
        **failed, "success": True, "local_path": str(tmp_path / "owned.mp4"),
    })
    assert records.active("mock-device") is None
    controller.signals.record_target_finished.emit.assert_called_once_with("batch-1", "mock-device")
    controller.signals.record_finished.emit.assert_called_once_with()


@pytest.mark.parametrize("entry", ["old", "new"])
def test_new_diagnostics_owner_preserves_old_entry_admission(entry):
    if entry == "new":
        from controllers.media.diagnostics import ADBDiagnosticsMixin
        klass = ADBDiagnosticsMixin
    else:
        klass = ADBMediaMixin
    controller = SimpleNamespace(
        advanced_model=Mock(), _require_devices=lambda *_args: True, _emit_operation=Mock(),
    )
    klass.kill_process(controller, ["mock-device", "other-device"], "1234")
    klass.kill_process(controller, ["mock-device"], "²")
    controller.advanced_model.kill_process_async.assert_not_called()
    klass.kill_process(controller, ["mock-device"], "1234")
    controller.advanced_model.kill_process_async.assert_called_once_with("mock-device", "1234")
    klass.gfxinfo(controller, ["mock-device"], "invalid;package")
    controller.advanced_model.gfxinfo_async.assert_not_called()
    klass.battery_set(controller, ["mock-device"], "level", "101")
    controller.advanced_model.battery_set_level_async.assert_not_called()
    assert [call.args[:2] for call in controller._emit_operation.call_args_list] == [
        ("kill_process", False), ("kill_process", False),
        ("gfxinfo", False), ("battery_set", False),
    ]
