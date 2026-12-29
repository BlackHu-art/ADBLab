"""按进程选择计算后端。仅显式验证原生构建时强制要求扩展可用。"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from _adblab_native import MetricReader, ReportBatch


@dataclass(frozen=True, slots=True)
class NativeBackend:
    """只有整套接口匹配时，才允许同一进程的曲线、日志和报告使用原生路径。"""

    metric_reader: type[MetricReader]
    log_prefix: Callable[[str, str, int, int], list[int] | None]
    log_counts: Callable[[list[str], str], list[int | None]]
    report_batch: Callable[[int, list[list[str]], list[bool], list[int]], ReportBatch | None]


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
        if (getattr(native, "API_VERSION", None) != 3 or not callable(reader)
                or not callable(getattr(reader, "feed", None))
                or not callable(getattr(reader, "add_sample", None))
                or not callable(getattr(reader, "take", None))
                or not callable(getattr(native, "log_prefix", None))
                or not callable(getattr(native, "log_counts", None))
                or not callable(getattr(native, "report_batch", None))):
            raise ImportError("原生计算接口版本不匹配")
        return NativeBackend(
            native.MetricReader, native.log_prefix, native.log_counts, native.report_batch,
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
    """实际执行曲线、日志和报告计算，避免冻结包仅能导入模块。"""
    backend = native_backend()
    if backend is None:
        return "python"
    parser = backend.metric_reader(0, [1], 4, 1024)
    consumed = parser.feed("1970_01_01_00_00_01,7\n")
    parser.add_sample(2.0, [8.0])
    sheet = backend.report_batch(1, [["t&", "7"]], [False, True], [0, 1])
    if (consumed != 1 or parser.take(True) != [[(1.0, 7.0), (2.0, 8.0)]]
            or sheet is None or '<c r="B2"><v>7</v></c>' not in sheet[0]
            or "t&amp;" not in sheet[1][0] or sheet[2:] != ((1, 0, 1, 1), True, True)
            or backend.log_counts(["A", "ß", "中→a\0A"], "a") != [1, None, 2]):
        raise RuntimeError("原生计算模块结果异常")
    return "rust"
