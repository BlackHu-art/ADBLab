"""将操作语义映射到 Fluent 图标，复用资源补充设备与远程按键图形。

Fluent 按钮直接使用 FluentIcon，保留强调、禁用和选中状态的原生绘制；
Qt 窗口与菜单通过 qicon() 使用相同图标和主题。
"""

from functools import lru_cache
from pathlib import Path

from PySide6.QtCore import QRectF
from PySide6.QtGui import QColor, QIcon
from qfluentwidgets import FluentIcon, FluentIconBase, Theme, themeColor
from qfluentwidgets.common.icon import getIconColor

from gui.styles.cached_icon import CachedSvgIconEngine
from gui.styles.cached_icon import cached_fluent_icon as cached_fluent_icon
from utils.resource_path import resource_path


@lru_cache(maxsize=32)
def _resource_svg(path: str) -> str:
    """打包资源在进程内不可变，只在首次使用对应路径时读取。"""
    return Path(path).read_text(encoding="utf-8")


@lru_cache(maxsize=32)
def _tinted_resource_icon(path: str, tint: str) -> QIcon:
    """按已解析的主题色缓存矢量引擎，保持不同 DPI 的绘制精度。"""
    return QIcon(CachedSvgIconEngine(_resource_svg(path).replace("currentColor", tint).encode()))


class ResourceIcon(FluentIconBase):
    """按 Fluent 主题与调用方颜色绘制仓库已有 SVG，保留矢量缩放和禁用态。"""

    def __init__(self, filename: str) -> None:
        self._filename = filename

    def path(self, theme=Theme.AUTO) -> str:
        """资源定位同时支持源码与打包后的解压目录。"""
        return resource_path(f"resources/icons/{self._filename}")

    def icon(self, theme=Theme.AUTO, color: QColor | str | None = None) -> QIcon:
        """颜色由当前主题或调用方确定，禁用和选中状态仍由 Fluent 引擎处理。"""
        tint = QColor(color if color is not None else getIconColor(theme)).name()
        return QIcon(_tinted_resource_icon(self.path(theme), tint))

    def render(self, painter, rect, theme=Theme.AUTO, indexes=None, **attributes):
        """导航与图标控件直接绘制时使用同一份主题着色。"""
        color = attributes.get("fill") or attributes.get("stroke")
        self.icon(theme, color).paint(painter, QRectF(rect).toRect())


class DeviceIcon(ResourceIcon):
    """保留设备轮廓的无参数接口，避免用电话听筒表示设备。"""

    def __init__(self) -> None:
        super().__init__("device-mobile.svg")


DEVICE_ICON = DeviceIcon()

# 旧文件名只作兼容键；多个文件类型可复用参考组件中的同一语义图标。
_FLUENT_ICONS = {
    name: icon
    for icon, names in (
        (FluentIcon.APPLICATION, ("android-logo.svg", "target.svg", "square.svg")),
        (FluentIcon.ZIP_FOLDER, ("archive.svg", "file-archive.svg", "file-zip.svg")),
        (FluentIcon.ROTATE, ("arrow-counter-clockwise.svg", "device-rotate.svg")),
        (FluentIcon.DOWN, ("arrow-down.svg",)),
        (FluentIcon.LEFT_ARROW, ("arrow-left.svg", "caret-left.svg")),
        (FluentIcon.RIGHT_ARROW, ("arrow-right.svg", "caret-right.svg")),
        (FluentIcon.EMBED, ("arrow-square-in.svg",)),
        (FluentIcon.SHARE, ("arrow-square-out.svg", "upload-simple.svg", "tray-arrow-up.svg")),
        (FluentIcon.RETURN, ("arrow-u-left-up.svg", "arrow-u-up-left.svg")),
        (FluentIcon.UP, ("arrow-up.svg",)),
        (FluentIcon.SYNC, ("arrows-clockwise.svg", "repeat.svg")),
        (FluentIcon.ALIGNMENT, ("arrows-left-right.svg",)),
        (FluentIcon.REMOVE, ("backspace.svg",)),
        (FluentIcon.IOT, ("battery-full.svg",)),
        (FluentIcon.BLUETOOTH, ("bluetooth.svg",)),
        (FluentIcon.MEGAPHONE, ("broadcast.svg",)),
        (FluentIcon.BROOM, ("broom.svg",)),
        (FluentIcon.DEVELOPER_TOOLS, ("bug.svg", "cpu.svg")),
        (FluentIcon.CAMERA, ("camera.svg",)),
        (FluentIcon.PIE_SINGLE, ("chart-bar.svg",)),
        (FluentIcon.SPEED_HIGH, ("chart-line.svg", "speedometer.svg")),
        (FluentIcon.MESSAGE, ("chat-text.svg",)),
        (FluentIcon.ACCEPT, ("check-circle.svg",)),
        (FluentIcon.CHECKBOX, ("check-square.svg",)),
        (FluentIcon.PASTE, ("clipboard-text.svg",)),
        (FluentIcon.HISTORY, ("clock.svg",)),
        (FluentIcon.CLOUD_DOWNLOAD, ("cloud-arrow-down.svg",)),
        (FluentIcon.COPY, ("copy.svg",)),
        (FluentIcon.LIBRARY, ("database.svg", "memory.svg")),
        (DEVICE_ICON, ("device-mobile.svg", "remote-portrait.svg")),
        (FluentIcon.PHONE, ("phone-call.svg",)),
        (FluentIcon.DOWNLOAD, ("download-simple.svg", "tray-arrow-down.svg")),
        (FluentIcon.ERASE_TOOL, ("eraser.svg",)),
        (FluentIcon.SAVE_AS, ("file-arrow-down.svg",)),
        (FluentIcon.MUSIC, ("file-audio.svg",)),
        (FluentIcon.CODE, (
            "file-code.svg", "file-css.svg", "file-html.svg", "file-js.svg", "file-py.svg",
            "file-sql.svg",
        )),
        (FluentIcon.DOCUMENT, (
            "file-csv.svg", "file-md.svg", "file-pdf.svg", "file-text.svg", "file-txt.svg",
            "file-xls.svg", "file.svg",
        )),
        (FluentIcon.PHOTO, (
            "file-image.svg", "file-jpg.svg", "file-png.svg", "file-svg.svg", "image.svg",
            "image-broken.svg",
        )),
        (FluentIcon.SETTING, ("file-ini.svg", "gear.svg")),
        (FluentIcon.ADD, ("file-plus.svg",)),
        (FluentIcon.VIDEO, ("file-video.svg", "video-camera.svg")),
        (FluentIcon.SAVE, ("floppy-disk.svg",)),
        (FluentIcon.FOLDER, ("folder-open.svg", "folder.svg")),
        (FluentIcon.FOLDER_ADD, ("folder-plus.svg",)),
        (FluentIcon.FULL_SCREEN, ("frame-corners.svg",)),
        (FluentIcon.HOME, ("house.svg",)),
        (FluentIcon.INFO, ("info.svg", "warning.svg")),
        (FluentIcon.COMMAND_PROMPT, ("keyboard.svg", "terminal-window.svg", "terminal.svg")),
        (FluentIcon.CANCEL, (
            "link-break.svg", "prohibit.svg", "skull.svg", "stop-circle.svg", "x-circle.svg",
        )),
        (FluentIcon.LINK, ("link.svg",)),
        (FluentIcon.MENU, ("list-bullets.svg", "list.svg")),
        (FluentIcon.FINGERPRINT, ("lock.svg",)),
        (FluentIcon.ZOOM_OUT, ("magnifying-glass-minus.svg",)),
        (FluentIcon.ZOOM_IN, ("magnifying-glass-plus.svg",)),
        (FluentIcon.SEARCH, ("magnifying-glass.svg",)),
        (FluentIcon.PIN, ("map-pin.svg",)),
        (FluentIcon.PROJECTOR, ("monitor-play.svg",)),
        (FluentIcon.UNIT, ("number-square-one.svg",)),
        (FluentIcon.EDIT, ("pencil-simple.svg",)),
        (FluentIcon.PLAY, ("play.svg",)),
        (FluentIcon.CONNECT, ("plug.svg",)),
        (FluentIcon.POWER_BUTTON, ("power.svg",)),
        (FluentIcon.VIEW, ("radio-button.svg",)),
        (FluentIcon.ROBOT, ("robot.svg",)),
        (FluentIcon.SCROLL, ("scroll.svg",)),
        (FluentIcon.SKIP_BACK, ("skip-back.svg",)),
        (FluentIcon.SKIP_FORWARD, ("skip-forward.svg",)),
        (FluentIcon.VOLUME, ("speaker-high.svg",)),
        (FluentIcon.MUTE, ("speaker-low.svg",)),
        (FluentIcon.TILES, ("squares-four.svg",)),
        (FluentIcon.ADD_TO, ("stack-plus.svg",)),
        (FluentIcon.HEART, ("star.svg",)),
        (FluentIcon.FONT, ("text-aa.svg",)),
        (FluentIcon.DELETE, ("trash.svg",)),
        (FluentIcon.LAYOUT, ("tree-structure.svg",)),
        (FluentIcon.PEOPLE, ("user-switch.svg",)),
        (FluentIcon.WIFI, ("wifi-high.svg",)),
        (FluentIcon.CLOSE, ("x.svg",)),
        # 远程动作使用独立别名，避免修正按键语义时改变其他页面的兼容图标。
        (ResourceIcon("speaker-low.svg"), ("remote-volume-down.svg",)),
        (ResourceIcon("speaker-high.svg"), ("remote-volume-up.svg",)),
        (ResourceIcon("speaker-plus.svg"), ("speaker-plus.svg",)),
        (ResourceIcon("speaker-minus.svg"), ("speaker-minus.svg",)),
        (ResourceIcon("skip-back.svg"), ("remote-media-prev.svg",)),
        (ResourceIcon("skip-forward.svg"), ("remote-media-next.svg",)),
        (ResourceIcon("play-pause.svg"), ("remote-play-pause.svg",)),
        (ResourceIcon("arrow-elbow-down-left.svg"), ("remote-enter.svg",)),
        (ResourceIcon("backspace.svg"), ("remote-backspace.svg",)),
        (ResourceIcon("arrow-line-down.svg"), ("remote-notification-expand.svg",)),
        (ResourceIcon("arrow-line-up.svg"), ("remote-notification-collapse.svg",)),
        (ResourceIcon("rectangle.svg"), ("remote-landscape.svg",)),
        (ResourceIcon("cards.svg"), ("remote-recents.svg",)),
        (ResourceIcon("sliders-horizontal.svg"), ("remote-settings.svg",)),
        (ResourceIcon("push-pin.svg"), ("remote-always-on-top.svg",)),
        (ResourceIcon("arrows-out.svg"), ("remote-fullscreen.svg",)),
        (ResourceIcon("hand-tap.svg"), ("remote-show-touches.svg",)),
        (ResourceIcon("sun.svg"), ("remote-stay-awake.svg",)),
        (ResourceIcon("device-mobile-slash.svg"), ("remote-screen-off.svg",)),
        (ResourceIcon("speaker-slash.svg"), ("remote-no-audio.svg",)),
        (ResourceIcon("video-camera.svg"), ("remote-record.svg",)),
        (ResourceIcon("camera.svg"), ("capture-camera.svg",)),
        (ResourceIcon("stop-circle.svg"), ("capture-stop.svg",)),
        (ResourceIcon("record.svg"), ("remote-record-only.svg",)),
    )
    for name in names
}


def get_fluent_icon(name: str) -> FluentIconBase:
    """解析操作语义；遗漏映射立即报错，避免界面悄然显示空图标。"""

    if name == "remote-collapse-settings.svg":
        # 隐藏页可能在开合之后才刷新图标，此时仍须使用最新强调色。
        color = themeColor()
        return FluentIcon.UP.colored(color, color)
    return _FLUENT_ICONS[name]


def get_themed_icon(name: str) -> QIcon:
    """为 Qt 原生 API 提供随主题更新的 QIcon，绘制由 qfluentwidgets 负责。"""

    return get_fluent_icon(name).qicon()
