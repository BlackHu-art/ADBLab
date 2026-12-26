"""屏幕录制批次状态用例：按设备登记运行中的录屏并协调停止与拉取。

纯 Python、线程安全、无 Qt（ADR-0003 Phase 3）。Controller 的录屏路径把原来散落在
``_record_info``/``_record_stop_requests`` 字典上的共享状态收敛到本用例，保持原有
信号与文案语义不变。
"""

from __future__ import annotations

import threading
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from services.media_directory import MediaDirectory


class RecordingStart:
    """每台设备独立决定撤销或创建进程，批次只共享保存目录。

    只在锁内移交启动权，不持锁探盘或创建进程。界面因此能立即登记提前停止。
    """

    def __init__(self, directory: MediaDirectory) -> None:
        self.directory = directory
        self._lock = threading.Lock()
        self._claimed = False
        self._cancelled = threading.Event()

    def cancel(self) -> bool:
        """尚未创建进程时撤销，已交接的进程必须通过所属批次执行停止。"""
        with self._lock:
            if self._claimed:
                return False
            self._cancelled.set()
            return True

    def cancelled(self) -> bool:
        return self._cancelled.is_set()

    def claim(self) -> bool:
        """仅允许所属启动任务在进程生命周期锁内认领一次。"""
        with self._lock:
            if self._claimed or self.cancelled():
                return False
            self._claimed = True
            return True


class ScreenRecordUseCase:
    """管理每设备录屏记录与停止请求的登记、幂等标记和终态移除。"""

    def __init__(self) -> None:
        self._records: dict[str, dict] = {}
        self._stop_requests: dict[str, str] = {}
        self._lock = threading.RLock()

    def start(
        self,
        device_ip: str,
        batch_id: str,
        save_dir: str,
        duration: int,
        *,
        start_time: float | None = None,
        launch: RecordingStart | None = None,
    ) -> bool:
        """登记新录屏；仅允许替换该设备已失败且未重试中的保存，不影响在途任务。"""
        with self._lock:
            previous = self._records.get(device_ip)
            if previous is not None and (
                not previous.get("retryable") or previous.get("pull_submitted")
            ):
                return False
            self._stop_requests.pop(device_ip, None)
            self._records[device_ip] = {
                "start_time": start_time if start_time is not None else time.time(),
                "duration": duration,
                "save_dir": save_dir,
                "batch_id": batch_id,
            }
            if launch is not None:
                self._records[device_ip]["launch"] = launch
            return True

    def active(self, device_ip: str) -> dict | None:
        """返回设备的活动录屏记录；无则 None。"""
        with self._lock:
            return self._records.get(device_ip)

    def mark_started(
        self,
        device_ip: str,
        batch_id: str,
        remote_path: str,
        filename: str,
        save_dir: str = "",
    ) -> bool:
        """同批次一次确认远端路径、文件名和实际保存目录，后续重试沿用回执。"""
        with self._lock:
            info = self._records.get(device_ip)
            if info is None or info.get("batch_id") != batch_id:
                return False
            info["remote_path"] = remote_path
            info["filename"] = filename
            if save_dir:
                info["save_dir"] = save_dir
            info.pop("launch", None)
            return True

    def mark_pull_submitted(self, device_ip: str, batch_id: str) -> bool:
        """幂等标记拉取已提交；仅首次提交返回 True（替代旧的防重入标记）。"""
        with self._lock:
            info = self._records.get(device_ip)
            if info is None or info.get("batch_id") != batch_id:
                return False
            if info.get("pull_submitted"):
                return False
            info["pull_submitted"] = True
            return True

    def mark_stop_succeeded(self, device_ip: str, batch_id: str) -> bool:
        """标记"停止成功、等待启动结果后立即拉取"。"""
        with self._lock:
            info = self._records.get(device_ip)
            if info is None or info.get("batch_id") != batch_id:
                return False
            info["stop_succeeded"] = True
            return True

    def reject_pull(self, device_ip: str, batch_id: str) -> bool:
        """提交被拒时放开保存入口。未确认录制结束的设备仍须允许停止，不能被新批次覆盖。"""
        with self._lock:
            info = self._records.get(device_ip)
            if info is None or info.get("batch_id") != batch_id:
                return False
            info["pull_submitted"] = False
            return bool(info.get("retryable") or info.get("stop_succeeded"))

    def mark_pull_failed(self, device_ip: str, batch_id: str) -> tuple[tuple[str, str], ...]:
        """保留最多 64 份最近失败的原目标；返回淘汰项，供控制器释放其界面状态。

        正在录制或下载的任务不参与淘汰；晚到旧批次不能重置新任务。
        """
        with self._lock:
            info = self._records.get(device_ip)
            if info is None or info.get("batch_id") != batch_id or not info.get("remote_path"):
                return ()
            info["retryable"] = True
            info["pull_submitted"] = False
            self.clear_stop_request(device_ip, batch_id)
            self._records.pop(device_ip)
            self._records[device_ip] = info
            failed_devices = [
                device for device, saved in self._records.items()
                if saved.get("retryable") and not saved.get("pull_submitted")
            ]
            expired = []
            for device in failed_devices[:-64]:
                old = self._records.pop(device)
                self.clear_stop_request(device, old["batch_id"])
                expired.append((device, old["batch_id"]))
            return tuple(expired)

    def is_stop_succeeded(self, device_ip: str, batch_id: str) -> bool:
        with self._lock:
            info = self._records.get(device_ip)
            return bool(
                info
                and info.get("batch_id") == batch_id
                and info.get("stop_succeeded")
            )

    def finish(self, device_ip: str, batch_id: str) -> dict | None:
        """终态移除设备记录；批次不匹配或不存在返回 None。"""
        with self._lock:
            info = self._records.get(device_ip)
            if info is None or info.get("batch_id") != batch_id:
                return None
            if (launch := info.get("launch")) is not None:
                launch.cancel()
            self._records.pop(device_ip, None)
            return info

    def request_stop(self, device_ip: str, batch_id: str) -> bool:
        """幂等登记停止请求；该批次首次请求返回 True。"""
        with self._lock:
            if self._stop_requests.get(device_ip) == batch_id:
                return False
            self._stop_requests[device_ip] = batch_id
            return True

    def stop_requested(self, device_ip: str, batch_id: str) -> bool:
        with self._lock:
            return self._stop_requests.get(device_ip) == batch_id

    def clear_stop_request(self, device_ip: str, batch_id: str) -> None:
        """停止请求已处理或已失效时清理登记。"""
        with self._lock:
            if self._stop_requests.get(device_ip) == batch_id:
                self._stop_requests.pop(device_ip, None)

    def active_devices(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(self._records)
