"""将各平台的发现结果投影给功能页，保留缓存行与本轮可操作目标的区别。"""

from collections.abc import Mapping

from services.devices.device_capabilities import trusted_ios_target
from services.devices.device_context import DeviceContextSnapshot


def ios_log_context(
    records: Mapping[str, Mapping[str, str]], state: str,
    mirror_selection: tuple[str, ...], log_target: str | None,
) -> DeviceContextSnapshot:
    """未指定日志目标时沿用概览勾选，显式清空不恢复投屏目标。"""
    trusted = tuple(key for key, row in records.items() if trusted_ios_target(row))
    chosen = mirror_selection if log_target is None else (log_target,)
    selected = tuple(key for key in trusted if key in chosen and state == "ready")
    return DeviceContextSnapshot(selected, trusted, state, () if state == "ready" else trusted)


def combined_context(
    android: DeviceContextSnapshot, ios: DeviceContextSnapshot,
) -> DeviceContextSnapshot:
    """平台独立失效。保留 ADB 扫描中的最近目标，扫描失败时仅展示旧记录。"""
    pending = android.connected_devices if android.discovery_state == "unavailable" else ()
    if ios.discovery_state != "ready":
        pending += ios.connected_devices
    devices = android.connected_devices + ios.connected_devices
    selected = tuple(key for key in android.selected_devices + ios.selected_devices
                     if key in devices and key not in pending)
    state = android.discovery_state
    if ios.connected_devices and ios.discovery_state == "ready":
        state = "ready"
    return DeviceContextSnapshot(selected, devices, state, pending)
