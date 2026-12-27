"""提供 Android 和 iOS 设备的实时日志读取、筛选和导出。"""

import uuid
from collections import deque

from PySide6.QtCore import QTimer, Signal, Slot
from PySide6.QtGui import QAction
from PySide6.QtWidgets import QGridLayout, QWidget
from qfluentwidgets import (
    BodyLabel,
    ComboBox,
    FluentIcon,
    InfoBadge,
    InfoLevel,
    LineEdit,
    PlainTextEdit,
    TransparentPushButton,
)

from core.settings.schema import LOGCAT_LINE_OPTIONS
from core.settings_manager import AppSettings
from core.tasks.qt_supervisor import QtTaskSupervisor
from core.tasks.supervision import StopDisposition, TaskStopResult
from gui.dialogs.lifecycle import safe_disconnect
from gui.i18n import tr
from gui.session_tasks import SessionTaskSnapshot
from gui.styles import BaseStyles
from gui.styles.tokens import WORKSPACE_INSET

from .export import LogReports
from .form import LiveLogcatForm, _LogcatStatusLabel
from .lifecycle import LiveLogcatLifecycle
from .search import LogcatSearch
from .stream import LiveLogcatStream
from .worker import (
    CurrentPackageWorker,
    LogcatBatch,
    LogcatTermination,
    LogcatTerminationKind,
    LogcatWorker,
)


class LiveLogcatPage(QWidget):
    """嵌入 System 分区的实时日志页面，并持有一个稳定设备会话。"""

    dispose_ready = Signal(object)
    MAX_BUFFER = LOGCAT_LINE_OPTIONS[0]
    CLEANUP_RECHECK_MS = 100
    status_badge: InfoBadge
    status_bar: _LogcatStatusLabel
    header_card: QWidget
    _level_label: BodyLabel
    _package_label: BodyLabel
    level_combo: ComboBox
    pkg_input: LineEdit
    keyword_input: LineEdit
    search: LogcatSearch
    btn_get_pkg: TransparentPushButton
    _filters_layout: QGridLayout
    _controls: QWidget
    output: PlainTextEdit
    start_action: QAction
    stop_action: QAction

    def __init__(
        self,
        parent=None,
        device_ip: str = "",
        task_supervisor: QtTaskSupervisor | None = None,
        log_service=None,
        *,
        ios_udid: str | None = None,
        report_dispatch=None,
        report_available=None,
    ):
        super().__init__(parent)
        self._form_controller = LiveLogcatForm(self)
        self._stream_controller = LiveLogcatStream(self)
        self._lifecycle_controller = LiveLogcatLifecycle(self)
        self.device_ip = device_ip
        # 工作区使用稳定目标键；真实 USB 标识只传递给该会话的 iOS 采集器。
        self.ios_udid = ios_udid
        self._task_supervisor = task_supervisor or QtTaskSupervisor.shared()
        self._log_service = log_service
        self._device_connected = bool(device_ip)
        self._device_selected = True
        self._supervisor_owner_id = f"live-logcat-page-{uuid.uuid4()}"
        self._supervisor_task_id = None
        self._session_task_key = f"session:logcat:{uuid.uuid4().hex}"
        self._session_task_revision = ""
        self._session_task_failed = False
        self.worker = None
        self._pkg_worker = None
        self._app_picker = None
        self.MAX_BUFFER = AppSettings.instance().get("logcat_max_lines", self.MAX_BUFFER)
        self.entries = deque(maxlen=self.MAX_BUFFER)
        self._pending_visible_lines = deque(maxlen=self.MAX_BUFFER)
        # 原始记录引用用于区分已显示、待显示和已取消的批次，淘汰不依赖消息内容唯一。
        self._rendered_visible_entries = deque()
        self._pending_visible_entries = deque()
        self._pending_evicted_visible = 0
        self._updating_output = False
        self._unseen_lines = 0
        self._closing = False
        self._close_pending = False
        self._close_ready = False
        self._owner_cleanup_requested = False
        self._owner_cleanup_completed = False
        self._application_cleanup_fallback = False
        self._logcat_stopping = False
        self._logcat_stop_result_received = False
        self._view_active = False
        self._dispose_emitted = False
        self._package_filter_revision = 0
        self._reflowing_filters = False
        self._awaiting_first_paint = False
        self._line_flush_timer = QTimer(self)
        self._line_flush_timer.setSingleShot(True)
        self._line_flush_timer.timeout.connect(self._flush_pending_lines)
        self._filter_reflow_timer = QTimer(self)
        self._filter_reflow_timer.setSingleShot(True)
        self._filter_reflow_timer.timeout.connect(self._reflow_filters)
        self._cleanup_recheck_timer = QTimer(self)
        self._cleanup_recheck_timer.setSingleShot(True)
        self._cleanup_recheck_timer.timeout.connect(self._poll_close_cleanup)
        self._worker_release_timer = QTimer(self)
        self._worker_release_timer.setSingleShot(True)
        self._worker_release_timer.timeout.connect(self._poll_worker_release)

        self.setWindowTitle(
            tr("实时日志") if ios_udid is not None
            else tr("实时日志 - {value0}").format(value0=device_ip)
        )
        self.setWindowIcon(FluentIcon.SCROLL.icon())
        self.setMinimumSize(0, 0)
        self.reports = LogReports(self, report_dispatch, report_available)
        self._init_ui()
        self._apply_theme()
        BaseStyles.theme_changed.connect(self._apply_theme)
        BaseStyles.fonts_changed.connect(self._apply_theme)
        BaseStyles.accent_color_changed.connect(self._refresh_reading_icons)
        self._task_supervisor.task_stopped.connect(self._on_task_stopped)
        self._task_supervisor.owner_stopped.connect(self._on_owner_stopped)
        self._task_supervisor.application_stopped.connect(
            self._on_application_stopped
        )

    def prepare_for_workspace(self) -> None:
        """由宿主公开调用嵌入契约，设备与页面标题只在主窗口显示一次。"""
        self.set_workspace_embedded(True)
        self.set_device_selected(False)

    def set_workspace_embedded(self, embedded: bool) -> None:
        """切换标题及内容留白，不改变 worker、设备归属或关闭监督。"""
        self.setProperty("workspace_embedded", bool(embedded))
        self.header_card.setVisible(not embedded)
        layout = self.layout()
        assert layout is not None
        # 工具栏独立保留宿主留白；正文两侧对称，仅预留边缘滚动条所需空间。
        margins = (0, 8, 0, 0) if embedded else (8, 8, 8, 8)
        layout.setContentsMargins(*margins)
        inset = WORKSPACE_INSET if embedded else 0
        controls_layout = self._controls.layout()
        assert controls_layout is not None
        controls_layout.setContentsMargins(inset, 0, inset, 0)
        text_inset = WORKSPACE_INSET if embedded else 14
        self.output.setViewportMargins(text_inset, 0, text_inset, 14)
        self._reflow_filters()

    @Slot(int)
    def set_logcat_max_lines(self, lines: int) -> None:
        """各设备独立限额。缩小时按原始记录顺序保留最新日志，不重启采集。"""
        if self._closing or lines not in LOGCAT_LINE_OPTIONS or lines == self.MAX_BUFFER:
            return
        self._stream_controller.resize_buffer(lines)

    def minimumSizeHint(self):
        """最窄布局保留筛选输入，命令栏通过原生溢出菜单保持操作可达。"""
        size = super().minimumSizeHint()
        layout = self.layout()
        if not getattr(self, "_filter_controls", ()) or layout is None:
            return size
        side = max(32, self.btn_get_pkg.fontMetrics().height() + 16)
        width = 120 + 80 + side + 16
        if not self.header_card.isHidden():
            width = max(width, self.header_card.minimumSizeHint().width())
        margins = layout.contentsMargins()
        controls_layout = self._controls.layout()
        assert controls_layout is not None
        controls_margins = controls_layout.contentsMargins()
        size.setWidth(width + margins.left() + margins.right()
                      + controls_margins.left() + controls_margins.right())
        return size

    def activate(self, payload=None) -> None:
        """恢复当前页面绘制；导航返回不会重复启动采集。"""

        if self._closing:
            return
        self._view_active = True
        self._stream_controller._render_paused = False
        if isinstance(payload, dict):
            key = "process_name" if self.ios_udid is not None else "package_name"
            package = str(payload.get(key, "") or "").strip()
            if package:
                # 导航带入的明确选择与手动输入同样优先于排队中的前台查询。
                self._invalidate_package_query()
                package_input = getattr(self, "pkg_input", None)
                if package_input is not None:
                    package_input.setText(package)
                self._apply_package_filter(package)
        if not self._line_flush_timer.isActive():
            self._line_flush_timer.start(0)
        self.show()

    def deactivate(self, _reason: str = "navigation") -> None:
        """暂停批量绘制但继续消费日志，防止切页隐式停止设备进程。"""

        self._view_active = False
        self.reports.reset_cleanup()
        if self.ios_udid is not None:
            self._invalidate_package_query()
        self._stream_controller._render_paused = True
        self._line_flush_timer.stop()

    def set_device_connected(self, connected: bool) -> None:
        """反映固定会话设备的在线状态，不把页面静默切到其他设备。"""

        connected = bool(connected and self.device_ip)
        if not connected and self._device_connected:
            self._invalidate_package_query()
        self._device_connected = connected
        self._sync_device_actions()

    def _can_operate_device(self) -> bool:
        """所有新设备请求共用准入，不限制已有采集的停止和本地日志查看。"""
        return bool(
            self.device_ip
            and self._device_connected
            and self._device_selected
            and not self._closing
        )

    def _invalidate_package_query(self) -> None:
        """设备选择或包名有变化时，旧查询不能通过晚到结果重置当前过滤。"""
        self._package_filter_revision += 1
        worker = self._pkg_worker
        if worker is not None:
            worker.requestInterruption()
            if self.ios_udid is None and self.status_bar.text() == tr("正在获取设备前台应用…"):
                state = tr("采集中") if self.stop_action.isEnabled() else tr("待采集")
                self.status_bar.setText(self.pkg_input.toolTip(), state)
        if self._app_picker is not None:
            self._app_picker.close()

    @Slot(object)
    def _on_ios_apps(self, apps) -> None:
        self._stream_controller._show_ios_apps(apps)

    @Slot(str)
    def _on_ios_app_chosen(self, process: str) -> None:
        popup = self._app_picker
        if popup is not None and self.sender() is popup.view and self._can_operate_device():
            self.pkg_input.setText(process)
            self._apply_package_filter(process)
            popup.close()

    @Slot(str)
    def _on_app_query_status(self, message: str) -> None:
        self._stream_controller._on_app_query_status(message)

    @Slot()
    def _on_app_picker_closed(self) -> None:
        if self.sender() is self._app_picker:
            self._app_picker = None

    def set_device_selected(self, selected: bool) -> None:
        """接收固定设备的全局勾选状态，既有采集保持其原设备。"""
        selected = bool(selected)
        if not selected and self._device_selected:
            self._invalidate_package_query()
        self._device_selected = selected
        self._sync_device_actions()

    def _sync_device_actions(self) -> None:
        active = bool(self.worker is not None and self.worker.is_active())
        self._set_running_actions(active, stopping=self._logcat_stopping)
        self._stream_controller._refresh_empty_hint()
        self.status_badge.setText(tr("设备已连接") if self._device_connected else tr("设备离线"))
        self.status_badge.setLevel(
            InfoLevel.SUCCESS if self._device_connected else InfoLevel.ERROR
        )
        if not self._device_connected and not active:
            self.status_bar.setText(tr("设备已离线，请重新连接后开始采集"), tr("请连接设备"))
        elif not self._device_selected and not active:
            self.status_bar.setText(
                tr("请在顶部勾选当前设备后操作；已有采集仍可停止"), tr("请勾选设备"),
            )
        elif self._can_operate_device() and not active and self.status_bar.text() in (
            tr("设备已离线，请重新连接后开始采集"),
            tr("请在顶部勾选当前设备后操作；已有采集仍可停止"),
        ):
            self.status_bar.setText(tr("点击开始采集，读取当前设备日志"), tr("待采集"))

    def request_dispose(self, _reason: str = "user") -> bool:
        """非阻塞停止日志会话；资源归零后由 ``dispose_ready`` 通知宿主。"""

        if self._close_ready:
            return True
        self.close()
        return self._close_ready

    def _debug_lifecycle(self, phase: str, **fields):
        """记录不包含设备标识和日志正文的窗口生命周期诊断。"""
        if self._log_service is None:
            return
        values = {
            "page": type(self).__name__,
            "phase": phase,
            **fields,
        }
        details = " ".join(f"{name}={value}" for name, value in sorted(values.items()))
        self._log_service.log("DEBUG", f"ui.feature_session {details}")

    # ── 表单控制器委托 wrapper ─────────────────────────────────────────

    def _init_ui(self):
        return (getattr(self, "_form_controller", None) or LiveLogcatForm(self))._init_ui()

    def _apply_theme(self, _value=None):
        return (
            getattr(self, "_form_controller", None) or LiveLogcatForm(self)
        )._apply_theme(_value)

    def _refresh_reading_icons(self, _value=None) -> None:
        """合并动作与强调色通知；关闭后不再刷新已退出的页面。"""
        if not self._closing:
            self._form_controller._refresh_reading_icons()

    @staticmethod
    def _filter_minimum_width(widget) -> int:
        return LiveLogcatForm._filter_minimum_width(widget)

    def _reflow_filters(self) -> None:
        return (
            getattr(self, "_form_controller", None) or LiveLogcatForm(self)
        )._reflow_filters()

    def _apply_action_button_styles(self) -> None:
        return (
            getattr(self, "_form_controller", None) or LiveLogcatForm(self)
        )._apply_action_button_styles()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # 宿主在 show 之后才可能把最终宽度交给新页。首帧前不能等到零延迟定时器，
        # 首帧后的连续拖动仍交给表单合并重排。
        if self._awaiting_first_paint and not self._reflowing_filters:
            self._filter_reflow_timer.stop()
            self._reflow_filters()
            return
        return (
            getattr(self, "_form_controller", None) or LiveLogcatForm(self)
        ).resizeEvent(event)

    def showEvent(self, event):
        super().showEvent(event)
        self._awaiting_first_paint = True
        self._filter_reflow_timer.stop()
        self._reflow_filters()

    def paintEvent(self, event):
        self._awaiting_first_paint = False
        super().paintEvent(event)

    def _set_running_actions(self, running: bool, *, stopping: bool = False) -> None:
        if self._supervisor_task_id and self._supervisor_task_id != self._session_task_revision:
            self._session_task_revision = self._supervisor_task_id
            self._session_task_failed = False
        return (
            getattr(self, "_form_controller", None) or LiveLogcatForm(self)
        )._set_running_actions(running, stopping=stopping)

    def task_snapshot(self) -> SessionTaskSnapshot | None:
        """capture worker 只有实际释放后才解除活动，不把查询或导出计为采集。"""
        if self._supervisor_task_id and self._supervisor_task_id != self._session_task_revision:
            self._session_task_revision = self._supervisor_task_id
            self._session_task_failed = False
        if not self._session_task_revision:
            return None
        owned = self.worker is not None
        capture_state = self._stream_controller._empty_capture_state
        if self._session_task_failed or owned and capture_state in {
            "failed", "start_failed", "cleanup_pending",
        }:
            state = "failed"
        elif not owned:
            state = "cancelled"
        elif self._logcat_stopping or self._closing:
            state = "stopping"
        elif capture_state == "starting":
            state = "starting"
        else:
            state = "running"
        detail = {
            "starting": tr("正在启动日志采集"),
            "running": tr("日志采集运行中"),
            "stopping": tr("正在停止日志采集并等待资源释放"),
            "failed": tr("日志采集或清理失败，请返回来源查看原因"),
            "cancelled": tr("日志采集已停止"),
        }[state]
        return SessionTaskSnapshot(
            self._session_task_key, self._session_task_revision, "logcat", state, owned,
            owned and not self._closing and self.stop_action.isEnabled(), (tr("设备"),), detail,
        )

    def request_task_stop(self, expected_revision: str) -> bool:
        """校验原 capture 版本后只调用原异步停止入口，不改变设备选择。"""
        snapshot = self.task_snapshot()
        if (snapshot is None or snapshot.revision != expected_revision
                or not snapshot.resource_owned or not snapshot.stop_enabled):
            return False
        self._stop()
        return True

    # ── 流式控制器委托 wrapper ─────────────────────────────────────────

    def _min_level(self):
        return (getattr(self, "_stream_controller", None) or LiveLogcatStream(self))._min_level()

    def _passes(self, level: str) -> bool:
        return (
            getattr(self, "_stream_controller", None) or LiveLogcatStream(self)
        )._passes(level)

    def _rebuild(self):
        return (getattr(self, "_stream_controller", None) or LiveLogcatStream(self))._rebuild()

    def _update_content_actions(self, has_visible_content: bool | None = None):
        return (
            getattr(self, "_stream_controller", None) or LiveLogcatStream(self)
        )._update_content_actions(has_visible_content)

    def _submit_package_filter(self):
        return (
            getattr(self, "_stream_controller", None) or LiveLogcatStream(self)
        )._submit_package_filter()

    def _apply_package_filter(self, package: str):
        return (
            getattr(self, "_stream_controller", None) or LiveLogcatStream(self)
        )._apply_package_filter(package)

    def _fetch_current_pkg(self):
        return (
            getattr(self, "_stream_controller", None) or LiveLogcatStream(self)
        )._fetch_current_pkg()

    @Slot()
    def toggle_capture(self):
        """停止期间不接受第二次操作，未勾选设备仍可停止已开启的采集。"""
        if self._closing or self._logcat_stopping:
            return
        if self.stop_action.isEnabled():
            self.stop_action.trigger()
        elif self.start_action.isEnabled():
            self.start_action.trigger()

    def _start(self):
        return (getattr(self, "_stream_controller", None) or LiveLogcatStream(self))._start()

    def _stop(self):
        return (getattr(self, "_stream_controller", None) or LiveLogcatStream(self))._stop()

    def _clear(self):
        return (getattr(self, "_stream_controller", None) or LiveLogcatStream(self))._clear()

    def _toggle_wrap(self):
        return (getattr(self, "_stream_controller", None) or LiveLogcatStream(self))._toggle_wrap()

    def _export(self):
        return (getattr(self, "_stream_controller", None) or LiveLogcatStream(self))._export()

    def register_shutdown_tasks(self, supervisor, *, owner_id: str, task_prefix: str):
        """向应用现有关闭屏障登记尚未完成的本地日志导出。"""
        return self._stream_controller.register_shutdown_tasks(
            supervisor, owner_id=owner_id, task_prefix=task_prefix,
        )

    @Slot(bool, str)  # type: ignore  # PySide6 stub 将 Slot 装饰器限定为单参函数
    def _on_export_completed(self, success: bool, message: str) -> None:
        """在页面所属 GUI 线程消费导出结果。"""
        self._stream_controller._on_export_completed(success, message)

    @Slot()
    def _on_export_finished(self) -> None:
        """在页面所属 GUI 线程复核导出 join 并释放其归属。"""
        self._stream_controller._on_export_finished()

    @Slot(object)  # type: ignore  # PySide6 stub 将 Slot 装饰器限定为单参函数
    def _on_lines_signal(self, batch: LogcatBatch):
        return (
            getattr(self, "_stream_controller", None) or LiveLogcatStream(self)
        )._on_lines_signal(batch)

    @Slot(int)  # type: ignore  # PySide6 stub 将 Slot 装饰器限定为单参函数
    def _on_dropped_signal(self, count: int):
        return (
            getattr(self, "_stream_controller", None) or LiveLogcatStream(self)
        )._on_dropped_signal(count)

    @Slot(str)  # type: ignore  # PySide6 stub 将 Slot 装饰器限定为单参函数
    def _on_worker_status_signal(self, message: str):
        return (
            getattr(self, "_stream_controller", None) or LiveLogcatStream(self)
        )._on_worker_status_signal(message)

    @Slot(object)  # type: ignore  # PySide6 stub 将 Slot 装饰器限定为单参函数
    def _on_worker_terminated_signal(self, result: LogcatTermination):
        return (
            getattr(self, "_stream_controller", None) or LiveLogcatStream(self)
        )._on_worker_terminated_signal(result)

    @Slot()
    def _on_worker_finished_signal(self):
        return (
            getattr(self, "_stream_controller", None) or LiveLogcatStream(self)
        )._on_worker_finished_signal()

    @Slot()
    def _on_pkg_worker_finished_signal(self):
        return (
            getattr(self, "_stream_controller", None) or LiveLogcatStream(self)
        )._on_pkg_worker_finished_signal()

    def _on_line(self, text: str, level: str, pid: int = 0):
        return (getattr(self, "_stream_controller", None) or LiveLogcatStream(self))._on_line(
            text, level, pid
        )

    def _on_lines(self, worker: LogcatWorker, batch: LogcatBatch):
        return (
            getattr(self, "_stream_controller", None) or LiveLogcatStream(self)
        )._on_lines(worker, batch)

    def _on_dropped(self, worker: LogcatWorker, count: int):
        return (
            getattr(self, "_stream_controller", None) or LiveLogcatStream(self)
        )._on_dropped(worker, count)

    def _schedule_line_flush(self):
        return (
            getattr(self, "_stream_controller", None) or LiveLogcatStream(self)
        )._schedule_line_flush()

    def _flush_pending_lines(self):
        return (
            getattr(self, "_stream_controller", None) or LiveLogcatStream(self)
        )._flush_pending_lines()

    def _on_status(self, msg: str):
        return (getattr(self, "_stream_controller", None) or LiveLogcatStream(self))._on_status(msg)

    def _on_worker_status(self, worker: LogcatWorker, msg: str):
        return (
            getattr(self, "_stream_controller", None) or LiveLogcatStream(self)
        )._on_worker_status(worker, msg)

    def _on_worker_terminated(self, worker: LogcatWorker, result: LogcatTermination):
        if (self.worker is worker and not self._closing
                and not self._logcat_stop_result_received
                and result.kind is not LogcatTerminationKind.CANCELLED):
            self._session_task_failed = True
        return (
            getattr(self, "_stream_controller", None) or LiveLogcatStream(self)
        )._on_worker_terminated(worker, result)

    # ── 生命周期控制器委托 wrapper ─────────────────────────────────────

    def _on_task_stopped(self, result: TaskStopResult):
        if (result.owner_id == self._supervisor_owner_id
                and result.task_id == self._supervisor_task_id
                and result.disposition in {StopDisposition.TIMED_OUT, StopDisposition.FAILED}):
            self._session_task_failed = True
        return (
            getattr(self, "_lifecycle_controller", None) or LiveLogcatLifecycle(self)
        )._on_task_stopped(result)

    def _on_current_pkg(self, package: str):
        return (
            getattr(self, "_lifecycle_controller", None) or LiveLogcatLifecycle(self)
        )._on_current_pkg(package)

    def _release_pkg_worker(self, worker: CurrentPackageWorker) -> bool:
        return (
            getattr(self, "_lifecycle_controller", None) or LiveLogcatLifecycle(self)
        )._release_pkg_worker(worker)

    def _on_pkg_worker_finished(self, worker: CurrentPackageWorker):
        return (
            getattr(self, "_lifecycle_controller", None) or LiveLogcatLifecycle(self)
        )._on_pkg_worker_finished(worker)

    def _release_logcat_worker(self, worker: LogcatWorker) -> bool:
        return (
            getattr(self, "_lifecycle_controller", None) or LiveLogcatLifecycle(self)
        )._release_logcat_worker(worker)

    def _on_worker_finished(self, worker: LogcatWorker | None = None):
        return (
            getattr(self, "_lifecycle_controller", None) or LiveLogcatLifecycle(self)
        )._on_worker_finished(worker)

    def _poll_worker_release(self) -> None:
        return (
            getattr(self, "_lifecycle_controller", None) or LiveLogcatLifecycle(self)
        )._poll_worker_release()

    def _owner_residual_tasks(self):
        return (
            getattr(self, "_lifecycle_controller", None) or LiveLogcatLifecycle(self)
        )._owner_residual_tasks()

    def _schedule_cleanup_recheck(self) -> None:
        return (
            getattr(self, "_lifecycle_controller", None) or LiveLogcatLifecycle(self)
        )._schedule_cleanup_recheck()

    def _poll_close_cleanup(self) -> None:
        return (
            getattr(self, "_lifecycle_controller", None) or LiveLogcatLifecycle(self)
        )._poll_close_cleanup()

    def _prune_stopped_owner_tasks(self, residual) -> None:
        return (
            getattr(self, "_lifecycle_controller", None) or LiveLogcatLifecycle(self)
        )._prune_stopped_owner_tasks(residual)

    def _try_finalize_close(self, trigger: str, *, log_deferred: bool = True) -> bool:
        return (
            getattr(self, "_lifecycle_controller", None) or LiveLogcatLifecycle(self)
        )._try_finalize_close(trigger, log_deferred=log_deferred)

    def _on_owner_stopped(self, owner_id: str, results):
        return (
            getattr(self, "_lifecycle_controller", None) or LiveLogcatLifecycle(self)
        )._on_owner_stopped(owner_id, results)

    def _on_application_stopped(self, results, residual):
        return (
            getattr(self, "_lifecycle_controller", None) or LiveLogcatLifecycle(self)
        )._on_application_stopped(results, residual)

    def _disconnect_worker(self, worker: LogcatWorker, *, keep_finished: bool = False):
        return (
            getattr(self, "_lifecycle_controller", None) or LiveLogcatLifecycle(self)
        )._disconnect_worker(worker, keep_finished=keep_finished)

    def _disconnect_pkg_worker(
        self,
        worker: CurrentPackageWorker,
        *,
        keep_finished: bool = False,
    ):
        return (
            getattr(self, "_lifecycle_controller", None) or LiveLogcatLifecycle(self)
        )._disconnect_pkg_worker(worker, keep_finished=keep_finished)

    def closeEvent(self, event):
        """先隐藏并清理后台资源，完成后再释放页面会话。"""
        export_worker = getattr(self._stream_controller, "_export_worker", None)
        export_pending = export_worker is not None
        if self._close_ready:
            if export_pending:
                event.ignore()
                return
            self._debug_lifecycle("close_accepted")
            event.accept()
            super().closeEvent(event)
            self._emit_dispose_ready()
            return
        if self._close_pending:
            if export_pending:
                self.hide()
            self._debug_lifecycle("close_ignored", reason="cleanup_pending")
            event.ignore()
            return
        self._debug_lifecycle(
            "close_requested",
            package_worker_active=bool(
                self._pkg_worker is not None and self._pkg_worker.isRunning()
            ),
            worker_active=bool(self.worker is not None and self.worker.is_active()),
            export_pending=export_pending,
        )
        self._close_pending = True
        self._closing = True
        self.reports.reset_cleanup()
        if self._app_picker is not None:
            self._app_picker.close()
        if export_pending:
            # 页面先隐藏，但仍要走下方停止 worker/supervisor 的完整状态机；
            # 仅等待导出线程结束而不停日志流会留下隐藏的泄漏页面。
            self.hide()
            event.ignore()
        should_stop_owner = False
        self._stream_controller._cancel_render()
        self._worker_release_timer.stop()
        safe_disconnect(BaseStyles.theme_changed, self._apply_theme)
        safe_disconnect(BaseStyles.fonts_changed, self._apply_theme)
        safe_disconnect(BaseStyles.accent_color_changed, self._refresh_reading_icons)
        self._form_controller._material.stop()
        safe_disconnect(self._task_supervisor.task_stopped, self._on_task_stopped)
        if self.worker:
            w = self.worker
            if w.is_active():
                # 数据信号停止进入界面，但 finished 槽必须保留为真实资源屏障。
                self._disconnect_worker(w, keep_finished=True)
                should_stop_owner = True
            else:
                self._release_logcat_worker(w)
        if self._pkg_worker:
            w = self._pkg_worker
            if w.isRunning():
                self._disconnect_pkg_worker(w, keep_finished=True)
                should_stop_owner = True
            else:
                self._release_pkg_worker(w)
        residual = self._owner_residual_tasks()
        if should_stop_owner or residual:
            # 关闭动作必须立即反馈，但 QObject 要保留到线程和进程停止完成。
            self._owner_cleanup_requested = True
            self._debug_lifecycle(
                "hidden_for_cleanup",
                residual_count=len(residual),
            )
            event.ignore()
            self.hide()
            owner_stop_started = self._task_supervisor.stop_owner_async(
                self._supervisor_owner_id,
                deadline=6.0,
            )
            if owner_stop_started is False:
                self._application_cleanup_fallback = True
                self._debug_lifecycle("waiting_for_application_stop")
            return
        if export_pending:
            # 导出线程结束后由 _on_export_finished 再调用 _try_finalize_close。
            event.ignore()
            return
        self._close_ready = True
        self._debug_lifecycle("close_accepted", reason="no_active_resource")
        safe_disconnect(self._task_supervisor.owner_stopped, self._on_owner_stopped)
        safe_disconnect(
            self._task_supervisor.application_stopped,
            self._on_application_stopped,
        )
        super().closeEvent(event)
        self._emit_dispose_ready()

    def _emit_dispose_ready(self) -> None:
        if self._dispose_emitted:
            return
        self._dispose_emitted = True
        self.dispose_ready.emit(self.property("session_generation"))
