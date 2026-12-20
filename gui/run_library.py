"""通过串行后台队列读写测试库，GUI 仅接收已落盘的不可变快照。"""

from __future__ import annotations

import copy
import os
import tempfile
import threading
from collections import deque
from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import QObject, QSize, Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QImage, QImageReader

from gui.dialogs.lifecycle import alive_signal_emitter
from gui.i18n import tr
from services.run_library import RunLibrary, RunPreset, RunRecord
from utils.user_data import user_data_root

_WRITE_METHODS = frozenset({"record_run", "save_preset", "delete_preset", "write_diagnostics"})


def _screenshot_preview(path: str) -> tuple[QSize, QImage] | None:
    """仅解码本机截图 PNG，返回原始尺寸与有界预览。文件失效时保留原附件操作。"""
    target = Path(path)
    if (not target.is_absolute() or target.is_symlink() or not target.is_file()
            or target.stat().st_size > 64 * 1024 * 1024):
        return None
    reader = QImageReader(path, b"png")
    reader.setAutoDetectImageFormat(False)
    size = reader.size()
    if (size.isEmpty() or max(size.width(), size.height()) > 16384
            or size.width() * size.height() > 32_000_000):
        return None
    if max(size.width(), size.height()) > 192:
        reader.setScaledSize(size.scaled(QSize(192, 192), Qt.AspectRatioMode.KeepAspectRatio))
    image = reader.read()
    return None if image.isNull() else (size, image)


class _LibraryQueue:
    """队列空闲即退出线程；关闭只等待已提交的有界本地写入。"""

    def __init__(
        self, library: RunLibrary, publish: Callable, report: Callable, open_ready: Callable,
        exported: Callable | None = None, screenshot_ready: Callable | None = None,
    ):
        self.library = library
        self._publish = publish
        self._report = report
        self._open_ready = open_ready
        self._exported = exported
        self._screenshot_ready = screenshot_ready
        self._lock = threading.Lock()
        self._jobs: deque[tuple[str, tuple]] = deque()
        self._thread: threading.Thread | None = None
        self._closed = False
        self._write_error = False

    def submit(self, method: str, *args) -> bool:
        with self._lock:
            if self._closed:
                return False
            if method in ("write_diagnostics", "screenshot_preview"):
                # 只需处理最新诊断或当前卡片，避免快速切换时堆积已失去阅读目标的请求。
                self._jobs = deque(job for job in self._jobs if job[0] != method)
            self._jobs.append((method, copy.deepcopy(args)))
            if self._thread is None:
                self._thread = threading.Thread(
                    target=self._drain, name="adblab-run-library", daemon=True
                )
                self._thread.start()
        return True

    def _drain(self) -> None:
        while True:
            with self._lock:
                if not self._jobs:
                    self._thread = None
                    return
                method, args = self._jobs.popleft()
            try:
                if method == "screenshot_preview":
                    token, path = args
                    if self._screenshot_ready is not None:
                        try:
                            preview = _screenshot_preview(path)
                        except OSError:
                            # 清理相册或移走文件时，缺失预览不影响原记录及文件操作。
                            preview = None
                        if preview is not None:
                            self._screenshot_ready((token, *preview))
                    continue
                if method == "open_artifact":
                    path, folder = args
                    target = Path(path)
                    if not target.is_absolute() or not target.exists():
                        raise ValueError("附件不可用")
                    if folder and target.is_file():
                        target = target.parent
                    self._open_ready(str(target))
                elif method in ("export_text", "write_diagnostics"):
                    path, text = args
                    target = Path(path)
                    if not target.is_absolute():
                        raise ValueError("导出位置必须为绝对路径")
                    if method == "write_diagnostics":
                        target.parent.mkdir(parents=True, exist_ok=True)
                    temporary = ""
                    try:
                        with tempfile.NamedTemporaryFile(
                            mode="w", encoding="utf-8", dir=target.parent, delete=False,
                        ) as output:
                            temporary = output.name
                            output.write(text)
                            output.flush()
                            os.fsync(output.fileno())
                        os.replace(temporary, target)
                        temporary = ""
                        if method == "export_text" and self._exported is not None:
                            self._exported(str(target))
                    finally:
                        if temporary:
                            os.unlink(temporary)
                else:
                    getattr(self.library, method)(*args)
            except (OSError, ValueError, TypeError, RecursionError, OverflowError) as exc:
                # 文件路径和底层异常留在边界内，用户只看到可操作且不泄露设备信息的提示。
                self._report(f"{method}:{type(exc).__name__}")
                if method in _WRITE_METHODS:
                    self._write_error = True
            else:
                if method not in ("open_artifact", "export_text", "write_diagnostics"):
                    self._publish((self.library.records, self.library.presets))

    def close(self, timeout: float = 5.0) -> bool:
        """停止接收写入；由应用收尾线程调用，等待队列排空。"""
        with self._lock:
            self._closed = True
            thread = self._thread
        if thread is not None:
            thread.join(max(0.0, timeout))
        with self._lock:
            return (
                not self._jobs
                and not self._write_error
                and (thread is None or not thread.is_alive())
            )


class RunLibraryController(QObject):
    """主窗口拥有的测试库接口；页面不直接读取用户文件或拥有写入线程。"""

    changed = Signal()
    error = Signal(str)
    exported = Signal(str)
    screenshot_ready = Signal(object)
    _snapshot_ready = Signal(object)
    _write_failed = Signal(str)
    _open_ready = Signal(str)

    def __init__(self, library: RunLibrary, parent: QObject | None = None):
        super().__init__(parent)
        self._records: tuple[RunRecord, ...] = ()
        self._presets: tuple[RunPreset, ...] = ()
        self._snapshot_ready.connect(self._apply_snapshot, Qt.ConnectionType.QueuedConnection)
        self._write_failed.connect(self._report_error, Qt.ConnectionType.QueuedConnection)
        self._open_ready.connect(self._open_local_path, Qt.ConnectionType.QueuedConnection)
        self._queue = _LibraryQueue(
            library,
            alive_signal_emitter(self, "_snapshot_ready"),
            alive_signal_emitter(self, "_write_failed"),
            alive_signal_emitter(self, "_open_ready"),
            alive_signal_emitter(self, "exported"),
            alive_signal_emitter(self, "screenshot_ready"),
        )
        queue = self._queue
        self.destroyed.connect(lambda: queue.close(0))
        self._queue.submit("load")

    @property
    def records(self) -> tuple[RunRecord, ...]:
        return copy.deepcopy(self._records)

    @property
    def records_view(self) -> tuple[RunRecord, ...]:
        """返回只读快照；RunRecord 不可变，列表展示无需逐次深拷贝。"""
        return self._records

    @property
    def presets(self) -> tuple[RunPreset, ...]:
        return copy.deepcopy(self._presets)

    def _apply_snapshot(self, snapshot) -> None:
        self._records, self._presets = snapshot
        self.changed.emit()

    def _report_error(self, _error_type: str) -> None:
        if _error_type.startswith("open_artifact:"):
            self.error.emit(tr("结果文件不可用，可能已被移动或删除，请检查原输出目录。"))
        elif _error_type.startswith("export_text:"):
            self.error.emit(tr("结果导出失败，请检查目标目录权限和可用空间。"))
        elif _error_type.startswith("write_diagnostics:"):
            self.error.emit(tr("应用诊断记录未能保存，请检查用户数据目录权限。"))
        elif _error_type.startswith("load:"):
            self.error.emit(tr("测试记录或方案读取失败，请检查用户数据目录和记录文件；原文件未被修改。"))
        else:
            self.error.emit(
                tr("测试记录或方案未能保存，请检查用户数据目录的可写权限和记录文件；原文件已保留。")
            )

    def _open_local_path(self, path: str) -> None:
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(path)):
            self.error.emit(tr("无法打开结果文件，请检查系统是否安装了对应程序。"))

    def preview_screenshot(self, token: str, path: str) -> None:
        """提交可见卡片的预览请求，结果只交给仍持有相同阅读身份的控件。"""
        self._queue.submit("screenshot_preview", token, path)

    def open_artifact(self, path: str, folder: bool = False) -> None:
        """后台检查单个本地附件；回到 GUI 线程后调用系统关联程序。"""
        self._queue.submit("open_artifact", path, folder)

    def export_text(self, path: str, text: str) -> None:
        """后台原子导出正文；失败时保留目标文件，不改测试结果库。"""
        if not self._queue.submit("export_text", path, text):
            self.error.emit(tr("页面正在关闭，无法导出结果。"))

    def save_diagnostics(self, text: str) -> None:
        """复用后台队列保存有界异常摘要，应用关闭时随测试库一起排空。"""
        self._queue.submit(
            "write_diagnostics",
            str(user_data_root() / "logs" / "application-diagnostics.log"), text,
        )

    def record_run(self, record: RunRecord) -> None:
        """排队写入测试记录；返回前不保证落盘，成功快照经 changed 信号发布。"""
        self._queue.submit("record_run", record)

    def save_preset(self, name: str, kind: str, parameters: dict) -> None:
        """排队保存参数方案；队列关闭后的提交会被拒绝，调用方不能假定已落盘。"""
        self._queue.submit("save_preset", name, kind, parameters)

    def delete_preset(self, preset_id: str) -> None:
        self._queue.submit("delete_preset", preset_id)

    def shutdown(self, timeout: float = 5.0) -> bool:
        """由后台关闭收尾调用；返回 False 表示落盘未结束或发生过保存错误。"""
        return self._queue.close(timeout)
