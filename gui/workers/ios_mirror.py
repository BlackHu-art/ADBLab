"""为每个 USB 镜像独占一个受控子进程，Qt 只接收状态变化。"""

from __future__ import annotations

import os
import platform
import queue
import subprocess
import sys
import threading
import time
from contextlib import nullcontext
from pathlib import Path
from uuid import UUID

from PySide6.QtCore import QObject, Signal

from core.exec import CommandRunner, ProcessRunner
from core.settings_manager import AppSettings
from gui.i18n import resolve_language, tr
from services.devices.ios_identity import normalize_udid
from services.devices.ios_model_names import has_home_indicator
from services.remote.ios_native import CaptureError

_FIRST_FRAME_TIMEOUT = 60.0
# 覆盖在途 USB 请求、会话删除、Xcode 退出以及原生采集资源释放。
IOS_PREVIEW_STOP_GRACE = 15.0
_MAC_REOPEN_INTERVAL = 4.0

_ERRORS = {
    "invalid_device": "设备标识无效，请刷新设备列表。",
    "binding_required": "请只连接这台设备并启动一次镜像，然后再接回其他设备。",
    "unsupported": "当前平台不支持 iOS USB 镜像。",
    "switch_helper_missing": "缺少匹配的 iPhoneMirror USB 切换组件，请检查完整安装。",
    "backend_missing": "缺少 iOS 镜像组件，请检查平台安装说明。",
    "backend_incompatible": "iOS 镜像组件版本或架构不匹配。",
    "permission_denied": "请允许当前启动程序使用相机，然后重试镜像。",
    "device_unavailable": "未找到这台设备的屏幕，请解锁设备、信任电脑后重试。",
    "driver_unavailable": "请检查 Apple USB 支持和镜像采集驱动。",
    "busy": "此设备正在被其他采集程序使用。",
    "first_frame_timeout": "等待设备首帧超时，请检查连接和采集权限。",
    "capture_failed": "镜像采集失败，请检查设备连接后重试。",
    "cleanup_failed": "镜像资源释放失败，请检查设备连接后重试。",
}


def _worker_command() -> list[str]:
    """源码与冻结应用均调用各自的入口，命令与诊断不包含设备标识。"""
    command = [sys.executable]
    if not getattr(sys, "frozen", False):
        command.append(str(Path(__file__).resolve().parents[2] / "main.py"))
    return [*command, "--ios-mirror-worker"]


def _mac_preview_environment() -> dict[str, str] | None:
    """只给 Intel Mac 预览子进程补充系统 Swift 库的查找路径。"""
    if sys.platform != "darwin" or platform.machine() != "x86_64":
        return None
    # PyObjC 的 x86_64 CoreMedia 扩展引用 @rpath/libswiftCoreMedia.dylib，
    # 部分 Python 入口没有 LC_RPATH，需在启动时指定直接搜索路径。
    env = os.environ.copy()
    key = "DYLD_LIBRARY_PATH"
    previous = env.get(key)
    env[key] = "/usr/lib/swift" + (f":{previous}" if previous else "")
    return env


def check_preview_worker() -> bool:
    """仅供 macOS 离线打包自检，按实际预览入口验证子进程的框架与回调注册。"""
    result = CommandRunner.run(
        [*_worker_command(), "--self-check"], timeout=15, input_bytes=b"", native_only=True,
        env=_mac_preview_environment(),
    )
    if result.success and result.output.strip() == "ios-frame-delegate: ready":
        return True
    # 子进程异常可能包含本机路径，只向发布日志输出可识别的固定诊断和退出码。
    markers = (
        "libswiftCoreMedia.dylib", "Library not loaded", "Symbol not found",
        "ModuleNotFoundError", "ImportError", "AVCaptureVideoDataOutputSampleBufferDelegate",
        "TypeError", "AttributeError", "Timeout",
    )
    reason = next((name for name in markers if name in result.error), "missing ready")
    print(f"ios-frame-delegate: {reason}, exit={result.returncode}", file=sys.stderr)
    return False


def _worker_launch():
    """Windows 核心库需要可执行文件和 USB 恢复工具相邻，其他平台使用标准入口。"""
    if sys.platform == "win32":
        from services.remote.ios_windows_host import windows_worker_launch

        return windows_worker_launch()
    return nullcontext((_worker_command(), _mac_preview_environment()))


def windows_usb_stop_budget_seconds(count: int) -> float:
    """停止包含 USB 模式还原和驱动重连；总预算按共用控制器的串行还原累加。"""
    return max(0, count) * 90.0


def _read_protocol(pipe, messages: queue.Queue[str]) -> None:
    """只转交有限的状态码，丢弃外部框架日志和未识别内容。"""
    try:
        with pipe:
            for line in pipe:
                message = line.strip()
                if message in {"ready", "waiting_for_frame"} or (
                    message.startswith("bound:") and len(message) == 42
                ):
                    messages.put(message)
                elif message.startswith("error:"):
                    code = message[6:]
                    messages.put(code if code in _ERRORS else "capture_failed")
    except (OSError, ValueError):
        messages.put("capture_failed")
    finally:
        messages.put("eof")


class IOSMirrorBindings:
    """同一远控页仅在内存中保留经首帧验证的 macOS 屏幕源对应关系。"""

    def __init__(self) -> None:
        self._sources: dict[str, str] = {}
        self._recover_until: dict[str, float] = {}
        self._lock = threading.Lock()
        self._active = 0

    def change_active_count(self, delta: int) -> int:
        """统计同一面板可能同时恢复 USB 的会话，供停止与退出预算使用。"""
        with self._lock:
            self._active += delta
            return self._active

    def windows_stop_budget(self) -> float:
        """单次停止也可能排在同一控制器上其他已提交的还原请求之后。"""
        with self._lock:
            return windows_usb_stop_budget_seconds(self._active)

    def released(self, udid: str) -> None:
        """macOS 需要短暂交还 USB 屏幕源，过早启动的新进程可能始终枚举不到它。"""
        now = time.monotonic()
        with self._lock:
            self._recover_until = {k: end for k, end in self._recover_until.items() if end > now}
            self._recover_until[normalize_udid(udid)] = now + _MAC_REOPEN_INTERVAL

    def reopen_delay(self, udid: str) -> float:
        """仅同一台刚结束预览的设备需要等待，其他设备可独立启动。"""
        with self._lock:
            return max(0.0, self._recover_until.get(normalize_udid(udid), 0.0) - time.monotonic())

    def source_for(self, udid: str) -> str:
        """读取已验证的源；进程参数、用户配置与任务记录都不保存此值。"""
        with self._lock:
            return self._sources.get(normalize_udid(udid), "")

    def remember(self, udid: str, source: str) -> bool:
        """同一个采集源只归属于一台 USB 设备，冲突时拒绝建立新对应关系。"""
        key = normalize_udid(udid)
        try:
            canonical = str(UUID(source))
        except ValueError:
            return False
        if not key or canonical != source.lower():
            return False
        with self._lock:
            if any(value == canonical and other != key for other, value in self._sources.items()):
                return False
            self._sources[key] = canonical
            return True


class IOSMirrorProcess(QObject):
    """单次镜像的工作线程持有进程和管道。停止请求不等待，可由关闭监督器发起。"""

    ready = Signal()
    waiting_for_frame = Signal()
    failed = Signal(str)
    cleanup_failed = Signal(str)
    finished = Signal()

    def __init__(
        self, udid: str, parent: QObject | None = None, *,
        bindings: IOSMirrorBindings | None = None, product_type: str = "",
    ):
        super().__init__(parent)
        self._udid = udid
        self._home_indicator = has_home_indicator(product_type)
        self._language = resolve_language(AppSettings.instance().get("language", "Auto"))
        self._bindings = bindings if bindings is not None else IOSMirrorBindings()
        self._stop = threading.Event()
        self._focus = threading.Event()
        self._done = threading.Event()
        self._cleanup_error = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        """在 GUI 线程提交一次启动，进程创建和首帧等待均在后台。"""
        if self._thread is not None or self._done.is_set():
            return
        self._thread = threading.Thread(target=self._run, name="ios-mirror")
        try:
            self._thread.start()
        except RuntimeError:
            self._thread = None
            self._done.set()
            self.failed.emit(tr(_ERRORS["capture_failed"]))
            self.finished.emit()

    def stop(self) -> None:
        """撤销准备或请求关闭本机窗口；重复调用合并为同一次停止。"""
        self._stop.set()

    def focus(self) -> None:
        """让此会话的已有预览窗口回到前台。"""
        self._focus.set()

    def is_running(self) -> bool:
        """工作线程启动后直到所有进程资源交还为止都算在途。"""
        return self._thread is not None and not self._done.is_set()

    def wait(self, timeout_seconds: float) -> bool:
        """供退出监督器有界等待，包括管道 reader 的真实退出。"""
        thread = self._thread
        if thread is None:
            return True
        thread.join(max(0.0, timeout_seconds))
        return not thread.is_alive()

    def _run(self) -> None:
        self._bindings.change_active_count(1)
        try:
            if self._stop.is_set():
                return
            if not normalize_udid(self._udid):
                self.failed.emit(tr(_ERRORS["invalid_device"]))
                return
            delay = self._bindings.reopen_delay(self._udid) if sys.platform == "darwin" else 0
            if self._stop.wait(delay):
                return
            with _worker_launch() as (command, env):
                if not self._stop.is_set():
                    self._capture(command, env)
        except CaptureError as exc:
            reason = str(exc)
            if reason == "cleanup_failed":
                self._report_cleanup_failure()
            elif not self._stop.is_set():
                self.failed.emit(tr(_ERRORS.get(reason, _ERRORS["capture_failed"])))
        except (OSError, RuntimeError, ValueError):
            if not self._stop.is_set():
                self.failed.emit(tr(_ERRORS["capture_failed"]))
        finally:
            self._bindings.change_active_count(-1)
            self._done.set()
            self.finished.emit()

    def cleanup_error_type(self) -> str:
        """向退出监督器同步报告驱动恢复错误，无需等待 GUI 信号投递。"""
        return "IOSMirrorCleanupFailed" if self._cleanup_error.is_set() else ""

    def _report_cleanup_failure(self) -> None:
        if not self._cleanup_error.is_set():
            self._cleanup_error.set()
            self.cleanup_failed.emit(tr(_ERRORS["cleanup_failed"]))

    def _capture(self, command, env) -> None:
        # 逐台关闭监督器拥有这个进程。ADBController 的全局停止不能截断 USB 还原。
        environment = dict(os.environ if env is None else env)
        environment["ADBLAB_PREVIEW_LANGUAGE"] = self._language
        environment["ADBLAB_PREVIEW_HOME_INDICATOR"] = "1" if self._home_indicator else "0"
        process = ProcessRunner().spawn(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", errors="replace", bufsize=1, env=environment,
        )
        reader = None
        try:
            assert process.stdin is not None and process.stdout is not None
            messages: queue.Queue[str] = queue.Queue()
            output_thread = threading.Thread(
                target=_read_protocol, args=(process.stdout, messages), name="ios-mirror-output",
            )
            output_thread.start()
            reader = output_thread
            source = self._bindings.source_for(self._udid)
            process.stdin.write((f"{self._udid} {source}" if source else self._udid) + "\n")
            process.stdin.flush()
            self._monitor(process, messages)
        finally:
            if process.stdin is not None:
                try:
                    process.stdin.close()
                except OSError:
                    pass  # 子进程先行退出时，写端可能已失效。
            if process.poll() is None:
                self._report_cleanup_failure()
                process.kill()
            process.wait()
            if sys.platform == "darwin":
                self._bindings.released(self._udid)
            if reader is not None:
                reader.join()
            elif process.stdout is not None:
                process.stdout.close()

    def _monitor(self, process, messages: queue.Queue[str]) -> None:
        first_frame = False
        waiting = False
        failed = False
        source = ""
        eof = False
        stop_at = None
        stop_grace = IOS_PREVIEW_STOP_GRACE
        deadline = time.monotonic() + _FIRST_FRAME_TIMEOUT
        while True:
            now = time.monotonic()
            if stop_at is None and not self._stop.is_set() and not first_frame and now >= deadline:
                failed = True
                self.failed.emit(tr(_ERRORS["first_frame_timeout"]))
                self._stop.set()
            if self._stop.is_set():
                if stop_at is None:
                    stop_at = now
                    if sys.platform == "win32":
                        stop_grace = self._bindings.windows_stop_budget()
                    if process.poll() is None:
                        process.stdin.write("stop\n")
                        process.stdin.flush()
                if now - stop_at >= stop_grace:
                    return
            elif self._focus.is_set() and first_frame:
                self._focus.clear()
                process.stdin.write("focus\n")
                process.stdin.flush()
            code = process.poll()
            if eof and code is not None:
                if not self._stop.is_set() and (not first_frame or code != 0):
                    self.failed.emit(tr(_ERRORS["capture_failed"]))
                elif self._stop.is_set() and code and not failed and sys.platform == "win32":
                    self._report_cleanup_failure()
                return
            try:
                event = messages.get(timeout=0.04)
            except queue.Empty:
                continue
            if event == "eof":
                eof = True
            elif event == "cleanup_failed":
                self._report_cleanup_failure()
                self._stop.set()
            elif not self._stop.is_set():
                if event.startswith("bound:"):
                    source = event[6:]
                elif event == "waiting_for_frame":
                    if not first_frame:
                        # 子进程仍在轮询正常的采集会话；沉默或挂起后仍按原看门狗期限回收。
                        deadline = time.monotonic() + _FIRST_FRAME_TIMEOUT
                        if not waiting:
                            waiting = True
                            self.waiting_for_frame.emit()
                elif event == "ready":
                    if not first_frame:
                        if source and not self._bindings.remember(self._udid, source):
                            failed = True
                            self.failed.emit(tr(_ERRORS["binding_required"]))
                            self._stop.set()
                        else:
                            first_frame = True
                            self.ready.emit()
                else:
                    failed = True
                    self.failed.emit(tr(_ERRORS[event]))
                    self._stop.set()
