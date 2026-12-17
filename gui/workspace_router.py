"""工作区导航目录、兼容入口、返回历史及一次性路由提交。"""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtWidgets import QWidget
from qfluentwidgets import FluentIcon

from gui.i18n import tr
from gui.pages.workspace_features import WorkspaceFeatureHost, WorkspaceRoute
from gui.styles.icon_loader import DEVICE_ICON
from gui.widgets.responsive_controller import ReflowReason

if TYPE_CHECKING:
    from gui.main_frame import MainFrame


def navigation_entries():
    """按侧栏顺序提供唯一的业务路由目录；翻译器就绪后才生成界面文案。"""
    return (
        ("devices", "overview", "devicesPage", DEVICE_ICON, tr("设备列表"),
         tr("双击设备行选择或取消操作目标，右侧按钮打开该设备工具")),
        ("devices", "files", "filesPage", FluentIcon.FOLDER, tr("文件管理"),
         tr("浏览、传输和管理当前设备的文件")),
        ("apps", "manager", "appManagerPage", FluentIcon.APPLICATION, tr("应用管理"),
         tr("查看已安装应用，管理列表中的应用")),
        ("apps", "overview", "appsPage", FluentIcon.CODE, tr("应用与诊断"),
         tr("应用包操作、文本输入、Monkey 测试与诊断报告")),
        ("apps", "media", "screenshotsPage", FluentIcon.CAMERA, tr("截图与屏幕"),
         tr("截图录屏，查看并保存截图")),
        ("system", "overview", "systemPage", FluentIcon.DEVELOPER_TOOLS, tr("系统工具"),
         tr("系统命令、设备配置、网络与模拟器操作")),
        ("system", "logcat", "logcatPage", FluentIcon.SCROLL, tr("实时日志"),
         tr("持续读取当前设备日志，支持应用过滤")),
        ("system", "performance", "performancePage", FluentIcon.SPEED_HIGH, tr("性能采集"),
         tr("配置采样，查看运行状态与采集结果")),
    )


_ALIASES = {
    "devices": {"remote": "overview", "remote-control": "overview"},
    "apps": {"packages": "manager", "monkey": "overview", "diagnostics": "overview"},
    "system": {"connectivity": "overview", "settings": "overview", "device": "overview"},
}


def register_aliases(host: WorkspaceFeatureHost) -> None:
    """兼容旧链接，不为旧入口创建额外的导航页或功能会话。"""
    for alias, target in _ALIASES.get(host.section_key, {}).items():
        host.register_alias(alias, target)


def single_selection(host: WorkspaceFeatureHost | None) -> bool:
    """性能采集允许同时勾选多台，其他固定设备的会话仅投影当前目标。"""
    return bool(host and host.feature_requires_device(host.current_feature)
                and host.current_feature != "performance")


def stable_workspace_route(route: WorkspaceRoute) -> WorkspaceRoute:
    """返回可进入历史的稳定位置，排除一次性激活参数。"""

    return WorkspaceRoute(route.section, route.feature, route.device_id)


def navigation_location_for_page(
    frame: MainFrame,
    page: QWidget | None,
) -> str | WorkspaceRoute | None:
    workspace_pages = getattr(frame, "_workspace_pages", {})
    for workspace_page in workspace_pages.values():
        if workspace_page is page:
            return frame._stable_workspace_route(workspace_page.current_route)
    route_key = getattr(page, "objectName", lambda: "")()
    return str(route_key) or None


def commit_navigation_location(
    frame: MainFrame,
    location: str | WorkspaceRoute | None,
    *,
    record_history: bool,
) -> None:
    """原子提交当前语义位置，并维护去重的应用级返回栈。"""

    if isinstance(location, WorkspaceRoute):
        location = stable_workspace_route(location)
    current = getattr(frame, "_current_navigation_location", None)
    if location is None or location == current:
        update_navigation_back_button(frame)
        return
    history = getattr(frame, "_navigation_history", None)
    if history is None:
        history = []
        frame._navigation_history = history
    if record_history and current is not None:
        if not history or history[-1] != current:
            history.append(current)
            del history[:-100]
    frame._current_navigation_location = location
    update_navigation_back_button(frame)


def update_navigation_back_button(frame: MainFrame) -> None:
    navigation = getattr(frame, "navigationInterface", None)
    if navigation is None:
        return
    can_go_back = bool(getattr(frame, "_navigation_history", ()))
    navigation.panel.returnButton.setEnabled(can_go_back)


def navigate_to_location(frame: MainFrame, location: str | WorkspaceRoute) -> bool:
    """在不产生新历史项的前提下恢复一个语义位置。"""

    if isinstance(location, WorkspaceRoute):
        return frame._open_workspace_feature(
            location.section,
            location.feature,
            device_id=location.device_id,
            _record_history=False,
        )
    for index in range(frame.stackedWidget.count()):
        page = frame.stackedWidget.widget(index)
        if page is not None and page.objectName() == location:
            frame.switchTo(page, _record_history=False, _target_location=location)
            return True
    return False


def navigate_back(frame: MainFrame, *_args) -> None:
    """返回上一个功能入口；设备弹层不改变页面或返回历史。"""

    frame._navigation_reopen_after_collapse = False
    frame._navigation_reopen_requires_wide = False
    frame._collapse_navigation_menu_after_switch()
    history = getattr(frame, "_navigation_history", [])
    if not history:
        frame._update_navigation_back_button()
        return
    target = history.pop()
    if not frame._navigate_to_location(target):
        history.append(target)
    frame._update_navigation_back_button()


def on_workspace_route_changed(frame: MainFrame, route: WorkspaceRoute) -> None:
    page = getattr(frame, "_workspace_pages", {}).get(route.section)
    if page is frame.stackedWidget.currentWidget():
        if frame._stable_workspace_route(route) != frame._current_navigation_location:
            frame._task_feedback.dismiss()
        location = (route.section, route.feature)
        if location != getattr(frame, "_device_popup_location", None):
            frame._global_device_bar.dismiss_popups()
            frame._device_popup_location = location
        if not getattr(frame, "_workspace_navigation_in_progress", False):
            frame._commit_navigation_location(
                route,
                record_history=False,
            )
        frame._sync_workspace_navigation_selection(route)
    frame._request_side_panel_reflow(frame, ReflowReason.EXPLICIT)


def on_nav_requested(frame: MainFrame, key: str | WorkspaceRoute) -> None:
    """把业务键映射到对应的 FluentWindow 主页面。"""
    if not getattr(frame, "_startup_complete", True) or getattr(frame, "_closing", False):
        return

    if isinstance(key, WorkspaceRoute):
        frame._open_workspace_feature(
            key.section,
            key.feature,
            device_id=key.device_id,
            payload=key.payload,
        )
        return

    pages = {
        "home": getattr(frame, "_home_page", None),
        "devices": getattr(frame, "_devices_page", None),
        "apps": getattr(frame, "_apps_page", None),
        "system": getattr(frame, "_system_page", None),
        "tasks": getattr(frame, "_tasks_page", None),
        "settings": getattr(frame, "_settings_page", None),
    }
    if key == "remote":
        frame._open_workspace_feature("devices", "overview")
        return
    page = pages.get(key)
    if page is None:
        return
    if key in getattr(frame, "_workspace_pages", {}):
        frame._open_workspace_feature(key, "overview")
        return
    frame.switchTo(page)
    if key == "tasks":
        frame._task_page.refresh()


def open_workspace_feature_now(
    frame: MainFrame, section: str, feature: str, *, device_id: str, payload,
    _record_history: bool,
) -> bool:
    """在现有准入和代次规则下打开路由，不把业务执行推迟到动画结束。"""

    if not getattr(frame, "_startup_complete", True) or getattr(frame, "_closing", False):
        return False
    if section == "remote":
        section = "devices"
    page = getattr(frame, "_workspace_pages", {}).get(section)
    if page is None:
        return False
    route = WorkspaceRoute(section, feature, device_id, payload)
    if not page.supports_route(route):
        frame.log_service.log(
            "WARNING",
            f"Unknown workspace route: {section}/{feature}",
        )
        return False
    previous_transition = getattr(
        frame,
        "_workspace_navigation_in_progress",
        False,
    )
    frame._workspace_navigation_in_progress = True
    try:
        opened = page.open_route(route)
    finally:
        frame._workspace_navigation_in_progress = previous_transition
    if not opened:
        frame.log_service.log(
            "WARNING",
            f"Unknown workspace route: {section}/{feature}",
        )
        return False
    stable_route = stable_workspace_route(page.current_route)
    commit_navigation_location(
        frame,
        stable_route,
        record_history=_record_history,
    )
    frame.switchTo(
        page,
        _record_history=False,
        _target_location=stable_route,
    )
    return opened
