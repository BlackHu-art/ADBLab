"""在原窗口的 QObject 树上分阶段装配业务宿主、任务、设置和导航。"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING, cast

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QLayout, QVBoxLayout, QWidget
from qfluentwidgets import FluentIcon, FluentStyleSheet, NavigationItemPosition

from controllers.action_catalog import ACTION_SIGNALS
from gui.adapters.app_update import QtAppUpdate
from gui.i18n import tr
from gui.notifications import show_toast
from gui.pages.device_hub import DeviceHubPage
from gui.pages.fluent_pages import (
    GalleryPage,
    HomePage,
    SettingsPage,
    WorkspaceAreaPage,
    WorkspaceSectionPage,
)
from gui.pages.tasks_page import TaskCenterPage
from gui.pages.workspace_features import WorkspaceFeatureHost
from gui.run_library import RunLibraryController
from gui.session_tasks import SessionTaskRegistry
from gui.startup_stages import WindowStartupStage
from gui.styles import BaseStyles
from gui.styles.fluent import use_smooth_scroll
from gui.styles.icon_loader import DEVICE_ICON
from gui.styles.tokens import WORKSPACE_INSET
from gui.task_feedback import TaskFeedbackCoordinator
from gui.widgets.device_context_bar import DeviceContextBar
from gui.widgets.navigation_theme import NavigationThemeToggle
from gui.widgets.page_transition import PageTransition
from gui.widgets.workspace_edge import WorkspaceEdge
from gui.widgets.workspace_scroll import ScrollFormLayer, WorkspaceScrollSurface
from gui.workspace_router import navigation_entries, register_aliases
from services.devices.device_selection import selectable
from services.devices.ios_identity import is_ios_device_key
from services.run_library import RunLibrary
from services.task_history import TaskHistoryStore

if TYPE_CHECKING:
    from gui.main_frame import MainFrame


def build_workspace(frame: MainFrame) -> Iterator[int]:
    """页面先完成归属再交还事件循环，局部宿主引用由生成器保存。"""

    _build_surface(frame)
    yield from _build_hosts(frame)
    yield from _build_support_pages(frame)
    _install_navigation(frame)
    _bind_workspace(frame)


def _build_surface(frame: MainFrame) -> None:
    frame._central_widget = frame.stackedWidget
    frame.run_library = RunLibraryController(RunLibrary.for_user(), frame)
    frame.run_library.error.connect(frame._on_run_library_error)

    frame._global_device_bar = DeviceContextBar(frame)
    frame._global_device_bar.selector_transition_changed.connect(
        frame._on_selector_transition_changed,
    )
    frame.widgetLayout.removeWidget(frame.stackedWidget)
    # 设备栏与页面共用一个材质面，避免两次半透明合成或接缝处出现色带。
    frame._content_surface = QWidget(frame)
    frame._content_surface.setObjectName("workspaceSurface")
    frame._content_surface.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
    FluentStyleSheet.FLUENT_WINDOW.apply(frame._content_surface)
    frame._content_layout = QVBoxLayout(frame._content_surface)
    frame._content_layout.setContentsMargins(0, 0, 0, 0)
    frame._content_layout.setSpacing(0)
    frame._content_layout.addWidget(frame._global_device_bar)
    # 滚动区铺满材质面；阅读留白由滚动内容承担，避免覆盖滚动条随正文内缩。
    frame.stackedWidget.hBoxLayout.setContentsMargins(0, 0, 0, 0)
    frame._content_layout.addWidget(frame.stackedWidget, 1)
    frame.widgetLayout.addWidget(frame._content_surface, 1)
    # 页面几何由布局独占；视觉过渡只作用于透明内容，不移动或淡出共享材质。
    frame.stackedWidget.setAnimationEnabled(False)
    frame._page_transition = PageTransition(frame._content_surface, frame.stackedWidget)
    frame._workspace_edge = WorkspaceEdge(
        frame._content_surface, frame._CONTENT_CORNER_RADIUS,
        cast(Callable[[], QColor], frame.getBackgroundColor),
    )
    frame._content_surface.installEventFilter(frame)
    frame._sync_material_surface_styles()
    frame._device_hub = DeviceHubPage(frame)
    frame._device_hub.details_transition_changed.connect(
        frame._on_device_details_transition_changed,
    )
    frame._device_hub.details_geometry_changed.connect(frame._sync_device_reveal_geometry)
    # 旧设备视图作为兼容状态源保留在协调器下；不拆走仍被响应式绑定引用的控件。
    frame.left_panel.device_widget.setParent(frame.left_panel)
    frame.left_panel.device_widget.hide()


def _build_hosts(frame: MainFrame) -> Iterator[int]:
    from gui.features.app_manager import AppManagerPage
    from gui.features.file_explorer import FileExplorerPage
    from gui.features.logcat import LiveLogcatPage
    from gui.features.media import ScreenshotPage
    from gui.features.performance import PerformancePage

    def build_overview(
        index: int,
        route: str,
    ) -> WorkspaceSectionPage:
        scroll, content = frame.left_panel.take_overview_content(index)
        if content is None:
            content = QWidget()
        return WorkspaceSectionPage(
            f"{route}OverviewPage",
            content,
            scroll_area=scroll,
            parent=frame,
        )

    apps_overview = build_overview(0, "apps")
    yield WindowStartupStage.APPS_OVERVIEW
    system_overview = build_overview(1, "system")
    yield WindowStartupStage.SYSTEM_OVERVIEW
    # 镜像表单和设备卡共用一个滚动视口，响应式协调器继续观察这一个实际视口。
    device_scroll, mirror_controls = frame.left_panel.take_overview_content(2)
    if mirror_controls is None:
        raise RuntimeError("device mirroring controls were not initialized")
    device_scroll.setObjectName("deviceScrollArea")
    frame._device_scroll_area = device_scroll
    device_scroll.verticalScrollBar().rangeChanged.connect(frame._on_device_scroll_range_changed)
    devices_overview = WorkspaceSectionPage(
        "devicesOverviewPage", frame._device_hub, scroll_area=device_scroll, parent=frame,
    )
    WorkspaceScrollSurface(device_scroll, fade=frame._page_transition.effect, top=1)
    yield WindowStartupStage.REMOTE_OVERVIEW

    apps_panel = frame.left_panel.app_panel
    system_panel = frame.left_panel.system_panel
    remote_panel = frame.left_panel.remote_panel
    if apps_panel is None or system_panel is None or remote_panel is None:
        raise RuntimeError("workspace overview panel was not initialized")
    frame._device_hub.set_mirror_controls(mirror_controls, remote_panel.settings_toggle)
    remote_panel.bind_mirror_shortcuts(frame._device_hub)
    remote_panel.settings_reveal.animation.stateChanged.connect(
        frame._on_mirror_settings_transition_changed
    )
    remote_panel.settings_reveal.geometry_changed.connect(frame._sync_device_reveal_geometry)
    for panel in (apps_panel, system_panel):
        panel.panel_header.hide()
        panel.category_stack.set_navigation_visible(False)

    devices_host = WorkspaceFeatureHost(
        "devices",
        tr("设备列表"),
        devices_overview,
        frame,
    )
    devices_host.configure_overview_category(
        "overview",
        icon=DEVICE_ICON,
    )
    devices_host.register_feature(
        "files",
        tr("文件管理"),
        FluentIcon.FOLDER,
        lambda key: FileExplorerPage(
            device_ip=key.device_id, task_supervisor=frame.task_supervisor,
        ),
        close_label=tr("关闭文件管理"),
    )
    register_aliases(devices_host)
    yield WindowStartupStage.DEVICES_HOST

    apps_host = WorkspaceFeatureHost(
        "apps",
        tr("应用与诊断"),
        apps_overview,
        frame,
    )
    apps_host.configure_overview_category(
        "overview",
        icon=FluentIcon.CODE,
        activate=lambda _device_id: apps_panel.category_stack.set_current("daily"),
    )
    apps_host.register_feature(
        "manager",
        tr("应用管理"),
        FluentIcon.APPLICATION,
        lambda key: AppManagerPage(device_ip=key.device_id),
        close_label=tr("关闭应用管理"),
    )
    register_aliases(apps_host)

    def create_screenshot_page(_key):
        page = ScreenshotPage()
        page.set_device_tools(
            apps_panel.text_screen_tools, apps_panel.text_screen_tools_parking,
        )
        page.back_requested.connect(apps_host.show_overview)
        return page

    apps_host.register_feature(
        "media",
        tr("截图与屏幕"),
        FluentIcon.CAMERA,
        create_screenshot_page,
        requires_device=False,
        defer_payload_while_disposing=True,
        show_close_action=False,
    )
    yield WindowStartupStage.APPS_HOST

    system_host = WorkspaceFeatureHost(
        "system",
        tr("系统工具"),
        system_overview,
        frame,
    )
    system_host.configure_overview_category(
        "overview",
        icon=FluentIcon.COMMAND_PROMPT,
        activate=lambda _device_id: system_panel.category_stack.set_current(
            "commands"
        ),
    )
    register_aliases(system_host)

    def report_available(device: str, udid: str | None) -> bool:
        """只接受当前日志会话的已确认在线设备，不能沿用其他分区的选择。"""
        context = system_host.device_context("logcat")
        if device not in context.selected_devices or not selectable(context, device):
            return False
        if not is_ios_device_key(device):
            return udid is None
        record = frame._ios_records.get(device, {})
        return bool(udid and record.get("trust") == "trusted" and record.get("udid") == udid)

    report_signals = {
        "bugreport": "capture_bugreport_requested",
        "anr": "pull_anr_file_requested",
        "history": "retrieve_logs_requested",
        "cleanup": "cleanup_logs_requested",
    }

    def dispatch_report(kind: str, device: str) -> None:
        """转发到原报告信号，保留任务归属和产物反馈，目标始终为当前单台 Android。"""
        if not report_available(device, None):
            return
        signal = report_signals[kind]
        spec = ACTION_SIGNALS[signal]
        if frame._action_feedback.pending_request(spec) is not None:
            show_toast(frame, tr(spec.title), tr("正在执行，可在任务中心查看进度。"))
            return
        getattr(frame.left_panel.signals, signal).emit([device])

    def create_logcat_page(key):
        page = LiveLogcatPage(
            report_dispatch=dispatch_report,
            report_available=report_available,
            device_ip=key.device_id,
            ios_udid=(frame._ios_records[key.device_id]["udid"]
                      if is_ios_device_key(key.device_id) else None),
            task_supervisor=frame.task_supervisor,
            log_service=frame.log_service,
        )
        page.reports.open_artifact = frame.run_library.open_artifact
        if page.ios_udid is None:
            page.reports.report_kinds = {
                ACTION_SIGNALS[name].key: kind for kind, name in report_signals.items()
            }
            frame.adb_controller.signals.action_result_changed.connect(page.reports.present)
        frame._settings_page.logcatMaxLinesChanged.connect(page.set_logcat_max_lines)
        return page

    system_host.register_feature(
        "logcat",
        tr("实时日志"),
        FluentIcon.SCROLL,
        create_logcat_page,
        close_label=tr("关闭日志会话"),
    )

    def performance_layout(page: QWidget) -> QLayout | None:
        # 系统工具的其他页面仍由原滚动容器决定大小和底色。
        return page._config_group.layout() if isinstance(page, PerformancePage) else None

    WorkspaceScrollSurface(
        system_host.content_scroll, fade=frame._page_transition.effect,
        page_layout=performance_layout,
    )

    def create_performance_page(key):
        try:
            package_name = frame.left_panel.current_package_text()
        except RuntimeError:
            package_name = ""
        page = PerformancePage(
            device_ip=key.device_id,
            package_name=package_name,
        )
        page.setProperty(
            "run_device_label", frame._global_device_bar.device_label(key.device_id),
        )
        page.set_run_library(frame.run_library)
        # 只覆盖静态计划与结果工具栏。运行进度、日志和曲线仍通过原控件实时绘制。
        for section in (page._configuration_group, page._results_group.headerView):
            ScrollFormLayer(system_host.content_scroll, section, fade=frame._page_transition.effect)
        return page

    system_host.register_feature(
        "performance",
        tr("性能采集"),
        FluentIcon.SPEED_HIGH,
        create_performance_page,
        show_close_action=False,
    )

    frame._workspace_feature_hosts = {
        "devices": devices_host,
        "apps": apps_host,
        "system": system_host,
    }
    for host in frame._workspace_feature_hosts.values():
        host.feature_selector.set_navigation_visible(False)
        host.set_external_device_controls(True)
        host.controls_changed.connect(frame._sync_global_session_controls)
        host.route_requested.connect(frame._on_nav_requested)
        host.choose_device_requested.connect(
            frame._global_device_bar.open_picker
        )

    bar = frame._global_device_bar
    bar.selection_requested.connect(frame._select_operation_devices)
    bar.connect_requested.connect(frame.left_panel.signals.connect_requested)
    frame._device_hub.disconnect_requested.connect(
        lambda: frame.left_panel.signals.disconnect_requested.emit(
            frame.left_panel.selected_devices
        )
    )
    bar.session_requested.connect(frame._choose_global_session)
    bar.close_session_requested.connect(frame._close_global_session)
    remote_panel.device_selection_requested.connect(frame._show_remote_device_selector)
    frame._device_hub.mirror_operation_requested.connect(remote_panel.request_device_operation)
    frame._device_hub.ios_selection_requested.connect(frame._select_ios_overview_devices)
    remote_panel.device_operations_changed.connect(frame._sync_mirror_operations)
    frame._device_hub.choose_requested.connect(bar.open_picker)
    frame._device_hub.connect_button.pressed.connect(
        frame._prepare_global_connection, Qt.ConnectionType.QueuedConnection,
    )
    frame._device_hub.connect_requested.connect(frame._show_global_connection)
    frame._device_hub.refresh_requested.connect(frame._request_device_refresh)
    frame._device_hub.selection_requested.connect(frame._select_operation_devices)
    frame._device_hub.device_action_requested.connect(frame._open_device_tool)

    frame._devices_page = WorkspaceAreaPage(
        "devicesPage",
        "devices",
        tr("设备列表"),
        tr("双击设备行选择或取消操作目标，右侧按钮打开该设备工具"),
        devices_host,
        feature_host=devices_host,
        parent=frame,
    )
    frame._apps_page = WorkspaceAreaPage(
        "appsPage",
        "apps",
        tr("应用与诊断"),
        tr("应用包操作、Monkey 测试与诊断报告"),
        apps_host,
        feature_host=apps_host,
        parent=frame,
    )
    frame._system_page = WorkspaceAreaPage(
        "systemPage",
        "system",
        tr("系统工具"),
        tr("系统命令、设备配置、网络与模拟器操作"),
        system_host,
        feature_host=system_host,
        parent=frame,
    )
    for host in (devices_host, apps_host, system_host):
        host_layout = host.layout()
        assert host_layout is not None
        # 正文页自带顶部留白；宿主不再叠加，设备栏下方保持同一阅读起点。
        host_layout.setContentsMargins(0, 0, 0, 0)
        for state in (host.no_device_page, host.closing_page):
            state_layout = state.layout()
            assert state_layout is not None
            # 等待和关闭状态的卡片也属于正文，不能随滚动外壳贴到窗口边缘。
            state_layout.setContentsMargins(WORKSPACE_INSET, 0, WORKSPACE_INSET, 24)
        sessions_layout = host.performance_sessions.layout()
        assert sessions_layout is not None
        # 固定会话控件不属于下方滚动内容，单独与正文阅读边界对齐。
        sessions_layout.setContentsMargins(WORKSPACE_INSET, 0, WORKSPACE_INSET, 0)
        host.manage_devices_requested.connect(lambda: frame._on_nav_requested("devices"))
    frame._workspace_pages = {
        "devices": frame._devices_page,
        "apps": frame._apps_page,
        "system": frame._system_page,
    }
    yield WindowStartupStage.WORKSPACE


def _build_support_pages(frame: MainFrame) -> Iterator[int]:
    frame._task_history = TaskHistoryStore()
    frame._task_page = TaskCenterPage(
        frame.adb_controller.operation_manager,
        history_store=frame._task_history,
        stop_hook=frame._stop_operation_from_task_center,
        run_library=frame.run_library,
        parent=frame,
    )
    assert frame._task_page.run_results is not None
    frame._task_page.run_results.reuse_requested.connect(frame._reuse_test_run)
    yield WindowStartupStage.TASK_CENTER

    frame._tasks_page = GalleryPage(
        "tasksPage",
        tr("任务中心"),
        tr("查看任务进度、测试归档与本次操作结果"),
        frame._task_page,
        scroll=False,
        parent=frame,
    )
    frame._session_task_registry = SessionTaskRegistry(
        frame._session_task_owners, frame._session_task_labels,
    )
    frame._task_feedback = TaskFeedbackCoordinator(
        frame._task_page,
        frame._content_surface,
        session_registry=frame._session_task_registry,
        navigation_parent=frame.navigationInterface,
        show_task_center=lambda: frame._on_nav_requested("tasks"),
        open_source=lambda section: frame._action_feedback.open_section(section),
        open_session_source=frame._open_session_task_source,
        is_task_center=lambda: frame.stackedWidget.currentWidget() is frame._tasks_page,
        parent=frame,
    )
    yield WindowStartupStage.TASKS_PAGE

    frame._settings_page = SettingsPage(frame, frame, defer_startup_detection=True)
    frame._app_update = QtAppUpdate(frame)
    frame._settings_page.about_panel.updateRequested.connect(frame._app_update.check)
    frame._app_update.changed.connect(frame._settings_page.about_panel.set_update_snapshot)
    frame._wire_installer_update()
    yield WindowStartupStage.SETTINGS_PAGE

    frame._home_page = HomePage(frame, frame)
    frame._settings_page.banner.set_builtin_banner_layout(frame._home_page.banner.layout())
    frame._settings_page.bannerImageChanged.connect(frame._home_page.banner.set_custom_image)
    frame._home_page.banner.set_custom_image(frame._settings_page.banner.custom_image)
    frame._sync_material_surface_styles()
    yield WindowStartupStage.HOME_PAGE


def _install_navigation(frame: MainFrame) -> None:
    # 导航亚克力会在云母上再做一层实时模糊，拖动和滚动时容易掉帧。
    frame.navigationInterface.setAcrylicEnabled(False)
    frame.addSubInterface(frame._home_page, FluentIcon.HOME, tr("首页"))
    frame.navigationInterface.addSeparator(NavigationItemPosition.SCROLL)
    frame._workspace_navigation_page_keys = {}
    frame._workspace_navigation_keys = {}
    workspace_navigation = navigation_entries()
    for section, page in frame._workspace_pages.items():
        # 物理宿主继续保有会话，左栏直接选择语义功能；不重复创建页面或业务资源。
        page.setProperty("isStackedTransparent", False)
        frame.stackedWidget.addWidget(page)
        frame._workspace_navigation_page_keys[section] = page.objectName()
    for section, feature, route_key, icon, label, subtitle in workspace_navigation:
        frame.navigationInterface.addItem(
            routeKey=route_key, icon=icon, text=label,
            onClick=lambda _clicked=False, s=section, f=feature: (
                frame._open_workspace_feature(s, f)
            ),
            position=NavigationItemPosition.SCROLL, tooltip=label,
        )
        frame._workspace_navigation_keys[(section, feature)] = route_key
        frame._workspace_pages[section].set_route_presentation(feature, label, subtitle)
    frame.navigationInterface.addSeparator(NavigationItemPosition.SCROLL)
    frame._tasks_page.setProperty("isStackedTransparent", False)
    frame.stackedWidget.addWidget(frame._tasks_page)
    frame.navigationInterface.addWidget(
        routeKey=frame._tasks_page.objectName(),
        widget=frame._task_feedback.navigation_button,
        onClick=lambda: frame._on_nav_requested("tasks"),
        position=NavigationItemPosition.SCROLL,
        tooltip=tr("任务中心"),
    )
    frame._theme_navigation_widget = NavigationThemeToggle(frame.navigationInterface)
    frame.navigationInterface.addWidget(
        routeKey="themeToggle",
        widget=frame._theme_navigation_widget,
        onClick=frame._toggle_theme,
        position=NavigationItemPosition.BOTTOM,
        tooltip=frame._theme_navigation_widget.toolTip(),
    )
    frame.addSubInterface(
        frame._settings_page,
        FluentIcon.SETTING,
        tr("设置"),
        NavigationItemPosition.BOTTOM,
    )
    frame._navigation_labels = {
        frame._home_page.objectName(): tr("首页"),
        frame._tasks_page.objectName(): tr("任务中心"),
        frame._settings_page.objectName(): tr("设置"),
    }
    frame._navigation_labels.update({
        route_key: label for _s, _f, route_key, _icon, label, _subtitle in workspace_navigation
    })
    frame._sync_navigation_typography()
    panel = frame.navigationInterface.panel
    frame._navigation_focus_scroll = use_smooth_scroll(panel.scrollArea)
    frame._navigation_focus_viewport = panel.scrollArea.viewport()
    frame._navigation_keyboard_focus = False
    panel.scrollArea.installEventFilter(frame)
    panel.scrollArea.viewport().installEventFilter(frame)
    try:
        panel.menuButton.clicked.disconnect(panel.toggle)
    except (RuntimeError, TypeError):
        pass
    panel.menuButton.clicked.connect(frame._toggle_navigation_panel)
    try:
        panel.returnButton.clicked.disconnect(panel.history.pop)
    except (RuntimeError, TypeError):
        pass
    try:
        panel.history.emptyChanged.disconnect(panel.returnButton.setDisabled)
    except (RuntimeError, TypeError):
        pass
    panel.returnButton.clicked.connect(frame._toggle_sidebar_visibility)
    panel.expandAni.stateChanged.connect(frame._on_navigation_transition_state_changed)
    panel.expandAni.finished.connect(frame._on_navigation_animation_finished)
    frame.navigationInterface.setUpdateIndicatorPosOnCollapseFinished(True)
    frame.navigationInterface.displayModeChanged.connect(
        frame._on_navigation_display_mode_changed
    )
    frame._sync_navigation_accessibility()


def _bind_workspace(frame: MainFrame) -> None:
    frame._connect_all_signals()
    for page in frame._workspace_pages.values():
        page.routeChanged.connect(frame._on_workspace_route_changed)
        page.routeChanged.connect(frame._sync_global_session_controls)
    frame._visible_workspace_section = None
    frame.stackedWidget.currentChanged.connect(frame._on_stacked_page_changed)
    frame.stackedWidget.currentChanged.connect(frame._task_feedback.dismiss)
    current = frame.stackedWidget.currentWidget()
    if current is not None:
        frame._current_navigation_location = frame._navigation_location_for_page(
            current
        )
    frame.left_panel.device_discovery_state_changed.connect(frame._sync_device_context)
    frame.left_panel.responsive_layout_settled.connect(
        frame._on_side_panel_responsive_layout_settled
    )
    BaseStyles.theme_changed.connect(frame._on_theme_changed)
    BaseStyles.accent_color_changed.connect(frame._on_accent_color_changed)
    BaseStyles.ui_font_changed.connect(frame._on_ui_font_changed)
    frame._bind_system_theme_changes()
    frame._sync_plain_container_palettes()
    frame._sync_device_context()
