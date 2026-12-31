"""
采集 Android 目标进程的文件描述符数量。
"""

import time

from mobileperf.android.globaldata import RuntimeData
from mobileperf.android.process_status import ProcessMetricCollector
from mobileperf.android.tools.androiddevice import AndroidDevice, require_local_adb


class FdInfoPackageCollector(ProcessMetricCollector):
    """按固定间隔采集目标进程的 FDSize 指标。"""

    def __init__(
        self, device, pacakgename, interval=1.0, timeout=24 * 60 * 60, fd_queue=None,
        *, process_samples=None,
    ):
        super().__init__(device, pacakgename, interval, timeout, process_samples)
        self.fd_queue = fd_queue

    @property
    def collect_fd_thread(self):
        return self._worker

    def start(self, start_time):
        self._launch(self._collect_fd_thread, start_time)

    def get_process_fd(self, *, timeout: float = 10):
        sample = None
        try:
            sample = self._process_samples.read(timeout=timeout, cancelled=self._cancelled)
        finally:
            # 丢失唯一身份或读取失败后，异常日志不能再沿用上一轮的 PID。
            if not self._cancelled():
                RuntimeData.publish_pid(self._run_event, sample.pid if sample is not None else None)
        if sample is None or sample.fd_size is None or self._cancelled():
            return []
        return [sample.collected_at, self.packagename, sample.pid, sample.fd_size]

    def _collect_fd_thread(self, start_time, directory: str | None = None):
        self._collect(
            directory, "fd", self.fd_queue, self.get_process_fd, time.monotonic,
        )


class FdMonitor:
    """管理目标进程文件描述符采集器。"""

    def __init__(
        self, device_id, packagename, interval=1.0, timeout=24 * 60 * 60, fd_queue=None,
        *, process_samples=None,
    ):
        self.device = AndroidDevice(device_id)
        if not packagename:
            packagename = require_local_adb(self.device).get_foreground_process()
        self.fd_package_collector = FdInfoPackageCollector(
            self.device, packagename, interval, timeout, fd_queue, process_samples=process_samples,
        )

    def start(self, start_time):
        self.start_time = start_time
        self.fd_package_collector.start(start_time)

    def stop(self):
        self.fd_package_collector.stop()

    def save(self):
        pass
