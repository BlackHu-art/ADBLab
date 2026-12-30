"""通过共享资源清单构建应用；dry-run 只输出命令，不执行工具或写入产物。"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if __package__ in {None, ""}:
    sys.path.insert(0, str(ROOT))


def build_command(
    *, name: str, platform: str | None = None, onefile: bool = False,
    windowed: bool = False, icon: str = "",
) -> list[str]:
    """生成当前解释器的构建参数；macOS 固定为可保留嵌套签名的 onedir app。"""
    from scripts.packaging_manifest import collection_options

    platform = sys.platform if platform is None else platform
    if platform == "darwin" and onefile:
        raise ValueError("macOS 构建必须使用 onedir .app，请改用 --onedir。")
    command = [
        sys.executable, "-m", "PyInstaller", "--name", name,
        "--specpath", str(ROOT / "build/app-spec"),
        "--onefile" if onefile else "--onedir",
    ]
    if windowed or platform == "darwin":
        command.append("--windowed")
    if platform == "darwin" and not icon:
        # Finder 和 Dock 从应用包读取图标，PyInstaller 会将项目原图转换为多尺寸 ICNS。
        icon = "resources/app-icon.png"
    if icon:
        command.extend(("--icon", icon if icon == "NONE" else str(ROOT / icon)))
    # 生成的 spec 位于子目录，源文件必须相对仓库解析，避免改变资源根目录。
    command.extend(collection_options(platform, root=ROOT))
    command.append(str(ROOT / "main.py"))
    return command


def main(argv: list[str] | None = None) -> int:
    """先准备平台工具与独立 helper；任一子进程失败均保留其退出码。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--name", default="ADBLab")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--onefile", action="store_true")
    modes.add_argument("--onedir", action="store_true")
    parser.add_argument("--windowed", action="store_true")
    parser.add_argument("--icon", default="")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    commands = [
        [sys.executable, str(ROOT / "scripts/prepare_runtime_tools.py")],
        [sys.executable, str(ROOT / "scripts/build_scrcpy_adb_bridge.py")],
    ]
    if sys.platform == "win32":
        commands.append([sys.executable, str(ROOT / "scripts/build_installer_update_handoff.py")])
    try:
        app_command = build_command(
            name=args.name, onefile=args.onefile, windowed=args.windowed, icon=args.icon,
        )
    except ValueError as error:
        parser.error(str(error))
    commands.append(app_command)
    if sys.platform == "darwin":
        # PyInstaller 的命令行不接收自定义 plist 字段。写入用途后只重签最外层，
        # 保留已逐个签好的 Qt 框架和工具，随后由原有制品检查验证整个签名树。
        bundle = ROOT / "dist" / f"{args.name}.app"
        commands.extend((
            ["/usr/bin/plutil", "-replace", "NSCameraUsageDescription", "-string",
             "ADBLab 使用系统采集接口预览你选中的 USB iPhone 或 iPad 屏幕。",
             str(bundle / "Contents" / "Info.plist")],
            ["/usr/bin/codesign", "--force", "--sign", "-", str(bundle)],
        ))
    if args.dry_run:
        print(json.dumps(commands, ensure_ascii=True))
        return 0
    from scripts.check_build_artifacts import CheckError, check_native_runtime

    try:
        check_native_runtime()
    except CheckError as error:
        print(f"FAIL {error}", file=sys.stderr)
        return 1
    for command in commands:
        result = subprocess.run(command, cwd=ROOT, check=False)
        if result.returncode:
            return result.returncode
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
