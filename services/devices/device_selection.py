"""操作选择与已有会话分离，避免扫描缓存或单选覆盖其他平台的目标。"""

from services.devices.device_context import DeviceContextSnapshot


def selectable(context: DeviceContextSnapshot, device: str) -> bool:
    """检查当前功能内的目标，拒绝晚到的失效选择请求。"""
    return device in context.connected_devices and device not in context.unconfirmed_devices


def mirror_targets(context: DeviceContextSnapshot) -> list[str]:
    """新镜像必须等待发现成功，已有镜像的停止仍由会话持有者处理。"""
    if context.discovery_state != "ready":
        return []
    return [device for device in context.selected_devices if selectable(context, device)]
