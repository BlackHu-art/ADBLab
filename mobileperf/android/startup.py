"""编排 MobilePerf 配置解析、监控器生命周期和采集结果收尾。"""

import argparse
import os
import queue
import re
import sys
import tempfile
import time
from configparser import ConfigParser
from contextlib import ExitStack
from functools import cached_property
from uuid import uuid4

from mobileperf.android.adb_execution import MobilePerfAdbExecutor
from mobileperf.android.cpu_top import CpuMonitor
from mobileperf.android.devicemonitor import DeviceMonitor
from mobileperf.android.fd import FdMonitor
from mobileperf.android.fps import FPSMonitor
from mobileperf.android.globaldata import RuntimeData
from mobileperf.android.logcat import LogcatMonitor
from mobileperf.android.meminfos import MemMonitor
from mobileperf.android.monkey import Monkey, MonkeyError
from mobileperf.android.process_status import ProcessStatusSampler
from mobileperf.android.process_target import is_safe_process_name
from mobileperf.android.report import Report, ReportError
from mobileperf.android.thread_num import ThreadNumMonitor
from mobileperf.android.tools.androiddevice import ADB, AndroidDevice, require_local_adb
from mobileperf.android.trafficstats import TrafficMonitor
from mobileperf.common.log import logger
from mobileperf.common.utils import FileUtils, TimeUtils
from services.performance_metadata import capture_metadata, write_metadata
from utils.app_metadata import APP_VERSION

_CONFIG_BOM_PREFIXES = ("\ufeff", "\xfe\xff", "\xff\xfe", "\xef\xbb\xbf")


def _create_result_directory(target: str) -> str:
    """独占本次采集目录。同秒重试只给目录追加随机后缀，保留原始采样时间。"""
    try:
        os.makedirs(target)
    except FileExistsError:
        parent, stamp = os.path.split(target)
        # 明确标识重试目录，元数据写入失败时结果查询仍能核对完整运行编号。
        return tempfile.mkdtemp(prefix=f"{stamp}_retry-", dir=parent)
    return target


def _remove_config_bom_prefix(content: str) -> str:
    """连续移除配置文件开头的 Unicode 或历史 BOM 表示。"""
    while content:
        for prefix in _CONFIG_BOM_PREFIXES:
            if prefix and content.startswith(prefix):
                content = content[len(prefix) :]
                break
        else:
            break
    return content


def _split_config_list(value: str) -> list[str]:
    """清理分号列表的首尾空白和空项，同时保留顺序与重复项。"""
    return [item.strip() for item in value.split(";") if item.strip()]


class StartUp:
    """管理单次 Android 性能采集会话的启动、等待和停止流程。"""

    _adb_execution: MobilePerfAdbExecutor | None = None
    _stop_called = False

    def __init__(self, device_id=None, package=None, interval=None, config_path=None):
        RuntimeData.begin_run()
        try:
            self._initialize(device_id, package, interval, config_path)
        except BaseException:
            # 配置解析也可能以 SystemExit 退出，此时尚未进入 run() 的收尾范围。
            RuntimeData.end_run()
            raise

    def _initialize(self, device_id, package, interval, config_path):
        top_dir = os.getcwd()
        if "android" in top_dir:
            top_dir = FileUtils.get_top_dir()
        RuntimeData.top_dir = top_dir
        logger.debug("RuntimeData.top_dir:" + top_dir)
        self.config_path = config_path
        self.config_dic = self.parse_data_from_config()
        RuntimeData.config_dic = self.config_dic
        # 显式参数优先于配置文件，便于上层按采集会话覆盖设备、包名和采样频率。
        self.serialnum = device_id if device_id is not None else self.config_dic["serialnum"]
        targets = package if package is not None else self.config_dic["package"]
        if not targets or any(not is_safe_process_name(p) for p in targets):
            raise ValueError("性能采集包含无效的包名或进程名。")
        if ":" in targets[0]:
            raise ValueError("性能采集必须将主进程包名放在第一项。")
        # 仅本轮执行列表按完整进程名保序去重，保留原配置和调用方传入的列表。
        self.packages = list(dict.fromkeys(targets))
        self.frequency = interval if interval is not None else self.config_dic["frequency"]
        self.timeout = self.config_dic["timeout"]
        self.exceptionlog_list = self.config_dic["exceptionlog"]
        self.device = AndroidDevice(self.serialnum)
        self.stop_file = os.environ.get("MOBILEPERF_STOP_FILE", "")
        RuntimeData.packages = self.packages

        self._init_queue()
        self.monitors = []
        self.logcat_monitor = None

    def _init_queue(self):
        """创建各类性能指标的进程内消息队列。"""
        self.cpu_queue = queue.Queue()
        self.mem_queue = queue.Queue()
        self.power_queue = queue.Queue()
        self.traffic_queue = queue.Queue()
        self.fps_queue = queue.Queue()
        self.activity_queue = queue.Queue()
        self.fd_queue = queue.Queue()
        self.thread_queue = queue.Queue()

    def get_queue_dic(self):
        """返回监控器与数据处理器约定的队列映射。"""
        queue_dic = {}
        queue_dic["cpu_queue"] = self.cpu_queue
        queue_dic["mem_queue"] = self.mem_queue
        queue_dic["power_queue"] = self.power_queue
        queue_dic["traffic_queue"] = self.traffic_queue
        queue_dic["fps_queue"] = self.fps_queue
        queue_dic["fd_queue"] = self.fd_queue
        queue_dic["thread_queue"] = self.thread_queue
        queue_dic["activity_queue"] = self.activity_queue
        return queue_dic

    def add_monitor(self, monitor):
        self.monitors.append(monitor)

    def remove_monitor(self, monitor):
        self.monitors.remove(monitor)

    def parse_data_from_config(self):
        """读取并校验包名、采样频率、设备序列号等采集配置。"""
        config_dic = {}
        configpath = self.config_path or os.path.join(
            RuntimeData.require_top_dir(), "mobileperf", "config.conf"
        )
        logger.debug(f"configpath:{configpath}")
        if not os.path.isfile(configpath):
            logger.error("the config file didn't exist: " + configpath)
            raise RuntimeError("the config file didn't exist: " + configpath)
        # 显式使用 UTF-8，避免 Windows 默认编码导致配置解析失败。
        with open(configpath, encoding="utf-8") as f:
            content = _remove_config_bom_prefix(f.read())
        # interpolation=None 关闭 % 插值，避免配置值含 % 时被当作插值语法抛错。
        paser = ConfigParser(interpolation=None)
        paser.read_string(content, source=configpath)
        config_dic = self.check_config_option(config_dic, paser, "Common", "package")
        config_dic = self.check_config_option(
            config_dic, paser, "Common", "pid_change_focus_package"
        )
        config_dic = self.check_config_option(config_dic, paser, "Common", "frequency")
        config_dic = self.check_config_option(config_dic, paser, "Common", "dumpheap_freq")
        config_dic = self.check_config_option(config_dic, paser, "Common", "timeout")
        config_dic = self.check_config_option(config_dic, paser, "Common", "serialnum")
        config_dic = self.check_config_option(config_dic, paser, "Common", "mailbox")
        config_dic = self.check_config_option(config_dic, paser, "Common", "exceptionlog")
        config_dic = self.check_config_option(config_dic, paser, "Common", "save_path")
        config_dic = self.check_config_option(config_dic, paser, "Common", "phone_log_path")

        # 读取 Monkey 压力测试配置。
        config_dic = self.check_config_option(config_dic, paser, "Common", "monkey")
        for option in self._monkey_config_options():
            config_dic = self.check_config_option(config_dic, paser, "Common", option)
        config_dic = self.check_config_option(config_dic, paser, "Common", "main_activity")
        config_dic = self.check_config_option(config_dic, paser, "Common", "activity_list")

        logger.debug(config_dic)
        return config_dic

    def check_config_option(self, config_dic, parse, section, option):
        if parse.has_option(section, option):
            try:
                config_dic[option] = parse.get(section, option)
                if option == "frequency" or option in self._monkey_int_options():
                    config_dic[option] = (int)(parse.get(section, option))
                if option == "dumpheap_freq":  # 配置值使用分钟，运行时统一转换为秒。
                    config_dic[option] = (int)(parse.get(section, option)) * 60
                if option == "timeout":  # 配置值使用分钟，运行时统一转换为秒。
                    config_dic[option] = (int)(parse.get(section, option)) * 60
                if option in ["package", "exceptionlog", "phone_log_path"]:
                    config_dic[option] = _split_config_list(parse.get(section, option))
                elif option in ["main_activity", "activity_list"]:
                    config_dic[option] = (
                        parse.get(section, option).strip().replace("\n", "").split(";")
                    )
                elif option in [
                    "space_size_check_path",
                    "pid_change_focus_package",
                    "watcher_users",
                ]:
                    config_dic[option] = parse.get(section, option).split(";")
            except Exception:  # 配置值格式错误时沿用既有失败处理。
                if option != "serialnum":
                    logger.debug("config option error:" + option)
                    self._config_error()
                else:
                    config_dic[option] = ""
        else:  # 未配置的可选项使用默认值，必填项进入错误处理。
            if option in self._optional_config_defaults():
                config_dic[option] = self._optional_config_defaults()[option]
            elif option not in [
                "serialnum",
                "main_activity",
                "activity_list",
                "pid_change_focus_package",
                "shell_file",
            ]:
                logger.debug("config option error:" + option)
                self._config_error()
            else:
                config_dic[option] = ""
        return config_dic

    @staticmethod
    def _monkey_config_options():
        return [
            "monkey_throttle",
            "monkey_seed",
            "monkey_ignore_crashes",
            "monkey_ignore_timeouts",
            "monkey_ignore_security",
            "monkey_kill_after_error",
            "monkey_pct_touch",
            "monkey_pct_motion",
            "monkey_pct_trackball",
            "monkey_pct_nav",
            "monkey_pct_majornav",
            "monkey_pct_syskeys",
            "monkey_pct_appswitch",
            "monkey_pct_anyevent",
            "monkey_pct_flip",
            "monkey_pct_pinchzoom",
        ]

    @staticmethod
    def _monkey_int_options():
        return {
            "monkey_throttle",
            "monkey_seed",
            "monkey_pct_touch",
            "monkey_pct_motion",
            "monkey_pct_trackball",
            "monkey_pct_nav",
            "monkey_pct_majornav",
            "monkey_pct_syskeys",
            "monkey_pct_appswitch",
            "monkey_pct_anyevent",
            "monkey_pct_flip",
            "monkey_pct_pinchzoom",
        }

    @staticmethod
    def _optional_config_defaults():
        return {
            "monkey_throttle": 500,
            "monkey_seed": 1000000,
            "monkey_ignore_crashes": "true",
            "monkey_ignore_timeouts": "true",
            "monkey_ignore_security": "true",
            "monkey_kill_after_error": "true",
            "monkey_pct_touch": 15,
            "monkey_pct_motion": 5,
            "monkey_pct_trackball": 0,
            "monkey_pct_nav": 40,
            "monkey_pct_majornav": 30,
            "monkey_pct_syskeys": 5,
            "monkey_pct_appswitch": 0,
            "monkey_pct_anyevent": 5,
            "monkey_pct_flip": 0,
            "monkey_pct_pinchzoom": 0,
        }

    def _monkey_options(self):
        def _enabled(key):
            return str(self.config_dic.get(key, "true")).lower() == "true"

        return {
            "throttle_ms": self.config_dic.get("monkey_throttle", 500),
            "seed": self.config_dic.get("monkey_seed", 1000000),
            "ignore_crashes": _enabled("monkey_ignore_crashes"),
            "ignore_timeouts": _enabled("monkey_ignore_timeouts"),
            "ignore_security": _enabled("monkey_ignore_security"),
            "kill_after_error": _enabled("monkey_kill_after_error"),
            "pct_touch": self.config_dic.get("monkey_pct_touch", 15),
            "pct_motion": self.config_dic.get("monkey_pct_motion", 5),
            "pct_trackball": self.config_dic.get("monkey_pct_trackball", 0),
            "pct_nav": self.config_dic.get("monkey_pct_nav", 40),
            "pct_majornav": self.config_dic.get("monkey_pct_majornav", 30),
            "pct_syskeys": self.config_dic.get("monkey_pct_syskeys", 5),
            "pct_appswitch": self.config_dic.get("monkey_pct_appswitch", 0),
            "pct_anyevent": self.config_dic.get("monkey_pct_anyevent", 5),
            "pct_flip": self.config_dic.get("monkey_pct_flip", 0),
            "pct_pinchzoom": self.config_dic.get("monkey_pct_pinchzoom", 0),
        }

    def _config_error(self):
        logger.error("config error, please config it correctly")
        sys.exit(1)

    @cached_property
    def _run_id(self) -> str:
        """目录与元数据使用同一随机编号，命令行独立启动时也隔离同秒结果。"""
        run_id = os.environ.get("MOBILEPERF_RUN_ID", "")
        return run_id if re.fullmatch(r"[a-f0-9]{32}", run_id) else uuid4().hex

    def run(self, time_out=None) -> int:
        """返回进程退出码。主动停止正常退出，预检失败返回非零，所有路径释放执行器。"""
        with ExitStack() as cleanup:
            # 先停止监控器，再关闭执行器；任一步失败也须释放本次运行状态。
            cleanup.callback(self._end_run)
            adb = require_local_adb(self.device)
            execution = MobilePerfAdbExecutor(
                ADB.get_adb_path, self.serialnum, RuntimeData.exit_event, self.stop_file or ""
            )
            cleanup.callback(execution.close)
            self._adb_execution = execution
            RuntimeData.adb_execution = execution
            adb._execution = execution
            self._stop_called = False
            try:
                execution.start()
                if execution.stop_requested():
                    return 0
                return self._run_collection(time_out)
            finally:
                if self.monitors and not self._stop_called:
                    self.stop()

    def _end_run(self) -> None:
        """预检即退出时也封闭旧对象的停止入口，避免它操作下一次运行。"""
        self._stop_called = True
        RuntimeData.end_run()

    def _run_collection(self, time_out=None) -> int:
        """启动所有采集器并等待超时、停止文件或异常退出信号。"""
        self._stop_called = False
        self._exit_event = RuntimeData.exit_event
        adb = require_local_adb(self.device)
        monkey_monitor = None
        # 启动采集前检查目标设备是否可用。
        if not self.serialnum:
            # 未指定设备序列号时，由 ADB 使用当前连接设备。
            logger.info("serialnum in config file is null,default get connected phone")
        is_device_connect = False
        for i in range(0, 5):
            if self._adb_execution is not None and self._adb_execution.stop_requested():
                return 0
            if adb.is_connected(self.serialnum):
                is_device_connect = True
                break
            else:
                logger.warning("性能采集未找到目标设备，正在重试。")
                if self._wait_for_stop(2):
                    return 0
        if not is_device_connect:
            logger.error("性能采集无法连接目标设备，请检查连接后重试。")
            return 1
        # 应用安装状态仅在会话启动时检查一次。
        installed = adb.is_app_installed(self.packages[0])
        if self._adb_execution is not None and self._adb_execution.stop_requested():
            return 0
        if installed is None:
            logger.error("无法核实设备应用清单，请检查连接及调试授权。")
            return 1
        if not installed:
            logger.error("未在目标设备上找到待测应用，请检查包名和安装状态。")
            return 1
        try:
            self.add_monitor(
                CpuMonitor(self.serialnum, self.packages, self.frequency, self.timeout)
            )
            self.add_monitor(
                MemMonitor(self.serialnum, self.packages, self.frequency, self.timeout)
            )
            self.add_monitor(
                TrafficMonitor(self.serialnum, self.packages, self.frequency, self.timeout)
            )
            # 软件电量估算误差较大，当前采集流程不启用该监控器。
            self.add_monitor(
                FPSMonitor(self.serialnum, self.packages[0], self.frequency, self.timeout)
            )
            # 高版本 Android 可能限制文件描述符读取权限，监控器自行处理采集失败。
            process_samples = ProcessStatusSampler(
                adb, self.packages[0], self.frequency,
            )
            self.add_monitor(
                FdMonitor(
                    self.serialnum, self.packages[0], self.frequency, self.timeout,
                    process_samples=process_samples,
                )
            )
            self.add_monitor(
                ThreadNumMonitor(
                    self.serialnum, self.packages[0], self.frequency, self.timeout,
                    process_samples=process_samples,
                )
            )
            if self.config_dic["monkey"] == "true":
                monkey_monitor = Monkey(
                    self.serialnum,
                    self.packages[0],
                    timeout=self.timeout,
                    **self._monkey_options(),
                )
                self.add_monitor(monkey_monitor)
            if self.config_dic["main_activity"] and self.config_dic["activity_list"]:
                self.add_monitor(
                    DeviceMonitor(
                        self.serialnum,
                        self.packages[0],
                        self.frequency,
                        self.config_dic["main_activity"],
                        self.config_dic["activity_list"],
                        RuntimeData.exit_event,
                    )
                )

            if len(self.monitors):
                if self._adb_execution is not None and self._adb_execution.stop_requested():
                    return 0
                start_time = TimeUtils.getCurrentTimeUnderline()
                RuntimeData.start_time = start_time
                timeout = time_out if time_out is not None else self.config_dic["timeout"]
                self._metadata_timeout_seconds = timeout
                endtime = time.monotonic() + timeout
                root = self.config_dic["save_path"] or os.path.join(
                    RuntimeData.require_top_dir(), "results",
                )
                package_dir = os.path.join(root, self.packages[0])
                RuntimeData.package_save_path = _create_result_directory(
                    os.path.join(package_dir, f"{start_time}_{self._run_id}"),
                )
                self.clear_heapdump()
                self.save_device_info()
                for monitor in self.monitors:
                    if self._collection_finished(endtime):
                        break
                    # 可选指标允许部分失败；用户明确启用的 Monkey 必须真实启动。
                    try:
                        monitor.start(start_time)
                    except Exception as e:
                        logger.error(e)
                        if monitor is monkey_monitor:
                            raise MonkeyError("Monkey 启动失败，已停止本次采集。") from e
                if monkey_monitor is not None:
                    monkey_monitor.raise_if_failed()
                # Logcat 具有独立的阻塞读取生命周期，因此与其他监控器分开管理。
                stopping_before_logcat = self._collection_finished(endtime)
                if not stopping_before_logcat:
                    try:
                        self.logcat_monitor = LogcatMonitor(self.serialnum, self.packages[0])
                        # 仅在配置异常关键字后注册异常日志处理器。
                        if self.exceptionlog_list:
                            self.logcat_monitor.set_exception_list(self.exceptionlog_list)
                            self.logcat_monitor.add_log_handle(self.logcat_monitor.handle_exception)
                        stopping_before_logcat = self._wait_for_stop(
                            min(1, max(0, endtime - time.monotonic())),
                        ) or self._collection_finished(endtime)
                        if not stopping_before_logcat:
                            self.logcat_monitor.start(start_time)
                    except Exception as e:
                        logger.error(e)

                while not stopping_before_logcat and time.monotonic() < endtime:
                    # 测试过程中优先响应应用异常或外部停止信号。
                    if self.check_exit_signal_quit():
                        logger.error("app " + str(self.packages[0]) + " exit signal, quit!")
                        break
                    if self.check_stop_file_quit():
                        logger.info("stop file detected, finish mobileperf and create report")
                        break
                    if monkey_monitor is not None:
                        monkey_monitor.raise_if_failed()
                    if self._wait_for_stop(min(self.frequency, max(0, endtime - time.monotonic()))):
                        break
                if monkey_monitor is not None:
                    monkey_monitor.raise_if_failed()
                logger.debug("time is up,finish!!!")
                self.stop()
                if monkey_monitor is not None:
                    # reader 在 stop() 内完成退出，最后检查其晚到的失败结果。
                    monkey_monitor.raise_if_failed()
        except (MonkeyError, ReportError):
            # 先保留已采集的数据并回收其他监控器，再让父进程收到非零退出。
            if not self._stop_called:
                self.stop()
            raise
        except KeyboardInterrupt:  # 捕获命令行中断并执行统一收尾。
            logger.debug(" catch keyboardInterrupt, goodbye!!!")
            self.stop()
        except Exception as e:
            logger.error("Exception in run")
            logger.error(e)
            raise
        return 0

    def _collection_finished(self, deadline: float) -> bool:
        """启动各监控器前复核同一截止时间，已耗尽预算或收到停止信号时只做收尾。"""
        return time.monotonic() >= deadline or self._wait_for_stop(0)

    def _wait_for_stop(self, seconds: float) -> bool:
        """等待采样间隔；退出事件立即唤醒，外部停止文件最多等待一轮短检查。"""
        deadline = time.monotonic() + max(0.0, seconds)
        while True:
            if self._exit_event.is_set() or self.check_stop_file_quit():
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            self._exit_event.wait(min(0.1, remaining))

    def clear_heapdump(self):
        """仅清理当前受管清单中已归档的历史文件；无归属记录的旧文件保留。"""
        # 只读取本次独占目录的清单，不按时间戳推断相邻运行的文件归属。
        directory = RuntimeData.package_save_path
        if not directory or os.path.islink(directory) or not os.path.isdir(directory):
            return
        require_local_adb(self.device).cleanup_owned_heapdumps(
            directory, self.packages, older_than_days=3,
        )

    def stop(self):
        """停止监控器、生成报告并回收本次采集产生的设备侧文件。"""
        if self._stop_called:
            return
        self._stop_called = True
        try:
            self._stop_collection()
        finally:
            # 直接调用 stop() 时没有 run() 持有执行器和运行状态。
            if self._adb_execution is None:
                RuntimeData.end_run()

    def _stop_collection(self):
        if self._adb_execution is not None:
            self._adb_execution.begin_cleanup()
        monkey_failure = None
        report_failure = None
        for monitor in self.monitors:
            try:
                monitor.stop()
            except Exception as e:  # 单个监控器停止失败不得阻断其余监控器的清理。
                logger.error(e)
                if isinstance(e, MonkeyError):
                    monkey_failure = e

        try:
            if self.logcat_monitor:
                self.logcat_monitor.stop()
        except Exception as e:
            logger.error("stop exception for logcat monitor")
            logger.error(e)
        # 监控器构造后可能已取消或建目录失败。此时没有可归档的采集，禁止访问工作目录。
        directory = RuntimeData.package_save_path
        if not directory:
            if monkey_failure is not None:
                raise monkey_failure
            return
        try:
            # 将测试时长追加到设备信息文件。
            cost_time = round(
                (float)(
                    time.time()
                    - TimeUtils.getTimeStamp(RuntimeData.start_time, TimeUtils.UnderLineFormatter)
                )
                / 3600,
                2,
            )
            self.add_device_info("test cost time:", str(cost_time) + "h")
        except Exception as e:
            logger.error("add test cost time failed")
            logger.error(e)
        try:
            # 根据 CSV 采集结果生成 Excel 汇总文件。
            Report(directory, self.packages)
        except Exception as e:
            logger.error("create report failed")
            logger.error(e)
            report_failure = e
        try:
            self.pull_heapdump()
        except Exception as e:
            logger.error("pull heapdump failed")
            logger.error(e)
        try:
            self.pull_log_files()
        except Exception as e:
            logger.error("pull log files failed")
            logger.error(e)
        if monkey_failure is not None:
            raise monkey_failure
        if isinstance(report_failure, ReportError):
            raise report_failure
        if report_failure is not None:
            raise ReportError("性能报告生成失败，已保留采集数据。") from report_failure

    def pull_heapdump(self):
        """重试本次精确清单中的堆转储，未知设备文件不参与拉取或清理。"""
        directory = RuntimeData.require_result_dir()
        require_local_adb(self.device).pull_owned_heapdumps(directory, self.packages)

    def pull_log_files(self):
        """将配置的设备日志目录拉取到本次结果目录。"""
        if self.config_dic["phone_log_path"]:
            adb = require_local_adb(self.device)
            directory = RuntimeData.require_result_dir()
            for src_path in self.config_dic["phone_log_path"]:
                adb.pull_file(src_path, directory)

    def save_device_info(self):
        """采样前冻结白名单环境；旧文本沿用格式，结构化附件不含设备身份。

        查询沿用当前采集执行器及停止边界，每项最多三秒、整体最多十五秒。
        元数据不可用只记录未知状态，不阻止后续可运行的指标采集。
        """
        # 调用边界已连接 ADB 并创建结果目录；固定局部值供后续查询闭包使用。
        adb = require_local_adb(self.device)
        directory = RuntimeData.require_result_dir()
        run_id = self._run_id
        captured_at = time.time()
        sampling = {
            "frequency_seconds": self.frequency,
            "timeout_seconds": getattr(self, "_metadata_timeout_seconds", self.timeout),
            "dumpheap_seconds": self.config_dic.get("dumpheap_freq", 3600),
            "monkey_enabled": self.config_dic.get("monkey") == "true",
            "monkey_config": self._monkey_options(),
        }
        raw_outputs = {}
        deadline = time.monotonic() + 15

        def cancelled():
            execution = self._adb_execution
            return RuntimeData.exit_event.is_set() or (
                execution is not None and execution.stop_requested()
            )

        def query(command):
            remaining = deadline - time.monotonic()
            if remaining <= 0 or cancelled():
                return ""
            output = adb.run_shell_cmd(
                command, timeout=min(3, remaining), cancelled=cancelled,
            )
            raw_outputs[command] = output
            return output

        try:
            metadata = capture_metadata(
                query=query, run_id=run_id, target_processes=self.packages,
                sampling=sampling, collector_version=APP_VERSION, captured_at=captured_at,
            )
            write_metadata(directory, metadata)
            if metadata["status"] != "complete":
                logger.warning("运行元数据不完整，部分版本或设备环境未知")
        except (OSError, ValueError):
            logger.warning("运行元数据无法保存，采集结果将保留未知环境状态")

        # 原始包详情仅继续进入既有文本文件，不进入新附件或跨重启结果索引。
        device_file = os.path.join(directory, "device_test_info.txt")
        with open(device_file, "w+", encoding="utf-8") as writer:
            writer.write("device serialnum:" + self.serialnum + "\n")
            writer.write(
                "device model:" + raw_outputs.get("getprop ro.product.brand", "") + " "
                + raw_outputs.get("getprop ro.product.model", "") + "\n"
            )
            writer.write("test package:" + self.packages[0] + "\n")
            writer.write(
                "system version:" + raw_outputs.get("getprop ro.build.version.release", "")
                + "\n"
            )
            writer.write(
                "test package ver:"
                + raw_outputs.get(f"dumpsys package {self.packages[0].split(':', 1)[0]}", "")
                + "\n"
            )

    def add_device_info(self, key, value):
        device_file = os.path.join(RuntimeData.require_result_dir(), "device_test_info.txt")
        with open(device_file, "a+", encoding="utf-8") as writer:
            writer.write(key + ":" + value + "\n")

    def check_exit_signal_quit(self):
        if RuntimeData.exit_event.is_set():
            return True
        else:
            return False

    def check_stop_file_quit(self):
        return bool(self.stop_file and os.path.exists(self.stop_file))


class App:
    """保存应用包名、名称和版本信息的轻量数据对象。"""

    def __init__(self, package, name="", version=""):
        self.package = package
        self.name = name
        self.version = version


def run_collection(config_path: str | None) -> int:
    """源码和冻结入口共用采集准入，扩展缺失时不创建会话或接触设备。"""
    from core.native_backend import native_backend

    try:
        native_backend()
    except (RuntimeError, ValueError) as error:
        print(str(error), file=sys.stderr, flush=True)
        return 1
    return StartUp(config_path=config_path).run()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run mobileperf collection")
    parser.add_argument("--config", default=None, help="Path to mobileperf config file")
    args = parser.parse_args()
    if exit_code := run_collection(args.config):
        sys.exit(exit_code)
