"""在 Qt 事件循环中推进启动阶段，并管理首帧交接及失败清理。"""

from __future__ import annotations

import logging
import signal
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from time import perf_counter
from typing import TYPE_CHECKING

from PySide6.QtCore import QEvent, QObject, QTimer, Signal

from gui.startup_task import StartupTask

MAIN_PAINT_TIMEOUT_MS = 1500

if TYPE_CHECKING:
    from core.startup_diagnostics import StartupDiagnostics
    from gui.main_frame import MainFrame
    from gui.startup_process import StartupSplashProcess
    from gui.widgets.startup_splash import StartupSplash


class StartupController(QObject):
    """拥有单次启动调度；退出信号只在已建窗口资源收口后交付。

    阶段生成器只在主线程执行，每次推进后返回事件循环。主窗由调用方在创建后立即
    登记，确保后续阶段失败时仍可关闭部分构建的对象；启动图标不拥有业务资源。
    """

    ready = Signal(object)
    failed = Signal(object)
    cancelled = Signal()
    settled = Signal()

    def __init__(
        self, splash: StartupSplash | StartupSplashProcess, parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._splash = splash
        self._window: MainFrame | None = None
        self._steps: Generator[tuple[str, int] | StartupTask, None, None] | None = None
        self._task: StartupTask | None = None
        self._task_started_at = 0.0
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._advance)
        self._handoff_timer = QTimer(self)
        self._handoff_timer.setSingleShot(True)
        self._handoff_timer.timeout.connect(self._finalize_handoff)
        self._paint_timeout = QTimer(self)
        self._paint_timeout.setSingleShot(True)
        self._paint_timeout.timeout.connect(self._on_paint_timeout)
        self._started = False
        self._advancing = False
        self._stopping = False
        self._cleanup_started = False
        self._done = False
        self._waiting_for_paint = False
        self._progress = 0
        self._started_at = perf_counter()
        self._painted_at = self._started_at
        self.error: BaseException | None = None
        self.diagnostics: StartupDiagnostics | None = None
        splash.first_painted.connect(self._begin)
        splash.cancelled.connect(self.cancel)

    @property
    def is_settled(self) -> bool:
        """返回交接或中止清理是否已完成，用于事件循环退出兜底。"""
        return self._done

    def set_window(self, window: MainFrame) -> None:
        """登记本次启动拥有的唯一主窗，早于任何可失败的页面初始化。"""
        if self._window is not None or self._stopping or self._done:
            raise RuntimeError("startup window is already registered or startup has stopped")
        self._window = window

    def start(self, steps: Generator[tuple[str, int] | StartupTask, None, None]) -> None:
        """显示启动图标；首次真实绘制之前不导入或创建重型界面。"""
        if self._steps is not None or self._done:
            raise RuntimeError("startup has already started")
        self._steps = steps
        self._splash.show()

    def _begin(self) -> None:
        if self._started or self._stopping or self._done:
            return
        self._started = True
        self._painted_at = perf_counter()
        if self.diagnostics is not None:
            self.diagnostics.record("splash-painted")
        logging.getLogger(__name__).debug(
            "GUI startup splash painted: elapsed_ms=%.1f",
            (perf_counter() - self._started_at) * 1000,
        )
        self._timer.start(0)

    def _advance(self) -> None:
        if self._stopping or self._done or self._steps is None or self._task is not None:
            return
        started_at = perf_counter()
        self._advancing = True
        try:
            try:
                step = next(self._steps)
            except StopIteration:
                if not self._stopping:
                    if self._window is None:
                        raise RuntimeError("startup finished without a main window")
                    self._waiting_for_paint = True
                    self._window.installEventFilter(self)
                    self._window.show()
                    self._paint_timeout.start(MAIN_PAINT_TIMEOUT_MS)
                return
            if isinstance(step, StartupTask):
                if self._stopping:
                    return
                step.setParent(self)
                self._task = step
                self._task_started_at = perf_counter()
                step.finished.connect(self._task_finished)
                try:
                    step.start_work()
                except BaseException:
                    self._task = None
                    raise
                return
            name, progress = step
            if not self._stopping:
                if self.diagnostics is not None:
                    self.diagnostics.record(name, elapsed_ms=(perf_counter() - started_at) * 1000)
                self._progress = max(self._progress, min(95, progress))
                self._splash.set_progress(self._progress)
                logging.getLogger(__name__).debug(
                    "GUI startup stage: %s elapsed_ms=%.1f total_ms=%.1f",
                    name, (perf_counter() - started_at) * 1000,
                    (perf_counter() - self._started_at) * 1000,
                )
                # 将下一阶段交给下一轮事件循环，留出处理用户取消的机会。
                self._timer.start(0)
        except BaseException as error:
            self._stop(error)
        finally:
            self._advancing = False
            if self._stopping:
                self._abort()

    def _task_finished(self) -> None:
        """后台退出后在 GUI 线程恢复生成器；取消时只进入清理，晚到结果不建窗口。"""
        task, self._task = self._task, None
        if task is None:
            return
        if self.diagnostics is not None:
            self.diagnostics.record(
                task.name, elapsed_ms=(perf_counter() - self._task_started_at) * 1000,
                detail=type(task.error).__name__ if task.error is not None else "completed",
            )
        if self._stopping:
            self._abort()
        else:
            self._timer.start(0)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if watched is self._window and not self._stopping and not self._done:
            if event.type() == QEvent.Type.Paint and self._waiting_for_paint:
                self._waiting_for_paint = False
                # 事件过滤器发生在绘制之前，排队到本次绘制返回后再收起启动画面。
                QTimer.singleShot(0, self, self._handoff)
            elif event.type() == QEvent.Type.Close:
                self.cancel()
        return super().eventFilter(watched, event)

    def _handoff(self) -> None:
        if self._stopping or self._done or self._window is None:
            return
        if self._handoff_timer.isActive():
            return
        if not self._window.isVisible():
            self.cancel()
            return
        self._paint_timeout.stop()
        self._splash.set_progress(100, animate=False)
        # 静态图标无需停留展示完成态，下一轮事件循环交接并复核主窗是否已关闭。
        self._handoff_timer.start(0)

    def _on_paint_timeout(self) -> None:
        """主窗未在预算内绘制时仍完成交接，避免启动窗永久停留。"""
        if self._stopping or self._done or not self._waiting_for_paint:
            return
        self._waiting_for_paint = False
        if self.diagnostics is not None:
            self.diagnostics.record("paint-timeout")
        logging.getLogger(__name__).warning("GUI startup main window paint timed out")
        self._handoff()

    def _finalize_handoff(self) -> None:
        if self._stopping or self._done or self._window is None:
            return
        self._window.removeEventFilter(self)
        self._splash.finish()
        self._done = True
        if self.diagnostics is not None:
            self.diagnostics.record(
                "main-painted", elapsed_ms=(perf_counter() - self._painted_at) * 1000,
            )
        logging.getLogger(__name__).debug(
            "GUI startup main window painted: elapsed_ms=%.1f",
            (perf_counter() - self._started_at) * 1000,
        )
        self.ready.emit(self._window)
        self.settled.emit()

    def cancel(self) -> None:
        """停止调度并收口已建资源；重复取消及交接后的取消均无副作用。"""
        self._stop(None)

    @contextmanager
    def handle_session_interrupts(self) -> Iterator[None]:
        """将默认 SIGINT 交给 GUI 的关闭流程，保留宿主已有的信号处理。"""
        previous = signal.getsignal(signal.SIGINT)
        if previous is not signal.default_int_handler:
            yield
            return

        pending = False

        def mark_pending(_signum, _frame):
            # 信号可落入任意 Python 槽，延后关闭以免打断当前操作或重入 Qt。
            nonlocal pending
            pending = True

        def deliver():
            if pending:
                timer.stop()
                if not self._done:
                    self.cancel()
                elif not self._stopping and self._window is not None:
                    self._window.close()

        # Qt 空闲时可能一直停在原生事件循环，定时回到 Python 才能交付控制台中断。
        timer = QTimer(self)
        timer.timeout.connect(deliver)
        signal.signal(signal.SIGINT, mark_pending)
        try:
            timer.start(200)
            yield
        finally:
            if signal.getsignal(signal.SIGINT) is mark_pending:
                signal.signal(signal.SIGINT, previous)
            timer.stop()
            timer.deleteLater()

    def _stop(self, error: BaseException | None) -> None:
        if self._stopping or self._done:
            return
        self.error = error
        if self.diagnostics is not None:
            self.diagnostics.record(
                "stopping", detail=type(error).__name__ if error else "cancelled",
            )
        self._stopping = True
        self._timer.stop()
        self._handoff_timer.stop()
        self._paint_timeout.stop()
        self._waiting_for_paint = False
        # 取消期间保留启动窗，直到后台任务真正退出并发出 cancelled；
        # 不能先关闭唯一可见窗口，让应用在不可取消 I/O 中后台静默等待。
        if not self._advancing:
            self._abort()

    def _abort(self) -> None:
        if self._cleanup_started:
            return
        if self._task is not None:
            self._task.cancel()
            return
        self._cleanup_started = True
        if self._steps is not None:
            try:
                self._steps.close()
            except BaseException as error:
                # 阶段收尾失败也必须继续释放窗口；原始启动错误优先保留。
                if self.error is None:
                    self.error = error
                logging.getLogger(__name__).error(
                    "GUI startup stage cleanup failed: %s", type(error).__name__,
                )
        if self._window is None:
            self._aborted()
        else:
            self._window.removeEventFilter(self)
            self._window.startup_aborted.connect(self._aborted)
            self._window.abort_startup()

    def _aborted(self) -> None:
        if self._done:
            return
        self._splash.finish()
        self._done = True
        if self.error is not None:
            self.failed.emit(self.error)
        else:
            self.cancelled.emit()
        self.settled.emit()
