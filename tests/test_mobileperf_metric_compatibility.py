"""覆盖 Android 指标输出变体与历史 CSV 的真实解析边界。"""

import csv
import datetime
import queue
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from mobileperf.android import fps, trafficstats
from mobileperf.android.fps import SurfaceStatsCollector
from mobileperf.android.globaldata import RuntimeData
from mobileperf.android.trafficstats import NetDevInfo, TrafficCollecor
from mobileperf.common import utils
from services.perf_chart_data import load_result_metrics, parse_fps_series

OLD_HEADER = (
    "Flags,IntendedVsync,Vsync,OldestInputEvent,NewestInputEvent,HandleInputStart,"
    "AnimationStart,PerformTraversalsStart,DrawStart,SyncQueued,SyncStart,"
    "IssueDrawCommandsStart,SwapBuffers,FrameCompleted,"
)
NEW_HEADER = (
    "Flags,FrameTimelineVsyncId,IntendedVsync,Vsync,InputEventId,HandleInputStart,"
    "AnimationStart,PerformTraversalsStart,DrawStart,FrameDeadline,FrameStartTime,"
    "FrameInterval,WorkloadTarget,SyncQueued,SyncStart,IssueDrawCommandsStart,"
    "SwapBuffers,FrameCompleted,DequeueBufferDuration,QueueBufferDuration,"
    "GpuCompleted,SwapBuffersCompleted,DisplayPresentTime,CommandSubmissionCompleted,"
)
OLD_ROW = "0,1000000000,1001000000,0,0,0,0,0,0,0,0,0,1009000000,1015000000,"
NEW_ROW = (
    "0,77,1000000000,1001000000,0,0,0,0,0,1016666666,1000000000,16666666,0,"
    "1005000000,1006000000,1007000000,1009000000,1015000000,0,0,0,0,0,0,"
)


def _window(header, row, name="com.example/.Main"):
    return f"Window: {name}\n---PROFILEDATA---\n{header}\n{row}\n---PROFILEDATA---\n"


def _frames(output):
    def query(command):
        if command == "dumpsys SurfaceFlinger --latency 'com.example/.Main'":
            return "16666666\n"
        assert command == "dumpsys gfxinfo 'com.example' framestats"
        return output

    collector = SurfaceStatsCollector(SimpleNamespace(adb=SimpleNamespace(
        get_sdk_version=lambda: 34, run_shell_cmd=query,
    )), 1, "com.example", None, 166)
    collector.focus_window = "com.example/.Main"
    return collector._get_surfaceflinger_frame_data()


@pytest.mark.parametrize("header,row", [(OLD_HEADER, OLD_ROW), (NEW_HEADER, NEW_ROW)],
                         ids=["legacy", "frame-timeline"])
def test_gfxinfo_columns_follow_field_names_across_android_versions(header, row):
    period, frames = _frames(_window(header, row))

    assert period == 0.016666666
    assert frames == [[1.0, 1.001, 1.015]]


def test_gfxinfo_matches_whole_window_and_never_combines_other_windows():
    output = _window(OLD_HEADER, OLD_ROW.replace("1001000000", "1002000000"),
                     "com.example/.MainPopup")
    output += _window(NEW_HEADER, NEW_ROW)
    output += _window(OLD_HEADER, OLD_ROW, "com.example/.Other")

    assert _frames(output)[1] == [[1.0, 1.001, 1.015]]


@pytest.mark.parametrize("reverse", [False, True])
def test_gfxinfo_rejects_multiple_matching_windows_even_if_separated(reverse):
    segments = [
        _window(OLD_HEADER, OLD_ROW),
        _window(NEW_HEADER, NEW_ROW, "com.example/.MainPopup"),
        _window(NEW_HEADER, NEW_ROW.replace("1015000000", "1025000000")),
    ]
    if reverse:
        segments.reverse()
    assert _frames("".join(segments)) == (None, None)


@pytest.mark.parametrize("output", [
    _window(OLD_HEADER, OLD_ROW).rsplit("---PROFILEDATA---", 1)[0],
    _window(OLD_HEADER, OLD_ROW).rsplit("---PROFILEDATA---", 1)[0]
    + _window(NEW_HEADER, NEW_ROW, "com.example/.Other"),
    _window(OLD_HEADER, OLD_ROW) + _window(NEW_HEADER, NEW_ROW).split("\n", 1)[1],
    _window(OLD_HEADER + "Vsync", OLD_ROW + "1001000000"),
], ids=["truncated", "before-another-window", "two-profiles", "duplicate-column"])
def test_gfxinfo_requires_one_complete_unambiguous_profile(output):
    assert _frames(output) == (None, None)


@pytest.mark.parametrize("newline", ["\r", "\r\n", "\n", "\x85", "\u2028"])
def test_gfxinfo_preserves_splitlines_and_decimal_fields(newline):
    output = _window(
        " FrameCompleted ,Vsync,Flags,IntendedVsync",
        "1_015_000_000, +1001000000 ,0,1000000000",
    )
    assert _frames(output.replace("\n", newline)) == (
        0.016666666, [[1.0, 1.001, 1.015]],
    )


def test_gfxinfo_initial_inner_activity_keeps_literal_window_name(monkeypatch, tmp_path):
    component = "com.example/.Main$Inner"
    commands = []

    def query(command):
        commands.append(command)
        if "--latency-clear" in command:
            return ""
        if "--latency" in command:
            return "16666666\n"
        return _window(NEW_HEADER, NEW_ROW, component)

    adb = SimpleNamespace(
        run_shell_cmd=query, get_sdk_version=lambda: 34, get_focus_activity=lambda: component,
    )
    collector = SurfaceStatsCollector(SimpleNamespace(adb=adb), 1, "com.example", None, 166)
    monkeypatch.setattr(RuntimeData, "require_result_dir", lambda: str(tmp_path))
    monkeypatch.setattr(collector, "_collector_thread", lambda: None)
    monkeypatch.setattr(collector, "_calculator_thread", lambda *_: None)
    try:
        collector.start("test-start")
        assert collector._get_surfaceflinger_frame_data()[1] == [[1.0, 1.001, 1.015]]
        assert f"dumpsys SurfaceFlinger --latency '{component}'" in commands
    finally:
        collector.stop()


def _prepare_fps(monkeypatch, tmp_path, adb, *, legacy=False):
    collector = SurfaceStatsCollector(
        SimpleNamespace(adb=adb), 1, "com.example", None, 166, use_legacy=legacy,
    )
    # 只拦截线程调度，采集与计算按指定顺序执行，避免样本覆盖或依赖真实时间。
    collector.data_queue = queue.Queue()
    monkeypatch.setattr(RuntimeData, "require_result_dir", lambda: str(tmp_path))
    monkeypatch.setattr(fps, "threading", SimpleNamespace(Thread=Mock()))
    collector.start("test-start")
    return collector


def _collect_fps_intervals(collector, count):
    def wait(_seconds):
        nonlocal count
        count -= 1
        if count <= 0:
            collector.stop_event.set()

    collector.stop_event.wait = wait
    collector._collector_thread()


@pytest.mark.parametrize("existing", [True, False], ids=["history", "empty"])
def test_fps_start_uses_read_only_baseline_before_counting_new_frames(
    monkeypatch, tmp_path, existing,
):
    calls = []
    history = "0,1000000000,1001000000,1015000000" if existing else ""
    frames = ["0,2000000000,2000000000,2015000000", "0,2020000000,2020000000,2035000000"]
    tables = [history, "\n".join([history, *frames])]

    def query(command):
        calls.append(command)
        if "gfxinfo" in command:
            return _window("Flags,IntendedVsync,Vsync,FrameCompleted", tables.pop(0))
        return "" if "--latency-clear" in command else "16666666\n"

    adb = SimpleNamespace(
        run_shell_cmd=query, get_sdk_version=lambda: 34,
        get_focus_activity=lambda: "com.example/.Main",
    )
    collector = _prepare_fps(monkeypatch, tmp_path, adb)
    _collect_fps_intervals(collector, 2)
    collector._calculator_thread("test-start", str(tmp_path))
    assert not any("--latency-clear" in command for command in calls)
    with (tmp_path / "fps.csv").open(encoding="utf-8") as stream:
        assert [(row["fps"], row["jank"]) for row in csv.DictReader(stream)] == [("50", "0")]


@pytest.mark.parametrize("focus", ["", "com.example.other/.Main"])
def test_fps_start_waits_for_target_without_touching_other_apps(monkeypatch, tmp_path, focus):
    adb = SimpleNamespace(run_shell_cmd=Mock(return_value=""), get_focus_activity=lambda: focus)
    collector = _prepare_fps(monkeypatch, tmp_path, adb)
    _collect_fps_intervals(collector, 1)
    adb.run_shell_cmd.assert_not_called()
    assert not collector.use_legacy_method


@pytest.mark.parametrize("explicit", [True, False])
def test_fps_preserves_explicit_and_unsupported_legacy_start(monkeypatch, tmp_path, explicit):
    def query(command):
        return "Result: Parcel(0000000a)" if command.startswith("service") else "Unknown option"

    adb = SimpleNamespace(
        run_shell_cmd=Mock(side_effect=query), get_focus_activity=lambda: "com.example/.Main",
    )
    collector = _prepare_fps(monkeypatch, tmp_path, adb, legacy=explicit)
    assert collector.use_legacy_method and collector.surface_before["page_flip_count"] == 10
    assert not any("--latency-clear" in call.args[0] for call in adb.run_shell_cmd.call_args_list)
    if explicit:
        adb.run_shell_cmd.assert_called_once_with("service call SurfaceFlinger 1013")


def test_fps_delayed_unsupported_probe_uses_only_legacy_columns(monkeypatch, tmp_path):
    focus = iter(("", "com.example/.Main"))
    responses = iter(("", "Unknown option --latency"))
    adb = SimpleNamespace(
        get_focus_activity=lambda: next(focus, "com.example/.Main"), get_sdk_version=lambda: 25,
        run_shell_cmd=lambda command: next(responses, ""),
    )
    collector = _prepare_fps(monkeypatch, tmp_path, adb)
    assert not collector.use_legacy_method
    start = datetime.datetime(2026, 9, 29, 12)
    samples = [
        {"timestamp": start + datetime.timedelta(seconds=n), "page_flip_count": 20 * n}
        for n in (1, 2)
    ]
    collector._get_surface_stats_legacy = lambda: samples.pop(0) if samples else None
    _collect_fps_intervals(collector, 6)
    collector._calculator_thread("test-start", str(tmp_path))
    assert collector.use_legacy_method
    with (tmp_path / "fps.csv").open(encoding="utf-8") as stream:
        header, row = list(csv.reader(stream))
    assert header == ["datetime", "fps"] and row == ["2026_09_29_12_00_02", "20"]


def test_fps_unknown_sdk_cannot_consume_the_target_history_baseline(monkeypatch, tmp_path):
    versions = iter((0, 34))
    calls = []

    def query(command):
        calls.append(command)
        if "gfxinfo" in command:
            return _window(OLD_HEADER, OLD_ROW)
        return "16666666\n"

    adb = SimpleNamespace(
        get_sdk_version=lambda: next(versions, 34), run_shell_cmd=query,
        get_focus_activity=lambda: "com.example/.Main",
    )
    collector = _prepare_fps(monkeypatch, tmp_path, adb)
    _collect_fps_intervals(collector, 2)
    assert sum("gfxinfo" in cmd for cmd in calls) == 1
    assert collector.last_timestamp == 1.001
    assert collector.data_queue.get_nowait() == "Stop"


@pytest.mark.parametrize("output", [
    _window(OLD_HEADER, OLD_ROW, "com.example/.MainPopup"),
    _window("", OLD_ROW),
    _window(OLD_HEADER.replace("FrameCompleted", "UnsupportedCompleted"), OLD_ROW),
    "Window: com.example/.Main\n" + _window(OLD_HEADER, OLD_ROW, "com.example/.Other"),
], ids=["prefix-window", "no-header", "missing-column", "next-window"])
def test_gfxinfo_missing_target_or_required_header_is_unavailable(output):
    assert _frames(output) == (None, None)


@pytest.mark.parametrize("invalid_row", [
    OLD_ROW.replace("1015000000", "9223372036854775807"),
    OLD_ROW.replace("1001000000", "9223372036854775807"),
    OLD_ROW.replace("1015000000", "0"),
    OLD_ROW.replace("1015000000", "999000000"),
    OLD_ROW.replace("1001000000", "not-ready"),
    "0,1000000000,1001000000,",
    OLD_ROW.replace("0,1000000000", "1,1000000000", 1),
], ids=["pending-completed", "pending-vsync", "zero-completed", "reverse-time",
        "non-numeric", "short-row", "flagged"])
def test_gfxinfo_skips_incomplete_and_malformed_frames_without_losing_valid_rows(invalid_row):
    assert _frames(_window(OLD_HEADER, invalid_row + "\n" + OLD_ROW))[1] == [[1.0, 1.001, 1.015]]
    assert _frames(_window(OLD_HEADER, invalid_row)) == (None, None)


def test_gfxinfo_empty_valid_profile_remains_an_empty_sample():
    assert _frames(_window(NEW_HEADER, "")) == (0.016666666, [])


@pytest.mark.parametrize("row", [
    "0,1000000000,1001000000,",
    OLD_ROW.replace("1001000000", "not-ready"),
], ids=["truncated", "non-numeric"])
def test_gfxinfo_only_malformed_rows_are_unavailable_instead_of_zero_fps(row):
    assert _frames(_window(OLD_HEADER, row)) == (None, None)


def test_fps_delayed_writer_keeps_window_and_does_not_bridge_activity_switch(tmp_path):
    collector = SurfaceStatsCollector(None, 1, "com.example", None, 166)
    collector.focus_window = "com.example/.First"
    collector.get_focus_activity = lambda: "com.example/.Second"
    # 暂存所有样本，模拟计算线程在切换后才排空；第二个窗口也返回了一个已见时间戳。
    collector.data_queue = queue.Queue()
    samples = [
        (0.02, [[1, 1, 1], [1.02, 1.02, 1.02]]),
        (None, None),
        (0.02, [[1.02, 1.02, 1.02], [10, 10, 10], [10.02, 10.02, 10.02]]),
        (0.02, []),
    ]
    def read_latency(_command):
        period, values = samples.pop(0)
        if period is None:
            return ""
        return "20000000\n" + "".join(
            " ".join(str(round(x * 1e9)) for x in row) + "\n" for row in values
        )

    collector.device = SimpleNamespace(adb=SimpleNamespace(
        get_sdk_version=lambda: 25, run_shell_cmd=read_latency,
    ))
    collector.stop_event.wait = lambda _: None if samples else collector.stop_event.set()
    collector._collector_thread()
    collector._calculator_thread("test-start", str(tmp_path))

    with (tmp_path / "fps.csv").open(encoding="utf-8") as stream:
        rows = [(row["activity window"], row["fps"], row["jank"]) for row in csv.DictReader(stream)]
    assert rows == [
        ("com.example/.First", "50", "0"),
        ("com.example/.Second", "50", "0"),
        ("com.example/.Second", "0", "0"),
    ]


@pytest.mark.parametrize("stop_at", ["sdk", "latency", "gfxinfo"])
def test_fps_stop_does_not_submit_followup_queries(stop_at):
    calls = []

    def query(stage, value):
        calls.append(stage)
        if stage == stop_at:
            collector.stop_event.set()
        return value

    adb = SimpleNamespace(
        get_sdk_version=lambda: query("sdk", 34),
        run_shell_cmd=lambda cmd: (
            query("gfxinfo", "") if "gfxinfo" in cmd else query("latency", "16666666\n")
        ),
        get_focus_activity=lambda: query("focus", "com.example/.Main"),
    )
    collector = SurfaceStatsCollector(SimpleNamespace(adb=adb), 0, "com.example", None, 166)
    collector.focus_window = "com.example/.Main"
    collector._collector_thread()
    stages = ["sdk", "latency", "gfxinfo"]
    assert calls == stages[:stages.index(stop_at) + 1]


@pytest.mark.parametrize("next_window", [None, "com.example/.Other"])
def test_fps_lost_focus_during_gfxinfo_discards_the_late_frames(next_window):
    """窗口已失效时不能把晚到的帧交给原生解析器或记入新窗口。"""
    def reply(cmd):
        if "gfxinfo" not in cmd:
            return "16666666\n"
        collector.focus_window = next_window
        return _window(NEW_HEADER, NEW_ROW) + _window(NEW_HEADER, NEW_ROW, "com.example/.Other")

    adb = SimpleNamespace(get_sdk_version=lambda: 34, run_shell_cmd=reply)
    collector = SurfaceStatsCollector(SimpleNamespace(adb=adb), 1, "com.example", None, 166)
    collector.focus_window = "com.example/.Main"
    assert collector._get_surfaceflinger_frame_data() == (None, None)


def test_fps_cancelled_during_gfxinfo_discards_the_late_frames():
    def reply(cmd):
        if "gfxinfo" not in cmd:
            return "16666666\n"
        collector.stop_event.set()
        return _window(NEW_HEADER, NEW_ROW)

    adb = SimpleNamespace(get_sdk_version=lambda: 34, run_shell_cmd=reply)
    collector = SurfaceStatsCollector(SimpleNamespace(adb=adb), 1, "com.example", None, 166)
    collector.focus_window = "com.example/.Main"
    assert collector._get_surfaceflinger_frame_data() == (None, None)


@pytest.mark.parametrize("first,second", [
    ("2026-09-29 12:00:59", "2026-09-29 12:01:00"),
    ("2026-09-29 23:59:59", "2026-09-30 00:00:00"),
    ("2026-12-31 23:59:59", "2027-01-01 00:00:00"),
], ids=["minute", "midnight", "year"])
def test_legacy_fps_writer_dates_share_real_seconds_with_other_metrics(
    monkeypatch, tmp_path, first, second,
):
    moments = [datetime.datetime.fromisoformat(value) for value in (first, second)]
    # 两条样本延迟到同一秒才写入，时间轴仍应使用各自的采样时刻。
    written_times = iter([moments[-1].timestamp() + 2] * 2)
    monkeypatch.setattr(utils, "time", SimpleNamespace(
        time=lambda: next(written_times), localtime=time.localtime, strftime=time.strftime,
    ))
    collector = SurfaceStatsCollector(None, 0, "com.example", None, 166, use_legacy=True)
    collector.surface_before = {"timestamp": moments[0] - datetime.timedelta(seconds=1),
                                "page_flip_count": 0}
    collector.data_queue = queue.Queue()
    for index, moment in enumerate(moments, 1):
        collector.data_queue.put({"timestamp": moment, "page_flip_count": index * 60})
    collector.data_queue.put("Stop")
    RuntimeData.begin_run()
    RuntimeData.package_save_path = str(tmp_path)
    try:
        collector._calculator_thread("unused-start")
    finally:
        RuntimeData.end_run()
    (tmp_path / "cpuinfo.csv").write_text(
        f"datetime,device_cpu_rate%\n{first},10\n{second},20\n", encoding="utf-8",
    )

    assert parse_fps_series(str(tmp_path))["fps"].values == [(0.0, 60.0), (1.0, 60.0)]
    metrics = load_result_metrics(str(tmp_path))
    assert metrics["fps"].values == [(0.0, 60.0), (1.0, 60.0)]
    assert metrics["cpu"].values == [(0.0, 10.0), (1.0, 20.0)]


def test_invalid_underscore_date_is_not_reinterpreted_as_numeric_timestamp(tmp_path):
    (tmp_path / "fps.csv").write_text(
        "datetime,fps\n2026_13_01_00_00_00,10\n2026_09_29_12_00_00,60\n",
        encoding="utf-8",
    )

    assert parse_fps_series(str(tmp_path))["fps"].values == [(0.0, 60.0)]


@pytest.mark.parametrize("unavailable", ["", "Result: Parcel(NULL)"])
def test_legacy_fps_recovers_from_missing_baseline_and_counter_reset(tmp_path, unavailable):
    device = SimpleNamespace(adb=SimpleNamespace(run_shell_cmd=lambda _: unavailable))
    collector = SurfaceStatsCollector(device, 0, "com.example", None, 166, use_legacy=True)
    collector.surface_before = collector._get_surface_stats_legacy()
    assert collector.surface_before is None
    collector.data_queue = queue.Queue()
    start = datetime.datetime(2026, 9, 29, 12)
    for offset, count in [(0, 100), (1, 143), (2, 3), (2, 7), (3, 37)]:
        collector.data_queue.put({
            "timestamp": start + datetime.timedelta(seconds=offset), "page_flip_count": count,
        })
    collector.data_queue.put("Stop")
    RuntimeData.begin_run()
    RuntimeData.package_save_path = str(tmp_path)
    try:
        collector._calculator_thread("test-start")
    finally:
        RuntimeData.end_run()

    with (tmp_path / "fps.csv").open(encoding="utf-8") as stream:
        assert [row["fps"] for row in csv.DictReader(stream)] == ["43", "30"]


def _interface(name, rx, tx):
    return f"{name}:{rx} 0 0 0 0 0 0 0 {tx} 0 0 0 0 0 0 0\n"


def test_netdev_counts_supported_physical_interfaces_without_virtual_duplicates():
    source = _interface("wlan0", 100, 200) + _interface("wlan1", 10, 20)
    source += _interface("rmnet0", 1, 2) + _interface("rmnet_data0", 300, 400)
    source += _interface("rmnet_data1", 30, 40)
    for name in ("lo", "tun0", "v4-rmnet_data0", "dummy0", "rmnet_ipa0", "unknown0"):
        source += _interface(name, 99999, 99999)

    info = NetDevInfo(source)

    assert (info.wifi_rx, info.wifi_tx, info.wifi_total) == (110, 220, 330)
    assert (info.mobile_rx, info.mobile_tx, info.mobile_total) == (331, 442, 773)
    assert (info.rx, info.tx, info.total) == (441, 662, 1103)


@pytest.mark.parametrize("unavailable", [
    _interface("unknown0", 1024, 2048),
    _interface("tun0", 1024, 2048),
    "wlan0: 100 0 0 0\n",
    _interface("wlan0", "invalid", 100),
    _interface("wlan0", -1, 100),
    _interface("wlan0", 0, 0) + _interface("rmnet_data0", "invalid", 2048),
    _interface("rmnet_data0", "invalid", 2048) + _interface("wlan0", 0, 0),
], ids=["unknown", "vpn", "short-row", "non-numeric", "negative",
        "partial-mobile-after-wifi", "partial-mobile-before-wifi"])
def test_device_traffic_unavailable_interfaces_do_not_write_false_zero_baseline(
    monkeypatch, tmp_path, unavailable,
):
    clock = [0.0]
    monkeypatch.setattr(trafficstats, "time", SimpleNamespace(time=lambda: clock[0]))
    responses = iter([unavailable, _interface("rmnet_data0", 1024, 2048),
                      _interface("rmnet_data0", 3072, 3072)])
    collector = TrafficCollecor(SimpleNamespace(adb=SimpleNamespace(
        get_sdk_version=lambda: 34, run_shell_cmd=lambda _command: next(responses),
    )), [], interval=1, timeout=3)
    collector._stop_event.wait = lambda seconds: clock.__setitem__(0, clock[0] + seconds)
    RuntimeData.begin_run()
    RuntimeData.package_save_path = str(tmp_path)
    try:
        collector.get_traffic_with_dev()
    finally:
        RuntimeData.end_run()

    with (tmp_path / "traffic.csv").open(encoding="utf-8", newline="") as stream:
        rows = list(csv.reader(stream))
    assert len(rows) == 3
    assert rows[1][1:] == ["0.0", "0.0", "0.0"]
    assert rows[2][1:] == ["3.0", "2.0", "1.0"]


def test_frame_batches_keep_high_watermark_and_write_sorted_fps_to_csv_and_curve(tmp_path):
    groups = [[960, 980], [1000, 1020], [1040, 1040, 1060], [1100, 1080], [1100, 1120]]
    accepted = []

    def query(command):
        if "gfxinfo" not in command:
            return "20000000\n"
        rows = "\n".join(
            f"0,{t * 1000000},{t * 1000000},{t * 1000000 + 4000000}" for t in groups.pop(0)
        )
        return _window("Flags,IntendedVsync,Vsync,FrameCompleted", rows)

    adb = SimpleNamespace(get_sdk_version=lambda: 34, run_shell_cmd=query)
    collector = SurfaceStatsCollector(SimpleNamespace(adb=adb), 1, "com.example", None, 166)
    collector.focus_window = "com.example/.Main"
    collector._awaiting_baseline = True
    collector.data_queue = queue.Queue()

    def wait(_interval):
        accepted.append(collector.last_timestamp)
        if not groups or len(accepted) >= 6:
            collector.stop_event.set()

    collector.stop_event.wait = wait
    collector._collector_thread()
    collector.stop_event.wait = lambda _: True
    collector._calculator_thread("test-start", str(tmp_path))
    with (tmp_path / "fps.csv").open(encoding="utf-8") as stream:
        rows = [(row["fps"], row["jank"]) for row in csv.DictReader(stream)]
    assert rows == [("50", "0")] * 4
    assert accepted == [0.98, 1.02, 1.06, 1.1, 1.12]
    assert [y for x, y in load_result_metrics(str(tmp_path))["fps"].values] == [50] * 4


@pytest.mark.parametrize("revoke", ["stop", "refocus"])
def test_frame_result_revoked_while_native_code_runs_is_not_committed(monkeypatch, revoke):
    import _adblab_native as native

    adb = SimpleNamespace(
        get_sdk_version=lambda: 34,
        run_shell_cmd=lambda c: _window(NEW_HEADER, NEW_ROW) if "gfxinfo" in c else "16666666\n",
    )
    collector = SurfaceStatsCollector(SimpleNamespace(adb=adb), 1, "com.example", None, 166)
    collector.focus_window = "com.example/.Main"
    collector.data_queue = queue.Queue()
    collector.stop_event.wait = lambda _: collector.stop_event.set()
    calls = []
    batch = native.SampleMetrics.frame_batch

    def finish(*args):
        result = batch(*args)
        calls.append(result)
        if revoke == "stop":
            collector.stop_event.set()
        else:
            collector.focus_window = "com.example/.Second"
        return result

    monkeypatch.setattr(native.SampleMetrics, "frame_batch", staticmethod(finish))
    collector._collector_thread()
    assert calls == [("sample", 1.001, 1, 1, 0)]
    assert collector.last_timestamp == 0
    assert list(collector.data_queue.queue) == ["Stop"]


def test_frame_conflicts_break_continuity_and_leave_old_watermark(tmp_path):
    packets = [
        "1 1000000000 3\n1 1020000000 3",
        "1 1040000000 3\n2 1040000000 3",
        "1 1080000000 3",
    ]
    adb = SimpleNamespace(
        get_sdk_version=lambda: 25, run_shell_cmd=lambda _: "20000000\n" + packets.pop(0),
    )
    collector = SurfaceStatsCollector(SimpleNamespace(adb=adb), 1, "com.example", None, 166)
    collector.focus_window = "com.example/.Main"
    collector.data_queue = queue.Queue()
    marks = []

    def wait(_seconds):
        marks.append(collector.last_timestamp)
        if not packets or len(marks) > 3:
            collector.stop_event.set()

    collector.stop_event.wait = wait
    collector._collector_thread()
    assert marks == [1.02, 1.02, 1.08]
    collector.stop_event.wait = lambda _: True
    collector._calculator_thread("test-start", str(tmp_path))
    with (tmp_path / "fps.csv").open(encoding="utf-8") as stream:
        assert [row["fps"] for row in csv.DictReader(stream)] == ["50", "1"]
