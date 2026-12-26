"""管理截图的同秒命名、批内目录判定和单张图片的发布回执。"""

from __future__ import annotations

import os
import re
import stat
import threading
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field

from services.media_directory import MediaDirectory


def screenshot_identity(path: str) -> tuple[int, int, int, int] | None:
    """记录普通文件的身份和内容变化线索。发布会改变链接数和状态变更时间，不比较这两项。"""
    info = os.lstat(path)
    if not stat.S_ISREG(info.st_mode):
        return None
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


class ScreenshotNames:
    """同秒的界面提交和工作线程重名重试共用序号。锁内不访问文件系统。"""

    def __init__(self, timestamp: str) -> None:
        self.timestamp = timestamp
        self._lock = threading.Lock()
        self._counts: dict[str, int] = {}

    def reserve(self, directory: str, device: str) -> str:
        name = re.sub(r"\W+", "_", device).strip("_") or "device"
        stem = os.path.normpath(os.path.join(directory, f"{name}_{self.timestamp}"))
        key = unicodedata.normalize("NFD", os.path.abspath(stem)).casefold()
        with self._lock:
            sequence = self._counts.get(key, 0) + 1
            self._counts[key] = sequence
        suffix = "" if sequence == 1 else f"_{sequence}"
        return f"{stem}{suffix}.png"


class ScreenshotBatch:
    """冻结提交时的配置。同批工作线程共享一次目录判定，失败后不分别改投其他位置。"""

    def __init__(self, configured: str, names: ScreenshotNames) -> None:
        self.generation = object()
        self.output = MediaDirectory(configured)
        self.names = names


@dataclass(eq=False, repr=False, slots=True)
class ScreenshotDestination:
    """一个任务只交给一个工作线程，确认后的路径随完成信号交还界面。"""

    batch: ScreenshotBatch
    device: str
    unit_id: str
    candidate: str = field(init=False)
    _resolved: str = field(default="", init=False)
    verified_path: str = field(default="", init=False)

    def __post_init__(self) -> None:
        self.candidate = self.batch.names.reserve(self.batch.output.candidate, self.device)

    def prepare(self, stopped: Callable[[], bool]) -> str:
        """只在后台跳过已占用的名字。最终写入仍须独占发布，防止检查之后发生覆盖。"""
        directory = self.batch.output.directory(stopped)
        if not directory or stopped():
            return ""
        if directory == self.batch.output.candidate:
            path = self.candidate
        else:
            path = self.batch.names.reserve(directory, self.device)
        while not stopped():
            if not os.path.lexists(path):
                self._resolved = path
                return path
            path = self.batch.names.reserve(directory, self.device)
        return ""

    def confirm(self, path: str, validate: Callable[[str], bool]) -> bool:
        """只接受本单元选定且发布后仍能通过 PNG 核验的文件。"""
        if not path or self._resolved != path or not validate(path):
            return False
        self.verified_path = path
        return True
