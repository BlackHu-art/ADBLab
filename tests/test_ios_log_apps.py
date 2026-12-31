"""验证 USB 应用目录、前台 App 身份与日志进程的精确对应。"""

import json
import plistlib
from unittest.mock import Mock

import pytest

from core.exec import CommandResult
from services.devices import ios_apps
from services.remote.ios_native.hid_worker import _frontmost_record

DEVICE = "a" * 40
APP = ios_apps.IOSApp("示例应用", "com.example.demo", "DemoProcess")


def _catalog():
    rows = [
        {"CFBundleDisplayName": APP.name, "CFBundleIdentifier": APP.bundle_id,
         "CFBundleExecutable": APP.executable},
        {"CFBundleIdentifier": "com.example.incomplete"},
    ]
    return CommandResult(True, plistlib.dumps(rows).decode())


@pytest.mark.parametrize("legacy", [False, True])
def test_catalog_uses_process_instead_of_display_name(monkeypatch, legacy):
    replies = [CommandResult(False, error="unrecognized option '--all'")] if legacy else []
    run = Mock(side_effect=[*replies, _catalog()])
    monkeypatch.setattr(ios_apps.CommandRunner, "run", run)
    monkeypatch.setattr(ios_apps, "resolve_ios_tool", lambda _: "ideviceinstaller.exe")
    assert ios_apps.list_ios_apps(DEVICE) == (APP,)
    commands = [call.args[0] for call in run.call_args_list]
    assert commands[0][:6] == ["ideviceinstaller.exe", "-u", DEVICE, "list", "--all", "--xml"]
    assert "CFBundleExecutable" in commands[0]
    if legacy:
        assert commands[1] == ["ideviceinstaller.exe", "-u", DEVICE, "-l", "-o", "list_all",
                               "-o", "xml"]


def test_failure_does_not_retry_other_device_or_treat_it_as_legacy(monkeypatch):
    run = Mock(return_value=CommandResult(False, error="Device disconnected"))
    monkeypatch.setattr(ios_apps.CommandRunner, "run", run)
    monkeypatch.setattr(ios_apps, "resolve_ios_tool", lambda _: "ideviceinstaller")
    with pytest.raises(ios_apps.IOSAppQueryError, match="^unavailable$"):
        ios_apps.list_ios_apps(DEVICE)
    run.assert_called_once()
    with pytest.raises(ios_apps.IOSAppQueryError, match="^cancelled$"):
        ios_apps.current_ios_app(DEVICE, lambda: True)
    with pytest.raises(ios_apps.IOSAppQueryError, match="^unavailable$"):
        ios_apps.list_ios_apps("")
    run.assert_called_once()


def test_frontmost_selects_unique_active_application_main_executable():
    chosen = {"foregroundRunning": True, "isApplication": True, "bundleIdentifier": APP.bundle_id,
              "realAppName": "/Applications/Demo.app/" + APP.executable, "name": APP.name}
    extras = [dict(chosen, isApplication=False), dict(chosen, foregroundRunning=False),
              dict(chosen, bundleIdentifier="com.apple.springboard"),
              dict(chosen, realAppName="/Applications/Demo.app/PlugIns/Widget.appex/Widget")]
    assert _frontmost_record([*extras, chosen]) == {
        "bundle": APP.bundle_id, "executable": APP.executable, "name": APP.name,
    }
    assert _frontmost_record(extras) is None
    assert _frontmost_record([chosen, dict(chosen, bundleIdentifier="com.example.second")]) is None


def test_developer_helper_uses_stdin_and_does_not_guess_on_home_screen(monkeypatch):
    query = Mock(return_value=CommandResult(True, "null"))
    monkeypatch.setattr(ios_apps, "developer_worker_command", lambda: ["isolated-worker"])
    monkeypatch.setattr(ios_apps.CommandRunner, "run", query)
    wda = Mock()
    monkeypatch.setattr(ios_apps, "wda_request", wda)
    with pytest.raises(ios_apps.IOSAppQueryError, match="no_foreground"):
        ios_apps.current_ios_app(DEVICE)
    assert query.call_args.args[0] == ["isolated-worker"]
    assert json.loads(query.call_args.kwargs["input_bytes"]) == ["frontmost", DEVICE]
    wda.assert_not_called()


@pytest.mark.parametrize("raw, identity", [
    (DEVICE, DEVICE),
    ("A" * 8 + "-" + "B" * 16, "a" * 8 + "b" * 16),
])
def test_existing_wda_only_reads_and_maps_verified_bundle(monkeypatch, raw, identity):
    monkeypatch.setattr(ios_apps, "developer_worker_command", lambda: None)
    request = Mock(return_value={"value": {"bundleId": APP.bundle_id, "name": "显示名不同"}})
    monkeypatch.setattr(ios_apps, "wda_request", request)
    catalog = Mock(return_value=(APP,))
    monkeypatch.setattr(ios_apps, "list_ios_apps", catalog)
    assert ios_apps.current_ios_app(raw) == APP
    assert request.call_args.args[:4] == (identity, "GET", "/wda/activeAppInfo", None)
    assert catalog.call_args.args[0] == raw
    request.return_value = {"value": {"bundleId": "com.apple.springboard"}}
    with pytest.raises(ios_apps.IOSAppQueryError, match="no_foreground"):
        ios_apps.current_ios_app(raw)
    request.return_value = {"value": {"bundleId": "com.example.other"}}
    with pytest.raises(ios_apps.IOSAppQueryError, match="frontmost_unavailable"):
        ios_apps.current_ios_app(raw)


@pytest.mark.parametrize("processes", [
    ["One", "Two"], ["Two", "One"], ["One", "Two", "One"],
])
def test_bundle_conflicts_never_bind_a_log_process(monkeypatch, processes):
    rows = [{"CFBundleIdentifier": "example.conflict", "CFBundleExecutable": exe}
            for exe in processes] + plistlib.loads(_catalog().output.encode()) * 2
    run = Mock(return_value=CommandResult(True, plistlib.dumps(rows).decode()))
    monkeypatch.setattr(ios_apps.CommandRunner, "run", run)
    monkeypatch.setattr(ios_apps, "resolve_ios_tool", lambda _: "ideviceinstaller")
    assert ios_apps.list_ios_apps(DEVICE) == (APP,)
    monkeypatch.setattr(ios_apps, "developer_worker_command", lambda: None)
    active = {"value": {"bundleId": "example.conflict"}}
    monkeypatch.setattr(ios_apps, "wda_request", lambda *_: active)
    with pytest.raises(ios_apps.IOSAppQueryError, match="frontmost_unavailable"):
        ios_apps.current_ios_app(DEVICE)
    assert run.call_count == 2
