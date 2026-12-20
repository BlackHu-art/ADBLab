"""验证工作台等待设备时的候选同步与路由恢复。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from PySide6.QtTest import QSignalSpy
from PySide6.QtWidgets import QWidget
from qfluentwidgets import FluentIcon

from gui.device_context_coordinator import select_operation_devices, sync_log_device_context
from gui.pages.workspace_features import WorkspaceFeatureHost, WorkspaceRoute
from gui.session_coordinator import choose_global_session
from services.devices.device_context import DeviceContextSnapshot


class _PayloadPage(QWidget):
    def __init__(self, _key) -> None:
        super().__init__()
        self.activations: list[object | None] = []
        self.deactivations: list[str] = []
        self.connected_states: list[bool] = []

    def activate(self, payload=None) -> None:
        self.activations.append(payload)

    def deactivate(self, reason: str) -> None:
        self.deactivations.append(reason)

    def set_device_connected(self, connected: bool) -> None:
        self.connected_states.append(connected)


def _host() -> WorkspaceFeatureHost:
    host = WorkspaceFeatureHost("system", "系统工具", QWidget())
    host.register_feature(
        "logcat",
        "实时日志",
        FluentIcon.SCROLL,
        _PayloadPage,
    )
    return host


def _combo_index(host: WorkspaceFeatureHost, device_id: str) -> int:
    return next(
        index
        for index in range(host.device_combo.count())
        if host.device_combo.itemData(index) == device_id
    )


def test_pending_route_resumes_when_online_device_is_explicitly_selected(qt_application):
    host = _host()
    payload = {"package_name": "example.package"}
    host.set_device_context([], ["device-1", "device-2"])

    assert host.open_feature("logcat", payload=payload) is True
    assert host.stack.currentWidget() is host.no_device_page

    host.set_device_context(["device-2"], ["device-2"])

    page = host.stack.currentWidget()
    assert isinstance(page, _PayloadPage)
    assert page.activations == [payload]
    assert page.connected_states[-1] is True
    assert host.pending_route is None
    assert host.current_device_id == "device-2"
    assert host.device_combo.count() == 1
    assert host.device_combo.currentData() == "device-2"
    assert host.device_combo.isEnabled() is False
    assert host.session_badge.text() == "在线"


def test_single_online_device_does_not_start_unselected_session(qt_application):
    host = _host()
    host.set_device_context([], ["device-1"])
    host.open_feature("logcat")
    assert host.stack.currentWidget() is host.no_device_page
    assert host.current_device_id == ""
    assert host.device_combo.isEnabled()
    host.device_combo.setCurrentIndex(_combo_index(host, "device-1"))
    assert isinstance(host.stack.currentWidget(), _PayloadPage)
    assert host.current_device_id == "device-1"


def test_pending_route_keeps_explicit_choice_and_empty_state_in_sync(qt_application):
    host = _host()
    route = WorkspaceRoute(
        "system",
        "logcat",
        payload={"package_name": "example.package"},
    )
    host.set_device_context([], ["device-1", "device-2"])

    assert host.open_route(route) is True
    assert host.current_device_id == ""
    assert host.device_combo.currentData() == ""
    assert host.device_combo.isEnabled() is True
    assert "选择当前查看的一台" in host.no_device_page.message_label.text()
    assert not host.no_device_page.choose_button.isHidden()
    assert host.no_device_page.choose_button.text() == "选择设备"
    choices = QSignalSpy(host.choose_device_requested)
    host.no_device_page.choose_button.click()
    assert choices.count() == 1

    host.set_device_context([], [])

    assert host.stack.currentWidget() is host.no_device_page
    assert host.pending_route == route
    assert host.current_device_id == ""
    assert host.device_combo.isHidden() is True
    assert "没有可用设备" in host.no_device_page.message_label.text()
    assert host.no_device_page.choose_button.isHidden() is False
    assert host.session_badge.text() == "等待选择设备"


def test_pending_route_ignores_cached_devices_until_one_platform_recovers(qt_application):
    host = _host()
    key = "ios:" + "a" * 24
    route = WorkspaceRoute("system", "logcat", payload={"package_name": "example.package"})
    host.set_device_context([], ["device-1"], "unavailable")
    host.set_additional_device_context(
        "logcat", DeviceContextSnapshot((), (key,), "unavailable", (key,))
    )
    host.open_route(route)

    manage = QSignalSpy(host.manage_devices_requested)
    choose = QSignalSpy(host.choose_device_requested)
    button = host.no_device_page.choose_button
    assert button.text() == "前往设备列表"
    button.click()
    assert manage.count() == 1 and choose.count() == 0

    host.set_device_context([], [], "ready")
    assert button.text() == "前往设备列表"
    host.set_additional_device_context("logcat", DeviceContextSnapshot((), (key,), "ready"))
    assert button.text() == "选择设备"
    button.click()
    assert manage.count() == 1 and choose.count() == 1
    assert host.pending_route == route


@pytest.mark.parametrize("selection", [["device-2"], []])
def test_mixed_platform_selection_never_opens_a_transient_session(qt_application, selection):
    """撤销原 iOS 勾选时，不能让旧 Android 设备抢先消费待选路由。"""
    host = _host()
    key = "ios:" + "a" * 24
    connected = ["device-1", "device-2"]
    panel = SimpleNamespace(
        remote_panel=SimpleNamespace(ios_selection=(key,)),
        set_selected_devices=lambda devices: host.set_device_context(devices, connected),
    )
    frame = SimpleNamespace(
        left_panel=panel,
        _current_remote_panel=lambda: None,
        _current_feature_host=lambda: host,
        _workspace_feature_hosts={"system": host},
        _ios_records={key: {"udid": "sample", "trust": "trusted"}},
        _ios_state="ready",
        _ios_log_target=None,
        _sync_log_device_context=lambda: sync_log_device_context(frame),
        _choose_global_session=lambda device: choose_global_session(frame, device),
    )
    panel.set_selected_devices(["device-1"])
    sync_log_device_context(frame)
    route = WorkspaceRoute("system", "logcat", payload={"package_name": "example.package"})
    host.open_route(route)
    assert host.pending_route == route

    select_operation_devices(frame, selection)

    assert [session.device_id for session in host.registry.keys()] == selection
    assert panel.remote_panel.ios_selection == (key,)
    if selection:
        assert host.current_device_id == "device-2"
        assert host.stack.currentWidget().activations == [route.payload]
        assert host.pending_route is None
    else:
        assert host.pending_route == route


def test_manual_device_choice_delivers_pending_payload_once(qt_application):
    host = _host()
    payload = {"package_name": "example.package"}
    host.set_device_context([], ["device-1", "device-2"])
    host.open_feature("logcat", payload=payload)

    host.device_combo.setCurrentIndex(_combo_index(host, "device-2"))

    page = host.stack.currentWidget()
    assert isinstance(page, _PayloadPage)
    assert page.activations == [payload]
    assert host.pending_route is None
    assert host.current_device_id == "device-2"


def test_hidden_pending_route_waits_for_activation_before_resume(qt_application):
    host = _host()
    payload = {"package_name": "example.package"}
    host.open_feature("logcat", payload=payload)
    host.deactivate()

    host.set_device_context(["device-1"], ["device-1"])

    assert host.stack.currentWidget() is host.no_device_page
    assert host.pending_route == WorkspaceRoute(
        "system",
        "logcat",
        payload=payload,
    )

    host.activate()

    page = host.stack.currentWidget()
    assert isinstance(page, _PayloadPage)
    assert page.activations == [payload]
    assert host.pending_route is None
    assert host.current_device_id == "device-1"
