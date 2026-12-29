"""实时日志导出入口、页面关闭和设备选择的 Qt 回归。"""

import threading
from unittest.mock import Mock

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFileDialog

from core.tasks.qt_supervisor import QtTaskSupervisor
from gui.features.logcat.page import LiveLogcatPage
from gui.notifications import ToastNotification
from tests.ui_geometry_helpers import wait_until

pytestmark = pytest.mark.ui


@pytest.fixture
def page(qt_application):
    page = LiveLogcatPage(
        device_ip="demo", task_supervisor=QtTaskSupervisor(), report_dispatch=Mock(),
    )
    page.resize(900, 650)
    page.set_workspace_embedded(True)
    page.activate()
    qt_application.processEvents()
    yield page
    if not page._closing:
        page.close()


@pytest.fixture
def ios_page(qt_application):
    page = LiveLogcatPage(
        device_ip="ios:demo", ios_udid="a" * 40, task_supervisor=QtTaskSupervisor(),
    )
    page.resize(900, 650)
    page.set_workspace_embedded(True)
    page.activate()
    qt_application.processEvents()
    yield page
    if not page._closing:
        page.close()


def test_single_row_with_reports_and_icon_only_actions(page, qt_application):
    for width in (900, 370, 900):
        page.resize(width, 610)
        qt_application.processEvents()
        bar = page._command_bar
        assert len(bar.commandButtons) == 9
        assert not hasattr(page, "stop_btn")
        assert not hasattr(page, "mark_btn")
        assert not hasattr(bar, "export_arrow")
        assert page.export_btn.menu() is None
        assert bar.moreButton.isVisible() == (width == 370)
        if width == 900:
            assert all(b.isVisible() for b in bar.commandButtons)
            assert len({b.geometry().center().y() for b in bar.commandButtons}) == 1
            assert all(b.toolButtonStyle() == Qt.ToolButtonStyle.ToolButtonTextBesideIcon
                       for b in page.report_buttons)
            assert [b.text() for b in page.report_buttons] == [
                "Bugreport", "ANR", "提取日志", "清理日志",
            ]


def test_device_cleanup_confirmation_does_not_clear_page(page, monkeypatch):
    page._on_line("keep", "I")
    assert page.export_btn.isEnabled()
    page._flush_pending_lines()
    dispatch = page.reports._dispatch
    cleanup = page.report_buttons[-1]
    previous = page.status_bar.text()
    cleanup.click()
    dispatch.assert_not_called()
    assert cleanup.text() == "确认清理"
    page.reports._confirm.timeout.emit()
    assert cleanup.text() == "清理日志" and page.status_bar.text() == previous
    cleanup.click()
    page.set_device_selected(False)
    assert all(not b.isEnabled() for b in page.report_buttons)
    assert page.export_btn.isEnabled()
    page.set_device_selected(True)
    cleanup.click()
    dispatch.assert_not_called()
    cleanup.click()
    dispatch.assert_called_once_with("cleanup", "demo")
    assert page.output.toPlainText() == "keep"
    monkeypatch.setattr(page.reports, "_available", lambda *_: False)
    page.report_buttons[0].click()
    assert dispatch.call_count == 1
    page.clear_btn.click()
    assert not page.entries and dispatch.call_count == 1


def test_save_captures_filter_before_dialog_eviction(page, qt_application, monkeypatch, tmp_path):
    """保存框的嵌套事件循环仍能推进采集；保留点击时命中且尚未绘制的记录。"""
    destination = tmp_path / "filtered.txt"
    page.keyword_input.setText("needle")
    page._on_line("needle 1", "I")
    page._flush_pending_lines()
    page._on_line("needle 2", "I")

    def choose(*_args):
        for _ in range(page.MAX_BUFFER):
            page._on_line("background", "I")
        assert not page._stream_controller.visible_lines()
        return str(destination), ""

    monkeypatch.setattr(QFileDialog, "getSaveFileName", choose)
    page.export_btn.click()
    assert page.status_bar.compactText() == "导出中"
    assert not page.export_btn.isEnabled()
    wait_until(qt_application, lambda: page._stream_controller._export_worker is None)
    assert destination.read_text(encoding="utf-8") == "needle 1\nneedle 2"
    assert page.status_bar.compactText() == "已导出"
    notice, = page.findChildren(ToastNotification)
    assert notice.level == "success" and notice.isVisibleTo(page)


def test_export_empty_selection_preserves_existing_file(
    page, qt_application, monkeypatch, tmp_path,
):
    """没有匹配记录时，即便保存请求到达工作线程也不能覆盖有效文件。"""
    destination = tmp_path / "existing.txt"
    destination.write_text("keep", encoding="utf-8")
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_: (str(destination), ""))
    error = Mock()
    monkeypatch.setattr("gui.features.logcat.stream.FluentMessageBox.critical", error)
    page._export()
    wait_until(qt_application, lambda: page._stream_controller._export_worker is None)
    assert destination.read_text(encoding="utf-8") == "keep"
    error.assert_called_once()


def test_ios_reports_revalidate_target_after_dialog(ios_page, monkeypatch, tmp_path):
    page = ios_page
    assert [b.action().data() for b in page.report_buttons] == ["history", "crash"]
    destinations = []

    def disconnect(_page, _title, name, _filters):
        destinations.append(name)
        page.set_device_connected(False)
        return str(tmp_path / "never.zip"), ""

    monkeypatch.setattr(QFileDialog, "getSaveFileName", disconnect)
    page.report_buttons[1].click()
    assert len(destinations) == 1 and destinations[0].endswith(".zip")
    assert page._stream_controller._export_worker is None
    assert not list(tmp_path.iterdir())


def test_ios_repeated_export_opens_latest_folder(ios_page, qt_application, monkeypatch, tmp_path):
    """两次同名成功提示之间不手动关闭，打开文件夹仍应定位到最新产物。"""
    def collect(_target, _kind, folder, _since, _cancelled):
        folder.mkdir()
        report = folder / "report.ips"
        report.write_text("fixture", encoding="utf-8")
        return [report]

    monkeypatch.setattr("services.logs.export.collect", collect)
    opened = ios_page.reports.open_artifact = Mock()
    for name in ("first", "second"):
        folder = tmp_path / name
        folder.mkdir()
        path = folder / "report.zip"
        monkeypatch.setattr(QFileDialog, "getSaveFileName", Mock(return_value=(str(path), "")))
        ios_page.report_buttons[1].click()
        assert ios_page.status_bar.compactText() == "导出中"
        wait_until(qt_application, lambda: ios_page._stream_controller._export_worker is None)
        assert path.is_file() and ios_page.status_bar.compactText() == "已导出"
    notice, = [n for n in ios_page.findChildren(ToastNotification) if n.isVisible()]
    notice.action_button.click()
    opened.assert_called_once_with(str(tmp_path / "second" / "report.zip"), True)


def test_ios_report_failure_clears_busy_status(ios_page, qt_application, monkeypatch, tmp_path):
    """缺少采集工具时，错误提示和状态栏都应结束等待，允许再次导出。"""
    monkeypatch.setattr("services.logs.devices.resolve_ios_tool", lambda _name: None)
    path = tmp_path / "report.zip"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_: (str(path), ""))
    error = Mock()
    monkeypatch.setattr("gui.features.logcat.stream.FluentMessageBox.critical", error)

    button = ios_page.report_buttons[0]
    button.click()
    wait_until(qt_application, lambda: ios_page._stream_controller._export_worker is None)
    error.assert_called_once()
    assert ios_page.status_bar.text() == ios_page.status_bar.compactText() == "日志导出失败"
    assert not ios_page.findChildren(ToastNotification)
    assert button.isEnabled() and button.text() == "提取日志"
    assert not path.exists()


@pytest.mark.parametrize("close_page", [False, True])
def test_cancel_or_close_during_device_export(
    ios_page, qt_application, monkeypatch, tmp_path, close_page,
):
    page = ios_page
    started = threading.Event()
    done = threading.Event()

    def collect(_target, _kind, _folder, _since, cancelled):
        started.set()
        while not cancelled() and not done.wait(0.01):
            continue
        done.set()
        raise InterruptedError

    from services.logs import export
    monkeypatch.setattr(export, "collect", collect)
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_: (str(tmp_path / "log.zip"), ""))
    try:
        history, crash = page.report_buttons
        history.click()
        wait_until(qt_application, started.is_set)
        assert history.text() == history.toolTip() == history.accessibleName() == "取消导出"
        assert not crash.isEnabled()
        if close_page:
            page.request_dispose()
        else:
            history.click()
        wait_until(qt_application, done.is_set)
        wait_until(qt_application, lambda: page._stream_controller._export_worker is None)
        if close_page:
            wait_until(qt_application, lambda: page._close_ready)
        else:
            assert history.text() == "提取日志" and crash.isEnabled()
            assert page.status_bar.text() == "已取消导出"
        assert page._task_supervisor.supervisor.active_count == 0
        assert not page.findChildren(ToastNotification)
        assert not list(tmp_path.iterdir())
    finally:
        done.set()


def test_one_capture_button_and_filtered_export(page, qt_application, monkeypatch, tmp_path):
    """合成进程覆盖采集、监督停止、取消保存和仅保存筛选文本。"""
    from core.exec import ProcessRunner
    from tests.test_phase2_live_logcat_gate import StreamingProcess

    process = StreamingProcess()

    def start(runner, key, cmd, **kwargs):
        runner._procs[key] = process
        return process

    monkeypatch.setattr(ProcessRunner, "start", start)
    page.keyword_input.setText("visible")
    button = page.start_btn
    button.click()
    try:
        wait_until(qt_application, lambda: page.worker is not None and page.worker.isRunning())
        assert button.accessibleName() == "停止采集"
        # 首条 threadtime 记录确认采集，后续仅无行头的续行命中关键词。
        process.stdout.feed("08-25 12:00:00.000 8 9 I Tag: first\n")
        process.stdout.feed("visible\n")
        wait_until(qt_application, lambda: len(page.entries) == 2)
        assert page._stream_controller.visible_lines() == ("visible",)
        page.set_device_selected(False)
        assert button.isEnabled()
        button.click()
        assert not button.isEnabled()
        wait_until(qt_application, lambda: page.worker is None)
        assert button.accessibleName() == "开始采集"
        assert not button.isEnabled()
        assert page.export_btn.isEnabled()
        monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_: ("", ""))
        page.export_btn.click()
        assert page._stream_controller._export_worker is None
        result = tmp_path / "filtered.txt"
        monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_: (str(result), ""))
        page.export_btn.click()
        wait_until(qt_application, lambda: result.exists() and (
            page._stream_controller._export_worker is None
        ))
        assert result.read_text(encoding="utf-8") == "visible"
        assert page._task_supervisor.supervisor.active_count == 0
    finally:
        if page.worker is not None:
            page.worker.request_stop()
            wait_until(qt_application, lambda: page.worker is None)
