"""验证远控页的设备行、参数分组、键盘顺序和录制联动。"""

import pytest
from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QColor
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QAbstractButton, QLabel, QWidget
from qfluentwidgets import TransparentPushButton

from gui.styles import BaseStyles
from tests.test_remote_layout import _OPTION_ORDER, choose_dial_value, dial_value
from tests.test_responsive_panels import (
    _close_feature_panel,
    _expand_remote_settings,
    _resize_feature_viewport,
    _show_feature_panel,
)
from tests.ui_geometry_helpers import assert_non_overlapping, mapped_rect, wait_for_stable_geometry

pytestmark = pytest.mark.ui


@pytest.fixture
def all_controls_tab_focus(qt_application):
    """在 Qt 进程内启用完整控件链，结束后恢复原生 Tab 偏好，不修改系统设置。"""
    hints = qt_application.styleHints()
    previous = hints.tabFocusBehavior()
    hints.setTabFocusBehavior(Qt.TabFocusBehavior.TabFocusAllControls)
    try:
        yield
    finally:
        hints.setTabFocusBehavior(previous)


@pytest.fixture
def compact_remote(qt_application, monkeypatch, isolated_app_settings):
    panel, remote, scroll, content = _show_feature_panel(
        "remote", 780, 12, qt_application, monkeypatch,
    )
    remote._settings = isolated_app_settings
    _expand_remote_settings(qt_application, remote)
    # 构建阶段用固定 12 号字体量取几何；恢复真实角色解析后，测试才能验证
    # 运行时 12→22 字号切换确实重新应用到复合控件。
    monkeypatch.delattr(BaseStyles, "font_for_role", raising=False)
    try:
        yield remote, scroll, content
    finally:
        _close_feature_panel(panel)


def test_device_list_header_releases_height_after_large_font(compact_remote, qt_application):
    from gui.styles.typography import FontConfig, typography_manager

    remote, _scroll, content = compact_remote
    remote.set_target_devices(["fixture-alpha", "fixture-beta"])
    header = remote.device_list
    label = header.count_label
    first_row = header.rows["fixture-alpha"]
    assert header.findChildren(
        QAbstractButton, options=Qt.FindChildOption.FindDirectChildrenOnly,
    ) == [remote.btn_stop]
    current = BaseStyles.current_font_config()
    heights = []
    for size in (12, 22, 12):
        config = FontConfig(ui_family="Arial", ui_size=size, log_size=current.log_size,
                            mono_family=current.mono_family)
        BaseStyles._sync_legacy_values(config)
        typography_manager.apply(config)
        wait_for_stable_geometry(qt_application, (header, label, first_row))
        assert label.isVisibleTo(content) and first_row.operation_button.isVisibleTo(content)
        assert label.height() >= label.fontMetrics().height()
        assert header.rect().contains(mapped_rect(label, header))
        assert_non_overlapping((label, first_row), header)
        heights.append(mapped_rect(header.rows["fixture-alpha"], header).top())
    assert heights[1] >= heights[0]
    assert heights[2] == heights[0]


def test_compact_form_keeps_primary_action_above_configuration(compact_remote, qt_application):
    remote, _scroll, content = compact_remote
    remote.set_target_devices(["synthetic-device"])
    size_dial = remote.parameter_dials["maxsize"]
    wait_for_stable_geometry(qt_application, (remote.device_list, size_dial))
    button = remote.device_list.rows["synthetic-device"].operation_button
    assert mapped_rect(button, content).bottom() < mapped_rect(size_dial, content).top()
    assert remote.parameter_dials["fps"].isVisibleTo(content)
    for name in ("chk_aot", "chk_fullscreen", "chk_showtouches"):
        option = getattr(remote, name)
        assert isinstance(option, TransparentPushButton) and option.isCheckable()
    assert remote._status_label.isVisibleTo(content)
    assert "已选 1 台" in remote.device_list.count_label.text()


def test_session_actions_span_settings_without_controller_entry(compact_remote):
    remote, scroll, content = compact_remote
    remote.set_target_devices(["synthetic-device"])
    session = content.findChild(QWidget, "remoteMirrorSession")
    assert session is not None, "镜像会话应独立展示，不能混入参数栏"
    assert session.isVisibleTo(content)
    session_rect = mapped_rect(session, content)
    (settings_rect,) = (
        mapped_rect(section, content) for section in remote._remote_section_groups
    )
    assert session_rect.bottom() < settings_rect.top()
    assert session_rect.left() <= settings_rect.left()
    assert session_rect.right() >= settings_rect.right()
    assert session.isAncestorOf(remote.device_list.rows["synthetic-device"].operation_button)
    assert session.isAncestorOf(remote.btn_stop)
    assert not hasattr(remote, "btn_open_controller")
    assert session.isAncestorOf(remote._status_label)
    assert session.isAncestorOf(remote._mirror_hint)
    assert scroll.horizontalScrollBar().maximum() == 0


@pytest.mark.parametrize("font_size", (12, 22))
def test_mirror_actions_reflow_without_controller_entry_or_bottom_section(
    compact_remote, qt_application, font_size,
):
    """主窗口仅保留启动和停止动作，不出现遥控入口或旧说明区。"""
    from gui.styles.typography import FontConfig, typography_manager
    from tests.ui_geometry_helpers import assert_scroll_target_reachable

    remote, scroll, content = compact_remote
    current = BaseStyles.current_font_config()
    config = FontConfig(
        ui_family="Arial", ui_size=font_size,
        log_size=current.log_size, mono_family=current.mono_family,
    )
    BaseStyles._sync_legacy_values(config)
    typography_manager.apply(config)
    session = content.findChild(QWidget, "remoteMirrorSession")
    assert not hasattr(remote, "btn_open_controller")
    assert content.findChild(QWidget, "remoteControllerEntry") is None
    assert all(label.text() != "投屏操控" for label in content.findChildren(QLabel))
    assert all(button.text() not in ("打开独立遥控器", "独立遥控器")
               for button in content.findChildren(TransparentPushButton))
    assert len(remote._remote_section_groups) == 1
    assert remote._remote_workspace_binding.widgets() == tuple(remote._remote_section_groups)
    remote.set_target_devices(["synthetic-device"])
    row = remote.device_list.rows["synthetic-device"]
    for width in (292, 420, 780, 1280, 780):
        _resize_feature_viewport(qt_application, remote.panel, remote, scroll, width)
        assert not remote.btn_stop.isVisibleTo(session)
        for button in (row.details_button, row.operation_button):
            assert button.isVisibleTo(content)
            assert button.height() >= button.minimumSizeHint().height()
            assert button.width() >= button.minimumSizeHint().width()
            field = mapped_rect(remote.parameter_dials["maxsize"], content)
            assert mapped_rect(button, content).bottom() < field.top()
            assert_scroll_target_reachable(scroll, button)
        assert_non_overlapping((row.operation_button, row.details_button), content)
        assert scroll.horizontalScrollBar().maximum() == 0
        if width == 1280:
            assert mapped_rect(row.operation_button, content).center().y() == mapped_rect(
                row.details_button, content,
            ).center().y()


@pytest.mark.parametrize("theme", ["Light", "Dark"])
@pytest.mark.parametrize("scope", ["settings", "details"])
def test_remote_transparent_buttons_only_outline_for_keyboard(
    compact_remote, qt_application, theme, scope,
):
    remote, _scroll, content = compact_remote
    BaseStyles.switch_theme(theme)
    remote.set_target_devices(["synthetic-device"])
    session = content.findChild(QWidget, "remoteMirrorSession")
    assert not session.property("remoteSectionSurface")
    assert isinstance(remote.btn_stop, TransparentPushButton)
    remote.set_device_list_context(
        ["synthetic-device"], ["synthetic-device"],
        {"synthetic-device": {"Hardware": "tensor"}}, {},
    )
    details = remote.device_list.rows["synthetic-device"].details_button
    for button in (remote.settings_toggle, remote.btn_stop, remote.btn_mirror_diagnostics, details):
        assert isinstance(button, TransparentPushButton)
        assert button.property("adblabKeyboardFocusOnly")
    button = remote.settings_toggle if scope == "settings" else details
    button.window().activateWindow()
    # Cocoa 的原生激活请求异步返回；键盘状态断言先建立 Qt 活动窗口前提。
    qt_application.setActiveWindow(button.window())
    QTest.mouseClick(button, Qt.MouseButton.LeftButton)
    qt_application.processEvents()
    size = button.size()

    def border_color():
        image = button.grab().toImage()
        return image.pixelColor(image.width() // 2, round(image.devicePixelRatio()))

    accent = QColor(BaseStyles.color("BORDER_FOCUS"))
    assert border_color() != accent
    button.clearFocus()
    button.setFocus(Qt.FocusReason.TabFocusReason)
    qt_application.processEvents()
    assert button.hasFocus()
    assert border_color() == accent
    assert button.size() == size


def test_session_and_workspace_share_outer_edges(compact_remote):
    remote, _scroll, content = compact_remote
    session = content.findChild(QWidget, "remoteMirrorSession")
    workspace = remote._remote_section_groups[0].parentWidget()
    assert mapped_rect(session, content).left() == mapped_rect(workspace, content).left()
    assert mapped_rect(session, content).right() == mapped_rect(workspace, content).right()


@pytest.mark.parametrize("width", (780, 320))
def test_session_copy_is_not_compressed_below_text_height(
    compact_remote, qt_application, width,
):
    remote, scroll, content = compact_remote
    remote.set_target_devices(["synthetic-device"])
    _resize_feature_viewport(qt_application, remote.panel, remote, scroll, width)
    for label in (remote.device_list.count_label,):
        wait_for_stable_geometry(qt_application, label)
        assert label.height() >= max(
            label.fontMetrics().height(), label.heightForWidth(label.width()),
        ), f"会话文案不应被相邻按钮压缩：{label.text()}"


def test_remote_row_actions_describe_their_target_without_device_identifier(compact_remote):
    remote, _scroll, _content = compact_remote
    device = "fixture-serial"
    remote.set_target_devices([device])
    remote.set_device_list_context([device], [device], {device: {"Model": "Pixel 8"}},
                                   {device: "设备 1 · Pixel 8"}, discovery_state="ready")
    row = remote.device_list.rows[device]
    for button in (row.check_box, row.details_button, row.operation_button):
        assert "Pixel 8" in button.toolTip() and "Pixel 8" in button.accessibleName()
        assert device not in button.toolTip() and device not in button.accessibleName()


def test_automatic_encoding_description_remains_fully_readable(
    compact_remote, qt_application,
):
    remote, _scroll, content = compact_remote
    choose_dial_value(remote, "buffer", "200")
    label = remote.codec
    wait_for_stable_geometry(qt_application, label)
    needed = label.fontMetrics().boundingRect(
        QRect(0, 0, label.contentsRect().width(), 1000),
        int(Qt.TextFlag.TextWordWrap), label.text(),
    )
    assert label.isVisibleTo(content)
    assert label.contentsRect().height() >= needed.height(), "编码信息不能被裁切"


def test_common_parameters_start_visible_and_preserve_values_when_reflowed(
    compact_remote, qt_application,
):
    remote, scroll, content = compact_remote
    assert remote.parameter_dials["maxsize"].isVisibleTo(content), "参数在主窗口保持常显"
    choose_dial_value(remote, "fps", "60")
    remote.chk_fullscreen.setChecked(True)
    identities = id(remote.parameter_dials["fps"]), id(remote.chk_fullscreen)
    for width in (320, 1280, 780):
        _resize_feature_viewport(qt_application, remote.panel, remote, scroll, width)
        assert remote.parameter_dials["maxsize"].isVisibleTo(content)
        assert dial_value(remote, "fps") == "60"
        assert scroll.horizontalScrollBar().maximum() == 0
    assert (id(remote.parameter_dials["fps"]), id(remote.chk_fullscreen)) == identities
    assert remote.chk_fullscreen.isChecked()


@pytest.mark.parametrize("width", (320, 780))
@pytest.mark.usefixtures("all_controls_tab_focus")
def test_tab_from_mirror_start_visits_every_single_page_setting(
    compact_remote, qt_application, width,
):
    remote, scroll, _content = compact_remote
    _resize_feature_viewport(qt_application, remote.panel, remote, scroll, width)
    remote.set_target_devices(["synthetic-device"])
    entry = remote.device_list.rows["synthetic-device"].operation_button
    qt_application.setActiveWindow(entry.window())
    entry.setFocus(Qt.FocusReason.TabFocusReason)
    assert entry.hasFocus()
    visited = []
    for _ in range(80):
        focused = qt_application.focusWidget()
        assert focused is not None
        QTest.keyClick(focused, Qt.Key.Key_Tab)
        if entry.hasFocus():
            break
        visited.append(qt_application.focusWidget())
    assert entry.hasFocus()
    presets = (tuple(remote.preset_selector.items.values()) if remote.preset_selector.isVisible()
               else (remote.preset,))
    controls = (remote.settings_toggle, *presets, *remote.parameter_dials.values(),
                *(getattr(remote, k) for k in _OPTION_ORDER))
    assert [w for w in visited if w in controls] == list(controls)


def test_reflow_preserves_manual_dials_and_recording_state(compact_remote, qt_application):
    remote, scroll, content = compact_remote
    choose_dial_value(remote, "buffer", "200")
    choose_dial_value(remote, "orientation", "90")
    remote.chk_turnscreenoff.setChecked(True)
    remote.chk_noplayback.setChecked(True)
    widgets = (remote.parameter_dials["buffer"], remote.parameter_dials["orientation"],
               remote.chk_turnscreenoff, remote.chk_record, remote.chk_noplayback)
    for width in (320, 1280, 780):
        _resize_feature_viewport(qt_application, remote.panel, remote, scroll, width)
        assert all(w.isVisibleTo(content) for w in widgets)
        assert remote.parameter_dials["buffer"] is widgets[0]
        assert remote.parameter_dials["orientation"] is widgets[1]
        assert dial_value(remote, "buffer") == "200" and dial_value(remote, "orientation") == "90"
        assert remote.chk_turnscreenoff.isChecked()
        assert remote.chk_noplayback.isChecked() and remote.chk_record.isChecked()


def test_compact_presets_keep_automatic_encoding_and_legacy_preference(compact_remote):
    remote, _scroll, _content = compact_remote
    assert isinstance(remote.codec, QLabel)
    assert remote.codec.text() == "自动视频编码"
    assert "启动时" in remote.codec.accessibleDescription()
    remote._settings.set("scrcpy_codec", "h265")
    for preset in ("Quality", "Custom", "Low Latency", "Balanced"):
        remote.preset_selector.items[preset].click()
        assert remote.codec.text() == "自动视频编码"
        assert remote._settings.get("scrcpy_codec") == "h265"


@pytest.mark.parametrize("width", (780, 1280))
def test_wide_form_shows_five_aligned_dials_over_two_rows_of_option_buttons(
    compact_remote, qt_application, width,
):
    remote, scroll, content = compact_remote
    _resize_feature_viewport(qt_application, remote.panel, remote, scroll, width)
    dials = tuple(remote.parameter_dials.values())
    options = tuple(getattr(remote, key) for key in _OPTION_ORDER)
    assert all(w.isVisibleTo(content) for w in (*dials, *options))
    assert_non_overlapping((*dials, *options), content)
    assert len({mapped_rect(w, content).top() for w in dials}) == 1
    area = mapped_rect(remote.mirror_settings, content)
    dial_centers = [mapped_rect(w, content).center().x() for w in dials]
    option_width = max(w.width() for w in options)
    option_centers = [mapped_rect(w, content).left() + (option_width - 1) // 2
                      for w in options[:4]]
    for centers in (dial_centers, option_centers):
        # 两种列数各自等距排布，首尾列的共同中线与正文中线重合。
        gaps = [b - a for a, b in zip(centers, centers[1:])]
        assert max(gaps) - min(gaps) <= 2
        assert abs(centers[0] + centers[-1] - 2 * area.center().x()) <= 3
    for row in (options[:4], options[4:]):
        assert len({mapped_rect(w, content).center().y() for w in row}) == 1
    for upper, lower in zip(options[:4], options[4:]):
        assert mapped_rect(upper, content).left() == mapped_rect(lower, content).left()
    assert mapped_rect(dials[-1], content).bottom() < mapped_rect(options[0], content).top()
    assert mapped_rect(options[3], content).bottom() < mapped_rect(options[4], content).top()
    assert scroll.horizontalScrollBar().maximum() == 0


def test_record_only_and_save_recording_stay_consistent(compact_remote):
    remote, _scroll, _content = compact_remote
    remote.set_target_devices(["synthetic-device"])
    remote.chk_noplayback.setChecked(True)
    assert remote.chk_record.isChecked()
    assert remote._mirror_hint.text() == "仅录制，不打开镜像窗口"
    remote.chk_record.setChecked(False)
    assert not remote.chk_noplayback.isChecked()
    assert remote._mirror_hint.text() == "每台设备将在独立窗口打开镜像"


def test_record_only_without_target_preserves_device_selection_hint(compact_remote):
    remote, _scroll, _content = compact_remote
    remote.set_target_devices([])
    remote.chk_noplayback.setChecked(True)
    assert remote.chk_record.isChecked()
    assert remote._mirror_hint.text() == "请选择操作设备，可同时启动多台"
    remote.set_target_devices(["synthetic-device"])
    assert remote._mirror_hint.text() == "仅录制，不打开镜像窗口"


@pytest.mark.parametrize("font_size", (12, 22))
def test_last_device_remains_reachable_after_window_reflow(
    qt_application, monkeypatch, isolated_app_settings, font_size,
):
    panel, remote, scroll, content = _show_feature_panel(
        "remote", 780, font_size, qt_application, monkeypatch,
    )
    try:
        devices = [f"fixture-{i}" for i in range(16)]
        remote.set_target_devices(devices)
        last = remote.device_list.rows[devices[-1]]
        for width in (780, 320, 1280, 780):
            _resize_feature_viewport(qt_application, panel, remote, scroll, width)
            assert remote.device_list.rows[devices[-1]] is last
            assert scroll.verticalScrollBar().maximum() > 0
            assert remote.locate_device(devices[-1])
            qt_application.processEvents()
            assert scroll.viewport().rect().contains(
                mapped_rect(last.check_box, scroll.viewport()).center()
            )
            assert mapped_rect(last, content).bottom() < mapped_rect(
                remote.settings_toggle, content,
            ).top()
            assert scroll.horizontalScrollBar().maximum() == 0
    finally:
        _close_feature_panel(panel)
