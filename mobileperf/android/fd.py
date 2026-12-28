"""
采集 Android 目标进程的文件描述符数量。
"""

import csv
import os
import re
import threading
import time
import traceback

from mobileperf.android.globaldata import RuntimeData
from mobileperf.android.process_status import ProcessStatusSampler
from mobileperf.android.tools.androiddevice import AndroidDevice, require_local_adb
from mobileperf.common.log import logger
from mobileperf.common.utils import TimeUtils


class FdInfoPackageCollector:
    """按固定间隔采集目标进程的 FDSize 指标。"""

    def __init__(
        self, device, pacakgename, interval=1.0, timeout=24 * 60 * 60, fd_queue=None,
        *, process_samples=None,
    ):
        self.device = device
        self.packagename = pacakgename
        self._interval = interval
        self._timeout = timeout
        self._stop_event = threading.Event()
        self._run_event = RuntimeData.exit_event
        self.fd_queue = fd_queue
        self._process_samples = process_samples or ProcessStatusSampler(
            device.adb, pacakgename, interval,
        )

    def start(self, start_time):
        logger.debug("INFO: FdInfoPackageCollector start... ")
        self._run_event = RuntimeData.exit_event
        self.collect_fd_thread = threading.Thread(
            target=self._collect_fd_thread,
            args=(start_time, RuntimeData.require_result_dir()), daemon=True,
        )
        self.collect_fd_thread.start()

    def stop(self):
        """取消本采集器的查询与间隔等待，只在确认线程退出后释放其引用。"""
        logger.debug("INFO: FdInfoPackageCollector stop... ")
        self._stop_event.set()
        worker = getattr(self, "collect_fd_thread", None)
        if worker is not None:
            if worker.is_alive():
                worker.join(timeout=1)
            if not worker.is_alive():
                self.collect_fd_thread = None

    def _cancelled(self) -> bool:
        return (
            self._stop_event.is_set() or self._run_event.is_set()
            or self._run_event is not RuntimeData.exit_event
        )

    def get_process_fd(self, *, timeout: float = 10):
        sample = self._process_samples.read(timeout=timeout, cancelled=self._cancelled)
        if sample is None or self._cancelled():
            return []
        pid = sample.pid
        RuntimeData.publish_pid(self._run_event, pid)
        out = sample.status
        collection_time = sample.collected_at
        logger.debug("collection time in fd info is : " + str(collection_time))
        if out:
            fd_match = re.search(r"FDSize:\s+(\d+)", out)
            if fd_match:
                fd_num = int(fd_match.group(1))
                return [collection_time, self.packagename, pid, fd_num]
        else:
            return []

    def _wait_for_interval(self, seconds: float, end_time: float) -> None:
        """等待到采样时刻或总截止；提前唤醒只复查停止，不能提前重复发布同周期数据。"""
        deadline = min(end_time, time.monotonic() + max(0, seconds))
        while not self._cancelled():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            self._stop_event.wait(remaining)

    def _collect_fd_thread(self, start_time, directory: str | None = None):
        if self._cancelled():
            return
        end_time = time.monotonic() + self._timeout
        fd_list_titile = ("datatime", "packagename", "pid", "fd_num")
        fd_file = os.path.join(directory or RuntimeData.require_result_dir(), "fd_num.csv")
        try:
            with open(fd_file, "a+") as df:
                csv.writer(df, lineterminator="\n").writerow(fd_list_titile)
                if self.fd_queue:
                    fd_file_dic = {"fd_file": fd_file}
                    self.fd_queue.put(fd_file_dic)
        except RuntimeError as e:
            logger.error(e)

        while not self._cancelled() and time.monotonic() < end_time:
            try:
                before = time.time()
                logger.debug(
                    "-----------into _collect_fd_thread loop, thread is : "
                    + str(threading.current_thread().name)
                )

                # 从目标进程状态中获取文件描述符容量。
                fd_pck_info = self.get_process_fd(timeout=min(10, end_time - time.monotonic()))
                if self._cancelled():
                    break
                current_time = TimeUtils.getCurrentTime()
                if not fd_pck_info:
                    self._wait_for_interval(self._interval, end_time)
                    continue
                else:
                    logger.debug(
                        "current time: "
                        + current_time
                        + ", processname: "
                        + fd_pck_info[1]
                        + ", pid: "
                        + str(fd_pck_info[2])
                        + " fd num: "
                        + str(fd_pck_info[3])
                    )
                if self.fd_queue:
                    self.fd_queue.put(fd_pck_info)
                if not self.fd_queue:  # 未提供上报队列时直接保存本地结果。
                    try:
                        with open(fd_file, "a+", encoding="utf-8") as fd_writer:
                            writer_p = csv.writer(fd_writer, lineterminator="\n")
                            fd_pck_info[0] = current_time
                            writer_p.writerow(fd_pck_info)
                    except RuntimeError as e:
                        logger.error(e)

                after = time.time()
                time_consume = after - before
                delta_inter = self._interval - time_consume
                logger.debug("time_consume  for fd infos: " + str(time_consume))
                if delta_inter > 0:
                    self._wait_for_interval(delta_inter, end_time)
            except Exception:
                logger.error("an exception hanpend in fdinfo thread, reason unkown!")
                s = traceback.format_exc()
                logger.debug(s)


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
