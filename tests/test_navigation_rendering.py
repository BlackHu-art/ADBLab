"""验证导航折叠后仍绘制当前主题背景与图标。"""

from types import SimpleNamespace

import pytest
from PySide6.QtCore import QAbstractAnimation, QCoreApplication, QEvent, QPoint, QPointF, QSize, Qt
from PySide6.QtGui import QColor, QImage, QPainter, QPen
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QApplication, QWidget
from qfluentwidgets import FluentWindow, NavigationDisplayMode

from core.exec import CommandResult, CommandRunner
from core.settings_manager import AppSettings
from gui import window_effects
from gui.styles import BaseStyles
from models.device_store import DeviceStore
from tests.test_accessibility_contract import _contrast_ratio
from tests.test_main_window_layout import (
    _FakeScreen,
    _FakeScreenAdapter,
    _MainFrameSettings,
    build_main_frame,
)
from tests.ui_geometry_helpers import wait_for_stable_geometry, wait_until


def _navigation_background_pixel(frame, panel_point=None):
    """取顶部空白边距，避开当前项高亮和导航按钮。"""
    point = frame.navigationInterface.panel.mapTo(frame, panel_point or QPoint(1, 5))
    image = frame.grab().toImage()
    scale = image.devicePixelRatio()
    return image.pixelColor(round(point.x() * scale), round(point.y() * scale))


@pytest.mark.parametrize("theme_name", ["Light", "Dark"])
@pytest.mark.parametrize("mica", [False, True])
def test_navigation_menu_keeps_readable_theme_surface_without_duplicate_acrylic(
    qt_application, monkeypatch, theme_probe_frame, controlled_mica_backend, theme_name, mica,
):
    """常驻侧栏沿用外框材质，云母和主题切换都不能重开截图模糊。"""
    monkeypatch.setattr(
        "gui.widgets.adb_client_card.AdbClientSettingCard.start_detection", lambda _self: None,
    )
    frame = theme_probe_frame(theme_name, mica, width=900)
    panel = frame.navigationInterface.panel
    acrylic_calls = []
    monkeypatch.setattr(
        panel.acrylicBrush, "grabImage", lambda *_args: acrylic_calls.append("grab"),
    )
    monkeypatch.setattr(panel.acrylicBrush, "paint", lambda *_args: acrylic_calls.append("paint"))
    opposite = "Dark" if theme_name == "Light" else "Light"

    for current_theme in (theme_name, opposite, theme_name):
        BaseStyles.switch_theme(current_theme)
        frame._expand_navigation_panel(use_animation=False)
        qt_application.processEvents()

        assert frame.isMicaEffectEnabled() is mica
        assert panel.displayMode == NavigationDisplayMode.EXPAND
        assert not panel.isAcrylicEnabled()
        _assert_navigation_menu_readable(frame, current_theme)
        assert acrylic_calls == []
        panel.collapse()
        wait_until(
            qt_application,
            lambda: panel.displayMode == NavigationDisplayMode.COMPACT
            and panel.expandAni.state() == QAbstractAnimation.State.Stopped,
        )

    # 系统拒绝请求时按实际关闭状态回退，不能因为设置仍为 True 而留下透明菜单。
    frame.setMicaEffectEnabled(False)
    monkeypatch.setattr(FluentWindow, "setMicaEffectEnabled", lambda _window, _enabled: None)
    frame.setMicaEffectEnabled(True)
    frame._expand_navigation_panel(use_animation=False)
    qt_application.processEvents()
    assert not frame.isMicaEffectEnabled()
    assert not panel.isAcrylicEnabled()
    assert frame.navigationInterface.autoFillBackground()
    _assert_navigation_menu_readable(frame, theme_name)
    assert acrylic_calls == []


def _assert_navigation_menu_readable(frame, theme_name):
    """验证实际合成底色和真实文字像素，避免只检查 Acrylic 开关却漏掉空白菜单。"""
    panel = frame.navigationInterface.panel
    assert panel.parentWidget() is frame.navigationInterface
    assert frame._content_surface.x() == panel.width() == panel.expandWidth
    shell = QColor(BaseStyles.color_for(theme_name, "WINDOW_BG"))
    expected = frame.backgroundColor if frame._has_translucent_chrome() else shell
    assert _navigation_background_pixel(frame, QPoint(2, 20)) == expected
    assert _navigation_background_pixel(frame, QPoint(panel.width() - 24, 15)) == expected
    item = panel.items["settingsPage"].widget
    visual = getattr(item, "itemWidget", item)
    assert visual.isVisibleTo(frame)
    assert not visual.isCompacted
    image = visual.grab().toImage()
    scale = image.devicePixelRatio()
    # 排除左侧图标、外缘和滚动条，只计算文字区域的高对比像素。
    text_pixels = sum(
        image.pixelColor(x, y).alpha() == 255
        and abs(image.pixelColor(x, y).lightness() - shell.lightness()) >= 128
        for y in range(round(5 * scale), image.height() - round(5 * scale))
        for x in range(round(44 * scale), image.width() - round(12 * scale))
    )
    assert text_pixels >= 20, (theme_name, text_pixels)


@pytest.mark.parametrize("theme_name", ["Light", "Dark"])
@pytest.mark.parametrize("transition", ["resize", "menu"])
@pytest.mark.parametrize("mica", [False, True])
def test_navigation_collapse_preserves_theme_surface(
    qt_application, monkeypatch, theme_name, transition, mica
):
    """缩窗和侧栏收窄后，紧凑导航必须保留当前主题与材质。"""
    settings = _MainFrameSettings()
    settings.values.update(
        window_width=1440 if transition == "resize" else 900,
        window_height=960,
        mica_enabled=mica,
    )
    adapter = _FakeScreenAdapter(_FakeScreen("navigation-test", QSize(1800, 1200)))
    BaseStyles.switch_theme(theme_name)
    frame = build_main_frame(screen_adapter=adapter, settings=settings)
    panel = frame.navigationInterface.panel
    try:
        frame.show()
        frame._on_nav_requested("apps")
        wait_until(
            qt_application,
            lambda: panel.displayMode == NavigationDisplayMode.COMPACT
            and panel.expandAni.state() == QAbstractAnimation.State.Stopped,
        )
        # 消费首次 show 的延迟材质刷新，再用实色标记裸露的原生材质表面。
        qt_application.processEvents()
        if frame._has_translucent_chrome():
            monkeypatch.setattr(frame, "_normalBackgroundColor", lambda: QColor("#315879"))
            frame.backgroundColorAni.stop()
            frame.setBackgroundColor(QColor("#315879"))
        background = _navigation_background_pixel(frame)
        assert background.alpha() == 255

        panel.menuButton.click()
        wait_until(
            qt_application,
            lambda: panel.displayMode == NavigationDisplayMode.EXPAND
            and panel.expandAni.state() == QAbstractAnimation.State.Stopped,
        )
        if transition == "resize":
            frame.resize(840, 640)
            wait_until(qt_application, lambda: not frame._navigation_layout_timer.isActive())
            assert panel.displayMode == NavigationDisplayMode.EXPAND
        panel.menuButton.click()
        wait_until(
            qt_application,
            lambda: panel.displayMode == NavigationDisplayMode.COMPACT
            and panel.expandAni.state() == QAbstractAnimation.State.Stopped,
        )

        assert panel.width() == 42
        assert panel.parentWidget() is frame.navigationInterface
        assert panel.menuButton.isVisibleTo(frame)
        assert _navigation_background_pixel(frame) == background
    finally:
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()


@pytest.mark.parametrize(
    "width,font_size,theme_name", [(900, 12, "Light"), (1600, 22, "Dark")],
)
def test_navigation_animation_keeps_top_scroll_and_bottom_icon_columns_aligned(
    qt_application, width, font_size, theme_name,
):
    """逐帧验证真实导航坐标；可在独立进程设置 QT_SCALE_FACTOR 验收不同缩放。"""
    settings = _MainFrameSettings()
    settings.values.update(
        window_width=width, window_height=750, ui_font_size=font_size, mica_enabled=False,
    )
    BaseStyles.switch_theme(theme_name)
    frame = build_main_frame(
        screen_adapter=_FakeScreenAdapter(_FakeScreen("navigation-columns", QSize(1920, 1080))),
        settings=settings,
    )
    panel = frame.navigationInterface.panel
    items = [panel.items[key].widget for key in ("homePage", "appsPage", "settingsPage")]
    visuals = [item.itemWidget for item in items]

    def assert_columns(stage):
        columns = [widget.mapTo(frame, QPoint()).x() for widget in visuals]
        assert panel.scrollArea.horizontalScrollBar().value() == 0, (stage, columns)
        assert max(columns) - min(columns) <= 2, (stage, columns)
        assert all(column >= 0 for column in columns), (stage, columns)

    try:
        frame.show()
        wait_for_stable_geometry(qt_application, (frame, panel))
        frame._on_nav_requested("apps")
        if panel.displayMode != NavigationDisplayMode.COMPACT:
            frame._toggle_navigation_panel()
            wait_until(
                qt_application,
                lambda: panel.displayMode == NavigationDisplayMode.COMPACT
                and panel.expandAni.state() == QAbstractAnimation.State.Stopped,
            )
        for cycle in range(2):
            for direction in ("expand", "collapse"):
                panel.menuButton.click()
                assert panel.expandAni.state() == QAbstractAnimation.State.Running
                panel.expandAni.pause()
                for fraction in (0.0, 0.25, 0.5, 0.99):
                    panel.expandAni.setCurrentTime(int(panel.expandAni.duration() * fraction))
                    qt_application.processEvents()
                    assert_columns((cycle, direction, fraction))
                panel.expandAni.resume()
                wait_until(
                    qt_application,
                    lambda: panel.expandAni.state() == QAbstractAnimation.State.Stopped,
                )
                wait_for_stable_geometry(qt_application, (panel, panel.scrollWidget))
                assert_columns((cycle, direction, "finished"))
        assert panel.displayMode == NavigationDisplayMode.COMPACT
        assert panel.width() == 42
    finally:
        panel.expandAni.stop()
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()


@pytest.mark.parametrize("theme_name", ["Light", "Dark"])
@pytest.mark.parametrize("mica", [False, True])
def test_navigation_animation_keeps_entry_positions_stable(
    qt_application, monkeypatch, theme_probe_frame, theme_name, mica,
):
    """固定生效材质验证 Qt 布局，顶部、中部和底部入口不能随侧栏宽度跳动。"""
    frame = theme_probe_frame(theme_name, mica, width=900)
    monkeypatch.setattr(frame, "isMicaEffectEnabled", lambda: mica)
    frame._sync_material_surface_styles()
    panel = frame.navigationInterface.panel
    items = {
        "menu": panel.menuButton,
        **{
            key: getattr(panel.items[key].widget, "itemWidget", panel.items[key].widget)
            for key in ("homePage", "devicesPage", "appsPage", "tasksPage", "settingsPage")
        },
    }

    def positions():
        return {
            key: (widget.mapTo(frame, QPoint()).toTuple(), widget.height())
            for key, widget in items.items()
        }

    try:
        wait_for_stable_geometry(qt_application, (frame, panel, panel.scrollWidget))
        assert panel.displayMode == NavigationDisplayMode.COMPACT
        initial = positions()
        for cycle in range(2):
            for direction in ("expand", "collapse"):
                panel.menuButton.click()
                panel.expandAni.pause()
                for fraction in (0.0, 0.25, 0.5, 0.99):
                    panel.expandAni.setCurrentTime(int(panel.expandAni.duration() * fraction))
                    qt_application.processEvents()
                    assert positions() == initial, (cycle, direction, fraction)
                panel.expandAni.resume()
                wait_until(
                    qt_application,
                    lambda: panel.expandAni.state() == QAbstractAnimation.State.Stopped,
                )
                wait_for_stable_geometry(qt_application, (panel, panel.scrollWidget))
                assert positions() == initial, (cycle, direction, "finished")
        assert panel.displayMode == NavigationDisplayMode.COMPACT
    finally:
        panel.expandAni.stop()


def test_navigation_collapse_keeps_reference_button_width_until_animation_finishes(qt_application):
    """参考导航在收缩结束才提交 compact，选中背景不能先骤缩成 40px。"""
    settings = _MainFrameSettings()
    settings.values.update(window_width=900, window_height=750, mica_enabled=False)
    frame = build_main_frame(settings=settings)
    panel = frame.navigationInterface.panel
    item = panel.items["appsPage"].widget
    try:
        frame.show()
        wait_for_stable_geometry(qt_application, (frame, panel))
        panel.menuButton.click()
        wait_until(
            qt_application,
            lambda: panel.displayMode == NavigationDisplayMode.EXPAND
            and panel.expandAni.state() == QAbstractAnimation.State.Stopped,
        )
        expanded_width = item.width()
        assert expanded_width > 40
        panel.menuButton.click()
        panel.expandAni.pause()
        for fraction in (0.0, 0.5, 0.99):
            panel.expandAni.setCurrentTime(int(panel.expandAni.duration() * fraction))
            qt_application.processEvents()
            assert item.width() == expanded_width
            assert not item.isCompacted
        panel.expandAni.resume()
        wait_until(
            qt_application,
            lambda: panel.displayMode == NavigationDisplayMode.COMPACT
            and panel.expandAni.state() == QAbstractAnimation.State.Stopped,
        )
        assert item.isCompacted
        assert item.width() == 40
    finally:
        panel.expandAni.stop()
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()


def test_wide_navigation_manual_collapse_waits_for_user_to_reopen(qt_application):
    """宽窗手动收起应保持紧凑，尾沿布局通知不能重新覆盖用户选择。"""
    settings = _MainFrameSettings()
    settings.values.update(window_width=1600, window_height=900, mica_enabled=False)
    adapter = _FakeScreenAdapter(_FakeScreen("navigation-test", QSize(1920, 1080)))
    frame = build_main_frame(screen_adapter=adapter, settings=settings)
    panel = frame.navigationInterface.panel
    try:
        frame.show()
        wait_for_stable_geometry(qt_application, (frame, frame._content_surface))
        stable_size = frame.size()
        assert stable_size.width() == 1600
        assert panel.displayMode == NavigationDisplayMode.COMPACT
        panel.menuButton.click()
        wait_until(
            qt_application,
            lambda: panel.displayMode == NavigationDisplayMode.EXPAND
            and panel.expandAni.state() == QAbstractAnimation.State.Stopped,
        )
        wait_for_stable_geometry(qt_application, (frame, frame._content_surface))
        # 模拟原生首次显示后尚未消费的宽度协调，不让用户选择被尾沿 timer 覆盖。
        frame._navigation_layout_timer.start(1)
        finished = QSignalSpy(panel.expandAni.finished)
        panel.menuButton.click()
        wait_until(qt_application, lambda: finished.count() == 1)
        # 消费动画结束后排队的布局事件，确认收起不是一帧过渡状态。
        QTest.qWait(panel.expandAni.duration() + 100)
        assert panel.displayMode == NavigationDisplayMode.COMPACT
        assert panel.width() == 42
        assert frame.size() == stable_size

        panel.menuButton.click()
        wait_until(
            qt_application,
            lambda: panel.displayMode == NavigationDisplayMode.EXPAND
            and panel.expandAni.state() == QAbstractAnimation.State.Stopped,
        )
        assert panel.width() == panel.expandWidth
    finally:
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()


@pytest.fixture
def theme_probe_frame(qt_application, monkeypatch):
    """主题与导航探针隔离设置和设备快照，不触及真实用户配置。"""
    frames = []
    monkeypatch.setattr(DeviceStore, "get_basic_devices_info", lambda: [])
    monkeypatch.setattr(DeviceStore, "get_full_devices_info", lambda _devices: [])

    def build(theme_name, mica, *, width=1320):
        settings = _MainFrameSettings()
        settings.values.update(
            theme="Light", mica_enabled=mica, window_width=width, window_height=860
        )
        monkeypatch.setattr(AppSettings, "instance", classmethod(lambda _cls: settings))
        BaseStyles.switch_theme("Light")
        frame = build_main_frame(
            settings=settings,
            screen_adapter=_FakeScreenAdapter(_FakeScreen("theme-probe", QSize(1920, 1080))),
        )
        frames.append(frame)
        frame.show()
        qt_application.processEvents()
        BaseStyles.switch_theme(theme_name)
        qt_application.processEvents()
        if frame.isMicaEffectEnabled():
            original_background = frame._normalBackgroundColor
            monkeypatch.setattr(
                frame, "_normalBackgroundColor",
                lambda: QColor("#315879") if frame.isMicaEffectEnabled() else original_background(),
            )
            # 探针以固定颜色代替 DWM；停止创建期旧时钟，避免采样时又被写回透明色。
            frame.backgroundColorAni.stop()
            frame.setBackgroundColor(QColor("#315879"))
        return frame

    yield build
    for frame in frames:
        # 探针绕过正常关窗协调，须等懒加载页面的目录线程等资源全部释放。
        hosts = tuple(frame._workspace_feature_hosts.values())
        for host in hosts:
            host.shutdown()
        wait_until(qt_application, lambda: all(not host.registry.keys() for host in hosts))
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()
        frame.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def _mica_content_color(background, theme_name):
    """独立合成设计约定的单层白色：浅色 25%，深色沿用 8/255。"""
    image = QImage(1, 1, QImage.Format.Format_RGB32)
    image.fill(background)
    painter = QPainter(image)
    painter.fillRect(image.rect(), QColor(255, 255, 255, 64 if theme_name == "Light" else 8))
    painter.end()
    return image.pixelColor(0, 0)


def _expected_content_color(_frame):
    """主窗两种原生材质都只作用于外壳，正文不应混入任何桌面色。"""
    return QColor(BaseStyles.color("CONTENT_BG"))


@pytest.mark.parametrize(("theme_name", "shell", "content"), [
    ("Light", "#EAEDF1", "#F3F5F8"), ("Dark", "#141414", "#181818"),
])
def test_solid_window_and_content_use_neutral_theme(theme_probe_frame, theme_name, shell, content):
    frame = theme_probe_frame(theme_name, False)
    assert frame.backgroundColor == QColor(shell)
    assert _navigation_background_pixel(frame) == QColor(shell)
    frame._on_nav_requested("tasks")
    animation = frame._page_transition.animation
    animation.setCurrentTime(animation.duration())
    assert not frame._settings_page.viewport().autoFillBackground()
    assert not frame._apps_page.autoFillBackground()
    assert _expected_content_color(frame) == QColor(content)
    _assert_stack_gap_matches_surface(frame, theme_name)


@pytest.mark.parametrize(("theme", "reduce_transparency"), [
    ("Light", False), ("Dark", False), ("Dark", True),
])
def test_cocoa_frosted_chrome_preference_only_affects_the_window_shell(
    qt_application, theme_probe_frame, monkeypatch, theme, reduce_transparency,
):
    """在实际 Cocoa 主窗操作开关，正文始终承载同一层原有实色。"""
    if qt_application.platformName() != "cocoa":
        pytest.skip("需要 macOS 原生窗口验证 AppKit 与 Qt 的叠放")
    monkeypatch.setattr(
        "gui.macos_window_material._reduce_transparency", lambda _workspace: reduce_transparency,
    )
    frame = theme_probe_frame(theme, True)
    page = frame._settings_page
    frame._on_nav_requested("settings")
    wait_until(qt_application, lambda: (
        frame._page_transition.animation.state() == QAbstractAnimation.State.Stopped
    ))
    card = page.mica_card
    assert card.titleLabel.text() == "窗口磨砂" and card.isEnabled()
    page.ensureWidgetVisible(card)
    shell = (frame.titleBar, frame.navigationInterface, frame.navigationInterface.panel)
    original_size = frame.size()
    for requested in (True, False, True):
        if card.isChecked() != requested:
            QTest.mouseClick(card.switchButton.indicator, Qt.MouseButton.LeftButton)
            qt_application.processEvents()
        assert card.isChecked() is requested
        assert AppSettings.instance().get("mica_enabled") is requested
        active = requested and not reduce_transparency
        assert frame.backgroundColor.alpha() == (166 if active else 255)
        assert all(widget.autoFillBackground() is (not active) for widget in shell)
        assert not frame.isMicaEffectEnabled()
        # 切到设备页，从无遮挡的滚动区外缘采色，避开设置页的背景图。
        frame._on_nav_requested("devices")
        wait_until(qt_application, lambda: (
            frame._page_transition.animation.state() == QAbstractAnimation.State.Stopped
        ))
        image = frame.grab().toImage()
        point = frame._content_surface.mapTo(frame, QPoint(frame._content_surface.width() - 4, 8))
        assert image.pixelColor(point * image.devicePixelRatio()) == QColor(
            BaseStyles.color("CONTENT_BG")
        )
        assert frame.size() == original_size
        frame._on_nav_requested("settings")
        wait_until(qt_application, lambda: (
            frame._page_transition.animation.state() == QAbstractAnimation.State.Stopped
        ))


def _assert_stack_gap_matches_surface(frame, context):
    """整窗合成取材质空白区，避开横幅、控件和圆角的抗锯齿。"""
    image = frame.grab().toImage()
    scale = image.devicePixelRatio()
    expected = _expected_content_color(frame)
    page = frame.stackedWidget.currentWidget()
    for fraction in (0.25, 0.5, 0.75):
        if page is frame._settings_page:
            # 设置页顶部现在有渐变横幅，改取横幅下方左侧的内容边距。
            top = page.banner._builtin_height()
            viewport = page.viewport()
            assert top < viewport.height()
            gap = QPoint(2, round(top + (viewport.height() - top) * fraction))
            assert page.widget().childAt(page.widget().mapFrom(viewport, gap)) is None
            point = viewport.mapTo(frame, gap)
        else:
            point = frame.stackedWidget.mapTo(
                frame, QPoint(round(frame.stackedWidget.width() * fraction), 2)
            )
        actual = image.pixelColor(round(point.x() * scale), round(point.y() * scale))
        assert actual == expected, (context, point, actual.name(), actual.alpha(), expected.name())


@pytest.mark.parametrize("theme_name", ["Light", "Dark"])
def test_mica_toggle_reveals_backdrop_and_restores_opaque_surfaces(
    theme_probe_frame, controlled_mica_backend, theme_name,
):
    """用可控根背景代替 DWM，验证系统材质只影响标题和导航。"""
    frame = theme_probe_frame(theme_name, False)
    frame._on_nav_requested("tasks")
    animation = frame._page_transition.animation
    animation.setCurrentTime(animation.duration())
    backdrop = QColor("#315879")
    frame.setMicaEffectEnabled(True)
    tint = QColor(BaseStyles.color("CONTENT_BG"))
    tint.setAlphaF(0.65)
    assert frame.backgroundColor == tint
    frame.setBackgroundColor(backdrop)

    assert frame.isMicaEffectEnabled()
    assert not frame.titleBar.autoFillBackground()
    assert not frame.navigationInterface.autoFillBackground()
    assert not frame.navigationInterface.panel.autoFillBackground()
    assert not frame._settings_page.viewport().autoFillBackground()
    assert _navigation_background_pixel(frame) == backdrop

    image = frame.grab().toImage()
    scale = image.devicePixelRatio()
    point = frame.stackedWidget.mapTo(frame, QPoint(frame.stackedWidget.width() // 2, 2))
    content_color = image.pixelColor(round(point.x() * scale), round(point.y() * scale))
    assert content_color != QColor(BaseStyles.color("WINDOW_BG"))
    assert content_color != backdrop
    assert content_color == QColor(BaseStyles.color("CONTENT_BG"))

    frame.setMicaEffectEnabled(False)
    assert not frame.isMicaEffectEnabled()
    assert frame.titleBar.autoFillBackground()
    assert frame.navigationInterface.autoFillBackground()
    assert frame.navigationInterface.panel.autoFillBackground()
    assert _navigation_background_pixel(frame) == QColor(BaseStyles.color("WINDOW_BG"))
    _assert_stack_gap_matches_surface(frame, "mica disabled")


@pytest.fixture
def controlled_mica_backend(monkeypatch, without_cocoa_glass):
    """只替换平台 DWM 能力边界，Qt 材质合成与不支持路径分别验证。"""
    def set_native_mica(window, enabled):
        window._isMicaEnabled = enabled
        window.setBackgroundColor(window._normalBackgroundColor())

    monkeypatch.setattr(FluentWindow, "setMicaEffectEnabled", set_native_mica)
    monkeypatch.setattr(window_effects, "sync_mica_backdrop", lambda *_args: True)


@pytest.mark.parametrize("theme", ["Light", "Dark"])
def test_mica_keeps_content_neutral_and_readable_for_different_backdrops(
    qt_application, monkeypatch, theme_probe_frame, controlled_mica_backend, theme,
):
    """改变云母底色时正文保持与 macOS 一致，主要文字和次要文字都有足够对比度。"""
    frame = theme_probe_frame(theme, True)
    assert frame.isMicaEffectEnabled()
    frame._on_nav_requested("tasks")
    animation = frame._page_transition.animation
    animation.setCurrentTime(animation.duration())
    sources = tuple(QColor(value) for value in ("#DCE5EF", "#E8E2DC", "#D0D0D0", "#F4F4F4"))
    for source in sources:
        monkeypatch.setattr(frame, "_normalBackgroundColor", lambda color=source: color)
        frame._refresh_window_chrome_theme()
        qt_application.processEvents()
        point = frame.stackedWidget.mapTo(frame, QPoint(frame.stackedWidget.width() // 2, 2))
        rendered = frame.grab().toImage()
        scale = rendered.devicePixelRatio()
        sample = rendered.pixelColor(round(point.x() * scale), round(point.y() * scale))
        assert sample == QColor("#F3F5F8" if theme == "Light" else "#181818")
        assert sample.alpha() == 255
        assert _navigation_background_pixel(frame) == source
        for token in ("TEXT_PRIMARY", "TEXT_SECONDARY"):
            assert _contrast_ratio(BaseStyles.color(token), sample.name()) >= 4.5


def test_unsupported_mica_request_keeps_opaque_surfaces(
    monkeypatch, theme_probe_frame, without_cocoa_glass,
):
    """上游拒绝不支持的平台请求时，Qt 表面仍按实际关闭状态绘制。"""
    frame = theme_probe_frame("Light", False)
    monkeypatch.setattr(FluentWindow, "setMicaEffectEnabled", lambda _window, _enabled: None)
    frame._on_nav_requested("tasks")
    animation = frame._page_transition.animation
    animation.setCurrentTime(animation.duration())

    frame.setMicaEffectEnabled(True)

    assert not frame.isMicaEffectEnabled()
    assert frame.titleBar.autoFillBackground()
    assert frame.navigationInterface.autoFillBackground()
    assert _navigation_background_pixel(frame) == QColor(BaseStyles.color("WINDOW_BG"))
    _assert_stack_gap_matches_surface(frame, "unsupported mica")


@pytest.mark.parametrize("theme_name", ["Light", "Dark"])
@pytest.mark.parametrize("section", ["apps", "system"])
def test_workspace_scroll_content_preserves_the_window_material(
    qt_application, theme_probe_frame, theme_name, section
):
    """实际工作区内层滚动留白也必须透出内容遮罩，不能只验证外层栈边缘。"""
    frame = theme_probe_frame(theme_name, False)
    frame._on_nav_requested(section)
    animation = frame._page_transition.animation
    animation.setCurrentTime(animation.duration())
    qt_application.processEvents()
    host = frame._workspace_feature_hosts[section]
    wrapper = host.overview.body.widget()

    for mica in (False, True, False):
        frame.setMicaEffectEnabled(mica)
        if frame.isMicaEffectEnabled():
            frame.setBackgroundColor(QColor("#315879"))
        image = frame.grab().toImage()
        scale = image.devicePixelRatio()

        def sample(widget, point):
            mapped = widget.mapTo(frame, point)
            return image.pixelColor(round(mapped.x() * scale), round(mapped.y() * scale))

        expected = sample(frame.stackedWidget, QPoint(frame.stackedWidget.width() // 2, 2))
        assert sample(host.stack, QPoint(2, 2)) == expected
        assert sample(wrapper, QPoint(2, 2)) == expected


@pytest.mark.parametrize("theme_name", ["Light", "Dark"])
@pytest.mark.parametrize("mica", [False, True])
def test_all_navigation_pages_share_material_without_covering_reading_controls(
    qt_application, monkeypatch, theme_probe_frame, theme_name, mica
):
    """审计全部主入口和实际懒页的布局留白，设备及命令由隔离替身提供。"""
    monkeypatch.setattr(CommandRunner, "run", lambda *_args, **_kwargs: CommandResult(True, ""))
    frame = theme_probe_frame(theme_name, mica)
    frame._on_devices_updated(["material-probe-device"])
    frame.left_panel._devices_tab.set_selected_devices(["material-probe-device"])
    checked = []
    for key in frame._navigation_labels:
        frame.navigationInterface.widget(key).click()
        animation = frame._page_transition.animation
        if animation is not None:
            animation.setCurrentTime(animation.duration())
        qt_application.processEvents()
        page = frame.stackedWidget.currentWidget()
        surfaces = []
        bar = frame._global_device_bar
        if bar.isVisibleTo(frame):
            surfaces.append((bar, QPoint(bar.width() // 2, bar.height() - 4)))
        for host in frame._workspace_feature_hosts.values():
            if not host.isVisibleTo(frame):
                continue
            current = host.stack.currentWidget()
            body = getattr(current, "body", None)
            if callable(getattr(body, "widget", None)):
                wrapper = body.widget()
                surfaces.append((wrapper.layout().itemAt(0).widget(), QPoint(2, 2)))
        for name in ("appManagerMasterPanel", "performanceConfig"):
            surface = page.findChild(QWidget, name)
            if surface is not None and surface.isVisibleTo(frame):
                point = QPoint(2, 2)
                if name == "performanceConfig":
                    # 两卡布局的 (2, 2) 落在 headerView 圆角，必须取实际卡片间距。
                    layout = surface.layout()
                    first = layout.itemAt(0).widget().geometry()
                    second = layout.itemAt(1).widget().geometry()
                    if first.right() < second.left():
                        point = QPoint((first.right() + second.left()) // 2, first.center().y())
                    else:
                        assert first.bottom() < second.top()
                        point = QPoint(first.center().x(), (first.bottom() + second.top()) // 2)
                    assert surface.rect().contains(point)
                    assert surface.childAt(point) is None
                surfaces.append((surface, point))
        if key == "tasksPage":
            # 页面已铺到材质面的左上角，避开该处有意保留的 10px 圆角。
            surfaces.append((frame._task_page._scroll.widget(), QPoint(2, 20)))
        image = frame.grab().toImage()
        scale = image.devicePixelRatio()

        def sample(widget, point):
            mapped = widget.mapTo(frame, point)
            return image.pixelColor(round(mapped.x() * scale), round(mapped.y() * scale))

        expected = sample(frame._content_surface, QPoint(frame._content_surface.width() - 3, 20))
        for surface, point in surfaces:
            assert sample(surface, point) == expected, (
                key, surface.objectName(), surface.childAt(point),
            )
        checked.append(key)
    assert len(checked) == 11
    assert set(checked) == {
        "homePage", "devicesPage", "filesPage", "appManagerPage", "appsPage", "screenshotsPage",
        "systemPage", "logcatPage", "performancePage", "tasksPage", "settingsPage",
    }


@pytest.mark.parametrize("theme_name", ["Light", "Dark"])
@pytest.mark.parametrize("mica", [False, True])
def test_home_scroll_blank_uses_the_shared_material(theme_probe_frame, theme_name, mica):
    """首页原生滚动区的 Base 画刷不能覆盖功能区之间的材质留白。"""
    frame = theme_probe_frame(theme_name, mica)
    view = frame._home_page.widget()
    tools = frame._home_page.tool_cards["app_mgr"].parentWidget()
    assert tools is not None and tools.isVisibleTo(frame)
    expected = _expected_content_color(frame)
    # 快捷卡片现在属于横幅；材质探针仍采样横幅与下方分区之间的真实空白。
    banner_bottom = frame._home_page.banner.mapTo(
        view, QPoint(0, frame._home_page.banner.height()),
    ).y()
    gap = QPoint(2, banner_bottom + 3)
    assert view.childAt(gap) is None
    point = view.mapTo(frame, gap)
    image = frame.grab().toImage()
    scale = image.devicePixelRatio()
    assert image.pixelColor(round(point.x() * scale), round(point.y() * scale)) == expected


@pytest.mark.parametrize("theme_name", ["Light", "Dark"])
def test_shared_content_keeps_round_corner_when_material_changes(
    qt_application, monkeypatch, theme_probe_frame, theme_name, controlled_mica_backend,
):
    """弧外透出外壳，顶部和左侧的半像素细线各合成一次。"""
    frame = theme_probe_frame(theme_name, True)
    backdrop = QColor("#315879")
    monkeypatch.setattr(frame, "_normalBackgroundColor", lambda: backdrop)
    frame._on_nav_requested("tasks")
    animation = frame._page_transition.animation
    animation.setCurrentTime(animation.duration())
    surface = frame._content_surface

    def sample(image, x, y):
        point = surface.mapTo(frame, QPoint(x, y))
        scale = image.devicePixelRatio()
        return image.pixelColor(round(point.x() * scale), round(point.y() * scale))

    for enabled in (True, False, True):
        frame.setMicaEffectEnabled(enabled)
        # 原生分数缩放会触发导航重新布局，先等覆盖内容角的展开动画结束。
        wait_until(
            qt_application,
            lambda: frame.navigationInterface.panel.expandAni.state()
            == QAbstractAnimation.State.Stopped
            and frame._page_transition.animation.state() == QAbstractAnimation.State.Stopped,
        )
        wait_for_stable_geometry(qt_application, (frame, frame._content_surface))
        frame.backgroundColorAni.stop()
        frame.setBackgroundColor(backdrop)
        qt_application.processEvents()
        image = frame.grab().toImage()
        scale = image.devicePixelRatio()

        for x, y in ((0, 0), (surface.width() - 1, 0), (0, surface.height() - 1)):
            assert sample(image, x, y) == backdrop
        fill = QColor(BaseStyles.color("CONTENT_BG"))
        edge = QImage(round(32 * scale), round(32 * scale), QImage.Format.Format_RGB32)
        edge.setDevicePixelRatio(scale)
        edge.fill(fill)
        painter = QPainter(edge)
        ink = QColor(0, 0, 0, 13) if theme_name == "Light" else QColor(255, 255, 255, 10)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(ink, 0.5))
        painter.drawLine(QPointF(0.25, 32), QPointF(0.25, 0.25))
        painter.drawLine(QPointF(0.25, 0.25), QPointF(32, 0.25))
        painter.end()
        for point in ((20, 3), (3, 20)):
            assert sample(image, *point) == fill
        for point in ((20, 0), (0, 20)):
            assert sample(image, *point) == edge.pixelColor(*(round(v * scale) for v in point))

    from services.tasks.action_results import ActionResult, ActionSpec
    page = frame._task_page
    page.present_action_result(ActionResult(
        "corner", ActionSpec("refresh", "devices", "刷新"), (), 1,
    ))
    for expanded in (True, False):
        page.table.rows["action:corner"].title.click()
        assert bool(page.table.expanded_key) == expanded
        qt_application.processEvents()
        image = frame.grab().toImage()
        assert sample(image, surface.width() - 1, 0) == backdrop


@pytest.mark.parametrize("theme_name", ["Light", "Dark"])
def test_home_corner_mask_is_stable_across_mica_changes_and_navigation(
    qt_application, theme_probe_frame, theme_name,
):
    """实际云母开关、切页和尺寸变化不能把首页固定圆角恢复成直角。"""
    frame = theme_probe_frame(theme_name, True, width=900)
    home = frame._home_page
    viewport = home.viewport()
    for width in (900, 1120):
        frame.resize(width, 600)
        for enabled in (True, False, True):
            frame._on_nav_requested("settings")
            frame.setMicaEffectEnabled(enabled)
            frame._on_nav_requested("home")
            wait_until(
                qt_application,
                lambda: frame._page_transition.animation.state() == QAbstractAnimation.State.Stopped
                and frame.navigationInterface.panel.expandAni.state()
                == QAbstractAnimation.State.Stopped,
            )
            wait_for_stable_geometry(qt_application, (frame, home, viewport, home.banner))
            mask = viewport.mask()
            assert not mask.isEmpty()
            assert mask.boundingRect() == viewport.rect()
            assert not mask.contains(QPoint(0, 0))
            assert mask.contains(QPoint(10, 0))
            for scroll in (0, 50, home.verticalScrollBar().maximum()):
                home.verticalScrollBar().setValue(scroll)
                qt_application.processEvents()
                assert viewport.mask() == mask


def test_windows_maximized_caption_buttons_reach_the_screen_edge(
    qt_application, theme_probe_frame,
):
    """普通窗口按键居中，最大化后鼠标移到右上角仍能关闭。"""
    if qt_application.platformName() != "windows":
        pytest.skip("需要 Windows 原生标题栏按键")
    frame = theme_probe_frame("Light", False)
    bar = frame.titleBar
    frame.showMaximized()
    wait_until(qt_application, lambda: frame.isMaximized() and bar.closeBtn.y() == 0)
    assert bar.childAt(bar.rect().topRight()) is bar.closeBtn
    frame.showNormal()
    wait_until(qt_application, lambda: (
        not frame.isMaximized()
        and abs(bar.closeBtn.geometry().center().y() - bar.rect().center().y()) <= 1
    ))


@pytest.mark.parametrize("supported", [True, False])
def test_window_border_uses_theme_color_only_when_supported(monkeypatch, supported):
    """主题色按 Windows COLORREF 排列，旧系统不接收边框请求。"""
    requests = []
    monkeypatch.setattr(window_effects, "is_mica_supported", lambda: supported)
    monkeypatch.setattr(
        window_effects, "set_dwm_attribute",
        lambda *args: requests.append(args) or True,
    )
    assert window_effects.sync_window_border(123, QColor("#123456")) is supported
    assert requests == ([(123, 34, 0x563412)] if supported else [])


@pytest.mark.parametrize("build, attribute, off_value", [(22000, 1029, 0), (26200, 38, 1)])
def test_native_backdrop_switch_explicitly_clears_mica(monkeypatch, build, attribute, off_value):
    """关闭请求必须清除系统 backdrop，不能只移除上游的 accent policy。"""
    requests = []
    monkeypatch.setattr(window_effects, "is_mica_supported", lambda: True)
    monkeypatch.setattr(
        window_effects, "sys",
        SimpleNamespace(platform="win32", getwindowsversion=lambda: SimpleNamespace(build=build)),
    )
    monkeypatch.setattr(
        window_effects, "set_dwm_attribute",
        lambda hwnd, key, value: requests.append((hwnd, key, value)) or True,
    )
    assert window_effects.sync_mica_backdrop(123, True)
    assert window_effects.sync_mica_backdrop(123, False)
    assert requests == [(123, attribute, 1 if build == 22000 else 2), (123, attribute, off_value)]


@pytest.mark.parametrize("theme_name", ["Light", "Dark"])
def test_native_palette_during_theme_commit_never_restores_previous_mica(
    theme_probe_frame, theme_name,
):
    """Fluent 完成信号内的原生调色板重入也必须使用目标主题，不能等延迟补救。"""
    if QApplication.platformName() != "windows" or not window_effects.is_mica_supported():
        pytest.skip("需要 Windows 11 原生窗口验证 DWM 属性")
    import ctypes
    from ctypes import wintypes

    from qfluentwidgets import qconfig

    frame = theme_probe_frame("Light" if theme_name == "Dark" else "Dark", True)
    getter = ctypes.WinDLL("dwmapi").DwmGetWindowAttribute
    getter.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
    getter.restype = ctypes.c_long
    observed = []

    def during_commit():
        QCoreApplication.sendEvent(
            frame.windowHandle(), QEvent(QEvent.Type.ApplicationPaletteChange),
        )
        dark = ctypes.c_int(-1)
        result = getter(int(frame.winId()), 20, ctypes.byref(dark), ctypes.sizeof(dark))
        observed.append((result, dark.value))

    qconfig.themeChangedFinished.connect(during_commit)
    try:
        BaseStyles.switch_theme(theme_name)
        assert observed == [(0, int(theme_name == "Dark"))]
    finally:
        qconfig.themeChangedFinished.disconnect(during_commit)


@pytest.mark.parametrize("theme_name", ["Light", "Dark"])
def test_native_palette_event_preserves_mica_theme(theme_probe_frame, theme_name):
    """Qt 的原生调色板事件处理完毕后，无边框窗口的云母仍遵循应用主题。"""
    if QApplication.platformName() != "windows" or not window_effects.is_mica_supported():
        pytest.skip("需要 Windows 11 原生窗口验证 DWM 属性")
    import ctypes
    from ctypes import wintypes

    frame = theme_probe_frame(theme_name, True)
    assert frame.isMicaEffectEnabled()
    QTest.qWait(160)
    getter = ctypes.WinDLL("dwmapi").DwmGetWindowAttribute
    getter.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
    getter.restype = ctypes.c_long

    QCoreApplication.sendEvent(frame.windowHandle(), QEvent(QEvent.Type.ApplicationPaletteChange))
    QTest.qWait(20)

    dark = ctypes.c_int(-1)
    assert getter(int(frame.winId()), 20, ctypes.byref(dark), ctypes.sizeof(dark)) == 0
    assert dark.value == int(theme_name == "Dark")
    modern_backdrop = window_effects.sys.getwindowsversion().build >= 22523
    attribute = 38 if modern_backdrop else 1029
    backdrop = ctypes.c_int(-1)
    assert getter(
        int(frame.winId()), attribute, ctypes.byref(backdrop), ctypes.sizeof(backdrop)
    ) == 0
    assert backdrop.value == (2 if modern_backdrop else 1)
    frame.setMicaEffectEnabled(False)
    assert getter(
        int(frame.winId()), attribute, ctypes.byref(backdrop), ctypes.sizeof(backdrop)
    ) == 0
    assert backdrop.value == (1 if modern_backdrop else 0)
    assert getter(int(frame.winId()), 20, ctypes.byref(dark), ctypes.sizeof(dark)) == 0
    assert dark.value == int(theme_name == "Dark")


@pytest.mark.parametrize("state", ["closing", "unbound"])
def test_native_palette_sync_stops_at_window_cleanup(monkeypatch, theme_probe_frame, state):
    """关闭或解除窗口绑定后，晚到的原生事件不能再修改窗口效果。"""
    from gui import main_frame

    frame = theme_probe_frame("Dark", True)
    QTest.qWait(160)
    handle = frame.windowHandle()
    updates = []
    monkeypatch.setattr(main_frame, "apply_dark_title_bar", updates.append)
    # Linux 基类还有全局过滤器，按实际投递基线验证重复绑定不会增加回调。
    QCoreApplication.sendEvent(handle, QEvent(QEvent.Type.ApplicationPaletteChange))
    assert updates and all(window is frame for window in updates)
    initial_deliveries = len(updates)
    updates.clear()
    frame._bind_window_screen()
    frame._bind_window_screen()
    QCoreApplication.sendEvent(handle, QEvent(QEvent.Type.ApplicationPaletteChange))
    assert updates == [frame] * initial_deliveries

    if state == "closing":
        frame._closing = True
    else:
        frame._unbind_window_screen()
    updates.clear()
    QCoreApplication.sendEvent(handle, QEvent(QEvent.Type.ApplicationPaletteChange))
    assert updates == []


@pytest.mark.parametrize("theme_name", ["Light", "Dark"])
@pytest.mark.parametrize("mica", [False, True])
def test_route_animation_and_device_bar_visibility_keep_same_theme_surface(
    qt_application, theme_probe_frame, theme_name, mica
):
    frame = theme_probe_frame(theme_name, mica)
    for key in (
        "appsPage", "appManagerPage", "filesPage", "devicesPage", "settingsPage", "systemPage"
    ):
        previous = frame.stackedWidget.currentWidget()
        frame.navigationInterface.widget(key).click()
        assert frame._global_device_bar.isVisible() == (key not in {"devicesPage", "settingsPage"})
        assert not frame.stackedWidget.isAnimationEnabled()
        animation = frame._page_transition.animation
        if frame.stackedWidget.currentWidget() is not previous:
            assert animation.state() == QAbstractAnimation.State.Paused
            wait_until(
                qt_application, lambda: animation.state() == QAbstractAnimation.State.Running,
            )
            for time in (0, 30, 120):
                animation.setCurrentTime(time)
                assert frame.stackedWidget.currentWidget().y() == 0
                assert 0 < frame._page_transition.effect.opacity() < 1
                _assert_stack_gap_matches_surface(frame, (key, time))
            animation.setCurrentTime(animation.duration())
        _assert_stack_gap_matches_surface(frame, (key, "immediate"))
        qt_application.processEvents()
        _assert_stack_gap_matches_surface(frame, (key, "layout"))


@pytest.mark.parametrize("theme_name", ["Light", "Dark"])
@pytest.mark.parametrize("mica", [False, True])
def test_rapid_route_replacement_keeps_animated_gap_in_current_theme(
    qt_application, theme_probe_frame, theme_name, mica
):
    frame = theme_probe_frame(theme_name, mica)
    for key in ("appsPage", "settingsPage", "systemPage", "filesPage", "appsPage"):
        frame.navigationInterface.widget(key).click()
        animation = frame._page_transition.animation
        assert not frame.stackedWidget.isAnimationEnabled()
        assert animation.state() == QAbstractAnimation.State.Paused
        wait_until(qt_application, lambda: animation.state() == QAbstractAnimation.State.Running)
        animation.setCurrentTime(30)
        _assert_stack_gap_matches_surface(frame, key)


@pytest.mark.parametrize("theme_name", ["Light", "Dark"])
@pytest.mark.parametrize("mica", [False, True])
def test_menu_collapse_style_reset_frame_preserves_current_material(
    qt_application, monkeypatch, theme_probe_frame, theme_name, mica
):
    frame = theme_probe_frame(theme_name, mica, width=900)
    panel = frame.navigationInterface.panel
    frame._toggle_navigation_panel()
    wait_until(
        qt_application,
        lambda: panel.displayMode == NavigationDisplayMode.EXPAND
        and panel.expandAni.state() == QAbstractAnimation.State.Stopped,
    )
    menu_point = QPoint(2, 20)
    menu_background = _navigation_background_pixel(frame, menu_point)
    captured = []
    original_set_style = panel.setStyle

    def capture_style_reset(style):
        original_set_style(style)
        captured.append(_navigation_background_pixel(frame, QPoint(1, 300)))

    monkeypatch.setattr(panel, "setStyle", capture_style_reset)
    frame._toggle_navigation_panel()
    assert panel.expandAni.state() == QAbstractAnimation.State.Running
    for time in (0, panel.expandAni.duration() // 2):
        panel.expandAni.setCurrentTime(time)
        assert panel.displayMode == NavigationDisplayMode.EXPAND
        assert panel.expandAni.state() == QAbstractAnimation.State.Running
        assert _navigation_background_pixel(frame, menu_point) == menu_background
    wait_until(
        qt_application,
        lambda: panel.displayMode == NavigationDisplayMode.COMPACT
        and panel.expandAni.state() == QAbstractAnimation.State.Stopped,
    )
    assert captured, "必须采到上游收起尾沿 setStyle 后、主窗口恢复前的实际绘制"
    expected = (
        frame.backgroundColor
        if frame._has_translucent_chrome()
        else QColor(BaseStyles.color("WINDOW_BG"))
    )
    # Cocoa 磨砂的 65% 透明度经过预乘和 8 位量化，先按抓图格式还原目标像素。
    pixel = QImage(1, 1, QImage.Format.Format_ARGB32_Premultiplied)
    pixel.fill(expected)
    expected = pixel.pixelColor(0, 0)
    assert all(color == expected for color in captured), [
        (color.name(), color.alpha()) for color in captured
    ]
    assert _navigation_background_pixel(frame) == expected


pytestmark = pytest.mark.usefixtures(
    "isolated_settings_client_detection", "isolate_layout_directory_transactions",
)
