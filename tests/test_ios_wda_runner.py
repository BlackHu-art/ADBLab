import json
import plistlib
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from services.remote.ios_native import usbmux
from services.remote.ios_native import wda_runner as wda

DEVICE = "ABCD1234-0000000000000001"
NORMAL = DEVICE.replace("-", "").lower()
OTHER = "a" * 40


@pytest.fixture
def setup(monkeypatch, tmp_path):
    monkeypatch.setattr(wda, "user_data_root", lambda: tmp_path)
    monkeypatch.setattr(wda, "sys", SimpleNamespace(platform="darwin"))
    if sys.platform == "win32":
        import msvcrt

        def flock(fd, flags):
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            except PermissionError as exc:
                raise BlockingIOError from exc

        monkeypatch.setitem(
            sys.modules, "fcntl", SimpleNamespace(LOCK_EX=2, LOCK_NB=4, flock=flock),
        )
    host = tmp_path / "Debug-iphoneos" / "WebDriverAgentRunner-Runner.app"
    (host / "PlugIns" / "WebDriverAgentRunner.xctest").mkdir(parents=True)
    path = tmp_path / "ADBLab.xctestrun"
    target = {
        "BlueprintName": "WebDriverAgentRunner", "IsUITestBundle": True,
        "EnvironmentVariables": {"USE_PORT": "18100"},
        "TestHostPath": "__TESTROOT__/Debug-iphoneos/WebDriverAgentRunner-Runner.app",
        "TestBundlePath": "__TESTHOST__/PlugIns/WebDriverAgentRunner.xctest",
    }
    path.write_bytes(plistlib.dumps({
        "__xctestrun_metadata__": {"FormatVersion": 1}, "WebDriverAgentRunner": target,
    }))
    return SimpleNamespace(path=path, target=target, directory=tmp_path)


@pytest.fixture
def device(monkeypatch, setup):
    state = SimpleNamespace(
        ports=set(), active=None, advertise=True, reachable=True,
        processes=[], started=threading.Event(), stopped=[], exitcode=None,
    )
    process = MagicMock()
    process.poll.side_effect = lambda: state.exitcode

    def stop(sig):
        state.stopped.append(sig)
        state.exitcode = 0
        state.ports.discard(18100)

    process.send_signal.side_effect = stop

    def spawn(*args, **kwargs):
        if state.advertise:
            state.ports.add(18100)
        state.started.set()
        return process

    def port_open(udid, port, deadline):
        assert udid == NORMAL
        if not state.reachable:
            raise wda.TouchError("touch_usb_unavailable")
        return port in state.ports

    def status(udid, method, path, payload, deadline, check):
        check()
        assert udid == NORMAL and (method, path, payload) == ("GET", "/status", None)
        return {"sessionId": state.active, "value": {"ready": True, "message": "WebDriverAgent"}}

    def processes(*args, **kwargs):
        return SimpleNamespace(success=True, output=json.dumps({
            "result": {"runningProcesses": state.processes},
        }))

    state.spawn = MagicMock(side_effect=spawn)
    state.probe = MagicMock(side_effect=processes)
    state.process = process
    monkeypatch.setattr(wda, "wda_port_open", port_open)
    monkeypatch.setattr(wda, "wda_request", status)
    monkeypatch.setattr(wda.ProcessRunner, "spawn", state.spawn)
    monkeypatch.setattr(wda.CommandRunner, "run", state.probe)
    return state


def test_registration_is_per_device_and_independent_of_udid_format(setup):
    wda.register_prepared_plan(DEVICE, setup.path)
    registry = wda.prepared_plan_path(NORMAL)
    assert registry.read_text() == str(setup.path)
    assert NORMAL not in str(registry)
    assert not wda.prepared_plan_path(OTHER).exists()


@pytest.mark.parametrize("change", ["wrong_port", "different_port", "extra_target", "bad_host",
                                    "wrong_bundle", "missing_host", "invalid_xml", "other_version"])
def test_registration_refuses_unsuitable_plan_preserving_previous(setup, change):
    wda.register_prepared_plan(DEVICE, setup.path)
    candidate = setup.directory / "candidate.xctestrun"
    content = plistlib.loads(setup.path.read_bytes())
    target = content["WebDriverAgentRunner"]
    if change == "wrong_port":
        target["EnvironmentVariables"]["USE_PORT"] = "8100"
    if change == "different_port":
        target["TestingEnvironmentVariables"] = {"USE_PORT": "8100"}
    if change == "extra_target":
        content["Other"] = dict(target)
    if change == "bad_host":
        target["TestHostPath"] = str(setup.directory)
    if change == "wrong_bundle":
        target["TestBundlePath"] = "__TESTHOST__/PlugIns/Other.xctest"
    if change == "missing_host":
        target["TestHostPath"] = "__TESTROOT__/Missing.app"
    if change == "other_version":
        content["__xctestrun_metadata__"]["FormatVersion"] = 99
    candidate.write_bytes(b"not-a-plist" if change == "invalid_xml" else plistlib.dumps(content))
    with pytest.raises(wda.TouchError, match="^touch_runner_failed$"):
        wda.register_prepared_plan(DEVICE, candidate)
    assert wda.prepared_plan_path(DEVICE).read_text() == str(setup.path)


def test_v2_single_wda_target_supported(setup):
    setup.path.write_bytes(plistlib.dumps({
        "__xctestrun_metadata__": {"FormatVersion": 2},
        "TestConfigurations": [{"TestTargets": [setup.target]}],
    }))
    wda.register_prepared_plan(DEVICE, setup.path)
    assert wda.prepared_plan_path(DEVICE).is_file()


def test_external_wda_is_reused_and_serialized_across_previews(device):
    first, second = wda.PreparedWDARunner(DEVICE), wda.PreparedWDARunner(DEVICE)
    device.ports.add(18100)
    first.ensure_ready()
    with pytest.raises(wda.TouchError, match="^touch_busy$"):
        second.ensure_ready()
    first.cancel()
    assert 18100 in device.ports
    first.close()
    second.ensure_ready()
    second.close()
    device.spawn.assert_not_called()
    device.probe.assert_not_called()
    assert not device.stopped


@pytest.mark.parametrize(("reason", "error"), [
    ("no_registration", "touch_unavailable"), ("usb", "touch_usb_unavailable"),
    ("port8100", "touch_busy"), ("active_app", "touch_busy"), ("active_session", "touch_busy"),
    ("unknown_apps", "touch_runner_failed"), ("malformed", "touch_unavailable"),
    ("changed_plan", "touch_runner_failed"),
])
def test_fail_closed_before_xcode(monkeypatch, setup, device, reason, error):
    if reason != "no_registration":
        wda.register_prepared_plan(DEVICE, setup.path)
    device.reachable = reason != "usb"
    if reason == "port8100":
        device.ports.add(8100)
    if reason == "active_app":
        device.processes = [{"exe": "/Applications/WebDriverAgentRunner-Runner.app/Runner"}]
    if reason in {"active_session", "malformed"}:
        device.ports.add(18100)
        device.active = "existing"
    if reason == "malformed":
        monkeypatch.setattr(wda, "wda_request", lambda *args: {"value": {}})
    if reason == "unknown_apps":
        device.processes = None
    if reason == "changed_plan":
        setup.path.write_bytes(b"invalid")
    runner = wda.PreparedWDARunner(DEVICE)
    with pytest.raises(wda.TouchError, match=f"^{error}$"):
        runner.ensure_ready()
    runner.close()
    device.spawn.assert_not_called()
    assert not device.stopped


def test_expired_local_profile_blocks_launch_but_not_an_existing_runner(setup, device):
    wda.register_prepared_plan(DEVICE, setup.path)
    app = setup.directory / "Debug-iphoneos/WebDriverAgentRunner-Runner.app"
    profile = app / "embedded.mobileprovision"
    profile.write_bytes(b"fixture")
    probe = device.probe.side_effect

    def run(command, **options):
        if command[-1] == str(profile):
            return SimpleNamespace(success=True, output="2001-01-01T12:00:00Z\n")
        return probe(command, **options)

    device.probe.side_effect = run
    runner = wda.PreparedWDARunner(DEVICE)
    try:
        with pytest.raises(wda.TouchError, match="^touch_profile_expired$"):
            runner.ensure_ready()
        device.ports.add(18100)
        assert not runner.ensure_ready()
        device.spawn.assert_not_called()
    finally:
        runner.close()


def test_runs_selected_plan_and_stops_only_owned_process(setup, device):
    wda.register_prepared_plan(DEVICE, setup.path)
    device.processes = [{"executable": "file:///System/Applications/Settings.app"}]
    runner = wda.PreparedWDARunner(DEVICE)
    runner.ensure_ready()
    runner.ensure_ready()
    device.spawn.assert_called_once()
    command, options = device.spawn.call_args.args[0], device.spawn.call_args.kwargs
    assert command[:4] == ["/usr/bin/xcodebuild", "test-without-building", "-xctestrun",
                           str(setup.path)]
    assert command[command.index("-destination") + 1] == f"id={DEVICE}"
    assert device.probe.call_args.args[0][6] == DEVICE
    result_dir = Path(command[command.index("-resultBundlePath") + 1]).parent
    assert result_dir.is_dir()
    assert options["native_tool"] and all(
        options[stream] == subprocess.DEVNULL for stream in ("stdin", "stdout", "stderr")
    )
    runner.cancel()
    assert not device.stopped
    runner.close()
    runner.close()
    assert device.stopped == [signal.SIGINT] and not result_dir.exists()


def test_cancellation_during_start_releases_device_for_retry(setup, device):
    wda.register_prepared_plan(DEVICE, setup.path)
    runner = wda.PreparedWDARunner(DEVICE)
    device.advertise = False
    errors = []

    def prepare():
        try:
            runner.ensure_ready()
        except wda.TouchError as exc:
            errors.append(str(exc))

    worker = threading.Thread(target=prepare)
    worker.start()
    assert device.started.wait(2)
    runner.cancel()
    worker.join(2)
    assert not worker.is_alive() and errors == ["touch_cancelled"]
    runner.close()
    assert device.stopped == [signal.SIGINT]
    device.exitcode = None
    device.advertise = True
    second = wda.PreparedWDARunner(DEVICE)
    second.ensure_ready()
    second.close()
    assert len(device.stopped) == 2


def test_escalates_shutdown_only_for_stuck_owned_process(setup, device):
    wda.register_prepared_plan(DEVICE, setup.path)
    runner = wda.PreparedWDARunner(DEVICE)
    runner.ensure_ready()
    signals = []
    device.process.send_signal.side_effect = signals.append
    device.process.terminate.side_effect = lambda: signals.append("terminate")
    device.process.kill.side_effect = lambda: signals.append("kill")

    def wait(timeout):
        if signals[-1] == "kill":
            device.exitcode = -9
            return -9
        raise subprocess.TimeoutExpired("xcodebuild", timeout)

    device.process.wait.side_effect = wait
    runner.close()
    assert signals == [signal.SIGINT, "terminate", "kill"]


def test_windows_uses_preexisting_usb_service_only(monkeypatch, setup, device):
    monkeypatch.setattr(wda, "sys", SimpleNamespace(platform="win32"))
    wda.register_prepared_plan(DEVICE, setup.path)
    runner = wda.PreparedWDARunner(DEVICE)
    with pytest.raises(wda.TouchError, match="^touch_unavailable$"):
        runner.ensure_ready()
    device.ports.add(18100)
    runner.ensure_ready()
    runner.close()
    device.spawn.assert_not_called()
    device.probe.assert_not_called()


@pytest.mark.parametrize(("reply", "expected"), [(0, True), (3, False), (2, None)])
def test_passive_8100_probe_binds_selected_usb_and_sends_no_http(monkeypatch, reply, expected):
    stream = MagicMock()
    monkeypatch.setattr(usbmux.socket, "socket", lambda *args: stream)
    exchange = MagicMock(side_effect=[
        {"DeviceList": [{"Properties": {
            "ConnectionType": "USB", "DeviceID": 7, "SerialNumber": DEVICE,
        }}]},
        {"MessageType": "Result", "Number": reply},
    ])
    monkeypatch.setattr(usbmux, "_exchange", exchange)
    if expected is None:
        with pytest.raises(wda.TouchError, match="^touch_usb_unavailable$"):
            usbmux.wda_port_open(NORMAL, 8100, time.monotonic() + 1)
    else:
        assert usbmux.wda_port_open(NORMAL, 8100, time.monotonic() + 1) is expected
    assert exchange.call_args.args[2] == {
        "MessageType": "Connect", "DeviceID": 7, "PortNumber": socket.htons(8100),
    }
    stream.__enter__.return_value.sendall.assert_not_called()


def test_exited_xcode_releases_lease_and_results_for_next_preview(setup, device):
    wda.register_prepared_plan(DEVICE, setup.path)
    device.exitcode = 65
    device.advertise = False
    runner = wda.PreparedWDARunner(DEVICE)
    with pytest.raises(wda.TouchError, match="^touch_runner_failed$"):
        runner.ensure_ready()
    command = device.spawn.call_args.args[0]
    assert not Path(command[command.index("-resultBundlePath") + 1]).parent.exists()
    assert not device.stopped
    device.ports.add(18100)
    second = wda.PreparedWDARunner(DEVICE)
    second.ensure_ready()
    second.close()
    runner.close()
