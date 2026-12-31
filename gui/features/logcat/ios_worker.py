"""通过 USB 读取指定 iPhone 或 iPad 的实时日志，沿用日志页的限流与停止协议。"""

from collections.abc import Iterator

from PySide6.QtCore import Signal

from core.native_backend import native_backend
from services.devices.ios_apps import IOSAppQueryError, current_ios_app, list_ios_apps
from services.devices.ios_discovery import resolve_ios_tool
from services.devices.ios_identity import normalize_udid

from .worker import CurrentPackageWorker, LogcatBatch, LogcatWorker


def ios_log_process(text: str) -> str:
    """进程筛选、历史日志和高亮共用 USB 日志头语义。"""
    return native_backend().ios_decoder.header(text)[0]


class IOSAppQueryWorker(CurrentPackageWorker):
    """沿用日志会话的查询归属与关闭屏障，分别交付应用目录或前台进程。"""

    apps_ready = Signal(object)

    def __init__(self, udid: str, *, list_apps: bool):
        super().__init__(udid)
        self.list_apps = list_apps

    def run(self):
        cancelled = self.isInterruptionRequested
        if cancelled():
            return
        try:
            if self.list_apps:
                apps = list_ios_apps(self.device_ip, cancelled=cancelled)
                if not cancelled():
                    self.apps_ready.emit(apps)
            else:
                app = current_ios_app(self.device_ip, cancelled=cancelled)
                if not cancelled():
                    self.package_ready.emit(app.executable)
        except IOSAppQueryError as exc:
            if not cancelled() and str(exc) != "cancelled":
                self.status_changed.emit(str(exc))


class IOSLogWorker(LogcatWorker):
    """按原始 USB 标识选择唯一设备，进程过滤使用每条记录的进程名，无需查询前台 App。"""

    USES_PID_PROBE = False
    CONNECT_TIMEOUT = 10.0
    # USB 长行绘制可能占用数十毫秒。仅在八批配额全满时，至多等一个交付周期。
    ACK_GRACE_SECONDS = LogcatWorker.BATCH_INTERVAL_SECONDS
    INVALID_FILTER_MESSAGE = "进程名无效，请输入进程名称后按 Enter"

    def __init__(self, udid: str, package: str = ""):
        super().__init__(udid, package)
        self._reported_generation = -1
        identity = normalize_udid(udid)
        self._decoder = native_backend().ios_decoder(identity) if identity else None

    @staticmethod
    def normalize_filter(process: str) -> str:
        """本地精确匹配可包含空格和非 ASCII 字符的进程名；过滤文本不参与命令构造。"""
        value = process.strip()
        if len(value) > 255 or (value and not value.isprintable()):
            raise ValueError
        return value

    def _capture_command(self) -> list[str]:
        if self._decoder is None:
            raise ValueError
        tool = resolve_ios_tool("idevicesyslog")
        if not tool:
            raise FileNotFoundError
        return [tool, "-u", self.device_ip, "-x", "--no-colors"]

    @staticmethod
    def _parse_level(line: str) -> str:
        return native_backend().ios_decoder.header(line)[1]

    def _control(self, kind: str, text: str) -> None:
        """连接判定沿用当前设备的 USB 身份。错误和控制信息不作为日志交付。"""
        if kind == "exit":
            self._capture_ended = True
            return
        if kind not in ("connected", "disconnected"):
            raise ConnectionError
        identity = normalize_udid(text.partition(":")[2][:-1]) if text.endswith("]") else ""
        current = bool(identity and identity == normalize_udid(self.device_ip))
        if kind == "disconnected":
            self._capture_ended = current
        elif current:
            self._capture_connected = True
            self.status_changed.emit("正在采集")
        else:
            self._capture_ended = True
            raise ConnectionError

    def _filtered_batches(self, queued: list[tuple[int, str]]) -> Iterator[LogcatBatch]:
        """每次仅消费控制行之前的分段，先交付有效前缀再核对设备。"""
        while queued and not self._capture_ended:
            if self._decoder is None:
                raise ValueError
            process, generation, _ = self._package_snapshot()
            lines, senders, self._capture_connected, control = self._decoder.feed(
                queued, generation, process, self._capture_connected,
            )
            if lines and generation == self.filter_generation:
                if self._reported_generation != generation:
                    self._reported_generation = generation
                    self.status_changed.emit("正在采集")
                yield LogcatBatch(tuple(lines), generation=generation, ios_processes=tuple(senders))
            if control is None:
                return
            index, kind = control
            self._control(kind, queued[index][1])
            queued = queued[index + 1:]

    def _filtered_batch(self, queued: list[tuple[int, str]]) -> LogcatBatch:
        """单行兼容入口同样经过 USB 解码器，绝不交给 Android 解析。"""
        batches = list(self._filtered_batches(queued))
        generation = self.filter_generation
        if len(batches) == 1 and batches[0].generation == generation:
            return batches[0]
        current = [batch for batch in batches if batch.generation == generation]
        return LogcatBatch(
            tuple(row for batch in current for row in batch.lines), generation=generation,
            ios_processes=tuple(name for batch in current for name in batch.ios_processes),
        )
