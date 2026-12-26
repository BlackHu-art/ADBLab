"""验证主面板使用独立的界面和日志字体角色。"""

from unittest.mock import Mock

from PySide6.QtGui import QFont
from PySide6.QtTest import QSignalSpy
from PySide6.QtWidgets import QScrollArea, QWidget
from qfluentwidgets import HeaderCardWidget, ListWidget

from gui.panels.device_manager import DeviceManager
from gui.panels.side_panel import SidePanel
from gui.styles import BaseStyles, FontRole
from gui.widgets.action_result_view import ActionResultView
from gui.widgets.responsive_controller import ReflowReason
from tests.ui_geometry_helpers import assert_contained, wait_for_stable_geometry, wait_until


def _effective_size(font: QFont) -> int:
    return font.pointSize() if font.pointSize() > 0 else font.pixelSize()


def test_side_panel_resolves_roles_once_for_hidden_and_reparented_pages(
    qt_application, isolated_app_settings, monkeypatch,
):
    """切换字号时，各视觉根共享当轮解析结果，旧属性和单个控件仍能独立改字重。"""
    from gui.panels import side_panel
    from models.device_store import DeviceStore

    requests = []

    class CountingStyles(BaseStyles):
        @classmethod
        def font_for_role(cls, role, size=None):
            requests.append((role, size))
            return super().font_for_role(role, size)

    monkeypatch.setattr(DeviceStore, "get_basic_devices_info", staticmethod(lambda: []))
    panel = SidePanel()
    host = QWidget()
    devices = panel.device_widget
    tools = panel._apps_tab.text_screen_tools
    device_flags = devices.windowFlags()
    try:
        system = panel._ensure_tab_loaded(1)
        remote = panel._ensure_tab_loaded(2)
        devices.setParent(host)
        tools.setParent(host)
        unknown = QWidget(tools)
        unknown.setProperty("fontRole", "future-role")
        small = QWidget(tools)
        small.setProperty("fontRole", FontRole.UI_SMALL.value)
        # 仅统计侧栏自己的解析，不约束设备列表或各子页内部的独立度量。
        monkeypatch.setattr(side_panel, "BaseStyles", CountingStyles)
        for size in (12, 19, 11):
            monkeypatch.setattr(BaseStyles, "DEFAULT_FONT_SIZE", size)
            requests.clear()
            panel._on_fonts_changed(None)
            assert len(requests) == len(set(requests))
            assert _effective_size(unknown.font()) == size
            assert _effective_size(small.font()) == size - 1
            assert _effective_size(system.btn_shell_run.font()) == size
            assert _effective_size(remote.btn_stop.font()) == size
            assert _effective_size(panel._devices_tab.btn_refresh.font()) == size
            assert not panel._font_sm.bold()
            panel._font_sm.setBold(True)
            assert not panel._font_base.bold()
            assert not remote.btn_stop.font().bold()
    finally:
        # 模拟工作区卸载先归还借用的控件，避免两个顶层窗口按任意顺序销毁时先释放按钮。
        tools.setParent(panel._apps_tab.text_screen_tools_parking)
        devices.setParent(panel, device_flags)
        panel.close()
        host.close()
        panel.deleteLater()
        host.deleteLater()


def test_side_panel_refreshes_loaded_and_detached_device_widgets(monkeypatch, qt_application):
    sizes = {
        FontRole.UI: 18,
        FontRole.UI_SMALL: 16,
        FontRole.MONO: 14,
        FontRole.LOG: 12,
        FontRole.TITLE: 22,
    }

    def font_for_role(_cls, role, size=None):
        role = FontRole(role)
        return QFont("Arial", size if size is not None else sizes[role])

    panel = SidePanel()
    system_panel = panel._ensure_tab_loaded(1)
    remote_panel = panel._ensure_tab_loaded(2)
    monkeypatch.setattr(BaseStyles, "font_for_role", classmethod(font_for_role))
    try:
        panel._on_fonts_changed(None)

        assert _effective_size(panel._font_sm) == 18
        assert _effective_size(panel._apps_tab.btn_screenshot.font()) == 18
        assert _effective_size(panel._apps_tab.email_text_sender.font()) == 18
        assert _effective_size(panel._apps_tab.record_duration.font()) == 18
        assert _effective_size(panel._apps_tab.monkey_chk_crashes.font()) == 18
        assert _effective_size(system_panel.btn_shell_run.font()) == 18
        assert _effective_size(remote_panel.btn_stop.font()) == 18
        assert _effective_size(panel._devices_tab.btn_refresh.font()) == 18
        assert _effective_size(panel._devices_tab.ip_entry.font()) == 14
        assert _effective_size(panel._devices_tab.listbox_devices.font()) == 14

        roots = (
            panel._device_widget,
            *(panel._tab_scroll_areas[index].widget() for index in range(3)),
        )
        ui_widgets = []
        small_widgets = []
        for root in roots:
            for widget in root.findChildren(QWidget):
                role = widget.property("fontRole")
                if role == FontRole.UI.value:
                    ui_widgets.append(widget)
                elif role == FontRole.UI_SMALL.value:
                    small_widgets.append(widget)
        assert ui_widgets
        assert all(_effective_size(widget.font()) == 18 for widget in ui_widgets)
        assert small_widgets
        assert all(_effective_size(widget.font()) == 16 for widget in small_widgets)
    finally:
        panel.close()


def test_detached_devices_theme_and_font_bursts_each_settle_once(
    monkeypatch,
    qt_application,
):
    """脱离 SidePanel 树的 Devices 也刷新样式，且每批刷新仅稳定一代。"""

    panel = SidePanel()
    device_widget = panel.device_widget
    device_widget.resize(420, 360)
    device_widget.show()
    wait_until(
        qt_application,
        lambda: (
            panel._responsive_coordinator.diagnostics.stable
            and panel._last_settled_generation
            == panel._responsive_coordinator.diagnostics.generation
        ),
    )
    try:
        before = panel._responsive_coordinator.diagnostics.generation
        theme_settled = QSignalSpy(panel.responsive_layout_settled)
        for _ in range(3):
            panel._on_theme_changed(None)
        wait_until(
            qt_application,
            lambda: (
                panel._responsive_coordinator.diagnostics.stable
                and panel._last_settled_generation
                == panel._responsive_coordinator.diagnostics.generation
                and panel._last_settled_generation > before
            ),
        )
        assert isinstance(panel._devices_tab.listbox_devices, ListWidget)
        # 响应式布局有意为动作区引入 _ShrinkableActionScroll（QScrollArea 子类），
        # 用于承接横向溢出的滚动；主题/字体 burst 不应产生其他滚动容器。
        # 因此这里只断言不存在除该预期动作滚动容器之外的 QScrollArea。
        expected_scroll = panel._devices_tab._device_action_scroll
        assert [
            scroll
            for scroll in device_widget.findChildren(QScrollArea)
            if scroll is not expected_scroll
        ] == []
        assert panel._responsive_coordinator.diagnostics.generation == before + 1
        assert theme_settled.count() == 1
        assert ReflowReason.THEME in panel._responsive_coordinator.diagnostics.reasons

        monkeypatch.setattr(
            BaseStyles,
            "font_for_role",
            classmethod(lambda _cls, _role, size=None: QFont("Arial", size or 18)),
        )
        before = panel._responsive_coordinator.diagnostics.generation
        font_settled = QSignalSpy(panel.responsive_layout_settled)
        for _ in range(3):
            panel._on_fonts_changed(None)
        wait_until(
            qt_application,
            lambda: (
                panel._responsive_coordinator.diagnostics.stable
                and panel._last_settled_generation
                == panel._responsive_coordinator.diagnostics.generation
                and panel._last_settled_generation > before
            ),
        )
        assert panel._responsive_coordinator.diagnostics.generation == before + 1
        assert font_settled.count() == 1
        assert ReflowReason.FONT in panel._responsive_coordinator.diagnostics.reasons
    finally:
        device_widget.close()
        panel.close()


def test_device_manager_font_refreshes_direct_reference_controls(monkeypatch):
    mono_font = QFont("Consolas", 13)
    monkeypatch.setattr(
        BaseStyles,
        "font_for_role",
        classmethod(lambda _cls, _role: mono_font),
    )
    manager = Mock()
    manager.listbox_devices.count.return_value = 0

    DeviceManager.apply_fonts(manager)

    manager.listbox_devices.setFont.assert_called_once_with(mono_font)
    manager.ip_entry.setFont.assert_called_once_with(mono_font)


def test_action_result_font_change_preserves_text(monkeypatch, qt_application):
    panel = ActionResultView()
    panel.output.setPlainText("完整正文\n第二行")
    monkeypatch.setattr(
        BaseStyles, "font_for_role", classmethod(lambda _cls, _role: QFont("Consolas", 13)),
    )
    try:
        panel._refresh_font()
        assert _effective_size(panel.output.font()) == 13
        assert panel.output.toPlainText() == "完整正文\n第二行"
    finally:
        panel.close()


def test_all_main_panel_group_titles_keep_clearance_across_font_sizes(
    monkeypatch,
    qt_application,
):
    current_size = {"value": 12}

    def font_for_role(_cls, role, size=None):
        del role
        return QFont("Arial", size if size is not None else current_size["value"])

    monkeypatch.setattr(BaseStyles, "font_for_role", classmethod(font_for_role))
    panel = SidePanel()
    panel._ensure_tab_loaded(1)
    panel._ensure_tab_loaded(2)
    device_widget = panel.device_widget
    panel.resize(640, 900)
    device_widget.resize(640, 520)
    panel.show()
    device_widget.show()
    qt_application.processEvents()
    first_offsets = {}
    device_control_heights = {}
    apps_scroll = panel._tab_scroll_areas[0]
    try:
        for font_size in (12, 22, 8):
            current_size["value"] = font_size
            panel._on_fonts_changed(None)
            qt_application.processEvents()

            groups = list(device_widget.findChildren(HeaderCardWidget))
            for index in range(3):
                tab_widget = panel._tab_scroll_areas[index].widget()
                groups.extend(tab_widget.findChildren(HeaderCardWidget))

            assert groups
            measured_titles = set()
            for group in groups:
                assert group.viewLayout.contentsMargins().top() >= 4
                assert group.headerLabel.height() >= group.headerLabel.fontMetrics().height(), (
                    font_size,
                    group.title,
                    group.headerLabel.size(),
                    group.headerLabel.minimumSizeHint(),
                )
                measured_titles.add(group.title)

            assert "设备与连接" in measured_titles
            # “截图与录屏”已收敛为 Card，改为验证其标题标签高度随字号缩放。
            ts_card = next(
                card
                for card in panel._apps_tab._apps_section_groups
                if card.title == "截图与录屏"
            )
            first_offsets[font_size] = _effective_size(ts_card.headerLabel.font())
            device_control_heights[font_size] = panel._devices_tab.btn_refresh.minimumHeight()

        assert first_offsets[22] > first_offsets[12]
        assert first_offsets[8] <= first_offsets[12]
        assert device_control_heights[22] > device_control_heights[12]
        assert device_control_heights[8] <= device_control_heights[12]

        # 隐藏时更新字号，再次显示必须容得下字形；缩小后不能沿用大字号的高度。
        section = panel._apps_tab.monkey_section
        label = section.headerLabel
        heights = []
        apps_scroll.resize(640, 900)
        for font_size in (22, 8):
            apps_scroll.hide()
            current_size["value"] = font_size
            panel._on_fonts_changed(None)
            apps_scroll.show()
            wait_until(qt_application, lambda: panel._responsive_coordinator.diagnostics.stable)
            wait_for_stable_geometry(qt_application, (section, section.headerView, label))
            assert label.height() >= label.fontMetrics().height()
            assert_contained(label, section.headerView)
            heights.append(section.headerView.height())
        assert heights[1] < heights[0]
    finally:
        apps_scroll.close()
        device_widget.close()
        panel.close()
