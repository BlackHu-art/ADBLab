"""实时日志的页内查找。按行累计命中数，只有视口内的命中需要 Qt 选区。"""

from __future__ import annotations

import weakref
from time import perf_counter
from typing import TYPE_CHECKING

from PySide6.QtCore import QEvent, QObject, QPoint, Qt, QTimer, Slot
from PySide6.QtGui import QColor, QKeySequence, QShortcut, QTextCharFormat, QTextCursor
from PySide6.QtWidgets import QPlainTextEdit, QTextEdit
from qfluentwidgets import Action, CaptionLabel, FluentIcon

from gui.i18n import tr
from gui.styles import BaseStyles, FontRole

if TYPE_CHECKING:
    from .page import LiveLogcatPage


class _MatchSelection(QTextEdit.ExtraSelection):
    """补齐 PySide6 类型声明缺少的两个原生选区字段。"""

    cursor: QTextCursor
    format: QTextCharFormat


class LogcatSearch(QObject):
    """查找范围与当前等级、进程一致，包括已接收但尚未绘制的批次。"""

    # 常规短日志即时查找。长行和折叠扩展按耗时让出界面，更大缓存合并快速输入。
    _IMMEDIATE_ROWS = 12000
    _IMMEDIATE_SECONDS = 0.008
    _SLICE_SECONDS = 0.003
    _BLOCK_ROWS = 512
    _BLOCK_CHARS = 128 * 1024

    def __init__(self, page: LiveLogcatPage):
        super().__init__(page)
        self._page = weakref.proxy(page)
        self.query = ""
        self.current = 0
        self._keep: tuple[int, int] | None = None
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
        query = text.strip()
        if self._page._closing or not self._page.entries.set_query(query):
            return
        self._page._stream_controller._cancel_tail_fit()
        self.query = query
        self.reindex()
        self._page._stream_controller._update_content_actions()
        if not query and self._resume_horizontal is not None:
            self._page.follow_action.setChecked(True)
            self._page._stream_controller._toggle_follow()

    @property
    def indexing(self) -> bool:
        # 切包可能撤回全部待统计行。已经排队的刷新仍须结算到达的尾行与导航。
        return self._index_timer.isActive() or self._page.entries.indexing()

    @property
    def jump_ready(self) -> bool:
        """本次刷新能直接跳到已绘制的命中行，跟随逻辑无需先滚到末尾。"""
        return bool(
            self._locate and self.current and self._row < self._page._rendered_count
            and self.query and not self.indexing and not self._page._closing
        )

    @property
    def total(self) -> int:
        return self._page.entries.total()

    def stop(self) -> None:
        """切词和关闭都撤销同一个计时器，不向已关闭的会话投递旧结果。"""
        self._release_layout_cache()
        self._index_timer.stop()
        self._paint_timer.stop()
        self._keep = None
        self._steps = 0

    def bookmark(self) -> tuple[int, int] | None:
        """用原记录和行内序号保存命中，重复行或筛选中再次切换也不借用旧行号。"""
        if self._keep is not None:
            return self._keep
        if self.current:
            return self._page.entries.visible_id(self._row), self._occurrence
        return None

    def reindex(self, *, filtered: bool = False, keep: tuple[int, int] | None = None) -> None:
        """范围由原生缓存先提交，Qt 只负责本次计时预算、待执行的跳转和阅读位置。"""
        steps = self._steps if filtered else 0
        if not filtered:
            self._locate = bool(self.query)
        self.stop()
        self.current = 0
        self._painted = None
        self._page.output.setExtraSelections([])
        if not self.query:
            return
        self._keep, self._steps = keep, steps
        if self.indexing and self._page.entries.visible_count() > self._IMMEDIATE_ROWS:
            self._index_timer.start(35)
        else:
            self._count_until(perf_counter() + self._IMMEDIATE_SECONDS)

    @Slot()
    def _index_batch(self) -> None:
        if self._page._closing:
            return
        self._count_until(perf_counter() + self._SLICE_SECONDS)
        if not self.indexing:
            self._page._stream_controller._update_content_actions()

    def _count_until(self, deadline: float) -> None:
        store = self._page.entries
        while store.indexing():
            rows, chars, scanned = store.index_block(self._BLOCK_ROWS, self._BLOCK_CHARS)
            if (not 0 < rows <= self._BLOCK_ROWS or not 0 <= scanned <= rows
                    or chars < 0 or (rows > 1 and chars > self._BLOCK_CHARS)):
                raise RuntimeError("日志索引分片返回无效范围")
            if perf_counter() >= deadline and store.indexing():
                self._index_timer.start(0)
                return
        self._index_timer.stop()
        if self.total:
            current = store.occurrence(*self._keep) if self._keep is not None else None
            self._select(((current or 1) - 1 + self._steps) % self.total + 1)
        self._steps = 0
        self._keep = None

    def changed(self, removed: int = 0, hits: int = 0, *, trimmed: bool = False) -> None:
        """同步追加、队首淘汰及撤回尾部。计数由原生批次和记录一起提交。"""
        if not self.query:
            return
        if removed or trimmed:
            self._release_layout_cache()
            self._painted = None
        if self.current:
            if self._row < removed:
                self.current = 0
            else:
                self.current -= hits
                self._row -= removed
        if self.indexing:
            return
        if not self.total:
            self.current = 0
        elif not self.current or self.current > self.total:
            self._select(self.total if self.current else 1)

    def matching_lines(self) -> tuple[str, ...]:
        """兼容一次性读取筛选结果的调用者，文件导出另由后台按片读取冻结快照。"""
        snapshot = self._page.entries.export_snapshot()
        return tuple(snapshot.lines(0, snapshot.count()))

    def _select(self, index: int):
        self._row, self._occurrence = self._page.entries.select(index)
        self.current = index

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
        if self.jump_ready:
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
        output.ensure_rows(self._row + page._pending_evicted_visible)
        block = output.document().findBlockByNumber(self._row + page._pending_evicted_visible)
        if not block.isValid():
            return
        # 换行在视图中可能显示为等长的软换行，查找与导出都按原文匹配。
        span = page.entries.span(self._row, self._occurrence)
        if span is None:
            return
        start, _ = span
        page._stream_controller._take_over_reading()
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
        bottom = min(
            output.cursorForPosition(rect.bottomRight()).blockNumber(),
            page._pending_evicted_visible + page._rendered_count - 1,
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
        offset = page._pending_evicted_visible
        hit_rows = set(page.entries.hit_rows(
            max(0, block.blockNumber() - offset), max(0, bottom - offset + 1),
        ))
        windows = []
        blocks = []
        while block.isValid() and block.blockNumber() <= bottom:
            if (cache_budget and len(self._cached_rows) < 64
                    and block.length() <= cache_budget and not block.layout().cacheEnabled()):
                block.layout().setCacheEnabled(True)
                self._cached_rows.append(block.blockNumber())
                cache_budget -= block.length()
            # 文档头部的旧块可能尚未移除。按逻辑行查累计值，未命中行无需排版或换算坐标。
            row = block.blockNumber() - page._pending_evicted_visible
            if row not in hit_rows:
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
            occurrence = self._occurrence if block.blockNumber() == active else None
            windows.append((row, occurrence, left, right))
            blocks.append(block)
            block = block.next()
        for block, ranges in zip(blocks, page.entries.highlights(windows), strict=True):
            for start, end, current in ranges:
                mark = _MatchSelection()
                mark.cursor = QTextCursor(block)
                mark.cursor.setPosition(block.position() + start)
                mark.cursor.setPosition(block.position() + end, QTextCursor.MoveMode.KeepAnchor)
                mark.format = self._active if current else self._normal
                selections.append(mark)
        output.setExtraSelections(selections)
