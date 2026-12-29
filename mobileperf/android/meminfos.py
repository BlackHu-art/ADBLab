"""
采集并解析 Android 设备及目标进程的内存指标。
"""

import csv
import math
import os
import re
import threading
import time
import traceback

from mobileperf.android.globaldata import RuntimeData
from mobileperf.android.process_target import process_file_segment
from mobileperf.android.tools.androiddevice import AndroidDevice, _shq, require_local_adb
from mobileperf.common.log import logger
from mobileperf.common.utils import TimeUtils

_KB_NUMBER = r"(?:\d{1,3}(?:,\d{3})+|\d+)"


def _mb(kb: str) -> float | str:
    """保留实际零值，过大或非有限的输入不能进入 CSV 和指标合计。"""
    value = float(kb.replace(",", ""))
    return round(value / 1024, 2) if math.isfinite(value) else ""


class MemInfoPackage:
    # 损坏的进程头也标志上一段结束，但只有完整身份才能作为目标样本。
    RE_PROCESS = re.compile(
        r"^[ \t]*\*\*[ \t]+MEMINFO[ \t]+in[ \t]+pid\b"
        r"(?:[ \t]+(\d+)[ \t]+\[([^\]\r\n]+)])?[^\n]*",
        re.MULTILINE,
    )
    # 只读取字段所在行的首个完整数值。后续列可能是 RSS，不能跨行或截取损坏的数字。
    _VALUE = rf"({_KB_NUMBER})(?:[kK]B?)?(?=[ \t\r\n]|$)"
    RE_TOTAL_PSS = re.compile(r"^[ \t]*TOTAL[ \t]+" + _VALUE, re.MULTILINE)
    RE_JAVA_HEAP = re.compile(r"^[ \t]*Java Heap:[ \t]*" + _VALUE, re.MULTILINE)
    RE_Native_HEAP = re.compile(r"^[ \t]*Native Heap:[ \t]*" + _VALUE, re.MULTILINE)
    RE_System = re.compile(r"^[ \t]*System:[ \t]*" + _VALUE, re.MULTILINE)

    pid = 0
    processName = ""
    datetime = ""
    totalAllocHeap = 0

    def __init__(self, dump, *, process: str | None = None):
        # 保持单独的回车所代表的行边界，避免把下一行数字拼进前一项。
        self.dump = dump.replace("\r\n", "\n").replace("\r", "\n")
        headers = list(self.RE_PROCESS.finditer(self.dump))
        if headers:
            # 同一包可能返回主进程和多个子进程。没有本轮独立的 PID 证据时不能猜测同名段。
            targets = [i for i, h in enumerate(headers) if process is None or h[2] == process]
            if len(targets) == 1 and headers[targets[0]][1] is not None:
                i = targets[0]
                header = headers[i]
                self.pid, self.processName = header.groups()
                end = headers[i + 1].start() if i + 1 < len(headers) else len(self.dump)
                self.dump = self.dump[header.end():end]
            else:
                self.dump = ""
        self._parse()

    def _pss_mb(self, field: re.Pattern[str]) -> float | str:
        match = field.search(self.dump)
        if not match:
            return ""
        return _mb(match[1])

    def _parse(self):
        """从进程级 dumpsys meminfo 输出中提取稳定的内存指标。

        不同 Android 版本的输出结构差异较大，此处优先提取较稳定且具有代表性的
        Total PSS、Java Heap、Native Heap 和 System 指标。
        """
        # 采集器只接受非零 TOTAL。明细缺样独立留空，实测零仍是有效数据点。
        self.totalPSS = self._pss_mb(self.RE_TOTAL_PSS) or 0
        self.javaHeap = self._pss_mb(self.RE_JAVA_HEAP)
        self.nativeHeap = self._pss_mb(self.RE_Native_HEAP)
        self.system = self._pss_mb(self.RE_System)

        total = self.RE_TOTAL_PSS.search(self.dump)
        if total:
            fields = self.dump[total.start():].partition("\n")[0].split()
            if len(fields) >= 4 and re.fullmatch(_KB_NUMBER, fields[-2]):
                self.totalAllocHeap = _mb(fields[-2]) or 0


class MemInfoDevice:
    """解析整机 dumpsys meminfo 输出。

    dumpsys meminfo 开销较大，采样间隔不宜过短；Android 对应实现位于
    ``frameworks/base/core/jni/android_os_Debug.cpp``。
    """

    # 部分系统不缩进或以 Tab 对齐。只在字段所在行取数，空字段不能借用下一行的值。
    _RAM_VALUE = rf":[ \t]*({_KB_NUMBER})(?=[ \t\r\nKk(]|$)"
    RE_TOTAL_MEMORY = re.compile(r"^[ \t]*Total RAM" + _RAM_VALUE, re.MULTILINE)
    RE_FREE_MEMORY = re.compile(r"^[ \t]*Free RAM" + _RAM_VALUE, re.MULTILINE)
    RE_USED_MEMORY = re.compile(r"^[ \t]*Used RAM" + _RAM_VALUE, re.MULTILINE)
    RE_PROCESS_MEMORY = re.compile(
        rf"^\s*(?P<pss>{_KB_NUMBER})\s*(?:K|kB):\s+"
        rf"(?:{_KB_NUMBER}\s*(?:K|kB):\s+)?"
        r"(?P<process>\S+)\s+\(pid\s+(?P<pid>\d+)(?:\s|\))"
    )

    def __init__(self, dump, packages=[]):
        self.totalmem = 0
        self.freemem: float | str = ""
        self.usedmem = 0
        self.datetime = ""
        self.dump = dump.replace("\r\n", "\n").replace("\r", "\n")
        self.packages = packages
        self.package_pid_pss_list = []
        self.total_pss: float | str = ""
        self._parse()

    def _parse(self):
        """解析并保存 Total RAM、Free RAM、Used RAM 及目标进程 PSS。"""
        match = self.RE_TOTAL_MEMORY.search(self.dump)
        if match:
            self.totalmem = _mb(match[1]) or 0
        match = self.RE_FREE_MEMORY.search(self.dump)
        if match:
            self.freemem = _mb(match[1])
        match = self.RE_USED_MEMORY.search(self.dump)
        if match:
            self.usedmem = _mb(match[1]) or 0

        logger.debug("整机内存总量 %s，已用 %s，可用 %s", self.totalmem, self.usedmem, self.freemem)
        lines = self.dump.splitlines()
        # 新版先输出 RSS；存在分类标题时只接纳进程 PSS 段，旧版无标题片段仍可解析。
        in_process_pss = not any(
            line.strip().startswith(("Total RSS by ", "Total PSS by ")) for line in lines
        )
        process_samples = {}
        for line in lines:
            if line.strip().endswith(":"):
                in_process_pss = line.strip() == "Total PSS by process:"
            if not in_process_pss:
                continue
            match = self.RE_PROCESS_MEMORY.match(line)
            if match:
                # 从行首读取第一列 PSS，避免双数值格式中的第二列抢先匹配。
                name = match["process"]
                process_samples[name] = None if name in process_samples else match
        total = 0.0
        for package in self.packages:
            # 子进程可能尚未启动，先填充空值以保持输出结构一致。
            mem_dic = {"package": package, "pid": "", "pss": ""}
            match = process_samples.get(package)
            if match:
                pss = _mb(match["pss"])
                mem_dic = {"package": package, "pid": match["pid"], "pss": str(pss)}
                if isinstance(pss, float):
                    total += pss
                    self.total_pss = total if math.isfinite(total) else ""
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
