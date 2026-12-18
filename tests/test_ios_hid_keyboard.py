"""键盘在独立 HID 连接中的准入、松键、故障归属和触屏共存。"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from services.remote.ios_native import hid_worker
from services.remote.ios_native.usbmux import TouchError
from tests.test_ios_hid import ASPECT, helper


@pytest.fixture
def keyboard(monkeypatch):
    service = SimpleNamespace(connect=AsyncMock(), close=AsyncMock(), send_keyboard=AsyncMock())
    service.create_keyboard_service = AsyncMock(side_effect=lambda **kw: kw["service_id"])
    service.list_connected_services = AsyncMock(side_effect=lambda: {"connectedServices": [{
        "_ServiceID": service.create_keyboard_service.await_args.kwargs["service_id"],
        "PrimaryUsagePage": 1, "PrimaryUsage": 6,
    }]})
    api = SimpleNamespace(
        UniversalHIDServiceService=lambda _rsd: service,
    )
    monkeypatch.setattr(hid_worker.asyncio, "sleep", AsyncMock())
    return hid_worker._HIDKeyboard(api, object(), (OSError, EOFError, ValueError)), service


def test_lazy_keyboard_registers_once_and_releases_editing_keys(keyboard):
    sender, channel = keyboard

    async def exercise():
        assert await sender.press_key("tab") == "done"
        assert await sender.press_key("backspace") == "done"
        await sender.close()
        await sender.close()

    asyncio.run(exercise())
    channel.create_keyboard_service.assert_awaited_once()
    channel.close.assert_awaited_once()
    registered = channel.create_keyboard_service.await_args.kwargs["service_id"]
    assert [c.args for c in channel.send_keyboard.await_args_list] == [
        (registered, (0x2B,)), (registered, ()), (registered, (0x2A,)), (registered, ()),
        (registered, ()),
    ]


@pytest.mark.parametrize("key,usage", [
    ("return", 40), ("tab", 43), ("escape", 41), ("left", 80), ("right", 79),
    ("down", 81), ("up", 82), ("delete", 76),
])
def test_editing_key_usages(keyboard, key, usage):
    sender, channel = keyboard
    assert asyncio.run(sender.press_key(key)) == "done"
    assert [c.args[1] for c in channel.send_keyboard.await_args_list] == [(usage,), ()]


def test_unrecognized_editing_key_is_rejected_before_attachment(keyboard):
    sender, channel = keyboard
    assert asyncio.run(sender.press_key("capslock")) == "keyboard_unavailable"
    channel.connect.assert_not_awaited()
    channel.send_keyboard.assert_not_awaited()


@pytest.mark.parametrize("failure", [
    "connect", "register", "unconfirmed", "foreign", "split_rows", "duplicate_id",
])
def test_keyboard_without_verified_owner_never_sends(keyboard, failure):
    sender, channel = keyboard
    if failure == "connect":
        channel.connect.side_effect = OSError
    if failure == "register":
        channel.create_keyboard_service.side_effect = EOFError
    if failure == "unconfirmed":
        channel.list_connected_services.side_effect = lambda: {"connectedServices": []}
    if failure in {"split_rows", "duplicate_id"}:
        def reported():
            created = channel.create_keyboard_service.await_args.kwargs["service_id"]
            keyboard_row = {"_ServiceID": created, "PrimaryUsagePage": 1, "PrimaryUsage": 6}
            second = dict(keyboard_row, _ServiceID=512) if failure == "split_rows" else keyboard_row
            return {"connectedServices": [dict(keyboard_row, PrimaryUsage=0), second]}
        channel.list_connected_services.side_effect = reported
    if failure == "foreign":
        channel.create_keyboard_service.side_effect = lambda **_: 512
    assert asyncio.run(sender.press_key("return")) == "keyboard_unavailable"
    channel.send_keyboard.assert_not_awaited()
    channel.close.assert_awaited_once()


@pytest.mark.parametrize("writes_before_error", [0, 1])
def test_possible_partial_submission_prevents_replay(keyboard, writes_before_error):
    sender, channel = keyboard
    # 按下或松键失败后手机可能已处理过编辑键；最后仍应清掉按下状态。
    channel.send_keyboard.side_effect = [None] * writes_before_error + [OSError(), None]
    assert asyncio.run(sender.press_key("delete")) == "keyboard_failed"
    assert channel.send_keyboard.await_args.args[1] == ()
    channel.close.assert_awaited_once()
    assert asyncio.run(sender.press_key("return")) == "keyboard_unavailable"
    assert channel.send_keyboard.await_count == writes_before_error + 2


@pytest.mark.parametrize("failure", ["keyboard_unavailable", "keyboard_failed", "busy"])
def test_keyboard_status_isolated_from_touch_channel(monkeypatch, tmp_path, failure):
    session = helper(monkeypatch, tmp_path, f"""
sys.stdin.readline()
print("ready")
for line in sys.stdin:
    cmd=json.loads(line)
    print({failure!r} if cmd[0] == "key" else f"done {{cmd[1]}}")
""")
    try:
        assert session.prepare()
        reason = "touch_busy" if failure == "busy" else failure
        with pytest.raises(TouchError, match=reason):
            session.press_key("return")
        session.tap(.5, .5, ASPECT)
    finally:
        session.close()


def test_worker_exit_after_pipe_write_never_reports_safe_replay(monkeypatch, tmp_path):
    session = helper(monkeypatch, tmp_path, 'input(); print("ready"); input()')
    try:
        assert session.prepare()
        with pytest.raises(TouchError, match="keyboard_failed"):
            session.press_key("return")
    finally:
        session.close()
