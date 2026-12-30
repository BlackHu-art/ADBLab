"""
采集并解析 Android top 输出中的整机和目标进程 CPU 指标。
"""

import csv
import os
import re
import threading
import time
import traceback

from core.native_backend import native_backend
from mobileperf.android.globaldata import RuntimeData
from mobileperf.android.tools.androiddevice import AndroidDevice
from mobileperf.common.log import logger
from mobileperf.common.utils import FileUtils, TimeUtils


class DeviceCpuinfo:
    pass


class PckCpuinfo:
    """解析一次 top 输出中的整机和目标包 CPU 数据。

    进程 CPU 占用率直接取自 top；该值是采样时刻的瞬时值，底层数据通常来自
    ``/proc/<pid>/stat``。
    """

    # Android 8.0 及以上版本可能返回以下表头和汇总格式。
    # 表头：1:cpu 2:user 3:nice 4:sys 5:idle 6:iow 7:irq 8:sirq 9:host
    # 汇总：400%cpu 56%user 1%nice 46%sys 285%idle 0%iow 10%irq 2%sirq 0%host
    # 较旧版本可能返回：User 0%, System 0%, IOW 0%, IRQ 0%

    RE_CPU = re.compile(r"User (\d+)\%\, System (\d+)\%\, IOW (\d+)\%\, IRQ (\d+)\%")
    RE_CPU_O = re.compile(
        r"(\d+)\%cpu\s+(\d+)\%user\s+(\d+)\%nice\s+(\d+)\%sys\s+(\d+)\%idle\s+(\d+)\%iow\s+(\d+)\%irq\s+(\d+)\%sirq\s+(\d+)\%host"
    )

    def __init__(self, packages, source, sdkversion):
        """初始化解析器。

        :param packages: 需要统计的应用包名列表。
        :param source: ``adb shell top`` 的文本输出。
        """
        self.source = source
        self.sdkversion = sdkversion
        self.datetime = ""
        self.packages = packages or ()
        self.pid = 0
        self.uid = ""
        self.pck_cpu_rate = ""
        self.pck_pyc = ""
        self.uid_cpu_rate = ""
        # 同一应用可能包含多个进程，因此保留每个匹配进程的独立记录。
        # 记录字段包括时间、包名、PID、UID、进程 CPU、调度策略等信息。
        self.package_list = []

        self.system_rate = ""
        self.user_rate = ""
        self.nice_rate = ""
        self.idle_rate = ""
        self.iow_rate = ""
        self.irq_rate = ""
        self._parse_cpu_usage()
        self._parse_package()

    def _parse_package(self):
        """一次索引目标行，再按请求顺序生成记录。短行末尾的进程名不属于指标列。"""
        self._cpu_index, self._uid_index = 2, 8
        self.has_cpu_header = False
        targets = set(self.packages)
        matches: dict[str, tuple[str, str, str] | None] = {}
        name_index = -1
        lines = self.source.split("\n") if targets else ()
        for line in lines:
            if "PID" in line:
                # 排序标记也可出现在首列或紧贴 PID，先按同一规则拆列再判断表头。
                names = self._columns(line)
                if next(names, None) == "PID":
                    columns = {name.upper(): i for i, name in enumerate(names, 1)}
                    self._cpu_index = columns.get("%CPU", columns.get("CPU%", -1))
                    self.has_cpu_header |= self._cpu_index >= 0
                    self._uid_index = columns.get("UID", columns.get("USER", -1))
                    name_index = next((columns[k] for k in ("NAME", "ARGS", "CMD", "COMMAND")
                                       if k in columns), -1)
                    continue
            # ARGS 可包含命令参数。并行的 dumpsys meminfo 包名不能被识别成目标进程。
            # 无表头和旧系统短行沿用末列进程名，短行末尾不参与指标读取。
            values = line.split()
            if len(values) < 2:
                continue
            column = name_index if 0 < name_index < len(values) else len(values) - 1
            package = values[column]
            if package not in targets:
                continue
            pid = values[0]
            if not pid.isascii() or not pid.isdecimal() or not pid.strip("0"):
                continue
            values[column] = ""
            # 每行按当时的表头取值。没有目标用户身份时，后面的同名进程会使先前的匹配失效。
            uid = values[self._uid_index] if 0 <= self._uid_index < len(values) else ""
            cpu = values[self._cpu_index] if 0 <= self._cpu_index < len(values) else ""
            candidate = (pid, uid, cpu)
            if matches.setdefault(package, candidate) != candidate:
                matches[package] = None

        # 身份由本轮表头和目标集合唯一确定，再批量计算有效值和进程合计。
        rows = [matches.get(package) for package in self.packages]
        raw = [row[2].removesuffix("%") if row else "" for row in rows]
        rates = (int(self.user_rate), int(self.system_rate)) if self.user_rate else None
        device, measured, total = native_backend().samples.cpu(rates, raw)
        self.device_cpu_rate = device if device is not None else ""
        # 没有有效进程时保留旧属性的零值。单项有效但合计溢出时，CSV 该列必须留空。
        self.total_pid_cpu = total if total is not None else ("" if any(measured) else 0)
        logger.debug("整机 CPU %s，用户 %s，系统 %s", self.device_cpu_rate,
                     self.user_rate, self.system_rate)
        for package, row, cpu, valid in zip(self.packages, rows, raw, measured, strict=True):
            self.pid, self.uid, _ = row or ("", "", "")
            self.pck_cpu_rate = cpu if valid else ""
            if row and not self.datetime:
                self.datetime = TimeUtils.getCurrentTime()
            self.package_list.append({
                "package": package, "pid": self.pid, "pid_cpu": self.pck_cpu_rate, "uid": self.uid,
            })

    def _parse_cpu_usage(self):
        """根据 Android 版本解析 top 中的整机 CPU 汇总信息。"""
        if self.sdkversion < 26:  # Android 8.0 之前的输出格式
            match = self.RE_CPU.search(self.source)
            if match:
                self.user_rate = match.group(1)
                self.system_rate = match.group(2)
                self.iow_rate = match.group(3)
                self.irq_rate = match.group(4)
        else:  # Android 8.0 及以上版本的输出格式
            # 表头顺序与类定义处保留的 Android 8.0 输出样例一致。
            match = self.RE_CPU_O.search(self.source)
            if match:
                self.user_rate = match.group(2)
                self.nice_rate = match.group(3)
                self.system_rate = match.group(4)
                self.idle_rate = match.group(5)
                self.iow_rate = match.group(6)
                self.irq_rate = match.group(7)

    def get_cpucol_index(self):
        """返回 CPU 百分比字段在当前 top 输出中的列索引。"""
        return self._cpu_index

    def get_uidcol_index(self):
        """兼容 UID 和 USER 两种表头并返回对应列索引。"""
        return self._uid_index

    @staticmethod
    def _columns(line):
        return (token.strip("[]") for token in line.replace("[", " [").split())

    def get_col_index(self, s, col_name_list, default):
        """按候选列名查找 top 字段索引，未找到时返回默认值。"""
        for line in s.split("\n"):
            for index, token in enumerate(self._columns(line)):
                if token in col_name_list or (token == "%CPU" and "CPU]" in col_name_list):
                    return index
        return default


class CpuCollector:
    """通过 top 命令按固定间隔采集 CPU 信息。"""

    def __init__(self, device, packages, interval=1, timeout=24 * 60 * 60):
        """配置采集设备、目标包、采集间隔和最长运行时间。"""
        self.device = device
        self.packages = packages
        self._interval = interval
        self._timeout = timeout
        self._stop_event = threading.Event()
        self._run_event = RuntimeData.exit_event
        self._result_dir: str | None = None
        self.collect_package_cpu_thread: threading.Thread | None = None
        self.sdkversion = self.get_sdkversion()
        # 首条批处理命令本身就能采样，构造时不另发探测。
        self._batch_top = f"top -b -n 1 -d {self._interval:d}"
        self.top_cmd = self._batch_top
        logger.debug("sdk version : " + str(self.sdkversion))

    def get_sdkversion(self):
        sdk = self.device.adb.get_sdk_version()
        if sdk is None:
            sdk = 25
        return sdk

    def start(self, start_time):
        """启动后台线程采集 CPU 信息。"""
        if self.collect_package_cpu_thread is not None:
            if self.collect_package_cpu_thread.is_alive():
                raise RuntimeError("上一轮 CPU 采集线程尚未退出")
            self._stop_event.clear()
        self.top_cmd = self._batch_top
        self.collect_package_cpu_thread = threading.Thread(
            target=self._collect_package_cpu_thread,
            args=(start_time, RuntimeData.exit_event, RuntimeData.require_result_dir()),
            daemon=True,
        )
        self.collect_package_cpu_thread.start()
        logger.debug("INFO: CpuCollector start...")

    def stop(self):
        """取消有限时长的 top 查询，再等待采集线程结束。"""
        logger.debug("INFO: CpuCollector stop...")
        self._stop_event.set()
        worker = self.collect_package_cpu_thread
        if worker is not None and worker.is_alive():
            worker.join(timeout=2)

    def _cancelled(self) -> bool:
        return (
            self._stop_event.is_set() or self._run_event.is_set()
            or self._run_event is not RuntimeData.exit_event
        )

    def _read_top(self, command: str, timeout: float) -> str:
        # 重启会清除本地停止信号，旧请求的取消回调仍只认发起它的线程。
        worker = self.collect_package_cpu_thread

        def cancelled() -> bool:
            return worker is not self.collect_package_cpu_thread or self._cancelled()

        out = self.device.adb.run_shell_cmd(command, timeout=timeout, cancelled=cancelled)
        if self._stop_event.is_set() or not out:
            return ""
        if isinstance(out, bytes):
            out = out.decode("utf-8", errors="replace")
        return str(out).replace("\r", "")

    def _top_cpuinfo(self):
        if self._cancelled():
            return
        directory = self._result_dir or RuntimeData.require_result_dir()
        # 只有明确不支持批处理参数时才能尝试一次旧语法，两条命令共用采样预算。
        timeout = max(10, self._interval + 5)
        deadline = time.monotonic() + timeout
        command = self.top_cmd
        out = self._read_top(command, timeout)
        if command == self._batch_top and out.strip() in (
            'Invalid argument "-b"', 'top: Invalid argument "-b"',
        ):
            remaining = deadline - time.monotonic()
            if remaining <= 0 or self._cancelled():
                return
            command = f"top -n 1 -d {self._interval:d}"
            out = self._read_top(command, remaining)
        if not out.strip():
            logger.debug("top output is empty")
            return
        top_file = os.path.join(directory, "top.txt")
        with open(top_file, "a+", encoding="utf-8") as writer:
            writer.write(TimeUtils.getCurrentTime() + " top info:\n")
            writer.write(out + "\n\n")
        # 原始 top 文件超过 100 MB 时删除，避免长期采集占满磁盘。
        if FileUtils.get_FileSize(top_file) > 100:
            os.remove(top_file)
        # 迟到的原始输出只属于发起查询的目录，不能把旧语法或样本带入后续会话。
        if self._cancelled():
            return
        sample = PckCpuinfo(self.packages, out, self.sdkversion)
        if not (sample.has_cpu_header or sample.user_rate or sample.datetime):
            return
        self.top_cmd = command
        return sample

    def _collect_package_cpu_thread(
        self, start_time, owner: threading.Event | None = None, directory: str | None = None,
    ):
        """按指定间隔循环采集并保存 CPU 信息。"""
        self._run_event = owner or RuntimeData.exit_event
        if self._cancelled():
            return
        self._result_dir = directory or RuntimeData.require_result_dir()
        end_time = time.time() + self._timeout
        cpu_title = ["datetime", "device_cpu_rate%", "user%", "system%", "idle%"]
        cpu_file = os.path.join(self._result_dir, "cpuinfo.csv")
        for i in range(0, len(self.packages)):
            cpu_title.extend(["package", "pid", "pid_cpu%"])
        if len(self.packages) > 1:
            cpu_title.append("total_pid_cpu%")
        try:
            with open(cpu_file, "a+") as df:
                csv.writer(df, lineterminator="\n").writerow(cpu_title)
        except RuntimeError as e:
            logger.error(e)
        while not self._cancelled() and time.time() < end_time:
            before = time.time()
            try:
                logger.debug(
                    "---------------cpuinfos, into _collect_package_cpu_thread loop thread is : "
                    + str(threading.current_thread().name)
                )
                # top 命令自身包含采样间隔，因此需要扣除命令执行耗时。
                cpu_info = self._top_cpuinfo()
                after = time.time()
                time_consume = after - before
                logger.debug("  ============== time consume for cpu info : " + str(time_consume))
                if cpu_info is None or cpu_info.source == "" or not cpu_info.package_list:
                    logger.debug("cpuinfos, can't get cpu info, continue")
                    continue
                cpu_row = [
                    TimeUtils.getCurrentTime(),
                    str(cpu_info.device_cpu_rate),
                    cpu_info.user_rate,
                    cpu_info.system_rate,
                    cpu_info.idle_rate,
                ]
                for i in range(0, len(self.packages)):
                    if len(cpu_info.package_list) == len(self.packages):
                        cpu_row.extend(
                            [
                                cpu_info.package_list[i]["package"],
                                cpu_info.package_list[i]["pid"],
                                cpu_info.package_list[i]["pid_cpu"],
                            ]
                        )
                if len(self.packages) > 1:
                    # 全部缺样时不能画出虚假的零点。真实的 0% 仍参与合计。
                    measured = any(row["pid_cpu"] != "" for row in cpu_info.package_list)
                    cpu_row.append(cpu_info.total_pid_cpu if measured else "")
                # 按命令耗时校准休眠时间，保持整体采集频率稳定。
                logger.debug("INFO: CpuMonitor save cpu_device_list: " + str(cpu_row))
                try:
                    with open(cpu_file, "a+", encoding="utf-8") as df:
                        csv.writer(df, lineterminator="\n").writerow(cpu_row)
                except RuntimeError as e:
                    logger.error(e)

            except Exception as e:
                logger.error("an exception hanpend in cpu thread , reason unkown!, e:")
                logger.error(e)
                s = traceback.format_exc()
                logger.debug(s)  # 将异常堆栈写入调试日志。
            finally:
                # 写入失败也遵守采样预算，独立行不会带入下一轮；停止可立即打断等待。
                remaining = max(0, end_time - time.time())
                if remaining:
                    delay = max(0.01, self._interval - (time.time() - before))
                    self._stop_event.wait(min(delay, remaining))
        logger.debug("stop event is set or timeout")


class CpuMonitor:
    """管理 CPU 采集器及其结果目录。"""

    def __init__(self, device_id, packages, interval=5, timeout=24 * 60 * 60):
        self.device = AndroidDevice(device_id)
        self.packages = packages
        self.cpu_collector = CpuCollector(self.device, packages, interval, timeout)

    def start(self, start_time):
        """启动 CPU 监控并按需创建结果目录。"""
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
        self.cpu_collector.start(start_time)
        logger.debug("INFO: CpuMonitor has started...")

    def stop(self):
        self.cpu_collector.stop()
        logger.debug("INFO: CpuMonitor has stopped...")

    def save(self):
        pass
