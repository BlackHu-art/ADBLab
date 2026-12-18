"""只在已有会话和原资源持有者之间转发查看、关闭与任务来源请求。"""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

from shiboken6 import isValid

from gui.session_tasks import SessionTaskOwner
from gui.workspace_router import single_selection

if TYPE_CHECKING:
    from gui.main_frame import MainFrame


def session_task_owners(frame: MainFrame) -> tuple[SessionTaskOwner, ...]:
    """只枚举已有会话；隐藏、离线及失选不改变原资源 owner，不触发页面创建。"""
    owners = []
    for host in getattr(frame, "_workspace_feature_hosts", {}).values():
        for key in host.registry.keys():
            if key.feature not in ("performance", "logcat"):
                continue
            page = host.registry.get(key)
            if page is not None and isValid(page):
                owners.append(cast(SessionTaskOwner, page))
    panel = getattr(frame, "left_panel", None)
    remote = panel.remote_panel if panel is not None else None
    if remote is not None and isValid(remote):
        owners.append(cast(SessionTaskOwner, remote))
    return tuple(owners)


def session_task_labels(frame: MainFrame, owner: SessionTaskOwner) -> tuple[str, ...] | None:
    """展示采用原会话的安全设备名称，不把当前全局选择当作持续任务目标。"""
    bar = getattr(frame, "_global_device_bar", None)
    if bar is not None:
        for host in getattr(frame, "_workspace_feature_hosts", {}).values():
            for key in host.registry.keys():
                if host.registry.get(key) is owner and key.device_id:
                    return (bar.device_label(key.device_id),)
    return None


def open_session_task_source(frame: MainFrame, task_key: str) -> bool:
    """只定位公开快照匹配的现有 owner，不为旧记录创建替代页面或改全局选择。"""
    if frame._closing or not task_key.startswith("session:"):
        return False
    owner_key = task_key.removeprefix("session:")
    for section, host in frame._workspace_feature_hosts.items():
        for key in host.registry.keys():
            if key.feature not in ("logcat", "performance"):
                continue
            owner = host.registry.get(key)
            if owner is None or not isValid(owner) or host.registry.is_disposing(key):
                continue
            snapshot = cast(SessionTaskOwner, owner).task_snapshot()
            if snapshot is not None and snapshot.key == owner_key:
                return frame._open_workspace_feature(
                    section, key.feature, device_id=key.device_id,
                )
    remote = frame.left_panel.remote_panel
    if remote is not None and isValid(remote):
        if any(snapshot.key == owner_key for snapshot in remote.task_snapshots()):
            opened = frame._open_workspace_feature("devices", "overview")
            device = remote.task_device(owner_key)
            if opened and device is not None:
                frame._device_hub.locate_device(device)
            return opened
    return False


def sync_global_session_controls(frame: MainFrame) -> None:
    """设备任务显示当前页标题和所需目标入口，无设备任务保持独立页面。"""

    bar = getattr(frame, "_global_device_bar", None)
    if bar is None:
        return
    host = frame._current_feature_host()
    current = frame.stackedWidget.currentWidget()
    context = (host.device_context("logcat") if host and host.current_feature == "logcat"
               else frame.left_panel.device_context_snapshot())
    args = (context.selected_devices, context.connected_devices, context.discovery_state)
    if context.unconfirmed_devices:
        bar.set_context(*args, unconfirmed=context.unconfirmed_devices)
    else:
        bar.set_context(*args)
    device_overview = (
        host is not None and host.section_key == "devices"
        and host.current_feature == "overview"
    )
    bar.setVisible(host is not None and not device_overview)
    bar.set_page_title(current.accessibleName() if current is not None else "")
    if host is None:
        bar.set_session_context(None, None)
        return
    requires = host.feature_requires_device(host.current_feature)
    close = host.close_session_button
    bar.set_session_context(
        host.device_combo if requires else None,
        close if requires and not close.isHidden() else None,
        host.session_badge if not host.session_badge.isHidden() else None,
        single=single_selection(host),
        selection_locked=host.is_device_selection_locked(),
        close_scope="session",
    )


def choose_global_session(frame: MainFrame, device_id: str) -> None:
    """会话切换走原宿主入口，运行锁生效且不改写批量目标。"""

    host = frame._current_feature_host()
    if host is None or not host.device_combo.isEnabled():
        return
    for index in range(host.device_combo.count()):
        if host.device_combo.itemData(index) == device_id:
            host.device_combo.setCurrentIndex(index)
            break


def close_global_session(frame: MainFrame) -> None:
    host = frame._current_feature_host()
    if (host is not None and host.feature_requires_device(host.current_feature)
            and host.close_session_button.isEnabled()):
        host.close_current_session()
        frame._sync_global_session_controls()
