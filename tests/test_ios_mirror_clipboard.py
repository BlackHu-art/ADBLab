"""通过独立、离屏的预览和剪贴板验证截图，避免改动宿主用户的剪贴板。"""

import io
import os
import queue
import subprocess
import sys
from threading import Event, get_ident
from unittest.mock import Mock, patch

from services.remote.ios_native import CaptureError, VideoFrame


def test_preview_copies_full_frame_when_touch_is_unavailable():
    _run_isolated("_exercise")


def test_closing_preview_during_copy_preserves_clipboard_and_waits_for_frame():
    _run_isolated("_close_while_copying")


def _run_isolated(scenario):
    command = f"from tests.test_ios_mirror_clipboard import {scenario} as run; run()"
    result = subprocess.run(
        [sys.executable, "-c", command],
        env={**os.environ, "QT_QPA_PLATFORM": "offscreen"}, capture_output=True, text=True,
        timeout=12,
    )
    assert result.returncode == 0, result.stderr


def _close_while_copying():
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication

    from gui.workers import ios_mirror_preview as preview

    app = QApplication([])
    clipboard = app.clipboard()
    clipboard.setText("preserve")
    commands = queue.Queue()
    started, permit, finished = Event(), Event(), Event()
    backend = Mock(frame_size=(1, 1), confirmed_binding="", poll=lambda: True)
    touch = Mock(backend_name="WDA")

    def snapshot():
        started.set()
        assert permit.wait(3)
        finished.set()
        return VideoFrame(1, 1, 4, bytes.fromhex("0000ffff"))

    def close_backend():
        assert finished.is_set()

    backend.copy_frame.side_effect = snapshot
    backend.close.side_effect = close_backend
    timer = QTimer()

    def drive():
        window = next((w for w in app.topLevelWidgets() if isinstance(w, preview._PreviewWindow)),
                      None)
        if window and window.copy_button.isEnabled():
            window.copy_button.click()
        if window and started.is_set():
            timer.stop()
            window.close()
            permit.set()
            commands.put("stop\n")

    with patch.object(preview, "create_backend", return_value=backend), \
         patch.object(preview, "TouchSession", return_value=touch):
        timer.timeout.connect(drive)
        timer.start(20)
        QTimer.singleShot(4500, lambda: commands.put("stop\n"))
        assert preview._preview("a" * 40, Mock(readline=lambda _: commands.get(timeout=6)),
                                io.StringIO(), "") == 0
        app.processEvents()
    backend.copy_frame.assert_called_once()
    backend.close.assert_called_once()
    assert clipboard.text() == "preserve"


def _exercise():
    from PySide6.QtCore import Qt, QTimer
    from PySide6.QtGui import QKeySequence
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication

    from gui.workers import ios_mirror_preview as preview

    app = QApplication([])
    clipboard = app.clipboard()
    commands = queue.Queue()
    backend = Mock(frame_size=(2, 1), confirmed_binding="", poll=lambda: True)
    red_blue = bytes.fromhex("0000ffff ff0000ff 00000000")
    permit_copy = Event()
    gui_thread = get_ident()

    def snapshot():
        assert get_ident() != gui_thread
        assert permit_copy.wait(2)
        return VideoFrame(2, 1, 12, red_blue)

    backend.copy_frame.side_effect = snapshot
    touch = Mock(backend_name="")
    touch.prepare.side_effect = preview.TouchError("touch_unavailable")
    clipboard.setText("before")
    stages = []
    timer = QTimer()

    def drive():
        window = next((w for w in app.topLevelWidgets() if isinstance(w, preview._PreviewWindow)),
                      None)
        if not window or not window.copy_button.isEnabled():
            return
        if not stages:
            assert not window._buttons["home"].isEnabled()
            QTest.mouseClick(window.copy_button, Qt.MouseButton.LeftButton)
            QTest.mouseClick(window.copy_button, Qt.MouseButton.LeftButton)
            assert clipboard.text() == "before" and not window.copy_button.isEnabled()
            permit_copy.set()
            stages.append("requested")
        elif stages[-1] == "requested" and clipboard.mimeData().hasImage():
            image = clipboard.image()
            assert (image.width(), image.height()) == (2, 1)
            assert [image.pixelColor(x, 0).name() for x in (0, 1)] == ["#ff0000", "#0000ff"]
            assert backend.copy_frame.call_count == 1
            clipboard.setText("keep")
            backend.copy_frame.side_effect = CaptureError("frame_unavailable")
            window.controls.activateWindow()
            window.copy_button.setFocus(Qt.FocusReason.TabFocusReason)
            QTest.keySequence(window.copy_button, QKeySequence(QKeySequence.StandardKey.Copy))
            stages.append("shortcut")
        elif stages[-1] == "shortcut" and backend.copy_frame.call_count == 2:
            assert clipboard.text() == "keep"
            stages.append("finished")
            commands.put("stop\n")
            timer.stop()

    with patch.object(preview, "create_backend", return_value=backend), \
         patch.object(preview, "TouchSession", return_value=touch):
        source = Mock(readline=lambda _limit: commands.get(timeout=6))
        timer.timeout.connect(drive)
        timer.start(20)
        QTimer.singleShot(4500, lambda: commands.put("stop\n"))
        assert preview._preview("a" * 40, source, io.StringIO(), "") == 0
    assert stages == ["requested", "shortcut", "finished"]
    backend.close.assert_called_once()
