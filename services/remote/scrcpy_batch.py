"""投屏启动批次的后台路径准备，不持有控件或工作线程的调度锁。"""

import os
import re
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime

from core.settings_manager import resolve_save_directory

from .types import ScrcpyConfig, ScrcpyToolError


class RecordingDirectoryError(ScrcpyToolError):
    """只公开目录错误分类，底层异常可能包含本机路径。"""

    code = "record_directory"

    def __init__(self):
        super().__init__("无法创建录屏文件，请检查保存目录和写入权限。")


class ScrcpyLaunchBatch:
    """同次提交只检查一次客户端、工具和输出目录，下一次追加独立重试。"""

    def __init__(
        self, directory: str | None, reserved: set[str], reservation_lock: threading.Lock,
    ):
        self._directory = directory
        self._reserved = reserved
        self._reservation_lock = reservation_lock
        self._lock = threading.Lock()
        self._prepared_directory: str | None = None
        self._directory_failed = False
        self._tools: tuple[str, str, str] | None = None
        self._tool_failure: tuple[type[Exception], str] | None = None

    @contextmanager
    def _exclusive(self, check: Callable[[], None]) -> Iterator[None]:
        """慢盘调用不可打断，但同批等锁的设备取消后应及时归还并发名额。"""
        check()
        while not self._lock.acquire(timeout=0.05):
            check()
        try:
            check()
            yield
        finally:
            self._lock.release()

    def tools(
        self, resolve: Callable[[], tuple[str, str, str]], check: Callable[[], None],
    ) -> tuple[str, str, str]:
        """仅共享不依赖目标设备的文件检查，单台取消不污染同批其它任务。"""
        with self._exclusive(check):
            if self._tool_failure:
                error, message = self._tool_failure
                raise error(message)
            if self._tools is None:
                try:
                    self._tools = resolve()
                except (FileNotFoundError, ScrcpyToolError) as exc:
                    self._tool_failure = type(exc), str(exc)
                    raise
            return self._tools

    def prepare_recording(
        self, config: ScrcpyConfig, check: Callable[[], None],
    ) -> ScrcpyConfig:
        """目录设置按提交冻结，文件名包含设备标签和时间，跨批保留重名保护。"""
        if self._directory is None or config.record_path:
            return config
        with self._exclusive(check):
            if self._directory_failed:
                raise RecordingDirectoryError()
            if self._prepared_directory is None:
                try:
                    directory = resolve_save_directory(self._directory)
                    check()
                    os.makedirs(directory, exist_ok=True)
                    self._prepared_directory = directory
                except (InterruptedError, TimeoutError):
                    raise
                except (OSError, ValueError) as error:
                    self._directory_failed = True
                    raise RecordingDirectoryError() from error
            directory = self._prepared_directory
        tag = re.sub(r"[^A-Za-z0-9_-]+", "_", config.device).strip("_") or "device"
        stem = f"scrcpy_{tag}_{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}"
        sequence = 1
        while True:
            check()
            suffix = "" if sequence == 1 else f"_{sequence}"
            path = os.path.normpath(os.path.join(directory, f"{stem}{suffix}.mp4"))
            key = os.path.normcase(os.path.abspath(path))
            # macOS 默认卷通常忽略大小写，但 posixpath.normcase 会保留原样。
            if sys.platform in {"darwin", "win32"}:
                key = key.casefold()
            # 悬空符号链接也占用该文件名，不能让录制程序跟随到其它输出位置。
            if not os.path.lexists(path):
                check()
                with self._reservation_lock:
                    if key not in self._reserved:
                        self._reserved.add(key)
                        return replace(config, record_path=path)
            sequence += 1
