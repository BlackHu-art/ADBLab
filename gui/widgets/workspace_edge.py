"""在共享内容面的子控件之上一次合成圆角和细分界线。"""

from collections.abc import Callable

from PySide6.QtCore import QEvent, QRectF, Qt
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen, QRegion
from PySide6.QtWidgets import QWidget

from gui.styles import BaseStyles


class WorkspaceEdge(QWidget):
    """只重绘贴边窄条，滚动内容及页内动画共用静止的抗锯齿边缘。"""

    def __init__(
        self, parent: QWidget, radius: int, window_color: Callable[[], QColor],
    ) -> None:
        super().__init__(parent)
        self._radius = radius
        self._window_color = window_color
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground)
        self.resize(parent.size())

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        # 矩形遮罩仅限制重绘范围，曲线在里面按实际屏幕像素绘制。
        width, height = self.width(), self.height()
        bounds = QRegion(0, 0, width, 1) | QRegion(0, 0, 1, height)
        side = min(self._radius + 1, width, height)
        corner = QRegion(0, 0, side, side)
        self.setMask(
            bounds | corner
            | corner.translated(width - side, 0)
            | corner.translated(0, height - side)
        )

    def eventFilter(self, watched, event) -> bool:
        # 任务抽屉重复打开时会主动置顶，贴边的抽屉背景也应收在同一条圆弧内。
        if event.type() in (QEvent.Type.Show, QEvent.Type.ZOrderChange):
            self.raise_()
        return super().eventFilter(watched, event)

    @staticmethod
    def _edge_path(rect: QRectF, radius: float) -> QPainterPath:
        """从左下沿内外表面的分界走到右上，填充与描边共用这三个相切圆弧。"""
        left, top = rect.left(), rect.top()
        right, bottom = rect.right(), rect.bottom()
        diameter = 2 * radius
        path = QPainterPath()
        path.moveTo(left + radius, bottom)
        path.arcTo(QRectF(left, bottom - diameter, diameter, diameter), 270, -90)
        path.lineTo(left, top + radius)
        path.arcTo(QRectF(left, top, diameter, diameter), 180, -90)
        path.lineTo(right - radius, top)
        path.arcTo(QRectF(right - diameter, top, diameter, diameter), 90, -90)
        return path

    def paintEvent(self, event) -> None:
        radius = min(self._radius, self.width() / 2, self.height() / 2)
        if radius <= 0:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(self.rect())
        outside = self._edge_path(rect, radius)
        outside.lineTo(rect.topRight())
        outside.lineTo(rect.topLeft())
        outside.lineTo(rect.bottomLeft())
        outside.closeSubpath()
        # 替换弧外像素及其 alpha；底下即使是头图或滚动文字，仍能透出同一窗后材质。
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
        painter.fillPath(outside, self._window_color())

        inset = 0.25
        outline = self._edge_path(rect.adjusted(inset, inset, -inset, -inset), radius - inset)
        dark = BaseStyles.resolved_theme() == "Dark"
        ink = QColor(255, 255, 255, 10) if dark else QColor(0, 0, 0, 13)
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)
        painter.setPen(QPen(ink, 0.5))
        painter.drawPath(outline)
