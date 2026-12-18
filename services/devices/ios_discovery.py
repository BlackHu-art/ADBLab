"""只枚举 USB 上的 Apple 移动设备，提供独立于 ADB 的只读快照。"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import sys
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from pathlib import Path
from time import monotonic

from core.exec import CommandResult, CommandRunner
from services.devices.ios_identity import contains_udid, normalize_udid
from services.devices.ios_model_names import ios_model_name
from utils.runtime_tools import bundled_tool_path

_BASIC_PROPERTIES = {"name": "DeviceName", "model": "ProductType", "version": "ProductVersion"}
_BATTERY_DOMAIN = "com.apple.mobile.battery"
_DISK_DOMAIN = "com.apple.disk_usage"
_HARDWARE_PROPERTIES = {
    "cpu_arch": ("", "CPUArchitecture"),
    "build_version": ("", "BuildVersion"),
    "battery_level": (_BATTERY_DOMAIN, "BatteryCurrentCapacity"),
    "battery_charging": (_BATTERY_DOMAIN, "BatteryIsCharging"),
    "storage_total_bytes": (_DISK_DOMAIN, "TotalDiskCapacity"),
    "storage_free_bytes": (_DISK_DOMAIN, "TotalDataAvailable"),
}
_HARDWARE_BUDGET = 3.0


def _unsigned(value: str) -> int | None:
    """缺失或异常的命令输出不应被解释成零电量或零可用空间。"""
    return int(value) if re.fullmatch(r"[0-9]{1,20}", value) else None


def _disk_capacity(size: int) -> str:
    """Apple 设备的标称容量使用十进制 GB。"""
    amount = f"{size / 1_000_000_000:.1f}".removesuffix(".0")
    return f"{amount} GB"


def resolve_ios_tool(name: str) -> str | None:
    """优先使用同平台内置工具，兼容用户 PATH 与 Finder 的精简环境。"""
    platform = "windows" if sys.platform == "win32" else "macos"
    executable = name + ".exe" if sys.platform == "win32" else name
    bundled = bundled_tool_path(f"runtime-tools/ios/{platform}", executable)
    candidates = [bundled, shutil.which(executable)]
    if sys.platform == "darwin":
        candidates.extend(
            str(Path(prefix, name)) for prefix in ("/opt/homebrew/bin", "/usr/local/bin")
        )
    return next((p for p in candidates if p and os.path.isfile(p) and os.access(p, os.X_OK)), None)


@dataclass(frozen=True)
class IOSUSBDevice:
    """原始标识仅在调用后端时使用；任务展示身份与名称不承担命令路由。"""

    udid: str = field(repr=False)
    trust: str = "unknown"
    name: str = field(default="", repr=False)
    model: str = ""
    version: str = ""
    cpu_arch: str = ""
    build_version: str = ""
    battery_level: str = ""
    battery_charging: str = ""
    storage_total_bytes: str = ""
    storage_free_bytes: str = ""

    def record(self) -> dict[str, str]:
        """生成本次 UI 投影，设备名称相同也拥有各自稳定的键。"""
        key = "ios:" + hashlib.sha256(normalize_udid(self.udid).encode("ascii")).hexdigest()[:24]
        # 自定义设备名称也可能包含标识；展示及任务标签统一只取安全字段。
        name, model, version = (
            value if not contains_udid(value) else ""
            for value in (self.name, self.model, self.version)
        )
        family = "iPad" if model.startswith("iPad") else "iPhone"
        system = "iPadOS" if family == "iPad" else "iOS"
        row = {
            "ip": key, "platform": "ios", "udid": self.udid, "trust": self.trust,
            "name": name or (family if model else "iPhone / iPad"),
            "Model": model, "Brand": "Apple",
            "system": f"{system} {version}" if version else "",
            "connection": "USB",
        }
        model_name = ios_model_name(model)
        if model_name and model_name != model:
            row["model_name"] = model_name
        for label, value in (
            ("CPU Architecture", self.cpu_arch), ("build_version", self.build_version),
        ):
            if re.fullmatch(r"[A-Za-z0-9._-]{1,32}", value) and not contains_udid(value):
                row[label] = value
        level = _unsigned(self.battery_level)
        if level is not None and level <= 100:
            row["Battery Level"] = f"{level}%"
        charging = {"true": "充电中", "false": "未充电"}.get(self.battery_charging.lower())
        if charging:
            row["Battery Status"] = charging
        total, free = _unsigned(self.storage_total_bytes), _unsigned(self.storage_free_bytes)
        if total:
            row["Storage Total"] = _disk_capacity(total)
        if free is not None and (not total or free <= total):
            row["Storage Available"] = _disk_capacity(free)
        return row


@dataclass(frozen=True)
class IOSDiscoverySnapshot:
    """枚举失败与成功空列表含义不同；前者不能证明上轮设备已经拔出。"""

    state: str
    devices: tuple[IOSUSBDevice, ...] = ()

    def records(self) -> dict[str, dict[str, str]]:
        """按稳定设备键提供投屏与概览的短期展示数据。"""
        rows = (device.record() for device in self.devices)
        return {row["ip"]: row for row in rows}


def _trust_state(result: CommandResult) -> str:
    if result.success:
        return "trusted"
    message = result.error.casefold()
    if "passcode" in message or "password protected" in message:
        return "locked"
    if any(reason in message for reason in ("not paired", "trust dialog", "pairing dialog")):
        return "untrusted"
    return "unknown"


def _enumerate_usb(
    enumerator: str, cancelled: Callable[[], bool], run,
) -> dict[str, str] | None:
    listed = run([enumerator, "-l"], timeout=3, native_only=True, cancelled=cancelled)
    if not listed.success or cancelled():
        return None
    ids: dict[str, str] = {}
    for value in listed.output.splitlines():
        raw = value.strip()
        if not raw:
            continue
        identity = normalize_udid(raw)
        if not identity:
            return None
        ids.setdefault(identity, raw)
    return ids


def list_usb_udids(
    cancelled: Callable[[], bool] = lambda: False, *,
    resolve: Callable[[str], str | None] = resolve_ios_tool, run=CommandRunner.run,
) -> frozenset[str] | None:
    """一次精确 USB 名单供采集源校验；无设备返回空集合，不可信名单返回 None。"""
    if cancelled():
        return None
    enumerator = resolve("idevice_id")
    ids = _enumerate_usb(enumerator, cancelled, run) if enumerator else None
    return frozenset(ids) if ids is not None else None


def discover_ios_devices(
    cancelled: Callable[[], bool] = lambda: False, *,
    resolve: Callable[[str], str | None] = resolve_ios_tool, run=CommandRunner.run,
    previous: IOSDiscoverySnapshot | None = None,
    on_basic: Callable[[IOSDiscoverySnapshot], None] | None = None,
) -> IOSDiscoverySnapshot:
    """限时执行 USB 发现和目标属性白名单查询；取消和损坏名单均不提交断连。"""
    if cancelled():
        return IOSDiscoverySnapshot("cancelled")
    enumerator = resolve("idevice_id")
    pairing = resolve("idevicepair")
    info = resolve("ideviceinfo")
    if not enumerator or not pairing or not info:
        return IOSDiscoverySnapshot("tools_missing")

    def query(command: list[str], timeout: float = 3):
        return run(command, timeout=timeout, native_only=True, cancelled=cancelled)

    ids = _enumerate_usb(enumerator, cancelled, run)
    if ids is None:
        return IOSDiscoverySnapshot("cancelled" if cancelled() else "unavailable")
    if not ids:
        return IOSDiscoverySnapshot("ready")

    cached = {normalize_udid(d.udid): d for d in previous.devices} if previous else {}

    def identify(udid: str) -> IOSUSBDevice | None:
        if cancelled():
            return None
        trust = _trust_state(query([pairing, "-u", udid, "validate"]))
        if trust != "trusted":
            return IOSUSBDevice(udid, trust)
        values: dict[str, str] = {}
        for name, key in _BASIC_PROPERTIES.items():
            if cancelled():
                return None
            result = query([info, "-s", "-u", udid, "-k", key])
            value = result.output.strip() if result.success else ""
            values[name] = value if value.isprintable() and len(value) <= 128 else ""
        if values["model"] and not values["model"].startswith(("iPhone", "iPad")):
            return None
        old = cached.get(normalize_udid(udid))
        if (old and old.trust == trust and old.model and old.version
                and (old.model, old.version) == (values["model"], values["version"])):
            # 新设备加入时保留其他行的原有布局，动态值在详情阶段整批替换。
            return replace(old, udid=udid, name=values["name"])
        return IOSUSBDevice(udid, trust, **values)

    def enrich(device: IOSUSBDevice) -> IOSUSBDevice:
        if device.trust != "trusted":
            return device
        udid = device.udid
        deadline = monotonic() + _HARDWARE_BUDGET
        values: dict[str, str] = {}
        for name, (domain, key) in _HARDWARE_PROPERTIES.items():
            # 只有机型与系统版本均匹配时才会传入缓存。动态属性失败必须清空。
            if name in {"cpu_arch", "build_version"} and getattr(device, name):
                continue
            values[name] = ""
            remaining = deadline - monotonic()
            if remaining <= 0 or cancelled():
                continue
            scope = ["-u", udid, "-q", domain] if domain else ["-s", "-u", udid]
            result = query([info, *scope, "-k", key], min(1.0, remaining))
            value = result.output.strip() if result.success else ""
            if value.isprintable() and len(value) <= 32 and not contains_udid(value):
                values[name] = value
        return replace(device, **values)

    # 整轮名单确认后再发布，避免把尚未完成的设备误判为拔线。退出前等待本轮查询池。
    with ThreadPoolExecutor(max_workers=min(len(ids), 3), thread_name_prefix="ios-usb") as pool:
        devices = tuple(d for d in pool.map(identify, ids.values()) if d is not None)
        if cancelled():
            return IOSDiscoverySnapshot("cancelled")
        basic = IOSDiscoverySnapshot("ready", devices)
        if on_basic and basic != previous and any(d.trust == "trusted" for d in devices):
            on_basic(basic)
        details = tuple(pool.map(enrich, devices))
    if cancelled():
        return IOSDiscoverySnapshot("cancelled")
    return IOSDiscoverySnapshot("ready", details)
