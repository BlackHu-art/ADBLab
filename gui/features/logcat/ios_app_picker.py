"""在日志筛选栏检索设备上的应用，选中后返回设备报告的可执行进程名。"""

from collections.abc import Sequence

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import QListWidgetItem, QVBoxLayout
from qfluentwidgets import BodyLabel, FlyoutViewBase, ListWidget, SearchLineEdit

from gui.i18n import tr
from gui.styles import BaseStyles
from gui.styles.fluent import use_smooth_scroll
from gui.styles.typography import FontRole
from services.devices.ios_apps import IOSApp


class IOSAppPicker(FlyoutViewBase):
    """显示 App 名称与标识，始终用元数据中的可执行文件名提交日志条件。"""

    chosen = Signal(str)
    dismissed = Signal()

    def __init__(self, apps: Sequence[IOSApp], *, width: int, height: int):
        super().__init__()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        self.search = SearchLineEdit(self)
        self.search.setPlaceholderText(tr("搜索应用名称、标识或进程名"))
        self.search.setAccessibleName(tr("搜索应用"))
        self.list = use_smooth_scroll(ListWidget(self))
        self.list.setAccessibleName(tr("选择应用"))
        self.empty = BodyLabel(tr("没有匹配的应用"), self)
        for control in (self.search, self.list, self.empty):
            control.setFont(BaseStyles.font_for_role(FontRole.UI))
            layout.addWidget(control)
        layout.setStretch(1, 1)
        self.setFixedSize(width, height)
        self._rows = []
        for app in apps:
            item = QListWidgetItem(f"{app.name} · {app.bundle_id}", self.list)
            item.setData(Qt.ItemDataRole.UserRole, app.executable)
            item.setToolTip(f"{app.name}\n{app.bundle_id}\n{app.executable}")
            self._rows.append((item, item.toolTip().casefold()))
        self.search.textChanged.connect(self._filter)
        self.search.returnPressed.connect(self._choose_current)
        self.list.itemClicked.connect(self._choose_item)
        self.list.itemActivated.connect(self._choose_item)
        escape = QShortcut(QKeySequence(Qt.Key.Key_Escape), self)
        escape.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        escape.activated.connect(self.dismissed)
        self._filter("")

    def _filter(self, text: str) -> None:
        keyword = text.casefold().strip()
        first = None
        for item, searchable in self._rows:
            visible = keyword in searchable
            item.setHidden(not visible)
            if first is None and visible:
                first = item
        self.list.setCurrentItem(first)
        self.empty.setVisible(first is None)
        self.list.setVisible(first is not None)

    def _choose_current(self) -> None:
        self._choose_item(self.list.currentItem())

    def _choose_item(self, item: QListWidgetItem | None) -> None:
        if item is not None and not item.isHidden():
            self.chosen.emit(item.data(Qt.ItemDataRole.UserRole))
