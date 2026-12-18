"""iOS 镜像键盘的文本与编辑键边界。"""

import unicodedata

MAX_TEXT_LENGTH = 1024
MAX_QUEUED_KEYS = 64
KEY_USAGES = {
    "return": 0x28, "escape": 0x29, "backspace": 0x2A, "tab": 0x2B,
    "delete": 0x4C, "right": 0x4F, "left": 0x50, "down": 0x51, "up": 0x52,
}


def valid_text(text: str) -> bool:
    """只接收有限长度的完整输入，允许换行、制表符及 Unicode 组合字符。"""
    return (isinstance(text, str) and 0 < len(text) <= MAX_TEXT_LENGTH
            and all(c in "\n\t" or unicodedata.category(c) not in {"Cc", "Cs"} for c in text))
