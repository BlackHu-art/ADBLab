"""验证五个旋钮、画质预设、字体和窄窗布局。"""

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QLabel, QWidget

from gui.styles import BaseStyles
from gui.styles.typography import FontConfig, typography_manager
from tests import test_remote_layout
from tests.test_responsive_panels import _expand_remote_settings, _resize_feature_viewport
from tests.ui_geometry_helpers import (
    assert_contained,
    assert_non_overlapping,
    mapped_rect,
    wait_for_stable_geometry,
    wait_until,
)

pytestmark = pytest.mark.ui
remote_layout = test_remote_layout.remote_layout


@pytest.mark.parametrize(
    "font_size,view_width", ((12, 780), (12, 1600), (22, 420), (22, 2600)),
)
def test_five_dials_keep_labels_and_heights_aligned(
    remote_layout, qt_application, font_size, view_width,
):
    panel, remote, scroll, content, _settings = remote_layout
    current = BaseStyles.current_font_config()
    config = FontConfig(ui_family="Arial", ui_size=font_size,
                        log_size=current.log_size, mono_family=current.mono_family)
    BaseStyles._sync_legacy_values(config)
    typography_manager.apply(config)
    _resize_feature_viewport(qt_application, panel, remote, scroll, view_width)
    dials = tuple(remote.parameter_dials.values())
    wait_for_stable_geometry(qt_application, dials)
    assert len(dials) == 5
    for dial in dials:
        assert dial.isVisibleTo(content)
        assert dial.font().pointSize() == font_size
        assert dial.height() >= dial.minimumSizeHint().height()
        assert dial.width() >= dial.fontMetrics().horizontalAdvance(dial.accessibleName())
        assert_contained(dial, content)
    assert_non_overlapping(dials, content)
    rectangles = [mapped_rect(dial, content) for dial in dials]
    assert len({rect.height() for rect in rectangles}) == 1
    positions = [(r.top(), r.left()) for r in rectangles]
    assert sorted(positions) == positions
    if view_width in (1600, 2600):
        assert len({rect.top() for rect in rectangles}) == 1
    elif view_width == 420:
        assert len({rect.top() for rect in rectangles}) > 1
    assert scroll.horizontalScrollBar().maximum() == 0


def test_runtime_font_changes_resize_presets_actions_and_dials_together(
    remote_layout, qt_application,
):
    panel, remote, scroll, content, _settings = remote_layout
    current = BaseStyles.current_font_config()
    heights = []
    remote.set_target_devices(["device-a", "device-b"])
    remote._update_status("Error", None)
    for size in (12, 22, 12):
        config = FontConfig(ui_family="Segoe UI", ui_size=size,
                            log_size=current.log_size, mono_family=current.mono_family)
        BaseStyles._sync_legacy_values(config)
        typography_manager.apply(config)
        _resize_feature_viewport(qt_application, panel, remote, scroll, 2600)
        (settings,) = remote._remote_section_groups
        session = content.findChild(QWidget, "remoteMirrorSession")
        assert session.isAncestorOf(remote.btn_mirror_diagnostics)
        assert remote.btn_mirror_diagnostics.isVisibleTo(content)
        assert mapped_rect(session, content).bottom() < mapped_rect(settings, content).top()
        assert_non_overlapping((session, settings), content)
        presets = tuple(remote.preset_selector.items.values())
        dials = tuple(remote.parameter_dials.values())
        assert remote.preset_selector.isVisibleTo(content)
        assert len({mapped_rect(w, content).top() for w in presets}) == 1
        assert len({mapped_rect(w, content).top() for w in dials}) == 1
        assert max(mapped_rect(w, content).bottom() for w in presets) < min(
            mapped_rect(w, content).top() for w in dials
        )
        controls = (remote.settings_toggle, remote.btn_mirror_diagnostics, *presets, *dials)
        for widget in controls:
            assert widget.font().pointSize() == size
            assert widget.height() >= widget.minimumSizeHint().height()
        heights.append(tuple(w.height() for w in controls))
    assert all(large > small for small, large in zip(heights[0], heights[1]))
    assert heights[2] == heights[0]


def test_header_groups_title_and_encoding_and_reflows_presets(remote_layout, qt_application):
    panel, remote, scroll, content, _settings = remote_layout
    remote.set_target_devices(["pixel-fixture"])
    remote.set_ios_devices({"ios:fixture": {"platform": "ios", "name": "测试手机"}}, "ready")
    section, = remote._remote_section_groups
    toggle = remote.settings_toggle
    label, = (w for w in section.findChildren(QLabel) if w.buddy() is remote.preset)
    for width in (180, 420, 781, 1280, 180):
        _resize_feature_viewport(qt_application, panel, remote, scroll, width)
        assert toggle.text() == toggle.accessibleName() == "收起设置"
        pivot, combo = remote.preset_selector, remote.preset
        segmented = pivot.isVisibleTo(content)
        assert combo.isVisibleTo(content) != segmented
        if width in (180, 1280):
            assert segmented == (width == 1280)
        shown = pivot if segmented else combo
        first = mapped_rect(next(iter(pivot.items.values())) if segmented else combo, content)
        codec_rect = mapped_rect(remote.codec, content)
        assert section.headerView.isAncestorOf(remote.codec)
        assert remote.mirror_settings.isAncestorOf(shown)
        assert mapped_rect(remote.settings_toggle, content).bottom() < codec_rect.top()
        assert not codec_rect.intersects(mapped_rect(shown, content))
        if width in (420, 781, 1280):
            assert label.isVisibleTo(content)
            caption = mapped_rect(label, content)
            # 按实际文案和首项测量，标题栏和窄窗正文都不能把编辑器推到行末。
            text_end = caption.left() + label.contentsRect().left()
            text_end += label.fontMetrics().horizontalAdvance(label.text())
            assert 0 <= first.left() - text_end <= 24
            assert abs(first.center().y() - caption.center().y()) <= 2
        if not segmented:
            assert combo.currentData() == "Smooth"
            assert combo.text() == combo.itemText(combo.currentIndex())
        assert mapped_rect(shown, content).bottom() < min(
            mapped_rect(dial, content).top() for dial in remote.parameter_dials.values()
        )
        assert_non_overlapping((shown, remote.codec, remote.settings_toggle), content)
        assert all(w.isVisibleTo(content) for w in remote.parameter_dials.values())
        toggle.click()
        wait_until(qt_application, remote.settings_reveal.isHidden)
        assert toggle.text() == toggle.accessibleName() == "Android 投屏设置"
        assert not any(w.isVisibleTo(content) for w in (pivot, combo))
        assert remote.preset.currentText() in remote.settings_toggle.accessibleDescription()
        _expand_remote_settings(qt_application, remote)


def test_presets_switch_to_combo_when_codec_and_segments_share_a_narrow_header(
    remote_layout, qt_application,
):
    panel, remote, scroll, content, _settings = remote_layout
    pivot = remote.preset_selector
    caption, = (w for w in content.findChildren(QLabel) if w.buddy() is remote.preset)
    original = tuple(pivot.items.values())
    pivot.items["Quality"].click()
    for width, segmented in ((1280, True), (220, False), (1280, True)):
        _resize_feature_viewport(qt_application, panel, remote, scroll, width)
        assert pivot.isVisibleTo(content) == segmented
        assert remote.preset.isVisibleTo(content) != segmented
        shown = pivot if segmented else remote.preset
        visible = [shown, remote.codec]
        if caption.isVisibleTo(content):
            visible.append(caption)
        assert_non_overlapping(visible, content)
        assert tuple(pivot.items.values()) == original
        assert pivot.currentItem() is pivot.items["Quality"]
        assert remote.preset.currentData() == "Quality"
        assert scroll.horizontalScrollBar().maximum() == 0


def test_preset_focus_and_custom_value_survive_compact_switch(remote_layout, qt_application):
    panel, remote, scroll, content, _settings = remote_layout
    selector = remote.preset_selector
    test_remote_layout.choose_dial_value(remote, "maxsize", "Default")
    assert remote.preset.currentData() == "Custom"
    first = next(iter(selector.items.values()))
    qt_application.setActiveWindow(first.window())
    first.setFocus(Qt.FocusReason.TabFocusReason)
    assert first.hasFocus()
    _resize_feature_viewport(qt_application, panel, remote, scroll, 240)
    assert remote.preset.isVisibleTo(content)
    assert remote.preset.text() == "手动"
    assert remote.preset.hasFocus()
    _resize_feature_viewport(qt_application, panel, remote, scroll, 1280)
    assert selector.items["Custom"].hasFocus()
    assert selector.currentItem() is selector.items["Custom"]
    remote.settings_toggle.click()
    assert remote.settings_toggle.hasFocus()
    wait_until(qt_application, remote.settings_reveal.isHidden)
    _expand_remote_settings(qt_application, remote)
    assert selector.currentItem() is selector.items["Custom"]
