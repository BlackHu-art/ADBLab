"""加载与当前应用匹配的 Rust 计算模块，缺失或不完整时在业务开始前明确报错。"""

from __future__ import annotations

import os
import sys
import sysconfig
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache
from importlib.machinery import EXTENSION_SUFFIXES
from importlib.util import find_spec
from pathlib import Path
from sys import modules
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from _adblab_native import (
        DeviceListing,
        DirectorySnapshot,
        InstalledApps,
        IOSLogDecoder,
        LogRecord,
        LogStore,
        MetricReader,
        PackageSnapshot,
        ReportReader,
        ResultQuery,
        SampleMetrics,
    )


@dataclass(frozen=True, slots=True)
class NativeBackend:
    """整套接口匹配后才启用原生路径，避免同一进程使用不兼容的计算结果。"""

    metric_reader: type[MetricReader]
    devices: type[DeviceListing]
    samples: type[SampleMetrics]
    installed_apps: type[InstalledApps]
    package_snapshot: type[PackageSnapshot]
    reduce_extrema: Callable[[list[tuple[float, float]], int], list[tuple[float, float]]]
    log_store: type[LogStore]
    ios_decoder: type[IOSLogDecoder]
    android_levels: Callable[[list[str]], list[str]]
    report_reader: type[ReportReader]
    directory_snapshot: type[DirectorySnapshot]
    directory_modified_key: Callable[[str], tuple[int, list[int], str]]
    directory_size_label: Callable[[float], str]
    directory_extension: Callable[[str], str]
    android_batch: Callable[
        [list[tuple[int, str]], int, list[int] | None, int], tuple[list[LogRecord], int | None],
    ]
    result_query: type[ResultQuery]
    result_selection: Callable[[str, str], tuple[int, int]]


API_VERSION = 16


class NativeLoadError(RuntimeError):
    """加载扩展或核对接口失败，主窗口可在业务启动前给出恢复提示。"""


class NativeModeError(ValueError):
    """启动环境保留了失效的后端选择。"""


@lru_cache(maxsize=1)
def native_backend() -> NativeBackend:
    """共用进程内已核对的扩展。纯命令行帮助与外部工具启动器不依赖计算模块。"""
    return _resolve(os.environ.get("ADBLAB_NATIVE_BACKEND", "auto").strip().lower())


def _resolve(mode: str, *, module_root: Path | None = None) -> NativeBackend:
    if mode not in ("auto", "rust"):
        raise NativeModeError(
            "请移除 ADBLAB_NATIVE_BACKEND 环境变量后重新启动。当前版本需要 Rust 扩展。"
        )
    detail = "找不到扩展，或其架构、动态库与当前环境不兼容"
    try:
        bundle = getattr(sys, "_MEIPASS", None)
        root = Path(bundle or module_root or sysconfig.get_path("platlib")).resolve()
        if not bundle:
            spec = find_spec("_adblab_native")
            if spec is None or not spec.origin:
                raise ImportError(detail)
            if Path(spec.origin).resolve() != root / "_adblab_native" / "__init__.py":
                detail = "扩展不属于当前解释器，请检查项目目录及 PYTHONPATH"
                raise ImportError(detail)
        import _adblab_native as native

        version = getattr(native, "API_VERSION", None)
        if version != API_VERSION:
            detail = (
                f"已安装 API {version}" if isinstance(version, int) else "无法识别已安装的接口版本"
            )
            raise ImportError(detail)
        detail = "已安装的扩展不完整或来自旧构建"
        if not getattr(native, "BUILD_ID", None):
            raise ImportError("原生计算模块缺少构建标识")
        # PyInstaller 可从归档导入包入口，实际动态库仍必须属于当前应用或指定解释器。
        binary = modules.get("_adblab_native._adblab_native")
        location = getattr(binary, "__file__", None)
        path = Path(location).resolve() if location else None
        if (
            not path or not path.name.endswith(tuple(EXTENSION_SUFFIXES))
            or (not path.is_relative_to(root) if bundle else path.parent != root / "_adblab_native")
        ):
            detail = "动态库不属于当前应用包" if bundle else "动态库不属于当前解释器"
            raise ImportError(detail)
        for name in (
            "DeviceListing", "MetricReader", "SampleMetrics", "InstalledApps",
            "PackageSnapshot", "reduce_extrema", "LogStore", "LogSnapshot",
            "IOSLogDecoder", "ResultQuery", "DeviceBaseline", "UidBaseline",
            "android_batch", "android_levels", "result_selection",
            "ReportReader", "DirectorySnapshot", "directory_modified_key",
            "directory_extension", "directory_size_label",
        ):
            if not callable(getattr(native, name, None)):
                raise ImportError(f"原生计算接口缺少 {name}")
        for name in (
            "parse", "from_entries", "count", "folder_count", "links", "same_snapshot",
            "with_parent", "rows", "names", "names_at", "positions", "filtered_indices",
            "permuted", "ordered",
        ):
            if not callable(getattr(native.DirectorySnapshot, name, None)):
                raise ImportError(f"原生计算接口缺少 DirectorySnapshot.{name}")
        for component, methods in (
            (native.DeviceListing, (
                "parse", "online", "topology", "rows", "ports", "connection", "overview", "wm_size",
            )),
            (native.IOSLogDecoder, ("header", "feed")),
            (native.LogStore, (
                "__len__", "__getitem__", "limit", "records", "visible_count", "visible_id",
                "position", "append", "clear", "resize", "discard_from", "filter", "set_query",
                "indexing", "total", "index_block", "select", "occurrence", "span", "hit_rows",
                "highlights", "export_snapshot", "levels", "char_count", "display", "sync_display",
                "display_text",
            )),
            (native.ReportReader, ("feed", "is_number", "summary")),
            (native.InstalledApps, ("scan", "finish", "names", "paths", "receipt")),
            (native.PackageSnapshot, (
                "parse", "sections", "is_permission_name", "focus", "badging",
            )),
            (native.SampleMetrics, (
                "top_sample", "device_meminfo", "process_meminfo", "uid_traffic", "device_traffic",
                "process_rows", "process_candidates", "gfxinfo_frames", "cpu", "memory",
                "frame_batch", "memory_sample",
                "status", "frames", "legacy_fps", "device_step", "uid_step",
            )),
            (native.LogSnapshot, ("count", "lines")),
            (native.ResultQuery, ("scan",)),
        ):
            for name in methods:
                if not callable(getattr(component, name, None)):
                    raise ImportError(f"原生计算接口缺少 {component.__name__}.{name}")
        for field in (
            "status", "package", "user", "label", "path", "metadata", "version_word", "code",
            "min_sdk", "target_sdk", "installed", "uid", "user_present", "permissions",
        ):
            if getattr(native.PackageSnapshot, field, None) is None:
                raise ImportError(f"原生计算接口缺少 PackageSnapshot.{field}")
        for name in ("feed", "missing_time", "summary", "add_sample", "take"):
            if not callable(getattr(native.MetricReader, name, None)):
                raise ImportError(f"原生计算接口缺少 MetricReader.{name}")
    except (ImportError, OSError) as exc:
        action = (
            "请重新安装与本机架构匹配的完整应用"
            if getattr(sys, "frozen", False)
            else "请在项目根目录用当前解释器重新安装扩展，运行\n"
            "python scripts/build_native.py --build --install --verify"
        )
        message = f"无法加载 Rust 计算模块 API {API_VERSION}。{detail}。{action}"
        raise NativeLoadError(message) from exc
    return NativeBackend(
        native.MetricReader, native.DeviceListing, native.SampleMetrics,
        native.InstalledApps, native.PackageSnapshot,
        native.reduce_extrema,
        native.LogStore, native.IOSLogDecoder, native.android_levels,
        native.ReportReader, native.DirectorySnapshot,
        native.directory_modified_key, native.directory_size_label, native.directory_extension,
        native.android_batch, native.ResultQuery, native.result_selection,
    )


def check_backend(*, module_root: Path | None = None) -> str:
    """实际执行曲线、日志、报告、目录和正文查找，避免冻结包仅能导入模块。"""
    # 只有独立构建探针传入隔离安装目录。业务进程始终核对自身解释器或冻结包。
    backend = native_backend() if module_root is None else _resolve("rust", module_root=module_root)
    parser = backend.metric_reader(None, ["fps"], 4, 1024)
    parser.feed('datatime,window,fps\r\n1970-01-01 00-00-01.000,"first\r')
    consumed = parser.feed('\nsecond","7"', eof=True)
    parser.add_sample(2.0, [8.0])
    listing = backend.devices.parse("List of devices attached\nsample\tdevice transport_id:1")
    if listing is None or listing.topology() != [("sample", "transport_id:1")]:
        raise NativeLoadError("原生设备清单自检失败")
    candidates = backend.samples.process_rows(
        "PID USER COMMAND\n1 shell cat app\n2 u0_a1 app -v", ["app"]
    )
    if candidates != [("u0_a1", 2, 0, "", "app")]:
        raise RuntimeError("原生进程表解析异常")
    if backend.samples.process_candidates(
        "PID USER COMMAND\n2 u0_a1 app -v\n2 u10_a1 other", ["app"]
    ) != (candidates, [2]):
        raise RuntimeError("原生进程身份冲突检查异常")
    if (backend.samples.top_sample("PID CPU% NAME\n1 5 app\n1 6 other", ["app"], 34)[3]
            != [("", "", "")]
            or backend.samples.device_meminfo("1024K: app (pid 1)", ["app"])[2] != 1.
            or backend.samples.process_meminfo("TOTAL 512", "app")[3][0] != 0.5):
        raise RuntimeError("原生 CPU 或内存采样归属异常")
    state, _ = backend.samples.device_step("wlan0: 4 0 0 0 0 0 0 0 5")
    uid = backend.samples.uid_step("2 lo 0x0 10 1 1 0 2 0", "10")
    if (backend.samples.device_step("wlan0: 5 0 0 0 0 0 0 0 7", state)[1] != [3, 1, 2]
            or uid is None or uid[1] != [0] * 9):
        raise RuntimeError("原生流量增量异常")
    device = backend.samples.device_traffic("wlan0: 5 0 0 0 0 0 0 0 7")
    if (backend.samples.uid_traffic("2 lo 0x0 10 1 1 0 2 0", "10")
            != (True, [1, 0, 2, 0, 3, 0, 3])
            or device[1] != [("wlan0", (5, 7))]):
        raise RuntimeError("原生流量快照异常")
    if (backend.installed_apps.receipt("clear", "Success", "Failed") != "failed"
            or backend.installed_apps.names("package:android") != ["android"]
            or backend.installed_apps.paths("package:/demo/base.apk") != ["/demo/base.apk"]):
        raise RuntimeError("原生应用回执或包名解析异常")
    if (backend.installed_apps.scan("package:/data/app/foo=a.b").finish("a.b")
            != [("B", "a.b", "Disabled", "User")]
            or backend.package_snapshot.focus("mCurrentFocus=a.b/.M")[1] != "a.b"
            or backend.package_snapshot.focus(
                "mCurrentFocus=Window{a u0 a.b/.M}", window_only=True,
            ) != (6, "a.b/.M")
            or backend.package_snapshot.badging("package: name='a.b'")[0][0] != "a.b"):
        raise RuntimeError("原生应用清单或前台识别异常")
    response = (
        "begin\nPackage [org.demo] (a):\n  versionCode=7\n  User 10:\n"
        "    runtime permissions:\n      demo.CAMERA: granted=false\nend\nbegin\ntruncated"
    )
    [(index, body)] = backend.package_snapshot.sections(response, [("begin", "end")])
    package = backend.package_snapshot.parse(body, "org.demo", "10", True)
    if (index != 0 or package.status != "active" or package.code != "7"
            or package.permissions != ([], [], [("demo.CAMERA", False)])):
        raise RuntimeError("原生应用快照或权限归属异常")
    if backend.samples.gfxinfo_frames(
        "Window: app/.Main\n---PROFILEDATA---\nFlags,IntendedVsync,Vsync,FrameCompleted\n"
        "0,1000000000,1001000000,1015000000\n---PROFILEDATA---", "app/.Main"
    ) != [[1.0, 1.001, 1.015]]:
        raise RuntimeError("原生窗口帧时间解析异常")
    # 小上限下越过多次归并，确认加载的扩展使用原始样本区间。
    if (backend.samples.status("Pid: 1\nFDSize: 0") != (True, 1, 0, None)
            or backend.samples.memory_sample("1024K: app (pid 01)", ["app"], [1])[1:]
            != (["app", "01", "1.0"], 1., [1], None, [])
            or backend.samples.frame_batch("1 1020000000 3", None, 1., False, True, .166)
            != ("sample", 1.02, 1, 50, 0)
            or backend.samples.frames([1., 1.5], 0.1) != (2, 1)
            or backend.samples.memory(["128", "384"], 0) != ([0.12, 0.38], 0.5)):
        raise RuntimeError("原生采样指标计算异常")
    history = backend.metric_reader(0, [1], 8, 1024)
    history_rows = history.feed("".join(f"{i},{i}\n" for i in range(48)))
    sheet = backend.report_reader(["value"], (10, 2, 32, 32), 1)
    sheet.feed("time,value\r\n")
    batches = sheet.feed('t&,7\r\n"t,2",=1+2', eof=True)
    raw = b"ADBLAB_LIST_V1\0a\0lrwxrwxrwx|7|2026-01-01 01:02:03 +0000\n\0b\n\0"
    listing = backend.directory_snapshot.parse(raw)
    view = listing.with_parent(True).ordered("size", True)
    if (listing.links() != [("a", "b")] or listing.count() != 1
            or listing.rows(0, 1) != [("a", "Link", "7.0 B", "2026-01-01 01:02:03", 7, False, True)]
            or view.names() != ["..", "a"] or view.filtered_indices("z") != [0]
            or view.permuted([1, 0]).names_at([0]) != ["a"]
            or backend.directory_extension("a.ß") != "SS"
            or backend.directory_size_label(1280) != "1.2 KB"
            or backend.directory_modified_key("Feb 29 1:02")[0] != 1):
        raise RuntimeError("原生目录计算模块结果异常")
    header = "12-07 10:00:00.123  18  19 E Test"
    lines, first = backend.android_batch([(0, header), (0, "other")], 0, None, 4300)
    usb = "Dec 7 10:00:00 Demo[7] <Info>: "
    usb_rows = backend.ios_decoder("a" * 24).feed(
        [(0, usb + "A" * 24), (0, "Exiting...")], 0, "Demo", False,
    )
    if usb_rows != ([(usb + "[UDID]", "I", 7)], ["Demo"], True, (1, "exit")):
        raise RuntimeError("原生 USB 日志头或脱敏异常")
    logs = backend.log_store(3)
    logs.append([("ß", "W", 18), ("中→s\0S", "E", 19), ("", "I", 20)], ())
    logs.set_query("s")
    logs.index_block(3, 100)
    snapshot = logs.export_snapshot()
    logs.sync_display(0, 0, 0, 3)
    query = backend.result_query("kE")
    if (consumed != 1 or parser.summary() != (True, [True], 1.0)
            or parser.take(True, 1.0) != [[(0.0, 7.0), (1.0, 8.0)]]
            or backend.reduce_extrema([(i, 4) for i in range(18)], 8)
            != [(i, 4) for i in (0, 1, 7, 13, 17)]
            or history_rows != 48
            or history.take(True) != [[(i, i) for i in (0, 1, 20, 21, 40, 41, 46, 47)]]
            or lines != [(header, "E", 18), ("other", "U", 0)] or first != 0
            or backend.android_levels(["I/Test: ok", "无头"]) != ["I", "U"]
            or query.scan("中🔋\0K", 0) is not None or query.scan("Error", 4) != (3, 5)
            or backend.result_selection("中🔋\r\n", "K") != (4, 5)
            or len(batches) != 1 or batches[0][3] != 2
            or b'<c r="B2"><v>7</v></c>' not in batches[0][0] or b'<f>1+2</f>' not in batches[0][0]
            or b"t&amp;" not in batches[0][1][0]
            or sheet.summary()[5:] != ((0, 0, 2, 1), True, True, 1)
            or logs.total() != 3 or logs.select(2) != (1, 0) or logs.span(1, 1) != (4, 5)
            or logs.levels(1, 2) != "EI"
            or logs.display_text(0, 3) != "ß\n中→s\0S\n"
            or snapshot.count() != 2 or snapshot.lines(0, 2) != ["ß", "中→s\0S"]):
        raise RuntimeError("原生计算模块结果异常")
    return "rust"
