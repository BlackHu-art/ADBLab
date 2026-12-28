"""复用已启动的 USB WDA，或在 macOS 启动此设备已登记的 Xcode 测试产物。"""

from __future__ import annotations

import hashlib
import json
import plistlib
import signal
import subprocess
import sys
import tempfile
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO
from xml.parsers.expat import ExpatError

from core.exec import CommandRunner, ProcessRunner
from services.devices.ios_identity import normalize_udid
from services.devices.ios_usbmux import TouchError, wda_port_open, wda_request
from utils.atomic_text import atomic_write_text
from utils.user_data import user_data_root


def _device_key(raw_udid: str) -> str:
    udid = normalize_udid(raw_udid)
    if not udid:
        raise TouchError("touch_usb_unavailable")
    return hashlib.sha256(udid.encode("ascii")).hexdigest()


def prepared_plan_path(raw_udid: str) -> Path:
    """登记按物理设备隔离；用户数据目录和诊断均不使用原始设备标识命名。"""
    return user_data_root() / "config" / "ios-touch" / f"{_device_key(raw_udid)}.xctestrun-path"


def _validated_plan(path: Path) -> tuple[Path, Path]:
    try:
        if (not path.is_absolute() or path.suffix != ".xctestrun"
                or not path.is_file() or path.stat().st_size > 1024 * 1024):
            raise ValueError
        plan = plistlib.loads(path.read_bytes())
        version = plan["__xctestrun_metadata__"]["FormatVersion"]
        if version == 1:
            targets = [v for k, v in plan.items() if k != "__xctestrun_metadata__"]
        elif version == 2:
            targets = [
                target for config in plan["TestConfigurations"]
                for target in config["TestTargets"]
            ]
        else:
            raise ValueError
        # 限定唯一 WDA 测试目标，避免同一清单的其它测试随镜像启动。
        if len(targets) != 1:
            raise ValueError
        target = targets[0]
        port = target["EnvironmentVariables"]["USE_PORT"]
        test_port = target.get("TestingEnvironmentVariables", {}).get("USE_PORT", port)
        if (target["BlueprintName"] != "WebDriverAgentRunner"
                or target["IsUITestBundle"] is not True or port != "18100" or test_port != port):
            raise ValueError
        host = Path(target["TestHostPath"].replace("__TESTROOT__", str(path.parent)))
        bundle = Path(target["TestBundlePath"].replace("__TESTHOST__", str(host))
                      .replace("__TESTROOT__", str(path.parent)))
        if (not host.is_absolute() or host.suffix != ".app" or not host.is_dir()
                or bundle != host / "PlugIns" / "WebDriverAgentRunner.xctest"
                or not bundle.is_dir()):
            raise ValueError
        return path, host
    except (OSError, KeyError, TypeError, ValueError, AttributeError, IndexError,
            ExpatError, plistlib.InvalidFileException):
        raise TouchError("touch_runner_failed") from None


def register_prepared_plan(raw_udid: str, path: Path | str) -> None:
    """原子登记已准备的本机 WDA 产物；不修改清单、签名或手机。失败只返回固定错误类别。"""
    destination = prepared_plan_path(raw_udid)
    plan, _ = _validated_plan(Path(path).expanduser().absolute())
    try:
        atomic_write_text(str(destination), str(plan))
    except OSError:
        raise TouchError("touch_runner_failed") from None


class PreparedWDARunner:
    """单个预览的 WDA 运行资源；后台准备和关闭串行，界面线程仅设置取消标记。"""

    def __init__(self, raw_udid: str) -> None:
        self._raw_udid = raw_udid
        self._udid = normalize_udid(raw_udid)
        self._cancelled = threading.Event()
        self._operation = threading.Lock()
        self._lease: BinaryIO | None = None
        self._process: subprocess.Popen | None = None
        self._results: tempfile.TemporaryDirectory | None = None

    def cancel(self) -> None:
        """打断后台等待，保留服务供触控会话完成删除。"""
        self._cancelled.set()

    def _check(self) -> None:
        if self._cancelled.is_set():
            raise TouchError("touch_cancelled")

    def _acquire(self) -> None:
        if sys.platform != "darwin" or self._lease is not None:
            return
        import fcntl

        directory = user_data_root() / "runtime" / "ios-touch"
        directory.mkdir(parents=True, exist_ok=True)
        lease = (directory / f"{_device_key(self._udid)}.runner.lock").open("a+b")
        try:
            fcntl.flock(lease.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            lease.close()
            raise TouchError("touch_busy") from None
        except OSError:
            lease.close()
            raise
        self._lease = lease

    def _idle_port(self) -> bool:
        if not wda_port_open(self._udid, 18100, time.monotonic() + 1.5):
            return False
        status = wda_request(self._udid, "GET", "/status", None, time.monotonic() + 2, self._check)
        value = status.get("value")
        if (not isinstance(value, dict) or value.get("ready") is not True
                or not str(value.get("message", "")).startswith("WebDriverAgent")
                or "sessionId" not in status):
            raise TouchError("touch_unavailable")
        if status["sessionId"] is not None:
            raise TouchError("touch_busy")
        return True

    def _check_other_runner(self) -> None:
        if wda_port_open(self._udid, 8100, time.monotonic() + 1.5):
            raise TouchError("touch_busy")
        result = CommandRunner.run(
            ["/usr/bin/xcrun", "devicectl", "device", "info", "processes", "--device",
             self._raw_udid, "--json-output", "-"],
            timeout=5, native_only=True, native_tool=True, cancelled=self._cancelled.is_set,
        )
        self._check()
        if not result.success:
            raise TouchError("touch_runner_failed")
        try:
            processes = json.loads(result.output)["result"]["runningProcesses"]
        except (KeyError, ValueError, TypeError):
            raise TouchError("touch_runner_failed") from None
        if not isinstance(processes, list) or any(not isinstance(row, dict) for row in processes):
            raise TouchError("touch_runner_failed")
        if any("webdriveragent" in str(row).casefold() for row in processes):
            raise TouchError("touch_busy")

    def _check_profile(self, host: Path) -> None:
        """仅检查本次冷启动的描述文件有效期。无法确定时仍交由 Xcode 校验。"""
        profile = host / "embedded.mobileprovision"
        if not profile.is_file():
            return
        # 路径单独传参。描述文件只在系统工具间通过管道传递，应用只接收过期日期。
        result = CommandRunner.run(
            ["/bin/sh", "-c",
             '/usr/bin/security cms -D -i "$1" 2>/dev/null | '
             '/usr/bin/plutil -extract ExpirationDate raw -o - - 2>/dev/null',
             "adblab-wda-expiry", str(profile)],
            timeout=3, native_only=True, native_tool=True, cancelled=self._cancelled.is_set,
        )
        self._check()
        if not result.success:
            return
        try:
            expires = datetime.fromisoformat(result.output.strip())
        except ValueError:
            return
        if expires.tzinfo is not None and expires <= datetime.now(UTC):
            raise TouchError("touch_profile_expired")

    def ensure_ready(self) -> bool:
        """等待目标的空闲 WDA；返回是否启动了可能改变手机前台的测试助手。"""
        with self._operation:
            self._check()
            try:
                self._acquire()
                if self._idle_port():
                    return False
                if sys.platform != "darwin":
                    raise TouchError("touch_unavailable")
                registry = prepared_plan_path(self._udid)
                try:
                    plan, host = _validated_plan(Path(registry.read_text(encoding="utf-8")))
                except FileNotFoundError:
                    raise TouchError("touch_unavailable") from None
                if self._process is not None:
                    # 重试时先回收已经退出的子进程；活动进程不能启动第二份。
                    if self._process.poll() is None:
                        self._wait_ready()
                        return True
                    self._stop_owned()
                self._check_profile(host)
                self._check_other_runner()
                self._check()
                if self._idle_port():
                    return False
                self._check()
                self._results = tempfile.TemporaryDirectory(prefix="adblab-wda-")
                self._process = ProcessRunner().spawn(
                    ["/usr/bin/xcodebuild", "test-without-building", "-xctestrun", str(plan),
                     "-destination", f"id={self._raw_udid}", "-parallel-testing-enabled", "NO",
                     "-collect-test-diagnostics", "never", "-resultBundlePath",
                     str(Path(self._results.name) / "Run.xcresult"), "-quiet"],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, native_tool=True,
                )
                self._wait_ready()
                return True
            except (OSError, UnicodeError):
                self._release()
                raise TouchError("touch_runner_failed") from None
            except TouchError:
                self._release()
                raise

    def _wait_ready(self) -> None:
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline:
            self._check()
            if self._process is None or self._process.poll() is not None:
                raise TouchError("touch_runner_failed")
            try:
                if self._idle_port():
                    return
            except TouchError as exc:
                if str(exc) != "touch_unavailable":
                    raise
            self._cancelled.wait(0.25)
        raise TouchError("touch_runner_failed")

    def _stop_owned(self) -> None:
        process = self._process
        if process is not None and process.poll() is None:
            # 先由 xcodebuild 请求 XCTest 终止运行器；仅升级本预览持有的子进程。
            for stop, timeout in ((lambda: process.send_signal(signal.SIGINT), 2),
                                  (process.terminate, 0.5), (process.kill, 0.5)):
                try:
                    stop()
                    process.wait(timeout=timeout)
                    break
                except ProcessLookupError:
                    break
                except subprocess.TimeoutExpired:
                    continue
            if process.poll() is None:
                raise TouchError("touch_runner_failed")
        self._process = None
        if self._results is not None:
            self._results.cleanup()
            self._results = None

    def _release(self) -> None:
        self._stop_owned()
        if self._lease is not None:
            self._lease.close()
            self._lease = None

    def close(self) -> None:
        """触控会话清理后停止本预览创建的运行器，借用的外部服务始终由原属进程管理。"""
        self.cancel()
        with self._operation:
            try:
                self._release()
            except OSError:
                raise TouchError("touch_runner_failed") from None
