"""协调截图的操作身份、产物交付和终态通知。"""

from __future__ import annotations

from collections import Counter
from datetime import datetime
from typing import Any, cast

from PySide6.QtCore import QCoreApplication, QTimer

from controllers._base import _ADBControllerBase
from controllers.signals import ADBControllerSignals
from core.log_service import LogService
from models.adb_testing import ADBTesting
from services.screenshot import ScreenshotBatch, ScreenshotDestination, ScreenshotNames
from services.tasks.envelope import OperationMetadata
from services.tasks.operations import (
    OperationArtifact,
    OperationSnapshot,
    OperationState,
    OperationUnitResult,
)
from utils.adb_artifacts import PUBLISH_CONFLICT, PUBLISH_UNAVAILABLE


class ADBScreenshotMixin(_ADBControllerBase):
    """协调截图身份校验、产物交付与取消终态。"""

    # 以下属性由 _ADBControllerBase 提供。
    testing_model: ADBTesting
    signals: ADBControllerSignals
    log_service: LogService

    _operation_handlers = {
        "take_screenshot": "_process_screenshot_operation_result",
    }

    def take_screenshot(self, devices: list) -> str | None:
        """提交时冻结配置并为每台去重目标登记单元身份，不在界面访问输出盘。

        成功产物先登记 artifact 再记录单元终态；取消或晚到结果不得发布截图，只有同一
        generation 的结果能完成该批次。无目标时返回 None；目录准备失败随单元结果交付。
        """
        valid = tuple(dict.fromkeys(device for device in devices if device))
        if not valid:
            self._emit_operation("screenshot", False, "⚠️ No devices selected")
            return None
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        names = getattr(self, "_screenshot_names", None)
        if names is None or names.timestamp != timestamp:
            names = self._screenshot_names = ScreenshotNames(timestamp)
        batch = ScreenshotBatch(self._settings.get("save_directory", ""), names)
        operation_id = self._generate_operation_id()
        tasks = [
            ScreenshotDestination(batch, device, self._generate_operation_id()) for device in valid
        ]
        operation = self.operation_manager.begin(
            "screenshot",
            operation_id=operation_id,
            generation_token=batch.generation,
            unit_ids=(task.unit_id for task in tasks),
        )
        running = self.operation_manager.mark_running(
            operation.operation_id,
            expected_kind=operation.kind,
            expected_generation=operation.generation_token,
        )
        if running is None:
            return operation.operation_id
        self.log_service.log(
            "DEBUG",
            f"[screenshot] operation started: target_count={len(tasks)}",
        )
        self.log_service.log(
            "INFO",
            f"Capturing screenshots for {len(tasks)} selected target(s)",
            flush_immediately=True,
        )
        for destination in tasks:
            try:
                self._start_screenshot_process(destination, operation.operation_id)
            except Exception:
                self.log_service.log(
                    "ERROR",
                    "[screenshot] Failed to queue one capture task",
                )
                self.operation_manager.record_unit_result(
                    operation.operation_id,
                    OperationUnitResult(
                        destination.unit_id,
                        OperationState.FAILED,
                        "Screenshot task submission failed",
                    ),
                    expected_kind=operation.kind,
                    expected_generation=operation.generation_token,
                )
        self._finish_screenshot_if_complete(
            operation.operation_id,
            operation.generation_token,
        )
        return operation.operation_id

    def _start_screenshot_process(
        self,
        destination: ScreenshotDestination,
        operation_id: str,
    ) -> None:
        manager = self.operation_manager
        generation_token = destination.batch.generation

        def cancelled() -> bool:
            # OperationManager 的锁保护跨线程快照；旧批次终态不能影响新截图。
            snapshot = manager.get(
                operation_id, expected_kind="screenshot", expected_generation=generation_token,
            )
            return snapshot is None or snapshot.is_terminal or snapshot.cancel_requested

        cast(Any, self.testing_model).take_screenshot_async(
            destination.device,
            destination.candidate,
            destination=destination,
            cancelled=cancelled,
            _operation_id=operation_id,
            _operation_kind="screenshot",
            _operation_task_id=destination.unit_id,
            _operation_unit_id=destination.unit_id,
            _operation_target_id=destination.device,
            _operation_expected_artifact_path=destination.candidate,
            _operation_owner_token=destination,
            _operation_generation_token=generation_token,
        )

    def _process_screenshot_operation_result(
        self,
        result,
        metadata: OperationMetadata,
    ) -> OperationSnapshot | None:
        operation_id = metadata.operation_id
        snapshot = self.operation_manager.get(
            operation_id,
            expected_kind="screenshot",
            expected_generation=metadata.generation_token,
        )
        if snapshot is None:
            return None
        task_id = metadata.unit_id
        destination = metadata.owner_token
        if (not isinstance(destination, ScreenshotDestination)
                or destination.batch.generation is not snapshot.generation_token
                or metadata.generation_token is not snapshot.generation_token
                or not task_id or task_id != metadata.task_id or task_id != destination.unit_id
                or destination.device != metadata.target_id
                or destination.candidate != metadata.expected_artifact_path):
            return self._fail_screenshot_operation(
                operation_id,
                "Screenshot task identity mismatch",
                expected_generation=snapshot.generation_token,
            )
        if any(item.unit_id == task_id for item in snapshot.unit_results):
            self.log_service.log("DEBUG", "[screenshot] Duplicate result ignored")
            return None

        valid, message, path = self._classify_screenshot_result(result, destination)
        unit_state = OperationState.SUCCEEDED if valid else OperationState.FAILED
        if valid and path:
            if any(artifact.path == path for artifact in snapshot.artifacts):
                return self._fail_screenshot_operation(
                    operation_id,
                    "Screenshot artifact identity conflict",
                    expected_generation=metadata.generation_token,
                )
            artifact_snapshot = self.operation_manager.add_artifact(
                operation_id,
                OperationArtifact(path, "screenshot", task_id),
                expected_kind="screenshot",
                expected_generation=metadata.generation_token,
            )
            if artifact_snapshot is None:
                return None
        result_snapshot = self.operation_manager.record_unit_result(
            operation_id,
            OperationUnitResult(task_id, unit_state, message),
            expected_kind="screenshot",
            expected_generation=metadata.generation_token,
        )
        if result_snapshot is None:
            return None
        if valid and path:
            self.signals.screenshot_captured.emit(metadata.target_id, path)
        return self._finish_screenshot_if_complete(
            operation_id,
            metadata.generation_token,
        )

    def _operation_metadata_matches(
        self,
        op_type: str,
        metadata: OperationMetadata,
        snapshot,
        response_claim: object | None,
    ) -> bool:
        if snapshot.kind == "screenshot" and metadata.generation_token is None:
            return False
        return super()._operation_metadata_matches(
            op_type,
            metadata,
            snapshot,
            response_claim,
        )

    @staticmethod
    def _classify_screenshot_result(
        result,
        destination: ScreenshotDestination,
    ) -> tuple[bool, str, str]:
        if not isinstance(result, dict):
            return False, "Screenshot returned an invalid result", ""
        if result.get("device_ip") != destination.device:
            return False, "Screenshot target identity mismatch", ""
        if not result.get("success"):
            # 原始命令错误可能携带设备标识和本机路径，即使内容相似也不能直接展示。
            source = result.get("_publication_error")
            if isinstance(source, str) and source in (PUBLISH_CONFLICT, PUBLISH_UNAVAILABLE):
                return False, QCoreApplication.translate("ADBLab", source), ""
            return False, "Screenshot command failed", ""
        path = result.get("screenshot_path")
        if not isinstance(path, str) or not path:
            return False, "Screenshot artifact path missing", ""
        if destination.verified_path != path:
            return False, "Screenshot artifact path mismatch", ""
        return True, "Screenshot captured", path

    def _finish_screenshot_if_complete(
        self,
        operation_id: str,
        generation_token: object,
    ) -> OperationSnapshot | None:
        snapshot = self.operation_manager.get(
            operation_id,
            expected_kind="screenshot",
            expected_generation=generation_token,
        )
        if snapshot is None or len(snapshot.unit_results) != len(snapshot.unit_ids):
            return None
        terminal = self.operation_manager.finish_from_unit_results(
            operation_id,
            expected_kind="screenshot",
            expected_generation=generation_token,
        )
        if terminal is not None:
            self._emit_screenshot_terminal(terminal)
        return terminal

    def _fail_screenshot_operation(
        self,
        operation_id: str,
        message: str,
        *,
        expected_generation: object,
    ) -> OperationSnapshot | None:
        terminal = self.operation_manager.finish(
            operation_id,
            OperationState.FAILED,
            message=message,
            expected_kind="screenshot",
            expected_generation=expected_generation,
        )
        if terminal is not None:
            self._emit_screenshot_terminal(terminal)
        return terminal

    def _fail_operation_protocol(self, snapshot, message: str):
        if snapshot.kind == "screenshot":
            return self._fail_screenshot_operation(
                snapshot.operation_id,
                message,
                expected_generation=snapshot.generation_token,
            )
        return super()._fail_operation_protocol(snapshot, message)

    def cancel_screenshot(self, operation_id: str) -> bool:
        """取消仍在途的截图单元并发布终态；操作已结束或身份不符时返回 False。"""
        snapshot = self.operation_manager.get(
            operation_id,
            expected_kind="screenshot",
        )
        if snapshot is None:
            return False
        generation_token = snapshot.generation_token
        terminal = self.operation_manager.cancel_pending_units(
            operation_id,
            unit_message="Screenshot cancelled",
            expected_kind="screenshot",
            expected_generation=generation_token,
        )
        if terminal is None:
            return False
        self._emit_screenshot_terminal(terminal)
        return True

    def _emit_screenshot_terminal(self, terminal: OperationSnapshot):
        counts = Counter(result.state for result in terminal.unit_results)
        total = len(terminal.unit_ids)
        succeeded = counts[OperationState.SUCCEEDED]
        failed = max(
            counts[OperationState.FAILED],
            total - succeeded - counts[OperationState.CANCELLED],
        )
        cancelled = counts[OperationState.CANCELLED]
        self.log_service.log(
            "DEBUG",
            (
                "[screenshot] operation finished: "
                f"state={terminal.state.value} total={total} "
                f"succeeded={succeeded} failed={failed} cancelled={cancelled}"
            ),
        )
        message = (
            f"Screenshot completed: {succeeded}/{total} succeeded, "
            f"{failed} failed, {cancelled} cancelled"
        )
        self._emit_operation(
            "screenshot",
            terminal.state is OperationState.SUCCEEDED,
            message,
        )
        succeeded_units = {
            result.unit_id
            for result in terminal.unit_results
            if result.state is OperationState.SUCCEEDED
        }
        paths_by_unit = {
            artifact.unit_id: artifact.path
            for artifact in terminal.artifacts
            if artifact.kind == "screenshot" and artifact.unit_id in succeeded_units
        }
        paths = [
            paths_by_unit[unit_id] for unit_id in terminal.unit_ids if unit_id in paths_by_unit
        ]
        if paths:
            QTimer.singleShot(
                0,
                self.signals,
                lambda captured=tuple(paths): self._emit_screenshot_batch(list(captured)),
            )

    def _emit_screenshot_batch(self, image_paths: list[str]) -> None:
        """在 GUI 线程发布完整截图批次，不创建或持有具体页面。"""

        if getattr(self, "_shutting_down", False):
            return
        paths = [str(path) for path in image_paths if path]
        if paths:
            self.signals.screenshot_batch_ready.emit(paths)
