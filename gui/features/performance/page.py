"""提供 MobilePerf 启停控制、状态展示和 Perfetto 入口。"""

from __future__ import annotations

import os
import re
import threading
import time
from uuid import uuid4

from PySide6.QtCore import QEvent, QSize, Qt, QThread, QTimer, QUrl, Signal
from PySide6.QtGui import QAction, QDesktopServices, QFontMetrics
from PySide6.QtWidgets import (
    QCheckBox,
    QFileDialog,
    QLineEdit,
    QPushButton,
    QStackedWidget,
    QStyle,
    QStyleOptionFrame,
    QWidget,
)
from PySide6.QtWidgets import (
    QPlainTextEdit as QPlainTextEdit,
)
from qfluentwidgets import (
    BodyLabel,
    HeaderCardWidget,
    InfoBadge,
    InfoLevel,
    ProgressBar,
    PushButton,
)

from core.settings_manager import AppSettings, save_directory_candidate
from core.tasks.supervision import ThreadedShutdownTask
from gui.adapters.thread_lifecycle import thread_active
from gui.dialogs.fluent_dialog import FluentMessageBox
from gui.dialogs.lifecycle import (
    QThreadGroupShutdownTask,
    alive_callback,
    is_qobject_alive,
    safe_disconnect,
)
from gui.i18n import tr
from gui.session_tasks import SessionTaskSnapshot
from gui.styles import BaseStyles
from gui.styles.icon_loader import cached_fluent_icon, get_fluent_icon, get_themed_icon
from gui.styles.reading_surface import stop_reading_surface
from gui.styles.typography import FontRole
from gui.widgets.collapsible_tools import ContentReveal
from gui.widgets.content_section import ContentSection
from gui.widgets.performance_progress import PerformanceProgress
from gui.widgets.performance_sessions import PerformanceSnapshot
from gui.widgets.preset_spin_box import StrictIntComboBox, StrictIntLineEdit
from gui.widgets.run_preset_bar import RunPresetBar
from models.base.focus_detector import detect_current_package
from services.mobileperf_runner import MobilePerfResourceSnapshot, MobilePerfRunner
from services.performance.config import MobilePerfRunConfig, normalize_local_path

from .form import (
    CONFIG_HINTS,
    MONKEY_PERCENT_FIELDS,
    PerformanceLauncherForm,
    _PerformanceLogView,
)
from .library import PerformanceLibrary
from .log import PerformanceLauncherLog
from .run import PerformanceLauncherRun

__all__ = ["CONFIG_HINTS", "MONKEY_PERCENT_FIELDS", "PerformancePage"]


class CurrentPackageWorker(QThread):
    package_ready = Signal(str)
    log_ready = Signal(str, str)

    def __init__(self, device_ip: str):
        super().__init__()
        self.device_ip = device_ip
        self._device_admission_revision = 0

    def run(self):
        if self.isInterruptionRequested():
            return
        try:
            result = detect_current_package(
                self.device_ip, cancelled=self.isInterruptionRequested,
            )
        except Exception as exc:
            if not self.isInterruptionRequested():
                self.log_ready.emit("ERROR", f"Get current package failed: {exc}")
            return
        if self.isInterruptionRequested():
            return
        if result.get("success") and result.get("package_name"):
            self.package_ready.emit(result["package_name"])
        else:
            self.log_ready.emit(
                "WARNING",
                result.get("error") or "No foreground package found",
            )


class PerformancePage(QWidget):
    """嵌入 System 分区，针对一个稳定设备会话管理 MobilePerf 采集。"""

    LOG_RENDER_DEBOUNCE_MS = 50
    IMMEDIATE_LOG_BATCH_SIZE = 100
    MAX_PENDING_LOG_ROWS = 2000
    log_received = Signal(str, str)
    runner_finished = Signal()
    session_state_changed = Signal()
    dispose_ready = Signal(object)
    # 可见高度动画在 GUI 线程同步通知工作区；宿主在同一帧更新滚动范围。
    workspace_geometry_changed = Signal()

    # 表单与动作区控件在控制器中创建，此处提供类级类型声明供跨控制器解析。
    log_view: _PerformanceLogView
    save_path_edit: QLineEdit
    get_package_btn: QPushButton
    package_edit: QLineEdit
    package_feedback: BodyLabel
    frequency_input: StrictIntComboBox
    timeout_input: StrictIntComboBox
    dumpheap_input: StrictIntComboBox
    monkey_check: QCheckBox
    exception_edit: QLineEdit
    phone_log_edit: QLineEdit
    result_action: QAction
    progress_bar: ProgressBar
    start_btn: QPushButton
    stop_btn: QPushButton
    monkey_throttle_combo: StrictIntComboBox
    monkey_seed_edit: StrictIntLineEdit
    monkey_pct_combos: dict[str, StrictIntComboBox]
    perfetto_action: QAction
    serialnum_label: BodyLabel
    # 页头控件由 PerformanceLauncherForm 注入；此处声明类型供 pyright 与
    # 主题刷新方法稳定引用（视觉重设计新增，不影响任何既有契约）。
    header_card: QWidget
    dialog_title: BodyLabel
    dialog_subtitle: BodyLabel
    status_badge: InfoBadge
    status_label: BodyLabel
    _chart_stack: QStackedWidget
    run_preset_bar: RunPresetBar
    progress_display: PerformanceProgress
    monkey_ignore_crashes: QCheckBox
    monkey_ignore_timeouts: QCheckBox
    monkey_ignore_security: QCheckBox
    monkey_kill_after_error: QCheckBox
    _monkey_reveal: ContentReveal
    _config_group: QWidget
    _configuration_group: QWidget
    _results_group: ContentSection

    def __init__(self, device_ip: str = "", package_name: str = "", parent=None):
        super().__init__(parent)
        self._form_controller = PerformanceLauncherForm(self)
        self._run_controller = PerformanceLauncherRun(self)
        self._log_controller = PerformanceLauncherLog(self)
        self._library_controller = PerformanceLibrary(self)
        self.device_ip = device_ip
        self._device_connected = bool(device_ip)
        self._device_selected = True
        self._device_admission_revision = 0
        self._runner = MobilePerfRunner()
        # 自动填入时保留设置原值。显式选择同一路径也不应再按全局目录回退。
        self._automatic_save_directory: str | None = AppSettings.instance().get(
            "save_directory", "",
        )
        self._session_task_key = f"session:performance:{uuid4().hex}"
        self._session_task_run_id: str | None = None
        self._session_task_terminal: tuple[int, str] | None = None
        self._session_task_resources: tuple[int, MobilePerfResourceSnapshot] | None = None
        self._package_worker: CurrentPackageWorker | None = None
        self._package_query_succeeded = False
        self._stop_thread: threading.Thread | None = None
        self._shutdown_registered = False
        self._last_result_root = ""
        self._closing = False
        self._runner_finished_handled = True
        self._stopping = False
        self._status_state = "idle"
        self._run_started_at: float | None = None
        self._run_duration_seconds = 0
        self._run_elapsed_seconds = 0
        self._run_cancel_requested = False
        self._max_log_lines = self._configured_log_max_lines()
        self._pending_log_rows: list[str] = []
        self._pending_log_scroll_to_bottom = False
        self._applied_theme_signature: tuple[str, str, float, int] | None = None
        self._configuration_locked = False
        self._committing_workspace_geometry = False
        self._view_active = False
        self._dispose_ready_state = False
        self._dispose_emitted = False
        self._disposing_package_workers: list[CurrentPackageWorker] = []
        self._log_flush_timer = QTimer(self)
        self._log_flush_timer.setSingleShot(True)
        self._log_flush_timer.timeout.connect(self._flush_pending_logs)
        self._theme_sync_timer = QTimer(self)
        self._theme_sync_timer.setInterval(750)
        self._theme_sync_timer.timeout.connect(self._sync_theme_state)
        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(1000)
        self._poll_timer.timeout.connect(self._poll_runner)
        self._dispose_poll_timer = QTimer(self)
        self._dispose_poll_timer.setSingleShot(True)
        self._dispose_poll_timer.timeout.connect(self._poll_dispose_ready)
        self.setWindowTitle(
            tr("Performance - {value0}").format(value0=device_ip)
            if device_ip
            else tr("Performance")
        )
        self.setWindowIcon(get_themed_icon("speedometer.svg"))
        self.setMinimumSize(0, 0)
        self.log_received.connect(self._append_log)
        self.runner_finished.connect(self._on_runner_finished)

        self._build_ui(package_name)
        self._monkey_reveal.geometry_changed.connect(self._commit_workspace_geometry)
        self.package_edit.textEdited.connect(self._on_package_edited)
        from .result_tasks import PerformanceResultLoader
        self._result_loader = PerformanceResultLoader(self)
        # 图表视图注入双视图栈，运行结束后由 _mark_runner_finished 加载指标。
        from gui.widgets.perf_chart_view import PerfChartView

        self.chart_view = PerfChartView(self)
        self.chart_status = BodyLabel("", self.chart_view)
        chart_layout = self.chart_view.layout()
        if chart_layout is not None:
            chart_layout.addWidget(self.chart_status)
        chart_stack = getattr(self, "_chart_stack", None)
        if chart_stack is not None:
            chart_stack.addWidget(self.chart_view)
        self._apply_theme()
        self._config_group.installEventFilter(self)
        BaseStyles.theme_changed.connect(self._apply_theme)
        BaseStyles.fonts_changed.connect(self._apply_theme)

    def prepare_for_workspace(self) -> None:
        """让主工作区成为唯一纵向滚动所有者。"""

        self._form_controller.use_workspace_scroll_container()
        self.set_device_selected(False)

    def eventFilter(self, watched, event) -> bool:
        if (event.type() == QEvent.Type.Resize and watched is self._config_group
                and event.size().width() != event.oldSize().width() and watched.isVisible()):
            self._commit_workspace_geometry(width_changed=True)
        return super().eventFilter(watched, event)

    def _commit_workspace_geometry(self, *, width_changed: bool = False) -> None:
        """逐层落实当前参数帧，再让宿主同步尺寸；不进入嵌套事件循环。"""
        if self._closing or self._committing_workspace_geometry:
            return
        self._committing_workspace_geometry = True
        try:
            if width_changed:
                self._form_controller.sync_width_layout()
            parent = self._monkey_reveal.parentWidget()
            while parent is not None:
                layout = parent.layout()
                if layout is not None:
                    layout.invalidate()
                    layout.activate()
                parent.updateGeometry()
                if parent is self:
                    break
                parent = parent.parentWidget()
            self.workspace_geometry_changed.emit()
        finally:
            self._committing_workspace_geometry = False

    def activate(self, payload=None) -> None:
        """恢复页面外观刷新；已运行采集不会因返回页面而重启。"""

        if self._closing:
            return
        self._view_active = True
        self.progress_display.set_animation_enabled(True)
        if isinstance(payload, dict):
            parameters = payload.get("run_parameters")
            if isinstance(parameters, dict):
                self.apply_run_parameters(parameters)
            else:
                package = str(payload.get("package_name", "") or "").strip()
                if package and not self._configuration_locked:
                    # 导航选定的目标与手动编辑同样优先于排队中的前台查询。
                    self._on_package_edited()
                    self.package_edit.setText(package)
        self._sync_theme_state(force=True)
        self._theme_sync_timer.start()
        self.show()
        self._flush_pending_logs()

    def deactivate(self, _reason: str = "navigation") -> None:
        """停止隐藏页的主题与日志绘制，保留采集和有界日志缓冲。"""

        scrollbar = self.log_view.verticalScrollBar()
        self._pending_log_scroll_to_bottom = scrollbar.value() >= scrollbar.maximum() - 20
        self._view_active = False
        self.progress_display.set_animation_enabled(False)
        self._monkey_reveal.finish()
        self._theme_sync_timer.stop()
        self._log_flush_timer.stop()

    def set_run_library(self, controller) -> None:
        """接入主窗口拥有的本地结果库，页面不自行创建存储。"""
        self._library_controller.set_library(controller)

    def capture_run_parameters(self) -> dict | None:
        """校验并取得可复用参数，不保存会话设备身份。"""
        return self._library_controller.capture_parameters()

    def apply_run_parameters(self, parameters: dict) -> None:
        """仅在空闲时载入方案或历史参数，不自动启动采集。"""
        self._library_controller.apply_parameters(parameters)

    def archive_finished_run(self) -> None:
        """真实进程停止后幂等归档，供应用关闭屏障在结果库排空之前调用。"""
        if self._run_controller.starting:
            return
        self._library_controller.finish()

    def set_device_connected(self, connected: bool) -> None:
        """显示固定设备会话的在线状态，并阻止新的离线采集请求。"""

        connected = bool(connected and self.device_ip)
        if not connected and self._device_connected:
            self._invalidate_package_query()
        self._device_connected = connected
        if not connected:
            self._run_controller.cancel_start()
        self._sync_device_actions()

    def _can_operate_device(self) -> bool:
        """采集与包名查询共用当前选择准入；已有采集停止不依赖此状态。"""
        return bool(
            self.device_ip
            and self._device_connected
            and self._device_selected
            and not self._closing
        )

    def _invalidate_package_query(self) -> None:
        """设备资格或用户输入变化后，不再接受原查询的晚到结果。"""
        self._device_admission_revision += 1
        worker = self._package_worker
        if worker is not None:
            worker.requestInterruption()

    def _on_package_edited(self) -> None:
        """手动编辑优先于未完成查询，重新输入相同包名也不能复活旧结果。"""
        self._invalidate_package_query()
        self.package_feedback.hide()

    def set_device_selected(self, selected: bool) -> None:
        """由宿主投影固定设备是否被全局勾选，不改已有采集目标。"""
        selected = bool(selected)
        if not selected and self._device_selected:
            self._invalidate_package_query()
        self._device_selected = selected
        if not selected:
            self._run_controller.cancel_start()
        self._sync_device_actions()

    def _sync_device_actions(self) -> None:
        running = self._configuration_locked or self._runner.is_running()
        allowed = self._can_operate_device()
        self.start_btn.setEnabled(allowed and not running)
        self.get_package_btn.setEnabled(
            allowed
            and not running
            and self._package_worker is None
        )
        self.status_badge.setText(tr("设备在线") if self._device_connected else tr("设备离线"))
        self.status_badge.setLevel(
            InfoLevel.SUCCESS if self._device_connected else InfoLevel.ERROR
        )
        if not self._device_connected and not running:
            self._set_status(tr("Device offline"), "failed")
        elif not self._device_selected and not running:
            self._set_status(tr("请在顶部勾选当前设备后操作"), "idle")
        elif not running and self.status_label.text() in (
            tr("Device offline"), tr("请在顶部勾选当前设备后操作")
        ):
            self._set_status(tr("Idle"), "idle")

    def request_dispose(self, _reason: str = "user") -> bool:
        """请求异步停止页面资源，并在真实资源归零后通知宿主。"""

        if self._dispose_ready_state:
            return True
        if not self._closing:
            self._begin_dispose()
        self._poll_dispose_ready()
        return self._dispose_ready_state

    # ── 表单控制器委托 wrapper ──────────────────────────────────────────

    def _build_ui(self, package_name):
        return self._form_controller._build_ui(package_name)

    def _load_chart_metrics(self, result_dir: str) -> None:
        """兼容显式载入入口，解析仍进入页面串行后台队列。"""
        from types import SimpleNamespace

        from services.performance.results import PerformanceArtifacts
        if not result_dir:
            self.chart_view.clear()
            return
        self._result_loader.invalidate()
        self.chart_status.setText(tr("Loading chart…"))
        self._result_loader.submit(
            SimpleNamespace(discover=lambda: PerformanceArtifacts(result_dir)),
            present_result=False,
        )

    def _build_config_section(self, package_name):
        return self._form_controller._build_config_section(package_name)

    def _build_monkey_row(self):
        return self._form_controller._build_monkey_row()

    def _inline_label(self, text, tooltip=""):
        return self._form_controller._inline_label(text, tooltip)

    @staticmethod
    def _unit_label(text, semantic_name=None):
        return PerformanceLauncherForm._unit_label(text, semantic_name)

    def _monkey_option_widgets(self):
        return self._form_controller._monkey_option_widgets()

    def _on_monkey_enabled_changed(self, checked):
        return self._form_controller._on_monkey_enabled_changed(checked)

    @staticmethod
    def _numeric_editor(field):
        return PerformanceLauncherForm._numeric_editor(field)

    def _update_monkey_total(self, *_args):
        return self._form_controller._update_monkey_total(*_args)

    def _collect_monkey_config(self):
        return self._form_controller._collect_monkey_config()

    def _add_config_row(self, grid, row, key, field, hint):
        return self._form_controller._add_config_row(grid, row, key, field, hint)

    @staticmethod
    def _apply_hint(widget, hint):
        return PerformanceLauncherForm._apply_hint(widget, hint)

    def _row_widget(self, *widgets):
        return self._form_controller._row_widget(*widgets)

    def _build_log_view(self):
        return self._form_controller._build_log_view()

    def _build_actions(self):
        return self._form_controller._build_actions()

    def _enabled_numeric_inputs(self):
        return self._form_controller._enabled_numeric_inputs()

    def _all_numeric_inputs(self):
        return self._form_controller._all_numeric_inputs()

    def _set_configuration_enabled(self, enabled):
        return self._form_controller._set_configuration_enabled(enabled)

    def _commit_numeric_inputs(self):
        return self._form_controller._commit_numeric_inputs()

    def _sync_perfetto_button(self):
        return self._form_controller._sync_perfetto_button()

    def _sync_result_button(self):
        return self._form_controller._sync_result_button()

    # ── 运行控制器委托 wrapper ──────────────────────────────────────────

    def start_mobileperf(self):
        return self._run_controller.start_mobileperf()

    def stop_mobileperf(self):
        return self._run_controller.stop_mobileperf()

    @staticmethod
    def _stop_runner_worker(runner, error_callback, finished_callback):
        return PerformanceLauncherRun._stop_runner_worker(runner, error_callback, finished_callback)

    def _poll_runner(self):
        return self._run_controller._poll_runner()

    def _on_runner_finished(self):
        return self._run_controller._on_runner_finished()

    def _mark_runner_finished(self):
        return self._run_controller._mark_runner_finished()

    def _set_running(self, running):
        return self._run_controller._set_running(running)

    def _set_status(self, text, state):
        return self._run_controller._set_status(text, state)

    def _apply_status_style(self):
        return self._run_controller._apply_status_style()

    def _update_progress(self):
        return self._run_controller._update_progress()

    # ── 日志控制器委托 wrapper ──────────────────────────────────────────

    def _append_log(self, level, message):
        return self._log_controller._append_log(level, message)

    def _flush_pending_logs(self):
        return self._log_controller._flush_pending_logs()

    def _render_log_rows(self, rows):
        return self._log_controller._render_log_rows(rows)

    @staticmethod
    def _format_log_line(level, message):
        return PerformanceLauncherLog._format_log_line(level, message)

    @staticmethod
    def _configured_log_max_lines():
        return PerformanceLauncherLog._configured_log_max_lines()

    # ── Perfetto 与结果入口 ─────────────────────────────────────────────

    def _trigger_open_perfetto(self, _checked: bool = False) -> None:
        self.open_perfetto()

    def _trigger_open_result(self, _checked: bool = False) -> None:
        self.open_result()

    def _device_tag(self) -> str:
        return re.sub(r"[^A-Za-z0-9_.-]+", "_", self.device_ip.strip() or "unknown")

    def _with_device_suffix(self, path: str) -> str:
        path = normalize_local_path(path)
        if not path:
            # 留空时同样保留设备子目录，避免多台设备采集同一应用时共用输出。
            return self._default_save_path()
        tag = self._device_tag()
        if os.path.basename(path) == tag:
            return path
        return normalize_local_path(os.path.join(path, tag))

    def _default_save_path(self, configured: str | None = None) -> str:
        """只拼出表单路径，目录是否仍可用由启动线程核实。"""
        if configured is None:
            configured = str(AppSettings.instance().get("save_directory", ""))
        base = save_directory_candidate(configured)
        return os.path.normpath(os.path.join(base, "mobileperf", self._device_tag()))

    def _mark_save_path_explicit(self) -> None:
        self._automatic_save_directory = None

    def _default_directory_for_start(self) -> str | None:
        """清空时采用本次提交的最新设置，未编辑时沿用打开页面时所示的目录。"""
        if not self.save_path_edit.text().strip():
            return AppSettings.instance().get("save_directory", "")
        return self._automatic_save_directory

    def _pick_save_path(self):
        current = self.save_path_edit.text()
        if not current.strip():
            current = save_directory_candidate(AppSettings.instance().get("save_directory", ""))
        selected = QFileDialog.getExistingDirectory(
            self,
            tr("Select MobilePerf Result Directory"),
            current,
        )
        if selected:
            self._mark_save_path_explicit()
            self.save_path_edit.setText(self._with_device_suffix(selected))

    def fetch_current_package(self):
        if self._configuration_locked:
            return
        if self._package_worker is not None:
            return
        if not self._can_operate_device():
            self.log_received.emit("WARNING", tr("请先勾选并连接当前设备，再获取当前应用"))
            return
        self.get_package_btn.setEnabled(False)
        self.get_package_btn.setText(tr("读取中…"))
        self._package_query_succeeded = False
        self.package_feedback.setText(tr("正在读取当前应用…"))
        self.package_feedback.show()
        self.log_received.emit("INFO", tr("Fetching current package..."))
        worker = CurrentPackageWorker(self.device_ip)
        worker._device_admission_revision = self._device_admission_revision
        worker.package_ready.connect(self._on_current_package)
        worker.log_ready.connect(self.log_received.emit)
        worker.finished.connect(
            alive_callback(self, "_on_package_worker_finished", worker),
            Qt.ConnectionType.QueuedConnection,
        )
        self._package_worker = worker
        try:
            worker.start()
        except RuntimeError:
            # 线程启动失败不会发 finished；在此撤销引用并恢复按钮，允许用户重试。
            self._package_worker = None
            self.package_feedback.setText(tr("未能读取当前应用，请手动输入包名或重试。"))
            self.package_feedback.show()
            self._sync_device_actions()
            worker.deleteLater()

    def _on_current_package(self, package_name: str):
        if self._configuration_locked or not self._can_operate_device():
            return
        source = self.sender()
        if source is not None and getattr(
            source, "_device_admission_revision", 0
        ) != self._device_admission_revision:
            return
        self.package_edit.setText(package_name)
        self._package_query_succeeded = True
        self.package_feedback.setText(tr("已填入当前应用，可继续编辑包名。"))
        self.package_feedback.show()
        self.log_received.emit(
            "SUCCESS", tr("Current package: {value0}").format(value0=package_name)
        )

    def _on_package_worker_finished(self, worker: CurrentPackageWorker):
        """确认原生线程 join 后统一撤销引用并释放，拒绝重复或晚到回调。"""
        if self._package_worker is not worker and worker not in self._disposing_package_workers:
            return
        if self._package_worker_active(worker):
            QTimer.singleShot(25, alive_callback(self, "_on_package_worker_finished", worker))
            return
        if self._package_worker is worker:
            self._package_worker = None
            self.get_package_btn.setText(tr("获取当前应用"))
            if (
                worker._device_admission_revision != self._device_admission_revision
                or self._configuration_locked
                or not self._can_operate_device()
            ):
                self.package_feedback.hide()
            elif not self._package_query_succeeded:
                self.package_feedback.setText(tr("未能读取当前应用，请手动输入包名或重试。"))
                self.package_feedback.show()
        if self.get_package_btn:
            self._sync_device_actions()
        if worker in self._disposing_package_workers:
            self._disposing_package_workers.remove(worker)
        if is_qobject_alive(worker):
            worker.deleteLater()

    @staticmethod
    def _package_worker_active(worker: CurrentPackageWorker) -> bool:
        """finished 可能早于线程尾部清理，非阻塞 join 才能解除释放屏障。"""
        return thread_active(worker)

    def build_config(self, *, default_directory: str | None = None) -> MobilePerfRunConfig:
        """从表单冻结一次运行配置；保存路径会追加当前设备标记。

        配置跨模块流入 runner 与参数归档，启动后不得继续依赖可变控件值。
        """
        return MobilePerfRunConfig(
            device_id=self.device_ip.strip(),
            package=self.package_edit.text().strip(),
            frequency_seconds=self.frequency_input.value(),
            timeout_minutes=self.timeout_input.value(),
            dumpheap_minutes=self.dumpheap_input.value(),
            monkey_enabled=self.monkey_check.isChecked(),
            monkey_config=self._collect_monkey_config(),
            exception_keywords=self.exception_edit.text().split(";"),
            phone_log_paths=self.phone_log_edit.text().split(";"),
            save_path=(
                self._default_save_path(default_directory) if default_directory is not None
                else self._with_device_suffix(self.save_path_edit.text())
            ),
            mailbox="",
        )

    def open_result(self):
        path = self._last_result_root
        if not path or not os.path.isdir(path):
            FluentMessageBox.information(
                self,
                tr("Result Not Available"),
                tr("No MobilePerf result is available yet."),
            )
            self._update_result_action()
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(path))

    def _update_result_action(self):
        # 已验证的后台快照控制入口；用户实际打开时再检查文件是否仍存在。
        self.result_action.setEnabled(bool(self._last_result_root))

    @staticmethod
    def open_perfetto():
        QDesktopServices.openUrl(QUrl("https://ui.perfetto.dev/"))

    def _set_progress(self, percent: int):
        active = self._library_controller._active
        if active is not None:
            self._session_task_run_id = active.run_id
        value = max(0, min(100, int(percent)))
        self.progress_bar.setValue(value)
        self.progress_bar.setFormat(f"{value}%")
        self.progress_display.set_timing(
            self._run_elapsed_seconds, self._run_duration_seconds
        )
        self.session_state_changed.emit()

    def performance_snapshot(self) -> PerformanceSnapshot:
        """提供多设备列表的纯显示快照，隐藏页面沿用现有采集计时更新。"""
        return PerformanceSnapshot(
            state=self._status_state, status=self.status_label.text(),
            percent=self.progress_bar.value(), elapsed=self._run_elapsed_seconds,
            duration=self._run_duration_seconds, detail=self.progress_display.detail_label.text(),
        )

    def task_snapshot(self) -> SessionTaskSnapshot | None:
        """投影全部资源代次与本次归档屏障，最新报告完成不能解除旧残留义务。"""
        generation = self._run_controller._generation
        active = self._library_controller._active
        if active is not None:
            self._session_task_run_id = active.run_id
        starting = self._run_controller.starting
        provider = getattr(self._runner, "resource_snapshot", None)
        candidate = provider() if callable(provider) else None
        resources = candidate if isinstance(candidate, MobilePerfResourceSnapshot) else None
        if (resources is None and not starting and self._session_task_resources is not None
                and self._session_task_resources[0] == generation):
            resources = self._session_task_resources[1]
        terminal = (
            self._session_task_terminal[1]
            if self._session_task_terminal is not None
            and self._session_task_terminal[0] == generation else None
        )
        # 兼容注入 runner 尚无纯内存接口时，不执行可能阻塞或访问文件的旧查询。
        runner_owned = bool(resources.resource_owned) if resources is not None else (
            generation > 0 and terminal is None
        )
        runner_running = bool(resources.running) if resources is not None else False
        stop_thread = self._stop_thread
        stopping = stop_thread is not None and stop_thread.is_alive()
        # 页面承担所有代次的归档直到交付且实际 join；图表和资源探测没有归档身份。
        archives = {worker.active.run_id for worker in self._result_loader._workers
                    if worker.active is not None}
        finalizing = self._session_task_run_id in archives or (
            generation > 0 and not self._runner_finished_handled
        )
        owned = starting or runner_owned or stopping or finalizing or bool(archives)
        if generation == 0 and not owned:
            return None
        if owned and self._status_state == "warning":
            state = "failed"
        elif starting:
            state = "stopping" if self._run_cancel_requested else "starting"
        elif owned and (self._stopping or stopping):
            state = "stopping"
        elif runner_owned:
            state = "running" if runner_running else "stopping"
        elif finalizing:
            state = "finalizing"
        elif terminal == "succeeded" and self._run_cancel_requested:
            state = "cancelled"
        elif terminal is not None:
            state = terminal
        else:
            state = "cancelled"
        stop_enabled = not self._closing and not self._stopping and not stopping and (
            starting and not self._run_cancel_requested or runner_owned
        )
        detail = {
            "starting": tr("正在启动性能采集"),
            "running": tr("性能采集运行中"),
            "stopping": tr("正在停止采集或等待资源清理"),
            "finalizing": tr("采集已停止，正在整理结果"),
            "failed": tr("采集或资源清理未完成，请返回来源查看原因"),
            "succeeded": tr("性能采集已完成"),
            "cancelled": tr("性能采集已停止"),
        }[state]
        return SessionTaskSnapshot(
            self._session_task_key, str(generation), "performance", state, owned,
            bool(stop_enabled), (tr("设备"),), detail, self._session_task_run_id,
        )

    def _record_session_task_terminal(self, state: str) -> None:
        """只接受采集结果控制器交付的运行终态，设备在线状态不能改写历史。"""
        self._session_task_terminal = (self._run_controller._generation, state)

    def refresh_task_snapshot(self) -> None:
        """请求现有队列后台取证；GUI 不读取目录，不等待启动或资源清理。"""
        if not self._closing and not self._run_controller.starting:
            snapshot = self.task_snapshot()
            cached = self._session_task_resources
            if (snapshot is not None and snapshot.resource_owned and snapshot.state != "running"
                    and (cached is None or cached[0] != self._run_controller._generation)):
                self._result_loader.request_resource_probe()

    def _accept_session_resource_snapshot(
        self, snapshot: MobilePerfResourceSnapshot, generation: int,
    ) -> None:
        """仅在 GUI 线程接收同代后台证据，旧查询不能把新运行覆盖为空闲。"""
        if not self._closing and generation == self._run_controller._generation:
            self._session_task_resources = (generation, snapshot)

    def request_task_stop(self, expected_revision: str) -> bool:
        """仅对原页面当前代次调用既有停止入口；受理不等同于释放完成。"""
        snapshot = self.task_snapshot()
        if (snapshot is None or snapshot.revision != expected_revision
                or not snapshot.resource_owned or not snapshot.stop_enabled):
            return False
        self.stop_mobileperf()
        return True

    def _reset_progress(self):
        self._run_started_at = None
        self._run_duration_seconds = 0
        self._run_elapsed_seconds = 0
        self._set_progress(0)

    def _apply_monkey_control_widths(self):
        """按合法最大值设置稳定输入下限，缩窄时保留文字与单位的完整显示。"""
        if not hasattr(self, "monkey_throttle_combo"):
            return
        for field in self._all_numeric_inputs():
            field.ensurePolished()
            option = QStyleOptionFrame()
            field.initStyleOption(option)
            metrics = field.fontMetrics()
            margins = field.textMargins()
            # 下拉箭头已计入文字边距；另保留 QLineEdit 左右各 2px，边框和内距由样式度量。
            text_width = metrics.horizontalAdvance(str(field.maximum()))
            contents = QSize(text_width + margins.left() + margins.right() + 4, metrics.height())
            required = field.style().sizeFromContents(
                QStyle.ContentsType.CT_LineEdit, option, contents, field,
            )
            field.setMinimumWidth(max(96, required.width()))
        for field in (
            self.package_edit, self.save_path_edit, self.exception_edit, self.phone_log_edit,
        ):
            field.setMinimumWidth(96)

    def _apply_theme(self, _value=None):
        self._max_log_lines = self._configured_log_max_lines()
        self._flush_pending_logs()
        self.setFont(BaseStyles.font_for_role(FontRole.UI))
        # 独立页头保留设备状态；嵌入时由顶部设备栏提供相同信息。
        if hasattr(self, "header_card"):
            self.dialog_title.setFont(BaseStyles.font_for_role(FontRole.TITLE))
            self.dialog_subtitle.setFont(BaseStyles.font_for_role(FontRole.UI))
            self.status_badge.setFont(BaseStyles.font_for_role(FontRole.UI))
            has_device = bool(self.device_ip and self._device_connected)
            self.status_badge.setText(tr("设备在线") if has_device else tr("未连接设备"))
            self.status_badge.setLevel(InfoLevel.SUCCESS if has_device else InfoLevel.INFOAMTION)
        self.log_view.document().setMaximumBlockCount(self._max_log_lines)
        self._apply_widget_fonts()
        if hasattr(self, "chart_view"):
            self.chart_view._sync_theme_state()
        self._apply_status_style()
        if hasattr(self, "monkey_total_label"):
            self._update_monkey_total()
            self._apply_monkey_control_widths()
        for button in self.findChildren(QPushButton):
            icon_name = button.property("iconName")
            if icon_name:
                icon = get_fluent_icon(icon_name)
                if isinstance(button, PushButton):
                    button.setIcon(cached_fluent_icon(icon))
                else:
                    button.setIcon(icon.qicon())
        self.perfetto_action.setIcon(get_themed_icon("speedometer.svg"))
        self.result_action.setIcon(get_themed_icon("folder-open.svg"))
        self._applied_theme_signature = self._theme_signature()

    def _apply_widget_fonts(self):
        # 解析回退字体会枚举系统字库，只在本轮遍历中复用。控件局部样式在各自副本上调整。
        fonts = {role.value: BaseStyles.font_for_role(role) for role in FontRole}
        default_font = fonts[FontRole.UI.value]
        self.setFont(default_font)
        for widget in self.findChildren(QWidget):
            role = widget.property("fontRole")
            font = fonts.get(role, default_font) if isinstance(role, str) else default_font
            widget.setFont(font)
            if isinstance(widget, (QPushButton, QLineEdit, QCheckBox)):
                safe_height = max(
                    QFontMetrics(font).height() + 10, widget.minimumSizeHint().height()
                )
                if widget.minimumHeight() == widget.maximumHeight():
                    widget.setMaximumHeight(16_777_215)
                widget.setMinimumHeight(safe_height)
        for widget in (
            self.package_edit,
            self.exception_edit,
            self.phone_log_edit,
            self.save_path_edit,
            self.serialnum_label,
        ):
            widget.setFont(fonts[FontRole.MONO.value])
        # 同行的包名查询按钮可能高于输入框，统一计划字段高度以保持输入中心对齐。
        plan_controls = (
            self.package_edit, self.get_package_btn, self.frequency_input, self.timeout_input,
        )
        plan_height = max(
            max(widget.fontMetrics().height() + 10, widget.minimumSizeHint().height())
            for widget in plan_controls
        )
        for widget in plan_controls:
            widget.setMinimumHeight(plan_height)
        # 字体遍历后只恢复区块标题的字重，字段标签保持普通正文层级。
        for label in self.findChildren(QWidget):
            if label.objectName() == "dialogTitle" or label.property("performanceSectionTitle"):
                font = label.font()
                font.setBold(True)
                label.setFont(font)
        for card in self.findChildren(HeaderCardWidget):
            # 开放分区按标题和动作自然测高，传统卡片保留既有页头留白。
            if not isinstance(card, ContentSection):
                card.headerView.setFixedHeight(
                    max(48, card.headerLabel.fontMetrics().height() + 32)
                )
        log_font = fonts[FontRole.LOG.value]
        self.log_view.setFont(log_font)
        self.log_view.viewport().setFont(log_font)
        self.log_view.document().setDefaultFont(log_font)
        self.log_view.set_hint_font(default_font)
        # 只采用当前结果视图的测高，避免隐藏图表的自然高度制造无内容空白。
        self.log_view.setMinimumHeight(0)
        self.log_view.setMaximumHeight(16_777_215)
        self._form_controller.refresh_result_view_height()
        self.progress_display.refresh_geometry()

    @staticmethod
    def _theme_signature() -> tuple[str, str, float, int]:
        return (
            BaseStyles.resolved_theme(),
            BaseStyles.DEFAULT_FONT_FAMILY,
            float(BaseStyles.DEFAULT_FONT_SIZE),
            int(BaseStyles.LOG_FONT_SIZE_VAR),
        )

    def _sync_theme_state(self, force: bool = False):
        if self._closing:
            return
        current_signature = self._theme_signature()
        if force or current_signature != self._applied_theme_signature:
            # 定时兜底可补齐一次漏发的主题信号；页面壳层由工作区统一刷新。
            self._apply_theme(BaseStyles.current_theme())

    def register_shutdown_tasks(self, supervisor, *, owner_id: str, task_prefix: str):
        """分别注册包名查询线程和 MobilePerf 进程的有限时关闭任务。"""
        task_ids = []
        if self._result_loader.is_running():
            result_task = f"{task_prefix}-result-reader"
            supervisor.register(
                result_task, owner_id=owner_id, kind="performance_result_reader",
                request_stop=self._result_loader.request_stop,
                wait=self._result_loader.wait, is_running=self._result_loader.is_running,
            )
            task_ids.append(result_task)
        package_workers = list(self._disposing_package_workers)
        if self._package_worker is not None:
            package_workers.append(self._package_worker)
        if any(self._package_worker_active(worker) for worker in package_workers):
            package_handle = QThreadGroupShutdownTask(list[QThread](package_workers))

            def wait_packages(timeout: float) -> bool:
                deadline = time.monotonic() + max(0.0, timeout)
                for worker in package_workers:
                    try:
                        if not worker.wait(max(0, int((deadline - time.monotonic()) * 1000))):
                            return False
                    except RuntimeError:
                        continue
                return True

            package_task_id = f"{task_prefix}-package-worker"
            supervisor.register(
                package_task_id,
                owner_id=owner_id,
                kind="performance_package_worker",
                request_stop=package_handle.request_stop,
                wait=wait_packages,
                is_running=lambda: any(
                    self._package_worker_active(worker) for worker in package_workers
                ),
            )
            task_ids.append(package_task_id)

        start_task_id = self._run_controller.register_start_shutdown(
            supervisor, owner_id=owner_id, task_prefix=task_prefix,
        )
        if start_task_id is not None:
            task_ids.append(start_task_id)
            self._shutdown_registered = True
            return tuple(task_ids)
        stop_thread = self._stop_thread
        runner_active = self._runner.has_active_resources()
        if runner_active or (stop_thread is not None and stop_thread.is_alive()):
            self._library_controller.request_cancel()
            runner_task_id = f"{task_prefix}-mobileperf"
            if stop_thread is not None and stop_thread.is_alive():

                def request_runner_stop():
                    self._runner.request_stop()

                def wait_runner(timeout: float) -> bool:
                    deadline = time.monotonic() + max(0.0, float(timeout))
                    stop_thread.join(max(0.0, deadline - time.monotonic()))
                    return (not stop_thread.is_alive() and self._runner.wait(
                        max(0.0, deadline - time.monotonic()),
                    ))

                def runner_running() -> bool:
                    return stop_thread.is_alive() or self._runner.has_active_resources()

                supervisor.register(
                    runner_task_id,
                    owner_id=owner_id,
                    kind="mobileperf_runner",
                    request_stop=request_runner_stop,
                    wait=wait_runner,
                    is_running=runner_running,
                    force_stop=self._runner.force_stop,
                )
            else:
                runner_handle = ThreadedShutdownTask(
                    self._runner.stop,
                    name="adblab-mobileperf-stop",
                )
                def wait_stopped_runner(timeout: float) -> bool:
                    deadline = time.monotonic() + max(0.0, float(timeout))
                    return (runner_handle.wait(max(0.0, deadline - time.monotonic()))
                            and self._runner.wait(max(0.0, deadline - time.monotonic())))

                supervisor.register(
                    runner_task_id,
                    owner_id=owner_id,
                    kind="mobileperf_runner",
                    request_stop=runner_handle.request_stop,
                    # stop 返回仍可能有旧代管道，真实 join 后才允许资源归零。
                    wait=wait_stopped_runner,
                    is_running=lambda: (
                        runner_handle.is_running() or self._runner.has_active_resources()
                    ),
                    force_stop=self._runner.force_stop,
                    error_type=runner_handle.get_error_type,
                )
            task_ids.append(runner_task_id)

        self._shutdown_registered = bool(task_ids)
        return tuple(task_ids)

    def _begin_dispose(self) -> None:
        """隔离界面回调并发起停止，页面对象保留到所有资源退出。"""

        self._closing = True
        self._run_controller.cancel_stop_delivery()
        self._monkey_reveal.finish()
        self._result_loader.invalidate()
        self._view_active = False
        self.progress_display.set_animation_enabled(False)
        self._log_flush_timer.stop()
        self._theme_sync_timer.stop()
        self._pending_log_rows = []
        if self._run_controller.starting:
            self._run_controller.cancel_start()
        elif self._runner.has_active_resources() and not self._stopping:
            self._library_controller.request_cancel()
            if self._shutdown_registered:
                # 应用关闭时 runner 已交给全局监督器；这里只发出轻量停止意图，
                # 避免再创建一个线程并发调用同一个 MobilePerfRunner.stop()。
                self._runner.request_stop()
            else:
                self.stop_mobileperf()
        package_worker = self._package_worker
        if package_worker is not None:
            self._package_worker = None
            package_worker.requestInterruption()
            safe_disconnect(package_worker.package_ready, self._on_current_package)
            safe_disconnect(package_worker.log_ready, self.log_received.emit)
            package_worker.setParent(None)
            self._disposing_package_workers.append(package_worker)
        safe_disconnect(BaseStyles.theme_changed, self._apply_theme)
        safe_disconnect(BaseStyles.fonts_changed, self._apply_theme)
        stop_reading_surface(self.log_view)

    def _poll_dispose_ready(self) -> None:
        """等待 runner、停止线程和包名查询线程全部真实退出。"""

        starting = self._run_controller.starting
        if (not starting and self._runner.is_current_run_complete()
                and not self._runner_finished_handled):
            self._mark_runner_finished()
        for worker in tuple(self._disposing_package_workers):
            if not self._package_worker_active(worker):
                self._on_package_worker_finished(worker)
        stop_thread = self._stop_thread
        resources_running = bool(
            starting
            or self._disposing_package_workers
            or self._result_loader.is_running()
            or self._runner.has_active_resources()
            or (stop_thread is not None and stop_thread.is_alive())
        )
        if resources_running:
            self._dispose_poll_timer.start(50)
            return
        self._library_controller.finish()
        self._poll_timer.stop()
        safe_disconnect(self.log_received, self._append_log)
        safe_disconnect(self.runner_finished, self._on_runner_finished)
        self._dispose_ready_state = True
        if not self._dispose_emitted:
            self._dispose_emitted = True
            self.dispose_ready.emit(self.property("session_generation"))

    def closeEvent(self, event):
        """顶层兼容关闭也走非阻塞页面销毁协议。"""

        if self.request_dispose("widget_close"):
            event.accept()
            super().closeEvent(event)
            return
        event.ignore()
        self.hide()
