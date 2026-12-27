"""区分滚轮、触控板和滑块输入，避免不同来源的滚动目标互相覆盖。"""

from __future__ import annotations

from math import exp

from PySide6.QtCore import (
    QAbstractAnimation,
    QEasingCurve,
    QEvent,
    QObject,
    QSignalBlocker,
    Qt,
    QTimer,
)
from PySide6.QtGui import QMouseEvent, QWheelEvent
from PySide6.QtWidgets import QAbstractScrollArea, QApplication, QScrollBar
from qfluentwidgets import ScrollBarHandleDisplayMode, SmoothScrollBar

from gui.widgets.frame_animation import FrameAnimation


class ScrollHandleFeedback(QObject):
    """只观察可见滑块的位置和指针，不接管滚动输入或改动命中区域。"""

    # Fluent 已按主题提供半透明的黑色或白色，再降低静止时的对比度。
    _IDLE_OPACITY = 0.23

    def __init__(self, bar: SmoothScrollBar | QScrollBar) -> None:
        super().__init__(bar)
        self._bar = bar
        self._active = False
        self._idle = QTimer(self)
        self._idle.setSingleShot(True)
        self._idle.setInterval(520)
        self._idle.timeout.connect(self._fade_back)
        if isinstance(bar, SmoothScrollBar):
            # 导航原本会完全隐藏滑块。复用控件自己的动画，避免两个时钟同时写透明度。
            bar.setHandleDisplayMode(ScrollBarHandleDisplayMode.ALWAYS)
            bar.handle.opacityAni.stop()
            bar.handle.setOpacity(self._IDLE_OPACITY)
        bar.valueChanged.connect(self._show_feedback)
        bar.installEventFilter(self)

    def _show_feedback(self) -> None:
        if not self._bar.isVisible():
            return
        self._idle.start()
        if not self._active:
            self._set_active(True)

    def _fade_back(self) -> None:
        if self._bar.underMouse() or self._bar.isSliderDown():
            return
        self._set_active(False)

    def _resume_highlight(self) -> None:
        # 同一轮中可能已切走又返回，不能重新启动新一轮输入的渐亮动画。
        bar = self._bar
        if (self._active and isinstance(bar, SmoothScrollBar) and bar.isVisible()
                and bar.handle.opacityAni.state() == QAbstractAnimation.State.Stopped):
            self._set_active(True)

    def _set_active(self, active: bool) -> None:
        self._active = active
        bar = self._bar
        if isinstance(bar, QScrollBar):
            # 原生侧栏只在状态切换时刷新这个滚动条的样式，避免滚动逐帧重算整页。
            bar.setProperty("adblabScrolling", active)
            bar.style().unpolish(bar)
            bar.style().polish(bar)
            bar.update()
            return
        handle = bar.handle
        animation = handle.opacityAni
        if (active and animation.state() == QAbstractAnimation.State.Running
                and animation.endValue() == self._IDLE_OPACITY):
            # 淡回中途反向时，Qt 的当前动画帧可能在正文移动后单独重绘滑块。
            # 保留当前亮度，下一轮再续接；连续输入由 _active 合并，隐藏则放弃续接。
            animation.stop()
            QTimer.singleShot(0, self, self._resume_highlight)
            return
        animation.stop()
        if not bar.isVisible():
            handle.setOpacity(self._IDLE_OPACITY)
            return
        animation.setStartValue(handle.opacity)
        animation.setEndValue(1.0 if active else self._IDLE_OPACITY)
        animation.setDuration(90 if active else 240)
        animation.start()

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802
        kind = event.type()
        if kind == QEvent.Type.Hide:
            self._idle.stop()
            if self._active or isinstance(self._bar, SmoothScrollBar):
                self._set_active(False)
        elif kind in (QEvent.Type.Enter, QEvent.Type.MouseButtonPress):
            if isinstance(self._bar, SmoothScrollBar):
                self._show_feedback()
        elif kind in (QEvent.Type.Leave, QEvent.Type.MouseButtonRelease, QEvent.Type.UngrabMouse):
            if self._active:
                self._idle.start()
        return False


class VerticalHandleDrag(QObject):
    """从按下位置累计位移，避免 Fluent 逐次截断小步拖动产生的误差。"""

    def __init__(self, bar: SmoothScrollBar) -> None:
        super().__init__(bar)
        self._bar = bar
        self._anchor: tuple[float, int] | None = None
        # Fluent 的滚轮目标独立于可见值。外部定位后，下一次小刻度必须从当前值继续。
        bar.valueChanged.connect(bar.resetValue)
        bar.installEventFilter(self)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802
        kind = event.type()
        if kind in (QEvent.Type.MouseButtonRelease, QEvent.Type.Hide, QEvent.Type.UngrabMouse):
            self._anchor = None
        if not isinstance(event, QMouseEvent):
            return False
        bar = self._bar
        if kind == QEvent.Type.MouseButtonPress:
            self._anchor = None
            if (event.button() == Qt.MouseButton.LeftButton
                    and bar.handle.geometry().contains(event.position().toPoint())):
                self._anchor = event.position().y(), bar.value()
        elif (kind == QEvent.Type.MouseMove and self._anchor is not None
              and bar.isSliderDown() and event.buttons() & Qt.MouseButton.LeftButton):
            start_y, start_value = self._anchor
            # 使用原控件扣掉上下箭头和滑块后的轨道长度，保留轨道点击和释放信号。
            fraction = (event.position().y() - start_y) / max(1, bar._slideLength())
            distance = round(fraction * (bar.maximum() - bar.minimum()))
            bar.scrollTo(start_value + distance, useAni=False)
            bar.sliderMoved.emit()
            event.accept()
            return True
        return False


class SettingsWheelScroll(QObject):
    """沿用设置页入口的局部滚动控制器；外部定位、离页或禁用立即取消旧目标。"""

    def __init__(
        self, area: QAbstractScrollArea, overlay_bar: SmoothScrollBar | None = None,
    ) -> None:
        super().__init__(area)
        self.setObjectName("adblabWheelScroll")
        self._area = area
        self._viewport = area.viewport()
        self._bar = area.verticalScrollBar()
        self._target: int | None = None
        self._direction = 0
        self._writing = False
        self._shutdown = False
        self._position = float(self._bar.value())
        self._velocity = 0.0
        self._start_position = self._position
        self._start_velocity = 0.0
        self._segment_start_ms = 0
        self._animation = FrameAnimation(self, owner=area)
        self._animation.setDuration(420)
        self._animation.setStartValue(0.0)
        self._animation.setEndValue(420.0)
        self._animation.setEasingCurve(QEasingCurve.Type.Linear)
        self._animation.valueChanged.connect(self._apply_value)
        self._animation.finished.connect(self.cancel)
        self._bar.valueChanged.connect(self._on_external_value)
        self._bar.rangeChanged.connect(self.cancel)
        self._bar.actionTriggered.connect(self.cancel)
        self._bar.sliderPressed.connect(self.cancel)
        # Fluent 显示的是覆盖式滚动条；按下但尚未移动时也要先归还滚动控制权。
        if overlay_bar is not None:
            overlay_bar.sliderPressed.connect(self.cancel)
            overlay_bar.installEventFilter(self)
        self._viewport.installEventFilter(self)
        area.installEventFilter(self)

    def cancel(self, *_args: object) -> None:
        """停止待执行帧且丢弃旧目标，不回写滚动值，允许在隐藏和关闭边界重复调用。"""
        self._animation.stop()
        self._target = None
        self._direction = 0
        self._velocity = 0.0

    def prepare_shutdown(self) -> None:
        """异步关闭开始即停止过渡，并拒绝窗口尚可见期间晚到的滚轮输入。"""
        self._shutdown = True
        self.cancel()

    def _on_external_value(self, _value: int) -> None:
        if not self._writing:
            self.cancel()

    def _apply_value(self, elapsed_ms: float) -> None:
        if self._target is None:
            return
        # 临界阻尼保留位置与速度；按实际经过时间求值，帧间隔变化也不累积积分误差。
        # 28/s 使单刻度约 100ms 到达四分之三，余程柔和收尾，且不会越过目标回弹。
        rate = 28.0
        elapsed = max(0.0, elapsed_ms - self._segment_start_ms) / 1000.0
        error = self._start_position - self._target
        impulse = self._start_velocity + rate * error
        decay = exp(-rate * elapsed)
        self._position = self._target + (error + impulse * elapsed) * decay
        self._velocity = (self._start_velocity - rate * impulse * elapsed) * decay
        settled = (
            abs(self._position - self._target) < 0.25 and abs(self._velocity) < 8.0
        ) or elapsed_ms >= self._animation.duration()
        self._writing = True
        try:
            self._bar.setValue(self._target if settled else round(self._position))
        finally:
            self._writing = False
        if settled:
            self.cancel()

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802
        kind = event.type()
        if kind in (
            QEvent.Type.Hide, QEvent.Type.Close,
            QEvent.Type.MouseButtonPress, QEvent.Type.KeyPress,
        ):
            self.cancel()
        elif kind == QEvent.Type.EnabledChange and not self._area.isEnabled():
            self.cancel()
        if watched is self._viewport and isinstance(event, QWheelEvent):
            if self._shutdown or not self._area.isEnabled():
                event.accept()
                return True
            if (not self._area.isVisible()
                    or event.modifiers() != Qt.KeyboardModifier.NoModifier
                    or event.buttons() != Qt.MouseButton.NoButton):
                self.cancel()
                return False
            delta, pixels = event.angleDelta(), event.pixelDelta()
            phased = event.phase() != Qt.ScrollPhase.NoScrollPhase
            whole_notches = delta.y() != 0 and delta.y() % 120 == 0
            if not pixels.isNull():
                self.cancel()
                # 触控板已由系统给出方向和惯性。无阶段且带完整刻度的兼容事件仍交原控件。
                if abs(pixels.y()) <= abs(pixels.x()) or (not phased and whole_notches):
                    return False
                before = self._bar.value()
                self._bar.setValue(before - pixels.y())
                # 内层滚到尽头时，允许外层视口继续接收同一次手势。
                event.setAccepted(self._bar.value() != before)
                return True
            if delta.x() != 0 or not whole_notches or phased or event.inverted():
                self.cancel()
                return False
            if self._scroll_notches(delta.y() // 120):
                event.accept()
                return True
        return False

    def _scroll_notches(self, notches: int) -> bool:
        page_step = self._bar.pageStep()
        lines = QApplication.wheelScrollLines()
        # -1 表示平台没有提供行数（Windows“一次滚一屏”等）；负值直接相乘
        # 会翻转滚轮方向。此时按一页滚动，仍限制在单页预算内。
        step = self._bar.singleStep() * lines if lines > 0 else page_step
        offset = -notches * step
        offset = max(-page_step, min(page_step, offset))
        if offset == 0:
            self.cancel()
            return False
        current = self._bar.value()
        direction = 1 if offset > 0 else -1
        continuing = self._target is not None and direction == self._direction
        base = self._target if continuing and self._target is not None else current
        # 同向保留连续滚动距离，但待执行距离最多一页；反向直接从可见位置起算。
        target = max(
            self._bar.minimum(), current - page_step,
            min(self._bar.maximum(), current + page_step, base + offset),
        )
        if target == current:
            self.cancel()
            return False
        if target == self._target:
            return True
        # 同向只改变目标，续接当前浮点位置与速度；反向丢弃余速，首个运动帧就换向。
        self._start_position = self._position if continuing else float(current)
        self._start_velocity = self._velocity if continuing else 0.0
        # 一帧之间可能收到多个刻度；不能依赖 valueChanged(0) 初始化本段状态。
        self._position = self._start_position
        self._velocity = self._start_velocity
        self._target = target
        self._direction = direction
        state = self._animation.state()
        self._segment_start_ms = (
            0 if state == QAbstractAnimation.State.Stopped else self._animation.currentTime()
        )
        # 连续输入只延长截止时间，不能反复重启时钟而丢掉尚未绘制的帧时间。
        # duration 与 endValue 相等，线性动画的值始终就是经过的毫秒数。
        deadline = self._segment_start_ms + 420
        with QSignalBlocker(self._animation):
            if state == QAbstractAnimation.State.Stopped:
                self._animation.setCurrentTime(0)
            self._animation.setDuration(deadline)
            self._animation.setEndValue(float(deadline))
        if state == QAbstractAnimation.State.Stopped:
            self._animation.start()
        elif state == QAbstractAnimation.State.Paused:
            self._animation.resume()
        return self._animation.state() != QAbstractAnimation.State.Stopped
