"""通过多种 Android 系统输出尽力识别设备当前前台应用。"""

import shlex
from collections.abc import Callable
from time import monotonic
from typing import Protocol

from core.adb_query import query_timeout
from core.exec import CommandResult, CommandRunner
from core.native_backend import native_backend


class CommandRunnerLike(Protocol):
    """前台包探测所需的最小命令执行接口。"""

    def run(
        self,
        command: list[str],
        /,
        timeout: float = 30,
    ) -> CommandResult: ...


def extract_package_name(output: str) -> str:
    """单份响应只有唯一且可信的焦点才提供包名。"""
    return native_backend().package_snapshot.focus(output)[1]


def detect_current_package(
    device_ip: str,
    runner: CommandRunnerLike = CommandRunner,
    *, timeout: float = 15, cancelled: Callable[[], bool] | None = None,
    deadline: float | None = None,
) -> dict:
    """兼容探测不越过调用方截止时间；默认执行器可在途取消，自定义执行器负责传递停止意图。"""
    timeout_deadline = monotonic() + max(0, timeout)
    deadline = timeout_deadline if deadline is None else min(deadline, timeout_deadline)
    commands = [
        ["adb", "-s", device_ip, "shell", "cmd", "activity", "stack", "list"],
        [
            "adb",
            "-s",
            device_ip,
            "shell",
            "sh",
            "-c",
            # adb shell 只按空格拼接 argv；整段管道必须先 quote 才作为 sh -c 的单个参数。
            shlex.quote("dumpsys window | grep -E 'mCurrentFocus|mFocusedApp'"),
        ],
        ["adb", "-s", device_ip, "shell", "dumpsys", "activity", "top"],
    ]
    # 多个可见窗口只允许由更强的证据消歧，不能再退到任意历史活动。
    conflict = 0
    for command in commands:
        remaining = deadline - monotonic()
        if remaining <= 0 or (cancelled is not None and cancelled()):
            break
        command_timeout = min(query_timeout(device_ip, 5), remaining)
        if runner is CommandRunner and cancelled is not None:
            result = CommandRunner.run(command, timeout=command_timeout, cancelled=cancelled)
        else:
            result = runner.run(command, timeout=command_timeout)
        if cancelled is not None and cancelled():
            break
        if not result.success:
            continue
        rank, package_name = native_backend().package_snapshot.focus(result.output)
        if cancelled is not None and cancelled():
            break
        conflict = max(conflict, -rank)
        if rank > conflict and package_name:
            return {"success": True, "device_ip": device_ip, "package_name": package_name}
    return {"success": False, "device_ip": device_ip, "error": "No focus info found"}
