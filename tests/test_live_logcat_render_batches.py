"""Logcat 大批绘制让出事件循环，并保持过滤、保留及阅读语义。"""

import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PySide6.QtCore import Qt, QThread, QTimer
from PySide6.QtGui import QAccessible, QTextCursor
from PySide6.QtTest import QTest

from gui.dialogs.live_logcat import CurrentPackageWorker, LiveLogcatPage, LogcatBatch, LogcatWorker
from gui.dialogs.live_logcat_worker import LogcatTermination, LogcatTerminationKind
from gui.features.logcat.window import LogWindow
from tests.test_phase2_live_logcat_gate import (
    FakeQtTaskSupervisor,
    hold_logcat_worker,
    start_confirmed_logcat,
)
from tests.ui_geometry_helpers import wait_for_stable_geometry, wait_until

pytestmark = pytest.mark.ui


@pytest.fixture
def page(qt_application):
    page = LiveLogcatPage(device_ip="synthetic", task_supervisor=FakeQtTaskSupervisor())
    page.resize(760, 540)
    page.activate()
    qt_application.processEvents()
    yield page
    if page.worker is not None:
        page.worker._finished_event.set()
        page._on_worker_finished(page.worker)
    from shiboken6 import isValid
    if isValid(page):
        page.close()


def _feed(page, count, *, prefix="record", level="I", width=225):
    lines = [f"{prefix} {index:05d} " + "x" * width for index in range(count)]
    for line in lines:
        page._on_line(line, level)
    return lines


def _finish(page, app):
    wait_until(app, lambda: not page._line_flush_timer.isActive())


@pytest.mark.parametrize("wrapped", [False, True])
def test_grade_formatting_follows_the_viewport_without_preparing_hidden_rows(
    page, qt_application, wrapped,
):
    """筛选后只为可见块设置等级色，跳页和换主题时须在绘制前更新完整 UTF-16 范围。"""
    page.show()
    if wrapped:
        page.wrap_action.trigger()
    stream = page._stream_controller
    stream._append_lines([
        (f"12-30 11:22:33.444 42 43 {level} Log: 🔋{n} " + "汉字 " * 45, level, 42)
        for n in range(2400) for level in ("I", "E")
    ])
    _finish(page, qt_application)
    page.level_combo.setCurrentIndex(page.level_combo.findData("E"))
    _finish(page, qt_application)
    output = page.output
    document = output.document()
    assert document.blockCount() == 2400
    page.highlighter.set_theme({"E": "#dc3050"})
    output.viewport().grab()
    # 挑选距离首尾和首批边界都较远、尚未访问的行。
    target = document.findBlockByNumber(1331)
    assert not target.layout().formats()
    cursor = QTextCursor(target)
    cursor.movePosition(QTextCursor.MoveOperation.Right, QTextCursor.MoveMode.KeepAnchor, 8)
    output.setTextCursor(cursor)
    output.ensureCursorVisible()
    output.viewport().grab()
    painted, = target.layout().formats()
    assert painted.length == target.length() - 1
    assert painted.format.foreground().color().name() == "#dc3050"
    page.highlighter.set_theme({"E": "#fa4455"})
    output.viewport().grab()
    assert target.layout().formats()[0].format.foreground().color().name() == "#fa4455"
    assert output.textCursor().selectedText() == target.text()[:8]
    assert stream.visible_lines()[1331] == target.text()


def _watch_store(page, monkeypatch, method, record):
    """在真实原生对象提交后观察批次，不用 Python 模拟计数、排序或筛选。"""
    cls = type(page.entries)
    run = getattr(cls, method)

    def observed(store, *args):
        result = run(store, *args)
        if store is page.entries:
            record(args, result)
        return result

    monkeypatch.setattr(cls, method, observed)


def _spans(text, query):
    from core.native_backend import native_backend

    store = native_backend().log_store(1)
    store.append([(text, "I", 0)], ())
    store.set_query(query)
    store.index_block(1, 1)
    for i in range(store.total()):
        yield store.span(0, i)


def _query_in_first_slice(page, text, monkeypatch):
    """固定首片预算，命中和光标必须在输入返回时就绪。跨片续算另行验证。"""
    with monkeypatch.context() as clock:
        clock.setattr("gui.features.logcat.search.perf_counter", lambda: 1.0)
        page.keyword_input.setText(text)
    assert not page.search.indexing


def test_first_visible_batch_renders_next_turn_then_coalesces_until_clear(page, qt_application):
    worker = LogcatWorker("synthetic")
    page.worker = worker
    page._on_lines(worker, LogcatBatch((("first", "I", 8),)))
    assert not page.output.toPlainText()
    timer = page._line_flush_timer
    assert timer.isActive() and timer.interval() == 0
    wait_until(qt_application, lambda: page.output.toPlainText() == "first")
    page._on_lines(worker, LogcatBatch((("second", "I", 8),)))
    assert timer.isActive() and timer.interval() > 0
    for _ in range(3):
        page._on_lines(worker, LogcatBatch((("more", "I", 8),) * 100))
    assert timer.isActive() and timer.interval() == 0
    page.clear_action.trigger()
    page._on_lines(worker, LogcatBatch((("new", "I", 8),)))
    assert timer.isActive() and timer.interval() == 0
    wait_until(qt_application, lambda: page.output.toPlainText() == "new")


@pytest.mark.parametrize("hidden", [False, True])
def test_termination_flushes_only_current_visible_tail(page, qt_application, hidden):
    worker = page.worker = LogcatWorker("synthetic")
    page._on_lines(worker, LogcatBatch((("first", "I", 8),)))
    _finish(page, qt_application)
    page._on_lines(worker, LogcatBatch((("last", "I", 8),)))
    timer = page._line_flush_timer
    stopped = LogcatTermination(LogcatTerminationKind.CANCELLED)
    page._on_worker_terminated(LogcatWorker("previous"), stopped)
    assert timer.isActive() and timer.interval() > 0
    if hidden:
        page.deactivate()
    page._on_worker_terminated(worker, stopped)
    if hidden:
        assert not timer.isActive()
        page.activate()
    assert timer.isActive() and timer.interval() == 0
    assert page.output.toPlainText() == "first"
    _finish(page, qt_application)
    assert page.output.toPlainText() == "first\nlast"


def test_level_is_read_once_per_change_and_eviction_updates_export(page, monkeypatch):
    controller = page._stream_controller
    controller.resize_buffer(3)
    worker = LogcatWorker("synthetic")
    page.worker = worker
    page.deactivate()
    page.keyword_input.setText("target")
    levels = []

    minimum = controller._min_level

    def read_level():
        levels.append(minimum())
        return levels[-1]

    with monkeypatch.context() as patch:
        patch.setattr(controller, "_min_level", read_level)
        page.level_combo.setCurrentIndex(page.level_combo.findData("W"))
        page._on_lines(worker, LogcatBatch((("target", "E", 2), ("target", "I", 2))))
        assert controller.visible_lines() == ("target",)
        assert page.export_action.isEnabled()
        page._on_lines(worker, LogcatBatch((("other", "W", 3), ("other", "W", 3))))
        assert not controller.visible_lines() and not page.export_action.isEnabled()
        assert page.clear_action.isEnabled() and len(page.entries) == 3
        assert page.entries[-2] == page.entries[-1]
        assert page.entries.visible_id(0) != page.entries.visible_id(1)
        assert levels == [3]


def test_hidden_keyword_batch_counts_only_retained_matches(page, qt_application, monkeypatch):
    """每批混入低级别日志，轮换三次后仍按原字符定位，并在回执前更新导出。"""
    calls, acknowledgements = [], []
    stream = page._stream_controller
    page.level_combo.setCurrentIndex(page.level_combo.findData("W"))

    def accepted(_args, _result):
        store = page.entries
        calls.append(tuple(row[0] for rid, row, _ in store.records(0, len(store))
                           if store.position(rid) is not None))

    _watch_store(page, monkeypatch, "append", accepted)
    stream.resize_buffer(100)
    worker = page.worker = LogcatWorker("synthetic")
    monkeypatch.setattr(
        worker, "acknowledge_batch",
        lambda: acknowledgements.append((page.search.total, stream.visible_lines())),
    )
    page.deactivate()
    page.keyword_input.setText("s")
    for turn in range(3):
        hits = (f"ß S {turn}", f"🔋s {turn}")
        visible = (*hits, *map(str, range(73)))
        lines = (("skip", "I", 1),) * 25 + tuple((t, "E", 2) for t in visible)
        page._on_lines(worker, LogcatBatch(lines))
        assert calls == [visible] and acknowledgements == [(3, hits)]
        assert page.export_action.isEnabled() and page.search.current == 1
        calls.clear()
        acknowledgements.clear()
    page.activate()
    _finish(page, qt_application)
    assert page.output.toPlainText().splitlines() == list(visible)
    page.search.next.trigger()
    assert page.output.textCursor().positionInBlock() == 2
    assert [s.cursor.selectedText() for s in page.output.extraSelections()] == ["ß", "S", "s"]


def test_hidden_keyword_unicode_and_single_lines_never_replay(page, monkeypatch):
    """所有批次只提交一次。小批不等待，孤立代理项不丢失。"""
    calls = []
    _watch_store(page, monkeypatch, "append", lambda args, _: calls.append(len(args[0])))
    page.deactivate()
    page.keyword_input.setText("s")
    worker = page.worker = LogcatWorker("synthetic")
    batch = LogcatBatch((("ß\ud800", "I", 3),) * 100)
    page._on_lines(worker, batch)
    page._on_lines(worker, batch)
    page._on_lines(worker, LogcatBatch((("s s", "I", 1),)))
    assert page.search.total == 202 and calls == [100, 100, 1]
    assert page._stream_controller.visible_lines() == ("ß\ud800",) * 200 + ("s s",)
    page._on_lines(worker, batch)
    assert page.search.total == 302 and calls == [100, 100, 1, 100]
    page._clear()
    assert not page.search.total and not page.export_action.isEnabled()


def test_embedded_logcat_first_paint_uses_final_filter_rows(page, qt_application):
    """首次拿到宿主宽度就布局，不能让下一轮定时器把输入框和正文挪到另一行。"""
    page.set_workspace_embedded(True)
    widgets = (page._controls, page.pkg_input, page.keyword_input, page.actions, page.output)
    for width in (420, 1080, 422):
        page.resize(width, 640)
        page.grab()
        first = [widget.geometry() for widget in widgets]
        wait_for_stable_geometry(qt_application, widgets)
        assert [widget.geometry() for widget in widgets] == first
        app_rect = page.pkg_input.geometry()
        same_row = app_rect.top() <= page.keyword_input.geometry().center().y() <= app_rect.bottom()
        assert same_row == (width == 1080)


def test_wide_logcat_resize_reuses_command_widths(page, qt_application, monkeypatch):
    """同一行宽度足够时只让布局分配余量，不反复测量所有按钮。"""
    page.resize(1300, 640)
    page.show()
    wait_for_stable_geometry(qt_application, (page, page.actions))
    bar = page._command_bar
    measure = bar.suitableWidth
    calls = []

    def measured():
        calls.append(page.width())
        return measure()

    monkeypatch.setattr(bar, "suitableWidth", measured)
    for width in range(1299, 1200, -1):
        page.resize(width, 640)
    assert len(calls) <= 1
    page.resize(420, 640)
    page.grab()
    assert page.keyword_input.geometry().top() > page.pkg_input.geometry().bottom()


def test_large_query_coalesces_keystrokes_and_preserves_pending_order(
    page, qt_application, monkeypatch,
):
    """快速改词只保留最后的结果，查找中的回车、缩容和新到记录都按原文定位。"""
    page.set_logcat_max_lines(20000)
    page.deactivate()
    page._on_line("old S", "I")
    _feed(page, 13000, width=0)
    page._on_line("🔋 ß S", "I")
    field = page.keyword_input
    field.setText("record")
    assert not page.export_action.isEnabled()
    # 强制第一片结束后再换词，不能使用上一轮已统计的前缀。
    with monkeypatch.context() as patch:
        patch.setattr(page.search, "_SLICE_SECONDS", 0)
        page.search._index_batch()
    field.setText("s")
    assert not page.search.next.isEnabled()
    assert not page.output.extraSelections()
    QTest.keyClick(field, Qt.Key.Key_Return)
    page.set_logcat_max_lines(8000)
    page._on_line("中文 S", "I")
    assert page._stream_controller.visible_lines() == ("🔋 ß S", "中文 S")
    wait_until(qt_application, lambda: page.search.counter.text() == "2/3")
    assert page.export_action.isEnabled()
    assert page._stream_controller.visible_lines() == ("🔋 ß S", "中文 S")
    page.activate()
    _finish(page, qt_application)
    cursor = page.output.textCursor()
    assert (cursor.blockNumber(), cursor.positionInBlock()) == (7998, 5)
    assert [m.cursor.selectedText() for m in page.output.extraSelections()] == ["ß", "S", "S"]
    page.search.previous.trigger()
    assert page.output.textCursor().positionInBlock() == 3


def test_extending_sparse_log_query_rechecks_entire_rows_after_eviction(page, qt_application):
    """已绘制和待绘制行共用累计值，淘汰前缀后延长关键词不再等待整批重扫。"""
    page.set_logcat_max_lines(20000)
    stream, field, search = page._stream_controller, page.keyword_input, page.search
    stream._append_lines([("drop aa", "I", 1), ("🔋xaaab", "I", 1), ("AAB aab", "I", 1)])
    _finish(page, qt_application)
    page.deactivate()
    stream._append_lines([("record", "I", 1)] * 19997)
    field.setText("aa")
    wait_until(qt_application, lambda: not search.indexing)
    page._on_line("tail AAB", "I")
    assert page._pending_evicted_visible == 1
    field.setText("AaB")
    assert not search.indexing and page.export_action.isEnabled()
    assert (search.current, search.total) == (1, 4)
    assert stream.visible_lines() == ("🔋xaaab", "AAB aab", "tail AAB")
    # 第一行 aa 与 aab 的起点不同，表情在 Qt 中占两个字符单元。
    cursor = page.output.textCursor()
    assert (cursor.blockNumber(), cursor.positionInBlock()) == (1, 4)
    search.find_previous()
    assert (search.current, search._row) == (4, 19999)
    field.setText("aab!")
    field.setText("aab!!")
    assert not search.indexing and not page.export_action.isEnabled()
    page._on_line("future aab!!", "I")
    assert search.current == search.total == 1
    assert stream.visible_lines() == ("future aab!!",)


def test_extending_query_must_not_narrow_an_unfinished_index(page, qt_application, monkeypatch):
    """只搜索前几行时不能据此排除尚未到达的尾部命中。"""
    page.set_logcat_max_lines(20000)
    page.deactivate()
    page._stream_controller._append_lines([("other", "I", 1)] * 13000)
    page._on_line("Straße", "I")
    page.keyword_input.setText("s")
    monkeypatch.setattr(page.search, "_SLICE_SECONDS", 0)
    page.search._index_batch()
    assert page.search.indexing and not page.search.total
    page.keyword_input.setText("ss")
    wait_until(qt_application, lambda: not page.search.indexing)
    assert page.search.total == 1 and page.search.matching_lines() == ("Straße",)


@pytest.mark.parametrize("line", ["x" * 64 + "xy", "xy" + "." * 16383])
def test_extending_expensive_query_keeps_the_sliced_index(page, qt_application, line):
    page.set_logcat_max_lines(20000)
    page.deactivate()
    page._stream_controller._append_lines([("other", "I", 1)] * 13000)
    page._on_line(line, "I")
    page.keyword_input.setText("x")
    wait_until(qt_application, lambda: not page.search.indexing)
    page.keyword_input.setText("xy")
    assert page.search.indexing and not page.export_action.isEnabled()
    wait_until(qt_application, lambda: not page.search.indexing)
    assert page.search.total == 1 and page.search.matching_lines() == (line,)


def test_extending_at_the_same_cursor_replaces_the_old_highlight(page, qt_application):
    page._on_line("🔋xy", "I")
    _feed(page, 512, width=0)
    _finish(page, qt_application)
    for query in ("x", "xy"):
        page.keyword_input.setText(query)
        wait_until(qt_application, lambda: not page.search.indexing)
        assert page.search.total == 1 and page.output.textCursor().positionInBlock() == 2
        assert [m.cursor.selectedText() for m in page.output.extraSelections()] == [query]


def test_wide_search_limits_blocks_and_keeps_outliers_in_order(page, monkeypatch):
    """长行不反复拼满再对半拆分，遇到更宽的下一行仍严格限制实际字符数。"""
    page.deactivate()
    batches = []
    _watch_store(page, monkeypatch, "index_block", lambda _, result: batches.append(result[1]))
    rows = [f"line {i} ".ljust(300, "x") for i in range(1024)]
    rows[3] = rows[3][:-3] + "hit"
    rows[880] = "HIT" + "中" * 96000
    rows[989] = "hit END"
    isolated = ["x" * 96000] + ["a" * 60] * 511
    page._stream_controller._append_lines([(text, "I", 1) for text in isolated + rows])
    _query_in_first_slice(page, "hit", monkeypatch)
    assert batches[0] == sum(map(len, isolated))
    assert batches[1] > page.search._BLOCK_CHARS * 0.9
    assert max(batches) <= page.search._BLOCK_CHARS
    assert page.search.total == 3
    assert page.search.matching_lines() == (rows[3], rows[880], rows[989])
    page.search.find_next()
    assert page.search._row == len(isolated) + 880


def test_mixed_log_block_can_pause_at_fold_and_resume_without_duplicate_hits(
    page, qt_application, monkeypatch,
):
    """展开折叠字符刚好用完时间片时，保留同一批中尚未提交的普通行。"""
    page.set_logcat_max_lines(20000)
    page.deactivate()
    hits = ("→SS", "🔋 ß", "ss SS")
    for line in hits:
        page._on_line(line, "I")
    _feed(page, 13000, width=0)
    page.keyword_input.setText("ss")
    with monkeypatch.context() as patch:
        patch.setattr(page.search, "_SLICE_SECONDS", 0)
        patch.setattr(page.search, "_BLOCK_ROWS", 2)
        page.search._index_batch()
    assert page.search.indexing and page.search.total == 2
    page._on_line("尾部 ss", "I")
    QTest.keyClick(page.keyword_input, Qt.Key.Key_Return)
    wait_until(qt_application, lambda: page.search.counter.text() == "2/5")
    assert page._stream_controller.visible_lines() == (*hits, "尾部 ss")
    page.activate()
    _finish(page, qt_application)
    cursor = page.output.textCursor()
    assert (cursor.blockNumber(), cursor.positionInBlock()) == (1, 3)
    page.search.next.trigger()
    assert page.output.textCursor().blockNumber() == 2


def test_large_query_drops_old_package_tail_between_slices(page, qt_application, monkeypatch):
    """切应用时已绘制历史和新应用记录可命中，旧应用未绘制的整段必须撤回。"""
    page.set_logcat_max_lines(20000)
    start_confirmed_logcat(page, monkeypatch)
    page._clear()
    page._on_line("目标 previous", "I")
    page._flush_pending_lines()
    page.deactivate()
    _feed(page, 13000, prefix="目标 old", width=0)
    page.keyword_input.setText("目标")
    with monkeypatch.context() as patch:
        patch.setattr(page.search, "_SLICE_SECONDS", 0)
        page.search._index_batch()
        page.search._index_batch()
    assert not page.search.next.isEnabled()
    assert not page.export_action.isEnabled()
    assert not page.output.extraSelections()
    page._apply_package_filter("com.example.new")
    page._on_line("目标 new", "I")
    wait_until(qt_application, lambda: page.search.counter.text() == "1/2")
    assert page._stream_controller.visible_lines() == ("目标 previous", "目标 new")
    page.activate()
    _finish(page, qt_application)
    assert page.output.toPlainText().splitlines() == ["目标 previous", "目标 new"]
    assert [m.cursor.selectedText() for m in page.output.extraSelections()] == ["目标", "目标"]


def test_large_query_close_cancels_unfinished_work(page, qt_application):
    page.set_logcat_max_lines(20000)
    page.deactivate()
    _feed(page, 13000, width=0)
    page.keyword_input.setText("record")
    assert page.search.indexing
    page.close()
    assert not page.search.indexing
    qt_application.processEvents()


def test_large_query_resets_on_filter_change_and_clear(page, qt_application):
    """筛选重建时撤销旧搜索，保留仍在新范围内的第二次命中，清空后无晚到结果。"""
    page.set_logcat_max_lines(20000)
    page.deactivate()
    page._on_line("目标", "I")
    page._on_line("目标 目标", "W")
    _feed(page, 13000, level="W", width=0)
    page.keyword_input.setText("目标")
    wait_until(qt_application, lambda: page.search.counter.text() == "1/3")
    page.search.previous.trigger()
    assert page.search.counter.text() == "3/3"
    page.level_combo.setCurrentIndex(page.level_combo.findData("W"))
    assert not page.export_action.isEnabled()
    page._on_line("目标 2", "W")
    page._on_line("目标 3", "I")
    wait_until(qt_application, lambda: page.search.counter.text() == "2/3")
    assert page._stream_controller.visible_lines() == ("目标 目标", "目标 2")
    page.keyword_input.setText("record")
    page._clear()
    page._on_line("new record", "W")
    page.activate()
    _finish(page, qt_application)
    assert page.search.counter.text() == "1/1"
    assert page._stream_controller.visible_lines() == ("new record",)


def test_keyword_navigates_occurrences_across_batches_and_resumes_follow(
    page, qt_application, monkeypatch,
):
    """同一行的多处命中独立定位，待显示批次最终定位，后续追加不抢阅读位置。"""
    for index in range(600):
        text = {51: "🔋 [Ab.] [ab.]", 422: "第 2 行 [AB.]"}.get(index, str(index))
        page._on_line(text, "I")
    page._flush_pending_lines()
    field = page.keyword_input
    _query_in_first_slice(page, " [ab.] ", monkeypatch)
    assert page.search.counter.text() == "1/3"
    assert not page.follow_action.isChecked()
    cursor = page.output.textCursor()
    assert (cursor.blockNumber(), cursor.positionInBlock()) == (51, 3)
    assert [s.cursor.selectedText() for s in page.output.extraSelections()] == ["[Ab.]", "[ab.]"]
    QTest.keyClick(field, Qt.Key.Key_Return)
    assert page.output.textCursor().positionInBlock() == 9
    page.search.next.trigger()
    _finish(page, qt_application)
    assert page.output.textCursor().blockNumber() == 422
    assert page.output.viewport().rect().intersects(page.output.cursorRect())
    page.search.next.trigger()
    assert page.search.counter.text() == "1/3"
    QTest.keyClick(field, Qt.Key.Key_Return, Qt.KeyboardModifier.ShiftModifier)
    page._on_line("another [AB.]", "I")
    page._flush_pending_lines()
    assert page.search.counter.text() == "3/4"
    assert page.output.textCursor().blockNumber() == 422
    assert len(page._stream_controller.visible_lines()) == 3
    QTest.keyClick(field, Qt.Key.Key_Escape)
    assert not field.text() and not page.output.extraSelections()
    assert page.follow_action.isChecked()


def test_first_live_hit_does_not_scroll_past_the_match(page, qt_application):
    """首批直接定位已有关键词，不能先滚到底部再折返。清空后仍跟随最新记录。"""
    page.show()
    qt_application.processEvents()
    page.keyword_input.setText("target")
    vertical = page.output.verticalScrollBar()
    positions = []
    vertical.valueChanged.connect(positions.append)
    page._on_line("first target", "I")
    _feed(page, 99, width=80)
    page._flush_pending_lines()
    qt_application.processEvents()
    assert page.search.current == page.search.total == 1
    assert page.output.textCursor().blockNumber() == 0
    assert not page.follow_action.isChecked()
    assert vertical.maximum() > 0 and vertical.value() == 0
    assert not any(positions)
    page.keyword_input.clear()
    assert page.follow_action.isChecked()
    assert vertical.value() == vertical.maximum()


@pytest.mark.parametrize("resume", ["escape", "follow"])
def test_resuming_after_long_line_search_restores_horizontal_position(page, qt_application, resume):
    """定位到长行末尾后，恢复跟随不能把后续短日志留在视口左侧。"""
    page._on_line("x" * 3000 + "target", "I")
    _feed(page, 150, width=0)
    page._flush_pending_lines()
    horizontal = page.output.horizontalScrollBar()
    vertical = page.output.verticalScrollBar()
    assert horizontal.value() == 0
    page.keyword_input.setText("target")
    assert horizontal.value() > 0
    if resume == "escape":
        QTest.keyClick(page.keyword_input, Qt.Key.Key_Escape)
    else:
        page.follow_action.trigger()
        assert page.keyword_input.text() == "target"
    qt_application.processEvents()
    assert page.follow_action.isChecked()
    assert vertical.value() == vertical.maximum()
    assert horizontal.value() == 0


def test_manual_horizontal_scroll_cancels_search_follow_restore(page):
    _feed(page, 150)
    page._flush_pending_lines()
    page.keyword_input.setText("record")
    output = page.output
    output.horizontalScrollBar().setValue(120)
    assert output.horizontalScrollBar().value() == 120
    top = output.firstVisibleBlock().text()
    page.keyword_input.clear()
    assert not page.follow_action.isChecked()
    assert output.firstVisibleBlock().text() == top
    assert output.horizontalScrollBar().value() == 120


@pytest.mark.parametrize("reverse", [False, True])
def test_live_append_does_not_extend_selection_ending_at_document_tail(page, reverse):
    page._on_line("first message", "I")
    page._flush_pending_lines()
    cursor = page.output.textCursor()
    cursor.setPosition(13 if reverse else 6)
    cursor.setPosition(6 if reverse else 13, QTextCursor.MoveMode.KeepAnchor)
    page.output.setTextCursor(cursor)
    page._on_line("new message", "I")
    page._flush_pending_lines()
    selection = page.output.textCursor()
    assert page.output.toPlainText() == "first message\nnew message"
    assert selection.selectedText() == "message"
    assert (selection.position() < selection.anchor()) == reverse

def test_selection_takes_priority_over_first_future_match(page):
    _feed(page, 5, width=0)
    page._flush_pending_lines()
    page.keyword_input.setText("target")
    cursor = QTextCursor(page.output.document())
    cursor.select(QTextCursor.SelectionType.WordUnderCursor)
    page.output.setTextCursor(cursor)
    assert page.output.textCursor().selectedText() == "record"
    page._on_line("new target", "I")
    page._flush_pending_lines()
    assert page.search.counter.text() == "1/1"
    assert page.output.textCursor().selectedText() == "record"
    page.search.next.trigger()
    assert page.output.textCursor().block().text() == "new target"


def test_package_switch_keeps_current_match_when_discarding_pending_tail(page, monkeypatch):
    """旧应用撤回未绘制的批次时，不重定位仍保留的历史命中。"""
    start_confirmed_logcat(page, monkeypatch)
    page._clear()
    for i in range(240):
        page._on_line("target" if i in (5, 120, 225) else str(i), "I")
    page._flush_pending_lines()
    page.keyword_input.setText("target")
    page.search.next.trigger()
    assert page.output.textCursor().blockNumber() == 120
    top = page.output.firstVisibleBlock().text()
    page._on_line("old target", "I")
    page._apply_package_filter("com.example.new")
    assert page.search.counter.text() == "2/3"
    assert page.output.textCursor().blockNumber() == 120
    assert page.output.firstVisibleBlock().text() == top
    assert page._stream_controller.visible_lines() == ("target",) * 3


@pytest.mark.parametrize("steps,expected,next_row", [(3, "2/6", 1201), (5, "4/6", 1400)])
def test_changing_level_keeps_selected_text_and_current_occurrence(
    page, qt_application, steps, expected, next_row,
):
    """筛选改变命中编号时，保留原记录中的第二处命中和用户随后选中的正文。"""
    for i in range(1500):
        suffix = " target target" if i in (9, 11, 1201, 1400) else ""
        page._on_line(f"entry {i}{suffix}", "W" if i % 3 else "I")
    _finish(page, qt_application)
    page.keyword_input.setText("target")
    for _ in range(steps):
        page.search.next.trigger()
    assert page.search.counter.text() == f"{steps + 1}/8"
    cursor = QTextCursor(page.output.document().findBlockByNumber(704))
    cursor.movePosition(QTextCursor.MoveOperation.EndOfBlock)
    cursor.select(QTextCursor.SelectionType.WordUnderCursor)
    page.output.setTextCursor(cursor)
    page.output.verticalScrollBar().setValue(700)
    top = page.output.firstVisibleBlock().text()
    page.level_combo.setCurrentIndex(page.level_combo.findData("W"))
    _finish(page, qt_application)
    assert page.output.textCursor().selectedText() == "704"
    assert page.output.firstVisibleBlock().text() == top
    assert page.search.counter.text() == expected
    page.search.next.trigger()
    assert page.output.textCursor().block().text() == f"entry {next_row} target target"
    assert page.output.textCursor().positionInBlock() == len(f"entry {next_row} ")


@pytest.mark.parametrize("settled", [False, True])
def test_identical_ios_continuations_do_not_reuse_another_process_selection(
    qt_application, monkeypatch, settled,
):
    """两个 iOS 进程的同文续行仍是不同记录。切换后应回到第一处。"""
    page = LiveLogcatPage(device_ip="synthetic", ios_udid="a" * 40)
    try:
        page.activate()
        stream = page._stream_controller
        stream._apply_ios_process_filter("First")
        for sender in ("First", "Second"):
            stream._append_lines([("hit hit", "I", 0)] * 512, [sender] * 512)
        if settled:
            _finish(page, qt_application)
        _query_in_first_slice(page, "hit", monkeypatch)
        page.search.find_previous()
        assert page.search.current == 1024
        stream._apply_ios_process_filter("Second")
        wait_until(qt_application, lambda: not page.search.indexing)
        assert page.search.total == 1024 and page.search.current == 1
        assert page.search._row == page.search._occurrence == 0
    finally:
        page.close()


def test_filter_reuses_only_ordered_retained_rows_across_pending_and_rendered(
    page, qt_application, monkeypatch,
):
    """缩小范围可以沿用完整命中计数，恢复此前隐藏的记录时必须补算。"""
    from gui.features.logcat import search

    stream = page._stream_controller
    stream.resize_buffer(1000)
    stream._append_lines([("old hit", "I", 1)] * 150)
    _query_in_first_slice(page, "hit", monkeypatch)
    stream._append_lines([
        ("hit hit" if i in (4, 7, 902) else "record", "I" if i % 4 == 0 else "W", 1)
        for i in range(1000)
    ])
    page._flush_pending_lines()
    page.search.find_previous()
    assert page.search.current == page.search.total == 6
    assert page._rendered_count and page._pending_count
    calls = []

    _watch_store(page, monkeypatch, "index_block", lambda _, result: calls.append(result))
    with monkeypatch.context() as clock:
        clock.setattr(search, "perf_counter", lambda: 1.0)
        page.level_combo.setCurrentIndex(page.level_combo.findData("W"))
        assert calls and sum(r[2] for r in calls) == 0
        assert page.search.current == page.search.total == 4
        assert page.search._row == 676 and page.search._occurrence == 1
        calls.clear()
        page.level_combo.setCurrentIndex(0)
    _finish(page, qt_application)
    # 同关键词下恢复隐藏行也只重组累计数，不重扫正文。
    assert calls and sum(r[2] for r in calls) == 0
    assert page.search.current == page.search.total == 6
    assert page.search._row == 902 and page.search._occurrence == 1


@pytest.mark.parametrize("target,steps,expected", [(110, 5, 4), (500, 8, 5), (None, 10, 1)])
def test_level_change_indexes_in_batches_and_keeps_the_same_occurrence(
    page, qt_application, monkeypatch, target, steps, expected,
):
    """旧目标可能在首批、下一批或已被过滤。相同文本不能替代原记录。"""
    calls = []
    for i in range(1100):
        text = "hit hit" if i in (0, 10, 110, 500, 1099) else "record"
        if i == 480:
            text = "ß HIT"
        page._on_line(text, "I" if i in (0, 1099) else "W")
    _finish(page, qt_application)
    _query_in_first_slice(page, "hit", monkeypatch)
    for _ in range(steps):
        page.search.find_next()
    original = page.entries.visible_id(page.search._row)
    assert page.search._occurrence == 1
    _watch_store(page, monkeypatch, "index_block", lambda _, result: calls.append(result[0]))
    # 在含 ß 的原第 480 行结束第一片，制造和旧识别边界相同的抢占位置。
    monkeypatch.setattr(page.search, "_BLOCK_ROWS", 480)
    monkeypatch.setattr(page.search, "_IMMEDIATE_SECONDS", 0)
    page.level_combo.setCurrentIndex(page.level_combo.findData("W"))
    assert page.search.indexing and not page.export_action.isEnabled()
    assert calls == [480]
    # 未确认的行和新日志仍需参与同一轮计数。
    assert page.search.total == 5
    if target == 500:
        # 目标已预取但还没计数。淘汰原第 10 行时，它的两个命中不能算进新编号。
        page._stream_controller.resize_buffer(1000)
    page._on_line("new hit", "W")
    wait_until(qt_application, lambda: not page.search.indexing)
    _finish(page, qt_application)
    assert len(calls) >= 2 and page.search.total == (6 if target == 500 else 8)
    assert page.search.current == expected
    assert page.search._occurrence == int(target is not None)
    if target is not None:
        assert page.entries.visible_id(page.search._row) == original
    else:
        assert page.search._row == 9
    assert page.export_action.isEnabled()


def test_only_offscreen_append_can_reuse_the_same_highlights(page, qt_application, monkeypatch):
    page.show()
    page._stream_controller.resize_buffer(81)
    for text in ["target", "next target", *(str(i) for i in range(78))]:
        page._on_line(text, "I")
    _finish(page, qt_application)
    page.keyword_input.setText("target")
    qt_application.processEvents()
    assert page.search.counter.text() == "1/2"
    calls = []
    paint = page.output.setExtraSelections

    def track(marks):
        calls.append(len(marks))
        paint(marks)

    monkeypatch.setattr(page.output, "setExtraSelections", track)
    page._on_line("tail target", "I")
    page._flush_pending_lines()
    assert page.search.counter.text() == "1/3"
    assert not calls
    assert [m.cursor.selectedText() for m in page.output.extraSelections()] == ["target"] * 2

    # 头部淘汰时，当前项仍是第 0 块第 0 个命中，但底色需要移到新首行的第 5 列。
    page._on_line("another line", "I")
    page._flush_pending_lines()
    assert calls and page.search.counter.text() == "1/2"
    mark, = page.output.extraSelections()
    assert mark.cursor.selectionStart() == 5 and mark.format == page.search._active
    page.search.next.trigger()
    assert page.output.textCursor().positionInBlock() == 5
    assert page.output.textCursor().block().text() == "tail target"


def test_highlight_skips_indexed_misses_while_head_removal_is_pending(page, monkeypatch):
    """文档尚未删除的旧块不属于当前索引，不能把下一行的命中数套给它。"""
    page._stream_controller.resize_buffer(8)
    for i in range(8):
        page._on_line("target" if i in (1, 3) else str(i) * 640, "I")
    page._flush_pending_lines()
    page.keyword_input.setText("target")
    checked = []

    def track(args, _):
        texts = {rid: entry[0] for rid, entry, _ in page.entries.records(0, 8)}
        checked.extend(texts[page.entries.visible_id(window[0])] for window in args[0])

    _watch_store(page, monkeypatch, "highlights", track)
    page._on_line("new", "I")
    assert page._pending_evicted_visible == 1
    page.search._highlight()
    assert [mark.cursor.blockNumber() for mark in page.output.extraSelections()] == [1, 3]
    page._flush_pending_lines()
    page.search.next.trigger()
    assert page.output.textCursor().blockNumber() == 2
    assert [mark.cursor.blockNumber() for mark in page.output.extraSelections()] == [0, 2]
    assert checked and set(checked) == {"target"}


@pytest.mark.parametrize("hits", [1, 2, 32, 33, 300])
def test_long_line_matches_preserve_qt_positions_and_non_overlapping_ranges(hits):
    prefix = "文😀\ud800" * 200
    text = prefix + "😀ErrOr💡" * hits
    assert list(_spans(text, "error")) == [(802 + i * 9, 807 + i * 9) for i in range(hits)]
    assert list(_spans(prefix + "ßＳß", "s")) == [(800, 801), (802, 803)]
    assert list(_spans(prefix + "匹配🌙🌙", "🌙")) == [(802, 804), (804, 806)]


def test_expanded_fold_uses_complete_source_chars_then_resumes_at_utf16_positions():
    # 仅命中连字的末尾和 ß 的开头，也须完整选中两个原字符。
    text = "😀ﬃß" + "文" * 600 + "🌙Is"
    assert list(_spans(text, "is")) == [(2, 4), (606, 608)]
    assert list(_spans("ßßß🌙ss", "s")) == [(0, 1), (1, 2), (2, 3), (5, 6), (6, 7)]
    assert next(_spans("任意文本", ""), None) is None


def test_adjacent_highlights_paint_in_runs_but_move_one_match_at_a_time(page):
    text = "🔋 ßSSS sS"
    page._on_line(text, "I")
    page._flush_pending_lines()
    page.keyword_input.setText("s")

    def marks():
        return [
            (mark.cursor.selectedText(), mark.format == page.search._active)
            for mark in page.output.extraSelections()
        ]

    assert page.search.counter.text() == "1/6"
    assert marks() == [("ß", True), ("SSS", False), ("sS", False)]
    page.search.next.trigger()
    page.search.next.trigger()
    assert page.search.counter.text() == "3/6"
    assert page.output.textCursor().positionInBlock() == 5
    assert marks() == [("ßS", False), ("S", True), ("S", False), ("sS", False)]
    page.search.previous.trigger()
    assert page.output.textCursor().positionInBlock() == 4
    assert page._stream_controller.visible_lines() == (text,)


def test_logcat_search_counts_each_source_character_once(page):
    page._on_line("🔋 ß S", "I")
    page._flush_pending_lines()
    page.keyword_input.setText("s")
    assert page.search.counter.text() == "1/2"
    assert [s.cursor.selectedText() for s in page.output.extraSelections()] == ["ß", "S"]
    page.search.next.trigger()
    assert page.output.textCursor().positionInBlock() == 5
    page.keyword_input.setText("ss")
    assert page.search.counter.text() == "1/1"
    assert page.output.textCursor().positionInBlock() == 3


def test_search_prefix_isolates_oversized_rows_in_the_same_index(page, monkeypatch):
    batches = []
    _watch_store(page, monkeypatch, "index_block", lambda _, result: batches.append(result))
    monkeypatch.setattr(page.search, "_BLOCK_CHARS", 1024)
    rows = page.search._BLOCK_ROWS
    lines = ["中", "a" * 1025] + ["a"] * (rows - 2)
    page._stream_controller._append_lines([(line, "I", 1) for line in lines])
    _query_in_first_slice(page, "中", monkeypatch)
    assert batches == [(1, 1, 1), (1, 1025, 1), (rows - 2, rows - 2, rows - 2)]
    assert page.search.total == 1 and page.search._row == 0


@pytest.mark.parametrize("middle", ["第\0二 SS", "第二 ßS", "第二\ud800 SS", "第二 SS", "第二 ſS"])
def test_search_prefix_handles_special_rows_without_replaying_blocks(
    page, qt_application, monkeypatch, middle,
):
    batches = []
    _watch_store(page, monkeypatch, "index_block",
                 lambda _, result: batches.append((result, page.entries.total())))
    monkeypatch.setattr(page.search, "_IMMEDIATE_SECONDS", 0)
    monkeypatch.setattr(page.search, "_SLICE_SECONDS", 0)
    size = page.search._BLOCK_ROWS
    lines = ["日志"] * (size * 3)
    lines[0] = "第一 S s"
    lines[size] = middle
    lines[-1] = "末尾 S"
    stream = page._stream_controller
    stream._append_lines([(line, "I", 1) for line in lines])
    page.keyword_input.setText("s")
    assert page.search.indexing and page.search.total == 2
    page.search.find_next()
    wait_until(qt_application, lambda: not page.search.indexing)
    assert [total for _, total in batches] == [2, 4, 5]
    assert all(result[0] == result[2] == size for result, _ in batches)
    assert (page.search.total, page.search.current, page.search._occurrence) == (5, 2, 1)
    assert stream.visible_lines() == (lines[0], lines[size], lines[-1])
    page.keyword_input.setText("末尾")
    wait_until(qt_application, lambda: not page.search.indexing)
    assert [total for _, total in batches[3:]] == [0, 0, 1]
    assert all(result[0] == size for result, _ in batches[3:])
    assert page.search.total == 1 and page.search._row == len(lines) - 1


@pytest.mark.parametrize("result", [
    (0, 0, 0), (1,), (511, -1, 1), (512, 132000, 512), (512, 8, 513),
])
def test_invalid_index_progress_rejected_without_python_recount(page, monkeypatch, result):
    page._on_line("target", "W")
    page.entries.set_query("target")
    calls = Mock(return_value=result)
    monkeypatch.setattr(type(page.entries), "index_block", calls)
    with pytest.raises((ValueError, RuntimeError)):
        page.search._count_until(0)
    assert calls.call_count == 1
    assert page.entries.indexing() and page.entries.total() == 0


@pytest.mark.parametrize("size", [128, 256, 512])
def test_medium_search_yields_without_losing_appended_or_pending_entries(
    page, qt_application, monkeypatch, size,
):
    calls = []
    _watch_store(page, monkeypatch, "index_block",
                 lambda _, result: calls.append((result[0], page.search.query)))
    monkeypatch.setattr(page.search, "_BLOCK_ROWS", size)
    monkeypatch.setattr(page.search, "_IMMEDIATE_SECONDS", 0)
    stream = page._stream_controller
    lines = ["record"] * 1024
    lines[6], lines[900] = "🔋ß S", "s"
    stream._append_lines([(line, "I", 1) for line in lines[:100]])
    _finish(page, qt_application)
    stream._append_lines([(line, "I", 1) for line in lines[100:]])
    page.keyword_input.setText("none")
    assert page.search.indexing and not page.export_action.isEnabled()
    page.keyword_input.setText("s")
    assert page.search.indexing and stream.visible_lines() == ("🔋ß S", "s")
    page.search.find_next()
    page._on_line("tail S", "I", 1)
    wait_until(qt_application, lambda: not page.search.indexing)
    _finish(page, qt_application)
    assert page.search.total == 4 and page.search.current == 2
    assert page.search._row == 6 and page.search._occurrence == 1
    assert page.output.textCursor().positionInBlock() == 4
    assert page.output.toPlainText().splitlines() == [*lines, "tail S"]
    assert stream.visible_lines() == ("🔋ß S", "s", "tail S")
    assert page.export_action.isEnabled()
    assert calls[:2] == [(size, "none"), (size, "s")]
    page.keyword_input.setText("other")
    assert page.search.indexing
    page.request_dispose()
    assert not page.search.indexing and not page.search._index_timer.isActive()


def test_expanded_casefold_yields_in_default_buffer_without_losing_navigation(
    page, qt_application, monkeypatch,
):
    """普通短记录立即定位；折叠扩展密集时主动让出界面，回车按最终结果计数。"""
    from gui.features.logcat import search

    page._on_line("🔋 ﬃ ß S", "I")
    page._on_line("İ Straße ﬃs ﬃ", "I")
    page._on_line("ﬃ", "I")
    page._flush_pending_lines()
    ticks = iter(range(10))
    with monkeypatch.context() as clock:
        clock.setattr(search, "perf_counter", lambda: next(ticks))
        clock.setattr(page.search, "_BLOCK_ROWS", 1)
        page.keyword_input.setText("f")
        assert page.search.indexing
        assert not page.export_action.isEnabled()
        QTest.keyClick(page.keyword_input, Qt.Key.Key_Return)
    wait_until(qt_application, lambda: page.search.counter.text() == "2/4")
    assert page.output.textCursor().blockNumber() == 1
    assert [mark.cursor.selectedText() for mark in page.output.extraSelections()] == ["ﬃ"] * 4
    assert not page.follow_action.isChecked()
    assert len(page._stream_controller.visible_lines()) == 3
    page.keyword_input.setText("ss")
    wait_until(qt_application, lambda: page.search.counter.text() == "1/2")
    assert page.output.textCursor().positionInBlock() == 5
    assert [mark.cursor.selectedText() for mark in page.output.extraSelections()] == ["ß", "ß"]
    QTest.keyClick(page.keyword_input, Qt.Key.Key_Escape)
    assert page.follow_action.isChecked()


def test_embedded_paragraph_does_not_shift_search_or_change_export(page):
    lines = ("header", "E: exception\u2029continuation", "E: target")
    for line in lines:
        page._on_line(line, "E")
    page._flush_pending_lines()
    page.keyword_input.setText("target")
    assert page.output.document().blockCount() == len(lines)
    assert page.output.textCursor().blockNumber() == 2
    assert [s.cursor.selectedText() for s in page.output.extraSelections()] == ["target"]
    page.keyword_input.clear()
    assert page._stream_controller.visible_lines() == lines


@pytest.mark.parametrize("separator", ["\u2029", "\u2028", "\n"])
def test_pasted_query_uses_same_original_line_for_highlighting_and_export(page, separator):
    """显示相同的换行符在原文中可能不同，命中、着色和导出应指向同一条记录。"""
    lines = [f"🔋 error{mark}details" for mark in ("\u2029", "\u2028", "\n")]
    for line in lines:
        page._on_line(line, "E")
    page._flush_pending_lines()
    query = f"error{separator}details"
    row = lines.index(f"🔋 {query}")
    page.keyword_input.setText(query)
    assert page.search.counter.text() == "1/1"
    assert page.output.textCursor().blockNumber() == row
    assert page.output.textCursor().positionInBlock() == 3
    assert [s.cursor.blockNumber() for s in page.output.extraSelections()] == [row]
    assert page._stream_controller.visible_lines() == (lines[row],)


def test_zoom_updates_highlighted_columns_in_a_single_wrapped_row(page, qt_application):
    page.show()
    font = page.output.font()
    font.setPointSize(14)
    page.output.setFont(font)
    if not page.wrap_btn.isChecked():
        page.wrap_action.trigger()
    page._on_line(("target " + "x" * 40 + " ") * 320, "I")
    page._on_line("end", "I")
    _finish(page, qt_application)
    page.keyword_input.setText("target")
    qt_application.processEvents()
    before = len(page.output.extraSelections())
    page.output.zoomOut(4)
    qt_application.processEvents()
    page.search._highlight()
    assert len(page.output.extraSelections()) > before > 0
    assert page.search.counter.text() == "1/320"


def test_search_renders_next_occurrence_after_disabling_wrap(page, qt_application):
    long_line = "a" * 2500 + "target" + "a" * 1000 + "target" + "a" * 10
    for i in range(90):
        page._on_line(long_line if i in (7, 36, 60) else str(i), "I")
    page._flush_pending_lines()
    page.wrap_action.trigger()
    qt_application.processEvents()
    page.keyword_input.setText("target")
    page.search.next.trigger()
    page.search.next.trigger()
    page.wrap_action.trigger()
    qt_application.processEvents()
    page.search.next.trigger()
    qt_application.processEvents()
    assert page.search.counter.text() == "4/6"
    assert page.output.textCursor().blockNumber() == 36
    assert page.output.viewport().rect().intersects(page.output.cursorRect())
    assert any(s.cursor.selectedText() == "target" for s in page.output.extraSelections())


def test_logcat_limit_trims_paused_session_and_keeps_live_search_in_sync(
    page, qt_application, monkeypatch,
):
    """离开页面调整容量时，仅淘汰最旧记录，恢复后跳到新出现的命中。"""
    page.set_logcat_max_lines(12000)
    assert page.cache_ring.maximum() == page.output.document().maximumBlockCount() == 12000
    page.deactivate()
    page._on_line("target old", "I")
    lines = _feed(page, 8000, width=0)
    _query_in_first_slice(page, "target", monkeypatch)
    assert page.search.counter.text() == "1/1"
    page.set_logcat_max_lines(8000)
    assert page.search.counter.text() == "0/0"
    assert not page.export_action.isEnabled()
    assert page.entries.limit() == page.output.document().maximumBlockCount() == 8000
    page._on_line("target new", "I")
    assert page._stream_controller.visible_lines() == ("target new",)
    page.activate()
    _finish(page, qt_application)
    assert page.output.toPlainText().splitlines() == [*lines[1:], "target new"]
    assert page.search.counter.text() == "1/1"
    assert page.output.textCursor().blockNumber() == 7999
    assert page.cache_ring.value() == page.cache_ring.maximum() == 8000

    page.set_logcat_max_lines(12000)
    page._on_line("target next", "I")
    _feed(page, 64, prefix="later", width=0)
    page._flush_pending_lines()
    page.search.next.trigger()
    top = page.output.firstVisibleBlock().text()
    page.set_logcat_max_lines(8000)
    assert page.search.counter.text() == "2/2"
    assert page.output.textCursor().block().text() == "target next"
    assert page.output.firstVisibleBlock().text() == top


def test_search_wraps_after_multiple_buffer_rotations_and_duplicate_hits(page, qt_application):
    """连续换出整轮缓存后，重复行和单行多次命中仍能反向定位、回绕并按行导出。"""
    page.set_logcat_max_lines(8000)
    page.deactivate()
    page.keyword_input.setText("target")
    for n in range(24001):
        page._on_line("target target" if n % 4000 == 0 else "other", "I")
    page.activate()
    _finish(page, qt_application)
    assert page._stream_controller.visible_lines() == ("target target",) * 2
    assert page.search.counter.text() == "1/4"
    for action, row, offset in (
        (page.search.previous, 7999, 7), (page.search.next, 3999, 0),
        (page.search.next, 3999, 7), (page.search.next, 7999, 0),
    ):
        action.trigger()
        cursor = page.output.textCursor()
        assert (cursor.blockNumber(), cursor.positionInBlock()) == (row, offset)


def test_trimming_rendered_logs_keeps_reading_selection_and_pending_export(
    page, qt_application, monkeypatch,
):
    """缩小缓存时已绘制和待绘制日志共享上限，读到的旧行和选区跟随原记录。"""
    page.set_logcat_max_lines(12000)
    history = _feed(page, 12000, width=80)
    _finish(page, qt_application)
    _query_in_first_slice(page, "10000", monkeypatch)
    cursor = page.output.textCursor()
    cursor.select(QTextCursor.SelectionType.WordUnderCursor)
    page.output.setTextCursor(cursor)
    assert cursor.selectedText() == "10000"
    top = page.output.firstVisibleBlock().text()
    page.deactivate()
    page._on_line("pending 10000", "I")
    page.set_logcat_max_lines(8000)
    assert page.search.counter.text() == "1/2"
    assert page._stream_controller.visible_lines() == (history[10000], "pending 10000")
    page.activate()
    _finish(page, qt_application)
    assert page.output.toPlainText().splitlines() == [*history[4001:], "pending 10000"]
    assert page.output.firstVisibleBlock().text() == top
    assert page.output.textCursor().selectedText() == "10000"
    assert page.output.textCursor().blockNumber() == 5999


@pytest.mark.parametrize("during_dialog", [False, True])
def test_export_rejects_disposed_page_before_and_after_dialog(
    page, monkeypatch, tmp_path, during_dialog,
):
    calls = []

    def choose(*_args):
        calls.append("dialog")
        if during_dialog:
            page.request_dispose()
        return str(tmp_path / "closed.txt"), ""

    monkeypatch.setattr("gui.dialogs.live_logcat_stream.QFileDialog.getSaveFileName", choose)
    monkeypatch.setattr("gui.dialogs.live_logcat_stream.LogcatExportWorker.start",
                        lambda _worker: calls.append("start"))
    if not during_dialog:
        page.request_dispose()
    page._export()
    assert calls == (["dialog"] if during_dialog else [])
    assert page._stream_controller._export_worker is None


def test_export_modal_return_rejects_deleted_qobject(page, qt_application, monkeypatch, tmp_path):
    from PySide6.QtCore import QCoreApplication, QEvent
    from shiboken6 import isValid

    def choose(*_args):
        page.request_dispose()
        page.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        assert not isValid(page)
        return str(tmp_path / "deleted.txt"), ""

    monkeypatch.setattr("gui.dialogs.live_logcat_stream.QFileDialog.getSaveFileName", choose)
    page._export()
    assert page._stream_controller._export_worker is None


def test_export_cancel_and_busy_do_not_create_work(page, monkeypatch):
    calls = []
    monkeypatch.setattr("gui.dialogs.live_logcat_stream.QFileDialog.getSaveFileName",
                        lambda *_args: (calls.append("dialog") or "", ""))
    page._export()
    assert calls == ["dialog"]
    assert page._stream_controller._export_worker is None
    page._stream_controller._export_in_progress = True
    page._export()
    assert calls == ["dialog"]
    page._stream_controller._export_in_progress = False


def test_export_failure_retains_feedback_and_releases_owner(
    page, qt_application, monkeypatch, tmp_path,
):
    errors = []
    monkeypatch.setattr("gui.dialogs.live_logcat_stream.QFileDialog.getSaveFileName",
                        lambda *_args: (str(tmp_path / "missing" / "export.txt"), ""))
    monkeypatch.setattr("gui.dialogs.live_logcat_stream.FluentMessageBox.critical",
                        lambda _owner, title, message: errors.append((title, message)))
    page._export()
    wait_until(qt_application, lambda: page._stream_controller._export_worker is None)
    assert len(errors) == 1
    assert errors[0][0] == "日志导出失败"
    assert errors[0][1]
    assert page._task_supervisor.supervisor.active_count == 0


@pytest.mark.parametrize("failure", [RuntimeError, OSError, None])
def test_export_start_failure_restores_action_and_owner(
    page, monkeypatch, tmp_path, qt_application, failure,
):
    _feed(page, 1)
    page._flush_pending_lines()
    monkeypatch.setattr("gui.dialogs.live_logcat_stream.QFileDialog.getSaveFileName",
                        lambda *_args: (str(tmp_path / "export.txt"), ""))

    path = tmp_path / "export.txt"
    path.write_text("old", encoding="utf-8")

    def fail_start(_worker):
        if failure:
            raise failure("synthetic thread start failure")

    errors = []
    monkeypatch.setattr("gui.dialogs.live_logcat_stream.LogcatExportWorker.start", fail_start)
    monkeypatch.setattr("gui.dialogs.live_logcat_stream.FluentMessageBox.critical",
                        lambda *_args: errors.append(True))
    page._export()
    qt_application.processEvents()
    assert path.read_text(encoding="utf-8") == "old"
    assert errors == [True]
    assert page.status_bar.text() == "日志导出失败"
    assert page._stream_controller._export_worker is None
    assert page._task_supervisor.supervisor.active_count == 0
    assert page.export_action.isEnabled()


@pytest.mark.parametrize("platform", ["android", "ios", "ios-list"])
@pytest.mark.parametrize("failure", [OSError, None])
def test_app_query_not_started_releases_owner_and_allows_retry(
    qt_application, monkeypatch, platform, failure,
):
    from gui.features.logcat.ios_worker import IOSAppQueryWorker

    ios = platform != "android"
    owner = FakeQtTaskSupervisor()
    view = LiveLogcatPage(device_ip="synthetic", ios_udid="a" * 40 if ios else None,
                          task_supervisor=owner)
    view.activate()
    view._on_line("retained", "I")

    def fail_start(_worker):
        if failure:
            raise failure("not started")

    cls = IOSAppQueryWorker if ios else CurrentPackageWorker
    try:
        with monkeypatch.context() as patch:
            patch.setattr(cls, "start", fail_start)
            view._stream_controller._query_apps(list_apps=platform == "ios-list")
            qt_application.processEvents()
            assert view._pkg_worker is None and owner.supervisor.active_count == 0
            assert view.btn_get_pkg.isEnabled() and (not ios or view.choose_app_action.isEnabled())
            assert view.status_bar.compactText() == "查询失败"
            assert view._stream_controller.visible_lines() == ("retained",)
        monkeypatch.setattr(cls, "run", lambda w: w.package_ready.emit("com.example.done"))
        view._stream_controller._query_apps(list_apps=False)
        wait_until(qt_application, lambda: view._pkg_worker is None)
        assert view.pkg_input.text() == "com.example.done" and owner.supervisor.active_count == 0
    finally:
        view.close()


def test_android_assert_level_survives_filter_search_and_export(page, qt_application):
    stream = page._stream_controller
    page.keyword_input.setText("match")
    entries = [(f"match {level}", level, 10) for level in ("E", "F", "A", "U")]
    stream._append_lines(entries)
    page._flush_pending_lines()
    page.level_combo.setCurrentIndex(page.level_combo.findData("F"))
    qt_application.processEvents()
    assert stream.visible_lines() == ("match F", "match A")
    assert page.search.total == 2
    stream._append_lines([("match A2", "A", 10)])
    assert stream.visible_lines() == ("match F", "match A", "match A2")
    assert page.search.total == 3


def test_export_finished_retains_thread_until_join_confirmed(page, qt_application, monkeypatch):
    worker = QThread(page)
    stream = page._stream_controller
    stream._export_worker = worker
    stream._export_in_progress = True
    joined = {"value": False}
    monkeypatch.setattr(stream, "_export_joined", lambda *_args: joined["value"])
    stream._on_export_finished()
    assert stream._export_worker is worker
    assert stream._export_in_progress
    page.close()
    assert not page._close_ready
    joined["value"] = True
    stream._on_export_finished()
    wait_until(qt_application, lambda: page._close_ready)
    assert stream._export_worker is None


@pytest.mark.parametrize("raise_after_start", [False, True])
def test_started_export_is_owned_until_single_page_dispose_joins(
    qt_application, monkeypatch, tmp_path, raise_after_start,
):
    from PySide6.QtCore import Signal

    from core.tasks.qt_supervisor import QtTaskSupervisor

    release = threading.Event()

    class Export(QThread):
        completed = Signal(bool, str)

        def __init__(self, _text, _path, parent):
            super().__init__(parent)

        def start(self):
            super().start()
            if raise_after_start:
                raise OSError("synthetic failure after start")

        def run(self):
            release.wait(3)
            self.completed.emit(True, "")

    adapter = QtTaskSupervisor()
    page = LiveLogcatPage(device_ip="synthetic", task_supervisor=adapter)
    stream = page._stream_controller
    monkeypatch.setattr("gui.dialogs.live_logcat_stream.LogcatExportWorker", Export)
    calls = []
    monkeypatch.setattr("gui.dialogs.live_logcat_stream.QFileDialog.getSaveFileName",
                        lambda *_args: (calls.append("dialog") or str(tmp_path / "export.txt"), ""))
    try:
        page._export()
        worker = stream._export_worker
        assert worker is not None and worker.isRunning()
        page._export()
        assert calls == ["dialog"]
        assert adapter.supervisor.active_count == 1
        assert page.request_dispose() is False
        assert not page._close_ready
        assert stream._export_worker is worker
        release.set()
        assert worker.wait(2000)
        wait_until(qt_application, lambda: page._close_ready)
        assert adapter.supervisor.active_count == 0
        assert stream._export_worker is None
    finally:
        release.set()
        if stream._export_worker is not None:
            stream._export_worker.wait(2000)
        adapter._pool.waitForDone(2000)
        page.close()


def test_hidden_backlog_yields_before_all_records_reach_document(page, qt_application):
    page.deactivate()
    page.hide()
    lines = _feed(page, page.MAX_BUFFER)
    page.activate()
    page._flush_pending_lines()
    observed = []
    QTimer.singleShot(0, lambda: observed.append(page.output.document().blockCount()))
    wait_until(qt_application, lambda: bool(observed))
    assert 0 < observed[0] < len(lines)
    _finish(page, qt_application)
    assert page.output.toPlainText().splitlines() == lines
    assert page.cache_ring.value() == page.MAX_BUFFER
    assert page.output.verticalScrollBar().value() == page.output.verticalScrollBar().maximum()


def test_long_live_first_slice_yields_then_drains_without_losing_rows(page, qt_application):
    """长行先交还事件循环，后续批次恢复正常预算，原文和命中不能少。"""
    page.keyword_input.setText("record")
    lines = _feed(page, 200, width=1024)
    page._flush_pending_lines()
    first = page._rendered_count
    assert 0 < first < 100 and page._line_flush_timer.isActive()
    assert page.search.total == 200 and page._stream_controller.visible_lines() == tuple(lines)
    _finish(page, qt_application)
    assert page.output.toPlainText() == "\n".join(lines)
    assert not page._pending_count and page._rendered_count == page.entries.visible_count()


@pytest.mark.parametrize("ios,budget", [(False, 32768), (True, 16384)])
def test_windowed_first_slice_limits_actual_document_text(qt_application, monkeypatch, ios, budget):
    """开头的短行不能掩盖后续长行。预算包含 Qt 的段落符及非基本平面字符。"""
    monkeypatch.setattr(QAccessible, "isActive", staticmethod(lambda: False))
    page = LiveLogcatPage(
        device_ip="synthetic", ios_udid="synthetic" if ios else None,
        task_supervisor=FakeQtTaskSupervisor(),
    )
    page.resize(760, 540)
    page.activate()
    try:
        qt_application.processEvents()
        assert page.output.isVisible()
        rows = [("start", "I", 9)] + [("🌐" * 64 + "x" * 960, "I", 9)] * 2000
        stream = page._stream_controller
        for i in range(0, len(rows), 100):
            lines = rows[i:i + 100]
            stream._append_lines(lines, ["demo"] * len(lines) if ios else ())
        page._flush_pending_lines()
        assert page.output.windowed is not None
        assert 1 < page._rendered_count < len(rows) and page._line_flush_timer.isActive()
        assert 0 < page.output.document().characterCount() <= budget
        assert stream.visible_lines() == tuple(row[0] for row in rows)
        _finish(page, qt_application)
        assert page.output.toPlainText() == "\n".join(row[0] for row in rows)
    finally:
        page.close()


def test_ios_bursts_keep_tail_bounded_and_copy_original_text(qt_application, monkeypatch):
    """连续长行不能反复排版屏外正文，回看、反向选择与复制仍对应真实记录。"""
    monkeypatch.setattr(QAccessible, "isActive", staticmethod(lambda: False))
    page = LiveLogcatPage(
        device_ip="synthetic", ios_udid="synthetic", task_supervisor=FakeQtTaskSupervisor(),
    )
    page.resize(760, 540)
    page.activate()
    try:
        qt_application.processEvents()
        stream, output = page._stream_controller, page.output
        lines = [f"{i:05d} " + "行" * 980 for i in range(1600)]
        for start in range(0, len(lines), 100):
            stream._append_lines([(s, "I", 9) for s in lines[start:start + 100]], ["demo"] * 100)
            if start == 0:
                _finish(page, qt_application)
                assert output.windowed is None
            elif start >= 300:
                _finish(page, qt_application)
                assert output.windowed is not None
                assert output.document().lastBlock().text() == lines[start + 99]
        assert output.document().characterCount() < len("\n".join(lines)) // 2
        assert output.toPlainText() == "\n".join(lines)
        output.verticalScrollBar().setValue(100)
        qt_application.processEvents()
        assert output.document().findBlockByNumber(100).text() == lines[100]
        cursor = QTextCursor(output.document().lastBlock())
        cursor.movePosition(QTextCursor.MoveOperation.End)
        cursor.setPosition(output.document().findBlockByNumber(100).position(),
                           QTextCursor.MoveMode.KeepAnchor)
        output.setTextCursor(cursor)
        assert output.textCursor().anchor() > output.textCursor().position()
        assert output.createMimeDataFromSelection().text() == "\n".join(lines[100:])
    finally:
        page.close()


def test_windowed_oversized_record_makes_progress_alone(page, qt_application, monkeypatch):
    """单行大于首片预算时允许整行交付一次，不截断也不连带后续记录。"""
    monkeypatch.setattr(QAccessible, "isActive", staticmethod(lambda: False))
    monkeypatch.setattr(LogWindow, "CHAR_LIMIT", 32000)
    line = "x" * 40000
    page._stream_controller._append_lines([(line, "I", 1), ("tail", "I", 1)])
    page._flush_pending_lines()
    assert page.output.windowed is not None and page._rendered_count == 1
    assert page.output.toPlainText() == line and page._line_flush_timer.isActive()
    _finish(page, qt_application)
    assert page.output.toPlainText() == line + "\ntail"


def test_live_long_rows_paint_after_the_batch_and_follow_the_latest_record(
    page, qt_application, monkeypatch,
):
    """跟随长行时不在提交中途同步重绘，也不能误打开由外部暂停的视口。"""
    monkeypatch.setattr(QAccessible, "isActive", staticmethod(lambda: False))
    output = page.output
    painted = []
    flushing = False
    original = type(output).paintEvent

    def observe(view, event):
        original(view, event)
        if view is output:
            painted.append((flushing, output.document().lastBlock().text()))

    monkeypatch.setattr(type(output), "paintEvent", observe)
    page.set_logcat_max_lines(8000)
    rows = [(str(i) + "行" * 940, "I", 9) for i in range(950)]
    page._stream_controller._append_lines(rows[:100])
    _finish(page, qt_application)
    wait_until(qt_application, lambda: painted and painted[-1][1] == rows[99][0])
    painted.clear()
    page._stream_controller._append_lines(rows[100:900])
    flushing = True
    page._flush_pending_lines()
    flushing = False
    wait_until(qt_application, lambda: painted and painted[-1][1] == rows[899][0])
    assert not any(during for during, _ in painted)
    assert output.verticalScrollBar().value() == output.verticalScrollBar().maximum()
    assert page.cache_ring.value() == 900 and page.cache_ring.updatesEnabled()
    output.viewport().setUpdatesEnabled(False)
    page.cache_ring.setUpdatesEnabled(False)
    try:
        page._stream_controller._append_lines(rows[900:])
        page._flush_pending_lines()
        assert not output.viewport().updatesEnabled()
        assert page.cache_ring.value() == 950 and not page.cache_ring.updatesEnabled()
    finally:
        page.cache_ring.setUpdatesEnabled(True)
        output.viewport().setUpdatesEnabled(True)
    wait_until(qt_application, lambda: painted[-1][1] == rows[-1][0])
    assert output.toPlainText() == "\n".join(line for line, _, _ in rows)


@pytest.mark.parametrize("slow,reading", [(False, False), (True, True), (True, False)])
def test_long_android_burst_after_slow_render_delivers_tail_in_one_slice(
    page, qt_application, monkeypatch, slow, reading,
):
    """慢片后仅跟随长行时提前分窗，首片让出、查找、回看和复制仍按完整原文。"""
    from gui.features.logcat import stream

    monkeypatch.setattr(QAccessible, "isActive", staticmethod(lambda: False))
    controller, output = page._stream_controller, page.output
    rows = [(f"{i:04d} " + "x" * 1024, "I", 17) for i in range(700)]
    controller._append_lines(rows[:100])
    with monkeypatch.context() as clock:
        times = iter([1.0, 1.012 if slow else 1.001])
        clock.setattr(stream, "perf_counter", lambda: next(times))
        page._flush_pending_lines()
    assert 0 < page._rendered_count < 100 and output.windowed is None
    if reading:
        page.follow_action.trigger()
    for start in range(100, len(rows), 100):
        controller._append_lines(rows[start:start + 100])
    page._flush_pending_lines()
    if slow and not reading:
        assert not page._pending_count and output.windowed is not None
        assert output.document().lastBlock().text() == rows[-1][0]
        # 只把末屏的 48 行交给 Qt 排版，其他行保留原段落位置供回看。
        assert output.document().characterCount() <= 32 * 1024 + 48 * 1030 + len(rows)
    else:
        assert page._pending_count and output.windowed is None
    _finish(page, qt_application)
    assert output.toPlainText() == "\n".join(row[0] for row in rows)
    assert controller.visible_lines() == tuple(row[0] for row in rows)
    page.keyword_input.setText("0251 ")
    wait_until(qt_application, lambda: not page.search.indexing)
    assert page.search.total == 1 and output.textCursor().block().text() == rows[251][0]
    output.selectAll()
    assert output.createMimeDataFromSelection().text() == output.toPlainText()


def test_wrapped_initial_follow_exposes_the_last_display_line(page, qt_application):
    """首次跟随必须等 Qt 完成可见段落排版，滚动值及实际末字符都要到位。"""
    page.wrap_action.trigger()
    page.set_logcat_max_lines(12000)
    rows = [(f"{i:05}" + "x" * 224, "I", 9) for i in range(12000)]
    for i in range(0, len(rows), 100):
        page._stream_controller._append_lines(rows[i:i + 100])
    _finish(page, qt_application)
    qt_application.processEvents()
    output = page.output
    cursor = QTextCursor(output.document())
    cursor.movePosition(QTextCursor.MoveOperation.End)
    assert page.follow_action.isChecked() and output.isVisible()
    assert output.cursorRect(cursor).bottom() < output.viewport().height()
    assert output.verticalScrollBar().value() == output.verticalScrollBar().maximum()


@pytest.mark.parametrize("count,width,fill", [
    (16, 350, "x"), (16, 1400, "x"), (16, 350, "汉"), (100, 350, "x"),
])
def test_wrapped_follow_exposes_actual_tail_after_each_burst(
    page, qt_application, count, width, fill,
):
    """延迟排版会改变滚动上限。观察视口底部后再读取末字符，避免探针代替页面排版。"""
    page.wrap_action.trigger()
    stream, output = page._stream_controller, page.output
    bar = output.verticalScrollBar()
    expected = []
    for index, size in enumerate((width, 1400, 500)):
        rows = [(f"12-30 11:22:33.444  42  43 I Demo: {index}-{j} " + fill * size, "I", 8)
                for j in range(count)]
        expected.extend(row[0] for row in rows)
        stream._append_lines(rows)
        _finish(page, qt_application)
        wait_until(qt_application, lambda: not stream._tail_timer.isActive())
        qt_application.processEvents()
        viewport = output.viewport().rect()
        assert page.follow_action.isChecked() and output.isVisible()
        assert page._rendered_count == len(expected) and not page._pending_count
        assert output.toPlainText() == "\n".join(expected)
        assert output.cursorForPosition(viewport.bottomRight()).blockNumber() == len(expected) - 1
        cursor = QTextCursor(output.document())
        cursor.movePosition(QTextCursor.MoveOperation.End)
        assert viewport.contains(output.cursorRect(cursor))
        assert bar.value() == bar.maximum()


@pytest.mark.parametrize("action", [
    "scroll", "reverse", "search", "pause", "deactivate", "clear", "close",
])
def test_wrapped_follow_pending_fit_yields_to_new_reading_action(page, qt_application, action):
    """后续追加排空后，旧校准不能覆盖阅读操作或在离页、清空和关闭后继续。"""
    page.wrap_action.trigger()
    stream, output = page._stream_controller, page.output
    _feed(page, 16, width=350)
    _finish(page, qt_application)
    wait_until(qt_application, lambda: not stream._tail_timer.isActive())
    _feed(page, 16, prefix="later", width=1400)
    page._flush_pending_lines()
    assert not page._pending_count and stream._tail_timer.isActive()
    if action == "scroll":
        output.verticalScrollBar().setValue(3)
    elif action == "reverse":
        cursor = QTextCursor(output.firstVisibleBlock())
        start = cursor.position()
        cursor.setPosition(start + 5)
        cursor.setPosition(start, QTextCursor.MoveMode.KeepAnchor)
        output.setTextCursor(cursor)
        assert output.textCursor().anchor() > output.textCursor().position()
    elif action == "search":
        page.keyword_input.setText("record 00003")
        assert output.textCursor().block().text().startswith("record 00003")
    elif action == "pause":
        page.follow_action.trigger()
    elif action == "deactivate":
        page.deactivate()
    elif action == "clear":
        page.clear_action.trigger()
    else:
        page.close()
    assert not stream._tail_timer.isActive()
    if action != "close":
        top = output.firstVisibleBlock().blockNumber()
        cursor = output.textCursor()
        positions = cursor.anchor(), cursor.position()
        qt_application.processEvents()
        assert output.firstVisibleBlock().blockNumber() == top
        assert (output.textCursor().anchor(), output.textCursor().position()) == positions


def test_wrapped_tail_resumes_after_leaving_with_no_new_arrivals(page, qt_application):
    """离页会撤销旧请求。没有新行触发排版时，返回仍应按当前跟随状态显示末字符。"""
    page.wrap_action.trigger()
    stream, output = page._stream_controller, page.output
    _feed(page, 16, width=1400)
    page._flush_pending_lines()
    assert stream._tail_timer.isActive()
    page.deactivate()
    page.hide()
    assert not stream._tail_timer.isActive()
    page.activate()
    _finish(page, qt_application)
    wait_until(qt_application, lambda: not stream._tail_timer.isActive())
    qt_application.processEvents()
    cursor = QTextCursor(output.document())
    cursor.movePosition(QTextCursor.MoveOperation.End)
    assert page.follow_action.isChecked()
    assert output.viewport().rect().contains(output.cursorRect(cursor))


def test_wrapped_tail_replaces_stale_fit_when_history_rotates(page, qt_application):
    """头部淘汰必须先撤销旧校准，排空后同一计时器只定位最新保留记录。"""
    page.wrap_action.trigger()
    stream, output = page._stream_controller, page.output
    stream.resize_buffer(24)
    expected = _feed(page, 24, width=1000)
    page._flush_pending_lines()
    timer = stream._tail_timer
    assert timer.isActive()
    for prefix in ("next", "last"):
        rows = _feed(page, 9, prefix=prefix, width=1400)
        expected = expected[len(rows):] + rows
        assert not timer.isActive() and page._pending_evicted_visible == len(rows)
        page._flush_pending_lines()
        assert stream._tail_timer is timer and timer.isActive()
    wait_until(qt_application, lambda: not timer.isActive())
    qt_application.processEvents()
    assert output.toPlainText() == "\n".join(expected)
    assert stream.visible_lines() == tuple(expected)
    cursor = QTextCursor(output.document())
    cursor.movePosition(QTextCursor.MoveOperation.End)
    assert output.viewport().rect().contains(output.cursorRect(cursor))
    assert output.verticalScrollBar().value() == output.verticalScrollBar().maximum()


def test_wrapped_tail_fit_remains_bounded_if_viewport_cannot_fit(page, qt_application, monkeypatch):
    """即使窗口高度暂时不足，末屏对齐也不能在空闲时无限占用事件循环。"""
    page.wrap_action.trigger()
    stream, output = page._stream_controller, page.output
    _feed(page, 16, width=1400)
    page._flush_pending_lines()
    attempts = []
    stream._tail_timer.timeout.connect(lambda: attempts.append(True))
    cursor_rect = output.cursorRect
    monkeypatch.setattr(
        output, "cursorRect", lambda cursor: cursor_rect(cursor).translated(0, output.height()),
    )
    wait_until(qt_application, lambda: not stream._tail_timer.isActive() or len(attempts) > 3)
    assert 1 < len(attempts) <= 3 and not stream._tail_timer.isActive()
    qt_application.processEvents()
    assert len(attempts) <= 3


@pytest.mark.parametrize("action", ["scroll", "select", "search", "deactivate", "clear"])
def test_initial_tail_fit_expires_on_new_reading_action(page, qt_application, action):
    """首屏已提交但延迟校准尚未运行时，手动阅读、切页或清空均优先。"""
    page.wrap_action.trigger()
    stream, output = page._stream_controller, page.output
    stream._append_lines([(f"{i:03} " + "x" * 224, "I", 9) for i in range(80)])
    page._flush_pending_lines()
    assert not page._pending_count and stream._tail_timer.isActive()
    if action == "scroll":
        output.verticalScrollBar().setValue(3)
    elif action == "select":
        cursor = QTextCursor(output.firstVisibleBlock().next())
        cursor.setPosition(cursor.position() + 3, QTextCursor.MoveMode.KeepAnchor)
        output.setTextCursor(cursor)
    elif action == "search":
        page.keyword_input.setText("023 ")
        assert output.textCursor().block().text().startswith("023 ")
    elif action == "deactivate":
        page.deactivate()
    else:
        page.clear_action.trigger()
    assert not stream._tail_timer.isActive()
    top, selected = output.firstVisibleBlock().text(), output.textCursor().selectedText()
    qt_application.processEvents()
    assert output.firstVisibleBlock().text() == top
    assert output.textCursor().selectedText() == selected


def test_search_layout_cache_tracks_viewport_and_releases_on_clear(page, qt_application):
    """横向长行的字形缓存仅保留在当前阅读区，滚动和退出搜索后回收。"""
    _feed(page, 140, width=1024)
    _finish(page, qt_application)
    page.keyword_input.setText("record")
    document = page.output.document()

    def cached_rows():
        return [i for i in range(document.blockCount())
                if document.findBlockByNumber(i).layout().cacheEnabled()]

    first = cached_rows()
    assert 0 in first and len(first) < 64
    page.output.verticalScrollBar().setValue(90)
    page.search.refresh()
    second = cached_rows()
    assert 90 in second and not set(first).intersection(second)
    page.keyword_input.clear()
    assert not cached_rows()


def test_short_search_releases_cache_when_follow_changes_without_scrolling(page, qt_application):
    """短文档没有滚动事件，跟随动作本身也应切换字形缓存。"""
    page._on_line("hit", "W")
    page._flush_pending_lines()
    page.keyword_input.setText("hit")
    qt_application.processEvents()
    first = page.output.document().firstBlock()
    assert page.output.verticalScrollBar().maximum() == 0
    assert not page.follow_action.isChecked() and first.layout().cacheEnabled()
    for follow in (True, False, True):
        page.follow_action.trigger()
        qt_application.processEvents()
        assert page.follow_action.isChecked() == follow
        assert first.layout().cacheEnabled() != follow
        assert page.search.counter.text() == "1/1"
        assert [mark.cursor.selectedText() for mark in page.output.extraSelections()] == ["hit"]


def test_identical_filter_keeps_document_navigation_and_unread(page, qt_application, monkeypatch):
    """新条件不改变已有记录时，保留选区与计数，后续新行仍按新条件准入。"""
    field = page.keyword_input
    _feed(page, 100, prefix="hit", level="E")
    _finish(page, qt_application)
    field.setText("hit")
    field.setFocus()
    qt_application.processEvents()
    QTest.keyClick(field, Qt.Key.Key_F3)
    assert page.search.current == 2
    cursor = page.output.textCursor()
    cursor.movePosition(QTextCursor.MoveOperation.Right, QTextCursor.MoveMode.KeepAnchor, 3)
    page.output.setTextCursor(cursor)
    page._on_line("new hit", "E")
    page._flush_pending_lines()
    assert page._unseen_lines == 1
    document = page.output.document()
    revision = document.revision()
    top = page.output.firstVisibleBlock()
    with monkeypatch.context() as guard:
        clear = Mock(wraps=page.output.clear)
        append = Mock(wraps=page.output.appendPlainText)
        reindex = Mock(wraps=page.search.reindex)
        guard.setattr(page.output, "clear", clear)
        guard.setattr(page.output, "appendPlainText", append)
        guard.setattr(page.search, "reindex", reindex)
        page.level_combo.setCurrentIndex(page.level_combo.findData("W"))
        clear.assert_not_called()
        append.assert_not_called()
        reindex.assert_not_called()
        assert page.output.document() is document and document.revision() == revision
        assert not page._line_flush_timer.isActive()
    assert page.output.firstVisibleBlock() == top
    assert page.output.textCursor().selectedText() == "hit"
    assert page.search.counter.text() == "2/101"
    assert not page.follow_action.isChecked() and page._unseen_lines == 1
    page._on_line("filtered hit", "I")
    page._on_line("accepted hit", "W")
    page._flush_pending_lines()
    assert page.search.counter.text() == "2/102" and page.export_action.isEnabled()
    assert page._stream_controller.visible_lines()[-2:] == ("new hit", "accepted hit")
    QTest.keyClick(field, Qt.Key.Key_F3, Qt.KeyboardModifier.ShiftModifier)
    assert page.search.current == 1
    QTest.keyClick(field, Qt.Key.Key_Escape)
    assert not field.text() and not page.output.extraSelections()


def test_prefix_filter_only_changes_tail_and_preserves_selection(page, qt_application, monkeypatch):
    """仅变更短尾部时，旧块应仍然有效，命中和原始行同步增减。"""
    lines = _feed(page, 120, prefix="hit", level="W")
    page._on_line("tail hit\nhit", "I")
    _finish(page, qt_application)
    page.keyword_input.setText("hit")
    page.search.find_next()
    cursor = page.output.textCursor()
    cursor.movePosition(QTextCursor.MoveOperation.Right, QTextCursor.MoveMode.KeepAnchor, 3)
    page.output.setTextCursor(cursor)
    first = page.output.document().firstBlock()
    writes = []
    append = page.output.appendPlainText

    def record(text):
        writes.append(text)
        append(text)

    monkeypatch.setattr(page.output, "appendPlainText", record)
    page.level_combo.setCurrentIndex(page.level_combo.findData("W"))
    _finish(page, qt_application)
    assert not writes and first.isValid()
    assert page.search.counter.text() == "2/120"
    assert page._stream_controller.visible_lines() == tuple(lines)
    page.level_combo.setCurrentIndex(0)
    _finish(page, qt_application)
    assert writes == ["tail hit\u2028hit"] and first.isValid()
    assert page.search.counter.text() == "2/122"
    assert page.output.textCursor().selectedText() == "hit"
    assert page._stream_controller.visible_lines() == (*lines, "tail hit\nhit")
    assert page.output.document().blockCount() == 121


def test_blank_prefix_keeps_its_own_block_on_tail_and_live_append(page):
    """一条空日志和空文档在 Qt 中外观相同，补尾时仍须保留原行号。"""
    page._on_line("", "W")
    page._on_line("hit", "I")
    page._flush_pending_lines()
    page.level_combo.setCurrentIndex(page.level_combo.findData("W"))
    page.level_combo.setCurrentIndex(0)
    assert page.output.toPlainText() == "\nhit"
    page.level_combo.setCurrentIndex(page.level_combo.findData("W"))
    page._on_line("next hit", "W")
    page._flush_pending_lines()
    assert page.output.toPlainText() == "\nnext hit"
    page.keyword_input.setText("hit")
    assert page.output.textCursor().blockNumber() == 1
    assert page._stream_controller.visible_lines() == ("next hit",)


def test_paused_filter_and_clear_do_not_restore_old_tail(page, qt_application):
    page._on_line("hit", "W")
    page._on_line("old tail", "I")
    page._flush_pending_lines()
    page.keyword_input.setText("hit")
    page.deactivate()
    page.level_combo.setCurrentIndex(page.level_combo.findData("W"))
    assert page._pending_count == 1 and not page._line_flush_timer.isActive()
    page._clear()
    assert not page.search.total and not page.export_action.isEnabled()
    page._on_line("dropped hit", "I")
    page._on_line("new hit", "W")
    page.activate()
    _finish(page, qt_application)
    assert page.output.toPlainText() == "new hit"
    assert page._stream_controller.visible_lines() == ("new hit",)


def test_level_rebuild_yields_and_replaces_cancelled_filter_work(page, qt_application):
    info = _feed(page, 900, prefix="info", level="I")
    errors = _feed(page, 900, prefix="error", level="E")
    page._flush_pending_lines()
    _finish(page, qt_application)
    page.level_combo.setCurrentIndex(page.level_combo.findData("E"))
    assert page._line_flush_timer.isActive()
    assert page.output.document().blockCount() < len(errors)
    page.level_combo.setCurrentIndex(0)
    newer = _feed(page, 3, prefix="after filter", level="W")
    _finish(page, qt_application)
    assert page.output.toPlainText().splitlines() == info + errors + newer


def test_history_render_adapts_to_slow_frames_without_changing_order(page, monkeypatch):
    from gui.features.logcat import stream

    lines = _feed(page, 3000, level="E", width=8)
    elapsed = [0.]
    step = [.001]

    def clock():
        elapsed[0] += step[0]
        return elapsed[0]

    monkeypatch.setattr(stream, "perf_counter", clock, raising=False)
    page.level_combo.setCurrentIndex(page.level_combo.findData("E"))
    first = page._rendered_count
    step[0] = .020
    page._flush_pending_lines()
    second = page._rendered_count - first
    page._flush_pending_lines()
    third = page._rendered_count - first - second
    assert 0 < first < second and 0 < third < second
    assert page._line_flush_timer.isActive()
    assert page._stream_controller.visible_lines() == tuple(lines)


def test_clear_cancels_backlog_without_late_old_content(page, qt_application):
    _feed(page, 1800, prefix="discard")
    page._flush_pending_lines()
    assert page._line_flush_timer.isActive()
    page.clear_action.trigger()
    lines = _feed(page, 2, prefix="after clear")
    page._flush_pending_lines()
    _finish(page, qt_application)
    assert page.output.toPlainText().splitlines() == lines
    assert len(page.entries) == 2


def test_hidden_view_pauses_continuation_and_resumes_latest_buffer(page, qt_application):
    lines = _feed(page, 1800)
    page._flush_pending_lines()
    shown = page.output.toPlainText()
    assert len(shown.splitlines()) < len(lines)
    page.deactivate()
    page.hide()
    more = _feed(page, 4, prefix="while hidden")
    qt_application.processEvents()
    assert page.output.toPlainText() == shown
    assert not page._line_flush_timer.isActive()
    page.activate()
    _finish(page, qt_application)
    assert page.output.toPlainText().splitlines() == lines + more


def test_close_cancels_continuation_and_ignores_late_lines(page, qt_application):
    _feed(page, 1800)
    page._flush_pending_lines()
    shown = page.output.toPlainText()
    assert page._line_flush_timer.isActive()
    page.close()
    page._on_line("late", "E")
    qt_application.processEvents()
    assert not page._line_flush_timer.isActive()
    assert page.output.toPlainText() == shown


def test_restart_cancels_previous_render_and_stop_keeps_last_batch(
    page, qt_application, monkeypatch,
):
    _feed(page, 1800, prefix="previous run")
    page._flush_pending_lines()
    assert page._line_flush_timer.isActive()
    first = start_confirmed_logcat(page, monkeypatch)
    worker = page.worker
    lines = [first, *_feed(page, 1800, prefix="current run")]
    page._flush_pending_lines()
    page._stop()
    page._on_lines(worker, LogcatBatch((("last batch", "E", 0),)))
    _finish(page, qt_application)
    assert page.output.toPlainText().splitlines() == lines + ["last batch"]
    assert page.status_bar.compactText() == "停止中"
    assert not page.start_action.isEnabled()
    assert not page.stop_action.isEnabled()


def test_export_during_partial_render_saves_complete_filtered_snapshot(
    page, qt_application, monkeypatch, tmp_path,
):
    _feed(page, 900, prefix="info", level="I")
    errors = _feed(page, 900, prefix="error", level="E")
    page._flush_pending_lines()
    _finish(page, qt_application)
    page.level_combo.setCurrentIndex(page.level_combo.findData("E"))
    assert page._line_flush_timer.isActive()
    assert page.export_action.isEnabled()
    destination = tmp_path / "export.txt"
    monkeypatch.setattr("core.settings_manager.AppSettings.instance", lambda: SimpleNamespace(
        save_directory=str(tmp_path),
    ))
    monkeypatch.setattr(
        "gui.dialogs.live_logcat_stream.QFileDialog.getSaveFileName",
        lambda *_args: (str(destination), ""),
    )
    page._export()
    wait_until(
        qt_application,
        lambda: page._stream_controller._export_worker is None and destination.exists(),
    )
    assert destination.read_text(encoding="utf-8").splitlines() == errors


def test_close_during_export_still_stops_logcat_cleanup(page, qt_application):
    class BlockingExport(QThread):
        def __init__(self):
            super().__init__()
            self.started = threading.Event()
            self.release = threading.Event()

        def run(self):
            self.started.set()
            self.release.wait(2)

    worker = BlockingExport()
    page._stream_controller._export_worker = worker
    page._stream_controller._export_in_progress = True
    worker.finished.connect(page._stream_controller._on_export_finished)
    try:
        worker.start()
        assert worker.started.wait(1)
        page.close()
        qt_application.processEvents()
        assert page.isHidden()
        assert not page._close_ready

        worker.release.set()
        assert worker.wait(2000)
        wait_until(qt_application, lambda: page._close_ready)
    finally:
        try:
            worker.release.set()
            worker.wait(2000)
        except RuntimeError:
            # finished 槽已 deleteLater，C++ 包装对象可能已释放。
            pass


@pytest.mark.parametrize("wrapped", [False, True])
def test_backlog_eviction_keeps_retained_anchor_and_selection(
    page, qt_application, monkeypatch, wrapped,
):
    page._stream_controller.resize_buffer(2000)
    if wrapped:
        page.wrap_btn.click()
    original = _feed(page, 1800, width=520)
    page._flush_pending_lines()
    _finish(page, qt_application)
    cursor = QTextCursor(page.output.document().findBlockByNumber(1500))
    cursor.movePosition(QTextCursor.MoveOperation.Right, QTextCursor.MoveMode.MoveAnchor, 12)
    cursor.movePosition(QTextCursor.MoveOperation.Right, QTextCursor.MoveMode.KeepAnchor, 20)
    page.output.setTextCursor(cursor)
    vertical = page.output.verticalScrollBar()
    vertical.setValue(page.output.document().findBlockByNumber(1400).firstLineNumber() + 1)
    horizontal = page.output.horizontalScrollBar()
    horizontal.setValue(120)
    anchor = page.output.firstVisibleBlock().text()
    line_offset = vertical.value() - page.output.firstVisibleBlock().firstLineNumber()
    selected = page.output.textCursor().selectedText()
    horizontal_position = horizontal.value()
    assert not page.follow_btn.isChecked()
    page.deactivate()
    lines = _feed(page, 700, prefix="incoming", width=520)
    page.activate()
    page._flush_pending_lines()
    _finish(page, qt_application)
    assert page.output.toPlainText().splitlines() == original[500:] + lines
    assert len(page.entries) == 2000
    assert page.output.firstVisibleBlock().text() == anchor
    assert vertical.value() - page.output.firstVisibleBlock().firstLineNumber() == line_offset
    assert horizontal.value() == horizontal_position
    assert page.output.textCursor().selectedText() == selected
    assert not page.follow_btn.isChecked()


def test_level_rebuild_scans_history_linearly_and_tracks_concurrent_evictions(
    page, qt_application, monkeypatch,
):
    """分批绘制不能反复遍历已绘制前缀，重建期间淘汰旧行后仍选中原记录。"""
    visited = []
    _watch_store(page, monkeypatch, "display", lambda _, result: visited.append(result[0]))
    _watch_store(page, monkeypatch, "records", lambda _, result: visited.append(len(result)))
    _feed(page, page.MAX_BUFFER, level="E", width=10)
    _finish(page, qt_application)
    cursor = QTextCursor(page.output.document().findBlockByNumber(6001))
    cursor.movePosition(QTextCursor.MoveOperation.Right, QTextCursor.MoveMode.KeepAnchor, 12)
    page.output.setTextCursor(cursor)
    page.output.verticalScrollBar().setValue(5995)
    selected = cursor.selectedText()
    top = page.output.firstVisibleBlock().text()
    visited.clear()
    page.level_combo.setCurrentIndex(page.level_combo.findData("E"))
    _feed(page, 400, prefix="new", level="E", width=10)
    _finish(page, qt_application)
    assert page.output.textCursor().selectedText() == selected
    assert page.output.firstVisibleBlock().text() == top
    assert 400 <= sum(visited) <= 2 * page.MAX_BUFFER


def test_wrapped_level_change_keeps_selected_rows_and_top_line(page, qt_application, monkeypatch):
    """分片重排时保持跨块选区，仍从原记录的第二个显示行开始阅读。"""
    page.show()
    if not page.wrap_action.isChecked():
        page.wrap_action.trigger()
    for i in range(1537):
        page._on_line(f"record {i:04d} " + "日志内容 " * 55, "E" if i >= 180 else "I")
    _finish(page, qt_application)
    page.keyword_input.setText("record")
    wait_until(qt_application, lambda: not page.search.indexing)
    output = page.output
    block = output.document().findBlockByNumber(1385)
    cursor = QTextCursor(block)
    cursor.setPosition(block.position() + 18)
    cursor.setPosition(block.next().position() + 20, QTextCursor.MoveMode.KeepAnchor)
    output.setTextCursor(cursor)
    selected = cursor.selectedText()
    bar = output.verticalScrollBar()
    bar.setValue(block.firstLineNumber() + 1)
    qt_application.processEvents()
    anchor = output.firstVisibleBlock()
    top = anchor.text()
    offset = bar.value() - anchor.firstLineNumber()
    adjusted = False
    position = output.cursorForPosition

    def layout_position(point):
        nonlocal adjusted
        if not adjusted and page._pending_count and bar.value():
            # Qt 查询末行时可能同步更新换行布局，模拟一次由排版导致的滚动修正。
            adjusted = True
            bar.setValue(bar.value() - 1)
        return position(point)

    monkeypatch.setattr(output, "cursorForPosition", layout_position)
    for level in (page.level_combo.findData("E"), 0):
        adjusted = False
        page.level_combo.setCurrentIndex(level)
        _finish(page, qt_application)
        assert adjusted and not page._updating_output
        assert output.textCursor().selectedText() == selected
        assert output.firstVisibleBlock().text() == top
        assert bar.value() - output.firstVisibleBlock().firstLineNumber() == offset
        assert not page.follow_btn.isChecked()


def test_level_rebuild_preserves_matching_reading_anchor_and_selection(page, qt_application):
    for index in range(1800):
        page._on_line(f"record {index:05d} " + "x" * 260, "E" if index % 2 else "I")
    page._flush_pending_lines()
    _finish(page, qt_application)
    cursor = QTextCursor(page.output.document().findBlockByNumber(1501))
    cursor.movePosition(QTextCursor.MoveOperation.Right, QTextCursor.MoveMode.KeepAnchor, 18)
    page.output.setTextCursor(cursor)
    page.output.verticalScrollBar().setValue(1401)
    page.output.horizontalScrollBar().setValue(100)
    anchor = page.output.firstVisibleBlock().text()
    selected = page.output.textCursor().selectedText()
    horizontal = page.output.horizontalScrollBar().value()
    page.level_combo.setCurrentIndex(page.level_combo.findData("E"))
    _finish(page, qt_application)
    assert page.output.firstVisibleBlock().text() == anchor
    assert page.output.textCursor().selectedText() == selected
    assert page.output.horizontalScrollBar().value() == horizontal
    assert not page.follow_btn.isChecked()


def test_arrival_between_slices_evicts_pending_and_rendered_records_in_order(
    page, qt_application,
):
    lines = _feed(page, page.MAX_BUFFER, prefix="old")
    page._flush_pending_lines()
    assert 0 < page.output.document().blockCount() < len(lines)
    newer = _feed(page, 1200, prefix="new")
    _finish(page, qt_application)
    assert page.output.toPlainText().splitlines() == lines[1200:] + newer
    assert len(page.entries) == page.output.document().blockCount() == page.MAX_BUFFER


def test_eviction_slice_does_not_claim_pending_matching_content_is_empty(page, qt_application):
    _feed(page, 256)
    page._flush_pending_lines()
    newer = _feed(page, page.MAX_BUFFER, prefix="replacement")
    page._flush_pending_lines()
    assert page._line_flush_timer.isActive()
    assert page.output.placeholderText() == ""
    assert page.export_action.isEnabled()
    _finish(page, qt_application)
    assert page.output.toPlainText().splitlines() == newer


@pytest.mark.parametrize("source", ["keyboard", "activation"])
def test_late_frontmost_query_cannot_replace_new_package(page, qt_application, monkeypatch, source):
    """旧应用查询即使已排队，也不能改写新输入、回切过滤或丢弃待显示记录。"""
    monkeypatch.setattr(LogcatWorker, "start", hold_logcat_worker)
    replies = iter(("com.example.old", "com.example.fresh"))
    monkeypatch.setattr(
        CurrentPackageWorker, "run", lambda worker: worker.package_ready.emit(next(replies)),
    )
    page._start()
    page.btn_get_pkg.click()
    query = page._pkg_worker
    assert query.wait(2000) and not page.btn_get_pkg.isEnabled()
    querying = page.status_bar.text()
    package = "com.example.new"
    if source == "keyboard":
        QTest.keyClicks(page.pkg_input, package)
    else:
        page.activate({"package_name": package})
    page._on_line("pending", "I")
    wait_until(qt_application, lambda: page._pkg_worker is None)
    assert page.pkg_input.text() == package
    assert page.btn_get_pkg.isEnabled() and page.status_bar.text() != querying
    assert page._stream_controller.visible_lines() == ("pending",)
    if source == "keyboard":
        assert page.worker.package == ""
        QTest.keyClick(page.pkg_input, Qt.Key.Key_Return)
    assert page.worker.package == package
    page.btn_get_pkg.click()
    wait_until(qt_application, lambda: page._pkg_worker is None)
    assert page.worker.package == page.pkg_input.text() == "com.example.fresh"
    assert page.btn_get_pkg.isEnabled() and page._task_supervisor.supervisor.active_count == 1


def test_package_switch_cancels_only_unrendered_old_generation(page, qt_application, monkeypatch):
    start_confirmed_logcat(page, monkeypatch)
    page._clear()
    _feed(page, 1800, prefix="old package")
    page._flush_pending_lines()
    displayed = page.output.toPlainText().splitlines()
    assert 0 < len(displayed) < 1800
    page._apply_package_filter("com.example.new")
    newer = _feed(page, 900, prefix="new package")
    _finish(page, qt_application)
    assert page.output.toPlainText().splitlines() == displayed + newer
    # 已取消的旧应用待绘制批次不应进入查找结果，正文仍保留新应用日志。
    page.keyword_input.setText("old package")
    _finish(page, qt_application)
    assert page.output.toPlainText().splitlines() == displayed + newer
    assert page._stream_controller.visible_lines() == tuple(displayed)


def test_package_switch_during_level_rebuild_keeps_history_but_drops_pending_duplicate(
    page, qt_application, monkeypatch,
):
    start_confirmed_logcat(page, monkeypatch)
    page._clear()
    history = _feed(page, 300, prefix="history")
    page._on_line("excluded on level change", "D")
    history += _feed(page, 300, prefix="history second")
    _finish(page, qt_application)
    page.keyword_input.setText("history")
    assert not page._line_flush_timer.isActive()
    page.level_combo.setCurrentIndex(page.level_combo.findData("I"))
    assert page._line_flush_timer.isActive()
    page._on_line(history[0], "I")
    page._apply_package_filter("com.example.new")
    _finish(page, qt_application)
    assert page.search.counter.text() == "1/600"
    assert page.output.toPlainText().splitlines() == history
    page.keyword_input.clear()
    _finish(page, qt_application)
    assert page.output.toPlainText().splitlines() == history


def test_user_scroll_during_rebuild_supersedes_saved_reading_position(page, qt_application):
    expected = _feed(page, 900, level="E")
    page._on_line("excluded on level change", "D")
    expected += _feed(page, 900, prefix="second", level="E")
    page._flush_pending_lines()
    _finish(page, qt_application)
    page.output.verticalScrollBar().setValue(1400)
    page.level_combo.setCurrentIndex(page.level_combo.findData("E"))
    assert page._line_flush_timer.isActive()
    page.output.verticalScrollBar().setValue(4)
    anchor = page.output.firstVisibleBlock().text()
    cursor = QTextCursor(page.output.document().findBlockByNumber(5))
    cursor.movePosition(QTextCursor.MoveOperation.Right, QTextCursor.MoveMode.KeepAnchor, 8)
    page.output.setTextCursor(cursor)
    expected += _feed(page, 3, prefix="arrived during rebuild", level="E")
    _finish(page, qt_application)
    assert page.output.toPlainText().splitlines() == expected
    assert page.output.firstVisibleBlock().text() == anchor
    assert page.output.textCursor().selectedText() == "record 0"
    assert page._unseen_lines == 3


@pytest.mark.parametrize("start_wrapped", [False, True])
@pytest.mark.parametrize("select", [False, True])
def test_window_transition_preserves_paused_record_and_reverse_selection(
    page, qt_application, monkeypatch, start_wrapped, select,
):
    """换行前先记录视口，不能把 Qt 重排后显露的尾部光标误当成阅读位置。"""
    monkeypatch.setattr(QAccessible, "isActive", staticmethod(lambda: False))
    monkeypatch.setattr(LogWindow, "CHAR_LIMIT", 100000)
    if start_wrapped:
        page.wrap_action.trigger()
    rows = [(f"{i:05} " + "x" * 367, "I", 9) for i in range(1800)]
    page._stream_controller._append_lines(rows)
    _finish(page, qt_application)
    output = page.output
    document = output.document()
    bar = output.verticalScrollBar()
    bar.setValue(document.findBlockByNumber(850).firstLineNumber())
    qt_application.processEvents()
    if select:
        block = document.findBlockByNumber(853)
        cursor = QTextCursor(block)
        cursor.setPosition(block.position() + 5)
        cursor.setPosition(block.position(), QTextCursor.MoveMode.KeepAnchor)
        output.setTextCursor(cursor)
    bar.setValue(document.findBlockByNumber(850).firstLineNumber() + int(start_wrapped))
    qt_application.processEvents()
    assert output.firstVisibleBlock().text() == rows[850][0]
    page.keyword_input.setFocus()
    assert page.focusWidget() is page.keyword_input
    for wrapped in (not start_wrapped, start_wrapped):
        page.wrap_action.trigger()
        _finish(page, qt_application)
        qt_application.processEvents()
        assert page.focusWidget() is page.keyword_input
        assert not page.follow_action.isChecked() and (output.windowed is None) == wrapped
        assert output.firstVisibleBlock().text() == rows[850][0]
        assert output.horizontalScrollBar().value() == 0
        assert bar.value() - output.firstVisibleBlock().firstLineNumber() == int(
            wrapped and start_wrapped
        )
        assert output.textCursor().hasSelection() == select
        if select:
            assert output.textCursor().anchor() > output.textCursor().position()
            assert output.createMimeDataFromSelection().text() == "00853"


def test_full_buffer_crosses_window_threshold_after_eviction(page, qt_application, monkeypatch):
    """等淘汰与显示快照对齐后分窗，仍可查找，复制保留的反向选区，导出待绘原文。"""
    monkeypatch.setattr(QAccessible, "isActive", staticmethod(lambda: False))
    monkeypatch.setattr(LogWindow, "CHAR_LIMIT", 60000)
    stream, output = page._stream_controller, page.output
    stream.resize_buffer(800)
    rows = [(f"{i:05} " + "x" * 56, "I", 9) for i in range(800)]
    rows[422] = ("mark\xa0🌐\u2029x", "I", 9)
    stream._append_lines(rows)
    _finish(page, qt_application)
    assert output.windowed is None
    page.keyword_input.setText("mark")
    block = output.document().findBlockByNumber(422)
    cursor = QTextCursor(block)
    cursor.setPosition(block.position() + block.length() - 1)
    cursor.setPosition(block.position(), QTextCursor.MoveMode.KeepAnchor)
    output.setTextCursor(cursor)
    output.verticalScrollBar().setValue(420)
    for i in range(30):
        row = (f"mark {i} " + "y" * 800, "I", 9)
        rows = rows[1:] + [row]
        stream._append_lines([row])
        assert output.createMimeDataFromSelection().text() == "mark 🌐\nx"
        assert stream.visible_lines()[-1] == row[0]
        page._flush_pending_lines()
    _finish(page, qt_application)
    assert output.windowed is not None
    assert not page.follow_action.isChecked() and output.firstVisibleBlock().text() == rows[390][0]
    assert output.textCursor().anchor() > output.textCursor().position()
    assert output.createMimeDataFromSelection().text() == "mark 🌐\nx"
    assert page.search.current == 1 and page.search.total == 31
    assert stream.visible_lines() == tuple(row[0] for row in rows if "mark" in row[0])
    output.selectAll()
    expected = "\n".join(row[0] for row in rows).replace("\u2029", "\n").replace("\xa0", " ")
    assert output.createMimeDataFromSelection().text() == output.toPlainText() == expected


def test_wrap_during_eviction_preserves_unread_and_accepts_later_scroll(
    page, qt_application, monkeypatch,
):
    """换行不是筛选。保留已计数和待绘的新行，重排期间的手动阅读取代原来的目标。"""
    monkeypatch.setattr(QAccessible, "isActive", staticmethod(lambda: False))
    monkeypatch.setattr(LogWindow, "CHAR_LIMIT", 100000)
    stream, output = page._stream_controller, page.output
    stream.resize_buffer(1800)
    rows = [(f"{i:05} " + "x" * 219, "I", 9) for i in range(1800)]
    stream._append_lines(rows)
    _finish(page, qt_application)
    output.verticalScrollBar().setValue(850)
    stream._append_lines([("one", "I", 9)])
    page._flush_pending_lines()
    assert page._unseen_lines == 1
    stream._append_lines([("two", "I", 9)])
    assert page._pending_evicted_visible == 1
    page.wrap_action.trigger()
    _finish(page, qt_application)
    assert output.firstVisibleBlock().text() == rows[850][0]
    assert page._unseen_lines == 2
    page.wrap_action.trigger()
    assert page._pending_count
    output.verticalScrollBar().setValue(7)
    stream._append_lines([("three", "I", 9)])
    _finish(page, qt_application)
    assert output.firstVisibleBlock().text() == rows[9][0]
    assert page._unseen_lines == 3 and not page.follow_action.isChecked()


def test_large_log_view_retains_full_text_across_pages_and_reclaims_body(
    page, qt_application, monkeypatch,
):
    """大日志只在当前窗口排版。复制、切页、筛选和换行仍保留原始记录及选区方向。"""
    monkeypatch.setattr(QAccessible, "isActive", staticmethod(lambda: False))
    page.set_logcat_max_lines(12000)
    page.show()
    rows = [
        (f"{n:05} 设备🌐 " + ("中间命中" if n == 6060 else "") + "." * 224,
         "W" if n % 4 else "I", 7)
        for n in range(12000)
    ]
    stream = page._stream_controller
    for i in range(0, len(rows), 100):
        stream._append_lines(rows[i:i + 100])
    _finish(page, qt_application)
    output = page.output
    document = output.document()
    whole = "\n".join(r[0] for r in rows)
    assert output.toPlainText() == whole
    assert document.blockCount() == len(rows)
    assert document.characterCount() < len(whole) // 2
    for n in (1000, 10000, 800, 7100):
        output.verticalScrollBar().setValue(n)
        qt_application.processEvents()
        top = output.firstVisibleBlock()
        assert top.blockNumber() == n and top.text() == rows[n][0]
    output.selectAll()
    if qt_application.platformName() == "offscreen":
        output.copy()
        assert qt_application.clipboard().text() == whole
    assert output.createMimeDataFromSelection().text() == whole
    cursor = QTextCursor(document.findBlockByNumber(7100))
    cursor.setPosition(cursor.position() + 5)
    output.setTextCursor(cursor)
    output.verticalScrollBar().setValue(1000)
    qt_application.processEvents()
    cursor = output.textCursor()
    cursor.setPosition(
        document.findBlockByNumber(1000).position() + 3, QTextCursor.MoveMode.KeepAnchor,
    )
    output.setTextCursor(cursor)
    selected = "\n".join(r[0] for r in rows[1000:7101])
    assert output.createMimeDataFromSelection().text() == selected[3:selected.rfind("\n") + 6]
    assert output.textCursor().anchor() > output.textCursor().position()
    page.keyword_input.setText("中间命中")
    wait_until(qt_application, lambda: page.search.total == 1 and not page.search.indexing)
    assert output.textCursor().block().text() == rows[6060][0]
    assert stream.visible_lines() == (rows[6060][0],)
    page.level_combo.setCurrentIndex(page.level_combo.findData("W"))
    _finish(page, qt_application)
    assert output.toPlainText() == "\n".join(r[0] for r in rows if r[1] == "W")
    page.level_combo.setCurrentIndex(0)
    _finish(page, qt_application)
    page.wrap_action.trigger()
    _finish(page, qt_application)
    assert output.toPlainText() == document.toPlainText() == whole
    page.wrap_action.trigger()
    _finish(page, qt_application)
    assert output.toPlainText() == whole
    page.set_logcat_max_lines(8000)
    _finish(page, qt_application)
    stream._append_lines([("new", "W", 7)])
    _finish(page, qt_application)
    assert output.toPlainText() == "\n".join([*(r[0] for r in rows[-7999:]), "new"])
    page._clear()
    assert output.toPlainText() == ""


def test_windowed_eviction_freezes_display_and_accessibility_restores_native_text(
    page, qt_application, monkeypatch,
):
    """淘汰已发生而屏幕尚未提交时，仍能复制原选区。无障碍激活后恢复逐字浏览。"""
    active = [False]
    monkeypatch.setattr(QAccessible, "isActive", staticmethod(lambda: active[0]))
    monkeypatch.setattr(LogWindow, "CHAR_LIMIT", 6000)
    page.set_logcat_max_lines(8000)
    page.show()
    rows = [("" if i % 10 == 0 else f"old {i} 🤖", "W", 9) for i in range(8000)]
    stream, output = page._stream_controller, page.output
    for i in range(0, len(rows), 100):
        stream._append_lines(rows[i:i + 100])
    _finish(page, qt_application)
    assert output.windowed is not None
    output.selectAll()
    stream._append_lines([("tail", "W", 9)] * 100)
    assert output.createMimeDataFromSelection().text() == "\n".join(r[0] for r in rows)
    _finish(page, qt_application)
    expected = "\n".join([*(r[0] for r in rows[100:]), *(["tail"] * 100)])
    assert output.toPlainText() == expected
    active[0] = True
    output.viewport().update()
    wait_until(
        qt_application, lambda: output.windowed is None and not page._line_flush_timer.isActive(),
    )
    assert output.document().toPlainText() == expected


@pytest.mark.parametrize("windowed", [False, True])
def test_ios_masked_sender_uses_committed_levels_during_eviction_and_filtering(
    qt_application, monkeypatch, windowed,
):
    from gui.features.logcat.ios_worker import IOSAppQueryWorker, IOSLogWorker

    monkeypatch.setattr(IOSAppQueryWorker, "start", lambda _: None)
    monkeypatch.setattr(QAccessible, "isActive", staticmethod(lambda: False))
    monkeypatch.setattr(LogWindow, "CHAR_LIMIT", 1 if windowed else 2_000_000)
    identity = "a" * 40
    page = LiveLogcatPage(device_ip="ios:synthetic", ios_udid=identity)
    worker = IOSLogWorker(identity)
    output = page.output

    def color(row):
        cursor = QTextCursor(output.document().findBlockByNumber(row))
        output.setTextCursor(cursor)
        output.ensureCursorVisible()
        output.viewport().grab()
        block = output.document().findBlockByNumber(row)
        span, = block.layout().formats()
        assert span.length == block.length() - 1
        return span.format.foreground().color().name()

    try:
        page.resize(760, 540)
        page.activate()
        page.show()
        page.set_logcat_max_lines(8000)
        qt_application.processEvents()
        lines = worker._filtered_batch([
            (0, f"Dec 7 10:00:01 {identity}[7] <Error>: customer 🌐"),
            (0, "continuation"),
        ])
        assert identity not in repr(lines)
        stream = page._stream_controller
        stream._append_lines(lines.lines, lines.ios_processes)
        stream._append_lines([("ordinary", "I", 42)] * 7998)
        _finish(page, qt_application)
        assert (output.windowed is not None) is windowed
        page.highlighter.set_theme({"E": "#c03050", "I": "#008800", "U": "#cccccc"})
        assert color(0) == color(1) == "#c03050"
        stream._append_lines([("new", "W", 7)] * 2)
        assert page._pending_evicted_visible == 2
        page.highlighter.set_theme({"E": "#aa0033", "I": "#118811", "W": "#ffee33"})
        assert color(0) == "#aa0033"
        _finish(page, qt_application)
        assert color(0) == "#118811" and color(7999) == "#ffee33"
        page.level_combo.setCurrentIndex(page.level_combo.findData("W"))
        _finish(page, qt_application)
        assert output.blockCount() == 2 and color(0) == "#ffee33"
        assert page.entries.export_snapshot().lines(0, 2) == ["new", "new"]
    finally:
        page.close()
        qt_application.processEvents()
