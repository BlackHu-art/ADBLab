"""Logcat 交互反馈与正文边界回归，不启动设备命令。"""

import threading
from unittest.mock import Mock

import pytest
from PySide6.QtCore import QEvent, QObject, QPoint, Qt
from PySide6.QtGui import QFont, QIcon, QTextCursor
from PySide6.QtTest import QSignalSpy, QTest
from qfluentwidgets import themeColor

from core.exec import ProcessRunner
from core.tasks.supervision import StopDisposition, TaskStopResult
from gui.dialogs.live_logcat import LiveLogcatPage, LogcatBatch, LogcatWorker
from gui.dialogs.live_logcat_worker import LogcatTermination, LogcatTerminationKind
from gui.features.logcat.ios_worker import IOSLogWorker
from gui.styles import BaseStyles, FontRole
from tests.test_phase2_live_logcat_gate import (
    FakeProcess,
    FakeQtTaskSupervisor,
    StreamingProcess,
    hold_logcat_worker,
    start_confirmed_logcat,
)
from tests.ui_geometry_helpers import wait_until

pytestmark = pytest.mark.ui


class PaintCounter(QObject):
    def __init__(self, widget):
        super().__init__(widget)
        self.count = 0
        widget.installEventFilter(self)

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.Paint:
            self.count += 1
        return False


@pytest.mark.parametrize("failure", [
    "android_missing", "ios_missing", "ios_wrong_target", "android_offline", "android_pid",
])
def test_restart_failure_keeps_history_and_filter_until_a_real_log_arrives(
    qt_application, monkeypatch, failure,
):
    ios = failure.startswith("ios")
    target = "a" * 40 if ios else None
    old = "Dec 7 10:00:01 Old[7] <Info>: kept"
    new = "Dec 7 10:00:02 New[9] <Info>: kept" if ios else "08-25 12:00:00.000 9 9 I Tag: kept"
    page = LiveLogcatPage(device_ip="demo", ios_udid=target, task_supervisor=FakeQtTaskSupervisor())
    stream = page._stream_controller
    monkeypatch.setattr(IOSLogWorker, "_capture_command", lambda worker: ["synthetic"])
    original_start = threading.Thread.start

    def fail_pid_start(thread):
        if thread.name.startswith("live-logcat-pid-"):
            raise RuntimeError("synthetic")
        original_start(thread)

    def failed_process(*args, **kwargs):
        if failure.endswith("missing"):
            raise FileNotFoundError
        lines = {
            "ios_wrong_target": [f"[connected:{'b' * 40}]", new],
            "android_offline": ["adb: error: device offline", "tool E/Tag: detail"],
            "android_pid": [new],
        }
        return FakeProcess(lines[failure], returncode=1)

    try:
        page.activate()
        page._on_line(old, "I", 7)
        page._on_line("Dec 7 10:00:02 Other[8] <Info>: context", "I", 8)
        page._flush_pending_lines()
        if ios:
            page._apply_package_filter("Old")
            page.pkg_input.setText("New")
        page.keyword_input.setText("kept")
        before = page.output.toPlainText()
        assert stream.visible_lines() == (old,) and page.search.total == 1
        with monkeypatch.context() as patch:
            patch.setattr(ProcessRunner, "start", failed_process)
            if failure == "android_pid":
                patch.setattr(threading.Thread, "start", fail_pid_start)
            page._start()
            wait_until(qt_application, lambda: page.worker is None)
        assert page.task_snapshot().state == "failed"
        assert not page._task_supervisor.supervisor.active_count
        assert len(page.entries) == 2 and page.output.toPlainText() == before
        assert page.search.total == 1 and stream.visible_lines() == (old,)
        assert page.export_action.isEnabled() and page.start_action.isEnabled()
        if ios:
            assert stream._ios_process == "Old"
            assert tuple(sender for _, _, sender in page.entries.records(0, 2)) == ("Old", "Other")

        lines = ["unknown"] * 201 + [new, "continued"]
        monkeypatch.setattr(ProcessRunner, "start", lambda *a, **kw: FakeProcess(lines))
        page.deactivate()
        page._start()
        wait_until(qt_application, lambda: page.worker is None)
        assert page.search.total == 1 and stream.visible_lines() == (new,)
        if ios:
            assert stream._ios_process == "New"
            assert tuple(sender for _, _, sender in page.entries.records(0, 2)) == ("New", "New")
        page.activate()
        wait_until(qt_application, lambda: not page._line_flush_timer.isActive())
        assert page.output.toPlainText().splitlines() == [
            new, "Dec 7 10:00:02 New[9] <Info>: continued" if ios else "continued",
        ]
    finally:
        page.close()


@pytest.mark.parametrize("stop", ["page", "request", "force"])
@pytest.mark.parametrize("clear", [False, True])
def test_unconfirmed_capture_acknowledges_late_batch_after_stop(
    qt_application, monkeypatch, clear, stop,
):
    process = StreamingProcess()
    ready = threading.Event()

    def start(runner, key, *args, **kwargs):
        runner._procs[key] = process
        return process

    monkeypatch.setattr(ProcessRunner, "start", start)
    page = LiveLogcatPage(device_ip="demo", task_supervisor=FakeQtTaskSupervisor())
    page._on_line("previous", "I", 7)
    page._flush_pending_lines()
    page._start()
    worker = page.worker
    try:
        worker.lines_ready.connect(lambda _: ready.set(), Qt.ConnectionType.DirectConnection)
        wait_until(qt_application, lambda: page.task_snapshot().state == "running")
        assert page.output.toPlainText() == "previous"
        if clear:
            page._clear()
        process.stdout.feed("08-25 12:00:00.000 9 9 I Tag: late")
        assert ready.wait(1) and worker._inflight_batches == 1
        if stop == "page":
            page._stop()
            assert page._task_supervisor.stop_requests == [page._supervisor_task_id]
            qt_application.processEvents()
            assert not worker._inflight_batches
        if stop == "force":
            worker.force_stop(0.2)
        else:
            worker.request_stop()
        wait_until(qt_application, lambda: page.worker is None)
        assert not worker._inflight_batches
        assert page._stream_controller.visible_lines() == (() if clear else ("previous",))
        assert page.task_snapshot().state == "cancelled" and page.start_action.isEnabled()
    finally:
        if page.worker is not None:
            worker.request_stop()
            wait_until(qt_application, lambda: page.worker is None)
        page.close()


def test_capture_raised_after_thread_started_keeps_ownership_until_release(
    qt_application, monkeypatch,
):
    def started_then_failed(worker):
        hold_logcat_worker(worker)
        raise RuntimeError("synthetic")

    adapter = FakeQtTaskSupervisor()
    page = LiveLogcatPage(device_ip="demo", task_supervisor=adapter)
    monkeypatch.setattr(LogcatWorker, "start", started_then_failed)
    page._on_line("previous", "I")
    page._start()
    worker = page.worker
    try:
        task = page.task_snapshot()
        assert task.state == "failed" and task.resource_owned
        assert adapter.stop_requests == [task.revision] and adapter.supervisor.active_count == 1
        assert not page.start_action.isEnabled()
        worker._inflight_batches = 1
        page._on_lines(worker, LogcatBatch((("W/Tag: late", "W", 0),), first_record=0))
        assert not worker._inflight_batches
        assert page._stream_controller.visible_lines() == ("previous",)
        page._on_task_stopped(TaskStopResult(
            task.revision, page._supervisor_owner_id, StopDisposition.GRACEFUL,
        ))
        worker._finished_event.set()
        worker.finished.emit()
        wait_until(qt_application, lambda: page.worker is None)
        assert page.task_snapshot().state == "failed" and not adapter.supervisor.active_count
        assert page.start_action.isEnabled() and page.status_bar.compactText() == "启动失败"
    finally:
        if page.worker is not None:
            worker._finished_event.set()
            page._on_worker_finished(worker)
        page.close()


def test_ios_pending_filter_change_preserves_original_view_and_export_snapshot(
    qt_application, monkeypatch, tmp_path,
):
    page = LiveLogcatPage(
        device_ip="demo", ios_udid="a" * 40, task_supervisor=FakeQtTaskSupervisor(),
    )
    stream = page._stream_controller
    monkeypatch.setattr(IOSLogWorker, "start", hold_logcat_worker)
    first = "Dec 7 10:00:01 Old[7] <Info>: target"
    second = "Dec 7 10:00:02 New[9] <Info>: target"
    destination = tmp_path / "snapshot.txt"
    page._on_line(first, "I", 7)
    page._on_line(second, "I", 9)
    page._apply_package_filter("Old")
    page.keyword_input.setText("target")
    page.pkg_input.setText("Another")
    page._start()
    worker = page.worker

    def choose(*_args):
        assert stream.visible_lines() == (first,)
        page._apply_package_filter("New")
        assert stream._ios_process == "Old" and worker.package == "New"
        worker._inflight_batches = 2
        row = ((second, "I", 9),)
        page._on_lines(worker, LogcatBatch(row, generation=0, first_record=0))
        assert stream.visible_lines() == (first,) and worker._inflight_batches == 1
        page._on_lines(worker, LogcatBatch(row, generation=1, first_record=0))
        assert stream.visible_lines() == (second,) and not worker._inflight_batches
        assert stream._ios_process == "New" and len(page.entries) == 1
        return str(destination), ""

    monkeypatch.setattr("gui.features.logcat.stream.QFileDialog.getSaveFileName", choose)
    try:
        page._export()
        wait_until(qt_application, lambda: stream._export_worker is None and destination.exists())
        assert destination.read_text(encoding="utf-8").splitlines() == [first]
        assert stream.visible_lines() == (second,) and page.export_action.isEnabled()
    finally:
        worker._finished_event.set()
        page._on_worker_finished(worker)
        page.close()


def test_start_feedback_precedes_worker_dispatch(qt_application, monkeypatch):
    page = LiveLogcatPage(device_ip="demo", task_supervisor=FakeQtTaskSupervisor())
    statuses = []
    monkeypatch.setattr(LogcatWorker, "start", lambda _worker: statuses.append(
        page.status_bar.compactText()
    ))
    try:
        page._start()
        assert statuses == ["启动中"]
        assert not page.start_action.isEnabled()
        assert page.stop_action.isEnabled()
    finally:
        if page.worker is not None:
            page.worker._finished_event.set()
            page._on_worker_finished(page.worker)
        page.close()


@pytest.mark.parametrize("notification", ["status", "batch", "dropped"])
def test_stopping_feedback_survives_queued_capture_messages(
    qt_application, monkeypatch, notification,
):
    page = LiveLogcatPage(device_ip="demo", task_supervisor=FakeQtTaskSupervisor())
    try:
        start_confirmed_logcat(page, monkeypatch)
        page._clear()
        worker = page.worker
        page._stop()
        if notification == "status":
            page._on_worker_status(worker, "正在采集")
        elif notification == "batch":
            acknowledgements = []
            monkeypatch.setattr(worker, "acknowledge_batch", lambda: acknowledgements.append(True))
            page._on_lines(worker, LogcatBatch((("last line", "I", 0),), dropped_before=1))
            page._flush_pending_lines()
            assert page.output.toPlainText() == "last line"
            assert acknowledgements == [True]
        else:
            page._on_dropped(worker, 1)
        assert page.status_bar.compactText() == "停止中"
        assert not page.stop_action.isEnabled()
    finally:
        if page.worker is not None:
            page.worker._finished_event.set()
            page._on_worker_finished(page.worker)
        page.close()


@pytest.mark.parametrize("disposition", [StopDisposition.TIMED_OUT, StopDisposition.FAILED])
def test_late_termination_keeps_explicit_stop_result(qt_application, monkeypatch, disposition):
    adapter = FakeQtTaskSupervisor()
    page = LiveLogcatPage(device_ip="demo", task_supervisor=adapter)
    monkeypatch.setattr(LogcatWorker, "start", hold_logcat_worker)
    try:
        page._start()
        worker = page.worker
        page._stop()
        page._on_task_stopped(TaskStopResult(
            page._supervisor_task_id, page._supervisor_owner_id, disposition,
        ))
        status = page.status_bar.text()
        page._on_worker_terminated(worker, LogcatTermination(LogcatTerminationKind.CANCELLED))
        assert page.status_bar.text() == status
        worker._finished_event.set()
        page._on_worker_finished(worker)
        assert page.worker is None
        assert page.start_action.isEnabled()
    finally:
        if page.worker is not None:
            page.worker._finished_event.set()
            page._on_worker_finished(page.worker)
        page.close()


def test_failed_stop_can_retry_only_the_same_capture(qt_application, monkeypatch):
    """明确清理失败允许原任务重试，不能重复提交或重新开始采集。"""
    adapter = FakeQtTaskSupervisor()
    page = LiveLogcatPage(device_ip="demo", task_supervisor=adapter)
    monkeypatch.setattr(LogcatWorker, "start", hold_logcat_worker)
    try:
        page._start()
        task = page.task_snapshot()
        owner = page._supervisor_owner_id
        page.toggle_capture()
        page._on_task_stopped(TaskStopResult(task.revision, owner, StopDisposition.FAILED))
        page._on_worker_status(page.worker, "正在采集")
        page._sync_device_actions()
        assert page.status_bar.compactText() == "清理失败"
        assert page.capture_action.isEnabled() and not page.start_action.isEnabled()
        assert page.start_btn.accessibleName() == "重试停止"
        assert page.task_snapshot().stop_enabled
        assert not page.request_task_stop("old")
        page.toggle_capture()
        assert not page.request_task_stop(task.revision)
        assert page.task_snapshot().state == "stopping"
        page._on_task_stopped(TaskStopResult(task.revision, owner, StopDisposition.FAILED))
        assert page.request_task_stop(task.revision)
        assert adapter.stop_requests == [task.revision] * 3
        page._on_task_stopped(TaskStopResult(task.revision, owner, StopDisposition.GRACEFUL))
        assert not page.capture_action.isEnabled()
        page.worker._finished_event.set()
        page._on_worker_finished(page.worker)
        assert page.task_snapshot().state == "cancelled"
        assert page.start_action.isEnabled()
    finally:
        if page.worker is not None:
            page.worker._finished_event.set()
            page._on_worker_finished(page.worker)
        page.close()


@pytest.fixture
def release_page(qt_application, monkeypatch):
    """只替换设备线程的启动，保留真实排队信号和页面回收屏障。"""
    from gui.features.logcat.worker import CurrentPackageWorker

    def hold_query(worker):
        # 明确模拟运行到 finished 的查询，不能把未启动的空调用当作占用中的线程。
        done = threading.Event()
        worker.isRunning = lambda: not done.is_set()
        worker.finished.connect(done.set, Qt.ConnectionType.DirectConnection)

    monkeypatch.setattr(CurrentPackageWorker, "start", hold_query)
    monkeypatch.setattr(LogcatWorker, "start", hold_logcat_worker)
    page = LiveLogcatPage(
        device_ip="demo", ios_udid="a" * 40, task_supervisor=FakeQtTaskSupervisor(),
    )
    joined = Mock(return_value=False)
    yield page, joined
    joined.return_value = True
    if page._pkg_worker is not None:
        page._pkg_worker.finished.emit()
        page._on_pkg_worker_finished(page._pkg_worker)
    if page.worker is not None:
        page.worker._finished_event.set()
        page._on_worker_finished(page.worker)
    page.close()


@pytest.mark.parametrize("transition", ["start", "finish", "steady"])
def test_query_join_survives_capture_transition(
    release_page, qt_application, monkeypatch, transition,
):
    """查询与采集同页独立收尾，不能互相撤销或维持对方的轮询。"""
    page, joined = release_page
    if transition != "start":
        page._start()
    page.btn_get_pkg.click()
    probe = page._pkg_worker
    monkeypatch.setattr(probe, "wait", joined)
    probe.finished.emit()
    wait_until(qt_application, page._worker_release_timer.isActive)
    if transition == "finish":
        page.worker._finished_event.set()
        page.worker.finished.emit()
        wait_until(qt_application, lambda: page.worker is None)
    elif transition == "start":
        page._start()
    page._sync_device_actions()
    assert page._worker_release_timer.isActive()
    assert not page.btn_get_pkg.isEnabled() and not page.choose_app_action.isEnabled()
    joined.return_value = True
    wait_until(qt_application, lambda: page._pkg_worker is None)
    assert not page._worker_release_timer.isActive()
    assert page.btn_get_pkg.isEnabled() and page.choose_app_action.isEnabled()
    page.btn_get_pkg.click()
    assert page._pkg_worker is not None and page._pkg_worker is not probe


def test_capture_join_cannot_replace_worker_or_release_unfinished_query(
    release_page, qt_application, monkeypatch,
):
    page, joined = release_page
    page._start()
    capture = page.worker
    page.btn_get_pkg.click()
    query = page._pkg_worker
    monkeypatch.setattr(capture, "wait", joined)
    capture._finished_event.set()
    capture.finished.emit()
    wait_until(qt_application, page._worker_release_timer.isActive)
    page._sync_device_actions()
    assert not page.start_action.isEnabled()
    page._start()
    assert page.worker is capture
    joined.return_value = True
    wait_until(qt_application, lambda: page.worker is None)
    assert page.start_action.isEnabled()
    assert page._pkg_worker is query
    query.finished.emit()
    wait_until(qt_application, lambda: page._pkg_worker is None)


@pytest.mark.parametrize("reused", [None, "capture", "query"])
def test_late_finished_from_deleted_sender_cannot_consume_new_session(
    release_page, qt_application, monkeypatch, reused,
):
    page, _ = release_page
    page._start()
    page.btn_get_pkg.click()
    old_capture, old_query = page.worker, page._pkg_worker
    old_capture.lines_ready.emit(LogcatBatch((("old", "I", 1),), first_record=0))
    old_capture._finished_event.set()
    old_capture.finished.emit()
    old_query.finished.emit()
    # 已排队的调用可能晚于原发送者的析构。新对象还可能复用旧对象的原生地址。
    assert page._release_logcat_worker(old_capture)
    assert page._release_pkg_worker(old_query)
    for worker in (old_capture, old_query):
        qt_application.sendPostedEvents(worker, QEvent.Type.DeferredDelete)

    page._start()
    page.btn_get_pkg.click()
    capture, query = page.worker, page._pkg_worker
    assert capture is not None and query is not None
    if reused:
        replacement = capture if reused == "capture" else query
        monkeypatch.setattr(page, "sender", lambda: replacement)
    qt_application.processEvents()
    assert not page.entries
    assert page.worker is capture and page._pkg_worker is query
    assert not page._worker_release_timer.isActive()


@pytest.mark.parametrize("kind,state", [
    (LogcatTerminationKind.START_FAILED, "failed"),
    (LogcatTerminationKind.UNEXPECTED_EXIT, "failed"),
    (LogcatTerminationKind.CANCELLED, "cancelled"),
])
def test_queued_terminal_state_survives_worker_release(release_page, qt_application, kind, state):
    page, _ = release_page
    page._start()
    previous = page.task_snapshot()
    page.worker.terminated.emit(LogcatTermination(kind))
    page.worker._finished_event.set()
    page.worker.finished.emit()
    wait_until(qt_application, lambda: page.worker is None)
    snapshot = page.task_snapshot()
    assert snapshot.state == state and not snapshot.resource_owned
    assert snapshot.revision == previous.revision
    page._start()
    assert page.task_snapshot().revision != previous.revision
    assert page.task_snapshot().state == "starting"


def test_small_cache_increment_schedules_ring_repaint(qt_application):
    page = LiveLogcatPage(device_ip="demo")
    page.resize(980, 600)
    page.show()
    try:
        page.entries.append([("line", "I", 0)] * 1000, ())
        page._stream_controller._refresh_reading_status()
        QTest.qWait(100)
        counter = PaintCounter(page.cache_ring)
        page.entries.append([("small increment", "I", 0)], ())
        page._stream_controller._refresh_reading_status()
        QTest.qWait(30)
        assert page.cache_ring.value() == 1001
        assert counter.count > 0
    finally:
        page.close()


@pytest.mark.parametrize("font_size", [12, 22])
@pytest.mark.parametrize("theme", ["Light", "Dark"])
def test_embedded_log_alignment_and_edge_scrollbars(qt_application, monkeypatch, font_size, theme):
    monkeypatch.setattr(BaseStyles, "font_for_role", classmethod(
        lambda _cls, role, size=None: QFont(
            "Consolas" if role in (FontRole.LOG, FontRole.MONO) else "Microsoft YaHei",
            size or font_size,
        )
    ))
    BaseStyles.switch_theme(theme)
    page = LiveLogcatPage(device_ip="demo")
    page.set_workspace_embedded(True)
    page.resize(980, 650)
    page.show()
    try:
        for embedded in (False, True):
            page.set_workspace_embedded(embedded)
            assert page.output.viewportMargins().left() == (20 if embedded else 14)
            assert page.output.viewportMargins().right() == (20 if embedded else 14)
        page.output.setPlainText("\n".join(
            f"line {index} " + "content " * 120 for index in range(100)
        ))
        qt_application.processEvents()
        cursor = QTextCursor(page.output.document())
        cursor.movePosition(QTextCursor.MoveOperation.Start)
        text_left = page.output.viewport().mapTo(page, page.output.cursorRect(cursor).topLeft()).x()
        controls_left = page._level_label.mapTo(page, QPoint()).x()
        viewport_right = page.output.viewport().mapTo(
            page, page.output.viewport().rect().topRight(),
        ).x()
        assert page.output.geometry().left() == 0
        assert page.output.geometry().right() == page.width() - 1
        assert text_left == page.width() - 1 - viewport_right == 20
        assert controls_left == text_left
        vertical = page.output.scrollDelegate.vScrollBar
        horizontal = page.output.scrollDelegate.hScrollBar
        assert vertical.isVisible()
        assert horizontal.isVisible()
        assert page.width() - vertical.mapTo(page, vertical.rect().topRight()).x() <= 2
        assert page.height() - horizontal.mapTo(page, horizontal.rect().bottomLeft()).y() <= 2
        for button in (page.follow_btn, page.wrap_btn):
            QTest.mouseClick(button, Qt.MouseButton.LeftButton)
            assert not button.property("adblabKeyboardFocus")
            assert button.property("adblabKeyboardFocusOnly")
    finally:
        page.close()


@pytest.mark.parametrize("name", ["follow", "wrap"])
def test_reading_switch_retains_keyboard_feedback_and_single_dispatch(qt_application, name):
    page = LiveLogcatPage(device_ip="demo")
    page.resize(980, 650)
    page.show()
    try:
        qt_application.processEvents()
        button = getattr(page, f"{name}_btn")
        action = getattr(page, f"{name}_action")
        spy = QSignalSpy(action.triggered)
        before = action.isChecked()
        button.setFocus(Qt.FocusReason.TabFocusReason)
        qt_application.processEvents()
        assert button.hasFocus()
        assert button.property("adblabKeyboardFocus")
        QTest.keyClick(button, Qt.Key.Key_Space)
        assert spy.count() == 1
        assert button.isChecked() == action.isChecked() == (not before)
        QTest.mouseClick(button, Qt.MouseButton.LeftButton)
        assert spy.count() == 2
        assert button.isChecked() == action.isChecked() == before
        assert not button.property("adblabKeyboardFocus")
    finally:
        page.close()


@pytest.mark.parametrize("theme", ["Light", "Dark"])
def test_horizontal_scrollbar_fades_out_after_pointer_leaves(qt_application, theme):
    BaseStyles.switch_theme(theme)
    page = LiveLogcatPage(device_ip="demo")
    page.set_workspace_embedded(True)
    page.resize(860, 500)
    page.show()
    try:
        page.output.setPlainText("long log " * 300)
        qt_application.processEvents()
        bar = page.output.scrollDelegate.hScrollBar
        native = page.output.horizontalScrollBar()
        assert native.maximum() > 0
        QTest.mouseMove(page.pkg_input, page.pkg_input.rect().center())
        wait_until(qt_application, lambda: bar.handle.opacity == 0)
        QTest.mouseMove(bar, bar.handle.geometry().center())
        wait_until(qt_application, lambda: bar.handle.opacity == 1)
        origin = bar.handle.geometry().center()
        QTest.mousePress(bar, Qt.MouseButton.LeftButton, pos=origin)
        QTest.mouseMove(bar, origin + QPoint(60, 0))
        QTest.mouseRelease(bar, Qt.MouseButton.LeftButton, pos=origin + QPoint(60, 0))
        assert native.value() > 0
        position = native.value()
        QTest.mouseMove(page.pkg_input, page.pkg_input.rect().center())
        wait_until(qt_application, lambda: bar.handle.opacity == 0)
        assert native.value() == position
        page.wrap_btn.click()
        qt_application.processEvents()
        assert not bar.isVisible()
        page.wrap_btn.click()
        qt_application.processEvents()
        assert bar.isVisible()
        assert bar.handle.opacity == 0
        page._clear()
        qt_application.processEvents()
        assert not bar.isVisible()
    finally:
        page.close()


@pytest.mark.parametrize("text", ["x" * 3000, "中文日志" * 1000], ids=["latin", "cjk"])
def test_wrapping_hides_tiny_overflow_even_during_scrollbar_hover(qt_application, text):
    page = LiveLogcatPage(device_ip="demo")
    page.set_workspace_embedded(True)
    page.resize(860, 500)
    page.show()
    try:
        page.output.setPlainText(text)
        qt_application.processEvents()
        bar = page.output.scrollDelegate.hScrollBar
        QTest.mouseMove(bar, bar.handle.geometry().center())
        wait_until(qt_application, lambda: bar.handle.opacity == 1)
        for _ in range(3):
            page.wrap_btn.click()
            qt_application.processEvents()
            assert not bar.isVisible()
            page.wrap_btn.click()
            qt_application.processEvents()
            assert bar.isVisible()
        QTest.mouseMove(page.pkg_input, page.pkg_input.rect().center())
        wait_until(qt_application, lambda: bar.handle.opacity == 0)
    finally:
        page.close()


@pytest.mark.parametrize("theme", ["Light", "Dark"])
@pytest.mark.parametrize("font_size", [12, 22])
def test_empty_hint_is_centered_without_changing_log_insets(
    qt_application, monkeypatch, theme, font_size,
):
    original_font = BaseStyles.font_for_role
    monkeypatch.setattr(BaseStyles, "font_for_role", classmethod(
        lambda _cls, role, size=None: QFont("Microsoft YaHei", font_size)
        if role == FontRole.UI else original_font(role, size)
    ))
    BaseStyles.switch_theme(theme)
    page = LiveLogcatPage(device_ip="demo")
    page.set_workspace_embedded(True)
    page.resize(700, 500)
    page.show()
    try:
        qt_application.processEvents()
        output = page.output
        text = output.placeholderText()
        with_hint = output.viewport().grab().toImage()
        output.setPlaceholderText("")
        blank = output.viewport().grab().toImage()
        width, height = with_hint.width(), with_hint.height()
        assert with_hint.copy(0, 0, width, height // 4) == blank.copy(0, 0, width, height // 4)
        assert (with_hint.copy(0, height // 3, width, height // 3)
                != blank.copy(0, height // 3, width, height // 3))
        output.setPlaceholderText(text)
        output.setPlainText("visible log")
        with_content = output.viewport().grab().toImage()
        output.setPlaceholderText("")
        assert output.viewport().grab().toImage() == with_content
        assert output.viewportMargins().left() == output.viewportMargins().right() == 20
    finally:
        page.close()


@pytest.mark.parametrize("theme", ["Light", "Dark"])
def test_reading_button_feedback_matches_toolbar(qt_application, theme):
    BaseStyles.switch_theme(theme)
    page = LiveLogcatPage(device_ip="demo")
    page.resize(980, 650)
    page.show()
    try:
        qt_application.processEvents()
        # Cocoa 的原生移入事件可能晚于 mouseMove 返回，截图必须比较相同悬停状态。
        reference = page.start_btn
        for state in ("hover", "pressed", "keyboard"):
            backgrounds = []
            for button in (reference, page.follow_btn, page.wrap_btn):
                if state == "keyboard":
                    QTest.mouseMove(page.pkg_input, page.pkg_input.rect().center())
                    wait_until(qt_application, lambda: not button.underMouse())
                    button.setFocus(Qt.FocusReason.TabFocusReason)
                    assert button.hasFocus()
                else:
                    QTest.mouseMove(button, button.rect().center())
                    wait_until(qt_application, button.underMouse)
                if state == "pressed":
                    QTest.mousePress(button, Qt.MouseButton.LeftButton)
                image = button.grab().toImage()
                scale = image.devicePixelRatio()
                backgrounds.append(image.copy(0, 0, round(10 * scale), round(10 * scale)))
                if state == "pressed":
                    # 松开在按钮外，避免样式检查触发真实采集。
                    QTest.mouseRelease(button, Qt.MouseButton.LeftButton, pos=QPoint(-2, -2))
            assert backgrounds[1:] == [backgrounds[0], backgrounds[0]]
    finally:
        page.close()


@pytest.mark.parametrize("follow", [True, False])
@pytest.mark.parametrize("selected", [False, True])
def test_wrap_switch_stays_at_line_start_with_tail_cursor(qt_application, follow, selected):
    page = LiveLogcatPage(device_ip="demo")
    page.set_workspace_embedded(True)
    page.resize(860, 500)
    page.show()
    try:
        for index in range(80):
            page._on_line(f"row {index:03d} " + "long words " * 100, "I")
        page._flush_pending_lines()
        qt_application.processEvents()
        output = page.output
        cursor = output.textCursor()
        assert cursor.atEnd()
        if selected:
            cursor.movePosition(QTextCursor.MoveOperation.Left, QTextCursor.MoveMode.KeepAnchor, 15)
            output.setTextCursor(cursor)
        selection = cursor.selectionStart(), cursor.selectionEnd()
        vertical = output.verticalScrollBar()
        if not follow:
            vertical.setValue(vertical.maximum() // 3)
        anchor = output.firstVisibleBlock().text()
        output.horizontalScrollBar().setValue(0)
        for _ in range(8):
            QTest.mouseClick(page.wrap_btn, Qt.MouseButton.LeftButton)
            qt_application.processEvents()
            assert output.horizontalScrollBar().value() == 0
            assert page.follow_btn.isChecked() == follow
            current_cursor = output.textCursor()
            assert (current_cursor.selectionStart(), current_cursor.selectionEnd()) == selection
            if follow:
                assert vertical.value() == vertical.maximum()
            else:
                assert output.firstVisibleBlock().text() == anchor
    finally:
        page.close()


def _accent_pixels(image):
    color = themeColor()
    # 16 像素细线含半透明抗锯齿，反预乘会产生少量 RGB 舍入误差。
    return sum(
        pixel.alpha() >= 100
        and max(abs(pixel.red() - color.red()), abs(pixel.green() - color.green()),
                abs(pixel.blue() - color.blue())) <= 2
        for y in range(image.height()) for x in range(image.width())
        for pixel in (image.pixelColor(x, y),)
    )


def _assert_action_icon_state(action):
    image = action.icon().pixmap(24, 24, QIcon.Mode.Normal, QIcon.State.Off).toImage()
    assert bool(_accent_pixels(image)) == action.isChecked()


@pytest.mark.parametrize("theme", ["Light", "Dark"])
@pytest.mark.parametrize("font_size", [12, 22])
def test_reading_icons_change_color_without_changing_text_or_underlining(
    qt_application, monkeypatch, theme, font_size,
):
    original_accent = BaseStyles.accent_color()
    monkeypatch.setattr(BaseStyles, "font_for_role", classmethod(
        lambda _cls, role, size=None: QFont("Microsoft YaHei", size or font_size)
    ))
    BaseStyles.switch_theme(theme)
    page = LiveLogcatPage(device_ip="demo")
    page.resize(1500, 650)
    page.show()
    try:
        qt_application.processEvents()
        QTest.mouseMove(page.pkg_input, page.pkg_input.rect().center())
        for color in ("#9C27B0", "#087F5B"):
            BaseStyles.set_accent_color(color)
            qt_application.processEvents()
            for button, label in ((page.follow_btn, "跟随"), (page.wrap_btn, "换行")):
                if button.isChecked():
                    button.click()
                off_image = button.grab().toImage()
                assert _accent_pixels(off_image) == 0
                button.click()
                on_image = button.grab().toImage()
                assert button.text() == button.action().text() == label
                assert _accent_pixels(on_image) > 0
                _assert_action_icon_state(button.action())
                # 图标之后的文字与底部区域均保持不变，不能残留旧指示线。
                ratio = on_image.devicePixelRatio()
                text_left = round(29 * ratio)
                assert on_image.copy(text_left, 0, on_image.width() - text_left,
                                     on_image.height()) == off_image.copy(
                    text_left, 0, off_image.width() - text_left, off_image.height(),
                )
                bottom = round((button.height() - 5) * ratio)
                assert on_image.copy(0, bottom, on_image.width(), on_image.height() - bottom) == (
                    off_image.copy(0, bottom, off_image.width(), off_image.height() - bottom)
                )
                button.click()
                assert button.grab().toImage() == off_image
    finally:
        page.close()
        BaseStyles.set_accent_color(original_accent)


@pytest.mark.parametrize("theme", ["Light", "Dark"])
def test_reading_icons_follow_scroll_wrap_and_live_theme(qt_application, theme):
    original_accent = BaseStyles.accent_color()
    BaseStyles.switch_theme(theme)
    BaseStyles.set_accent_color("#9C27B0")
    page = LiveLogcatPage(device_ip="demo")
    page.resize(980, 650)
    page.show()
    try:
        for index in range(100):
            page._on_line(f"row {index:03d} " + "long words " * 50, "I")
        page._flush_pending_lines()
        qt_application.processEvents()
        for action in (page.follow_action, page.wrap_action):
            _assert_action_icon_state(action)
        vertical = page.output.verticalScrollBar()
        assert vertical.maximum() > 0
        vertical.setValue(vertical.maximum() // 3)
        assert not page.follow_action.isChecked()
        _assert_action_icon_state(page.follow_action)
        for _ in range(4):
            page.wrap_btn.click()
            assert not page.follow_action.isChecked()
            _assert_action_icon_state(page.wrap_action)
            _assert_action_icon_state(page.follow_action)
        vertical.setValue(vertical.maximum())
        assert page.follow_action.isChecked()
        _assert_action_icon_state(page.follow_action)
        page.wrap_btn.click()
        BaseStyles.switch_theme("Dark" if theme == "Light" else "Light")
        for action in (page.follow_action, page.wrap_action):
            assert action.isChecked()
            _assert_action_icon_state(action)
        vertical.setValue(vertical.maximum() // 3)
        before = (page.output.firstVisibleBlock().text(), vertical.value(), page.output.font())
        for color in ("#087F5B", "#D05070"):
            BaseStyles.set_accent_color(color)
            qt_application.processEvents()
            for action in (page.follow_action, page.wrap_action):
                _assert_action_icon_state(action)
            assert not page.follow_action.isChecked()
            assert before == (
                page.output.firstVisibleBlock().text(), vertical.value(), page.output.font(),
            )
        # 用户再次开启跟随会恢复到末尾，颜色不能只响应鼠标而漏掉滚动导致的变化。
        page.wrap_btn.click()
        qt_application.processEvents()
        _assert_action_icon_state(page.wrap_action)
        page.follow_btn.click()
        wait_until(qt_application, lambda: vertical.value() == vertical.maximum())
        assert page.follow_action.isChecked()
        _assert_action_icon_state(page.follow_action)
        keys = [action.icon().cacheKey() for action in (page.follow_action, page.wrap_action)]
        page.close()
        BaseStyles.set_accent_color("#9C27B0")
        qt_application.processEvents()
        assert keys == [action.icon().cacheKey()
                        for action in (page.follow_action, page.wrap_action)]
    finally:
        page.close()
        BaseStyles.set_accent_color(original_accent)


@pytest.mark.parametrize("theme", ["Light", "Dark"])
def test_reading_icon_colors_stay_in_sync_in_overflow_menu(
    qt_application, monkeypatch, theme,
):
    from tests.test_live_logcat_visual import (
        _click_menu_action,
        _menu_item_for_action,
        _open_command_menu,
    )

    original_accent = BaseStyles.accent_color()
    BaseStyles.switch_theme(theme)
    monkeypatch.setattr(BaseStyles, "font_for_role", classmethod(
        lambda _cls, role, size=None: QFont("Microsoft YaHei", size or 22)
    ))
    page = LiveLogcatPage(device_ip="demo")
    page.resize(420, 700)
    page._command_bar.setFixedWidth(100)
    page.show()
    try:
        qt_application.processEvents()
        for action, button in ((page.follow_action, page.follow_btn),
                               (page.wrap_action, page.wrap_btn)):
            assert not button.isVisible()
            before = action.isChecked()
            spy = QSignalSpy(action.triggered)
            menu = _open_command_menu(page, qt_application)
            _click_menu_action(menu, action)
            assert spy.count() == 1
            assert action.isChecked() is not before
            _assert_action_icon_state(action)
            menu = _open_command_menu(page, qt_application)
            try:
                BaseStyles.set_accent_color("#9C27B0" if before else "#087F5B")
                qt_application.processEvents()
                item = _menu_item_for_action(menu, action)
                image = item.icon().pixmap(24, 24).toImage()
                assert bool(_accent_pixels(image)) == action.isChecked()
            finally:
                menu.close()
        page._command_bar.setMinimumWidth(0)
        page._command_bar.setMaximumWidth(16777215)
        page.resize(1500, 700)
        qt_application.processEvents()
        for action, button in ((page.follow_action, page.follow_btn),
                               (page.wrap_action, page.wrap_btn)):
            assert button.isVisible()
            assert action.isChecked() == button.isChecked()
            _assert_action_icon_state(action)
    finally:
        page.close()
        BaseStyles.set_accent_color(original_accent)
