"""时间线卡片保留可访问的任务操作，使用文本搜索。"""

from dataclasses import replace
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QPoint, Qt
from PySide6.QtGui import QAccessible, QColor, QFontMetrics, QKeyEvent, QPalette
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QAbstractItemView, QApplication, QPushButton
from shiboken6 import isValid

from core.settings_manager import DEFAULTS, AppSettings
from gui.pages.home import ActionCard
from gui.pages.tasks_page import TaskCenterPage
from gui.styles import BaseStyles, FontRole
from gui.widgets.task_table import TaskRowData, TaskTable
from services.tasks.action_results import ActionResult, ActionSpec
from tests.ui_geometry_helpers import (
    activate_test_window,
    assert_contained,
    wait_for_stable_geometry,
    wait_until,
)

pytestmark = pytest.mark.ui


@pytest.fixture
def long_archive(qt_application):
    record = TaskRowData(
        "run:0", "安装", "应用", "测试手机", "成功", "success", "10:10", "已归档",
        static_result=True,
    )
    table = TaskTable()
    table.resize(740, 390)
    table.set_rows(tuple(
        replace(record, key=f"run:{i}", title=f"任务 {i}", day=f"分组 {i // 7}")
        for i in range(200)
    ))
    table.show()
    activate_test_window(table)
    qt_application.processEvents()
    yield table
    table.close()
    table.deleteLater()


def test_archive_paging_moves_focus_without_losing_tab_order(qt_application, long_archive):
    """翻页后移动一行不会跳回旧页，换过显示内容的卡片仍按当前顺序切换焦点。"""
    table = long_archive
    viewport = table.view.viewport()
    bar = table.view.verticalScrollBar()
    for fraction in (0.5, 0.9, 0.2, 1, 0.3):
        bar.setValue(round(bar.maximum() * fraction))
    table.select_row("run:60", focus=True)
    qt_application.processEvents()
    current = 60
    for key, delta in (
        (Qt.Key.Key_PageDown, 1), (Qt.Key.Key_PageDown, 1), (Qt.Key.Key_Down, 1),
        (Qt.Key.Key_PageUp, -1), (Qt.Key.Key_Up, -1),
    ):
        QTest.keyClick(QApplication.focusWidget(), key)
        qt_application.processEvents()
        index = table.record_keys.index(table.selected_key)
        if key in (Qt.Key.Key_PageDown, Qt.Key.Key_PageUp):
            assert (index - current) * delta > 1
        else:
            assert index == current + delta
        row = table.rows[table.selected_key]
        assert row.hasFocus()
        assert_contained(row.header, viewport)
        current = index
    for key, index in (
        (Qt.Key.Key_Tab, current), (Qt.Key.Key_Tab, current + 1),
        (Qt.Key.Key_Backtab, current), (Qt.Key.Key_Backtab, current - 1),
    ):
        QTest.keyClick(QApplication.focusWidget(), key)
        qt_application.processEvents()
        row = table.rows[f"run:{index}"]
        assert row.title.hasFocus()
        assert_contained(row.header, viewport)
    for edge, page, index in (
        (Qt.Key.Key_End, Qt.Key.Key_PageDown, 199), (Qt.Key.Key_Home, Qt.Key.Key_PageUp, 0),
    ):
        QTest.keyClick(QApplication.focusWidget(), edge)
        QTest.keyClick(QApplication.focusWidget(), page)
        qt_application.processEvents()
        assert table.selected_key == f"run:{index}"
        assert_contained(table.rows[table.selected_key].header, viewport)


@pytest.mark.parametrize("key", (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space))
def test_auto_repeating_activation_cannot_toggle_or_reopen_tasks(long_archive, key):
    table = long_archive
    row = table.rows["run:1"]
    table.select_row(row.data.key)
    activated = QSignalSpy(table.expanded_changed)
    for control in (row, row.title, table.view):
        control.setFocus()
        for kind in (QEvent.Type.KeyPress, QEvent.Type.KeyRelease):
            event = QKeyEvent(kind, key, Qt.KeyboardModifier.NoModifier, "", True, 1)
            QApplication.sendEvent(control, event)
    assert activated.count() == 0 and not table.expanded_key
    QTest.keyClick(row, key)
    assert activated.count() == 1 and table.expanded_key == row.data.key


def test_focused_archive_off_screen_pages_from_current_viewport(long_archive, qt_application):
    table = long_archive
    table.select_row("run:1", focus=True)
    bar = table.view.verticalScrollBar()
    bar.setValue(bar.maximum())
    QTest.keyClick(QApplication.focusWidget(), Qt.Key.Key_PageUp)
    qt_application.processEvents()
    assert 170 < table.record_keys.index(table.selected_key) < 199
    assert_contained(table.rows[table.selected_key].header, table.view.viewport())


def test_page_keys_move_a_screen_even_when_changing_direction(long_archive, qt_application):
    table = long_archive
    table.select_row("run:0", focus=True)
    viewport = table.view.viewport()
    bar = table.view.verticalScrollBar()
    for key, direction in (
        (Qt.Key.Key_PageDown, 1), (Qt.Key.Key_PageDown, 1), (Qt.Key.Key_PageUp, -1),
    ):
        before = bar.value()
        QTest.keyClick(QApplication.focusWidget(), key)
        qt_application.processEvents()
        assert (bar.value() - before) * direction > viewport.height() // 2
        assert_contained(table.rows[table.selected_key].header, viewport)


def test_reverse_tab_from_focused_reused_row_follows_visual_order(long_archive, qt_application):
    table = long_archive
    for key in ("run:1", "run:193", "run:98"):
        table.select_row(key, focus=True)
        qt_application.processEvents()
    QTest.keyClick(QApplication.focusWidget(), Qt.Key.Key_Backtab)
    qt_application.processEvents()
    assert table.rows["run:97"].title.hasFocus()
    assert_contained(table.rows["run:97"].header, table.view.viewport())


@pytest.mark.parametrize("key", (Qt.Key.Key_Tab, Qt.Key.Key_Up, Qt.Key.Key_Down))
def test_keyboard_reentry_from_offscreen_row_stays_in_current_page(
    long_archive, qt_application, key,
):
    table = long_archive
    table.select_row("run:1", focus=True)
    bar = table.view.verticalScrollBar()
    bar.setValue(bar.maximum())
    qt_application.processEvents()
    QTest.keyClick(QApplication.focusWidget(), key)
    qt_application.processEvents()
    assert table.record_keys.index(table.selected_key) > 180
    header = table.rows[table.selected_key].header
    assert_contained(header, table.view.viewport())


def test_tab_visits_expanded_content_before_the_following_card(long_archive, qt_application):
    table = long_archive
    detail = QPushButton("查看详情")
    detail.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
    table.select_row("run:98", focus=True)
    table.set_expanded("run:98", detail)
    title = table.rows["run:98"].title
    title.setFocus()
    qt_application.processEvents()
    QTest.keyClick(title, Qt.Key.Key_Tab)
    qt_application.processEvents()
    assert detail.hasFocus()
    QTest.keyClick(detail, Qt.Key.Key_Tab)
    qt_application.processEvents()
    assert table.rows["run:99"].title.hasFocus()


def test_records_expose_real_accessible_controls_without_item_view_interfaces(qt_application):
    table = TaskTable(external_details=True)
    record = TaskRowData(
        "one", "执行 Shell", "Shell", "测试手机", "运行中", "accent", "10:10", "本次",
        cancellable=True,
    )
    table.set_rows((record,))
    table.resize(900, 320)
    table.show()
    qt_application.processEvents()
    try:
        assert not table.findChildren(QAbstractItemView)
        row = table.rows[record.key]
        assert table.record_keys == (record.key,)
        for control in (row.title, row.cancel):
            interface = QAccessible.queryAccessibleInterface(control)
            assert interface is not None and interface.isValid()
            assert interface.role() == QAccessible.Role.Button
            assert interface.text(QAccessible.Text.Name) == control.accessibleName()
        for control in (row.title, row.target, row.status, row.time, row.scope, row.cancel):
            assert row.header.isAncestorOf(control)
            assert row.header.rect().contains(control.geometry())
        assert row.title.accessibleName() == record.title
        assert row.status.accessibleName() == record.status_text
        requested = QSignalSpy(table.detail_requested)
        row.setFocus()
        QTest.keyClick(row, Qt.Key.Key_Return)
        assert table.selected_key == record.key
        assert requested.count() == 1 and requested.at(0) == [record.key]
    finally:
        table.close()


def test_removed_row_releases_controls_but_returns_shared_reader(qt_application):
    from PySide6.QtWidgets import QWidget

    table = TaskTable()
    record = TaskRowData("one", "任务", "Shell", "本机", "成功", "success", "", "本次")
    table.set_rows((record, replace(record, key="other")))
    reader = QWidget()
    reader.setMinimumHeight(120)
    table.set_expanded(record.key, reader)
    row = table.rows[record.key]
    controls = (row, row.title, row.cancel)
    destroyed = [QSignalSpy(control.destroyed) for control in controls]
    reader_destroyed = QSignalSpy(reader.destroyed)
    try:
        table.set_rows((replace(record, key="other"),))
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        qt_application.processEvents()
        assert table.record_keys == ("other",)
        assert all(spy.count() == 1 for spy in destroyed)
        assert all(not isValid(control) for control in controls)
        assert reader_destroyed.count() == 0
        assert reader.parentWidget() is table
        assert isValid(reader) and reader.isHidden()
        assert table.expanded_key == ""
    finally:
        table.close()


def test_card_selection_and_hover_have_visible_row_feedback(qt_application):
    table = TaskTable(external_details=True)
    record = TaskRowData("one", "任务", "Shell", "本机", "成功", "success", "", "本次")
    table.set_rows((record, replace(record, key="other"), replace(record, key="third")))
    table.resize(1100, 380)
    reference = ActionCard("", "首页", "对照卡片", lambda: None, table)
    reference.setGeometry(400, 262, 330, 100)
    table.show()
    table.activateWindow()
    try:
        assert QTest.qWaitForWindowExposed(table)
        window = table.windowHandle()
        for theme in ("Light", "Dark"):
            BaseStyles.switch_theme(theme)
            assert BaseStyles.resolved_theme() == theme
            # 表格透出宿主底色；独立测试窗口显式提供主题材质的背景。
            palette = table.palette()
            for role in (QPalette.ColorRole.Window, QPalette.ColorRole.Base):
                palette.setColor(role, QColor(BaseStyles.color("WINDOW_BG")))
            for surface in (table, table.view, table.view.viewport(), table.content):
                surface.setPalette(palette)
            table.setAutoFillBackground(True)
            table.select_row("third")
            viewport = table.view.viewport()
            # 由窗口按坐标命中子控件；移动系统指针后，Cocoa 可能尚未投递进入事件。
            QTest.mouseMove(window, viewport.mapTo(table, QPoint(20, viewport.height() - 12)))
            outside = viewport.mapTo(table, QPoint(24, viewport.height() - 12))
            QTest.mouseMove(window, outside)
            wait_until(qt_application, lambda: not table.rows["other"].underMouse())
            first, second = table.rows["one"], table.rows["other"]
            assert not second.underMouse()

            def card_fill(row):
                # 对比直边与内侧底色，圆角之外的直边在所有交互态都不应出现描边。
                image = table.grab().toImage()
                scale = image.devicePixelRatio()
                point = row.header.mapTo(table, QPoint(row.header.width(), 20))
                right, y = round(point.x() * scale), round(point.y() * scale)
                fill = image.pixelColor(right - round(6 * scale), y)
                for offset in range(1, round(3 * scale) + 1):
                    assert image.pixelColor(right - offset, y) == fill
                return fill

            def node(row):
                image = row.grab().toImage()
                scale = image.devicePixelRatio()
                y = row.title.mapTo(row, row.title.rect().center()).y()
                return image.copy(round(scale), round((y - 12) * scale),
                                  round(24 * scale), round(24 * scale))

            def home_fill():
                image = table.grab().toImage()
                scale = image.devicePixelRatio()
                point = reference.mapTo(table, QPoint(10, 20))
                return image.pixelColor(round(point.x() * scale), round(point.y() * scale))

            def assert_separate_timeline(row):
                image = table.grab().toImage()
                scale = image.devicePixelRatio()
                top = row.header.mapTo(table, QPoint(0, 20))
                offset = top.x() - row.mapTo(table, QPoint()).x()
                assert offset >= 30
                gap = image.pixelColor(round((top.x() - 4) * scale), round(top.y() * scale))
                assert gap == QColor(BaseStyles.color("WINDOW_BG"))
                assert gap != card_fill(row)

            wait_until(qt_application, lambda: reference.backgroundColor ==
                       reference._normalBackgroundColor())
            plain = card_fill(second)
            assert plain == home_fill()
            assert card_fill(first) == card_fill(table.rows["third"]) == plain
            assert_separate_timeline(second)
            initial_node = node(second)
            selected_node = node(table.rows["third"])
            assert selected_node != initial_node
            QTest.mouseMove(window, reference.mapTo(table, QPoint(20, 20)))
            wait_until(qt_application, lambda: reference.isHover and
                       reference.backgroundColor == reference._hoverBackgroundColor())
            hover = home_fill()
            assert hover != plain
            over_card = second.header.mapTo(table, QPoint(12, 20))
            QTest.mouseMove(window, over_card)
            wait_until(qt_application, lambda: second.underMouse() and card_fill(second) == hover)
            assert_separate_timeline(second)
            table.select_row("other")
            qt_application.processEvents()
            assert card_fill(table.rows["third"]) == card_fill(second) == plain
            assert node(second) == selected_node
            QTest.mouseMove(window, outside)
            wait_until(qt_application, lambda: not table.rows["other"].underMouse())
            assert not second.underMouse()
            assert card_fill(second) == plain
            assert node(second) == selected_node
    finally:
        table.close()


def _rendered_header_text_extent(qt_application, item):
    original = item.text()
    alignment = item.alignment()
    try:
        item.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        item.setText("Header Mg")
        qt_application.processEvents()
        labelled = item.grab().toImage()
        item.setText("")
        qt_application.processEvents()
        blank = item.grab().toImage()
        assert labelled.size() == blank.size()
        changed = [
            (x, y)
            for y in range(labelled.height())
            for x in range(labelled.width())
            if labelled.pixelColor(x, y) != blank.pixelColor(x, y)
        ]
        assert changed
        scale = labelled.devicePixelRatio()
        return (
            round((max(x for x, _y in changed) - min(x for x, _y in changed) + 1) / scale),
            round((max(y for _x, y in changed) - min(y for _x, y in changed) + 1) / scale),
        )
    finally:
        item.setText(original)
        item.setAlignment(alignment)
        qt_application.processEvents()


@pytest.mark.parametrize("theme", ["Light", "Dark"])
@pytest.mark.parametrize("family", ["Arial", "Courier New"])
def test_rendered_header_font_and_height_follow_live_font_round_trip(
    qt_application, monkeypatch, theme, family,
):
    values = dict(DEFAULTS, ui_font_size=12, font_family=family)
    monkeypatch.setattr(
        AppSettings, "instance", classmethod(lambda _cls: SimpleNamespace(get=values.get)),
    )
    BaseStyles.reload_from_settings()
    BaseStyles.switch_theme(theme)
    table = TaskTable(external_details=True)
    table.set_rows((TaskRowData(
        "one", "任务", "Shell", "测试手机", "运行中", "accent", "10:10", "本次",
    ),))
    table.resize(1100, 320)
    table.show()
    row = table.rows["one"]
    header = row.header
    item = row.target
    observed = []
    try:
        for size in (12, 22, 12):
            values["ui_font_size"] = size
            BaseStyles.reload_from_settings()
            wait_for_stable_geometry(qt_application, (table, table.view, header))
            # 文字临时左对齐测量，隔离列宽变化导致的居中抗锯齿相位差。
            extent = _rendered_header_text_extent(qt_application, item)
            metrics = QFontMetrics(BaseStyles.font_for_role(FontRole.UI_SMALL))
            expected = metrics.tightBoundingRect("Header Mg")
            assert abs(extent[0] - expected.width()) <= 2
            assert abs(extent[1] - expected.height()) <= 2
            assert header.height() >= metrics.height() + 12
            assert table.rows["one"] is row
            observed.append((extent, header.height()))
        assert observed[1][0][1] > observed[0][0][1]
        assert observed[1][1] > observed[0][1]
        assert observed[2] == observed[0]
    finally:
        table.close()


def test_records_keep_selection_and_scroll_only_vertically(qt_application):
    table = TaskTable(external_details=True)
    record = TaskRowData(
        "one", "执行 Shell", "Shell", "测试手机", "失败", "danger", "10:10", "本次"
    )
    table.set_rows((record,))
    table.resize(400, 320)
    table.show()
    try:
        view = table.view
        assert table.record_keys == (record.key,)
        qt_application.processEvents()
        assert view.horizontalScrollBar().maximum() == 0
        row = table.rows[record.key]
        for widget in (row.title, row.target, row.status, row.time, row.scope):
            assert widget.isVisibleTo(table)
            assert row.header.rect().contains(widget.geometry())
        requested = QSignalSpy(table.detail_requested)
        view.setFocus()
        QTest.keyClick(view, Qt.Key.Key_Down)
        QTest.keyClick(table.rows[record.key], Qt.Key.Key_Return)
        assert table.selected_key == record.key
        assert requested.count() == 1 and requested.at(0) == [record.key]
        header_top = view.viewport().mapTo(table, QPoint())
        table.set_rows(tuple(replace(record, key=f"record:{i}") for i in range(12)))
        qt_application.processEvents()
        assert view.verticalScrollBar().maximum() > 0
        view.verticalScrollBar().setValue(view.verticalScrollBar().maximum())
        qt_application.processEvents()
        assert view.viewport().mapTo(table, QPoint()) == header_top
        QTest.keyClick(view, Qt.Key.Key_End)
        assert table.selected_key == "record:11"
        QTest.keyClick(table.rows["record:11"], Qt.Key.Key_Up)
        assert table.selected_key == "record:10"
        QTest.keyClick(table.rows["record:10"], Qt.Key.Key_Home)
        assert table.selected_key == "record:0"
    finally:
        table.close()


def test_status_is_row_information_and_navigation_survives_type_search(qt_application):
    page = TaskCenterPage(external_details=True)
    try:
        for key, state in (("active", "running"), ("failure", "failed"), ("done", "succeeded")):
            page.present_action_result(
                ActionResult(
                    key,
                    ActionSpec("shell_command", "system.shell", key, "text"),
                    (),
                    100,
                    state=state,
                )
            )
        assert not hasattr(page, "kind_combo")
        assert not hasattr(page, "filters")
        assert not page.findChildren(type(page.clear_filters_button), "taskStateFilter")
        assert not hasattr(page, "state_combo")
        assert not hasattr(page, "quick_filter_buttons")
        assert {row.data.state for row in page.table.rows.values()} == {"运行中", "失败", "成功"}
        page.search_edit.setText("done")
        assert set(page.table.rows) == {"action:done"}
        assert page.navigation_snapshot().active_count == 1
        assert page.navigation_snapshot().unread_count == 1
        page._clear_filters()
        assert len(page.table.rows) == 3
    finally:
        page.shutdown()
        page.close()


@pytest.mark.parametrize("font_size", [12, 22])
def test_session_title_stays_identifiable_without_unbounded_column_growth(
    qt_application, monkeypatch, font_size,
):
    values = dict(DEFAULTS, ui_font_size=font_size, font_family="Arial")
    monkeypatch.setattr(
        AppSettings, "instance", classmethod(lambda _cls: SimpleNamespace(get=values.get)),
    )
    BaseStyles.reload_from_settings()
    table = TaskTable(external_details=True)
    record = TaskRowData(
        "session", "远程控制", "系统", "设备 1 · 测试手机",
        "运行中", "accent", "进行中", "持续会话",
        cancellable=True, unread=True,
    )
    table.set_rows((record,))
    table.resize(336, 320)
    table.show()
    try:
        wait_for_stable_geometry(qt_application, (table, table.view))
        row = table.rows[record.key]
        assert row.title.text().startswith("远程")
        assert row.title.toolTip() == row.title.accessibleName() == record.title
        width = row.header.width()
        assert width >= 200
        table.set_rows((replace(record, title=record.title * 1000),))
        wait_for_stable_geometry(qt_application, (table, table.view))
        assert table.rows[record.key] is row
        assert row.header.width() == width
        assert row.title.text().startswith("远程")
        assert table.view.horizontalScrollBar().maximum() == 0
    finally:
        table.close()


def test_reorder_keeps_cell_widgets_and_pressed_stop_revision(qt_application):
    table = TaskTable(external_details=True)
    record = TaskRowData(
        "owner",
        "持续会话",
        "性能",
        "测试手机",
        "运行中",
        "accent",
        "",
        "本次",
        cancellable=True,
        stop_action=True,
        stop_revision="old",
    )
    other = replace(record, key="other", title="另一任务")
    table.set_rows((record, other))
    table.resize(1100, 320)
    table.show()
    qt_application.processEvents()
    row = table.rows["owner"]
    button = row.cancel
    stopped = QSignalSpy(table.stop_requested)
    try:
        QTest.mousePress(button, Qt.MouseButton.LeftButton)
        table.set_rows((other, replace(record, stop_revision="new")))
        qt_application.processEvents()
        assert table.rows["owner"] is row
        assert row.cancel is button
        QTest.mouseRelease(button, Qt.MouseButton.LeftButton)
        assert stopped.count() <= 1
        if stopped.count():
            assert stopped.at(0) == ["owner", "old"]
        button.click()
        assert stopped.at(stopped.count() - 1) == ["owner", "new"]
    finally:
        table.close()


def test_real_tab_reaches_detail_title_and_stop_after_reorder(qt_application):
    table = TaskTable(external_details=True)
    record = TaskRowData(
        "session", "远程控制", "系统", "测试手机", "运行中", "accent", "", "持续会话",
        cancellable=True, stop_action=True, stop_revision="original",
    )
    other = replace(record, key="other", title="另一任务")
    table.set_rows((record, other))
    table.resize(1100, 320)
    table.show()
    table.activateWindow()
    row = table.rows[record.key]
    controls = (row.title, row.cancel)
    details = QSignalSpy(table.detail_requested)
    stopped = QSignalSpy(table.stop_requested)
    try:
        wait_until(qt_application, table.isActiveWindow)
        row.setFocus(Qt.FocusReason.TabFocusReason)
        wait_until(qt_application, lambda: QApplication.focusWidget() is row)
        QTest.keyClick(row, Qt.Key.Key_Tab)
        wait_until(qt_application, lambda: QApplication.focusWidget() is row.title)
        QTest.keyClick(row.title, Qt.Key.Key_Return)
        assert details.count() == 1 and details.at(0) == [record.key]
        QTest.keyClick(row.title, Qt.Key.Key_Space)
        assert details.count() == 2 and details.at(1) == [record.key]
        QTest.keyClick(row.title, Qt.Key.Key_Tab)
        wait_until(qt_application, lambda: QApplication.focusWidget() is row.cancel)
        QTest.keyPress(row.cancel, Qt.Key.Key_Space)
        table.set_rows((other, replace(record, stop_revision="refreshed")))
        qt_application.processEvents()
        assert table.rows[record.key] is row
        assert (row.title, row.cancel) == controls
        assert QApplication.focusWidget() is row.cancel
        QTest.keyRelease(row.cancel, Qt.Key.Key_Space)
        assert stopped.count() == 1 and stopped.at(0) == [record.key, "original"]
        QTest.keyClick(row.cancel, Qt.Key.Key_Space)
        assert stopped.count() == 2 and stopped.at(1) == [record.key, "refreshed"]
        for key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            QTest.keyClick(row.cancel, key)
        assert stopped.count() == 4
        assert stopped.at(2) == stopped.at(3) == [record.key, "refreshed"]
        assert details.count() == 2
    finally:
        table.close()


@pytest.mark.parametrize("cancellable,cancelling", [(False, False), (True, True)])
def test_real_tab_skips_hidden_or_disabled_stop(qt_application, cancellable, cancelling):
    table = TaskTable(external_details=True)
    record = TaskRowData(
        "session", "远程控制", "系统", "测试手机", "运行中", "accent", "", "持续会话",
        cancellable=cancellable, cancelling=cancelling,
    )
    other = replace(record, key="other", title="另一任务", cancellable=True, cancelling=False)
    table.set_rows((record, other))
    table.resize(1100, 320)
    table.show()
    table.activateWindow()
    row = table.rows[record.key]
    try:
        wait_until(qt_application, table.isActiveWindow)
        row.setFocus(Qt.FocusReason.TabFocusReason)
        wait_until(qt_application, lambda: QApplication.focusWidget() is row)
        for previous, expected in ((row, row.title), (row.title, table.rows[other.key].title)):
            QTest.keyClick(previous, Qt.Key.Key_Tab)
            wait_until(
                qt_application, lambda expected=expected: QApplication.focusWidget() is expected,
            )
        assert not row.cancel.isVisibleTo(table) or not row.cancel.isEnabled()
    finally:
        table.close()


def test_clicking_non_action_cell_requests_only_its_task(qt_application):
    table = TaskTable(external_details=True)
    record = TaskRowData("one", "执行 Shell", "Shell", "测试手机", "运行中",
                         "accent", "", "本次", cancellable=True)
    table.set_rows((record, replace(record, key="other")))
    table.resize(1050, 300)
    table.show()
    qt_application.processEvents()
    try:
        requests = QSignalSpy(table.detail_requested)
        cancels = QSignalSpy(table.cancel_requested)
        row = table.rows["other"]
        point = row.target.mapTo(table, row.target.rect().center())
        QTest.mouseClick(table.windowHandle(), Qt.MouseButton.LeftButton, pos=point)
        assert requests.count() == 1 and requests.at(0) == ["other"]
        assert table.selected_key == "other" and cancels.count() == 0
        point = row.cancel.mapTo(table, row.cancel.rect().center())
        QTest.mouseClick(table.windowHandle(), Qt.MouseButton.LeftButton, pos=point)
        assert requests.count() == 1
        assert cancels.count() == 1 and cancels.at(0) == ["other"]
    finally:
        table.close()


def test_long_timeline_keeps_tab_order_and_expanded_anchor_when_new_records_arrive(qt_application):
    """跨越预取范围也能逐条聚焦，刷新时保住当前正在阅读的标题位置。"""
    from PySide6.QtWidgets import QWidget

    table = TaskTable()
    record = TaskRowData("0", "安装", "应用", "测试手机", "成功", "success", "10:10", "本次")
    records = tuple(
        replace(record, key=str(i), title=f"应用 {i}", day="今天" if i < 20 else "昨天")
        for i in range(48)
    )
    table.resize(480, 360)
    table.set_rows(records)
    table.show()
    try:
        activate_test_window(table)
        table.rows["0"].title.setFocus(Qt.FocusReason.TabFocusReason)
        wait_until(qt_application, table.rows["0"].title.hasFocus)
        for index in range(1, 35):
            QTest.keyClick(QApplication.focusWidget(), Qt.Key.Key_Tab)
            qt_application.processEvents()
            title = QApplication.focusWidget()
            assert title.accessibleName() == f"应用 {index}"
            assert title is table.rows[str(index)].title
        current = table.rows["34"]
        detail = QWidget()
        detail.setMinimumHeight(145)
        table.set_expanded("34", detail)
        qt_application.processEvents()
        viewport = table.view.viewport()
        top = current.header.mapTo(viewport, QPoint()).y()
        assert 0 <= top < viewport.height()
        table.set_rows((replace(records[0], key="new", title="新任务"), *records))
        qt_application.processEvents()
        assert table.rows["34"] is current and detail.isVisible()
        assert current.header.mapTo(viewport, QPoint()).y() == top
        assert QApplication.focusWidget() is current.title
    finally:
        table.close()
        table.deleteLater()
