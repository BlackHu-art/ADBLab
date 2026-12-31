"""
采集并解析 Android 设备及目标进程的内存指标。
"""

import csv
import os
import threading
import time
import traceback

from core.native_backend import native_backend
from mobileperf.android.globaldata import RuntimeData
from mobileperf.android.process_target import process_file_segment
from mobileperf.android.tools.androiddevice import AndroidDevice, _shq, require_local_adb
from mobileperf.common.log import logger
from mobileperf.common.utils import TimeUtils


class MemInfoPackage:
    """一次进程明细，只接受身份唯一的段或无标题的单进程摘录。"""

    datetime = ""

    def __init__(self, dump, *, process: str | None = None):
        # 保持单独的回车所代表的行边界，避免把下一行数字拼进前一项。
        self.dump = dump.replace("\r\n", "\n").replace("\r", "\n")
        pid, self.processName, body, data = native_backend().samples.process_meminfo(
            self.dump, process,
        )
        self.pid = pid or 0
        if body is not None:
            self.dump = body
        # TOTAL 为零时采集器不发布本行，其他字段的真实零仍保留。
        self.totalPSS, self.totalAllocHeap = data[0] or 0, data[4] or 0
        self.javaHeap, self.nativeHeap, self.system = [
            value if value is not None else "" for value in data[1:4]
        ]


class MemInfoDevice:
    """解析整机 dumpsys meminfo 输出。

    dumpsys meminfo 开销较大，采样间隔不宜过短；Android 对应实现位于
    ``frameworks/base/core/jni/android_os_Debug.cpp``。
    """

    def __init__(self, dump, packages=(), *, previous=None):
        self.datetime = ""
        self.dump = dump.replace("\r\n", "\n").replace("\r", "\n")
        self.packages = packages
        (ram, self.fields, total, self.next_pids, self.pid_row,
         self.changed) = native_backend().samples.memory_sample(self.dump, self.packages, previous)
        self.totalmem, self.usedmem = ram[0] or 0, ram[2] or 0
        self.freemem = ram[1] if ram[1] is not None else ""
        self.total_pss = total if total is not None else ""

    @property
    def package_pid_pss_list(self):
        """按需提供原有查询结构。采集主路径直接输出原生列，不再构造每个进程的字典。"""
        fields = iter(self.fields)
        return [{"package": package, "pid": pid, "pss": pss}
                for package, pid, pss in zip(fields, fields, fields, strict=True)]


def _append_row(path, row):
    """沿用原文件换行与编码，每轮写完即关闭，供报告读取已完成的样本。"""
    with open(path, "a+", encoding="utf-8") as stream:
        csv.writer(stream, lineterminator="\n").writerow(row)


class MemInfoPackageCollector:
    def __init__(self, device, pacakges, interval=1.0, timeout=24 * 60 * 60, mem_queue=None):
        self.device = device
        self.packages = pacakges
        self._interval = interval
        self._timeout = timeout
        self._stop_event = threading.Event()
        self._result_dir: str | None = None
        self.collect_mem_thread: threading.Thread | None = None
        self.mem_queue = mem_queue
        self.start_time = 0
        self.num = 0

    def start(self, start_time):
        self.start_time = start_time
        owner = RuntimeData.exit_event
        self._result_dir = RuntimeData.require_result_dir()
        logger.debug("INFO: MemInfoPackageCollector start... ")
        self.collect_mem_thread = threading.Thread(
            target=self._collect_memory_thread, args=(start_time, owner), daemon=True
        )
        self.collect_mem_thread.start()

    def stop(self):
        logger.debug("INFO: MemInfoPackageCollector stop... ")
        self._stop_event.set()
        worker = self.collect_mem_thread
        if worker is not None:
            if worker.is_alive():
                worker.join(timeout=1)
            if not worker.is_alive():
                self.collect_mem_thread = None

    def _dumpsys_meminfo(self, previous=None):
        """通过 dumpsys meminfo 获取整机和各进程内存，命令本身可能耗时数秒。"""
        directory = self._result_dir or RuntimeData.require_result_dir()
        time_old = time.time()
        targets = tuple(self.packages)
        out = self.device.adb.run_shell_cmd("dumpsys meminfo")
        meminfo_file = os.path.join(directory, "dumpsys_meminfo.txt")
        with open(meminfo_file, "a+", encoding="utf-8") as writer:
            writer.write(TimeUtils.getCurrentTime() + " dumpsys meminfo info:\n")
            writer.write(out + "\n\n")

        passedtime = time.time() - time_old  # 记录整机 meminfo 命令耗时。
        logger.debug("dumpsys meminfo time consume:" + str(passedtime))
        return MemInfoDevice(dump=out, packages=targets, previous=previous)

    def _dumpsys_process_meminfo(self, process):
        """采集指定进程的详细内存信息，通常在一秒内完成。"""
        directory = self._result_dir or RuntimeData.require_result_dir()
        time_old = time.time()
        out = self.device.adb.run_shell_cmd(f"dumpsys meminfo {_shq(process)}")
        process_rename = process_file_segment(process)
        meminfo_file = os.path.join(directory, f"dumpsys_meminfo_{process_rename}.txt")
        with open(meminfo_file, "a+", encoding="utf-8") as writer:
            writer.write(TimeUtils.getCurrentTime() + " dumpsys meminfo package info:\n")
            if out:
                writer.write(out + "\n\n")

        passedtime = time.time() - time_old  # 记录进程级 meminfo 命令耗时。
        logger.debug("dumpsys meminfo package time consume:" + str(passedtime))
        return MemInfoPackage(dump=out, process=process)

    def _collect_memory_thread(self, start_time, owner: threading.Event | None = None):
        """已返回的样本仍落入原目录，每个后续设备操作须重新确认本次采集仍有效。"""
        run_event = owner or RuntimeData.exit_event
        targets = tuple(self.packages)
        device = self.device

        def stopping() -> bool:
            return (
                self._stop_event.is_set() or run_event.is_set()
                or run_event is not RuntimeData.exit_event
                or device is not self.device or tuple(self.packages) != targets
            )

        if stopping():
            return
        directory = self._result_dir or RuntimeData.require_result_dir()
        config = RuntimeData.config_dic
        end_time = time.time() + self._timeout
        mem_file = os.path.join(directory, "meminfo.csv")
        pid_file = os.path.join(directory, "pid_change.csv")
        detail_files = [
            os.path.join(directory, f"pss_{process_file_segment(package)}.csv")
            for package in targets
        ]
        for path in detail_files:
            _append_row(path, ["datatime", "package", "pid", "pss", "java_heap",
                               "native_heap", "system"])
        header = ["datatime", "total_ram(MB)", "free_ram(MB)"]
        header.extend(["package", "pid", "pid_pss(MB)"] * len(targets))
        if len(targets) > 1:
            header.append("total_pss(MB)")
        try:
            _append_row(mem_file, header)
            if self.mem_queue:
                self.mem_queue.put({"mem_file": mem_file})
            _append_row(pid_file, ["datatime"] + ["package", "pid"] * len(targets))
        except RuntimeError as e:
            logger.error(e)
        starttime_stamp = TimeUtils.getTimeStamp(start_time, "%Y_%m_%d_%H_%M_%S")
        previous = None
        dumpsys_mem_times = 0
        # 部分系统禁止 system_server 访问应用目录，因此使用公共临时目录。
        hprof_path = "/data/local/tmp"
        if stopping():
            return
        self.device.adb.run_shell_cmd("mkdir " + hprof_path)
        # heapdump 与 dumpsys meminfo 均走 /data/local/tmp（shell 可写）或系统接口，
        # 无需 SELinux permissive；不执行 setenforce 0，避免整机级且不可逆的安全降级。
        first_dump = True
        first_meminfo = True
        while not stopping() and time.time() < end_time:
            before = time.time()
            try:
                collection_time = time.time()
                stamp = TimeUtils.formatTimeStamp(collection_time)
                for package, path in zip(targets, detail_files, strict=True):
                    if stopping():
                        return
                    detail = self._dumpsys_process_meminfo(package)
                    if not detail.totalPSS:
                        logger.error("目标进程 PSS 无效，本轮跳过")
                        continue
                    _append_row(path, [
                        stamp, package, detail.pid, detail.totalPSS,
                        detail.javaHeap, detail.nativeHeap, detail.system,
                    ])

                # 按 dumpheap_freq 配置的间隔生成一次 heapdump。
                if stopping():
                    return
                if (before - starttime_stamp) > config["dumpheap_freq"] or first_dump:
                    first_dump = False
                    starttime_stamp = before
                    # 只清理本次清单中已成功归档的堆转储，失败文件留待收尾重试。
                    device.adb.cleanup_owned_heapdumps(directory, targets)
                    for package in targets:
                        if stopping():
                            return
                        device.adb.dumpheap(package, directory)
                # dumpsys meminfo 开销较大且可能推高 system_server CPU，因此降低采样频率。
                dumpsys_mem_times += 1
                # 每十个普通采样周期执行一次整机 dumpsys meminfo。
                if dumpsys_mem_times % 10 == 0 or first_meminfo:
                    if stopping():
                        return
                    snapshot = self._dumpsys_meminfo(previous)
                    if snapshot is None or not snapshot.fields or not snapshot.totalmem:
                        logger.error("整机内存结果无效，延后下次整机采样")
                        dumpsys_mem_times -= 1
                        continue
                    first_meminfo = False
                    previous = snapshot.next_pids
                    if snapshot.pid_row is not None:
                        _append_row(pid_file, [stamp, *snapshot.pid_row])
                    row = [collection_time if self.mem_queue else stamp,
                           snapshot.totalmem, snapshot.freemem, *snapshot.fields]
                    if len(targets) > 1:
                        row.append(snapshot.total_pss)
                    if self.mem_queue:
                        self.mem_queue.put(row)
                    else:
                        _append_row(mem_file, row)
                    # 整个目录一次即可。先保留本轮数据，归档失败也不能丢行或重放。
                    watched = config.get("pid_change_focus_package", ())
                    if any(targets[i] in watched for i in snapshot.changed) and not stopping():
                        device.adb.pull_file("/data/vendor/tombstones", directory)

            except Exception:
                logger.error("an exception hanpend in meminfo thread, reason unkown!")
                s = traceback.format_exc()
                logger.debug(s)
            finally:
                time_consume = time.time() - before
                logger.info("time consume for meminfos: " + str(time_consume))
                remaining = max(0, end_time - time.time())
                if remaining and not stopping():
                    self._stop_event.wait(min(max(0.01, self._interval - time_consume), remaining))

        logger.debug("stop event is set or timeout")


class MemMonitor:
    def __init__(self, device_id, packages, interval=1.0, timeout=24 * 60 * 60, mem_queue=None):
        self.device = AndroidDevice(
            device_id,
        )
        adb = require_local_adb(self.device)
        if not packages:
            packages = adb.get_foreground_process().split("#")
        self.packages = packages
        self.meminfo_package_collector = MemInfoPackageCollector(
            self.device, self.packages, interval, timeout, mem_queue
        )

    def start(self, start_time):
        if not RuntimeData.package_save_path:
            RuntimeData.package_save_path = os.path.join(
                os.path.abspath(os.path.join(os.getcwd(), "../..")),
                "results",
                self.packages[0],
                start_time,
            )
            if not os.path.exists(RuntimeData.package_save_path):
                os.makedirs(RuntimeData.package_save_path)
        self.start_time = start_time
        self.meminfo_package_collector.start(start_time)

    def stop(self):
        self.meminfo_package_collector.stop()

    def save(self):
        pass
