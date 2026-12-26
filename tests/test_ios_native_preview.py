"""逐台原生预览的设备身份、首帧和资源边界回归。"""

import ctypes
import io
import sys

import pytest

from gui.workers.ios_mirror_preview import run_worker
from services.remote.ios_native import CaptureError, normalize_udid
from services.remote.ios_native.macos import select_muxed_device
from services.remote.ios_native.windows import CaptureOptions, VideoFrameInfo, WindowsCapture

UDID = '12345678-1234567890abcdef'


class FakeDevice:
    def __init__(self, uid):
        self.uid = uid

    def uniqueID(self):
        return self.uid


def test_select_only_exact_unique_muxed_source():
    other = FakeDevice('123456781234567890abcdee')
    selected = FakeDevice(UDID.upper().replace('-', ''))
    assert select_muxed_device(UDID, [other, selected]) is selected
    assert select_muxed_device(UDID, [other]) is None
    assert select_muxed_device(UDID, [selected, selected]) is None
    assert normalize_udid('/' + UDID) == ''
    assert normalize_udid('a' * 40) == 'a' * 40


def test_rejects_malformed_command_before_camera_access():
    output = io.StringIO()
    assert run_worker(io.StringIO('file:wrong\n'), output) != 0
    assert output.getvalue() == 'error:invalid_device\n'


def test_pointer_maps_video_boundaries_and_streams_mouse_gestures(qt_application):
    from types import SimpleNamespace

    from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
    from PySide6.QtGui import QMouseEvent
    from PySide6.QtTest import QTest

    from gui.workers.ios_mirror_preview import _TapSurface

    backend = SimpleNamespace(frame_size=(100, 200))
    surface = _TapSurface(backend, None)
    surface.resize(400, 400)
    events = []
    surface.pointer.connect(lambda *value: events.append(value))
    surface.interrupted.connect(lambda: events.append(("cancel",)))
    left = Qt.MouseButton.LeftButton

    def move(x, y):
        pos = QPointF(x, y)
        event = QMouseEvent(QEvent.Type.MouseMove, pos, pos, Qt.MouseButton.NoButton,
                            left, Qt.KeyboardModifier.NoModifier)
        qt_application.sendEvent(surface, event)

    try:
        QTest.mouseClick(surface, left, pos=QPoint(50, 200))
        QTest.mouseClick(surface, Qt.MouseButton.RightButton, pos=QPoint(200, 200))
        assert not any(value[0] in ("down", "up") for value in events)
        events.clear()
        QTest.mousePress(surface, left, pos=QPoint(250, 300))
        assert [e[:-1] for e in events] == [("down", .75, .75, .5)]
        QTest.qWait(25)
        move(160, 204)
        QTest.mouseRelease(surface, left, pos=QPoint(160, 204))
        assert [e[:-1] for e in events] == [
            ("down", .75, .75, .5), ("move", .3, .51, .5), ("up", .3, .51, .5),
        ]
        assert events[-1][-1] - events[0][-1] >= .02
        events.clear()
        QTest.mouseClick(surface, left, pos=QPoint(101, 1))
        QTest.mouseDClick(surface, left, pos=QPoint(101, 1))
        QTest.mouseRelease(surface, left, pos=QPoint(101, 1))
        assert [e[0] for e in events] == ["down", "up", "double_down", "up"]
        for interrupted in ("outside", "rotation", "deactivate", "ungrab"):
            events.clear()
            QTest.mousePress(surface, left, pos=QPoint(200, 200))
            if interrupted == "outside":
                move(10, 100)
            elif interrupted == "rotation":
                backend.frame_size = (200, 100)
                surface.check_frame()
            else:
                reason = (QEvent.Type.WindowDeactivate if interrupted == "deactivate"
                          else QEvent.Type.UngrabMouse)
                qt_application.sendEvent(surface, QEvent(reason))
            QTest.mouseRelease(surface, left, pos=QPoint(200, 200))
            assert [e[0] for e in events] == ["down", "cancel"]
        backend.frame_size = (0, 0)
        events.clear()
        QTest.mouseClick(surface, left, pos=QPoint(200, 200))
        assert not any(e[0] in ("down", "up") for e in events)
    finally:
        surface.close()


def test_wda_double_click_is_one_gesture_and_focus_loss_cancels_deferred_single(qt_application):
    from types import SimpleNamespace

    from PySide6.QtCore import QEvent, QPoint, Qt
    from PySide6.QtTest import QTest

    from gui.workers.ios_mirror_preview import _PreviewWindow

    window = _PreviewWindow(SimpleNamespace(frame_size=(200, 400)))
    window.resize(200, 400)
    window.show()
    qt_application.processEvents()
    surface = window.surface
    surface.combine_taps = True
    events = []
    surface.pointer.connect(lambda phase, *_: events.append(phase))
    surface.interrupted.connect(lambda: events.append("cancel"))
    left = Qt.MouseButton.LeftButton
    center = QPoint(surface.width() // 2, surface.height() // 2)
    try:
        QTest.mouseClick(surface, left, pos=center)
        assert events == ["down"]
        QTest.mouseDClick(surface, left, pos=center)
        QTest.mouseRelease(surface, left, pos=center)
        QTest.qWait(qt_application.doubleClickInterval() + 35)
        assert events == ["down", "double"]
        events.clear()
        QTest.mouseClick(surface, left, pos=center)
        qt_application.sendEvent(window, QEvent(QEvent.Type.WindowDeactivate))
        QTest.qWait(qt_application.doubleClickInterval() + 35)
        assert events == ["down", "cancel"]
        events.clear()
        QTest.mousePress(surface, left, pos=center)
        QTest.qWait(qt_application.doubleClickInterval() + 35)
        QTest.mouseRelease(surface, left, pos=center)
        assert events == ["down", "up"]
    finally:
        window.close()


@pytest.mark.parametrize("suspend", ["hide", "minimize"])
def test_preview_drops_tool_and_surface_presses_across_suspension(qt_application, suspend):
    from types import SimpleNamespace

    from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
    from PySide6.QtGui import QMouseEvent, QWheelEvent
    from PySide6.QtTest import QTest

    from gui.workers.ios_mirror_preview import _PreviewWindow
    from tests.ui_geometry_helpers import wait_until

    window = _PreviewWindow(SimpleNamespace(frame_size=(200, 400)), home_indicator=True)
    window.resize(200, 400)
    window.set_touch_enabled(True)
    window.set_copy_enabled(True)
    surface = window.surface
    surface.combine_taps = True
    actions = []
    window.button_requested.connect(actions.append)
    window.copy_requested.connect(lambda: actions.append("copy"))
    surface.pointer.connect(lambda phase, *_: actions.append(phase))
    left = Qt.MouseButton.LeftButton
    home, up, down, copy = window._buttons.values()
    try:
        window.show()
        wait_until(qt_application, home.isVisible)
        QTest.mousePress(home, left)
        assert home.isDown()
        if suspend == "hide":
            window.hide()
        else:
            window.showMinimized()
            if qt_application.platformName() == "cocoa":
                wait_until(qt_application, lambda: not window.windowHandle().isExposed())
        wait_until(qt_application, lambda: not home.isVisible())
        # 按下事件迟到时，工具栏和画面都不能记录下一次松开的起点。
        QTest.mousePress(up, left)
        QTest.keyPress(down, Qt.Key.Key_Space)
        QTest.mouseClick(copy, left)
        center = surface.rect().center()
        pos = QPointF(center)
        qt_application.sendEvent(surface, QWheelEvent(
            pos, pos, QPoint(0, -2), QPoint(), Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier, Qt.ScrollPhase.ScrollUpdate, False,
        ))
        QTest.mouseClick(surface, left, pos=center)
        bar = QPoint(surface.width() // 2, surface.height() - 2)
        QTest.mousePress(surface, left, pos=bar)
        window.showNormal()
        wait_until(qt_application, home.isVisible)
        QTest.mouseRelease(surface, left, pos=bar)
        # 按住移回按钮时 Qt 可能重新置为按下，不能把它当成恢复后的新操作。
        pos = QPointF(home.rect().center())
        qt_application.sendEvent(home, QMouseEvent(
            QEvent.Type.MouseMove, pos, pos, Qt.MouseButton.NoButton, left,
            Qt.KeyboardModifier.NoModifier,
        ))
        QTest.mouseRelease(home, left)
        QTest.mouseRelease(up, left)
        QTest.keyRelease(down, Qt.Key.Key_Space)
        assert actions == []
        QTest.mouseClick(home, left)
        QTest.keyClick(up, Qt.Key.Key_Space)
        QTest.mouseClick(copy, left)
        QTest.mouseClick(surface, left, pos=bar)
        QTest.mouseClick(surface, left, pos=center)
        surface.finish_before_button()
        assert actions == ["home", "volumeup", "copy", "home", "down", "up"]
    finally:
        window.close()


@pytest.mark.parametrize("interrupt", ["deactivate", "disable"])
def test_toolbar_drag_back_requires_uninterrupted_press(qt_application, interrupt):
    from types import SimpleNamespace

    from PySide6.QtCore import QEvent, QPointF, Qt
    from PySide6.QtGui import QMouseEvent
    from PySide6.QtTest import QTest

    from gui.workers.ios_mirror_preview import _PreviewWindow

    window = _PreviewWindow(SimpleNamespace(frame_size=(200, 400)))
    window.set_touch_enabled(True)
    home = window._buttons["home"]
    actions = []
    window.button_requested.connect(actions.append)
    left = Qt.MouseButton.LeftButton
    try:
        window.show()
        qt_application.processEvents()
        for cancel in (True, False):
            QTest.mousePress(home, left)
            if cancel:
                if interrupt == "deactivate":
                    qt_application.sendEvent(window.controls, QEvent(QEvent.Type.WindowDeactivate))
                else:
                    window.set_touch_enabled(False)
                    window.set_touch_enabled(True)
            for pos in (QPointF(-1, -1), QPointF(home.rect().center())):
                qt_application.sendEvent(home, QMouseEvent(
                    QEvent.Type.MouseMove, pos, pos, Qt.MouseButton.NoButton, left,
                    Qt.KeyboardModifier.NoModifier,
                ))
            QTest.mouseRelease(home, left)
            assert actions == ([] if cancel else ["home"])
    finally:
        window.close()


def test_wheel_tracks_pixel_deltas_and_ignores_momentum(qt_application):
    from types import SimpleNamespace

    from PySide6.QtCore import QPoint, QPointF, Qt
    from PySide6.QtGui import QWheelEvent
    from PySide6.QtTest import QTest

    from gui.workers.ios_mirror_preview import _TapSurface

    surface = _TapSurface(SimpleNamespace(frame_size=(200, 400)), None)
    surface.resize(200, 400)
    events = []
    surface.pointer.connect(lambda phase, x, y, *_: events.append((phase, x, y)))

    def wheel(phase, pixel, angle=QPoint()):
        pos = QPointF(100, 200)
        event = QWheelEvent(pos, pos, pixel, angle, Qt.MouseButton.NoButton,
                            Qt.KeyboardModifier.NoModifier, phase, False)
        qt_application.sendEvent(surface, event)

    try:
        wheel(Qt.ScrollPhase.ScrollBegin, QPoint())
        wheel(Qt.ScrollPhase.ScrollUpdate, QPoint(10, -20))
        wheel(Qt.ScrollPhase.ScrollUpdate, QPoint(20, -20))
        wheel(Qt.ScrollPhase.ScrollMomentum, QPoint(100, -100))
        wheel(Qt.ScrollPhase.ScrollEnd, QPoint())
        assert events == [("down", .5, .5), ("move", .55, .45),
                          ("move", .65, .4), ("up", .65, .4)]
        events.clear()
        wheel(Qt.ScrollPhase.NoScrollPhase, QPoint(), QPoint(0, 120))
        QTest.qWait(150)
        assert [e[0] for e in events] == ["down", "move", "up"]
        assert events[-1][2] > events[0][2]
    finally:
        surface.close()


def test_home_indicator_click_and_drag_keep_distinct_device_actions(qt_application):
    from types import SimpleNamespace

    from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
    from PySide6.QtGui import QMouseEvent
    from PySide6.QtTest import QTest

    from gui.workers.ios_mirror_preview import _TapSurface

    backend = SimpleNamespace(frame_size=(200, 400))
    surface = _TapSurface(backend, None, home_indicator=True)
    surface.resize(400, 400)
    events = []
    surface.pointer.connect(lambda phase, x, y, *_: events.append((phase, x, y)))
    surface.home_requested.connect(lambda: events.append(("home",)))
    left = Qt.MouseButton.LeftButton
    bar = QPoint(200, 396)
    try:
        QTest.mouseClick(surface, left, pos=bar)
        assert events == [("home",)]
        events.clear()
        QTest.mousePress(surface, left, pos=bar)
        assert not events
        dest = QPointF(200, 270)
        qt_application.sendEvent(surface, QMouseEvent(
            QEvent.Type.MouseMove, dest, dest, Qt.MouseButton.NoButton, left,
            Qt.KeyboardModifier.NoModifier,
        ))
        QTest.mouseRelease(surface, left, pos=dest.toPoint())
        assert events == [("down", .5, .99), ("move", .5, .675), ("up", .5, .675)]
        events.clear()
        QTest.mouseClick(surface, left, pos=QPoint(160, 396))
        assert [e[0] for e in events] == ["down", "up"]
        events.clear()
        QTest.mousePress(surface, left, pos=bar)
        qt_application.sendEvent(surface, QEvent(QEvent.Type.WindowDeactivate))
        QTest.mouseRelease(surface, left, pos=bar)
        QTest.mouseClick(surface, left, pos=QPoint(10, 396))
        assert not events
        backend.frame_size = (400, 200)
        QTest.mouseClick(surface, left, pos=QPoint(200, 298))
        assert events == [("home",)]
    finally:
        surface.close()
    legacy = _TapSurface(backend, None)
    legacy.resize(400, 400)
    events.clear()
    legacy.pointer.connect(lambda phase, *_: events.append(phase))
    legacy.home_requested.connect(lambda: events.append("home"))
    try:
        QTest.mouseClick(legacy, left, pos=QPoint(200, 298))
        assert events == ["down", "up"]
    finally:
        legacy.close()


def test_wda_dispatches_single_promptly_and_late_second_click_only_once(qt_application):
    from types import SimpleNamespace

    from PySide6.QtCore import QPoint, Qt
    from PySide6.QtTest import QTest

    from gui.workers.ios_mirror_preview import _TapSurface

    old = qt_application.doubleClickInterval()
    qt_application.setDoubleClickInterval(700)
    surface = _TapSurface(SimpleNamespace(frame_size=(200, 400)), None)
    surface.resize(200, 400)
    surface.combine_taps = True
    events = []
    surface.pointer.connect(lambda phase, *_: events.append(phase))
    left, pos = Qt.MouseButton.LeftButton, QPoint(100, 200)
    try:
        QTest.mouseClick(surface, left, pos=pos)
        QTest.qWait(235)
        assert events == ["down", "up"]
        QTest.mouseDClick(surface, left, pos=pos)
        QTest.mouseRelease(surface, left, pos=pos)
        QTest.qWait(235)
        assert events == ["down", "up", "double_down", "up"]
    finally:
        surface.close()
        qt_application.setDoubleClickInterval(old)


def test_pointer_backpressure_keeps_boundaries_and_aborts_undelivered_gestures():
    from gui.workers.ios_mirror_preview import _PointerQueue

    queue = _PointerQueue()

    def sample(phase, pos):
        queue.add(phase, pos, pos, 1, pos)

    sample("down", .1)
    assert queue.take()[0] == "down"
    for i in range(100):
        sample("move", i / 100)
    sample("up", 1)
    sample("double_down", .7)
    sample("up", .7)
    sample("down", .4)
    sample("up", .4)
    assert [queue.take()[:2] for _ in range(4)] == [
        ("move", .99), ("up", 1), ("down", .7), ("up", .7),
    ]
    assert queue.take() is None
    sample("down", .1)
    queue.take()
    sample("move", .2)
    queue.interrupt()
    assert queue.take()[:2] == ("cancel", .1)
    assert queue.take() is None
    sample("down", .6)
    queue.interrupt()
    assert queue.take() is None


@pytest.mark.parametrize("hid_lost", [False, True])
def test_preview_remains_live_and_switches_only_future_gestures(hid_lost):
    _run_touch_preview(hid_lost)


@pytest.mark.parametrize("suspend", ["hide", "minimize"])
def test_preview_discards_queued_home_while_hidden_and_accepts_fresh_input(suspend):
    _run_touch_preview(False, suspend)


def test_preview_releases_in_flight_contact_before_reshow():
    import subprocess

    program = (
        "from tests.test_ios_native_preview import _exercise_hidden_contact; "
        "_exercise_hidden_contact()"
    )
    result = subprocess.run([sys.executable, "-c", program], capture_output=True,
                            text=True, timeout=15)
    assert result.returncode == 0, result.stderr


def _exercise_hidden_contact():
    import queue
    from threading import Event
    from unittest.mock import Mock, patch

    from PySide6.QtCore import Qt, QTimer
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication

    from gui.styles import BaseStyles  # noqa: F401 先于 QApplication 初始化主题与缩放策略
    from gui.workers import ios_mirror_preview as preview
    from tests.ui_geometry_helpers import wait_until

    app = QApplication([])
    commands = queue.Queue()
    source = Mock(readline=lambda _limit: commands.get(timeout=10))
    backend = Mock(frame_size=(414, 896), confirmed_binding="", poll=lambda: True)
    touch = Mock(backend_name="USB HID")
    release = Event()
    phases, errors = [], []

    def pointer(phase, *_):
        phases.append(phase)
        if phase == "down":
            assert release.wait(2)

    touch.pointer.side_effect = pointer

    def drive():
        try:
            window = next(w for w in app.topLevelWidgets() if isinstance(w, preview._PreviewWindow))
            surface = window.surface
            wait_until(app, lambda: window._buttons["home"].isEnabled())
            QTest.mousePress(surface, Qt.MouseButton.LeftButton)
            wait_until(app, lambda: phases == ["down"])
            window.hide()
            release.set()
            # 按住时隐藏，设备在窗口再次可见之前就应释放触点。
            wait_until(app, lambda: phases == ["down", "cancel"])
            window.show()
            QTest.mouseRelease(surface, Qt.MouseButton.LeftButton)
            QTest.mouseClick(surface, Qt.MouseButton.LeftButton)
            wait_until(app, lambda: phases == ["down", "cancel", "down", "up"])
        except Exception as exc:
            errors.append(exc)
        finally:
            release.set()
            commands.put("stop\n")

    with patch.object(preview, "create_backend", return_value=backend), \
         patch.object(preview, "TouchSession", return_value=touch):
        QTimer.singleShot(0, drive)
        assert preview._preview(UDID, source, io.StringIO(), "") == 0
    if errors:
        raise errors[0]
    assert phases == ["down", "cancel", "down", "up"]
    touch.close.assert_called_once()


def _run_touch_preview(hid_lost, suspend=None):
    import subprocess

    # 与生产一致，辅助窗口拥有独立的 QApplication、译本和退出事件循环。
    program = (
        "from tests.test_ios_native_preview import _exercise_touch_preview; "
        f"_exercise_touch_preview({hid_lost!r}, {suspend!r})"
    )
    result = subprocess.run([sys.executable, "-c", program], capture_output=True,
                            text=True, timeout=15)
    assert result.returncode == 0, result.stderr


def _exercise_touch_preview(hid_lost, suspend=None):
    import queue
    from threading import Event, get_ident
    from unittest.mock import Mock

    from PySide6.QtCore import QPoint, Qt, QTimer
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication, QToolButton

    from gui.styles import BaseStyles  # noqa: F401 先于 QApplication 初始化主题与缩放策略
    from gui.workers import ios_mirror_preview as preview

    qt_application = QApplication([])
    commands = queue.Queue()
    source = Mock(readline=lambda _limit: commands.get(timeout=5))
    output = io.StringIO()
    backend = Mock(frame_size=(414, 896), confirmed_binding="", poll=lambda: True)
    touch = Mock(backend_name="USB HID" if hid_lost else "WDA")
    calls = []
    cancel_threads = []
    main_thread = get_ident()
    touch.cancel.side_effect = lambda: cancel_threads.append(get_ident())

    release_prepare = Event()
    preparing_threads = []

    def prepare():
        preparing_threads.append(get_ident())
        assert release_prepare.wait(timeout=2)

    touch.prepare.side_effect = prepare

    phases = []
    release_up = Event()
    buttons = []
    disabled_while_queued = []
    hidden_receipts = []
    targets = []

    def pointer(phase, x, y, aspect, stamp):
        assert stamp > 0
        phases.append(phase)
        if phase == "up":
            assert release_up.wait(timeout=2)
        if phase != "down":
            return
        calls.append((x, y, aspect, get_ident()))
        if len(calls) == 1:
            if hid_lost:
                touch.backend_name = "WDA"
                raise preview.TouchError("hid_unavailable")
            raise preview.TouchError("touch_unavailable")

    def session_for(device):
        assert device == UDID
        return touch

    touch.pointer.side_effect = pointer

    def press_button(name):
        buttons.append((name, get_ident()))
        if name == "home" and len(buttons) == 1:
            raise preview.TouchError("touch_button_unavailable")

    touch.press_button.side_effect = press_button
    hints = []
    watch = QTimer()

    phase = "starting"
    last_state = ()

    def drive():
        nonlocal phase, last_state
        window = next((w for w in qt_application.topLevelWidgets()
                       if isinstance(w, preview._PreviewWindow)), None)
        if window is None or "ready" not in output.getvalue():
            return
        if phase == "hidden" and hidden_receipts:
            # Cocoa 的最小化动画可能晚于 Qt 状态变化，提前恢复会被系统随后再次最小化。
            if (suspend == "minimize" and qt_application.platformName() == "cocoa"
                    and window.windowHandle().isExposed()):
                return
            window.showNormal()
            phase = "restored"
            return
        surface = window.surface
        if not surface.isVisible():
            return
        # 浮动工具栏也有装饰标签。只检查视频下方的提示和实际的主页按钮。
        label = window.hint
        button = window.findChild(QToolButton, "iosPreviewButton_home")
        connected = window.windowTitle() == "ADBLab · iOS · " + touch.backend_name
        last_state = (phase, connected, label.isVisible(), button.isVisible(), button.isEnabled())

        def click():
            w, h = surface.width(), surface.height()
            pos = QPoint(w // 2, h // 2)
            if phase in {"first_tap", "reconnecting", "button_failed"}:
                # 高缩放下提示行会缩小视频。奇数边长的中间像素比几何中心偏半个像素。
                fw, fh = backend.frame_size
                scale = min(w / fw, h / fh)
                targets.append((.5 + (pos.x() - w / 2) / (scale * fw),
                                .5 + (pos.y() - h / 2) / (scale * fh)))
            QTest.mouseClick(surface, Qt.MouseButton.LeftButton, pos=pos)

        if phase == "starting" and preparing_threads and not connected:
            click()
            click()
            release_prepare.set()
            phase = "first_tap"
        elif phase == "first_tap" and connected and not label.isVisible():
            click()
            phase = "reconnecting" if hid_lost else "failed"
        elif phase == "failed" and label.isVisible():
            hints.append(label.text())
            click()
            phase = "reconnecting"
        elif phase == "reconnecting" and len(preparing_threads) == 2 and connected:
            click()
            phase = "finishing"
        elif (phase == "finishing" and phases == ["down", "down", "up"]
              and not label.isVisible() and button.isVisible() and button.isEnabled()):
            QTest.mouseClick(button, Qt.MouseButton.LeftButton)
            disabled_while_queued.append(not button.isEnabled() and not buttons)
            QTest.mouseClick(button, Qt.MouseButton.LeftButton)
            if suspend:
                # 等在途抬指的真实回执到达，再恢复窗口，避免用延时猜测线程先后。
                def observe_receipt():
                    if phase == "hidden":
                        hidden_receipts.append((button.isEnabled(), label.isHidden(), len(buttons)))

                surface.input_finished.connect(observe_receipt, Qt.ConnectionType.QueuedConnection)
                phase = "hidden"
                if suspend == "hide":
                    window.hide()
                else:
                    window.showMinimized()
            else:
                phase = "button_failed"
            release_up.set()
        elif (phase == "restored" and not window.isMinimized()
              and button.isVisible() and button.isEnabled()):
            QTest.mouseClick(button, Qt.MouseButton.LeftButton)
            phase = "button_failed"
        elif (phase == "button_failed" and connected and len(buttons) == 1
              and label.isVisible() and window.controls.isEnabled() and button.isEnabled()):
            click()
            phase = "touch_after_button"
        elif phase == "touch_after_button" and phases[-2:] == ["down", "up"] and len(phases) == 5:
            QTest.mouseClick(surface, Qt.MouseButton.LeftButton,
                             pos=QPoint(surface.width() // 2, surface.height() - 2))
            phase = "home"
        elif phase == "home" and len(buttons) == 2 and not label.isVisible():
            commands.put("stop\n")
            watch.stop()

    watch.timeout.connect(drive)
    timeout = QTimer()
    timeout.setSingleShot(True)
    timeout.timeout.connect(lambda: commands.put("stop\n"))
    watch.start(30)
    timeout.start(4000)
    try:
        with pytest.MonkeyPatch.context() as monkeypatch:
            monkeypatch.setattr(preview, "create_backend", lambda: backend)
            monkeypatch.setattr(preview, "TouchSession", session_for)
            monkeypatch.setenv("ADBLAB_PREVIEW_HOME_INDICATOR", "1")
            assert preview._preview(UDID, source, output, "") == 0
    finally:
        watch.stop()
        timeout.stop()
    assert len(preparing_threads) == 2 and main_thread not in preparing_threads
    assert hidden_receipts == ([(True, True, 0)] if suspend else []), hidden_receipts
    assert len(calls) == 3 and phases == ["down", "down", "up", "down", "up"], (
        phases, last_state, disabled_while_queued, [name for name, _thread in buttons],
    )
    assert disabled_while_queued == [True]
    assert [button for button, thread in buttons if thread != main_thread] == ["home", "home"]
    if hid_lost:
        assert not hints
    else:
        assert hints and "18100" in hints[0]
    for (x, y, aspect, thread), target in zip(calls, targets, strict=True):
        assert (x, y) == pytest.approx(target, abs=1e-6)
        assert aspect == 414 / 896 and thread != main_thread
    assert cancel_threads and cancel_threads[0] != main_thread
    touch.close.assert_called_once()
    backend.close.assert_called_once()


@pytest.mark.parametrize("outcome", [
    "success", "reconnect", "button_error", "hide", "hide_error", "stop", "close",
])
def test_volume_clicks_remain_ordered_and_do_not_cross_reconnect_or_stop(outcome):
    import subprocess

    program = (
        "from tests.test_ios_native_preview import _exercise_volume_keys; "
        f"_exercise_volume_keys({outcome!r})"
    )
    result = subprocess.run([sys.executable, "-c", program], capture_output=True,
                            text=True, timeout=12)
    assert result.returncode == 0, result.stderr


def _exercise_volume_keys(outcome):
    import queue
    from threading import Event
    from unittest.mock import Mock

    from PySide6.QtCore import Qt, QTimer
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication, QToolButton

    from gui.workers import ios_mirror_preview as preview

    app = QApplication([])
    commands = queue.Queue()
    source = Mock(readline=lambda _limit: commands.get(timeout=5))
    backend = Mock(frame_size=(414, 896), confirmed_binding="", poll=lambda: True)
    touch = Mock(backend_name="USB HID")
    holding, release = Event(), Event()
    touch.cancel.side_effect = release.set
    buttons, admitted, saturated, copy_enabled = [], [], [], []

    def send(name):
        buttons.append((touch.backend_name, name))
        if len(buttons) == 1:
            holding.set()
            assert release.wait(3)
            if outcome == "reconnect":
                touch.backend_name = "WDA"
                raise preview.TouchError("hid_unavailable")
            if outcome in {"button_error", "hide_error"}:
                raise preview.TouchError("touch_button_unavailable")

    touch.press_button.side_effect = send
    phase = "ready"
    timer = QTimer()

    def drive():
        nonlocal phase
        window = next((w for w in app.topLevelWidgets() if isinstance(w, preview._PreviewWindow)),
                      None)
        if window is None:
            return
        up = window.findChild(QToolButton, "iosPreviewButton_volumeup")
        down = window.findChild(QToolButton, "iosPreviewButton_volumedown")
        if phase == "ready" and down.isEnabled():
            admitted.append("volumedown")
            QTest.mouseClick(down, Qt.MouseButton.LeftButton)
            phase = "holding"
        elif phase == "holding" and holding.is_set():
            for button in (up, up, down, down) * 4:
                if button.isEnabled():
                    admitted.append("volumeup" if button is up else "volumedown")
                QTest.mouseClick(button, Qt.MouseButton.LeftButton)
            saturated.append(not up.isEnabled())
            copy_enabled.append(window.copy_button.isEnabled())
            phase = "draining"
            if outcome == "stop":
                commands.put("stop\n")
                timer.stop()
            elif outcome == "close":
                window.close()
                timer.stop()
            elif outcome in {"hide", "hide_error"}:
                window.hide()
                window.show()
                release.set()
            else:
                release.set()
        elif phase == "draining" and outcome == "success" and len(buttons) == len(admitted):
            commands.put("stop\n")
            timer.stop()
        elif (phase == "draining" and up.isEnabled()
              and (window.windowTitle().endswith("WDA") or window.hint.isVisible()
                   or (outcome == "hide" and window._buttons["home"].isEnabled()))):
            phase = "fresh"
            QTest.mouseClick(up, Qt.MouseButton.LeftButton)
        elif phase == "fresh" and len(buttons) >= 2:
            commands.put("stop\n")
            timer.stop()

    timer.timeout.connect(drive)
    timer.start(15)
    QTimer.singleShot(4000, lambda: commands.put("stop\n"))
    with pytest.MonkeyPatch.context() as patches:
        patches.setattr(preview, "create_backend", lambda: backend)
        patches.setattr(preview, "TouchSession", lambda _udid: touch)
        assert preview._preview(UDID, source, io.StringIO(), "") == 0
    assert 4 <= len(admitted) < 17 and saturated == [True]
    assert copy_enabled == [True]
    if outcome == "success":
        assert buttons == [("USB HID", name) for name in admitted]
    elif outcome == "reconnect":
        assert buttons == [("USB HID", "volumedown"), ("WDA", "volumeup")]
        assert touch.prepare.call_count == 2
    elif outcome in {"button_error", "hide", "hide_error"}:
        assert buttons == [("USB HID", "volumedown"), ("USB HID", "volumeup")]
        assert touch.prepare.call_count == 1
    else:
        assert buttons == [("USB HID", "volumedown")]


class FakeCore:
    def __init__(self, attach_status=0, *, audio_status=0, handle=42):
        self.calls = []
        self.attach_status = attach_status
        self.audio_status = audio_status
        self.handle = handle
        self.frame_available = False
        self.frame_size = (8, 8)

    def im_api_version(self):
        return 18

    def im_initialize(self):
        self.calls.append('init')
        return 0

    def im_shutdown(self):
        self.calls.append('shutdown')

    def im_session_create(self, udid, options, handle):
        self.calls.append(('create', udid))
        ctypes.cast(handle, ctypes.POINTER(ctypes.c_uint64))[0] = self.handle
        return 0

    def im_session_set_audio_playback_preferences(self, handle, buffer, sync, device_output):
        self.calls.append(("audio_route", handle, buffer, sync, device_output))
        if isinstance(self.audio_status, OSError):
            raise self.audio_status
        return self.audio_status

    def im_session_attach_preview(self, handle, hwnd):
        self.calls.append(('attach', handle, hwnd))
        return self.attach_status

    def im_session_stop(self, handle):
        self.calls.append(('stop', handle))
        return 0

    def im_session_detach_preview(self, handle, hwnd):
        self.calls.append(('detach', handle, hwnd))

    def im_session_destroy(self, handle):
        self.calls.append(('destroy', handle))

    def im_session_get_status(self, handle, status):
        return 0

    def im_session_copy_latest_video_frame(self, handle, info, buffer, size, width, height):
        if not self.frame_available:
            return -7
        frame = ctypes.cast(info, ctypes.POINTER(VideoFrameInfo)).contents
        frame.width, frame.height = self.frame_size
        ctypes.cast(size, ctypes.POINTER(ctypes.c_uint32))[0] = frame.width * frame.height * 4
        return -3


def test_windows_requires_a_decoded_frame_and_releases_only_its_session():
    core = FakeCore()
    backend = WindowsCapture(core)
    assert ctypes.sizeof(CaptureOptions) == 48
    backend.start(UDID, 77)
    assert not backend.poll()
    core.frame_available = True
    assert backend.poll()
    backend.close()
    backend.close()
    assert core.calls == ['init', ('create', UDID), ('audio_route', 42, 0, 0, 1),
                          ('attach', 42, 77), ('detach', 42, 77), ('stop', 42),
                          ('destroy', 42), 'shutdown']


@pytest.mark.parametrize("route_status", [0, -1, OSError("private-endpoint")])
def test_windows_audio_route_is_per_session_and_failure_preserves_video(route_status, caplog):
    first, second = FakeCore(handle=56), FakeCore(handle=73, audio_status=route_status)
    active = WindowsCapture(first)
    gate = TransitionGate()
    gate.available = True
    other = WindowsCapture(second, gate=gate)
    active.start(UDID, 88)
    other.start("12345678-1234567890abcdee", 99)
    second.frame_available = True
    try:
        assert other.poll()
        assert ("attach", 73, 99) in second.calls
        assert other.device_audio_route_requested is (route_status == 0)
        assert active.device_audio_route_requested
        assert bool(caplog.records) == bool(route_status)
        assert "private-endpoint" not in caplog.text
        other.close()
        assert not other.device_audio_route_requested
        assert second.calls.count(("audio_route", 73, 0, 0, 1)) == 1
        assert second.calls[-3:] == [("stop", 73), ("destroy", 73), "shutdown"]
        assert gate.events[-2:] == ["release", "close"]
        first.frame_available = True
        assert active.poll()
        assert first.calls == ["init", ("create", UDID), ("audio_route", 56, 0, 0, 1),
                               ("attach", 56, 88)]
    finally:
        other.close()
        active.close()


def test_windows_abi18_without_audio_export_loads_previews_and_copies_frames(monkeypatch, tmp_path):
    from unittest.mock import Mock

    from services.remote.ios_native import windows

    path = tmp_path / "iPhoneMirror.Core.dll"
    staged_exe = str(tmp_path / "host.exe")
    fake = FakeCore()
    dll = Mock(wraps=fake, spec=fake)
    del dll.im_session_set_audio_playback_preferences

    def module_path(_handle, buffer, _limit):
        buffer.value = staged_exe
        return len(staged_exe)

    def copy(_handle, info, buffer, size, *_):
        _windows_frame_reply(info, size, 1, 1)
        if buffer is None:
            return -3
        ctypes.memmove(buffer, b"bgra", 4)
        return 0

    dll.im_session_copy_latest_video_frame.side_effect = copy
    kernel = Mock()
    kernel.GetModuleFileNameW.side_effect = module_path
    monkeypatch.setattr(windows, "_kernel", lambda: kernel)
    monkeypatch.setattr(windows, "resolve_core_path", lambda: path)
    monkeypatch.setattr(windows, "require_switch_helper", lambda _exe, _dll: None)
    monkeypatch.setattr(windows.platform, "machine", lambda: "AMD64")
    monkeypatch.setattr(windows.os, "add_dll_directory", lambda _path: Mock(), raising=False)
    monkeypatch.setattr(windows.ct, "CDLL", lambda *_args, **_kwargs: dll)
    capture = WindowsCapture(windows.load_core())
    try:
        capture.start(UDID, 77)
        assert capture.poll()
        assert not capture.device_audio_route_requested
        assert capture.copy_frame().bgra == b"bgra"
    finally:
        capture.close()
    assert fake.calls[-3:] == [("stop", 42), ("destroy", 42), "shutdown"]


def test_windows_reports_the_current_decoded_dimensions_without_copying_pixels():
    core = FakeCore()
    backend = WindowsCapture(core)
    backend.start(UDID, 77)
    assert not backend.poll() and backend.frame_size == (0, 0)
    core.frame_available = True
    for dimensions in ((320, 640), (640, 320), (1024, 576)):
        core.frame_size = dimensions
        assert backend.poll()
        assert backend.frame_size == dimensions
    core.frame_available = False
    assert not backend.poll() and backend.frame_size == (0, 0)
    backend.close()
    assert backend.frame_size == (0, 0)


def _windows_frame_reply(info_ptr, size_ptr, width, height, *, fmt=1, stride=None, size=None):
    info = ctypes.cast(info_ptr, ctypes.POINTER(VideoFrameInfo)).contents
    info.api, info.width, info.height, info.format = 18, width, height, fmt
    info.stride = width * 4 if stride is None else stride
    ctypes.cast(size_ptr, ctypes.POINTER(ctypes.c_uint32))[0] = (
        info.stride * height if size is None else size
    )


def test_windows_clipboard_frame_uses_native_resolution_and_retries_growth_once():
    core = FakeCore()
    capture = WindowsCapture(core)
    capacities = []
    raw = bytes(range(12))

    def copy(handle, info, buffer, size, max_width, max_height):
        assert (handle, max_width, max_height) == (42, 0, 0)
        capacity = ctypes.cast(size, ctypes.POINTER(ctypes.c_uint32))[0]
        capacities.append(capacity)
        if buffer is None:
            _windows_frame_reply(info, size, 2, 1)
            return -3
        if capacity < len(raw):
            _windows_frame_reply(info, size, 1, 3)
            return -3
        _windows_frame_reply(info, size, 3, 1)
        ctypes.memmove(buffer, raw, len(raw))
        return 0

    core.im_session_copy_latest_video_frame = copy
    with pytest.raises(CaptureError, match="^frame_unavailable$"):
        capture.copy_frame()
    capture.start(UDID, 77)
    frame = capture.copy_frame()
    capture.close()
    assert capacities == [0, 8, 12]
    assert (frame.width, frame.height, frame.stride, frame.bgra) == (3, 1, 12, raw)
    with pytest.raises(CaptureError, match="^frame_unavailable$"):
        capture.copy_frame()


@pytest.mark.parametrize("w,h,options", [
    (0, 8, {}), (2, 1, {"fmt": 2}), (2, 1, {"stride": 4}),
    (2, 1, {"size": 7}), (2, 1, {"size": 1000000000}), (8192, 8192, {}),
])
def test_windows_clipboard_frame_rejects_invalid_metadata_before_allocation(w, h, options):
    core = FakeCore()
    capture = WindowsCapture(core)
    capture.start(UDID, 77)

    def copy(_handle, info, buffer, size, *_):
        assert buffer is None
        _windows_frame_reply(info, size, w, h, **options)
        return -3

    core.im_session_copy_latest_video_frame = copy
    try:
        with pytest.raises(CaptureError, match="^frame_unavailable$"):
            capture.copy_frame()
    finally:
        capture.close()


@pytest.mark.parametrize("outcomes", [
    [-7], [-3, -7], [-3, -3, -3], [-3, 0],
])
def test_windows_clipboard_frame_drops_failed_or_inconsistent_copy(outcomes):
    core = FakeCore()
    capture = WindowsCapture(core)
    capture.start(UDID, 77)
    calls = []

    def copy(_handle, info, _buffer, size, *_):
        result = outcomes[len(calls)]
        calls.append(result)
        _windows_frame_reply(info, size, 2, len(calls))
        return result

    core.im_session_copy_latest_video_frame = copy
    try:
        with pytest.raises(CaptureError, match="^frame_unavailable$"):
            capture.copy_frame()
        assert calls == outcomes
    finally:
        capture.close()


def test_windows_frame_copy_allows_poll_and_finishes_before_session_destruction():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    core = FakeCore()
    capture = WindowsCapture(core)
    capture.start(UDID, 77)
    reading, finish_read, closing = Event(), Event(), Event()

    def copy(handle, info, buffer, size, *_):
        assert handle == 42
        _windows_frame_reply(info, size, 1, 1)
        if buffer is None:
            return -3
        reading.set()
        assert finish_read.wait(2)
        ctypes.memmove(buffer, b"bgra", 4)
        return 0

    def close():
        closing.set()
        capture.close()

    core.im_session_copy_latest_video_frame = copy
    with ThreadPoolExecutor(max_workers=2) as executor:
        snapshot = executor.submit(capture.copy_frame)
        try:
            assert reading.wait(1)
            assert executor.submit(capture.poll).result(timeout=1)
            stopped = executor.submit(close)
            assert closing.wait(1)
            with pytest.raises(TimeoutError):
                stopped.result(timeout=.03)
            assert ("destroy", 42) not in core.calls
        finally:
            finish_read.set()
        assert snapshot.result(timeout=1).bgra == b"bgra"
        stopped.result(timeout=1)
        assert ("destroy", 42) in core.calls


def _mac_sample(width, height, colors=None):
    import CoreMedia
    import Quartz

    status, image = Quartz.CVPixelBufferCreate(
        None, width, height, Quartz.kCVPixelFormatType_32BGRA,
        {Quartz.kCVPixelBufferIOSurfacePropertiesKey: {}}, None,
    )
    assert status == 0
    if colors is not None:
        assert Quartz.CVPixelBufferLockBaseAddress(image, 0) == 0
        try:
            size = Quartz.CVPixelBufferGetDataSize(image)
            pixels = Quartz.CVPixelBufferGetBaseAddress(image).as_buffer(size)
            stride = Quartz.CVPixelBufferGetBytesPerRow(image)
            for y in range(height):
                half = 2 if y >= height // 2 else 0
                row = colors[half] * (width // 2) + colors[half + 1] * (width - width // 2)
                pixels[y * stride:y * stride + len(row)] = row
            del pixels
        finally:
            Quartz.CVPixelBufferUnlockBaseAddress(image, 0)
    status, fmt = CoreMedia.CMVideoFormatDescriptionCreateForImageBuffer(None, image, None)
    assert status == 0
    timing = CoreMedia.CMSampleTimingInfo(
        CoreMedia.CMTimeMake(1, 30), CoreMedia.CMTimeMake(999999999, 1), CoreMedia.kCMTimeInvalid,
    )
    status, sample = CoreMedia.CMSampleBufferCreateReadyWithImageBuffer(None, image, fmt,
                                                                        timing, None)
    assert status == 0
    return sample


@pytest.mark.skipif(sys.platform != 'darwin', reason='需要本机 CoreMedia')
def test_mac_frame_size_follows_display_dimensions_from_real_sample_buffers():
    from services.remote.ios_native.macos import MacCapture, _delegate_type

    capture = MacCapture()
    try:
        assert capture.frame_size == (0, 0)
        capture.delegate = _delegate_type().alloc().init()
        assert capture.frame_size == (0, 0)
        for width, height in ((84, 132), (132, 84), (160, 90)):
            sample = _mac_sample(width, height)
            capture.delegate.captureOutput_didOutputSampleBuffer_fromConnection_(None, sample, None)
            assert capture.frame_size == (width, height)
    finally:
        capture.close()
    assert capture.frame_size == (0, 0)


@pytest.mark.skipif(sys.platform != 'darwin', reason='需要本机 AVFoundation')
def test_mac_clipboard_snapshot_keeps_raw_dimensions_colors_and_orientation():
    from services.remote.ios_native import CaptureError
    from services.remote.ios_native.macos import MacCapture, _delegate_type

    capture = MacCapture()
    colors = (bytes.fromhex('0000ffff'), bytes.fromhex('00ff00ff'),
              bytes.fromhex('ff0000ff'), bytes.fromhex('00ffffff'))
    try:
        with pytest.raises(CaptureError, match="frame_unavailable"):
            capture.copy_frame()
        capture.delegate = _delegate_type().alloc().init()
        for width, height in ((84, 132), (132, 84)):
            sample = _mac_sample(width, height, colors)
            capture.delegate.captureOutput_didOutputSampleBuffer_fromConnection_(None, sample, None)
            frame = capture.copy_frame()
            assert (frame.width, frame.height) == (width, height)
            for (y, x), color in zip(((2, 2), (2, width-3), (height-3, 2),
                                      (height-3, width-3)), colors):
                offset = y * frame.stride + x * 4
                assert frame.bgra[offset:offset + 4] == color
    finally:
        capture.close()
    assert frame.bgra[:4] == colors[0]
    with pytest.raises(CaptureError, match="frame_unavailable"):
        capture.copy_frame()


@pytest.mark.skipif(sys.platform != 'darwin', reason='需要本机 AVFoundation')
def test_mac_display_layer_shows_current_pixels_even_with_paused_clock():
    import time

    import AppKit
    import AVFoundation
    import CoreMedia
    import dispatch
    import Foundation
    import objc
    import Quartz

    from services.remote.ios_native.macos import MacCapture, _delegate_type

    display = AVFoundation.AVSampleBufferDisplayLayer
    if not display.instancesRespondToSelector_(b'sampleBufferRenderer'):
        pytest.skip('macOS 14 起支持从采集串行队列直接提交视频帧')
    AppKit.NSApplication.sharedApplication()
    window = AppKit.NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
        ((20000, 20000), (160, 160)), AppKit.NSWindowStyleMaskBorderless,
        AppKit.NSBackingStoreBuffered, False,
    )
    capture = MacCapture()
    try:
        # 只渲染属于测试的屏外窗口，不激活桌面，也不枚举采集设备。
        window.orderBack_(None)
        capture.view = objc.pyobjc_id(window.contentView())
        capture.delegate = _delegate_type().alloc().init()
        capture._attach_preview()
        layer = capture.layer
        assert layer.videoGravity() == AVFoundation.AVLayerVideoGravityResizeAspect
        status, clock = CoreMedia.CMTimebaseCreateWithSourceClock(
            None, CoreMedia.CMClockGetHostTimeClock(), None,
        )
        assert status == 0 and CoreMedia.CMTimebaseSetRate(clock, 0) == 0
        layer.setControlTimebase_(clock)
        colors = (b'\x00\x00\xff\xff', b'\x00\xff\x00\xff',
                  b'\xff\x00\x00\xff', b'\x00\xff\xff\xff')
        capture.queue = dispatch.dispatch_queue_create(b'ADBLab.test.preview', None)
        submit = capture.delegate.captureOutput_didOutputSampleBuffer_fromConnection_
        for width, height, quadrants in ((84, 132, colors), (132, 84, tuple(reversed(colors)))):
            sample = _mac_sample(width, height, quadrants)
            dispatch.dispatch_sync(capture.queue, lambda frame=sample: submit(None, frame, None))
            attrs = CoreMedia.CMSampleBufferGetSampleAttachmentsArray(sample, False)
            assert attrs[0][CoreMedia.kCMSampleAttachmentKey_DisplayImmediately] is True
            # 只读取测试窗口的合成结果，同时检查即时显示、转屏及四角方向。
            Quartz.CATransaction.flush()
            deadline = time.monotonic() + 2
            observed = None
            expected = [tuple(int(v > 127) for v in pixel[2::-1]) for pixel in quadrants]
            while observed != expected and time.monotonic() < deadline:
                Foundation.NSRunLoop.currentRunLoop().runUntilDate_(
                    Foundation.NSDate.dateWithTimeIntervalSinceNow_(0.005),
                )
                image = Quartz.CGWindowListCreateImage(
                    Quartz.CGRectNull, Quartz.kCGWindowListOptionIncludingWindow,
                    window.windowNumber(), Quartz.kCGWindowImageBoundsIgnoreFraming,
                )
                if image is not None:
                    bitmap = AppKit.NSBitmapImageRep.alloc().initWithCGImage_(image)
                    observed = []
                    for x, y in ((0.3, 0.3), (0.7, 0.3), (0.3, 0.7), (0.7, 0.7)):
                        color = bitmap.colorAtX_y_(int(x * bitmap.pixelsWide()),
                                                  int(y * bitmap.pixelsHigh()))
                        rgb = color.getRed_green_blue_alpha_(None, None, None, None)[:3]
                        observed.append(tuple(round(channel) for channel in rgb))
            assert observed == expected
            assert capture.frame_size == (width, height)
    finally:
        capture.close()
        window.orderOut_(None)
    assert layer.superlayer() is None and capture.frame_size == (0, 0)


@pytest.mark.skipif(sys.platform != 'darwin', reason='需要本机 CoreMedia')
def test_mac_capture_discards_frames_while_renderer_is_busy():
    from unittest.mock import Mock

    from services.remote.ios_native.macos import _delegate_type

    delegate = _delegate_type().alloc().init()
    renderer = Mock()
    renderer.requiresFlushToResumeDecoding.return_value = False
    renderer.isReadyForMoreMediaData.return_value = False
    delegate.sample_renderer = renderer
    sample = _mac_sample(84, 132)
    delegate.captureOutput_didOutputSampleBuffer_fromConnection_(None, sample, None)
    renderer.enqueueSampleBuffer_.assert_not_called()
    assert delegate.frame_dimensions is None
    renderer.requiresFlushToResumeDecoding.return_value = True
    renderer.isReadyForMoreMediaData.return_value = True
    latest = _mac_sample(132, 84)
    delegate.captureOutput_didOutputSampleBuffer_fromConnection_(None, latest, None)
    renderer.flush.assert_called_once()
    renderer.enqueueSampleBuffer_.assert_called_once_with(latest)
    assert delegate.frame_dimensions == (132, 84)


@pytest.fixture
def mac_capture_before_first_frame():
    from unittest.mock import Mock

    from services.remote.ios_native.macos import MacCapture, _delegate_type

    capture = MacCapture()
    capture.device = Mock()
    capture.device.isConnected.return_value = True
    capture.session = Mock()
    capture.session.isRunning.return_value = True
    capture.output = Mock()
    connection = capture.output.connectionWithMediaType_.return_value
    connection.isEnabled.return_value = connection.isActive.return_value = True
    capture.layer = Mock()
    capture.layer.isReadyForDisplay.return_value = False
    capture.delegate = _delegate_type().alloc().init()
    capture.start_done.set()
    try:
        yield capture
    finally:
        capture.close()


@pytest.mark.skipif(sys.platform != 'darwin', reason='需要本机 AVFoundation')
def test_mac_first_device_frame_wait_requires_live_capture(mac_capture_before_first_frame):
    capture = mac_capture_before_first_frame
    assert capture.waiting_for_device_frame
    capture.start_done.clear()
    assert not capture.waiting_for_device_frame
    capture.start_done.set()
    capture.start_failed.set()
    assert not capture.waiting_for_device_frame
    capture.start_failed.clear()

    connection = capture.output.connectionWithMediaType_.return_value
    for healthy in (capture.device.isConnected, capture.session.isRunning,
                    connection.isEnabled, connection.isActive):
        healthy.return_value = False
        assert not capture.waiting_for_device_frame
        healthy.return_value = True
    capture.output.connectionWithMediaType_.return_value = None
    assert not capture.waiting_for_device_frame
    capture.output.connectionWithMediaType_.return_value = connection
    assert capture.waiting_for_device_frame
    capture.close()
    assert not capture.waiting_for_device_frame


@pytest.mark.skipif(sys.platform != 'darwin', reason='需要本机 AVFoundation')
def test_mac_first_sample_ends_device_wait_even_if_dropped(mac_capture_before_first_frame):
    from unittest.mock import Mock

    capture = mac_capture_before_first_frame
    renderer = Mock()
    renderer.status.return_value = capture.av.AVQueuedSampleBufferRenderingStatusUnknown
    renderer.requiresFlushToResumeDecoding.return_value = False
    renderer.isReadyForMoreMediaData.return_value = True
    capture.delegate.sample_renderer = renderer
    assert capture.waiting_for_device_frame
    renderer.status.return_value = capture.av.AVQueuedSampleBufferRenderingStatusFailed
    assert not capture.waiting_for_device_frame
    renderer.status.return_value = capture.av.AVQueuedSampleBufferRenderingStatusUnknown
    renderer.requiresFlushToResumeDecoding.return_value = True
    assert not capture.waiting_for_device_frame
    renderer.requiresFlushToResumeDecoding.return_value = False
    renderer.isReadyForMoreMediaData.return_value = False
    assert not capture.waiting_for_device_frame
    capture.delegate.captureOutput_didOutputSampleBuffer_fromConnection_(
        None, _mac_sample(84, 132), None,
    )
    renderer.isReadyForMoreMediaData.return_value = True
    renderer.enqueueSampleBuffer_.assert_not_called()
    assert capture.frame_size == (0, 0)
    assert not capture.waiting_for_device_frame


@pytest.mark.skipif(sys.platform != 'darwin', reason='需要本机 CoreMedia')
def test_mac_wait_ends_before_display_and_binding_confirmation(mac_capture_before_first_frame):
    from unittest.mock import Mock

    import CoreMedia

    capture = mac_capture_before_first_frame
    status, empty = CoreMedia.CMSampleBufferCreate(
        None, None, True, None, None, None, 0, 0, None, 0, None, None,
    )
    assert status == 0
    deliver = capture.delegate.captureOutput_didOutputSampleBuffer_fromConnection_
    deliver(None, empty, None)
    assert capture.waiting_for_device_frame

    renderer = Mock()
    renderer.status.return_value = capture.av.AVQueuedSampleBufferRenderingStatusUnknown
    renderer.requiresFlushToResumeDecoding.return_value = False
    renderer.isReadyForMoreMediaData.return_value = True
    capture.delegate.sample_renderer = renderer
    capture.pending_binding = 'test-alias'
    capture._usb_snapshot = Mock(return_value=None)
    deliver(None, _mac_sample(84, 132), None)
    assert not capture.waiting_for_device_frame
    assert not capture.poll()
    capture._usb_snapshot.assert_not_called()
    capture.layer.isReadyForDisplay.return_value = True
    assert not capture.poll()
    capture._usb_snapshot.assert_called_once()
    assert not capture.waiting_for_device_frame


def test_windows_releases_created_session_after_attach_failure():
    core = FakeCore(-7)
    capture = WindowsCapture(core)
    with pytest.raises(CaptureError):
        capture.start(UDID, 11)
    capture.close()
    assert core.calls[-3:] == [('stop', 42), ('destroy', 42), 'shutdown']


class ScreenSource(FakeDevice):
    def modelID(self):
        return 'iOS Device'

    def manufacturer(self):
        return 'Apple Inc.'


def test_opaque_macos_identity_requires_exact_cached_binding_or_solo_wired_phone():
    from services.remote.ios_native.macos import match_screen_source

    uid_a = '00001111-1111-1111-1111-111111111111'
    uid_b = '00002222-2222-2222-2222-222222222222'
    first, second = ScreenSource(uid_a), ScreenSource(uid_b)
    assert match_screen_source(UDID, [first], '', {normalize_udid(UDID)}) == (first, uid_a)
    assert match_screen_source(UDID, [first, second], uid_b, set()) == (second, uid_b)
    assert match_screen_source(UDID, [first, second], '', {normalize_udid(UDID)}) == (None, '')
    assert match_screen_source(UDID, [first], '', {normalize_udid(UDID), 'other'}) == (None, '')
    assert match_screen_source(UDID, [first], '', {'other'}) == (None, '')


def test_windows_requires_vendor_switch_helper_at_host_executable(tmp_path):
    from services.remote.ios_native.windows import require_switch_helper

    host = tmp_path / 'worker' / 'ADBLab.exe'
    core = tmp_path / 'vendor' / 'iPhoneMirror.Core.dll'
    core.parent.mkdir()
    host.parent.mkdir()
    companion = 'iPhoneMirror.UsbConfigurationSwitch.exe'
    (core.parent / companion).write_bytes(b'published-helper')
    with pytest.raises(CaptureError, match='switch_helper_missing'):
        require_switch_helper(host, core)
    (host.parent / companion).write_bytes(b'different-version')
    with pytest.raises(CaptureError, match='backend_incompatible'):
        require_switch_helper(host, core)
    (host.parent / companion).write_bytes(b'published-helper')
    require_switch_helper(host, core)


class TransitionGate:
    def __init__(self):
        self.events = []
        self.available = False

    def acquire(self, timeout_ms):
        self.events.append(('acquire', timeout_ms))
        return self.available

    def release(self):
        self.events.append('release')

    def close(self):
        self.events.append('close')


def test_windows_defers_start_until_transition_gate_then_allows_concurrent_previews():
    gate = TransitionGate()
    core = FakeCore()
    preview = WindowsCapture(core, gate=gate)
    preview.start(UDID, 77)
    assert not preview.poll()
    assert not core.calls
    gate.available = True
    assert not preview.poll()
    assert ('attach', 42, 77) in core.calls
    assert 'release' not in gate.events
    core.frame_available = True
    assert preview.poll()
    assert gate.events[-1] == 'release'
    preview.close()
    assert gate.events[-3:] == [('acquire', 50000), 'release', 'close']


def test_cmio_device_list_subscription_is_kept_until_stop():
    from types import SimpleNamespace

    from services.remote.ios_native.macos import WiredSourceDiscovery

    events = []

    class Action:
        def __init__(self, name):
            self.name = name

        def __call__(self, system, addr, *args):
            events.append((self.name, addr[0], args))
            return 0

    lib = SimpleNamespace(**{key: Action(key) for key in [
        'CMIOObjectSetPropertyData', 'CMIOObjectAddPropertyListener',
        'CMIOObjectRemovePropertyListener', 'CMIOObjectGetPropertyDataSize',
        'CMIOObjectGetPropertyData',
    ]})
    constants = SimpleNamespace(kCMIOObjectSystemObject=1, kCMIOObjectPropertyScopeGlobal=2,
                                kCMIOObjectPropertyElementMain=0, kCMIOHardwarePropertyDevices=3,
                                kCMIOHardwarePropertyAllowScreenCaptureDevices=4,
                                kCMIOHardwarePropertyAllowWirelessScreenCaptureDevices=5)
    monitor = WiredSourceDiscovery(constants, lib)
    monitor.start()
    monitor.refresh()
    monitor.close()
    monitor.close()
    api_names = [entry[0] for entry in events]
    assert api_names.count('CMIOObjectAddPropertyListener') == 1
    assert api_names.count('CMIOObjectRemovePropertyListener') == 1
    assert 'CMIOObjectGetPropertyDataSize' in api_names
    registered = next(args for name, _, args in events if name.endswith('AddPropertyListener'))
    removed = next(args for name, _, args in events if name.endswith('RemovePropertyListener'))
    assert registered == removed
