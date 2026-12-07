"""在单台镜像的独立、可取消的辅助进程中持有开发者 USB 触屏通道。"""

from __future__ import annotations

import importlib.util
import json
import math
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

from core.exec import ProcessRunner
from services.devices.ios_identity import normalize_udid
from services.remote.ios_native.usbmux import TouchError
from utils.resource_path import resource_path
from utils.user_data import user_data_root

_START_TIMEOUT = 5.0
_INPUT_TIMEOUT = 2.0
_KEYBOARD_TIMEOUT = 3.5


def developer_worker_command() -> list[str] | None:
    """只采用明确配置、应用专用环境或当前源码解释器，避免从 PATH 启动同名程序。"""
    if sys.platform not in {"darwin", "win32"}:
        return None
    external = os.environ.get("ADBLAB_IOS_HID_PYTHON")
    if external:
        python = Path(external)
    else:
        venv = user_data_root() / "tools" / "ios-hid"
        python = venv / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
        if (not python.is_file() and not getattr(sys, "frozen", False)
                and importlib.util.find_spec("pymobiledevice3") is not None):
            python = Path(sys.executable)
    worker = Path(resource_path("services/remote/ios_native/hid_worker.py"))
    if not python.is_absolute() or not python.is_file() or not worker.is_file():
        return None
    return [str(python), "-I", "-u", str(worker)]


class HIDTouchSession:
    """后台串行握手和触摸；取消可从任意线程发起，关闭仅回收本窗口的子进程。"""

    def __init__(self, udid: str):
        self._udid = udid
        self._process: subprocess.Popen | None = None
        self._reader: threading.Thread | None = None
        self._events: queue.Queue[bytes] = queue.Queue()
        self._cancel = threading.Event()
        self._operation = threading.Lock()
        self._seq = 0

    def _read(self, stream) -> None:
        try:
            while data := stream.readline(129):
                if len(data) > 128 or not data.endswith(b"\n"):
                    break
                self._events.put(data.rstrip(b"\r\n"))
        except OSError:
            pass  # 关闭后的管道与正常 EOF 都令等待反馈的点按失效。
        finally:
            self._events.put(b"")

    def _exchange(self, message: list, timeout: float) -> bytes:
        process = self._process
        if self._cancel.is_set():
            raise TouchError("touch_cancelled")
        if process is None or process.poll() is not None or process.stdin is None:
            raise TouchError("hid_unavailable")
        try:
            process.stdin.write(json.dumps(message, allow_nan=False).encode("ascii") + b"\n")
            process.stdin.flush()
        except (OSError, ValueError):
            if self._cancel.is_set():
                raise TouchError("touch_cancelled") from None
            raise TouchError("hid_unavailable") from None
        deadline = time.monotonic() + timeout
        while not self._cancel.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TouchError("hid_unavailable")
            try:
                return self._events.get(timeout=min(remaining, .05))
            except queue.Empty:
                continue
        raise TouchError("touch_cancelled")

    def prepare(self) -> bool:
        """仅在子进程核验精确有线目标与真实触屏服务后返回成功。"""
        with self._operation:
            if self._cancel.is_set():
                raise TouchError("touch_cancelled")
            if self._process is not None:
                return self._process.poll() is None
            command = developer_worker_command()
            if command is None or not normalize_udid(self._udid):
                return False
            accepted = False
            try:
                self._process = ProcessRunner().spawn(
                    command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL, bufsize=0, native_tool=True,
                )
                self._events = queue.Queue()
                self._reader = threading.Thread(target=self._read, args=(self._process.stdout,),
                                                name="ios-hid-feedback")
                self._reader.start()
                accepted = self._exchange(["open", self._udid], _START_TIMEOUT) == b"ready"
                return accepted
            except TouchError as exc:
                if str(exc) == "touch_cancelled":
                    raise
                return False
            except OSError:
                return False
            finally:
                if not accepted:
                    self._close_process()

    def _submit(self, phase: str, *values: float | str) -> None:
        with self._operation:
            self._seq += 1
            result = self._exchange([phase, self._seq, *values], _INPUT_TIMEOUT)
            if result == b"geometry":
                raise TouchError("touch_geometry")
            if result == b"busy":
                raise TouchError("touch_busy")
            if result == b"button_unavailable":
                raise TouchError("touch_button_unavailable")
            if result == b"button_failed":
                raise TouchError("touch_failed")
            if result != f"done {self._seq}".encode("ascii"):
                raise TouchError("hid_unavailable")

    def _point_command(self, phase: str, x: float, y: float, frame_aspect: float) -> None:
        if (not all(isinstance(n, (int, float)) and not isinstance(n, bool) and math.isfinite(n)
                    for n in (x, y, frame_aspect))
                or not 0 <= x <= 1 or not 0 <= y <= 1 or frame_aspect <= 0):
            if phase in ("move", "up"):
                self.release_pointer()
            raise TouchError("touch_geometry")
        self._submit(phase, x, y, frame_aspect)

    def tap(self, x: float, y: float, frame_aspect: float) -> None:
        """一次提交短按与抬起；子进程的完成反馈只表示已向 HID 写入。"""
        self._point_command("tap", x, y, frame_aspect)

    def pointer(self, phase: str, x: float, y: float, frame_aspect: float) -> None:
        """提交当前单指的按下、移动或抬起；同一手势中的所有事件须由调用方按序提交。"""
        if phase not in ("down", "move", "up"):
            raise ValueError("不支持的触摸阶段")
        self._point_command(phase, x, y, frame_aspect)

    def press_button(self, name: str) -> None:
        """仅接受侧栏公开的三个实体键；按键发送结果不明时不重复按下。"""
        if name not in ("home", "volumeup", "volumedown"):
            raise ValueError("不支持的设备按键")
        self._submit("button", name)

    def press_key(self, key: str) -> None:
        """向当前设备的专属 HID 键盘提交单次编辑键和松开。"""
        if key not in ("backspace", "return", "tab", "escape", "left", "right",
                       "up", "down", "delete"):
            raise TouchError("keyboard_unavailable")
        with self._operation:
            if self._cancel.is_set():
                raise TouchError("touch_cancelled")
            if self._process is None or self._process.poll() is not None:
                raise TouchError("keyboard_unavailable")
            self._seq += 1
            try:
                result = self._exchange(["key", self._seq, key], _KEYBOARD_TIMEOUT)
            except TouchError as exc:
                if str(exc) == "touch_cancelled":
                    raise
                # 超时后旧输出可能晚到。终止这个不能同步的管道，绝不重放可能已提交的键。
                self._close_process()
                raise TouchError("keyboard_failed") from None
            if result == b"busy":
                raise TouchError("touch_busy")
            if result == b"keyboard_unavailable":
                raise TouchError("keyboard_unavailable")
            if result != f"done {self._seq}".encode("ascii"):
                raise TouchError("keyboard_failed")

    def release_pointer(self) -> None:
        """取消当前手势，只在最后已发送的物理坐标抬起，可重复调用。"""
        if self._process is not None:
            self._submit("release")

    def cancel(self) -> None:
        """立即停止输入，关闭命令写端使辅助进程在最后坐标抬起，已提交的手势不会重放。"""
        self._cancel.set()
        process = self._process
        if process is not None and process.stdin is not None:
            try:
                process.stdin.close()
            except OSError:
                pass  # 管道已失效时由关闭路径回收本进程。

    def _close_process(self) -> None:
        process = self._process
        if process is None:
            return
        if process.stdin is not None:
            try:
                process.stdin.close()
            except OSError:
                pass  # 工作进程提前退出后仍需回收其句柄。
        try:
            # 在途方向读取和 HID 写入各有限时，留足辅助进程尝试抬起再退出的时间。
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=1.5)
        if self._reader is not None:
            self._reader.join()
        if process.stdout is not None:
            process.stdout.close()
        self._reader = None
        self._process = None

    def close(self) -> None:
        """关闭命令管道并等待清理；失去响应时只终止本次创建的辅助进程。"""
        self.cancel()
        with self._operation:
            try:
                self._close_process()
            except (OSError, subprocess.TimeoutExpired):
                raise TouchError("cleanup_failed") from None
