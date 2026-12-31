"""在单次采集内合并同设备、同包、同周期的 PID 与进程状态查询。"""

from __future__ import annotations

import csv
import os
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from core.native_backend import native_backend
from mobileperf.android.globaldata import RuntimeData
from mobileperf.common.log import logger
from mobileperf.common.utils import TimeUtils


@dataclass(frozen=True)
class ProcessStatusSample:
    """保存一次读取的时间、PID、原始状态和本轮可确定的计数。"""

    collected_at: float
    pid: int
    status: str
    fd_size: int | None = None
    threads: int | None = None

    @classmethod
    def from_status(cls, pid: int, status: str) -> ProcessStatusSample | None:
        """错误文本不能证明进程存在。若有 Pid 则必须匹配，两个计数各自只接受唯一完整字段。"""
        has_pid, observed, fd_size, threads = native_backend().samples.status(status)
        if (has_pid and observed != pid) or (fd_size is None and threads is None):
            return None
        return cls(time.time(), pid, status, fd_size, threads)


class ProcessStatusSampler:
    """只属于一个设备和目标包；周期结束必重新查 PID，不跨运行共享快照。"""

    def __init__(self, adb, package: str, interval: float):
        self._adb = adb
        self._package = package
        self._interval = max(0.001, float(interval))
        self._origin = time.monotonic()
        self._lock = threading.Lock()
        self._cycle = -1
        self._sample: ProcessStatusSample | None = None

    def read(
        self, *, timeout: float = 10, cancelled: Callable[[], bool] | None = None,
    ) -> ProcessStatusSample | None:
        """共享同周期在途结果；等待、PID 和状态读取共用预算，取消只影响本次调用。"""
        started = time.monotonic()
        deadline = started + max(0.0, timeout)
        cycle = int((started - self._origin) // self._interval)

        def stopped() -> bool:
            return time.monotonic() >= deadline or bool(cancelled and cancelled())

        while not stopped():
            if self._lock.acquire(timeout=min(0.1, max(0, deadline - time.monotonic()))):
                break
        else:
            return None
        try:
            if stopped():
                return None
            if self._cycle >= cycle:
                return self._sample
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            pid = self._adb.get_pid_from_pck(
                self._package, timeout=remaining, cancelled=stopped,
            )
            if stopped():
                return None
            sample = None
            # PID 是设备输出，只有正十进制整数才能进入 /proc 路径。
            if re.fullmatch(r"[1-9][0-9]{0,9}", str(pid or "")):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                status = self._adb.run_shell_cmd(
                    f"cat /proc/{int(pid)}/status",
                    timeout=remaining, cancelled=stopped,
                )
                if stopped():
                    return None
                if status:
                    sample = ProcessStatusSample.from_status(int(pid), status)
            # 无进程或读取失败也只在本周期复用，避免两个指标在失败时反复请求。
            self._cycle, self._sample = cycle, sample
            return sample
        finally:
            self._lock.release()


class ProcessMetricCollector:
    """FD 和线程数共享调度规则，各自持有工作线程和停止信号。"""

    def __init__(self, device, package, interval, timeout, process_samples):
        self.device = device
        self.packagename = package
        self._interval = max(0.001, float(interval))
        self._timeout = timeout
        self._stop_event = threading.Event()
        self._run_event = RuntimeData.exit_event
        self._worker: threading.Thread | None = None
        self._process_samples = process_samples or ProcessStatusSampler(
            device.adb, package, self._interval,
        )

    def _launch(self, target, start_time):
        if self._worker is not None or self._stop_event.is_set():
            return
        self._run_event = RuntimeData.exit_event
        self._worker = threading.Thread(
            target=target, args=(start_time, RuntimeData.require_result_dir()), daemon=True,
        )
        self._worker.start()

    def stop(self):
        """停止只影响当前指标，保留尚未退出的线程以便再次等待。"""
        self._stop_event.set()
        worker = self._worker
        if worker is not None:
            if worker.is_alive():
                worker.join(timeout=1)
            if not worker.is_alive():
                self._worker = None

    def _cancelled(self) -> bool:
        return (
            self._stop_event.is_set() or self._run_event.is_set()
            or self._run_event is not RuntimeData.exit_event
        )

    def _collect(self, directory, metric, queue, read, clock: Callable[[], float]) -> None:
        if self._cancelled():
            return
        end = clock() + self._timeout
        column = f"{metric}_num"
        path = os.path.join(directory or RuntimeData.require_result_dir(), f"{column}.csv")
        with open(path, "a+", encoding="utf-8") as output:
            header = ("datatime", "packagename", "pid", column)
            csv.writer(output, lineterminator="\n").writerow(header)
        if queue is not None and not self._cancelled():
            queue.put({f"{metric}_file": path})

        while not self._cancelled():
            started = clock()
            if started >= end:
                return
            try:
                sample = read(timeout=min(10, end - started))
                if self._cancelled():
                    return
                if sample:
                    if queue is not None:
                        queue.put(sample)
                    else:
                        sample[0] = TimeUtils.getCurrentTime()
                        with open(path, "a+", encoding="utf-8") as output:
                            csv.writer(output, lineterminator="\n").writerow(sample)
            except Exception as exc:
                logger.error("采集 %s 失败，将在下一周期重试（%s）", column, type(exc).__name__)

            # 读取失败、缺样与正常输出使用同一个截止点。提前唤醒不触发额外读取。
            deadline = min(end, started + self._interval)
            while not self._cancelled():
                remaining = deadline - clock()
                if remaining <= 0:
                    break
                self._stop_event.wait(remaining)
