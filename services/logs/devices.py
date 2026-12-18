"""设备诊断采集。仅写入调用方拥有的临时目录，不清空设备缓冲或移除崩溃报告。"""

import hashlib
import os
import shlex
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from core.exec import CommandRunner, ProcessRunner
from services.devices.ios_discovery import resolve_ios_tool
from services.devices.ios_identity import is_ios_device_key, normalize_udid


class CollectionError(Exception):
    """可直接展示的采集失败原因，不携带设备标识、工具输出或本机路径。"""


@dataclass(frozen=True)
class LogTarget:
    """页面在主线程确认并冻结的单个目标，真实连接标识只用于命令参数。"""

    key: str = field(repr=False)
    udid: str | None = field(default=None, repr=False)
    model: str = ""
    version: str = ""

    @property
    def ios(self) -> bool:
        return self.udid is not None

    @property
    def tag(self) -> str:
        digest = hashlib.sha256(self.key.encode()).hexdigest()[:8]
        return f"{'iOS' if self.ios else 'Android'}_{digest}"


def logcat_command(device: str, option: str) -> list[str]:
    """应用管理和实时日志共用默认缓冲区与已引用的主机标签过滤值。"""
    if option not in {"-c", "-d"}:
        raise ValueError("Invalid one-shot logcat option")
    tags = shlex.quote(os.environ.get("ANDROID_LOG_TAGS", ""))
    return ["adb", "-s", device, "shell", f"ANDROID_LOG_TAGS={tags}", "logcat", option]


def report_command(device: str, kind: str, destination: str) -> list[str]:
    """仅允许拉取固定 ANR 目录或生成系统报告。"""
    if kind == "anr":
        return ["adb", "-s", device, "pull", "/data/anr", destination]
    if kind == "bugreport":
        return ["adb", "-s", device, "bugreport", destination]
    raise ValueError("未知报告类型")


def _run(
    args: list[str], output: Path | None, cancelled: Callable[[], bool], timeout: int,
) -> None:
    """后台受控等待，二进制和大文本直接流入文件，不经内存字符串或命令解释器。"""
    if cancelled():
        raise InterruptedError
    runner = ProcessRunner()
    stream = output.open("xb") if output else None
    try:
        process = runner.start("diagnostic", args, stdout=stream, native_tool=True)
        deadline = time.monotonic() + timeout
        try:
            while process.poll() is None:
                if cancelled():
                    raise InterruptedError
                if time.monotonic() >= deadline:
                    raise CollectionError("采集超时，请检查设备连接")
                time.sleep(0.08)
            if process.returncode != 0:
                raise CollectionError("采集失败，请检查连接、设备权限及工具版本")
        finally:
            runner.stop("diagnostic", timeout=2)
            if runner.active_keys and not runner.force_stop("diagnostic", 2):
                raise CollectionError("采集工具未确认退出，请检查后台进程")
    finally:
        if stream:
            stream.close()


def _ios_command(
    target: LogTarget, kind: str, folder: Path, since: int, cancelled: Callable[[], bool],
) -> list[str]:
    tools = {"history": "idevicesyslog", "crash": "idevicecrashreport",
             "screenshot": "idevicescreenshot"}
    if kind not in tools or not normalize_udid(target.udid):
        raise CollectionError("iOS 目标或操作无效")
    tool = resolve_ios_tool(tools[kind])
    if not tool:
        raise CollectionError(f"请安装或配置 {tools[kind]}")
    args = [tool, "-u", str(target.udid)]
    if kind == "screenshot":
        return [*args, str(folder / "screenshot.png")]
    help_result = CommandRunner.run(
        [tool, "--help"], timeout=5, native_tool=True, cancelled=cancelled,
    )
    if cancelled():
        raise InterruptedError
    help_text = help_result.output + help_result.error
    if kind == "crash":
        if "--keep" not in help_text:
            raise CollectionError("当前工具无法确认保留手机原件，已停止复制")
        return [*args, "--keep", str(folder)]
    if "archive" not in help_text or (since and "--start-time" not in help_text):
        raise CollectionError("当前 idevicesyslog 不支持所选归档功能，请更新工具")
    options = ["--start-time", str(since)] if since else []
    return [*args, *options, "archive", str(folder / "system.logarchive.tar")]


def collect(
    target: LogTarget, kind: str, folder: Path, since: int, cancelled: Callable[[], bool],
) -> list[Path]:
    """一次只向指定设备发起一个只读请求。归档原样保留，拒绝空产物和符号链接。"""
    if cancelled():
        raise InterruptedError
    if not target.key or (not target.ios and is_ios_device_key(target.key)):
        raise CollectionError("请重新选择在线设备")
    folder.mkdir()
    output = None
    if target.ios:
        args = _ios_command(target, kind, folder, since, cancelled)
    elif kind in ("anr", "bugreport"):
        args = report_command(target.key, kind, str(folder))
    elif kind == "history":
        args = logcat_command(target.key, "-d")
        output = folder / "logcat.txt"
    elif kind == "crash":
        args = ["adb", "-s", target.key, "logcat", "-b", "crash", "-d", "-v", "threadtime"]
        output = folder / "crash.txt"
    elif kind == "screenshot":
        args = ["adb", "-s", target.key, "exec-out", "screencap", "-p"]
        output = folder / "screenshot.png"
    else:
        raise CollectionError("未知采集类型")
    _run(args, output, cancelled, 300 if kind in ("history", "bugreport") else 60)
    if cancelled():
        raise InterruptedError
    paths = []
    for path in folder.rglob("*"):
        if path.is_symlink() or not path.resolve().is_relative_to(folder.resolve()):
            raise CollectionError("采集目录包含不安全的路径")
        if path.is_file() and path.stat().st_size:
            paths.append(path)
    if not paths:
        raise CollectionError("未获取到报告，请检查设备记录及访问权限")
    if kind == "screenshot":
        with (folder / "screenshot.png").open("rb") as image:
            if image.read(8) != b"\x89PNG\r\n\x1a\n":
                raise CollectionError("未获取到有效截图")
    return paths
