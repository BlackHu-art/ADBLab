"""任务中心的时间线；真实卡片管理展示与选择，不拥有执行资源。"""

from __future__ import annotations

import sys
from bisect import bisect_left, bisect_right
from collections.abc import Collection, Iterator, Mapping
from dataclasses import dataclass

from PySide6.QtCore import (
    QAbstractAnimation,
    QCoreApplication,
    QEvent,
    QPointF,
    QRect,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import QColor, QFont, QKeyEvent, QKeySequence, QPainter, QPen, QShortcut
from PySide6.QtWidgets import QApplication, QFrame, QGridLayout, QSizePolicy, QVBoxLayout, QWidget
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

_NAVIGATION_KEYS = (
    Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_Home, Qt.Key.Key_End,
    Qt.Key.Key_PageUp, Qt.Key.Key_PageDown,
)
_ACTIVATION_KEYS = (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space)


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
    static_result: bool = False

    @property
    def status_text(self) -> str:
        """百分比仅来自 Operation 快照，不为普通命令估算进度。"""
        return self.state if self.progress is None else f"{self.state} {self.progress}%"

    @property
    def reusable(self) -> bool:
        """只允许来源明确标记的静态结果复用控件，不能根据已翻译的状态或颜色猜测。"""
        return (
            self.static_result and not self.unread and not self.cancellable and not self.cancelling
            and not self.stop_action and not self.stop_revision and self.progress is None
        )


@dataclass(frozen=True, slots=True)
class _HeaderLayout:
    """同一份测量用于累计滚动高度和摆放真实卡片。"""

    height: int
    left: int
    right: int
    separate: bool
    title: QRect
    unread: QRect
    time: QRect
    target: QRect
    status: QRect
    scope: QRect
    cancel: QRect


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

    def required_width(self, text: str | None = None) -> int:
        value = self._full_text if text is None else text
        text_width = self.fontMetrics().horizontalAdvance(value)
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
        self.keep_identity = False
        # 方向键和点击聚焦整行；常规 Tab 链只经过标题和当前可用的动作。
        self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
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
        for button in (self.title, self.cancel):
            # Cocoa 默认键盘导航会跳过仅有 TabFocus 的按钮，行内动作需真实可达。
            button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            button.pressed.connect(self._select_pressed)
            button.installEventFilter(self)
        self._title_gesture = TaskActionGesture(
            self.title, lambda: (self.data.key, False, ""), admission=lambda: not self.isHidden(),
        )
        self._title_gesture.activated.connect(lambda key, *_: self.activated.emit(key))
        self._cancel_gesture = TaskActionGesture(
            self.cancel,
            lambda: (self.data.key, self.data.stop_action, self.data.stop_revision),
            admission=lambda: not self.isHidden(),
        )
        self._cancel_gesture.activated.connect(self._dispatch_cancel)
        self.update_data(data)
        self.sync_style()

    def _select_pressed(self) -> None:
        if not self.isHidden():
            self.selected.emit(self.data.key)

    def _dispatch_cancel(self, key: str, stop_action: bool, revision: str) -> None:
        """点击完成只使用按下时显示的身份，刷新后的运行版本不能承接旧手势。"""
        if stop_action:
            self.stop_requested.emit(key, revision)
        else:
            self.cancel_requested.emit(key)

    @staticmethod
    def _discard_posted_actions(control: QWidget) -> None:
        """只撤销旧任务尚未开始的输入。已按下的手势由 TaskActionGesture 按原身份释放。"""
        for kind in (
            QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick, QEvent.Type.KeyPress,
        ):
            QCoreApplication.removePostedEvents(control, kind)
        if isinstance(control, TransparentPushButton):
            # 私有按钮的排队 click 只能用于原任务，不能清空整行或业务对象的事件队列。
            QCoreApplication.removePostedEvents(control, QEvent.Type.MetaCall)

    def update_data(self, data: TaskRowData) -> None:
        old = self.data
        if old.key != data.key:
            self._discard_posted_actions(self)
            self._discard_posted_actions(self.title)
        if (
            old.key != data.key or old.stop_action != data.stop_action
            or old.stop_revision != data.stop_revision or old.cancellable != data.cancellable
            or old.cancelling != data.cancelling
        ):
            self._discard_posted_actions(self.cancel)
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
        if old.tone != data.tone:
            self._sync_status_color()

    def _sync_status_color(self) -> None:
        """跨屏复用仅需重绘状态和时间线，避免因状态色变化重新解析整行字体。"""
        key = task_status_color(self.data.tone)
        self.status.setTextColor(
            QColor(BaseStyles.color_for("Light", key)), QColor(BaseStyles.color_for("Dark", key)),
        )
        self.update()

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
        apply_font_role(self.status, FontRole.UI_SMALL)
        self._sync_status_color()
        _set_weight(self.status, status)
        side = max(30, self.title.fontMetrics().height() + 8)
        # 测量用的首行可能不带操作。两种动作统一按较长译文留位，任意首行高度都一致。
        fm = self.cancel.fontMetrics()
        padding = self.cancel.sizeHint().width() - fm.horizontalAdvance(self.cancel.text())
        text_w = max(fm.horizontalAdvance(tr("取消")), fm.horizontalAdvance(tr("停止")))
        self.cancel.setFixedSize(max(side, text_w + padding), side)

    def set_presentation(self, *, selected: bool, last: bool | None = None) -> None:
        """同日卡片之间延续事件线，跨日或末项在卡片底部截止。"""
        if last is None:
            last = self._last
        if (selected, last) != (self.card.selected, self._last):
            self.card.selected, self._last = selected, last
            self.card.update()
            self.update()

    def measure_header(self, data: TaskRowData, width: int) -> _HeaderLayout:
        """用当前字体一次计算卡头各区域，未显示的记录也复用相同测量。"""
        fm = self.time.fontMetrics()
        text_h = fm.height() + 4
        title_fm = self.title.fontMetrics()
        line_h = max(22, title_fm.height() + 5, text_h + 2)
        left, right = (12, 12) if width < 400 else (14, 16)
        end = max(left, width - self._TIMELINE_WIDTH - right)
        cancel_w = self.cancel.width() + 6 if data.cancellable else 0
        badge_w = self.status.required_width(data.status_text)
        time_w = fm.horizontalAdvance(data.time_text) + 4 if data.time_text else 0
        unread_w = self.unread.sizeHint().width() + 4 if data.unread else 0
        title_w = title_fm.horizontalAdvance(data.title) + 10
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
        title = QRect(left - 2, top, name_w, line_h)
        x = left + name_w
        unread = QRect(x, top, unread_w, line_h)
        x += unread_w
        y = top + line_h
        if stacked_time and time_w:
            clock = QRect(left, y, min(room, time_w), text_h)
            y += text_h
        else:
            clock = QRect(x + 6, top, time_w, line_h)
        scope_w = fm.horizontalAdvance(data.scope) + 4 if data.scope else 0
        if separate:
            badge_y = y + text_h + 6
            target = QRect(left, y, room, text_h)
            y = badge_y + line_h
        else:
            if not scope_w:
                badge_y += text_h // 2
            trailing = scope_w or (badge_w + cancel_w)
            target = QRect(left, y, max(0, room - trailing - 12), text_h)
            y += text_h
        cancel = QRect()
        if cancel_w and room < badge_w + cancel_w:
            cancel = QRect(end - self.cancel.width(), y + 3,
                           self.cancel.width(), self.cancel.height())
            y += self.cancel.height() + 4
            cancel_w = 0
        badge_w = min(badge_w, max(0, room - cancel_w))
        badge_x = end - cancel_w - badge_w
        status = QRect(badge_x, badge_y, badge_w, line_h)
        if cancel_w:
            cancel = QRect(end - self.cancel.width(),
                           badge_y + (line_h - self.cancel.height()) // 2,
                           self.cancel.width(), self.cancel.height())
        if separate and scope_w:
            scope_room = max(0, badge_x - left - 6)
            if scope_room < scope_w:
                scope = QRect(left, badge_y + line_h, max(0, room - (
                    self.cancel.width() + 4 if not cancel_w and data.cancellable else 0
                )), text_h)
                y = max(y, badge_y + line_h + text_h)
            else:
                scope = QRect(left, badge_y, scope_room, line_h)
        else:
            scope = QRect(end - scope_w, y - text_h, scope_w, text_h)
        return _HeaderLayout(
            y + top, left, right, separate, title, unread, clock, target, status, scope, cancel,
        )

    def arrange(self, parts: _HeaderLayout) -> None:
        """只为真实卡片更新控件，时间和状态独占区域，窄窗按钮保留独立命中。"""
        left, right = parts.left, parts.right
        self.header.setFixedHeight(parts.height)
        self.time.setVisible(bool(self.data.time_text))
        self.scope.setAlignment(Qt.AlignmentFlag.AlignVCenter | (
            Qt.AlignmentFlag.AlignLeft if parts.separate else Qt.AlignmentFlag.AlignRight
        ))
        self.title.setGeometry(parts.title)
        self.unread.setGeometry(parts.unread)
        self.time.setGeometry(parts.time)
        self.target.setGeometry(parts.target)
        self.status.setGeometry(parts.status)
        self.scope.setGeometry(parts.scope)
        if self.data.cancellable:
            self.cancel.setGeometry(parts.cancel)
        # 卡头下方已有留白，展开正文只补底部间距，避免两个布局叠加。
        if self.detail_layout.contentsMargins().left() != left:
            self.detail_layout.setContentsMargins(left, 0, right, spacing("md"))
        date_h = 0 if self.date_label.isHidden() else self.date_label.sizeHint().height()
        self.setFixedHeight(date_h + self.header.height() + self.reveal.height() + 9)

    def park(self) -> None:
        """临时移出视口时撤销旧手势，筛选恢复后只能响应新的按压。"""
        self._pointer_pressed = False
        self._title_gesture.cancel_pending()
        self._cancel_gesture.cancel_pending()
        self.hide()
        # 隐藏会触发 leave。离屏后直接完成悬停淡出，下一条记录复用时从常态色开始。
        animation = self.card.backgroundColorAni
        if not self.card.isHover and animation.state() == QAbstractAnimation.State.Running:
            animation.setCurrentTime(animation.duration())

    def hideEvent(self, event) -> None:
        # 整页隐藏时也撤销尚未开始的点击，避免重新显示后旧输入生效。
        self._pointer_pressed = False
        for control in (self, self.title, self.cancel):
            self._discard_posted_actions(control)
        super().hideEvent(event)

    def has_input(self, focus: QWidget | None, grabber: QWidget | None) -> bool:
        """拖出按钮后 isDown 可变为假，直到释放仍要保留原任务和鼠标归属。"""
        return (
            self._pointer_pressed or self.title.isDown() or self.cancel.isDown()
            or self.title.isPressed or self.cancel.isPressed or self.card.isPressed
            or any(w is self or (w is not None and self.isAncestorOf(w)) for w in (focus, grabber))
        )

    def can_rebind(self) -> bool:
        """只复用没有对外引用、详情、鼠标交互或悬停动画的静态结果行。"""
        return (
            not self.keep_identity and self.data.reusable
            and not self.title.isChecked() and not self.reveal.expanded
            and not self.detail_layout.count() and not self.underMouse()
            and not self.title.isHover and not self.card.isHover
            and self.card.backgroundColorAni.state() == QAbstractAnimation.State.Stopped
        )

    def focusNextPrevChild(self, next_: bool) -> bool:
        if (
            (self.hasFocus() or self.title.hasFocus() or self.cancel.hasFocus())
            and self.header.visibleRegion().isEmpty()
        ):
            key = Qt.Key.Key_Tab if next_ else Qt.Key.Key_Backtab
            self.navigate_requested.emit(self.data.key, key)
            return True
        if next_ and self.hasFocus():
            self.title.setFocus(Qt.FocusReason.TabFocusReason)
            return True
        return super().focusNextPrevChild(next_)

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
        if isinstance(event, QKeyEvent) and event.type() == QEvent.Type.KeyPress:
            if watched is self.detail_host and (
                event.key() in _ACTIVATION_KEYS or event.key() in _NAVIGATION_KEYS
            ):
                event.accept()
                return True
            if event.key() in _NAVIGATION_KEYS:
                self.navigate_requested.emit(self.data.key, event.key())
                return True
            if event.key() in _ACTIVATION_KEYS and event.isAutoRepeat():
                return True
            if watched is self.cancel and event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                self.cancel.click()
                return True
        return super().eventFilter(watched, event)

    def keyPressEvent(self, event) -> None:
        if event.key() in _ACTIVATION_KEYS:
            if not event.isAutoRepeat() and not self.isHidden():
                self.activated.emit(self.data.key)
            event.accept()
        elif event.key() in _NAVIGATION_KEYS:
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


class _TimelineRows(Mapping[str, TaskRow]):
    """列表的逻辑顺序始终完整，显式读取某行时才向视口申请真实控件。"""

    def __init__(self, table: TaskTable):
        self._table = table

    def __len__(self) -> int:
        return len(self._table.record_keys)

    def __iter__(self) -> Iterator[str]:
        return iter(self._table.record_keys)

    def __contains__(self, key: object) -> bool:
        return key in self._table._records

    def __getitem__(self, key: str) -> TaskRow:
        # 外部阅读器和调用方可能保存按钮用于归还焦点或延迟点击，不能改绑其身份。
        row = self._table._ensure_row(key)
        row.keep_identity = True
        return row


class TaskTable(QWidget):
    """按日期分组的单列时间线，保留可访问按钮和原有的阅读、停止信号。"""

    # 本次操作最多保留 20 条终态，未读的不能改绑。另留上下各两条预取余量。
    _RECENT_ROWS = 20
    _PREFETCH_MARGIN = 4

    expanded_changed = Signal(str)
    detail_requested = Signal(str)
    cancel_requested = Signal(str)
    stop_requested = Signal(str, str)

    def __init__(self, parent=None, *, external_details: bool = False):
        super().__init__(parent)
        self.rows = _TimelineRows(self)
        self._records: dict[str, TaskRowData] = {}
        self._identity_count = 0
        self._cards: dict[str, TaskRow] = {}
        self._index: dict[str, int] = {}
        self._offsets: list[int] = []
        self._date_height = 0
        self._tab_keys: tuple[str, ...] = ()
        self._headers: dict[str, _HeaderLayout] = {}
        self._header_width = 0
        self.expanded_key = ""
        self._external_details = external_details
        self._detail: QWidget | None = None
        self._order: tuple[str, ...] = ()
        self._selected_key = ""
        self._reflowing = False
        self._filling = False
        self._prefetch = QTimer(self)
        self._prefetch.setSingleShot(True)
        self._prefetch.timeout.connect(self._prepare_next_card)
        self._closed = False
        self._prefetch_enabled = True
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
        self.view.setWidget(self.content)
        # setWidget 会自动开启正文填底，须恢复透明以透出宿主的主题材质。
        self.content.setAutoFillBackground(False)
        self.view.viewport().setAutoFillBackground(False)
        self.view.verticalScrollBar().valueChanged.connect(self._fill_viewport)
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

    def set_rows(
        self, records: tuple[TaskRowData, ...], *, retained_keys: Collection[str] = (),
        reset_scroll: bool = False,
    ) -> None:
        """搜索从首条结果开始，后台推送尽量保留正在阅读的卡头在屏幕上的位置。"""
        keys = tuple(record.key for record in records)
        if keys == self._order and all(self._records[item.key] == item for item in records):
            self._discard_expired(retained_keys)
            if reset_scroll:
                self.view.verticalScrollBar().setValue(0)
            return
        index = {key: i for i, key in enumerate(keys)}
        if self.expanded_key and self.expanded_key not in index:
            self.set_expanded("", None)
        anchor = None if reset_scroll else self._reading_anchor(index)
        if self._selected_key not in index:
            self._selected_key = ""
        previous = self._records
        self._records = {record.key: record for record in records}
        self._identity_count = sum(not record.reusable for record in records)
        self._order, self._index = keys, index
        self._discard_expired(retained_keys)
        self._reflow(anchor=anchor, reset_scroll=reset_scroll, previous=previous)

    def _reading_anchor(self, incoming: Mapping[str, int]) -> tuple[str, int] | None:
        """只从屏内选取仍存在的身份。留在顶部看最新记录，拖动时位置归滑块控制。"""
        bar = self.view.verticalScrollBar()
        top = bar.value()
        if (
            not top or not self.isVisible() or not self._offsets
            or bar.isSliderDown() or self.view.delegate.vScrollBar.isSliderDown()
        ):
            return None
        start = max(0, bisect_right(self._offsets, top) - 1)
        end = bisect_left(self._offsets, top + self.view.viewport().height())
        focus = self.window().focusWidget()
        anchor = None
        for i in range(start, end):
            key = self._order[i]
            if key not in incoming or (key != self.expanded_key and self._header_bottom(i) <= top):
                continue
            row = self._cards.get(key)
            if key == self.expanded_key:
                anchor = i
                break
            if anchor is None or (
                focus is not None and row is not None and (row is focus or row.isAncestorOf(focus))
            ):
                anchor = i
        if anchor is None:
            return None
        return self._order[anchor], self._header_top(anchor) - top

    def _discard_expired(self, retained: Collection[str]) -> None:
        for key in self._cards.keys() - self._records.keys():
            row = self._cards[key]
            if not row.isHidden():
                row.park()
            if key not in retained:
                self._cards.pop(key).deleteLater()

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
        self._cards[record.key] = row
        return row

    def _first_in_day(self, index: int) -> bool:
        day = self._records[self._order[index]].day
        return bool(day) and (index == 0 or day != self._records[self._order[index - 1]].day)

    def _ensure_row(self, key: str) -> TaskRow:
        record = self._records[key]
        index = self._index[key]
        row = self._cards.get(key) or self._create_row(record)
        if row.data != record:
            row.update_data(record)
        row.title.setChecked(key == self.expanded_key)
        row.date_label.setVisible(self._first_in_day(index))
        row.set_presentation(
            selected=key == self._selected_key,
            last=(index + 1 == len(self._order)
                  or self._records[self._order[index + 1]].day != record.day),
        )
        width = self.view.viewport().width()
        row.arrange(self._headers.get(key) or row.measure_header(record, width))
        y = self._offsets[index] if index < len(self._offsets) else 0
        row.setGeometry(0, y, width, row.height())
        row.show()
        return row

    def _fill_viewport(self, *_args) -> None:
        """新卡片构造时布局可能同步改变滚动范围，待本轮注册完再补齐最终视口。"""
        if (
            self._closed or self._filling or not self.isVisible()
            or len(self._offsets) != len(self._order)
        ):
            return
        self._filling = True
        try:
            bar = self.view.verticalScrollBar()
            while True:
                top = bar.value()
                self._fill_at(top)
                if top == bar.value():
                    break
        finally:
            self._filling = False

    def _fill_at(self, top: int) -> None:
        """先保留同身份、预取与交互中的控件，再以闲置卡片补齐新视口。"""
        bottom = top + self.view.viewport().height()
        start = max(0, bisect_right(self._offsets, top) - 3)
        end = bisect_right(self._offsets, bottom) + 2
        needed = set(self._order[start:end])
        if self.expanded_key:
            needed.add(self.expanded_key)
        focus = self.window().focusWidget()
        grabber = QWidget.mouseGrabber()
        # 右键菜单在嵌套事件循环内仍可能回调原行。搜索和重排也只按原身份恢复。
        popup = QApplication.activePopupWidget()
        owner = popup.parentWidget() if popup is not None else None
        reuse = not self._reflowing and popup is None
        idle = []
        for key, row in self._cards.items():
            if key not in self._records:
                continue
            if row.has_input(focus, grabber) or (
                owner is not None and (owner is row or row.isAncestorOf(owner))
            ):
                needed.add(key)
            if key in needed:
                continue
            if not row.isHidden():
                row.park()
            if reuse and key != self._selected_key and row.can_rebind():
                idle.append(key)
        visible = tuple(sorted(needed, key=self._index.__getitem__))
        for key in visible:
            row = self._cards.get(key)
            if row is None and idle and self._records[key].reusable:
                self._cards[key] = self._cards.pop(idle.pop())
            if self._reflowing or row is None or row.isHidden():
                self._ensure_row(key)
        if self._tab_keys != visible:
            self._tab_keys = visible
            controls: list[QWidget] = []
            for key in visible:
                row = self._cards[key]
                # 行本身仅点击或方向键可聚焦，但逆向 Tab 也应回到上一张卡片。
                controls.extend((row, row.title, row.cancel))
                if key == self.expanded_key and self._detail is not None:
                    controls.extend(
                        w for w in (self._detail, *self._detail.findChildren(QWidget))
                        if w.focusPolicy() & Qt.FocusPolicy.TabFocus
                    )
            for first, second in zip(controls, controls[1:]):
                QWidget.setTabOrder(first, second)
        # 避免在首屏与归档之间反复跳转时，淘汰刚离屏的操作又同步重建。
        limit = self._card_limit()
        for key in tuple(self._cards):
            if len(self._cards) <= limit:
                break
            if key not in needed:
                self._cards.pop(key).deleteLater()
        self._prefetch.stop()
        if (
            self._prefetch_enabled and not top and not self.window().isMinimized()
            and len(self._cards) < min(limit, len(self._order))
        ):
            self._prefetch.start(100)

    def _card_limit(self) -> int:
        """会话和在途任务也须保留身份，超出普通操作预算时至多再留一屏。"""
        # 窄窗首屏的会话卡头更高，按中段含预取行的屏容量保留，避免滚回顶部时提前淘汰。
        screen = len(self._tab_keys) + self._PREFETCH_MARGIN
        extra = min(screen, max(0, self._identity_count - self._RECENT_ROWS))
        return screen + self._RECENT_ROWS + extra

    def _prepare_next_card(self) -> None:
        """首屏停留后每轮只准备一张卡，避免首次翻页集中构造。"""
        if (
            not self._prefetch_enabled or not self.isVisible() or self.window().isMinimized()
            or not self._tab_keys
            or self.view.verticalScrollBar().value() or QApplication.activePopupWidget() is not None
        ):
            return
        # 跳至中段时，顶部也要预取两行，半行露出和首个日期标题还会多占两个位置。
        limit = self._card_limit()
        if len(self._cards) >= limit or sum(
            row.can_rebind() for key, row in self._cards.items()
            if key in self._records and key != self._selected_key
        ) >= len(self._tab_keys) + self._PREFETCH_MARGIN:
            return
        for key in self._order[:limit]:
            if key not in self._cards:
                self._create_row(self._records[key])
                # 构造卡片本身占用数毫秒，交还事件循环后再等半个常规帧。
                self._prefetch.start(8)
                break

    def stop_prefetch(self) -> None:
        """停用空闲预取，仍允许用户滚动时按需创建卡片。"""
        self._prefetch_enabled = False
        self._prefetch.stop()

    def shutdown(self) -> None:
        """页面关闭后拦截晚到的布局和导航事件，不再为已退出的任务页建卡。"""
        self._closed = True
        self.stop_prefetch()

    def hideEvent(self, event) -> None:
        self._prefetch.stop()
        super().hideEvent(event)

    def _header_top(self, index: int) -> int:
        date = self._date_height if self._first_in_day(index) else 0
        return self._offsets[index] + date

    def _header_bottom(self, index: int) -> int:
        return self._header_top(index) + self._headers[self._order[index]].height

    def select_row(self, key: str, *, focus: bool = False) -> None:
        """只更新表内选择；聚焦导航时确保入口可见，不执行任务或停止动作。"""
        if self._closed or key not in self.rows:
            return
        self._selected_key = key
        for name, card in self._cards.items():
            card.set_presentation(selected=name == key)
        if focus:
            # 重绑卡片的日期标签尚未布局时，Qt 读到的卡头位置可能仍属于上一条记录。
            # 先按累计高度滚到目标，让视口一起准备目标与相邻行，再交接键盘焦点。
            if key in self._headers:
                index = self._index[key]
                bar = self.view.verticalScrollBar()
                height = self.view.viewport().height()
                top = self._offsets[index]
                bottom = self._header_bottom(index)
                if top < bar.value():
                    bar.setValue(max(top, bottom - height))
                elif bottom > bar.value() + height:
                    bar.setValue(bottom - height)
            row = self._ensure_row(key)
            row.setFocus(Qt.FocusReason.OtherFocusReason)

    def _navigate(self, key: str, direction: int) -> None:
        if self._closed or not self._order:
            return
        index = self._index.get(key, -1)
        step = self.view.viewport().height()
        bar = self.view.verticalScrollBar()
        top = bar.value()
        # 滚轮和拖动滚动条不会转移焦点，离屏的旧焦点不参与定位。
        if self._offsets and index >= 0 and (
            self._offsets[index] >= top + step or self._header_bottom(index) <= top
        ):
            index = -1
        if direction == Qt.Key.Key_Home:
            index = 0
        elif direction == Qt.Key.Key_End:
            index = len(self._order) - 1
        elif direction in (Qt.Key.Key_PageDown, Qt.Key.Key_PageUp) and self._offsets:
            # 按真实行高翻页，分组标题和展开内容同样计入距离。每次至少前进一条。
            origin = self._offsets[index] if index >= 0 else top
            if direction == Qt.Key.Key_PageDown:
                target = max(index + 1, bisect_right(self._offsets, origin + step) - 1)
                index = min(len(self._order) - 1, target)
            else:
                target = bisect_left(self._offsets, origin - step)
                index = max(0, min(index - 1, target) if index >= 0 else target)
            # 反向翻页同样保持原卡片在屏幕里的相对位置，而非仅滑出一行。
            bar.setValue(top + self._offsets[index] - origin)
        elif index < 0 and self._offsets:
            if direction in (Qt.Key.Key_Up, Qt.Key.Key_Backtab):
                index = bisect_right(self._offsets, top + step) - 1
                if index > 0 and self._header_bottom(index) > top + step:
                    index -= 1
            else:
                index = min(len(self._order) - 1, bisect_left(self._offsets, top))
        else:
            index = max(
                0, min(len(self._order) - 1, index + (1 if direction == Qt.Key.Key_Down else -1))
            )
        self.select_row(self._order[index], focus=True)
        if direction in (Qt.Key.Key_Tab, Qt.Key.Key_Backtab):
            self._cards[self._order[index]].title.setFocus(Qt.FocusReason.TabFocusReason)

    def _toggle(self, key: str) -> None:
        if self._closed:
            return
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
        if changed or detail is not self._detail:
            self._tab_keys = ()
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
            if event.key() in _NAVIGATION_KEYS:
                self._navigate(self._selected_key, event.key())
                return True
            if event.key() in _ACTIVATION_KEYS:
                if self._selected_key and not event.isAutoRepeat():
                    self._toggle(self._selected_key)
                return True
        return super().eventFilter(watched, event)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._reflow()

    def _sync_theme_state(self, *_args) -> None:
        for row in self._cards.values():
            row.sync_style()
        self._reflow()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._reflow()

    def _reflow(
        self, *, anchor: tuple[str, int] | None = None, reset_scroll: bool = False,
        previous: Mapping[str, TaskRowData] | None = None,
    ) -> None:
        if not hasattr(self, "view") or self._closed or self._reflowing:
            return
        self._reflowing = True
        try:
            cached, self._headers = self._headers, {}
            if not self._order:
                self._offsets = []
                self._tab_keys = ()
                self.content.setMinimumHeight(0)
                return
            if not self.isVisible():
                self._offsets = []
                for key in self._cards.keys() & self._records.keys():
                    row = self._cards[key]
                    if not row.isHidden() and row.data != self._records[key]:
                        row.update_data(self._records[key])
                return
            width = self.view.viewport().width()
            # 由真实卡片提供当前字体和控件尺寸，未显示的卡片只占一段滚动高度。
            sample = next(iter(self._cards.values()), None)
            if sample is None:
                sample = self._create_row(self._records[self._order[0]])
            offsets = []
            total = 0
            self._date_height = sample.date_label.sizeHint().height()
            # 仅数据推送可以沿用其他卡头的测量。主题、字体与窗口尺寸变化仍整表重算。
            reuse = previous if width == self._header_width else None
            self._header_width = width
            for i, key in enumerate(self._order):
                offsets.append(total)
                record = self._records[key]
                header = cached.get(key) if reuse and reuse.get(key) == record else None
                if header is None:
                    header = sample.measure_header(record, width)
                self._headers[key] = header
                total += header.height + 9
                if self._first_in_day(i):
                    total += self._date_height
                if key == self.expanded_key and key in self._cards:
                    total += self._cards[key].reveal.height()
            self._offsets = offsets
            self.content.setMinimumHeight(total)
            if reset_scroll:
                self.view.verticalScrollBar().setValue(0)
            elif anchor is not None:
                key, y = anchor
                self.view.verticalScrollBar().setValue(self._header_top(self._index[key]) - y)
            self._fill_viewport()
        finally:
            self._reflowing = False
