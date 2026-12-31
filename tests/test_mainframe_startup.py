"""主窗分段启动、默认同步兼容和中断清理的无设备回归。"""

import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QObject, QPoint, QProcess, QSize, QTimer
from PySide6.QtTest import QSignalSpy
from PySide6.QtWidgets import QWidget
from shiboken6 import isValid

from core.settings_manager import AppSettings
from gui.main_frame import MainFrame
from services.tasks.action_results import ActionResults
from tests.test_main_window_layout import _FakeScreen, _FakeScreenAdapter, _MainFrameSettings
from tests.ui_geometry_helpers import wait_for_stable_geometry, wait_until

STARTUP_POSITIONS = (40, 45, 50, 55, 60, 65, 70, 75, 78, 82, 85, 95)


def test_save_path_refresh_never_probes_external_directory(isolated_app_settings, monkeypatch):
    """外置盘断开后仍应展示用户选择的值，重绘不能触发磁盘探测。"""
    import os

    configured = "external/unchanged"
    isolated_app_settings.set("save_directory", configured)
    card = Mock()
    frame = SimpleNamespace(_settings_page=SimpleNamespace(save_card=card))
    isdir = os.path.isdir

    def reject_probe(path):
        assert path != configured
        return isdir(path)

    monkeypatch.setattr(os.path, "isdir", reject_probe)
    assert MainFrame._refresh_save_path(frame) == configured
    card.setContent.assert_called_once_with(configured)


def test_failed_discovery_setup_can_retry_and_reuses_runtime(monkeypatch):
    """启动失败不能封死重试入口，也不能创建两份监控实例。"""
    runtime = Mock()
    runtime.schedule.side_effect = [RuntimeError("schedule"), None]
    factory = Mock(return_value=runtime)
    monkeypatch.setattr("gui.adapters.adb_runtime.QtAdbRuntime", factory)
    settings = Mock()
    settings.get.side_effect = {"continuous_device_scan": True, "device_scan_interval_ms": None}.get
    monkeypatch.setattr(AppSettings, "instance", lambda: settings)
    frame = SimpleNamespace(
        _startup_complete=True, _closing=False, _startup_services_started=False,
        _settings_page=Mock(), _ios_discovery=Mock(), _start_device_discovery=Mock(),
        _update_adb_environment=Mock(), _log_adb_environment=Mock(),
    )
    frame._bootstrap_adb_async = lambda: MainFrame._bootstrap_adb_async(frame)
    with pytest.raises(RuntimeError, match="schedule"):
        MainFrame._start_startup_services(frame)
    assert not frame._startup_services_started
    MainFrame._start_startup_services(frame)
    MainFrame._start_startup_services(frame)
    assert frame._startup_services_started
    assert runtime.schedule.call_count == 2
    factory.assert_called_once_with(frame)
    frame._ios_discovery.configure.assert_called_with(True, 15000)


@pytest.fixture
def startup(qt_application, monkeypatch):
    settings = _MainFrameSettings()
    settings._save_timer = None
    settings._save_atomic = Mock(return_value=True)
    monkeypatch.setattr(AppSettings, "instance", classmethod(lambda _cls: settings))
    logger = Mock()
    logger.diagnostics.entries = ()
    logger.diagnostics.text.return_value = ""
    monkeypatch.setattr("gui.main_frame.LogService", lambda: logger)
    controllers = []

    def controller_factory(_logger, *, apk_picker, device_lifecycle, load_device_history=True):
        controller = Mock()
        controller.signals = Mock()
        controller.action_results = ActionResults(controller.signals.action_result_changed.emit)
        controller.operation_manager.active_snapshot.return_value = ()
        controller.history_load_requested = load_device_history
        controller.apk_picker = apk_picker
        controller.device_lifecycle = device_lifecycle
        controllers.append(controller)
        return controller

    monkeypatch.setattr("gui.main_frame.ADBController", controller_factory)
    bootstrap = Mock()
    detection = Mock()
    monkeypatch.setattr(MainFrame, "_bootstrap_adb_async", bootstrap)
    monkeypatch.setattr(
        "gui.widgets.adb_client_card.AdbClientSettingCard.start_detection", detection,
    )
    frames = []

    def create(**kwargs):
        frame = MainFrame(**kwargs)
        frames.append(frame)
        return frame

    yield create, bootstrap, detection, controllers
    for frame in frames:
        if not isValid(frame):
            continue
        aborted = QSignalSpy(frame.startup_aborted)
        frame.abort_startup()
        wait_until(qt_application, lambda: not isValid(frame) or aborted.count() == 1)
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def page_names(frame):
    return [frame.stackedWidget.widget(index).objectName()
            for index in range(frame.stackedWidget.count())]


@pytest.mark.parametrize("deferred", [False, True])
@pytest.mark.parametrize("width,font_size,theme", [
    (1280, 12, "Light"), (1120, 12, "Light"), (1000, 12, "Dark"),
    (1280, 22, "Dark"), (860, 22, "Light"),
    (1120, "Auto", "Light"), (1000, "Auto", "Dark"),
])
def test_home_first_paint_uses_final_navigation_and_card_geometry(
    startup, qt_application, monkeypatch, deferred, width, font_size, theme,
):
    """首次显示就交付最终导航宽度与卡片排布，不把布局收敛暴露给用户。"""
    from qfluentwidgets import NavigationDisplayMode

    from gui.pages.home import ActionCard
    from gui.styles import BaseStyles

    settings = AppSettings.instance()
    settings.values.update(
        window_width=width, window_height=780, ui_font_size=font_size, mica_enabled=False,
    )
    monkeypatch.setattr("models.device_store.DeviceStore.get_basic_devices_info", lambda: [])
    monkeypatch.setattr("models.device_store.DeviceStore.get_full_devices_info", lambda *_: [])
    BaseStyles.reload_from_settings()
    BaseStyles.switch_theme(theme)
    create, _bootstrap, _detection, _controllers = startup
    frame = create(
        deferred_startup=deferred,
        screen_adapter=_FakeScreenAdapter(_FakeScreen("startup", QSize(1600, 1000))),
    )
    if deferred:
        while frame.advance_startup() is not None:
            qt_application.processEvents()
    assert frame.width() == width
    home = frame._home_page
    cards = home.findChildren(ActionCard)

    def geometry():
        widgets = (home, home.viewport(), home.banner, *cards)
        return (
            frame.navigationInterface.width(),
            tuple((widget.mapTo(frame, QPoint()), widget.size()) for widget in widgets),
            home.widget().height(), home.verticalScrollBar().maximum(),
        )

    class FirstPaint(QObject):
        def __init__(self, parent):
            super().__init__(parent)
            self.snapshots = []

        def eventFilter(self, _watched, event):  # noqa: N802
            if event.type() == QEvent.Type.Paint:
                self.snapshots.append(geometry())
            return False

    probe = FirstPaint(home)
    home.viewport().installEventFilter(probe)
    frame.show()
    wait_until(qt_application, lambda: bool(probe.snapshots))
    panel = frame.navigationInterface.panel
    assert probe.snapshots[0][0] == frame.NAVIGATION_COMPACT_WIDTH
    assert panel.displayMode == NavigationDisplayMode.COMPACT
    wait_until(qt_application, lambda: (
        panel.displayMode == NavigationDisplayMode.COMPACT
        and frame.navigationInterface.width() == frame.NAVIGATION_COMPACT_WIDTH
        and panel.menuButton.isVisibleTo(frame)
        and not frame._navigation_layout_timer.isActive()
        and not frame._navigation_reflow_timer.isActive()
        and frame.left_panel._responsive_coordinator.diagnostics.stable
    ))
    wait_for_stable_geometry(qt_application, (home, home.banner, *cards))
    assert all(snapshot == geometry() for snapshot in probe.snapshots)


@pytest.mark.parametrize("deferred", [False, True])
@pytest.mark.parametrize("preloaded", [False, True])
def test_mainframe_injects_one_picker_without_opening_dialog(
    startup, monkeypatch, deferred, preloaded,
):
    from PySide6.QtWidgets import QFileDialog

    from gui.adapters.apk_file_picker import QtApkFilePicker

    single = Mock(return_value=("", ""))
    multiple = Mock(return_value=([], ""))
    monkeypatch.setattr(QFileDialog, "getOpenFileName", single)
    monkeypatch.setattr(QFileDialog, "getOpenFileNames", multiple)
    create, _bootstrap, _detection, controllers = startup
    frames = []
    for _ in range(2):
        frame = create(deferred_startup=deferred, device_history_loaded=preloaded)
        if deferred:
            for _position in STARTUP_POSITIONS:
                frame.advance_startup()
        frames.append(frame)
    single.assert_not_called()
    multiple.assert_not_called()
    first, second = controllers
    assert isinstance(first.apk_picker, QtApkFilePicker)
    assert isinstance(second.apk_picker, QtApkFilePicker)
    assert first.apk_picker is not second.apk_picker
    for controller, frame in zip(controllers, frames):
        assert controller.history_load_requested is not preloaded
        assert controller.apk_picker.select_one() is None
        assert single.call_args.args[0] is frame


def test_preloaded_history_is_visible_without_requesting_another_load(startup, monkeypatch):
    from models.device_store import DeviceStore

    monkeypatch.setattr(DeviceStore, "_devices", {
        "wifi": {"ip": "192.0.2.10:5555", "Brand": "Demo", "Model": "Saved"},
    })
    create, _bootstrap, _detection, controllers = startup
    frame = create(deferred_startup=True, device_history_loaded=True)
    frame.advance_startup()
    history = frame.left_panel.connection_history()
    assert any("192.0.2.10:5555" in str(item) for item in history)
    assert controllers[0].history_load_requested is False


@pytest.mark.parametrize("deferred", [False, True])
@pytest.mark.parametrize("preloaded", [False, True])
def test_mainframe_injects_distinct_lazy_device_lifecycles(
    startup, monkeypatch, deferred, preloaded,
):
    from gui.adapters.device_connection_lifecycle import QtDeviceConnectionLifecycle
    from services.adb_pairing import PairingOutcome

    invalidate = Mock()
    notify = Mock()
    monkeypatch.setattr(MainFrame, "invalidate_wireless_pairing", invalidate)
    monkeypatch.setattr(MainFrame, "note_adb_server_restarted", notify)
    create, _bootstrap, _detection, controllers = startup
    frames = []
    for _ in range(2):
        frame = create(deferred_startup=deferred, device_history_loaded=preloaded)
        if deferred:
            for _position in STARTUP_POSITIONS:
                frame.advance_startup()
        frames.append(frame)
    invalidate.assert_not_called()
    notify.assert_not_called()
    assert all(frame._adb_pairing is None for frame in frames)
    assert all(isinstance(c.device_lifecycle, QtDeviceConnectionLifecycle) for c in controllers)
    assert controllers[0].device_lifecycle is not controllers[1].device_lifecycle
    outcome = PairingOutcome(
        request_id=4, context_revision=7, paired=True, connected=True,
        reason="connected", state="Connected", device_id="synthetic-transport",
    )
    guards = []
    for controller, frame in zip(controllers, frames):
        assert controller.history_load_requested is not preloaded
        frame._adb_pairing = SimpleNamespace(
            context_revision=7, accepts_outcome=lambda value: value is outcome,
        )
        guard = controller.device_lifecycle.capture_wireless_history(outcome)
        assert guard is not None and guard.is_current()
        guards.append(guard)
    replacement = SimpleNamespace(
        _closing=False, _adb_pairing=frames[0]._adb_pairing,
        invalidate_wireless_pairing=Mock(), note_adb_server_restarted=Mock(),
    )
    controllers[0].window_owner = replacement
    controllers[0].device_lifecycle.invalidate_wireless_pairing("server_restart")
    controllers[0].device_lifecycle.note_adb_server_restarted()
    replacement.invalidate_wireless_pairing.assert_called_once_with("server_restart")
    replacement.note_adb_server_restarted.assert_called_once_with()
    assert not guards[0].is_current()
    assert guards[1].is_current()
    invalidate.assert_not_called()
    notify.assert_not_called()
    for frame in frames:
        frame._adb_pairing = None


@pytest.mark.parametrize("preloaded", [False, True])
def test_controller_loads_history_by_default_and_honors_explicit_preload(
    startup, tmp_path, monkeypatch, preloaded,
):
    from controllers import ADBController
    from models.device_store import DeviceStore

    target = tmp_path / "history.yaml"
    target.write_text("wifi:\n  ip: 192.0.2.10:5555\n", encoding="utf-8")
    monkeypatch.setattr(DeviceStore, "_file_path", str(target))
    monkeypatch.setattr(DeviceStore, "_devices", {})
    controller = (ADBController(Mock(), load_device_history=False) if preloaded
                  else ADBController(Mock()))
    try:
        assert dict(DeviceStore.get_all()) == (
            {} if preloaded else {"wifi": {"ip": "192.0.2.10:5555"}}
        )
    finally:
        controller.shutdown()


def test_default_constructor_keeps_synchronous_startup_and_deferral_matches_it(
    startup, qt_application,
):
    create, bootstrap, detection, controllers = startup
    immediate = create()
    assert immediate._layout_ready
    assert immediate.advance_startup() is None
    assert bootstrap.call_count == 1
    qt_application.processEvents()
    assert detection.call_count == 1

    deferred = create(deferred_startup=True)
    assert not deferred.isVisible()
    assert not deferred._layout_ready
    assert len(controllers) == 1
    for position in STARTUP_POSITIONS:
        assert deferred.advance_startup() == position
        events = []
        QTimer.singleShot(0, lambda: events.append("tick"))
        wait_until(qt_application, lambda: bool(events))
        assert not deferred.isVisible()
        assert bootstrap.call_count == 1
        assert detection.call_count == 1
    assert deferred._layout_ready
    assert page_names(deferred) == page_names(immediate)
    connections = controllers[-1].signals.operation_completed.connect.call_count
    for _ in range(3):
        assert deferred.advance_startup() is None
    assert controllers[-1].signals.operation_completed.connect.call_count == connections
    deferred.show()
    qt_application.processEvents()
    assert bootstrap.call_count == 2
    assert detection.call_count == 2
    deferred.hide()
    deferred.show()
    qt_application.processEvents()
    assert bootstrap.call_count == 2
    assert detection.call_count == 2


@pytest.mark.parametrize("completed_steps", range(len(STARTUP_POSITIONS) + 1))
def test_partial_startup_abort_releases_window_once_without_starting_adb(
    startup, qt_application, completed_steps,
):
    create, bootstrap, detection, controllers = startup
    frame = create(deferred_startup=True)
    for _ in range(completed_steps):
        frame.advance_startup()
        qt_application.processEvents()
    children = frame.findChildren(QWidget)
    library = getattr(frame, "run_library", None)
    aborted = QSignalSpy(frame.startup_aborted)
    frame.abort_startup()
    frame.abort_startup()
    wait_until(qt_application, lambda: aborted.count() == 1)
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert not isValid(frame)
    assert all(not isValid(child) for child in children)
    assert bootstrap.call_count == detection.call_count == 0
    if controllers:
        controllers[0].shutdown.assert_called_once_with()
    if library is not None:
        assert library._queue.close(0)


def test_stage_failure_preserves_exception_and_cleans_partial_children(
    startup, qt_application, monkeypatch,
):
    create, bootstrap, detection, _controllers = startup
    frame = create(deferred_startup=True)
    leaked = []

    def broken_settings(_owner, parent, **_kwargs):
        child = QWidget(parent)
        timer = QTimer(child)
        timer.start(1000)
        leaked.extend((child, timer))
        raise ValueError("synthetic settings failure")

    monkeypatch.setattr("gui.workspace_builder.SettingsPage", broken_settings)
    for position in (position for position in STARTUP_POSITIONS if position < 82):
        assert frame.advance_startup() == position
    with pytest.raises(ValueError, match="synthetic settings failure"):
        frame.advance_startup()
    aborted = QSignalSpy(frame.startup_aborted)
    frame.abort_startup()
    wait_until(qt_application, lambda: aborted.count() == 1)
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert all(not isValid(child) for child in leaked)
    assert bootstrap.call_count == detection.call_count == 0


def test_close_during_partial_startup_uses_abort_barrier(startup, qt_application):
    create, bootstrap, _detection, controllers = startup
    frame = create(deferred_startup=True)
    frame.advance_startup()
    aborted = QSignalSpy(frame.startup_aborted)
    frame.close()
    wait_until(qt_application, lambda: aborted.count() == 1)
    controllers[0].shutdown.assert_called_once_with()
    assert bootstrap.call_count == 0


def test_auxiliary_pages_yield_between_construction_and_allow_cancellation(
    startup, qt_application, monkeypatch,
):
    """任务内容、外壳、设置和首页分别让出事件循环，后续页面不会抢先创建。"""
    import gui.workspace_builder as module

    events = []
    for name in ("TaskCenterPage", "GalleryPage", "SettingsPage", "HomePage"):
        original = getattr(module, name)

        def construct(*args, _name=name, _original=original, **kwargs):
            events.append(_name)
            QTimer.singleShot(0, lambda: events.append(f"after-{_name}"))
            return _original(*args, **kwargs)

        monkeypatch.setattr(module, name, construct)
    create, bootstrap, detection, _controllers = startup
    frame = create(deferred_startup=True)
    while frame.advance_startup() != 70:
        pass
    for name in ("TaskCenterPage", "GalleryPage", "SettingsPage", "HomePage"):
        frame.advance_startup()
        assert events[-1] == name
        wait_until(qt_application, lambda: events[-1] == f"after-{name}")
    assert not frame._layout_ready
    assert not frame.navigationInterface.isEnabled()
    assert bootstrap.call_count == detection.call_count == 0


def test_abort_releases_overview_scroll_areas_before_they_are_mounted(startup, qt_application):
    create, _bootstrap, _detection, _controllers = startup
    frame = create(deferred_startup=True)
    frame.advance_startup()
    unmounted = [frame.left_panel.device_widget,
                 *frame.left_panel._tab_scroll_areas.values()]
    aborted = QSignalSpy(frame.startup_aborted)
    frame.abort_startup()
    wait_until(qt_application, lambda: aborted.count() == 1)
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert all(not isValid(widget) for widget in unmounted)


def test_side_panel_constructor_failure_releases_unmounted_roots(
    startup, qt_application, monkeypatch,
):
    """协调器构造未返回时抛错，已建根控件也必须归主窗释放。"""
    from gui.panels.side_panel import SidePanel

    create, _bootstrap, _detection, _controllers = startup
    frame = create(deferred_startup=True)
    roots = []

    def fail_first_tab(panel, _index):
        roots.extend([panel.device_widget, *panel._tab_scroll_areas.values()])
        raise ValueError("synthetic side panel failure")

    monkeypatch.setattr(SidePanel, "_ensure_tab_loaded", fail_first_tab)
    with pytest.raises(ValueError, match="synthetic side panel failure"):
        frame.advance_startup()
    aborted = QSignalSpy(frame.startup_aborted)
    frame.abort_startup()
    wait_until(qt_application, lambda: aborted.count() == 1)
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert len(roots) == 4
    assert all(not isValid(widget) for widget in roots)


@pytest.mark.parametrize("panel_name", ["apps", "system", "remote"])
def test_overview_build_failure_releases_root_before_scroll_mount(
    startup, qt_application, monkeypatch, panel_name,
):
    from gui.panels.app_panel import AppPanel
    from gui.panels.remote_panel_form import RemotePanelForm
    from gui.panels.system_panel import SystemPanel

    create, _bootstrap, _detection, _controllers = startup
    frame = create(deferred_startup=True)
    roots = []

    def broken_header(owner, layout=None):
        roots.append(layout.parentWidget() if layout is not None else owner._root)
        raise ValueError("synthetic overview failure")

    panel_class, hook = {
        "apps": (AppPanel, "_build_apps_header"),
        "system": (SystemPanel, "_build_system_header"),
        "remote": (RemotePanelForm, "_build_session"),
    }[panel_name]
    monkeypatch.setattr(panel_class, hook, broken_header)
    with pytest.raises(ValueError, match="synthetic overview failure"):
        while frame.advance_startup() is not None:
            pass
    aborted = QSignalSpy(frame.startup_aborted)
    frame.abort_startup()
    wait_until(qt_application, lambda: aborted.count() == 1)
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert len(roots) == 1
    assert not isValid(roots[0])


def test_partial_workspace_rejects_navigation_until_startup_completes(startup):
    create, _bootstrap, _detection, _controllers = startup
    frame = create(deferred_startup=True)
    for position in STARTUP_POSITIONS[:-2]:
        assert frame.advance_startup() == position
    assert not frame._open_workspace_feature("apps", "overview")


def test_abort_waits_for_library_read_without_blocking_qt(startup, qt_application, monkeypatch):
    from services.run_library import RunLibrary

    entered = threading.Event()
    release = threading.Event()
    original_load = RunLibrary.load

    def slow_load(library):
        entered.set()
        assert release.wait(3)
        return original_load(library)

    monkeypatch.setattr(RunLibrary, "load", slow_load)
    create, _bootstrap, _detection, _controllers = startup
    frame = create(deferred_startup=True)
    try:
        frame.advance_startup()
        frame.advance_startup()
        assert entered.wait(1)
        aborted = QSignalSpy(frame.startup_aborted)
        frame.abort_startup()
        qt_application.processEvents()
        assert aborted.count() == 0
        QTimer.singleShot(0, release.set)
        wait_until(qt_application, lambda: aborted.count() == 1)
        assert frame.run_library._queue.close(0)
    finally:
        release.set()


def test_abort_before_queued_client_warmup_prevents_detection(startup, qt_application):
    create, _bootstrap, detection, _controllers = startup
    frame = create(deferred_startup=True)
    while frame.advance_startup() is not None:
        pass
    aborted = QSignalSpy(frame.startup_aborted)
    frame.show()
    frame.abort_startup()
    wait_until(qt_application, lambda: aborted.count() == 1)
    assert detection.call_count == 0


@pytest.mark.parametrize("independent_splash", [False, True])
def test_real_startup_controller_hands_splash_to_deferred_mainframe_once(
    startup, qt_application, independent_splash,
):
    from core.startup_diagnostics import StartupDiagnostics
    from gui.startup import StartupController
    from gui.startup_process import StartupSplashProcess
    from gui.startup_stages import WindowStartupStage
    from gui.widgets.startup_splash import StartupSplash

    create, bootstrap, detection, _controllers = startup
    splash = StartupSplashProcess() if independent_splash else StartupSplash()
    coordinator = StartupController(splash)
    trace = StartupDiagnostics()
    coordinator.diagnostics = trace
    ready = []
    coordinator.ready.connect(ready.append)
    positions = []

    def stages():
        frame = create(deferred_startup=True)
        coordinator.set_window(frame)
        while (position := frame.advance_startup()) is not None:
            positions.append(position)
            assert bootstrap.call_count == detection.call_count == 0
            yield WindowStartupStage(position).diagnostic_name, position

    try:
        coordinator.start(stages())
        wait_until(qt_application, lambda: bool(ready))
        assert positions == list(STARTUP_POSITIONS)
        for position in positions:
            name = WindowStartupStage(position).diagnostic_name
            entries = [line for line in trace.text().splitlines() if f"startup {name} " in line]
            assert len(entries) == 1
            assert "elapsed_ms=" in entries[0]
        assert len(ready) == 1
        assert ready[0].isVisible()
        if independent_splash:
            wait_until(
                qt_application,
                lambda: splash.findChild(QProcess).state() == QProcess.ProcessState.NotRunning,
            )
        else:
            assert not splash.isVisible()
            assert not any(timer.isActive() for timer in splash.findChildren(QTimer))
        assert coordinator.is_settled
        wait_until(qt_application, lambda: detection.call_count == 1)
        assert bootstrap.call_count == 1
        qt_application.processEvents()
        assert len(ready) == bootstrap.call_count == detection.call_count == 1
    finally:
        if independent_splash:
            splash.shutdown()
        else:
            splash.finish()
        splash.deleteLater()
        coordinator.deleteLater()


def test_task_page_is_owned_when_its_gallery_constructor_fails(
    startup, qt_application, monkeypatch,
):
    create, _bootstrap, _detection, _controllers = startup
    frame = create(deferred_startup=True)
    while frame.advance_startup() != 75:
        pass
    unmounted = []

    def broken_gallery(_name, _title, _subtitle, content, **_kwargs):
        unmounted.append(content)
        raise ValueError("synthetic gallery failure")

    monkeypatch.setattr("gui.workspace_builder.GalleryPage", broken_gallery)
    with pytest.raises(ValueError, match="synthetic gallery failure"):
        frame.advance_startup()
    aborted = QSignalSpy(frame.startup_aborted)
    frame.abort_startup()
    wait_until(qt_application, lambda: aborted.count() == 1)
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert all(not isValid(widget) for widget in unmounted)


def test_abort_waits_for_ios_scan_before_destroying_window(startup, qt_application, monkeypatch):
    """已启动的 USB 查询仍拥有线程，窗口中止不得越过该线程的返回。"""
    from gui.workers import ios_discovery
    from services.devices.ios_discovery import IOSDiscoverySnapshot

    entered = threading.Event()
    release = threading.Event()
    cancelled_at_return = []

    def scan(cancelled, **_options):
        entered.set()
        release.wait(3)
        cancelled_at_return.append(cancelled())
        return IOSDiscoverySnapshot("ready")

    monkeypatch.setattr(ios_discovery, "discover_ios_devices", scan)
    create, _bootstrap, _detection, _controllers = startup
    frame = create()
    if frame._ios_discovery is None:
        frame._ios_discovery = ios_discovery.IOSDiscoveryMonitor(frame)
    monitor = frame._ios_discovery
    monitor.request_refresh()
    try:
        assert entered.wait(1)
        aborted = QSignalSpy(frame.startup_aborted)
        snapshots = QSignalSpy(monitor.snapshot_ready)
        frame.abort_startup()
        qt_application.processEvents()
        assert aborted.count() == 0
        release.set()
        wait_until(qt_application, lambda: aborted.count() == 1)
        assert snapshots.count() == 0 and cancelled_at_return == [True]
    finally:
        release.set()
