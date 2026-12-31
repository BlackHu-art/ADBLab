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
    _LONG_TAIL = 48
    _MAX_SPANS = 10

    def __init__(self, store: LogStore, rendered: int, page_size: int = PAGE):
        self.store = store
        self.size = rendered
        self.busy = False
        self._page_size = page_size
        self.spans = [(i, min(rendered, i + page_size)) for i in range(0, rendered, page_size)]
        store.sync_display(0, 0, 0, rendered)

    @classmethod
    def begin_if_needed(
        cls, output, frame, removed_chars: int, budget: int, *, slow_live: bool = False,
    ) -> LogWindow | None:
        """旧前缀与逻辑视图对齐后，用本片保留的正文和待绘记录判断是否分窗。"""
        if (output.lineWrapMode() != QPlainTextEdit.LineWrapMode.NoWrap
                or frame._pending_evicted_visible or not frame._pending_count):
            return None
        pending = frame._pending_count
        current = output.document().characterCount() - removed_chars if frame._rendered_count else 0
        chars = frame.entries.char_count(frame._rendered_count, pending)
        # 长行连续跨屏时，Qt 可能同步排版中间页。Android 只在上一片已慢且仍跟随时
        # 复用 iOS 的较小末屏，保留文字预算和原始记录，不改变主动阅读的分窗时机。
        following = frame.follow_action.isChecked()
        long_tail = chars >= 512 * pending and (
            frame.ios_udid is not None or (
                slow_live and following
                and not frame.search.query
                and not output.textCursor().hasSelection()
            )
        )
        page_size = cls._LONG_TAIL if long_tail else cls.PAGE
        burst = (
            long_tail and current > 0 and pending > 2 * page_size and chars >= budget and following
        )
        if (not burst and chars + current < cls.CHAR_LIMIT) or QAccessible.isActive():
            return None
        return cls(frame.entries, frame._rendered_count, page_size)

    def sync(self, drop: int, keep: int, start: int, count: int) -> None:
        """与本次文档修改同时推进可复制范围，保留仍在显示的旧行。"""
        self.store.sync_display(drop, keep, start, count)
        if drop or keep != self.size:
            self.spans = [
                (max(0, left - drop), min(keep, right - drop))
                for left, right in self.spans if right > drop and left < drop + keep
            ]
        self.size = keep + count

    @staticmethod
    def display(
        store: LogStore, start: int, limit: int, budget: int, allow_first: bool,
    ) -> tuple[int, str]:
        """按原生行界取一片。非基本平面字符在 Qt 中占两个 UTF-16 单元，必要时收紧预算。"""
        count, text = store.display(start, limit, budget, allow_first)
        if count > int(allow_first) and len(text) * 2 >= budget and not text.isascii():
            extra = len(text.encode("utf-16-le", "surrogatepass")) // 2 - len(text)
            if extra and len(text) + extra + 1 > budget:
                return store.display(start, count, max(budget // 2, budget - extra), allow_first)
        return count, text

    def append(self, limit: int, budget: int, allow_first: bool) -> tuple[int, str]:
        """首片按实文预算交付。续片只有在占位段落和完整尾屏都放得下时才跳过中间正文。"""
        start = self.size
        page_size = self._page_size
        if start and limit > 2 * page_size:
            skipped = limit - page_size
            tail = start + skipped
            if skipped + self.store.char_count(tail, page_size) <= budget:
                count, text = self.display(self.store, tail, page_size, budget - skipped, False)
                if count == page_size:
                    self.sync(0, start, start, limit)
                    self.spans.append((tail, start + limit))
                    # 仅一条空记录时，Qt 不会自动插入首个段落分隔符。
                    blank = start == 1 and self.store.char_count(0, 1) == 1
                    return limit, "\n" * (skipped + int(blank)) + text
        count, text = self.display(
            self.store, start, min(limit, 2 * page_size), budget, allow_first,
        )
        if not count:
            return 0, ""
        self.sync(0, start, start, count)
        end = start + count
        if self.spans and self.spans[-1][1] == start and end - self.spans[-1][0] <= page_size:
            self.spans[-1] = self.spans[-1][0], end
        else:
            self.spans.append((start, end))
        return count, text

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

    def trim_before_append(self, cursor: QTextCursor) -> None:
        """跟随时把屏外旧段的回收并入本次编辑，避免追加后立刻让新尾屏排版失效。"""
        if (self._page_size != self._LONG_TAIL or len(self.spans) <= self._MAX_SPANS
                or cursor.hasSelection()):
            return
        document = cursor.document()
        keep_from = document.blockCount() - 2 * self._page_size
        pinned = cursor.blockNumber()
        keep = []
        for a, b in self.spans:
            if a and b <= keep_from and not a <= pinned < b:
                self._replace(document, a, b, "\n" * (b - a - 1))
            else:
                keep.append((a, b))
        self.spans = keep

    def ensure(self, output, frame, row: int | None = None) -> None:
        if self.busy or not self.size or output.blockCount() != self.size:
            return
        top = output.firstVisibleBlock().blockNumber() if row is None else row
        if not 0 <= top < self.size:
            return
        line_height = max(1, output.fontMetrics().lineSpacing())
        height = max(16, output.viewport().height() // line_height + 4)
        bottom = min(self.size, top + height)
        if (row is not None or len(self.spans) <= self._MAX_SPANS) and any(
            a <= top and b >= bottom for a, b in self.spans
        ):
            return
        left = max(0, top - self._page_size)
        right = min(self.size, bottom + self._page_size)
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
