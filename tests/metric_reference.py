"""曲线独立标尺。只在测试中保留全部原始点，直接在原下标区间寻找首次峰谷。"""

from __future__ import annotations

Point = tuple[float, float]


def _pick(points: list[Point], size: int, width: int) -> list[Point]:
    result = [points[0]]
    for first in range(1, size - 1, width):
        positions = range(first, min(first + width, size - 1))
        low = min(positions, key=lambda i: points[i][1])
        high = max(positions, key=lambda i: points[i][1])
        result.extend(points[i] for i in sorted({low, high}))
    result.append(points[size - 1])
    return result


def plot_reference(points: list[Point], limit: int) -> list[Point]:
    """一次性绘图只看最终点数。"""
    if len(points) <= limit:
        return points
    buckets = (limit - 2) // 2
    return _pick(points, len(points), (len(points) - 2 + buckets - 1) // buckets)


def stream_reference(points: list[Point], limit: int) -> list[Point]:
    """用上次输出的长度推算下次归并时刻，每次始终从原始点列重算。"""
    if len(points) <= limit:
        return points
    buckets = (limit - 2) // 2
    checkpoint = limit * 2
    width = 0
    while True:
        size = min(checkpoint, len(points))
        if not width:
            width = (size - 2 + buckets - 1) // buckets
        while width * buckets < size - 2:
            width *= 2
        summary = _pick(points, size, width)
        if size == len(points):
            return summary
        checkpoint += limit * 2 - len(summary)
