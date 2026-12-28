"""在合并后的设备卡上验证镜像图标、高 DPI、目标身份与选择焦点。"""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QImage, QPainter, QRegion
from PySide6.QtWidgets import QWidget
from qfluentwidgets import CheckBox, IconWidget

from gui.device_context_coordinator import sync_device_labels, sync_device_metadata
from gui.i18n import tr
from gui.pages.device_hub import DeviceHubPage
from gui.styles import BaseStyles
from gui.widgets.device_context_bar import DeviceContextBar, DeviceRowOperation
from models.device_store import DeviceStore
from tests.test_dialog_languages import dialog_language as dialog_language
from tests.ui_geometry_helpers import (
    assert_contained,
    assert_non_overlapping,
    mapped_rect,
    wait_for_stable_geometry,
)

pytestmark = pytest.mark.ui


@pytest.mark.parametrize("scale", [1, 1.5, 2])
def test_device_info_icons_remain_legible_in_both_themes_and_row_widths(qt_application, scale):
    widget = DeviceHubPage()
    widget.set_device_context([], ["fixture:5555"], "ready")
    widget.set_device_metadata([{
        "ip": "fixture:5555", "Aversion": "14", "Resolution": "1080 × 2400",
        "Hardware": "fixture", "Battery Level": "12%",
    }])
    widget.set_ios_devices({"ios:fixture": {"platform": "ios", "trust": "trusted",
                           "system": "iOS 18", "Storage Total": "64 GiB"}}, "ready")
    widget.show()
    android, ios = widget.device_cards
    assert android.icon.width() == ios.icon.width() == 32

    def raster(icon):
        side = round(icon.width() * scale)
        image = QImage(side, side, QImage.Format.Format_ARGB32_Premultiplied)
        image.setDevicePixelRatio(scale)
        image.fill(Qt.GlobalColor.transparent)
        painter = QPainter(image)
        icon.render(painter, QPoint(), QRegion(), QWidget.RenderFlag.DrawChildren)
        painter.end()
        return image

    for width, theme in ((320, "Light"), (760, "Dark")):
        BaseStyles.switch_theme(theme)
        widget.resize(width, 650)
        qt_application.processEvents()
        for row in (android, ios):
            for icon in row.findChildren(IconWidget):
                if icon.isVisible():
                    assert icon.width() == icon.height()
                    assert icon.parentWidget().rect().contains(icon.geometry())
        for icon in (android.summary_fields["screen"].icon, ios.summary_fields["storage"].icon):
            image = raster(icon)
            assert sum(image.pixelColor(x, y).alpha() > 204 for x in range(image.width())
                       for y in range(image.height())) >= 8
        # 采样原图 256 单位画布上的眼睛、低电量警示、盘灯及无线信号圆点。
        for icon, x, y in ((android.summary_fields["system"].icon, 164, 148),
                           (android.battery_icon, 116, 156),
                           (ios.summary_fields["storage"].icon, 188, 128),
                           (android.connection_icon, 128, 204)):
            image = raster(icon)
            dot = image.pixelColor(int(x * image.width() / 256), int(y * image.height() / 256))
            assert dot.alpha() > 50 and dot.lightness() == (255 if theme == "Dark" else 0), (
                theme, icon.devicePixelRatioF(), scale, x, y, dot.getRgb(),
            )
    widget.close()


def test_metadata_sync_keeps_task_labels_separate_from_card_identity(qt_application, monkeypatch):
    """模拟全局设备栏与设备卡共享同一轮刷新，标签不得被回写为用户名称。"""
    hub = DeviceHubPage()
    bar = DeviceContextBar()
    devices = ["fixture-a", "fixture-b"]
    records = {device: {"ip": device, "Brand": "Example", "Model": "Phone"}
               for device in devices}
    monkeypatch.setattr(DeviceStore, "get_full_devices_info",
                        lambda keys: [dict(records[key]) for key in keys])
    frame = SimpleNamespace(
        left_panel=SimpleNamespace(remote_panel=None, app_panel=None),
        _device_hub=hub, _global_device_bar=bar, _device_metadata={},
        _workspace_feature_hosts={}, adb_controller=Mock(),
    )
    frame._sync_device_labels = lambda: sync_device_labels(frame)
    try:
        bar.set_context(devices[:1], devices, "ready")
        hub.set_device_context(devices[:1], devices, "ready")
        sync_device_metadata(frame, devices)
        hub.resize(820, 700)
        hub.show()
        first, second = hub.device_cards
        wait_for_stable_geometry(qt_application, (hub, first, second))
        for index, card in enumerate((first, second), start=1):
            assert card.brand_label.text() == "Example"
            assert card.name_label.text() == "Phone"
            number = f"设备 {index}"
            assert card.number_label.isVisible() and card.number_label.display_text() == number
            assert number in card.selection.accessibleName()
            assert number in card.remote_button.accessibleName()
            assert bar.device_label(card.device_id) == f"{number} · Example Phone"
        records[devices[0]]["alias"] = "Front desk"
        sync_device_metadata(frame, devices[:1], incremental=True)
        assert first.name_label.text() == "Front desk"
        assert second.name_label.text() == "Phone"
        assert first.number_label.isHidden() and second.number_label.isHidden()
        assert bar.device_label(devices[0]) == "设备 1 · Front desk"
    finally:
        hub.close()
        bar.close()


def test_same_model_rows_keep_identity_and_local_details(qt_application):
    hub = DeviceHubPage()
    devices = ["fixture-a", "fixture-b"]
    hub.set_device_context(devices[:1], devices, "ready")
    hub.set_device_labels({key: f"设备 {i} · Pixel 8" for i, key in enumerate(devices, 1)})
    hub.set_device_metadata([{"ip": key, "Model": "Pixel 8", "Hardware": "fixture-soc"}
                             for key in devices])
    first, second = hub.device_cards
    hub.show()
    first.details_button.click()
    hub.set_device_context(devices[:1], list(reversed(devices)), "ready")
    assert tuple(hub.device_cards) == (second, first)
    assert "1" in first.accessibleName() and "2" in second.accessibleName()
    assert first.details_button.isChecked() and not second.details_button.isChecked()
    assert first.detail_fields["Hardware"].full_value() == "fixture-soc"
    for width in (320, 840):
        hub.resize(width, 820)
        wait_for_stable_geometry(qt_application, (hub, first, second))
        for index, card in enumerate((first, second), start=1):
            assert str(index) in card.number_label.display_text()
            assert card.name_label.text() == "Pixel 8"
            assert_contained(card.number_label, card.identity)
            assert_non_overlapping((card.number_label, card.name_label), card.identity)
        assert first.summary_container.width() == second.summary_container.width()
        assert first.summary_container.mapTo(hub, QPoint()).x() == second.summary_container.mapTo(
            hub, QPoint(),
        ).x()
        assert hub.locate_device(devices[0]) and not hub.locate_device("missing")
    hub.close()


@pytest.mark.parametrize("ios", [False, True])
@pytest.mark.parametrize("width,font_size,language,theme", [
    (420, 12, "zh_CN", "Light"), (640, 22, "zh_CN", "Dark"),
    (420, 12, "en_US", "Dark"), (640, 22, "en_US", "Light"),
    (1024, 12, "en_US", "Light"),
])
def test_mirror_actions_stay_in_place_on_retry_and_stop(
    qt_application, monkeypatch, dialog_language, width, font_size, language, theme, ios,
):
    """失败、重试和停止不应令当前按钮换行、缩短或移到其他位置。"""
    dialog_language(language)
    monkeypatch.setattr(BaseStyles, "DEFAULT_FONT_SIZE", font_size)
    BaseStyles.switch_theme(theme)
    hub = DeviceHubPage()
    device = "ios:fixture-a" if ios else "fixture-a"
    if ios:
        hub.set_ios_devices({device: {"platform": "ios", "trust": "trusted"}}, "ready")
        hub.set_ios_selection((device,), False)
    else:
        hub.set_device_context([device], [device], "ready")
    hub.setFixedWidth(width)
    hub.resize(width, 820)
    hub.show()
    try:
        row, = hub.device_cards
        watched = (row.selection, row.details_button, row.remote_button)
        if not ios:
            watched += (row.apps_button, row.files_button)
        wait_for_stable_geometry(qt_application, (hub, row, *watched))
        assert row.width() == width
        baseline = [mapped_rect(widget, hub) for widget in watched]
        for status, action, text in (
            (tr("失败"), "retry", tr("重试")), (tr("准备中"), "stop", tr("停止")),
            (tr("连接中"), "stop", tr("停止")),
            (tr("镜像中"), "focus", tr("查看窗口")) if ios else (tr("镜像中"), "stop", tr("停止")),
            (tr("正在停止…"), "stop", tr("停止")), (tr("停止失败"), "stop", tr("停止")),
            (tr("已停止"), "start", tr("启动投屏")),
        ):
            hub.set_mirror_operations({device: DeviceRowOperation(status, action, text, True)})
            wait_for_stable_geometry(qt_application, (hub, row, *watched, row.mirror_status))
            assert [mapped_rect(widget, hub) for widget in watched] == baseline, status
            assert row.mirror_status.isVisible() and row.mirror_status.text() == status
            assert row.mirror_status.width() >= row.mirror_status.fontMetrics().horizontalAdvance(
                status,
            )
            assert row.stop_button.isVisible() == (action == "focus")
            visible = (*watched, row.mirror_status)
            if action == "focus":
                visible += (row.stop_button,)
            for widget in visible:
                assert_contained(widget, row)
            assert_non_overlapping(visible, row)
    finally:
        hub.close()


def test_generated_name_with_device_identifier_is_never_displayed(qt_application):
    hub = DeviceHubPage()
    device = "synthetic-identifier"
    hub.set_device_context([device], [device], "ready")
    hub.set_device_metadata([{"ip": device, "Model": device, "Brand": "Vendor",
                              "name": f"Vendor {device}"}])
    row, = hub.device_cards
    assert device not in row.name_label.text()
    assert device not in row.name_label.toolTip()
    assert device not in row.selection.accessibleName()
    assert device not in row.remote_button.accessibleName()
    hub.close()


def test_selection_focus_target_tracks_only_online_selectable_rows(qt_application):
    hub = DeviceHubPage()
    hub.set_device_context([], ["b", "a"], "ready")
    hub.set_mirror_operations({"b": DeviceRowOperation("镜像中", "stop", "停止", True, True)})
    hub.set_device_context([], ["a"], "ready")
    online, retained = hub.device_cards
    assert hub.selection_focus_target() is online.selection
    assert not retained.selection.isEnabled() and retained.remote_button.isEnabled()
    hub.set_mirror_operations({"b": DeviceRowOperation("正在停止…", "stop", "停止", False, True)},
                              selection_locked=True)
    assert not online.selection.isEnabled() and not retained.remote_button.isEnabled()
    assert hub.selection_focus_target() is hub.connect_button
    assert set(hub.findChildren(CheckBox)) == {card.selection for card in hub.device_cards}
    hub.close()
