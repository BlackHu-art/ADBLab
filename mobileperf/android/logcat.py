"""采集设备 logcat，并提取异常日志和应用启动耗时。"""

import csv
import math
import os
import time

from mobileperf.android.globaldata import RuntimeData
from mobileperf.android.tools.androiddevice import AndroidDevice, require_local_adb
from mobileperf.common.basemonitor import Monitor
from mobileperf.common.log import logger
from mobileperf.common.utils import FileUtils, TimeUtils, ms2s


class LogcatMonitor(Monitor):
    """管理设备 logcat 的启动、停止和实时回调。"""

    def __init__(self, device_id, package=None, **regx_config):
        """初始化目标设备、进程过滤条件和日志匹配配置。

        :param str device_id: 设备标识
        :param list package : 监控的进程列表，列表为空时，监控所有进程
        :param dict regx_config : 按配置标识注册的日志正则表达式
        """
        super().__init__(**regx_config)
        self.package = package
        self.device_id = device_id
        self.device = AndroidDevice(device_id)
        self._adb = require_local_adb(self.device)
        self._run_event = RuntimeData.exit_event
        self.running = False  # 标记 logcat 是否已经启动。
        self.launchtime = LaunchTime(self.device_id, self.package or "")
        self.exception_log_list = []
        self.start_time = None

        self.append_log_line_num = 0
        self.file_log_line_num = 0
        self.log_file_create_time = None

    def start(self, start_time):
        """一次启动只注册一个回调，失败时允许调用方重试。"""
        if self.running:
            return
        if self._run_event is not RuntimeData.exit_event or self._run_event.is_set():
            return
        directory = RuntimeData.require_result_dir()
        self.add_log_handle(self.launchtime.handle_launchtime)
        logger.debug("logcatmonitor start...")
        try:
            # 客户端和 reader 启动后即可交还控制权，首行日志由 reader 异步接收。
            self._adb.start_logcat(directory, [], " -b all")
            self.start_time = start_time
            self.running = True
        finally:
            if not self.running:
                self.remove_log_handle(self.launchtime.handle_launchtime)

    def stop(self):
        """移除回调并停止设备 logcat 进程。

        先停止采集再摘除回调。预热期间可能只有异常处理器已经注册，
        取消和重复停止均只移除本监控器实际持有的回调。
        """
        logger.debug("logcat monitor: stop...")
        adb = self._adb
        adb.stop_logcat()
        if self.launchtime.handle_launchtime in adb._logcat_handle:
            self.remove_log_handle(self.launchtime.handle_launchtime)
        logger.debug("logcat monitor: stopped")
        if self.exception_log_list and self.handle_exception in adb._logcat_handle:
            self.remove_log_handle(self.handle_exception)
        self.running = False

    def parse(self, file_path):
        pass

    def set_exception_list(self, exception_log_list):
        self.exception_log_list = exception_log_list

    def add_log_handle(self, handle):
        """添加实时日志处理器，每产生一条日志就调用一次。"""
        self._adb._logcat_handle.append(handle)

    def remove_log_handle(self, handle):
        """删除已经注册的实时日志处理器。"""
        self._adb._logcat_handle.remove(handle)

    def handle_exception(self, log_line):
        """匹配最新日志中的异常关键字，并保存异常文本和旧进程堆栈。"""

        # 同一行可命中多个重叠关键词，只保存一次，避免阻塞 reader 的堆栈查询重复执行。
        if not any(tag and tag in log_line for tag in self.exception_log_list):
            return
        directory = RuntimeData.package_save_path
        pid = RuntimeData.old_pid
        if not directory or self._run_event is not RuntimeData.exit_event:
            return
        with open(os.path.join(directory, "exception.log"), "a", encoding="utf-8") as output:
            output.write(log_line + "\n")
        if pid:
            # 前一次 PID 可能已退出。查询期间也要检查停止和会话切换，不能追到新进程。
            process_stack_log_file = os.path.join(
                directory,
                f"process_stack_{self.package}_{TimeUtils.getCurrentTimeUnderline()}.log",
            )
            self._adb.get_process_stack_from_pid(
                pid,
                process_stack_log_file,
                timeout=2,
                cancelled=lambda: (
                    not getattr(self._adb, "_logcat_running", False)
                    or self._run_event.is_set()
                    or self._run_event is not RuntimeData.exit_event
                ),
            )


class LaunchTime:
    def __init__(self, deviceid, packagename=""):
        self._run_event = RuntimeData.exit_event
        self.packagename = packagename

    def handle_launchtime(self, log_line):
        """解析最新的 Activity 启动或 fully drawn 日志，并写入启动记录。"""
        ltag = ""
        if "am_activity_launch_time" in log_line or "am_activity_fully_drawn_time" in log_line:
            # 同时兼容普通启动和 fully drawn 两种系统事件。
            if "am_activity_launch_time" in log_line:
                ltag = "normal launch"
            elif "am_activity_fully_drawn_time" in log_line:
                ltag = "fullydrawn launch"
        if ltag:
            content = []
            timestamp = time.time()
            content.append(TimeUtils.formatTimeStamp(timestamp))
            temp_list = log_line.split()[-1].replace("[", "").replace("]", "").split(",")[2:5]
            for i in range(len(temp_list)):
                content.append(temp_list[i])
            content.append(ltag)
            if len(content) == 5:
                content = self.trim_value(content)
                if content:
                    self.update_launch_list(content, timestamp)

    def trim_value(self, content):
        """拒绝缺失和非有限的时间，不将设备原文或转换异常写入开发日志。"""
        try:
            current, total = float(content[2]), float(content[3])
        except (ValueError, TypeError):
            return []
        if not math.isfinite(current) or not math.isfinite(total):
            return []
        content[2], content[3] = ms2s(current), ms2s(total)
        return content

    def update_launch_list(self, content, timestamp):
        """按实际文件状态补写一次表头，重启后继续追加，不在内存中积压失败行。"""
        directory = RuntimeData.package_save_path
        if not directory or self._run_event is not RuntimeData.exit_event:
            return
        path = os.path.join(directory, "launch_logcat.csv")
        with open(path, "a", encoding="utf-8", newline="") as output:
            writer = csv.writer(output, lineterminator="\n")
            if output.tell() == 0:
                writer.writerow((
                    "datetime", "packagenme/activity", "this_time(s)",
                    "total_time(s)", "launchtype",
                ))
            writer.writerow(content)


if __name__ == "__main__":
    logcat_monitor = LogcatMonitor("85I7UO4PFQCINJL7", "com.yunos.tv.alitvasr")
    # 仅在配置异常关键字时注册异常日志处理器。
    exceptionlog_list = ["fatal exception", "has died"]
    if exceptionlog_list:
        logcat_monitor.set_exception_list(exceptionlog_list)
        logcat_monitor.add_log_handle(logcat_monitor.handle_exception)
    start_time = TimeUtils.getCurrentTimeUnderline()
    RuntimeData.package_save_path = os.path.join(
        FileUtils.get_top_dir(), "results", "com.yunos.tv.alitvasr", start_time
    )
    logcat_monitor.start(start_time)
