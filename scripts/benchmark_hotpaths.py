"""离线复现性能曲线、Excel、目录、实时日志和 Windows 隔离启动，区分首轮与稳态。"""

from __future__ import annotations

import argparse
import csv
import gc
import hashlib
import importlib.util
import json
import math
import os
import platform
import random
import statistics
import sys
import tempfile
import zipfile
from contextlib import ExitStack, redirect_stdout
from datetime import datetime, timedelta
from pathlib import Path
from time import perf_counter, process_time, sleep
from types import SimpleNamespace


def _samples(values):
    ordered = sorted(values[1:])
    return {
        "first": round(values[0], 3),
        "p50": round(statistics.median(ordered), 3),
        "p95": round(ordered[math.ceil(len(ordered) * 0.95) - 1], 3),
        "max": round(ordered[-1], 3),
    }


def _peak_mib():
    """进程峰值包含解释器和数据准备，各场景应在独立进程下对照。"""
    if sys.platform == "win32":
        import psutil

        return psutil.Process().memory_info().peak_wset / 1024**2
    import resource

    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (
        1024**2 if sys.platform == "darwin" else 1024
    )


def _fixtures(directory: Path, count: int) -> None:
    """写四个来源，包含跨日、不同形状的曲线、兼容时间格式及短暂峰值。"""
    from services.perf_chart_data import _SOURCES

    start = datetime(2026, 7, 1, 23, 30)
    for filename, columns in _SOURCES.items():
        fmt = "%Y_%m_%d_%H_%M_%S" if filename == "fps.csv" else "%Y-%m-%d %H-%M-%S"
        with (directory / filename).open("w", encoding="utf-8", newline="") as output:
            output.write("datetime," + ",".join(columns.values()) + "\r\n")
            for row in range(count):
                stamp = (start + timedelta(seconds=row)).strftime(fmt)
                values = [str((row * (n + 3)) % 101 + (200 if row % 431 == 1 else 0))
                          for n in range(len(columns))]
                output.write(f"{stamp},{','.join(values)}\r\n")


def _wide_fixtures(
    directory: Path, count: int, quoted: str = "sparse", *, sampled_memory: bool = False,
) -> None:
    """按 MobilePerf 双进程表头生成独立样本，包含重复列、进程流量空值与偶发带逗号的窗口名。"""
    start = datetime(2026, 7, 1, 23, 30)
    with ExitStack() as stack:
        def writer(name, header):
            output = stack.enter_context((directory / name).open("w", encoding="utf-8", newline=""))
            result = csv.writer(output, lineterminator="\r\n")
            result.writerow(header)
            return result

        cpu = writer("cpuinfo.csv", ["datetime", "device_cpu_rate%", "user%", "system%", "idle%"]
                     + ["package", "pid", "pid_cpu%"] * 2 + ["total_pid_cpu%"])
        mem = writer("meminfo.csv", ["datatime", "total_ram(MB)", "free_ram(MB)"]
                     + ["package", "pid", "pid_pss(MB)"] * 2 + ["total_pss(MB)"])
        fps = writer("fps.csv", ["datetime", "activity window", "fps", "jank"])
        traffic = writer("traffic.csv", [
            "datetime", "device_total(KB)", "device_receive(KB)", "device_transport(KB)",
        ] + ["package", "pid", "pid_rx(KB)", "pid_tx(KB)", "pid_total(KB)"] * 2
                         + ["total_proc_traffic(kB)"])
        first, second = ("org.example.app", 101), ("org.example.app:worker", 102)
        for row in range(count):
            stamp = (start + timedelta(seconds=row)).strftime("%Y-%m-%d %H-%M-%S")
            load = 10.25 + row % 84
            cpu.writerow([stamp, load, load - 3, 3, 100 - load, *first, 4, *second, 2, 6])
            if not sampled_memory or row == 0 or (row + 1) % 10 == 0:
                mem.writerow([stamp, 8192, 4096.5 - row % 1000, *first, 205, *second, 15, 220])
            name = "org.example.app/.MainActivity"
            if quoted == "sparse" and row % 10000 == 0:
                name = "窗口,预览"
            elif quoted == "all" or (quoted == "adjacent" and row < 2):
                name = "window, title"
            fps.writerow([stamp, name, 60 - row % 9, int(row % 137 == 0)])
            traffic.writerow([stamp, row * 2.5, row * 2, row * 0.5,
                              *first, "", "", "", *second, "", "", "", ""])


def _report_fixtures(
    directory: Path, count: int, *, sampled_memory: bool = False, values: str = "integer",
) -> list[str]:
    """补齐线程数、PID 变更和两个进程的 PSS 明细，FPS、流量仍只供界面读取。"""
    from mobileperf.android.process_target import process_file_segment

    _wide_fixtures(directory, count, sampled_memory=sampled_memory)
    packages = ["org.example.app", "org.example.app:worker"]
    rng = random.Random(20261229)
    with ExitStack() as stack:
        def writer(name, header):
            output = stack.enter_context((directory / name).open("w", encoding="utf-8", newline=""))
            result = csv.writer(output)
            result.writerow(["datatime", *header])
            return result

        threads = writer("thread_num.csv", ["packagename", "pid", "thread_num"])
        pids = writer("pid_change.csv", ["package", "pid"] * 2)
        pss = [
            writer(f"pss_{process_file_segment(package)}.csv",
                   ["package", "pid", "pss", "java_heap", "native_heap", "system"])
            for package in packages
        ]
        start = datetime(2026, 7, 1, 23, 30)
        for row in range(count):
            stamp = (start + timedelta(seconds=row)).strftime("%Y-%m-%d %H-%M-%S")
            package = "进程\n跨行" if values == "multiline" and row == count - 1 else packages[0]
            last_formula = values == "formula" and row == count - 1
            threads.writerow([stamp, package, 101, "=2+2" if last_formula else 12 + row % 7])
            if row % 600 == 0:
                pids.writerow([stamp, packages[0], 101 + row // 600, packages[1], 102 + row // 600])
            for i, output in enumerate(pss):
                metrics: list[int | float | str] = [200 + row % 21, 100, 43, 57 + row % 21]
                if values in ("steady", "varied", "gaps"):
                    span = 32000 if values == "varied" else 64
                    a, b, c = (k + rng.randrange(span) for k in (100117, 44113, 58319))
                    metrics = [round(x / 1024, 2) for x in (a + b + c, a, b, c)]
                    if values == "gaps" and row % 2 == i:
                        metrics[1:3] = ["", 0]
                output.writerow([stamp, packages[i], 101 + i, *metrics])
    return packages


def _report(
    directory: Path, count: int, rounds: int, *, sampled_memory: bool = False,
    values: str = "integer",
) -> dict[str, object]:
    """完整测量从 Report 构造到最终发布。生成输入、校验归档和回收样本均在计时区间外。"""
    from mobileperf.android.report import Report

    packages = _report_fixtures(directory, count, sampled_memory=sampled_memory, values=values)
    times = []
    cpu_times = []
    charts = []
    sheet_hashes = []
    size = 0
    for turn in range(rounds + 1):
        gc.collect()
        cpu_start = process_time()
        start = perf_counter()
        Report(str(directory), packages)
        times.append(1000 * (perf_counter() - start))
        cpu_times.append(1000 * (process_time() - cpu_start))
        path, = directory.glob("summary_*.xlsx")
        if any(directory.glob(".summary-*")):
            raise RuntimeError("报告暂存目录未回收")
        size = path.stat().st_size
        current_sheets, current_charts = [], []
        with zipfile.ZipFile(path) as book:
            sheets = [n for n in book.namelist() if n.startswith("xl/worksheets/sheet")]
            if len(sheets) != 6 or book.testzip():
                raise RuntimeError("报告工作表数量或 ZIP 校验异常")
            for name in book.namelist():
                if name in sheets or name.startswith("xl/charts/chart"):
                    digest = hashlib.sha256()
                    with book.open(name) as source:
                        while chunk := source.read(1024 * 1024):
                            digest.update(chunk)
                    hashes = current_sheets if name in sheets else current_charts
                    hashes.append(digest.hexdigest())
            # 至少两条记录才生成趋势图。按采集节奏取样的内存表在第十轮才有第二条。
            memory_chart = count >= 10 if sampled_memory else count > 1
            if len(current_charts) != (4 if count > 1 else 0) + memory_chart + (count > 600):
                raise RuntimeError("趋势图数量异常")
        if turn and (sheet_hashes != current_sheets or charts != current_charts):
            raise RuntimeError("多轮报告内容不一致")
        sheet_hashes, charts = current_sheets, current_charts
        path.unlink()
    return {
        "report_ms": _samples(times) if rounds else {"first": round(times[0], 3)},
        "report_cpu_ms": _samples(cpu_times) if rounds else {"first": round(cpu_times[0], 3)},
        "report_values": values,
        "xlsx_mib": round(size / 1024**2, 2), "xlsx_bytes": size, "sampled_memory": sampled_memory,
        "charts_sha256": sorted(charts), "sheets_sha256": sheet_hashes,
    }


def _wait(app, ready, *, timeout=30):
    """处理真实队列并记录应用事件处理之间的最长间隔，包括同步槽执行。"""
    started = previous = perf_counter()
    gap = 0.0
    while True:
        app.processEvents()
        now = perf_counter()
        gap = max(gap, now - previous)
        if ready():
            return gap * 1000
        if now - started > timeout:
            raise TimeoutError("等待界面响应超时")
        previous = now
        sleep(0.001)


def _metrics(directory, rounds) -> dict[str, object]:
    from services.perf_chart_data import load_result_metrics

    times = []
    digest = None
    for _ in range(rounds + 1):
        start = perf_counter()
        metrics = load_result_metrics(str(directory))
        times.append(1000 * (perf_counter() - start))
        curves = {k: series.values for k, series in metrics.items()}
        current = hashlib.sha256(json.dumps(curves).encode()).hexdigest()
        if len(curves) != 8 or (digest and current != digest):
            raise RuntimeError("指标缺失或多轮数据不一致")
        digest = current
    return {"parse_ms": _samples(times), "curves_sha256": digest}


def _chart(app, directory, rounds) -> dict[str, object]:
    from gui.widgets.perf_chart_view import PerfChartView
    from services.perf_chart_data import load_result_metrics

    curves = {k: series.values for k, series in load_result_metrics(str(directory)).items()}
    view = PerfChartView()
    view.resize(1080, 640)
    view.show()
    app.processEvents()
    writes, paints = [], []
    try:
        for _ in range(rounds + 1):
            start = perf_counter()
            view.set_series(curves)
            writes.append(1000 * (perf_counter() - start))
            app.processEvents()
            if view.grab().isNull() or not view.has_data():
                raise RuntimeError("曲线未绘制")
            paints.append(1000 * (perf_counter() - start))
    finally:
        view.close()
    return {"set_series_ms": _samples(writes), "through_grab_ms": _samples(paints),
            "points": sum(map(len, curves.values()))}


def _result(app, directory, rounds) -> dict[str, object]:
    """覆盖结果线程、排队信号与曲线绘制，不包含设备采样、生成报告和目录发现。"""
    from PySide6.QtWidgets import QLabel, QWidget

    from gui.features.performance.result_tasks import PerformanceResultLoader
    from gui.widgets.perf_chart_view import PerfChartView
    from services.performance.results import PerformanceArtifacts

    class ResultHost(QWidget):
        """只替代目录发现和采集状态，保留真实工作线程、排队信号和图表。"""

        def __init__(self):
            super().__init__()
            self._run_controller = SimpleNamespace(_generation=1)
            self._closing = False
            self.chart_view = PerfChartView()
            self.chart_status = QLabel(self)

    frame = ResultHost()
    frame.chart_view.resize(1080, 640)
    frame.chart_view.show()
    loader = PerformanceResultLoader(frame)
    query = SimpleNamespace(discover=lambda: PerformanceArtifacts(result_dir=str(directory)))
    app.processEvents()
    totals, gaps, cpu = [], [], []
    try:
        for _ in range(rounds + 1):
            cpu_start = process_time()
            start = perf_counter()
            loader.submit(query, present_result=False)
            gaps.append(_wait(app, lambda: not loader._workers, timeout=120))
            if (frame.chart_status.text() or not frame.chart_view.has_data()
                    or frame.chart_view.grab().isNull()):
                raise RuntimeError("后台加载或绘制失败")
            totals.append(1000 * (perf_counter() - start))
            cpu.append(1000 * (process_time() - cpu_start))
    finally:
        loader.request_stop()
        if loader._workers:
            _wait(app, lambda: not loader._workers)
        frame.chart_view.close()
        frame.close()
    return {"submit_to_grab_ms": _samples(totals), "event_gap_ms": _samples(gaps),
            "submit_cpu_ms": _samples(cpu)}


def _task_search(rows: int, rounds: int) -> dict[str, object]:
    """同一正文只改变特殊字符分布，单独计时完整查找，不把构造输入和校验算入。"""
    from services.tasks.result_search import find_result

    cases = {"ascii": ("ok", ()), "mixed": ("中文", ()),
             "adjacent": ("中文", (4096, 135168)), "apart": ("中文", (4096, 266240))}
    results = {}
    for name, (token, positions) in cases.items():
        row = f"12-30 09:10:11.123 444 5432 I Life: Device.current battery state ok {token}\n"
        text = row.ljust(128, ".") * rows + "Signal"
        for pos in positions:
            text = text[:pos] + "K" + text[pos + 1:]
        times = []
        for _ in range(rounds + 1):
            start = perf_counter()
            match = find_result(text, "signal", 0)
            times.append(1000 * (perf_counter() - start))
            assert match and match.span() == (128 * rows, len(text)) and match.group() == "Signal"
        results[name] = _samples(times)
    return {"body_chars": len(text), "find_ms": results}


def _logs(app, rows, rounds, mix="plain") -> dict[str, object]:
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    from gui.features.logcat import LiveLogcatPage

    page = LiveLogcatPage(device_ip="synthetic")
    page.set_workspace_embedded(True)
    page.set_logcat_max_lines(rows)
    page.resize(1080, 640)
    first, steps, f3_steps, gaps, cpu = [], [], [], [], []
    try:
        for row in range(rows):
            # 只在尾部密集命中，反复跨行前进与回绕，覆盖非 ASCII 偏移。
            tail = " 目标 target" if row >= rows - 32 else ""
            marker = "x"
            if mix == "dense" or (mix == "fold" and row % 401 == 0):
                marker = "ß"
            elif mix == "arrow" and row % 401 == 0:
                marker = "→"
            page._on_line(f"{row:05d} I/Render: 合成日志 " + marker + "x" * 79 + tail, "I")
        page.show()
        page.activate()
        _wait(app, lambda: page._rendered_count == rows)
        field = page.keyword_input
        field.setFocus()
        for turn in range(rounds + 1):
            cpu_start = process_time()
            start = perf_counter()
            field.setText("target" if turn % 2 == 0 else "目标")
            initial = perf_counter() - start
            gap = _wait(app, lambda: not page.search.indexing)
            first.append(1000 * (perf_counter() - start))
            cpu.append(1000 * (process_time() - cpu_start))
            gaps.append(max(1000 * initial, gap))
            if page.search.total != 32 or page.output.textCursor().blockNumber() != rows - 32:
                raise RuntimeError("未正确定位首条日志")
            for key, samples in ((Qt.Key.Key_Return, steps), (Qt.Key.Key_F3, f3_steps)):
                for n in range(32):
                    start = perf_counter()
                    QTest.keyClick(field, key)
                    elapsed = 1000 * (perf_counter() - start)
                    if turn or not n:
                        samples.append(elapsed)
                    if page.output.textCursor().blockNumber() != rows - 32 + (n + 1) % 32:
                        raise RuntimeError(f"查找跳转错位（{key.name}）")
                    app.processEvents()
    finally:
        page.close()
        app.processEvents()
    return {"first_hit_ms": _samples(first), "next_hit_ms": _samples(steps),
            "f3_ms": _samples(f3_steps), "first_hit_cpu_ms": _samples(cpu),
            "event_gap_ms": _samples(gaps)}


def _launcher(executable: Path, rounds: int) -> dict[str, object]:
    """仅测本机受信构建。先按冻结入口准入，安装版在整组测量中持有共享读锁。"""
    import stat

    from core.installer_update_process import check_plain_path
    from core.windows_installation import InstallationUnavailable, acquire_installation_guard
    from utils.app_metadata import APP_NAME, APP_RELEASE_TAG

    executable = executable.absolute()
    if sys.platform != "win32" or executable.drive.startswith("\\\\"):
        raise argparse.ArgumentTypeError("launcher 需要本机 Windows 构建")
    portable_name = f"{APP_NAME}-win-x64-{APP_RELEASE_TAG}.exe"
    try:
        # 先核对原路径，不能用 resolve 隐藏入口或父目录的重解析点。
        check_plain_path(executable)
        if not executable.stat().st_size:
            raise ValueError("空入口")
        guard = acquire_installation_guard(executable)
        if guard is None:
            # 无安装控制文件时只接受当前版本的发布布局，来源须由操作者确认。
            internal = (executable.parent / "_internal").lstat()
            if (
                executable.name.casefold() != portable_name.casefold()
                or not stat.S_ISDIR(internal.st_mode)
                or getattr(internal, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            ):
                raise ValueError("便携入口与发布布局不符")
    except InstallationUnavailable as error:
        raise argparse.ArgumentTypeError(str(error)) from error
    except (OSError, ValueError) as error:
        raise argparse.ArgumentTypeError(
            f"请指定有效安装版 ADBLab.exe 或受信便携目录中的 {portable_name}"
        ) from error
    try:
        report = _launcher_samples(executable, rounds)
        report["launcher_target"] = "installed" if guard is not None else "portable"
        return report
    finally:
        if guard is not None:
            guard.close()


def _launcher_samples(executable: Path, rounds: int) -> dict[str, object]:
    """用相同的短命令测量转发开销，校验两个管道和非零退出码。不访问设备。"""
    import subprocess
    from unittest.mock import patch

    from core import native_process

    # Windows 的 venv 启动器还会派生一个进程。两条路径都直接使用同一基础解释器。
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    command = [
        getattr(sys, "_base_executable", None) or sys.executable, "-I", "-S", "-c",
        "import sys; sys.stdout.write('ok'); sys.stderr.write('err'); sys.exit(7)",
    ]
    direct, isolated = [], []
    # 本脚本运行在源码解释器内。仅指定受测的冻结入口，事件、属主及清理均用真实实现。
    prefix = [str(executable), "--adblab-native-launch"]
    with patch.object(native_process, "_launcher_prefix", return_value=prefix):
        for i in range(rounds + 1):
            for via_launcher in (i % 2 == 0, i % 2 != 0):
                start = perf_counter()
                if via_launcher:
                    with native_process.NativeProcess(
                        command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE, creationflags=flags,
                    ) as process:
                        out, err = process.communicate(timeout=15)
                        code = process.returncode
                else:
                    result = native_process.run_native(
                        command, stdin=subprocess.DEVNULL, capture_output=True,
                        creationflags=flags, timeout=15,
                    )
                    out, err, code = result.stdout, result.stderr, result.returncode
                (isolated if via_launcher else direct).append(1000 * (perf_counter() - start))
                if (out, err, code) != (b"ok", b"err", 7):
                    raise RuntimeError("启动器未保留标准流或退出码")
    difference = [a - b for a, b in zip(isolated, direct, strict=True)]
    return {"direct_ms": _samples(direct), "isolated_ms": _samples(isolated),
            "paired_difference_ms": _samples(difference)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    replays = ("android-replay", "ios-replay")
    live = ("directory", "android-intake", "ios-filter", "log-filter", *replays)
    cases = ("metrics", "chart", "logs", "task-search", "result", "report", "launcher", *live)
    parser.add_argument("case", choices=cases)
    parser.add_argument("--app", type=Path,
                        help="仅 launcher 使用，指定受信安装版或当前版本 Windows 便携版入口")
    parser.add_argument("--rows", type=int)
    parser.add_argument("--rounds", type=int, default=20)
    parser.add_argument("--wide-csv", action="store_true", help="使用双进程 MobilePerf 宽表")
    parser.add_argument("--sampled-memory", action="store_true",
                        help="report 按首轮和每十轮一次生成整机内存记录")
    parser.add_argument("--report-values", choices=(
        "integer", "steady", "varied", "gaps", "multiline", "formula",
    ), help="报告样本使用整数、低波动小数、高变化小数、交错缺样、跨行或末行公式")
    parser.add_argument("--quoted-windows", choices=("none", "sparse", "adjacent", "all"),
                        help="宽表中带逗号的 FPS 窗口名分布")
    parser.add_argument("--log-mix", choices=("plain", "arrow", "fold", "dense"),
                        help="普通日志、每 401 行含箭头或 ß、每行含 ß")
    parser.add_argument("--pattern", choices=("same", "last", "mixed", "wrap"),
                        help="log-filter 保留全量、去尾、交错或换行交错")
    parser.add_argument("--reverse", action="store_true", help="log-filter 先恢复再筛选")
    parser.add_argument("--rate", type=int, help="日志回放每秒行数，默认 20000，0 为突发")
    parser.add_argument("--render", action="store_true", help="日志回放计入首屏和文档绘制")
    parser.add_argument("--ios-sample", choices=("short", "long", "short-legacy", "long-legacy"),
                        help="iOS 回放短行或长行，legacy 使用旧式设备标识")
    parser.add_argument("--keyword-case", choices=("short", "long", "ascii", "mixed", "fold"),
                        help="安卓采集时查找 render，覆盖中文短行、中文长行、英文、混合及全批折叠")
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument(
        "--order", choices=("unique", "repeated", "mixed", "size", "size-all", "type"),
        help="目录按时间、大小或类型重排，size-all 保留全选",
    )
    actions.add_argument("--directory-filter", action="store_true",
                         help="在已就绪的目录页依次筛选、换词、清空")
    actions.add_argument("--from-rows", type=int,
                         help="从指定行数的目录用路径栏回车往返到 --rows，按方向分别统计")
    parser.add_argument("--every", type=int, choices=(2, 100), help="ios-filter 每 N 行命中一次")
    args = parser.parse_args()
    default_rows = 50000 if args.case in ("logs", *live) else 7200
    if args.case == "ios-replay":
        default_rows = 8000
    if args.case == "task-search":
        default_rows = 32768
    if (args.pattern or args.reverse) and args.case != "log-filter":
        parser.error("--pattern 和 --reverse 只用于 log-filter")
    rows = args.rows if args.rows is not None else default_rows
    if args.rounds < (0 if args.case == "report" else 1) or rows < 1:
        parser.error("行数和轮次须为正整数，仅 report 支持 --rounds 0 单次压力测量")
    if args.case == "task-search" and rows * 128 <= 266240:
        parser.error("task-search 至少需要 2081 行以覆盖分块接缝")
    if args.wide_csv and args.case not in ("metrics", "chart", "result"):
        parser.error("--wide-csv 只用于 metrics、chart 和 result")
    if args.quoted_windows and not args.wide_csv:
        parser.error("--quoted-windows 需要 --wide-csv")
    if args.sampled_memory and args.case != "report":
        parser.error("--sampled-memory 只用于 report")
    if args.report_values and args.case != "report":
        parser.error("--report-values 只用于 report")
    if args.log_mix and args.case != "logs":
        parser.error("--log-mix 只用于 logs")
    if args.every is not None and args.case != "ios-filter":
        parser.error("--every 只用于 ios-filter")
    if args.ios_sample and args.case != "ios-replay":
        parser.error("--ios-sample 只用于 ios-replay")
    if args.render and args.case not in replays:
        parser.error("--render 只用于 android-replay 和 ios-replay")
    if args.keyword_case and args.case not in ("android-intake", "android-replay"):
        parser.error("--keyword-case 只用于 android-intake 和 android-replay")
    if args.order and args.case != "directory":
        parser.error("--order 只用于 directory")
    if args.directory_filter and (args.case != "directory" or rows < 3):
        parser.error("--directory-filter 只用于至少 3 项的 directory")
    if args.from_rows is not None and (args.case != "directory" or args.from_rows < 1):
        parser.error("--from-rows 只用于 directory，起始行数必须为正整数")
    if args.rate is not None and (args.case not in replays or args.rate < 0
                                  or 0 < args.rate < rows / 25):
        parser.error("--rate 只用于 android-replay 和 ios-replay，定速回放须能在 25 秒内送完一轮")
    if args.case in ("logs", *live[1:]) and rows not in (8000, 12000, 20000, 30000, 50000):
        parser.error("请选择日志缓存支持的行数")
    if args.case == "launcher":
        if sys.platform != "win32" or not args.app or args.rows is not None:
            parser.error("launcher 需在 Windows 指定 --app，不接受 --rows")
    elif args.app is not None:
        parser.error("--app 只用于 Windows 启动器")
    with tempfile.TemporaryDirectory() as folder, redirect_stdout(sys.stderr):
        os.environ.update(XDG_CONFIG_HOME=folder, LOCALAPPDATA=folder)
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        directory = Path(folder)
        if args.wide_csv:
            _wide_fixtures(directory, rows, args.quoted_windows or "sparse")
        elif args.case in ("metrics", "result", "chart"):
            _fixtures(directory, rows)
        if args.case == "launcher":
            assert args.app is not None
            try:
                report = _launcher(args.app, args.rounds)
            except argparse.ArgumentTypeError as error:
                parser.error(str(error))
        elif args.case == "task-search":
            report = _task_search(rows, args.rounds)
        elif args.case == "metrics":
            report = _metrics(directory, args.rounds)
        elif args.case == "report":
            os.environ.pop("MOBILEPERF_LOG_DIR", None)
            report = _report(directory, rows, args.rounds, sampled_memory=args.sampled_memory,
                             values=args.report_values or "integer")
        else:
            from PySide6.QtWidgets import QApplication

            app = QApplication([])
            if args.case in live:
                from scripts import benchmark_live_views as views

                if args.case == "directory":
                    if max(rows, args.from_rows or 0) > views.max_directory_rows():
                        parser.error("目录回放超过协议容量")
                    if args.directory_filter:
                        report = views.directory_filter(app, rows, args.rounds)
                    elif args.order:
                        report = views.directory_order(app, rows, args.rounds, args.order)
                    else:
                        report = views.directory(app, rows, args.rounds, from_rows=args.from_rows)
                elif args.case == "log-filter":
                    report = views.log_filter(
                        app, rows, args.rounds, args.pattern or "mixed", args.reverse,
                    )
                elif args.case in replays:
                    rate = 20000 if args.rate is None else args.rate
                    if args.case == "ios-replay":
                        report = views.ios_replay(
                            app, rows, args.rounds, rate, render=args.render,
                            sample=args.ios_sample or "short",
                        )
                    else:
                        report = views.android_replay(
                            app, rows, args.rounds, rate, render=args.render,
                            keyword_case=args.keyword_case,
                        )
                elif args.case == "android-intake":
                    report = views.android_intake(app, rows, args.rounds, args.keyword_case)
                else:
                    report = views.ios_filter(app, rows, args.rounds, args.every or 100)
                if args.keyword_case:
                    report["keyword_case"] = args.keyword_case
            elif args.case == "logs":
                report = _logs(app, rows, args.rounds, args.log_mix or "plain")
                report["log_mix"] = args.log_mix or "plain"
            elif args.case == "result":
                report = _result(app, directory, args.rounds)
            else:
                report = _chart(app, directory, args.rounds)
            report["qt_platform"] = app.platformName()
        if args.case != "launcher":
            # 支持将本脚本复制进引入 Rust 前的源码副本，保持前后测量口径相同。
            report["rows"] = rows
            if args.wide_csv:
                report["wide_csv"] = True
                report["quoted_windows"] = args.quoted_windows or "sparse"
            if importlib.util.find_spec("core.native_backend") is None:
                report["backend"] = "python"
            else:
                from core.native_backend import native_backend

                report["backend"] = "rust" if native_backend() else "python"
    print(json.dumps({"case": args.case, "rounds": args.rounds,
                      "host": platform.system(), "arch": platform.machine(),
                      "python": platform.python_version(), "peak_mib": round(_peak_mib(), 1),
                      **report}))


if __name__ == "__main__":
    main()
