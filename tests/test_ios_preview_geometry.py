"""iOS 原生预览的窗口与视频区域需遵循设备画面比例。"""

from types import SimpleNamespace

import pytest
from PySide6.QtCore import QRect, QSize
from PySide6.QtTest import QTest

from gui.workers.ios_mirror_preview import _PreviewWindow
from tests.ui_geometry_helpers import activate_test_window, wait_until


def _assert_fills_video(window, frame):
    surface = window.surface.size()
    width, height = frame
    assert abs(surface.width() - surface.height() * width / height) <= 2
    assert window.screen().availableGeometry().contains(window.frameGeometry())


def test_cocoa_toolbar_tracks_native_drag_before_qt_move_delivery(qt_application):
    if qt_application.platformName() != "cocoa":
        pytest.skip("需要真实的 Cocoa 父子窗口")

    import objc
    from PySide6.QtCore import QEvent, QObject, Qt

    class HoldMoveEvent(QObject):
        def eventFilter(self, watched, event):
            return event.type() == QEvent.Type.Move

    backend = SimpleNamespace(frame_size=(0, 0))
    window, other = _PreviewWindow(backend), _PreviewWindow(backend)
    toolbar = window.controls

    def native(widget):
        return objc.objc_object(c_void_p=int(widget.winId())).window()

    def top(native_window):
        frame = native_window.frame()
        return frame.origin.y + frame.size.height

    for widget in (window, toolbar, other, other.controls):
        widget.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        # 原生窗口接受真实移动通知，透明且鼠标穿透，避免占用测试机的桌面交互。
        native(widget).setAlphaValue_(0.0)
        native(widget).setIgnoresMouseEvents_(True)
    owner, rail = native(window), native(toolbar)
    other_owner, other_rail = native(other), native(other.controls)
    hold_move = HoldMoveEvent(window)

    def assert_native_motion(dx, dy):
        before = rail.frame().origin
        origin = owner.frame().origin
        # 系统拖动可能早于 Qt 消费 Move；必须在任何下一次事件处理前保持相对位置。
        window.installEventFilter(hold_move)
        try:
            owner.setFrameOrigin_((origin.x + dx, origin.y + dy))
            after = rail.frame().origin
            assert (after.x - before.x, after.y - before.y) == pytest.approx((dx, dy))
        finally:
            window.removeEventFilter(hold_move)

    try:
        work = window.screen().availableGeometry()
        window.resize(min(260, work.width() // 3), min(400, work.height() // 2))
        window.move(work.center().x() - window.width() // 2, work.center().y() - 100)
        other.resize(window.size())
        other.move(work.left() + 10, work.top() + 10)
        other.show()
        window.show()
        qt_application.processEvents()
        other_placement = other_rail.frame()
        assert rail.frame().origin.x == pytest.approx(
            owner.frame().origin.x + owner.frame().size.width,
        )
        assert top(rail) == pytest.approx(top(owner))
        assert_native_motion(13, 4)
        # AppKit 以左下为原点。固定底边升高顶边时，工具窗必须继续对齐新的顶边。
        frame = owner.frame()
        owner.setFrame_display_((frame.origin, (frame.size.width, frame.size.height + 24)), True)
        qt_application.processEvents()
        assert top(rail) == pytest.approx(top(owner))
        window.move(work.right() - window.frameGeometry().width() + 1, window.y())
        qt_application.processEvents()
        assert rail.frame().origin.x + rail.frame().size.width == pytest.approx(
            owner.frame().origin.x,
        )
        assert top(rail) == pytest.approx(top(owner))
        assert_native_motion(-3, -5)
        window.hide()
        qt_application.processEvents()
        assert rail.parentWindow() is None and not rail.isVisible()
        window.show()
        qt_application.processEvents()
        assert rail.parentWindow() == owner
        assert_native_motion(-2, 3)
        window.close()
        qt_application.processEvents()
        assert rail.parentWindow() is None and not rail.isVisible()
        assert other_rail.isVisible() and other_rail.parentWindow() == other_owner
        assert other_rail.frame() == other_placement
    finally:
        window.close()
        other.close()
        qt_application.processEvents()


def test_controls_follow_their_own_window_outside_native_video(qt_application):
    from PySide6.QtCore import QPoint, Qt
    from PySide6.QtWidgets import QToolButton

    from gui.widgets.remote_toolbar import RemoteToolbar

    backend = SimpleNamespace(frame_size=(414, 896))
    android = RemoteToolbar()
    first, second = _PreviewWindow(backend), _PreviewWindow(backend)
    received = []
    copied = []
    try:
        for index, window in enumerate((first, second)):
            window.show()
            window.fit_frame(backend.frame_size)
            qt_application.processEvents()
            window.button_requested.connect(lambda action, i=index: received.append((i, action)))
            window.copy_requested.connect(lambda i=index: copied.append(i))
            buttons = window.controls.findChildren(QToolButton)
            assert len(buttons) == 4 and not any(button.isEnabled() for button in buttons)
            home, up, down, copy = buttons
            assert window.controls.width() == android.width()
            assert all(button.parentWidget() is home.parentWidget() for button in buttons)
            reference = android.findChild(QToolButton, "remoteToolbarCommand_HOME")
            assert reference is not None
            assert all(button.size() == reference.size() for button in buttons)
            assert all(button.iconSize() == reference.iconSize() for button in buttons)
            assert copy.objectName() == "iosPreviewButton_copy_frame"
            window.set_copy_enabled(True)
            assert copy.isEnabled() and not up.isEnabled()
            window.set_touch_enabled(True)
            assert all(button.accessibleName() and not button.icon().isNull() for button in buttons)
            assert up.icon().pixmap(16, 16).toImage() != down.icon().pixmap(16, 16).toImage()
            frame = window.frameGeometry()
            toolbar = window.controls.frameGeometry()
            assert window.surface.width() == window.width()
            assert toolbar.left() == frame.right() + 1
            assert toolbar.top() == frame.top()
            assert window.controls.height() < window.surface.height()
            assert window._control_scroll.verticalScrollBar().maximum() == 0
            pixel = (reference.width() // 2, 3)
            assert window.controls.grab().toImage().pixelColor(*pixel).alpha() == 255
            assert window.controls.grab().toImage().pixelColor(0, 0).alpha() == 0
            for button in buttons:
                QTest.mouseClick(button, Qt.MouseButton.LeftButton)
            window.set_touch_enabled(False)
            assert copy.isEnabled() and not home.isEnabled()
            window.set_copy_enabled(False)
            assert not copy.isEnabled()
            _assert_fills_video(window, backend.frame_size)
            origin = window.controls.mapToGlobal(QPoint())
            window.move(window.pos() + QPoint(12, 9))
            assert window.controls.mapToGlobal(QPoint()) - origin == QPoint(12, 9)
            for button in buttons:
                assert button.window() is window.controls
            assert window.controls.parentWidget() is window
            window.move(window.screen().availableGeometry().right() - frame.width() + 1, frame.y())
            assert window.controls.frameGeometry().right() == window.frameGeometry().left() - 1
            window.showMinimized()
            qt_application.processEvents()
            assert not window.controls.isVisible()
            window.showNormal()
            wait_until(qt_application, window.controls.isVisible, timeout_ms=1800)
            window.hide()
            assert not window.controls.isVisible()
            window.show()
            assert window.controls.isVisible()
            window.close()
            assert not window.controls.isVisible()
        assert received == [
            (i, action) for i in (0, 1) for action in ("home", "volumeup", "volumedown")
        ]
        assert copied == [0, 1]
    finally:
        first.close()
        second.close()
        android.dispose()
        android.close()


def test_first_frame_rotation_and_hint_follow_video_without_side_bars(qt_application):
    backend = SimpleNamespace(frame_size=(828, 1792))
    window = _PreviewWindow(backend)
    try:
        window.show()
        qt_application.processEvents()
        window.fit_frame(backend.frame_size)
        qt_application.processEvents()
        before = window.surface.size()
        _assert_fills_video(window, backend.frame_size)
        window.controls.setFixedWidth(window.controls.width() + 6)
        window.fit_frame(backend.frame_size)
        qt_application.processEvents()
        assert window.surface.size() == before
        window.hint.setText("要点击手机屏幕，请在这台设备上启动专用 WebDriverAgent（端口 18100）。")
        window.hint.show()
        window.fit_frame(backend.frame_size)
        qt_application.processEvents()
        _assert_fills_video(window, backend.frame_size)
        assert window.hint.geometry().top() == window.surface.geometry().bottom() + 1
        assert window.hint.height() >= window.hint.heightForWidth(window.width())
        window.hint.hide()
        window.fit_frame(backend.frame_size)
        qt_application.processEvents()
        assert window.surface.size() == before

        backend.frame_size = (1792, 828)
        window.fit_frame(backend.frame_size)
        qt_application.processEvents()
        _assert_fills_video(window, backend.frame_size)
        assert window.surface.width() > window.surface.height()
        assert window.surface.width() <= window.screen().availableGeometry().width()
    finally:
        window.close()


@pytest.mark.usefixtures("all_controls_tab_focus")
def test_short_landscape_keeps_every_button_reachable_by_keyboard(qt_application, monkeypatch):
    from PySide6.QtCore import QPoint, Qt
    from PySide6.QtWidgets import QToolButton

    backend = SimpleNamespace(frame_size=(896, 414))
    window = _PreviewWindow(backend)
    area = QRect(window.screen().availableGeometry().topLeft(), QSize(235, 200))
    monkeypatch.setattr(window, "screen", lambda: SimpleNamespace(availableGeometry=lambda: area))
    try:
        window.show()
        window.fit_frame(backend.frame_size)
        window.set_touch_enabled(True)
        window.set_copy_enabled(True)
        qt_application.processEvents()
        _assert_fills_video(window, backend.frame_size)
        assert window._control_scroll.verticalScrollBar().maximum() > 0
        buttons = window.controls.findChildren(QToolButton)
        activate_test_window(window)
        QTest.keyClick(window, Qt.Key.Key_Tab)
        viewport = window._control_scroll.viewport()
        for button in buttons:
            wait_until(qt_application, lambda: button.hasFocus()
                       and bool(button.property("adblabKeyboardFocus")), timeout_ms=1000)
            assert viewport.rect().contains(QRect(button.mapTo(viewport, QPoint()), button.size()))
            QTest.keyClick(button, Qt.Key.Key_Tab)
    finally:
        window.close()


def test_resize_preserves_user_scale_through_same_aspect_frames_and_rotation(qt_application):
    backend = SimpleNamespace(frame_size=(414, 896))
    window = _PreviewWindow(backend)
    try:
        window.show()
        qt_application.processEvents()
        window.fit_frame(backend.frame_size)
        qt_application.processEvents()
        width = min(215, window.width() - 30)
        window.resize(width, window.height())
        QTest.qWait(40)
        _assert_fills_video(window, backend.frame_size)
        assert window.width() == width
        size = window.surface.size()
        backend.frame_size = (828, 1792)
        window.fit_frame(backend.frame_size)
        assert window.surface.size() == size
        window.fit_frame((0, 0))
        assert window.surface.size() == size
        backend.frame_size = (896, 414)
        window.fit_frame(backend.frame_size)
        qt_application.processEvents()
        rotated = window.surface.size()
        assert abs(rotated.width() - size.height()) <= 1
        assert abs(rotated.height() - size.width()) <= 1
        width_limit = window.screen().availableGeometry().width() - window.controls.width() - 8
        height = min(165, width_limit * 414 // 896)
        window.resize(window.width(), height)
        QTest.qWait(40)
        _assert_fills_video(window, backend.frame_size)
        assert window.surface.size() == QSize(round(height * 896 / 414), height)
    finally:
        window.close()


def test_small_work_area_fits_title_bar_multiline_status_and_rotated_video(
    qt_application, monkeypatch,
):
    backend = SimpleNamespace(frame_size=(828, 1792))
    window = _PreviewWindow(backend)
    area = QRect(window.screen().availableGeometry().topLeft(), QSize(430, 520))
    monkeypatch.setattr(window, "screen", lambda: SimpleNamespace(availableGeometry=lambda: area))
    try:
        window.show()
        qt_application.processEvents()
        font = window.hint.font()
        font.setPointSize(17)
        window.hint.setFont(font)
        window.hint.setText("Touch control is unavailable. Check that this device is still "
                            "connected by USB and that its touch service is running.")
        window.hint.show()
        for backend.frame_size in ((828, 1792), (1792, 828)):
            window.fit_frame(backend.frame_size)
            qt_application.processEvents()
            _assert_fills_video(window, backend.frame_size)
            assert window.surface.height() > 120
            natural = window.hint.heightForWidth(window.width())
            if window.hint.height() < natural:
                assert window.hint.toolTip() == window.hint.text()
            else:
                assert window.hint.toolTip() == ""
            assert window.hint.geometry().top() == window.surface.geometry().bottom() + 1
    finally:
        window.close()


def test_maximized_preview_can_show_status_and_restore_video_fit(qt_application):
    backend = SimpleNamespace(frame_size=(828, 1792))
    window = _PreviewWindow(backend)
    try:
        window.show()
        qt_application.processEvents()
        window.fit_frame(backend.frame_size)
        window.showMaximized()
        qt_application.processEvents()
        window.hint.setText("Touch control requires a connection.")
        window.hint.show()
        window.fit_frame(backend.frame_size)
        qt_application.processEvents()
        assert window.hint.height() > window.hint.fontMetrics().height()
        window.showNormal()
        qt_application.processEvents()
        window.fit_frame(backend.frame_size)
        qt_application.processEvents()
        _assert_fills_video(window, backend.frame_size)
    finally:
        window.close()
