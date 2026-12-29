"""Qt 线程退出确认。资源所有者仍负责停止业务、清理进程和释放对象。"""

import logging
from collections.abc import Callable

from PySide6.QtCore import QObject, QThread, QTimer
from shiboken6 import isValid


def start_checked(
    owner: QObject, worker: QThread, failed: Callable[[], None], *, check_delay_ms: int = 0,
) -> None:
    """只回收从未启动的实例。已运行或快速结束的任务继续由原有完成信号和退出屏障处理。"""
    def never_started() -> bool:
        return (
            isValid(worker) and not worker.isRunning()
            and not getattr(worker, "isFinished", lambda: False)()
        )

    def verify() -> None:
        if never_started():
            failed()

    try:
        worker.start()
    except (OSError, RuntimeError, ValueError, TypeError, MemoryError) as error:
        logging.getLogger(__name__).warning(
            "线程启动异常 worker=%s error=%s", type(worker).__name__, type(error).__name__,
        )
        verify()
    else:
        # Qt 在系统拒绝创建线程时也可能仅打印警告。给已排队的快速完成通知留一轮。
        if isinstance(worker, QThread) and never_started():
            QTimer.singleShot(check_delay_ms, owner, verify)


def thread_joined(worker) -> bool:
    """非阻塞确认原生收尾完成。无等待接口的同步适配器没有原生线程。"""
    wait = getattr(worker, "wait", None)
    try:
        return not callable(wait) or bool(wait(0))
    except RuntimeError:
        # Qt 已销毁包装对象时，原生线程不再由它持有。
        return True


def thread_active(worker: QThread) -> bool:
    """finished 与实际退出存在时间差，期间仍须保留所有权。"""
    try:
        return worker.isRunning() or not thread_joined(worker)
    except RuntimeError:
        return False
