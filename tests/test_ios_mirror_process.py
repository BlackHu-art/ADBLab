"""通过真实双向管道验证逐台镜像的身份交付、首帧和资源回收。"""

import sys
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from tests.ui_geometry_helpers import wait_until

UDID = "00008020-0000000000000001"


def _session(monkeypatch, body, *, product_type=""):
    from gui.workers import ios_mirror

    command = [sys.executable, "-u", "-c", "import sys,time\n" + body]
    monkeypatch.setattr(ios_mirror, "_worker_launch", lambda: nullcontext((command, None)))
    session = ios_mirror.IOSMirrorProcess(UDID, product_type=product_type)
    events = []
    session.ready.connect(lambda: events.append("ready"))
    session.failed.connect(lambda reason: events.append(("failed", reason)))
    session.finished.connect(lambda: events.append("finished"))
    return session, events


@pytest.mark.parametrize(("model", "expected"), [
    ("iPhone11,8", "1"), ("iPhone12,8", "0"), ("", "0"),
])
def test_indicator_flag_replaces_inherited_value(qt_application, monkeypatch, model, expected):
    monkeypatch.setenv("ADBLAB_PREVIEW_HOME_INDICATOR", "0" if expected == "1" else "1")
    session, events = _session(monkeypatch, f"""
import os
assert sys.stdin.readline().strip() == {UDID!r}
assert os.environ['ADBLAB_PREVIEW_HOME_INDICATOR'] == {expected!r}
print('ready')
assert sys.stdin.readline().strip() == 'stop'
""", product_type=model)
    session.start()
    try:
        wait_until(qt_application, lambda: "ready" in events)
    finally:
        session.stop()
        assert session.wait(5)


def test_first_frame_only_and_focus_original_window(qt_application, monkeypatch, tmp_path):
    focused = tmp_path / "focused"
    session, events = _session(monkeypatch, f"""
assert sys.stdin.readline().strip() == {UDID!r}
print('unrelated output')
print('ready')
print('ready')
assert sys.stdin.readline().strip() == 'focus'
from pathlib import Path
Path({str(focused)!r}).touch()
assert sys.stdin.readline().strip() == 'stop'
""")
    session.start()
    session.start()
    try:
        wait_until(qt_application, lambda: events == ["ready"])
        session.focus()
        wait_until(qt_application, focused.exists)
        session.stop()
        wait_until(qt_application, lambda: "finished" in events)
        assert events == ["ready", "finished"]
        assert session.wait(1)
        assert not session.is_running()
    finally:
        session.stop()
        session.wait(4)


@pytest.mark.parametrize("body", [
    "sys.stdin.readline();print('error:device_unavailable');sys.exit(2)",
    "sys.stdin.readline();sys.exit(0)",
    "sys.stdin.readline();print('error:private-string');sys.exit(2)",
])
def test_failure_before_frame_is_sanitized(qt_application, monkeypatch, body):
    session, events = _session(monkeypatch, body)
    session.start()
    wait_until(qt_application, lambda: "finished" in events)
    assert len(events) == 2 and events[0][0] == "failed"
    assert "private-string" not in events[0][1]
    assert UDID not in events[0][1]
    assert session.wait(1)


def test_silent_child_is_reaped_and_never_becomes_ready(qt_application, monkeypatch):
    from gui.workers import ios_mirror

    session, events = _session(monkeypatch, "sys.stdin.readline();time.sleep(20)")
    monkeypatch.setattr(ios_mirror, "_FIRST_FRAME_TIMEOUT", 0.12)
    monkeypatch.setattr(ios_mirror, "IOS_PREVIEW_STOP_GRACE", 0.08)
    monkeypatch.setattr(ios_mirror, "windows_usb_stop_budget_seconds", lambda _count: 0.08)
    session.start()
    wait_until(qt_application, lambda: "finished" in events)
    assert len(events) == 2 and events[0][0] == "failed"
    assert not session.is_running()


def test_cancel_before_first_frame_discards_late_video(qt_application, monkeypatch, tmp_path):
    attached = tmp_path / "attached"
    session, events = _session(monkeypatch, f"""
from pathlib import Path
sys.stdin.readline()
Path({str(attached)!r}).touch()
assert sys.stdin.readline().strip() == 'stop'
print('ready')
""")
    session.start()
    wait_until(qt_application, attached.exists)
    session.stop()
    wait_until(qt_application, lambda: "finished" in events)
    assert events == ["finished"]
    assert session.wait(1)


def test_ios_internal_entry_prepares_windowed_stdio(monkeypatch):
    import main

    calls = []
    monkeypatch.setitem(sys.modules, "core.worker_stdio", SimpleNamespace(
        prepare_worker_stdio=lambda **kw: calls.append(kw),
    ))
    monkeypatch.setitem(sys.modules, "gui.workers.ios_mirror_preview", SimpleNamespace(
        run_worker=lambda: 21,
    ))
    assert main._dispatch_cli(["--ios-mirror-worker"]) == 21
    assert calls == [{"with_input": True}]


def test_binding_commits_after_first_frame_and_is_reused(qt_application, monkeypatch):
    from gui.workers import ios_mirror

    monkeypatch.setattr(ios_mirror, "_MAC_REOPEN_INTERVAL", 0.0)
    source = "12345678-abcd-4abc-abcd-123456789abc"
    bindings = ios_mirror.IOSMirrorBindings()
    for line, first_input, expected in [
        ("print('error:permission_denied')", UDID, ""),
        ("print('ready')", UDID, source),
        ("print('ready')", f"{UDID} {source}", source),
    ]:
        script = (f"import sys;assert sys.stdin.readline().strip() == {first_input!r};"
                  f"print('bound:{source}');{line}")
        command = [sys.executable, "-uc", script]
        monkeypatch.setattr(ios_mirror, "_worker_launch", lambda: nullcontext((command, None)))
        session = ios_mirror.IOSMirrorProcess(UDID, bindings=bindings)
        ended = []
        session.finished.connect(lambda: ended.append(True))
        session.start()
        wait_until(qt_application, lambda: bool(ended))
        assert bindings.source_for(UDID) == expected
    assert not bindings.remember("b" * 40, source)
    assert not bindings.source_for("b" * 40)


def test_stop_reports_native_cleanup_failure_before_finished(qt_application, monkeypatch):
    session, events = _session(monkeypatch, """
sys.stdin.readline()
print('ready')
assert sys.stdin.readline().strip() == 'stop'
print('error:cleanup_failed')
sys.exit(1)
""")
    session.cleanup_failed.connect(lambda _message: events.append("cleanup-failed"))
    session.start()
    wait_until(qt_application, lambda: "ready" in events)
    session.stop()
    wait_until(qt_application, lambda: "finished" in events)
    assert events == ["ready", "cleanup-failed", "finished"]
    assert session.cleanup_error_type() == "IOSMirrorCleanupFailed"


def test_reopen_waits_only_for_same_recently_released_source(monkeypatch):
    from gui.workers import ios_mirror

    bindings = ios_mirror.IOSMirrorBindings()
    monkeypatch.setattr(ios_mirror.time, "monotonic", lambda: 100.0)
    bindings.released(UDID)
    monkeypatch.setattr(ios_mirror.time, "monotonic", lambda: 101.0)
    assert 2 <= bindings.reopen_delay(UDID) <= 3
    assert bindings.reopen_delay("a" * 40) == 0
    monkeypatch.setattr(ios_mirror.time, "monotonic", lambda: 110.0)
    assert bindings.reopen_delay(UDID) == 0
