import io
import json
import math
import plistlib
import socket
import struct
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from services.remote.ios_native import touch, usbmux

DEVICE = "a" * 40
OWN = "d061b4d2-ef12-4c5b-b307-ee77cca74d3b"
REPLACEMENT = "d9632c87-4ae3-43ae-92dc-c25a302cdf51"
OTHER = "df9956cd-dcd9-47fb-8999-52646af36abd"


def actions_at(x, y):
    return {"actions": [{"type": "pointer", "id": "finger", "parameters": {"pointerType": "touch"},
                         "actions": [{"type": "pointerMove", "duration": 0, "origin": "viewport",
                                      "x": x, "y": y}, {"type": "pointerDown", "button": 0},
                                     {"type": "pause", "duration": 50},
                                     {"type": "pointerUp", "button": 0}]}]}


class FakeWda:
    def __init__(self):
        self.active = None
        self.next_session = OWN
        self.rect = {"x": 0, "y": 0, "width": 414, "height": 896}
        self.calls = []

    def request(self, udid, method, path, payload, deadline, check=None):
        assert udid == DEVICE
        if check is not None:
            check()
        self.calls.append((method, path, payload))
        if (method, path) == ("GET", "/status"):
            return {
                "sessionId": self.active,
                "value": {"ready": True, "message": "WebDriverAgent is ready to accept commands"},
            }
        if (method, path) == ("POST", "/session"):
            assert self.active is None
            self.active = self.next_session
            return {"value": {"sessionId": self.active}}
        assert path.startswith(f"/session/{self.active}")
        if method == "DELETE":
            self.active = None
        return {"sessionId": self.active, "value": self.rect if method == "GET" else None}


@pytest.fixture
def wda(monkeypatch, tmp_path):
    service = FakeWda()
    monkeypatch.setattr(touch, "user_data_root", lambda: tmp_path)
    monkeypatch.setattr(touch, "_request", service.request)
    return service


def test_prepare_starts_missing_runner_without_sending_a_tap(wda, monkeypatch):
    device = touch.WDATouchSession(DEVICE)
    runner = MagicMock()
    monkeypatch.setattr(device, "_runner", runner)

    def request(*args):
        if not runner.ensure_ready.called:
            raise touch.TouchError("touch_unavailable")
        return wda.request(*args)

    monkeypatch.setattr(touch, "_request", request)
    device.prepare()
    device.prepare()
    runner.ensure_ready.assert_called_once_with()
    assert [path for method, path, _ in wda.calls if method == "POST"] == [
        "/session", f"/session/{OWN}/appium/settings",
    ]
    device.tap(.5, .25, 414 / 896)
    assert wda.calls[-1][2] == actions_at(207, 224)
    active_at_close = []
    runner.close.side_effect = lambda: active_at_close.append(wda.active)
    device.close()
    assert active_at_close == [None]


def test_wda_keyboard_sends_committed_text_and_edit_keys_only_to_its_session(wda):
    device = touch.WDATouchSession(DEVICE)
    device._runner = None
    device.prepare()
    device.keyboard("text", "键盘😀", lambda: False)
    assert wda.calls[-1] == ("POST", f"/session/{OWN}/wda/keys",
                             {"value": ["键盘😀"], "frequency": 1000})
    device.keyboard("key", "backspace", lambda: False)
    assert wda.calls[-1][2] == {"value": ["\b"]}
    device.keyboard("key", "left", lambda: False)
    assert wda.calls[-1] == ("POST", f"/session/{OWN}/wda/performIoHidEvent",
                             {"page": 7, "usage": 80, "duration": .04})
    posted = [row for row in wda.calls if row[0] == "POST"]
    wda.active = OTHER
    with pytest.raises(touch.TouchError, match="touch_busy"):
        device.keyboard("text", "a", lambda: False)
    assert [row for row in wda.calls if row[0] == "POST"] == posted


def test_cold_keyboard_runner_prepares_without_typing_into_changed_focus(wda):
    device = touch.WDATouchSession(DEVICE)
    device._runner = MagicMock()
    device._runner.ensure_ready.return_value = True
    with pytest.raises(touch.TouchError, match="keyboard_refocus"):
        device.keyboard("text", "键盘", lambda: False)
    assert wda.active == OWN and not any(path.endswith("/wda/keys") for _, path, _ in wda.calls)
    device.keyboard("text", "重试", lambda: False)
    assert wda.calls[-1][2] == {"value": ["重试"], "frequency": 1000}
    device._runner.ensure_ready.assert_called_once()


def test_keyboard_reconnects_lost_runner_without_replaying_input(wda, monkeypatch):
    device = touch.WDATouchSession(DEVICE)
    device._runner = None
    device.prepare()
    wda.active = None
    wda.next_session = REPLACEMENT
    device._runner = MagicMock()
    device._runner.ensure_ready.return_value = True

    def offline_once(*args, **kwargs):
        monkeypatch.setattr(touch, "_request", wda.request)
        raise touch.TouchError("touch_unavailable")

    monkeypatch.setattr(touch, "_request", offline_once)
    with pytest.raises(touch.TouchError, match="keyboard_refocus"):
        device.keyboard("text", "旧输入", lambda: False)
    assert wda.active == REPLACEMENT
    device.keyboard("text", "新输入", lambda: False)
    assert [data["value"] for _, path, data in wda.calls if path.endswith("/wda/keys")] == [
        ["新输入"]
    ]


def test_paste_stops_after_focus_loss_between_usb_writes(wda, monkeypatch):
    device = touch.WDATouchSession(DEVICE)
    device._runner = None
    device.prepare()
    focus_lost = threading.Event()
    posted = []

    def request(udid, method, path, payload, deadline, check=None):
        response = wda.request(udid, method, path, payload, deadline, check)
        if path.endswith("/wda/keys"):
            posted.append(payload["value"][0])
            focus_lost.set()
        return response

    monkeypatch.setattr(touch, "_request", request)
    with pytest.raises(touch.TouchError, match="keyboard_cancelled"):
        device.keyboard("text", "字" * 256, focus_lost.is_set)
    assert posted == ["字" * 128]


def test_mixed_paste_keeps_unicode_order_and_limits_wda_round_trips(wda):
    device = touch.WDATouchSession(DEVICE)
    device._runner = None
    device.prepare()
    wda.calls.clear()
    content = "甲a2🙂" * 64 + "末"
    device.keyboard("text", content, lambda: False)
    assert wda.calls == [
        ("GET", "/status", None),
        ("POST", f"/session/{OWN}/wda/keys", {"value": [content[:128]], "frequency": 1000}),
        ("POST", f"/session/{OWN}/wda/keys", {"value": [content[128:256]], "frequency": 1000}),
        ("POST", f"/session/{OWN}/wda/keys", {"value": ["末"]}),
    ]


def test_queued_backspaces_are_one_scoped_wda_write(wda):
    device = touch.TouchSession(DEVICE)
    device._backend = "USB HID"
    device._wda._runner = None
    assert not device.can_batch_backspaces
    with pytest.raises(touch.TouchError):
        device.keyboard("backspaces", "\b" * 6, lambda: False)
    assert not wda.calls
    device._wda.prepare()
    assert device.can_batch_backspaces
    wda.calls.clear()
    device.keyboard("backspaces", "\b" * 6, lambda: False)
    assert wda.calls == [
        ("GET", "/status", None),
        ("POST", f"/session/{OWN}/wda/keys", {"value": ["\b" * 6], "frequency": 1000}),
    ]
    for value in ("\bA", "", "\b" * 65):
        with pytest.raises(touch.TouchError, match="keyboard_invalid"):
            device.keyboard("backspaces", value, lambda: False)
    assert len(wda.calls) == 2


def test_keyboard_fallback_preserves_touch_and_never_replays_uncertain_input():
    device = touch.TouchSession(DEVICE)
    device._hid, device._wda = MagicMock(), MagicMock()
    device._hid.prepare.return_value = True
    device._wda.has_session = False
    device.prepare()
    def current():
        return False

    device.keyboard("text", "abc", current)
    device._wda.keyboard.assert_called_once_with("text", "abc", current)
    device.keyboard("text", "中文", current)
    device._wda.keyboard.assert_called_with("text", "中文", current)
    device._hid.press_key.side_effect = touch.TouchError("keyboard_unavailable")
    device.keyboard("key", "backspace", current)
    assert device._wda.keyboard.call_args.args == ("key", "backspace", current)
    device._hid.press_key.side_effect = touch.TouchError("keyboard_failed")
    with pytest.raises(touch.TouchError, match="keyboard_failed"):
        device.keyboard("key", "return", current)
    assert device._wda.keyboard.call_count == 3 and device.backend_name == "USB HID"
    device._wda.has_session = True
    device.keyboard("key", "left", current)
    device._wda.keyboard.assert_called_with("key", "left", current)
    for kind, value in (("text", "\x00"), ("text", "a" * 1025), ("key", "invalid")):
        with pytest.raises(touch.TouchError, match="keyboard_invalid"):
            device.keyboard(kind, value, current)
    with pytest.raises(touch.TouchError, match="keyboard_cancelled"):
        device.keyboard("key", "return", lambda: True)
    assert device._hid.press_key.call_count == 2


@pytest.mark.parametrize("active", [None, OTHER])
def test_prepare_respects_existing_runner_and_session(wda, monkeypatch, active):
    device = touch.WDATouchSession(DEVICE)
    runner = MagicMock()
    monkeypatch.setattr(device, "_runner", runner)
    wda.active = active
    if active:
        with pytest.raises(touch.TouchError, match="touch_busy"):
            device.prepare()
    else:
        device.prepare()
    device.close()
    runner.ensure_ready.assert_called_once_with()
    assert wda.active == active


@pytest.mark.parametrize("supported", [True, False])
def test_mirror_routes_only_to_verified_input(monkeypatch, supported):
    session = touch.TouchSession(DEVICE)
    hid, wda = MagicMock(), MagicMock()
    hid.prepare.return_value = supported
    monkeypatch.setattr(session, "_hid", hid)
    monkeypatch.setattr(session, "_wda", wda)
    session.prepare()
    session.prepare()
    session.tap(.2, .7, .5)
    assert session.backend_name == ("USB HID" if supported else "WDA")
    hid.prepare.assert_called_once()
    (hid if supported else wda).tap.assert_called_once_with(.2, .7, .5)
    (wda if supported else hid).tap.assert_not_called()
    if supported:
        wda.prepare.assert_not_called()
    session.close()
    hid.close.assert_called_once()
    wda.close.assert_called_once()
    with pytest.raises(touch.TouchError, match="touch_cancelled"):
        session.prepare()


def test_hid_loss_prepares_wda_for_next_gesture_without_replay(monkeypatch):
    session = touch.TouchSession(DEVICE)
    hid, wda = MagicMock(), MagicMock()
    hid.prepare.return_value = True
    monkeypatch.setattr(session, "_hid", hid)
    monkeypatch.setattr(session, "_wda", wda)
    session.prepare()
    hid.tap.side_effect = touch.TouchError("touch_geometry")
    with pytest.raises(touch.TouchError, match="touch_geometry"):
        session.tap(.1, .2, .5)
    assert session.backend_name == "USB HID"
    hid.tap.side_effect = touch.TouchError("hid_unavailable")
    with pytest.raises(touch.TouchError, match="hid_unavailable"):
        session.tap(.1, .2, .5)
    wda.tap.assert_not_called()
    session.prepare()
    session.tap(.6, .3, .5)
    wda.prepare.assert_called_once()
    wda.tap.assert_called_once_with(.6, .3, .5)
    hid.prepare.assert_called_once()
    session.close()


def test_unsupported_fast_command_preserves_legacy_on_next_click(wda, monkeypatch):
    device = touch.WDATouchSession(DEVICE)
    action_attempts = []

    def request(*args):
        if args[2].endswith("/actions"):
            action_attempts.append(args[2])
            raise touch.TouchError("touch_command_unsupported")
        return wda.request(*args)

    monkeypatch.setattr(touch, "_request", request)
    with pytest.raises(touch.TouchError, match="touch_failed"):
        device.tap(.25, .8, 414 / 896)
    assert len(action_attempts) == 1 and not any(path.endswith("/tap") for _, path, _ in wda.calls)
    device.tap(.5, .25, 414 / 896)
    assert wda.calls[-1][1:] == (f"/session/{OWN}/wda/tap", {"x": 207, "y": 224})
    device.close()


@pytest.mark.parametrize("button", ["home", "volumeup", "volumedown"])
def test_wda_hardware_buttons_use_only_owned_session(wda, button):
    device = touch.WDATouchSession(DEVICE)
    device.press_button(button)
    assert wda.calls[-1] == ("POST", f"/session/{OWN}/wda/pressButton", {"name": button})
    device.pointer("down", .5, .5, 414 / 896, 1)
    with pytest.raises(touch.TouchError, match="touch_busy"):
        device.press_button(button)
    device.release_pointer()
    wda.active = OTHER
    with pytest.raises(touch.TouchError, match="touch_busy"):
        device.press_button(button)
    device.close()
    assert wda.active == OTHER
    assert len([call for call in wda.calls if call[1].endswith("pressButton")]) == 1


def test_missing_button_route_leaves_touch_active(wda, monkeypatch):
    device = touch.WDATouchSession(DEVICE)
    def request(*args):
        if args[2].endswith("/pressButton"):
            raise touch.TouchError("touch_command_unsupported")
        return wda.request(*args)
    monkeypatch.setattr(touch, "_request", request)
    with pytest.raises(touch.TouchError, match="touch_button_unavailable"):
        device.press_button("home")
    device.tap(.5, .5, 414 / 896)
    assert wda.calls[-1][1] == f"/session/{OWN}/actions"
    device.close()


@pytest.mark.parametrize("supported", [True, False])
def test_device_button_routing_and_loss_never_replays(monkeypatch, supported):
    device = touch.TouchSession(DEVICE)
    hid, wda = MagicMock(), MagicMock()
    hid.prepare.return_value = supported
    monkeypatch.setattr(device, "_hid", hid)
    monkeypatch.setattr(device, "_wda", wda)
    with pytest.raises(touch.TouchError, match="touch_button_unavailable"):
        device.press_button("power")
    hid.prepare.assert_not_called()
    device.press_button("home")
    selected, other = (hid, wda) if supported else (wda, hid)
    selected.press_button.assert_called_once_with("home")
    if supported:
        for reason in ("touch_button_unavailable", "touch_failed", "hid_unavailable"):
            hid.press_button.side_effect = touch.TouchError(reason)
            with pytest.raises(touch.TouchError, match=reason):
                device.press_button("volumeup")
            assert device.backend_name == ("WDA" if reason == "hid_unavailable" else "USB HID")
    other.press_button.assert_not_called()
    device.close()
    with pytest.raises(touch.TouchError, match="touch_cancelled"):
        device.press_button("home")


def test_one_owned_session_for_repeated_taps_and_idempotent_close(wda):
    device = touch.WDATouchSession(DEVICE)
    device.tap(.5, .25, 414 / 896)
    device.tap(1, 1, 414 / 896)
    device.close()
    device.close()
    assert [call[1:] for call in wda.calls if call[0] == "POST"] == [
        ("/session", {"capabilities": {"alwaysMatch": {}, "firstMatch": [{}]}}),
        (f"/session/{OWN}/appium/settings", {"settings": {"animationCoolOffTimeout": 0}}),
        (f"/session/{OWN}/actions", actions_at(207, 224)),
        (f"/session/{OWN}/actions", actions_at(413, 895)),
    ]
    assert [call[1] for call in wda.calls if call[0] == "DELETE"] == [f"/session/{OWN}"]


def test_wda_press_drag_and_release_keep_time_and_do_not_send_before_release(wda):
    device = touch.WDATouchSession(DEVICE)
    aspect = 414 / 896
    device.pointer("down", .25, .5, aspect, 10.0)
    device.pointer("move", .25, .5, aspect, 10.7)
    device.pointer("move", .75, .6, aspect, 10.9)
    assert not any(path.endswith("/actions") for _, path, _ in wda.calls)
    device.pointer("up", .75, .6, aspect, 11.0)
    actions = wda.calls[-1][2]["actions"][0]["actions"]
    assert [a["type"] for a in actions] == [
        "pointerMove", "pointerDown", "pause", "pointerMove", "pause", "pointerUp",
    ]
    assert [a.get("duration") for a in actions[2:5]] == [700, 200, 100]
    assert actions[3]["x"] == 310 and actions[3]["y"] == 537
    device.close()


def test_wda_double_tap_is_one_timed_device_command(wda):
    device = touch.WDATouchSession(DEVICE)
    device.pointer("down", .5, .25, 414 / 896, 1)
    device.pointer("double", .5, .25, 414 / 896, 1.2)
    requests = [payload for _, path, payload in wda.calls if path.endswith("/actions")]
    assert len(requests) == 1
    steps = [a["type"] for a in requests[0]["actions"][0]["actions"]]
    assert steps.count("pointerDown") == steps.count("pointerUp") == 2
    device.close()


@pytest.mark.parametrize("interruption", ["cancel", "rotate", "takeover"])
def test_wda_partial_gesture_never_taps_after_interruption(wda, interruption):
    device = touch.WDATouchSession(DEVICE)
    device.pointer("down", .2, .5, 414 / 896, 1)
    if interruption == "cancel":
        device.release_pointer()
    elif interruption == "rotate":
        with pytest.raises(touch.TouchError, match="touch_geometry"):
            device.pointer("move", .2, .5, 896 / 414, 1.1)
    else:
        wda.active = OTHER
    try:
        device.pointer("up", .2, .5, 414 / 896, 1.2)
    except touch.TouchError as exc:
        assert str(exc) in {"touch_busy", "touch_geometry"}
    assert not any(path.endswith(("/actions", "/tap")) for _, path, _ in wda.calls)
    device.close()


def test_long_press_rechecks_device_window_if_layout_changed_without_new_video(wda):
    device = touch.WDATouchSession(DEVICE)
    device.pointer("down", .2, .5, 414 / 896, 1)
    device._stroke.checked_at -= 1
    wda.rect = {**wda.rect, "x": 25}
    with pytest.raises(touch.TouchError, match="touch_geometry"):
        device.pointer("up", .2, .5, 414 / 896, 2)
    assert not any(path.endswith("/actions") for _, path, _ in wda.calls)
    device.close()


def test_legacy_drag_and_long_press_use_expected_endpoints(wda, monkeypatch):
    original = wda.request

    def request(*args):
        if args[2].endswith("/appium/settings"):
            raise touch.TouchError("touch_command_unsupported")
        return original(*args)

    monkeypatch.setattr(touch, "_request", request)
    device = touch.WDATouchSession(DEVICE)
    device.pointer("down", .5, .5, 414 / 896, 1)
    device.pointer("up", .5, .5, 414 / 896, 2)
    assert wda.calls[-1][1:] == (f"/session/{OWN}/wda/touchAndHold",
                                 {"x": 207, "y": 448, "duration": 1})
    device.pointer("down", .5, .5, 414 / 896, 3)
    device.pointer("move", .6, .5, 414 / 896, 3.2)
    device.pointer("up", .75, .5, 414 / 896, 3.4)
    assert wda.calls[-1][1:] == (f"/session/{OWN}/wda/dragfromtoforduration",
                                 {"fromX": 207, "fromY": 448, "toX": 310, "toY": 448,
                                  "duration": .2})
    device.close()


def test_external_session_is_never_taken_over_or_closed(wda):
    device = touch.WDATouchSession(DEVICE)
    wda.active = OTHER
    with pytest.raises(touch.TouchError, match="touch_busy"):
        device.tap(.5, .5, 414 / 896)
    device.close()
    assert all(call[0] == "GET" for call in wda.calls)
    assert wda.active == OTHER


def test_missing_session_identity_in_status_never_creates_session(wda, monkeypatch):
    methods = []

    def request(udid, method, path, payload, deadline):
        methods.append(method)
        return {"value": {"ready": True, "message": "WebDriverAgent is ready to accept commands"}}

    monkeypatch.setattr(touch, "_request", request)
    with pytest.raises(touch.TouchError, match="touch_unavailable"):
        touch.WDATouchSession(DEVICE).tap(.5, .5, 1)
    assert methods == ["GET"]


def test_two_previews_cannot_create_concurrently(wda, monkeypatch):
    entered = threading.Event()
    release = threading.Event()
    original = wda.request
    first, second = touch.WDATouchSession(DEVICE), touch.WDATouchSession(DEVICE)
    exceptions = []

    def request(*args):
        if args[2] == "/status" and not entered.is_set():
            entered.set()
            assert release.wait(3)
        return original(*args)

    def first_click():
        try:
            first.tap(.25, .75, 414 / 896)
        except Exception as error:
            exceptions.append(error)

    monkeypatch.setattr(touch, "_request", request)
    worker = threading.Thread(target=first_click)
    worker.start()
    try:
        assert entered.wait(3)
        with pytest.raises(touch.TouchError, match="touch_busy"):
            second.tap(.5, .5, 414 / 896)
    finally:
        release.set()
        worker.join(3)
        first.close()
        second.close()
    assert not exceptions and not worker.is_alive()
    assert [path for method, path, _ in wda.calls if method == "POST"].count("/session") == 1


def test_displaced_session_does_not_tap_or_delete_replacement(wda):
    device = touch.WDATouchSession(DEVICE)
    device.tap(.1, .2, 414 / 896)
    wda.calls.clear()
    wda.active = OTHER
    with pytest.raises(touch.TouchError, match="touch_busy"):
        device.tap(.5, .5, 414 / 896)
    device.close()
    assert all(call[0] == "GET" for call in wda.calls)


def test_next_click_creates_own_new_session_after_runner_restarts_empty(wda):
    device = touch.WDATouchSession(DEVICE)
    device.tap(.1, .2, 414 / 896)
    wda.calls.clear()
    wda.active = None
    wda.next_session = REPLACEMENT
    device.tap(.5, .5, 414 / 896)
    device.close()
    assert [(method, path) for method, path, _ in wda.calls if method != "GET"] == [
        ("POST", "/session"), ("POST", f"/session/{REPLACEMENT}/appium/settings"),
        ("POST", f"/session/{REPLACEMENT}/actions"),
        ("DELETE", f"/session/{REPLACEMENT}"),
    ]


def test_new_owner_before_readmission_blocks_recreation(wda, monkeypatch):
    device = touch.WDATouchSession(DEVICE)
    device.tap(.1, .2, 414 / 896)
    wda.calls.clear()
    wda.active = None
    original = wda.request

    def request(*args):
        response = original(*args)
        if args[2] == "/status" and wda.active is None:
            wda.active = OTHER
        return response

    monkeypatch.setattr(touch, "_request", request)
    with pytest.raises(touch.TouchError, match="touch_busy"):
        device.tap(.5, .5, 414 / 896)
    device.close()
    assert wda.active == OTHER and all(call[0] == "GET" for call in wda.calls)


@pytest.mark.parametrize("value", [math.nan, math.inf, -0.01, 1.01])
def test_invalid_point_never_opens_usb(wda, value):
    with pytest.raises(touch.TouchError, match="touch_geometry"):
        touch.WDATouchSession(DEVICE).tap(value, .5, .5)
    assert not wda.calls


@pytest.mark.parametrize("aspect,x", [(896 / 414, 0), (414 / 896, 12)])
def test_orientation_or_window_offset_mismatch_suppresses_tap(wda, aspect, x):
    wda.rect["x"] = x
    device = touch.WDATouchSession(DEVICE)
    with pytest.raises(touch.TouchError, match="touch_geometry"):
        device.tap(.5, .5, aspect)
    device.close()
    assert not any(path.endswith(("/tap", "/actions")) for _, path, _ in wda.calls)


def test_cancellation_between_geometry_and_tap(wda, monkeypatch):
    original = wda.request
    device = touch.WDATouchSession(DEVICE)

    def request(*args):
        response = original(*args)
        if args[2].endswith("/window/rect"):
            device.cancel()
        return response

    monkeypatch.setattr(touch, "_request", request)
    with pytest.raises(touch.TouchError, match="touch_cancelled"):
        device.tap(.5, .5, 414 / 896)
    device.close()
    assert not any(path.endswith(("/tap", "/actions")) for _, path, _ in wda.calls)
    assert wda.active is None


def test_missing_usb_transport_has_fixed_error(monkeypatch, tmp_path):
    monkeypatch.setattr(touch, "user_data_root", lambda: tmp_path)

    def unavailable(*args):
        raise OSError("sensitive diagnostic")

    monkeypatch.setattr(socket, "socket", unavailable)
    device = touch.WDATouchSession(DEVICE)
    with pytest.raises(touch.TouchError, match="^touch_usb_unavailable$"):
        device.tap(.2, .4, .5)
    device.close()


def _record(udid, kind, handle):
    return {"Properties": {"SerialNumber": udid, "ConnectionType": kind, "DeviceID": handle}}


def _mux_packet(tag, answer):
    data = plistlib.dumps(answer)
    return struct.pack("<IIII", len(data) + 16, 1, 8, tag) + data


def _fake_socket(monkeypatch, rows, *, result=0, reply_tag=1):
    stream = MagicMock(spec=socket.socket)
    stream.__enter__.return_value = stream
    mux_replies = io.BytesIO(
        _mux_packet(reply_tag, {"DeviceList": rows})
        + _mux_packet(2, {"MessageType": "Result", "Number": result})
    )
    stream.recv.side_effect = lambda n: mux_replies.read(min(11, n))
    body = json.dumps({"value": None, "sessionId": OWN}).encode()
    stream.makefile.return_value = io.BytesIO(
        b"HTTP/1.1 200 OK\r\nContent-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body
    )
    monkeypatch.setattr(socket, "socket", MagicMock(return_value=stream))
    return stream


@pytest.mark.parametrize("platform", ["darwin", "win32"])
def test_usb_transport_exact_handle_network_order_and_no_host_http(monkeypatch, platform):
    target = "01234567-0123456789ABCDEF"
    monkeypatch.setattr(usbmux, "sys", SimpleNamespace(platform=platform))
    # Windows 的 socket 模块没有 AF_UNIX，模拟 macOS 时也要提供地址族。
    if platform == "darwin":
        monkeypatch.setattr(socket, "AF_UNIX", object(), raising=False)
    stream = _fake_socket(monkeypatch, [
        _record("a" * 40, "USB", 1),
        _record(target, "Network", 12),
        _record(target, "USB", 23),
    ])
    path = f"/session/{OWN}/wda/tap"
    answer = usbmux.wda_request(target.replace("-", "").lower(), "POST", path,
                                {"x": 10, "y": 40}, time.monotonic() + 1.5)
    assert answer["sessionId"] == OWN
    family = socket.AF_INET if platform == "win32" else socket.AF_UNIX
    socket.socket.assert_called_once_with(family, socket.SOCK_STREAM)
    address = ("127.0.0.1", 27015) if platform == "win32" else "/var/run/usbmuxd"
    stream.connect.assert_called_once_with(address)
    messages = [args.args[0] for args in stream.sendall.call_args_list]
    assert [plistlib.loads(msg[16:])["MessageType"] for msg in messages[:2]] == [
        "ListDevices", "Connect",
    ]
    connection = plistlib.loads(messages[1][16:])
    assert connection["DeviceID"] == 23 and connection["PortNumber"] == socket.htons(18100)
    head, content = messages[2].split(b"\r\n\r\n")
    assert head.splitlines()[0] == f"POST {path} HTTP/1.1".encode()
    assert json.loads(content) == {"x": 10, "y": 40}


@pytest.mark.parametrize("rows,tag", [
    ([_record(DEVICE, "USB", 1), _record(DEVICE, "USB", 2)], 1),
    ([_record(DEVICE, "Network", 2)], 1),
    ([_record("b" * 40, "USB", 2)], 1),
    ([_record(DEVICE, "USB", 2)], 2),
])
def test_wrong_target_or_malformed_reply_never_connects(monkeypatch, rows, tag):
    stream = _fake_socket(monkeypatch, rows, reply_tag=tag)
    with pytest.raises(touch.TouchError, match="^touch_usb_unavailable$"):
        usbmux.wda_request(DEVICE, "GET", "/status", None, time.monotonic() + 1)
    assert stream.sendall.call_count == 1


@pytest.mark.parametrize(("result", "error"), [
    (2, "touch_usb_unavailable"), (3, "touch_unavailable"),
])
def test_disconnected_device_and_refused_wda_port_never_send_http(monkeypatch, result, error):
    stream = _fake_socket(monkeypatch, [_record(DEVICE, "USB", 23)], result=result)
    with pytest.raises(touch.TouchError, match=f"^{error}$"):
        usbmux.wda_request(DEVICE, "GET", "/status", None, time.monotonic() + 1)
    assert stream.sendall.call_count == 2

@pytest.mark.parametrize(("devices", "selected", "accepted"), [
    ([], None, False),
    (["a" * 40, "b" * 40], None, False),
    (["a" * 40, "b" * 40], "c" * 40, False),
    (["a" * 40, "b" * 40], "B" * 40, True),
    (["a" * 40], None, True),
])
def test_plan_registration_selects_only_a_connected_device(
        monkeypatch, tmp_path, devices, selected, accepted):
    from scripts import register_ios_touch as register

    plan = tmp_path / "prepared.xctestrun"
    args = ["register_ios_touch", str(plan)]
    if selected:
        args += ["--device", selected]
    monkeypatch.setattr(register.sys, "argv", args)
    monkeypatch.setattr(register.sys, "platform", "darwin")
    monkeypatch.setattr(register, "list_usb_udids", lambda: frozenset(devices))
    persist = MagicMock()
    monkeypatch.setattr(register, "register_prepared_plan", persist)
    if accepted:
        assert register.main() == 0
        persist.assert_called_once_with(selected.lower() if selected else devices[0], plan)
    else:
        with pytest.raises(SystemExit) as stopped:
            register.main()
        assert stopped.value.code == 1
        persist.assert_not_called()
