"""保存用户操作的结果快照，并把提交身份显式带过异步命令边界。

本模块不拥有 Qt 对象或执行资源。提交与结果归并由 Controller 所在线程调用；
ContextVar 只在同步提交或回调作用域内生效，worker 必须携带独立的 ActionJob。
"""

from __future__ import annotations

import re
import sys
import time
import uuid
from collections import Counter, OrderedDict
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from services.apps.install_batch import InstallBatchOutcome
from services.tasks.operations import OperationState


@dataclass(frozen=True)
class ActionSpec:
    """定义功能的稳定标识、来源分区和呈现方式。"""

    key: str
    section: str
    title: str
    presentation: str = "status"


@dataclass(frozen=True)
class ActionItem:
    """一台目标的一次命令结果；正文与产物不从日志字符串解析。"""

    job_id: str
    target: str
    label: str
    state: str
    detail: str = ""
    artifacts: tuple[str, ...] = ()
    package_file: str = ""


@dataclass(frozen=True)
class ActionResult:
    """跨页面保留的不可变操作快照，设备归属固定在提交时。"""

    request_id: str
    spec: ActionSpec
    targets: tuple[str, ...]
    started_at: float
    state: str = "running"
    items: tuple[ActionItem, ...] = ()
    message: str = ""
    finished_at: float | None = None
    target_names: tuple[str, ...] = ()
    target_labels: tuple[str, ...] = ()
    operation_ids: tuple[str, ...] = ()


def expired_action_results(
    results: Iterable[ActionResult], *, capacity: int, text_budget: int,
    protected: Iterable[str] = (),
) -> tuple[str, ...]:
    """按调用方提供的旧到新顺序淘汰历史，不截断正文或淘汰在途、受保护结果。

    容量覆盖正文和说明的 Python 字符串占用；同一快照内共享的字符串只计一次。
    当前阅读或在途正文可以超过预算，超额时先释放其余已结束历史。
    """
    snapshots = tuple(results)
    protected_ids = frozenset(protected)

    def text_size(result: ActionResult) -> int:
        values = (result.message, *(item.detail for item in result.items))
        return sum(sys.getsizeof(text) for text in {id(value): value for value in values}.values())

    sizes = {result.request_id: text_size(result) for result in snapshots}
    total = sum(sizes.values())
    ended = [result for result in snapshots if result.state != "running"]
    count = len(ended)
    expired = []
    for result in ended:
        if count <= capacity and total <= text_budget:
            break
        if result.request_id in protected_ids:
            continue
        expired.append(result.request_id)
        total -= sizes[result.request_id]
        count -= 1
    return tuple(expired)


@dataclass(frozen=True)
class ActionJob:
    """异步任务携带的请求身份；不引用页面，也不改变原有 operation 信封。"""

    request_id: str
    job_id: str
    target: str
    method: str


@dataclass(frozen=True)
class ActionEnvelope:
    """将原有业务载荷与页面结果身份一起送回 Controller。"""

    payload: Any
    job: ActionJob


@dataclass
class _Request:
    result: ActionResult
    jobs: dict[str, ActionJob] = field(default_factory=dict)
    sealed: bool = False
    install_outcome: InstallBatchOutcome | None = field(default=None, repr=False)


_scope: ContextVar[tuple[ActionResults, str, ActionJob | None] | None] = ContextVar(
    "action_result_scope",
    default=None,
)


def capture_action_job(
    method: str, target: object = "", *, operation_id: str | None = None,
) -> ActionJob | None:
    """登记异步任务及显式操作归属；作用域外的后台查询保持原协议。"""
    scope = _scope.get()
    if scope is None:
        return None
    store, request_id, _job = scope
    return store.add_job(request_id, method, str(target), operation_id=operation_id)


def bind_action_operation(operation_id: str) -> None:
    """在首条进度消息前固定批次归属，避免同次提交短暂出现两张任务卡。"""
    scope = _scope.get()
    if scope is not None:
        store, request_id, _job = scope
        store.bind_operation(request_id, operation_id)


def report_action_message(success: bool, message: str) -> bool:
    """兼容 handler 的语义失败；过程成功消息只更新说明，不生成终态。"""
    scope = _scope.get()
    if scope is not None:
        store, request_id, job = scope
        store.message(request_id, success, message, job)
        return True
    return False


class ActionResults:
    """管理本次应用会话的有界结果；同类在途请求幂等，已结束结果不被晚到消息覆盖。"""

    def __init__(
        self, publish: Callable[[ActionResult], None], *, capacity: int = 80,
        text_budget: int = 32 * 1024 * 1024,
    ):
        self._publish = publish
        self._capacity = max(1, capacity)
        self._text_budget = max(1, text_budget)
        self._requests: OrderedDict[str, _Request] = OrderedDict()
        self._failures: dict[str, str] = {}
        self._messages: dict[str, str] = {}
        self._closed = False
        self._last_completed_request = ""
        self._target_labels: dict[str, str] = {}

    @property
    def closed(self) -> bool:
        """结果准入关闭后保持终态；同步模态选择返回时可据此拒绝续发任务。"""
        return self._closed

    def set_target_labels(self, labels: dict[str, str]) -> None:
        """接收组合根的会话设备名称；只影响后续提交，不改写历史快照。"""
        if not self._closed:
            self._target_labels.update(labels)

    @contextmanager
    def scope(self, request_id: str, job: ActionJob | None = None) -> Iterator[None]:
        """恢复同步回调的归属，使其续发命令仍进入同一次操作。"""
        token = _scope.set((self, request_id, job))
        try:
            yield
        finally:
            _scope.reset(token)

    @contextmanager
    def suppressed(self) -> Iterator[None]:
        """隔离内部维护请求，避免后台刷新被登记成用户动作的子任务。"""
        token = _scope.set(None)
        try:
            yield
        finally:
            _scope.reset(token)

    def run(
        self,
        spec: ActionSpec,
        targets: tuple[str, ...],
        callback: Callable[[], Any],
        *,
        target_names: tuple[str, ...] = (),
        target_labels: tuple[str, ...] = (),
    ) -> Any:
        """先发布运行态，再调用现有提交入口；异常及文件选择取消均有明确终态。"""
        if self._closed:
            return None
        for request in self._requests.values():
            if request.result.state == "running" and request.result.spec.key == spec.key:
                # 同一功能仅允许一批在途目标，避免重复点击与参数编辑争用结果。
                self._publish(request.result)
                return None
        request_id = uuid.uuid4().hex
        unique_targets = tuple(dict.fromkeys(targets))
        names = dict(zip(targets, target_names))
        labels = dict(zip(targets, target_labels))
        result = ActionResult(
            request_id,
            spec,
            unique_targets,
            time.time(),
            target_names=tuple(names.get(target, "") for target in unique_targets),
            target_labels=tuple(labels.get(target) or self._target_labels.get(target, "")
                                for target in unique_targets),
        )
        result = replace(
            result,
            target_names=tuple(self.safe_text(result, name) for name in result.target_names),
        )
        self._requests[request_id] = _Request(result)
        self._publish(result)
        try:
            with self.scope(request_id):
                return callback()
        except Exception as exc:
            self.message(request_id, False, str(exc))
            raise
        finally:
            request = self._requests.get(request_id)
            if request is not None:
                request.sealed = True
                self._settle(request_id)

    def bind_operation(self, request_id: str, operation_id: str) -> None:
        """批次编号和下一次进度或命令登记一起发布，不产生额外重绘。"""
        request = self._requests.get(request_id)
        if request is None or self._closed or request.result.state != "running":
            return
        if operation_id not in request.result.operation_ids:
            request.result = replace(
                request.result, operation_ids=(*request.result.operation_ids, operation_id),
            )

    def add_job(
        self, request_id: str, method: str, target: str, *, operation_id: str | None = None,
    ) -> ActionJob:
        """命令启动前登记目标和已校验的操作身份，供展示层精确合并同一次操作。"""
        request = self._requests[request_id]
        job = ActionJob(request_id, uuid.uuid4().hex, target, method.removesuffix("_async"))
        request.jobs[job.job_id] = job
        if operation_id is not None:
            self.bind_operation(request_id, operation_id)
        self._update(request_id)
        return job

    def accepts(self, job: ActionJob) -> bool:
        """仅接受当前仍在途且身份一致的任务，重复和淘汰结果均拒绝。"""
        request = self._requests.get(job.request_id)
        return bool(
            not self._closed
            and request
            and request.result.state == "running"
            and request.jobs.get(job.job_id) == job
            and all(item.job_id != job.job_id for item in request.result.items)
        )

    def remember_install_outcome(self, job: ActionJob, outcome: InstallBatchOutcome) -> None:
        """只保留已校验、完整收口的安装批次，随原请求淘汰，不在界面快照携带路径。"""
        if not self.accepts(job):
            return
        request = self._requests[job.request_id]
        result = request.result
        snapshot = outcome.snapshot
        if (result.spec.key == "batch_install_apk" and job.method == "install_apk"
                and snapshot.kind == "batch_install"
                and result.operation_ids == (snapshot.operation_id,)
                and snapshot.state in (OperationState.PARTIAL, OperationState.FAILED)
                and not snapshot.cancel_requested
                and len(snapshot.unit_results) == len(outcome.units) == len(request.jobs)
                and all(unit.request.device_id in result.targets for unit in outcome.units)
                and outcome.retryable_units):
            request.install_outcome = outcome

    def _retryable_install(self, request_id: str) -> InstallBatchOutcome | None:
        request = self._requests.get(request_id)
        if self._closed or request is None or request.install_outcome is None:
            return None
        result = request.result
        if result.state not in ("partial", "failed") or any(
            item.result.state == "running" and item.result.spec.key == result.spec.key
            for item in self._requests.values()
        ):
            return None
        failed = Counter(item.target for item in result.items if item.state == "failed")
        units = request.install_outcome.failed_units
        if failed != Counter(unit.request.device_id for unit in units):
            return None
        return request.install_outcome

    def install_retry_labels(self, request_id: str) -> tuple[str, ...]:
        """返回本次确认所需的设备显示名和文件名，不暴露安装路径或原始目标。"""
        outcome = self._retryable_install(request_id)
        if outcome is None:
            return ()
        result = self._requests[request_id].result
        return tuple(
            f"{self.target_label(result, unit.request.device_id)} · "
            f"{self.safe_text(result, Path(unit.request.apk_name).name)}"
            for unit in outcome.retryable_units
        )

    def retry_install(
        self, request_id: str, submit: Callable[[InstallBatchOutcome], str | None],
    ) -> str | None:
        """确认后重验身份，先消费旧入口再发布子请求，避免同步回调或重复点击重发。"""
        outcome = self._retryable_install(request_id)
        if outcome is None:
            return None
        request = self._requests[request_id]
        result = request.result
        targets = tuple(dict.fromkeys(unit.request.device_id for unit in outcome.retryable_units))
        request.install_outcome = None
        return self.run(
            replace(result.spec, title="重试安装"), targets, lambda: submit(outcome),
            target_labels=tuple(self.target_label(result, target) for target in targets),
        )

    def message(
        self,
        request_id: str,
        success: bool,
        message: str,
        job: ActionJob | None = None,
    ) -> None:
        """更新可读说明；只记语义失败，不从成功文案判断任务完成。"""
        request = self._requests.get(request_id)
        if request is None or request.result.state != "running" or self._closed:
            return
        text = self.safe_text(request.result, message)
        if not success:
            self._failures[job.job_id if job else request_id] = text
        if job is not None:
            self._messages[job.job_id] = text
        request.result = replace(request.result, message=text)
        self._publish(request.result)

    def complete(self, job: ActionJob, payload: Any) -> None:
        """合并 handler 已处理的原始载荷，保留正文；最终状态等待全部续发任务结束。"""
        if not self.accepts(job):
            return
        request = self._requests[job.request_id]
        data = payload if isinstance(payload, dict) else {"output": payload, "success": True}
        failed = self._failures.pop(job.job_id, "")
        if data.get("_validated_unit"):
            # 已有 Operation 协议是单元终态的事实来源，批次摘要不能改写最后一个单元。
            failed = ""
        successful = bool(data.get("success", False))
        state = (
            "cancelled"
            if data.get("cancelled")
            else "succeeded"
            if successful and not failed
            else "failed"
        )
        label = self.target_label(request.result, job.target)
        detail = self._detail(request.result, data, failed)
        message = self._messages.pop(job.job_id, "")
        if not detail and not data.get("_validated_unit"):
            detail = message
        artifact_keys = (
            "bugreport_path",
            "log_path",
            "local_path",
            "screenshot_path",
            "artifact_path",
            "monkey_log",
            "logcat_log",
        )
        artifacts = tuple(
            dict.fromkeys(
                (
                    *(str(data[key]) for key in artifact_keys if successful and data.get(key)),
                    *map(str, data.get("available_artifacts", ())),
                )
            )
        )
        package_file = ""
        if (job.method == "install_apk" and data.get("_validated_unit")
                and isinstance(data.get("apk_name"), str)):
            package_file = self.safe_text(request.result, Path(data["apk_name"]).name)
        item = ActionItem(job.job_id, job.target, label, state, detail, artifacts, package_file)
        request.result = replace(request.result, items=(*request.result.items, item))
        self._settle(job.request_id)

    def progress(self, job: ActionJob, message: str) -> None:
        """主线程接收 worker 的阶段消息；旧任务进度不能复活已结束结果。"""
        if self.accepts(job):
            self.message(job.request_id, True, message, job)

    def _detail(self, result: ActionResult, data: dict, failure: str) -> str:
        fields = (
            "output",
            "error",
            "current_focus",
            "resumed_activity",
            "package_name",
            "packages",
            "duration",
            "seed",
            "cleanup_error",
        )
        pieces = [failure] if failure else []
        for key in fields:
            value = data.get(key)
            if value is None or value == "":
                continue
            text = "\n".join(map(str, value)) if isinstance(value, list) else str(value)
            if key not in ("output", "error"):
                text = f"{key}: {text}"
            if text not in pieces:
                pieces.append(text)
        if not pieces and data.get("message"):
            pieces.append(str(data["message"]))
        return self.safe_text(result, "\n\n".join(pieces))

    @staticmethod
    def target_label(result: ActionResult, target: str) -> str:
        """优先使用提交时的全局显示标签；兼容未提供显示上下文的后台结果。"""
        if target in result.targets:
            index = result.targets.index(target)
            if index < len(result.target_labels) and result.target_labels[index]:
                return result.target_labels[index]
            return f"设备 {index + 1}"
        return "本机" if not target or not result.targets else "设备"

    @staticmethod
    def target_outcomes(result: ActionResult) -> dict[str, int]:
        """终态按设备汇总；同一设备多个命令只计一次，有任一失败即归为失败设备。"""
        counts = {"succeeded": 0, "failed": 0, "cancelled": 0}
        for target in result.targets:
            states = {item.state for item in result.items if item.target == target}
            if "failed" in states or (not states and result.state == "failed"):
                state = "failed"
            elif "cancelled" in states or not states:
                state = "cancelled"
            else:
                state = "succeeded"
            counts[state] += 1
        return counts

    @classmethod
    def safe_text(cls, result: ActionResult, text: str) -> str:
        """在显示边界替换本次真实目标，文件产物通过独立控件提供入口。"""
        for target in sorted(result.targets, key=len, reverse=True):
            if target:
                text = text.replace(target, cls.target_label(result, target))
        return text

    def _settle(self, request_id: str) -> None:
        request = self._requests[request_id]
        if request.sealed and len(request.result.items) == len(request.jobs):
            states = {item.state for item in request.result.items}
            if request_id in self._failures:
                states.add("failed")
            state = (
                "cancelled"
                if not states or states == {"cancelled"}
                else "succeeded"
                if states == {"succeeded"}
                else "partial"
                if "succeeded" in states
                else "failed"
            )
            request.result = replace(request.result, state=state, finished_at=time.time())
            # 完成顺序独立于启动顺序和墙钟精度，长任务的刚完成结果不会优先被淘汰。
            self._requests.move_to_end(request_id)
            self._last_completed_request = request_id
            self._failures.pop(request_id, None)
        self._update(request_id)
        self._prune_history()

    def _prune_history(self) -> None:
        """保留最新完成结果及全部在途结果，按条数和正文容量共同裁剪更早历史。"""
        snapshots = tuple(request.result for request in self._requests.values())
        for request_id in expired_action_results(
            snapshots, capacity=self._capacity, text_budget=self._text_budget,
            protected=(self._last_completed_request,),
        ):
            del self._requests[request_id]

    def _update(self, request_id: str) -> None:
        if not self._closed:
            self._publish(self._requests[request_id].result)

    def recent(self, section: str | None = None) -> tuple[ActionResult, ...]:
        """按最近提交或完成顺序读取快照；独立页面说明更新也进入最新位置。"""
        return tuple(
            request.result
            for request in reversed(self._requests.values())
            if section is None or request.result.spec.section == section
        )

    def record_note(
        self, spec: ActionSpec, targets: tuple[str, ...], message: str, level: str,
        *, target_labels: tuple[str, ...] = (),
    ) -> ActionResult | None:
        """独立页面的过程说明按来源汇集，不从文案推断任务成功或创建执行资源。"""
        if self._closed:
            return None
        request = next(
            (entry for entry in self._requests.values()
             if entry.result.spec.key == spec.key and entry.result.targets == targets), None,
        )
        if request is None:
            result = ActionResult(
                uuid.uuid4().hex, spec, targets, time.time(), state="recorded",
                target_labels=target_labels,
            )
            request = _Request(result, sealed=True)
            self._requests[result.request_id] = request
        result = request.result
        state = {"success": "succeeded", "error": "failed", "warning": "warning"}.get(
            level, "recorded",
        )
        text = self.safe_text(result, message)
        item = ActionItem(uuid.uuid4().hex, targets[0] if targets else "", spec.title,
                          state, text[:64000])
        request.result = replace(result, items=(*result.items[-199:], item),
                                 message=text[:200], finished_at=time.time())
        self._requests.move_to_end(result.request_id)
        self._last_completed_request = result.request_id
        self._update(result.request_id)
        self._prune_history()
        return request.result

    def close(self) -> None:
        """封闭结果准入并释放正文；实际任务仍由已有 supervisor 停止。"""
        self._closed = True
        self._requests.clear()
        self._failures.clear()
        self._messages.clear()
        self._target_labels.clear()
        self._last_completed_request = ""


def artifact_name(path: str) -> str:
    """展示产物文件名，避免在摘要中暴露不必要的本机绝对路径。"""
    return Path(path).name or path


def task_artifact_name(result: ActionResult, path: str) -> str:
    """截图文件名前缀含设备标识，卡片仅展示时间和同秒序号，打开时仍使用原路径。"""
    name = artifact_name(path)
    if result.spec.key == "take_screenshot":
        match = re.fullmatch(r".+_(\d{8}_\d{6}(?:_\d+)?\.png)", name)
        if match:
            return match.group(1)
        return ActionResults.safe_text(result, name)
    return name
