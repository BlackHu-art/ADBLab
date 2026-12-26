"""提供 Remote 面板的 scrcpy 生命周期与停止所有权管理。"""

import re
import threading
import time
import weakref
from concurrent.futures import Future
from dataclasses import dataclass, field, replace
from uuid import uuid4

from PySide6.QtCore import Qt, QThread, QTimer
from shiboken6 import isValid

from core.diagnostics import redact_diagnostic
from gui.i18n import tr
from services.remote import ScrcpyConfig, ScrcpyLaunchPlan
from services.remote.scrcpy_batch import ScrcpyLaunchBatch
from services.remote.scrcpy_service import ScrcpyClientError
from utils.adb_resolver import FrozenAdbClient


@dataclass(frozen=True)
class _ScrcpyDiagnosticContext:
    """reader 持有启动时的私密值副本，后续选择、重试及计划变动不能解除脱敏。"""

    paths: tuple[str, ...]
    devices: tuple[str, ...]

    @classmethod
    def from_plan(
        cls, config: ScrcpyConfig, plan: ScrcpyLaunchPlan, known_devices: tuple[str, ...],
    ):
        """工具可能在预检中才解析，必须从实际计划取路径，不能依赖原配置的空 exe。"""
        paths = {config.adb, config.record_path, plan.adb, plan.record_path}
        if plan.args:
            paths.add(plan.args[0])
            executable = plan.args[0].replace("\\", "/")
            if "/" in executable:
                paths.add(executable.rsplit("/", 1)[0] + "/scrcpy-server")
        environment = plan.env or {}
        paths.update(environment.get(key, "") for key in (
            "ADB", "ADBLAB_SCRCPY_SERVER", "SCRCPY_SERVER_PATH", "SCRCPY_ICON_PATH",
        ))
        for index, argument in enumerate(plan.args):
            if argument in {"--record", "-r"} and index + 1 < len(plan.args):
                paths.add(plan.args[index + 1])
            elif argument.startswith("--record="):
                paths.add(argument.partition("=")[2])
        variants = {
            variant for path in paths if "/" in path or "\\" in path
            for variant in (path, path.replace("\\", "/"), path.replace("/", "\\"))
        }
        return cls(
            tuple(sorted(variants, key=len, reverse=True)),
            tuple(dict.fromkeys((config.device, *known_devices))),
        )

    def redact(self, line: str) -> str:
        """仅确认完整已知路径的边界后保留后缀；未知路径仍由通用规则保守遮蔽。"""
        for path in self.paths:
            for quote in ("\"", "'"):
                line = line.replace(f"{quote}{path}{quote}", f"{quote}<path>{quote}")
            # 行尾和工具诊断的冒号分隔可确认路径已结束，空格本身不能作为边界。
            line = re.sub(r"(?<![\w/\\])" + re.escape(path) + r"(?=$|: )", "<path>", line)
        return redact_diagnostic(line, self.devices)


def _scrcpy_log_level(line: str) -> str:
    """只提升明确错误和警告；普通输出仍保留 DEBUG，避免投屏过程刷屏。"""
    message = line.removeprefix("[server] ")
    if re.match(r"(?:ERROR|adb:\s*error):", message, re.IGNORECASE) or message in {
        "Aborted", "Aborted (core dumped)",
    }:
        return "ERROR"
    if re.match(r"WARN(?:ING)?:", message, re.IGNORECASE):
        return "WARNING"
    return "DEBUG"


@dataclass
class RemoteDeviceSession:
    """保存一个设备配置代次及其唯一进程，全部状态变更由 GUI 线程负责。"""

    config: ScrcpyConfig
    state: str = "preparing"
    key: str = ""
    process: object | None = None
    resource_owned: bool = False
    error_type: str = ""
    last_fps: str = ""
    stop_requested: bool = False
    stop_inflight: bool = False
    cancel_event: threading.Event = field(default_factory=threading.Event)
    launch_plan: ScrcpyLaunchPlan | None = None
    task_key: str = field(default_factory=lambda: f"session:remote-device:{uuid4().hex}")
    task_revision: int = 1
    task_label: str = ""
    task_threads: list[threading.Thread] = field(default_factory=list)
    task_futures: set[Future] = field(default_factory=set)
    task_workers: list[weakref.ReferenceType[QThread]] = field(default_factory=list)
    record_order: int = 0


class RemotePanelScrcpy:
    """组合进 RemotePanel 的 scrcpy 控制器，通过 ``self._frame`` 访问面板。"""

    def __init__(self, frame):
        self._frame = frame
        self._stopping_keys: set[str] = set()
        self._reservation_lock = threading.Lock()
        self._record_order = 0
        self._displayed_order = 0

    def _start_scrcpy(self, requested_devices=None):
        """只为当前已选且未活动的设备排队，追加共享本轮冻结的配置。"""
        frame = self._frame
        if (
            getattr(frame, "_closing", False)
            or getattr(frame, "_remote_input_closing", False)
            or getattr(frame, "_session_state", frame._SESSION_IDLE) == frame._SESSION_STOPPING
        ):
            return
        sessions = getattr(frame, "_device_sessions", {})
        selected = frame.selected_devices
        devices = [
            device for device in (requested_devices if requested_devices is not None else selected)
            if device in selected and (
                device not in sessions or (
                    sessions[device].state in {"failed", "stopped"}
                    and not sessions[device].resource_owned
                )
            )
        ]
        if not devices:
            return
        # GUI 只冻结参数；空路径由既有启动 worker 准备工具，避免缓存复制阻塞事件循环。
        configs = []
        frozen = getattr(frame, "_frozen_session_config", None)
        try:
            recording = getattr(frame, "chk_record", None)
            directory = None
            if recording is not None and recording.isChecked():
                directory = frame._settings.get("save_directory", "")
                if frozen is None and getattr(frame, "_record_path", ""):
                    frame._record_path = ""
                    frame._on_record_toggled(True)
            batch = ScrcpyLaunchBatch(
                directory, getattr(frame, "_allocated_record_paths", set()), self._reservation_lock,
            )
            for device in devices:
                if frozen is None:
                    config = frame._scrcpy_config("", device)
                    if isinstance(config, ScrcpyConfig):
                        frozen = config
                else:
                    config = replace(
                        frozen, device=device, record_path="",
                        window_title=(
                            frame._input_engine.window_title(device) if frozen.window_title else ""
                        ),
                    )
                if isinstance(config, ScrcpyConfig):
                    config = replace(config, batch=batch)
                configs.append(config)
        except Exception as exc:
            if not getattr(frame, "_process", None):
                frame._session_devices = ()
                frame._set_running(False)
                frame._update_status("Error", None)
            if isinstance(exc, ScrcpyClientError):
                frame._log("ERROR", str(exc))
            else:
                frame._log("ERROR", f"scrcpy configuration failed: {type(exc).__name__}")
            return
        frame._device_sessions = sessions
        frame._frozen_session_config = frozen or configs[0]
        frame._session_config = configs[0] if len(configs) == 1 else configs
        for config in configs:
            old = sessions.get(config.device)
            controller = getattr(frame, "_input_controller", None)
            if old is not None and controller is not None:
                controller._invalidate_session_input(old)
            session = RemoteDeviceSession(config)
            self._record_order += 1
            session.record_order = self._record_order
            if old is not None:
                # 同设备行保持身份；旧代次尚未退出的后台资源继续由原屏障等待。
                session.task_key = old.task_key
                session.task_revision = old.task_revision + 1
                session.task_threads = old.task_threads
                session.task_futures = old.task_futures
                session.task_workers = old.task_workers
            sessions[config.device] = session
        frame._status_device_info = ""
        frame._launch_admission_revision = getattr(frame, "_device_admission_revision", 0)
        self._queue_launch_configs(configs)
        self._refresh_sessions()

    def _queue_launch_configs(self, configs: list[ScrcpyConfig]) -> None:
        """一个协调 worker 包含所有准备线程，结束交接期间的追加保留在面板队列。"""
        from gui.panels.remote_panel import ScrcpyLaunchWorker

        frame = self._frame
        worker = getattr(frame, "_launch_worker", None)
        if worker is not None:
            if not worker.add_configs(configs):
                frame._pending_launch_configs = [
                    *getattr(frame, "_pending_launch_configs", ()), *configs,
                ]
            for config in configs:
                frame._device_sessions[config.device].task_workers.append(weakref.ref(worker))
            return
        config = configs[0] if len(configs) == 1 else configs
        worker = ScrcpyLaunchWorker(config, service=frame._scrcpy_service)
        worker.plan_ready.connect(frame._on_device_plan_ready, Qt.ConnectionType.QueuedConnection)
        worker.plan_failed.connect(frame._on_device_plan_failed, Qt.ConnectionType.QueuedConnection)
        worker.log_message.connect(frame._log, Qt.ConnectionType.QueuedConnection)
        worker.finished.connect(
            lambda current=worker: frame._on_launch_finished(current),
            Qt.ConnectionType.QueuedConnection,
        )
        frame._launch_worker = worker
        for config in configs:
            frame._device_sessions[config.device].task_workers.append(weakref.ref(worker))
        try:
            worker.start()
        except Exception as exc:
            frame._launch_worker = None
            for config in configs:
                frame._device_sessions[config.device].state = "failed"
            frame._log("ERROR", f"scrcpy preflight worker failed: {type(exc).__name__}")
            worker.deleteLater()

    def _on_device_plan_ready(self, config: ScrcpyConfig, plan) -> None:
        """仅当前配置可提交一次进程，建立所有权后才启动 reader、焦点和预热。"""
        frame = self._frame
        session = getattr(frame, "_device_sessions", {}).get(config.device)
        if (
            session is None or session.config is not config or session.state != "preparing"
            or getattr(frame, "_closing", False)
            or getattr(frame, "_remote_input_closing", False)
            or getattr(frame, "_session_state", None) == frame._SESSION_STOPPING
            or config.device not in frame.selected_devices
        ):
            return
        sequence = getattr(frame, "_session_key_sequence", 0)
        session.launch_plan = plan
        frame._session_key_sequence = sequence + 1
        key = f"{frame._process_key}_{sequence}"
        session.key = key
        try:
            process = frame._scrcpy_service.start_plan(key, plan)
        except Exception as exc:
            # 服务可能已创建进程、仅在后续资源登记失败；异常不等于没有清理所有权。
            session.resource_owned = frame._scrcpy_service.is_active(key)
            self._on_device_plan_failed(config, type(exc).__name__)
            if session.resource_owned:
                frame._reset_scrcpy_stop_claim()
                frame._watchdog.start(500)
            frame._log("ERROR", f"scrcpy start failed: {type(exc).__name__}")
            return
        session.resource_owned = True
        session.process = process
        session.state = "connecting"
        if isinstance(plan, ScrcpyLaunchPlan):
            if plan.adb and frame._frozen_session_config is not None:
                frame._frozen_session_config = replace(
                    frame._frozen_session_config, adb=plan.adb, client=None,
                )
            if plan.record_path and session.record_order > self._displayed_order:
                # 逐台准备乱序返回，晚到的旧设备不能覆盖最近提交的录屏位置。
                self._displayed_order = session.record_order
                frame._record_path = plan.record_path
                frame._display_record_path(plan.record_path)
        frame._session_process_keys = (*getattr(frame, "_session_process_keys", ()), key)
        frame._reset_scrcpy_stop_claim()
        if plan.device_info:
            frame._remote_control.remember_dimensions(config.device, plan.device_info.split("x"))
        self._refresh_sessions()
        # scrcpy 的设备枚举可能含本次目标以外的设备，不能缩小原有已知身份的遮蔽集合。
        devices = (
            *getattr(frame, "_session_devices", ()), *getattr(frame, "_device_sessions", {}),
            *(getattr(frame, "_target_devices", ()) or ()),
            str(getattr(frame, "_active_device", "") or ""),
        )
        diagnostics = _ScrcpyDiagnosticContext.from_plan(config, plan, devices)
        backend = plan.backend if plan.backend in {"native", "direct"} else "unknown"
        version = plan.version if re.fullmatch(r"\d+\.\d+(?:\.\d+)?", plan.version) else "unknown"
        frame.signals.log_message.emit(
            "DEBUG", f"scrcpy launch backend={backend} version={version}",
        )
        self._start_process_task(self._read_process_stderr, process, diagnostics, session=session)
        self._start_process_task(self._read_process_stdout, process, diagnostics, session=session)
        if not config.no_window:
            self._start_process_task(self._focus_window_title, config.window_title, session=session)
        self._start_process_task(self._warm_device_input, session, session=session)
        frame._watchdog.start(500)

    def _on_device_plan_failed(self, config: ScrcpyConfig, error_type: str) -> None:
        """失败仅改变本设备代次，不重置已经成功启动的其他镜像。"""
        session = getattr(self._frame, "_device_sessions", {}).get(config.device)
        if (session is None or session.config is not config or session.state != "preparing"
                or getattr(self._frame, "_closing", False)):
            return
        session.state = "failed"
        session.error_type = error_type
        self._refresh_sessions()

    def _warm_device_input(self, session) -> None:
        """预热使用启动时的设备快照，并登记在同一关闭屏障中。"""
        def cancelled() -> bool:
            return (
                session.cancel_event.is_set()
                or getattr(self._frame, "_closing", False)
                or getattr(self._frame, "_remote_input_closing", False)
            )

        if cancelled():
            return
        try:
            self._frame._adb.warm_input_session(session.config.device, cancelled=cancelled)
        except Exception as exc:
            self._frame._log("DEBUG", f"remote input warmup skipped: {type(exc).__name__}")

    def _refresh_sessions(self) -> None:
        """从逐台资源投影整体按钮状态，停止排空前持续冻结启动配置。"""
        frame = self._frame
        dock = getattr(frame, "_dock_controller", None)
        if dock is not None:
            dock.sync()
        sessions = getattr(frame, "_device_sessions", {})
        controller = getattr(frame, "_input_controller", None)
        if controller is not None:
            for session in sessions.values():
                if session.cancel_event.is_set() or session.state not in {"connecting", "ready"}:
                    controller._invalidate_session_input(session)
        frame._processes = {
            device: session.process for device, session in sessions.items()
            if session.process is not None
        }
        frame._process = next(iter(frame._processes.values()), None)
        frame._session_process_keys = tuple(
            session.key for session in sessions.values() if session.resource_owned
        )
        frame._active_device = next(iter(frame._processes), None)
        frame._session_devices = tuple(
            device for device, session in sessions.items()
            if session.resource_owned or session.state == "preparing"
        )
        pending = any(session.state == "preparing" for session in sessions.values())
        worker = getattr(frame, "_launch_worker", None)
        if getattr(frame, "_stop_all_pending", False):
            # 单台请求可能先于全停发出。等各台完成各自的尝试后，为残留资源开放重试。
            if not any(s.stop_inflight for s in sessions.values()) and any(
                s.resource_owned and s.error_type == "StopFailed" for s in sessions.values()
            ):
                frame._stop_all_pending = False
        if getattr(frame, "_stop_all_pending", False):
            busy_threads = any(
                thread.is_alive() for thread in getattr(frame, "_scrcpy_threads", ())
            )
            if frame._session_process_keys or worker is not None or busy_threads:
                frame._set_session_state(frame._SESSION_STOPPING)
                frame._watchdog.start(100)
                return
            frame._stop_all_pending = False
        if frame._session_process_keys:
            frame._set_session_state(frame._SESSION_RUNNING)
            ready = any(session.state == "ready" for session in sessions.values())
            status = "Running" if ready else "Connecting"
        elif pending or worker is not None:
            frame._set_session_state(frame._SESSION_STARTING)
            status = "Checking..."
        else:
            frame._set_session_state(frame._SESSION_IDLE)
            # 历史失败仍保留在各设备行中，不能污染当前目标取消或正常退出后的摘要。
            status = "Error" if any(
                session.state == "failed" and device in frame.selected_devices
                for device, session in sessions.items()
            ) else "Idle"
            frame._frozen_session_config = None
            frame._watchdog.stop()
        # 行状态已由上面的 _set_session_state 刷新；这里不再重复整表重写。
        frame._update_status(status, None)

    def _refresh_encoding_status(self) -> None:
        """只读显示已接纳的逐台计划，旧设备结果不能覆盖当前选择。"""
        label = getattr(self._frame, "codec", None)
        if label is None:
            return
        selected = getattr(self._frame, "selected_devices", ())
        details = []
        kinds = {"hw": tr("硬件"), "sw": tr("软件"), "hybrid": tr("混合")}
        for device, session in getattr(self._frame, "_device_sessions", {}).items():
            plan = getattr(session, "launch_plan", None)
            if device not in selected or plan is None:
                continue
            codec = getattr(plan, "codec", "h264")
            name = {"h264": "H.264", "h265": "H.265", "av1": "AV1"}.get(codec, "H.264")
            encoder = getattr(plan, "encoder", None)
            if isinstance(encoder, str) and encoder:
                details.append(f"{name} · {kinds.get(plan.encoder_kind, tr('自动'))} · {encoder}")
            else:
                summary = tr("{codec} · 默认（未取得列表）").format(codec=name)
                details.append(summary)
        # 逐台编码器信息长度不受控，放入提示以保持参数行在启动前后稳定。
        label.setText(tr("自动视频编码"))
        label.setToolTip("\n".join(details) if details else tr("启动时按设备能力自动选择编码器"))
        label.setAccessibleDescription(label.toolTip())

    def _on_scrcpy_output(self, process, line: str) -> None:
        """只有视频纹理或录制开始输出确认可用，进程存在本身不代表就绪。"""
        if getattr(self._frame, "_closing", False):
            return
        for session in getattr(self._frame, "_device_sessions", {}).values():
            if (session.process is not process or session.state not in {"connecting", "ready"}
                    or session.cancel_event.is_set()):
                continue
            video_ready = "Texture:" in line
            recording_ready = session.config.no_window and "Recording started to " in line
            if session.state == "connecting" and (video_ready or recording_ready):
                session.state = "ready"
                self._refresh_sessions()
            fps = self._frame._scrcpy_service.parse_fps(line)
            if fps:
                session.last_fps = fps
                self._frame._update_status(fps, None)
            break

    def _stop_device_scrcpy(self, device: str) -> None:
        """停止一台设备使用其原进程键；准备取消后拒绝该配置的晚到结果。"""
        frame = self._frame
        session = getattr(frame, "_device_sessions", {}).get(device)
        if (session is None or session.stop_inflight
                or (not session.resource_owned and session.state != "preparing")):
            return
        session.cancel_event.set()
        session.stop_requested = True
        if session.state == "preparing":
            worker = getattr(frame, "_launch_worker", None)
            if worker is not None:
                worker.cancel_config(session.config)
            session.state = "stopped"
            self._refresh_sessions()
            return
        self._stop_sessions((session,))

    def _stop_sessions(self, sessions: tuple[RemoteDeviceSession, ...]) -> None:
        """按原会话和进程键合并停止。全停共享时间预算，每台独立交付结果。"""
        frame = self._frame
        targets = tuple(
            (session.config.device, session, session.key) for session in sessions
            if session.resource_owned and not session.stop_inflight
        )
        for _, session, _ in targets:
            # 设备卡和任务中心优先显示停止失败。重试接纳后只由本次完成回调决定是否再报错。
            if session.error_type == "StopFailed":
                session.error_type = ""
            session.state = "stopping"
            session.stop_inflight = True
        self._refresh_sessions()
        if not targets:
            return
        with frame._shutdown_lifecycle_lock():
            self._stopping_keys.update(key for _, _, key in targets)

        def stop(_argument):
            deadline = time.monotonic() + 2
            for device, original, key in targets:
                stopped = False
                try:
                    frame._scrcpy_service.stop(key, timeout=max(0, deadline - time.monotonic()))
                    stopped = not frame._scrcpy_service.is_active(key)
                except Exception as exc:
                    frame._log("ERROR", f"scrcpy stop failed: {type(exc).__name__}")
                finally:
                    with frame._shutdown_lifecycle_lock():
                        self._stopping_keys.discard(key)
                frame._device_stop_completed_requested.emit(device, original, stopped)

        if not self._start_process_task(
            stop, None, sessions=tuple(original for _, original, _ in targets),
        ):
            with frame._shutdown_lifecycle_lock():
                self._stopping_keys.difference_update(key for _, _, key in targets)
            for device, original, _ in targets:
                self._on_device_stop_completed(device, original, False)

    @staticmethod
    def _finish_session(session: RemoteDeviceSession, *, stopped: bool) -> None:
        """轮询和停止回调共享同一终态，已释放的进程不再等待迟到的停止结果。"""
        session.process = None
        session.resource_owned = False
        session.stop_inflight = False
        session.state = "stopped" if stopped else "failed"
        if stopped:
            session.error_type = ""

    def _on_device_stop_completed(self, device: str, original_session, stopped: bool) -> None:
        """单台停止失败保留原进程及停止入口，成功才释放当前代次。"""
        frame = self._frame
        if getattr(frame, "_closing", False):
            return
        session = getattr(frame, "_device_sessions", {}).get(device)
        if (session is None or session is not original_session or not session.stop_inflight
                or not session.resource_owned):
            return
        if not stopped:
            # 超时到交付期间进程可能已经退出，只有仍在运行的资源才需要重试。
            try:
                stopped = not frame._scrcpy_service.is_active(session.key)
            except (OSError, RuntimeError) as exc:
                frame._log("WARNING", f"scrcpy stop check failed: {type(exc).__name__}")
        if stopped:
            self._finish_session(session, stopped=True)
        else:
            session.stop_inflight = False
            session.state = "connecting"
            session.error_type = "StopFailed"
        self._refresh_sessions()

    def _stop_all_sessions(self) -> None:
        """停止全部原目标并保持排空状态，直到准备、reader、焦点和预热退出。"""
        frame = self._frame
        if getattr(frame, "_stop_all_pending", False):
            return
        frame._stop_all_pending = True
        frame._pending_launch_configs = []
        worker = getattr(frame, "_launch_worker", None)
        if worker is not None:
            frame._request_launch_worker_interruption_once(worker)
        sessions = tuple(frame._device_sessions.values())
        for session in sessions:
            session.cancel_event.set()
            session.stop_requested = True
            if session.state == "preparing":
                session.state = "stopped"
        self._stop_sessions(sessions)

    def _on_batch_launch_ready(self, plans: list) -> None:
        """独立启动同一批次的各台设备；单台失败不会丢失其他进程的停止归属。"""
        frame = self._frame
        if (
            getattr(frame, "_closing", False)
            or getattr(frame, "_remote_input_closing", False)
            or frame._session_state != frame._SESSION_STARTING
            or frame._launch_admission_revision != frame._device_admission_revision
            or (frame._launch_worker and frame._launch_worker.isInterruptionRequested())
        ):
            return
        keys = []
        processes = {}
        frame._processes = processes
        for index, (config, args, device_info) in enumerate(plans):
            if config.device not in frame.selected_devices:
                continue
            key = f"{frame._process_key}_{index}"
            try:
                process = frame._scrcpy_service.start(key, args)
            except Exception as exc:
                frame._log("ERROR", f"scrcpy start failed: {type(exc).__name__}")
                continue
            keys.append(key)
            processes[config.device] = process
            frame._session_process_keys = tuple(keys)
            frame._process = next(iter(processes.values()))
            if device_info:
                frame._remote_control.remember_dimensions(config.device, device_info.split("x"))
            # reader 和焦点任务捕获本次进程/设备，禁止后台再读取可能变化的活动目标。
            self._start_process_task(self._read_process_stderr, process)
            title = frame._input_engine.window_title(config.device)
            self._start_process_task(self._focus_window_title, title)
        frame._session_process_keys = tuple(keys)
        frame._processes = processes
        frame._session_devices = tuple(processes)
        frame._process = next(iter(processes.values()), None)
        frame._active_device = next(iter(processes), None)
        if processes:
            frame._reset_scrcpy_stop_claim()
            frame._set_running(True)
            frame._update_status("Running", None)
            frame._watchdog.start(500)
        else:
            frame._set_running(False)
            frame._update_status("Error", None)

    def _start_process_task(
        self, target, argument, *extra_arguments,
        session: RemoteDeviceSession | None = None,
        sessions: tuple[RemoteDeviceSession, ...] = (),
    ) -> bool:
        """保留每个镜像 reader/焦点任务，关闭屏障等待它们退出后再释放面板。"""
        frame = self._frame
        with frame._shutdown_lifecycle_lock():
            if getattr(frame, "_closing", False) or getattr(frame, "_remote_input_closing", False):
                return False
            threads = getattr(frame, "_scrcpy_threads", None)
            if threads is None:
                threads = []
                frame._scrcpy_threads = threads
            # 只保留仍存活的线程；否则重复启停会无界累积已结束的 Thread 对象。
            threads[:] = [thread for thread in threads if thread.is_alive()]
            try:
                thread = threading.Thread(
                    target=target, args=(argument, *extra_arguments), daemon=True,
                )
                thread.start()
            except Exception as exc:
                frame._log("WARNING", f"scrcpy background task failed: {type(exc).__name__}")
                return False
            # 发布与启动共用关闭锁，清理快照不能漏掉已启动但尚未登记的线程。
            threads.append(thread)
            for member in ((session,) if session is not None else sessions):
                member.task_threads[:] = [item for item in member.task_threads if item.is_alive()]
                member.task_threads.append(thread)
            return True

    def _on_launch_ready(self, args: list, device_info: str):
        if getattr(self._frame, "_closing", False) or getattr(
            self._frame, "_remote_input_closing", False
        ):
            return
        if getattr(self._frame, "_session_state", None) == self._frame._SESSION_STOPPING:
            return
        if not self._frame._can_operate_device():
            return
        if getattr(self._frame, "_launch_admission_revision", 0) != getattr(
            self._frame, "_device_admission_revision", 0
        ):
            # QThread 已退出时中断标志可能已清除，仍须拒绝排队中的旧启动结果。
            return
        if self._frame._launch_worker and self._frame._launch_worker.isInterruptionRequested():
            return
        self._frame._status_device_info = str(device_info or "").strip()
        active_device = getattr(self._frame, "_active_device", None)
        if active_device and device_info:
            self._frame._remote_control.remember_dimensions(active_device, device_info.split("x"))
        self._frame._log("INFO", "Launching scrcpy")
        self._frame._log("DEBUG", f"scrcpy launch plan prepared: argument_count={len(args)}")

        try:
            self._frame._process = self._frame._scrcpy_service.start(
                self._frame._process_key,
                args,
            )
        except Exception as exc:
            self._frame._log("ERROR", f"scrcpy start failed: {type(exc).__name__}")
            self._frame._active_device = None
            self._frame._session_devices = ()
            self._frame._status_device_info = ""
            self._frame._set_running(False)
            self._frame._update_status("Error", None)
            return
        self._frame._reset_scrcpy_stop_claim()
        self._frame._set_running(True)
        self._frame._update_status("Running", None)
        title = self._frame._input_engine.window_title(active_device)
        self._start_process_task(self._focus_window_title, title)
        try:
            self._frame._start_warm_remote_input_session()
        except Exception as exc:
            # 输入预热失败不改变已经启动的镜像归属，后续输入仍可自行建立会话。
            self._frame._log("WARNING", f"remote input warmup failed: {type(exc).__name__}")
        self._start_process_task(self._read_process_stderr, self._frame._process)
        self._frame._watchdog.start(500)

    def _on_launch_finished(self, worker):
        frame = self._frame
        if isinstance(worker, QThread) and not isValid(worker):
            return
        if frame._launch_worker is not worker:
            if isinstance(worker, QThread):
                # 关闭路径已将旧 worker 移交给回收器；已入队的 finished 不再处置它。
                if frame._closing or worker in frame._orphaned_launch_workers:
                    return
                if not worker.wait(0):
                    frame._defer_launch_worker_delete(worker)
                    return
            worker.deleteLater()
            return
        if not worker.wait(0):
            # finished 比原生 join 早；下一批、销毁与关闭监督仍归原 worker。
            QTimer.singleShot(50, frame, lambda: (
                self._on_launch_finished(worker) if frame._launch_worker is worker else None
            ))
            return
        if hasattr(frame, "_device_sessions"):
            frame._launch_worker = None
            worker.deleteLater()
            if getattr(frame, "_closing", False):
                return
            queued = getattr(frame, "_pending_launch_configs", ())
            frame._pending_launch_configs = []
            queued = [
                config for config in queued
                if frame._device_sessions[config.device].config is config
                and frame._device_sessions[config.device].state == "preparing"
            ]
            if queued and not getattr(frame, "_remote_input_closing", False):
                self._queue_launch_configs(queued)
            for session in frame._device_sessions.values():
                if session.state == "preparing" and session.config not in queued:
                    session.state = "failed"
            self._refresh_sessions()
            return
        interrupted = worker.isInterruptionRequested() or (
            getattr(self._frame, "_session_state", None) == self._frame._SESSION_STOPPING
        ) or (
            getattr(self._frame, "_launch_admission_revision", 0)
            != getattr(self._frame, "_device_admission_revision", 0)
        )
        self._frame._launch_worker = None
        worker.deleteLater()
        if getattr(self._frame, "_closing", False):
            return
        if not self._frame._process:
            self._frame._active_device = None
            self._frame._session_devices = ()
            self._frame._status_device_info = ""
            self._frame._set_running(False)
            if interrupted:
                self._frame._update_status("Idle", None)
            else:
                self._frame._update_status("Error", None)

    def _read_stderr(self):
        proc = self._frame._process
        self._read_process_stderr(proc)

    def _read_process_stderr(self, proc, diagnostics: _ScrcpyDiagnosticContext | None = None):
        """读取指定进程的诊断流，进程引用不随用户选择变化。"""
        if proc:
            self._read_process_output(proc, proc.stderr, diagnostics)

    def _read_process_stdout(self, proc, diagnostics: _ScrcpyDiagnosticContext | None = None):
        """scrcpy 的 INFO 与 FPS 位于 stdout，必须单独排空才能取得就绪证据。"""
        if proc:
            self._read_process_output(proc, proc.stdout, diagnostics)

    def _read_process_output(
        self, proc, stream, diagnostics: _ScrcpyDiagnosticContext | None = None,
    ):
        """两个输出流使用同一进程身份投递事件，关闭屏障分别等待各 reader。"""
        if stream:
            try:
                for line in stream:
                    if getattr(self._frame, "_closing", False):
                        return
                    line = line.strip()
                    if not line:
                        continue
                    if hasattr(self._frame, "_device_sessions"):
                        self._frame._scrcpy_output_requested.emit(proc, line)
                    # 兼容旧版将 FPS 写入 stderr 的行为，两个输出流均先识别 FPS。
                    fps = self._frame._scrcpy_service.parse_fps(line)
                    if fps:
                        if not hasattr(self._frame, "_device_sessions"):
                            self._frame._status_update_requested.emit(fps, None)
                    elif self._frame._should_ignore_scrcpy_log_line(line):
                        continue
                    else:
                        message = (
                            diagnostics.redact(line) if diagnostics is not None else
                            redact_diagnostic(self._frame._redact_remote_diagnostic(line))
                        )
                        # 原始错误进入统一日志和诊断文件，不为每行触发 Remote 业务通知。
                        if not getattr(self._frame, "_closing", False):
                            self._frame.signals.log_message.emit(
                                _scrcpy_log_level(line), f"[scrcpy] {message}",
                            )
            finally:
                # 读取线程独占流的关闭，GUI 与进程清理线程不争抢阻塞读取持有的锁。
                stream.close()

    def _poll_process(self):
        if hasattr(self._frame, "_device_sessions"):
            for session in self._frame._device_sessions.values():
                process = session.process
                rc = process.poll() if process is not None else None
                if session.resource_owned and (process is None or rc is not None):
                    session.cancel_event.set()
                    # 父进程退出后，直连 helper 与端口清理仍可能活动；进程键保留到服务收口。
                    if self._frame._scrcpy_service.is_active(session.key):
                        if process is not None:
                            session.state = "stopping"
                        continue
                    self._finish_session(session, stopped=session.stop_requested or rc == 0)
                    if rc is not None and rc != 0:
                        # 主动终止也可返回非零；资源已释放时只保留退出码诊断。
                        level = "DEBUG" if session.stop_requested else "WARNING"
                        self._frame._log(level, f"scrcpy exited with code {rc}")
            self._refresh_sessions()
            return
        processes = getattr(self._frame, "_processes", {})
        if processes:
            for device, process in tuple(processes.items()):
                rc = process.poll()
                if rc is not None:
                    del processes[device]
                    if rc != 0:
                        self._frame._log("WARNING", f"scrcpy exited with code {rc}")
            self._frame._process = next(iter(processes.values()), None)
            self._frame._active_device = next(iter(processes), None)
            self._frame._session_devices = tuple(processes)
            if processes:
                return
            self._frame._watchdog.stop()
            self._frame._set_running(False)
            self._frame._update_status("Disconnected", None)
            return
        if not self._frame._process:
            self._frame._watchdog.stop()
            return
        rc = self._frame._process.poll()
        if rc is not None:
            self._frame._watchdog.stop()
            self._frame._process = None
            self._frame._active_device = None
            self._frame._session_devices = ()
            self._frame._status_device_info = ""
            self._frame._set_running(False)
            self._frame._update_status("Disconnected", None)
            if rc != 0:
                self._frame._log("WARNING", f"scrcpy exited with code {rc}")

    def _stop_scrcpy(self):
        if hasattr(self._frame, "_device_sessions"):
            self._stop_all_sessions()
            return
        if getattr(self._frame, "_session_state", None) == self._frame._SESSION_STOPPING:
            return
        if self._frame._launch_worker:
            self._frame._request_launch_worker_interruption_once(self._frame._launch_worker)
            if not self._frame._process:
                self._frame._set_session_state(self._frame._SESSION_STOPPING)
                self._frame._update_status("Stopping...", None)
                return
        if not self._frame._process:
            return
        stop_claim = self._frame._claim_scrcpy_stop()
        if stop_claim is None:
            return
        self._frame._watchdog.stop()
        self._frame._set_session_state(self._frame._SESSION_STOPPING)
        self._frame._update_status("Stopping...", None)
        scrcpy_service = self._frame._scrcpy_service
        process_keys = self._frame._scrcpy_process_keys()

        def _do_stop():
            stopped = False
            try:
                deadline = time.monotonic() + 2
                stop_error = None
                for key in process_keys:
                    try:
                        timeout = (
                            2 if len(process_keys) == 1 else max(0, deadline - time.monotonic())
                        )
                        scrcpy_service.stop(key, timeout=timeout)
                    except Exception as exc:
                        stop_error = exc
                if stop_error is not None:
                    raise stop_error
                stopped = not any(scrcpy_service.is_active(key) for key in process_keys)
                if not stopped:
                    self._frame._release_scrcpy_stop_claim(stop_claim)
            except Exception as exc:
                self._frame._release_scrcpy_stop_claim(stop_claim)
                self._frame._log("ERROR", f"stop failed: {type(exc).__name__}")
            try:
                self._frame._stop_completed_requested.emit(stopped)
            except RuntimeError:
                # 窗口已经开始销毁时不再回写控件状态，关闭监督器继续负责资源清理。
                pass

        try:
            threading.Thread(target=_do_stop, daemon=True).start()
        except Exception:
            self._frame._release_scrcpy_stop_claim(stop_claim)
            self._frame._on_stop_completed(False)

    def _on_stop_completed(self, stopped: bool):
        """在 GUI 线程收口停止结果，并避免旧进程尚未退出时提前允许再次启动。"""

        if getattr(self._frame, "_closing", False):
            return
        if hasattr(self._frame, "_device_sessions"):
            # 旧单进程入口的结果未携带会话身份，不能修改逐台会话。
            return
        if stopped:
            self._frame._process = None
            self._frame._processes = {}
            self._frame._session_devices = ()
            self._frame._active_device = None
            self._frame._status_device_info = ""
            self._frame._set_running(False)
            self._frame._update_status("Idle", None)
            self._frame._log("INFO", "scrcpy stopped")
            return

        process = getattr(self._frame, "_process", None)
        processes = getattr(self._frame, "_processes", {})
        if processes:
            processes = {device: proc for device, proc in processes.items() if proc.poll() is None}
            self._frame._processes = processes
            self._frame._process = process = next(iter(processes.values()), None)
            self._frame._active_device = next(iter(processes), None)
            self._frame._session_devices = tuple(processes)
        try:
            process_alive = process is not None and process.poll() is None
        except (AttributeError, OSError):
            process_alive = process is not None
        if process_alive:
            self._frame._set_running(True)
            self._frame._watchdog.start(500)
        else:
            self._frame._process = None
            self._frame._active_device = None
            self._frame._status_device_info = ""
            self._frame._set_running(False)
        self._frame._update_status("Stop Failed", None)

    def _set_session_state(self, state: str):
        """统一应用 Idle/Starting/Running/Stopping 对应的按钮可用状态。"""

        from gui.panels.remote_panel import RemotePanel

        if state not in {
            RemotePanel._SESSION_IDLE,
            RemotePanel._SESSION_STARTING,
            RemotePanel._SESSION_RUNNING,
            RemotePanel._SESSION_STOPPING,
        }:
            raise ValueError(f"unsupported Remote session state: {state}")
        self._frame._session_state = state
        running = state == RemotePanel._SESSION_RUNNING
        self._frame._running = running

        btn_stop = getattr(self._frame, "btn_stop", None)
        sessions = getattr(self._frame, "_device_sessions", None)
        self._frame._set_button_enabled(
            btn_stop,
            state in {RemotePanel._SESSION_STARTING, RemotePanel._SESSION_RUNNING},
        )
        locked = state != RemotePanel._SESSION_IDLE
        for control in RemotePanel._startup_configuration_controls(self._frame):
            control.setEnabled(not locked)
        if sessions is not None:
            self._refresh_encoding_status()

    def _scrcpy_config(self, exe: str, device: str) -> ScrcpyConfig:
        bridge = self._frame._adb
        if hasattr(type(bridge), "freeze_client"):
            # 即使缓存已知客户端缺失，也由新一轮预检反馈，避免重试后设备行保留旧错误。
            client = bridge.freeze_client()
        else:
            # 旧桥接器只提供路径，缺失时仍在读取启动选项前拒绝。
            client = FrozenAdbClient(bridge.path)
            if not client.path:
                raise ScrcpyClientError()
        values = {key: dial.options[dial.value()][0]
                  for key, dial in self._frame.parameter_dials.items()}
        return ScrcpyConfig(
            exe=exe,
            adb=client.path or "",
            client=client,
            device=device,
            maxsize=values["maxsize"],
            fps=values["fps"],
            bitrate=values["bitrate"],
            codec="auto",
            buffer=values["buffer"],
            orientation=values["orientation"],
            prefer_text=True,
            window_title=self._frame._input_engine.window_title(device),
            fullscreen=self._frame.chk_fullscreen.isChecked(),
            always_on_top=self._frame.chk_aot.isChecked(),
            no_audio=self._frame.chk_noaudio.isChecked(),
            show_touches=self._frame.chk_showtouches.isChecked(),
            stay_awake=self._frame.chk_stayawake.isChecked(),
            turn_screen_off=self._frame.chk_turnscreenoff.isChecked(),
            no_window=self._frame.chk_noplayback.isChecked(),
        )

    def _focus_scrcpy_window(self):
        active_device = getattr(self._frame, "_active_device", None)
        if not active_device:
            return
        title = self._frame._input_engine.window_title(active_device)
        self._focus_window_title(title)

    def _focus_window_title(self, title: str) -> None:
        """按启动时捕获的标题定位窗口，不读取后续可能变化的设备选择。"""
        if self._frame._input_engine.focus_window(title):
            self._frame._log("INFO", "scrcpy window focused for keyboard input")
        else:
            self._frame._log("DEBUG", "scrcpy window focus was not acquired")

    def _stop_launch_worker(self, wait_ms: int = 3000):
        worker = getattr(self._frame, "_launch_worker", None)
        if worker is None:
            return
        self._frame._launch_worker = None
        self._frame._disconnect_launch_worker(worker)
        first_error = None

        def remember_error(exc: Exception) -> None:
            nonlocal first_error
            if first_error is None:
                first_error = exc

        try:
            running = bool(worker.isRunning())
        except Exception as exc:
            remember_error(exc)
            running = True

        if running:
            try:
                self._frame._request_launch_worker_interruption_once(worker)
            except Exception as exc:
                remember_error(exc)
        waited = not running
        if running or isinstance(worker, QThread):
            try:
                waited = bool(worker.wait(wait_ms))
            except Exception as exc:
                remember_error(exc)
                waited = False

        if waited:
            try:
                worker.deleteLater()
            except Exception as exc:
                remember_error(exc)
                self._frame._defer_launch_worker_delete(worker)
        else:
            try:
                if isinstance(worker, QThread):
                    self._frame._retiring_launch_worker = weakref.ref(worker)
                self._frame._defer_launch_worker_delete(worker)
            except Exception as exc:
                remember_error(exc)
                if not any(item is worker for item in self._frame._orphaned_launch_workers):
                    self._frame._orphaned_launch_workers.append(worker)

        if first_error is not None:
            raise first_error

    def _claim_scrcpy_stop(self) -> object | None:
        """原子取得当前 scrcpy 会话的唯一停止所有权。"""

        lock = self._frame._shutdown_lifecycle_lock()
        with lock:
            if getattr(self._frame, "_scrcpy_stop_claim", None) is not None:
                return None
            claim = object()
            self._frame._scrcpy_stop_claim = claim
            return claim

    def _release_scrcpy_stop_claim(self, claim: object) -> bool:
        """仅允许持有者释放自己的停止 token，避免旧会话污染新会话。"""

        lock = self._frame._shutdown_lifecycle_lock()
        with lock:
            if getattr(self._frame, "_scrcpy_stop_claim", None) is not claim:
                return False
            self._frame._scrcpy_stop_claim = None
            return True

    def _reset_scrcpy_stop_claim(self) -> None:
        """在新 scrcpy 进程成功启动后开放该会话的第一次停止请求。"""

        lock = self._frame._shutdown_lifecycle_lock()
        with lock:
            self._frame._scrcpy_stop_claim = None
            self._frame._scrcpy_stop_requested_keys = set()

    def _request_scrcpy_stop_once(self, service=None, process_key: str | None = None) -> bool:
        """为一个 scrcpy 会话只发送一次异步停止请求。"""

        resolved_service = service or getattr(self._frame, "_scrcpy_service", None)
        resolved_keys = (process_key,) if process_key else self._frame._scrcpy_process_keys()
        if resolved_service is None or not any(resolved_keys):
            return False
        stop_claim = self._frame._claim_scrcpy_stop()
        if stop_claim is None:
            return False
        first_error = None
        retry = False
        requested_keys = getattr(self._frame, "_scrcpy_stop_requested_keys", None)
        if requested_keys is None:
            requested_keys = set()
            self._frame._scrcpy_stop_requested_keys = requested_keys
        with self._frame._shutdown_lifecycle_lock():
            stopping_keys = self._stopping_keys.copy()
        for key in resolved_keys:
            if key in requested_keys or key in stopping_keys:
                continue
            try:
                requested = resolved_service.request_stop(key)
                if requested is False and resolved_service.is_active(key):
                    retry = True
                else:
                    requested_keys.add(key)
            except Exception as exc:
                retry = True
                if first_error is None:
                    first_error = exc
        if retry:
            self._frame._release_scrcpy_stop_claim(stop_claim)
        if first_error is not None:
            raise first_error
        return True

    def _request_launch_worker_interruption_once(self, worker) -> bool:
        """同一启动 worker 在多条关闭路径中只接收一次中断请求。"""

        if worker is None:
            return False
        lock = self._frame._shutdown_lifecycle_lock()
        with lock:
            if getattr(self._frame, "_interrupted_launch_worker", None) is worker:
                return False
            self._frame._interrupted_launch_worker = worker
        try:
            worker.requestInterruption()
        except Exception:
            with lock:
                if getattr(self._frame, "_interrupted_launch_worker", None) is worker:
                    self._frame._interrupted_launch_worker = None
            raise
        return True
