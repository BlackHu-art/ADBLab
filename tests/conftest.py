"""pytest 全局隔离、Qt 离屏字体与资源生命周期夹具。"""

import os
import sys
from builtins import ExceptionGroup
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
if os.environ["QT_QPA_PLATFORM"] == "offscreen" and sys.platform == "win32":
    # Qt 离屏插件默认在 PySide6/lib/fonts 找字体；Windows 上回退到系统字体，
    # 否则中文/像素基线用例会因无字形而出现假失败。
    _windows_fonts = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    if _windows_fonts.is_dir():
        os.environ.setdefault("QT_QPA_FONTDIR", str(_windows_fonts))

_APPLICATION_REFERENCES = []


@pytest.fixture(autouse=True)
def isolated_local_emulator_discovery(monkeypatch):
    """普通测试不枚举或登记本机模拟器；专项测试显式提供合成监听快照。"""
    from core import adb_discovery

    monkeypatch.setattr(adb_discovery, "_listening_emulator_ports", lambda: set())


@pytest.fixture
def isolated_ios_usb_discovery(monkeypatch):
    """常规窗口测试不接触真实 USB 设备；协议和线程专项使用各自的合成输入。"""
    from gui.workers import ios_discovery
    from services.devices.ios_discovery import IOSDiscoverySnapshot

    monkeypatch.setattr(
        ios_discovery, "discover_ios_devices",
        lambda _cancelled, **_options: IOSDiscoverySnapshot("ready"),
    )


@pytest.fixture
def isolated_app_settings(tmp_path, monkeypatch):
    """保留真实设置行为，隔离配置、迁移来源、单例和延迟写入生命周期。"""
    from core import settings_manager

    monkeypatch.setattr(settings_manager, "SETTINGS_FILE", str(tmp_path / "settings.json"))
    monkeypatch.setattr(settings_manager, "LEGACY_SETTINGS_FILE", str(tmp_path / "legacy.json"))
    monkeypatch.setattr(settings_manager.AppSettings, "_instance", None)
    owners = []
    original_new = settings_manager.AppSettings.__new__

    def tracked_new(cls, **kwargs):
        owner = original_new(cls, **kwargs)
        if all(owner is not previous for previous in owners):
            owners.append(owner)
        return owner

    # 模拟重启可在同一用例重建单例；路径恢复前仍须排空每个实际 owner。
    monkeypatch.setattr(settings_manager.AppSettings, "__new__", staticmethod(tracked_new))
    settings = settings_manager.AppSettings.instance()
    yield settings
    for owner in reversed(owners):
        # False 为冻结或落盘失败，close 仍已排空资源；故障测试不强制保存成功。
        owner.close()


@pytest.fixture(autouse=True)
def isolated_run_library_storage(tmp_path, monkeypatch):
    """主窗口测试的归档库只读写临时目录，绝不加载或覆盖用户历史。"""
    from services import run_library

    monkeypatch.setattr(
        run_library, "user_config_path", lambda filename: str(tmp_path / filename),
    )
    # 同进程已加载的 Qt 协调器仍需隔离；纯逻辑单独运行时不为 patch 导入 GUI。
    coordinator = sys.modules.get("gui.run_library")
    if coordinator is not None:
        monkeypatch.setattr(coordinator, "user_data_root", lambda: tmp_path)


@pytest.fixture(scope="session")
def qt_application():
    """首次需要 Qt 时创建应用，在整个测试进程中保留同一个包装对象。"""
    from PySide6.QtGui import QFontDatabase
    from PySide6.QtWidgets import QApplication

    application = QApplication.instance() or QApplication([])
    if sys.platform == "win32" and os.environ["QT_QPA_PLATFORM"] == "offscreen":
        # Windows 离屏插件可能只枚举部分字体，不能以字体库非空判断中文字体可用。
        # 会话内显式注册系统现有字体，让字体选择、度量和视觉测试使用真实字形。
        font_directory = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"
        for filename in ("msyh.ttc", "msyhbd.ttc", "segoeui.ttf", "consola.ttf"):
            font_path = font_directory / filename
            if font_path.is_file():
                QFontDatabase.addApplicationFont(str(font_path))
    _APPLICATION_REFERENCES.append(application)
    yield application


@pytest.fixture
def all_controls_tab_focus(qt_application):
    """在 Qt 进程内启用完整控件链，结束后恢复原生 Tab 偏好，不修改系统设置。"""
    from PySide6.QtCore import Qt

    hints = qt_application.styleHints()
    previous = hints.tabFocusBehavior()
    hints.setTabFocusBehavior(Qt.TabFocusBehavior.TabFocusAllControls)
    try:
        yield
    finally:
        hints.setTabFocusBehavior(previous)


@pytest.fixture
def isolated_qt_run_library_storage(
    qt_application, isolated_run_library_storage, tmp_path, monkeypatch,
):
    """仅 Qt 测试加载协调器，且在窗口清理结束前保持临时存储入口。"""
    from gui import run_library

    monkeypatch.setattr(run_library, "user_data_root", lambda: tmp_path)


_QT_FIXTURES = frozenset({"qt_application", "isolated_ui_state", "isolated_ui_state_probe"})


@pytest.fixture(autouse=True)
def ui_test_context(request):
    """按 ui 标记或显式夹具依赖隔离 Qt，不从模块导入推断测试分类。"""
    if request.node.get_closest_marker("ui") or _QT_FIXTURES.intersection(request.fixturenames):
        request.getfixturevalue("isolated_ios_usb_discovery")
        request.getfixturevalue("isolated_qt_run_library_storage")
        request.getfixturevalue("isolated_ui_state")


@pytest.fixture
def isolated_ui_state_probe():
    """为隔离夹具提供可重复的 teardown 断言入口。"""

    probe = {"assertions": [], "cleanup": {}}
    yield probe
    for assertion in probe["assertions"]:
        assertion(probe)


@pytest.fixture
def isolated_ui_state(
    qt_application, isolated_ui_state_probe, isolated_app_settings, tmp_path, monkeypatch,
):
    """在设置隔离仍有效时销毁窗口、恢复 UI，最后由设置夹具停止持久化计时器。"""
    from PySide6.QtCore import QCoreApplication, QEvent
    from PySide6.QtGui import QFont

    from gui.styles import BaseStyles
    from gui.styles.fonts import _font
    from gui.styles.typography import typography_manager
    from tests.ui_lifecycle_helpers import cleanup_ui_windows
    from utils import banner_image

    monkeypatch.setattr(banner_image, "user_config_path", lambda name: str(tmp_path / name))
    initial_theme = BaseStyles.current_theme()
    initial_font = QFont(qt_application.font())
    initial_font_config = BaseStyles.current_font_config()
    initial_windows = set(qt_application.topLevelWidgets())
    initial_font_state = {
        name: getattr(BaseStyles, name)
        for name in (
            "DEFAULT_FONT_FAMILY",
            "DEFAULT_FONT_SIZE",
            "LOG_FONT",
            "LOG_FONT_SIZE",
            "LOG_FONT_SIZE_VAR",
        )
    }
    initial_font_projection = dict(_font)
    yield

    cleanup_errors = cleanup_ui_windows(
        set(qt_application.topLevelWidgets()) - initial_windows,
        cleanup_records=isolated_ui_state_probe["cleanup"],
    )
    # 先销毁主题订阅者；恢复信号不能再让已结束窗口安排新的设置写入。
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    if BaseStyles.current_font_config() != initial_font_config:
        BaseStyles._sync_legacy_values(initial_font_config)
        typography_manager.apply(initial_font_config)
    for name, value in initial_font_state.items():
        setattr(BaseStyles, name, value)
    _font.clear()
    _font.update(initial_font_projection)
    if BaseStyles.current_theme() != initial_theme:
        BaseStyles.switch_theme(initial_theme)
    if qt_application.font() != initial_font:
        qt_application.setFont(initial_font)
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    if cleanup_errors:
        raise ExceptionGroup("UI window cleanup failed", cleanup_errors)


# 测试分层 marker 映射（ADR-0003 Phase 0）：集中登记，避免在几十个文件里散落 pytestmark。
# 新增 UI 类或探针类测试文件时，在这里同步登记并更新 TESTING_GUIDE 的 marker 说明。
_UI_TEST_FILES = frozenset(
    {
        "test_qt_adb_runtime.py",
        "test_qt_app_update.py",
        "test_file_app_device_admission.py",
        "test_adb_client_refresh.py",
        "test_adb_environment_integration.py",
        "test_file_explorer_preview.py",
        "test_file_explorer_transfers.py",
        "test_session_device_admission.py",
        "test_shell_workflows.py",
        "test_live_logcat_visual.py",
        "test_live_logcat_render_batches.py",
    "test_file_explorer_visual.py",
        "test_monkey_preparation.py",
        "test_monkey_layout.py",
        "test_flat_feature_navigation.py",
        "test_device_hub_page.py",
        "test_global_device_context.py",
        "test_ios_mirror_clipboard.py",
        "test_ios_mirror_keyboard.py",
        "test_ios_preview_geometry.py",
        "test_device_context_bar_presentation.py",
        "test_inline_device_selector.py",
        "test_session_status_bar.py",
        "test_navigation_theme.py",
        "test_content_section.py",
        "test_category_scroll_range.py",
        "test_settings_typography.py",
        "test_i18n.py",
        "test_application_languages.py",
        "test_dialog_languages.py",
        "test_system_input_widths.py",
        "test_app_manager_visual.py",
        "test_app_manager_population.py",
        "test_app_manager_icons.py",
        "test_workspace_consolidation.py",
        "test_accessibility_contract.py",
        "test_adaptive_category_stack.py",
        "test_adaptive_navigation.py",
        "test_app_panel_categories.py",
        "test_app_manager_selection.py",
        "test_button_tooltips.py",
        "test_feature_typography.py",
        "test_fluent_components.py",
        "test_fluent_dialog_contract.py",
        "test_notifications.py",
        "test_action_result_presentation.py",
        "test_performance_sessions.py",
        "test_preset_spin_box.py",
        "test_main_window_layout.py",
        "test_mainframe_startup.py",
        "test_gui_startup.py",
        "test_startup_splash.py",
        "test_startup_process.py",
        "test_page_scroll_edges.py",
        "test_home_banner.py",
        "test_scrollbar_resize_hit.py",
        # test_model_execution.py 已按主题拆分为以下文件（ADR-0003 Phase 2）。
        # runner/parser/配置类按本地测试选择需求独立保留，不由此假定 CI 门禁。
        "test_model_apps.py",
        "test_model_media_adb.py",
        "test_model_meta.py",
        "test_model_mainframe.py",
        "test_model_panels.py",
        "test_model_performance_launcher.py",
        "test_navbar.py",
        "test_navigation_rendering.py",
        "test_page_transition.py",
        "test_panel_typography.py",
        "test_page_layout.py",
        "test_perf_chart_data.py",
        "test_performance_responsive.py",
        "test_performance_progress.py",
        "test_responsive_layout_controller.py",
        "test_responsive_panels.py",
        "test_responsive_row_height.py",
        "test_screenshot_page.py",
        "test_screenshot_io.py",
        "test_system_panel_categories.py",
        "test_task_center.py",
        "test_task_center_external_details.py",
        "test_task_center_empty_state.py",
        "test_task_center_module_effects.py",
        "test_task_center_spacing.py",
        "test_task_center_unified.py",
        "test_task_filter_sizing.py",
        "test_task_inline_readers.py",
        "test_task_table.py",
        "test_task_timeline.py",
        "test_task_detail_drawer.py",
        "test_task_feedback.py",
        "test_task_feedback_review.py",
        "test_session_task_projection.py",
        "test_session_task_center.py",
        "test_task_navigation.py",
        "test_combo_menu_motion.py",
        "test_system_font_display.py",
        "test_run_results.py",
        "test_reading_surface.py",
        "test_run_results_host.py",
        "test_monkey_library.py",
        "test_performance_library.py",
        "test_run_library_ui.py",
        "test_run_library_integration.py",
        "test_typography_core.py",
        "test_ui_geometry_helpers.py",
        "test_window_lifecycle.py",
        "test_workspace_feature_host.py",
        "test_workspace_device_recovery.py",
        "test_workspace_route_payload.py",
        # 以下文件 import 并实例化 GUI（2026-08-28 基线核实补登，避免漏出 ui 子集）。
        "test_logging_contract.py",
        "test_logging_routing_mobileperf.py",
        "test_model_processes.py",
        "test_phase0_remote_mobileperf.py",
        "test_phase2_live_logcat_gate.py",
        "test_phase2_mainframe_shutdown_gate.py",
        "test_remote_services.py",
        "test_remote_sessions.py",
    }
)

_INTEGRATION_TEST_FILES = frozenset(
    {
        "test_gui_bootstrap.py",
        "test_mobileperf_runner_concurrency.py",
        "test_recording_action_admission.py",
        "test_ui_dpi_matrix.py",
        "test_test_collection.py",
    }
)

# 混合模块按真实 Qt 用例登记，保留同文件纯 Operation 契约的快速选择范围。
_UI_TEST_FUNCTIONS = {
    "test_gui_bootstrap.py": frozenset({
        "test_packaging_check_reports_missing_tls_without_network",
        "test_packaging_check_reports_translation_catalog_loadability",
        "test_packaging_check_reports_missing_visual_resource",
    }),
    "test_adb_execution_selection.py": frozenset({
        "test_remote_client_invalidation_queues_cleanup_without_blocking_gui",
        "test_legacy_performance_finish_reuses_discovery_but_retries_after_oserror",
    }),
    "test_runtime_recheck.py": frozenset({
        "test_qt_pending_reset_publishes_auto_and_preserves_later_manual_choice",
    }),
    "test_app_icons_service.py": frozenset(
        {
            "test_icon_worker_dispatches_packages_and_relays_png",
            "test_icon_worker_aborted_before_start_has_no_device_work",
            "test_icon_worker_runs_in_background_and_abort_reaches_service",
        }
    ),
    "test_phase1_operations.py": frozenset(
        {
            "test_async_command_keeps_signal_signature_and_strips_reserved_operation_kwargs",
            "test_async_command_carries_manager_generation_without_forwarding_it_to_model_method",
            "test_async_command_carries_owner_token_without_forwarding_it_to_model_method",
            "test_async_command_reports_business_runtime_error_with_same_operation_metadata",
            "test_async_command_long_running_routes_to_long_pool",
            "test_command_task_runs_in_real_thread_pool_and_emits_finished",
        }
    )
}


def pytest_collection_modifyitems(config, items):
    """为本地选择标记 ui / integration；unit 尚未系统分配，其余保持默认。"""
    for item in items:
        function_name = getattr(item, "originalname", item.name)
        requires_qt = _QT_FIXTURES.intersection(getattr(item, "fixturenames", ()))
        if (requires_qt or item.path.name in _UI_TEST_FILES
                or function_name in _UI_TEST_FUNCTIONS.get(item.path.name, ())):
            if item.get_closest_marker("ui") is None:
                item.add_marker(pytest.mark.ui)
        if item.path.name in _INTEGRATION_TEST_FILES:
            item.add_marker(pytest.mark.integration)


@pytest.fixture
def without_cocoa_glass(monkeypatch):
    """模拟 DWM 或无原生材质时，隔离宿主机可能启用的 macOS 磨砂。"""
    monkeypatch.setattr("gui.main_frame.is_macos_glass_supported", lambda: False)


@pytest.fixture
def isolate_layout_directory_transactions(monkeypatch):
    """布局页保留真实目录线程和结果信号，只把设备事务替换为合成快照。"""
    from services.file_explorer import DirectoryListing

    def read_directory(*_args, cancelled, publish, **_kwargs):
        if not cancelled():
            publish(DirectoryListing((), {}), False)

    monkeypatch.setattr("services.file_operations.read_directory", read_directory)


@pytest.fixture
def isolated_settings_client_detection(monkeypatch, qt_application):
    """仅显式选用的 UI 测试封闭探测，补丁持续到延迟事件与后台任务收口。"""
    from PySide6.QtCore import QThreadPool
    from PySide6.QtWidgets import QApplication

    from gui.widgets.adb_client_card import AdbClientSettingCard

    original = AdbClientSettingCard.start_detection
    monkeypatch.setattr(AdbClientSettingCard, "start_detection", lambda _self: None)
    yield original
    # 检测专项可显式恢复真实入口，但必须在恢复补丁和临时路径前停止其任务。
    for widget in QApplication.allWidgets():
        if isinstance(widget, AdbClientSettingCard):
            widget.prepare_shutdown()
    assert QThreadPool.globalInstance().waitForDone(2000), "客户端探测线程未结束"
    qt_application.processEvents()
    for widget in QApplication.allWidgets():
        if isinstance(widget, AdbClientSettingCard):
            assert not widget._tasks, "客户端探测仍有未投递完成通知"
