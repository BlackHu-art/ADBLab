"""设备概览内的连接视图；配对任务和进程仍归主窗口协调器所有。"""

from __future__ import annotations

import math
import re
import time
from uuid import uuid4

from PySide6.QtCore import (
    QEasingCurve,
    QEvent,
    QPoint,
    QRect,
    QSignalBlocker,
    QSize,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QFocusEvent,
    QFontMetricsF,
    QImage,
    QKeySequence,
    QPainter,
    QPixmap,
    QShortcut,
)
from PySide6.QtWidgets import (
    QApplication,
    QBoxLayout,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLayout,
    QLineEdit,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    BodyLabel,
    FlowLayout,
    FluentIcon,
    HyperlinkButton,
    IconWidget,
    IndeterminateProgressRing,
    LineEdit,
    PushButton,
    SmoothScrollArea,
    StrongBodyLabel,
    TransparentPushButton,
    VerticalSeparator,
)
from shiboken6 import isValid

from gui.i18n import tr
from gui.styles import BaseStyles, FontRole
from gui.styles.fluent import (
    apply_focus_indicator,
    apply_font_role,
    apply_label_role,
    use_smooth_scroll,
)
from gui.widgets.adaptive_navigation import AdaptiveNavigation
from gui.widgets.frame_animation import FrameAnimation
from utils.adb_targets import normalize_adb_connect_target


def _connection_button(icon, text, parent, *, primary=False):
    """连接区沿用 Fluent 透明按钮，主要操作用主题色并保留键盘焦点反馈。"""
    button = HyperlinkButton(parent) if primary else TransparentPushButton(parent)
    button.setText(tr(text))
    button.setIcon(icon)
    button.setToolTip(tr(text))
    # 点击后焦点跟随操作，只有从键盘进入时才绘制焦点框。
    button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
    apply_focus_indicator(button, keyboard_only=True)
    return button


class _EqualHeightStack(QStackedWidget):
    """各页共享当前宽度下的自然高度，隐藏页不限制面板最小宽度。"""

    def hasHeightForWidth(self):
        return True

    def heightForWidth(self, width):
        margins = self.contentsMargins()
        width = max(1, width - margins.left() - margins.right())
        heights = []
        for index in range(self.count()):
            page = self.widget(index)
            layout = page.layout()
            assert layout is not None
            value = layout.totalHeightForWidth(width)
            heights.append(
                max(
                    layout.minimumSize().height(),
                    value if value >= 0 else layout.sizeHint().height(),
                )
            )
        return max(heights, default=0) + margins.top() + margins.bottom()

    def sizeHint(self):
        return QSize(600, self.heightForWidth(max(1, self.width())))

    def minimumSizeHint(self):
        return QSize(0, self.heightForWidth(max(1, self.width())))


class _HistoryText(BodyLabel):
    """历史仅占一行；优先展示地址，完整设备名保留在行提示中。"""

    def __init__(self, name, endpoint, parent):
        self._name = name
        self._endpoint = endpoint
        super().__init__(parent)
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self._sync_text()

    def _sync_text(self):
        metrics = self.fontMetrics()
        suffix = f" · {self._endpoint}"
        available = max(0, self.width())
        name_width = available - metrics.horizontalAdvance(suffix)
        name = metrics.elidedText(self._name, Qt.TextElideMode.ElideRight, max(0, name_width))
        text = name + suffix if name else self._endpoint
        self.setText(metrics.elidedText(text, Qt.TextElideMode.ElideMiddle, available))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._sync_text()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.FontChange:
            self._sync_text()


class _AddressForm(QWidget):
    """显式提交合法地址；历史记录仅填入输入框，不隐式发起连接。"""

    connect_requested = Signal(str)

    def __init__(self, history, parent):
        super().__init__(parent)
        self.columns = QBoxLayout(QBoxLayout.Direction.LeftToRight, self)
        self.columns.setContentsMargins(0, 0, 0, 0)
        self.columns.setSpacing(24)
        entry = QWidget(self)
        form = QVBoxLayout(entry)
        form.setContentsMargins(0, 0, 0, 0)
        form.setSpacing(10)
        title = StrongBodyLabel(tr("连接已配对的设备"), entry)
        title.setWordWrap(True)
        form.addWidget(title)
        hint = BodyLabel(tr("填写手机无线调试主页上的 IP 地址和端口。"), entry)
        hint.setWordWrap(True)
        form.addWidget(hint)
        label = StrongBodyLabel(tr("设备地址"), entry)
        form.addWidget(label)
        self.entry_row = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        self.address = LineEdit(entry)
        self.address.setMinimumWidth(0)
        self.address.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.address.setAccessibleName(tr("设备地址"))
        self.address.setPlaceholderText("192.168.1.10:37123")
        label.setBuddy(self.address)
        self.connect_button = _connection_button(FluentIcon.CONNECT, "连接", entry, primary=True)
        self.connect_button.setToolTip(tr("校验输入地址并连接无线设备"))
        self.entry_row.addWidget(self.address, 1)
        self.entry_row.addWidget(self.connect_button)
        form.addLayout(self.entry_row)
        self.error_label = BodyLabel("", entry)
        self.error_label.setWordWrap(True)
        feedback_policy = self.error_label.sizePolicy()
        feedback_policy.setRetainSizeWhenHidden(True)
        self.error_label.setSizePolicy(feedback_policy)
        self.error_label.hide()
        form.addWidget(self.error_label)
        form.addStretch()
        self.columns.addWidget(entry, 1)
        self.history_box = QWidget(self)
        history_layout = QVBoxLayout(self.history_box)
        history_layout.setContentsMargins(0, 0, 0, 0)
        history_layout.setSpacing(8)
        history_layout.addWidget(StrongBodyLabel(tr("设备连接历史"), self.history_box))
        self.history_scroll = use_smooth_scroll(SmoothScrollArea(self.history_box))
        self.history_scroll.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Ignored)
        self.history_scroll.setWidgetResizable(True)
        self.history_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.history_scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")
        self.history_scroll.viewport().setAutoFillBackground(False)
        self.history_content = QWidget()
        self.history_layout = QVBoxLayout(self.history_content)
        self.history_layout.setContentsMargins(0, 0, 0, 0)
        self.history_layout.setSpacing(0)
        self.history_scroll.setWidget(self.history_content)
        self.history_content.setAutoFillBackground(False)
        history_layout.addWidget(self.history_scroll, 1)
        self.columns.addWidget(self.history_box, 1)
        self.history_rows = []
        self.connect_button.clicked.connect(self._connect)
        self.address.returnPressed.connect(self._connect)
        self.address.textEdited.connect(lambda _text: self.show_feedback(""))
        self._history = None
        self.set_history(history)

    def set_history(self, history) -> bool:
        """仅历史变更时重建行，返回是否需要为新控件应用字体。"""
        snapshot = tuple(history)
        if snapshot == self._history:
            return False
        while self.history_layout.count():
            item = self.history_layout.takeAt(0)
            if item.widget() is not None:
                item.widget().deleteLater()
        self.history_rows = []
        for name, endpoint in snapshot:
            # 旧列表名称已拼接端点，仅清理精确后缀，不更改历史数据及连接目标。
            name = name.strip()
            if endpoint and name.endswith(endpoint):
                name = name[:-len(endpoint)].rstrip(" ·")
            description = f"{name} · {endpoint}" if name else endpoint
            row = TransparentPushButton(self.history_content)
            # macOS 原生按钮的布局矩形小于可点击区域，按完整行高计算滚动范围。
            row.setAttribute(Qt.WidgetAttribute.WA_LayoutUsesWidgetRect)
            row.setMinimumWidth(0)
            row.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            row.setAccessibleName(
                tr("填入 {name} 的连接地址 {address}").format(name=name, address=endpoint)
            )
            row.setToolTip(tr("点击填入地址：{address}").format(address=endpoint))
            row.setAccessibleDescription(description)
            apply_focus_indicator(row, keyboard_only=True)
            row_layout = QHBoxLayout(row)
            row_layout.setContentsMargins(8, 5, 8, 5)
            row_layout.addWidget(_HistoryText(name, endpoint, row), 1)
            row.clicked.connect(lambda _checked=False, target=endpoint: self._fill(target))
            self.history_rows.append(row)
            self.history_layout.addWidget(row)
        self.empty_history = BodyLabel(tr("暂无连接记录"), self.history_content)
        self.empty_history.setWordWrap(True)
        self.history_layout.addWidget(self.empty_history)
        self.empty_history.setVisible(not self.history_rows)
        self.history_layout.addStretch()
        self._size_history()
        self._history = snapshot
        return True

    def _size_history(self):
        row_height = max(36, self.address.fontMetrics().height() + 16)
        for row in self.history_rows:
            row.setFixedHeight(row_height)
        self.history_scroll.setMinimumHeight(row_height * (4 if self.history_rows else 1))

    def _fill(self, endpoint):
        self.show_feedback("")
        self.address.setText(endpoint)
        self.address.setFocus()

    def _connect(self):
        if not self.isEnabled() or not self.connect_button.isEnabled():
            return
        target, error = normalize_adb_connect_target(self.address.text())
        self.error_label.setText(tr(error) if error else "")
        self.error_label.setVisible(bool(error))
        if error:
            self.address.setFocus()
            return
        self.connect_requested.emit(target)

    def set_available(self, available):
        """等待结果时锁定提交目标，状态文案保持正常可读。"""
        self.address.setEnabled(available)
        self.connect_button.setEnabled(available)
        self.history_box.setEnabled(available)

    def show_feedback(self, text):
        """用预留的反馈区域展示本次地址请求状态。"""
        self.error_label.setText(text)
        self.error_label.setVisible(bool(text))

    def reflow(self, width):
        self.columns.setDirection(
            QBoxLayout.Direction.TopToBottom if width <= 580 else QBoxLayout.Direction.LeftToRight
        )
        self.columns.setSpacing(12 if width <= 580 else 24)
        required = self.connect_button.sizeHint().width() + 170
        self.entry_row.setDirection(
            QBoxLayout.Direction.TopToBottom
            if width < required
            else QBoxLayout.Direction.LeftToRight
        )
        # 为成功、等待和失败统一预留空间，结果返回时不推移设备列表。
        entry_width = (width - 24) // 2 if width > 580 else width
        self.error_label.setMinimumHeight(max(
            self.error_label.fontMetrics().boundingRect(
                QRect(0, 0, max(1, entry_width), 10000),
                Qt.TextFlag.TextWordWrap | Qt.AlignmentFlag.AlignLeft,
                tr(text),
            ).height()
            for text in ("连接中", "设备已连接", "连接未完成，请检查无线调试与网络后重试。")
        ))
        self._size_history()


class DeviceConnectionPanel(QWidget):
    """常驻页内单会话视图；收起立即撤销准入，资源空闲前拒绝新一轮配对。"""

    connect_requested = Signal(str)
    address_connect_requested = Signal(str, str)
    expanded_changed = Signal(bool)
    transition_changed = Signal(bool)
    reveal_geometry_changed = Signal()
    PAGES = ("qr", "manual", "address")

    def __init__(self, coordinator, history=(), parent=None, *, animated=False):
        super().__init__(parent)
        self.coordinator = coordinator
        self.current_page = "qr"
        self._expanded = False
        self._pending_page = None
        self._pending_refresh = False
        self._closed = True
        self._submitted_address = False
        self._address_request_id = ""
        self._shutting_down = False
        self._pair_started = False
        self._qr_image = QImage()
        self._qr_modules = 0
        self._qr_request = None
        self._qr_acknowledged = False
        self._qr_expired = False
        self._scan_deadline = 0.0
        self._reflow_pending = False
        self._animated = animated
        self._natural_height = 0
        self._transition_active = False
        self._release_pending = False
        self._preparing_reveal = False
        self._finishing_reveal = False
        self._reveal_start = 0
        self._reveal_end = 0
        self._focus_policies: dict[QWidget, Qt.FocusPolicy] = {}
        self._reveal_animation = FrameAnimation(self)
        self._reveal_animation.setEasingCurve(QEasingCurve.Type.InOutSine)
        self._reveal_animation.valueChanged.connect(self._apply_reveal_frame)
        self._reveal_animation.finished.connect(self._finish_reveal)
        self._paint_release_timer = QTimer(self)
        self._paint_release_timer.setSingleShot(True)
        self._paint_release_timer.timeout.connect(self._release_reveal)
        self._countdown = QTimer(self)
        self._countdown.setInterval(1000)
        self._countdown.timeout.connect(self._tick)
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        # 内容保留完整自然高度，外壳只裁剪显示范围，避免每一帧挤压文字和表单。
        self._content = QWidget(self)
        self._layout = QVBoxLayout(self._content)
        self._layout.setContentsMargins(0, 0, 0, 12)
        self._layout.setSpacing(10)
        self.navigation = AdaptiveNavigation("connection", accessible_name="连接方式", parent=self)
        for key, text in zip(self.PAGES, ("扫码", "配对码", "IP 连接")):
            self.navigation.add_item(key, tr(text))
        for index in (1, 3):
            separator = VerticalSeparator(self.navigation.pivot)
            separator.setFixedSize(3, 14)
            separator.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            self.navigation.pivot.hBoxLayout.insertWidget(
                index, separator, 0, Qt.AlignmentFlag.AlignVCenter
            )
        navigation_layout = self.navigation.layout()
        assert navigation_layout is not None
        navigation_layout.setAlignment(self.navigation.pivot, Qt.AlignmentFlag.AlignLeft)
        self.navigation.current_requested.connect(self.request_page)
        self._layout.addWidget(self.navigation)
        self.stack = _EqualHeightStack(self)
        self.stack.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._build_qr_page()
        self._build_manual_page()
        self.address_form = _AddressForm(history, self.stack)
        self.address_form.connect_requested.connect(self._submit_address)
        self.stack.addWidget(self.address_form)
        self._layout.addWidget(self.stack)
        self.status_box = QWidget(self)
        status = QVBoxLayout(self.status_box)
        status.setContentsMargins(0, 0, 0, 0)
        status.setSpacing(6)
        self.status_row = QWidget(self.status_box)
        self.status_line = status_line = QHBoxLayout(self.status_row)
        status_line.setContentsMargins(0, 0, 0, 0)
        status_line.setSpacing(10)
        self.status_label = StrongBodyLabel("", self.status_row)
        self.status_label.setWordWrap(True)
        self.status_label.setTextFormat(Qt.TextFormat.PlainText)
        status_line.addWidget(self.status_label)
        self.status_indicator = QWidget(self.status_row)
        indicator = QHBoxLayout(self.status_indicator)
        indicator.setContentsMargins(0, 0, 0, 0)
        self.progress_ring = IndeterminateProgressRing(self.status_indicator)
        self.progress_ring.setFixedSize(20, 20)
        indicator.addWidget(self.progress_ring, 0, Qt.AlignmentFlag.AlignCenter)
        self.countdown_label = BodyLabel("", self.status_indicator)
        self.countdown_label.setWordWrap(True)
        indicator.addWidget(self.countdown_label, 0, Qt.AlignmentFlag.AlignCenter)
        status_line.addWidget(self.status_indicator)
        status_line.addStretch()
        status.addWidget(self.status_row)
        self.action_row = QWidget(self.status_box)
        self.action_layout = QGridLayout(self.action_row)
        self.action_layout.setContentsMargins(0, 0, 0, 0)
        self.action_layout.setHorizontalSpacing(10)
        self.action_layout.setVerticalSpacing(6)
        self.refresh_slot = QWidget(self.action_row)
        refresh_layout = QHBoxLayout(self.refresh_slot)
        refresh_layout.setContentsMargins(0, 0, 0, 0)
        refresh_layout.setSpacing(0)
        self.refresh_button = _connection_button(
            FluentIcon.SYNC, "生成二维码", self.refresh_slot, primary=True,
        )
        refresh_layout.addWidget(self.refresh_button, 0, Qt.AlignmentFlag.AlignLeft)
        refresh_layout.addStretch()
        self.cancel_button = _connection_button(FluentIcon.CANCEL, "停止", self.action_row)
        self.retry_stop_button = _connection_button(FluentIcon.CANCEL, "重试停止", self.action_row)
        self.recovery_code_button = _connection_button(
            FluentIcon.CODE, "使用配对码", self.action_row,
        )
        self.recovery_code_button.clicked.connect(lambda: self.request_page("manual"))
        status.addWidget(self.action_row)
        self.status_detail = BodyLabel("", self.status_box)
        self.status_detail.setWordWrap(True)
        self.status_detail.setTextFormat(Qt.TextFormat.PlainText)
        status.addWidget(self.status_detail)
        self._build_continuation(status)
        self.qr_status_layout.addWidget(self.status_box)
        self.refresh_button.clicked.connect(self.refresh_qr)
        self.cancel_button.clicked.connect(self.cancel_current)
        self.retry_stop_button.clicked.connect(coordinator.retry_stop)
        coordinator.progress.connect(self._on_progress)
        coordinator.qr_ready.connect(self._on_qr)
        coordinator.outcome_ready.connect(self._on_outcome)
        coordinator.busy_changed.connect(self._update_controls)
        coordinator.continuation_changed.connect(self._update_controls)
        coordinator.idle.connect(self._on_idle)
        BaseStyles.ui_font_changed.connect(self._apply_fonts)
        for sequence, step in (("Ctrl+Tab", 1), ("Ctrl+Shift+Tab", -1)):
            shortcut = QShortcut(QKeySequence(sequence), self)
            shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            shortcut.activated.connect(lambda step=step: self._cycle_page(step))
        self._apply_fonts()
        self._update_controls()
        for widget in self._content.findChildren(QWidget):
            widget.installEventFilter(self)
        if parent is not None:
            parent.installEventFilter(self)
        self.setFixedHeight(0)
        self.hide()

    @property
    def is_expanded(self):
        """返回用户展开意图；祖先隐藏会同步撤销此意图。"""
        return self._expanded

    @property
    def scroll_area(self):
        """查找页面宿主滚动区，面板本身不嵌套整页滚动。"""
        parent = self.parentWidget()
        while parent is not None:
            if isinstance(parent, QScrollArea):
                return parent
            parent = parent.parentWidget()
        return None

    def expand(self, history=()):
        """仅显式展开启动扫码；清理未结束时只显示停止状态，不排队自动重启。"""
        if self._expanded or self._shutting_down:
            return
        self._scan_size = QSize()
        if self.address_form.set_history(history):
            self._apply_fonts()
        self._expanded = True
        self._closed = False
        self._submitted_address = False
        self._address_request_id = ""
        self.address_form.show_feedback("")
        self._pending_page = None
        self._pending_refresh = False
        self._preparing_reveal = True
        try:
            self._set_interaction_active(True)
            self._show_page("qr", start=False)
            self.show()
            self._reflow()
        finally:
            self._preparing_reveal = False
        area = self.scroll_area
        if area is not None:
            area.viewport().installEventFilter(self)
        self.expanded_changed.emit(True)
        self._animate_reveal()
        if self.coordinator.busy:
            self._project_state(self.coordinator.state, self.coordinator.reason)
        else:
            self.coordinator.start_qr()
            self._update_controls()

    def collapse(self, *, animated=None):
        """先撤销准入和秘密再收起；取消由协调器异步完成，不等待视觉动画。"""
        if not self._expanded:
            if animated is False:
                self._finish_reveal(wait_for_paint=False)
            return
        self._expanded = False
        self._closed = True
        self._submitted_address = False
        self._address_request_id = ""
        self._pending_page = None
        self._pending_refresh = False
        self._clear_secrets()
        self.progress_ring.stop()
        self._set_interaction_active(False)
        if not self._shutting_down:
            self.coordinator.cancel()
        self.expanded_changed.emit(False)
        self._animate_reveal(animated=animated)

    def _set_interaction_active(self, active):
        """收起中的控件不接收点击和 Tab；保留原外观及下次展开的焦点策略。"""
        self._content.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, not active)
        if active:
            for widget, policy in self._focus_policies.items():
                if isValid(widget) and self._content.isAncestorOf(widget):
                    widget.setFocusPolicy(policy)
            self._focus_policies.clear()
            return
        focus = QApplication.focusWidget()
        if focus is not None and self.isAncestorOf(focus):
            focus.clearFocus()
            parent = self.parentWidget()
            if parent is not None:
                parent.setFocus(Qt.FocusReason.OtherFocusReason)
        for widget in self._content.findChildren(QWidget):
            if widget not in self._focus_policies:
                self._focus_policies[widget] = widget.focusPolicy()
            widget.setFocusPolicy(Qt.FocusPolicy.NoFocus)

    def _target_reveal_height(self):
        return self._natural_height + self.contentsMargins().bottom() if self._expanded else 0

    def _animate_reveal(self, *, animated=None):
        """单一时钟从当前高度反向，旧完成回调不能结束新的展开意图。"""
        self._release_pending = False
        self._paint_release_timer.stop()
        self._reveal_animation.stop()
        self._reveal_start = self.height()
        self._reveal_end = self._target_reveal_height()
        distance = abs(self._reveal_end - self._reveal_start)
        enabled = self._animated if animated is None else animated
        if not enabled or not self.isVisible() or not distance:
            self._finish_reveal(wait_for_paint=False)
            return
        if not self._transition_active:
            self._transition_active = True
            self.transition_changed.emit(True)
        with QSignalBlocker(self._reveal_animation):
            self._reveal_animation.setDuration(max(
                1, round(200 * min(1.0, distance / max(1, self._natural_height))),
            ))
            self._reveal_animation.setStartValue(0.0)
            self._reveal_animation.setEndValue(1.0)
        self._reveal_animation.start()

    def _apply_reveal_frame(self, progress):
        height = round(self._reveal_start + (self._reveal_end - self._reveal_start) * progress)
        if self.height() == height:
            return
        self.setFixedHeight(height)
        self._commit_reveal_geometry()

    def _commit_reveal_geometry(self):
        """一帧内落实直接父布局，绘制时文字顶点和设备卡位置使用同一份几何。"""
        self._content.setGeometry(0, 0, self.width(), self._natural_height)
        self.updateGeometry()
        parent = self.parentWidget()
        layout = parent.layout() if parent is not None else None
        if layout is not None:
            layout.activate()
        self.reveal_geometry_changed.emit()

    def _finish_reveal(self, *, wait_for_paint=True):
        """提交终态画面后释放布局边界；离页及关闭不等待不可见窗口绘制。"""
        self._reveal_animation.stop()
        self.setFixedHeight(self._target_reveal_height())
        if not self._expanded:
            self._finishing_reveal = True
            try:
                self.hide()
            finally:
                self._finishing_reveal = False
        self._commit_reveal_geometry()
        window = self.window()
        paint_host = self if self._expanded else self.parentWidget()
        if (wait_for_paint and self._transition_active and paint_host is not None
                and paint_host.isVisible() and paint_host.updatesEnabled()
                and not paint_host.visibleRegion().isEmpty()
                and window is not None and not window.isMinimized()):
            self._release_pending = True
            paint_host.update()
        else:
            self._release_reveal()

    def _release_reveal(self):
        self._release_pending = False
        self._paint_release_timer.stop()
        if self._transition_active:
            self._transition_active = False
            self.transition_changed.emit(False)
        if self._expanded and not self._shutting_down and self._qr_request is not None:
            request_id = self._qr_request
            QTimer.singleShot(0, self, lambda: self._ack_qr(request_id))

    def _label(self, text, parent, layout, *, strong=False):
        label = (StrongBodyLabel if strong else BodyLabel)(tr(text), parent)
        label.setWordWrap(True)
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setMinimumWidth(0)
        layout.addWidget(label)
        return label

    def _build_qr_page(self):
        self.qr_page = QWidget(self.stack)
        self.qr_columns = QGridLayout(self.qr_page)
        self.qr_columns.setContentsMargins(0, 0, 0, 0)
        self.qr_columns.setSpacing(24)
        self.qr_text = QWidget(self.qr_page)
        self.qr_text_layout = QVBoxLayout(self.qr_text)
        self.qr_text_layout.setContentsMargins(0, 0, 0, 0)
        self.qr_text_layout.setSpacing(8)
        self._label("扫码连接新设备", self.qr_text, self.qr_text_layout, strong=True)
        self._label("手机与电脑连接同一局域网。", self.qr_text, self.qr_text_layout)
        self.qr_steps = self._label(
            "1  打开手机的“开发者选项 → 无线调试”\n2  选择“使用二维码配对设备”，扫描二维码",
            self.qr_text,
            self.qr_text_layout,
        )
        self.code_option = code_option = QWidget(self.qr_text)
        # 隐藏页仍参与三页等高测量，换页时保留配对码入口的自然高度。
        code_option_layout = FlowLayout(code_option)
        code_option_layout.setContentsMargins(0, 0, 0, 0)
        self.code_hint = self._label("没有扫码入口？", code_option, code_option_layout)
        self.code_hint.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.code_button = _connection_button(
            FluentIcon.CODE, "使用配对码", code_option, primary=True,
        )
        self.code_button.setToolTip(tr("使用配对码连接"))
        self.code_button.setAccessibleDescription(tr("使用配对码连接"))
        apply_focus_indicator(self.code_button, keyboard_only=True)
        self.code_button.clicked.connect(lambda: self.request_page("manual"))
        code_option_layout.addWidget(self.code_button)
        self.qr_text_layout.addStretch()
        self.qr_text_layout.addWidget(code_option)
        self.qr_status_slot = QWidget(self.qr_page)
        self.qr_status_layout = QVBoxLayout(self.qr_status_slot)
        self.qr_status_layout.setContentsMargins(0, 0, 0, 0)
        self.qr_columns.addWidget(self.qr_text, 0, 0)
        self.qr_label = QLabel(self.qr_page)
        self.qr_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.qr_label.setAccessibleName(tr("无线调试配对二维码"))
        self.qr_label.setContextMenuPolicy(Qt.ContextMenuPolicy.NoContextMenu)
        self.qr_label.setFixedSize(176, 176)
        placeholder_layout = QVBoxLayout(self.qr_label)
        placeholder_layout.setContentsMargins(0, 0, 0, 0)
        self.qr_placeholder = QWidget(self.qr_label)
        placeholder = QVBoxLayout(self.qr_placeholder)
        placeholder.setContentsMargins(8, 8, 8, 8)
        placeholder.setSpacing(12)
        self.qr_placeholder_icon = IconWidget(FluentIcon.HISTORY, self.qr_placeholder)
        self.qr_placeholder_icon.setFixedSize(36, 36)
        placeholder.addWidget(self.qr_placeholder_icon, 0, Qt.AlignmentFlag.AlignHCenter)
        self.qr_placeholder_label = self._label("二维码已过期", self.qr_placeholder, placeholder)
        self.qr_placeholder_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        placeholder_layout.addWidget(self.qr_placeholder, 0, Qt.AlignmentFlag.AlignCenter)
        self.qr_placeholder.hide()
        self.qr_columns.addWidget(
            self.qr_label, 0, 1, Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignHCenter
        )
        self.qr_columns.addWidget(self.qr_status_slot, 0, 2)
        self.stack.addWidget(self.qr_page)

    def _build_manual_page(self):
        self.manual_page = QWidget(self.stack)
        self.manual_layout = QVBoxLayout(self.manual_page)
        self.manual_layout.setContentsMargins(0, 0, 0, 0)
        self.manual_layout.setSpacing(10)
        self._label(
            "在手机“无线调试”中选择“使用配对码配对设备”，填写其中的地址和配对码。",
            self.manual_page,
            self.manual_layout,
        )
        self.manual_fields = QGridLayout()
        self.manual_fields.setSpacing(10)
        self.address_field = QWidget(self.manual_page)
        address_layout = QVBoxLayout(self.address_field)
        address_layout.setContentsMargins(0, 0, 0, 0)
        label = self._label("配对地址", self.address_field, address_layout, strong=True)
        self.pairing_address = LineEdit(self.address_field)
        self.pairing_address.setMinimumWidth(0)
        self.pairing_address.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.pairing_address.setPlaceholderText("192.168.1.10:37123")
        self.pairing_address.setAccessibleName(tr("配对地址"))
        label.setBuddy(self.pairing_address)
        address_layout.addWidget(self.pairing_address)
        self.code_field = QWidget(self.manual_page)
        code_layout = QVBoxLayout(self.code_field)
        code_layout.setContentsMargins(0, 0, 0, 0)
        label = self._label("配对码", self.code_field, code_layout, strong=True)
        self.pairing_code = LineEdit(self.code_field)
        self.pairing_code.setMinimumWidth(0)
        self.pairing_code.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.pairing_code.setEchoMode(QLineEdit.EchoMode.Password)
        self.pairing_code.setPlaceholderText(tr("手机显示的 6 位数字"))
        self.pairing_code.setAccessibleName(tr("配对码"))
        label.setBuddy(self.pairing_code)
        code_layout.addWidget(self.pairing_code)
        self.pair_button = _connection_button(
            FluentIcon.CONNECT, "配对并连接", self.manual_page, primary=True,
        )
        self.manual_fields.addWidget(self.address_field, 0, 0)
        self.manual_fields.addWidget(self.code_field, 0, 1)
        self.manual_fields.addWidget(self.pair_button, 0, 2, Qt.AlignmentFlag.AlignBottom)
        self.manual_layout.addLayout(self.manual_fields)
        self.manual_status_slot = QWidget(self.manual_page)
        self.manual_status_layout = QVBoxLayout(self.manual_status_slot)
        self.manual_status_layout.setContentsMargins(0, 0, 0, 0)
        self.manual_layout.addWidget(self.manual_status_slot)
        self.manual_layout.addStretch()
        self.pair_button.clicked.connect(self._submit_code)
        self.pairing_code.returnPressed.connect(self._submit_code)
        self.pairing_address.returnPressed.connect(self._submit_code)
        self.pairing_code.textChanged.connect(self._update_controls)
        self.pairing_address.textChanged.connect(self._update_controls)
        self.stack.addWidget(self.manual_page)

    def _build_continuation(self, status):
        self.continuation_box = QWidget(self.status_box)
        layout = QVBoxLayout(self.continuation_box)
        layout.setContentsMargins(0, 8, 0, 0)
        self._label(
            tr("返回手机“无线调试”首页，填写“IP 地址和端口”。该端口通常与刚才的配对端口不同。"),
            self.continuation_box,
            layout,
        )
        label = self._label(tr("连接地址"), self.continuation_box, layout, strong=True)
        self.connection_address = LineEdit(self.continuation_box)
        self.connection_address.setPlaceholderText("192.168.1.10:37123")
        self.connection_address.setAccessibleName(tr("连接地址"))
        label.setBuddy(self.connection_address)
        layout.addWidget(self.connection_address)
        self.continue_button = _connection_button(
            FluentIcon.CONNECT, "继续连接", self.continuation_box, primary=True,
        )
        self.use_address_button = _connection_button(
            FluentIcon.CONNECT, "使用地址连接", self.continuation_box,
        )
        layout.addWidget(self.continue_button, 0, Qt.AlignmentFlag.AlignRight)
        layout.addWidget(self.use_address_button, 0, Qt.AlignmentFlag.AlignRight)
        self.continue_button.clicked.connect(self._continue)
        self.connection_address.returnPressed.connect(self._continue)
        self.connection_address.textChanged.connect(self._update_controls)
        self.use_address_button.clicked.connect(lambda: self.request_page("address"))
        status.addWidget(self.continuation_box)

    def _apply_fonts(self, *_args):
        # 重新展开或改变字号后，不能复用上一轮扫码表单的换行高度。
        self._scan_size = QSize()
        for widget in self.findChildren(QWidget):
            if isinstance(widget, _HistoryText):
                apply_label_role(widget, FontRole.UI)
            elif isinstance(widget, StrongBodyLabel):
                apply_label_role(widget, FontRole.UI, bold=True)
            elif isinstance(widget, BodyLabel):
                apply_label_role(widget, FontRole.UI, color_key="TEXT_SECONDARY")
            elif isinstance(widget, (LineEdit, PushButton)):
                apply_font_role(widget, FontRole.UI)
            if isinstance(widget, (LineEdit, PushButton)):
                widget.setMaximumHeight(16777215)
                widget.setMinimumHeight(max(32, widget.fontMetrics().height() + 16))
            if isinstance(widget, PushButton):
                widget.setAutoDefault(False)
                widget.setDefault(False)
        self.code_hint.setMinimumHeight(
            max(self.code_button.minimumHeight(), self.code_button.sizeHint().height())
        )
        # 固定操作槽而不拉伸按钮，避免 Fluent 将短文案及图标再次居中。
        metrics = QFontMetricsF(self.refresh_button.font(), self.refresh_button)
        padding = self.refresh_button.sizeHint().width() - math.ceil(
            metrics.horizontalAdvance(self.refresh_button.text())
        )
        self._qr_refresh_slot_width = (
            padding + 1 + max(
                math.ceil(metrics.horizontalAdvance(tr(text)))
                for text in ("生成二维码", "刷新二维码", "重新生成")
            )
        )
        self.refresh_slot.setFixedWidth(
            self.refresh_button.sizeHint().width()
            if self._qr_failed() or self.coordinator.state == "Connected"
            else self._qr_refresh_slot_width
        )
        self.cancel_button.setFixedWidth(self.cancel_button.sizeHint().width())
        self._schedule_reflow()

    def _submit_address(self, target):
        if (
            not self._expanded
            or self._shutting_down
            or self._submitted_address
            or self.current_page != "address"
            or self.coordinator.busy
        ):
            return
        self._submitted_address = True
        self._address_request_id = uuid4().hex
        self.address_form.show_feedback(tr("连接中"))
        self._update_controls()
        self.connect_requested.emit(target)
        self.address_connect_requested.emit(target, self._address_request_id)

    def complete_address_connection(self, request_id, success):
        """只更新当前可见请求；已收起、关闭或被替代的请求不得恢复视图。"""
        if (
            self._closed or self._shutting_down or not self._submitted_address
            or request_id != self._address_request_id
        ):
            return
        self._submitted_address = False
        self._address_request_id = ""
        self.address_form.show_feedback(tr(
            "设备已连接" if success else "连接未完成，请检查无线调试与网络后重试。"
        ))
        self._update_controls()

    def _submit_code(self):
        if (
            not self._expanded
            or self._shutting_down
            or self.current_page != "manual"
            or not self.pair_button.isEnabled()
        ):
            return
        if self.coordinator.start_code(self.pairing_address.text(), self.pairing_code.text()):
            self.pairing_code.clear()
            self._update_controls()

    def _continue(self):
        if (
            not self._expanded
            or self._shutting_down
            or not self.continuation_box.isVisible()
            or not self.continue_button.isEnabled()
        ):
            return
        self.coordinator.continue_connection(self.connection_address.text())
        self._update_controls()

    def request_page(self, page):
        """换页只记录一个意图，清理期间保留原页且拒绝新的非关闭意图。"""
        if (
            not self._expanded
            or self._shutting_down
            or page not in self.PAGES
            or page == self.current_page
            or self._submitted_address
            or self._has_pending()
            or self.coordinator.state in ("Stopping", "CleanupFailed")
        ):
            return
        self._clear_secrets()
        if self.coordinator.busy:
            self._pending_page = page
            self.coordinator.cancel()
            self._update_controls()
            return
        self.coordinator.cancel()
        self._show_page(page)

    def _show_page(self, page, *, start=True):
        self.current_page = page
        self.stack.setCurrentIndex(self.PAGES.index(page))
        self.navigation.set_current(page)
        destination = self.qr_status_layout if page == "qr" else self.manual_status_layout
        destination.addWidget(self.status_box)
        self.status_box.setVisible(page != "address")
        self.stack.updateGeometry()
        self.connection_address.clear()
        self._pair_started = False
        if page == "qr":
            if start:
                self.coordinator.start_qr()
            self.navigation.setFocus()
        elif page == "manual":
            self.pairing_address.setFocus()
        else:
            self.address_form.address.setFocus()
        self._update_controls()

    def refresh_qr(self):
        if (
            not self._expanded
            or self._shutting_down
            or self.current_page != "qr"
            or self._has_pending()
            or self.coordinator.state
            in ("Pairing", "WaitingForConnection", "Stopping", "CleanupFailed")
        ):
            return
        self._clear_secrets()
        if self.coordinator.busy:
            self._pending_refresh = True
            self.coordinator.cancel()
        else:
            self._pair_started = False
            self.coordinator.start_qr()
        self._update_controls()

    def cancel_current(self):
        """异步取消当前配对/连接并清空二维码与配对码。

        资源收尾由协调器空闲状态完成，UI 不等待线程或进程，不能把返回当作已释放。
        """
        if (
            not self._expanded or self._shutting_down or self._has_pending()
            or not self.cancel_button.isEnabled()
        ):
            return
        self._clear_secrets()
        self.coordinator.cancel()
        self._update_controls()

    def _has_pending(self):
        return self._pending_refresh or self._pending_page is not None

    def _on_idle(self):
        if self._closed or self._shutting_down or self.coordinator.busy:
            return
        if self._pending_page is not None:
            page, self._pending_page = self._pending_page, None
            self._show_page(page)
        elif self._pending_refresh:
            self._pending_refresh = False
            self._pair_started = False
            self.coordinator.start_qr()
        self._update_controls()

        if (
            self.current_page == "manual"
            and self.coordinator.reason == "pair_failed"
            and not self._has_pending()
        ):
            self.pairing_code.setFocus()

    def _on_progress(self, progress):
        if self._closed or self._shutting_down:
            return
        self._project_state(progress.state, progress.reason, progress.remaining_seconds)

    def _project_state(self, state, reason, remaining_seconds=0):
        """重开时从协调器快照恢复状态；隐藏期间的消息不恢复秘密或触发工作。"""
        if state == "Pairing":
            self._pair_started = True
        if state not in ("Checking", "WaitingForScan"):
            self._clear_qr()
        if state in (
            "Connected",
            "PairedOnly",
            "Failed",
            "Uncertain",
            "Idle",
            "Stopping",
            "CleanupFailed",
        ):
            self.pairing_code.clear()
        if state == "WaitingForScan" and remaining_seconds and not self._qr_image.isNull():
            self._scan_deadline = time.monotonic() + remaining_seconds
            self._countdown.start()
            self._tick()
        states = {
            "Checking": tr("正在准备扫码") if self.current_page == "qr" else tr("正在检查连接环境"),
            "WaitingForScan": tr("等待手机扫码"),
            "Pairing": tr("正在配对"),
            "WaitingForConnection": tr("已配对，正在确认连接"),
            "Connected": tr("设备已连接"),
            "PairedOnly": tr("已配对，连接尚未确认"),
            "Failed": tr("连接未完成"),
            "Uncertain": tr("未能确认配对结果，请检查手机。"),
            "Stopping": tr("正在停止，请稍候。"),
            "CleanupFailed": tr("连接任务尚未结束，暂时无法开始新操作。"),
            "Idle": tr("本次操作已停止") if reason else "",
        }
        reasons = {
            "adb_unavailable": tr("当前 ADB 客户端不可用，请在设置中检查客户端。"),
            "unsupported_client": tr("当前 ADB 不支持无线配对，请在设置中选择较新的客户端。"),
            "mdns_unavailable": tr("无法自动发现手机，请尝试使用配对码。"),
            "mdns_timeout": tr("自动发现响应超时，请重试或使用配对码。"),
            "mdns_unrecognized": tr("无法识别自动发现结果，请重试或使用配对码。"),
            "scan_timeout": tr("二维码已过期，请重新生成。"),
            "prepare_timeout": tr("准备超时，请检查连接环境后重试。"),
            "service_conflict": tr("发现结果存在冲突，请重新生成二维码后再试。"),
            "pair_failed": (
                tr("配对未成功，请检查手机显示的配对码后重新输入。")
                if self.current_page == "manual"
                else tr("连接未完成，请检查无线调试与网络后重试。")
            ),
            "pair_uncertain": tr("未能确认配对结果，请检查手机。"),
            "identity_mismatch": tr("此连接地址与本次配对设备不一致，请核对地址。"),
            "connection_timeout": tr("已配对，连接尚未确认。可填写无线调试首页的连接地址继续。"),
            "guid_unavailable": tr("可以使用地址连接继续。"),
            "context_changed": tr("ADB 连接环境已变更，请重新开始配对。"),
            "invalid_request": tr("请检查地址与六位配对码。"),
            "command_failed": tr("连接未完成，请检查无线调试与网络后重试。"),
        }
        self.status_label.setText(states.get(state, tr("连接未完成")))
        detail = reasons.get(reason, "")
        if state == "Connected":
            # 扫码成功沿用原二维码和操作槽，避免成功说明把三栏挤成通栏。
            detail = "" if self.current_page == "qr" else tr(
                "连接已确认，可返回设备列表选择操作设备。"
            )
        elif state == "Idle" and reason == "cancelled" and self._pair_started:
            detail = tr("手机可能已保存配对记录，可在无线调试中查看。")
        self.status_detail.setText(detail)
        if self.current_page == "qr" and state == "Connected":
            self._show_qr_placeholder(tr("已连接"), FluentIcon.COMPLETED)
            self.qr_label.setToolTip(tr("连接已确认，可返回设备列表选择操作设备。"))
        elif self.current_page == "qr" and (
            self._qr_expired or (state == "Failed" and reason == "scan_timeout")
        ):
            self._show_expired_qr()
        elif (
            self.current_page == "qr" and state == "Idle" and reason == "cancelled"
            and not self._has_pending() and not self.coordinator.busy
        ):
            self._show_qr_placeholder(tr("已停止"), FluentIcon.CANCEL)
        self.status_label.setAccessibleDescription(
            tr("连接已确认，可返回设备列表选择操作设备。")
            if state == "Connected" else self.status_label.text()
        )
        self._update_controls()
        if state == "PairedOnly":
            QTimer.singleShot(0, self, self._reveal_continuation)

    def _reveal_continuation(self):
        """结果展开时让续连字段进入视口，不抢走用户当前键盘焦点。"""
        if not self._closed and self.continuation_box.isVisible():
            area = self.scroll_area
            if area is not None:
                area.ensureWidgetVisible(self.connection_address)

    def _on_outcome(self, outcome):
        if self._closed or self._shutting_down or self._has_pending():
            return
        if outcome.state == "PairedOnly" and outcome.connection_endpoint:
            self.connection_address.setText(outcome.connection_endpoint)
        self._update_controls()

    def _update_controls(self, *_args):
        if not hasattr(self, "continue_button"):
            return
        state = self.coordinator.state
        stopping = state in ("Stopping", "CleanupFailed") or self._has_pending()
        busy = self.coordinator.busy
        self.navigation.setEnabled(
            not stopping and not self._shutting_down and not self._submitted_address
        )
        self.status_box.setVisible(self.current_page != "address")
        paired = state == "PairedOnly" or (
            state == "WaitingForConnection" and self.continuation_box.isVisible()
        )
        self.continuation_box.setVisible(paired)
        self.connection_address.setEnabled(not busy)
        self.continue_button.setEnabled(
            bool(
                paired
                and self.coordinator.continuation is not None
                and not busy
                and not stopping
                and not normalize_adb_connect_target(self.connection_address.text())[1]
            )
        )
        valid_code = re.fullmatch(r"[0-9]{6}", self.pairing_code.text()) is not None
        self.pair_button.setEnabled(
            bool(
                self.current_page == "manual"
                and not busy
                and not stopping
                and valid_code
                and not normalize_adb_connect_target(self.pairing_address.text())[1]
            )
        )
        self.pairing_address.setEnabled(not busy)
        self.pairing_code.setEnabled(not busy)
        self.use_address_button.setEnabled(not stopping)
        if not hasattr(self, "refresh_button"):
            return
        qr = self.current_page == "qr"
        self.refresh_button.setVisible(qr)
        failed = self._qr_failed()
        refresh_text = "连接其他设备" if state == "Connected" else "重试" if failed else (
            "重新生成" if self._qr_expired else (
                "刷新二维码" if state == "WaitingForScan" else "生成二维码"
            )
        )
        self.refresh_button.setText(tr(refresh_text))
        self.refresh_button.setToolTip(tr(refresh_text))
        self.refresh_slot.setFixedWidth(
            self.refresh_button.sizeHint().width()
            if failed or state == "Connected" else self._qr_refresh_slot_width
        )
        self.refresh_button.setEnabled(
            not stopping and state not in ("Pairing", "WaitingForConnection")
            and not (state == "Connected" and busy)
        )
        self.code_button.setVisible(True)
        self.code_button.setEnabled(not stopping)
        # 没有可扫码的图片时，用失败原因和重试操作替换扫码步骤。
        self.qr_steps.setVisible(not failed)
        self.code_option.setVisible(not failed)
        self.status_indicator.setVisible(not failed)
        self.recovery_code_button.setVisible(failed)
        self.recovery_code_button.setEnabled(not stopping)
        status_layout = self.status_box.layout()
        assert isinstance(status_layout, QVBoxLayout)
        status_layout.removeWidget(self.status_detail)
        status_layout.insertWidget(1 if failed else 2, self.status_detail)
        stopped = (
            qr and state == "Idle" and self.coordinator.reason == "cancelled"
            and not busy and not self._has_pending()
        )
        self.cancel_button.setVisible(
            not failed and not self._qr_expired and state not in ("Connected", "CleanupFailed")
            and (busy or stopped) and (qr or not stopping)
        )
        self.cancel_button.setEnabled(busy and not stopping and not self._qr_expired)
        self.retry_stop_button.setVisible(state == "CleanupFailed")
        self.action_row.setVisible(qr or busy or state == "CleanupFailed")
        show_progress = (
            qr
            and self._expanded and not self._closed and not self._shutting_down
            and self.isVisible()
            and state in ("Checking", "Pairing", "WaitingForConnection", "Stopping")
        )
        self.progress_ring.setVisible(show_progress)
        if show_progress:
            self.progress_ring.start()
        else:
            self.progress_ring.stop()
        self.qr_label.setVisible(not failed)
        self.address_form.set_available(not busy and not stopping and not self._submitted_address)
        self.status_detail.setVisible(bool(self.status_detail.text()))
        self.countdown_label.setVisible(bool(self.countdown_label.text()))
        self._schedule_reflow()

    def _on_qr(self, request_id, png, modules):
        if (
            self.current_page != "qr"
            or self._has_pending()
            or self._closed
            or self._shutting_down
            or self._qr_expired
            or not self.isVisible()
            or self.coordinator.state not in ("Checking", "WaitingForScan")
        ):
            return
        image = QImage.fromData(png)
        if image.isNull() or modules <= 0:
            return
        self._qr_image, self._qr_modules, self._qr_request = image, modules, request_id
        self._qr_acknowledged = False
        self._render_qr()
        QTimer.singleShot(0, self, lambda: self._ack_qr(request_id))

    def _qr_can_ack(self, request_id):
        window = self.window()
        return (
            self._expanded
            and not self._transition_active
            and not self._shutting_down
            and not self._has_pending()
            and not self._qr_acknowledged
            and self._qr_request == request_id
            and self.isVisible()
            and window is not None
            and not window.isMinimized()
            and self.qr_label.isVisible()
        )

    def _ack_qr(self, request_id, attempts=0):
        """先滚动页面宿主，让完整二维码进入视口，再确认扫码预算可以开始。"""
        if not self._qr_can_ack(request_id):
            return
        self._render_qr()
        area = self.scroll_area
        if area is not None:
            viewport = area.viewport()
            bar = area.verticalScrollBar()
            offset = self.qr_label.mapTo(viewport, QPoint()).y()
            bar.setValue(
                bar.value() + offset - max(0, (viewport.height() - self.qr_label.height()) // 2)
            )
        QTimer.singleShot(0, self, lambda: self._confirm_qr_visible(request_id, attempts))

    def _confirm_qr_visible(self, request_id, attempts):
        """可见意图、请求身份与像素可见范围必须同时成立，收起后的回调无效。"""
        if not self._qr_can_ack(request_id):
            return
        area = self.scroll_area
        viewport = area.viewport() if area is not None else self.window()
        if viewport is None:
            return
        pixmap = self.qr_label.pixmap()
        if pixmap.isNull():
            return
        side = pixmap.width() / pixmap.devicePixelRatioF()
        origin = self.qr_label.mapTo(viewport, QPoint())
        left = origin.x() + (self.qr_label.width() - side) / 2
        top = origin.y() + (self.qr_label.height() - side) / 2
        if (
            left >= 0
            and top >= 0
            and left + side <= viewport.width()
            and top + side <= viewport.height()
        ):
            self.qr_label.repaint()
            self._qr_acknowledged = True
            self.coordinator.acknowledge_qr(request_id)
        elif attempts < 30:
            QTimer.singleShot(10, self, lambda: self._ack_qr(request_id, attempts + 1))

    def _render_qr(self):
        if self._qr_image.isNull():
            return
        dpr = self.devicePixelRatioF()
        scale = max(1, int(self.qr_label.width() * dpr / self._qr_modules))
        side = scale * self._qr_modules
        pixmap = QPixmap.fromImage(
            self._qr_image.scaled(
                side,
                side,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.FastTransformation,
            )
        )
        pixmap.setDevicePixelRatio(dpr)
        self.qr_label.setPixmap(pixmap)

    def _clear_qr(self):
        self._countdown.stop()
        self._qr_image = QImage()
        self._qr_request = None
        self._qr_acknowledged = False
        self._qr_expired = False
        self.qr_label.clear()
        self.qr_label.setToolTip("")
        self.qr_label.setAccessibleName(tr("无线调试配对二维码"))
        self.qr_placeholder.hide()
        self.countdown_label.clear()

    def _show_expired_qr(self):
        """本地计时与后台超时共用终态展示；销毁旧码，只由显式刷新启动下一轮。"""
        self._clear_qr()
        self._qr_expired = True
        self._show_qr_placeholder(tr("二维码已过期"), FluentIcon.HISTORY)
        self.status_label.setText(tr("等待重新生成"))
        self.status_label.setAccessibleDescription(self.status_label.text())
        self.status_detail.clear()

    def _show_qr_placeholder(self, text, icon):
        self.qr_label.setAccessibleName(text)
        self.qr_placeholder_label.setText(text)
        self.qr_placeholder_icon.setIcon(icon)
        self.qr_placeholder.show()

    def _clear_secrets(self):
        self._clear_qr()
        self.pairing_code.clear()

    def _tick(self):
        remaining = max(0, math.ceil(self._scan_deadline - time.monotonic()))
        self.countdown_label.setText(f"{remaining // 60}:{remaining % 60:02}")
        self.countdown_label.setAccessibleName(
            tr("二维码将在 {time} 后过期").format(time=self.countdown_label.text())
        )
        if remaining == 0:
            self._show_expired_qr()
            self._update_controls()
            # 只有过期态切换二维码内容时才需要重排；每秒倒计时只更新文本。
            self._schedule_reflow()

    def _cycle_page(self, step):
        self.request_page(
            self.PAGES[(self.PAGES.index(self.current_page) + step) % len(self.PAGES)]
        )

    def _schedule_reflow(self):
        if not self._reflow_pending:
            self._reflow_pending = True
            QTimer.singleShot(0, self, self._flush_reflow)

    def _flush_reflow(self):
        # 展开前的同步测量可能已处理本轮请求，避免在首帧再次拆装三页布局。
        if self._reflow_pending:
            self._reflow()

    def _status_text_size(self, text, width, height):
        metrics = self.status_label.fontMetrics()
        precise = QFontMetricsF(self.status_label.font(), self.status_label)
        text_width = min(width, max(1, math.ceil(precise.horizontalAdvance(text))))
        bounds = metrics.boundingRect(
            QRect(0, 0, text_width, 10000), Qt.TextFlag.TextWordWrap, text
        )
        return QSize(text_width, max(height, bounds.height()))

    def _countdown_width(self):
        metrics = QFontMetricsF(self.countdown_label.font(), self.countdown_label)
        return math.ceil(
            3 * max(metrics.horizontalAdvance(digit) for digit in "0123456789")
            + metrics.horizontalAdvance(":")
        )

    def _qr_refresh_width(self):
        # 成功按钮可使用原停止按钮的空间，不能反过来改变扫码布局的断点。
        return self.refresh_slot.width() if self._qr_failed() else self._qr_refresh_slot_width

    def _qr_status_width(self, width):
        actions_width = self._qr_refresh_width() + 10 + self.cancel_button.width()
        if width < actions_width:
            return min(width, self._qr_refresh_width())
        return actions_width

    def _qr_status_line_height(self, width, control_height):
        available = max(1, self._qr_status_width(width) - 12 - self._countdown_width() - 10)
        return max(
            self._status_text_size(tr(text), available, control_height).height()
            for text in (
                "正在准备扫码", "等待手机扫码", "正在停止，请稍候。",
                "等待重新生成", "本次操作已停止", "正在配对", "已配对，正在确认连接",
                "设备已连接",
            )
        )

    def _normal_qr_status_height(self, width, control_height):
        """正常扫码提示按实际字体换行；只预留常规操作行，不预留错误或续连表单。"""
        actions = control_height
        if width < self._qr_refresh_width() + 10 + self.cancel_button.width():
            actions += control_height + 6
        return self._qr_status_line_height(width, control_height) + 6 + actions

    def _qr_failed(self):
        """一般失败释放扫码占位；过期状态继续保留原位重新生成入口。"""
        return (
            self.current_page == "qr" and self.coordinator.state == "Failed"
            and not self._qr_expired
        )

    def _reflow_actions(self, width, control_height):
        """扫码期间保留操作槽；失败后的恢复动作靠近原因，窄窗按自然宽度换行。"""
        for button in (
            self.refresh_slot, self.cancel_button, self.retry_stop_button,
            self.recovery_code_button,
        ):
            self.action_layout.removeWidget(button)
        qr = self.current_page == "qr"
        failed = self._qr_failed()
        self.refresh_slot.setVisible(qr)
        self.refresh_slot.setFixedHeight(control_height)
        policy = self.cancel_button.sizePolicy()
        policy.setRetainSizeWhenHidden(qr and not failed)
        self.cancel_button.setSizePolicy(policy)
        for column in range(3):
            self.action_layout.setColumnStretch(column, 0)
            self.action_layout.setColumnMinimumWidth(column, 0)
        height = control_height
        if failed:
            self.action_layout.addWidget(self.refresh_slot, 0, 0, Qt.AlignmentFlag.AlignLeft)
            recovery_width = self.recovery_code_button.sizeHint().width()
            if width >= self._qr_refresh_width() + 10 + recovery_width:
                self.action_layout.addWidget(
                    self.recovery_code_button, 0, 1, Qt.AlignmentFlag.AlignLeft,
                )
                self.action_layout.setColumnStretch(2, 1)
            else:
                self.action_layout.addWidget(
                    self.recovery_code_button, 1, 0, Qt.AlignmentFlag.AlignLeft,
                )
                self.action_layout.setColumnStretch(1, 1)
                height += control_height + 6
        elif qr and self.coordinator.state == "Connected":
            self.action_layout.setColumnStretch(0, 1)
            self.action_layout.setColumnMinimumWidth(1, self._qr_status_width(width))
            self.action_layout.addWidget(
                self.refresh_slot, 0, 1, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop,
            )
            if width < self._qr_refresh_width() + 10 + self.cancel_button.width():
                height += control_height + 6
        elif qr:
            self.action_layout.setColumnStretch(0, 1)
            self.action_layout.addWidget(self.refresh_slot, 0, 1, Qt.AlignmentFlag.AlignRight)
            if width >= self._qr_refresh_width() + 10 + self.cancel_button.width():
                self.action_layout.addWidget(self.cancel_button, 0, 2, Qt.AlignmentFlag.AlignRight)
                retry_row = 1
                action_columns = 2
            else:
                self.action_layout.addWidget(self.cancel_button, 1, 1, Qt.AlignmentFlag.AlignRight)
                retry_row = 2
                action_columns = 1
                height += control_height + 6
            self.action_layout.addWidget(
                self.retry_stop_button, retry_row, 1, 1, action_columns,
                Qt.AlignmentFlag.AlignRight,
            )
            if not self.retry_stop_button.isHidden():
                height += control_height + 6
        else:
            self.action_layout.setColumnStretch(0, 1)
            self.action_layout.addWidget(self.cancel_button, 0, 1, Qt.AlignmentFlag.AlignRight)
            self.action_layout.addWidget(self.retry_stop_button, 0, 2, Qt.AlignmentFlag.AlignRight)
        self.action_row.setFixedHeight(height)

    def _reflow_qr(self, width):
        """常规扫码使用三栏；窄窗口、错误及续连表单改用通栏操作区。"""
        # 状态指示与操作区分别预留宽度，状态内容变化不改变三栏断点。
        side_width = 1 + max(
            self._qr_refresh_width() + 10 + self.cancel_button.width(),
            self._status_text_size(tr("等待手机扫码"), width, 1).width()
            + 10 + self._countdown_width(),
        )
        text_width = max(280, self.fontMetrics().horizontalAdvance("开发者选项 → 无线调试") + 48)
        code_width = self.qr_label.width()
        compact = (
            width <= 440
            or width < code_width + self.fontMetrics().horizontalAdvance("无线调试连接") + 48
        )
        column_gap = 16
        available_text_width = width - code_width - side_width - 2 * column_gap
        wide = available_text_width >= text_width
        details = self.current_page == "qr" and (
            bool(self.status_detail.text()) or not self.continuation_box.isHidden()
        )
        for widget in (self.qr_text, self.qr_label, self.qr_status_slot):
            self.qr_columns.removeWidget(widget)
        for column in range(3):
            self.qr_columns.setColumnMinimumWidth(column, 0)
            self.qr_columns.setColumnStretch(column, 0)
        self.qr_columns.setHorizontalSpacing(column_gap)
        self.qr_columns.setVerticalSpacing(12)
        # 三页等高的余量留在内容之后，左右操作共用二维码所在行的底线。
        self.qr_columns.setRowStretch(3, 1)
        self.qr_status_slot.setMinimumWidth(0)
        self.qr_status_slot.setMaximumWidth(16777215)
        # 宽三栏共用底线；字体回退使说明略高于二维码时，操作仍与二维码底边对齐。
        code_alignment = (
            Qt.AlignmentFlag.AlignBottom if wide and not details else Qt.AlignmentFlag.AlignTop
        ) | Qt.AlignmentFlag.AlignHCenter
        if self._qr_failed():
            self.qr_columns.addWidget(self.qr_text, 0, 0, 1, 3)
            self.qr_columns.addWidget(self.qr_status_slot, 1, 0, 1, 3)
            self.qr_columns.setColumnStretch(0, 1)
            return width
        if compact:
            self.qr_columns.addWidget(self.qr_label, 0, 0, 1, 2, code_alignment)
            self.qr_columns.addWidget(self.qr_text, 1, 0, 1, 2)
            self.qr_columns.addWidget(self.qr_status_slot, 2, 0, 1, 2)
            self.qr_columns.setColumnStretch(0, 1)
        else:
            self.qr_columns.addWidget(self.qr_text, 0, 0)
            self.qr_columns.addWidget(self.qr_label, 0, 1, code_alignment)
            self.qr_columns.setColumnStretch(0, 1)
            if wide and not details:
                # 可换行标签的尺寸提示可能已折行。按原文逐行测宽，优先使用定宽操作列的余白。
                metrics = QFontMetricsF(self.qr_steps.font(), self.qr_steps)
                preferred = math.ceil(max(
                    metrics.horizontalAdvance(line) for line in self.qr_steps.text().split("\n")
                ))
                self.qr_columns.setColumnMinimumWidth(
                    0, min(max(text_width, preferred), available_text_width),
                )
                self.qr_columns.setColumnMinimumWidth(2, side_width)
                self.qr_columns.setColumnStretch(2, 1)
                self.qr_status_slot.setFixedWidth(side_width)
                self.qr_columns.addWidget(
                    self.qr_status_slot, 0, 2,
                    Qt.AlignmentFlag.AlignBottom | Qt.AlignmentFlag.AlignRight,
                )
            else:
                self.qr_columns.addWidget(self.qr_status_slot, 1, 0, 1, 3 if wide else 2)
        return side_width if wide and not details else width

    def _reflow(self):
        """断点使用实际可用宽度；字号增大时提前换行，三页按自然高度共用空间。"""
        self._reflow_pending = False
        if not hasattr(self, "address_form") or not self._expanded or self._shutting_down:
            return
        margins = self.stack.contentsMargins()
        width = max(1, self.width() - margins.left() - margins.right())
        status_height = max(32, self.refresh_button.fontMetrics().height() + 16)
        qr_status_width = self._reflow_qr(width)
        normal_status_height = self._normal_qr_status_height(qr_status_width, status_height)
        active_status_width = qr_status_width if self.current_page == "qr" else width
        failed = self._qr_failed()
        compact_status = self.current_page == "qr" and not failed and (
            not self.status_detail.text() and self.continuation_box.isHidden()
        )
        status_line_width = (
            self._qr_status_width(active_status_width) if compact_status else active_status_width
        )
        # Fluent 图标距按钮边缘 12px；状态文字使用相同内沿，倒计时紧随文字。
        self.status_line.setContentsMargins(12 if compact_status else 0, 0, 0, 0)
        self.status_row.setFixedWidth(status_line_width)
        status_layout = self.status_box.layout()
        assert status_layout is not None
        status_layout.setAlignment(self.status_row, Qt.AlignmentFlag.AlignRight)
        indicator_width = max(20, self._countdown_width())
        self.status_indicator.setFixedSize(indicator_width, status_height)
        self.countdown_label.setFixedSize(indicator_width, status_height)
        text_width = status_line_width if failed else max(
            1, status_line_width - (12 if compact_status else 0) - indicator_width - 10,
        )
        label_size = self._status_text_size(
            self.status_label.text(), text_width, 1 if failed else status_height,
        )
        if compact_status:
            label_size.setHeight(max(
                label_size.height(), self._qr_status_line_height(qr_status_width, status_height),
            ))
        self.status_label.setFixedSize(label_size)
        self.status_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.status_row.setFixedHeight(label_size.height())
        self.countdown_label.setAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        )
        self._reflow_actions(active_status_width, status_height)
        self.qr_status_slot.setMinimumHeight(0 if failed else normal_status_height)
        self.qr_status_slot.setMaximumHeight(
            16777215 if self.current_page == "qr" else normal_status_height
        )
        self.manual_status_slot.setMinimumHeight(status_height)
        self.manual_status_slot.setMaximumHeight(
            16777215 if self.current_page == "manual" else status_height
        )
        for widget in (self.address_field, self.code_field, self.pair_button):
            self.manual_fields.removeWidget(widget)
        for column in range(3):
            self.manual_fields.setColumnStretch(column, 0)
        code_width = max(140, self.pairing_code.fontMetrics().horizontalAdvance("000000") + 44)
        if width <= 440 or width < code_width + 180:
            self.manual_fields.addWidget(self.address_field, 0, 0)
            self.manual_fields.addWidget(self.code_field, 1, 0)
            self.manual_fields.addWidget(self.pair_button, 2, 0)
            self.manual_fields.setColumnStretch(0, 1)
        elif width <= 580 or width < code_width + self.pair_button.sizeHint().width() + 200:
            self.manual_fields.addWidget(self.address_field, 0, 0)
            self.manual_fields.addWidget(self.code_field, 0, 1)
            self.manual_fields.addWidget(self.pair_button, 1, 0, 1, 2)
            self.manual_fields.setColumnStretch(0, 3)
            self.manual_fields.setColumnStretch(1, 2)
        else:
            self.manual_fields.addWidget(self.address_field, 0, 0)
            self.manual_fields.addWidget(self.code_field, 0, 1)
            self.manual_fields.addWidget(self.pair_button, 0, 2, Qt.AlignmentFlag.AlignBottom)
            self.manual_fields.setColumnStretch(0, 3)
            self.manual_fields.setColumnStretch(1, 2)
        self.address_form.reflow(width)
        self.navigation.refresh_mode()
        for layout in reversed(list(self.stack.findChildren(QLayout))):
            layout.invalidate()
            # 状态区在扫码和配对码页之间复用；先同步子布局约束，再测量各页自然高度。
            layout.activate()
        stack_layout = self.stack.layout()
        assert stack_layout is not None
        stack_layout.invalidate()
        self._layout.invalidate()
        if self._expanded:
            height = self.stack.heightForWidth(self.width())
            # 只记录正常扫码的自然尺寸，避免错误提示和续连表单反向抬高下一轮的下限。
            if compact_status:
                self._scan_size = QSize(self.width(), height)
            elif failed:
                reserve = (self._scan_size.height() if self._scan_size.width() == self.width()
                           else self.qr_label.height())
                height = max(height, reserve)
            self.stack.setFixedHeight(height)
            # 首帧页签可能还处于紧凑模式，布局的尺寸提示同时计入导航的最小高度。
            natural_height = self._layout.sizeHint().height()
            changed = natural_height != self._natural_height
            self._natural_height = natural_height
            self._content.setGeometry(0, 0, self.width(), natural_height)
            self._layout.activate()
            if not self._preparing_reveal:
                if self._transition_active and changed:
                    self._animate_reveal()
                elif not self._transition_active:
                    self._finish_reveal(wait_for_paint=False)
        self._render_qr()
        self.updateGeometry()

    def paintEvent(self, event):
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setPen(QColor(BaseStyles.color("BORDER_COLOR")))
        painter.drawLine(0, self._natural_height - 1, self.rect().right(), self._natural_height - 1)
        if self._release_pending:
            self._release_reveal()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if event.size().width() != event.oldSize().width():
            self._schedule_reflow()

    def eventFilter(self, watched, event):
        if watched is self.parentWidget():
            if event.type() == QEvent.Type.Hide and self._transition_active:
                self.collapse(animated=False)
            elif event.type() == QEvent.Type.Paint and self._release_pending and not self._expanded:
                # 外壳已隐藏，父级完成终点绘制后才能恢复昂贵布局；新过渡会停止此计时器。
                self._paint_release_timer.start(0)
        if (event.type() == QEvent.Type.FocusIn and isinstance(event, QFocusEvent)
                and event.reason() in (
                    Qt.FocusReason.TabFocusReason, Qt.FocusReason.BacktabFocusReason,
                )
                and self._expanded and self._transition_active and not self._preparing_reveal):
            self._finish_reveal(wait_for_paint=False)
        if event.type() == QEvent.Type.Resize:
            area = self.scroll_area
            if area is not None and watched is area.viewport():
                self._render_qr()
        return super().eventFilter(watched, event)

    def event(self, event):
        result = super().event(event)
        if event.type() == QEvent.Type.DevicePixelRatioChange and hasattr(self, "_qr_image"):
            self._render_qr()
        return result

    def hideEvent(self, event):
        super().hideEvent(event)
        if self._expanded:
            self.collapse(animated=False)
        elif self._transition_active and not self._finishing_reveal:
            self._finish_reveal(wait_for_paint=False)

    def prepare_shutdown(self):
        """应用监督器接管取消和等待；视图只清空秘密、停止视觉更新并关闭准入。"""
        self._shutting_down = True
        self._pending_page = None
        self._pending_refresh = False
        self._clear_secrets()
        self.progress_ring.stop()
        self.collapse(animated=False)
        self.setEnabled(False)

    def closeEvent(self, event):
        self.collapse(animated=False)
        super().closeEvent(event)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self.collapse()
            event.accept()
            return
        super().keyPressEvent(event)
