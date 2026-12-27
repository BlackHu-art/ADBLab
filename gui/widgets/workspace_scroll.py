"""让工作区长表单在滚动时复用屏内像素，保留贴边滚动条和窗口热区。"""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import QEvent, QMargins, QObject, QPoint, Qt, QTimer, Slot
from PySide6.QtGui import QPainter, QPaintEvent, QPixmap
from PySide6.QtWidgets import (
    QAbstractButton,
    QGraphicsEffect,
    QLayout,
    QLineEdit,
    QScrollArea,
    QStackedWidget,
    QWidget,
)

from gui.styles import BaseStyles


class ScrollFormLayer(QGraphicsEffect):
    """在分数缩放下复用稳定表单的绘制结果，不改变滚动距离或控件位置。

    只适用于不含进度、日志或图表的表单区。原控件继续接收输入，普通重绘重新取图，
    输入、交互和布局变化立即作废旧图。退出页面时归还像素存储。
    """

    def __init__(self, area: QScrollArea, form: QWidget) -> None:
        super().__init__(form)
        self._bar = area.verticalScrollBar()
        self._form = form
        self._position = self._bar.value()
        self._offset = QPoint()
        self._image = QPixmap()
        form.installEventFilter(self)
        buttons = form.findChildren(QAbstractButton)
        self._controls = [*form.findChildren(QLineEdit), *buttons]
        self._values: tuple[str, ...] = ()
        for control in self._controls:
            control.installEventFilter(self)
        for button in buttons:
            button.toggled.connect(self._clear)
            button.pressed.connect(self._clear)
            button.released.connect(self._clear)
        self.setEnabled(False)
        form.setGraphicsEffect(self)

    @Slot()
    def _clear(self) -> None:
        self._image = QPixmap()
        self._values = ()

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802
        kind = event.type()
        if watched is self._form and kind in (QEvent.Type.Show, QEvent.Type.DevicePixelRatioChange):
            self._clear()
            self.setEnabled(not self._form.devicePixelRatioF().is_integer())
        elif watched is self._form and kind == QEvent.Type.Hide:
            self._clear()
        elif self.isEnabled() and kind in (
            QEvent.Type.Resize, QEvent.Type.LayoutRequest, QEvent.Type.EnabledChange,
            QEvent.Type.PaletteChange, QEvent.Type.StyleChange, QEvent.Type.FontChange,
            QEvent.Type.FocusIn, QEvent.Type.FocusOut, QEvent.Type.MouseButtonPress,
        ):
            self._clear()
        return False

    def draw(self, painter: QPainter) -> None:
        pos = self._bar.value()
        moved = pos != self._position
        self._position = pos
        ratio = painter.device().devicePixelRatioF()
        # 保留编辑中的光标、选区和输入法预编辑。大字号长表单超过约 16 MiB 直接绘制。
        focus = self._form.focusWidget()
        if ((isinstance(focus, QLineEdit) and focus.hasFocus())
                or self._form.width() * self._form.height() * ratio ** 2 > 4 * 1024 ** 2):
            self._clear()
            self.drawSource(painter)
            return
        # 载入方案时数值框和下拉按钮会屏蔽信号，直接核对显示值。
        values = tuple(control.text() for control in self._controls)
        if (not moved or self._image.isNull() or self._image.devicePixelRatioF() != ratio
                or self._values != values):
            self._image = self.sourcePixmap(
                Qt.CoordinateSystem.LogicalCoordinates, self._offset, self.PixmapPadMode.NoPad,
            )
            self._values = values
        if self._image.isNull():
            self.drawSource(painter)
        else:
            painter.drawPixmap(self._offset, self._image)


class WorkspaceScrollSurface(QObject):
    """把正文原有留白的一部分交给滚动区，避开透明叠层。

    Qt 移动实色内容时可以只补绘新露出的窄条。若内容与窗口分界、覆盖式滚动条或
    缩放热区相交，就会重新绘制整个视口。保留完整视口宽度，让两旁仍能接收滚轮。
    """

    def __init__(
        self, area: QScrollArea, *, top: int = 0,
        page_layout: Callable[[QWidget], QLayout | None] | None = None,
    ) -> None:
        super().__init__(area)
        self._area = area
        self._body = area.widget()
        assert self._body is not None
        self._initial_alignment = area.alignment()
        self._maximum_width = self._body.maximumWidth()
        # 左右各避开 14px 缩放角和 Fluent 轨道，底部避开 8px 缩放热区。
        self._inset = QMargins(16, top, 16, 8)
        self._active = False
        self._page_layout = page_layout
        self._settle = QTimer(self)
        self._settle.setSingleShot(True)
        self._settle.setInterval(120)
        self._settle.timeout.connect(area.viewport().update)
        area.verticalScrollBar().valueChanged.connect(self._on_scroll)
        if isinstance(self._body, QStackedWidget):
            self._body.currentChanged.connect(self._sync_page)
        self._sync_page()

    @Slot()
    def _on_scroll(self) -> None:
        # 分数缩放时，单独刷新表单可能漏掉边界处一个物理像素。停稳后统一补齐背景
        # 和悬停状态。使用滚动区自己的时钟，切换页面不保留对旧表单的引用。
        if self._active and not self._area.devicePixelRatioF().is_integer():
            self._settle.start()

    @Slot()
    def _sync_page(self) -> None:
        self._settle.stop()
        if isinstance(self._body, QStackedWidget):
            page = self._body.currentWidget()
            layout = self._page_layout(page) if page and self._page_layout else None
        else:
            layout = self._body.layout()
        # 页面会被重复激活。只在首次装配时从原有留白中划出滚动区占用的部分。
        if layout is not None and not layout.property("scrollInsetsApplied"):
            remaining = layout.contentsMargins() - self._inset
            if min(remaining.left(), remaining.top(), remaining.right(), remaining.bottom()) < 0:
                self._set_active(False)
                return
            layout.setContentsMargins(remaining)
            layout.setProperty("scrollInsetsApplied", True)
        self._set_active(layout is not None)

    def _set_active(self, active: bool) -> None:
        """同一滚动区切换到其他页面时归还全部空间和透明背景。"""
        if self._active == active:
            return
        self._active = active
        area, body = self._area, self._body
        if active:
            body.installEventFilter(self)
            area.viewport().installEventFilter(self)
            body.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
            area.setAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop)
            area.setViewportMargins(0, self._inset.top(), 0, self._inset.bottom())
            self._fit_width()
        else:
            area.viewport().removeEventFilter(self)
            body.removeEventFilter(self)
            body.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, False)
            area.setAlignment(self._initial_alignment)
            area.setViewportMargins(0, 0, 0, 0)
            body.setMaximumWidth(self._maximum_width)
        body.update()

    def _fit_width(self) -> None:
        width = self._area.viewport().width() - self._inset.left() - self._inset.right()
        self._body.setMaximumWidth(max(self._body.minimumWidth(), width))

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802
        if watched is self._body and isinstance(event, QPaintEvent):
            # 与静止内容面使用同一实色，不向输入框、日志或图表传播自定义调色板。
            with QPainter(self._body) as painter:
                painter.fillRect(event.rect(), BaseStyles.get_color("CONTENT_BG"))
        elif watched is not self._body and event.type() == QEvent.Type.Resize:
            self._fit_width()
        return False
