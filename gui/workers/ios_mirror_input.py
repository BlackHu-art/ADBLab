"""iOS 原生预览的指针、键盘和输入法事件转换。"""

from __future__ import annotations

import time
from collections import deque

from PySide6.QtCore import QEvent, QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QInputMethodEvent, QKeyEvent, QKeySequence, QMouseEvent, QWheelEvent
from PySide6.QtWidgets import QApplication, QWidget

from services.remote.ios_native.keyboard import MAX_QUEUED_KEYS, MAX_TEXT_LENGTH, valid_text

_Pointer = tuple[str, float, float, float, float]
_HOME_TAP_MS = 250
_EDIT_KEYS: dict[int, str] = {
    Qt.Key.Key_Backspace: "backspace", Qt.Key.Key_Delete: "delete",
    Qt.Key.Key_Return: "return", Qt.Key.Key_Enter: "return", Qt.Key.Key_Escape: "escape",
    Qt.Key.Key_Left: "left", Qt.Key.Key_Right: "right",
    Qt.Key.Key_Up: "up", Qt.Key.Key_Down: "down",
}


class _WdaClicks:
    """仅为 WDA 延后短点按的松开，以便把真实双击作为一个设备端动作发送。"""

    def __init__(self, surface):
        self._surface = surface
        self._timer = QTimer(surface)
        self._timer.setSingleShot(True)
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._timer.timeout.connect(self.flush)
        self._up: _Pointer | None = None
        self._second: _Pointer | None = None
        self._origin = QPointF()
        self._started = 0.0
        self._moved = False

    def clear(self) -> None:
        self._timer.stop()
        self._up = self._second = None

    def flush(self) -> None:
        self._timer.stop()
        up, second = self._up, self._second
        self._up = self._second = None
        if up:
            self._surface.pointer.emit(*up)
        if second:
            self._surface.pointer.emit(*second)

    def route(self, sample: _Pointer, pos: QPointF) -> None:
        phase, x, y, aspect, stamp = sample
        # 单击很常用，最多留 180 毫秒合并双击；已经提交的第一击不能再追加双击。
        interval = min(180, QApplication.doubleClickInterval()) / 1000
        if phase in ("down", "double_down"):
            distance = QApplication.styleHints().mouseDoubleClickDistance()
            near = (pos - self._origin).manhattanLength() <= distance
            if self._up and near and self._up[3] == aspect and stamp - self._started <= interval:
                self._timer.stop()
                self._second = ("double_down", x, y, aspect, stamp)
            else:
                self.flush()
                self._surface.pointer.emit(*sample)
            self._origin, self._started, self._moved = pos, stamp, False
            return
        self._moved |= (pos - self._origin).manhattanLength() >= QApplication.startDragDistance()
        if phase == "move" and not self._moved:
            return
        short = not self._moved and stamp - self._started < interval
        if self._second and phase == "up" and short:
            self.clear()
            self._surface.pointer.emit("double", x, y, aspect, stamp)
        elif phase == "up" and short:
            self._up = sample
            self._timer.start(max(1, round((self._started + interval - stamp) * 1000)))
        else:
            self.flush()
            self._surface.pointer.emit(*sample)


class _TapSurface(QWidget):
    """转换视频上的单指操作，并在获得焦点时接收键盘和输入法提交。"""

    pointer = Signal(str, float, float, float, float)
    home_requested = Signal()
    interrupted = Signal()
    input_finished = Signal()
    keyboard_input = Signal(str, str)
    keyboard_focus_lost = Signal()
    keyboard_overflow = Signal()

    def __init__(self, backend, parent, *, home_indicator: bool = False):
        super().__init__(parent)
        self.backend = backend
        self._source = ""
        self._composing = False
        self.combine_taps = False
        self._clicks = _WdaClicks(self)
        self._geometry = None
        self._point = QPointF()
        self._has_home_indicator = home_indicator
        self._home_down: _Pointer | None = None
        self._home_origin = QPointF()
        self._home_hold = QTimer(self)
        self._home_hold.setSingleShot(True)
        self._home_hold.setTimerType(Qt.TimerType.PreciseTimer)
        self._home_hold.timeout.connect(self._begin_edge_gesture)
        self._wheel_end = QTimer(self)
        self._wheel_end.setSingleShot(True)
        self._wheel_end.timeout.connect(self._finish_wheel)
        self.setAttribute(Qt.WidgetAttribute.WA_NativeWindow)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground)
        self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)

    def set_keyboard_enabled(self, enabled: bool) -> None:
        """控制通道就绪后才开放键入；关闭通道时丢弃候选及待发文本。"""
        if self.testAttribute(Qt.WidgetAttribute.WA_InputMethodEnabled) == enabled:
            return
        self.setAttribute(Qt.WidgetAttribute.WA_InputMethodEnabled, enabled)
        if not enabled:
            self._composing = False
            self.keyboard_focus_lost.emit()

    def input_visible(self) -> bool:
        """最小化时 Qt 可能保留焦点与可见标记，隐藏过程中也可能先失焦再收到 Hide。"""
        window = self.window()
        return self.isVisible() and not window.isHidden() and not window.isMinimized()

    def _accepts_keyboard(self) -> bool:
        return (self.testAttribute(Qt.WidgetAttribute.WA_InputMethodEnabled)
                and self.hasFocus() and self.input_visible()
                and QApplication.activeWindow() is self.window())

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if not self._accepts_keyboard() or self._composing:
            super().keyPressEvent(event)
            return
        if event.matches(QKeySequence.StandardKey.Paste):
            if not event.isAutoRepeat():
                mime = QApplication.clipboard().mimeData()
                if (mime is not None and mime.hasFormat("text/plain")
                        and not mime.hasImage() and not mime.hasUrls()):
                    pasted = mime.text().replace("\r\n", "\n").replace("\r", "\n")
                    self._commit_text(pasted)
            event.accept()
            return
        mods = event.modifiers() & ~Qt.KeyboardModifier.KeypadModifier
        edit_key = _EDIT_KEYS.get(event.key())
        if edit_key and mods == Qt.KeyboardModifier.NoModifier:
            self.keyboard_input.emit("key", edit_key)
        elif (mods & ~(Qt.KeyboardModifier.ShiftModifier | Qt.KeyboardModifier.GroupSwitchModifier)
              or edit_key or not valid_text(event.text())):
            super().keyPressEvent(event)
            return
        else:
            self.keyboard_input.emit("text", event.text())
        event.accept()

    def inputMethodEvent(self, event: QInputMethodEvent) -> None:
        if not self._accepts_keyboard():
            event.ignore()
            return
        # 输入法可以在同一事件中提交上一段并继续组词。远端光标上下文不可回读。
        self._composing = bool(event.preeditString())
        commit = event.commitString()
        if event.replacementLength() == 0 and event.replacementStart() == 0:
            self._commit_text(commit)
        event.accept()

    def _commit_text(self, value: str) -> None:
        if len(value) > MAX_TEXT_LENGTH:
            self.keyboard_overflow.emit()
        elif valid_text(value):
            self.keyboard_input.emit("text", value)

    def inputMethodQuery(self, query):
        if query == Qt.InputMethodQuery.ImCursorRectangle:
            return QRectF(self._point.x(), self._point.y(), 1, self.fontMetrics().height())
        return super().inputMethodQuery(query)

    def _video_rect(self, frame: tuple[int, int] | None = None) -> QRectF:
        width, height = self.backend.frame_size if frame is None else frame
        if min(width, height, self.width(), self.height()) <= 0:
            return QRectF()
        scale = min(self.width() / width, self.height() / height)
        w, h = width * scale, height * scale
        return QRectF((self.width() - w) / 2, (self.height() - h) / 2, w, h)

    def _begin_edge_gesture(self) -> None:
        self._home_hold.stop()
        self.check_frame()
        down, self._home_down = self._home_down, None
        if down:
            self._dispatch(down, self._home_origin)

    def _dispatch(self, sample: _Pointer, pos: QPointF) -> None:
        if self.combine_taps and self._source == "mouse":
            self._clicks.route(sample, pos)
        else:
            self._clicks.flush()
            self.pointer.emit(*sample)

    def _send(self, phase: str, pos: QPointF) -> None:
        frame = self.backend.frame_size
        rect = self._video_rect(frame)
        geometry = (self.size(), frame)
        if (rect.isEmpty() or not rect.contains(pos)
                or self._geometry is not None and self._geometry != geometry):
            self.interrupt()
            return
        self._geometry, self._point = geometry, pos
        fw, fh = frame
        sample = (phase, (pos.x() - rect.left()) / rect.width(),
                  (pos.y() - rect.top()) / rect.height(), fw / fh, time.monotonic())
        # 仅从已知手势导航设备的底部横条起步时，才区分主屏快捷点击与真实边缘手势。
        short_edge = min(rect.width(), rect.height())
        if (self._has_home_indicator and self._source == "mouse"
                and phase in ("down", "double_down")
                and abs(pos.x() - rect.center().x()) <= short_edge * .17
                and rect.bottom() - pos.y() <= min(18., short_edge * .042)):
            self._clicks.flush()
            self._home_down, self._home_origin = sample, pos
            self._home_hold.start(_HOME_TAP_MS)
            return
        if self._home_down:
            motion = (pos - self._home_origin).manhattanLength()
            if motion < min(4, QApplication.startDragDistance()):
                if phase == "move":
                    return
                if phase == "up" and (sample[4] - self._home_down[4]) * 1000 < _HOME_TAP_MS:
                    self._home_hold.stop()
                    self._home_down = None
                    self._source, self._geometry = "", None
                    self.home_requested.emit()
                    return
            self._begin_edge_gesture()
            if not self._source:
                return
        self._dispatch(sample, pos)
        if phase == "up":
            self._source, self._geometry = "", None

    def interrupt(self) -> None:
        """丢弃未执行的后续手势，通知输入线程释放已经发出的触点。"""
        self._wheel_end.stop()
        self._home_hold.stop()
        self._home_down = None
        self._clicks.clear()
        self._source, self._geometry = "", None
        self.interrupted.emit()

    def finish_before_button(self) -> None:
        """设备按键排在已松开的触摸之后；仍在按住时需要先让设备抬指。"""
        if self._source:
            self.interrupt()
        else:
            self._clicks.flush()

    def check_frame(self) -> None:
        """即使鼠标静止，旋屏或失去图像也必须终结旧触点。"""
        if self._geometry is not None and self._geometry != (self.size(), self.backend.frame_size):
            self.interrupt()

    def event(self, event) -> bool:
        if hasattr(self, "_wheel_end") and event.type() in {
            QEvent.Type.WindowDeactivate, QEvent.Type.FocusOut, QEvent.Type.Hide,
            QEvent.Type.Resize, QEvent.Type.Leave,
        }:
            if event.type() in (QEvent.Type.WindowDeactivate, QEvent.Type.FocusOut,
                                QEvent.Type.Hide):
                self._composing = False
                self.keyboard_focus_lost.emit()
            self.interrupt()
        elif event.type() == QEvent.Type.UngrabMouse and getattr(self, "_source", ""):
            self.interrupt()
        return super().event(event)

    def _press(self, event: QMouseEvent, phase: str) -> None:
        if self._source:
            self.interrupt()
        self._source = "mouse"
        self._send(phase, event.position())
        event.accept()

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._press(event, "down")
        else:
            super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        # Qt 以双击事件代替第二次按下，随后仍有对应的松开事件。
        if event.button() == Qt.MouseButton.LeftButton:
            self._press(event, "double_down")
        else:
            super().mouseDoubleClickEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._source == "mouse":
            if event.buttons() & Qt.MouseButton.LeftButton:
                self._send("move", event.position())
            else:
                self.interrupt()
            event.accept()
        else:
            super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if self._source == "mouse" and event.button() == Qt.MouseButton.LeftButton:
            self._send("up", event.position())
            event.accept()
        else:
            super().mouseReleaseEvent(event)

    def _finish_wheel(self) -> None:
        if self._source == "wheel":
            self._send("up", self._point)
        self._wheel_end.stop()

    def wheelEvent(self, event: QWheelEvent) -> None:
        # 系统已将自然滚动偏好应用到 delta；手机松手后自行计算惯性。
        phase = event.phase()
        if self._source == "mouse" or event.modifiers() != Qt.KeyboardModifier.NoModifier:
            event.ignore()
            return
        event.accept()
        if phase in (Qt.ScrollPhase.ScrollEnd, Qt.ScrollPhase.ScrollMomentum):
            self._finish_wheel()
            return
        if phase == Qt.ScrollPhase.ScrollBegin:
            self._finish_wheel()
        delta = QPointF(event.pixelDelta())
        if delta.isNull():
            delta = QPointF(event.angleDelta()) * (16 * QApplication.wheelScrollLines() / 120)
        if delta.isNull():
            return
        rect = self._video_rect()
        if rect.isEmpty() or not rect.contains(event.position()):
            self.interrupt()
            return
        if self._source != "wheel":
            # 滚动从内容区域起步，避免外围的滚轮操作触发手机的系统边缘手势。
            anchor = event.position()
            anchor = QPointF(
                max(rect.left() + .15 * rect.width(),
                    min(anchor.x(), rect.right() - .15 * rect.width())),
                max(rect.top() + .15 * rect.height(),
                    min(anchor.y(), rect.bottom() - .15 * rect.height())),
            )
            self._source = "wheel"
            self._send("down", anchor)
        target = self._point + delta
        bounded = QPointF(max(rect.left(), min(target.x(), rect.right())),
                          max(rect.top(), min(target.y(), rect.bottom())))
        if bounded != self._point:
            self._send("move", bounded)
        if bounded != target:
            self._finish_wheel()
        elif self._source == "wheel":
            # 普通滚轮没有结束帧；触控板驱动也可能遗漏 ScrollEnd。
            self._wheel_end.start(100 if phase == Qt.ScrollPhase.NoScrollPhase else 220)


class _PointerQueue:
    """按窗口事件顺序发送触点和键盘，只有相邻移动或相邻文本可以合并。"""

    def __init__(self):
        self._events: deque[_Pointer | tuple[str, str]] = deque()
        self._accepting = False
        self._held: _Pointer | None = None

    def add(self, phase: str, x: float, y: float, aspect: float, stamp: float) -> None:
        if phase in ("down", "double_down"):
            # 在途手势后只容纳一组等待中的按下/抬起，慢通道不累积点击历史。
            self._accepting = not any(e[0] == "down" for e in self._events)
            phase = "down"
        if not self._accepting:
            return
        if phase == "move" and self._events and self._events[-1][0] == "move":
            self._events.pop()
        self._events.append((phase, x, y, aspect, stamp))
        if phase in ("up", "double"):
            self._accepting = False

    def add_keyboard(self, kind: str, value: str) -> bool:
        """限制在途键盘积压，完整保留每个编辑键与点击之间的边界。"""
        queued = sum(len(e[1]) if e[0] == "text" else 1 for e in self._events if len(e) == 2)
        size = len(value) if kind == "text" else 1
        if len(self._events) >= MAX_QUEUED_KEYS or queued + size > MAX_TEXT_LENGTH:
            return False
        previous = self._events[-1] if self._events else None
        if kind == "text" and previous is not None and len(previous) == 2 and previous[0] == kind:
            self._events.pop()
            value = previous[1] + value
        self._events.append((kind, value))
        return True

    def discard_keyboard(self) -> None:
        """失焦时撤销未提交的文字，保留已经开始手势所需的松开事件。"""
        self._events = deque(e for e in self._events if len(e) != 2)

    def take(self, *, batch_backspaces: bool = False) -> _Pointer | tuple[str, str] | None:
        if not self._events:
            return None
        event = self._events.popleft()
        if batch_backspaces and event == ("key", "backspace"):
            count = 1
            while self._events and self._events[0] == event:
                self._events.popleft()
                count += 1
            if count > 1:
                return "backspaces", "\b" * count
        if len(event) != 2:
            self._held = event if event[0] in ("down", "move") else None
        return event

    @property
    def contact_active(self) -> bool:
        """从发出按下到发出抬起或取消之间，预览几何必须保持稳定。"""
        return self._held is not None

    def interrupt(self) -> None:
        # 鼠标移出视频而键盘仍聚焦时，纯键盘队列仍属于原输入框。
        if self._held is not None or any(len(e) != 2 for e in self._events):
            self._events.clear()
        self._accepting = False
        if self._held is not None:
            _, x, y, aspect, _stamp = self._held
            self._events.append(("cancel", x, y, aspect, time.monotonic()))

    def reset(self) -> None:
        self._held = None
        self._events.clear()
        self.interrupt()
