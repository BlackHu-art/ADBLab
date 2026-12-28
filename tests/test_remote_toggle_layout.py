"""验证远程页透明动作与开关在鼠标、键盘交互中的绘制和几何稳定性。"""

import pytest
from PySide6.QtCore import QEvent, QObject, QPoint, Qt
from PySide6.QtGui import QColor, QImage, QRegion
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QWidget
from qfluentwidgets import TransparentPushButton, TransparentToolButton, themeColor

from gui.styles import BaseStyles
from gui.styles.typography import FontConfig, typography_manager
from tests import test_remote_layout
from tests.mirror_hub_helpers import mount_mirror_hub
from tests.test_responsive_panels import _resize_feature_viewport
from tests.ui_geometry_helpers import mapped_rect, wait_for_stable_geometry, wait_until

pytestmark = pytest.mark.ui
remote_layout = test_remote_layout.remote_layout

_OPTION_NAMES = test_remote_layout._OPTION_ORDER


def _geometry(widgets, root):
    return tuple(mapped_rect(widget, root).getRect() for widget in widgets)


def _icon_center(button):
    text_width = button.fontMetrics().horizontalAdvance(button.text())
    return QPoint((button.width() - text_width) // 2, button.height() // 2)


class _PaintGeometry(QObject):
    def __init__(self, widgets, root):
        super().__init__(root)
        self.widgets = widgets
        self.root = root
        self.samples = []
        for widget in widgets:
            widget.installEventFilter(self)

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.Paint and watched.isVisible():
            self.samples.append(_geometry(self.widgets, self.root))
        return False


def _pixel(image, x, y):
    scale = image.devicePixelRatio()
    return image.pixelColor(round(x * scale), round(y * scale))


def _assert_no_rectangular_border(button):
    image = button.grab().toImage()
    width, height = button.width(), button.height()
    background = _pixel(image, width // 2, 4)
    for x, y in ((width // 2, 1), (1, height // 2), (width - 2, height // 2)):
        assert _pixel(image, x, y) == background, (button.text(), x, y)
    return image


def _move_pointer(window, point):
    # 从同一个窗口投递，让 Qt 判定真实命中与离开，避免原生桌面指针停在前一轮的按钮上。
    QTest.mouseMove(window.windowHandle(), point)


@pytest.mark.parametrize("theme", ("Light", "Dark"))
def test_option_buttons_show_checked_and_disabled_states(remote_layout, qt_application, theme):
    _panel, remote, scroll, content, _settings = remote_layout
    BaseStyles.switch_theme(theme)
    qt_application.setActiveWindow(scroll.window())
    for name in ("chk_aot", "chk_fullscreen", "chk_showtouches"):
        button = getattr(remote, name)
        assert isinstance(button, TransparentPushButton) and button.isCheckable()
        scroll.ensureWidgetVisible(button)
        button.setChecked(False)
        button.clearFocus()
        QTest.mouseMove(content, QPoint(0, 0))
        wait_for_stable_geometry(qt_application, button)
        size, bounds = button.minimumSizeHint(), button.geometry()
        button.setFocus(Qt.FocusReason.TabFocusReason)
        assert button.hasFocus()
        idle = button.grab().toImage()
        QTest.keyClick(button, Qt.Key.Key_Space)
        assert button.isChecked()
        QTest.qWait(150)
        assert button.grab().toImage() != idle
        QTest.mouseClick(button, Qt.MouseButton.LeftButton, pos=_icon_center(button))
        assert not button.isChecked()
        button.setEnabled(False)
        QTest.mouseClick(button, Qt.MouseButton.LeftButton, pos=_icon_center(button))
        assert not button.isChecked()
        assert button.minimumSizeHint() == size and button.geometry() == bounds


def _option_image(button):
    # 渲染按钮自身；若合成宿主底色，就无法区分透明表面和涂成同色的实心表面。
    image = QImage(button.size(), QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    button.render(image, QPoint(), QRegion(), QWidget.RenderFlag.DrawChildren)
    return image


def _assert_option_colors(button, accent, *, highlighted):
    image = _option_image(button)
    width, height = image.width(), image.height()
    for x, y in ((3, height // 2), (width - 4, height // 2),
                 (width // 2, 3), (width // 2, height - 4)):
        assert image.pixelColor(x, y).alpha() == 0, (button.text(), x, y)
    # Fluent 将图标和文字作为一组居中，分开检查两块笔画，防止只有其中一项变色。
    split = (width - button.fontMetrics().horizontalAdvance(button.text())
             + button.iconSize().width()) // 2
    opacity = []
    for columns in (range(split), range(split, width)):
        pixels = [image.pixelColor(x, y) for x in columns for y in range(3, height - 3)]
        ink = [color for color in pixels if color.alpha() >= 48]
        assert ink, button.text()
        opacity.append(max(color.alpha() for color in ink))
        colored = sum(
            max(abs(actual - expected)
                for actual, expected in zip(color.getRgb()[:3], accent.getRgb()[:3])) <= 10
            for color in ink
        )
        if highlighted:
            assert 2 * colored >= len(ink), (button.text(), colored, len(ink))
        else:
            assert colored == 0, (button.text(), colored)
    return opacity


@pytest.mark.parametrize("theme", ("Light", "Dark"))
def test_option_icon_and_text_follow_accent_on_a_transparent_surface(
    remote_layout, qt_application, theme,
):
    panel, remote, scroll, _content, _settings = remote_layout
    original = BaseStyles.accent_color()
    try:
        BaseStyles.switch_theme(theme)
        BaseStyles.set_accent_color("#0078d4")
        options = tuple(getattr(remote, name) for name in _OPTION_NAMES)
        assert all(button.property("iconName") for button in options)
        panel._refresh_theme_icons(options, panel._theme_icon_generation)
        _move_pointer(scroll.window(), QPoint(1, 1))
        remote.settings_toggle.setFocus(Qt.FocusReason.TabFocusReason)
        for name in _OPTION_NAMES:
            button = getattr(remote, name)
            assert isinstance(button, TransparentPushButton) and not button.icon().isNull()
            assert button.text() == button.accessibleName()
            assert button.toolTip() and button.accessibleDescription()
            button.setChecked(False)
            _assert_option_colors(button, themeColor(), highlighted=False)
            button.setChecked(True)
            _assert_option_colors(button, themeColor(), highlighted=True)
            button.setChecked(False)
        button = remote.chk_aot
        button.setChecked(True)
        for color in ("#0078d4", "#c23963"):
            BaseStyles.set_accent_color(color)
            qt_application.processEvents()
            active_opacity = _assert_option_colors(button, themeColor(), highlighted=True)
        remote._set_session_state(remote._SESSION_RUNNING)
        assert button.isChecked() and not button.isEnabled()
        muted = _assert_option_colors(button, themeColor(), highlighted=True)
        assert all(0 < dim < normal for dim, normal in zip(muted, active_opacity))
        _assert_option_colors(remote.chk_fullscreen, themeColor(), highlighted=False)
    finally:
        BaseStyles.set_accent_color(original)


@pytest.mark.parametrize("theme", ("Light", "Dark"))
def test_custom_accent_collision_keeps_option_and_focus_visible(
    remote_layout, qt_application, theme,
):
    _panel, remote, scroll, _content, _settings = remote_layout
    original = BaseStyles.accent_color()
    window = scroll.window()
    button = remote.chk_aot
    try:
        BaseStyles.switch_theme(theme)
        window.raise_()
        window.activateWindow()
        assert QTest.qWaitForWindowActive(window)
        scroll.ensureWidgetVisible(button)
        _move_pointer(window, QPoint(1, 1))
        wait_until(qt_application, lambda: not button.underMouse())
        fallback = QColor(BaseStyles.color("GROUP_TITLE_COLOR"))
        for custom in ("#000000", "#ffffff", "#f5f6f8"):
            BaseStyles.set_accent_color(custom)
            remote.settings_toggle.setFocus(Qt.FocusReason.TabFocusReason)
            qt_application.processEvents()
            button.setChecked(False)
            _assert_option_colors(button, fallback, highlighted=False)
            button.setChecked(True)
            normal = _assert_option_colors(button, fallback, highlighted=True)
            button.setFocus(Qt.FocusReason.TabFocusReason)
            edge = QPoint(button.width() // 2, 1)
            assert _option_image(button).pixelColor(edge) == fallback
            remote.settings_toggle.setFocus(Qt.FocusReason.TabFocusReason)
            remote._set_session_state(remote._SESSION_RUNNING)
            muted = _assert_option_colors(button, fallback, highlighted=True)
            assert all(0 < dim < active for dim, active in zip(muted, normal))
            remote._set_session_state(remote._SESSION_IDLE)
        scroll.ensureWidgetVisible(button)
        wait_for_stable_geometry(qt_application, (scroll, button))
        _move_pointer(window, QPoint(2, 2))
        wait_until(qt_application, lambda: not button.underMouse() and not button.isHover)
        target = button.mapTo(window, button.rect().center())
        assert window.childAt(target) is button
        _move_pointer(window, target)
        wait_until(qt_application, lambda: button.underMouse() and button.isHover)
        hover = _option_image(button)
        button.setChecked(False)
        assert _option_image(button) != hover
    finally:
        BaseStyles.set_accent_color(original)


@pytest.mark.parametrize("font_size", (12, 22))
@pytest.mark.parametrize("width", (420, 1280))
def test_option_button_geometry_and_text_stay_stable_across_mouse_and_keyboard_toggles(
    remote_layout, qt_application, font_size, width,
):
    panel, remote, scroll, content, _settings = remote_layout
    current = BaseStyles.current_font_config()
    config = FontConfig(ui_family="Arial", ui_size=font_size,
                        log_size=current.log_size, mono_family=current.mono_family)
    BaseStyles._sync_legacy_values(config)
    typography_manager.apply(config)
    _resize_feature_viewport(qt_application, panel, remote, scroll, width)
    buttons = tuple(getattr(remote, name) for name in _OPTION_NAMES)
    assert all(button.isVisibleTo(content) for button in buttons)
    qt_application.setActiveWindow(scroll.window())
    wait_for_stable_geometry(qt_application, buttons)
    before = _geometry(buttons, content)
    probe = _PaintGeometry(buttons, content)
    for button in buttons:
        scroll.ensureWidgetVisible(button)
        checked = button.isChecked()
        QTest.mouseClick(button, Qt.MouseButton.LeftButton, pos=_icon_center(button))
        assert button.isChecked() != checked
        qt_application.processEvents()
        assert _geometry(buttons, content) == before
        button.setFocus(Qt.FocusReason.TabFocusReason)
        assert button.hasFocus()
        QTest.keyClick(button, Qt.Key.Key_Space)
        assert button.isChecked() == checked
        qt_application.processEvents()
        assert _geometry(buttons, content) == before
        assert button.font().pointSize() == font_size
        assert button.height() >= button.fontMetrics().height()
        required = button.fontMetrics().horizontalAdvance(button.text()) + button.iconSize().width()
        assert button.width() >= required
    assert probe.samples and all(sample == before for sample in probe.samples)


@pytest.mark.parametrize("name", ("chk_showtouches", "chk_record"))
def test_option_button_label_click_toggles_once_and_respects_active_session(remote_layout, name):
    _panel, remote, _scroll, content, _settings = remote_layout
    button = getattr(remote, name)
    changed = QSignalSpy(button.toggled)
    checked = button.isChecked()
    # 点击选项文字所在位置，与点击左侧图标走相同的原生切换语义。
    label = button.rect().center() + QPoint(button.iconSize().width() // 2, 0)
    QTest.mouseClick(button, Qt.MouseButton.LeftButton, pos=label)
    assert changed.count() == 1 and button.isChecked() != checked
    if name == "chk_record":
        assert remote.record_path.isVisibleTo(content)
        assert mapped_rect(remote.record_path, content).top() > max(
            mapped_rect(getattr(remote, key), content).bottom() for key in _OPTION_NAMES
        )
    remote._set_session_state(remote._SESSION_RUNNING)
    assert not button.isEnabled()
    QTest.mouseClick(button, Qt.MouseButton.LeftButton, pos=label)
    QTest.keyClick(button, Qt.Key.Key_Space)
    assert changed.count() == 1 and button.isChecked() != checked


def test_option_button_keyboard_focus_is_visible(remote_layout, qt_application):
    _panel, remote, scroll, content, _settings = remote_layout
    button = remote.chk_stayawake
    qt_application.setActiveWindow(scroll.window())
    scroll.ensureWidgetVisible(button)
    button.clearFocus()
    QTest.mouseMove(content, QPoint(0, 0))
    idle = _option_image(button)
    button.setFocus(Qt.FocusReason.TabFocusReason)
    assert button.hasFocus()
    focused = _option_image(button)
    edge = QPoint(button.width() // 2, 1)
    assert focused.pixelColor(edge).alpha() > idle.pixelColor(edge).alpha()
    button.clearFocus()
    button.setFocus(Qt.FocusReason.MouseFocusReason)
    assert _option_image(button).pixelColor(edge) == idle.pixelColor(edge)


@pytest.mark.parametrize("theme", ("Light", "Dark"))
def test_session_surface_follows_mica_backdrop_changes(qt_application, theme):
    from PySide6.QtGui import QColor, QPalette
    from PySide6.QtWidgets import QWidget

    from gui.panels.remote_panel_controls import RemoteSection

    BaseStyles.switch_theme(theme)
    host = QWidget()
    host.resize(360, 160)
    host.setAutoFillBackground(True)
    mica = False
    host.isMicaEffectEnabled = lambda: mica
    session = RemoteSection("", host, surface=True)
    session.setGeometry(10, 10, 340, 140)
    session.headerView.hide()
    session.view.hide()

    def sample(color):
        palette = host.palette()
        palette.setColor(QPalette.ColorRole.Window, QColor(color))
        host.setPalette(palette)
        host.update()
        QTest.qWait(30)
        return _pixel(host.grab().toImage(), 180, 80)

    try:
        host.show()
        opaque = sample("#204038")
        assert sample("#384060") == opaque
        mica = True
        first_backdrop = sample("#204038")
        assert sample("#384060") != first_backdrop, "云母会话底板应透出宿主色系"
        mica = False
        assert sample("#204038") == opaque
    finally:
        host.close()
        host.deleteLater()


def test_settings_collapse_icon_matches_connection_after_theme_and_keyboard_changes(
    remote_layout, qt_application,
):
    panel, remote, _scroll, _content, _settings = remote_layout
    hub = mount_mirror_hub(remote)
    hub.set_connection_expanded(True)
    toggle = remote.settings_toggle
    previous_accent = BaseStyles.accent_color()
    previous_theme = BaseStyles.current_theme()

    def icon(button):
        return button.icon().pixmap(24, 24).toImage()

    try:
        for theme, accent in (("Light", "#0078d4"), ("Dark", "#c23963")):
            BaseStyles.switch_theme(theme)
            BaseStyles.set_accent_color(accent)
            qt_application.processEvents()
            arrow = icon(hub.connect_button)
            # 隐藏页的延迟刷新可能晚于开合操作，始终以按钮当前状态为准。
            assert toggle.property("iconName") == "remote-collapse-settings.svg"
            panel._refresh_theme_icons((toggle,), panel._theme_icon_generation)
            assert icon(toggle) == arrow
            # Fluent 在按钮绘制时才给箭头着色；QIcon 快照只保留原始形状。
            rendered = _option_image(toggle)
            split = (toggle.width() - toggle.fontMetrics().horizontalAdvance(toggle.text())
                     + toggle.iconSize().width()) // 2
            accent_rgb = themeColor().rgb()
            assert any(
                rendered.pixelColor(x, y).rgb() == accent_rgb
                for x in range(4, split) for y in range(4, rendered.height() - 4)
            )
        qt_application.setActiveWindow(hub.window())
        toggle.setFocus(Qt.FocusReason.TabFocusReason)
        QTest.keyClick(toggle, Qt.Key.Key_Space)
        assert not toggle.isChecked() and toggle.text() == "Android 投屏设置"
        assert toggle.property("iconName") == "remote-settings.svg"
        panel._refresh_theme_icons((toggle,), panel._theme_icon_generation)
        assert icon(toggle) != arrow
        animation = remote.settings_reveal.animation
        animation.setCurrentTime(animation.duration() // 2)
        QTest.keyClick(toggle, Qt.Key.Key_Space)
        assert toggle.isChecked() and toggle.text() == toggle.accessibleName() == "收起设置"
        assert icon(toggle) == arrow
    finally:
        BaseStyles.switch_theme(previous_theme)
        BaseStyles.set_accent_color(previous_accent)


@pytest.mark.parametrize("theme", ("Light", "Dark"))
@pytest.mark.parametrize("target", ("diagnostics", "settings"))
def test_remote_actions_show_native_hover_and_focus_without_changing_geometry(
    remote_layout, qt_application, theme, target,
):
    _panel, remote, scroll, _content, _settings = remote_layout
    BaseStyles.switch_theme(theme)
    mount_mirror_hub(remote)
    if target == "diagnostics":
        remote._update_status("Error", None)
    window = scroll.window()
    buttons = (remote.btn_mirror_diagnostics
               if target == "diagnostics" else remote.settings_toggle,)
    window.raise_()
    window.activateWindow()
    assert QTest.qWaitForWindowActive(window)
    for button in buttons:
        button.setEnabled(True)
        button.clearFocus()
        scroll.ensureWidgetVisible(button)
        outside = window.rect().center()
        assert window.childAt(outside) is not button
        _move_pointer(window, QPoint(1, 1))
        _move_pointer(window, outside)
        wait_until(qt_application, lambda: not button.underMouse())
        wait_for_stable_geometry(qt_application, button)
        original_hint = button.minimumSizeHint()
        original_geometry = button.geometry()
        idle = (
            _assert_no_rectangular_border(button)
            if isinstance(button, (TransparentPushButton, TransparentToolButton))
            else button.grab().toImage()
        )
        assert button.isVisible() and button.window() is window
        target = button.mapTo(window, button.rect().center())
        assert window.childAt(target) is button, (button.text(), window.childAt(target))
        _move_pointer(window, target)
        wait_until(qt_application, lambda: button.underMouse() and button.isHover)
        hovered = button.grab().toImage()
        assert hovered != idle, f"{button.text()} 悬停应保留原生背景反馈"
        assert _pixel(hovered, button.width() // 2, 4) != _pixel(
            idle, button.width() // 2, 4,
        ), "悬停反馈应包含按钮背景，而不只是文字变色"
        handle = window.windowHandle()
        QTest.mousePress(handle, Qt.MouseButton.LeftButton, pos=target)
        assert button.minimumSizeHint() == original_hint
        assert button.geometry() == original_geometry
        # 经同一窗口在按钮外释放，Qt 需要完整的抓取和离开事件序列。
        _move_pointer(window, outside)
        QTest.mouseRelease(handle, Qt.MouseButton.LeftButton, pos=outside)
        wait_until(qt_application, lambda: not button.underMouse())
        # 鼠标按下已取得焦点，先离焦才能真实触发键盘 FocusIn。
        button.clearFocus()
        button.setFocus(Qt.FocusReason.TabFocusReason)
        assert button.hasFocus()
        focused = button.grab().toImage()
        assert button.minimumSizeHint() == original_hint
        assert button.geometry() == original_geometry
        assert focused != idle, f"{button.text()}的键盘焦点必须具有可见反馈"
