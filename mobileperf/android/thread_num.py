"""
采集 Android 目标进程的线程数量。
"""

import time
from functools import partial

from mobileperf.android.process_status import ProcessMetricCollector
from mobileperf.android.tools.androiddevice import AndroidDevice, require_local_adb


class ThreadNumPackageCollector(ProcessMetricCollector):
    """按固定间隔采集目标进程的 Threads 指标。"""

    def __init__(
        self, device, pacakgename, interval=1.0, timeout=24 * 60 * 60, thread_queue=None,
        *, process_samples=None,
    ):
        super().__init__(device, pacakgename, interval, timeout, process_samples)
        self.thread_queue = thread_queue

    @property
    def collect_thread_num_thread(self):
        return self._worker

    def start(self, start_time):
        self._launch(self._collect_thread_num_thread, start_time)

    def get_process_thread_num(self, process, *, timeout: float = 10):
        sample = self._process_samples.read(timeout=timeout, cancelled=self._cancelled)
        if sample is None or sample.threads is None or self._cancelled():
            return []
        return [sample.collected_at, self.packagename, sample.pid, sample.threads]

    def _collect_thread_num_thread(self, start_time, directory: str | None = None):
        self._collect(
            directory, "thread", self.thread_queue,
            partial(self.get_process_thread_num, self.packagename), time.monotonic,
        )


class ThreadNumMonitor:
    """管理目标进程线程数量采集器。"""

    def __init__(
        self, device_id, packagename, interval=1.0, timeout=24 * 60 * 60, thread_queue=None,
        *, process_samples=None,
    ):
        self.device = AndroidDevice(device_id)
        if not packagename:
            packagename = require_local_adb(self.device).get_foreground_process()
        self.thread_package_collector = ThreadNumPackageCollector(
            self.device, packagename, interval, timeout, thread_queue,
            process_samples=process_samples,
        )

    def start(self, start_time):
        self.start_time = start_time
        self.thread_package_collector.start(start_time)

    def stop(self):
        self.thread_package_collector.stop()

    def save(self):
        pass
