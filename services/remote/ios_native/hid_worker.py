"""在可选的独立 Python 环境中建立单台已配对 iOS 设备的 USB HID 触控通道。"""

from __future__ import annotations

import asyncio
import json
import math
import re
import sys
from importlib import import_module
from importlib.metadata import version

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


async def _serve_inputs(
    info, hid, hid_api, display_id: int, surface: int, send_button=None,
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


async def _serve(raw: str) -> None:
    # 外部环境自行安装此可选库。冻结主程序不加载也不收集该库及其虚拟网络栈。
    lockdown_api = import_module("pymobiledevice3.lockdown")
    tunnel_api = import_module("pymobiledevice3.remote.userspace_tunnel")
    proxy = import_module("pymobiledevice3.remote.tunnel_service").CoreDeviceTunnelProxy
    hid_api = import_module("pymobiledevice3.remote.core_device.hid_service")
    device_info = import_module("pymobiledevice3.remote.core_device.device_info").DeviceInfoService
    key = _identifier(raw)

    async def provider():
        mux = "127.0.0.1:27015" if sys.platform == "win32" else "/var/run/usbmuxd"
        lockdown = await lockdown_api.create_using_usbmux(
            serial=raw, autopair=False, connection_type="USB", usbmux_address=mux,
        )
        try:
            if _identifier(lockdown.udid) != key:
                raise ValueError("device")
            return tunnel_api.TunnelProvider(await proxy.create(lockdown), lockdown)
        except BaseException:
            await lockdown.close()
            raise

    # 只复用设备上已提供的服务；不准备镜像、不启用开发者模式、不尝试无线隧道。
    async with tunnel_api.UserspaceRsdTunnel(provider_factory=provider) as rsd:
        if _identifier(rsd.udid) != key:
            raise ValueError("device")

        async def send_button(name: str) -> str:
            # 触屏与按键分别枚举。未开放 Indigo 的设备仍可使用已验证的触屏服务。
            errors = import_module("pymobiledevice3.exceptions")
            return await _send_button(hid_api.IndigoHIDService(rsd), hid_api, name,
                                      (OSError, EOFError, errors.PyMobileDevice3Exception))

        async with device_info(rsd) as info, hid_api.UniversalHIDServiceService(rsd) as hid:
            panel = _panel(await info.get_display_info())
            _geometry(panel)
            surface = _surface(await hid.list_connected_services(), panel)
            print("ready", flush=True)
            await _serve_inputs(info, hid, hid_api, panel["displayId"], surface, send_button)


def main() -> int:
    """父进程按行接收就绪和完成；进程异常退出即失去准入，不向 UI 转发设备诊断。"""
    request = _command()
    if (len(request) != 2 or request[0] != "open" or not _identifier(request[1])
            or version("pymobiledevice3") != "11.68.0"):
        return 1
    asyncio.run(_serve(request[1]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
