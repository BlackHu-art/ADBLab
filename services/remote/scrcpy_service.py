"""提供 ADBLab Remote 页签使用的无界面 scrcpy 服务。"""

import errno
import io
import os
import platform
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path

from core.adb_dimensions import parse_wm_size
from core.adb_query import query_timeout
from core.exec import CommandRunner, ExecHandle, ProcessRunner, adb_runtime
from core.native_process import NativeCommandScope
from core.scrcpy_session import cleanup_session_tunnels, has_active_helpers
from utils.gui_platform import scrcpy_environment
from utils.runtime_tools import bundled_tool_path
from utils.scrcpy_bridge import resolve_scrcpy_bridge
from utils.tool_manifest import get_tool_bundle, macos_tool_candidates
from utils.user_data import user_data_root

from .audio_encoder import select_audio_encoder
from .encoder_probe import ENCODER_SCOPE_ENV, ScrcpyEncoderScope
from .scrcpy_args import build_scrcpy_args
from .types import PreflightResult, ScrcpyConfig, ScrcpyLaunchPlan, ScrcpyToolError
from .video_encoder import VideoEncoder, select_video_encoder

_port_lock = threading.Lock()
_reserved_ports: set[int] = set()
# 等待 helper 释放租约的上限：helper 正常在父进程消失后约 1 秒退出，慢链路下上传
# 仍可能更久；超预算按清理失败登记，端口与会话目录留给既有重试入口处理。
_HELPER_EXIT_BUDGET = 30.0


class ScrcpyClientError(FileNotFoundError):
    """客户端不可用时禁止改选系统 PATH 上的其它工具。"""

    code = "adb_unavailable"

    def __init__(self, message="ADB 客户端不可用，请在设置中重新选择客户端后启动投屏。"):
        super().__init__(message)


def _reserve_port() -> int:
    """跨服务实例保留独立端口，避免 Windows scrcpy 的 SO_REUSEADDR 混接设备。"""
    with _port_lock:
        for _attempt in range(64):
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                exclusive_option = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
                if exclusive_option is not None:
                    probe.setsockopt(socket.SOL_SOCKET, exclusive_option, 1)
                probe.bind(("127.0.0.1", 0))
                port = probe.getsockname()[1]
                if port not in _reserved_ports:
                    _reserved_ports.add(port)
                    return port
    raise OSError("No free port is available for this mirror session.")


class _PtyStdout(io.RawIOBase):
    """独占 PTY master；只将 slave 全部关闭时的 EIO 规范为输出结束。"""

    def __init__(self, descriptor: int) -> None:
        super().__init__()
        self._descriptor = descriptor

    def readable(self) -> bool:
        return True

    def fileno(self) -> int:
        if self.closed:
            raise ValueError("I/O operation on closed PTY")
        return self._descriptor

    def readinto(self, buffer) -> int:
        try:
            data = os.read(self.fileno(), len(buffer))
        except OSError as exc:
            if exc.errno == errno.EIO:
                return 0
            raise
        buffer[:len(data)] = data
        return len(data)

    def close(self) -> None:
        """reader 退出后回收本端；重复关闭不影响后来复用相同 fd 的资源。"""
        if not self.closed:
            try:
                os.close(self._descriptor)
            finally:
                super().close()


def _open_posix_stdout() -> tuple[io.TextIOWrapper, int]:
    """spawn 前建好输出 reader；子进程看到 terminal 后会逐行交付 C stdio。"""
    if os.name != "posix":
        raise OSError(errno.ENOSYS, "当前平台不支持 POSIX 伪终端")
    import pty

    master, slave = pty.openpty()
    raw = _PtyStdout(master)
    try:
        reader = io.TextIOWrapper(io.BufferedReader(raw), encoding="utf-8", errors="ignore")
    except Exception:
        raw.close()
        os.close(slave)
        raise
    return reader, slave


@dataclass
class _BridgeSession:
    """保留本次子进程环境及清理线程，直到系统确认线程已经结束。"""

    environment: dict[str, str]
    folder: Path | None
    port: int | None = None
    process: ExecHandle | None = None
    thread: threading.Thread | None = None
    cleanup_failed: bool = False
    starting: bool = True
    output_unclaimed: bool = False


class ScrcpyService:
    """在不依赖 Qt 控件的前提下准备并管理 scrcpy 进程。"""

    FPS_PATTERN = re.compile(r"\[(\d+\.?\d*)\s*fps\]")

    def __init__(
        self,
        process_runner: ProcessRunner | None = None,
        command_runner: type[CommandRunner] = CommandRunner,
    ):
        self.process_runner = process_runner or ProcessRunner()
        self.command_runner = command_runner
        self._version_cache: dict[str, str] = {}
        self._bridge_sessions: dict[str, _BridgeSession] = {}
        self._bridge_lock = threading.Lock()
        self._encoder_scopes: set[NativeCommandScope] = set()
        self._encoder_devices: dict[NativeCommandScope, str] = {}
        self._encoder_inflight: set[NativeCommandScope] = set()
        self._encoder_lock = threading.Lock()
        self._encoder_stopped = False

    def run_command(
        self, cmd: list[str], timeout: float = 5, *, deadline: float | None = None,
        cancelled: Callable[[], bool] | None = None,
        env: Mapping[str, str] | None = None,
        command_scope: NativeCommandScope | None = None,
    ):
        """预检共用启动预算；ADB/scrcpy 即使改名也须隔离，取消后停止后续查询。"""
        self._check_budget(deadline, cancelled)
        if deadline is not None:
            timeout = min(timeout, max(0, deadline - time.monotonic()))
        if env is not None:
            result = self.command_runner.run(
                cmd, timeout=timeout, native_tool=True, cancelled=cancelled, env=env,
                command_scope=command_scope,
            )
        elif cancelled is None:
            result = self.command_runner.run(cmd, timeout=timeout, native_tool=True)
        else:
            result = self.command_runner.run(
                cmd, timeout=timeout, cancelled=cancelled, native_tool=True,
            )
        self._check_budget(deadline, cancelled)
        return result

    @staticmethod
    def _check_budget(deadline: float | None, cancelled: Callable[[], bool] | None) -> None:
        """取消优先于超时，失败不能退化成继续启动的预检警告。"""
        if cancelled is not None and cancelled():
            raise InterruptedError("scrcpy launch cancelled")
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError("scrcpy launch preflight timed out")

    def resolve_executable(self) -> str:
        """显式路径即使无效也原样交给现有失败边界，禁止静默改用另一份工具。"""
        override = os.environ.get("SCRCPY_PATH", "").strip()
        if override:
            return os.path.abspath(os.path.expanduser(override))
        platform_key = {"Windows": "win32", "Linux": "linux", "Darwin": "darwin"}.get(
            platform.system(), "unsupported",
        )
        bundle = get_tool_bundle(platform_key)
        if bundle is not None:
            executable = bundled_tool_path(bundle.directory, bundle.scrcpy)
            if platform_key == "win32" or os.path.isfile(executable):
                return executable
        found = shutil.which("scrcpy")
        if found:
            return found
        if platform_key == "darwin":
            for _source, executable in macos_tool_candidates("scrcpy"):
                if os.path.isfile(executable) and os.access(executable, os.X_OK):
                    return executable
        return "scrcpy"

    def version(
        self, exe: str, *, deadline: float | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> str:
        """返回并缓存该可执行文件的 scrcpy 版本（进程内）。

        取消/超时不写缓存；探测失败或版本格式不匹配统一抛 ScrcpyToolError，调用方不得
        静默改用另一份工具。
        """
        cached = self._version_cache.get(exe)
        if cached:
            return cached
        try:
            result = self.run_command(
                [exe, "--version"], timeout=3, deadline=deadline, cancelled=cancelled,
            )
            match = re.search(r"\bscrcpy\s+(\d+\.\d+(?:\.\d+)?)", result.output)
            if not result.success or match is None:
                raise ScrcpyToolError()
            version = match.group(1)
        except (InterruptedError, TimeoutError):
            raise
        except (OSError, ScrcpyToolError) as error:
            raise ScrcpyToolError() from error
        self._version_cache[exe] = version
        return version

    def device_info(
        self, adb: str, device: str, *, deadline: float | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> str:
        """尽力查询设备自然分辨率供尺寸提示；失败或格式未知返回空串。

        取消与超时仍向上传播；空串只表示无法确认尺寸，不能当作设备已连接。
        """
        try:
            result = self.run_command(
                [adb, "-s", device, "shell", "wm size"],
                timeout=query_timeout(device, 5, adb_path=adb),
                deadline=deadline, cancelled=cancelled,
            )
            dimensions = parse_wm_size(result.output or "") if result.success else None
            if dimensions:
                return "x".join(dimensions)
        except (InterruptedError, TimeoutError):
            raise
        except Exception:
            pass
        return ""

    def preflight_check(
        self, adb: str, device: str, *, deadline: float | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> PreflightResult:
        """只查询必要的设备响应，不让附加测速阻塞启动路径。"""
        messages: list[tuple[str, str]] = []
        try:
            result = self.run_command(
                [adb, "-s", device, "shell", "echo ok"],
                timeout=query_timeout(device, 5, adb_path=adb),
                deadline=deadline, cancelled=cancelled,
            )
            if not result.success or (result.output or "").strip() != "ok":
                messages.append(("WARNING", f"Device {device} not responding"))
                return PreflightResult(False, messages)

            return PreflightResult(True, messages)
        except (InterruptedError, TimeoutError):
            raise
        except Exception as exc:
            messages.append(("WARNING", f"Pre-flight failed: {exc}"))
            return PreflightResult(False, messages)

    def detect_encoder(
        self, adb: str, device: str, *, deadline: float | None = None,
        cancelled: Callable[[], bool] | None = None,
    ) -> str | None:
        try:
            result = self.run_command(
                [adb, "-s", device, "shell", "dumpsys media.codec"], timeout=8,
                deadline=deadline, cancelled=cancelled,
            )
            for line in (result.output or "").splitlines():
                lowered = line.lower()
                if "h264" in lowered and "encoder" in lowered:
                    name = line.strip().split()[0]
                    if "OMX" in name or name.startswith("c2."):
                        return name
        except (InterruptedError, TimeoutError):
            raise
        except Exception:
            pass
        return None

    def detect_video_encoder(
        self, config: ScrcpyConfig, *, deadline: float,
        cancelled: Callable[[], bool] | None = None,
    ) -> VideoEncoder | None:
        """保留视频查询接口，复用同一受控查询与取消、清理边界。"""
        listing = self._encoder_listing(config, deadline=deadline, cancelled=cancelled)
        return select_video_encoder(listing or "")

    def _encoder_listing(
        self, config: ScrcpyConfig, *, deadline: float,
        cancelled: Callable[[], bool] | None = None,
    ) -> str | None:
        """后台一次列举视频与音频编码器，共享启动预算并使用选定的原客户端。

        查询只改变本次子进程环境；失败不接受部分列表，取消或到期直接终止。
        """
        environment = dict(os.environ)
        environment["ADB"] = config.adb
        scope = ScrcpyEncoderScope(config.exe, config.adb)
        environment[ENCODER_SCOPE_ENV] = scope.token
        with self._encoder_lock:
            if self._encoder_stopped:
                raise InterruptedError("scrcpy encoder probes stopped")
            self._encoder_scopes.add(scope)
            self._encoder_devices[scope] = config.device
            self._encoder_inflight.add(scope)

        def query_cancelled() -> bool:
            return scope._stop_requested() or bool(cancelled and cancelled())

        try:
            result = self.run_command(
                [config.exe, "-s", config.device, "--list-encoders"], timeout=8,
                deadline=deadline, cancelled=query_cancelled, env=environment,
                command_scope=scope,
            )
        except (InterruptedError, TimeoutError):
            raise
        except OSError:
            if scope.is_running():
                raise
            return None
        finally:
            # 进程核对可能进入原生客户端，不得持有展示快照和关闭准入共用的登记锁。
            running = scope.is_running()
            with self._encoder_lock:
                self._encoder_inflight.discard(scope)
                if not running:
                    self._encoder_scopes.discard(scope)
                    self._encoder_devices.pop(scope, None)
            if running:
                raise OSError("编码器查询尚未完成清理，不能启动投屏。")
        return (result.output or "") if result.success else None

    def encoder_probes_owned(self) -> bool:
        """只读内存登记；后台尚未确认退出的编码器客户端仍归投屏所有。"""
        with self._encoder_lock:
            return bool(self._encoder_scopes)

    def encoder_probe_devices_owned(self) -> frozenset[str]:
        """只读原查询登记的设备归属；不核对进程或把新查询计入已停止设备。"""
        with self._encoder_lock:
            return frozenset(self._encoder_devices.values())

    def encoder_probes_running(self) -> bool:
        """核对已交还的原生资源；查询执行方尚未建好句柄时也不能提前解除登记。"""
        with self._encoder_lock:
            returned = self._encoder_scopes - self._encoder_inflight
        released = [scope for scope in returned if not scope.is_running()]
        with self._encoder_lock:
            self._encoder_scopes.difference_update(released)
            for scope in released:
                self._encoder_devices.pop(scope, None)
            return bool(self._encoder_scopes)

    def request_stop_encoder_probes(self) -> None:
        """关闭查询准入并通知全部作用域；不在 GUI 线程等待进程。"""
        with self._encoder_lock:
            self._encoder_stopped = True
            scopes = tuple(self._encoder_scopes)
        for scope in scopes:
            scope.request_stop()

    def wait_encoder_probes(self, timeout: float) -> bool:
        """后台重试残留清理，全部查询共用关闭预算。"""
        deadline = time.monotonic() + max(0.0, timeout)
        with self._encoder_lock:
            scopes = tuple(self._encoder_scopes)
        stopped = True
        for scope in scopes:
            if not scope.wait(max(0.0, deadline - time.monotonic())):
                stopped = False
        return not self.encoder_probes_running() and stopped

    @staticmethod
    def require_client(path: str | None) -> str:
        """冻结用户选定的精确客户端；scrcpy 上传文件时必须保留该进程身份。"""
        if not path or not os.path.isabs(path) or not os.path.isfile(path):
            raise ScrcpyClientError()
        # 相同可执行字节改名后也可能受不同的文件访问规则约束，导致 server 上传成功
        # 但内容已改变。查询加速由 CommandRunner 管理，不传播到 scrcpy 的文件传输。
        return path

    def _launch_tools(
        self, config: ScrcpyConfig, deadline: float, cancelled: Callable[[], bool] | None,
    ) -> tuple[str, str, str]:
        path = config.client.resolve() if config.client is not None else config.adb
        self._check_budget(deadline, cancelled)
        adb = self.require_client(path)
        self._check_budget(deadline, cancelled)
        exe = config.exe
        if not exe:
            exe = self.resolve_executable()
            self._check_budget(deadline, cancelled)
            available = os.path.isfile(exe)
            self._check_budget(deadline, cancelled)
            if os.environ.get("SCRCPY_PATH", "").strip() and (
                not available or (os.name != "nt" and not os.access(exe, os.X_OK))
            ):
                raise ScrcpyToolError(
                    "SCRCPY_PATH 指定的文件不存在或不可执行，请修正或清除该环境变量后重试。",
                )
            if not available:
                raise ScrcpyToolError("未找到 scrcpy，请准备当前平台工具包或安装系统 scrcpy。")
        return adb, exe, self.version(exe, deadline=deadline, cancelled=cancelled)

    def build_launch_plan(
        self, config: ScrcpyConfig, *, timeout: float = 20,
        cancelled: Callable[[], bool] | None = None,
    ) -> ScrcpyLaunchPlan:
        """在单次预算内完成预检；取消和预算耗尽直接终止，不发布启动计划。"""
        deadline = time.monotonic() + max(0, timeout)
        self._check_budget(deadline, cancelled)
        if config.batch is None:
            adb, exe, version = self._launch_tools(config, deadline, cancelled)
        else:
            def check() -> None:
                self._check_budget(deadline, cancelled)

            adb, exe, version = config.batch.tools(
                lambda: self._launch_tools(config, deadline, cancelled), check,
            )
            config = config.batch.prepare_recording(config, check)
        self._check_budget(deadline, cancelled)
        config = replace(config, adb=adb, exe=exe)
        messages: list[tuple[str, str]] = []
        messages.append(("INFO", f"scrcpy v{version}"))

        # 离线设备不再读取尺寸，兼容现有允许 scrcpy 自行报告连接错误的行为。
        preflight = self.preflight_check(
            config.adb, config.device, deadline=deadline, cancelled=cancelled,
        )
        messages.extend(preflight.messages)
        if not preflight.success:
            messages.append(("WARNING", "Pre-flight check failed - launching anyway..."))
            device_info = ""
        else:
            device_info = self.device_info(
                config.adb, config.device, deadline=deadline, cancelled=cancelled,
            )

        listing = self._encoder_listing(
            config, deadline=deadline, cancelled=cancelled,
        ) if preflight.success else None
        selected = select_video_encoder(listing or "")
        encoder = selected.name if selected is not None else None
        config = replace(config, codec=selected.codec if selected else "h264", hw_encoder=False)
        if encoder:
            messages.append(("INFO", f"Using encoder: {encoder}"))
        else:
            messages.append(("WARNING", "Video encoder list unavailable, using default H.264"))

        # 显式音频参数优先；未知能力仍交给 scrcpy 报告真实失败，不自动关闭声音。
        audio_override = any(
            argument.partition("=")[0] in {"--no-audio", "--audio-codec", "--audio-encoder"}
            for argument in config.extra_args
        )
        audio_encoder = (
            select_audio_encoder(listing or "")
            if not config.no_audio and not audio_override else None
        )
        if audio_encoder is not None:
            messages.append((
                "INFO", f"Using audio encoder: {audio_encoder.name} ({audio_encoder.codec})",
            ))

        backend = self._launch_backend(config, version)
        self._check_budget(deadline, cancelled)
        return ScrcpyLaunchPlan(
            args=build_scrcpy_args(config, encoder, audio_encoder=audio_encoder),
            adb=adb,
            record_path=config.record_path,
            device_info=device_info,
            version=version,
            encoder=encoder,
            codec=config.codec,
            encoder_kind=selected.kind if selected else "unknown",
            messages=messages,
            **backend,
        )

    def _launch_backend(self, config: ScrcpyConfig, version: str) -> dict:
        """冻结执行方式与显示环境；ADB 和 SDL 覆盖只作用于 scrcpy 子进程。"""
        environment = scrcpy_environment(os.environ)
        environment["ADB"] = config.adb
        runtime = adb_runtime()
        helper = resolve_scrcpy_bridge()
        server = Path(config.exe).parent / "scrcpy-server"
        direct = (
            version == "4.1" and not config.extra_args and helper is not None
            and not environment.get("SCRCPY_SERVER_PATH")
            and runtime is not None and runtime.can_shell_fast(config.adb, config.device)
            and server.is_file()
        )
        if direct:
            assert helper is not None
            environment.update({
                "ADB": helper,
                "ADBLAB_SCRCPY_SERIAL": config.device,
                "ADBLAB_SCRCPY_SERVER": str(server.resolve()),
                "ADBLAB_SCRCPY_OWNER_PID": str(os.getpid()),
                "ADBLAB_SCRCPY_PORT_RANGE": "27183:27199",
            })
        return {"env": environment, "backend": "direct" if direct else "native"}

    def start_plan(self, key: str, plan: ScrcpyLaunchPlan) -> ExecHandle:
        """启动已经冻结的计划，后续设置变化不改向本次进程。"""
        if self.is_active(key):
            raise RuntimeError("The previous mirror session is still active.")
        environment = dict(plan.env) if plan.env is not None else None
        folder = None
        if plan.backend == "direct":
            if environment is None:
                raise ValueError("A direct mirror requires a frozen environment.")
            root = user_data_root() / "scrcpy-sessions"
            root.mkdir(parents=True, exist_ok=True)
            folder = Path(tempfile.mkdtemp(prefix="session-", dir=root))
            environment["ADBLAB_SCRCPY_SESSION_FILE"] = str(folder / "session.json")
        session = _BridgeSession(environment or {}, folder)
        stdout_reader = None
        stdout_slave = None
        process = None
        try:
            with self._bridge_lock:
                if key in self._bridge_sessions:
                    raise RuntimeError("A concurrent mirror launch already owns this key.")
                self._bridge_sessions[key] = session
            args = list(plan.args)
            # 用户显式指定端口时沿用其配置，普通界面启动由本应用分配独立端口。
            explicit_port = any(
                item in {"--port", "-p"} or item.startswith(("--port=", "-p"))
                for item in args[1:]
            )
            if not explicit_port:
                session.port = _reserve_port()
                args.append(f"--port={session.port}")
                if plan.backend == "direct":
                    assert environment is not None
                    environment["ADBLAB_SCRCPY_PORT_RANGE"] = f"{session.port}:{session.port}"
            # POSIX 的 C stdout 在 PIPE 下会块缓冲，Texture 可能直到停止才交付。
            # 仅输出端接入私有 PTY；保留原进程身份、stderr 和既有 reader 关闭归属。
            if os.name == "posix":
                stdout_reader, stdout_slave = _open_posix_stdout()
            process = self.process_runner.start(
                key, args, stdout=stdout_slave if stdout_slave is not None else subprocess.PIPE,
                stderr=subprocess.PIPE, text=True,
                encoding="utf-8", errors="ignore", bufsize=1, env=environment,
                native_tool=True,
            )
            session.process = process
            if stdout_reader is not None:
                process.stdout = stdout_reader
            if stdout_slave is not None:
                slave, stdout_slave = stdout_slave, None
                os.close(slave)
        except Exception:
            try:
                if process is not None:
                    # spawn 已成功时保留本代资源，不能因输出交接异常移除活进程或端口。
                    session.starting = False
                    session.cleanup_failed = True
                    session.output_unclaimed = True
                    self.process_runner.request_stop(key)
                else:
                    with self._bridge_lock:
                        if self._bridge_sessions.get(key) is session:
                            self._bridge_sessions.pop(key)
                    self._release_port(session)
                    if session.folder is not None:
                        self._remove_session_folder(session.folder)
            finally:
                if stdout_reader is not None:
                    stdout_reader.close()
            raise
        finally:
            if stdout_slave is not None:
                os.close(stdout_slave)
        with self._bridge_lock:
            session.process = process
            try:
                session.thread = threading.Thread(
                    target=self._finish_bridge_session, args=(key, process, session),
                    name="scrcpy-session-cleanup", daemon=True,
                )
                session.starting = False
                session.thread.start()
            except Exception:
                session.starting = False
                session.thread = None
                session.cleanup_failed = True
                # 启动没有返回句柄，界面尚不能创建 reader；重试清理必须接管这两个流。
                session.output_unclaimed = True
                self.process_runner.request_stop(key)
                raise
        return process

    @staticmethod
    def _release_port(session: _BridgeSession) -> None:
        """进程和隧道均完成清理后释放端口；失败会话保留其预留直到重试成功。"""
        if session.port is not None:
            with _port_lock:
                _reserved_ports.discard(session.port)

    @staticmethod
    def _remove_session_folder(folder: Path) -> None:
        """只删除本次 mkdtemp 创建的会话平面文件，不递归删除其他用户目录。"""
        for path in folder.iterdir():
            path.unlink()
        folder.rmdir()

    def _finish_bridge_session(
        self, key: str, process: ExecHandle, session: _BridgeSession,
    ) -> None:
        """后台等待父进程和 helper 租约释放，再清理本会话端口；失败保留诊断状态。"""
        import logging

        try:
            process.wait()
            if session.output_unclaimed:
                for stream in (process.stdout, process.stderr):
                    if stream is not None:
                        stream.close()
            # 进程退出与隧道清理分别归属；旧代次只能释放自身句柄，reader 自行关闭管道。
            self.process_runner.release_finished(key, process)
            if session.folder is not None:
                session_file = Path(session.environment["ADBLAB_SCRCPY_SESSION_FILE"])
                helper_deadline = time.monotonic() + _HELPER_EXIT_BUDGET
                while has_active_helpers(session_file):
                    if time.monotonic() >= helper_deadline:
                        raise TimeoutError("Scrcpy helper did not release its lease in time.")
                    time.sleep(0.1)
                cleanup_session_tunnels(session.environment, timeout=3.0)
                self._remove_session_folder(session.folder)
            self._release_port(session)
        except Exception as exc:
            # 不打印设备、路径和远端输出；失败目录保留原会话身份，不能宣称端口已清理。
            session.cleanup_failed = True
            logging.getLogger(__name__).warning(
                "scrcpy session cleanup could not be confirmed (%s)", type(exc).__name__,
            )

    def _wait_bridge_session(self, key: str, timeout: float) -> None:
        """调用方在后台停止任务中等待；不在 GUI 线程执行进程或网络等待。"""
        with self._bridge_lock:
            session = self._bridge_sessions.get(key)
            if (
                session is not None and session.cleanup_failed and timeout > 0
                and (session.thread is None or not session.thread.is_alive())
                and key not in self.process_runner.active_keys
            ):
                assert session.process is not None
                session.cleanup_failed = False
                session.thread = threading.Thread(
                    target=self._finish_bridge_session, args=(key, session.process, session),
                    name="scrcpy-session-cleanup", daemon=True,
                )
                try:
                    session.thread.start()
                except RuntimeError:
                    session.thread = None
                    session.cleanup_failed = True
        if session is not None and session.thread is not None:
            session.thread.join(max(0.0, timeout))

    def start(self, key: str, args: list[str]) -> ExecHandle:
        """启动由 ``ProcessRunner`` 跟踪的 scrcpy 长进程。"""
        return self.process_runner.start(
            key,
            args,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="ignore",
            bufsize=1,
            native_tool=True,
        )

    def stop(self, key: str, timeout: float = 2.0) -> int | None:
        """等待 scrcpy 在时限内退出，必要时由 ``ProcessRunner`` 强制清理。"""
        deadline = time.monotonic() + max(0.0, timeout)
        result = self.process_runner.stop(key, timeout=timeout)
        self._wait_bridge_session(key, deadline - time.monotonic())
        return result if not self.is_active(key) else None

    def request_stop(self, key: str) -> bool:
        """只发送停止请求，不等待进程退出。"""
        requested = self.process_runner.request_stop(key)
        return requested or self.is_active(key)

    def force_stop(self, key: str, timeout: float) -> bool:
        """强制停止 scrcpy，并仅在进程已解除跟踪时确认成功。"""
        deadline = time.monotonic() + max(0.0, timeout)
        attempted = bool(self.process_runner.force_stop(key, timeout))
        with self._bridge_lock:
            had_session = key in self._bridge_sessions
        self._wait_bridge_session(key, deadline - time.monotonic())
        return (attempted or had_session) and not self.is_active(key)

    def is_active(self, key: str) -> bool:
        """父进程结束后，仍将 helper 退出和端口清理纳入关闭屏障。"""
        with self._bridge_lock:
            session = self._bridge_sessions.get(key)
            if session is not None:
                if session.starting or session.cleanup_failed or (
                    session.thread is not None and session.thread.is_alive()
                ):
                    return True
                self._bridge_sessions.pop(key, None)
        return key in self.process_runner.active_keys

    @classmethod
    def parse_fps(cls, line: str) -> str | None:
        match = cls.FPS_PATTERN.search(line)
        return f"{match.group(1)} fps" if match else None
