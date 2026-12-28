"""启动画面始终保持选中的静态图标，覆盖首绘、关闭和缩放。"""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from PySide6.QtCore import (
    QCoreApplication,
    QElapsedTimer,
    QEvent,
    QEventLoop,
    QPoint,
    QSize,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import QCursor, QGuiApplication, QIcon, QImage, QPainter, QPixmap
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QWidget

from utils.app_icon import ICON_PRESETS
from utils.resource_path import resource_path


def _original_frame(dpr=1.0, source=None):
    from gui.widgets.startup_splash import (
        SPLASH_ICON_SIZE,
        SPLASH_MARGIN,
        SPLASH_SIZE,
    )

    frame = QImage(
        round(SPLASH_SIZE * dpr), round(SPLASH_SIZE * dpr),
        QImage.Format.Format_ARGB32_Premultiplied,
    )
    frame.setDevicePixelRatio(dpr)
    frame.fill(Qt.GlobalColor.transparent)
    if source is None:
        source = QImage(resource_path("resources/app-icon.png"))
    source = source.scaled(
        round(SPLASH_ICON_SIZE * dpr), round(SPLASH_ICON_SIZE * dpr),
        Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation,
    )
    source.setDevicePixelRatio(dpr)
    painter = QPainter(frame)
    painter.drawImage(QPoint(SPLASH_MARGIN, SPLASH_MARGIN), source)
    painter.end()
    return frame


def _wait_until(predicate, timeout=1500):
    deadline = QElapsedTimer()
    deadline.start()
    while not predicate() and deadline.elapsed() < timeout:
        QTest.qWait(10)
    assert predicate()


@pytest.fixture
def splash(qt_application):
    from gui.widgets.startup_splash import StartupSplash

    widget = StartupSplash()
    widget.show()
    qt_application.processEvents()
    yield widget
    widget.finish()
    widget.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


@pytest.mark.parametrize("preset", ICON_PRESETS, ids=lambda p: p.name)
def test_splash_preserves_selected_art_and_alpha_at_every_stage(qt_application, preset):
    from gui.widgets.startup_splash import StartupSplash

    widget = StartupSplash(accent=preset.accent.lower())
    widget.show()
    try:
        expected = _original_frame(widget.devicePixelRatioF(), QImage(resource_path(preset.image)))
        assert widget.grab().toImage() == expected
        for progress in (0, 50, 100):
            widget.set_progress(progress)
            assert widget.grab().toImage() == expected
        assert widget.grab().toImage().pixelColor(0, 0).alpha() == 0
    finally:
        widget.finish()
        widget.deleteLater()


def test_transparent_startup_window_preserves_platform_flags(splash):
    from gui.widgets.startup_splash import SPLASH_SIZE

    assert splash.size() == QSize(SPLASH_SIZE, SPLASH_SIZE)
    assert splash.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
    assert not splash.testAttribute(Qt.WidgetAttribute.WA_QuitOnClose)
    assert splash.windowFlags() & Qt.WindowType.FramelessWindowHint
    assert not splash.windowFlags() & Qt.WindowType.WindowStaysOnTopHint


@pytest.mark.parametrize("animate", [True, False])
def test_stage_notifications_do_not_schedule_paint_or_start_animation(splash, animate):
    snapshot = splash.grab().toImage()
    for value, expected in ((40, 40), (30, 40), (float("nan"), 40), (200, 100)):
        splash.set_progress(value, animate=animate)
        assert splash._progress == expected
        assert not splash.findChildren(QTimer)
        QTest.qWait(35)
        assert splash.grab().toImage() == snapshot


def test_waiting_for_next_stage_does_not_repaint(qt_application):
    from gui.widgets.startup_splash import StartupSplash

    class PaintProbe(StartupSplash):
        paints = 0

        def paintEvent(self, event):
            self.paints += 1
            super().paintEvent(event)

    widget = PaintProbe()
    try:
        widget.show()
        _wait_until(lambda: widget.paints > 0)
        QTest.qWait(80)
        initial = widget.paints
        for stage in (0, 10, 60, 90, 100):
            widget.set_progress(stage)
            QTest.qWait(40)
        assert widget.paints == initial
    finally:
        widget.finish()
        widget.deleteLater()


def test_blocking_startup_stages_keep_static_frame_and_hand_off(qt_application):
    from gui.startup import StartupController
    from gui.widgets.startup_splash import StartupSplash

    progress_values = []

    class ObservedSplash(StartupSplash):
        def set_progress(self, value, *, animate=False):
            super().set_progress(value, animate=animate)
            progress_values.append(self._progress)

    class Window(QWidget):
        startup_aborted = Signal()

        def abort_startup(self):
            self.hide()
            self.startup_aborted.emit()

    widget = ObservedSplash()
    window = Window()
    startup = StartupController(widget)
    loop = QEventLoop()
    ready = []
    startup.ready.connect(lambda _window: (ready.append(True), loop.quit()))
    watchdog = QTimer()
    watchdog.setSingleShot(True)
    watchdog.timeout.connect(loop.quit)

    def stages():
        startup.set_window(window)
        for index in range(11):
            # 模拟主窗分段构造占用 GUI 线程。
            time.sleep(.08)
            yield f"stage-{index}", (index + 1) * 8

    startup.start(stages())
    watchdog.start(3000)
    loop.exec()
    watchdog.stop()
    assert ready == [True]
    assert progress_values == [*range(8, 89, 8), 100]
    assert not widget.isVisible()
    window.close()
    startup.deleteLater()


def test_paint_timeout_hands_off_without_waiting_for_paint(qt_application):
    from gui.startup import StartupController
    from gui.widgets.startup_splash import StartupSplash

    class Window(QWidget):
        startup_aborted = Signal()

        def abort_startup(self):
            self.hide()
            self.startup_aborted.emit()

    splash = StartupSplash()
    splash.show()
    window = Window()
    window.resize(240, 160)
    window.show()
    qt_application.processEvents()
    startup = StartupController(splash)
    ready = []
    try:
        startup.set_window(window)
        startup.ready.connect(lambda value: ready.append(value))
        startup._waiting_for_paint = True
        startup._on_paint_timeout()

        assert ready == []
        QTest.qWait(120)
        assert ready == [window]
        assert not splash.isVisible()
    finally:
        startup.deleteLater()
        window.close()
        splash.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_handoff_finishes_after_paint_on_next_event_loop_turn(qt_application):
    from gui.startup import StartupController
    from gui.widgets.startup_splash import StartupSplash

    class Window(QWidget):
        startup_aborted = Signal()

        def abort_startup(self):
            self.hide()
            self.startup_aborted.emit()

    splash = StartupSplash()
    splash.show()
    window = Window()
    window.resize(240, 160)
    window.show()
    qt_application.processEvents()
    startup = StartupController(splash)
    ready = []
    try:
        startup.set_window(window)
        startup.ready.connect(lambda value: ready.append(value))
        startup._handoff()

        assert splash.isVisible()
        assert ready == []
        QTest.qWait(120)
        assert not splash.isVisible()
        assert ready == [window]
    finally:
        startup.deleteLater()
        window.close()
        splash.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


@pytest.mark.parametrize("termination", ["finish", "close"])
def test_completion_and_user_close_do_not_start_animation_or_duplicate_signals(splash, termination):
    cancelled = []
    splash.cancelled.connect(lambda: cancelled.append(True))
    splash.set_progress(90)
    getattr(splash, termination)()
    assert not splash.isVisible()
    assert not any(timer.isActive() for timer in splash.findChildren(QTimer))
    assert cancelled == ([] if termination == "finish" else [True])
    splash.finish()
    splash.finish()
    splash.close()
    splash.set_progress(100)
    assert not any(timer.isActive() for timer in splash.findChildren(QTimer))
    assert cancelled == ([] if termination == "finish" else [True])


def test_first_painted_is_queued_once_and_hidden_render_does_not_start(qt_application):
    from gui.widgets.startup_splash import StartupSplash

    class ObservedSplash(StartupSplash):
        painting = False

        def paintEvent(self, event):
            self.painting = True
            super().paintEvent(event)
            self.painting = False

    widget = ObservedSplash()
    painted = []
    widget.first_painted.connect(lambda: painted.append(widget.painting))
    target = QPixmap(widget.size())
    widget.render(target)
    qt_application.processEvents()
    assert not painted
    widget.show()
    _wait_until(lambda: bool(painted))
    assert painted == [False]
    position = widget.pos()
    for progress in (20, 60, 100):
        widget.set_progress(progress, animate=False)
        widget.repaint()
        qt_application.processEvents()
    assert painted == [False]
    assert widget.pos() == position
    widget.finish()


def test_finish_before_first_paint_delivery_cancels_start_signal(qt_application):
    from gui.widgets.startup_splash import StartupSplash

    # Cocoa 在 show 返回前就可能派发排队信号，必须在排队和投递之间触发关闭。
    class CancelBeforeDelivery(StartupSplash):
        def _publish_first_frame(self):
            self.finish()
            super()._publish_first_frame()

    widget = CancelBeforeDelivery()
    painted = []
    widget.first_painted.connect(lambda: painted.append(True))
    widget.show()
    _wait_until(lambda: not widget.isVisible())
    qt_application.processEvents()
    assert painted == []


def test_first_visible_paint_already_uses_screen_center(qt_application):
    from gui.widgets.startup_splash import StartupSplash

    positions = []

    class ObservedSplash(StartupSplash):
        def paintEvent(self, event):
            if self.isVisible():
                positions.append(self.pos())
            super().paintEvent(event)

    widget = ObservedSplash()
    widget.move(7, 11)
    screen = QGuiApplication.screenAt(QCursor.pos()) or widget.screen()
    assert screen is not None
    expected = screen.availableGeometry().center() - widget.rect().center()
    widget.show()
    _wait_until(lambda: bool(positions))
    assert positions[0] == expected
    qt_application.processEvents()
    assert all(position == expected for position in positions)
    widget.finish()


def test_missing_high_resolution_image_falls_back_once_and_repaint_does_not_read_paths(
    qt_application, monkeypatch, tmp_path,
):
    from gui.widgets import startup_splash

    resolved = []

    def resolve(relative):
        resolved.append(relative)
        if relative == "resources/app-icon.png":
            return str(tmp_path / "absent.png")
        return resource_path(relative)

    monkeypatch.setattr(startup_splash, "resource_path", resolve)
    widget = startup_splash.StartupSplash()
    widget.show()
    qt_application.processEvents()
    initial_paths = list(resolved)
    assert initial_paths == ["resources/app-icon.png", "icon.ico"]
    best_icon = QIcon(resource_path("icon.ico")).pixmap(256, 256).toImage()
    assert best_icon.size() == QSize(256, 256)
    assert best_icon.pixelColor(best_icon.width() // 2, best_icon.height() // 5).alpha() == 255
    expected = _original_frame(widget.devicePixelRatioF(), best_icon)
    for progress in (0, 50, 100):
        widget.set_progress(progress, animate=False)
        widget.repaint()
        assert widget.grab().toImage() == expected
    assert resolved == initial_paths
    widget.finish()


@pytest.mark.parametrize("scale", ["1", "1.5", "2"])
def test_cold_qt_splash_uses_dpr_without_loading_fluent_or_settings(tmp_path, scale):
    script = """
import json, sys
from PySide6.QtWidgets import QApplication
from gui.widgets.startup_splash import SPLASH_ICON_SIZE, SPLASH_MARGIN, StartupSplash
app = QApplication([])
widget = StartupSplash()
widget.show()
app.processEvents()
original = widget.grab().toImage()
for progress in (0, 50, 100):
    widget.set_progress(progress)
    assert widget.grab().toImage() == original
# 在图标内部五分之一高度取样，窗口上边距不计入折带的高度。
sample_y = round((SPLASH_MARGIN + SPLASH_ICON_SIZE / 5) * original.devicePixelRatio())
assert original.pixelColor(original.width() // 2, sample_y).alpha() == 255
pixmap = widget.grab()
print(json.dumps({
    'logical': [widget.width(), widget.height()],
    'physical': [pixmap.width(), pixmap.height()],
    'dpr': pixmap.devicePixelRatio(),
    'alpha': pixmap.toImage().pixelColor(0, 0).alpha(),
    'forbidden': [name for name in sys.modules if name == 'qfluentwidgets'
                  or name == 'gui.styles' or name == 'core.settings_manager'],
}))
widget.finish()
"""
    environment = dict(
        os.environ, QT_QPA_PLATFORM="offscreen", QT_SCALE_FACTOR=scale,
        LOCALAPPDATA=str(tmp_path), APPDATA=str(tmp_path), XDG_CONFIG_HOME=str(tmp_path),
    )
    result = subprocess.run(
        [sys.executable, "-c", script], cwd=Path(__file__).resolve().parents[1],
        env=environment, text=True, capture_output=True, timeout=15, check=False,
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    from gui.widgets.startup_splash import SPLASH_SIZE

    assert payload["logical"] == [SPLASH_SIZE, SPLASH_SIZE]
    assert payload["physical"] == [round(SPLASH_SIZE * float(scale))] * 2
    assert payload["dpr"] == float(scale)
    assert payload["alpha"] == 0
    assert payload["forbidden"] == []
