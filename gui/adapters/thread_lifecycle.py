"""Qt 线程退出确认。资源所有者仍负责停止业务、清理进程和释放对象。"""

from PySide6.QtCore import QThread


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
