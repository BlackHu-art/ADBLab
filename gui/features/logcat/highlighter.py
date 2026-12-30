"""提供 Logcat 日志等级语法高亮器。"""

import weakref
from collections.abc import Callable
from typing import cast

from PySide6.QtCore import QObject
from PySide6.QtGui import QColor, QSyntaxHighlighter, QTextBlock, QTextCharFormat, QTextLayout
from PySide6.QtWidgets import QPlainTextEdit

from core.native_backend import native_backend

from .worker import LogcatWorker


class _LevelRange(QTextLayout.FormatRange):
    """补齐 PySide6 类型声明缺少的原生格式区间字段。"""

    start: int
    length: int
    format: QTextCharFormat


class LogcatHighlighter(QSyntaxHighlighter):
    def __init__(
        self, parent=None, *, parse_level: Callable[[str], str] = LogcatWorker._parse_level,
    ):
        # 日志页面是只读、整行更新的视图。不要把语法高亮器挂在它的文档上，否则每次
        # 筛选都会让 Qt 为所有屏外的块逐一回调 Python。独立文档仍使用 Qt 的正常通知。
        view = parent if isinstance(parent, QPlainTextEdit) else None
        super().__init__(cast(QObject, view.viewport() if view is not None else parent))
        self._view = weakref.ref(view) if view is not None else None
        self._revision = 0
        self._default = self._format("#cccccc")
        self._formats: dict[str, QTextCharFormat] = {}
        self._parse_level = parse_level

    @staticmethod
    def _format(color: str) -> QTextCharFormat:
        fmt = QTextCharFormat()
        fmt.setForeground(QColor(color))
        return fmt

    def set_theme(self, theme_colors: dict):
        # 同一主题按等级复用只读格式。换主题时整组替换，包括未知等级的兜底颜色。
        self._formats = {level: self._format(color) for level, color in theme_colors.items()}
        self.rehighlight()

    def rehighlight(self) -> None:
        if self._view is None:
            super().rehighlight()
        elif (view := self._view()) is not None:
            self._revision += 1
            self.format_visible(view)
            view.viewport().update()

    def prepare_tail(self, view: QPlainTextEdit) -> list[int]:
        """跟随长日志时在 Qt 第一次排版前提交末屏颜色，同一编辑块内复用字形。"""
        block = view.document().lastBlock()
        rows = min(64, view.viewport().height() // max(1, view.fontMetrics().lineSpacing()) + 4)
        blocks = []
        for _ in range(rows):
            if not block.isValid() or block.userState() == self._revision:
                break
            if block.length() > 1:
                blocks.append(block)
            block = block.previous()
        self._color(blocks)
        cached = []
        budget = 64 * 1024
        for block in blocks:
            if block.length() <= budget and not block.layout().cacheEnabled():
                block.layout().setCacheEnabled(True)
                budget -= block.length()
                cached.append(block.blockNumber())
        return cached

    def format_visible(self, view: QPlainTextEdit) -> None:
        """绘制前更新视口内的段落。标记随文本块移动，淘汰前缀后不会串用旧行号。"""
        block = view.firstVisibleBlock()
        y = view.contentOffset().y()
        bottom = view.viewport().height()
        blocks = []
        while block.isValid() and y < bottom:
            if block.length() > 1 and block.userState() != self._revision:
                blocks.append(block)
            y += view.blockBoundingRect(block).height()
            block = block.next()
        self._color(blocks)

    def _color(self, blocks: list[QTextBlock]) -> None:
        if not blocks:
            return
        if self._parse_level is LogcatWorker._parse_level:
            levels = native_backend().android_levels([item.text() for item in blocks])
        else:
            levels = [self._parse_level(item.text()) for item in blocks]
        for item, level in zip(blocks, levels, strict=True):
            span = _LevelRange()
            span.start = 0
            span.length = item.length() - 1
            span.format = self._formats.get(level, self._formats.get("U", self._default))
            item.layout().setFormats([span])
            item.setUserState(self._revision)

    def _level_format(self, text: str) -> QTextCharFormat:
        return self._formats.get(self._parse_level(text), self._formats.get("U", self._default))

    def highlightBlock(self, text: str):
        # Qt 以 UTF-16 计数，块长度包含末尾分隔符。
        self.setFormat(0, self.currentBlock().length() - 1, self._level_format(text))
