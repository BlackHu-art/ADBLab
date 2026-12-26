"""提供 Monkey、Bugreport、截图、设备日志和 ANR 拉取等测试诊断能力。

本模块只依赖核心 adb_model，避免模型之间形成循环依赖。
"""

import errno
import logging
import os
import random
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
import zipfile
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime

from PySide6.QtCore import QCoreApplication
from PySide6.QtGui import QImageReader

from core.adb_query import query_timeout
from core.exec import CommandRunner, ProcessRunner, command_outcome
from core.monkey_process import MonkeyProcessLease
from services.logs.devices import logcat_command, report_command
from services.screenshot import ScreenshotDestination, screenshot_identity
from utils.adb_artifacts import PUBLISH_UNAVAILABLE, ArtifactError, publish_new_file
from utils.adb_values import normalize_android_package
from utils.archive import safe_extract_zip
from utils.atomic_text import atomic_write_text
from utils.diagnostic_artifacts import diagnostic_prefix
from utils.resource_path import resource_path

from .adb_model import ADBModelCore, async_command
from .base.focus_detector import detect_current_package


@dataclass
class _MonkeyBatchState:
    """保存已提交批次的取消与执行状态，排队阶段也必须保留停止意图。"""

    batch_id: str
    running: bool = False
    cancelled: bool = False
    lease: MonkeyProcessLease | None = None
    finished: bool = False
    command_lock: threading.RLock = field(default_factory=threading.RLock)


class ADBTesting(ADBModelCore):
    """封装 Monkey、Bugreport、截图、日志获取和 ANR 拉取操作。"""

    def __init__(self):
        super().__init__()
        self._aborted_devices = set()
        self._abort_lock = threading.Lock()
        self._abort_condition = threading.Condition(self._abort_lock)
        self._monkey_batches: dict[str, _MonkeyBatchState] = {}
        self._monkey_archive_results: dict[tuple[str, str], dict] = {}
        self._procs = ProcessRunner()
        self._process_lifecycle_lock = threading.Lock()

    def shutdown(self):
        """终止 Monkey/logcat 等测试诊断进程，供应用退出时统一调用。"""
        self.begin_shutdown()
        with self._abort_condition:
            self._aborted_devices.add("*")
            self._abort_condition.notify_all()
        with self._process_lifecycle_lock:
            for device_ip, state in tuple(self._monkey_batches.items()):
                self._stop_monkey_lease(device_ip, state)
            self._procs.stop_all()
            with self._abort_condition:
                if not self._monkey_batches:
                    return
                active = set(self._procs.active_keys)
                self._monkey_batches = {
                    device: state for device, state in self._monkey_batches.items()
                    if state.lease is not None or self._monkey_local_active(device, active)
                }

    def prepare_monkey_batch(self, device_ip: str, batch_id: str) -> bool:
        """排队前登记设备批次；关闭或已有批次时拒绝，不等待外部进程。"""

        with self._abort_condition:
            if self.is_shutting_down() or device_ip in self._monkey_batches:
                return False
            self._monkey_batches[device_ip] = _MonkeyBatchState(batch_id)
            self._aborted_devices.discard(device_ip)
            return True

    def request_monkey_stop(self, device_ip: str, batch_id: str) -> object:
        """提交停止工作前立即唤醒原批次，不等待外部命令；空目标也冻结为不匹配的身份。"""
        with self._abort_condition:
            state = self._monkey_batches.get(device_ip)
            if state is None or (batch_id and state.batch_id != batch_id):
                return object()
            state.cancelled = True
            self._aborted_devices.add(device_ip)
            self._abort_condition.notify_all()
            return state

    def monkey_run_archive_snapshot(
        self, device_ip: str, batch_id: str, *, consume: bool = False,
    ) -> dict | None:
        """读取当前批次的归档快照，供 GUI 关闭后拒收普通回调时补齐终态。"""
        with self._abort_condition:
            key = (device_ip, batch_id)
            result = self._monkey_archive_results.get(key)
            if result is None:
                return None
            if consume:
                self._monkey_archive_results.pop(key, None)
            return dict(result)

    def _remember_monkey_archive_result(self, result: dict) -> None:
        """在工作线程保存纯数据快照；普通 Controller 终态消费后立即释放。"""
        with self._abort_condition:
            key = (str(result["device_ip"]), str(result["batch_id"]))
            self._monkey_archive_results[key] = dict(result)
            # 无 Controller 的直接调用仍有界，不能因多次诊断保留无限历史。
            while len(self._monkey_archive_results) > 200:
                terminal_key = next((
                    item for item, value in self._monkey_archive_results.items()
                    if value.get("terminal")
                ), None)
                if terminal_key is None:
                    break
                self._monkey_archive_results.pop(terminal_key)

    def discard_prepared_monkey_batch(self, device_ip: str, batch_id: str) -> None:
        """提交失败时释放尚未执行的同批登记，不影响已运行或其他批次。"""

        with self._abort_condition:
            state = self._monkey_batches.get(device_ip)
            if state is not None and state.batch_id == batch_id and not state.running:
                self._monkey_batches.pop(device_ip)
                self._aborted_devices.discard(device_ip)

    def _start_testing_process(
        self, key: str, cmd: list[str], *, stdout=None, stderr=None,
        monkey_batch: tuple[str, str] | None = None,
    ):
        """按 model 终态与 shutdown 原子排序启动测试长进程。"""

        with self._process_lifecycle_lock:
            if self.is_shutting_down():
                raise RuntimeError("Model is shutting down")
            if monkey_batch is not None:
                device_ip, batch_id = monkey_batch
                with self._abort_condition:
                    state = self._monkey_batches.get(device_ip)
                    if state is None or state.batch_id != batch_id or state.cancelled:
                        raise RuntimeError("Aborted by user")
                if key.endswith("_monkey"):
                    if not self._stop_monkey_lease(device_ip, state):
                        raise RuntimeError("Previous Monkey stop is not confirmed")
                    if self._monkey_aborted(device_ip, state):
                        raise RuntimeError("Aborted by user")
                    lease = MonkeyProcessLease()
                    cmd = [*cmd[:4], lease.command(cmd[4:])]
                    try:
                        proc = self._procs.start(key, cmd, stdout=stdout)
                    except Exception:
                        lease.discard_unsubmitted()
                        raise
                    state.lease = lease
                    return proc
            options = {"stderr": stderr} if stderr is not None else {}
            return self._procs.start(key, cmd, stdout=stdout, **options)

    def _stop_monkey_lease(self, device_ip: str, state: _MonkeyBatchState) -> bool:
        """生命周期锁内停止精确远端身份；失败保留批次，不能放行同设备的新任务。"""
        if state.lease is None:
            return True

        def run(command: str) -> str:
            result = self._run(
                ["adb", "-s", device_ip, "shell", command], timeout=5, device_ip=device_ip,
            )
            return str(result.get("output", "")) if result.get("success") else ""

        try:
            if not state.lease.stop(run):
                return False
        except Exception:
            logging.getLogger(__name__).warning("Monkey 远端退出尚未确认", exc_info=True)
            return False
        state.lease = None
        return True

    @staticmethod
    def _monkey_local_active(device_ip: str, active: set[str]) -> bool:
        """主进程与日志进程共享批次归属，任一残留都不得复用设备。"""
        return f"{device_ip}_monkey" in active or f"{device_ip}_logcat" in active

    def _stop_monkey_resources(
        self, device_ip: str, state: _MonkeyBatchState, *, finishing: bool = False,
    ) -> tuple[bool, bool]:
        """确认远端和本机均已退出，返回是否确认和是否无需停止。

        先等本批次已提交的短命令响应取消，再核对归属。等候期间其他设备仍可启停，
        若旧批次已经收尾，不能再按设备名停止继任批次的进程。
        """
        with state.command_lock, self._process_lifecycle_lock:
            with self._abort_condition:
                if self._monkey_batches.get(device_ip) is not state or not state.running:
                    return True, True
            remote_stopped = self._stop_monkey_lease(device_ip, state)
            monkey_code = self._procs.stop(f"{device_ip}_monkey")
            logcat_code = self._procs.stop(f"{device_ip}_logcat")
            confirmed = remote_stopped and not self._monkey_local_active(
                device_ip, set(self._procs.active_keys),
            )
            with self._abort_condition:
                state.finished |= finishing
                if confirmed and state.finished:
                    self._monkey_batches.pop(device_ip)
                    self._aborted_devices.discard(device_ip)
            return confirmed, confirmed and monkey_code is None and logcat_code is None

    def _monkey_aborted(self, device_ip: str, state: _MonkeyBatchState | None) -> bool:
        """只允许当前批次继续执行；独立的前台探针也遵守设备取消与关闭请求。"""
        if self.is_shutting_down():
            return True
        with self._abort_condition:
            return (
                device_ip in self._aborted_devices or "*" in self._aborted_devices
                or (state is not None and (
                    state.cancelled or self._monkey_batches.get(device_ip) is not state
                ))
            )

    def _run_monkey_command(
        self, device_ip: str, state: _MonkeyBatchState, command: list[str],
    ) -> dict:
        """清日志与恢复应用均可改变设备状态，停止后不得发起，执行中也要响应取消。"""
        def cancelled() -> bool:
            return self._monkey_aborted(device_ip, state)

        with state.command_lock:
            if cancelled():
                raise RuntimeError("Aborted by user")
            result = self._run(command, timeout=30, cancelled=cancelled)
            if result.get("cancelled") or cancelled():
                raise RuntimeError("Aborted by user")
            return result

    def assert_cleanup_complete(self) -> None:
        """所有模型命令排空后报告残留；调用方应先完成其余资源清理再调用。"""
        with self._abort_condition:
            pending_remote = any(state.lease is not None for state in self._monkey_batches.values())
        if pending_remote or self._procs.active_keys:
            raise RuntimeError("Monkey cleanup is not confirmed")

    def _wait_for_monkey_abort(self, device_ip: str, timeout: float) -> bool:
        """可中断等待监控间隔，并在停止请求到达时立即唤醒。"""

        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._abort_condition:
            while device_ip not in self._aborted_devices and "*" not in self._aborted_devices:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._abort_condition.wait(remaining)
            return True

    def _get_current_package(
        self, device_ip: str, *, timeout: float = 15,
        cancelled: Callable[[], bool] | None = None, deadline: float | None = None,
    ) -> str:
        """前台读取继承运行批次的取消与截止时间，独立调用也响应模型关闭。"""
        result = detect_current_package(
            device_ip, timeout=timeout, deadline=deadline,
            cancelled=lambda: self.is_shutting_down() or bool(cancelled and cancelled()),
        )
        if result.get("success"):
            return result.get("package_name", "")
        return ""

    @staticmethod
    def _command_timed_out(command_result) -> bool:
        return command_outcome(command_result) == "timed_out"

    def _probe_current_package(self, device_ip: str) -> dict:
        """前台与连通探针共享截止时间和本设备批次取消，不查询已取消或替换的批次。"""
        deadline = time.monotonic() + 15
        with self._abort_condition:
            owned_state = self._monkey_batches.get(device_ip)

        def stopped() -> bool:
            return self._monkey_aborted(device_ip, owned_state)

        def cancelled_result() -> dict:
            return {
                "success": False, "package_name": "", "timed_out": False,
                "cancelled": True, "error": "Aborted by user",
            }

        if stopped():
            return cancelled_result()
        try:
            package_name = self._get_current_package(
                device_ip, timeout=15, deadline=deadline, cancelled=stopped,
            )
        except subprocess.TimeoutExpired as exc:
            return {
                "success": False,
                "package_name": "",
                "timed_out": True,
                "error": str(exc),
            }
        except Exception as exc:
            return {
                "success": False,
                "package_name": "",
                "timed_out": False,
                "error": str(exc),
            }

        if stopped():
            return cancelled_result()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return {
                "success": False, "package_name": "", "timed_out": True,
                "error": "Timeout(15s)",
            }
        if package_name:
            return {
                "success": True,
                "package_name": package_name,
                "timed_out": False,
                "error": "",
            }

        # 当前前台包名接口只返回解析后的字典；额外探测一次连接，确保监控决策仍包含
        # CommandRunner 的真实成功或超时状态。
        connectivity = CommandRunner.run(
            ["adb", "-s", device_ip, "shell", "echo", "ok"],
            timeout=min(query_timeout(device_ip, 5), remaining), cancelled=stopped,
        )
        if stopped():
            return cancelled_result()
        timed_out = self._command_timed_out(connectivity)
        error = str(getattr(connectivity, "error", "") or "").strip()
        if getattr(connectivity, "success", False):
            error = "No foreground package detected"
        elif not error:
            error = "Foreground package probe failed"
        return {
            "success": False,
            "package_name": "",
            "timed_out": timed_out,
            "error": error,
        }

    # 截图

    @async_command(long_running=True)
    def take_screenshot_async(
        self, device_ip: str, save_path: str, *, cancelled: Callable[[], bool] | None = None,
        destination: ScreenshotDestination | None = None,
    ) -> dict:
        """在单次预算内采集并验证完整 PNG，只有成功且未取消时原子发布最终文件。"""
        deadline = time.monotonic() + 30
        temporary = ""

        def stopped() -> bool:
            return self.is_shutting_down() or bool(cancelled and cancelled())

        def failure(message: str) -> dict:
            return {"success": False, "device_ip": device_ip, "error": message}

        try:
            if stopped():
                return failure("Cancelled")
            if destination is not None:
                if destination.device != device_ip or save_path != destination.candidate:
                    return failure("Screenshot target identity mismatch")
                try:
                    save_path = destination.prepare(
                        lambda: stopped() or time.monotonic() >= deadline,
                    )
                except (OSError, ValueError):
                    return {
                        **failure("Unable to prepare screenshot directory"),
                        "_publication_error": PUBLISH_UNAVAILABLE,
                    }
                if stopped():
                    return failure("Cancelled")
                if not save_path or time.monotonic() >= deadline:
                    return failure("Timeout(30s)")
            with tempfile.NamedTemporaryFile(
                dir=os.path.dirname(os.path.abspath(save_path)), prefix=".adblab-shot-",
                suffix=".part", delete=False,
            ) as staged:
                temporary = staged.name
            if stopped():
                return failure("Cancelled")
            if time.monotonic() >= deadline:
                return failure("Timeout(30s)")
            direct = CommandRunner.run_to_file(
                ["adb", "-s", device_ip, "exec-out", "screencap", "-p"],
                temporary, timeout=max(0, deadline - time.monotonic()), cancelled=stopped,
            )
            error = direct.error.lower()
            # 只在客户端明确不识别 exec-out 时启用旧设备兼容路径；传输中断或坏图不重拍。
            unsupported = (
                not direct.success and direct.returncode != 0 and "exec-out" in error
                and any(word in error for word in ("unknown command", "unrecognized command"))
            )
            if unsupported and not stopped():
                direct = self._capture_legacy_screenshot(device_ip, temporary, deadline, stopped)
            if stopped():
                return failure("Cancelled")
            if not direct.success:
                return failure(direct.error or "Screenshot failed")
            captured = screenshot_identity(temporary)
            if captured is None or not self._is_valid_png(temporary, decode=True):
                return failure("Invalid or incomplete screenshot")
            if stopped():
                return failure("Cancelled")
            if time.monotonic() >= deadline:
                return failure("Timeout(30s)")
            # 队列等待期间其它进程也可能取得相同名称，已验证的 PNG 只能发布到空闲路径。
            try:
                publish_new_file(temporary, save_path)
            except ArtifactError as exc:
                # 本机发布异常与设备返回的命令错误分开，任务卡仅信任前者的固定文案。
                source = str(exc)
                return {
                    **failure(QCoreApplication.translate("ADBLab", source)),
                    "_publication_error": source,
                }

            def matches_capture(path: str) -> bool:
                # 路径仍在且另一张图片也能解码，不代表它就是本次发布的文件。
                return (
                    screenshot_identity(path) == captured
                    and self._is_valid_png(path)
                    and screenshot_identity(path) == captured
                )

            confirmed = (
                destination.confirm(save_path, matches_capture)
                if destination is not None else matches_capture(save_path)
            )
            if not confirmed:
                return failure("Screenshot artifact missing or invalid")
            return {"success": True, "device_ip": device_ip, "screenshot_path": save_path}
        except OSError:
            return failure("Unable to save screenshot")
        finally:
            if temporary:
                try:
                    os.unlink(temporary)
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    # 清理失败不覆盖原始取消或采集错误，也不把本机路径放入结果和日志。
                    logging.getLogger(__name__).warning(
                        "Temporary screenshot cleanup failed (%s)", type(exc).__name__,
                    )

    def _capture_legacy_screenshot(self, device_ip, temporary, deadline, cancelled):
        """使用本任务独占的设备文件；必要清理独立有界，关闭取消仍由模型拥有。"""
        remote = f"/sdcard/adblab_screenshot_{uuid.uuid4().hex}.png"
        try:
            result = CommandRunner.run(
                ["adb", "-s", device_ip, "shell", "screencap", "-p", remote],
                timeout=max(0, deadline - time.monotonic()), cancelled=cancelled,
            )
            if not result.success:
                return result
            return CommandRunner.run(
                ["adb", "-s", device_ip, "pull", remote, temporary],
                timeout=max(0, deadline - time.monotonic()), cancelled=cancelled,
            )
        finally:
            # 用户取消或采集耗尽预算后仍回收唯一临时文件；模型关闭可中断本次清理。
            CommandRunner.run(
                ["adb", "-s", device_ip, "shell", "rm", "-f", remote],
                timeout=query_timeout(device_ip, 5), cancelled=self.is_shutting_down,
            )

    @staticmethod
    def _is_valid_png(path: str, *, decode: bool = False) -> bool:
        """检查 PNG 首尾边界；完整像素解码仅由采集工作线程请求，避免阻塞回调。"""
        try:
            with open(path, "rb") as image_file:
                if image_file.read(8) != b"\x89PNG\r\n\x1a\n":
                    return False
                image_file.seek(-12, os.SEEK_END)
                if image_file.read() != b"\x00\x00\x00\x00IEND\xaeB`\x82":
                    return False
            return not decode or not QImageReader(path, b"png").read().isNull()
        except OSError:
            return False

    # 设备日志

    _oneshot_logcat_command = staticmethod(logcat_command)

    @async_command(long_running=True)
    def retrieve_device_logs_async(self, device_ip: str, log_path: str) -> dict:
        try:
            r = self._run_readonly(self._oneshot_logcat_command(device_ip, "-d"), timeout=30)
            if not r["success"]:
                return {"success": False, "device_ip": device_ip, "error": r["error"]}
            if self.is_shutting_down():
                return {"success": False, "device_ip": device_ip, "error": "Cancelled"}
            atomic_write_text(log_path, r["output"])
            return {"success": True, "device_ip": device_ip, "log_path": log_path}
        except Exception as e:
            return {"success": False, "device_ip": device_ip, "error": f"FileError: {str(e)}"}

    @async_command
    def cleanup_device_logs_async(self, device_ip: str) -> dict:
        r = self._run(self._oneshot_logcat_command(device_ip, "-c"), timeout=30)
        if not r["success"]:
            return {"success": False, "device_ip": device_ip, "error": r["error"]}
        return {"success": True, "device_ip": device_ip, "output": r["output"]}

    # Monkey 测试

    @async_command(long_running=True)
    def run_monkey_test_async(
        self,
        device_ip: str,
        package_name: str,
        params: dict,
        sanitized_name: str,
        save_dir: str,
        index: int,
        callback=None,
        batch_id: str = "",
    ) -> dict:
        """在已登记批次内运行 Monkey，独占本批次的 logcat 读取与 Monkey 进程。

        用户停止、批次替换或模型关闭时停止本机进程并等待 lease 收口；终态先写入归档快照，
        失败或取消仍保留已生成的 monkey/logcat 日志文件。
        """
        def log(msg):
            if not callback:
                return
            try:
                callback(f"[{device_ip}] {msg}")
            except Exception:
                # 进度回调只用于诊断，异常不能破坏测试任务的终态回收。
                return

        start_time = datetime.now()
        result = {
            "device_ip": device_ip,
            "success": False,
            "monkey_log": "",
            "logcat_log": "",
            "duration": "",
            "error": "",
            "index": index,
            "batch_id": batch_id,
            "started_at": start_time.timestamp(),
            "finished_at": start_time.timestamp(),
            "seed": None,
            "cancelled": False,
        }
        monkey_fh = None
        logcat_fh = None
        owned_state = None

        try:
            # Controller 在排队前固定 seed；独立调用沿用旧随机语义并回传实际值。
            seed = params.get("seed")
            if seed is None:
                seed = random.randint(1, 99999)
            result["seed"] = seed
            with self._abort_condition:
                state = self._monkey_batches.get(device_ip)
                if state is None:
                    # 独立同步调用保留旧接口；正常 Controller 已在排队前登记。
                    state = _MonkeyBatchState(batch_id)
                    self._monkey_batches[device_ip] = state
                    self._aborted_devices.discard(device_ip)
                if state.batch_id != batch_id or state.running:
                    raise RuntimeError("Another Monkey batch is already active")
                state.running = True
                owned_state = state
                if state.cancelled or "*" in self._aborted_devices:
                    raise RuntimeError("Aborted by user")
            if isinstance(seed, bool) or not isinstance(seed, int) or not 0 <= seed <= 2147483647:
                raise ValueError("seed must be an integer between 0 and 2147483647")
            package_name = normalize_android_package(package_name)
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
            log_dir = os.path.join(save_dir, f"{sanitized_name}_monkey_{timestamp}")
            monkey_log_path = os.path.join(log_dir, "monkey.txt")
            logcat_log_path = os.path.join(log_dir, "logcat.txt")
            result.update(
                monkey_log=monkey_log_path,
                logcat_log=logcat_log_path,
            )
            self._remember_monkey_archive_result(result)
            os.makedirs(log_dir, exist_ok=True)
            log("Clearing previous device logs...")
            cleared = self._run_monkey_command(
                device_ip, owned_state, self._oneshot_logcat_command(device_ip, "-c"),
            )
            if not cleared["success"]:
                result["error"] = cleared.get("error") or "Failed to clear device logs"
                return result

            log(f"Starting logcat collection -> {logcat_log_path}")
            logcat_fh = open(logcat_log_path, "w", encoding="utf-8")
            self._start_testing_process(
                f"{device_ip}_logcat",
                ["adb", "-s", device_ip, "logcat", "-v", "time"],
                stdout=logcat_fh,
                monkey_batch=(device_ip, batch_id),
            )

            monkey_cmd = [
                "adb",
                "-s",
                device_ip,
                "shell",
                "monkey",
                "-p",
                package_name,
                "-v",
                "--throttle",
                str(params.get("throttle", 300)),
                "--pct-touch",
                str(params.get("touch", 30)),
                "--pct-motion",
                str(params.get("motion", 15)),
                "--pct-trackball",
                str(params.get("trackball", 0)),
                "--pct-nav",
                str(params.get("nav", 20)),
                "--pct-majornav",
                str(params.get("majornav", 10)),
                "--pct-syskeys",
                str(params.get("syskeys", 5)),
                "--pct-appswitch",
                str(params.get("appswitch", 8)),
                "--pct-anyevent",
                str(params.get("anyevent", 10)),
                "--pct-pinchzoom",
                str(params.get("pinch", 2)),
                "-s",
                str(seed),
            ]
            if params.get("ignore_crashes", True):
                monkey_cmd.append("--ignore-crashes")
            if params.get("ignore_timeouts", True):
                monkey_cmd.append("--ignore-timeouts")
            if params.get("ignore_security", True):
                monkey_cmd.append("--ignore-security-exceptions")
            monkey_cmd.append("--kill-process-after-error")
            total_events = params.get("events", 10000)
            monkey_cmd.append(str(total_events))

            log(f"Monkey: {' '.join(monkey_cmd)}")

            monkey_fh = open(monkey_log_path, "w", encoding="utf-8")
            monkey_proc = self._start_testing_process(
                f"{device_ip}_monkey",
                monkey_cmd,
                stdout=monkey_fh,
                monkey_batch=(device_ip, batch_id),
            )

            log("Starting Monkey Test monitoring loop...")
            consecutive_off = 0
            recovery_count = 0
            interval = 60
            probe_failures = 0

            while monkey_proc.poll() is None:
                if self._wait_for_monkey_abort(device_ip, 0):
                    log("Monkey test aborted by user.")
                    result["error"] = "Aborted by user"
                    return result
                probe = self._probe_current_package(device_ip)
                if probe.get("cancelled") or self._wait_for_monkey_abort(device_ip, 0):
                    result["error"] = "Aborted by user"
                    break
                if not probe["success"]:
                    probe_failures += 1
                    failure_kind = "timed out" if probe["timed_out"] else "failed"
                    log(
                        f"Foreground app probe {failure_kind} "
                        f"({probe_failures}/3): {probe['error']}"
                    )
                    if probe_failures >= 3:
                        if probe["timed_out"]:
                            result["error"] = "Device appears disconnected"
                        else:
                            result["error"] = (
                                f"Foreground app probe failed 3 consecutive times: {probe['error']}"
                            )
                        break
                    if self._wait_for_monkey_abort(device_ip, interval):
                        result["error"] = "Aborted by user"
                        break
                    continue

                probe_failures = 0
                current_app = probe["package_name"]
                if current_app and current_app != package_name:
                    consecutive_off += 1
                    log(f"App off-target (current={current_app}, streak={consecutive_off})")
                else:
                    if consecutive_off > 0:
                        log(f"App back on target ({package_name})")
                    consecutive_off = 0

                # 分层恢复策略在连续两次偏离目标包时触发。
                if consecutive_off >= 2:
                    recovery_count += 1
                    if recovery_count > 5:
                        log("Max recovery (5) reached, stopping test")
                        result["error"] = "Exceeded max recovery attempts"
                        break

                    if recovery_count <= 3:
                        log(
                            f"Light recovery #{recovery_count}: bringing app back "
                            f"(monkey -p {package_name} 1)"
                        )
                        self._run_monkey_command(
                            device_ip, owned_state,
                            ["adb", "-s", device_ip, "shell", "monkey", "-p", package_name, "1"],
                        )
                    else:
                        log(
                            f"Heavy recovery #{recovery_count}: "
                            "killing monkey and restarting..."
                        )
                        with self._process_lifecycle_lock:
                            if self._monkey_aborted(device_ip, owned_state):
                                raise RuntimeError("Aborted by user")
                            if not self._stop_monkey_lease(device_ip, owned_state):
                                raise RuntimeError("Monkey stop is not confirmed")
                            key = f"{device_ip}_monkey"
                            self._procs.stop(key)
                            if key in self._procs.active_keys:
                                raise RuntimeError("Monkey stop is not confirmed")

                        executed = self._count_executed_events(monkey_log_path)
                        remaining = max(1, total_events - executed)
                        log(f"Executed {executed}/{total_events} events, {remaining} remaining")

                        log(f"Force-stopping {package_name}...")
                        self._run_monkey_command(
                            device_ip, owned_state,
                            ["adb", "-s", device_ip, "shell", "am", "force-stop", package_name],
                        )
                        if self._wait_for_monkey_abort(device_ip, 1):
                            result["error"] = "Aborted by user"
                            break

                        monkey_fh.close()
                        monkey_fh = open(monkey_log_path, "a", encoding="utf-8")
                        monkey_fh.write(
                            f"\n--- Heavy recovery #{recovery_count} @ {datetime.now()}, "
                            f"{remaining} events ---\n"
                        )
                        monkey_fh.flush()

                        restart_cmd = monkey_cmd.copy()
                        restart_cmd[-1] = str(remaining)
                        for i, arg in enumerate(restart_cmd):
                            if arg == "--pct-appswitch" and i + 1 < len(restart_cmd):
                                restart_cmd[i + 1] = "0"
                            elif arg == "--pct-syskeys" and i + 1 < len(restart_cmd):
                                restart_cmd[i + 1] = "2"

                        log(f"Restart monkey: {' '.join(restart_cmd)}")
                        monkey_proc = self._start_testing_process(
                            f"{device_ip}_monkey",
                            restart_cmd,
                            stdout=monkey_fh,
                            monkey_batch=(device_ip, batch_id),
                        )
                        log(f"New monkey started (pid={monkey_proc.pid})")

                    consecutive_off = 0

                if self._wait_for_monkey_abort(device_ip, interval):
                    result["error"] = "Aborted by user"
                    break

            if self._wait_for_monkey_abort(device_ip, 0):
                result["error"] = "Aborted by user"
            result["duration"] = str(datetime.now() - start_time)
            return_code = monkey_proc.poll()
            if result["error"]:
                result["success"] = False
                log(f"Monkey test failed for {device_ip}: {result['error']}")
            elif return_code not in (0, None):
                result["success"] = False
                result["error"] = f"Monkey exited with code {return_code}"
                log(result["error"])
            else:
                result["success"] = True

        except Exception as e:
            result["error"] = str(e)
            result["duration"] = str(datetime.now() - start_time)
            log(f"Monkey test failed: {e}")

        finally:
            if owned_state is not None:
                confirmed, _ = self._stop_monkey_resources(device_ip, owned_state, finishing=True)
                if owned_state.cancelled:
                    result.update(success=False, error="Aborted by user")
                if not confirmed:
                    result["success"] = False
                    result["error"] = result["error"] or "Monkey stop is not confirmed"
                    result["cleanup_error"] = "Monkey stop is not confirmed"
                elif result["success"]:
                    log(f"Monkey test complete for {device_ip} / ({index})")
            for fh in (monkey_fh, logcat_fh):
                try:
                    if fh:
                        fh.close()
                except Exception:
                    pass
            result["finished_at"] = time.time()
            result["duration"] = str(datetime.now() - start_time)
            result["cancelled"] = result["error"] == "Aborted by user"
            # 失败或用户停止后仍可能产生有效采集文件，显式标记已存在的附件。
            result["available_artifacts"] = [
                result[key] for key in ("monkey_log", "logcat_log")
                if result.get(key) and os.path.isfile(result[key])
            ]
            result["terminal"] = True
            if owned_state is not None:
                self._remember_monkey_archive_result(result)

        return result

    def _count_executed_events(self, log_path: str) -> int:
        """统计 monkey log 中已执行的 Sending 事件数，用于断点续跑。"""
        try:
            count = 0
            with open(log_path, encoding="utf-8", errors="ignore") as f:
                for line in f:
                    if ":Sending" in line:
                        count += 1
            return count
        except (OSError, FileNotFoundError):
            return 0

    @async_command
    def kill_monkey_async(
        self, device_ip: str, index: int, batch_id: str = "", *,
        expected_state: object | None = None,
    ) -> dict:
        """只停止提交时登记的实例，独立调用在执行时补登记取消。

        批次不存在或无在途进程时返回 already_stopped；停止未确认时 success=False 并保留
        资源，交给关闭阶段的清理继续处理。
        """
        try:
            if expected_state is None:
                expected_state = self.request_monkey_stop(device_ip, batch_id)
            with self._abort_condition:
                state = self._monkey_batches.get(device_ip)
                if (state is None or state is not expected_state
                        or (batch_id and state.batch_id != batch_id)):
                    return {
                        "device_ip": device_ip, "index": index, "batch_id": batch_id,
                        "success": True, "message": "Monkey is not running",
                        "already_stopped": True,
                    }
            success, already_stopped = self._stop_monkey_resources(device_ip, state)
            if already_stopped:
                message = "Monkey is not running"
            elif success:
                message = "Monkey process stopped"
            else:
                message = "Monkey stop is not confirmed"
            result = {
                "device_ip": device_ip,
                "index": index,
                "success": success,
                "message": message,
                "already_stopped": already_stopped,
            }
        except Exception as exc:
            result = {
                "device_ip": device_ip,
                "index": index,
                "success": False,
                "message": str(exc),
                "already_stopped": False,
            }
        if batch_id:
            result["batch_id"] = batch_id
        return result

    # Bugreport

    @async_command(long_running=True)
    def capture_bugreport_async(
        self, device_ip: str, save_root: str, index: int, callback=None
    ) -> dict:
        """在独占目录采集报告；长进程不占短命令锁，失败只移除本次空目录。"""
        def log(msg):
            if callback:
                callback(f"[{index}] {msg}")

        result = {"device_ip": device_ip, "index": index, "success": False}
        target_dir = None
        try:
            # 短预检保留客户端启动保护；失败或关闭后不能继续启动报告进程。
            log("Getting Android version...")
            r = self._run_readonly(
                ["adb", "-s", device_ip, "shell", "getprop", "ro.build.version.release"],
            )
            if not r["success"] or self.is_shutting_down():
                result["message"] = f"Bugreport failed: {r.get('error') or 'Cancelled'}"
                if r.get("cancelled") or self.is_shutting_down():
                    result["cancelled"] = True
                return result
            try:
                android_version = tuple(map(int, r["output"].split(".")))
            except ValueError:
                result["message"] = "Invalid Android version format"
                return result

            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            os.makedirs(save_root, exist_ok=True)
            # 独占目录定义本次产物集合，后处理不得借用其他运行的历史文件。
            target_dir = tempfile.mkdtemp(
                prefix=diagnostic_prefix("bugreport", device_ip, timestamp), dir=save_root,
            )
            log(f"Created directory: {os.path.basename(target_dir)}")
            log("Running: adb bugreport ... this may take several minutes (up to 10 minutes)")
            if android_version >= (8, 0):
                bugreport_cmd = report_command(device_ip, "bugreport", target_dir)
            else:
                output_file = os.path.join(target_dir, "bugreport.txt")
                bugreport_cmd = report_command(device_ip, "bugreport", output_file)

            bugreport = self._run_bugreport_process(bugreport_cmd)
            if not bugreport["success"]:
                result["message"] = f"Bugreport failed: {bugreport['error']}"
                if bugreport.get("cleanup_pending"):
                    result["cleanup_pending"] = True
                if bugreport.get("cancelled"):
                    result["cancelled"] = True
                return result
            if self.is_shutting_down():
                result.update(cancelled=True, message="Bugreport failed: Cancelled")
                return result
            log("Bugreport command completed")
            artifacts = [
                entry for entry in os.scandir(target_dir)
                if entry.name.startswith("bugreport") and entry.name.endswith((".zip", ".txt"))
                and entry.is_file() and entry.stat().st_size > 0
            ]
            if not artifacts:
                result["message"] = "No bugreport file was produced"
                return result
            if not self._extract_bugreport_zips(target_dir, log):
                result["message"] = "Failed to extract bugreport ZIP"
                return result
            if self.is_shutting_down():
                result.update(cancelled=True, message="Bugreport failed: Cancelled")
                return result
            if not self._scan_and_convert_bugreport_txt(target_dir, log):
                log("No bugreport text files converted to HTML.")
            if self.is_shutting_down():
                result.update(cancelled=True, message="Bugreport failed: Cancelled")
                return result
            result.update(
                success=True, message=f"Bugreport saved in {target_dir}", bugreport_path=target_dir,
            )
            return result
        except Exception as e:
            result["message"] = f"Bugreport failed: {e}"
            if self.is_shutting_down():
                result["cancelled"] = True
            return result
        finally:
            if (target_dir is not None and not result["success"]
                    and not result.get("cleanup_pending")):
                try:
                    # 仅移除本次空目录；部分下载和已有报告留给用户，不递归清理。
                    os.rmdir(target_dir)
                except OSError as exc:
                    if exc.errno not in {errno.ENOTEMPTY, errno.EEXIST, errno.ENOENT}:
                        logging.getLogger(__name__).warning("Bugreport 空目录清理失败")

    def _run_bugreport_process(self, command: list[str]) -> dict:
        """独占管理采集客户端，最多等待十分钟；取消/超时另留两秒确认本机进程退出。"""
        key = f"bugreport_{uuid.uuid4().hex}"
        deadline = time.monotonic() + 600
        result = {"success": False, "error": "Bugreport did not complete"}
        # 输出落入临时流，防止报告进度填满管道；错误信息仅读取有界尾部。
        with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as error:
            try:
                proc = self._start_testing_process(key, command, stdout=output, stderr=error)
                while True:
                    code = proc.poll()
                    if self.is_shutting_down():
                        result.update(error="Cancelled", cancelled=True)
                        break
                    if time.monotonic() >= deadline:
                        result["error"] = "Timeout(600s)"
                        break
                    if code is not None:
                        if code == 0:
                            result = {"success": True}
                        else:
                            detail = ""
                            for stream in (error, output):
                                stream.seek(0, os.SEEK_END)
                                stream.seek(max(0, stream.tell() - 16384))
                                detail = stream.read(16384).decode(
                                    "utf-8", errors="replace",
                                ).strip()
                                if detail:
                                    break
                            result["error"] = detail or f"adb bugreport exited with code {code}"
                        break
                    self._shutdown_started.wait(min(0.1, max(0, deadline - time.monotonic())))
            except Exception as exc:
                result = {"success": False, "error": str(exc)}
                if self.is_shutting_down():
                    result["cancelled"] = True
            finally:
                self._procs.stop(key, timeout=2)
                if key in self._procs.active_keys:
                    result = {
                        "success": False, "error": "Bugreport client exit was not confirmed",
                        "cleanup_pending": True,
                    }
        return result

    def _extract_bugreport_zips(self, target_dir: str, log) -> bool:
        zip_files = [f for f in os.listdir(target_dir) if f.endswith(".zip")]
        if not zip_files:
            log("No ZIP found, continuing")
            return True
        try:
            for zip_file in zip_files:
                zip_path = os.path.join(target_dir, zip_file)
                log(f"Extracting ZIP: {zip_file}")
                with zipfile.ZipFile(zip_path, "r") as zip_ref:
                    safe_extract_zip(zip_ref, target_dir)
            log("Extracted ZIP successfully")
            return True
        except Exception as e:
            log(f"Failed to unzip: {e}")
            return False

    def _scan_and_convert_bugreport_txt(self, target_dir: str, log) -> bool:
        log("Scanning for bugreport text files...")
        found_html = False
        for root, _, files in os.walk(target_dir):
            for f in files:
                if self.is_shutting_down():
                    return found_html
                if f.startswith("bugreport") and f.endswith(".txt"):
                    txt_path = os.path.join(root, f)
                    log(f"Found bugreport text: {f}")
                    try:
                        self._convert_bugreport_to_html(txt_path, log=log)
                        found_html = True
                    except Exception:
                        continue
        return found_html

    def _convert_bugreport_to_html(self, bugreport_txt_path: str, log=None):
        jar_path = resource_path("resources/chkbugreport-0.5-215.jar")
        if not os.path.isfile(jar_path):
            raise RuntimeError(f"chkbugreport jar not found: {jar_path}")
        if not shutil.which("java"):
            raise RuntimeError("java executable not found in PATH")
        cmd = ["java", "-jar", jar_path, bugreport_txt_path]
        if log:
            log(f"Converting to HTML: {os.path.basename(bugreport_txt_path)}")
        r = CommandRunner.run(cmd, timeout=120, cancelled=self.is_shutting_down)
        if r.success:
            if log:
                log("Bugreport HTML generated successfully.")
        else:
            if log:
                log(f"Conversion failed: {r.error}")
            raise RuntimeError(r.error)

    # ANR 文件拉取

    @async_command(long_running=True)
    def pull_anr_files_async(
        self, device_ip: str, sanitized_name: str, save_dir: str, index: int
    ) -> dict:
        try:
            os.makedirs(save_dir, exist_ok=True)
            # 调用者提供展示前缀；目录身份由原子创建决定，不复用历史拉取结果。
            device_anr_dir = tempfile.mkdtemp(prefix=f"{sanitized_name}_", dir=save_dir)
        except OSError:
            # 异步边界必须保留 message；控制器按它发布失败原因，不能落到通用错误字典。
            return {
                "device_ip": device_ip,
                "success": False,
                "index": index,
                "message": "Failed to prepare the ANR output directory.",
            }
        r = self._run(
            report_command(device_ip, "anr", device_anr_dir),
            timeout=30,
            device_ip=device_ip,
        )
        if r["success"]:
            return {
                "device_ip": device_ip,
                "success": True,
                "index": index,
                "message": f"ANR files saved to {device_anr_dir}",
                "artifact_path": device_anr_dir,
            }
        return {
            "device_ip": device_ip,
            "success": False,
            "index": index,
            "message": f"Failed to pull ANR files.\n{r['error']}",
        }
