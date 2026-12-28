from unittest.mock import ANY, Mock, patch

import pytest
from PySide6.QtWidgets import QApplication

from core.exec import ProcessRunner
from gui.features.performance import PerformancePage
from gui.panels.remote_panel import RemotePanel
from gui.panels.remote_panel_ios import IOSMirrors
from services.mobileperf_runner import MobilePerfRunConfig, MobilePerfRunner


def _remote_panel(*, active_device, selected_devices, process_running=True):
    panel = RemotePanel.__new__(RemotePanel)
    panel.panel = Mock(selected_devices=selected_devices)
    panel._active_device = active_device
    panel._process = Mock() if process_running else None
    if panel._process is not None:
        panel._process.poll.return_value = None
    panel._running = process_running
    panel._remote_control = Mock()
    panel._remote_executor = Mock()
    panel._emit_remote_queue_status = Mock()
    panel._remote_submitted = 0
    panel._remote_completed = 0
    panel._log = Mock()
    return panel


def test_remote_input_targets_current_single_selection_independent_of_mirroring():
    panel = _remote_panel(
        active_device="device-a",
        selected_devices=["device-b"],
    )

    RemotePanel._send_remote_action(panel, "swipe_up")
    queued_task = panel._remote_executor.submit.call_args.args[0]
    queued_task()

    panel._remote_control.perform_action.assert_called_once_with(
        "device-b", "swipe_up", cancelled=ANY,
    )
    cancelled = panel._remote_control.perform_action.call_args.kwargs["cancelled"]
    assert not cancelled()
    assert panel._active_device == "device-a"
    panel._remote_input_closing = True
    assert cancelled()


def test_remote_input_is_available_without_a_running_mirroring_session():
    panel = _remote_panel(
        active_device=None,
        selected_devices=["device-b"],
        process_running=False,
    )

    RemotePanel._send_keyevent(panel, "HOME")
    queued_task = panel._remote_executor.submit.call_args.args[0]
    queued_task()

    panel._remote_control.send_keyevent.assert_called_once_with("device-b", "HOME", cancelled=ANY)
    cancelled = panel._remote_control.send_keyevent.call_args.kwargs["cancelled"]
    assert not cancelled()
    panel._remote_input_closing = True
    assert cancelled()
    panel._log.assert_not_called()


def test_remote_multi_device_start_snapshots_every_selected_target(tmp_path):
    panel = RemotePanel.__new__(RemotePanel)
    panel._ios_mirrors = IOSMirrors(None)
    panel.task_snapshot = Mock(return_value=None)
    panel.panel = Mock(selected_devices=["device-a", "device-b"])
    # Android 首次启动时没有 iOS 选择，也没有上轮任务需要回收。
    panel._ios_mirrors = IOSMirrors(None)
    panel.task_snapshot = Mock(return_value=None)
    panel._process = None
    panel._launch_worker = None
    panel._scrcpy_service = Mock()
    panel._scrcpy_service.resolve_executable.return_value = "C:/tools/scrcpy.exe"
    panel._set_running = Mock()
    panel._set_session_state = Mock()
    panel._update_action_states = Mock()
    panel._update_status = Mock()
    client = tmp_path / "adb.exe"
    client.touch()
    panel._scrcpy_config = Mock(
        side_effect=lambda _exe, device: Mock(device=device, adb=str(client)),
    )
    panel._log = Mock()

    worker = Mock()
    worker.isRunning.return_value = False
    with patch("gui.panels.remote_panel.ScrcpyLaunchWorker", return_value=worker) as launch:
        RemotePanel._start_scrcpy(panel)

    panel.panel.selected_devices.clear()
    assert [config.device for config in launch.call_args.args[0]] == ["device-a", "device-b"]
    assert panel.get_remote_session_devices() == ["device-a", "device-b"]
    assert [config.device for config in panel._session_config] == ["device-a", "device-b"]
    worker.start.assert_called_once()
    panel._log.assert_not_called()


def test_remote_legacy_workspace_device_is_independent_from_batch_selection():
    panel = _remote_panel(
        active_device=None,
        selected_devices=["batch-a", "batch-b"],
        process_running=False,
    )
    panel._workspace_device_id = ""
    panel._update_action_states = Mock()

    assert RemotePanel.set_workspace_device(panel, "session-device") == (
        "session-device"
    )
    assert panel.selected_devices == ["session-device"]

    panel._active_device = "running-device"
    assert RemotePanel.set_workspace_device(panel, "other-device") == (
        "running-device"
    )
    assert panel.selected_devices == ["running-device"]


def test_mobileperf_result_lookup_excludes_artifacts_that_predate_current_start(tmp_path):
    result_root = tmp_path / "mobileperf"
    package_root = result_root / "com.example.app"
    old_dir = package_root / "2026_07_25_10_00_00"
    old_dir.mkdir(parents=True)
    old_report = old_dir / "summary_old.xlsx"
    old_report.write_text("old", encoding="utf-8")

    process_runner = Mock(spec=ProcessRunner)
    proc = Mock()
    proc.stdout = []
    proc.poll.return_value = None
    proc.wait.return_value = None
    proc.returncode = 0
    process_runner.start.return_value = proc
    runner = MobilePerfRunner(
        process_runner=process_runner,
        project_root=tmp_path,
        python_executable="python-test",
    )
    config = MobilePerfRunConfig(
        package="com.example.app",
        save_path=str(result_root),
    )

    runner.start(config)
    try:
        assert runner.latest_result_dir() == ""
        assert runner.latest_report_file() == ""

        run_id = process_runner.start.call_args.kwargs["env"]["MOBILEPERF_RUN_ID"]
        new_dir = package_root / f"2026_07_25_10_05_00_{run_id}"
        new_dir.mkdir()
        new_report = new_dir / "summary_new.xlsx"
        new_report.write_text("new", encoding="utf-8")

        assert runner.latest_result_dir() == str(new_dir)
        assert runner.latest_report_file() == str(new_report)
    finally:
        runner.stop(timeout=0)


@pytest.mark.parametrize(
    ("exit_code", "report_path", "expected_status", "expected_progress"),
    [
        (0, "D:/results/current/summary.xlsx", "Completed", 100),
        (0, "", "Warning", 99),
        (3, "", "Failed", 99),
        (3, "D:/results/current/summary.xlsx", "Warning", 99),
        (None, "D:/results/current/summary.xlsx", "Warning", 99),
    ],
)
def test_performance_page_completion_state_requires_current_successful_report(
    exit_code,
    report_path,
    expected_status,
    expected_progress,
):
    _app = QApplication.instance() or QApplication([])
    dialog = PerformancePage(device_ip="device-1")
    try:
        dialog._runner = Mock(spec=MobilePerfRunner)
        # 本组验证进程已经结束后的报告结果；活动进程应由完成回调保护拒绝。
        dialog._runner.is_running.return_value = False
        dialog._runner.last_config = Mock()
        dialog._runner.last_exit_code = exit_code
        dialog._runner.latest_result_dir.return_value = "D:/results/current"
        dialog._runner.latest_report_file.return_value = report_path
        dialog._runner_finished_handled = False
        dialog._run_started_at = None
        dialog._run_duration_seconds = 60
        dialog._set_progress(99)

        dialog._mark_runner_finished()

        assert dialog.status_label.text() == expected_status
        assert dialog.progress_bar.value() == expected_progress
        if expected_status != "Completed":
            assert dialog.progress_bar.value() < 100
    finally:
        dialog.close()
