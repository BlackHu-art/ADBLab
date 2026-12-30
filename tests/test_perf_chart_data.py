"""services.perf_chart_data 与 PerfChartView 的契约测试。"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication

from services.perf_chart_data import (
    MetricSeries,
    load_result_metrics,
    parse_cpu_series,
    parse_fps_series,
    parse_memory_series,
)


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture
def result_dir(tmp_path):
    _write(
        tmp_path / "cpuinfo.csv",
        "datetime,device_cpu_rate%,user%,system%,idle%\n"
        "2026-08-28 10-00-00,10.5,4.0,3.0,93.0\n"
        "2026-08-28 10-00-01,20.5,8.0,6.0,86.0\n",
    )
    _write(
        tmp_path / "meminfo.csv",
        "datatime,total_ram(MB),free_ram(MB)\n"
        "2026-08-28 10-00-00,2048,1024\n"
        "2026-08-28 10-00-01,2048,900\n",
    )
    _write(
        tmp_path / "fps.csv",
        "datetime,activity window,fps,jank\n"
        "2026-08-28 10-00-00,com.example,60,0\n"
        "2026-08-28 10-00-01,com.example,55,2\n",
    )
    _write(
        tmp_path / "traffic.csv",
        "datetime,device_total(KB),device_receive(KB),device_transport(KB)\n"
        "2026-08-28 10-00-00,100,60,40\n",
    )
    return tmp_path


def test_load_result_metrics_reads_all_sources(result_dir):
    metrics = load_result_metrics(str(result_dir))
    assert "cpu" in metrics
    assert metrics["cpu"].values == [(0.0, 10.5), (1.0, 20.5)]
    assert metrics["mem_total"].values == [(0.0, 2048.0), (1.0, 2048.0)]
    assert metrics["mem_free"].values == [(0.0, 1024.0), (1.0, 900.0)]
    assert metrics["fps"].values == [(0.0, 60.0), (1.0, 55.0)]
    assert metrics["traffic_total"].values == [(0.0, 100.0)]


def test_utf8_bom_keeps_all_curves_in_streaming_and_cancellable_readers(result_dir):
    from threading import Event

    expected = {key: s.values for key, s in load_result_metrics(str(result_dir)).items()}
    for path in result_dir.glob("*.csv"):
        path.write_bytes(b"\xef\xbb\xbf" + path.read_bytes())
    for cancelled in (None, Event(), lambda: False):
        metrics = load_result_metrics(str(result_dir), cancelled=cancelled)
        assert {key: s.values for key, s in metrics.items()} == expected


def test_missing_directory_returns_empty():
    assert load_result_metrics(str(os.path.join("no", "such", "dir"))) == {}


def test_bad_rows_skipped(tmp_path):
    _write(
        tmp_path / "cpuinfo.csv",
        "datetime,device_cpu_rate%,user%,system%,idle%\n"
        "2026-08-28 10-00-00,abc,4,3,93\n"
        "2026-08-28 10-00-01,20.5,8,6,86\n",
    )
    cpu = parse_cpu_series(str(tmp_path))
    assert cpu["cpu"].values == [(0.0, 20.5)]


def test_fps_legacy_two_column_format(tmp_path):
    _write(tmp_path / "fps.csv", "datetime,fps\n2026-08-28 10-00-00,60\n2026-08-28 10-00-01,59\n")
    fps = parse_fps_series(str(tmp_path))
    assert fps["fps"].values == [(0.0, 60.0), (1.0, 59.0)]
    assert fps["jank"].is_empty()
    assert fps["jank"].error == "column 'jank' not found"


def test_missing_jank_column_never_treats_numeric_timestamps_as_jank(tmp_path):
    _write(tmp_path / "fps.csv", "datetime,fps\n1000,60\n1001,59\n")

    fps = parse_fps_series(str(tmp_path))

    assert fps["fps"].values == [(0.0, 60.0), (1.0, 59.0)]
    assert fps["jank"].values == []
    assert fps["jank"].error == "column 'jank' not found"


def test_missing_file_reports_error(tmp_path):
    series = parse_memory_series(str(tmp_path))
    assert series["mem_total"].is_empty()
    assert series["mem_total"].error == "file missing"


def test_metric_series_empty_contract():
    series = MetricSeries(name="x")
    assert series.is_empty()


def test_metrics_share_real_elapsed_time_across_midnight_and_missing_samples(tmp_path):
    _write(tmp_path / "cpuinfo.csv", "datetime,device_cpu_rate%\n"
           "2026-09-13 23:59:55,10\n2026-09-14 00:00:00,20\n2026-09-14 00:00:15,30\n")
    _write(tmp_path / "fps.csv", "datetime,fps\n2026-09-14 00:00:00,60\n")
    metrics = load_result_metrics(str(tmp_path))
    assert metrics["cpu"].values == [(0, 10), (5, 20), (20, 30)]
    assert metrics["fps"].values == [(5, 60)]


def test_chart_reduction_preserves_short_peak_valley_and_endpoints():
    from gui.widgets.perf_chart_view import _decimate
    points = [(float(i), 100.0 if i == 1 else -100.0 if i == 3 else 0.0)
              for i in range(2001)]
    reduced = _decimate(points, 2000)
    assert points[1] in reduced and points[3] in reduced
    assert reduced[0] == points[0] and reduced[-1] == points[-1]
    assert len(reduced) <= 2000


def test_chart_summary_keeps_first_tie_in_each_bucket_and_input_order():
    from services.perf_chart_data import reduce_extrema

    samples = list(enumerate([9, 4, 4, 2, 2, 7, 7, 7, 7, 0]))
    assert reduce_extrema(samples, 6) == [(0, 9), (1, 4), (3, 2), (5, 7), (9, 0)]


def test_plot_uses_one_native_reduction_instead_of_streaming(monkeypatch):
    from types import SimpleNamespace

    from services import perf_chart_data as charts

    samples = [(i, 4) for i in range(18)]
    calls = []
    original = charts.native_backend().reduce_extrema

    def reduce(points, limit):
        calls.append((points, limit))
        return original(points, limit)

    monkeypatch.setattr(charts, "native_backend", lambda: SimpleNamespace(reduce_extrema=reduce))
    assert charts.reduce_extrema(samples, 8) == [(i, 4) for i in (0, 1, 7, 13, 17)]
    assert samples == [(i, 4) for i in range(18)]
    assert charts.reduce_extrema(samples, 18) is samples
    for limit, expected in [(-1, samples[:-1]), (0, []), (1, samples[:1]),
                            (2, samples[::17]), (3, samples[::17])]:
        assert charts.reduce_extrema(samples, limit) == expected
    assert calls == [(samples, n) for n in (8, -1, 0, 1, 2, 3)]


@pytest.mark.parametrize("limit", [4, 5, 8, 19, 2000])
def test_plot_and_stream_match_independent_raw_sample_ranges(limit):
    from services import perf_chart_data as charts
    from tests.metric_reference import plot_reference, stream_reference

    # 非单调的横坐标和重复峰值，确保抽稀保持输入顺序且不会按时间重排。
    samples = [((i * 7) % 23, (i * 13) % 17) for i in range(5 * limit + 11)]
    assert charts.reduce_extrema(samples, limit) == plot_reference(samples, limit)
    parser = charts.native_backend().metric_reader(0, [1], limit, 1024)
    for stamp, value in samples:
        parser.add_sample(stamp, [value])
    assert parser.take(True) == [stream_reference(samples, limit)]


@pytest.mark.parametrize(("count", "times"), [
    (15, [0, 1, 6, 11, 14]), (16, [0, 1, 6, 11, 15]),
    (17, [0, 1, 6, 11, 16]), (18, [0, 1, 11, 17]), (33, [0, 1, 21, 32]),
])
def test_flat_chart_keeps_first_sample_of_original_ranges(tmp_path, monkeypatch, count, times):
    from services import perf_chart_data as charts

    monkeypatch.setattr(charts, "MAX_METRIC_POINTS", 8)
    _write(tmp_path / "fps.csv", "datetime,fps,jank\n" + "".join(
        f"{i},60,{0 if i % 5 == 0 else ''}\n" for i in range(count)
    ))
    metrics = charts.load_result_metrics(str(tmp_path), cancelled=lambda: False)
    assert metrics["fps"].values == [(i, 60) for i in times]
    assert metrics["jank"].values == [(i, 0) for i in range(0, count, 5)]


@pytest.mark.parametrize("compatible", [False, True])
def test_long_chart_retains_periodic_peaks_before_and_after_multiple_reductions(
    tmp_path, compatible,
):
    from threading import Event

    # 51,840 个有效点的内部区间宽度为 80。周期 120 的各次峰谷均有独立代表。
    peaks = list(range(23, 51_840, 120))
    valleys = list(range(25, 51_840, 120))
    values = {23: 98, 25: 25}
    _write(tmp_path / "cpuinfo.csv", "datetime,device_cpu_rate%\n" + "".join(
        f"{i},{values.get(i % 120, 50)}\n" for i in range(51_840)
    ))
    cancel = (lambda: False) if compatible else Event()
    metrics = load_result_metrics(str(tmp_path), cancelled=cancel)
    points = metrics["cpu"].values
    assert len(points) <= 2000
    assert points[0] == (0, 50) and points[-1] == (51_839, 50)
    assert [x for x, y in points if y == 98] == peaks
    assert [x for x, y in points if y == 25] == valleys
    assert all(0 < b[0] - a[0] <= 160 for a, b in zip(points, points[1:]))


def test_mixed_timestamps_share_utc_origin_and_keep_fractional_seconds(tmp_path):
    _write(tmp_path / "cpuinfo.csv", "datetime,device_cpu_rate%\n"
           "2026_12_31_23_59_58,10\n2026-12-31 23-59-59.250,11\n"
           "2027-01-01T08:00:00+08:00,12\n2027_02_29_00_00_00,13\n"
           "2027_01_ 1_00_00_01,14\n")
    assert load_result_metrics(str(tmp_path))["cpu"].values == [
        (0, 10), (1.25, 11), (2, 12), (3, 14),
    ]


def test_background_reader_observes_event_at_chunk_boundary_inside_quoted_record(
    tmp_path, monkeypatch,
):
    from threading import Event

    from services import perf_chart_data as charts

    _write(tmp_path / "fps.csv", 'datetime,activity window,fps\n1,"two\nlines",50\n'
           '2,next,51\n3,last,52\n')
    from types import SimpleNamespace

    stopped = Event()
    expected = charts.load_result_metrics(str(tmp_path))
    assert not stopped.is_set()
    _write(tmp_path / "fps.csv", 'datetime,activity window,fps\n1,"two\nlines",50\n'
           '2,next,"51"\n3,last,52\n4,missing,\n')
    native = charts.native_backend()
    calls = []

    class Reader:
        def __init__(self, *args):
            self.reader = native.metric_reader(*args)

        def __getattr__(self, name):
            return getattr(self.reader, name)

        def feed(self, chunk, **options):
            calls.append(self.reader.feed(chunk, **options))
            if len(calls) == 2:
                stopped.set()
            return calls[-1]

    with monkeypatch.context() as context:
        context.setattr(charts, "_CHUNK_CHARS", 18)
        context.setattr(charts, "native_backend", lambda: SimpleNamespace(metric_reader=Reader))
        assert charts.load_result_metrics(str(tmp_path), cancelled=stopped) == {}
        assert stopped.is_set()
        assert calls == [0, 0]
    assert charts.load_result_metrics(str(tmp_path), cancelled=Event()) == expected
    assert expected["fps"].values == [(0, 50), (1, 51), (2, 52)]


@pytest.mark.parametrize("compatible", [False, True])
def test_streaming_metrics_open_each_csv_once_and_bound_summary_memory(
    result_dir, monkeypatch, compatible,
):
    from pathlib import Path
    from types import SimpleNamespace

    from services import perf_chart_data as module
    from tests.metric_reference import stream_reference

    real_open = Path.open
    opened = []
    native = module.native_backend()
    calls = {"feed": 0, "add_sample": 0, "take": 0}
    _write(result_dir / "traffic.csv", "datetime,device_total(KB),device_receive(KB),"
           "device_transport(KB)\n" + "".join(f"{i},{i},1,2\n" for i in range(20000)))

    def open_file(path, *args, **kwargs):
        opened.append(path.name)
        return real_open(path, *args, **kwargs)

    class ObservedReader:
        def __init__(self, time_index, positions, limit, field_limit):
            assert limit == module.MAX_METRIC_POINTS
            self.reader = native.metric_reader(time_index, positions, limit, field_limit)

        def __getattr__(self, name):
            return getattr(self.reader, name)

        def feed(self, lines, **options):
            consumed = self.reader.feed(lines, **options)
            calls["feed"] += consumed
            return consumed

        def add_sample(self, stamp, values):
            calls["add_sample"] += 1
            self.reader.add_sample(stamp, values)

        def take(self, eof, origin):
            assert eof
            calls["take"] += 1
            series = self.reader.take(eof, origin)
            assert all(len(values) <= module.MAX_METRIC_POINTS for values in series)
            return series

    monkeypatch.setattr(Path, "open", open_file)
    backend = SimpleNamespace(metric_reader=ObservedReader)
    monkeypatch.setattr(module, "native_backend", lambda: backend)
    cancel = (lambda: False) if compatible else None
    metrics = load_result_metrics(str(result_dir), cancelled=cancel)
    assert sorted(opened) == ["cpuinfo.csv", "fps.csv", "meminfo.csv", "traffic.csv"]
    # 每次归并前后的实际缓存上限由 Rust samples_use_the_same_bounded_storage_as_batches
    # 和 summary_is_bounded_even_across_partial_batches 在累积器内逐点检查。
    assert calls == {"feed": 20006, "add_sample": 0, "take": 4}
    assert metrics["traffic_total"].values == stream_reference(
        [(i, i) for i in range(20000)], module.MAX_METRIC_POINTS,
    )
    assert all(len(series.values) <= module.MAX_METRIC_POINTS for series in metrics.values())


def test_cancelled_streaming_load_does_not_publish_partial_metrics(result_dir):
    calls = [0]
    def cancelled():
        calls[0] += 1
        return calls[0] > 3
    assert load_result_metrics(str(result_dir), cancelled=cancelled) == {}


def test_callback_cancellation_checks_logical_rows_and_never_takes_partial_values(
    tmp_path, monkeypatch,
):
    from types import SimpleNamespace

    from services import perf_chart_data as charts

    path = tmp_path / "fps.csv"
    _write(path, 'datetime,window,fps\n1,"a\nb",51\nbad,test,80\n2,x,60\n3,x,59\n')
    seen = []
    checks = []
    native = charts.native_backend()

    def reader(*args):
        parser = native.metric_reader(*args)

        def feed(lines, **options):
            count = parser.feed(lines, **options)
            # 每一次输入至多终结一条逻辑记录。由探针单独提取本次已生效的点。
            if count:
                seen.extend((stamp, [value]) for stamp, value in parser.take(False)[0])
            return count

        return SimpleNamespace(feed=feed, missing_time=parser.missing_time,
                               take=lambda *_: pytest.fail("取消后不交付部分点列"))

    def cancelled():
        checks.append(len(seen))
        return len(checks) == 3

    monkeypatch.setattr(charts, "native_backend", lambda: SimpleNamespace(metric_reader=reader))
    monkeypatch.setattr(charts, "_CHUNK_CHARS", 1)
    assert charts._read_file(path, {"fps": "fps"}, cancelled) is None
    assert checks == [0, 1, 1]
    assert seen == [(1, [51])]


def test_missing_time_column_reports_error_instead_of_inventing_seconds(tmp_path):
    _write(tmp_path / "cpuinfo.csv", "device_cpu_rate%\n10\n20\n")
    series = parse_cpu_series(str(tmp_path))["cpu"]
    assert series.values == []
    assert series.error == "time column missing"
    assert load_result_metrics(str(tmp_path)) == {}


@pytest.mark.ui
@pytest.mark.parametrize("fallback", [None, "no_numpy", "unsupported_binding"])
def test_chart_ranges_use_displayed_points_without_reading_them_back(
    monkeypatch, qt_application, fallback,
):
    from PySide6.QtCharts import QLineSeries
    from PySide6.QtCore import Qt

    from gui.widgets.perf_chart_view import PerfChartView

    def unexpected_readback(_series):
        pytest.fail("坐标范围应复用绘制数据")

    def unsupported_binding(series, _xs, _ys):
        series.append(0, 0)
        raise TypeError("当前绑定不支持 NumPy")

    data = {"mem_free": [(9, 42), (1, -20)], "mem_total": [(3, 100), (2, 42)]}
    view = PerfChartView()
    try:
        with monkeypatch.context() as patch:
            if fallback == "no_numpy":
                patch.setattr("gui.widgets.perf_chart_view.np", None)
            elif fallback == "unsupported_binding":
                patch.setattr(QLineSeries, "replaceNp", unsupported_binding, raising=False)
            patch.setattr(QLineSeries, "points", unexpected_readback)
            view.set_series(data)
        x_axis, = view._chart.axes(Qt.Orientation.Horizontal)
        y_axis, = view._chart.axes(Qt.Orientation.Vertical)
        assert x_axis.min() <= 1 and x_axis.max() >= 9
        assert y_axis.min() <= -20 and y_axis.max() >= 100
        for series in view._chart.series():
            assert [(pt.x(), pt.y()) for pt in series.points()] == data[series.name()]
    finally:
        view.deleteLater()


@pytest.mark.ui
def test_chart_axes_cover_each_unit_and_all_time_values(qt_application):
    from PySide6.QtCore import Qt

    from gui.widgets.perf_chart_view import PerfChartView
    view = PerfChartView()
    view.set_series({"cpu": [(0, 50), (5, 80)], "mem_total": [(10, 10000), (20, 12000)]})
    for series in view._chart.series():
        axes = view._chart.axes(Qt.Orientation.Vertical, series)
        assert len(axes) == 1
        assert axes[0].titleText()
        assert all(axes[0].min() <= point.y() <= axes[0].max() for point in series.points())
    horizontal = view._chart.axes(Qt.Orientation.Horizontal)
    assert len(horizontal) == 1 and horizontal[0].max() >= 20
    assert len(view._chart.axes(Qt.Orientation.Vertical)) == 2
    view.deleteLater()


@pytest.mark.ui
@pytest.mark.parametrize("initial_theme", ["Light", "Dark"])
def test_chart_axis_titles_follow_theme_round_trip(qt_application, initial_theme):
    from PySide6.QtGui import QColor

    from gui.styles import BaseStyles
    from gui.widgets.perf_chart_view import PerfChartView

    BaseStyles.switch_theme(initial_theme)
    view = PerfChartView()
    view.set_series({"cpu": [(0, 50), (5, 80)], "mem_total": [(0, 10000), (5, 12000)]})
    other_theme = "Dark" if initial_theme == "Light" else "Light"
    try:
        for theme_name in (other_theme, initial_theme, other_theme):
            BaseStyles.switch_theme(theme_name)
            view._sync_theme_state()
            qt_application.processEvents()

            axes = view._chart.axes()
            assert len(axes) == 3
            expected = QColor(BaseStyles.color("TEXT_SECONDARY"))
            assert all(axis.titleText() for axis in axes)
            assert all(axis.titleBrush().color() == expected for axis in axes)
    finally:
        view.deleteLater()


@pytest.mark.ui
@pytest.mark.parametrize("width", [500, 1100])
def test_chart_axis_title_font_follows_size_round_trip(monkeypatch, qt_application, width):
    from gui.styles import BaseStyles, FontRole
    from gui.widgets.perf_chart_view import PerfChartView
    from tests.ui_geometry_helpers import wait_for_stable_geometry

    view = PerfChartView()
    view.set_series({"cpu": [(0, 50), (5, 80)], "mem_total": [(0, 10000), (5, 12000)]})
    view.resize(width, 500)
    view.show()
    try:
        for size in (12, 22, 12):
            monkeypatch.setattr(BaseStyles, "DEFAULT_FONT_SIZE", size)
            view._sync_theme_state()
            wait_for_stable_geometry(qt_application, (view, view._chart_view))
            expected = BaseStyles.font_for_role(FontRole.UI_SMALL)
            for axis in view._chart.axes():
                assert axis.titleFont() == expected
                assert axis.labelsFont() == expected
                assert axis.isTitleVisible() and axis.titleText()
                assert not axis.labelsTruncated(), (size, axis.titleText(), view._chart.plotArea())
            assert view._chart.plotArea().width() >= 240
            scroll = view._chart_scroll.horizontalScrollBar()
            scroll.setValue(scroll.maximum())
            assert scroll.value() == scroll.maximum()
    finally:
        view.close()
        view.deleteLater()


@pytest.mark.ui
def test_narrow_large_font_chart_keeps_all_units_accessible(monkeypatch, qt_application):
    from PySide6.QtCore import Qt

    from gui.styles import BaseStyles
    from gui.widgets.perf_chart_view import PerfChartView

    monkeypatch.setattr(BaseStyles, "DEFAULT_FONT_SIZE", 22)
    view = PerfChartView()
    view.set_series({
        "cpu": [(0, 50), (20, 80)], "mem_total": [(0, 10000), (20, 12000)],
        "mem_free": [(0, 5000), (20, 4000)], "fps": [(0, 60), (20, 55)],
        "jank": [(0, 0), (20, 3)], "traffic_total": [(0, 100), (20, 300)],
        "traffic_rx": [(0, 60), (20, 200)], "traffic_tx": [(0, 40), (20, 100)],
    })
    view.resize(500, 420)
    view.show()
    qt_application.processEvents()
    try:
        assert view.width() == 500
        assert len(view._chart.axes(Qt.Orientation.Vertical)) == 5
        assert len(view._chart.series()) == 8
        assert view._chart.plotArea().width() >= 240
        scroll = view._chart_scroll.horizontalScrollBar()
        assert scroll.maximum() > 0
        scroll.setValue(scroll.maximum())
        assert scroll.value() == scroll.maximum()
        assert all(marker.label() for marker in view._chart.legend().markers())
        assert not any(axis.labelsTruncated() for axis in view._chart.axes())
    finally:
        view.close()
        view.deleteLater()


@pytest.mark.ui
def test_perf_chart_view_set_clear_and_reload(app_holder=None):
    application = QApplication.instance() or QApplication([])
    from gui.widgets.perf_chart_view import PerfChartView

    view = PerfChartView()
    view.set_series({"cpu": [(0.0, 10.0), (1.0, 20.0)], "fps": [(0.0, 60.0)]})
    assert view.has_data() is True
    first_count = len(view._chart.series())
    # 重复加载不累积旧序列
    view.set_series({"cpu": [(0.0, 5.0)]})
    assert len(view._chart.series()) == 1
    assert first_count == 2
    view.clear()
    assert view.has_data() is False
    assert len(view._chart.series()) == 0
    view.deleteLater()
    application.processEvents()
