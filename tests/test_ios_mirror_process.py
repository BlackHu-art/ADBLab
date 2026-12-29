"""通过真实双向管道验证逐台镜像的身份交付、首帧和资源回收。"""

import os
import platform
import subprocess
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


@pytest.mark.skipif(sys.platform != "darwin", reason="需要原生 AVFoundation 协议")
def test_preview_self_check_creates_delegate_without_device_or_input():
    """走真实独立进程入口，不能等待设备标识、枚举手机或弹出窗口。"""
    from gui.workers.ios_mirror import _worker_launch

    with _worker_launch() as (command, env):
        result = subprocess.run(
            [*command, "--self-check"], env=env, input=b"", capture_output=True,
            timeout=15, check=False,
        )
    assert result.returncode == 0
    assert result.stdout == b"ios-frame-delegate: ready\n"


@pytest.mark.parametrize("machine", ["x86_64", "arm64"])
def test_mac_preview_and_probe_share_swift_path_without_changing_parent(monkeypatch, machine):
    """Intel 的 CoreMedia 扩展依赖 Swift 库，正式预览和离线自检都要能加载。"""
    from core.exec import CommandResult
    from gui.workers import ios_mirror

    key = "DYLD_LIBRARY_PATH"
    monkeypatch.setenv(key, "/existing")
    mac = SimpleNamespace(platform="darwin", executable=sys.executable)
    monkeypatch.setattr(ios_mirror, "sys", mac)
    monkeypatch.setattr(platform, "machine", lambda: machine)
    with ios_mirror._worker_launch() as (command, env):
        expected = "/usr/lib/swift:/existing" if machine == "x86_64" else "/existing"
        assert (os.environ if env is None else env)[key] == expected

    def run(probe, **kwargs):
        assert probe == [*command, "--self-check"]
        child_env = kwargs.get("env")
        assert (os.environ if child_env is None else child_env)[key] == expected
        return CommandResult(success=True, output="ios-frame-delegate: ready\n")

    monkeypatch.setattr(ios_mirror.CommandRunner, "run", run)
    assert ios_mirror.check_preview_worker()
    assert os.environ[key] == "/existing"


def test_mac_probe_reports_missing_library_without_dumping_worker_output(monkeypatch, capsys):
    """发布日志要区分框架加载失败和未收到回执，不能带出子进程原文。"""
    from core.exec import CommandResult
    from gui.workers import ios_mirror

    failure = CommandResult(
        success=False, returncode=1,
        error="ImportError: Library not loaded: @rpath/libswiftCoreMedia.dylib\n/private/example",
    )
    monkeypatch.setattr(ios_mirror.CommandRunner, "run", lambda *a, **kw: failure)
    assert not ios_mirror.check_preview_worker()
    error = capsys.readouterr().err
    assert "libswiftCoreMedia.dylib" in error and "exit=1" in error
    assert "/private" not in error


@pytest.mark.parametrize("frozen", [True, False])
@pytest.mark.parametrize("status", ["ready", "empty", "failed", "timeout", "missing"])
def test_preview_probe_requires_successful_child_and_confirmation(
    monkeypatch, frozen, status,
):
    from core.exec import CommandResult
    from gui.workers import ios_mirror

    calls = []
    probe_env = {"ADBLAB_PROBE_TEST": "1"}
    monkeypatch.setattr(ios_mirror, "_mac_preview_environment", lambda: probe_env)

    def run(command, **kwargs):
        calls.append(command)
        assert kwargs.pop("env") is probe_env
        assert kwargs == {"native_only": True, "input_bytes": b"", "timeout": 15}
        if status in ("timeout", "missing"):
            return CommandResult(success=False, error=status)
        output = "" if status == "empty" else "ios-frame-delegate: ready\n"
        return CommandResult(success=status != "failed", output=output)

    monkeypatch.setattr(sys, "frozen", frozen, raising=False)
    monkeypatch.setattr(ios_mirror.CommandRunner, "run", run)
    assert ios_mirror.check_preview_worker() is (status == "ready")
    assert len(calls) == 1
    assert calls[0][0] == sys.executable
    assert calls[0][-2:] == ["--ios-mirror-worker", "--self-check"]
    assert len(calls[0]) == (3 if frozen else 4)
    if not frozen:
        assert calls[0][1].endswith("main.py")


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


@pytest.mark.parametrize("then", ["frame", "cancel", "silent"])
def test_live_wait_before_first_frame_is_cancellable_and_supervised(
    qt_application, monkeypatch, tmp_path, then,
):
    from gui.workers import ios_mirror

    marker = tmp_path / "waiting"
    body = f"""
from pathlib import Path
sys.stdin.readline()
for _ in range({1 if then == "silent" else 9}):
    print('waiting_for_frame')
    time.sleep(.08)
Path({str(marker)!r}).touch()
if {then == "frame"!r}:
    print('ready')
    print('waiting_for_frame')
assert sys.stdin.readline().strip() == 'stop'
"""
    session, events = _session(monkeypatch, body)
    session.waiting_for_frame.connect(lambda: events.append("waiting"))
    monkeypatch.setattr(ios_mirror, "_FIRST_FRAME_TIMEOUT", .45)
    session.start()
    try:
        if then == "silent":
            wait_until(qt_application, lambda: "finished" in events)
            assert len(events) == 3 and events[0] == "waiting" and events[1][0] == "failed"
        else:
            if then == "frame":
                wait_until(qt_application, lambda: "ready" in events)
                assert events == ["waiting", "ready"]
            else:
                wait_until(qt_application, marker.exists)
                assert events == ["waiting"]
            session.stop()
            wait_until(qt_application, lambda: "finished" in events)
            assert events[-1] == "finished" and all(isinstance(event, str) for event in events)
    finally:
        session.stop()
        assert session.wait(5)


@pytest.mark.parametrize("outcome", ["wake", "renderer_stalled"])
def test_preview_waits_only_while_device_has_delivered_no_image(outcome):
    import os
    import subprocess

    result = subprocess.run([
        sys.executable, "-c", "from tests.test_ios_mirror_process import _exercise_preview_wait; "
        f"_exercise_preview_wait({outcome!r})",
    ], env={**os.environ, "QT_QPA_PLATFORM": "offscreen"}, capture_output=True,
        text=True, timeout=15)
    assert result.returncode == 0, result.stderr


def _exercise_preview_wait(outcome):
    import io
    import queue
    from unittest.mock import Mock, patch

    from gui.workers import ios_mirror_preview as preview

    elapsed = 0
    commands = queue.Queue()
    output = io.StringIO()
    backend = Mock(waiting_for_device_frame=True, frame_size=(0, 0), confirmed_binding="")
    touch = Mock(backend_name="USB HID")

    def poll():
        nonlocal elapsed
        elapsed += 15
        if elapsed >= 90:
            assert "waiting_for_frame\n" in output.getvalue()
            backend.waiting_for_device_frame = False
            if outcome == "wake":
                backend.frame_size = (414, 896)
                return True
        return False

    backend.poll.side_effect = poll
    touch.prepare.side_effect = lambda: commands.put("stop\n")
    source = Mock(readline=lambda _limit: commands.get(timeout=6))
    with (patch.object(preview, "time", SimpleNamespace(monotonic=lambda: elapsed)),
          patch.object(preview, "create_backend", return_value=backend),
          patch.object(preview, "TouchSession", return_value=touch)):
        if outcome == "wake":
            assert preview._preview(UDID, source, output, "") == 0
            assert output.getvalue().splitlines().count("ready") == 1
            touch.prepare.assert_called_once()
        else:
            try:
                with pytest.raises(preview.CaptureError, match="^first_frame_timeout$"):
                    preview._preview(UDID, source, output, "")
            finally:
                commands.put("stop\n")
            assert "ready" not in output.getvalue() and elapsed >= 90
            touch.prepare.assert_not_called()
    backend.close.assert_called_once()
