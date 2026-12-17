"""启动窗和应用共用的主题图标，仅依赖 Qt 和资源解析。"""

from typing import NamedTuple

from PySide6.QtGui import QIcon

from utils.resource_path import resource_path


class IconPreset(NamedTuple):
    """通过既有强调色识别图标，避免另存一份可能不同步的选择。"""

    name: str
    accent: str
    image: str


ICON_PRESETS = (
    IconPreset("原色", "#0F6CBD", "resources/app-icon.png"),
    IconPreset("冰川蓝", "#265CEA", "resources/app-icons/frost.png"),
    IconPreset("薄荷青", "#007F72", "resources/app-icons/mint.png"),
    IconPreset("鸢尾紫", "#7742D6", "resources/app-icons/violet.png"),
    IconPreset("钛灰蓝", "#536C8F", "resources/app-icons/steel.png"),
    IconPreset("日落橙", "#C94A1B", "resources/app-icons/sunset.png"),
)


def icon_preset(accent: str) -> IconPreset:
    """旧版自定义色沿用原色图标；配置值和子进程参数都不能指定任意文件。"""
    color = accent.strip().upper()
    return next((preset for preset in ICON_PRESETS if preset.accent == color), ICON_PRESETS[0])


def load_app_icon(accent: str = "") -> QIcon:
    """按主题加载高清图标，资源缺失或解码失败时回退到多尺寸 ICO。"""
    icon = QIcon(resource_path(icon_preset(accent).image))
    if icon.isNull():
        return QIcon(resource_path("icon.ico"))
    return icon
