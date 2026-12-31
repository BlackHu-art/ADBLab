"""应用 ADB 回执的分流与解码。独立 scrcpy 入口只使用传输层，不加载业务计算扩展。"""

from __future__ import annotations

from typing import TYPE_CHECKING

from core.adb_transport import ExecutionResult
from core.native_backend import native_backend

if TYPE_CHECKING:
    from _adblab_native import DeviceListing


def reply_protocol(cmd: list[str]) -> str:
    """仅对依赖回执作业务判断的 ADB 命令保留两路证据，普通工具维持原输出约定。"""
    args = cmd[3:] if cmd[1:2] == ["-s"] else cmd[1:]
    if not args:
        return ""
    if args[0] in {"install", "install-multiple", "uninstall"}:
        return "write"
    if args[0] in {"devices", "connect", "disconnect", "get-state"}:
        return "read"
    if args[0] == "shell" and len(args) > 1:
        if args[1].startswith("getprop ") and "; getprop " in args[1]:
            return "read"  # 批量属性按换行定位，首个空值不能被 strip 吞掉。
        if (
            args[1].startswith("pm path ")
            or args[1:3] in (["pm", "path"], ["am", "get-current-user"])
            or args[1:4] == ["pm", "list", "packages"]
        ):
            return "read"
        if (
            (args[1] == "pm" and len(args) > 2 and args[2] in {
                "clear", "grant", "revoke", "enable", "disable", "disable-user",
            })
            or args[1:3] == ["am", "force-stop"]
            or (args[1:4] == ["am", "start", "--user"] and "android.intent.action.MAIN" in args)
            or (args[1:3] == ["monkey", "-p"] and args[4:] == [
                "-c", "android.intent.category.LAUNCHER", "1",
            ])
        ):
            return "write"
    return ""


def checked_reply(
    stdout: bytes | str, stderr: bytes | str, *, write: bool = False, allow_cr: bool = False,
) -> tuple[str, str]:
    """结构化回执须保留字节边界。写入由业务端合并判断，查询不得拿诊断拼接目标。"""
    try:
        output = (stdout if isinstance(stdout, str) else stdout.decode()).replace("\r\n", "\n")
        error = (stderr if isinstance(stderr, str) else stderr.decode()).replace("\r\n", "\n")
    except UnicodeDecodeError as exc:
        raise ValueError("Invalid ADB response encoding") from exc
    if (not allow_cr and "\r" in output) or "\r" in error or "\0" in output or "\0" in error:
        raise ValueError("Invalid ADB response")
    if not write and error.strip():
        if native_backend().installed_apps.receipt("read", "", error) != "ok":
            raise ValueError(error.strip())
    return output, error


def device_listing(result: ExecutionResult) -> DeviceListing | None:
    """不可用和标题完整的空表含义不同，只有完整标准输出可提供设备身份。"""
    if result.kind != "completed" or result.returncode:
        return None
    try:
        output, _ = checked_reply(result.stdout, result.stderr)
    except ValueError:
        return None
    return native_backend().devices.parse(output)
