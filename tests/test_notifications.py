"""验证各页共用 Toast 的阅读范围、交互时序和窗口归属。"""

from math import ceil
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QEnterEvent, QFont, QFontDatabase, QFontMetricsF, QKeySequence, QPalette
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QApplication, QLineEdit, QWidget
from qfluentwidgets import HyperlinkButton, InfoBar, InfoBarIcon, InfoBarPosition
from shiboken6 import isValid

from core.settings_manager import DEFAULTS, AppSettings
from gui.notifications import ToastNotification, show_toast
from gui.styles import BaseStyles


@pytest.fixture
def window(qt_application):
    owner = QWidget()
    owner.resize(860, 700)
    owner.show()
    yield owner
    owner.close()


def _rendered_text_rows(image, owner, control, role, *, prefix=None):
    """从实际绘制的文字中取纵向范围，避免仅检查控件外框而漏掉基线偏移。"""
    origin = control.mapTo(owner, QPoint(0, 0))
    scale = image.devicePixelRatio()
    foreground = control.palette().color(role)
    surface = control.parentWidget().mapTo(owner, QPoint(12, 5))
    background = image.pixelColor(round(surface.x() * scale), round(surface.y() * scale))
    contrast = [a - b for a, b in zip(foreground.getRgb()[:3], background.getRgb()[:3])]
    squared_contrast = sum(value * value for value in contrast)
    assert squared_contrast > 0
    pixels = []
    for y in range(round(origin.y() * scale), round((origin.y() + control.height()) * scale)):
        for x in range(round(origin.x() * scale), round((origin.x() + control.width()) * scale)):
            pixel = image.pixelColor(x, y)
            coverage = sum((a - b) * weight for a, b, weight in zip(
                pixel.getRgb()[:3], background.getRgb()[:3], contrast,
            )) / squared_contrast
            if coverage > .25:
                pixels.append((x / scale, y / scale))
    assert pixels, "提示文字没有实际绘制出来"
    if prefix:
        left = min(x for x, _y in pixels)
        width = QFontMetricsF(control.font()).horizontalAdvance(prefix)
        pixels = [(x, y) for x, y in pixels if x < left + width - 2]
    rows = [y for _x, y in pixels]
    return min(rows), max(rows)


@pytest.mark.parametrize("family", ["Sans Serif", "Serif", "Monospace", "CJK"])
@pytest.mark.parametrize("font_size", [8, 12, 22])
@pytest.mark.parametrize("theme", ["Light", "Dark"])
def test_toast_rendered_text_aligns_across_fonts_and_sizes(
    window, qt_application, monkeypatch, family, font_size, theme,
):
    if family == "CJK":
        available = set(QFontDatabase.families())
        family = next((name for name in (
            "Noto Sans CJK SC", "Microsoft YaHei UI", "Microsoft YaHei", "PingFang SC",
        ) if name in available), None)
        if family is None:
            pytest.skip("本机未安装可直接验证的中文字体；其余字体覆盖中文回退")
    monkeypatch.setattr(BaseStyles, "font_for_role", lambda *_args: QFont(family, font_size))
    BaseStyles.switch_theme(theme)
    # 相同的中英混排文案令可见字形底边成为独立于实现算法的对齐证据。
    text = "任务 Ag"
    notice = show_toast(
        window, text, text, duration=-1, action_text=text, on_action=lambda: None,
    )
    qt_application.processEvents()
    QTest.mouseMove(window, QPoint(1, 1))
    image = window.grab().toImage()
    controls = (
        (notice.titleLabel, QPalette.ColorRole.WindowText),
        (notice.content_edit, QPalette.ColorRole.Text),
        (notice.action_button, QPalette.ColorRole.ButtonText),
    )
    bounds = [_rendered_text_rows(image, window, control, role) for control, role in controls]
    bottoms = [bottom for _top, bottom in bounds]
    assert max(bottoms) - min(bottoms) <= 1, (family, font_size, bounds)
    for (control, _role), (top, bottom) in zip(controls, bounds):
        origin = control.mapTo(window, QPoint(0, 0))
        assert origin.y() < top <= bottom < origin.y() + control.height() - 1


@pytest.mark.parametrize("font_size", [8, 12, 22])
@pytest.mark.parametrize("theme", ["Light", "Dark"])
@pytest.mark.parametrize("action", [True, False])
def test_punctuation_fallback_uses_same_visible_baseline(
    window, qt_application, monkeypatch, font_size, theme, action,
):
    monkeypatch.setattr(BaseStyles, "font_for_role", lambda *_args: QFont("Sans Serif", font_size))
    BaseStyles.switch_theme(theme)
    notice = show_toast(
        window, "任务 Bugreport", "任务，请稍候。", duration=-1,
        action_text="任务" if action else None, on_action=lambda: None,
    )
    qt_application.processEvents()
    image = window.grab().toImage()
    controls = [
        (notice.titleLabel, QPalette.ColorRole.WindowText),
        (notice.content_edit, QPalette.ColorRole.Text),
    ]
    if action:
        controls.append((notice.action_button, QPalette.ColorRole.ButtonText))
    # 只比较相同中文前缀，避免英文下伸部、逗号的形状差异被误判为基线错位。
    bounds = [_rendered_text_rows(image, window, control, role, prefix="任务")
              for control, role in controls]
    bottoms = [bottom for _top, bottom in bounds]
    assert max(bottoms) - min(bottoms) <= 1, (font_size, theme, action, bounds)


def test_toast_font_changes_keep_selection_copy_and_horizontal_reading(
    window, qt_application, monkeypatch,
):
    if qt_application.platformName() != "offscreen":
        pytest.skip("真实系统剪贴板不用于自动化复制测试")
    content = "任务，请稍候。\n" + "日志文字 ABC " * 5000 + " END"
    notice = show_toast(
        window, "任务 Bugreport", content, duration=-1,
        action_text="查看任务", on_action=lambda: None,
    )
    reader = notice.content_edit
    reader.setFocus()
    reader.setSelection(0, 6)
    selected = reader.selectedText()
    window.resize(360, 700)
    for family, size, theme in (
        ("Sans Serif", 8, "Light"), ("Serif", 22, "Dark"), ("Monospace", 12, "Light"),
    ):
        monkeypatch.setattr(BaseStyles, "font_for_role", lambda *_args: QFont(family, size))
        BaseStyles.fonts_changed.emit(BaseStyles.current_font_config())
        BaseStyles.switch_theme(theme)
        qt_application.processEvents()
        assert reader.selectedText() == selected
        QTest.keyClick(reader, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier)
        assert QApplication.clipboard().text() == selected
        assert window.rect().contains(notice.geometry())
    QTest.keySequence(reader, QKeySequence(QKeySequence.StandardKey.MoveToEndOfLine))
    qt_application.processEvents()
    assert reader.cursorPosition() == len(reader.text())
    assert reader.rect().contains(reader.cursorRect().center())
    QTest.keyClick(reader, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier)
    QTest.keyClick(reader, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier)
    assert QApplication.clipboard().text() == content.replace("\n", " ")
    QTest.keyClicks(reader, "must remain read-only")
    assert reader.text() == content.replace("\n", " ")


@pytest.mark.parametrize("width,font_size", [(360, 12), (360, 22), (860, 12), (860, 22)])
@pytest.mark.parametrize("theme", ["Light", "Dark"])
def test_long_toast_preserves_text_and_fits_window_after_resize(
    window, qt_application, monkeypatch, width, font_size, theme,
):
    BaseStyles.switch_theme(theme)
    monkeypatch.setattr(
        BaseStyles, "font_for_role", lambda *_args: QFont("Microsoft YaHei UI", font_size)
    )
    panel = QWidget(window)
    panel.resize(120, 34)
    panel.show()
    content = "截图结果\n" + "W" * 1200 + "\n最终内容.png"
    notice = show_toast(panel, "完整的提示", content, duration=-1)
    assert notice is not None
    window.resize(width, 700)
    qt_application.processEvents()
    assert notice.parentWidget() is window
    assert notice.isVisible()
    assert isinstance(notice.content_edit, QLineEdit)
    assert notice.content_edit.text() == content.replace("\n", " ")
    assert notice.content_edit.toolTip() == content
    assert notice.geometry().right() == window.width() - 25
    assert notice.geometry().bottom() == window.height() - 25
    assert window.rect().contains(notice.geometry())
    assert not notice.titleLabel.wordWrap()
    assert notice.content_edit.cursorPosition() == 0
    QTest.mouseClick(notice.content_edit, Qt.MouseButton.LeftButton)
    # 让 Qt 提交当前平台的原生行尾快捷键，macOS 的物理 End 键不等同于移动到行尾。
    QTest.keySequence(
        notice.content_edit, QKeySequence(QKeySequence.StandardKey.MoveToEndOfLine),
    )
    qt_application.processEvents()
    assert notice.content_edit.cursorPosition() == len(notice.content_edit.text())
    assert notice.content_edit.rect().contains(notice.content_edit.cursorRect().center())
    QTest.keySequence(
        notice.content_edit, QKeySequence(QKeySequence.StandardKey.MoveToStartOfLine),
    )
    qt_application.processEvents()
    assert notice.content_edit.cursorPosition() == 0
    assert notice.content_edit.rect().contains(notice.content_edit.cursorRect().center())
    assert notice.content_edit.text() == content.replace("\n", " ")
    for control in (notice.titleLabel, notice.content_edit, notice.closeButton):
        assert notice.rect().contains(control.geometry())
        assert abs(control.geometry().center().y() - notice.height() // 2) <= 1
    assert notice.content_edit.font().pointSizeF() == font_size
    assert notice.titleLabel.font().pointSizeF() == font_size


def test_long_title_is_readable_inside_bounded_toast(window, qt_application):
    title = "文件属性：" + "完整文件名" * 100
    notice = show_toast(window, title, "文件大小：123 KB", duration=-1)
    assert notice is not None
    qt_application.processEvents()
    assert window.rect().contains(notice.geometry())
    assert notice.titleLabel.toolTip() == title
    assert not notice.titleLabel.wordWrap()
    assert notice.titleLabel.fontMetrics().horizontalAdvance(notice.titleLabel.text()) <= (
        notice.titleLabel.width()
    )
    assert notice.content_edit.text() == "文件大小：123 KB"
    assert notice.content_edit.width() > notice.titleLabel.width()
    assert notice.closeButton.isVisibleTo(notice)


@pytest.mark.parametrize(
    "title,content,action,font_size",
    [
        ("刷新设备", "已完成", "查看任务", 12),
        ("刷新设备", "已完成", "查看任务", 22),
        ("刷新设备", "已完成", None, 12),
        ("Refresh devices", "Completed", "View task", 12),
    ],
)
def test_short_notice_displays_complete_title_status_and_action(
    window, qt_application, monkeypatch, title, content, action, font_size,
):
    monkeypatch.setattr(
        BaseStyles, "font_for_role", lambda *_args: QFont("Microsoft YaHei UI", font_size),
    )
    notice = show_toast(
        window, title, content, duration=-1,
        action_text=action, on_action=lambda: None,
    )
    qt_application.processEvents()
    assert notice.titleLabel.text() == title
    body_width = ceil(QFontMetricsF(notice.content_edit.font()).horizontalAdvance(content))
    assert notice.content_edit.width() >= body_width + 6
    if action:
        assert notice.action_button.text() == action
    assert window.rect().contains(notice.geometry())


@pytest.mark.parametrize("width,font_size", [(360, 12), (360, 22), (860, 12), (860, 22)])
def test_single_row_action_stays_reachable_after_font_and_window_changes(
    window, qt_application, monkeypatch, width, font_size,
):
    calls = []
    notice = show_toast(
        window, "截图完成", "截图已保存\n" + "result.png " * 80, duration=-1,
        action_text="查看结果", on_action=lambda: calls.append("opened"),
    )
    assert notice is not None and notice.action_button is not None
    notice.content_edit.setSelection(0, 5)
    selected = notice.content_edit.selectedText()
    monkeypatch.setattr(
        BaseStyles, "font_for_role", lambda *_args: QFont("Microsoft YaHei UI", font_size),
    )
    window.resize(width, 500)
    BaseStyles.fonts_changed.emit(BaseStyles.current_font_config())
    qt_application.processEvents()
    assert notice.content_edit.selectedText() == selected
    controls = (notice.iconWidget, notice.titleLabel, notice.content_edit,
                notice.action_button, notice.closeButton)
    for index, control in enumerate(controls):
        assert control.isVisibleTo(notice)
        assert notice.rect().contains(control.geometry())
        assert abs(control.geometry().center().y() - notice.height() // 2) <= 1
        if index:
            assert controls[index - 1].geometry().right() < control.geometry().left()
    assert notice.action_button.toolTip() == "查看结果"
    assert notice.action_button.font().pointSizeF() == font_size
    assert notice.action_button.height() >= notice.action_button.fontMetrics().height()
    assert notice.content_edit.font().pointSizeF() == font_size
    assert window.rect().contains(notice.geometry())
    QTest.mouseClick(notice.action_button, Qt.MouseButton.LeftButton)
    assert calls == ["opened"]


def test_single_line_body_keeps_full_diagnostic_beyond_default_line_edit_limit(
    window, qt_application,
):
    content = "First field\r\nSecond field\rThird field\u2028" + "diagnostic " * 4000 + " END"
    displayed = "First field Second field Third field " + "diagnostic " * 4000 + " END"
    notice = show_toast(window, "Details", content, duration=-1)
    assert notice is not None
    reader = notice.content_edit
    assert reader.text() == displayed
    assert reader.toolTip() == content
    reader.setFocus()
    reader.selectAll()
    assert reader.selectedText() == displayed
    QTest.keyClicks(reader, "must not replace read-only text")
    assert reader.text() == displayed
    assert notice.content == content


@pytest.mark.parametrize("font_size", [12, 22])
def test_screenshot_notice_preserves_full_text_and_action_in_compact_strip(
    window, qt_application, monkeypatch, font_size,
):
    monkeypatch.setattr(
        BaseStyles, "font_for_role", lambda *_args: QFont("Microsoft YaHei UI", font_size),
    )
    content = "结果已加入“截图与屏幕”页面。"
    notice = show_toast(
        window, "截图已完成", content, duration=-1,
        action_text="查看结果", on_action=lambda: None,
    )
    assert notice is not None and notice.action_button is not None
    qt_application.processEvents()
    assert notice.titleLabel.text() == "截图已完成"
    assert notice.action_button.text() == "查看结果"
    assert notice.content_edit.text() == content
    assert notice.width() <= 600
    # 相同字号的实际字形度量因平台字体回退而异；单行预算取独立原生控件而非固定像素。
    native_action = HyperlinkButton(window)
    native_action.setText("查看结果")
    native_action.ensurePolished()
    native_action.setFont(notice.action_button.font())
    native_bar = InfoBar(
        InfoBarIcon.INFORMATION, "参考标题", "参考正文", duration=-1,
        position=InfoBarPosition.NONE, parent=window,
    )
    margins = native_bar.hBoxLayout.contentsMargins()
    native_row_height = max(
        native_action.sizeHint().height(), native_bar.closeButton.height(),
        native_bar.iconWidget.height(),
    )
    assert notice.height() <= native_row_height + margins.top() + margins.bottom()
    assert not notice.titleLabel.wordWrap()
    assert isinstance(notice.content_edit, QLineEdit)
    for control in (
        notice.titleLabel, notice.content_edit, notice.action_button, notice.closeButton,
    ):
        assert notice.rect().contains(control.geometry())
        assert abs(control.geometry().center().y() - notice.height() // 2) <= 1
    assert window.rect().contains(notice.geometry())


def test_single_line_copy_uses_complete_text_on_isolated_offscreen_clipboard(
    window, qt_application,
):
    if qt_application.platformName() != "offscreen":
        pytest.skip("真实系统剪贴板不用于自动化复制测试")
    content = "Result\n" + "long-text " * 4000 + " END"
    notice = show_toast(window, "Details", content, duration=-1)
    assert notice is not None
    notice.content_edit.setFocus()
    QTest.keyClick(notice.content_edit, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier)
    QTest.keyClick(notice.content_edit, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier)
    assert qt_application.clipboard().text() == content.replace("\n", " ")
    assert notice.content_edit.text() == content.replace("\n", " ")
    assert notice.content == content


def test_duplicate_toasts_merge_and_stack_never_overflows(window, qt_application):
    first = show_toast(window, "完成", "内容相同", duration=-1)
    assert first is not None
    assert show_toast(window, "完成", "内容相同", duration=-1) is first
    notices = [first]
    for index in range(6):
        notices.append(show_toast(window, "提示", f"第{index}项", duration=-1))
    qt_application.processEvents()
    visible = [n for n in notices if isValid(n) and n.isVisible()]
    assert len(visible) == 3
    assert visible[-1].content == "第5项"
    assert visible[-1].geometry().bottom() == window.height() - 25
    for index, notice in enumerate(visible):
        assert window.rect().contains(notice.geometry())
        if index:
            assert not notice.geometry().intersects(visible[index - 1].geometry())
            assert notice.y() > visible[index - 1].geometry().bottom()
    window.resize(500, 260)
    qt_application.processEvents()
    for notice in notices:
        if isValid(notice) and notice.isVisible():
            assert window.rect().contains(notice.geometry())


def test_hover_pauses_auto_close_and_leaving_resumes_it(window, qt_application):
    notice = show_toast(window, "提示", "可停留阅读", duration=120)
    assert notice is not None
    destroyed = QSignalSpy(notice.destroyed)
    event = QEnterEvent(QPointF(1, 1), QPointF(1, 1), QPointF(1, 1))
    QApplication.sendEvent(notice, event)
    QTest.qWait(180)
    assert notice.isVisible() and destroyed.count() == 0
    QApplication.sendEvent(notice, QEvent(QEvent.Type.Leave))
    QTest.qWait(180)
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert destroyed.count() == 1
    assert not isValid(notice)


def test_action_runs_once_and_does_not_block_window(window, qt_application):
    calls = []
    notice = show_toast(
        window, "截图完成", "结果已保存", duration=-1,
        action_text="查看结果", on_action=lambda: calls.append("opened"),
    )
    assert notice is not None and notice.action_button is not None
    assert QApplication.activeModalWidget() is None
    QTest.mouseClick(notice.action_button, Qt.MouseButton.LeftButton)
    notice._activate_action()
    assert calls == ["opened"]
    assert window.isEnabled()


def test_window_close_releases_toasts_and_timers_and_rejects_late_notifications(
    window, qt_application,
):
    notice = show_toast(window, "错误", "可重试", level="error", duration=30000)
    assert notice is not None
    timer = notice._timer
    destroyed = QSignalSpy(notice.destroyed)
    window._closing = True
    window.close()
    assert not timer.isActive()
    assert show_toast(window, "晚到结果", "不再显示") is None
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert destroyed.count() == 1
    assert not isValid(timer)


def test_performance_missing_package_shows_toast_and_leaves_form_editable(
    qt_application, monkeypatch, tmp_path,
):
    from tests.test_performance_responsive import _build_performance_page

    values = dict(DEFAULTS, save_directory=str(tmp_path))
    settings = SimpleNamespace(
        get=values.get, set=values.__setitem__, save_directory=str(tmp_path),
    )
    monkeypatch.setattr(AppSettings, "instance", classmethod(lambda cls: settings))
    page, runner = _build_performance_page(package="")
    try:
        page.resize(860, 800)
        page.show()
        page.start_btn.click()
        page.start_btn.click()
        notices = [n for n in page.findChildren(ToastNotification) if n.isVisible()]
        assert len(notices) == 1
        assert notices[0].level == "warning"
        assert QApplication.activeModalWidget() is None
        assert runner.start_count == 0
        assert page.package_edit.isEnabled() and page.start_btn.isEnabled()
        page.package_edit.setFocus()
        QTest.keyClicks(page.package_edit, "com.example.app")
        assert page.package_edit.text() == "com.example.app"
    finally:
        page.close()


def test_toast_sits_at_bottom_without_covering_window_chrome(window):
    window.titleBar = QWidget(window)
    window.titleBar.resize(window.width(), 48)
    window.titleBar.show()
    notice = show_toast(window, "提示", "短正文", duration=-1)
    assert notice is not None
    assert notice.geometry().bottom() == window.height() - 25
    assert notice.width() < 520
    assert not notice.geometry().intersects(window.titleBar.geometry())


def test_same_request_completion_replaces_running_notice_and_uses_its_action(window):
    calls = []
    running = show_toast(window, "查询", "执行中", key="request-a", duration=-1)
    finished = show_toast(
        window, "查询", "完成", level="success", key="request-a", duration=-1,
        action_text="查看任务", on_action=lambda: calls.append("request-a"),
    )
    assert running._closed
    assert finished.level == "success"
    assert [n for n in window.findChildren(ToastNotification) if n.isVisible()] == [finished]
    finished.action_button.click()
    assert calls == ["request-a"]


def test_toast_keeps_device_selector_accessible(window):
    window._global_device_bar = QWidget(window)
    window._global_device_bar.setGeometry(20, 40, 800, 48)
    window._global_device_bar.show()
    notice = show_toast(window, "完成", "结果已记录", duration=-1)
    assert notice.geometry().bottom() == window.height() - 25
    assert not notice.geometry().intersects(window._global_device_bar.geometry())


@pytest.mark.parametrize("theme", ["Light", "Dark"])
def test_toasts_use_neutral_surface_and_distinct_status_icons(window, theme):
    BaseStyles.switch_theme(theme)
    reference = InfoBar(
        InfoBarIcon.INFORMATION, "Lesson 3", "参考提示", duration=-1,
        position=InfoBarPosition.NONE, parent=window,
    )
    reference.show()
    rendered = reference.grab().toImage()
    scale = rendered.devicePixelRatio()
    expected = rendered.pixelColor(round(12 * scale), round(5 * scale)).name()
    colors = []
    icons = []
    for level in ("info", "success", "warning", "error"):
        notice = show_toast(window, "操作", "状态", level=level, duration=-1)
        icons.append(notice.icon)
        QTest.qWait(20)
        rendered = notice.grab().toImage()
        scale = rendered.devicePixelRatio()
        colors.append(rendered.pixelColor(round(12 * scale), round(5 * scale)).name())
        notice.close()
    assert set(colors) == {expected}, colors
    assert len(set(icons)) == 4
    reference.close()


def test_visible_toast_follows_theme_without_losing_selection_or_bottom_anchor(
    window, qt_application,
):
    BaseStyles.switch_theme("Light")
    notice = show_toast(window, "提示", "保留已选择的正文", duration=-1)
    qt_application.processEvents()
    notice.content_edit.setFocus()
    notice.content_edit.setSelection(0, 3)
    selected = notice.content_edit.selectedText()
    for theme in ("Dark", "Light"):
        BaseStyles.switch_theme(theme)
        qt_application.processEvents()
        reference = InfoBar(
            InfoBarIcon.INFORMATION, "Lesson 3", "参考提示", duration=-1,
            position=InfoBarPosition.NONE, parent=window,
        )
        reference.show()
        colors = []
        for widget in (notice, reference):
            image = widget.grab().toImage()
            scale = image.devicePixelRatio()
            colors.append(image.pixelColor(round(12 * scale), round(5 * scale)))
        assert colors[0] == colors[1]
        assert notice.content_edit.selectedText() == selected
        assert notice.geometry().bottom() == window.height() - 25
        reference.close()


@pytest.mark.parametrize("theme", ["Light", "Dark"])
def test_toast_action_remains_readable_and_callable_after_accent_change(
    window, qt_application, theme,
):
    def luminance(color):
        channels = [value / 12.92 if value <= .04045 else ((value + .055) / 1.055) ** 2.4
                    for value in (color.redF(), color.greenF(), color.blueF())]
        return sum(value * weight for value, weight in zip(channels, (.2126, .7152, .0722)))

    BaseStyles.switch_theme(theme)
    calls = []
    notice = show_toast(
        window, "安装应用", "已完成", duration=-1,
        action_text="查看任务", on_action=lambda: calls.append("opened"),
    )
    previous_accent = BaseStyles.accent_color()
    try:
        for accent in ("#0F6CBD", "#7B3FB0"):
            BaseStyles.set_accent_color(accent)
            qt_application.processEvents()
            button = notice.action_button
            foreground = button.palette().color(QPalette.ColorRole.ButtonText)
            rendered = notice.grab().toImage()
            scale = rendered.devicePixelRatio()
            background = rendered.pixelColor(round(12 * scale), round(5 * scale))
            bright, dark = sorted((luminance(foreground), luminance(background)), reverse=True)
            assert (bright + .05) / (dark + .05) >= 4.5
            assert button.fontMetrics().horizontalAdvance(button.text()) < button.width()
            assert notice.rect().contains(button.geometry())
        QTest.mouseClick(notice.action_button, Qt.MouseButton.LeftButton)
        assert calls == ["opened"]
    finally:
        BaseStyles.set_accent_color(previous_accent)
