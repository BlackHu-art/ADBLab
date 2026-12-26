# ADR-0003 Phase 2：拆分自 tests/test_model_execution.py。

import os
import threading
import time
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtGui import QFont, QPalette
from PySide6.QtWidgets import QApplication, QLabel

from core.tasks.supervision import StopDisposition, TaskSupervisor
from gui.features.performance import PerformancePage
from gui.styles import BaseStyles, theme
from gui.styles.typography import FontRole
from services.mobileperf_runner import PerformanceArtifacts
from tests.ui_geometry_helpers import wait_until


def test_performance_current_package_interruption_cancels_query_and_joins():
    from PySide6.QtCore import Qt

    from core.exec import CommandResult
    from gui.dialogs.performance_launcher import CurrentPackageWorker

    worker = CurrentPackageWorker("device-1")
    entered, release = threading.Event(), threading.Event()
    callbacks, packages, logs = [], [], []
    worker.package_ready.connect(packages.append, Qt.ConnectionType.DirectConnection)
    worker.log_ready.connect(lambda *args: logs.append(args), Qt.ConnectionType.DirectConnection)

    def run(_command, *, cancelled=None, **_kwargs):
        entered.set()
        assert release.wait(2)
        callbacks.append(bool(cancelled and cancelled()))
        return CommandResult(False, error="cancelled")

    with patch("models.base.focus_detector.CommandRunner.run", side_effect=run) as command:
        worker.start()
        try:
            assert entered.wait(2)
            worker.requestInterruption()
            release.set()
            assert worker.wait(2000)
            assert callbacks == [True]
            assert command.call_count == 1
            assert packages == logs == []
            assert not worker.isRunning()
        finally:
            release.set()
            worker.requestInterruption()
            assert worker.wait(2000)


def test_performance_form_keeps_field_help_out_of_adjacent_action_tips(qt_application):
    """表单输入规则不应附加到获取包名或目录选择动作上。"""
    from gui.dialogs.performance_launcher import CONFIG_HINTS

    dialog = PerformancePage(device_ip="demo-device")
    try:
        for field, action, key in (
            (dialog.package_edit, dialog.get_package_btn, "package"),
            (dialog.save_path_edit, dialog.pick_save_btn, "save_path"),
        ):
            assert CONFIG_HINTS[key] in field.toolTip()
            assert action.toolTip() == action.property("functionalToolTip")
            assert CONFIG_HINTS[key] not in action.toolTip()
            assert action.accessibleDescription() == action.toolTip()
    finally:
        dialog.close()


def test_performance_page_perfetto_button_opens_perfetto_home():
    _app = QApplication.instance() or QApplication([])
    with patch("gui.dialogs.performance_launcher.QDesktopServices.openUrl") as open_url:
        PerformancePage.open_perfetto()

    open_url.assert_called_once()
    assert open_url.call_args.args[0].toString() == "https://ui.perfetto.dev/"


def test_performance_page_get_current_package_updates_package_field():
    _app = QApplication.instance() or QApplication([])
    dialog = PerformancePage(device_ip="device-1")

    with (
        patch("gui.dialogs.performance_launcher.detect_current_package") as detect,
        patch("gui.dialogs.performance_launcher.CurrentPackageWorker.start") as start_worker,
    ):
        detect.return_value = {
            "success": True,
            "device_ip": "device-1",
            "package_name": "com.example.app",
        }
        dialog.fetch_current_package()
        start_worker.assert_called_once_with()
        dialog._package_worker.run()
        dialog._package_worker.finished.emit()
        _app.processEvents()

    assert dialog.package_edit.text() == "com.example.app"
    assert dialog.get_package_btn.isEnabled() is True
    dialog.close()


@pytest.mark.parametrize("edited", ["com.example.manual", "", "com.example.original"])
def test_performance_late_package_query_keeps_user_input(edited, qt_application):
    """用户重新编辑即撤销旧查询，即使最后输入恢复原文也不接受迟返结果。"""
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    from gui.dialogs.performance_launcher import CurrentPackageWorker
    from gui.i18n import tr

    page = PerformancePage(device_ip="session-device", package_name="com.example.original")
    worker = CurrentPackageWorker("session-device")
    try:
        with patch("gui.dialogs.performance_launcher.CurrentPackageWorker", return_value=worker):
            with patch.object(worker, "start"):
                page.fetch_current_package()
        page.package_edit.selectAll()
        QTest.keyClick(page.package_edit, Qt.Key.Key_Backspace)
        QTest.keyClicks(page.package_edit, edited)
        worker.package_ready.emit("com.example.detected")
        page._on_package_worker_finished(worker)
        assert page.package_edit.text() == edited
        assert page.get_package_btn.isEnabled()
        assert page.package_feedback.isHidden()

        retry = CurrentPackageWorker("session-device")
        with patch("gui.dialogs.performance_launcher.CurrentPackageWorker", return_value=retry):
            with patch.object(retry, "start"):
                page.fetch_current_package()
        retry.package_ready.emit("com.example.fresh")
        page._on_package_worker_finished(retry)
        assert page.package_edit.text() == "com.example.fresh"
        assert page.package_feedback.text() == tr("已填入当前应用，可继续编辑包名。")
        assert page.get_package_btn.isEnabled()
    finally:
        if page._package_worker is not None:
            page._on_package_worker_finished(page._package_worker)
        page.close()


def test_performance_page_build_config_uses_title_device_and_device_save_dir(tmp_path):
    _app = QApplication.instance() or QApplication([])
    dialog = PerformancePage(device_ip="127.0.0.1:5555", package_name="com.example.app")
    dialog.save_path_edit.setText(str(tmp_path / "mobileperf"))

    cfg = dialog.build_config()

    assert cfg.device_id == "127.0.0.1:5555"
    assert cfg.package == "com.example.app"
    assert cfg.mailbox == ""
    assert not hasattr(dialog, "mailbox_edit")
    assert "mailbox" not in [label.text() for label in dialog.findChildren(QLabel)]
    assert Path(cfg.save_path).name == "127.0.0.1_5555"
    dialog.save_path_edit.clear()
    assert dialog.build_config().save_path == dialog._default_save_path()
    assert dialog.serialnum_label.text() == "127.0.0.1:5555"
    assert dialog.serialnum_label.objectName() == "onlineDeviceLabel"
    assert dialog.serialnum_label.lightColor.name() == BaseStyles.color_for(
        "Light", "LOG_SUCCESS",
    ).lower()
    assert dialog.serialnum_label.darkColor.name() == BaseStyles.color_for(
        "Dark", "LOG_SUCCESS",
    ).lower()
    dialog.close()


def test_performance_page_collects_monkey_config_from_controls():
    _app = QApplication.instance() or QApplication([])
    dialog = PerformancePage(device_ip="device-1", package_name="com.example.app")
    try:
        dialog.monkey_check.setChecked(True)
        dialog.monkey_throttle_input.setValue(1000)
        dialog.monkey_seed_input.setValue(42)
        dialog.monkey_ignore_crashes.setChecked(False)
        dialog.monkey_ignore_timeouts.setChecked(True)
        dialog.monkey_ignore_security.setChecked(False)
        dialog.monkey_kill_after_error.setChecked(True)
        dialog.monkey_pct_inputs["pct_touch"].setValue(40)
        dialog.monkey_pct_inputs["pct_motion"].setValue(20)
        dialog.monkey_pct_inputs["pct_nav"].setValue(30)
        dialog.monkey_pct_inputs["pct_anyevent"].setValue(10)
        for key in [
            "pct_trackball",
            "pct_majornav",
            "pct_syskeys",
            "pct_appswitch",
            "pct_flip",
            "pct_pinchzoom",
        ]:
            dialog.monkey_pct_inputs[key].setValue(0)

        cfg = dialog.build_config()

        assert cfg.monkey_enabled is True
        assert cfg.monkey_config.throttle_ms == 1000
        assert cfg.monkey_config.seed == 42
        assert cfg.monkey_config.ignore_crashes is False
        assert cfg.monkey_config.ignore_timeouts is True
        assert cfg.monkey_config.ignore_security is False
        assert cfg.monkey_config.kill_after_error is True
        assert cfg.monkey_config.total_percentage == 100
        assert dialog.monkey_total_label.text() == "Total: 100%"
        assert dialog.monkey_total_label.accessibleName() == "Total: 100%"
    finally:
        dialog.close()


def test_performance_page_monkey_total_uses_committed_values_and_accessible_labels():
    _app = QApplication.instance() or QApplication([])
    dialog = PerformancePage(device_ip="device-1", package_name="com.example.app")
    try:
        dialog.monkey_check.setChecked(True)
        values = {
            "pct_touch": 35,
            "pct_motion": 15,
            "pct_trackball": 0,
            "pct_nav": 20,
            "pct_majornav": 10,
            "pct_syskeys": 5,
            "pct_appswitch": 5,
            "pct_anyevent": 10,
            "pct_flip": 0,
            "pct_pinchzoom": 0,
        }
        for key, value in values.items():
            dialog.monkey_pct_inputs[key].setValue(value)

        cfg = dialog.build_config()
        assert all(label.text() == "Total: 100%" for label in dialog._monkey_total_labels)
        assert all(label.accessibleName() == "Total: 100%" for label in dialog._monkey_total_labels)
        assert cfg.monkey_config.total_percentage == 100
        assert cfg.monkey_config.pct_touch == 35
        assert cfg.monkey_config.pct_appswitch == 5
        expected_event_names = {
            "pct_touch": "Touch events percentage",
            "pct_motion": "Motion events percentage",
            "pct_trackball": "Trackball events percentage",
            "pct_nav": "Navigation events percentage",
            "pct_majornav": "Major navigation events percentage",
            "pct_syskeys": "System key events percentage",
            "pct_appswitch": "App switch events percentage",
            "pct_anyevent": "Any events percentage",
            "pct_flip": "Keyboard flip events percentage",
            "pct_pinchzoom": "Pinch/zoom events percentage",
        }
        assert {
            key: field.accessibleName() for key, field in dialog.monkey_pct_inputs.items()
        } == expected_event_names
        expected_flag_names = {
            "Ignore application crashes",
            "Ignore application timeouts",
            "Ignore security exceptions",
            "Kill Monkey after error",
        }
        flag_checkboxes = {
            dialog.monkey_ignore_crashes,
            dialog.monkey_ignore_timeouts,
            dialog.monkey_ignore_security,
            dialog.monkey_kill_after_error,
        }
        assert {checkbox.accessibleName() for checkbox in flag_checkboxes} == expected_flag_names
        assert all(checkbox.toolTip().strip() for checkbox in flag_checkboxes)
    finally:
        dialog.close()


def test_performance_page_monkey_throttle_width_fits_largest_value_after_font_change():
    _app = QApplication.instance() or QApplication([])
    old_ui_size = BaseStyles.DEFAULT_FONT_SIZE
    BaseStyles.DEFAULT_FONT_SIZE = 20
    dialog = PerformancePage(device_ip="device-1", package_name="com.example.app")
    try:
        dialog._apply_theme()
        metrics = dialog.fontMetrics()

        assert dialog.monkey_throttle_combo.minimumWidth() >= metrics.horizontalAdvance("2000") + 54
        assert dialog.monkey_seed_edit.minimumWidth() >= metrics.horizontalAdvance("1000000") + 28
        assert all(
            combo.minimumWidth() >= metrics.horizontalAdvance("100") + 50
            for combo in dialog.monkey_pct_combos.values()
        )
    finally:
        BaseStyles.DEFAULT_FONT_SIZE = old_ui_size
        dialog.close()


def test_performance_page_normalizes_mixed_separator_save_path():
    _app = QApplication.instance() or QApplication([])
    dialog = PerformancePage(device_ip="emulator-5554", package_name="com.example.app")
    dialog.save_path_edit.setText("E:/Download")

    try:
        cfg = dialog.build_config()

        assert cfg.save_path == os.path.normpath(os.path.join("E:/Download", "emulator-5554"))
        assert "E:/Download\\" not in cfg.save_path
    finally:
        dialog.close()


def test_performance_page_batches_logs_and_uses_log_font_size():
    _app = QApplication.instance() or QApplication([])
    old_ui_size = BaseStyles.DEFAULT_FONT_SIZE
    old_log_size = BaseStyles.LOG_FONT_SIZE_VAR
    BaseStyles.DEFAULT_FONT_SIZE = 17
    BaseStyles.LOG_FONT_SIZE_VAR = 11
    dialog = PerformancePage(device_ip="device-1")
    try:
        dialog.activate()
        dialog._apply_theme()

        dialog._append_log("INFO", "first")
        dialog._append_log("ERROR", "second")

        font = dialog.log_view.font()
        assert font.pointSize() == 11 or font.pixelSize() == 11
        assert "first" not in dialog.log_view.toPlainText()

        dialog._flush_pending_logs()

        text = dialog.log_view.toPlainText()
        assert "first" in text
        assert "second" in text
        assert "[INFO] first" in text
    finally:
        BaseStyles.DEFAULT_FONT_SIZE = old_ui_size
        BaseStyles.LOG_FONT_SIZE_VAR = old_log_size
        dialog.close()


def test_performance_page_config_and_log_use_distinct_font_roles():
    def effective_size(widget_or_font):
        font = widget_or_font if isinstance(widget_or_font, QFont) else widget_or_font.font()
        return font.pointSize() if font.pointSize() > 0 else font.pixelSize()

    _app = QApplication.instance() or QApplication([])
    old_ui_size = BaseStyles.DEFAULT_FONT_SIZE
    old_log_size = BaseStyles.LOG_FONT_SIZE_VAR
    BaseStyles.DEFAULT_FONT_SIZE = 18
    BaseStyles.LOG_FONT_SIZE_VAR = 10
    dialog = PerformancePage(device_ip="device-1")
    try:
        dialog._apply_theme()

        assert effective_size(dialog.package_edit) == 18
        assert effective_size(dialog.frequency_combo) == 18
        assert effective_size(dialog.monkey_check) == 18
        assert effective_size(dialog.log_view) == 10
        # 内部卡片标题使用 UI 字号，低频帮助归属输入框的提示和无障碍描述。
        sections = (*dialog._configuration_sections, dialog._results_group)
        assert all(section.headerLabel.text().strip() for section in sections)
        assert all(effective_size(section.headerLabel) == 18 for section in sections)
        expected_ui_font = BaseStyles.font_for_role(FontRole.UI)
        ui_described_fields = (
            dialog.frequency_input,
            dialog.timeout_input,
            dialog.dumpheap_input,
        )
        described_fields = (
            dialog.package_edit,
            *ui_described_fields,
            dialog.exception_edit,
            dialog.save_path_edit,
            dialog.phone_log_edit,
        )
        assert all(
            field.font().family() == expected_ui_font.family()
            and effective_size(field) == effective_size(expected_ui_font)
            for field in ui_described_fields
        )
        assert all(field.toolTip().strip() for field in described_fields)
        assert all(field.accessibleDescription().strip() for field in described_fields)
    finally:
        BaseStyles.DEFAULT_FONT_SIZE = old_ui_size
        BaseStyles.LOG_FONT_SIZE_VAR = old_log_size
        dialog.close()


def test_performance_page_log_follows_log_font_size():
    def effective_font_size(font):
        return font.pointSize() if font.pointSize() > 0 else font.pixelSize()

    _app = QApplication.instance() or QApplication([])
    old_ui_size = BaseStyles.DEFAULT_FONT_SIZE
    old_log_size = BaseStyles.LOG_FONT_SIZE_VAR
    BaseStyles.DEFAULT_FONT_SIZE = 18
    BaseStyles.LOG_FONT_SIZE_VAR = 10
    dialog = PerformancePage(device_ip="device-1")
    try:
        dialog.activate()
        dialog._append_log("INFO", "before")
        dialog._flush_pending_logs()

        BaseStyles.LOG_FONT_SIZE_VAR = 14
        BaseStyles.DEFAULT_FONT_SIZE = 16
        dialog._apply_theme()

        assert effective_font_size(dialog.log_view.font()) == 14
        assert effective_font_size(dialog.log_view.document().defaultFont()) == 14
        assert effective_font_size(dialog.log_view.viewport().font()) == 14
        assert dialog.log_view.toPlainText().strip()
    finally:
        BaseStyles.DEFAULT_FONT_SIZE = old_ui_size
        BaseStyles.LOG_FONT_SIZE_VAR = old_log_size
        dialog.close()


def test_performance_page_syncs_theme_when_signal_was_missed():
    _app = QApplication.instance() or QApplication([])
    old_theme = BaseStyles.current_theme()
    BaseStyles.switch_theme("Light")
    dialog = PerformancePage(device_ip="device-1")
    dialog._theme_sync_timer.stop()
    try:
        light_window_text = _app.palette().color(QPalette.ColorRole.WindowText)

        theme._current_theme = "Dark"
        theme._sync_application_palette()
        dialog._sync_theme_state()

        assert dialog._applied_theme_signature[0] == "Dark"
        dark_window_text = _app.palette().color(QPalette.ColorRole.WindowText)
        assert dark_window_text.name().upper() == BaseStyles.color("TEXT_PRIMARY").upper()
        assert dark_window_text != light_window_text
    finally:
        theme._current_theme = old_theme
        BaseStyles.switch_theme(old_theme)
        dialog.close()


def test_performance_page_monkey_parameter_text_follows_dark_theme_colors():
    _app = QApplication.instance() or QApplication([])
    old_theme = BaseStyles.current_theme()
    BaseStyles.switch_theme("Dark")
    dialog = PerformancePage(device_ip="device-1")
    dialog._theme_sync_timer.stop()
    try:
        dialog.monkey_check.setChecked(True)
        window_text = dialog.palette().color(QPalette.ColorRole.WindowText)

        # 可见输入和选择控件直接使用 qfluentwidgets，各自维护主题样式。
        assert window_text.name().upper() == BaseStyles.color("TEXT_PRIMARY").upper()
        style = dialog.styleSheet()
        assert "color: #000" not in style
        assert "color: black" not in style.lower()
        assert "monkeyOptionCheck" not in style
        assert "monkeyOption" not in style
        assert "QCheckBox::indicator" not in style
        assert dialog.monkey_check.property("monkeyOption") is None
        assert type(dialog.package_edit).__module__.startswith("qfluentwidgets")
        for checkbox in (
            dialog.monkey_ignore_crashes,
            dialog.monkey_ignore_timeouts,
            dialog.monkey_ignore_security,
            dialog.monkey_kill_after_error,
        ):
            assert checkbox.property("monkeyOption") is None
            assert checkbox.objectName() == ""
    finally:
        BaseStyles.switch_theme(old_theme)
        dialog.close()


def test_performance_page_raw_mobileperf_logs_are_not_reprefixed():
    _app = QApplication.instance() or QApplication([])
    dialog = PerformancePage(device_ip="device-1")
    try:
        dialog.activate()
        raw_line = "[2026-06-13 10:00:00,000]INFO:mobileperf:startup:time is up"

        dialog._append_log("RAW", raw_line)
        dialog._flush_pending_logs()

        text = dialog.log_view.toPlainText().strip()
        assert text == raw_line
        assert "[RAW]" not in text
    finally:
        dialog.close()


def test_performance_page_running_status_is_green_and_progress_updates():
    _app = QApplication.instance() or QApplication([])
    dialog = PerformancePage(device_ip="device-1")
    try:
        dialog._set_running(True)
        dialog._run_duration_seconds = 100
        dialog._run_started_at = time.monotonic() - 25
        dialog._runner.is_running = Mock(return_value=True)

        dialog._update_progress()

        assert dialog.status_label.text() == "Running"
        assert BaseStyles.color("LOG_SUCCESS") in dialog.status_label.styleSheet()
        assert 20 <= dialog.progress_bar.value() <= 30
        assert dialog.progress_bar.format() == f"{dialog.progress_bar.value()}%"

        dialog._run_started_at = time.monotonic() - 500
        dialog._update_progress()

        assert dialog.progress_bar.value() == 99
    finally:
        dialog._runner.is_running = Mock(return_value=False)
        dialog.close()


def test_performance_page_finished_sets_progress_to_complete():
    _app = QApplication.instance() or QApplication([])
    dialog = PerformancePage(device_ip="device-1")
    try:
        dialog._runner_finished_handled = False
        dialog._run_started_at = time.monotonic()
        dialog._run_duration_seconds = 100
        dialog._runner.latest_result_dir = Mock(return_value="")
        dialog._runner.latest_report_file = Mock(return_value="")
        dialog._runner.freeze_result_query = Mock(
            return_value=Mock(discover=Mock(return_value=PerformanceArtifacts())),
        )

        dialog._mark_runner_finished()
        wait_until(_app, lambda: not dialog._result_loader.is_running())

        assert dialog.progress_bar.value() == 100
        assert dialog.progress_bar.format() == "100%"
        assert dialog.status_label.text() == "Idle"
    finally:
        dialog.close()


def test_performance_page_stopping_status_is_warning_color():
    _app = QApplication.instance() or QApplication([])
    dialog = PerformancePage(device_ip="device-1")
    try:
        dialog._set_status("Stopping", "stopping")

        assert dialog.status_label.text() == "Stopping"
        assert BaseStyles.color("LOG_WARNING") in dialog.status_label.styleSheet()
    finally:
        dialog.close()


def test_performance_page_failed_stop_keeps_controls_active_for_retry():
    """停止线程返回后进程仍存活时，保留运行状态并允许再次停止。"""
    _app = QApplication.instance() or QApplication([])
    dialog = PerformancePage(device_ip="device-1")
    runner = Mock()
    runner.has_active_resources.side_effect = lambda: runner.is_running()
    runner.is_current_run_complete.side_effect = lambda: not runner.is_running()
    runner.wait.side_effect = lambda _timeout: not runner.has_active_resources()
    runner.is_running.return_value = True
    runner.latest_result_dir.return_value = ""
    runner.latest_report_file.return_value = ""
    runner.last_config = None
    dialog._runner = runner
    try:
        dialog.activate()
        dialog._runner_finished_handled = False
        dialog._set_running(True)
        dialog._stopping = True
        dialog._run_started_at = time.monotonic()
        dialog._set_progress(25)

        dialog._on_runner_finished()

        assert dialog._runner_finished_handled is False
        assert dialog._stopping is False
        assert dialog.start_btn.isEnabled() is False
        assert dialog.stop_btn.isEnabled() is True
        assert dialog._configuration_locked is True
        assert dialog._poll_timer.isActive()
        assert dialog._run_started_at is not None
        assert dialog.progress_bar.value() == 25
        assert dialog._status_state == "warning"
        dialog._flush_pending_logs()
        assert "retry" in dialog.log_view.toPlainText().lower()
        runner.latest_report_file.assert_not_called()

        runner.is_running.return_value = False
        dialog._on_runner_finished()
        assert dialog._runner_finished_handled is True
        assert dialog.start_btn.isEnabled() is True
        assert dialog.stop_btn.isEnabled() is False
    finally:
        runner.is_running.return_value = False
        dialog.close()


@pytest.mark.parametrize(
    ("stop_outcome", "expected_disposition"),
    [
        ("graceful", StopDisposition.GRACEFUL),
        ("forced", StopDisposition.FORCED),
        ("timeout", StopDisposition.TIMED_OUT),
    ],
)
def test_performance_shutdown_tracks_process_after_stop_worker_returns(
    stop_outcome, expected_disposition
):
    """关闭监督须同时观察停止线程和实际进程，并保留无法停止的资源。"""
    _app = QApplication.instance() or QApplication([])
    dialog = PerformancePage(device_ip="device-1")
    runner = Mock()
    runner.has_active_resources.side_effect = lambda: runner.is_running()
    runner.is_current_run_complete.side_effect = lambda: not runner.is_running()
    runner.wait.side_effect = lambda _timeout: not runner.has_active_resources()
    runner.is_running.return_value = True

    def stop():
        if stop_outcome == "graceful":
            runner.is_running.return_value = False
            return 0
        return None

    def force_stop(_timeout):
        if stop_outcome == "forced":
            runner.is_running.return_value = False
            return True
        return False

    runner.stop.side_effect = stop
    runner.force_stop.side_effect = force_stop
    dialog._runner = runner
    supervisor = TaskSupervisor()
    try:
        dialog.register_shutdown_tasks(
            supervisor, owner_id="test-performance", task_prefix="test-performance"
        )
        results = supervisor.stop_all(deadline=1)

        assert len(results) == 1
        assert results[0].disposition == expected_disposition
        runner.stop.assert_called_once_with()
        if stop_outcome == "graceful":
            runner.force_stop.assert_not_called()
        else:
            runner.force_stop.assert_called_once()
        assert supervisor.active_count == int(stop_outcome == "timeout")
        assert dialog.request_dispose("test") is (stop_outcome != "timeout")
    finally:
        runner.is_running.return_value = False
        dialog.close()


def test_performance_page_runner_finished_restores_buttons_once():
    _app = QApplication.instance() or QApplication([])
    dialog = PerformancePage(device_ip="device-1")
    try:
        dialog.activate()
        dialog._set_running(True)
        dialog._runner_finished_handled = False
        dialog._poll_timer.start()
        dialog._runner.freeze_result_query = Mock(
            return_value=Mock(discover=Mock(return_value=PerformanceArtifacts())),
        )

        dialog._on_runner_finished()
        dialog._on_runner_finished()
        wait_until(_app, lambda: not dialog._result_loader.is_running())

        assert dialog.start_btn.isEnabled() is True
        assert dialog.stop_btn.isEnabled() is False
        assert dialog.status_label.text() == "Idle"
        assert dialog._poll_timer.isActive() is False
        assert dialog.log_view.toPlainText().count("MobilePerf ended") == 1
        dialog._runner.freeze_result_query.assert_called_once()
    finally:
        dialog.close()


def test_performance_package_query_start_failure_is_recoverable(qt_application):
    page = PerformancePage(device_ip="device-1")
    try:
        with patch(
            "gui.dialogs.performance_launcher.CurrentPackageWorker.start",
            side_effect=RuntimeError("thread pool exhausted"),
        ):
            page.fetch_current_package()
        assert page._package_worker is None
        assert page.get_package_btn.isEnabled()

        with patch(
            "gui.dialogs.performance_launcher.CurrentPackageWorker.start",
        ) as start:
            page.fetch_current_package()
            start.assert_called_once()
            assert page._package_worker is not None
            page._on_package_worker_finished(page._package_worker)
    finally:
        page.close()
