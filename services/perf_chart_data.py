"""按文件单次流式读取性能指标，以共同时间起点和有界峰谷摘要交付图表。"""

from __future__ import annotations

import csv
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from threading import Event
from typing import TYPE_CHECKING

from core.native_backend import native_backend

if TYPE_CHECKING:
    from _adblab_native import MetricReader

MAX_METRIC_POINTS = 2000
_CHUNK_CHARS = 256 * 1024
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


def reduce_extrema(points: list[tuple[float, float]], limit: int) -> list[tuple[float, float]]:
    """保留首末点及每桶首次峰谷，按原序返回，不修改绘图调用方持有的点列。"""
    if len(points) <= limit:
        return points
    return native_backend().reduce_extrema(points, max(-len(points), limit))


@dataclass
class _Reading:
    """各文件保留已归并的原生点列，全部读完才按共同原点交付。"""

    series: dict[str, MetricSeries]
    reader: MetricReader | None = None
    origin: float | None = None


def _read_file(
    path: Path, columns: dict[str, str], cancelled: _Cancellation = None,
) -> _Reading | None:
    result = {name: MetricSeries(name) for name in columns}
    reading = _Reading(result)
    event = cancelled if isinstance(cancelled, Event) else None
    callback = cancelled if callable(cancelled) else None
    error = ""
    try:
        with path.open(encoding="utf-8-sig", errors="replace", newline="") as stream:
            reader = native_backend().metric_reader(
                None, list(columns.values()), MAX_METRIC_POINTS, max(0, csv.field_size_limit()),
            )
            reading.reader = reader
            while event is None or not event.is_set():
                chunk = stream.read(_CHUNK_CHARS)
                try:
                    count = reader.feed(chunk, eof=not chunk, cancelled=callback)
                except ValueError as exc:
                    if len(exc.args) != 2 or exc.args[0] != "csv":
                        raise
                    error = csv.Error.__name__
                    break
                if count is None:
                    return None
                if not chunk or reader.missing_time():
                    break
    except FileNotFoundError:
        error = "file missing"
    except OSError as exc:
        error = type(exc).__name__

    # I/O 中断或 CSV 超限仍交付已确认的前缀。取消时不取回任何部分点列。
    if event is not None and event.is_set():
        return None
    if reading.reader is not None:
        has_time, present, reading.origin = reading.reader.summary()
        for name, found in zip(columns, present, strict=True):
            if not found:
                result[name].error = f"column {columns[name]!r} not found"
            elif not has_time:
                result[name].error = "time column missing"
    if error:
        for series in result.values():
            series.error = error
    return reading


def _load(
    result_dir: str, sources: dict[str, dict[str, str]], cancelled: _Cancellation = None,
) -> dict[str, MetricSeries]:
    stopped = cancelled.is_set if isinstance(cancelled, Event) else cancelled
    files = []
    for filename, columns in sources.items():
        if stopped is not None and stopped():
            return {}
        reading = _read_file(Path(result_dir) / filename, columns, cancelled)
        if reading is None:
            return {}
        files.append(reading)
    if stopped is not None and stopped():
        return {}
    origin = min((f.origin for f in files if f.origin is not None), default=0.0)
    result = {}
    for item in files:
        if item.reader is not None:
            for series, points in zip(
                item.series.values(), item.reader.take(True, origin), strict=True,
            ):
                series.values = points
                if not points:
                    series.error = series.error or "no valid samples"
        result.update(item.series)
    return result


def _parse_source(result_dir: str, filename: str) -> dict[str, MetricSeries]:
    return _load(result_dir, {filename: _SOURCES[filename]})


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
    metrics = _load(result_dir, _SOURCES, cancelled)
    return {name: series for name, series in metrics.items() if not series.is_empty()}
