"""截图操作单列。复用 Fluent 的按钮、键盘语义和共享动作菜单。"""

from PySide6.QtCore import QEvent, QSize, Qt
from PySide6.QtWidgets import QFrame, QSizePolicy, QWidget

from gui.styles import BaseStyles
from gui.widgets.transient_menu import WorkspaceCommandBar


class ScreenshotCommandBar(WorkspaceCommandBar):
    """按可用高度收纳图片命令，借用的原设备控件始终在最上方。"""

    def __init__(self, parent):
        self._tools: QWidget | None = None
        self._ready = False
        super().__init__(parent)
        self.setProperty("adblabKeyboardMenu", True)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Expanding)
        self.setMenuDropDown(False)
        self._line = QFrame(self)
        self._line.setFixedSize(24, 1)
        self._line.hide()

    def apply_metrics(self) -> None:
        """Fluent 添加按钮时锁高，构造完成后由竖向布局重新分配。"""
        self._ready = True
        self.setMaximumHeight(16_777_215)
        self._line.setStyleSheet(f"background: {BaseStyles.color('BORDER_COLOR')}; border: none;")
        for button in (*self.commandButtons, self.moreButton):
            button.setFixedSize(38, 36)
            button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.updateGeometry()

    def set_device_tools(self, tools: QWidget | None) -> None:
        """宿主负责回收原工具组，命令栏不重连设备信号。"""
        self._tools = tools
        if tools is not None:
            tools.setParent(self)
            tools.show()
            previous = tools.previousInFocusChain()
            for widget in (*tools.findChildren(QWidget), *self.commandButtons, self.moreButton):
                if widget.focusPolicy() & Qt.FocusPolicy.TabFocus:
                    if previous is not None and previous is not widget:
                        QWidget.setTabOrder(previous, widget)
                    previous = widget
        self.updateGeometry()

    def event(self, event):
        if self._ready and event.type() == QEvent.Type.LayoutRequest:
            self.updateGeometry()
        return super().event(event)

    def minimumSizeHint(self) -> QSize:
        return QSize(46, 40)

    def updateGeometry(self):
        if not self._ready:
            return
        tools = self._tools
        width, top = 46, 0
        if tools is not None:
            minimum = tools.minimumSizeHint().expandedTo(tools.minimumSize())
            width = max(width, minimum.width())
            h = max(minimum.height(), tools.sizeHint().height())
            tools.setGeometry(0, 0, width, h)
            top = tools.height() + 16
            self._line.move((width - self._line.width()) // 2, tools.height() + 7)
        self._line.setVisible(tools is not None)
        self.setFixedWidth(width)
        self.setMinimumHeight(top + self.moreButton.height() + 4)

        # 保留“更多”和录屏停止入口。优先收纳原始大小、信息、目录等低频操作。
        buttons = {
            action.objectName().removeprefix("screenshot_"): button
            for button in self.commandButtons
            if (action := button.action()) is not None
        }
        priority = ("add", "rotate", "zoom_in", "zoom_out", "fit", "copy", "folder",
                    "actual", "info")
        space = self.height() - top - self.moreButton.height() - 4
        visible = set()
        for name in priority:
            button = buttons.get(name)
            if button is None:
                continue
            space -= button.height() + 4
            if space < 0:
                break
            visible.add(name)
        # 原生 CommandMenu 按 _hiddenWidgets 查找原 Action，自动跟随启用和勾选状态。
        self._hiddenWidgets.clear()
        y = top
        bottom = self.height() - self.moreButton.height() - 2
        for name, button in buttons.items():
            if name not in visible:
                if button.hasFocus():
                    self.moreButton.setFocus(Qt.FocusReason.OtherFocusReason)
                button.hide()
                self._hiddenWidgets.append(button)
                continue
            if name == "copy":
                y = bottom - sum(buttons[key].height() + 4 for key in ("copy", "folder")
                                 if key in visible)
            button.move((width - button.width()) // 2, y)
            button.show()
            y += button.height() + 4
        self.moreButton.move((width - self.moreButton.width()) // 2, bottom)
        self.moreButton.show()
        QWidget.updateGeometry(self)
