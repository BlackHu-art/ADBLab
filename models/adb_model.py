"""提供异步命令装饰器和 ADB 模型基类。

本模块不导入同级功能模型。adb_device、adb_app 和 adb_testing 等模块分别继承
ADBModelCore，再由控制器独立组合使用，从而避免循环依赖。
"""

import threading
import uuid
from collections.abc import Callable
from functools import wraps
from typing import Any, TypeVar, overload

from PySide6.QtCore import QCoreApplication, QObject, QRunnable, QThread, QThreadPool, Signal

from core.exec import CommandRunner, command_outcome
from core.perf_trace import attach_perf, build_async_perf, perf_counter
from services.tasks.action_results import ActionEnvelope, capture_action_job
from services.tasks.envelope import OperationMetadata, attach_operation_metadata
from services.tasks.operations import OperationUnitGate


def app_write_result(result: dict) -> dict:
    """写入后没有收到确认时保留原诊断并禁止重放，排队超时则确定没有执行。"""
    if result.get("result_unknown", result.get("timed_out")):
        source = (
            "设备命令超时，结果待确认。请先检查设备状态，再决定是否重试。"
            if result.get("timed_out")
            else "设备命令结果待确认。请先检查设备状态，再决定是否重试。"
        )
        notice = QCoreApplication.translate("ADBLab", source)
        result["result_unknown"] = True
        result["error"] = f"{notice}\n{result.get('error', '')}".strip()
    return result


def _model_is_shutting_down(model) -> bool:
    """兼容轻量测试替身，并统一读取 model 的终态准入栅栏。"""

    probe = getattr(model, "is_shutting_down", None)
    return bool(probe()) if callable(probe) else False


def _shutdown_cancelled_result() -> dict[str, object]:
    """返回仍可进入既有结果 envelope 的终态取消结果。"""

    return {
        "success": False,
        "cancelled": True,
        "error": "Model is shutting down",
    }


class CommandTask(QRunnable):
    """把单个 @async_command 调用包装成 QRunnable，跨线程执行后回发 command_finished。"""

    def __init__(self, model, method_ref, queued_at, metadata, *args, **kwargs):
        super().__init__()
        self.model = model
        self.method_ref = method_ref
        self.queued_at = queued_at
        self.metadata = metadata
        self.result_context = dict(kwargs.pop("_result_context", {}) or {})
        self.gate: OperationUnitGate | None = kwargs.pop("_unit_gate", None)
        operation_id = metadata.operation_id if metadata is not None else None
        if self.gate is not None:
            operation_id = self.gate.operation_id
        self.action_job = capture_action_job(
            method_ref.__name__, args[0] if args else "", operation_id=operation_id,
        )
        self.args = args
        self.kwargs = kwargs
        if self.action_job is not None and callable(kwargs.get("callback")):
            self.kwargs = dict(kwargs)
            self._original_callback = kwargs["callback"]
            self._last_progress_at = 0.0
            self.kwargs["callback"] = self._report_progress

    def _report_progress(self, message: str) -> None:
        """把阶段说明限频投递到模型所属线程，worker 不访问结果存储或控件。"""
        self._original_callback(message)
        now = perf_counter()
        if now - self._last_progress_at >= 0.2:
            self._last_progress_at = now
            self.model.action_progress.emit(self.action_job, str(message))

    def run(self):
        import shiboken6

        started_at = perf_counter()
        if _model_is_shutting_down(self.model):
            result = _shutdown_cancelled_result()
        elif self.gate is not None and not self.gate.try_start():
            # 尚未开始的单元仍要交付带原始身份的终态，不能直接丢弃线程池任务。
            result = {
                "success": False, "cancelled": True,
                "error": QCoreApplication.translate("ADBLab", "操作已取消"),
            }
        else:
            try:
                result = self.method_ref(self.model, *self.args, **self.kwargs)
            except Exception as e:
                result = {"success": False, "error": str(e)}
        finished_at = perf_counter()
        perf = build_async_perf(
            self.method_ref.__name__, self.queued_at, started_at, finished_at
        )
        result = self.attach_result_context(result)
        result = attach_operation_metadata(attach_perf(result, perf), self.metadata)
        if self.action_job is not None:
            result = ActionEnvelope(result, self.action_job)
        try:
            if not shiboken6.isValid(self.model):
                return
            self.model.command_finished.emit(self.method_ref.__name__, result)
        except RuntimeError:
            pass  # 结果投递期间 Qt 对象可能已经由 C++ 侧删除。

    def attach_result_context(self, result):
        """固定普通批次的请求身份；有独立信封的安装命令保留返回身份供控制器校验。"""
        if not self.result_context:
            return result
        if not isinstance(result, dict):
            result = {"success": False, "error": "Invalid command result"}
        if self.gate is not None and self.metadata is not None:
            # 安装协议必须能识别设备或文件不匹配；仅为框架生成的失败/取消补充身份。
            if not result.get("success"):
                return {**self.result_context, **result}
            return result
        return {**result, **self.result_context}


_F = TypeVar("_F", bound=Callable[..., Any])


@overload
def async_command(
    method: _F, *, long_running: bool = False, pool_attribute: str | None = None,
) -> _F: ...


@overload
def async_command(
    method: None = None, *, long_running: bool = False, pool_attribute: str | None = None,
) -> Callable[[_F], _F]: ...


def async_command(
    method=None, *, long_running: bool = False, pool_attribute: str | None = None,
) -> Any:
    """将同步方法提交到 QThreadPool，并通过信号发送标准化结果。

    long_running=True 时提交到专用长任务池，避免长任务占满全局池导致短命令饥饿。
    pool_attribute 可指定模型拥有的独立线程池；模型必须将其纳入关闭等待。
    内部可选参数 _result_context 冻结请求身份并附加到每条终态，不传给业务方法。
    _unit_gate 仅由批次拥有者提供，工作线程在命令开始前验证原批次与取消意图。
    """

    if method is None:
        return lambda m: async_command(
            m, long_running=long_running, pool_attribute=pool_attribute,
        )

    @wraps(method)
    def wrapper(self, *args, **kwargs):
        if _model_is_shutting_down(self) and not kwargs.get("_result_context"):
            return
        queued_at = perf_counter()
        operation_id = kwargs.pop("_operation_id", None)
        operation_kind = kwargs.pop("_operation_kind", None)
        operation_unit_id = kwargs.pop("_operation_unit_id", None)
        operation_task_id = kwargs.pop("_operation_task_id", None)
        operation_target_id = kwargs.pop("_operation_target_id", None)
        expected_artifact_path = kwargs.pop("_operation_expected_artifact_path", None)
        operation_owner_token = kwargs.pop("_operation_owner_token", None)
        operation_generation_token = kwargs.pop("_operation_generation_token", None)
        metadata = None
        if operation_id is not None:
            method_name = method.__name__.removesuffix("_async")
            metadata = OperationMetadata(
                version=1,
                operation_id=operation_id,
                operation_kind=operation_kind or method_name,
                method_name=method_name,
                task_id=operation_task_id or str(uuid.uuid4()),
                unit_id=operation_unit_id,
                target_id=operation_target_id,
                expected_artifact_path=expected_artifact_path,
                owner_token=operation_owner_token,
                generation_token=operation_generation_token,
            )

        task = CommandTask(
            self,
            method,
            queued_at,
            metadata,
            *args,
            **kwargs,
        )
        if _model_is_shutting_down(self):
            # 已登记的请求仍须收到取消终态，避免调用方永久保留活动批次。
            task.run()
            return
        try:
            pool = (
                getattr(self, pool_attribute) if pool_attribute is not None
                else self.long_pool if long_running else self.thread_pool
            )
            pool.start(task)
        except Exception as exc:
            payload = attach_operation_metadata(
                task.attach_result_context(
                    {"success": False, "error": f"任务提交失败：{type(exc).__name__}"},
                ), metadata,
            )
            if task.action_job is not None:
                payload = ActionEnvelope(payload, task.action_job)
            self.command_finished.emit(method.__name__, payload)
            raise

    return wrapper


class ADBModelCore(QObject):
    """提供信号、线程池和命令执行等共享基础设施。

    每个功能模型均独立继承该类，并拥有自己的 command_finished 信号及线程池入口。
    """

    command_finished = Signal(str, object)  # 参数依次为方法名和执行结果。
    action_progress = Signal(object, str)

    def __init__(self):
        super().__init__()
        self._shutdown_started = threading.Event()
        self.thread_pool = QThreadPool.globalInstance()
        self.long_pool = QThreadPool()
        self.long_pool.setMaxThreadCount(max(2, QThread.idealThreadCount() // 2))

    def begin_shutdown(self) -> None:
        """永久关闭异步命令准入；model 实例进入终态后不得复用。"""

        self._shutdown_started.set()

    def is_shutting_down(self) -> bool:
        """返回终态准入栅栏是否已经关闭。"""

        return self._shutdown_started.is_set()

    def wait_for_commands(self) -> None:
        """由后台关闭线程等待已提交任务释放；GUI 主线程不得调用此阻塞边界。"""
        for pool in (self.thread_pool, self.long_pool):
            wait = getattr(pool, "waitForDone", None)
            if callable(wait):
                wait()

    def _run_readonly(
        self, cmd: list, timeout: float = 30, shell: bool = False, *,
        cancelled: Callable[[], bool] | None = None, **extra,
    ) -> dict:
        """只读查询共享调用方和模型关闭信号；写操作必须保留独立的取消契约。"""
        return self._run(
            cmd, timeout=timeout, shell=shell,
            cancelled=lambda: self.is_shutting_down() or bool(cancelled and cancelled()),
            **extra,
        )

    @classmethod
    def _run(
        cls, cmd: list, timeout: float = 30, shell: bool = False, *,
        native_only: bool = False, cancelled: Callable[[], bool] | None = None,
        cancel_before_start: Callable[[], bool] | None = None, **extra,
    ) -> dict:
        """执行命令，返回 {"success": True, ...} 或 {"success": False, "error": ...}。

        extra 关键字参数会合并到返回字典（如 device_ip、package 等）。
        全项目 @async_command 方法的统一入口。shell=False 时仍由设备端 sh 二次解释，动态值需 quote。
        """
        options = {}
        if native_only:
            options["native_only"] = True
        if cancelled is not None:
            options["cancelled"] = cancelled
        if cancel_before_start is not None:
            options["cancel_before_start"] = cancel_before_start
        r = CommandRunner.run(cmd, timeout=timeout, shell=shell, **options)
        if r.success:
            if isinstance(stderr := getattr(r, "reply_stderr", None), str):
                extra["_reply_stderr"] = stderr
            return {"success": True, "output": r.output, **extra}
        if r.stale:
            return {"success": False, "stale": True, "error": r.error, **extra}
        outcome = command_outcome(r)
        if outcome == "cancelled":
            return {"success": False, "cancelled": True, "error": r.error, **extra}
        if outcome == "timed_out":
            return {
                "success": False, "timed_out": True, "error": r.error,
                "result_unknown": getattr(r, "result_unknown", None) is not False, **extra,
            }
        if getattr(r, "result_unknown", False) is True:
            # 只有执行层的固定清理和传输诊断进入未知分支；设备返回的原始错误保持原文。
            message = QCoreApplication.translate("ADBLab", r.error)
            return {"success": False, "result_unknown": True, "error": message, **extra}
        return {"success": False, "error": r.error, **extra}
