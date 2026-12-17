"""将 USB 发现放在独立线程中，一轮完成后由窗口决定何时重扫。"""

from PySide6.QtCore import QObject, QThread, QTimer, Signal

from gui.adapters.thread_lifecycle import thread_active
from services.devices.ios_discovery import IOSDiscoverySnapshot, discover_ios_devices


class IOSDiscoveryThread(QThread):
    """窗口拥有线程；取消可打断短命令，关闭监督器负责限时等待退出。"""

    snapshot_ready = Signal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._previous: IOSDiscoverySnapshot | None = None

    def run(self) -> None:
        snapshot = discover_ios_devices(
            self.isInterruptionRequested, previous=self._previous,
            on_basic=self.snapshot_ready.emit,
        )
        self._previous = snapshot if snapshot.state == "ready" else None
        if not self.isInterruptionRequested() and snapshot.state != "cancelled":
            self.snapshot_ready.emit(snapshot)


class IOSDiscoveryMonitor(QObject):
    """串行合并手动刷新，定时扫描服从应用扫描设置，退出后不再接纳结果。"""

    snapshot_ready = Signal(object)

    def __init__(self, parent: QObject | None):
        super().__init__(parent)
        self._worker = IOSDiscoveryThread(self)
        self._worker.snapshot_ready.connect(self._publish)
        self._worker.finished.connect(self._scan_finished)
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._scan_if_idle)
        self._closing = False
        self._pending = False
        self._inflight = False

    def configure(self, continuous: bool, interval_ms: int) -> None:
        """切换周期只影响后续发现，手动刷新始终可以发起。"""
        if not self._closing and continuous:
            self._timer.start(max(3000, interval_ms))
        else:
            self._timer.stop()

    def _scan_if_idle(self) -> None:
        if not self._closing and not self._inflight:
            self._inflight = True
            self._worker.start()

    def request_refresh(self) -> None:
        """一轮进行中最多追加一次刷新，完成事件按 GUI 投递顺序消费。"""
        if not self._closing:
            self._pending = self._inflight
            self._scan_if_idle()

    def _publish(self, snapshot) -> None:
        if not self._closing:
            self.snapshot_ready.emit(snapshot)

    def _scan_finished(self) -> None:
        if not self._closing and thread_active(self._worker):
            QTimer.singleShot(20, self, self._scan_finished)
            return
        self._inflight = False
        if self._pending:
            self._pending = False
            self._scan_if_idle()

    def stop(self) -> None:
        """在 GUI 线程封闭准入并立即打断正在等待的本机命令。"""
        self._closing = True
        self._pending = False
        self._timer.stop()
        self._worker.requestInterruption()

    def wait(self, timeout: float) -> bool:
        """由关闭监督器在后台确认原线程已交还。"""
        return self._worker.wait(max(0, int(timeout * 1000)))

    def is_running(self) -> bool:
        """返回原生线程运行状态，投递完成信号不代表已经退出。"""
        return thread_active(self._worker)
