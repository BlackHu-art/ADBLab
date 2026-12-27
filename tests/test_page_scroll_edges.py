"""真实主窗口页面的滚动边界与正文留白回归。"""

import pytest
from PySide6.QtCore import QAbstractAnimation, QEvent, QObject, QPoint, QSize, Qt

from core.settings_manager import AppSettings
from models.device_store import DeviceStore
from tests.test_main_window_layout import (
    _FakeScreen,
    _FakeScreenAdapter,
    _MainFrameSettings,
    build_main_frame,
)
from tests.test_settings_scroll import _wheel
from tests.ui_geometry_helpers import mapped_rect, wait_for_stable_geometry, wait_until

pytestmark = pytest.mark.ui


def _assert_visible_track_at_window_edge(frame, scroll, qt_application):
    """检查用户看到的 Fluent 轨道，保留组件自身的 1px 边缘间隔。"""
    delegate = next(
        getattr(scroll, name) for name in ("scrollDelagate", "scrollDelegate", "delegate")
        if getattr(scroll, name, None) is not None
    )
    track = delegate.vScrollBar
    wait_until(qt_application, lambda: scroll.verticalScrollBar().maximum() > 0)
    wait_until(qt_application, lambda: track.isVisibleTo(frame))
    wait_for_stable_geometry(qt_application, (frame, scroll, track))
    assert mapped_rect(scroll, frame).right() == frame.rect().right()
    assert 0 <= frame.rect().right() - mapped_rect(track, frame).right() <= 2


def _animation_finished(frame):
    animation = frame._page_transition.animation
    return animation is None or animation.state() == QAbstractAnimation.State.Stopped


@pytest.fixture
def edge_frame(qt_application, monkeypatch):
    settings = _MainFrameSettings()
    monkeypatch.setattr(AppSettings, "instance", classmethod(lambda _cls: settings))
    monkeypatch.setattr(DeviceStore, "get_basic_devices_info", lambda: [])
    monkeypatch.setattr(DeviceStore, "get_full_devices_info", lambda _devices: [])
    monkeypatch.setattr(
        "gui.widgets.adb_client_card.AdbClientSettingCard.start_detection", lambda self: None,
    )
    frame = build_main_frame(
        settings=settings,
        screen_adapter=_FakeScreenAdapter(_FakeScreen("layout", QSize(1920, 1080))),
    )
    frame.show()
    yield frame
    frame._unbind_window_screen()
    frame._close_ready = True
    frame.close()


@pytest.mark.parametrize("size", [(1120, 720), (860, 500)])
@pytest.mark.parametrize("route", ["home", "settings", "tasks", "devices", "apps", "system"])
def test_page_scroll_reaches_content_right_and_bottom(edge_frame, qt_application, route, size):
    """页面外壳铺满材质面，正文留白不能将整根滚动条挤回页面内部。"""

    frame = edge_frame
    frame.resize(*size)
    frame._on_nav_requested(route)
    if route == "home":
        scroll = frame._home_page
    elif route == "settings":
        scroll = frame._settings_page
    elif route == "tasks":
        scroll = frame._task_page._scroll
    else:
        scroll = frame._workspace_feature_hosts[route].overview.body
    wait_until(qt_application, lambda: scroll.isVisibleTo(frame))
    wait_until(qt_application, lambda: _animation_finished(frame))
    surface = frame._content_surface
    wait_for_stable_geometry(qt_application, (surface, scroll, scroll.viewport()))
    rect = mapped_rect(scroll, surface)
    assert surface.width() - rect.right() - 1 == 0
    assert surface.height() - rect.bottom() - 1 == 0
    assert scroll.horizontalScrollBar().maximum() == 0
    assert mapped_rect(surface, frame).right() == frame.rect().right()
    # 用真实正文制造纵向溢出，检查可见覆盖轨道而非隐藏的原生 QScrollBar。
    scroll.widget().setMinimumHeight(1400)
    _assert_visible_track_at_window_edge(frame, scroll, qt_application)


def test_task_timeline_track_reaches_edge_without_moving_cards(edge_frame, qt_application):
    """任务变多时由内层时间线滚动，卡片右边缘仍与页头搜索框对齐。"""
    from services.tasks.action_results import ActionResult, ActionSpec

    frame = edge_frame
    frame.resize(860, 500)
    frame._on_nav_requested("tasks")
    page = frame._task_page
    spec = ActionSpec("install", "apps.packages", "安装应用")
    for index in range(12):
        page.present_action_result(ActionResult(
            str(index), spec, (), index, state="succeeded", finished_at=index + 1,
        ))
    wait_until(qt_application, lambda: _animation_finished(frame))
    _assert_visible_track_at_window_edge(frame, page.table.view, qt_application)
    card = page.table.rows["action:0"].card
    assert mapped_rect(card, frame).right() == mapped_rect(page.search_edit, frame).right()
    assert frame.rect().right() - mapped_rect(card, frame).right() == 20


@pytest.mark.parametrize("size", [(1120, 720), (860, 500)])
@pytest.mark.parametrize("section,feature,view", [
    ("apps", "manager", "icons"),
    ("apps", "manager", "table"),
    ("devices", "files", "table"),
    ("devices", "remote", "page"),
    ("apps", "media", "page"),
    ("system", "logcat", "text"),
    ("system", "performance", "page"),
])
def test_feature_scroll_track_reaches_main_window_edge(
    edge_frame, qt_application, monkeypatch, section, feature, view, size,
):
    """真实路由和页面组成完整布局链，列表长内容不应使右侧轨道内缩。"""
    from gui.features.app_manager import AppManagerPage
    from gui.features.app_manager.icons import AppManagerIcons
    from gui.features.file_explorer import FileExplorerPage

    # 只截断设备 I/O，保留页面工厂、宿主、真实列表和全部布局逻辑。
    monkeypatch.setattr(AppManagerPage, "_load_apps", lambda self: None)
    monkeypatch.setattr(AppManagerPage, "_schedule_visible_detail_load", lambda self: None)
    monkeypatch.setattr(AppManagerIcons, "schedule", lambda self: None)
    monkeypatch.setattr(FileExplorerPage, "_refresh", lambda self: None)
    frame = edge_frame
    frame.resize(*size)
    host = frame._workspace_feature_hosts[section]
    requires_device = feature not in {"remote", "media"}
    if requires_device:
        host.set_device_context(["demo-edge"], ["demo-edge"])
    assert frame._open_workspace_feature(
        section, feature, device_id="demo-edge" if requires_device else "",
    )
    page = host.stack.currentWidget()
    wait_until(qt_application, lambda: page.isVisibleTo(frame))
    wait_until(qt_application, lambda: _animation_finished(frame))
    if feature == "manager":
        page._populate([
            (f"应用 {index}", f"com.example.edge{index}", "Enabled", "User")
            for index in range(100)
        ])
        if view == "table":
            page.view_toggle.click()
        scroll = page.icon_list if view == "icons" else page.tree
    elif feature == "files":
        page._on_ls_result("\n".join(
            f"-rw-r--r-- 1 shell shell 2048 Sep 05 file-{index}.txt"
            for index in range(100)
        ), False)
        scroll = page.table
    elif feature == "logcat":
        page.output.setPlainText("\n".join(f"日志记录 {index}" for index in range(100)))
        scroll = page.output
    else:
        scroll = page.body if feature == "remote" else host.content_scroll
        # 表单和画布使用宿主滚动；扩大真实内容以模拟超出短窗的阅读区域。
        scroll.widget().setMinimumHeight(1400)
    _assert_visible_track_at_window_edge(frame, scroll, qt_application)
    if feature in {"files", "manager"}:
        # 文件工具栏与表头的可见内容在边界内 10px，应用列表从控件左侧开始。
        expected_start = 10 if feature == "files" else 20
        assert mapped_rect(scroll, frame._content_surface).left() == expected_start
        footer = page.status_bar if feature == "files" else page._command_bar
        assert frame.rect().bottom() - mapped_rect(footer, frame).bottom() == 8
        assert frame.rect().right() - mapped_rect(scroll.viewport(), frame).right() == 20
        header = scroll.horizontalHeader() if feature == "files" else scroll.header()
        assert frame.rect().right() - mapped_rect(header, frame).right() == 20
    if feature == "files":
        assert mapped_rect(page.status_bar, frame._content_surface).left() == 20


@pytest.mark.parametrize("route", ["settings", "devices"])
def test_reading_content_keeps_inset_while_scrollbar_reaches_edge(
    edge_frame, qt_application, route,
):
    """设置卡和设备工具栏共享阅读起点，滚动条显示不能改变该起点。"""

    frame = edge_frame
    frame.resize(1120, 640)
    frame._on_nav_requested(route)
    if route == "settings":
        scroll, content = frame._settings_page, frame._settings_page.save_card
    else:
        scroll, content = frame._device_scroll_area, frame._device_hub.toolbar
    wait_until(qt_application, lambda: content.isVisibleTo(frame))
    wait_until(qt_application, lambda: _animation_finished(frame))
    wait_for_stable_geometry(qt_application, (scroll, content))
    assert content.mapTo(scroll.viewport(), QPoint()).x() == 20
    assert mapped_rect(content, scroll.viewport()).right() == scroll.viewport().width() - 21


@pytest.mark.parametrize("route", ["devices", "performance"])
def test_workspace_scroll_reuses_visible_pixels(edge_frame, qt_application, route):
    """小幅滚动需补绘新露出的内容，稳定的屏内控件不应每一步都被重画。"""
    frame = edge_frame
    frame.resize(1000, 540)
    if route == "devices":
        frame._on_devices_updated([f"demo-{index}" for index in range(10)])
        frame._on_nav_requested("devices")
        scroll = frame._device_scroll_area
        content = frame._device_hub.toolbar
    else:
        host = frame._workspace_feature_hosts["system"]
        host.set_device_context(["demo"], ["demo"])
        assert frame._open_workspace_feature("system", "performance", device_id="demo")
        scroll = host.content_scroll
        page = host.stack.currentWidget()
        content = page.header_card
        page.monkey_check.click()
        page._monkey_reveal.finish()
    wait_until(qt_application, lambda: (
        content.isVisibleTo(frame) and _animation_finished(frame)
        and frame.left_panel._responsive_coordinator.diagnostics.stable
    ))
    _assert_visible_track_at_window_edge(frame, scroll, qt_application)
    body = scroll.widget()
    bar = scroll.verticalScrollBar()
    bar.setValue(0)
    wait_for_stable_geometry(qt_application, (scroll, content, body))
    for width in (1000, 930):
        frame.resize(width, 540)
        wait_for_stable_geometry(qt_application, (scroll, content, body))
        rect = mapped_rect(content, scroll)
        assert rect.left() == scroll.width() - rect.right() - 1 == 20
        assert scroll.horizontalScrollBar().maximum() == 0
    assert bar.maximum() >= 64
    # 各档缩放下都保留原始像素位移。分数缩放时非整像素移动由 Qt 回退为完整绘制。
    _wheel(qt_application, scroll.viewport(), 0, pixel=QPoint(0, -15),
           phase=Qt.ScrollPhase.ScrollUpdate)
    qt_application.processEvents()
    assert bar.value() == 15 and mapped_rect(content, scroll).top() == rect.top() - 15
    bar.setValue(0)
    qt_application.processEvents()

    class PaintProbe(QObject):
        def eventFilter(self, watched, event):
            if event.type() == QEvent.Type.Paint:
                rect = event.rect()
                if rect.width() > scroll.width() // 2:
                    heights.append(rect.height())
            return False

    # 16 在 100% 至 200% 的所有受支持档位都能映射到整数物理像素。
    probe = PaintProbe()
    heights = []
    body.installEventFilter(probe)
    try:
        for step in range(1, 5):
            _wheel(qt_application, scroll.viewport(), 0, pixel=QPoint(0, -16),
                   phase=Qt.ScrollPhase.ScrollUpdate)
            qt_application.processEvents()
            assert bar.value() == step * 16
            assert mapped_rect(content, scroll).top() == rect.top() - step * 16
    finally:
        body.removeEventFilter(probe)
    assert heights and min(heights) <= 16, heights
    assert sum(h >= scroll.viewport().height() // 2 for h in heights) < 2, heights


def test_performance_scroll_restores_shared_page_geometry(edge_frame, qt_application):
    """切出性能页要归还完整视口，切回和换设备不能再次扣除相同的留白。"""
    frame = edge_frame
    frame.resize(930, 540)
    host = frame._workspace_feature_hosts["system"]
    host.set_device_context(["first", "second"], ["first"])
    scroll = host.content_scroll
    stack = host.stack
    initial_maximum = stack.maximumWidth()
    initial_margins = scroll.viewportMargins()
    for device in ("first", "second", "first"):
        assert frame._open_workspace_feature("system", "performance", device_id=device)
        page = stack.currentWidget()
        wait_until(qt_application, lambda: page.isVisibleTo(frame) and _animation_finished(frame))
        wait_for_stable_geometry(qt_application, (scroll, stack, page.header_card))
        assert mapped_rect(page.header_card, scroll).left() == 20
        assert page.header_card.width() == scroll.width() - 40
        assert scroll.horizontalScrollBar().maximum() == 0
        scroll.verticalScrollBar().setValue(scroll.verticalScrollBar().maximum())
        wait_for_stable_geometry(qt_application, (scroll, stack, page.log_view))
        assert mapped_rect(page.log_view, scroll).bottom() < scroll.viewport().height()
        assert host.show_overview()
        wait_for_stable_geometry(qt_application, (scroll, stack))
        assert stack.maximumWidth() == initial_maximum
        assert scroll.viewportMargins() == initial_margins
        assert stack.width() == scroll.viewport().width()
        assert not stack.testAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
        assert scroll.verticalScrollBar().value() == 0


@pytest.mark.parametrize("closing", [False, True])
def test_session_state_card_keeps_reading_insets(edge_frame, qt_application, closing):
    """等待设备和关闭中的状态卡也保持阅读留白，按钮在短窗中仍可见。"""

    frame = edge_frame
    frame.resize(860, 500)
    assert frame._open_workspace_feature("devices", "files")
    host = frame._workspace_feature_hosts["devices"]
    state = host.closing_page if closing else host.no_device_page
    if closing:
        host.stack.setCurrentWidget(state)
    wait_until(qt_application, lambda: _animation_finished(frame))
    wait_for_stable_geometry(qt_application, (host.content_scroll, state))
    assert state.card.isVisibleTo(frame)
    rect = mapped_rect(state.card, host.content_scroll.viewport())
    assert rect.left() == 20
    assert host.content_scroll.viewport().width() - rect.right() - 1 == 20
    assert host.content_scroll.viewport().height() - rect.bottom() - 1 == 24
    button = state.back_button if closing else state.choose_button
    assert host.content_scroll.viewport().rect().contains(
        mapped_rect(button, host.content_scroll.viewport()),
    )
