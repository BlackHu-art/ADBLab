"""协调两种发现快照、概览元数据、操作勾选和投屏状态。"""

from __future__ import annotations

from typing import TYPE_CHECKING

from core.startup_diagnostics import record_ui_phase
from gui.i18n import tr
from gui.pages.device_hub import _connection_kind, _device_name, _metadata_text
from gui.workspace_router import single_selection
from models.device_store import DeviceStore
from services.devices.device_catalog import ios_log_context
from services.devices.device_selection import selectable
from services.devices.ios_discovery import IOSDiscoverySnapshot
from services.devices.ios_identity import is_ios_device_key

if TYPE_CHECKING:
    from gui.main_frame import MainFrame


def on_ios_discovery(frame: MainFrame, snapshot: IOSDiscoverySnapshot) -> None:
    """将 Apple USB 快照交给概览、镜像与日志，单次枚举失败保留既有记录。"""
    if frame._closing or snapshot.state == "cancelled":
        return
    records = snapshot.records() if snapshot.state == "ready" else frame._ios_records
    if frame._ios_state == snapshot.state and records == frame._ios_records:
        return
    frame._ios_records = records
    frame._ios_state = snapshot.state
    if (snapshot.state == "ready" and frame._ios_log_target
            and records.get(frame._ios_log_target, {}).get("trust") != "trusted"):
        frame._ios_log_target = None
    frame._device_hub.set_ios_devices(records, snapshot.state)
    remote = frame.left_panel.remote_panel
    if remote is not None:
        remote.set_ios_devices(records, snapshot.state)
        frame._sync_device_labels()
    bar = frame._global_device_bar
    bar.set_device_labels({key: record["name"] for key, record in records.items()})
    bar.set_device_details({
        key: {
            "brand": "Apple", "model": record.get("model_name", ""),
            "system": record.get("system") or "iOS", "connection": "USB",
        } for key, record in records.items()
    })
    frame._sync_log_device_context()


def sync_log_device_context(frame: MainFrame) -> None:
    """日志页接收双平台设备，Apple 勾选不向 ADB 命令或投屏会话授予操作权限。"""
    host = getattr(frame, "_workspace_feature_hosts", {}).get("system")
    if host is None:
        return
    remote = frame.left_panel.remote_panel
    context = ios_log_context(
        frame._ios_records, frame._ios_state, remote.ios_selection if remote is not None else (),
        frame._ios_log_target,
    )
    host.set_additional_device_context("logcat", context)


def sync_device_context(frame: MainFrame, *_args) -> None:
    panel = getattr(frame, "left_panel", None)
    if panel is None:
        return
    context = panel.device_context_snapshot()
    selected = list(context.selected_devices)
    if frame._pending_package_device and selected != [frame._pending_package_device]:
        frame._package_query_invalidated = True
    connected = list(context.connected_devices)
    state = context.discovery_state
    remote = panel.remote_panel
    if remote is not None:
        remote.set_mirror_discovery_state(state)
        remote.set_connected_devices(connected if state == "ready" else [])
        remote.set_target_devices(frame._remote_operation_devices())
    pages = [getattr(frame, "_home_page", None)]
    pages.append(getattr(frame, "_device_hub", None))
    pages.extend(getattr(frame, "_workspace_pages", {}).values())
    for page in pages:
        setter = getattr(page, "set_device_context", None)
        if callable(setter):
            setter(selected, connected, state)
    frame._sync_device_metadata(connected)
    frame._sync_global_session_controls()


def sync_device_metadata(
    frame: MainFrame, devices: list[str], *, incremental: bool = False,
) -> None:
    """展示元数据独立于设备选择上下文；单设备响应只刷新该设备卡片。"""
    panel = frame.left_panel
    bar = getattr(frame, "_global_device_bar", None)
    hub = getattr(frame, "_device_hub", None)
    if hub is not None:
        records = {info["ip"]: info for info in DeviceStore.get_full_devices_info(devices)}
        for device in devices:
            records.setdefault(device, {"ip": device}).update(
                frame._device_metadata.get(device, {})
            )
        if bar is not None:
            def projected_name(device: str) -> str:
                record = records[device]
                if any(
                    _metadata_text(record.get(key))
                    for key in ("name", "alias", "Brand", "Model")
                ):
                    return _device_name(device, record)
                # 只沿用安全名称；带序号的任务标签重新参与命名会在每次刷新时重复前缀。
                fallback = bar.device_display_name(device)
                record["name"] = fallback
                return fallback

            names = {device: projected_name(device) for device in devices}
            # 任务栏使用品牌和型号组合名；设备卡独立展示品牌，不能把组合名写成用户别名。
            if bar.set_device_labels(names):
                # 电量等指标不改变显示名称，不应反复重建选择器和会话标签。
                labels = bar.device_labels()
                frame.adb_controller.action_results.set_target_labels(labels)
                apps = panel.app_panel
                if apps is not None:
                    apps.set_device_labels(labels)
                for host in frame._workspace_feature_hosts.values():
                    host.performance_sessions.set_device_labels(labels)
                frame._sync_device_labels()
            # 展示属性独立投影；仅品牌或版本变化也须更新已展开行，不改任务归属名称。
            bar.set_device_details({
                device: {
                    "brand": _metadata_text(info.get("Brand")),
                    "model": _metadata_text(info.get("Model")),
                    "android_version": (
                        _metadata_text(info.get("Aversion"))
                        or _metadata_text(info.get("Android Version"))
                    ),
                    "connection": _connection_kind(device),
                }
                for device, info in records.items()
            })
        if incremental:
            for record in records.values():
                hub.update_device_metadata(record)
        else:
            hub.set_device_metadata(list(records.values()))


def sync_device_labels(frame: MainFrame) -> None:
    """同名设备卡复用会话的稳定编号；发现排序变化不改变用户看到的目标。"""
    remote = frame.left_panel.remote_panel
    labels = frame._global_device_bar.device_labels()
    if remote is not None:
        labels.update(remote.ios_device_labels())
    frame._device_hub.set_device_labels(labels)


def on_device_info_updated(frame: MainFrame, device: str, info: dict) -> None:
    """只保留在线设备的展示字段；补充信息不写入用户配置或缓存唯一标识。"""

    if (
        frame._closing
        or device not in frame.left_panel.device_context_snapshot().connected_devices
    ):
        return
    generation = info.get("_overview_generation")
    if generation is not None and not frame.adb_controller.is_device_overview_current(
        device, generation,
    ):
        return
    metrics = (
        "Resolution", "Density", "Total Memory", "Available Memory", "Storage Total",
        "Storage Available", "Battery Level", "Battery Status",
    )
    fields = (
        "Brand", "Model", "Aversion", "SDK Version", "CPU Architecture", "Hardware", *metrics,
    )
    metadata = frame._device_metadata.setdefault(device, {})
    # 每次刷新都是新的设备快照，缺失的动态指标不能继续冒充本轮读取结果。
    for field in metrics:
        metadata.pop(field, None)
    for field in fields:
        value = str(info.get(field, "")).strip()
        if value and value.casefold() not in ("unknown", "n/a", "-"):
            metadata[field] = value
    frame._sync_device_metadata([device], incremental=True)


def select_operation_devices(frame: MainFrame, devices: list[str]) -> None:
    """一次选择同时提交操作目标并切换单设备会话，避免查看与准入互相脱节。"""
    remote = frame._current_remote_panel()
    if remote is not None and (
        remote.is_mirror_selection_locked()
        or frame.left_panel.device_context_snapshot().discovery_state != "ready"
    ):
        return
    host = frame._current_feature_host()
    single = single_selection(host)
    if single:
        devices = devices[-1:]
        if (host is not None and host.is_device_selection_locked() and devices
                and devices[0] != host.current_device_id):
            return
    if host is not None and host.current_feature == "logcat":
        target = devices[-1] if devices else ""
        if target and not selectable(host.device_context("logcat"), target):
            frame._sync_global_session_controls()
            return
        if is_ios_device_key(target) or (not target and is_ios_device_key(host.current_device_id)):
            frame._ios_log_target = target
            frame._sync_log_device_context()
        else:
            # 先清空苹果日志目标会让旧 ADB 勾选短暂成为唯一候选，反过来也一样。
            with host.batch_device_updates():
                frame._ios_log_target = ""
                frame._sync_log_device_context()
                frame.left_panel.set_selected_devices(devices)
        if target:
            frame._choose_global_session(target)
        return
    managing_apps = host is not None and host.current_feature == "manager"
    if managing_apps:
        record_ui_phase("apps.selection", count=len(devices))
    frame.left_panel.set_selected_devices(devices)
    if host is not None and devices:
        if single or (host.current_feature == "performance"
                      and host.current_device_id not in devices):
            frame._choose_global_session(devices[0])
    if managing_apps:
        record_ui_phase("apps.selected", count=len(devices))


def select_ios_overview_devices(frame: MainFrame, devices: list[str]) -> None:
    """设备列表显式勾选后，日志页再次使用设备列表的 Apple 选择。"""
    remote = frame.left_panel.remote_panel
    if remote is not None:
        previous = remote.ios_selection
        remote.set_ios_selection(devices)
        if previous != remote.ios_selection:
            frame._ios_log_target = None
            frame._sync_log_device_context()


def sync_mirror_operations(frame: MainFrame) -> None:
    """将会话状态与勾选锁投影到唯一设备列表，保留 Android 和 iOS 各自的目标。"""
    remote = frame.left_panel.remote_panel
    if remote is not None:
        locked = remote.is_mirror_selection_locked()
        frame._device_hub.set_ios_selection(remote.ios_selection, locked)
        frame._device_hub.set_mirror_operations(
            remote.device_operations(), selection_locked=locked,
        )


def on_devices_updated(frame: MainFrame, devices: list[str]):
    """仅在设备列表变化后刷新设备界面。"""
    if getattr(frame, "_closing", False):
        return
    frame._device_metadata = {
        device: info for device, info in frame._device_metadata.items() if device in devices
    }
    # 列表总会先发布选区，发现状态改变时再发布终态。两个信号已同步刷新页面。
    frame.left_panel.update_device_list(devices)
    frame.left_panel.refresh_device_choices()


def update_device_actions(frame: MainFrame, _devices=None) -> None:
    """更新首页入口提示；无设备时由目标页提供可恢复空态。"""

    selected_count = len(frame.left_panel.selected_devices)
    cards = getattr(getattr(frame, "_home_page", None), "tool_cards", {})
    for key in ("app_mgr", "file_explorer", "logcat", "performance"):
        card = cards.get(key)
        if card is not None:
            card.setEnabled(True)
            card.setToolTip(
                "" if selected_count else tr("打开后可前往设备页选择操作设备")
            )
    frame._sync_device_context()
