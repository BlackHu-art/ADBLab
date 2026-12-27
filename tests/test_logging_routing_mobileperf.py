"""验证主界面、Remote 和 MobilePerf 的日志分流契约。"""

from __future__ import annotations

import io
import json
import logging
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock, patch

from core.exec import ProcessRunner
from gui.main_frame import MainFrame
from gui.main_frame_actions import MainFrameActions
from gui.panels.remote_panel import RemotePanel
from mobileperf.common import log as mobileperf_log
from mobileperf.common.utils import FileUtils
from services.devices.device_context import DeviceContextSnapshot
from services.mobileperf_runner import MobilePerfRunConfig, MobilePerfRunner


def _feedback_controller() -> SimpleNamespace:
    return SimpleNamespace(
        devices_updated=Mock(),
        device_refresh_superseded=Mock(),
        record_finished=Mock(),
        record_target_finished=Mock(),
        record_target_retryable=Mock(),
        monkey_target_finished=Mock(),
        monkey_preparation_finished=Mock(),
        operation_completed=Mock(),
        current_package_received=Mock(),
        device_info_updated=Mock(),
        screenshot_batch_ready=Mock(),
        run_record_ready=Mock(),
    )


def test_main_frame_routes_business_log_signal_to_log_service():
    log_service = Mock()
    apps_panel = SimpleNamespace(
        set_run_library=Mock(),
        monkey_preparation_requested=Mock(),
        on_monkey_preparation_finished=Mock(),
        program_edit=SimpleNamespace(textChanged=Mock()),
    )
    frame = SimpleNamespace(
        log_service=log_service,
        adb_controller=Mock(),
        run_library=Mock(),
        left_panel=SimpleNamespace(
            app_panel=apps_panel,
            device_context_snapshot=lambda: DeviceContextSnapshot((), ("device-secret",), "ready"),
            on_device_refresh_superseded=Mock(),
            on_recording_target_finished=Mock(),
            on_recording_target_retryable=Mock(),
            on_monkey_target_finished=Mock(),
            on_operation_completed=Mock(),
        ),
        _on_devices_updated=Mock(),
        _on_screenshot_batch_ready=Mock(),
        _on_current_package_received=Mock(),
        _invalidate_package_query=Mock(),
        _closing=False,
        _device_metadata={},
        _sync_device_metadata=Mock(),
    )
    frame._on_device_info_updated = lambda device, info: MainFrame._on_device_info_updated(
        frame, device, info
    )
    left_panel = SimpleNamespace(log_message=Mock())
    controller = _feedback_controller()

    MainFrame._connect_controller_feedback(frame, left_panel, controller)

    apps_panel.set_run_library.assert_called_once_with(frame.run_library)
    controller.record_target_retryable.connect.assert_called_once_with(
        frame.left_panel.on_recording_target_retryable
    )
    controller.run_record_ready.connect.assert_called_once_with(frame.run_library.record_run)
    left_panel.log_message.connect.assert_called_once_with(log_service.log)
    business_log_handler = left_panel.log_message.connect.call_args.args[0]
    business_log_handler("INFO", "Operation ready")
    log_service.log.assert_called_once_with("INFO", "Operation ready")
    apps_panel.monkey_preparation_requested.connect.assert_called_once_with(
        frame.adb_controller.prepare_monkey_targets
    )
    controller.monkey_preparation_finished.connect.assert_called_once_with(
        apps_panel.on_monkey_preparation_finished
    )
    controller.current_package_received.connect.assert_called_once_with(
        frame._on_current_package_received
    )
    apps_panel.program_edit.textChanged.connect.assert_called_once_with(
        frame._invalidate_package_query
    )
    controller.device_info_updated.connect.assert_called_once_with(frame._on_device_info_updated)
    device_info_handler = controller.device_info_updated.connect.call_args.args[0]
    device_info_handler("device-secret", {"serial": "device-secret", "Model": "Demo model"})
    assert frame._device_metadata == {"device-secret": {"Model": "Demo model"}}
    frame._sync_device_metadata.assert_called_once_with(["device-secret"], incremental=True)
    log_service.log.assert_called_once_with("INFO", "Operation ready")
    assert "device-secret" not in str(log_service.log.call_args_list)




def test_main_frame_theme_action_emits_structured_debug():
    frame = SimpleNamespace(log_service=Mock())

    with (
        patch("gui.main_frame_actions.BaseStyles.current_theme", return_value="Light"),
        patch("gui.main_frame_actions.BaseStyles.toggle_theme") as toggle_theme,
    ):
        actions = MainFrameActions(frame)
        actions.toggle_theme()

    assert [call.args for call in frame.log_service.log.call_args_list] == [
        (
            "DEBUG",
            "ui.theme action=toggle current_theme=Light phase=requested",
        ),
    ]
    toggle_theme.assert_called_once_with()


def test_remote_diagnostic_redacts_active_device_and_limits_length():
    panel = SimpleNamespace(_active_device="device-secret")

    result = RemotePanel._redact_remote_diagnostic(
        panel,
        "device-secret:" + ("x" * 1200),
    )

    assert "device-secret" not in result
    assert "<device>" in result
    assert len(result) == 1000


def test_remote_launch_log_does_not_expose_command_arguments():
    panel = SimpleNamespace(
        _can_operate_device=lambda: True,
        _SESSION_STOPPING=RemotePanel._SESSION_STOPPING,
        _closing=False,
        _launch_worker=None,
        _active_device="device-secret",
        _status_label=Mock(),
        _update_status=Mock(),
        _set_running=Mock(),
        _reset_scrcpy_stop_claim=Mock(),
        _input_engine=Mock(),
        _start_warm_remote_input_session=Mock(),
        _log=Mock(),
        _scrcpy_service=Mock(),
        _remote_control=Mock(),
        _focus_scrcpy_window=Mock(),
        _warm_remote_input_session=Mock(),
        _read_stderr=Mock(),
        _process_key="scrcpy-test",
        _watchdog=Mock(),
        _process=None,
    )
    panel._scrcpy_service.start.return_value = Mock()

    with patch("gui.panels.remote_panel_scrcpy.RemotePanelScrcpy._start_process_task"):
        RemotePanel._on_launch_ready(
            panel,
            ["scrcpy.exe", "-s", "device-secret", "--window-title", "secret"],
            "1080x2400",
        )

    messages = [call.args[1] for call in panel._log.call_args_list]
    assert "Launching scrcpy" in messages
    assert all("device-secret" not in message for message in messages)
    assert all("--window-title" not in message for message in messages)


def test_mobileperf_source_logger_splits_debug_and_business_streams(monkeypatch):
    stdout = io.StringIO()
    stderr = io.StringIO()
    target = logging.getLogger("test.mobileperf.source")
    monkeypatch.delattr(sys, "frozen", raising=False)
    monkeypatch.delenv("MOBILEPERF_LOG_DIR", raising=False)
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)

    mobileperf_log._configure_logger(target)
    try:
        target.debug("diagnostic")
        target.info("progress")
    finally:
        mobileperf_log._remove_owned_handlers(target)

    assert "diagnostic" in stderr.getvalue()
    assert "diagnostic" not in stdout.getvalue()
    assert "progress" in stdout.getvalue()
    assert "progress" not in stderr.getvalue()


def test_mobileperf_frozen_logger_disables_debug(monkeypatch):
    stdout = io.StringIO()
    stderr = io.StringIO()
    target = logging.getLogger("test.mobileperf.frozen")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.delenv("MOBILEPERF_LOG_DIR", raising=False)
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)

    mobileperf_log._configure_logger(target)
    try:
        target.debug("hidden")
        target.info("visible")
    finally:
        mobileperf_log._remove_owned_handlers(target)

    assert "hidden" not in stdout.getvalue()
    assert "hidden" not in stderr.getvalue()
    assert "visible" in stdout.getvalue()
    assert not stderr.getvalue()


def test_mobileperf_logger_tolerates_windowed_runtime_without_standard_streams(monkeypatch):
    target = logging.getLogger("test.mobileperf.windowed")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.delenv("MOBILEPERF_LOG_DIR", raising=False)
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)

    mobileperf_log._configure_logger(target)
    try:
        target.debug("hidden")
        target.info("no-stream")
        assert [
            handler
            for handler in target.handlers
            if getattr(handler, mobileperf_log._HANDLER_MARKER, False)
        ] == []
    finally:
        mobileperf_log._remove_owned_handlers(target)


def test_mobileperf_formatter_redacts_runtime_values(monkeypatch):
    monkeypatch.setenv(
        "MOBILEPERF_REDACT_VALUES",
        json.dumps(["device-secret", "mail@example.test"]),
    )
    formatter = mobileperf_log._RedactingFormatter("%(message)s")
    record = logging.LogRecord(
        "mobileperf",
        logging.DEBUG,
        __file__,
        1,
        "device-secret mail@example.test",
        (),
        None,
    )

    rendered = formatter.format(record)

    assert "device-secret" not in rendered
    assert "mail@example.test" not in rendered
    assert rendered == "<redacted> <redacted>"


def test_mobileperf_redacts_individual_targets_in_worker_and_parent_logs(monkeypatch):
    runner = MobilePerfRunner(process_runner=Mock(spec=ProcessRunner))
    config = MobilePerfRunConfig(
        package=" com.example.main ; com.example.main:sync ; org.example.notes:Worker ",
    )
    values = tuple(runner._sensitive_runtime_values(config))
    monkeypatch.setenv("MOBILEPERF_REDACT_VALUES", json.dumps(values))
    monkeypatch.delattr(sys, "frozen", raising=False)
    stderr = io.StringIO()
    monkeypatch.setattr(sys, "stderr", stderr)

    message = (
        f"targets={config.package} missing com.example.main:sync or com.example.main, "
        "process org.example.notes:Worker, dumpsys package org.example.notes, "
        "file pss_org.example.notes%3A%57orker.csv"
    )
    expected = (
        "targets=<redacted> missing <redacted> or <redacted>, "
        "process <redacted>, dumpsys package <redacted>, file pss_<redacted>.csv"
    )
    record = logging.LogRecord("mobileperf", logging.ERROR, __file__, 1, message, (), None)
    rendered = mobileperf_log._RedactingFormatter("%(message)s").format(record)
    runner._write_diagnostic(message, values)

    assert rendered == expected
    assert stderr.getvalue().strip() == expected


def test_mobileperf_runner_separates_child_stderr_from_ui_stream(tmp_path):
    process_runner = Mock(spec=ProcessRunner)
    proc = Mock()
    proc.stdout = []
    proc.stderr = []
    proc.poll.return_value = None
    process_runner.start.return_value = proc
    runner = MobilePerfRunner(
        process_runner=process_runner,
        project_root=tmp_path,
        python_executable="python-test",
    )
    config = MobilePerfRunConfig(
        device_id="device-secret",
        package="com.example.secret",
        save_path=str(tmp_path / "results"),
        mailbox="mail@example.test",
    )

    runner.start(config)
    kwargs = process_runner.start.call_args.kwargs
    runner._cleanup_config_dir()

    assert kwargs["stdout"] is subprocess.PIPE
    assert kwargs["stderr"] is subprocess.PIPE
    redacted_values = json.loads(kwargs["env"]["MOBILEPERF_REDACT_VALUES"])
    assert "device-secret" in redacted_values
    assert "mail@example.test" in redacted_values


def test_mobileperf_diagnostic_stream_is_redacted_before_ide_output(monkeypatch):
    stderr = io.StringIO()
    runner = MobilePerfRunner(process_runner=Mock(spec=ProcessRunner))
    runner._last_config = MobilePerfRunConfig(
        device_id="device-secret",
        mailbox="mail@example.test",
    )
    monkeypatch.delattr(sys, "frozen", raising=False)
    monkeypatch.setattr(sys, "stderr", stderr)

    runner._write_diagnostic("device-secret mail@example.test diagnostic")

    assert "device-secret" not in stderr.getvalue()
    assert "mail@example.test" not in stderr.getvalue()
    assert "<redacted> <redacted> diagnostic" in stderr.getvalue()


def test_file_utils_get_top_dir_does_not_print(capsys):
    result = FileUtils.get_top_dir()

    captured = capsys.readouterr()
    assert result
    assert captured.out == ""
    assert captured.err == ""
