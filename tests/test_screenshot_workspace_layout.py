"""验证截图画布与右侧命令列的可用空间及鼠标、键盘焦点。"""

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QFont, QPixmap
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QWidget

from gui.styles import BaseStyles
from gui.styles.fluent import refresh_fluent_widget_style
from gui.widgets.content_section import ContentSection
from tests.screenshot_helpers import close_screenshot_page, make_screenshot_page
from tests.ui_geometry_helpers import wait_for_stable_geometry, wait_until

pytestmark = pytest.mark.ui


def _images(tmp_path, count):
    paths = []
    for index in range(count):
        image = QPixmap(180, 320)
        image.fill(Qt.GlobalColor.red)
        path = tmp_path / f"portrait-{index}.png"
        assert image.save(str(path))
        paths.append(str(path))
    return paths


@pytest.mark.parametrize("with_image", [False, True], ids=["empty", "loaded"])
@pytest.mark.parametrize("width,font_size", [(380, 12), (1000, 22)])
def test_screenshot_commands_stay_right_of_expanding_canvas_with_balanced_insets(
    qt_application, tmp_path, monkeypatch, with_image, width, font_size,
):
    """窄屏、大字体下设备和图片操作保持单列，增加高度全部交还画布。"""
    monkeypatch.setattr(BaseStyles, "font_for_role", classmethod(
        lambda cls, role, size=None: QFont("Microsoft YaHei", size or font_size)
    ))
    parking = QWidget()
    tools = QWidget(parking)
    tools.setFixedHeight(60)
    page = make_screenshot_page(_images(tmp_path, 1) if with_image else [])
    page.prepare_for_workspace()
    page.set_device_tools(tools, parking)
    page.resize(width, 680)
    page.show()
    try:
        canvas, bar = page._canvas_frame, page._command_bar
        wait_for_stable_geometry(qt_application, (page, tools, canvas, bar))
        assert tools.mapTo(page, QPoint()).y() == canvas.y() == bar.y() == 8
        assert bar.geometry().bottom() == canvas.geometry().bottom()
        assert bar.geometry().left() == canvas.geometry().right() + 11
        assert page.rect().bottom() - bar.geometry().bottom() == 8
        assert canvas.geometry().left() == 20
        assert page.rect().right() - bar.geometry().right() == 20
        assert page.rect().contains(bar.geometry())
        previous_height = canvas.height()

        page.resize(width, 800)
        page._apply_theme()
        wait_for_stable_geometry(qt_application, (page, tools, canvas, bar))
        assert canvas.height() == previous_height + 120
        assert bar.y() == canvas.y() and bar.height() == canvas.height()
        assert page.rect().bottom() - bar.geometry().bottom() == 8
        assert page._add_action.isEnabled()
        for height in (520, 335, 720):
            page.resize(width, height)
            wait_for_stable_geometry(qt_application, (page, bar))
            visible = [w for w in (*bar.commandButtons, bar.moreButton) if w.isVisibleTo(bar)]
            assert page.height() == height and bar.moreButton in visible
            assert all(bar.rect().contains(w.geometry()) for w in visible)
            assert all(abs(w.geometry().center().x() - bar.rect().center().x()) <= 1
                       for w in visible)
            assert all(a.geometry().bottom() < b.y() for a, b in zip([tools, *visible], visible))
    finally:
        close_screenshot_page(page)
        parking.close()


@pytest.mark.parametrize("header_hidden", [False, True])
def test_screenshot_borrowed_card_aligns_first_control_and_restores_its_spacing(
    qt_application, header_hidden,
):
    """嵌入时只保留页外留白；原卡片回到暂存宿主后恢复标题、分隔及内边距。"""
    parking = QWidget()
    tools = ContentSection("screen", parking)
    tools.headerView.setVisible(not header_hidden)
    tools.separator.show()
    original_margins = tools.viewLayout.contentsMargins()
    control = QWidget()
    control.setFixedHeight(36)
    tools.viewLayout.addWidget(control)
    page = make_screenshot_page([])
    page.prepare_for_workspace()
    page.set_device_tools(tools, parking)
    page.set_device_tools(tools, parking)
    page.resize(800, 680)
    page.show()
    try:
        wait_for_stable_geometry(qt_application, (page, tools, control, page._canvas_frame))
        top = control.mapTo(page, QPoint())
        assert top == QPoint(page._command_bar.x(), 8)
        assert page._canvas_frame.geometry().right() + 11 == top.x()
        close_screenshot_page(page)
        assert tools.parentWidget() is parking
        assert tools.viewLayout.contentsMargins() == original_margins
        assert tools.headerView.isHidden() is header_hidden
        assert not tools.separator.isHidden()
    finally:
        close_screenshot_page(page)
        parking.close()


@pytest.mark.parametrize("theme", ["Light", "Dark"])
@pytest.mark.parametrize("control", ["view", "pager"])
def test_screenshot_mouse_focus_has_no_outline_and_keyboard_navigation_keeps_it(
    qt_application, tmp_path, theme, control,
):
    """真实鼠标点击去掉外围强调框，键盘切图仍有焦点提示且不改变画布尺寸。"""
    original_accent = BaseStyles.accent_color()
    BaseStyles.switch_theme(theme)
    BaseStyles.set_accent_color("#C239B3")
    page = make_screenshot_page(_images(tmp_path, 2))
    page.prepare_for_workspace()
    page.resize(800, 680)
    page.show()
    page.activateWindow()
    widget = page._view if control == "view" else page._pager

    def border_color():
        image = widget.grab().toImage()
        return image.pixelColor(image.width() // 2, 0).name().lower()

    try:
        wait_for_stable_geometry(qt_application, (page, page._view, page._pager))
        widget.clearFocus()
        widget.setFocus(Qt.FocusReason.TabFocusReason)
        qt_application.processEvents()
        assert widget.hasFocus()
        assert border_color() == "#c239b3"
        geometry = widget.viewport().geometry()
        QTest.mouseClick(widget.viewport(), Qt.MouseButton.LeftButton)
        qt_application.processEvents()
        assert widget.hasFocus()
        assert border_color() != "#c239b3"
        assert widget.viewport().geometry() == geometry

        BaseStyles.switch_theme("Dark" if theme == "Light" else "Light")
        for child in page.findChildren(QWidget):
            refresh_fluent_widget_style(child)
        assert border_color() != "#c239b3"
        QTest.keyClick(widget, Qt.Key.Key_End)
        wait_until(qt_application, lambda: page._current_idx == 1)
        assert border_color() == "#c239b3"
        assert widget.viewport().geometry() == geometry
    finally:
        BaseStyles.set_accent_color(original_accent)
        close_screenshot_page(page)


def test_duration_menu_uses_original_device_controls_and_is_keyboard_accessible(
    qt_application, isolated_app_settings,
):
    """从停放区借入真实时长控件。回车选择仅更新原控件，关闭时焦点可回收。"""
    from PySide6.QtTest import QSignalSpy

    from gui.panels.side_panel import SidePanel

    owner = SidePanel()
    apps = owner._ensure_tab_loaded(0)
    page = make_screenshot_page([])
    page.prepare_for_workspace()
    page.set_device_tools(apps.text_screen_tools, apps.text_screen_tools_parking)
    page.resize(480, 540)
    page.show()
    page.activateWindow()
    combo = apps.record_duration
    changed = QSignalSpy(combo.currentIndexChanged)

    def check_duration_text():
        # 仅检查 currentData 和控件宽度无法发现主题刷新后箭头内距挤掉文字。
        window = page.windowHandle()
        combo.clearFocus()
        QTest.mouseMove(window, QPoint(12, 12))
        wait_until(qt_application, lambda: not combo.underMouse())
        image = combo.grab().toImage()
        scale = image.devicePixelRatio()
        inset = round(3 * scale)
        assert image.pixelColor(inset, image.height() // 2).alpha() == 0
        ink = [x for x in range(image.width())
               if any(image.pixelColor(x, y).alpha() > 128 for y in range(image.height()))]
        width = combo.fontMetrics().horizontalAdvance(combo.currentText()) * scale
        assert ink and ink[-1] - ink[0] >= width * 0.75
        target = combo.mapTo(page, combo.rect().center())
        assert page.childAt(target) is combo
        QTest.mouseMove(window, target)
        wait_until(qt_application, combo.underMouse)
        hovered = combo.grab().toImage()
        assert hovered.pixelColor(inset, hovered.height() // 2).alpha() > 0
        QTest.mouseMove(window, QPoint(12, 12))
        wait_until(qt_application, lambda: not combo.underMouse())

    try:
        wait_for_stable_geometry(qt_application, (page, combo))
        assert combo.currentData() == "30s"
        refresh_fluent_widget_style(combo)
        check_duration_text()
        apps.btn_screenshot.setEnabled(True)
        camera = apps.btn_screenshot.grab().toImage()
        inset = round(5 * camera.devicePixelRatio())
        assert camera.pixelColor(inset, inset).alpha() == 0
        assert any(camera.pixelColor(x, camera.height() // 2).alpha() > 128
                   for x in range(inset, camera.width() - inset))
        record = apps.btn_screen_record
        record.setEnabled(True)
        record.setFocus(Qt.FocusReason.MouseFocusReason)
        QTest.keyClick(record, Qt.Key.Key_Tab)
        assert combo.hasFocus() and combo.property("adblabKeyboardFocus")
        QTest.keyClick(combo, Qt.Key.Key_Backtab, Qt.KeyboardModifier.ShiftModifier)
        assert record.hasFocus()
        QTest.keyClick(record, Qt.Key.Key_Tab)
        assert combo.hasFocus()
        QTest.keyClick(combo, Qt.Key.Key_Space)
        wait_until(qt_application, lambda: combo.dropMenu and combo.dropMenu.isVisible())
        menu = combo.dropMenu
        assert menu.view.count() == 7
        assert menu.x() < combo.mapToGlobal(QPoint()).x()
        menu.view.setCurrentRow(combo.findData("300s"))
        QTest.keyClick(menu.view, Qt.Key.Key_Return)
        wait_until(qt_application, lambda: not combo.dropMenu)
        assert page.focusWidget() is combo
        assert combo.currentData() == "300s" and changed.count() == 1
        assert combo.width() > combo.fontMetrics().horizontalAdvance(combo.currentText())
        check_duration_text()
        assert apps.btn_screen_record.parentWidget() is combo.parentWidget()
    finally:
        close_screenshot_page(page)
        owner.close()
