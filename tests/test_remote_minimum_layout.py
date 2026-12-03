"""验证最小主窗口中设备列表和各项投屏设置可达，字体增长由重排和滚动承接。"""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PySide6.QtCore import QSize
from PySide6.QtWidgets import QWidget

from gui.styles import BaseStyles
from tests.test_main_window_layout import _FakeScreen, _FakeScreenAdapter, build_main_frame
from tests.test_responsive_panels import _expand_remote_settings
from tests.ui_geometry_helpers import (
    assert_non_overlapping,
    assert_positive_geometry,
    assert_scroll_target_reachable,
    mapped_rect,
    wait_for_stable_geometry,
    wait_until,
)

pytestmark = pytest.mark.ui


@pytest.mark.parametrize("font_size", (12, 16, 22))
def test_remote_normal_minimum_window_keeps_device_list_and_settings_accessible(
    qt_application, monkeypatch, isolated_app_settings, font_size,
):
    isolated_app_settings.set_many({
        "window_width": 860,
        "window_height": 500,
        "ui_font_size": font_size,
        "mica_enabled": False,
        "continuous_device_scan": False,
    })
    monkeypatch.setattr("models.device_store.DeviceStore.get_basic_devices_info", lambda: [])
    monkeypatch.setattr("models.device_store.DeviceStore.get_full_devices_info", lambda _ids: [])
    monkeypatch.setattr(
        "gui.widgets.adb_client_card.AdbClientSettingCard.start_detection", lambda _self: None,
    )
    monkeypatch.setattr(
        "gui.panels.remote_panel.ADBBridge", lambda: SimpleNamespace(path="synthetic-adb"),
    )
    monkeypatch.setattr("gui.panels.remote_panel.ScrcpyService", lambda: Mock(
        encoder_probes_running=Mock(return_value=False),
        wait_encoder_probes=Mock(return_value=True),
    ))
    for name in ("RemoteControlService", "RemoteInputEngine"):
        monkeypatch.setattr(f"gui.panels.remote_panel.{name}", Mock())
    BaseStyles.reload_from_settings()
    frame = build_main_frame(
        settings=isolated_app_settings,
        screen_adapter=_FakeScreenAdapter(_FakeScreen("normal", QSize(1920, 1080))),
    )
    try:
        frame.show()
        frame.resize(frame.minimumSize())
        frame._on_devices_updated(["synthetic-a", "synthetic-b"])
        frame.left_panel.set_selected_devices(["synthetic-a", "synthetic-b"])
        assert frame._open_workspace_feature("devices", "overview")
        remote = frame.left_panel.remote_panel
        scroll = frame._device_scroll_area
        content = scroll.widget()
        wait_until(
            qt_application, lambda: frame.left_panel._responsive_coordinator.diagnostics.stable,
        )
        wait_for_stable_geometry(qt_application, (frame, content, *remote._remote_section_groups))
        assert not remote.mirror_settings.isVisibleTo(content)
        _expand_remote_settings(qt_application, remote)
        wait_until(
            qt_application, lambda: frame.left_panel._responsive_coordinator.diagnostics.stable,
        )
        wait_for_stable_geometry(qt_application, (frame, content, *remote._remote_section_groups))
        assert frame.size() == QSize(860, 500)
        (settings_section,) = remote._remote_section_groups
        settings = mapped_rect(settings_section, content)
        assert settings_section.isAncestorOf(remote.chk_record)
        session = content.findChild(QWidget, "remoteMirrorSession")
        assert session is not None and session.isHidden()
        assert not hasattr(remote, "btn_open_controller")
        toolbar = frame._device_hub.toolbar
        top = mapped_rect(toolbar, content)
        assert top.bottom() < settings.top()
        assert top.left() <= settings.left() and top.right() >= settings.right()
        assert abs(top.width() - settings.width()) <= 2
        assert_non_overlapping((toolbar, settings_section), content)
        assert scroll.horizontalScrollBar().maximum() == 0
        visible_presets = tuple(w for w in (remote.preset, remote.preset_selector)
                                if w.isVisibleTo(content))
        assert len(visible_presets) == 1
        parameters = (*visible_presets, *remote.parameter_dials.values(), remote.codec)
        options = tuple(getattr(remote, name) for name in (
            "chk_record", "chk_fullscreen", "chk_aot", "chk_showtouches", "chk_stayawake",
            "chk_turnscreenoff", "chk_noplayback", "chk_noaudio",
        ))
        card = frame._device_hub.device_cards[0]
        assert frame._device_hub.toolbar.isAncestorOf(remote.settings_toggle)
        assert settings.bottom() < mapped_rect(card, content).top()
        for target in (card.selection, card.remote_button):
            assert target.isVisibleTo(content)
            assert_positive_geometry(target, content)
            assert_scroll_target_reachable(scroll, target)
        for widget in (*parameters, *options, remote.settings_toggle):
            assert widget.isVisibleTo(content)
            assert_positive_geometry(widget, content)
            assert_scroll_target_reachable(scroll, widget)
        assert scroll.horizontalScrollBar().maximum() == 0
        assert not hasattr(remote, "_standalone_remote")
        assert content.findChild(QWidget, "remoteControlSection") is None
    finally:
        frame.left_panel.shutdown()
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()
