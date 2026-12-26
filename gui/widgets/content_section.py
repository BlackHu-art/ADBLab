"""提供与页面背景融合的 Fluent 内容分区，保留原生卡片的布局接口。"""

from PySide6.QtCore import QChildEvent, QEvent, Qt
from PySide6.QtWidgets import QAbstractButton, QBoxLayout, QSizePolicy, QWidget
from qfluentwidgets import HeaderCardWidget

from gui.i18n import tr


class ContentSection(HeaderCardWidget):
    """通过标题与留白区分内容，不为结构容器绘制卡片底板和边框。"""

    def __init__(self, title: str, parent: QWidget | None = None) -> None:
        # 上游标题重载会再次调用 self.__init__，子类需走父对象重载后单独设置标题。
        super().__init__(parent)
        self.setTitle(tr(title))
        self.separator.hide()
        self.headerLayout.setContentsMargins(0, 0, 0, 0)
        self.headerView.installEventFilter(self)
        # 开放分区无需传统卡片的固定页头留白，标题换行和操作按钮共同决定自然高度。
        self.headerView.setMinimumHeight(0)
        self.headerView.setMaximumHeight(16_777_215)
        self.headerView.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        self.vBoxLayout.setStretchFactor(self.view, 1)
        self.headerLabel.setWordWrap(True)
        self.viewLayout.setDirection(QBoxLayout.Direction.TopToBottom)
        self.viewLayout.setContentsMargins(0, 8, 0, 12)
        self.viewLayout.setSpacing(8)

    def eventFilter(self, watched, event) -> bool:
        if (event.type() == QEvent.Type.ChildPolished and isinstance(event, QChildEvent)
                and watched is self.headerView):
            # 页头操作由各页面后加。原生按钮的布局内缩会被换行标题重复计入页头高度。
            child = event.child()
            if isinstance(child, QAbstractButton):
                child.setAttribute(Qt.WidgetAttribute.WA_LayoutUsesWidgetRect)
        return super().eventFilter(watched, event)

    def paintEvent(self, event) -> None:
        """只绕过结构卡片自绘，子控件继续使用自身的主题背景与交互边界。"""

        QWidget.paintEvent(self, event)
