"""协调设备、应用、系统和 Remote 子面板的延迟加载与信号连接。"""

from typing import cast

from PySide6.QtCore import QEvent, Qt, QTimer, Signal
from PySide6.QtGui import QFont, QResizeEvent
from PySide6.QtWidgets import (
    QAbstractButton,
    QPushButton,
    QWidget,
)
from qfluentwidgets import HeaderCardWidget, PushButton, SmoothScrollArea, ToolButton

from gui.panels.app_panel import AppPanel
from gui.panels.device_manager import DeviceManager
from gui.panels.remote_panel import RemotePanel
from gui.panels.side_panel_signals import SidePanelSignals
from gui.panels.system_panel import SystemPanel
from gui.styles import BaseStyles, FontRole
from gui.styles.fluent import use_smooth_scroll
from gui.styles.icon_loader import cached_fluent_icon, get_fluent_icon
from gui.widgets.responsive_controller import (
    _EVENT_REASONS,
    ReflowReason,
    ResponsiveCoordinator,
)
from gui.widgets.responsive_layout import prepare_responsive_content
from services.devices.device_context import DeviceContext, DeviceContextSnapshot


class SidePanel(QWidget):
    """创建并管理功能标签页，同时保持 MainFrame 使用的兼容接口。"""

    selected_devices_changed = Signal(list)
    device_discovery_state_changed = Signal(str)
    responsive_layout_settled = Signal(int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("sidePanel")
        self.signals = SidePanelSignals()
        self._package_history = []
        self._device_context = DeviceContext()
        self._user_selected_ip = False
        self._tabs_connected = False
        self._connected_lazy_tabs = set()
        self._loaded_lazy_tabs = set()
        self._restricted_width_mode = False
        self._responsive_style_generation = 0
        self._theme_icon_generation = 0
        self._theme_icons_stopped = False
        self._responsive_coordinator = ResponsiveCoordinator()
        self._last_settled_generation = 0
        self._responsive_settle_timer = QTimer(self)
        self._responsive_settle_timer.setSingleShot(True)
        self._responsive_settle_timer.setInterval(8)
        self._responsive_settle_timer.timeout.connect(self._poll_responsive_settled)

        self.setMinimumWidth(300)
        BaseStyles.theme_changed.connect(self._on_theme_changed)
        BaseStyles.fonts_changed.connect(self._on_fonts_changed)

        self._create_fonts()
        self._create_ui()
        self.selected_devices_changed.connect(self._refresh_loaded_action_states)
        self._connect_all_signals()

    # ── 字体 ─────────────────────────────────────────────────────────────

    def _create_fonts(self):
        # 旧属性与普通正文使用相同字号，但局部调整字重时不能修改共用字体。
        self._font_base = BaseStyles.font_for_role(FontRole.UI)
        self._font_sm = QFont(self._font_base)
        self._font_mono = BaseStyles.font_for_role(FontRole.MONO)

    # ── 界面构建 ─────────────────────────────────────────────────────────

    def _create_ui(self):
        # SidePanel 只保留跨页面状态与信号协调职责，不再创建可见页签/页面栈。
        # 设备面板与三个功能页由 MainFrame 直接注册为 FluentWindow 子页面。
        self._devices_tab = DeviceManager(self, parent=self, device_context=self._device_context)
        self._devices_tab.setParent(self)
        self._devices_tab.hide()
        self._device_widget = self._devices_tab.build_ui(parent=self)

        self._apps_tab = None
        self._advanced_tab = None
        self._scrcpy_tab = None
        self._tab_scroll_areas = {}
        self._responsive_viewports = {}
        self._lazy_tab_specs = [
            ("_apps_tab", AppPanel, "Apps"),
            ("_advanced_tab", SystemPanel, "System"),
            ("_scrcpy_tab", RemotePanel, "Remote"),
        ]
        for index, (_attr, _cls, name) in enumerate(self._lazy_tab_specs):
            scroll = self._create_tab_scroll_area()
            self._tab_scroll_areas[index] = scroll
            self._responsive_viewports[scroll.viewport()] = index
            scroll.viewport().installEventFilter(self)
        self._ensure_tab_loaded(0)

    def _create_tab_scroll_area(self) -> SmoothScrollArea:
        scroll = use_smooth_scroll(SmoothScrollArea(self))
        # 挂载前仍可独立展示；窗口标志不解除 QObject 所有权，布局接管时会重新设父对象。
        scroll.setWindowFlag(Qt.WindowType.Window)
        scroll.setWidgetResizable(True)
        # 响应式重排优先；极窄宽度或超大字体下保留可访问的横向兜底。
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        # 纵向滚动条预留（AlwaysOn）：页面栈迁移后页签头占用少量高度，内容溢出时
        # 滚动条若在 settle 后弹出会吃掉 viewport 宽度，破坏"一次 settle 即最终几何"
        # 契约；预留空间后滚动条出现与否都不改变内容宽度（P1 页面栈迁移）。
        scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
        # SmoothScrollArea 用自定义 SmoothScrollBar 承接滚动，滚动条样式由其
        # FluentStyleSheet 提供，这里只保留透明容器边框。
        scroll.setStyleSheet("QScrollArea { border: none; background: transparent; }")
        return scroll

    def _ensure_tab_loaded(self, index: int):
        if index < 0 or index >= len(self._lazy_tab_specs):
            return None
        attr, cls, _name = self._lazy_tab_specs[index]
        tab = getattr(self, attr, None)
        if tab is not None:
            return tab
        tab = cls(self, parent=self)
        # 控制器属于共享状态协调器；可见根控件随后交给工作区宿主。
        # 显式隐藏控制器，销毁协调器时 Qt 自动断开其全局样式连接。
        tab.setParent(self)
        tab.hide()
        tab_widget = tab.build_ui(parent=self)
        prepare_responsive_content(tab_widget)
        tab_widget.setMinimumWidth(0)
        self._tab_scroll_areas[index].setWidget(tab_widget)
        # 业务面板的根仅组织布局；迁入工作区后也应透出宿主材质。
        tab_widget.setAutoFillBackground(False)
        setattr(self, attr, tab)
        self._loaded_lazy_tabs.add(index)
        activate_bindings = getattr(tab, "activate_responsive_bindings", None)
        if callable(activate_bindings):
            activate_bindings()
        if self._tabs_connected:
            self._connect_lazy_tab_signals(index, tab)
        self._refresh_tab_action_states(tab)
        return tab

    def eventFilter(self, watched, event):
        if watched is getattr(self, "_responsive_top_level", None):
            if event.type() in _EVENT_REASONS and not self._responsive_settle_timer.isActive():
                self._responsive_settle_timer.start()
        index = self._responsive_viewports.get(watched)
        if index is not None and event.type() == QEvent.Type.Resize:
            resize = cast(QResizeEvent, event)
            # 这些 viewport 已预留纵向滚动条，纯高度变化不影响横向断点。
            # 在查询已应用几何之前跳过，避免该查询递归规划 Remote 内层网格。
            if resize.oldSize().isValid() and resize.oldSize().width() == resize.size().width():
                return super().eventFilter(watched, event)
            attr, _cls, _name = self._lazy_tab_specs[index]
            tab = getattr(self, attr, None)
            # 当前代会在每轮重新读取真实 viewport；此时产生的 Resize 属于布局反馈，
            # 不得排入下一代。稳定后到达的排队事件则由页面门面判断是否仍有新几何。
            if not self._responsive_coordinator.diagnostics.stable:
                return super().eventFilter(watched, event)
            geometry_is_applied = getattr(tab, "responsive_geometry_is_applied", None)
            if callable(geometry_is_applied) and geometry_is_applied():
                return super().eventFilter(watched, event)
            apply_responsive_width = getattr(tab, "apply_responsive_width", None)
            if callable(apply_responsive_width):
                apply_responsive_width(resize.size().width())
        return super().eventFilter(watched, event)

    def _connect_lazy_tab_signals(self, index: int, tab=None):
        if index in self._connected_lazy_tabs:
            return
        tab = tab or self._ensure_tab_loaded(index)
        if tab is None:
            return
        tab.connect_signals()
        self._connected_lazy_tabs.add(index)

    @staticmethod
    def _refresh_tab_action_states(tab) -> None:
        """刷新一个功能页公开的动作可用状态。"""

        refresh = getattr(tab, "update_action_states", None)
        if not callable(refresh):
            refresh = getattr(tab, "_update_action_states", None)
        if callable(refresh):
            refresh()

    def _refresh_loaded_action_states(self, _devices=None) -> None:
        """设备选择变化时同步刷新所有已加载功能页。"""

        for index in sorted(self._loaded_lazy_tabs):
            attr, _cls, _name = self._lazy_tab_specs[index]
            tab = getattr(self, attr, None)
            if tab is not None:
                self._refresh_tab_action_states(tab)

    # ── 委托给子标签页的共享属性 ─────────────────────────────────────────

    @property
    def selected_devices(self) -> list[str]:
        """新操作只用已选在线设备；ADB 不可用时拒绝提交，扫描中保留最近快照。"""

        return list(self._device_context.snapshot().selected_devices)

    @property
    def ip_address(self) -> str:
        return self._devices_tab.ip_address

    @property
    def device_widget(self) -> QWidget:
        return self._device_widget

    @property
    def app_panel(self) -> AppPanel | None:
        """返回已加载的应用控制器，不因读取而创建页面。"""
        return self._apps_tab

    @property
    def system_panel(self) -> SystemPanel | None:
        """返回已加载的系统控制器，不因读取而创建页面。"""
        return self._advanced_tab

    @property
    def remote_panel(self) -> RemotePanel | None:
        """返回已加载的远程控制器，不改变其会话或资源归属。"""
        return self._scrcpy_tab

    # ── MainFrame 使用的公共接口 ─────────────────────────────────────────

    def device_context_snapshot(self) -> DeviceContextSnapshot:
        """从唯一上下文读取不可变快照，不依赖设备控件是否已经投影。"""
        return self._device_context.snapshot()

    def set_selected_devices(self, devices: list[str]) -> None:
        """经设备适配器提交共享选择，并沿用原有视图投影与选择通知。"""
        self._devices_tab.set_selected_devices(devices)

    def connection_history(self) -> list[tuple[str, str]]:
        """复制已加载的连接历史，调用方不能修改原控件或触发存储读取。"""
        source = self._devices_tab.ip_entry
        return [
            (source.itemText(index), str(source.itemData(index) or ""))
            for index in range(source.count())
        ]

    def take_overview_content(self, index: int) -> tuple[SmoothScrollArea, QWidget | None]:
        """组合根取出原滚动区及内容并接管视觉归属，控制器仍由本协调器持有。"""
        self._ensure_tab_loaded(index)
        scroll = self._tab_scroll_areas[index]
        return scroll, scroll.takeWidget()

    def update_device_list(self, devices: list[str] | None = None):
        self._devices_tab.update_device_list(devices)
        self.set_device_discovery_state("ready" if devices else "empty")

    def set_device_discovery_state(self, state: str) -> None:
        """提交并渲染唯一的设备发现状态。"""

        previous = self._device_context.snapshot().discovery_state
        self._device_context.set_discovery_state(state)
        self._publish_discovery_state(previous)

    def _publish_discovery_state(self, previous_state: str) -> None:
        """按提交前状态发布变化，避免刷新先改上下文后漏发 Qt 通知。"""
        current = self._device_context.snapshot().discovery_state
        self._devices_tab.set_discovery_state(current)
        if current != previous_state:
            self._refresh_loaded_action_states()
            self.device_discovery_state_changed.emit(current)

    def request_device_refresh(self) -> bool:
        """进入扫描态并只发送一次刷新请求；扫描结束前拒绝重复请求。"""

        previous = self._device_context.snapshot().discovery_state
        if not self._device_context.begin_refresh():
            return False
        self._publish_discovery_state(previous)
        self.signals.refresh_devices_requested.emit()
        return True

    def on_device_refresh_superseded(self) -> None:
        """过期刷新结束后恢复缓存状态；已经到达的新快照始终优先。"""

        previous = self._device_context.snapshot().discovery_state
        if self._device_context.restore_superseded_refresh():
            self._publish_discovery_state(previous)

    def set_restricted_width_mode(self, restricted: bool) -> None:
        """受限工作区允许右侧页签缩小，并由滚动条保证内容可达。"""

        restricted = bool(restricted)
        if restricted == self._restricted_width_mode:
            return
        self._restricted_width_mode = restricted
        minimum_width = 160 if restricted else 300
        if self.minimumWidth() != minimum_width:
            self.setMinimumWidth(minimum_width)
        self.request_responsive_reflow(ReflowReason.RESIZE)

    def request_responsive_reflow(self, reason: ReflowReason) -> None:
        """把所有设备布局事件合并到本面板唯一的响应式协调器。"""

        self._responsive_coordinator.request_reflow(reason)
        if not self._responsive_settle_timer.isActive():
            self._responsive_settle_timer.start()

    def set_viewport_transition_active(self, active: bool) -> None:
        """设备栏改变正文高度时暂缓规划，结束后恢复收敛与稳定通知。"""
        self._responsive_coordinator.set_geometry_transition_active(active)
        if not active and not self._responsive_settle_timer.isActive():
            self._responsive_settle_timer.start()

    def attach_responsive_top_level(self, widget: QWidget) -> None:
        """让协调器直接观察顶层窗口的 Resize/Font/Theme/LayoutRequest 事件。

        仅依赖 viewport 事件过滤器会漏掉未加载 tab 与 Devices 面板，窗口缩放时
        这些区域不会重排；挂到顶层后协调器通过事件过滤器统一感知尺寸变化。
        """

        previous = getattr(self, "_responsive_top_level", None)
        if previous is not None and previous is not widget:
            previous.removeEventFilter(self)
        self._responsive_top_level = widget
        widget.installEventFilter(self)
        self._responsive_coordinator.attach_top_level(widget)

    def _poll_responsive_settled(self) -> None:
        """在协调器真实收口后，为测试和诊断发布一次稳定代次。"""

        diagnostics = self._responsive_coordinator.diagnostics
        if not diagnostics.stable:
            self._responsive_settle_timer.start()
            return
        if diagnostics.generation > self._last_settled_generation:
            self._last_settled_generation = diagnostics.generation
            self.responsive_layout_settled.emit(diagnostics.generation)

    def refresh_device_choices(self):
        self._devices_tab._refresh_device_combobox()

    def apply_device_theme(self):
        self._devices_tab._apply_device_list_style()

    def current_package_text(self) -> str:
        apps_tab = self._apps_tab
        if apps_tab is None:
            return ""
        return apps_tab.package_text

    def update_current_package(self, device_ip: str, package_name: str):
        self._devices_tab.update_current_package(device_ip, package_name)

    def on_recording_finished(self):
        apps_tab = self._ensure_tab_loaded(0)
        if apps_tab:
            apps_tab.on_recording_finished()

    def on_recording_target_finished(self, batch_id: str, device: str) -> None:
        apps_tab = self._ensure_tab_loaded(0)
        if apps_tab:
            apps_tab.on_recording_target_finished(batch_id, device)

    def on_monkey_target_finished(self, batch_id: str, device: str) -> None:
        apps_tab = self._ensure_tab_loaded(0)
        if apps_tab:
            apps_tab.on_monkey_target_finished(batch_id, device)

    def on_recording_target_retryable(self, batch_id: str, device: str) -> None:
        """转发原录屏批次的保存失败，允许页面保留重试入口。"""
        apps_tab = self._ensure_tab_loaded(0)
        if apps_tab:
            apps_tab.on_recording_target_retryable(batch_id, device)

    def on_operation_completed(self, operation: str, success: bool, message: str):
        apps_tab = self._ensure_tab_loaded(0)
        if apps_tab:
            apps_tab.on_operation_completed(operation, success, message)

    def refresh_from_settings(self) -> None:
        """只通知已加载且声明了设置刷新钩子的功能页。"""

        for index in sorted(self._loaded_lazy_tabs):
            attr, _cls, _name = self._lazy_tab_specs[index]
            tab = getattr(self, attr, None)
            if tab is None:
                continue
            for method_name in ("refresh_from_settings", "reload_from_settings"):
                refresh = getattr(tab, method_name, None)
                if callable(refresh):
                    refresh()
                    break

    def shutdown(self):
        """依次关闭已加载标签页拥有的后台资源。"""
        self._theme_icons_stopped = True
        self._theme_icon_generation = getattr(self, "_theme_icon_generation", 0) + 1
        top_level = getattr(self, "_responsive_top_level", None)
        if top_level is not None:
            top_level.removeEventFilter(self)
            self._responsive_coordinator.detach_top_level(top_level)
            self._responsive_top_level = None
        settle_timer = getattr(self, "_responsive_settle_timer", None)
        if settle_timer is not None:
            settle_timer.stop()
        for index in sorted(self._loaded_lazy_tabs):
            attr, _cls, _name = self._lazy_tab_specs[index]
            tab = getattr(self, attr, None)
            shutdown = getattr(tab, "shutdown", None)
            if callable(shutdown):
                shutdown()

    def register_shutdown_tasks(self, supervisor, *, owner_id: str) -> tuple[str, ...]:
        """将已加载标签页的异步关闭任务注册到统一监督器。"""
        registered = []
        failures = []
        for index in sorted(self._loaded_lazy_tabs):
            attr, _cls, _name = self._lazy_tab_specs[index]
            tab = getattr(self, attr, None)
            register = getattr(tab, "register_shutdown_task", None)
            if not callable(register):
                continue
            task_id = f"{owner_id}-panel-{index}"
            try:
                if register(supervisor, owner_id=owner_id, task_id=task_id):
                    registered.append(task_id)
            except Exception as exc:
                # 单个页签登记失败不能跳过后续页签，否则其资源完全脱离关闭屏障。
                failures.append(f"{attr}:{type(exc).__name__}")
        if failures:
            raise RuntimeError(f"panel shutdown registration failed: {', '.join(failures)}")
        return tuple(registered)

    # ── 主题 ─────────────────────────────────────────────────────────────

    def _visual_roots(self) -> list[QWidget]:
        """返回被 FluentWindow 页面托管的全部已创建视觉根。"""

        roots: list[QWidget] = [self]
        device_widget = getattr(self, "_device_widget", None)
        if device_widget is not None and not self.isAncestorOf(device_widget):
            roots.append(device_widget)
        for index in sorted(self._loaded_lazy_tabs):
            scroll = self._tab_scroll_areas.get(index)
            attr, _cls, _name = self._lazy_tab_specs[index]
            if attr == "_scrcpy_tab" and self._scrcpy_tab is not None:
                # 投屏表单共用设备列表的滚动区；设备标题和卡片字体由列表自己维护。
                widget = self._scrcpy_tab.mirror_controls
            else:
                widget = scroll.widget() if scroll is not None else None
            if widget is not None and widget not in roots:
                roots.append(widget)
        tools = getattr(self._apps_tab, "text_screen_tools", None)
        if tools is not None and not any(root.isAncestorOf(tools) for root in roots):
            roots.append(tools)
        return roots

    _THEME_ICON_BATCH_SIZE = 16

    def _apply_theme_icon(self, button: QAbstractButton, icon_name: str) -> None:
        """按按钮类型同步主题图标；只处理调用方已确认存在的语义名。"""
        icon = get_fluent_icon(icon_name)
        if isinstance(button, PushButton) or (
            isinstance(button, ToolButton) and button.property("captureTool")
        ):
            button.setIcon(cached_fluent_icon(icon))
        else:
            button.setIcon(icon.qicon())

    def _refresh_theme_icons(self, buttons: tuple[QAbstractButton, ...], generation: int) -> None:
        """分帧刷新隐藏页按钮图标；代次变化或页面已销毁时停止后续批次。"""
        from shiboken6 import isValid

        if getattr(self, "_theme_icons_stopped", False):
            return
        if generation != self._theme_icon_generation:
            return
        batch = buttons[: self._THEME_ICON_BATCH_SIZE]
        for button in batch:
            if not isValid(button):
                continue
            icon_name = button.property("iconName")
            if icon_name:
                self._apply_theme_icon(button, icon_name)
        rest = buttons[self._THEME_ICON_BATCH_SIZE :]
        if rest and generation == self._theme_icon_generation:
            QTimer.singleShot(0, self, lambda: self._refresh_theme_icons(rest, generation))

    def _on_theme_changed(self, _):
        if getattr(self, "_theme_icons_stopped", False):
            return
        visited = set()
        self._theme_icon_generation = getattr(self, "_theme_icon_generation", 0) + 1
        generation = self._theme_icon_generation
        deferred: list[QAbstractButton] = []
        # 可见按钮立即换图标；隐藏页按钮分帧刷新，避免阻塞主题切换首帧。
        for root in self._visual_roots():
            for child in (root, *root.findChildren(QWidget)):
                child_id = id(child)
                if child_id in visited:
                    continue
                visited.add(child_id)
                if isinstance(child, HeaderCardWidget):
                    child.update()
                elif isinstance(child, QPushButton) or (
                    isinstance(child, QAbstractButton) and child.property("captureTool")
                ):
                    # qfluentwidgets 按钮自维护主题，这里同步原生 Fluent 操作图标。
                    icon_name = child.property("iconName")
                    if not icon_name:
                        continue
                    if child.isVisible():
                        self._apply_theme_icon(child, icon_name)
                    else:
                        deferred.append(child)
        if deferred:
            QTimer.singleShot(
                0, self,
                lambda: self._refresh_theme_icons(tuple(deferred), generation),
            )
        self.apply_device_theme()
        if self._apps_tab is not None:
            self._apps_tab._update_pct_total()
        self._responsive_style_generation = getattr(self, "_responsive_style_generation", 0) + 1
        request_reflow = getattr(self, "request_responsive_reflow", None)
        if callable(request_reflow):
            request_reflow(ReflowReason.THEME)

    def _on_fonts_changed(self, _config):
        """字体配置变化时更新已创建控件，不借用主题刷新路径。"""

        self._create_fonts()
        # 已移交工作区和隐藏的页面都使用本轮配置，避免每个控件重新枚举系统字体。
        fonts = {FontRole.UI: self._font_base, FontRole.MONO: self._font_mono}
        for role in FontRole:
            if role not in fonts:
                fonts[role] = BaseStyles.font_for_role(role)
        self.setFont(self._font_base)
        for root in self._visual_roots():
            root.setFont(self._font_base)
            for child in (root, *root.findChildren(QWidget)):
                role = child.property("fontRole")
                if role:
                    try:
                        child.setFont(fonts[FontRole(role)])
                    except ValueError:
                        child.setFont(self._font_base)
                if isinstance(child, HeaderCardWidget):
                    title_label = child.headerLabel
                    title_label.setFont(fonts[FontRole.TITLE])
                    # 隐藏页的标题区可能仍只有旧字号的高度。按当前字体保留一行下限，
                    # 多行标题仍由布局测高，调小字号时也同步收回留白。
                    title_label.setMinimumHeight(title_label.fontMetrics().height())
                    title_label.updateGeometry()
                    child.headerLayout.invalidate()
                    child.headerLayout.activate()
                    child.updateGeometry()
        for index in sorted(self._loaded_lazy_tabs):
            attr, _cls, _name = self._lazy_tab_specs[index]
            tab = getattr(self, attr, None)
            refresh_metrics = getattr(tab, "refresh_responsive_metrics", None)
            if callable(refresh_metrics):
                refresh_metrics()
        self._devices_tab.apply_fonts()
        self._responsive_style_generation = getattr(self, "_responsive_style_generation", 0) + 1
        request_reflow = getattr(self, "request_responsive_reflow", None)
        if callable(request_reflow):
            request_reflow(ReflowReason.FONT)

    # ── 信号连接 ──────────────────────────────────────────────────────────

    def _connect_all_signals(self):
        """委托各标签页连接各自的信号。"""
        self._devices_tab.connect_signals()
        self._tabs_connected = True
        for index in sorted(self._loaded_lazy_tabs):
            self._connect_lazy_tab_signals(index)
