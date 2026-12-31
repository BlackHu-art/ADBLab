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

    def __init__(self, dump, packages=()):
        self.datetime = ""
        self.dump = dump.replace("\r\n", "\n").replace("\r", "\n")
        self.packages = packages
        self.package_pid_pss_list = []
        values, pids, total = native_backend().samples.device_meminfo(self.dump, self.packages)
        self.totalmem, self.usedmem = values[0] or 0, values[2] or 0
        self.freemem = values[1] if values[1] is not None else ""
        self.total_pss = total if total is not None else ""
        logger.debug("整机内存总量 %s，已用 %s，可用 %s", self.totalmem, self.usedmem, self.freemem)
        for package, pid, pss in zip(self.packages, pids, values[3:], strict=True):
            mem_dic = {"package": package, "pid": pid,
                       "pss": str(pss) if pss is not None else ""}
            self.package_pid_pss_list.append(mem_dic)
            logger.debug(mem_dic)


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

    def _dumpsys_meminfo(self):
        """通过 dumpsys meminfo 获取整机和各进程内存，命令本身可能耗时数秒。"""
        directory = self._result_dir or RuntimeData.require_result_dir()
        time_old = time.time()
        out = self.device.adb.run_shell_cmd("dumpsys meminfo")
        meminfo_file = os.path.join(directory, "dumpsys_meminfo.txt")
        with open(meminfo_file, "a+", encoding="utf-8") as writer:
            writer.write(TimeUtils.getCurrentTime() + " dumpsys meminfo info:\n")
            writer.write(out + "\n\n")

        passedtime = time.time() - time_old  # 记录整机 meminfo 命令耗时。
        logger.debug("dumpsys meminfo time consume:" + str(passedtime))
        return MemInfoDevice(dump=out, packages=self.packages)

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

        def stopping() -> bool:
            return (
                self._stop_event.is_set() or run_event.is_set()
                or run_event is not RuntimeData.exit_event
            )

        if stopping():
            return
        directory = self._result_dir or RuntimeData.require_result_dir()
        config = RuntimeData.config_dic
        end_time = time.time() + self._timeout
        mem_list_titile = ["datatime", "total_ram(MB)", "free_ram(MB)"]
        pid_list_titile = ["datatime"]
        pss_detail_titile = [
            "datatime",
            "package",
            "pid",
            "pss",
            "java_heap",
            "native_heap",
            "system",
        ]
        for i in range(0, len(self.packages)):
            mem_list_titile.extend(["package", "pid", "pid_pss(MB)"])
            pid_list_titile.extend(["package", "pid"])
        if len(self.packages) > 1:
            mem_list_titile.append("total_pss(MB)")
        mem_file = os.path.join(directory, "meminfo.csv")
        pid_file = os.path.join(directory, "pid_change.csv")
        for package in self.packages:
            pss_detail_file = os.path.join(
                directory, f"pss_{process_file_segment(package)}.csv"
            )
            with open(pss_detail_file, "a+", encoding="utf-8") as df:
                csv.writer(df, lineterminator="\n").writerow(pss_detail_titile)
        try:
            with open(mem_file, "a+", encoding="utf-8") as df:
                csv.writer(df, lineterminator="\n").writerow(mem_list_titile)
                if self.mem_queue:
                    mem_file_dic = {"mem_file": mem_file}
                    self.mem_queue.put(mem_file_dic)

            with open(pid_file, "a+", encoding="utf-8") as df:
                csv.writer(df, lineterminator="\n").writerow(pid_list_titile)
        except RuntimeError as e:
            logger.error(e)
        starttime_stamp = TimeUtils.getTimeStamp(start_time, "%Y_%m_%d_%H_%M_%S")
        old_package_pid_pss_list = []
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
                logger.debug(
                    "-----------into _collect_mem_thread loop, thread is : "
                    + str(threading.current_thread().name)
                )
                collection_time = time.time()
                # 获取目标进程的详细内存信息。
                for package in self.packages:
                    if stopping():
                        return
                    mem_pck_snapshot = self._dumpsys_process_meminfo(package)
                    if 0 == mem_pck_snapshot.totalPSS:
                        logger.error(f"package total pss is 0:{package}")
                        continue
                    pss_detail_file = os.path.join(
                        directory, f"pss_{process_file_segment(package)}.csv"
                    )
                    pss_detail_list = [
                        TimeUtils.formatTimeStamp(collection_time),
                        package,
                        mem_pck_snapshot.pid,
                        mem_pck_snapshot.totalPSS,
                        mem_pck_snapshot.javaHeap,
                        mem_pck_snapshot.nativeHeap,
                        mem_pck_snapshot.system,
                    ]
                    with open(pss_detail_file, "a+", encoding="utf-8") as pss_writer:
                        writer_p = csv.writer(pss_writer, lineterminator="\n")
                        writer_p.writerow(pss_detail_list)

                # 按 dumpheap_freq 配置的间隔生成一次 heapdump。
                if stopping():
                    return
                if (before - starttime_stamp) > config["dumpheap_freq"] or first_dump:
                    first_dump = False
                    starttime_stamp = before
                    # 只清理本次清单中已成功归档的堆转储，失败文件留待收尾重试。
                    self.device.adb.cleanup_owned_heapdumps(directory, self.packages)
                    for package in self.packages:
                        if stopping():
                            return
                        self.device.adb.dumpheap(package, directory)
                # dumpsys meminfo 开销较大且可能推高 system_server CPU，因此降低采样频率。
                dumpsys_mem_times = dumpsys_mem_times + 1
                # 每十个普通采样周期执行一次整机 dumpsys meminfo。
                if dumpsys_mem_times % 10 == 0 or first_meminfo:
                    if stopping():
                        return
                    mem_device_snapshot = self._dumpsys_meminfo()
                    # 正常结果的 totalmem 不应为零，据此识别无效采样。
                    if (
                        mem_device_snapshot is None
                        or not mem_device_snapshot.package_pid_pss_list
                        or mem_device_snapshot.totalmem == 0
                    ):
                        logger.error("mem_device_snapshot is none")
                        # 无有效结果时回退计数，延后下一次整机采样。
                        dumpsys_mem_times = dumpsys_mem_times - 1
                        continue
                    first_meminfo = False
                    logger.debug(
                        "current time: "
                        + TimeUtils.getCurrentTime()
                        + ", processname: "
                        + ",total pss:"
                        + str(mem_device_snapshot.total_pss)
                    )
                    logger.debug("collection time in meminfo is : " + TimeUtils.getCurrentTime())
                    gather_list = [
                        TimeUtils.formatTimeStamp(collection_time),
                        mem_device_snapshot.totalmem,
                        mem_device_snapshot.freemem,
                    ]
                    pid_list = [TimeUtils.formatTimeStamp(collection_time)]
                    pid_change = False
                    for i in range(0, len(self.packages)):
                        if len(mem_device_snapshot.package_pid_pss_list) == len(self.packages):
                            gather_list.extend(
                                [
                                    mem_device_snapshot.package_pid_pss_list[i]["package"],
                                    mem_device_snapshot.package_pid_pss_list[i]["pid"],
                                    mem_device_snapshot.package_pid_pss_list[i]["pss"],
                                ]
                            )
                    if not old_package_pid_pss_list:
                        old_package_pid_pss_list = mem_device_snapshot.package_pid_pss_list
                        pid_change = True
                    else:
                        for i in range(0, len(self.packages)):
                            package = mem_device_snapshot.package_pid_pss_list[i]["package"]
                            if (
                                mem_device_snapshot.package_pid_pss_list[i]["pid"]
                                and old_package_pid_pss_list[i]["pid"]
                                != mem_device_snapshot.package_pid_pss_list[i]["pid"]
                            ):
                                pid_change = True
                                # 仅在上一次 PID 有效时处理进程切换。
                                if old_package_pid_pss_list[i]["pid"]:
                                    if (
                                        package
                                        and package in config["pid_change_focus_package"]
                                        and not stopping()
                                    ):
                                        # 仅为关注的包拉取可能存在的 tombstones 文件。
                                        self.device.adb.pull_file(
                                            "/data/vendor/tombstones", directory,
                                        )
                    if pid_change:
                        old_package_pid_pss_list = mem_device_snapshot.package_pid_pss_list
                        for i in range(0, len(self.packages)):
                            if len(old_package_pid_pss_list) == len(self.packages):
                                pid_list.extend(
                                    [
                                        old_package_pid_pss_list[i]["package"],
                                        old_package_pid_pss_list[i]["pid"],
                                    ]
                                )
                        try:
                            with open(pid_file, "a+", encoding="utf-8") as pid_writer:
                                writer_p = csv.writer(pid_writer, lineterminator="\n")
                                writer_p.writerow(pid_list)
                                logger.debug("write to file:" + pid_file)
                                logger.debug(pid_list)
                        except RuntimeError as e:
                            logger.error(e)
                    if len(self.packages) > 1:
                        gather_list.append(mem_device_snapshot.total_pss)
                    if self.mem_queue:
                        gather_list[0] = collection_time
                        self.mem_queue.put(gather_list)
                    if not self.mem_queue:  # 未提供上报队列时直接保存本地结果。
                        try:
                            with open(mem_file, "a+", encoding="utf-8") as mem_writer:
                                writer_p = csv.writer(mem_writer, lineterminator="\n")
                                writer_p.writerow(gather_list)
                                logger.debug("write to file:" + mem_file)
                                logger.debug(gather_list)
                        except RuntimeError as e:
                            logger.error(e)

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
