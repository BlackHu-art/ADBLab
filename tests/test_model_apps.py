"""应用管理查询、操作与详情补全回归。按 ADR-0003 第二阶段从 test_model_execution 拆分。"""

import os
import subprocess
import threading
from unittest.mock import Mock, call, patch

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QTreeWidgetItem

from controllers._app import ADBAppMixin
from core.exec import CommandResult
from gui.features.app_manager import AppDetailsPage, AppManagerPage
from gui.styles import BaseStyles
from models.adb_app import ADBApp
from models.adb_testing import ADBTesting
from models.base.focus_detector import detect_current_package, extract_package_name
from services.apps.install_batch import InstallBatchUseCase, InstallRequest, InstallUnit
from services.devices.device_batch import DeviceBatchUseCase
from services.tasks.action_results import ActionResults
from services.tasks.operations import OperationManager, OperationUnitGate


@pytest.fixture(autouse=True)
def current_android_user(monkeypatch):
    # 本文件隔离用户查询，保留原业务命令的取消、次数与失败断言；真实用户准入另有回归。
    from models.app_manager_worker import AppManagerWorker

    monkeypatch.setattr(AppManagerWorker, "_read_current_user", lambda self: 0)


def test_app_snapshot_emits_details_and_permissions_from_one_query():
    from models.app_manager_worker import AppManagerWorker

    worker = AppManagerWorker("device-1", "app_snapshot", package_name="com.example.app")
    details, permissions = [], []
    worker.app_details_loaded.connect(details.append)
    worker.permissions_loaded.connect(lambda *parts: permissions.append(parts))
    output = (
        "Packages:\n  Package [com.example.app] (123abc):\n"
        "    versionCode=7\n    versionName=1.2\n"
        "    requested permissions:\n      android.permission.CAMERA\n"
        "    User 0: installed=true\n      runtime permissions:\n"
        "        android.permission.CAMERA: granted=true\n"
    )
    with patch(
        "models.app_manager_worker.CommandRunner.run",
        return_value=CommandResult(True, output=output),
    ) as run:
        worker.run()
    assert len(details) == len(permissions) == 1
    assert details[0]["Version"] == "1.2 (code 7)"
    assert permissions[0][1] == ["android.permission.CAMERA"]
    assert permissions[0][2] == [("android.permission.CAMERA", True)]
    assert run.call_count == 1


def test_app_snapshot_discards_both_parts_when_cancelled_during_read():
    from models.app_manager_worker import AppManagerWorker

    worker = AppManagerWorker("device-1", "app_snapshot", package_name="com.example.app")
    details, permissions = [], []
    worker.app_details_loaded.connect(details.append)
    worker.permissions_loaded.connect(lambda *parts: permissions.append(parts))

    def run(_command, *, cancelled=None, **_kwargs):
        worker.abort()
        assert cancelled is not None and cancelled()
        return CommandResult(True, output="versionCode=7\n")

    with patch("models.app_manager_worker.CommandRunner.run", side_effect=run) as command:
        worker.run()
    assert command.call_count == 1
    assert details == permissions == []


def test_focus_fallbacks_share_one_total_budget():
    clock, budgets = [10.0], []

    def run(_command, *, timeout):
        budgets.append(timeout)
        clock[0] += timeout
        return CommandResult(False, error="timeout")

    with (
        patch("core.exec._adb_runtime", Mock(can_shell_fast=Mock(return_value=True))),
        patch("models.base.focus_detector.monotonic", side_effect=lambda: clock[0], create=True),
    ):
        result = detect_current_package("device-1", runner=Mock(run=run), timeout=6)
    assert not result["success"]
    assert budgets == [5, 1]


def test_focus_native_query_accepts_six_second_startup_with_one_total_deadline():
    clock, budgets = [10.0], []

    def run(_command, *, timeout):
        budgets.append(timeout)
        clock[0] += min(timeout, 6)
        return CommandResult(
            timeout >= 6, output="mCurrentFocus=com.example.app/.Main" if timeout >= 6 else "",
        )

    with (
        patch("core.exec._adb_runtime", None),
        patch("models.base.focus_detector.monotonic", side_effect=lambda: clock[0]),
    ):
        result = detect_current_package("device-1", runner=Mock(run=run))
    assert result["success"] is True
    assert result["package_name"] == "com.example.app"
    assert budgets == [15]


def test_focus_native_fallback_never_extends_explicit_total_deadline():
    clock, budgets = [10.0], []

    def run(_command, *, timeout):
        budgets.append(timeout)
        clock[0] += timeout
        return CommandResult(False, error="timeout")

    with (
        patch("core.exec._adb_runtime", None),
        patch("models.base.focus_detector.monotonic", side_effect=lambda: clock[0]),
    ):
        result = detect_current_package("device-1", runner=Mock(run=run), timeout=6)
    assert not result["success"]
    assert budgets == [6]


def test_focus_query_respects_callers_earlier_absolute_deadline():
    clock, budgets = [10.0], []

    def run(_command, *, timeout):
        budgets.append(timeout)
        clock[0] += timeout
        return CommandResult(False, error="timeout")

    with (
        patch("core.exec._adb_runtime", None),
        patch("models.base.focus_detector.monotonic", side_effect=lambda: clock[0]),
    ):
        result = detect_current_package("device-1", runner=Mock(run=run), deadline=12)
    assert not result["success"]
    assert budgets == [2]


def test_restart_app_does_not_launch_after_force_stop_failure():
    model = Mock()
    model._run.side_effect = [
        {"success": False, "error": "force-stop denied"},
        {"success": True, "output": "Events injected: 1"},
    ]

    result = ADBApp.restart_app_async.__wrapped__(model, "device-1", "com.example.app", 2)

    model._run.assert_called_once()
    assert result["success"] is False
    assert result["error"] == "force-stop denied"
    assert result["output"] == "force-stop denied"
    assert result["package_name"] == "com.example.app"
    assert result["index"] == 2


def test_restart_app_preserves_launch_failure_and_stop_output():
    model = Mock()
    model.is_shutting_down.return_value = False
    model._run.side_effect = [
        {"success": True, "output": "stopped"},
        {"success": False, "error": "launcher unavailable"},
    ]

    result = ADBApp.restart_app_async.__wrapped__(model, "device-1", "com.example.app", 1)

    assert model._run.call_count == 2
    assert result["success"] is False
    assert result["error"] == "launcher unavailable"
    assert result["output"] == "stopped\nlauncher unavailable"


def test_restart_cancelled_while_launcher_is_queued_keeps_manual_recovery_hint():
    model = ADBApp()
    stopped = threading.Event()

    def command(args, **options):
        if "force-stop" in args:
            return {"success": True, "output": "stopped"}
        stopped.set()
        assert options["cancel_before_start"]()
        return {"success": False, "cancelled": True, "error": "Cancelled"}

    with patch.object(model, "_run", side_effect=command):
        result = ADBApp.restart_app_async.__wrapped__(
            model, "device-1", "com.example.app", 1, cancelled=stopped.is_set,
        )
    assert result["cancelled"] and not result["success"]
    assert result["output"] == "stopped"
    assert "已停止" in result["error"] and "手动" in result["error"]


def test_restart_app_launches_after_successful_stop():
    model = Mock()
    model.is_shutting_down.return_value = False
    model._run.side_effect = [
        {"success": True, "output": "stopped"},
        {"success": True, "output": "Events injected: 1"},
    ]

    result = ADBApp.restart_app_async.__wrapped__(model, "device-1", "com.example.app", 1)

    assert model._run.call_count == 2
    assert model._run.call_args_list[0].args[0][4:6] == ["am", "force-stop"]
    assert model._run.call_args_list[1].args[0][4] == "monkey"
    assert result["success"] is True
    assert result["output"] == "stopped\nEvents injected: 1"
    assert "error" not in result


def _app_manager_for_unit_tests():
    class UnitDialog:
        pass

    _app = QApplication.instance() or QApplication([])
    dialog = UnitDialog()
    dialog._apps_data = []
    dialog._app_labels = {}
    dialog._app_versions = {}
    dialog._detail_cache = {}
    dialog._loaded_detail_packages = set()
    dialog._failed_detail_packages = set()
    dialog._pending_detail_packages = set()
    dialog._detail_worker_running = False
    dialog._detail_worker = None
    dialog._load_in_progress = False
    dialog.load_state = "idle"
    dialog._active_load_request = 0
    dialog._detail_row_by_pkg = {}
    dialog._detail_icon_by_pkg = {}
    dialog._view_mode = False
    dialog._syncing_selection = False
    dialog._closing = False
    dialog._android_user_id = 0
    dialog._android_user_ready = True
    dialog.device_ip = "device-1"
    dialog.status_bar = Mock()
    dialog.log = Mock()
    dialog._track_worker = Mock()
    dialog._create_read_worker = AppManagerPage._create_read_worker.__get__(dialog)
    dialog._start_read_worker = AppManagerPage._start_read_worker.__get__(dialog)
    dialog._detail_timer = Mock()
    dialog._detail_timer.isActive.return_value = False
    dialog._detail_timer.start = Mock()
    dialog._detail_timer.stop = Mock()
    dialog._detail_filter_timer = Mock(spec_set=["stop", "start", "isActive"])
    dialog._detail_filter_timer.isActive.return_value = False
    dialog._filter = Mock()
    dialog.search_input = Mock(text=Mock(return_value=""))
    dialog.type_filter = Mock(currentData=Mock(return_value="All"))
    dialog._form_controller = Mock(spec_set=["_update_view_geometry"])
    dialog._icons_controller = Mock(spec_set=[
        "reset", "decorate", "schedule", "retain_packages", "validate_metadata", "busy",
        "merge_pending_jump",
    ])
    dialog._icons_controller.busy = False
    dialog._icons_controller.merge_pending_jump.return_value = False
    dialog.model = Mock()
    dialog.model.rowCount.return_value = 0
    dialog.model.removeRows = Mock()
    dialog.tree = Mock()
    dialog.tree.rootIndex.return_value = Mock()
    dialog.tree.viewport.return_value.rect.return_value = Mock()
    dialog.proxy = Mock()
    dialog.proxy.applied_filters = ("", "All")
    dialog.proxy.rowCount.return_value = 0
    dialog.icon_list = Mock()
    dialog.icon_list.clear = Mock()
    dialog.icon_list.addTopLevelItem = Mock()
    dialog.icon_list.topLevelItemCount.return_value = 0
    dialog.search_input = Mock()
    dialog.search_input.text.return_value = ""
    dialog.type_filter = Mock()
    dialog.type_filter.currentData.return_value = "All"
    dialog._sync_selection_views = Mock()
    dialog._update_selection_ui = Mock()
    dialog._gen_icon = AppManagerPage._gen_icon
    dialog._on_detail = lambda *args: AppManagerPage._on_detail(dialog, *args)
    dialog._on_metadata = lambda data: AppManagerPage._on_metadata(dialog, data)
    dialog._on_detail_worker_finished = lambda packages=None: (
        AppManagerPage._on_detail_worker_finished(dialog, packages)
    )
    dialog._has_unloaded_details = lambda: AppManagerPage._has_unloaded_details(dialog)
    dialog._next_unloaded_detail_packages = lambda limit=30: (
        AppManagerPage._next_unloaded_detail_packages(dialog, limit)
    )
    dialog._can_operate = Mock(return_value=True)
    dialog._schedule_visible_detail_load = lambda delay_ms=120: (
        AppManagerPage._schedule_visible_detail_load(dialog, delay_ms)
    )
    return dialog


def test_app_manager_populate_schedules_visible_details_only():
    dialog = _app_manager_for_unit_tests()

    with patch("gui.dialogs.app_manager.AppManagerWorker") as worker:
        AppManagerPage._populate(dialog, [("Demo", "com.example.demo", "Enabled", "User")])

    worker.assert_not_called()
    dialog._detail_timer.start.assert_called()
    assert dialog._detail_row_by_pkg == {"com.example.demo": 0}
    assert "com.example.demo" in dialog._detail_icon_by_pkg
    dialog.status_bar.setText.assert_called()
    dialog._form_controller._update_view_geometry.assert_called_once_with()


def test_app_manager_detail_update_uses_cached_indexes():
    dialog = _app_manager_for_unit_tests()
    icon_item = QTreeWidgetItem(["", "Demo", "com.example.demo", ""])
    icon_item.setData(0, Qt.ItemDataRole.UserRole, "com.example.demo")
    name_item = Mock()
    version_item = Mock()
    dialog._detail_icon_by_pkg = {"com.example.demo": icon_item}
    dialog._detail_row_by_pkg = {"com.example.demo": 2}
    dialog.model.item.side_effect = lambda row, col: {
        (2, 1): name_item,
        (2, 3): version_item,
    }.get((row, col))

    AppManagerPage._on_detail(dialog, "com.example.demo", "Demo", "1.0 (1)", "2026-05-31")

    assert dialog._detail_cache["com.example.demo"] == ("Demo", "1.0 (1)", "2026-05-31")
    assert icon_item.text(1) == "Demo"
    assert all(icon_item.toolTip(column) == "Demo\ncom.example.demo\n1.0 (1)"
               for column in range(4))
    name_item.setText.assert_called_once_with("Demo")
    version_item.setText.assert_called_once_with("1.0 (1)")
    assert dialog.model.item.call_count == 2


def test_app_manager_load_visible_details_starts_small_worker_batch():
    dialog = _app_manager_for_unit_tests()
    dialog._visible_detail_packages = Mock(return_value=["com.example.one", "com.example.two"])

    with patch("gui.dialogs.app_manager.AppManagerWorker") as worker_cls:
        worker = worker_cls.return_value
        AppManagerPage._load_visible_details(dialog)

    worker_cls.assert_called_once_with(
        "device-1",
        "load_metadata_batch",
        packages=["com.example.one", "com.example.two"],
        user_id=0,
    )
    assert dialog._pending_detail_packages == {"com.example.one", "com.example.two"}
    assert dialog._detail_worker_running is True
    worker.app_detail_batch.connect.assert_called_once_with(dialog._on_detail)
    worker.start.assert_called_once()


def test_app_manager_worker_load_detail_batch_uses_single_batched_shell():
    from models.app_manager_worker import AppManagerWorker

    worker = AppManagerWorker("device-1", "load_detail_batch", packages=[])
    emitted = []
    worker.app_detail_batch.connect(lambda *args: emitted.append(args))
    output = (
        "__ADBLAB_PKG_BEGIN_0__\n"
        "nonLocalizedLabel=One App\n"
        "versionName=1.2\n"
        "versionCode=12\n"
        "firstInstallTime=2026-01-02\n"
        "__ADBLAB_PKG_END_0__\n"
        "__ADBLAB_PKG_BEGIN_1__\n"
        "versionName=2.0\n"
        "versionCode=20\n"
        "__ADBLAB_PKG_END_1__\n"
    )

    with patch.object(
        worker, "_adb", return_value=CommandResult(success=True, output=output)
    ) as adb:
        worker._load_detail_batch(["com.example.one", "com.example.two"])

    adb.assert_called_once()
    assert adb.call_args.args[0] == "shell"
    assert "dumpsys package com.example.one" in adb.call_args.args[1]
    assert emitted == [
        ("com.example.one", "One App", "1.2 (12)", "2026-01-02"),
        ("com.example.two", "two", "2.0 (20)", ""),
    ]


def test_app_manager_detail_worker_continues_after_first_visible_page():
    dialog = _app_manager_for_unit_tests()
    dialog._apps_data = [
        ("One", "com.example.one", "Enabled", "User"),
        ("Two", "com.example.two", "Enabled", "User"),
        ("Three", "com.example.three", "Enabled", "User"),
    ]
    dialog._detail_cache = {
        "com.example.one": ("One", "1.0", ""),
        "com.example.two": ("Two", "2.0", ""),
    }
    dialog._loaded_detail_packages = {"com.example.one", "com.example.two"}
    dialog._pending_detail_packages = {"com.example.two"}

    AppManagerPage._on_detail_worker_finished(dialog, ["com.example.two"])

    dialog._detail_timer.start.assert_called()
    dialog.status_bar.setText.assert_not_called()


def test_app_manager_load_visible_details_falls_back_to_next_unloaded_batch():
    dialog = _app_manager_for_unit_tests()
    dialog._apps_data = [
        ("One", "com.example.one", "Enabled", "User"),
        ("Two", "com.example.two", "Enabled", "User"),
    ]
    dialog._detail_cache = {"com.example.one": ("One", "1.0", "")}
    dialog._loaded_detail_packages = {"com.example.one"}
    dialog._visible_detail_packages = Mock(return_value=[])

    with patch("gui.dialogs.app_manager.AppManagerWorker") as worker_cls:
        AppManagerPage._load_visible_details(dialog)

    worker_cls.assert_called_once_with(
        "device-1",
        "load_metadata_batch",
        packages=["com.example.two"],
        user_id=0,
    )
    assert dialog._pending_detail_packages == {"com.example.two"}


def test_app_details_page_dispose_disconnects_theme_handler():
    _app = QApplication.instance() or QApplication([])
    page = AppDetailsPage(None, "device-1", "com.example.demo")

    with patch("gui.dialogs.app_manager_details.safe_disconnect") as disconnect:
        assert page.request_dispose("test") is True

    assert page._closing is True
    assert disconnect.call_args_list == [
        call(BaseStyles.theme_changed, page._apply_theme),
        call(BaseStyles.fonts_changed, page._apply_theme),
    ]
    page.deleteLater()


def test_extract_package_name_ignores_log_prefix_and_returns_real_package():
    output = "ACTIVITY Sys2038: com.example.app/.MainActivity pid=123"

    assert extract_package_name(output) == "com.example.app"


def test_kill_process_rejects_unicode_digit_pid_without_raising():
    from types import SimpleNamespace

    from controllers._media import ADBMediaMixin

    events = []
    model = Mock()
    fake = SimpleNamespace(
        _require_devices=lambda *_args: True,
        _emit_operation=lambda _kind, ok, _message: events.append(ok),
        advanced_model=model,
    )

    ADBMediaMixin.kill_process(fake, ["device-1"], "²")

    model.kill_process_async.assert_not_called()
    assert events == [False]


def test_file_pull_rejects_parent_directory_target(tmp_path):
    from types import SimpleNamespace

    from controllers._file import ADBFileMixin

    pull = Mock()
    events = []
    fake = SimpleNamespace(
        _require_devices=lambda _devices, _operation: True,
        _get_screenshot_dir=lambda: str(tmp_path),
        advanced_model=SimpleNamespace(pull_file_async=pull),
        _emit_operation=lambda _kind, ok, message: events.append((ok, message)),
    )

    ADBFileMixin.file_pull(fake, ["device-1"], "/sdcard/..")

    pull.assert_not_called()
    assert events and events[0][0] is False


def test_file_pull_uses_distinct_names_for_multiple_devices(tmp_path):
    from types import SimpleNamespace

    from controllers._file import ADBFileMixin

    pull = Mock()
    fake = SimpleNamespace(
        _require_devices=lambda _devices, _operation: True,
        _get_screenshot_dir=lambda: str(tmp_path),
        advanced_model=SimpleNamespace(pull_file_async=pull),
        _emit_operation=lambda *_args: None,
    )

    ADBFileMixin.file_pull(fake, ["device-1", "device-2"], "/sdcard/a.txt")

    paths = [call.args[2] for call in pull.call_args_list]
    assert len(paths) == 2
    assert len(set(paths)) == 2
    assert all(path.startswith(str(tmp_path)) for path in paths)


def test_pull_anr_failure_without_message_reports_real_error():
    from types import SimpleNamespace

    from controllers._app import ADBAppMixin

    events = []
    fake = SimpleNamespace(
        _emit_operation=lambda _kind, ok, message: events.append((ok, message)),
    )
    ADBAppMixin._process_pull_anr_result(fake, {"success": False, "error": "disk full"})

    assert events and events[0][0] is False
    assert "disk full" in events[0][1]


def test_pull_anr_directory_failure_keeps_message(monkeypatch, tmp_path):
    from models.adb_testing import ADBTesting

    model = ADBTesting.__new__(ADBTesting)
    monkeypatch.setattr(
        "models.adb_testing.os.makedirs", Mock(side_effect=OSError("denied")),
    )
    result = ADBTesting.pull_anr_files_async.__wrapped__(
        model, "device-1", "name", str(tmp_path), 1,
    )

    assert result["success"] is False
    assert result["message"]
    assert result["index"] == 1


def test_extract_package_name_prefers_focus_line_over_other_packages():
    output = (
        "ACTIVITY com.android.launcher3/.Launcher\n"
        "mCurrentFocus=Window{u0 com.example.app/.MainActivity}"
    )

    assert extract_package_name(output) == "com.example.app"


@pytest.mark.parametrize(("output", "package"), [
    ("taskId=1: org.old/.A visible=false topActivity=ComponentInfo{org.old/.A}", ""),
    ("invisible=true topActivity=ComponentInfo{org.old/.A}", ""),
    ("warning: visible=true topActivity=ComponentInfo{org.old/.A}", ""),
    ("mCurrentFocus=Window{a u0 state extras org.old/.A}", ""),
    ("taskId=1: userId=0 visible=true topActivity=ComponentInfo{org.live/.A}\n"
     "taskId=2: userId=10 visible=true topActivity=ComponentInfo{org.live/.A}", ""),
    ("mFocusedApp=ActivityRecord{f u0 org.old/.A}\n"
     "mCurrentFocus=Window{a u0 org.live/.M}", "org.live"),
    ("mCurrentFocus=Window{a u10 org.live/.M} visible=true", "org.live"),
    ("ACTIVITY org.live/.Main pid=44 extras={org.old/.Other}", "org.live"),
    ("mCurrentFocus=Window{a u0 org.live/.M", ""),
    ("mCurrentFocus=Window{a ufoo org.live/.M}", ""),
    ("ACTIVITY org.one/.A\nACTIVITY org.two/.B", ""),
])
def test_focus_requires_positive_component_evidence(output, package):
    assert extract_package_name(output) == package


def test_focus_conflict_cannot_be_overridden_by_an_old_activity():
    runner = Mock()
    runner.run.side_effect = [
        CommandResult(True, "taskId=1: org.old/.A visible=false "
                            "topActivity=ComponentInfo{org.old/.A}"),
        CommandResult(True, "mCurrentFocus=org.one/.A\nmCurrentFocus=org.two/.B"),
        CommandResult(True, "ACTIVITY org.old/.A"),
    ]
    assert not detect_current_package("fixture", runner)["success"]
    assert 2 <= runner.run.call_count <= 3


@pytest.mark.parametrize("order", [False, True])
def test_split_screen_uses_window_probe_for_ambiguous_stacks(order):
    runner = Mock()
    tasks = [f"visible=true topActivity=ComponentInfo{{{pkg}/.A}}"
             for pkg in ("org.one", "org.two")]
    runner.run.side_effect = [
        CommandResult(True, "\n".join(tasks[::-1] if order else tasks)),
        CommandResult(True, "mCurrentFocus=Window{a u0 org.two/.B}"),
    ]
    assert detect_current_package("fixture", runner)["package_name"] == "org.two"
    assert runner.run.call_count == 2


def test_extract_package_name_prefers_visible_top_activity():
    output = (
        "taskId=3: com.android.settings/com.android.settings.Settings "
        "visible=false "
        "topActivity=ComponentInfo{com.android.settings/com.android.settings.Settings}\n"
        "taskId=2: com.android.launcher3/com.android.launcher3.Launcher "
        "visible=true "
        "topActivity=ComponentInfo{com.android.launcher3/com.android.launcher3.Launcher}"
    )

    assert extract_package_name(output) == "com.android.launcher3"


def test_detect_current_package_uses_lightweight_activity_stack_first():
    runner = Mock()
    runner.run.return_value = CommandResult(
        success=True,
        output=(
            "taskId=9: com.example.app/com.example.app.MainActivity "
            "visible=true topActivity=ComponentInfo{com.example.app/com.example.app.MainActivity}"
        ),
    )

    with patch("core.exec._adb_runtime", Mock(can_shell_fast=Mock(return_value=True))):
        result = detect_current_package("device-1", runner=runner)

    assert result == {
        "success": True,
        "device_ip": "device-1",
        "package_name": "com.example.app",
    }
    runner.run.assert_called_once_with(
        [
            "adb",
            "-s",
            "device-1",
            "shell",
            "cmd",
            "activity",
            "stack",
            "list",
        ],
        timeout=5,
    )


def test_detect_current_package_quotes_shell_pipeline_for_device():
    import shlex

    runner = Mock()
    runner.run.side_effect = [
        CommandResult(success=False, error="unavailable"),
        CommandResult(
            success=True,
            output="mCurrentFocus=Window{1 u0 com.example.app/com.example.app.MainActivity}",
        ),
    ]

    result = detect_current_package("device-1", runner=runner, timeout=6)

    assert result["success"] is True
    shell_command = runner.run.call_args_list[1].args[0]
    assert shell_command[-1] == shlex.quote(
        "dumpsys window | grep -E 'mCurrentFocus|mFocusedApp'"
    )


def test_detect_current_package_falls_back_to_resumed_activity():
    runner = Mock()
    runner.run.side_effect = [
        CommandResult(success=True, output=""),
        CommandResult(success=True, output=""),
        CommandResult(success=True, output="mResumedActivity: com.example.app/.MainActivity"),
    ]

    result = detect_current_package("device-1", runner=runner)

    assert result["success"] is True
    assert result["package_name"] == "com.example.app"
    assert runner.run.call_count == 3


def test_adb_testing_shutdown_stops_managed_processes():
    model = ADBTesting()
    model._procs = Mock(active_keys=[])

    model.shutdown()

    model._procs.stop_all.assert_called_once()
    assert "*" in model._aborted_devices


def test_run_monkey_test_reports_nonzero_exit_as_failure(tmp_path):
    model = ADBTesting()
    model._procs = Mock()
    model._procs.active_keys = []
    logcat_proc = Mock()
    monkey_proc = Mock(pid=1234)
    monkey_proc.poll.side_effect = [None, 1, 1]
    model._procs.start.side_effect = [logcat_proc, monkey_proc]
    model._procs.stop.return_value = None

    with (
        patch.object(model, "_run", return_value={"success": True, "output": ""}),
        patch.object(model, "_get_current_package", return_value="com.example.app"),
        patch.object(model, "_wait_for_monkey_abort", return_value=False),
        patch("models.adb_testing.time.sleep"),
    ):
        result = ADBTesting.run_monkey_test_async.__wrapped__(
            model,
            "device-1",
            "com.example.app",
            {"events": 10},
            "com_example_app",
            str(tmp_path),
            1,
        )

    assert result["success"] is False
    assert result["error"] == "Monkey exited with code 1"
    assert result["duration"]


def test_run_monkey_test_reports_repeated_timeouts_as_failure(tmp_path):
    model = ADBTesting()
    model._procs = Mock()
    model._procs.active_keys = []
    logcat_proc = Mock()
    monkey_proc = Mock(pid=1234)
    monkey_proc.poll.return_value = None
    model._procs.start.side_effect = [logcat_proc, monkey_proc]
    model._procs.stop.return_value = None

    timeout = subprocess.TimeoutExpired(cmd="dumpsys", timeout=5)
    with (
        patch.object(model, "_run", return_value={"success": True, "output": ""}),
        patch.object(model, "_get_current_package", side_effect=[timeout, timeout, timeout]),
        patch.object(model, "_wait_for_monkey_abort", return_value=False),
        patch("models.adb_testing.time.sleep"),
    ):
        result = ADBTesting.run_monkey_test_async.__wrapped__(
            model,
            "device-1",
            "com.example.app",
            {"events": 10},
            "com_example_app",
            str(tmp_path),
            1,
        )

    assert result["success"] is False
    assert result["error"] == "Device appears disconnected"


def test_get_current_package_uses_shared_detector():
    model = ADBApp()

    with patch("models.adb_app.detect_current_package") as detect:
        detect.return_value = {
            "success": True,
            "device_ip": "device-1",
            "package_name": "com.example.app",
        }

        result = model.get_current_package("device-1")

    assert result["success"] is True
    assert result["package_name"] == "com.example.app"
    detect.assert_called_once_with("device-1", cancelled=model.is_shutting_down)
    assert not detect.call_args.kwargs["cancelled"]()
    model.begin_shutdown()
    assert detect.call_args.kwargs["cancelled"]()


def test_install_apk_uses_run_helper_and_preserves_result_fields():
    model = ADBApp()

    with patch.object(model, "_run") as run:
        run.return_value = {
            "success": True,
            "output": "Success",
            "device_ip": "device-1",
            "apk_path": "demo.apk",
            "index": 1,
            "apk_name": "demo.apk",
        }

        result = model.install_apk("device-1", "demo.apk", "demo.apk", 1)

    assert result["success"] is True
    assert result["apk_name"] == "demo.apk"
    run.assert_called_once_with(
        ["adb", "-s", "device-1", "install", "-r", "demo.apk"],
        timeout=120,
        device_ip="device-1",
        apk_path="demo.apk",
        index=1,
        apk_name="demo.apk",
        operation="install",
        cancel_before_start=None,
    )


def test_parse_apk_info_accepts_existing_apk_case_insensitively():
    controller = ADBAppMixin.__new__(ADBAppMixin)
    controller.app_model = Mock()
    controller._emit_operation = Mock()
    controller.action_results = ActionResults(lambda _result: None)
    controller._shutting_down = False
    controller.apk_picker = Mock()
    controller.apk_picker.select_one.return_value = "C:/tmp/DEMO.APK"

    with patch("controllers._app.os.path.isfile", return_value=True):
        ADBAppMixin.parse_apk_info(controller)

    controller.apk_picker.select_one.assert_called_once_with()
    controller.app_model.parse_apk_info_async.assert_called_once_with("C:/tmp/DEMO.APK")
    assert controller._emit_operation.call_args.args[1] is True


def test_parse_apk_info_rejects_missing_file():
    controller = ADBAppMixin.__new__(ADBAppMixin)
    controller.app_model = Mock()
    controller._emit_operation = Mock()
    controller.action_results = ActionResults(lambda _result: None)
    controller._shutting_down = False
    controller.apk_picker = Mock()
    controller.apk_picker.select_one.return_value = "C:/tmp/demo.apk"

    with patch("controllers._app.os.path.isfile", return_value=False):
        ADBAppMixin.parse_apk_info(controller)

    controller.app_model.parse_apk_info_async.assert_not_called()
    controller._emit_operation.assert_called_once()
    assert controller._emit_operation.call_args.args[1] is False



def test_app_controller_install_submission_uses_metadata_without_early_completion():
    controller = Mock()
    controller.operation_manager = OperationManager()
    controller._emit_operation = Mock()
    controller.log_service = Mock()
    controller.app_model = Mock()
    controller.executor = Mock()
    controller._install_terminal_lock = threading.RLock()
    controller._install_starting_operations = set()
    operation = controller.operation_manager.begin(
        "install",
        operation_id="operation-1",
        unit_ids=("task-1",),
    )
    controller.operation_manager.mark_running(operation.operation_id)
    unit = InstallUnit(
        "task-1",
        1,
        InstallRequest("device-1", "demo.apk", "demo.apk"),
    )
    owner_token = object()
    controller.install_batch_use_case = InstallBatchUseCase(controller.operation_manager)
    controller.install_batch_use_case._active_units[operation.operation_id] = (unit,)
    controller.install_batch_use_case._active_owner_tokens[operation.operation_id] = owner_token
    controller.install_batch_use_case._active_kinds[operation.operation_id] = operation.kind
    controller.install_batch_use_case._active_generations[operation.operation_id] = (
        operation.generation_token
    )

    ADBAppMixin._submit_install_unit(
        controller,
        operation.operation_id,
        unit,
        owner_token=owner_token,
    )

    controller.executor.submit.assert_not_called()
    gate = controller.app_model.install_apk_async.call_args.kwargs["_unit_gate"]
    assert gate == OperationUnitGate(
        controller.operation_manager, "operation-1", "install", "task-1",
        operation.generation_token,
    )
    controller.app_model.install_apk_async.assert_called_once_with(
        "device-1",
        "demo.apk",
        "demo.apk",
        1,
        "install",
        _operation_id="operation-1",
        _operation_kind="install",
        _operation_task_id="task-1",
        _operation_unit_id="task-1",
        _operation_target_id="device-1",
        _operation_owner_token=owner_token,
        _operation_generation_token=operation.generation_token,
        _unit_gate=gate,
        cancelled=gate.cancelled,
        _result_context={"device_ip": "device-1", "apk_path": "demo.apk", "apk_name": "demo.apk"},
    )
    controller._emit_operation.assert_not_called()


def test_app_controller_direct_async_paths_skip_python_executor():
    controller = ADBAppMixin.__new__(ADBAppMixin)
    controller._pending_lock = threading.Lock()
    controller._batch_starts = {}
    controller.device_batches = DeviceBatchUseCase(OperationManager())
    controller._emit_operation = Mock()
    controller._reject_concurrent_batch = Mock(return_value=False)
    controller.app_model = Mock()
    controller.executor = Mock()

    ADBAppMixin.clear_app_data(controller, ["device-1"], "com.example")
    ADBAppMixin.restart_app(controller, ["device-1"], "com.example")
    ADBAppMixin.get_current_activity(controller, ["device-1"])

    controller.executor.submit.assert_not_called()
    for operation, method, args in (
        ("clear_data", "clear_app_data_async", ("device-1", "com.example", 1)),
        ("restart_app", "restart_app_async", ("device-1", "com.example", 1)),
        ("current_activity", "get_current_activity_async", ("device-1", 1)),
    ):
        start = controller._batch_starts[operation]
        submitted = getattr(controller.app_model, method)
        gate = submitted.call_args.kwargs["_unit_gate"]
        assert gate == controller.device_batches.execution_gate(start, start.units[0])
        context = {
            "_device_batch_id": start.operation_id,
            "_device_batch_unit_id": start.units[0].unit_id,
            "_device_batch_generation": start.generation,
            "device_ip": "device-1", "index": 1,
        }
        if operation != "current_activity":
            context["package_name"] = "com.example"
        submitted.assert_called_once_with(
            *args, _result_context=context, _unit_gate=gate, cancelled=gate.cancelled,
        )


def test_reject_concurrent_batch_blocks_second_same_op_start():
    controller = ADBAppMixin.__new__(ADBAppMixin)
    controller._emit_operation = Mock()
    controller._pending_lock = threading.Lock()
    controller._batch_starts = {}
    controller.device_batches = DeviceBatchUseCase(OperationManager())
    controller.app_model = Mock()

    ADBAppMixin.uninstall_apk(controller, ["device-1"], "com.example")

    start = controller._batch_starts["uninstall"]
    gate = controller.app_model.uninstall_app_async.call_args.kwargs["_unit_gate"]
    assert gate == controller.device_batches.execution_gate(start, start.units[0])
    controller.app_model.uninstall_app_async.assert_called_once_with(
        "device-1", "com.example", 1, _result_context={
            "_device_batch_id": start.operation_id,
            "_device_batch_unit_id": start.units[0].unit_id,
            "_device_batch_generation": start.generation,
            "device_ip": "device-1", "index": 1, "package_name": "com.example",
        },
        _unit_gate=gate, cancelled=gate.cancelled,
    )
    assert "uninstall" in controller._batch_starts

    # 同类批次尚未收口时，第二次启动应被拒绝且不发起新批次。
    controller.app_model.uninstall_app_async.reset_mock()
    ADBAppMixin.uninstall_apk(controller, ["device-2"], "com.example")

    controller.app_model.uninstall_app_async.assert_not_called()
    rejected = controller._emit_operation.call_args_list[-1]
    assert rejected.args[:2] == ("uninstall", False)
    assert "already in progress" in rejected.args[2]


def test_parse_apk_info_reports_missing_file():
    model = ADBApp()
    with patch("models.adb_app.os.path.isfile", return_value=False):
        result = ADBApp.parse_apk_info_async.__wrapped__(model, "missing.apk")

    assert result["success"] is False
    assert "APK file not found" in result["error"]


def test_parse_apk_info_reports_missing_aapt():
    model = ADBApp()
    with (
        patch("models.adb_app.os.path.isfile", return_value=True),
        patch("models.adb_app.resolve_apk_tool", return_value=None),
    ):
        result = ADBApp.parse_apk_info_async.__wrapped__(model, "demo.apk")

    assert result["success"] is False
    assert "APK analysis tool not found" in result["error"]
    assert "AAPT2" in result["error"]


@pytest.mark.parametrize("response", [
    CommandResult(True, output="package: name='com.example.app'"),
    CommandResult(False, error="invalid APK", returncode=1),
    CommandResult(False, error="Timeout(15s)", outcome="timed_out"),
    CommandResult(False, error="Cancelled", outcome="cancelled"),
])
def test_parse_apk_info_uses_resolved_tool_and_preserves_execution_contract(response):
    model = ADBApp()
    shutting_down = False
    model.is_shutting_down = lambda: shutting_down
    apk_path = "C:/folder with spaces/test.apk"
    tool = "C:/bundled tools/aapt2.exe"
    with (
        patch("models.adb_app.os.path.isfile", return_value=True),
        patch("models.adb_app.resolve_apk_tool", return_value=tool),
        patch("core.exec.CommandRunner.run", return_value=response) as run,
    ):
        result = ADBApp.parse_apk_info_async.__wrapped__(model, apk_path)
    run.assert_called_once()
    assert run.call_args.args[0] == [tool, "dump", "badging", apk_path]
    assert run.call_args.kwargs["timeout"] == 15
    assert run.call_args.kwargs["shell"] is False
    cancelled = run.call_args.kwargs["cancelled"]
    assert not cancelled()
    shutting_down = True
    assert cancelled()
    assert result["apk_path"] == apk_path
    assert result["success"] is response.success
    if response.success:
        assert result["output"] == response.output
    else:
        assert result["error"] == response.error
    assert bool(result.get("cancelled")) is (response.outcome == "cancelled")


def test_app_manager_visible_details_respect_device_admission():
    dialog = _app_manager_for_unit_tests()
    dialog._can_operate.return_value = False
    with patch("gui.dialogs.app_manager.AppManagerWorker") as worker:
        AppManagerPage._load_visible_details(dialog)
        AppManagerPage._schedule_visible_detail_load(dialog)
    worker.assert_not_called()
    dialog._detail_timer.start.assert_not_called()


@pytest.mark.parametrize(
    "operation", ["load_apps", "load_detail_batch", "app_details", "permissions", "app_snapshot"]
)
def test_app_manager_read_queries_cancel_in_flight_without_publishing_results(operation):
    from models.app_manager_worker import AppManagerWorker

    worker = AppManagerWorker(
        "device-1", operation, packages=["com.example.one"], package_name="com.example.one"
    )
    emitted = []
    for signal in (
        worker.apps_loaded, worker.app_detail_batch,
        worker.app_details_loaded, worker.permissions_loaded,
    ):
        signal.connect(lambda *args: emitted.append(args))

    def run(_cmd, *, timeout, cancelled=None):
        assert callable(cancelled)
        assert not cancelled()
        worker.abort()
        assert cancelled()
        return CommandResult(success=False, error="Cancelled")

    with patch("models.app_manager_worker.CommandRunner.run", side_effect=run) as execute:
        worker.run()

    assert execute.call_count == 1
    assert worker._aborted.is_set()
    assert emitted == []


def test_app_manager_write_commands_keep_existing_completion_contract():
    from models.app_manager_worker import AppManagerWorker

    worker = AppManagerWorker("device-1", "clear_app", user_id=0,
                              package_name="com.example.one")
    with patch(
        "models.app_manager_worker.CommandRunner.run",
        return_value=CommandResult(success=True, output="Success"),
    ) as execute:
        worker.run()
    execute.assert_called_once_with(
        ["adb", "-s", "device-1", "shell", "pm", "clear", "--user", "0", "com.example.one"],
        timeout=30,
    )


@pytest.mark.parametrize("error", ["Timeout(5s)", "ADB connection failed", "permission denied"])
def test_app_detail_batch_failed_command_does_not_fallback_or_publish_empty_details(error):
    from models.app_manager_worker import AppManagerWorker

    worker = AppManagerWorker("device-1", "load_detail_batch")
    emitted = []
    worker.app_detail_batch.connect(lambda *args: emitted.append(args))
    with patch.object(
        worker, "_adb", return_value=CommandResult(success=False, error=error)
    ) as execute:
        worker._load_detail_batch(["com.example.one", "com.example.two"])
    assert execute.call_count == 1
    assert emitted == []


def test_app_detail_batch_parse_fallback_uses_remaining_budget_and_stops_at_deadline(monkeypatch):
    import models.app_manager_worker as module

    monkeypatch.setattr(module, "query_timeout", lambda *_args: 5.0)
    worker = module.AppManagerWorker("device-1", "load_detail_batch")
    emitted = []
    timeouts = []
    now = [100.0]
    monkeypatch.setattr(module, "monotonic", lambda: now[0], raising=False)
    worker.app_detail_batch.connect(lambda *args: emitted.append(args))

    def execute(*_args, timeout=30, **_kwargs):
        timeouts.append(timeout)
        if len(timeouts) == 1:
            now[0] += 4.5
            return CommandResult(success=True, output="legacy output without section markers")
        now[0] += timeout
        return CommandResult(success=True, output="versionName=1.0\nversionCode=1")

    with patch.object(worker, "_adb", side_effect=execute):
        worker._load_detail_batch(["com.example.one", "com.example.two"])

    assert timeouts == [5.0, 0.5]
    assert emitted == [("com.example.one", "one", "1.0 (1)", "")]


def test_app_detail_batch_keeps_completed_sections_and_only_retries_unfinished_package():
    from models.app_manager_worker import AppManagerWorker

    worker = AppManagerWorker("device-1", "load_detail_batch")
    emitted = []
    worker.app_detail_batch.connect(lambda *args: emitted.append(args))
    output = (
        "__ADBLAB_PKG_BEGIN_0__\nversionName=1.0\nversionCode=1\n__ADBLAB_PKG_END_0__\n"
        "__ADBLAB_PKG_BEGIN_1__\nversionName=truncated\nversionCode=0\n"
    )
    with patch.object(worker, "_adb", side_effect=[
        CommandResult(success=True, output=output),
        CommandResult(success=True, output="versionName=2.0\nversionCode=2"),
    ]) as execute:
        worker._load_detail_batch(["com.example.one", "com.example.two"])

    assert execute.call_count == 2
    assert execute.call_args.args == ("shell", "dumpsys package com.example.two")
    assert emitted == [
        ("com.example.one", "one", "1.0 (1)", ""),
        ("com.example.two", "two", "2.0 (2)", ""),
    ]


def test_app_detail_failed_packages_are_not_automatically_requeued_and_refresh_retries():
    dialog = _app_manager_for_unit_tests()
    apps = [("One", "com.example.one", "Enabled", "User")]
    dialog._apps_data = apps
    dialog._pending_detail_packages = {"com.example.one"}

    AppManagerPage._on_detail_worker_finished(dialog, ["com.example.one"])

    assert dialog._detail_cache == {}
    assert not dialog._has_unloaded_details()
    assert dialog._next_unloaded_detail_packages() == []
    dialog._detail_timer.start.assert_not_called()
    with patch("gui.dialogs.app_manager.AppManagerWorker") as worker_cls:
        dialog._visible_detail_packages = Mock(return_value=["com.example.one"])
        AppManagerPage._load_visible_details(dialog)
    worker_cls.assert_not_called()

    AppManagerPage._populate(dialog, apps)
    assert dialog._has_unloaded_details()
    assert dialog._next_unloaded_detail_packages() == ["com.example.one"]
    dialog._detail_timer.start.assert_called_once()


def test_app_detail_old_finished_callback_cannot_mark_new_load_failed():
    dialog = _app_manager_for_unit_tests()
    dialog._active_load_request = 2
    dialog._pending_detail_packages = {"com.example.one"}
    dialog._detail_worker_running = True
    AppManagerPage._on_detail_worker_finished(dialog, ["com.example.one"], request_id=1)
    assert dialog._pending_detail_packages == {"com.example.one"}
    assert dialog._failed_detail_packages == set()
    assert dialog._detail_worker_running is True


@pytest.mark.parametrize("operation", ["app_details", "permissions", "app_snapshot"])
@pytest.mark.parametrize("success", [False, True])
def test_app_detail_query_failure_or_missing_package_does_not_publish_success(operation, success):
    from models.app_manager_worker import AppManagerWorker

    worker = AppManagerWorker("device-1", operation, package_name="com.example.one")
    emitted = []
    failures = []
    worker.app_details_loaded.connect(lambda *args: emitted.append(args))
    worker.permissions_loaded.connect(lambda *args: emitted.append(args))
    worker.operation_feedback.connect(lambda *args: failures.append(args))
    with patch.object(worker, "_adb", return_value=CommandResult(
        success=success, output="Unable to find package: com.example.one",
        error="device disconnected",
    )):
        worker.run()
    assert emitted == []
    assert len(failures) == 1
    assert failures[0][0] == "error"


def test_app_manager_cancelled_disabled_query_does_not_publish_partial_app_states():
    from models.app_manager_worker import AppManagerWorker

    worker = AppManagerWorker("device-1", "load_apps")
    emitted = []
    worker.apps_loaded.connect(emitted.append)
    calls = []

    def execute(_cmd, *, timeout, cancelled):
        calls.append(_cmd)
        if len(calls) == 1:
            return CommandResult(success=True, output="package:/data/app/one.apk=com.example.one")
        worker.abort()
        assert cancelled()
        return CommandResult(success=False, error="Cancelled")

    with patch("models.app_manager_worker.CommandRunner.run", side_effect=execute):
        worker.run()
    assert len(calls) == 2
    assert emitted == []


def test_app_detail_failed_batch_preserves_cache_and_schedules_other_untried_packages():
    dialog = _app_manager_for_unit_tests()
    dialog._apps_data = [
        ("One", "com.example.one", "Enabled", "User"),
        ("Two", "com.example.two", "Enabled", "User"),
        ("Three", "com.example.three", "Enabled", "User"),
    ]
    dialog._detail_cache = {"com.example.one": ("One", "1.0", "")}
    dialog._loaded_detail_packages = {"com.example.one"}
    dialog._pending_detail_packages = {"com.example.one", "com.example.two"}
    AppManagerPage._on_detail_worker_finished(dialog, ["com.example.one", "com.example.two"])
    assert dialog._detail_cache == {"com.example.one": ("One", "1.0", "")}
    assert dialog._next_unloaded_detail_packages() == ["com.example.three"]
    assert dialog._pending_detail_packages == set()
    assert dialog._failed_detail_packages == {"com.example.two"}
    dialog._icons_controller.schedule.assert_called_once_with(immediate=True)
    dialog._detail_timer.start.assert_called_once_with(0)


def test_app_detail_complete_missing_package_section_is_not_retried_or_cached():
    from models.app_manager_worker import AppManagerWorker

    worker = AppManagerWorker("device-1", "load_detail_batch")
    emitted = []
    worker.app_detail_batch.connect(lambda *args: emitted.append(args))
    output = (
        "__ADBLAB_PKG_BEGIN_0__\nUnable to find package: com.example.one\n__ADBLAB_PKG_END_0__"
    )
    with patch.object(
        worker, "_adb", return_value=CommandResult(success=True, output=output)
    ) as run:
        worker._load_detail_batch(["com.example.one"])
    run.assert_called_once()
    assert emitted == []


@pytest.mark.parametrize("detail_succeeded", [False, True])
def test_app_detail_last_batch_finishes_status_despite_pending_scroll_timer(detail_succeeded):
    from gui.i18n import tr

    dialog = _app_manager_for_unit_tests()
    dialog._apps_data = [("One", "com.example.one", "Enabled", "User")]
    dialog._pending_detail_packages = {"com.example.one"}
    dialog._detail_timer.isActive.return_value = True
    if detail_succeeded:
        dialog._detail_cache["com.example.one"] = ("One", "1.0", "")
        dialog._loaded_detail_packages.add("com.example.one")

    AppManagerPage._on_detail_worker_finished(dialog, ["com.example.one"])

    message = (
        tr("已加载 {value0} 个应用").format(value0=1)
        if detail_succeeded else tr("部分应用详情未读取，点击刷新重试。")
    )
    dialog.status_bar.setText.assert_called_once_with(message)
    dialog._detail_timer.stop.assert_called_once()
    dialog._detail_timer.start.assert_not_called()
    assert not dialog._has_unloaded_details()


def test_restart_rejects_denied_stop_even_with_zero_exit():
    model = ADBApp()
    with patch.object(model, "_run", return_value={
        "success": True, "output": "Error: Permission denied",
    }) as run:
        result = ADBApp.restart_app_async.__wrapped__(model, "device-1", "com.example.app", 0)
    assert not result["success"] and "Permission denied" in result["error"]
    assert run.call_count == 1 and "force-stop" in run.call_args.args[0]


@pytest.mark.parametrize("output,unknown", [("Failure [reason]", False), ("incomplete", True)])
def test_install_confirmation_controls_retry_eligibility(output, unknown):
    model = ADBApp()
    with patch("models.adb_model.CommandRunner.run", return_value=CommandResult(True, output)):
        result = model.install_apk("device-1", "sample.apk", "sample.apk", 0)
    assert not result["success"] and bool(result.get("result_unknown")) is unknown
