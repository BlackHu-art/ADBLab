"""按主机接收时间保存已通过设备及应用筛选的日志，独立于界面刷新。"""

import re
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from datetime import UTC, datetime
from pathlib import Path
from queue import Empty, Full, Queue
from uuid import uuid4

# 引号内允许空格、分号和转义字符。截断的字段只遮蔽到行尾，不能吞掉下一条日志。
_SECRET = re.compile(
    r"""(?i)(\b(?:authorization|cookie|set-cookie|(?:access[_-]?|refresh[_-]?)?token|"""
    r"""password|passwd|secret|api[_-]?key|session[_-]?id|serial(?:number)?|udid|imei)"""
    r"""["']?[ \t]*[:=][ \t]*)"""
    r"""(?:(["'])(?:\\[^\r\n]|(?!\2)[^\\\r\n])*|(?:bearer[ \t]+|basic[ \t]+)?[^"'\s,;&}]+)"""
)
_COOKIE = re.compile(r"(?i)(\b(?:set-)?cookie[ \t]*[:=][ \t]*)[^\r\n]+")
_PERSONAL = re.compile(
    r"(?i)\b(?:[\w.+-]+@[\w.-]+\.\w+|1[3-9]\d{9}|[0-9a-f]{40}|[0-9a-f]{8}-?[0-9a-f]{16}"
    r"|(?:\d{1,3}\.){3}\d{1,3})\b"
)


def redact(text: str) -> str:
    """仅处理常见凭据与个人标识，不能保证自由文本中所有隐私均被识别。"""
    text = _COOKIE.sub(r"\1[隐藏]", text)
    return _PERSONAL.sub("[隐藏]", _SECRET.sub(r"\1\2[隐藏]", text))


def recorded_lines(
    files: Sequence[Path], start: float, end: float,
    cancelled: Callable[[], bool] = lambda: False,
) -> Iterator[str]:
    """顺序扫描已关闭的分卷，不把整个长会话重新加载到内存。"""
    for path in files:
        if path.is_symlink() or not path.is_file():
            raise ValueError("保存的日志分卷已移动或不可读")
        with path.open(encoding="utf-8") as handle:
            for row in handle:
                if cancelled():
                    raise InterruptedError
                stamp, text = row.rstrip("\n").split("\t", 1)
                if start <= datetime.fromisoformat(stamp).timestamp() <= end:
                    yield text


class Recorder:
    """每个采集 worker 独占一份记录器。停止只发请求，采集线程退出前排空并等待。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._queue: Queue[tuple[float, tuple[str, ...]]] = Queue(maxsize=64)
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._stop.set()
        self._closed = False
        self._files: list[Path] = []
        self.written = 0
        self.dropped = 0
        self.error = ""
        self.started = 0.0

    @property
    def files(self) -> tuple[Path, ...]:
        """返回会话内分卷的不可变快照。范围导出须等写入结束。"""
        with self._lock:
            return tuple(self._files)

    @property
    def active(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    @property
    def saving(self) -> bool:
        return self.active and not self._stop.is_set()

    def start(
        self, directory: Path, platform: str, *, max_bytes: int = 50 * 1024 * 1024,
        seconds: int = 0, mask: bool = False,
    ) -> bool:
        """拒绝重复启动和采集结束后的启动，文件创建全部在后台执行。"""
        with self._lock:
            if self._closed or self.active or self.error:
                return False
            self._stop.clear()
            self.started = time.monotonic()
            self._thread = threading.Thread(
                target=self._write, args=(directory, platform, max_bytes, seconds, mask),
                name="log-recording",
            )
            try:
                self._thread.start()
            except RuntimeError:
                self._thread = None
                self._stop.set()
                self.error = "无法启动日志写入线程"
                return False
            return True

    def offer(self, stamp: float, lines: tuple[str, ...]) -> None:
        """采集线程不等待磁盘，写入落后时单独统计未保存行数。"""
        with self._lock:
            if not self._stop.is_set():
                try:
                    self._queue.put_nowait((stamp, lines))
                except Full:
                    self.dropped += len(lines)

    def stop(self) -> None:
        """不再接收新批次，已接受的批次继续排空。"""
        with self._lock:
            self._stop.set()

    def join(self) -> None:
        """仅在后台线程等待写入结束。"""
        if self._thread is not None:
            self._thread.join()

    def close(self) -> None:
        """永久关闭入口，阻止页面在采集退出与结束信号之间再次开启写入。"""
        with self._lock:
            self._closed = True
            self._stop.set()
        self.join()

    def _write(
        self, directory: Path, platform: str, limit: int, seconds: int, mask: bool,
    ) -> None:
        prefix = f"{platform}_{datetime.now():%Y%m%d_%H%M%S}_{uuid4().hex[:10]}"
        handle = None
        size = 0
        opened = 0.0
        try:
            try:
                while not self._stop.is_set() or not self._queue.empty():
                    try:
                        stamp, lines = self._queue.get(timeout=0.1)
                    except Empty:
                        continue
                    # 从确定的 UTC 时刻转本地时间，避免 Windows 在消解夏令时歧义时回探到负时间戳。
                    head = datetime.fromtimestamp(stamp, UTC).astimezone().isoformat()
                    for line in lines:
                        text = redact(line) if mask else line
                        row = f"{head}\t{text}\n".encode()
                        if (handle is None or (limit and size and size + len(row) > limit)
                                or (seconds and stamp - opened >= seconds)):
                            if handle is not None:
                                handle.close()
                            path = directory / f"{prefix}_{len(self._files) + 1:03d}.txt"
                            handle = path.open("xb")
                            with self._lock:
                                self._files.append(path)
                            size, opened = 0, stamp
                        handle.write(row)
                        size += len(row)
                        self.written += len(row)
                    if handle is not None:
                        handle.flush()
            finally:
                if handle is not None:
                    handle.close()
        except (OSError, ValueError) as exc:
            self.error = f"日志写入失败，请检查目录权限和剩余空间（{type(exc).__name__}）"
            self.stop()
