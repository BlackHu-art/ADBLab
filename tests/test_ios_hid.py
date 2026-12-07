"""隔离可选 HID 环境，验证进程所有权、提交语义、目标身份和触控坐标。"""

import json
import sys
import threading
import time
from pathlib import Path

import pytest

from services.remote.ios_native import hid, hid_worker
from services.remote.ios_native.usbmux import TouchError

UDID = "00000000-0000000000000001"


class XpcUInt64(int):
    """与可选库的实际设备数值保持相同类型语义。"""


PANEL = {"displayId": XpcUInt64(1), "external": False, "nativeSize": [828., 1792.],
         "currentOrientation": "rot0"}
SURFACE = {"DeviceTypeHint": "Digitizer", "PrimaryUsagePage": 13, "PrimaryUsage": 4,
           "_ServiceID": 257}
ASPECT = 828 / 1792


def helper(monkeypatch, tmp_path, program):
    script = tmp_path / "bridge.py"
    script.write_text("import json,sys,time\n" + program)
    monkeypatch.setattr(
        hid, "developer_worker_command", lambda: [sys.executable, "-I", "-u", str(script)],
    )
    return hid.HIDTouchSession(UDID)


def test_one_worker_for_each_target_and_acknowledged_tap(monkeypatch, tmp_path):
    target = tmp_path / "events"
    session = helper(monkeypatch, tmp_path, f"""
out = open({str(target)!r}, "w")
for line in sys.stdin:
    msg = json.loads(line)
    print(line.strip(),file=out,flush=True)
    print("ready" if msg[0] == "open" else f"done {{msg[1]}}")
""")
    try:
        assert session.prepare() and session.prepare()
        session.tap(.32, .43, ASPECT)
        session.tap(0, 1, ASPECT)
    finally:
        session.close()
        session.close()
    assert [json.loads(line) for line in target.read_text().splitlines()] == [
        ["open", UDID], ["tap", 1, .32, .43, ASPECT], ["tap", 2, 0, 1, ASPECT],
    ]


@pytest.mark.parametrize("response", ["declined", "x"*150, "", "done 1"])
def test_only_verified_worker_can_become_ready(monkeypatch, tmp_path, response):
    session = helper(monkeypatch, tmp_path, f"sys.stdin.readline()\nprint({response!r})")
    assert not session.prepare()
    session.close()


@pytest.mark.parametrize("response,error", [
    ("geometry", "touch_geometry"), ("", "hid_unavailable"), ("done 3", "hid_unavailable"),
])
def test_inflight_failure_does_not_retry_a_gesture(monkeypatch, tmp_path, response, error):
    count = tmp_path / "count"
    session = helper(monkeypatch, tmp_path, f"""
sys.stdin.readline()
print("ready")
for line in sys.stdin:
    with open({str(count)!r}, "a") as out:
        print("tap",file=out)
    print({response!r})
""")
    assert session.prepare()
    try:
        with pytest.raises(TouchError, match=error):
            session.tap(.4, .5, ASPECT)
    finally:
        session.close()
    assert count.read_text().splitlines() == ["tap"]


def test_cancellation_reaps_hung_handshake(monkeypatch, tmp_path):
    started = tmp_path / "started"
    session = helper(monkeypatch, tmp_path, f"""
sys.stdin.readline()
open({str(started)!r}, "x").close()
time.sleep(8)
""")
    result = []

    def start():
        try:
            session.prepare()
        except TouchError as exc:
            result.append(str(exc))

    runner = threading.Thread(target=start)
    runner.start()
    deadline = time.monotonic() + 2
    while not started.exists() and time.monotonic() < deadline:
        time.sleep(.01)
    session.cancel()
    session.close()
    runner.join(3)
    assert started.exists() and not runner.is_alive() and result == ["touch_cancelled"]


@pytest.mark.parametrize(("platform", "relative"), [
    ("darwin", Path("bin/python")), ("win32", Path("Scripts/python.exe")),
])
def test_locates_local_companion_environment(monkeypatch, tmp_path, platform, relative):
    monkeypatch.setattr(hid.sys, "platform", platform)
    monkeypatch.delenv("ADBLAB_IOS_HID_PYTHON", raising=False)
    monkeypatch.setattr(hid, "user_data_root", lambda: tmp_path)
    python = tmp_path / "tools/ios-hid" / relative
    python.parent.mkdir(parents=True)
    python.touch()
    assert hid.developer_worker_command() == [str(python), "-I", "-u", hid_worker.__file__]
    monkeypatch.setenv("ADBLAB_IOS_HID_PYTHON", "relative.exe")
    assert hid.developer_worker_command() is None


@pytest.mark.parametrize(("orientation","aspect","x","y"), [
    ("rot0", ASPECT, .2, .3), ("rot90", 1 / ASPECT, .3, .8),
    ("rot180", ASPECT, .8, .7), ("rot270", 1 / ASPECT, .7, .2),
])
def test_inverse_display_rotation(orientation, aspect, x, y):
    panel = dict(PANEL, currentOrientation=orientation)
    point = hid_worker._point(hid_worker._geometry(panel), .2, .3, aspect)
    assert point == (round(65535 * x), round(65535 * y))


@pytest.mark.parametrize("mutation", [{"external": True}, {"external": False, "displayId": 2}])
def test_only_one_integrated_panel_and_one_real_digitizer(mutation):
    external = {**PANEL, **mutation}
    if external["external"]:
        assert hid_worker._panel({"displays": [external, PANEL]}) == PANEL
    else:
        with pytest.raises(ValueError):
            hid_worker._panel({"displays": [external, PANEL]})
    assert hid_worker._surface({"connectedServices": [SURFACE]}, PANEL) == 257
    for services in [[], [SURFACE, SURFACE], [{**SURFACE, "PrimaryUsage": 5}],
                     [{**SURFACE, "_ServiceID": 1281}]]:
        with pytest.raises(ValueError):
            hid_worker._surface({"connectedServices": services}, PANEL)


@pytest.mark.parametrize("panel,aspect", [
    (PANEL, 1 / ASPECT), ({**PANEL, "currentOrientation": None}, ASPECT),
    ({**PANEL, "nativeSize": [0, 0]}, ASPECT), (PANEL, float("nan")),
])
def test_mismatched_or_unknown_geometry_is_rejected(panel, aspect):
    with pytest.raises(ValueError, match="geometry"):
        hid_worker._point(hid_worker._geometry(panel), .2, .3, aspect)


@pytest.mark.parametrize("case", [
    "success", "wrong_usb", "wrong_rsd", "no_surface", "no_size", "rotation",
])
def test_worker_checks_usb_rsd_surface_and_frame_before_sending(monkeypatch, capsys, case):
    import asyncio
    from contextlib import AbstractAsyncContextManager
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    lockdown = SimpleNamespace(udid="x" if case == "wrong_usb" else UDID, close=AsyncMock())
    rsd = SimpleNamespace(udid="x" if case == "wrong_rsd" else UDID)
    usbd = AsyncMock(return_value=lockdown)
    panel = dict(PANEL, nativeSize=[]) if case == "no_size" else PANEL
    info = SimpleNamespace(get_display_info=AsyncMock(return_value={"displays": [panel]}))
    surfaces = {"connectedServices": [] if case == "no_surface" else [SURFACE]}
    touch = SimpleNamespace(list_connected_services=AsyncMock(return_value=surfaces),
                            send_touchscreen=AsyncMock())

    class Resource(AbstractAsyncContextManager):
        def __init__(self, resource):
            self.resource = resource

        async def __aenter__(self):
            return self.resource

        async def __aexit__(self, *args):
            return None

    class Tunnel(Resource):
        def __init__(self, provider_factory):
            super().__init__(rsd)
            self.provider = provider_factory

        async def __aenter__(self):
            await self.provider()
            return self.resource

        async def __aexit__(self, *args):
            await lockdown.close()

    modules = {
        "exceptions": SimpleNamespace(PyMobileDevice3Exception=RuntimeError),
        "lockdown": SimpleNamespace(create_using_usbmux=usbd),
        "userspace_tunnel": SimpleNamespace(
            TunnelProvider=lambda *parts: parts, UserspaceRsdTunnel=Tunnel,
        ),
        "tunnel_service": SimpleNamespace(
            CoreDeviceTunnelProxy=SimpleNamespace(create=AsyncMock()),
        ),
        "hid_service": SimpleNamespace(
            UniversalHIDServiceService=lambda _rsd: Resource(touch),
            TOUCHSCREEN_STATE_CONTACT=194, TOUCHSCREEN_STATE_RELEASE=2,
        ),
        "device_info": SimpleNamespace(DeviceInfoService=lambda _rsd: Resource(info)),
    }
    commands = iter([["tap", 1, .2, .3, 1 / ASPECT if case == "rotation" else ASPECT], []])
    monkeypatch.setattr(hid_worker, "_command", lambda: next(commands))
    monkeypatch.setattr(hid_worker, "import_module", lambda k: modules[k.split(".")[-1]])
    if case in {"wrong_usb", "wrong_rsd", "no_surface", "no_size"}:
        with pytest.raises(ValueError):
            asyncio.run(hid_worker._serve(UDID))
        assert capsys.readouterr().out == ""
    else:
        asyncio.run(hid_worker._serve(UDID))
        lines = capsys.readouterr().out.splitlines()
        assert lines == ["ready", "geometry" if case == "rotation" else "done 1"]
    assert usbd.await_args.kwargs["connection_type"] == "USB"
    assert usbd.await_args.kwargs["autopair"] is False
    assert usbd.await_args.kwargs["serial"] == UDID
    if case == "success":
        assert [call.args[0] for call in touch.send_touchscreen.await_args_list] == [194, 2]
    else:
        touch.send_touchscreen.assert_not_awaited()
    lockdown.close.assert_awaited_once()


def test_pointer_stream_preserves_hold_moves_endpoint_release_and_eof(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    reports = []
    info = SimpleNamespace(get_display_info=AsyncMock(return_value={"displays": [PANEL]}))

    async def send(state, x, y, surface):
        reports.append((state, x, y, surface))

    commands = iter([
        ["down", 1, .1, .2, ASPECT], ["move", 2, .11, .23, ASPECT],
        ["up", 3, .3, .4, ASPECT], ["release", 4],
        ["down", 5, .4, .5, ASPECT], [],
    ])
    monkeypatch.setattr(hid_worker, "_command", lambda: next(commands))
    asyncio.run(hid_worker._serve_inputs(info, SimpleNamespace(send_touchscreen=send),
                                         SimpleNamespace(TOUCHSCREEN_STATE_CONTACT=194,
                                                         TOUCHSCREEN_STATE_RELEASE=2),
                                         PANEL["displayId"], 257))
    assert reports == [(state, round(x * 65535), round(y * 65535), 257) for state, x, y in [
        (194, .1, .2), (194, .11, .23), (194, .3, .4), (2, .3, .4),
        (194, .4, .5), (2, .4, .5),
    ]]
    assert info.get_display_info.await_count == 2


@pytest.mark.parametrize("lost", ["resize", "rotation", "malformed", "write", "release"])
def test_interrupted_finger_releases_only_last_native_point(monkeypatch, capsys, lost):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    final_panel = dict(PANEL, currentOrientation="rot180") if lost == "rotation" else PANEL
    observations = [PANEL, final_panel]
    if lost == "rotation":
        monkeypatch.setattr(hid_worker, "_ORIENTATION_RECHECK", 0)
    info = SimpleNamespace(get_display_info=AsyncMock(
        side_effect=[{"displays": [panel]} for panel in observations]))
    reports = []

    async def send(state, x, y, _surface):
        reports.append((state, x, y))
        if lost == "write" and len(reports) == 2:
            raise BrokenPipeError

    commands = iter([
        ["down", 1, .25, .75, ASPECT],
        ["tap", 2, .9, .9, ASPECT],  # 另一个点按不能挤占或释放已按住的手指。
        {"resize": ["move", 3, 1, 0, 1 / ASPECT], "rotation": ["move", 3, 1, 0, ASPECT],
         "malformed": ["unexpected"], "write": ["move", 3, 1, 0, ASPECT],
         "release": ["release", 3]}[lost],
        ["move", 4, .5, .2, ASPECT], ["up", 5, .5, .2, ASPECT], [],
    ])
    monkeypatch.setattr(hid_worker, "_command", lambda: next(commands))
    run = hid_worker._serve_inputs(
        info, SimpleNamespace(send_touchscreen=send),
        SimpleNamespace(TOUCHSCREEN_STATE_CONTACT=194, TOUCHSCREEN_STATE_RELEASE=2), 1, 257,
    )
    if lost in {"write", "malformed"}:
        with pytest.raises(BrokenPipeError if lost == "write" else ValueError):
            asyncio.run(run)
    else:
        asyncio.run(run)
    old = round(65535 * .25), round(65535 * .75)
    expected = [(194, *old)]
    if lost == "write":
        expected.extend([(194, 65535, 0), (2, 65535, 0)])
    else:
        expected.append((2, *old))
    assert reports == expected
    replies = capsys.readouterr().out.splitlines()
    assert replies[:2] == ["done 1", "busy"]
    if lost in {"resize", "rotation", "release"}:
        assert replies[-2:] == ["geometry", "geometry"]


def test_stream_api_preserves_order_and_cancel_closes_pipe_during_hold(monkeypatch, tmp_path):
    log = tmp_path / "reports.jsonl"
    session = helper(monkeypatch, tmp_path, f"""
from pathlib import Path
target = Path({str(log)!r})
sys.stdin.readline()
print("ready")
with target.open("w") as rows:
    for line in sys.stdin:
        command = json.loads(line)
        print(line.strip(), file=rows, flush=True)
        print(f"done {{command[1]}}")
    print('["eof"]',file=rows,flush=True)
""")
    try:
        assert session.prepare()
        session.pointer("down", .4, .1, ASPECT)
        session.pointer("move", .6, .2, ASPECT)
        session.pointer("up", .8, .3, ASPECT)
        session.pointer("down", .1, .2, ASPECT)
        session.release_pointer()
        session.pointer("down", .2, .5, ASPECT)
        session.cancel()
        deadline = time.monotonic() + 1
        while not log.read_text().endswith('["eof"]\n') and time.monotonic() < deadline:
            time.sleep(.01)
        messages = [json.loads(line) for line in log.read_text().splitlines()]
        assert messages == [
            ["down", 1, .4, .1, ASPECT], ["move", 2, .6, .2, ASPECT],
            ["up", 3, .8, .3, ASPECT], ["down", 4, .1, .2, ASPECT], ["release", 5],
            ["down", 6, .2, .5, ASPECT], ["eof"],
        ]
        with pytest.raises(TouchError, match="touch_cancelled"):
            session.pointer("move", .4, .6, ASPECT)
    finally:
        session.close()


@pytest.mark.parametrize("name,usage", [("home", 0x40), ("volumeup", 0xE9), ("volumedown", 0xEA)])
def test_buttons_use_only_the_named_consumer_keys_and_release(name, usage, monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, call

    button = SimpleNamespace(connect=AsyncMock(), send_button=AsyncMock(), close=AsyncMock())
    api = SimpleNamespace(HID_BUTTON_STATE_DOWN=1, HID_BUTTON_STATE_UP=2)
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)
    outcome = asyncio.run(hid_worker._send_button(button, api, name, (OSError,)))
    assert outcome == "done"
    assert button.send_button.await_args_list == [call(0x0C, usage, 1), call(0x0C, usage, 2)]
    assert sleep.await_args_list == [call(.05), call(.1)]
    button.close.assert_awaited_once()


@pytest.mark.parametrize("stage,expected", [
    ("connect", "button_unavailable"), ("down", "button_failed"), ("up", "button_failed"),
])
def test_ambiguous_button_write_is_not_replayed_and_releases(stage, expected, monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    connect = AsyncMock(side_effect=OSError() if stage == "connect" else None)
    messages = {
        "connect": [], "down": [OSError(), None], "up": [None, OSError()],
    }
    button = SimpleNamespace(connect=connect, send_button=AsyncMock(side_effect=messages[stage]),
                             close=AsyncMock())
    api = SimpleNamespace(HID_BUTTON_STATE_DOWN=1, HID_BUTTON_STATE_UP=2)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    result = asyncio.run(hid_worker._send_button(button, api, "home", (OSError,)))
    assert result == expected
    states = [call.args[-1] for call in button.send_button.await_args_list]
    assert states == ([] if stage == "connect" else [1, 2])
    button.close.assert_awaited_once()


def test_button_unavailable_preserves_touch_and_refuses_unknown_button(monkeypatch, tmp_path):
    session = helper(monkeypatch, tmp_path, """
sys.stdin.readline()
print("ready")
for line in sys.stdin:
    cmd=json.loads(line)
    print("button_unavailable" if cmd[0] == "button" else f"done {cmd[1]}")
""")
    try:
        assert session.prepare()
        with pytest.raises(ValueError):
            session.press_button("siri")
        with pytest.raises(TouchError, match="touch_button_unavailable"):
            session.press_button("home")
        session.tap(.4, .5, ASPECT)
    finally:
        session.close()


def test_worker_guards_touch_and_rechecks_target_after_button_failure(monkeypatch, capsys):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    commands = iter([
        ["down", 1, .1, .1, ASPECT], ["button", 2, "home"], ["release", 3],
        ["button", 4, "volumeup"], ["tap", 5, .1, .1, ASPECT], [],
    ])
    monkeypatch.setattr(hid_worker, "_command", lambda: next(commands))
    button = AsyncMock(return_value="button_unavailable")
    info = SimpleNamespace(get_display_info=AsyncMock(return_value={"displays": [PANEL]}))
    hid = SimpleNamespace(send_touchscreen=AsyncMock())
    api = SimpleNamespace(TOUCHSCREEN_STATE_CONTACT=194, TOUCHSCREEN_STATE_RELEASE=2)
    asyncio.run(hid_worker._serve_inputs(info, hid, api, 1, 257, button))
    button.assert_awaited_once_with("volumeup")
    assert capsys.readouterr().out.splitlines() == [
        "done 1", "busy", "done 3", "button_unavailable", "done 5",
    ]
    assert info.get_display_info.await_count == 3


def test_unreachable_target_after_button_failure_declines_hid(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    commands = iter([["button", 1, "home"], []])
    monkeypatch.setattr(hid_worker, "_command", lambda: next(commands))
    info = SimpleNamespace(get_display_info=AsyncMock(side_effect=BrokenPipeError))
    with pytest.raises(BrokenPipeError):
        asyncio.run(hid_worker._serve_inputs(
            info, None, None, 1, 257, AsyncMock(return_value="button_failed"),
        ))
