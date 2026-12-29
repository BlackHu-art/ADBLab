"""任务和诊断的原文字面查找，保留 Python 正则忽略大小写和原文字符坐标。"""

import re

from core.native_backend import native_backend

_NEAR = 2048
_BLOCK = 131072
_MAX_QUERY = 256


def _mixed_search(
    text: str, query: str, start: int, pattern: re.Pattern[str],
) -> re.Match[str] | None:
    """混排词先找连续的无大小写片段，在同一表达式中复核前后文，保留重叠候选。"""
    if not query[0].isascii() or not query[0].isalpha():
        return pattern.search(text, start)
    anchor = next((
        i for i, ch in enumerate(query) if not ch.isascii() and ch.lower() == ch.upper()
    ), None)
    if anchor is None:
        return pattern.search(text, start)
    cut = next((
        i for i in range(anchor + 1, len(query)) if query[i].lower() != query[i].upper()
    ), len(query))
    # 例如查找 App设备ID，从“设备”开始，立即回看 App设备，再比对 ID。
    # 先核对前缀，避免反复扫描长后缀。三段都是转义后的字面量，大小写规则仍由正则决定。
    probe = re.compile(
        re.escape(query[anchor:cut]) + f"(?<={re.escape(query[:cut])})" + re.escape(query[cut:]),
        pattern.flags,
    )
    while start < len(text):
        end = start + _BLOCK + len(query) - 1
        sample = start + min(len(text) - start, _BLOCK) // 2
        if text.count(query[anchor], sample, sample + _NEAR) >= _NEAR // 4:
            # 块中部取样。高密度重复字符逐个回看反而慢，本块使用完整词。
            if hit := pattern.search(text, start, end):
                return hit
        elif match := probe.search(text, start + anchor, end):
            return pattern.match(text, match.start() - anchor)
        start += _BLOCK
    return None


def _search(
    text: str, query: str, start: int, pattern: re.Pattern[str],
) -> re.Match[str] | None:
    if len(query) > _MAX_QUERY or len(text) - start <= 4096:
        return pattern.search(text, start)
    # 近端连按不加载扩展。每块额外覆盖一个查找词的尾部，跨边界匹配只归属起点所在块。
    overlap = len(query) - 1
    pos = start + _NEAR
    hit = pattern.search(text, start, pos + overlap)
    if hit:
        return hit
    if not query.isascii():
        return _mixed_search(text, query, pos, pattern)

    ascii_text = text.isascii()
    backend = None
    if not ascii_text:
        # 数字和标点不受忽略大小写影响。稀疏时可以跳读，密集时限制候选复核次数。
        anchor = next((i for i, char in enumerate(query) if not char.isalpha()), -1)
        if anchor >= 0:
            for _ in range(16):
                at = text.find(query[anchor], pos + anchor)
                if at < 0:
                    return None
                pos = at - anchor
                hit = pattern.match(text, pos)
                if hit:
                    return hit
                pos += 1
        backend = native_backend()
        if backend is None:
            return pattern.search(text, pos)

    lower = query.lower()
    previous_unsupported = False
    while pos < len(text):
        part = text[pos:pos + _BLOCK + overlap]
        if backend is None:
            offset = part.lower().find(lower)
        else:
            try:
                offset = backend.result_find(part, lower)
            except UnicodeEncodeError:
                # 孤立代理码无法转换为 UTF-8，保留原文从本块开始复核。
                offset = None
        if offset is None and not previous_unsupported:
            # 罕见折叠字符只影响本块。连续两块都无法处理，再交给原正则搜索所有余文。
            hit = pattern.search(text, pos, pos + _BLOCK + overlap)
            if hit:
                return hit
            previous_unsupported = True
            pos += _BLOCK
            continue
        if type(offset) is not int:
            return pattern.search(text, pos)
        if offset == -1:
            previous_unsupported = False
            pos += _BLOCK
            continue
        if 0 <= offset < _BLOCK and offset + len(query) <= len(part):
            hit = pattern.match(text, pos + offset)
            if hit:
                return hit
        return pattern.search(text, pos)
    return None


def find_result(text: str, query: str, offset: int) -> re.Match[str] | None:
    """从上次命中尾部向后查找，非零起点未命中时才回绕。"""
    if not query:
        return None
    pattern = re.compile(re.escape(query), re.IGNORECASE)
    match = _search(text, query, offset, pattern)
    if match is None and offset:
        return _search(text, query, 0, pattern)
    return match
