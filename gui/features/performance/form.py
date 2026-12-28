"""提供 MobilePerf 配置表单构建、控件交互与数字输入校验。"""

from __future__ import annotations

from collections.abc import Sequence

from PySide6.QtCore import QEvent, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QFont, QPainter, QPaintEvent, QPalette, QTextLayout
from PySide6.QtWidgets import (
    QAbstractButton,
    QAbstractScrollArea,
    QBoxLayout,
    QButtonGroup,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLayout,
    QLineEdit,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QStyle,
    QStyleOptionButton,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    BodyLabel,
    CheckBox,
    HeaderCardWidget,
    InfoBadge,
    LineEdit,
    PlainTextEdit,
    PrimaryPushButton,
    PushButton,
    SmoothScrollArea,
    TogglePushButton,
)

from gui.dialogs.fluent_dialog import FluentMessageBox
from gui.i18n import tr
from gui.styles.fluent import apply_label_role, configure_button, use_smooth_scroll
from gui.styles.icon_loader import get_fluent_icon, get_themed_icon
from gui.styles.tokens import WORKSPACE_INSET
from gui.styles.typography import FontRole
from gui.widgets.collapsible_tools import ContentReveal
from gui.widgets.content_section import ContentSection
from gui.widgets.performance_progress import PerformanceProgress
from gui.widgets.preset_spin_box import StrictIntComboBox, StrictIntLineEdit
from services.performance.config import MobilePerfMonkeyConfig


class _PerformanceGrid(QWidget):
    """随可用宽度与字体重排现有字段，保持编辑器身份和键盘焦点。"""

    def __init__(
        self, widgets: Sequence[QWidget], *, columns: int = 3,
        minimum_cell_text: str = "", parent=None,
    ):
        super().__init__(parent)
        self._widgets = widgets
        self._maximum_columns = columns
        self._minimum_cell_text = minimum_cell_text
        self._columns = 0
        self._grid = QGridLayout(self)
        self._grid.setContentsMargins(0, 0, 0, 0)
        self._grid.setSpacing(8)
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self._reflow()

    def _reflow(self) -> None:
        if not hasattr(self, "_grid"):
            return
        fields = [widget for widget in self._widgets if isinstance(widget, _PerformanceField)]
        # 按单行原文估算列宽，避免窄窗折行后的 sizeHint 锁住下一轮宽窗布局。
        label_width = max((field.label_text_width() for field in fields), default=0)
        for field in fields:
            field.set_label_width(label_width)
        cell_width = max(
            176, self.fontMetrics().horizontalAdvance("0" * 12),
            self.fontMetrics().horizontalAdvance(self._minimum_cell_text),
        )
        unit_rows = (
            row for widget in self._widgets
            for row in widget.findChildren(_PerformanceRow)
            if row._keep_inline
        )
        cell_width = max([
            cell_width, *(row.minimumSizeHint().width() for row in unit_rows),
            *(field.inline_minimum_width() for field in fields),
            *(flag.sizeHint().width() for flag in self._widgets if isinstance(flag, CheckBox)),
        ])
        gap = self._grid.horizontalSpacing()
        columns = max(1, min(self._maximum_columns, (self.width() + gap) // (cell_width + gap)))
        # 网格刚缩为单列时，子项还保留旧列宽。先按本轮列宽选择同行或换行，避免
        # 展开区用上一帧的双行高度预留空间，下一帧又把滚动位置拉回。
        width = (self.width() - (columns - 1) * gap) // columns
        for field in fields:
            field.arrange_for_width(width)
        if columns != self._columns:
            while self._grid.count():
                self._grid.takeAt(0)
            for column in range(self._maximum_columns):
                self._grid.setColumnStretch(column, 1 if column < columns else 0)
            for index, widget in enumerate(self._widgets):
                self._grid.addWidget(
                    widget, index // columns, index % columns, Qt.AlignmentFlag.AlignTop
                )
            self._columns = columns
            self.updateGeometry()
        # 字体同步或隐藏区展开会改变字段行高；即使列数未变也要向外传递高度下限。
        height = self._grid.minimumSize().height()
        if self.minimumHeight() != height:
            self.setMinimumHeight(height)
            if (parent := self.parentWidget()) is not None:
                if layout := parent.layout():
                    layout.invalidate()
                parent.updateGeometry()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # 父滚动区或内容展开只改高度时保留横向计划；内容及字体仍由各自事件刷新。
        if event.size().width() != event.oldSize().width():
            self._reflow()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.FontChange:
            self._columns = 0
            self._reflow()

    def event(self, event):
        result = super().event(event)
        if event.type() == QEvent.Type.LayoutRequest:
            self._reflow()
        return result

    def minimumSizeHint(self) -> QSize:
        return QSize(0, super().minimumSizeHint().height())


class _PerformanceRow(QWidget):
    """字段与动作按自然尺寸并排，空间不足时移至下一行。"""

    def __init__(self, widgets: tuple[QWidget, ...], *, keep_inline: bool = False):
        super().__init__()
        self._widgets = widgets
        self._keep_inline = keep_inline
        self._box = QBoxLayout(QBoxLayout.Direction.LeftToRight, self)
        self._box.setContentsMargins(0, 0, 0, 0)
        self._box.setSpacing(8)
        for index, widget in enumerate(widgets):
            self._box.addWidget(widget, 1 if index == 0 else 0)
        self.setMinimumWidth(0)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if event.size().width() != event.oldSize().width():
            self._reflow()

    def _reflow(self) -> None:
        if not hasattr(self, "_box") or self._keep_inline:
            return
        required = sum(
            max(widget.minimumWidth(), widget.sizeHint().width()) for widget in self._widgets
        )
        required += self._box.spacing() * (len(self._widgets) - 1)
        self._box.setDirection(
            QBoxLayout.Direction.TopToBottom
            if self.width() < required
            else QBoxLayout.Direction.LeftToRight
        )

    def event(self, event):
        result = super().event(event)
        if event.type() in (QEvent.Type.LayoutRequest, QEvent.Type.FontChange):
            self._reflow()
        return result

    def minimumSizeHint(self) -> QSize:
        size = super().minimumSizeHint()
        if self._keep_inline:
            return size
        # 输入框可横向收缩，换到下一行的操作按钮仍须容纳完整图标和文字。
        button_width = max(
            (btn.sizeHint().width() for btn in self._widgets if isinstance(btn, PushButton)),
            default=0,
        )
        return QSize(button_width, size.height())


class _PerformanceField(QWidget):
    """标签与选项优先同行，独占一行仍放不下标签时才允许文字换行。"""

    def __init__(self, label: BodyLabel, field: QWidget):
        super().__init__()
        self.label, self.field = label, field
        self._label_width = 0
        self._box = QBoxLayout(QBoxLayout.Direction.LeftToRight, self)
        self._box.setContentsMargins(0, 0, 0, 0)
        self._box.setSpacing(8)
        self._box.addWidget(label)
        self._box.addWidget(field, 1)

    def label_text_width(self) -> int:
        return self.label.fontMetrics().size(Qt.TextFlag.TextSingleLine, self.label.text()).width()

    def set_label_width(self, width: int) -> None:
        if self._label_width != width:
            self._label_width = width
            self.arrange_for_width(self.width())

    def _field_minimum_width(self) -> int:
        return max(96, self.field.minimumWidth(), self.field.minimumSizeHint().width())

    def inline_minimum_width(self) -> int:
        return (
            max(self._label_width, self.label_text_width())
            + self._box.spacing() + self._field_minimum_width()
        )

    def arrange_for_width(self, width: int) -> None:
        if not hasattr(self, "_box"):
            return
        inline = width >= self.inline_minimum_width()
        wrap = not inline and width < self.label_text_width()
        minimum = self._label_width if inline else 0
        if self.label.minimumWidth() != minimum:
            self.label.setMinimumWidth(minimum)
        if self.label.wordWrap() != wrap:
            self.label.setWordWrap(wrap)
        height = self.label.heightForWidth(width) if wrap else 0
        if self.label.minimumHeight() != height:
            self.label.setMinimumHeight(height)
        self._box.setDirection(
            QBoxLayout.Direction.LeftToRight if inline else QBoxLayout.Direction.TopToBottom
        )

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if event.size().width() != event.oldSize().width():
            self.arrange_for_width(event.size().width())

    def event(self, event):
        result = super().event(event)
        if event.type() in (QEvent.Type.LayoutRequest, QEvent.Type.FontChange):
            self.arrange_for_width(self.width())
        return result

    def minimumSizeHint(self) -> QSize:
        return QSize(self._field_minimum_width(), super().minimumSizeHint().height())


class _PerformanceMonkeyCheck(CheckBox):
    """保留原生复选框的点击与键盘操作，窄窗只折行显示文字。"""

    def __init__(self, text: str):
        super().__init__(text)
        self._title = text
        self.setAccessibleName(text)

    def _fit_title(self) -> None:
        if not hasattr(self, "_title"):
            return
        option = QStyleOptionButton()
        self.initStyleOption(option)
        available = self.style().subElementRect(
            QStyle.SubElement.SE_CheckBoxContents, option, self,
        ).width()
        if available <= 0:
            return
        # Qt 的分行位置以 UTF-16 代码单元计，按相同单位截取以保留完整译文。
        data = self._title.encode("utf-16-le")
        lines = []
        layout = QTextLayout(self._title, self.font(), self)
        layout.beginLayout()
        while (line := layout.createLine()).isValid():
            line.setLineWidth(available)
            start = line.textStart() * 2
            part = data[start:start + line.textLength() * 2]
            lines.append(part.decode("utf-16-le").rstrip())
        layout.endLayout()
        text = "\n".join(lines)
        if self.text() != text:
            self.setText(text)
            self.setMinimumHeight(max(self.fontMetrics().height() + 10, self.sizeHint().height()))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if event.size().width() != event.oldSize().width():
            self._fit_title()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.FontChange:
            self._fit_title()


class _PerformanceResultBar(QWidget):
    """按标题、视图切换和两个操作的自然宽度一次确定结果栏布局。"""

    def __init__(self, title: QLabel, toggle: QWidget, result: QWidget, perfetto: QWidget):
        super().__init__()
        # 窄窗由布局分行。若标题还按旧宽度自动折行，就会挤压下方按钮。
        title.setWordWrap(False)
        self._widgets = (title, toggle, result, perfetto)
        horizontal = QBoxLayout.Direction.LeftToRight
        self._box = QBoxLayout(horizontal, self)
        self._box.setContentsMargins(0, 0, 0, 0)
        self._box.setSpacing(8)
        self._view = QBoxLayout(horizontal)
        self._actions = QBoxLayout(horizontal)
        groups = ((self._view, title, toggle), (self._actions, result, perfetto))
        for group, first, second in groups:
            group.setSpacing(8)
            self._box.addLayout(group)
            group.addWidget(first)
            group.addWidget(second)
        self._view.addStretch(1)
        self.setMinimumWidth(0)
        self._reflow()

    def _reflow(self) -> None:
        if not hasattr(self, "_actions"):
            return
        # 只读取叶子控件。子布局的 sizeHint 取决于上一轮是否折行，不能用它判断本轮宽度。
        widths = [max(w.minimumWidth(), w.sizeHint().width()) for w in self._widgets]
        gap, width = self._box.spacing(), self.width()
        horizontal, vertical = QBoxLayout.Direction.LeftToRight, QBoxLayout.Direction.TopToBottom
        self._view.setDirection(horizontal if sum(widths[:2]) + gap <= width else vertical)
        self._actions.setDirection(horizontal if sum(widths[2:]) + gap <= width else vertical)
        inline = sum(widths) + 3 * gap <= width
        self._box.setDirection(horizontal if inline else vertical)
        self._box.setStretch(0, int(inline))
        height = self._box.minimumSize().height()
        if height != self.minimumHeight():
            self.setMinimumHeight(height)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if event.size().width() != event.oldSize().width():
            self._reflow()

    def event(self, event) -> bool:
        result = super().event(event)
        if event.type() in (QEvent.Type.LayoutRequest, QEvent.Type.FontChange):
            self._reflow()
        return result

    def minimumSizeHint(self) -> QSize:
        return QSize(0, super().minimumSizeHint().height())


class _PerformanceLogView(PlainTextEdit):
    """空提示使用界面字形，日志正文保持原生的等宽排版、选择和滚动。"""

    def __init__(self) -> None:
        super().__init__()
        self._hint_font = self.font()

    def set_hint_font(self, font: QFont) -> None:
        """复用页面解析好的界面字体族，提示字号仍跟随日志。"""
        self._hint_font = QFont(font)
        self._hint_font.setPointSizeF(self.font().pointSizeF())
        self.viewport().update()

    def paintEvent(self, event: QPaintEvent) -> None:
        if not self.document().isEmpty() or not self.placeholderText():
            super().paintEvent(event)
            return
        # 等宽字体常缺少中文。首次翻页才露出空日志时，避免在这一帧触发系统字形查找。
        # 提示仍保留在原控件上，不写入日志文档，也不遮挡鼠标和滚轮。
        margin = int(self.document().documentMargin())
        bounds = self.viewport().rect().adjusted(margin, margin, -margin, -margin)
        with QPainter(self.viewport()) as painter:
            painter.setFont(self._hint_font)
            painter.setPen(self.palette().color(QPalette.ColorRole.PlaceholderText))
            painter.drawText(
                bounds, Qt.AlignmentFlag.AlignTop | Qt.TextFlag.TextWordWrap,
                self.placeholderText(),
            )


class _PerformanceResultStack(QStackedWidget):
    """把当前结果视图的高度下限交给父布局，隐藏图表不参与日志测高。"""

    def sizeHint(self) -> QSize:
        return QSize(super().sizeHint().width(), self.minimumHeight())

    def minimumSizeHint(self) -> QSize:
        return QSize(0, self.minimumHeight())


class _PerformanceViewToggle(QWidget):
    """日志与图表使用标准互斥按钮组，选择状态与结果栈双向同步。"""

    currentItemChanged = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.items: dict[str, TogglePushButton] = {}
        self._current_route_key: str | None = None
        self._group = QButtonGroup(self)
        self._group.setExclusive(True)
        self._group.buttonToggled.connect(self._on_toggled)
        self._row = QHBoxLayout(self)
        self._row.setContentsMargins(0, 0, 0, 0)
        self._row.setSpacing(8)

    def addItem(self, route_key: str, text: str) -> None:
        button = TogglePushButton(text, self)
        # 使用相同的焦点策略，互斥组仍由 Qt 仅将当前选项保留在 Tab 链中。
        button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        button.setProperty("routeKey", route_key)
        button.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed)
        self.items[route_key] = button
        self._group.addButton(button)
        self._row.addWidget(button)

    def setCurrentItem(self, route_key: str) -> None:
        if route_key not in self.items or route_key == self._current_route_key:
            return
        self._current_route_key = route_key
        self.items[route_key].setChecked(True)
        self.currentItemChanged.emit(route_key)

    def setCurrentIndex(self, index: int) -> None:
        self.setCurrentItem("chart" if index == 1 else "log")

    def _on_toggled(self, button: QAbstractButton, checked: bool) -> None:
        if checked:
            self.setCurrentItem(str(button.property("routeKey")))


class _PerformanceActionCard(QWidget):
    """状态按实际宽度测高，窄屏把操作放下一行，避免长状态挤压按钮。"""

    def __init__(self, progress: PerformanceProgress, stop: QWidget, start: QWidget):
        super().__init__()
        self._progress, self._stop, self._start = progress, stop, start
        self._mode = -1
        self._grid = QGridLayout(self)
        self._grid.setContentsMargins(0, 4, 0, 4)
        self._grid.setHorizontalSpacing(8)
        self._grid.setVerticalSpacing(8)
        self._grid.setColumnStretch(0, 1)
        for column, widget in enumerate((progress, stop, start)):
            self._grid.addWidget(widget, 0, column)
        policy = QSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        policy.setHeightForWidth(True)
        self.setSizePolicy(policy)
        self.setMinimumWidth(0)
        progress.geometry_changed.connect(self._refresh_geometry)

    def _layout_mode(self, width: int) -> int:
        margins = self._grid.contentsMargins()
        width -= margins.left() + margins.right()
        actions_width = self._stop.sizeHint().width() + self._start.sizeHint().width() + 8
        status_width = max(280, self._progress.fontMetrics().horizontalAdvance("0" * 18))
        if width >= status_width + actions_width + 8:
            return 0
        return 1 if width >= actions_width else 2

    def heightForWidth(self, width: int) -> int:
        margins = self._grid.contentsMargins()
        inner_width = max(1, width - margins.left() - margins.right())
        vertical_margin = margins.top() + margins.bottom()
        mode = self._layout_mode(width)
        button_height = max(self._stop.sizeHint().height(), self._start.sizeHint().height())
        if mode == 0:
            status_width = (
                inner_width - self._stop.sizeHint().width() - self._start.sizeHint().width() - 16
            )
            return max(self._progress.heightForWidth(status_width), button_height) + vertical_margin
        return (
            self._progress.heightForWidth(inner_width)
            + (button_height + self._grid.verticalSpacing()) * mode + vertical_margin
        )

    def sizeHint(self) -> QSize:
        return QSize(720, self.heightForWidth(720))

    def minimumSizeHint(self) -> QSize:
        margins = self._grid.contentsMargins()
        return QSize(
            0, self._progress.minimumSizeHint().height() + margins.top() + margins.bottom()
        )

    def _refresh_geometry(self) -> None:
        if self.isVisible():
            self._reflow()
        self.updateGeometry()

    def _reflow(self) -> None:
        mode = self._layout_mode(self.width())
        if mode != self._mode:
            self._mode = mode
            for widget in (self._progress, self._stop, self._start):
                self._grid.removeWidget(widget)
            if mode == 0:
                for column, widget in enumerate((self._progress, self._stop, self._start)):
                    self._grid.addWidget(widget, 0, column)
            else:
                self._grid.addWidget(self._progress, 0, 0, 1, 3)
                if mode == 1:
                    self._grid.addWidget(self._stop, 1, 1)
                    self._grid.addWidget(self._start, 1, 2)
                else:
                    self._grid.addWidget(self._stop, 1, 0, 1, 3)
                    self._grid.addWidget(self._start, 2, 0, 1, 3)
        height = self.heightForWidth(self.width())
        if self.height() != height or self.minimumHeight() != height:
            self.setFixedHeight(height)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if event.size().width() != event.oldSize().width():
            self._reflow()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._reflow()

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        if event.type() == QEvent.Type.FontChange and hasattr(self, "_progress"):
            self._refresh_geometry()


CONFIG_HINTS = {
    "package": "多个进程用分号分隔；包含子进程时，将主进程放在第一项。",
    "frequency": "每次采样的间隔，填写正整数。",
    "timeout": "填写正整数；72 小时为 4320 分钟。",
    "dumpheap_freq": "生成堆快照的间隔，填写正整数。",
    "serialnum": "使用当前性能采集页绑定的设备会话。",
    "exceptionlog": "多个关键字用分号分隔；命中日志保存到 exception.log。",
    "monkey": "与性能采集同时启动，沿用采集时长；结束或停止采集时一并停止。",
    "save_path": "路径请避免空格；自动追加设备名称目录以区分结果。",
    "phone_log_path": "多个设备路径用分号分隔；采集结束后复制到结果目录。",
}

MONKEY_PERCENT_FIELDS = [
    ("Touch events", "pct_touch", "--pct-touch"),
    ("Motion events", "pct_motion", "--pct-motion"),
    ("Trackball events", "pct_trackball", "--pct-trackball"),
    ("Navigation events", "pct_nav", "--pct-nav"),
    ("Major navigation events", "pct_majornav", "--pct-majornav"),
    ("System key events", "pct_syskeys", "--pct-syskeys"),
    ("App switch events", "pct_appswitch", "--pct-appswitch"),
    ("Any events", "pct_anyevent", "--pct-anyevent"),
    ("Keyboard flip events", "pct_flip", "--pct-flip"),
    ("Pinch/zoom events", "pct_pinchzoom", "--pct-pinchzoom"),
]


class PerformanceLauncherForm:
    """组合进 PerformancePage 的表单控制器，通过 ``self._frame`` 访问页面。"""

    def __init__(self, frame):
        self._frame = frame

    def sync_width_layout(self) -> None:
        """先计算变宽或变窄后各行的自然高度，再把共享祖先的高度一次提交到表单。"""
        frame = self._frame
        # 每组只取一个控件定位所属布局。隐藏的独立页标题、尚未装配的预设不参与测量。
        anchors = (
            frame._action_row, frame.dialog_title, frame.serialnum_label,
            frame._results_group.headerLabel, frame.run_preset_bar,
            frame.save_path_edit, frame.package_edit, frame.dumpheap_input, frame.frequency_input,
        )
        root = frame._config_group
        depths: dict[QWidget, int] = {root: 0}
        for control in anchors:
            if not root.isAncestorOf(control) or not control.isVisibleTo(root):
                continue
            parent = control.parentWidget()
            path = []
            while parent is not None and parent not in depths:
                path.append(parent)
                parent = parent.parentWidget()
            for child in reversed(path):
                depths[child] = depths[child.parentWidget()] + 1
        # 外层高度由页面统一交给滚动区。此处仅更新会换行的分支，不遍历日志和图表。
        depths.pop(root)
        for widget in sorted(depths, key=depths.__getitem__, reverse=True):
            if isinstance(widget, (_PerformanceGrid, _PerformanceResultBar)):
                widget._reflow()
            if layout := widget.layout():
                layout.invalidate()
                layout.activate()
            widget.updateGeometry()

    def use_workspace_scroll_container(self) -> None:
        """嵌入时隐藏重复标题并复用工作区滚动，保留启动、停止等功能操作。"""

        self._frame._header_title_row.hide()
        self._frame.dialog_subtitle.hide()
        self._frame._device_context.hide()
        if bool(getattr(self._frame, "_workspace_scroll_prepared", False)):
            return
        # 操作换行后须向父布局传播真实高度，短页不能把固定高度按钮裁在页头外。
        header_layout = self._frame.header_card.layout()
        assert header_layout is not None
        header_layout.setSizeConstraint(QLayout.SizeConstraint.SetMinimumSize)
        scroll = self._frame._config_scroll
        content = scroll.takeWidget()
        if content is None:
            return
        root = self._frame._root_layout
        index = root.indexOf(scroll)
        root.removeWidget(scroll)
        scroll.hide()
        content.setParent(self._frame)
        # takeWidget 保留原滚动区设置的背景填充，内嵌布局应继承工作区材质。
        content.setAutoFillBackground(False)
        content_layout = content.layout()
        assert content_layout is not None
        margins = content_layout.contentsMargins()
        # 留白归内容所有，宿主滚动条可贴页面边缘；独立页面仍保留原滚动条通道。
        content_layout.setContentsMargins(
            WORKSPACE_INSET, margins.top(), WORKSPACE_INSET, margins.bottom() + 24,
        )
        for section in content.findChildren(ContentSection):
            title_margins = section.headerLayout.contentsMargins()
            body_margins = section.viewLayout.contentsMargins()
            section.headerLayout.setContentsMargins(
                0, title_margins.top(), 0, title_margins.bottom(),
            )
            section.viewLayout.setContentsMargins(0, body_margins.top(), 0, body_margins.bottom())
        root.insertWidget(max(0, index), content)
        content.show()
        self._frame._workspace_scroll_prepared = True

    def _build_ui(self, package_name: str):
        root = QVBoxLayout(self._frame)
        root.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(12)
        self._frame._root_layout = root

        self._frame.header_card = QWidget()
        self._frame.header_card.setObjectName("dialogHeaderCard")
        self._frame.header_card.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred
        )
        header = QVBoxLayout(self._frame.header_card)
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(8)
        self._frame.dialog_title = apply_label_role(
            BodyLabel(tr("性能采集")), FontRole.TITLE, color_key="TITLE_COLOR", bold=True
        )
        self._frame.dialog_title.setObjectName("dialogTitle")
        self._frame.dialog_title.setWordWrap(True)
        self._frame.status_badge = InfoBadge.info(tr("未选择设备"), self._frame.header_card)
        self._frame.status_badge.setToolTip(tr("当前性能采集会话的设备连接状态"))
        self._frame._header_title_row = self._row_widget(
            self._frame.dialog_title, self._frame.status_badge
        )
        header.addWidget(self._frame._header_title_row)
        self._frame.dialog_subtitle = apply_label_role(
            BodyLabel(tr("设置采样计划，运行后在此查看日志与结果。")),
            FontRole.UI_SMALL,
            color_key="TEXT_SECONDARY",
        )
        self._frame.dialog_subtitle.setObjectName("dialogSubtitle")
        self._frame.dialog_subtitle.setWordWrap(True)
        header.addWidget(self._frame.dialog_subtitle)
        self._frame._action_row = self._build_actions()
        header.addWidget(self._frame._action_row)

        # 独立页面由一个滚动容器承载配置和结果；嵌入时将同一内容交给工作区，
        # 避免配置、页面与结果形成三层互相争抢滚轮的视口。
        self._frame._configuration_group = self._build_config_section(package_name)

        self._frame._results_group = self._section_card(tr("运行日志与结果"), "performanceResults")
        results = self._frame._results_group.viewLayout
        self._frame.log_view = self._build_log_view()
        self._frame._chart_toggle, self._frame._chart_stack = self._build_chart_toggle()
        self._frame._chart_stack.addWidget(self._frame.log_view)
        section = self._frame._results_group
        section.headerLayout.removeWidget(section.headerLabel)
        section.headerLayout.addWidget(_PerformanceResultBar(
            section.headerLabel, self._frame._chart_toggle, self._frame.result_btn,
            self._frame.perfetto_btn,
        ))
        results.addWidget(self._frame._chart_stack, 1)
        result_hint = apply_label_role(
            BodyLabel(tr("图表在采集结束后生成；运行期间可查看日志。")),
            FontRole.UI_SMALL, color_key="TEXT_SECONDARY",
        )
        result_hint.setWordWrap(True)
        result_hint.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        results.addWidget(result_hint)
        self._frame._config_group = QWidget()
        self._frame._config_group.setObjectName("performanceConfig")
        content_layout = QVBoxLayout(self._frame._config_group)
        content_layout.setContentsMargins(0, 0, 0, 0)
        content_layout.setSpacing(12)
        content_layout.addWidget(self._frame.header_card)
        content_layout.addWidget(self._frame._configuration_group)
        content_layout.addWidget(self._frame._results_group, 1)
        self._frame._config_scroll = use_smooth_scroll(SmoothScrollArea())
        # 独立页面为悬浮滚动条保留通道，移交工作区后由嵌入边距替代。
        content_layout.setContentsMargins(
            0, 0, self._frame._config_scroll.delegate.vScrollBar.width() + 4, 0
        )
        self._frame._config_scroll.setObjectName("performanceConfigScroll")
        self._frame._config_scroll.setWidgetResizable(True)
        self._frame._config_scroll.setSizeAdjustPolicy(
            QAbstractScrollArea.SizeAdjustPolicy.AdjustIgnored
        )
        self._frame._config_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._frame._config_scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded
        )
        self._frame._config_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._frame._config_scroll.setStyleSheet(
            "QScrollArea { border: none; background: transparent; }"
        )
        # 先固定滚动区的父级，避免整个表单随滚动区换父级而重复刷新样式。
        root.addWidget(self._frame._config_scroll, 1)
        self._frame._config_scroll.setWidget(self._frame._config_group)

    def _section_card(self, title: str, name: str) -> HeaderCardWidget:
        # 功能分区沿用统一透明容器，日志和输入控件仍绘制自己的阅读与交互底色。
        card = ContentSection(title)
        card.setObjectName(name)
        card.setMinimumWidth(0)
        card.headerLayout.setContentsMargins(0, 0, 0, 0)
        card.viewLayout.setDirection(QBoxLayout.Direction.TopToBottom)
        card.viewLayout.setContentsMargins(0, 8, 0, 8)
        card.viewLayout.setSpacing(8)
        card.viewLayout.setAlignment(Qt.AlignmentFlag.AlignTop)
        card.headerLabel.setProperty("performanceSectionTitle", True)
        apply_label_role(card.headerLabel, FontRole.UI, color_key="TITLE_COLOR", bold=True)
        card.headerLabel.setWordWrap(True)
        return card

    def _section_toolbar(self, section: HeaderCardWidget, controls: QWidget) -> None:
        """标题与工具共享一行，窄页按自然宽度换行，不重建控件或信号连接。"""
        section.headerLayout.removeWidget(section.headerLabel)
        row = _PerformanceRow((section.headerLabel, controls))
        row._box.setStretch(0, 0)
        row._box.setStretch(1, 1)
        section.headerLayout.addWidget(row)

    def _field(self, key: str, title: str, field: QWidget, hint: str) -> QWidget:
        title, hint = tr(title), tr(hint)
        label = apply_label_role(BodyLabel(title), FontRole.UI)
        label.setObjectName("fieldLabel")
        label.setProperty("configurationKey", key)
        label.setWordWrap(False)
        label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        target = (
            field
            if field.focusPolicy() & Qt.FocusPolicy.TabFocus
            else next(
                (
                    child
                    for child in field.findChildren(QWidget)
                    if child.focusPolicy() & Qt.FocusPolicy.TabFocus
                ),
                None,
            )
        )
        if target is not None:
            label.setBuddy(target)
            if not target.accessibleName():
                target.setAccessibleName(title)
        container = _PerformanceField(label, field)
        if hint:
            # 字段说明归输入目标所有，同一行的辅助按钮保留各自的操作提示。
            self._apply_hint(target if target is not None else field, hint)
            label.setToolTip(hint)
            label.setAccessibleDescription(hint)
        return container

    def _build_config_section(self, package_name: str) -> QWidget:
        """计划与诊断常显并随宽度重排，可选压力配置保留原输入状态。"""

        content = QWidget()
        content.setObjectName("performanceConfiguration")
        content.setMinimumWidth(0)
        layout = QVBoxLayout(content)
        self._frame._content_layout = layout
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)
        target = self._section_card(tr("采集计划"), "performanceTarget")
        self._frame._diagnostic_tools = QWidget()
        self._frame._diagnostic_tools.setObjectName("performanceDiagnostics")
        self._frame._diagnostic_tools.setMinimumWidth(0)
        diagnostics = QVBoxLayout(self._frame._diagnostic_tools)
        diagnostics.setContentsMargins(0, 0, 0, 0)
        diagnostics.setSpacing(8)
        monkey = QWidget()
        monkey.setObjectName("performanceMonkey")
        monkey_layout = QVBoxLayout(monkey)
        monkey_layout.setContentsMargins(0, 0, 0, 0)
        # 开关下方留白归裁切内容所有，不能在外壳显隐时由父布局瞬间增删。
        monkey_layout.setSpacing(0)
        layout.addWidget(target)

        self._frame.package_edit = LineEdit()
        self._frame.package_edit.setText(package_name)
        self._frame.package_edit.setPlaceholderText("com.example.app")
        self._frame.get_package_btn = PushButton()
        configure_button(
            self._frame.get_package_btn,
            text=tr("获取当前应用"),
            tooltip=tr("读取所选设备的前台应用包名"),
        )
        self._frame.get_package_btn.setIcon(get_fluent_icon("target.svg"))
        self._frame.get_package_btn.setProperty("iconName", "target.svg")
        self._frame.get_package_btn.clicked.connect(self._frame.fetch_current_package)
        package_field = self._field(
            "package",
            tr("应用包名"),
            self._row_widget(self._frame.package_edit, self._frame.get_package_btn),
            CONFIG_HINTS["package"],
        )
        self._frame.package_feedback = apply_label_role(
            BodyLabel(""), FontRole.UI_SMALL, color_key="TEXT_SECONDARY"
        )
        self._frame.package_feedback.setWordWrap(True)
        self._frame.package_feedback.hide()
        self._frame.serialnum_label = apply_label_role(
            BodyLabel(self._frame.device_ip or tr("未选择")), FontRole.MONO, color_key="LOG_SUCCESS"
        )
        self._frame.serialnum_label.setObjectName("onlineDeviceLabel")
        self._frame.serialnum_label.setWordWrap(True)
        self._frame.serialnum_label.setAccessibleName(
            tr('采集设备：{value0}').format(value0=self._frame.device_ip or tr('未选择'))
        )
        self._frame._device_context = self._row_widget(
            BodyLabel(tr("会话设备")), self._frame.serialnum_label
        )
        self._frame._device_context.setToolTip(tr(CONFIG_HINTS["serialnum"]))
        target.viewLayout.insertWidget(0, self._frame._device_context)
        from gui.widgets.run_preset_bar import RunPresetBar

        self._frame.run_preset_bar = RunPresetBar(
            "performance", self._frame.capture_run_parameters, self._frame.apply_run_parameters,
            parent=target,
        )
        self._frame.run_preset_bar.hide()
        self._section_toolbar(target, self._frame.run_preset_bar)

        self._frame.frequency_input = StrictIntComboBox(1, 2_147_483_647, 5, presets=(1, 2, 5, 10))
        self._frame.timeout_input = StrictIntComboBox(
            1, 2_147_483_647, 600, presets=(10, 30, 60, 120, 600, 4320)
        )
        self._frame.dumpheap_input = StrictIntComboBox(
            1, 2_147_483_647, 60, presets=(5, 10, 30, 60, 120)
        )
        self._frame.frequency_combo = self._frame.frequency_input
        self._frame.timeout_combo = self._frame.timeout_input
        self._frame.dumpheap_combo = self._frame.dumpheap_input
        self._frame.frequency_unit_label = self._unit_label("s", tr("seconds"))
        self._frame.timeout_unit_label = self._unit_label("min", tr("minutes"))
        self._frame.dumpheap_unit_label = self._unit_label("min", tr("minutes"))
        timing_fields = _PerformanceGrid(
            [
                self._field(
                    "frequency",
                    tr("采样间隔"),
                    self._row_widget(
                        self._frame.frequency_input, self._frame.frequency_unit_label,
                        keep_inline=True,
                    ),
                    CONFIG_HINTS["frequency"],
                ),
                self._field(
                    "timeout",
                    tr("采集时长"),
                    self._row_widget(
                        self._frame.timeout_input, self._frame.timeout_unit_label,
                        keep_inline=True,
                    ),
                    CONFIG_HINTS["timeout"],
                ),
            ], columns=2,
        )
        plan_fields = self._row_widget(package_field, timing_fields)
        plan_fields.setObjectName("performancePlanFields")
        target.viewLayout.addWidget(plan_fields)
        target.viewLayout.addWidget(self._frame.package_feedback)
        dumpheap_field = self._field(
            "dumpheap_freq", tr("堆快照间隔"),
            self._row_widget(
                self._frame.dumpheap_input, self._frame.dumpheap_unit_label, keep_inline=True,
            ),
            CONFIG_HINTS["dumpheap_freq"],
        )
        self._frame.exception_edit = LineEdit()
        self._frame.exception_edit.setText("fatal exception;has died")
        exception_field = self._field(
            "exceptionlog",
            tr("异常日志关键字"),
            self._frame.exception_edit,
            CONFIG_HINTS["exceptionlog"],
        )

        self._frame.save_path_edit = LineEdit()
        self._frame.save_path_edit.setText(
            self._frame._default_save_path(self._frame._automatic_save_directory),
        )
        self._frame.save_path_edit.textChanged.connect(self._frame._mark_save_path_explicit)
        self._frame.pick_save_btn = PushButton()
        configure_button(
            self._frame.pick_save_btn, text=tr("选择目录"), tooltip=tr("选择性能采集结果的保存目录")
        )
        self._frame.pick_save_btn.setIcon(get_fluent_icon("folder.svg"))
        self._frame.pick_save_btn.setProperty("iconName", "folder.svg")
        self._frame.pick_save_btn.clicked.connect(self._frame._pick_save_path)
        target.viewLayout.addWidget(
            self._field(
                "save_path",
                tr("保存位置"),
                self._row_widget(self._frame.save_path_edit, self._frame.pick_save_btn),
                CONFIG_HINTS["save_path"],
            )
        )
        self._frame.phone_log_edit = LineEdit()
        self._frame.phone_log_edit.setText("/data/anr")
        diagnostics.addWidget(_PerformanceGrid(
            [dumpheap_field, exception_field, self._field(
                "phone_log_path",
                tr("结束后拉取的设备日志"),
                self._frame.phone_log_edit,
                CONFIG_HINTS["phone_log_path"],
            )],
            columns=3,
            minimum_cell_text=tr("结束后拉取的设备日志"),
        ))

        self._frame.monkey_check = _PerformanceMonkeyCheck(tr("同时运行 Monkey"))
        self._frame.monkey_check.toggled.connect(self._frame._on_monkey_enabled_changed)
        monkey_layout.addWidget(self._frame.monkey_check)
        self._apply_hint(self._frame.monkey_check, tr(CONFIG_HINTS["monkey"]))
        self._frame._monkey_details = self._build_monkey_row()
        self._frame._monkey_reveal = ContentReveal(
            self._frame._monkey_details, self._frame.monkey_check, monkey,
        )
        monkey_layout.addWidget(self._frame._monkey_reveal)
        target.viewLayout.addWidget(self._frame._diagnostic_tools)
        target.viewLayout.addWidget(monkey)
        self._frame._configuration_sections = (target,)
        self._on_monkey_enabled_changed(self._frame.monkey_check.isChecked())
        return content

    def _build_monkey_row(self) -> QWidget:
        container = QWidget()
        container.setObjectName("performanceMonkeyOptions")
        layout = QVBoxLayout(container)
        layout.setContentsMargins(0, 8, 0, 0)
        layout.setSpacing(8)
        self._frame.monkey_throttle_input = StrictIntComboBox(
            1, 2_147_483_647, 500, presets=(100, 200, 300, 500, 1000, 2000)
        )
        self._frame.monkey_throttle_combo = self._frame.monkey_throttle_input
        self._frame.monkey_seed_input = StrictIntLineEdit(
            minimum=0, maximum=2_147_483_647, value=1_000_000
        )
        self._frame.monkey_seed_edit = self._frame.monkey_seed_input
        self._frame.monkey_throttle_unit_label = self._unit_label("ms")
        layout.addWidget(
            _PerformanceGrid(
                [
                    self._field(
                        "monkey_throttle",
                        tr("操作间隔"),
                        self._row_widget(
                            self._frame.monkey_throttle_input,
                            self._frame.monkey_throttle_unit_label,
                            keep_inline=True,
                        ),
                        "",
                    ),
                    self._field("monkey_seed", tr("随机种子"), self._frame.monkey_seed_input, ""),
                ],
                columns=2,
            )
        )
        self._frame.monkey_total_label = apply_label_role(
            BodyLabel(tr("Total: 100%")), FontRole.UI, color_key="LOG_SUCCESS", bold=True
        )
        self._frame.monkey_total_label.setObjectName("monkeyTotalLabel")
        self._frame.monkey_total_label.setWordWrap(True)
        self._frame._monkey_total_labels = [self._frame.monkey_total_label]
        layout.addWidget(self._frame.monkey_total_label)
        self._frame.monkey_pct_inputs = {}
        self._frame.monkey_pct_combos = self._frame.monkey_pct_inputs
        defaults = MobilePerfMonkeyConfig()
        percent_fields = []
        event_titles = (
            tr("触摸"),
            tr("滑动"),
            tr("轨迹球"),
            tr("导航"),
            tr("主要导航"),
            tr("系统按键"),
            tr("应用切换"),
            tr("其他事件"),
            tr("键盘翻转"),
            tr("双指缩放"),
        )
        for display_title, (title, attr, option_name) in zip(event_titles, MONKEY_PERCENT_FIELDS):
            title = tr(title)
            field = StrictIntComboBox(
                0, 100, getattr(defaults, attr), presets=(0, 5, 10, 15, 20, 25, 30, 40, 50, 100)
            )
            self._apply_hint(
                field,
                tr("{value0}占比（{value1}），单位为百分比。").format(
                    value0=display_title, value1=option_name
                ),
            )
            field.setAccessibleName(tr('{value0} percentage').format(value0=title))
            field.valueChanged.connect(self._frame._update_monkey_total)
            field.validityChanged.connect(self._frame._update_monkey_total)
            self._frame.monkey_pct_inputs[attr] = field
            percent_fields.append(self._field(attr, f"{display_title}（%）", field, ""))
        layout.addWidget(_PerformanceGrid(percent_fields, columns=3))

        self._frame.monkey_ignore_crashes = CheckBox(tr("忽略应用崩溃"))
        self._frame.monkey_ignore_timeouts = CheckBox(tr("忽略无响应"))
        self._frame.monkey_ignore_security = CheckBox(tr("忽略安全异常"))
        self._frame.monkey_kill_after_error = CheckBox(tr("出错后结束 Monkey"))
        flags = [
            self._frame.monkey_ignore_crashes,
            self._frame.monkey_ignore_timeouts,
            self._frame.monkey_ignore_security,
            self._frame.monkey_kill_after_error,
        ]
        accessible_names = (
            tr("Ignore application crashes"), tr("Ignore application timeouts"),
            tr("Ignore security exceptions"), tr("Kill Monkey after error"),
        )
        for checkbox, accessible_name in zip(flags, accessible_names):
            # 原生样式可能将勾选框的点击区域伸入相邻网格，按完整控件矩形分配列宽。
            checkbox.setAttribute(Qt.WidgetAttribute.WA_LayoutUsesWidgetRect)
            checkbox.setChecked(True)
            checkbox.setAccessibleName(accessible_name)
            checkbox.setToolTip(checkbox.text())
        layout.addWidget(_PerformanceGrid(flags, columns=2))
        self._update_monkey_total()
        return container

    def _inline_label(self, text: str, tooltip: str = "") -> BodyLabel:
        label = apply_label_role(BodyLabel(text), FontRole.UI)
        label.setObjectName("inlineLabel")
        label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        label.setMinimumWidth(136)
        if tooltip:
            label.setToolTip(tooltip)
            label.setAccessibleDescription(tooltip)
        return label

    @staticmethod
    def _unit_label(text: str, semantic_name: str | None = None) -> BodyLabel:
        """创建不会参与严格数字解析的可见单位标签。"""

        label = apply_label_role(BodyLabel(text), FontRole.UI_SMALL, color_key="TEXT_SECONDARY")
        label.setObjectName("unitLabel")
        label.setAccessibleName(tr('Unit: {value0}').format(value0=tr(semantic_name or text)))
        return label

    def _monkey_option_widgets(self) -> list[QWidget]:
        widgets: list[QWidget] = [
            self._frame.monkey_throttle_combo,
            self._frame.monkey_seed_edit,
            self._frame.monkey_ignore_crashes,
            self._frame.monkey_ignore_timeouts,
            self._frame.monkey_ignore_security,
            self._frame.monkey_kill_after_error,
        ]
        widgets.extend(
            getattr(self._frame, "_monkey_total_labels", (self._frame.monkey_total_label,))
        )
        widgets.extend(self._frame.monkey_pct_combos.values())
        return widgets

    def _on_monkey_enabled_changed(self, checked: bool):
        reveal = getattr(self._frame, "_monkey_reveal", None)
        if reveal is not None:
            reveal.set_expanded(checked)
        pending_invalid = {}
        for field in getattr(self._frame, "monkey_pct_combos", {}).values():
            editor = self._numeric_editor(field)
            if editor is not None and not field.input_is_acceptable():
                pending_invalid[field] = editor.text()
        for widget in self._monkey_option_widgets():
            widget.setEnabled(checked)
        for field, raw_text in pending_invalid.items():
            editor = self._numeric_editor(field)
            if editor is not None and editor.text() != raw_text:
                editor.setText(raw_text)
        self._update_monkey_total()

    @staticmethod
    def _numeric_editor(field: QWidget) -> QLineEdit | None:
        if isinstance(field, QLineEdit):
            return field
        return field.findChild(QLineEdit)

    def _update_monkey_total(self, *_args):
        if not hasattr(self._frame, "monkey_total_label"):
            return
        if self._frame.monkey_check.isChecked() and any(
            not field.input_is_acceptable() for field in self._frame.monkey_pct_combos.values()
        ):
            for label in getattr(
                self._frame, "_monkey_total_labels", (self._frame.monkey_total_label,)
            ):
                label.setText(tr("Total: Invalid"))
                label.setToolTip(tr("Total: Invalid"))
                label.setAccessibleName(tr("Total: Invalid"))
                label.setAccessibleDescription(tr("Monkey event percentage total is invalid"))
                apply_label_role(label, FontRole.UI, color_key="LOG_ERROR", bold=True)
            return
        total = sum(field.value() for field in self._frame.monkey_pct_combos.values())
        color_key = "LOG_SUCCESS" if total == 100 else "LOG_ERROR"
        for label in getattr(
            self._frame, "_monkey_total_labels", (self._frame.monkey_total_label,)
        ):
            full_text = tr('Total: {value0}%').format(value0=total)
            label.setText(full_text)
            label.setToolTip(full_text)
            label.setAccessibleName(full_text)
            label.setAccessibleDescription(
                tr("Monkey event percentage total: {value0}%").format(value0=total)
            )
            apply_label_role(label, FontRole.UI, color_key=color_key, bold=True)

    def _collect_monkey_config(self) -> MobilePerfMonkeyConfig:
        values = {attr: field.value() for attr, field in self._frame.monkey_pct_combos.items()}
        return MobilePerfMonkeyConfig(
            throttle_ms=self._frame.monkey_throttle_input.value(),
            seed=self._frame.monkey_seed_input.value(),
            ignore_crashes=self._frame.monkey_ignore_crashes.isChecked(),
            ignore_timeouts=self._frame.monkey_ignore_timeouts.isChecked(),
            ignore_security=self._frame.monkey_ignore_security.isChecked(),
            kill_after_error=self._frame.monkey_kill_after_error.isChecked(),
            **values,
        )

    def _add_config_row(
        self,
        grid: QGridLayout,
        row: int,
        key: str,
        field: QWidget,
        hint: str,
    ) -> int:
        hint = tr(hint)
        label = apply_label_role(BodyLabel(tr(key)), FontRole.UI, bold=True)
        label.setObjectName("fieldLabel")
        label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignTop)
        buddy = field
        if not field.focusPolicy() & Qt.FocusPolicy.TabFocus:
            buddy = next(
                (
                    child
                    for child in field.findChildren(QWidget)
                    if child.focusPolicy() & Qt.FocusPolicy.TabFocus
                ),
                field,
            )
        if buddy is not field or field.focusPolicy() & Qt.FocusPolicy.TabFocus:
            label.setBuddy(buddy)
            if not buddy.accessibleName():
                buddy.setAccessibleName(key.replace("_", " ").title())
        if hint:
            self._apply_hint(label, hint)
            self._apply_hint(field, hint)
            for child in field.findChildren(QWidget):
                if child.focusPolicy() & Qt.FocusPolicy.TabFocus:
                    self._apply_hint(child, hint)
        grid.addWidget(label, row, 0)
        grid.addWidget(field, row, 1)
        hint_label = apply_label_role(BodyLabel(hint), FontRole.UI, color_key="TEXT_SECONDARY")
        hint_label.setObjectName("configHint")
        hint_label.setWordWrap(True)
        hint_label.setAccessibleName(tr('{value0} help').format(value0=key))
        hint_label.setAccessibleDescription(hint)
        grid.addWidget(hint_label, row + 1, 1)
        return row + 2

    @staticmethod
    def _apply_hint(widget: QWidget, hint: str):
        hint = tr(hint)
        current = widget.toolTip().strip()
        if not current:
            widget.setToolTip(hint)
        elif hint not in current:
            widget.setToolTip(f"{current}\n\n{hint}")
        if not widget.accessibleDescription().strip():
            widget.setAccessibleDescription(hint)

    def _row_widget(self, *widgets: QWidget, keep_inline: bool = False) -> QWidget:
        """数值与单位始终同排，其他字段和动作可按可用宽度换行。"""

        container = _PerformanceRow(widgets, keep_inline=keep_inline)
        container.setObjectName("inlineRow")
        return container

    def _build_log_view(self) -> _PerformanceLogView:
        from gui.styles.fluent import apply_reading_surface

        log_view = _PerformanceLogView()
        log_view.setObjectName("performanceLog")
        log_view.setReadOnly(True)
        apply_reading_surface(log_view)
        log_view.setUndoRedoEnabled(False)
        log_view.setPlaceholderText(tr("启动采集后，运行日志会显示在这里。"))
        log_view.document().setMaximumBlockCount(self._frame._max_log_lines)
        return log_view

    def _build_chart_toggle(self) -> tuple[QWidget, QStackedWidget]:
        """构建日志/图表切换条与承载栈（P3）：图表视图由页面注入到栈内。"""

        segmented = _PerformanceViewToggle()
        segmented.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        segmented.addItem("log", tr("日志"))
        segmented.addItem("chart", tr("图表"))
        segmented.setCurrentItem("log")
        for button, tip in zip(
            segmented.items.values(), (tr("Show run logs"), tr("Show result charts"))
        ):
            configure_button(button, text=button.text(), tooltip=tip)
        stack = _PerformanceResultStack()
        stack.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        segmented.currentItemChanged.connect(
            lambda route_key: stack.setCurrentIndex(1 if route_key == "chart" else 0)
        )
        stack.currentChanged.connect(segmented.setCurrentIndex)
        stack.currentChanged.connect(self.refresh_result_view_height)
        return segmented, stack

    def refresh_result_view_height(self, _index: int | None = None) -> None:
        """按当前结果视图测高，图表为大字体图例与坐标轴保留绘图空间。"""

        stack = getattr(self._frame, "_chart_stack", None)
        if stack is None or not hasattr(self._frame, "log_view"):
            return
        if stack.currentIndex() == 1:
            height = max(380, self._frame.fontMetrics().height() * 12)
        else:
            height = max(220, self._frame.log_view.fontMetrics().height() * 8 + 24)
        stack.setMinimumHeight(height)
        stack.setMaximumHeight(16_777_215)

    def _build_actions(self) -> QWidget:
        self._frame.progress_display = PerformanceProgress()
        self._frame.status_label = self._frame.progress_display.status_label
        # 保留既有运行控制器的数值接口，显示由参考项目的环形控件承载。
        self._frame.progress_bar = self._frame.progress_display.ring
        self._frame.progress_bar.setObjectName("performanceProgress")

        self._frame.perfetto_action = QAction(
            get_themed_icon("speedometer.svg"),
            tr("打开 Perfetto"),
            self._frame,
        )
        self._frame.perfetto_action.setObjectName("performancePerfettoAction")
        self._frame.perfetto_action.setToolTip(tr("Open Perfetto trace viewer"))
        self._frame.perfetto_action.triggered.connect(self._frame._trigger_open_perfetto)
        self._frame.result_action = QAction(
            get_themed_icon("folder-open.svg"),
            tr("查看结果目录"),
            self._frame,
        )
        self._frame.result_action.setObjectName("performanceResultAction")
        self._frame.result_action.setToolTip(tr("Open the latest MobilePerf result"))
        self._frame.result_action.triggered.connect(self._frame._trigger_open_result)
        self._frame.result_action.setEnabled(False)

        self._frame.perfetto_btn = PushButton()
        self._frame.perfetto_btn.setText(tr("Open Perfetto"))
        self._frame.perfetto_btn.setIcon(get_fluent_icon("speedometer.svg"))
        self._frame.perfetto_btn.setIconSize(QSize(14, 14))
        self._frame.perfetto_btn.setProperty("iconName", "speedometer.svg")
        self._frame.perfetto_btn.clicked.connect(self._frame.perfetto_action.trigger)
        self._frame.perfetto_action.changed.connect(self._frame._sync_perfetto_button)

        self._frame.result_btn = PushButton()
        self._frame.result_btn.setText(tr("Open Result"))
        self._frame.result_btn.setIcon(get_fluent_icon("folder-open.svg"))
        self._frame.result_btn.setIconSize(QSize(14, 14))
        self._frame.result_btn.setProperty("iconName", "folder-open.svg")
        self._frame.result_btn.clicked.connect(self._frame.result_action.trigger)
        self._frame.result_action.changed.connect(self._frame._sync_result_button)

        self._frame.stop_btn = PrimaryPushButton()
        configure_button(
            self._frame.stop_btn,
            text=tr("停止采集"),
            tooltip=tr("Stop the active performance collection"),
            danger=True,
        )
        self._frame.stop_btn.setIcon(get_fluent_icon("stop-circle.svg"))
        self._frame.stop_btn.setIconSize(QSize(14, 14))
        self._frame.stop_btn.setProperty("iconName", "stop-circle.svg")
        self._frame.stop_btn.clicked.connect(self._frame.stop_mobileperf)
        self._frame.stop_btn.setEnabled(False)

        self._frame.start_btn = PrimaryPushButton()
        configure_button(
            self._frame.start_btn,
            text=tr("开始采集"),
            tooltip=tr("Start performance collection with this configuration"),
        )
        self._frame.start_btn.setIcon(get_fluent_icon("play.svg"))
        self._frame.start_btn.setIconSize(QSize(14, 14))
        self._frame.start_btn.setProperty("iconName", "play.svg")
        self._frame.start_btn.clicked.connect(self._frame.start_mobileperf)
        container = _PerformanceActionCard(
            self._frame.progress_display, self._frame.stop_btn, self._frame.start_btn,
        )
        container.setObjectName("performanceActionRow")
        self._sync_perfetto_button()
        self._sync_result_button()
        return container

    def _sync_perfetto_button(self) -> None:
        self._frame.perfetto_btn.setEnabled(self._frame.perfetto_action.isEnabled())
        self._frame.perfetto_btn.setText(self._frame.perfetto_action.text())
        self._frame.perfetto_btn.setIcon(self._frame.perfetto_action.icon())
        self._frame.perfetto_btn.setToolTip(self._frame.perfetto_action.toolTip())
        self._frame.perfetto_btn.setAccessibleName(self._frame.perfetto_action.text())
        self._frame.perfetto_btn.setAccessibleDescription(self._frame.perfetto_action.toolTip())

    def _sync_result_button(self) -> None:
        self._frame.result_btn.setEnabled(self._frame.result_action.isEnabled())
        self._frame.result_btn.setText(self._frame.result_action.text())
        self._frame.result_btn.setIcon(self._frame.result_action.icon())
        self._frame.result_btn.setToolTip(self._frame.result_action.toolTip())
        self._frame.result_btn.setAccessibleName(self._frame.result_action.text())
        self._frame.result_btn.setAccessibleDescription(self._frame.result_action.toolTip())

    def _enabled_numeric_inputs(
        self,
    ) -> tuple[tuple[str, StrictIntComboBox | StrictIntLineEdit], ...]:
        """返回当前业务语义下必须有效并提交的数字字段。"""

        fields: tuple[tuple[str, StrictIntComboBox | StrictIntLineEdit], ...] = (
            (tr("frequency"), self._frame.frequency_input),
            (tr("timeout"), self._frame.timeout_input),
            (tr("dumpheap frequency"), self._frame.dumpheap_input),
        )
        if self._frame.monkey_check.isChecked():
            event_names = {attr: tr(title) for title, attr, _option in MONKEY_PERCENT_FIELDS}
            fields += (
                (tr("Monkey throttle"), self._frame.monkey_throttle_input),
                (tr("Monkey seed"), self._frame.monkey_seed_input),
            )
            fields += tuple(
                (
                    tr("Monkey {value0} percentage").format(
                        value0=event_names[name]
                    ),
                    field,
                )
                for name, field in self._frame.monkey_pct_combos.items()
            )
        return fields

    def _commit_numeric_inputs(self) -> bool:
        """先校验全部启用字段，再统一提交，避免产生半提交配置。"""

        fields = self._enabled_numeric_inputs()
        for label, field in fields:
            if field.input_is_acceptable():
                continue
            self._reveal_invalid_field(field)
            FluentMessageBox.warning(
                self._frame,
                tr("Invalid Number"),
                tr("Please enter a valid {value0} value within the allowed range.").format(
                    value0=label
                ),
            )
            field.focus_editor()
            self._update_monkey_total()
            return False
        for _label, field in fields:
            if not field.commit_value():
                self._reveal_invalid_field(field)
                field.focus_editor()
                self._update_monkey_total()
                return False
        return True

    def _reveal_invalid_field(self, field: QWidget) -> None:
        """校验失败后等布局刷新，再滚动到可编辑字段。"""

        def reveal() -> None:
            parent = field.parentWidget()
            while parent is not None:
                if isinstance(parent, QScrollArea):
                    parent.ensureWidgetVisible(field, 12, 24)
                parent = parent.parentWidget()

        QTimer.singleShot(0, self._frame, reveal)

    def _all_numeric_inputs(self) -> tuple[StrictIntComboBox | StrictIntLineEdit, ...]:
        return (
            self._frame.frequency_input,
            self._frame.timeout_input,
            self._frame.dumpheap_input,
            self._frame.monkey_throttle_input,
            self._frame.monkey_seed_input,
            *self._frame.monkey_pct_inputs.values(),
        )

    def _set_configuration_enabled(self, enabled: bool) -> None:
        """只锁定配置卡片，保留日志、运行操作和严格输入的非法原文。"""

        self._frame._configuration_locked = not enabled
        pending_invalid = {}
        for field in self._all_numeric_inputs():
            editor = self._numeric_editor(field)
            if editor is not None and not field.input_is_acceptable():
                pending_invalid[field] = editor.text()
        for section in self._frame._configuration_sections:
            section.setEnabled(enabled)
        if enabled:
            self._on_monkey_enabled_changed(self._frame.monkey_check.isChecked())
            worker_running = (
                self._frame._package_worker is not None and self._frame._package_worker.isRunning()
            )
            self._frame.get_package_btn.setEnabled(
                not worker_running and self._frame._can_operate_device()
            )
        for field, raw_text in pending_invalid.items():
            editor = self._numeric_editor(field)
            if editor is not None and editor.text() != raw_text:
                editor.setText(raw_text)
