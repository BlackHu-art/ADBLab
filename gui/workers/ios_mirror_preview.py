"""iOS 镜像子进程的原生预览窗口、鼠标输入与父进程控制协议。"""

from __future__ import annotations

import os
import queue
import sys
import threading
import time
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any, cast

from PySide6.QtCore import QEvent, QPoint, QRect, QSize, Qt, QTimer, Signal, Slot
from PySide6.QtGui import QImage, QKeyEvent, QKeySequence, QMouseEvent, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QScrollArea,
    QSizePolicy,
    QToolButton,
    QToolTip,
    QVBoxLayout,
    QWidget,
)

from gui.workers.ios_mirror_input import _PointerQueue, _TapSurface
from services.devices.ios_identity import normalize_udid
from services.remote.ios_native import CaptureError, VideoFrame, capture_uuid, create_backend
from services.remote.ios_native.touch import TouchError, TouchSession

_MAX_VOLUME_STEPS = 8
_FIRST_FRAME_TIMEOUT = 45.0
_FRAME_WAIT_INTERVAL = 5.0


class _PreviewWindow(QWidget):
    """视频窗拥有这一台设备的工具窗，按工作区贴边且保留设备画幅。"""

    button_requested = Signal(str)
    copy_requested = Signal()
    copy_finished = Signal()

    def __init__(self, backend, *, home_indicator: bool = False):
        super().__init__()
        from gui.widgets.remote_toolbar import RemoteToolbarSurface

        self.setWindowTitle('ADBLab · iOS')
        self.surface = _TapSurface(backend, self, home_indicator=home_indicator)
        self.surface.home_requested.connect(lambda: self.button_requested.emit("home"))
        self.controls = RemoteToolbarSurface(self)
        self.controls.setWindowFlags(Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint)
        self.controls.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.controls.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.controls.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, False)
        self._cocoa_windows: tuple[Any, Any] | None = None
        self._focus_entry: tuple[QToolButton, Qt.FocusReason] | None = None
        self._pressed_button: QToolButton | None = None
        self.surface.installEventFilter(self)
        self.controls.installEventFilter(self)
        self._buttons: dict[str, QToolButton] = {}
        self._build_controls()
        self.hint = QLabel(self)
        self.hint.setWordWrap(True)
        self.hint.setMargin(6)
        self.hint.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        self.hint.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.hint.hide()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self._video_row = QHBoxLayout()
        self._video_row.addWidget(self.surface)
        layout.addLayout(self._video_row, 1)
        layout.addWidget(self.hint)
        self._long_edge = 750.0
        self._aspect = 0.0
        self._fitted = QSize()
        self._footer_height = 0
        self._signature = None
        # 原生拖拽也触发 resizeEvent，下一轮再调整另一条边，避免递归改变几何。
        self._resize_timer = QTimer(self)
        self._resize_timer.setSingleShot(True)
        self._resize_timer.timeout.connect(lambda: self.fit_frame(backend.frame_size))

    def _build_controls(self) -> None:
        from gui.i18n import tr
        from gui.styles import BaseStyles
        from gui.styles.fluent import apply_focus_indicator, use_smooth_scroll
        from gui.widgets.remote_toolbar import configure_remote_rail

        self.controls.setObjectName("iosPreviewControls")
        self.controls.setAccessibleName(tr("设备操作"))
        self.controls.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self._control_scroll = use_smooth_scroll(QScrollArea(self.controls))
        self._control_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._control_scroll.setWidgetResizable(True)
        self._control_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._control_scroll.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        box = QVBoxLayout(self.controls)
        box.setContentsMargins(0, 0, 0, 0)
        box.addWidget(self._control_scroll)
        contents = QWidget()
        self._control_scroll.setWidget(contents)
        contents.setAutoFillBackground(False)
        self._control_scroll.viewport().setAutoFillBackground(False)
        self._control_scroll.setAutoFillBackground(False)
        rail = QVBoxLayout(contents)
        configure_remote_rail(rail, QLabel("•", contents))
        for name, label, icon in (
            ("home", tr("主页"), "house.svg"),
            ("volumeup", tr("音量 +"), "speaker-plus.svg"),
            ("volumedown", tr("音量 −"), "speaker-minus.svg"),
            ("copy_frame", tr("复制截图"), "camera.svg"),
        ):
            button = QToolButton(contents)
            self._buttons[name] = button
            button.setObjectName(f"iosPreviewButton_{name}")
            button.setProperty("iconName", icon)
            button.setToolTip(label)
            button.setAccessibleName(label)
            button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setIconSize(QSize(16, 16))
            apply_focus_indicator(button, keyboard_only=True)
            button.installEventFilter(self)
            if name == "copy_frame":
                self.copy_button = button
                button.clicked.connect(self.copy_requested.emit)
            else:
                button.clicked.connect(
                    lambda _checked=False, item=name: self.button_requested.emit(item),
                )
            rail.addWidget(button)
        self.set_touch_enabled(False)
        self.set_copy_enabled(False)
        BaseStyles.theme_changed.connect(self._refresh_controls)
        BaseStyles.accent_color_changed.connect(self._refresh_controls)
        BaseStyles.fonts_changed.connect(self._refresh_controls)
        self._refresh_controls()

    @Slot()
    def _refresh_controls(self) -> None:
        from gui.styles import BaseStyles, FontRole
        from gui.styles.fluent import apply_font_role
        from gui.styles.icon_loader import get_themed_icon
        from gui.widgets.remote_toolbar import RAIL_WIDTH_PADDING, remote_rail_style

        color = BaseStyles.color
        side = BaseStyles.control_height()
        self.controls.setStyleSheet(remote_rail_style(color("TOOLBAR_BG")) + """
            QScrollArea { background: transparent; border: none; }
            QScrollBar:vertical { width: 3px; margin: 0; background: transparent; }
            QScrollBar::handle:vertical { min-height: 12px; border-radius: 1px; }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
            QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: none; }
        """)
        apply_font_role(self.controls, FontRole.UI)
        for button in self._buttons.values():
            apply_font_role(button, FontRole.UI)
            button.setIcon(get_themed_icon(str(button.property("iconName"))))
            button.setFixedSize(side, side)
        self.controls.setFixedWidth(side + RAIL_WIDTH_PADDING)
        contents = self._control_scroll.widget()
        if contents is not None:
            self.controls.setMaximumHeight(contents.sizeHint().height())
        if self.isVisible():
            self._sync_controls()

    def _attach_cocoa_controls(self) -> None:
        """将本预览的两个 Cocoa 窗口原生关联，标题栏拖动期间由窗口系统一起移动。"""
        if sys.platform != "darwin" or QApplication.platformName() != "cocoa":
            return
        import AppKit
        import objc

        # Cocoa 插件的两个 winId 均来自本进程已显示的 QWidget，指向各自的 NSView。
        nsview = cast(Any, objc).objc_object
        owner = nsview(c_void_p=int(self.winId())).window()
        tool = nsview(c_void_p=int(self.controls.winId())).window()
        if owner is None or tool is None or tool == owner:
            return
        if tool.parentWindow() is None:
            owner.addChildWindow_ordered_(tool, cast(Any, AppKit).NSWindowAbove)
        if tool.parentWindow() == owner:
            self._cocoa_windows = owner, tool

    def _hide_controls(self) -> None:
        """先解除本预览拥有的原生关联，再按 Qt 生命周期隐藏工具窗。"""
        if self._cocoa_windows is not None:
            owner, tool = self._cocoa_windows
            self._cocoa_windows = None
            if tool.parentWindow() == owner:
                owner.removeChildWindow_(tool)
        self.controls.hide()

    def _sync_controls(self) -> None:
        from gui.widgets.remote_toolbar import dock_geometry

        if not self.isVisible() or self.isMinimized() or self.windowOpacity() == 0:
            self._hide_controls()
            return
        frame = self.frameGeometry()
        work = self.screen().availableGeometry()
        size = (self.controls.width(), min(self.controls.maximumHeight(), frame.height()))
        rect = QRect(*dock_geometry(
            (frame.x(), frame.y(), frame.width(), frame.height()),
            (work.x(), work.y(), work.width(), work.height()), size,
        ))
        if self._cocoa_windows is None and self.controls.geometry() != rect:
            self.controls.setGeometry(rect)
        # 最大化或恰好贴住两侧时，给工作区内的工具窗留出宽度，按键不挡住画面。
        client = QRect(self.mapToGlobal(QPoint()), self.size())
        overlap = rect.intersected(client).width()
        if self._video_row.contentsMargins().right() != overlap:
            self._video_row.setContentsMargins(0, 0, overlap, 0)
        if self.controls.isHidden():
            self.controls.show()
            self._attach_cocoa_controls()
            if self._cocoa_windows is not None:
                # 首次 showEvent 时 AppKit 可能仍提供占位外框，保留 Qt 初始定位至显示完成。
                QTimer.singleShot(0, self, self._sync_controls)
        elif self._cocoa_windows is not None:
            if self.controls.size() != rect.size():
                self.controls.resize(rect.size())
            owner, tool = self._cocoa_windows
            outer, rail = owner.frame(), tool.frame()
            screen = owner.screen()
            if screen is None:
                return
            # 全程使用 AppKit 的屏幕点数。反转纵轴后即可复用贴边规则，避免混用 Qt 缩放单位。
            visible = screen.visibleFrame()
            x, top, _, _ = dock_geometry(
                (outer.origin.x, -outer.origin.y - outer.size.height,
                 outer.size.width, outer.size.height),
                (visible.origin.x, -visible.origin.y - visible.size.height,
                 visible.size.width, visible.size.height), (rail.size.width, rail.size.height),
            )
            y = -top - rail.size.height
            if abs(x - rail.origin.x) > 0.5 or abs(y - rail.origin.y) > 0.5:
                tool.setFrameOrigin_((x, y))

    def setWindowOpacity(self, level: float) -> None:
        super().setWindowOpacity(level)
        self._sync_controls()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._sync_controls()

    def hideEvent(self, event) -> None:
        self._focus_entry = None
        self._hide_controls()
        super().hideEvent(event)

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        if event.type() == QEvent.Type.WindowStateChange:
            self._sync_controls()

    def moveEvent(self, event) -> None:
        super().moveEvent(event)
        self._sync_controls()

    def focusNextPrevChild(self, forward: bool) -> bool:
        if self.controls.isVisible():
            available = [button for button in self._buttons.values() if button.isEnabled()]
            if available:
                reason = (Qt.FocusReason.TabFocusReason if forward
                          else Qt.FocusReason.BacktabFocusReason)
                self._focus_entry = available[0 if forward else -1], reason
                if QApplication.activeWindow() is self.controls:
                    self._focus_toolbar_button()
                else:
                    self.controls.activateWindow()
                return True
        return super().focusNextPrevChild(forward)

    def eventFilter(self, watched, event) -> bool:
        kind = event.type()
        if kind in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick,
                    QEvent.Type.Wheel, QEvent.Type.KeyPress):
            # 在 Qt 按钮、横条长按或 WDA 双击缓存记录起点之前，拦下隐藏期间迟到的输入。
            if not watched.isVisible() or not self.surface.input_visible():
                return True
        if isinstance(watched, QToolButton):
            if (kind in (QEvent.Type.Hide, QEvent.Type.WindowDeactivate)
                    or kind == QEvent.Type.EnabledChange and not watched.isEnabled()):
                watched.setDown(False)
                if watched is self._pressed_button:
                    self._pressed_button = None
            elif isinstance(event, QMouseEvent):
                if event.button() == Qt.MouseButton.LeftButton:
                    released = kind == QEvent.Type.MouseButtonRelease
                    self._pressed_button = None if released else watched
                elif (kind == QEvent.Type.MouseMove and event.buttons() & Qt.MouseButton.LeftButton
                      and watched is not self._pressed_button):
                    # Qt 会在拖回按钮时恢复按下态，已中断的拖动不能再激活它。
                    return True
        if (watched is self.controls and event.type() == QEvent.Type.WindowActivate
                and self._focus_entry is not None):
            # 系统先恢复浮窗原来的焦点，再应用本次 Tab 方向与焦点环。
            QTimer.singleShot(0, self.controls, self._focus_toolbar_button)
        if (isinstance(watched, QToolButton) and isinstance(event, QKeyEvent)
                and event.type() == QEvent.Type.KeyPress
                and event.key() in (Qt.Key.Key_Tab, Qt.Key.Key_Backtab)
                and event.modifiers() in (Qt.KeyboardModifier.NoModifier,
                                          Qt.KeyboardModifier.ShiftModifier)):
            # macOS 默认 Tab 导航会跳过按钮；让这个独立工具窗也能依次访问四项。
            buttons = [button for button in self._buttons.values() if button.isEnabled()]
            if watched in buttons:
                back = (event.key() == Qt.Key.Key_Backtab
                        or event.modifiers() == Qt.KeyboardModifier.ShiftModifier)
                index = buttons.index(watched) + (-1 if back else 1)
                if 0 <= index < len(buttons):
                    target = buttons[index]
                    target.setFocus(Qt.FocusReason.BacktabFocusReason if back
                                    else Qt.FocusReason.TabFocusReason)
                    self._control_scroll.ensureWidgetVisible(target, 0, 0)
                else:
                    self.activateWindow()
                return True
        return super().eventFilter(watched, event)

    @Slot()
    def _focus_toolbar_button(self) -> None:
        selection, self._focus_entry = self._focus_entry, None
        if selection is not None and self.controls.isVisible():
            button, reason = selection
            if button.isEnabled():
                button.clearFocus()
                button.setFocus(reason)
                self._control_scroll.ensureWidgetVisible(button, 0, 0)

    def set_touch_enabled(self, enabled: bool, *, volume_enabled: bool | None = None) -> None:
        """设备按键跟随触控会话可用性，复制当前画面独立于设备控制。"""
        self._buttons["home"].setEnabled(enabled)
        for name in ("volumeup", "volumedown"):
            self._buttons[name].setEnabled(enabled if volume_enabled is None else volume_enabled)

    def set_copy_enabled(self, enabled: bool) -> None:
        """获得画面后允许把它复制到系统剪贴板。"""
        self.copy_button.setEnabled(enabled)

    def set_volume_hint(self, note: str) -> None:
        """显示当前采集方式对设备媒体音量的限制，保留两个按键各自的读屏名称。"""
        for name in ("volumeup", "volumedown"):
            button = self._buttons[name]
            button.setToolTip(f"{button.accessibleName()}\n{note}")
            button.setAccessibleDescription(note)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._sync_controls()
        if self._fitted.isValid() and self.size() != self._fitted:
            self._resize_timer.start(0)

    def fit_frame(self, frame: tuple[int, int]) -> None:
        """根据新画面或用户拖动校正窗口，工作区变小时连同提示一起纳入可用高度。"""
        fw, fh = frame
        if min(fw, fh) <= 0 or self.isMinimized():
            return
        hint = self.hint.text() if not self.hint.isHidden() else ""
        if self.isMaximized() or self.isFullScreen():
            # 工作区此时由系统指定，仍需给新出现的错误提示分配可读高度。
            natural = max(0, self.hint.heightForWidth(self.width())) if hint else 0
            footer = min(natural, self.height() // 3)
            if self.hint.maximumHeight() != footer:
                self.hint.setFixedHeight(footer)
            self.hint.setToolTip(hint if natural > footer else "")
            self._signature = None
            return
        available = self.screen().availableGeometry()
        ratio = fw / fh
        controls = self.controls.width()
        signature = (ratio, self.size(), available, hint, controls)
        if self._signature == signature:
            return
        if ratio == self._aspect and self.size() != self._fitted:
            old_height = max(1, self._fitted.height() - self._footer_height)
            video_width = max(1, self.width())
            width_delta = abs(video_width / max(1, self._fitted.width()) - 1)
            height_delta = abs(self.height() - self._fitted.height()) / old_height
            if width_delta >= height_delta:
                self._long_edge = video_width / min(1, ratio)
            else:
                self._long_edge = max(1, self.height() - self._footer_height) * max(1, ratio)
        chrome = self.frameGeometry().size() - self.size()
        limit = available.size() - chrome
        desired_width = min(self._long_edge * min(1, ratio), max(1, limit.width() - controls),
                            limit.height() * ratio)
        # 窄屏或大字号下提示可能比工作区还高，为视频保留空间，悬停可读完整提示。
        while True:
            width = max(1, round(desired_width))
            natural = max(0, self.hint.heightForWidth(width)) if hint else 0
            footer = min(natural, max(0, limit.height() // 3))
            max_height = max(1, limit.height() - footer)
            video_height = max(1, round(desired_width / ratio))
            if video_height <= max_height or width == 1:
                break
            desired_width = max_height * ratio
        size = QSize(width, video_height + footer)
        center = self.frameGeometry().center() if self._aspect != ratio else None
        self._aspect = ratio
        self._fitted = size
        self._footer_height = footer
        self.hint.setFixedHeight(footer)
        self.hint.setToolTip(hint if natural > footer else "")
        if self.size() != size:
            self.resize(size)
        # 旋转后原位置可能让宽窗口越过显示器边缘，保留仍可容纳的原位置。
        rect = self.frameGeometry()
        if center is not None:
            rect.moveCenter(center)
        position = QPoint(
            max(available.left(), min(rect.x(), available.right() - rect.width() + 1)),
            max(available.top(), min(rect.y(), available.bottom() - rect.height() + 1)),
        )
        if (position.x() - available.left() < controls
                and available.right() + 1 - position.x() - rect.width() < controls):
            position.setX(available.left())
        if position != self.frameGeometry().topLeft():
            self.move(position)
        # 系统可能在工作区边缘取整一个逻辑像素；更大幅度的裁剪仍需按实际空间调整画幅。
        accepted = self.size()
        if abs(accepted.width() - width) <= 1 and abs(accepted.height() - size.height()) <= 1:
            self._fitted = accepted
        self._signature = (ratio, self._fitted, available, hint, controls)
        self._sync_controls()


_TOUCH_HINTS = {
    "touch_usb_unavailable": "触控连接不可用。请确认 Apple 移动设备服务仍能通过 USB 识别这台设备。",
    "touch_unavailable": "要点击手机屏幕，请在这台设备上启动专用 WebDriverAgent（端口 18100）。",
    "touch_busy": "此设备的触控服务正在使用中。请结束占用后再点按。",
    "touch_runner_failed": "触控服务启动失败。请解锁设备，并检查开发者信任和 WDA 签名后重试。",
    "touch_profile_expired": "WDA 描述文件已过期，请用 Xcode 重新签名并登记。",
    "touch_geometry": "画面尺寸与设备方向尚未同步，请稍后再点按。",
    "touch_button_unavailable": "此设备的系统按键暂不可用，仍可继续使用屏幕手势。",
    "touch_failed": "未能确认这次点按。请检查手机画面和 USB 连接。",
}

_KEYBOARD_HINTS = {
    "touch_profile_expired": _TOUCH_HINTS["touch_profile_expired"],
    "touch_runner_failed": "WDA 启动失败，请解锁设备并检查签名和开发者信任。",
    "touch_usb_unavailable": "键盘连接中断，请检查 USB 连接和 Apple 移动设备服务。",
    "touch_busy": "输入通道正忙，请结束占用后重试。",
    "touch_unavailable": "请在这台设备上启动专用 WDA（端口 18100）。",
    "touch_command_unsupported": "当前 WDA 不支持此输入操作，请检查版本。",
    "keyboard_unavailable": "此设备的键盘输入暂不可用，请检查专用 WDA 是否就绪。",
}


def _line(stream, limit: int) -> str:
    data = stream.readline(limit)
    if isinstance(data, bytes):
        return data.decode('ascii', errors='replace')
    return data


def run_worker(source=None, output=None) -> int:
    """接收一行设备标识及后续窗口命令；父进程关闭管道即退出采集。"""
    if source is None:
        # windowed 冻结程序的 sys.stdin 可为空。独立无缓冲描述符避免退出时与读线程争锁。
        source = os.fdopen(os.dup(sys.stdin.fileno()), 'rb', buffering=0)
    if output is None:
        output = os.fdopen(os.dup(sys.stdout.fileno()), 'w', encoding='ascii', buffering=1)
    udid, separator, binding = _line(source, 128).rstrip('\r\n').partition(' ')
    if not normalize_udid(udid) or (separator and not capture_uuid(binding)):
        print('error:invalid_device', file=output, flush=True)
        return 2
    try:
        return _preview(udid, source, output, capture_uuid(binding))
    except CaptureError as exc:
        code = str(exc)
    except (ImportError, OSError):
        code = 'backend_missing'
    except Exception:
        # 系统框架异常可能含标识或本机路径，协议只允许归类后的失败。
        code = 'capture_failed'
    print(f'error:{code}', file=output, flush=True)
    return 1


def _preview(udid, source, output, binding: str) -> int:
    from core.settings_manager import AppSettings
    from gui.i18n import install_translators, tr
    from gui.styles import BaseStyles

    backend = create_backend()
    if binding and hasattr(backend, 'binding'):
        setattr(backend, 'binding', binding)
    app = QApplication.instance()
    if not isinstance(app, QApplication):
        app = QApplication(['ADBLab'])
    settings = AppSettings.instance(defer_migration_save=True)
    BaseStyles.reload_from_settings()
    BaseStyles.set_accent_color(settings.get("accent_color", "#0F6CBD"))
    BaseStyles.switch_theme(settings.get("theme", "System"))
    translators = install_translators(app, os.environ.get('ADBLAB_PREVIEW_LANGUAGE', 'Auto'))
    app.setQuitOnLastWindowClosed(True)
    home_indicator = os.environ.get("ADBLAB_PREVIEW_HOME_INDICATOR") == "1"
    window = _PreviewWindow(backend, home_indicator=home_indicator)
    window.setWindowOpacity(0.0)
    surface, hint = window.surface, window.hint
    commands: queue.SimpleQueue[str] = queue.SimpleQueue()
    touch = TouchSession(udid)
    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='ios-preview-tap')
    screenshots = ThreadPoolExecutor(max_workers=1, thread_name_prefix='ios-preview-copy')
    copying: Future[VideoFrame] | None = None
    pending: Future | None = None
    buttons: deque[str] = deque()
    sending_button = False
    keyboard_focus = threading.Event()
    sending_keyboard: threading.Event | None = None
    needs_keyboard_refocus = False
    keyboard_wait = QTimer(window)
    keyboard_wait.setSingleShot(True)
    keyboard_wait.setInterval(700)
    touch_ready = False
    stopping = threading.Event()
    pointers = _PointerQueue()

    def show_keyboard_wait():
        if sending_keyboard is keyboard_focus and not stopping.is_set():
            window.setWindowTitle('ADBLab · iOS · ' + tr("正在处理键盘输入…"))

    keyboard_wait.timeout.connect(show_keyboard_wait)

    def copy_current_frame():
        nonlocal copying
        if copying is None and not stopping.is_set() and window.copy_button.isEnabled():
            window.set_copy_enabled(False)
            copying = screenshots.submit(backend.copy_frame)
            copying.add_done_callback(lambda _done: window.copy_finished.emit())

    def finish_copy():
        nonlocal copying
        if copying is None or not copying.done() or stopping.is_set() or not window.isVisible():
            return
        result, copying = copying, None
        message = tr("未能复制截图，请在画面更新后重试。")
        if result.exception() is None:
            frame = result.result()
            image = QImage(frame.bgra, frame.width, frame.height, frame.stride,
                           QImage.Format.Format_RGB32).copy()
            if not image.isNull() and not stopping.is_set():
                QApplication.clipboard().setImage(image)
                message = tr("Image copied")
        window.copy_button.setAccessibleDescription(message)
        window.set_copy_enabled(min(backend.frame_size) > 0)
        QToolTip.showText(window.copy_button.mapToGlobal(window.copy_button.rect().center()),
                          message, window.copy_button)

    shortcut = QShortcut(QKeySequence.StandardKey.Copy, window)
    # 每台设备独占预览进程；键盘焦点在所属工具窗时也复制该设备的画面。
    shortcut.setContext(Qt.ShortcutContext.ApplicationShortcut)
    shortcut.setAutoRepeat(False)
    shortcut.activated.connect(copy_current_frame)
    window.copy_requested.connect(copy_current_frame)
    window.copy_finished.connect(finish_copy, Qt.ConnectionType.QueuedConnection)

    def submit_input(operation, *args):
        nonlocal pending
        if stopping.is_set():
            return
        pending = executor.submit(operation, *args)
        pending.add_done_callback(lambda _done: surface.input_finished.emit())

    def prepare_touch():
        # Xcode 冷启动可能让手机切换前台界面。准备期间的点按不能排队后发送。
        if not hint.isHidden():
            # 重连可能先于下一帧完成，须提前收回提示区，避免延迟缩放取消新手势。
            hint.hide()
            window.fit_frame(backend.frame_size)
        window.setWindowTitle('ADBLab · iOS · ' + tr("正在连接触控…"))
        surface.setCursor(Qt.CursorShape.BusyCursor)
        submit_input(touch.prepare)

    def drain_pointer():
        nonlocal sending_button, sending_keyboard
        if touch_ready and pending is None and not stopping.is_set():
            if not surface.input_visible():
                # 隐藏时仍要释放已经送出的触点，不能等到下一次点击才抬指。
                if not pointers.contact_active:
                    return
                pointers.interrupt()
            packet = pointers.take(batch_backspaces=touch.can_batch_backspaces)
            if packet is not None and len(packet) == 2:
                sending_keyboard = keyboard_focus
                keyboard_wait.start()
                submit_input(touch.keyboard, *packet, keyboard_focus.is_set)
            elif packet is not None:
                if touch.backend_name == "WDA" and packet[0] in ("up", "double"):
                    surface.setCursor(Qt.CursorShape.BusyCursor)
                submit_input(touch.pointer, *packet)
            elif buttons and not sending_button:
                sending_button = True
                submit_input(touch.press_button, buttons[0])

    def send_pointer(phase, x, y, aspect, stamp):
        nonlocal needs_keyboard_refocus
        if not ready or buttons or not surface.input_visible():
            return
        if not touch_ready:
            if phase in ("down", "double_down") and pending is None:
                prepare_touch()
            return
        if (phase == "down" and pending is not None and sending_keyboard is None
                and touch.backend_name == "WDA"):
            # WDA 回放手势时拒绝旧画面上的连续点按。键入期间的新点按须排在下一段文字之前。
            return
        if phase in ("down", "double_down"):
            needs_keyboard_refocus = False
        pointers.add(phase, x, y, aspect, stamp)
        drain_pointer()

    def interrupt_pointer():
        pointers.interrupt()
        if buttons and not surface.input_visible():
            # 队首若已送出，回执仍须负责出队及报错；其余按键不能在恢复后补发。
            while len(buttons) > int(sending_button):
                buttons.pop()
            sync_buttons()
        drain_pointer()

    def discard_keyboard():
        nonlocal keyboard_focus
        keyboard_focus.set()
        pointers.discard_keyboard()
        keyboard_focus = threading.Event()

    def show_keyboard_overflow():
        hint.setText(tr("待输入内容过多，请分段输入。"))
        hint.show()
        window.fit_frame(backend.frame_size)

    def send_keyboard(kind: str, value: str):
        if (not ready or not touch_ready or stopping.is_set() or buttons
                or needs_keyboard_refocus or not surface.input_visible()):
            return
        # WDA 可能仍在合并刚松开的点按；先提交选中输入框的动作。
        surface.finish_before_button()
        if pointers.add_keyboard(kind, value):
            drain_pointer()
        else:
            show_keyboard_overflow()

    def volume_has_room():
        return len(buttons) < _MAX_VOLUME_STEPS and (not buttons or buttons[0] != "home")

    def sync_buttons():
        # 队首一直保留到设备回执。主页只接受一次，音量保留每个显式点击且限制积压步数。
        window.set_touch_enabled(touch_ready and not buttons,
                                 volume_enabled=touch_ready and volume_has_room())
        surface.set_keyboard_enabled(touch_ready)

    def press_button(name: str):
        if not ready or stopping.is_set() or not surface.input_visible():
            return
        if not touch_ready:
            if pending is None:
                prepare_touch()
            return
        if buttons and (name == "home" or not volume_has_room()):
            return
        if not buttons:
            surface.finish_before_button()
        buttons.append(name)
        sync_buttons()
        drain_pointer()

    surface.pointer.connect(send_pointer)
    surface.interrupted.connect(interrupt_pointer)
    surface.keyboard_input.connect(send_keyboard)
    surface.keyboard_focus_lost.connect(discard_keyboard)
    surface.keyboard_overflow.connect(show_keyboard_overflow)
    window.button_requested.connect(press_button)

    def read_commands():
        try:
            while line := _line(source, 64):
                if line.strip() == 'focus':
                    commands.put('focus')
                elif line.strip() == 'stop':
                    break
        finally:
            # 读线程先关闭触控准入，避免下一次 GUI 定时器处理停止前仍向设备发出点按。
            stopping.set()
            touch.cancel()
            commands.put('stop')

    threading.Thread(target=read_commands, daemon=True, name='ios-preview-control').start()
    ready = False
    failure = ''
    started = time.monotonic()
    deadline = started + _FIRST_FRAME_TIMEOUT
    next_wait_report = started + _FRAME_WAIT_INTERVAL

    def input_finished():
        nonlocal pending, touch_ready, sending_button, sending_keyboard, needs_keyboard_refocus
        if stopping.is_set() or pending is None or not pending.done():
            return
        operation, pending = pending, None
        keyboard, sending_keyboard = sending_keyboard, None
        if keyboard is not None:
            keyboard_wait.stop()
            window.setWindowTitle('ADBLab · iOS · ' + touch.backend_name)
        if sending_button:
            sending_button = False
            buttons.popleft()
        surface.unsetCursor()
        try:
            operation.result()
        except TouchError as exc:
            reason = str(exc)
            if keyboard is not None and reason != "hid_unavailable":
                if reason == "keyboard_refocus":
                    needs_keyboard_refocus = True
                    pointers.reset()
                    surface.interrupt()
                    message = tr("键盘输入通道已就绪，请重新点选手机输入框后输入。")
                elif reason in _KEYBOARD_HINTS:
                    message = tr(_KEYBOARD_HINTS[reason])
                else:
                    message = tr("键盘输入未完成，请检查手机输入框和连接后重试。")
                if reason == "keyboard_refocus" or (
                    keyboard is keyboard_focus and reason != "keyboard_cancelled"
                ):
                    discard_keyboard()
                    hint.setText(message)
                    hint.show()
                    window.fit_frame(backend.frame_size)
                drain_pointer()
                return
            buttons.clear()
            pointers.reset()
            surface.interrupt()
            if reason == "hid_unavailable":
                # 已发送的手势可能在设备上生效；只为下一次主动点按准备备用通道。
                touch_ready = False
                sync_buttons()
                prepare_touch()
                return
            if reason in {"touch_usb_unavailable", "touch_unavailable", "touch_runner_failed",
                          "touch_profile_expired", "touch_busy", "touch_cancelled"}:
                touch_ready = False
            hint.setText(tr(_TOUCH_HINTS.get(reason, _TOUCH_HINTS['touch_failed'])))
            hint.show()
            window.fit_frame(backend.frame_size)
        else:
            touch_ready = True
            # 提示行随窗口高度变化；等到抬指才移除，避免在手势中途改变视频几何。
            if not pointers.contact_active and not hint.isHidden():
                hint.hide()
                window.fit_frame(backend.frame_size)
        name = touch.backend_name if touch_ready else ""
        sync_buttons()
        surface.combine_taps = name == "WDA"
        window.setWindowTitle(f'ADBLab · iOS · {name}' if name else 'ADBLab · iOS')
        drain_pointer()

    # HID 的发送回执可远早于下一次视频轮询，收到回执即允许用户继续点击。
    surface.input_finished.connect(input_finished, Qt.ConnectionType.QueuedConnection)

    def tick():
        nonlocal ready, failure, deadline, next_wait_report
        while not commands.empty():
            if commands.get() == 'stop':
                app.quit()
                return
            if window.isMinimized():
                window.showNormal()
            window.raise_()
            window.activateWindow()
        try:
            has_frame = backend.poll()
            surface.check_frame()
            window.set_copy_enabled(has_frame and copying is None)
            if has_frame:
                window.fit_frame(backend.frame_size)
            if has_frame and not ready:
                ready = True
                window.setWindowOpacity(1.0)
                if sys.platform == "darwin":
                    window.set_volume_hint(tr("部分机型在 USB 投屏时会将媒体音量固定为 100%。"))
                elif getattr(backend, "device_audio_route_requested", True) is False:
                    window.set_volume_hint(
                        tr("未能请求手机播放媒体，请检查 iPhoneMirror 的版本和驱动。"),
                    )
                learned = getattr(backend, 'confirmed_binding', '')
                if learned and capture_uuid(learned):
                    print(f'bound:{learned}', file=output, flush=True)
                print('ready', file=output, flush=True)
                prepare_touch()
            if not ready:
                now = time.monotonic()
                if (now >= next_wait_report
                        and getattr(backend, 'waiting_for_device_frame', False) is True):
                    # 熄屏的 iPhone 会保持采集连接但暂停送帧。父进程仅凭活跃轮询续期。
                    print('waiting_for_frame', file=output, flush=True)
                    next_wait_report = now + _FRAME_WAIT_INTERVAL
                    deadline = now + _FIRST_FRAME_TIMEOUT
                elif now >= deadline:
                    raise CaptureError('first_frame_timeout')
        except CaptureError as exc:
            failure = str(exc)
            app.quit()
        except Exception:
            failure = 'capture_failed'
            app.quit()

    timer = QTimer(window)
    timer.timeout.connect(tick)
    try:
        window.show()
        backend.start(udid, int(surface.winId()))
        timer.start(100)
        app.exec()
    finally:
        timer.stop()
        stopping.set()
        touch_ready = False
        buttons.clear()
        pointers.reset()
        touch.cancel()
        executor.shutdown(wait=True, cancel_futures=True)
        # 截图可能仍持有原生帧和会话句柄，退出后不得覆盖用户剪贴板。
        screenshots.shutdown(wait=True, cancel_futures=True)
        try:
            touch.close()
        except TouchError:
            failure = 'cleanup_failed'
        finally:
            backend.close()
            window.close()
            for translator in translators:
                app.removeTranslator(translator)
    if failure:
        raise CaptureError(failure)
    return 0
