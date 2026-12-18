"""使用真实概览卡、会话控制器与同一滚动区构建独立投屏测试。"""

from gui.pages.device_hub import DeviceHubPage


def mirror_hub(remote) -> DeviceHubPage:
    return remote.panel._tab_scroll_areas[2].widget()


def mount_mirror_hub(remote) -> DeviceHubPage:
    scroll = remote.panel._tab_scroll_areas[2]
    if isinstance(scroll.widget(), DeviceHubPage):
        return scroll.widget()
    controls = scroll.takeWidget()
    hub = DeviceHubPage()
    hub.set_mirror_controls(controls, remote.settings_toggle)
    scroll.setWidget(hub)
    remote.bind_mirror_shortcuts(hub)
    hub.mirror_operation_requested.connect(remote.request_device_operation)
    hub.ios_selection_requested.connect(remote.set_ios_selection)

    def sync():
        locked = remote.is_mirror_selection_locked()
        hub.set_ios_selection(remote.ios_selection, locked)
        hub.set_mirror_operations(remote.device_operations(), selection_locked=locked)

    remote.device_operations_changed.connect(sync)
    sync()
    return hub


def select_targets(remote, devices, connected=None, *, state="ready"):
    """模拟发现与勾选的主窗投影，独立控制器依然执行真实准入校验。"""
    hub = mirror_hub(remote)
    if connected is not None:
        remote.set_connected_devices(connected)
    remote.set_mirror_discovery_state(state)
    hub.set_device_context(devices, devices if connected is None else connected, state)
    remote.set_target_devices(devices if state == "ready" else [])


def show_ios_devices(remote, records, state):
    mirror_hub(remote).set_ios_devices(records, state)
    remote.set_ios_devices(records, state)


def device_cards(remote):
    return {card.device_id: card for card in mirror_hub(remote).device_cards}
