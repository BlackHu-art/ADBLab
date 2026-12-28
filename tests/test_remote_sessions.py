"""验证 Remote 逐台启动、追加、取消与逐台操作的用户可观察行为。"""

import io
import os
import queue
import threading
import time
from collections import Counter
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest
from PySide6.QtCore import QThread
from PySide6.QtTest import QSignalSpy
from PySide6.QtWidgets import QComboBox, QLabel

from gui.panels.side_panel import SidePanel
from services.remote.types import ScrcpyLaunchPlan
from tests.mirror_hub_helpers import device_cards, mirror_hub, mount_mirror_hub, select_targets


def _wait(app, predicate, timeout=2):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        threading.Event().wait(0.002)
    return bool(predicate())


def _session_summary(remote):
    lines = remote._status_label.accessibleDescription().splitlines()
    return lines[0].removeprefix("状态：")


@pytest.mark.parametrize("tool", ["adb", "server (portable)", "icon (portable)"])
def test_scrcpy_tool_discovery_logs_remove_derived_runtime_paths(remote_session, tool):
    remote, _service = remote_session
    message = f"DEBUG: Using {tool}: C:\\private-runtime\\nested\\tool.exe"
    assert remote._redact_remote_diagnostic(message) == f"DEBUG: Using {tool}: <path>"


class _Pipe:
    def __init__(self, lines):
        self.lines = lines
        self.closed = False

    def __iter__(self):
        return iter(self.lines.get, None)

    def close(self):
        self.closed = True


class _Process:
    def __init__(self):
        self.returncode = None
        self.lines = queue.Queue()
        self.output_lines = queue.Queue()
        self.stderr = _Pipe(self.lines)
        self.stdout = _Pipe(self.output_lines)

    def poll(self):
        return self.returncode

    def finish(self, code=0):
        self.returncode = code
        self.lines.put(None)
        self.output_lines.put(None)


class _Service:
    def __init__(self):
        self.gates = {}
        self.failures = set()
        self.prepared = []
        self.configs = []
        self.started = []
        self.start_threads = []
        self.processes = {}
        self.keys = {}
        self.stopped = []
        self.cleanup_pending = set()
        self.lock = threading.Lock()
        self.inflight = 0
        self.max_inflight = 0

    def resolve_executable(self):
        return "scrcpy.exe"

    def build_launch_plan(self, config, *, cancelled):
        def check():
            if cancelled():
                raise InterruptedError("cancelled")

        if config.batch is not None:
            config = config.batch.prepare_recording(config, check)
        with self.lock:
            self.prepared.append(config.device)
            self.configs.append(config)
            self.inflight += 1
            self.max_inflight = max(self.max_inflight, self.inflight)
        try:
            gate = self.gates.get(config.device)
            while gate is not None and not gate.wait(0.002):
                if cancelled():
                    raise InterruptedError("cancelled")
            if cancelled():
                raise InterruptedError("cancelled")
            if config.device in self.failures:
                raise OSError("synthetic preflight failure")
            return ScrcpyLaunchPlan(
                args=["scrcpy", "-s", config.device], device_info="1080x2400", version="3.3",
                record_path=config.record_path,
            )
        finally:
            with self.lock:
                self.inflight -= 1

    def start(self, key, args):
        device = args[2]
        process = _Process()
        self.started.append(device)
        self.start_threads.append(QThread.currentThread())
        self.processes[device] = process
        self.keys[key] = process
        return process

    def start_plan(self, key, plan):
        return self.start(key, plan.args)

    def stop(self, key, timeout=2):
        self.stopped.append(key)
        process = self.keys.get(key)
        if process is not None:
            process.finish()

    def request_stop(self, key):
        self.stop(key)
        return True

    def is_active(self, key):
        process = self.keys.get(key)
        return key in self.cleanup_pending or (process is not None and process.poll() is None)

    def parse_fps(self, _line):
        return ""


@pytest.fixture
def remote_session(monkeypatch, qt_application, tmp_path, isolated_app_settings):
    adb = tmp_path / "adb.exe"
    adb.touch()
    service = _Service()
    monkeypatch.setattr("gui.panels.remote_panel.ScrcpyService", lambda: service)
    monkeypatch.setattr("gui.panels.remote_panel.ADBBridge", lambda: Mock(
        path=str(adb), input_sessions_running=Mock(return_value=False),
        force_stop_input_sessions=Mock(return_value=False),
    ))
    monkeypatch.setattr("gui.panels.remote_panel.RemoteControlService", lambda _adb: Mock())
    monkeypatch.setattr("gui.panels.remote_panel.RemoteInputEngine", lambda: Mock())
    monkeypatch.setattr("gui.panels.remote_panel.os.path.isfile", lambda _path: True)
    side = SidePanel()
    remote = side._ensure_tab_loaded(2)
    mount_mirror_hub(remote)
    try:
        yield remote, service
    finally:
        remote.shutdown()
        for gate in service.gates.values():
            gate.set()
        for process in service.processes.values():
            process.finish()
        assert remote._remote_input_shutdown.wait(2)
        assert _wait(qt_application, lambda: not service.inflight)
        side.close()


def test_encoding_is_read_only_and_saved_codec_cannot_override_auto(remote_session):
    remote, _service = remote_session
    remote._settings.set("scrcpy_codec", "h265")
    assert remote.reload_from_settings()
    assert isinstance(remote.codec, QLabel)
    assert not isinstance(remote.codec, QComboBox)
    assert not hasattr(remote, "chk_hw_encoder")
    assert remote._scrcpy_config("scrcpy.exe", "fixture-device").codec == "auto"
    assert remote._settings.get("scrcpy_codec") == "h265"


def test_start_shortcut_opens_selector_when_empty_and_publishes_stable_operations(remote_session):
    remote, _service = remote_session
    selected = QSignalSpy(remote.device_selection_requested)
    changed = QSignalSpy(remote.device_operations_changed)
    select_targets(remote, [])
    assert not device_cards(remote)
    remote._start_scrcpy()
    assert selected.count() == 1
    select_targets(remote, ["first", "second"])
    assert all(row.remote_button.isEnabled() for row in device_cards(remote).values())
    before = changed.count()
    remote.update_action_states()
    assert changed.count() == before


def test_launch_bar_locks_preparation_and_reports_partial_failure(remote_session, qt_application):
    remote, service = remote_session
    gate = service.gates["slow"] = threading.Event()
    service.failures.add("failed")
    select_targets(remote, ["slow", "fast", "failed"])
    remote._start_scrcpy()
    assert _wait(qt_application, lambda: "fast" in service.started)
    assert remote.is_mirror_selection_locked()
    assert all(not row.selection.isEnabled() for row in device_cards(remote).values())
    assert remote.btn_stop.isEnabled()
    active = sum(op.retain for op in remote.device_operations().values())
    assert remote.btn_stop.text() == f"停止全部 {active} 台"
    remote._on_scrcpy_output(service.processes["fast"], "INFO: Texture: 1080x2400")
    assert "镜像中 1 台" in _session_summary(remote)
    gate.set()
    assert _wait(qt_application, lambda: remote._launch_worker is None)
    assert not remote.is_mirror_selection_locked()
    assert device_cards(remote)["failed"].remote_button.isEnabled()
    assert remote.btn_stop.text() == "停止全部 2 台"
    assert "失败 1 台" in _session_summary(remote)
    assert remote.btn_mirror_diagnostics.isVisibleTo(remote.mirror_controls)
    assert remote.device_operations()["failed"].action == "retry"
    assert remote.device_operations()["fast"].status == "镜像中"


def test_starting_one_selected_row_never_starts_its_neighbor(remote_session, qt_application):
    remote, service = remote_session
    select_targets(remote, ["first", "second"])
    row = device_cards(remote)["second"]
    row.remote_button.click()
    assert _wait(qt_application, lambda: service.started == ["second"])
    remote.request_device_operation("second", "start")
    remote.request_device_operation("third", "start")
    select_targets(remote, ["second"])
    remote.request_device_operation("first", "start")
    assert service.prepared == ["second"]
    assert row.remote_button.text() == "停止投屏"


def test_row_operation_revalidates_selection_and_keeps_stop_ownership(
    remote_session, qt_application,
):
    remote, service = remote_session
    select_targets(remote, ["first"])
    device_cards(remote)["first"].remote_button.click()
    assert _wait(qt_application, lambda: service.started == ["first"])
    select_targets(remote, [])
    operation = remote.device_operations()["first"]
    assert operation.action == "stop" and operation.enabled and operation.retain
    remote.request_device_operation("first", "retry")
    assert service.started == ["first"]
    remote.request_device_operation("first", "stop")
    assert _wait(qt_application, lambda: not remote._device_sessions["first"].resource_owned)
    assert not remote.device_operations()["first"].enabled
    remote.request_device_operation("first", "retry")
    assert service.started == ["first"]


def test_single_stop_pending_keeps_owned_session_visible(remote_session, qt_application):
    remote, service = remote_session
    select_targets(remote, ["first"])
    device_cards(remote)["first"].remote_button.click()
    assert _wait(qt_application, lambda: service.started == ["first"])
    entered, release = threading.Event(), threading.Event()
    original_stop = service.stop

    def stop(key, timeout=2):
        entered.set()
        assert release.wait(2)
        original_stop(key, timeout)

    service.stop = stop
    try:
        remote.request_device_operation("first", "stop")
        assert _wait(qt_application, entered.is_set)
        assert _session_summary(remote) == "正在停止… 1 台"
        assert device_cards(remote)["first"].mirror_status.text() == "正在停止…"
        assert not device_cards(remote)["first"].remote_button.isEnabled()
        assert not remote.btn_stop.isEnabled()
        assert remote.device_operations()["first"].retain
        assert not remote.device_operations()["first"].enabled
        release.set()
        assert _wait(qt_application, lambda: remote._session_state == remote._SESSION_IDLE)
        assert _session_summary(remote) == "待启动 1 台"
    finally:
        release.set()


def test_encoding_display_keeps_each_device_detection(remote_session, qt_application):
    remote, service = remote_session
    build = service.build_launch_plan

    def prepare(config, **kwargs):
        plan = build(config, **kwargs)
        return replace(
            plan, codec="h264" if config.device == "one" else "h265",
            encoder=f"c2.fixture.{config.device}.encoder", encoder_kind="hw",
        )

    service.build_launch_plan = prepare
    select_targets(remote, ["one", "two"])
    remote._start_scrcpy()
    assert _wait(qt_application, lambda: len(service.started) == 2)
    assert remote.codec.text() == "自动视频编码"
    assert "H.264" in remote.codec.toolTip() and "H.265" in remote.codec.toolTip()
    assert "c2.fixture.one.encoder" in remote.codec.toolTip()
    assert "c2.fixture.two.encoder" in remote.codec.toolTip()
    assert all(not dial.isEnabled() for dial in remote.parameter_dials.values())
    assert remote.codec.accessibleDescription() == remote.codec.toolTip()
    select_targets(remote, [])
    assert remote.codec.text() == "自动视频编码"
    assert "启动时" in remote.codec.accessibleDescription()
    assert "c2.fixture" not in remote.codec.toolTip()
    assert remote.codec.accessibleDescription() == remote.codec.toolTip()


def test_fast_device_starts_before_slow_preflight_finishes_in_gui(remote_session, qt_application):
    remote, service = remote_session
    gate = service.gates["slow"] = threading.Event()
    select_targets(remote, ["slow", "fast"])
    remote._start_scrcpy()
    assert _wait(qt_application, lambda: "fast" in service.started)
    assert not gate.is_set()
    assert service.started == ["fast"]
    assert service.start_threads == [qt_application.thread()]


def test_compact_header_tracks_readiness_and_keeps_stop_after_deselection(
    remote_session, qt_application,
):
    remote, service = remote_session
    select_targets(remote, [])
    assert _session_summary(remote) == "未选设备"
    assert not device_cards(remote)
    assert "选择" in remote._mirror_hint.text()

    select_targets(remote, ["private-device"])
    device_cards(remote)["private-device"].remote_button.click()
    assert _wait(qt_application, lambda: "private-device" in service.started)
    assert _session_summary(remote) == "连接中 1 台"
    assert remote.btn_stop.text() == "停止全部"
    row = device_cards(remote)["private-device"]
    assert "private-device" not in row.accessibleName()
    assert not row.isHidden() and not row.remote_button.isHidden()
    remote._on_scrcpy_output(service.processes["private-device"], "INFO: Texture: 1080x2400")
    assert _session_summary(remote) == "镜像中 1 台"
    assert remote.btn_stop.text() == "停止全部"

    select_targets(remote, [])
    assert remote.btn_stop.isEnabled()
    assert row._mirror_action == "stop"
    assert not row.selection.isChecked() and row.remote_button.isEnabled()
    assert _session_summary(remote) == "镜像中 1 台"


def test_compact_failure_details_collapse_when_retry_begins(remote_session, qt_application):
    remote, service = remote_session
    service.failures.add("private-device")
    select_targets(remote, ["private-device"])
    device_cards(remote)["private-device"].remote_button.click()
    assert _wait(qt_application, lambda: (
        remote._device_sessions["private-device"].state == "failed"
        and remote._launch_worker is None
    ))
    assert "失败" in _session_summary(remote)
    assert device_cards(remote)["private-device"]._mirror_action == "retry"
    assert not remote._mirror_hint.isHidden() and remote._mirror_hint.text()
    assert not remote.btn_mirror_diagnostics.isHidden()
    assert remote._mirror_diagnostic_label.isHidden()
    remote.btn_mirror_diagnostics.click()
    assert not remote._mirror_diagnostic_label.isHidden()
    assert remote._mirror_diagnostic_label.text()
    assert "private-device" not in remote._mirror_diagnostic_label.text()

    service.failures.clear()
    device_cards(remote)["private-device"].remote_button.click()
    assert remote.btn_mirror_diagnostics.isHidden()
    assert remote._mirror_diagnostic_label.isHidden()
    assert _wait(qt_application, lambda: "private-device" in service.started)


def test_icon_warning_does_not_replace_real_mirror_readiness(remote_session, qt_application):
    remote, service = remote_session
    select_targets(remote, ["first"])
    device_cards(remote)["first"].remote_button.click()
    assert _wait(qt_application, lambda: "first" in service.started)
    process = service.processes["first"]
    remote._on_scrcpy_output(process, "ERROR: [FFmpeg] Invalid PNG signature")
    remote._on_scrcpy_output(process, "ERROR: Could not load icon")
    assert _session_summary(remote) == "连接中 1 台"
    assert remote.btn_mirror_diagnostics.isHidden()
    remote._on_scrcpy_output(process, "INFO: Texture: 470x1024")
    assert _session_summary(remote) == "镜像中 1 台"
    assert remote.btn_mirror_diagnostics.isHidden()


def test_configuration_failure_after_stopped_session_remains_visible(
    remote_session, qt_application, monkeypatch,
):
    remote, service = remote_session
    select_targets(remote, ["first"])
    device_cards(remote)["first"].remote_button.click()
    assert _wait(qt_application, lambda: service.started == ["first"])
    remote.btn_stop.click()
    assert _wait(qt_application, lambda: remote._session_state == remote._SESSION_IDLE)
    assert remote._device_sessions["first"].state == "stopped"

    monkeypatch.setattr(remote, "_scrcpy_config", Mock(side_effect=ValueError("invalid config")))
    device_cards(remote)["first"].remote_button.click()
    assert "失败" in _session_summary(remote)
    assert device_cards(remote)["first"].remote_button.isEnabled()
    assert not remote._mirror_hint.isHidden() and remote._mirror_hint.text()
    select_targets(remote, ["second"])
    assert _session_summary(remote) == "待启动 1 台"
    assert remote.btn_mirror_diagnostics.isHidden()


def test_cancelled_new_target_does_not_inherit_an_unselected_failure(
    remote_session, qt_application,
):
    remote, service = remote_session
    service.failures.add("first")
    select_targets(remote, ["first"])
    device_cards(remote)["first"].remote_button.click()
    assert _wait(qt_application, lambda: (
        remote._device_sessions["first"].state == "failed" and remote._launch_worker is None
    ))

    service.gates["second"] = threading.Event()
    select_targets(remote, ["second"])
    device_cards(remote)["second"].remote_button.click()
    assert _wait(qt_application, lambda: "second" in service.prepared)
    remote.btn_stop.click()
    assert _wait(qt_application, lambda: remote._session_state == remote._SESSION_IDLE)
    assert remote._device_sessions["first"].state == "failed"
    assert remote._device_sessions["second"].state == "stopped"
    assert _session_summary(remote) == "待启动 1 台"
    assert remote.btn_mirror_diagnostics.isHidden()
    assert device_cards(remote)["second"]._mirror_action == "start"


def test_preflight_limits_parallelism_to_three_devices(remote_session, qt_application):
    remote, service = remote_session
    devices = [f"device-{index}" for index in range(6)]
    for device in devices:
        service.gates[device] = threading.Event()
    select_targets(remote, devices)
    remote._start_scrcpy()
    assert _wait(qt_application, lambda: service.inflight == 3)
    assert len(service.prepared) == 3
    for gate in service.gates.values():
        gate.set()
    assert _wait(qt_application, lambda: len(service.started) == 6)
    assert service.max_inflight == 3


@pytest.mark.parametrize("record_only", [False, True])
def test_recording_directory_prepared_once_in_background_and_frozen(
    remote_session, qt_application, monkeypatch, tmp_path, record_only,
):
    remote, service = remote_session
    selected = tmp_path / "private-recording"
    selected.mkdir()
    remote._settings.set("save_directory", str(selected))
    remote.chk_record.setChecked(True)
    remote.chk_noplayback.setChecked(record_only)
    select_targets(remote, ["first", "second", "third"])
    entered, release = threading.Event(), threading.Event()
    gates = service.gates["first"] = threading.Event()
    calls = []
    mkdir, exists = os.makedirs, os.path.lexists

    def prepare(path, *args, **kwargs):
        if path == str(selected):
            calls.append(("mkdir", QThread.currentThread() is qt_application.thread()))
            entered.set()
            if QThread.currentThread() is not qt_application.thread():
                assert release.wait(3)
        return mkdir(path, *args, **kwargs)

    def check(path):
        if str(path).startswith(str(selected)) and str(path).endswith(".mp4"):
            calls.append(("file", QThread.currentThread() is qt_application.thread()))
        return exists(path)

    monkeypatch.setattr(os, "makedirs", prepare)
    monkeypatch.setattr(os.path, "lexists", check)
    try:
        remote._start_scrcpy()
        assert entered.wait(1)
        assert calls == [("mkdir", False)]
        assert not service.prepared
        originals = {key: item.config for key, item in remote._device_sessions.items()}
        remote._settings.set("save_directory", str(tmp_path / "replacement"))
        release.set()
        assert _wait(qt_application, lambda: "third" in service.started)
        gates.set()
        assert _wait(qt_application, lambda: len(service.started) == 3)
        assert Counter(calls) == {("mkdir", False): 1, ("file", False): 3}
        assert all(item.config is originals[key] for key, item in remote._device_sessions.items())
        paths = {item.device: Path(item.record_path) for item in service.configs}
        assert len(set(paths.values())) == 3
        for device, path in paths.items():
            assert path.parent == selected and path.name.startswith(f"scrcpy_{device}_")
            assert path.suffix == ".mp4"
            assert "private-recording" not in remote._redact_remote_diagnostic(str(path))
        assert all(config.no_window is record_only for config in service.configs)
        assert remote.record_path.toolTip() == paths["third"].as_posix()
        assert remote.record_path.accessibleDescription() == paths["third"].as_posix()
    finally:
        release.set()
        gates.set()


def test_cancel_recording_preparation_before_directory_returns(
    remote_session, qt_application, monkeypatch, tmp_path,
):
    remote, service = remote_session
    target = tmp_path / "slow-output"
    target.mkdir()
    remote._settings.set("save_directory", str(target))
    remote.chk_record.setChecked(True)
    select_targets(remote, ["first"])
    entered, release = threading.Event(), threading.Event()
    check = os.path.isdir
    mkdir = Mock(wraps=os.makedirs)

    def delayed(path):
        if path == str(target):
            entered.set()
            if QThread.currentThread() is not qt_application.thread():
                assert release.wait(3)
        return check(path)

    monkeypatch.setattr(os.path, "isdir", delayed)
    monkeypatch.setattr(os, "makedirs", mkdir)
    try:
        remote._start_scrcpy()
        assert entered.wait(1)
        remote._stop_scrcpy()
        assert not service.prepared
        assert remote._launch_worker is not None
        release.set()
        assert _wait(qt_application, lambda: remote._session_state == remote._SESSION_IDLE)
        assert not service.started and not service.prepared
        assert not any(call.args[0] == str(target) for call in mkdir.call_args_list)
        assert str(target) not in remote.record_path.toolTip()
    finally:
        release.set()


@pytest.mark.parametrize("stage", ["directory", "tools"])
def test_cancelled_peers_release_worker_slots_during_blocked_batch_preflight(
    remote_session, qt_application, monkeypatch, tmp_path, stage,
):
    """另一批已提交的设备应能使用被取消的名额，无需等待旧目录返回。"""
    from services.remote import ScrcpyService

    remote, service = remote_session
    entered, release = threading.Event(), threading.Event()
    slow = tmp_path / "slow"
    slow.mkdir()
    remote._settings.set("save_directory", str(slow))
    remote.chk_record.setChecked(True)
    check = os.path.isdir

    def delayed(path):
        if path == str(slow):
            entered.set()
            assert release.wait(4)
        return check(path)

    if stage == "directory":
        monkeypatch.setattr(os.path, "isdir", delayed)
    else:
        original = service.build_launch_plan
        launcher = ScrcpyService()
        monkeypatch.setattr(launcher, "resolve_executable", lambda: str(tmp_path / "scrcpy"))

        def prepare(config, *, cancelled):
            if config.device != "new":
                def slow_tools():
                    entered.set()
                    assert release.wait(4)
                    return config.adb, launcher.resolve_executable(), "3.3"
                config.batch.tools(slow_tools, lambda: launcher._check_budget(None, cancelled))
            return original(config, cancelled=cancelled)

        monkeypatch.setattr(service, "build_launch_plan", prepare)
    try:
        select_targets(remote, ["one", "two", "three", "new"])
        remote._scrcpy_controller._start_scrcpy(["one", "two", "three"])
        assert entered.wait(1)
        worker = remote._launch_worker
        assert worker._queue_lock.acquire(timeout=0.2)
        worker._queue_lock.release()
        remote._settings.set("save_directory", str(tmp_path))
        remote._scrcpy_controller._start_scrcpy(["new"])
        for device in ("one", "two", "three"):
            remote._stop_device_scrcpy(device)
        assert _wait(qt_application, lambda: service.started == ["new"])
        assert remote._launch_worker is worker
        assert Path(service.configs[-1].record_path).parent == tmp_path
        release.set()
        assert _wait(qt_application, lambda: not remote._launch_worker)
        assert service.started == ["new"]
    finally:
        release.set()


def test_record_directory_failure_is_redacted_and_does_not_poison_next_batch(
    remote_session, qt_application, monkeypatch, tmp_path,
):
    remote, service = remote_session
    private = tmp_path / "private-folder"
    private.mkdir()
    remote._settings.set("save_directory", str(private))
    remote.chk_record.setChecked(True)
    select_targets(remote, ["one", "two"])
    messages = []
    remote.signals.log_message.connect(lambda _level, msg: messages.append(msg))
    mkdir = os.makedirs
    calls = []

    def denied(path, **kwargs):
        if path == str(private):
            calls.append(path)
            raise PermissionError(f"no access to {path}")
        return mkdir(path, **kwargs)

    monkeypatch.setattr(os, "makedirs", denied)
    remote._start_scrcpy()
    assert _wait(qt_application, lambda: not remote._launch_worker)
    assert calls == [str(private)] and not service.started
    assert all(s.error_type == "record_directory" for s in remote._device_sessions.values())
    assert "保存目录" in remote._mirror_diagnostic_label.text()
    assert all("private-folder" not in msg for msg in messages)
    monkeypatch.setattr(os, "makedirs", mkdir)
    remote._start_scrcpy()
    assert _wait(qt_application, lambda: len(service.started) == 2)


@pytest.mark.parametrize("cancel", [False, True])
def test_retry_with_cached_missing_client_replaces_old_directory_failure(
    remote_session, qt_application, monkeypatch, tmp_path, cancel,
):
    """已知客户端缺失仍是一轮独立重试，旧目录错误和迟到回调不能占据设备行。"""
    from core.adb_bridge import ADBBridge
    from services.remote import ScrcpyService
    from utils.adb_resolver import FrozenAdbClient

    remote, service = remote_session
    remote._settings.set("save_directory", str(tmp_path))
    remote.chk_record.setChecked(True)
    select_targets(remote, ["first"])
    button = device_cards(remote)["first"].remote_button
    messages = []
    remote._feedback_received.connect(lambda _level, message: messages.append(message))
    with monkeypatch.context() as denied:
        denied.setattr(
            "services.remote.scrcpy_batch.resolve_save_directory",
            Mock(side_effect=PermissionError(str(tmp_path))),
        )
        button.click()
        assert _wait(qt_application, lambda: remote._launch_worker is None)
    previous = remote._device_sessions["first"]
    assert previous.error_type == "record_directory"
    assert "保存目录" in remote.device_operations()["first"].detail

    bridge = ADBBridge()
    launcher = ScrcpyService(command_runner=Mock())
    resolve = Mock()
    entered, release = threading.Event(), threading.Event()
    require = launcher.require_client
    gui = threading.get_ident()
    checks = []

    def check_client(path):
        checks.append((path, threading.get_ident() == gui))
        entered.set()
        assert release.wait(3)
        return require(path)

    with monkeypatch.context() as missing:
        missing.setattr(bridge, "freeze_client", lambda: FrozenAdbClient(None))
        missing.setattr(remote, "_adb", bridge)
        missing.setattr(launcher, "require_client", check_client)
        missing.setattr(launcher, "resolve_executable", resolve)
        missing.setattr(service, "build_launch_plan", launcher.build_launch_plan)
        try:
            button.click()
            current = remote._device_sessions["first"]
            assert current is not previous and current.task_revision > previous.task_revision
            assert entered.wait(1)
            remote._on_device_plan_failed(previous.config, "record_directory")
            assert current.state == "preparing"
            if cancel:
                button.click()
        finally:
            release.set()
        assert _wait(qt_application, lambda: remote._launch_worker is None)
    assert checks == [(None, False)]
    resolve.assert_not_called()
    launcher.command_runner.run.assert_not_called()
    assert not service.started
    assert all(str(tmp_path) not in message for message in messages)
    if cancel:
        assert current.state == "stopped"
        assert not any("ADB 客户端" in message for message in messages)
    else:
        assert current.error_type == "adb_unavailable"
        assert "ADB 客户端" in remote.device_operations()["first"].detail
        assert "ADB 客户端" in remote._mirror_diagnostic_label.text()
        assert "保存目录" not in remote._mirror_diagnostic_label.text()
    button.click()
    assert _wait(qt_application, lambda: service.started == ["first"])


def test_failed_recording_only_retains_path_while_previous_recording_is_active(
    remote_session, qt_application, tmp_path,
):
    remote, service = remote_session
    remote._settings.set("save_directory", str(tmp_path))
    remote.chk_record.setChecked(True)
    select_targets(remote, ["first", "second"])
    remote._scrcpy_controller._start_scrcpy(["first"])
    assert _wait(qt_application, lambda: service.started == ["first"] and not remote._launch_worker)
    old = remote.record_path.toolTip()
    assert old.endswith(".mp4")
    service.failures.add("second")
    remote._scrcpy_controller._start_scrcpy(["second"])
    assert _wait(qt_application, lambda: not remote._launch_worker)
    assert remote.record_path.toolTip() == old
    remote._stop_scrcpy()
    assert _wait(qt_application, lambda: remote._session_state == remote._SESSION_IDLE)
    remote._scrcpy_controller._start_scrcpy(["second"])
    assert _wait(qt_application, lambda: not remote._launch_worker)
    assert remote._device_sessions["second"].state == "failed"
    assert remote.record_path.text() == remote.record_path.accessibleDescription()
    assert remote.record_path.text() == remote.record_path.toolTip() == "开始镜像时创建录屏文件"


def test_new_recording_batch_keeps_path_when_old_worker_is_finishing(
    remote_session, qt_application, tmp_path,
):
    remote, service = remote_session
    first, second = tmp_path / "archive", tmp_path / "new"
    first.mkdir()
    second.mkdir()
    remote._settings.set("save_directory", str(first))
    remote.chk_record.setChecked(True)
    select_targets(remote, ["first", "second"])
    remote._scrcpy_controller._start_scrcpy(["first"])
    previous = remote._launch_worker
    assert previous.wait(2000)
    # finished 已发出但尚未回到 GUI，追加必须交接给下一位 worker。
    remote._settings.set("save_directory", str(second))
    remote._scrcpy_controller._start_scrcpy(["second"])
    queued = remote._device_sessions["second"].config
    assert remote._pending_launch_configs[0] is queued
    remote._settings.set("save_directory", str(first))
    assert _wait(qt_application, lambda: not remote._launch_worker)
    assert service.started == ["first", "second"]
    assert remote._device_sessions["second"].config is queued
    assert Path(remote._record_path).parent == second
    first_plan = remote._device_sessions["first"].launch_plan
    assert Path(first_plan.record_path).parent == first
    remote._on_device_plan_ready(replace(queued), first_plan)
    assert Path(remote._record_path).parent == second
    assert len(service.started) == 2


def test_append_uses_frozen_configuration_without_restarting_existing_device(
    remote_session, qt_application,
):
    remote, service = remote_session
    select_targets(remote, ["first"])
    remote._start_scrcpy()
    assert _wait(qt_application, lambda: service.started == ["first"])
    first_process = service.processes["first"]
    assert not remote.parameter_dials["fps"].isEnabled()
    select_targets(remote, ["first", "second"])
    assert device_cards(remote)["second"].remote_button.isEnabled()
    device_cards(remote)["second"].remote_button.click()
    remote._start_scrcpy()
    assert _wait(qt_application, lambda: "second" in service.started)
    assert Counter(service.started) == {"first": 1, "second": 1}
    assert service.processes["first"] is first_process
    assert service.configs[0].fps == service.configs[1].fps
    assert not remote.parameter_dials["fps"].isEnabled()


def test_single_stop_and_retry_preserve_other_mirror(remote_session, qt_application):
    remote, service = remote_session
    select_targets(remote, ["first", "second"])
    remote._start_scrcpy()
    assert _wait(qt_application, lambda: len(service.started) == 2)
    second_process = service.processes["second"]
    remote._stop_device_scrcpy("first")
    assert _wait(qt_application, lambda: "first" not in remote._processes)
    assert second_process.poll() is None
    remote._retry_device_scrcpy("first")
    assert _wait(qt_application, lambda: service.started.count("first") == 2)
    assert service.processes["second"] is second_process


@pytest.mark.parametrize("poll_first", [True, False])
def test_stop_timeout_and_exit_cannot_reopen_terminal_session(
    remote_session, qt_application, monkeypatch, poll_first,
):
    remote, service = remote_session
    select_targets(remote, ["first"])
    remote._start_scrcpy()
    assert _wait(qt_application, lambda: len(service.started) == 1 and not remote._launch_worker)
    session = remote._device_sessions["first"]
    original = service.processes["first"]
    completed = threading.Event()
    monkeypatch.setattr(service, "stop", lambda *args, **kwargs: completed.set())
    remote._stop_device_scrcpy("first")
    assert completed.wait(1)
    if not poll_first:
        assert _wait(qt_application, lambda: not session.stop_inflight)
        assert remote.device_operations()["first"].enabled
        assert remote.task_snapshots()[0].stop_enabled
    original.finish(1)
    remote._poll_process()
    assert _wait(qt_application, lambda: not remote.task_snapshots()[0].resource_owned)
    assert session.state == "stopped" and not session.resource_owned
    assert not session.stop_inflight and not session.error_type
    assert remote.device_operations()["first"].enabled
    assert not remote.task_snapshots()[0].busy
    device_cards(remote)["first"].remote_button.click()
    assert _wait(qt_application, lambda: len(service.started) == 2)
    remote._on_device_stop_completed("first", session, False)
    assert service.processes["first"] is not original
    assert remote._device_sessions["first"].resource_owned


@pytest.mark.parametrize("single_first", [True, False])
@pytest.mark.parametrize("timeout", [True, False])
def test_single_stop_and_stop_all_share_one_attempt_per_process(
    remote_session, qt_application, monkeypatch, single_first, timeout,
):
    remote, service = remote_session
    select_targets(remote, ["first", "second"])
    remote._start_scrcpy()
    assert _wait(qt_application, lambda: len(service.started) == 2 and not remote._launch_worker)
    first = remote._device_sessions["first"]
    second = remote._device_sessions["second"]
    entered, release = threading.Event(), threading.Event()
    attempts = []
    original = service.stop

    def stop(key, **kwargs):
        attempts.append(key)
        if key == first.key:
            entered.set()
            release.wait(3)
            if timeout:
                return
        original(key, **kwargs)

    monkeypatch.setattr(service, "stop", stop)
    try:
        if single_first:
            remote._stop_device_scrcpy("first")
        else:
            remote._stop_scrcpy()
        assert entered.wait(1)
        if single_first:
            remote._stop_scrcpy()
        else:
            remote._stop_device_scrcpy("first")
        assert not remote.device_operations()["first"].enabled
        assert not remote.task_snapshots()[0].stop_enabled
    finally:
        release.set()
    assert _wait(qt_application, lambda: not second.resource_owned and not first.stop_inflight)
    assert Counter(attempts) == Counter([first.key, second.key])
    if timeout:
        assert first.resource_owned
        assert remote.task_snapshots()[0].stop_enabled
        assert remote.device_operations()["first"].enabled
        monkeypatch.setattr(service, "stop", original)
        remote._stop_device_scrcpy("first")
    assert _wait(qt_application, lambda: remote._session_state == remote._SESSION_IDLE)
    assert all(row.enabled for row in remote.device_operations().values())


def test_mirror_ready_requires_explicit_video_output_and_exit_exposes_retry(
    remote_session, qt_application,
):
    remote, service = remote_session
    select_targets(remote, ["first"])
    remote._start_scrcpy()
    assert _wait(qt_application, lambda: service.started == ["first"])
    assert device_cards(remote)["first"].mirror_status.text() == "连接中"
    process = service.processes["first"]
    process.output_lines.put("INFO: Renderer: direct3d")
    process.output_lines.put("INFO: Texture: 1080x2400")
    status = device_cards(remote)["first"].mirror_status
    assert _wait(qt_application, lambda: status.text() == "镜像中")
    process.finish(1)
    remote._poll_process()
    assert device_cards(remote)["first"].mirror_status.text() == "失败"
    assert device_cards(remote)["first"].remote_button.isEnabled()
    assert device_cards(remote)["first"].remote_button.text() == "重试"


def test_selection_change_revokes_unsent_launch_but_keeps_existing_process(
    remote_session, qt_application,
):
    remote, service = remote_session
    gate = service.gates["slow"] = threading.Event()
    select_targets(remote, ["fast", "slow"])
    remote._start_scrcpy()
    assert _wait(qt_application, lambda: "fast" in service.started)
    process = service.processes["fast"]
    select_targets(remote, [])
    select_targets(remote, ["fast", "slow"])
    gate.set()
    assert _wait(qt_application, lambda: remote._launch_worker is None)
    assert service.started == ["fast"]
    assert process.poll() is None
    assert remote.btn_stop.isEnabled()


def test_stop_all_keeps_start_locked_until_focus_thread_exits(remote_session, qt_application):
    remote, service = remote_session
    entered = threading.Event()
    release = threading.Event()

    def focus(_title):
        entered.set()
        assert release.wait(2)
        return False

    remote._input_engine.focus_window.side_effect = focus
    try:
        select_targets(remote, ["first"])
        remote._start_scrcpy()
        assert _wait(qt_application, lambda: entered.is_set())
        remote._stop_scrcpy()
        assert _wait(qt_application, lambda: not remote._processes)
        assert remote._session_state == remote._SESSION_STOPPING
        assert remote.is_mirror_selection_locked()
        assert not remote.parameter_dials["fps"].isEnabled()
        remote._start_scrcpy()
        assert service.started == ["first"]
        release.set()
        assert _wait(qt_application, lambda: remote._session_state == remote._SESSION_IDLE)
        assert device_cards(remote)["first"].remote_button.isEnabled()
        assert all(not thread.is_alive() for thread in remote._scrcpy_threads)
    finally:
        release.set()


def test_single_preparation_cancel_preserves_other_device_and_retry_generation(
    remote_session, qt_application,
):
    remote, service = remote_session
    service.gates["slow"] = threading.Event()
    select_targets(remote, ["slow", "fast"])
    remote._start_scrcpy()
    assert _wait(qt_application, lambda: service.started == ["fast"])
    old_config = remote._device_sessions["slow"].config
    remote._stop_device_scrcpy("slow")
    remote._retry_device_scrcpy("slow")
    service.gates["slow"].set()
    remote._on_device_plan_ready(
        old_config,
        ScrcpyLaunchPlan(args=["scrcpy", "-s", "slow"], device_info="", version="3.3"),
    )
    assert _wait(qt_application, lambda: len(service.started) == 2)
    assert Counter(service.started) == {"fast": 1, "slow": 1}
    assert remote._device_sessions["slow"].config is not old_config


def test_preflight_failure_has_retry_without_stopping_successful_device(
    remote_session, qt_application,
):
    remote, service = remote_session
    service.failures.add("failed")
    select_targets(remote, ["failed", "fast"])
    remote._start_scrcpy()
    assert _wait(qt_application, lambda: remote._launch_worker is None)
    assert service.started == ["fast"]
    assert device_cards(remote)["failed"].mirror_status.text() == "失败"
    service.failures.clear()
    device_cards(remote)["failed"].remote_button.click()
    assert _wait(qt_application, lambda: len(service.started) == 2)
    assert service.processes["fast"].poll() is None


def test_stop_cancels_warmup_and_shutdown_waits_for_preparation(remote_session, qt_application):
    from core.tasks.supervision import StopDisposition, TaskSupervisor

    remote, service = remote_session
    entered = threading.Event()
    release = threading.Event()
    original = service.build_launch_plan

    def build(config, *, cancelled):
        entered.set()
        assert release.wait(2)
        return original(config, cancelled=cancelled)

    service.build_launch_plan = build
    select_targets(remote, ["first"])
    remote._start_scrcpy()
    assert _wait(qt_application, entered.is_set)
    supervisor = TaskSupervisor()
    assert remote.register_shutdown_task(supervisor, owner_id="test", task_id="remote")
    remote.shutdown()
    result = supervisor.stop_all(deadline=0.03)
    assert result[0].disposition is StopDisposition.TIMED_OUT
    assert not service.started
    release.set()
    assert _wait(qt_application, lambda: not remote._orphaned_launch_workers)
    assert not service.started


def test_shutdown_keeps_probe_residual_after_launch_worker_finished(remote_session):
    from core.tasks.supervision import StopDisposition, TaskSupervisor

    remote, service = remote_session
    drained = threading.Event()
    service.encoder_probes_running = lambda: not drained.is_set()
    service.request_stop_encoder_probes = Mock()
    service.wait_encoder_probes = drained.wait
    assert remote._launch_worker is None
    supervisor = TaskSupervisor()
    assert remote.register_shutdown_task(supervisor, owner_id="test", task_id="remote")
    remote.shutdown()
    assert service.request_stop_encoder_probes.called
    result = supervisor.stop_all(deadline=0.02)
    assert result[0].disposition is StopDisposition.TIMED_OUT
    drained.set()
    assert remote._remote_input_shutdown.wait(1)
    result = supervisor.stop_all(deadline=0.2)
    assert result[0].disposition is StopDisposition.ALREADY_STOPPED


def test_direct_shutdown_retains_and_retries_probe_resources(remote_session):
    remote, service = remote_session
    residual = [True]
    service.encoder_probes_running = lambda: residual[0]
    service.request_stop_encoder_probes = Mock()
    service.wait_encoder_probes = lambda timeout: not residual[0]
    remote.shutdown()
    handle = remote._remote_input_shutdown
    assert not handle.wait(0.03)
    assert handle.is_running()
    assert not handle.force_stop(0.03)
    residual[0] = False
    assert handle.force_stop(0.2)
    assert handle.wait(0.2)


def test_stop_cancels_device_warmup_without_retargeting(remote_session, qt_application):
    remote, service = remote_session
    entered = threading.Event()
    cancelled_seen = threading.Event()
    warmed = []

    def warm(device, *, cancelled):
        warmed.append(device)
        entered.set()
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            if cancelled():
                cancelled_seen.set()
                return False
            threading.Event().wait(0.002)
        pytest.fail("Warmup did not receive cancellation")

    remote._adb.warm_input_session.side_effect = warm
    select_targets(remote, ["first"])
    remote._start_scrcpy()
    assert _wait(qt_application, entered.is_set)
    select_targets(remote, ["second"])
    remote._stop_scrcpy()
    assert _wait(qt_application, cancelled_seen.is_set)
    assert _wait(qt_application, lambda: remote._session_state == remote._SESSION_IDLE)
    assert warmed == ["first"]
    assert service.started == ["first"]


def test_finished_session_diagnostics_redact_device_after_selection_is_cleared(
    remote_session, qt_application,
):
    remote, service = remote_session
    select_targets(remote, ["synthetic-secret-device"])
    remote._start_scrcpy()
    assert _wait(qt_application, lambda: bool(service.started))
    select_targets(remote, [])
    service.processes["synthetic-secret-device"].finish(1)
    remote._poll_process()
    text = remote._redact_remote_diagnostic("late error from synthetic-secret-device")
    assert "synthetic-secret-device" not in text


@pytest.mark.parametrize("requested", [True, False], ids=["requested", "unexpected"])
def test_watchdog_routes_nonzero_exit_after_cleanup(remote_session, qt_application, requested):
    remote, service = remote_session
    select_targets(remote, ["first"])
    device_cards(remote)["first"].remote_button.click()
    assert _wait(qt_application, lambda: service.started == ["first"])
    session = remote._device_sessions["first"]
    process = service.processes["first"]
    feedback = QSignalSpy(remote._feedback_received)
    diagnostics = QSignalSpy(remote.signals.log_message)
    process_exited = threading.Event()
    allow_completion = threading.Event()
    exit_message = "scrcpy exited with code -15"

    def stop(key, timeout=2):
        service.keys[key].finish(-15)
        process_exited.set()
        allow_completion.wait(timeout)

    service.cleanup_pending.add(session.key)
    try:
        if requested:
            service.stop = stop
            remote.btn_stop.click()
            assert process_exited.wait(1)
        else:
            process.finish(-15)
        remote._poll_process()
        assert session.resource_owned and session.key in remote._scrcpy_process_keys()
        assert session.state == "stopping"
        assert feedback.count() == diagnostics.count() == 0

        # 进程和 helper 均已退出，主动停止的完成回调仍未投递到 GUI。
        service.cleanup_pending.clear()
        remote._poll_process()
        assert not session.resource_owned
        assert session.state == ("stopped" if requested else "failed")
        assert [feedback.at(i) for i in range(feedback.count())] == (
            [] if requested else [["WARNING", exit_message]]
        )
        assert [diagnostics.at(i) for i in range(diagnostics.count())] == (
            [["DEBUG", exit_message]] if requested else []
        )
    finally:
        allow_completion.set()
        service.cleanup_pending.clear()


def test_parent_exit_retains_process_key_until_helper_cleanup_finishes(
    remote_session, qt_application,
):
    remote, service = remote_session
    select_targets(remote, ["first"])
    remote._start_scrcpy()
    assert _wait(qt_application, lambda: service.started == ["first"])
    key = remote._scrcpy_process_keys()[0]
    service.cleanup_pending.add(key)
    service.processes["first"].finish(1)
    remote._poll_process()
    assert key in remote._scrcpy_process_keys()
    row = device_cards(remote)["first"]
    assert row._mirror_action == "stop" and row.remote_button.isEnabled()
    assert remote.btn_stop.isEnabled()
    assert remote.btn_stop.text() == "停止全部"
    assert not remote.parameter_dials["fps"].isEnabled()
    service.cleanup_pending.clear()
    remote._poll_process()
    assert row.mirror_status.text() == "失败"
    assert row._mirror_action == "retry" and row.remote_button.isEnabled()
    # 启动线程的结束信号可迟于行更新，退出后恢复设备选择。
    assert _wait(qt_application, lambda: not remote.is_mirror_selection_locked())


def test_start_exception_after_spawn_keeps_resources_stoppable(remote_session, qt_application):
    remote, service = remote_session
    original = service.start_plan

    def start_plan(key, plan):
        original(key, plan)
        raise RuntimeError("cleanup thread unavailable")

    service.start_plan = start_plan
    select_targets(remote, ["first"])
    remote._start_scrcpy()
    assert _wait(qt_application, lambda: remote._launch_worker is None)
    key = next(iter(service.keys))
    assert key in remote._scrcpy_process_keys()
    assert device_cards(remote)["first"]._mirror_action == "stop"
    assert remote.btn_stop.isEnabled()
    remote._stop_scrcpy()
    assert _wait(qt_application, lambda: remote._session_state == remote._SESSION_IDLE)
    assert service.stopped == [key]


def test_late_fps_from_stopped_process_cannot_replace_idle_status(remote_session, qt_application):
    remote, service = remote_session
    service.parse_fps = lambda line: "60 fps" if "fps" in line else ""
    select_targets(remote, ["first"])
    remote._start_scrcpy()
    assert _wait(qt_application, lambda: service.started == ["first"])
    process = service.processes["first"]
    remote._on_scrcpy_output(process, "INFO: Texture: 1080x2400")
    remote._on_scrcpy_output(process, "60 fps")
    assert _session_summary(remote) == "镜像中 1 台"
    assert "60 fps" in remote._status_label.toolTip()
    assert "60 fps" in remote._status_label.accessibleDescription()
    remote._scrcpy_controller._poll_process()
    assert "60 fps" in remote._status_label.toolTip()
    remote._stop_scrcpy()
    assert _wait(qt_application, lambda: remote._session_state == remote._SESSION_IDLE)
    status = _session_summary(remote)
    remote._scrcpy_controller._read_process_output(process, io.StringIO("60 fps"))
    qt_application.processEvents()
    assert _session_summary(remote) == status
    assert "fps" not in remote._status_label.toolTip()

    device_cards(remote)["first"].remote_button.click()
    assert _wait(qt_application, lambda: len(service.started) == 2)
    current = service.processes["first"]
    remote._on_scrcpy_output(current, "INFO: Texture: 1080x2400")
    remote._on_scrcpy_output(process, "60 fps")
    assert _session_summary(remote) == "镜像中 1 台"
    assert "fps" not in remote._status_label.toolTip()


@pytest.mark.parametrize("no_window", [False, True])
def test_recording_start_confirms_record_only_mode_and_redacts_output_path(
    remote_session, qt_application, monkeypatch, no_window,
):
    remote, service = remote_session
    original = remote._scrcpy_config
    private_path = r"C:\private-example\first-recording.mkv"
    monkeypatch.setattr(remote, "_scrcpy_config", lambda exe, device: replace(
        original(exe, device), no_window=no_window, record_path=private_path,
    ))
    messages = []
    remote.signals.log_message.connect(lambda _level, message: messages.append(message))
    select_targets(remote, ["first"])
    remote._start_scrcpy()
    assert _wait(qt_application, lambda: service.started == ["first"])
    process = service.processes["first"]
    remote._scrcpy_controller._read_process_output(
        process, io.StringIO(f"INFO: Recording started to matroska file: {private_path}"),
    )
    qt_application.processEvents()
    expected = "录制中" if no_window else "连接中"
    assert device_cards(remote)["first"].mirror_status.text() == expected
    assert any("Recording started" in message for message in messages)
    assert all("private-example" not in message for message in messages)


@pytest.mark.parametrize("source", ["device", "task", "all"])
def test_stop_retry_replaces_previous_timeout_until_this_attempt_finishes(
    remote_session, qt_application, monkeypatch, source,
):
    """重试期间各入口都显示正在停止，重试仍超时才重新开放操作并提示失败。"""
    remote, service = remote_session
    select_targets(remote, ["first"])
    remote._start_scrcpy()
    assert _wait(qt_application, lambda: service.started == ["first"] and not remote._launch_worker)
    original_stop = service.stop
    monkeypatch.setattr(service, "stop", lambda *args, **kwargs: None)
    card = device_cards(remote)["first"]
    card.remote_button.click()
    assert _wait(qt_application, lambda: card.mirror_status.text() == "停止失败")
    failed, = remote.task_snapshots()
    assert failed.state == "failed" and failed.stop_enabled
    entered, release = threading.Event(), threading.Event()

    def timeout(*args, **kwargs):
        entered.set()
        release.wait(3)

    monkeypatch.setattr(service, "stop", timeout)
    try:
        if source == "device":
            card.remote_button.click()
        elif source == "task":
            assert remote.request_task_snapshot_stop(failed.key, failed.revision)
        else:
            remote.btn_stop.click()
        assert entered.wait(1)
        retry, = remote.task_snapshots()
        assert retry.state == "stopping" and retry.busy and not retry.stop_enabled
        assert card.mirror_status.text() == "正在停止…"
        assert "正在停止" in _session_summary(remote)
        assert not card.remote_button.isEnabled() and not remote.btn_stop.isEnabled()
    finally:
        release.set()
    assert _wait(qt_application, lambda: card.mirror_status.text() == "停止失败")
    assert remote.task_snapshots()[0].stop_enabled
    assert card.remote_button.isEnabled() and remote.btn_stop.isEnabled()
    monkeypatch.setattr(service, "stop", original_stop)
    card.remote_button.click()
    assert _wait(qt_application, lambda: card.mirror_status.text() == "已停止")


def test_successful_stop_retry_clears_previous_stop_error(remote_session, qt_application):
    remote, service = remote_session
    select_targets(remote, ["first"])
    remote._start_scrcpy()
    assert _wait(qt_application, lambda: service.started == ["first"])
    original = service.stop
    service.stop = Mock(side_effect=OSError("synthetic stop failure"))
    device_cards(remote)["first"].remote_button.click()
    status = device_cards(remote)["first"].mirror_status
    assert _wait(qt_application, lambda: status.text() == "停止失败")
    assert _session_summary(remote) == "停止失败"
    assert remote.btn_stop.text() == "停止全部"
    assert "准备" not in remote._mirror_hint.text()
    assert not remote._mirror_hint.isHidden() and remote._mirror_hint.text()
    service.stop = original
    device_cards(remote)["first"].remote_button.click()
    assert _wait(qt_application, lambda: not remote._processes)
    assert device_cards(remote)["first"].mirror_status.text() == "已停止"
    assert device_cards(remote)["first"].remote_button.text() == "启动投屏"
    assert _session_summary(remote) == "待启动 1 台"
    assert remote.btn_mirror_diagnostics.isHidden()
    assert remote._mirror_diagnostic_label.isHidden()


@pytest.mark.parametrize(("width", "font_size"), [(420, 12), (640, 22), (1024, 12)])
def test_real_session_actions_keep_visible_parameter_geometry(
    remote_session, qt_application, monkeypatch, width, font_size,
):
    from gui.styles import BaseStyles
    from gui.styles.typography import FontConfig, typography_manager
    from tests.test_remote_first_frame import _VisiblePaintGeometry
    from tests.ui_geometry_helpers import (
        assert_contained,
        assert_non_overlapping,
        mapped_rect,
        wait_for_stable_geometry,
    )

    remote, service = remote_session
    monkeypatch.setattr("gui.panels.remote_panel_form.report_feedback", lambda *_a, **_k: None)
    current = BaseStyles.current_font_config()
    config = FontConfig(
        ui_family=current.ui_family, ui_size=font_size,
        log_size=current.log_size, mono_family=current.mono_family,
    )
    BaseStyles._sync_legacy_values(config)
    typography_manager.apply(config)
    device = "synthetic-transition-device"
    launch_gate = service.gates[device] = threading.Event()
    stop_entered, stop_gate = threading.Event(), threading.Event()
    original_stop = service.stop

    def stop(key, timeout=2):
        stop_entered.set()
        assert stop_gate.wait(2), "停止阶段未释放受控进程"
        return original_stop(key, timeout)

    monkeypatch.setattr(service, "stop", stop)
    select_targets(remote, [device])
    scroll = remote.panel._tab_scroll_areas[2]
    content = scroll.widget()
    scroll.resize(width, 1600)
    scroll.show()
    remote.apply_responsive_width(scroll.viewport().width())
    toolbar = mirror_hub(remote)
    row = device_cards(remote)[device]
    watched = (row.selection, row.remote_button, row.details_button, remote.settings_toggle)
    assert _wait(qt_application, lambda: toolbar.isVisibleTo(scroll))
    assert _wait(
        qt_application, lambda: remote.panel._responsive_coordinator.diagnostics.stable,
    )
    wait_for_stable_geometry(qt_application, (toolbar, *watched))
    assert all(widget.isVisibleTo(content) for widget in watched)
    baseline = tuple(mapped_rect(widget, content).getRect() for widget in watched)
    probe = _VisiblePaintGeometry(content, watched)

    def assert_visible_phase():
        previous = len(probe.samples)
        for widget in watched:
            widget.update()
        assert _wait(qt_application, lambda: len(probe.samples) > previous)
        differences = [
            (index, before, after)
            for sample in probe.samples
            for index, (before, after) in enumerate(zip(baseline, sample))
            if before != after
        ]
        assert not differences, differences[:20]
        footer = (row.details_button, row.files_button, row.apps_button, row.remote_button)
        if row.mirror_status.text() and row.mirror_status.text() != "待启动":
            assert row.mirror_status.isVisibleTo(content)
            footer += (row.mirror_status,)
        assert_non_overlapping(footer, row)
        for control in footer:
            assert_contained(control, row)
            assert control.width() >= control.sizeHint().width()
        if width == 1024:
            assert mapped_rect(row.details_button, row).y() == mapped_rect(
                row.remote_button, row,
            ).y()

    try:
        assert_visible_phase()
        row.remote_button.click()
        assert _wait(qt_application, lambda: device in service.prepared)
        assert remote._session_state == remote._SESSION_STARTING
        assert_visible_phase()
        launch_gate.set()
        assert _wait(qt_application, lambda: device in service.started)
        assert device_cards(remote)[device].mirror_status.text() == "连接中"
        assert_visible_phase()
        service.processes[device].output_lines.put("INFO: Texture: 1080x2400")
        assert _wait(qt_application, lambda: row.mirror_status.text() == "镜像中")
        assert _session_summary(remote) == "镜像中 1 台"
        assert_visible_phase()
        row.remote_button.click()
        assert _wait(qt_application, stop_entered.is_set)
        assert remote._device_sessions[device].stop_inflight
        assert_visible_phase()
        stop_gate.set()
        assert _wait(qt_application, lambda: remote._session_state == remote._SESSION_IDLE)
        assert device_cards(remote)[device].mirror_status.text() == "已停止"
        assert not remote._processes
        assert_visible_phase()
        assert scroll.horizontalScrollBar().maximum() == 0

        # 失败会在卡片上方显示诊断区，按钮在卡片内的位置和尺寸仍应保持不变。
        before_retry = mapped_rect(row.remote_button, row)
        service.failures.add(device)
        row.remote_button.click()
        assert _wait(qt_application, lambda: row.remote_button.text() == "重试")
        wait_for_stable_geometry(qt_application, (row, row.remote_button))
        assert mapped_rect(row.remote_button, row) == before_retry
        assert scroll.horizontalScrollBar().maximum() == 0
    finally:
        launch_gate.set()
        stop_gate.set()


@pytest.mark.parametrize(("width", "font_size"), [(420, 12), (640, 22), (1024, 12)])
def test_session_summary_and_shared_row_snapshot_fit_narrow_width_and_large_font(
    remote_session, qt_application, tmp_path, monkeypatch, width, font_size,
):
    from PySide6.QtGui import QColor, QPainter, QPalette, QPixmap

    from gui.styles import BaseStyles
    from gui.styles.typography import FontConfig, typography_manager
    from tests.ui_geometry_helpers import (
        assert_contained,
        assert_non_overlapping,
        assert_scroll_target_reachable,
        wait_for_stable_geometry,
    )

    remote, service = remote_session
    monkeypatch.setattr("gui.panels.remote_panel_form.report_feedback", lambda *_a, **_k: None)
    current = BaseStyles.current_font_config()
    config = FontConfig(
        ui_family=current.ui_family, ui_size=font_size,
        log_size=current.log_size, mono_family=current.mono_family,
    )
    BaseStyles._sync_legacy_values(config)
    typography_manager.apply(config)
    service.failures.add("synthetic-failed")
    service.gates["synthetic-preparing"] = threading.Event()
    select_targets(remote, ["synthetic-ready", "synthetic-preparing", "synthetic-failed"])
    remote._start_scrcpy()
    assert _wait(qt_application, lambda: service.started == ["synthetic-ready"])
    service.processes["synthetic-ready"].output_lines.put("INFO: Texture: 1080x2400")
    assert _wait(qt_application, lambda: (
        device_cards(remote)["synthetic-ready"].mirror_status.text() == "镜像中"
        and device_cards(remote)["synthetic-failed"].mirror_status.text() == "失败"
    ))
    scroll = remote.panel._tab_scroll_areas[2]
    scroll.resize(width, 800)
    background = QColor(BaseStyles.color_for(BaseStyles.resolved_theme(), "WINDOW_BG"))
    palette = scroll.viewport().palette()
    palette.setColor(QPalette.ColorRole.Window, background)
    scroll.viewport().setPalette(palette)
    scroll.viewport().setAutoFillBackground(True)
    scroll.show()
    remote.apply_responsive_width(scroll.viewport().width())
    toolbar = mirror_hub(remote)
    assert _wait(qt_application, lambda: toolbar.isVisibleTo(scroll))
    wait_for_stable_geometry(qt_application, (scroll, toolbar))
    assert all(not row.isHidden() for row in device_cards(remote).values())
    operations = remote.device_operations()
    assert operations["synthetic-ready"].status == "镜像中"
    assert operations["synthetic-preparing"].action == "stop"
    assert operations["synthetic-failed"].action == "retry"
    controls = (remote._status_label, remote.btn_stop,
                *(row.remote_button for row in device_cards(remote).values()),
                remote._mirror_hint, remote.btn_mirror_diagnostics)
    assert_non_overlapping(controls, toolbar)
    for control in controls:
        assert_contained(control, toolbar)
        expected = typography_manager.font_for_role(control.property("fontRole") or "ui")
        assert control.font().pointSizeF() >= expected.pointSizeF()
        assert_scroll_target_reachable(scroll, control)
    scroll.ensureWidgetVisible(toolbar)
    qt_application.processEvents()
    snapshot = QPixmap(scroll.size())
    snapshot.fill(background)
    painter = QPainter(snapshot)
    painter.drawPixmap(0, 0, scroll.grab())
    painter.end()
    assert snapshot.save(str(tmp_path / f"remote-{width}px-{font_size}pt.png"))
