"""按进程选择计算后端。仅显式验证原生构建时强制要求扩展可用。"""

from __future__ import annotations

import logging
import os
import platform
import sys
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from _adblab_native import DirectoryColumns, MetricReader, ReportBatch, ReportCsvBatch


@dataclass(frozen=True, slots=True)
class NativeBackend:
    """整套接口匹配后才启用原生路径，避免同一进程使用不兼容的计算结果。"""

    metric_reader: type[MetricReader]
    log_prefix: Callable[[str, str, int, int], list[int] | None]
    log_counts: Callable[[list[str], str], list[int | None]]
    report_batch: Callable[[int, list[list[str]], list[bool], list[int]], ReportBatch | None]
    report_csv_batch: Callable[
        [int, list[str], list[bool], list[int], list[tuple[int, str]], tuple[int, int, int, int]],
        ReportCsvBatch | None,
    ]
    directory_listing: Callable[[bytes], DirectoryColumns | None]
    directory_order: Callable[[bytes, bool, list[int] | None, str | None], list[int] | None]
    threadtime_headers: Callable[[str, int], list[tuple[str, int] | None] | None]
    result_find: Callable[[str, str], int | None]
    use_csv_blocks: bool
    directory_with_sizes: Callable[
        [bytes], tuple[DirectoryColumns, str | None] | None,
    ] | None = None


def native_backend() -> NativeBackend | None:
    """首次使用时再加载扩展，普通 GUI 启动、设备收发和辅助进程不初始化 Rust。"""
    return _resolve(os.environ.get("ADBLAB_NATIVE_BACKEND", "auto").strip().lower())


@lru_cache(maxsize=3)
def _resolve(mode: str) -> NativeBackend | None:
    if mode == "python":
        return None
    if mode not in ("auto", "rust"):
        raise ValueError("ADBLAB_NATIVE_BACKEND 仅支持 auto、python 或 rust")
    try:
        import _adblab_native as native

        reader = getattr(native, "MetricReader", None)
        if (getattr(native, "API_VERSION", None) != 8 or not callable(reader)
                or not callable(getattr(reader, "feed", None))
                or not callable(getattr(reader, "add_sample", None))
                or not callable(getattr(reader, "take", None))
                or not callable(getattr(native, "log_prefix", None))
                or not callable(getattr(native, "log_counts", None))
                or not callable(getattr(native, "result_find", None))
                or not callable(getattr(native, "report_batch", None))
                or not callable(getattr(native, "report_csv_batch", None))
                or not callable(getattr(native, "directory_listing", None))
                or not callable(getattr(native, "directory_order", None))
                or not callable(getattr(native, "threadtime_headers", None))):
            raise ImportError("原生计算接口版本不匹配")
        # API 8 的可选显示列与旧五列兼容，缺少该能力时仍可复用原生解析器。
        has_sizes = callable(getattr(native, "directory_with_sizes", None))
        return NativeBackend(
            native.MetricReader, native.log_prefix, native.log_counts, native.report_batch,
            native.report_csv_batch, native.directory_listing, native.directory_order,
            native.threadtime_headers, native.result_find,
            # 仅在已实测的源码环境默认采用普通行块。强制模式供其他目标制品离线验收。
            use_csv_blocks=mode == "rust" or (
                sys.platform == "darwin" and not getattr(sys, "frozen", False)
                and platform.machine() == "arm64"
            ),
            directory_with_sizes=native.directory_with_sizes if has_sizes else None,
        )
    except (ImportError, OSError) as exc:
        if mode == "rust":
            raise RuntimeError("无法加载指定的 Rust 计算模块") from exc
        if not isinstance(exc, ModuleNotFoundError) or exc.name != "_adblab_native":
            logging.getLogger(__name__).warning(
                "原生计算模块不可用，使用 Python 解析（%s）", type(exc).__name__,
            )
        return None


def check_backend() -> str:
    """实际执行曲线、日志、报告、目录和正文查找，避免冻结包仅能导入模块。"""
    backend = native_backend()
    if backend is None:
        return "python"
    parser = backend.metric_reader(0, [1], 4, 1024)
    consumed = parser.feed("1970_01_01_00_00_01,7\n")
    parser.add_sample(2.0, [8.0])
    # 小上限下越过多次归并，确认加载的扩展使用原始样本区间。
    history = backend.metric_reader(0, [1], 8, 1024)
    history_rows = history.feed("".join(f"{i},{i}\n" for i in range(48)))
    sheet = backend.report_batch(1, [["t&", "7"]], [False, True], [0, 1])
    csv_sheet = backend.report_csv_batch(
        1, ["t&,7\r\n", '"t,2",1\n'], [False, True], [0, 1], [(0, "t")], (10, 2, 32, 32),
    )
    raw = b"ADBLAB_LIST_V1\0a\0lrwxrwxrwx|7|2026-01-01 01:02:03 +0000\n\0b\n\0"
    listing = backend.directory_listing(raw)
    if backend.directory_with_sizes and backend.directory_with_sizes(raw) != (listing, None):
        raise RuntimeError("原生目录计算模块结果异常")
    headers = backend.threadtime_headers("12-07 10:00:00.123  18  19 E Test\0other", 2)
    order = backend.directory_order(b"\x02\x00\x02", False, [9, 0, 2], None)
    if (consumed != 1 or parser.take(True) != [[(1.0, 7.0), (2.0, 8.0)]]
            or history_rows != 48
            or history.take(True) != [[(i, i) for i in (0, 1, 20, 21, 40, 41, 46, 47)]]
            or listing != (["a"], [7], ["2026-01-01 01:02:03"], [False], ["b"])
            or order != [1, 2, 0]
            or headers != [("E", 18), None]
            or backend.result_find("中🔋\0Error", "ERROR") != 3
            or backend.result_find("K", "K") is not None
            or csv_sheet != (sheet, 1, 2, [(0, 1, "t&")])
            or sheet is None or '<c r="B2"><v>7</v></c>' not in sheet[0]
            or "t&amp;" not in sheet[1][0] or sheet[2:] != ((1, 0, 1, 1), True, True)
            or backend.log_prefix("A\0\0AA", "a", 3, 7) != [8, 8, 10]
            or backend.log_prefix("A\0A", "a", 1, 0) is not None
            or backend.log_counts(["A", "ß", "中→a\0A"], "a") != [1, None, 2]):
        raise RuntimeError("原生计算模块结果异常")
    return "rust"
