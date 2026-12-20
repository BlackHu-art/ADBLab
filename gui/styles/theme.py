"""提供 ADBLab 主题颜色、变化信号和主题切换能力。"""

from __future__ import annotations

import sys
from contextlib import contextmanager
from typing import TYPE_CHECKING

from PySide6.QtCore import QObject, Qt, Signal

if TYPE_CHECKING:
    from PySide6.QtGui import QColor
    from PySide6.QtWidgets import QWidget


def apply_dark_title_bar(window: QWidget) -> None:
    """使 Windows 标题栏与当前深色或浅色主题一致。

    允许在任意平台调用；非 Windows 平台不执行操作。
    """
    if sys.platform != "win32":
        return

    from gui.window_effects import set_dwm_attribute

    set_dwm_attribute(int(window.winId()), 20, int(_current_theme == "Dark"))


# ── 主题调色板 ──────────────────────────────────────────────────────────

THEMES = {
    "Light": {
        # 从窗口到工作区、面板依次提亮，让浅色卡片在实色工作区上仍有边界。
        "WINDOW_BG": "#EAEDF1",
        "PANEL_BG": "#F8F9FB",
        # 时间线小号状态文字单独取色，卡片底色沿用首页材质。
        "TASK_SECONDARY": "#5D6979",
        "TASK_LINE": "#DCE1E8",
        "TASK_SUCCESS": "#12705D",
        "TASK_WARNING": "#935205",
        "TASK_ERROR": "#B73338",
        "TASK_RUNNING": "#0865B6",
        "CONTENT_BG": "#F3F5F8",
        # 保留独立窗口的半透明色。主窗只在标题栏和侧栏透出系统材质。
        "CONTENT_MICA_BG": "#40FFFFFF",
        "CARD_MICA_BG": "#40FFFFFF",
        "CARD_MICA_HOVER": "#28FFFFFF",
        "CARD_MICA_PRESSED": "#18FFFFFF",
        "INPUT_BG": "#FCFDFE",
        "INPUT_BG_HOVER": "#F7F9FB",
        "BUTTON_BG": "#FAFBFD",
        "BUTTON_HOVER": "#EFF2F6",
        "BUTTON_PRESSED": "#E5EAF0",
        "BUTTON_ACCENT": "#0F6CBD",
        "BUTTON_ACCENT_HOVER": "#115EA3",
        "BUTTON_ACCENT_PRESSED": "#0C3B5E",
        "BUTTON_DANGER": "#d32f2f",
        "BUTTON_DANGER_HOVER": "#c62828",
        "TEXT_PRIMARY": "#242B35",
        "TEXT_SECONDARY": "#44515F",
        "TEXT_DISABLED": "#858E9A",
        "TEXT_PLACEHOLDER": "#626E7C",
        "BORDER_COLOR": "#D7DDE5",
        "BORDER_FOCUS": "#0F6CBD",
        "SELECTION_BG": "#DCEAF8",
        "SELECTION_TEXT": "#242B35",
        "SCROLLBAR_BG": "#EFF2F6",
        "SCROLLBAR_HANDLE": "#C4CCD6",
        "SCROLLBAR_HANDLE_HOVER": "#858E9A",
        "TOOLBAR_BG": "#EFF2F6",
        "LOG_BACKGROUND": "#F2F4F6",
        "LOG_TEXT_COLOR": "#242B35",
        "LOG_DEBUG": "#626C75",
        "LOG_INFO": "#006D77",
        "LOG_SUCCESS": "#167D2D",
        "LOG_WARNING": "#8A5A00",
        "LOG_ERROR": "#CE2D3D",
        "LOG_CRITICAL": "#C51162",
        "LOG_TIMESTAMP": "#626C75",
        "GROUP_TITLE_COLOR": "#0F6CBD",
        "TITLE_COLOR": "#242B35",
    },
    "Dark": {
        "WINDOW_BG": "#141414",
        "PANEL_BG": "#2B2B2B",
        "TASK_SECONDARY": "#B2B6C1",
        "TASK_LINE": "#3A3C42",
        "TASK_SUCCESS": "#70D8BC",
        "TASK_WARNING": "#FFC071",
        "TASK_ERROR": "#FF9399",
        "TASK_RUNNING": "#84C2FF",
        "CONTENT_BG": "#181818",
        "CONTENT_MICA_BG": "#08FFFFFF",
        "CARD_MICA_BG": "#0DFFFFFF",
        "CARD_MICA_HOVER": "#15FFFFFF",
        "CARD_MICA_PRESSED": "#08FFFFFF",
        "INPUT_BG": "#323232",
        "INPUT_BG_HOVER": "#383838",
        "BUTTON_BG": "#333333",
        "BUTTON_HOVER": "#3D3D3D",
        "BUTTON_PRESSED": "#292929",
        "BUTTON_ACCENT": "#0F6CBD",
        "BUTTON_ACCENT_HOVER": "#115EA3",
        "BUTTON_ACCENT_PRESSED": "#0C3B5E",
        "BUTTON_DANGER": "#A62F2F",
        "BUTTON_DANGER_HOVER": "#B83939",
        "TEXT_PRIMARY": "#F3F2F1",
        "TEXT_SECONDARY": "#C8C6C4",
        "TEXT_DISABLED": "#777777",
        "TEXT_PLACEHOLDER": "#A19F9D",
        "BORDER_COLOR": "#484848",
        "BORDER_FOCUS": "#60CDFF",
        "SELECTION_BG": "#123B55",
        "SELECTION_TEXT": "#FFFFFF",
        "SCROLLBAR_BG": "#202020",
        "SCROLLBAR_HANDLE": "#3C3C3C",
        "SCROLLBAR_HANDLE_HOVER": "#777777",
        "TOOLBAR_BG": "#292929",
        "LOG_BACKGROUND": "#202020",
        "LOG_TEXT_COLOR": "#F3F2F1",
        # 原生阅读底板比窗口更亮，等级色同时覆盖普通与悬停背景的可读性。
        "LOG_DEBUG": "#9CA6B1",
        "LOG_INFO": "#58A6FF",
        "LOG_SUCCESS": "#3FB950",
        "LOG_WARNING": "#E3B341",
        "LOG_ERROR": "#FF827B",
        "LOG_CRITICAL": "#FF80AB",
        "LOG_TIMESTAMP": "#9CA6B1",
        "GROUP_TITLE_COLOR": "#60CDFF",
        "TITLE_COLOR": "#F3F2F1",
    },
}

_current_theme: str = "Light"
_theme_mode: str = "System"
_accent_color: str = "#0F6CBD"
# 记录已经同步给 qfluentwidgets 的强调色；主题切换不必重复触发全量 QSS 重建。
_qfw_accent_applied: str | None = None


class ThemeSignal(QObject):
    """发布主题变化信号。"""

    changed = Signal(str)
    accent_changed = Signal(str)


_theme_signal = ThemeSignal()
theme_changed = _theme_signal.changed
accent_color_changed = _theme_signal.accent_changed


def _tc(key: str) -> str:
    """读取当前主题颜色，缺失时依次回退到浅色主题和黑色。"""
    if key == "BUTTON_ACCENT":
        return _accent_color.lower()
    if key == "BORDER_FOCUS":
        return _accent_color.lower()
    return THEMES[_current_theme].get(key, THEMES["Light"].get(key, "#000000"))


def _desired_qfluentwidgets_theme(mode: str | None = None) -> str:
    """解析指定模式（默认当前模式）对应的目标明暗主题，不修改全局状态。"""

    selected = _theme_mode if mode is None else mode
    if selected != "System":
        return "Dark" if selected == "Dark" else "Light"
    from PySide6.QtGui import QGuiApplication

    style_hints = (
        QGuiApplication.styleHints()
        if QGuiApplication.instance() is not None
        else None
    )
    scheme = style_hints.colorScheme() if style_hints is not None else None
    return "Dark" if scheme == Qt.ColorScheme.Dark else "Light"


def _sync_qfluentwidgets_theme(desired: str | None = None) -> None:
    """把当前主题与强调色同步给 qfluentwidgets 全局主题。

    主题切换只调用一次 ``setTheme``；强调色只在真正变化时调用 ``setThemeColor``，否则
    会再触发一次同样昂贵的全量 QSS 重建。隐藏控件仍立即重算样式，保证首次显示和
    图标缓存不沿用旧主题。采用局部导入，避免只读样式或跑测试的代码在 import 期加载
    整个 qfluentwidgets 包。
    """
    global _qfw_accent_applied
    from qfluentwidgets import Theme, setTheme, setThemeColor

    resolved = desired or _desired_qfluentwidgets_theme()
    qfw_theme = Theme.DARK if resolved == "Dark" else Theme.LIGHT
    setTheme(qfw_theme)
    if _accent_color != _qfw_accent_applied:
        setThemeColor(_accent_color)
        _qfw_accent_applied = _accent_color


def _resolve_qfluentwidgets_theme() -> str:
    """读取 qfluentwidgets 已解析的实际明暗主题。"""

    from qfluentwidgets import isDarkTheme

    return "Dark" if isDarkTheme() else "Light"


def normalise_accent_color(value: object) -> str:
    """校验并规范化 #RRGGBB；非法值回退到默认强调色。"""

    text = str(value).strip().upper()
    if len(text) != 7 or not text.startswith("#"):
        return "#0F6CBD"
    try:
        int(text[1:], 16)
    except ValueError:
        return "#0F6CBD"
    return text


def _application_palette():
    """由当前主题 token 构建全局 QPalette，用于主题化纯 Qt 控件。

    qfluentwidgets 只主题化它自己的控件，原生 ``QWidget``/``QDialog``/``QHeaderView``
    等纯 Qt 容器的文字色、背景和选区仍需由全局调色板提供。调色板统一由当前语义 token 映射，
    避免页面宿主和 Fluent 控件分别维护两套颜色来源。
    """
    from PySide6.QtGui import QColor, QPalette

    palette = QPalette()
    palette.setColor(QPalette.ColorRole.Window, QColor(_tc("WINDOW_BG")))
    palette.setColor(QPalette.ColorRole.WindowText, QColor(_tc("TEXT_PRIMARY")))
    palette.setColor(QPalette.ColorRole.Base, QColor(_tc("INPUT_BG")))
    palette.setColor(QPalette.ColorRole.AlternateBase, QColor(_tc("PANEL_BG")))
    palette.setColor(QPalette.ColorRole.Text, QColor(_tc("TEXT_PRIMARY")))
    palette.setColor(QPalette.ColorRole.Button, QColor(_tc("BUTTON_BG")))
    palette.setColor(QPalette.ColorRole.ButtonText, QColor(_tc("TEXT_PRIMARY")))
    palette.setColor(QPalette.ColorRole.Highlight, QColor(_tc("SELECTION_BG")))
    palette.setColor(QPalette.ColorRole.HighlightedText, QColor(_tc("SELECTION_TEXT")))
    palette.setColor(QPalette.ColorRole.PlaceholderText, QColor(_tc("TEXT_PLACEHOLDER")))
    palette.setColor(QPalette.ColorRole.ToolTipBase, QColor(_tc("PANEL_BG")))
    palette.setColor(QPalette.ColorRole.ToolTipText, QColor(_tc("TEXT_PRIMARY")))
    disabled = QPalette.ColorGroup.Disabled
    palette.setColor(disabled, QPalette.ColorRole.Text, QColor(_tc("TEXT_DISABLED")))
    palette.setColor(disabled, QPalette.ColorRole.WindowText, QColor(_tc("TEXT_DISABLED")))
    palette.setColor(disabled, QPalette.ColorRole.ButtonText, QColor(_tc("TEXT_DISABLED")))
    return palette


def _sync_application_palette() -> None:
    """把全局 QPalette 同步到 QApplication（主题化纯 Qt 控件的文字色/背景/选区）。"""
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    if isinstance(app, QApplication):
        app.setPalette(_application_palette())


@contextmanager
def _hold_theme_paints():
    """主题事务内不呈现混合帧；异常或回调销毁窗口后也安全恢复原绘制状态。"""
    from PySide6.QtWidgets import QApplication
    from shiboken6.Shiboken import isValid

    app = QApplication.instance()
    windows = (
        [window for window in app.topLevelWidgets() if window.updatesEnabled()]
        if isinstance(app, QApplication) else []
    )
    for window in windows:
        window.setUpdatesEnabled(False)
    try:
        yield
    finally:
        for window in windows:
            if isValid(window):
                window.setUpdatesEnabled(True)


# ── 主题管理混入类 ──────────────────────────────────────────────────────


class ThemeMixin:
    """通过 BaseStyles 提供主题切换和颜色访问能力。"""

    RADIUS_SM: int = 4
    RADIUS_MD: int = 6
    RADIUS_LG: int = 8
    RADIUS_XL: int = 12
    ICON_SIZE: int = 18
    TOOLBAR_ICON_SIZE: int = 16

    theme_changed = theme_changed
    accent_color_changed = accent_color_changed

    @classmethod
    def theme_names(cls):
        return ["System", "Light", "Dark"]

    @classmethod
    def current_theme(cls) -> str:
        return _theme_mode

    @classmethod
    def resolved_theme(cls) -> str:
        return _current_theme

    @classmethod
    def switch_theme(cls, name: str):
        global _current_theme, _theme_mode
        aliases = {"Auto": "System", "System": "System", "Light": "Light", "Dark": "Dark"}
        mode = aliases.get(str(name), "System")
        previous_mode = _theme_mode
        desired = _desired_qfluentwidgets_theme(mode)
        actual = _resolve_qfluentwidgets_theme()
        if _current_theme != actual:
            # qconfig 是进程级全局；缓存落后时先以实际 qfw 状态为准，避免永久短路。
            _current_theme = actual
        if desired == actual and _qfw_accent_applied == _accent_color:
            _theme_mode = mode
            # 前一个页面/窗口可能改过应用调色板；即使 qfw 已是目标主题，也要
            # 恢复共享调色板，否则后来创建的无背景页面会退回 Qt 默认灰色。
            _sync_application_palette()
            if mode != previous_mode:
                # 仅标签变化（System 实际 Light -> 显式 Light）不重排视觉，但仍持久化模式。
                _theme_signal.changed.emit(mode)
            return
        with _hold_theme_paints():
            _theme_mode = mode
            # Fluent 重建样式时会同步投递 PaletteChange；先公布目标主题，避免
            # 原生窗口回调把新 Mica 明暗写回旧值。文字、色板和项目回调统一提交。
            _current_theme = desired
            try:
                _sync_qfluentwidgets_theme(desired)
            finally:
                _current_theme = _resolve_qfluentwidgets_theme()
            _sync_application_palette()
            _theme_signal.changed.emit(mode)

    @classmethod
    def toggle_theme(cls) -> str:
        next_theme = "Dark" if _current_theme == "Light" else "Light"
        cls.switch_theme(next_theme)
        return next_theme

    @classmethod
    def accent_color(cls) -> str:
        return _accent_color

    @classmethod
    def set_accent_color(cls, color: str) -> str:
        """校验并应用 Fluent 强调色，返回最终使用的十六进制颜色。"""

        global _accent_color, _qfw_accent_applied
        previous = _accent_color
        value = normalise_accent_color(color)
        if value == previous and _qfw_accent_applied == value:
            return value
        _accent_color = value
        if value != _qfw_accent_applied:
            from qfluentwidgets import setThemeColor

            setThemeColor(value)
            _qfw_accent_applied = value
        if value != previous:
            _theme_signal.accent_changed.emit(value)
        return value

    @classmethod
    def color(cls, key: str) -> str:
        return _tc(key)

    @classmethod
    def color_for(cls, theme: str, key: str) -> str:
        """按指定主题（``Light``/``Dark``）读取 token 颜色。

        供需要同时固化明暗两套颜色的控件（如 qfluentwidgets 标签的
        ``setTextColor(light, dark)``）使用，避免跨主题读取当前主题色。
        """

        if key in {"BUTTON_ACCENT", "BORDER_FOCUS"}:
            return _accent_color.lower()

        from .tokens import color_token_for

        return color_token_for(theme, key)

    @classmethod
    def get_color(cls, color_name: str) -> QColor:
        from PySide6.QtGui import QColor

        theme_color = _tc(color_name.upper())
        return QColor(theme_color) if theme_color else QColor("#000000")
