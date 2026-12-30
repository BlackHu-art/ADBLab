"""实时日志的页内查找。按行累计命中数，只有视口内的命中需要 Qt 选区。"""

from __future__ import annotations

import weakref
from bisect import bisect_left
from collections import deque
from collections.abc import Sequence
from itertools import accumulate, chain, compress, islice, repeat
from operator import itemgetter, ne
from time import perf_counter
from typing import TYPE_CHECKING, cast

from PySide6.QtCore import QEvent, QObject, QPoint, Qt, QTimer, Slot
from PySide6.QtGui import QColor, QKeySequence, QShortcut, QTextCharFormat, QTextCursor
from PySide6.QtWidgets import QPlainTextEdit, QTextEdit
from qfluentwidgets import Action, CaptionLabel, FluentIcon

from core.native_backend import NativeBackend, native_backend
from gui.i18n import tr
from gui.styles import BaseStyles, FontRole

if TYPE_CHECKING:
    from .page import LiveLogcatPage

_Entry = tuple[str, str, int]


class _MatchSelection(QTextEdit.ExtraSelection):
    """补齐 PySide6 类型声明缺少的两个原生选区字段。"""

    cursor: QTextCursor
    format: QTextCharFormat


def _spans(text: str, keyword: str):
    """按需换算非重叠命中的 UTF-16 区间，调用者越过视口后可停止遍历。"""
    if not keyword:
        return
    folded = text.casefold()
    start = folded.find(keyword)
    if start < 0:
        return
    extra = len(folded) - len(text)
    if not extra and (
        text.isascii() or len(text.encode("utf-16-le", "surrogatepass")) == 2 * len(text)
    ):
        # 没有折叠扩展和非 BMP 字符时可直接使用原位置。
        while start >= 0:
            end = start + len(keyword)
            yield start, end
            start = folded.find(keyword, end)
        return

    pos = offset = 0
    if extra:
        # 扩展字符可能只匹配其中一部分。跨过整个原字符再找下一处，避免 ß 被 s 命中两次。
        index = begin = 0
        for pos, char in enumerate(text, 1):
            after = index + len(char.casefold())
            if index <= start < after:
                begin = offset
            offset += 1 + (ord(char) > 0xffff)
            index = after
            if index >= start + len(keyword):
                yield begin, offset
                start = folded.find(keyword, index)
                if start < 0:
                    return
            if index - pos == extra and index <= start:
                break

    # 剩余原文与折叠串逐字符对应，只换算相邻命中之间的区段，不创建整行坐标表。
    while start >= 0:
        left = start - extra
        begin = offset + len(text[pos:left].encode("utf-16-le", "surrogatepass")) // 2
        pos = left + len(keyword)
        offset = begin + len(text[left:pos].encode("utf-16-le", "surrogatepass")) // 2
        yield begin, offset
        start = folded.find(keyword, pos + extra)


def _highlight_runs(text: str, keyword: str, active: int, left: int, right: int):
    """只合并同一行紧邻的普通底色。命中序号取自裁剪前的原文，当前项始终单独绘制。"""
    start = end = -1
    for index, (begin, stop) in enumerate(_spans(text, keyword)):
        if begin > right:
            break
        if stop <= left:
            continue
        if start >= 0 and (end != begin or index == active):
            yield start, end, False
            start = -1
        if index == active:
            yield begin, stop, True
        else:
            if start < 0:
                start = begin
            end = stop
    if start >= 0:
        yield start, end, False


def _count_expanded_matches(text: str, folded: str, keyword: str) -> int:
    """与高亮一样跳至原字符末尾，但计数无须为整行创建 UTF-16 坐标表。"""
    expansion = len(folded) - len(text)
    count = position = 0
    start = folded.find(keyword)
    for char in text:
        width = len(char.casefold())
        position += width
        expansion -= width - 1
        end = start + len(keyword)
        if not expansion:
            # 最后一次扩展之后折叠串与原文一一对应，可直接统计本次命中后的剩余部分。
            return count + 1 + folded.count(keyword, max(position, end))
        if position >= end:
            count += 1
            start = folded.find(keyword, position)
            if start < 0:
                break
    return count


def _match_count(text: str, folded: str, keyword: str) -> int:
    count = folded.count(keyword)
    if count > 1 and len(folded) != len(text):
        return _count_expanded_matches(text, folded, keyword)
    return count


class LogcatSearch(QObject):
    """查找范围与当前等级、进程一致，包括已接收但尚未绘制的批次。"""

    # 常规短日志即时查找。长行和折叠扩展按耗时让出界面，更大缓存合并快速输入。
    _IMMEDIATE_ROWS = 12000
    _IMMEDIATE_SECONDS = 0.008
    _SLICE_SECONDS = 0.003
    _MIN_BLOCK_ROWS = 64
    _BLOCK_ROWS = 512
    _BLOCK_CHARS = 128 * 1024
    _REFINE_HITS = 64
    _REFINE_CHARS = 16 * 1024

    def __init__(self, page: LiveLogcatPage):
        super().__init__(page)
        self._page = weakref.proxy(page)
        self.query = ""
        self.current = 0
        # 相邻累计值之差即该行命中数。只移动起点即可淘汰旧行，无须重算后续位置。
        self._prefix = [0]
        self._first = 0
        self._remaining: deque[_Entry] | None = None
        self._keep: tuple[_Entry, int] | None = None
        self._split_counts = False
        self._native_retry_at = 0.0
        self._steps = 0
        self._index_timer = QTimer(self)
        self._index_timer.setSingleShot(True)
        self._index_timer.timeout.connect(self._index_batch)
        self._row = self._occurrence = 0
        self._locate = False
        self._resume_horizontal: int | None = None
        self._painted = None
        self._cached_rows: list[int] = []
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
        # 短文档恢复跟随时滚动条不动，仍需更新当前视口的字形缓存。
        page.follow_action.toggled.connect(self._schedule_highlight)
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
        narrowed = self._narrowed_prefix(query)
        self.query = query
        if narrowed is None:
            self.reindex()
        else:
            self._locate = True
            self._reset_index(narrowed)
            if self.total:
                self._select(1)
        self._page._stream_controller._update_content_actions()
        if not query and self._resume_horizontal is not None:
            self._page.follow_action.setChecked(True)
            self._page._stream_controller._toggle_follow()

    def _narrowed_prefix(self, query: str) -> list[int] | None:
        """新词包含旧词时仅复核少量候选行。换筛选、未完成的索引和长行仍走分片。"""
        if (not self.query or self.query not in query or self.indexing
                or self.total > self._REFINE_HITS):
            return None
        rendered = self._page._rendered_visible_entries
        pending = self._page._pending_visible_entries
        size = len(rendered) + len(pending)
        if size < self._BLOCK_ROWS or len(self._prefix) - self._first != size + 1:
            return None
        # 旧命中可能重叠或来自同一字符的大小写展开，只用它定位行，不沿用起点。
        budget = self._REFINE_CHARS
        end = self._first
        prefix = [0]
        while self._prefix[end] < self._prefix[-1]:
            end = bisect_left(self._prefix, self._prefix[end] + 1, end + 1)
            row = end - self._first - 1
            entry = rendered[row] if row < len(rendered) else pending[row - len(rendered)]
            text = entry[0]
            budget -= len(text)
            if budget < 0:
                return None
            prefix.extend(repeat(prefix[-1], row + 1 - len(prefix)))
            prefix.append(prefix[-1] + _match_count(text, text.casefold(), query))
        prefix.extend(repeat(prefix[-1], size + 1 - len(prefix)))
        return prefix

    @property
    def indexing(self) -> bool:
        return self._remaining is not None

    @property
    def total(self) -> int:
        return self._prefix[-1] - self._prefix[self._first]

    def stop(self) -> None:
        """切词和关闭时撤销同一计时器，旧批次不持有页面、记录或待执行的回调。"""
        self._release_layout_cache()
        self._index_timer.stop()
        self._paint_timer.stop()
        self._remaining = None
        self._keep = None
        self._native_retry_at = 0.0
        self._steps = 0

    def _reset_index(self, prefix: list[int]) -> None:
        """新关键词和筛选重建都应撤销上一轮导航及高亮。"""
        self.stop()
        self._split_counts = False
        self._prefix = prefix
        self._first = self.current = 0
        self._painted = None
        self._page.output.setExtraSelections([])

    def _filtered_prefix(
        self, filtered: Sequence[_Entry], deadline: float,
    ) -> tuple[list[int], int] | None:
        """中等缓存收窄范围时，仅复用按原顺序保留的同一批记录。"""
        if not self.query or self.indexing:
            return None
        rendered = self._page._rendered_visible_entries
        pending = self._page._pending_visible_entries
        size = len(rendered) + len(pending)
        target = len(filtered)
        if (not self._BLOCK_ROWS <= target <= size <= self._IMMEDIATE_ROWS
                or len(self._prefix) - self._first != size + 1):
            return None
        prefix = [0]
        current = 1
        skips = size - target
        for row, entry in enumerate(chain(rendered, pending)):
            if row % self._BLOCK_ROWS == 0 and perf_counter() >= deadline:
                return None
            if entry is not filtered[len(prefix) - 1]:
                # 余下旧行不够容纳新范围。等长的不同进程在首个差异处直接回退。
                if not skips:
                    return None
                skips -= 1
                continue
            if self.current and row == self._row:
                current = prefix[-1] + self._occurrence + 1
            pos = self._first + row
            prefix.append(prefix[-1] + (self._prefix[pos + 1] - self._prefix[pos]))
            if len(prefix) == target + 1:
                return prefix, current
        return None

    def reindex(self, *, filtered: Sequence[_Entry] | None = None) -> None:
        """改查找词时定位第一处。改等级或进程时保留命中身份，让正文恢复用户的阅读位置。"""
        page = self._page
        rendered, pending = page._rendered_visible_entries, page._pending_visible_entries
        deadline = perf_counter() + self._IMMEDIATE_SECONDS
        if filtered is not None:
            reuse = self._filtered_prefix(filtered, deadline)
            if reuse is not None:
                prefix, current = reuse
                self._reset_index(prefix)
                if self.total:
                    self._select(current)
                return
        keep = self._keep
        steps = self._steps
        if filtered is None:
            self._locate = bool(self.query)
            keep, steps = None, 0
        elif keep is None and self.current:
            previous = (rendered[self._row] if self._row < len(rendered)
                        else pending[self._row - len(rendered)])
            keep = (previous, self._occurrence)
        self._reset_index([0])
        if not self.query:
            return
        self._keep, self._steps = keep, steps
        size = len(filtered) if filtered is not None else len(rendered) + len(pending)
        entries = filtered if filtered is not None else chain(rendered, pending)
        if size > self._IMMEDIATE_ROWS:
            # 只保留记录引用。绘制时两队列之间的移动不会影响查找顺序。
            self._remaining = deque(entries)
            self._index_timer.start(35)
            return
        if size >= self._BLOCK_ROWS:
            # 中等缓存沿用大缓存的分块计数，首片立即执行。身份在提交前缀时核对。
            self._remaining = deque(entries)
            self._count_remaining(self._remaining, deadline)
            return
        iterator = iter(entries)
        for entry in iterator:
            costly = self._count_entry(entry)
            if costly and len(self._prefix) <= size and perf_counter() >= deadline:
                # 不再额外等待输入合并窗口，保留前缀并冻结余下记录，防止下一批追加改变顺序。
                self._remaining = deque(iterator)
                self._index_timer.start(0)
                return
        self._finish_index()

    @Slot()
    def _index_batch(self) -> None:
        remaining = self._remaining
        if remaining is None or self._page._closing:
            return
        self._count_remaining(remaining, perf_counter() + self._SLICE_SECONDS)
        if self._remaining is None:
            self._page._stream_controller._update_content_actions()

    def _count_remaining(self, remaining: deque[_Entry], deadline: float) -> None:
        """本轮完成则结算跳转。到期时保留剩余队列，允许追加、裁剪或替换关键词。"""
        backend = native_backend() if len(remaining) >= self._MIN_BLOCK_ROWS else None
        while remaining:
            # 超长单行不再拼接或跨语言复制。
            if len(remaining) < self._MIN_BLOCK_ROWS or len(remaining[0][0]) > self._BLOCK_CHARS:
                self._count_entry(remaining.popleft())
            else:
                backend = self._count_block(remaining, deadline, backend)
            if perf_counter() >= deadline and remaining:
                self._index_timer.start(0)
                return
        self._remaining = None
        self._finish_index()

    def _count_block(
        self, remaining: deque[_Entry], deadline: float, backend: NativeBackend | None,
    ) -> NativeBackend | None:
        """仅复核无法无损折叠的行，返回本时间片后续批次可用的后端。"""
        limit = self._BLOCK_ROWS
        # 重建时连续两行都很长才缩减预取，孤立长行仍按实际总量判断。单次追加尽量只组一批。
        if remaining is self._remaining and len(remaining) >= 2:
            width = min(len(remaining[0][0]), len(remaining[1][0]))
            if width > self._BLOCK_CHARS // limit:
                limit = max(self._MIN_BLOCK_ROWS, self._BLOCK_CHARS // width)
        lines = list(map(itemgetter(0), islice(remaining, limit)))
        while (chars := sum(map(len, lines))) > self._BLOCK_CHARS:
            del lines[len(lines) // 2:]
        previous = self._prefix[-1]
        if (backend is not None and remaining is self._remaining and not self._split_counts
                and len(lines) >= self._MIN_BLOCK_ROWS and chars <= len(lines) * 256):
            if self._extend_prefix(backend, lines, previous, chars):
                self._commit_block(remaining, previous, len(lines))
                return backend
            self._split_counts = True
        counts = None
        if backend is not None:
            try:
                counts = backend.log_counts(lines, self.query)
            except UnicodeEncodeError:
                # 查找词本身含有孤立代理项时，整批仍须匹配原始 Python 字符串。
                backend = None
        if counts is None or len(counts) != len(lines):
            # 行数不一致不能推断位置，整批按原文复核，防止错位或反复处理空结果。
            backend = None
            counts = list[int | None](repeat(None, len(lines)))
        elif counts[0] is None and counts.count(None) == len(lines):
            # 整批都需要复核时，当前时间片避免重复编码。下一片重新判断，不影响后续普通日志。
            backend = None
        if None in counts:
            for index, count in enumerate(counts):
                if count is not None:
                    continue
                text = lines[index]
                folded = text.casefold()
                counts[index] = _match_count(text, folded, self.query)
                if (len(text) > 256 or len(text) != len(folded)) and perf_counter() >= deadline:
                    # 只提交本片已确认的前缀。未处理的行仍在队列中，允许切词、关闭或淘汰。
                    del counts[index + 1:]
                    break
        totals = accumulate(cast(list[int], counts), initial=previous)
        self._prefix.extend(islice(totals, 1, None))
        self._commit_block(remaining, previous, len(counts))
        return backend

    def _extend_prefix(
        self, backend: NativeBackend, lines: list[str], previous: int, chars: int,
    ) -> bool:
        """重建短行时尝试直接取累计数。失败后本轮按原行复核，避免每批重复编码。"""
        batch = getattr(backend, "log_prefix", None)
        if batch is None:
            return False
        # 少数宽字符会放大整批中间串。裁短后已重查行数下限，拼接不会直接借用单条原串。
        text = "\0".join(lines)
        if not text.isascii() and sum(map(str.isascii, lines)) * 2 > len(lines):
            return False
        try:
            totals = batch(text, self.query, len(lines), previous)
        except UnicodeEncodeError:
            return False
        if (totals is None or len(totals) != len(lines)
                or not previous <= totals[0] <= totals[-1] <= previous + chars):
            return False
        self._prefix.extend(totals)
        return True

    def _commit_block(self, remaining: deque[_Entry], previous: int, size: int) -> None:
        """按已提交前缀归还原记录，两种计数入口共用选择恢复规则。"""
        if previous == self._prefix[self._first] and self.total:
            self._select(1)
        if self._keep is None:
            for _ in range(size):
                remaining.popleft()
        else:
            # 只消费已确认的行。原目标可能在首批内，须在默认首项选定后再恢复。
            target, occurrence = self._keep
            end = len(self._prefix) - 1
            for start in range(end - size, end):
                if remaining.popleft() is target and self._keep is not None:
                    self._restore_occurrence(start, occurrence)

    def _finish_index(self) -> None:
        self._keep = None
        if self._steps and self.total:
            self._select((self.current - 1 + self._steps) % self.total + 1)
        self._steps = 0

    def append(self, entry: _Entry) -> None:
        """已统计的前缀和待统计的后缀始终拼成当前可见记录，新增记录只进队尾。"""
        if not self.query:
            return
        if self._remaining is not None:
            self._remaining.append(entry)
        else:
            self._count_entry(entry)

    def batch_backend(self, rows: int) -> NativeBackend | None:
        """重建索引或恢复命中身份时，仍按到达顺序逐行入队。"""
        if (rows < self._MIN_BLOCK_ROWS or self.indexing or self._keep is not None
                or perf_counter() < self._native_retry_at):
            return None
        return native_backend()

    def append_batch(self, entries: deque[_Entry], backend: NativeBackend) -> None:
        """仅合并本次已到达的可见记录。长行和剩余小批在回执前按原方式计数。"""
        if len(entries) >= self._MIN_BLOCK_ROWS and len(entries[0][0]) <= self._BLOCK_CHARS:
            deadline = perf_counter() + self._SLICE_SECONDS
            if self._count_block(entries, deadline, backend) is None:
                self._native_retry_at = deadline
        for entry in entries:
            self._count_entry(entry)

    def _count_entry(self, entry: _Entry) -> bool:
        """追加单行命中数，返回本行是否需要核对同步查找的耗时预算。"""
        text = entry[0]
        folded = text.casefold()
        expanded = len(folded) != len(text)
        count = _match_count(text, folded, self.query)
        previous = self._prefix[-1]
        if count and previous == self._prefix[self._first]:
            self.current = 1
            self._row = len(self._prefix) - self._first - 1
            self._occurrence = 0
        self._prefix.append(previous + count if count else previous)
        if self._keep is not None and self._keep[0] is entry:
            self._restore_occurrence(len(self._prefix) - 2, self._keep[1])
        return expanded or len(text) > 256

    def _restore_occurrence(self, start: int, occurrence: int) -> None:
        """按同一记录之前的累计数换算命中编号，扣除已淘汰的前缀。"""
        self._row = start - self._first
        self._occurrence = occurrence
        self.current = self._prefix[start] - self._prefix[self._first] + occurrence + 1
        self._keep = None

    def matching_lines(self) -> tuple[str, ...]:
        """导出复用已完成的逐行计数。分批期间主动读取仍返回当前查找词的完整快照。"""
        page = self._page
        entries = chain(page._rendered_visible_entries, page._pending_visible_entries)
        if not self.query:
            return tuple(entry[0] for entry in entries)
        if self.indexing:
            return tuple(entry[0] for entry in entries if self.query in entry[0].casefold())
        if not self.total:
            return ()
        starts = islice(self._prefix, self._first, None)
        ends = islice(self._prefix, self._first + 1, None)
        return tuple(entry[0] for entry in compress(entries, map(ne, starts, ends)))

    def discard_tail(self, rows: int) -> None:
        """切换应用只撤回队尾待绘制记录，保留此前的命中及用户阅读位置。"""
        if not self.query:
            return
        self._release_layout_cache()
        self._painted = None
        if self._remaining is not None:
            pending = min(rows, len(self._remaining))
            for _ in range(pending):
                self._remaining.pop()
            rows -= pending
        if rows:
            del self._prefix[-rows:]
        if self.current > self.total:
            if self.total:
                self._select(self.total)
            else:
                self.current = 0

    def evict(self):
        """与逻辑可见队列同步淘汰，优先维持原命中，不随日志滚动切换目标。"""
        if not self.query:
            return
        if self._cached_rows:
            self._release_layout_cache()
        # 同一块号可能已对应另一条记录，不能沿用旧选区。
        self._painted = None
        if self._first + 1 == len(self._prefix) and self._remaining is not None:
            self._remaining.popleft()
            return
        self._first += 1
        removed = self._prefix[self._first] - self._prefix[self._first - 1]
        # 小批次逐行移位会阻塞主线程；旧区间占一半时一次收回，空间随缓存上限有界。
        if self._first >= 4096 and 2 * self._first >= len(self._prefix):
            del self._prefix[:self._first]
            self._first = 0
        if self.current:
            if self._row:
                self.current -= removed
                self._row -= 1
            else:
                self.current = 0
                if self.total:
                    self._select(1)

    def _select(self, index: int):
        """查找首个累计数达到目标的行；同一行多个命中按原文出现顺序导航。"""
        self.current = index
        target = self._prefix[self._first] + index
        end = bisect_left(self._prefix, target, self._first + 1)
        self._row = end - self._first - 1
        self._occurrence = target - self._prefix[end - 1] - 1

    @Slot()
    def find_previous(self):
        self._move(-1)

    @Slot()
    def find_next(self):
        self._move(1)

    def _move(self, step: int) -> None:
        if self.indexing:
            # 完成前的 Enter/F3 仍按最终命中顺序处理，不跳到临时结果。
            self._steps += step
            self._locate = True
        elif self.total:
            self._select((self.current - 1 + step) % self.total + 1)
            self._locate = True
            self.refresh()

    def manual_scroll(self, *, follow: bool = False) -> None:
        """用户接管阅读位置，仅恢复跟随时还原被查找临时改变的横向位置。"""
        horizontal = self._resume_horizontal
        self._locate = False
        self._steps = 0
        self._resume_horizontal = None
        if follow and horizontal is not None:
            self._page.output.horizontalScrollBar().setValue(horizontal)

    def refresh(self):
        """按绘制批次同步计数，目标尚未绘制时等待后续批次。"""
        page = self._page
        text = f"{self.current}/{self.total}" if self.query else ""
        if self.indexing:
            text = "…"
        if text != self.counter.text():
            self.counter.setText(text)
            self.counter.setVisible(bool(text))
            self.previous.setEnabled(not self.indexing and bool(self.total))
            self.next.setEnabled(not self.indexing and bool(self.total))
            self._update_margins()
        if not self.query or self.indexing or page._closing:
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
        if (self.query and not self.indexing and not self._page._closing
                and not self._paint_timer.isActive()):
            self._paint_timer.start(0)

    @Slot()
    def _highlight(self):
        page = self._page
        if not self.query or self.indexing or page._closing:
            return
        # 查询可见行会触发 Qt 的换行排版与滚动条修正。这些同步通知不能当作用户滚动，
        # 否则历史重绘尚未到达原记录时就会丢掉选区和阅读位置。
        updating = page._updating_output
        page._updating_output = True
        try:
            self._highlight_viewport()
        finally:
            page._updating_output = updating

    def _release_layout_cache(self) -> None:
        """只恢复当前查找启用的字形缓存，不跨文档修改保留 QTextLayout 对象。"""
        if self._cached_rows:
            document = self._page.output.document()
            for row in self._cached_rows:
                block = document.findBlockByNumber(row)
                if block.isValid():
                    block.layout().setCacheEnabled(False)
            self._cached_rows.clear()

    def _highlight_viewport(self):
        page = self._page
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
        # 日志仅在尾部追加。末块在视口下方时，追加不会移动已显示的选区；
        # 重建、淘汰和主题切换都主动失效，头部尚未移除时仍按文档版本绘制。
        document = output.document()
        check_revision = page._pending_evicted_visible or bottom >= output.blockCount() - 1
        revision = document.revision() if check_revision else None
        following = page.follow_action.isChecked()
        key = (
            block.blockNumber(), bottom, revision, active, self._occurrence, following,
            # 控件原生缩放可以改变可见列，同时不改变块号和文档版本。
            output.lineWrapMode(), document.defaultFont(),
            output.horizontalScrollBar().value(), output.verticalScrollBar().value(), rect,
        )
        if self._painted == key:
            return
        self._painted = key
        self._release_layout_cache()
        # 尾部追加也会触发视口重绘。阅读位置固定时复用 Qt 字形排版，限制单页缓存规模。
        cache_budget = 0
        if (not page._pending_evicted_visible and not following
                and output.lineWrapMode() == QPlainTextEdit.LineWrapMode.NoWrap):
            cache_budget = 64 * 1024
        selections = []
        while block.isValid() and block.blockNumber() <= bottom:
            if (cache_budget and len(self._cached_rows) < 64
                    and block.length() <= cache_budget and not block.layout().cacheEnabled()):
                block.layout().setCacheEnabled(True)
                self._cached_rows.append(block.blockNumber())
                cache_budget -= block.length()
            # 文档头部的旧块可能尚未移除。按逻辑行查累计值，未命中行无需排版或换算坐标。
            row = block.blockNumber() - page._pending_evicted_visible
            index = self._first + row
            if self._prefix[index] == self._prefix[index + 1]:
                block = block.next()
                continue
            # 超长日志可能在一行内命中数万次，只给当前可见的列创建选区。
            left, right = 0, block.length()
            if right > 256:
                bounds = output.blockBoundingGeometry(block).translated(output.contentOffset())
                top = QPoint(rect.left(), max(rect.top(), int(bounds.top()) + 1))
                end_point = QPoint(rect.right(), min(rect.bottom(), int(bounds.bottom()) - 1))
                left = output.cursorForPosition(top).positionInBlock()
                right = output.cursorForPosition(end_point).positionInBlock()
            text = rendered[row][0]
            occurrence = self._occurrence if block.blockNumber() == active else -1
            for start, end, current in _highlight_runs(text, self.query, occurrence, left, right):
                mark = _MatchSelection()
                mark.cursor = QTextCursor(block)
                mark.cursor.setPosition(block.position() + start)
                mark.cursor.setPosition(block.position() + end, QTextCursor.MoveMode.KeepAnchor)
                mark.format = self._active if current else self._normal
                selections.append(mark)
            block = block.next()
        output.setExtraSelections(selections)
