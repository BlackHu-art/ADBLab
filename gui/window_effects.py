"""集中判断原生窗口与材质的系统支持范围。"""

import ctypes
import sys
from ctypes import wintypes
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from PySide6.QtGui import QColor


def require_frameless_window_platform() -> None:
    """macOS 无边框库直接解引用 NSView，必须在构造前拒绝离屏插件的模拟句柄。"""
    if sys.platform == "darwin":
        from PySide6.QtGui import QGuiApplication

        if QGuiApplication.instance() is None or QGuiApplication.platformName() != "cocoa":
            raise RuntimeError(
                "macOS 无边框窗口需要 Cocoa，请设置 QT_QPA_PLATFORM=cocoa 后重新启动进程。"
            )


def macos_native_api() -> tuple[Any, Any] | None:
    """仅在 Cocoa GUI 使用可选的 AppKit 桥接，供主窗口材质与程序坞共用。"""
    if sys.platform != "darwin" or not is_macos_glass_supported():
        return None
    try:
        import AppKit
        import objc
    except (ImportError, OSError):
        return None
    return AppKit, objc


def is_macos_glass_supported() -> bool:
    """只有 Cocoa 原生窗口的句柄可以用来挂载 AppKit 材质。"""
    if sys.platform != "darwin":
        return False
    from PySide6.QtGui import QGuiApplication

    return QGuiApplication.instance() is not None and QGuiApplication.platformName() == "cocoa"


def is_mica_supported() -> bool:
    """云母材质需要 Windows 11；旧系统与其他平台保留实色窗口。"""
    return sys.platform == "win32" and sys.getwindowsversion().build >= 22000


def set_dwm_attribute(hwnd: int, attribute: int, value: int) -> bool:
    """设置原生窗口属性；独立函数签名避免第三方修改 ctypes 全局缓存造成调用失败。"""
    if sys.platform != "win32":
        return False
    try:
        setter = ctypes.WinDLL("dwmapi").DwmSetWindowAttribute
    except (AttributeError, OSError):
        return False
    setter.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
    setter.restype = ctypes.c_long
    data = ctypes.c_int(value)
    return setter(hwnd, attribute, ctypes.byref(data), ctypes.sizeof(data)) == 0


def sync_window_border(hwnd: int, color: "QColor") -> bool:
    """Windows 11 使用主题边框色，系统继续管理圆角、阴影和最大化形状。"""
    if not is_mica_supported():
        return False
    # DWMWA_BORDER_COLOR 接受 COLORREF，低字节为红色，不能直接传 Qt 的 ARGB。
    colorref = color.red() | (color.green() << 8) | (color.blue() << 16)
    return set_dwm_attribute(hwnd, 34, colorref)


def sync_mica_backdrop(hwnd: int, enabled: bool) -> bool:
    """同步 Windows 云母状态，关闭时显式清除上游遗留的系统 backdrop。"""
    if sys.platform != "win32" or not is_mica_supported():
        return False
    if sys.getwindowsversion().build < 22523:
        return set_dwm_attribute(hwnd, 1029, int(enabled))
    # DWMSBT_NONE 必须使用 1；AUTO 会让 DWM 继续推断窗口已有的材质。
    return set_dwm_attribute(hwnd, 38, 2 if enabled else 1)
