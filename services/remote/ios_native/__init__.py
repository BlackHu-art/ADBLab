"""按平台构建 iOS USB 采集后端，报告首帧、实际画面尺寸和受控错误。"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from services.devices.ios_identity import normalize_udid as normalize_udid


class CaptureError(Exception):
    """向父进程报告固定错误码，原生异常及设备身份不经过控制管道。"""


@dataclass(frozen=True)
class VideoFrame:
    """属于单一采集会话的独立 BGRA 像素副本，行从画面顶部向下排列。"""

    width: int
    height: int
    stride: int
    bgra: bytes

    @staticmethod
    def byte_count(width: int, height: int, stride: int) -> int:
        """验证原生读数再分配像素内存；允许每行末尾的原生对齐填充。"""
        size = stride * height
        if not (0 < width <= 8192 and 0 < height <= 8192
                and width * 4 <= stride and size <= 128 * 1024 * 1024):
            raise CaptureError("frame_unavailable")
        return size

    def __post_init__(self) -> None:
        if len(self.bgra) != self.byte_count(self.width, self.height, self.stride):
            raise CaptureError("frame_unavailable")


class CaptureBackend(Protocol):
    @property
    def frame_size(self) -> tuple[int, int]: ...
    def start(self, udid: str, view: int) -> None: ...
    def poll(self) -> bool: ...
    def copy_frame(self) -> VideoFrame: ...
    def close(self) -> None: ...


def capture_uuid(value: str) -> str:
    """只接受系统产生的完整 UUID，拒绝从其他字符串中截取相似片段。"""
    try:
        canonical = str(UUID(value))
    except ValueError:
        return ''
    return canonical if value.lower() == canonical else ''


def create_backend() -> CaptureBackend:
    """在独立预览进程中创建当前平台的采集适配器。"""
    if sys.platform == 'darwin':
        from .macos import MacCapture
        return MacCapture()
    if sys.platform == 'win32':
        from .windows import UsbTransitionGate, WindowsCapture, load_core
        return WindowsCapture(load_core(), gate=UsbTransitionGate())
    raise CaptureError('unsupported')
