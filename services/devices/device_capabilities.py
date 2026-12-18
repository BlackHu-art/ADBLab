"""设备发现和功能准入的纯值判断，平台资源仍由对应会话管理。"""

from collections.abc import Mapping


def ios_selectable(state: str, record: Mapping[str, object]) -> bool:
    """展示层可以不持有 USB 标识，执行层仍须确认实际目标。"""
    return state == "ready" and record.get("trust") == "trusted"


def trusted_ios_target(record: Mapping[str, object]) -> bool:
    """缓存的受信任设备可保留展示，启动时须另行核对发现状态。"""
    return record.get("trust") == "trusted" and bool(record.get("udid"))
