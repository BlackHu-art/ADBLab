"""让工作区长表单在滚动时复用屏内像素，保留贴边滚动条和窗口热区。"""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import QEvent, QMargins, QObject, Qt, Slot
from PySide6.QtGui import QPainter, QPaintEvent
from PySide6.QtWidgets import QLayout, QScrollArea, QStackedWidget, QWidget

from gui.styles import BaseStyles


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
        if isinstance(self._body, QStackedWidget):
            self._body.currentChanged.connect(self._sync_page)
        self._sync_page()

    @Slot()
    def _sync_page(self) -> None:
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
