"""任务和诊断正文的分片查找。原生查询只保存关键词和跨块进度，原文始终由阅读器持有。"""

from collections.abc import Iterator
from dataclasses import dataclass

from core.native_backend import native_backend

# 两个预算只控制传输大小。首次按键避免编码整篇大文本，后续片段不重复发送接缝。
_FIRST = 4096
_BLOCK = 128 * 1024


@dataclass(frozen=True, slots=True)
class ResultMatch:
    """阅读器只需要原文字面区间。命中前不复制原文，也不在 Python 中重搜。"""

    string: str
    _start: int
    _end: int

    def start(self) -> int:
        return self._start

    def end(self) -> int:
        return self._end

    def span(self) -> tuple[int, int]:
        return self._start, self._end

    def group(self) -> str:
        return self.string[self._start:self._end]

    def selection(self, preview_start: int) -> tuple[int, int]:
        """只转换当前预览中的前缀与命中范围，Qt 的 CRLF 只占一个段落位置。"""
        return native_backend().result_selection(
            self.string[preview_start:self._start], self.group(),
        )


def search_blocks(text: str, query: str, offset: int) -> Iterator[ResultMatch | None]:
    """每个未命中片段让出一次控制权。回绕保留跨过原起点的候选，不重复扫描整段尾文。"""
    if not query or len(query) > len(text):
        return
    start = min(len(text), max(0, offset))
    ranges = [(start, len(text))]
    if start:
        ranges.append((0, min(len(text), start + len(query) - 1)))
    pattern = native_backend().result_query(query)
    for begin, end in ranges:
        pos = begin
        while pos < end:
            stop = min(end, pos + (_FIRST if pos == begin else _BLOCK))
            hit = pattern.scan(text[pos:stop], pos)
            if hit is not None:
                if (not isinstance(hit, tuple) or len(hit) != 2
                        or type(hit[0]) is not int or type(hit[1]) is not int
                        or not begin <= hit[0] < hit[1] <= stop or hit[1] <= pos
                        or hit[1] - hit[0] != len(query)):
                    raise RuntimeError("原生正文查找返回无效区间")
                yield ResultMatch(text, *hit)
                return
            pos = stop
            yield None


def find_result(text: str, query: str, offset: int) -> ResultMatch | None:
    """同步调用与 Qt 分时调用使用同一条查找路径。"""
    return next((hit for hit in search_blocks(text, query, offset) if hit is not None), None)
