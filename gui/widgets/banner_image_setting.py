"""设置页背景图选择、恢复及线程池结果的 Qt 适配。"""

from collections.abc import Callable

from PySide6.QtCore import QObject, QRunnable, Qt, QThreadPool, Signal, Slot
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtWidgets import QBoxLayout, QFileDialog, QHBoxLayout, QWidget
from qfluentwidgets import FluentIcon, PushButton, SettingCard

from gui.i18n import tr
from gui.notifications import show_toast
from gui.styles.fluent import configure_button
from utils import banner_image


class _ImageResult(QObject):
    finished = Signal(bool, QImage)


class _ImageJob(QRunnable):
    """线程池只操作磁盘和 QImage；QPixmap 及卡片状态始终在 GUI 线程更新。"""

    def __init__(self, operation: Callable[[], QImage | None]) -> None:
        super().__init__()
        self.operation = operation
        self.result = _ImageResult()

    def run(self) -> None:
        try:
            image = self.operation()
        except OSError:
            self.result.finished.emit(False, QImage())
        else:
            self.result.finished.emit(True, image if image is not None else QImage())


class BannerImageSettingCard(SettingCard):
    """管理两页共用的图片，一次只允许一项磁盘操作，失败时保留原图。"""

    imageChanged = Signal(QPixmap)
    busyChanged = Signal(bool)

    def __init__(self, parent: QWidget) -> None:
        super().__init__(
            FluentIcon.PHOTO, tr("页面背景图"), tr("首页和设置页共用同一张背景图"), parent,
        )
        self._job: _ImageJob | None = None
        self._closed = False
        self._has_image = False
        self._restoring = False
        self.controls = QWidget(self)
        self.actions_layout = QHBoxLayout(self.controls)
        self.actions_layout.setContentsMargins(0, 0, 0, 0)
        self.actions_layout.setSpacing(8)
        self.choose_button = PushButton(self.controls)
        self.reset_button = PushButton(self.controls)
        for button, text in (
            (self.choose_button, tr("选择图片")), (self.reset_button, tr("恢复默认")),
        ):
            configure_button(button, text=text, tooltip=text)
            button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            self.actions_layout.addWidget(button)
        self.choose_button.clicked.connect(self._choose_image)
        self.reset_button.clicked.connect(self.restore_default)
        self.reset_button.setEnabled(False)

    def reflow_actions(self, width: int) -> None:
        """两个操作在一行放不下时上下排列，保持原有 Tab 顺序和完整文案。"""
        row_width = self.actions_layout.spacing()
        for button in (self.choose_button, self.reset_button):
            button.ensurePolished()
            button.setMinimumHeight(max(32, button.fontMetrics().height() + 14))
            row_width += button.sizeHint().width()
        margins = self.hBoxLayout.contentsMargins()
        available = width - margins.left() - margins.right()
        available -= self.iconLabel.width() + self.hBoxLayout.spacing()
        self.actions_layout.setDirection(
            QBoxLayout.Direction.TopToBottom if row_width > available
            else QBoxLayout.Direction.LeftToRight
        )

    def load_saved_image(self) -> None:
        """从应用管理的副本加载图片，启动时不阻塞窗口初始化。"""
        self._start(banner_image.load_custom_banner_image)

    def _choose_image(self) -> None:
        if self._job is not None or self._closed:
            return
        path, _filter = QFileDialog.getOpenFileName(
            self, tr("选择页面背景图"), "",
            f"{tr('图片文件')} (*.png *.jpg *.jpeg *.bmp *.webp)",
        )
        if path:
            self._start(lambda: banner_image.import_banner_image(path))

    def restore_default(self) -> None:
        """成功删除用户副本后再通知两页恢复内置图。"""
        if self._has_image and self._job is None and not self._closed:
            self._restoring = True
            self._start(banner_image.restore_default_banner)

    def _start(self, operation: Callable[[], QImage | None]) -> None:
        if self._closed or self._job is not None:
            return
        self._job = _ImageJob(operation)
        self._job.result.finished.connect(self._finish, Qt.ConnectionType.QueuedConnection)
        self.choose_button.setEnabled(False)
        self.reset_button.setEnabled(False)
        self.busyChanged.emit(True)
        QThreadPool.globalInstance().start(self._job)

    @Slot(bool, QImage)
    def _finish(self, success: bool, image: QImage) -> None:
        self._job = None
        if self._closed:
            return
        if success:
            self._has_image = not image.isNull()
            self.imageChanged.emit(QPixmap.fromImage(image) if self._has_image else QPixmap())
        elif self._restoring:
            show_toast(
                self, tr("无法恢复默认背景图"), tr("请检查 ADBLab 配置目录是否可写后重试。"),
                level="error",
            )
        else:
            show_toast(
                self, tr("无法更换背景图"),
                tr(
                    "请使用 32 MiB 以内、最多 2400 万像素的 PNG、JPEG、BMP 或 WebP 图片，"
                    "并确认应用配置目录可写。"
                ),
                level="error",
            )
        self._restoring = False
        self.choose_button.setEnabled(True)
        self.reset_button.setEnabled(self._has_image)
        self.busyChanged.emit(False)

    def prepare_shutdown(self) -> None:
        """封闭新请求与晚到的 UI 更新；已经提交的原子写入由线程池收尾。"""
        self._closed = True
