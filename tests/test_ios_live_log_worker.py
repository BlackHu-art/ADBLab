"""iOS 实时日志使用合成记录验证 USB 目标、过滤边界和子进程回收。"""

import sys
from types import SimpleNamespace

import pytest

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


def test_wrong_device_in_same_read_does_not_drop_the_verified_prefix(qt_application, monkeypatch):
    import queue

    worker = IOSLogWorker(UDID)
    raw = queue.Queue()
    for text in (FIRST, f"[connected:{'c' * 40}]", SECOND):
        raw.put((0, text))
    monkeypatch.setattr("gui.features.logcat.worker.Queue", lambda **kw: raw)
    monkeypatch.setattr(worker, "_capture_command", lambda: [sys.executable, "-c", "pass"])
    batches, ended = [], []
    worker.lines_ready.connect(batches.append)
    worker.terminated.connect(ended.append)
    worker.run()
    assert ended[0].error_type == "ConnectionError"
    assert [entry for batch in batches for entry in batch.lines] == [(FIRST, "E", 13)]
    assert not worker.is_active()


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
