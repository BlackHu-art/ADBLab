"""为源码启动的主窗口提供带 ADBLab 徽标的 macOS 程序坞缩略图。"""

import logging
import sys

from PySide6.QtCore import QBuffer, QIODevice, QPoint, QRect, Qt
from PySide6.QtGui import QImage, QImageWriter, QPainter
from PySide6.QtWidgets import QWidget

from gui.window_effects import macos_native_api

_logger = logging.getLogger(__name__)


def _thumbnail(window: QWidget) -> bytes:
    """在最小化时取一次当前窗口内容，保留比例并在右下角绘制应用图标。"""
    preview = window.grab()
    icon = window.windowIcon()
    if preview.isNull() or icon.isNull():
        return b""
    # 128 点的 Dock 图块同时提供 Retina 所需的像素。
    image = QImage(256, 256, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    bounds = QRect(QPoint(), preview.size().scaled(244, 244, Qt.AspectRatioMode.KeepAspectRatio))
    bounds.moveCenter(image.rect().center())
    with QPainter(image) as painter:
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        painter.drawPixmap(bounds, preview, preview.rect())
        icon.paint(painter, QRect(148, 148, 108, 108))
    buffer = QBuffer()
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    return bytes(buffer.data().data()) if QImageWriter(buffer, b"png").write(image) else b""


def update_minimized_dock_icon(window: QWidget) -> None:
    """源码进程借用解释器的原生身份，仅在最小化期间为此窗口提供带图标的预览。"""
    if getattr(sys, "frozen", False):
        return
    api = macos_native_api()
    if api is None:
        return
    appkit, bridge = api
    handle = window.effectiveWinId()
    if not handle:
        return
    try:
        native = bridge.objc_object(c_void_p=int(handle)).window()
        if native is None:
            return
        tile = native.dockTile()
        if window.isMinimized():
            data = _thumbnail(window)
            if not data:
                return
            image = appkit.NSImage.alloc().initWithData_(data)
            if image is None:
                return
            view = appkit.NSImageView.alloc().initWithFrame_(((0, 0), tile.size()))
            view.setImageScaling_(appkit.NSImageScaleProportionallyUpOrDown)
            view.setImage_(image)
            tile.setContentView_(view)
            tile.setShowsApplicationBadge_(False)
        else:
            tile.setContentView_(None)
            tile.setShowsApplicationBadge_(True)
        tile.display()
    except (bridge.error, OSError):
        _logger.debug("无法更新 macOS 程序坞窗口预览", exc_info=True)
