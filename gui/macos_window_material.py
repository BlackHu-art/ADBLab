"""在 Qt 主窗口的原生绘图视图后合成 macOS 窗后磨砂材质。"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any
from weakref import ref

from PySide6.QtCore import QObject, Signal, Slot
from PySide6.QtWidgets import QWidget

from gui.window_effects import macos_native_api as _native_api

_logger = logging.getLogger(__name__)


def _reduce_transparency(workspace: Any) -> bool:
    return bool(workspace.accessibilityDisplayShouldReduceTransparency())


class MacWindowMaterial(QObject):
    """在 GUI 线程持有单个 AppKit 材质，通知宿主何时可以露出窗后内容。"""

    enabledChanged = Signal(bool)

    def __init__(self, owner: QWidget) -> None:
        super().__init__(owner)
        self._owner = owner
        self._api = _native_api()
        self._effect: Any = None
        self._window: Any = None
        self._original_appearance: Any = None
        self._original_background: Any = None
        self._original_opaque = True
        self._observer: Any = None
        self._requested = False
        self._dark = False
        self._active = False
        self._closed = False
        owner.destroyed.connect(self.release)

    def sync(self, dark: bool, enabled: bool = True) -> bool:
        """应用用户请求。未创建原生窗口、系统要求减少透明度或安装失败时使用实色。"""
        if self._closed or self._api is None:
            return False
        self._requested, self._dark = enabled, dark
        appkit, bridge = self._api
        active = False
        try:
            handle = self._owner.effectiveWinId()
            view = bridge.objc_object(c_void_p=int(handle)) if handle else None
            window = view.window() if view is not None else None
            self._bind_window(window)
            if window is not None:
                # 系统按窗口外观绘制圆角、高光和阴影；只切换磨砂层会在浅色外壳上留下深色重边。
                name = appkit.NSAppearanceNameDarkAqua if dark else appkit.NSAppearanceNameAqua
                if window.appearance() is None or window.appearance().name() != name:
                    window.setAppearance_(appkit.NSAppearance.appearanceNamed_(name))
            # 无边框宿主每次显示都会禁用原生移动；Qt 标题栏的 startSystemMove 依赖它。
            # 正文是否响应拖动仍由 Qt 命中区域决定，透明度偏好只控制下方材质。
            if window is not None and not window.isMovable():
                window.setMovable_(True)
            workspace = appkit.NSWorkspace.sharedWorkspace()
            if enabled and self._observer is None:
                self._observe_preferences(workspace, appkit)
            if enabled and window is not None and not _reduce_transparency(workspace):
                active = self._attach(view, appkit)
        except (bridge.error, OSError):
            _logger.debug("macOS 原生磨砂不可用，使用实色窗口", exc_info=True)
        if not active:
            self._detach()
        if self._active != active:
            self._active = active
            self.enabledChanged.emit(active)
        return active

    def sync_caption_buttons(self, height: int, position: Callable[[], None]) -> None:
        """为放大后的按钮保留原生命中范围，在定位后更新三颗按钮的共用悬停区域。"""
        if self._closed or self._api is None or self._window is None:
            return
        appkit, bridge = self._api
        try:
            button = self._window.standardWindowButton_(appkit.NSWindowCloseButton)
            if button is None:
                return
            parent = button.superview()
            if parent is None:
                return
            # 手动放大时 Qt 标题栏可能比系统标题栏高。按钮超出父视图后能绘制，
            # 却收不到鼠标点击。只调整标题栏自身的容器，保持顶边与正文视图不动。
            content = self._window.contentView()
            container = parent.superview()
            if (content is not None and container is not None and self._owner.width()
                    and not content.isDescendantOf_(container) and not self._owner.isFullScreen()):
                points = round(height * content.bounds().size.width / self._owner.width())
                bounds = container.frame()
                if parent.bounds().size.height < (points + button.frame().size.height) / 2:
                    bounds.origin.y += bounds.size.height - points
                    bounds.size.height = points
                    container.setFrame_(bounds)
            position()
            parent.updateTrackingAreas()
        except (bridge.error, OSError):
            _logger.debug("无法刷新 macOS 标题栏按钮悬停区域", exc_info=True)

    def _observe_preferences(self, workspace: Any, appkit: Any) -> None:
        # 通知中心持有 block，使用弱引用，避免订阅延长整个 Qt 窗口的生命期。
        owner = ref(self)

        def changed(_notification: Any) -> None:
            adapter = owner()
            if adapter is not None and not adapter._closed:
                adapter.sync(adapter._dark, adapter._requested)

        self._observer = workspace.notificationCenter().addObserverForName_object_queue_usingBlock_(
            appkit.NSWorkspaceAccessibilityDisplayOptionsDidChangeNotification,
            None, appkit.NSOperationQueue.mainQueue(), changed,
        )

    def _bind_window(self, window: Any) -> None:
        """原生窗口重建或释放时，交还旧窗口的外观并移除旧材质。"""
        if self._window == window:
            return
        self._detach()
        if self._window is not None:
            self._window.setAppearance_(self._original_appearance)
        self._window = window
        self._original_appearance = window.appearance() if window is not None else None

    def _attach(self, view: Any, appkit: Any) -> bool:
        window = view.window()
        parent = view.superview()
        if window is None or parent is None:
            return False
        if self._effect is None or self._effect.superview() != parent:
            self._detach()
            self._original_background = window.backgroundColor()
            self._original_opaque = window.isOpaque()
            self._effect = appkit.NSVisualEffectView.alloc().initWithFrame_(view.frame())
            self._effect.setMaterial_(appkit.NSVisualEffectMaterialMenu)
            self._effect.setBlendingMode_(appkit.NSVisualEffectBlendingModeBehindWindow)
            self._effect.setState_(appkit.NSVisualEffectStateFollowsWindowActiveState)
            self._effect.setAutoresizingMask_(
                appkit.NSViewWidthSizable | appkit.NSViewHeightSizable
            )
            window.setOpaque_(False)
            window.setBackgroundColor_(appkit.NSColor.clearColor())
            # 保留 Qt 原生 contentView 与响应链。材质仅在 QNSView 背后合成，不拦截鼠标。
            parent.addSubview_positioned_relativeTo_(self._effect, appkit.NSWindowBelow, view)
        if self._effect.frame() != view.frame():
            self._effect.setFrame_(view.frame())
        if self._effect.appearance() != window.appearance():
            self._effect.setAppearance_(window.appearance())
        return True

    def _detach(self) -> None:
        if self._effect is not None:
            self._effect.removeFromSuperview()
            self._effect = None
            self._window.setBackgroundColor_(self._original_background)
            self._window.setOpaque_(self._original_opaque)
            self._original_background = None

    @Slot()
    def release(self) -> None:
        """终止原生订阅并释放材质；主窗关闭或销毁时可重复调用。"""
        if self._closed:
            return
        self._closed = True
        if self._observer is not None and self._api is not None:
            workspace = self._api[0].NSWorkspace.sharedWorkspace()
            workspace.notificationCenter().removeObserver_(self._observer)
            self._observer = None
        self._bind_window(None)
        self._active = False
