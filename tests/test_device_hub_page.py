"""验证设备工作台的缓存投影、逐台操作与响应式布局。"""

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QPoint, QRect, Qt
from PySide6.QtGui import QColor, QFont, QPalette
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QScrollArea, QStyle, QStyleOptionButton, QVBoxLayout, QWidget
from qfluentwidgets import PushButton, TransparentPushButton
from shiboken6 import isValid

from gui.pages.device_hub import DeviceHubPage
from gui.styles import BaseStyles
from gui.widgets.device_context_bar import DeviceRowOperation
from tests.ui_geometry_helpers import wait_for_stable_geometry, wait_until


def _show_page(qt_application, width=960):
    window = QWidget()
    layout = QVBoxLayout(window)
    page = DeviceHubPage(window)
    layout.addWidget(page)
    page.set_device_metadata([
        {"ip": "demo-usb-a", "Brand": "示例", "Model": "测试手机 A", "Aversion": "14"},
        {"ip": "192.0.2.15:5555", "Brand": "示例", "Model": "测试平板 B", "Aversion": "13"},
    ])
    page.set_device_context(["demo-usb-a"], ["demo-usb-a", "192.0.2.15:5555"], "ready")
    window.resize(width, 900)
    window.show()
    qt_application.processEvents()
    return window, page


def test_device_context_only_refreshes_cards_whose_presentation_changed(qt_application):
    window, page = _show_page(qt_application)
    cards = {card.device_id: card for card in page.device_cards}
    calls = {device: 0 for device in cards}
    originals = {device: card.set_snapshot for device, card in cards.items()}
    try:
        for device, card in cards.items():
            def counted(*args, _device=device, _original=originals[device], **kwargs):
                calls[_device] += 1
                return _original(*args, **kwargs)

            card.set_snapshot = counted

        page.set_device_context(["demo-usb-a"], list(cards), "ready")
        assert calls == {device: 0 for device in cards}

        page.set_device_context([], list(cards), "ready")
        assert calls["demo-usb-a"] == 1
        assert calls["192.0.2.15:5555"] == 0
    finally:
        window.close()
        qt_application.processEvents()


def _settle_cards(qt_application, page):
    wait_until(qt_application, lambda: all(
        not card._details_transition_active for card in page.device_cards
    ))
    widgets = [page, page.toolbar, page.title_label, page.connect_button,
               page.disconnect_button, page.refresh_button]
    for card in page.device_cards:
        widgets.extend((
            card, card.action_container, card.files_button, card.remote_button, card.apps_button,
            card.selection, card.icon, card.name_label, card.brand_label,
            card.status_label, card.battery_label,
        ))
        for field in (
            *card.summary_fields.values(), *card.detail_fields.values(), card.identifier_field,
        ):
            widgets.extend((field, field.caption, field.value))
    wait_for_stable_geometry(qt_application, widgets)


def _assert_toolbar_controls_fit(page):
    bounds = []
    for control in (page.title_label, page.connect_button, page.refresh_button,
                    page.disconnect_button):
        rectangle = QRect(control.mapTo(page.toolbar, QPoint()), control.size())
        assert page.toolbar.rect().contains(rectangle)
        assert control.height() >= control.fontMetrics().height()
        bounds.append(rectangle)
    for index, rectangle in enumerate(bounds):
        assert not any(rectangle.intersects(other) for other in bounds[index + 1:])
    assert page.title_label.height() >= page.title_label.heightForWidth(page.title_label.width())


def _rich_metadata():
    return [
        {"ip": "demo-usb-a", "Brand": "示例", "Model": "测试手机 A", "Aversion": "14",
         "SDK Version": "34", "Resolution": "1080 × 2400", "Density": "420 dpi",
         "Total Memory": "8.0 GiB", "Available Memory": "3.2 GiB",
         "Storage Total": "128 GiB", "Storage Available": "64 GiB",
         "Battery Level": "84%", "Battery Status": "充电中",
         "CPU Architecture": "arm64-v8a", "Hardware": "qcom"},
        {"ip": "192.0.2.15:5555", "Brand": "示例", "Model": "测试平板 B", "Aversion": "13",
         "SDK Version": "33", "Resolution": "1600 × 2560", "Density": "320 dpi",
         "Total Memory": "6.0 GiB", "Available Memory": "2.1 GiB",
         "Storage Total": "64 GiB", "Storage Available": "21 GiB",
         "Battery Level": "62%", "Battery Status": "使用电池",
         "CPU Architecture": "arm64-v8a", "Hardware": "mt-demo"},
    ]


def test_normalized_device_metrics_have_named_summary_fields_and_hidden_details(qt_application):
    _window, page = _show_page(qt_application)
    metadata = _rich_metadata()
    page.set_device_metadata(metadata)
    _settle_cards(qt_application, page)
    for card, record in zip(page.device_cards, metadata):
        assert card.summary_fields["system"].caption.text() == "系统"
        assert card.summary_fields["screen"].caption.text() == "屏幕"
        assert card.summary_fields["memory"].caption.text() == "内存"
        assert card.summary_fields["storage"].caption.text() == "存储"
        assert card.screen_label.text() == record["Resolution"]
        assert card.memory_label.text() == record["Total Memory"]
        assert card.summary_fields["storage"].value.text() == record["Storage Total"]
        assert record["Battery Level"] in card.battery_label.text()
        assert record["Battery Status"] in card.battery_label.text()
        assert all(field.isVisible() for field in card.summary_fields.values())
        assert all(field.icon.isVisible() for field in card.summary_fields.values())
        assert not card.details_container.isVisible()
        assert not card.identifier.isVisible()
        assert not any(field.isVisible() for field in card.detail_fields.values())


@pytest.mark.parametrize("font_size", [12, 22])
def test_device_header_keeps_identity_and_status_on_one_line(
    qt_application, monkeypatch, font_size,
):
    monkeypatch.setattr(
        BaseStyles, "font_for_role",
        classmethod(lambda _cls, _role, size=None: QFont("Microsoft YaHei", size or font_size)),
    )
    window, page = _show_page(qt_application, 790)
    page.set_device_metadata(_rich_metadata())
    for width in (790, 620, 380, 790):
        window.resize(width, 1100)
        _settle_cards(qt_application, page)
        for card in page.device_cards:
            controls = (
                card.selection, card.icon, card.brand_label, card.name_label,
                card.status_label, card.battery_label,
            )
            centers = [
                widget.mapTo(card, widget.rect().center()).y()
                for widget in controls
            ]
            assert max(centers) - min(centers) <= 2
            bounds = [QRect(widget.mapTo(card, QPoint()), widget.size()) for widget in controls]
            assert all(card.rect().contains(rectangle) for rectangle in bounds)
            assert all(left.right() < right.left() for left, right in zip(bounds, bounds[1:]))
            assert abs(bounds[-1].right() - card.rect().right()) <= 1
            for label in controls[2:]:
                assert not label.wordWrap()
                assert label.height() <= label.fontMetrics().height() + 1
                assert label.toolTip() == label.text()
                assert label.accessibleDescription() == label.text()
            if width >= 620:
                assert "在线" in card.status_label.display_text()
                record = next(row for row in _rich_metadata() if row["ip"] == card.device_id)
                assert record["Battery Level"] in card.battery_label.display_text()


@pytest.mark.parametrize(("width", "name", "battery"), [
    (960, "测试设备", "84%"),
    (620, "用于验证勾选时名称省略与状态对齐的长名称", ""),
    (380, "这是一台带电量读数的长名称测试设备", "84%"),
])
def test_selecting_android_or_ios_keeps_header_geometry(qt_application, width, name, battery):
    window, page = _show_page(qt_application, width)
    android, ios = "demo-usb-a", "ios:sample"
    metadata = {"name": name, "Battery Level": battery}
    page.set_device_context([], [android], "ready")
    page.set_device_metadata([{**metadata, "ip": android, "Brand": "示例"}])
    page.set_ios_devices({ios: {**metadata, "Brand": "Apple", "platform": "ios",
                                "trust": "trusted"}}, "ready")
    page.selection_requested.connect(
        lambda targets: page.set_device_context(targets, [android], "ready")
    )
    page.ios_selection_requested.connect(
        lambda targets: page.set_ios_selection(tuple(targets), False)
    )
    _settle_cards(qt_application, page)

    def bounds(card):
        controls = (card.selection, card.name_label, card.connection_icon, card.status_label,
                    card.battery_icon, card.battery_label, card.remote_button)
        return [QRect(w.mapTo(card, QPoint()), w.size()) for w in controls if w.isVisible()]

    try:
        for card in page.device_cards:
            assert card.battery_label.isVisible() == bool(battery)
            original = bounds(card)
            for checked in (True, False):
                card.selection.click()
                _settle_cards(qt_application, page)
                assert card.selection.isChecked() == checked
                assert ("已选" in card.status_label.text()) == checked
                assert card.status_label.toolTip() == card.status_label.text()
                if width == 960:
                    assert card.status_label.display_text() == card.status_label.text()
                assert bounds(card) == original
    finally:
        window.close()


@pytest.mark.parametrize("font_size", [12, 22])
def test_summary_and_details_share_columns_and_value_alignment_after_resize(
    qt_application, monkeypatch, font_size,
):
    monkeypatch.setattr(
        BaseStyles, "font_for_role",
        classmethod(lambda _cls, _role, size=None: QFont("Microsoft YaHei", size or font_size)),
    )
    window, page = _show_page(qt_application, 790)
    records = _rich_metadata()
    page.set_device_metadata(records)
    card = page.device_cards[0]
    card.details_button.click()
    for width in (790, 1000, 380, 790):
        window.resize(width, 1100)
        _settle_cards(qt_application, page)
        summary_fields = list(card.summary_fields.values())
        detail_fields = [*card.detail_fields.values(), card.identifier_field]
        summary_columns = {field.mapTo(card, QPoint()).x() for field in summary_fields}
        detail_columns = {field.mapTo(card, QPoint()).x() for field in detail_fields}
        assert summary_columns == detail_columns
        title_x = page.title_label.mapTo(page, QPoint()).x()
        assert card.selection.mapTo(page, QPoint()).x() == title_x
        assert min(summary_columns) + card.mapTo(page, QPoint()).x() == title_x
        assert card.details_button.mapTo(page, QPoint()).x() == title_x
        button = card.details_button
        option = QStyleOptionButton()
        button.initStyleOption(option)
        content = button.style().subElementRect(
            QStyle.SubElement.SE_PushButtonContents, option, button,
        )
        assert content.left() > 0
        assert abs(content.left() - (button.rect().right() - content.right())) <= 1
        for column in summary_columns:
            values = [
                field.value.mapTo(card, QPoint()).x()
                for field in (*summary_fields, *detail_fields)
                if field.mapTo(card, QPoint()).x() == column
            ]
            assert max(values) - min(values) <= 2
    window.resize(1000, 1100)
    records[0].pop("Hardware")
    records[0].pop("Resolution")
    page.set_device_metadata(records)
    _settle_cards(qt_application, page)
    visible_summary_columns = {
        field.mapTo(card, QPoint()).x() for field in summary_fields if field.isVisible()
    }
    visible_detail_columns = {
        field.mapTo(card, QPoint()).x() for field in detail_fields if field.isVisible()
    }
    assert visible_summary_columns <= visible_detail_columns
    for column in visible_summary_columns:
        values = [
            field.value.mapTo(card, QPoint()).x()
            for field in (*summary_fields, *detail_fields)
            if field.isVisible() and field.mapTo(card, QPoint()).x() == column
        ]
        assert max(values) - min(values) <= 2


def test_details_expand_without_selection_and_survive_metadata_and_state_updates(qt_application):
    _window, page = _show_page(qt_application)
    metadata = _rich_metadata()
    page.set_device_metadata(metadata)
    card = page.device_cards[1]
    requests = QSignalSpy(page.selection_requested)
    QTest.mouseClick(card.details_button, Qt.MouseButton.LeftButton)
    _settle_cards(qt_application, page)
    assert requests.count() == 0 and not card.selection.isChecked()
    assert card.details_container.isVisible() and card.identifier.isVisible()
    for key, field in card.detail_fields.items():
        assert field.isVisible() and field.value.text() == metadata[1][key]
    metadata[1]["Storage Available"] = "20 GiB"
    page.set_device_metadata(metadata)
    page.set_device_context([], [c.device_id for c in page.device_cards], "scanning")
    assert page.device_cards[1] is card
    assert card.details_button.isChecked() and card.details_container.isVisible()
    assert card.detail_fields["Storage Available"].value.text() == "20 GiB"
    QTest.mouseClick(card.details_button, Qt.MouseButton.LeftButton)
    wait_until(qt_application, lambda: not card._details_transition_active)
    assert not card.details_container.isVisible()
    assert requests.count() == 0


def test_missing_metrics_remove_fields_while_zero_battery_is_preserved(qt_application):
    _window, page = _show_page(qt_application)
    page.set_device_metadata(_rich_metadata())
    card = page.device_cards[0]
    card.details_button.click()
    page.set_device_metadata([
        {"ip": card.device_id, "Aversion": "14", "Resolution": "Unknown",
         "Density": "N/A", "Total Memory": "-", "Battery Level": "0%"},
    ])
    _settle_cards(qt_application, page)
    assert card.battery_label.text() == "电量 0%" and card.battery_label.isVisible()
    assert card.battery_separator.isVisible()
    assert card.brand_separator.isHidden()
    assert card.summary_fields["screen"].isHidden()
    assert card.summary_fields["memory"].isHidden()
    assert all(field.isHidden() for field in card.detail_fields.values())
    assert card.details_container.isVisible() and card.identifier.isVisible()
    assert page.device_cards[1].battery_label.isHidden()
    assert page.device_cards[1].battery_separator.isHidden()


@pytest.mark.parametrize("theme", ["Light", "Dark"])
@pytest.mark.parametrize("font_size, width", [(12, 1000), (22, 380)])
def test_expanded_parameter_columns_fit_narrow_windows_and_large_fonts(
    qt_application, monkeypatch, theme, font_size, width
):
    monkeypatch.setattr(
        BaseStyles, "font_for_role",
        classmethod(lambda _cls, _role, size=None: QFont("Microsoft YaHei", size or font_size)),
    )
    BaseStyles.switch_theme(theme)
    window, page = _show_page(qt_application, width)
    page.set_device_metadata(_rich_metadata())
    card = page.device_cards[0]
    card.details_button.click()
    _settle_cards(qt_application, page)
    assert window.width() == width
    fields = [*card.summary_fields.values(), *card.detail_fields.values(), card.identifier_field]
    bounds = []
    for field in fields:
        assert field.isVisible()
        rect = QRect(field.mapTo(card, QPoint()), field.size())
        assert card.rect().contains(rect)
        assert all(not rect.intersects(other) for other in bounds)
        bounds.append(rect)
        assert field.value.height() >= field.value.heightForWidth(field.value.width())
        assert field.caption.height() >= field.caption.fontMetrics().height()
    summary_positions = {
        field.mapTo(card, QPoint()).x() for field in card.summary_fields.values()
    }
    assert len(summary_positions) == (4 if width == 1000 else 1)
    for button in (*card._buttons, card.details_button, card.copy_details_button):
        assert card.rect().contains(QRect(button.mapTo(card, QPoint()), button.size()))


def test_cached_metadata_enriches_only_discovered_devices(qt_application):
    _window, page = _show_page(qt_application)
    first = page.device_cards[0]
    assert first.name_label.text() == "测试手机 A"
    assert first.brand_label.text() == "示例"
    assert first.brand_label.isVisible()
    assert "Android 14" in first.details_label.text()
    assert "USB" in first.status_label.text()
    assert "无线" in page.device_cards[1].status_label.text()
    assert first.identifier.toolTip() == "demo-usb-a"
    assert "demo-usb-a" in first.identifier.accessibleDescription()
    page.set_device_metadata([{"ip": "not-connected", "Model": "历史设备"}])
    assert [card.device_id for card in page.device_cards] == ["demo-usb-a", "192.0.2.15:5555"]
    assert "历史设备" not in page.title_label.text()


@pytest.mark.parametrize("identity, title", [
    ({}, "测试手机"),
    ({"name": "实验室设备", "alias": "备用别名"}, "实验室设备"),
    ({"alias": "备用别名"}, "备用别名"),
    ({"name": "demo-usb-a"}, "测试手机"),
    ({"name": "device_demo-usb-a"}, "测试手机"),
])
def test_overview_title_separates_brand_and_preserves_valid_names(
    qt_application, identity, title,
):
    _window, page = _show_page(qt_application)
    page.set_device_metadata([{
        "ip": "demo-usb-a", "Brand": "示例", "Model": "测试手机", **identity,
    }])
    card = page.device_cards[0]
    _settle_cards(qt_application, page)

    assert card.name_label.text() == title
    assert card.brand_label.text() == "示例"
    assert card.brand_label.isVisible()
    assert card.brand_label.accessibleName() == "品牌"
    assert card.brand_label.textFormat() == Qt.TextFormat.PlainText
    assert card.identifier.toolTip() == "demo-usb-a"
    card.details_button.click()
    assert card.detail_fields["Brand"].full_value() == "示例"
    assert card.detail_fields["Model"].full_value() == "测试手机"


@pytest.mark.parametrize("brand", ["Unknown", "N/A", "-", "detecting", "ADB", ""])
def test_unavailable_brand_stays_hidden_with_safe_model_fallback(qt_application, brand):
    _window, page = _show_page(qt_application)
    page.set_device_metadata([{
        "ip": "demo-usb-a", "Brand": brand, "Model": "Unknown",
    }])
    card = page.device_cards[0]
    assert card.name_label.text() == "Android USB设备"
    assert card.brand_label.isHidden()
    assert card.brand_label.text() == ""


@pytest.mark.parametrize("device_id, connection_kind", [
    ("adb-demo._adb-tls-connect._tcp", "无线"),
    ("adb-demo._adb-tls-connect._tcp.", "无线"),
    ("adb-demo._adb-tls-connect._tcp.local", "无线"),
    ("adb-demo._adb-tls-connect._tcp.local.", "无线"),
    ("192.0.2.15:5555", "无线"),
    ("[2001:db8::15]:5555", "无线"),
    ("demo-usb-a", "USB"),
    ("emulator-5554", "模拟器"),
    ("demo._adb-tls-connect._tcp-unrelated", "USB"),
    ("demo._adb-tls-pairing._tcp", "USB"),
])
def test_connection_kind_survives_discovery_state_changes(
    qt_application, device_id, connection_kind,
):
    page = DeviceHubPage()
    page.set_device_context([], [device_id], "ready")
    page.resize(960, 600)
    page.show()
    qt_application.processEvents()
    card = page.device_cards[0]
    assert card.isVisible()
    assert card.name_label.text() == f"Android {connection_kind}设备"
    for state, state_text in (
        ("ready", "在线"), ("scanning", "扫描中"), ("unavailable", "连接待确认"),
    ):
        page.set_device_context([], [device_id], state)
        assert page.device_cards[0] is card
        assert card.status_label.text() == f"{connection_kind} · {state_text}"
        assert card.name_label.text() == f"Android {connection_kind}设备"


def test_header_icons_distinguish_devices_and_follow_theme(qt_application):
    """同一页里，USB、无线和模拟器的图形不能混用，主题变化后应与重新绘制相同。"""
    window, page = _show_page(qt_application)
    previous = BaseStyles.current_theme()

    def rendered(icons, enabled):
        # 单抓图标会遗漏真实底色和半像素起点，统一从合成后的窗口取同一区域。
        for icon in icons:
            icon.graphicsEffect().setEnabled(enabled)
        image = window.grab().toImage()
        scale = image.devicePixelRatioF()
        return [
            image.copy(QRect(icon.mapTo(window, QPoint()) * scale, icon.size() * scale))
            for icon in icons
        ]

    try:
        page.set_device_context([], ["demo-usb-a", "192.0.2.15:5555", "emulator-5554"], "ready")
        page.set_ios_devices({"ios:demo": {"name": "示例", "trust": "trusted"}}, "ready")
        for theme in ("Light", "Dark"):
            BaseStyles.switch_theme(theme)
            _settle_cards(qt_application, page)
            icons = [card.connection_icon for card in page.device_cards]
            assert len(icons) == 4
            images = rendered(icons, True)
            assert all(images[i] != images[j] for i, j in ((0, 1), (1, 2), (0, 2)))
            originals = rendered(icons, False)
            assert rendered(icons, True) == images
            for shown, original in zip(images, originals):
                # 透明图层合成会多一次 8 位取整。像素错位和错误图形均超出一个色阶。
                assert shown.size() == original.size() and not shown.isNull()
                assert all(abs(x - y) <= 1 for x, y in zip(shown.constBits(), original.constBits()))
    finally:
        window.close()
        window.deleteLater()
        BaseStyles.switch_theme(previous)


def test_selection_round_trip_preserves_cards_and_emits_once(qt_application):
    _window, page = _show_page(qt_application)
    cards = page.device_cards
    requests = QSignalSpy(page.selection_requested)
    page.selection_requested.connect(
        lambda selected: page.set_device_context(
            selected, ["demo-usb-a", "192.0.2.15:5555"], "ready"
        )
    )
    cards[1].selection.setFocus()
    QTest.keyClick(cards[1].selection, Qt.Key.Key_Space)
    assert requests.count() == 1
    assert requests.at(0)[0] == ["demo-usb-a", "192.0.2.15:5555"]
    assert page.device_cards == cards
    assert all(card.selection.isChecked() for card in cards)
    assert all(card.selection.isChecked() for card in page.device_cards)
    cards[0].selection.click()
    assert requests.count() == 2
    assert requests.at(1)[0] == ["192.0.2.15:5555"]


@pytest.mark.parametrize(
    "target_name", ["card", "identity", "name_label", "details_label", "identifier", "icon"]
)
def test_double_click_device_text_or_background_toggles_once_without_replacing_row(
    qt_application, target_name
):
    _window, page = _show_page(qt_application)
    cards = page.device_cards
    card = cards[1]
    if target_name == "identifier":
        card.details_button.click()
        _settle_cards(qt_application, page)
    requests = QSignalSpy(page.selection_requested)
    page.selection_requested.connect(
        lambda selected: page.set_device_context(selected, [c.device_id for c in cards], "ready")
    )
    target = card if target_name == "card" else getattr(card, target_name)
    point = QPoint(card.width() // 2, 2) if target_name == "card" else target.rect().center()
    QTest.mouseDClick(target, Qt.MouseButton.LeftButton, pos=point)
    # mouseDClick 不包含最后一次释放；遗留按下状态会阻断后续窗口的悬停事件。
    QTest.mouseRelease(target, Qt.MouseButton.LeftButton, pos=point)
    assert requests.count() == 1
    assert card.selection.isChecked()
    assert page.device_cards == cards
    QTest.mouseDClick(target, Qt.MouseButton.LeftButton, pos=point)
    QTest.mouseRelease(target, Qt.MouseButton.LeftButton, pos=point)
    assert requests.count() == 2
    assert not card.selection.isChecked()


@pytest.mark.parametrize(
    "button_name", ["files_button", "remote_button", "apps_button", "details_button"]
)
@pytest.mark.parametrize("selected", [False, True])
def test_device_action_double_click_does_not_toggle_batch_target(
    qt_application, button_name, selected
):
    _window, page = _show_page(qt_application)
    card = page.device_cards[1]
    page.set_device_context(
        [card.device_id] if selected else [], [c.device_id for c in page.device_cards], "ready"
    )
    requests = QSignalSpy(page.selection_requested)
    button = getattr(card, button_name)
    QTest.mouseDClick(button, Qt.MouseButton.LeftButton)
    QTest.mouseRelease(button, Qt.MouseButton.LeftButton)
    assert requests.count() == 0
    assert card.selection.isChecked() == selected
    button.setEnabled(False)
    QTest.mouseDClick(button, Qt.MouseButton.LeftButton)
    QTest.mouseRelease(button, Qt.MouseButton.LeftButton)
    assert requests.count() == 0


@pytest.mark.parametrize("state", ["ready", "scanning", "unavailable"])
@pytest.mark.parametrize("button_name", ["files_button", "remote_button", "apps_button"])
def test_cancelled_selection_blocks_disabled_click_and_stale_action_signal(
    qt_application, state, button_name
):
    _window, page = _show_page(qt_application)
    card = page.device_cards[0]
    page.set_device_context([], [c.device_id for c in page.device_cards], state)
    actions = QSignalSpy(page.device_action_requested)
    button = getattr(card, button_name)
    assert not button.isEnabled()
    button.click()
    card.action_requested.emit("devices", "files", card.device_id)
    assert actions.count() == 0
    assert card.details_button.isEnabled()


@pytest.mark.parametrize("state", ["scanning", "unavailable"])
def test_selected_device_cannot_submit_a_stale_action_during_scan_or_error(qt_application, state):
    _window, page = _show_page(qt_application)
    card = page.device_cards[0]
    page.set_device_context([card.device_id], [c.device_id for c in page.device_cards], state)
    actions = QSignalSpy(page.device_action_requested)
    card.action_requested.emit("apps", "manager", card.device_id)
    assert actions.count() == 0


def test_checkbox_single_click_and_double_click_removal_keep_sender_alive(qt_application):
    _window, page = _show_page(qt_application)
    card = page.device_cards[1]
    requests = QSignalSpy(page.selection_requested)
    destroyed = QSignalSpy(card.destroyed)
    QTest.mouseClick(
        card.selection, Qt.MouseButton.LeftButton, pos=QPoint(10, card.selection.height() // 2)
    )
    assert requests.count() == 1
    assert requests.at(0)[0] == ["demo-usb-a", card.device_id]
    page.set_device_context([], ["demo-usb-a", card.device_id], "ready")
    page.selection_requested.connect(
        lambda _selected: page.set_device_context([], ["demo-usb-a"], "ready")
    )
    QTest.mouseDClick(card.name_label, Qt.MouseButton.LeftButton)
    QTest.mouseRelease(card.name_label, Qt.MouseButton.LeftButton)
    assert requests.count() == 2
    assert destroyed.count() == 0 and isValid(card)
    assert card.isHidden() and "离线" in card.status_label.text()
    assert not card.selection.isEnabled() and not card.files_button.isEnabled()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert destroyed.count() == 1 and not isValid(card)


def test_optional_cached_configuration_is_shown_without_inventing_missing_fields(qt_application):
    _window, page = _show_page(qt_application)
    page.set_device_metadata([
        {"ip": "demo-usb-a", "Brand": "示例", "Model": "测试手机", "Aversion": "14",
         "SDK Version": "34", "CPU Architecture": "arm64-v8a", "Hardware": "qcom",
         "Serial Number": "must-not-appear", "IMEI": "must-not-appear"},
        {"ip": "192.0.2.15:5555", "Brand": "Unknown", "Model": "N/A", "Aversion": "-",
         "SDK Version": "unknown", "CPU Architecture": "", "Hardware": "detecting"},
    ])
    first, second = page.device_cards
    assert "API 34" in first.details_label.text()
    assert "arm64-v8a" in first.properties_label.text()
    assert "qcom" in first.detail_fields["Hardware"].value.text()
    assert not first.properties_label.isVisible()
    first.details_button.click()
    assert first.properties_label.isVisible()
    assert "已选" in first.status_label.text() and "在线" in first.status_label.text()
    assert "已选" not in second.status_label.text()
    assert second.detail_fields["CPU Architecture"].isHidden()
    assert "API" not in second.details_label.text()
    assert "must-not-appear" not in " ".join(
        label.text() for label in (first.name_label, first.details_label, first.properties_label)
    )


@pytest.mark.parametrize("state, caption", [("scanning", "扫描中"), ("unavailable", "待确认")])
def test_each_cached_device_row_reports_uncertain_connection_and_blocks_selection(
    qt_application, state, caption
):
    _window, page = _show_page(qt_application)
    cards = page.device_cards
    requests = QSignalSpy(page.selection_requested)
    page.set_device_context([cards[0].device_id], [c.device_id for c in cards], state)
    for card in cards:
        assert caption in card.status_label.text()
        assert "在线" not in card.status_label.text()
        assert not card.selection.isEnabled()
        assert not card.files_button.isEnabled()
        QTest.mouseDClick(card.name_label, Qt.MouseButton.LeftButton)
        QTest.mouseRelease(card.name_label, Qt.MouseButton.LeftButton)
    assert requests.count() == 0


def test_connection_status_color_tracks_state_and_theme_without_changing_selection(qt_application):
    _window, page = _show_page(qt_application)
    cards = page.device_cards
    requests = QSignalSpy(page.selection_requested)
    for state, caption, color_key in (
        ("ready", "在线", "LOG_SUCCESS"),
        ("scanning", "扫描中", "LOG_INFO"),
        ("unavailable", "连接待确认", "LOG_WARNING"),
        ("ready", "在线", "LOG_SUCCESS"),
    ):
        page.set_device_context([cards[0].device_id], [card.device_id for card in cards], state)
        for theme in ("Light", "Dark"):
            BaseStyles.switch_theme(theme)
            qt_application.processEvents()
            for card in cards:
                assert caption in card.status_label.text()
                assert card.status_label.palette().color(QPalette.ColorRole.WindowText) == QColor(
                    BaseStyles.color_for(theme, color_key)
                )
                assert card.selection.isChecked() == (card is cards[0])
    assert requests.count() == 0


@pytest.mark.parametrize(
    ("button_name", "section", "feature"),
    [("files_button", "devices", "files"), ("apps_button", "apps", "manager")],
)
def test_device_actions_keep_batch_selection_and_target_one_device(
    qt_application, button_name, section, feature
):
    _window, page = _show_page(qt_application)
    actions = QSignalSpy(page.device_action_requested)
    selection = QSignalSpy(page.selection_requested)
    card = page.device_cards[1]
    page.set_device_context(
        ["demo-usb-a", card.device_id], ["demo-usb-a", card.device_id], "ready"
    )
    getattr(card, button_name).click()
    assert actions.count() == 1
    assert actions.at(0) == [section, feature, "192.0.2.15:5555"]
    assert selection.count() == 0
    assert page.device_cards[0].selection.isChecked()
    assert card.selection.isChecked()


def test_unavailable_snapshot_stays_visible_without_new_device_actions(qt_application):
    _window, page = _show_page(qt_application)
    card = page.device_cards[0]
    actions = QSignalSpy(page.device_action_requested)
    page.set_device_context(["demo-usb-a"], ["demo-usb-a", "192.0.2.15:5555"], "unavailable")
    assert page.device_cards[0] is card
    assert page.title_label.text() == "设备列表" and "待确认" in card.status_label.text()
    assert not card.files_button.isEnabled()
    card.files_button.click()
    assert actions.count() == 0
    page.set_device_context(["demo-usb-a"], ["demo-usb-a", "192.0.2.15:5555"], "ready")
    assert card.files_button.isEnabled()


def test_removed_card_is_deferred_and_cannot_open_disconnected_device(qt_application):
    _window, page = _show_page(qt_application)
    removed = page.device_cards[0]
    actions = QSignalSpy(page.device_action_requested)
    page.set_device_context([], ["192.0.2.15:5555"], "ready")
    assert isValid(removed)
    assert removed.isHidden()
    removed.files_button.click()
    removed.action_requested.emit("devices", "files", removed.device_id)
    assert actions.count() == 0
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert not isValid(removed)


@pytest.mark.parametrize("state", ["empty", "scanning", "unavailable"])
def test_empty_states_offer_connection_without_placeholder_devices(qt_application, state):
    page = DeviceHubPage()
    page.set_device_context([], [], state)
    page.show()
    qt_application.processEvents()
    assert page.device_cards == ()
    assert page.empty_card.isVisible()
    title_x = page.title_label.mapTo(page, QPoint()).x()
    assert page.empty_title.mapTo(page, QPoint()).x() == title_x
    assert page.empty_description.mapTo(page, QPoint()).x() == title_x
    assert not page.cards_container.isVisible()
    assert [button for button in page.findChildren(PushButton) if button.isVisible()] == [
        page.connect_button, page.disconnect_button,
    ]
    assert page.connect_button.isEnabled() == (state != "scanning")
    assert page.refresh_button.isVisible()
    assert page.refresh_button.isEnabled() == (state != "scanning")
    request = QSignalSpy(page.connect_requested)
    page.connect_button.click()
    assert request.count() == (state != "scanning")


@pytest.mark.parametrize("theme", ["Light", "Dark"])
@pytest.mark.usefixtures("all_controls_tab_focus")
def test_connection_toggle_only_shows_focus_border_for_keyboard(qt_application, theme):
    BaseStyles.switch_theme(theme)
    window, page = _show_page(qt_application)
    window.activateWindow()
    button = page.connect_button
    request = QSignalSpy(page.connect_requested)
    page.connect_requested.connect(lambda: page.set_connection_expanded(button.isChecked()))
    page.disconnect_button.setFocus()
    qt_application.processEvents()
    focus_color = QColor(BaseStyles.color_for(theme, "BORDER_FOCUS"))

    def border_color():
        image = button.grab().toImage()
        return image.pixelColor(image.width() // 2, round(image.devicePixelRatio()))

    for expanded in (True, False):
        QTest.mouseClick(button, Qt.MouseButton.LeftButton)
        qt_application.processEvents()
        assert button.isChecked() is expanded
        assert border_color() != focus_color
    assert request.count() == 2

    page.disconnect_button.setFocus()
    QTest.keyClick(page.disconnect_button, Qt.Key.Key_Backtab)
    qt_application.processEvents()
    assert button.hasFocus()
    assert border_color() == focus_color
    QTest.keyClick(button, Qt.Key.Key_Space)
    qt_application.processEvents()
    assert button.isChecked()
    assert request.count() == 3
    assert border_color() == focus_color

    QTest.mouseClick(button, Qt.MouseButton.LeftButton)
    qt_application.processEvents()
    assert not button.isChecked()
    assert request.count() == 4
    assert border_color() != focus_color


@pytest.mark.parametrize("state", ["ready", "scanning", "unavailable"])
@pytest.mark.parametrize("selected", [[], ["demo-usb-a", "192.0.2.15:5555"]])
def test_device_overview_toolbar_preserves_selected_device_disconnect(
    qt_application, state, selected,
):
    _window, page = _show_page(qt_application)
    cards = page.device_cards
    page.set_device_context(selected, [card.device_id for card in cards], state)
    disconnect = QSignalSpy(page.disconnect_requested)
    selection = QSignalSpy(page.selection_requested)

    assert page.disconnect_button.isVisible()
    assert page.disconnect_button.text() == "断开"
    assert page.disconnect_button.accessibleName() == "断开已勾选设备的 ADB 连接"
    assert page.disconnect_button.toolTip() == "断开已勾选设备的 ADB 连接"
    assert page.disconnect_button.isEnabled() == bool(selected)
    page.disconnect_button.click()
    assert disconnect.count() == int(bool(selected))
    assert selection.count() == 0 and page.device_cards == cards
    assert [card.device_id for card in cards if card.selection.isChecked()] == selected

    page.set_device_context([], [card.device_id for card in cards], "ready")
    page.disconnect_button.click()
    assert disconnect.count() == int(bool(selected))


def test_overview_refresh_and_disconnect_keep_separate_single_requests(qt_application):
    _window, page = _show_page(qt_application)
    refresh = QSignalSpy(page.refresh_requested)
    disconnect = QSignalSpy(page.disconnect_requested)
    page.refresh_button.click()
    assert (refresh.count(), disconnect.count()) == (1, 0)
    QTest.mouseClick(page.disconnect_button, Qt.MouseButton.LeftButton)
    assert (refresh.count(), disconnect.count()) == (1, 1)
    page.hide()
    qt_application.processEvents()
    assert (refresh.count(), disconnect.count()) == (1, 1)


@pytest.mark.parametrize("theme", ["Light", "Dark"])
@pytest.mark.parametrize("font_size", [12, 22])
@pytest.mark.parametrize("width", [380, 1000])
def test_device_cards_fit_actual_fonts_and_preserve_keyboard_actions(
    qt_application, monkeypatch, theme, font_size, width
):
    monkeypatch.setattr(
        BaseStyles, "font_for_role",
        classmethod(lambda _cls, _role, size=None: QFont("Microsoft YaHei", size or font_size)),
    )
    BaseStyles.switch_theme(theme)
    window, page = _show_page(qt_application, width)
    page.set_device_metadata([
        {"ip": "demo-usb-a", "Brand": "用于演示较长品牌名称的设备制造商",
         "Model": "用于演示的长名称 Android 测试设备", "Aversion": "14"},
    ])
    _settle_cards(qt_application, page)
    assert window.width() == width
    assert page.width() <= width
    _assert_toolbar_controls_fit(page)
    assert page.disconnect_button.font().pointSize() == font_size
    for card in page.device_cards:
        assert card.geometry().right() < page.width()
        assert card.name_label.font().pointSize() == font_size
        if card.brand_label.isVisible():
            assert card.brand_label.font().pointSize() == font_size
            assert card.brand_label.height() >= card.brand_label.heightForWidth(
                card.brand_label.width()
            )
            assert card.brand_label.geometry().right() < card.name_label.geometry().left()
            assert abs(card.name_label.geometry().center().y()
                       - card.brand_label.geometry().center().y()) <= 1
            assert card.rect().contains(QRect(
                card.brand_label.mapTo(card, QPoint()), card.brand_label.size(),
            ))
        assert card.identifier.font().pointSize() == font_size
        assert card.selection.focusPolicy() != Qt.FocusPolicy.NoFocus
        buttons = (card.files_button, card.remote_button, card.apps_button)
        for button in buttons:
            assert isinstance(button, TransparentPushButton)
            assert button.isVisible()
            assert button.height() >= button.sizeHint().height()
            assert button.width() >= button.sizeHint().width()
            assert button.geometry().right() < card.action_container.width()
            assert button.geometry().bottom() < card.action_container.height()
            assert button.focusPolicy() != Qt.FocusPolicy.NoFocus
            assert button.toolTip()
        for index, button in enumerate(buttons):
            assert not any(
                button.geometry().intersects(other.geometry()) for other in buttons[index + 1:]
            )
    first, second = page.device_cards
    assert first.geometry().bottom() < second.geometry().top()
    if width == 1000:
        assert first.files_button.y() == first.remote_button.y() == first.apps_button.y()


def test_metadata_text_remains_plain_and_long_identifier_is_accessible(qt_application):
    page = DeviceHubPage()
    device_id = "demo-" + "synthetic-identifier-" * 5
    page.set_device_metadata([{"ip": device_id, "Model": "<b>字面设备名称</b>"}])
    page.set_device_context([], [device_id], "ready")
    page.resize(380, 500)
    page.show()
    qt_application.processEvents()
    card = page.device_cards[0]
    assert card.name_label.textFormat() == Qt.TextFormat.PlainText
    assert card.name_label.text() == "<b>字面设备名称</b>"
    assert card.identifier.toolTip() == device_id
    assert card.identifier.accessibleDescription() == device_id
    assert len(card.identifier.text()) < len(device_id)


@pytest.mark.parametrize("selected", [[], ["demo-usb-a"], ["demo-usb-a", "192.0.2.15:5555"]])
def test_device_actions_have_one_entry_per_card_without_a_duplicate_footer(
    qt_application, selected,
):
    _window, page = _show_page(qt_application)
    page.set_device_context(selected, ["demo-usb-a", "192.0.2.15:5555"], "ready")
    _settle_cards(qt_application, page)
    actions = {
        button
        for card in page.device_cards
        for button in (card.files_button, card.remote_button, card.apps_button)
    }
    assert {
        button for button in page.findChildren(PushButton) if button.isVisible()
    } == actions | {page.connect_button, page.disconnect_button} | {
        card.details_button for card in page.device_cards
    }
    for card in page.device_cards:
        assert card.apps_button.text() == "应用管理"
        assert card.files_button.isEnabled() == (card.device_id in selected)
    assert [c.device_id for c in page.device_cards if c.selection.isChecked()] == selected


def test_owner_destruction_releases_cards_before_late_style_signals(qt_application):
    window, page = _show_page(qt_application)
    cards = page.device_cards
    destroyed = QSignalSpy(page.destroyed)
    window.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert destroyed.count() == 1
    assert not isValid(page)
    assert all(not isValid(card) for card in cards)
    BaseStyles.ui_font_changed.emit(BaseStyles.current_font_config())
    BaseStyles.theme_changed.emit(BaseStyles.current_theme)
    qt_application.processEvents()


@pytest.mark.parametrize("theme", ["Light", "Dark"])
@pytest.mark.parametrize("width", [380, 620])
def test_font_resize_round_trip_reflows_existing_controls(
    qt_application, monkeypatch, theme, width,
):
    size = 12
    monkeypatch.setattr(
        BaseStyles, "font_for_role",
        classmethod(lambda _cls, _role, size=None: QFont("Microsoft YaHei", size or current[0])),
    )
    current = [size]
    BaseStyles.switch_theme(theme)
    _window, page = _show_page(qt_application, width)
    _settle_cards(qt_application, page)
    _assert_toolbar_controls_fit(page)
    card = page.device_cards[0]
    baseline = card.height()
    current[0] = 22
    BaseStyles.ui_font_changed.emit(BaseStyles.current_font_config())
    _settle_cards(qt_application, page)
    _assert_toolbar_controls_fit(page)
    assert page.device_cards[0] is card
    assert card.name_label.font().pointSize() == 22
    assert card.height() > baseline
    current[0] = 12
    BaseStyles.ui_font_changed.emit(BaseStyles.current_font_config())
    _settle_cards(qt_application, page)
    _assert_toolbar_controls_fit(page)
    assert card.height() == baseline


def test_existing_rows_shrink_after_font_change_without_expanding_window(
    qt_application, monkeypatch
):
    window, page = _show_page(qt_application, 1050)
    page.set_device_metadata([
        {"ip": "demo-usb-a", "Brand": "示例", "Model": "测试手机 A", "Aversion": "14",
         "SDK Version": "34", "CPU Architecture": "arm64-v8a", "Hardware": "qcom"},
    ])
    monkeypatch.setattr(
        BaseStyles, "font_for_role",
        classmethod(lambda _cls, _role, size=None: QFont("Microsoft YaHei", size or 22)),
    )
    page._apply_fonts()
    window.resize(380, 1100)
    _settle_cards(qt_application, page)
    assert window.width() == 380
    assert page.toolbar.height() <= page.title_label.height() + page._toolbar_actions.height() + 12
    assert page._toolbar_actions.height() <= page.connect_button.height() * 2 + 8
    for card in page.device_cards:
        assert card.width() <= page.width()
        labels = [card.name_label, card.status_label, card.details_label, card.properties_label]
        visible_labels = [label for label in labels if label.isVisible()]
        for label in visible_labels:
            assert label.height() >= label.heightForWidth(label.width())
        for first, second in zip(visible_labels, visible_labels[1:]):
            first_bounds = QRect(first.mapTo(card, QPoint()), first.size())
            second_bounds = QRect(second.mapTo(card, QPoint()), second.size())
            assert not first_bounds.intersects(second_bounds)


def _capture_copied_details(monkeypatch):
    import gui.pages.device_hub as device_hub

    copied = []

    class FakeClipboard:
        def setText(self, text):
            copied.append(text)

    monkeypatch.setattr(device_hub.QApplication, "clipboard", lambda: FakeClipboard())
    return copied


def test_copy_details_is_explicit_local_and_contains_the_current_complete_card(
    qt_application, monkeypatch,
):
    copied = _capture_copied_details(monkeypatch)
    _window, page = _show_page(qt_application)
    records = _rich_metadata()
    page.set_device_metadata(records)
    first, card = page.device_cards
    assert not card.copy_details_button.isVisible()
    card.details_button.click()
    assert card.copy_details_button.isVisible()
    assert not first.copy_details_button.isVisible()
    assert copied == []
    records[1]["Storage Available"] = "19 GiB"
    records[1]["Battery Level"] = "0%"
    page.set_device_metadata(records)
    page.set_device_context([], [row.device_id for row in page.device_cards], "scanning")
    assert page.device_cards[1] is card and card.details_button.isChecked()
    assert card.copy_details_button.isEnabled()
    requests = QSignalSpy(page.selection_requested)
    card.copy_details_button.click()
    assert len(copied) == 1 and requests.count() == 0
    values = dict(line.split("：", 1) for line in copied[0].splitlines())
    assert values == {
        "设备名称": "测试平板 B", "设备标识": "192.0.2.15:5555",
        "连接状态": "无线 · 扫描中", "电池": "电量 0% · 使用电池",
        "系统": "Android 13 · API 33", "屏幕": "1600 × 2560",
        "内存": "6.0 GiB", "存储": "64 GiB", "品牌": "示例", "型号": "测试平板 B",
        "CPU 架构": "arm64-v8a", "硬件平台": "mt-demo", "屏幕密度": "320 dpi",
        "可用内存": "2.1 GiB", "可用存储": "19 GiB",
    }
    assert card.copy_details_button.text() == "已复制"
    card._copy_feedback_timer.stop()
    card._copy_feedback_timer.timeout.emit()
    assert card.copy_details_button.text() == "复制详情"
    assert len(copied) == 1


def test_copy_details_keeps_full_identifier_and_omits_missing_or_raw_metadata(
    qt_application, monkeypatch,
):
    copied = _capture_copied_details(monkeypatch)
    _window, page = _show_page(qt_application, 380)
    device_id = "demo-" + "synthetic-identifier-" * 5
    page.set_device_metadata([{
        "ip": device_id, "name": "<b>测试设备</b>", "Aversion": "14",
        "Hardware": "unknown", "Density": "N/A", "Serial Number": "private-raw-value",
        "IMEI": "private-raw-value", "Mac": "private-raw-value",
    }])
    page.set_device_context([], [device_id], "unavailable")
    card = page.device_cards[0]
    card.details_button.click()
    _settle_cards(qt_application, page)
    assert len(card.identifier.text()) < len(device_id)
    assert copied == []
    card.copy_details_button.setFocus()
    QTest.keyClick(card.copy_details_button, Qt.Key.Key_Space)
    assert copied == [
        f"设备名称：<b>测试设备</b>\n设备标识：{device_id}\n"
        "连接状态：USB · 连接待确认\n系统：Android 14"
    ]
    requests = QSignalSpy(page.selection_requested)
    QTest.mouseDClick(card.copy_details_button, Qt.MouseButton.LeftButton)
    QTest.mouseRelease(card.copy_details_button, Qt.MouseButton.LeftButton)
    assert requests.count() == 0
    assert qt_application.mouseButtons() == Qt.MouseButton.NoButton


@pytest.mark.parametrize("width", [380, 860])
def test_expanded_details_and_copy_fit_the_scroll_owner_at_large_font(
    qt_application, monkeypatch, width,
):
    copied = _capture_copied_details(monkeypatch)
    monkeypatch.setattr(
        BaseStyles, "font_for_role",
        classmethod(lambda _cls, _role, size=None: QFont("Microsoft YaHei", size or 22)),
    )
    scroll = QScrollArea()
    scroll.setWidgetResizable(True)
    page = DeviceHubPage()
    scroll.setWidget(page)
    page.set_device_metadata(_rich_metadata())
    page.set_device_context([], [record["ip"] for record in _rich_metadata()], "ready")
    scroll.resize(width, 700)
    scroll.show()
    for card in page.device_cards:
        card.details_button.click()
    _settle_cards(qt_application, page)
    assert scroll.width() == width
    assert scroll.horizontalScrollBar().maximum() == 0
    for card in page.device_cards:
        summary_columns = {field.x() for field in card.summary_fields.values()}
        assert len(summary_columns) == (2 if width == 860 else 1)
        assert all(field.icon.width() <= 24 for field in card.summary_fields.values())
        for widget in (card.summary_container, card.details_container, card.copy_details_button):
            rect = QRect(widget.mapTo(card, QPoint()), widget.size())
            assert card.rect().contains(rect)
        button = card.copy_details_button
        scroll.ensureWidgetVisible(button)
        qt_application.processEvents()
        bounds = QRect(button.mapTo(scroll.viewport(), QPoint()), button.size())
        assert scroll.viewport().rect().contains(bounds)
        assert button.width() >= button.sizeHint().width()
        button.click()
    assert len(copied) == 2


@pytest.mark.parametrize("width", [380, 860])
def test_long_translated_detail_captions_choose_columns_that_fit(
    qt_application, monkeypatch, width,
):
    monkeypatch.setattr(
        BaseStyles, "font_for_role",
        classmethod(lambda _cls, _role, size=None: QFont("Microsoft YaHei", size or 22)),
    )
    _window, page = _show_page(qt_application, width)
    page.set_device_metadata(_rich_metadata())
    card = page.device_cards[0]
    card.detail_fields["Hardware"].caption.setText("Hardware platform")
    card.detail_fields["Available Memory"].caption.setText("Available memory")
    card.detail_fields["Storage Available"].caption.setText("Available storage")
    card.details_button.click()
    _settle_cards(qt_application, page)
    for field in (*card.detail_fields.values(), card.identifier_field):
        assert field.caption.width() >= field.caption.fontMetrics().horizontalAdvance(
            field.caption.text()
        )
        caption_bounds = QRect(field.caption.mapTo(field, QPoint()), field.caption.size())
        assert field.rect().contains(caption_bounds)


@pytest.mark.parametrize("font_size,width", [(12, 1000), (22, 1000), (12, 380), (22, 380)])
def test_device_parameters_keep_keys_and_values_on_one_compact_row(
    qt_application, monkeypatch, font_size, width,
):
    """摘要与展开详情按单行键值对展示，字体和窗口变化不会重新叠成两行。"""

    monkeypatch.setattr(
        BaseStyles, "font_for_role",
        classmethod(lambda _cls, _role, size=None: QFont("Microsoft YaHei", size or font_size)),
    )
    window, page = _show_page(qt_application, width)
    page.set_device_metadata(_rich_metadata())
    card = page.device_cards[0]
    card.details_button.click()
    _settle_cards(qt_application, page)
    assert window.width() == width
    for fields in (
        tuple(card.summary_fields.values()), (*card.detail_fields.values(), card.identifier_field),
    ):
        value_starts = {}
        for field in fields:
            caption = QRect(field.caption.mapTo(field, QPoint()), field.caption.size())
            value = QRect(field.value.mapTo(field, QPoint()), field.value.size())
            assert caption.right() < value.left()
            assert abs(caption.center().y() - value.center().y()) <= 1
            assert field.height() <= max(
                field.caption.fontMetrics().height(), field.value.fontMetrics().height(), 24,
            ) + 2
            assert field.rect().contains(caption)
            assert field.rect().contains(value)
            value_starts.setdefault(field.x(), set()).add(value.x())
        assert all(len(starts) == 1 for starts in value_starts.values())


def test_compact_long_parameter_keeps_complete_tooltip_and_copied_snapshot(
    qt_application, monkeypatch,
):
    """长数值只省略显示文本，完整值随缓存更新并用于无障碍与复制详情。"""

    copied = _capture_copied_details(monkeypatch)
    _window, page = _show_page(qt_application, 380)
    records = _rich_metadata()
    full_value = "arm64-hardware-platform-" * 14 + "complete-end"
    records[0]["Hardware"] = full_value
    page.set_device_metadata(records)
    card = page.device_cards[0]
    card.details_button.click()
    _settle_cards(qt_application, page)
    field = card.detail_fields["Hardware"]
    assert field.value.toolTip() == full_value
    assert field.value.accessibleDescription() == full_value
    assert field.value.text() != full_value and "…" in field.value.text()
    assert field.height() <= max(field.caption.height(), field.value.height()) + 2
    card.copy_details_button.click()
    assert f"硬件平台：{full_value}" in copied[-1]

    records[0]["Hardware"] = "new-platform"
    page.set_device_metadata(records)
    card.copy_details_button.click()
    assert "硬件平台：new-platform" in copied[-1]
    assert full_value not in copied[-1]
    assert field.value.toolTip() == "new-platform"


def test_mirror_row_start_retry_stop_follow_the_owned_device(qt_application):
    window, page = _show_page(qt_application)
    first, second = page.device_cards
    operations = QSignalSpy(page.mirror_operation_requested)
    try:
        first.remote_button.click()
        second.remote_button.click()
        assert operations.count() == 1 and operations.at(0) == [first.device_id, "start"]
        page.set_mirror_operations({
            first.device_id: DeviceRowOperation("失败", "retry", "重试", True, detail="无法连接")
        })
        assert first.remote_button.toolTip() == "无法连接"
        first.remote_button.click()
        assert operations.at(1) == [first.device_id, "retry"]
        page.set_mirror_operations({
            first.device_id: DeviceRowOperation("镜像中", "stop", "停止", True, retain=True)
        }, selection_locked=True)
        assert not second.selection.isEnabled()
        page.set_device_context([], [], "empty")
        assert page.device_cards == (first,) and first.name_label.text() == "测试手机 A"
        assert page.cards_container.isVisible() and page.empty_card.isHidden()
        assert not first.selection.isEnabled() and not first.files_button.isEnabled()
        assert page.locate_device(first.device_id)
        first.remote_button.click()
        assert operations.at(2) == [first.device_id, "stop"]
        page.set_mirror_operations({})
        assert not page.device_cards and not page.locate_device(first.device_id)
        assert page.empty_card.isVisible() and page.selection_focus_target() is page.connect_button
    finally:
        window.close()


def test_ios_mirror_can_focus_and_stop_after_unchecking(qt_application):
    page = DeviceHubPage()
    key = "ios:sample"
    page.set_ios_devices({key: {"platform": "ios", "trust": "trusted", "name": "iPad"}}, "ready")
    card, = page.device_cards
    operations = QSignalSpy(page.mirror_operation_requested)
    try:
        page.set_ios_selection((key,), False)
        card.remote_button.click()
        assert operations.at(0) == [key, "start"]
        page.set_ios_selection((), False)
        page.set_mirror_operations({
            key: DeviceRowOperation("镜像中", "focus", "查看窗口", True, retain=True)
        })
        assert not card.stop_button.isHidden() and card.mirror_status.text() == "镜像中"
        page.set_ios_devices({}, "ready")
        card.remote_button.click()
        card.stop_button.click()
        assert operations.at(1) == [key, "focus"] and operations.at(2) == [key, "stop"]
        assert not card.selection.isEnabled()
        page.set_mirror_operations({})
        card.stop_button.click()
        assert operations.count() == 3
    finally:
        page.close()


@pytest.mark.parametrize("width", [380, 860])
def test_mirror_settings_and_connection_share_toolbar_above_only_list(qt_application, width):
    from qfluentwidgets import TransparentPushButton

    window, page = _show_page(qt_application, width)
    settings = QWidget()
    settings.setFixedHeight(96)
    toggle = TransparentPushButton("Android 投屏设置")
    toggle.setCheckable(True)
    toggle.toggled.connect(settings.setVisible)
    settings.hide()
    link_panel = QWidget()
    link_panel.setFixedHeight(72)
    link_panel.hide()
    try:
        page.set_mirror_controls(settings, toggle)
        page.set_connection_panel(link_panel)
        wait_for_stable_geometry(qt_application, (page.toolbar, page.cards_container, toggle))
        assert page.title_label.text() == "设备列表" and page.title_label.font().bold()
        assert page.toolbar.mapTo(page, QPoint()).y() == 0
        assert toggle.parentWidget() is page.connect_button.parentWidget()
        assert page.connect_button.nextInFocusChain() is toggle
        assert toggle.y() == page.connect_button.y()
        assert toggle.x() >= page.connect_button.geometry().right()
        assert page._page_layout.indexOf(link_panel) < page._page_layout.indexOf(settings)
        assert page._page_layout.indexOf(settings) < page._page_layout.indexOf(page.cards_container)
        if width == 860:
            title_rect = QRect(page.title_label.mapTo(page, QPoint()), page.title_label.size())
            toggle_rect = QRect(toggle.mapTo(page, QPoint()), toggle.size())
            assert abs(title_rect.center().y() - toggle_rect.center().y()) <= 2
        closed_cards_top = page.cards_container.y()
        link_panel.show()
        toggle.click()
        wait_for_stable_geometry(qt_application, (page.toolbar, page.cards_container, toggle))
        assert settings.isVisibleTo(page)
        assert link_panel.geometry().bottom() < settings.y()
        assert settings.geometry().bottom() < page.cards_container.y()
        assert (page.cards_container.y() - closed_cards_top
                == link_panel.height() + settings.height())
        toggle.click()
        wait_for_stable_geometry(qt_application, (page.toolbar, page.cards_container, toggle))
        assert settings.isHidden() and link_panel.isVisibleTo(page)
        assert page.cards_container.y() - closed_cards_top == link_panel.height()
        link_panel.hide()
        wait_for_stable_geometry(qt_application, (page.toolbar, page.cards_container, toggle))
        assert page.cards_container.y() == closed_cards_top
        toggle.hide()
        wait_for_stable_geometry(qt_application, (page.toolbar, page.cards_container, toggle))
        assert page.connect_button.isVisible() and not toggle.isVisible()
        assert page.refresh_button.geometry().right() < page._toolbar_actions.width()
    finally:
        window.close()
