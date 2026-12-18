"""给当前 USB 设备登记已签名的 macOS WDA 测试清单，供镜像窗口按需启动。"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from services.devices.ios_discovery import list_usb_udids
from services.devices.ios_identity import normalize_udid
from services.remote.ios_native.wda_runner import TouchError, register_prepared_plan


def main() -> int:
    """只允许精确匹配已连接的 USB 设备，未指定目标时要求仅连接一台。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plan", type=Path, help="为目标设备准备的 WebDriverAgent .xctestrun 清单")
    parser.add_argument("--device", help="同时连接多台设备时指定目标 USB 设备标识")
    args = parser.parse_args()
    if sys.platform != "darwin":
        parser.exit(1, "自动启动已登记的 Xcode 测试清单需要 macOS。\n")
    devices = list_usb_udids()
    if not devices:
        parser.exit(1, "未找到有线设备。请解锁并信任本机，检查 USB 连接与设备识别工具。\n")
    if args.device is None and len(devices) != 1:
        parser.exit(1, "已连接多台设备，请使用 --device 选择目标。\n")
    target = next(iter(devices)) if args.device is None else normalize_udid(args.device)
    if target not in devices:
        parser.exit(1, "指定的设备未通过 USB 连接。\n")
    try:
        register_prepared_plan(target, args.plan)
    except TouchError:
        parser.exit(1, "登记失败。请检查清单、配套的 WDA 测试产物和端口 18100 设置。\n")
    print("已登记。打开该设备的镜像窗口即可连接触控。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
