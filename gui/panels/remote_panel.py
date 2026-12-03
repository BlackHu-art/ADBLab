"""提供 scrcpy 投屏启动、快捷按键和 Remote 输入控制面板。"""

import os  # noqa: F401  测试通过 remote_panel 命名空间补丁 os.path.isfile。
import re
import threading
import time
import weakref
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from typing import TYPE_CHECKING, cast
from uuid import uuid4

from PySide6.QtCore import QCoreApplication, Qt, QThread, QTimer, Signal, Slot
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (  # noqa: F401  测试补丁 remote_panel 的 QWidget.closeEvent。
    QComboBox,
    QLabel,
    QPushButton,
    QScrollArea,
    QWidget,
)
from qfluentwidgets import BodyLabel, InfoBadge, InfoLevel
from shiboken6 import isValid

from core.adb_bridge import ADBBridge
from core.settings_manager import AppSettings
from gui.i18n import tr
from gui.panels.base_panel import BasePanel
from gui.panels.remote_panel_form import RemotePanelForm
from gui.panels.remote_panel_input import RemotePanelInput
from gui.panels.remote_panel_ios import IOSMirrors
from gui.panels.remote_panel_scrcpy import RemoteDeviceSession, RemotePanelScrcpy
from gui.session_tasks import SessionTaskSnapshot
from gui.widgets.collapsible_tools import ContentReveal
from gui.widgets.device_context_bar import DeviceRowOperation
from services.remote import RemoteControlService, RemoteInputEngine, ScrcpyConfig, ScrcpyService
from services.remote.types import ScrcpyToolError

if TYPE_CHECKING:
    from gui.widgets.category_stack import AdaptiveCategoryStack
    from gui.widgets.remote_devices import RemoteDevicesWidget
    from gui.widgets.remote_parameter_dial import RemoteParameterDial


class _RemoteInputShutdown:
    """在 GUI 线程外先终止输入进程解除背压，再等待 producer 并释放会话。"""

    def __init__(
        self,
        *,
        executor: ThreadPoolExecutor | None,
        warmup_threads: tuple[threading.Thread, ...],
        close_input: Callable[[], object] | None,
        has_running_future: Callable[[], bool],
        request_input_stop: Callable[[], object] | None = None,
        force_input_stop: Callable[[float], bool] | None = None,
        input_running: Callable[[], bool] | None = None,
    ) -> None:
        self._executor = executor
        self._warmup_threads = warmup_threads
        self._close_input = close_input
        self._has_running_future = has_running_future
        self._request_input_stop = request_input_stop
        self._force_input_stop = force_input_stop
        self._input_running = input_running
        self._lock = threading.Lock()
        self._run_lock = threading.Lock()
        self._finished = threading.Event()
        self._started = False
        self._thread: threading.Thread | None = None
        self._error: Exception | None = None

    @property
    def has_resources(self) -> bool:
        return (
            self._executor is not None
            or bool(self._warmup_threads)
            or self._close_input is not None
        )

    def _record_error(self, exc: Exception) -> None:
        with self._lock:
            if self._error is None:
                self._error = exc

    def _warmup_running(self) -> bool:
        for thread in self._warmup_threads:
            try:
                if thread.is_alive():
                    return True
            except (AttributeError, RuntimeError):
                continue
        return False

    def _producer_running(self) -> bool:
        return self._has_running_future() or self._warmup_running()

    def _run(self) -> None:
        with self._run_lock:
            if self._finished.is_set():
                return
            if self._request_input_stop is not None:
                try:
                    self._request_input_stop()
                except Exception as exc:
                    self._record_error(exc)
            executor = self._executor
            if executor is not None:
                try:
                    executor.shutdown(wait=True, cancel_futures=True)
                except Exception as exc:
                    self._record_error(exc)
            for warmup_thread in self._warmup_threads:
                if warmup_thread is threading.current_thread():
                    continue
                try:
                    warmup_thread.join()
                except (AttributeError, RuntimeError) as exc:
                    self._record_error(exc)
            close_input = self._close_input
            if close_input is not None:
                try:
                    close_input()
                except Exception as exc:
                    self._record_error(exc)
            self._finished.set()

    def start(self) -> None:
        """幂等启动后台清理；仅在线程无法启动且没有 producer 时同步兜底。"""

        start_error: Exception | None = None
        with self._lock:
            if self._started or self._finished.is_set():
                return
            self._started = True
            try:
                thread = threading.Thread(
                    target=self._run,
                    name="adblab-remote-input-shutdown",
                    daemon=True,
                )
                self._thread = thread
                thread.start()
                return
            except Exception as exc:
                start_error = exc
                self._thread = None
                self._started = False

        # 线程资源耗尽时不能在 GUI 线程等待仍运行的 producer；让 supervisor
        # 保留 residual。没有 producer 时同步收口，维持故障注入场景的清理保证。
        if not self._producer_running():
            self._run()
            with self._lock:
                completion_error = self._error
            if completion_error is not None:
                raise completion_error
        assert start_error is not None
        raise start_error

    def wait(self, timeout: float) -> bool:
        deadline = time.monotonic() + max(0.0, float(timeout))
        while self.is_running():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            if not self._finished.is_set():
                self._finished.wait(remaining)
            else:
                # producer 已退出但进程终止失败时，避免对已置位 Event 忙轮询。
                time.sleep(min(0.01, remaining))
        return True

    def is_running(self) -> bool:
        return not self._finished.is_set() or bool(self._input_running and self._input_running())

    def force_stop(self, timeout: float) -> bool:
        """强停只通知输入进程，发送 future 仍须自行退出并交回等待屏障。"""
        if self._force_input_stop is None:
            return False
        return self._force_input_stop(timeout)

    def error_type(self) -> str:
        with self._lock:
            return type(self._error).__name__ if self._error is not None else ""


class ScrcpyLaunchWorker(QThread):
    """在 GUI 线程之外执行可能阻塞的 scrcpy 启动检查。"""

    launch_ready = Signal(list, str)
    batch_ready = Signal(list)
    plan_ready = Signal(object, object)
    plan_failed = Signal(object, str)
    log_message = Signal(str, str)

    def __init__(
        self, config: ScrcpyConfig | list[ScrcpyConfig], service: ScrcpyService | None = None,
    ):
        super().__init__()
        self.config = config
        self.service = service or ScrcpyService()
        self._queue_lock = threading.Lock()
        self._configs = deque(config if isinstance(config, list) else [config])
        self._cancelled_configs: dict[int, ScrcpyConfig] = {}
        self._accepting = True
        self._cancelled = threading.Event()

    def add_configs(self, configs: list[ScrcpyConfig]) -> bool:
        """在线程仍接收任务时追加配置；调用方负责保留未被接纳的批次。"""
        with self._queue_lock:
            if not self._accepting or self._cancelled.is_set():
                return False
            self._configs.extend(configs)
            return True

    def cancel_config(self, config: ScrcpyConfig) -> None:
        """取消一个配置代次，重试创建的新配置不继承旧代次的取消标记。"""
        with self._queue_lock:
            self._cancelled_configs[id(config)] = config

    def requestInterruption(self) -> None:
        """同时通知准备线程，QThread 结束后仍保留取消证据。"""
        self._cancelled.set()
        super().requestInterruption()

    def _config_cancelled(self, config: ScrcpyConfig) -> bool:
        with self._queue_lock:
            return self._cancelled.is_set() or id(config) in self._cancelled_configs

    def run(self):
        # 唯一协调 QThread 持有整个有界线程池；finished 代表所有准备线程已经退出。
        plans = []
        with ThreadPoolExecutor(max_workers=3, thread_name_prefix="adblab-scrcpy-prepare") as pool:
            pending: dict[Future, ScrcpyConfig] = {}
            while True:
                with self._queue_lock:
                    while self._configs and len(pending) < 3 and not self._cancelled.is_set():
                        config = self._configs.popleft()
                        if id(config) in self._cancelled_configs:
                            continue
                        future = pool.submit(
                            self.service.build_launch_plan, config,
                            cancelled=lambda current=config: self._config_cancelled(current),
                        )
                        pending[future] = config
                    if not pending:
                        self._accepting = False
                        break
                completed, _ = wait(pending, timeout=0.05, return_when=FIRST_COMPLETED)
                for future in completed:
                    config = pending.pop(future)
                    try:
                        plan = future.result()
                    except InterruptedError:
                        continue
                    except ScrcpyToolError as exc:
                        if not self._config_cancelled(config):
                            self.plan_failed.emit(config, exc.code)
                            self.log_message.emit("ERROR", str(exc))
                        continue
                    except Exception as exc:
                        if not self._config_cancelled(config):
                            self.plan_failed.emit(config, type(exc).__name__)
                            self.log_message.emit(
                                "ERROR", f"scrcpy preflight failed: {type(exc).__name__}",
                            )
                        continue
                    if self._config_cancelled(config):
                        continue
                    for level, message in plan.messages:
                        self.log_message.emit(level, message)
                    self.plan_ready.emit(config, plan)
                    plans.append((config, plan.args, plan.device_info))
        # 旧信号仅供兼容消费者使用；正式面板只连接逐台信号，避免重复启动。
        if not self._cancelled.is_set():
            if isinstance(self.config, list):
                self.batch_ready.emit(plans)
            elif plans:
                self.launch_ready.emit(plans[0][1], plans[0][2])

class RemotePanel(BasePanel):
    """管理 scrcpy 会话、串行 Remote 输入队列和相关界面状态。"""

    _orphaned_launch_workers: list[ScrcpyLaunchWorker] = []
    _launch_worker_reaper_states: dict[int, dict[str, object]] = {}
    _launch_worker_reaper_lock = threading.RLock()
    _LAUNCH_WORKER_DELETE_RETRY_LIMIT = 3
    _LAUNCH_WORKER_DELETE_RETRY_MS = 1
    _status_update_requested = Signal(str, object)
    _feedback_received = Signal(str, str)
    _remote_queue_status_requested = Signal(int, int, str)
    _stop_completed_requested = Signal(bool)
    _device_stop_completed_requested = Signal(str, object, bool)
    _scrcpy_output_requested = Signal(object, str)
    workspace_target_lock_changed = Signal(bool)
    device_selection_requested = Signal()
    device_targets_requested = Signal(list)
    device_operations_changed = Signal()
    _SESSION_IDLE = "idle"
    _SESSION_STARTING = "starting"
    _SESSION_RUNNING = "running"
    _SESSION_STOPPING = "stopping"
    # 页头控件由 RemotePanelForm 通过 _frame 注入；此处声明类型供 pyright 与
    # 状态刷新方法稳定引用（视觉重设计新增，不影响任何既有契约）。
    remote_title: BodyLabel
    remote_subtitle: BodyLabel
    remote_status_badge: InfoBadge
    panel_header: QWidget
    _android_settings_row: QWidget
    _mirror_diagnostic_reveal: ContentReveal
    category_stack: "AdaptiveCategoryStack"
    _remote_section_groups: list[QWidget]
    _IGNORED_SCRCPY_LOG_PATTERNS = (
        "Could not inject char u+",
        "libpng warning: iCCP: known incorrect sRGB profile",
    )

    _PRESETS = {
        0: {"maxsize": "1024", "fps": "30", "bitrate": "4", "buffer": "50"},
        1: {"maxsize": "1280", "fps": "30", "bitrate": "8", "buffer": "20"},
        2: {"maxsize": "1920", "fps": "60", "bitrate": "12", "buffer": "50"},
        3: {"maxsize": "720p", "fps": "24", "bitrate": "2", "buffer": "0"},
    }

    _PRESET_NAMES = ["Smooth", "Balanced", "Quality", "Low Latency"]
    _MANUAL_PRESET = "Custom"

    _SIZES = ["1024", "1280", "1920", "480p", "720p", "1080p", "Default"]
    _FPS = ["24", "30", "60", "120"]
    _BUFFERS = ["0", "10", "20", "30", "50", "100", "150", "200"]
    _BITRATES = ["2", "4", "6", "8", "12", "16", "24", "32"]
    _ORIENTATIONS = ["0", "90", "180", "270"]
    # 表单控件由 RemotePanelForm 控制器创建，此处提供类级类型声明供跨控制器解析。
    btn_stop: QPushButton
    preset: QComboBox
    codec: QLabel
    parameter_dials: dict[str, "RemoteParameterDial"]
    _status_label: QLabel
    _mirror_diagnostic_label: BodyLabel
    btn_mirror_diagnostics: QPushButton
    chk_noplayback: QPushButton
    _mirror_hint: BodyLabel
    device_list: "RemoteDevicesWidget"

    def __init__(self, panel, parent=None):
        super().__init__(panel, parent)
        self._workspace_device_id = ""
        self._workspace_device_connected: bool | None = None
        self._target_devices: tuple[str, ...] | None = None
        self._connected_remote_devices: frozenset[str] | None = None
        self._device_list_context: tuple[
            Sequence[str], Sequence[str], Mapping[str, Mapping[str, object]], Mapping[str, str]
        ] | None = None
        self._discovery_state = "ready"
        self._ios_mirrors = IOSMirrors(self)
        self._ios_mirrors.changed.connect(self._refresh_ios_mirrors)
        self._session_devices: tuple[str, ...] = ()
        self._session_process_keys: tuple[str, ...] = ()
        self._processes: dict[str, object] = {}
        self._scrcpy_threads: list[threading.Thread] = []
        self._device_selected = True
        self._device_admission_revision = 0
        self.device_operations_changed.connect(self._sync_device_list)
        self._form_controller = RemotePanelForm(self)
        self._scrcpy_controller = RemotePanelScrcpy(self)
        self._input_controller = RemotePanelInput(self)
        self._process = None
        self._running = False
        self._session_state = self._SESSION_IDLE
        self._session_task_key = f"session:remote:{uuid4().hex}"
        self._session_task_revision = 0
        self._session_task_owned = False
        self._session_task_members: dict[str, RemoteDeviceSession] = {}
        self._session_task_labels: dict[str, str] = {}
        self._session_task_input_futures: set[Future] = set()
        self._session_probe_check: Future | None = None
        self._retiring_launch_worker: weakref.ReferenceType[QThread] | None = None
        self._watchdog = QTimer(self)
        self._watchdog.timeout.connect(self._poll_process)
        self._settings = AppSettings.instance()
        self._adb = ADBBridge()
        self._scrcpy_service = ScrcpyService()
        self._remote_control = RemoteControlService(self._adb)
        self._input_engine = RemoteInputEngine()
        self._loading = True
        self._closing = False
        self._launch_worker = None
        self._process_key = f"scrcpy_{id(self)}"
        self._active_device = None
        self._remote_executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="adblab-remote"
        )
        self._remote_futures: set[Future] = set()
        self._remote_futures_lock = threading.Lock()
        self._warmup_threads: set[threading.Thread] = set()
        self._warmup_threads_lock = threading.Lock()
        self._remote_input_closing = False
        self._remote_input_shutdown: _RemoteInputShutdown | None = None
        self._remote_submitted = 0
        self._remote_completed = 0
        self._remote_sent = 0
        self._remote_failed = 0
        self._session_config = None
        self._status_device_info = ""
        self._allocated_record_paths = set()
        self._shutdown_request_lock = threading.Lock()
        self._scrcpy_stop_claim = None
        self._interrupted_launch_worker = None
        self._status_update_requested.connect(self._update_status)
        self._remote_queue_status_requested.connect(self._update_remote_queue_status)
        self._stop_completed_requested.connect(self._on_stop_completed)
        self._device_stop_completed_requested.connect(self._on_device_stop_completed)
        self._scrcpy_output_requested.connect(self._on_scrcpy_output)

    # ── 信号与快捷键 ────────────────────────────────────────────────────

    def connect_signals(self):
        self.btn_stop.clicked.connect(self._stop_all_mirrors)
        self.preset.currentIndexChanged.connect(self._on_preset_changed)
        # 任一参数变化后切换为自定义配置。
        for dial in self.parameter_dials.values():
            dial.valueChanged.connect(self._on_custom_setting_changed)
        # 协调器本身隐藏；快捷键归属可见页面，随页面显隐和销毁自动停止响应。
        QShortcut(QKeySequence("Ctrl+Return"), self.category_stack).activated.connect(
            self._start_scrcpy
        )
        QShortcut(QKeySequence("Ctrl+Shift+Return"), self.category_stack).activated.connect(
            self._stop_all_mirrors
        )
        # 启动时应用已加载预设；此时仍处于 loading 状态，不会重复保存。
        idx = self.preset.currentIndex()
        if idx in self._PRESETS:
            self._on_preset_changed(idx)
        self._loading = False

    # ── 运行态与状态方法 ────────────────────────────────────────────────

    def _update_action_states(self) -> None:
        self._refresh_remote_status_badge()
        self._set_session_state(getattr(self, "_session_state", self._SESSION_IDLE))
        if hasattr(self, "device_list") and self._device_list_context is None:
            self._sync_device_list()

    def update_action_states(self) -> None:
        """供设备选择协调层刷新 Remote Start 的可用状态。"""

        self._update_action_states()

    @property
    def selected_devices(self) -> list[str]:
        """返回当前已选且在线目标；镜像进程另存启动时的归属快照。"""

        targets = getattr(self, "_target_devices", None)
        if targets is not None:
            return list(targets)
        workspace_device = str(getattr(self, "_workspace_device_id", "") or "")
        if workspace_device:
            connected = getattr(self, "_workspace_device_connected", None)
            if connected is False or not getattr(self, "_device_selected", True):
                return []
            return [workspace_device]
        return list(super().selected_devices)

    def _can_operate_device(self) -> bool:
        """新启动与遥控输入共用准入；停止既有资源不受当前选择限制。"""
        return not getattr(self, "_closing", False) and bool(self.selected_devices)

    def set_target_devices(self, devices: list[str]) -> None:
        """接收主窗口的在线选择快照；变更撤销待发请求，但不改向既有镜像。"""
        targets = tuple(dict.fromkeys(
            str(device).strip() for device in devices if str(device).strip()
        ))
        if targets != getattr(self, "_target_devices", None):
            self._last_mirror_status = ""
            self._invalidate_device_admission()
        self._target_devices = targets
        self._update_action_states()

    def set_connected_devices(self, devices: list[str]) -> None:
        """接收完整在线快照，使投屏侧栏准入独立于主窗口勾选。"""
        self._input_controller._set_connected_devices(devices)
        dock = getattr(self, "_dock_controller", None)
        if dock is not None:
            dock.tick()

    def set_device_list_context(
        self, connected: Sequence[str], selected: Sequence[str],
        metadata: Mapping[str, Mapping[str, object]], labels: Mapping[str, str], *,
        discovery_state: str = "ready",
    ) -> None:
        """显示主窗口已缓存的设备资料，操作目标仍由选择协调器统一确认。"""
        self._device_list_context = (connected, selected, metadata, labels)
        self._discovery_state = discovery_state
        self._sync_device_list()

    def set_ios_devices(
        self, records: Mapping[str, Mapping[str, str]], discovery_state: str,
    ) -> None:
        """接收独立的 USB 苹果设备快照，原始标识仅由其采集后端使用。"""
        if not self._closing:
            self._ios_mirrors.set_devices(records, discovery_state)

    def _refresh_ios_mirrors(self) -> None:
        if not self._closing:
            self._refresh_remote_status_badge()
            projection = getattr(self, "_device_operations_projection", None)
            self._refresh_mirror_presentation()
            if projection == getattr(self, "_device_operations_projection", None):
                self._sync_device_list()

    @property
    def ios_selection(self) -> tuple[str, ...]:
        """返回已确认的苹果投屏目标，供设备概览投影同一份勾选。"""
        return self._ios_mirrors.selection

    def set_ios_selection(self, devices: list[str]) -> None:
        """只接受已信任的在线 USB 设备，两页共用镜像会话的选择锁。"""
        ios = self._ios_mirrors
        if self._closing or self.is_mirror_selection_locked() or ios.discovery != "ready":
            return
        selected = tuple(dict.fromkeys(device for device in devices if ios.admitted(device)))
        if ios.selection != selected:
            ios.selection = selected
            self._refresh_ios_mirrors()

    def _select_mirror_devices(self, devices: list[str]) -> None:
        """分别提交苹果镜像目标和 Android 操作目标，避免混入 ADB 命令。"""
        ios = self._ios_mirrors
        if self.is_mirror_selection_locked() or self._closing:
            return
        android = [device for device in devices if device not in ios.records]
        if android != self.selected_devices:
            self.device_targets_requested.emit(android)
        self.set_ios_selection(devices)

    def _sync_device_list(self) -> None:
        if not hasattr(self, "device_list"):
            return
        context = self._device_list_context
        if context is None:
            selected = self.selected_devices
            connected = self._connected_remote_devices
            context = (sorted(connected) if connected is not None else selected, selected, {}, {})
        connected, selected, metadata, labels = context
        ios = self._ios_mirrors
        # 已勾选的平台优先；无勾选时按在线设备显示，空列表仍可预先配置 Android。
        has_ios = bool(ios.records or ios.active_processes())
        android_online = bool(connected) and self._discovery_state == "ready"
        android_available = android_online or self._session_state != self._SESSION_IDLE
        show_android = (not has_ios or (bool(selected) and android_online)
                        or (not ios.selection and android_available))
        self._android_settings_row.setVisible(show_android)
        self.device_list.set_context(
            [*connected, *ios.records], [*selected, *ios.selection], {**metadata, **ios.metadata()},
            {**labels, **ios.labels()}, self.device_operations(),
            locked=self.is_mirror_selection_locked(),
            discovery_state=self._discovery_state,
            unavailable={d for d in ios.records if not ios.admitted(d)},
            ios_discovery=ios.discovery,
        )

    def locate_device(self, device: str | None = None) -> bool:
        """任务返回定位原设备；空目标快捷键聚焦首台可勾选设备，无可选行时回到列表开头。"""
        if device:
            return self.device_list.locate_device(device)
        target = self.device_list.selection_focus_target()
        target.setFocus(Qt.FocusReason.OtherFocusReason)
        anchor = self.device_list.count_label if target is self.device_list else target
        scroll = anchor.parentWidget()
        while scroll is not None:
            if isinstance(scroll, QScrollArea):
                scroll.ensureWidgetVisible(anchor)
                break
            scroll = scroll.parentWidget()
        return True

    def _close_remote_views(self) -> None:
        """GUI 关闭屏障先收回工具窗，计时器与输入同步停止接纳。"""
        dock = getattr(self, "_dock_controller", None)
        if dock is not None and isValid(dock):
            dock.close()

    def refresh_responsive_metrics(self) -> bool:
        """复合控件也参与宿主的统一字体刷新，挂载后恢复其内容宽度下限。"""
        widgets = tuple(widget for _row, items in self._responsive_row_owners for widget in items)
        previous = tuple(widget.minimumWidth() for widget in widgets)
        self._form_controller.refresh_control_metrics()
        changed = super().refresh_responsive_metrics()
        self._form_controller.refresh_settings_summary()
        return changed or previous != tuple(widget.minimumWidth() for widget in widgets)

    def get_remote_session_devices(self) -> list[str]:
        """返回正在预检或运行的镜像批次设备，不受当前复选变化影响。"""
        devices: list[str] = list(getattr(self, "_session_devices", ()))
        ios = getattr(self, "_ios_mirrors", None)
        if ios is not None:
            devices.extend(device for device, s in ios.sessions.items() if s.process is not None)
        return devices

    def _scrcpy_process_keys(self) -> tuple[str, ...]:
        """关闭路径只使用启动时分配的进程键，兼容单设备旧入口。"""
        return getattr(self, "_session_process_keys", ()) or (getattr(self, "_process_key", ""),)

    def _invalidate_device_admission(self) -> None:
        """撤销尚未执行的输入与预检，重新勾选也不恢复旧请求。"""
        self._device_admission_revision = getattr(self, "_device_admission_revision", 0) + 1
        worker = getattr(self, "_launch_worker", None)
        if worker is not None:
            self._request_launch_worker_interruption_once(worker)
        for session in getattr(self, "_device_sessions", {}).values():
            if session.state == "preparing":
                session.cancel_event.set()
                session.state = "stopped"
        self._pending_launch_configs = []

    def set_device_selected(self, selected: bool) -> None:
        """由主窗口投影固定会话设备是否在当前全局操作目标中。"""
        selected = bool(selected)
        if not selected and getattr(self, "_device_selected", True):
            self._invalidate_device_admission()
        self._device_selected = selected
        self._update_action_states()

    def set_workspace_device(
        self,
        device_id: str,
        *,
        connected: bool | None = None,
    ) -> str:
        """设置 Remote 会话目标；运行期间保持启动时设备，避免中途改向。"""

        requested = str(device_id).strip()
        active_device = str(getattr(self, "_active_device", "") or "")
        if active_device and requested != active_device:
            self._workspace_device_id = active_device
        else:
            self._workspace_device_id = active_device or requested
            if (
                connected is False
                and getattr(self, "_workspace_device_connected", None) is not False
            ):
                self._invalidate_device_admission()
            self._workspace_device_connected = connected
        self._update_action_states()
        return self._workspace_device_id

    # ── 卡片化页头与分区视觉 ─────────────────────────────────────────────

    def _apply_remote_header_style(self) -> None:
        """按当前主题刷新页头徽标颜色。"""

        if not hasattr(self, "remote_title"):
            return
        self._refresh_remote_status_badge()

    def _refresh_remote_status_badge(self) -> None:
        """按当前在线目标数量刷新可启动状态和广播范围。"""

        if not hasattr(self, "remote_status_badge"):
            return
        ios = self._ios_mirrors
        ios_count = sum(ios.admitted(device) for device in ios.selection)
        if (
            not ios_count and getattr(self, "_target_devices", None) is None
            and getattr(self, "_workspace_device_id", "")
            and getattr(self, "_workspace_device_connected", None) is False
        ):
            self.remote_status_badge.setText(tr("设备离线"))
            self.remote_status_badge.setLevel(InfoLevel.WARNING)
            description = tr("当前远程会话设备已离线，停止会话后可重新选择")
            self.remote_status_badge.setToolTip(description)
            self.remote_status_badge.setAccessibleDescription(description)
            return
        count = len(self.selected_devices) + ios_count
        if count:
            text, level = tr("可启动"), InfoLevel.SUCCESS
            description = (tr("启动当前勾选中尚未运行的设备（Ctrl+Enter）") if ios_count
                           else tr("远程控制作用于全部已选设备"))
        else:
            text, level = tr("未选择"), InfoLevel.INFOAMTION
            description = tr("请先选择设备再使用远程控制")
        self.remote_status_badge.setText(text)
        self.remote_status_badge.setLevel(level)
        self.remote_status_badge.setToolTip(description)
        self.remote_status_badge.setAccessibleDescription(description)

    def _on_theme_changed_remote(self, _name: str) -> None:
        """主题切换时重建页头样式（分区 Card 自动跟随主题）。"""

        self._apply_remote_header_style()

    def _set_running(self, running: bool):
        RemotePanel._set_session_state(
            self,
            RemotePanel._SESSION_RUNNING if running else RemotePanel._SESSION_IDLE,
        )

    # ── 状态指示 ────────────────────────────────────────────────────────

    def _update_status(self, text: str, color: str | None):
        if hasattr(self, "device_list"):
            self._last_mirror_status = text
            self._refresh_mirror_presentation()
            return
        # 字重只在缺失时补写：轮询每 500ms 调用一次，重复设置样式表会触发全量样式重算。
        if self._status_label.styleSheet() != "font-weight: bold;":
            self._status_label.setStyleSheet("font-weight: bold;")
        del color
        localized = {
            "Checking...": tr("正在检查…"),
            "Error": tr("错误"),
            "Running": tr("运行中"),
            "Connecting": tr("连接中"),
            "Idle": tr("空闲"),
            "Disconnected": tr("已断开"),
            "Stopping...": tr("正在停止…"),
            "Stop Failed": tr("停止失败"),
        }.get(text, text)
        status = tr("状态：{localized}").format(localized=localized)
        self._status_label.setText(status)
        device_info = str(getattr(self, "_status_device_info", "") or "").strip()
        details = (
            tr("{status}\n设备：{device_info}").format(status=status, device_info=device_info)
            if device_info else status
        )
        self._status_label.setToolTip(details)
        self._status_label.setAccessibleDescription(details)

    def _mirror_device_name(self, device: str) -> str:
        """复用设备栏缓存的展示名称，禁止为界面刷新执行查询或暴露设备身份。"""
        if hasattr(self, "device_list"):
            row = self.device_list.rows.get(device)
            if row is not None and row.accessibleName():
                return row.accessibleName()
        bar = getattr(self.panel.window(), "_global_device_bar", None)
        name = bar.device_display_name(device) if bar is not None else ""
        return name if name and device.casefold() not in name.casefold() else tr("Android 设备")

    def is_mirror_selection_locked(self) -> bool:
        """准备请求未提交或全停未排空时锁定手动选择，发现变更仍由既有准入撤销。"""
        ios = getattr(self, "_ios_mirrors", None)
        return bool(
            (ios is not None and ios.stopping_all) or getattr(self, "_stop_all_pending", False)
            or getattr(self, "_session_state", self._SESSION_IDLE) == self._SESSION_STOPPING
            or any(session.state == "preparing" for session in
                   getattr(self, "_device_sessions", {}).values())
        )

    @staticmethod
    def _mirror_failure_reason(error_type: str) -> str:
        """只暴露可操作的分类，原始进程输出与设备身份仍由诊断日志遮蔽。"""
        return {
            "StopFailed": tr("进程或清理资源尚未退出"),
            "FileNotFoundError": tr("未找到可用的运行工具"),
            "PermissionError": tr("运行工具访问被拒绝"),
            "TimeoutError": tr("准备或连接超时"),
        }.get(error_type, tr("镜像启动或连接未完成"))

    def device_operations(self) -> dict[str, DeviceRowOperation]:
        """给共享设备列表返回独立会话快照，停止归属不受在线选择变化影响。"""
        operations = {}
        locked = self.is_mirror_selection_locked()
        closing = bool(getattr(self, "_closing", False))
        selected = set(self.selected_devices)
        stopping = self._session_state == self._SESSION_STOPPING
        for device, session in getattr(self, "_device_sessions", {}).items():
            active = session.resource_owned or session.state == "preparing"
            failed_stop = session.resource_owned and session.error_type == "StopFailed"
            status = tr("停止失败") if failed_stop else {
                "preparing": tr("准备中"), "connecting": tr("连接中"),
                "ready": tr("录制中") if session.config.no_window else tr("镜像中"),
                "failed": tr("失败"), "stopped": tr("已停止"),
                "stopping": tr("正在停止…"),
            }.get(session.state, tr("待启动"))
            enabled = not closing and not stopping and not session.stop_inflight
            enabled = enabled and (active or (device in selected and not locked))
            detail = self._mirror_failure_reason(session.error_type) if (
                failed_stop or session.state == "failed"
            ) else ""
            if not active and device not in selected:
                detail = (tr("请先勾选在线设备，再重试") if session.state == "failed"
                          else tr("请先勾选这台设备"))
            if active:
                action, text = "stop", tr("停止")
            elif session.state == "failed":
                action, text = "retry", tr("重试")
            else:
                action, text = "start", tr("启动投屏")
            operations[device] = DeviceRowOperation(
                status=status, action=action, action_text=text,
                enabled=enabled, retain=active, detail=detail,
            )
        if hasattr(self, "_ios_mirrors"):
            operations.update(self._ios_mirrors.operations(locked=locked, closing=closing))
        return operations

    def task_snapshot(self) -> SessionTaskSnapshot | None:
        """保守投影整个镜像批次；准备取消或父进程结束不替代真实资源排空。"""
        sessions = tuple(getattr(self, "_device_sessions", {}).values())
        retiring = self._retiring_launch_worker
        worker_owned = self._launch_worker is not None or (
            retiring is not None and retiring() in self._orphaned_launch_workers
        )
        session_owned = any(item.resource_owned or item.state == "preparing" for item in sessions)
        # 进程键由原停止和退出回调在确认清理后撤销；不能在任务展示中再 poll 进程。
        process_owned = bool(self._session_process_keys)
        thread_owned = any(thread.is_alive() for thread in self._scrcpy_threads)
        with self._warmup_threads_lock:
            thread_owned = thread_owned or any(thread.is_alive() for thread in self._warmup_threads)
        with self._remote_futures_lock:
            input_owned = any(not future.done() for future in self._session_task_input_futures)
        probe_owned = self._encoder_probe_owned()
        owned = bool(worker_owned or session_owned or process_owned or thread_owned
                     or input_owned or probe_owned or getattr(self, "_pending_launch_configs", ()))
        if owned and not self._session_task_owned:
            self._session_task_revision += 1
            self._session_task_members = {}
            self._session_task_labels = {}
        if owned:
            for session in sessions:
                if session.resource_owned or session.state == "preparing":
                    device = session.config.device
                    self._session_task_members[device] = session
                    if device not in self._session_task_labels:
                        bar = getattr(self.window(), "_global_device_bar", None)
                        label = bar.device_label(device) if bar is not None else ""
                        self._session_task_labels[device] = label or tr("设备 {count}").format(
                            count=len(self._session_task_labels) + 1,
                        )
        self._session_task_owned = owned
        if self._session_task_revision == 0:
            return None
        failed = any(
            item.state == "failed" or item.resource_owned and item.error_type == "StopFailed"
            for item in self._session_task_members.values()
        )
        if failed:
            state = "failed"
        elif not owned:
            state = "cancelled"
        elif self._closing or self._session_state == self._SESSION_STOPPING or any(
            item.stop_requested and (item.resource_owned or item.state == "preparing")
            for item in self._session_task_members.values()
        ):
            state = "stopping"
        elif worker_owned and not any(item.resource_owned for item in sessions):
            state = "starting"
        elif session_owned or process_owned:
            state = "running"
        else:
            state = "stopping"
        detail = {
            "starting": tr("正在准备镜像批次"),
            "running": tr("镜像批次运行中"),
            "stopping": tr("正在停止镜像并等待批次资源释放"),
            "failed": tr("镜像或资源清理失败，请返回来源查看原因"),
            "cancelled": tr("镜像批次已停止"),
        }[state]
        # 就绪只由原进程输出回调确认；reader 存活属于资源义务，不代表仍在启动。
        # StopFailed 可被 watchdog 改写为 stopping；未重新停止时仍只是待重试残留。
        member_busy = any(
            item.state == "preparing" or item.resource_owned and (
                item.stop_inflight
                or item.state in {"connecting", "stopping"} and item.error_type != "StopFailed"
            )
            for item in sessions
        )
        busy = bool(owned and (
            worker_owned or member_busy or probe_owned
            or getattr(self, "_pending_launch_configs", ())
            or self._closing or self._session_state == self._SESSION_STOPPING
            or not session_owned and not process_owned
        ))
        labels = tuple(self._session_task_labels.values())
        button = getattr(self, "btn_stop", None)
        enabled = bool(owned and not self._closing and button is not None and button.isEnabled())
        return SessionTaskSnapshot(
            self._session_task_key, str(self._session_task_revision), "remote", state,
            owned, enabled, labels, detail, busy=busy,
        )

    def _encoder_probe_owned(self) -> bool:
        """只读取服务的内存登记；不触碰进程、客户端及其清理锁。"""
        reader = getattr(self._scrcpy_service, "encoder_probes_owned", None)
        return callable(reader) and reader() is True

    def task_snapshots(self) -> tuple[SessionTaskSnapshot, ...]:
        """逐台展示原会话；准备、reader 和输入排空仍计入原设备的资源义务。"""
        batch = self.task_snapshot()
        probe_reader = getattr(self._scrcpy_service, "encoder_probe_devices_owned", None)
        probe_devices = probe_reader() if callable(probe_reader) else frozenset()
        snapshots = []
        for device, session in getattr(self, "_device_sessions", {}).items():
            if not session.task_label:
                bar = getattr(self.window(), "_global_device_bar", None)
                label = self._session_task_labels.get(device) or (
                    bar.device_label(device) if bar is not None else ""
                )
                session.task_label = label or tr("设备 {count}").format(count=len(snapshots) + 1)
            session.task_workers[:] = [
                reference for reference in session.task_workers
                if (worker := reference()) is not None and (
                    worker is self._launch_worker or worker in self._orphaned_launch_workers
                )
            ]
            session.task_threads[:] = [
                thread for thread in session.task_threads if thread.is_alive()
            ]
            with self._remote_futures_lock:
                input_owned = any(not future.done() for future in session.task_futures)
            probe_owned = device in probe_devices
            owned = bool(
                session.resource_owned or session.state == "preparing" or session.task_workers
                or session.task_threads or input_owned or probe_owned
            )
            failed = session.state == "failed" or (
                session.resource_owned and session.error_type == "StopFailed"
            )
            if failed:
                state = "failed"
            elif not owned:
                state = "cancelled"
            elif (self._closing or session.stop_requested or session.state == "stopping"
                  or getattr(self, "_stop_all_pending", False)):
                state = "stopping"
            elif session.state in {"preparing", "connecting"}:
                state = "starting"
            elif session.resource_owned:
                state = "running"
            else:
                state = "stopping"
            detail = {
                "starting": tr("准备中") if session.state == "preparing" else tr("连接中"),
                "running": tr("录制中") if session.config.no_window else tr("镜像中"),
                "stopping": tr("正在停止镜像并等待批次资源释放"),
                "failed": self._mirror_failure_reason(session.error_type),
                "cancelled": tr("已停止"),
            }[state]
            enabled = bool(
                not self._closing and not getattr(self, "_stop_all_pending", False)
                and not session.stop_inflight
                and (session.resource_owned or session.state == "preparing")
                and (not session.stop_requested or session.error_type == "StopFailed")
            )
            snapshots.append(SessionTaskSnapshot(
                session.task_key, str(session.task_revision), "remote", state,
                owned, enabled, (session.task_label,), detail,
                busy=owned and (session.stop_inflight or state in {"starting", "stopping"}),
            ))
        # 批次资源尚未排空且无法归属单台时，以收尾任务承接已停止的 Android 行。
        # 单台失败原因及独立的苹果会话仍各自保留。
        if batch is not None and batch.resource_owned and not any(
            snapshot.resource_owned for snapshot in snapshots
        ):
            snapshots = [batch, *(item for item in snapshots if item.state == "failed")]
        if hasattr(self, "_ios_mirrors"):
            snapshots.extend(self._ios_mirrors.snapshots(closing=self._closing))
        return tuple(snapshots)

    def task_device(self, key: str) -> str | None:
        """来源定位只解析现存逐台任务的内部目标，不改变全局选择或会话。"""
        if hasattr(self, "_ios_mirrors"):
            for device, session in self._ios_mirrors.sessions.items():
                if session.key == key:
                    return device
        return next((device for device, session in getattr(self, "_device_sessions", {}).items()
                     if session.task_key == key), None)

    def request_task_snapshot_stop(self, key: str, expected_revision: str) -> bool:
        """按逐台任务身份复核原配置代次，停止动作不作用于其他镜像。"""
        if key == self._session_task_key:
            return self.request_task_stop(expected_revision)
        snapshot = next((item for item in self.task_snapshots() if item.key == key), None)
        device = self.task_device(key)
        if (device is None or snapshot is None or snapshot.revision != expected_revision
                or not snapshot.resource_owned or not snapshot.stop_enabled):
            return False
        if hasattr(self, "_ios_mirrors") and device in self._ios_mirrors.sessions:
            self._ios_mirrors.stop(device)
        else:
            self._stop_device_scrcpy(device)
        return True

    def refresh_task_snapshot(self) -> None:
        """准备线程交还残留后，借原有受监督队列核对释放；同一时间至多一个核对。"""
        if (self._closing or self._remote_input_closing or self._launch_worker is not None
                or not self._encoder_probe_owned() or self._remote_executor is None):
            return
        previous = self._session_probe_check
        if previous is not None and not previous.done():
            return
        self._session_probe_check = self._remote_executor.submit(
            self._scrcpy_service.encoder_probes_running,
        )
        self._track_remote_future(self._session_probe_check)

    def request_task_stop(self, expected_revision: str) -> bool:
        """只停止仍匹配的原资源批次，沿用停止全部的冻结目标与排空算法。"""
        snapshot = self.task_snapshot()
        if (snapshot is None or snapshot.revision != expected_revision
                or not snapshot.resource_owned or not snapshot.stop_enabled):
            return False
        self._stop_scrcpy()
        return True

    def request_device_operation(self, device: str, action: str) -> None:
        """行按钮按点击时状态重新准入，拒绝旧快照或错误动作且不改变勾选。"""
        operation = self.device_operations().get(device)
        ios = self._ios_mirrors
        if device in ios.records or device in ios.sessions:
            if self._closing or operation is None:
                return
            if action == "stop" and operation.action in {"focus", "stop"} and operation.enabled:
                ios.stop(device)
            elif action == operation.action and operation.enabled:
                if action == "focus":
                    ios.focus(device)
                elif action in {"start", "retry"}:
                    ios.start(device, self._mirror_device_name(device))
            return
        expected = operation.action if operation else "start"
        if action != expected or (operation is not None and not operation.enabled):
            return
        if action == "stop":
            self._stop_device_scrcpy(device)
        else:
            connected = self._connected_remote_devices
            if (self._closing or self.is_mirror_selection_locked()
                    or self._discovery_state != "ready"
                    or device not in self.selected_devices
                    or (connected is not None and device not in connected)):
                return
            self._retry_device_scrcpy(device)

    def _refresh_mirror_presentation(self) -> None:
        """投影启动候选、真实就绪数量和行操作，不改变原会话的资源归属。"""
        if not hasattr(self, "device_list"):
            return
        sessions = getattr(self, "_device_sessions", {})
        ios = self._ios_mirrors
        ios_selected = [device for device in ios.selection if ios.admitted(device)]
        android_selected = self.selected_devices
        selected = [*android_selected, *ios_selected]
        active = {device: session for device, session in sessions.items()
                  if session.resource_owned or session.state == "preparing"}
        failed = {device: session for device, session in sessions.items()
                  if (device in selected or device in active) and (
                      session.state == "failed" or (
                          session.resource_owned and session.error_type == "StopFailed"))}
        candidates = [device for device in self.selected_devices if device not in sessions or (
            sessions[device].state in {"failed", "stopped"}
            and not sessions[device].resource_owned)]
        ios_active = {device: s for device, s in ios.sessions.items() if s.process is not None}
        candidates.extend(device for device in ios_selected if device not in ios_active)
        active_count = len(active) + len(ios_active)
        ios_failed = {device: session for device, session in ios.sessions.items()
                      if session.state == "failed" and device in ios.records}
        failure_count = len(failed) + len(ios_failed)
        ready = [session for session in active.values() if session.state == "ready"
                 and not session.cancel_event.is_set()]
        preparing = sum(session.state == "preparing" for session in active.values())
        connecting = sum(session.state == "connecting" for session in active.values())
        stopping_devices = sum(session.state == "stopping" for session in active.values())
        connecting += sum(s.state == "connecting" for s in ios_active.values())
        stopping_devices += sum(s.state == "stopping" for s in ios_active.values())
        stopping = self._session_state == self._SESSION_STOPPING
        stop_failed = any(session.error_type == "StopFailed" for session in failed.values())
        generic_error = not active and getattr(self, "_last_mirror_status", "") == "Error"
        counts = []
        mirror_count = sum(not session.config.no_window for session in ready)
        recording_count = len(ready) - mirror_count
        mirror_count += sum(s.state == "ready" for s in ios_active.values())
        for label, count in ((tr("镜像中"), mirror_count), (tr("录制中"), recording_count),
                             (tr("准备中"), preparing), (tr("连接中"), connecting),
                             (tr("正在停止…"), stopping_devices),
                             (tr("失败"), failure_count)):
            if count:
                counts.append(tr("{state} {count} 台").format(state=label, count=count))
        if stopping:
            status = tr("正在停止…")
        elif stop_failed:
            status = tr("停止失败")
        elif counts:
            status = " · ".join(counts)
        elif generic_error:
            status = tr("连接失败")
        elif candidates:
            status = tr("待启动 {count} 台").format(count=len(candidates))
        else:
            status = tr("未选设备")
        description = tr("状态：{localized}").format(localized=status)
        if len(ready) == 1 and ready[0].last_fps:
            description += f"\n{ready[0].last_fps}"
        self._status_label.setAccessibleDescription(description)
        if stopping:
            hint = tr("正在释放镜像资源，请稍候")
        elif stop_failed:
            hint = tr("部分镜像尚未停止，请再次停止。")
        elif stopping_devices:
            hint = tr("正在释放镜像资源，请稍候")
        elif preparing:
            hint = tr("正在准备服务；可取消启动，已打开的镜像也将停止")
        elif connecting and not mirror_count and not recording_count:
            hint = tr("正在建立连接，画面就绪后显示镜像中")
        elif not selected:
            hint = (tr("已运行的镜像继续保留；停止全部不受勾选影响") if active_count
                    else tr("请选择操作设备，可同时启动多台"))
        elif active and not ios_selected:
            hint = tr("追加设备沿用当前参数；停止全部后可调整设置")
        elif android_selected and self.chk_noplayback.isChecked():
            hint = (tr("Android 设备仅录制，iOS 设备将在独立窗口打开镜像") if ios_selected
                    else tr("仅录制，不打开镜像窗口"))
        else:
            hint = tr("每台设备将在独立窗口打开镜像")
        error = ""
        if stop_failed:
            error = tr("部分镜像尚未停止，请再次停止。")
        elif any(session.restore_failed for session in ios_failed.values()):
            error = tr("镜像资源释放失败，请检查设备连接后重试。")
        elif failure_count or generic_error:
            error = (tr("{count} 台连接失败，其余镜像继续运行。").format(count=failure_count)
                     if mirror_count or ready else tr("未能建立镜像连接，请重试。"))
        self._mirror_hint.setVisible(bool(error))
        self._mirror_hint.setText(error or hint)
        self._mirror_hint.setToolTip(error or hint)
        self._mirror_hint.setAccessibleDescription(error or hint)
        self.btn_stop.setVisible(active_count > 1)
        if stopping:
            stop_text = tr("正在停止…")
        elif preparing and not ios_active and not any(s.resource_owned for s in active.values()):
            stop_text = tr("取消启动")
        elif active_count > 1:
            stop_text = tr("停止全部 {count} 台").format(count=active_count)
        else:
            stop_text = tr("停止全部")
        self.btn_stop.setText(stop_text)
        if ios_active:
            self.btn_stop.setEnabled(not self._closing and not stopping and (
                any(s.state in {"connecting", "ready"} for s in ios_active.values())
                or any(not s.stop_inflight for s in active.values())
            ))
        elif active and all(session.stop_inflight for session in active.values()):
            self.btn_stop.setEnabled(False)
        self.btn_stop.setAccessibleName(self.btn_stop.text())
        self.btn_stop.setToolTip(tr("停止全部已启动或准备中的镜像，不受当前勾选影响"))
        details = [f"{self._mirror_device_name(device)}："
                   f"{self._mirror_failure_reason(session.error_type)}"
                   for device, session in failed.items()]
        details.extend(f"{session.label}：{session.error}" for session in ios_failed.values())
        if error:
            details.append(tr("可在应用日志中查看具体错误。"))
        diagnostic = "\n".join(details)
        if diagnostic != self._mirror_diagnostic_label.text() or not error:
            self._mirror_diagnostic_reveal.set_expanded(False, animated=False)
            self.btn_mirror_diagnostics.setChecked(False)
            self.btn_mirror_diagnostics.setText(tr("查看原因"))
        self.btn_mirror_diagnostics.setVisible(bool(error))
        self._mirror_diagnostic_label.setText(diagnostic)
        tooltip = "\n".join(filter(None, (description, error or hint, diagnostic)))
        self._status_label.setToolTip(tooltip)
        layout_state = (status, hint, error, diagnostic, self.btn_stop.text(),
                        self.preset.isEnabled(), bool(ios.records or ios_active))
        if layout_state != getattr(self, "_mirror_layout_state", None):
            self._mirror_layout_state = layout_state
            self._form_controller.refresh_settings_summary()
        projection = (self.device_operations(), self.is_mirror_selection_locked(), ios.selection)
        if projection != getattr(self, "_device_operations_projection", None):
            self._device_operations_projection = projection
            self.device_operations_changed.emit()

    # ── 按键与输入事件 ──────────────────────────────────────────────────

    def _selected_remote_device(self) -> str | None:
        try:
            devices = self.selected_devices
        except AttributeError:
            devices = []
        if not devices:
            self._log("WARNING", "No device selected")
            return None
        if len(devices) != 1:
            self._log("WARNING", "Select exactly one device for Remote control")
            return None
        return devices[0]

    @classmethod
    def _should_ignore_scrcpy_log_line(cls, line: str) -> bool:
        return any(pattern in line for pattern in cls._IGNORED_SCRCPY_LOG_PATTERNS)

    def showEvent(self, event):
        self._update_action_states()
        super().showEvent(event)

    # ── 辅助方法 ────────────────────────────────────────────────────────

    def _log(self, level: str, msg: str):
        if getattr(self, "_closing", False):
            return
        msg = self._redact_remote_diagnostic(msg)
        if level.upper() != "DEBUG":
            self._feedback_received.emit(level, msg)
        else:
            self.signals.log_message.emit(level, msg)

    def _redact_remote_diagnostic(self, message: str) -> str:
        """移除当前及历史会话的设备标识和已知本机路径，并限制异常输出长度。"""
        text = str(message).replace("\r", " ").replace("\n", " ")
        active_device = str(getattr(self, "_active_device", "") or "")
        devices: set[str] = set(getattr(self, "_session_devices", ()))
        devices.update(getattr(self, "_device_sessions", {}))
        devices.update(getattr(self, "_target_devices", ()) or ())
        devices.add(active_device)
        paths = {str(getattr(self, "_record_path", "") or "")}
        for session in getattr(self, "_device_sessions", {}).values():
            config = session.config
            paths.update((config.exe, config.adb, config.record_path))
        for path in sorted(paths, key=len, reverse=True):
            if path and ("/" in path or "\\" in path):
                text = text.replace(path, "<path>")
        # scrcpy 还会报告派生的 helper、server 和图标路径，这些不在表单配置中。
        text = re.sub(
            r"(\bUsing (?:adb|server|icon)(?: \([^)]*\))?:)\s*.+$",
            r"\1 <path>", text,
        )
        # 录制文件名可能包含设备标识，先处理完整路径，避免替换设备后破坏路径匹配。
        for device in sorted(devices, key=len, reverse=True):
            if device:
                text = text.replace(device, "<device>")
        return text[:1000]

    def shutdown(self):
        """先关闭查询准入和停止 scrcpy，再关闭输入队列及持久 ADB 会话。"""
        stop_probes = getattr(
            getattr(self, "_scrcpy_service", None), "request_stop_encoder_probes", None,
        )
        if stop_probes is not None:
            stop_probes()
        self._closing = True
        if hasattr(self, "_ios_mirrors"):
            self._ios_mirrors.stop_all()
        if self._process or any(
            session.resource_owned for session in getattr(self, "_device_sessions", {}).values()
        ):
            self._watchdog.stop()
            self._process = None
            try:
                self._request_scrcpy_stop_once()
            except Exception:
                # claim 已由 helper 回滚；注册过的 supervisor 仍可重试停止，
                # 其余 executor 与 ADB 会话清理不能被单个服务异常截断。
                pass
        self._active_device = None
        self._session_devices = ()
        self._running = False
        try:
            self._stop_launch_worker(wait_ms=0)
        except Exception:
            pass
        input_shutdown = self._remote_input_shutdown_handle()
        if not getattr(self, "_shutdown_task_registered", False):
            try:
                input_shutdown.start()
            except Exception:
                # direct close 无可用后台线程时不得改为等待仍运行 producer
                # 的同步阻塞；已注册路径统一由 supervisor 记录失败。
                pass

    def ios_restore_budget_seconds(self) -> float:
        """返回本页 iOS 镜像交还触控会话及平台资源的时间预算。"""
        return self._ios_mirrors.restore_budget_seconds()

    def register_shutdown_task(self, supervisor, *, owner_id: str, task_id: str) -> bool:
        """在界面断开引用前注册 scrcpy、启动 worker 和输入会话清理任务。"""
        ios = getattr(self, "_ios_mirrors", None)
        ios_processes = ios.active_processes() if ios else ()
        worker = getattr(self, "_launch_worker", None)
        input_shutdown = self._remote_input_shutdown_handle()
        scrcpy_service = getattr(self, "_scrcpy_service", None)
        process_keys = self._scrcpy_process_keys()
        process_terminal = threading.Event()

        def process_running(*, raise_errors: bool = False) -> bool:
            if process_terminal.is_set():
                return False
            if scrcpy_service is None or not any(process_keys):
                process_terminal.set()
                return False
            try:
                running = any(scrcpy_service.is_active(key) for key in process_keys)
            except Exception:
                if raise_errors:
                    raise
                return True
            if not running:
                process_terminal.set()
            return running

        probe_checker = getattr(scrcpy_service, "encoder_probes_running", None)
        if (
            worker is None and not input_shutdown.has_resources and not process_running()
            and not (probe_checker and probe_checker()) and not ios_processes
        ):
            return False
        self._shutdown_task_registered = True

        def completion_error_type() -> str:
            for preview in ios_processes:
                if error := preview.cleanup_error_type():
                    return error
            return input_shutdown.error_type()

        def worker_running() -> bool:
            if worker is None:
                return False
            try:
                if isinstance(worker, QThread):
                    return not worker.wait(0)
                return worker.isRunning()
            except RuntimeError:
                return False

        def probes_running() -> bool:
            checker = getattr(scrcpy_service, "encoder_probes_running", None)
            return bool(checker and checker())

        def is_running() -> bool:
            return (
                worker_running() or input_shutdown.is_running()
                or process_running() or probes_running()
                or any(not p.wait(0) for p in ios_processes)
            )

        def request_stop() -> None:
            request_error = None
            for preview in ios_processes:
                preview.stop()
            stop_probes = getattr(scrcpy_service, "request_stop_encoder_probes", None)
            if stop_probes is not None:
                try:
                    stop_probes()
                except Exception as exc:
                    request_error = exc
            if worker_running():
                try:
                    self._request_launch_worker_interruption_once(worker)
                except Exception as exc:
                    request_error = exc
            try:
                should_request_process_stop = process_running(raise_errors=True)
            except Exception as exc:
                should_request_process_stop = True
                if request_error is None:
                    request_error = exc
            if should_request_process_stop:
                try:
                    self._request_scrcpy_stop_once(scrcpy_service)
                except Exception as exc:
                    if request_error is None:
                        request_error = exc
            try:
                input_shutdown.start()
            except Exception as exc:
                if request_error is None:
                    request_error = exc
            if request_error is not None:
                raise request_error

        def wait(timeout: float) -> bool:
            deadline = time.monotonic() + max(0.0, float(timeout))
            while is_running():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                if worker_running():
                    assert worker is not None  # worker_running() 已排除 None
                    worker.wait(max(0, min(50, int(remaining * 1000))))
                elif input_shutdown.is_running():
                    input_shutdown.wait(min(remaining, 0.05))
                elif probes_running():
                    assert scrcpy_service is not None  # 查询资源来自已捕获的 service。
                    scrcpy_service.wait_encoder_probes(min(remaining, 0.5))
                else:
                    time.sleep(min(remaining, 0.05))
            return True

        def force_stop(timeout: float) -> bool:
            deadline = time.monotonic() + max(0.0, timeout)
            first_error = None
            for preview in ios_processes:
                preview.stop()
            input_forced = False
            probes_forced = True
            try:
                input_forced = input_shutdown.force_stop(max(0.0, deadline - time.monotonic()))
            except Exception as exc:
                first_error = exc
            if probes_running():
                try:
                    assert scrcpy_service is not None
                    probes_forced = scrcpy_service.wait_encoder_probes(
                        max(0.0, deadline - time.monotonic()),
                    )
                except Exception as exc:
                    probes_forced = False
                    if first_error is None:
                        first_error = exc
            ios_stopped = all(p.wait(max(0.0, deadline - time.monotonic())) for p in ios_processes)
            if not process_running():
                if first_error is not None:
                    raise first_error
                return input_forced and probes_forced and ios_stopped
            assert scrcpy_service is not None  # process_running() 已排除 None
            forced = True
            for key in process_keys:
                try:
                    active = bool(scrcpy_service.is_active(key))
                except Exception:
                    active = True
                if active:
                    try:
                        forced = bool(scrcpy_service.force_stop(
                            key, max(0.0, deadline - time.monotonic()),
                        )) and forced
                    except Exception as exc:
                        forced = False
                        if first_error is None:
                            first_error = exc
            if forced:
                process_terminal.set()
            if first_error is not None:
                raise first_error
            return forced and probes_forced and ios_stopped

        supervisor.register(
            task_id,
            owner_id=owner_id,
            kind="remote_session",
            request_stop=request_stop,
            wait=wait,
            is_running=is_running,
            force_stop=force_stop,
            error_type=completion_error_type,
        )
        return True

    def _remote_future_lock(self) -> threading.Lock:
        lock = getattr(self, "_remote_futures_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._remote_futures_lock = lock
        return lock

    def invalidate_adb_input_sessions(self) -> None:
        """客户端重检时立即摘除旧输入映射，交给受关闭监督的既有队列释放进程。"""
        with self._shutdown_lifecycle_lock():
            if self._closing or self._remote_input_closing:
                return
            executor = self._remote_executor
            if executor is None:
                return
            sessions = self._adb.detach_input_sessions()
            if not sessions:
                return
            try:
                future = executor.submit(self._adb.close_retired_input_sessions)
                self._track_remote_future(future)
            except RuntimeError as exc:
                # 队列关闭时资源仍留在 bridge，最终关闭会接管，不能在 GUI 同步等待。
                self._log("ERROR", f"ADB input cleanup queue stopped: {type(exc).__name__}")

    def _track_remote_future(self, future: Future) -> None:
        """持有 Remote future 到完成，供关闭故障注入和诊断读取。"""

        lock = self._remote_future_lock()
        futures = getattr(self, "_remote_futures", None)
        if futures is None:
            futures = set()
            self._remote_futures = futures
        with lock:
            futures.add(future)

        def release(completed: Future) -> None:
            with lock:
                futures.discard(completed)

        future.add_done_callback(release)

    def _track_mirror_input_future(
        self, future: Future, session: RemoteDeviceSession | None = None,
    ) -> None:
        """仅跟踪已绑定镜像会话令牌的输入，独立广播与客户端重检不归镜像。"""
        with self._remote_futures_lock:
            self._session_task_input_futures.add(future)
            if session is not None:
                session.task_futures.add(future)

        def release(completed: Future) -> None:
            with self._remote_futures_lock:
                self._session_task_input_futures.discard(completed)
                if session is not None:
                    session.task_futures.discard(completed)

        future.add_done_callback(release)

    def _has_running_remote_future(self) -> bool:
        lock = self._remote_future_lock()
        futures = getattr(self, "_remote_futures", set())
        with lock:
            return any(not future.done() for future in futures)

    def _remote_input_shutdown_handle(self) -> _RemoteInputShutdown:
        """捕获一次 Remote producer 集合，并关闭后续 executor 准入。"""

        RemotePanel._close_remote_views(self)
        lock = self._shutdown_lifecycle_lock()
        with lock:
            handle = getattr(self, "_remote_input_shutdown", None)
            if handle is not None:
                return handle
            # 注册 shutdown task 时主面板尚未调用 shutdown()；必须先单独关闭
            # Remote 输入准入，再摘除 executor，避免晚到输入走同步降级路径。
            self._remote_input_closing = True
            for session in getattr(self, "_device_sessions", {}).values():
                session.cancel_event.set()
            executor = getattr(self, "_remote_executor", None)
            self._remote_executor = None
            warmup_lock = getattr(self, "_warmup_threads_lock", None)
            if warmup_lock is None:
                warmup_lock = threading.Lock()
                self._warmup_threads_lock = warmup_lock
            with warmup_lock:
                warmup_threads = (
                    *getattr(self, "_warmup_threads", ()),
                    *getattr(self, "_scrcpy_threads", ()),
                )
            adb = cast("ADBBridge | None", getattr(self, "_adb", None))
            close_input = getattr(adb, "close_input_sessions", None)
            request_input_stop = getattr(adb, "request_stop_input_sessions", None)
            force_input_stop = getattr(adb, "force_stop_input_sessions", None)
            input_running = getattr(adb, "input_sessions_running", None)
            wait_probes = getattr(
                getattr(self, "_scrcpy_service", None), "wait_encoder_probes", None,
            )
            probe_running = getattr(
                getattr(self, "_scrcpy_service", None), "encoder_probes_running", None,
            )

            def resources_running() -> bool:
                """后台清理结束不等于资源已释放，残留查询仍须阻止关闭确认。"""
                return bool(
                    (callable(input_running) and input_running())
                    or (callable(probe_running) and probe_running())
                )

            def force_resources(timeout: float) -> bool:
                """输入与查询共用强停预算，失败的查询保留后台重试入口。"""
                deadline = time.monotonic() + max(0.0, timeout)
                input_stopped = not callable(force_input_stop) or force_input_stop(timeout)
                if callable(input_running) and not input_running():
                    input_stopped = True
                probes_stopped = not callable(wait_probes) or wait_probes(
                    max(0.0, deadline - time.monotonic()),
                )
                return bool(input_stopped and probes_stopped)

            def close_remote_resources() -> None:
                """直接关闭也由既有后台线程接管查询，不把有界等待放进 GUI。"""
                try:
                    if callable(close_input):
                        close_input()
                finally:
                    if callable(wait_probes) and not wait_probes(2):
                        raise TimeoutError("编码器查询清理超时。")

            handle = _RemoteInputShutdown(
                executor=executor,
                warmup_threads=warmup_threads,
                close_input=(
                    close_remote_resources
                    if callable(close_input) or callable(wait_probes) else None
                ),
                has_running_future=self._has_running_remote_future,
                request_input_stop=request_input_stop if callable(request_input_stop) else None,
                force_input_stop=(
                    force_resources
                    if callable(force_input_stop) or callable(wait_probes) else None
                ),
                input_running=(
                    resources_running
                    if callable(input_running) or callable(probe_running) else None
                ),
            )
            self._remote_input_shutdown = handle
            return handle

    def _shutdown_lifecycle_lock(self):
        """兼容轻量测试实例，并为直接关闭与 supervisor 提供同一把锁。"""

        lock = getattr(self, "_shutdown_request_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._shutdown_request_lock = lock
        return lock

    def _disconnect_launch_worker(self, worker: ScrcpyLaunchWorker):
        if isinstance(worker, ScrcpyLaunchWorker):
            signals = (worker.plan_ready, worker.plan_failed, worker.log_message, worker.finished)
            for signal in signals:
                try:
                    signal.disconnect()
                except (RuntimeError, TypeError):
                    pass
            return
        for disconnect in (
            lambda: worker.log_message.disconnect(self._log),
            lambda: worker.launch_ready.disconnect(self._on_launch_ready),
            lambda: worker.finished.disconnect(),
        ):
            try:
                disconnect()
            except (RuntimeError, TypeError):
                pass

    @classmethod
    def _defer_launch_worker_delete(cls, worker: ScrcpyLaunchWorker):
        """持有未回收 worker，并在其 GUI 线程中执行有界删除重试。"""

        worker_key = id(worker)
        with cls._launch_worker_reaper_lock:
            state = cls._launch_worker_reaper_states.get(worker_key)
            if state is None:
                state = {
                    "attempts": 0,
                    "scheduled": False,
                    "exhausted": False,
                    "known_stopped": False,
                    "finished_seen": False,
                }
                cls._launch_worker_reaper_states[worker_key] = state
                if not any(item is worker for item in cls._orphaned_launch_workers):
                    cls._orphaned_launch_workers.append(worker)
                new_registration = True
            else:
                new_registration = False

        if new_registration:
            try:
                worker.setParent(None)
            except Exception:
                pass

            def release_after_finished():
                with cls._launch_worker_reaper_lock:
                    current = cls._launch_worker_reaper_states.get(worker_key)
                    if current is not state:
                        return
                    current["finished_seen"] = True
                cls._schedule_launch_worker_delete(worker, restart_exhausted=True)

            try:
                worker.finished.connect(release_after_finished, Qt.ConnectionType.QueuedConnection)
            except Exception:
                pass
            else:
                with cls._launch_worker_reaper_lock:
                    current = cls._launch_worker_reaper_states.get(worker_key)
                    if current is state:
                        current["finished_callback"] = release_after_finished

        try:
            running = bool(worker.isRunning())
        except Exception:
            running = None
        if running is False or isinstance(worker, QThread):
            with cls._launch_worker_reaper_lock:
                current = cls._launch_worker_reaper_states.get(worker_key)
                if current is state and running is False:
                    current["known_stopped"] = True
            # finished 可能早于回收器连接；已结束线程必须主动进入事件循环重试。
            cls._schedule_launch_worker_delete(worker, restart_exhausted=True)

    @classmethod
    def _schedule_launch_worker_delete(
        cls,
        worker: ScrcpyLaunchWorker,
        *,
        restart_exhausted: bool,
        delay_ms: int | None = None,
    ) -> None:
        """幂等安排一次删除尝试；真实 QObject 始终回到自身 GUI 线程执行。"""

        worker_key = id(worker)
        with cls._launch_worker_reaper_lock:
            state = cls._launch_worker_reaper_states.get(worker_key)
            if state is None:
                return
            if restart_exhausted and bool(state["exhausted"]):
                state["attempts"] = 0
                state["exhausted"] = False
            if bool(state["scheduled"]) or bool(state["exhausted"]):
                return
            state["scheduled"] = True

        def callback():
            cls._retry_launch_worker_delete(worker)

        try:
            application = QCoreApplication.instance()
            delay = cls._LAUNCH_WORKER_DELETE_RETRY_MS if delay_ms is None else delay_ms
            if application is not None:
                QTimer.singleShot(delay, application, callback)
            else:
                QTimer.singleShot(delay, callback)
        except Exception:
            with cls._launch_worker_reaper_lock:
                current = cls._launch_worker_reaper_states.get(worker_key)
                if current is state:
                    current["scheduled"] = False
                    current["exhausted"] = True
            cls._release_stopped_launch_worker(worker)

    @classmethod
    def _retry_launch_worker_delete(cls, worker: ScrcpyLaunchWorker) -> None:
        """执行一次删除尝试，并在固定次数耗尽后进入明确终态。"""

        worker_key = id(worker)
        with cls._launch_worker_reaper_lock:
            state = cls._launch_worker_reaper_states.get(worker_key)
            if state is None:
                return
            state["scheduled"] = False

        # finished 槽和线程局部析构仍可能占有原生线程；只让一个待 join 的回收节拍续约。
        if isinstance(worker, QThread) and not worker.wait(0):
            cls._schedule_launch_worker_delete(worker, restart_exhausted=False, delay_ms=50)
            return
        try:
            worker.deleteLater()
        except Exception:
            with cls._launch_worker_reaper_lock:
                current = cls._launch_worker_reaper_states.get(worker_key)
                if current is not state:
                    return
                attempts = cast(int, current["attempts"]) + 1
                current["attempts"] = attempts
                if attempts >= cls._LAUNCH_WORKER_DELETE_RETRY_LIMIT:
                    current["exhausted"] = True
            if attempts < cls._LAUNCH_WORKER_DELETE_RETRY_LIMIT:
                cls._schedule_launch_worker_delete(worker, restart_exhausted=False)
            else:
                # QObject 删除失败不应让已确认停止的 Python 包装对象永久残留；
                # 仍运行或状态未知时则继续保留，等待真实 finished 再开启一轮有限重试。
                cls._release_stopped_launch_worker(worker)
            return

        cls._forget_launch_worker(worker)

    @classmethod
    def _release_stopped_launch_worker(cls, worker: ScrcpyLaunchWorker) -> bool:
        """仅在线程明确停止时释放残余；运行或未知状态继续强引用。"""

        worker_key = id(worker)
        with cls._launch_worker_reaper_lock:
            state = cls._launch_worker_reaper_states.get(worker_key)
            if state is None:
                return True
            stopped_by_evidence = bool(state["known_stopped"] or state["finished_seen"])
        if isinstance(worker, QThread):
            if not worker.wait(0):
                return False
            cls._forget_launch_worker(worker)
            return True
        if stopped_by_evidence:
            cls._forget_launch_worker(worker)
            return True

        try:
            running = bool(worker.isRunning())
        except Exception:
            return False
        if running:
            return False
        with cls._launch_worker_reaper_lock:
            current = cls._launch_worker_reaper_states.get(worker_key)
            if current is state:
                current["known_stopped"] = True
        cls._forget_launch_worker(worker)
        return True

    @classmethod
    def _forget_launch_worker(cls, worker: ScrcpyLaunchWorker) -> None:
        """原子移除指定 worker 的回收状态和进程级强引用。"""

        worker_key = id(worker)
        with cls._launch_worker_reaper_lock:
            state = cls._launch_worker_reaper_states.pop(worker_key, None)
            for index, item in enumerate(cls._orphaned_launch_workers):
                if item is worker:
                    del cls._orphaned_launch_workers[index]
                    break
        finished_callback = None if state is None else state.get("finished_callback")
        if finished_callback is not None:
            try:
                worker.finished.disconnect(finished_callback)
            except Exception:
                pass

    def closeEvent(self, event):
        self.shutdown()
        super().closeEvent(event)

    # ── 控制器委托 ─────────────────────────────────────────────────────

    def build_ui(self, *, parent: QWidget | None = None):
        """构建远程视图，并把构造期间的所有权传递给表单根控件。"""
        return (getattr(self, "_form_controller", None) or RemotePanelForm(self)).build_ui(
            parent=parent,
        )

    def _build_mirroring(self):
        return (getattr(self, "_form_controller", None) or RemotePanelForm(self))._build_mirroring()

    def _startup_configuration_controls(self):
        return (
            getattr(self, "_form_controller", None) or RemotePanelForm(self)
        )._startup_configuration_controls()

    def _on_custom_setting_changed(self, _value):
        return (
            getattr(self, "_form_controller", None) or RemotePanelForm(self)
        )._on_custom_setting_changed(_value)

    def _save_all(self):
        return (getattr(self, "_form_controller", None) or RemotePanelForm(self))._save_all()

    def _load(self, key: str) -> str:
        return (getattr(self, "_form_controller", None) or RemotePanelForm(self))._load(key)

    def reload_from_settings(self) -> bool:
        return (
            getattr(self, "_form_controller", None) or RemotePanelForm(self)
        ).reload_from_settings()

    def _on_preset_changed(self, idx: int):
        return (
            getattr(self, "_form_controller", None) or RemotePanelForm(self)
        )._on_preset_changed(idx)

    def _on_record_toggled(self, checked: bool):
        return (
            getattr(self, "_form_controller", None) or RemotePanelForm(self)
        )._on_record_toggled(checked)

    def _allocate_record_path(self, device: str) -> str:
        return (
            getattr(self, "_form_controller", None) or RemotePanelForm(self)
        )._allocate_record_path(device)

    def _display_record_path(self, path: str) -> None:
        return (
            getattr(self, "_form_controller", None) or RemotePanelForm(self)
        )._display_record_path(path)

    def _start_scrcpy(self):
        if getattr(self, "_closing", False):
            return
        ios = self._ios_mirrors
        if not self.selected_devices and not ios.selection:
            self.device_selection_requested.emit()
            return
        if self.is_mirror_selection_locked():
            return
        for device in ios.selection:
            ios.start(device, self._mirror_device_name(device))
        if not self.selected_devices or getattr(self, "_discovery_state", "ready") != "ready":
            return
        # 新资源加入前观察旧批次是否已排空，不能依赖两次点击之间恰好有轮询。
        self.task_snapshot()
        return (
            getattr(self, "_scrcpy_controller", None) or RemotePanelScrcpy(self)
        )._start_scrcpy()

    @Slot(object, object)  # type: ignore[reportArgumentType]  # PySide6 Slot 桩未包含 self。
    def _on_device_plan_ready(self, config, plan) -> None:
        """逐台准备结果经队列连接回到 GUI 主线程后才能创建进程。"""
        self._scrcpy_controller._on_device_plan_ready(config, plan)

    @Slot(object, str)  # type: ignore[reportArgumentType]  # PySide6 Slot 桩未包含 self。
    def _on_device_plan_failed(self, config, error_type: str) -> None:
        """仅当前设备配置代次接收预检失败结果。"""
        self._scrcpy_controller._on_device_plan_failed(config, error_type)

    def _stop_device_scrcpy(self, device: str) -> None:
        """停止指定设备的准备或镜像，保留其他设备的会话。"""
        self._scrcpy_controller._stop_device_scrcpy(device)

    def _retry_device_scrcpy(self, device: str) -> None:
        """已选且没有活动进程的设备可以重新准备。"""
        self.task_snapshot()
        self._scrcpy_controller._start_scrcpy([device])

    @Slot(str, object, bool)  # type: ignore[reportArgumentType]  # PySide6 Slot 桩未包含 self。
    def _on_device_stop_completed(self, device: str, session, stopped: bool) -> None:
        """停止结果按会话代次接收，旧结果不能清空重试后的新镜像。"""
        self._scrcpy_controller._on_device_stop_completed(device, session, stopped)

    @Slot(object, str)  # type: ignore[reportArgumentType]  # PySide6 Slot 桩未包含 self。
    def _on_scrcpy_output(self, process, line: str) -> None:
        """诊断输出与其原进程绑定，GUI 线程据此确认画面就绪。"""
        self._scrcpy_controller._on_scrcpy_output(process, line)

    def _on_launch_ready(self, args: list, device_info: str):
        return (
            getattr(self, "_scrcpy_controller", None) or RemotePanelScrcpy(self)
        )._on_launch_ready(args, device_info)

    def _on_batch_launch_ready(self, plans: list) -> None:
        """仅在 GUI 线程接纳当前批次的预检结果并启动独立镜像进程。"""
        return (
            getattr(self, "_scrcpy_controller", None) or RemotePanelScrcpy(self)
        )._on_batch_launch_ready(plans)

    def _on_launch_finished(self, worker):
        return (
            getattr(self, "_scrcpy_controller", None) or RemotePanelScrcpy(self)
        )._on_launch_finished(worker)

    def _read_stderr(self):
        return (getattr(self, "_scrcpy_controller", None) or RemotePanelScrcpy(self))._read_stderr()

    def _poll_process(self):
        return (
            getattr(self, "_scrcpy_controller", None) or RemotePanelScrcpy(self)
        )._poll_process()

    def _stop_all_mirrors(self) -> None:
        """冻结并停止两种平台的活动会话，单台任务仍由原设备的后端处理。"""
        self._ios_mirrors.stop_all()
        self._stop_scrcpy()

    def _stop_scrcpy(self):
        return (getattr(self, "_scrcpy_controller", None) or RemotePanelScrcpy(self))._stop_scrcpy()

    def _on_stop_completed(self, stopped: bool):
        return (
            getattr(self, "_scrcpy_controller", None) or RemotePanelScrcpy(self)
        )._on_stop_completed(stopped)

    def _set_session_state(self, state: str):
        result = (
            getattr(self, "_scrcpy_controller", None) or RemotePanelScrcpy(self)
        )._set_session_state(state)
        if state != self._SESSION_IDLE:
            self._last_mirror_status = ""
        RemotePanel._refresh_mirror_presentation(self)
        self.workspace_target_lock_changed.emit(state != self._SESSION_IDLE)
        if hasattr(self, "_session_task_key"):
            self.task_snapshot()
        return result

    def _scrcpy_config(self, exe: str, device: str) -> ScrcpyConfig:
        return (
            getattr(self, "_scrcpy_controller", None) or RemotePanelScrcpy(self)
        )._scrcpy_config(exe, device)

    def _focus_scrcpy_window(self):
        return (
            getattr(self, "_scrcpy_controller", None) or RemotePanelScrcpy(self)
        )._focus_scrcpy_window()

    def _stop_launch_worker(self, wait_ms: int = 3000):
        return (
            getattr(self, "_scrcpy_controller", None) or RemotePanelScrcpy(self)
        )._stop_launch_worker(wait_ms)

    def _claim_scrcpy_stop(self) -> object | None:
        return (
            getattr(self, "_scrcpy_controller", None) or RemotePanelScrcpy(self)
        )._claim_scrcpy_stop()

    def _release_scrcpy_stop_claim(self, claim: object) -> bool:
        return (
            getattr(self, "_scrcpy_controller", None) or RemotePanelScrcpy(self)
        )._release_scrcpy_stop_claim(claim)

    def _reset_scrcpy_stop_claim(self) -> None:
        return (
            getattr(self, "_scrcpy_controller", None) or RemotePanelScrcpy(self)
        )._reset_scrcpy_stop_claim()

    def _request_scrcpy_stop_once(self, service=None, process_key: str | None = None) -> bool:
        return (
            getattr(self, "_scrcpy_controller", None) or RemotePanelScrcpy(self)
        )._request_scrcpy_stop_once(service, process_key)

    def _request_launch_worker_interruption_once(self, worker) -> bool:
        return (
            getattr(self, "_scrcpy_controller", None) or RemotePanelScrcpy(self)
        )._request_launch_worker_interruption_once(worker)

    def _submit_remote_input(self, task):
        return (
            getattr(self, "_input_controller", None) or RemotePanelInput(self)
        )._submit_remote_input(task)

    def _start_warm_remote_input_session(self):
        return (
            getattr(self, "_input_controller", None) or RemotePanelInput(self)
        )._start_warm_remote_input_session()

    def _mark_remote_submitted(self):
        return (
            getattr(self, "_input_controller", None) or RemotePanelInput(self)
        )._mark_remote_submitted()

    def _mark_remote_completed(self, result: str):
        return (
            getattr(self, "_input_controller", None) or RemotePanelInput(self)
        )._mark_remote_completed(result)

    @staticmethod
    def _remote_input_succeeded(result) -> bool:
        return RemotePanelInput._remote_input_succeeded(result)

    def _emit_remote_queue_status(self, submitted: int, completed: int, result: str):
        return (
            getattr(self, "_input_controller", None) or RemotePanelInput(self)
        )._emit_remote_queue_status(submitted, completed, result)

    def _update_remote_queue_status(self, submitted: int, completed: int, result: str):
        return (
            getattr(self, "_input_controller", None) or RemotePanelInput(self)
        )._update_remote_queue_status(submitted, completed, result)

    def _send_keyevent(self, key_name: str):
        return (getattr(self, "_input_controller", None) or RemotePanelInput(self))._send_keyevent(
            key_name
        )

    def _send_remote_action(self, action: str):
        return (
            getattr(self, "_input_controller", None) or RemotePanelInput(self)
        )._send_remote_action(action)

    def _warm_remote_input_session(self):
        return (
            getattr(self, "_input_controller", None) or RemotePanelInput(self)
        )._warm_remote_input_session()
