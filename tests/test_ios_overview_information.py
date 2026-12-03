"""验证概览页使用当前 iOS 快照呈现、复制信息，保留逐设备跳转。"""

from unittest.mock import Mock

import pytest
from PySide6.QtCore import QPoint, QRect
from PySide6.QtGui import QFont
from PySide6.QtTest import QSignalSpy
from PySide6.QtWidgets import QApplication

from gui.pages.device_hub import DeviceHubPage
from gui.styles import BaseStyles
from tests.ui_geometry_helpers import wait_until


def _record():
    return {
        "platform": "ios", "Brand": "Apple", "trust": "trusted", "name": "iPhone",
        "model_name": "iPhone XR", "Model": "iPhone11,8", "system": "iOS 18.7.12",
        "Battery Level": "0%", "Battery Status": "充电中", "CPU Architecture": "arm64e",
        "Storage Total": "64 GB", "Storage Available": "12.5 GB",
        "build_version": "22H123", "udid": "f" * 40, "SerialNumber": "private-serial",
        "Resolution": "unrelated Android metric",
    }


def test_overview_copies_only_visible_ios_readings_and_refreshes_in_place(
    qt_application, monkeypatch,
):
    clipboard = Mock()
    monkeypatch.setattr(QApplication, "clipboard", lambda: clipboard)
    page = DeviceHubPage()
    device = "ios:example"
    actions = QSignalSpy(page.device_action_requested)
    record = _record()
    page.set_ios_devices({device: record}, "ready")
    card, = page.device_cards
    try:
        assert card.name_label.text() == "iPhone XR"
        assert card.battery_label.text() == "电量 0% · 充电中"
        assert card.summary_fields["storage"].full_value() == "64 GB"
        assert not card.remote_button.isEnabled()
        page.set_ios_selection((device,), False)
        card.remote_button.click()
        assert list(actions.at(0)) == ["devices", "remote", device]
        page.set_ios_selection((), False)
        card.details_button.click()
        card.copy_details_button.click()
        entries = dict(
            line.split("：", 1) for line in clipboard.setText.call_args.args[0].splitlines()
        )
        assert entries == {
            "设备名称": "iPhone XR", "品牌": "Apple", "连接状态": "USB · 已信任",
            "系统": "iOS 18.7.12", "电池": "电量 0% · 充电中", "型号标识": "iPhone11,8",
            "存储": "64 GB", "可用存储": "12.5 GB", "CPU 架构": "arm64e",
            "系统构建号": "22H123",
        }
        page.set_ios_devices({device: {"platform": "ios", "Brand": "Apple", "name": "iPhone",
                                      "Model": "iPhone99,1", "trust": "locked"}}, "ready")
        assert page.device_cards == (card,) and card.details_button.isChecked()
        assert card.name_label.text() == "iPhone99,1"
        assert card.battery_label.isHidden() and card.summary_container.isHidden()
        card.copy_details_button.click()
        text = clipboard.setText.call_args.args[0]
        assert text.splitlines() == [
            "设备名称：iPhone99,1", "连接状态：USB · 请解锁设备",
            "品牌：Apple", "型号标识：iPhone99,1",
        ]
    finally:
        page.close()


@pytest.mark.parametrize(("width", "font_size"), [(380, 22), (960, 13)])
def test_custom_ipad_name_and_model_have_separate_readable_fields(
    qt_application, monkeypatch, width, font_size,
):
    monkeypatch.setattr(
        BaseStyles, "font_for_role",
        classmethod(lambda _cls, _role, size=None: QFont("PingFang SC", size or font_size)),
    )
    page = DeviceHubPage()
    record = {**_record(), "name": "实验室平板", "Model": "iPad13,4",
              "model_name": "iPad Pro 11-inch (3rd generation)", "system": "iPadOS 18.2"}
    try:
        page.setFixedWidth(width)
        page.resize(width, 900)
        page.show()
        page.set_ios_devices({"ios:pad": record}, "ready")
        card, = page.device_cards
        card.details_button.click()
        wait_until(qt_application, lambda: not card._details_transition_active)
        assert page.width() == width
        assert card.name_label.text() == "实验室平板"
        fields = [field for field in (*card.summary_fields.values(), *card.detail_fields.values())
                  if field.isVisible()]
        assert card.summary_fields["model_name"].value.toolTip() == record["model_name"]
        for field in fields:
            assert card.rect().contains(QRect(field.mapTo(card, QPoint()), field.size()))
            assert field.value.width() > 0
            assert field.value.accessibleDescription() == field.full_value()
    finally:
        page.close()
