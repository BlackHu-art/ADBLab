"""验证投屏旋钮的真实档位、输入边界与主题字号度量。"""

import gc
import subprocess
import sys
from math import cos, radians, sin
from pathlib import Path
from weakref import ref

import pytest
from PySide6.QtCore import (
    SIGNAL,
    QAbstractAnimation,
    QCoreApplication,
    QEvent,
    QObject,
    QPoint,
    QSignalBlocker,
    Qt,
)
from PySide6.QtGui import QAccessible, QAccessibleActionInterface, QFont
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QApplication, QProxyStyle, QStyle, QWidget
from qfluentwidgets import themeColor

from gui.styles import BaseStyles
from gui.widgets.frame_animation import FrameAnimation
from gui.widgets.remote_parameter_dial import RemoteParameterDial

pytestmark = pytest.mark.ui


@pytest.fixture
def dial(qt_application):
    options = [(str(value), str(value), "Mbps") for value in (2, 4, 6, 8, 12, 16, 24, 32)]
    widget = RemoteParameterDial("码率", options)
    widget.resize(widget.sizeHint())
    widget.show()
    qt_application.processEvents()
    yield widget
    widget.close()


def test_dial_keeps_real_readout_when_signals_are_blocked(dial):
    assert (dial.minimum(), dial.maximum()) == (0, 7)
    interface = QAccessible.queryAccessibleInterface(dial)
    assert interface.text(QAccessible.Text.Name) == "码率"
    changed = QSignalSpy(dial.valueChanged)
    with QSignalBlocker(dial):
        dial.setValue(3)
    assert dial.options[dial.value()] == ("8", "8", "Mbps")
    assert "8 Mbps" in dial.toolTip()
    assert interface.text(QAccessible.Text.Value) == "8 Mbps"
    assert interface.text(QAccessible.Text.Description) == "8 Mbps"
    assert changed.count() == 0


def test_assistive_actions_adjust_real_stops_and_respect_session_lock(dial):
    interface = QAccessible.queryAccessibleInterface(dial)
    values = interface.valueInterface()
    actions = interface.actionInterface()
    more = QAccessibleActionInterface.increaseAction()
    less = QAccessibleActionInterface.decreaseAction()
    assert {more, less} <= set(actions.actionNames())
    assert (values.minimumValue(), values.maximumValue()) == (2, 32)
    values.setCurrentValue(8)
    assert interface.text(QAccessible.Text.Value) == "8 Mbps"
    assert values.currentValue() == ("8 Mbps" if sys.platform == "darwin" else 8)
    assert interface.textInterface() is None
    assert interface.tableCellInterface() is None
    actions.doAction(more)
    assert interface.text(QAccessible.Text.Value) == "12 Mbps"
    actions.doAction(less)
    assert dial.value() == 3
    dial.setDisabled(True)
    actions.doAction(more)
    values.setCurrentValue(24)
    assert dial.value() == 3


def test_default_size_accessible_at_end_of_numeric_stops(qt_application):
    widget = RemoteParameterDial("画面尺寸", [
        ("720p", "720", "px"), ("1280", "1280", "px"), ("Default", "默认", ""),
    ])
    try:
        interface = QAccessible.queryAccessibleInterface(widget)
        interface.valueInterface().setCurrentValue(1280)
        interface.actionInterface().doAction(QAccessibleActionInterface.increaseAction())
        assert widget.value() == 2
        assert interface.text(QAccessible.Text.Value) == "默认"
        interface.actionInterface().doAction(QAccessibleActionInterface.decreaseAction())
        assert interface.text(QAccessible.Text.Value) == "1280 px"
        interface.setText(QAccessible.Text.Value, "默认")
        assert widget.value() == 2
    finally:
        widget.close()


def test_accessibility_interface_released_when_python_owned_dial_is_dropped(qt_application):
    widget = RemoteParameterDial("方向", [("0", "自动", "")])
    interface_id = QAccessible.uniqueId(QAccessible.queryAccessibleInterface(widget))
    del widget
    gc.collect()
    assert QAccessible.accessibleInterface(interface_id) is None


def _close_dial_window() -> None:
    app = QApplication([])
    window = QWidget()
    dial = RemoteParameterDial("码率", [("8", "8", "Mbps")], window)
    window.show()
    app.processEvents()
    interface = ref(QAccessible.queryAccessibleInterface(dial))
    interface_id = QAccessible.uniqueId(interface())
    # 模拟退出时先释放 Python 回调；Qt 缓存监听 destroyed 的原生连接仍在。
    QObject.disconnect(dial, SIGNAL("destroyed(QObject*)"), dial, None)
    gc.collect()
    assert interface() is not None
    window.setEnabled(False)
    assert QAccessible.queryAccessibleInterface(dial).text(QAccessible.Text.Value) == "8 Mbps"
    window.close()
    window.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert QAccessible.accessibleInterface(interface_id) is None
    assert interface() is None


def test_window_close_keeps_dial_accessible_until_native_destruction():
    # 此回归可能令 Qt 在原生析构中终止，使用独立进程同时核对解释器正常退出。
    result = subprocess.run(
        [sys.executable, "-c",
         "from tests.test_remote_parameter_dial import _close_dial_window; _close_dial_window()"],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr


def test_click_drag_and_keyboard_stay_on_valid_stops(dial, qt_application):
    w, h = dial.width(), dial.height()
    start, end = QPoint(w // 4, int(h * .65)), QPoint(w * 3 // 4, int(h * .65))
    QTest.mousePress(dial, Qt.MouseButton.LeftButton, pos=start)
    assert dial.isSliderDown() and dial.value() == 0
    QTest.mouseMove(dial, end)
    QTest.mouseRelease(dial, Qt.MouseButton.LeftButton, pos=end)
    assert not dial.isSliderDown() and dial.value() == dial.maximum()
    QTest.keyClick(dial, Qt.Key.Key_Left)
    assert dial.options[dial.value()][0] == "24"
    QTest.keyClick(dial, Qt.Key.Key_Home)
    QTest.keyClick(dial, Qt.Key.Key_Right)
    assert dial.options[dial.value()][0] == "4"
    for unused in (QPoint(w // 2, int(h * .43)), QPoint(w // 2, h - 6)):
        QTest.mouseClick(dial, Qt.MouseButton.LeftButton, pos=unused)
    assert dial.options[dial.value()][0] == "4"
    dial.setDisabled(True)
    QTest.mouseClick(dial, Qt.MouseButton.LeftButton, pos=end)
    assert dial.options[dial.value()][0] == "4"


def test_font_growth_and_reset_preserve_selection_and_reserve_caption(dial, monkeypatch):
    old = dial.sizeHint()
    dial.setValue(7)
    font = QFont(dial.font())
    font.setPointSize(24)
    with monkeypatch.context() as m:
        m.setattr(BaseStyles, "font_for_role", lambda role: font)
        dial.refresh_metrics()
        assert dial.sizeHint().width() > old.width()
        assert dial.sizeHint().height() > old.height()
        assert dial.minimumSizeHint() == dial.sizeHint()
    dial.refresh_metrics()
    assert dial.value() == 7 and dial.sizeHint() == old


def test_single_stop_and_unitless_values(qt_application):
    dial = RemoteParameterDial("画面方向", [("0", "自动", "")])
    try:
        assert dial.minimum() == dial.maximum() == 0
        assert dial.accessibleDescription() == "自动"
        dial.resize(dial.sizeHint())
        assert not dial.grab().isNull()
        active, opposite = _ring_colors(dial, (90, 270))
        assert active == themeColor().name() and opposite != active
        with pytest.raises(ValueError):
            RemoteParameterDial("画面方向", [])
    finally:
        dial.close()


def test_wheel_changes_one_stop_only_with_focus_and_keeps_keyboard_feedback(dial, qt_application):
    from PySide6.QtCore import QPointF
    from PySide6.QtGui import QWheelEvent

    def wheel():
        event = QWheelEvent(
            QPointF(30, 30), QPointF(30, 30), QPoint(), QPoint(0, 120),
            Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier,
            Qt.ScrollPhase.NoScrollPhase, False,
        )
        qt_application.sendEvent(dial, event)
        return event.isAccepted()

    qt_application.setActiveWindow(dial.window())
    dial.clearFocus()
    assert not wheel() and dial.value() == 0
    dial.setFocus(Qt.FocusReason.TabFocusReason)
    assert dial.property("adblabKeyboardFocus")
    assert wheel() and dial.value() == 1
    QTest.mouseClick(dial, Qt.MouseButton.LeftButton, pos=QPoint(dial.width() // 2, 35))
    assert not dial.property("adblabKeyboardFocus")
    QTest.keyClick(dial, Qt.Key.Key_End)
    assert dial.property("adblabKeyboardFocus") and dial.value() == dial.maximum()


def _ring_point(dial, angle, scale=1):
    angle = radians(angle)
    ring = dial._radius - 1
    return QPoint(
        int((dial.width() / 2 + ring * cos(angle)) * scale),
        int((dial._center_y - ring * sin(angle)) * scale),
    )


def _ring_colors(dial, angles):
    image = dial.grab().toImage()
    return [image.pixelColor(_ring_point(dial, angle, image.devicePixelRatio())).name()
            for angle in angles]


def test_each_segment_has_its_own_hit_area_highlight_and_visible_gaps(dial):
    step = 270 / dial.maximum()
    centers = [225 - i * step for i in range(len(dial.options))]
    gaps = [center - step / 2 for center in centers[:-1]]
    for i, center in enumerate(centers):
        QTest.mouseClick(dial, Qt.MouseButton.LeftButton, pos=_ring_point(dial, center))
        assert dial.value() == i
        motion = dial.findChild(FrameAnimation)
        if motion is not None:
            motion.setCurrentTime(motion.duration())
        colors = _ring_colors(dial, centers)
        assert [j for j, color in enumerate(colors) if color == themeColor().name()] == [i]
        background = dial.grab().toImage().pixelColor(4, 4).name()
        gap_colors = _ring_colors(dial, gaps)
        # 粗高亮的圆角在一倍缩放下会与缝隙的背景像素混色。
        assert all(color not in colors[j:j + 2] for j, color in enumerate(gap_colors))
        assert background in gap_colors
        assert background not in colors
    # 首尾弧段延伸到原始扫角外，可见的圆弧仍可点击。
    for angle, expected in ((centers[0] + 10, 0), (centers[-1] - 10, dial.maximum())):
        QTest.mouseClick(dial, Qt.MouseButton.LeftButton, pos=_ring_point(dial, angle))
        assert dial.value() == expected


def test_preset_and_keyboard_reverse_from_painted_frame_without_extra_changes(dial):
    angles = range(225, -46, -2)
    initial = _ring_colors(dial, angles)
    changed = QSignalSpy(dial.valueChanged)
    with QSignalBlocker(dial):
        dial.setValue(6)
    assert dial.readout() == "24 Mbps" and changed.count() == 0
    motion = dial.findChild(FrameAnimation)
    assert motion is not None and motion.state() == QAbstractAnimation.State.Running
    assert _ring_colors(dial, angles) == initial
    motion.setCurrentTime(motion.duration() // 3)
    middle = _ring_colors(dial, angles)
    assert middle != initial
    QTest.keyClick(dial, Qt.Key.Key_Home)
    assert dial.readout() == "2 Mbps" and changed.count() == 1
    assert _ring_colors(dial, angles) == middle
    motion.setCurrentTime(motion.duration() // 2)
    assert _ring_colors(dial, angles) not in (middle, initial)
    motion.setCurrentTime(motion.duration())
    assert _ring_colors(dial, angles) == initial
    assert changed.count() == 1


@pytest.mark.parametrize("stop", ["hide", "disable", "reduced-motion"])
def test_interrupted_motion_settles_at_selected_stop(dial, stop):
    class ReducedMotionStyle(QProxyStyle):
        def styleHint(self, hint, option=None, widget=None, returnData=None):
            if hint == QStyle.StyleHint.SH_Widget_Animate:
                return 0
            return super().styleHint(hint, option, widget, returnData)

    dial.setValue(7)
    motion = dial.findChild(FrameAnimation)
    assert motion is not None and motion.state() == QAbstractAnimation.State.Running
    motion.setCurrentTime(motion.duration() // 4)
    if stop == "hide":
        dial.hide()
    elif stop == "disable":
        dial.setDisabled(True)
    else:
        style = ReducedMotionStyle("Fusion")
        style.setParent(dial)
        dial.setStyle(style)
    assert motion.state() == QAbstractAnimation.State.Stopped
    dial.setValue(3)
    dial.setEnabled(True)
    dial.show()
    assert motion.state() == QAbstractAnimation.State.Stopped
    assert _ring_colors(dial, [225 - 3 * 270 / dial.maximum()]) == [themeColor().name()]
