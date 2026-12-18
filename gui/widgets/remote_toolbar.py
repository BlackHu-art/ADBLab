"""提供只发出设备操作意图的投屏侧栏；目标绑定和外部窗口归属由调用方管理。"""

from __future__ import annotations

from dataclasses import dataclass

from PySide6.QtCore import QEvent, QObject, QSize, Qt, QTimer, Signal, Slot
from PySide6.QtGui import (
    QCloseEvent,
    QColor,
    QFocusEvent,
    QHideEvent,
    QKeyEvent,
    QMouseEvent,
    QMoveEvent,
    QPainter,
    QPaintEvent,
    QResizeEvent,
    QScreen,
    QShowEvent,
)
from PySide6.QtWidgets import (
    QAbstractButton,
    QApplication,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLayout,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStyle,
    QStyleOption,
    QToolButton,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import FluentIcon
from shiboken6 import isValid

from gui.i18n import tr
from gui.styles import BaseStyles, FontRole
from gui.styles.fluent import apply_font_role, use_smooth_scroll
from gui.styles.icon_loader import ResourceIcon, get_themed_icon
from gui.widgets.remote_toolbar_material import RemoteToolbarMaterial


@dataclass(frozen=True)
class _Command:
    """沿用远程输入协议；标签和图标只负责界面呈现，不推导目标。"""

    label: str
    code: str
    icon: str
    is_key: bool = True


_COMMON = (
    _Command("返回", "BACK", "arrow-left.svg"),
    _Command("主页", "HOME", "house.svg"),
    _Command("最近", "RECENTS", "remote-recents.svg"),
    _Command("音量 +", "VOL_UP", "remote-volume-up.svg"),
    _Command("音量 −", "VOL_DOWN", "remote-volume-down.svg"),
    _Command("电源", "POWER", "power.svg"),
)
_MORE_GROUPS = (
    ("屏幕与通知", (
        _Command("竖屏", "rotate_portrait", "remote-portrait.svg", False),
        _Command("横屏", "rotate_landscape", "remote-landscape.svg", False),
        _Command("展开通知", "notif_expand", "remote-notification-expand.svg", False),
        _Command("收起通知", "notif_collapse", "remote-notification-collapse.svg", False),
    )),
    ("滑动手势", (
        _Command("上滑", "swipe_up", "arrow-up.svg", False),
        _Command("下滑", "swipe_down", "arrow-down.svg", False),
        _Command("左滑", "swipe_left", "arrow-left.svg", False),
        _Command("右滑", "swipe_right", "arrow-right.svg", False),
    )),
    ("系统操作", (
        _Command("菜单", "MENU", "list.svg"),
        _Command("回车", "ENTER", "remote-enter.svg"),
        _Command("退格", "DEL", "remote-backspace.svg"),
        _Command("设置", "SETTINGS", "gear.svg"),
        _Command("相机", "CAMERA", "camera.svg"),
        _Command("搜索", "SEARCH", "magnifying-glass.svg"),
    )),
    ("媒体控制", (
        _Command("上一个", "MEDIA_PREV", "remote-media-prev.svg"),
        _Command("播放/暂停", "MEDIA_PLAY", "remote-play-pause.svg"),
        _Command("下一个", "MEDIA_NEXT", "remote-media-next.svg"),
    )),
)


RAIL_WIDTH_PADDING = 12


def dock_geometry(
    window: tuple[int, int, int, int], work: tuple[int, int, int, int],
    size: tuple[int, int], *, gap: int = 0, inset: int = 0,
) -> tuple[int, int, int, int]:
    """默认沿镜像右侧贴边且顶部对齐；空间不足改左侧或约束到工作区内。"""
    x, y, width, _height = window
    left, top, available_width, available_height = work
    tool_width, tool_height = size
    right, bottom = left + available_width, top + available_height
    if x + width + gap + tool_width <= right:
        target_x = x + width + gap
    elif x - gap - tool_width >= left:
        target_x = x - gap - tool_width
    else:
        target_x = right - tool_width - gap
    target_x = max(left, min(target_x, right - tool_width))
    target_y = max(top, min(y + inset, bottom - tool_height))
    return target_x, target_y, tool_width, tool_height


def configure_remote_rail(layout: QVBoxLayout, indicator: QLabel) -> None:
    """两端投屏使用相同的顶部标记、紧凑按钮间距和轨道留白。"""
    layout.setContentsMargins(5, 7, 5, 7)
    layout.setSpacing(4)
    indicator.setObjectName("remoteToolbarIndicator")
    indicator.setAlignment(Qt.AlignmentFlag.AlignCenter)
    indicator.setFixedHeight(12)
    layout.addWidget(indicator)


def remote_rail_style(background: str) -> str:
    """按宿主实际材质生成投屏轨道、操作按钮及键盘焦点的共用样式。"""
    color = BaseStyles.color
    return f"""
        QWidget#remoteToolbar, QWidget#iosPreviewControls {{
            background: {background}; border: 1px solid {color("BORDER_COLOR")};
            border-radius: 10px; }}
        QLabel#remoteToolbarIndicator {{ color: {color("BORDER_FOCUS")};
            background: transparent; border: none; }}
        QToolButton, QPushButton {{ color: {color("TEXT_PRIMARY")}; background: transparent;
            border: 1px solid transparent; border-radius: 6px; padding: 4px; }}
        QToolButton:hover, QPushButton:hover {{ background: {color("BUTTON_HOVER")};
            border-color: {color("BORDER_COLOR")}; }}
        QToolButton:pressed, QPushButton:pressed {{ background: {color("BUTTON_PRESSED")}; }}
        QToolButton[adblabKeyboardFocus="true"]:focus,
        QToolButton[remoteKeyboardFocus="true"]:focus,
        QPushButton[remoteKeyboardFocus="true"]:focus {{ border-color: {color("BORDER_FOCUS")}; }}
        QToolButton:disabled, QPushButton:disabled {{ color: {color("TEXT_DISABLED")}; }}
        QScrollBar::handle:vertical {{ background: {color("SCROLLBAR_HANDLE")}; }}
        QScrollBar[adblabScrolling="true"]::handle:vertical,
        QScrollBar::handle:vertical:hover, QScrollBar::handle:vertical:pressed {{
            background: {color("SCROLLBAR_HANDLE_HOVER")}; }}
    """


def _paint_floating_surface(widget: QWidget) -> None:
    """透明顶层显式绘制 QSS 表面，保留主题底色且不填满四角透明区域。"""
    option = QStyleOption()
    option.initFrom(widget)
    painter = QPainter(widget)
    try:
        widget.style().drawPrimitive(QStyle.PrimitiveElement.PE_Widget, option, painter, widget)
    finally:
        painter.end()


class _ButtonFocusFilter(QObject):
    """仅跟踪所属按钮的输入方式，让鼠标反馈与键盘焦点提示分开呈现。"""

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if not isinstance(watched, QAbstractButton):
            return False
        if isinstance(event, QFocusEvent) and event.type() == QEvent.Type.FocusIn:
            visible = event.reason() in (
                Qt.FocusReason.TabFocusReason, Qt.FocusReason.BacktabFocusReason,
                Qt.FocusReason.ShortcutFocusReason,
            )
        elif event.type() == QEvent.Type.KeyPress:
            visible = True
        elif event.type() in (QEvent.Type.MouseButtonPress, QEvent.Type.FocusOut):
            visible = False
        else:
            return False
        if watched.property("remoteKeyboardFocus") != visible:
            watched.setProperty("remoteKeyboardFocus", visible)
            watched.style().unpolish(watched)
            watched.style().polish(watched)
            watched.update()
        return False


class _MorePopup(QFrame):
    """更多面板属于侧栏；关闭或 Escape 只收起面板，不结束投屏会话。"""

    dismissed = Signal()

    def __init__(self, parent: QWidget, *, embedded: bool = False) -> None:
        super().__init__(
            parent,
            Qt.WindowType.Widget if embedded else (
                Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.WindowDoesNotAcceptFocus
            ),
        )
        self.setObjectName("remoteToolbarPopup")
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)

    def paintEvent(self, event: QPaintEvent) -> None:
        _paint_floating_surface(self)

    def isMicaEffectEnabled(self) -> bool:
        """返回所属侧栏为此表面实际应用的原生材质状态。"""
        owner = self.parentWidget()
        material = getattr(owner, "_material", None)
        return bool(material is not None and material.is_active(self))

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() == Qt.Key.Key_Escape:
            self.hide()
            event.accept()
            return
        super().keyPressEvent(event)

    def hideEvent(self, event: QHideEvent) -> None:
        self.dismissed.emit()
        super().hideEvent(event)


class _DragHandle(QLabel):
    """把拖动交给窗口系统；Wayland 不允许应用自行设置顶层全局坐标。"""

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            window = self.window()
            handle = window.windowHandle() if window is not None else None
            if handle is not None and handle.startSystemMove():
                event.accept()
                return
        super().mousePressEvent(event)


class _PowerButton(QToolButton):
    """鼠标或空格保持按下时只触发一次长按；取消和长按后的释放不产生短按。"""

    long_pressed = Signal()

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self._holding = False
        self._consumed = False
        self._hold_timer = QTimer(self)
        self._hold_timer.setSingleShot(True)
        self._hold_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._hold_timer.setInterval(600)
        self._hold_timer.timeout.connect(self._long_press)

    def _begin_hold(self) -> None:
        self._holding = True
        self._consumed = False
        self._hold_timer.start()

    def _cancel_hold(self) -> None:
        if self._holding:
            self._consumed = True
            self._holding = False
            self._hold_timer.stop()
            self.setDown(False)

    def _finish_hold(self) -> bool:
        self._hold_timer.stop()
        self._holding = False
        if self._consumed:
            self.setDown(False)
        return self._consumed

    def _long_press(self) -> None:
        if self._holding and self.isDown() and self.isEnabled() and self.isVisible():
            self._consumed = True
            # 接收方可同步销毁窗口，发出意图后不能再访问按钮或定时器。
            self.long_pressed.emit()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(
            event.position().toPoint(),
        ):
            self._begin_hold()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if not self.rect().contains(event.position().toPoint()):
            self._cancel_hold()
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._finish_hold():
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() == Qt.Key.Key_Space:
            if event.isAutoRepeat():
                event.accept()
                return
            self._begin_hold()
        super().keyPressEvent(event)

    def keyReleaseEvent(self, event: QKeyEvent) -> None:
        if event.key() == Qt.Key.Key_Space:
            if event.isAutoRepeat() or self._finish_hold():
                event.accept()
                return
        super().keyReleaseEvent(event)

    def event(self, event: QEvent) -> bool:
        # QWidget 初始化也会分发事件，此时计时器尚未建立。
        if hasattr(self, "_hold_timer") and (
            event.type() in {QEvent.Type.Hide, QEvent.Type.Leave, QEvent.Type.FocusOut,
                             QEvent.Type.WindowDeactivate, QEvent.Type.UngrabMouse}
            or (event.type() == QEvent.Type.EnabledChange and not self.isEnabled())
        ):
            self._cancel_hold()
        return super().event(event)


class RemoteToolbarSurface(QWidget):
    """以相同方式为独立工具窗绘制圆角底面与透明四角。"""

    def paintEvent(self, event: QPaintEvent) -> None:
        _paint_floating_surface(self)


class RemoteToolbar(RemoteToolbarSurface):
    """单个会话的紧凑操作入口，不查询设备或管理 scrcpy 窗口。

    调用方负责按固定会话目标解释信号，并提供不含设备标识的友好标签。侧栏初始不可用；
    目标失效时调用 ``set_available(False)``，释放时调用幂等的 ``dispose()``。
    浮窗显示不激活应用，设备命令交由所属会话处理。
    ``portable`` 模式使用系统拖动及窗内更多面板，不依赖外部窗口句柄或全局定位。
    """

    key_requested = Signal(str)
    action_requested = Signal(str)
    layout_changed = Signal()

    def __init__(self, parent: QWidget | None = None, *, portable: bool = False) -> None:
        flags = Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint
        if not portable:
            flags |= Qt.WindowType.WindowDoesNotAcceptFocus
        super().__init__(parent, flags)
        self.setObjectName("remoteToolbar")
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self.setWindowTitle(tr("设备操作"))
        self.setAccessibleName(tr("设备操作"))
        self._available: bool | None = None
        self._disposed = False
        self._collapsed = False
        self._portable = portable
        self._positioning_popup = False
        self._popup_measurement: tuple | None = None
        self._popup_measured_size = QSize()
        self._popup_screen: QScreen | None = None
        self._screen_signal_connected = False
        self._watching_application = False
        self._target_label = tr("当前投屏设备")
        self._commands: dict[str, tuple[_Command, QToolButton | QPushButton]] = {}
        self._rail = QWidget(self) if portable else self
        if portable:
            outer = QHBoxLayout(self)
            outer.setContentsMargins(0, 0, 0, 0)
            outer.setSpacing(8)
            outer.setSizeConstraint(QLayout.SizeConstraint.SetFixedSize)
            outer.addWidget(self._rail, 0, Qt.AlignmentFlag.AlignTop)
        layout = QVBoxLayout(self._rail)
        self._indicator = _DragHandle("•", self._rail) if portable else QLabel("•", self)
        configure_remote_rail(layout, self._indicator)
        if portable:
            self._indicator.setCursor(Qt.CursorShape.OpenHandCursor)
            self._indicator.setToolTip(self._target_label)
            self._indicator.setAccessibleName(tr("设备操作"))
        self._common_buttons = []
        for command in _COMMON:
            button = self._make_button(command, self._rail, compact=True)
            self._common_buttons.append(button)
            layout.addWidget(button)
        self._more_button = QToolButton(self._rail)
        self._more_button.setObjectName("remoteToolbarMore")
        self._more_button.setCheckable(True)
        self._more_button.setIconSize(QSize(16, 16))
        self._more_button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._more_button.clicked.connect(self._toggle_popup)
        layout.addWidget(self._more_button)
        self._collapse_button = QToolButton(self._rail)
        self._collapse_button.setObjectName("remoteToolbarCollapse")
        self._collapse_button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._collapse_button.setIconSize(QSize(16, 16))
        self._collapse_button.clicked.connect(self._toggle_collapsed)
        layout.addWidget(self._collapse_button)

        self._popup = _MorePopup(self, embedded=portable)
        if portable:
            outer.addWidget(self._popup, 0, Qt.AlignmentFlag.AlignTop)
            # 嵌入面板不能随父窗口首次显示而自动打开。
            self._popup.hide()
        self._popup.dismissed.connect(self._popup_dismissed)
        popup_layout = QVBoxLayout(self._popup)
        popup_layout.setContentsMargins(14, 12, 14, 12)
        popup_layout.setSpacing(10)
        header = QHBoxLayout()
        title = QLabel(tr("更多操作"), self._popup)
        title.setObjectName("remoteToolbarHeading")
        header.addWidget(title)
        header.addStretch()
        close_button = QToolButton(self._popup)
        close_button.setIcon(get_themed_icon("x.svg"))
        close_button.setToolTip(tr("关闭更多操作"))
        close_button.setAccessibleName(tr("关闭更多操作"))
        close_button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        close_button.clicked.connect(self.dismiss_popup)
        header.addWidget(close_button)
        popup_layout.addLayout(header)
        self._target = QLabel(self._target_label, self._popup)
        self._target.setObjectName("remoteToolbarTarget")
        self._target.setTextFormat(Qt.TextFormat.PlainText)
        self._target.setWordWrap(True)
        popup_layout.addWidget(self._target)
        scroll = use_smooth_scroll(QScrollArea(self._popup))
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._popup_content = QWidget(scroll)
        content_layout = QVBoxLayout(self._popup_content)
        content_layout.setContentsMargins(0, 0, 0, 0)
        content_layout.setSpacing(10)
        # 滚动内容保留全部分组的自然下限；可用高度不足时滚动，不压缩操作行。
        content_layout.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
        self._group_grids: list[QGridLayout] = []
        for heading, commands in _MORE_GROUPS:
            label = QLabel(tr(heading), self._popup_content)
            label.setObjectName("remoteToolbarGroup")
            content_layout.addWidget(label)
            grid = QGridLayout()
            grid.setContentsMargins(0, 0, 0, 0)
            grid.setSpacing(6)
            for index, command in enumerate(commands):
                grid.addWidget(
                    self._make_button(command, self._popup_content), index // 2, index % 2,
                )
            grid.setColumnStretch(0, 1)
            grid.setColumnStretch(1, 1)
            self._group_grids.append(grid)
            content_layout.addLayout(grid)
        content_layout.addStretch()
        scroll.setWidget(self._popup_content)
        self._popup_scroll = scroll
        popup_layout.addWidget(scroll, 1)
        if not portable:
            # Qt 的 Tool 会共享主窗口激活状态；ClickFocus 会对不接收焦点的工具窗
            # 发起 requestActivate。附着控件只保留原有 Tab 导航，鼠标操作不转移焦点。
            for widget in self.findChildren(QWidget):
                policy = widget.focusPolicy()
                if policy & Qt.FocusPolicy.ClickFocus:
                    widget.setFocusPolicy(
                        Qt.FocusPolicy.TabFocus if policy & Qt.FocusPolicy.TabFocus
                        else Qt.FocusPolicy.NoFocus,
                    )
        self._button_focus_filter = _ButtonFocusFilter(self)
        for button in self.findChildren(QAbstractButton):
            button.installEventFilter(self._button_focus_filter)

        self._material = RemoteToolbarMaterial(
            self, self._popup, parent.window() if parent is not None else None,
        )
        self._material.changed.connect(self._refresh_style)

        BaseStyles.theme_changed.connect(self._refresh_style)
        BaseStyles.accent_color_changed.connect(self._refresh_style)
        BaseStyles.fonts_changed.connect(self._refresh_style)
        self._refresh_style()
        self.set_available(False)
        self.adjustSize()

    @property
    def collapsed(self) -> bool:
        """返回用户选择的收起状态，不随暂时隐藏或目标可用性变化。"""
        return self._collapsed

    @property
    def popup_window(self) -> QWidget:
        """返回同属此会话的更多面板；附着模式下它是可设置原生归属的工具窗。"""
        return self._popup

    def set_target_label(self, text: str) -> None:
        """显示调用方已脱敏的友好设备名；不接受 HTML，也不据此解析设备目标。"""
        if self._disposed:
            return
        self._target_label = " ".join(str(text).split())[:80] or tr("当前投屏设备")
        self._target.setText(self._target_label)
        self._target.setToolTip(self._target_label)
        if self._portable:
            self._indicator.setToolTip(self._target_label)
            self._indicator.setAccessibleDescription(self._target_label)
        self.setAccessibleDescription(self._target_label)
        self._refresh_tooltips()
        if self._popup.isVisible():
            self._position_popup()

    def set_available(self, available: bool) -> None:
        """关闭操作准入时同时收起面板；收起按钮仍可用于管理侧栏外观。"""
        current = bool(available) and not self._disposed
        if self._available == current:
            return
        self._available = current
        for _command, button in self._commands.values():
            button.setEnabled(self._available)
        self._more_button.setEnabled(self._available)
        if not self._available:
            self.dismiss_popup()
        self._refresh_tooltips()

    @Slot()
    def dismiss_popup(self) -> None:
        """只关闭本侧栏的更多面板，不改变会话、目标或侧栏收起状态。"""
        self._popup.hide()
        self._popup_dismissed()

    def dispose(self) -> None:
        """停止信号准入并断开全局样式订阅；QObject 的销毁仍由宿主负责。"""
        if self._disposed:
            return
        self._disposed = True
        self._material.dispose()
        self.set_available(False)
        self.hide()
        BaseStyles.theme_changed.disconnect(self._refresh_style)
        BaseStyles.accent_color_changed.disconnect(self._refresh_style)
        BaseStyles.fonts_changed.disconnect(self._refresh_style)
        self._bind_popup_screen(None)

    def isMicaEffectEnabled(self) -> bool:
        """只暴露侧栏已生效的原生材质，不把主窗口的请求值当作生效状态。"""
        material = getattr(self, "_material", None)
        return bool(material is not None and material.is_active(self))

    def _make_button(
        self, command: _Command, parent: QWidget, *, compact: bool = False,
    ) -> QToolButton | QPushButton:
        if command.code == "POWER":
            button = _PowerButton(parent)
            button.long_pressed.connect(lambda: self._request(
                _Command("电源", "power_long_press", "power.svg", False),
            ))
        else:
            button = QToolButton(parent) if compact else QPushButton(tr(command.label), parent)
        button.setObjectName(f"remoteToolbarCommand_{command.code}")
        button.setProperty("remoteKey" if command.is_key else "remoteAction", command.code)
        button.setAccessibleName(tr(command.label))
        button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.setIconSize(QSize(16, 16))
        if not compact:
            button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        button.clicked.connect(lambda _checked=False, item=command: self._request(item))
        self._commands[command.code] = (command, button)
        return button

    def _request(self, command: _Command) -> None:
        if self._disposed or not self._available:
            return
        # 保留面板供连续操作；下游可能同步释放侧栏，发出信号后不再访问控件。
        if command.is_key:
            self.key_requested.emit(command.code)
        else:
            self.action_requested.emit(command.code)

    def _refresh_tooltips(self) -> None:
        for command, button in self._commands.values():
            tooltip = tr("{action}（作用于{target}）").format(
                action=tr(command.label), target=self._target_label,
            ) if self._available else tr("当前投屏设备不可用")
            if command.code == "POWER" and self._available:
                tooltip += "\n" + tr("点按切换屏幕开关；按住 0.6 秒触发长按")
            button.setToolTip(tooltip)
            button.setAccessibleDescription(tooltip)

    @Slot()
    def _toggle_popup(self) -> None:
        if self._disposed or not self._available or self._collapsed:
            self.dismiss_popup()
            return
        if self._popup.isVisible():
            self.dismiss_popup()
            return
        self._position_popup()
        app = QApplication.instance()
        if app is not None and not self._watching_application:
            app.installEventFilter(self)
            self._watching_application = True
        self._popup.show()
        if self._portable:
            self._refresh_portable_geometry()
        self._sync_more_button()

    def _sync_more_button(self) -> None:
        opened = self._popup.isVisible()
        self._more_button.setChecked(opened)
        self._more_button.setIcon(
            get_themed_icon("x.svg") if opened else FluentIcon.MORE.qicon(),
        )
        text = tr("关闭更多操作" if opened else "更多设备操作")
        self._more_button.setToolTip(text)
        self._more_button.setAccessibleName(text)
        self._more_button.setAccessibleDescription(text)

    @Slot()
    def _popup_dismissed(self) -> None:
        self._sync_more_button()
        app = QApplication.instance()
        if app is not None and self._watching_application:
            app.removeEventFilter(self)
            self._watching_application = False
        if self._portable:
            self._refresh_portable_geometry()

    @Slot()
    def _toggle_collapsed(self) -> None:
        if self._disposed:
            return
        self.dismiss_popup()
        self._collapsed = not self._collapsed
        self._indicator.setVisible(self._portable or not self._collapsed)
        for widget in (*self._common_buttons, self._more_button):
            widget.setVisible(not self._collapsed)
        self._refresh_control_metrics()
        self._update_collapse_label()
        if self._portable:
            self._refresh_portable_geometry()
        self.adjustSize()
        self.layout_changed.emit()

    def _update_collapse_label(self) -> None:
        self._collapse_button.setIcon(ResourceIcon(
            "caret-double-down.svg" if self._collapsed else "caret-double-up.svg",
        ).qicon())
        text = tr("展开侧栏" if self._collapsed else "收起侧栏")
        self._collapse_button.setToolTip(text)
        self._collapse_button.setAccessibleName(text)

    def _position_popup(self) -> None:
        if self._positioning_popup:
            return
        self._positioning_popup = True
        try:
            screen = self.screen()
            bounds = screen.availableGeometry()
            signature = (
                screen, bounds.getRect(), self.devicePixelRatioF(),
                self._popup_content.font().toString(),
                self._rail.width() if self._portable else 0,
            )
            if signature != self._popup_measurement:
                hint = self._popup_content.sizeHint()
                width_limit = (
                    max(120, bounds.width() - self._rail.width() - 24)
                    if self._portable else bounds.width()
                )
                self._popup_measured_size = QSize(
                    min(max(280, hint.width() + 48), width_limit),
                    max(120, min(hint.height() + 100, bounds.height() - 16)),
                )
                self._popup_measurement = signature
            size = self._popup_measured_size
            if self._portable:
                if self._popup.size() != size or self._popup.minimumSize() != size:
                    self._popup.setFixedSize(size)
                    self._refresh_portable_geometry()
                return
            frame = self.frameGeometry()
            if self._popup.size() != size:
                self._popup.resize(size)
            x = frame.right() + 9
            if x + size.width() > bounds.right() + 1:
                x = frame.left() - size.width() - 8
            x = max(bounds.left(), min(x, bounds.right() - size.width() + 1))
            y = max(bounds.top(), min(frame.top(), bounds.bottom() - self._popup.height() + 1))
            if self._popup.x() != x or self._popup.y() != y:
                self._popup.move(x, y)
        finally:
            self._positioning_popup = False

    def _bind_popup_screen(self, screen: QScreen | None) -> None:
        """显示器约束变化只使自然尺寸缓存失效，不在连续移动中重做度量。"""
        previous = self._popup_screen
        if previous is screen:
            return
        if previous is not None and isValid(previous):
            previous.availableGeometryChanged.disconnect(self._popup_constraints_changed)
            previous.logicalDotsPerInchChanged.disconnect(self._popup_constraints_changed)
        self._popup_screen = screen
        if screen is not None:
            screen.availableGeometryChanged.connect(self._popup_constraints_changed)
            screen.logicalDotsPerInchChanged.connect(self._popup_constraints_changed)
        self._popup_constraints_changed()

    @Slot()
    def _popup_constraints_changed(self) -> None:
        if self._disposed:
            return
        self._popup_measurement = None
        if self._popup.isVisible():
            self._position_popup()

    def _refresh_portable_geometry(self) -> None:
        """内嵌面板开合后恢复顶层自然尺寸，不依赖合成器的全局定位能力。"""
        layout = self.layout()
        assert layout is not None
        layout.invalidate()
        layout.activate()
        self.adjustSize()

    def _refresh_control_metrics(self) -> None:
        """沿用主窗口的字体安全高度；Qt 负责显示缩放，避免额外放大点击面。"""
        height = BaseStyles.control_height()
        for button in (*self._common_buttons, self._more_button):
            button.setFixedSize(height, height)
        self._collapse_button.setFixedSize(20 if self._collapsed else height, height)
        self._rail.setFixedWidth(32 if self._collapsed else height + RAIL_WIDTH_PADDING)
        for _command, button in self._commands.values():
            if isinstance(button, QPushButton):
                button.setFixedHeight(max(height, button.minimumSizeHint().height()))

    @Slot()
    def _refresh_style(self) -> None:
        if self._disposed:
            return
        self._popup_measurement = None
        foreground = BaseStyles.color("TEXT_PRIMARY")
        secondary = BaseStyles.color("TEXT_SECONDARY")
        background = BaseStyles.color("TOOLBAR_BG")
        # Windows 分层窗口把零 alpha 当作鼠标穿透区；1/255 让操作面命中且仍透出 DWM。
        # QSS 的数值 1 表示完全不透明，因此用 0.004 量化到 8 位 alpha 的最低非零值。
        mica_background = "rgba(0, 0, 0, 0.004)"
        toolbar_background = mica_background if self.isMicaEffectEnabled() else background
        popup_background = mica_background if self._popup.isMicaEffectEnabled() else background
        border = BaseStyles.color("BORDER_COLOR")
        accent = BaseStyles.color("BORDER_FOCUS")
        # 展开态轻染当前强调色；不借用固定蓝色的全局文本选区颜色。
        selection = QColor(accent)
        selection.setAlphaF(0.24 if BaseStyles.resolved_theme() == "Dark" else 0.18)
        selected = (
            f"rgba({selection.red()}, {selection.green()}, {selection.blue()}, {selection.alpha()})"
        )
        scroll_background = BaseStyles.color("SCROLLBAR_BG")
        style = remote_rail_style(toolbar_background) + f"""
        QFrame#remoteToolbarPopup {{
            background: {popup_background}; border: 1px solid {border}; border-radius: 10px;
        }}
        QLabel {{ color: {foreground}; background: transparent; border: none; }}
        QLabel#remoteToolbarTarget, QLabel#remoteToolbarGroup {{ color: {secondary}; }}
        QToolButton#remoteToolbarCollapse {{ padding: 0; }}
        QPushButton {{ text-align: left; padding: 4px 9px; border-color: {border}; }}
        QToolButton#remoteToolbarMore:checked {{ background: {selected}; }}
        QScrollArea, QScrollArea > QWidget > QWidget {{
            background: {popup_background}; border: none;
        }}
        QScrollBar:vertical {{ background: {scroll_background}; width: 8px;
            margin: 0; border: none; border-radius: 4px; }}
        QScrollBar::handle:vertical {{ min-height: 24px; border-radius: 4px; }}
        QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
            height: 0; border: none; background: transparent; }}
        QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{
            background: transparent; }}
        """
        self.setStyleSheet(style)
        self._popup.setStyleSheet(style)
        # setWidget 会开启内容自动填充；三层都让出背景才能显示实际 DWM 材质。
        for surface in (self._popup_scroll, self._popup_scroll.viewport(), self._popup_content):
            surface.setAutoFillBackground(False)
        apply_font_role(self, FontRole.UI)
        apply_font_role(self._popup, FontRole.UI)
        for command, button in self._commands.values():
            apply_font_role(button, FontRole.UI)
            button.setIcon(get_themed_icon(command.icon))
            button.ensurePolished()
            button.updateGeometry()
        apply_font_role(self._more_button, FontRole.UI)
        apply_font_role(self._collapse_button, FontRole.UI)
        self._refresh_control_metrics()
        # 首次显示或字号变化时，嵌套网格仍可能保留旧样式的尺寸缓存。
        # 在计算浮窗尺寸前同步自然下限，避免首帧把系统操作三行挤成图标高度。
        for grid in self._group_grids:
            grid.invalidate()
        content_layout = self._popup_content.layout()
        assert content_layout is not None
        content_layout.invalidate()
        content_layout.activate()
        # 轨道改宽会同步触发 resizeEvent；丢弃其在按钮尺寸更新途中产生的测量。
        self._popup_measurement = None
        self._sync_more_button()
        self._update_collapse_label()
        self.adjustSize()
        if self._popup.isVisible():
            self._position_popup()
        self.layout_changed.emit()

    def eventFilter(self, watched, event: QEvent) -> bool:
        if event.type() == QEvent.Type.MouseButtonPress and isinstance(watched, QWidget):
            # QWidget 的祖先判断止于顶层窗口；更多面板是独立 Tool，须单独认领。
            # 否则内部按下会提前隐藏弹层，原生释放事件无法再交回原按钮。
            if watched.window() not in (self, self._popup):
                self.dismiss_popup()
        elif event.type() == QEvent.Type.ApplicationDeactivate:
            self.dismiss_popup()
        return super().eventFilter(watched, event)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if self._portable and event.key() == Qt.Key.Key_Escape and self._popup.isVisible():
            self.dismiss_popup()
            event.accept()
            return
        super().keyPressEvent(event)

    def hideEvent(self, event: QHideEvent) -> None:
        self.dismiss_popup()
        super().hideEvent(event)

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        handle = self.windowHandle()
        if handle is not None and not self._disposed:
            if not self._screen_signal_connected:
                handle.screenChanged.connect(self._bind_popup_screen)
                self._screen_signal_connected = True
            self._bind_popup_screen(handle.screen())

    def changeEvent(self, event: QEvent) -> None:
        if event.type() == QEvent.Type.WindowStateChange and self.isMinimized():
            self.dismiss_popup()
        super().changeEvent(event)

    def moveEvent(self, event: QMoveEvent) -> None:
        if self._popup.isVisible():
            self._position_popup()
        super().moveEvent(event)

    def resizeEvent(self, event: QResizeEvent) -> None:
        if self._popup.isVisible():
            self._position_popup()
        super().resizeEvent(event)

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._portable and not self._disposed:
            # 独立浮窗关闭后没有原生镜像窗口可重新附着，保留窄条供用户恢复。
            if not self._collapsed:
                self._toggle_collapsed()
            event.ignore()
            return
        self.dismiss_popup()
        super().closeEvent(event)
