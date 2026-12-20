"""卡片内的逐项结果，仅通过原始作业身份切换正在阅读的正文。"""

from __future__ import annotations

from math import ceil
from uuid import uuid4

from PySide6.QtCore import QPointF, QRect, QSize, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import (
    QAbstractButton,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import BodyLabel, FluentIcon, PrimaryPushButton, TransparentPushButton

from gui.i18n import tr
from gui.styles import BaseStyles, FontRole
from gui.styles.fluent import apply_font_role, apply_label_role, configure_fluent_control
from gui.styles.icon_loader import DEVICE_ICON
from gui.styles.tokens import radius, spacing
from gui.widgets.task_action_gesture import TaskActionGesture


def task_status_color(tone: str) -> str:
    """状态节点、文字和逐项结果共用任务中心的主题色。"""
    return {
        "success": "TASK_SUCCESS", "warning": "TASK_WARNING",
        "danger": "TASK_ERROR", "accent": "TASK_RUNNING",
    }.get(tone, "TASK_SECONDARY")


def paint_task_status(
    painter: QPainter, x: float, y: float, tone: str, color: QColor, *,
    scale: float = 1.0, selected: bool = False,
) -> None:
    """时间线、任务状态和逐项结果共用同一套状态图形。"""
    painter.save()
    painter.translate(x, y)
    painter.scale(scale, scale)
    if selected:
        highlight = QColor(color)
        highlight.setAlpha(38)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(highlight)
        painter.drawEllipse(QPointF(), 11, 11)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.setPen(QPen(color, 1.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap,
                        Qt.PenJoinStyle.RoundJoin))
    painter.drawEllipse(QPointF(), 8, 8)
    path = QPainterPath()
    if tone == "success":
        path.moveTo(-3.6, 0)
        path.lineTo(-1, 2.6)
        path.lineTo(3.7, -2.5)
    elif tone == "danger":
        path.moveTo(-2.6, -2.6)
        path.lineTo(2.6, 2.6)
        path.moveTo(2.6, -2.6)
        path.lineTo(-2.6, 2.6)
    elif tone == "warning":
        path.moveTo(0, -4)
        path.lineTo(0, 0.5)
        painter.drawPoint(QPointF(0, 3.8))
    elif tone == "accent":
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(color)
        painter.drawEllipse(QPointF(), 3, 3)
    else:
        path.moveTo(-3, 0)
        path.lineTo(3, 0)
    painter.drawPath(path)
    painter.restore()


def fit_result_output(output: QPlainTextEdit, maximum: int = 320, *, padding: int = 8) -> None:
    """按实际换行和回退字形收紧正文，达到视口上限后不再布局后续段落。"""
    document = output.document()
    text_layout = document.documentLayout()
    block = document.begin()
    height = 0.0
    while block.isValid() and height < maximum:
        height += text_layout.blockBoundingRect(block).height()
        block = block.next()
    content = max(output.fontMetrics().lineSpacing(), height)
    output.setFixedHeight(ceil(min(maximum, content + padding)))


class TaskConsole(QWidget):
    """卡片内共用输出底色和留白，文本选择和滚动仍由原编辑器负责。"""

    def __init__(self, output: QPlainTextEdit, parent: QWidget):
        super().__init__(parent)
        self.setObjectName("taskConsole")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(9, spacing("sm"), 9, spacing("sm"))
        layout.addWidget(output)
        BaseStyles.theme_changed.connect(self._sync_theme)
        self._sync_theme()

    def _sync_theme(self, *_args) -> None:
        self.setStyleSheet(
            f"#taskConsole {{background: {BaseStyles.color('LOG_BACKGROUND')}; "
            "border-radius: 8px;}"
        )


class ScreenshotPreview(QWidget):
    """仅显示本次阅读请求的缩略图，收起或换项时释放已显示的像素。"""

    requested = Signal(str, str)

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self._token = ""
        self._path = ""
        self.image = QLabel(self)
        self.caption = BodyLabel(self)
        self.caption.setTextFormat(Qt.TextFormat.PlainText)
        self.caption.setWordWrap(True)
        self.caption.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)
        layout.addWidget(self.image)
        layout.addWidget(self.caption, 1)
        self.hide()

    def present(self, path: str, name: str = "") -> None:
        if path == self._path:
            return
        self.hide()
        self.image.clear()
        self.caption.setText(name)
        self.setAccessibleName(name)
        self._token = uuid4().hex if path else ""
        self._path = path
        if path:
            self.requested.emit(self._token, path)

    def receive(self, result: tuple) -> None:
        token, size, image = result
        if not self._token or token != self._token:
            return
        pixmap = QPixmap.fromImage(image)
        pixmap.setDevicePixelRatio(2.0)
        self.image.setPixmap(pixmap)
        text = f"{self.caption.text()}\n{size.width()} × {size.height()} · PNG"
        self.caption.setText(text)
        self.setAccessibleName(text)
        self.show()


class _DeviceResult(QAbstractButton):
    """名称和错误只在绘制时省略，辅助技术仍能获取完整名称和错误摘要。"""

    def __init__(self, job_id: str, parent: QWidget):
        super().__init__(parent)
        self.job_id = job_id
        self.name = self.state = self.issue = ""
        self.tone = ""
        self.setCheckable(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def nextCheckState(self) -> None:
        # 只有阅读器接受这次切换后才更新选中态，重复点击不能取消当前项。
        return

    def set_result(self, name: str, state: str, tone: str, issue: str) -> None:
        self.name, self.state, self.tone, self.issue = name, state, tone, issue
        self.setAccessibleName(f"{name} · {state}")
        self.setAccessibleDescription(issue)
        self.setToolTip("\n".join(filter(None, (self.accessibleName(), issue))))
        apply_font_role(self, FontRole.UI_SMALL)
        self.updateGeometry()
        self.update()

    def _text_height(self) -> int:
        return (2 if self.issue else 1) * (self.fontMetrics().height() + 3)

    def sizeHint(self) -> QSize:
        # 单行设备保留点击区域，只有带错误说明的行才需要第二行高度。
        return QSize(220, max(36, self._text_height() + spacing("lg")))

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        surface = "BUTTON_HOVER" if self.underMouse() else "LOG_BACKGROUND"
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(BaseStyles.color(surface)))
        painter.drawRoundedRect(self.rect(), radius("md"), radius("md"))
        line = self.fontMetrics().height() + 3
        y = (self.height() - self._text_height()) // 2
        active = "LOG_INFO" if BaseStyles.resolved_theme() == "Dark" else "BORDER_FOCUS"
        device_color = active if self.isChecked() or self.hasFocus() else "TEXT_SECONDARY"
        DEVICE_ICON.render(painter, QRect(12, (self.height() - 16) // 2, 16, 16),
                           stroke=BaseStyles.color(device_color))
        end = self.width() - 12
        state_w = min(self.fontMetrics().horizontalAdvance(self.state) + 3, self.width() // 2)

        def draw(text: str, x: int, top: int, width: int, color: str) -> None:
            painter.setPen(QColor(BaseStyles.color(color)))
            text = painter.fontMetrics().elidedText(text, Qt.TextElideMode.ElideRight, width)
            painter.drawText(QRect(x, top, width, line), Qt.AlignmentFlag.AlignVCenter, text)

        color_key = task_status_color(self.tone)
        draw(self.state, end - state_w, y, state_w, color_key)
        if self.tone:
            paint_task_status(
                painter, end - state_w - 12, y + line / 2, self.tone,
                QColor(BaseStyles.color(color_key)), scale=0.73,
            )
            state_w += 20
        if self.issue:
            draw(self.issue, 36, y + line, end - 36, "TASK_ERROR")
        font = self.font()
        font.setBold(True)
        painter.setFont(font)
        if self.hasFocus():
            font.setUnderline(True)
            painter.setFont(font)
        draw(self.name, 36, y, end - 44 - state_w, active if self.isChecked() else "TEXT_PRIMARY")


class DeviceResults(QWidget):
    """宽窗并排、窄窗纵排，失败项靠前。顺序变化不替换仍在使用的按钮。"""

    selected = Signal(str)

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self.grid = QGridLayout(self)
        self.grid.setContentsMargins(0, 0, 0, 0)
        self.grid.setSpacing(6)
        self.buttons: list[_DeviceResult] = []
        self._columns = 0
        self.hide()

    def present(self, entries: list[tuple[str, str, str, str, str]]) -> None:
        """只接收安全显示文本，不根据设备名称、位置或当前设备选择绑定正文。"""
        previous = {button.job_id: button for button in self.buttons}
        buttons = []
        for job_id, name, state, tone, issue in entries:
            button = previous.pop(job_id, None)
            if button is None:
                button = _DeviceResult(job_id, self)
                gesture = TaskActionGesture(button, lambda key=job_id: (key, False, ""))
                gesture.activated.connect(self._activate)
            button.set_result(name, state, tone, issue)
            buttons.append(button)
        for old in previous.values():
            self.grid.removeWidget(old)
            old.hide()
            old.deleteLater()
        changed = buttons != self.buttons
        self.buttons = buttons
        self._arrange(force=changed)
        self.setVisible(bool(buttons))

    def _activate(self, job_id: str, _stop: bool, _revision: str) -> None:
        if self.isVisible() and any(b.job_id == job_id for b in self.buttons):
            self.selected.emit(job_id)

    def select(self, job_id: object) -> None:
        for button in self.buttons:
            button.setChecked(button.job_id == job_id)

    def refresh_style(self) -> None:
        for button in self.buttons:
            apply_font_role(button, FontRole.UI_SMALL)
            button.updateGeometry()
            button.update()
        self._arrange()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._arrange()

    def _arrange(self, *, force: bool = False) -> None:
        if not self.buttons:
            return
        minimum = max(240, self.buttons[0].fontMetrics().height() * 14)
        columns = 2 if len(self.buttons) > 1 and self.width() >= minimum * 2 + 6 else 1
        if not force and self._columns == columns:
            return
        self._columns = columns
        for i, button in enumerate(self.buttons):
            self.grid.removeWidget(button)
            self.grid.addWidget(button, i // columns, i % columns)
            button.show()


class InstallRetry(QWidget):
    """核对原批次的设备和文件后才允许重试，卡片收起或切换时撤销确认。"""

    confirmed = Signal(str)

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self._request = ""
        self._labels: tuple[str, ...] = ()
        self._confirming = False
        self.hint = BodyLabel(self)
        self.hint.setTextFormat(Qt.TextFormat.PlainText)
        self.hint.setWordWrap(True)
        self.hint.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.ask = PrimaryPushButton(FluentIcon.SYNC, tr("仅重试失败项"), self)
        self.submit = PrimaryPushButton(tr("确认重试"), self)
        self.cancel = TransparentPushButton(tr("取消"), self)
        layout = QGridLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setVerticalSpacing(spacing("sm"))
        layout.setColumnStretch(0, 1)
        layout.addWidget(self.hint, 0, 0)
        layout.addWidget(self.ask, 0, 1, Qt.AlignmentFlag.AlignRight)
        # 确认按钮错开第一次点击的位置，双击不能绕过确认。
        layout.addWidget(self.submit, 1, 0, Qt.AlignmentFlag.AlignLeft)
        layout.addWidget(self.cancel, 1, 1, Qt.AlignmentFlag.AlignRight)
        self.refresh_style()
        self.hide()

    def refresh_style(self) -> None:
        apply_label_role(self.hint, FontRole.UI_SMALL, color_key="TEXT_SECONDARY")
        for button in (self.ask, self.submit, self.cancel):
            configure_fluent_control(button)

    def present(self, request: str, labels: tuple[str, ...]) -> None:
        if (request, labels) != (self._request, self._labels):
            self._request, self._labels = request, labels
            self.reset()
        self.setVisible(bool(labels))

    def reset(self) -> None:
        self._confirming = False
        self.hint.setText(tr("已成功的安装项不会重复执行。"))
        self.submit.hide()
        self.cancel.hide()
        self.ask.show()

    def confirm(self) -> None:
        if self._labels and self.isVisible():
            self._confirming = True
            self.hint.setText("\n".join((tr("请确认重试以下安装项"), *self._labels)))
            self.ask.hide()
            self.submit.show()
            self.cancel.show()
            self.cancel.setFocus(Qt.FocusReason.OtherFocusReason)

    def accept(self) -> None:
        if self._confirming and self._labels and self.isVisible():
            self.reset()
            self.confirmed.emit(self._request)
