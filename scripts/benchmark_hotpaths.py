"""离线复现性能曲线、实时日志和 Windows 隔离启动，分开输出首轮、稳态和最慢样本。"""

from __future__ import annotations

import argparse
import csv
import hashlib
import importlib.util
import json
import math
import os
import platform
import statistics
import sys
import tempfile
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


def _wide_fixtures(directory: Path, count: int) -> None:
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
            mem.writerow([stamp, 8192, 4096.5 - row % 1000, *first, 205, *second, 15, 220])
            name = "窗口,预览" if row % 10000 == 0 else "org.example.app/.MainActivity"
            fps.writerow([stamp, name, 60 - row % 9, int(row % 137 == 0)])
            traffic.writerow([stamp, row * 2.5, row * 2, row * 0.5,
                              *first, "", "", "", *second, "", "", "", ""])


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


def _logs(app, rows, rounds) -> dict[str, object]:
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
            page._on_line(f"{row:05d} I/Render: 合成日志 " + "x" * 80 + tail, "I")
        page.show()
        page.activate()
        _wait(app, lambda: len(page._rendered_visible_entries) == rows)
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
    """用相同的短命令测量安装版转发开销，校验两个管道和非零退出码。不访问设备。"""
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
    prefix = [str(executable.resolve(strict=True)), "--adblab-native-launch"]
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
    parser.add_argument("case", choices=("metrics", "chart", "logs", "result", "launcher"))
    parser.add_argument("--app", type=Path, help="仅 launcher 使用，指定本机的 ADBLab.exe")
    parser.add_argument("--rows", type=int)
    parser.add_argument("--rounds", type=int, default=20)
    parser.add_argument("--wide-csv", action="store_true", help="使用双进程 MobilePerf 宽表")
    args = parser.parse_args()
    rows = args.rows if args.rows is not None else (50000 if args.case == "logs" else 7200)
    if args.rounds < 1 or rows < 1:
        parser.error("行数和轮次须为正整数")
    if args.wide_csv and args.case in ("logs", "launcher"):
        parser.error("--wide-csv 只用于 metrics、chart 和 result")
    if args.case == "logs" and rows not in (8000, 12000, 20000, 30000, 50000):
        parser.error("请选择日志缓存支持的行数")
    if args.case == "launcher":
        if (sys.platform != "win32" or not args.app or args.app.name.lower() != "adblab.exe"
                or not args.app.is_file() or args.rows is not None):
            parser.error("launcher 需在 Windows 指定 --app 指向已构建的 ADBLab.exe，不接受 --rows")
    elif args.app is not None:
        parser.error("--app 只用于 Windows 启动器")
    with tempfile.TemporaryDirectory() as folder, redirect_stdout(sys.stderr):
        os.environ.update(XDG_CONFIG_HOME=folder, LOCALAPPDATA=folder)
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        directory = Path(folder)
        if args.case not in ("logs", "launcher"):
            generator = _wide_fixtures if args.wide_csv else _fixtures
            generator(directory, rows)
        if args.case == "launcher":
            assert args.app is not None
            report = _launcher(args.app, args.rounds)
        elif args.case == "metrics":
            report = _metrics(directory, args.rounds)
        else:
            from PySide6.QtWidgets import QApplication

            app = QApplication([])
            if args.case == "logs":
                report = _logs(app, rows, args.rounds)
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
