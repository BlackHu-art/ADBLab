"""按 USB 设备查询已安装应用及当前前台应用，供实时日志映射到真实可执行进程。"""

from __future__ import annotations

import json
import plistlib
import time
from collections.abc import Callable
from dataclasses import dataclass
from xml.parsers.expat import ExpatError

from core.exec import CommandRunner
from services.devices.ios_developer import developer_worker_command
from services.devices.ios_discovery import resolve_ios_tool
from services.devices.ios_identity import normalize_udid
from services.devices.ios_usbmux import TouchError, wda_request


class IOSAppQueryError(Exception):
    """只传递稳定错误码，工具原文可能含设备标识、应用明细或本机路径。"""


@dataclass(frozen=True, slots=True)
class IOSApp:
    """显示名和 Bundle ID 供识别，日志筛选只使用 executable。"""

    name: str
    bundle_id: str
    executable: str


def _check(udid: str, cancelled: Callable[[], bool]) -> None:
    if cancelled():
        raise IOSAppQueryError("cancelled")
    if not normalize_udid(udid):
        raise IOSAppQueryError("unavailable")


def _field(value: object) -> str:
    return value if isinstance(value, str) and value.isprintable() and len(value) <= 255 else ""


def _app(name: object, bundle: object, binary: object) -> IOSApp | None:
    executable, bundle_id = _field(binary), _field(bundle)
    if not bundle_id or not executable or "/" in executable:
        return None
    return IOSApp(_field(name) or executable, bundle_id, executable)


def list_ios_apps(
    udid: str, cancelled: Callable[[], bool] = lambda: False,
) -> tuple[IOSApp, ...]:
    """有线定向查询可执行应用；仅在旧版工具不认识新命令时改用兼容语法。"""
    _check(udid, cancelled)
    tool = resolve_ios_tool("ideviceinstaller")
    if not tool:
        raise IOSAppQueryError("tools_missing")
    args = [tool, "-u", udid]
    fields = ("CFBundleIdentifier", "CFBundleDisplayName", "CFBundleName", "CFBundleExecutable")
    options = [v for key in fields for v in ("-a", key)]
    result = CommandRunner.run(
        [*args, "list", "--all", "--xml", *options],
        timeout=7, native_only=True, native_tool=True, cancelled=cancelled,
    )
    _check(udid, cancelled)
    message = (result.error or result.output[:120]).casefold()
    if any(hint in message for hint in (
        "unrecognized option", "unknown option", "illegal option", "invalid option",
        "usage: ideviceinstaller",
    )):
        result = CommandRunner.run(
            [*args, "-l", "-o", "list_all", "-o", "xml"], timeout=7,
            native_only=True, native_tool=True, cancelled=cancelled,
        )
    _check(udid, cancelled)
    if not result.success:
        raise IOSAppQueryError("unavailable")
    try:
        entries = plistlib.loads(result.output.encode("utf-8"))
    except (ValueError, ExpatError, plistlib.InvalidFileException):
        raise IOSAppQueryError("unavailable") from None
    if not isinstance(entries, list):
        raise IOSAppQueryError("unavailable")
    apps: dict[str, IOSApp | None] = {}
    for entry in entries:
        if isinstance(entry, dict):
            app = _app(entry.get("CFBundleDisplayName") or entry.get("CFBundleName"),
                       entry.get("CFBundleIdentifier"), entry.get("CFBundleExecutable"))
            if app:
                # 同一 Bundle 的进程名有冲突就整批排除，后续重复项不能恢复该映射。
                prior = apps.get(app.bundle_id, app)
                apps[app.bundle_id] = (
                    prior if prior and prior.executable == app.executable else None
                )
    valid = (app for app in apps.values() if app is not None)
    return tuple(sorted(valid, key=lambda app: (app.name.casefold(), app.bundle_id)))


def current_ios_app(
    udid: str, cancelled: Callable[[], bool] = lambda: False,
) -> IOSApp:
    """读取已确定的前台进程；仅查询既有开发服务或已运行的 WDA，不创建控制会话。"""
    _check(udid, cancelled)
    command = developer_worker_command()
    if command:
        result = CommandRunner.run(
            command, input_bytes=(json.dumps(["frontmost", udid]) + "\n").encode("ascii"),
            timeout=6, native_tool=True, native_only=True, cancelled=cancelled,
        )
        _check(udid, cancelled)
        if result.success:
            try:
                row = json.loads(result.output)
            except ValueError:
                row = {}
            if row is None:
                # 已完成系统查询且没有唯一前台 App；避免把桌面或后台进程当作目标。
                raise IOSAppQueryError("no_foreground")
            if isinstance(row, dict):
                app = _app(row.get("name"), row.get("bundle"), row.get("executable"))
                if app:
                    return app
    try:
        # USBMux 按规范化身份绑定句柄，后续应用清单查询仍需工具枚举的原始标识。
        info = wda_request(
            normalize_udid(udid), "GET", "/wda/activeAppInfo", None, time.monotonic() + 2,
            lambda: _check(udid, cancelled),
        ).get("value")
    except TouchError:
        _check(udid, cancelled)
        raise IOSAppQueryError("frontmost_unavailable") from None
    bundle = _field(info.get("bundleId")) if isinstance(info, dict) else ""
    if bundle == "com.apple.springboard":
        raise IOSAppQueryError("no_foreground")
    if not bundle:
        raise IOSAppQueryError("frontmost_unavailable")
    for app in list_ios_apps(udid, cancelled):
        if app.bundle_id == bundle:
            return app
    raise IOSAppQueryError("frontmost_unavailable")
