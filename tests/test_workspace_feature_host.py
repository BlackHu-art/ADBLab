"""验证工作台二级页面和设备会话生命周期。"""

from __future__ import annotations

from unittest.mock import Mock

import pytest
from PySide6.QtCore import QAbstractAnimation, QCoreApplication, QEvent, QObject, QSize, Qt, Signal
from PySide6.QtWidgets import QLabel, QVBoxLayout, QWidget
from qfluentwidgets import ComboBox, FluentIcon
from shiboken6 import isValid

from gui.features import FeatureSessionKey, FeatureSessionRegistry
from gui.pages.fluent_pages import WorkspaceAreaPage, WorkspaceSectionPage
from gui.pages.workspace_features import WorkspaceFeatureHost, WorkspaceRoute
from gui.styles import BaseStyles
from tests.test_main_window_layout import _FakeScreen, _FakeScreenAdapter, build_main_frame
from tests.ui_geometry_helpers import wait_for_stable_geometry, wait_until


class _TopLevelShowWatcher(QObject):
    """记录瞬时顶层显示；只检查最终父子关系会漏掉构造期闪窗。"""

    def __init__(self, parent):
        super().__init__(parent)
        self.allowed_window = None
        self.phase = "构造"
        self.events = []

    def eventFilter(self, obj, event):
        if (event.type() == QEvent.Type.Show and isinstance(obj, QWidget)
                and obj.isWindow() and obj is not self.allowed_window):
            text = getattr(obj, "text", None)
            self.events.append((
                self.phase, type(obj).__name__, text() if callable(text) else obj.objectName(),
            ))
        return False


@pytest.mark.parametrize("theme", ["Light", "Dark"])
def test_logcat_construction_never_shows_detached_controls(qt_application, theme):
    from gui.dialogs.live_logcat import LiveLogcatPage

    BaseStyles.switch_theme(theme)
    watcher = _TopLevelShowWatcher(qt_application)
    qt_application.installEventFilter(watcher)
    page = None
    try:
        page = LiveLogcatPage(device_ip="demo-a")
        page.prepare_for_workspace()
        qt_application.processEvents()
        assert not watcher.events, watcher.events
    finally:
        if page is not None:
            page.request_dispose("test")
            page.deleteLater()
        qt_application.removeEventFilter(watcher)
        watcher.deleteLater()


@pytest.mark.parametrize("theme", ["Light", "Dark"])
def test_all_pages_device_selection_and_reopen_without_transient_windows(
    qt_application, monkeypatch, theme,
):
    # 保留真实页面、选择信号与释放流程，只隔离设备 I/O 和后台发现。
    monkeypatch.setattr("models.device_store.DeviceStore.get_basic_devices_info", lambda: [])
    monkeypatch.setattr("models.device_store.DeviceStore.get_full_devices_info", lambda _: [])
    monkeypatch.setattr("gui.dialogs.app_manager.AppManagerPage._load_apps", Mock())
    monkeypatch.setattr("gui.dialogs.file_explorer.FileExplorerPage._refresh", Mock())
    monkeypatch.setattr("gui.widgets.adb_client_card.AdbClientSettingCard.start_detection", Mock())
    BaseStyles.switch_theme(theme)
    watcher = _TopLevelShowWatcher(qt_application)
    qt_application.installEventFilter(watcher)
    frame = None
    try:
        frame = build_main_frame(
            screen_adapter=_FakeScreenAdapter(_FakeScreen("probe", QSize(1600, 1100))),
        )
        watcher.allowed_window = frame
        frame.show()
        qt_application.processEvents()
        assert BaseStyles.current_theme() == theme
        frame._on_devices_updated(["demo-a", "demo-b"])
        routes = list(frame._workspace_navigation_keys)
        assert routes == [
            ("devices", "overview"), ("devices", "files"),
            ("apps", "manager"), ("apps", "overview"), ("apps", "media"),
            ("system", "overview"), ("system", "logcat"), ("system", "performance"),
        ]

        def select_device(device):
            bar = frame._global_device_bar
            if bar.isVisible():
                bar.open_picker()
                wait_until(qt_application, lambda: not bar._selector_transition_active)
                picker = bar._picker
                # 多选页面也明确切换到唯一目标，避免只增加勾选而未切换设备。
                for other, row in tuple(picker._rows.items()):
                    if other != device and row.check_box.isChecked():
                        row.check_box.click()
                if not picker._rows[device].check_box.isChecked():
                    picker._rows[device].check_box.click()
                bar.collapse_selector()
                wait_until(qt_application, lambda: not bar._selector_transition_active)
            else:
                # 设备概览沿用其卡片选择源，不为无选择器页面新增选择入口。
                frame.left_panel.set_selected_devices([device])
            qt_application.processEvents()
            assert frame.left_panel.selected_devices == [device]

        for section, feature in routes:
            watcher.phase = f"{section}/{feature}:首次进入"
            frame.left_panel.set_selected_devices([])
            assert frame._open_workspace_feature(section, feature)
            qt_application.processEvents()
            host = frame._workspace_feature_hosts[section]
            watcher.phase = f"{section}/{feature}:首次选择 A"
            select_device("demo-a")
            first_key = host.registry.current_key
            first = host.stack.currentWidget()
            assert not first.isWindow()
            assert frame.isAncestorOf(first)
            watcher.phase = f"{section}/{feature}:切换 B"
            select_device("demo-b")
            second_key = host.registry.current_key
            second = host.stack.currentWidget()
            per_device_session = feature in {"files", "manager", "logcat", "performance"}
            if per_device_session:
                assert first_key.device_id == "demo-a"
                assert second_key.device_id == "demo-b"
                assert second is not first
                assert second.parentWidget() is host.stack
            else:
                assert second is first
            watcher.phase = f"{section}/{feature}:切回 A"
            select_device("demo-a")
            assert host.stack.currentWidget() is first
            assert host.registry.current_key == first_key

            watcher.phase = f"{section}/{feature}:关闭后重开"
            if first_key is not None:
                tools = first._device_tools if feature == "media" else None
                if feature == "media":
                    assert tools is not None
                parking = first._device_tools_parking if tools is not None else None
                if feature in {"performance", "media"}:
                    # 非设备会话关闭入口的页面仍需验证宿主释放后的重建。
                    assert not host.close_session_button.isEnabled()
                    host.close_current_session()
                    assert host.registry.get(first_key) is first
                    host.registry.request_dispose(first_key, "test")
                else:
                    assert host.close_session_button.isEnabled()
                    frame._close_global_session()
                wait_until(qt_application, lambda: host.registry.get(first_key) is None)
                if tools is not None:
                    assert tools.parentWidget() is parking
                QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
                assert not isValid(first)
                if feature in {"files", "manager", "logcat"}:
                    assert host.current_feature == feature
                    assert host.stack.currentWidget() is host.no_device_page
                    select_device("demo-a")
                else:
                    assert frame._open_workspace_feature(section, feature)
                qt_application.processEvents()
                reopened = host.stack.currentWidget()
                reopened_key = host.registry.current_key
                assert reopened is not first
                assert reopened_key == FeatureSessionKey(
                    first_key.feature, first_key.device_id, first_key.generation + 1,
                )
                assert reopened.parentWidget() is host.stack
                assert not reopened.isWindow()
                if per_device_session:
                    assert host.registry.get(second_key) is second
                if tools is not None:
                    assert reopened._device_tools is tools
                    assert reopened.isAncestorOf(tools)
            else:
                frame._on_nav_requested("home")
                assert frame._open_workspace_feature(section, feature)
                qt_application.processEvents()
                assert host.stack.currentWidget() is first

        for name in ("home", "tasks", "settings"):
            for repeat in range(2):
                watcher.phase = f"{name}:进入 {repeat + 1}"
                frame._on_nav_requested(name)
                qt_application.processEvents()
                assert frame.stackedWidget.currentWidget() is getattr(frame, f"_{name}_page")
                assert not frame._global_device_bar.isVisible()
                frame._open_workspace_feature("devices", "overview")
                qt_application.processEvents()
        assert not watcher.events, watcher.events
    finally:
        if frame is not None:
            for host in frame._workspace_feature_hosts.values():
                host.shutdown()
                wait_until(qt_application, lambda: not host.registry.keys())
            frame._unbind_window_screen()
            frame._close_ready = True
            frame.close()
        qt_application.removeEventFilter(watcher)
        watcher.deleteLater()


class _LifecyclePage(QWidget):
    dispose_ready = Signal(object)

    def __init__(self, key: FeatureSessionKey) -> None:
        super().__init__()
        self.key = key
        self.activations = []
        self.deactivations = []
        self.dispose_reasons = []
        self.dispose_immediately = True

    def activate(self, payload=None) -> None:
        self.activations.append(payload)

    def deactivate(self, reason: str) -> None:
        self.deactivations.append(reason)

    def request_dispose(self, reason: str) -> bool:
        self.dispose_reasons.append(reason)
        return self.dispose_immediately

    def register_shutdown_tasks(self, supervisor, *, owner_id: str, task_prefix: str):
        supervisor(owner_id, task_prefix, self.key)
        return (f"{task_prefix}-worker",)


class _TallLifecyclePage(_LifecyclePage):
    def minimumSizeHint(self) -> QSize:
        return QSize(700, 500)


def test_host_projects_selection_before_connection_and_activation(qt_application):
    events = []

    class GuardedPage(_LifecyclePage):
        def set_device_selected(self, selected):
            events.append((self.key.device_id, "selected", selected))

        def set_device_connected(self, connected):
            events.append((self.key.device_id, "connected", connected))

        def activate(self, payload=None):
            events.append((self.key.device_id, "activate", payload))

    host = WorkspaceFeatureHost("system", "系统工具", QWidget())
    host.register_feature("logcat", "实时日志", FluentIcon.SCROLL, GuardedPage)
    host.set_device_context(["device-a"], ["device-a", "device-b"])
    host.open_feature("logcat", preferred_device="device-a")
    assert events[-3:] == [
        ("device-a", "selected", True), ("device-a", "connected", True),
        ("device-a", "activate", None),
    ]
    host.open_feature("logcat", preferred_device="device-b")
    assert events[-3:] == [
        ("device-b", "selected", False), ("device-b", "connected", True),
        ("device-b", "activate", None),
    ]
    events.clear()
    host.set_device_context([], ["device-a", "device-b"])
    assert events == [
        ("device-a", "selected", False), ("device-a", "connected", True),
        ("device-b", "selected", False), ("device-b", "connected", True),
    ]
    assert "未选" in host.session_badge.text()


class _AdaptiveLifecyclePage(_LifecyclePage):
    def __init__(self, key: FeatureSessionKey) -> None:
        super().__init__(key)
        self.required_size = QSize(300, 200)

    def workspace_content_minimum_size(self) -> QSize:
        return QSize(self.required_size)


def test_feature_session_key_normalizes_and_rejects_invalid_values():
    assert FeatureSessionKey(" files ", " device-1 ") == FeatureSessionKey(
        "files",
        "device-1",
    )
    with pytest.raises(ValueError):
        FeatureSessionKey(" ")
    with pytest.raises(ValueError):
        FeatureSessionKey("files", generation=-1)


def test_registry_reuses_stable_session_and_deactivates_previous(qt_application):
    registry = FeatureSessionRegistry()
    created = []

    def factory(key):
        page = _LifecyclePage(key)
        created.append(page)
        return page

    first_key = FeatureSessionKey("files", "device-1")
    second_key = FeatureSessionKey("files", "device-2")
    first, first_created = registry.get_or_create(first_key, factory)
    again, again_created = registry.get_or_create(first_key, factory)
    second, _ = registry.get_or_create(second_key, factory)

    assert first_created is True
    assert again_created is False
    assert again is first
    registry.activate(first_key, {"path": "/sdcard"})
    registry.activate(second_key)

    assert first.activations == [{"path": "/sdcard"}]
    assert first.deactivations == ["navigation"]
    assert second.activations == [None]
    assert len(created) == 2


def test_registry_forwards_shutdown_registration_and_disposal(qt_application):
    registry = FeatureSessionRegistry()
    key = FeatureSessionKey("logcat", "device-1")
    page, _ = registry.get_or_create(key, _LifecyclePage)
    supervisor = Mock()

    task_ids = registry.register_shutdown_tasks(
        supervisor,
        owner_id="application",
        task_prefix="feature",
    )
    assert task_ids == ("feature-logcat-0-worker",)
    supervisor.assert_called_once_with("application", "feature-logcat-0", key)

    page.dispose_immediately = False
    assert registry.request_dispose(key, "user") is False
    assert registry.is_disposing(key) is True
    assert registry.get(key) is page
    with pytest.raises(RuntimeError, match="disposing"):
        registry.get_or_create(key, _LifecyclePage)
    page.dispose_ready.emit(key.generation)
    assert registry.get(key) is None


def test_workspace_host_uses_inline_lazy_device_sessions(qt_application):
    overview = QWidget()
    host = WorkspaceFeatureHost("system", "系统工具", overview)
    created = []

    def factory(key):
        page = _LifecyclePage(key)
        created.append(page)
        return page

    host.register_feature("logcat", "实时日志", FluentIcon.SCROLL, factory)
    host.set_device_context([], ["device-1", "device-2"])
    assert host.open_feature("logcat") is True
    assert host.stack.currentWidget() is host.no_device_page
    assert created == []
    assert host.close_session_button.isHidden()
    assert host.session_badge.text() == "等待选择设备"
    assert host.device_combo.count() == 3
    assert host.device_combo.currentData() == ""

    host.set_device_context(["device-1", "device-2"], ["device-1", "device-2"])
    assert host.open_feature("logcat", preferred_device="device-1") is True
    first = host.stack.currentWidget()
    assert isinstance(first, _LifecyclePage)
    assert first.isWindow() is False
    assert first.key.device_id == "device-1"

    assert host.open_feature("logcat", preferred_device="device-2") is True
    second = host.stack.currentWidget()
    assert isinstance(second, _LifecyclePage)
    assert second is not first
    assert first.deactivations == ["navigation"]

    host.open_feature("logcat", preferred_device="device-1", payload="again")
    assert host.stack.currentWidget() is first
    assert first.activations[-1] == "again"
    assert len(created) == 2


def test_host_exposes_function_navigation_separate_from_device_selection(
    qt_application,
):
    overview = QWidget()
    remote_page = QWidget()
    activated = []
    routes = []
    host = WorkspaceFeatureHost("devices", "连接与选择", overview)
    host.register_overview_category(
        "remote",
        "屏幕镜像",
        FluentIcon.PROJECTOR,
        page=remote_page,
        requires_device=True,
        activate=lambda device_id: activated.append(device_id),
    )
    host.route_changed.connect(routes.append)
    host.set_device_context(
        ["device-1", "device-2"],
        ["device-1", "device-2"],
    )

    assert [
        (item.feature, item.label)
        for item in host.navigation_items()
    ] == [
        ("overview", "连接与选择"),
        ("remote", "屏幕镜像"),
    ]
    assert host.findChildren(ComboBox) == [host.feature_combo, host.device_combo]
    assert host.feature_combo.count() == 2
    assert host.open_route(WorkspaceRoute("devices", "remote")) is True
    assert host.feature_combo.currentData() == "remote"
    assert host.feature_pivot.currentRouteKey() == "devices:feature:remote"
    assert host.stack.currentWidget() is host.no_device_page
    assert activated == []

    host.device_combo.setCurrentIndex(2)
    assert host.stack.currentWidget() is remote_page
    assert activated == ["device-2"]
    assert routes[-1] == WorkspaceRoute("devices", "remote", "device-2")

    assert host.show_overview() is True
    assert host.stack.currentWidget() is overview
    assert host.session_badge.text() == "操作目标：2 台"


def test_overview_category_switch_resets_inner_scroll_position(qt_application):
    content = QWidget()
    overview = WorkspaceSectionPage("appsOverview", content)
    host = WorkspaceFeatureHost("apps", "日常操作", overview)
    host.register_overview_category(
        "packages",
        "应用包",
        FluentIcon.APPLICATION,
    )
    scrollbar = overview.body.verticalScrollBar()
    scrollbar.setRange(0, 500)
    scrollbar.setValue(180)

    assert host.show_overview("packages") is True
    assert scrollbar.value() == 0


def test_small_workspace_state_messages_wrap_without_clipping(qt_application):
    """无设备和关闭屏障在低高度宿主中仍完整显示两行说明。"""

    host = WorkspaceFeatureHost("apps", "快捷操作", QWidget())
    for page, button in (
        (host.no_device_page, host.no_device_page.choose_button),
        (host.closing_page, host.closing_page.back_button),
    ):
        # 以真实可见窗口验证短页；隐藏宿主中的子页不会提交嵌套布局几何。
        page.setParent(None)
        page.resize(623, 149)
        page.show()
        qt_application.processEvents()

        label = page.message_label
        required_height = label.heightForWidth(label.width())
        assert required_height > 0
        assert label.height() >= required_height
        assert button.isVisibleTo(page)
        assert button.focusPolicy() != Qt.FocusPolicy.NoFocus
        page.hide()


@pytest.mark.parametrize("state_name,button_name", [
    ("no_device_page", "choose_button"), ("closing_page", "back_button"),
])
@pytest.mark.parametrize("language", ["zh_CN", "en_US"])
def test_workspace_state_pages_follow_font_round_trip_and_keep_actions_reachable(
    qt_application, monkeypatch, state_name, button_name, language,
):
    """现有等待页随字号变化，短窗口中的说明与主动作由宿主保持可达。"""
    from types import SimpleNamespace

    from core.settings_manager import DEFAULTS, AppSettings
    from gui.i18n import install_translators, tr
    from gui.styles import BaseStyles
    from tests.ui_geometry_helpers import assert_scroll_target_reachable, assert_text_fits

    values = dict(DEFAULTS, ui_font_size=12, font_family="Arial")
    monkeypatch.setattr(
        AppSettings, "instance", classmethod(lambda _cls: SimpleNamespace(get=values.get)),
    )
    BaseStyles.reload_from_settings()
    translators = install_translators(qt_application, language)
    host = WorkspaceFeatureHost("apps", "应用", QWidget())
    host.set_external_device_controls(True)
    host.feature_selector.hide()
    page = getattr(host, state_name)
    page.set_feature_label(tr("应用管理"))
    button = getattr(page, button_name)
    host.stack.setCurrentWidget(page)
    host.resize(452, 240)
    host.show()
    try:
        for size in (12, 22, 12):
            values["ui_font_size"] = size
            BaseStyles.reload_from_settings()
            wait_for_stable_geometry(qt_application, (host, page, button))
            for control in (page.title_label, page.message_label, button):
                assert control.font().pointSizeF() == size
            assert page.message_label.height() >= page.message_label.heightForWidth(
                page.message_label.width(),
            )
            assert_scroll_target_reachable(host.content_scroll, button)
            assert_text_fits(button)
        assert host.stack.currentWidget() is page
    finally:
        host.close()
        for translator in translators:
            qt_application.removeTranslator(translator)


def test_small_workspace_scrolls_deep_feature_without_compressing_it(qt_application):
    """深层功能页在短屏上保留完整布局，由宿主提供双向滚动。"""

    host = WorkspaceFeatureHost("system", "系统工具", QWidget())
    host.register_feature("large", "大型页面", FluentIcon.SCROLL, _TallLifecyclePage)
    host.set_device_context(["device-1"], ["device-1"])
    host.resize(650, 320)
    host.show()
    assert host.open_feature("large") is True
    qt_application.processEvents()

    page = host.stack.currentWidget()
    assert isinstance(page, _TallLifecyclePage)
    assert page.width() >= 700
    assert page.height() >= 500
    assert host.content_scroll.horizontalScrollBar().maximum() > 0
    assert host.content_scroll.verticalScrollBar().maximum() > 0

    host.show_overview()
    qt_application.processEvents()
    assert host.stack.currentWidget() is host.overview
    assert host.content_scroll.horizontalScrollBar().maximum() == 0
    assert host.content_scroll.verticalScrollBar().maximum() == 0


@pytest.mark.parametrize(
    "section,feature",
    [("devices", "files"), ("devices", "remote"), ("apps", "manager"), ("system", "logcat")],
)
def test_real_feature_size_ignores_hidden_wrapping_page(
    qt_application, monkeypatch, section, feature,
):
    monkeypatch.setattr("models.device_store.DeviceStore.get_basic_devices_info", lambda: [])
    monkeypatch.setattr(
        "models.device_store.DeviceStore.get_full_devices_info", lambda _devices: [],
    )
    monkeypatch.setattr("gui.dialogs.app_manager.AppManagerPage._load_apps", Mock())
    monkeypatch.setattr("gui.dialogs.file_explorer.FileExplorerPage._refresh", Mock())
    frame = build_main_frame(
        screen_adapter=_FakeScreenAdapter(_FakeScreen("workspace", QSize(1600, 1100)))
    )
    try:
        frame.show()
        frame._on_devices_updated(["demo-a"])
        frame.left_panel._devices_tab.set_selected_devices(["demo-a"])
        assert frame._open_workspace_feature(section, feature, device_id="demo-a")
        host = frame._workspace_feature_hosts[section]
        page = host.stack.currentWidget()

        def geometry_at(width):
            frame.resize(width, 650)
            wait_until(qt_application, lambda: (
                frame._page_transition.animation.state() == QAbstractAnimation.State.Stopped
                and frame.navigationInterface.panel.expandAni.state()
                == QAbstractAnimation.State.Stopped
            ))
            wait_for_stable_geometry(qt_application, (
                frame, host.content_scroll, host.stack, page,
            ))
            return (
                host.content_scroll.viewport().height(), page.height(),
                host.content_scroll.verticalScrollBar().maximum(),
            )

        baseline = {width: geometry_at(width) for width in (1048, 860)}
        hidden = QWidget()
        layout = QVBoxLayout(hidden)
        label = QLabel("synthetic wrapped content " * 1500)
        label.setWordWrap(True)
        layout.addWidget(label)
        host.stack.addWidget(hidden)
        assert hidden.heightForWidth(host.stack.width()) > page.height()

        for width in (1048, 860):
            assert host.stack.currentWidget() is page
            assert geometry_at(width) == baseline[width]
        host.show_overview()
        geometry_at(1048)
        assert host.content_scroll.verticalScrollBar().maximum() == 0
    finally:
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()


def test_workspace_scroll_extent_tracks_current_page_layout_changes(qt_application):
    host = WorkspaceFeatureHost("apps", "快捷操作", QWidget())
    host.register_feature("adaptive", "自适应页面", FluentIcon.APPLICATION, _AdaptiveLifecyclePage)
    host.set_device_context(["device-1"], ["device-1"])
    host.resize(650, 320)
    host.show()
    host.open_feature("adaptive")
    qt_application.processEvents()

    page = host.stack.currentWidget()
    assert isinstance(page, _AdaptiveLifecyclePage)
    initial_maximum = host.content_scroll.verticalScrollBar().maximum()
    page.required_size = QSize(300, 600)
    page.updateGeometry()
    qt_application.processEvents()
    qt_application.processEvents()

    assert host.stack.minimumHeight() == 600
    assert host.content_scroll.verticalScrollBar().maximum() > initial_maximum


def test_workspace_geometry_frame_syncs_current_page_and_ignores_hidden_session(qt_application):
    class GeometryPage(_AdaptiveLifecyclePage):
        workspace_geometry_changed = Signal()

    host = WorkspaceFeatureHost("apps", "快捷操作", QWidget())
    host.register_feature("adaptive", "自适应", FluentIcon.APPLICATION, GeometryPage)
    host.set_device_context(["device-1"], ["device-1", "device-2"])
    try:
        host.resize(650, 320)
        host.show()
        host.open_feature("adaptive", preferred_device="device-1")
        first = host.stack.currentWidget()
        first.required_size = QSize(300, 700)
        first.workspace_geometry_changed.emit()
        assert host.stack.height() == host.stack.minimumHeight() == 700
        assert first.height() == 700

        host.open_feature("adaptive", preferred_device="device-2")
        second = host.stack.currentWidget()
        second.required_size = QSize(300, 500)
        second.workspace_geometry_changed.emit()
        assert host.stack.height() == host.stack.minimumHeight() == 500
        assert second.height() == 500
        first.required_size = QSize(300, 1200)
        first.workspace_geometry_changed.emit()
        assert host.stack.currentWidget() is second
        assert host.stack.height() == host.stack.minimumHeight() == 500
    finally:
        host.shutdown()
        host.close()


def test_workspace_destruction_cancels_pending_layout_refresh(qt_application):
    refreshes = []

    class TrackedHost(WorkspaceFeatureHost):
        def _finish_content_extent_sync(self):
            refreshes.append(isValid(self))
            if isValid(self):
                super()._finish_content_extent_sync()

    host = TrackedHost("apps", "快捷操作", QWidget())
    qt_application.processEvents()
    refreshes.clear()
    host._schedule_content_extent_sync()
    host.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert not isValid(host)
    qt_application.processEvents()
    assert refreshes == []


def test_workspace_route_rejects_wrong_host_and_back_does_not_dispose(qt_application):
    host = WorkspaceFeatureHost("apps", "快捷操作", QWidget())
    host.register_feature(
        "manager",
        "应用管理",
        FluentIcon.APPLICATION,
        _LifecyclePage,
    )
    host.set_device_context(["device-1"], ["device-1"])

    assert host.open_route(WorkspaceRoute("system", "manager", "device-1")) is False
    assert host.open_route(WorkspaceRoute("apps", "manager", "device-1")) is True
    page = host.stack.currentWidget()
    host.show_overview()

    assert host.stack.currentWidget() is host.overview
    assert page.deactivations == ["overview"]
    assert page.dispose_reasons == []


def test_closing_inline_session_increments_generation(qt_application):
    host = WorkspaceFeatureHost("devices", "设备概览", QWidget())
    host.register_feature("files", "文件管理", FluentIcon.FOLDER, _LifecyclePage)
    host.set_device_context(["device-1"], ["device-1"])
    host.open_feature("files")
    first = host.stack.currentWidget()

    host.close_current_session()
    assert host.current_feature == "files"
    assert host.stack.currentWidget() is host.no_device_page
    host.open_feature("files", preferred_device="device-1")
    second = host.stack.currentWidget()

    assert isinstance(first, _LifecyclePage)
    assert isinstance(second, _LifecyclePage)
    assert second is not first
    assert first.dispose_reasons == ["user"]
    assert second.key.generation == 1


def test_closed_offline_session_is_not_silently_recreated(qt_application):
    host = WorkspaceFeatureHost("devices", "设备概览", QWidget())
    host.register_feature("files", "文件管理", FluentIcon.FOLDER, _LifecyclePage)
    host.set_device_context(["device-1"], ["device-1"])
    host.open_feature("files")
    host.close_current_session()
    host.set_device_context([], [])
    host.open_feature("files")

    assert host.stack.currentWidget() is host.no_device_page
    assert all(key.device_id != "device-1" for key in host.registry.keys())


@pytest.mark.parametrize("feature", ["files", "manager", "logcat"])
def test_device_close_requires_checked_visible_session_and_stays_in_feature(
    qt_application, feature,
):
    host = WorkspaceFeatureHost("devices", "概览", QWidget())
    host.register_feature(feature, "功能", FluentIcon.FOLDER, _LifecyclePage)
    host.set_device_context(["b"], ["a", "b"])
    host.open_feature(feature, preferred_device="b")
    other_key = host.registry.current_key
    other_page = host.stack.currentWidget()
    host.open_feature(feature, preferred_device="a")
    key = host.registry.current_key
    page = host.stack.currentWidget()

    for selection, connected in (([], ["a", "b"]), (["b"], ["a", "b"]), (["a"], ["b"])):
        host.set_device_context(selection, connected)
        assert host.close_session_button.isHidden()
        host.close_current_session()
        assert host.registry.get(key) is page
        assert page.dispose_reasons == []

    host.set_device_context(["a"], ["a", "b"])
    assert not host.close_session_button.isHidden()
    host.close_current_session()
    host.close_current_session()
    host.set_device_context(["a"], ["a", "b"])
    host.activate_route(WorkspaceRoute("devices", feature))
    assert host.current_feature == feature
    assert host.stack.currentWidget() is host.no_device_page
    assert not host.close_session_button.isEnabled()
    assert host.registry.current_key is None
    assert host.registry.get(other_key) is other_page

    host.open_feature(feature, preferred_device="a")
    assert host.registry.current_key == FeatureSessionKey(feature, "a", key.generation + 1)


def test_host_preserves_all_device_sessions_and_marks_offline_candidate(qt_application):
    host = WorkspaceFeatureHost("devices", "设备概览", QWidget())
    host.register_feature("files", "文件管理", FluentIcon.FOLDER, _LifecyclePage)
    host.set_device_context(["device-1", "device-2"], ["device-1", "device-2"])
    host.open_feature("files", preferred_device="device-1")
    first = host.stack.currentWidget()
    host.open_feature("files", preferred_device="device-2")

    host.set_device_context(["device-2"], ["device-2"])
    candidates = [host.device_combo.itemData(index) for index in range(host.device_combo.count())]
    labels = [host.device_combo.itemText(index) for index in range(host.device_combo.count())]

    assert candidates == ["device-2", "device-1"]
    assert labels[1].endswith("（离线会话）")
    host.open_feature("files", preferred_device="device-1")
    assert host.stack.currentWidget() is first


def test_host_lists_online_devices_outside_batch_selection(qt_application):
    host = WorkspaceFeatureHost("devices", "连接与选择", QWidget())
    host.register_feature("files", "文件管理", FluentIcon.FOLDER, _LifecyclePage)
    host.set_device_context(["device-1"], ["device-1", "device-2"])

    assert host.open_feature("files") is True
    candidates = [
        host.device_combo.itemData(index)
        for index in range(host.device_combo.count())
    ]

    assert candidates == ["device-1", "device-2"]
    host.device_combo.setCurrentIndex(1)
    assert host.current_device_id == "device-2"
    assert host.stack.currentWidget().key.device_id == "device-2"


def test_batch_selection_growth_does_not_preselect_single_device_session(
    qt_application,
):
    host = WorkspaceFeatureHost("apps", "日常操作", QWidget())
    host.register_feature(
        "manager",
        "应用管理",
        FluentIcon.APPLICATION,
        _LifecyclePage,
    )
    host.set_device_context(["device-1"], ["device-1", "device-2"])
    host.set_device_context(
        ["device-1", "device-2"],
        ["device-1", "device-2"],
    )

    assert host.open_feature("manager") is True
    assert host.stack.currentWidget() is host.no_device_page
    assert host.current_device_id == ""
    assert host.device_combo.currentData() == ""


def test_idle_overview_adopts_new_unique_batch_target_until_user_chooses(
    qt_application,
):
    overview = QWidget()
    remote_page = QWidget()
    host = WorkspaceFeatureHost("devices", "连接与选择", overview)
    host.register_overview_category(
        "remote",
        "屏幕镜像",
        FluentIcon.PROJECTOR,
        page=remote_page,
        requires_device=True,
    )
    host.set_device_context(["device-a"], ["device-a", "device-b"])
    host.show_overview("remote")
    assert host.current_device_id == "device-a"

    host.show_overview()
    host.set_device_context(["device-b"], ["device-a", "device-b"])
    host.show_overview("remote")
    assert host.current_device_id == "device-b"

    host.show_overview("remote", preferred_device="device-a")
    host.show_overview()
    host.set_device_context(["device-b"], ["device-a", "device-b"])
    host.show_overview("remote")
    assert host.current_device_id == "device-a"


def test_workspace_suspends_and_resumes_feature_across_navigation(qt_application):
    devices_host = WorkspaceFeatureHost("devices", "设备概览", QWidget())
    apps_host = WorkspaceFeatureHost("apps", "快捷操作", QWidget())
    devices_host.register_feature("files", "文件管理", FluentIcon.FOLDER, _LifecyclePage)
    apps_host.register_feature("manager", "应用管理", FluentIcon.APPLICATION, _LifecyclePage)
    devices_host.set_device_context(["device-1"], ["device-1"])
    apps_host.set_device_context(["device-1"], ["device-1"])
    devices_page = WorkspaceAreaPage(
        "devicesPage",
        "devices",
        "设备与连接",
        "设备概览",
        devices_host,
        feature_host=devices_host,
    )
    apps_page = WorkspaceAreaPage(
        "appsPage",
        "apps",
        "应用与自动化",
        "应用概览",
        apps_host,
        feature_host=apps_host,
    )

    devices_page.activate()
    devices_page.open_route(WorkspaceRoute("devices", "files", "device-1"))
    files_page = devices_host.stack.currentWidget()
    devices_page.deactivate()
    apps_page.activate()
    apps_page.open_route(WorkspaceRoute("apps", "manager", "device-1"))
    manager_page = apps_host.stack.currentWidget()

    assert files_page.deactivations[-1] == "top_level_navigation"
    apps_page.deactivate()
    assert manager_page.deactivations[-1] == "top_level_navigation"
    activation_count = len(manager_page.activations)
    apps_page.activate()
    assert len(manager_page.activations) == activation_count + 1


def test_activate_route_replaces_hidden_session_without_restoring_old_page(qt_application):
    host = WorkspaceFeatureHost("system", "系统工具", QWidget())
    host.register_feature("logcat", "实时日志", FluentIcon.SCROLL, _LifecyclePage)
    host.register_feature(
        "performance",
        "性能采集",
        FluentIcon.SPEED_HIGH,
        _LifecyclePage,
    )
    host.set_device_context(["device-1"], ["device-1"])
    host.open_feature("logcat")
    logcat_page = host.stack.currentWidget()
    host.deactivate("top_level_navigation")

    assert host.activate_route(
        WorkspaceRoute("system", "performance", "device-1")
    )
    performance_page = host.stack.currentWidget()
    assert isinstance(logcat_page, _LifecyclePage)
    assert isinstance(performance_page, _LifecyclePage)
    assert logcat_page.activations == [None]
    assert logcat_page.deactivations == ["top_level_navigation"]
    assert performance_page.activations == [None]

    host.deactivate("top_level_navigation")
    assert host.activate_route(
        WorkspaceRoute("system", "performance", "device-1")
    )
    assert performance_page.activations == [None, None]


def test_deep_route_back_to_existing_session_activates_page_only_once(qt_application):
    devices_host = WorkspaceFeatureHost("devices", "设备概览", QWidget())
    apps_host = WorkspaceFeatureHost("apps", "快捷操作", QWidget())
    devices_host.register_feature("files", "文件管理", FluentIcon.FOLDER, _LifecyclePage)
    apps_host.register_feature("manager", "应用管理", FluentIcon.APPLICATION, _LifecyclePage)
    for host in (devices_host, apps_host):
        host.set_device_context(["device-1"], ["device-1"])
    devices_page = WorkspaceAreaPage(
        "devicesPage",
        "devices",
        "设备与连接",
        "设备概览",
        devices_host,
        feature_host=devices_host,
    )
    apps_page = WorkspaceAreaPage(
        "appsPage",
        "apps",
        "应用与自动化",
        "应用概览",
        apps_host,
        feature_host=apps_host,
    )
    apps_page.activate()
    apps_page.open_route(WorkspaceRoute("apps", "manager", "device-1"))
    manager_page = apps_host.stack.currentWidget()
    apps_page.deactivate()
    devices_page.activate()
    devices_page.open_route(WorkspaceRoute("devices", "files", "device-1"))
    activation_count = len(manager_page.activations)

    devices_page.deactivate()
    apps_page.activate()
    apps_page.open_route(WorkspaceRoute("apps", "manager", "device-1"))

    assert len(manager_page.activations) == activation_count + 1


def test_inactive_deep_route_activates_target_without_resuming_old_session(
    qt_application,
):
    host = WorkspaceFeatureHost("apps", "快捷操作", QWidget())
    host.register_feature("manager", "应用管理", FluentIcon.APPLICATION, _LifecyclePage)
    host.register_feature("media", "截图结果", FluentIcon.PHOTO, _LifecyclePage)
    host.set_device_context(["device-1"], ["device-1"])
    page = WorkspaceAreaPage(
        "appsPage",
        "apps",
        "应用与自动化",
        "应用概览",
        host,
        feature_host=host,
    )
    page.activate()
    page.open_route(WorkspaceRoute("apps", "manager", "device-1"))
    manager_page = host.stack.currentWidget()
    page.deactivate()
    target_route = WorkspaceRoute(
        "apps",
        "media",
        "device-1",
        {"focus_new": True},
    )

    assert page.open_route(target_route) is True
    assert page.current_route == WorkspaceRoute("apps", "media", "device-1")
    assert manager_page.activations == [None]
    assert all(key.feature != "media" for key in host.registry.keys())

    page.activate()
    media_page = host.stack.currentWidget()

    assert isinstance(media_page, _LifecyclePage)
    assert media_page.key.feature == "media"
    assert manager_page.activations == [None]
    assert manager_page.deactivations == ["top_level_navigation"]
    assert media_page.activations == [{"focus_new": True}]


def test_unknown_workspace_feature_does_not_change_section_or_route(qt_application):
    apps_host = WorkspaceFeatureHost("apps", "快捷操作", QWidget())
    apps_page = WorkspaceAreaPage(
        "appsPage",
        "apps",
        "应用与自动化",
        "应用概览",
        apps_host,
        feature_host=apps_host,
    )
    original_widget = apps_host.stack.currentWidget()
    original_route = apps_page.current_route

    assert apps_page.open_route(WorkspaceRoute("apps", "missing")) is False
    assert apps_host.stack.currentWidget() is original_widget
    assert apps_page.current_route == original_route


def test_no_device_page_retains_route_payload_for_resume(qt_application):
    host = WorkspaceFeatureHost("system", "系统工具", QWidget())
    host.register_feature("logcat", "实时日志", FluentIcon.SCROLL, _LifecyclePage)
    payload = {"package_name": "example.package"}

    assert host.open_feature("logcat", payload=payload) is True
    assert host.pending_route == WorkspaceRoute("system", "logcat", payload=payload)
    callback = Mock()
    host.manage_devices_requested.connect(callback)
    host.no_device_page.choose_button.click()
    callback.assert_called_once_with()
    assert host.pending_route == WorkspaceRoute("system", "logcat", payload=payload)


def test_async_disposal_cannot_reactivate_closing_session(qt_application):
    host = WorkspaceFeatureHost("system", "系统工具", QWidget())
    host.register_feature("logcat", "实时日志", FluentIcon.SCROLL, _LifecyclePage)
    host.set_device_context(["device-1"], ["device-1"])
    host.open_feature("logcat")
    page = host.stack.currentWidget()
    page.dispose_immediately = False

    host.close_current_session()
    host.show_overview()
    host.open_feature("logcat")

    assert host.stack.currentWidget() is host.closing_page
    assert page.activations == [None]
    assert host.close_session_button.isEnabled() is False
    page.dispose_ready.emit(page.key)
    host.open_feature("logcat", preferred_device="device-1")
    reopened = host.stack.currentWidget()
    assert isinstance(reopened, _LifecyclePage)
    assert reopened is not page
    assert reopened.key.generation == 1


def test_shutdown_registration_failure_does_not_skip_later_sessions(qt_application):
    registry = FeatureSessionRegistry()
    first_key = FeatureSessionKey("files", "device-1")
    second_key = FeatureSessionKey("files", "device-2")
    first, _ = registry.get_or_create(first_key, _LifecyclePage)
    second, _ = registry.get_or_create(second_key, _LifecyclePage)
    supervisor = Mock()
    first.register_shutdown_tasks = Mock(side_effect=ValueError("broken"))
    second.register_shutdown_tasks = Mock(return_value=("second-task",))

    with pytest.raises(RuntimeError, match="1 session"):
        registry.register_shutdown_tasks(
            supervisor,
            owner_id="application",
            task_prefix="feature",
        )

    first.register_shutdown_tasks.assert_called_once()
    second.register_shutdown_tasks.assert_called_once()


@pytest.mark.ui
def test_dispose_failure_does_not_skip_later_sessions(qt_application, monkeypatch):
    registry = FeatureSessionRegistry()
    first_key = FeatureSessionKey("files", "device-1")
    second_key = FeatureSessionKey("files", "device-2")
    first, _ = registry.get_or_create(first_key, _LifecyclePage)
    second, _ = registry.get_or_create(second_key, _LifecyclePage)
    # 故障只用于当前断言，窗口清理前恢复真实释放入口。
    with monkeypatch.context() as local:
        local.setattr(
            first, "request_dispose", Mock(side_effect=ValueError("private device details")),
        )
        with pytest.raises(RuntimeError, match="1 session") as error:
            registry.request_dispose_all()

        assert second.dispose_reasons == ["application_shutdown"]
        assert registry.get(second_key) is None
        assert registry.get(first_key) is first
        assert "private device details" not in str(error.value)


def test_narrow_workspace_keeps_function_and_session_device_selection(qt_application):
    host = WorkspaceFeatureHost("system", "系统工具", QWidget())
    host.register_feature("logcat", "实时 Logcat", FluentIcon.SCROLL, _LifecyclePage)
    host.register_feature(
        "performance",
        "性能采集",
        FluentIcon.SPEED_HIGH,
        _LifecyclePage,
    )
    host.set_device_context(["device-1"], ["device-1"])
    host.open_feature("performance")
    host.resize(500, 480)
    host.show()
    qt_application.processEvents()

    assert host.findChildren(ComboBox) == [host.feature_combo, host.device_combo]
    assert host.feature_combo.isVisibleTo(host)
    assert host.feature_combo.currentData() == "performance"
    assert host.feature_pivot.isHidden()
    assert host.device_combo.isVisibleTo(host)
    assert host.session_toolbar.minimumSizeHint().width() <= 500


def test_wide_workspace_keeps_session_toolbar_inside_content(qt_application):
    host = WorkspaceFeatureHost("system", "命令与启动", QWidget())
    host.register_feature(
        "performance",
        "性能采集",
        FluentIcon.SPEED_HIGH,
        _LifecyclePage,
    )
    host.set_device_context(["device-1"], ["device-1"])
    host.open_feature("performance")
    host.resize(1100, 480)
    host.show()
    qt_application.processEvents()

    assert host.findChildren(ComboBox) == [host.feature_combo, host.device_combo]
    assert host.feature_combo.isHidden()
    assert host.feature_pivot.isVisibleTo(host)
    assert host.feature_pivot.currentRouteKey() == "system:feature:performance"
    assert host.device_combo.isVisibleTo(host)
    assert host.content_column.width() >= 1000
    combo_rect = host.device_combo.geometry()
    assert combo_rect.right() <= host.session_toolbar.contentsRect().right()
    assert host.close_session_button.geometry().right() <= (
        host.session_toolbar.contentsRect().right()
    )


pytestmark = pytest.mark.usefixtures("isolated_settings_client_detection")
