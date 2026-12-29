"""通过 USB 读取指定 iPhone 或 iPad 的实时日志，沿用日志页的限流与停止协议。"""

import re

from PySide6.QtCore import Signal

from services.devices.ios_apps import IOSAppQueryError, current_ios_app, list_ios_apps
from services.devices.ios_discovery import resolve_ios_tool
from services.devices.ios_identity import normalize_udid

from .worker import CurrentPackageWorker, LogcatBatch, LogcatWorker

# libimobiledevice 的新旧日志服务均输出 进程(可选映像)[PID] <等级>: 正文。
_HEADER = re.compile(
    r"^\S+\s+\d{1,2}\s+\d{2}:\d{2}:\d{2}(?:\.\d+)?\s+"
    r"(?P<sender>[^\[\r\n]+)\[(?P<pid>\d{1,10})\]\s+<(?P<level>[A-Za-z]+)>:\s?"
)
_LEVELS = {
    "Debug": "D", "Info": "I", "Notice": "I", "Warning": "W",
    "Error": "E", "Fault": "F", "Critical": "F", "Alert": "F", "Emergency": "F",
}


def ios_log_process(text: str) -> str:
    """返回设备报告的进程名，排除共享库映像名，供缓存和实时流使用同一过滤条件。"""
    match = _HEADER.match(text)
    return match["sender"].partition("(")[0] if match else ""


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
    # USB 控制行可能中止采集。按顺序确认每行，保留异常前已验证的尾批，仍按百行投递。
    PARSE_BATCH_SIZE = 1
    CONNECT_TIMEOUT = 10.0
    INVALID_FILTER_MESSAGE = "进程名无效，请输入进程名称后按 Enter"

    def __init__(self, udid: str, package: str = ""):
        super().__init__(udid, package)
        # 多行消息由工具分多行写出；保存本条记录的头部，使每行均可独立筛选与导出。
        self._source: tuple[int, str, str, int, str] | None = None
        self._reported_generation = -1
        identity = normalize_udid(udid)
        pattern = identity[:8] + "-?" + identity[8:] if len(identity) == 24 else identity
        self._target_marker = re.compile(pattern, re.I) if pattern else None

    @staticmethod
    def normalize_filter(process: str) -> str:
        """本地精确匹配可包含空格和非 ASCII 字符的进程名；过滤文本不参与命令构造。"""
        value = process.strip()
        if len(value) > 255 or (value and not value.isprintable()):
            raise ValueError
        return value

    def _capture_command(self) -> list[str]:
        if self._target_marker is None:
            raise ValueError
        tool = resolve_ios_tool("idevicesyslog")
        if not tool:
            raise FileNotFoundError
        return [tool, "-u", self.device_ip, "-x", "--no-colors"]

    @staticmethod
    def _parse_level(line: str) -> str:
        match = _HEADER.match(line)
        return _LEVELS.get(match["level"], "U") if match else "U"

    def _filtered_line(self, text: str, queued_generation: int) -> tuple[str, str, int] | None:
        # 工具会在控制行和错误中回显完整标识，此类消息不进入页面缓存或导出。
        if text.startswith("[connected:"):
            if normalize_udid(text.removeprefix("[connected:").removesuffix("]")) != normalize_udid(
                self.device_ip
            ):
                raise ConnectionError
            self._source = None
            self._capture_connected = True
            self.status_changed.emit("正在采集")
            return None
        if text.startswith(("[disconnected:", "Exiting...")):
            self._source = None
            return None
        if not self._capture_connected and text.startswith((
            "ERROR:", "Could not start logger", "Waiting for device", "*** Device is passcode",
        )):
            raise ConnectionError

        match = _HEADER.match(text)
        if match:
            process = match["sender"].partition("(")[0]
            level, pid = _LEVELS.get(match["level"], "U"), int(match["pid"])
            prefix = match.group().rstrip() + " "
            self._source = queued_generation, process, level, pid, prefix
            self._capture_connected = True
        elif self._source is not None and self._source[0] == queued_generation:
            _, process, level, pid, prefix = self._source
            text = prefix + text
        else:
            return None
        requested, generation, _ = self._package_snapshot()
        if queued_generation != generation or (requested and requested != process):
            return None
        if self._reported_generation != generation:
            self._reported_generation = generation
            self.status_changed.emit("正在采集")
        if self._target_marker:
            text = self._target_marker.sub("[UDID]", text)
        return text, level, pid

    def _filtered_batch(self, queued: list[tuple[int, str]]) -> LogcatBatch:
        """续行按读取顺序处理。正文或发送方含标识时只从脱敏后的结果取得元数据。"""
        (generation, text), = queued
        row = self._filtered_line(text, generation)
        if row is None or self._source is None:
            return LogcatBatch((), generation=generation)
        sender = ios_log_process(row[0]) if "[UDID]" in row[0] else self._source[1]
        return LogcatBatch((row,), generation=generation, ios_processes=(sender,))
