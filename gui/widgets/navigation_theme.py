"""在主导航中提供不参与页面选择的主题按钮。"""

from PySide6.QtCore import Qt
from qfluentwidgets import FluentIcon, NavigationPushButton

from gui.i18n import tr
from gui.styles import BaseStyles, FontRole


class NavigationThemeToggle(NavigationPushButton):
    """展开时显示图标与目标主题名称，收起时保留图标和相同的键盘操作。"""

    def __init__(self, parent=None) -> None:
        super().__init__(FluentIcon.QUIET_HOURS, tr("深色"), False, parent)
        self.setObjectName("navigationThemeToggle")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        BaseStyles.ui_font_changed.connect(self._refresh_font)
        self._refresh_font()
        self.sync_theme()

    def sync_theme(self) -> None:
        """刷新显示状态，不把系统或设置页的主题通知再次当作用户操作。"""

        dark = BaseStyles.resolved_theme() == "Dark"
        self.setIcon(FluentIcon.BRIGHTNESS if dark else FluentIcon.QUIET_HOURS)
        target = tr("浅色") if dark else tr("深色")
        self.setText(target)
        action = tr("切换到{theme}主题").format(theme=target)
        self.setToolTip(action)
        self.setAccessibleName(action)

    def _refresh_font(self, *_args) -> None:
        self.setFont(BaseStyles.font_for_role(FontRole.UI))

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            super().mousePressEvent(event)
        else:
            event.ignore()

    def mouseReleaseEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton:
            event.ignore()
            return
        activate = self.isPressed and self.rect().contains(event.position().toPoint())
        self.isPressed = False
        self.update()
        if activate:
            self.click()
        event.accept()

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Space, Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if not event.isAutoRepeat():
                self.click()
            event.accept()
            return
        super().keyPressEvent(event)
