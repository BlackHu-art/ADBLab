"""提供文件浏览器页内复用的图片预览控件。"""

from PySide6.QtCore import QSize, Qt, QTimer, Signal
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtWidgets import QSizePolicy, QVBoxLayout, QWidget
from qfluentwidgets import BodyLabel, ImageLabel, PushButton, SmoothScrollArea

from gui.i18n import tr
from gui.styles import FontRole
from gui.styles.fluent import apply_label_role, use_instant_scroll
from gui.styles.icon_loader import get_themed_icon


class FileExplorerImagePreview(QWidget):
    """保持页内图片预览稳定，并让源图片适配可视区域。"""

    closeRequested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._source_pixmap = QPixmap()
        self._fit_pending = False
        self._first_fit = False
        self._fit_timer = QTimer(self)
        self._fit_timer.setSingleShot(True)
        self._fit_timer.setInterval(80)
        self._fit_timer.timeout.connect(self._refit_image)

        layout = QVBoxLayout(self)
        self.image_viewport = use_instant_scroll(SmoothScrollArea())
        self.image_viewport.setWidgetResizable(False)
        self.image_viewport.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.image_label = ImageLabel()
        self.image_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.image_viewport.setWidget(self.image_label)
        layout.addWidget(self.image_viewport, 1)

        self.image_info = apply_label_role(
            BodyLabel(), FontRole.UI_SMALL, color_key="TEXT_SECONDARY"
        )
        self.image_info.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.image_info.setWordWrap(True)
        self.image_info.setMinimumWidth(0)
        self.image_info.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.image_info.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.image_info.setTextFormat(Qt.TextFormat.PlainText)
        self.image_info.setAccessibleName(tr("Image details"))
        layout.addWidget(self.image_info)

        self.image_close = PushButton()
        self.image_close.setText(tr("Close"))
        self.image_close.setToolTip(tr("Close the image preview"))
        self.image_close.setIcon(get_themed_icon("x.svg"))
        self.image_close.setIconSize(QSize(14, 14))
        self.image_close.clicked.connect(self.closeRequested.emit)
        layout.addWidget(self.image_close, alignment=Qt.AlignmentFlag.AlignCenter)

    def set_image_source(
        self, source: QPixmap, name: str, native_size: QSize | None = None,
        *, pdf_page: tuple[int, int] | None = None,
    ) -> None:
        """图片标注原始尺寸，PDF 标注页码，避免把渲染分辨率当成文件属性。"""
        self._source_pixmap = QPixmap(source)
        self._first_fit = True
        self.image_label.setImage(QImage())
        if pdf_page is not None:
            details = f"PDF  ·  {pdf_page[0]} / {pdf_page[1]}"
            self.image_info.setAccessibleName(tr("文档预览"))
        else:
            size = native_size if native_size and not native_size.isEmpty() else source.size()
            details = f"{size.width()}x{size.height()}  |  {name}"
            self.image_info.setAccessibleName(tr("Image details"))
        self.image_info.setText(details)
        self.image_info.setToolTip(details)
        self.image_info.setAccessibleDescription(details)
        self._schedule_fit(0)

    def _fit_image_to_viewport(self, source: QPixmap) -> QPixmap:
        """从原始图片等比缩放到可视区域，且不放大小图。"""

        available = self.image_viewport.viewport().contentsRect().size()
        if source.isNull() or available.width() <= 0 or available.height() <= 0:
            return QPixmap(source)
        if source.width() <= available.width() and source.height() <= available.height():
            return QPixmap(source)
        return source.scaled(
            available,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )

    def _refit_image(self) -> None:
        self._fit_pending = False
        if self._source_pixmap.isNull():
            return
        self._first_fit = False
        pixmap = self._fit_image_to_viewport(self._source_pixmap)
        self.image_label.setPixmap(pixmap)
        self.image_label.setFixedSize(pixmap.size())

    def release_image_source(self) -> None:
        """释放预览前取消待处理适配并清空图片。"""

        self._fit_timer.stop()
        self._fit_pending = False
        self._first_fit = False
        self._source_pixmap = QPixmap()
        # Fluent 的图像由 image 属性持有，QLabel.clear() 不会释放这份像素。
        self.image_label.setImage(QImage())

    def _schedule_fit(self, delay_ms: int = 80) -> None:
        """连续 resize 只保留尾沿一次缩放；首次显示源图仍立即请求。"""
        if self._source_pixmap.isNull():
            return
        self._fit_pending = True
        # 切换预览栈会紧接着触发显示和尺寸事件，不能把首帧推迟到用户拖动的防抖周期。
        self._fit_timer.start(0 if self._first_fit else max(0, int(delay_ms)))

    def hideEvent(self, event) -> None:
        self._fit_timer.stop()
        self._fit_pending = False
        super().hideEvent(event)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._schedule_fit()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._schedule_fit()

__all__ = ["FileExplorerImagePreview"]
