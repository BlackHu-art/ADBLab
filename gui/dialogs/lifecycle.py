"""提供 UI 信号断开、对象存活检查和 worker 清理辅助能力。"""

from __future__ import annotations

import time
import warnings
import weakref
from collections.abc import Callable
from typing import Any

from PySide6.QtCore import QPoint, QRect, QSize, QThread, QTimer
from PySide6.QtWidgets import QWidget
from shiboken6 import isValid

from gui.adapters.thread_lifecycle import thread_active, thread_joined

_FIT_ORIGINAL_MINIMUM_PROPERTY = "_adblab_fit_original_minimum"
_FIT_ORIGINAL_SIZE_PROPERTY = "_adblab_fit_original_size"
_FIT_WAS_CLAMPED_PROPERTY = "_adblab_fit_was_clamped"


def fit_secondary_window_to_owner_screen(
    dialog: QWidget,
    owner: QWidget,
    *,
    margin: int = 24,
    minimum_floor: QSize = QSize(640, 420),
) -> None:
    """把二级窗口尺寸和位置限制在主窗口所在屏幕的可用区域内。"""

    try:
        screen = owner.screen()
        available = screen.availableGeometry() if screen is not None else QRect()
    except RuntimeError:
        available = QRect()
    if not available.isValid():
        return

    usable_width = max(1, available.width() - max(0, margin))
    usable_height = max(1, available.height() - max(0, margin))
    requested_minimum = dialog.property(_FIT_ORIGINAL_MINIMUM_PROPERTY)
    original_size = dialog.property(_FIT_ORIGINAL_SIZE_PROPERTY)
    if not isinstance(requested_minimum, QSize):
        requested_minimum = QSize(dialog.minimumSize())
        dialog.setProperty(_FIT_ORIGINAL_MINIMUM_PROPERTY, requested_minimum)
    if not isinstance(original_size, QSize):
        original_size = QSize(dialog.size())
        dialog.setProperty(_FIT_ORIGINAL_SIZE_PROPERTY, original_size)
    was_clamped = bool(dialog.property(_FIT_WAS_CLAMPED_PROPERTY))
    requested_minimum_width = requested_minimum.width() or minimum_floor.width()
    requested_minimum_height = requested_minimum.height() or minimum_floor.height()
    effective_minimum = QSize(
        min(usable_width, requested_minimum_width),
        min(usable_height, requested_minimum_height),
    )
    dialog.setMinimumSize(effective_minimum)

    current = original_size if was_clamped else dialog.size()
    desired = QSize(
        min(usable_width, max(effective_minimum.width(), current.width())),
        min(usable_height, max(effective_minimum.height(), current.height())),
    )
    dialog.resize(desired)
    dialog.setProperty(
        _FIT_WAS_CLAMPED_PROPERTY,
        desired.width() < current.width() or desired.height() < current.height(),
    )

    target = QRect(QPoint(), desired)
    try:
        target.moveCenter(owner.frameGeometry().center())
    except RuntimeError:
        target.moveCenter(available.center())
    maximum_left = available.right() - target.width() + 1
    maximum_top = available.bottom() - target.height() + 1
    target.moveLeft(max(available.left(), min(target.left(), maximum_left)))
    target.moveTop(max(available.top(), min(target.top(), maximum_top)))
    dialog.move(target.topLeft())


def is_qobject_alive(obj: Any) -> bool:
    if obj is None:
        return False
    try:
        return bool(isValid(obj))
    except RuntimeError:
        return False
    except TypeError:
        return obj is not None


def safe_disconnect(signal: Any, handler: Callable | None = None) -> None:
    """幂等断开信号；接收者已销毁、从未连接或已断开时静默返回。

    清理路径可能在 Qt 对象析构后重复调用，不得因此抛出异常。
    """
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            if handler is None:
                signal.disconnect()
            else:
                signal.disconnect(handler)
    except (TypeError, ValueError, RuntimeError, SystemError):
        pass


def alive_callback(obj: Any, method_name: str, *args: Any, **kwargs: Any) -> Callable:
    obj_ref = weakref.ref(obj)

    def _callback(*_signal_args: Any) -> None:
        target = obj_ref()
        if not is_qobject_alive(target):
            return
        getattr(target, method_name)(*args, **kwargs)

    return _callback


def alive_forwarding_callback(obj: Any, method_name: str) -> Callable:
    """仅在 QObject 存活时把信号参数原样转发给指定方法。"""

    obj_ref = weakref.ref(obj)

    def _callback(*signal_args: Any, **signal_kwargs: Any) -> None:
        target = obj_ref()
        if not is_qobject_alive(target):
            return
        getattr(target, method_name)(*signal_args, **signal_kwargs)

    return _callback


def alive_signal_emitter(obj: Any, signal_name: str, *prefix_args: Any) -> Callable:
    """创建不持有窗口强引用的安全 Qt 信号发射回调。"""

    obj_ref = weakref.ref(obj)

    def _callback(*signal_args: Any) -> None:
        target = obj_ref()
        if not is_qobject_alive(target):
            return
        getattr(target, signal_name).emit(*prefix_args, *signal_args)

    return _callback


def defer_worker_release(owner, worker: QThread) -> bool:
    """主线程延后清退尚未完成原生收尾的 worker，销毁页面时自动取消回调。"""
    if not isinstance(worker, QThread) or thread_joined(worker):
        return False
    QTimer.singleShot(20, owner, alive_callback(owner, "_prune_worker", worker))
    return True


class QThreadGroupShutdownTask:
    """将一组已捕获的 QThread 适配为应用资源监督协议。"""

    def __init__(self, threads: list[QThread]) -> None:
        self.threads = list(threads)

    @staticmethod
    def _running(thread: QThread) -> bool:
        return thread_active(thread)

    def request_stop(self) -> None:
        for thread in self.threads:
            if not self._running(thread):
                continue
            try:
                abort = getattr(thread, "abort", None)
                if callable(abort):
                    abort()
                else:
                    thread.requestInterruption()
            except RuntimeError:
                continue

    def wait(self, timeout: float) -> bool:
        """在同一个总预算内依次等待组内线程 join。

        返回 False 表示仍有线程存活，调用方必须保留 residual，不能当作资源已释放。
        """
        final_end = time.monotonic() + max(0.0, float(timeout))
        for thread in self.threads:
            if self._running(thread):
                remaining_ms = max(0, int((final_end - time.monotonic()) * 1000))
                try:
                    thread.wait(remaining_ms)
                except RuntimeError:
                    continue
        return not self.is_running()

    def is_running(self) -> bool:
        return any(self._running(thread) for thread in self.threads)
