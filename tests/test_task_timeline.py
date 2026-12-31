"""主窗口任务时间线的日期、结果和失败提示交互。"""

from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PySide6.QtCore import (
    QAbstractAnimation,
    QCoreApplication,
    QEvent,
    QMetaObject,
    QPoint,
    QPointF,
    Qt,
)
from PySide6.QtGui import QEnterEvent, QImage, QKeyEvent, QMouseEvent
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QWidget
from shiboken6 import isValid

from core.settings_manager import AppSettings
from gui.pages.tasks_page import TaskCenterPage
from gui.run_library import RunLibraryController
from gui.session_tasks import SessionTaskSnapshot
from gui.styles import BaseStyles
from gui.task_feedback import TaskFeedbackCoordinator
from gui.widgets.task_detail_drawer import TaskDetailDrawer
from gui.widgets.task_table import TaskRow
from services.run_library import RunLibrary, RunRecord
from services.tasks.action_results import ActionItem, ActionResult, ActionSpec
from tests.ui_geometry_helpers import (
    activate_test_window,
    assert_contained,
    mapped_rect,
    wait_for_stable_geometry,
    wait_until,
)

pytestmark = pytest.mark.ui


@pytest.fixture
def timeline(qt_application, monkeypatch):
    now = datetime(2026, 12, 20, 10, 30).timestamp()
    clock = Mock(return_value=now)
    monkeypatch.setattr("gui.pages.tasks_page.time", SimpleNamespace(time=clock))
    host = QWidget()
    host.resize(840, 520)
    page = TaskCenterPage(parent=host, poll_interval_ms=60000)
    page.setGeometry(host.rect())
    show = Mock(side_effect=page.show)
    feedback = TaskFeedbackCoordinator(
        page, host, show_task_center=show, is_task_center=page.isVisible, open_source=Mock(),
    )
    feedback.navigation_button.hide()
    host.show()
    qt_application.processEvents()
    assert not host.findChildren(TaskDetailDrawer)
    yield page, feedback, show, clock
    feedback.shutdown()
    page.shutdown()
    host.close()
    host.deleteLater()


def _result(key, timestamp, state="succeeded"):
    return ActionResult(
        key, ActionSpec("install", "apps.packages", "安装应用"), (), timestamp - 1,
        state=state, finished_at=timestamp, message="示例结果",
    )


@pytest.fixture
def archived_timeline(qt_application, tmp_path):
    library = RunLibraryController(RunLibrary(tmp_path / "records.json"))
    assert library.shutdown(3)
    qt_application.processEvents()
    page = TaskCenterPage(run_library=library, poll_interval_ms=60000)
    page.resize(840, 520)
    yield page, library
    page.shutdown()
    page.close()
    page.deleteLater()


@pytest.fixture
def archive_page(archived_timeline):
    """用真实归档投影构造多屏内容，避免测试依赖本机历史。"""
    page, library = archived_timeline
    now = datetime(2026, 12, 20, 10, 30).timestamp()
    records = tuple(
        RunRecord(
            str(index), "performance", f"com.example.app{index:03d}",
            now - index - 10, now - index, "succeeded", {},
        )
        for index in range(200)
    )
    library._apply_snapshot((records, ()))
    return page


def test_hidden_timeline_defers_cards_and_reuses_visible_search_results(
    archive_page, qt_application,
):
    """导航统计可直接读取，隐藏时不批量建卡，清空搜索后首屏复用同一批按钮。"""
    page = archive_page
    assert len(page.table.record_keys) == len(page.recent_rows()) == 200
    assert not page.findChildren(TaskRow)
    page.show()
    qt_application.processEvents()
    table = page.table
    first = table.rows["run:0"]
    assert first.isVisibleTo(table)
    assert len(table.findChildren(TaskRow)) < 32
    for query in ("no-match", "app199", "app001", ""):
        page.search_edit.setText(query)
        qt_application.processEvents()
        assert len(table.record_keys) == (0 if query == "no-match" else 1 if query else 200)
        if query.startswith("app"):
            match = table.rows[table.record_keys[0]]
            assert match.isVisibleTo(table) and query in match.target.toolTip()
    assert table.rows["run:0"] is first
    assert first.isVisibleTo(table) and not first.isHidden()
    assert len(table.findChildren(TaskRow)) < 32
    QTest.keyClick(table.view, Qt.Key.Key_End)
    qt_application.processEvents()
    assert table.selected_key == "run:199"
    assert_contained(table.rows["run:199"].header, table.view.viewport())
    QTest.keyClick(table.rows["run:199"], Qt.Key.Key_Home)
    qt_application.processEvents()
    assert table.selected_key == "run:0"
    assert_contained(table.rows["run:0"].header, table.view.viewport())


def test_shutdown_before_first_show_does_not_construct_a_measurement_card(
    archive_page, qt_application,
):
    """已关闭的隐藏页面即使收到延迟显示和尺寸事件，也不再创建用于测量的卡片。"""
    page = archive_page
    assert page.table.record_keys and not page.findChildren(TaskRow)
    page.shutdown()
    page.show()
    page.resize(840, 500)
    qt_application.processEvents()
    assert not page.findChildren(TaskRow)
    assert not page.table._prefetch.isActive()


def test_fast_archive_jumps_bound_live_widgets_and_refresh_every_identity(
    archive_page, qt_application,
):
    """拖动滑块瞬间跨越多个预取范围，未执行延迟删除时也不能积压整份归档。"""
    page = archive_page
    page.show()
    qt_application.processEvents()
    table = page.table
    viewport = table.view.viewport()
    bar = table.view.verticalScrollBar()
    records = {row.key: row for row in page.recent_rows()}
    created = set(table.findChildren(TaskRow))
    for fraction in (0.5, 0.9, 0.2, 1, 0, 0.4, 0.7, 0.3, 1):
        bar.setValue(round(bar.maximum() * fraction))
        rows = table.findChildren(TaskRow)
        created.update(rows)
        visible = [
            row for row in rows if row.isVisibleTo(table)
            and mapped_rect(row.header, viewport).intersects(viewport.rect())
        ]
        assert visible
        assert len({row.data.key for row in visible}) == len(visible)
        for row in visible:
            record = records[row.data.key]
            assert row.data == record
            assert row.title.accessibleName() == record.title
            assert record.context in row.target.toolTip()
            assert record.context in row.accessibleName()
            assert row.status.accessibleName() == record.status_text
            assert row.time.toolTip() == record.time_hint
            assert not row.title.isChecked() and not row.cancel.isVisibleTo(table)
    assert len(created) < 32
    qt_application.processEvents()
    end = table.rows["run:199"]
    assert_contained(end.header, viewport)
    end.title.click()
    assert table.expanded_key == "run:199"
    bar.setValue(0)
    qt_application.processEvents()
    assert table.rows["run:199"] is end and end.title.isChecked()
    assert_contained(table.rows["run:0"].header, viewport)


@pytest.fixture
def unread_archive(archive_page):
    """最近一组操作均未读，首屏不能直接拿来展示后面的归档。"""
    now = datetime(2026, 12, 20, 11, 30).timestamp()
    for index in range(20):
        archive_page.present_action_result(_result(str(index), now + index, "failed"))
    return archive_page


def test_fast_jumps_between_unread_actions_and_archive_keep_cards_bounded(
    unread_archive, qt_application,
):
    """未读操作不能改绑，反复跨越归档时也不能积压整批待删控件。"""
    page = unread_archive
    page.show()
    page.search_edit.setFocus()
    qt_application.processEvents()
    table = page.table
    assert len(table.record_keys) == 220
    bar = table.view.verticalScrollBar()
    failures = {}
    for fraction in (0, 0.03, 0.06, 0.09, 0.5, 1) * 4:
        bar.setValue(round(bar.maximum() * fraction))
        cards = table.findChildren(TaskRow)
        assert len(cards) < 40
        for row in cards:
            if row.isVisibleTo(table) and row.data.unread:
                assert failures.setdefault(row.data.key, row) is row
    assert len(failures) == 20
    assert not page.selected_key and not table.expanded_key


@pytest.mark.parametrize("source", ["archive_page", "unread_archive"])
def test_first_archive_jump_after_idle_does_not_build_a_screen_of_new_cards(
    source, request, qt_application,
):
    """没有操作或首屏全是未读记录时，停留后跳到归档都能复用准备好的卡头。"""
    page = request.getfixturevalue(source)
    table = page.table
    assert not table.findChildren(TaskRow)
    page.show()
    page.search_edit.setFocus()
    qt_application.processEvents()
    first = {row for row in table.findChildren(TaskRow) if row.isVisibleTo(table)}
    assert first
    if source == "unread_archive":
        assert all(row.data.unread for row in first)
    wait_until(qt_application, lambda: not table._prefetch.isActive())
    ready = set(table.findChildren(TaskRow))
    assert all(row.isHidden() for row in ready - first)
    bar = table.view.verticalScrollBar()
    bar.setValue(bar.maximum() // 2)
    assert set(table.findChildren(TaskRow)) == ready
    if source == "unread_archive":
        assert all(row.isHidden() and row.data.unread for row in first)
    assert any(row.isVisibleTo(table) for row in ready - first)
    assert not page.selected_key and not table.expanded_key


def test_prefetch_stops_on_scroll_hide_and_shutdown(unread_archive, qt_application):
    page = unread_archive
    table = page.table
    page.show()
    qt_application.processEvents()
    assert table._prefetch.isActive()
    bar = table.view.verticalScrollBar()
    bar.setValue(1)
    assert not table._prefetch.isActive()
    bar.setValue(0)
    assert table._prefetch.isActive()
    page.hide()
    assert not table._prefetch.isActive()
    page.show()
    assert table._prefetch.isActive()
    page.shutdown()
    assert not table._prefetch.isActive()
    page.resize(900, 640)
    qt_application.processEvents()
    assert not table._prefetch.isActive()


@pytest.mark.parametrize("count, width, height", [(4, 840, 520), (7, 840, 520), (7, 300, 365)])
def test_running_sessions_do_not_crowd_out_reusable_archive_cards(
    unread_archive, qt_application, count, width, height,
):
    """多会话和未读记录保留身份，跨屏往返也不重新构造一批归档卡片。"""
    page = unread_archive
    page.resize(width, height)
    page.set_session_snapshots(tuple(
        SessionTaskSnapshot(
            key=f"owner:{i}", revision="1", kind="remote", state="running",
            resource_owned=True, stop_enabled=True, target_labels=(f"测试设备 {i}",),
        ) for i in range(count)
    ))
    page.show()
    page.search_edit.setFocus()
    qt_application.processEvents()
    table = page.table
    wait_until(qt_application, lambda: not table._prefetch.isActive())
    first = set(table.findChildren(TaskRow))
    running = {row: row.data.key for row in first if row.data.stop_action}
    assert len(running) == count
    bar = table.view.verticalScrollBar()
    for fraction in (0.5, 1, 0, 0.04, 0.08, 0.125, 0.8, 0.6, 0.03, 0.2, 0.98, 0) * 3:
        bar.setValue(round(bar.maximum() * fraction))
        assert set(table.findChildren(TaskRow)) == first
        assert all(row.data.key == key for row, key in running.items())
    assert len(first) < 45
    assert not page.selected_key and not table.expanded_key


def test_fast_scroll_recycles_departing_hover_without_transferring_color(
    archive_page, qt_application,
):
    """鼠标经过的一屏卡片即使还在淡出，也能在离屏后安全复用。"""
    page = archive_page
    page.show()
    page.search_edit.setFocus()
    qt_application.processEvents()
    table = page.table
    wait_until(qt_application, lambda: not table._prefetch.isActive())
    first = set(table.findChildren(TaskRow))
    fading = {}
    for row in first:
        if row.isHidden() or row.underMouse():
            continue
        card = row.card
        center = QPointF(card.rect().center())
        QCoreApplication.sendEvent(card, QEnterEvent(center, center, center))
        animation = card.backgroundColorAni
        animation.setCurrentTime(animation.duration())
        assert card.backgroundColor == card._hoverBackgroundColor()
        QCoreApplication.sendEvent(card, QEvent(QEvent.Type.Leave))
        assert animation.state() == QAbstractAnimation.State.Running
        fading[row] = row.data.key
    assert fading
    bar = table.view.verticalScrollBar()
    bar.setValue(bar.maximum() // 2)
    assert set(table.findChildren(TaskRow)) == first
    assert any(row.data.key != key for row, key in fading.items())
    for row in fading:
        if not row.card.isHover:
            assert row.card.backgroundColorAni.state() == QAbstractAnimation.State.Stopped
            assert row.card.backgroundColor == row.card._normalBackgroundColor()
    assert not page.selected_key and not table.expanded_key


def test_minimized_session_update_does_not_restart_prefetch(unread_archive, qt_application):
    page = unread_archive
    cocoa = qt_application.platformName() == "cocoa"
    page.show()
    wait_until(qt_application, lambda: page.windowHandle().isExposed())
    page.showMinimized()
    # Cocoa 先更新窗口状态再完成原生最小化，过早恢复会收到延迟的隐藏事件。
    wait_until(qt_application, lambda: page.isMinimized() and (
        not cocoa or not page.windowHandle().isExposed()
    ))
    page.set_session_snapshots((SessionTaskSnapshot(
        key="owner", revision="1", kind="remote", state="running",
        resource_owned=True, stop_enabled=True, target_labels=("测试设备",),
    ),))
    qt_application.processEvents()
    assert not page.table._prefetch.isActive()
    page.showNormal()
    wait_until(qt_application, lambda: (
        not page.isMinimized() and page.windowHandle().isExposed()
        and page.table._prefetch.isActive()
    ))


def test_first_jump_reuses_finished_actions_without_retargeting_a_queued_click(
    timeline, qt_application,
):
    """日常操作第一次跨屏跳转也要复用空闲卡头，失败、在途和阅读中的记录须保持原身份。"""
    page, _, _, clock = timeline
    page.hide()
    for i in range(18):
        result = _result(str(i), clock() - 50 + i)
        page.present_action_result(replace(
            result, spec=ActionSpec("install", "apps.packages", f"安装包 {i}"),
            operation_ids=(f"submitted-{i}",),
        ))
    page.present_action_result(_result("failed", clock() - 2, "failed"))
    page.present_action_result(replace(
        _result("active", clock(), "running"), finished_at=None,
    ))
    page.show()
    page.search_edit.setFocus()
    qt_application.processEvents()
    table = page.table
    first = {row.data.key: row for row in table.findChildren(TaskRow)}
    failed, active = first["action:failed"], first["action:active"]
    reading = table.rows["action:17"]
    page.search_edit.setFocus()
    candidates = set(first.values()) - {failed, active, reading}
    assert candidates
    opened = []
    page.detail_requested.connect(opened.append)
    for row in candidates:
        assert QMetaObject.invokeMethod(row.title, "click", Qt.ConnectionType.QueuedConnection)
    bar = table.view.verticalScrollBar()
    bar.setValue(bar.maximum())
    qt_application.processEvents()
    assert bar.value() == bar.maximum() > 0
    assert not opened and not table.expanded_key
    assert failed.data.key == "action:failed" and active.data.key == "action:active"
    assert reading.data.key == "action:17"
    rebound = [row for row in candidates if row.isVisibleTo(table) and row.data.key not in first]
    assert rebound
    current = max(rebound, key=lambda row: row.y())
    key = current.data.key
    assert current.title.accessibleName() == f"安装包 {key.split(':')[1]}"
    current.title.click()
    assert opened == [key] and page.selected_key == key
    bar.setValue(0)
    assert current.data.key == key


@pytest.mark.parametrize("public_row", (False, True))
def test_delayed_archive_click_cannot_follow_scroll_to_another_record(
    archive_page, qt_application, public_row,
):
    page = archive_page
    page.show()
    qt_application.processEvents()
    table = page.table
    bar = table.view.verticalScrollBar()
    first = (table.rows["run:1"] if public_row else
             next(row for row in table.findChildren(TaskRow) if row.data.key == "run:1"))
    opened = []
    page.detail_requested.connect(opened.append)
    assert QMetaObject.invokeMethod(first.title, "click", Qt.ConnectionType.QueuedConnection)
    for fraction in (0.5, 0.9, 0.2, 1):
        bar.setValue(round(bar.maximum() * fraction))
    qt_application.processEvents()
    assert not opened and not table.expanded_key
    assert bar.value() == bar.maximum()
    bar.setValue(0)
    qt_application.processEvents()
    assert not table.rows["run:1"].title.isChecked()
    bar.setValue(bar.maximum())
    table.rows["run:199"].title.click()
    assert opened == ["run:199"]


@pytest.mark.parametrize("gesture", ("mouse", "keyboard"))
def test_queued_input_is_discarded_when_a_card_leaves_the_viewport(
    archive_page, qt_application, gesture,
):
    page = archive_page
    page.show()
    qt_application.processEvents()
    table = page.table
    table.view.setFocus()
    button = next(r.title for r in table.findChildren(TaskRow) if r.data.key == "run:1")
    if gesture == "mouse":
        pos = QPointF(button.rect().center())
        for kind, buttons in (
            (QEvent.Type.MouseButtonPress, Qt.MouseButton.LeftButton),
            (QEvent.Type.MouseButtonRelease, Qt.MouseButton.NoButton),
        ):
            event = QMouseEvent(
                kind, pos, pos, Qt.MouseButton.LeftButton, buttons, Qt.KeyboardModifier.NoModifier,
            )
            QCoreApplication.postEvent(button, event)
    else:
        for kind in (QEvent.Type.KeyPress, QEvent.Type.KeyRelease):
            event = QKeyEvent(kind, Qt.Key.Key_Space, Qt.KeyboardModifier.NoModifier)
            QCoreApplication.postEvent(button, event)
    bar = table.view.verticalScrollBar()
    bar.setValue(bar.maximum())
    qt_application.processEvents()
    assert not table.expanded_key and not table.selected_key


def test_mid_scroll_search_never_leaves_duplicate_or_orphan_rows(archive_page, qt_application):
    """布局触发的滚动范围缩短会同步回到顶部，旧一轮渲染不能继续创建同一条卡片。"""
    page = archive_page
    page.show()
    qt_application.processEvents()
    table = page.table
    bar = table.view.verticalScrollBar()
    for index in range(199, 195, -1):
        bar.setValue(bar.maximum() // 2)
        qt_application.processEvents()
        page.search_edit.setFocus()
        page.search_edit.setText(f"app{index}")
        qt_application.processEvents()
        visible = [row for row in table.findChildren(TaskRow) if row.isVisibleTo(table)]
        assert visible == [table.rows[f"run:{index}"]]
        page.search_edit.clear()
        qt_application.processEvents()
        visible = [row for row in table.findChildren(TaskRow) if row.isVisibleTo(table)]
        assert all(row.data.key in table.record_keys for row in visible)
        assert len({row.y() for row in visible}) == len(visible)


@pytest.mark.parametrize("fraction", (0.5, 1))
def test_reading_archive_keeps_header_still_as_live_sessions_change(
    archive_page, qt_application, fraction,
):
    """中段浏览时保留位置；在顶部时仍可立即看到新任务。"""
    page = archive_page
    page.show()
    qt_application.processEvents()
    table = page.table
    viewport = table.view.viewport()
    bar = table.view.verticalScrollBar()
    session = SessionTaskSnapshot(
        key="owner", kind="logcat", revision="first", state="running",
        resource_owned=True, stop_enabled=True, target_labels=("测试手机",),
    )
    bar.setValue(round(bar.maximum() * fraction))
    qt_application.processEvents()
    row = next(
        r for r in table.findChildren(TaskRow)
        if r.isVisibleTo(table) and viewport.rect().contains(mapped_rect(r.header, viewport))
    )
    key = row.data.key
    position = mapped_rect(row.header, viewport).y()
    for sessions in ((session,), ()):
        page.set_session_snapshots(sessions)
        qt_application.processEvents()
        assert mapped_rect(table.rows[key].header, viewport).y() == position
        assert not table.selected_key and not table.expanded_key
    bar.setValue(0)
    page.set_session_snapshots((session,))
    qt_application.processEvents()
    assert bar.value() == 0 and table.record_keys[0] == "session:owner"
    assert_contained(table.rows["session:owner"].header, viewport)


def test_query_changes_start_at_first_result_even_if_the_visible_keys_match(
    archive_page, qt_application,
):
    page = archive_page
    page.show()
    qt_application.processEvents()
    table = page.table
    bar = table.view.verticalScrollBar()
    for query in ("app", "app0", ""):
        bar.setValue(bar.maximum() // 2)
        assert bar.value() > 0
        page.search_edit.setText(query)
        qt_application.processEvents()
        assert bar.value() == bar.minimum()
        assert_contained(table.rows["run:0"].header, table.view.viewport())


@pytest.mark.parametrize("overlay", (False, True))
def test_refresh_does_not_move_scroll_handle_during_drag(archive_page, qt_application, overlay):
    page = archive_page
    page.show()
    qt_application.processEvents()
    view = page.table.view
    bar = view.verticalScrollBar()
    bar.setValue(bar.maximum() // 2)
    qt_application.processEvents()
    before = bar.value()
    slider = view.delegate.vScrollBar if overlay else bar
    if overlay:
        QTest.mousePress(slider, Qt.MouseButton.LeftButton, pos=slider.handle.geometry().center())
    else:
        slider.setSliderDown(True)
    try:
        assert slider.isSliderDown()
        page.set_session_snapshots((SessionTaskSnapshot(
            key="owner", kind="logcat", revision="first", state="running",
            resource_owned=True, stop_enabled=True, target_labels=("测试手机",),
        ),))
        qt_application.processEvents()
        assert bar.value() == before
    finally:
        if overlay:
            QTest.mouseRelease(slider, Qt.MouseButton.LeftButton)
        else:
            slider.setSliderDown(False)


def test_queued_stop_cannot_follow_session_revision_or_hidden_page(timeline, qt_application):
    page, _, _, _ = timeline
    session = SessionTaskSnapshot(
        key="owner", kind="logcat", revision="old", state="running",
        resource_owned=True, stop_enabled=True, target_labels=("测试手机",),
    )
    page.set_session_snapshots((session,))
    stopped = []
    page.session_stop_requested.connect(lambda *args: stopped.append(args))
    cancel = page.table.rows["session:owner"].cancel
    assert QMetaObject.invokeMethod(cancel, "click", Qt.ConnectionType.QueuedConnection)
    page.set_session_snapshots((replace(session, revision="new"),))
    qt_application.processEvents()
    assert not stopped
    assert QMetaObject.invokeMethod(cancel, "click", Qt.ConnectionType.QueuedConnection)
    page.hide()
    page.show()
    qt_application.processEvents()
    assert not stopped
    cancel.click()
    assert stopped == [("owner", "new")]


def test_filter_abandons_animated_title_press_even_if_same_task_returns(timeline):
    page, _, _, clock = timeline
    page.present_action_result(_result("title", clock()))
    row = page.table.rows["action:title"]
    activated = []
    row.activated.connect(activated.append)
    row.title.animateClick()
    assert row.title.isDown()
    page.search_edit.setText("no-match")
    page.search_edit.clear()
    # 等待原生 animateClick 计时器，确保已撤销的按压不能打开刚恢复的卡片。
    QTest.qWait(200)
    assert not activated and not page.table.expanded_key
    assert page.table.rows["action:title"] is row
    assert not row.title.isChecked() and not row.title.isDown()
    row.title.click()
    assert activated == ["action:title"] and page.table.expanded_key == "action:title"


def test_filter_cancels_old_stop_press_and_preserves_task_identity(timeline, qt_application):
    page, _, _, _ = timeline
    session = SessionTaskSnapshot(
        key="owner", kind="logcat", revision="old", state="running",
        resource_owned=True, stop_enabled=True, target_labels=("测试手机",),
    )
    page.set_session_snapshots((session,))
    stopped = []
    page.session_stop_requested.connect(lambda *args: stopped.append(args))
    row = page.table.rows["session:owner"]
    QTest.mousePress(row.cancel, Qt.MouseButton.LeftButton)
    page.search_edit.setText("no-match")
    page.set_session_snapshots((replace(session, revision="next"),))
    page.search_edit.clear()
    qt_application.processEvents()
    assert page.table.rows["session:owner"] is row
    QTest.mouseRelease(row.cancel, Qt.MouseButton.LeftButton)
    assert not stopped
    QTest.mouseClick(row.cancel, Qt.MouseButton.LeftButton)
    assert stopped == [("owner", "next")]


def test_action_card_shows_clock_once_and_adds_duration_on_completion(timeline, qt_application):
    page, _, _, clock = timeline
    running = replace(
        _result("quick", clock(), "running"), started_at=clock(), finished_at=None,
    )
    page.present_action_result(running)
    assert page.select_request("quick")
    row = page.table.rows["action:quick"]
    assert row.time.text() == "10:30:00"
    assert page.detail_meta.text() == "本次会话"
    assert page.meta_icon.isHidden()

    page.present_action_result(replace(running, state="succeeded", finished_at=clock() + 0.3))
    wait_for_stable_geometry(qt_application, (row, page.detail))
    assert row.time.text() == "10:30:00"
    assert row.time.toolTip().count("10:30:00") == 1
    assert row.time.text() not in page.detail_meta.text()
    assert "耗时 0.3 秒" in page.detail_meta.text() and page.meta_icon.isVisible()
    assert "本次会话" in page.detail_meta.text()


def test_archive_time_is_formatted_once_per_refresh_and_never_shared(timeline, monkeypatch):
    page, _, _, clock = timeline
    stamp = clock() + 0.9999998
    for key in ("first", "second", "third"):
        page.present_action_result(_result(key, stamp))
    formatter = Mock(wraps=page._date)
    monkeypatch.setattr(page, "_date", formatter)
    page.refresh()
    assert formatter.call_count == 2
    assert page.detail_row("action:second").time_hint == (
        "2026-12-20 10:30:00 → 2026-12-20 10:30:01"
    )
    # 模拟下一次刷新时本地时区变化。提示、检索和相对日期同时更新。
    formatter.side_effect = lambda value: "2026-12-19 23:00:01"
    page.refresh()
    assert formatter.call_count == 4
    row = page.detail_row("action:second")
    assert row.time_hint == "2026-12-19 23:00:01" and row.day == "昨天"
    page.search_edit.setText("2026-12-19 23:00:01")
    assert len(page.table.record_keys) == 3


def test_short_output_keeps_compact_gaps_without_resizing_header(timeline, qt_application):
    page, _, _, clock = timeline
    page.present_action_result(replace(_result("quick", clock()), message="完成"))
    row = page.table.rows["action:quick"]
    wait_for_stable_geometry(qt_application, (row, row.header))
    collapsed = row.header.size()
    assert page.select_request("quick")
    reader = page.action_results
    wait_for_stable_geometry(
        qt_application, (row, page.detail, reader.console, page.session_source),
    )
    assert row.header.size() == collapsed
    previous_bottom = row.header.height()
    for control in (page.detail_meta, reader.copy_button, reader.console, page.session_source):
        assert control.isVisible()
        top = control.mapTo(row.card, QPoint()).y()
        assert 0 <= top - previous_bottom <= 8
        previous_bottom = top + control.height()
    assert 0 <= row.card.height() - previous_bottom <= 8
    assert reader.output.verticalScrollBar().maximum() == 0
    assert reader.copy_button.height() >= reader.search.minimumHeight()
    page.close_detail()
    wait_for_stable_geometry(qt_application, (row, row.header))
    assert row.card.height() == collapsed.height()


def test_action_clock_exposes_cross_day_range_on_hover(timeline, qt_application):
    page, _, _, _ = timeline
    start = datetime(2026, 12, 19, 23, 59, 58).timestamp()
    page.present_action_result(replace(_result("late", start + 5, "failed"), started_at=start))
    assert page.select_request("late")
    row = page.table.rows["action:late"]
    wait_for_stable_geometry(qt_application, (row, page.detail))
    assert row.time.text() == "00:00:03"
    assert "23:59:58" not in page.detail_meta.text()
    assert "耗时 5.0 秒" in page.detail_meta.text()
    assert "2026-12-19 23:59:58" in row.time.toolTip()
    assert "2026-12-20 00:00:03" in row.time.toolTip()
    point = row.time.mapTo(page, row.time.rect().center())
    assert page.childAt(point) is row.time
    QTest.mouseClick(page.window().windowHandle(), Qt.MouseButton.LeftButton,
                     pos=page.mapTo(page.window(), point))
    assert not page.selected_key
    page.search_edit.setText("23:59:58")
    assert page.table.record_keys == ("action:late",)


@pytest.mark.parametrize("action", ["select", "replace", "shutdown", "show", "close_visible"])
def test_hidden_archive_loading_keeps_live_state_and_respects_superseding_actions(
    qt_application, tmp_path, action,
):
    """大批归档不独占首个事件循环，实时任务、显式打开和后续快照仍立即生效。"""
    library = RunLibraryController(RunLibrary(tmp_path / "runs.json"))
    loaded = QSignalSpy(library.changed)
    page = TaskCenterPage(run_library=library)
    try:
        wait_until(qt_application, lambda: loaded.count() > 0)
        page.enable_full_results()
        page.set_session_snapshots((
            SessionTaskSnapshot("live", "first", "logcat", "running", True, True, ("示例",)),
        ))
        rows = tuple(
            RunRecord(str(i), "monkey", "com.example", i, i + 1, "succeeded", {})
            for i in range(32)
        )
        library._apply_snapshot((rows, ()))
        assert len(page.recent_rows()) == 33
        assert page.navigation_snapshot().active_count == 1
        assert page.table.rows["session:live"].cancel.isEnabled()
        assert len(page.findChildren(TaskRow)) < len(rows)
        qt_application.processEvents()
        # 隐藏时只保留显式访问的会话卡片，归档仍有完整的顺序和计数。
        assert len(page.findChildren(TaskRow)) == 1
        if action == "select":
            assert page.select_entry("run:0")
            assert page.selected_key == "run:0"
            assert len(page.table.rows) == 33
        elif action == "replace":
            library._apply_snapshot((rows[:16], ()))
            wait_until(qt_application, lambda: len(page.table.rows) == 17)
            assert set(page.table.rows) == {"session:live", *(f"run:{i}" for i in range(16))}
            page.search_edit.setText("Monkey")
            assert len(page.table.rows) == 16
        elif action == "show":
            page.show()
            assert len(page.table.rows) == 33
        elif action == "close_visible":
            page.resize(840, 480)
            page.show()
            table = page.table
            last_key = table.record_keys[-1]
            assert last_key not in table._cards
            before = tuple(table._cards)
            page.shutdown()
            page.resize(840, 900)
            bar = table.view.verticalScrollBar()
            bar.setValue(bar.maximum())
            QTest.keyClick(table.view, Qt.Key.Key_End)
            QTest.qWait(60)
            assert tuple(table._cards) == before
            assert last_key not in table._cards
            assert table.selected_key != last_key
        else:
            page.shutdown()
            before = len(page.findChildren(TaskRow))
            QTest.qWait(60)
            assert len(page.findChildren(TaskRow)) == before
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        assert library.shutdown(3)


def test_cold_open_prioritises_viewport_and_keyboard_without_losing_archive(
    qt_application, tmp_path,
):
    """冷开立即支持首尾导航、筛选和详情，过时的构建队列不能带回旧卡片。"""
    library = RunLibraryController(RunLibrary(tmp_path / "runs.json"))
    loaded = QSignalSpy(library.changed)
    page = TaskCenterPage(run_library=library, poll_interval_ms=60000)
    page.resize(840, 550)
    try:
        wait_until(qt_application, lambda: loaded.count() > 0)
        page.enable_full_results()
        records = tuple(
            RunRecord(str(i), "monkey", f"com.example.app{i}", i, i + 1, "succeeded", {})
            for i in range(80)
        )
        library._apply_snapshot((records, ()))
        page.show()
        table = page.table
        assert table.record_keys == tuple(f"run:{i}" for i in reversed(range(80)))
        first = table.rows["run:79"]
        assert first.title.isVisible()
        # 控件按需创建，不给较慢的机器设置时间阈值。
        assert "run:0" not in table._cards
        QTest.keyClick(first.title, Qt.Key.Key_End)
        assert table.selected_key == "run:0" and "run:0" in table._cards
        last = table.rows["run:0"]
        assert last.title.isVisible()
        QTest.keyClick(last, Qt.Key.Key_Return)
        assert page.selected_key == "run:0" and page.detail.isVisible()
        page.search_edit.setText("com.example.app70")
        assert table.record_keys == ("run:70",)
        assert table.rows["run:70"].title.isVisible()
        assert not page.selected_key and page.detail.isHidden()
        page.search_edit.clear()
        # 远距跳转允许重用离屏控件，返回时首行必须展示最新记录。
        first = table.rows["run:79"]
        assert first.data.key == "run:79" and first.title.isVisible()
        assert page.select_entry("run:50")
        assert page.selected_key == "run:50"
        library._apply_snapshot((records[40:], ()))
        wait_until(qt_application, lambda: not table._prefetch.isActive(), timeout_ms=3000)
        assert len(table._cards) < len(table.rows)
        assert all(card.data.key == key for key, card in table._cards.items())
        assert table.record_keys == tuple(f"run:{i}" for i in range(79, 39, -1))
        assert page.selected_key == "run:50"
        assert len(table.rows["run:50"].findChildren(type(first.title))) == 1
        page.close_detail()
        page.search_edit.setText("com.example.app70")
        page.search_edit.clear()
        activate_test_window(page)
        # 虚拟时间线只把当前视口加入 Tab 链，通过 End 导航让最后一条进入视口。
        QTest.keyClick(table.view, Qt.Key.Key_End)
        assert table.selected_key == "run:40"
        tail = table.rows["run:40"].title
        assert_contained(table.rows["run:40"].header, table.view.viewport())
        tail.setFocus(Qt.FocusReason.TabFocusReason)
        wait_until(qt_application, tail.hasFocus)
        QTest.keyClick(tail, Qt.Key.Key_Tab)
        assert page.search_edit.hasFocus()
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        assert library.shutdown(3)


def test_cold_mixed_height_archive_does_not_move_the_open_card(qt_application, tmp_path):
    """大字号下两种状态的卡片高度不同，补齐上方归档时须保留当前阅读位置。"""
    from gui.styles import BaseStyles
    from gui.styles.typography import typography_manager

    config = replace(BaseStyles.current_font_config(), ui_size=22)
    BaseStyles._sync_legacy_values(config)
    typography_manager.apply(config)
    library = RunLibraryController(RunLibrary(tmp_path / "runs.json"))
    loaded = QSignalSpy(library.changed)
    page = TaskCenterPage(run_library=library, poll_interval_ms=60000)
    page.resize(520, 850)
    try:
        wait_until(qt_application, lambda: loaded.count() > 0)
        page.enable_full_results()
        records = tuple(
            RunRecord(str(i), "monkey" if i % 2 else "performance", f"com.example.app{i}",
                      i * 8640, i * 8640 + 1, "partial" if i % 2 else "succeeded", {})
            for i in range(80)
        )
        library._apply_snapshot((records, ()))
        page.show()
        qt_application.processEvents()
        assert page.select_entry("run:32")
        qt_application.processEvents()
        table = page.table
        header = table.rows["run:32"].header
        viewport = table.view.viewport()
        y = header.mapTo(viewport, QPoint()).y()
        assert 0 <= y < viewport.height()
        wait_until(qt_application, lambda: not table._prefetch.isActive())
        assert len(table._cards) < len(table.rows)
        assert table.rows["run:32"].header is header
        qt_application.processEvents()
        assert header.mapTo(viewport, QPoint()).y() == y
        assert page.selected_key == "run:32"
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        assert library.shutdown(3)


@pytest.mark.parametrize("external", [False, True])
def test_archive_clock_is_only_omitted_inside_a_timeline_card(qt_application, tmp_path, external):
    source = RunLibrary(tmp_path / "runs.json")
    start = datetime(2026, 12, 20, 10, 29).timestamp()
    source.record_run(RunRecord(
        "saved", "performance", "com.example", start, start + 60, "succeeded",
        {"frequency": 5}, message="采集结束",
    ))
    library = RunLibraryController(source)
    page = TaskCenterPage(run_library=library, external_details=external)
    page.enable_full_results()
    try:
        wait_until(qt_application, lambda: "run:saved" in page.table.record_keys)
        assert page.select_entry("run:saved")
        row = page.table.rows["run:saved"]
        assert row.time.text() == "10:30:00"
        summary = page.run_results.summary_edit.toPlainText()
        assert "耗时 00:01:00" in summary and "采集结束" in summary
        for stamp in ("10:29:00", "10:30:00"):
            assert (stamp in summary) is external
            if not external:
                assert stamp in row.time.toolTip()
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        assert library.shutdown(3)


def test_short_archive_content_shrinks_and_long_parameters_still_scroll(qt_application, tmp_path):
    source = RunLibrary(tmp_path / "runs.json")
    short = RunRecord("short", "performance", "com.example", 1, 61, "succeeded", {"frequency": 5})
    source.record_run(short)
    source.record_run(replace(
        short, run_id="long", message="说明\n" * 12, parameters={"samples": list(range(40))},
    ))
    library = RunLibraryController(source)
    page = TaskCenterPage(run_library=library)
    page.enable_full_results()
    page.resize(800, 620)
    page.show()
    try:
        wait_until(qt_application, lambda: len(page.table.record_keys) == 2)
        editors = (page.run_results.summary_edit, page.run_results.parameters_edit)
        assert page.select_entry("run:long")
        wait_for_stable_geometry(qt_application, editors)
        heights = [editor.height() for editor in editors]
        assert all(editor.verticalScrollBar().maximum() > 0 for editor in editors)
        assert page.select_entry("run:short")
        wait_for_stable_geometry(qt_application, editors)
        for editor, maximum in zip(editors, heights, strict=True):
            assert editor.height() < maximum
            assert editor.verticalScrollBar().maximum() == 0
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        assert library.shutdown(3)


def test_date_groups_survive_live_insertion_and_preserve_reading_position(timeline, qt_application):
    page, _, _, clock = timeline
    now = clock()
    for i in range(7):
        page.present_action_result(_result(str(i), now - 86400 - i))
    page.present_action_result(_result("today", now))
    assert page.select_request("4")
    table = page.table
    row = table.rows["action:4"]
    viewport = table.view.viewport()
    wait_for_stable_geometry(qt_application, (row, viewport, page.detail))
    top = row.header.mapTo(viewport, QPoint()).y()
    assert 0 <= top < viewport.height()
    page.present_action_result(_result("new", now + 15))
    wait_for_stable_geometry(qt_application, (row, viewport, page.detail))
    headings = [table.rows[key].date_label.text() for key in table.record_keys
                if table.rows[key].date_label.isVisible()]
    assert headings == ["今天", "昨天"]
    assert row.header.mapTo(viewport, QPoint()).y() == top
    assert row.detail_host.isAncestorOf(page.detail)
    page.close_detail()
    assert table.record_keys[:2] == ("action:new", "action:today")
    assert table.rows["action:new"].time.text() == "10:30:15"
    page.search_edit.setText("2026-12-19")
    assert len(table.rows) == 7
    assert table.rows["action:0"].date_label.isVisible()


def test_filtered_card_restores_current_session_and_releases_evicted_row(timeline, qt_application):
    page, _, _, clock = timeline
    session = SessionTaskSnapshot("one", "first", "logcat", "running", True, True, ("示例",))
    page.set_session_snapshots((session,))
    page.present_action_result(_result("apk", clock() - 1))
    key = "session:one"
    row = page.table.rows[key]
    assert page.select_entry(key)
    activate_test_window(page.window())
    page.search_edit.setFocus()
    page.search_edit.setText("安装")
    assert page.table.record_keys == ("action:apk",)
    assert not page.selected_key and page.detail.isHidden()
    page.set_session_snapshots((replace(session, revision="second", target_labels=("另一台",)),))
    page.search_edit.clear()
    assert page.search_edit.hasFocus()
    assert page.table.rows[key] is row
    assert row.isVisible() and "另一台" in row.accessibleName()
    row.title.setFocus()
    QTest.keyClick(row.title, Qt.Key.Key_Tab)
    assert row.cancel.hasFocus()
    stops = Mock()
    page.session_stop_requested.connect(stops)
    row.cancel.click()
    stops.assert_called_once_with("one", "second")

    page.search_edit.setText("安装")
    page.set_session_snapshots(())
    wait_until(qt_application, lambda: not isValid(row))
    page.search_edit.clear()
    assert page.table.record_keys == ("action:apk",)


def test_filtering_revokes_pending_card_click_and_hidden_stop(timeline, qt_application):
    page, _, _, _ = timeline
    session = SessionTaskSnapshot("one", "first", "logcat", "running", True, True, ("示例",))
    page.set_session_snapshots((session,))
    row = page.table.rows["session:one"]
    wait_for_stable_geometry(qt_application, (row, row.header))
    point = row.header.mapTo(row, row.header.rect().center())
    stops = Mock()
    page.session_stop_requested.connect(stops)
    QTest.mousePress(row, Qt.MouseButton.LeftButton, pos=point)
    page.search_edit.setText("无匹配")
    assert row.isHidden()
    row.cancel.click()
    page.search_edit.clear()
    QTest.mouseRelease(row, Qt.MouseButton.LeftButton, pos=point)
    stops.assert_not_called()
    assert not page.selected_key

    # 辅助功能触发的按压由 Qt 定时完成，不能在快速恢复后打开已筛掉的卡片。
    row.title.animateClick()
    page.search_edit.setText("无匹配")
    page.search_edit.clear()
    QTest.qWait(150)
    assert not page.selected_key and not row.title.isChecked()


def test_session_time_changes_only_on_revision_or_release(timeline, qt_application):
    page, feedback, _, clock = timeline
    session = SessionTaskSnapshot(
        "screen", "first", "remote", "running", True, True, ("示例",), detail="已连接",
    )
    page.set_session_snapshots((session,))
    key = "session:screen"
    page.select_entry(key)
    wait_for_stable_geometry(qt_application, (page.detail, page.operation_output))
    assert page.operation_output.isVisible()
    assert page.operation_output.height() < 3 * page.operation_output.fontMetrics().lineSpacing()
    clock.return_value += 90
    page.refresh()
    assert page.detail_row(key).time_text == "10:30:00"
    assert "屏幕镜像 · 运行中" in feedback.navigation_button.toolTip()
    assert not feedback.navigation_button._animation_timer.isActive()
    page.set_session_snapshots((replace(session, state="cancelled", resource_owned=False),))
    assert page.detail_row(key).time_text == "10:31:30"
    clock.return_value += 60
    page.set_session_snapshots((replace(session, revision="second"),))
    assert page.detail_row(key).time_text == "10:32:30"


def test_batch_prefers_failure_after_incremental_results_and_keeps_manual_choice(
    timeline, qt_application,
):
    page, _, _, clock = timeline
    ok = ActionItem("a", "one", "设备一", "succeeded", "已安装")
    failed = ActionItem("b", "two", "设备二", "failed", "空间不足")
    result = replace(_result("batch", clock(), "partial"), targets=("one", "two"),
                     items=(ok, failed), target_labels=("设备一", "设备二"))
    page.present_action_result(replace(result, state="running", items=(ok,), finished_at=None))
    page.present_action_result(result)
    reader = page.action_results
    page.table.rows["action:batch"].title.click()
    assert reader.targets.currentData() == "b"
    assert reader.output.toPlainText() == "空间不足"
    wait_for_stable_geometry(qt_application, (page.detail, reader))
    assert reader.targets.isHidden()
    cards = reader.device_results
    assert cards is not None and cards.isVisible()
    failure, success = cards.buttons
    assert failure.isChecked() and "空间不足" in failure.accessibleDescription()
    assert "设备一" in success.accessibleName()
    assert failure.y() == success.y() and failure.x() < success.x()
    QTest.mouseClick(success, Qt.MouseButton.LeftButton)
    page.present_action_result(replace(result, message="已结束"))
    assert reader.targets.currentData() == "a"
    assert reader.output.toPlainText() == "已安装"
    assert success.isChecked() and not failure.isChecked()
    page.resize(365, 500)
    wait_for_stable_geometry(qt_application, (page.detail, reader, cards))
    assert success.y() >= failure.y() + failure.height()
    assert failure.height() >= 2 * failure.fontMetrics().height()
    assert success.fontMetrics().height() < success.height() < failure.height()
    assert page.table.view.horizontalScrollBar().maximum() == 0


def test_card_find_is_on_demand_and_does_not_filter_tasks(timeline, qt_application):
    page, _, _, clock = timeline
    page.present_action_result(_result("other", clock()))
    result = replace(_result("shell", clock()), message="one two one")
    page.present_action_result(result)
    assert page.select_request("shell")
    activate_test_window(page.window())
    reader = page.action_results
    wait_for_stable_geometry(qt_application, (page.detail, reader))
    assert reader.search.isHidden()
    assert reader.output_heading.text() == "执行输出"
    assert reader.output_heading.isVisible() and reader.find_button.isVisible()
    assert "1.0" in page.detail_meta.text()
    QTest.mouseClick(reader.find_button, Qt.MouseButton.LeftButton)
    qt_application.processEvents()
    assert reader.search.hasFocus()
    reader.search.setText("one")
    for start in (0, 8, 0):
        QTest.keyClick(reader.search, Qt.Key.Key_Return)
        assert reader.output.textCursor().selectionStart() == start
        assert reader.output.textCursor().selectedText() == "one"
    assert len(page.table.rows) == 2 and not page.search_edit.text()
    # 窗口切换焦点期间到达输入框的回车也只能查找，不能再触发外层卡片开关。
    page.search_edit.setFocus()
    qt_application.processEvents()
    QTest.keyClick(reader.search, Qt.Key.Key_Return)
    assert page.selected_key == "action:shell"
    assert reader.output.textCursor().selectionStart() == 8
    reader.search.setFocus()
    QTest.keyClick(reader.search, Qt.Key.Key_Escape)
    assert reader.search.isHidden() and reader.find_button.hasFocus()
    assert page.selected_key == "action:shell"
    QTest.mouseClick(reader.find_button, Qt.MouseButton.LeftButton)
    reader.search.setText("two")
    assert page.select_request("other")
    assert reader.search.isHidden() and not reader.search.text()
    assert reader.output.toPlainText() == "示例结果"


def test_card_source_link_follows_original_request(timeline, qt_application):
    page, feedback, _, clock = timeline
    page.present_action_result(_result("install", clock()))
    assert page.select_request("install")
    wait_for_stable_geometry(qt_application, (page.detail, page.session_source))
    assert page.session_source.isVisible()
    assert "应用与诊断" in page.session_source.text()
    assert page.session_source.y() >= page.action_results.geometry().bottom()
    QTest.mouseClick(page.session_source, Qt.MouseButton.LeftButton)
    feedback._open_source.assert_called_once_with("apps.packages")


def test_screenshot_caption_omits_device_prefix_but_keeps_artifact(timeline):
    page, _, _, clock = timeline
    path = "/example/demo_device_20261220_100005_2.png"
    item = ActionItem("job", "demo-device", "示例设备", "succeeded", artifacts=(path,))
    page.present_action_result(replace(
        _result("shot", clock()), spec=ActionSpec("take_screenshot", "apps.media", "截图"),
        targets=(item.target,), target_labels=(item.label,), items=(item,),
    ))
    assert page.select_request("shot")
    summary = page.table.rows["action:shot"].target.accessibleName()
    assert summary == "示例设备 · 20261220_100005_2.png"
    assert page.action_results.artifacts.currentText() == "20261220_100005_2.png"
    assert page.action_results.artifacts.currentData() == path


def test_card_preview_only_reads_the_visible_screenshot_and_ignores_old_images(
    qt_application, tmp_path,
):
    library = RunLibraryController(RunLibrary(tmp_path / "test.json"))
    page = TaskCenterPage(run_library=library)
    page.enable_full_results()
    page.resize(800, 610)
    page.show()
    try:
        path = str(tmp_path / "capture.png")
        image = QImage(640, 960, QImage.Format.Format_RGB32)
        image.fill(Qt.GlobalColor.cyan)
        assert image.save(path)
        item = ActionItem("job", "a", "示例", "succeeded", artifacts=(path,))
        shot = replace(
            _result("shot", 1), spec=ActionSpec("take_screenshot", "apps.media", "截图"),
            targets=("a",), items=(item,),
        )
        ready = []
        library.screenshot_ready.connect(ready.append)
        page.present_action_result(shot)
        page.present_action_result(_result("other", 2))
        qt_application.processEvents()
        assert not ready
        assert page.select_request("shot")
        preview = page.action_results.screenshot
        wait_until(qt_application, lambda: preview.isVisible() and bool(ready))
        assert "640 × 960" in preview.accessibleName()
        assert preview.image.pixmap().height() <= 192
        assert not page.action_results.artifacts.isVisible()
        assert not page.action_results.output.isVisible()
        assert page.action_results.open_button.isVisible()
        assert page.select_request("other")
        assert preview.isHidden()
        assert page.action_results.output.isVisible()
        missing = replace(item, artifacts=(str(tmp_path / "missing.png"),))
        page.present_action_result(replace(shot, request_id="lost", items=(missing,)))
        assert page.select_request("lost")
        library.screenshot_ready.emit(ready[0])
        qt_application.processEvents()
        assert preview.isHidden()
        assert page.action_results.open_button.isVisible()
    finally:
        page.shutdown()
        page.close()
        page.deleteLater()
        assert library.shutdown(3)


def test_find_in_normal_output_keeps_surrounding_text(timeline, qt_application):
    page, _, _, clock = timeline
    message = "start\n" + "value\n" * 500 + "end"
    page.present_action_result(replace(_result("log", clock()), message=message))
    assert page.select_request("log")
    reader = page.action_results
    wait_for_stable_geometry(qt_application, (page.detail, reader))
    QTest.mouseClick(reader.find_button, Qt.MouseButton.LeftButton)
    reader.search.setText("end")
    QTest.keyClick(reader.search, Qt.Key.Key_Return)
    assert reader.output.textCursor().selectedText() == "end"
    assert reader.output.toPlainText() == message


def test_notice_does_not_take_focus_or_select_and_only_latest_links_to_card(
    timeline, qt_application,
):
    page, feedback, show, clock = timeline
    page.hide()
    page.search_edit.setText("找不到的任务")
    for i, state in enumerate(("running", "succeeded", "cancelled", "warning", "failed", "failed")):
        result = _result(str(i), clock() + i, state)
        page.present_action_result(result)
        assert feedback.open_request(str(i), automatic=True) is (state == "failed")
    assert page.search_edit.text() == "找不到的任务"
    assert page.selected_key == ""
    assert page.navigation_snapshot().unread_count == 3
    assert not show.called
    assert len(page.window()._adblab_toast_stack.notices) == 1
    notice = feedback.notice
    assert notice and notice.action_button
    QTest.mouseClick(notice.action_button, Qt.MouseButton.LeftButton)
    qt_application.processEvents()
    show.assert_called_once_with()
    assert feedback.notice is None
    assert page.search_edit.text() == ""
    assert page.selected_key == "action:5"
    assert page.navigation_snapshot().unread_count == 2
    assert not feedback.open_request("5", automatic=True)
    page.action_results.output.selectAll()
    assert feedback.open_request("4", automatic=True)
    assert page.selected_key == "action:5"
    assert page.action_results.output.textCursor().selectedText() == "示例结果"
    feedback.dismiss()
    assert feedback.notice is None and page.selected_key == "action:5"
    feedback.shutdown()
    assert not feedback.open_request("4")


def test_opening_card_directly_dismisses_only_its_own_notice(timeline):
    page, feedback, _, clock = timeline
    page.present_action_result(_result("failed", clock(), "failed"))
    page.present_action_result(_result("ok", clock()))
    assert feedback.open_request("failed", automatic=True)
    page.table.rows["action:ok"].title.click()
    assert feedback.notice is not None
    page.table.rows["action:failed"].title.click()
    assert feedback.notice is None


def test_last_card_click_reveals_result_and_escape_returns_focus(timeline, qt_application):
    page, _, _, clock = timeline
    for i in range(12):
        page.present_action_result(_result(str(i), clock() - i))
    table = page.table
    activate_test_window(page.window())
    bar = table.view.verticalScrollBar()
    viewport = table.view.viewport()
    wait_for_stable_geometry(qt_application, (table.content, viewport))
    bar.setValue(bar.maximum())
    row = table.rows["action:11"]
    assert_contained(row.header, viewport)
    QTest.mouseClick(row.title, Qt.MouseButton.LeftButton)
    wait_until(qt_application, lambda: table.expanded_key == "action:11")
    wait_for_stable_geometry(qt_application, (row, page.detail))
    assert_contained(row.header, viewport)
    assert_contained(page.action_results.output, viewport)
    page.action_results.find_button.setFocus()
    qt_application.processEvents()
    QTest.keyClick(page.action_results.find_button, Qt.Key.Key_Escape)
    assert page.selected_key == ""
    assert row.title.hasFocus()


def test_short_search_results_keep_timeline_handle_draggable(timeline, qt_application, monkeypatch):
    """搜索统计换行后仍能命中时间线滑块，极短窗口的外层滚动条不能盖住它。"""
    page, _, _, clock = timeline
    settings = {"ui_font_size": 22, "font_family": "Arial"}
    monkeypatch.setattr(AppSettings, "instance", classmethod(lambda _cls: settings))
    BaseStyles.reload_from_settings()
    page.resize(480, 510)
    for i in range(12):
        page.present_action_result(_result(str(i), clock() - i))
    page.search_edit.setText("安装")
    view = page.table.view
    track = view.delegate.vScrollBar
    outer = page._scroll.delegate.vScrollBar
    wait_for_stable_geometry(qt_application, (page, page.count_label, view, track))
    assert page.count_label.isVisible() and track.isVisible()
    # 以实际字体下的页头和统计高度为准，模拟显示缩放后只剩很少可用高度的工作区。
    fixed_height = page.height() - view.height()
    for room in (130, 60, 240):
        page.resize(page.width(), fixed_height + room)
        wait_for_stable_geometry(qt_application, (page, page.table, view, track, outer))
        assert track.isVisible()
        if room >= 130:
            assert not outer.isVisible()
            assert 0 <= page.rect().right() - mapped_rect(track, page).right() <= 2
        else:
            assert outer.isVisible()
            assert not mapped_rect(outer, page).intersects(mapped_rect(track, page))
        card = page.table.rows["action:0"].card
        assert mapped_rect(card, page).right() == mapped_rect(page.search_edit, page).right()
        point = track.handle.rect().center()
        assert page.childAt(track.handle.mapTo(page, point)) is track.handle
        end = point + QPoint(0, 18)
        QTest.mousePress(track.handle, Qt.MouseButton.LeftButton, pos=point)
        QTest.mouseMove(track.handle, end)
        QTest.mouseRelease(track.handle, Qt.MouseButton.LeftButton, pos=end)
        assert view.verticalScrollBar().value() > 0
        view.verticalScrollBar().setValue(0)
