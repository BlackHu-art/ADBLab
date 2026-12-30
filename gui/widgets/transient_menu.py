"""隔离瞬态 RoundMenu 行对象与页面长期共享动作的生命周期。"""

from PySide6.QtCore import QEvent, QObject, Qt, Slot
from PySide6.QtGui import QAction, QHideEvent, QKeyEvent
from qfluentwidgets import CommandBar, RoundMenu
from qfluentwidgets.components.widgets.command_bar import CommandMenu
from shiboken6 import isValid


class TransientMenuFocusGuard(QObject):
    """在瞬态菜单或宿主析构开始前归还列表焦点，保留打开期间的键盘交互。"""

    def __init__(self, menu: RoundMenu) -> None:
        super().__init__(menu)
        self._menu = menu
        menu.installEventFilter(self)
        parent = menu.parent()
        if parent is not None:
            parent.destroyed.connect(menu.view.clearFocus)
            if parent.property("adblabKeyboardMenu"):
                menu.view.installEventFilter(self)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if (event.type() == QEvent.Type.KeyPress and isinstance(event, QKeyEvent)
                and watched is self._menu.view
                and event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space)):
            # Fluent 只连接 itemClicked。按键与鼠标共用同一准入和关闭路径，忽略长按重复。
            item = self._menu.view.currentItem()
            if (item is not None and item.flags() & Qt.ItemFlag.ItemIsEnabled
                    and self._menu.isVisible() and not event.isAutoRepeat()):
                self._menu.view.itemClicked.emit(item)
            return True
        if watched is self._menu and event.type() == QEvent.Type.DeferredDelete:
            # close 后仍可能有排队的焦点事件；此时列表和 viewport 过滤链尚未开始析构。
            self._menu.view.clearFocus()
        return super().eventFilter(watched, event)


class _CommandMenuGuard(TransientMenuFocusGuard):
    """命令栏每次打开都创建新菜单，但动作属于页面，不能跟着临时行一起销毁。"""

    def __init__(self, menu: CommandMenu, bar: CommandBar) -> None:
        super().__init__(menu)
        self._detached = False
        bar.destroyed.connect(self._detach_rows)

    @Slot()
    def _detach_rows(self) -> None:
        if self._detached:
            return
        self._detached = True
        # Fluent 在共享动作上存储单个行指针。关闭后立即解除旧行的同步，
        # 避免动作回调更改禁用状态或快速重开时写到另一份列表。
        for action in self._menu.menuActions():
            if not isValid(action):
                continue
            action.changed.disconnect(self._menu._onActionChanged)
            item = action.property("item")
            if item is not None and isValid(item) and item.listWidget() is self._menu.view:
                action.setProperty("item", None)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if watched is self._menu and event.type() in (QEvent.Type.Hide, QEvent.Type.DeferredDelete):
            self._detach_rows()
            if event.type() == QEvent.Type.Hide:
                self._menu.view.clearFocus()
                self._menu.deleteLater()
        return super().eventFilter(watched, event)


class WorkspaceCommandBar(CommandBar):
    """沿用 Fluent 的布局和共享动作，补齐非阻塞「更多」菜单的释放边界。"""

    def _visible_menus(self) -> list[CommandMenu]:
        direct = Qt.FindChildOption.FindDirectChildrenOnly
        return [m for m in self.findChildren(CommandMenu, options=direct) if m.isVisible()]

    def _showMoreActionsMenu(self) -> None:
        previous = self._visible_menus()
        for menu in previous:
            menu.close()
        # closedSignal 可以同步重开，旧菜单要到信号返回后才隐藏。
        if previous and any(menu not in previous for menu in self._visible_menus()):
            return
        super()._showMoreActionsMenu()
        for menu in self._visible_menus():
            if menu not in previous:
                _CommandMenuGuard(menu, self)

    def hideEvent(self, event: QHideEvent) -> None:
        # Qt.Popup 是独立窗口，切页隐藏命令栏时不会自动跟随。
        for menu in self._visible_menus():
            menu.close()
        super().hideEvent(event)


class MenuActionProxy(QAction):
    """菜单独占的动作投影；状态取自源动作，触发仍由源动作负责。

    RoundMenu 会在 QAction 上保存单个行指针。代理避免临时行覆盖源动作在其它
    菜单中的指针；源信号接收者均为本 QObject，菜单销毁时 Qt 自动断开连接。
    """

    def __init__(self, source: QAction, menu: RoundMenu) -> None:
        super().__init__(menu)
        self._source: QAction | None = source
        # 快捷键仅用于菜单展示，不能再注册一份源动作的应用级快捷键。
        self.setShortcutContext(Qt.ShortcutContext.WidgetShortcut)
        self._sync_source()
        source.changed.connect(self._sync_source)
        source.destroyed.connect(self._source_destroyed)
        self.triggered.connect(self._trigger_source)

    @Slot()
    def _sync_source(self) -> None:
        source = self._source
        if source is None:
            return
        self.setText(source.text())
        self.setIcon(source.icon())
        self.setToolTip(source.toolTip())
        self.setShortcut(source.shortcut())
        self.setData(source.data())
        self.setCheckable(source.isCheckable())
        self.setChecked(source.isChecked())
        self.setEnabled(source.isEnabled())
        self.setVisible(source.isVisible())

    @Slot()
    def _trigger_source(self) -> None:
        if self._source is not None:
            self._source.trigger()

    @Slot()
    def _source_destroyed(self) -> None:
        self._source = None
        self.setEnabled(False)


def add_shared_menu_action(menu: RoundMenu, source: QAction) -> MenuActionProxy:
    """加入菜单独占代理，保留源动作的父对象、行归属和唯一业务回调。"""
    proxy = MenuActionProxy(source, menu)
    menu.addAction(proxy)
    return proxy
