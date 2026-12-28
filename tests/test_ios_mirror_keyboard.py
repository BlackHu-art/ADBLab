"""通过 Qt 焦点、快捷键和输入法事件验证每个预览自己的键盘输入。"""

import io
import os
import queue
import subprocess
import sys
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from PySide6.QtCore import QEvent, QMimeData, QPoint, Qt, QTimer, QUrl
from PySide6.QtGui import QImage, QInputMethodEvent, QKeyEvent, QKeySequence, QShortcut
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QApplication, QLineEdit

from gui.workers.ios_mirror_preview import _PreviewWindow
from tests.ui_geometry_helpers import wait_until


@pytest.fixture
def preview(qt_application):
    window = _PreviewWindow(SimpleNamespace(frame_size=(414, 896)))
    window.show()
    window.fit_frame((414, 896))
    window.activateWindow()
    qt_application.processEvents()
    messages = []
    window.surface.keyboard_input.connect(lambda kind, value: messages.append((kind, value)))
    try:
        yield window, window.surface, messages
    finally:
        window.close()


def _focus_video(surface):
    QTest.mouseClick(surface, Qt.MouseButton.LeftButton)
    assert surface.hasFocus()


def _ime(surface, preedit="", commit=""):
    event = QInputMethodEvent(preedit, [])
    event.setCommitString(commit)
    QApplication.sendEvent(surface, event)


def test_video_keys_follow_focus_and_leave_local_shortcuts_available(preview, qt_application):
    window, surface, received = preview
    _focus_video(surface)
    QTest.keyClicks(surface, "before")
    assert received == []
    surface.set_keyboard_enabled(True)
    QTest.keyClicks(surface, "aB ")
    for key in (Qt.Key.Key_Backspace, Qt.Key.Key_Return, Qt.Key.Key_Left, Qt.Key.Key_Right,
                Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_Delete, Qt.Key.Key_Escape):
        QTest.keyClick(surface, key)
    assert received == [("text", char) for char in "aB "] + [
        ("key", name) for name in ("backspace", "return", "left", "right",
                                   "up", "down", "delete", "escape")
    ]
    received.clear()
    copied = QShortcut(QKeySequence.StandardKey.Copy, window)
    copied.setContext(Qt.ShortcutContext.ApplicationShortcut)
    captures = QSignalSpy(copied.activated)
    QTest.keySequence(surface, QKeySequence(QKeySequence.StandardKey.Copy))
    QTest.keyClick(surface, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier)
    QTest.keyClick(surface, Qt.Key.Key_Z, Qt.KeyboardModifier.MetaModifier)
    QTest.keyClick(surface, Qt.Key.Key_X, Qt.KeyboardModifier.AltModifier)
    assert captures.count() == 1 and received == []
    window.set_touch_enabled(True)
    QTest.keyClick(surface, Qt.Key.Key_Tab)
    wait_until(qt_application, lambda: window._buttons["home"].hasFocus())
    QTest.keyClicks(window._buttons["home"], "host")
    assert received == []


def test_ime_sends_only_committed_text_and_discards_unfocused_events(preview, qt_application):
    window, surface, received = preview
    surface.set_keyboard_enabled(True)
    _focus_video(surface)
    assert surface.testAttribute(Qt.WidgetAttribute.WA_InputMethodEnabled)
    _ime(surface, "ni")
    _ime(surface, "nihao")
    QTest.keyClick(surface, Qt.Key.Key_Return)
    assert received == []
    _ime(surface, "shi", "你好")
    _ime(surface, commit="世界🙂")
    _ime(surface, "quxiao")
    _ime(surface)
    QTest.keyClicks(surface, "!")
    assert received == [("text", "你好"), ("text", "世界🙂"), ("text", "!")]
    received.clear()
    lost = QSignalSpy(surface.keyboard_focus_lost)
    elsewhere = QLineEdit()
    try:
        elsewhere.show()
        elsewhere.activateWindow()
        elsewhere.setFocus()
        wait_until(qt_application, elsewhere.hasFocus)
        _ime(surface, commit="不应发送")
        QTest.keyClicks(surface, "stale")
        assert lost.count() >= 1 and received == []
        window.activateWindow()
        qt_application.processEvents()
        _focus_video(surface)
        _ime(surface, "wei")
        surface.set_keyboard_enabled(False)
        _ime(surface, commit="未")
        QTest.keyClick(surface, Qt.Key.Key_Backspace)
        assert not surface.testAttribute(Qt.WidgetAttribute.WA_InputMethodEnabled)
        assert received == []
    finally:
        elsewhere.close()


def test_paste_reads_plain_text_only_when_focused(preview, qt_application, monkeypatch):
    window, surface, received = preview
    mime = QMimeData()
    mime.setText("测试\r\nHello🙂")
    clipboard = Mock()
    clipboard.mimeData.return_value = mime
    get_clipboard = Mock(return_value=clipboard)
    monkeypatch.setattr(QApplication, "clipboard", get_clipboard)
    paste = QKeySequence(QKeySequence.StandardKey.Paste)
    _focus_video(surface)
    QTest.keySequence(surface, paste)
    get_clipboard.assert_not_called()
    surface.set_keyboard_enabled(True)
    for _ in range(2):
        QTest.keySequence(surface, paste)
    assert received == [("text", "测试\nHello🙂")] * 2
    received.clear()
    for text in ("", "x" * 1025, "a\x01b"):
        mime.setText(text)
        QTest.keySequence(surface, paste)
    for kind in ("image", "url"):
        mime.clear()
        if kind == "image":
            mime.setImageData(QImage(1, 1, QImage.Format.Format_RGB32))
        else:
            mime.setUrls([QUrl("https://example.test")])
        QTest.keySequence(surface, paste)
    assert received == []
    get_clipboard.reset_mock()
    window.set_touch_enabled(True)
    QTest.keyClick(surface, Qt.Key.Key_Tab)
    wait_until(qt_application, lambda: window._buttons["home"].hasFocus())
    QTest.keySequence(surface, paste)
    get_clipboard.assert_not_called()


def test_repeated_paste_key_does_not_resend_clipboard(preview, monkeypatch):
    _window, surface, received = preview
    surface.set_keyboard_enabled(True)
    _focus_video(surface)
    get_clipboard = Mock()
    monkeypatch.setattr(QApplication, "clipboard", get_clipboard)
    paste = QKeySequence(QKeySequence.StandardKey.Paste)[0]
    event = QKeyEvent(QEvent.Type.KeyPress, paste.key(), paste.keyboardModifiers(), "", True, 2)
    QApplication.sendEvent(surface, event)
    assert received == []
    get_clipboard.assert_not_called()


def test_pointer_leave_and_resize_keep_keyboard_input(preview, qt_application):
    _window, surface, received = preview
    surface.set_keyboard_enabled(True)
    _focus_video(surface)
    lost = QSignalSpy(surface.keyboard_focus_lost)
    QApplication.sendEvent(surface, QEvent(QEvent.Type.Leave))
    surface.resize(surface.width() + 1, surface.height())
    qt_application.processEvents()
    QTest.keyClicks(surface, "ok")
    assert lost.count() == 0 and received == [("text", "o"), ("text", "k")]
    surface.set_keyboard_enabled(False)
    assert lost.count() == 1


@pytest.mark.parametrize("scenario", ["focus_loss", "cold_start", "minimize"])
def test_preview_serializes_pointer_and_keyboard_and_recovers(scenario):
    command = ("from tests.test_ios_mirror_keyboard import _exercise_preview_keyboard; "
               f"_exercise_preview_keyboard({scenario!r})")
    result = subprocess.run(
        [sys.executable, "-c", command], capture_output=True, text=True, timeout=20,
        env={**os.environ, "QT_QPA_PLATFORM": "offscreen", "ADBLAB_PREVIEW_LANGUAGE": "zh_CN"},
    )
    assert result.returncode == 0, result.stderr


def _exercise_preview_keyboard(scenario):
    from gui.workers import ios_mirror_preview as preview

    app = QApplication([])
    backend = Mock(frame_size=(414, 896), confirmed_binding="", poll=lambda: True)
    touch = Mock(backend_name="WDA")
    commands = queue.Queue()
    source = Mock(readline=lambda _limit: commands.get(timeout=15))
    release_tap, release_keyboard, release_typing = Event(), Event(), Event()
    calls, delivered, errors = [], [], []

    def pointer(phase, *_args):
        calls.append(phase)
        if phase == "up":
            assert release_tap.wait(4)

    def keyboard(kind, value, cancelled):
        calls.append((kind, value))
        if value == "typing":
            assert release_typing.wait(4)
        if value == "hold":
            assert release_keyboard.wait(4)
            if cancelled():
                raise preview.TouchError("keyboard_cancelled")
            if scenario == "cold_start":
                raise preview.TouchError("keyboard_refocus")
        if value == "unavailable":
            raise preview.TouchError("keyboard_unavailable")
        if value == "expired":
            raise preview.TouchError("touch_profile_expired")
        delivered.append((kind, value))

    touch.pointer.side_effect = pointer
    touch.keyboard.side_effect = keyboard

    def drive():
        try:
            window = next(w for w in app.topLevelWidgets() if isinstance(w, _PreviewWindow))
            surface = window.surface
            finished = []
            surface.input_finished.connect(
                lambda: finished.append(True), Qt.ConnectionType.QueuedConnection,
            )
            wait_until(app, lambda: window._buttons["home"].isEnabled())
            window.activateWindow()
            wait_until(app, lambda: app.activeWindow() is window)
            _focus_video(surface)
            _ime(surface, commit="ab")
            QTest.keyClick(surface, Qt.Key.Key_Backspace)
            QTest.keyClicks(surface, "c")
            wait_until(app, lambda: "up" in calls)
            assert calls == ["down", "up"]
            release_tap.set()
            ordered = [("text", "ab"), ("key", "backspace"), ("text", "c")]
            wait_until(app, lambda: len(delivered) == 3)
            assert calls == ["down", "up", *ordered]

            if scenario == "focus_loss":
                _ime(surface, commit="typing")
                wait_until(app, lambda: calls[-1] == ("text", "typing"))
                QTest.mouseClick(surface, Qt.MouseButton.LeftButton,
                                 pos=QPoint(surface.width() // 2, surface.height() // 3))
                _ime(surface, commit="other-field")
                release_typing.set()
                wait_until(app, lambda: ("text", "other-field") in delivered)
                assert calls[-4:] == [("text", "typing"), "down", "up", ("text", "other-field")]
                ordered.extend([("text", "typing"), ("text", "other-field")])
            before_hold = list(calls)
            _ime(surface, commit="hold")
            wait_until(app, lambda: calls[-1] == ("text", "hold"))
            _ime(surface, commit="queued")
            QTest.keyClick(surface, Qt.Key.Key_Backspace)
            if scenario in {"focus_loss", "minimize"}:
                if scenario == "minimize":
                    _ime(surface, preedit="wei")
                    window.showMinimized()
                    wait_until(app, window.isMinimized)
                    # 最小化后，系统仍可能把已在途的输入法提交和按键送到原控件。
                    received = QSignalSpy(surface.keyboard_input)
                    _ime(surface, commit="旧输入")
                    QTest.keyClicks(surface, "x")
                    _ime(surface, preedit="stale")
                    assert received.count() == 0
                else:
                    QTest.keyClick(surface, Qt.Key.Key_Tab)
                    wait_until(app, lambda: window._buttons["home"].hasFocus())
                count = len(finished)
                release_keyboard.set()
                wait_until(app, lambda: len(finished) > count)
                if scenario == "minimize":
                    # 处理窗口隐藏前已排入 Qt 的信号，也不能把它转成下一次点击的前置输入。
                    surface.keyboard_input.emit("text", "late")
                    window.showNormal()
                    home = window._buttons["home"]
                    QTest.mouseClick(home, Qt.MouseButton.LeftButton)
                    wait_until(app, lambda: touch.press_button.call_count == 1 and home.isEnabled())
                    assert calls == [*before_hold, ("text", "hold")]
                window.activateWindow()
                wait_until(app, lambda: app.activeWindow() is window)
            else:
                video_geometry = surface.geometry()
                wait_until(app, lambda: "正在处理键盘输入" in window.windowTitle())
                assert surface.geometry() == video_geometry and window.hint.isHidden()
                release_keyboard.set()
                wait_until(app, lambda: window.hint.isVisible()
                           and "重新点选" in window.hint.text())
                assert window.windowTitle().endswith("WDA")
                _ime(surface, commit="before-retap")
            _focus_video(surface)
            if scenario == "minimize":
                # 新按键能直接输入，不能受最小化期间的预编辑状态影响。
                QTest.keyClicks(surface, "fresh")
            else:
                _ime(surface, commit="fresh")
            wait_until(app, lambda: ("text", "fresh") in delivered)
            assert delivered == [*ordered, ("text", "fresh")]
            assert calls == [*before_hold, ("text", "hold"), "down", "up", ("text", "fresh")]
            if scenario == "cold_start":
                _ime(surface, commit="expired")
                wait_until(app, lambda: window.hint.isVisible() and "已过期" in window.hint.text())
                assert window._buttons["home"].isEnabled()
                _ime(surface, commit="unavailable")
                wait_until(app, lambda: "专用 WDA" in window.hint.text())
                assert window._buttons["home"].isEnabled()
                _focus_video(surface)
                wait_until(app, lambda: calls[-2:] == ["down", "up"])
                touch.prepare.assert_called_once()
        except Exception as exc:
            errors.append(exc)
        finally:
            release_tap.set()
            release_typing.set()
            release_keyboard.set()
            commands.put("stop\n")

    with patch.object(preview, "create_backend", return_value=backend), \
         patch.object(preview, "TouchSession", return_value=touch):
        QTimer.singleShot(0, drive)
        assert preview._preview("a" * 40, source, io.StringIO(), "") == 0
    if errors:
        raise errors[0]
    assert delivered[-1] == ("text", "fresh")
    backend.close.assert_called_once()
def test_backspace_batches_end_at_the_next_key_or_pointer():
    from gui.workers.ios_mirror_input import _PointerQueue

    queue = _PointerQueue()
    for _ in range(6):
        queue.add_keyboard("key", "backspace")
    queue.add_keyboard("text", "a")
    queue.add_keyboard("key", "backspace")
    queue.add("down", .5, .5, 1, 1)
    queue.add("up", .5, .5, 1, 2)
    queue.add_keyboard("key", "backspace")
    queue.add_keyboard("key", "left")
    assert queue.take() == ("key", "backspace")
    assert queue.take(batch_backspaces=True) == ("backspaces", "\b" * 5)
    assert queue.take(batch_backspaces=True) == ("text", "a")
    assert queue.take(batch_backspaces=True) == ("key", "backspace")
    assert queue.take()[0] == "down"
    assert queue.take()[0] == "up"
    assert queue.take(batch_backspaces=True) == ("key", "backspace")
    assert queue.take() == ("key", "left")
