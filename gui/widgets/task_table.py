"""任务中心的时间线；真实卡片管理展示与选择，不拥有执行资源。"""

from __future__ import annotations

import sys
from collections.abc import Collection
from dataclasses import dataclass
from itertools import chain

from PySide6.QtCore import QEvent, QPointF, QRect, Qt, Signal
from PySide6.QtGui import QColor, QFont, QKeyEvent, QKeySequence, QPainter, QPen, QShortcut
from PySide6.QtWidgets import QFrame, QGridLayout, QSizePolicy, QVBoxLayout, QWidget
from qfluentwidgets import (
    BodyLabel,
    SmoothScrollArea,
    TransparentPushButton,
)

from gui.i18n import tr
from gui.styles import BaseStyles, FontRole
from gui.styles.fluent import (
    apply_focus_indicator,
    apply_font_role,
    apply_label_role,
    use_smooth_scroll,
)
from gui.styles.tokens import spacing
from gui.styles.typography import system_ui_font_family
from gui.widgets.collapsible_tools import ContentReveal
from gui.widgets.material_card import MaterialCard
from gui.widgets.task_action_gesture import TaskActionGesture
from gui.widgets.task_card_results import paint_task_status, task_status_color


@dataclass(frozen=True)
class TaskRowData:
    """已脱敏的单行投影；稳定 key 与取消身份分别由页面维护。"""

    key: str
    title: str
    kind: str
    target: str
    state: str
    tone: str
    time_text: str
    scope: str
    cancellable: bool = False
    cancelling: bool = False
    unread: bool = False
    progress: int | None = None
    stop_action: bool = False
    stop_revision: str = ""
    day: str = ""
    timestamp: float | None = None
    context: str = ""
    time_hint: str = ""

    @property
    def status_text(self) -> str:
        """百分比仅来自 Operation 快照，不为普通命令估算进度。"""
        return self.state if self.progress is None else f"{self.state} {self.progress}%"


def _set_weight(widget: QWidget, weight: QFont.Weight) -> None:
    font = widget.font()
    font.setWeight(weight)
    widget.setFont(font)


class _ElidingLabel(BodyLabel):
    def __init__(self, parent=None):
        self._full_text = ""
        super().__init__(parent)
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)

    def setText(self, text: str) -> None:
        self._full_text = text
        self.setToolTip(text)
        self.setAccessibleName(text)
        self._elide()

    def _text_rect(self) -> QRect:
        return self.contentsRect()

    def _elide(self) -> None:
        super().setText(
            self.fontMetrics().elidedText(
                self._full_text,
                Qt.TextElideMode.ElideRight,
                max(0, self._text_rect().width()),
            )
        )

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._elide()

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        # 列宽与行高不变时，字体字宽仍可能变化，不能等待下一次 resize 才省略。
        if event.type() == QEvent.Type.FontChange:
            self._elide()


class _TaskStatus(_ElidingLabel):
    """图标和文字各自占用固定区域，不依赖标签样式是否保留左边距。"""

    _ICON_WIDTH = 15
    _TEXT_LEFT = _ICON_WIDTH + 5

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self.tone = ""

    def _text_rect(self) -> QRect:
        return self.rect().adjusted(self._TEXT_LEFT, 0, 0, 0)

    def required_width(self) -> int:
        text_width = self.fontMetrics().horizontalAdvance(self._full_text)
        return self._TEXT_LEFT + text_width + 2

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        color = self.palette().color(self.foregroundRole())
        paint_task_status(
            painter, self._ICON_WIDTH / 2, self.height() / 2, self.tone, color, scale=0.73,
        )
        rect = self._text_rect()
        if not rect.isEmpty():
            painter.setClipRect(rect)
            painter.setPen(color)
            painter.drawText(rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                             self.text())


class _TaskTitle(TransparentPushButton):
    def __init__(self, parent=None):
        self.full_text = ""
        super().__init__(parent)
        self.setObjectName("taskTitle")
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        apply_focus_indicator(
            self,
            keyboard_only=True,
            content_qss="QPushButton#taskTitle { text-align: left; padding: 0px; }",
        )

    def setText(self, text: str) -> None:
        self.full_text = text
        self.setToolTip(text)
        self.setAccessibleName(text)
        self._elide()

    def _elide(self) -> None:
        super().setText(
            self.fontMetrics().elidedText(
                self.full_text,
                Qt.TextElideMode.ElideRight,
                max(0, self.width() - 6),
            )
        )

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._elide()

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        if event.type() == QEvent.Type.FontChange:
            self._elide()


class _TaskCard(MaterialCard):
    """沿用首页卡片材质与悬停动画，选中仅提示左侧节点，卡片始终无描边。"""

    selected = False

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(self._normalBackgroundColor() if self.selected else self.backgroundColor)
        radius = self.getBorderRadius()
        painter.drawRoundedRect(self.rect(), radius, radius)


class TaskRow(QWidget):
    """保留同身份行、真实按钮和阅读器宿主；刷新不重建已聚焦的控件。"""

    _TIMELINE_WIDTH = 34
    activated = Signal(str)
    selected = Signal(str)
    navigate_requested = Signal(str, int)
    cancel_requested = Signal(str)
    stop_requested = Signal(str, str)

    def __init__(self, data: TaskRowData, parent=None):
        super().__init__(parent)
        self.data = data
        self._last = False
        self._pointer_pressed = False
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        layout = QGridLayout(self)
        layout.setContentsMargins(0, 0, 0, 9)
        layout.setSpacing(0)
        layout.setColumnMinimumWidth(0, self._TIMELINE_WIDTH)
        layout.setColumnStretch(1, 1)
        self.date_label = BodyLabel(self)
        self.date_label.setTextFormat(Qt.TextFormat.PlainText)
        self.date_label.setContentsMargins(0, 6, 0, 12)
        self.date_label.hide()
        layout.addWidget(self.date_label, 0, 0, 1, 2)
        self.card = _TaskCard(self)
        self.card.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        layout.addWidget(self.card, 1, 1)
        card_layout = QVBoxLayout(self.card)
        card_layout.setContentsMargins(0, 0, 0, 0)
        card_layout.setSpacing(0)
        self.header = QWidget(self.card)
        self.header.setCursor(Qt.CursorShape.PointingHandCursor)
        self.title = _TaskTitle(self.header)
        self.unread = BodyLabel("•", self.header)
        self.unread.setAccessibleName(tr("有未查看的异常"))
        self.target = _ElidingLabel(self.header)
        self.status = _TaskStatus(self.header)
        self.time = _ElidingLabel(self.header)
        self.scope = _ElidingLabel(self.header)
        self.cancel = TransparentPushButton(self.header)
        apply_focus_indicator(self.cancel, keyboard_only=True)
        # 时间标签需接收悬停提示，普通点击仍由卡片处理。
        for label in (self.unread, self.scope, self.target, self.status):
            label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        card_layout.addWidget(self.header)
        self.detail_host = QWidget(self.card)
        self.detail_host.installEventFilter(self)
        self.detail_host.setMinimumWidth(0)
        self.detail_host.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.detail_layout = QVBoxLayout(self.detail_host)
        self.detail_layout.setContentsMargins(14, 0, 16, spacing("md"))
        self.reveal = ContentReveal(self.detail_host, self.title, self.card)
        card_layout.addWidget(self.reveal)
        # 视口负责裁切移出窗口的行，安全区不能再次压缩这些内容布局。
        for surface in (
            self,
            self.card,
            self.header,
            self.date_label,
            self.detail_host,
            self.reveal,
        ):
            surface.setAttribute(Qt.WidgetAttribute.WA_ContentsMarginsRespectsSafeArea, False)
        self._title_gesture = TaskActionGesture(
            self.title, lambda: (self.data.key, False, ""), admission=lambda: not self.isHidden(),
        )
        self._title_gesture.activated.connect(lambda key, *_: self.activated.emit(key))
        for button in (self.title, self.cancel):
            # Cocoa 默认键盘导航会跳过仅有 TabFocus 的按钮，行内动作需真实可达。
            button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            button.pressed.connect(lambda: self.selected.emit(self.data.key))
            button.installEventFilter(self)
        self._cancel_gesture = TaskActionGesture(
            self.cancel,
            lambda: (self.data.key, self.data.stop_action, self.data.stop_revision),
            admission=lambda: not self.isHidden(),
        )
        self._cancel_gesture.activated.connect(self._dispatch_cancel)
        self.update_data(data)

    def _dispatch_cancel(self, key: str, stop_action: bool, revision: str) -> None:
        """点击完成只使用按下时显示的身份，刷新后的运行版本不能承接旧手势。"""
        if stop_action:
            self.stop_requested.emit(key, revision)
        else:
            self.cancel_requested.emit(key)

    def update_data(self, data: TaskRowData) -> None:
        self.data = data
        self.title.setText(data.title)
        self.unread.setVisible(data.unread)
        self.scope.setText(data.scope)
        self.scope.setVisible(bool(data.scope))
        secondary = data.context or data.kind
        self.target.setText(" · ".join(dict.fromkeys(filter(None, (data.target, secondary)))))
        self.date_label.setText(data.day)
        self.status.tone = "" if data.cancelling else data.tone
        self.status.setText(data.status_text)
        self.time.setText(data.time_text)
        self.time.setToolTip(data.time_hint or data.time_text)
        self.time.setAccessibleDescription(data.time_hint)
        if data.cancellable:
            self.cancel.setText(tr("停止") if data.stop_action else tr("取消"))
        self.cancel.setVisible(data.cancellable)
        self.cancel.setEnabled(data.cancellable and not data.cancelling)
        self.cancel.setAccessibleName(tr("停止会话") if data.stop_action else tr("取消任务"))
        self.cancel.setToolTip(
            (tr("正在停止") if data.cancelling else tr("停止 {task}").format(task=data.title))
            if data.stop_action
            else (tr("正在取消") if data.cancelling else tr("取消 {task}").format(task=data.title))
        )
        self.setAccessibleName(" · ".join(filter(None, (
            data.title, data.day, data.time_text, data.scope, self.target.toolTip(),
            data.status_text, tr("有未查看的异常") if data.unread else "",
        ))))
        self.sync_style()

    def sync_style(self) -> None:
        apply_font_role(self.title, FontRole.UI)
        # macOS 常用字号的系统字形偏重。按整行统一降一档，避免标题和小字跨过阈值后同样粗。
        font = self.title.font()
        if (
            sys.platform == "darwin"
            and font.family() == system_ui_font_family()
            and 12 <= font.pointSizeF() <= 15
        ):
            title, status, secondary = (
                QFont.Weight.Medium, QFont.Weight.Normal, QFont.Weight.Light,
            )
        else:
            title, status, secondary = (
                QFont.Weight.DemiBold, QFont.Weight.Medium, QFont.Weight.Normal,
            )
        _set_weight(self.title, title)
        apply_label_role(self.date_label, FontRole.UI_SMALL)
        _set_weight(self.date_label, status)
        apply_label_role(self.unread, FontRole.UI_SMALL, color_key="LOG_ERROR")
        apply_font_role(self.cancel, FontRole.UI_SMALL)
        for label in (self.target, self.time, self.scope):
            apply_label_role(label, FontRole.UI_SMALL, color_key="TASK_SECONDARY")
            _set_weight(label, secondary)
        apply_label_role(
            self.status, FontRole.UI_SMALL, color_key=task_status_color(self.data.tone),
        )
        _set_weight(self.status, status)
        side = max(30, self.title.fontMetrics().height() + 8)
        self.cancel.setFixedSize(max(side, self.cancel.sizeHint().width()), side)
        self.update()

    def set_presentation(self, *, selected: bool, last: bool | None = None) -> None:
        """同日卡片之间延续事件线，跨日或末项在卡片底部截止。"""
        if last is None:
            last = self._last
        if (selected, last) != (self.card.selected, self._last):
            self.card.selected, self._last = selected, last
            self.card.update()
            self.update()

    def arrange(self, width: int) -> None:
        """优先保留标题与时间，窄窗将状态移至下一行，操作按钮始终单独命中。"""
        fm = self.time.fontMetrics()
        text_h = fm.height() + 4
        title_fm = self.title.fontMetrics()
        line_h = max(22, title_fm.height() + 5, text_h + 2)
        left, right = (12, 12) if width < 400 else (14, 16)
        end = max(left, width - self._TIMELINE_WIDTH - right)
        cancel_w = self.cancel.width() + 6 if self.data.cancellable else 0
        badge_w = self.status.required_width()
        time_w = fm.horizontalAdvance(self.data.time_text) + 4 if self.data.time_text else 0
        unread_w = self.unread.sizeHint().width() + 4 if self.data.unread else 0
        title_w = title_fm.horizontalAdvance(self.data.title) + 10
        natural = min(title_w, title_fm.horizontalAdvance(tr("任务名称")) + 12)
        room = max(0, end - left)
        separate = room < natural + unread_w + time_w + badge_w + cancel_w + 26
        top = 10
        badge_y = top
        first_end = end if separate else end - cancel_w - badge_w - 12
        stacked_time = first_end - left < natural + time_w + unread_w + 6
        reserved = 0 if stacked_time or not time_w else time_w + 6
        name_w = min(title_w, max(0, first_end - left - reserved - unread_w))
        # 标题按钮的透明键盘焦点边距为 2，文字起点与下方设备说明对齐。
        self.title.setGeometry(left - 2, top, name_w, line_h)
        x = left + name_w
        self.unread.setGeometry(x, top, unread_w, line_h)
        x += unread_w
        y = top + line_h
        if stacked_time and time_w:
            self.time.setGeometry(left, y, min(room, time_w), text_h)
            y += text_h
        else:
            self.time.setGeometry(x + 6, top, time_w, line_h)
        self.time.setVisible(bool(time_w))
        scope_w = fm.horizontalAdvance(self.data.scope) + 4 if self.data.scope else 0
        if separate:
            badge_y = y + text_h + 6
            self.target.setGeometry(left, y, room, text_h)
            y = badge_y + line_h
        else:
            if not scope_w:
                badge_y += text_h // 2
            trailing = scope_w or (badge_w + cancel_w)
            self.target.setGeometry(left, y, max(0, room - trailing - 12), text_h)
            y += text_h
        if cancel_w and room < badge_w + cancel_w:
            self.cancel.move(end - self.cancel.width(), y + 3)
            y += self.cancel.height() + 4
            cancel_w = 0
        badge_w = min(badge_w, max(0, room - cancel_w))
        badge_x = end - cancel_w - badge_w
        self.status.setGeometry(badge_x, badge_y, badge_w, line_h)
        if cancel_w:
            self.cancel.move(end - self.cancel.width(),
                             badge_y + (line_h - self.cancel.height()) // 2)
        self.scope.setAlignment(Qt.AlignmentFlag.AlignVCenter | (
            Qt.AlignmentFlag.AlignLeft if separate else Qt.AlignmentFlag.AlignRight
        ))
        if separate and scope_w:
            scope_room = max(0, badge_x - left - 6)
            if scope_room < scope_w:
                self.scope.setGeometry(left, badge_y + line_h, max(0, room - (
                    self.cancel.width() + 4 if not cancel_w and self.data.cancellable else 0
                )), text_h)
                y = max(y, badge_y + line_h + text_h)
            else:
                self.scope.setGeometry(left, badge_y, scope_room, line_h)
        else:
            self.scope.setGeometry(end - scope_w, y - text_h, scope_w, text_h)
        self.header.setFixedHeight(y + top)
        # 卡头下方已有留白，展开正文只补底部间距，避免两个布局叠加。
        if self.detail_layout.contentsMargins().left() != left:
            self.detail_layout.setContentsMargins(left, 0, right, spacing("md"))
        date_h = 0 if self.date_label.isHidden() else self.date_label.sizeHint().height()
        self.setFixedHeight(date_h + self.header.height() + self.reveal.height() + 9)

    def hideEvent(self, event) -> None:
        # 过滤后卡片还会复用，旧按压不能在恢复显示时被解释成新点击。
        self._pointer_pressed = False
        super().hideEvent(event)

    def leaveEvent(self, event) -> None:
        self._pointer_pressed = False
        super().leaveEvent(event)

    def focusInEvent(self, event) -> None:
        self.selected.emit(self.data.key)
        super().focusInEvent(event)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self.header.rect().contains(
            self.header.mapFrom(self, event.position().toPoint())
        ):
            self._pointer_pressed = True
            self.setFocus(Qt.FocusReason.MouseFocusReason)
            self.selected.emit(self.data.key)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        pressed, self._pointer_pressed = self._pointer_pressed, False
        if (
            pressed
            and event.button() == Qt.MouseButton.LeftButton
            and self.header.rect().contains(self.header.mapFrom(self, event.position().toPoint()))
        ):
            self.activated.emit(self.data.key)
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def eventFilter(self, watched, event) -> bool:
        # 正文输入框处理回车后仍可能上传事件。切换窗口时焦点不可靠，按来源隔离卡片快捷键。
        if (watched is self.detail_host and isinstance(event, QKeyEvent)
                and event.type() == QEvent.Type.KeyPress and event.key() in (
                    Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space, Qt.Key.Key_Up,
                    Qt.Key.Key_Down, Qt.Key.Key_Home, Qt.Key.Key_End,
                )):
            event.accept()
            return True
        if (
            isinstance(event, QKeyEvent)
            and event.type() == QEvent.Type.KeyPress
            and event.key() in (Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_Home, Qt.Key.Key_End)
        ):
            self.navigate_requested.emit(self.data.key, event.key())
            return True
        return super().eventFilter(watched, event)

    def keyPressEvent(self, event) -> None:
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
            self.activated.emit(self.data.key)
            event.accept()
        elif event.key() in (Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_Home, Qt.Key.Key_End):
            self.navigate_requested.emit(self.data.key, event.key())
            event.accept()
        else:
            super().keyPressEvent(event)

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        # 时间线独占卡片左侧，展开时延伸到详情底部，跨日不穿过日期标题。
        x = 12.5
        y = self.title.mapTo(self, self.title.rect().center()).y() + 0.5
        top = self.card.y()
        bottom = top + self.card.height() if self._last else self.height()
        painter.setPen(QPen(QColor(BaseStyles.color("TASK_LINE")), 1))
        painter.drawLine(QPointF(x, top), QPointF(x, y - 11))
        painter.drawLine(QPointF(x, y + 11), QPointF(x, bottom))
        color = self.status.palette().color(self.status.foregroundRole())
        paint_task_status(painter, x, y, self.status.tone, color, selected=self.card.selected)


class TaskTable(QWidget):
    """按日期分组的单列时间线，保留可访问按钮和原有的阅读、停止信号。"""

    expanded_changed = Signal(str)
    detail_requested = Signal(str)
    cancel_requested = Signal(str)
    stop_requested = Signal(str, str)

    def __init__(self, parent=None, *, external_details: bool = False):
        super().__init__(parent)
        self.rows: dict[str, TaskRow] = {}
        self._filtered_rows: dict[str, TaskRow] = {}
        self.expanded_key = ""
        self._external_details = external_details
        self._detail: QWidget | None = None
        self._order: tuple[str, ...] = ()
        self._selected_key = ""
        self._reflowing = False
        self.setMinimumWidth(0)
        self.setAccessibleName(tr("任务中心"))
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Expanding)
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(0)
        self.view = use_smooth_scroll(SmoothScrollArea(self))
        self.view.setObjectName("taskTimeline")
        self.view.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.view.setAccessibleName(tr("任务中心"))
        self.view.setFrameShape(QFrame.Shape.NoFrame)
        self.view.setWidgetResizable(True)
        self.view.setMinimumWidth(0)
        self.view.setMinimumHeight(180)
        self.view.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.view.setStyleSheet("QScrollArea { border: none; background: transparent; }")
        self.content = QWidget()
        self.content.setAttribute(Qt.WidgetAttribute.WA_ContentsMarginsRespectsSafeArea, False)
        self.content.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._rows_layout = QVBoxLayout(self.content)
        self._rows_layout.setContentsMargins(0, 0, 0, 0)
        self._rows_layout.setSpacing(0)
        self._rows_layout.addStretch(1)
        self.view.setWidget(self.content)
        # setWidget 会自动开启正文填底，须恢复透明以透出宿主的主题材质。
        self.content.setAutoFillBackground(False)
        self.view.viewport().setAutoFillBackground(False)
        self.view.installEventFilter(self)
        self.view.viewport().installEventFilter(self)
        self._layout.addWidget(self.view, 1)
        self._escape = QShortcut(QKeySequence(Qt.Key.Key_Escape), self)
        self._escape.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self._escape.setEnabled(False)
        self._escape.activated.connect(lambda: self.set_expanded("", None))
        BaseStyles.ui_font_changed.connect(self._sync_theme_state)
        BaseStyles.theme_changed.connect(self._sync_theme_state)
        BaseStyles.accent_color_changed.connect(self._sync_theme_state)
        self._sync_theme_state()

    @property
    def record_keys(self) -> tuple[str, ...]:
        """返回当前显示顺序；读取不改变任务、选择或详情状态。"""
        return self._order

    @property
    def selected_key(self) -> str:
        """返回本表当前选择，和外部阅读器独立保留的任务身份无关。"""
        return self._selected_key

    def has_card(self, key: str) -> bool:
        """已筛除的卡片也可直接复用，预建时不再重复创建。"""
        return key in self.rows or key in self._filtered_rows

    def prepare_card(self, record: TaskRowData) -> None:
        """只准备控件，保留隐藏状态，待最新快照统一提交顺序、样式与焦点链。"""
        if not self.has_card(record.key):
            row = self._create_row(record)
            row.hide()
            self._filtered_rows[record.key] = row

    def _create_row(self, record: TaskRowData) -> TaskRow:
        row = TaskRow(record, self.content)
        row.title.setCheckable(not self._external_details)
        row.title.setAccessibleDescription(
            tr("查看任务详情") if self._external_details else tr("展开任务详情")
        )
        row.activated.connect(self._toggle)
        row.selected.connect(self.select_row)
        row.navigate_requested.connect(self._navigate)
        row.cancel_requested.connect(self.cancel_requested)
        row.stop_requested.connect(self.stop_requested)
        row.reveal.geometry_changed.connect(self._reflow)
        return row

    def set_rows(
        self, records: tuple[TaskRowData, ...], *, retained_keys: Collection[str] = (),
    ) -> None:
        """仅复用仍在源快照中但被搜索筛掉的卡片，真实淘汰前先归还共享阅读器。"""
        # 筛选结果不变时，底层归档和会话仍可能淘汰，不能等下次修改搜索词再释放。
        for key in self._filtered_rows.keys() - retained_keys:
            self._filtered_rows.pop(key).deleteLater()
        if (tuple(record.key for record in records) == self._order
                and all(self.rows[record.key].data == record for record in records)):
            return
        keys = {record.key for record in records}
        # 跨日期插入、移除上方卡片时保持正在阅读的卡头在视口中的纵向位置。
        anchor = self.rows.get(self.expanded_key) if self.expanded_key in keys else None
        viewport = self.view.viewport()
        old_y = anchor.header.mapTo(viewport, anchor.header.rect().topLeft()).y() if anchor else 0
        if self.expanded_key and self.expanded_key not in keys:
            self.set_expanded("", None)
        for key in self.rows.keys() - keys:
            row = self.rows.pop(key)
            self._rows_layout.removeWidget(row)
            row.hide()
            if key in retained_keys:
                self._filtered_rows[key] = row
            else:
                row.deleteLater()
        if self._selected_key not in keys:
            self._selected_key = ""
        for index, record in enumerate(records):
            row = self.rows.get(record.key)
            if row is None and record.key in self._filtered_rows:
                row = self.rows[record.key] = self._filtered_rows.pop(record.key)
            if row is None:
                self.rows[record.key] = row = self._create_row(record)
            elif row.data != record:
                row.update_data(record)
            if self._rows_layout.indexOf(row) != index:
                self._rows_layout.insertWidget(index, row)
            row.date_label.setVisible(
                bool(record.day) and (index == 0 or record.day != records[index - 1].day)
            )
            row.set_presentation(
                selected=record.key == self._selected_key,
                last=index + 1 == len(records) or records[index + 1].day != record.day,
            )
            row.show()
        self._order = tuple(record.key for record in records)
        self._reflow()
        if anchor is not None:
            bar = self.view.verticalScrollBar()
            offset = anchor.header.mapTo(viewport, anchor.header.rect().topLeft()).y() - old_y
            if offset:
                bar.setValue(bar.value() + offset)
        # 原生 Tab 顺序跟随当前行顺序，真实按钮仍由 Qt 提供可访问操作。
        controls = [
            button
            for key in self._order
            for button in (
                self.rows[key].title,
                self.rows[key].cancel,
            )
        ]
        for first, second in zip(controls, controls[1:]):
            QWidget.setTabOrder(first, second)

    def select_row(self, key: str, *, focus: bool = False) -> None:
        """只更新表内选择；聚焦导航时确保入口可见，不执行任务或停止动作。"""
        if key not in self.rows:
            return
        self._selected_key = key
        for name in self._order:
            self.rows[name].set_presentation(selected=name == key)
        if focus:
            row = self.rows[key]
            row.setFocus(Qt.FocusReason.OtherFocusReason)
            self.view.ensureWidgetVisible(row.title, 0, 4)

    def _navigate(self, key: str, direction: int) -> None:
        if not self._order:
            return
        index = self._order.index(key) if key in self._order else -1
        if direction == Qt.Key.Key_Home:
            index = 0
        elif direction == Qt.Key.Key_End:
            index = len(self._order) - 1
        else:
            index = max(
                0, min(len(self._order) - 1, index + (1 if direction == Qt.Key.Key_Down else -1))
            )
        self.select_row(self._order[index], focus=True)

    def _toggle(self, key: str) -> None:
        self.select_row(key)
        if key == self.expanded_key:
            self.set_expanded("")
            return
        if self._external_details:
            self.detail_requested.emit(key)
            return
        self.set_expanded(key)

    def set_expanded(self, key: str, detail: QWidget | None = None) -> None:
        """在原行挂载既有阅读器；收起或筛掉记录只归还控件，不取消任务。"""
        if key and key not in self.rows:
            return
        changed = key != self.expanded_key
        if changed and self.expanded_key in self.rows:
            old = self.rows[self.expanded_key]
            old.reveal.set_expanded(False, animated=False)
            old.title.setChecked(False)
            old.title.setCheckable(not self._external_details)
            old.title.setAccessibleDescription(tr("展开任务详情"))
            if self._detail is not None:
                old.detail_layout.removeWidget(self._detail)
                self._detail.hide()
                self._detail.setParent(self)
                self._detail = None
        self.expanded_key = key
        self._escape.setEnabled(bool(key))
        if key:
            row = self.rows[key]
            row.title.setCheckable(True)
            row.title.setChecked(True)
            row.title.setAccessibleDescription(tr("收起任务详情"))
            if detail is not None and detail is not self._detail:
                self._detail = detail
                row.detail_layout.addWidget(detail)
                detail.show()
            row.reveal.set_expanded(self._detail is not None, animated=False)
        self._reflow()
        if changed:
            self.expanded_changed.emit(key)

    def eventFilter(self, watched, event) -> bool:
        if watched is self.view.viewport() and event.type() == QEvent.Type.Resize:
            self._reflow()
        if (
            watched is self.view
            and isinstance(event, QKeyEvent)
            and event.type() == QEvent.Type.KeyPress
        ):
            if event.key() in (Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_Home, Qt.Key.Key_End):
                self._navigate(self._selected_key, event.key())
                return True
            if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
                if self._selected_key:
                    self._toggle(self._selected_key)
                return True
        return super().eventFilter(watched, event)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._reflow()

    def _sync_theme_state(self, *_args) -> None:
        for row in chain(self.rows.values(), self._filtered_rows.values()):
            row.sync_style()
        self._reflow()

    def _reflow(self) -> None:
        if not hasattr(self, "view") or self._reflowing:
            return
        self._reflowing = True
        try:
            width = self.view.viewport().width()
            for row in self.rows.values():
                row.arrange(width)
            self.content.setMinimumHeight(sum(row.height() for row in self.rows.values()))
            self._rows_layout.activate()
        finally:
            self._reflowing = False
