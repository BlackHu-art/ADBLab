"""按文件单次流式读取性能指标，以共同时间起点和有界峰谷摘要交付图表。"""

from __future__ import annotations

import csv
import math
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from itertools import chain, islice
from pathlib import Path
from threading import Event
from time import sleep
from typing import TextIO

from core.native_backend import native_backend

MAX_METRIC_POINTS = 2000
_CHUNK_CHARS = 256 * 1024
_PYTHON_BATCH_ROWS = 2048
_UTC_EPOCH = datetime(1970, 1, 1)
_Cancellation = Callable[[], bool] | Event | None
METRIC_UNITS = {
    "cpu": "%", "mem_total": "MB", "mem_free": "MB", "fps": "FPS",
    "jank": "count", "traffic_total": "KB", "traffic_rx": "KB", "traffic_tx": "KB",
}
_SOURCES = {
    "cpuinfo.csv": {"cpu": "device_cpu_rate%"},
    "meminfo.csv": {"mem_total": "total_ram(MB)", "mem_free": "free_ram(MB)"},
    "fps.csv": {"fps": "fps", "jank": "jank"},
    "traffic.csv": {"traffic_total": "device_total(KB)", "traffic_rx": "device_receive(KB)",
                    "traffic_tx": "device_transport(KB)"},
}


@dataclass
class MetricSeries:
    """单条指标的共同相对秒时间和值；未知时间不会假装成采样秒数。"""

    name: str
    values: list[tuple[float, float]] = field(default_factory=list)
    error: str = ""

    def is_empty(self) -> bool:
        return not self.values


@dataclass(slots=True)
class _ExtremaHistory:
    """每列独立记录已归并的原始内部点数、桶宽和各桶在当前数组中的右开边界。"""

    packed: int = 0
    width: int = 0
    ends: list[int] = field(default_factory=list)

    def compact(self, points: list[tuple[float, float]], limit: int) -> list[tuple[float, float]]:
        """只合并完整旧桶。上一轮末点和未满尾桶会随本轮新增样本重新参与比较。"""
        first_raw = self.ends[-1] if self.ends else 1
        last = len(points) - 1
        if first_raw == last:
            return points
        total = self.packed + last - first_raw
        buckets = (limit - 2) // 2
        needed = (total + buckets - 1) // buckets
        width = self.width or needed
        while width < needed:
            width *= 2

        result = [points[0]]
        ends = []
        start = 1
        for offset in range(0, total, width):
            stop = min(offset + width, total)
            # 宽度只翻倍，历史区间始终对齐旧桶。进入原始尾段后才逐点计算下标。
            end = (self.ends[stop // self.width - 1] if stop < self.packed
                   else first_raw + stop - self.packed)
            low = high = start
            for i in range(start + 1, end):
                value = points[i][1]
                if value < points[low][1]:
                    low = i
                elif value > points[high][1]:
                    high = i
            if low > high:
                low, high = high, low
            result.append(points[low])
            if high != low:
                result.append(points[high])
            ends.append(len(result))
            start = end
        result.append(points[last])
        self.packed, self.width, self.ends = total, width, ends
        return result


def reduce_extrema(points: list[tuple[float, float]], limit: int) -> list[tuple[float, float]]:
    """保留首末点及每桶首次峰谷，按原序返回，不修改绘图调用方持有的点列。"""
    if len(points) <= limit:
        return points
    if limit < 4:
        return points[:1] + points[-1:] if limit >= 2 else points[:limit]
    return _ExtremaHistory().compact(points, limit)


def _number(value: str) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _timestamp(value: str) -> float | None:
    text = value.strip()
    # 兼容模式 FPS 写入下划线日期；float 也接受下划线，必须先排除日期歧义。
    if text.count("_") == 5:
        if (len(text) == 19 and text[4::3] == "_____" and text.isascii()
                and text.replace("_", "").isdigit()):
            text = text[:10].replace("_", "-") + " " + text[11:].replace("_", ":")
        else:
            try:
                return datetime.strptime(text, "%Y_%m_%d_%H_%M_%S").replace(
                    tzinfo=timezone.utc,
                ).timestamp()
            except (ValueError, OverflowError):
                return None
    # 旧版 MobilePerf 时间部分使用横线，日期与时区仍按日期时间解析。
    if len(text) >= 19 and text[13] == "-" and text[16] == "-":
        text = text[:11] + text[11:19].replace("-", ":") + text[19:]
    elif len(text) < 19 or text[4] != "-" or text[7] != "-":
        numeric = _number(text)
        if numeric is not None:
            return numeric
    try:
        stamp = datetime.fromisoformat(text)
        if stamp.tzinfo is None:
            return (stamp - _UTC_EPOCH).total_seconds()
        return stamp.timestamp()
    except (ValueError, OverflowError):
        return None


def _feed_batch(
    lines: list[str], stream: TextIO, feed: Callable[[str], int], cancelled: Callable[[], bool],
) -> Iterable[list[str]]:
    """按原顺序提交普通记录，只把未消费的特殊记录交还调用方。"""
    consumed = 0
    # 提示值不会截断单行。超长行避免拼接副本，直接由标准库检查字段上限。
    if len(lines[-1]) <= _CHUNK_CHARS:
        consumed = feed("".join(lines))
        if consumed == len(lines) or cancelled():
            return
        # 首个特殊记录可能跨越批次边界，必须读完整条逻辑记录后再续用原解析器。
        reader = csv.reader(chain(islice(lines, consumed, None), stream))
        yield next(reader)
        consumed += reader.line_num
        if consumed >= len(lines) or cancelled():
            return
        consumed += feed("".join(lines[consumed:]))

    # 每批最多重拼一次。密集特殊值只影响这一批，避免反复复制长后缀。
    if consumed < len(lines) and not cancelled():
        reader = csv.reader(chain(islice(lines, consumed, None), stream))
        for row in _cooperative_rows(reader):
            yield row
            if consumed + reader.line_num >= len(lines):
                break


def _read_prefix(
    stream: TextIO, time_index: int, indices: dict[str, int], result: dict[str, MetricSeries],
    cancelled: Callable[[], bool],
) -> Iterable[list[str]]:
    """批量交付完整物理行。遇到复杂 CSV 时从未消费的原行续读，不重开文件。"""
    backend = native_backend()
    if backend is None or not indices:
        return csv.reader(stream)
    positions = list(indices.values())
    parser = backend.metric_reader(time_index, positions, MAX_METRIC_POINTS, csv.field_size_limit())
    try:
        while not cancelled():
            lines = stream.readlines(_CHUNK_CHARS)
            if not lines:
                break
            for row in _feed_batch(lines, stream, parser.feed, cancelled):
                if cancelled():
                    return ()
                if time_index < len(row) and (stamp := _timestamp(row[time_index])) is not None:
                    parser.add_sample(stamp, [
                        _number(row[i]) if i < len(row) else None for i in positions
                    ])
    finally:
        # I/O 错误由外层标注，已消费的批次与原读取器一样保留。主动取消不取回任何点。
        if not cancelled():
            for name, points in zip(indices, parser.take(True), strict=True):
                result[name].values = points
    return ()


def _cooperative_rows(rows: Iterable[list[str]]) -> Iterable[list[str]]:
    """只在结果线程走 Python 解析时让出 GIL，保留同一 CSV 读取器和逐行取消检查。"""
    iterator = iter(rows)
    yield from islice(iterator, _PYTHON_BATCH_ROWS)
    for row in iterator:
        # 热文件连续短读会反复抢回解释器，macOS 上 sleep(0) 仍可能让 Qt 等待数百毫秒。
        sleep(0.000001)
        yield row
        yield from islice(iterator, _PYTHON_BATCH_ROWS - 1)


def _cancel_check(cancelled: _Cancellation) -> Callable[[], bool]:
    if isinstance(cancelled, Event):
        return cancelled.is_set
    return cancelled if cancelled is not None else (lambda: False)


def _read_file(path: Path, columns: dict[str, str], cancelled: _Cancellation = None):
    """每个 CSV 只遍历一次，多列同时提取；缓存从不超过每序列两倍绘制预算。"""
    result = {name: MetricSeries(name) for name in columns}
    histories: dict[str, _ExtremaHistory] = {}
    stopped = _cancel_check(cancelled)
    try:
        with path.open(encoding="utf-8-sig", errors="replace", newline="") as stream:
            reader = csv.reader(stream)
            header = [cell.strip() for cell in next(reader, [])]
            time_index = next((header.index(key) for key in ("datetime", "datatime")
                               if key in header), None)
            indices = {}
            for name, column in columns.items():
                if column in header:
                    indices[name] = header.index(column)
                else:
                    result[name].error = f"column {column!r} not found"
            if time_index is None:
                for series in result.values():
                    series.error = series.error or "time column missing"
                return result
            rows = (reader if callable(cancelled)
                    else _read_prefix(stream, time_index, indices, result, stopped))
            if isinstance(cancelled, Event):
                rows = _cooperative_rows(rows)
            for row in rows:
                if stopped():
                    return {}
                if time_index >= len(row):
                    continue
                stamp = _timestamp(row[time_index])
                if stamp is None:
                    continue
                for name, index in indices.items():
                    value = _number(row[index]) if index < len(row) else None
                    if value is None:
                        continue
                    values = result[name].values
                    values.append((stamp, value))
                    if len(values) >= MAX_METRIC_POINTS * 2:
                        history = histories.setdefault(name, _ExtremaHistory())
                        result[name].values = history.compact(values, MAX_METRIC_POINTS)
    except FileNotFoundError:
        for series in result.values():
            series.error = "file missing"
    except (OSError, csv.Error) as exc:
        for series in result.values():
            series.error = type(exc).__name__
    for name, series in result.items():
        if not series.values:
            series.error = series.error or "no valid samples"
        if name in histories:
            series.values = histories[name].compact(series.values, MAX_METRIC_POINTS)
        else:
            series.values = reduce_extrema(series.values, MAX_METRIC_POINTS)
    return result


def _relative(metrics: dict[str, MetricSeries]) -> dict[str, MetricSeries]:
    origin = min((x for series in metrics.values() for x, _ in series.values), default=0)
    for series in metrics.values():
        series.values = [(x - origin, y) for x, y in series.values]
    return metrics


def _parse_source(result_dir: str, filename: str) -> dict[str, MetricSeries]:
    return _relative(_read_file(Path(result_dir) / filename, _SOURCES[filename]))


def parse_cpu_series(result_dir: str) -> dict[str, MetricSeries]:
    """读取整机 CPU，独立调用时以该文件首个有效点为起点。"""
    return _parse_source(result_dir, "cpuinfo.csv")


def parse_memory_series(result_dir: str) -> dict[str, MetricSeries]:
    """单次读取内存总量与可用量。"""
    return _parse_source(result_dir, "meminfo.csv")


def parse_fps_series(result_dir: str) -> dict[str, MetricSeries]:
    """单次读取 FPS 与可选 jank 列。"""
    return _parse_source(result_dir, "fps.csv")


def parse_traffic_series(result_dir: str) -> dict[str, MetricSeries]:
    """单次读取流量总量、接收与发送列。"""
    return _parse_source(result_dir, "traffic.csv")


def load_result_metrics(
    result_dir: str, *, cancelled: Callable[[], bool] | Event | None = None,
) -> dict[str, MetricSeries]:
    """事件可在各批次间取消。既有逐行回调仍逐行执行，取消后不交付部分曲线。"""
    if not result_dir:
        return {}
    stopped = _cancel_check(cancelled)
    metrics = {}
    for filename, columns in _SOURCES.items():
        if stopped():
            return {}
        metrics.update(_read_file(Path(result_dir) / filename, columns, cancelled))
    if stopped():
        return {}
    return _relative({name: series for name, series in metrics.items() if not series.is_empty()})
