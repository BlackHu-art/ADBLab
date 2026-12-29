"""组装主窗口、功能面板、设备扫描和应用级关闭流程。"""

import os
import shutil
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import nullcontext
from typing import TYPE_CHECKING, cast

from PySide6.QtCore import (
    QAbstractAnimation,
    QEvent,
    QObject,
    QRect,
    QSignalBlocker,
    QSize,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import QCloseEvent, QColor, QFocusEvent, QResizeEvent
from PySide6.QtWidgets import (
    QApplication,
    QWidget,
)
from qfluentwidgets import (
    CardWidget,
    FluentTitleBar,
    FluentWindow,
    NavigationDisplayMode,
    NavigationPanel,
    setCustomStyleSheet,
)
from shiboken6 import isValid

from controllers import ADBController
from controllers.action_catalog import ACTION_SIGNALS
from core.exec import (
    CREATE_NEW_CONSOLE,
    ProcessRunner,
)
from core.log_service import LogService
from core.settings.schema import normalise_setting
from core.settings_manager import AppSettings, set_error_sink
from core.startup_diagnostics import StartupDiagnostics, record_ui_phase
from core.tasks.qt_supervisor import QtTaskSupervisor
from core.tasks.supervision import TaskStopResult
from gui import device_context_coordinator, session_coordinator, workspace_builder, workspace_router
from gui.action_feedback import ActionFeedbackPresenter
from gui.adapters.apk_file_picker import QtApkFilePicker
from gui.adapters.device_connection_lifecycle import QtDeviceConnectionLifecycle
from gui.adapters.installer_handoff import QtInstallerHandoff
from gui.adapters.thread_lifecycle import thread_active, thread_joined
from gui.close_controller import CloseController, request_scan_stop
from gui.dialogs.fluent_dialog import confirm_action
from gui.i18n import tr
from gui.macos_window_material import MacWindowMaterial
from gui.main_frame_actions import MainFrameActions
from gui.notifications import show_toast
from gui.pages.tasks_page import _operation_label
from gui.pages.workspace_features import WorkspaceFeatureHost, WorkspaceRoute
from gui.panels.side_panel import SidePanel
from gui.screen_adapter import QtScreenAdapter, ScreenAdapter
from gui.session_tasks import SessionTaskOwner
from gui.startup_stages import WindowStartupStage
from gui.widgets.frame_animation import FrameAnimation
from gui.widgets.frameless_resize import FramelessResizeController
from gui.widgets.layout_settle import settle_responsive_layout
from gui.widgets.navigation_width import NavigationWidth
from gui.widgets.responsive_controller import ReflowReason
from gui.widgets.task_navigation import TaskNavigationButton
from gui.window_effects import (
    is_macos_glass_supported,
    require_frameless_window_platform,
    sync_window_border,
)
from gui.window_layout import (
    DEFAULT_WINDOW_SIZE,
    MINIMUM_WINDOW_SIZE,
    compute_workspace_constraints,
    normalize_window_size,
)
from gui.workers.device_discovery import _ScanDiscoveryState as _ScanDiscoveryState
from gui.workers.device_discovery import _ScannedDevices as _ScannedDevices
from gui.workers.device_discovery import _ScanThread as _ScanThread
from gui.workers.ios_discovery import IOSDiscoveryMonitor
from models.device_store import DeviceStore as DeviceStore
from services.devices.device_selection import mirror_targets
from services.devices.ios_discovery import IOSDiscoverySnapshot
from services.run_library import RunRecord
from utils.app_icon import load_app_icon

from .styles import BaseStyles, FontRole
from .styles.fluent import (
    apply_label_role,
    font_qss,
    refresh_fluent_widget_style,
    set_fluent_font_rule,
)
from .styles.icon_loader import ResourceIcon
from .styles.theme import apply_dark_title_bar

if TYPE_CHECKING:
    from PySide6.QtWidgets import QAbstractScrollArea, QVBoxLayout

    from core.installer_handoff import InstallerHandoff
    from gui.adapters.app_update import QtAppUpdate
    from gui.adapters.installer_update import QtInstallerUpdate
    from gui.pages.device_hub import DeviceHubPage
    from gui.pages.fluent_pages import GalleryPage, HomePage, SettingsPage, WorkspaceAreaPage
    from gui.pages.tasks_page import TaskCenterPage
    from gui.run_library import RunLibraryController
    from gui.session_tasks import SessionTaskRegistry
    from gui.task_feedback import TaskFeedbackCoordinator
    from gui.widgets.device_connection import DeviceConnectionPanel
    from gui.widgets.device_context_bar import DeviceContextBar
    from gui.widgets.navigation_theme import NavigationThemeToggle
    from gui.widgets.page_transition import PageTransition
    from gui.widgets.workspace_edge import WorkspaceEdge
    from services.app_update import InstallerAsset
    from services.task_history import TaskHistoryStore


def _debug_log(owner, event: str, **fields) -> None:
    """输出不含敏感业务值的结构化开发诊断。"""
    log_service = getattr(owner, "log_service", None)
    if log_service is None:
        return
    details = " ".join(f"{name}={value}" for name, value in sorted(fields.items()))
    message = event if not details else f"{event} {details}"
    log_service.log("DEBUG", message)


def _accept_scan_signal(frame) -> bool:
    """手动刷新代次不随开关变化，还要排除停止中及已被替换的信号源。"""
    if getattr(frame, "_closing", False) or not getattr(frame, "_continuous_scan_enabled", True):
        return False
    scan = getattr(frame, "_scan_thread", None)
    if scan is not None and getattr(frame, "_scan_stop_requested", None) is scan:
        return False
    return not isinstance(frame, QObject) or (scan is not None and frame.sender() is scan)


def _discard_pending_scan(frame: "MainFrame") -> None:
    """撤销尚未发布的旧扫描，避免已排队的定时器回调覆盖新状态。"""
    frame._pending_scanned_devices = None
    frame._pending_scan_token = None
    timer = getattr(frame, "_scan_refresh_timer", None)
    if timer is not None:
        timer.stop()


class MainFrame(FluentWindow):
    # 由工作区生成器分阶段挂载。启动中止路径仍须允许成员尚未创建。
    if TYPE_CHECKING:
        _central_widget: QWidget
        run_library: RunLibraryController
        _global_device_bar: DeviceContextBar
        _content_surface: QWidget
        _content_layout: QVBoxLayout
        _page_transition: PageTransition
        _workspace_edge: WorkspaceEdge
        _device_hub: DeviceHubPage
        _device_scroll_area: QAbstractScrollArea
        _workspace_feature_hosts: dict[str, WorkspaceFeatureHost]
        _devices_page: WorkspaceAreaPage
        _apps_page: WorkspaceAreaPage
        _system_page: WorkspaceAreaPage
        _workspace_pages: dict[str, WorkspaceAreaPage]
        _task_history: TaskHistoryStore
        _task_page: TaskCenterPage
        _tasks_page: GalleryPage
        _session_task_registry: SessionTaskRegistry
        _task_feedback: TaskFeedbackCoordinator
        _settings_page: SettingsPage
        _app_update: QtAppUpdate
        _home_page: HomePage
        _workspace_navigation_page_keys: dict[str, str]
        _workspace_navigation_keys: dict[tuple[str, str], str]
        _theme_navigation_widget: NavigationThemeToggle
        _navigation_labels: dict[str, str]
        _navigation_focus_scroll: QAbstractScrollArea
        _navigation_focus_viewport: QWidget
        _device_popup_location: tuple[str, str]
        _visible_workspace_section: str | None

    startup_aborted = Signal()
    SHUTDOWN_DEADLINE_SECONDS = 6.0
    SHUTDOWN_FINALIZER_RESERVE_SECONDS = 1.0
    DEVICE_SCAN_DEBOUNCE_MS = 300
    WINDOW_SIZE_SAVE_DEBOUNCE_MS = 350
    WINDOW_SIZE_SAVE_POLL_MS = 50
    NAVIGATION_EXPAND_BREAKPOINT = 1120
    NAVIGATION_BASE_WIDTH = 152
    NAVIGATION_COMPACT_WIDTH = 42
    BRAND_FONT_SIZE = 12
    NAVIGATION_LAYOUT_DEBOUNCE_MS = 60
    _CONTENT_CORNER_RADIUS = 10
    # 系统材质只覆盖标题栏和导航。正文中的懒加载控件也必须沿用实色主题。
    mica_chrome_only = True

    def _initFrameless(self) -> None:
        # 上游在此钩子中首次取 winId；之后再申请 alpha 无法改变原生窗口的绘图表面。
        if is_macos_glass_supported():
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        super()._initFrameless()

    def __init__(
        self,
        *,
        screen_adapter: ScreenAdapter | None = None,
        mouse_buttons_provider: Callable[[], Qt.MouseButton] | None = None,
        deferred_startup: bool = False,
        device_history_loaded: bool = False,
        handoff: "InstallerHandoff | None" = None,
    ):
        require_frameless_window_platform()
        super().__init__()
        self._mac_material: MacWindowMaterial | None = None
        self._mac_glass_active = False
        self._mac_glass_requested = True
        self.setCustomBackgroundColor(
            QColor(BaseStyles.color_for("Light", "WINDOW_BG")),
            QColor(BaseStyles.color_for("Dark", "WINDOW_BG")),
        )
        if is_macos_glass_supported():
            self._mac_material = MacWindowMaterial(self)
            self._mac_material.enabledChanged.connect(self._on_mac_material_changed)
        self._deferred_startup = deferred_startup
        self.startup_diagnostics: StartupDiagnostics | None = None
        # 仅 GUI 启动门禁完成后跳过重复读取；直接构造保留原有同步初始化契约。
        self._device_history_loaded = device_history_loaded
        # 安装资格仅由根入口注入；源码和便携版不能通过页面状态自行授予资格。
        self._handoff = handoff
        self._installer_update: QtInstallerUpdate | None = None
        self._installer_handoff: QtInstallerHandoff | None = None
        self._installer_close_requested = False
        self._installer_confirmation_pending = False
        self._installer_requested_asset: InstallerAsset | None = None
        self._startup_complete = False
        self._startup_aborting = False
        self._startup_abort_reported = False
        self._startup_services_started = False
        self._startup_failed = False
        self._sync_material_surface_styles()
        self._screen_adapter = screen_adapter or QtScreenAdapter()
        self._mouse_buttons_provider = mouse_buttons_provider or QApplication.mouseButtons
        self._window_screen_token = None
        self._screen_metric_tokens = []
        self._bound_window_handle = None
        self._bound_screen = None
        self._preferred_window_size = QSize(DEFAULT_WINDOW_SIZE)
        self._effective_window_size = QSize(DEFAULT_WINDOW_SIZE)
        self._pending_user_window_size = None
        self._applying_workspace_constraints = False
        self._user_resize_transaction_active = False
        self._restricted_workspace = None
        self._workspace_forced_size = None
        self._last_workspace_minimum_size = QSize(MINIMUM_WINDOW_SIZE)
        self._workspace_constraint_refresh_timer = QTimer(self)
        self._workspace_constraint_refresh_timer.setSingleShot(True)
        self._workspace_constraint_refresh_timer.timeout.connect(
            self._refresh_workspace_after_responsive_layout
        )
        # 未手动切换时由窗口宽度决定初始布局，此后以三横线的选择为准。
        self._navigation_expanded_by_user: bool | None = None
        self._navigation_width: NavigationWidth | None = None
        self._current_navigation_location: str | WorkspaceRoute | None = None
        self._workspace_navigation_in_progress = False
        self._pending_navigation_scroll_key = ""
        self._navigation_layout_timer = QTimer(self)
        self._navigation_layout_timer.setSingleShot(True)
        self._navigation_layout_timer.setInterval(
            self.NAVIGATION_LAYOUT_DEBOUNCE_MS
        )
        self._navigation_layout_timer.timeout.connect(
            self._sync_navigation_width_mode
        )
        self._navigation_reflow_timer = QTimer(self)
        self._navigation_reflow_timer.setSingleShot(True)
        self._navigation_reflow_timer.timeout.connect(
            self._settle_navigation_content_layout
        )
        self._navigation_scroll_timer = QTimer(self)
        self._navigation_scroll_timer.setSingleShot(True)
        self._navigation_scroll_timer.timeout.connect(
            self._ensure_current_navigation_item_visible
        )
        self._device_scroll_vertical_maximum = 0
        self._device_metadata: dict[str, dict[str, str]] = {}
        self._pending_package_device = ""
        self._package_query_invalidated = False
        self.task_supervisor = QtTaskSupervisor()
        self.task_supervisor.setParent(self)
        QtTaskSupervisor.bind_shared(self.task_supervisor)
        self.task_supervisor.application_stopped.connect(self._on_application_stopped)
        self.task_supervisor.application_finalized.connect(self._on_application_finalized)
        self._adb_pairing = None
        self._connection_panel = None
        self._connection_transition_active = False
        self._mirror_settings_transition_active = False
        self._device_details_transition_active = False
        self._selector_transition_active = False
        self._navigation_transition_active = False
        self._actions = MainFrameActions(self)
        self._close_controller = CloseController(self)
        self._shutdown_owner_id = f"application-{id(self)}"
        self._shutdown_handles = []
        self._shutdown_results = ()
        self._shutdown_residual = ()
        self._shutdown_had_residual = False
        self._shutdown_deadline_at = 0.0
        self._shutdown_finalizer_started = False
        self._close_started = False
        self._close_ready = False
        self._layout_ready = False
        self._resize_controller = None
        self._scan_thread = None
        self._scan_stop_requested: _ScanThread | None = None
        self._ios_discovery = (
            IOSDiscoveryMonitor(self) if sys.platform in {"darwin", "win32"} else None
        )
        if self._ios_discovery is not None:
            self._ios_discovery.snapshot_ready.connect(self._on_ios_discovery)
        self._ios_state = ""
        self._ios_records: dict[str, dict[str, str]] = {}
        self._ios_log_target: str | None = None
        self._continuous_scan_enabled = False
        self._closing = False
        self._accent_revision = 0
        self._scan_refresh_timer = QTimer(self)
        self._scan_refresh_timer.setSingleShot(True)
        self._scan_refresh_timer.timeout.connect(self._publish_scanned_devices)
        self._pending_scanned_devices: list[str] | None = None
        self._pending_scan_token: tuple[int, int] | None = None
        self._refresh_failure_token: object | None = None
        self._initial_refresh_timer = QTimer(self)
        self._initial_refresh_timer.setSingleShot(True)
        self._pending_window_size = None
        self._window_size_save_timer = QTimer(self)
        self._window_size_save_timer.setSingleShot(True)
        self._window_size_save_timer.timeout.connect(self._poll_user_resize_transaction)
        self._always_on_top = False
        self.navigationInterface.setEnabled(False)
        self._startup_iterator: Iterator[int] | None = self._startup_steps()
        if not deferred_startup:
            try:
                while self.advance_startup() is not None:
                    pass
            except BaseException:
                self.abort_startup()
                raise

    def advance_startup(self) -> int | None:
        """在 GUI 线程推进一个完整阶段；调用之间由外部事件循环交还绘制机会。

        默认构造同步消费同一序列。失败保留原异常，由协调器调用 abort_startup
        并等待 startup_aborted；就绪、失败或中止后不重复构建和连接信号。
        """
        if self._startup_iterator is None or self._startup_failed or self._startup_aborting:
            return None
        try:
            return next(self._startup_iterator)
        except StopIteration:
            self._startup_iterator = None
            return None
        except BaseException:
            self._startup_failed = True
            raise

    def _startup_steps(self) -> Iterator[int]:
        """按资源归属分段构建隐藏主窗，最后才开放导航和后台启动入口。"""
        self.log_service = LogService()
        set_error_sink(self.log_service.log)
        started_at = time.perf_counter()
        # 隐藏协调器随主窗销毁，不能在工作区释放后继续接收全局样式信号。
        self.left_panel = SidePanel(self)
        self.left_panel.hide()
        self._record_startup_stage("side-panel", started_at)
        # 页面尚未挂入工作区时也必须有 Qt 父对象，阶段中止不能留下独立顶层滚动区。
        for widget in (
            self.left_panel.device_widget,
            *getattr(self.left_panel, "_tab_scroll_areas", {}).values(),
        ):
            if widget.parent() is None:
                widget.setParent(self.left_panel)
        started_at = time.perf_counter()
        apk_picker = QtApkFilePicker(lambda: self)
        device_lifecycle = QtDeviceConnectionLifecycle(lambda: self.adb_controller.window_owner)
        if self._device_history_loaded:
            self.adb_controller = ADBController(
                self.log_service, load_device_history=False, apk_picker=apk_picker,
                device_lifecycle=device_lifecycle,
            )
        else:
            self.adb_controller = ADBController(
                self.log_service, apk_picker=apk_picker, device_lifecycle=device_lifecycle,
            )
        setattr(self.adb_controller, "window_owner", self)
        self._initial_refresh_timer.timeout.connect(self.adb_controller.refresh_devices)
        self._record_startup_stage("adb-controller", started_at)

        started_at = time.perf_counter()
        self._setup_window()
        self._record_startup_stage("window-layout", started_at)
        yield WindowStartupStage.WINDOW_BASE
        yield from self._init_panels_steps()
        self._sync_workspace_restriction(force=True)
        self._setup_shortcuts()
        # FluentWindow 提供窗口外观与导航；该控制器只负责把原生缩放手势映射到
        # ADBLab 的窗口尺寸持久化事务，不参与页面视觉实现。
        self._resize_controller = FramelessResizeController(
            self,
            on_user_resize_started=self._begin_user_resize_transaction,
            on_user_resize_cancelled=self._cancel_user_resize_transaction,
        )
        self._layout_ready = True
        self._refresh_save_path()
        attach_top_level = getattr(self.left_panel, "attach_responsive_top_level", None)
        if callable(attach_top_level):
            attach_top_level(self)
        self._request_side_panel_reflow(self, ReflowReason.EXPLICIT)
        self._startup_complete = True
        self.navigationInterface.setEnabled(True)
        self._sidebar_toggle.setEnabled(True)
        if not self._deferred_startup:
            self._start_startup_services()
        yield WindowStartupStage.NAVIGATION

    def _record_startup_stage(self, name: str, started_at: float) -> None:
        if self.startup_diagnostics is not None:
            self.startup_diagnostics.record(
                name, elapsed_ms=(time.perf_counter() - started_at) * 1000,
            )

    def _start_startup_services(self) -> None:
        """完成构建后只安排一次设备检测；分步启动在首次显示时才开放此入口。"""
        if not self._startup_complete or self._closing or self._startup_services_started:
            return
        self._startup_services_started = True
        try:
            self._settings_page.start_startup_detection()
            self._bootstrap_adb_async()
        except Exception:
            self._startup_services_started = False
            raise

    def abort_startup(self) -> None:
        """幂等中止启动并异步收口已创建资源；完成信号之后才可退出事件循环。"""
        if self._startup_aborting:
            return
        self._startup_aborting = True
        self._closing = True
        iterator, self._startup_iterator = self._startup_iterator, None
        close_iterator = getattr(iterator, "close", None)
        if callable(close_iterator):
            close_iterator()
        self.hide()
        self.setEnabled(False)
        self._unbind_window_screen()
        for timer in self.findChildren(QTimer):
            timer.stop()
        if not hasattr(self, "adb_controller"):
            self._close_ready = True
            self._finish_startup_abort()
            return
        # RunLibrary 构造会启动本地读取，沿用应用关闭屏障在后台等待实际收尾。
        # closeEvent 内再次调用 close 会被 Qt 的重入保护忽略，直接交给同一屏障。
        self._close_controller.handle_close_event(QCloseEvent())
        if self._close_ready:
            self._finish_startup_abort()

    def _finish_startup_abort(self) -> None:
        """关闭屏障完成后停止剩余 UI 动画并安排 Qt 对象树释放。"""
        if self._startup_abort_reported:
            return
        self._startup_abort_reported = True
        for timer in self.findChildren(QTimer):
            timer.stop()
        for animation in self.findChildren(QAbstractAnimation):
            animation.stop()
        for animation in self.findChildren(FrameAnimation):
            animation.stop()
        self.deleteLater()
        self.startup_aborted.emit()

    # ── 持续设备扫描 ────────────────────────────────────────────────────

    def _bootstrap_adb_async(self):
        """安排后台环境检查；服务可用即开始发现，不等待原生性能基准。"""
        from gui.adapters.adb_runtime import QtAdbRuntime

        monitor = getattr(self, "_ios_discovery", None)
        if monitor is not None:
            settings = AppSettings.instance()
            monitor.configure(
                bool(settings.get("continuous_device_scan", True)),
                normalise_setting(
                    "device_scan_interval_ms", settings.get("device_scan_interval_ms"),
                ),
            )
            monitor.request_refresh()
        if getattr(self, "_adb_environment", None) is None:
            environment = QtAdbRuntime(self)
            environment.ready.connect(self._start_device_discovery)
            environment.changed.connect(self._update_adb_environment)
            environment.diagnostic.connect(self._log_adb_environment)
            self._adb_environment = environment
        self._update_adb_environment(self._adb_environment.snapshot())
        self._adb_environment.schedule()

    def _on_ios_discovery(self, snapshot: IOSDiscoverySnapshot) -> None:
        device_context_coordinator.on_ios_discovery(self, snapshot)

    def _log_adb_environment(self, message: str) -> None:
        """后台诊断经主线程进入诊断记录，源码与打包环境均保留能力和耗时。"""
        if not self._closing:
            self.log_service.record_runtime_diagnostic(message)

    def _update_adb_environment(self, snapshot) -> None:
        """显示执行范围与检测状态，不把性能策略当作设备在线状态。"""
        if not self._closing:
            self._settings_page.update_adb_environment(snapshot)

    def recheck_adb_environment(self) -> None:
        """重新检测不重启 ADB 服务，也不重复提交用户命令。"""
        self.invalidate_wireless_pairing("environment_recheck")
        environment = getattr(self, "_adb_environment", None)
        if environment is not None and not self._closing:
            panel = getattr(getattr(self, "left_panel", None), "_scrcpy_tab", None)
            if panel is not None:
                panel.invalidate_adb_input_sessions()
            environment.recheck()

    def invalidate_wireless_pairing(self, reason: str) -> None:
        """改变客户端环境前撤销配对与续连资格，普通发现和性能模式不调用。"""
        pairing = getattr(self, "_adb_pairing", None)
        if pairing is not None and not self._closing:
            pairing.invalidate(reason)

    def note_adb_server_restarted(self) -> None:
        """本机 ADB 服务重启成功后作废运行时能力与扫描快照。

        重启会切断既有 socket，旧的能力状态与拓扑不再可信；这里先失效并重测，
        延迟设备列表刷新仍由 Controller 安排，避免后续命令先撞一次连接被拒。
        """
        environment = getattr(self, "_adb_environment", None)
        if environment is not None and not self._closing:
            environment.note_server_restart()
        thread = getattr(self, "_scan_thread", None)
        invalidate = getattr(thread, "invalidate_snapshot", None)
        if callable(invalidate):
            invalidate()

    def set_adb_selection_mode(self, mode: str) -> None:
        """切换执行模式（auto/fast/native）；只影响后续命令，不重放在途请求。"""
        environment = getattr(self, "_adb_environment", None)
        if environment is not None and not self._closing:
            environment.set_selection_mode(mode)

    def set_adb_native_only(self, enabled: bool) -> None:
        """临时兼容选项只影响后续操作。"""
        environment = getattr(self, "_adb_environment", None)
        if environment is not None and not self._closing:
            environment.set_native_only(enabled)

    def _start_device_discovery(self):
        if getattr(self, "_closing", False):
            return
        from core.settings_manager import AppSettings

        enabled = bool(AppSettings.instance().get("continuous_device_scan", True))
        self._continuous_scan_enabled = enabled
        if enabled:
            self._start_scan_thread()
        else:
            self._initial_refresh_timer.start(0)

    def _start_scan_thread(self):
        if getattr(self, "_closing", False) or (
            self._scan_thread is not None and thread_active(self._scan_thread)
        ):
            return
        from core.settings_manager import AppSettings

        interval_ms = normalise_setting(
            "device_scan_interval_ms", AppSettings.instance().get("device_scan_interval_ms"),
        )
        left_panel = getattr(self, "left_panel", None)
        set_discovery_state = getattr(left_panel, "set_device_discovery_state", None)
        scan_thread = _ScanThread(interval_ms=interval_ms)
        scan_thread.discovery_token = self.adb_controller.device_discovery_token
        scan_thread.devices_changed.connect(self._schedule_scan_refresh)
        discovery_state_changed = getattr(
            scan_thread,
            "discovery_state_changed",
            None,
        )
        if discovery_state_changed is not None and callable(set_discovery_state):
            discovery_state_changed.connect(self._on_scan_discovery_state)
        finished = getattr(scan_thread, "finished", None)
        if finished is not None:
            # 使用接收对象的槽，避免线程的信号回调反过来持有线程和整棵窗口。
            finished.connect(self._on_scan_thread_finished)
        self._scan_thread = scan_thread
        self._scan_stop_requested = None
        try:
            scan_thread.start()
        except Exception:
            if not thread_active(scan_thread):
                self._scan_thread = None
                if callable(set_discovery_state):
                    set_discovery_state("unavailable")
            raise
        if callable(set_discovery_state):
            set_discovery_state("scanning")

    def _on_scan_thread_finished(self, scan_thread: _ScanThread | None = None) -> None:
        """收口旧扫描线程，并兑现快速关闭后重新开启的用户意图。"""

        if scan_thread is None:
            scan_thread = cast(_ScanThread | None, self.sender())
        # finished 早于原生线程彻底退出。关闭时保留引用供最终 join 复核。
        if scan_thread is None or self._scan_thread is not scan_thread or self._closing:
            return
        if not thread_joined(scan_thread):
            QTimer.singleShot(20, self, lambda: self._on_scan_thread_finished(scan_thread))
            return
        self._scan_thread = None
        self._scan_stop_requested = None
        if self._continuous_scan_enabled:
            self._start_scan_thread()

    def _stop_scan_thread(self, *, blocking: bool = False):
        """开关立即撤销待发结果，未退出的线程由完成回调或关闭监督器收回。"""
        initial_timer = getattr(self, "_initial_refresh_timer", None)
        if initial_timer and initial_timer.isActive():
            initial_timer.stop()
        _discard_pending_scan(self)
        thread = self._scan_thread
        if thread is None:
            return
        request_scan_stop(self, thread)
        if thread.wait(6000 if blocking else 0):
            self._scan_thread = None
            self._scan_stop_requested = None

    def _on_scan_discovery_state(self, state: str) -> None:
        """错误状态也经过发现准入，避免过期失败撤销刚完成的手动刷新。"""
        if not _accept_scan_signal(self):
            return
        token = getattr(state, "discovery_token", None)
        if token is not None:
            current = self.adb_controller.device_discovery_token()
            if token != current or current[1]:
                return
        if state == "unavailable":
            _discard_pending_scan(self)
        self.left_panel.set_device_discovery_state(str(state))

    def _schedule_scan_refresh(self, devices: list[str]):
        """合并扫描线程通知，更新界面时不再发起第二次 ADB 轮询。"""
        if not _accept_scan_signal(self):
            return
        self._pending_scanned_devices = list(devices)
        self._pending_scan_token = getattr(devices, "discovery_token", None)
        self._scan_refresh_timer.start(self.DEVICE_SCAN_DEBOUNCE_MS)

    def _publish_scanned_devices(self):
        if getattr(self, "_closing", False) or self._pending_scanned_devices is None:
            return
        devices = self._pending_scanned_devices
        self._pending_scanned_devices = None
        token = getattr(self, "_pending_scan_token", None)
        self._pending_scan_token = None
        if token is None:
            self.adb_controller.publish_detected_devices(devices)
        else:
            self.adb_controller.publish_detected_devices(devices, discovery_token=token)

    def set_continuous_scan(self, enabled: bool):
        if getattr(self, "_closing", False):
            return
        self._continuous_scan_enabled = bool(enabled)
        monitor = getattr(self, "_ios_discovery", None)
        if monitor is not None:
            interval = normalise_setting(
                "device_scan_interval_ms", AppSettings.instance().get("device_scan_interval_ms"),
            )
            monitor.configure(bool(enabled), interval)
            if enabled:
                monitor.request_refresh()
        if self._continuous_scan_enabled:
            self._start_scan_thread()
        else:
            self._stop_scan_thread()
            panel = getattr(self, "left_panel", None)
            if panel is not None:
                context = panel.device_context_snapshot()
                if context.discovery_state == "scanning":
                    panel.set_device_discovery_state(
                        "ready" if context.connected_devices else "empty"
                    )

    def _setup_window(self):
        from core.settings_manager import AppSettings

        s = AppSettings.instance()
        accent = str(s.get("accent_color", "#0F6CBD"))
        self.setWindowTitle("ADBLab")
        self.setWindowIcon(load_app_icon(accent))
        # 复用系统标题标签，名称处的鼠标操作仍交给标题栏处理拖动和双击。
        label = cast(FluentTitleBar, self.titleBar).titleLabel
        label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        label.show()
        getattr(self.titleBar, "iconLabel").hide()
        panel = self.navigationInterface.panel
        # 整列隐藏时开关仍需留在标题栏左侧，三横线继续由导航面板自己布局。
        toggle = panel.returnButton
        self._sidebar_toggle = toggle
        panel.topLayout.removeWidget(toggle)
        toggle.setParent(self)
        toggle.setObjectName("sidebarVisibilityButton")
        toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        toggle.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        toggle.installEventFilter(self)
        toggle.show()
        # 三段入口在动画首尾保持同一图标中线，不因展开而横跳。
        for layout in (panel.topLayout, panel.scrollLayout, panel.bottomLayout):
            layout.setContentsMargins(0, 0, 0, 0)
        # 保留原生 40px 按钮及两侧各 1px 边界，外层容器和面板必须同步占宽。
        self.navigationInterface.setFixedWidth(self.NAVIGATION_COMPACT_WIDTH)
        panel.resize(self.NAVIGATION_COMPACT_WIDTH, panel.height())
        self._sync_title_bar_typography()
        BaseStyles.set_accent_color(accent)
        self.setMicaEffectEnabled(bool(s.get("mica_enabled", True)))
        self.navigationInterface.setExpandWidth(self.NAVIGATION_BASE_WIDTH)
        # 所有宽度都保持并排，禁用 Fluent 的窄窗覆盖菜单和自动折叠。
        self.navigationInterface.setMinimumExpandWidth(0)
        self._always_on_top = bool(s.get("always_on_top", False))
        if self._always_on_top:
            self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
        configured_width = s.get("window_width", DEFAULT_WINDOW_SIZE.width())
        configured_height = s.get("window_height", DEFAULT_WINDOW_SIZE.height())
        configured_size = normalize_window_size(configured_width, configured_height)
        self._preferred_window_size = QSize(configured_size)
        self._apply_workspace_constraints(
            self._screen_adapter.window_screen(self),
            request_reflow=False,
        )
        self.setFont(BaseStyles.font_for_role(FontRole.UI))

    def _screen_is_valid(self, screen) -> bool:
        """通过适配器判断 QScreen 底层对象是否仍然存活。"""

        if screen is None:
            return False
        validator = getattr(self._screen_adapter, "is_valid_screen", None)
        if not callable(validator):
            # 测试替身和第三方适配器没有 Qt 包装器生命周期，非空即视为有效。
            return True
        try:
            return bool(validator(screen))
        except (AttributeError, RuntimeError, TypeError):
            return False

    def _resolve_window_screen(self, screen=None):
        """返回仍存活的候选屏幕；失效缓存必须重新查询当前窗口。"""

        if self._screen_is_valid(screen):
            return screen
        try:
            current = self._screen_adapter.window_screen(self)
        except (AttributeError, RuntimeError, TypeError):
            current = None
        return current if self._screen_is_valid(current) else None

    def _bind_window_screen(self) -> None:
        """在 window handle 可用后绑定窗口与当前屏幕的变化信号。"""

        if getattr(self, "_closing", False):
            return
        handle = self.windowHandle()
        rebound_window = handle is not None and (
            handle is not self._bound_window_handle or self._window_screen_token is None
        )
        if rebound_window:
            previous_handle = self._bound_window_handle
            if previous_handle is not None and isValid(previous_handle):
                previous_handle.removeEventFilter(self)
            self._disconnect_screen_token(self._window_screen_token)
            self._window_screen_token = self._screen_adapter.connect_window_screen_changed(
                self,
                self._on_window_screen_changed,
            )
            self._bound_window_handle = handle
            handle.installEventFilter(self)

        screen = self._resolve_window_screen()
        rebound_screen = self._bind_screen_metrics(screen)
        self._apply_workspace_constraints(screen, request_reflow=False)
        if rebound_window or rebound_screen:
            self._request_side_panel_reflow(self, ReflowReason.SCREEN)

    def _bind_screen_metrics(self, screen) -> bool:
        screen = self._resolve_window_screen(screen)
        if screen is self._bound_screen and (
            (screen is None and not self._screen_metric_tokens)
            or (self._screen_is_valid(screen) and len(self._screen_metric_tokens) == 2)
        ):
            return False
        for token in self._screen_metric_tokens:
            self._disconnect_screen_token(token)
        self._screen_metric_tokens = []
        self._bound_screen = screen
        if screen is None:
            return True
        for token in (
            self._screen_adapter.connect_available_geometry_changed(
                screen,
                self._on_screen_available_geometry_changed,
            ),
            self._screen_adapter.connect_logical_dpi_changed(
                screen,
                self._on_screen_logical_dpi_changed,
            ),
        ):
            if token is not None:
                self._screen_metric_tokens.append(token)
        return True

    def _disconnect_screen_token(self, token) -> None:
        if token is None:
            return
        try:
            self._screen_adapter.disconnect(token)
        except (AttributeError, RuntimeError, TypeError):
            pass

    def _unbind_window_screen(self) -> None:
        """断开全部屏幕 token，使关闭后的信号不再访问 MainFrame。"""

        refresh_timer = getattr(self, "_workspace_constraint_refresh_timer", None)
        if refresh_timer is not None and refresh_timer.isActive():
            refresh_timer.stop()
        window_token = getattr(self, "_window_screen_token", None)
        metric_tokens = tuple(getattr(self, "_screen_metric_tokens", ()))
        self._window_screen_token = None
        self._screen_metric_tokens = []
        handle = getattr(self, "_bound_window_handle", None)
        if handle is not None and isValid(handle):
            handle.removeEventFilter(self)
        self._bound_window_handle = None
        self._bound_screen = None
        self._disconnect_screen_token(window_token)
        for token in metric_tokens:
            self._disconnect_screen_token(token)

    def _on_window_screen_changed(self, _screen=None) -> None:
        if getattr(self, "_closing", False):
            return
        if self._navigation_width is not None:
            self._navigation_width.reset()
        # queued screenChanged 可能携带已过期的旧 wrapper，以窗口当前值为准。
        screen = self._resolve_window_screen()
        self._bind_screen_metrics(screen)
        self._apply_workspace_constraints(
            self._bound_screen,
            request_reflow=True,
            reason=ReflowReason.SCREEN,
        )

    def _on_screen_available_geometry_changed(self, _geometry=None) -> None:
        if getattr(self, "_closing", False):
            return
        self._bind_screen_metrics(self._resolve_window_screen())
        self._apply_workspace_constraints(
            self._bound_screen,
            request_reflow=True,
            reason=ReflowReason.SCREEN,
        )

    def _on_screen_logical_dpi_changed(self, _dpi=None) -> None:
        if getattr(self, "_closing", False):
            return
        self._bind_screen_metrics(self._resolve_window_screen())
        self._apply_workspace_constraints(
            self._bound_screen,
            request_reflow=True,
            reason=ReflowReason.DPI,
        )

    def _apply_workspace_constraints(
        self,
        screen=None,
        *,
        request_reflow: bool = True,
        reason: ReflowReason = ReflowReason.SCREEN,
        restore_preferred_size: bool = True,
    ):
        """应用当前屏幕约束，同时保留独立的用户首选尺寸。"""

        requested_screen = screen
        screen = self._resolve_window_screen(screen)
        if (
            requested_screen is not None
            and requested_screen is self._bound_screen
            and screen is not requested_screen
        ):
            self._bind_screen_metrics(screen)
            screen = self._bound_screen
        available_size = self._screen_adapter.available_size(screen)
        design_minimum = self._workspace_design_minimum()
        constraints = compute_workspace_constraints(
            available_size,
            self._preferred_window_size,
            design_minimum=design_minimum,
        )
        previous_minimum = QSize(self._last_workspace_minimum_size)
        forced_size = self._workspace_forced_size
        minimum_relaxed = (
            constraints.minimum_window_size.width() < previous_minimum.width()
            or constraints.minimum_window_size.height() < previous_minimum.height()
        )
        restore_relaxed_minimum = bool(
            not restore_preferred_size
            and forced_size is not None
            and self.size() == forced_size
            and minimum_relaxed
            and (
                constraints.effective_window_size.width() < forced_size.width()
                or constraints.effective_window_size.height() < forced_size.height()
            )
        )
        apply_effective_size = restore_preferred_size or restore_relaxed_minimum
        size_before_constraints = QSize(self.size())
        minimum_forced_size = QSize(
            max(size_before_constraints.width(), constraints.minimum_window_size.width()),
            max(size_before_constraints.height(), constraints.minimum_window_size.height()),
        )
        previous_restricted = self._restricted_workspace
        self._restricted_workspace = constraints.restricted
        device_scroll = getattr(self, "_device_scroll_area", None)
        if device_scroll is not None:
            # Devices 已位于工作区宿主的可变高度内容区内。滚动容器若继续继承
            # 设备内容高度，短窗口会先把内层页面撑出外层 viewport，导致底部动作
            # 即使在内层滚到底也不可见；内容本身的 minimumHeight 足以生成滚动范围。
            device_scroll.setProperty("preserveDeviceContentHeight", False)
            if device_scroll.minimumHeight() != 0:
                device_scroll.setMinimumHeight(0)
        if apply_effective_size:
            self._effective_window_size = QSize(constraints.effective_window_size)
        elif minimum_forced_size != size_before_constraints:
            self._effective_window_size = QSize(minimum_forced_size)
        self._applying_workspace_constraints = True
        try:
            if self.minimumSize() != constraints.minimum_window_size:
                self.setMinimumSize(constraints.minimum_window_size)
            # 最小化或隐藏后再次显示时，普通尺寸可能仍含手动展开借用的宽度。
            # 只在原首选尺寸仍然合适时保留它，跨屏和显式改宽会先清除借用。
            preserve_width = (
                self._navigation_width is not None
                and self.width() <= constraints.available_size.width()
                and self._layout_size_for_save(self.size()) == constraints.effective_window_size
            )
            if (apply_effective_size and self.size() != constraints.effective_window_size
                    and not preserve_width):
                self.resize(constraints.effective_window_size)
        finally:
            self._applying_workspace_constraints = False
        applied_size = (
            QSize(constraints.effective_window_size)
            if apply_effective_size
            else QSize(minimum_forced_size)
        )
        preferred = self._preferred_window_size
        forced_by_design = bool(
            apply_effective_size
            and (
                applied_size.width() > preferred.width()
                or applied_size.height() > preferred.height()
            )
        )
        forced_by_new_minimum = bool(
            not apply_effective_size and minimum_forced_size != size_before_constraints
        )
        if forced_by_design or forced_by_new_minimum:
            self._workspace_forced_size = QSize(applied_size)
        elif apply_effective_size or size_before_constraints != forced_size:
            self._workspace_forced_size = None
        self._last_workspace_minimum_size = QSize(constraints.minimum_window_size)
        if previous_restricted != constraints.restricted:
            self._sync_workspace_restriction(force=True)
        if request_reflow:
            self._request_side_panel_reflow(self, reason)
        return constraints

    def _workspace_design_minimum(self) -> QSize:
        """返回 FluentWindow 页面体系的设计下限。"""

        return QSize(MINIMUM_WINDOW_SIZE)

    def _on_side_panel_responsive_layout_settled(self, _generation: int) -> None:
        """在 Devices 计划稳定后更新字体感知窗口边界。"""

        if getattr(self, "_closing", False):
            return
        self._workspace_constraint_refresh_timer.start(0)

    def _refresh_workspace_after_responsive_layout(self) -> None:
        """等待 Qt 提交布局提示后，再同步 Devices 滚动高度和窗口边界。"""

        if getattr(self, "_closing", False):
            return
        self._bind_screen_metrics(self._resolve_window_screen())
        self._sync_device_scroll_content_minimum()
        self._apply_workspace_constraints(
            self._bound_screen,
            request_reflow=False,
            restore_preferred_size=False,
        )

    def _sync_device_scroll_content_minimum(self) -> int:
        """同步 Devices 当前计划的完整高度，让短屏由局部滚动承接。"""

        device_panel = getattr(self, "_device_hub", None)
        if device_panel is None:
            device_panel = getattr(getattr(self, "left_panel", None), "device_widget", None)
        if device_panel is None:
            return 0
        layout = device_panel.layout()
        layout_height = max(0, layout.minimumSize().height()) if layout is not None else 0
        content_height = max(layout_height, device_panel.minimumSizeHint().height())
        minimum_changed = device_panel.minimumHeight() != content_height
        if minimum_changed:
            device_panel.setMinimumHeight(content_height)
        scroll = getattr(self, "_device_scroll_area", None)
        if scroll is not None and minimum_changed:
            scroll.updateGeometry()
        return content_height

    def _on_device_scroll_range_changed(
        self,
        _minimum: int,
        maximum: int,
    ) -> None:
        """内容在滚动底部继续增长时，保持最末动作仍在视口内。"""

        scroll = getattr(self, "_device_scroll_area", None)
        if scroll is None:
            return
        bar = scroll.verticalScrollBar()
        previous = self._device_scroll_vertical_maximum
        followed_previous_bottom = previous > 0 and bar.value() >= previous - 2
        self._device_scroll_vertical_maximum = maximum
        if self._device_reveal_active():
            # 展开只推移后续内容，不逐帧跟底拖动阅读位置。
            return
        if maximum > previous and followed_previous_bottom:
            bar.setValue(maximum)

    def _device_reveal_active(self) -> bool:
        return (self._connection_transition_active or self._mirror_settings_transition_active
                or self._device_details_transition_active)

    def _on_mirror_settings_transition_changed(
        self, state: QAbstractAnimation.State, _previous: QAbstractAnimation.State,
    ) -> None:
        active = state != QAbstractAnimation.State.Stopped
        if self._mirror_settings_transition_active == active or (self._closing and active):
            return
        self._mirror_settings_transition_active = active
        self._sync_viewport_transition_gate()

    def _on_connection_transition_changed(self, active: bool) -> None:
        """连接区与同页详情可同时展开，结束一处不能提前恢复整个工作区布局。"""
        self._connection_transition_active = active
        self._sync_viewport_transition_gate()

    def _on_device_details_transition_changed(self, active: bool) -> None:
        self._device_details_transition_active = active
        self._sync_viewport_transition_gate()

    def _on_selector_transition_changed(self, active: bool) -> None:
        self._selector_transition_active = active
        self._sync_viewport_transition_gate()

    def _on_navigation_transition_state_changed(
        self, state: QAbstractAnimation.State, previous_state: QAbstractAnimation.State,
    ) -> None:
        """导航宽度稳定后再规划网格，避免动画中间宽度触发多轮布局。"""
        self._navigation_transition_active = state != QAbstractAnimation.State.Stopped
        sizing = self._navigation_width
        if not self._navigation_transition_active and sizing is not None:
            self.hBoxLayout.activate()
            sizing.end()
        if getattr(self, "_closing", False):
            # 关闭屏障仍可处理动画信号，不得重新启动已清理的布局计时器。
            return
        if (
            self._navigation_transition_active
            and previous_state == QAbstractAnimation.State.Stopped
        ):
            # Fluent 每次启动都会写回 48px，需同时覆盖展开起点和收起终点。
            animation = self.navigationInterface.panel.expandAni
            expanding = animation.property("expand")
            rect = animation.startValue() if expanding else animation.endValue()
            rect.setWidth(self.NAVIGATION_COMPACT_WIDTH)
            if expanding:
                animation.setStartValue(rect)
            else:
                animation.setEndValue(rect)
        self._sync_viewport_transition_gate()

    def _sync_viewport_transition_gate(self) -> None:
        """等最后一个活动过渡结束，涵盖跨页时仍在收尾的旧页面。"""
        self.left_panel.set_viewport_transition_active(
            self._device_reveal_active() or self._selector_transition_active
            or self._navigation_transition_active
        )

    def _sync_device_reveal_geometry(self) -> None:
        """逐帧只同步概览的滚动高度，响应式网格仍在过渡结束后统一收敛。"""
        self._sync_device_scroll_content_minimum()
        layout = self._device_hub.layout()
        if layout is not None:
            layout.activate()

    def _sync_workspace_restriction(self, *, force: bool = False) -> None:
        del force
        restricted = bool(self._restricted_workspace)
        wrapper = getattr(self, "_left_panel_wrapper", None)
        if wrapper is not None:
            minimum_width = 120 if restricted else 280
            if wrapper.minimumWidth() != minimum_width:
                wrapper.setMinimumWidth(minimum_width)
        panel = getattr(self, "left_panel", None)
        setter = getattr(panel, "set_restricted_width_mode", None)
        if callable(setter):
            setter(restricted)

    def _init_panels(self):
        """构建按任务领域拆分的 Fluent 主导航页面。"""
        for _position in self._init_panels_steps():
            pass

    def _init_panels_steps(self) -> Iterator[int]:
        """按原启动阶段交还事件循环，保留构造器注入与异常中止边界。"""
        yield from workspace_builder.build_workspace(self)

    def _remote_operation_devices(self) -> list[str]:
        """发现状态不可靠时撤销新操作准入，但不停止已有远程会话。"""
        return mirror_targets(self.left_panel.device_context_snapshot())

    def _session_task_owners(self) -> tuple[SessionTaskOwner, ...]:
        return session_coordinator.session_task_owners(self)

    def _session_task_labels(self, owner: SessionTaskOwner) -> tuple[str, ...] | None:
        return session_coordinator.session_task_labels(self, owner)

    def _open_session_task_source(self, task_key: str) -> bool:
        return session_coordinator.open_session_task_source(self, task_key)

    def _stop_operation_from_task_center(self, operation_id: str) -> None:
        """把任务中心取消动作路由到拥有实际资源的控制器用例。"""

        snapshot = self.adb_controller.operation_manager.get(operation_id)
        if snapshot is None:
            return
        if snapshot.kind in {"install", "batch_install"}:
            self.adb_controller.cancel_install_batch(operation_id)
        elif snapshot.kind == "screenshot":
            self.adb_controller.cancel_screenshot(operation_id)
        elif snapshot.kind in {"uninstall", "clear_data", "restart_app", "current_activity"}:
            # 工作线程在每个可停止的阶段检查原批次，已发出的写命令必须等实际结果。
            self.adb_controller.operation_manager.request_cancel(
                operation_id, expected_kind=snapshot.kind,
                expected_generation=snapshot.generation_token,
            )

    def _onCurrentInterfaceChanged(self, index: int) -> None:
        """根据当前物理页面及业务路由同步左栏选中项。"""

        widget = self.stackedWidget.widget(index)
        if widget is None:
            return
        location = self._navigation_location_for_page(widget)
        if isinstance(location, WorkspaceRoute):
            self._sync_workspace_navigation_selection(location)
        elif location:
            self.navigationInterface.setCurrentItem(location)
        self._updateStackedBackground()

    @staticmethod
    def _stable_workspace_route(route: WorkspaceRoute) -> WorkspaceRoute:
        return workspace_router.stable_workspace_route(route)

    def _navigation_location_for_page(
        self,
        page: QWidget | None,
    ) -> str | WorkspaceRoute | None:
        return workspace_router.navigation_location_for_page(self, page)

    def _responsive_coordinator(self):
        """返回左侧栏与各功能面板共享的响应式协调器，尚未创建时返回 None。"""

        return getattr(self.left_panel, "_responsive_coordinator", None)

    def switchTo(
        self,
        interface,
        *,
        _target_location: str | WorkspaceRoute | None = None,
    ) -> None:
        """切换独立主页面，并同步功能会话的前后台生命周期。"""

        with MainFrame._page_change_batch(self):
            MainFrame._switch_to_prepared_page(
                self, interface, _target_location=_target_location,
            )

    def _page_change_batch(self):
        """同宿主路由和跨宿主切换共用绘制批次；构建期及纯协调测试保持同步兼容。"""

        sizing = getattr(self, "_navigation_width", None)
        if sizing is not None:
            sizing.clear_preview()
        transition = getattr(self, "_page_transition", None)
        if transition is None:
            return nullcontext()
        return transition.batch(
            lambda: self._navigation_location_for_page(self.stackedWidget.currentWidget()),
        )

    def _switch_to_prepared_page(
        self, interface, *,
        _target_location: str | WorkspaceRoute | None,
    ) -> None:
        """同步提交导航身份与会话；调用方在完整布局确定后一次恢复绘制。"""

        workspace_pages = getattr(self, "_workspace_pages", {})
        next_section = next(
            (key for key, page in workspace_pages.items() if page is interface),
            None,
        )
        self._current_navigation_location = (
            _target_location or self._navigation_location_for_page(interface)
        )
        super().switchTo(interface)
        self._refresh_page_accent(interface)
        # 首次显示的页面可能仍带着构造期的旧几何：这里必须在首帧绘制前同时落实
        # 宿主最终几何和对应的响应式计划，否则用户会看到一次布局跳动。退出流程
        # 只需要页面可见性，不再为关闭路径同步跑一整代重规划。
        if not getattr(self, "_closing", False):
            settle_responsive_layout(interface, self._responsive_coordinator())
        route_key = getattr(interface, "objectName", lambda: "")()
        if next_section is not None:
            self._sync_workspace_navigation_selection(
                workspace_pages[next_section].current_route
            )
        elif route_key:
            # FluentWindow 默认等页面过渡结束才更新 NavigationPanel。业务页面已经
            # 切换时选中态若仍停在旧项，会让快速连续点击看起来没有响应。
            self.navigationInterface.setCurrentItem(route_key)
        self._focus_device_entry_after_navigation()

    def _on_stacked_page_changed(self, index: int) -> None:
        """统一处理点击导航和程序切页造成的业务宿主页可见性变化。"""

        self._global_device_bar.dismiss_popups()
        workspace_pages = getattr(self, "_workspace_pages", {})
        current = self.stackedWidget.widget(index)
        self._current_navigation_location = self._navigation_location_for_page(current)
        next_section = next(
            (key for key, page in workspace_pages.items() if page is current),
            None,
        )
        previous_section = getattr(self, "_visible_workspace_section", None)
        self._sync_global_session_controls()
        if previous_section == next_section:
            return
        if previous_section is not None:
            workspace_pages[previous_section].deactivate("top_level_navigation")
        self._visible_workspace_section = next_section
        if next_section is None:
            return
        page = workspace_pages[next_section]
        page.activate()
        self._sync_workspace_navigation_selection(page.current_route)
        self._sync_global_session_controls()

    def _focus_device_entry_after_navigation(self) -> None:
        """从展开的导航进入工作区后，把焦点交给当前页的设备入口。"""
        panel = self.navigationInterface.panel
        if panel.displayMode != NavigationDisplayMode.EXPAND:
            return
        focus = QApplication.focusWidget()
        target: QWidget = self._global_device_bar.targets_button
        remote = self._current_remote_panel()
        if remote is not None:
            target = self._device_hub.selection_focus_target()
        if (focus is not None and (focus is panel or panel.isAncestorOf(focus))
                and target.isVisible() and target.isEnabled()):
            # 只有键盘入口需要显示焦点框，鼠标切页仍保留后续 Tab 导航能力。
            target.setFocus(
                Qt.FocusReason.TabFocusReason
                if self._navigation_keyboard_focus
                else Qt.FocusReason.OtherFocusReason,
            )

    def _sync_sidebar_toggle(self) -> None:
        """开关表示整列的可见性，菜单在图标和文字间切换时不改变其含义。"""
        navigation = self.navigationInterface
        button = self._sidebar_toggle
        hidden = navigation.isHidden()
        action = tr("展开侧栏") if hidden else tr("收起侧栏")
        icon = ResourceIcon("sidebar-show.svg" if hidden else "sidebar-hide.svg")
        button.setIcon(icon.icon())
        button.setToolTip(action)
        button.setAccessibleName(action)
        # 侧栏重新显示时仍要让左上角开关接收点击。
        button.raise_()

    def _toggle_sidebar_visibility(self, *_args) -> None:
        """隐藏整列并释放布局占宽，打开时按当前窗口宽度恢复先前的导航形态。"""
        if not self._startup_complete or self._closing:
            return
        navigation = self.navigationInterface
        self._navigation_layout_timer.stop()
        if navigation.isHidden():
            navigation.show()
            self._sync_navigation_width_mode()
        else:
            animation = navigation.panel.expandAni
            # 结束信号同步送达，先隐藏才能阻止排队的反向点击重新启动展开。
            navigation.hide()
            if animation.state() != QAbstractAnimation.State.Stopped:
                animation.setCurrentTime(animation.duration())
        self._sync_sidebar_toggle()
        self._navigation_reflow_timer.start(0)

    def _toggle_navigation_panel(self, *_args) -> None:
        """手动收放优先向窗外延伸，空间不足时保持窗口边界不动。"""
        if self._closing or not self._startup_complete:
            return
        panel = self.navigationInterface.panel
        self._navigation_layout_timer.stop()
        animation = panel.expandAni
        if animation.state() == QAbstractAnimation.State.Running:
            if not animation.property("expand"):
                # Fluent 在收起期间不会再次展开，尾沿按最后一次点击选择处理。
                self._navigation_expanded_by_user = not self._navigation_expanded_by_user
                return
            animation.stop()
        self._navigation_expanded_by_user = panel.displayMode != NavigationDisplayMode.EXPAND
        if self._navigation_expanded_by_user:
            self._expand_navigation_panel(use_animation=True)
        else:
            self._begin_navigation_width_change(self.NAVIGATION_COMPACT_WIDTH)
            panel.collapse()

    def _begin_navigation_width_change(self, target: int) -> None:
        """同一窗口只订阅一次导航动画，自动宽度断点不主动改变窗口大小。"""
        panel = self.navigationInterface.panel
        if self._navigation_width is None:
            self._navigation_width = NavigationWidth(
                self, self._content_surface, panel.expandAni,
            )
        self._page_transition.cancel()
        self._navigation_width.begin(panel.width(), target)

    def _expand_navigation_panel(self, *, use_animation: bool) -> None:
        """无动画展开时 Fluent 不发送模式通知，需同步一次入口和正文。"""
        panel = self.navigationInterface.panel
        if use_animation and self._navigation_expanded_by_user:
            self._begin_navigation_width_change(panel.expandWidth)
        panel.expand(use_animation)
        if not use_animation:
            self._on_navigation_display_mode_changed(panel.displayMode)

    def _sync_navigation_width_mode(self) -> None:
        """按用户选择或默认断点同步图标栏与常驻展开栏。"""
        if not getattr(self, "_layout_ready", False) or self.navigationInterface.isHidden():
            return
        panel = self.navigationInterface.panel
        expanded = self._navigation_expanded_by_user
        if expanded is None:
            expanded = self.width() >= self.NAVIGATION_EXPAND_BREAKPOINT
        if panel.expandAni.state() != QAbstractAnimation.State.Stopped:
            self._navigation_layout_timer.start()
            return
        if expanded and panel.displayMode != NavigationDisplayMode.EXPAND:
            self._expand_navigation_panel(use_animation=False)
        elif not expanded and panel.displayMode == NavigationDisplayMode.EXPAND:
            panel.collapse()

    def _on_navigation_display_mode_changed(
        self,
        mode: NavigationDisplayMode,
    ) -> None:
        """导航形态变化后同步当前入口并在动画尾沿重排内容。"""

        self._sync_navigation_accessibility()
        self._sync_navigation_typography()
        current = self.stackedWidget.currentWidget()
        for section, page in getattr(self, "_workspace_pages", {}).items():
            if page is current:
                self._sync_workspace_navigation_selection(
                    self._workspace_pages[section].current_route
                )
                break
        delay = (
            self.navigationInterface.panel.expandAni.duration() + 20
            if mode == NavigationDisplayMode.EXPAND
            else 0
        )
        self._navigation_reflow_timer.start(delay)
        # 宽度协调由显示和缩放事件触发；模式通知也会来自用户主动收起，
        # 若在此重新按宽度展开，宽窗的收起选择会在动画尾沿立即被覆盖。

    def _on_navigation_animation_finished(self) -> None:
        """在导航最终宽度提交后刷新当前项位置和响应式布局。"""

        panel = self.navigationInterface.panel
        self._sync_navigation_typography()
        if panel.displayMode == NavigationDisplayMode.COMPACT:
            self._release_navigation_width()
            # 上游收起尾沿会重新设置 QStyle，清除面板背景填充和调色板。
            # 恢复当前材质策略，避免关闭云母后透明或开启后重新被实色遮挡。
            panel.setPalette(self.navigationInterface.palette())
            panel.setAutoFillBackground(not self._has_translucent_chrome())
            if self._navigation_expanded_by_user and not self.navigationInterface.isHidden():
                self._expand_navigation_panel(use_animation=True)
                return
        current = self.navigationInterface.panel.currentItem()
        if current is not None:
            self._pending_navigation_scroll_key = str(
                current.property("routeKey") or ""
            )
            self._navigation_scroll_timer.start(0)
        self._navigation_reflow_timer.start(0)

    def _release_navigation_width(self) -> None:
        """最大化期间收起时，等待系统还原普通窗口后退回临时宽度。"""
        if self._closing or self._navigation_width is None:
            return
        if self.navigationInterface.panel.displayMode == NavigationDisplayMode.COMPACT:
            self._navigation_width.release()

    def _settle_navigation_content_layout(self) -> None:
        """用导航动画结束后的真实 viewport 重新规划响应式控件。"""

        if getattr(self, "_closing", False):
            return
        self._request_side_panel_reflow(self, ReflowReason.RESIZE)

    def _navigation_widget(self, route_key: str):
        """按键读取导航控件；缺失键返回 None，不依赖异常控制流。"""

        navigation = getattr(self, "navigationInterface", None)
        if navigation is None:
            return None
        entry = navigation.panel.items.get(route_key)
        return entry.widget if entry is not None else None

    def _sync_navigation_accessibility(self, *_args) -> None:
        """统一导航项、折叠按钮的中文提示和可访问名称。"""

        navigation = getattr(self, "navigationInterface", None)
        if navigation is None:
            return
        navigation.setAccessibleName(tr("主导航"))
        panel = navigation.panel
        panel.menuButton.setAccessibleName(tr("展开或收起主导航"))
        panel.menuButton.setToolTip(tr("展开或收起主导航"))
        self._sync_sidebar_toggle()
        for route_key, label in getattr(self, "_navigation_labels", {}).items():
            item = self._navigation_widget(route_key)
            if item is None:
                continue
            if isinstance(item, TaskNavigationButton):
                # 通用重同步不能覆盖在途数量和未读异常；重复快照不会重播成功动画。
                item.set_snapshot(self._task_page.navigation_snapshot())
                continue
            item.setAccessibleName(label)
            item.setToolTip(label)

    def _sync_workspace_navigation_selection(self, route: WorkspaceRoute) -> None:
        """把当前规范功能映射到左栏一级入口，不以物理宿主代替用户所在页面。"""

        navigation = getattr(self, "navigationInterface", None)
        if navigation is None:
            return
        host = getattr(self, "_workspace_feature_hosts", {}).get(route.section)
        feature = host.canonical_feature(route.feature) if host is not None else route.feature
        route_key = getattr(self, "_workspace_navigation_keys", {}).get((route.section, feature))
        if route_key is None:
            return
        navigation.setCurrentItem(route_key)
        self._pending_navigation_scroll_key = route_key
        self._navigation_scroll_timer.start(0)

    def _ensure_current_navigation_item_visible(self) -> None:
        """只纵向定位当前入口，展开动画不能把图标列横向卷出视口。"""

        route_key = self._pending_navigation_scroll_key
        self._pending_navigation_scroll_key = ""
        if not route_key:
            return
        navigation = getattr(self, "navigationInterface", None)
        if navigation is None:
            return
        item = self._navigation_widget(route_key)
        if item is None or item.isHidden():
            return
        panel = navigation.panel
        panel.scrollArea.horizontalScrollBar().setValue(0)
        if not panel.scrollWidget.isAncestorOf(item):
            return
        # 动画首帧中控件已展开而视口仍窄，ensureWidgetVisible 会同时水平居中。
        # 用纵向中心与半高保留完整入口及上下留白，固定 x=0 遵循参考导航的图标列。
        center = item.mapTo(panel.scrollWidget, item.rect().center())
        panel.scrollArea.ensureVisible(0, center.y(), 0, item.height() // 2 + 12)

    def _on_workspace_route_changed(self, route: WorkspaceRoute) -> None:
        workspace_router.on_workspace_route_changed(self, route)

    def _sync_log_device_context(self) -> None:
        device_context_coordinator.sync_log_device_context(self)

    def _sync_device_context(self, *_args) -> None:
        device_context_coordinator.sync_device_context(self, *_args)

    def _sync_device_metadata(self, devices: list[str], *, incremental: bool = False) -> None:
        device_context_coordinator.sync_device_metadata(self, devices, incremental=incremental)

    def _sync_device_labels(self) -> None:
        device_context_coordinator.sync_device_labels(self)

    def _on_device_info_updated(self, device: str, info: dict) -> None:
        device_context_coordinator.on_device_info_updated(self, device, info)

    def _open_device_tool(self, section: str, feature: str, device_id: str) -> None:
        """概览快捷入口只接受已选在线目标，多选时保持其他目标不变。"""

        context = self.left_panel.device_context_snapshot()
        if context.discovery_state != "ready" or device_id not in context.selected_devices:
            return
        self._open_workspace_feature(section, feature, device_id=device_id)

    def _current_feature_host(self) -> WorkspaceFeatureHost | None:
        """只从当前可见物理页面解析宿主，后台会话不改变全局栏。"""

        current = self.stackedWidget.currentWidget()
        for section, page in getattr(self, "_workspace_pages", {}).items():
            if page is current:
                return self._workspace_feature_hosts[section]
        return None

    def _sync_global_session_controls(self) -> None:
        session_coordinator.sync_global_session_controls(self)

    def _select_operation_devices(self, devices: list[str]) -> None:
        device_context_coordinator.select_operation_devices(self, devices)

    def _current_remote_panel(self):
        """仅在设备概览可见时提供页内镜像焦点和勾选保护。"""
        host = self._current_feature_host()
        if host is None or host.section_key != "devices" or host.current_feature != "overview":
            return None
        return self.left_panel.remote_panel

    def _show_remote_device_selector(self) -> None:
        """镜像快捷键缺少目标时，将焦点交给当前页的设备列表。"""
        remote = self._current_remote_panel()
        if remote is not None and not self._closing:
            self._device_hub.focus_device_selection()

    def _select_ios_overview_devices(self, devices: list[str]) -> None:
        device_context_coordinator.select_ios_overview_devices(self, devices)

    def _sync_mirror_operations(self) -> None:
        device_context_coordinator.sync_mirror_operations(self)

    def _choose_global_session(self, device_id: str) -> None:
        session_coordinator.choose_global_session(self, device_id)

    def _close_global_session(self) -> None:
        session_coordinator.close_global_session(self)

    def _prepare_global_connection(self) -> "DeviceConnectionPanel | None":
        """按下时只准备隐藏表单。移出按钮取消点击时不启动扫码，也不展开。"""
        if self._closing or not self._device_hub.isVisibleTo(self):
            return None
        if self._connection_panel is not None:
            return self._connection_panel
        from gui.adapters.adb_pairing import QtAdbPairing
        from gui.widgets.device_connection import DeviceConnectionPanel

        if self._adb_pairing is None:
            self._adb_pairing = QtAdbPairing(self.task_supervisor, self)
            self._adb_pairing.connected.connect(self._on_wireless_connected)
        panel = DeviceConnectionPanel(
            self._adb_pairing, history=self.left_panel.connection_history(),
            parent=self._device_hub, animated=True,
        )
        self._connection_panel = panel
        self._device_hub.set_connection_panel(panel)
        panel.transition_changed.connect(self._on_connection_transition_changed)
        panel.reveal_geometry_changed.connect(self._sync_device_reveal_geometry)
        panel.address_connect_requested.connect(self._connect_address)
        self.adb_controller.signals.connection_completed.connect(panel.complete_address_connection)
        panel.expanded_changed.connect(self._device_hub.set_connection_expanded)
        return panel

    def _show_global_connection(self) -> None:
        """快速点击和键盘激活也能直接展开，确认点击后才允许启动配对。"""
        panel = self._prepare_global_connection()
        if panel is None:
            return
        if panel.is_expanded:
            panel.collapse()
        else:
            panel.expand(history=self.left_panel.connection_history())

    def _connect_address(self, target: str, request_id: str) -> None:
        """地址请求沿用任务反馈准入，并把终态关联到仍然打开的连接面板。"""
        submitted = False

        def submit(address):
            nonlocal submitted
            self.adb_controller.connect_device(address, request_id=request_id)
            submitted = True

        self._action_feedback.dispatch(ACTION_SIGNALS["connect_requested"], submit, (target,))
        if not submitted and self._connection_panel is not None:
            # 已有同类任务或关闭准入拒绝时，不把面板留在永远等不到结果的忙碌状态。
            self._connection_panel.complete_address_connection(request_id, False)

    def _on_wireless_connected(self, outcome) -> None:
        """仅接纳当前已核实连接；页内反馈不再重复发送全局完成 Toast。"""
        pairing = self._adb_pairing
        if not self._closing and pairing is not None and pairing.accepts_outcome(outcome):
            self.adb_controller.accept_wireless_connection(outcome)

    def _on_nav_requested(self, key: str | WorkspaceRoute) -> None:
        record_ui_phase("navigation.request")
        workspace_router.on_nav_requested(self, key)
        record_ui_phase("navigation.applied")

    def _on_run_library_error(self, message: str) -> None:
        """保存错误在当前页提示，不导航或把底层设备路径写入日志。"""
        if self._closing:
            return
        show_toast(
            self, title=tr("测试结果"), content=message, level="warning",
        )

    def _reuse_test_run(self, record: RunRecord) -> None:
        """只恢复参数；设备仍由当前会话准入决定，历史记录不能自动执行。"""
        if record.kind == "performance":
            self._open_workspace_feature(
                "system", "performance", payload={"run_parameters": record.parameters},
            )
        elif record.kind == "monkey":
            panel = self.left_panel.app_panel
            if panel is None:
                return
            try:
                panel.apply_run_parameters(record.parameters)
            except (TypeError, ValueError):
                self._on_run_library_error(tr("请先停止当前测试，并检查方案参数是否完整有效。"))
                return
            self._open_workspace_feature("apps", "overview")

    def _open_workspace_feature(
        self,
        section: str,
        feature: str = "overview",
        *,
        device_id: str = "",
        payload=None,
    ) -> bool:
        """在所属主页面打开内嵌功能，不创建独立业务窗口。"""

        with MainFrame._page_change_batch(self):
            return MainFrame._open_workspace_feature_now(
                self, section, feature, device_id=device_id, payload=payload,
            )

    def _open_workspace_feature_now(
        self, section: str, feature: str, *, device_id: str, payload,
    ) -> bool:
        return workspace_router.open_workspace_feature_now(
            self, section, feature, device_id=device_id, payload=payload,
        )

    def _setup_shortcuts(self) -> None:
        self._actions.setup_shortcuts()

    def _request_device_refresh(self) -> None:
        """让 SidePanel 统一提交扫描状态并抑制重复刷新。"""

        monitor = getattr(self, "_ios_discovery", None)
        if monitor is not None:
            monitor.request_refresh()
        self.left_panel.request_device_refresh()

    def _on_theme_changed(self, _name: str):
        """主题变化后刷新窗口与页面状态，并持久化主题选择。"""
        if self._closing:
            return
        sizing = getattr(self, "_navigation_width", None)
        if sizing is not None:
            sizing.clear_preview()
        transition = getattr(self, "_page_transition", None)
        if transition is not None:
            transition.cancel()
        _debug_log(self, "ui.theme", action="apply", phase="applied", theme=_name)
        from core.settings_manager import AppSettings

        AppSettings.instance().set("theme", _name)

        settings_page = getattr(self, "_settings_page", None)
        if settings_page is not None:
            label = settings_page.THEME_LABELS.get(_name, tr("跟随系统"))
            blocker = QSignalBlocker(settings_page.theme_card.combo_box)
            settings_page.theme_card.combo_box.setCurrentText(label)
            del blocker

        self._refresh_save_path()
        self._sync_mac_material()
        self._refresh_window_chrome_theme()
        self._sync_title_bar_typography()
        self._sync_sidebar_toggle()
        self._theme_navigation_widget.sync_theme()
        self.left_panel.apply_device_theme()
        task_page = getattr(self, "_task_page", None)
        if task_page is not None:
            task_page._sync_theme_state()

    def _content_pages(self) -> tuple[QWidget, ...]:
        """返回主窗口直接持有的页面，供强调色按可见页刷新。"""
        pages = [
            getattr(self, name, None)
            for name in (
                "_home_page", "_devices_page", "_apps_page",
                "_system_page", "_tasks_page", "_settings_page",
            )
        ]
        pages.extend(getattr(self, "_workspace_pages", {}).values())
        return tuple(page for page in pages if page is not None)

    def _refresh_page_accent(self, page: QWidget | None) -> None:
        """只刷新当前页的注入样式；隐藏页在下次显示时按代次补刷。"""
        if page is None:
            return
        revision = getattr(self, "_accent_revision", 0)
        if getattr(page, "_accent_applied_revision", -1) == revision:
            return
        for widget in (page, *page.findChildren(QWidget)):
            refresh_fluent_widget_style(widget)
        setattr(page, "_accent_applied_revision", revision)

    def _on_accent_color_changed(self, color: str) -> None:
        """强调色变化后刷新主窗口及当前可见页面，隐藏页延迟到显示时补刷。"""

        icon = load_app_icon(color)
        QApplication.setWindowIcon(icon)
        self.setWindowIcon(icon)
        self._accent_revision = getattr(self, "_accent_revision", 0) + 1
        self._sync_plain_container_palettes()
        refresh_fluent_widget_style(self)
        for page in self._content_pages():
            if not page.isVisible():
                continue
            for widget in (page, *page.findChildren(QWidget)):
                refresh_fluent_widget_style(widget)
            setattr(page, "_accent_applied_revision", self._accent_revision)
        self.left_panel._on_theme_changed(BaseStyles.current_theme())
        for name in (
            "_home_page",
            "_devices_page",
            "_apps_page",
            "_system_page",
            "_tasks_page",
            "_settings_page",
        ):
            page = getattr(self, name, None)
            if page is None:
                continue
            QWidget.update(page)
            for child in page.findChildren(QWidget):
                # 表格等视图的 update 重载要求模型索引；此处只请求 QWidget 重绘，
                # 其 viewport 也在后代列表中，不能误入数据视图的更新接口。
                QWidget.update(child)

    def _sync_mac_material(self) -> None:
        material = getattr(self, "_mac_material", None)
        if material is not None and self.isVisible() and not getattr(self, "_closing", False):
            material.sync(BaseStyles.resolved_theme() == "Dark", self._mac_glass_requested)

    def _on_mac_material_changed(self, enabled: bool) -> None:
        self._mac_glass_active = enabled
        if not getattr(self, "_closing", False):
            self._sync_material_surface_styles()
            self._refresh_window_chrome_theme()

    def _has_translucent_chrome(self) -> bool:
        """窗口外壳只在系统已启用云母或磨砂时透出原生材质。"""
        return self.isMicaEffectEnabled() or getattr(self, "_mac_glass_active", False)

    def _normalBackgroundColor(self):
        if self._has_translucent_chrome():
            tint = QColor(BaseStyles.color("CONTENT_BG"))
            tint.setAlphaF(0.65)
            return tint
        return super()._normalBackgroundColor()

    def setMicaEffectEnabled(self, isEnabled: bool) -> None:
        """按当前平台应用窗口材质首选项，实际生效后再把对应 Qt 表面设为透明。"""

        super().setMicaEffectEnabled(isEnabled)
        # FluentWidget 构造期间也会调用此公开边界，此时尚无导航和内容栈。
        if getattr(self, "navigationInterface", None) is None:
            return
        if getattr(self, "_mac_material", None) is not None:
            self._mac_glass_requested = isEnabled
            self._sync_mac_material()
            return
        if QApplication.platformName() == "windows":
            from gui.window_effects import sync_mica_backdrop

            applied = sync_mica_backdrop(int(self.winId()), self.isMicaEffectEnabled())
            if self.isMicaEffectEnabled() and not applied:
                super().setMicaEffectEnabled(False)
        self._sync_material_surface_styles()
        self._refresh_window_chrome_theme()

    def _sync_material_surface_styles(self) -> None:
        """标题和导航共用窗后材质，内容区固定使用主题底色，避免壁纸染色。"""

        sizing = getattr(self, "_navigation_width", None)
        if sizing is not None:
            sizing.clear_preview()
        transition = getattr(self, "_page_transition", None)
        if transition is not None:
            transition.cancel()
        # 云母只改变材质，页面形状保持一致；横幅滚动视口与内容壳共用左上圆角。
        corner_radius = self._CONTENT_CORNER_RADIUS
        for page in (getattr(self, "_home_page", None), getattr(self, "_settings_page", None)):
            if page is not None:
                page.set_top_left_radius(corner_radius)
        light = BaseStyles.color_for("Light", "WINDOW_BG")
        dark = BaseStyles.color_for("Dark", "WINDOW_BG")
        content_surface = getattr(self, "_content_surface", None)
        if content_surface is not None:
            surface_rule = "QWidget#workspaceSurface {{ background-color: {}; border: none; }}"
            setCustomStyleSheet(
                content_surface,
                surface_rule.format(BaseStyles.color_for("Light", "CONTENT_BG")),
                surface_rule.format(BaseStyles.color_for("Dark", "CONTENT_BG")),
            )
        # 内容壳承接原生 FluentWindow 的表面；内层栈保持透明，避免重复叠色。
        for surface, selector, light_color, dark_color, border in (
            (
                self.stackedWidget,
                "StackedWidget",
                "transparent" if content_surface is not None else light,
                "transparent" if content_surface is not None else dark,
                "none",
            ),
            (
                self.navigationInterface.panel,
                "NavigationPanel[menu=false]",
                "transparent" if self._has_translucent_chrome() else light,
                "transparent" if self._has_translucent_chrome() else dark,
                # 保留两侧各 1px 的导航内距，展开时图标中线保持不动。
                "1px solid transparent",
            ),
        ):
            setCustomStyleSheet(
                surface,
                f"{selector} {{ background-color: {light_color}; "
                f"border: {border}; border-radius: 0px; }}",
                f"{selector} {{ background-color: {dark_color}; "
                f"border: {border}; border-radius: 0px; }}",
            )

    def _refresh_window_chrome_theme(self) -> None:
        """在 Mica/DWM 更新之后重新同步 FluentWindow 壳层的实际明暗外观。"""

        if getattr(self, "_closing", False):
            return
        # FluentWindow 默认用 120 ms 动画切换根背景，但外层堆栈的主题 QSS
        # 会立即生效。两者不同步时，暗色半透明边框会短暂叠在浅色背景上；
        # 项目契约要求主题 QSS 生效时根背景同步完成，因此这里停止动画并直达终态。
        self.backgroundColorAni.stop()
        self.setBackgroundColor(self._normalBackgroundColor())
        self._sync_plain_container_palettes()
        apply_dark_title_bar(self)
        self._sync_window_border()

    def _sync_window_border(self) -> None:
        """仅更新已显示主窗的原生外边框，关闭及重建句柄期间不创建新窗口。"""
        if sys.platform != "win32" or getattr(self, "_closing", False) or not self.isVisible():
            return
        handle = self.effectiveWinId()
        if handle:
            sync_window_border(int(handle), BaseStyles.get_color("BORDER_COLOR"))

    def _onThemeChangedFinished(self) -> None:
        """沿用 Gallery 的延后同步，覆盖 Windows 主题消息晚于 Qt 样式提交的情况。"""
        super()._onThemeChangedFinished()
        QTimer.singleShot(100, self, self._refresh_window_chrome_theme)

    def _bind_system_theme_changes(self) -> None:
        """跟随 Qt 的系统配色信号，在应用运行中重新解析 System 主题。"""

        style_hints = QApplication.styleHints()
        signal = getattr(style_hints, "colorSchemeChanged", None)
        if signal is not None:
            signal.connect(self._on_system_color_scheme_changed)

    def _on_system_color_scheme_changed(self, *_args) -> None:
        if BaseStyles.current_theme() == "System":
            BaseStyles.switch_theme("System")

    def _sync_plain_container_palettes(self) -> None:
        """让移植页面及隐藏卡片立即承接当前应用主题。"""

        app = QApplication.instance()
        if not isinstance(app, QApplication):
            return
        palette = app.palette()
        candidates = []
        shell_roots = tuple(
            filter(
                None,
                (
                    getattr(self, "navigationInterface", None),
                    getattr(self, "titleBar", None),
                ),
            )
        )
        candidates.extend(shell_roots)
        navigation = getattr(self, "navigationInterface", None)
        if navigation is not None:
            candidates.extend(navigation.findChildren(NavigationPanel))
        shell_ids = {id(widget) for widget in candidates}
        for name in (
            "_home_page",
            "_devices_page",
            "_apps_page",
            "_system_page",
            "_tasks_page",
            "_settings_page",
        ):
            page = getattr(self, name, None)
            if page is None:
                continue
            candidates.append(page)
            viewport = getattr(page, "viewport", None)
            if callable(viewport):
                candidates.append(viewport())
            widget = getattr(page, "widget", None)
            if callable(widget):
                candidates.append(widget())
            body = getattr(page, "body", None)
            if body is not None:
                body_viewport = getattr(body, "viewport", None)
                if callable(body_viewport):
                    candidates.append(body_viewport())
                body_widget = getattr(body, "widget", None)
                if callable(body_widget):
                    candidates.append(body_widget())
        roots = []
        seen: set[int] = set()
        for widget in filter(None, candidates):
            identity = id(widget)
            if identity in seen:
                continue
            seen.add(identity)
            roots.append(widget)
            widget.setPalette(palette)
            # 页面留白始终透出共享内容层；只有窗口壳在关闭云母时填充根底色。
            widget.setAutoFillBackground(
                identity in shell_ids and not self._has_translucent_chrome()
            )
            widget.update()

        # 壳层透明不等于沿用旧调色板；文字、图标仍需同步当前主题。
        for root in shell_roots:
            for child in root.findChildren(QWidget):
                child.setPalette(palette)
                child.update()

        # qfluentwidgets 用 120 ms 动画更新 CardWidget 背景。隐藏业务页面的
        # 动画不会推进，稍后打开时会保留切换前的浅色卡片，因此在主题切换边界
        # 直接同步静止态背景；悬停/按压后仍由组件自己的动画接管。
        for root in roots:
            for container in root.findChildren(QWidget):
                if container.autoFillBackground():
                    container.setPalette(palette)
                    container.update()
            if isinstance(root, CardWidget):
                root._updateBackgroundColor()
                root.backgroundColorAni.setCurrentTime(root.backgroundColorAni.duration())
                root.update()
            for card in root.findChildren(CardWidget):
                card._updateBackgroundColor()
                card.backgroundColorAni.setCurrentTime(card.backgroundColorAni.duration())
                card.update()

    def _on_ui_font_changed(self, _config) -> None:
        """应用新的界面字体。"""

        self.setFont(BaseStyles.font_for_role(FontRole.UI))
        self._sync_title_bar_typography()
        self._sync_navigation_typography()

    def _sync_title_bar_typography(self) -> None:
        """品牌固定使用 12pt，字体家族、主题颜色及系统显示缩放仍跟随界面。"""
        bar = cast(FluentTitleBar, self.titleBar)
        label = bar.titleLabel
        apply_label_role(label, FontRole.UI)
        font = BaseStyles.font_for_role(FontRole.UI, self.BRAND_FONT_SIZE)
        label.setFont(font)
        set_fluent_font_rule(label, f"QLabel#titleLabel {{ {font_qss(font)} }}")
        label.adjustSize()
        toggle = self._sidebar_toggle
        height = max(toggle.height(), label.fontMetrics().height() + 4)
        bar.setFixedHeight(height)
        self._sync_caption_button_position()
        panel = self.navigationInterface.panel
        toggle.move(
            (self.NAVIGATION_COMPACT_WIDTH - toggle.width()) // 2,
            (height - toggle.height()) // 2,
        )
        panel.vBoxLayout.setContentsMargins(0, height + panel.topLayout.spacing(), 0, 5)
        self.widgetLayout.setContentsMargins(0, height, 0, 0)

    def _sync_caption_button_position(self) -> None:
        """普通窗口将整组按键居中，最大化时保留屏幕顶边和右上角的点击区域。"""
        bar = getattr(self, "titleBar", None)
        if sys.platform == "darwin" and self.isVisible():
            # 标题栏高度或窗口状态改变时，系统按钮也可能换回默认位置。
            self._sync_mac_caption_tracking()
            return
        if sys.platform != "win32" or not isinstance(bar, FluentTitleBar):
            return
        top = 0
        if not self.isMaximized() and not self.isFullScreen():
            top = max(0, (bar.height() - bar.closeBtn.height()) // 2)
        bar.buttonLayout.setContentsMargins(0, top, 0, 0)

    def systemTitleBarRect(self, size: QSize) -> QRect:  # noqa: N802
        """保留 Fluent 的右侧位置，按 Qt 实际标题栏中线摆放 macOS 原生按钮。"""
        rect = super().systemTitleBarRect(size)
        if sys.platform == "darwin" and isinstance(self.titleBar, FluentTitleBar) and self.width():
            # 无边框库传入 AppKit 点。两侧宽度之比只包含手动缩放，不能再乘 Retina 倍率。
            middle = round(self.titleBar.height() * size.width() / self.width() / 2)
            rect.translate(0, middle - rect.center().y())
        return rect

    def _sync_mac_caption_tracking(self) -> None:
        """原生按钮在系统布局后移动到右侧，同步鼠标进出区域。"""
        if sys.platform != "darwin":
            return
        material = getattr(self, "_mac_material", None)
        if material is not None and not getattr(self, "_closing", False):
            material.sync_caption_buttons(self.titleBar.height(), self._updateSystemButtonRect)

    def _sync_navigation_typography(self) -> None:
        """同步导航显式字体及文字空间，保留原有控件、路由和选中状态。

        Fluent 树节点的文本控件单独设置字体且在展开收起时恢复固定尺寸，
        因此字体变化和导航形态提交后都需更新叶子尺寸，不能仅依赖窗口继承。
        """
        navigation = getattr(self, "navigationInterface", None)
        if navigation is None:
            return
        items = [self._navigation_widget(key) for key in getattr(self, "_navigation_labels", {})]
        items.append(getattr(self, "_theme_navigation_widget", None))
        items = [item for item in items if item is not None]
        if not items:
            return
        font = BaseStyles.font_for_role(FontRole.UI)
        for item in items:
            item.setFont(font)
        # Fluent 为图标和文字两端保留 57px，面板边框另占 2px。
        width = max(
            self.NAVIGATION_BASE_WIDTH,
            max(item.fontMetrics().horizontalAdvance(item.text()) + 59 for item in items),
        )
        panel = navigation.panel
        width_changed = panel.expandWidth != width
        if width_changed:
            navigation.setExpandWidth(width)
        for item in items:
            text_item = getattr(item, "itemWidget", item)
            text_item.setFixedSize(
                (self.NAVIGATION_COMPACT_WIDTH if text_item.isCompacted else width) - 2,
                max(36, text_item.fontMetrics().height() + 2),
            )
            if text_item is not item:
                item.setFixedSize(item.sizeHint())
        if width_changed and panel.displayMode == NavigationDisplayMode.EXPAND:
            if panel.expandAni.state() != QAbstractAnimation.State.Stopped:
                # 动画继续使用原几何终点会覆盖新字号需要的宽度；收起仍保留原终点。
                if panel.expandAni.property("expand"):
                    target = panel.expandAni.endValue()
                    target.setWidth(width)
                    panel.expandAni.setEndValue(target)
            else:
                panel.resize(width, panel.height())

    def _toggle_theme(self):
        return self._actions.toggle_theme()

    def _connect_all_signals(self):
        """将左侧面板信号连接到 ADB Controller，并包装危险操作校验。"""
        LP = self.left_panel.signals
        CTL = self.adb_controller.signals
        AC = self.adb_controller

        self._action_feedback = ActionFeedbackPresenter(self)
        self._connect_controller_feedback(LP, CTL)
        signal_map = (
            self._device_signal_map(LP, AC)
            + self._app_signal_map(LP, AC)
            + self._testing_signal_map(LP, AC)
            + self._system_signal_map(LP, AC)
        )
        for signal_, handler in signal_map:
            signal_.connect(self._action_feedback.bind(LP, signal_, handler))
        self.left_panel.selected_devices_changed.connect(self._update_device_actions)
        self._update_device_actions()

    def _connect_controller_feedback(self, LP, CTL):
        CTL.devices_updated.connect(self._on_devices_updated)
        CTL.device_refresh_superseded.connect(self.left_panel.on_device_refresh_superseded)
        CTL.screenshot_batch_ready.connect(self._on_screenshot_batch_ready)
        LP.log_message.connect(self.log_service.log)
        CTL.record_target_finished.connect(self.left_panel.on_recording_target_finished)
        CTL.record_target_retryable.connect(self.left_panel.on_recording_target_retryable)
        CTL.monkey_target_finished.connect(self.left_panel.on_monkey_target_finished)
        apps_panel = self.left_panel.app_panel
        if apps_panel is None:
            raise RuntimeError("apps panel was not initialized before signal binding")
        apps_panel.set_run_library(self.run_library)
        CTL.run_record_ready.connect(self.run_library.record_run)
        apps_panel.monkey_preparation_requested.connect(self.adb_controller.prepare_monkey_targets)
        CTL.monkey_preparation_finished.connect(apps_panel.on_monkey_preparation_finished)
        operation_handler = getattr(
            self,
            "_on_operation_completed",
            self.left_panel.on_operation_completed,
        )
        CTL.operation_completed.connect(operation_handler)
        CTL.current_package_received.connect(self._on_current_package_received)
        apps_panel.program_edit.textChanged.connect(self._invalidate_package_query)
        CTL.device_info_updated.connect(self._on_device_info_updated)

    def _request_current_package(self, devices: list[str]) -> None:
        """唯一输入框一次只接收一台明确目标的查询，禁止重复请求争用回填。"""

        targets = list(dict.fromkeys(devices))
        apps = self.left_panel.app_panel
        if (apps is None or self._pending_package_device or len(targets) != 1
                or targets != self.left_panel.selected_devices):
            return
        self._pending_package_device = targets[0]
        self._package_query_invalidated = False
        apps.set_package_query_pending(True)
        try:
            self.adb_controller.get_current_package(targets)
        except Exception:
            self._finish_package_query()
            raise

    def _invalidate_package_query(self, *_args) -> None:
        """编辑输入或变更目标后，已发出的读取只完成自身，不再覆盖当前输入。"""

        if self._pending_package_device:
            self._package_query_invalidated = True

    def _finish_package_query(self) -> None:
        self._pending_package_device = ""
        apps = self.left_panel.app_panel
        if apps is not None:
            apps.set_package_query_pending(False)

    def _on_current_package_received(self, device: str, package: str) -> None:
        """在 GUI 主线程核对请求与选择后同步回填，避免额外队列间隙覆盖编辑。"""

        if device != self._pending_package_device or self._closing:
            return
        accepted = (not self._package_query_invalidated
                    and self.left_panel.selected_devices == [device])
        self._finish_package_query()
        if accepted:
            self.left_panel.update_current_package(device, package)

    def _on_screenshot_batch_ready(self, image_paths: list[str]) -> None:
        """把截图结果送入 Apps 分区的持久媒体页。"""

        if getattr(self, "_closing", False):
            return
        paths = [str(path) for path in image_paths if str(path)]
        if not paths:
            return
        payload = {"image_paths": paths, "focus_new": True}
        if (
            self.stackedWidget.currentWidget() is self._apps_page
            and self._apps_page.current_route.feature == "media"
        ):
            self._open_workspace_feature("apps", "media", payload=payload)
            return
        page = self._workspace_feature_hosts["apps"].update_feature("media", payload)
        if page is None:
            self.log_service.log(
                "DEBUG", "Screenshot results queued until the previous page closes",
            )
            return

    def _on_operation_completed(self, operation: str, success: bool, message: str) -> None:
        """转发操作结果，并将刷新失败映射为明确的 ADB 不可用状态。"""

        if getattr(self, "_closing", False):
            return
        failure_token = None
        if operation == "refresh":
            _discard_pending_scan(self)
            failure_token = None if success else object()
            self._refresh_failure_token = failure_token
        if operation == "get_package" and not success:
            self._finish_package_query()
        self.left_panel.on_operation_completed(operation, success, message)
        task_page = getattr(self, "_task_page", None)
        if task_page is not None and task_page.isVisible():
            task_page.refresh()
        if failure_token is not None:
            scan_thread = getattr(self, "_scan_thread", None)
            invalidate_snapshot = getattr(scan_thread, "invalidate_snapshot", None)
            if callable(invalidate_snapshot):
                invalidate_snapshot()

            def publish_failure() -> None:
                # 同一轮事件中可能已经接纳了新结果，旧失败不能撤销恢复后的在线状态。
                if not self._closing and self._refresh_failure_token is failure_token:
                    self._refresh_failure_token = None
                    self.left_panel.set_device_discovery_state("unavailable")

            QTimer.singleShot(0, self, publish_failure)

    def _device_signal_map(self, LP, AC):
        return [
            (LP.connect_requested, AC.connect_device),
            (LP.refresh_devices_requested, AC.refresh_devices),
            (LP.disconnect_requested, AC.disconnect_devices),
            (LP.restart_devices_requested, AC.restart_devices),
            (LP.restart_adb_requested, AC.restart_adb),
            (LP.reboot_mode_requested, AC.reboot_mode),
            (LP.tcpip_mode_requested, AC.tcpip_mode),
            (LP.screenshot_requested, AC.take_screenshot),
            (LP.screen_record_requested, AC.start_screen_record),
            (LP.screen_record_batch_requested, AC.start_screen_record),
            (LP.stop_screen_record_requested, AC.stop_screen_record),
            (LP.stop_screen_record_batch_requested, AC.stop_screen_record),
            (LP.batch_install_requested, AC.batch_install_apk),
            (LP.retrieve_logs_requested, AC.retrieve_device_logs),
            (LP.cleanup_logs_requested, AC.cleanup_device_logs),
            (LP.send_text_requested, AC.input_text),
            (LP.input_tap_requested, AC.input_tap),
            (LP.input_swipe_requested, AC.input_swipe),
            (LP.input_keyevent_requested, AC.input_keyevent),
        ]

    def _app_signal_map(self, LP, AC):
        return [
            (LP.get_program_requested, self._request_current_package),
            (LP.uninstall_app_requested, AC.uninstall_apk),
            (LP.clear_app_data_requested, AC.clear_app_data),
            (LP.restart_app_requested, AC.restart_app),
            (LP.print_activity_requested, AC.get_current_activity),
            (LP.parse_apk_info_requested, AC.parse_apk_info),
            (LP.disable_app_requested, AC.disable_app),
            (LP.disable_app_for_user_requested, AC.disable_app_for_user),
            (LP.enable_app_requested, AC.enable_app),
            (LP.force_stop_requested, AC.force_stop),
            (LP.send_broadcast_requested, AC.send_broadcast),
            (LP.start_activity_requested, AC.start_activity),
            (LP.execute_intent_requested, AC.execute_intent),
            (LP.open_deep_link_requested, AC.open_deep_link),
        ]

    def _testing_signal_map(self, LP, AC):
        return [
            (LP.start_monkey_requested, AC.run_monkey_test),
            (LP.start_monkey_batch_requested, AC.run_monkey_test),
            (LP.kill_monkey_requested, AC.kill_monkey),
            (LP.kill_monkey_batch_requested, AC.kill_monkey),
            (LP.capture_bugreport_requested, AC.capture_bugreport),
            (LP.pull_anr_file_requested, AC.pull_anr_files),
            (LP.dumpsys_meminfo_requested, AC.dumpsys_meminfo),
            (LP.dumpsys_cpuinfo_requested, AC.dumpsys_cpuinfo),
            (LP.dumpsys_battery_requested, AC.dumpsys_battery),
            (LP.top_snapshot_requested, AC.top_snapshot),
            (LP.gfxinfo_requested, AC.gfxinfo),
            (LP.wakelocks_requested, AC.wakelocks),
            (LP.netstats_detail_requested, AC.netstats_detail),
        ]

    def _system_signal_map(self, LP, AC):
        return [
            (LP.shell_command_requested, AC.run_shell_command),
            (LP.system_service_requested, AC.system_service),
            (LP.dumpsys_service_requested, AC.dumpsys_service),
            (LP.kernel_version_requested, AC.kernel_version),
            (LP.cpu_info_requested, AC.cpu_info),
            (LP.forward_port_requested, AC.forward_port),
            (LP.list_forwards_requested, AC.list_forwards),
            (LP.remove_forwards_requested, AC.remove_forwards),
            (LP.reverse_port_requested, AC.reverse_port),
            (LP.list_reverse_requested, AC.list_reverse),
            (LP.remove_reverse_requested, AC.remove_reverse),
            (LP.settings_list_requested, AC.settings_list),
            (LP.settings_get_requested, AC.settings_get),
            (LP.settings_put_requested, AC.settings_put),
            (LP.content_query_requested, AC.content_query),
            (LP.list_processes_requested, AC.list_processes),
            (LP.kill_process_requested, AC.kill_process),
            (LP.battery_set_requested, AC.battery_set),
            (LP.battery_reset_requested, AC.battery_reset),
            (LP.quick_setting_requested, AC.quick_setting),
            (LP.ime_list_requested, AC.ime_list),
            (LP.ime_set_requested, AC.ime_set),
            (LP.pm_features_requested, AC.pm_features),
            (LP.device_uptime_requested, AC.device_uptime),
            (LP.emu_sms_requested, AC.emu_sms),
            (LP.emu_call_requested, AC.emu_call),
            (LP.emu_geo_requested, AC.emu_geo),
        ]

    def _on_devices_updated(self, devices: list[str]):
        return device_context_coordinator.on_devices_updated(self, devices)

    def _update_device_actions(self, _devices=None) -> None:
        device_context_coordinator.update_device_actions(self, _devices)


    def _show_settings(self):
        page = getattr(self, "_settings_page", None)
        if page is not None:
            self.switchTo(page)
        return None

    def _open_cmd(self):
        """在项目根目录打开系统终端。"""
        import platform

        _debug_log(self, "ui.action", action="cmd", phase="requested")
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        system = platform.system()
        runner = ProcessRunner()
        if system == "Windows":
            runner.spawn(["cmd.exe", "/K", f'cd /d "{root}"'], creationflags=CREATE_NEW_CONSOLE)
            _debug_log(self, "ui.action", action="cmd", backend="windows", phase="launched")
        elif system == "Darwin":
            runner.spawn(["open", "-a", "Terminal", root])
            _debug_log(self, "ui.action", action="cmd", backend="macos", phase="launched")
        else:
            for term in ["x-terminal-emulator", "gnome-terminal", "konsole", "xfce4-terminal"]:
                if shutil.which(term):
                    runner.spawn([term], cwd=root)
                    _debug_log(
                        self,
                        "ui.action",
                        action="cmd",
                        backend="linux",
                        phase="launched",
                    )
                    return
            _debug_log(
                self,
                "ui.action",
                action="cmd",
                phase="blocked",
                reason="terminal_unavailable",
            )

    # ── 窗口和面板尺寸 ──────────────────────────────────────────────────

    def apply_window_size(self, w: int, h: int):
        self._cancel_user_resize_transaction()
        if self._navigation_width is not None:
            self._navigation_width.reset()
        preferred = normalize_window_size(w, h)
        self._preferred_window_size = QSize(preferred)
        self._apply_workspace_constraints(self._bound_screen, request_reflow=True)
        self._persist_window_size(preferred)

    def restore_default_window_size(self):
        """立即恢复并持久化默认窗口尺寸。"""

        if self.isMaximized() or self.isMinimized() or self.isFullScreen():
            self.showNormal()
        self.apply_window_size(DEFAULT_WINDOW_SIZE.width(), DEFAULT_WINDOW_SIZE.height())

    def _set_always_on_top_native(self, enabled: bool) -> bool:
        if os.name != "nt" or not self.isVisible():
            return False
        try:
            import ctypes
            from ctypes import wintypes

            hwnd = int(self.winId())
            pointer_bits = ctypes.sizeof(ctypes.c_void_p) * 8
            hwnd_topmost = ctypes.c_void_p((1 << pointer_bits) - 1)
            hwnd_notopmost = ctypes.c_void_p((1 << pointer_bits) - 2)
            swp_nosize = 0x0001
            swp_nomove = 0x0002
            swp_noactivate = 0x0010
            flags = swp_nosize | swp_nomove | swp_noactivate
            set_window_pos = ctypes.windll.user32.SetWindowPos
            set_window_pos.argtypes = [
                wintypes.HWND,
                wintypes.HWND,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_uint,
            ]
            set_window_pos.restype = wintypes.BOOL
            return bool(
                set_window_pos(
                    ctypes.c_void_p(hwnd),
                    hwnd_topmost if enabled else hwnd_notopmost,
                    0,
                    0,
                    0,
                    0,
                    flags,
                )
            )
        except Exception:
            return False

    def _set_always_on_top_qt(self, enabled: bool) -> bool:
        """非 Windows 更新 Qt 置顶请求，保留显隐、几何和窗口状态，不抢占后台窗口焦点。"""
        flag = Qt.WindowType.WindowStaysOnTopHint
        if bool(self.windowFlags() & flag) == enabled:
            return True
        visible = self.isVisible()
        state = self.windowState()
        geometry = self.saveGeometry()
        active = self.isActiveWindow()
        focus = self.focusWidget()
        without_activation = self.testAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setWindowFlag(flag, enabled)
        self.restoreGeometry(geometry)
        self.setWindowState(state)
        if visible:
            self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, not active)
            self.show()
            # Cocoa 重新显示窗口时可能撤销刚恢复的最大化，待原生窗口就绪后补回。
            if state & Qt.WindowState.WindowMaximized and self.windowState() != state:
                self.setWindowState(state)
            self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, without_activation)
            if active and not self.isMinimized():
                self.activateWindow()
                if focus is not None:
                    focus.setFocus(Qt.FocusReason.OtherFocusReason)
        return bool(self.windowFlags() & flag) == enabled

    def set_always_on_top(self, enabled: bool):
        self._always_on_top = bool(enabled)
        native_applied = False
        if os.name == "nt":
            # Windows 原生失败时不得通过重建窗口兜底，以免破坏材质与窗口生命周期。
            applied = native_applied = self._set_always_on_top_native(self._always_on_top)
        else:
            applied = MainFrame._set_always_on_top_qt(self, self._always_on_top)
            self._always_on_top = bool(self.windowFlags() & Qt.WindowType.WindowStaysOnTopHint)
        _debug_log(
            self,
            "ui.window",
            action="always_on_top",
            enabled=self._always_on_top,
            native_applied=native_applied,
            phase="applied" if applied else "deferred",
        )
        self._refresh_always_on_top_button()
        from core.settings_manager import AppSettings

        AppSettings.instance().set("always_on_top", self._always_on_top)

    def _refresh_always_on_top_button(self):
        card = getattr(getattr(self, "_settings_page", None), "pin_card", None)
        if card is not None and card.isChecked() != self._always_on_top:
            card.setChecked(self._always_on_top)

    @staticmethod
    def _request_side_panel_reflow(owner, reason: ReflowReason) -> None:
        """以兼容 mock/精简壳对象的方式请求 SidePanel 响应式重排。"""

        panel = getattr(owner, "left_panel", None)
        callback = getattr(panel, "request_responsive_reflow", None)
        if callable(callback):
            callback(reason)

    @staticmethod
    def _update_settings(settings, values: dict[str, object]) -> None:
        """优先批量更新配置，并兼容尚未提供批量接口的设置对象。"""

        set_many = getattr(type(settings), "set_many", None)
        if callable(set_many):
            settings.set_many(values)
            return
        for key, value in values.items():
            settings.set(key, value)

    def _schedule_window_size_save(self, size: QSize) -> None:
        if (
            not getattr(self, "_user_resize_transaction_active", False)
            or not getattr(self, "_layout_ready", False)
            or getattr(self, "_closing", False)
            or getattr(self, "_applying_workspace_constraints", False)
            or self.isMaximized()
            or self.isMinimized()
            or self.isFullScreen()
        ):
            return
        self._effective_window_size = QSize(size)
        self._pending_user_window_size = MainFrame._layout_size_for_save(self, size)
        self._window_size_save_timer.start(self.WINDOW_SIZE_SAVE_DEBOUNCE_MS)

    def _layout_size_for_save(self, size: QSize) -> QSize:
        """显式缩放和关闭时兜底保存使用同一份普通窗口宽度。"""
        sizing = getattr(self, "_navigation_width", None)
        return sizing.preferred_size(size) if sizing is not None else QSize(size)

    def _save_pending_window_size(self) -> None:
        size = getattr(self, "_pending_user_window_size", None)
        if size is None:
            size = getattr(self, "_pending_window_size", None)
        if size is None:
            self._user_resize_transaction_active = False
            return
        self._pending_user_window_size = None
        self._pending_window_size = None
        self._preferred_window_size = QSize(size)
        self._user_resize_transaction_active = False
        self._persist_window_size(size)

    def _poll_user_resize_transaction(self) -> None:
        if not getattr(self, "_user_resize_transaction_active", False):
            return
        if self._mouse_buttons_provider() & Qt.MouseButton.LeftButton:
            self._window_size_save_timer.start(self.WINDOW_SIZE_SAVE_POLL_MS)
            return
        self._finish_user_resize_transaction()

    def _persist_window_size(self, size: QSize) -> None:
        settings = AppSettings.instance()
        MainFrame._update_settings(
            settings,
            {"window_width": int(size.width()), "window_height": int(size.height())},
        )

    def _begin_user_resize_transaction(self) -> None:
        """只为成功启动的原生边缘缩放开启可持久化事务。"""

        self._discard_pending_user_resize()
        self._user_resize_transaction_active = True
        self._window_size_save_timer.start(self.WINDOW_SIZE_SAVE_DEBOUNCE_MS)

    def _finish_user_resize_transaction(self) -> None:
        if getattr(self, "_pending_user_window_size", None) is None:
            self._cancel_user_resize_transaction()
            return
        timer = getattr(self, "_window_size_save_timer", None)
        if timer is not None and timer.isActive():
            timer.stop()
        self._save_pending_window_size()

    def _cancel_user_resize_transaction(self) -> None:
        self._user_resize_transaction_active = False
        self._discard_pending_user_resize()

    def _discard_pending_user_resize(self) -> None:
        timer = getattr(self, "_window_size_save_timer", None)
        if timer is not None and timer.isActive():
            timer.stop()
        self._pending_user_window_size = None
        self._pending_window_size = None

    def _flush_pending_layout_state(self) -> None:
        if getattr(self, "_startup_aborting", False):
            return
        timer = getattr(self, "_window_size_save_timer", None)
        if timer is not None and timer.isActive():
            timer.stop()
            MainFrame._save_pending_window_size(self)

        # 原生无边框缩放在部分窗口系统上可能只产生 resizeEvent，而没有回到热区的
        # 事务完成回调。关闭前以最终可见状态兜底，确保尺寸和主题不会跨会话丢失。
        if (
            not self.isMaximized()
            and not self.isMinimized()
            and not self.isFullScreen()
            and not self._restricted_workspace
        ):
            size = MainFrame._layout_size_for_save(self, QSize(self.width(), self.height()))
            preferred_size = normalize_window_size(size.width(), size.height())
        else:
            preferred_size = QSize(self._preferred_window_size)
        self._preferred_window_size = QSize(preferred_size)
        MainFrame._update_settings(
            AppSettings.instance(),
            {
                "window_width": int(preferred_size.width()),
                "window_height": int(preferred_size.height()),
                "theme": BaseStyles.current_theme(),
            },
        )

    # ── 全局保存路径 ────────────────────────────────────────────────────

    def _refresh_save_path(self):
        """主题、窗口和设置卡只展示已选路径，避免同步探测断开的网络盘。"""
        path = str(AppSettings.instance().get("save_directory", "") or "")
        card = getattr(getattr(self, "_settings_page", None), "save_card", None)
        label = path or tr("系统默认目录")
        if card is not None and card.contentLabel.text() != label:
            card.setContent(label)
        return path

    def _on_save_path_clicked(self):
        return self._actions.choose_save_directory()

    def resizeEvent(self, event: QResizeEvent):
        super().resizeEvent(event)
        # 顶部开关独立于导航占宽，整列隐藏时仍保留相同的标题拖动区域。
        offset = self.NAVIGATION_COMPACT_WIDTH
        self.titleBar.setGeometry(offset, 0, self.width() - offset, self.titleBar.height())
        if sys.platform == "darwin":
            self._sync_mac_caption_tracking()
        sizing = getattr(self, "_navigation_width", None)
        if sizing is not None:
            if sizing.applying:
                return
            if (self._user_resize_transaction_active
                    and event.size().width() != event.oldSize().width()):
                sizing.reset()
            else:
                sizing.end()
                if sizing.has_temporary_width():
                    # 有些平台先发出还原状态，再送来原窗口的真实大小和位置。
                    QTimer.singleShot(0, self, self._release_navigation_width)
        forced_size = getattr(self, "_workspace_forced_size", None)
        if (
            not getattr(self, "_applying_workspace_constraints", False)
            and forced_size is not None
            and event.size() != forced_size
        ):
            self._workspace_forced_size = None
        controller = getattr(self, "_resize_controller", None)
        if controller is not None:
            controller.update_geometry()
        if getattr(self, "_layout_ready", False):
            self._navigation_layout_timer.start()
        self._schedule_window_size_save(event.size())

    def showEvent(self, event):
        glass_before_show = self._mac_glass_active
        super().showEvent(event)
        self._bind_window_screen()
        self._sync_mac_material()
        if sys.platform == "darwin":
            # 首次显示时 AppKit 会在 showEvent 返回后恢复系统默认悬停区域。
            QTimer.singleShot(0, self, self._sync_mac_caption_tracking)
        # Mac 磨砂切换会同步发出 enabledChanged，槽内已刷新外壳。其他情况仍须在
        # FluentWidget.showEvent 应用 Mica 后同步，避免浅色主题首帧出现黑色侧栏。
        if self._mac_glass_active == glass_before_show:
            self._refresh_window_chrome_theme()
        QTimer.singleShot(0, self, self._refresh_window_chrome_theme)
        if getattr(self, "_layout_ready", False):
            # show 返回后原生窗口可能立即绘制，零延时回调不能保证早于首帧。
            # 先提交导航占宽，再让当前页承接真实宽度，避免首页先错排再恢复。
            self._navigation_layout_timer.stop()
            self._sync_navigation_width_mode()
            settle_responsive_layout(
                self.stackedWidget.currentWidget(), self._responsive_coordinator()
            )
        if getattr(self, "_startup_complete", False):
            self._start_startup_services()

    def changeEvent(self, event):
        super().changeEvent(event)
        if sys.platform == "win32" and event.type() == QEvent.Type.ActivationChange:
            # 无边框库在原生焦点消息内重设系统强调色，消息返回后恢复应用边框。
            QTimer.singleShot(0, self, self._sync_window_border)
        if event.type() == QEvent.Type.WindowStateChange:
            if getattr(self, "_navigation_width", None) is not None:
                QTimer.singleShot(0, self, self._release_navigation_width)
            self._sync_caption_button_position()
            if (sys.platform == "darwin"
                    and (event.oldState() ^ self.windowState()) & Qt.WindowState.WindowMinimized):
                from gui.macos_dock_icon import update_minimized_dock_icon

                update_minimized_dock_icon(self)
            self._sync_mac_material()
            self._finish_user_resize_transaction()
            controller = getattr(self, "_resize_controller", None)
            if controller is not None:
                controller.update_geometry()

    def eventFilter(self, watched, event):
        """同步内容边界裁剪，并在原生调色板事件后恢复云母明暗。"""
        if watched is getattr(self, "_sidebar_toggle", None):
            # Fluent 导航按钮对任意鼠标释放都会发出点击，避免标题区右键误切换。
            if event.type() in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease):
                if event.button() != Qt.MouseButton.LeftButton:
                    return True
            if event.type() == QEvent.Type.KeyPress and event.key() in (
                Qt.Key.Key_Space, Qt.Key.Key_Return, Qt.Key.Key_Enter,
            ):
                if not event.isAutoRepeat():
                    watched.click()
                return True
        if watched in (
            getattr(self, "_navigation_focus_scroll", None),
            getattr(self, "_navigation_focus_viewport", None),
        ):
            # 导航项的鼠标事件会传播到视口；即使焦点未移动也要更新输入来源。
            if event.type() == QEvent.Type.FocusIn and isinstance(event, QFocusEvent):
                self._navigation_keyboard_focus = event.reason() in (
                    Qt.FocusReason.TabFocusReason, Qt.FocusReason.BacktabFocusReason,
                    Qt.FocusReason.ShortcutFocusReason,
                )
            elif event.type() == QEvent.Type.MouseButtonPress:
                self._navigation_keyboard_focus = False
            elif event.type() == QEvent.Type.KeyPress:
                self._navigation_keyboard_focus = True
        if (
            watched is getattr(self, "_content_surface", None)
            and event.type() == QEvent.Type.Resize
        ):
            self._workspace_edge.resize(self._content_surface.size())
        if (
            watched is getattr(self, "_bound_window_handle", None)
            and event.type() == QEvent.Type.ApplicationPaletteChange
            and not getattr(self, "_closing", False)
        ):
            # QApplication 先向平台窗口分发，再调用对象过滤器。Qt 6.8 在前一步
            # 会清除无边框窗口的 DWM 深色属性；云母也使用它，必须在此处重申。
            apply_dark_title_bar(self)
            self._sync_window_border()
        return super().eventFilter(watched, event)

    def _wire_installer_update(self) -> None:
        """安装版组合根连接显式下载与交接；缺省不创建下载或准备线程。"""
        if self._handoff is None:
            return
        from gui.adapters.installer_update import QtInstallerUpdate

        about = self._settings_page.about_panel
        self._installer_update = QtInstallerUpdate(self)
        self._installer_handoff = QtInstallerHandoff(self._handoff, self)
        about.set_installer_enabled(True)
        self._app_update.changed.connect(self._on_installer_release_changed)
        self._installer_update.changed.connect(about.set_installer_snapshot)
        self._installer_handoff.changed.connect(about.set_handoff_state)
        self._installer_handoff.ready.connect(self._on_installer_handoff_ready)
        about.installerDownloadRequested.connect(self._request_installer_download)
        about.installerCancelRequested.connect(self._installer_update.cancel)
        about.installerInstallRequested.connect(self._request_installer_install)
        self._installer_update.set_release(self._app_update.snapshot)
        about.set_installer_snapshot(self._installer_update.snapshot)

    def _on_installer_release_changed(self, snapshot) -> None:
        """重查立即作废旧安装意图，helper 的晚到 READY 不能触发退出。"""
        if self._closing or self._installer_update is None:
            return
        if self._installer_requested_asset is not None and (
            snapshot.status != "available"
            or snapshot.installer_asset != self._installer_requested_asset
        ):
            self._installer_requested_asset = None
            assert self._installer_handoff is not None
            self._installer_handoff.cancel()
            self._settings_page.about_panel.set_handoff_state("cancelled")
        self._installer_update.set_release(snapshot)

    def _request_installer_download(self) -> None:
        """下载准入复核当前正式发布，按钮可见性不作为信任依据。"""
        if self._closing or self._installer_update is None:
            return
        snapshot = self._app_update.snapshot
        if snapshot.status == "available" and snapshot.installer_asset is not None:
            self._settings_page.about_panel.set_handoff_state("idle")
            self._installer_update.start(snapshot.installer_asset)

    def _request_installer_install(self) -> None:
        """确认结束本实例任务后才异步准备；准备失败时尚未进入不可逆关闭。"""
        if (
            self._closing or self._installer_confirmation_pending
            or self._installer_update is None or self._installer_handoff is None
            or self._installer_handoff.is_running()
        ):
            return
        snapshot = self._installer_update.snapshot
        release = self._app_update.snapshot
        verified = snapshot.verified
        if (
            snapshot.status != "ready" or verified is None or release.status != "available"
            or release.installer_asset != verified.asset
        ):
            return
        self._installer_confirmation_pending = True
        try:
            confirmed = self._confirm_installer_exit()
        finally:
            self._installer_confirmation_pending = False
        # 确认框的嵌套事件循环可能交付重查或普通关闭，确认返回后再次核对准入。
        current = self._app_update.snapshot
        if (
            not confirmed or self._closing or current.status != "available"
            or current.installer_asset != verified.asset
            or self._installer_update.snapshot.verified is not verified
        ):
            return
        self._installer_requested_asset = verified.asset
        self._installer_handoff.start(verified)

    def _confirm_installer_exit(self) -> bool:
        """使用现有 Fluent 确认外壳，仅展示任务类型，不输出设备身份和缓存路径。"""
        names = sorted({
            _operation_label(item.kind)
            for item in self.adb_controller.operation_manager.active_snapshot()
        })
        content = tr(
            "将停止本实例的设备任务和后台采集，保存设置与结果后退出，并打开安装向导。"
            "\n若关闭或保存失败，本次不会运行安装器；安装包将保留供下次启动重试。"
        )
        if names:
            content += "\n" + tr("当前任务：{tasks}").format(tasks="、".join(names))
        return confirm_action(
            self, tr("退出并安装更新？"), content,
            accept_text=tr("退出并安装"), cancel_text=tr("继续使用"),
        )

    def _on_installer_handoff_ready(self) -> None:
        """只接受当前意图的 READY；真正执行授权由关闭结果与根入口共同控制。"""
        if self._installer_update is None or self._installer_handoff is None:
            return
        release = self._app_update.snapshot
        verified = self._installer_update.snapshot.verified
        valid = (
            not self._closing and self._handoff is not None and self._handoff.prepared
            and release.status == "available" and verified is not None
            and release.installer_asset == self._installer_requested_asset == verified.asset
        )
        if not valid:
            self._installer_handoff.cancel()
            self._settings_page.about_panel.set_handoff_state("cancelled")
            return
        self._installer_close_requested = True
        self.close()

    def closeEvent(self, event):
        sizing = getattr(self, "_navigation_width", None)
        if sizing is not None:
            sizing.end()
        transition = getattr(self, "_page_transition", None)
        if transition is not None:
            transition.cancel()
        if not getattr(self, "_startup_complete", True) and not self._startup_aborting:
            event.ignore()
            self.abort_startup()
            return
        (getattr(self, "_close_controller", None) or CloseController(self)).handle_close_event(
            event
        )
        material = getattr(self, "_mac_material", None)
        if material is not None and event.isAccepted():
            material.release()
        if getattr(self, "_startup_aborting", False) and self._close_ready:
            self._finish_startup_abort()

    def _register_application_shutdown_tasks(self):
        return (
            getattr(self, "_close_controller", None) or CloseController(self)
        )._register_application_shutdown_tasks()

    def _prepare_ui_for_shutdown(self):
        return (
            getattr(self, "_close_controller", None) or CloseController(self)
        )._prepare_ui_for_shutdown()

    def _on_application_stopped(self, results: tuple, residual: tuple) -> None:
        return (
            getattr(self, "_close_controller", None) or CloseController(self)
        )._on_application_stopped(results, residual)

    def _flush_shutdown_state(self):
        return (
            getattr(self, "_close_controller", None) or CloseController(self)
        )._flush_shutdown_state()

    def _on_application_finalized(self, result: TaskStopResult | None, residual: tuple) -> None:
        return (
            getattr(self, "_close_controller", None) or CloseController(self)
        )._on_application_finalized(result, residual)
