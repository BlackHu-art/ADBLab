"""验证远程控制单页的统一设置区、响应式重排和共享外观契约。"""

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDial, QScrollBar, QWidget
from qfluentwidgets import (
    HorizontalSeparator,
    Pivot,
    TransparentPushButton,
    themeColor,
)

from gui.i18n import tr
from gui.styles import BaseStyles
from gui.styles.typography import FontConfig, typography_manager
from tests.mirror_hub_helpers import mount_mirror_hub, select_targets
from tests.test_responsive_panels import (
    _close_feature_panel,
    _expand_remote_settings,
    _resize_feature_viewport,
    _show_feature_panel,
)
from tests.ui_geometry_helpers import (
    activate_test_window,
    assert_non_overlapping,
    assert_positive_geometry,
    assert_scroll_target_reachable,
    mapped_rect,
    wait_for_stable_geometry,
    wait_until,
)

pytestmark = pytest.mark.ui


def dial_value(remote, key):
    dial = remote.parameter_dials[key]
    return dial.options[dial.value()][0]


def choose_dial_value(remote, key, raw):
    dial = remote.parameter_dials[key]
    dial.setValue(next(index for index, option in enumerate(dial.options) if option[0] == raw))


_DIAL_KEYS = ("maxsize", "fps", "bitrate", "buffer", "orientation")
_OPTION_ORDER = (
    "chk_aot", "chk_fullscreen", "chk_showtouches", "chk_stayawake",
    "chk_turnscreenoff", "chk_noaudio", "chk_record", "chk_noplayback",
)


def option_row_count(remote):
    """显示完整开关文案；空间不足时换行，正文内没有可见的横向滚动条。"""
    options = [getattr(remote, key) for key in _OPTION_ORDER]
    body = remote.mirror_settings
    rectangles = [mapped_rect(button, body) for button in options]
    for button, rect in zip(options, rectangles):
        assert body.rect().contains(rect)
        assert body.childAt(rect.center()) is button
        assert button.text() == button.accessibleName()
        text_width = button.fontMetrics().horizontalAdvance(button.text())
        assert rect.width() >= text_width + button.iconSize().width()
    assert not any(
        bar.isVisibleTo(body) and bar.orientation() == Qt.Orientation.Horizontal
        for bar in body.findChildren(QScrollBar)
    )
    return len({rect.top() for rect in rectangles})


@pytest.mark.parametrize("saved_preset", ("Custom", "-1"))
def test_invalid_saved_custom_parameters_keep_legal_control_values(
    qt_application, monkeypatch, isolated_app_settings, saved_preset,
):
    from gui.panels.remote_panel import RemotePanel

    monkeypatch.setattr(
        RemotePanel, "_load", lambda self, key: saved_preset if key == "preset" else "123",
    )
    panel, remote, _scroll, _content = _show_feature_panel(
        "remote", 780, 12, qt_application, monkeypatch,
    )
    try:
        assert remote.preset.currentData() == "Custom"
        for key, allowed in zip(_DIAL_KEYS, (
            remote._SIZES, remote._FPS, remote._BITRATES, remote._BUFFERS, remote._ORIENTATIONS,
        )):
            assert dial_value(remote, key) == allowed[0]
            assert remote.parameter_dials[key].accessibleDescription()
        readout = f"{dial_value(remote, 'bitrate')} Mbps"
        assert readout in remote.parameter_dials["bitrate"].toolTip()
    finally:
        _close_feature_panel(panel)


@pytest.fixture
def remote_layout(qt_application, monkeypatch, isolated_app_settings):
    current = BaseStyles.current_font_config()
    config = FontConfig(
        ui_family="Arial", ui_size=12,
        log_size=current.log_size, mono_family=current.mono_family,
    )
    BaseStyles._sync_legacy_values(config)
    typography_manager.apply(config)
    panel, remote, scroll, content = _show_feature_panel(
        "remote", 1280, 12, qt_application, monkeypatch,
        patch_font_factory=False,
    )
    remote._settings = isolated_app_settings
    _expand_remote_settings(qt_application, remote)
    try:
        yield panel, remote, scroll, content, isolated_app_settings
    finally:
        _close_feature_panel(panel)


def test_settings_disclosure_updates_summary_and_preserves_recording(
    qt_application, monkeypatch, isolated_app_settings,
):
    panel, remote, _scroll, content = _show_feature_panel(
        "remote", 850, 12, qt_application, monkeypatch,
    )
    try:
        toggle = remote.settings_toggle
        assert not toggle.isChecked()
        assert toggle.text() == "Android 投屏设置"
        assert toggle.isVisibleTo(content)
        assert not remote.mirror_settings.isVisibleTo(content)
        assert remote.preset.currentText() in toggle.accessibleDescription()
        closed_icon = toggle.icon().pixmap(24, 24).toImage()
        closed_width = toggle.width()
        _expand_remote_settings(qt_application, remote)
        assert toggle.text() == toggle.accessibleName() == "收起设置"
        assert toggle.icon().pixmap(24, 24).toImage() != closed_icon
        assert toggle.width() == closed_width
        remote.preset_selector.items["Quality"].click()
        choose_dial_value(remote, "fps", "24")
        remote.chk_record.setChecked(True)
        toggle.click()
        assert toggle.text() == toggle.accessibleName() == "Android 投屏设置"
        assert toggle.icon().pixmap(24, 24).toImage() == closed_icon
        assert "手动" in toggle.accessibleDescription()
        assert "1920 px" in toggle.accessibleDescription()
        assert "24 FPS" in toggle.accessibleDescription()
        assert "12 Mbps" in toggle.accessibleDescription()
        wait_until(qt_application, lambda: not remote.record_path.isVisibleTo(content))
        toggle.click()
        assert remote.chk_record.isChecked()
        assert remote.record_path.isVisibleTo(content)
        assert toggle.isChecked()
    finally:
        _close_feature_panel(panel)


def test_narrow_reveal_projects_session_lock_independently_of_hidden_controls(
    remote_layout, qt_application,
):
    panel, remote, scroll, content, _settings = remote_layout
    _resize_feature_viewport(qt_application, panel, remote, scroll, 320)
    toggle = remote.settings_toggle
    hint = remote._form_controller._settings_lock_hint
    for state in (remote._SESSION_IDLE, remote._SESSION_RUNNING, remote._SESSION_IDLE):
        remote._set_session_state(state)
        toggle.click()
        wait_until(qt_application, remote.settings_reveal.isHidden)
        _expand_remote_settings(qt_application, remote)
        locked = state != remote._SESSION_IDLE
        assert hint.isVisibleTo(content) == locked
        assert remote.chk_aot.isEnabled() != locked
        assert ("停止全部" in toggle.accessibleDescription()) == locked


def test_english_header_and_encoding_fit_after_narrowing(qt_application, monkeypatch):
    from gui.i18n import install_translators

    translators = install_translators(qt_application, "en_US")
    panel = None
    try:
        panel, remote, scroll, content = _show_feature_panel(
            "remote", 2200, 22, qt_application, monkeypatch,
        )
        assert remote.settings_toggle.text() == "Android mirroring settings"
        _expand_remote_settings(qt_application, remote)
        assert remote.settings_toggle.text() == "Collapse settings"
        section, = remote._remote_section_groups
        header = section.headerView
        for width in (420, 292, 2200):
            _resize_feature_viewport(qt_application, panel, remote, scroll, width)
            # 292px 的独立英文夹具比页头本身更窄；展开开关不能增加原有横向范围。
            collapsed_range = 0
            if width == 292:
                remote.settings_toggle.click()
                wait_until(qt_application, remote.settings_reveal.isHidden)
                collapsed_range = scroll.horizontalScrollBar().maximum()
                _expand_remote_settings(qt_application, remote)
            assert remote.settings_toggle.isVisibleTo(content)
            toggle = remote.settings_toggle
            assert toggle.width() >= toggle.minimumSizeHint().width()
            assert remote.codec.isVisibleTo(content)
            codec = remote.codec
            full_text = codec.accessibleName()
            assert not codec.wordWrap() and full_text in codec.toolTip()
            assert codec.fontMetrics().horizontalAdvance(codec.text()) <= codec.width() + 1
            if width == 2200:
                assert codec.text() == full_text
            assert header.isAncestorOf(remote.codec)
            assert_non_overlapping((remote.codec, remote.settings_toggle), content)
            rows = option_row_count(remote)
            assert (rows > 1) == (width < 2200)
            assert scroll.horizontalScrollBar().maximum() == collapsed_range
    finally:
        if panel is not None:
            _close_feature_panel(panel)
        for translator in reversed(translators):
            qt_application.removeTranslator(translator)


@pytest.mark.parametrize("width", (320, 850))
def test_settings_reveal_reverses_from_current_height_and_preserves_focus(
    qt_application, monkeypatch, isolated_app_settings, width,
):
    from PySide6.QtCore import QAbstractAnimation, Qt

    panel, remote, _scroll, content = _show_feature_panel(
        "remote", width, 12, qt_application, monkeypatch,
    )
    try:
        toggle = remote.settings_toggle
        # 先前的独立镜像窗口可能刚取得过前台，键盘焦点测试需要真实激活当前表单。
        activate_test_window(toggle.window())
        generation = panel._responsive_coordinator.diagnostics.generation
        toggle.click()
        reveal = remote.settings_reveal
        animation = reveal.animation
        assert animation.state() == QAbstractAnimation.State.Running
        height = remote.mirror_settings.height()
        animation.setCurrentTime(animation.duration() // 2)
        halfway = reveal.height()
        assert 0 < halfway < height
        assert remote.mirror_settings.height() == height
        toggle.click()
        assert not reveal.isEnabled()
        assert animation.startValue() == halfway
        animation.setCurrentTime(animation.duration() // 2)
        closing = reveal.height()
        assert 0 < closing < halfway
        toggle.click()
        assert reveal.isEnabled() and animation.startValue() == closing
        wait_until(qt_application, lambda: animation.state() == QAbstractAnimation.State.Stopped)
        assert reveal.height() == remote.mirror_settings.height()
        assert panel._responsive_coordinator.diagnostics.generation == generation
        assert remote.chk_aot.isVisibleTo(content)
        remote.chk_aot.setChecked(True)
        remote.chk_aot.setFocus(Qt.FocusReason.TabFocusReason)
        assert remote.chk_aot.hasFocus()
        toggle.click()
        assert toggle.hasFocus()
        wait_until(qt_application, lambda: reveal.isHidden())
        assert reveal.height() == 0 and remote.mirror_settings.isHidden()
        toggle.click()
        assert remote.chk_aot.isVisibleTo(content) and remote.chk_aot.isChecked()
    finally:
        _close_feature_panel(panel)


def test_collapsed_settings_release_space_and_all_expanded_dials_are_reachable(
    qt_application, monkeypatch,
):
    panel, remote, scroll, content = _show_feature_panel(
        "remote", 180, 22, qt_application, monkeypatch,
    )
    try:
        collapsed = content.sizeHint().height(), scroll.horizontalScrollBar().maximum()
        _expand_remote_settings(qt_application, remote)
        for widget in remote.parameter_dials.values():
            assert widget.isVisibleTo(content)
            assert_scroll_target_reachable(scroll, widget)
        assert content.sizeHint().height() > collapsed[0]
        remote.settings_toggle.click()
        wait_until(qt_application, remote.settings_reveal.isHidden)
        wait_for_stable_geometry(qt_application, (content, remote.settings_toggle))
        assert (content.sizeHint().height(), scroll.horizontalScrollBar().maximum()) == collapsed
    finally:
        _close_feature_panel(panel)


def test_expanded_settings_bottom_edge_matches_device_list(remote_layout):
    from PySide6.QtCore import QRect
    from PySide6.QtGui import QColor

    _panel, remote, _scroll, _content, _settings = remote_layout
    view = remote.mirror_settings
    stripe = view.grab(QRect(0, view.height() - 1, view.width(), 1)).toImage()
    scale = stripe.devicePixelRatio()
    border = QColor(BaseStyles.color("BORDER_COLOR"))
    for x in (0, 12, 14, view.width() // 2, view.width() - 14, view.width() - 12, view.width() - 1):
        assert stripe.pixelColor(round(x * scale), 0) == border


@pytest.mark.parametrize("width,font_size", ((320, 12), (850, 12), (530, 22), (180, 22)))
def test_disclosure_keeps_device_and_header_anchored_through_visible_frames(
    qt_application, monkeypatch, width, font_size,
):
    from PySide6.QtTest import QTest

    panel, remote, scroll, content = _show_feature_panel(
        "remote", width, font_size, qt_application, monkeypatch,
    )
    try:
        toggle = remote.settings_toggle
        scroll.setMaximumHeight(230)
        anchors = (toggle,)
        wait_for_stable_geometry(qt_application, anchors)

        def header_geometry():
            return tuple(mapped_rect(w, content).getRect() for w in anchors)

        resting = header_geometry()
        bar = scroll.verticalScrollBar()
        for expanded in (True, False):
            if not expanded:
                # 已滚到设置标题再收起时，仅随页面最大可滚范围减小而向上回收。
                bar.setValue(min(bar.maximum(), resting[-1][1] - 40))
            scroll_value = bar.value()
            toggle.click()
            reveal = remote.settings_reveal
            assert header_geometry() == resting
            dial = remote.parameter_dials["maxsize"]
            target = mapped_rect(dial, content)
            for fraction in (0.2, 0.5, 0.8):
                reveal.animation.setCurrentTime(round(reveal.animation.duration() * fraction))
                QTest.qWait(1)
                assert header_geometry() == resting
                assert mapped_rect(dial, content) == target
                assert bar.value() == min(scroll_value, bar.maximum())
            reveal.finish()
            wait_for_stable_geometry(qt_application, anchors)
            assert header_geometry() == resting
            assert remote.mirror_settings.isVisibleTo(content) == expanded
    finally:
        _close_feature_panel(panel)


def test_wide_remote_page_keeps_diagnostics_above_settings(remote_layout, qt_application):
    _panel, remote, _scroll, content, _settings = remote_layout
    remote.set_target_devices(["device-a", "device-b"])
    remote._update_status("Error", None)
    (setting,) = remote._remote_section_groups
    session = content.findChild(QWidget, "remoteMirrorSession")
    wait_for_stable_geometry(qt_application, (session, setting))
    assert session.isVisibleTo(content) and remote.btn_mirror_diagnostics.isVisibleTo(content)
    session_rect, setting_rect = mapped_rect(session, content), mapped_rect(setting, content)
    assert session_rect.bottom() < setting_rect.top()
    assert abs(session_rect.left() - setting_rect.left()) <= 2
    assert abs(session_rect.width() - setting_rect.width()) <= 2
    assert not hasattr(remote, "btn_open_controller")
    assert not hasattr(remote, "_standalone_remote")
    assert all(not widget.property("remoteKey") and not widget.property("remoteAction")
               for widget in content.findChildren(QWidget))
    assert tuple(remote.parameter_dials) == _DIAL_KEYS
    assert isinstance(remote.preset_selector, Pivot)
    for item in remote.preset_selector.items.values():
        assert item.font().pointSize() == 12
        assert item.height() >= item.fontMetrics().height()
        assert item.width() >= item.fontMetrics().horizontalAdvance(item.text())
    widgets = (remote.preset_selector, remote.codec, *remote.parameter_dials.values(),
               *(getattr(remote, name) for name in _OPTION_ORDER))
    for widget in widgets:
        assert setting.isAncestorOf(widget) and widget.isVisibleTo(content)
        assert_positive_geometry(widget, content)


def test_session_summary_stays_above_settings_through_resizing(
    remote_layout, qt_application,
):
    panel, remote, scroll, content, _settings = remote_layout
    remote.set_target_devices(["device-a", "device-b"])
    remote._update_status("Error", None)
    session = content.findChild(QWidget, "remoteMirrorSession")
    assert session is not None
    for width in (780, 420, 1280):
        _resize_feature_viewport(qt_application, panel, remote, scroll, width)
        (settings,) = (mapped_rect(section, content)
                       for section in remote._remote_section_groups)
        top = mapped_rect(session, content)
        assert top.bottom() < settings.top() < settings.bottom()
        assert top.left() <= settings.left()
        assert top.right() >= settings.right()
        assert scroll.horizontalScrollBar().maximum() == 0
        assert abs(top.left() - settings.left()) <= 2
        assert abs(top.width() - settings.width()) <= 2
        for control in (remote._status_label, remote.btn_mirror_diagnostics):
            assert session.isAncestorOf(control)
            assert_scroll_target_reachable(scroll, control)


def test_single_disclosure_exposes_all_options_across_widths(remote_layout, qt_application):
    panel, remote, scroll, content, _settings = remote_layout
    for width in (1280, 320, 1280):
        _resize_feature_viewport(qt_application, panel, remote, scroll, width)
        assert remote.codec.isVisibleTo(content)
        options = tuple(getattr(remote, k) for k in _OPTION_ORDER)
        for widget in (*remote.parameter_dials.values(), *options):
            assert widget.isVisibleTo(content)
            assert_scroll_target_reachable(scroll, widget)
        assert scroll.horizontalScrollBar().maximum() == 0


def test_settings_title_and_detail_toggle_follow_runtime_font_changes(
    remote_layout, qt_application,
):
    panel, remote, scroll, content, _settings = remote_layout
    current = BaseStyles.current_font_config()
    for size in (12, 22, 12):
        config = FontConfig(
            ui_family="Segoe UI", ui_size=size,
            log_size=current.log_size, mono_family=current.mono_family,
        )
        BaseStyles._sync_legacy_values(config)
        typography_manager.apply(config)
        _resize_feature_viewport(qt_application, panel, remote, scroll, 1280)

        (mirroring,) = remote._remote_section_groups
        assert remote.settings_toggle.isVisibleTo(content)
        assert remote.settings_toggle.font().pointSize() == size
        assert mirroring.headerView.isVisibleTo(content)
        assert remote.settings_toggle.height() >= remote.settings_toggle.fontMetrics().height()
        assert mirroring.headerView.rect().contains(
            mapped_rect(remote.codec, mirroring.headerView)
        )


def test_manual_preset_keeps_dials_and_persists_once(remote_layout, monkeypatch):
    from unittest.mock import Mock

    _panel, remote, _scroll, _content, settings = remote_layout
    combo = remote.preset
    assert [combo.itemData(i) for i in range(combo.count())] == [
        "Smooth", "Balanced", "Quality", "Low Latency", "Custom",
    ]
    remote.preset_selector.items["Quality"].click()
    values = {key: dial_value(remote, key) for key in _DIAL_KEYS}
    save = Mock(wraps=settings.set_many)
    monkeypatch.setattr(settings, "set_many", save)
    remote.preset_selector.items["Custom"].click()
    assert combo.currentText() == "手动"
    assert remote.preset_selector.currentRouteKey() == "Custom"
    assert {key: dial_value(remote, key) for key in _DIAL_KEYS} == values
    save.assert_called_once_with({
        "scrcpy_preset": "Custom", **{f"scrcpy_{key}": raw for key, raw in values.items()},
    })
    save.reset_mock()
    assert remote.reload_from_settings()
    assert remote.preset_selector.currentRouteKey() == "Custom"
    assert {key: dial_value(remote, key) for key in _DIAL_KEYS} == values
    save.assert_not_called()


def test_parameter_selectors_save_stable_values_and_select_manual_mode(remote_layout):
    _panel, remote, _scroll, _content, settings = remote_layout
    remote.preset_selector.items["Quality"].click()
    assert remote.preset.currentData() == "Quality"
    assert (dial_value(remote, "maxsize"), dial_value(remote, "fps")) == (
        "1920", "60",
    )
    assert remote.codec.text()
    assert settings.get("scrcpy_codec") == "h264"
    assert "60 FPS" in remote.parameter_dials["fps"].accessibleDescription()
    assert remote.parameter_dials["bitrate"].value() == 4
    assert settings.get("scrcpy_preset") == "Quality"

    choose_dial_value(remote, "fps", "120")
    assert dial_value(remote, "fps") == "120"
    assert settings.get("scrcpy_fps") == "120"
    assert settings.get("scrcpy_preset") == "Custom"
    assert remote.preset.currentData() == "Custom"
    assert sum(item.isSelected for item in remote.preset_selector.items.values()) == 1
    assert remote.preset_selector.currentRouteKey() == "Custom"
    assert remote.preset_selector.currentItem().isSelected

    remote.preset_selector.items["Quality"].click()
    assert remote.preset.currentData() == "Quality"
    assert dial_value(remote, "fps") == "60"
    assert settings.get("scrcpy_preset") == "Quality"

    remote.preset_selector.items["Smooth"].click()
    assert dial_value(remote, "fps") == "30"
    assert "30 FPS" in remote.parameter_dials["fps"].accessibleDescription()
    assert remote.parameter_dials["bitrate"].value() == 1
    assert settings.get("scrcpy_preset") == "Smooth"
    choose_dial_value(remote, "maxsize", "Default")
    assert settings.get("scrcpy_preset") == "Custom"
    assert sum(item.isSelected for item in remote.preset_selector.items.values()) == 1
    assert remote.preset_selector.currentItem() is remote.preset_selector.items["Custom"]


def test_buffer_orientation_and_size_dials_render_saved_values_with_their_units(remote_layout):
    _panel, remote, _scroll, _content, settings = remote_layout
    for key, raw, display in (("buffer", "100", "100 ms"), ("orientation", "90", "90°"),
                              ("orientation", "0", "自动"), ("maxsize", "Default", tr("Default")),
                              ("maxsize", "720p", "720 px")):
        choose_dial_value(remote, key, raw)
        assert settings.get(f"scrcpy_{key}") == raw
        assert display == remote.parameter_dials[key].accessibleDescription()


@pytest.mark.parametrize("preset,expected", [
    ("Smooth", ("1024", "30", "4", "50")),
    ("Balanced", ("1280", "30", "8", "20")),
    ("Quality", ("1920", "60", "12", "50")),
    ("Low Latency", ("720p", "24", "2", "0")),
])
def test_each_preset_updates_fields_saved_values_and_launch_arguments(
    remote_layout, monkeypatch, preset, expected,
):
    from services.remote import ScrcpyService
    from services.remote.scrcpy_args import build_scrcpy_args

    _panel, remote, _scroll, _content, settings = remote_layout
    monkeypatch.setattr(ScrcpyService, "require_client", lambda _path: "adb")
    monkeypatch.setattr(remote._input_engine, "window_title", lambda _device: "")
    remote.preset_selector.items["Quality" if preset != "Quality" else "Smooth"].click()
    remote.preset_selector.items[preset].click()
    keys = ("maxsize", "fps", "bitrate", "buffer")
    assert tuple(dial_value(remote, key) for key in keys) == expected
    assert tuple(settings.get(f"scrcpy_{key}") for key in keys) == expected
    assert settings.get("scrcpy_preset") == preset
    config = remote._scrcpy_config("scrcpy", "synthetic-device")
    assert tuple(getattr(config, key) for key in keys) == expected
    args = build_scrcpy_args(config)
    assert args[args.index("-m") + 1] == expected[0].replace("p", "")
    assert args[args.index("--max-fps") + 1] == expected[1]
    assert f"--video-bit-rate={expected[2]}M" in args
    if expected[3] == "0":
        assert not any(arg.startswith("--video-buffer=") for arg in args)
    else:
        assert f"--video-buffer={expected[3]}" in args


def test_default_preset_is_selected_before_user_interaction(remote_layout):
    _panel, remote, _scroll, _content, _settings = remote_layout
    assert remote.preset.currentData() == "Smooth"
    assert remote.preset_selector.currentRouteKey() == "Smooth"
    assert remote.preset_selector.items["Smooth"].isSelected
    assert tuple(dial_value(remote, key) for key in (
        "maxsize", "fps", "bitrate", "buffer",
    )) == ("1024", "30", "4", "50")


@pytest.mark.parametrize("width,font_size", ((1280, 12), (292, 22)))
def test_mirror_diagnostics_reveal_keeps_full_text_and_clears_on_recovery(
    remote_layout, qt_application, width, font_size,
):
    from PySide6.QtCore import QAbstractAnimation

    panel, remote, scroll, content, _settings = remote_layout
    config = BaseStyles.current_font_config()
    config = FontConfig(
        ui_family="Arial", ui_size=font_size,
        log_size=config.log_size, mono_family=config.mono_family,
    )
    BaseStyles._sync_legacy_values(config)
    typography_manager.apply(config)
    _resize_feature_viewport(qt_application, panel, remote, scroll, width)
    remote._last_mirror_status = "Error"
    remote._refresh_mirror_presentation()
    wait_for_stable_geometry(qt_application, content)
    remote.btn_mirror_diagnostics.click()
    reveal = remote._mirror_diagnostic_reveal
    assert reveal.animation.state() == QAbstractAnimation.State.Running
    reveal.animation.setCurrentTime(reveal.animation.duration() // 2)
    qt_application.processEvents()
    label = remote._mirror_diagnostic_label
    assert 0 < reveal.height() < label.height()
    assert label.height() >= label.heightForWidth(label.width())
    remote._last_mirror_status = ""
    remote._refresh_mirror_presentation()
    assert reveal.animation.state() == QAbstractAnimation.State.Stopped
    assert reveal.isHidden() and label.isHidden()
    assert remote.btn_mirror_diagnostics.isHidden()


@pytest.mark.parametrize("width,font_size", ((1280, 12), (292, 22)))
def test_mirror_toolbar_keeps_height_across_selection_and_session_states(
    remote_layout, qt_application, width, font_size,
):
    panel, remote, scroll, content, _settings = remote_layout
    current = BaseStyles.current_font_config()
    config = FontConfig(
        ui_family="Arial", ui_size=font_size,
        log_size=current.log_size, mono_family=current.mono_family,
    )
    BaseStyles._sync_legacy_values(config)
    typography_manager.apply(config)
    _resize_feature_viewport(qt_application, panel, remote, scroll, width)
    toolbar = content.findChild(QWidget, "remoteMirrorSession")
    assert toolbar is not None
    assert not toolbar.isVisibleTo(content)
    toggle = remote.settings_toggle
    wait_for_stable_geometry(qt_application, toggle)
    geometry = mapped_rect(toggle, content)
    from tests.test_remote_first_frame import _VisiblePaintGeometry

    probe = _VisiblePaintGeometry(content, (toggle,))
    for state in (remote._SESSION_IDLE, remote._SESSION_STARTING, remote._SESSION_RUNNING,
                  remote._SESSION_STOPPING, remote._SESSION_IDLE):
        remote._set_session_state(state)
        wait_for_stable_geometry(qt_application, toggle)
        scroll.viewport().repaint()
        assert mapped_rect(toggle, content) == geometry
        assert not toolbar.isVisibleTo(content)
        assert not remote.btn_stop.isVisibleTo(content)
        assert remote.btn_stop.text() == (
            "正在停止…" if state == remote._SESSION_STOPPING else "停止全部"
        )
    assert probe.samples
    assert all(sample == (geometry.getRect(),) for sample in probe.samples)
    remote._session_state = remote._SESSION_IDLE
    remote._last_mirror_status = "Error"
    remote._refresh_mirror_presentation()
    wait_for_stable_geometry(qt_application, toolbar)
    assert toolbar.isVisibleTo(content) and toolbar.height() >= toolbar.minimumSizeHint().height()
    assert remote.btn_mirror_diagnostics.isVisibleTo(content)
    assert_scroll_target_reachable(scroll, remote.btn_mirror_diagnostics)
    assert remote._mirror_hint.height() >= remote._mirror_hint.heightForWidth(
        remote._mirror_hint.width(),
    )
    assert_scroll_target_reachable(scroll, remote._mirror_hint)
    assert "重试" in remote._status_label.toolTip()


@pytest.mark.parametrize("theme", ("Dark", "Light"))
def test_preset_selection_marks_only_the_active_segment(remote_layout, qt_application, theme):
    from PySide6.QtCore import QAbstractAnimation

    _panel, remote, _scroll, _content, _settings = remote_layout
    BaseStyles.switch_theme(theme)
    pivot = remote.preset_selector
    for preset in ("Balanced", "Quality", "Low Latency", "Smooth", "Custom"):
        if preset == "Custom":
            choose_dial_value(remote, "maxsize", "Default")
        else:
            pivot.items[preset].click()
        wait_until(qt_application, lambda: pivot.slideAni.state() == (
            QAbstractAnimation.State.Stopped
        ))
        painted = pivot.grab().toImage()
        scale = painted.devicePixelRatio()
        for item in pivot.items.values():
            center = round(item.geometry().center().x() * scale)
            indicator = painted.pixelColor(center, round((pivot.height() - 3) * scale))
            surface = painted.pixelColor(center, round(5 * scale))
            assert item.isSelected == (item is pivot.items[preset])
            assert (indicator.name() == themeColor().name()) == item.isSelected
            assert surface.name() != themeColor().name()


@pytest.mark.parametrize("theme", ("Light", "Dark"))
@pytest.mark.parametrize("accent", ("#003366", "#ffee66"))
def test_selected_preset_keeps_contrast_through_mouse_states(
    remote_layout, qt_application, theme, accent,
):
    from PySide6.QtCore import QPoint, Qt
    from PySide6.QtTest import QTest

    _panel, remote, _scroll, _content, _settings = remote_layout
    BaseStyles.switch_theme(theme)
    BaseStyles.set_accent_color(accent)
    item = remote.preset_selector.items["Smooth"]
    item.setText("MMMM")
    wait_for_stable_geometry(qt_application, (item,))
    before = item.geometry()
    QTest.mouseMove(item, QPoint(item.width() // 2, item.height() // 2))
    for pressed in (False, True):
        if pressed:
            QTest.mousePress(item, Qt.MouseButton.LeftButton)
        qt_application.processEvents()
        painted = item.grab().toImage()
        colors = {painted.pixelColor(x, y).name()
                  for y in range(3, painted.height() - 3)
                  for x in range(3, painted.width() - 3)}
        assert ("#ffffff" if theme == "Dark" else "#000000") in colors
        assert item.geometry() == before
    QTest.mouseRelease(item, Qt.MouseButton.LeftButton)
    item.setEnabled(False)
    qt_application.processEvents()
    painted = item.grab().toImage()
    assert BaseStyles.color("TEXT_DISABLED").lower() in {
        painted.pixelColor(x, y).name() for y in range(painted.height())
        for x in range(painted.width())
    }


@pytest.mark.parametrize("width,font_size", ((292, 22), (640, 12)))
def test_session_hint_reserves_full_text_height_without_state_jumps(
    qt_application, width, font_size,
):
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QFont

    from gui.panels.remote_panel_controls import RemoteSessionHint

    texts = ("准备", "正在准备服务；可取消启动，已打开的镜像也将停止", "未能建立镜像连接，请重试。")
    hint = RemoteSessionHint(texts[0], texts)
    try:
        hint.setFont(QFont("Microsoft YaHei", font_size))
        hint.resize(width, 36)
        hint.show()
        hint.refresh_height()
        qt_application.processEvents()
        height = hint.height()
        for text in texts:
            hint.setText(text)
            qt_application.processEvents()
            required = hint.fontMetrics().boundingRect(
                0, 0, width, 10000, Qt.TextFlag.TextWordWrap, text,
            ).height()
            assert hint.height() >= required
            assert hint.height() == height
    finally:
        hint.close()
        hint.deleteLater()


def test_preset_focus_tracks_keyboard_without_changing_geometry(remote_layout, qt_application):
    from PySide6.QtCore import Qt

    _panel, remote, _scroll, _content, _settings = remote_layout
    item = remote.preset_selector.items["Smooth"]
    activate_test_window(item.window())
    before = item.geometry()
    item.clearFocus()
    item.setFocus(Qt.FocusReason.TabFocusReason)
    qt_application.processEvents()
    assert item.property("adblabKeyboardFocus") is True
    assert item.geometry() == before
    item.clearFocus()
    item.setFocus(Qt.FocusReason.MouseFocusReason)
    qt_application.processEvents()
    assert item.property("adblabKeyboardFocus") is False
    assert item.geometry() == before


def test_five_dials_have_distinct_titles_and_accessible_current_values(remote_layout):
    _panel, remote, _scroll, _content, _settings = remote_layout
    titles = []
    for key, dial in remote.parameter_dials.items():
        assert isinstance(dial, QDial)
        assert dial.minimum() == 0
        assert dial.maximum() == len(dial.options) - 1
        assert dial.accessibleName() and dial.accessibleDescription() and dial.toolTip()
        titles.append(dial.accessibleName())
    assert len(set(titles)) == 5


def test_automatic_codec_and_preset_are_above_the_dials(remote_layout):
    _panel, remote, _scroll, content, _settings = remote_layout
    first_dial_top = min(mapped_rect(w, content).top() for w in remote.parameter_dials.values())
    assert mapped_rect(remote.codec, content).bottom() < first_dial_top
    assert mapped_rect(remote.preset_selector, content).bottom() < first_dial_top
    assert_non_overlapping((remote.codec, remote.preset_selector, remote.settings_toggle), content)


@pytest.mark.parametrize("width", (1280, 180))
def test_eight_options_follow_dials_and_reflow_in_reading_order(
    remote_layout, qt_application, width,
):
    panel, remote, scroll, content, _settings = remote_layout
    _resize_feature_viewport(qt_application, panel, remote, scroll, width)
    options = [getattr(remote, name) for name in _OPTION_ORDER]
    dials = tuple(remote.parameter_dials.values())
    assert_non_overlapping((*dials, *options), content)
    rectangles = [mapped_rect(option, content) for option in options]
    assert not any(line.isVisibleTo(content)
                   for line in remote.mirror_settings.findChildren(HorizontalSeparator))
    assert rectangles[0].top() > max(mapped_rect(w, content).bottom() for w in dials)
    positions = [(r.top(), r.left()) for r in rectangles]
    assert sorted(positions) == positions
    rows = option_row_count(remote)
    assert (rows == 1) == (width == 1280)
    assert scroll.horizontalScrollBar().maximum() == 0
    assert_scroll_target_reachable(scroll, options[-1])


def test_options_fit_actual_settings_width_while_navigation_defers_reflow(
    remote_layout, qt_application,
):
    panel, remote, scroll, _content, _settings = remote_layout
    body = remote.mirror_settings
    buttons = tuple(getattr(remote, key) for key in _OPTION_ORDER)
    wide = _resize_feature_viewport(qt_application, panel, remote, scroll, 1000)
    assert body.width() == wide and option_row_count(remote) == 1
    panel.set_viewport_transition_active(True)
    generation = panel._responsive_coordinator.diagnostics.generation
    try:
        # 导航未结束时，正文可能已经缩小又放宽，两个方向都不能依赖全局布局收口。
        for width in (420, wide):
            body.setFixedWidth(width)
            wait_for_stable_geometry(qt_application, (body, *buttons))
            assert body.width() == width
            assert panel._responsive_coordinator.diagnostics.generation == generation
            assert (option_row_count(remote) == 1) == (width == wide)
    finally:
        panel.set_viewport_transition_active(False)


def test_bitrate_dial_and_legacy_configuration_stay_in_sync(remote_layout):
    _panel, remote, _scroll, _content, settings = remote_layout
    dial = remote.parameter_dials["bitrate"]
    dial.setValue(5)
    assert dial_value(remote, "bitrate") == "16"
    assert settings.get("scrcpy_bitrate") == "16"
    assert settings.get("scrcpy_preset") == "Custom"
    choose_dial_value(remote, "bitrate", "24")
    assert dial.value() == 6 and settings.get("scrcpy_bitrate") == "24"
    # 旧版存储的是原始参数值，尺寸字符串的后缀和方向必须原样回读。
    saved = {"maxsize": "1080p", "fps": "120", "bitrate": "32",
             "buffer": "150", "orientation": "270"}
    settings.set_many({"scrcpy_preset": "Custom", **{f"scrcpy_{k}": v for k, v in saved.items()}})
    assert remote.reload_from_settings()
    assert {key: dial_value(remote, key) for key in _DIAL_KEYS} == saved
    assert dial.value() == 7 and "32 Mbps" in dial.accessibleDescription()
    assert "120 FPS" in remote.parameter_dials["fps"].accessibleDescription()
    assert remote.preset_selector.currentItem() is remote.preset_selector.items["Custom"]


def test_preset_moves_dial_and_preserves_manual_orientation(remote_layout, qt_application):
    _panel, remote, _scroll, _content, settings = remote_layout
    bitrate = remote.parameter_dials["bitrate"]
    remote.parameter_dials["orientation"].setValue(1)
    bounds = bitrate.geometry()
    positions = set()
    presets = (("Balanced", "8"), ("Quality", "12"), ("Smooth", "4"), ("Low Latency", "2"))
    for preset, value in presets:
        remote.preset_selector.items[preset].click()
        wait_for_stable_geometry(qt_application, bitrate)
        assert f"{value} Mbps" in bitrate.accessibleDescription()
        assert settings.get("scrcpy_preset") == preset
        assert dial_value(remote, "orientation") == "90"
        assert "90°" in remote.parameter_dials["orientation"].accessibleDescription()
        assert bitrate.geometry() == bounds
        positions.add(bitrate.value())
    assert len(positions) == 4


@pytest.mark.parametrize("font_size", (12, 22))
def test_dial_value_changes_keep_readout_geometry(remote_layout, qt_application, font_size):
    panel, remote, scroll, content, _settings = remote_layout
    current = BaseStyles.current_font_config()
    config = FontConfig(ui_family="Arial", ui_size=font_size,
                        log_size=current.log_size, mono_family=current.mono_family)
    BaseStyles._sync_legacy_values(config)
    typography_manager.apply(config)
    _resize_feature_viewport(qt_application, panel, remote, scroll, 1280)
    for dial in remote.parameter_dials.values():
        before = mapped_rect(dial, content)
        values = set()
        for index in range(dial.maximum() + 1):
            dial.setValue(index)
            wait_for_stable_geometry(qt_application, dial)
            assert mapped_rect(dial, content) == before
            values.add(dial.accessibleDescription())
        assert len(values) == dial.maximum() + 1


@pytest.mark.parametrize("selector_name", ("preset_selector", "fps"))
def test_parameter_focus_and_selection_keep_option_geometry(
    remote_layout, qt_application, selector_name,
):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    from tests.test_remote_first_frame import _VisiblePaintGeometry

    _panel, remote, scroll, content, _settings = remote_layout
    fps = remote.parameter_dials["fps"]
    watched = (remote.preset_selector, *remote.parameter_dials.values(), remote.settings_toggle)
    wait_for_stable_geometry(qt_application, watched)
    probe = _VisiblePaintGeometry(content, watched)
    positions = tuple(mapped_rect(w, content).getRect() for w in watched)
    qt_application.setActiveWindow(scroll.window())
    if selector_name == "preset_selector":
        for item in remote.preset_selector.items.values():
            scroll.ensureWidgetVisible(item)
            item.setFocus(Qt.FocusReason.TabFocusReason)
            QTest.mouseClick(item, Qt.MouseButton.LeftButton)
            QTest.qWait(remote.preset_selector.slideAni.duration() + 20)
    else:
        scroll.ensureWidgetVisible(fps)
        fps.setFocus(Qt.FocusReason.TabFocusReason)
        assert fps.hasFocus()
        for value in range(fps.maximum() + 1):
            fps.setValue(value)
            QTest.qWait(20)
    assert probe.samples and all(sample == positions for sample in probe.samples)


def test_remote_controls_keep_existing_toggle_meanings_and_session_locks(remote_layout):
    _panel, remote, _scroll, content, _settings = remote_layout
    options = tuple(getattr(remote, name) for name in _OPTION_ORDER)
    assert all(isinstance(option, TransparentPushButton) and option.isCheckable()
               and not option.icon().isNull() for option in options)
    assert remote.chk_noaudio.isChecked()
    assert isinstance(remote.btn_stop, TransparentPushButton)
    remote.set_target_devices(["synthetic-device"])
    controls = (remote.preset_selector, *remote.parameter_dials.values(), *options)
    for state in (remote._SESSION_STARTING, remote._SESSION_RUNNING, remote._SESSION_STOPPING):
        remote._set_session_state(state)
        assert all(w.isVisibleTo(content) and not w.isEnabled() for w in controls)
        assert remote.codec.isEnabled() and remote.settings_toggle.isEnabled()
        assert "停止全部投屏后可修改" in remote.settings_toggle.accessibleDescription()
    remote._set_session_state(remote._SESSION_IDLE)
    assert all(w.isEnabled() for w in controls)


def test_remote_wide_narrow_wide_preserves_controls_values_and_check_states(
    remote_layout, qt_application,
):
    panel, remote, scroll, content, _settings = remote_layout
    _expand_remote_settings(qt_application, remote)
    remote.set_target_devices(["fixture-device", "second-device"])
    remote.preset_selector.items["Quality"].click()
    remote.chk_fullscreen.setChecked(True)
    remote.chk_record.setChecked(True)
    remote.chk_noaudio.setChecked(False)
    remote._update_status("Error", None)

    def tracked():
        return (
            remote.preset, remote.preset_selector, *remote.parameter_dials.values(),
            *remote._remote_section_groups,
            *(getattr(remote, name) for name in _OPTION_ORDER),
            remote.btn_mirror_diagnostics,
        )

    identities = tuple(id(widget) for widget in tracked())
    checks = tuple(getattr(remote, name).isChecked() for name in _OPTION_ORDER)
    (mirroring,) = remote._remote_section_groups
    session = content.findChild(QWidget, "remoteMirrorSession")
    for width in (320, 420, 1280):
        _resize_feature_viewport(qt_application, panel, remote, scroll, width)

        assert panel._responsive_coordinator.diagnostics.fallback_reason is None
        session_rect = mapped_rect(session, content)
        settings_rect = mapped_rect(mirroring, content)
        assert session_rect.bottom() < settings_rect.top()
        assert abs(session_rect.left() - settings_rect.left()) <= 2
        assert abs(session_rect.width() - settings_rect.width()) <= 2
        assert scroll.horizontalScrollBar().maximum() == 0
        assert tuple(id(widget) for widget in tracked()) == identities
        assert tuple(getattr(remote, name).isChecked() for name in _OPTION_ORDER) == checks
        assert remote.preset.currentData() == "Quality"
        assert (dial_value(remote, "fps"), dial_value(remote, "bitrate")) == ("60", "12")
        assert_non_overlapping((session, mirroring), content)
        for widget in (remote.preset_selector, remote.preset):
            if widget.isVisibleTo(content):
                assert_scroll_target_reachable(scroll, widget)


def test_remote_font_growth_keeps_every_parameter_accessible(remote_layout, qt_application):
    panel, remote, scroll, content, _settings = remote_layout
    current = BaseStyles.current_font_config()
    config = FontConfig(ui_family="Arial", ui_size=22,
                        log_size=current.log_size, mono_family=current.mono_family)
    BaseStyles._sync_legacy_values(config)
    typography_manager.apply(config)
    _resize_feature_viewport(qt_application, panel, remote, scroll, 292)
    options = tuple(getattr(remote, name) for name in _OPTION_ORDER)
    presets = (remote.preset_selector, remote.preset)
    shown = [widget for widget in presets if widget.isVisibleTo(content)]
    assert len(shown) == 1
    assert_scroll_target_reachable(scroll, shown[0])
    for theme in ("Dark", "Light"):
        BaseStyles.switch_theme(theme)
        wait_until(qt_application, lambda: panel._responsive_coordinator.diagnostics.stable)
        for widget in (*remote.parameter_dials.values(), remote.codec, *options):
            assert widget.isVisibleTo(content)
            assert widget.font().pointSize() == 22
            assert widget.height() >= widget.minimumSizeHint().height()
            assert_scroll_target_reachable(scroll, widget)
        for option in options:
            assert option.width() >= option.sizeHint().width()


def test_batch_shortcut_dispatches_once_after_device_list_reflow(
    remote_layout, qt_application, monkeypatch,
):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    panel, remote, scroll, _content, _settings = remote_layout
    hub = mount_mirror_hub(remote)
    devices = ["fixture-alpha", "fixture-beta"]
    starts = []
    monkeypatch.setattr(remote._scrcpy_controller, "_start_scrcpy",
                        lambda: starts.append(tuple(remote.selected_devices)))
    select_targets(remote, devices)
    for width in (420, 1280, 292, 1280):
        _resize_feature_viewport(qt_application, panel, remote, scroll, width)
    assert not remote._mirror_session_controls.isVisibleTo(hub)
    row = hub.device_cards[0]
    qt_application.setActiveWindow(hub.window())
    row.selection.setFocus(Qt.FocusReason.ShortcutFocusReason)
    assert row.selection.hasFocus()
    QTest.keyClick(row.selection, Qt.Key.Key_Return, Qt.KeyboardModifier.ControlModifier)
    assert starts == [tuple(devices)]
