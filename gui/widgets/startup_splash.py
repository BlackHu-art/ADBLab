"""纯 Qt 透明启动窗，首次绘制即完整显示用户选择的静态 A 图标。"""

from __future__ import annotations

import math

from PySide6.QtCore import QPointF, Qt, Signal, Slot
from PySide6.QtGui import (
    QCloseEvent,
    QCursor,
    QGuiApplication,
    QIcon,
    QImage,
    QPainter,
    QPaintEvent,
    QPixmap,
    QShowEvent,
)
from PySide6.QtWidgets import QWidget

from utils.app_icon import icon_preset
from utils.resource_path import resource_path

SPLASH_SIZE = 180
SPLASH_MARGIN = 18
SPLASH_ICON_SIZE = SPLASH_SIZE - SPLASH_MARGIN * 2


class StartupSplash(QWidget):
    """启动协调器拥有本窗口；首帧通知排队投递，完成与用户取消互不混淆。"""

    first_painted = Signal()
    cancelled = Signal()
    _first_frame_ready = Signal()

    def __init__(self, *, accent: str = "") -> None:
        super().__init__(
            None,
            Qt.WindowType.SplashScreen
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowDoesNotAcceptFocus,
        )
        self.setObjectName("startupSplash")
        self.setWindowTitle("ADBLab")
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, False)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setFixedSize(SPLASH_SIZE, SPLASH_SIZE)
        self._source = QImage(resource_path(icon_preset(accent).image))
        if self._source.isNull():
            # QImage 默认读取 ICO 的首档 16px；显式请求大档，避免回退后图标模糊。
            self._source = QIcon(resource_path("icon.ico")).pixmap(256, 256).toImage()
        self._cached_dpr = 0.0
        self._icon = QPixmap()
        self._progress = 0.0
        self._first_frame_pending = False
        self._first_frame_delivered = False
        self._centered = False
        self._closed = False
        self._first_frame_ready.connect(
            self._publish_first_frame, Qt.ConnectionType.QueuedConnection,
        )

    def set_progress(self, value: float, *, animate: bool = False) -> None:
        """兼容协调器的阶段通知，仅记录单调进度，任何阶段都不触发重绘。"""
        if not self._closed and math.isfinite(value):
            self._progress = max(self._progress, min(100.0, float(value)))

    def finish(self) -> None:
        """正常交接重复调用安全，不发出用户取消信号。"""
        if self._closed:
            return
        self._closed = True
        self.close()

    def closeEvent(self, event: QCloseEvent) -> None:
        notify_cancelled = not self._closed
        self._closed = True
        super().closeEvent(event)
        if notify_cancelled:
            self.cancelled.emit()

    def showEvent(self, event: QShowEvent) -> None:
        # 首次映射窗口前确定位置，避免默认位置的一帧闪烁；进度刷新不再移动窗口。
        if not self._centered:
            screen = QGuiApplication.screenAt(QCursor.pos()) or self.screen()
            if screen is not None:
                self.move(screen.availableGeometry().center() - self.rect().center())
                self._centered = True
        super().showEvent(event)

    @Slot()
    def _publish_first_frame(self) -> None:
        """绘制栈退出后才放行初始化；在窗口销毁或取消之后不再通知宿主。"""

        if self._closed or self._first_frame_delivered:
            return
        self._first_frame_delivered = True
        self.first_painted.emit()

    def paintEvent(self, event: QPaintEvent) -> None:
        dpr = self.devicePixelRatioF()
        if dpr != self._cached_dpr:
            image = self._source.scaled(
                round(SPLASH_ICON_SIZE * dpr), round(SPLASH_ICON_SIZE * dpr),
                Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation,
            )
            image.setDevicePixelRatio(dpr)
            self._icon = QPixmap.fromImage(image)
            self._cached_dpr = dpr

        with QPainter(self) as painter:
            painter.drawPixmap(QPointF(SPLASH_MARGIN, SPLASH_MARGIN), self._icon)
        if self.isVisible() and not self._closed and not self._first_frame_pending:
            self._first_frame_pending = True
            self._first_frame_ready.emit()
