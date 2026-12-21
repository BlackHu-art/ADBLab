"""提供 Logcat 日志等级语法高亮器。"""

from collections.abc import Callable
from typing import cast

from PySide6.QtCore import QObject
from PySide6.QtGui import QColor, QSyntaxHighlighter, QTextCharFormat

from .worker import LogcatWorker


class LogcatHighlighter(QSyntaxHighlighter):
    def __init__(
        self, parent=None, *, parse_level: Callable[[str], str] = LogcatWorker._parse_level,
    ):
        super().__init__(cast(QObject, parent))
        self._colors = {}
        self._parse_level = parse_level

    def set_theme(self, theme_colors: dict):
        self._colors = theme_colors
        self.rehighlight()

    def highlightBlock(self, text: str):
        level = self._parse_level(text)
        color = self._colors.get(level, self._colors.get("U", "#cccccc"))
        fmt = QTextCharFormat()
        fmt.setForeground(QColor(color))
        # Qt 以 UTF-16 计数，块长度包含末尾分隔符。
        self.setFormat(0, self.currentBlock().length() - 1, fmt)
