"""提供设备 Logcat 实时采集的工作线程、背压批处理与日志等级常量。"""

import re
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from enum import Enum
from queue import Empty, Full, Queue
from typing import Any

from PySide6.QtCore import QThread, Signal

from core.adb_query import query_timeout
from core.exec import CommandResult, CommandRunner, ProcessRunner
from core.native_backend import native_backend
from models.base.focus_detector import detect_current_package
from utils.adb_values import normalize_android_package

THREADTIME_RE = re.compile(
    r"^\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\.\d+\s+"
    r"(?P<pid>\d+)\s+\d+\s+(?P<level>[VDIWEAFS])\s+"
)
FALLBACK_RE = re.compile(r"\b([VDIWEAFS])/[^\s:]+")
_BRIEF_HEADER = re.compile(r"[VDIWEAFS]/[^\s:]+(?:\s*\(\s*\d+\))?:")

LEVEL_ORDER = {"V": 0, "D": 1, "I": 2, "W": 3, "E": 4, "F": 5, "A": 5, "S": 6}
LEVEL_LABELS = {
    "V": "详细及以上",
    "D": "调试及以上",
    "I": "信息及以上",
    "W": "警告及以上",
    "E": "错误及以上",
    "F": "严重错误",
    "S": "静默",
}


class LogcatTerminationKind(str, Enum):
    CANCELLED = "cancelled"
    START_FAILED = "start_failed"
    UNEXPECTED_EXIT = "unexpected_exit"


@dataclass(frozen=True)
class LogcatTermination:
    kind: LogcatTerminationKind
    exit_code: int | None = None
    error_type: str = ""


@dataclass(frozen=True)
class LogcatBatch:
    lines: tuple[tuple[str, str, int], ...]
    dropped_before: int = 0
    generation: int = 0
    ios_processes: tuple[str, ...] = ()
    # 每个筛选代次首次交付的真实日志头位置。无头前缀和工具诊断不能触发页面换批。
    first_record: int | None = None


class LogcatWorker(QThread):
    normalize_filter = staticmethod(normalize_android_package)
    INVALID_FILTER_MESSAGE = "包名格式无效，请输入有效包名后按 Enter"
    USES_PID_PROBE = True
    CONNECT_TIMEOUT: float | None = None
    BATCH_SIZE = 100
    PARSE_BATCH_SIZE = BATCH_SIZE
    BATCH_INTERVAL_SECONDS = 0.075
    MAX_INFLIGHT_BATCHES = 8
    ACK_GRACE_SECONDS = 0.008
    PID_REFRESH_SECONDS = 1.0
    PID_PROBE_TIMEOUT_SECONDS = 5
    RAW_QUEUE_SIZE = 2048
    QUEUE_POLL_SECONDS = 0.05

    line_ready = Signal(str, str, int)
    lines_ready = Signal(object)
    dropped_ready = Signal(int)
    status_changed = Signal(str)
    terminated = Signal(object)

    # 页面连接的回调句柄，由 LiveLogcatStream 写入，供断开时安全解绑。
    _dialog_lines_handler: Callable[..., Any] | None
    _dialog_dropped_handler: Callable[..., Any] | None
    _dialog_status_handler: Callable[..., Any] | None
    _dialog_ended_handler: Callable[..., Any] | None
    _dialog_finished_handler: Callable[..., Any] | None
    _supervisor_task_id: str | None

    def __init__(self, device_ip: str, package: str = ""):
        super().__init__()
        self.device_ip = device_ip
        self.package = package.strip()
        self._process_key = f"logcat_{id(self)}"
        self._process_runner = ProcessRunner()
        self._proc = None
        self._cancel_requested = threading.Event()
        self._stop_event = threading.Event()
        self._finished_event = threading.Event()
        self._batch_lock = threading.Condition()
        self._package_lock = threading.Lock()
        self._package_changed_event = threading.Event()
        self._package_generation = 0
        self._filter_pids: frozenset[int] = frozenset()
        self._last_filter_status: tuple[str, str, tuple[int, ...]] | None = None
        self._reader_thread: threading.Thread | None = None
        self._pid_thread: threading.Thread | None = None
        self._reader_error: Exception | None = None
        self._inflight_batches = 0
        self._dropped_lines = 0
        self._capture_connected = self.CONNECT_TIMEOUT is None
        self._readers_ready = False
        self._confirmed_generation = -1
        self._capture_ended = False

    def update_package(self, package: str) -> bool:
        """原子切换运行中的包过滤目标；非法包名保持原过滤目标不变。"""

        requested = package.strip()
        if requested:
            try:
                requested = self.normalize_filter(requested)
            except ValueError:
                self.status_changed.emit(self.INVALID_FILTER_MESSAGE)
                return False
        with self._package_lock:
            self.package = requested
            self._package_generation += 1
            # 切换代次后先清空 PID，避免探测完成前泄漏旧包或全设备日志。
            self._filter_pids = frozenset()
            self._last_filter_status = None
            self._package_changed_event.set()
        # 先释放筛选锁。旧代次若正在等回执，立即唤醒并由投递处复核代次。
        with self._batch_lock:
            self._batch_lock.notify()
        return True

    @property
    def cancel_requested(self) -> bool:
        """区分外部取消与自然退出时的止读信号，后者仍可交付已验证的尾批。"""
        return self._cancel_requested.is_set()

    def _cancel_capture(self) -> None:
        self._cancel_requested.set()
        self._stop_event.set()
        self._package_changed_event.set()
        with self._batch_lock:
            self._batch_lock.notify()

    def request_stop(self):
        """向 logcat 线程和受跟踪进程发送幂等停止请求。"""
        # 启动可能仍在解析工具或创建进程；取消意图不能等待启动返回。
        self._cancel_capture()
        self._process_runner.request_stop(self._process_key)

    def force_stop(self, timeout_seconds: float) -> bool:
        """在给定预算内强制终止受跟踪进程。"""
        self._cancel_capture()
        return self._process_runner.force_stop(self._process_key, timeout_seconds)

    def stop(self):
        """保留兼容停止入口；这里只请求停止，不等待进程退出。"""
        self.request_stop()

    def abandon_unstarted(self) -> None:
        """启动失败且线程从未进入运行态时，补齐不会由 run 设置的结束事件。"""
        if not self.isRunning() and not self.isFinished():
            self._finished_event.set()

    def is_active(self) -> bool:
        """线程、收尾事件或受跟踪进程任一未结束即为活动。

        只有三者全部归零后才能释放 worker；线程结束不等于 logcat 进程已退出。
        """
        try:
            thread_running = self.isRunning()
        except RuntimeError:
            # QThread 完成后 Qt 包装对象可能已延迟删除，但进程监督必须持续到被跟踪进程退出。
            thread_running = False
        return (
            thread_running
            or not self._finished_event.is_set()
            or self._process_key in self._process_runner.active_keys
        )

    def wait_for_stop(self, timeout_seconds: float) -> bool:
        """等待线程和进程均退出，但不超过调用方给定的预算。"""
        deadline = time.monotonic() + max(0.0, float(timeout_seconds))
        while True:
            if not self.is_active():
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            interval = min(remaining, 0.05)
            if self._finished_event.is_set():
                # 事件置位后 wait 会立刻返回，残留子进程仍需按原截止时间间隔复核。
                time.sleep(interval)
            else:
                self._finished_event.wait(interval)

    def acknowledge_batch(self) -> None:
        """GUI 消费或丢弃批次后归还配额；漏调会持续触发背压并丢弃后续日志。"""
        with self._batch_lock:
            full = self._inflight_batches >= self.MAX_INFLIGHT_BATCHES
            self._inflight_batches = max(0, self._inflight_batches - 1)
            if full:
                self._batch_lock.notify()

    def _package_snapshot(self) -> tuple[str, int, frozenset[int]]:
        with self._package_lock:
            return self.package, self._package_generation, self._filter_pids

    @property
    def filter_generation(self) -> int:
        """返回当前过滤代次，供 GUI 丢弃切换前已经排队的旧批次。"""

        with self._package_lock:
            return self._package_generation

    def _commit_filter_pids(
        self,
        package: str,
        generation: int,
        pids: frozenset[int],
    ) -> bool:
        with self._package_lock:
            if package != self.package or generation != self._package_generation:
                return False
            self._filter_pids = pids
            return True

    def _publish_filter_status(
        self,
        state: str,
        package: str,
        generation: int,
        pids: frozenset[int],
        message: str,
    ) -> None:
        key = (state, package, tuple(sorted(pids)))
        with self._package_lock:
            if package != self.package or generation != self._package_generation:
                return
            if self._last_filter_status == key:
                return
            self._last_filter_status = key
        self.status_changed.emit(message)

    def _refresh_filter_pids(self, package: str, generation: int) -> None:
        if not package:
            if self._commit_filter_pids(package, generation, frozenset()):
                self._publish_filter_status(
                    "unfiltered",
                    package,
                    generation,
                    frozenset(),
                    "正在采集，显示全部设备日志",
                )
            return
        try:
            def cancelled() -> bool:
                return self._stop_event.is_set() or generation != self.filter_generation

            result = CommandRunner.run(
                ["adb", "-s", self.device_ip, "shell", "pidof", package],
                timeout=query_timeout(self.device_ip, self.PID_PROBE_TIMEOUT_SECONDS),
                cancelled=cancelled,
            )
        except Exception:
            result = None
        if self._stop_event.is_set():
            return
        pids = (
            frozenset(
                pid
                for value in result.output.split()
                if value.isdecimal() and (pid := self._pid(value)) > 0
            )
            if result is not None and result.success
            else frozenset()
        )
        if not self._commit_filter_pids(package, generation, pids):
            return
        if result is None or not result.success:
            self._publish_filter_status(
                "probe_failed",
                package,
                generation,
                pids,
                "应用进程查询失败，正在重试；过滤期间不会显示其他应用日志",
            )
        elif pids:
            self._publish_filter_status(
                "active",
                package,
                generation,
                pids,
                f"正在采集 · 应用过滤生效（{len(pids)} 个进程）",
            )
        else:
            self._publish_filter_status(
                "waiting",
                package,
                generation,
                pids,
                "正在等待目标应用启动；过滤期间不会显示其他应用日志",
            )

    def _refresh_package_loop(self) -> None:
        """周期刷新包对应的全部 PID，并在包切换时立即重查。"""

        while not self._stop_event.is_set():
            self._package_changed_event.clear()
            package, generation, _pids = self._package_snapshot()
            if package or generation > 0:
                self._refresh_filter_pids(package, generation)
            self._package_changed_event.wait(self.PID_REFRESH_SECONDS)

    def _read_stdout(
        self,
        stdout,
        raw_lines: Queue[tuple[int, str]],
        reader_done: threading.Event,
    ) -> None:
        """独占阻塞 stdout 读取；协调线程通过超时队列保证尾批按时刷新。"""

        try:
            while not self._stop_event.is_set():
                line = stdout.readline()
                if not line:
                    break
                with self._package_lock:
                    generation = self._package_generation
                while not self._stop_event.is_set():
                    try:
                        raw_lines.put((generation, line), timeout=self.QUEUE_POLL_SECONDS)
                        break
                    except Full:
                        continue
        except Exception as exc:
            if not self._stop_event.is_set():
                self._reader_error = exc
        finally:
            reader_done.set()

    @staticmethod
    def _pid(decimal: str) -> int:
        """保留原有十进制语义。超过解释器转换上限时按无归属处理，继续采集后续行。"""
        try:
            return int(decimal)
        except ValueError:
            return 0

    def _filtered_line(
        self,
        text: str,
        queued_generation: int,
    ) -> tuple[str, str, int] | None:
        lines = self._filtered_batch([(queued_generation, text)]).lines
        return lines[0] if lines else None

    def _filtered_batch(self, queued: list[tuple[int, str]]) -> LogcatBatch:
        """只处理同一筛选代次，跨线程投递前与送达后仍须再次核对代次。"""
        headers = None
        backend = native_backend() if len(queued) >= 16 else None
        if backend is not None:
            # 临时拼接行首，避免在长期保留的 Unicode 日志上常驻 UTF-8 副本。
            # 长头、特殊空白和分隔符冲突由原正则复核，不改变进入页面的原始文本。
            try:
                headers = backend.threadtime_headers(
                    "\0".join(text[:64] for _, text in queued), len(queued),
                )
            except UnicodeEncodeError:
                headers = None
        package, generation, pids = self._package_snapshot()
        lines = []
        for index, (version, text) in enumerate(queued):
            if version != generation:
                continue
            header = headers[index] if headers is not None else None
            if header is not None:
                level, pid = header
                if not package or pid in pids:
                    lines.append((text, level, pid))
                continue
            match = THREADTIME_RE.match(text)
            if match:
                pid = self._pid(match["pid"])
                if not package or pid in pids:
                    lines.append((text, match["level"], pid))
            elif not package:
                # 无 PID 的文本只能出现在全设备视图，不推测其进程归属。
                fallback = FALLBACK_RE.search(text)
                lines.append((text, fallback[1] if fallback else "U", 0))
        return LogcatBatch(tuple(lines), generation=generation)

    def _filtered_batches(self, queued: list[tuple[int, str]]) -> Iterator[LogcatBatch]:
        """通常整组解析。带控制行的来源可以在下一段报错前先返回有效前缀。"""
        yield self._filtered_batch(queued)

    def _read_batch(self, raw_lines: Queue[tuple[int, str]], timeout: float, limit: int):
        """只为首行等待，随后只取已到达的数据。超长行独立处理，不能等待凑满一批。"""
        ready = []
        chars = 0
        for index in range(min(limit, self.PARSE_BATCH_SIZE)):
            try:
                version, line = raw_lines.get_nowait() if index else raw_lines.get(timeout=timeout)
            except Empty:
                break
            text = line.rstrip("\r\n")
            if text:
                ready.append((version, text))
                chars += len(text)
            if chars >= 256 * 1024 or self._stop_event.is_set():
                break
        return ready

    def _capture_command(self) -> list[str]:
        return ["adb", "-s", self.device_ip, "logcat", "-T", "1", "-v", "threadtime"]

    def run(self):
        termination = None
        batch: list[tuple[str, str, int]] = []
        senders: list[str] = []
        batch_started_at: float | None = None
        batch_generation: int | None = None

        def flush_batch():
            nonlocal batch_started_at, batch_generation
            if senders:
                self._emit_batch(batch, generation=batch_generation, ios_processes=tuple(senders))
            else:
                self._emit_batch(batch, generation=batch_generation)
            batch.clear()
            senders.clear()
            batch_started_at = batch_generation = None

        started_helpers: list[threading.Thread] = []
        raw_lines: Queue[tuple[int, str]] = Queue(maxsize=self.RAW_QUEUE_SIZE)
        reader_done = threading.Event()
        try:
            if self._stop_event.is_set():
                termination = LogcatTermination(LogcatTerminationKind.CANCELLED)
                return
            package, _generation, _pids = self._package_snapshot()
            if package:
                try:
                    normalized = self.normalize_filter(package)
                except ValueError:
                    termination = LogcatTermination(
                        LogcatTerminationKind.START_FAILED,
                        error_type="InvalidPackage",
                    )
                    self.status_changed.emit(self.INVALID_FILTER_MESSAGE)
                    return
                with self._package_lock:
                    if self.package == package:
                        self.package = normalized
            self.status_changed.emit("正在启动日志采集…")
            if self._stop_event.is_set():
                termination = LogcatTermination(LogcatTerminationKind.CANCELLED)
                return
            self._proc = self._process_runner.start(
                self._process_key,
                self._capture_command(),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                encoding="utf-8",
                errors="ignore",
                native_tool=True,
            )
            # 取消早于句柄登记时，由启动线程收口晚到进程；监督仍持有本 worker。
            if self._stop_event.is_set():
                termination = LogcatTermination(LogcatTerminationKind.CANCELLED)
                return
            proc = self._proc
            assert proc is not None  # start() 返回后进程句柄非空
            stdout = proc.stdout
            assert stdout is not None  # stdout=PIPE 时输出句柄非空

            package, generation, _pids = self._package_snapshot()
            if package and self.USES_PID_PROBE:
                # 在 reader 开始消费前先取得初始 PID，避免启动瞬间把目标日志当作未知进程丢弃。
                self._refresh_filter_pids(package, generation)
            self._reader_thread = threading.Thread(
                target=self._read_stdout,
                args=(stdout, raw_lines, reader_done),
                name=f"live-logcat-reader-{id(self)}",
            )
            self._reader_thread.start()
            started_helpers.append(self._reader_thread)
            if self.USES_PID_PROBE:
                self._pid_thread = threading.Thread(
                    target=self._refresh_package_loop,
                    name=f"live-logcat-pid-{id(self)}",
                )
                self._pid_thread.start()
                started_helpers.append(self._pid_thread)

            self._readers_ready = not self._stop_event.is_set()
            if self._readers_ready and self._capture_connected and not package:
                self.status_changed.emit("正在采集")
            connect_deadline = time.monotonic() + (self.CONNECT_TIMEOUT or 0)
            while not self._stop_event.is_set() and not self._capture_ended:
                now = time.monotonic()
                if not self._capture_connected and now >= connect_deadline:
                    raise TimeoutError
                if batch_started_at is not None and (
                    now - batch_started_at >= self.BATCH_INTERVAL_SECONDS
                ):
                    flush_batch()
                if reader_done.is_set() and raw_lines.empty():
                    if self._reader_error is not None:
                        raise self._reader_error
                    break
                timeout = self.QUEUE_POLL_SECONDS
                if batch_started_at is not None:
                    timeout = min(
                        timeout,
                        max(
                            0.0,
                            self.BATCH_INTERVAL_SECONDS - (now - batch_started_at),
                        ),
                    )
                queued = self._read_batch(raw_lines, timeout, self.BATCH_SIZE - len(batch))
                if not queued:
                    continue
                for accepted in self._filtered_batches(queued):
                    if not accepted.lines:
                        continue
                    if batch and batch_generation != accepted.generation:
                        batch.clear()
                        senders.clear()
                    if not batch:
                        batch_started_at = time.monotonic()
                        batch_generation = accepted.generation
                    batch.extend(accepted.lines)
                    senders.extend(accepted.ios_processes)
                    if len(batch) >= self.BATCH_SIZE:
                        flush_batch()
            if self._stop_event.is_set():
                termination = LogcatTermination(LogcatTerminationKind.CANCELLED)
            else:
                termination = LogcatTermination(
                    LogcatTerminationKind.UNEXPECTED_EXIT if self._capture_connected
                    else LogcatTerminationKind.START_FAILED,
                    exit_code=self._proc.poll(),
                )
        except Exception as exc:
            termination = LogcatTermination(
                (
                    LogcatTerminationKind.CANCELLED
                    if self._stop_event.is_set()
                    else (
                        LogcatTerminationKind.START_FAILED
                        if not self._readers_ready or not self._capture_connected
                        else LogcatTerminationKind.UNEXPECTED_EXIT
                    )
                ),
                error_type=type(exc).__name__,
            )
            if not self._stop_event.is_set():
                self.status_changed.emit("日志采集无法继续，请检查设备连接后重试")
        finally:
            try:
                if termination is None:
                    termination = LogcatTermination(
                        LogcatTerminationKind.CANCELLED
                        if self._stop_event.is_set()
                        else LogcatTerminationKind.UNEXPECTED_EXIT
                    )
                self._stop_event.set()
                self._package_changed_event.set()
                if batch:
                    flush_batch()
                self._emit_remaining_drop_count()
                try:
                    process_exited = self._proc is None or self._proc.poll() is not None
                except OSError:
                    process_exited = False
                if process_exited:
                    self._process_runner.stop(self._process_key, timeout=0)
                elif self._capture_ended or termination.kind is LogcatTerminationKind.START_FAILED:
                    # 部分 USB 工具握手失败后仍等待重连；关闭管道前先回收占住读取端的进程。
                    self._process_runner.stop(self._process_key, timeout=1)
                else:
                    self._process_runner.request_stop(self._process_key)
                if self._proc and self._proc.stdout:
                    try:
                        self._proc.stdout.close()
                    except Exception:
                        pass
                for helper in started_helpers:
                    helper.join()
                try:
                    if self._proc is not None and self._proc.poll() is not None:
                        self._process_runner.stop(self._process_key, timeout=0)
                except OSError:
                    pass
                self._proc = None
                self.terminated.emit(termination)
            finally:
                self._finished_event.set()

    def _emit_batch(
        self,
        lines: list[tuple[str, str, int]],
        *,
        generation: int | None = None,
        ios_processes: tuple[str, ...] = (),
    ) -> None:
        current_generation = self.filter_generation
        emission_generation = current_generation if generation is None else generation
        if emission_generation != current_generation:
            return
        with self._batch_lock:
            if (self._inflight_batches >= self.MAX_INFLIGHT_BATCHES
                    and not self._dropped_lines and not self.cancel_requested):
                # 仅首次满载时让出协调线程，给已排队的回执一次机会。超时后持续丢弃至恢复，
                # 自然结束时的尾批也有同样机会，外部停止则唤醒等待。
                grace = self.ACK_GRACE_SECONDS
                # 长行排版与关键词高亮可占用数十毫秒。只在首次满载时统计，不拖慢常规投递。
                if (grace < self.BATCH_INTERVAL_SECONDS
                        and sum(len(line[0]) for line in lines) >= 64 * 1024):
                    grace = self.BATCH_INTERVAL_SECONDS
                self._batch_lock.wait(grace)
                if emission_generation != self.filter_generation:
                    return
            if self._inflight_batches >= self.MAX_INFLIGHT_BATCHES:
                self._dropped_lines += len(lines)
                return
            dropped = self._dropped_lines
            self._dropped_lines = 0
            self._inflight_batches += 1
        first_record = None
        if self._readers_ready and self._confirmed_generation != emission_generation:
            # 仅在取得投递配额后确认。iOS 已在解析时剔除无来源的行，Android 兼容格式须从行首匹配。
            first_record = 0 if ios_processes else next((
                index for index, (text, _, _) in enumerate(lines)
                if THREADTIME_RE.match(text) or _BRIEF_HEADER.match(text)
            ), None)
            if first_record is not None:
                self._confirmed_generation = emission_generation
        message = LogcatBatch(
            tuple(lines), dropped, emission_generation, ios_processes, first_record,
        )
        self.lines_ready.emit(message)

    def _emit_remaining_drop_count(self) -> None:
        with self._batch_lock:
            dropped = self._dropped_lines
            self._dropped_lines = 0
        if dropped:
            self.dropped_ready.emit(dropped)

    @staticmethod
    def _parse_level(line: str) -> str:
        threadtime = THREADTIME_RE.search(line)
        if threadtime:
            return threadtime.group("level")
        fallback = FALLBACK_RE.search(line)
        return fallback.group(1) if fallback else "U"


class _InterruptiblePackageRunner:
    """为共享前台包检测器提供执行中可取消的只读命令边界。"""

    def __init__(self, worker: "CurrentPackageWorker"):
        self._worker = worker

    def run(self, command: list[str], timeout: float = 5) -> CommandResult:
        if self._worker.isInterruptionRequested():
            return CommandResult(False, error="cancelled", returncode=-1)
        return CommandRunner.run(
            command,
            timeout=min(timeout, query_timeout(
                self._worker.device_ip, self._worker.PROBE_COMMAND_TIMEOUT_SECONDS,
            )),
            cancelled=self._worker.isInterruptionRequested,
        )


class CurrentPackageWorker(QThread):
    # 直连就绪时保留紧预算；原生启动由查询策略补足，仍受共享探测总预算限制。
    PROBE_COMMAND_TIMEOUT_SECONDS = 5

    package_ready = Signal(str)
    status_changed = Signal(str)

    # 页面连接的回调句柄，由 LiveLogcatStream 写入，供断开时安全解绑。
    _dialog_package_handler: Callable[..., Any] | None
    _dialog_status_handler: Callable[..., Any] | None
    _dialog_apps_handler: Callable[..., Any] | None
    _dialog_finished_handler: Callable[..., Any] | None
    _supervisor_task_id: str | None
    _package_filter_revision: int

    def __init__(self, device_ip: str):
        super().__init__()
        self.device_ip = device_ip

    def run(self):
        if self.isInterruptionRequested():
            return
        try:
            result = detect_current_package(
                self.device_ip,
                runner=_InterruptiblePackageRunner(self),
                cancelled=self.isInterruptionRequested,
            )
            if self.isInterruptionRequested():
                return
            if result.get("success") and result.get("package_name"):
                self.package_ready.emit(str(result["package_name"]))
            else:
                self.status_changed.emit("未找到前台应用，请在设备上打开应用后重试")
        except Exception as e:
            if not self.isInterruptionRequested():
                self.status_changed.emit(f"查询前台应用失败：{e}")
