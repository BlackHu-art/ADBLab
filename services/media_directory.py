"""在工作线程中确定截图和录屏的批次保存目录。"""

from __future__ import annotations

import os
import threading
from collections.abc import Callable

from core.settings_manager import resolve_save_directory, save_directory_candidate


class MediaDirectory:
    """冻结提交时的目录设置。磁盘检查在同批设备间共享，后续批次可以独立重试。"""

    def __init__(self, configured: str) -> None:
        self.configured = configured
        self.candidate = save_directory_candidate(configured)
        self._lock = threading.Lock()
        self._directory: str | None = None

    def directory(self, stopped: Callable[[], bool]) -> str:
        """只让一个工作线程访问目录。其余等待者取消时不必等失联磁盘恢复。"""
        while not self._lock.acquire(timeout=0.05):
            if stopped():
                return ""
        try:
            if stopped():
                return ""
            if self._directory is None:
                try:
                    target = resolve_save_directory(self.configured)
                    if stopped():
                        return ""
                    # 即使用户显式选择了默认目录，它被清理后也应按默认规则自动重建。
                    if target == save_directory_candidate(""):
                        os.makedirs(target, exist_ok=True)
                except (OSError, ValueError):
                    self._directory = ""
                    raise
                self._directory = target
            if not self._directory:
                raise OSError("Media directory unavailable")
            return self._directory
        finally:
            self._lock.release()
