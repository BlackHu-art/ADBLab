"""全局多选、稳定会话及设备功能迁移的可观察契约。"""

import sys
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PySide6.QtCore import (
    QAbstractAnimation,
    QCoreApplication,
    QEvent,
    QPoint,
    QRect,
    QSize,
    Qt,
    Signal,
)
from PySide6.QtGui import QColor, QFont, QImage, QPalette
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QAbstractButton, QScrollArea, QVBoxLayout, QWidget
from qfluentwidgets import (
    CardWidget,
    ComboBox,
    PushButton,
    SettingCard,
    TransparentDropDownPushButton,
    TransparentPushButton,
)
from shiboken6 import isValid

from gui.pages.device_hub import DeviceHubPage
from gui.styles import BaseStyles
from gui.widgets.device_context_bar import DeviceConnectionForm, DeviceContextBar, DevicePicker
from models.device_store import DeviceStore
from tests.test_main_window_layout import _FakeScreen, _FakeScreenAdapter, build_main_frame
from tests.ui_geometry_helpers import (
    assert_scroll_target_reachable,
    mapped_rect,
    wait_for_stable_geometry,
    wait_until,
)


@pytest.fixture
def frame(monkeypatch, qt_application):
    from tests.test_device_connection import PairingDouble

    class ConnectedPairingDouble(PairingDouble):
        connected = Signal(object)

        def prepare_shutdown(self):
            """主窗口请求取消；保留忙碌状态，完成仍由测试显式投递。"""
            self.calls.append(("prepare_shutdown",))
            self.cancel()

    def create_pairing(_supervisor, parent):
        pairing = ConnectedPairingDouble()
        pairing.setParent(parent)
        return pairing

    monkeypatch.setattr("gui.adapters.adb_pairing.QtAdbPairing", create_pairing)
    monkeypatch.setattr("gui.widgets.adb_client_card.AdbClientSettingCard.start_detection", Mock())
    monkeypatch.setattr(DeviceStore, "get_basic_devices_info", lambda: [])
    monkeypatch.setattr(DeviceStore, "get_full_devices_info", lambda devices: [])
    window = build_main_frame(
        screen_adapter=_FakeScreenAdapter(_FakeScreen("test", QSize(1600, 1100)))
    )
    window._on_nav_requested("apps")
    yield window
    if isValid(window):
        if window._connection_panel is not None:
            window._connection_panel.prepare_shutdown()
            window._connection_panel.collapse()
        qt_application.processEvents()
        window._unbind_window_screen()
        window._close_ready = True
        window.close()


class _ClosableSessionPage(QWidget):
    dispose_ready = Signal(object)

    def __init__(self, key):
        super().__init__()
        self.key = key
        self.dispose_reasons = []
        self.dispose_immediately = True

    def request_dispose(self, reason):
        self.dispose_reasons.append(reason)
        return self.dispose_immediately


def test_public_device_snapshot_preserves_admission_and_is_immutable(frame):
    """设备真源继续由协调器拥有，快照不能被页面持有后改写。"""
    from dataclasses import FrozenInstanceError

    panel = frame.left_panel
    frame._on_devices_updated(["demo-a", "demo-b"])
    panel.set_selected_devices(["demo-a"])
    snapshot = panel.device_context_snapshot()
    assert snapshot.selected_devices == ("demo-a",)
    assert snapshot.connected_devices == ("demo-a", "demo-b")
    assert snapshot.discovery_state == "ready"
    with pytest.raises(FrozenInstanceError):
        snapshot.discovery_state = "empty"

    panel.set_selected_devices(["demo-b"])
    assert snapshot.selected_devices == ("demo-a",)
    assert panel.device_context_snapshot().selected_devices == ("demo-b",)
    panel.set_device_discovery_state("scanning")
    assert panel.device_context_snapshot().selected_devices == ("demo-b",)
    assert frame._remote_operation_devices() == []
    panel.set_device_discovery_state("unavailable")
    unavailable = panel.device_context_snapshot()
    assert unavailable.selected_devices == ()
    assert unavailable.connected_devices == ("demo-a", "demo-b")


def test_device_refresh_delivers_each_state_once_per_scan(frame, monkeypatch):
    """保留先选区后状态的通知，同一轮不再额外投递一次终态。"""
    panel = frame.left_panel
    frame._on_devices_updated(["demo-a"])
    panel.set_selected_devices(["demo-a"])
    seen = []
    setter = frame._device_hub.set_device_context

    def capture(selected, connected, state):
        seen.append((tuple(selected), tuple(connected), state))
        setter(selected, connected, state)

    monkeypatch.setattr(frame._device_hub, "set_device_context", capture)
    both = ("demo-a", "demo-b")
    ready = (("demo-a",), both, "ready")
    panel.set_device_discovery_state("scanning")
    seen.clear()
    frame._on_devices_updated(list(both))
    assert seen == [(("demo-a",), both, "scanning"), ready]
    seen.clear()
    frame._on_devices_updated(list(both))
    frame._on_devices_updated(list(both))
    assert seen == [ready, ready]
    panel.set_device_discovery_state("unavailable")
    seen.clear()
    frame._on_devices_updated(list(both))
    assert seen == [((), both, "unavailable"), ready]
    seen.clear()
    frame._on_devices_updated([])
    frame._on_devices_updated(["demo-b"])
    assert seen == [
        ((), (), "ready"), ((), (), "empty"),
        ((), ("demo-b",), "empty"), ((), ("demo-b",), "ready"),
    ]


def test_connection_history_is_a_value_snapshot(frame):
    panel = frame.left_panel
    entry = panel._devices_tab.ip_entry
    entry.clear()
    entry.addItem("测试连接", userData="192.0.2.1:5555")
    history = panel.connection_history()
    assert history == [("测试连接", "192.0.2.1:5555")]
    history.clear()
    assert panel.connection_history() == [("测试连接", "192.0.2.1:5555")]


def test_public_overview_transfer_preserves_widgets_and_controller_ownership(qt_application):
    from gui.panels.side_panel import SidePanel

    panel = SidePanel()
    original_scroll = panel._tab_scroll_areas[0]
    original_content = original_scroll.widget()
    try:
        scroll, content = panel.take_overview_content(0)
        assert scroll is original_scroll
        assert content is original_content
        assert scroll.widget() is None
        assert panel.app_panel.parent() is panel
        assert panel.system_panel is None
        assert panel.remote_panel is None
        scroll.setWidget(content)
        assert content.parent() is scroll.viewport()
    finally:
        panel.shutdown()
        panel.close()


def test_picker_updates_two_targets_once_and_refresh_does_not_emit(qt_application):
    picker = DevicePicker()
    spy = QSignalSpy(picker.selection_requested)
    picker.set_context(["demo-a"], ["demo-a", "demo-b"])
    assert spy.count() == 0
    picker.device_list.item(1).setCheckState(Qt.CheckState.Checked)
    assert spy.count() == 1
    assert spy.at(0)[0] == ["demo-a", "demo-b"]
    picker.set_context(["demo-a", "demo-b"], ["demo-a", "demo-b"])
    assert spy.count() == 1
    picker.clear_button.click()
    assert spy.at(1)[0] == []
    picker.select_all_button.click()
    assert spy.at(2)[0] == ["demo-a", "demo-b"]


def test_single_picker_switches_one_target_once_and_allows_clear(qt_application):
    picker = DevicePicker()
    picker.set_selection_mode(single=True)
    picker.set_context(["demo-a"], ["demo-a", "demo-b"])
    spy = QSignalSpy(picker.selection_requested)
    picker.device_list.item(1).setCheckState(Qt.CheckState.Checked)
    assert spy.count() == 1
    assert spy.at(0)[0] == ["demo-b"]
    assert picker.device_list.item(0).checkState() == Qt.CheckState.Unchecked
    assert picker.select_all_button.isHidden()
    picker.clear_button.click()
    assert spy.count() == 2 and spy.at(1)[0] == []


@pytest.mark.parametrize("section,feature", [
    ("apps", "manager"), ("devices", "files"), ("system", "logcat"),
])
def test_single_feature_picker_selects_and_activates_same_device(
    frame, qt_application, section, feature,
):
    host = frame._workspace_feature_hosts[section]
    host._definitions[feature] = replace(host._definitions[feature], factory=lambda _key: QWidget())
    frame.show()
    frame._on_devices_updated(["demo-a", "demo-b"])
    frame._open_workspace_feature(section, feature)
    bar = frame._global_device_bar
    bar.open_picker()
    picker = bar._picker
    assert not picker.close_button.isVisible()
    picker.device_list.item(0).setCheckState(Qt.CheckState.Checked)
    assert host.current_device_id == "demo-a"
    assert picker._rows["demo-a"].isAncestorOf(picker.close_button)
    assert picker.close_button.isVisible()
    first_key = host.registry.current_key
    picker.device_list.item(1).setCheckState(Qt.CheckState.Checked)
    assert frame.left_panel.selected_devices == ["demo-b"]
    assert host.current_device_id == "demo-b"
    assert host.registry.get(first_key) is not None
    assert picker.select_all_button.isHidden()
    page = host.stack.currentWidget()
    picker.clear_button.click()
    assert frame.left_panel.selected_devices == []
    assert host.stack.currentWidget() is page
    assert not picker.close_button.isVisible()
    picker.close_session_requested.emit()
    assert host.stack.currentWidget() is page
    assert host.registry.get(first_key) is not None


def test_performance_picker_keeps_multiple_targets_without_second_selector(frame, qt_application):
    host = frame._workspace_feature_hosts["system"]
    host._definitions["performance"] = replace(
        host._definitions["performance"], factory=lambda _key: QWidget(),
    )
    frame.show()
    frame._on_devices_updated(["demo-a", "demo-b"])
    frame._open_workspace_feature("system", "performance")
    bar = frame._global_device_bar
    bar.open_picker()
    picker = bar._picker
    picker.select_all_button.click()
    assert frame.left_panel.selected_devices == ["demo-a", "demo-b"]
    assert host.current_device_id in {"demo-a", "demo-b"}
    assert picker.session_box.isHidden()


def test_remote_device_rows_update_all_targets_and_keep_empty_page(frame, qt_application):
    frame.show()
    frame._on_devices_updated(["demo-a", "demo-b"])
    frame._open_workspace_feature("devices", "overview")
    host = frame._workspace_feature_hosts["devices"]
    page = host.stack.currentWidget()
    remote = frame.left_panel._scrcpy_tab
    cards = {card.device_id: card for card in frame._device_hub.device_cards}
    assert remote.selected_devices == []
    assert remote._connected_remote_devices == frozenset({"demo-a", "demo-b"})
    for card in cards.values():
        assert card.selection.isVisibleTo(frame)
        card.selection.click()
    assert remote.selected_devices == ["demo-a", "demo-b"]
    cards["demo-a"].selection.click()
    assert remote.selected_devices == ["demo-b"]
    cards["demo-b"].selection.click()
    assert remote.selected_devices == []
    assert remote._connected_remote_devices == frozenset({"demo-a", "demo-b"})
    frame.left_panel.set_device_discovery_state("unavailable")
    frame._sync_device_context()
    assert remote._connected_remote_devices == frozenset()
    assert host.stack.currentWidget() is page


@pytest.mark.parametrize("section,feature", [
    ("apps", "manager"), ("devices", "files"), ("system", "logcat"),
])
def test_picker_closes_only_current_session_and_preserves_device_context(
    frame, qt_application, section, feature,
):
    host = frame._workspace_feature_hosts[section]
    host._definitions[feature] = replace(
        host._definitions[feature], factory=_ClosableSessionPage,
    )
    frame.show()
    frame._on_devices_updated(["demo-a", "demo-b"])
    frame.left_panel.set_selected_devices(["demo-a", "demo-b"])
    frame._open_workspace_feature(section, feature, device_id="demo-b")
    retained_key = host.registry.current_key
    retained_page = host.stack.currentWidget()
    frame._open_workspace_feature(section, feature, device_id="demo-a")
    current_key = host.registry.current_key
    current_page = host.stack.currentWidget()
    context = frame.left_panel.device_context_snapshot()
    disconnected = QSignalSpy(frame.left_panel.signals.disconnect_requested)
    bar = frame._global_device_bar
    assert [button for button in bar.findChildren(QAbstractButton)
            if button.isVisibleTo(frame)] == [bar.targets_button]
    bar.open_picker()
    picker = bar._picker
    selection = QSignalSpy(picker.selection_requested)
    assert picker.close_button.isVisible()
    assert picker.close_button.text() == host.close_session_button.text()
    wait_for_stable_geometry(qt_application, (picker, picker.close_button))
    current_item = next(
        picker.device_list.item(index) for index in range(picker.device_list.count())
        if picker.device_list.item(index).data(Qt.ItemDataRole.UserRole) == "demo-a"
    )
    current_row = picker.device_list.itemWidget(current_item)
    assert current_row.isAncestorOf(picker.close_button)
    assert abs(mapped_rect(current_row.name_label, picker).center().y()
               - mapped_rect(picker.close_button, picker).center().y()) <= 1

    QTest.mouseClick(picker.close_button, Qt.MouseButton.LeftButton)

    assert current_page.dispose_reasons == ["user"]
    assert retained_page.dispose_reasons == []
    assert host.registry.get(current_key) is None
    assert host.registry.get(retained_key) is retained_page
    assert host.current_feature == feature
    assert host.stack.currentWidget() is host.no_device_page
    assert frame.left_panel.device_context_snapshot() == context
    assert selection.count() == disconnected.count() == 0
    assert bar.is_selector_expanded and bar._picker is picker
    assert not picker.close_button.isVisible()
    checkbox = picker._rows["demo-a"].check_box
    assert not checkbox.isChecked()
    QTest.mouseClick(checkbox, Qt.MouseButton.LeftButton)
    assert host.registry.current_key.device_id == current_key.device_id
    assert host.registry.current_key.generation == current_key.generation + 1
    assert host.registry.get(retained_key) is retained_page


def test_screenshot_picker_only_offers_device_actions_even_with_results(
    frame, qt_application, tmp_path,
):
    host = frame._workspace_feature_hosts["apps"]
    frame.show()
    frame._on_devices_updated(["demo-a"])
    frame._open_workspace_feature("apps", "media")
    page = host.stack.currentWidget()
    key = host.registry.current_key
    bar = frame._global_device_bar
    bar.open_picker()
    picker = bar._picker
    assert page.image_paths == ()
    assert not picker.close_button.isVisible()
    path = tmp_path / "screenshot.png"
    image = QImage(16, 16, QImage.Format.Format_RGB32)
    image.fill(Qt.GlobalColor.red)
    assert image.save(str(path))
    page.receive_payload([str(path)])
    wait_until(qt_application, lambda: page.image_paths == (str(path),))
    for selected in (False, True):
        check_box = picker._rows["demo-a"].check_box
        if check_box.isChecked() != selected:
            check_box.click()
        assert check_box.isChecked() == selected
        assert not picker.close_button.isVisible()
        picker.close_session_requested.emit()
        assert host.registry.get(key) is page
        assert host.stack.currentWidget() is page
        assert page.image_paths == (str(path),)
    assert path.exists()


@pytest.mark.parametrize("section,feature,scope", [
    ("devices", "files", "session"),
    ("apps", "manager", "session"),
    ("system", "logcat", "session"),
])
def test_selector_close_scope_matches_feature_ownership(
    frame, qt_application, monkeypatch, section, feature, scope,
):
    """关闭动作范围由功能定义投影，不通过翻译文案或遗留当前设备推断。"""
    host = frame._workspace_feature_hosts[section]
    host._definitions[feature] = replace(
        host._definitions[feature], factory=_ClosableSessionPage,
    )
    frame.show()
    frame._on_devices_updated(["demo-a"])
    frame.left_panel.set_selected_devices(["demo-a"])
    frame._open_workspace_feature(section, feature)
    projected = Mock()
    monkeypatch.setattr(frame._global_device_bar, "set_session_context", projected)

    frame._sync_global_session_controls()

    assert projected.call_args.kwargs.get("close_scope") == scope


def test_selector_visibility_matches_existing_pages(frame, qt_application):
    """共用展开区只替换既有入口，独立页面和设备列表不新增设备栏。"""
    frame.show()
    bar = frame._global_device_bar
    for section, feature in (
        ("devices", "files"), ("apps", "manager"),
        ("apps", "overview"), ("apps", "media"), ("system", "overview"),
        ("system", "logcat"), ("system", "performance"),
    ):
        host = frame._workspace_feature_hosts[section]
        if feature in host._definitions:
            host._definitions[feature] = replace(
                host._definitions[feature], factory=_ClosableSessionPage,
            )
        frame._open_workspace_feature(section, feature)
        assert bar.isVisibleTo(frame)
        assert not bar.is_selector_expanded
        bar.open_picker()
        assert bar.is_selector_expanded
        assert bar.targets_button.isVisibleTo(frame)
    for route in ("home", "devices", "tasks", "settings"):
        frame._on_nav_requested(route)
        assert bar.isHidden()
        assert not bar.is_selector_expanded


@pytest.mark.parametrize("theme,font_size", [("Light", 12), ("Dark", 22)])
def test_all_page_selectors_keep_columns_actions_and_fonts_consistent(
    frame, qt_application, isolated_app_settings, theme, font_size,
):
    """使用共享选择器的页面复用同一布局，真实字体通知和换页不能留下旧列宽或按钮样式。"""
    routes = (
        ("devices", "files"), ("apps", "manager"),
        ("apps", "overview"), ("apps", "media"), ("system", "overview"),
        ("system", "logcat"), ("system", "performance"),
    )
    for section, feature in routes:
        host = frame._workspace_feature_hosts[section]
        if feature in host._definitions:
            host._definitions[feature] = replace(
                host._definitions[feature], factory=_ClosableSessionPage,
            )
    devices = ("demo-usb", "emulator-5554", "192.0.2.15:5555")
    metadata = (
        {"Brand": "vivo", "Model": "V2458A", "Aversion": "16"},
        {"Brand": "Redmi", "Model": "23113RKC6C", "Aversion": "15"},
        {"Model": "Pixel 8", "Aversion": "14"},
    )
    frame._on_devices_updated(list(devices))
    for device, info in zip(devices, metadata):
        frame._on_device_info_updated(device, info)
    frame.left_panel.set_selected_devices(list(devices))
    isolated_app_settings.set("ui_font_size", 14)
    BaseStyles.reload_from_settings()
    BaseStyles.switch_theme("Dark" if theme == "Light" else "Light")
    frame.show()
    qt_application.processEvents()
    frame.resize(1120, 1000)
    bar = frame._global_device_bar
    fields = ("brand_label", "name_label", "version_label", "connection_label")
    initial_picker = None
    heights = []
    for section, feature in routes:
        assert frame._open_workspace_feature(section, feature, device_id=devices[0])
        host = frame._workspace_feature_hosts[section]
        assert host.session_toolbar.isHidden()
        assert bar.isVisibleTo(frame)
        assert not bar.is_selector_expanded
        bar.open_picker()
        picker = bar._picker
        if initial_picker is None:
            initial_picker = picker
            font_changes = QSignalSpy(BaseStyles.ui_font_changed)
            isolated_app_settings.set("ui_font_size", font_size)
            BaseStyles.reload_from_settings()
            BaseStyles.switch_theme(theme)
            assert font_changes.count() == 1
        assert picker is initial_picker
        rows = list(picker._rows.values())
        wait_for_stable_geometry(qt_application, (frame, bar, picker, *rows))
        assert len(rows) == len(devices)
        assert bar.palette().color(QPalette.ColorRole.Window) == QColor(
            BaseStyles.color("WINDOW_BG")
        )
        assert not picker.content.autoFillBackground()
        assert not picker.scroll_area.viewport().autoFillBackground()
        for field in fields:
            cells = [getattr(row, field) for row in rows]
            assert len({(cell.x(), cell.width()) for cell in cells}) == 1
            assert all(cell.font().pointSize() == font_size for cell in cells)
        for row in rows:
            cells = [row.check_box, *(getattr(row, field) for field in fields)]
            if row.status_label.isVisibleTo(frame):
                cells.append(row.status_label)
            if (picker.close_section.parentWidget() is row
                    and picker.close_button.isVisibleTo(frame)):
                cells.append(picker.close_button)
            bounds = [mapped_rect(cell, row) for cell in cells]
            assert all(row.rect().contains(rect) for rect in bounds), (section, feature)
            assert all(left.right() < right.left()
                       for left, right in zip(bounds, bounds[1:])), (section, feature)
            assert max(rect.center().y() for rect in bounds) - min(
                rect.center().y() for rect in bounds
            ) <= 1, (section, feature)
            if len(cells) > 5:
                assert 0 <= row.width() - 1 - bounds[-1].right() <= 5
        buttons = [bar.targets_button, picker.clear_button]
        buttons.extend(button for button in (picker.select_all_button, picker.close_button)
                       if button.isVisibleTo(frame))
        for button in buttons:
            assert isinstance(button, (TransparentPushButton, TransparentDropDownPushButton))
            assert button.font().pointSize() == font_size
            assert button.height() >= button.fontMetrics().height()
        row_height = picker.device_list.sizeHintForRow(0)
        assert picker.scroll_area.height() >= row_height * 5 + picker.toolbar.height()
        assert picker.scroll_area.verticalScrollBar().maximum() == 0
        heights.append(picker.height())
    assert len(set(heights)) == 1


def test_offline_current_session_keeps_content_without_close_action(frame, qt_application):
    """设备下线后保留会话内容；选择器的过期关闭信号不能释放该页面。"""
    host = frame._workspace_feature_hosts["devices"]
    host._definitions["files"] = replace(
        host._definitions["files"], factory=_ClosableSessionPage,
    )
    frame.show()
    frame._on_devices_updated(["demo-a", "demo-b"])
    frame.left_panel.set_selected_devices(["demo-a"])
    frame._open_workspace_feature("devices", "files", device_id="demo-a")
    page = host.stack.currentWidget()
    frame._on_devices_updated(["demo-b"])
    context = frame.left_panel.device_context_snapshot()
    bar = frame._global_device_bar
    bar.open_picker()
    picker = bar._picker
    assert picker.device_list.count() == 2
    offline_item = next(
        picker.device_list.item(index) for index in range(picker.device_list.count())
        if not picker.device_list.item(index).data(Qt.ItemDataRole.UserRole)
    )
    offline_row = picker.device_list.itemWidget(offline_item)
    assert not offline_row.check_box.isEnabled()
    assert offline_row.status_label.text() == "离线"
    assert not picker.close_button.isVisible()
    selected = QSignalSpy(picker.selection_requested)

    picker.close_session_requested.emit()

    assert page.dispose_reasons == []
    assert host.stack.currentWidget() is page
    assert selected.count() == 0
    assert frame.left_panel.device_context_snapshot() == context


def test_collapsed_selector_callback_cannot_close_new_page_session(frame, qt_application):
    """复用选择组件时，切页前的晚到关闭信号不能作用于新页面。"""
    for section, feature in (("apps", "manager"), ("devices", "files")):
        host = frame._workspace_feature_hosts[section]
        host._definitions[feature] = replace(
            host._definitions[feature], factory=_ClosableSessionPage,
        )
    frame.show()
    frame._on_devices_updated(["demo-a"])
    frame.left_panel.set_selected_devices(["demo-a"])
    frame._open_workspace_feature("apps", "manager", device_id="demo-a")
    bar = frame._global_device_bar
    bar.open_picker()
    picker = bar._picker
    frame._open_workspace_feature("devices", "files", device_id="demo-a")
    host = frame._workspace_feature_hosts["devices"]
    page = host.stack.currentWidget()
    assert not host.close_session_button.isHidden() and host.close_session_button.isEnabled()
    assert not bar.is_selector_expanded

    picker.close_session_requested.emit()

    assert page.dispose_reasons == []
    assert host.stack.currentWidget() is page


@pytest.mark.parametrize("section,feature", [
    ("apps", "overview"), ("system", "overview"),
    ("system", "performance"),
])
def test_picker_has_no_close_action_for_features_without_one(
    frame, qt_application, section, feature,
):
    host = frame._workspace_feature_hosts[section]
    if feature == "performance":
        host._definitions[feature] = replace(
            host._definitions[feature], factory=_ClosableSessionPage,
        )
    frame.show()
    frame._on_devices_updated(["demo-a"])
    frame.left_panel.set_selected_devices(["demo-a"])
    frame._open_workspace_feature(section, feature)
    bar = frame._global_device_bar
    bar.open_picker()
    picker = bar._picker
    assert host.close_session_button.isHidden()
    assert picker.isVisible()
    assert not picker.close_button.isVisible()
    assert picker.clear_button.isVisible()


def test_picker_disables_close_until_async_session_disposal_finishes(frame, qt_application):
    host = frame._workspace_feature_hosts["system"]
    host._definitions["logcat"] = replace(
        host._definitions["logcat"], factory=_ClosableSessionPage,
    )
    frame.show()
    frame._on_devices_updated(["demo-a"])
    frame.left_panel.set_selected_devices(["demo-a"])
    frame._open_workspace_feature("system", "logcat")
    page = host.stack.currentWidget()
    page.dispose_immediately = False
    key = host.registry.current_key
    bar = frame._global_device_bar
    bar.open_picker()
    picker = bar._picker

    QTest.mouseClick(picker.close_button, Qt.MouseButton.LeftButton)

    assert page.dispose_reasons == ["user"]
    assert host.registry.is_disposing(key)
    assert host.stack.currentWidget() is host.closing_page
    assert picker.isVisible()
    assert picker.close_button.text() == "正在关闭"
    assert not picker.close_button.isEnabled()
    QTest.mouseClick(picker.close_button, Qt.MouseButton.LeftButton)
    picker.close_session_requested.emit()
    assert page.dispose_reasons == ["user"]
    page.dispose_ready.emit(page)
    assert host.registry.get(key) is None
    assert host.current_feature == "logcat"
    assert host.stack.currentWidget() is host.no_device_page
    assert bar.is_selector_expanded and bar._picker is picker
    assert not picker.close_button.isVisible()


@pytest.mark.parametrize("state", ["ready", "empty", "unavailable"])
def test_superseded_manual_refresh_restores_state_and_allows_retry(frame, state):
    panel = frame.left_panel
    frame.adb_controller.signals.device_refresh_superseded.connect.assert_called_once_with(
        panel.on_device_refresh_superseded,
    )
    panel.set_device_discovery_state(state)
    assert panel.request_device_refresh()
    assert panel.device_context_snapshot().discovery_state == "scanning"
    assert not panel.request_device_refresh()
    panel.on_device_refresh_superseded()
    assert panel.device_context_snapshot().discovery_state == state
    assert panel.request_device_refresh()


def test_superseded_refresh_cannot_replace_new_device_snapshot(frame):
    panel = frame.left_panel
    panel.set_device_discovery_state("empty")
    assert panel.request_device_refresh()
    frame._on_devices_updated(["demo-a"])
    panel.on_device_refresh_superseded()
    assert panel.device_context_snapshot().discovery_state == "ready"
    assert panel.device_context_snapshot().connected_devices == ("demo-a",)


def test_current_package_result_cannot_overwrite_edited_input(frame, qt_application):
    frame._on_devices_updated(["demo-a"])
    frame.left_panel._devices_tab.set_selected_devices(["demo-a"])
    apps = frame.left_panel._apps_tab
    apps.program_edit.setText("example.before")
    apps.btn_get_program.click()
    frame.adb_controller.get_current_package.assert_called_once_with(["demo-a"])
    assert not apps.btn_get_program.isEnabled()
    apps.program_edit.setText("example.manual")
    frame._on_current_package_received("demo-a", "example.late")
    qt_application.processEvents()
    assert apps.package_text == "example.manual"
    assert apps.btn_get_program.isEnabled()


def test_current_package_result_keeps_request_target_and_failure_recovers(frame, qt_application):
    frame._on_devices_updated(["demo-a", "demo-b"])
    frame.left_panel._devices_tab.set_selected_devices(["demo-a"])
    apps = frame.left_panel._apps_tab
    apps.btn_get_program.click()
    frame.left_panel._devices_tab.set_selected_devices(["demo-b"])
    frame._on_current_package_received("demo-a", "example.old")
    assert apps.package_text != "example.old"
    apps.btn_get_program.click()
    frame._on_operation_completed("get_package", False, "No foreground package")
    assert apps.btn_get_program.isEnabled()
    apps.btn_get_program.click()
    frame._on_current_package_received("demo-b", "example.current")
    assert apps.package_text == "example.current"


def test_package_query_survives_metadata_refresh_but_not_discovery_failure(frame, qt_application):
    frame._on_devices_updated(["demo-a"])
    frame.left_panel._devices_tab.set_selected_devices(["demo-a"])
    apps = frame.left_panel._apps_tab
    apps.btn_get_program.click()
    frame._on_devices_updated(["demo-a"])
    frame._on_current_package_received("demo-a", "example.valid")
    assert apps.package_text == "example.valid"
    apps.btn_get_program.click()
    frame.left_panel.set_device_discovery_state("unavailable")
    assert not apps.btn_get_program.isEnabled()
    frame.left_panel.set_device_discovery_state("ready")
    frame._on_current_package_received("demo-a", "example.stale")
    assert apps.package_text == "example.valid"
    assert apps.btn_get_program.isEnabled()


def test_device_metadata_updates_visible_hub_without_persistence(frame, qt_application):
    frame._on_devices_updated(["demo-a"])
    frame._on_device_info_updated("demo-a", {
        "Brand": "Example", "Model": "Phone", "SDK Version": "35",
        "CPU Architecture": "arm64-v8a", "Serial Number": "private-test-value",
    })
    assert frame._device_metadata["demo-a"]["SDK Version"] == "35"
    assert "Serial Number" not in frame._device_metadata["demo-a"]
    card = frame._device_hub.device_cards[0]
    assert card.name_label.text() == "Phone"
    assert card.brand_label.text() == "Example"
    assert card.identifier.toolTip() == "demo-a"
    frame._on_devices_updated([])
    frame._on_device_info_updated("demo-a", {"Model": "Late"})
    assert "demo-a" not in frame._device_metadata


@pytest.mark.parametrize("field, value, expected_brand, expected_model", [
    ("Brand", " Updated Brand ", "Updated Brand", "Phone"),
    ("Model", " Updated Model ", "Example", "Updated Model"),
])
def test_brand_or_model_refresh_updates_only_its_device_without_selecting(
    frame, qt_application, field, value, expected_brand, expected_model,
):
    frame.show()
    frame._on_devices_updated(["demo-a", "demo-b"])
    frame.left_panel._devices_tab.set_selected_devices(["demo-a"])
    for device in ("demo-a", "demo-b"):
        frame._on_device_info_updated(device, {
            "Brand": "Example", "Model": "Phone", "Aversion": "14",
        })
    bar = frame._global_device_bar
    bar.open_picker()
    picker = bar._picker
    assert picker is not None
    first, second = frame._device_hub.device_cards
    first_item, second_item = picker.device_list.item(0), picker.device_list.item(1)
    first_row = picker.device_list.itemWidget(first_item)
    second_row = picker.device_list.itemWidget(second_item)
    target_events = QSignalSpy(bar.selection_requested)
    picker_events = QSignalSpy(picker.selection_requested)
    # 同名卡片沿用会话编号区分，品牌独立显示。更新后不再重名时两边都应撤下编号。
    assert first.name_label.text() == second.name_label.text() == "Phone"
    for index, card in enumerate((first, second), start=1):
        assert not card.number_label.isHidden()
        assert card.number_label.text() == f"设备 {index}"
        assert card.accessibleName() == f"设备 {index} · Phone"
    assert first.brand_label.text() == second.brand_label.text() == "Example"
    assert bar.device_label("demo-a") == "设备 1 · Example Phone"
    assert bar.device_label("demo-b") == "设备 2 · Example Phone"

    frame._on_device_info_updated("demo-a", {field: value})
    qt_application.processEvents()

    assert bar._device_details["demo-a"] == {
        "brand": expected_brand, "model": expected_model,
        "android_version": "14", "connection": "USB",
    }
    assert bar._device_details["demo-b"] == {
        "brand": "Example", "model": "Phone", "android_version": "14", "connection": "USB",
    }
    assert first.number_label.isHidden() and second.number_label.isHidden()
    assert first.name_label.text() == expected_model
    assert first.brand_label.text() == expected_brand
    assert second.name_label.text() == "Phone" and second.brand_label.text() == "Example"
    assert first.identifier.toolTip() == "demo-a"
    assert second.identifier.toolTip() == "demo-b"
    assert picker.device_list.itemWidget(first_item) is first_row
    assert picker.device_list.itemWidget(second_item) is second_row
    assert first_item.data(Qt.ItemDataRole.UserRole) == "demo-a"
    assert second_item.data(Qt.ItemDataRole.UserRole) == "demo-b"
    assert first_item.checkState() == Qt.CheckState.Checked
    assert second_item.checkState() == Qt.CheckState.Unchecked
    assert frame.left_panel.selected_devices == ["demo-a"]
    assert target_events.count() == picker_events.count() == 0


def test_android_version_refresh_updates_open_picker_without_changing_targets(
    frame, qt_application,
):
    """仅系统版本变化也应刷新已展开行，不改变任务归属或触发选择回传。"""
    frame.show()
    frame._on_devices_updated(["demo-a", "demo-b"])
    frame.left_panel._devices_tab.set_selected_devices(["demo-a"])
    for device in ("demo-a", "demo-b"):
        frame._on_device_info_updated(device, {
            "Brand": "Example", "Model": "Phone", "Aversion": "14",
        })
    bar = frame._global_device_bar
    bar.open_picker()
    picker = bar._picker
    assert picker is not None
    qt_application.processEvents()
    item = picker.device_list.item(0)
    row = picker.device_list.itemWidget(item)
    other_item = picker.device_list.item(1)
    other_row = picker.device_list.itemWidget(other_item)
    target_events = QSignalSpy(bar.selection_requested)
    picker_events = QSignalSpy(picker.selection_requested)
    assert row.version_label.text() == "Android 14"
    assert row.name_label.toolTip() == other_row.name_label.toolTip() == "Phone"
    assert bar.device_label("demo-a") == "设备 1 · Example Phone"

    frame._on_device_info_updated("demo-a", {"Aversion": "15"})
    qt_application.processEvents()

    assert row.version_label.text() == "Android 15"
    assert other_row.version_label.text() == "Android 14"
    assert row.connection_label.text() == "USB"
    assert bar.is_selector_expanded
    assert picker.device_list.item(0) is item
    assert picker.device_list.itemWidget(item) is row
    assert picker.device_list.item(1) is other_item
    assert picker.device_list.itemWidget(other_item) is other_row
    assert frame.left_panel.selected_devices == ["demo-a"]
    assert item.checkState() == Qt.CheckState.Checked
    assert other_item.checkState() == Qt.CheckState.Unchecked
    assert target_events.count() == picker_events.count() == 0
    assert bar.device_label("demo-a") == "设备 1 · Example Phone"


@pytest.mark.parametrize("device,version,connection", [
    ("demo-usb-a", "14", "USB"),
    ("192.0.2.15:5555", "Unknown", "无线"),
    ("adb-demo._adb-tls-connect._tcp.local.", "15", "无线"),
    ("emulator-5554", "13", "模拟器"),
])
def test_picker_projects_cached_version_and_connection_without_identity_text(
    frame, qt_application, monkeypatch, device, version, connection,
):
    """设备行只使用已有缓存和连接类别，不把设备身份作为展示名称。"""
    monkeypatch.setattr(DeviceStore, "get_full_devices_info", lambda devices: [
        {"ip": device, "Brand": "Example", "Model": "Phone", "Aversion": version},
    ] if device in devices else [])
    frame.show()
    frame._on_devices_updated([device])
    bar = frame._global_device_bar
    bar.open_picker()
    picker = bar._picker
    assert picker is not None
    qt_application.processEvents()
    item = picker.device_list.item(0)
    row = picker.device_list.itemWidget(item)

    assert row.name_label.toolTip() == "Phone"
    assert row.connection_label.text() == connection
    if version != "Unknown":
        assert row.version_label.text() == f"Android {version}"
    else:
        assert "Unknown" not in row.version_label.text()
    displayed = "\n".join((
        item.text(), item.toolTip(), row.name_label.toolTip(),
        row.version_label.text(), row.connection_label.text(),
        row.check_box.accessibleName(),
    ))
    assert device not in displayed
    assert "设备 1" not in displayed
    assert item.data(Qt.ItemDataRole.UserRole) == device
    assert bar.device_label(device) == "设备 1 · Example Phone"


def test_system_shared_host_ports_and_device_private_pid_require_one_target(frame):
    frame._on_devices_updated(["demo-a", "demo-b"])
    frame._global_device_bar.selection_requested.emit(["demo-a", "demo-b"])
    panel = frame.left_panel._advanced_tab
    panel.fwd_local.setText("8080")
    panel.fwd_remote.setText("80")
    panel.kill_pid_input.setText("1234")
    assert not panel.btn_forward.isEnabled()
    assert not panel.btn_kill_pid.isEnabled()
    assert panel.btn_reverse.isEnabled()
    # 即使直接触发 clicked，也必须重新校验当次目标，不能绕过置灰状态。
    forward = QSignalSpy(frame.left_panel.signals.forward_port_requested)
    kill = QSignalSpy(frame.left_panel.signals.kill_process_requested)
    panel.btn_forward.clicked.emit()
    panel.btn_kill_pid.clicked.emit()
    assert forward.count() == kill.count() == 0
    frame._global_device_bar.selection_requested.emit(["demo-b"])
    assert panel.btn_forward.isEnabled() and panel.btn_kill_pid.isEnabled()
    panel.btn_forward.click()
    panel.btn_kill_pid.click()
    assert forward.at(0)[0] == ["demo-b"]
    assert kill.at(0)[0] == ["demo-b"]


def test_overview_shortcut_rechecks_selected_device_at_main_window(frame, qt_application):
    frame._on_devices_updated(["demo-a", "demo-b"])
    frame._open_workspace_feature = Mock()
    frame._device_hub.device_action_requested.emit("devices", "files", "demo-a")
    frame._open_workspace_feature.assert_not_called()
    frame.left_panel._devices_tab.set_selected_devices(["demo-a", "demo-b"])
    frame._device_hub.device_action_requested.emit("devices", "files", "demo-b")
    frame._open_workspace_feature.assert_called_once_with("devices", "files", device_id="demo-b")
    assert frame.left_panel.selected_devices == ["demo-a", "demo-b"]
    frame._open_workspace_feature.reset_mock()
    frame.left_panel._devices_tab.set_selected_devices(["demo-a"])
    frame._device_hub.device_action_requested.emit("devices", "files", "demo-b")
    frame._open_workspace_feature.assert_not_called()
    frame.left_panel.set_device_discovery_state("scanning")
    frame._device_hub.device_action_requested.emit("devices", "files", "demo-a")
    frame._open_workspace_feature.assert_not_called()


def test_overview_metrics_refresh_without_stale_battery_values(frame, qt_application):
    frame._on_devices_updated(["demo-a"])
    frame._on_device_info_updated("demo-a", {
        "Model": "Example", "Battery Level": "84%", "Total Memory": "8.0 GiB",
        "Resolution": "1080 × 2400", "Storage Available": "64.0 GiB",
    })
    metadata = frame._device_metadata["demo-a"]
    assert metadata["Battery Level"] == "84%" and metadata["Total Memory"] == "8.0 GiB"
    frame._on_device_info_updated("demo-a", {"Model": "Example"})
    assert frame._device_metadata["demo-a"] == {"Model": "Example"}


def test_connection_history_uses_target_and_rejects_invalid_input(qt_application):
    form = DeviceConnectionForm([("示例设备 · 无线", "192.0.2.10:5555")])
    spy = QSignalSpy(form.connect_requested)
    form.address.setCurrentIndex(0)
    assert form.address.currentText() == "192.0.2.10:5555"
    form.connect_button.click()
    assert spy.at(0)[0] == "192.0.2.10:5555"
    form.address.setText("192.0.2.10; unexpected")
    form.connect_button.click()
    assert spy.count() == 1
    assert not form.error_label.isHidden()


def test_device_workflows_keep_multiselect_bar_outside_scrolling_content(frame, qt_application):
    frame.show()
    frame._on_devices_updated(["demo-a", "demo-b"])
    frame._global_device_bar.selection_requested.emit(["demo-a", "demo-b"])
    for route in ("apps", "system"):
        frame._on_nav_requested(route)
        qt_application.processEvents()
        bar = frame._global_device_bar
        assert bar.isVisible()
        assert bar.targets_button.isVisible()
        assert frame.left_panel.selected_devices == ["demo-a", "demo-b"]
        assert bar.geometry().bottom() < frame.stackedWidget.geometry().top()
        assert frame.left_panel.device_widget.isHidden()
    for route in ("settings", "devices", "home", "tasks"):
        frame._on_nav_requested(route)
        qt_application.processEvents()
        assert frame._global_device_bar.isHidden()
        assert frame.left_panel.selected_devices == ["demo-a", "demo-b"]
    frame._on_nav_requested("settings")
    assert frame._settings_page.restart_adb_card.isVisible()


def test_device_overview_connects_and_refreshes_without_top_bar(frame, qt_application):
    frame._on_nav_requested("devices")
    frame.show()
    frame._on_devices_updated(["demo-a"])
    qt_application.processEvents()
    hub = frame._device_hub
    assert frame._global_device_bar.isHidden()
    assert hub.connect_button.isVisible() and hub.refresh_button.isVisible()
    host = frame._workspace_feature_hosts["devices"]
    assert host.session_badge.isHidden()
    refresh = QSignalSpy(hub.refresh_requested)
    hub.refresh_button.click()
    assert refresh.count() == 1
    assert not hub.refresh_button.isEnabled()
    assert not hub.connect_button.isEnabled()
    frame._on_devices_updated(["demo-a"])
    qt_application.processEvents()
    assert hub.connect_button.isEnabled()
    hub.connect_button.click()
    QTest.qWait(230)
    panel = frame._connection_panel
    assert panel.isVisible() and not panel.isWindow()
    assert panel.current_page == "qr"
    assert hub.isAncestorOf(panel)
    assert hub.connect_button.isChecked()
    assert frame._adb_pairing.calls == [("qr",)]
    frame._on_nav_requested("settings")
    qt_application.processEvents()
    assert not panel.isVisible() and not panel.is_expanded
    assert not hub.connect_button.isChecked()
    assert frame._adb_pairing.calls[-1] == ("cancel",)


def test_mainframe_shutdown_cancels_pairing_without_faking_completion(frame, qt_application):
    frame._on_nav_requested("devices")
    frame.show()
    qt_application.processEvents()
    frame._show_global_connection()
    pairing = frame._adb_pairing
    wait_until(qt_application, lambda: pairing.busy)
    pairing.continuation = SimpleNamespace(endpoint="192.0.2.1:5555")
    idle = QSignalSpy(pairing.idle)

    frame._prepare_ui_for_shutdown()

    assert pairing.calls.count(("prepare_shutdown",)) == 1
    assert pairing.calls[-1] == ("cancel",)
    assert pairing.continuation is None
    assert pairing.busy and pairing.state == "Stopping"
    assert idle.count() == 0
    assert not frame._connection_panel.isEnabled()


def test_device_bar_returns_for_feature_in_same_host_and_hides_on_back(frame, qt_application):
    frame.show()
    frame._on_nav_requested("devices")
    qt_application.processEvents()
    overview_top = frame.stackedWidget.geometry().top()
    assert frame._global_device_bar.isHidden()
    frame._open_workspace_feature("devices", "files")
    qt_application.processEvents()
    assert frame._global_device_bar.isVisible()
    assert frame.stackedWidget.geometry().top() > overview_top
    frame._on_nav_requested("devices")
    qt_application.processEvents()
    assert frame._global_device_bar.isHidden()
    assert frame.stackedWidget.geometry().top() == overview_top


def test_inline_multiselect_round_trip_keeps_clicked_items_alive(frame, qt_application):
    frame.show()
    frame._on_devices_updated(["demo-a", "demo-b"])
    bar = frame._global_device_bar
    bar.open_picker()
    picker = bar._picker
    assert picker is not None
    item = picker.device_list.item(0)
    item.setCheckState(Qt.CheckState.Checked)
    assert frame.left_panel.selected_devices == ["demo-a"]
    assert picker.device_list.item(0) is item
    picker.select_all_button.click()
    assert frame.left_panel.selected_devices == ["demo-a", "demo-b"]
    assert picker.device_list.item(0) is item
    picker.clear_button.click()
    assert frame.left_panel.selected_devices == []


def test_connection_panel_forwards_only_validated_target(frame, qt_application):
    controller = frame.adb_controller
    frame.show()
    frame._on_devices_updated([])
    frame._on_nav_requested("devices")
    qt_application.processEvents()
    frame._device_hub.connect_button.click()
    panel = frame._connection_panel
    panel.request_page("address")
    frame._adb_pairing.finish()
    form = panel.address_form
    assert form is not None
    form.address.setText("invalid")
    form.connect_button.click()
    controller.connect_device.assert_not_called()
    form.address.setText("192.0.2.10:5555")
    form.connect_button.click()
    controller.connect_device.assert_called_once()
    args, kwargs = controller.connect_device.call_args
    assert args == ("192.0.2.10:5555",) and kwargs["request_id"]
    assert panel.isVisible() and frame._device_hub.connect_button.isChecked()
    callback = controller.signals.connection_completed.connect.call_args.args[0]
    callback(kwargs["request_id"], True)
    assert panel.isVisible() and panel.address_form.connect_button.isEnabled()
    assert panel.address_form.error_label.text() == "设备已连接"


def test_connection_panel_rejected_submission_does_not_stay_busy(frame, qt_application):
    from controllers.action_catalog import ACTION_SIGNALS
    from services.tasks.action_results import capture_action_job

    frame.show()
    frame._on_devices_updated([])
    frame._on_nav_requested("devices")
    qt_application.processEvents()
    frame._device_hub.connect_button.click()
    panel = frame._connection_panel
    panel.request_page("address")
    frame._adb_pairing.finish()
    store = frame.adb_controller.action_results
    pending_job = store.run(
        ACTION_SIGNALS["connect_requested"], ("192.0.2.20:5555",),
        lambda: capture_action_job("connect_device_async", "192.0.2.20:5555"),
    )
    assert pending_job is not None
    assert store.recent()[0].state == "running"
    panel.address_form.address.setText("192.0.2.10:5555")
    panel.address_form._connect()
    frame.adb_controller.connect_device.assert_not_called()
    assert panel.isVisible() and panel.address_form.connect_button.isEnabled()
    assert "连接未完成" in panel.address_form.error_label.text()
    assert len(store.recent()) == 1
    assert store.recent()[0].request_id == pending_job.request_id
    assert store.recent()[0].state == "running"
    store.complete(pending_job, {"success": False, "cancelled": True})


@pytest.mark.parametrize("raises_after_result", [False, True])
def test_connection_panel_synchronous_failure_result_is_delivered(
    frame, qt_application, raises_after_result,
):
    from controllers.signals import ADBControllerSignals
    from services.tasks.action_results import report_action_message

    controller = frame.adb_controller
    signals = ADBControllerSignals()
    controller.signals.connection_completed = signals.connection_completed
    frame.show()
    frame._on_devices_updated([])
    frame._on_nav_requested("devices")
    qt_application.processEvents()
    frame._device_hub.connect_button.click()
    panel = frame._connection_panel
    panel.request_page("address")
    frame._adb_pairing.finish()
    submitted = QSignalSpy(panel.address_connect_requested)

    def fail_synchronously(_target, *, request_id):
        report_action_message(False, "Connection failed")
        signals.connection_completed.emit(request_id, False)
        if raises_after_result:
            raise RuntimeError("controlled submission failure")

    controller.connect_device.side_effect = fail_synchronously
    panel.address_form.address.setText("192.0.2.10:5555")
    panel.address_form._connect()

    assert submitted.count() == 1
    controller.connect_device.assert_called_once_with(
        "192.0.2.10:5555", request_id=submitted.at(0)[1],
    )
    assert panel.isVisible() and panel.address_form.connect_button.isEnabled()
    assert "连接未完成" in panel.address_form.error_label.text()
    assert len(controller.action_results.recent()) == 1
    assert controller.action_results.recent()[0].state == "failed"


@pytest.mark.parametrize("kind", ["picker", "connection"])
def test_device_selector_and_legacy_connection_open_below_header(frame, qt_application, kind):
    frame.move(100, 0)
    frame.show()
    frame.move(100, 0)
    frame._on_devices_updated(["demo-a", "demo-b"])
    bar = frame._global_device_bar
    if kind == "picker":
        bar.open_picker()
        view = bar._picker
        anchor = bar.targets_button
    else:
        frame._on_nav_requested("devices")
        qt_application.processEvents()
        bar.open_connection([], anchor=frame._device_hub.connect_button)
        view = bar.findChild(DeviceConnectionForm)
        anchor = frame._device_hub.connect_button
    QTest.qWait(230)
    assert view is not None and view.isVisible()
    anchor_bottom = anchor.mapToGlobal(QPoint(0, anchor.height())).y()
    assert view.mapToGlobal(QPoint()).y() >= anchor_bottom
    if qt_application.platformName() == "windows":
        assert frame.screen().availableGeometry().contains(
            QRect(view.mapToGlobal(QPoint()), view.size())
        )


@pytest.mark.parametrize("font_size", [12, 22])
def test_device_selector_and_legacy_connection_follow_fonts(
    qt_application, monkeypatch, font_size
):
    monkeypatch.setattr(
        BaseStyles,
        "font_for_role",
        classmethod(lambda _cls, _role, size=None: QFont("Microsoft YaHei", size or font_size)),
    )
    picker = DevicePicker()
    connection = DeviceConnectionForm([])
    picker.set_context(["demo-a"], ["demo-a", "demo-b"])
    for widget in (
        picker.description,
        picker.device_list,
        picker.select_all_button,
        connection.address,
    ):
        assert widget.font().pointSize() == font_size
    assert connection.address.minimumHeight() >= connection.address.fontMetrics().height() + 16
    for listing in (picker.device_list,):
        row_height = listing.item(0).sizeHint().height()
        assert row_height >= listing.fontMetrics().height() + 18
        assert listing.height() >= row_height * 2
        assert listing.verticalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOff


@pytest.mark.parametrize("theme", ["Light", "Dark"])
def test_main_window_device_bar_surface_tracks_theme_switch(frame, qt_application, theme):
    """从整窗取像素，防止原生窗口继承旧调色板导致白条或白色按钮。"""
    # 设备栏位于工作区内，需与正文共用底色。
    frame.setMicaEffectEnabled(False)
    frame.show()
    BaseStyles.switch_theme("Dark" if theme == "Light" else "Light")
    QTest.qWait(200)
    BaseStyles.switch_theme(theme)
    QTest.qWait(200)
    bar = frame._global_device_bar
    assert bar.isVisible()
    assert bar.palette().color(QPalette.ColorRole.Window) == QColor(BaseStyles.color("WINDOW_BG"))
    background = QColor(BaseStyles.color("CONTENT_BG"))
    rendered = frame.grab().toImage()
    point = bar._surface.mapTo(frame, QPoint(2, 2))
    scale = rendered.devicePixelRatio()
    assert rendered.pixelColor(round(point.x() * scale), round(point.y() * scale)) == background
    button = bar.targets_button
    point = button.mapTo(frame, QPoint(10, button.height() - 5))
    button_color = rendered.pixelColor(round(point.x() * scale), round(point.y() * scale))
    text_color = button.palette().color(QPalette.ColorRole.ButtonText)
    assert abs(button_color.lightness() - text_color.lightness()) >= 100


def test_picker_row_and_checkbox_clicks_each_toggle_once(qt_application):
    picker = DevicePicker()
    picker.resize(400, 250)
    picker.set_context([], ["demo-a"])
    picker.show()
    qt_application.processEvents()
    spy = QSignalSpy(picker.selection_requested)
    item = picker.device_list.item(0)
    rect = picker.device_list.visualItemRect(item)
    QTest.mouseClick(picker.device_list.viewport(), Qt.MouseButton.LeftButton, pos=rect.center())
    assert spy.count() == 1 and spy.at(0)[0] == ["demo-a"]
    QTest.mouseClick(
        picker.device_list.viewport(), Qt.MouseButton.LeftButton,
        pos=QPoint(rect.left() + 12, rect.center().y()),
    )
    assert spy.count() == 2 and spy.at(1)[0] == []
    picker.device_list.setCurrentItem(item)
    picker.device_list.setFocus()
    QTest.keyClick(picker.device_list, Qt.Key.Key_Space)
    assert spy.count() == 3 and spy.at(2)[0] == ["demo-a"]


def test_connection_panel_repeated_toggle_reuses_view_and_waits_for_cleanup(frame, qt_application):
    frame.show()
    frame._on_nav_requested("devices")
    frame._on_devices_updated([])
    qt_application.processEvents()
    button = frame._device_hub.connect_button
    assert button.text() == "连接设备"
    frame._show_global_connection()
    first = frame._connection_panel
    pairing = frame._adb_pairing
    assert button.text() == "收起连接" and button.accessibleName() == "收起连接"
    first.pairing_code.setText("012345")
    frame._show_global_connection()
    assert first.isHidden() and first.pairing_code.text() == ""
    assert not frame._device_hub.connect_button.isChecked()
    assert button.text() == "连接设备"
    assert pairing.calls == [("qr",), ("cancel",)]
    frame._show_global_connection()
    assert frame._connection_panel is first
    assert first.is_expanded and frame._device_hub.connect_button.isChecked()
    assert button.text() == "收起连接"
    assert len([call for call in pairing.calls if call == ("qr",)]) == 1
    pairing.finish()
    qt_application.processEvents()
    assert len([call for call in pairing.calls if call == ("qr",)]) == 1
    frame._show_global_connection()
    frame._show_global_connection()
    assert frame._connection_panel is first and first.is_expanded
    assert len([call for call in pairing.calls if call == ("qr",)]) == 2


@pytest.mark.parametrize("route", ["home", "apps", "tasks", "settings", "files"])
def test_connection_panel_leaving_overview_cancels_and_never_reopens(
    frame, qt_application, route,
):
    frame.show()
    frame._on_nav_requested("devices")
    frame._on_devices_updated([])
    qt_application.processEvents()
    assert frame._device_hub.connect_button.isEnabled()
    frame._device_hub.connect_button.click()
    panel = frame._connection_panel
    pairing = frame._adb_pairing
    if route == "files":
        frame._open_workspace_feature("devices", "files")
    else:
        frame._on_nav_requested(route)
    qt_application.processEvents()
    assert panel.isHidden() and not panel.is_expanded
    assert pairing.calls == [("qr",), ("cancel",)]
    frame._show_global_connection()
    pairing.finish()
    frame._on_nav_requested("devices")
    qt_application.processEvents()
    assert panel.isHidden() and not frame._device_hub.connect_button.isChecked()
    assert frame._device_hub.connect_button.text() == "连接设备"
    assert pairing.calls == [("qr",), ("cancel",)]


def test_connection_panel_collapsed_restores_cards_and_creates_no_window(frame, qt_application):
    frame.show()
    frame._on_nav_requested("devices")
    frame._on_devices_updated(["demo-a"])
    hub = frame._device_hub
    wait_for_stable_geometry(qt_application, (hub, hub.toolbar, hub.cards_container))
    collapsed_top = hub.cards_container.y()
    visible_windows = {widget for widget in qt_application.topLevelWidgets() if widget.isVisible()}
    assert frame._adb_pairing is None
    hub.connect_button.click()
    panel = frame._connection_panel
    wait_until(qt_application, lambda: (
        panel._reveal_animation.state() == QAbstractAnimation.State.Stopped
        and not panel._transition_active
    ))
    wait_for_stable_geometry(qt_application, (hub, panel, hub.cards_container))
    assert hub.cards_container.y() > collapsed_top
    assert hub.toolbar.geometry().bottom() < panel.y()
    assert panel.geometry().bottom() < hub.cards_container.y()
    assert {widget for widget in qt_application.topLevelWidgets() if widget.isVisible()} == (
        visible_windows
    )
    hub.connect_button.click()
    wait_until(qt_application, lambda: (
        panel._reveal_animation.state() == QAbstractAnimation.State.Stopped
        and not panel._transition_active
    ))
    wait_for_stable_geometry(qt_application, (hub, hub.toolbar, hub.cards_container))
    assert hub.cards_container.y() == collapsed_top
    assert panel.isHidden()


def test_connection_panel_pages_align_with_device_card_content(frame, qt_application):
    frame.show()
    frame._on_nav_requested("devices")
    frame._on_devices_updated(["demo-a"])
    hub = frame._device_hub
    hub.connect_button.click()
    panel = frame._connection_panel
    pairing = frame._adb_pairing
    pairing.finish("Idle", "")
    card = hub._cards["demo-a"]
    for page, content in (
        ("qr", panel.qr_text),
        ("manual", panel.pairing_address),
        ("address", panel.address_form.address),
    ):
        panel.request_page(page)
        wait_for_stable_geometry(qt_application, (panel, content, card))
        left = card.selection.mapTo(hub, QPoint()).x()
        assert content.mapTo(hub, QPoint()).x() == left
        assert panel.stack.currentWidget().mapTo(hub, QPoint()).x() == left
        assert (
            panel.stack.currentWidget().mapTo(hub, QPoint()).x()
            + panel.stack.currentWidget().width()
            <= card.x() + card.width() - (left - card.x())
        )


def test_pairing_invalidation_precedes_environment_recheck_only(frame):
    calls = []
    frame._adb_pairing = SimpleNamespace(invalidate=lambda reason: calls.append(reason))
    frame._adb_environment = SimpleNamespace(
        recheck=lambda: calls.append("recheck"),
        set_selection_mode=lambda mode: calls.append(mode),
        set_native_only=lambda enabled: calls.append(enabled),
    )
    frame.recheck_adb_environment()
    assert calls == ["environment_recheck", "recheck"]
    frame.set_adb_selection_mode("native")
    frame.set_adb_native_only(True)
    assert calls == ["environment_recheck", "recheck", "native", True]
    frame._adb_pairing = None
    frame._adb_environment = None


def test_device_management_actions_are_routed_from_overview(frame, qt_application, monkeypatch):
    """概览入口复用当前多选和原信号，功能页顶部只承担目标及会话选择。"""
    refresh = Mock()
    monkeypatch.setattr(frame.left_panel, "request_device_refresh", refresh)
    frame.show()
    frame._on_devices_updated(["demo-a", "demo-b"])
    frame._on_nav_requested("devices")
    qt_application.processEvents()
    hub = frame._device_hub
    assert hub.isVisibleTo(frame)
    assert not frame._global_device_bar.isVisibleTo(frame)
    hub.refresh_button.click()
    refresh.assert_called_once_with()
    disconnected = QSignalSpy(frame.left_panel.signals.disconnect_requested)
    frame.left_panel._devices_tab.set_selected_devices(["demo-a"])
    frame.left_panel._devices_tab.set_selected_devices(["demo-b"])
    hub.disconnect_button.click()
    assert disconnected.count() == 1
    assert disconnected.at(0)[0] == ["demo-b"]
    frame._on_nav_requested("apps")
    qt_application.processEvents()
    bar = frame._global_device_bar
    assert bar.isVisibleTo(frame)
    assert [button for button in bar.findChildren(QAbstractButton)
            if button.isVisibleTo(frame)] == [bar.targets_button]
    frame._show_global_connection()
    assert bar._connection is None
    assert frame._connection_panel is None and frame._adb_pairing is None


@pytest.mark.parametrize("font_size", [12, 22])
@pytest.mark.parametrize("width", [500, 1440])
def test_device_bar_and_picker_close_fit_real_window(
    frame, qt_application, monkeypatch, width, font_size
):
    monkeypatch.setattr(
        BaseStyles,
        "font_for_role",
        classmethod(lambda _cls, _role, size=None: QFont("Microsoft YaHei", size or font_size)),
    )
    host = frame._workspace_feature_hosts["apps"]
    host.register_feature("probe", "测试会话", "", lambda _key: QWidget())
    frame._on_devices_updated(["demo-a", "demo-b"])
    frame._global_device_bar.selection_requested.emit(["demo-a", "demo-b"])
    frame._open_workspace_feature("apps", "probe")
    frame._choose_global_session("demo-a")
    frame._screen_adapter.screen.available_size = QSize(width, 1100)
    frame.show()
    bar = frame._global_device_bar
    bar._apply_fonts()
    frame.resize(width, 900)
    QTest.qWait(300)
    assert frame.width() == width
    for control in (bar.targets_button,):
        assert control.isVisibleTo(frame)
        bounds = QRect(control.mapTo(bar, QPoint()), control.size())
        assert bar.rect().contains(bounds), (control.accessibleName(), bounds, bar.rect())
        assert control.height() >= control.fontMetrics().height()
    assert bar.target_row.isVisible()
    assert [button for button in bar.findChildren(QAbstractButton)
            if button.isVisibleTo(frame)] == [bar.targets_button]
    assert bar.session_hint.isHidden()
    bar.open_picker()
    picker = bar._picker
    qt_application.processEvents()
    for control in (picker.device_list, picker.clear_button, picker.close_button):
        assert control.isVisible()
        assert picker.rect().contains(mapped_rect(control, picker))
        assert control.height() >= control.fontMetrics().height()
    assert mapped_rect(picker.close_button, picker).top() > mapped_rect(
        picker.clear_button, picker,
    ).bottom()
    assert picker.session_box.isHidden()
    assert picker.select_all_button.isHidden()


def test_overview_disconnect_button_keeps_selection_enablement(qt_application):
    bar = DeviceHubPage()
    bar.set_device_context([], ["demo-a"], "ready")
    assert not bar.disconnect_button.isEnabled()
    assert bar.disconnect_button.toolTip() == "断开已勾选设备的 ADB 连接"
    assert bar.disconnect_button.accessibleName() == "断开已勾选设备的 ADB 连接"
    disconnect = QSignalSpy(bar.disconnect_requested)
    bar.set_device_context(["demo-a"], ["demo-a"], "ready")
    assert bar.disconnect_button.isEnabled()
    bar.show()
    QTest.mouseClick(bar.disconnect_button, Qt.MouseButton.LeftButton)
    assert disconnect.count() == 1
    bar.set_device_context([], ["demo-a"], "ready")
    assert not bar.disconnect_button.isEnabled()
    QTest.mouseClick(bar.disconnect_button, Qt.MouseButton.LeftButton)
    assert disconnect.count() == 1


def test_device_bar_status_color_tracks_state_and_theme(qt_application):
    bar = DeviceContextBar()
    bar.show()
    for state, caption, color_key in (
        ("ready", "在线 1 台", "LOG_SUCCESS"),
        ("scanning", "正在扫描", "LOG_INFO"),
        ("unavailable", "ADB 暂不可用", "LOG_WARNING"),
        ("empty", "未发现设备", "TEXT_SECONDARY"),
    ):
        devices = [] if state == "empty" else ["demo-a"]
        bar.set_context(devices, devices, state)
        for theme in ("Light", "Dark"):
            BaseStyles.switch_theme(theme)
            qt_application.processEvents()
            assert bar.status_label.text() == caption
            assert bar.status_label.palette().color(QPalette.ColorRole.WindowText) == QColor(
                BaseStyles.color_for(theme, color_key)
            )


@pytest.mark.parametrize("state", ["ready", "scanning", "unavailable", "empty"])
def test_large_font_device_status_remains_accessible_in_narrow_bar(
    qt_application, monkeypatch, state
):
    monkeypatch.setattr(
        BaseStyles,
        "font_for_role",
        classmethod(lambda _cls, _role, size=None: QFont("Microsoft YaHei", size or 22)),
    )
    bar = DeviceContextBar()
    bar.resize(452, 200)
    devices = [] if state == "empty" else ["demo-a", "demo-b"]
    bar.set_context(devices, devices, state)
    bar.show()
    qt_application.processEvents()
    assert bar.width() == 452
    assert bar.status_label.text() in bar.targets_button.accessibleDescription()
    assert bar.rect().contains(mapped_rect(bar.targets_button, bar))


def test_large_font_session_close_remains_readable_in_picker(qt_application, monkeypatch):
    monkeypatch.setattr(
        BaseStyles,
        "font_for_role",
        classmethod(lambda _cls, _role, size=None: QFont("Microsoft YaHei", size or 22)),
    )
    window = QWidget()
    window.resize(452, 360)
    layout = QVBoxLayout(window)
    layout.setContentsMargins(0, 0, 0, 0)
    bar = DeviceContextBar(window)
    layout.addWidget(bar)
    layout.addStretch(1)
    source = ComboBox()
    source.addItem("demo-a", userData="demo-a")
    close = PushButton("关闭应用管理")
    bar.set_context(["demo-a", "demo-b"], ["demo-a", "demo-b"], "ready")
    bar.set_session_context(source, close)
    window.show()
    qt_application.processEvents()
    assert window.width() == 452
    assert bar.targets_button.isVisible()
    assert bar.rect().contains(mapped_rect(bar.targets_button, bar))
    bar.open_picker()
    picker = bar._picker
    qt_application.processEvents()
    assert picker.session_combo.currentData() == "demo-a"
    assert picker.close_button.isVisible()
    assert picker.close_button.width() >= picker.close_button.iconSize().width() + 16
    assert picker.close_button.height() >= picker.close_button.fontMetrics().height() + 16
    assert picker.close_button.font().pointSize() == 22
    assert picker.close_button.accessibleName() == "关闭应用管理"
    assert picker.close_button.text() == ""
    assert "关闭应用管理" in picker.close_button.toolTip()
    assert_scroll_target_reachable(picker.scroll_area, picker.close_button)
    current_row = picker.device_list.itemWidget(picker.device_list.item(0))
    assert current_row.isAncestorOf(picker.close_button)


def test_session_switch_keeps_batch_targets_and_obeys_running_lock(frame, qt_application):
    host = frame._workspace_feature_hosts["apps"]
    host.register_feature("probe", "测试会话", "", lambda _key: QWidget())
    frame.show()
    frame._on_devices_updated(["demo-a", "demo-b"])
    frame._global_device_bar.selection_requested.emit(["demo-a", "demo-b"])
    frame._open_workspace_feature("apps", "probe")
    qt_application.processEvents()
    bar = frame._global_device_bar
    assert host.current_device_id == ""
    assert bar.targets_button.isVisible()
    bar.open_picker()
    assert bar._picker.session_box.isHidden()
    frame._choose_global_session("demo-a")
    assert host.current_device_id == "demo-a"
    first = host.registry.current_key
    frame._choose_global_session("demo-b")
    assert host.current_device_id == "demo-b"
    assert host.registry.get(first) is not None
    assert frame.left_panel.selected_devices == ["demo-a", "demo-b"]
    host.set_device_selection_locked("probe", True, "运行中")
    assert not bar.session_combo.isEnabled()
    picker = bar._picker
    for index in range(picker.device_list.count()):
        row = picker.device_list.itemWidget(picker.device_list.item(index))
        assert not row.check_box.isEnabled()
    assert picker.close_button.isEnabled()
    selection = QSignalSpy(picker.selection_requested)
    picker.device_list.setCurrentRow(0)
    QTest.keyClick(picker.device_list, Qt.Key.Key_Space)
    assert selection.count() == 0
    frame._choose_global_session("demo-a")
    assert host.current_device_id == "demo-b"
    host.set_device_selection_locked("probe", False)
    frame._choose_global_session("demo-a")
    assert host.registry.current_key == first


def test_single_list_changes_target_without_losing_cached_page(frame, qt_application):
    host = frame._workspace_feature_hosts["apps"]
    host.register_feature("probe", "测试会话", "", lambda _key: QWidget())
    frame.show()
    frame._on_devices_updated(["demo-a", "demo-b"])
    bar = frame._global_device_bar
    bar.selection_requested.emit(["demo-b"])
    frame._open_workspace_feature("apps", "probe", device_id="demo-a")
    qt_application.processEvents()
    page = host.stack.currentWidget()
    location = frame._current_navigation_location
    bar.open_picker()
    picker = bar._picker
    item = picker.device_list.item(0)
    assert item.checkState() == Qt.CheckState.Unchecked
    picker.device_list.setCurrentItem(item)
    picker.device_list.setFocus()
    QTest.keyClick(picker.device_list, Qt.Key.Key_Space)
    assert frame.left_panel.selected_devices == ["demo-a"]
    assert item.checkState() == Qt.CheckState.Checked
    QTest.keyClick(picker.device_list, Qt.Key.Key_Space)
    assert frame.left_panel.selected_devices == []
    assert item.checkState() == Qt.CheckState.Unchecked
    assert host.stack.currentWidget() is page
    assert not picker.close_button.isVisible()
    assert bar.session_combo.currentData() == "demo-a"
    assert frame._current_navigation_location == location
    frame._on_devices_updated(["demo-b"])
    assert picker.device_list.count() == 2
    assert [picker.device_list.item(index).data(Qt.ItemDataRole.UserRole)
            for index in range(picker.device_list.count()) if
            picker.device_list.item(index).data(Qt.ItemDataRole.UserRole)] == ["demo-b"]
    assert not picker.close_button.isVisible()
    assert host.stack.currentWidget() is page


@pytest.mark.parametrize("section,feature", [
    ("apps", "manager"), ("devices", "files"), ("system", "logcat"),
])
def test_no_device_primary_action_opens_device_management(frame, qt_application, section, feature):
    frame.show()
    frame._on_devices_updated([])
    frame._open_workspace_feature(section, feature)
    qt_application.processEvents()
    host = frame._workspace_feature_hosts[section]
    assert host.stack.currentWidget() is host.no_device_page
    assert host.no_device_page.choose_button.text() == "前往设备列表"
    host.no_device_page.choose_button.click()
    qt_application.processEvents()
    assert frame.stackedWidget.currentWidget() is frame._devices_page
    assert frame._devices_page.current_route.feature == "overview"
    assert frame._device_hub.connect_button.isVisibleTo(frame)
    assert not frame._global_device_bar.is_selector_expanded


@pytest.mark.parametrize("section,feature", [
    ("devices", "files"), ("apps", "manager"),
    ("apps", "overview"), ("apps", "media"), ("system", "overview"),
    ("system", "logcat"), ("system", "performance"),
])
@pytest.mark.parametrize("window_width", [860, 1017])
def test_workspace_selection_keeps_visible_page_and_bar_geometry(
    frame, qt_application, monkeypatch, section, feature, window_width
):
    monkeypatch.setattr("gui.dialogs.app_manager.AppManagerPage._load_apps", Mock())
    monkeypatch.setattr("gui.dialogs.file_explorer.FileExplorerPage._refresh", Mock())
    frame._on_devices_updated(["demo-device-01", "demo-b"])
    bar = frame._global_device_bar
    bar.selection_requested.emit(["demo-device-01"])
    frame.show()
    assert frame._open_workspace_feature(section, feature, device_id="demo-device-01")
    host = frame._workspace_feature_hosts[section]
    page = host.stack.currentWidget()
    qt_application.processEvents()
    wait_until(qt_application, lambda: (
        frame.navigationInterface.panel.expandAni.state() == QAbstractAnimation.State.Stopped
        and frame._page_transition.animation.state() == QAbstractAnimation.State.Stopped
    ))
    # 首次显示会恢复窗口尺寸，必须在恢复完成后检查截图对应的实际可用宽度。
    frame.resize(window_width, 900)
    qt_application.processEvents()
    wait_until(qt_application, lambda: (
        frame.navigationInterface.panel.expandAni.state() == QAbstractAnimation.State.Stopped
    ))
    wait_for_stable_geometry(qt_application, (frame, bar, host, page))
    assert frame.size() == QSize(window_width, 900)
    initial = (bar.height(), mapped_rect(host, frame).top(), host.current_device_id)
    location = frame._current_navigation_location
    for selected in ([], ["demo-b"], ["demo-device-01"]):
        # 其他页面更新共享目标时不重定向已有会话；本页下拉切换另有回归覆盖。
        frame.left_panel._devices_tab.set_selected_devices(selected)
        wait_for_stable_geometry(qt_application, (frame, bar, host, page))
        assert bar.isVisibleTo(frame)
        assert host.stack.currentWidget() is page
        assert (bar.height(), mapped_rect(host, frame).top(), host.current_device_id) == initial
        assert frame._current_navigation_location == location
        if host.feature_requires_device(feature):
            assert mapped_rect(bar.session_combo, bar).top() == (
                mapped_rect(bar.session_target, bar).top()
            )
            assert bar.session_hint.isHidden()
            assert bar.session_combo.currentData() == "demo-device-01"
            assert bar.session_hint.text() == (
                "在线" if "demo-device-01" in selected else "未选为操作目标"
            )
            assert bar.session_hint.text() in bar.session_combo.accessibleDescription()


@pytest.mark.parametrize("route", [
    "homePage", "devicesPage", "filesPage", "appManagerPage", "appsPage",
    "screenshotsPage", "systemPage", "logcatPage", "performancePage", "tasksPage", "settingsPage",
])
def test_page_scrollbars_stay_close_to_content(frame, qt_application, monkeypatch, route):
    monkeypatch.setattr("gui.dialogs.app_manager.AppManagerPage._load_apps", Mock())
    monkeypatch.setattr("gui.dialogs.file_explorer.FileExplorerPage._refresh", Mock())
    frame._on_devices_updated(["demo-a", "demo-b", "demo-c", "demo-d"])
    frame._global_device_bar.selection_requested.emit(["demo-a"])
    frame.show()
    frame.navigationInterface.widget(route).click()
    qt_application.processEvents()
    wait_until(qt_application, lambda: (
        frame.navigationInterface.panel.expandAni.state() == QAbstractAnimation.State.Stopped
        and frame._page_transition.animation.state() == QAbstractAnimation.State.Stopped
    ))
    window_width = 860 if route == "homePage" else 1048
    frame.resize(window_width, 500)
    qt_application.processEvents()
    # 跨过展开断点时先由宽度定时器发起导航收起，再在动画结束后刷新内容。
    # 只等动画处于 Stopped 会在它还没启动时就测到上一轮视口。
    wait_until(qt_application, lambda: (
        not frame._navigation_layout_timer.isActive()
        and frame.navigationInterface.panel.expandAni.state() == QAbstractAnimation.State.Stopped
        and not frame._navigation_reflow_timer.isActive()
        and not frame._workspace_constraint_refresh_timer.isActive()
    ))
    page = frame.stackedWidget.currentWidget()
    assert frame.navigationInterface.panel.currentItem() is frame.navigationInterface.widget(route)
    if frame._global_device_bar.isVisibleTo(frame):
        assert frame._global_device_bar.page_title.text() == page.accessibleName()
    wait_for_stable_geometry(qt_application, (frame, page))
    assert frame.size() == QSize(window_width, 500)
    areas = page.findChildren(QScrollArea)
    if isinstance(page, QScrollArea):
        areas.append(page)
    assert areas
    checked = 0
    for area in areas:
        if not area.isVisibleTo(frame):
            continue
        delegate = getattr(area, "delegate", None) or getattr(area, "scrollDelagate", None)
        if delegate is None or not delegate.vScrollBar.isVisibleTo(frame):
            continue
        bar = delegate.vScrollBar
        # 工作区的实色留白移到了视口外。轨道覆盖留白并与滚动区下边界对齐。
        track = mapped_rect(bar, area)
        viewport = area.viewport().geometry()
        margins = area.viewportMargins()
        if margins.bottom():
            assert margins.bottom() == 8
            assert abs(track.bottom() - area.rect().bottom()) <= 2, route
        assert viewport.marginsAdded(margins).adjusted(-2, -2, 2, 2).contains(track), route
        # 阅读留白在正文内部；滚动条与 viewport 对齐，不能拿卡片边缘作外壳边界。
        assert abs(
            mapped_rect(bar, area).right() - area.viewport().geometry().right()
        ) <= 2, route
        cards = [card for card in area.widget().findChildren(QWidget)
                 if isinstance(card, (CardWidget, SettingCard))
                 and card.isVisibleTo(area.widget())]
        anchors = cards or [button for button in area.widget().findChildren(QAbstractButton)
                            if button.isVisibleTo(area.widget())]
        if anchors:
            for anchor in anchors:
                if anchor.height() <= area.viewport().height():
                    assert_scroll_target_reachable(area, anchor)
                    continue
                # 长卡片无需同时装进短窗口，但四角和每个动作都必须能滚动到达。
                rect = anchor.rect()
                corners = (rect.topLeft(), rect.topRight(), rect.bottomLeft(), rect.bottomRight())
                for corner in corners:
                    position = anchor.mapTo(area.widget(), corner)
                    area.ensureVisible(position.x(), position.y(), 1, 1)
                    qt_application.processEvents()
                    assert area.viewport().rect().contains(anchor.mapTo(area.viewport(), corner))
                for button in anchor.findChildren(QAbstractButton):
                    if button.isVisibleTo(anchor):
                        assert_scroll_target_reachable(area, button)
            checked += 1
    if route in {"homePage", "settingsPage", "appsPage", "systemPage", "performancePage"}:
        assert checked > 0


@pytest.mark.parametrize("route", ["home", "settings"])
def test_page_scrollbar_uses_full_viewport_and_accepts_drag(frame, qt_application, route):
    frame.show()
    frame._on_nav_requested(route)
    page = frame.stackedWidget.currentWidget()
    qt_application.processEvents()
    wait_until(qt_application, lambda: (
        frame.navigationInterface.panel.expandAni.state() == QAbstractAnimation.State.Stopped
        and frame._page_transition.animation.state() == QAbstractAnimation.State.Stopped
    ))
    for width in (1048, 860, 1048, 860):
        frame.resize(width, 500)
        qt_application.processEvents()
        wait_until(qt_application, lambda: (
            frame.navigationInterface.panel.expandAni.state() == QAbstractAnimation.State.Stopped
        ))
        wait_for_stable_geometry(qt_application, (frame, page, page.viewport()))
        assert frame.size() == QSize(width, 500)
        assert page.viewport().geometry() == page.rect()
        bar = page.scrollDelagate.vScrollBar
        assert bar.isVisibleTo(frame) is (page.verticalScrollBar().maximum() > 0)
        assert page.viewport().geometry().contains(mapped_rect(bar, page))
        assert abs(mapped_rect(bar, page).right() - page.viewport().geometry().right()) <= 2
        assert page.horizontalScrollBar().maximum() == 0
    assert bar.isVisibleTo(frame)
    start = bar.handle.geometry().center()
    QTest.mousePress(bar, Qt.MouseButton.LeftButton, pos=start)
    QTest.mouseMove(bar, start + QPoint(0, 60))
    QTest.mouseRelease(bar, Qt.MouseButton.LeftButton, pos=start + QPoint(0, 60))
    wait_until(qt_application, lambda: page.verticalScrollBar().value() > 0)
    page.verticalScrollBar().setValue(page.verticalScrollBar().maximum())
    wait_for_stable_geometry(qt_application, (page, page.widget(), bar))
    if route == "settings":
        last = page.about_panel
    else:
        last = page.widget().layout().itemAt(page.widget().layout().count() - 1).widget()
    assert mapped_rect(last, page.viewport()).bottom() <= page.viewport().rect().bottom()
    if route == "settings":
        assert (
            page.viewport().rect().bottom() - mapped_rect(last, page.viewport()).bottom()
            == page.expand_layout.contentsMargins().bottom()
        )


@pytest.mark.parametrize(
    "section, old, new",
    [
        ("devices", "remote-control", "overview"),
        ("devices", "remote", "overview"),
        ("apps", "packages", "manager"),
        ("apps", "diagnostics", "overview"),
        ("system", "settings", "overview"),
        ("system", "device", "overview"),
    ],
)
def test_legacy_routes_resolve_without_duplicate_navigation(frame, section, old, new):
    host = frame._workspace_feature_hosts[section]
    assert host.has_feature(old)
    assert old not in [item.feature for item in host.navigation_items()]
    assert frame._open_workspace_feature(section, old)
    assert host.current_feature == new


def test_queued_window_theme_refresh_is_cancelled_with_window(
    without_cocoa_glass, frame, qt_application,
):
    callback = Mock()
    frame._refresh_window_chrome_theme = callback
    frame.show()
    assert callback.call_count == 1
    frame._unbind_window_screen()
    frame.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    qt_application.processEvents()
    assert callback.call_count == 1


def test_window_destruction_releases_hidden_device_coordinator(
    frame, qt_application, monkeypatch
):
    """保留 Python 引用时，隐藏协调器也必须随主窗销毁并断开全局样式连接。"""

    coordinator = frame.left_panel
    destroyed = QSignalSpy(coordinator.destroyed)
    errors = []
    monkeypatch.setattr(sys, "excepthook", lambda *error: errors.append(error))
    frame._unbind_window_screen()
    frame.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    try:
        BaseStyles.theme_changed.emit(BaseStyles.current_theme())
        BaseStyles.fonts_changed.emit(BaseStyles.current_font_config())
        assert destroyed.count() == 1
        assert not isValid(coordinator)
        assert errors == []
    finally:
        if isValid(coordinator):
            coordinator.deleteLater()
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

@pytest.mark.parametrize("font_size,count", [(12, 1), (22, 4), (22, 20)])
@pytest.mark.parametrize("language", ["zh_CN", "en_US", "zh_HK"])
def test_device_picker_respects_short_window_height(
    monkeypatch, qt_application, font_size, count, language,
):
    from gui.i18n import install_translators, tr

    translators = install_translators(qt_application, language)
    monkeypatch.setattr(BaseStyles, "font_for_role", classmethod(
        lambda cls, role, size=None: QFont("Arial", size if size is not None else font_size)
    ))
    window = QWidget()
    layout = QVBoxLayout(window)
    bar = DeviceContextBar(window)
    layout.addWidget(bar)
    layout.addStretch()
    window.resize(720, 360)
    window.show()
    devices = [f"device-{index}" for index in range(count)]
    bar.set_context([devices[0]], devices, "ready")
    combo = ComboBox()
    combo.addItem(devices[0], userData=devices[0])
    close = PushButton(tr("关闭当前日志会话"))
    bar.set_session_context(combo, close)
    qt_application.processEvents()
    try:
        bar.open_picker()
        qt_application.processEvents()
        picker = bar._picker
        assert picker is not None and bar.is_selector_expanded
        assert not picker.isWindow()
        assert window.rect().contains(mapped_rect(picker, window))
        assert_scroll_target_reachable(picker.scroll_area, picker.clear_button)
        assert picker.close_button.isVisible()
        assert_scroll_target_reachable(picker.scroll_area, picker.close_button)
        bar.set_context([], devices, "ready")
        bar.set_session_context(None, None)
        assert not picker.close_button.isVisible()
        last = picker.device_list.item(count - 1)
        picker.device_list.setCurrentItem(last)
        qt_application.processEvents()
        last_row = picker.device_list.itemWidget(last)
        assert picker.scroll_area.viewport().rect().contains(
            mapped_rect(last_row, picker.scroll_area.viewport()))
        spy = QSignalSpy(picker.selection_requested)
        picker.select_all_button.click()
        assert spy.count() == 1 and len(spy.at(0)[0]) == count
        picker.clear_button.click()
        assert spy.count() == 2 and list(spy.at(1)[0]) == []
        picker.device_list.setCurrentItem(last)
        QTest.keyClick(picker.device_list, Qt.Key.Key_Space)
        assert spy.count() == 3 and list(spy.at(2)[0]) == [f"device-{count - 1}"]
        QTest.keyClick(picker.device_list, Qt.Key.Key_Escape)
        assert not bar.is_selector_expanded
        wait_until(qt_application, lambda: not picker.isVisible())
    finally:
        bar.dismiss_popups()
        window.close()
        window.deleteLater()
        for translator in translators:
            qt_application.removeTranslator(translator)
