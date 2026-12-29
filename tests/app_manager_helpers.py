"""应用列表与图标测试共享的受控信号源和内存图片。"""

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QObject, Signal
from PySide6.QtGui import QColor, QImage


class MetadataWorker(QObject):
    user_context_loaded = Signal(int)
    apps_loaded = Signal(list)
    app_metadata_loaded = Signal(dict)
    app_detail_batch = Signal(str, str, str, str)
    app_icon_loaded = Signal(str, bytes, str)
    log_message = Signal(str)
    operation_feedback = Signal(str, str)
    finished = Signal()

    def __init__(self, device, operation, **kwargs):
        super().__init__()
        self.device = device
        self.operation = operation
        self.user_id = kwargs.get("user_id")
        self.packages = kwargs.get("packages", [])
        self.expected_fingerprints = kwargs.get("expected_fingerprints")
        self.running = False
        self.aborted = False

    def start(self):
        self.running = True

    def isRunning(self):
        return self.running

    def abort(self):
        self.aborted = True

    def finish(self):
        self.running = False
        self.finished.emit()


def png(color="#e61b72"):
    image = QImage(96, 96, QImage.Format.Format_ARGB32)
    image.fill(QColor(color))
    data = QByteArray()
    buffer = QBuffer(data)
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    assert image.save(buffer, "PNG")
    return bytes(data)
