"""通过真实 pytest 收集验证混合测试模块的 Qt 分层。"""

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path


def _run_pytest(tmp_path, arguments, *, block_qt=False, native_window=False):
    """在独立解释器中执行项目夹具，并捕获真实选择结果及成功用例。"""
    root = Path(__file__).resolve().parents[1]
    capture = tmp_path / "pytest_result.json"
    runner = textwrap.dedent("""
        import importlib.abc
        import json
        from pathlib import Path
        import sys

        if sys.platform != "win32":
            import resource
            resource.setrlimit(resource.RLIMIT_CORE, (0, 0))

        if sys.argv[2] == "block-qt":
            class RejectQt(importlib.abc.MetaPathFinder):
                def find_spec(self, fullname, path=None, target=None):
                    if fullname.split(".")[0] in {"PySide6", "qfluentwidgets"}:
                        raise AssertionError("Pure test attempted Qt import: " + fullname)
            sys.meta_path.insert(0, RejectQt())

        import pytest

        class Capture:
            def __init__(self):
                self.rows = {}
                self.passed = []

            def pytest_collection_finish(self, session):
                self.rows = {
                    item.nodeid: sorted(marker.name for marker in item.iter_markers())
                    for item in session.items
                }

            def pytest_runtest_logreport(self, report):
                if report.when == "call" and report.passed:
                    self.passed.append(report.nodeid)

        capture = Capture()
        result = pytest.main(sys.argv[3:], plugins=[capture])
        settings = sys.modules.get("core.settings_manager")
        Path(sys.argv[1]).write_text(json.dumps({
            "collected": capture.rows,
            "passed": capture.passed,
            "qt_modules": sorted(name for name in sys.modules
                                 if name.split(".")[0] in {"PySide6", "qfluentwidgets"}),
            "has_settings_singleton": settings is not None
                                      and settings.AppSettings._instance is not None,
        }), encoding="utf-8")
        raise SystemExit(result)
    """)
    # macOS 无边框窗口直接访问 NSView；真实窗口探针必须使用 Cocoa，不能伪造离屏 winId。
    qpa_platform = "cocoa" if native_window and sys.platform == "darwin" else "offscreen"
    environment = dict(
        os.environ, QT_QPA_PLATFORM=qpa_platform, PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
        PYTHONDONTWRITEBYTECODE="1",
    )
    for name in (
        "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "LOCALAPPDATA", "APPDATA",
        "MOBILEPERF_LOG_DIR", "TMPDIR",
    ):
        directory = tmp_path / "user-environment" / name.lower()
        directory.mkdir(parents=True, exist_ok=True)
        environment[name] = str(directory)
    result = subprocess.run(
        [sys.executable, "-B", "-c", runner, str(capture),
         "block-qt" if block_qt else "allow-qt", "-c", str(root / "pyproject.toml"),
         "-p", "no:cacheprovider", *arguments],
        cwd=root,
        env=environment,
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=45,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads(capture.read_text(encoding="utf-8"))


def test_monkey_preparation_fixture_isolates_settings_and_restores_singleton(tmp_path):
    result = _run_pytest(tmp_path, [
        "-q",
        "tests/test_monkey_preparation.py::test_start_waits_for_all_target_package_information",
    ])
    assert len(result["passed"]) == 1
    assert not result["has_settings_singleton"]
    assert not list((tmp_path / "user-environment").rglob("app_settings.json"))


def test_task_and_font_widget_files_are_classified_as_ui(tmp_path):
    files = (
        "test_task_table.py", "test_task_inline_readers.py", "test_task_filter_sizing.py",
        "test_task_center_empty_state.py", "test_task_center_module_effects.py",
        "test_task_center_unified.py",
        "test_combo_menu_motion.py", "test_system_font_display.py",
    )
    result = _run_pytest(tmp_path, ["--collect-only", "-q", *(f"tests/{name}" for name in files)])
    assert any(
        node.startswith("tests/test_task_filter_sizing.py::test_task_header_aligns_with_workspace")
        for node in result["collected"]
    )
    assert all("ui" in markers for markers in result["collected"].values())


def test_packaging_tls_check_preserves_application_for_later_gui_test(tmp_path):
    result = _run_pytest(tmp_path, [
        "-q",
        "tests/test_gui_bootstrap.py::test_packaging_check_reports_missing_tls_without_network",
        "tests/test_gui_bootstrap.py::test_packaging_check_reports_translation_catalog_loadability[True]",
    ])
    assert len(result["passed"]) == 2
    assert all("ui" in markers for markers in result["collected"].values())
    assert not result["has_settings_singleton"]
    assert not list((tmp_path / "user-environment").rglob("app_settings.json"))


def test_qt_operation_nodes_are_ui_without_excluding_pure_operation_tests(tmp_path):
    result = _run_pytest(tmp_path, ["--collect-only", "-q", "tests/test_phase1_operations.py"])
    collected = {node.rsplit("::", 1)[-1]: marks for node, marks in result["collected"].items()}
    qt_nodes = {
        "test_async_command_keeps_signal_signature_and_strips_reserved_operation_kwargs",
        "test_async_command_carries_manager_generation_without_forwarding_it_to_model_method",
        "test_async_command_carries_owner_token_without_forwarding_it_to_model_method",
        "test_async_command_reports_business_runtime_error_with_same_operation_metadata",
        "test_async_command_long_running_routes_to_long_pool",
        "test_command_task_runs_in_real_thread_pool_and_emits_finished",
    }
    assert {name for name, markers in collected.items() if "ui" in markers} == qt_nodes
    non_ui = {name for name, markers in collected.items() if "ui" not in markers}
    pure_operation = (
        "test_operation_state_machine_cleans_terminal_entry_and_ignores_duplicate_finish"
    )
    assert pure_operation in non_ui


def test_action_markers_select_gui_feedback_and_only_qt_result_nodes(tmp_path):
    files = ["tests/test_action_feedback.py", "tests/test_action_results.py"]
    all_nodes = _run_pytest(tmp_path, ["--collect-only", "-q", *files])["collected"]
    feedback = {node for node in all_nodes if node.startswith(files[0] + "::")}
    qt_results = {
        files[1] + "::" + name for name in (
            "test_async_model_preserves_action_identity_and_original_operation_protocol",
            "test_native_screenshot_partial_batch_keeps_last_successful_unit_successful",
            "test_model_submission_error_ends_action_without_leaving_a_running_job",
            "test_automatic_recording_pull_creates_one_media_result_per_device",
        )
    }
    association_nodes = {
        node for node in all_nodes if node.startswith(
            files[1] + "::test_async_submission_publishes_operation_association_before_start[",
        )
    }
    assert len(association_nodes) == 2
    qt_results |= association_nodes
    assert feedback
    expected_ui = feedback | qt_results
    assert {node for node, marks in all_nodes.items() if "ui" in marks} == expected_ui
    for expression, expected in (("ui", expected_ui), ("not ui", set(all_nodes) - expected_ui)):
        selected = _run_pytest(
            tmp_path, ["--collect-only", "-q", "-m", expression, *files],
        )["collected"]
        assert set(selected) == expected


def test_pure_logic_executes_when_qt_imports_are_forbidden(tmp_path):
    result = _run_pytest(tmp_path, [
        "-q", "-m", "not ui", "tests/test_adb_values.py",
        "tests/test_run_library.py",
        "tests/test_action_results.py::test_progress_is_not_success_and_multiple_targets_finish_once",
        "tests/test_action_results.py::test_notes_are_bounded_by_source_and_rejected_after_close",
    ], block_qt=True)
    assert result["collected"]
    assert set(result["passed"]) == set(result["collected"])
    assert result["qt_modules"] == []


def test_device_context_suite_runs_without_qt(tmp_path):
    result = _run_pytest(tmp_path, ["-q", "tests/test_device_context.py"], block_qt=True)
    assert result["collected"]
    assert set(result["passed"]) == set(result["collected"])
    assert result["qt_modules"] == []
    assert not result["has_settings_singleton"]


def test_ui_fixture_dispatch_preserves_state_and_storage_between_test_kinds(tmp_path):
    probe = tmp_path / "test_fixture_dispatch.py"
    probe.write_text(textwrap.dedent("""
        import sys
        import pytest

        state = {}

        @pytest.fixture
        def application_indirectly(qt_application):
            return qt_application

        def test_pure_before_ui():
            assert "PySide6" not in sys.modules
            assert "gui.run_library" not in sys.modules

        def test_unmarked_indirect_fixture(application_indirectly, tmp_path):
            from PySide6.QtCore import QTimer
            from PySide6.QtGui import QFont
            from PySide6.QtWidgets import QWidget
            from gui.styles import BaseStyles
            from gui import run_library
            from services.run_library import RunLibrary

            state["application"] = application_indirectly
            state["font"] = application_indirectly.font().toString()
            state["theme"] = BaseStyles.current_theme()
            assert run_library.user_data_root() == tmp_path
            assert RunLibrary.for_user().path.parent == tmp_path
            state["window"] = window = QWidget()
            state["destroyed"] = []
            window.destroyed.connect(lambda: state["destroyed"].append(True))
            timer = QTimer(window)
            timer.start(1000)
            application_indirectly.setFont(QFont("Arial", 19))
            BaseStyles.switch_theme("Dark" if state["theme"] == "Light" else "Light")

        @pytest.mark.ui
        def test_marker_without_application_argument(tmp_path):
            from PySide6.QtWidgets import QApplication, QWidget
            from gui.styles import BaseStyles
            from gui import run_library
            from shiboken6 import isValid

            assert QApplication.instance() is state["application"]
            assert QApplication.font().toString() == state["font"]
            assert BaseStyles.current_theme() == state["theme"]
            assert not isValid(state["window"])
            assert state["destroyed"] == [True]
            assert run_library.user_data_root() == tmp_path
            state["marked_window"] = QWidget()

        def test_pure_after_ui(tmp_path):
            from shiboken6 import isValid

            assert not isValid(state["marked_window"])
            assert sys.modules["gui.run_library"].user_data_root() == tmp_path
    """), encoding="utf-8")
    result = _run_pytest(tmp_path, [
        "-q", "-p", "tests.conftest", "--confcutdir", str(tmp_path), str(probe),
    ])
    assert len(result["passed"]) == 4
    marks = {node.split("::")[-1]: tags for node, tags in result["collected"].items()}
    assert "ui" in marks["test_unmarked_indirect_fixture"]
    assert "ui" not in marks["test_pure_before_ui"]


def test_ui_fixture_keeps_preferences_and_late_theme_callbacks_inside_test_storage(tmp_path):
    """真实窗口构造后的保存与夹具恢复信号均不得回写模拟用户偏好。"""
    probe = tmp_path / "test_settings_isolation.py"
    probe.write_text(textwrap.dedent("""
        import json
        from pathlib import Path
        from core import settings_manager

        state = {}

        def test_seed_fake_user_preferences():
            path = Path(settings_manager.SETTINGS_FILE)
            path.parent.mkdir(parents=True, exist_ok=True)
            original = json.dumps({
                "schema_version": settings_manager.CURRENT_SCHEMA_VERSION,
                "mica_enabled": True, "theme": "Dark",
            })
            path.write_text(original, encoding="utf-8")
            state.update(user_path=path, original=original)

        def test_mainframe_theme_change(qt_application, monkeypatch):
            from gui.styles import BaseStyles
            from tests.test_main_window_layout import build_main_frame

            monkeypatch.setattr(
                "gui.widgets.adb_client_card.AdbClientSettingCard.start_detection",
                lambda _self: None,
            )
            window = build_main_frame()
            try:
                BaseStyles.switch_theme(
                    "Light" if BaseStyles.current_theme() != "Light" else "Dark",
                )
                state["settings"] = settings_manager.AppSettings.instance()
            finally:
                window.left_panel.shutdown()
                window._unbind_window_screen()
                window._close_ready = True
                window.close()

        def test_mainframe_did_not_save_user_preferences():
            timer = state["settings"]._save_timer
            if timer is not None:
                assert not timer.is_alive()
                timer.join(timeout=2)
            assert state["user_path"].read_text(encoding="utf-8") == state["original"]

        def test_late_theme_window(qt_application, isolated_app_settings):
            from PySide6.QtCore import Slot
            from PySide6.QtWidgets import QWidget
            from gui.styles import BaseStyles

            class ThemeWriter(QWidget):
                @Slot(str)
                def save_theme(self, theme):
                    state["theme_callbacks"].append(theme)
                    settings_manager.AppSettings.instance().set("theme", theme)

            state["theme_callbacks"] = []
            state["settings"] = isolated_app_settings
            isolated_app_settings.set("mica_enabled", False)
            state["window"] = window = ThemeWriter()
            BaseStyles.theme_changed.connect(window.save_theme)
            BaseStyles.switch_theme(
                "Light" if BaseStyles.current_theme() != "Light" else "Dark",
            )
            assert len(state["theme_callbacks"]) == 1

        def test_restoration_did_not_wake_deleted_window_or_leak_timer():
            from shiboken6 import isValid

            timer = state["settings"]._save_timer
            if timer is not None:
                assert not timer.is_alive()
                timer.join(timeout=2)
            assert not isValid(state["window"])
            assert len(state["theme_callbacks"]) == 1
            assert state["user_path"].read_text(encoding="utf-8") == state["original"]
    """), encoding="utf-8")
    result = _run_pytest(tmp_path, [
        "-q", "-p", "tests.conftest", "--confcutdir", str(tmp_path), str(probe),
    ], native_window=True)
    assert len(result["passed"]) == 5
    assert not result["has_settings_singleton"]


def test_registered_ui_functions_exist_and_carry_the_ui_marker(tmp_path):
    """按函数名登记的 Qt 用例改名或漏登记后，必须在收集期失败而不是静默失去隔离。"""

    from tests.conftest import _INTEGRATION_TEST_FILES, _UI_TEST_FILES, _UI_TEST_FUNCTIONS

    # 人工登记的整文件分类仍应互斥，依赖 Qt 的集成节点另行补标。
    assert not set(_UI_TEST_FILES) & set(_INTEGRATION_TEST_FILES)
    targets = sorted(_UI_TEST_FUNCTIONS)
    collected = _run_pytest(
        tmp_path, ["--collect-only", "-q", *[f"tests/{name}" for name in targets]],
    )["collected"]
    for name in targets:
        # 与 conftest 一致按 originalname 匹配：参数化用例的收集名带 [param] 后缀。
        available = {
            node.rsplit("::", 1)[-1].partition("[")[0]: marks
            for node, marks in collected.items()
            if node.startswith(f"tests/{name}::")
        }
        registered = set(_UI_TEST_FUNCTIONS[name])
        missing = sorted(registered - set(available))
        assert not missing, f"{name} 登记的用例不存在：{missing}"
        unmarked = sorted(item for item in registered if "ui" not in available[item])
        assert not unmarked, f"{name} 登记的用例缺少 ui 标记：{unmarked}"


def test_settings_fixture_drains_replaced_timer_before_restoring_storage(tmp_path):
    """共享夹具必须先排空全部 owner，后恢复模拟用户路径。"""
    probe = tmp_path / "test_settings_owner_cleanup.py"
    probe.write_text(textwrap.dedent('''
        import threading
        from pathlib import Path
        import pytest
        from core import settings_manager

        state = {"release": threading.Event(), "closing": threading.Event(), "timers": []}

        def test_seed_user_sentinel():
            path = Path(settings_manager.SETTINGS_FILE)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("sentinel", encoding="utf-8")
            state["user_path"] = path

        @pytest.fixture
        def release_guard():
            yield
            state["release"].set()
            for timer in state["timers"]:
                timer.cancel()
                timer.join(3)
            state["releaser"].join(3)

        def test_replaced_timer_and_rebuilt_owner(
            release_guard, isolated_app_settings, monkeypatch,
        ):
            first = isolated_app_settings
            # 关闭旧 owner 模拟重启，随后创建的 owner 也必须归共享夹具所有。
            first.set("theme", "Dark")
            state["timers"].append(first._save_timer)
            assert first.close()
            settings_manager.AppSettings._instance = None
            current = settings_manager.AppSettings.instance()
            entered = threading.Event()
            actual_write_lock = current._write_lock

            class Gate:
                def __enter__(self):
                    entered.set()
                    assert state["release"].wait(3)
                    actual_write_lock.acquire()
                def __exit__(self, *_args):
                    actual_write_lock.release()

            current._write_lock = Gate()
            current.set("theme", "Light")
            state["timers"].append(current._save_timer)
            assert entered.wait(2)
            current.set("theme", "Dark")
            state["timers"].append(current._save_timer)
            close = current.close

            def observed_close():
                state["closing"].set()
                return close()

            monkeypatch.setattr(current, "close", observed_close)

            def release_when_closing():
                if state["closing"].wait(2):
                    state["release"].set()

            state["releaser"] = threading.Thread(target=release_when_closing)
            state["releaser"].start()

        def test_storage_restored_only_after_all_timers_exit():
            assert state["closing"].is_set(), "fixture must close replacement owner"
            assert all(not timer.is_alive() for timer in state["timers"])
            assert state["user_path"].read_text(encoding="utf-8") == "sentinel"
    '''), encoding="utf-8")
    result = _run_pytest(tmp_path, [
        "-q", "-p", "tests.conftest", "--confcutdir", str(tmp_path), str(probe),
    ], block_qt=True)
    assert len(result["passed"]) == 3
    assert not result["has_settings_singleton"]
