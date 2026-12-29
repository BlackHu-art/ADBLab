"""左侧导航改变宽度时，统一协调窗口边界和正文布局。"""

from __future__ import annotations

from PySide6.QtCore import QAbstractAnimation, QEvent, QObject, QPropertyAnimation, QRect, QSize, Qt
from PySide6.QtGui import QPainter, QPixmap
from PySide6.QtWidgets import QApplication, QStyle, QWidget

from core.startup_diagnostics import record_ui_phase


class _WidthPreview(QWidget):
    """只显示当前正文的过渡帧，避免变宽过程中鼠标误点还未对齐的按钮。"""

    def __init__(self, surface: QWidget, image: QPixmap, *, clip: bool) -> None:
        super().__init__(surface)
        self.image = image
        self._clip = clip
        # 正文有实色底，过渡期间无需再绘制底下的控件树。保留四角原有透明度。
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
        self.resize(surface.size())
        self.show()

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
        if self._clip and self.image.deviceIndependentSize().width() >= self.width() - 0.5:
            # Windows 上保留字形和图标的原生像素，避免分数缩放下每帧重新采样。
            painter.drawPixmap(0, 0, self.image)
        else:
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            painter.drawPixmap(self.rect(), self.image)
        painter.end()


class NavigationWidth(QObject):
    """手动收放优先保持正文位置，Windows 始终固定外框。

    屏幕空间不足时仅改变外壳占宽，内部布局按最终宽度一次提交。
    用户主动调整宽度后以新宽度为准；改变高度和系统最大化不改变此前借用的宽度。
    """

    def __init__(self, window: QWidget, surface: QWidget, animation: QPropertyAnimation) -> None:
        super().__init__(window)
        self._window = window
        self._surface = surface
        self._animation = animation
        animation.valueChanged.connect(self._advance)
        self._base_width = 0
        self._borrowed_width = 0
        self._start: QRect | None = None
        self._panel_start = 0
        self._limit = 0
        self._preview: _WidthPreview | None = None
        self._applying = False

    @property
    def applying(self) -> bool:
        """只在导航主动调整窗口几何的同步调用期间跳过偏好保存。"""
        return self._applying

    def preferred_size(self, size: QSize) -> QSize:
        """保存普通窗口的真实偏好，排除当前导航临时借用的宽度。"""
        return QSize(size.width() - self._borrowed(size.width()), size.height())

    def _borrowed(self, width: int) -> int:
        if width == self._base_width + self._borrowed_width:
            return self._borrowed_width
        return 0

    def has_temporary_width(self) -> bool:
        """系统状态改变和普通窗口几何送达可能分属两次事件。"""
        return self._borrowed(self._window.width()) > 0

    def _normal(self) -> bool:
        w = self._window
        return w.isVisible() and not (w.isMaximized() or w.isFullScreen() or w.isMinimized())

    def _can_extend(self, delta: int) -> bool:
        w = self._window
        # Windows 无边框窗口移动并改宽会反复同步原生边框、云母和客户区。
        # 整段过渡保持顶层窗口不动，沿用贴屏时的正文布局。
        platform = QApplication.platformName()
        if (
            w.width() + delta > w.maximumWidth()
            or platform == "windows" or platform.startswith("wayland")
        ):
            return False
        # 左侧副屏可能是负坐标，Dock 也可能占据左边缘。
        screen = w.screen()
        return screen is not None and screen.availableGeometry().contains(
            w.frameGeometry().adjusted(-delta, 0, 0, 0),
        )

    def begin(self, panel_width: int, target: int) -> None:
        """先按真实几何选定边界；动画途中增大字号也不能越过原先允许的范围。"""
        self.end()
        w = self._window
        self._panel_start = panel_width
        delta = target - panel_width
        if not delta:
            return
        borrowed = self._borrowed(w.width())
        if self._normal():
            if delta > 0 and self._can_extend(delta):
                self._base_width = w.width() - borrowed
                self._borrowed_width = borrowed
                self._limit = delta
                self._start = w.geometry()
            elif delta < 0 and borrowed and self._base_width >= w.minimumWidth():
                self._limit = -borrowed
                self._start = w.geometry()
        if self._start is not None and self._limit == delta:
            return
        self._prepare_preview(delta - (self._limit if self._start is not None else 0))

    def _prepare_preview(self, delta: int) -> None:
        """仅临时保存应用自己的正文，不抓取桌面。超大窗口及禁用动画时沿用实时布局。"""
        surface = self._surface
        layout = surface.layout()
        clip = QApplication.platformName() == "windows"
        target = surface.rect().adjusted(0, 0, -delta, 0)
        width = max(surface.width(), target.width()) if clip else surface.width()
        pixels = width * surface.height() * surface.devicePixelRatioF() ** 2
        if (layout is None or not layout.isEnabled() or not surface.isVisible()
                or not surface.updatesEnabled() or self._window.isMinimized()
                or not surface.style().styleHint(QStyle.StyleHint.SH_Widget_Animate)
                or pixels > 16_000_000):
            return
        # 收起时正文变宽。先按最终宽度排版并取一张完整画面，再由父控件逐帧裁切。
        # 只调整内部内容面，恢复过渡起点前先冻结布局，避免中间宽度传给页面。
        record_ui_phase("sidebar.expand" if delta > 0 else "sidebar.collapse")
        initial = surface.size()
        if width != initial.width():
            surface.resize(width, initial.height())
        try:
            image = surface.grab()
            record_ui_phase("sidebar.captured")
            if not image.isNull():
                layout.setGeometry(target)
                layout.setEnabled(False)
        finally:
            if width != initial.width():
                surface.resize(initial)
        if image.isNull():
            return
        self._preview = _WidthPreview(surface, image, clip=clip)
        surface.installEventFilter(self)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802
        if self._preview is not None:
            if event.type() == QEvent.Type.Resize:
                self._preview.resize(self._surface.size())
            elif event.type() == QEvent.Type.Hide:
                self.end()
        return False

    def _advance(self, rect: QRect) -> None:
        """Fluent 启动前先写入 48px 默认起点，只有播放后的宽度才对应实际位置。"""
        if self._animation.state() == QAbstractAnimation.State.Stopped:
            return
        if self._start is None:
            return
        w = self._window
        if not self._normal() or w.geometry().topRight() != self._start.topRight():
            # 系统切换窗口状态或用户已拖动窗口，不再写回过时的位置。
            self._start = None
            return
        delta = rect.width() - self._panel_start
        if self._limit > 0:
            change = max(0, min(delta, self._limit))
        else:
            # 展开后改过字号时，面板的收缩量可能不等于真正借用的宽度。
            distance = self._panel_start - self._animation.endValue().width()
            change = round(-delta * self._limit / max(1, distance))
        target = self._start.adjusted(-change, 0, 0, 0)
        self._apply(target)

    def _apply(self, target: QRect) -> None:
        w = self._window
        if w.geometry() == target:
            return
        self._applying = True
        try:
            w.setGeometry(target)
        finally:
            self._applying = False
        self._borrowed_width = max(0, w.width() - self._base_width)

    def release(self) -> None:
        """收起时若系统打断了动画，回到普通窗口后沿新的右边缘归还余量。"""
        w = self._window
        if (not self._normal() or self._animation.state() != QAbstractAnimation.State.Stopped
                or not self.has_temporary_width()):
            return
        if self._base_width >= w.minimumWidth():
            self._apply(w.geometry().adjusted(self._borrowed_width, 0, 0, 0))
        self._borrowed_width = 0

    def end(self) -> None:
        """正常完成和中途打断都归还布局并立即释放临时画面。"""
        self._start = None
        self.clear_preview()

    def clear_preview(self) -> None:
        """切页或切换主题后旧画面立即失效，不改变正在进行的窗口移动。"""
        preview, self._preview = self._preview, None
        if preview is None:
            return
        self._surface.removeEventFilter(self)
        preview.hide()
        preview.image = QPixmap()
        preview.deleteLater()
        layout = self._surface.layout()
        if layout is not None:
            layout.setEnabled(True)
            layout.invalidate()
            layout.activate()
        record_ui_phase("sidebar.released")

    def reset(self) -> None:
        """手动改宽和跨屏重设偏好时，不再归还旧窗口的临时宽度。"""
        self.end()
        self._borrowed_width = 0
