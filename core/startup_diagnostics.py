"""缓冲启动耗时和状态；界面就绪后转交日志，早期失败独立原子落盘。"""

from __future__ import annotations

import faulthandler
import logging
import sys
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from time import perf_counter
from traceback import walk_tb

from core.diagnostics import DiagnosticJournal, redact_diagnostic

_ui_sink: Callable[[str], None] | None = None


def _windows_source() -> bool:
    return sys.platform == "win32" and not getattr(sys, "frozen", False)


def record_ui_phase(event: str, *, request: int = 0, count: int = 0) -> None:
    """仅传固定阶段名和数值，不记录设备、包名、命令参数或异常正文。"""
    sink = _ui_sink
    if sink is not None:
        sink(f"{event} request={request} count={count}")


def record_ui_runtime() -> None:
    """在 QApplication 创建后记录实际载入的绑定版本，不额外导入 GUI 或输出安装路径。"""
    sink = _ui_sink
    if sink is not None:
        names = ("PySide6", "PySide6.QtCore", "shiboken6", "qfluentwidgets")
        versions = (
            f"{name}={getattr(sys.modules[name], '__version__', 'unknown')}"
            for name in names if name in sys.modules
        )
        sink("gui.runtime " + " ".join(versions))


@contextmanager
def windows_ui_diagnostics() -> Iterator[None]:
    """Windows 源码 GUI 异常时保留最后的操作阶段，正常退出仅清理本次临时文件。"""
    global _ui_sink
    if not _windows_source() or _ui_sink is not None:
        yield
        return
    from utils.user_data import user_data_root

    try:
        folder = user_data_root() / "logs"
        folder.mkdir(parents=True, exist_ok=True)
        stream = tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", buffering=1, prefix="windows-ui-", suffix=".log",
            dir=folder, delete=False,
        )
    except OSError as error:
        logging.getLogger(__name__).warning("界面诊断不可写 error=%s", type(error).__name__)
        yield
        return

    previous = sys.excepthook
    started = perf_counter()
    clean_exit = False
    slot_error = False
    owns_handler = False

    def write(message: str) -> None:
        global _ui_sink
        try:
            stream.write(f"{(perf_counter() - started) * 1000:.1f}ms {message}\n")
        except (OSError, ValueError):
            # 磁盘异常或退出时的迟到通知不能阻止应用操作及原有异常处理。
            _ui_sink = None

    def hook(kind, error, tb) -> None:
        nonlocal slot_error
        slot_error = True
        write(f"uncaught {kind.__name__}")
        for frame, line in walk_tb(tb):
            write(f"  {Path(frame.f_code.co_filename).name}:{line} {frame.f_code.co_name}")
        previous(kind, error, tb)

    try:
        if not faulthandler.is_enabled():
            try:
                faulthandler.enable(file=stream, all_threads=True)
                owns_handler = True
            except (OSError, RuntimeError, ValueError) as error:
                write(f"faulthandler unavailable {type(error).__name__}")
        sys.excepthook = hook
        _ui_sink = write
        write(f"gui.start python={sys.version.split()[0]} fault_log={int(owns_handler)}")
        yield
        clean_exit = not slot_error
    finally:
        _ui_sink = None
        if sys.excepthook is hook:
            sys.excepthook = previous
        if owns_handler:
            faulthandler.disable()
        try:
            stream.close()
            if clean_exit:
                Path(stream.name).unlink(missing_ok=True)
        except OSError as error:
            logging.getLogger(__name__).warning("界面诊断清理失败 error=%s", type(error).__name__)


class StartupDiagnostics:
    """由 GUI 启动线程持有；最多保留 200 条脱敏记录，不拥有后台资源。"""

    def __init__(self, *, started_at: float | None = None) -> None:
        self.started_at = perf_counter() if started_at is None else started_at
        self._journal = DiagnosticJournal()
        self._sink: Callable[[str], None] | None = None

    def record(self, event: str, *, detail: str = "", elapsed_ms: float | None = None) -> None:
        """接收阶段名、错误类型及耗时；不传入设备标识或原始异常正文。"""
        message = f"startup {event} total_ms={(perf_counter() - self.started_at) * 1000:.1f}"
        if elapsed_ms is not None:
            message += f" elapsed_ms={elapsed_ms:.1f}"
        if detail:
            message += f" {detail}"
        message = redact_diagnostic(message)
        self._journal.accept(
            [(datetime.now().strftime("%H:%M:%S"), "INFO", message)], include_info=True,
        )
        if self._sink is not None:
            self._sink(message)

    def bind(self, sink: Callable[[str], None]) -> None:
        """日志服务在所属线程就绪后仅转交一次；后续记录直接交给同一接收器。"""
        if self._sink is not None:
            raise RuntimeError("startup diagnostics already bound")
        self._sink = sink
        for _timestamp, _level, message in self._journal.entries:
            sink(message)

    def text(self) -> str:
        """返回本次启动的有界脱敏摘要。"""
        return self._journal.text()

    def save_failure(self, path: Path | None = None) -> None:
        """退出事件循环后保存最近失败；不依赖主窗、日志线程或安装目录可写。"""
        from utils.atomic_text import atomic_write_text
        from utils.user_data import user_data_root

        target = path if path is not None else user_data_root() / "logs" / "startup-diagnostics.log"
        atomic_write_text(str(target), self.text() + "\n")
