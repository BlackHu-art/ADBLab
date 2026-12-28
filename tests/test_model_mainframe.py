# ADR-0003 Phase 2：拆分自 tests/test_model_execution.py。

import gc
import os
import subprocess
import threading
import warnings
import weakref
from types import MethodType, SimpleNamespace
from unittest.mock import Mock, call, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QObject, Qt, QTimer
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication, QPushButton, QWidget
from qfluentwidgets import SmoothScrollArea

from core.exec import CREATE_NEW_CONSOLE
from gui.close_controller import CloseController
from gui.main_frame import MainFrame, _ScanThread
from gui.pages.workspace_features import WorkspaceRoute
from gui.workers.device_discovery import _ScanDiscoveryState, _ScannedDevices
from services.devices.device_context import DeviceContextSnapshot
from tests.ui_geometry_helpers import wait_until


def test_main_frame_open_cmd_launches_terminal_via_process_runner():
    frame = SimpleNamespace()
    runner = Mock()

    with (
        patch("gui.main_frame.ProcessRunner", return_value=runner),
        patch("platform.system", return_value="Windows"),
        patch(
            "gui.main_frame.os.path.abspath",
            return_value="D:/VSCodeStation/ADBLab/gui/main_frame.py",
        ),
        patch(
            "gui.main_frame.os.path.dirname",
            side_effect=["D:/VSCodeStation/ADBLab/gui", "D:/VSCodeStation/ADBLab"],
        ),
    ):
        MainFrame._open_cmd(frame)

    runner.spawn.assert_called_once()
    assert runner.spawn.call_args.args[0][0] == "cmd.exe"
    assert runner.spawn.call_args.kwargs["creationflags"] == CREATE_NEW_CONSOLE


class _FakeScanProc:
    def __init__(self, output: str, return_code: int = 0):
        self._output = output
        self.returncode = return_code

    def poll(self):
        return self.returncode

    def communicate(self, timeout=None):
        return self._output, ""


class _FakeScanRunner:
    def __init__(self, outputs):
        self._outputs = list(outputs)
        self.started = []
        self.stopped = []

    def start(self, key, cmd, **kwargs):
        self.started.append(cmd)
        result = self._outputs.pop(0) if self._outputs else ""
        if isinstance(result, tuple):
            output, return_code = result
            return _FakeScanProc(output, return_code)
        return _FakeScanProc(result)

    def stop(self, key, timeout=5.0):
        self.stopped.append(key)

    def release_finished(self, key, process):
        return process.poll() is not None


def test_scan_thread_uses_command_runner_for_device_polling():
    _app = QApplication.instance() or QApplication([])
    thread = _ScanThread()
    emitted = []
    thread.devices_changed.connect(emitted.append)
    runner = _FakeScanRunner(["List of devices attached\ndevice-1\tdevice\n"])

    with (
        patch("gui.workers.device_discovery.ProcessRunner", return_value=runner),
        patch.object(
            _ScanThread, "msleep", side_effect=lambda _ms: setattr(thread, "_stop_flag", True)
        ),
    ):
        thread.run()

    assert runner.started == [["adb", "devices"]]
    assert emitted == [["device-1"]]


def test_scan_thread_skips_polling_while_command_runner_is_busy():
    _app = QApplication.instance() or QApplication([])
    thread = _ScanThread(interval_ms=3000)

    with (
        patch("gui.workers.device_discovery.CommandRunner.active_count", return_value=1),
        patch("gui.workers.device_discovery.ProcessRunner") as runner_cls,
        patch.object(
            _ScanThread, "msleep", side_effect=lambda _ms: setattr(thread, "_stop_flag", True)
        ),
    ):
        thread.run()

    runner_cls.assert_not_called()


def test_scan_thread_rechecks_shortly_after_command_runner_becomes_idle():
    _app = QApplication.instance() or QApplication([])
    thread = _ScanThread(interval_ms=15000)
    waits = []
    runner = _FakeScanRunner(["List of devices attached\n"])

    def stop_after_first_normal_wait(delay_ms):
        waits.append(delay_ms)
        # 忙碌周期跳过轮询并等待完整间隔（150 个 100ms 分片），
        # 下一周期空闲后才执行一次轮询，此时停止线程。
        if len(waits) >= 151:
            thread._stop_flag = True

    with (
        patch(
            "gui.workers.device_discovery.CommandRunner.active_count",
            side_effect=[1, 0],
        ),
        patch("gui.workers.device_discovery.ProcessRunner", return_value=runner),
        patch.object(_ScanThread, "msleep", side_effect=stop_after_first_normal_wait),
    ):
        thread.run()

    assert runner.started == [["adb", "devices"]]
    assert waits[:150] == [100] * 150


def test_scan_thread_emits_when_device_set_changes_with_same_count():
    _app = QApplication.instance() or QApplication([])
    thread = _ScanThread(interval_ms=3000)
    emitted = []
    sleeps = {"count": 0}
    thread.devices_changed.connect(emitted.append)
    runner = _FakeScanRunner(
        [
            "List of devices attached\ndevice-a\tdevice\n",
            "List of devices attached\ndevice-b\tdevice\n",
        ]
    )

    def stop_after_two_polls(_ms):
        sleeps["count"] += 1
        if sleeps["count"] >= 60:
            thread._stop_flag = True

    with (
        patch("gui.workers.device_discovery.CommandRunner.active_count", return_value=0),
        patch("gui.workers.device_discovery.ProcessRunner", return_value=runner),
        patch.object(_ScanThread, "msleep", side_effect=stop_after_two_polls),
    ):
        thread.run()

    assert emitted == [["device-a"], ["device-b"]]


def test_scan_thread_republishes_same_snapshot_after_unavailable():
    _app = QApplication.instance() or QApplication([])
    thread = _ScanThread(interval_ms=3000)
    emitted_devices = []
    emitted_states = []
    sleeps = {"count": 0}
    thread.devices_changed.connect(emitted_devices.append)
    thread.discovery_state_changed.connect(emitted_states.append)
    runner = _FakeScanRunner(
        [
            "List of devices attached\ndevice-a\tdevice\n",
            ("adb failed", 1),
            "List of devices attached\ndevice-a\tdevice\n",
        ]
    )

    def stop_after_three_polls(_ms):
        sleeps["count"] += 1
        if sleeps["count"] >= 90:
            thread._stop_flag = True

    with (
        patch("gui.workers.device_discovery.CommandRunner.active_count", return_value=0),
        patch("gui.workers.device_discovery.ProcessRunner", return_value=runner),
        patch.object(_ScanThread, "msleep", side_effect=stop_after_three_polls),
    ):
        thread.run()

    # 成功状态由对应设备快照在主线程发布，避免状态先于列表更新；
    # 从 unavailable 恢复时即使集合未变，也必须重发快照恢复界面。
    assert emitted_devices == [["device-a"], ["device-a"]]
    assert emitted_states == ["unavailable"]


def test_scan_thread_republishes_same_snapshot_after_external_invalidation():
    _app = QApplication.instance() or QApplication([])
    thread = _ScanThread(interval_ms=3000)
    emitted_devices = []
    sleeps = {"count": 0}
    thread.devices_changed.connect(emitted_devices.append)
    runner = _FakeScanRunner(
        [
            "List of devices attached\ndevice-a\tdevice\n",
            "List of devices attached\ndevice-a\tdevice\n",
        ]
    )

    def invalidate_before_second_poll(_ms):
        sleeps["count"] += 1
        if sleeps["count"] == 1:
            thread.invalidate_snapshot()
        if sleeps["count"] >= 60:
            thread._stop_flag = True

    with (
        patch("gui.workers.device_discovery.CommandRunner.active_count", return_value=0),
        patch("gui.workers.device_discovery.ProcessRunner", return_value=runner),
        patch.object(_ScanThread, "msleep", side_effect=invalidate_before_second_poll),
    ):
        thread.run()

    assert emitted_devices == [["device-a"], ["device-a"]]


def test_scan_thread_treats_nonzero_adb_exit_as_unavailable():
    thread = _ScanThread()
    runner = _FakeScanRunner([("List of devices attached\n", 1)])

    output = thread._run_devices_scan(runner)

    assert output is None


def test_scan_thread_stop_terminates_inflight_scan():
    _app = QApplication.instance() or QApplication([])
    thread = _ScanThread(interval_ms=3000)

    class _RunningProc:
        returncode = None

        def poll(self):
            return self.returncode

        def communicate(self, timeout=None):
            if self.returncode is not None:
                return "", ""
            thread.stop()
            raise subprocess.TimeoutExpired("device_scan", timeout)

        def kill(self):
            self.returncode = -1

        def wait(self, timeout=None):
            return self.returncode

    class _RunningRunner:
        def __init__(self):
            self.process = _RunningProc()
            self.released = []

        def start(self, key, cmd, **kwargs):
            return self.process

        def release_finished(self, key, process):
            assert process is self.process
            assert process.poll() is not None
            self.released.append(key)

    runner = _RunningRunner()

    with (
        patch("gui.workers.device_discovery.CommandRunner.active_count", return_value=0),
        patch("gui.workers.device_discovery.ProcessRunner", return_value=runner),
    ):
        thread.run()

    # 停止请求必须终止在途的 adb 子进程，保证线程及时退出，
    # 避免关闭窗口时 QThread 仍在运行被销毁。
    assert runner.process.returncode == -1
    assert runner.released == ["device_scan"]


def test_main_frame_starts_scan_thread_with_debounced_refresh():
    frame = SimpleNamespace()
    frame._scan_thread = None
    frame.adb_controller = Mock()
    frame._schedule_scan_refresh = Mock()

    class FakeScanThread:
        def __init__(self, interval_ms=15000):
            self.interval_ms = interval_ms
            self.devices_changed = Mock()
            self.discovery_state_changed = Mock()
            self.started = False

        def isRunning(self):
            return False

        def start(self):
            self.started = True

    with (
        patch("gui.main_frame._ScanThread", FakeScanThread),
        patch("core.settings_manager.AppSettings") as settings_cls,
    ):
        settings_cls.instance.return_value.get.return_value = 12000
        MainFrame._start_scan_thread(frame)

    frame._scan_thread.devices_changed.connect.assert_called_once_with(frame._schedule_scan_refresh)
    frame.adb_controller.refresh_devices.assert_not_called()
    assert frame._scan_thread.interval_ms == 12000
    assert frame._scan_thread.started is True


def test_main_frame_shutdown_disconnects_scan_callbacks_without_warning(qt_application):
    """真实扫描信号经启动入口连接后，关闭必须解除回调而非仅靠关闭标记忽略结果。"""
    visible_states = []
    frame = SimpleNamespace(
        findChildren=lambda _kind: [],
        _scan_thread=None,
        _on_scan_thread_finished=Mock(),
        _closing=False,
        _initial_refresh_timer=QTimer(),
        _scan_refresh_timer=QTimer(),
        DEVICE_SCAN_DEBOUNCE_MS=300,
        left_panel=SimpleNamespace(set_device_discovery_state=visible_states.append),
        adb_controller=SimpleNamespace(device_discovery_token=lambda: (0, False)),
    )
    frame._schedule_scan_refresh = Mock(wraps=MethodType(MainFrame._schedule_scan_refresh, frame))
    frame._on_scan_discovery_state = Mock(
        wraps=MethodType(MainFrame._on_scan_discovery_state, frame)
    )
    with (
        patch.object(_ScanThread, "start"),
        patch("core.settings_manager.AppSettings") as settings_cls,
    ):
        settings_cls.instance.return_value.get.return_value = 15000
        MainFrame._start_scan_thread(frame)

    thread = frame._scan_thread
    thread.discovery_state_changed.emit("unavailable")
    thread.devices_changed.emit(["test-device"])
    assert visible_states == ["scanning", "unavailable"]
    assert frame._pending_scanned_devices == ["test-device"]
    assert frame._scan_refresh_timer.isActive()

    frame._closing = True
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", RuntimeWarning)
        CloseController(frame)._prepare_ui_for_shutdown()

    thread.discovery_state_changed.emit("ready")
    thread.devices_changed.emit([])
    assert frame._on_scan_discovery_state.call_count == 1
    assert frame._schedule_scan_refresh.call_count == 1
    assert not frame._scan_refresh_timer.isActive()
    assert not [item for item in caught if issubclass(item.category, RuntimeWarning)]


def test_adb_bootstrap_schedules_environment_without_blocking():
    frame = SimpleNamespace(
        _start_device_discovery=Mock(), _update_adb_environment=Mock(),
        _log_adb_environment=Mock(),
    )
    with patch("gui.adapters.adb_runtime.QtAdbRuntime") as adapter:
        MainFrame._bootstrap_adb_async(frame)
    adapter.assert_called_once_with(frame)
    adapter.return_value.schedule.assert_called_once_with()
    adapter.return_value.ready.connect.assert_called_once_with(frame._start_device_discovery)
    adapter.return_value.changed.connect.assert_called_once_with(frame._update_adb_environment)


def test_adb_bootstrap_skips_pre_start_when_path_unresolved():
    from core.adb_runtime import AdbRuntime

    ready = Mock()
    runtime = AdbRuntime(lambda: None, ready=ready)
    with patch("core.adb_runtime.native_capture") as native:
        runtime.start()
        assert runtime.wait(2)
    native.assert_not_called()
    ready.assert_called_once_with()
    assert not runtime.snapshot().available


def test_main_frame_init_defers_adb_bootstrap_until_ui_is_built():
    _app = QApplication.instance() or QApplication([])
    created = {}

    def fake_bootstrap(self):
        created["central_widget_ready"] = self._central_widget is not None
        created["scan_thread"] = self._scan_thread

    fake_side_panel = QWidget()
    fake_side_panel.device_widget = QWidget()
    fake_side_panel.signals = Mock()
    fake_side_panel.selected_devices_changed = Mock()
    fake_side_panel.device_discovery_state_changed = Mock()
    fake_side_panel.apply_device_theme = Mock()
    fake_side_panel.update_device_list = Mock()
    fake_side_panel.refresh_device_choices = Mock()
    fake_side_panel.set_restricted_width_mode = Mock()
    fake_side_panel.responsive_layout_settled = Mock()
    fake_side_panel.on_recording_finished = Mock()
    fake_side_panel.on_recording_target_finished = Mock()
    fake_side_panel.on_recording_target_retryable = Mock()
    fake_side_panel.on_monkey_target_finished = Mock()
    fake_side_panel.on_operation_completed = Mock()
    fake_side_panel.on_device_refresh_superseded = Mock()
    fake_side_panel.update_current_package = Mock()
    fake_side_panel.current_package_text = Mock(return_value="")
    fake_side_panel.selected_devices = []
    fake_side_panel.device_context_snapshot = lambda: DeviceContextSnapshot((), (), "empty")
    fake_side_panel.set_selected_devices = Mock()
    fake_side_panel.app_panel = SimpleNamespace(
        panel_header=QWidget(),
        apps_status_badge=QWidget(),
        diagnostic_results=Mock(),
        report_artifacts=Mock(),
        category_stack=Mock(),
        monkey_preparation_requested=Mock(),
        on_monkey_preparation_finished=Mock(),
        program_edit=SimpleNamespace(textChanged=Mock()),
        set_package_query_pending=Mock(),
        apply_responsive_width=Mock(),
        set_run_library=Mock(),
        set_device_labels=Mock(),
    )
    fake_side_panel._apps_tab = fake_side_panel.app_panel
    fake_side_panel.system_panel = SimpleNamespace(
        panel_header=QWidget(),
        system_status_badge=QWidget(),
        category_stack=Mock(),
    )
    fake_side_panel.remote_panel = SimpleNamespace(
        panel_header=QWidget(),
        remote_status_badge=QWidget(),
        settings_toggle=QPushButton(),
        settings_reveal=Mock(),
        bind_mirror_shortcuts=Mock(),
        request_device_operation=Mock(),
        set_mirror_discovery_state=Mock(),
        ios_selection=(),
        ios_device_labels=Mock(return_value={}),
        is_mirror_selection_locked=Mock(return_value=False),
        device_operations=Mock(return_value={}),
        device_selection_requested=Mock(),
        device_operations_changed=Mock(),
        category_stack=Mock(),
        set_workspace_device=Mock(side_effect=lambda device_id: device_id),
        set_device_selected=Mock(),
        set_target_devices=Mock(),
        set_connected_devices=Mock(),
        apply_responsive_width=Mock(),
    )

    def take_overview_content(index):
        scroll = SmoothScrollArea()
        scroll.setWidget(QWidget())
        return scroll, scroll.takeWidget()

    fake_side_panel.take_overview_content = take_overview_content

    with (
        patch("gui.main_frame.LogService"),
        patch("gui.main_frame.SidePanel") as side_panel_cls,
        patch("gui.main_frame.ADBController") as controller_cls,
        patch("gui.main_frame.load_app_icon", return_value=QIcon()),
        patch("gui.main_frame.MainFrame._bootstrap_adb_async", fake_bootstrap),
        patch("utils.adb_resolver.resolve_adb_path") as resolve,
    ):
        side_panel_cls.return_value = fake_side_panel
        controller_cls.return_value.signals = Mock()
        frame = MainFrame()

    try:
        assert created == {"central_widget_ready": True, "scan_thread": None}
        from gui.adapters.apk_file_picker import QtApkFilePicker
        from gui.adapters.device_connection_lifecycle import QtDeviceConnectionLifecycle

        assert isinstance(controller_cls.call_args.kwargs["apk_picker"], QtApkFilePicker)
        assert isinstance(
            controller_cls.call_args.kwargs["device_lifecycle"], QtDeviceConnectionLifecycle,
        )
        resolve.assert_not_called()
        fake_side_panel.app_panel.program_edit.textChanged.connect.assert_called_once_with(
            frame._invalidate_package_query
        )
    finally:
        # 本用例只验证初始化顺序，避免在 teardown 启动异步应用级关机。
        frame._close_ready = True
        frame.close()


def test_main_frame_start_device_discovery_respects_scan_setting():
    frame = SimpleNamespace()
    frame._closing = False
    frame._start_scan_thread = Mock()
    frame._initial_refresh_timer = Mock()
    frame.adb_controller = Mock()

    with patch("core.settings_manager.AppSettings") as settings_cls:
        settings_cls.instance.return_value.get.return_value = True

        MainFrame._start_device_discovery(frame)

    frame._start_scan_thread.assert_called_once()
    frame._initial_refresh_timer.start.assert_not_called()
    frame.adb_controller.refresh_devices.assert_not_called()
    assert frame._continuous_scan_enabled is True


def test_main_frame_start_device_discovery_uses_cancelable_initial_refresh_timer():
    frame = SimpleNamespace()
    frame._closing = False
    frame._start_scan_thread = Mock()
    frame._initial_refresh_timer = Mock()

    with patch("core.settings_manager.AppSettings") as settings_cls:
        settings_cls.instance.return_value.get.return_value = False

        MainFrame._start_device_discovery(frame)

    frame._start_scan_thread.assert_not_called()
    frame._initial_refresh_timer.start.assert_called_once_with(0)
    assert frame._continuous_scan_enabled is False


def test_main_frame_start_device_discovery_skips_after_close():
    frame = SimpleNamespace()
    frame._closing = True
    frame._start_scan_thread = Mock()
    frame._initial_refresh_timer = Mock()
    frame.adb_controller = Mock()

    MainFrame._start_device_discovery(frame)

    frame._start_scan_thread.assert_not_called()
    frame._initial_refresh_timer.start.assert_not_called()
    frame.adb_controller.refresh_devices.assert_not_called()


def test_main_frame_stop_scan_thread_keeps_owner_without_blocking_ui():
    frame = SimpleNamespace()
    frame._initial_refresh_timer = Mock()
    frame._initial_refresh_timer.isActive.return_value = True
    frame._scan_refresh_timer = Mock()
    frame._scan_refresh_timer.isActive.return_value = True
    frame._scan_thread = Mock()
    frame._scan_thread.isRunning.return_value = True
    frame._scan_thread.wait.return_value = False
    frame._pending_scanned_devices = ["old"]
    frame._pending_scan_token = (1, 0)
    scan_thread = frame._scan_thread

    MainFrame._stop_scan_thread(frame)

    frame._initial_refresh_timer.stop.assert_called_once()
    frame._scan_refresh_timer.stop.assert_called_once()
    scan_thread.stop.assert_called_once()
    assert frame._pending_scanned_devices is frame._pending_scan_token is None
    assert frame._scan_thread is scan_thread
    MainFrame._stop_scan_thread(frame)
    scan_thread.stop.assert_called_once()
    assert all(probe == call(0) for probe in scan_thread.wait.call_args_list)


def test_scan_toggle_rejects_old_queued_results_and_runs_next_scan(qt_application, monkeypatch):
    """旧批信号已发出但尚未进入主循环，重开时控制器的手动刷新代次不变。"""
    queued = threading.Event()
    release = threading.Event()
    shutdown = threading.Event()
    scans = []
    states = []

    class Scan(_ScanThread):
        def run(self):
            if self is scans[0]:
                self.discovery_state_changed.emit(_ScanDiscoveryState("unavailable", (0, 0)))
                self.devices_changed.emit(_ScannedDevices(["old"], (0, 0)))
                queued.set()
                release.wait(5)
            else:
                self.devices_changed.emit(_ScannedDevices(["new"], (0, 0)))
                shutdown.wait(5)

        def start(self):
            scans.append(self)
            super().start()

    class Owner(QObject):
        DEVICE_SCAN_DEBOUNCE_MS = 0
        set_continuous_scan = MainFrame.set_continuous_scan
        _start_scan_thread = MainFrame._start_scan_thread
        _stop_scan_thread = MainFrame._stop_scan_thread
        _on_scan_thread_finished = MainFrame._on_scan_thread_finished
        _on_scan_discovery_state = MainFrame._on_scan_discovery_state
        _schedule_scan_refresh = MainFrame._schedule_scan_refresh
        _publish_scanned_devices = MainFrame._publish_scanned_devices

    frame = Owner()
    frame._closing = False
    frame._scan_thread = None
    frame._scan_refresh_timer = QTimer(frame)
    frame._scan_refresh_timer.setSingleShot(True)
    frame._scan_refresh_timer.timeout.connect(frame._publish_scanned_devices)
    frame.adb_controller = Mock()
    frame.adb_controller.device_discovery_token.return_value = (0, 0)
    frame.left_panel = SimpleNamespace(
        set_device_discovery_state=states.append,
        device_context_snapshot=lambda: DeviceContextSnapshot((), (), "scanning"),
    )
    monkeypatch.setattr("gui.main_frame._ScanThread", Scan)
    monkeypatch.setattr(
        "core.settings_manager.AppSettings.instance", lambda: {"device_scan_interval_ms": 3000},
    )
    try:
        frame.set_continuous_scan(True)
        assert queued.wait(2)
        frame.set_continuous_scan(False)
        frame.set_continuous_scan(True)
        qt_application.processEvents()
        assert len(scans) == 1
        assert states == ["scanning", "empty"]
        assert not frame._scan_refresh_timer.isActive()
        frame.adb_controller.publish_detected_devices.assert_not_called()

        release.set()
        wait_until(qt_application, lambda: frame.adb_controller.publish_detected_devices.called)
        assert len(scans) == 2
        scans[0].discovery_state_changed.emit(_ScanDiscoveryState("unavailable", (0, 0)))
        scans[0].devices_changed.emit(_ScannedDevices(["old"], (0, 0)))
        frame._on_scan_thread_finished(scans[0])
        assert frame._scan_thread is scans[1]
        assert not frame._scan_refresh_timer.isActive()
        assert states == ["scanning", "empty", "scanning"]
        frame.adb_controller.publish_detected_devices.assert_called_once_with(
            ["new"], discovery_token=(0, 0),
        )
        old = weakref.ref(scans.pop(0))
        gc.collect()
        assert old() is None
        scans[0].discovery_state_changed.emit(_ScanDiscoveryState("unavailable", (0, 0)))
        assert states[-1] == "unavailable"
    finally:
        frame._closing = True
        release.set()
        shutdown.set()
        for scan in scans:
            scan.stop()
            assert scan.wait(2000)
        frame.deleteLater()


def test_scan_thread_waits_for_native_exit_before_restart():
    thread = Mock()
    thread.isRunning.return_value = False
    thread.wait.side_effect = [False, True]
    frame = SimpleNamespace(
        _scan_thread=thread,
        _scan_stop_requested=thread,
        _continuous_scan_enabled=True,
        _closing=False,
        _start_scan_thread=Mock(),
    )
    frame._on_scan_thread_finished = MethodType(MainFrame._on_scan_thread_finished, frame)
    with patch("gui.main_frame.QTimer.singleShot") as later:
        frame._on_scan_thread_finished(thread)
        assert frame._scan_thread is thread
        frame._start_scan_thread.assert_not_called()
        later.assert_called_once()
        later.call_args.args[-1]()
    assert thread.wait.call_args_list == [call(0), call(0)]
    assert frame._scan_thread is None
    assert frame._scan_stop_requested is None
    frame._start_scan_thread.assert_called_once()


def test_scan_thread_start_failure_allows_retry(monkeypatch):
    first = Mock()
    first.start.side_effect = RuntimeError("start failed")
    first.isRunning.return_value = False
    second = Mock()
    frame = SimpleNamespace(
        _closing=False, _scan_thread=None, _schedule_scan_refresh=Mock(),
        left_panel=Mock(), adb_controller=Mock(), _on_scan_discovery_state=Mock(),
        _on_scan_thread_finished=Mock(),
    )
    monkeypatch.setattr("gui.main_frame._ScanThread", Mock(side_effect=[first, second]))
    monkeypatch.setattr("core.settings_manager.AppSettings.instance", lambda: {})
    with pytest.raises(RuntimeError, match="start failed"):
        MainFrame._start_scan_thread(frame)
    assert frame._scan_thread is None
    frame.left_panel.set_device_discovery_state.assert_called_with("unavailable")
    MainFrame._start_scan_thread(frame)
    assert frame._scan_thread is second
    second.start.assert_called_once()


def test_main_frame_stop_scan_thread_uses_blocking_wait_on_close():
    frame = SimpleNamespace()
    frame._initial_refresh_timer = Mock()
    frame._initial_refresh_timer.isActive.return_value = False
    frame._scan_refresh_timer = Mock()
    frame._scan_refresh_timer.isActive.return_value = False
    frame._scan_thread = Mock()
    frame._scan_thread.isRunning.return_value = True
    frame._scan_thread.wait.return_value = True
    scan_thread = frame._scan_thread

    MainFrame._stop_scan_thread(frame, blocking=True)

    scan_thread.stop.assert_called_once()
    scan_thread.wait.assert_called_once_with(6000)
    assert frame._scan_thread is None


def test_main_frame_disabling_continuous_scan_releases_scanning_state():
    panel = SimpleNamespace(
        device_context_snapshot=lambda: DeviceContextSnapshot((), ("device-1",), "scanning"),
        set_device_discovery_state=Mock(),
    )
    frame = SimpleNamespace(
        left_panel=panel,
        _start_scan_thread=Mock(),
        _stop_scan_thread=Mock(),
    )

    MainFrame.set_continuous_scan(frame, False)

    assert frame._continuous_scan_enabled is False
    frame._stop_scan_thread.assert_called_once_with()
    panel.set_device_discovery_state.assert_called_once_with("ready")


def test_scan_thread_finish_restarts_after_fast_disable_enable_toggle():
    scan_thread = Mock()
    frame = SimpleNamespace(
        _scan_thread=scan_thread,
        _continuous_scan_enabled=True,
        _closing=False,
        _start_scan_thread=Mock(),
    )

    MainFrame._on_scan_thread_finished(frame, scan_thread)

    assert frame._scan_thread is None
    frame._start_scan_thread.assert_called_once_with()


def test_main_frame_device_selection_updates_home_action_cards():
    cards = {key: Mock() for key in ("app_mgr", "file_explorer", "logcat", "performance")}
    frame = SimpleNamespace(
        left_panel=SimpleNamespace(selected_devices=["device-1"]),
        _home_page=SimpleNamespace(tool_cards=cards),
        _sync_device_context=Mock(),
    )

    MainFrame._update_device_actions(frame)

    assert all(cards[key].setEnabled.call_args.args == (True,) for key in cards)
    frame._sync_device_context.assert_called_once_with()


def test_main_frame_keeps_home_feature_cards_openable_without_device():
    cards = {key: Mock() for key in ("app_mgr", "file_explorer", "logcat", "performance")}
    frame = SimpleNamespace(
        left_panel=SimpleNamespace(selected_devices=[]),
        _home_page=SimpleNamespace(tool_cards=cards),
        _sync_device_context=Mock(),
    )

    MainFrame._update_device_actions(frame)

    for card in cards.values():
        card.setEnabled.assert_called_once_with(True)
        card.setToolTip.assert_called_once_with("打开后可前往设备页选择操作设备")
    frame._sync_device_context.assert_called_once_with()


def test_main_frame_workspace_route_is_forwarded_without_top_level_window():
    page = Mock()
    page.supports_route.return_value = True
    events = []

    def open_route(route):
        page.current_route = route
        events.append(("open", route))
        return True

    page.open_route.side_effect = open_route
    switch_to = Mock(
        side_effect=lambda target, **_kwargs: events.append(("switch", target))
    )
    frame = SimpleNamespace(
        _workspace_pages={"system": page},
        switchTo=switch_to,
        log_service=Mock(),
    )

    assert MainFrame._open_workspace_feature(
        frame,
        "system",
        "performance",
        device_id="device-1",
        payload={"package_name": "com.example.app"},
    )

    route = WorkspaceRoute(
        "system",
        "performance",
        "device-1",
        {"package_name": "com.example.app"},
    )
    switch_to.assert_called_once_with(
        page,
        _target_location=WorkspaceRoute("system", "performance", "device-1"),
    )
    page.open_route.assert_called_once_with(route)
    assert events == [("open", route), ("switch", page)]


def test_main_frame_unknown_workspace_route_does_not_switch_page():
    page = Mock()
    page.supports_route.return_value = False
    frame = SimpleNamespace(
        _workspace_pages={"system": page},
        switchTo=Mock(),
        log_service=Mock(),
    )

    assert not MainFrame._open_workspace_feature(frame, "system", "missing")
    frame.switchTo.assert_not_called()
    page.open_route.assert_not_called()
    frame.log_service.log.assert_called_once_with(
        "WARNING",
        "Unknown workspace route: system/missing",
    )


def test_main_frame_syncs_device_context_to_every_task_page():
    home = Mock()
    pages = {key: Mock() for key in ("devices", "apps", "system")}
    labels = {"device-1": "Demo Current model", "device-2": "Device 2"}
    bar = Mock()
    bar.device_display_name.side_effect = labels.__getitem__
    bar.device_labels.return_value = labels
    frame = SimpleNamespace(
        left_panel=SimpleNamespace(
            device_context_snapshot=lambda: DeviceContextSnapshot(
                ("device-1",), ("device-1", "device-2"), "ready",
            ),
            app_panel=SimpleNamespace(set_device_labels=Mock()),
            remote_panel=None,
        ),
        adb_controller=SimpleNamespace(action_results=SimpleNamespace(set_target_labels=Mock())),
        _home_page=home,
        _global_device_bar=bar,
        _device_hub=Mock(),
        stackedWidget=Mock(),
        _current_feature_host=lambda: None,
        _workspace_pages=pages,
        _workspace_feature_hosts={},
        _pending_package_device="",
        _device_metadata={"device-1": {"Model": "Current model"}},
    )
    frame._sync_global_session_controls = Mock(
        side_effect=lambda: MainFrame._sync_global_session_controls(frame),
    )
    frame._sync_device_metadata = lambda devices: MainFrame._sync_device_metadata(frame, devices)
    frame._sync_device_labels = lambda: MainFrame._sync_device_labels(frame)

    with patch(
        "gui.main_frame.DeviceStore.get_full_devices_info",
        return_value=[{"ip": "device-1", "Brand": "Demo", "Model": "Cached model"}],
    ):
        MainFrame._sync_device_context(frame)

    expected = (["device-1"], ["device-1", "device-2"], "ready")
    home.set_device_context.assert_called_once_with(*expected)
    frame._global_device_bar.set_context.assert_called_once_with(
        tuple(expected[0]), tuple(expected[1]), expected[2],
    )
    frame._device_hub.set_device_context.assert_called_once_with(*expected)
    frame._global_device_bar.set_device_labels.assert_called_once_with(labels)
    frame._device_hub.set_device_metadata.assert_called_once_with([
        {"ip": "device-1", "Brand": "Demo", "Model": "Current model"},
        {"ip": "device-2", "name": labels["device-2"]},
    ])
    frame._device_hub.set_device_labels.assert_called_once_with(labels)
    frame.adb_controller.action_results.set_target_labels.assert_called_once_with(labels)
    frame.left_panel.app_panel.set_device_labels.assert_called_once_with(labels)
    frame._sync_global_session_controls.assert_called_once_with()
    for page in pages.values():
        page.set_device_context.assert_called_once_with(*expected)


def test_main_frame_always_on_top_updates_state_without_recreating_window_when_native_fails(
    monkeypatch,
):
    monkeypatch.setattr("gui.main_frame.os", SimpleNamespace(name="nt"))
    _app = QApplication.instance() or QApplication([])
    frame = SimpleNamespace()
    frame._always_on_top = False
    frame._set_always_on_top_native = Mock(return_value=False)
    frame.setWindowFlags = Mock()
    frame.show = Mock()
    pin_card = Mock()
    pin_card.isChecked.return_value = False
    frame._settings_page = SimpleNamespace(pin_card=pin_card)
    frame._refresh_always_on_top_button = lambda: MainFrame._refresh_always_on_top_button(frame)

    with patch("core.settings_manager.AppSettings") as settings_cls:
        settings = settings_cls.instance.return_value
        MainFrame.set_always_on_top(frame, True)

    assert frame._always_on_top is True
    frame._set_always_on_top_native.assert_called_once_with(True)
    frame.setWindowFlags.assert_not_called()
    frame.show.assert_not_called()
    settings.set.assert_called_once_with("always_on_top", True)
    pin_card.setChecked.assert_called_once_with(True)


def test_main_frame_always_on_top_native_path_does_not_recreate_window(monkeypatch):
    monkeypatch.setattr("gui.main_frame.os", SimpleNamespace(name="nt"))
    _app = QApplication.instance() or QApplication([])
    frame = SimpleNamespace()
    frame._always_on_top = False
    frame._set_always_on_top_native = Mock(return_value=True)
    frame.show = Mock()
    pin_card = Mock()
    pin_card.isChecked.return_value = False
    frame._settings_page = SimpleNamespace(pin_card=pin_card)
    frame._refresh_always_on_top_button = lambda: MainFrame._refresh_always_on_top_button(frame)

    with patch("core.settings_manager.AppSettings") as settings_cls:
        settings = settings_cls.instance.return_value
        MainFrame.set_always_on_top(frame, True)

    frame._set_always_on_top_native.assert_called_once_with(True)
    frame.show.assert_not_called()
    settings.set.assert_called_once_with("always_on_top", True)
    pin_card.setChecked.assert_called_once_with(True)


def test_main_frame_signal_maps_keep_expected_coverage():
    frame = SimpleNamespace(_request_current_package=Mock())
    lp = Mock()
    ac = Mock()

    signal_map = (
        MainFrame._device_signal_map(frame, lp, ac)
        + MainFrame._app_signal_map(frame, lp, ac)
        + MainFrame._testing_signal_map(frame, lp, ac)
        + MainFrame._system_signal_map(frame, lp, ac)
    )

    from controllers.action_catalog import ACTION_SIGNALS

    connected_names = [signal._mock_name for signal, _handler in signal_map]
    assert set(connected_names) == set(ACTION_SIGNALS)
    assert len(connected_names) == len(set(connected_names))
    assert (lp.system_service_requested, ac.system_service) in signal_map
    assert (lp.shell_command_requested, ac.run_shell_command) in signal_map
    assert (lp.get_program_requested, frame._request_current_package) in signal_map
    assert (lp.get_program_requested, ac.get_current_package) not in signal_map
    package_handler = next(
        handler for signal, handler in signal_map if signal is lp.get_program_requested
    )
    package_handler(["device-1"])
    frame._request_current_package.assert_called_once_with(["device-1"])
    ac.get_current_package.assert_not_called()
    assert (lp.connect_requested, ac.connect_device) in signal_map
    assert (lp.open_deep_link_requested, ac.open_deep_link) in signal_map
    assert (lp.disable_app_requested, ac.disable_app) in signal_map
    assert (
        lp.disable_app_for_user_requested,
        ac.disable_app_for_user,
    ) in signal_map
    assert (lp.dumpsys_battery_requested, ac.dumpsys_battery) in signal_map
    assert (lp.screen_record_batch_requested, ac.start_screen_record) in signal_map
    assert (lp.start_monkey_batch_requested, ac.run_monkey_test) in signal_map
    assert (lp.top_snapshot_requested, ac.top_snapshot) in signal_map
    assert (lp.gfxinfo_requested, ac.gfxinfo) in signal_map
    assert (lp.wakelocks_requested, ac.wakelocks) in signal_map
    assert (lp.netstats_detail_requested, ac.netstats_detail) in signal_map
    assert (lp.dumpsys_service_requested, ac.dumpsys_service) in signal_map
    assert (lp.kernel_version_requested, ac.kernel_version) in signal_map
    assert (lp.cpu_info_requested, ac.cpu_info) in signal_map
    assert (lp.stop_screen_record_batch_requested, ac.stop_screen_record) in signal_map
    assert (lp.kill_monkey_batch_requested, ac.kill_monkey) in signal_map
    assert (lp.emu_geo_requested, ac.emu_geo) in signal_map


def test_main_frame_scan_refresh_debounce_collapses_bursts():
    frame = SimpleNamespace()
    frame.adb_controller = Mock()
    frame._scan_refresh_timer = Mock()
    frame._pending_scanned_devices = []
    frame.DEVICE_SCAN_DEBOUNCE_MS = 20

    MainFrame._schedule_scan_refresh(frame, ["device-1"])
    MainFrame._schedule_scan_refresh(frame, ["device-1", "device-2"])
    MainFrame._schedule_scan_refresh(frame, ["device-3"])
    MainFrame._publish_scanned_devices(frame)

    assert frame._scan_refresh_timer.start.call_args_list == [call(20), call(20), call(20)]
    frame.adb_controller.refresh_devices.assert_not_called()
    frame.adb_controller.publish_detected_devices.assert_called_once_with(["device-3"])
    frame.adb_controller._process_device_list.assert_not_called()


def test_manual_refresh_failure_invalidates_continuous_scan_snapshot():
    frame = SimpleNamespace(
        left_panel=Mock(),
        _task_history=None,
        _task_page=None,
        _scan_thread=Mock(),
    )

    with patch("gui.main_frame.QTimer.singleShot") as single_shot:
        MainFrame._on_operation_completed(frame, "refresh", False, "adb unavailable")

    frame._scan_thread.invalidate_snapshot.assert_called_once_with()
    single_shot.assert_called_once()


def test_main_frame_device_refresh_uses_side_panel_state_owner():
    frame = SimpleNamespace(left_panel=Mock())

    MainFrame._request_device_refresh(frame)

    frame.left_panel.request_device_refresh.assert_called_once_with()
    frame.left_panel.signals.refresh_devices_requested.emit.assert_not_called()


@pytest.mark.parametrize("mode", ["normal", "hidden", "minimized", "maximized"])
@pytest.mark.parametrize("initial,enabled", [(False, True), (True, False)])
def test_main_frame_nonwindows_always_on_top_preserves_qt_window(
    monkeypatch, qt_application, mode, initial, enabled
):
    frame = QWidget()
    frame._always_on_top = initial
    frame._settings_page = None
    frame._refresh_always_on_top_button = lambda: MainFrame._refresh_always_on_top_button(frame)
    frame._set_always_on_top_native = Mock(side_effect=AssertionError("Windows API called"))
    frame.setGeometry(70, 90, 520, 360)
    frame.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, initial)
    if mode == "normal":
        frame.show()
    elif mode == "minimized":
        frame.showMinimized()
    elif mode == "maximized":
        frame.showMaximized()
    qt_application.processEvents()
    visible, state, geometry = frame.isVisible(), frame.windowState(), frame.geometry()
    monkeypatch.setattr("gui.main_frame.os", SimpleNamespace(name="posix"))
    try:
        with patch("core.settings_manager.AppSettings") as settings_cls:
            MainFrame.set_always_on_top(frame, enabled)
        assert bool(frame.windowFlags() & Qt.WindowType.WindowStaysOnTopHint) is enabled
        assert frame.isVisible() is visible
        assert frame.windowState() == state
        assert frame.geometry() == geometry
        assert frame._always_on_top is enabled
        settings_cls.instance.return_value.set.assert_called_once_with("always_on_top", enabled)
    finally:
        frame.close()
        frame.deleteLater()
        qt_application.processEvents()


@pytest.mark.parametrize("active,minimized", [(False, False), (True, False), (True, True)])
def test_main_frame_nonwindows_always_on_top_focus_policy(active, minimized):
    flags = Qt.WindowType.Window
    frame = SimpleNamespace(
        windowFlags=lambda: flags,
        isVisible=lambda: True,
        windowState=lambda: (
            Qt.WindowState.WindowMinimized if minimized else Qt.WindowState.WindowNoState
        ),
        saveGeometry=lambda: b"geometry",
        isActiveWindow=lambda: active,
        focusWidget=lambda: focus,
        testAttribute=lambda attribute: False,
        restoreGeometry=Mock(return_value=True),
        setWindowState=Mock(),
        setAttribute=Mock(),
        show=Mock(),
        isMinimized=lambda: minimized,
        activateWindow=Mock(),
    )
    focus = SimpleNamespace(setFocus=Mock())

    def set_flag(flag, enabled):
        nonlocal flags
        flags = flags | flag if enabled else flags & ~flag

    frame.setWindowFlag = set_flag
    assert MainFrame._set_always_on_top_qt(frame, True) is True
    assert bool(flags & Qt.WindowType.WindowStaysOnTopHint)
    assert frame.activateWindow.call_count == int(active and not minimized)
    assert focus.setFocus.call_count == int(active and not minimized)
    assert frame.setAttribute.call_args_list == [
        call(Qt.WidgetAttribute.WA_ShowWithoutActivating, not active),
        call(Qt.WidgetAttribute.WA_ShowWithoutActivating, False),
    ]


def test_main_frame_nonwindows_always_on_top_refusal_does_not_claim_applied(monkeypatch):
    frame = SimpleNamespace(
        _always_on_top=False,
        windowFlags=lambda: Qt.WindowType.Window,
        _refresh_always_on_top_button=Mock(),
    )
    monkeypatch.setattr("gui.main_frame.os", SimpleNamespace(name="posix"))
    with (
        patch.object(MainFrame, "_set_always_on_top_qt", return_value=False),
        patch("gui.main_frame._debug_log") as log,
        patch("core.settings_manager.AppSettings") as settings_cls,
    ):
        MainFrame.set_always_on_top(frame, True)
    assert frame._always_on_top is False
    assert log.call_args.kwargs["phase"] == "deferred"
    settings_cls.instance.return_value.set.assert_called_once_with("always_on_top", False)
