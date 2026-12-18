"""在可选的独立 Python 环境中建立单台已配对 iOS 设备的 USB HID 触控通道。"""

from __future__ import annotations

import asyncio
import json
import math
import re
import secrets
import sys
from contextlib import asynccontextmanager
from importlib import import_module
from importlib.metadata import version
from pathlib import PurePosixPath

_ROTATED = {"rot90", "rot270"}
_ORIENTATION_RECHECK = .25
_BUTTON_USAGES = {"home": 0x40, "volumeup": 0xE9, "volumedown": 0xEA}


def _identifier(value: object) -> str:
    pattern = r"(?:[a-fA-F0-9]{40}|[a-fA-F0-9]{8}-?[a-fA-F0-9]{16})"
    if isinstance(value, str) and re.fullmatch(pattern, value):
        return value.replace("-", "").lower()
    return ""


def _panel(info: dict) -> dict:
    """只接收唯一内置屏；外接屏和具有多个内置屏的设备不可套用单屏坐标。"""
    panels = [p for p in info.get("displays", []) if p.get("external") is False]
    if (len(panels) != 1 or not isinstance(panels[0].get("displayId"), int)
            or isinstance(panels[0]["displayId"], bool)
            or panels[0]["displayId"] <= 0):
        raise ValueError("display")
    return panels[0]


def _surface(reply: dict, panel: dict) -> int:
    """从实际枚举结果挑选主屏触控，不采用库在枚举失败时的默认数字。"""
    rows = [s for s in reply.get("connectedServices", []) if isinstance(s, dict)
            and s.get("DeviceTypeHint") == "Digitizer"
            and (s.get("PrimaryUsagePage"), s.get("PrimaryUsage")) == (13, 4)]
    if len(rows) != 1 or rows[0].get("_ServiceID") != 257:
        raise ValueError("surface")
    if (rows[0].get("displayUUID") and panel.get("uniqueId")
            and rows[0]["displayUUID"] != panel["uniqueId"]):
        raise ValueError("surface")
    return 257


def _geometry(panel: dict) -> tuple[str, float]:
    """原生尺寸和当前旋转都能解读时才允许建立或继续 HID 会话。"""
    rotation = panel.get("currentOrientation")
    size = panel.get("nativeSize")
    if (not isinstance(size, (list, tuple)) or len(size) != 2
            or any(not isinstance(n, (int, float)) or isinstance(n, bool)
                   or not math.isfinite(n) or n <= 0 for n in size)
            or rotation not in {"rot0", "rot90", "rot180", "rot270"}):
        raise ValueError("geometry")
    w, h = size
    return rotation, h / w if rotation in _ROTATED else w / h


def _point(geometry: tuple[str, float], x: float, y: float, aspect: float) -> tuple[int, int]:
    """按设备报告的面板旋转将预览坐标还原到原生轴；画面尚未同步时拒绝触摸。"""
    rotation, expected = geometry
    if (not all(math.isfinite(n) for n in (x, y, aspect))
            or not 0 <= x <= 1 or not 0 <= y <= 1
            or not math.isclose(expected, aspect, rel_tol=.015)):
        raise ValueError("geometry")
    if rotation == "rot90":
        x, y = y, 1 - x
    elif rotation == "rot270":
        x, y = 1 - y, x
    elif rotation == "rot180":
        x, y = 1 - x, 1 - y
    return round(65535 * x), round(65535 * y)


def _command() -> list:
    line = sys.stdin.buffer.readline(513)
    if not line:
        return []
    if len(line) > 512 or not line.endswith(b"\n"):
        raise ValueError("protocol")
    command = json.loads(line)
    if not isinstance(command, list):
        raise ValueError("protocol")
    return command


async def _send_button(service, hid_api, name: str, transport_errors) -> str:
    """在同设备的独立按键服务上按下和抬起；写入失败后只尽力松键，不重发按下。"""
    usage = _BUTTON_USAGES[name]
    attempted = False
    result = "done"
    try:
        async with asyncio.timeout(.5):
            await service.connect()
        attempted = True
        try:
            async with asyncio.timeout(.3):
                await service.send_button(0x0C, usage, hid_api.HID_BUTTON_STATE_DOWN)
            await asyncio.sleep(.05)
        finally:
            async with asyncio.timeout(.3):
                await service.send_button(0x0C, usage, hid_api.HID_BUTTON_STATE_UP)
                # 服务异步处理报告，发送后立刻关闭可能丢失最后的松键。
                await asyncio.sleep(.1)
    except transport_errors:
        result = "button_failed" if attempted else "button_unavailable"
    finally:
        try:
            async with asyncio.timeout(.15):
                await service.close()
        except transport_errors:
            result = "button_failed" if attempted else "button_unavailable"
    return result


_KEYBOARD_USAGES = {
    "return": 0x28, "escape": 0x29, "backspace": 0x2A, "tab": 0x2B, "delete": 0x4C,
    "right": 0x4F, "left": 0x50, "down": 0x51, "up": 0x52,
}


class _HIDKeyboard:
    """首键时才在独立连接注册预览专属键盘。注册失败不影响触屏，也不借用其他键盘。"""

    def __init__(self, hid_api, rsd, io_errors: tuple[type[Exception], ...]):
        self.api = hid_api
        self.rsd = rsd
        self.io_errors = io_errors
        self.channel = None
        self.identifier: int | None = None
        self.disabled = False

    async def _attach(self) -> None:
        self.channel = self.api.UniversalHIDServiceService(self.rsd)
        await self.channel.connect()
        requested = (1 << 32) | secrets.randbits(32)
        registered = await self.channel.create_keyboard_service(
            service_id=requested, product="ADBLab Keyboard", manufacturer="ADBLab",
        )
        # 本版本 SDK 在无 serviceID 的回复中也返回请求值；在实际清单中确认归属后才发键。
        rows = (await self.channel.list_connected_services()).get("connectedServices", [])
        # 旧版 DDI 不回显注册时的 Product 名称。用本次随机指定的 ID 和标准键盘用途配对。
        owned = [row for row in rows
                 if isinstance(row, dict) and row.get("_ServiceID") == requested]
        if (registered != requested or len(owned) != 1
                or (owned[0].get("PrimaryUsagePage"), owned[0].get("PrimaryUsage")) != (1, 6)):
            raise ValueError("keyboard_unavailable")
        self.identifier = registered

    async def press_key(self, name: str) -> str:
        if self.disabled or name not in _KEYBOARD_USAGES:
            return "keyboard_unavailable"
        attempted = False
        try:
            if self.identifier is None:
                async with asyncio.timeout(1.15):
                    await self._attach()
            channel = self.channel
            if channel is None or self.identifier is None:
                raise ValueError("keyboard_unavailable")
            async with asyncio.timeout(.5):
                attempted = True
                await channel.send_keyboard(self.identifier, (_KEYBOARD_USAGES[name],))
                await asyncio.sleep(.025)
                await channel.send_keyboard(self.identifier, ())
            return "done"
        except self.io_errors:
            self.disabled = True
            await self.close()
            return "keyboard_failed" if attempted else "keyboard_unavailable"

    async def close(self) -> None:
        """松开本会话可能按住的所有键，再断开专属连接使设备分离虚拟键盘。"""
        channel, self.channel = self.channel, None
        registered, self.identifier = self.identifier, None
        if channel is None:
            return
        try:
            if registered is not None:
                async with asyncio.timeout(.16):
                    await channel.send_keyboard(registered, ())
        except self.io_errors:
            pass  # 即使松开未获确认，仍然必须关闭此键盘连接。
        finally:
            try:
                async with asyncio.timeout(.20):
                    await channel.close()
            except self.io_errors:
                pass  # 设备已离线时保留原始输入结果，辅助进程退出时回收本地资源。


async def _serve_inputs(
    info, hid, hid_api, display_id: int, surface: int, send_button=None, keyboard=None,
) -> None:
    """在同一物理触点上串行处理手势；丢失准入、管道关闭或协议失败时释放最后坐标。"""
    geometry = None
    last_probe = 0.
    pressed_at = 0.
    held: tuple[int, int] | None = None
    clock = asyncio.get_running_loop().time

    async def lift() -> None:
        nonlocal held
        if held is not None:
            point, held = held, None
            async with asyncio.timeout(.5):
                await hid.send_touchscreen(hid_api.TOUCHSCREEN_STATE_RELEASE, *point, surface)

    try:
        while command := await asyncio.to_thread(_command):
            if len(command) == 2 and command[0] == "release":
                await lift()
                print(f"done {command[1]}", flush=True)
                continue
            if len(command) == 3 and command[0] == "key":
                _, seq, name = command
                if held is not None:
                    print("busy", flush=True)
                    continue
                result = await keyboard.press_key(name) if keyboard else "keyboard_unavailable"
                print(f"done {seq}" if result == "done" else result, flush=True)
                continue
            if len(command) == 3 and command[0] == "button":
                _, seq, name = command
                if name not in _BUTTON_USAGES or send_button is None:
                    raise ValueError("protocol")
                if held is not None:
                    print("busy", flush=True)
                    continue
                result = await send_button(name)
                if result != "done":
                    # 区分按键服务不可用与已断开整台设备，后者不能继续接收下一次触摸。
                    async with asyncio.timeout(.45):
                        current = _panel(await info.get_display_info())
                    if current["displayId"] != display_id:
                        raise ValueError("display")
                print(f"done {seq}" if result == "done" else result, flush=True)
                continue
            if len(command) != 5 or command[0] not in ("tap", "down", "move", "up"):
                raise ValueError("protocol")
            phase, seq, x, y, aspect = command
            starts = phase in ("tap", "down")
            if starts and held is not None:
                print("busy", flush=True)
                continue
            if not starts and held is None:
                print("geometry", flush=True)
                continue
            # 连续移动复用按下时的几何，避免逐帧设备查询拖慢滚动。同宽高比的翻转也需复查。
            if starts or clock() - last_probe >= _ORIENTATION_RECHECK:
                async with asyncio.timeout(.85):
                    current = _panel(await info.get_display_info())
                if current["displayId"] != display_id:
                    raise ValueError("display")
                observed = _geometry(current)
                if not starts and observed != geometry:
                    await lift()
                    print("geometry", flush=True)
                    continue
                geometry, last_probe = observed, clock()
            if geometry is None:
                raise ValueError("geometry")
            try:
                point = _point(geometry, x, y, aspect)
            except ValueError:
                await lift()
                print("geometry", flush=True)
                continue
            if point != held:
                # 写入结果不确定时仍须尽力抬起；最后一次移动可以和鼠标松开位于同一事件。
                held = point
                async with asyncio.timeout(.5):
                    await hid.send_touchscreen(hid_api.TOUCHSCREEN_STATE_CONTACT, *point, surface)
            if starts:
                pressed_at = clock()
            if phase in ("tap", "up"):
                # 快速点击的松开可能在首次方向查询期间已到达主机。给设备留出可区分的两帧。
                remaining = .035 - (clock() - pressed_at)
                if remaining > 0:
                    await asyncio.sleep(remaining)
                await lift()
            print(f"done {seq}", flush=True)
    finally:
        await lift()


@asynccontextmanager
async def _developer_device(raw: str, *, legacy_direct: bool = False):
    """校验同一台有线设备；旧版 Instruments 可直连，其余使用进程私有的 USB 隧道。"""
    lockdown_api = import_module("pymobiledevice3.lockdown")
    mux = "127.0.0.1:27015" if sys.platform == "win32" else "/var/run/usbmuxd"
    key = _identifier(raw)
    lockdown = await lockdown_api.create_using_usbmux(
        serial=raw, autopair=False, connection_type="USB", usbmux_address=mux,
    )
    handed_off = False
    try:
        if not key or _identifier(lockdown.udid) != key:
            raise ValueError("device")
        if legacy_direct and int(lockdown.product_version.split(".")[0]) < 17:
            yield lockdown
            return
        tunnel_api = import_module("pymobiledevice3.remote.userspace_tunnel")
        proxy = import_module("pymobiledevice3.remote.tunnel_service").CoreDeviceTunnelProxy

        async def provider():
            nonlocal handed_off
            owner = tunnel_api.TunnelProvider(await proxy.create(lockdown), lockdown)
            handed_off = True
            return owner

        # 使用中的连接由隧道持有；不准备开发镜像、不配对、不请求无线连接。
        async with tunnel_api.UserspaceRsdTunnel(provider_factory=provider) as rsd:
            if _identifier(rsd.udid) != key:
                raise ValueError("device")
            yield rsd
    finally:
        if not handed_off:
            await lockdown.close()


def _frontmost_record(rows: list[dict]) -> dict | None:
    """只接受唯一前台 App 主进程；系统桌面、后台进程或扩展不能代替用户打开的应用。"""
    apps = []
    for row in rows:
        if row.get("foregroundRunning") is not True or row.get("isApplication") is not True:
            continue
        path = PurePosixPath(row.get("realAppName") or "")
        bundle = row.get("bundleIdentifier")
        if (not path.parent.name.endswith(".app") or not path.name or not bundle
                or bundle == "com.apple.springboard"):
            continue
        apps.append({"bundle": bundle, "executable": path.name, "name": row.get("name")})
    return apps[0] if len(apps) == 1 else None


async def _frontmost(raw: str) -> dict | None:
    provider = import_module("pymobiledevice3.services.dvt.instruments.dvt_provider").DvtProvider
    device_info = import_module("pymobiledevice3.services.dvt.instruments.device_info").DeviceInfo
    async with _developer_device(raw, legacy_direct=True) as device:
        async with provider(device) as dvt, device_info(dvt) as info:
            return _frontmost_record(await info.proclist())


async def _serve(raw: str) -> None:
    # 外部环境自行安装此可选库。冻结主程序不加载也不收集该库及其虚拟网络栈。
    hid_api = import_module("pymobiledevice3.remote.core_device.hid_service")
    device_info = import_module("pymobiledevice3.remote.core_device.device_info").DeviceInfoService
    async with _developer_device(raw) as rsd:
        errors = import_module("pymobiledevice3.exceptions")
        io_errors = (OSError, EOFError, ValueError, errors.PyMobileDevice3Exception)

        async def send_button(name: str) -> str:
            # 触屏与按键分别枚举。未开放 Indigo 的设备仍可使用已验证的触屏服务。
            return await _send_button(hid_api.IndigoHIDService(rsd), hid_api, name,
                                      (OSError, EOFError, errors.PyMobileDevice3Exception))

        async with device_info(rsd) as info, hid_api.UniversalHIDServiceService(rsd) as hid:
            panel = _panel(await info.get_display_info())
            _geometry(panel)
            surface = _surface(await hid.list_connected_services(), panel)
            print("ready", flush=True)
            keyboard = _HIDKeyboard(hid_api, rsd, io_errors)
            try:
                await _serve_inputs(info, hid, hid_api, panel["displayId"], surface,
                                    send_button, keyboard)
            finally:
                await keyboard.close()


def main() -> int:
    """父进程按行接收就绪和完成；进程异常退出即失去准入，不向 UI 转发设备诊断。"""
    request = _command()
    if (len(request) != 2 or request[0] not in ("open", "frontmost") or not _identifier(request[1])
            or version("pymobiledevice3") != "11.68.0"):
        return 1
    if request[0] == "frontmost":
        print(json.dumps(asyncio.run(_frontmost(request[1]))))
    else:
        asyncio.run(_serve(request[1]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
