"""按本机 Qt 表格的名称比较规则分片排序，只重排原始行号。"""

import heapq
import logging
from collections import deque
from collections.abc import Generator, Iterator, Sequence
from itertools import chain, islice

from PySide6.QtCore import QCollator, QLocale
from PySide6.QtWidgets import QTableWidgetItem

from services.file_explorer import FileEntry


class _NameMergeKey:
    """即使本地化规则忽略了部分字符，Qt 比较相等的原名也要保持输入顺序。"""

    __slots__ = ("item", "rank")

    def __init__(self, item: QTableWidgetItem, rank: int):
        self.item = item
        self.rank = rank

    def __lt__(self, other: "_NameMergeKey") -> bool:
        # 优先的一方只需确认自己没有排在后面，反过来则必须严格在前。
        if self.rank < other.rank:
            return not other.item < self.item
        return self.item < other.item


def _collation_hint(
    rows: Sequence[FileEntry], descending: bool,
) -> Generator[None, None, Iterator[int] | None]:
    """仅对乱序大目录用本地化键预排。按实际项比较重新排好每段后才能提交。"""
    if len(rows) < 4096:
        return None
    # 开头基本有序或逆序时，直接交给稳定排序利用已有顺序。取样只影响开销。
    sample = [QTableWidgetItem(row.name) for row in rows[:64]]
    increases = sum(left < right for left, right in zip(sample, sample[1:]))
    if not 8 <= increases <= 55:
        return None

    try:
        collator = QCollator()
        if collator.locale().language() == QLocale.Language.C:
            return None

        # 只在当前分片和归并头部保留区域排序键，大目录取消时也无需集中回收。
        def sort_key(i: int):
            return collator.sortKey(rows[i].name)

        runs = []
        for start in range(0, len(rows), 512):
            end = min(len(rows), start + 512)
            runs.append(sorted(range(start, end), key=sort_key, reverse=descending))
            yield
        # 归并时仍可能取键失败，全部成功前不交付候选。
        order = []
        for i in heapq.merge(*runs, key=sort_key, reverse=descending):
            order.append(i)
            if len(order) % 512 == 0:
                yield
        return iter(order)
    except (RuntimeError, TypeError, ValueError, OverflowError) as exc:
        logging.getLogger(__name__).warning(
            "目录名称预排不可用，按原行序分片排序（%s）", type(exc).__name__,
        )
        return None


def sorted_names(
    rows: Sequence[FileEntry], descending: bool,
) -> Generator[None, None, tuple[FileEntry, ...]]:
    """每片和跨片都以平台表格的比较为准。只保留段内与归并头部用到的 Qt 对象。"""
    if not rows:
        return ()
    hint = yield from _collation_hint(rows, descending)
    # 降序归并也会反转用于打破平局的顺序，先把原行号取反抵消。
    sign = -1 if descending else 1

    def item(i: int) -> QTableWidgetItem:
        return QTableWidgetItem(rows[i].name)

    def ranked(i: int) -> _NameMergeKey:
        return _NameMergeKey(item(i), sign * i)

    groups: list[deque[list[int]]] = []
    source = iter(range(len(rows))) if hint is None else hint
    # 合并候选还要同时创建原行号键，减半批次以限制临时对象数量。
    block = 512 if hint is None else 256
    while run := list(islice(source, block)):
        run.sort(key=item if hint is None else ranked, reverse=descending)
        # 只接到整组严格错开的端点。边缘略有交叠时相隔一段往往就能拼接。
        left, right = item(run[0]), item(run[-1])
        for group in groups[-2:]:
            first, last = item(group[0][0]), item(group[-1][-1])
            if (left < last if descending else last < left):
                group.append(run)
                break
            if (first < right if descending else right < first):
                group.appendleft(run)
                break
        else:
            groups.append(deque([run]))
        yield
    positions = chain.from_iterable(groups[0]) if len(groups) == 1 else heapq.merge(
        *(chain.from_iterable(group) for group in groups), key=ranked, reverse=descending,
    )
    ordered = []
    for i in positions:
        ordered.append(rows[i])
        if len(ordered) % 512 == 0:
            yield
    return tuple(ordered)
