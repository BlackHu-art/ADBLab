"""实时日志的页内查找。按行记录命中数，只有视口内的命中需要 Qt 选区。"""

from __future__ import annotations

import weakref
from collections import deque
from collections.abc import Iterable
from itertools import chain
from typing import TYPE_CHECKING

from PySide6.QtCore import QEvent, QObject, QPoint, Qt, QTimer, Slot
from PySide6.QtGui import QColor, QKeySequence, QShortcut, QTextCharFormat, QTextCursor
from PySide6.QtWidgets import QTextEdit
from qfluentwidgets import Action, CaptionLabel, FluentIcon

from gui.i18n import tr
from gui.styles import BaseStyles, FontRole

if TYPE_CHECKING:
    from .page import LiveLogcatPage


class _MatchSelection(QTextEdit.ExtraSelection):
    """补齐 PySide6 类型声明缺少的两个原生选区字段。"""

    cursor: QTextCursor
    format: QTextCharFormat


def _spans(text: str, keyword: str):
    """返回非重叠命中的 UTF-16 范围，兼容表情和大小写折叠后长度变化的字符。"""
    folded = text.casefold()
    start = folded.find(keyword)
    if start < 0:
        return
    # 常规日志的索引可以直接复用。仅在折叠或非 BMP 字符改变位置时换算。
    offsets = None
    if len(folded) != len(text) or (
        not text.isascii() and len(text.encode("utf-16-le", "surrogatepass")) != 2 * len(text)
    ):
        offsets = []
        pos = 0
        for char in text:
            offsets.extend([pos] * len(char.casefold()))
            pos += 1 + (ord(char) > 0xffff)
        offsets.append(pos)
    while start >= 0:
        end = start + len(keyword)
        if offsets is None:
            yield start, end
        else:
            stop = end
            while stop < len(folded) and offsets[stop] == offsets[stop - 1]:
                stop += 1
            yield offsets[start], offsets[stop]
            # 一个原字符可能折叠为多个字符，例如 ß → ss，不重复定位同一字符。
            end = stop
        start = folded.find(keyword, end)


class LogcatSearch(QObject):
    """查找范围与当前等级、进程一致，包括已接收但尚未绘制的批次。"""

    def __init__(self, page: LiveLogcatPage):
        super().__init__(page)
        self._page = weakref.proxy(page)
        self.query = ""
        self.total = self.current = 0
        self._counts: deque[int] = deque()
        self._row = self._occurrence = 0
        self._locate = False
        self._resume_horizontal: int | None = None
        self._painted = None
        field = page.keyword_input
        self.counter = CaptionLabel(field)
        self.counter.hide()
        field.hBoxLayout.insertWidget(0, self.counter)
        self.previous = Action(FluentIcon.UP, tr("上一个"), field)
        self.next = Action(FluentIcon.DOWN, tr("下一个"), field)
        for action, callback in ((self.previous, self.find_previous), (self.next, self.find_next)):
            action.setEnabled(False)
            action.triggered.connect(callback)
            field.addAction(action)
            field.rightButtons[-1].setAccessibleName(action.text())
        self._margin = field.textMargins().right() + 10
        field.installEventFilter(self)
        field.textChanged.connect(self._set_query)
        for key, slot in ((QKeySequence.StandardKey.Find, self.focus),
                          ("F3", self.find_next), ("Shift+F3", self.find_previous)):
            shortcut = QShortcut(QKeySequence(key), page)
            shortcut.setContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            shortcut.activated.connect(slot)
        self._paint_timer = QTimer(self)
        self._paint_timer.setSingleShot(True)
        self._paint_timer.timeout.connect(self._highlight)
        page.output.updateRequest.connect(self._schedule_highlight)
        page.output.horizontalScrollBar().valueChanged.connect(self._schedule_highlight)

    def eventFilter(self, obj, event):
        if event.type() == QEvent.Type.KeyPress:
            if event.key() == Qt.Key.Key_Escape and obj.text():
                obj.clear()
                return True
            if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                    self.find_previous()
                else:
                    self.find_next()
                return True
        return super().eventFilter(obj, event)

    @Slot()
    def focus(self):
        """将页内查找快捷键限定在当前日志会话。"""
        field = self._page.keyword_input
        field.setFocus(Qt.FocusReason.ShortcutFocusReason)
        field.selectAll()

    @Slot(str)
    def _set_query(self, text):
        query = text.strip().casefold()
        if self.query == query or self._page._closing:
            return
        self.query = query
        self.reindex()
        self._page._stream_controller._update_content_actions()
        if not query and self._resume_horizontal is not None:
            self._page.follow_action.setChecked(True)
            self._page._stream_controller._toggle_follow()

    def reindex(self, *, filtered: Iterable[tuple[str, str, int]] | None = None) -> None:
        """改查找词时定位第一处。改等级或进程时保留命中身份，让正文恢复用户的阅读位置。"""
        page = self._page
        rendered, pending = page._rendered_visible_entries, page._pending_visible_entries
        previous = None
        occurrence = self._occurrence
        if filtered is None:
            filtered = chain(rendered, pending)
            self._locate = bool(self.query)
        elif self.current:
            if self._row < len(rendered):
                previous = rendered[self._row]
            else:
                previous = pending[self._row - len(rendered)]
        self._counts.clear()
        self.total = self.current = 0
        self._painted = None
        if not self.query:
            page.output.setExtraSelections([])
            return
        for row, entry in enumerate(filtered):
            self.append(entry[0])
            if entry is previous:
                self.current = self.total - self._counts[-1] + occurrence + 1
                self._row, self._occurrence = row, occurrence

    def append(self, text: str):
        """同步登记可见记录，不为每次命中保留光标或复制日志。"""
        if not self.query:
            return
        folded = text.casefold()
        if len(folded) == len(text):
            count = folded.count(self.query)
        else:
            count = sum(1 for _ in _spans(text, self.query))
        if count and not self.total:
            self.current = 1
            self._row = len(self._counts)
            self._occurrence = 0
        self._counts.append(count)
        self.total += count

    def discard_tail(self, rows: int) -> None:
        """切换应用只撤回队尾待绘制记录，保留此前的命中及用户阅读位置。"""
        if not self.query:
            return
        for _ in range(rows):
            self.total -= self._counts.pop()
        if self.current > self.total:
            if self.total:
                self._select(self.total)
            else:
                self.current = 0

    def evict(self):
        """与逻辑可见队列同步淘汰，优先维持原命中，不随日志滚动切换目标。"""
        if not self.query:
            return
        removed = self._counts.popleft()
        self.total -= removed
        if self.current:
            if self._row:
                self.current -= removed
                self._row -= 1
            else:
                self.current = 0
                if self.total:
                    self._select(1)

    def _select(self, index: int):
        self.current = index
        for row, count in enumerate(self._counts):
            if index <= count:
                self._row, self._occurrence = row, index - 1
                return
            index -= count

    @Slot()
    def find_previous(self):
        if self.total:
            self._select(self.current - 1 or self.total)
            self._locate = True
            self.refresh()

    @Slot()
    def find_next(self):
        if self.total:
            self._select(self.current % self.total + 1)
            self._locate = True
            self.refresh()

    def manual_scroll(self, *, follow: bool = False) -> None:
        """用户接管阅读位置，仅恢复跟随时还原被查找临时改变的横向位置。"""
        horizontal = self._resume_horizontal
        self._locate = False
        self._resume_horizontal = None
        if follow and horizontal is not None:
            self._page.output.horizontalScrollBar().setValue(horizontal)

    def refresh(self):
        """按绘制批次同步计数，目标尚未绘制时等待后续批次。"""
        page = self._page
        text = f"{self.current}/{self.total}" if self.query else ""
        if text != self.counter.text():
            self.counter.setText(text)
            self.counter.setVisible(bool(text))
            self.previous.setEnabled(bool(self.total))
            self.next.setEnabled(bool(self.total))
            self._update_margins()
        if not self.query or page._closing:
            return
        if self._locate and self.current and self._row < len(page._rendered_visible_entries):
            self._locate = False
            self._jump()
        self._highlight()

    def _update_margins(self):
        field = self._page.keyword_input
        margins = field.textMargins()
        width = self.counter.sizeHint().width() + 4 if self.counter.text() else 0
        margins.setRight(self._margin + width)
        field.setTextMargins(margins)

    def apply_theme(self):
        """保留日志等级前景色，仅用独立选区区分普通命中与当前命中。"""
        self.counter.setFont(BaseStyles.font_for_role(FontRole.UI_SMALL))
        self._update_margins()
        self._normal = QTextCharFormat()
        self._normal.setBackground(QColor(BaseStyles.color("SELECTION_BG")))
        self._normal.setForeground(QColor(BaseStyles.color("SELECTION_TEXT")))
        self._active = QTextCharFormat()
        self._active.setBackground(QColor("#FFCB5B"))
        self._active.setForeground(QColor("#282013"))
        self._painted = None
        self._schedule_highlight()

    def _jump(self):
        page = self._page
        output = page.output
        block = output.document().findBlockByNumber(self._row + page._pending_evicted_visible)
        if not block.isValid():
            return
        # 换行在视图中可能显示为等长的软换行，查找与导出都按原文匹配。
        text = page._rendered_visible_entries[self._row][0]
        for n, (start, _) in enumerate(_spans(text, self.query)):
            if n == self._occurrence:
                break
        else:
            return
        page._stream_controller._rebuild_reading = None
        if page.follow_action.isChecked():
            self._resume_horizontal = output.horizontalScrollBar().value()
            page.follow_action.setChecked(False)
        page._updating_output = True
        try:
            cursor = QTextCursor(block)
            cursor.setPosition(block.position() + start)
            output.setTextCursor(cursor)
            output.centerCursor()
        finally:
            page._updating_output = False
        page._stream_controller._refresh_reading_status()

    @Slot()
    def _schedule_highlight(self):
        if self.query and not self._paint_timer.isActive():
            self._paint_timer.start(0)

    @Slot()
    def _highlight(self):
        page = self._page
        if not self.query or page._closing:
            return
        output = page.output
        block = output.firstVisibleBlock()
        if block.blockNumber() < page._pending_evicted_visible:
            block = output.document().findBlockByNumber(page._pending_evicted_visible)
        rect = output.viewport().rect()
        rendered = page._rendered_visible_entries
        bottom = min(
            output.cursorForPosition(rect.bottomRight()).blockNumber(),
            page._pending_evicted_visible + len(rendered) - 1,
        )
        active = self._row + page._pending_evicted_visible if self.current else -1
        key = (
            block.blockNumber(), bottom, output.document().revision(), active, self._occurrence,
            output.horizontalScrollBar().value(), output.verticalScrollBar().value(), rect,
        )
        if self._painted == key:
            return
        self._painted = key
        selections = []
        while block.isValid() and block.blockNumber() <= bottom:
            # 超长日志可能在一行内命中数万次，只给当前可见的列创建选区。
            left, right = 0, block.length()
            if right > 256:
                bounds = output.blockBoundingGeometry(block).translated(output.contentOffset())
                top = QPoint(rect.left(), max(rect.top(), int(bounds.top()) + 1))
                end_point = QPoint(rect.right(), min(rect.bottom(), int(bounds.bottom()) - 1))
                left = output.cursorForPosition(top).positionInBlock()
                right = output.cursorForPosition(end_point).positionInBlock()
            text = rendered[block.blockNumber() - page._pending_evicted_visible][0]
            for n, (start, end) in enumerate(_spans(text, self.query)):
                if start > right:
                    break
                if end <= left:
                    continue
                mark = _MatchSelection()
                mark.cursor = QTextCursor(block)
                mark.cursor.setPosition(block.position() + start)
                mark.cursor.setPosition(block.position() + end, QTextCursor.MoveMode.KeepAnchor)
                current = block.blockNumber() == active and n == self._occurrence
                mark.format = self._active if current else self._normal
                selections.append(mark)
            block = block.next()
        output.setExtraSelections(selections)
