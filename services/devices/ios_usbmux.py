"""经系统 usbmuxd 将 WDA 请求送至精确匹配的有线设备。"""

from __future__ import annotations

import http.client
import json
import plistlib
import socket
import struct
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from xml.parsers.expat import ExpatError

from services.devices.ios_identity import normalize_udid

_WDA_PORT = 18100
_HEADER = struct.Struct("<IIII")
_MAX_PACKET = 1024 * 1024
_MAX_HTTP_BODY = 64 * 1024
_MUX_CONNECTION_REFUSED = 3


class TouchError(Exception):
    """只向调用方报告固定错误类别，不传递原生诊断或设备标识。"""


def _remaining(deadline: float) -> float:
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TimeoutError
    return seconds


def _read_exact(stream: socket.socket, size: int, deadline: float) -> bytes:
    result = bytearray()
    while len(result) < size:
        stream.settimeout(_remaining(deadline))
        part = stream.recv(size - len(result))
        if not part:
            raise EOFError
        result.extend(part)
    return bytes(result)


def _exchange(stream: socket.socket, tag: int, message: dict, deadline: float) -> dict:
    payload = plistlib.dumps({
        "ClientVersionString": "ADBLab", "ProgName": "ADBLab", "kLibUSBMuxVersion": 3,
        **message,
    })
    stream.settimeout(_remaining(deadline))
    stream.sendall(_HEADER.pack(_HEADER.size + len(payload), 1, 8, tag) + payload)
    size, version, kind, reply_tag = _HEADER.unpack(_read_exact(stream, _HEADER.size, deadline))
    if (version, kind, reply_tag) != (1, 8, tag) or not _HEADER.size < size <= _MAX_PACKET:
        raise TouchError("touch_usb_unavailable")
    result = plistlib.loads(_read_exact(stream, size - _HEADER.size, deadline))
    if not isinstance(result, dict):
        raise TouchError("touch_usb_unavailable")
    return result


def _bind_device(stream: socket.socket, udid: str, port: int, deadline: float) -> None:
    # 在同一个系统服务连接上枚举并绑定，重连时必须重新解析设备句柄。
    items = _exchange(stream, 1, {"MessageType": "ListDevices"}, deadline).get("DeviceList")
    if not isinstance(items, list):
        raise TouchError("touch_usb_unavailable")
    handles = []
    for item in items:
        props = item.get("Properties") if isinstance(item, dict) else None
        if not isinstance(props, dict) or props.get("ConnectionType") != "USB":
            continue
        if normalize_udid(props.get("SerialNumber")) == udid:
            handles.append(props.get("DeviceID"))
    if len(handles) != 1 or type(handles[0]) is not int or not 0 < handles[0] <= 0xFFFFFFFF:
        raise TouchError("touch_usb_unavailable")
    reply = _exchange(stream, 2, {
        "MessageType": "Connect", "DeviceID": handles[0], "PortNumber": socket.htons(port),
    }, deadline)
    number = reply.get("Number")
    if reply.get("MessageType") != "Result" or type(number) is not int:
        raise TouchError("touch_usb_unavailable")
    if number == _MUX_CONNECTION_REFUSED:
        raise TouchError("touch_unavailable")
    if number != 0:
        raise TouchError("touch_usb_unavailable")


def _shutdown(stream: socket.socket) -> None:
    try:
        stream.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass  # WDA 或系统 USB 服务可能已提前关闭连接。


@contextmanager
def _device_socket(udid: str, port: int, deadline: float) -> Iterator[socket.socket]:
    if not udid or normalize_udid(udid) != udid:
        raise TouchError("touch_usb_unavailable")
    if sys.platform == "win32":
        family, address = socket.AF_INET, ("127.0.0.1", 27015)
    else:
        family, address = socket.AF_UNIX, "/var/run/usbmuxd"
    with socket.socket(family, socket.SOCK_STREAM) as stream:
        stream.settimeout(_remaining(deadline))
        stream.connect(address)
        _bind_device(stream, udid, port, deadline)
        yield stream


def wda_port_open(udid: str, port: int, deadline: float) -> bool:
    """只探测目标设备两个已知 WDA 端口；仅明确拒连表示无监听。"""
    if port not in (8100, _WDA_PORT):
        raise ValueError("不支持的 WDA 端口")
    try:
        with _device_socket(udid, port, deadline):
            return True
    except TouchError as exc:
        if str(exc) == "touch_unavailable":
            return False
        raise
    except (OSError, EOFError, ValueError, ExpatError, plistlib.InvalidFileException):
        raise TouchError("touch_usb_unavailable") from None


def wda_request(
    udid: str, method: str, path: str, payload: dict | None, deadline: float,
    check: Callable[[], None] | None = None,
) -> dict:
    """一次请求只走所选设备的专用端口；不建立主机监听，不重试写操作。"""
    error = "touch_usb_unavailable"
    try:
        with _device_socket(udid, _WDA_PORT, deadline) as s:
            data = json.dumps(payload).encode("utf-8") if payload is not None else b""
            headers = (
                f"{method} {path} HTTP/1.1\r\nHost: localhost:{_WDA_PORT}\r\n"
                f"Content-Type: application/json\r\nContent-Length: {len(data)}\r\n"
                "Connection: close\r\n\r\n"
            ).encode("ascii")
            if check is not None:
                check()
            error = "touch_unavailable" if path == "/status" else "touch_failed"
            s.settimeout(_remaining(deadline))
            s.sendall(headers + data)
            # HTTPResponse 可能分多次读取头和正文。总时限到时中断套接字，防止逐字节延长。
            watchdog = threading.Timer(_remaining(deadline), _shutdown, (s,))
            watchdog.daemon = True
            watchdog.start()
            try:
                with http.client.HTTPResponse(s, method=method) as response:
                    response.begin()
                    body = response.read(_MAX_HTTP_BODY + 1)
                    status = response.status
            finally:
                watchdog.cancel()
            if len(body) > _MAX_HTTP_BODY:
                raise TouchError(error)
            result = json.loads(body)
            if not isinstance(result, dict) or "value" not in result:
                raise TouchError(error)
            value = result["value"]
            if not 200 <= status < 300 or (isinstance(value, dict) and value.get("error")):
                if isinstance(value, dict) and value.get("error") == "invalid session id":
                    raise TouchError("touch_busy")
                if (isinstance(value, dict) and status in (404, 405, 501)
                        and value.get("error") in ("unknown command", "unsupported operation")):
                    raise TouchError("touch_command_unsupported")
                raise TouchError(error)
            return result
    except (OSError, EOFError, ValueError, ExpatError, plistlib.InvalidFileException,
            http.client.HTTPException):
        raise TouchError(error) from None
