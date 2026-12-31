"""应用管理页面，列出、筛选、管理、备份和恢复设备应用。"""

import logging
from collections.abc import Callable
from typing import cast

from PySide6.QtCore import (
    QAbstractItemModel,
    QSignalBlocker,
    QSize,
    QSortFilterProxyModel,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtWidgets import QSizePolicy, QSplitter, QVBoxLayout, QWidget
from qfluentwidgets import CaptionLabel

from core.startup_diagnostics import record_ui_phase
from gui.adapters.thread_lifecycle import start_checked
from gui.dialogs.lifecycle import (
    QThreadGroupShutdownTask,
    is_qobject_alive,
    safe_disconnect,
)
from gui.feedback import report_feedback
from gui.i18n import tr
from gui.notifications import ToastLevel
from gui.styles import BaseStyles
from gui.styles.tokens import WORKSPACE_INSET
from gui.workers.app_manager import AppManagerWorker
from services.apps import queries

from .batch import AppManagerBatch
from .details import AppDetailsPage
from .form import AppManagerForm, AppManagerStatusLabel
from .icons import AppManagerIcons
from .views import AppManagerViews, app_list_status

# ── 排序代理模型 ──────────────────────────────────────────────────────────


class AppSortProxy(QSortFilterProxyModel):
    STATUS_ORDER = {"Enabled": 0, "Disabled": 1}
    TYPE_ORDER = {"User": 0, "System": 1, "Vendor": 2, "Other": 3}

    def __init__(self, parent=None):
        super().__init__(parent)
        self._search_text = ""
        self._app_type = "All"

    @property
    def applied_filters(self) -> tuple[str, str]:
        """图标批次与表格共用已经生效的条件，不读取还在等待合并的输入。"""
        return self._search_text, self._app_type

    def set_filters(self, search_text: str, app_type: str) -> None:
        search_text = search_text.strip().lower()
        if (search_text, app_type) == self.applied_filters:
            return
        self._search_text = search_text
        self._app_type = app_type
        self.invalidateFilter()

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        """展示当前语言的状态；源模型继续保存 worker 返回的稳定业务值。"""
        value = super().data(index, role)
        if role == Qt.ItemDataRole.DisplayRole and index.column() in (4, 5):
            return {
                "Enabled": tr("已启用"), "Disabled": tr("已停用"), "User": tr("用户"),
                "System": tr("系统"), "Vendor": tr("厂商"), "Other": tr("其他"),
            }.get(value, value)
        return value

    def filterAcceptsRow(self, source_row, source_parent):
        if not self._search_text and self._app_type == "All":
            return True
        model = self.sourceModel()
        if model is None:
            return False
        if self._app_type != "All":
            app_type = model.index(source_row, 5, source_parent).data()
            if not (
                (self._app_type == "User Apps" and app_type == "User")
                or (self._app_type == "System Apps" and app_type == "System")
            ):
                return False
        if not self._search_text:
            return True
        for column in (1, 2):
            value = model.index(source_row, column, source_parent).data()
            if self._search_text in str(value or "").lower():
                return True
        return False

    # 仅在用户选择状态或类型列时生成排序键。名称、版本异步回填仍用原始显示值。
    _GROUP_ROLE = Qt.ItemDataRole.UserRole + 128
    _GROUPS = {4: STATUS_ORDER, 5: TYPE_ORDER}

    def setSourceModel(self, sourceModel: QAbstractItemModel) -> None:
        previous = self.sourceModel()
        if previous is sourceModel:
            return
        if previous is not None:
            previous.rowsInserted.disconnect(self._inserted)
            previous.dataChanged.disconnect(self._changed)
        if sourceModel is not None:
            # 先于代理的动态排序处理新行，列中只存比较键，不改状态原文和翻译。
            sourceModel.rowsInserted.connect(self._inserted)
            sourceModel.dataChanged.connect(self._changed)
            self._cache_group(sourceModel, self.sortColumn(), 0, sourceModel.rowCount())
        super().setSourceModel(sourceModel)

    def _inserted(self, _parent, first, last) -> None:
        self._cache_group(self.sourceModel(), self.sortColumn(), first, last + 1)

    def _changed(self, first, last, _roles) -> None:
        column = self.sortColumn()
        if column in self._GROUPS and first.column() <= column <= last.column():
            self._cache_group(self.sourceModel(), column, first.row(), last.row() + 1)

    def _cache_group(self, model, column, first, stop) -> None:
        ranks = self._GROUPS.get(column)
        if ranks is None:
            return
        # 私有比较键随原始的插入或字段变更通知一起生效，禁止递归发出 dataChanged。
        with QSignalBlocker(model):
            for row in range(first, stop):
                index = model.index(row, column)
                value = index.data()
                model.setData(index, f"{ranks.get(value, len(ranks))}{value}", self._GROUP_ROLE)

    def sort(self, column: int, order=Qt.SortOrder.AscendingOrder) -> None:
        # 切换角色会立即重排。过渡时让普通列的分组键为空，避免按旧列字母序打乱平局。
        if column in self._GROUPS:
            model = self.sourceModel()
            if model is not None and self.sortColumn() != column:
                self._cache_group(model, column, 0, model.rowCount())
            self.setSortRole(self._GROUP_ROLE)
        super().sort(column, order)
        if column not in self._GROUPS:
            self.setSortRole(Qt.ItemDataRole.DisplayRole)


# ── 主应用管理页面 ────────────────────────────────────────────────────────


class AppManagerPage(QWidget):
    """可嵌入 Workspace、按设备会话固定的应用管理页。"""

    MASTER_DETAIL_BREAKPOINT = 1180

    dispose_ready = Signal()
    load_state_changed = Signal(str, str)
    device_connected_changed = Signal(bool)
    detail_opened = Signal(str)
    detail_closed = Signal()

    status_bar: AppManagerStatusLabel
    load_error_label: CaptionLabel
    load_error_panel: QWidget
    _master_panel: QWidget
    _page_layout: QVBoxLayout

    def __init__(self, parent=None, device_ip: str = ""):
        record_ui_phase("apps.create")
        super().__init__(parent)
        self.device_ip = device_ip
        self._android_user_id: int | None = None
        self._android_user_ready = False
        self._device_connected = bool(device_ip)
        self._device_selected = bool(device_ip)
        self.selected_packages = set()
        self._syncing_selection = False
        self._batch_workers = set()
        self._batch_pending = []
        self._batch_total = 0
        self._batch_action = ""
        self._workers = []
        self._load_request_id = 0
        self._active_load_request = 0
        self._load_in_progress = False
        self._load_refresh_pending = False
        self._load_waiting_for_target = False
        self._load_result_received = False
        self._last_load_error = ""
        self.load_state = "idle"
        self._apps_data = []
        self._detail_cache = {}
        self._loaded_detail_packages = set()
        self._failed_detail_packages = set()
        self._pending_detail_packages = set()
        self._detail_worker_running = False
        self._detail_worker = None
        self._closing = False
        self._active = False
        self._activated_once = False
        self._dispose_requested = False
        self._dispose_finalized = False
        self._dispose_signal_emitted = False
        self._close_after_dispose = False
        self._shutdown_registered = False
        self._details_open = False
        # 只在本轮首次进入 split 时给默认比例；用户拖动后 resize 不再覆盖。
        self._split_sizes_initialized = False
        self._detail_row_by_pkg = {}
        self._detail_icon_by_pkg = {}
        self._form_controller = AppManagerForm(self)
        self._views_controller = AppManagerViews(self)
        self._batch_controller = AppManagerBatch(self)
        self._detail_timer = QTimer(self)
        self._detail_timer.setSingleShot(True)
        self._detail_timer.timeout.connect(self._load_visible_details)
        self._detail_filter_timer = QTimer(self)
        self._detail_filter_timer.setSingleShot(True)
        self._detail_filter_timer.timeout.connect(self._flush_detail_filter)
        self.setObjectName("appManagerPage")
        self.setProperty("feature", "app_manager")
        self.setProperty("deviceConnected", self._device_connected)
        # 该页面由 WorkspaceFeatureHost 管理实际几何；保留旧顶层窗口的固定
        # 最小尺寸会让 720×420 工作区中的页面超出宿主并裁切操作区。
        self.setMinimumSize(0, 0)
        self._init_ui()
        self._init_master_detail()
        self._icons_controller = AppManagerIcons(self)
        self._apply_theme()
        BaseStyles.theme_changed.connect(self._apply_theme)
        BaseStyles.accent_color_changed.connect(self._apply_theme)
        BaseStyles.fonts_changed.connect(self._apply_theme)
        record_ui_phase("apps.created")

    def _init_master_detail(self) -> None:
        self._master_detail_splitter = QSplitter(Qt.Orientation.Horizontal, self)
        self._master_detail_splitter.setObjectName("appManagerMasterDetail")
        self._master_detail_splitter.setChildrenCollapsible(False)
        self._master_detail_splitter.splitterMoved.connect(
            lambda _position, _index: self._reflow_master_controls()
        )
        self._master_detail_splitter.setMinimumSize(0, 0)
        self._master_detail_splitter.setSizePolicy(
            QSizePolicy.Policy.Ignored,
            QSizePolicy.Policy.Ignored,
        )
        self._master_panel.setMinimumSize(0, 0)
        self._master_panel.setSizePolicy(
            QSizePolicy.Policy.Ignored,
            QSizePolicy.Policy.Ignored,
        )
        self._master_detail_splitter.addWidget(self._master_panel)
        self.details_page = AppDetailsPage(
            self._master_detail_splitter,
            device_ip=self.device_ip,
        )
        self.details_page.back_requested.connect(self.close_details)
        self.details_page.log_message.connect(self.log)
        self.details_page.dispose_ready.connect(self._maybe_finish_dispose)
        self._master_detail_splitter.addWidget(self.details_page)
        self._page_layout.addWidget(self._master_detail_splitter)
        self._update_master_detail_layout()

    @staticmethod
    def _package_from_payload(payload) -> str:
        if isinstance(payload, str):
            return payload.strip()
        if isinstance(payload, dict):
            return str(payload.get("package_name") or payload.get("package") or "").strip()
        return ""

    def activate(self, payload=None) -> None:
        """激活页面，首次激活时才启动应用列表加载。"""

        if self._dispose_requested:
            return
        record_ui_phase("apps.activate", request=self._active_load_request)
        self._active = True
        self._views_controller.resume_population()
        if not self._activated_once:
            self._activated_once = True
            self._load_apps()
        else:
            # 首次激活可能因未选设备被拒绝；离开期间目标恢复时也要补加载。
            self._retry_available_load()
            if (
                self._load_refresh_pending
                and not self._load_in_progress
                and self._can_operate()
            ):
                # 页面失活期间完成的排队刷新需要在重新进入时消费。
                self._load_refresh_pending = False
                self._load_apps()
            if self._apps_data and self._has_unloaded_details():
                self._schedule_visible_detail_load()
        package_name = self._package_from_payload(payload)
        if package_name:
            self.open_details(package_name)
        self._icons_controller.schedule()

    def deactivate(self, reason: str = "navigation") -> None:
        """离开前台时暂停增量详情加载，但不终止业务 worker。"""

        self._active = False
        self._views_controller.pause_population()
        self._icons_controller.pause()
        if is_qobject_alive(self._detail_timer):
            self._detail_timer.stop()
        self.details_page.deactivate(reason)

    def set_device_connected(self, connected: bool) -> None:
        """更新设备在线状态；离线时保留缓存，只阻止新的 ADB 操作。"""

        connected = bool(connected and self.device_ip)
        changed = connected != self._device_connected
        self._device_connected = connected
        self.setProperty("deviceConnected", connected)
        self.details_page.set_device_connected(connected)
        self._form_controller._refresh_status_badge()
        if not connected:
            self._batch_controller.cancel_pending()
            self._load_refresh_pending = False
            if is_qobject_alive(self._detail_timer):
                self._detail_timer.stop()
            self.status_bar.setText(tr("设备已离线，仍可查看缓存的应用列表。"))
        elif changed:
            self.status_bar.setText(tr("设备已重新连接，刷新可更新应用列表。"))
        if self._can_operate():
            self._icons_controller.schedule()
            self._retry_available_load()
            # 工作区先同步选中再同步在线。离线期间已收尾的文字批次要在这里续读。
            if changed and not self._detail_worker_running and self._has_unloaded_details():
                self._schedule_visible_detail_load(delay_ms=0)
        else:
            self._icons_controller.pause()
        self._update_selection_ui()
        if changed:
            self.device_connected_changed.emit(connected)

    def _retry_available_load(self) -> None:
        """只补首次被准入拒绝的加载，设备扫描重复上报不能形成刷新循环。"""
        if not self._active or not self._load_waiting_for_target:
            return
        if not self._can_operate():
            return
        if self._load_in_progress or self._views_controller.populating:
            # 保留等待标记；当前加载结束不代表这次被拒绝的加载已经发生。
            return
        self._load_waiting_for_target = False
        self._load_apps()

    def _can_operate(self) -> bool:
        """已选、在线且未关闭的固定设备才可接受新的应用操作。"""
        return bool(
            self.device_ip and self._device_selected and self._device_connected
            and not self._closing
        )

    def _can_modify_apps(self) -> bool:
        """写入必须来自已完成的用户快照；刷新失败后旧内容仅供查看。"""
        return bool(
            self._can_operate() and self._android_user_ready
            and self._android_user_id is not None and not self._load_in_progress
            and not self._views_controller.populating
        )

    def _accept_android_user(self, user_id: int) -> None:
        """仅成功列表接收用户身份；不同用户不能共享选择、文字和图标缓存。"""
        if user_id != self._android_user_id:
            self._batch_controller.cancel_pending()
            self.selected_packages.clear()
            self._detail_cache.clear()
            self._icons_controller.reset()
            if self._android_user_id is not None or self.details_page._android_user_id not in (
                None, user_id,
            ):
                self.close_details()
        self._android_user_id = user_id
        self._android_user_ready = True
        self.details_page.set_android_user(user_id, ready=not self._load_in_progress)

    def _user_bound_action(self, method: str, *args):
        """菜单保留打开时的用户和快照代次，嵌套事件循环不能把旧行操作改发给新用户。"""
        user_id = self._android_user_id
        request_id = self._active_load_request

        def invoke():
            if (
                user_id == self._android_user_id and request_id == self._active_load_request
                and self._can_modify_apps()
            ):
                getattr(self, method)(*args)

        return invoke

    def set_device_selected(self, selected: bool) -> None:
        """更新会话操作资格；缓存可保留，已提交 worker 继续使用原设备。"""
        self._device_selected = bool(selected and self.device_ip)
        self.details_page.set_device_selected(self._device_selected)
        self._form_controller._refresh_status_badge()
        if not self._can_operate():
            self._batch_controller.cancel_pending()
            self._load_refresh_pending = False
            self._detail_timer.stop()
            self._icons_controller.pause()
        else:
            self._schedule_visible_detail_load()
            self._icons_controller.schedule()
            self._retry_available_load()
        self._update_selection_ui()
        if not self._device_selected:
            self.status_bar.setText(tr("请在顶部设备栏勾选当前设备后执行应用操作；已加载内容仍可查看。"))

    def open_details(self, package_name: str):
        """在当前管理页内打开指定包详情，不创建顶层窗口。"""

        package_name = str(package_name or "").strip()
        if (
            not package_name or not self._can_operate() or self._batch_workers
            or self._dispose_requested
        ):
            return None
        self._details_open = True
        self._split_sizes_initialized = False
        self.details_page.activate(package_name)
        self._update_master_detail_layout()
        self.detail_opened.emit(package_name)
        return self.details_page

    def close_details(self) -> None:
        if not self._details_open:
            return
        self.details_page.deactivate("back")
        self._details_open = False
        self._split_sizes_initialized = False
        self._update_master_detail_layout()
        self.detail_closed.emit()

    @property
    def master_detail_mode(self) -> str:
        return str(self.property("masterDetailMode") or "stack")

    @staticmethod
    def _surface_minimum_size(surface: QWidget) -> QSize:
        """返回内容表面的有效最小尺寸，不把它写回控件约束。"""

        hint = surface.minimumSizeHint().expandedTo(surface.minimumSize())
        return QSize(max(0, hint.width()), max(0, hint.height()))

    def prepare_for_workspace(self) -> None:
        """嵌入工作区时隐藏重复标题，将设备状态保留在本页工具栏。"""
        self.set_device_selected(False)
        # 嵌入 Workspace 后页面必须透出共享内容层；旧顶层窗口的实色底板会在
        # 白色主题 + 云母下形成一块偏灰的独立面板。
        self.setAutoFillBackground(False)
        self.setStyleSheet("QWidget#appManagerPage { background: transparent; }")
        self._form_controller.prepare_for_workspace()

    def workspace_content_minimum_size(self) -> QSize:
        """返回当前主从视图供 Workspace 外层滚动使用的内容下限。

        页面本身保持可压缩，避免把最小尺寸向上传播到主窗口。宿主需要避免
        内容裁切时可读取本方法，并把超出视口的部分交给滚动区域承载。
        """

        page_margins = self._page_layout.contentsMargins()
        horizontal_margin = page_margins.left() + page_margins.right()
        vertical_margin = page_margins.top() + page_margins.bottom()
        if not self._details_open:
            minimum = self._surface_minimum_size(self._master_panel)
            return QSize(
                minimum.width() + horizontal_margin,
                minimum.height() + vertical_margin,
            )

        detail_minimum = self._surface_minimum_size(self.details_page)
        if self.master_detail_mode != "split":
            return QSize(
                detail_minimum.width() + horizontal_margin,
                detail_minimum.height() + vertical_margin,
            )

        master_minimum = self._surface_minimum_size(self._master_panel)
        handle_width = self._master_detail_splitter.handleWidth() * max(
            0, self._master_detail_splitter.count() - 1
        )
        return QSize(
            master_minimum.width()
            + detail_minimum.width()
            + handle_width
            + horizontal_margin,
            max(master_minimum.height(), detail_minimum.height()) + vertical_margin,
        )

    def _update_master_detail_layout(self) -> None:
        margins = self._page_layout.contentsMargins()
        width = self.width() - margins.left() - margins.right()
        embedded = getattr(self, "_workspace_prepared", False)
        # 详情内已有 8px 留白，分栏按扣除其余外距后的可用宽度决定。
        if embedded:
            width -= WORKSPACE_INSET - 8
        wide = width >= self.MASTER_DETAIL_BREAKPOINT
        mode = "split" if wide else "stack"
        self.setProperty("masterDetailMode", mode)
        if embedded:
            # 详情的局部阅读边距不随主列表右侧贴边而取消。
            self.details_page.setContentsMargins(0, 0, WORKSPACE_INSET - 8, 0)
        if not self._details_open:
            self._master_panel.show()
            self.details_page.hide()
            self._reflow_master_controls()
            self.updateGeometry()
            return
        self.details_page.show()
        self._master_panel.setVisible(wide)
        if wide and not self._split_sizes_initialized:
            width = max(1, self._master_detail_splitter.width())
            self._master_detail_splitter.setSizes(
                [max(1, width * 3 // 5), max(1, width * 2 // 5)]
            )
            self._split_sizes_initialized = True
        elif not wide:
            self._split_sizes_initialized = False
        self._reflow_master_controls()
        self.updateGeometry()

    def _reflow_master_controls(self) -> None:
        self._reflow_top_controls()
        self._reflow_action_buttons()

    def retry_load(self) -> None:
        """重试失败的应用列表加载；运行中请求会合并为一次后续刷新。"""

        if self._dispose_requested:
            return
        self._load_apps()

    def _set_load_state(
        self, state: str, message: str, *, compact: tuple[str, ...] = (),
    ) -> None:
        self.load_state = state
        self.setProperty("loadState", state)
        is_error = state == "error"
        self.load_error_label.setText(message or tr("无法加载应用列表。"))
        self.load_error_panel.setVisible(is_error)
        self.status_bar.setText(message, compact=compact)
        self._update_selection_ui()
        self.load_state_changed.emit(state, message)

    def _on_load_log(self, request_id: int, message: str) -> None:
        if request_id != self._active_load_request or self._closing:
            return
        self.log(message)
        normalized = message.strip()
        if normalized.lower().startswith(("error", "failed")):
            self._last_load_error = normalized

    def _on_load_failure(self, request_id: int, message: str) -> None:
        """保留本次列表查询的明确原因，等线程结束后随重试入口展示，不重复写日志。"""
        if self._closing or request_id != self._active_load_request or not self._load_in_progress:
            return
        if message == queries.UNKNOWN_USER:
            self._last_load_error = tr("无法确认当前用户，请检查设备后重试。")
        elif message == queries.INVALID_PACKAGE_LIST:
            self._last_load_error = tr("应用列表读取失败，请刷新重试。")
        elif message == queries.DISABLED_QUERY_FAILED:
            self._last_load_error = tr("无法读取应用停用状态，请刷新重试。")
        elif message.strip():
            self._last_load_error = message.strip()

    def _record_load_success(self, request_id: int, count: int) -> None:
        if request_id != self._active_load_request or self._closing:
            return
        self._load_result_received = True
        compact = ()
        if self._device_connected and not self._device_selected:
            message = tr("请在顶部设备栏勾选当前设备后执行应用操作；已加载内容仍可查看。")
        elif self._device_connected:
            message = app_list_status(count)
            compact = self._views_controller.detail_caption(count)
        else:
            message = tr('设备已离线，显示 {value0} 个缓存应用。').format(value0=count)
        self._set_load_state("ready", message, compact=compact)

    def _on_load_worker_finished(self, request_id: int) -> None:
        if request_id != self._active_load_request:
            self._maybe_finish_dispose()
            return
        if self._views_controller.defer_load_finished(request_id):
            return
        self._load_in_progress = False
        record_ui_phase("apps.finished", request=request_id, count=int(self._load_result_received))
        if not self._closing and self._load_result_received:
            self.details_page.set_android_user(self._android_user_id)
            if self._details_open:
                self.details_page.activate(self.details_page.package_name)
        if not self._closing and not self._load_result_received:
            message = self._last_load_error or (
                tr("无法加载应用，请检查设备后重试。")
            )
            self._set_load_state("error", message)
            self.details_page.mark_load_cancelled(message)
        if (
            not self._closing
            and self._active
            and self._load_waiting_for_target
            and self._can_operate()
        ):
            QTimer.singleShot(0, self, self._retry_available_load)
        elif not self._closing and self._load_refresh_pending and self._active:
            self._load_refresh_pending = False
            QTimer.singleShot(0, self, self._load_apps)
        else:
            self._update_selection_ui()
            self._schedule_visible_detail_load(delay_ms=0)
            # 列表稳定后首屏文字可能已就绪或仍在读取。视口自行合并滚动，避免再叠加一次等待。
            self._icons_controller.schedule(
                immediate=self._detail_worker_running or bool(self._loaded_detail_packages),
            )
        self._maybe_finish_dispose()

    # ── 表单控制器委托 wrapper ─────────────────────────────────────────

    def _init_ui(self):
        return (getattr(self, "_form_controller", None) or AppManagerForm(self))._init_ui()

    def _apply_theme(self, _value=None):
        return (
            getattr(self, "_form_controller", None) or AppManagerForm(self)
        )._apply_theme(_value)

    def _action_layout_available_width(self):
        return (
            getattr(self, "_form_controller", None) or AppManagerForm(self)
        )._action_layout_available_width()

    def _reflow_action_buttons(self):
        return (
            getattr(self, "_form_controller", None) or AppManagerForm(self)
        )._reflow_action_buttons()

    def _top_controls_fit(self, columns):
        return (getattr(self, "_form_controller", None) or AppManagerForm(self))._top_controls_fit(
            columns
        )

    def _reflow_top_controls(self):
        return (
            getattr(self, "_form_controller", None) or AppManagerForm(self)
        )._reflow_top_controls()

    def _create_context_menu(self):
        return (
            getattr(self, "_form_controller", None) or AppManagerForm(self)
        )._create_context_menu()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # _update_master_detail_layout 已包含 top/action 重排；重复再跑一次会让
        # 连续缩放时每个宽度变化做两遍 remove/add。
        self._update_master_detail_layout()

    # ── 视图控制器委托 wrapper ─────────────────────────────────────────

    def _load_apps(self):
        return (getattr(self, "_views_controller", None) or AppManagerViews(self))._load_apps()

    def _populate(self, apps, *, request_id=None):
        return (getattr(self, "_views_controller", None) or AppManagerViews(self))._populate(
            apps, request_id=request_id
        )

    def _on_detail(self, pkg, label, version, itime):
        return (getattr(self, "_views_controller", None) or AppManagerViews(self))._on_detail(
            pkg, label, version, itime
        )

    def _on_metadata(self, metadata):
        return (getattr(self, "_views_controller", None) or AppManagerViews(self))._on_metadata(
            metadata
        )

    def _on_detail_worker_finished(self, packages=None, request_id=None, worker=None):
        return (
            getattr(self, "_views_controller", None) or AppManagerViews(self)
        )._on_detail_worker_finished(packages, request_id, worker)

    def _schedule_visible_detail_load(self, delay_ms=120):
        return (
            getattr(self, "_views_controller", None) or AppManagerViews(self)
        )._schedule_visible_detail_load(delay_ms)

    def _has_unloaded_details(self):
        return (
            getattr(self, "_views_controller", None) or AppManagerViews(self)
        )._has_unloaded_details()

    def _next_unloaded_detail_packages(self, limit=30):
        return (
            getattr(self, "_views_controller", None) or AppManagerViews(self)
        )._next_unloaded_detail_packages(limit)

    def _visible_detail_packages(self, limit=30):
        return (
            getattr(self, "_views_controller", None) or AppManagerViews(self)
        )._visible_detail_packages(limit)

    def _load_visible_details(self):
        return (
            getattr(self, "_views_controller", None) or AppManagerViews(self)
        )._load_visible_details()

    @staticmethod
    def _gen_icon(name, atype, size=48):
        return AppManagerViews._gen_icon(name, atype, size)

    def _toggle_view(self):
        return (getattr(self, "_views_controller", None) or AppManagerViews(self))._toggle_view()

    def _icon_context_menu(self, pos):
        return (
            getattr(self, "_views_controller", None) or AppManagerViews(self)
        )._icon_context_menu(pos)

    def _icon_double_click(self, item):
        return (
            getattr(self, "_views_controller", None) or AppManagerViews(self)
        )._icon_double_click(item)

    def _filter(self):
        return (getattr(self, "_views_controller", None) or AppManagerViews(self))._filter()

    def _schedule_filter(self):
        # 立即路径必须经过页面 _filter，保留搜索按钮/清空等页面级契约；
        # 连续追加输入由视图控制器的单发计时器合并到尾沿。
        if self._closing:
            return
        views = getattr(self, "_views_controller", None) or AppManagerViews(self)
        search_input = getattr(self, "search_input", None)
        if search_input is None:
            return
        text = search_input.text()
        if (not text or not views._filter_timer.isActive()
                or not text.startswith(views._last_filter_text)):
            self._filter()
        if text:
            views._filter_timer.start()

    def _flush_detail_filter(self) -> None:
        """同一轮详情结果合并筛选；定时器归页面所有，释放后不再投递。"""
        if not self._closing:
            self._views_controller._filter(details_only=True)

    def _on_table_item_changed(self, item):
        return (
            getattr(self, "_views_controller", None) or AppManagerViews(self)
        )._on_table_item_changed(item)

    def _on_icon_selection_changed(self, selected, deselected):
        return (
            getattr(self, "_views_controller", None) or AppManagerViews(self)
        )._on_icon_selection_changed(selected, deselected)

    def _sync_selection_views(self):
        return (
            getattr(self, "_views_controller", None) or AppManagerViews(self)
        )._sync_selection_views()

    def _update_selection_ui(self):
        return (
            getattr(self, "_views_controller", None) or AppManagerViews(self)
        )._update_selection_ui()

    def _on_row_clicked(self, index):
        return (getattr(self, "_views_controller", None) or AppManagerViews(self))._on_row_clicked(
            index
        )

    # ── 批量控制器委托 wrapper ─────────────────────────────────────────

    def _context_menu(self, pos):
        return (getattr(self, "_batch_controller", None) or AppManagerBatch(self))._context_menu(
            pos
        )

    def _show_details_for(self, pkg):
        return self.open_details(pkg)

    def _batch_action_blocked(self):
        return (
            getattr(self, "_batch_controller", None) or AppManagerBatch(self)
        )._batch_action_blocked()

    def _launch(self, pkg):
        return (getattr(self, "_batch_controller", None) or AppManagerBatch(self))._launch(pkg)

    def _modify_one(self, action, pkg):
        return (getattr(self, "_batch_controller", None) or AppManagerBatch(self))._modify_one(
            action, pkg
        )

    @staticmethod
    def _global_save_dir():
        return AppManagerBatch._global_save_dir()

    def _backup_one(self, pkg):
        return (getattr(self, "_batch_controller", None) or AppManagerBatch(self))._backup_one(pkg)

    def _deselect_all(self):
        return (getattr(self, "_batch_controller", None) or AppManagerBatch(self))._deselect_all()

    def _log_backup_progress(self, progress, message):
        return (
            getattr(self, "_batch_controller", None) or AppManagerBatch(self)
        )._log_backup_progress(progress, message)

    def _get_selected_pkgs(self):
        return (
            getattr(self, "_batch_controller", None) or AppManagerBatch(self)
        )._get_selected_pkgs()

    def _modify_selected(self, action):
        return (getattr(self, "_batch_controller", None) or AppManagerBatch(self))._modify_selected(
            action
        )

    def _on_batch_worker_finished(self, worker):
        return (
            getattr(self, "_batch_controller", None) or AppManagerBatch(self)
        )._on_batch_worker_finished(worker)

    def _backup_selected(self):
        return (
            getattr(self, "_batch_controller", None) or AppManagerBatch(self)
        )._backup_selected()

    def _restore_apps(self):
        return (getattr(self, "_batch_controller", None) or AppManagerBatch(self))._restore_apps()

    def _show_details(self):
        return (getattr(self, "_batch_controller", None) or AppManagerBatch(self))._show_details()

    def _create_preset(self):
        return (getattr(self, "_batch_controller", None) or AppManagerBatch(self))._create_preset()

    def _load_preset(self):
        return (getattr(self, "_batch_controller", None) or AppManagerBatch(self))._load_preset()

    @staticmethod
    def _validate_preset(data):
        return AppManagerBatch._validate_preset(data)

    def _report_preset_error(self, action, error):
        return (
            getattr(self, "_batch_controller", None) or AppManagerBatch(self)
        )._report_preset_error(action, error)

    def _track_worker(self, w):
        return (getattr(self, "_batch_controller", None) or AppManagerBatch(self))._track_worker(w)

    def _create_read_worker(self, operation: str, **options) -> AppManagerWorker | None:
        """构造失败时还没有可跟踪的线程，各读取入口需直接结算本批。"""
        try:
            return AppManagerWorker(self.device_ip, operation, **options)
        except (OSError, RuntimeError, TypeError, ValueError, MemoryError) as exc:
            logging.getLogger(__name__).warning(
                "应用读取任务准备失败 operation=%s error=%s", operation, type(exc).__name__,
            )
            return None

    def _start_read_worker(self, worker: AppManagerWorker, failed: Callable[[], None]) -> None:
        """线程未启动时不会收到 finished，手动归还该批次占位与页面持有的引用。"""
        def never_started() -> None:
            record_ui_phase("apps.start-failed", request=self._active_load_request)
            try:
                failed()
            finally:
                self._prune_worker(worker)

        self._track_worker(worker)
        start_checked(self, worker, never_started)

    def _prune_worker(self, w):
        return (getattr(self, "_batch_controller", None) or AppManagerBatch(self))._prune_worker(w)

    # ── 日志 / 关闭 ──────────────────────────────────────────────────────

    def log(self, msg):
        if self._closing:
            return
        report_feedback(self, "apps.manager", tr("应用管理"), str(msg), target=self.device_ip)

    def _on_operation_feedback(self, level: str, message: str) -> None:
        """worker 的显式结果级别决定 Toast 颜色，日志正文不承担成功判断。"""
        report_feedback(self, "apps.manager", tr("应用管理"), message,
                        level=cast(ToastLevel, level), notify=True, target=self.device_ip)

    def register_shutdown_tasks(self, supervisor, *, owner_id: str, task_prefix: str):
        """将仍在运行的应用管理 worker 作为一组资源注册到监督器。"""
        workers = self._running_workers()
        if not workers:
            return ()
        task_id = f"{task_prefix}-workers"
        handle = QThreadGroupShutdownTask(workers)
        supervisor.register(
            task_id,
            owner_id=owner_id,
            kind="app_manager_workers",
            request_stop=handle.request_stop,
            wait=handle.wait,
            is_running=handle.is_running,
        )
        self._shutdown_registered = True
        return (task_id,)

    def _all_workers(self):
        workers = [*self._workers, *self.details_page._workers]
        return list(dict.fromkeys(workers))

    def _running_workers(self):
        return [
            worker
            for worker in self._all_workers()
            if QThreadGroupShutdownTask._running(worker)
        ]

    def request_dispose(self, _reason: str = "user") -> bool:
        """请求释放页面；资源停止前返回 ``False`` 并延后发出完成信号。"""

        if self._dispose_finalized:
            return True
        record_ui_phase("apps.dispose", request=self._active_load_request, count=len(self._workers))
        self._dispose_requested = True
        self._closing = True
        self._views_controller._filter_timer.stop()
        self._views_controller.cancel_population()
        self._batch_controller.cancel_pending()
        self._icons_controller.reset()
        self._active = False
        if is_qobject_alive(self._detail_timer):
            self._detail_timer.stop()
            safe_disconnect(self._detail_timer.timeout, self._load_visible_details)
        self._detail_filter_timer.stop()
        safe_disconnect(self._detail_filter_timer.timeout, self._flush_detail_filter)
        safe_disconnect(BaseStyles.theme_changed, self._apply_theme)
        safe_disconnect(BaseStyles.accent_color_changed, self._apply_theme)
        safe_disconnect(BaseStyles.fonts_changed, self._apply_theme)
        self._form_controller._material.stop()
        self.details_page.request_dispose(_reason)
        for worker in self._running_workers():
            worker.abort()
        if self._running_workers():
            return False
        self._finalize_dispose(emit_signal=False)
        return True

    def _maybe_finish_dispose(self) -> None:
        if not self._dispose_requested or self._running_workers():
            return
        self._finalize_dispose(emit_signal=True)

    def _finalize_dispose(self, *, emit_signal: bool) -> None:
        if self._dispose_finalized:
            return
        self._dispose_finalized = True
        record_ui_phase("apps.disposed", request=self._active_load_request)
        if emit_signal and not self._dispose_signal_emitted:
            self._dispose_signal_emitted = True
            self.dispose_ready.emit()
            if self._close_after_dispose and is_qobject_alive(self):
                QTimer.singleShot(0, self, self.close)

    def closeEvent(self, event):
        """直接关闭控件时也遵循会话资源释放屏障。"""

        if self.request_dispose("close"):
            super().closeEvent(event)
            return
        self._close_after_dispose = True
        self.hide()
        event.ignore()

__all__ = ["AppManagerPage", "AppSortProxy", "AppManagerWorker"]
