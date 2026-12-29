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

    def highlightBlock(self, text: str):
        level = self._parse_level(text)
        fmt = self._formats.get(level, self._formats.get("U", self._default))
        # Qt 以 UTF-16 计数，块长度包含末尾分隔符。
        self.setFormat(0, self.currentBlock().length() - 1, fmt)
