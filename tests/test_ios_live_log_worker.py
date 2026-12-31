"""iOS 实时日志使用合成记录验证 USB 目标、过滤边界和子进程回收。"""

import sys
from queue import Queue
from types import SimpleNamespace

import pytest

from core.native_backend import native_backend
from gui.features.logcat import ios_worker
from gui.features.logcat.ios_worker import IOSLogWorker, ios_log_process
from gui.features.logcat.worker import LogcatTerminationKind
from services.devices import ios_discovery

UDID = "a" * 8 + "-" + "b" * 16
FIRST = "Dec  7 10:00:00.123456 测试 App(UIKitCore)[13] <Error>: synthetic error"
SECOND = "Dec 7 10:00:01 Other[7] <Info>: synthetic info"


@pytest.mark.parametrize(
    ("platform", "executable"), [("win32", "idevicesyslog.exe"), ("darwin", "idevicesyslog")],
)
def test_command_uses_platform_tool_and_exact_usb_target(
    tmp_path, monkeypatch, platform, executable,
):
    tool = tmp_path / executable
    tool.touch(mode=0o755)
    monkeypatch.setattr(ios_discovery, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(ios_discovery, "bundled_tool_path", lambda *_: "")
    monkeypatch.setattr(ios_discovery.shutil, "which", lambda name: str(tmp_path / name))
    assert IOSLogWorker(UDID)._capture_command() == [str(tool), "-u", UDID, "-x", "--no-colors"]
    with pytest.raises(ValueError):
        IOSLogWorker("ios:display-key")._capture_command()


def test_live_filter_keeps_process_and_severity_across_continuations_and_restarts():
    worker = IOSLogWorker(UDID, package="测试 App")
    assert worker._filtered_line(f"[connected:{UDID}]", 0) is None
    assert worker._filtered_line(FIRST, 0) == (FIRST, "E", 13)
    more = worker._filtered_line("  at example", 0)
    assert more and ios_log_process(more[0]) == "测试 App" and more[1:] == ("E", 13)
    assert worker._filtered_line(SECOND, 0) is None
    assert worker._filtered_line("continuation of Other", 0) is None
    assert worker.update_package("Other")
    assert worker._filtered_line(SECOND, 0) is None
    assert worker._filtered_line(SECOND.replace("[7]", "[9]"), 1)[1:] == ("I", 9)
    assert worker._filtered_line(FIRST, 1) is None
    assert worker.update_package("")
    entry = worker._filtered_line(SECOND + " " + UDID, 2)
    assert entry and entry[0].endswith("[UDID]")
    compact = UDID.replace("-", "").upper()
    assert worker._filtered_line(f"{SECOND} 标识 {compact} / {UDID}", 2) == (
        f"{SECOND} 标识 [UDID] / [UDID]", "I", 7,
    )
    assert worker._filtered_line(f"[disconnected:{UDID}]", 2) is None
    assert worker._filtered_line("Exiting...", 2) is None
    assert not worker.update_package("invalid\nprocess")
    assert worker.filter_generation == 2


def test_continuation_cannot_borrow_a_header_from_an_old_filter():
    worker = IOSLogWorker(UDID)
    assert worker._filtered_line(FIRST, 0)
    assert worker.update_package("测试 App")
    assert worker._filtered_line("old continuation", 1) is None
    assert worker._filtered_line(FIRST, 1)
    assert worker._filtered_line("new continuation", 1)[0].endswith("new continuation")


@pytest.mark.parametrize("identity", [UDID, "d" * 40])
def test_ios_native_batch_preserves_raw_rows_and_masks_before_export(identity):
    worker = IOSLogWorker(identity)
    other = IOSLogWorker("f" * 40)
    head = "Dec\x1c７ 10:00:00 App 名(Kit)[９９９９９９９９９９] <Odd>:"
    raw = head + " 🔋\ud801"
    compact = identity.replace("-", "").upper()
    batch = worker._filtered_batch([
        (0, raw), (0, f"?\ud802? {compact}/{identity}"), (0, f"[connected:{identity}]"),
        (0, "orphan"), (0, SECOND.replace("Other", identity)),
    ])
    assert batch.lines == (
        (raw, "U", 9999999999), (head + " ?\ud802? [UDID]/[UDID]", "U", 9999999999),
        (SECOND.replace("Other", "[UDID]"), "I", 7),
    )
    assert batch.lines[0][0] is raw
    assert batch.ios_processes == ("App 名", "App 名", "")
    assert [ios_log_process(s) for s, _, _ in batch.lines] == list(batch.ios_processes)
    assert other._filtered_line("not my continuation", 0) is None
    store = native_backend().log_store(3)
    store.append(batch.lines, batch.ios_processes)
    frozen = store.export_snapshot()
    store.clear()
    assert frozen.lines(0, 3) == [row[0] for row in batch.lines]


def test_ios_old_batch_is_not_published_if_filter_changes_during_native_parse(monkeypatch):
    worker = IOSLogWorker(UDID)
    decoder = worker._decoder

    def change(*args):
        result = decoder.feed(*args)
        assert worker.update_package("Other")
        return result

    with monkeypatch.context() as patch:
        patch.setattr(worker, "_decoder", SimpleNamespace(feed=change))
        assert not list(worker._filtered_batches([(0, FIRST)]))
    assert worker._filtered_line("old continuation", 1) is None
    assert worker._filtered_line(SECOND, 1) == (SECOND, "I", 7)


def test_ios_history_reuses_masked_senders_until_their_entries_leave(qt_application, monkeypatch):
    from gui.features.logcat import LiveLogcatPage

    worker = IOSLogWorker(UDID)
    content = "\n".join((FIRST, FIRST, "continued", SECOND, SECOND.replace("Other", UDID)))
    monkeypatch.setattr(worker, "_capture_command",
                        lambda: [sys.executable, "-u", "-c", f"print({ascii(content)})"])
    batches = []
    worker.lines_ready.connect(batches.append)
    worker.run()
    assert sum(len(batch.lines) for batch in batches) == 5
    assert UDID not in repr(batches)
    page = LiveLogcatPage(device_ip="ios:test", ios_udid=UDID)
    stream = page._stream_controller
    try:
        with monkeypatch.context() as patch:
            patch.setattr("gui.features.logcat.stream.ios_log_process",
                          lambda _: pytest.fail("已识别的进程不应在界面线程重新解析"))
            page.worker = worker
            for batch in batches:
                page._on_lines(worker, batch)
            page.worker = None
            stream.resize_buffer(4)
            stream._apply_ios_process_filter("测试 App")
            assert stream.visible_lines() == (FIRST, FIRST.split("synthetic")[0] + "continued")
            stream._apply_ios_process_filter("Other")
            assert stream.visible_lines() == (SECOND,)
            stream._clear()
        page._on_line(SECOND, "I", 7)
        stream._apply_ios_process_filter("测试 App")
        assert stream.visible_lines() == ()
    finally:
        page.worker = None
        page.close()


def test_usb_parser_drains_only_available_rows_and_respects_filter_generation(monkeypatch):
    worker = IOSLogWorker(UDID)
    raw = Queue()
    incoming = [(0, FIRST), (1, "old continuation"), (1, SECOND), (1, "new continuation")]
    for item in incoming:
        raw.put(item)
    get = raw.get
    waits = []

    def tracked(block=True, timeout=None):
        if block:
            waits.append(timeout)
        return get(block, timeout)

    monkeypatch.setattr(raw, "get", tracked)
    queued = worker._read_batch(raw, 0.01, worker.BATCH_SIZE)
    assert queued == incoming and waits == [0.01]
    worker.update_package("Other")
    batches = list(worker._filtered_batches(queued))
    assert [row for batch in batches for row in batch.lines] == [
        (SECOND, "I", 7), ("Dec 7 10:00:01 Other[7] <Info>: new continuation", "I", 7),
    ]
    assert [b.generation for b in batches if b.lines] == [1]
    assert [b.ios_processes for b in batches if b.lines] == [("Other", "Other")]


def test_usb_long_first_paint_yields_before_tail_without_splitting_lines(qt_application):
    from gui.features.logcat import LiveLogcatPage
    from tests.ui_geometry_helpers import wait_until

    page = LiveLogcatPage(device_ip="ios:test", ios_udid=UDID)
    try:
        page.resize(1080, 640)
        page.activate()
        rows = [FIRST + str(i) + "行" * 960 for i in range(100)]
        for row in rows:
            page._on_line(row, "E", 13)
        page._stream_controller._flush_pending_lines()
        visible = page.output.toPlainText().splitlines()
        assert 0 < len(visible) < len(rows) and visible == rows[:len(visible)]
        assert page._stream_controller.visible_lines() == tuple(rows)
        wait_until(qt_application, lambda: not page._pending_count)
        assert page.output.toPlainText().splitlines() == rows
    finally:
        page.close()


@pytest.mark.parametrize("state", ["streaming", "eof", "cancelled", "timeout"])
def test_usb_one_paint_can_release_saturated_transport(monkeypatch, state):
    worker = IOSLogWorker(UDID)
    worker._inflight_batches = worker.MAX_INFLIGHT_BATCHES
    batches, waits = [], []
    worker.lines_ready.connect(batches.append)

    def delayed_ack(timeout):
        waits.append(timeout)
        # 模拟长日志在 40 毫秒后画完。不在单测里依赖系统定时器精度。
        if state != "timeout" and timeout >= .040:
            worker.acknowledge_batch()

    monkeypatch.setattr(worker._batch_lock, "wait", delayed_ack)
    if state == "eof":
        worker._stop_event.set()
    elif state == "cancelled":
        worker.request_stop()
    worker._emit_batch([(FIRST, "E", 13)], ios_processes=("测试 App",))
    if state in ("timeout", "cancelled"):
        worker._emit_batch([(SECOND, "I", 7)], ios_processes=("Other",))
        assert not batches and worker._dropped_lines == 2
    else:
        assert [batch.lines for batch in batches] == [((FIRST, "E", 13),)]
        assert worker._dropped_lines == 0
    assert len(waits) == (0 if state == "cancelled" else 1)
    assert all(0 < limit <= worker.BATCH_INTERVAL_SECONDS for limit in waits)
    assert worker._inflight_batches == worker.MAX_INFLIGHT_BATCHES


@pytest.mark.parametrize("prefix", [1, 99, 101])
def test_wrong_device_in_same_read_does_not_drop_the_verified_prefix(
    qt_application, monkeypatch, prefix,
):

    worker = IOSLogWorker(UDID)
    raw = Queue()
    for text in (*[FIRST] * prefix, f"[connected:{'c' * 40}]", SECOND):
        raw.put((0, text))
    monkeypatch.setattr("gui.features.logcat.worker.Queue", lambda **kw: raw)
    monkeypatch.setattr(worker, "_capture_command", lambda: [sys.executable, "-c", "pass"])
    batches, ended = [], []
    worker.lines_ready.connect(batches.append)
    worker.terminated.connect(ended.append)
    worker.run()
    assert ended[0].error_type == "ConnectionError"
    assert [entry for batch in batches for entry in batch.lines] == [(FIRST, "E", 13)] * prefix
    assert [len(batch.lines) for batch in batches] == ([100, 1] if prefix == 101 else [prefix])
    assert not worker.is_active()


@pytest.mark.parametrize(("control", "terminal"), [
    (f"[disconnected:{UDID.replace('-', '').upper()}]", True),
    ("Exiting...", True),
    (f"[connected:{UDID}]", False),
    (f"[disconnected:{'c' * 40}]", False),
])
def test_usb_control_stops_only_the_current_stream_at_its_verified_prefix(
    qt_application, monkeypatch, control, terminal,
):
    from tests.test_phase2_live_logcat_gate import FakeProcess

    worker = IOSLogWorker(UDID)
    first = FIRST + " Exiting... [disconnected:other]"
    process = FakeProcess([first, control, "orphan", SECOND, "continued"])
    monkeypatch.setattr(worker, "_capture_command", lambda: ["synthetic"])
    monkeypatch.setattr(worker._process_runner, "start", lambda *a, **kw: process)
    batches, ended = [], []
    worker.lines_ready.connect(batches.append)
    worker.terminated.connect(ended.append)
    worker.run()
    expected = [(first, "E", 13)]
    if not terminal:
        expected.extend([(SECOND, "I", 7), ("Dec 7 10:00:01 Other[7] <Info>: continued", "I", 7)])
    assert [row for batch in batches for row in batch.lines] == expected
    assert [sender for batch in batches for sender in batch.ios_processes] == (
        ["测试 App"] if terminal else ["测试 App", "Other", "Other"]
    )
    assert len(ended) == 1 and ended[0].kind is LogcatTerminationKind.UNEXPECTED_EXIT
    assert not worker.is_active() and not worker._reader_thread.is_alive()
    if terminal:
        assert worker._filtered_line(f"[connected:{UDID}]", 0) is None
        assert worker._filtered_line(SECOND, 0) is None


@pytest.mark.parametrize("reason", ["missing", "timeout", "untrusted", "usb-disconnect"])
def test_usb_failures_set_terminal_state_and_release_reader(qt_application, monkeypatch, reason):
    worker = IOSLogWorker(UDID)
    ended = []
    lines = []
    worker.terminated.connect(ended.append)
    worker.lines_ready.connect(lines.append)
    if reason == "missing":
        monkeypatch.setattr(ios_worker, "resolve_ios_tool", lambda _: None)
    else:
        script = {
            "timeout": "import time; time.sleep(20)",
            "untrusted": "import time; print('ERROR: lockdown handshake failed'); time.sleep(20)",
            "usb-disconnect": f"print({FIRST!r}); print('[disconnected:{UDID}]')",
        }[reason]
        monkeypatch.setattr(worker, "_capture_command",
                            lambda: [sys.executable, "-u", "-c", script])
        if reason == "timeout":
            monkeypatch.setattr(worker, "CONNECT_TIMEOUT", 0.15)
    worker.run()
    if reason == "usb-disconnect":
        assert ended[0].kind is LogcatTerminationKind.UNEXPECTED_EXIT
        assert lines[0].lines == ((FIRST, "E", 13),)
    else:
        assert ended[0].kind is LogcatTerminationKind.START_FAILED
        assert ended[0].error_type == {
            "missing": "FileNotFoundError",
            "timeout": "TimeoutError",
            "untrusted": "ConnectionError",
        }[reason]
        assert not lines
    assert not worker.is_active()
    assert worker._reader_thread is None or not worker._reader_thread.is_alive()
    assert worker._pid_thread is None
