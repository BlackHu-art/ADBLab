"""封装 MobilePerf 使用的 ADB 设备操作和日志采集能力。"""

import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
from typing import Literal, overload

from core.adb_runtime import native_capture
from core.native_process import popen_native, run_native
from mobileperf.android.adb_execution import MobilePerfAdbExecutor
from mobileperf.android.globaldata import RuntimeData
from mobileperf.common.log import logger
from mobileperf.common.utils import TimeUtils

_BACKTICK = chr(96)
_SHELL_META_RE = re.compile(r"[;&|$()<>\s*?#~]")


def _is_safe_shell_path(value: str) -> bool:
    """拒绝 shell 元字符、通配符、注释符与父目录，防止 rm/mkdir 等命令注入或误删。"""
    return (
        not _SHELL_META_RE.search(value)
        and _BACKTICK not in value
        and ".." not in value
    )


def _shq(value: object) -> str:
    """用单引号包裹远端 shell 参数，防止设备 sh 二次解释。"""
    text = str(value)
    return "'" + text.replace("'", "'\"'\"'") + "'"


def _is_safe_basename(value: str) -> bool:
    """拒绝路径分隔符、父目录与 shell 元字符，防止设备返回文件名被拼进路径穿越。"""
    return (
        _is_safe_shell_path(value)
        and "/" not in value
        and "\\" not in value
        and value not in (".", "..")
    )

_SAFE_ADB_VERBS = frozenset(
    {
        "bugreport",
        "connect",
        "devices",
        "disconnect",
        "forward",
        "fork-server",
        "install",
        "kill-server",
        "pull",
        "push",
        "reboot",
        "remount",
        "root",
        "shell",
        "start-server",
        "tcpip",
        "uninstall",
        "wait-for-device",
    }
)


def _safe_adb_verb(cmd_parts):
    """仅返回受控的 ADB 动作名，绝不回显调用方传入的参数。"""
    if not cmd_parts:
        return "unknown"
    candidate = str(cmd_parts[0]).strip().lower()
    return candidate if candidate in _SAFE_ADB_VERBS else "other"


def _payload_length(value):
    """返回命令输出长度；无法读取长度时安全降级为零。"""
    try:
        return len(value) if value is not None else 0
    except TypeError:
        return 0


class ADB:
    """本地ADB"""

    os_name = None
    adb_path = None
    _execution: MobilePerfAdbExecutor | None = None

    def __init__(self, device_id=None):
        self._adb_path = ADB.get_adb_path()  # adb.exe程序的绝对路径
        self._device_id = device_id  # 设备id adb serialNum
        self._need_quote = None
        self._logcat_handle = []
        self._system_version = None
        self._sdk_version = None
        self._phone_brand = None
        self._phone_model = None
        self._os_name = None
        self.before_connect = True
        self.after_connect = True
        self._execution = RuntimeData.adb_execution
        self._run_event = RuntimeData.exit_event

    @property
    def DEVICEID(self):
        return self._device_id

    @staticmethod
    def get_adb_path():
        """返回 ADB 可执行文件路径，并按 环境变量、系统 PATH、项目统一解析器 的顺序回退。

        内置的独立 ADB 二进制已移除（原 1.0.39 与主应用 1.0.41 协议不一致，
        混用会互相重启 5037 Server）；最终回退统一走
        :func:`utils.adb_resolver.adb_path`，与主应用保持同一 ADB 事实来源。
        """
        if ADB.adb_path:
            return ADB.adb_path
        ADB.adb_path = os.environ.get("ADB_PATH")
        if ADB.adb_path:
            return ADB.adb_path
        system_adb = shutil.which("adb")
        if system_adb:
            ADB.adb_path = system_adb
            logger.debug("system have adb")
            return ADB.adb_path
        logger.debug("system have no adb, fallback to project adb resolver")
        from utils.adb_resolver import adb_path

        ADB.adb_path = adb_path()
        return ADB.adb_path

    @staticmethod
    def get_os_name():
        if ADB.os_name:
            return ADB.os_name
        ADB.os_name = platform.system()
        return ADB.os_name

    @staticmethod
    def is_connected(device_id):
        """
        检查设备是否连接上
        """
        if device_id in ADB.list_device():
            return True
        else:
            return False

    @staticmethod
    def list_device():
        """获取设备列表

        :return: 返回设备列表
        :rtype: list
        """
        execution = RuntimeData.adb_execution
        if execution is not None:
            result = execution.run([ADB.get_adb_path(), "devices"], 10)
            if result.kind != "completed":
                logger.warning("adb devices failed: status=%s", result.kind)
                return []
            raw_result = (result.stdout or result.stderr).decode("utf-8", errors="ignore")
            returncode = result.returncode
        else:
            proc = run_native(
                [ADB.get_adb_path(), "devices"],
                isolate=True,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="ignore",
                timeout=10,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            raw_result = proc.stdout or proc.stderr or ""
            returncode = proc.returncode
        result = raw_result.replace("\r", "").splitlines()
        device_list = []
        for device in result[1:]:
            if len(device) <= 1 or "\t" not in device:
                continue
            if device.split("\t")[1] == "device":
                # 只获取连接正常的
                device_list.append(device.split("\t")[0])
        logger.debug(
            "adb devices completed: returncode=%s output_length=%s device_count=%s",
            returncode,
            len(raw_result),
            len(device_list),
        )
        return device_list

    @staticmethod
    def kill_server():
        logger.warning("kill-server")
        run_native(
            [ADB.get_adb_path(), "kill-server"],
            isolate=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            check=False,
        )

    @staticmethod
    def start_server():
        ADB.killOccupy5037Process()
        logger.warning("fork-server")
        run_native(
            [ADB.get_adb_path(), "fork-server", "server", "-a"],
            isolate=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            check=False,
        )

    @staticmethod
    def killOccupy5037Process():
        """终止占用 5037 端口的进程（ADB server 端口冲突处理）。

        不再使用 netstat/tasklist/taskkill 与 shell 字符串拼接；统一通过
        ``core.process_utils`` 的 psutil 实现查找监听进程并按进程树终止
        （ADR-0003 Phase 1）。注意：DDMS 等工具也会借用 adb，终止 adb server
        可能影响 IDE 调试，沿用原有行为并在日志中记录 PID 与进程名。
        """
        from core.process_utils import find_pids_listening_on, kill_process_tree, process_name

        pids = find_pids_listening_on(5037)
        if not pids:
            logger.debug("no process occupies port 5037")
            return
        for pid in pids:
            name = process_name(pid)
            logger.debug("adb port conflict detected: pid=%s name=%s", pid, name)
            terminated, detail = kill_process_tree(pid)
            if terminated:
                logger.debug("adb port conflict process terminated: pid=%s", pid)
            else:
                logger.warning(
                    "adb port conflict process termination failed: pid=%s detail=%s", pid, detail
                )

    def _run_cmd_once(self, cmd, *argv, **kwds):
        """执行一次adb命令：cmd

        :param str cmd: 命令字符串
        :param list argv: 可变参数
        :param dict kwds: 可选关键字参数 (超时/异步)
        :return: 执行adb命令的子进程或执行的结果
        :rtype: Popen or str
        """
        cmd_parts = shlex.split(cmd, posix=False) if isinstance(cmd, str) else [cmd]
        if self._device_id:
            cmdlet = [self._adb_path, "-s", self._device_id] + cmd_parts
        else:
            cmdlet = [self._adb_path] + cmd_parts
        for i in range(len(argv)):
            arg = argv[i]
            if not isinstance(argv[i], str):
                arg = arg.decode("utf8")
            if len(arg) >= 2 and arg[0] == arg[-1] and arg[0] in {"'", '"'}:
                arg = arg[1:-1]
            cmdlet.append(arg)
        command_verb = _safe_adb_verb(cmd_parts)
        is_async = "sync" in kwds and not kwds["sync"]
        cancelled = kwds.get("cancelled")
        # 旧接口把非正超时解释为无限等待；已取消的同步查询不能因此绕过停止边界。
        if (
            not is_async and command_verb == "shell" and len(cmd_parts) + len(argv) > 1
            and cancelled is not None and cancelled()
        ):
            return ""
        logger.debug(
            "adb command started: verb=%s argument_count=%s async=%s",
            command_verb,
            max(0, len(cmdlet) - 1),
            is_async,
        )
        before = time.time()
        timeout = kwds.get("timeout", 10)
        if timeout is not None and timeout > 0:
            # timeout = None 或者小于等于0时，一直等待执行结果
            communicate_timeout = timeout
        else:
            communicate_timeout = None
        raw = None
        # 无限等待、合并双流和异步对象有独立契约，保留其原生进程边界。
        eligible = (
            not is_async
            and communicate_timeout is not None
            and not kwds.get("merge_stderr", False)
            and command_verb == "shell"
            and len(cmd_parts) + len(argv) > 1
        )
        if eligible and communicate_timeout is not None:
            if self._execution is not None:
                raw = self._execution.run(cmdlet, communicate_timeout, kwds.get("cancelled"))
            elif kwds.get("cancelled") is not None:
                raw = native_capture(cmdlet, communicate_timeout, kwds["cancelled"])
        if raw is not None:
            if raw.kind in {"cancelled", "timeout"}:
                logger.debug("adb command interrupted: verb=%s status=%s", command_verb, raw.kind)
                return ""
            if raw.kind != "completed":
                # 协议错误不含原始设备诊断，不能当作采样文本或伪装连接成功。
                self.before_connect = self.after_connect = False
                logger.warning("adb command unavailable: verb=%s status=%s", command_verb, raw.kind)
                return ""
            out, error = raw.stdout, raw.stderr
            returncode = raw.returncode
        else:
            process = popen_native(
                cmdlet,
                isolate=True,
                owned_client=is_async,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT if kwds.get("merge_stderr", False) else subprocess.PIPE,
                shell=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if is_async:
                # 异步调用仍交付真实进程，reader 与终止操作继续归调用方所有。
                return process
            try:
                (out, error) = process.communicate(timeout=communicate_timeout)
            except subprocess.TimeoutExpired:
                logger.warning(
                    "adb command timeout: verb=%s timeout_seconds=%s",
                    command_verb,
                    communicate_timeout,
                )
                process.terminate()
                try:
                    (out, error) = process.communicate(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()
                    (out, error) = process.communicate()
                return ""
            returncode = process.poll()
        # 执行错误 mac  out无输出 error有输出 返回值非0
        # 执行错误 windows out有输出 error没有输出，返回值0
        if returncode != 0:  # 返回码为非0，表示命令未执行成功返回
            logger.error(
                ("adb command failed: verb=%s returncode=%s output_length=%s stderr_length=%s"),
                command_verb,
                returncode,
                _payload_length(out),
                _payload_length(error),
            )
            if error and len(error) != 0:
                logger.debug(
                    "adb command stderr received: verb=%s stderr_length=%s",
                    command_verb,
                    _payload_length(error),
                )
            if "no devices/emulators found" in str(out) or "no devices/emulators found" in str(
                error
            ):
                logger.error(
                    "no devices/emulators found,please reconnect phone,make sure adb shell normal"
                )
                return ""
            #               退出整个进程
            if "killing" in str(out) or "killing" in str(error):
                logger.error(
                    "adb 5037 port is occupied,please stop the process occupied 5037 port,"
                    "make sure adb devices normal"
                )
                return ""
            if "device not found" in str(out) or "device not found" in str(error):
                logger.error("device not found,please reconnect phone,make sure adb devices normal")
                self.before_connect = False
                self.after_connect = False
                return ""
            if "offline" in str(out) or "offline" in str(error):
                logger.error("device offline,please reconnect phone,make sure adb devices normal")
                return ""
            if "more than one" in str(out) or "more than one" in str(error):
                logger.error("more than one device,please input device serialnum!")
            if "Android Debug Bridge version" in str(out) or "Android Debug Bridge version" in str(
                error
            ):
                logger.error(
                    "adb command version mismatch: verb=%s returncode=%s",
                    command_verb,
                    returncode,
                )
        if not out:  # bytes 空串即取 stderr，避免对非 UTF-8 输出硬解码崩溃
            out = error
        self.after_connect = True
        after = time.time()
        time_consume = after - before
        logger.info(
            (
                "adb command completed: verb=%s returncode=%s elapsed_seconds=%.3f "
                "output_length=%s stderr_length=%s"
            ),
            command_verb,
            returncode,
            time_consume,
            _payload_length(out),
            _payload_length(error),
        )
        if not isinstance(out, str):
            try:
                out = str(out, "utf8")
            except Exception:
                out = repr(out)
        return out.strip()

    def run_adb_cmd(self, cmd, *argv, **kwds):
        """尝试执行adb命令

        :param str cmd: 命令字符串
        :param list argv: 可变参数
        :param dict kwds: 可选关键字参数 (超时/异步)
        :return: 执行adb命令的子进程或执行的结果
        :rtype: Popen or str
        """
        # 历史遗留的 retry_count 语义从未真正生效（_run_cmd_once 永不返回 None），
        # 移除该死循环，避免把未知 kwarg 透传给 _run_cmd_once。
        kwds.pop("retry_count", None)
        return self._run_cmd_once(cmd, *argv, **kwds)

    @overload
    def run_shell_cmd(
        self, cmd: str, *, sync: Literal[False], **kwds,
    ) -> subprocess.Popen[bytes]: ...

    @overload
    def run_shell_cmd(self, cmd: str, *, sync: Literal[True] = True, **kwds) -> str: ...

    @overload
    def run_shell_cmd(self, cmd: str, *, sync: bool, **kwds) -> str | subprocess.Popen[bytes]: ...

    def run_shell_cmd(self, cmd, **kwds):
        """执行 Shell 命令；同步重连补查共享预算和取消，异步调用保留真实进程契约。"""
        # 异步入口不能被同步诊断阻塞；重连记录留待下一次同步查询。
        # 预检阶段还没有结果目录，保留重连标志，等本次采集建好目录再补记。
        if (
            kwds.get("sync", True) and not self.before_connect and self.after_connect
            and (directory := RuntimeData.package_save_path)
            and self._run_event is RuntimeData.exit_event
        ):
            cancelled = kwds.get("cancelled")
            if cancelled is not None and cancelled():
                return ""
            timeout = kwds.get("timeout", 10)
            deadline = time.monotonic() + timeout if timeout is not None and timeout > 0 else None
            uptime = self.run_adb_cmd(
                "shell cat /proc/uptime", timeout=timeout, cancelled=cancelled,
            )
            if cancelled is not None and cancelled():
                return ""
            if uptime and self._run_event is RuntimeData.exit_event:
                cpu_uptime_file = os.path.join(directory, "uptime.txt")
                with open(cpu_uptime_file, "a+", encoding="utf-8") as writer:
                    writer.write(
                        TimeUtils.getCurrentTimeUnderline() + " /proc/uptime:" + uptime + "\n"
                    )
                self.before_connect = True
            if deadline is not None:
                remaining = deadline - time.monotonic()
                # 非正 timeout 在旧接口中代表无限等待，耗尽后必须在此结束。
                if remaining <= 0:
                    return ""
                kwds["timeout"] = remaining
        ret = self.run_adb_cmd("shell", f"{cmd}", **kwds)
        # 当 adb 命令传入 sync=False时，ret是Poen对象
        if ret is None:
            logger.error("adb shell command failed")
        return ret

    def _logcat_thread_func(self, save_dir, process_list, params=""):
        """获取logcat线程"""
        self.append_log_line_num = 0
        self.file_log_line_num = 0
        self.log_file_create_time = None
        logs = []
        logger.debug("logcat_thread_func")
        log_is_none = 0
        try:
            while self._logcat_running:
                try:
                    stdout = self._log_pipe.stdout
                    if stdout is None:
                        logger.error("logcat 客户端缺少标准输出管道。")
                        break
                    log = stdout.readline().strip()
                    if not isinstance(log, str):
                        try:
                            log = str(log, "utf8")
                        except Exception as e:
                            log = repr(log)
                            logger.error(
                                "logcat decode failed: exception_type=%s payload_length=%s",
                                type(e).__name__,
                                _payload_length(log),
                            )
                    if log:
                        log_is_none = 0
                        logs.append(log)
                        for _handle in self._logcat_handle:
                            try:
                                _handle(log)
                            except Exception as e:
                                logger.error(
                                    "logcat handler failed: exception_type=%s",
                                    type(e).__name__,
                                )

                        self.append_log_line_num = self.append_log_line_num + 1
                        self.file_log_line_num = self.file_log_line_num + 1
                        if self.append_log_line_num > 100:
                            if not self.log_file_create_time:
                                self.log_file_create_time = TimeUtils.getCurrentTimeUnderline()
                            logcat_file = os.path.join(
                                save_dir, f"logcat_{self.log_file_create_time}.log"
                            )
                            self.append_log_line_num = 0
                            self.save(logcat_file, logs)
                            logs = []
                        # 新建文件
                        if self.file_log_line_num > 600000:
                            self.file_log_line_num = 0
                            self.log_file_create_time = TimeUtils.getCurrentTimeUnderline()
                            logcat_file = os.path.join(
                                save_dir, f"logcat_{self.log_file_create_time}.log"
                            )
                            self.save(logcat_file, logs)
                            logs = []
                    else:
                        # 终止客户端会唤醒阻塞读取。此时直接补写尾部，不再等待重连。
                        if not self._logcat_running:
                            break
                        time.sleep(1)  # readline() 到 EOF 时避免忙等空转。
                        log_is_none = log_is_none + 1
                        if log_is_none % 1000 == 0:
                            logger.info("log is none")
                            # 停止流程可能正好落在这一秒空转窗口内，重建客户端前必须复查运行标志，
                            # 否则会拉起一个无人终止的 adb logcat 客户端。
                            if self._logcat_running and self._log_pipe.poll() is not None:
                                self._close_logcat_streams(self._log_pipe)
                                self._log_pipe = self.run_shell_cmd(
                                    "logcat -v threadtime " + params, sync=False
                                )
                except Exception:
                    exc = sys.exc_info()[1]
                    logger.error(
                        "logcat thread failed: exception_type=%s",
                        type(exc).__name__,
                    )
        finally:
            # 停止时内存中可能残留不足 100 行阈值的日志，丢弃会丢掉采集尾部；
            # 此时必须补齐文件名，否则会落成 logcat_None.log。
            try:
                if logs:
                    self.log_file_create_time = (
                        self.log_file_create_time or TimeUtils.getCurrentTimeUnderline()
                    )
                    logcat_file = os.path.join(
                        save_dir, f"logcat_{self.log_file_create_time}.log"
                    )
                    self.save(logcat_file, logs)
            finally:
                # 回调阻塞时 stop 可能已超时返回。最后一次读取完成后由 reader 释放管道。
                self._close_logcat_streams(self._log_pipe)

    @staticmethod
    def _close_logcat_streams(process):
        """仅在 reader 结束读取或尚未启动时关闭管道。"""
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None and not stream.closed:
                stream.close()

    def save(self, save_file_path, loglist):
        logcat_file = os.path.join(save_file_path)
        with open(logcat_file, "a+", encoding="utf-8") as logcat_f:
            for log in loglist:
                logcat_f.write(log + "\n")

    def start_logcat(self, save_dir, process_list=[], params=""):
        (
            """运行logcat进程

        :param list process_list: 要捕获日志的进程名或进程ID列表，为空则捕获所有进程,输入 """
            """['system_server']可捕获系统进程的日志
        :param str params: 参数
        """
        )
        if not os.path.exists(save_dir):
            os.makedirs(save_dir)
        if hasattr(self, "_logcat_running") and self._logcat_running:
            logger.warning("logcat process have started,not need start")
            return
        previous = getattr(self, "_logcat_thread", None)
        if previous is not None and previous.is_alive():
            raise RuntimeError("上一次日志读取尚未结束。")
        # sdk 26一下可以执行logcat -c的操作， 8.0以上的系统不能执行，
        # 会报"failed to clear the 'main' log"的错 图兰朵没问题
        try:  # 有些机型上会报permmison denied，但是logcat -c的代码仍会部分执行，所以加try 保护
            self.run_shell_cmd("logcat -c " + params)  # 清除缓冲区
        except RuntimeError as e:
            logger.warning(
                "logcat clear failed: exception_type=%s",
                type(e).__name__,
            )
        self._logcat_running = False
        self._log_pipe = self.run_shell_cmd("logcat -v threadtime " + params, sync=False)
        try:
            self._logcat_thread = threading.Thread(
                target=self._logcat_thread_func, args=[save_dir, process_list, params], daemon=True
            )
            self._logcat_running = True
            self._logcat_thread.start()
        except (OSError, RuntimeError):
            # 创建线程失败时仍持有已启动的客户端，不能留给下一轮覆盖。
            self.stop_logcat()
            raise

    def stop_logcat(self):
        """停止logcat进程

        先停止循环并终止 adb 客户端，reader 补写尾部后自行关闭流。
        有界等待结束且 reader 已退出时才补做清理，避免跨线程关闭正在读取的流。
        未启动或重复停止都必须安全返回，非法状态不得抛出异常。
        """
        self._logcat_running = False
        logger.debug("stop logcat")
        process = getattr(self, "_log_pipe", None)
        if process is not None and process.poll() is None:  # 判断logcat进程是否存在
            process.terminate()
        thread = getattr(self, "_logcat_thread", None)
        if thread is not None and thread.is_alive():
            thread.join(timeout=2)
            if thread.is_alive():
                # 有界等待后 reader 仍未退出，强杀客户端以打断其阻塞读取。
                if process is not None and process.poll() is None:
                    process.kill()
                    try:
                        process.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        logger.warning("logcat client did not exit after kill")
                thread.join(timeout=2)
        # reader 已退出，空闲重启分支不会再替换 _log_pipe；此处复查可回收停止竞态中
        # 新建的客户端，同时对本进程做有界收尾，避免留下孤儿 adb logcat。
        process = getattr(self, "_log_pipe", None)
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    logger.warning("logcat client did not exit after kill")
        if thread is not None and thread.is_alive():
            # 阻塞读取持有缓冲锁，跨线程 close 可能突破上面的等待上限。
            logger.warning("日志读取线程仍在退出，管道由读取线程清理。")
            return
        if process is not None:
            self._close_logcat_streams(process)

    def push_file(self, src_path, dst_path):
        """拷贝文件到手机中

        :param str src_path: 原文件路径
        :param str dst_path: 拷贝到的文件路径
        :return: 执行adb push命令的子进程或执行的结果
        :rtype: Popen or str
        """
        file_size = os.path.getsize(src_path)
        # 处理路径空格，加上双引号
        if " " in src_path:
            src_path = '"' + src_path + '"'
        for i in range(3):
            result = self.run_adb_cmd("push", src_path, dst_path, timeout=30)
            if result.find("No such file or directory") >= 0:
                logger.error("adb push source does not exist")
            if f"{file_size:d}" in result:
                return result
        logger.error(
            "adb push failed: attempt_count=3 output_length=%s",
            _payload_length(result),
        )

    def pull_file(self, src_path, dst_path):
        """从手机中拉取文件"""
        result = self.run_adb_cmd("pull", src_path, dst_path, timeout=180)
        if result and "failed to copy" in result:
            logger.error("adb pull failed: output_length=%s", _payload_length(result))
        return result

    def delete_file(self, file_path):
        """删除手机上文件；拒绝含 shell 元字符的路径以防命令注入。"""
        if not _is_safe_shell_path(file_path):
            logger.error("skip delete of unsafe device path: %s", file_path)
            return
        self.run_shell_cmd(f"rm {_shq(file_path)}")

    def delete_folder(self, folder_path):
        """删除手机上的目录；拒绝含 shell 元字符的路径以防命令注入。"""
        if not _is_safe_shell_path(folder_path):
            logger.error("skip delete of unsafe device path: %s", folder_path)
            return
        self.run_shell_cmd(f"rm -R {_shq(folder_path)}")

    def mkdir(self, folder_path):
        """
        在设备上创建目录
        :param folder_path:
        :return:
        """
        self.run_shell_cmd(f"mkdir {_shq(folder_path)}")

    def list_dir(self, dir_path):
        """列取目录下文件 文件夹
        返回 文件名 列表
        """
        result = self.run_shell_cmd(f"ls -l {_shq(dir_path)}")
        if not result:
            return ""
        result = result.replace("\r\r\n", "\n")
        if "No such file or directory" in result:
            logger.error("设备目录不存在")
        file_list = []
        for line in result.split("\n"):
            items = line.split()
            if not items:
                continue
            # total 180 去掉total这行
            if items[0] != "total" and len(items) != 2:
                if _is_safe_basename(items[-1]):
                    file_list.append(items[-1])
        return file_list

    def is_overtime_days(self, filepath, days=7):
        result = self.run_shell_cmd(f"ls -l {_shq(filepath)}")
        if not result:
            return False
        result = result.replace("\r\r\n", "\n")
        if "No such file or directory" in result:
            logger.error("设备路径不存在")
            return False
        re_time = re.compile(r"\S*\s+(\d+-\d+-\d+\s+\d+:\d+)\s+\S+")
        match = re_time.search(result)
        if match:
            last_modify_time = match.group(1)
            last_modify_timestamp = TimeUtils.getTimeStamp(last_modify_time, "%Y-%m-%d %H:%M")
            if last_modify_timestamp < (time.time() - days * 24 * 60 * 60):
                logger.debug("device path age evaluated: days=%s expired=True", days)
                return True
            else:
                logger.debug("device path age evaluated: days=%s expired=False", days)
                return False
        logger.debug("device path age unavailable: formatter_matched=False")
        return False

    def start_activity(self, activity_name, action="", data_uri="", extra={}, wait=True):
        """打开一个Activity"""
        if action != "":  # 指定Action
            action = f"-a {_shq(action)} "
        if data_uri != "":
            data_uri = f"-d {_shq(data_uri)} "
        extra_str = ""
        for key in extra.keys():  # 指定额外参数
            extra_str += f"-e {_shq(key)} {_shq(extra[key])} "
        W = ""
        if wait:
            W = "-W"  # 等待启动完成才返回

        result = self.run_shell_cmd(
            f"am start {W} -n {_shq(activity_name)} {action} {data_uri} {extra_str}",
            timeout=30,
            retry_count=1,
        )
        ret_dict = {}
        for line in result.splitlines():
            if ": " in line:
                # Activity 警告及 Intent 内容也可能包含分隔符，值必须完整保留。
                key, value = line.split(": ", 1)
                ret_dict[key] = value
        return ret_dict

    def get_focus_activity(self):
        """提取焦点组件；兼容可选 Android 用户字段，缺失或畸形时返回空串。"""
        activity_line = ""
        dumpsys_result = self.run_shell_cmd("dumpsys window windows")
        for line in dumpsys_result.splitlines():
            if "mCurrentFocus" in line:
                activity_line = line.strip()
        # 用户字段不是组件名；完整匹配可避免短行或损坏输出被当成有效窗口。
        match = re.fullmatch(
            r"mCurrentFocus\s*=\s*Window\{[^\s{}]+\s+"
            r"(?:u[0-9]+\s+)?([^\s{}/]+/[^\s{}]+)\s*\}",
            activity_line,
        )
        return match.group(1) if match else ""

    def get_foreground_process(self):
        """
        :return: 当前前台进程名,对get_focus_activity的返回结果加以处理
        """
        focus_activity = self.get_focus_activity()
        if focus_activity:
            return focus_activity.split("/")[0]
        else:
            return ""

    def get_current_activity(self):
        """获取当前activity名"""
        if (
            self.get_sdk_version() < 26
        ):  # android8.0以下优先选择dumpsys activity top获取当前的activity
            current_activity = self.get_top_activity_with_activity_top()
            if current_activity:
                return current_activity
            current_activity = self.get_top_activity_with_usagestats()
            if current_activity:
                return current_activity
            return None
        else:  # android 8.0以上优先根据dumsys usagestats来获取当前的activity
            current_activity = self.get_top_activity_with_usagestats()
            if current_activity:
                return current_activity
            current_activity = self.get_top_activity_with_activity_top()
            if current_activity:
                return current_activity

    def get_top_activity_with_activity_top(self):
        """通过dumpsys activity top 获取当前activity名"""
        ret = self.run_shell_cmd("dumpsys activity top")
        if not ret:
            return None
        lines = ret.split("\n")
        top_activity = ""
        for line in lines:
            if "ACTIVITY" in line:
                line = line.strip()
                activity_info = line.split()[1]
                if "." in line:
                    top_activity = activity_info.replace("/", "")
                else:
                    top_activity = activity_info.split("/")[1]
                logger.debug("foreground activity detected: found=True")
                return top_activity
        return top_activity

    def get_top_activity_with_usagestats(self):
        """通过dumpsys usagestats获取当前activity名"""
        top_activity = ""
        ret = self.run_shell_cmd("dumpsys usagestats")
        if not ret:
            return None
        last_activity_line = ""
        lines = ret.split("\n")
        for line in lines:
            if "MOVE_TO_FOREGROUND" in line:
                last_activity_line = line.strip()
        logger.debug(
            "usage activity candidate selected: found=%s",
            bool(last_activity_line),
        )
        if len(last_activity_line.split("class=")) > 1:
            top_activity = last_activity_line.split("class=")[1]
            if " " in top_activity:
                top_activity = top_activity.split()[0]
        logger.debug("usage activity parsed: found=%s", bool(top_activity))
        return top_activity

    # turandot测试通过
    # android手机测试通过
    def get_pid_from_pck(self, package_name, **query_options):
        """
        从ps信息中通过匹配包名，获取进程pid号，对于双开应用统计值会返回两个不同的pid后面再优化
        :param pckname: 应用包名
        :return: 该进程的pid
        """
        # 跟 get_process_pids 有点区别 这个返回主进程名的pid
        pckinfo_list = self.get_pckinfo_from_ps(package_name, **query_options)
        if pckinfo_list:
            return pckinfo_list[0]["pid"]

    def get_pckinfo_from_ps(self, packagename, **query_options):
        """
        从ps中获取应用的信息:pid,uid,packagename
        :param packagename: 目标包名
        :return: 返回目标包名的列表信息
        """
        ps_list = self.list_process(**query_options)
        pck_list = []
        for item in ps_list:
            if item["proc_name"] == packagename:
                pck_list.append(item)
        return pck_list

    def get_process_stack_from_pid(self, pid, save_path, timeout=2, cancelled=None):
        """
        :param pid: 目标进程 ID
        :param save_path: 堆栈文件保存路径
        :param timeout: 设备侧 debuggerd 查询的超时秒数，超时按失败处理
        :param cancelled: 可选取消回调，返回 True 时放弃本次查询
        :return: 无
        """
        # debuggerd 的输出重定向由设备端 shell 解释，会把堆栈写到设备侧路径而非本机文件；
        # 改为捕获 stdout 后由本机写入 save_path。
        # 该查询可能内联在 logcat reader 线程中执行，必须带上超时和取消边界。
        stack = self.run_shell_cmd(f"debuggerd -b {pid}", timeout=timeout, cancelled=cancelled)
        if stack:
            with open(save_path, "w+", encoding="utf-8") as f:
                f.write(stack)
        return stack

    def dumpheap(self, package, save_path):
        """先登记工具独占路径，再生成和拉取；取消或失败保留归属记录供重试。"""
        from mobileperf.android.heap_ownership import HeapOwnership

        if self._heap_cancelled():
            return
        owned = HeapOwnership(save_path, self._device_id)
        heapfile = owned.reserve(package)
        result = self._owned_heap_command(
            ["shell", f"am dumpheap {_shq(package)} {_shq(heapfile)}"], 30,
        )
        if result.kind != "completed" or result.returncode != 0:
            return
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if self._heap_cancelled():
                return
            time.sleep(min(0.1, max(0, deadline - time.monotonic())))
        self.pull_owned_heapdumps(save_path, [package])

    def _heap_cancelled(self) -> bool:
        """采集阶段服从停止信号，收尾准入由既有执行器阶段决定。"""
        return self._execution is not None and self._execution._cancelled(None)

    def _owned_heap_command(self, args: list[str], timeout: float):
        """内部归属操作使用结构化退出状态，避免把错误文本当成拉取成功。"""
        cmd = [self._adb_path]
        if self._device_id:
            cmd.extend(["-s", self._device_id])
        cmd.extend(args)
        if self._execution is not None:
            return self._execution.run(cmd, timeout)
        return native_capture(cmd, timeout, self._heap_cancelled)

    def pull_owned_heapdumps(self, save_path, packages=None):
        """只拉取未归档的清单项；成功后再允许精确远端清理。"""
        from mobileperf.android.heap_ownership import HeapOwnership

        owned = HeapOwnership(save_path, self._device_id)
        for row in owned.entries(packages):
            if row["pulled"] or self._heap_cancelled():
                continue
            result = self._owned_heap_command(["pull", row["path"], str(save_path)], 180)
            if result.kind == "completed" and result.returncode == 0:
                owned.mark_pulled(row["path"])
            else:
                logger.warning("MobilePerf owned heap pull failed: status=%s", result.kind)
        self.cleanup_owned_heapdumps(save_path, packages)

    def cleanup_owned_heapdumps(self, save_path, packages=None, *, older_than_days=0):
        """仅删除匹配设备和任务命名空间且已成功归档的清单文件，未知文件始终保留。"""
        from mobileperf.android.heap_ownership import HeapOwnership

        owned = HeapOwnership(save_path, self._device_id)
        for row in owned.entries(packages):
            if (not row["pulled"] or self._heap_cancelled()
                    or time.time() - row["created"] < older_than_days * 86400):
                continue
            result = self._owned_heap_command(["shell", f"rm -f -- {_shq(row['path'])}"], 10)
            if result.kind == "completed" and result.returncode == 0:
                owned.remove(row["path"])
            else:
                logger.warning("MobilePerf owned heap cleanup failed: status=%s", result.kind)

    def get_system_version(self):
        """获取系统版本，如：4.1.2"""
        if not self._system_version:
            self._system_version = self.run_shell_cmd("getprop ro.build.version.release")
        return self._system_version

    def get_package_ver(self, package):
        """获取应用版本信息"""
        package_ver = self.run_shell_cmd(f"dumpsys package {_shq(package)}")
        if package_ver:
            return package_ver
        else:
            return ""

    def get_sdk_version(self, **query_options):
        """获取SDK版本，如：16；设备断连或输出不可解析时返回 0。"""
        if not self._sdk_version:
            try:
                self._sdk_version = int(
                    self.run_shell_cmd("getprop ro.build.version.sdk", **query_options)
                )
            except (TypeError, ValueError):
                self._sdk_version = 0
        return self._sdk_version

    def get_phone_brand(self):
        """获取手机品牌  如：Mi Samsung OnePlus"""
        if not self._phone_brand:
            self._phone_brand = self.run_shell_cmd("getprop ro.product.brand")
        return self._phone_brand

    def get_phone_model(self):
        """获取手机型号  如：A0001 M2S"""
        if not self._phone_model:
            self._phone_model = self.run_shell_cmd("getprop ro.product.model")
        return self._phone_model

    def get_cpu_abi(self):
        """获取系统的CPU架构信息

        :return: 返回系统的CPU架构信息
        :rtype: str
        """
        return self.run_shell_cmd("getprop ro.product.cpu.abi")

    def get_process_pids(self, process_name):
        """查找包含指定进程名的进程PID"""
        pids = []
        process_list = self.list_process()
        for process in process_list:
            if process["proc_name"] == process_name:
                pids.append(process["pid"])
        return pids

    def is_process_running(self, process_name):
        """判断进程是否存活"""
        process_list = self.list_process()
        for process in process_list:
            if process["proc_name"] == process_name:
                return True
        return False

    def is_app_installed(self, package):
        """
        判断app是否安装
        """
        if package in self.list_installed_app():
            return True
        else:
            return False

    def list_installed_app(self):
        """
                        获取已安装app列表
        :return: 返回app列表
        :rtype: list
        """
        result = self.run_shell_cmd("pm list packages")
        result = result.replace("\r", "").splitlines()
        installed_app_list = []
        for app in result:
            if "package" not in app:
                continue
            if app.split(":")[0] == "package":
                # 只获取连接正常的
                installed_app_list.append(app.split(":")[1])
        logger.debug(
            "已安装应用查询完成：raw_line_count=%s package_count=%s",
            len(result),
            len(installed_app_list),
        )
        return installed_app_list

    def list_process(self, **query_options):
        """获取进程列表"""
        # <= 7.0 用ps, >=8.0 用ps -A android8.0 api level 26
        if self.get_sdk_version(**query_options) < 26:
            result = self.run_shell_cmd("ps", **query_options)  # 不能使用grep
        else:
            result = self.run_shell_cmd("ps -A", **query_options)  # 不能使用grep
        if not result:
            return []
        result = result.replace("\r", "")
        lines = result.split("\n")
        if not lines:
            return []
        busybox = False
        if lines[0].startswith("PID"):
            busybox = True

        result_list = []
        for i in range(1, len(lines)):
            line = lines[i]
            if not line.strip():
                continue
            try:
                items = line.split()
                if not busybox:
                    if len(items) < 9:
                        if len(items) == 8:
                            result_list.append(
                                {
                                    "uid": items[0],
                                    "pid": int(items[1]),
                                    "ppid": int(items[2]),
                                    "proc_name": items[7],
                                    "status": items[-2],
                                }
                            )
                        else:
                            logger.error(
                                "进程列表行解析失败：line_index=%s token_count=%s",
                                i,
                                len(items),
                            )
                    else:
                        result_list.append(
                            {
                                "uid": items[0],
                                "pid": int(items[1]),
                                "ppid": int(items[2]),
                                "proc_name": items[8],
                                "status": items[-2],
                            }
                        )
                else:
                    idx = 4
                    cmd = items[idx]
                    if len(cmd) == 1:
                        # 有时候发现此处会有“N”
                        idx += 1
                        cmd = items[idx]
                    idx += 1
                    if cmd[0] == "{" and cmd[-1] == "}":
                        cmd = items[idx]
                    ppid = 0
                    if items[1].isdigit():
                        ppid = int(items[1])  # 有些版本中没有ppid
                    result_list.append(
                        {
                            "pid": int(items[0]),
                            "uid": items[1],
                            "ppid": ppid,
                            "proc_name": cmd,
                            "status": items[-2],
                        }
                    )
            except (IndexError, ValueError) as exc:
                logger.warning(
                    "进程列表行解析失败：line_index=%s exception=%s",
                    i,
                    type(exc).__name__,
                )
        return result_list

    def kill_process(self, process_name):
        """杀死包含指定进程"""
        pids = self.get_process_pids(process_name)
        if pids:
            self.run_shell_cmd("kill " + " ".join([str(pid) for pid in pids]))
        return len(pids)

    def forward(self, port1, port2, type="tcp"):
        """端口转发
        :param port1: PC上的TCP端口
        :type port1:  int
        :param port2: 手机上的端口或LocalSocket地址
        :type port2:  int或String
        :param type:  手机上的端口类型
        :type type:   String，LocalSocket地址使用“localabstract”
        """
        ret = self.run_adb_cmd("forward", f"tcp:{port1:d}", f"{type}:{port2}")
        if ret is None:
            return False
        return True

    def reboot(self, boot_type=None):
        """重启手机
        boot_type: "bootloader", "recovery", or "None".
        """
        self.run_adb_cmd("reboot" + (f" {boot_type}" if boot_type else ""))


class AndroidDevice:
    """封装Android设备基本操作"""

    def __init__(self, device_id=None):
        self.adb = None
        self.is_local = AndroidDevice.is_local_device(device_id)
        #         现阶段暂时直接使用本地定义的adb
        if self.is_local:
            self.adb = ADB(device_id)

    @staticmethod
    def is_local_device(device_id):
        """通过device_id判断是否本地设备
        -本地真机设备，device_id格式为：serialNumber
        -本地虚拟设备，device_id格式为：hostname:portNumber
        -远程设备，device_id格式为：hostname:serialNumber
        """
        if not device_id:
            return True
        pattern = re.compile(r"([\w|\-|\.]+):(.+)")
        mat = pattern.match(device_id)
        if not mat or (
            mat.group(2).isdigit() and int(mat.group(2)) > 1024 and int(mat.group(2)) < 65536
        ):
            return True
        else:
            return False


def require_local_adb(device: AndroidDevice) -> ADB:
    """远程设备占位对象没有本地 ADB，禁止隐式改用其他设备。"""
    adb = device.adb
    if adb is None:
        raise ValueError("MobilePerf requires a locally accessible ADB device")
    return adb
