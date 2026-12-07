"""用原生 Qt 旋钮选择投屏参数的离散档位。"""

from __future__ import annotations

import sys
from collections.abc import Sequence
from math import atan2, ceil, degrees, hypot
from typing import cast
from weakref import proxy

from PySide6.QtCore import (
    QAbstractAnimation,
    QEasingCurve,
    QEvent,
    QPointF,
    QRectF,
    QSignalBlocker,
    QSize,
    Qt,
    Slot,
)
from PySide6.QtGui import (
    QAccessible,
    QAccessibleValueInterface,
    QColor,
    QFont,
    QFontMetricsF,
    QMouseEvent,
    QPainter,
    QPen,
)
from PySide6.QtWidgets import (
    QAbstractSlider,
    QAccessibleWidget,
    QDial,
    QSizePolicy,
    QStyle,
    QWidget,
)
from qfluentwidgets import themeColor
from shiboken6 import VoidPtr, getCppPointer

from gui.styles import BaseStyles, FontRole
from gui.styles.fluent import apply_focus_indicator
from gui.widgets.frame_animation import FrameAnimation


class _DialValue(QAccessibleValueInterface):
    """将系统辅助功能的数值读写映射到投屏参数的离散档位。"""

    def __init__(self, dial: RemoteParameterDial) -> None:
        super().__init__()
        self._dial = proxy(dial)
        # scrcpy 的默认尺寸对应不限制（0），但在旋钮上仍排在数值档之后。
        numbers = (raw.removesuffix("p") for raw, _, _ in dial.options)
        self._numbers = tuple(int(number) if number.isdecimal() else 0 for number in numbers)

    def currentValue(self) -> str | int:
        # Cocoa 直接用此值作为 AXValue，Windows 的 UIA RangeValue 则要求数字。
        if sys.platform == "darwin":
            return self._dial.readout()
        return self._numbers[self._dial.value()]

    def minimumValue(self) -> int:
        return min(self._numbers)

    def maximumValue(self) -> int:
        return max(self._numbers)

    def minimumStepSize(self) -> int:
        values = sorted(set(self._numbers))
        return min((b - a for a, b in zip(values, values[1:])), default=0)

    def setCurrentValue(self, value: object) -> None:
        dial = self._dial
        if not dial.isEnabled():
            return
        if isinstance(value, str):
            for i, (raw, _, _) in enumerate(dial.options):
                if value in (raw, dial.readout(i)):
                    dial.setValue(i)
                    return
        if isinstance(value, (int, float)) and self.minimumValue() <= value <= self.maximumValue():
            closest = min(range(len(self._numbers)), key=lambda i: abs(self._numbers[i] - value))
            dial.setValue(closest)


class _AccessibleDial(QAccessibleWidget):
    """以真实读数呈现旋钮，增减动作仍然逐档执行。"""

    def __init__(self, dial: RemoteParameterDial) -> None:
        # Cocoa 将 Dial 映射为普通组，Slider 则提供系统可调节控件的角色。
        role = QAccessible.Role.Slider if sys.platform == "darwin" else QAccessible.Role.Dial
        super().__init__(dial, role)
        self._dial = proxy(dial)
        self._values = _DialValue(dial)

    def interface_cast(self, t: QAccessible.InterfaceType) -> int:
        if t == QAccessible.InterfaceType.ValueInterface:
            # Qt 的返回类型是 void*，PySide 的虚方法要求包装后的指针，直接返回地址整数不安全。
            return cast(int, VoidPtr(getCppPointer(self._values)[0]))
        # 未实现的接口也必须以空指针返回；Cocoa 在读取子元素时会逐项探测。
        pointer = super().interface_cast(t)
        return pointer if pointer is not None else cast(int, VoidPtr(0))

    def text(self, t: QAccessible.Text) -> str:
        return self._dial.readout() if t == QAccessible.Text.Value else super().text(t)

    def setText(self, t: QAccessible.Text, text: str) -> None:
        if t == QAccessible.Text.Value:
            self._values.setCurrentValue(text)
        else:
            super().setText(t, text)

    def actionNames(self) -> list[str]:
        names = super().actionNames()
        if self._dial.isEnabled():
            names.extend((self.increaseAction(), self.decreaseAction()))
        return names

    def doAction(self, name: str) -> None:
        if name in (self.increaseAction(), self.decreaseAction()):
            if self._dial.isEnabled():
                step = 1 if name == self.increaseAction() else -1
                self._dial.setValue(self._dial.value() + step)
        else:
            super().doAction(name)


class RemoteParameterDial(QDial):
    """值是只读档位表的索引，原始配置、显示文本和单位分别保存在同一项内。"""

    def __init__(
        self, title: str, options: Sequence[tuple[str, str, str]], parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        if not options:
            raise ValueError("旋钮至少需要一个档位")
        self.options = tuple(options)
        self._segment_step = 270 / max(1, len(self.options) - 1)
        self._segment_span = min(58.0, self._segment_step * .72)
        self._title = title
        self._visual_position = float(self.value())
        self._motion: FrameAnimation | None = None
        accessible = _AccessibleDial(self)
        QAccessible.registerAccessibleInterface(accessible)
        # Qt 缓存持有原生指针，PySide 仍拥有包装。用元组使动态属性保留 Python 强引用，
        # 直到 QWidget 发出 destroyed、Qt 清完缓存；退出时释放信号回调不会影响该引用。
        self.setProperty("_adblabDialAccessibility", (accessible,))
        self.setAccessibleName(title)
        self.setRange(0, len(self.options) - 1)
        self.setSingleStep(1)
        self.setPageStep(1)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        apply_focus_indicator(self, keyboard_only=True)
        self._sync_readout()
        self.refresh_metrics()
        BaseStyles.fonts_changed.connect(self.refresh_metrics)
        BaseStyles.theme_changed.connect(self._repaint_dial)
        BaseStyles.accent_color_changed.connect(self._repaint_dial)

    @Slot()
    def refresh_metrics(self) -> None:
        """按当前界面字体重算自然尺寸，各参数共用圆弧和标题基线。"""
        font = BaseStyles.font_for_role(FontRole.UI)
        self.setFont(font)
        metrics = QFontMetricsF(font, self)
        # 以标题的逻辑像素行高作基准，避开 Cocoa 与 Windows 对 pt 的不同换算。
        line_height = metrics.height()
        self._radius = max(36, ceil(line_height * 1.8))
        self._value_font = QFont(font)
        self._value_font.setPixelSize(round(self._radius * .63))
        self._value_font.setWeight(QFont.Weight.DemiBold)
        self._unit_font = QFont(font)
        self._unit_font.setPixelSize(round(self._radius * .30))
        self._unit_height = QFontMetricsF(self._unit_font, self).height()
        self._value_height = QFontMetricsF(self._value_font, self).height()
        self._center_y = self._radius + 11
        self._caption_y = self._center_y + self._radius
        self._size = QSize(
            max(2 * self._radius + 34, ceil(metrics.horizontalAdvance(self._title)) + 8),
            self._caption_y + ceil(metrics.height()) + 11,
        )
        self.updateGeometry()
        self.update()

    def sizeHint(self) -> QSize:
        return self._size

    def minimumSizeHint(self) -> QSize:
        return self._size

    @Slot()
    def _repaint_dial(self) -> None:
        self.update()

    def sliderChange(self, change: QAbstractSlider.SliderChange) -> None:
        super().sliderChange(change)
        if change == QAbstractSlider.SliderChange.SliderValueChange:
            # 预设会阻断业务信号；实际读数立即提交，高亮位置独立过渡。
            self._sync_readout()
            self._move_highlight()

    def _can_animate(self) -> bool:
        return (self.isEnabled() and self.isVisible() and not self.window().isMinimized()
                and bool(self.style().styleHint(QStyle.StyleHint.SH_Widget_Animate)))

    def _move_highlight(self) -> None:
        start, target = self._visual_position, float(self.value())
        if start == target or not self._can_animate():
            if self._motion is not None:
                self._motion.stop()
            self._set_visual_position(target)
            return
        if self._motion is None:
            self._motion = FrameAnimation(self)
            self._motion.setEasingCurve(QEasingCurve.Type.OutCubic)
            self._motion.valueChanged.connect(self._set_visual_position)
            self._motion.stateChanged.connect(self._motion_state_changed)
        # 重定向从已经绘制的位置起步；配置插值端点时不呈现旧动画的中间值。
        with QSignalBlocker(self._motion):
            self._motion.stop()
            self._motion.setDuration(round(120 + min(100, 20 * abs(target - start))))
            self._motion.setStartValue(start)
            self._motion.setEndValue(target)
        self._motion.start()

    def _set_visual_position(self, position: float) -> None:
        if self._visual_position != position:
            self._visual_position = position
            self.update()

    def _motion_state_changed(self, state: object, _previous: object) -> None:
        # 宿主隐藏、最小化或关闭会停止局部时钟；下次显示直接使用当前档位。
        if state == QAbstractAnimation.State.Stopped:
            self._set_visual_position(float(self.value()))

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        if (event.type() in (QEvent.Type.EnabledChange, QEvent.Type.StyleChange)
                and self._motion is not None and not self._can_animate()):
            self._motion.stop()

    def readout(self, index: int | None = None) -> str:
        """返回指定档位或当前档位的本地化读数，保留单位和命名档。"""
        _, text, unit = self.options[self.value() if index is None else index]
        return f"{text} {unit}".strip()

    def _sync_readout(self) -> None:
        readout = self.readout()
        self.setAccessibleDescription(readout)
        self.setToolTip(f"{self._title} · {readout}")

    def _index_at(self, point: QPointF, *, dragging: bool = False) -> int | None:
        x, y = point.x() - self.width() / 2, self._center_y - point.y()
        distance = hypot(x, y)
        if distance < self._radius * .32 or (not dragging and distance > self._radius + 10):
            return None
        sweep = (225 - degrees(atan2(y, x))) % 360
        if sweep > 270:
            # 首尾弧伸入底部开口，圆头也可点选；中间留白不触发首尾跳档。
            end_margin = self._segment_span / 2 + degrees(3.2 / (self._radius - 1))
            if 270 + end_margin < sweep < 360 - end_margin:
                return None
            sweep = 0 if sweep > 315 else 270
        return round(sweep * self.maximum() / 270)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() != Qt.MouseButton.LeftButton:
            event.ignore()
            return
        self.setFocus(Qt.FocusReason.MouseFocusReason)
        index = self._index_at(event.position())
        if index is not None:
            self.setSliderDown(True)
            self.setSliderPosition(index)
        self.update()
        event.accept()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self.isSliderDown():
            index = self._index_at(event.position(), dragging=True)
            if index is not None:
                self.setSliderPosition(index)
            event.accept()
        else:
            event.ignore()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self.isSliderDown():
            index = self._index_at(event.position(), dragging=True)
            if index is not None:
                self.setSliderPosition(index)
            self.setSliderDown(False)
            event.accept()
        else:
            event.ignore()

    def wheelEvent(self, event) -> None:
        # 页面滚动不得顺带修改投屏配置；仅当前焦点旋钮接收滚轮。
        if self.hasFocus():
            super().wheelEvent(event)
        else:
            event.ignore()

    def paintEvent(self, event) -> None:
        radius, cx, cy = self._radius, self.width() / 2, self._center_y
        track = QColor("#606870" if BaseStyles.resolved_theme() == "Dark" else "#c6cdd3")
        primary = QColor(BaseStyles.color("TEXT_PRIMARY" if self.isEnabled() else "TEXT_DISABLED"))
        secondary = QColor(BaseStyles.color("TEXT_SECONDARY")) if self.isEnabled() else primary
        accent = themeColor() if self.isEnabled() else primary
        ring = radius - 1
        arc = QRectF(cx - ring, cy - ring, 2 * ring, 2 * ring)
        pos = self.value()

        def pen(color: QColor, width: float) -> QPen:
            return QPen(color, width, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        track_pen, active_pen = pen(track, 4.8), pen(accent, 6.4)
        span = self._segment_span
        first = 225 if len(self.options) > 1 else 90
        for index in range(len(self.options)):
            start = first - index * self._segment_step + span / 2
            painter.setPen(track_pen)
            painter.drawArc(arc, round(start * 16), -round(span * 16))
            # 高亮在相邻的两段间等量交接，换档过程中仍保留每个弧段之间的空隙。
            offset = self._visual_position - index
            head, tail = max(0.0, offset), min(1.0, offset + 1.0)
            if head < tail:
                painter.setPen(active_pen)
                painter.drawArc(arc, round((start - head * span) * 16),
                                -round((tail - head) * span * 16))

        _, text, unit = self.options[pos]
        value_font = QFont(self._value_font)
        width = QFontMetricsF(value_font, self).horizontalAdvance(text)
        usable = radius * 1.62
        if width > usable:
            value_font.setPixelSize(max(1, int(value_font.pixelSize() * usable / width)))
        painter.setFont(value_font)
        painter.setPen(primary)
        top = cy - (self._value_height + (self._unit_height if unit else 0)) / 2
        center = Qt.AlignmentFlag.AlignCenter
        painter.drawText(QRectF(0, top, self.width(), self._value_height), center, text)
        if unit:
            painter.setPen(secondary)
            painter.setFont(self._unit_font)
            painter.drawText(QRectF(0, top + self._value_height, self.width(), self._unit_height),
                             center, unit)
        painter.setFont(self.font())
        painter.setPen(primary)
        painter.drawText(QRectF(0, self._caption_y, self.width(), self.height() - self._caption_y),
                         Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop, self._title)
        if self.hasFocus() and self.property("adblabKeyboardFocus"):
            painter.setPen(pen(accent, 1))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(QRectF(self.rect()).adjusted(1, 1, -1, -1), 6, 6)
        painter.end()
