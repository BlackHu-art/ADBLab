"""定位本地 APK 分析工具；运行时不联网，不修改系统环境。"""

from __future__ import annotations

import os
import re
import shutil
import sys
from pathlib import Path

from utils.resource_path import resource_path
from utils.runtime_tools import bundled_tool_path
from utils.tool_manifest import get_aapt2_bundle


def _mac_sdk_aapt2() -> str | None:
    """Finder 启动时通常不继承终端 PATH，只在已安装的稳定版 SDK 中查找。"""
    roots = (
        os.environ.get("ANDROID_HOME"),
        os.environ.get("ANDROID_SDK_ROOT"),
        Path.home() / "Library" / "Android" / "sdk",
    )
    for root in roots:
        if not root or not Path(root).is_absolute():
            continue
        try:
            versions = {
                tuple(map(int, entry.name.split("."))): entry
                for entry in (Path(root) / "build-tools").iterdir()
                if re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", entry.name)
            }
        except OSError:
            # 未安装 Build Tools 或当前进程无权读取，继续检查下一处 SDK。
            continue
        for version in sorted(versions, reverse=True):
            tool = versions[version] / "aapt2"
            try:
                if tool.is_file() and os.access(tool, os.X_OK):
                    return str(tool)
            except OSError:
                # 可以枚举版本目录并不代表有权限读取每个版本。
                continue
    return None


def resolve_apk_tool() -> str | None:
    """优先返回当前平台的完整内置 AAPT2，缺失时兼容 PATH 中的 aapt/aapt2。

    资源路径和 onefile 稳定缓存复用统一入口；只选择可用文件，不执行探测命令。
    不缓存缺失结果，源码准备工具后下一次解析即可重试。
    """
    bundle = get_aapt2_bundle()
    if bundle is not None:
        source = Path(resource_path(bundle.directory))
        # 旧运行时缓存不能掩盖本次安装包缺失的入口或许可证。
        if all((source / name).is_file() for name in bundle.required_files):
            executable = Path(bundled_tool_path(
                bundle.directory, bundle.executable, verify_tree=True,
            ))
            complete = all((executable.parent / name).is_file() for name in bundle.required_files)
            if complete and (os.name == "nt" or os.access(executable, os.X_OK)):
                return str(executable)
    tool = shutil.which("aapt") or shutil.which("aapt2")
    if tool is None and sys.platform == "darwin":
        return _mac_sdk_aapt2()
    return tool
