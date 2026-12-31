"""core 层统一执行契约与短命令执行入口（ADR-0005）。

短命令走 :class:`CommandRunner`（同步 subprocess.run → :class:`CommandResult`），
长进程走 :class:`~core.exec.ProcessRunner`。ADB 可执行路径解析、Windows 创建标志与
:class:`ExecHandle` 进程句柄协议均在此单一维护，core 不反向依赖 ``models``。
"""

from __future__ import annotations

import itertools
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from time import perf_counter
from typing import Any, Literal, Protocol, cast, runtime_checkable

from core.adb_reply import checked_reply, reply_protocol
from core.adb_runtime import (
    AdbRuntime,
    local_server_environment,
    native_capture,
    native_cleanup_count,
    wait_for_native_cleanup,
)
from core.adb_transport import (
    AdbClientTimeout,
    CommandCancelled,
    ExecutionResult,
    acquire_adb_client,
    adb_client_lock,
)
from core.native_process import (
    NativeCleanupTimeout,
    NativeCommandScope,
    NativeResultError,
    popen_native,
    run_native,
    stop_native_process,
)
from core.owned_process import OwnedWorkerProcess
from core.process_utils import kill_process_tree
from utils import adb_debug

CF = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
CREATE_NEW_CONSOLE = getattr(subprocess, "CREATE_NEW_CONSOLE", 0)

_adb_path: str | None = None
_adb_path_resolved = False
_adb_path_lock = threading.Lock()
_active_commands = 0
_active_lock = threading.Condition()
_adb_runtime: AdbRuntime | None = None

CommandOutcome = Literal["succeeded", "failed", "cancelled", "timed_out", "stale"]


def install_adb_runtime(runtime: AdbRuntime | None) -> None:
    """由应用组合根安装执行策略；模块导入和独立工具默认使用原生后端。"""
    global _adb_runtime
    _adb_runtime = runtime


def adb_runtime() -> AdbRuntime | None:
    """返回应用拥有的运行实例；调用方不能从此入口隐式创建或探测。"""
    return _adb_runtime


def _captured(proc: subprocess.CompletedProcess) -> ExecutionResult:
    """协议回执保留原始字节，普通命令继续接受文本模式的标准流。"""
    def channel(value: bytes | str | None) -> bytes:
        return value if isinstance(value, bytes) else (value or "").encode()

    return ExecutionResult(channel(proc.stdout), channel(proc.stderr), proc.returncode)


def _normalise_result(
    raw: ExecutionResult, timeout: float, protocol: str | None = None,
) -> CommandResult:
    unconfirmed_write = raw.diagnostics is not None and raw.diagnostics.unconfirmed_write
    if raw.kind == "timeout":
        return CommandResult(
            success=False, error=f"Timeout({timeout:g}s)", outcome="timed_out",
            result_unknown=unconfirmed_write,
        )
    if raw.kind == "cancelled":
        return CommandResult(success=False, error="Cancelled", outcome="cancelled")
    if raw.kind == "stale":
        return CommandResult(success=False, stale=True, outcome="stale")
    if protocol and raw.kind == "completed" and not raw.returncode:
        try:
            stdout, stderr = checked_reply(raw.stdout, raw.stderr, write=protocol == "write")
        except ValueError as exc:
            return CommandResult(False, error=str(exc), result_unknown=protocol == "write")
    else:
        def text(data: bytes) -> str:
            return data.decode("utf-8", errors="ignore").replace("\r\n", "\n").replace("\r", "\n")

        stdout, stderr = text(raw.stdout), text(raw.stderr)
    if raw.kind != "completed" or unconfirmed_write:
        return CommandResult(
            success=False, error=stderr.strip() or "ADB connection failed", outcome="failed",
            result_unknown=unconfirmed_write,
        )
    if raw.returncode:
        return CommandResult(
            success=False, error=(stderr or stdout).strip(), returncode=raw.returncode,
            outcome="failed",
        )
    return CommandResult(
        True, output=stdout.rstrip("\n") if protocol else stdout.strip(), outcome="succeeded",
        reply_stderr=stderr if protocol in (None, "write") else None,
    )


def resolve_adb_program() -> str | None:
    """缓存当前选择的绝对路径或缺失结果；缺失不转交系统 PATH 再选择。"""
    global _adb_path, _adb_path_resolved
    with _adb_path_lock:
        if not _adb_path_resolved and _adb_path is None:
            from utils.adb_resolver import resolve_adb_path

            selected = resolve_adb_path()
            _adb_path = os.path.abspath(selected) if selected else None
            _adb_path_resolved = True
        return _adb_path if _adb_path and os.path.isfile(_adb_path) else None


def require_adb_program() -> str:
    """执行准入要求已选客户端；缺失时给出可操作错误，由调用边界转换结果。"""
    path = resolve_adb_program()
    if not path:
        raise FileNotFoundError("ADB 客户端不可用，请在设置中重新选择或识别 ADB 客户端。")
    return path


def reset_adb_program_cache() -> None:
    """清除本模块缓存的 ADB 可执行路径，使下次调用重新解析。

    与 utils.adb_resolver.invalidate_adb_path_cache() 一起使用：只清解析器缓存
    时，短命令仍会复用这里缓存的旧路径。
    """

    global _adb_path, _adb_path_resolved
    with _adb_path_lock:
        _adb_path = None
        _adb_path_resolved = False


def _devices_after_server_protocol_fault(
    cmd: list[str], native: ExecutionResult, timeout: float,
) -> ExecutionResult | None:
    """adb.exe 版本检查失败时，改向已经在跑的 5037 服务读设备列表。

    服务被半关闭连接卡住时，新启动的客户端会报
    ``failed to check server version: protocol``。这时直连读列表仍然有效，
    不能把这次握手失败当成没有设备。
    """

    args = cmd[1:]
    if not args or args[0] != "devices" or not local_server_environment():
        return None
    if b"failed to check server version" not in native.stderr:
        return None
    from core.adb_transport import capture

    # 仅恢复默认本机服务的只读列表；等待、直连与重试共用原请求的剩余预算。
    deadline = time.monotonic() + max(0.0, timeout)
    time.sleep(min(0.8, max(0.0, deadline - time.monotonic())))
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return ExecutionResult(kind="timeout")
    listed = capture("devices", args[1:], serial=None, timeout=remaining)
    if listed.kind == "completed" and listed.returncode == 0:
        return listed
    if deadline <= time.monotonic():
        return ExecutionResult(kind="timeout")
    launched = _launch_command(cmd)
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return ExecutionResult(kind="timeout")
    retry = run_native(
        launched,
        isolate=_is_native_tool(cmd),
        capture_output=True,
        timeout=remaining,
        creationflags=CF,
    )
    if retry.returncode == 0:
        return _captured(retry)
    return None


def resolve_command(cmd: list[str]) -> list[str]:
    """返回解析后的命令副本：首位 ``"adb"`` token 替换为 ADB 可执行路径。"""

    resolved = list(cmd)
    if resolved and resolved[0] == "adb":
        resolved[0] = require_adb_program()
    elif (resolved and os.path.isabs(resolved[0])
            and os.path.basename(resolved[0]).lower() in {"adb", "adb.exe"}
            and not os.path.isfile(resolved[0])):
        raise FileNotFoundError("ADB 客户端不可用，请在设置中重新选择或识别 ADB 客户端。")
    return resolved


def _launch_command(cmd: list[str]) -> list[str]:
    """真正创建进程时再换掉 ``adb.exe`` 文件名，直连准入仍使用解析出的原路径。"""

    if cmd and os.path.basename(cmd[0]).lower() == "adb.exe":
        from utils.adb_resolver import client_executable

        return [client_executable(cmd[0]), *cmd[1:]]
    return cmd


def _is_native_tool(command: list[str]) -> bool:
    """仅隔离 ADB 和 scrcpy；已选择的改名 ADB 同样处理，本应用 worker 保持原环境。"""
    if not command:
        return False
    program = command[0]
    return _is_adb(program) or _program_name(program).lower() in {"scrcpy", "scrcpy.exe"}


@runtime_checkable
class ExecHandle(Protocol):
    """进程句柄协议：描述 ``subprocess.Popen`` 与测试替身共同满足的结构面。

    ``MobilePerfRunner``、``ScrcpyService``、``ADBInputSession`` 等适配器面向该
    协议做类型标注，不引入额外包装对象（``Popen`` 天然满足协议）。stdio 以
    ``Any`` 承载，保证管道 reader 与持久输入会话可直接访问流对象（ADR-0005）。
    """

    returncode: int | None
    stdin: Any
    stdout: Any
    stderr: Any

    def poll(self) -> int | None: ...
    def wait(self, timeout: float | None = None) -> int: ...
    def terminate(self) -> None: ...
    def kill(self) -> None: ...


@dataclass
class CommandResult:
    """统一的命令执行结果。

    ``stale`` 表示设备列表已过期，结果不含可发布的输出或故障信息；扫描保留当前状态，
    等待下一轮查询。写入后断流或清理失败时 result_unknown 提醒调用方不可直接重试。
    缺少阶段的旧超时结果保守判为未知，确认未发送的排队超时则显式标记为 False。
    """

    success: bool
    output: str = ""
    error: str = ""
    returncode: int = 0
    stale: bool = False
    outcome: CommandOutcome | None = None
    result_unknown: bool | None = field(default=None, kw_only=True)
    # None 表示调用者只提供了旧结果，空字符串表示已读取且为空。禁止将原文带入诊断。
    reply_stderr: str | None = field(default=None, repr=False, compare=False, kw_only=True)

    def __post_init__(self) -> None:
        """旧构造只在创建时归一状态，后续诊断文本修改不改变程序判断。"""
        self.outcome = command_outcome(self)
        if self.result_unknown is None:
            self.result_unknown = self.outcome == "timed_out"

    @property
    def cancelled(self) -> bool:
        """返回执行器确认的取消状态，不依赖显示文案。"""
        return self.outcome == "cancelled"

    @property
    def timed_out(self) -> bool:
        """返回执行预算耗尽状态，远端普通错误不自动视为超时。"""
        return self.outcome == "timed_out"

    @property
    def stdout(self) -> str:
        """为旧调用方保留 stdout 兼容属性。"""

        return self.output


def command_outcome(result: object) -> CommandOutcome:
    """读取明确状态；旧调用方和轻量适配结果仅在此兼容历史错误文本。"""
    outcome = getattr(result, "outcome", None)
    if isinstance(outcome, str) and outcome in (
        "succeeded", "failed", "cancelled", "timed_out", "stale",
    ):
        return cast(CommandOutcome, outcome)
    if getattr(result, "success", False) is True:
        return "succeeded"
    if getattr(result, "stale", False) is True:
        return "stale"
    error = str(getattr(result, "error", "") or "").strip()
    if getattr(result, "cancelled", False) is True or error == "Cancelled":
        return "cancelled"
    if (getattr(result, "timed_out", False) is True
            or error.lower().startswith("timeout(") or "timed out" in error.lower()):
        return "timed_out"
    return "failed"


class CommandRunner:
    """同步短命令的统一 subprocess.run 边界。"""

    @staticmethod
    def active_count() -> int:
        """返回仍在执行的命令及无显式 owner、尚未确认退出的客户端数量。"""

        with _active_lock:
            return _active_commands + native_cleanup_count()

    @staticmethod
    def wait_for_idle(timeout: float) -> bool:
        """后台等待命令交还资源并重试残留清理；共享总预算，失败仍保留监督义务。"""
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            with _active_lock:
                if not _active_lock.wait_for(
                    lambda: _active_commands == 0, max(0.0, deadline - time.monotonic()),
                ):
                    return False
            if not wait_for_native_cleanup(max(0.0, deadline - time.monotonic())):
                return False
            with _active_lock:
                if _active_commands == 0 and native_cleanup_count() == 0:
                    return True
            if time.monotonic() >= deadline:
                return False

    @staticmethod
    def run(
        cmd: list[str],
        timeout: float = 30,
        shell: bool = False,
        *,
        cancelled: Callable[[], bool] | None = None,
        cancel_before_start: Callable[[], bool] | None = None,
        native_only: bool = False,
        native_tool: bool = False,
        input_bytes: bytes | None = None,
        env: Mapping[str, str] | None = None,
        command_scope: NativeCommandScope | None = None,
    ) -> CommandResult:
        """执行短命令并归一结果；输入、环境或作用域要求可取消路径并拒绝 shell。

        带环境的 mDNS 白名单只读查询可直连，其余显式作用域仍走原生；native_tool
        仅声明原生工具隔离，未指定新选项时保持已有快速通道和调用契约。
        cancel_before_start 专供设备写命令：排队期间响应取消，发送后等待原始结果或预算耗尽。
        """

        started_at = _mark_started()
        result: CommandResult
        try:
            scoped_native = input_bytes is not None or env is not None or command_scope is not None
            if cancel_before_start is not None and (
                cancelled is not None or scoped_native or shell
            ):
                raise ValueError("写命令发送前取消不能与执行中取消、显式作用域或 shell 混用。")
            if shell and scoped_native:
                raise ValueError("input_bytes、env 和 command_scope 不支持 shell=True。")
            resolved_cmd = resolve_command(cmd)
            runtime = _adb_runtime
            raw = None
            check = cancel_before_start if cancel_before_start is not None else cancelled
            if check is not None and check():
                raw = ExecutionResult(kind="cancelled")
            elif (
                runtime is not None and not shell and not native_only
                and input_bytes is None and env is not None
                and resolved_cmd[1:] in (["mdns", "check"], ["mdns", "services"])
                and (command_scope is None or not command_scope.is_running())
            ):
                raw = runtime.try_run_mdns(
                    resolved_cmd, max(0.0, timeout - (perf_counter() - started_at)),
                    lambda: bool(cancelled and cancelled()) or bool(
                        command_scope is not None and command_scope._stop_requested()
                    ),
                    env=env,
                )
            elif runtime is not None and not shell and not native_only and not scoped_native:
                if cancel_before_start is not None:
                    raw = runtime.try_run(
                        resolved_cmd, max(0.0, timeout - (perf_counter() - started_at)),
                        cancel_before_start, cancel_until_sent=True,
                    )
                else:
                    raw = runtime.try_run(resolved_cmd, timeout, cancelled)
            remaining = timeout - (perf_counter() - started_at)
            if raw is None and remaining <= 0:
                raw = ExecutionResult(kind="timeout")
            if raw is None and not shell and (cancelled is not None or scoped_native):
                if scoped_native:
                    raw = native_capture(
                        resolved_cmd, remaining, cancelled or (lambda: False),
                        input_bytes=input_bytes, env=env, command_scope=command_scope,
                    )
                elif cancelled is not None:
                    raw = native_capture(resolved_cmd, remaining, cancelled)
            protocol = reply_protocol(cmd) if not shell and cmd and _is_adb(cmd[0]) else ""
            if raw is not None:
                result = _normalise_result(raw, timeout, protocol)
            else:
                deadline = time.monotonic() + remaining
                hold_adb_lock = _is_adb(resolved_cmd[0])
                if hold_adb_lock:
                    acquire_adb_client(deadline, cancel_before_start)
                try:
                    launched = _launch_command(resolved_cmd)
                    adb_debug.command(
                        launched, backend="native_client",
                        timeout=max(0, deadline - time.monotonic()),
                    )
                    # 源码控制台可能等待输出锁，实际启动前重新检查取消与剩余预算。
                    if cancel_before_start is not None and cancel_before_start():
                        raise CommandCancelled
                    run_timeout = deadline - time.monotonic()
                    if run_timeout <= 0:
                        raise AdbClientTimeout
                    decode = {} if protocol else {
                        "text": True, "encoding": "utf-8", "errors": "ignore",
                    }
                    proc = run_native(
                        launched,
                        isolate=native_tool or _is_native_tool(resolved_cmd),
                        capture_output=True,
                        shell=shell,
                        timeout=run_timeout,
                        creationflags=CF,
                        **decode,
                    )
                    if adb_debug.enabled():
                        adb_debug.command(
                            launched, backend="native_client", phase="finish",
                            status="completed",
                            returncode=proc.returncode,
                        )
                    native_result = _captured(proc)
                    recovered = _devices_after_server_protocol_fault(
                        resolved_cmd, native_result, max(0.0, deadline - time.monotonic()),
                    )
                    result = _normalise_result(recovered or native_result, timeout, protocol)
                finally:
                    if hold_adb_lock:
                        adb_client_lock.release()
        except CommandCancelled:
            result = CommandResult(success=False, error="Cancelled", outcome="cancelled")
        except (NativeCleanupTimeout, NativeResultError) as exc:
            result = CommandResult(
                success=False, error=str(exc), outcome="failed", result_unknown=True,
            )
        except (subprocess.TimeoutExpired, AdbClientTimeout) as exc:
            result = CommandResult(
                success=False, error=f"Timeout({timeout}s)", outcome="timed_out",
                result_unknown=isinstance(exc, subprocess.TimeoutExpired),
            )
        except Exception as exc:
            result = CommandResult(success=False, error=str(exc), outcome="failed")
        finally:
            _mark_finished()
        _log_if_slow(cmd, started_at, result, timeout)
        return result

    @staticmethod
    def run_to_file(
        cmd: list[str],
        output_path: str,
        timeout: float = 30,
        shell: bool = False,
        *,
        cancelled: Callable[[], bool] | None = None,
    ) -> CommandResult:
        """流式写出二进制并共享取消及总超时；临时文件与最终发布由调用方负责。"""

        started_at = _mark_started()
        deadline = time.monotonic() + timeout
        result: CommandResult
        try:
            resolved_cmd = resolve_command(cmd)
            if cancelled is not None and cancelled():
                result = CommandResult(success=False, error="Cancelled", outcome="cancelled")
            else:
                with open(output_path, "wb") as output_file:
                    raw = None
                    runtime = adb_runtime()
                    if runtime is not None and not shell:
                        raw = runtime.try_run(
                            resolved_cmd, max(0, deadline - time.monotonic()), cancelled,
                            stdout_sink=output_file,
                        )
                    if raw is None:
                        remaining = deadline - time.monotonic()
                        if cancelled is not None and cancelled():
                            raw = ExecutionResult(kind="cancelled")
                        elif remaining <= 0:
                            raw = ExecutionResult(kind="timeout")
                        elif cancelled is not None and not shell:
                            raw = native_capture(
                                resolved_cmd, remaining, cancelled, stdout_sink=output_file,
                            )
                        else:
                            hold_adb_lock = _is_adb(resolved_cmd[0])
                            if hold_adb_lock:
                                acquire_adb_client(deadline)
                            try:
                                launched = _launch_command(resolved_cmd)
                                remaining = deadline - time.monotonic()
                                if remaining <= 0:
                                    raise AdbClientTimeout
                                adb_debug.command(
                                    launched, backend="native_client", timeout=remaining,
                                )
                                proc = run_native(
                                    launched,
                                    isolate=_is_native_tool(resolved_cmd),
                                    stdout=output_file, stderr=subprocess.PIPE,
                                    shell=shell, timeout=remaining, creationflags=CF,
                                )
                                raw = ExecutionResult(
                                    stderr=proc.stderr or b"", returncode=proc.returncode,
                                )
                            finally:
                                if hold_adb_lock:
                                    adb_client_lock.release()
                result = _normalise_result(raw, timeout)
                if result.success:
                    result.output = output_path
        except (subprocess.TimeoutExpired, AdbClientTimeout):
            result = CommandResult(
                success=False, error=f"Timeout({timeout}s)", outcome="timed_out",
            )
        except Exception as exc:
            result = CommandResult(success=False, error=str(exc), outcome="failed")
        finally:
            _mark_finished()
        _log_if_slow(cmd, started_at, result, timeout)
        return result


def _mark_started() -> float:
    global _active_commands
    with _active_lock:
        _active_commands += 1
    return perf_counter()


def _mark_finished() -> None:
    global _active_commands
    with _active_lock:
        _active_commands = max(0, _active_commands - 1)
        _active_lock.notify_all()


def _log_if_slow(cmd: list[str], started_at: float, result: CommandResult, timeout: float) -> None:
    elapsed_ms = (perf_counter() - started_at) * 1000.0
    threshold = _slow_threshold_ms()
    if elapsed_ms < threshold:
        return
    try:
        from core.log_service import LogService

        output_len = len(result.output or "")
        error_len = len(result.error or "")
        LogService().log(
            "DEBUG",
            (
                f"[CMD] {_command_summary(cmd)} elapsed={elapsed_ms:.1f}ms "
                f"rc={result.returncode} timeout={timeout}s "
                f"out={output_len}B err={error_len}B"
            ),
        )
    except Exception:
        pass


def _slow_threshold_ms() -> float:
    try:
        from core.perf_trace import DEFAULT_SLOW_THRESHOLD_MS
        from core.settings_manager import AppSettings

        value = AppSettings.instance().get(
            "performance_log_threshold_ms", DEFAULT_SLOW_THRESHOLD_MS
        )
        return max(0.0, float(value))
    except Exception:
        return 300.0


def _command_summary(cmd: list[str]) -> str:
    if not cmd:
        return "empty"
    parts = [str(part) for part in cmd]
    if _is_adb(parts[0]):
        return _adb_summary(parts)
    return _program_name(parts[0])


def _is_adb(program: str) -> bool:
    """同一客户端在改名后仍适用回执校验、进程隔离和命令准入。"""
    if _program_name(program).lower() in {"adb", "adb.exe", "adblab-adb.exe"}:
        return True
    selected = _adb_path
    return selected is not None and os.path.normcase(os.path.abspath(program)) == (
        os.path.normcase(os.path.abspath(selected))
    )


def _program_name(program: str) -> str:
    return os.fspath(program).replace("\\", "/").rsplit("/", 1)[-1]


def _adb_summary(parts: list[str]) -> str:
    if len(parts) == 1:
        return "adb"
    return f"adb {adb_debug.command_summary(parts[1:])}"


class ProcessRunner:
    """统一管理后台子进程，支持按 key 启动/停止/轮询。

    用法:
        self._procs = ProcessRunner()
        proc = self._procs.start("logcat_192.168.1.1", ["adb", "logcat"], stdout=fh)
        ...
        self._procs.stop("logcat_192.168.1.1")
    """

    _global_procs: dict[tuple[int, str], subprocess.Popen] = {}
    _global_lock = threading.Lock()
    _instance_ids = itertools.count()

    def __init__(self):
        self._instance_id = next(ProcessRunner._instance_ids)
        self._procs: dict[str, subprocess.Popen] = {}
        self._lock = threading.Lock()

    def start(
        self,
        key: str,
        cmd: list[str],
        stdout=None,
        stderr=None,
        *,
        stdin=None,
        cwd: str | None = None,
        text: bool = False,
        encoding: str | None = None,
        errors: str | None = None,
        bufsize: int = -1,
        creationflags: int | None = None,
        env: dict[str, str] | None = None,
        native_tool: bool = False,
        owned_clients_dir: str | None = None,
    ) -> subprocess.Popen:
        """启动子进程；旧进程未退出或同 key 并发启动冲突时抛出 RuntimeError。

        并发失败方只清理自身进程；未能退出的进程保留内部 key，供后续统一清理。
        native_tool 为改名后的原生工具显式请求隔离，默认沿用既有工具识别。
        owned_clients_dir 仅供业务 worker 显式登记客户端；确认整个集合退出才释放。
        """

        resolved_cmd = resolve_command(cmd)
        if owned_clients_dir is not None:
            from core.owned_process import SCOPE_ENV
            env = dict(os.environ if env is None else env)
            env[SCOPE_ENV] = owned_clients_dir
        self.stop(key)
        with self._lock:
            if key in self._procs:
                raise RuntimeError("Cannot start process while previous process is still running")

        proc = self.spawn(
            resolved_cmd,
            stdout=subprocess.DEVNULL if stdout is None else stdout,
            stderr=subprocess.DEVNULL if stderr is None else stderr,
            stdin=stdin,
            cwd=cwd,
            text=text,
            encoding=encoding,
            errors=errors,
            bufsize=bufsize,
            creationflags=creationflags,
            env=env,
            native_tool=native_tool,
        )
        if owned_clients_dir is not None:
            proc = cast(subprocess.Popen, OwnedWorkerProcess(proc, owned_clients_dir))

        # spawn 在锁外进行，此处用一次原子 compare-and-swap 决定唯一获胜者：
        # 只有 key 仍为空的一方完成注册并返回新进程；失败方不能把另一调用
        # 的进程句柄伪装成本次成功结果，也不能覆盖获胜者的跟踪记录。
        with self._lock:
            incumbent = self._procs.get(key)
            if incumbent is None:
                self._procs[key] = proc
                winner = True
            else:
                winner = False
        if winner:
            self._register_global(key, proc)
            return proc
        with self._lock:
            residual_key = f"__process_runner_residual_{id(proc)}"
            while residual_key in self._procs:
                residual_key += "_"
            self._procs[residual_key] = proc
        self._register_global(residual_key, proc)
        self.stop(residual_key)
        raise RuntimeError("Process start rejected: a concurrent start already claimed this key")

    def spawn(
        self,
        cmd: list[str],
        stdout=None,
        stderr=None,
        *,
        stdin=None,
        cwd: str | None = None,
        text: bool = False,
        encoding: str | None = None,
        errors: str | None = None,
        bufsize: int = -1,
        creationflags: int | None = None,
        env: dict[str, str] | None = None,
        native_tool: bool = False,
    ) -> subprocess.Popen:
        """启动不纳入活动表的子进程；调用方管理生命周期，native_tool 显式请求隔离。"""

        popen_kwargs = {
            "creationflags": CF if creationflags is None else creationflags,
            "cwd": cwd,
            "text": text,
            "bufsize": bufsize,
        }
        if stdin is not None:
            popen_kwargs["stdin"] = stdin
        if stdout is not None:
            popen_kwargs["stdout"] = stdout
        if stderr is not None:
            popen_kwargs["stderr"] = stderr
        if encoding is not None:
            popen_kwargs["encoding"] = encoding
        if errors is not None:
            popen_kwargs["errors"] = errors
        if env is not None:
            popen_kwargs["env"] = env
        resolved_cmd = resolve_command(cmd)
        launched = _launch_command(resolved_cmd)
        adb_debug.command(launched, backend="native_client")
        return popen_native(
            launched, isolate=native_tool or _is_native_tool(resolved_cmd), **popen_kwargs,
        )

    def stop(self, key: str, timeout: float = 5.0) -> int | None:
        """停止并等待指定 key 的子进程；返回 exit code，None 表示未登记或退出未确认。

        超时或资源未释放时保留跟踪记录，调用方须用活动列表和 release_finished 区分，
        不能把 None 当作已停止。
        """

        with self._lock:
            proc = self._procs.get(key)
        code = self._stop_proc(proc, timeout=timeout)
        if proc is None:
            return code
        try:
            stopped = self._resources_released(proc) or code is not None
        except Exception:
            stopped = code is not None
        if stopped:
            with self._lock:
                if self._procs.get(key) is proc:
                    self._procs.pop(key, None)
            self._unregister_global(key, proc)
        return code

    def release_finished(self, key: str, process: ExecHandle) -> bool:
        """只解除已退出的指定实例；旧回调不能移除复用 key 的新进程。

        此入口不等待进程、不关闭流；读取端由相应 reader 在退出时关闭。
        """
        if not self._resources_released(process):
            return False
        with self._lock:
            if self._procs.get(key) is not process:
                return False
            self._procs.pop(key)
        self._unregister_global(key, process)
        return True

    def request_stop(self, key: str) -> bool:
        """请求进程正常终止，但不等待退出，也不提前移除跟踪记录。"""

        with self._lock:
            proc = self._procs.get(key)
        if proc is None:
            return False
        try:
            if proc.poll() is not None:
                return False
            proc.terminate()
            return True
        except OSError:
            return False

    def force_stop(self, key: str, timeout: float = 2.0) -> bool:
        """在调用方给定的总时限内强制停止一个被跟踪进程。"""

        with self._lock:
            proc = self._procs.get(key)
        if proc is None:
            return False
        try:
            if self._resources_released(proc):
                # 确认退出时同键可能已重启，不能按键重新查找并停止新进程。
                self.release_finished(key, proc)
                return False
        except OSError:
            return False

        deadline = time.monotonic() + max(0.0, float(timeout))
        native_stopped = stop_native_process(proc, timeout=max(0.0, deadline - time.monotonic()))
        if native_stopped is not None:
            # 隔离入口已用本次预算完成合作和强制清理，不能再开启 kill 的独立预算。
            attempted = native_stopped
        else:
            attempted = self._kill_process_tree_bounded(proc, deadline)
            if not attempted:
                try:
                    proc.kill()
                    attempted = True
                except OSError:
                    pass
        remaining = max(0.0, deadline - time.monotonic())
        if remaining:
            try:
                proc.wait(timeout=remaining)
            except (OSError, subprocess.TimeoutExpired):
                pass
        try:
            stopped = self._resources_released(proc)
        except OSError:
            stopped = False
        if stopped:
            with self._lock:
                if self._procs.get(key) is proc:
                    self._procs.pop(key, None)
            self._unregister_global(key, proc)
        return attempted

    @staticmethod
    def _resources_released(proc: ExecHandle) -> bool:
        """显式 worker 集合还包含远端义务，不能只凭父进程业务终态释放。"""
        if isinstance(proc, OwnedWorkerProcess):
            return proc.resources_released()
        return proc.poll() is not None

    @staticmethod
    def _kill_process_tree_bounded(proc: subprocess.Popen, deadline: float) -> bool:
        """在共享绝对截止时间内通过 psutil 终止进程树（ADR-0005 Step C）。"""

        native_stopped = stop_native_process(proc, timeout=max(0.0, deadline - time.monotonic()))
        if native_stopped is not None:
            return native_stopped
        pid = getattr(proc, "pid", None)
        if not pid:
            return False
        remaining = max(0.0, deadline - time.monotonic())
        if remaining <= 0:
            return False
        try:
            confirmed, _detail = kill_process_tree(int(pid), force=True, timeout=remaining)
            return confirmed
        except Exception:
            return False

    @staticmethod
    def _stop_proc(proc: subprocess.Popen | None, timeout: float = 5.0) -> int | None:
        """先请求正常退出，超时后终止进程树；timeout 为整段流程的总时限。"""

        if proc is None:
            return None
        deadline = time.monotonic() + max(0.0, float(timeout))
        native_stopped = stop_native_process(proc, timeout=max(0.0, deadline - time.monotonic()))
        if native_stopped is not None:
            return proc.returncode if native_stopped else None
        try:
            if proc.poll() is not None:
                return proc.returncode
            proc.terminate()
        except OSError:
            return getattr(proc, "returncode", None)
        try:
            remaining = max(0.0, deadline - time.monotonic())
            proc.wait(timeout=remaining)
            return proc.returncode
        except subprocess.TimeoutExpired:
            if not ProcessRunner._kill_process_tree_bounded(proc, deadline):
                try:
                    proc.kill()
                except OSError:
                    return getattr(proc, "returncode", None)
            remaining = max(0.0, deadline - time.monotonic())
            try:
                proc.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                except OSError:
                    pass
                return getattr(proc, "returncode", None)
            return proc.returncode
        except OSError:
            return getattr(proc, "returncode", None)

    def poll(self, key: str) -> int | None:
        """检查指定 key 的进程是否仍在运行。"""

        with self._lock:
            proc = self._procs.get(key)
        if proc is None:
            return None
        return proc.poll()

    @property
    def active_keys(self) -> list[str]:
        """返回仍存活的跟踪 key，包含仅供清理使用的内部残留项。"""

        with self._lock:
            keys = []
            for k, p in self._procs.items():
                try:
                    if not self._resources_released(p):
                        keys.append(k)
                except OSError:
                    # 句柄失效视为存活，与 tracked_active_count 的容错保持一致。
                    keys.append(k)
            return keys

    def stop_all(self):
        """停止当前实例跟踪的所有进程。"""

        with self._lock:
            keys = list(self._procs.keys())
        for key in keys:
            self.stop(key)

    @classmethod
    def stop_all_tracked(cls):
        """兜底停止所有由 ``start`` 管理的进程；``spawn`` 创建的进程不纳入。"""

        with cls._global_lock:
            items = list(cls._global_procs.items())
        for proc_key, proc in items:
            try:
                code = cls._stop_proc(proc)
            except Exception:
                code = None
            try:
                stopped = cls._resources_released(proc) or code is not None
            except Exception:
                stopped = code is not None
            if stopped:
                with cls._global_lock:
                    if cls._global_procs.get(proc_key) is proc:
                        cls._global_procs.pop(proc_key, None)

    @classmethod
    def tracked_active_count(cls) -> int:
        """返回全局跟踪表中仍存活的进程数量，并清理已退出记录。"""

        with cls._global_lock:
            items = list(cls._global_procs.items())
        active = 0
        stopped_items = []
        for proc_key, proc in items:
            try:
                if not cls._resources_released(proc):
                    active += 1
                else:
                    stopped_items.append((proc_key, proc))
            except OSError:
                active += 1
        if stopped_items:
            with cls._global_lock:
                for proc_key, proc in stopped_items:
                    if cls._global_procs.get(proc_key) is proc:
                        cls._global_procs.pop(proc_key, None)
        return active

    @classmethod
    def force_all_tracked(cls, timeout: float) -> bool:
        """在共享截止时间内强制停止所有全局跟踪进程。"""

        deadline = time.monotonic() + max(0.0, float(timeout))
        with cls._global_lock:
            items = list(cls._global_procs.items())
        attempted = False
        for proc_key, proc in items:
            try:
                if cls._resources_released(proc):
                    stopped = True
                else:
                    native_stopped = stop_native_process(
                        proc, timeout=max(0.0, deadline - time.monotonic()),
                    )
                    if native_stopped is None:
                        tree_killed = cls._kill_process_tree_bounded(proc, deadline)
                        if not tree_killed:
                            proc.kill()
                    # 隔离入口未确认时继续保留跟踪，后续成员只能使用共享截止时间的余量。
                    attempted = True
                    remaining = max(0.0, deadline - time.monotonic())
                    if remaining:
                        try:
                            proc.wait(timeout=remaining)
                        except (OSError, subprocess.TimeoutExpired):
                            pass
                    stopped = cls._resources_released(proc)
            except OSError:
                stopped = False
            if stopped:
                with cls._global_lock:
                    if cls._global_procs.get(proc_key) is proc:
                        cls._global_procs.pop(proc_key, None)
        return attempted

    def _register_global(self, key: str, proc: subprocess.Popen | None):
        """仅登记仍归本实例当前 key 所有的句柄，防止旧启动覆盖新一代跟踪。"""

        if proc is None:
            return
        with self._lock:
            if self._procs.get(key) is not proc:
                return
            with self._global_lock:
                self._global_procs[(self._instance_id, key)] = proc

    def _unregister_global(self, key: str, proc: ExecHandle | None):
        if proc is None:
            return
        with self._global_lock:
            stored = self._global_procs.get((self._instance_id, key))
            if stored is proc:
                self._global_procs.pop((self._instance_id, key), None)


__all__ = [
    "CF",
    "CREATE_NEW_CONSOLE",
    "CommandResult",
    "CommandRunner",
    "ExecHandle",
    "ProcessRunner",
    "reset_adb_program_cache",
    "resolve_adb_program",
    "require_adb_program",
    "resolve_command",
]
