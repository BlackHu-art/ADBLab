"""保护性能采集的目标身份、报告发布与采样写入失败边界。"""

import builtins
import csv
import errno
import io
import json
import xml.etree.ElementTree as ET
import zipfile
from concurrent.futures import CancelledError
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import main
from mobileperf.android import cpu_top, startup
from mobileperf.android.globaldata import RuntimeData
from mobileperf.android.report import Report
from mobileperf.extlib.xlsxwriter import workbook
from services.mobileperf_runner import MobilePerfRunConfig, PerformanceResultQuery


@pytest.fixture(autouse=True)
def _end_runtime():
    yield
    RuntimeData.end_run()


def _write_cpu_csv(directory):
    (directory / "cpuinfo.csv").write_text(
        "datetime,package,pid_cpu%\n"
        "2026-09-29 10:00:00,com.example.app,10\n"
        "2026-09-29 10:00:01,com.example.app,11\n", encoding="utf-8",
    )


def _fail_second_zip_member(monkeypatch):
    class FullDisk(zipfile.ZipFile):
        def open(self, name, mode="r", *args, **kwargs):
            if mode == "w" and len(self.namelist()) == 1:
                raise OSError(errno.ENOSPC, "synthetic full disk")
            return super().open(name, mode, *args, **kwargs)

    monkeypatch.setattr(workbook, "ZipFile", FullDisk)


def test_report_failure_preserves_existing_report_and_removes_incomplete_output(
    monkeypatch, tmp_path,
):
    from mobileperf.android import report

    _write_cpu_csv(tmp_path)
    monkeypatch.setattr(report.TimeUtils, "getCurrentTimeUnderline", lambda: "same-second")
    existing = tmp_path / "summary_same-second.xlsx"
    existing.write_bytes(b"previous complete report")
    _fail_second_zip_member(monkeypatch)

    with pytest.raises(OSError):
        Report(str(tmp_path), ["com.example.app"])

    assert existing.read_bytes() == b"previous complete report"
    assert sorted(path.name for path in tmp_path.iterdir()) == [
        "cpuinfo.csv", "summary_same-second.xlsx",
    ]


def test_report_success_publishes_complete_workbook(tmp_path):
    _write_cpu_csv(tmp_path)

    Report(str(tmp_path), ["com.example.app"])

    reports = list(tmp_path.glob("summary_*.xlsx"))
    assert len(reports) == 1
    with zipfile.ZipFile(reports[0]) as archive:
        assert archive.testzip() is None
        assert {"[Content_Types].xml", "xl/workbook.xml"} <= set(archive.namelist())
    assert len(list(tmp_path.iterdir())) == 2


def test_direct_excel_uses_native_rows_and_releases_temporary_files(tmp_path, monkeypatch):
    import tempfile

    from mobileperf.android.excel import Excel

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    _write_cpu_csv(tmp_path)
    target = tmp_path / "example.xlsx"
    writer = Excel(str(target))
    writer.csv_to_xlsx(str(tmp_path / "cpuinfo.csv"), "cpu", "time", "%", ["pid_cpu%"])
    writer.save()
    with zipfile.ZipFile(target) as archive:
        assert b"inlineStr" in archive.read("xl/worksheets/sheet1.xml")
        assert b"<c:ptCount val=" in archive.read("xl/charts/chart1.xml")
        assert archive.testzip() is None
    assert set(tmp_path.iterdir()) == {target, tmp_path / "cpuinfo.csv"}


def test_report_writes_rows_and_chart_points_directly_to_zip(tmp_path, monkeypatch):
    """封装前只有结构 XML。原生数据只能在 ZIP 成员内组装一次。"""
    from mobileperf.android.excel_stream import ReportWorkbook

    write_files = ReportWorkbook._write_package_files
    sheet = "xl/worksheets/sheet1.xml"
    chart = "xl/charts/chart1.xml"
    observed = set()

    def inspect(book, archive, files):
        for path, member, _ in files:
            if member in {sheet, chart}:
                observed.add(member)
                template = ET.fromstring(Path(path).read_bytes())
                if member == sheet:
                    assert not template.findall(".//{*}row")
                else:
                    # 系列名属于图表结构，只有横轴和数值缓存延后插入。
                    names = template.findall(".//{*}pt/{*}v")
                    assert [v.text for v in names] == ["com.example.app"]
        write_files(book, archive, files)

    monkeypatch.setattr(ReportWorkbook, "_write_package_files", inspect)
    _write_cpu_csv(tmp_path)
    Report(str(tmp_path), ["com.example.app"])
    assert observed == {sheet, chart}
    with zipfile.ZipFile(next(tmp_path.glob("summary_*.xlsx"))) as book:
        assert len(ET.fromstring(book.read(sheet)).findall(".//{*}row")) == 3
        points = ET.fromstring(book.read(chart)).findall(".//{*}pt/{*}v")
        assert [v.text for v in points] == [
            "com.example.app", "2026-09-29 10:00:00", "2026-09-29 10:00:01", "10", "11",
        ]
        assert book.testzip() is None


def test_report_compression_is_scoped_to_each_report(tmp_path, monkeypatch):
    """流式工作簿单独调节压缩。含公式的报告或独立创建的工作簿保留默认压缩。"""
    opened = []

    def capture(*args, **kwargs):
        archive = zipfile.ZipFile(*args, **kwargs)
        opened.append(archive)
        return archive

    monkeypatch.setattr(workbook, "ZipFile", capture)
    _write_cpu_csv(tmp_path)
    Report(str(tmp_path))
    (tmp_path / "meminfo.csv").write_text(
        "datetime,total_pss(MB),note\nt,1,=1+2\nt,2,normal\n", encoding="utf-8",
    )
    Report(str(tmp_path))
    standalone = workbook.Workbook(tmp_path / "other.xlsx")
    standalone.add_worksheet()
    standalone.close()
    assert [archive.compresslevel for archive in opened] == [2, None, None]
    assert all(archive.fp is None for archive in opened)


@pytest.mark.parametrize("overflow", ["text", "rows", "columns", "writer"])
def test_report_rejects_incomplete_sheet_and_keeps_original_files(tmp_path, monkeypatch, overflow):
    from mobileperf.android import excel, report

    _write_cpu_csv(tmp_path)
    monkeypatch.setattr(report.TimeUtils, "getCurrentTimeUnderline", lambda: "old")
    (tmp_path / "summary_old.xlsx").write_bytes(b"previous")
    if overflow == "rows":
        # 用含表头的三行模拟越过上限，避免生成百万行文件。
        monkeypatch.setattr(excel, "_MAX_SHEET_ROWS", 2, raising=False)
    elif overflow == "writer":
        monkeypatch.setattr(workbook.Worksheet, "set_column", lambda *args: -3)
    extra = {
        "text": "长" * 32768, "columns": "," * 16382 + "end", "writer": "=1+1",
    }.get(overflow, "")
    (tmp_path / "meminfo.csv").write_text(
        f"datetime,total_pss(MB),note\nt,2,{extra}\n", encoding="utf-8",
    )
    original = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    with pytest.raises(report.ReportError, match="Excel"):
        Report(str(tmp_path))
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == original


def test_report_accepts_exact_cell_and_column_limits(tmp_path):
    text = "长" * 32767
    (tmp_path / "cpuinfo.csv").write_text(
        "datetime,pid_cpu%\nt,1" + "," * 16382 + text + "\nt,2\n", encoding="utf-8",
    )
    Report(str(tmp_path))
    with zipfile.ZipFile(next(tmp_path.glob("*.xlsx"))) as archive:
        sheet = ET.fromstring(archive.read("xl/worksheets/sheet1.xml"))
        last = sheet.find('.//{*}c[@r="XFD2"]')
        if last.get("t") == "s":
            shared = ET.fromstring(archive.read("xl/sharedStrings.xml"))
            assert shared[int(last.findtext("{*}v"))].findtext("{*}t") == text
        else:
            assert last.findtext("{*}is/{*}t") == text
        drawing = ET.fromstring(archive.read("xl/drawings/drawing1.xml"))
        assert int(drawing.findtext(".//{*}to/{*}col")) < 16384


@pytest.mark.parametrize("failure", [
    "missing-chart", "bad-crc", "cancelled", "sharing-violation",
    "missing-drawing-link", "wrong-chart-target", "truncated-index",
])
def test_report_validation_or_publication_failure_never_replaces_previous_result(
    tmp_path, monkeypatch, failure,
):
    """即使 ZIP 的 CRC 正确，残缺的工作簿索引和断开的图表引用也不能替换旧报告。"""
    from mobileperf.android import report

    _write_cpu_csv(tmp_path)
    monkeypatch.setattr(report.TimeUtils, "getCurrentTimeUnderline", lambda: "old")
    previous = tmp_path / "summary_old.xlsx"
    previous.write_bytes(b"complete")
    attempts = []
    opened = []

    class InterruptedBook(zipfile.ZipFile):
        def open(self, name, mode="r", *args, **kwargs):
            arcname = name.filename if isinstance(name, zipfile.ZipInfo) else name
            if mode == "w" and arcname == "xl/charts/chart1.xml":
                opened.append(self)
                attempts.append(arcname)
                if failure == "missing-chart":
                    return io.BytesIO()
                if failure == "cancelled":
                    raise CancelledError
            return super().open(name, mode, *args, **kwargs)

        def __exit__(self, exc_type, exc_value, traceback):
            if failure == "bad-crc" and exc_type is None:
                self.getinfo("xl/worksheets/sheet1.xml").CRC ^= 1
            return super().__exit__(exc_type, exc_value, traceback)

        def write(self, filename, arcname=None, *args, **kwargs):
            if (failure == "missing-drawing-link"
                    and arcname == "xl/worksheets/_rels/sheet1.xml.rels"):
                return
            if failure == "wrong-chart-target" and arcname == "xl/drawings/_rels/drawing1.xml.rels":
                original = Path(filename).read_bytes()
                assert b"chart1.xml" in original
                return self.writestr(arcname, original.replace(b"chart1.xml", b"chart7.xml"))
            if failure == "truncated-index" and arcname == "xl/workbook.xml":
                return self.writestr(arcname, Path(filename).read_bytes()[:-10])
            super().write(filename, arcname, *args, **kwargs)

    monkeypatch.setattr(workbook, "ZipFile", InterruptedBook)
    expected = CancelledError if failure == "cancelled" else report.ReportError
    if failure == "sharing-violation":
        expected = PermissionError

        def occupied(source, target):
            assert Path(target) == previous
            with zipfile.ZipFile(source) as book:
                assert book.testzip() is None
            raise PermissionError("synthetic sharing violation")

        monkeypatch.setattr(report.os, "replace", occupied)
    with pytest.raises(expected):
        Report(str(tmp_path))
    assert attempts == ["xl/charts/chart1.xml"]
    assert opened[0].fp is None
    assert previous.read_bytes() == b"complete"
    assert set(tmp_path.iterdir()) == {previous, tmp_path / "cpuinfo.csv"}


@pytest.mark.parametrize(("source", "prefix", "metric", "total"), [
    ("cpuinfo", ["datetime", "device_cpu_rate%", "user%", "system%", "idle%"],
     ["package", "pid", "pid_cpu%"], "total_pid_cpu%"),
    ("meminfo", ["datatime", "total_ram(MB)", "free_ram(MB)"],
     ["package", "pid", "pid_pss(MB)"], "total_pss(MB)"),
    ("pid_change", ["datatime"], ["package", "pid"], ""),
])
def test_report_chart_clears_samples_and_identifies_each_process(
    tmp_path, source, prefix, metric, total,
):
    packages = ["com.example.app", "com.example.app:sync", "com.example.app:remote"]
    headings = prefix + metric * len(packages) + ([total] if total else [])
    with (tmp_path / f"{source}.csv").open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        writer.writerow(headings)
        for second in range(2):
            row = [f"2026-09-29 10-00-0{second}"] + [10] * (len(prefix) - 1)
            for i, package in enumerate(packages):
                name = "" if second == 0 and i == 1 else package
                row.extend([name, 42 + i + second, 10 + i][:len(metric)])
            writer.writerow(row + ([33] if total else []))

    Report(str(tmp_path), packages)

    with zipfile.ZipFile(next(tmp_path.glob("*.xlsx"))) as archive:
        drawing = ET.fromstring(archive.read("xl/drawings/drawing1.xml"))
        chart = ET.fromstring(archive.read("xl/charts/chart1.xml"))
        sheet = ET.fromstring(archive.read("xl/worksheets/sheet1.xml"))
    assert int(drawing.findtext(".//{*}from/{*}col")) >= len(headings)
    series = chart.findall(".//{*}ser")
    assert [s.findtext("{*}tx//{*}v") for s in series] == packages + ([total] if total else [])
    widths = {int(col.attrib["min"]): float(col.attrib["width"]) for col in sheet.iterfind(
        ".//{*}col"
    )}
    assert widths[1] >= 19
    assert widths[len(prefix) + 1] >= len(packages[0])


def test_report_missing_package_columns_do_not_reassign_other_curves(tmp_path):
    (tmp_path / "cpuinfo.csv").write_text(
        "datetime,pid_cpu%,package,pid,pid_cpu%,package,pid,pid_cpu%\n"
        "2026-09-29 10-00-00,1,com.example.app,42,2,,43,3\n"
        "2026-09-29 10-00-01,2,com.example.app,42,3,,43,4\n", encoding="utf-8",
    )
    Report(str(tmp_path))
    with zipfile.ZipFile(next(tmp_path.glob("*.xlsx"))) as archive:
        chart = ET.fromstring(archive.read("xl/charts/chart1.xml"))
    series = chart.findall(".//{*}ser")
    assert [s.findtext("{*}tx//{*}v") for s in series] == [
        "pid_cpu% #1", "com.example.app", "pid_cpu% #3",
    ]
    assert [s.findtext("{*}val//{*}f") for s in series] == [
        f"cpuinfo!${col}$2:${col}$3" for col in "BEH"
    ]


def test_header_only_report_is_not_published_but_one_sample_keeps_all_sheets(tmp_path):
    directory = tmp_path / "run"
    directory.mkdir()
    cpu, threads = directory / "cpuinfo.csv", directory / "thread_num.csv"
    cpu.write_text("datetime,package,pid_cpu%\n\n", encoding="utf-8")
    threads.write_text("datatime,packagename,pid,thread_num\n", encoding="utf-8")
    Report(str(directory), ["com.example.app"])
    assert not PerformanceResultQuery(str(tmp_path), (), ()).discover().report_file
    assert set(directory.iterdir()) == {cpu, threads}

    with threads.open("a", encoding="utf-8") as stream:
        stream.write("2026-09-29 10:00:00,com.example.app,42,1\n")
    Report(str(directory), ["com.example.app"])
    report = PerformanceResultQuery(str(tmp_path), (), ()).discover().report_file
    with zipfile.ZipFile(report) as archive:
        assert archive.read("xl/workbook.xml").count(b"<sheet ") == 2


@pytest.mark.parametrize("metric", ["", "NaN", "inf", "unknown"])
def test_unavailable_measurement_does_not_publish_report(tmp_path, metric):
    source = tmp_path / "cpuinfo.csv"
    source.write_text(
        "datetime,package,pid,pid_cpu%\n"
        f"2026-09-29 10:00:00,com.example.app,42,{metric}\n", encoding="utf-8",
    )
    Report(str(tmp_path), ["com.example.app"])
    assert list(tmp_path.iterdir()) == [source]
    with source.open("a", encoding="utf-8") as output:
        output.write("2026-09-29 10:00:01,com.example.app,42,0\n")
    Report(str(tmp_path), ["com.example.app"])
    with zipfile.ZipFile(next(tmp_path.glob("*.xlsx"))) as archive:
        assert archive.testzip() is None
        assert "xl/charts/chart1.xml" in archive.namelist()


def test_missing_chart_cannot_publish_an_incomplete_summary(tmp_path, monkeypatch):
    _write_cpu_csv(tmp_path)
    monkeypatch.setattr(workbook.Workbook, "add_chart", lambda *args: None)
    with pytest.raises(RuntimeError, match="图表"):
        Report(str(tmp_path), ["com.example.app"])
    assert [path.name for path in tmp_path.iterdir()] == ["cpuinfo.csv"]


def _worker_environment(monkeypatch, tmp_path, package="com.example.app"):
    config = MobilePerfRunConfig(package=package, save_path=str(tmp_path))
    config_path = config.write_config(tmp_path)
    events = []
    checked_packages = []
    adb = SimpleNamespace(
        is_connected=lambda serial: True,
        is_app_installed=lambda target: checked_packages.append(target) or True,
    )
    monkeypatch.setattr(startup, "AndroidDevice", lambda serial: SimpleNamespace(adb=adb))
    execution = SimpleNamespace(
        start=lambda: None, stop_requested=lambda: False,
        begin_cleanup=lambda: events.append("cleanup"),
        close=lambda: events.append("executor-closed"),
    )
    monkeypatch.setattr(startup, "MobilePerfAdbExecutor", lambda *args: execution)
    for name in ("CpuMonitor", "MemMonitor", "TrafficMonitor", "FPSMonitor", "FdMonitor",
                 "ThreadNumMonitor"):
        monkeypatch.setattr(startup, name, lambda *args, **kwargs: SimpleNamespace(
            start=lambda *_args: None, stop=lambda: events.append("monitor-stopped"),
        ))
    for name in ("clear_heapdump", "add_device_info", "pull_heapdump", "pull_log_files"):
        monkeypatch.setattr(startup.StartUp, name,
                            lambda *args, _name=name: events.append(_name))
    monkeypatch.setattr(startup.StartUp, "save_device_info",
                        lambda self: _write_cpu_csv(Path(RuntimeData.package_save_path)))
    monkeypatch.setattr(startup.StartUp, "_collection_finished", lambda *args: True)
    return config, config_path, events, checked_packages


@pytest.mark.parametrize("missing", [True, False])
def test_configuration_failure_releases_session(tmp_path, missing):
    path = tmp_path / "mobileperf.conf"
    if not missing:
        path.write_text("[Common]\npackage=com.example.app\nfrequency=invalid\n", encoding="utf-8")

    with pytest.raises(RuntimeError if missing else SystemExit):
        startup.StartUp(config_path=str(path))

    assert RuntimeData._instance is None


@pytest.mark.parametrize("phase", ["create", "close"])
def test_executor_failure_releases_session(monkeypatch, tmp_path, phase):
    _, path, _, _ = _worker_environment(monkeypatch, tmp_path)
    factory = Mock()
    factory.return_value.stop_requested.return_value = True
    failing_call = factory if phase == "create" else factory.return_value.close
    failing_call.side_effect = RuntimeError("synthetic executor failure")
    monkeypatch.setattr(startup, "MobilePerfAdbExecutor", factory)

    with pytest.raises(RuntimeError, match="synthetic executor failure"):
        startup.StartUp(config_path=path).run()

    failing_call.assert_called_once()
    assert RuntimeData._instance is None


@pytest.mark.parametrize("phase", ["cancel", "directory_error"])
def test_stop_before_output_directory_releases_monitors_without_report_or_pull(
    monkeypatch, tmp_path, phase,
):
    _, path, events, _ = _worker_environment(monkeypatch, tmp_path)
    worker = startup.StartUp(config_path=path)
    report = Mock()
    monkeypatch.setattr(startup, "Report", report)
    if phase == "cancel":
        execution = startup.MobilePerfAdbExecutor()
        execution.stop_requested = lambda: bool(worker.monitors)
        worker.run()
    else:
        monkeypatch.setattr(
            startup, "_create_result_directory", Mock(side_effect=OSError("directory unavailable")),
        )
        with pytest.raises(OSError, match="directory unavailable"):
            worker.run()

    report.assert_not_called()
    assert events == ["cleanup", *(["monitor-stopped"] * 6), "executor-closed"]
    assert RuntimeData._instance is None


def test_duplicate_stop_cannot_touch_a_later_run(monkeypatch, tmp_path):
    _, path, events, _ = _worker_environment(monkeypatch, tmp_path)
    worker = startup.StartUp(config_path=path)
    worker.run(time_out=0)
    previous = events.copy()

    RuntimeData.begin_run()
    next_session = RuntimeData._instance
    worker.stop()

    assert events == previous
    assert RuntimeData._instance is next_session


def test_same_second_run_never_overwrites_existing_samples(monkeypatch, tmp_path):
    from services.performance.results import path_key

    config, config_path, _events, _packages = _worker_environment(monkeypatch, tmp_path)
    monkeypatch.setattr(startup, "DeviceMonitor", lambda *args: SimpleNamespace(stop=lambda: None))
    stamp = "2026_12_27_18_00_01"
    run_id = "c" * 32
    monkeypatch.setenv("MOBILEPERF_RUN_ID", run_id)
    monkeypatch.setattr(startup.TimeUtils, "getCurrentTimeUnderline", lambda: stamp)
    startup.StartUp(config_path=config_path).run(time_out=0)
    first = tmp_path / config.package / f"{stamp}_{run_id}"
    previous = first / "cpuinfo.csv"
    previous.write_bytes(b"previous samples")
    old_report, = first.glob("summary_*.xlsx")

    def signature(path):
        stat = path.stat()
        return path_key(path), (stat.st_mtime_ns, stat.st_size)

    baseline = (signature(first),), (signature(old_report),)

    startup.StartUp(config_path=config_path).run(time_out=0)

    assert previous.read_bytes() == b"previous samples"
    folders = {csv.parent for csv in tmp_path.rglob("cpuinfo.csv")}
    assert len(folders) == 2 and first in folders
    assert all(list(folder.glob("summary_*.xlsx")) for folder in folders)
    # 夹具只写采样和报告，模拟元数据发布失败。重试目录也须能独立证明归属。
    second, = folders - {first}
    query = PerformanceResultQuery(str(first.parent), *baseline, run_id=run_id)
    current = query.discover()
    assert current.result_dir == str(second)
    assert current.report_file == str(next(second.glob("summary_*.xlsx")))
    assert current == query.discover(result_dir=str(second))
    assert current.metadata_status == "missing"
    assert not query.discover(result_dir=str(first)).result_dir
    foreign = PerformanceResultQuery(str(first.parent), *baseline, run_id="d" * 32)
    assert not foreign.discover().result_dir


@pytest.mark.parametrize("device_available", [True, False])
def test_worker_preflight_failure_returns_error_without_collecting_or_reporting(
    monkeypatch, tmp_path, device_available,
):
    _config, config_path, events, _packages = _worker_environment(monkeypatch, tmp_path)
    adb = SimpleNamespace(is_connected=lambda _device: device_available,
                          is_app_installed=lambda _package: False)
    monkeypatch.setattr(startup, "AndroidDevice", lambda serial: SimpleNamespace(adb=adb))
    monkeypatch.setattr(startup.StartUp, "_wait_for_stop", lambda *_args: False)
    assert main._run_mobileperf_worker(["--config", config_path]) != 0
    assert events == ["executor-closed"]
    assert not (tmp_path / "com.example.app").exists()
    assert RuntimeData._instance is None


def test_workers_in_the_same_second_write_isolated_results(monkeypatch, tmp_path):
    _config, path, events, _packages = _worker_environment(monkeypatch, tmp_path)
    timestamp = "2026_12_20_01_02_03"
    monkeypatch.setattr(startup.TimeUtils, "getCurrentTimeUnderline", lambda: timestamp)
    for run_id in ("a" * 32, "b" * 32):
        monkeypatch.setenv("MOBILEPERF_RUN_ID", run_id)
        assert main._run_mobileperf_worker(["--config", path]) == 0
    assert events.count("executor-closed") == 2
    package_root = tmp_path / "com.example.app"
    assert {folder.name for folder in package_root.iterdir()} == {
        f"{timestamp}_{'a' * 32}", f"{timestamp}_{'b' * 32}",
    }
    for folder in package_root.iterdir():
        assert (folder / "cpuinfo.csv").is_file()
        assert len(list(folder.glob("summary_*.xlsx"))) == 1


def test_worker_report_failure_reaches_exit_boundary_after_all_cleanup(monkeypatch, tmp_path):
    _config, config_path, events, _packages = _worker_environment(monkeypatch, tmp_path)
    _fail_second_zip_member(monkeypatch)

    with pytest.raises(RuntimeError, match="报告"):
        main._run_mobileperf_worker(["--config", config_path])

    assert events.count("monitor-stopped") == 6
    assert events[-3:] == ["pull_heapdump", "pull_log_files", "executor-closed"]
    assert list(tmp_path.rglob("summary_*.xlsx")) == []
    assert len(list(tmp_path.rglob("cpuinfo.csv"))) == 1
    assert RuntimeData._instance is None


def test_worker_reports_excel_limit_after_cleanup(monkeypatch, tmp_path):
    from mobileperf.android import excel

    _, path, events, _ = _worker_environment(monkeypatch, tmp_path)
    monkeypatch.setattr(excel, "_MAX_SHEET_ROWS", 2, raising=False)
    with pytest.raises(startup.ReportError, match="Excel.*2"):
        main._run_mobileperf_worker(["--config", path])
    assert events[-3:] == ["pull_heapdump", "pull_log_files", "executor-closed"]
    assert not list(tmp_path.rglob("*.xlsx"))


@pytest.mark.parametrize("package", [
    "com.example.app;com.example.app:remote",
    "com.example.app;com.example.app:one.worker;com.example.app:two.worker",
])
def test_worker_preserves_configured_process_names(monkeypatch, tmp_path, package):
    _config, path, _events, _packages = _worker_environment(monkeypatch, tmp_path, package)

    worker = startup.StartUp(config_path=path)

    assert worker.packages == package.split(";")
    assert RuntimeData.packages == package.split(";")


def test_worker_deduplicates_only_execution_targets_across_runs(monkeypatch, tmp_path):
    main = "com.example.app"
    lower, upper, other = (main + suffix for suffix in (":worker", ":Worker", ":other.worker"))
    configured = [main, main, lower, upper, lower, other, main]
    config, path, events, checked = _worker_environment(
        monkeypatch, tmp_path, ";".join(configured),
    )
    original = Path(path).read_bytes()
    execution = startup.MobilePerfAdbExecutor()
    execution.stop_requested = lambda: True
    override = [main, upper, upper, main]
    for targets, expected in ((None, [main, lower, upper, other]), (override, [main, upper])):
        worker = startup.StartUp(config_path=path, package=targets)
        assert worker.packages == RuntimeData.packages == expected
        assert worker.config_dic["package"] == RuntimeData.config_dic["package"] == configured
        assert worker.run() == 0
        assert RuntimeData._instance is None
    assert override == [main, upper, upper, main]
    assert config.package == ";".join(configured)
    assert Path(path).read_bytes() == original
    assert checked == [] and events == ["executor-closed", "executor-closed"]


@pytest.mark.parametrize(("sample", "cpu_total", "pss_total"), [
    ("both", "12", "3"), ("zero", "0", "0"), ("missing", None, None),
])
def test_worker_duplicate_targets_reach_collectors_and_report_once(
    monkeypatch, tmp_path, sample, cpu_total, pss_total,
):
    """从实际配置启动一轮采集，再核对设备查询、附件、原始表和汇总表的进程身份。"""
    from mobileperf.android import meminfos

    targets = ["org.example", "org.example:worker"]
    config = MobilePerfRunConfig(
        package="org.example;org.example:worker;org.example", save_path=str(tmp_path),
        phone_log_paths=[],
    )
    cpu = {"both": "41 u0_a1 5 org.example\n43 u0_a1 7 org.example:worker\n",
           "zero": "41 u0_a1 0 org.example\n", "missing": ""}
    pss = {"both": "1024K: org.example (pid 41)\n2048K: org.example:worker (pid 43)\n",
           "zero": "0K: org.example (pid 41)\n", "missing": ""}

    def query(command, **kwargs):
        if command.startswith("top "):
            return "PID USER %CPU NAME\n" + cpu[sample]
        if command == "dumpsys meminfo":
            return "Total RAM: 4096K\nFree RAM: 1024K\nTotal PSS by process:\n" + pss[sample]
        if command.startswith("dumpsys meminfo "):
            return ("** MEMINFO in pid 41 [org.example] **\nTOTAL 1024\n"
                    "** MEMINFO in pid 43 [org.example:worker] **\nTOTAL 2048\n")
        return ""

    adb = Mock()
    adb.is_connected.return_value = True
    adb.is_app_installed.return_value = True
    adb.get_sdk_version.return_value = 34
    adb.run_shell_cmd.side_effect = query
    for module in (startup, cpu_top, meminfos):
        monkeypatch.setattr(module, "AndroidDevice", lambda serial: SimpleNamespace(adb=adb))
    executor = Mock()
    executor.return_value.stop_requested.return_value = False
    monkeypatch.setattr(startup, "MobilePerfAdbExecutor", executor)
    for name in ("TrafficMonitor", "FPSMonitor", "FdMonitor", "ThreadNumMonitor", "LogcatMonitor"):
        monkeypatch.setattr(startup, name, Mock())

    def collect_once(collector, stamp):
        collector._stop_event.wait = lambda delay: collector._stop_event.set()
        if isinstance(collector, cpu_top.CpuCollector):
            collector._collect_package_cpu_thread(stamp)
        else:
            collector._collect_memory_thread(stamp)

    monkeypatch.setattr(cpu_top.CpuCollector, "start", collect_once)
    monkeypatch.setattr(meminfos.MemInfoPackageCollector, "start", collect_once)
    worker = startup.StartUp(config_path=config.write_config(tmp_path))
    startup.ThreadNumMonitor.return_value.start.side_effect = lambda _: RuntimeData.exit_event.set()
    assert worker.run() == 0
    assert RuntimeData._instance is None
    directory, = (tmp_path / targets[0]).iterdir()
    metadata, = directory.glob("performance_metadata_*.json")
    assert [row["process"] for row in json.loads(metadata.read_text("utf-8"))["targets"]] == targets
    assert startup.TrafficMonitor.call_args.args[1] == targets
    assert [row.args[0] for row in adb.run_shell_cmd.call_args_list
            if row.args[0].startswith("dumpsys meminfo ")] == [
        f"dumpsys meminfo '{target}'" for target in targets
    ]
    assert [row.args for row in adb.dumpheap.call_args_list] == [
        (target, str(directory)) for target in targets
    ]
    adb.pull_owned_heapdumps.assert_called_once_with(str(directory), targets)
    assert [row.args[1] for row in adb.cleanup_owned_heapdumps.call_args_list] == [targets, targets]

    with zipfile.ZipFile(next(directory.glob("summary_*.xlsx"))) as archive:
        index = ET.fromstring(archive.read("xl/workbook.xml")).findall("{*}sheets/{*}sheet")
        sheets = {sheet.get("name"): ET.fromstring(archive.read(f"xl/worksheets/sheet{i}.xml"))
                  for i, sheet in enumerate(index, 1)}
    for name, column, total in (("cpuinfo", "L", cpu_total), ("meminfo", "J", pss_total)):
        with (directory / f"{name}.csv").open(encoding="utf-8", newline="") as stream:
            header, row = csv.reader(stream)
        fields = zip(header, row, strict=True)
        assert [value for field, value in fields if field == "package"] == targets
        assert row[-1] == (f"{total}.0" if total is not None else "")
        assert sheets[name].findtext(f'.//{{*}}c[@r="{column}2"]/{{*}}v') == total
    for name, target in zip(("pss_org.example", "pss_org.example%3Aworker"), targets, strict=True):
        with (directory / f"{name}.csv").open(encoding="utf-8", newline="") as stream:
            header, row = csv.reader(stream)
        assert header[1] == "package" and row[1] == target
        assert len(sheets[name].findall("{*}sheetData/{*}row")) == 2
        assert sheets[name].findtext('.//{*}c[@r="B2"]/{*}is/{*}t') == target


@pytest.mark.parametrize("invalid", [
    "com.example.app:../remote", "com.example.app:remote/child", "com.example.app:",
    "com.example.app:one:two", "com.example.app:remote$(id)", ".bad", "com..example",
])
def test_worker_rejects_invalid_target_instead_of_silently_dropping_it(
    monkeypatch, tmp_path, invalid,
):
    _config, path, _events, _packages = _worker_environment(
        monkeypatch, tmp_path, f"com.example.app;{invalid}",
    )

    with pytest.raises(ValueError):
        startup.StartUp(config_path=path)


def test_child_only_run_is_rejected_before_device_queries(monkeypatch, tmp_path):
    _config, path, _events, checked = _worker_environment(
        monkeypatch, tmp_path, "com.example.app:remote",
    )

    with pytest.raises(ValueError):
        startup.StartUp(config_path=path)

    assert checked == []


@pytest.mark.parametrize(("sample", "total"), [("17", "17.0"), ("0", "0.0"), ("", "")])
def test_cpu_missing_child_sample_stays_blank_in_csv_and_workbook(tmp_path, sample, total):
    source = ("400%cpu 12%user 0%nice 15%sys 373%idle 0%iow 0%irq 0%sirq 0%host\n"
              f"PID USER CPU% ARGS\n123 u0_a1 {sample}% app\n456 app:worker\n")
    adb = SimpleNamespace(get_sdk_version=lambda: 26, run_shell_cmd=lambda *a, **kw: source)
    RuntimeData.begin_run()
    collector = cpu_top.CpuCollector(SimpleNamespace(adb=adb), ["app", "app:worker"])
    collector._stop_event.wait = lambda delay: collector._stop_event.set()
    collector._collect_package_cpu_thread("unused", directory=str(tmp_path))

    with (tmp_path / "cpuinfo.csv").open(encoding="utf-8", newline="") as stream:
        _, row = csv.reader(stream)
    assert row[5:] == ["app", "123", sample, "app:worker", "456", "", total]
    Report(str(tmp_path), collector.packages)
    with zipfile.ZipFile(next(tmp_path.glob("*.xlsx"))) as archive:
        sheet = ET.fromstring(archive.read("xl/worksheets/sheet1.xml"))
        assert sheet.findtext('.//{*}c[@r="H2"]/{*}v') == (sample or None)
        assert sheet.find('.//{*}c[@r="K2"]') is None
        assert sheet.findtext('.//{*}c[@r="L2"]/{*}v') == (sample or None)


@pytest.mark.parametrize("persistent", [False, True])
def test_cpu_write_failure_does_not_join_samples_and_keeps_cancelable_wait(
    monkeypatch, tmp_path, persistent,
):
    collector = cpu_top.CpuCollector.__new__(cpu_top.CpuCollector)
    collector.packages = ["com.example.app"]
    collector._interval = 5
    collector._timeout = 60
    samples = []
    waits = []
    collector._stop_event = SimpleNamespace(
        is_set=lambda: len(samples) >= 2, wait=lambda delay: waits.append(delay),
    )

    def sample():
        samples.append(len(samples) + 1)
        return SimpleNamespace(
            source="top", package_list=[{"package": "com.example.app", "pid": "42",
                                         "pid_cpu": str(samples[-1])}],
            device_cpu_rate=samples[-1], user_rate="1", system_rate="0", idle_rate="99",
        )

    collector._top_cpuinfo = sample
    real_open = builtins.open
    opens = 0

    def open_with_failure(path, *args, **kwargs):
        nonlocal opens
        if str(path).endswith("cpuinfo.csv"):
            opens += 1
            if opens == 2 or (persistent and opens > 2):
                raise OSError(errno.ENOSPC, "synthetic full disk")
        return real_open(path, *args, **kwargs)

    RuntimeData.begin_run()
    RuntimeData.package_save_path = str(tmp_path)
    monkeypatch.setattr(cpu_top, "open", open_with_failure, raising=False)

    collector._collect_package_cpu_thread("unused")

    with (tmp_path / "cpuinfo.csv").open() as source:
        rows = list(csv.reader(source))
    assert len(waits) == 2
    assert all(0 < delay <= 5 for delay in waits)
    if persistent:
        assert len(rows) == 1
    else:
        assert [len(row) for row in rows] == [8, 8]
        assert rows[1][-1] == "2"


@pytest.mark.parametrize("queued", [False, True])
def test_memory_gaps_keep_real_zero_and_chart_positions(monkeypatch, tmp_path, queued):
    from mobileperf.android import meminfos
    from services.perf_chart_data import load_result_metrics

    start = "2026_09_29_10_00_00"
    clock = [meminfos.TimeUtils.getTimeStamp(start, meminfos.TimeUtils.UnderLineFormatter)]
    monkeypatch.setattr(meminfos, "time", SimpleNamespace(time=lambda: clock[0]))
    samples = iter([
        "Total PSS by process:\n  1,024K: other (pid 42)",
        " Free RAM: 0K\nTotal PSS by process:\n  0K: app (pid 42)",
        "Free RAM: 524,288K\nTotal PSS by process:\n  1,024K: app (pid 42)",
    ])
    adb = SimpleNamespace(
        run_shell_cmd=lambda cmd: "Total RAM: 4,194,304K\n" + next(samples)
        if cmd == "dumpsys meminfo" else "",
        cleanup_owned_heapdumps=lambda *args: None, dumpheap=lambda *args: None,
    )
    delivered = []
    packages = ["app", "app:worker"]
    collector = meminfos.MemInfoPackageCollector(
        SimpleNamespace(adb=adb), packages, interval=1, timeout=20,
        mem_queue=SimpleNamespace(put=delivered.append) if queued else None,
    )
    collector._stop_event.wait = lambda delay: clock.__setitem__(0, clock[0] + delay)
    RuntimeData.begin_run()
    RuntimeData.package_save_path = str(tmp_path)
    RuntimeData.config_dic = {"dumpheap_freq": 3600, "pid_change_focus_package": []}
    collector._collect_memory_thread(start)

    path = tmp_path / "meminfo.csv"
    if queued:
        assert delivered[0] == {"mem_file": str(path)}
        assert [(r[2], r[5], r[8], r[9]) for r in delivered[1:]] == [
            ("", "", "", ""), (0.0, "0.0", "", 0.0), (512.0, "1.0", "", 1.0),
        ]
        return
    with path.open(encoding="utf-8", newline="") as stream:
        header, *rows = csv.reader(stream)
    assert len(header) == 10 and header[-1] == "total_pss(MB)"
    assert [(r[2], r[9]) for r in rows] == [("", ""), ("0.0", "0.0"), ("512.0", "1.0")]
    assert load_result_metrics(str(tmp_path))["mem_free"].values == [(9, 0), (19, 512)]
    Report(str(tmp_path), packages)
    with zipfile.ZipFile(next(tmp_path.glob("*.xlsx"))) as archive:
        series = [
            value for part in archive.namelist() if part.startswith("xl/charts/chart")
            for value in ET.fromstring(archive.read(part)).findall(".//{*}ser/{*}val")
            if "$J$2:$J$4" in value.findtext(".//{*}f")
        ]
    assert len(series) == 1
    assert [(p.get("idx"), float(p.findtext("{*}v"))) for p in series[0].findall(".//{*}pt")] == [
        ("1", 0.0), ("2", 1.0),
    ]


@pytest.mark.parametrize("fields, expected", [
    ("Java Heap:\n 8192K: other\nNative Heap:\t\r\n 4096\nSystem:\n 2048", ("", "", "")),
    ("Java Heap: 512.5\nNative Heap: 1,,024\nSystem: 256junk", ("", "", "")),
    ("Java Heap: " + "9" * 310 + "\nNative Heap: 512\nSystem: 0", ("", 0.5, 0.0)),
    ("Other Java Heap: 512\nOther Native Heap: 1024\nOther System: 256", ("", "", "")),
    (" Java Heap:\t512  4096\r\n\tNative Heap: 1024  8192\r\n System: 256", (0.5, 1.0, 0.25)),
    ("Java Heap:512K\nNative Heap: 1,024 kB\nSystem:\t256KB", (0.5, 1.0, 0.25)),
], ids=["line-break", "invalid-number", "overflow", "other-label", "pss-and-rss", "units"])
def test_process_memory_details_require_complete_values(fields, expected):
    from mobileperf.android.meminfos import MemInfoPackage

    sample = MemInfoPackage("  TOTAL   2048   0   1536   512\n" + fields)
    assert (sample.totalPSS, sample.totalAllocHeap) == (2.0, 1.5)
    assert (sample.javaHeap, sample.nativeHeap, sample.system) == expected


@pytest.mark.parametrize("details, expected", [
    (
        ["", "Java Heap: 0\nNative Heap: 0\nSystem: 0",
         "Java Heap: 512\nNative Heap: 1024\nSystem: 256"],
        [["", "", ""], ["0.0", "0.0", "0.0"], ["0.5", "1.0", "0.25"]],
    ),
    (
        ["Java Heap:\n 8192K: other\nNative Heap: 512\nSystem: 256",
         "Java Heap: 0\nNative Heap: 0\nSystem:\r 2048",
         "Java Heap: 512\nNative Heap: 1024\nSystem: 0"],
        [["", "0.5", "0.25"], ["0.0", "0.0", ""], ["0.5", "1.0", "0.0"]],
    ),
], ids=["all-missing-then-zero", "staggered"])
def test_process_memory_gaps_reach_excel(monkeypatch, tmp_path, details, expected):
    """真实采集循环跳过无效 TOTAL，在有效样本内分别保留各指标的空位和真实零。"""
    from mobileperf.android import meminfos

    package = "com.example.app"
    start = "2026_09_29_10_00_00"
    clock = [meminfos.TimeUtils.getTimeStamp(start, meminfos.TimeUtils.UnderLineFormatter)]
    monkeypatch.setattr(meminfos, "time", SimpleNamespace(time=lambda: clock[0]))
    samples = [
        "Java Heap: 512", "TOTAL 0\nSystem: 256", "TOTAL\n 8192K: other",
        "TOTAL 2048junk", "SUBTOTAL 3072", "TOTAL " + "9" * 310,
    ]
    samples.extend(f" TOTAL 2048\n{fields}" for fields in details)
    snapshots = iter(samples)

    def respond(command):
        if command == "dumpsys meminfo":
            return f"Total RAM: 4096K\n 2048K: {package} (pid 42)"
        if command.startswith("dumpsys meminfo "):
            return f"** MEMINFO in pid 42 [{package}] **\n{next(snapshots)}\n"
        return ""

    adb = SimpleNamespace(
        run_shell_cmd=respond, cleanup_owned_heapdumps=lambda *args: None,
        dumpheap=lambda *args: None,
    )
    collector = meminfos.MemInfoPackageCollector(
        SimpleNamespace(adb=adb), [package], interval=1, timeout=len(samples),
    )
    collector._stop_event.wait = lambda delay: clock.__setitem__(0, clock[0] + delay)
    RuntimeData.begin_run()
    RuntimeData.package_save_path = str(tmp_path)
    RuntimeData.config_dic = {"dumpheap_freq": 3600, "pid_change_focus_package": []}
    collector._collect_memory_thread(start)

    path = tmp_path / f"pss_{package}.csv"
    with path.open(encoding="utf-8", newline="") as stream:
        header, *rows = csv.reader(stream)
    assert header == ["datatime", "package", "pid", "pss", "java_heap", "native_heap", "system"]
    assert [row[1:] for row in rows] == [[package, "42", "2.0", *values] for values in expected]

    Report(str(tmp_path), [package])
    caches = {}
    with zipfile.ZipFile(next(tmp_path.glob("summary_*.xlsx"))) as archive:
        for name in archive.namelist():
            if not name.startswith("xl/charts/chart"):
                continue
            for series in ET.fromstring(archive.read(name)).findall(".//{*}ser/{*}val"):
                sheet, cells = series.findtext(".//{*}f").split("!")
                if sheet.strip("'") == path.stem:
                    assert series.find(".//{*}ptCount").get("val") == "3"
                    caches[cells] = [(int(p.get("idx")), float(p.findtext("{*}v")))
                                     for p in series.findall(".//{*}pt")]
    assert caches["$D$2:$D$4"] == [(0, 2.0), (1, 2.0), (2, 2.0)]
    ranges = ("$E$2:$E$4", "$F$2:$F$4", "$G$2:$G$4")
    for cells, values in zip(ranges, zip(*expected), strict=True):
        assert caches[cells] == [
            (index, float(value)) for index, value in enumerate(values) if value != ""
        ]


def test_child_pss_files_keep_full_identity_and_all_reach_report(monkeypatch, tmp_path):
    from mobileperf.android import meminfos

    packages = ["com.example.app", "com.example.app:one.worker", "com.example.app:two.worker"]
    # 开始时间与采样时钟使用同一本地时间，避开 Windows 不支持的负 Unix 时间戳。
    start_time = "2026_09_29_10_00_00"
    clock = [meminfos.TimeUtils.getTimeStamp(start_time, meminfos.TimeUtils.UnderLineFormatter)]
    monkeypatch.setattr(meminfos, "time", SimpleNamespace(time=lambda: clock[0]))
    adb = SimpleNamespace(run_shell_cmd=lambda command: "",
                          cleanup_owned_heapdumps=lambda *args: None,
                          dumpheap=lambda *args: None)
    collector = meminfos.MemInfoPackageCollector(
        SimpleNamespace(adb=adb), packages, interval=1, timeout=1,
    )
    collector._stop_event.wait = lambda delay: clock.__setitem__(0, clock[0] + delay)
    collector._dumpsys_process_meminfo = lambda package: SimpleNamespace(
        totalPSS=10 + packages.index(package), pid=42, javaHeap=1, nativeHeap=2, system=3,
    )
    collector._dumpsys_meminfo = lambda previous=None: meminfos.MemInfoDevice(
        "Total RAM: 1,048,576K\nFree RAM: 512,000K\nTotal PSS by process:\n"
        + "".join(f"10,240K: {name} (pid {42 + i})\n" for i, name in enumerate(packages)),
        packages, previous=previous,
    )
    RuntimeData.begin_run()
    RuntimeData.package_save_path = str(tmp_path)
    RuntimeData.config_dic = {"dumpheap_freq": 3600, "pid_change_focus_package": []}

    collector._collect_memory_thread(start_time)

    files = sorted(tmp_path.glob("pss_*.csv"))
    assert len(files) == 3
    assert (tmp_path / "pss_com.example.app.csv").exists()
    observed = {}
    for path in files:
        assert ":" not in path.name
        with path.open() as source:
            rows = list(csv.DictReader(source))
        assert len(rows) == 1
        observed[rows[0]["package"]] = float(rows[0]["pss"])
    assert observed == {"com.example.app": 10, "com.example.app:one.worker": 11,
                        "com.example.app:two.worker": 12}
    Report(str(tmp_path), packages)
    with zipfile.ZipFile(next(tmp_path.glob("summary_*.xlsx"))) as archive:
        workbook_xml = archive.read("xl/workbook.xml").decode()
        assert workbook_xml.count("<sheet ") == 5


def test_child_file_identity_survives_case_insensitive_filesystems():
    from mobileperf.android.process_target import process_file_segment

    targets = ["com.example.app:worker", "com.example.app:Worker", "com.example.app_worker"]
    segments = [process_file_segment(target) for target in targets]

    assert len({segment.casefold() for segment in segments}) == 3
    assert process_file_segment("Main.Example") == "Main.Example"
