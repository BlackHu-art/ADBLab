"""为 iOS 预览选择有线输入通道，并管理专用 WDA 会话和点击。"""

from __future__ import annotations

import errno
import hashlib
import math
import os
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import TypeGuard
from uuid import UUID

from services.devices.ios_identity import normalize_udid
from services.remote.ios_native.usbmux import TouchError as TouchError
from services.remote.ios_native.usbmux import wda_request as _request
from services.remote.ios_native.wda_gesture import WDAGesture
from services.remote.ios_native.wda_runner import PreparedWDARunner
from utils.user_data import user_data_root

_DEVICE_BUTTONS = ("home", "volumeup", "volumedown")


def _uuid(value: object) -> str:
    if not isinstance(value, str):
        return ""
    try:
        return value if str(UUID(value)) == value.lower() else ""
    except ValueError:
        return ""


def _number(value: object) -> TypeGuard[int | float]:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and -1e10 < value < 1e10


def _point(rect: object, nx: float, ny: float, aspect: float) -> dict:
    if not isinstance(rect, dict) or rect.get("x") != 0 or rect.get("y") != 0:
        raise TouchError("touch_geometry")
    w, h = rect.get("width"), rect.get("height")
    if not _number(w) or not _number(h) or min(w, h) < 2:
        raise TouchError("touch_geometry")
    if not math.isclose(w / h, aspect, rel_tol=0.015):
        raise TouchError("touch_geometry")
    return {"x": min(int(nx * w), int(w) - 1), "y": min(int(ny * h), int(h) - 1)}


def _validate_tap(nx: float, ny: float, aspect: float) -> None:
    if (not all(_number(n) for n in (nx, ny, aspect))
            or not (0 <= nx <= 1 and 0 <= ny <= 1 and aspect > 0)):
        raise TouchError("touch_geometry")


@contextmanager
def _admit(udid: str) -> Iterator[None]:
    """跨预览进程互斥检查和创建；保留锁文件，锁随句柄关闭或进程退出释放。"""
    directory = user_data_root() / "runtime" / "ios-touch"
    digest = hashlib.sha256(udid.encode("ascii")).hexdigest()
    try:
        directory.mkdir(parents=True, exist_ok=True)
        with (directory / f"{digest}.lock").open("a+b") as lease:
            if sys.platform == "win32":
                import msvcrt

                if lease.seek(0, os.SEEK_END) == 0:
                    lease.write(b"1")
                    lease.flush()
                lease.seek(0)
                msvcrt.locking(lease.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lease.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield
    except OSError as exc:
        if exc.errno in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
            raise TouchError("touch_busy") from None
        raise TouchError("touch_unavailable") from None


class WDATouchSession:
    """按预览持有一个 WDA 会话。点击与清理在后台执行，界面可随时调用 cancel。"""

    def __init__(self, udid: str):
        self._udid = normalize_udid(udid)
        self._owned = ""
        self._fast: bool | None = None
        self._stroke: WDAGesture | None = None
        self._operation = threading.Lock()
        self._cancelled = threading.Event()
        self._runner = PreparedWDARunner(udid) if sys.platform == "darwin" else None

    def cancel(self) -> None:
        """停止接受点击，已进入 USB 传输的手势不会重发。"""
        self._cancelled.set()
        if self._runner is not None:
            self._runner.cancel()

    def _check(self) -> None:
        if self._cancelled.is_set():
            raise TouchError("touch_cancelled")

    def _active(self, deadline: float) -> str:
        status = _request(self._udid, "GET", "/status", None, deadline)
        value = status.get("value")
        if (not isinstance(value, dict) or value.get("ready") is not True
                or not str(value.get("message", "")).startswith("WebDriverAgent")
                or "sessionId" not in status):
            raise TouchError("touch_unavailable")
        active = status["sessionId"]
        if active is None:
            return ""
        if not _uuid(active):
            raise TouchError("touch_busy")
        return active

    def _configure_actions(self, deadline: float) -> str:
        if self._fast is None:
            # WDA 在新会话创建时重置动画等待。设置只发给本窗口刚取得的会话。
            try:
                _request(self._udid, "POST", f"/session/{self._owned}/appium/settings",
                         {"settings": {"animationCoolOffTimeout": 0}}, deadline, self._check)
            except TouchError as exc:
                if str(exc) != "touch_command_unsupported":
                    raise
                self._fast = False
            else:
                self._fast = True
        return self._owned

    def _session(self, deadline: float) -> str:
        if self._owned:
            active = self._active(deadline)
            if active == self._owned:
                return self._configure_actions(deadline)
            if active:
                raise TouchError("touch_busy")
            # Runner 重启后原会话已失效，本次显式点按须重新执行完整准入。
            self._owned = ""
        # WDA 的创建接口会替换当前会话。设备端专用端口只供 ADBLab，
        # 本机多个预览进程必须互斥地完成检查与创建。
        with _admit(self._udid):
            if self._active(deadline):
                raise TouchError("touch_busy")
            result = _request(self._udid, "POST", "/session", {
                "capabilities": {"alwaysMatch": {}, "firstMatch": [{}]},
            }, deadline, self._check)
            value = result.get("value")
            session = _uuid(value.get("sessionId")) if isinstance(value, dict) else ""
            if not session or result.get("sessionId", session) != session:
                raise TouchError("touch_failed")
            self._owned = session
            self._fast = None
            return self._configure_actions(deadline)

    def prepare(self) -> None:
        """首帧后在后台建立触控会话；仅在已登记的本机运行器缺席时尝试启动。"""
        with self._operation:
            self._check()
            if not self._udid:
                raise TouchError("touch_unavailable")
            if self._owned:
                # 临时断连后可能仍持有原会话，先核对身份，避免把自己的服务报为占用。
                try:
                    active = self._active(time.monotonic() + 5)
                except TouchError as exc:
                    if str(exc) != "touch_unavailable":
                        raise
                else:
                    if active == self._owned:
                        self._configure_actions(time.monotonic() + 5)
                        return
                    if active:
                        raise TouchError("touch_busy")
                    self._owned = ""
            if self._runner is not None:
                self._runner.ensure_ready()
                self._check()
            self._session(time.monotonic() + 5)

    def _start_stroke(self, x: float, y: float, aspect: float, timestamp: float) -> WDAGesture:
        deadline = time.monotonic() + 5
        session = self._session(deadline)
        self._check()
        rect = _request(self._udid, "GET", f"/session/{session}/window/rect", None, deadline)
        if rect.get("sessionId") != session:
            raise TouchError("touch_busy")
        bounds = rect.get("value")
        return WDAGesture(session, bounds, aspect, _point(bounds, x, y, aspect), timestamp)

    def _perform(self, stroke: WDAGesture, *, double: bool = False) -> None:
        self._check()
        path, payload, duration = stroke.command(bool(self._fast), double)
        try:
            _request(self._udid, "POST", f"/session/{stroke.session}{path}", payload,
                     time.monotonic() + 5 + duration, self._check)
        except TouchError as exc:
            if str(exc) == "touch_command_unsupported":
                # 下次明确手势才尝试传统接口，已提交的触摸不会重放。
                self._fast = False
                raise TouchError("touch_failed") from None
            raise

    def tap(self, norm_x: float, norm_y: float, frame_aspect: float) -> None:
        """将单次点按送到自己持有的设备会话；不与持续手势交错。"""
        self._check()
        if not self._udid:
            raise TouchError("touch_unavailable")
        _validate_tap(norm_x, norm_y, frame_aspect)
        if not self._operation.acquire(blocking=False):
            raise TouchError("touch_busy")
        try:
            if self._stroke is not None:
                raise TouchError("touch_busy")
            self._perform(self._start_stroke(norm_x, norm_y, frame_aspect, time.monotonic()))
        finally:
            self._operation.release()

    def release_pointer(self) -> None:
        """丢弃尚未提交的手势；不会向手机补发点按。"""
        with self._operation:
            self._stroke = None

    def press_button(self, name: str) -> None:
        """通过本预览拥有的会话发送一次实体按键，缺少路由时保留触屏。"""
        self._check()
        if name not in _DEVICE_BUTTONS:
            raise TouchError("touch_button_unavailable")
        if not self._udid:
            raise TouchError("touch_unavailable")
        with self._operation:
            self._check()
            if self._stroke is not None:
                raise TouchError("touch_busy")
            deadline = time.monotonic() + 5
            session = self._session(deadline)
            try:
                result = _request(self._udid, "POST", f"/session/{session}/wda/pressButton",
                                  {"name": name}, deadline, self._check)
            except TouchError as exc:
                if str(exc) == "touch_command_unsupported":
                    raise TouchError("touch_button_unavailable") from None
                raise
            if result.get("sessionId") != session:
                raise TouchError("touch_busy")

    def pointer(self, phase: str, x: float, y: float, aspect: float, timestamp: float) -> None:
        """按宿主事件时间记录单指轨迹，在抬起时提交给仍属于本窗口的 WDA 会话。"""
        with self._operation:
            self._check()
            if phase == "cancel":
                self._stroke = None
                return
            try:
                _validate_tap(x, y, aspect)
                if not _number(timestamp):
                    raise TouchError("touch_geometry")
                if phase == "down":
                    if self._stroke is not None:
                        raise TouchError("touch_busy")
                    self._stroke = self._start_stroke(x, y, aspect, timestamp)
                    return
                stroke = self._stroke
                if (stroke is None or phase not in {"move", "up", "double"}
                        or aspect != stroke.aspect or timestamp < stroke.start):
                    raise TouchError("touch_geometry")
                stroke.append(_point(stroke.rect, x, y, aspect), timestamp)
                if phase != "move":
                    self._stroke = None
                    deadline = time.monotonic() + 2
                    if self._active(deadline) != stroke.session:
                        raise TouchError("touch_busy")
                    # 手指长时间停留时，前台窗口可能旋转或移位。提交前重新验证旧坐标。
                    if time.monotonic() - stroke.checked_at > .25:
                        path = f"/session/{stroke.session}/window/rect"
                        current = _request(self._udid, "GET", path, None, deadline)
                        if current.get("sessionId") != stroke.session:
                            raise TouchError("touch_busy")
                        if current.get("value") != stroke.rect:
                            raise TouchError("touch_geometry")
                    self._perform(stroke, double=phase == "double")
            except TouchError:
                self._stroke = None
                raise

    def close(self) -> None:
        """先释放自己的设备会话，再停止本预览启动的 Xcode 测试进程。"""
        self.cancel()
        with self._operation:
            self._stroke = None
            try:
                if self._owned:
                    deadline = time.monotonic() + 1.5
                    if self._active(deadline) == self._owned:
                        _request(self._udid, "DELETE", f"/session/{self._owned}", None, deadline)
                    self._owned = ""
            finally:
                if self._runner is not None:
                    self._runner.close()


class TouchSession:
    """每个镜像单独探测 HID。通道失效只切换后续新手势，避免同一点按被执行两次。"""

    def __init__(self, udid: str):
        from services.remote.ios_native.hid import HIDTouchSession

        self._hid = HIDTouchSession(udid)
        self._wda = WDATouchSession(udid)
        self._backend: str | None = None
        self._lock = threading.Lock()
        self._cancelled = threading.Event()

    @property
    def backend_name(self) -> str:
        """仅供预览报告已选择的输入方式。"""
        return self._backend or ""

    def _check(self) -> None:
        if self._cancelled.is_set():
            raise TouchError("touch_cancelled")

    def _prepare_locked(self) -> None:
        self._check()
        if self._backend is None:
            self._backend = "USB HID" if self._hid.prepare() else "WDA"
            self._check()
        if self._backend == "WDA":
            self._wda.prepare()

    def prepare(self) -> None:
        """首帧后在后台探测实机触屏，无法使用时再为同一设备建立 WDA 会话。"""
        with self._lock:
            self._prepare_locked()

    def tap(self, norm_x: float, norm_y: float, frame_aspect: float) -> None:
        """发送单次明确点按，保留已有调用方的坐标和错误语义。"""
        self._dispatch("tap", norm_x, norm_y, frame_aspect, time.monotonic())

    def pointer(self, phase: str, nx: float, ny: float, aspect: float, timestamp: float) -> None:
        """按顺序处理同一次接触，HID 即时传输，WDA 回放完整轨迹。"""
        if phase not in {"down", "move", "up", "cancel", "double"}:
            raise TouchError("touch_geometry")
        self._dispatch(phase, nx, ny, aspect, timestamp)

    @contextmanager
    def _input_operation(self) -> Iterator[None]:
        """一次只准入一个输入；HID 连接失败只为下一次主动操作更换通道。"""
        self._check()
        if not self._lock.acquire(blocking=False):
            raise TouchError("touch_busy")
        try:
            self._check()
            yield
        except TouchError as exc:
            if self._backend == "USB HID" and str(exc) == "hid_unavailable":
                self._hid.close()
                self._backend = "WDA"
            raise
        finally:
            self._lock.release()

    def press_button(self, name: str) -> None:
        """将主页或音量键只发送给当前镜像的已准入设备，不回放结果不明的按键。"""
        with self._input_operation():
            if name not in _DEVICE_BUTTONS:
                raise TouchError("touch_button_unavailable")
            if self._backend is None:
                self._prepare_locked()
            backend = self._hid if self._backend == "USB HID" else self._wda
            backend.press_button(name)

    def _dispatch(self, phase: str, x: float, y: float, aspect: float, timestamp: float) -> None:
        with self._input_operation():
            if phase != "cancel":
                try:
                    _validate_tap(x, y, aspect)
                    if not _number(timestamp):
                        raise TouchError("touch_geometry")
                except TouchError:
                    if self._backend == "USB HID":
                        self._hid.release_pointer()
                    elif self._backend == "WDA":
                        self._wda.release_pointer()
                    raise
            if self._backend is None:
                if phase in ("move", "up", "double", "cancel"):
                    return
                self._prepare_locked()
            backend = self._hid if self._backend == "USB HID" else self._wda
            try:
                if phase == "cancel":
                    backend.release_pointer()
                elif phase == "tap":
                    backend.tap(x, y, aspect)
                elif self._backend == "WDA":
                    self._wda.pointer(phase, x, y, aspect, timestamp)
                else:
                    self._hid.pointer(phase, x, y, aspect)
            except TouchError as exc:
                if (backend is self._hid and phase != "tap"
                        and str(exc) in {"touch_busy", "touch_geometry"}):
                    self._hid.release_pointer()
                raise

    def cancel(self) -> None:
        """可由管道读线程立即关闭两个后端的输入准入。"""
        self._cancelled.set()
        self._hid.cancel()
        self._wda.cancel()

    def close(self) -> None:
        """等待在途发送结束并释放本预览拥有的 USB、测试会话与进程。"""
        self.cancel()
        with self._lock:
            try:
                self._hid.close()
            finally:
                self._wda.close()
