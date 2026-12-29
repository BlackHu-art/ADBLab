"""核对可选原生扩展的读取、回退和取消契约。强制 Rust 模式下缺少扩展即失败。"""

import importlib.util
import os
import sys
from threading import Event
from types import SimpleNamespace

import pytest

from core import native_backend
from services import perf_chart_data as charts


@pytest.fixture
def rust(monkeypatch):
    requested = os.environ.get("ADBLAB_NATIVE_BACKEND", "auto").strip().lower()
    if (importlib.util.find_spec("_adblab_native") is None
            and requested != "rust"):
        pytest.skip("当前解释器未安装可选的原生计算扩展")
    monkeypatch.setenv("ADBLAB_NATIVE_BACKEND", "rust")
    backend = native_backend.native_backend()
    assert backend is not None
    return backend


def test_incompatible_extension_falls_back_only_in_auto_mode(monkeypatch):
    monkeypatch.setitem(sys.modules, "_adblab_native", SimpleNamespace(API_VERSION=-1))
    native_backend._resolve.cache_clear()
    try:
        monkeypatch.setenv("ADBLAB_NATIVE_BACKEND", "auto")
        assert native_backend.native_backend() is None
        monkeypatch.setenv("ADBLAB_NATIVE_BACKEND", "rust")
        with pytest.raises(RuntimeError, match="Rust"):
            native_backend.native_backend()
    finally:
        native_backend._resolve.cache_clear()


@pytest.mark.parametrize("rows", [1999, 2000, 2001, 3999, 4000, 4001, 20001])
def test_native_report_matches_python_across_reductions(rust, tmp_path, rows):
    directory = tmp_path / "图表 数据"
    directory.mkdir()
    (directory / "traffic.csv").write_text(
        "device_transport(KB),datatime,device_total(KB),device_receive(KB)\r\n"
        + "".join(f"{i % 23},{i},{i % 47},{'nan' if i % 5 else 1}\r\n" for i in range(rows)),
        encoding="utf-8", newline="",
    )
    (directory / "fps.csv").write_text("datetime,fps\n-2,59.5\n", encoding="utf-8")
    expected = charts.load_result_metrics(str(directory), cancelled=lambda: False)
    assert charts.load_result_metrics(str(directory), cancelled=Event()) == expected
    assert expected["traffic_tx"].values[0] == (2, 0)


def test_fallback_resumes_before_quoted_record_without_reopening(rust, tmp_path, monkeypatch):
    report = tmp_path / "fps.csv"
    report.write_bytes(
        b"datetime,fps,jank,extra\r\n"
        + b"2026-07-01 18-07-00,60,0,plain\r\n" * 2311
        + b'2026-07-01 18-07-01,50,"1","quoted\r\nline"\r\n'
        + b"2026-07-01T20:07:02+02:00,49,2,\xff\n"
        + b"2026-07-01 18-07-03,48,3,\n" * 3000
    )
    expected = charts.load_result_metrics(str(tmp_path), cancelled=lambda: False)
    monkeypatch.setattr(charts, "_CHUNK_CHARS", 128)
    opens = 0
    original = type(report).open

    def tracked(path, *args, **kwargs):
        nonlocal opens
        if path == report:
            opens += 1
        return original(path, *args, **kwargs)

    monkeypatch.setattr(type(report), "open", tracked)
    assert charts.load_result_metrics(str(tmp_path)) == expected
    assert opens == 1 and expected["fps"].values[-1] == (3, 48)


def test_native_cancel_after_first_batch_discards_all_series(rust, tmp_path, monkeypatch):
    event = Event()
    (tmp_path / "cpuinfo.csv").write_text(
        "datetime,device_cpu_rate%\n" + "12345,99\n" * 100, encoding="utf-8",
    )
    monkeypatch.setattr(charts, "_CHUNK_CHARS", 40)

    class StopDuringRead:
        def __init__(self, *args):
            self.reader = rust.metric_reader(*args)

        def feed(self, lines):
            consumed = self.reader.feed(lines)
            assert 0 < consumed < 100
            event.set()
            return consumed

    backend = SimpleNamespace(metric_reader=StopDuringRead)
    monkeypatch.setattr(charts, "native_backend", lambda: backend)
    assert charts.load_result_metrics(str(tmp_path), cancelled=event) == {}
    assert event.is_set()


def test_native_log_prefix_does_not_approximate_casefold_or_split_original_lines(rust):
    assert rust.log_prefix("中AAa\0\0中文🔋Aa", "aa", 3, 7) == [8, 8, 9]
    assert rust.log_prefix("电量：95％，正在充电（USB）！", "usb", 1, 0) == [1]
    for text in ("Straße", "İ", "ﬃ", "Σ", "line\0break", "ＵＳＢ"):
        assert rust.log_prefix(text, "s", 1, 0) is None


def test_one_multiline_record_does_not_disable_remaining_native_batches(
    rust, tmp_path, monkeypatch,
):
    """单行异常或跨行字段交给标准库，下一条普通记录仍能用原生内核。"""
    report = tmp_path / "fps.csv"
    report.write_bytes(
        b"datetime,activity window,fps,jank\n"
        + b"1,plain,59,0\n" * 3999
        + b'2,"window,\nname",bad,1\n'
        + b"3,resumed,60,2\n" * 4200
    )
    expected = charts.load_result_metrics(str(tmp_path), cancelled=lambda: False)
    consumed = []

    class ObservedReader:
        def __init__(self, *args):
            self.reader = rust.metric_reader(*args)

        def feed(self, lines):
            parsed = self.reader.feed(lines)
            consumed.append(parsed)
            return parsed

        def __getattr__(self, name):
            return getattr(self.reader, name)

    monkeypatch.setattr(charts, "native_backend", lambda: SimpleNamespace(
        metric_reader=ObservedReader,
    ))
    assert charts.load_result_metrics(str(tmp_path)) == expected
    assert sum(consumed) == 8199
    assert expected["jank"].values[-1] == (2, 2)


def test_long_csv_field_stops_at_same_row_without_losing_prefix(rust, tmp_path, monkeypatch):
    import csv

    (tmp_path / "fps.csv").write_text(
        "datetime,activity window,fps,jank\n1,start,60,0\n"
        + "2," + ("a" * (csv.field_size_limit() + 1)) + ",50,2\n3,end,58,1\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(charts, "_CHUNK_CHARS", 10)
    actual = charts.load_result_metrics(str(tmp_path))
    assert actual == charts.load_result_metrics(str(tmp_path), cancelled=lambda: False)
    assert actual["fps"].values == [(0, 60)]
    assert actual["fps"].error == "Error"


def test_failed_read_preserves_completed_native_batches_with_error(rust, tmp_path, monkeypatch):
    """读取中途失败时，已确认的采样和错误状态都应保留。"""
    import io

    class InterruptedStream(io.StringIO):
        def __next__(self):
            if self.tell() == len(self.getvalue()):
                raise OSError("读取失败")
            return super().__next__()

        def readlines(self, hint=-1):
            return [next(self), next(self)]

    original = type(tmp_path).open

    def interrupted(path, *args, **kwargs):
        if path.name == "fps.csv":
            return InterruptedStream("datetime,fps\n10,60\n11,58\n")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(type(tmp_path), "open", interrupted)
    result = charts.load_result_metrics(str(tmp_path))
    assert result == charts.load_result_metrics(str(tmp_path), cancelled=lambda: False)
    assert result["fps"].values == [(0, 60), (1, 58)]
    assert result["fps"].error == "OSError"
