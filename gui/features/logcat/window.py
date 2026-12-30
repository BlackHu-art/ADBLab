"""大日志保留原有 Qt 段落、滚动条和光标，只给邻近阅读区域填入正文。"""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtGui import QAccessible, QTextCursor
from PySide6.QtWidgets import QPlainTextEdit

if TYPE_CHECKING:
    from _adblab_native import LogStore


class LogWindow:
    """显示快照和采集队列分开提交，头部正在淘汰时剪贴板仍对应屏幕上的记录。"""

    # 以字符限制 Qt 连续文本的反复扩容。普通日志和依赖原生逐字排版的场景沿用完整文档。
    CHAR_LIMIT = 1_900_000
    PAGE = 128

    def __init__(self, store: LogStore, rendered: int):
        self.store = store
        self.size = rendered
        self.busy = False
        self.spans = [(i, min(rendered, i + self.PAGE)) for i in range(0, rendered, self.PAGE)]
        store.sync_display(0, 0, 0, rendered)

    @classmethod
    def needed(cls, output, frame) -> bool:
        if (output.lineWrapMode() != QPlainTextEdit.LineWrapMode.NoWrap
                or frame._pending_evicted_visible):
            return False
        pending = frame._pending_count
        current = output.document().characterCount()
        if not pending or (current < cls.CHAR_LIMIT and frame._rendered_count and pending < 256):
            return False
        if current + frame.entries.char_count(frame._rendered_count, pending) < cls.CHAR_LIMIT:
            return False
        return not QAccessible.isActive()

    def sync(self, drop: int, keep: int, start: int, count: int) -> None:
        """与本次文档修改同时推进可复制范围，保留仍在显示的旧行。"""
        self.store.sync_display(drop, keep, start, count)
        if drop or keep != self.size:
            self.spans = [
                (max(0, left - drop), min(keep, right - drop))
                for left, right in self.spans if right > drop and left < drop + keep
            ]
        self.size = keep + count

    def append(self, output, start: int, count: int) -> str:
        """用完整首尾屏和中间段落建立可滚动范围。小批实时追加不拆行。"""
        self.sync(0, start, start, count)
        end = start + count
        prefix = "\n" if start == 1 and output.document().isEmpty() else ""
        if count <= 2 * self.PAGE:
            if self.spans and self.spans[-1][1] == start and end - self.spans[-1][0] <= self.PAGE:
                self.spans[-1] = self.spans[-1][0], end
            else:
                self.spans.append((start, end))
            return prefix + self.store.display_text(start, count)
        head = self.PAGE if not start else 0
        tail = end - self.PAGE
        if head:
            self.spans.append((0, head))
        self.spans.append((tail, end))
        return (
            prefix + self.store.display_text(start, head)
            + "\n" * (tail - start - head + int(bool(head)))
            + self.store.display_text(tail, self.PAGE)
        )

    def text(self, start: int = 0, end: int | None = None) -> str:
        """与 QTextDocument.toPlainText 对软换行和不换行空格的转换保持一致。"""
        value = self.store.display_text(start, (self.size if end is None else end) - start)
        return value.replace("\u2028", "\n").replace("\xa0", " ")

    def selection(self, cursor: QTextCursor) -> str:
        first, last = QTextCursor(cursor), QTextCursor(cursor)
        first.setPosition(cursor.selectionStart())
        last.setPosition(cursor.selectionEnd())
        begin, end = first.blockNumber(), last.blockNumber()
        # Qt 的段内位置以 UTF-16 计。只有两端需要切片，中间段落由 Rust 一次拼接。
        left = first.positionInBlock() * 2
        right = last.positionInBlock() * 2
        if begin == end:
            data = self.text(begin, end + 1).encode("utf-16-le", "surrogatepass")
            return data[left:right].decode("utf-16-le", "surrogatepass")
        before = self.text(begin, begin + 1).encode("utf-16-le", "surrogatepass")[left:]
        after = self.text(end, end + 1).encode("utf-16-le", "surrogatepass")[:right]
        middle = self.text(begin + 1, end) + "\n" if end > begin + 1 else ""
        return (before.decode("utf-16-le", "surrogatepass") + "\n" + middle
                + after.decode("utf-16-le", "surrogatepass"))

    @staticmethod
    def _replace(document, left: int, right: int, text: str) -> None:
        cursor = QTextCursor(document.findBlockByNumber(left))
        end = document.findBlockByNumber(right - 1)
        cursor.setPosition(end.position() + end.length() - 1, QTextCursor.MoveMode.KeepAnchor)
        cursor.insertText(text)
        cursor.block().setUserState(-1)
        document.findBlockByNumber(left).setUserState(-1)

    def ensure(self, output, frame, row: int | None = None) -> None:
        if self.busy or not self.size or output.blockCount() != self.size:
            return
        top = output.firstVisibleBlock().blockNumber() if row is None else row
        if not 0 <= top < self.size:
            return
        line_height = max(1, output.fontMetrics().lineSpacing())
        height = max(16, output.viewport().height() // line_height + 4)
        bottom = min(self.size, top + height)
        if (row is not None or len(self.spans) <= 10) and any(
            a <= top and b >= bottom for a, b in self.spans
        ):
            return
        left = max(0, top - self.PAGE)
        right = min(self.size, bottom + self.PAGE)
        document = output.document()
        selection = output.textCursor()
        anchor = QTextCursor(selection)
        anchor.setPosition(selection.anchor())
        pinned = (0, self.size - 1, selection.blockNumber(), anchor.blockNumber())
        self.spans.sort()
        keep, changes = [], []
        pos = left
        for a, b in self.spans:
            if b <= left or a >= right:
                if row is not None or any(a <= n < b for n in pinned):
                    keep.append((a, b))
                else:
                    changes.append((a, b, "\n" * (b - a - 1)))
                continue
            if a > pos:
                changes.append((pos, a, self.store.display_text(pos, a - pos)))
                keep.append((pos, a))
            keep.append((a, b))
            pos = max(pos, b)
        if pos < right:
            changes.append((pos, right, self.store.display_text(pos, right - pos)))
            keep.append((pos, right))
        if not changes:
            return
        was_updating = frame._updating_output
        frame._updating_output = self.busy = True
        cursor = QTextCursor(document)
        x, y = output.horizontalScrollBar().value(), output.verticalScrollBar().value()
        try:
            cursor.beginEditBlock()
            try:
                for a, b, text in changes:
                    self._replace(document, a, b, text)
                self.spans = sorted(keep)
            finally:
                cursor.endEditBlock()
            output.verticalScrollBar().setValue(y)
            output.horizontalScrollBar().setValue(x)
        finally:
            frame._updating_output = was_updating
            self.busy = False
