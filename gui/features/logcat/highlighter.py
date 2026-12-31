"""提供 Logcat 日志等级语法高亮器。"""

import weakref
from collections.abc import Callable
from typing import cast

from PySide6.QtCore import QObject
from PySide6.QtGui import QColor, QSyntaxHighlighter, QTextBlock, QTextCharFormat, QTextLayout
from PySide6.QtWidgets import QPlainTextEdit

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
        levels = getattr(view, "levels", "")
        cached = []
        budget = 64 * 1024
        for _ in range(rows):
            if not block.isValid() or block.userState() == self._revision:
                break
            if block.length() > 1:
                self._color(block, levels)
                if block.length() <= budget and not block.layout().cacheEnabled():
                    block.layout().setCacheEnabled(True)
                    budget -= block.length()
                    cached.append(block.blockNumber())
            block = block.previous()
        return cached

    def format_visible(self, view: QPlainTextEdit) -> None:
        """先设颜色再测量行高，避免同一块文字先按默认颜色排版再失效。"""
        block = view.firstVisibleBlock()
        y = view.contentOffset().y()
        bottom = view.viewport().height()
        levels = getattr(view, "levels", "")
        while block.isValid() and y < bottom:
            if block.length() > 1 and block.userState() != self._revision:
                self._color(block, levels)
            y += view.blockBoundingRect(block).height()
            block = block.next()

    def _color(self, block: QTextBlock, levels: str) -> None:
        # 只读页以实际交付的等级为准，独立文本框没有采集快照。
        row = block.blockNumber()
        level = levels[row] if 0 <= row < len(levels) else self._parse_level(block.text())
        span = _LevelRange()
        span.start = 0
        span.length = block.length() - 1
        span.format = self._formats.get(level, self._formats.get("U", self._default))
        block.layout().setFormats([span])
        block.setUserState(self._revision)

    def _level_format(self, text: str) -> QTextCharFormat:
        return self._formats.get(self._parse_level(text), self._formats.get("U", self._default))

    def highlightBlock(self, text: str):
        # Qt 以 UTF-16 计数，块长度包含末尾分隔符。
        self.setFormat(0, self.currentBlock().length() - 1, self._level_format(text))
