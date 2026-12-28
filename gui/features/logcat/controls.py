"""日志阅读开关的局部绘制，动作与溢出菜单仍由 Fluent 命令栏管理。"""

from PySide6.QtCore import Qt
from PySide6.QtGui import QIcon, QPainter
from PySide6.QtWidgets import QStyle, QStyleOptionToolButton, QStylePainter
from qfluentwidgets.components.widgets.command_bar import CommandButton

from gui.widgets.transient_menu import WorkspaceCommandBar


class _ReadingButtonStyleOption(QStyleOptionToolButton):
    """补全当前 PySide6 类型存根遗漏的样式选项公开字段。"""

    state: QStyle.StateFlag
    text: str
    icon: QIcon


class LogcatReadingButton(CommandButton):
    """阅读状态由动作图标颜色表示，交互底色沿用普通工具按钮。"""

    def paintEvent(self, event) -> None:
        option = _ReadingButtonStyleOption()
        self.initStyleOption(option)
        # 选中状态只体现在图标上，避免原生 Toggle 同时反转文字和整块背景。
        option.state &= ~QStyle.StateFlag.State_On
        option.text = ""
        option.icon = QIcon()
        painter = QStylePainter(self)
        painter.drawComplexControl(QStyle.ComplexControl.CC_ToolButton, option)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        if not self.isEnabled():
            painter.setOpacity(.43)
        elif self.isPressed:
            painter.setOpacity(.63)
        # 动作提前缓存好普通或强调色图标，重绘不解析 SVG，也与溢出菜单共享状态。
        icon_size = self.iconSize()
        action = self.action()
        if action is not None:
            action.icon().paint(
                painter, QStyle.alignedRect(self.layoutDirection(), Qt.AlignmentFlag.AlignCenter,
                                            icon_size, self.rect()),
                Qt.AlignmentFlag.AlignCenter, QIcon.Mode.Normal, QIcon.State.Off,
            )
        painter.end()


class LogcatCommandBar(WorkspaceCommandBar):
    """阅读开关使用自定义绘制，沿用 QAction 同步和 Fluent 溢出菜单。"""

    full_command_width = 0

    def resizeEvent(self, event) -> None:
        """整行放得下时按钮左对齐且高度不变，无需反复隐藏、测量和移动。"""
        old, new = event.oldSize(), event.size()
        if (self.full_command_width and old.height() == new.height()
                and min(old.width(), new.width()) >= self.full_command_width):
            return
        super().resizeEvent(event)

    def _createButton(self, action):
        if not action.isCheckable():
            return super()._createButton(action)
        button = LogcatReadingButton(self)
        button.setAction(action)
        button.setToolButtonStyle(self.toolButtonStyle())
        button.setTight(self.isButtonTight())
        button.setIconSize(self.iconSize())
        button.setFont(self.font())
        return button
