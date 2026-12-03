"""验证远控设备行的目标归属、缓存信息和布局。"""

import pytest
from PySide6.QtCore import QAbstractAnimation, QPoint, QRect, Qt
from PySide6.QtGui import QImage, QPainter, QRegion
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QLabel, QWidget
from qfluentwidgets import CheckBox, HorizontalSeparator, IconWidget, PushButton

from gui.styles import BaseStyles
from gui.widgets.collapsible_tools import ContentReveal
from gui.widgets.device_context_bar import DeviceRowOperation
from gui.widgets.remote_devices import RemoteDevicesWidget
from tests.ui_geometry_helpers import wait_for_stable_geometry, wait_until

pytestmark = pytest.mark.ui


@pytest.mark.parametrize("scale", [1, 1.5, 2])
def test_device_info_icons_remain_legible_in_both_themes_and_row_widths(qt_application, scale):
    widget = RemoteDevicesWidget()
    metadata = {
        "fixture:5555": {"Aversion": "14", "Resolution": "1080 × 2400", "Hardware": "fixture",
                         "Battery Level": "12%"},
        "ios:fixture": {"platform": "ios", "system": "iOS 18", "Storage Total": "64 GiB",
                        "CPU Architecture": "arm64"},
    }
    widget.set_context(list(metadata), [], metadata, {}, {}, locked=False)
    widget.show()
    android, ios = widget.rows.values()
    for row in (android, ios):
        row.details_button.click()
        wait_until(qt_application, lambda: row.details_reveal.animation.state()
                   == QAbstractAnimation.State.Stopped)
    wireless = next(icon for icon in android.findChildren(
        IconWidget, options=Qt.FindChildOption.FindDirectChildrenOnly,
    ) if icon is not android.mobile)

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
        for icon in (android.summary.cells[1][1], ios.summary.cells[1][1]):
            image = raster(icon)
            assert sum(image.pixelColor(x, y).alpha() > 204 for x in range(image.width())
                       for y in range(image.height())) >= 8
        # 采样原图 256 单位画布上的眼睛、低电量警示、盘灯及无线信号圆点。
        for icon, x, y in ((android.summary.cells[0][1], 164, 148),
                           (android.summary.cells[3][1], 116, 156),
                           (ios.summary.cells[1][1], 188, 128), (wireless, 128, 204)):
            image = raster(icon)
            dot = image.pixelColor(int(x * image.width() / 256), int(y * image.height() / 256))
            assert dot.alpha() > 50 and dot.lightness() == (255 if theme == "Dark" else 0)
    widget.close()


def test_same_model_rows_keep_identity_and_local_details(qt_application):
    widget = RemoteDevicesWidget()
    widget.resize(720, 400)
    widget.show()
    metadata = {
        device: {
            "Brand": "Google",
            "Model": "Pixel 8",
            "SDK Version": "34",
            "Aversion": "14",
            "Resolution": "1080 × 2400",
            "Total Memory": "7.4 GiB",
            "Hardware": "zuma",
            "Battery Level": "82%",
            "Battery Status": "充电中",
        }
        for device in ("demo-serial-a", "demo-serial-b")
    }
    labels = {"demo-serial-a": "设备 1 · Pixel 8", "demo-serial-b": "设备 2 · Pixel 8"}
    widget.set_context(list(metadata), ["demo-serial-b"], metadata, labels, {}, locked=False)
    first, second = widget.rows.values()
    assert first.number_label.text() == "设备 1" and second.number_label.text() == "设备 2"
    assert not first.operation_button.isEnabled() and second.operation_button.isEnabled()
    assert not first.check_box.isChecked() and second.check_box.isChecked()
    assert widget.count_label.text() == "2 台设备 · 已选 1 台"
    first.details_button.click()
    assert first.details.isVisible() and second.details is None
    texts = [label.text() for label in first.findChildren(QLabel) if label.isVisible()]
    assert any("82%" in text and "充电中" in text for text in texts)
    assert any("zuma" in text for text in texts)
    assert all("demo-serial-" not in text for text in texts)
    widget.set_context(list(reversed(metadata)), [], metadata, labels, {}, locked=False)
    assert widget.rows["demo-serial-a"] is first and first.details.isVisible()
    assert first.number_label.text() == "设备 1"
    assert widget.locate_device("demo-serial-a")
    assert not widget.locate_device("unknown")
    widget.close()


def test_details_are_built_on_demand_from_the_latest_snapshot(qt_application):
    widget = RemoteDevicesWidget()
    widget.show()
    ids = ["first", "second"]

    def refresh(chip):
        metadata = {key: {"Resolution": "1080 × 2400", "Hardware": chip} for key in ids}
        widget.set_context(ids, [], metadata, {}, {}, locked=False)

    refresh("early")
    refresh("latest")
    first, second = widget.rows.values()
    assert first.details_button.isEnabled() and second.details_button.isEnabled()
    assert not widget.findChildren(ContentReveal)
    first.details_button.click()
    detail = first.details
    assert detail.isVisible() and any(label.text() == "latest" for _, _, label, _ in detail.cells)
    assert len(widget.findChildren(ContentReveal)) == 1 and second.details is None
    for width in (320, 840):
        widget.resize(width, 570)
        wait_for_stable_geometry(qt_application, (first.summary, detail, second))
        assert detail.mapTo(first, QPoint()).x() == first.summary.x()
        assert detail.width() == first.summary.width()
    refresh("updated")
    assert first.details is detail
    assert any(label.text() == "updated" for _, _, label, _ in detail.cells)
    refresh("")
    wait_until(qt_application, detail.isHidden)
    assert not first.details_button.isEnabled() and not first.details_button.isChecked()
    refresh("restored")
    first.details_button.click()
    assert first.details is detail
    assert any(label.text() == "restored" for _, _, label, _ in detail.cells)
    widget.close()


def test_metadata_columns_align_between_devices_and_reflow(qt_application):
    widget = RemoteDevicesWidget()
    widget.resize(840, 650)
    widget.show()
    metadata = {
        "a": {"Model": "Pixel", "Aversion": "14", "SDK Version": "34", "Resolution": "1080 × 2400",
              "Total Memory": "7.4 GiB", "Battery Level": "82%"},
        "b": {"Model": "OPPO", "Aversion": "9", "Total Memory": "12 GiB", "Battery Level": "5%"},
        "c": {"Model": "Pixel", "Total Memory": "7.9 GiB"},
    }
    labels = {"a": "设备 1 · Pixel", "b": "设备 2 · OPPO", "c": "设备 3 · Pixel"}
    offline = DeviceRowOperation("正在停止…", "stop", "停止", True, True)
    widget.set_context(["a", "b"], [], metadata, labels, {"c": offline}, locked=False)
    first, second, third = widget.rows.values()

    def origin(control):
        return control.mapTo(widget, QPoint())

    for width in (840, 630, 320, 840):
        widget.resize(width, 650)
        for _ in range(3):
            qt_application.processEvents()
        for index in (0, 2, 3):
            assert origin(first.summary.cells[index][2]).x() == (
                origin(second.summary.cells[index][2]).x()
            )
        assert origin(first.summary.cells[2][2]).x() == origin(third.summary.cells[2][2]).x()
        values = [label for _, _, label, _ in first.summary.cells]
        if width == 840:
            assert len({origin(label).y() for label in values}) == 1
        elif width == 320:
            assert origin(values[0]).y() < origin(values[2]).y()
        for cell, _, label, title in first.summary.cells:
            caption = next(item for item in cell.findChildren(QLabel) if item.text() == title)
            assert origin(caption).y() + caption.height() <= origin(label).y()
            assert label.display_text() == label.text()
    assert first.summary.cells[0][2].text() == "Android 14"
    assert first.summary.cells[2][2].text() == "7.4 GiB"
    first.details_button.click()
    assert any(label.isVisible() and label.text() == "34" for _, _, label, _ in first.details.cells)
    widget.close()


def test_commands_and_selection_respect_online_state_and_locks(qt_application):
    widget = RemoteDevicesWidget()
    widget.show()
    selection = QSignalSpy(widget.selection_requested)
    operations = QSignalSpy(widget.operation_requested)
    active = DeviceRowOperation("镜像中", "stop", "停止", True, True)
    retry = DeviceRowOperation("失败", "retry", "重试", True, False, "准备或连接超时")
    labels = {"a": "设备 1", "b": "设备 2", "c": "设备 3"}
    widget.set_context(["b", "c"], ["b"], {}, labels, {"a": active, "b": retry}, locked=False)
    a, b, c = [widget.rows[device] for device in "abc"]
    assert not a.check_box.isEnabled() and "离线" in a.status_label.text()
    a.operation_button.click()
    b.operation_button.click()
    c.operation_button.click()
    assert [operations.at(i) for i in range(operations.count())] == [["a", "stop"], ["b", "retry"]]
    assert "准备或连接超时" in b.operation_button.toolTip()
    c.check_box.click()
    assert selection.at(0) == [["b", "c"]]
    assert not c.operation_button.isEnabled()
    widget.set_context(["b", "c"], ["b", "c"], {}, labels, {"a": active}, locked=True)
    assert not c.check_box.isEnabled() and not c.operation_button.isEnabled()
    assert a.operation_button.isEnabled()
    widget.set_context(["b", "c"], ["b", "c"], {}, labels, {}, locked=False)
    assert "a" not in widget.rows
    c.operation_button.click()
    assert operations.at(2) == ["c", "start"]
    b.check_box.click()
    assert selection.at(1) == [["c"]]
    widget.set_context(["b", "c"], ["c"], {}, labels, {}, locked=False)
    c.check_box.click()
    assert selection.at(2) == [[]]
    widget.close()


def test_clicking_row_content_changes_only_its_target_once(qt_application):
    widget = RemoteDevicesWidget()
    widget.resize(860, 460)
    devices = ["fixture-a", "fixture-b"]
    metadata = {key: {"Model": "Phone", "Resolution": "1080 × 2400", "Hardware": "fixture"}
                for key in devices}
    labels = dict(zip(devices, ("设备 1", "设备 2")))

    def show_selection(selected):
        widget.set_context(devices, selected, metadata, labels, {}, locked=False)

    show_selection([devices[1]])
    widget.selection_requested.connect(show_selection)
    requested = QSignalSpy(widget.selection_requested)
    operated = QSignalSpy(widget.operation_requested)
    widget.show()
    qt_application.processEvents()
    row = widget.rows[devices[0]]

    def click(target, pos=None):
        pos = target.rect().center() if pos is None else pos
        QTest.mouseClick(widget.windowHandle(), Qt.MouseButton.LeftButton,
                         pos=target.mapTo(widget, pos))
        qt_application.processEvents()

    click(row.operation_button)
    assert operated.count() == requested.count() == 0
    click(row.details_button)
    assert row.details.isVisible() and requested.count() == 0
    wait_until(qt_application, lambda: row.details_reveal.height() == row.details.height())
    value = next(label for _cell, _icon, label, _title in row.summary.cells if label.isVisible())
    note = next(label for _cell, _icon, label, _title in row.details.cells if label.isVisible())
    targets = (row.name_label, row.number_label, value, note, row.status_label,
               row.connection_label, row.check_box, row)
    for index, target in enumerate(targets):
        click(target, QPoint(1, 2) if target is row else None)
        expected = devices if index % 2 == 0 else devices[1:]
        assert requested.count() == index + 1
        assert requested.at(index) == [expected]
        assert row.check_box.isChecked() == (devices[0] in expected)
        assert widget.rows[devices[1]].check_box.isChecked()
        assert row.details_button.isChecked()
    click(row.name_label)
    click(row.operation_button)
    assert operated.count() == 1 and operated.at(0) == [devices[0], "start"]
    click(row.details_button)
    wait_until(qt_application, row.details.isHidden)
    assert row.check_box.isChecked()
    assert requested.count() == len(targets) + 1
    widget.close()


@pytest.mark.parametrize("width", (320, 840))
def test_details_reveal_moves_next_row_smoothly_and_reverses_from_its_current_height(
    qt_application, width,
):
    widget = RemoteDevicesWidget()
    widget.resize(width, 750)
    devices = ["fixture-a", "fixture-b"]
    metadata = {key: {"Model": "Phone", "Resolution": "1080 × 2400", "Density": "450",
                      "Hardware": "board", "CPU Architecture": "arm64"} for key in devices}
    widget.set_context(devices, [], metadata, {}, {}, locked=False)
    first, second = widget.rows.values()
    widget.show()
    wait_for_stable_geometry(qt_application, (first, first.summary, second))
    top = second.y()
    first.details_button.click()
    reveal = first.details_reveal
    animation = reveal.animation
    assert animation.state() == QAbstractAnimation.State.Running
    assert second.y() == top + reveal.height()
    animation.setCurrentTime(animation.duration() // 2)
    partially_open = reveal.height()
    assert 0 < partially_open < first.details.height()
    assert second.y() == top + partially_open
    first.details_button.click()
    assert not reveal.isEnabled()
    assert animation.startValue() == partially_open
    animation.setCurrentTime(animation.duration() // 2)
    closing = reveal.height()
    assert 0 < closing < partially_open and second.y() == top + closing
    first.details_button.click()
    assert reveal.isEnabled() and animation.startValue() == closing
    wait_until(qt_application, lambda: animation.state() == QAbstractAnimation.State.Stopped)
    assert reveal.height() == first.details.height() and second.y() == top + reveal.height()
    widget.set_context(devices, [devices[1]], metadata, {}, {}, locked=False)
    assert widget.rows[devices[0]] is first and first.details_button.isChecked()
    assert second.details_reveal is None
    first.details_button.click()
    wait_until(qt_application, reveal.isHidden)
    assert first.details.isHidden() and second.y() == top
    first.details_button.click()
    animation.setCurrentTime(animation.duration() // 2)
    widget.set_context(devices[1:], [], metadata, {}, {}, locked=False)
    assert animation.state() == QAbstractAnimation.State.Stopped
    widget.set_context(devices, [], metadata, {}, {}, locked=False)
    replacement = widget.rows[devices[0]]
    assert replacement is not first and replacement.details_reveal is None
    widget.close()


def test_row_click_requires_same_selectable_target_on_press_and_release(qt_application):
    widget = RemoteDevicesWidget()
    widget.resize(800, 415)
    active = {"old": DeviceRowOperation("镜像中", "stop", "停止", True, True)}
    widget.set_context(["a"], [], {}, {}, active, locked=False)
    widget.show()
    qt_application.processEvents()
    requested = QSignalSpy(widget.selection_requested)
    operations = QSignalSpy(widget.operation_requested)
    row, offline = widget.rows["a"], widget.rows["old"]
    window = widget.windowHandle()
    target = row.name_label.mapTo(widget, row.name_label.rect().center())
    other = offline.name_label.mapTo(widget, offline.name_label.rect().center())
    QTest.mouseClick(window, Qt.MouseButton.RightButton, pos=target)
    QTest.mousePress(window, Qt.MouseButton.LeftButton, pos=target)
    QTest.mouseRelease(window, Qt.MouseButton.LeftButton, pos=other)
    QTest.mouseClick(window, Qt.MouseButton.LeftButton, pos=other)
    assert requested.count() == operations.count() == 0
    QTest.mousePress(window, Qt.MouseButton.LeftButton, pos=target)
    widget.set_context(["a"], [], {}, {}, active, locked=True)
    QTest.mouseRelease(window, Qt.MouseButton.LeftButton, pos=target)
    QTest.mouseClick(window, Qt.MouseButton.LeftButton, pos=target)
    assert requested.count() == 0 and not row.check_box.isChecked()
    stop = offline.operation_button
    QTest.mouseClick(window, Qt.MouseButton.LeftButton,
                     pos=stop.mapTo(widget, stop.rect().center()))
    assert operations.count() == 1 and operations.at(0) == ["old", "stop"]
    assert requested.count() == 0
    widget.close()


def test_missing_metadata_and_narrow_window(qt_application):
    widget = RemoteDevicesWidget()
    widget.resize(320, 520)
    widget.show()
    widget.set_context(
        ["fixture-id"],
        ["fixture-id"],
        {"fixture-id": {"Model": "unknown"}},
        {"fixture-id": "设备 1"},
        {},
        locked=False,
    )
    row = widget.rows["fixture-id"]
    qt_application.processEvents()
    assert widget.width() == 320
    assert row.summary.isHidden()
    assert not row.details_button.isEnabled()
    for button in (row.check_box, row.details_button, row.operation_button):
        x = button.mapTo(widget, QPoint(0, 0)).x()
        assert 0 <= x < x + button.width() <= widget.width()
    widget.set_context([], [], {}, {}, {}, locked=False, discovery_state="scanning")
    assert widget.empty_label.isVisible() and "扫描" in widget.empty_label.text()
    assert widget.selection_focus_target() is widget
    assert not widget.findChildren(CheckBox, options=Qt.FindChildOption.FindDirectChildrenOnly)
    widget.close()


@pytest.mark.parametrize("width", (220, 292))
def test_bulk_actions_and_counts_reflow_on_font_or_visibility_change(qt_application, width):
    widget = RemoteDevicesWidget()
    widget.resize(width, 760)
    buttons = [PushButton("启动所选 2 台"), PushButton("停止全部 2 台")]
    for button in buttons:
        widget.add_batch_action(button)
    widget.set_context(["a", "b"], ["a", "b"], {}, {}, {}, locked=False)
    widget.show()
    controls = [widget.count_label, *buttons]
    for control in controls:
        font = control.font()
        font.setPointSize(22)
        control.setFont(font)
    for _ in range(3):
        qt_application.processEvents()
    assert widget.width() == width
    rects = [QRect(ctrl.mapTo(widget, QPoint()), ctrl.size()) for ctrl in controls]
    for i, (rect, control) in enumerate(zip(rects, controls)):
        assert rect.left() >= 0 and rect.right() < widget.width()
        if control is widget.count_label and control.sizeHint().width() > width:
            assert control.wordWrap()
            required = control.heightForWidth(control.width())
            assert control.height() >= required > control.fontMetrics().height()
        else:
            assert rect.width() >= control.sizeHint().width()
        assert not any(rect.intersects(other) for other in rects[:i])
    buttons[0].hide()
    widget.resize(840, 700)
    for _ in range(3):
        qt_application.processEvents()
    assert abs(buttons[1].geometry().center().y() - widget.count_label.geometry().center().y()) <= 2
    widget.close()


def test_generated_name_with_device_identifier_is_never_displayed(qt_application):
    widget = RemoteDevicesWidget()
    device = "synthetic-identifier"
    metadata = {device: {"Model": device, "Brand": "Vendor"}}
    widget.set_context(
        [device], [device], metadata, {device: f"设备 1 · Vendor {device}"}, {}, locked=False
    )
    row = widget.rows[device]
    assert device not in row.name_label.text()
    assert device not in row.name_label.toolTip()
    assert device not in row.check_box.accessibleName()
    widget.close()


def test_batch_actions_align_right_without_losing_row_focus_during_reflow(qt_application):
    widget = RemoteDevicesWidget()
    controls = [PushButton("启动所选 2 台"), PushButton("停止全部 2 台")]
    for button in controls:
        widget.add_batch_action(button)
    widget.set_context(["a", "b"], ["a"], {}, {}, {}, locked=False)
    widget.show()
    qt_application.setActiveWindow(widget)
    focus = widget.selection_focus_target()
    assert focus is widget.rows["a"].check_box
    focus.setFocus(Qt.FocusReason.TabFocusReason)
    for width in (840, 292, 840):
        widget.resize(width, 520)
        for _ in range(3):
            qt_application.processEvents()
        count = widget.count_label.geometry()
        assert focus.hasFocus() and count.left() <= 2
        assert width - controls[-1].geometry().right() <= 4
        if width == 840:
            assert count.center().y() == pytest.approx(controls[0].geometry().center().y(), abs=2)
            assert count.right() < controls[0].x() < controls[1].x()
        else:
            assert all(button.y() > count.bottom() for button in controls)
    widget.close()


def test_only_visible_neighbors_have_a_separator_as_sessions_change(qt_application):
    widget = RemoteDevicesWidget()
    widget.show()
    active = DeviceRowOperation("镜像中", "stop", "停止", True, True)
    for devices, operations, order in (
        (["a"], {}, ["a"]),
        (["a", "b", "c"], {}, ["a", "b", "c"]),
        (["c", "a", "b"], {}, ["c", "a", "b"]),
        (["b", "c"], {"a": active}, ["b", "c", "a"]),
        (["c", "b"], {}, ["c", "b"]),
        ([], {}, []),
    ):
        widget.set_context(devices, [], {}, {}, operations, locked=False)
        qt_application.processEvents()
        rows = sorted(widget.rows.values(), key=lambda row: row.y())
        assert [row.device for row in rows] == order
        for i, row in enumerate(rows):
            line = row.findChild(HorizontalSeparator)
            assert line is not None and line.isVisible() == (i + 1 < len(order))
    widget.close()


def test_selection_focus_target_tracks_only_online_selectable_rows(qt_application):
    widget = RemoteDevicesWidget()
    active = {"offline": DeviceRowOperation("镜像中", "stop", "停止", True, True)}
    assert widget.selection_focus_target() is widget
    widget.set_context([], [], {}, {}, active, locked=False)
    assert widget.rows["offline"].operation_button.isEnabled()
    assert widget.selection_focus_target() is widget
    widget.show()
    qt_application.setActiveWindow(widget)
    assert widget.locate_device("offline")
    assert widget.rows["offline"].hasFocus()
    for locked, state in ((True, "ready"), (False, "scanning"), (False, "unavailable")):
        widget.set_context(["a", "b"], [], {}, {}, active, locked=locked, discovery_state=state)
        assert widget.selection_focus_target() is widget
    widget.set_context(["b", "a"], ["a"], {}, {}, active, locked=False)
    assert widget.selection_focus_target() is widget.rows["b"].check_box
    assert set(widget.findChildren(CheckBox)) == {row.check_box for row in widget.rows.values()}
    widget.close()


def test_keyboard_visits_visible_batch_and_row_controls_in_display_order(qt_application):
    widget = RemoteDevicesWidget()
    button = PushButton("启动所选 2 台")
    widget.add_batch_action(button)
    widget.set_context(["a", "b"], ["a", "b"], {}, {}, {}, locked=False)
    widget.set_context(
        ["b", "a"], ["a", "b"], {"b": {"Hardware": "fixture-chip"}}, {}, {}, locked=False
    )
    row = widget.rows["b"]
    widget.show()
    qt_application.setActiveWindow(widget)
    hints = qt_application.styleHints()
    previous = hints.tabFocusBehavior()
    try:
        hints.setTabFocusBehavior(Qt.TabFocusBehavior.TabFocusAllControls)
        controls = (
            button,
            row.check_box,
            row.details_button,
            row.operation_button,
            widget.rows["a"].check_box,
            widget.rows["a"].operation_button,
            button,
        )
        button.setFocus(Qt.FocusReason.TabFocusReason)
        for before, after in zip(controls, controls[1:]):
            assert before.hasFocus()
            QTest.keyClick(before, Qt.Key.Key_Tab)
            assert after.hasFocus()
    finally:
        hints.setTabFocusBehavior(previous)
    widget.close()
