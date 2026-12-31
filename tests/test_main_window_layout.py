"""验证主窗口的工作区布局、导航显隐和跨尺寸交互。"""

from __future__ import annotations

import gc
import os
import sys
import warnings
from contextlib import contextmanager
from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from PySide6.QtCore import (
    QAbstractAnimation,
    QEvent,
    QObject,
    QPoint,
    QRect,
    QSignalBlocker,
    QSize,
    Qt,
)
from PySide6.QtGui import QColor, QFont, QFontDatabase
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QApplication, QGridLayout, QPushButton, QWidget
from qfluentwidgets import (
    CardWidget,
    ComboBox,
    NavigationDisplayMode,
    NavigationPanel,
)
from shiboken6 import invalidate, isValid

from core.settings_manager import DEFAULTS, AppSettings
from gui import window_layout
from gui.main_frame import MainFrame
from gui.pages.home import ActionCard
from gui.pages.workspace_features import WorkspaceRoute
from gui.screen_adapter import QtScreenAdapter
from gui.styles import BaseStyles
from gui.widgets.frameless_resize import FramelessResizeController
from gui.widgets.responsive_layout import reflow_widgets
from gui.window_layout import normalize_window_size
from tests.ui_geometry_helpers import (
    assert_scroll_target_reachable,
    assert_text_fits,
    mapped_rect,
    wait_for_stable_geometry,
    wait_until,
)

pytestmark = pytest.mark.usefixtures(
    "isolated_settings_client_detection", "isolate_layout_directory_transactions",
)


@dataclass
class _FakeScreen:
    name: str
    available_size: QSize
    logical_dpi: float = 96.0


class _FakeScreenAdapter:
    """为 MainFrame 屏幕生命周期测试提供确定性 token 和信号。"""

    def __init__(self, screen: _FakeScreen):
        self.screen = screen
        self._next_token = 0
        self._callbacks = {}
        self.disconnected = []

    def window_screen(self, _window):
        return self.screen

    def available_size(self, screen):
        return QSize(screen.available_size)

    def logical_dpi(self, screen):
        return float(screen.logical_dpi)

    def connect_window_screen_changed(self, _window, callback):
        return self._connect("window", None, callback)

    def connect_available_geometry_changed(self, screen, callback):
        return self._connect("available", screen, callback)

    def connect_logical_dpi_changed(self, screen, callback):
        return self._connect("dpi", screen, callback)

    def disconnect(self, token):
        self.disconnected.append(token)
        self._callbacks.pop(token, None)

    def _connect(self, kind, screen, callback):
        self._next_token += 1
        token = (kind, self._next_token)
        self._callbacks[token] = (kind, screen, callback)
        return token

    def emit_screen_changed(self, screen):
        self.screen = screen
        self._emit("window", None, screen)

    def emit_available_geometry_changed(self, screen):
        self._emit("available", screen, screen)

    def emit_logical_dpi_changed(self, screen):
        self._emit("dpi", screen, screen.logical_dpi)

    def _emit(self, kind, screen, value):
        callbacks = tuple(self._callbacks.values())
        for registered_kind, registered_screen, callback in callbacks:
            if registered_kind == kind and registered_screen is screen:
                callback(value)

    def token_count(self, kind=None):
        return sum(
            1
            for registered_kind, _screen, _callback in self._callbacks.values()
            if kind is None or registered_kind == kind
        )


class _MainFrameSettings:
    save_directory = "."

    def __init__(self):
        self.values = {
            "window_width": 1120,
            "window_height": 640,
            "left_panel_width": 400,
            "right_panel_width": 600,
            "panel_split_ratio": 0.4,
            "device_log_split_ratio": 0.6,
            "always_on_top": False,
            "log_max_lines": 2000,
        }
        self.writes = []

    def get(self, key, default=None):
        return self.values.get(key, self.save_directory if key == "save_directory" else default)

    def set(self, key, value):
        self.values[key] = value
        self.writes.append({key: value})

    def set_many(self, values):
        values = dict(values)
        self.values.update(values)
        self.writes.append(values)

    def reset(self, *, deferred=False):
        assert deferred
        self.values = dict(DEFAULTS)
        self.writes.append({"reset": True})


class _FakeMouseButtons:
    def __init__(self):
        self._buttons = Qt.MouseButton.NoButton

    def __call__(self):
        return self._buttons

    def press_left(self):
        self._buttons = Qt.MouseButton.LeftButton

    def release_left(self):
        self._buttons = Qt.MouseButton.NoButton


def build_main_frame(
    *, screen_adapter=None, settings=None, mouse_buttons_provider=None, controller=None
):
    """先验证 Qt 原生平台，再用本地依赖替身构造窗口，不访问 ADB。"""

    application = QApplication.instance()
    if application is None:
        raise RuntimeError("build_main_frame 需要 QApplication；请使用 qt_application 夹具。")
    if sys.platform == "darwin" and application.platformName() != "cocoa":
        raise RuntimeError(
            "macOS MainFrame 需要 Cocoa 原生窗口；请使用 "
            "QT_QPA_PLATFORM=cocoa .venv/bin/python -m pytest -q <测试节点> "
            "启动新的测试进程。"
        )

    settings = settings or _MainFrameSettings()
    if controller is None:
        controller = Mock()
        controller.signals = Mock()
    from services.tasks.action_results import ActionResults

    if not isinstance(controller.action_results, ActionResults):
        controller.action_results = ActionResults(controller.signals.action_result_changed.emit)
    controller.operation_manager.active_snapshot.return_value = ()

    def controller_factory(_logger, *, apk_picker, device_lifecycle, load_device_history=True):
        controller.apk_picker = apk_picker
        controller.device_lifecycle = device_lifecycle
        controller.history_load_requested = load_device_history
        return controller

    with (
        patch.object(AppSettings, "instance", classmethod(lambda _cls: settings)),
        patch("gui.main_frame.ADBController", controller_factory),
        patch.object(MainFrame, "_bootstrap_adb_async", lambda _self: None),
        patch(
            "gui.widgets.adb_client_card.AdbClientSettingCard.start_detection", lambda _self: None,
        ),
    ):
        return MainFrame(
            screen_adapter=screen_adapter,
            mouse_buttons_provider=mouse_buttons_provider,
        )


def populate_device_workbench(frame, count=8):
    """用合成设备形成真实可滚动内容，不依赖已移除的概览跳转卡。"""
    devices = [f"demo-device-{index}" for index in range(count)]
    frame._on_devices_updated(devices)
    frame.left_panel._devices_tab.set_selected_devices(devices[:1])
    return frame._device_hub.device_cards


@pytest.mark.parametrize("theme,width,font_size", [("Light", 1120, 12), ("Dark", 720, 22)])
def test_main_title_bar_keeps_brand_size_and_window_metadata(
    qt_application, monkeypatch, theme, width, font_size,
):
    """品牌字号固定，正文随设置变化，保留窗口元数据和拖动区域。"""
    settings = _MainFrameSettings()
    settings.values.update(ui_font_size=font_size, mica_enabled=False, window_width=width)
    monkeypatch.setattr(AppSettings, "instance", classmethod(lambda _cls: settings))
    monkeypatch.setattr("models.device_store.DeviceStore.get_basic_devices_info", lambda: [])
    monkeypatch.setattr(
        "models.device_store.DeviceStore.get_full_devices_info", lambda _devices: [],
    )
    monkeypatch.setattr(
        "gui.widgets.adb_client_card.AdbClientSettingCard.start_detection", lambda _self: None,
    )
    BaseStyles.reload_from_settings()
    BaseStyles.switch_theme(theme)
    frame = build_main_frame(
        settings=settings,
        screen_adapter=_FakeScreenAdapter(_FakeScreen("titlebar-test", QSize(width, 900))),
    )
    try:
        frame.show()
        qt_application.processEvents()
        bar = frame.titleBar
        icon = bar.iconLabel
        assert icon.isHidden()
        title = bar.titleLabel
        assert title.isVisibleTo(frame)
        assert title.text() == "ADBLab"
        assert frame.windowTitle() == "ADBLab"
        assert not frame.windowIcon().isNull()
        assert bar.canDrag(QPoint(60, bar.height() // 2))
        for size in (12, 22, 8):
            settings.values["ui_font_size"] = size
            BaseStyles.reload_from_settings()
            qt_application.processEvents()
            assert title.font().pointSizeF() == 12
            assert frame.font().pointSizeF() == size
            assert title.width() >= title.fontMetrics().horizontalAdvance(title.text())
            assert title.height() >= title.fontMetrics().height()
            assert bar.rect().contains(title.geometry())
            assert bar.canDrag(title.geometry().center())
            toggle = frame.navigationInterface.panel.returnButton
            assert bar.height() == max(toggle.height(), title.fontMetrics().height() + 4)
            if bar.height() == toggle.height():
                title_y = title.mapTo(frame, title.rect().center()).y()
                toggle_y = toggle.mapTo(frame, toggle.rect().center()).y()
                assert abs(title_y - toggle_y) <= 2
            assert title.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            for next_theme in ("Dark", "Light"):
                BaseStyles.switch_theme(next_theme)
                qt_application.processEvents()
                assert title.font().pointSizeF() == 12
                assert bar.rect().contains(title.geometry())
        buttons = (bar.minBtn, bar.maxBtn, bar.closeBtn)
        if sys.platform == "darwin":
            import objc
            from AppKit import (
                NSWindowCloseButton,
                NSWindowMiniaturizeButton,
                NSWindowZoomButton,
            )

            # macOS 使用真实系统按钮，Fluent 按钮须隐藏以免出现两套操作入口。
            assert frame.isSystemButtonVisible()
            assert all(button.isHidden() for button in buttons)
            native_window = objc.objc_object(c_void_p=int(frame.winId())).window()
            for kind in (NSWindowCloseButton, NSWindowMiniaturizeButton, NSWindowZoomButton):
                native_button = native_window.standardWindowButton_(kind)
                assert native_button is not None and not native_button.isHidden()
        else:
            assert all(button.isVisibleTo(frame) for button in buttons)
            if sys.platform == "win32":
                for button in buttons:
                    assert abs(button.geometry().center().y() - bar.rect().center().y()) <= 1
        frame._bind_window_screen()
        for notification in (
            frame._screen_adapter.emit_logical_dpi_changed,
            frame._screen_adapter.emit_screen_changed,
        ):
            notification(frame._bound_screen)
            qt_application.processEvents()
            assert icon.isHidden()
            assert title.isVisibleTo(frame)
        frame.setWindowTitle("ADBLab - title update")
        assert icon.isHidden()
        assert title.isVisibleTo(frame)
        assert title.text() == "ADBLab - title update"
        assert frame.windowTitle() == "ADBLab - title update"
    finally:
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()


@pytest.mark.skipif(sys.platform != "darwin", reason="需要 AppKit 原生标题按钮")
def test_mac_caption_buttons_remain_centered_and_track_hover_after_resize(qt_application):
    """原生悬停区域必须和右侧按钮一起移动，不能留在系统默认的左上角。"""
    import AppKit
    import objc

    with _sidebar_window() as frame:
        native = objc.objc_object(c_void_p=int(frame.winId())).window()
        for width in (900, 1050, 880):
            frame.resize(width, 600)
            wait_for_stable_geometry(qt_application, (frame, frame.titleBar))
            points_per_unit = native.contentView().bounds().size.width / frame.width()
            centers = []
            for kind in (AppKit.NSWindowCloseButton, AppKit.NSWindowMiniaturizeButton,
                         AppKit.NSWindowZoomButton):
                button = native.standardWindowButton_(kind)
                rect = button.convertRect_toView_(button.bounds(), None)
                centers.append(AppKit.NSMidX(rect))
                from_top = native.frame().size.height - AppKit.NSMidY(rect)
                assert abs(from_top - frame.titleBar.height() * points_per_unit / 2) <= 1
                target = AppKit.NSMakePoint(AppKit.NSMidX(rect), AppKit.NSMidY(rect))
                assert native.contentView().superview().hitTest_(target) == button
                parent = button.superview()
                assert AppKit.NSContainsRect(parent.bounds(), button.frame())
                center = AppKit.NSMakePoint(
                    AppKit.NSMidX(button.frame()), AppKit.NSMidY(button.frame()),
                )
                assert any(
                    area.options() & AppKit.NSTrackingMouseEnteredAndExited
                    and AppKit.NSPointInRect(center, area.rect())
                    for area in parent.trackingAreas()
                )
            right = native.contentView().bounds().size.width
            assert right - 90 < centers[0] < centers[1] < centers[2] < right


def test_tasks_navigation_refreshes_task_history(qt_application):
    page = object()
    task_page = SimpleNamespace(refresh=Mock())
    frame = SimpleNamespace(
        _home_page=None,
        _devices_page=None,
        _apps_page=None,
        _system_page=None,
        _tasks_page=page,
        _task_page=task_page,
        _settings_page=None,
        switchTo=Mock(),
    )

    MainFrame._on_nav_requested(frame, "tasks")

    frame.switchTo.assert_called_once_with(page)
    task_page.refresh.assert_called_once_with()


def test_shutdown_flush_captures_visible_window_size_and_theme_without_resize_transaction(
    qt_application,
):
    """关闭时兜底保存最终 UI 状态，避免原生缩放回调缺失后丢失用户设置。"""

    settings = _MainFrameSettings()
    adapter = _FakeScreenAdapter(_FakeScreen("large", QSize(1600, 1000)))
    frame = build_main_frame(screen_adapter=adapter, settings=settings)
    frame.show()
    qt_application.processEvents()
    frame.resize(1000, 600)
    qt_application.processEvents()
    settings.writes.clear()

    try:
        with (
            patch.object(AppSettings, "instance", classmethod(lambda _cls: settings)),
            patch.object(BaseStyles, "current_theme", return_value="Dark"),
        ):
            frame._flush_pending_layout_state()

        assert {
            "window_width": 1000,
            "window_height": 600,
            "theme": "Dark",
        } in settings.writes
    finally:
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()


def test_shutdown_flush_preserves_preferred_size_when_screen_is_restricted(qt_application):
    """小屏幕只限制本次显示尺寸，关闭时不得覆盖用户保存的大屏首选尺寸。"""

    settings = _MainFrameSettings()
    settings.values.update({"window_width": 1400, "window_height": 800})
    adapter = _FakeScreenAdapter(_FakeScreen("small", QSize(720, 420)))
    frame = build_main_frame(screen_adapter=adapter, settings=settings)
    frame.show()
    qt_application.processEvents()
    settings.writes.clear()

    try:
        with patch.object(AppSettings, "instance", classmethod(lambda _cls: settings)):
            frame._flush_pending_layout_state()

        assert frame.size() == QSize(720, 420)
        assert any(
            values.get("window_width") == 1400 and values.get("window_height") == 800
            for values in settings.writes
        )
    finally:
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()


def begin_native_user_resize(frame, qt_application):
    handle = Mock()
    handle.startSystemResize.return_value = True
    resize_window = SimpleNamespace(
        isMaximized=lambda: False,
        isFullScreen=lambda: False,
        windowHandle=lambda: handle,
    )
    zone = frame._resize_controller._zones["right"]
    original_window = zone._window
    zone._window = resize_window
    try:
        QTest.mouseClick(zone, Qt.MouseButton.LeftButton)
        qt_application.processEvents()
    finally:
        zone._window = original_window
    handle.startSystemResize.assert_called_once_with(Qt.Edge.RightEdge)


class _VisibilityEventCounter(QObject):
    """记录真实 QWidget 的 Show/Hide 事件，不替换被测控件。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.show_count = 0
        self.hide_count = 0

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.Show:
            self.show_count += 1
        elif event.type() == QEvent.Type.Hide:
            self.hide_count += 1
        return super().eventFilter(watched, event)


@pytest.mark.parametrize("font_size", (8, 12, 22))
def test_supported_minimum_home_keeps_every_action_keyboard_reachable(
    qt_application,
    monkeypatch,
    font_size,
):
    """860px 下 Gallery 流式卡片换行，所有入口仍可键盘访问。"""

    monkeypatch.setattr(
        BaseStyles,
        "font_for_role",
        classmethod(
            lambda _cls, _role, size=None: QFont("Arial", font_size if size is None else size)
        ),
    )
    large = _FakeScreen("large", QSize(1600, 900))
    adapter = _FakeScreenAdapter(large)
    frame = build_main_frame(screen_adapter=adapter)
    try:
        frame.show()
        frame.resize(860, 500)
        frame._on_nav_requested("home")
        cards = frame._home_page.findChildren(ActionCard)
        wait_until(qt_application, lambda: frame._home_page.viewport().width() > 0)

        # 包括未单独登记到 tool_cards 的设备列表、应用与诊断、系统工具。
        assert len(cards) == 9
        assert all(card.isVisibleTo(frame) for card in cards)
        assert all(card.focusPolicy() & Qt.FocusPolicy.TabFocus for card in cards)
        assert frame._home_page.horizontalScrollBar().maximum() == 0
    finally:
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()


def test_home_resize_does_not_toggle_stable_action_cards(qt_application):
    """连续缩放只触发 FlowLayout 重排，不产生卡片 Show/Hide 往返。"""

    frame = build_main_frame(
        screen_adapter=_FakeScreenAdapter(_FakeScreen("large", QSize(1600, 900)))
    )
    try:
        frame.show()
        frame.resize(1600, 600)
        frame._on_nav_requested("home")
        cards = tuple(frame._home_page.tool_cards.values())
        wait_until(qt_application, lambda: all(card.isVisibleTo(frame) for card in cards))
        counters = []
        for card in cards:
            counter = _VisibilityEventCounter(card)
            card.installEventFilter(counter)
            counters.append(counter)

        for width in (1120, 860) * 50:
            frame.resize(width, 500)
            qt_application.processEvents()

        assert sum(counter.show_count for counter in counters) == 0
        assert sum(counter.hide_count for counter in counters) == 0
        assert all(card.isVisibleTo(frame) for card in cards)
    finally:
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()


def test_save_path_remains_in_settings_card_after_window_resize(qt_application):
    """保存路径由 SettingCard 承载，窗口缩放后内容不得丢失。"""

    frame = build_main_frame(
        screen_adapter=_FakeScreenAdapter(_FakeScreen("large", QSize(1600, 900)))
    )
    try:
        frame.show()
        frame._on_nav_requested("settings")
        expected = frame._refresh_save_path()
        frame.resize(860, 500)
        qt_application.processEvents()

        assert frame._settings_page.save_card.contentLabel.text() == (
            expected or "系统默认目录"
        )
    finally:
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()


def test_main_window_resize_batch_settles_side_panel_once_with_final_geometry(
    qt_application,
    monkeypatch,
):
    """一次真实主窗口 resize 只发布一次稳定结果，并应用最终 viewport 几何。"""

    # 关闭异步设备扫描：真实 adb 环境下扫描随时更新设备列表最小宽，会让分栏
    # 在 settle 后漂移，破坏本用例的确定性（P1 NavBar 改变事件时序后更易触发）。
    monkeypatch.setattr(MainFrame, "_start_scan_thread", lambda _self: None)
    frame = build_main_frame(
        screen_adapter=_FakeScreenAdapter(_FakeScreen("large", QSize(1600, 900)))
    )
    try:
        frame.show()
        frame._on_nav_requested("apps")
        panel = frame.left_panel
        feature_panel = panel._apps_tab
        wait_until(
            qt_application,
            lambda: panel._responsive_coordinator.diagnostics.stable
            and feature_panel.responsive_geometry_is_applied(),
        )
        wait_until(
            qt_application,
            lambda: panel._last_settled_generation
            == panel._responsive_coordinator.diagnostics.generation,
        )

        before = panel._responsive_coordinator.diagnostics.generation
        settled_spy = QSignalSpy(panel.responsive_layout_settled)
        frame.resize(860, 500)
        wait_until(
            qt_application,
            lambda: panel._responsive_coordinator.diagnostics.stable
            and panel._responsive_coordinator.diagnostics.generation > before
            and feature_panel.responsive_geometry_is_applied(),
        )
        wait_until(qt_application, lambda: settled_spy.count() == 1)

        assert settled_spy.count() == 1
        # Qt 会在应用网格后反馈行高；完整水平计划必须一致，但不能把旧行高当成新输入。
        # 除宽度与字体外，继续核对当前度量生成的列宽、间距和控件位置。
        wait_until(
            qt_application,
            lambda: all(
                binding.applied_plan is not None
                and binding.applied_plan.available_width == binding.responsive_context().width
                and binding.applied_plan.settling_fingerprint
                == binding.responsive_plan(binding.responsive_context()).settling_fingerprint
                for binding in feature_panel._responsive_rows
            ),
        )
        for binding in feature_panel._responsive_rows:
            container = binding._container_ref()
            plan = binding.applied_plan
            assert container is not None and plan is not None
            layout = container.layout()
            assert isinstance(layout, QGridLayout)
            widgets = binding.widgets()
            for placement in plan.placements:
                assert layout.getItemPosition(layout.indexOf(widgets[placement.item_index])) == (
                    placement.row, placement.column, placement.row_span, placement.column_span,
                )
    finally:
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()


def test_device_medium_compact_transition_does_not_collapse_wide_right_panel_rows(
    qt_application,
    monkeypatch,
):
    """独立设备任务页共享内容宽度，切换不恢复旧分栏。"""

    monkeypatch.setattr(
        BaseStyles,
        "font_for_role",
        classmethod(lambda _cls, _role, size=None: QFont("Arial", size or 10)),
    )
    monkeypatch.setattr(MainFrame, "_start_scan_thread", lambda _self: None)
    settings = _MainFrameSettings()
    settings.values.update(window_width=1400, window_height=900)
    frame = build_main_frame(
        screen_adapter=_FakeScreenAdapter(_FakeScreen("large", QSize(1600, 1000))),
        settings=settings,
    )
    try:
        frame.resize(1400, 900)
        frame.show()
        _set_navigation_from_menu(frame, qt_application, expanded=True)
        frame.resize(1400, 900)
        wait_until(qt_application, lambda: (
            frame.width() == 1400
            and frame.navigationInterface.panel.displayMode == NavigationDisplayMode.EXPAND
        ))
        frame._on_nav_requested("devices")
        assert frame.stackedWidget.currentWidget() is frame._devices_page
        assert frame._devices_page.isVisibleTo(frame)
        devices_scroll = frame._workspace_feature_hosts["devices"].overview.body
        wait_until(qt_application, lambda: devices_scroll.viewport().width() > 1000)
        devices_width = devices_scroll.viewport().width()
        frame._on_nav_requested("apps")
        assert frame.stackedWidget.currentWidget() is frame._apps_page
        apps_scroll = frame._workspace_feature_hosts["apps"].overview.body
        wait_until(qt_application, lambda: apps_scroll.viewport().width() > 1000)
        apps_width = apps_scroll.viewport().width()

        assert abs(devices_width - apps_width) <= 2
    finally:
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()


@pytest.mark.parametrize("mica", [False, True])
def test_dark_theme_updates_hidden_workspace_surfaces_before_navigation(qt_application, mica):
    """隐藏分区切换主题后首次打开时，不得露出创建期的浅色宿主。"""

    BaseStyles.switch_theme("Light")
    settings = _MainFrameSettings()
    settings.values["mica_enabled"] = mica
    frame = build_main_frame(settings=settings)
    try:
        frame.show()
        qt_application.processEvents()

        BaseStyles.switch_theme("Dark")
        qt_application.processEvents()
        frame._on_nav_requested("apps")
        qt_application.processEvents()

        expected = BaseStyles.color("WINDOW_BG").lower()
        assert not frame._apps_page.autoFillBackground()
        assert frame._apps_page.palette().window().color().name() == expected
        assert frame._settings_page.viewport().palette().window().color().name() == expected

        wrapper = frame._workspace_feature_hosts["apps"].overview.body.widget()
        layout_surfaces = [wrapper, wrapper.layout().itemAt(0).widget()]
        assert all(not widget.autoFillBackground() for widget in layout_surfaces)
        animation = frame._page_transition.animation
        animation.setCurrentTime(animation.duration())
        image = frame.grab().toImage()
        scale = image.devicePixelRatio()

        def blank_pixel(widget, point):
            position = widget.mapTo(frame, point)
            return image.pixelColor(round(position.x() * scale), round(position.y() * scale))

        material = blank_pixel(
            frame._content_surface, QPoint(frame._content_surface.width() - 3, 20)
        )
        assert all(blank_pixel(widget, QPoint(2, 2)) == material for widget in layout_surfaces)

        cards = frame._apps_page.findChildren(CardWidget)
        assert cards
        assert all(
            card.backgroundColor.rgba() == card._normalBackgroundColor().rgba()
            for card in cards
        )
    finally:
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()


def test_dark_theme_switch_finishes_fluent_window_background_immediately(qt_application):
    """主题 QSS 生效时根背景必须同步完成，避免外框短暂叠出浅色线。"""

    original_theme = BaseStyles.current_theme()
    settings = _MainFrameSettings()
    settings.values["mica_enabled"] = False
    BaseStyles.switch_theme("Light")
    frame = build_main_frame(settings=settings)
    try:
        frame.show()
        qt_application.processEvents()

        BaseStyles.switch_theme("Dark")

        expected = BaseStyles.color("WINDOW_BG").lower()
        assert frame.backgroundColorAni.state() == QAbstractAnimation.State.Stopped
        assert frame.backgroundColor.name() == expected
    finally:
        BaseStyles.switch_theme(original_theme)
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()


def test_accent_change_repaints_pages_with_item_views_without_slot_errors(
    qt_application, monkeypatch,
):
    """强调色信号遍历真实表格时，不得误调用只接受模型索引的 update 重载。"""
    import sys

    from qfluentwidgets import TableWidget

    settings = _MainFrameSettings()
    monkeypatch.setattr(AppSettings, "instance", classmethod(lambda _cls: settings))
    original_accent = BaseStyles.accent_color()
    callback_errors = []
    monkeypatch.setattr(sys, "excepthook", lambda *error: callback_errors.append(error))
    frame = build_main_frame(settings=settings)
    table = TableWidget(frame._apps_page)
    table.setColumnCount(1)
    table.setRowCount(1)
    try:
        frame.show()
        qt_application.processEvents()

        BaseStyles.set_accent_color("#8B5CF6")
        BaseStyles.set_accent_color("#0F6CBD")
        qt_application.processEvents()

        assert callback_errors == [], [str(error[1]) for error in callback_errors]
        assert table.columnCount() == table.rowCount() == 1
    finally:
        BaseStyles.set_accent_color(original_accent)
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()


def test_theme_switch_keeps_mica_content_stack_edges_borderless(qt_application, monkeypatch):
    """共用表面保留一像素外边框，内容栈不能在内部恢复第二层边框。"""

    original_theme = BaseStyles.current_theme()
    settings = _MainFrameSettings()
    settings.values.update(
        window_width=1000,
        window_height=700,
        mica_enabled=True,
    )
    BaseStyles.switch_theme("Light")
    frame = build_main_frame(
        screen_adapter=_FakeScreenAdapter(_FakeScreen("large", QSize(1920, 1080))),
        settings=settings,
    )
    if frame.isMicaEffectEnabled():
        monkeypatch.setattr(frame, "_normalBackgroundColor", lambda: QColor("#315879"))

    def assert_edges_match_content_surface() -> None:
        image = frame.grab().toImage()
        origin = frame.stackedWidget.mapTo(frame, QPoint())
        left_y = origin.y() + frame.stackedWidget.height() // 2
        top_x = origin.x() + frame.stackedWidget.width() // 2
        scale = image.devicePixelRatio()
        # 第零像素属于 workspaceSurface 外框；检查其内侧没有新增边框或实色条。
        for edge, adjacent in (
            (QPoint(origin.x() + 1, left_y), QPoint(origin.x() + 3, left_y)),
            (QPoint(top_x, origin.y() + 1), QPoint(top_x, origin.y() + 3)),
        ):
            color = image.pixelColor(round(edge.x() * scale), round(edge.y() * scale))
            assert color.alpha() == 255
            surface_point = frame._content_surface.mapTo(
                frame, QPoint(frame._content_surface.width() - 3, 20)
            )
            assert color == image.pixelColor(
                round(surface_point.x() * scale), round(surface_point.y() * scale)
            )
            assert color == image.pixelColor(
                round(adjacent.x() * scale), round(adjacent.y() * scale)
            )

    try:
        frame.show()
        # 首页和设置页覆盖有渐变横幅，使用任务中心的留白检查共用边框。
        frame._on_nav_requested("tasks")
        wait_until(
            qt_application,
            lambda: frame._page_transition.animation.state() == QAbstractAnimation.State.Stopped,
        )
        qt_application.processEvents()
        # 用可控背景验证 Qt 遮罩，真实桌面的 DWM 纹理仍需人工检查。
        if frame.isMicaEffectEnabled():
            frame.setBackgroundColor(QColor("#315879"))
        assert_edges_match_content_surface()

        for theme in ("Dark", "Light"):
            BaseStyles.switch_theme(theme)
            if frame.isMicaEffectEnabled():
                frame.setBackgroundColor(QColor("#315879"))
            # 同步返回态覆盖“边框先切换、页面稍后切换”的瞬间。
            assert_edges_match_content_surface()
            QTest.qWait(250)
            qt_application.processEvents()
            # Mica/DWM 稳定后，样式管理器也不能恢复内容栈自身的第二层边框。
            assert_edges_match_content_surface()
    finally:
        BaseStyles.switch_theme(original_theme)
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()


def test_theme_switch_updates_mica_fluent_window_shell(qt_application):
    """Mica 壳层的标题栏和导航区必须与内容区同步切换明暗主题。"""

    original_theme = BaseStyles.current_theme()
    BaseStyles.switch_theme("Dark")
    frame = build_main_frame()
    try:
        frame.show()
        qt_application.processEvents()

        panels = frame.navigationInterface.findChildren(NavigationPanel)
        assert panels
        shell_surfaces = (
            frame.titleBar,
            frame.navigationInterface,
            *panels,
        )

        for theme in ("Light", "Dark"):
            BaseStyles.switch_theme(theme)
            qt_application.processEvents()
            expected = BaseStyles.color("WINDOW_BG").lower()
            assert all(
                surface.autoFillBackground() == (not frame._has_translucent_chrome())
                for surface in shell_surfaces
            )
            assert all(
                surface.palette().window().color().name() == expected
                for surface in shell_surfaces
            )
    finally:
        BaseStyles.switch_theme(original_theme)
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()


def test_light_theme_is_applied_after_mica_first_show(qt_application):
    """首次 show 再应用 Mica 后，浅色标题栏和导航壳层不能退回深色。"""

    original_theme = BaseStyles.current_theme()
    BaseStyles.switch_theme("Light")
    frame = build_main_frame()
    try:
        frame.show()
        qt_application.processEvents()

        expected = BaseStyles.color("WINDOW_BG").lower()
        assert frame.titleBar.palette().window().color().name() == expected
        assert frame.navigationInterface.palette().window().color().name() == expected
    finally:
        BaseStyles.switch_theme(original_theme)
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()


def test_navigation_and_workspace_selection_feedback_is_immediate(qt_application):
    """一级功能入口同步内容与语义路由，物理宿主继续复用。"""

    frame = build_main_frame()
    try:
        pages = {
            "devices": frame._devices_page,
            "apps": frame._apps_page,
            "system": frame._system_page,
        }
        assert len({page.objectName() for page in pages.values()}) == 3
        for key, page in pages.items():
            frame._on_nav_requested(key)
            assert frame.stackedWidget.currentWidget() is page
            assert frame.navigationInterface.panel.currentItem().property(
                "routeKey"
            ) == page.objectName()

        frame._on_nav_requested("remote")
        assert frame.stackedWidget.currentWidget() is frame._devices_page
        assert frame._devices_page.current_route.feature == "overview"
        assert frame.navigationInterface.panel.currentItem().property("routeKey") == (
            frame._workspace_navigation_keys[("devices", "overview")]
        )

        packages_key = frame._workspace_navigation_keys[("apps", "manager")]
        frame.navigationInterface.widget(packages_key).click()
        media_key = frame._workspace_navigation_keys[("apps", "media")]
        frame.navigationInterface.widget(media_key).click()
        assert frame.stackedWidget.currentWidget() is frame._apps_page
        assert frame._apps_page.current_route.feature == "media"
        assert frame.navigationInterface.panel.currentItem().property(
            "routeKey"
        ) == media_key

        overview_key = frame._workspace_navigation_keys[("apps", "overview")]
        frame.navigationInterface.widget(overview_key).click()
        assert frame.stackedWidget.currentWidget() is frame._apps_page
        assert frame._apps_page.current_route.feature == "overview"
        assert frame.navigationInterface.panel.currentItem().property("routeKey") == (
            overview_key
        )

        frame._on_nav_requested("settings")
        assert frame.navigationInterface.panel.currentItem().property("routeKey") == (
            frame._settings_page.objectName()
        )
    finally:
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()


def test_workspace_overviews_expose_task_categories(qt_application):
    """八个业务入口唯一登记在左栏，三个宿主不再展示区内功能选择器。"""

    frame = build_main_frame()
    try:
        expected_panels = (
            (frame.left_panel._apps_tab, ("daily",)),
            (
                frame.left_panel._advanced_tab,
                ("commands",),
            ),
        )
        for panel, keys in expected_panels:
            assert panel is not None
            assert panel.category_stack.category_keys == keys
            assert panel.category_stack.stack.count() == len(keys)
            assert panel.category_stack.stack.currentWidget() is panel.category_stack.page(
                keys[0]
            )
            assert panel.panel_header.isHidden()
            assert panel.category_stack.pivot.isHidden()
            assert panel.category_stack.combo.isHidden()

        expected_navigation = {
            "devices": ("overview", "files"),
            "apps": (
                "overview",
                "manager",
                "media",
            ),
            "system": (
                "overview",
                "logcat",
                "performance",
            ),
        }
        route_keys = []
        for section, features in expected_navigation.items():
            host = frame._workspace_feature_hosts[section]
            assert tuple(item.feature for item in host.navigation_items()) == features
            assert host.feature_selector.isHidden()
            assert host.feature_combo.isHidden()
            assert host.feature_pivot.isHidden()
            for feature in features:
                route_key = frame._workspace_navigation_keys[(section, feature)]
                route_keys.append(route_key)
                item = frame.navigationInterface.widget(route_key)
                assert item is not None
                assert item.isSelectable is True
                assert item.treeParent is None
                assert not item.property("parentRouteKey")

        assert len(route_keys) == len(set(route_keys))
        assert all(frame.navigationInterface.widget(key) is not None for key in route_keys)
        assert all(
            f"workspace-group:{section}" not in frame.navigationInterface.panel.items
            for section in expected_navigation
        )
        assert len(route_keys) == 8
        assert "remotePage" not in frame.navigationInterface.panel.items
        assert len(frame._workspace_pages) == 3
        assert frame.stackedWidget.count() == 6
    finally:
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()


def test_programmatic_workspace_route_selects_native_navigation_item(qt_application):
    frame = build_main_frame()
    try:
        frame.show()
        assert frame._open_workspace_feature("system", "connectivity") is True

        route_key = frame._system_page.objectName()
        assert frame.stackedWidget.currentWidget() is frame._system_page
        assert frame._system_page.current_route == WorkspaceRoute(
            "system",
            "overview",
        )
        assert frame.navigationInterface.panel.currentItem().property(
            "routeKey"
        ) == route_key
        assert frame.navigationInterface.panel.currentItem() is (
            frame.navigationInterface.widget(route_key)
        )
        assert frame._workspace_feature_hosts["system"].feature_selector.isHidden()
        assert frame._system_page.accessibleName() == "系统工具"
        assert "设备配置" in frame._system_page.accessibleDescription()
    finally:
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()


def test_inline_device_selector_preserves_route_and_ignores_ambiguous_resume(qt_application):
    """页内设备选择不改变当前路由，多选和隐藏宿主信号不能夺走待打开意图。"""

    frame = build_main_frame()
    try:
        frame.show()
        assert frame._open_workspace_feature("apps", "manager")
        host = frame._workspace_feature_hosts["apps"]
        pending = host.pending_route
        assert pending is not None
        location = frame._current_navigation_location
        frame._global_device_bar.open_picker()
        assert frame._global_device_bar._picker is not None
        assert frame._global_device_bar.is_selector_expanded
        assert not frame._global_device_bar._picker.isWindow()
        assert frame.stackedWidget.currentWidget() is frame._apps_page
        assert frame._current_navigation_location == location

        frame._on_devices_updated(["device-1", "device-2"])
        # 多选快照从设备列表广播；当前 manager 的展开列表本身只允许单选。
        frame.left_panel._devices_tab.set_selected_devices(["device-1", "device-2"])
        frame._on_workspace_route_changed(WorkspaceRoute("system", "overview"))
        assert host.pending_route == pending
        assert host.stack.currentWidget() is host.no_device_page
        assert frame.stackedWidget.currentWidget() is frame._apps_page
        assert frame._current_navigation_location == location

        frame._on_nav_requested("tasks")
        assert not frame._global_device_bar.is_selector_expanded
        assert host.pending_route == pending
        frame.navigationInterface.widget("appManagerPage").click()
        assert frame.stackedWidget.currentWidget() is frame._apps_page
        assert frame._apps_page.current_route.feature == "manager"
        assert host.pending_route == pending

        from gui.features.app_manager import AppManagerPage

        with patch.object(AppManagerPage, "_load_apps"):
            frame._global_device_bar.selection_requested.emit(["device-1"])
        assert host.pending_route is None
        assert frame.stackedWidget.currentWidget() is frame._apps_page
        assert frame._apps_page.current_route == WorkspaceRoute(
            "apps",
            "manager",
            "device-1",
        )

        frame.navigationInterface.widget("homePage").click()
        assert frame.stackedWidget.currentWidget() is frame._home_page
    finally:
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()


def test_narrow_workspace_exposes_distinct_function_and_device_controls(qt_application):
    adapter = _FakeScreenAdapter(_FakeScreen("narrow", QSize(720, 500)))
    frame = build_main_frame(screen_adapter=adapter)
    try:
        frame.show()
        host = frame._workspace_feature_hosts["system"]
        frame._on_devices_updated(["device-1"])
        frame.left_panel._devices_tab.set_selected_devices(["device-1"])
        assert frame._open_workspace_feature(
            "system",
            "performance",
            device_id="device-1",
        )
        qt_application.processEvents()

        visible_combos = [
            combo
            for combo in host.findChildren(ComboBox)
            if combo.isVisibleTo(host)
        ]
        assert host.feature_combo not in visible_combos
        assert host.feature_combo.isHidden()
        assert host.feature_pivot.isHidden()
        assert host.feature_selector.isHidden()
        assert host.session_toolbar.isHidden()
        assert frame.navigationInterface.panel.currentItem() is frame.navigationInterface.widget(
            frame._workspace_navigation_keys[("system", "performance")]
        )
        bar = frame._global_device_bar
        assert bar.target_row.isVisible()
        assert bar.targets_button.isVisible()
        assert bar.session_target.isHidden() and bar.session_combo.isHidden()
        bar.open_picker()
        qt_application.processEvents()
        picker = bar._picker
        assert picker is not None and picker.isVisible()
        assert not picker.close_button.isVisible()
        assert picker.device_list.accessibleName() == "操作设备多选列表"
        assert picker.device_list.count() == 1
        assert picker.device_list.item(0).data(Qt.ItemDataRole.UserRole) == "device-1"
        assert picker.device_list.item(0).checkState() == Qt.CheckState.Checked
    finally:
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()


def test_workspace_status_stays_visible_above_full_height_overview_content(qt_application):
    """共享设备栏承载状态，工作区内容不再为装饰标题预留空间。"""

    settings = _MainFrameSettings()
    settings.values.update(window_width=1120, window_height=640)
    frame = build_main_frame(
        screen_adapter=_FakeScreenAdapter(_FakeScreen("large", QSize(1920, 1080))),
        settings=settings,
    )
    try:
        frame.show()
        frame._on_devices_updated(["device-1"])
        assert frame._open_workspace_feature("apps", "overview") is True
        page = frame._apps_page
        host = frame._workspace_feature_hosts["apps"]
        wait_for_stable_geometry(qt_application, (page, host, host.overview))

        status = frame._global_device_bar.status_label
        assert status.isHidden()
        assert status.text() == "在线 1 台"
        assert status.text() in frame._global_device_bar.targets_button.accessibleDescription()
        assert frame._global_device_bar.session_hint.isHidden()
        assert host.session_toolbar.isHidden()
        assert page.body.geometry() == page.rect()
        wrapper = host.overview.body.widget()
        assert wrapper is not None and wrapper.layout() is not None
        content_left = wrapper.mapTo(
            page,
            QPoint(wrapper.layout().contentsRect().left(), 0),
        ).x()
        assert abs(content_left - 20) <= 2
        assert host.overview.body.geometry() == host.overview.rect()
    finally:
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()


def test_remote_workspace_uses_shared_multi_selection_and_keeps_running_targets(
    qt_application, monkeypatch,
):
    """空选择主动作定位行内列表，勾选变化不改写已有镜像目标。"""
    monkeypatch.setattr("models.device_store.DeviceStore.get_basic_devices_info", lambda: [])
    monkeypatch.setattr(
        "models.device_store.DeviceStore.get_full_devices_info", lambda _devices: [],
    )
    frame = build_main_frame()
    try:
        frame.show()
        host = frame._workspace_feature_hosts["devices"]
        frame._on_devices_updated(["device-1", "device-2"])

        assert frame._open_workspace_feature("devices", "remote") is True
        page = host.stack.currentWidget()
        assert page is not host.no_device_page
        assert frame.left_panel._scrcpy_tab is not None
        remote = frame.left_panel._scrcpy_tab
        start_scrcpy = Mock()
        monkeypatch.setattr(remote._scrcpy_controller, "_start_scrcpy", start_scrcpy)
        qt_application.processEvents()
        assert remote.selected_devices == []
        hub = frame._device_hub
        rows = {card.device_id: card for card in hub.device_cards}
        assert all(not row.remote_button.isEnabled() for row in rows.values())
        assert remote._mirror_session_controls.isHidden()

        bar = frame._global_device_bar
        assert not bar.is_selector_expanded
        remote._start_scrcpy()
        qt_application.processEvents()
        assert not bar.is_selector_expanded
        assert frame.focusWidget() is rows["device-1"].selection
        assert remote.selected_devices == []
        start_scrcpy.assert_not_called()
        for row in rows.values():
            row.selection.click()
        assert remote.selected_devices == ["device-1", "device-2"]
        assert all(row.remote_button.isVisibleTo(page) and row.remote_button.isEnabled()
                   for row in rows.values())
        assert remote._mirror_session_controls.isHidden()
        remote._start_scrcpy()
        start_scrcpy.assert_called_once_with()
        start_scrcpy.reset_mock()
        assert bar.session_hint.isHidden()
        assert bar.device_label("device-1") != "device-1"

        remote._session_devices = ("device-1",)
        remote._set_session_state(remote._SESSION_RUNNING)
        assert remote.btn_stop.isEnabled()
        assert not remote.parameter_dials["fps"].isEnabled()
        assert not host.is_device_selection_locked()
        for row in rows.values():
            row.selection.click()
        assert remote.selected_devices == []
        assert remote.get_remote_session_devices() == ["device-1"]
        assert remote.btn_stop.isEnabled()
        for row in rows.values():
            row.selection.click()
        assert remote.selected_devices == ["device-1", "device-2"]
        assert remote.get_remote_session_devices() == ["device-1"]
        assert host.stack.currentWidget() is page

        remote._session_devices = ()
        remote._set_session_state(remote._SESSION_IDLE)
        assert remote.parameter_dials["fps"].isEnabled()
        frame._on_devices_updated([])
        assert remote.selected_devices == []
        assert not remote.btn_stop.isEnabled()
        assert remote._mirror_session_controls.isHidden()
        bar.collapse_selector()
        assert not bar.is_selector_expanded
        remote._start_scrcpy()
        qt_application.processEvents()
        assert not bar.is_selector_expanded
        assert hub.isVisibleTo(frame)
        assert not hub.device_cards
        assert frame.focusWidget() is hub.connect_button
        start_scrcpy.assert_not_called()
        assert host.stack.currentWidget() is page
    finally:
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()


def test_workspace_page_switches_pause_only_the_previous_feature_host(qt_application):
    """跨主页面切换只停用前一领域，并且每个目标页只激活一次。"""

    frame = build_main_frame()
    try:
        with (
            patch.object(
                frame._devices_page,
                "activate",
                wraps=frame._devices_page.activate,
            ) as activate_devices,
            patch.object(
                frame._devices_page,
                "deactivate",
                wraps=frame._devices_page.deactivate,
            ) as deactivate_devices,
            patch.object(
                frame._apps_page,
                "activate",
                wraps=frame._apps_page.activate,
            ) as activate_apps,
            patch.object(
                frame._apps_page,
                "deactivate",
                wraps=frame._apps_page.deactivate,
            ) as deactivate_apps,
        ):
            frame._on_nav_requested("devices")
            frame._on_nav_requested("apps")
            frame._on_nav_requested("settings")

        activate_devices.assert_called_once_with()
        deactivate_devices.assert_called_once_with("top_level_navigation")
        activate_apps.assert_called_once_with()
        deactivate_apps.assert_called_once_with("top_level_navigation")
    finally:
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()


def test_no_device_feature_resumes_inline_after_device_selection(qt_application):
    """空态选择设备后恢复原功能，且只创建主窗口内的稳定会话。"""

    from gui.features.app_manager import AppManagerPage

    frame = build_main_frame()
    try:
        frame.show()
        assert frame._open_workspace_feature("apps", "manager") is True
        apps_host = frame._workspace_feature_hosts["apps"]
        assert apps_host.stack.currentWidget() is apps_host.no_device_page
        pending = apps_host.pending_route
        assert pending is not None

        frame._global_device_bar.open_picker()
        assert frame._global_device_bar._picker is not None
        assert apps_host.pending_route == pending
        assert frame.stackedWidget.currentWidget() is frame._apps_page

        frame._on_devices_updated(["device-1", "device-2"])
        with patch.object(AppManagerPage, "_load_apps"):
            frame._global_device_bar.selection_requested.emit(["device-1"])

        page = apps_host.stack.currentWidget()
        assert isinstance(page, AppManagerPage)
        assert page.device_ip == "device-1"
        assert page.isWindow() is False
        assert frame._apps_page.current_route == WorkspaceRoute(
            "apps",
            "manager",
            "device-1",
        )
        assert apps_host.pending_route is None
    finally:
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()


def test_app_manager_fits_inside_small_workspace_page(qt_application):
    """App Manager 在 720×420 中保留完整内容并可滚动到底部。"""

    from gui.features.app_manager import AppManagerPage

    adapter = _FakeScreenAdapter(_FakeScreen("small", QSize(720, 420)))
    frame = build_main_frame(screen_adapter=adapter)
    try:
        frame.show()
        host = frame._workspace_feature_hosts["apps"]
        host.set_device_context(["device-1"], ["device-1"])
        with patch.object(AppManagerPage, "_load_apps"):
            assert frame._open_workspace_feature(
                "apps",
                "manager",
                device_id="device-1",
            )
        qt_application.processEvents()

        page = host.stack.currentWidget()
        assert isinstance(page, AppManagerPage)
        viewport = host.content_scroll.viewport()
        wait_for_stable_geometry(
            qt_application, (frame, viewport, host.stack, page, page._master_panel),
        )
        assert page.minimumSize() == QSize(0, 0)
        assert page.geometry() == host.stack.rect()
        content_minimum = page.workspace_content_minimum_size()
        assert page.width() >= content_minimum.width()
        assert page.height() >= content_minimum.height()
        scroll_bar = host.content_scroll.verticalScrollBar()
        # 平台字体决定实际内容高度；完整容纳时不应凭固定屏幕尺寸要求滚动。
        assert scroll_bar.maximum() == max(0, page.height() - viewport.height())

        layout = page._master_panel.layout()
        visible_rects = sorted(
            (
                layout.itemAt(index).geometry()
                for index in range(layout.count())
                if not layout.itemAt(index).isEmpty()
            ),
            key=lambda rect: rect.top(),
        )
        assert all(rect.width() > 0 and rect.height() > 0 for rect in visible_rects)
        assert all(
            current.bottom() < following.top()
            for current, following in zip(visible_rects, visible_rects[1:])
        )
        assert_scroll_target_reachable(host.content_scroll, page.status_bar)
        # 再制造确定溢出，仍严格验证外层滚动和底部状态可达，不能只覆盖无滚条分支。
        host.content_scroll.setFixedHeight(max(1, content_minimum.height() - 40))
        wait_for_stable_geometry(qt_application, (viewport, host.stack, page, page._master_panel))
        assert viewport.height() < content_minimum.height()
        assert scroll_bar.maximum() == page.height() - viewport.height() > 0
        assert_scroll_target_reachable(host.content_scroll, page.status_bar)
        assert frame.minimumSizeHint().width() <= 720
        assert frame.minimumSizeHint().height() <= 420
    finally:
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()


def test_all_embedded_feature_pages_remain_reachable_on_short_workspace(qt_application):
    """所有深层功能页都由同一宿主滚动契约承载，不裁切底部动作。"""

    from gui.dialogs.file_explorer import FileExplorerPage
    from gui.features.app_manager import AppManagerPage

    adapter = _FakeScreenAdapter(_FakeScreen("small", QSize(720, 420)))
    frame = build_main_frame(screen_adapter=adapter)
    try:
        frame.show()
        targets = (
            ("devices", "files", "status_bar", True),
            ("apps", "manager", "status_bar", True),
            ("apps", "media", "_details_bar", False),
            ("system", "logcat", "status_bar", True),
            ("system", "performance", "start_btn", True),
        )
        with (
            patch.object(AppManagerPage, "_load_apps"),
            patch.object(FileExplorerPage, "_refresh"),
        ):
            for section, feature, target_name, requires_device in targets:
                host = frame._workspace_feature_hosts[section]
                if requires_device:
                    host.set_device_context(["device-1"], ["device-1"])
                assert frame._open_workspace_feature(
                    section,
                    feature,
                    device_id="device-1" if requires_device else "",
                )
                qt_application.processEvents()
                qt_application.processEvents()

                page = host.stack.currentWidget()
                if feature == "media":
                    # 元数据按实际宽度异步重排，滚动边界必须在尺寸收敛后取样。
                    wait_for_stable_geometry(qt_application, (
                        frame, host.content_scroll.viewport(), page, page._details_bar,
                    ))
                provider = getattr(page, "workspace_content_minimum_size", None)
                minimum = provider() if callable(provider) else page.minimumSizeHint()
                minimum = minimum.expandedTo(page.minimumSize())
                assert page.width() >= max(0, minimum.width())
                assert page.height() >= max(0, minimum.height())
                # 紧凑工具栏可能已在短屏完整容纳；滚动范围必须对应当前页真实高度。
                expected_range = max(0, page.height() - host.content_scroll.viewport().height())
                assert abs(host.content_scroll.verticalScrollBar().maximum() - expected_range) <= 2

                if feature == "performance":
                    assert page._config_scroll.isHidden()
                    assert not page._config_scroll.isVisibleTo(page)
                    assert host.close_session_button.isHidden()
                    bar = frame._global_device_bar
                    bar.open_picker()
                    qt_application.processEvents()
                    picker = bar._picker
                    assert picker is not None and picker.isVisible()
                    assert not picker.close_button.isVisible()
                    bar.dismiss_popups()
                    assert page.stop_btn.isVisibleTo(page)

                target = getattr(page, target_name)
                assert page.rect().contains(mapped_rect(target, page))
                assert_scroll_target_reachable(host.content_scroll, target)
    finally:
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()


def test_logcat_route_injects_mainframe_owned_services(qt_application):
    """真实 Workspace factory 必须把主窗口资源注入 Logcat 页面。"""

    from gui.features.logcat import LiveLogcatPage

    frame = build_main_frame()
    try:
        frame.show()
        host = frame._workspace_feature_hosts["system"]
        host.set_device_context(["device-1"], ["device-1"])

        assert frame._open_workspace_feature(
            "system",
            "logcat",
            device_id="device-1",
        ) is True

        page = host.stack.currentWidget()
        assert isinstance(page, LiveLogcatPage)
        assert page.device_ip == "device-1"
        assert page._task_supervisor is frame.task_supervisor
        assert page._log_service is frame.log_service
        with patch.object(frame.left_panel, "signals") as signals:
            for button, signal in zip(page.report_buttons, (
                signals.capture_bugreport_requested, signals.pull_anr_file_requested,
                signals.retrieve_logs_requested, signals.cleanup_logs_requested,
            ), strict=True):
                button.click()
                if button.action().data() == "cleanup":
                    signal.emit.assert_not_called()
                    button.click()
                signal.emit.assert_called_once_with(["device-1"])
    finally:
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()


def test_screenshot_batch_updates_inline_media_without_stealing_navigation(
    qt_application,
    tmp_path,
    monkeypatch,
):
    """后台截图更新结果页，但用户主动查看前不抢走当前顶层页面。"""

    from PySide6.QtGui import QPixmap

    from controllers.action_catalog import ACTION_SIGNALS
    from controllers.signals import ADBControllerSignals
    from gui import main_frame as main_frame_module
    from gui.features.media import ScreenshotPage
    from services.tasks.action_results import capture_action_job

    notices, page_notices = [], []
    monkeypatch.setattr(
        main_frame_module, "show_toast",
        lambda *args, **kwargs: page_notices.append((args, kwargs)),
    )
    monkeypatch.setattr(
        "gui.action_feedback.show_toast",
        lambda *args, **kwargs: notices.append((args, kwargs)),
    )
    image_paths = []
    for name in ("first.png", "second.png", "third.png"):
        path = tmp_path / name
        pixmap = QPixmap(8, 8)
        pixmap.fill(Qt.GlobalColor.blue)
        assert pixmap.save(str(path))
        image_paths.append(str(path))

    controller = Mock()
    controller.signals = ADBControllerSignals()
    frame = build_main_frame(controller=controller)

    def finish_batch(paths):
        jobs = []
        frame._action_feedback.dispatch(
            ACTION_SIGNALS["screenshot_requested"],
            lambda devices: jobs.append(capture_action_job("screenshot_async", devices[0])),
            (["demo-device"],),
        )
        controller.signals.screenshot_batch_ready.emit(paths)
        controller.action_results.complete(
            jobs[0], {"success": True, "available_artifacts": paths},
        )
        return jobs[0].request_id

    try:
        frame.show()
        top_levels = set(qt_application.topLevelWidgets())
        current_page = frame.stackedWidget.currentWidget()
        first_request = finish_batch(image_paths[:2])
        assert frame._task_feedback.notice is None

        host = frame._workspace_feature_hosts["apps"]
        page = next(
            page
            for key, page in zip(host.registry.keys(), host.registry.pages(), strict=True)
            if key.feature == "media"
        )
        assert isinstance(page, ScreenshotPage)
        assert page.isWindow() is False
        assert page.image_paths == tuple(image_paths[:2])
        assert page._device_tools is frame.left_panel.app_panel.text_screen_tools
        assert frame.stackedWidget.currentWidget() is current_page
        assert set(qt_application.topLevelWidgets()) == top_levels

        latest_request = finish_batch(image_paths[1:])
        assert page.image_paths == tuple(image_paths)
        assert frame.stackedWidget.currentWidget() is current_page
        assert page_notices == []
        assert notices == []
        assert frame._task_feedback.notice is None
        assert first_request != latest_request
        for request in (first_request, latest_request):
            assert frame._task_page.detail_row(f"action:{request}").state == "成功"
        frame._action_feedback.open_task(latest_request)
        assert frame._task_page.table.expanded_key == f"action:{latest_request}"
        assert frame._task_page.selected_key == f"action:{latest_request}"
        assert frame.stackedWidget.currentWidget() is frame._tasks_page
        assert frame._task_page.action_results._selected == latest_request
        assert frame._task_page.action_results.artifacts.count() == 2
        frame._task_feedback.dismiss()
        assert frame._open_workspace_feature("apps", "media")
        assert host.stack.currentWidget() is page
        frame._on_screenshot_batch_ready(image_paths)
        assert page.image_paths == tuple(image_paths)
        assert notices == []
        assert page_notices == []
        assert frame._task_feedback.notice is None
    finally:
        controller.action_results.close()
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()


def test_screenshot_batch_preserves_pending_device_route(qt_application, tmp_path):
    """截图后台完成时，不覆盖等待设备选择后恢复的目标功能。"""

    from PySide6.QtGui import QPixmap

    image_path = tmp_path / "pending-route.png"
    pixmap = QPixmap(8, 8)
    pixmap.fill(Qt.GlobalColor.blue)
    assert pixmap.save(str(image_path))
    pending = WorkspaceRoute(
        "system",
        "logcat",
        payload={"package_name": "com.example.app"},
    )

    frame = build_main_frame()
    try:
        frame.show()
        frame._on_nav_requested(pending)
        host = frame._workspace_feature_hosts["system"]
        frame._global_device_bar.open_picker()
        assert frame._global_device_bar._picker is not None
        current_route = frame._system_page.current_route
        location = frame._current_navigation_location

        frame._on_screenshot_batch_ready([str(image_path)])

        assert host.pending_route == pending
        assert host.stack.currentWidget() is host.no_device_page
        assert frame.stackedWidget.currentWidget() is frame._system_page
        assert frame._system_page.current_route == current_route
        assert frame._current_navigation_location == location
        assert current_route.section == "system"
        assert current_route.feature == "logcat"
    finally:
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()


def test_settings_contains_inline_about_panel(qt_application):
    frame = build_main_frame()
    try:
        frame.show()
        frame._on_nav_requested("settings")

        assert frame._settings_page.about_panel.isVisibleTo(frame._settings_page)
        assert "ADBLab" in frame._settings_page.about_panel.title_label.text()
    finally:
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()


@contextmanager
def _sidebar_window(width=900):
    """每个场景使用独立主窗，退出时解除屏幕监听并关闭窗口。"""
    settings = _MainFrameSettings()
    settings.values.update(window_width=width, window_height=600)
    frame = build_main_frame(
        screen_adapter=_FakeScreenAdapter(_FakeScreen("large", QSize(1920, 1080))),
        settings=settings,
    )
    try:
        frame.show()
        yield frame
    finally:
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()


def _check_sidebar_visibility(frame, qt_application):
    """隐藏和恢复整列时，当前页、选中项和原有占宽都应保留。"""
    navigation = frame.navigationInterface
    panel = navigation.panel
    toggle = panel.returnButton
    page = frame.stackedWidget.currentWidget()
    item = panel.currentItem()
    mode, width = panel.displayMode, navigation.width()
    center = toggle.mapTo(frame, toggle.rect().center())
    assert frame.childAt(center) is toggle
    assert toggle.accessibleName() == toggle.toolTip() == "收起侧栏"
    icon = toggle.icon().pixmap(32, 32).toImage()

    QTest.mouseClick(toggle, Qt.MouseButton.LeftButton)
    wait_until(qt_application, lambda: frame._content_surface.x() == 0)
    assert frame._content_surface.width() == frame.width()
    assert not navigation.isVisible() and not panel.isVisible() and not panel.menuButton.isVisible()
    assert frame.childAt(center) is toggle
    assert toggle.accessibleName() == toggle.toolTip() == "展开侧栏"
    assert toggle.icon().pixmap(32, 32).toImage() != icon
    assert frame.stackedWidget.currentWidget() is page and panel.currentItem() is item

    QTest.keyClick(toggle, Qt.Key.Key_Space)
    wait_until(qt_application, lambda: (
        panel.isVisible() and panel.displayMode == mode and frame._content_surface.x() == width
        and panel.expandAni.state() == QAbstractAnimation.State.Stopped
    ))
    assert panel.menuButton.isVisible() and frame.childAt(center) is toggle
    assert toggle.accessibleName() == toggle.toolTip() == "收起侧栏"
    assert frame.stackedWidget.currentWidget() is page and panel.currentItem() is item


def test_title_button_hides_whole_sidebar_without_changing_page(qt_application):
    """顶部开关与三横线分开，切换显隐不能回退到上一功能。"""
    with _sidebar_window() as frame:
        nav = frame.navigationInterface
        panel = nav.panel
        toggle = panel.returnButton
        assert toggle.mapTo(frame, toggle.rect().center()).y() < frame.titleBar.height()
        assert panel.menuButton.mapTo(frame, QPoint()).y() >= frame.titleBar.height()
        assert frame._open_workspace_feature("apps", "packages")
        assert frame._open_workspace_feature("apps", "monkey")
        QTest.mouseClick(toggle, Qt.MouseButton.RightButton)
        assert nav.isVisible() and panel.displayMode == NavigationDisplayMode.COMPACT
        _check_sidebar_visibility(frame, qt_application)
        assert frame.stackedWidget.currentWidget() is frame._apps_page
        assert frame._apps_page.current_route.feature == "overview"
        assert panel.currentItem() is nav.widget("appsPage")
        nav.widget("appManagerPage").click()
        assert frame._apps_page.current_route.feature == "manager"
        nav.widget("homePage").click()
        assert frame.stackedWidget.currentWidget() is frame._home_page and toggle.isEnabled()


def test_navigation_route_click_keeps_sidebar_during_expand_animation(qt_application):
    """展开中切到任务页，显隐侧栏不能重启已离开的业务页。"""
    with _sidebar_window() as frame:
        nav = frame.navigationInterface
        panel = nav.panel
        assert frame._open_workspace_feature("apps", "packages")
        assert frame._apps_page._active
        QTest.mouseClick(panel.menuButton, Qt.MouseButton.LeftButton)
        assert panel.expandAni.state() == QAbstractAnimation.State.Running
        nav.widget("tasksPage").click()
        assert frame.stackedWidget.currentWidget() is frame._tasks_page
        assert panel.currentItem() is nav.widget("tasksPage")
        wait_until(
            qt_application, lambda: panel.expandAni.state() == QAbstractAnimation.State.Stopped,
        )
        assert panel.displayMode == NavigationDisplayMode.EXPAND
        assert frame._content_surface.x() == panel.width() == panel.expandWidth
        assert not frame._apps_page._active
        _check_sidebar_visibility(frame, qt_application)
        assert not frame._apps_page._active
        assert frame._apps_page.current_route.feature == "manager"
        nav.widget("appManagerPage").click()
        wait_until(qt_application, lambda: frame.stackedWidget.currentWidget() is frame._apps_page)
        assert frame._apps_page._active and frame._apps_page.current_route.feature == "manager"
        assert panel.currentItem() is nav.widget("appManagerPage")
        assert frame._workspace_feature_hosts["apps"].feature_selector.isHidden()


def test_narrow_navigation_pushes_content_and_reveals_the_active_flat_route(qt_application):
    """贴边时正文只在终点重新排版，跨过宽窗断点后仍保留手动选择。"""
    with _sidebar_window() as frame:
        frame.move(frame.screen().availableGeometry().topLeft())
        nav = frame.navigationInterface
        panel = nav.panel
        assert frame._open_workspace_feature("apps", "packages")
        wait_for_stable_geometry(qt_application, frame._apps_page)
        page_width = frame._apps_page.width()
        assert panel.displayMode == NavigationDisplayMode.COMPACT
        compact_width = panel.width()
        panel.menuButton.click()
        assert frame.width() == 900
        for index, width in enumerate((900, 1120, 900)):
            if index:
                frame.resize(width, 640)
            wait_until(qt_application, lambda: (
                panel.expandAni.state() == QAbstractAnimation.State.Stopped
                and frame._content_surface.x() == panel.expandWidth
            ))
            assert panel.displayMode == NavigationDisplayMode.EXPAND and panel.parentWidget() is nav
            assert panel.width() == panel.expandWidth == 152
            assert frame.width() == width
            assert frame._content_surface.width() == width - panel.width()
            assert nav.widget("appManagerPage").isVisibleTo(panel)
            if width == 900:
                assert frame._apps_page.width() == page_width - (panel.width() - compact_width)


class _ContentResizes(QObject):
    """采样真正交给正文的宽度，捕捉一次事件循环内多余的中间布局。"""

    def __init__(self, widget):
        super().__init__(widget)
        self.widths = []
        widget.installEventFilter(self)

    def eventFilter(self, watched, event):  # noqa: N802
        if event.type() == QEvent.Type.Resize:
            self.widths.append(event.size().width())
        return False


def _navigation_steps(frame, app):
    """逐帧操作实际菜单按钮，确保方向反转和动画尾沿都受原生布局驱动。"""
    panel = frame.navigationInterface.panel
    panel.menuButton.click()
    animation = panel.expandAni
    assert animation.state() == QAbstractAnimation.State.Running
    animation.pause()
    for progress in (0, 15, 40, 65, 85, 99):
        animation.setCurrentTime(animation.duration() * progress // 100)
        app.processEvents()
        yield panel.width()
    animation.resume()
    animation.setCurrentTime(animation.duration())
    wait_for_stable_geometry(app, (frame, panel, frame.stackedWidget))
    yield panel.width()


def _space_for_navigation(frame):
    panel = frame.navigationInterface.panel
    extra = panel.expandWidth - panel.width()
    area = frame.screen().availableGeometry()
    return (
        QApplication.platformName() != "windows"
        and not QApplication.platformName().startswith("wayland")
        and area.contains(frame.frameGeometry().adjusted(-extra, 0, 0, 0))
    )


def test_windows_navigation_keeps_outer_frame_fixed_even_with_left_space(
    qt_application, monkeypatch,
):
    """模拟 Windows 平台决策，展开与收起途中都不能反复调整原生主窗。"""
    with _sidebar_window() as frame:
        frame.move(frame.screen().availableGeometry().topLeft() + QPoint(180, 35))
        wait_for_stable_geometry(qt_application, frame)
        monkeypatch.setattr(QApplication, "platformName", staticmethod(lambda: "windows"))
        original = frame.geometry()
        outer = _ContentResizes(frame)
        content = _ContentResizes(frame.stackedWidget)
        for _ in range(2):
            content.widths.clear()
            for width in _navigation_steps(frame, qt_application):
                assert frame.geometry() == original
                assert frame._content_surface.x() == width
            assert not outer.widths
            assert len(set(content.widths)) <= 1
            assert frame.stackedWidget.width() == original.width() - width
            assert frame._content_layout.isEnabled()


def test_navigation_at_screen_edge_keeps_visible_content_to_the_right(qt_application):
    """贴屏时正文应从左栏连续铺到右侧，尾沿也不能突然把整页变暗。"""
    with _sidebar_window() as frame:
        frame.move(frame.screen().availableGeometry().topLeft())
        surface = frame._content_surface
        strip = QWidget(surface)
        strip.setFixedHeight(32)
        strip.setStyleSheet("background: #df2056")
        frame._content_layout.insertWidget(0, strip)
        strip.show()
        wait_for_stable_geometry(qt_application, (frame, strip))
        for _ in range(2):
            for width in _navigation_steps(frame, qt_application):
                assert surface.x() == width
                image = surface.grab().toImage()
                ratio = image.devicePixelRatio()
                for x in (16, surface.width() - 16):
                    pixel = image.pixelColor(round(x * ratio), round(16 * ratio))
                    assert pixel.name() == "#df2056", (width, x, pixel.name())
                assert not frame._page_transition.effect.isEnabled()
            assert strip.width() == surface.width()


def test_navigation_theme_change_cannot_leave_a_stale_preview(qt_application, monkeypatch):
    """变换主题立即看到新颜色，切换之前的临时画面也不能把点击交给底下的按钮。"""
    settings = _MainFrameSettings()
    with _sidebar_window() as frame:
        monkeypatch.setattr(AppSettings, "instance", classmethod(lambda cls: settings))
        frame.move(frame.screen().availableGeometry().topLeft())
        surface = frame._content_surface
        button = QPushButton(surface)
        button.setFixedHeight(60)
        button.setStyleSheet("background: #df2056; border: none")
        frame._content_layout.insertWidget(0, button)
        button.show()
        wait_for_stable_geometry(qt_application, (frame, button))
        panel = frame.navigationInterface.panel
        panel.menuButton.click()
        animation = panel.expandAni
        animation.pause()
        animation.setCurrentTime(65)
        qt_application.processEvents()
        center = button.mapTo(surface, button.rect().center())
        if not frame._content_layout.isEnabled():
            assert surface.childAt(center) is not button
        button.setStyleSheet("background: #287ed0; border: none")
        frame._on_theme_changed("Dark")
        qt_application.processEvents()
        assert frame._content_layout.isEnabled()
        assert surface.childAt(center) is button
        image = surface.grab().toImage()
        assert image.pixelColor(center * image.devicePixelRatio()).name() == "#287ed0"
        animation.resume()
        animation.setCurrentTime(animation.duration())
        wait_for_stable_geometry(qt_application, (frame, button))
        assert button.width() == surface.width()


def test_navigation_restore_can_arrive_before_the_window_geometry(qt_application, monkeypatch):
    """模拟系统先报告普通状态，再异步送还最大化前的尺寸。"""
    with _sidebar_window() as frame:
        frame.move(frame.screen().availableGeometry().topLeft() + QPoint(180, 35))
        wait_for_stable_geometry(qt_application, frame)
        original = frame.geometry()
        _set_navigation_from_menu(frame, qt_application, expanded=True)
        temporary = frame.geometry()
        with monkeypatch.context() as platform:
            platform.setattr(frame, "isMaximized", lambda: True)
            frame.resize(temporary.width() + 48, temporary.height() + 30)
            _set_navigation_from_menu(frame, qt_application, expanded=False)
        frame._release_navigation_width()
        frame.setGeometry(temporary)
        wait_for_stable_geometry(qt_application, (frame, frame.navigationInterface))
        assert frame.geometry() == original


@pytest.mark.parametrize("room", [True, False])
def test_navigation_keeps_reading_position_and_reflows_at_most_once(
    qt_application, monkeypatch, room,
):
    """左侧有余量则借用屏幕空间，贴边时保留窗口范围；往返不能累加宽度。"""
    settings = _MainFrameSettings()
    with _sidebar_window() as frame:
        monkeypatch.setattr(AppSettings, "instance", classmethod(lambda cls: settings))
        surface, page = frame._content_surface, frame._settings_page
        frame.switchTo(page)
        frame._page_transition.cancel()
        work = frame.screen().availableGeometry()
        frame.move(work.topLeft() + QPoint(180 if room else 0, 31))
        wait_for_stable_geometry(qt_application, (frame, surface, page))
        can_grow = _space_for_navigation(frame)
        panel = frame.navigationInterface.panel
        frame_rect = frame.geometry()
        content_start = surface.mapToGlobal(QPoint())
        original = surface.size()
        scroll = page.verticalScrollBar()
        scroll.setValue(250)
        position = scroll.value()
        assert position > 0
        monitor = _ContentResizes(frame.stackedWidget)
        for expanded in (True, False, True, False):
            monitor.widths.clear()
            for width in _navigation_steps(frame, qt_application):
                assert surface.x() == width
                assert surface.geometry().right() == frame.width() - 1
                if can_grow:
                    assert frame.geometry().right() == frame_rect.right()
                    assert surface.mapToGlobal(QPoint()) == content_start
                    assert surface.size() == original
                else:
                    assert frame.geometry() == frame_rect
            assert len(set(monitor.widths)) <= (0 if can_grow else 1), monitor.widths
            assert page.width() == frame.width() - panel.width()
            assert scroll.value() == position
            assert frame._content_layout.isEnabled()
            expected = panel.expandWidth if expanded else frame.NAVIGATION_COMPACT_WIDTH
            assert panel.width() == expected
            frame._flush_pending_layout_state()
            assert settings.values["window_width"] == frame_rect.width()
            if not expanded:
                assert frame.geometry() == frame_rect


def test_navigation_returns_only_the_width_it_used_after_font_or_height_change(
    qt_application, monkeypatch,
):
    """展开时改变字号和窗口高度，必须正确记住用户调整和原有正文宽度。"""
    settings = _MainFrameSettings()
    with _sidebar_window() as frame:
        monkeypatch.setattr(AppSettings, "instance", classmethod(lambda cls: settings))
        frame.move(frame.screen().availableGeometry().topLeft() + QPoint(180, 35))
        wait_for_stable_geometry(qt_application, frame)
        original = frame.geometry()
        can_grow = _space_for_navigation(frame)
        _set_navigation_from_menu(frame, qt_application, expanded=True)
        assert (frame.width() > original.width()) == can_grow
        frame._begin_user_resize_transaction()
        frame.resize(frame.width(), original.height() + 30)
        frame._finish_user_resize_transaction()
        assert settings.values["window_width"] == original.width()
        assert settings.values["window_height"] == original.height() + 30
        item = frame._navigation_widget(next(iter(frame._navigation_labels)))
        item.setText("应用列表与设备诊断工具管理")
        frame._sync_navigation_typography()
        wait_for_stable_geometry(qt_application, (frame, frame.navigationInterface))
        assert frame.navigationInterface.width() > frame.NAVIGATION_BASE_WIDTH
        _set_navigation_from_menu(frame, qt_application, expanded=False)
        assert frame.geometry() == original.adjusted(0, 0, 0, 30)


def test_navigation_does_not_undo_window_move_or_go_off_screen(qt_application):
    """展开时修改导航终点也不能越过工作区，手动移动后不得被动画拉回旧位置。"""
    with _sidebar_window() as frame:
        work = frame.screen().availableGeometry()
        frame.move(work.topLeft() + QPoint(115, 30))
        wait_for_stable_geometry(qt_application, frame)
        original = frame.geometry()
        panel = frame.navigationInterface.panel
        panel.menuButton.click()
        animation = panel.expandAni
        animation.pause()
        animation.setCurrentTime(25)
        item = frame._navigation_widget(next(iter(frame._navigation_labels)))
        item.setText("应用列表与设备诊断工具管理")
        frame._sync_navigation_typography()
        assert panel.expandWidth - frame.NAVIGATION_COMPACT_WIDTH > 115
        animation.setCurrentTime(135)
        qt_application.processEvents()
        assert frame.frameGeometry().left() >= work.left()
        frame.move(work.topLeft() + QPoint(26, 70))
        moved = frame.pos()
        animation.resume()
        animation.setCurrentTime(animation.duration())
        wait_for_stable_geometry(qt_application, (frame, panel))
        assert frame.pos() == moved
        _set_navigation_from_menu(frame, qt_application, expanded=False)
        assert frame.width() == original.width()
        assert frame.y() == moved.y()


def test_navigation_window_state_restores_the_original_edge(qt_application):
    """最小化不得吞掉借用宽度，最大化时收起后还原也不能重复向左移动。"""
    with _sidebar_window() as frame:
        frame.move(frame.screen().availableGeometry().topLeft() + QPoint(180, 35))
        wait_for_stable_geometry(qt_application, frame)
        original = frame.geometry()
        _set_navigation_from_menu(frame, qt_application, expanded=True)
        expanded = frame.geometry()
        frame.hide()
        frame.show()
        wait_for_stable_geometry(qt_application, frame)
        assert frame.geometry() == expanded
        frame.showMaximized()
        wait_until(qt_application, frame.isMaximized)
        _set_navigation_from_menu(frame, qt_application, expanded=False)
        frame.showNormal()
        wait_for_stable_geometry(qt_application, (frame, frame.navigationInterface))
        assert frame.geometry() == original
        _set_navigation_from_menu(frame, qt_application, expanded=True)
        assert frame.geometry() == expanded


def test_navigation_explicit_size_replaces_borrowed_width(qt_application, monkeypatch):
    """显式设置和当前临时宽度相等时，Qt 不产生 Resize 也要接受用户的新尺寸。"""
    settings = _MainFrameSettings()
    with _sidebar_window() as frame:
        monkeypatch.setattr(AppSettings, "instance", classmethod(lambda cls: settings))
        frame.move(frame.screen().availableGeometry().topLeft() + QPoint(180, 35))
        wait_for_stable_geometry(qt_application, frame)
        _set_navigation_from_menu(frame, qt_application, expanded=True)
        requested = frame.size()
        frame.apply_window_size(requested.width(), requested.height())
        _set_navigation_from_menu(frame, qt_application, expanded=False)
        assert frame.size() == requested
        frame._flush_pending_layout_state()
        assert settings.values["window_width"] == requested.width()


def test_navigation_hide_cancels_queued_reopen(qt_application):
    """整列隐藏时结束在途收起，不能在不可见时继续把主窗向外推。"""
    with _sidebar_window() as frame:
        frame.move(frame.screen().availableGeometry().topLeft() + QPoint(180, 35))
        wait_for_stable_geometry(qt_application, frame)
        panel = frame.navigationInterface.panel
        original = frame.geometry()
        _set_navigation_from_menu(frame, qt_application, expanded=True)
        panel.menuButton.click()
        panel.menuButton.click()
        panel.returnButton.click()
        assert frame.navigationInterface.isHidden()
        assert panel.expandAni.state() == QAbstractAnimation.State.Stopped
        wait_for_stable_geometry(qt_application, (frame, frame.stackedWidget))
        assert frame.geometry() == original
        assert frame._content_layout.isEnabled()
        panel.returnButton.click()
        wait_for_stable_geometry(qt_application, (frame, panel))
        assert panel.displayMode == NavigationDisplayMode.EXPAND


def test_navigation_moving_while_collapsing_preserves_new_right_edge(qt_application):
    """拖到新位置后继续收起，只归还未释放的宽度，不改变用户选择的右边缘。"""
    with _sidebar_window() as frame:
        frame.move(frame.screen().availableGeometry().topLeft() + QPoint(180, 35))
        wait_for_stable_geometry(qt_application, frame)
        original = frame.width()
        panel = frame.navigationInterface.panel
        _set_navigation_from_menu(frame, qt_application, expanded=True)
        panel.menuButton.click()
        animation = panel.expandAni
        animation.pause()
        animation.setCurrentTime(60)
        frame.move(frame.pos() + QPoint(10, 26))
        moved = frame.geometry().topRight()
        animation.resume()
        animation.setCurrentTime(animation.duration())
        wait_for_stable_geometry(qt_application, (frame, panel))
        assert frame.width() == original
        assert frame.geometry().topRight() == moved


def test_compact_navigation_exposes_flat_routes_without_tree_flyouts(qt_application):
    """图标栏入口不溢出，收窄和展开时均可切换功能。"""
    with _sidebar_window() as frame:
        nav = frame.navigationInterface
        panel = nav.panel
        wait_until(qt_application, lambda: panel.displayMode == NavigationDisplayMode.COMPACT)
        assert nav.width() == panel.width() == 42
        assert panel.returnButton.width() == panel.menuButton.width() == 40
        assert panel.returnButton.mapTo(frame, QPoint()).x() == 1
        items = [nav.widget(key) for key in frame._workspace_navigation_keys.values()]
        visible = [item for item in items if not item.visibleRegion().isEmpty()]
        assert visible
        for item in visible:
            rect = item.visibleRegion().boundingRect()
            assert 0 <= item.mapTo(panel, rect.topLeft()).x()
            assert item.mapTo(panel, rect.bottomRight()).x() < panel.width()
        assert not nav.widget("appsPage").property("parentRouteKey")
        nav.widget("appsPage").click()
        nav.widget("screenshotsPage").click()
        assert frame._apps_page.current_route.feature == "media"
        panel.menuButton.click()
        nav.widget("systemPage").click()
        wait_until(qt_application, lambda: panel.width() == panel.expandWidth)
        nav.widget("performancePage").click()
        assert frame._system_page.current_route.feature == "performance"


def test_navigation_hamburger_replays_click_received_during_collapse(qt_application):
    """展开时切页再快速收放，保留最后一次点击和选中项的位置。"""
    with _sidebar_window() as frame:
        nav = frame.navigationInterface
        panel = nav.panel
        assert frame._open_workspace_feature("apps", "packages")
        current = nav.widget("screenshotsPage")
        panel.menuButton.click()
        current.click()
        assert panel.displayMode == NavigationDisplayMode.EXPAND
        panel.menuButton.click()
        wait_until(qt_application, lambda: panel.displayMode == NavigationDisplayMode.COMPACT)
        assert panel.currentItem() is current and current.width() <= panel.expandWidth

        panel.menuButton.click()
        panel.menuButton.click()
        assert panel.expandAni.state() == QAbstractAnimation.State.Running
        panel.menuButton.click()
        wait_until(qt_application, lambda: (
            panel.displayMode == NavigationDisplayMode.EXPAND
            and panel.expandAni.state() == QAbstractAnimation.State.Stopped
        ))
        assert panel.currentItem() is current and current.isVisibleTo(panel)
        assert current.rect().right() < panel.expandWidth


def test_wide_workspace_opens_native_navigation_and_reveals_active_route(qt_application):
    """宽窗启动和继续拉宽都保留图标栏，手动展开后所有入口仍为一级路由。"""
    with _sidebar_window(1120) as frame:
        nav = frame.navigationInterface
        panel = nav.panel
        assert panel.displayMode == NavigationDisplayMode.COMPACT
        assert nav.width() == frame.NAVIGATION_COMPACT_WIDTH
        frame.resize(1320, frame.height())
        wait_until(qt_application, lambda: not frame._navigation_layout_timer.isActive())
        assert panel.displayMode == NavigationDisplayMode.COMPACT and panel.menuButton.isVisible()
        _set_navigation_from_menu(frame, qt_application, expanded=True)
        assert panel.displayMode == NavigationDisplayMode.EXPAND
        assert len(frame._workspace_navigation_page_keys) == 3
        assert set(frame._workspace_navigation_keys) == {
            ("devices", "overview"), ("devices", "files"), ("apps", "manager"),
            ("apps", "overview"), ("apps", "media"), ("system", "overview"),
            ("system", "logcat"), ("system", "performance"),
        }
        keys = [*frame._workspace_navigation_keys.values(), "homePage", "tasksPage", "settingsPage"]
        assert len(set(keys)) == len(keys) == 11
        assert frame.stackedWidget.count() == 6
        for key in keys:
            item = nav.widget(key)
            assert item is not None and item.isSelectable and item.treeParent is None
        assert frame._open_workspace_feature("apps", "packages")
        current = nav.widget("appManagerPage")
        assert current.isVisibleTo(panel.scrollArea.viewport())
        assert panel.currentItem() is current
        _check_sidebar_visibility(frame, qt_application)


def test_navigation_animation_keeps_device_transition_gate_closed_until_both_finish(
    qt_application,
):
    settings = _MainFrameSettings()
    settings.values.update(window_width=860, window_height=640)
    frame = build_main_frame(
        settings=settings,
        screen_adapter=_FakeScreenAdapter(_FakeScreen("navigation-gate", QSize(1600, 1000))),
    )
    try:
        frame.show()
        frame._on_connection_transition_changed(True)
        frame._expand_navigation_panel(use_animation=True)
        panel = frame.navigationInterface.panel
        assert panel.expandAni.state() == QAbstractAnimation.State.Running
        coordinator = frame.left_panel._responsive_coordinator
        frame._on_connection_transition_changed(False)
        assert coordinator._geometry_transition_active
        panel.expandAni.stop()
        wait_until(qt_application, lambda: not coordinator._geometry_transition_active)
    finally:
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()


def test_navigation_animation_stop_during_shutdown_does_not_restart_layout(qt_application):
    settings = _MainFrameSettings()
    settings.values.update(window_width=860, window_height=640)
    frame = build_main_frame(settings=settings)
    try:
        frame.show()
        frame._expand_navigation_panel(use_animation=True)
        animation = frame.navigationInterface.panel.expandAni
        assert animation.state() == QAbstractAnimation.State.Running
        frame._closing = True
        frame._prepare_ui_for_shutdown()
        timer = frame.left_panel._responsive_settle_timer
        assert not timer.isActive()
        animation.stop()
        assert not timer.isActive()
    finally:
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()


def test_short_navigation_scrolls_current_workspace_item_into_view(qt_application):
    """短窗口切换到领域末项时，选中入口不能留在左栏视口之外。"""

    settings = _MainFrameSettings()
    settings.values.update(window_width=1120, window_height=500)
    frame = build_main_frame(
        screen_adapter=_FakeScreenAdapter(_FakeScreen("large", QSize(1920, 1080))),
        settings=settings,
    )
    try:
        frame.show()
        panel = frame.navigationInterface.panel
        _set_navigation_from_menu(frame, qt_application, expanded=True)
        wait_until(
            qt_application,
            lambda: panel.displayMode == NavigationDisplayMode.EXPAND,
        )
        assert frame._open_workspace_feature("system", "performance") is True
        item = frame.navigationInterface.widget(
            frame._workspace_navigation_keys[("system", "performance")]
        )
        assert panel.currentItem() is item
        wait_until(
            qt_application,
            lambda: panel.scrollArea.viewport().rect().contains(
                item.mapTo(panel.scrollArea.viewport(), item.rect().center())
            ),
        )

        center = item.mapTo(panel.scrollArea.viewport(), item.rect().center())
        assert panel.scrollArea.viewport().rect().contains(center)
    finally:
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()


def _set_navigation_from_menu(frame, qt_application, *, expanded: bool) -> None:
    """通过实际菜单记录用户选择，待窗口宽度通知和侧栏动画都结束再核对占宽。"""
    panel = frame.navigationInterface.panel
    desired = NavigationDisplayMode.EXPAND if expanded else NavigationDisplayMode.COMPACT
    wait_until(qt_application, lambda: panel.expandAni.state() == QAbstractAnimation.State.Stopped)
    if panel.displayMode != desired:
        panel.menuButton.click()
        assert panel.expandAni.state() == QAbstractAnimation.State.Running
        assert bool(panel.expandAni.property("expand")) is expanded
    wait_until(qt_application, lambda: (
        panel.displayMode == desired
        and panel.expandAni.state() == QAbstractAnimation.State.Stopped
        and not frame._navigation_layout_timer.isActive()
        and not frame._navigation_reflow_timer.isActive()
    ))
    expected = panel.expandWidth if expanded else frame.NAVIGATION_COMPACT_WIDTH
    assert panel.width() == frame.navigationInterface.width() == expected


def test_navigation_animation_reflows_system_against_final_viewport(qt_application):
    """左栏动画结束后重新规划 System，不能停在保守单列回退。"""

    settings = _MainFrameSettings()
    settings.values.update(window_width=1600, window_height=900)
    frame = build_main_frame(
        screen_adapter=_FakeScreenAdapter(_FakeScreen("large", QSize(1920, 1080))),
        settings=settings,
    )
    try:
        frame.show()
        assert frame._open_workspace_feature("system", "overview") is True
        panel = frame.navigationInterface.panel
        _set_navigation_from_menu(frame, qt_application, expanded=True)
        wait_until(
            qt_application,
            lambda: panel.displayMode == NavigationDisplayMode.EXPAND
            and panel.expandAni.state() == QAbstractAnimation.State.Stopped,
        )
        _set_navigation_from_menu(frame, qt_application, expanded=False)
        # 收起后即使宽窗再收到尺寸通知，也要按用户选择保持图标栏。
        frame.resize(frame.width() - 1, frame.height())
        wait_until(qt_application, lambda: not frame._navigation_layout_timer.isActive())
        assert panel.displayMode == NavigationDisplayMode.COMPACT
        assert panel.width() == frame.NAVIGATION_COMPACT_WIDTH

        previous_generation = (
            frame.left_panel._responsive_coordinator.diagnostics.generation
        )
        _set_navigation_from_menu(frame, qt_application, expanded=True)
        coordinator = frame.left_panel._responsive_coordinator
        wait_until(
            qt_application,
            lambda: panel.displayMode == NavigationDisplayMode.EXPAND
            and panel.expandAni.state() == QAbstractAnimation.State.Stopped
            and coordinator.diagnostics.stable
            and coordinator.diagnostics.generation > previous_generation,
        )

        system = frame.left_panel._advanced_tab
        assert system is not None
        assert coordinator.diagnostics.fallback_reason is None
        assert all(
            binding.applied_plan is not None
            and binding.applied_plan.available_width
            == binding.responsive_context().width
            for binding in system._responsive_rows
        )
        assert any(
            binding.applied_plan.mode.name != "one"
            for binding in system._responsive_rows
            if binding.applied_plan is not None
        )
    finally:
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()


def test_system_color_scheme_change_reapplies_system_theme(qt_application):
    """运行中系统配色变化时，仅在跟随系统模式下重新解析实际主题。"""

    frame = build_main_frame()
    try:
        with (
            patch.object(BaseStyles, "current_theme", return_value="System"),
            patch.object(BaseStyles, "switch_theme") as switch_theme,
        ):
            frame._on_system_color_scheme_changed(Qt.ColorScheme.Dark)
        switch_theme.assert_called_once_with("System")

        with (
            patch.object(BaseStyles, "current_theme", return_value="Light"),
            patch.object(BaseStyles, "switch_theme") as switch_theme,
        ):
            frame._on_system_color_scheme_changed(Qt.ColorScheme.Dark)
        switch_theme.assert_not_called()
    finally:
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()


def test_home_action_identity_and_single_trigger_survive_resize(qt_application):
    """缩放前后首页 ActionCard 身份不变，激活仍只触发一次业务动作。"""

    with patch.object(MainFrame, "_on_save_path_clicked", autospec=True) as business:
        frame = build_main_frame()
        try:
            frame.show()
            card = frame._home_page.tool_cards["save_path"]
            action_spy = QSignalSpy(card.activated)
            for width in (860, 1120, 860):
                frame.resize(width, 500)
                qt_application.processEvents()

            assert frame._home_page.tool_cards["save_path"] is card
            card.activated.emit()
            assert action_spy.count() == 1
            assert business.call_args_list == [((frame,), {})]
        finally:
            frame._unbind_window_screen()
            frame._close_ready = True
            frame.close()


def test_narrow_home_wraps_cards_without_horizontal_overflow(
    qt_application,
    monkeypatch,
):
    """极窄大字体下 Gallery 卡片纵向换行，不能复制或丢失动作。"""

    monkeypatch.setattr(
        BaseStyles,
        "font_for_role",
        classmethod(
            lambda _cls, _role, size=None: QFont("Arial", 22 if size is None else size)
        ),
    )
    screen = _FakeScreen("narrow", QSize(500, 700))
    adapter = _FakeScreenAdapter(screen)
    settings = _MainFrameSettings()
    settings.values.update(window_width=860, window_height=500)
    frame = build_main_frame(screen_adapter=adapter, settings=settings)
    try:
        frame.show()
        frame._on_nav_requested("home")
        wait_until(qt_application, lambda: frame._home_page.viewport().width() > 0)
        cards = frame._home_page.findChildren(ActionCard)

        assert len(cards) == 9
        assert len({card.accessibleName() for card in cards}) == 9
        assert frame._home_page.horizontalScrollBar().maximum() == 0
        assert all(card.focusPolicy() & Qt.FocusPolicy.TabFocus for card in cards)
    finally:
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()


def test_narrow_settings_long_save_path_stays_in_scrollable_card(
    qt_application,
    monkeypatch,
):
    """完整保存路径留在 SettingCard 中，不能造成横向页面溢出。"""

    monkeypatch.setattr(
        BaseStyles,
        "font_for_role",
        classmethod(
            lambda _cls, _role, size=None: QFont("Arial", 22 if size is None else size)
        ),
    )
    available = QSize(500, 700)
    settings = _MainFrameSettings()
    settings.save_directory = os.path.join(
        "C:\\",
        *("very-long-save-directory-segment" for _index in range(20)),
    )
    expected_path = os.path.normpath(settings.save_directory)
    frame = build_main_frame(
        screen_adapter=_FakeScreenAdapter(_FakeScreen("narrow", available)),
        settings=settings,
    )
    try:
        frame.show()
        frame._on_nav_requested("settings")
        wait_until(qt_application, lambda: frame._settings_page.viewport().width() > 0)

        assert frame._settings_page.save_card.contentLabel.text() == expected_path
        assert frame._settings_page.horizontalScrollBar().maximum() == 0
        assert frame._settings_page.save_card.width() <= available.width()
    finally:
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()


def test_fluent_title_bar_owns_drag_region_not_page_actions(qt_application):
    frame = build_main_frame()
    try:
        frame.show()
        qt_application.processEvents()

        cards = frame._home_page.findChildren(ActionCard)
        assert frame._home_page.tool_cards["save_path"] in cards
        assert all(not frame.titleBar.isAncestorOf(card) for card in cards)
        assert frame.titleBar.height() > 0
    finally:
        frame._close_ready = True
        frame.close()


def test_small_screen_clamp_does_not_replace_preferred_window_size():
    assert hasattr(window_layout, "compute_workspace_constraints")
    constraints = window_layout.compute_workspace_constraints(
        QSize(720, 420),
        QSize(1120, 640),
    )

    assert constraints.effective_window_size == QSize(720, 420)
    assert constraints.preferred_window_size == QSize(1120, 640)
    assert constraints.restricted is True


def test_windows_apps_page_responsive_groups_fit_at_supported_widths(
    qt_application,
):
    """独立 Apps 页面在 Windows 支持宽度下保持 Monkey 字段完整。"""

    from tests.ui_geometry_helpers import assert_contained, assert_non_overlapping

    if qt_application.platformName() != "windows":
        pytest.skip("Exact main-window breakpoint contract targets the Windows platform plugin")

    settings = _MainFrameSettings()
    settings.values.update(
        window_width=1250,
        window_height=700,
        panel_split_ratio=0.5,
    )
    frame = build_main_frame(
        screen_adapter=_FakeScreenAdapter(_FakeScreen("large", QSize(1920, 1080))),
        settings=settings,
    )

    try:
        frame.show()
        app_panel = frame.left_panel._ensure_tab_loaded(0)
        frame._on_nav_requested(WorkspaceRoute("apps", "monkey"))
        coordinator = frame.left_panel._responsive_coordinator
        wait_until(qt_application, lambda: coordinator.diagnostics.stable)

        assert app_panel.monkey_events.isVisibleTo(frame)

        flag_binding = next(
            binding
            for binding in app_panel._responsive_rows
            if app_panel.monkey_chk_crashes in binding.widgets()
        )
        app_panel.monkey_events.setText("1000000")
        app_panel.monkey_throttle.setText("60000 ms")
        for field in app_panel._monkey_pct_combos.values():
            field.setText("100")

        def snapshot(size: QSize, *, expanded: bool):
            _set_navigation_from_menu(frame, qt_application, expanded=expanded)
            frame.resize(size)
            qt_application.processEvents()
            navigation = frame.navigationInterface.panel
            expected_mode = (
                NavigationDisplayMode.EXPAND if expanded else NavigationDisplayMode.COMPACT
            )
            # 调整窗口后保持手动选择，正文按最终视口收敛。
            wait_until(
                qt_application,
                lambda: navigation.displayMode == expected_mode
                and navigation.expandAni.state() == QAbstractAnimation.State.Stopped,
            )
            app_panel.apply_responsive_width(0)
            wait_until(qt_application, lambda: coordinator.diagnostics.stable)

            assert frame.size() == size
            assert app_panel.monkey_events.isVisibleTo(frame)

            bindings = (
                app_panel.monkey_parameter_binding,
                app_panel.monkey_percentage_binding,
                flag_binding,
            )
            for binding in bindings:
                plan = binding.applied_plan
                assert plan is not None and not plan.overflow_required
                container = binding._container_ref()
                assert container is not None
                assert_contained(container, app_panel.monkey_parameters_card)
                assert_non_overlapping(binding.widgets(), container)
                rectangles = tuple(mapped_rect(widget, container) for widget in binding.widgets())
                assert all(rect.isValid() for rect in rectangles)
                positions = tuple((rect.top(), rect.left()) for rect in rectangles)
                assert positions == tuple(sorted(positions))
                for widget in binding.widgets():
                    assert widget.isVisibleTo(frame)
                    assert_contained(widget, container)
                    assert_text_fits(widget)
                    assert widget.height() >= widget.fontMetrics().height()
            for field in (
                app_panel.monkey_events,
                app_panel.monkey_throttle,
                *app_panel._monkey_pct_combos.values(),
            ):
                assert_text_fits(field)
            parameter_starts = tuple(
                widget.mapTo(
                    app_panel.monkey_parameter_binding._container_ref(),
                    QPoint(0, 0),
                ).x()
                for widget in (
                    app_panel.monkey_events_label,
                    app_panel.monkey_throttle_label,
                )
            )
            percentage_starts = tuple(
                app_panel._monkey_pct_labels[key]
                .mapTo(
                    app_panel.monkey_percentage_binding._container_ref(),
                    QPoint(0, 0),
                )
                .x()
                for key in ("touch", "motion", "trackball")
            )
            flag_starts = tuple(
                widget.mapTo(flag_binding._container_ref(), QPoint(0, 0)).x()
                for widget in (
                    app_panel.monkey_exceptions_heading,
                    app_panel.monkey_chk_crashes,
                    app_panel.monkey_chk_timeouts,
                    app_panel.monkey_chk_security,
                )
            )
            return parameter_starts, percentage_starts, flag_starts

        default_starts = snapshot(QSize(1250, 700), expanded=True)
        minimum_starts = snapshot(QSize(860, 500), expanded=False)
        restored_starts = snapshot(QSize(1250, 700), expanded=True)

        # 异常处理标题与三个选项共用一行；完整语义组从标题开始贴齐左边界。
        # 不要求不同分组使用相同列宽，实际包含关系和不重叠断言约束可见结果。
        for starts in default_starts:
            assert starts[0] == 0
            assert all(left < right for left, right in zip(starts, starts[1:]))
        assert app_panel._pct_total_lbl.parentWidget() is (
            app_panel.monkey_distribution_heading.parentWidget()
        )
        assert app_panel._pct_total_lbl not in app_panel.monkey_parameter_binding.widgets()
        # 最小窗口下各组按自身内容切换成不同列数；跨组列起点无需强制对齐，
        # 前面的 overflow 与文本测量断言已经保证字段完整可达。
        assert all(position >= 0 for starts in minimum_starts for position in starts)
        assert restored_starts == default_starts
    finally:
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()


def test_default_supported_workspace_keeps_devices_page_horizontally_responsive(qt_application):
    """常规字体的 860x500 工作区由独立 Devices 页面承接滚动。"""

    settings = _MainFrameSettings()
    settings.values.update(window_width=860, window_height=500)
    frame = build_main_frame(
        screen_adapter=_FakeScreenAdapter(_FakeScreen("large", QSize(1600, 900))),
        settings=settings,
    )
    try:
        frame.show()
        frame._on_nav_requested("devices")
        wait_until(qt_application, lambda: frame._device_scroll_area.viewport().width() > 0)
        qt_application.processEvents()

        scroll = frame._device_scroll_area
        assert frame.width() == 860
        assert 500 <= frame.height() <= 900
        assert scroll.horizontalScrollBar().maximum() == 0
        assert scroll.widget() is not None
    finally:
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()


@pytest.mark.parametrize("font_size", (12, 22))
def test_short_workspace_scrolls_devices_without_exceeding_available_height(
    qt_application,
    monkeypatch,
    font_size,
):
    """短屏把完整 Devices 内容交给页面纵向滚动，窗口本身不得越出工作区。"""

    monkeypatch.setattr(
        BaseStyles,
        "font_for_role",
        classmethod(
            lambda _cls, _role, size=None: QFont(
                "Arial",
                font_size if size is None else size,
            )
        ),
    )
    available = QSize(720, 420)
    frame = build_main_frame(
        screen_adapter=_FakeScreenAdapter(_FakeScreen("short", available))
    )
    try:
        frame.show()
        cards = populate_device_workbench(frame)
        frame._on_nav_requested("devices")
        wait_until(
            qt_application,
            lambda: frame._device_scroll_area.verticalScrollBar().maximum() > 0,
        )

        scroll = frame._device_scroll_area
        last_action = cards[-1].apps_button
        assert frame.size() == available
        assert frame.height() <= available.height()
        assert frame.minimumHeight() <= available.height()
        assert scroll.horizontalScrollBar().maximum() == 0
        QTest.qWait(50)
        content_center = last_action.mapTo(scroll.widget(), last_action.rect().center())
        vertical = scroll.verticalScrollBar()
        vertical.setValue(
            min(
                vertical.maximum(),
                max(0, content_center.y() - scroll.viewport().height() // 2),
            )
        )
        QTest.qWait(10)
        button_center = last_action.mapTo(scroll.viewport(), last_action.rect().center())
        viewport = scroll.viewport().rect().adjusted(0, 0, 0, 2)
        assert viewport.contains(button_center), (
            f"button={button_center!r}, viewport={viewport!r}, "
            f"scroll={vertical.value()}/{vertical.maximum()}, "
            f"content_center={content_center!r}, content={scroll.widget().size()!r}"
        )
    finally:
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()


def test_font_minimum_round_trip_restores_only_untouched_forced_size(
    qt_application,
    monkeypatch,
):
    """字号变化由页面滚动承接，不得覆盖用户窗口首选尺寸。"""

    current_font_size = {"value": 12}
    monkeypatch.setattr(
        BaseStyles,
        "font_for_role",
        classmethod(
            lambda _cls, _role, size=None: QFont(
                "Arial",
                current_font_size["value"] if size is None else size,
            )
        ),
    )
    settings = _MainFrameSettings()
    settings.values.update(window_width=860, window_height=500)
    frame = build_main_frame(
        screen_adapter=_FakeScreenAdapter(_FakeScreen("large", QSize(1600, 900))),
        settings=settings,
    )

    def apply_font(size: int) -> None:
        current_font_size["value"] = size
        frame.left_panel._on_fonts_changed(None)
        frame._on_ui_font_changed(None)
        QTest.qWait(50)

    try:
        frame.show()
        apply_font(12)
        baseline_size = QSize(frame.size())
        assert baseline_size.width() == 860
        assert baseline_size.height() == 500

        apply_font(22)
        assert frame.size() == baseline_size

        apply_font(12)
        assert frame.size() == baseline_size

        apply_font(22)
        frame.resize(860, 700)
        qt_application.processEvents()
        assert frame._workspace_forced_size is None
        apply_font(12)
        assert frame.height() == 700
    finally:
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()


def test_show_binds_screen_once_after_window_handle_exists(qt_application):
    adapter = _FakeScreenAdapter(_FakeScreen("large", QSize(1600, 900)))
    frame = build_main_frame(screen_adapter=adapter)

    try:
        assert adapter.token_count() == 0

        frame.show()
        wait_until(qt_application, lambda: adapter.token_count() == 3)
        coordinator = frame.left_panel._responsive_coordinator
        wait_until(qt_application, lambda: coordinator.diagnostics.stable)

        generation = coordinator.diagnostics.generation
        frame._bind_window_screen()
        qt_application.processEvents()
        assert adapter.token_count() == 3
        assert coordinator.diagnostics.generation == generation
    finally:
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()


def test_qt_screen_adapter_treats_invalidated_screen_as_missing(qt_application):
    adapter = QtScreenAdapter()
    screen = qt_application.primaryScreen()
    assert screen is not None

    def callback(*_args):
        pass

    tokens = (
        adapter.connect_available_geometry_changed(screen, callback),
        adapter.connect_logical_dpi_changed(screen, callback),
    )
    assert all(token is not None for token in tokens)
    tokens_disconnected = False

    try:
        invalidate(screen)
        assert not isValid(screen)
        assert not adapter.is_valid_screen(screen)
        assert adapter.available_size(screen) == QSize()
        assert adapter.logical_dpi(screen) == 96.0
        assert adapter.connect_available_geometry_changed(screen, callback) is None
        assert adapter.connect_logical_dpi_changed(screen, callback) is None

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            for token in tokens:
                adapter.disconnect(token)
        tokens_disconnected = True

        runtime_warnings = [
            item for item in caught if issubclass(item.category, RuntimeWarning)
        ]
        assert runtime_warnings == []
    finally:
        if not tokens_disconnected:
            for token in tokens:
                adapter.disconnect(token)
        replacement = qt_application.primaryScreen()

    assert replacement is not None
    assert replacement is not screen
    assert isValid(replacement)


def test_responsive_refresh_rebinds_invalidated_native_screen(qt_application):
    frame = build_main_frame()

    try:
        frame.show()
        wait_until(
            qt_application,
            lambda: frame._bound_screen is not None
            and isValid(frame._bound_screen)
            and len(frame._screen_metric_tokens) == 2
            and not frame._workspace_constraint_refresh_timer.isActive(),
        )
        stale_screen = frame._bound_screen
        invalidate(stale_screen)
        assert not isValid(stale_screen)

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            frame._refresh_workspace_after_responsive_layout()

        assert frame._bound_screen is not stale_screen
        assert frame._bound_screen is not None
        assert isValid(frame._bound_screen)
        assert len(frame._screen_metric_tokens) == 2
        runtime_warnings = [
            item for item in caught if issubclass(item.category, RuntimeWarning)
        ]
        assert runtime_warnings == []
    finally:
        qt_application.primaryScreen()
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()


def test_initial_small_screen_clamp_is_not_recorded_as_user_resize(qt_application):
    adapter = _FakeScreenAdapter(_FakeScreen("small", QSize(720, 420)))
    settings = _MainFrameSettings()
    frame = build_main_frame(screen_adapter=adapter, settings=settings)

    try:
        frame.show()
        frame._bind_window_screen()
        wait_until(
            qt_application,
            lambda: frame.left_panel._responsive_coordinator.diagnostics.stable,
        )

        assert frame.size() == QSize(720, 420)
        assert frame._preferred_window_size == QSize(1120, 640)
        assert frame._pending_user_window_size is None
        assert settings.writes == []
    finally:
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()


@pytest.mark.parametrize("signal_kind", ["screen", "geometry", "dpi"])
@pytest.mark.parametrize("signal_after_debounce", [False, True], ids=["prompt", "late"])
def test_native_screen_resize_before_signal_does_not_replace_preferred_size(
    qt_application,
    signal_kind,
    signal_after_debounce,
):
    large = _FakeScreen("large", QSize(1600, 900))
    adapter = _FakeScreenAdapter(large)
    settings = _MainFrameSettings()
    with patch.object(AppSettings, "instance", classmethod(lambda _cls: settings)):
        frame = build_main_frame(screen_adapter=adapter, settings=settings)

        try:
            frame.show()
            wait_until(qt_application, lambda: adapter.token_count() == 3)
            wait_until(
                qt_application,
                lambda: frame.left_panel._responsive_coordinator.diagnostics.stable,
            )

            target_size = QSize(720, 420)
            design_minimum = QSize(frame.minimumSize())
            frame.resize(target_size)
            assert frame.size() == design_minimum
            if signal_after_debounce:
                QTest.qWait(frame.WINDOW_SIZE_SAVE_DEBOUNCE_MS + 100)

            if signal_kind == "screen":
                target_screen = _FakeScreen("small", target_size, logical_dpi=144.0)
                adapter.emit_screen_changed(target_screen)
            else:
                large.available_size = QSize(target_size)
                if signal_kind == "geometry":
                    adapter.emit_available_geometry_changed(large)
                else:
                    large.logical_dpi = 144.0
                    adapter.emit_logical_dpi_changed(large)

            wait_until(qt_application, lambda: frame._effective_window_size == target_size)
            wait_until(
                qt_application,
                lambda: frame.left_panel._responsive_coordinator.diagnostics.stable,
            )

            assert frame._preferred_window_size == QSize(1120, 640)
            assert not any("window_width" in values for values in settings.writes)
            assert settings.values["window_width"] == 1120
            assert settings.values["window_height"] == 640

            if signal_kind == "screen":
                adapter.emit_screen_changed(large)
            else:
                large.available_size = QSize(1600, 900)
                if signal_kind == "geometry":
                    adapter.emit_available_geometry_changed(large)
                else:
                    large.logical_dpi = 96.0
                    adapter.emit_logical_dpi_changed(large)

            wait_until(qt_application, lambda: frame.size() == QSize(1120, 640))
            assert frame._preferred_window_size == QSize(1120, 640)
            assert not any("window_width" in values for values in settings.writes)
        finally:
            frame._unbind_window_screen()
            frame._close_ready = True
            frame.close()


def test_marked_user_resize_without_screen_transition_is_saved_after_debounce(qt_application):
    adapter = _FakeScreenAdapter(_FakeScreen("large", QSize(1600, 900)))
    settings = _MainFrameSettings()
    mouse_buttons = _FakeMouseButtons()
    with patch.object(AppSettings, "instance", classmethod(lambda _cls: settings)):
        frame = build_main_frame(
            screen_adapter=adapter,
            settings=settings,
            mouse_buttons_provider=mouse_buttons,
        )

        try:
            frame.show()
            wait_until(qt_application, lambda: adapter.token_count() == 3)
            begin_native_user_resize(frame, qt_application)
            frame.resize(1000, 600)
            expected_write = {"window_width": 1000, "window_height": 600}
            wait_until(
                qt_application,
                lambda: expected_write in settings.writes,
            )

            assert frame._preferred_window_size == QSize(1000, 600)
            assert expected_write in settings.writes
            assert frame._user_resize_transaction_active is False
        finally:
            frame._unbind_window_screen()
            frame._close_ready = True
            frame.close()


def test_user_resize_waits_for_mouse_release_before_accepting_first_resize(qt_application):
    adapter = _FakeScreenAdapter(_FakeScreen("large", QSize(1600, 900)))
    settings = _MainFrameSettings()
    mouse_buttons = _FakeMouseButtons()
    settings_patch = patch.object(AppSettings, "instance", classmethod(lambda _cls: settings))
    settings_patch.start()
    frame = build_main_frame(
        screen_adapter=adapter,
        settings=settings,
        mouse_buttons_provider=mouse_buttons,
    )

    try:
        frame.show()
        wait_until(qt_application, lambda: adapter.token_count() == 3)
        mouse_buttons.press_left()
        begin_native_user_resize(frame, qt_application)

        QTest.qWait(frame.WINDOW_SIZE_SAVE_DEBOUNCE_MS + 100)
        assert frame._user_resize_transaction_active is True
        assert not any("window_width" in values for values in settings.writes)

        frame.resize(1000, 600)
        wait_until(qt_application, lambda: frame._pending_user_window_size == QSize(1000, 600))
        mouse_buttons.release_left()
        expected_write = {"window_width": 1000, "window_height": 600}
        wait_until(qt_application, lambda: expected_write in settings.writes)

        window_writes = [values for values in settings.writes if "window_width" in values]
        assert window_writes == [expected_write]
    finally:
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()
        settings_patch.stop()


def test_user_resize_keeps_only_latest_size_while_mouse_remains_pressed(qt_application):
    adapter = _FakeScreenAdapter(_FakeScreen("large", QSize(1600, 900)))
    settings = _MainFrameSettings()
    mouse_buttons = _FakeMouseButtons()
    settings_patch = patch.object(AppSettings, "instance", classmethod(lambda _cls: settings))
    settings_patch.start()
    frame = build_main_frame(
        screen_adapter=adapter,
        settings=settings,
        mouse_buttons_provider=mouse_buttons,
    )

    try:
        frame.show()
        wait_until(qt_application, lambda: adapter.token_count() == 3)
        mouse_buttons.press_left()
        begin_native_user_resize(frame, qt_application)
        frame.resize(1000, 600)
        wait_until(qt_application, lambda: frame._pending_user_window_size == QSize(1000, 600))

        QTest.qWait(frame.WINDOW_SIZE_SAVE_DEBOUNCE_MS + 100)
        assert frame._user_resize_transaction_active is True
        assert not any("window_width" in values for values in settings.writes)

        frame.resize(980, 580)
        wait_until(qt_application, lambda: frame._pending_user_window_size == QSize(980, 580))
        mouse_buttons.release_left()
        expected_write = {"window_width": 980, "window_height": 580}
        wait_until(qt_application, lambda: expected_write in settings.writes)

        window_writes = [values for values in settings.writes if "window_width" in values]
        assert window_writes == [expected_write]
    finally:
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()
        settings_patch.stop()


def test_unmarked_programmatic_resize_does_not_persist_after_debounce(qt_application):
    adapter = _FakeScreenAdapter(_FakeScreen("large", QSize(1600, 900)))
    settings = _MainFrameSettings()
    with patch.object(AppSettings, "instance", classmethod(lambda _cls: settings)):
        frame = build_main_frame(screen_adapter=adapter, settings=settings)

        try:
            frame.show()
            wait_until(qt_application, lambda: adapter.token_count() == 3)
            frame.resize(1000, 600)
            QTest.qWait(frame.WINDOW_SIZE_SAVE_DEBOUNCE_MS + 100)

            assert frame._preferred_window_size == QSize(1120, 640)
            assert not any("window_width" in values for values in settings.writes)
        finally:
            frame._unbind_window_screen()
            frame._close_ready = True
            frame.close()


@pytest.mark.parametrize(
    ("configured_size", "expected_preferred", "expected_effective"),
    [
        (QSize(0, 0), QSize(860, 500), QSize(720, 420)),
        (QSize(100, 100), QSize(860, 500), QSize(720, 420)),
        (QSize(1400, 800), QSize(1400, 800), QSize(720, 420)),
    ],
)
def test_configured_preferred_size_uses_design_minimum_without_small_screen_cap(
    configured_size,
    expected_preferred,
    expected_effective,
):
    adapter = _FakeScreenAdapter(_FakeScreen("small", QSize(720, 420)))
    settings = _MainFrameSettings()
    settings.values.update(
        window_width=configured_size.width(),
        window_height=configured_size.height(),
    )
    frame = build_main_frame(screen_adapter=adapter, settings=settings)

    try:
        assert frame._preferred_window_size == expected_preferred
        assert frame._effective_window_size == expected_effective
        assert frame._preferred_window_size.width() == expected_preferred.width()
        assert frame._preferred_window_size.height() == expected_preferred.height()
    finally:
        frame._close_ready = True
        frame.close()


@pytest.mark.parametrize(
    ("requested_size", "expected_preferred"),
    [
        (QSize(0, 0), QSize(860, 500)),
        (QSize(100, 100), QSize(860, 500)),
        (QSize(1400, 800), QSize(1400, 800)),
    ],
)
def test_applied_preferred_size_uses_design_minimum_without_small_screen_cap(
    requested_size,
    expected_preferred,
):
    adapter = _FakeScreenAdapter(_FakeScreen("small", QSize(720, 420)))
    frame = build_main_frame(screen_adapter=adapter)

    try:
        frame.apply_window_size(requested_size.width(), requested_size.height())

        assert frame._preferred_window_size == expected_preferred
        assert frame._effective_window_size == QSize(720, 420)
    finally:
        frame._close_ready = True
        frame.close()


def test_apply_window_size_persists_without_resize_event(qt_application):
    adapter = _FakeScreenAdapter(_FakeScreen("large", QSize(1600, 900)))
    settings = _MainFrameSettings()
    with patch.object(AppSettings, "instance", classmethod(lambda _cls: settings)):
        frame = build_main_frame(screen_adapter=adapter, settings=settings)

        try:
            frame.apply_window_size(1000, 600)

            assert frame._preferred_window_size == QSize(1000, 600)
            assert {"window_width": 1000, "window_height": 600} in settings.writes
        finally:
            frame._close_ready = True
            frame.close()


def test_screen_binding_restores_preferred_size_and_disconnects_old_screen(
    qt_application,
):
    large = _FakeScreen("large", QSize(1600, 900))
    small = _FakeScreen("small", QSize(720, 420), logical_dpi=144.0)
    adapter = _FakeScreenAdapter(large)
    settings = _MainFrameSettings()
    settings.values["ui_font_size"] = "Auto"
    mouse_buttons = _FakeMouseButtons()

    with patch.object(AppSettings, "instance", classmethod(lambda _cls: settings)):
        BaseStyles.reload_from_settings()
        frame = build_main_frame(
            screen_adapter=adapter,
            settings=settings,
            mouse_buttons_provider=mouse_buttons,
        )
        frame._close_ready = True
        frame.show()
        frame._bind_window_screen()
        wait_until(qt_application, lambda: adapter.token_count() == 3)
        coordinator = frame.left_panel._responsive_coordinator
        wait_until(qt_application, lambda: coordinator.diagnostics.stable)
        font_points = frame.font().pointSizeF()

        begin_native_user_resize(frame, qt_application)
        frame.resize(1000, 600)
        assert frame._pending_user_window_size == QSize(1000, 600)
        wait_until(
            qt_application,
            lambda: {"window_width": 1000, "window_height": 600} in settings.writes,
        )
        wait_until(qt_application, lambda: coordinator.diagnostics.stable)
        before_small_screen = coordinator.diagnostics.generation
        adapter.emit_screen_changed(small)
        wait_until(qt_application, lambda: frame._effective_window_size == QSize(720, 420))
        wait_until(qt_application, lambda: coordinator.diagnostics.stable)

        assert frame._preferred_window_size == QSize(1000, 600)
        assert settings.values["window_width"] == 1000
        assert settings.values["window_height"] == 600
        assert frame.minimumSize() == QSize(720, 420)
        assert not hasattr(frame, "_left_panel_wrapper")
        assert coordinator.diagnostics.generation == before_small_screen + 1
        assert adapter.token_count("window") == 1
        assert adapter.token_count("available") == 1
        assert adapter.token_count("dpi") == 1

        writes_after_user_resize = list(settings.writes)
        before_small_metrics = coordinator.diagnostics.generation
        adapter.emit_available_geometry_changed(small)
        adapter.emit_logical_dpi_changed(small)
        wait_until(qt_application, lambda: coordinator.diagnostics.stable)
        assert settings.writes == writes_after_user_resize
        assert coordinator.diagnostics.generation == before_small_metrics + 1
        assert frame.font().pointSizeF() == font_points
        assert settings.values["ui_font_size"] == "Auto"

        adapter.emit_screen_changed(large)
        wait_until(qt_application, lambda: frame._effective_window_size == QSize(1000, 600))
        wait_until(qt_application, lambda: coordinator.diagnostics.stable)
        generation = coordinator.diagnostics.generation
        adapter.emit_available_geometry_changed(small)
        wait_until(qt_application, lambda: coordinator.diagnostics.stable)

        assert frame._preferred_window_size == QSize(1000, 600)
        assert frame.size() == QSize(1000, 600)
        assert frame.font().pointSizeF() == font_points
        restored_minimum = frame._workspace_design_minimum()
        assert frame.minimumSize() == restored_minimum
        assert restored_minimum.width() == 860
        assert restored_minimum.height() >= 500
        assert coordinator.diagnostics.generation == generation

        frame.close()
        assert adapter.token_count() == 0


@pytest.mark.parametrize(
    ("width", "height", "available", "expected"),
    [
        (1120, 640, QSize(1920, 1040), QSize(1120, 640)),
        ("bad", None, QSize(1920, 1040), QSize(1250, 700)),
        (-1, 200, QSize(1920, 1040), QSize(860, 500)),
        (4000, 3000, QSize(1366, 728), QSize(1366, 728)),
    ],
)
def test_normalize_window_size_handles_invalid_and_offscreen_values(
    width, height, available, expected
):
    assert normalize_window_size(width, height, available_size=available) == expected


def test_reflow_widgets_preserves_declared_column_weights(qt_application):
    parent = QWidget()
    layout = QGridLayout(parent)
    widgets = tuple(QPushButton(str(index)) for index in range(3))
    layout.setColumnStretch(3, 9)
    layout.setRowStretch(2, 7)

    reflow_widgets(layout, widgets, 3, widget_stretches=(2, 1, 1))
    assert [layout.columnStretch(index) for index in range(4)] == [2, 1, 1, 0]
    assert [layout.rowStretch(index) for index in range(3)] == [0, 0, 0]

    reflow_widgets(layout, widgets, 2, widget_stretches=(2, 1, 1))
    assert [layout.columnStretch(index) for index in range(4)] == [2, 1, 0, 0]
    assert [layout.rowStretch(index) for index in range(3)] == [0, 0, 0]
    assert tuple(layout.itemAt(index).widget() for index in range(3)) == widgets


def test_frameless_resize_controller_builds_eight_invisible_edge_zones(qt_application):
    window = QWidget()
    window.resize(800, 600)
    controller = FramelessResizeController(window, edge_width=8, corner_size=14)

    assert len(controller.zones) == 8
    assert controller._zones["left"].geometry().getRect() == (0, 14, 8, 572)
    assert controller._zones["right"].geometry().getRect() == (792, 14, 8, 572)
    assert controller._zones["top_left"].geometry().getRect() == (0, 0, 14, 14)
    assert controller._zones["bottom_right"].geometry().getRect() == (786, 586, 14, 14)
    assert controller._zones["left"]._edges == Qt.Edge.LeftEdge
    assert controller._zones["top_right"]._edges == (Qt.Edge.TopEdge | Qt.Edge.RightEdge)


def test_frameless_resize_zones_follow_maximized_state(qt_application):
    class Window(QWidget):
        maximized = False

        def isMaximized(self):
            return self.maximized

    window = Window()
    window.resize(800, 600)
    controller = FramelessResizeController(window)
    assert all(not zone.isHidden() for zone in controller.zones)

    window.maximized = True
    controller.update_geometry()
    assert all(zone.isHidden() for zone in controller.zones)

    window.maximized = False
    controller.update_geometry()
    assert all(not zone.isHidden() for zone in controller.zones)


@pytest.mark.parametrize("started", [True, False], ids=["success", "failure"])
def test_frameless_resize_zone_reports_native_start_result(qt_application, started):
    handle = Mock()
    handle.startSystemResize.return_value = started

    class Window(QWidget):
        def windowHandle(self):
            return handle

    window = Window()
    window.resize(800, 600)
    on_started = Mock()
    on_cancelled = Mock()
    controller = FramelessResizeController(
        window,
        on_user_resize_started=on_started,
        on_user_resize_cancelled=on_cancelled,
    )
    window.show()
    qt_application.processEvents()

    zone = controller._zones["right"]
    try:
        QTest.mousePress(zone, Qt.MouseButton.LeftButton)
        handle.startSystemResize.assert_called_once_with(Qt.Edge.RightEdge)
        if started:
            on_started.assert_called_once_with()
            on_cancelled.assert_not_called()
        else:
            on_started.assert_called_once_with()
            on_cancelled.assert_called_once_with()
    finally:
        QTest.mouseRelease(zone, Qt.MouseButton.LeftButton)


def test_frameless_resize_zone_cancels_when_window_handle_is_missing(qt_application):
    class Window(QWidget):
        def windowHandle(self):
            return None

    window = Window()
    window.resize(800, 600)
    on_started = Mock()
    on_cancelled = Mock()
    controller = FramelessResizeController(
        window,
        on_user_resize_started=on_started,
        on_user_resize_cancelled=on_cancelled,
    )
    window.show()
    qt_application.processEvents()

    QTest.mouseClick(controller._zones["right"], Qt.MouseButton.LeftButton)

    on_started.assert_called_once_with()
    on_cancelled.assert_called_once_with()


def test_main_frame_settings_update_prefers_batch_api():
    calls = []

    class BatchSettings:
        def set_many(self, values):
            calls.append(dict(values))

    MainFrame._update_settings(BatchSettings(), {"a": 1, "b": 2})
    assert calls == [{"a": 1, "b": 2}]


def test_main_frame_settings_update_falls_back_to_individual_keys():
    settings = SimpleNamespace(values={})
    settings.set = lambda key, value: settings.values.__setitem__(key, value)

    MainFrame._update_settings(settings, {"a": 1, "b": 2})
    assert settings.values == {"a": 1, "b": 2}


def test_restore_default_window_size_leaves_maximized_state():
    frame = SimpleNamespace(
        isMaximized=lambda: True,
        isMinimized=lambda: False,
        isFullScreen=lambda: False,
        showNormal=Mock(),
        apply_window_size=Mock(),
        size=lambda: QSize(1120, 640),
    )

    MainFrame.restore_default_window_size(frame)

    frame.showNormal.assert_called_once_with()
    frame.apply_window_size.assert_called_once_with(1250, 700)


def test_settings_navigation_switches_to_reference_setting_page():
    page = object()
    frame = SimpleNamespace(_settings_page=page, switchTo=Mock())

    MainFrame._show_settings(frame)

    frame.switchTo.assert_called_once_with(page)


def test_settings_navigation_reuses_existing_page():
    page = object()
    frame = SimpleNamespace(_settings_page=page, switchTo=Mock())

    MainFrame._show_settings(frame)
    MainFrame._show_settings(frame)

    assert frame.switchTo.call_count == 2
    assert all(item.args == (page,) for item in frame.switchTo.call_args_list)


def test_settings_reset_syncs_reference_cards_and_runtime(qt_application):
    settings = _MainFrameSettings()
    settings.values.update(
        {
            "theme": "Dark",
            "font_family": "Arial",
            "ui_font_size": 18,
            "log_font_size": 14,
            "log_max_lines": 5000,
            "continuous_device_scan": False,
            "always_on_top": True,
        }
    )
    frame = build_main_frame(settings=settings)
    try:
        page = frame._settings_page
        frame.set_continuous_scan = Mock()
        frame.set_always_on_top = Mock()
        frame.restore_default_window_size = Mock()

        with (
            patch.object(BaseStyles, "switch_theme"),
            patch.object(BaseStyles, "reload_from_settings"),
        ):
            page._reset_settings()

        assert page.scan_card.isChecked() is True
        assert page.pin_card.isChecked() is False
        assert page.log_lines_card.value() == "2000"
        assert page.font_family_card.value() == "系统默认"
        assert page.ui_size_card.value() == "跟随系统"
        assert page.log_size_card.value() == "9"
        assert page.theme_card.value() == "跟随系统"
        assert page.accent_card.color_button.color.name().upper() == "#0F6CBD"
        assert page.mica_card.isChecked() is True
        assert page.save_card.contentLabel.text() == "系统默认目录"
        frame.set_continuous_scan.assert_called_once_with(True)
        frame.set_always_on_top.assert_called_once_with(False)
        frame.restore_default_window_size.assert_called_once_with()
    finally:
        frame._close_ready = True
        frame.close()


def test_manually_shortened_devices_page_keeps_bottom_action_reachable(
    qt_application,
):
    """大屏上的短窗口也必须由可见滚动区承接 Devices 全部动作。"""

    settings = _MainFrameSettings()
    settings.values.update(window_width=860, window_height=500)
    frame = build_main_frame(
        screen_adapter=_FakeScreenAdapter(_FakeScreen("large", QSize(1920, 1080))),
        settings=settings,
    )
    try:
        frame.show()
        cards = populate_device_workbench(frame)
        frame._on_nav_requested("devices")
        inner_scroll = frame._device_scroll_area
        outer_scroll = frame._workspace_feature_hosts["devices"].content_scroll
        wait_until(
            qt_application,
            lambda: inner_scroll.verticalScrollBar().maximum() > 0,
        )

        assert inner_scroll.height() <= outer_scroll.viewport().height()
        inner_scroll.verticalScrollBar().setValue(
            inner_scroll.verticalScrollBar().maximum()
        )
        QTest.qWait(20)
        button = cards[-1].apps_button
        center = button.mapTo(outer_scroll.viewport(), button.rect().center())
        assert outer_scroll.viewport().rect().adjusted(0, 0, 0, 2).contains(center)
    finally:
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()


def test_settings_page_applies_typography_in_one_batch(qt_application):
    settings = _MainFrameSettings()
    frame = build_main_frame(settings=settings)
    try:
        page = frame._settings_page
        blockers = [
            QSignalBlocker(page.font_family_card),
            QSignalBlocker(page.ui_size_card),
            QSignalBlocker(page.log_size_card),
        ]
        page.font_family_card.combo_box.addItem("Test UI")
        page.font_family_card.combo_box.setCurrentText("Test UI")
        page.ui_size_card.combo_box.setCurrentText("18")
        page.log_size_card.combo_box.setCurrentText("14")
        del blockers
        settings.writes.clear()

        with patch.object(BaseStyles, "reload_from_settings") as reload_styles:
            page._apply_typography("")

        assert settings.writes == [
            {
                "font_family": "Test UI",
                "ui_font_size": 18,
                "log_font_size": 14,
            }
        ]
        reload_styles.assert_called_once_with()
    finally:
        frame._close_ready = True
        frame.close()


@pytest.mark.parametrize("family", [
    "Segoe UI", "Microsoft YaHei UI", "ADBLab Missing Font 604ecaf4",
    pytest.param(None, id="installed-family"),
])
def test_navigation_items_follow_font_settings_through_expand_and_collapse(
    qt_application, monkeypatch, family,
):
    installed_families = QFontDatabase.families()
    assert installed_families
    if family is None:
        family = installed_families[0]
    # 独立从 Qt 字体库判断预期；缺失字体回退后，用户保存的偏好仍需保留。
    expected_family = family if family in installed_families else (
        QFontDatabase.systemFont(QFontDatabase.SystemFont.GeneralFont).family()
    )
    settings = _MainFrameSettings()
    settings.values.update(font_family=family, ui_font_size=12)
    monkeypatch.setattr(AppSettings, "instance", classmethod(lambda cls: settings))
    BaseStyles.reload_from_settings()
    frame = build_main_frame(
        screen_adapter=_FakeScreenAdapter(_FakeScreen("navigation-font", QSize(1920, 1080))),
        settings=settings,
    )
    try:
        frame.show()
        panel = frame.navigationInterface.panel
        for size in (12, 22, 8):
            settings.values["ui_font_size"] = size
            BaseStyles.reload_from_settings()
            for expanded in (False, True):
                _set_navigation_from_menu(frame, qt_application, expanded=expanded)
                wait_for_stable_geometry(qt_application, (panel, panel.scrollWidget))
                for key in (*frame._navigation_labels, "themeToggle"):
                    item = frame._navigation_widget(key)
                    text_item = getattr(item, "itemWidget", item)
                    assert text_item.font().family() == expected_family
                    assert text_item.font().pointSizeF() == size
                    assert text_item.height() >= text_item.fontMetrics().height()
                    if expanded:
                        margins = text_item._margins()
                        assert text_item.width() - 57 - margins.left() - margins.right() >= (
                            text_item.fontMetrics().horizontalAdvance(text_item.text())
                        )
        assert settings.values["font_family"] == family
    finally:
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()


def test_navigation_font_change_during_expansion_reconciles_final_width(
    qt_application, monkeypatch,
):
    settings = _MainFrameSettings()
    settings.values.update(font_family="Segoe UI", ui_font_size=12)
    monkeypatch.setattr(AppSettings, "instance", classmethod(lambda cls: settings))
    BaseStyles.reload_from_settings()
    frame = build_main_frame(settings=settings)
    try:
        frame.show()
        panel = frame.navigationInterface.panel
        key = next(iter(frame._navigation_labels))
        item = frame._navigation_widget(key)
        item.setText("Applications and diagnostics")
        frame._sync_navigation_typography()
        _set_navigation_from_menu(frame, qt_application, expanded=False)
        panel.menuButton.click()
        assert panel.expandAni.state() == QAbstractAnimation.State.Running
        assert panel.expandAni.property("expand")
        panel.expandAni.pause()
        panel.expandAni.setCurrentTime(30)
        settings.values["ui_font_size"] = 22
        BaseStyles.reload_from_settings()
        expected_width = panel.expandWidth
        panel.expandAni.resume()
        panel.expandAni.setCurrentTime(panel.expandAni.duration())
        wait_for_stable_geometry(qt_application, (panel, panel.scrollWidget))
        assert panel.width() == expected_width
        assert item.font().pointSizeF() == 22
        assert item.width() <= panel.width()
        text_item = getattr(item, "itemWidget", item)
        margins = text_item._margins()
        assert text_item.width() - 57 - margins.left() - margins.right() >= (
            text_item.fontMetrics().horizontalAdvance(item.text())
        )
    finally:
        frame._close_ready = True
        frame.close()


def test_inline_selector_reallocates_workspace_height_and_restores_after_collapse(qt_application):
    """展开占用内容面受限高度，收起完整归还正文空间，不改变主窗口大小。"""
    frame = build_main_frame()
    try:
        frame.show()
        frame._on_devices_updated([f"demo-{index}" for index in range(20)])
        frame._open_workspace_feature("apps", "overview")
        bar = frame._global_device_bar
        surface = frame._content_surface
        stack = frame.stackedWidget
        for height in (540, 800, 540):
            frame.resize(1017, height)
            # 缩到此宽度还会收起主导航，不能拿动画中间的正文宽度作设备栏基线。
            wait_until(qt_application, lambda: (
                frame.navigationInterface.panel.displayMode == NavigationDisplayMode.COMPACT
                and frame.navigationInterface.panel.expandAni.state()
                == QAbstractAnimation.State.Stopped
                and not frame._navigation_layout_timer.isActive()
                and not frame._navigation_reflow_timer.isActive()
            ))
            wait_for_stable_geometry(qt_application, (frame, bar, stack, surface))
            collapsed_height = bar.height()
            collapsed_body = stack.geometry()
            window_size = frame.size()
            surface_height = surface.height()

            bar.open_picker()
            wait_until(qt_application, lambda: (
                bar._selector_animation.state() == QAbstractAnimation.State.Stopped
            ))
            wait_for_stable_geometry(qt_application, (frame, bar, stack, bar._picker))

            assert bar.is_selector_expanded
            assert frame.size() == window_size
            assert surface.height() == surface_height
            assert stack.y() > collapsed_body.y()
            assert stack.height() < collapsed_body.height()
            assert bar._picker.height() <= int((surface_height - collapsed_height) * 0.45)
            assert surface.rect().contains(mapped_rect(bar._picker, surface))

            bar.collapse_selector()
            wait_until(qt_application, lambda: bar.height() == collapsed_height)

            assert bar.height() == collapsed_height
            assert stack.geometry() == collapsed_body
    finally:
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()


def test_workspace_content_uses_full_page_height_during_window_resize(
    qt_application,
):
    """不同窗口高度都由内容占满页面，不遗留原有标题块的固定空间。"""

    frame = build_main_frame()
    try:
        frame.show()
        frame._on_nav_requested("apps")
        page = frame._apps_page
        body_heights = []
        for height in (500, 640, 800):
            frame.resize(1120, height)
            wait_for_stable_geometry(qt_application, (page, page.body))
            assert page.body.geometry() == page.rect()
            body_heights.append(page.body.height())

        assert body_heights[-1] > body_heights[0]
        assert frame._settings_page.save_card.contentLabel.text()
    finally:
        frame._close_ready = True
        frame.close()

def test_minimum_window_keeps_task_result_reachable_with_large_font(
    qt_application,
    monkeypatch,
):
    """最大字号下展开操作结果，正文和文件动作在滚动页面内可达。"""

    from tests.ui_geometry_helpers import wait_for_stable_geometry

    monkeypatch.setattr(
        BaseStyles,
        "font_for_role",
        classmethod(lambda _cls, _role, size=None: QFont("Arial", size or 22)),
    )
    frame = build_main_frame()
    try:
        frame.resize(860, 500)
        frame.show()
        frame._on_nav_requested("tasks")
        from services.tasks.action_results import ActionItem, ActionResult, ActionSpec
        result = ActionResult(
            "synthetic", ActionSpec("query", "apps.diagnostics", "内存", "text"), ("demo",), 1,
            state="succeeded",
            items=(ActionItem("job", "demo", "设备 1", "succeeded", "完整结果"),), finished_at=2,
        )
        frame._action_feedback.present(result)
        assert frame._task_page.table.expanded_key == ""
        assert frame._task_page.select_request(result.request_id)
        assert frame._task_page.action_results.detail_toggle.isHidden()
        scroll = frame._task_page.table.view
        output = frame._task_page.action_results.output
        wait_until(
            qt_application,
            lambda: frame._task_page.action_results.detail_reveal.animation.state()
            == QAbstractAnimation.State.Stopped,
        )
        wait_for_stable_geometry(qt_application, (scroll.viewport(), scroll.widget(), output))
        assert_scroll_target_reachable(scroll, output)
        wait_for_stable_geometry(qt_application, (scroll.viewport(), scroll.widget(), output))

        assert frame.stackedWidget.currentWidget() is frame._tasks_page
        assert frame._task_page.action_results.isVisibleTo(frame._tasks_page)
        assert output.isVisibleTo(frame._tasks_page)
        assert scroll.viewport().rect().contains(mapped_rect(output, scroll.viewport()))
        assert_scroll_target_reachable(scroll, output)
        assert frame.minimumHeight() <= frame.height()
    finally:
        frame._close_ready = True
        frame.close()


@pytest.mark.parametrize("system_points", [13, 12.5])
def test_auto_font_settings_cards_keep_title_and_description_separate_after_scroll(
    qt_application, monkeypatch, system_points,
):
    """真实主窗滚入字体及关于分组时，自动字号不能让标题和说明重叠。"""
    from tests.ui_lifecycle_helpers import cleanup_ui_windows

    settings = _MainFrameSettings()
    settings.values.update(font_family="", ui_font_size="Auto", window_width=1120)
    system_font = QFont("Arial")
    system_font.setPointSizeF(system_points)
    original_system_font = QFontDatabase.systemFont
    monkeypatch.setattr(QFontDatabase, "systemFont", lambda role: (
        system_font if role == QFontDatabase.SystemFont.GeneralFont else original_system_font(role)
    ))
    monkeypatch.setattr(AppSettings, "instance", classmethod(lambda _cls: settings))
    monkeypatch.setattr("models.device_store.DeviceStore.get_basic_devices_info", lambda: [])
    monkeypatch.setattr("models.device_store.DeviceStore.get_full_devices_info", lambda *_: [])
    BaseStyles.reload_from_settings()
    frame = build_main_frame(settings=settings)
    try:
        frame.show()
        frame._on_nav_requested("settings")
        wait_until(qt_application, lambda: (
            frame._page_transition.animation.state() == QAbstractAnimation.State.Stopped
        ))
        page = frame._settings_page
        page.ensureWidgetVisible(page.ui_size_card, 0, 24)
        cards = (page.font_family_card, page.ui_size_card, page.log_size_card)
        wait_for_stable_geometry(qt_application, (page, *cards))

        def assert_separate_text(cards):
            for card in cards:
                title = mapped_rect(card.titleLabel, card)
                description = mapped_rect(card.contentLabel, card)
                assert title.height() > 0 and description.height() > 0
                assert title.bottom() < description.top(), (
                    card.titleLabel.text(), title, description,
                )
                assert card.rect().contains(title)
                assert card.rect().contains(description)

        assert_separate_text(cards)
        about = page.about_panel
        about_cards = (about.project_card, about.installer_card, about.support_card)
        for expanded in (False, True):
            about.support_button.setChecked(expanded)
            wait_until(qt_application, lambda: (
                about.support_reveal.animation.state() == QAbstractAnimation.State.Stopped
            ))
            page.ensureWidgetVisible(about.support_button, 0, 24)
            wait_for_stable_geometry(qt_application, (page, *about_cards))
            assert_separate_text(about_cards)
    finally:
        assert not cleanup_ui_windows((frame,), cleanup_records={})


def _visible_content_geometry(page: QWidget) -> dict[QWidget, tuple[QRect, QRect]]:
    """记录实际可见区域，滚动视口外的后代不代表用户看到的首帧。"""

    frame = page.window()
    snapshot = {}
    for child in (page, *page.findChildren(QWidget)):
        if not child.isVisible():
            continue
        rect = mapped_rect(child, frame)
        clipped = QRect(rect)
        ancestor = child.parentWidget()
        while ancestor is not None:
            clipped = clipped.intersected(mapped_rect(ancestor, frame))
            if clipped.isEmpty() or ancestor is frame:
                break
            ancestor = ancestor.parentWidget()
        if not clipped.isEmpty():
            snapshot[child] = (rect, clipped)
    return snapshot


# 概览页与功能页共享同一套隐藏期规划：首次可见必须已经落实最终宽度计划。
_FIRST_VISIBLE_FRAME_ROUTES = (
    ("system-overview", "system", "overview"),
    ("apps-overview", "apps", "overview"),
    ("devices-overview", "devices", "overview"),
    ("logcat", "system", "logcat"),
    ("file-explorer", "devices", "files"),
    ("performance", "system", "performance"),
    ("screenshot", "apps", "media"),
)


@pytest.mark.parametrize(
    ("section", "feature"),
    [(section, feature) for _label, section, feature in _FIRST_VISIBLE_FRAME_ROUTES],
    ids=[label for label, _section, _feature in _FIRST_VISIBLE_FRAME_ROUTES],
)
def test_first_visible_frame_already_uses_final_responsive_layout(
    qt_application,
    section,
    feature,
):
    """首次切换到功能页时，首帧几何必须等于稳定后的几何。

    面板在隐藏期按旧宽度规划过响应式行；页面首次可见时若不把最终计划同步落实，
    用户会先看到堆叠的旧布局，再在下一轮事件循环里跳回网格布局。
    """

    frame = build_main_frame(
        screen_adapter=_FakeScreenAdapter(_FakeScreen("fake", QSize(1280, 800)))
    )
    try:
        frame.resize(1120, 640)
        frame.show()
        wait_until(qt_application, lambda: frame.isVisible())
        populate_device_workbench(frame, 8)
        wait_for_stable_geometry(qt_application, frame.stackedWidget)

        page = frame._workspace_pages[section]

        class PaintGeometry(QObject):
            def __init__(self):
                super().__init__(page)
                self.snapshots = []

            def eventFilter(self, _watched, event):  # noqa: N802
                if event.type() == QEvent.Type.Paint:
                    self.snapshots.append(_visible_content_geometry(page))
                return False

        probe = PaintGeometry()
        page.installEventFilter(probe)
        assert frame._open_workspace_feature(section, feature) is True
        assert frame.stackedWidget.currentWidget() is page
        # 切页函数返回时尚可能有未绘制的 LayoutRequest；以真实 Paint 为首帧边界。
        wait_until(qt_application, lambda: bool(probe.snapshots))
        wait_until(qt_application, lambda: (
            frame.left_panel._responsive_coordinator.diagnostics.stable
            and not frame._navigation_layout_timer.isActive()
            and not frame._navigation_reflow_timer.isActive()
            and not frame._workspace_constraint_refresh_timer.isActive()
            and frame._page_transition.animation.state() == QAbstractAnimation.State.Stopped
        ))
        wait_for_stable_geometry(qt_application, (page, *page.findChildren(QWidget)))
        final_frame = _visible_content_geometry(page)
        assert final_frame
        assert all(snapshot == final_frame for snapshot in probe.snapshots)
    finally:
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()
        # 逐个路由各建一个主窗口；及时回收上一个窗口的 Qt 对象，避免同进程内
        # 累积的图表/页面对象影响后续路由的首帧测量。
        qt_application.processEvents()
        gc.collect()
