"""验证一级功能导航、共享应用工具和设备工作台的集成行为。"""

from unittest.mock import Mock

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QSize, Qt
from PySide6.QtGui import QPixmap
from PySide6.QtTest import QSignalSpy
from PySide6.QtWidgets import QPushButton
from shiboken6 import isValid

from controllers.signals import ADBControllerSignals
from gui.features.app_manager import AppManagerPage
from gui.features.media import ScreenshotPage
from gui.pages.workspace_features import WorkspaceRoute
from gui.styles import BaseStyles, FontRole
from services.tasks.action_results import ActionResults
from tests.screenshot_helpers import wait_for_screenshot
from tests.test_main_window_layout import (
    _FakeScreen,
    _FakeScreenAdapter,
    _MainFrameSettings,
    build_main_frame,
)
from tests.ui_geometry_helpers import (
    assert_contained,
    assert_non_overlapping,
    assert_scroll_target_reachable,
    mapped_rect,
    wait_for_stable_geometry,
)


@pytest.fixture
def frame(qt_application):
    window = build_main_frame()
    window.show()
    qt_application.processEvents()
    yield window
    window._unbind_window_screen()
    window._close_ready = True
    window.close()


@pytest.mark.parametrize(
    ("section", "feature", "key", "title"),
    (
        ("devices", "overview", "devicesPage", "设备列表"),
        ("devices", "files", "filesPage", "文件管理"),
        ("apps", "manager", "appManagerPage", "应用管理"),
        ("apps", "overview", "appsPage", "应用与诊断"),
        ("apps", "media", "screenshotsPage", "截图与屏幕"),
        ("system", "overview", "systemPage", "系统工具"),
        ("system", "logcat", "logcatPage", "实时日志"),
        ("system", "performance", "performancePage", "性能采集"),
    ),
)
def test_sidebar_directly_selects_feature_and_accessible_page_identity(
    frame, section, feature, key, title,
):
    item = frame.navigationInterface.widget(key)
    assert item.treeParent is None
    item.click()
    page = frame._workspace_pages[section]
    assert frame.stackedWidget.currentWidget() is page
    assert page.current_route == WorkspaceRoute(section, feature)
    assert page.accessibleName() == title
    assert frame.navigationInterface.panel.currentItem() is item
    host = frame._workspace_feature_hosts[section]
    assert host.feature_pivot.isHidden()
    assert host.feature_combo.isHidden()
    assert frame._global_device_bar.isVisible() == ((section, feature) != ("devices", "overview"))


@pytest.mark.parametrize(
    ("language", "file_title", "empty_title", "about_title", "project_link"),
    (
        ("en_US", "Files", "Select a device for Files", "About", "Project home"),
        ("zh_HK", "檔案管理", "檔案管理需要選擇裝置", "關於", "專案主頁"),
    ),
)
def test_translated_shell_keeps_navigation_routes_and_empty_state(
    qt_application, monkeypatch, language, file_title, empty_title, about_title, project_link,
):
    from core.settings_manager import AppSettings
    from gui.i18n import install_translators

    settings = _MainFrameSettings()
    monkeypatch.setattr(AppSettings, "instance", classmethod(lambda _cls: settings))
    translators = install_translators(qt_application, language)
    window = None
    try:
        window = build_main_frame(settings=settings)
        window.show()
        qt_application.processEvents()

        item = window.navigationInterface.widget("filesPage")
        item.click()
        host = window._workspace_feature_hosts["devices"]
        assert window._devices_page.current_route == WorkspaceRoute("devices", "files")
        assert window._devices_page.accessibleName() == file_title
        assert item.accessibleName() == file_title
        assert item.toolTip() == file_title
        assert host.no_device_page.isVisible()
        assert host.no_device_page.title_label.text() == empty_title

        window.navigationInterface.widget("settingsPage").click()
        about = window._settings_page.about_panel
        window._settings_page.verticalScrollBar().setValue(
            window._settings_page.verticalScrollBar().maximum()
        )
        qt_application.processEvents()
        assert about.isVisible()
        assert about.titleLabel.text() == about_title
        assert about.project_button.text() == project_link
        assert "{version}" not in about.version_label.text()

        page = window._settings_page
        for mode in ("Light", "Dark"):
            page.theme_card.combo_box.setCurrentText(page.THEME_LABELS[mode])
            assert BaseStyles.current_theme() == mode
            assert settings.get("theme") == mode
    finally:
        if window is not None:
            window._unbind_window_screen()
            window._close_ready = True
            window.close()
            window.deleteLater()
        for translator in reversed(translators):
            qt_application.removeTranslator(translator)
            translator.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_package_tools_stay_expanded_at_top_of_diagnostics_across_routes(frame):
    apps = frame.left_panel._apps_tab
    frame.navigationInterface.widget("appsPage").click()
    daily = apps.category_stack.page("daily")
    assert daily.layout().itemAt(0).widget() is apps.package_tools_card
    assert apps.package_tools_card.headerLabel.text() == "应用包管理"
    assert apps.program_edit.isVisible()
    assert apps.btn_batch_install.isVisible()
    assert apps.package_tools_card.isAncestorOf(apps.program_edit)
    assert apps.package_tools_card.isAncestorOf(apps.btn_batch_install)
    apps.program_edit.setText("org.example.app")

    frame.navigationInterface.widget("appManagerPage").click()
    assert not apps.program_edit.isVisible()
    assert not apps.btn_batch_install.isVisible()
    frame.navigationInterface.widget("appsPage").click()
    assert apps.program_edit.isVisible()
    assert apps.package_text == "org.example.app"
    assert apps.package_tools_card.parentWidget() is daily


def test_system_legacy_routes_resolve_to_one_page_without_losing_controls(frame):
    system = frame.left_panel._advanced_tab
    for alias in ("settings", "device", "connectivity"):
        assert frame._open_workspace_feature("system", alias)
        assert frame._system_page.current_route == WorkspaceRoute("system", "overview")
        assert system.category_stack.stack.currentWidget() is system.category_stack.page("commands")
        assert frame.navigationInterface.panel.currentItem() is (
            frame.navigationInterface.widget("systemPage")
        )
    assert len(system._system_section_groups) == 9


def test_device_workbench_selection_commits_once_through_device_manager(frame):
    manager = frame.left_panel._devices_tab
    manager.update_device_list(["device-a", "device-b"])
    changes = QSignalSpy(frame.left_panel.selected_devices_changed)
    frame._device_hub.selection_requested.emit(["device-a", "device-b"])
    assert frame.left_panel.selected_devices == ["device-a", "device-b"]
    assert changes.count() == 1


def test_package_alias_and_explicit_navigation_restore_manager(frame, qt_application):
    assert frame._open_workspace_feature("apps", "packages")
    assert frame._apps_page.current_route.feature == "manager"
    frame.navigationInterface.widget("appsPage").click()
    assert frame._apps_page.current_route.feature == "overview"
    frame.navigationInterface.widget("appManagerPage").click()
    qt_application.processEvents()
    assert frame._apps_page.current_route.feature == "manager"
    assert frame.navigationInterface.panel.currentItem() is (
        frame.navigationInterface.widget("appManagerPage")
    )


def test_package_tools_preserve_batch_targets_across_device_action_and_close(
    frame, qt_application, monkeypatch
):
    monkeypatch.setattr(AppManagerPage, "_load_apps", lambda _self: None)
    frame._on_devices_updated(["device-a", "device-b"])
    frame._global_device_bar.selection_requested.emit(["device-a", "device-b"])
    apps = frame.left_panel._apps_tab
    frame.navigationInterface.widget("appsPage").click()
    apps.program_edit.setText("org.example.retained")
    frame._device_hub.device_action_requested.emit("apps", "manager", "device-b")
    assert frame._apps_page.current_route == WorkspaceRoute("apps", "manager", "device-b")
    assert frame.left_panel.selected_devices == ["device-a", "device-b"]
    assert not apps.program_edit.isVisible()
    host = frame._workspace_feature_hosts["apps"]
    key = host.registry.current_key
    host.close_current_session()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert host.registry.get(key) is None
    assert isValid(apps.package_tools_card)
    assert isValid(apps.program_edit)
    frame.navigationInterface.widget("appsPage").click()
    assert apps.program_edit.currentText() == "org.example.retained"
    assert apps.btn_batch_install.isVisible()
    calls = QSignalSpy(frame.left_panel.signals.batch_install_requested)
    apps.btn_batch_install.click()
    assert calls.count() == 1
    assert calls.at(0) == [["device-a", "device-b"]]
    assert frame.left_panel.selected_devices == ["device-a", "device-b"]


def test_manager_contains_its_session_and_diagnostics_owns_package_controls(frame, monkeypatch):
    from gui.widgets.collapsible_tools import CollapsibleTools

    monkeypatch.setattr(AppManagerPage, "_load_apps", lambda _self: None)
    frame._on_devices_updated(["device-a"])
    frame._global_device_bar.selection_requested.emit(["device-a"])
    frame.navigationInterface.widget("appManagerPage").click()
    host = frame._workspace_feature_hosts["apps"]
    assert host.registry.get(host.registry.current_key) is host.stack.currentWidget()
    assert isinstance(host.stack.currentWidget(), AppManagerPage)
    apps = frame.left_panel._apps_tab
    assert not host.stack.currentWidget().isAncestorOf(apps.program_edit)
    frame.navigationInterface.widget("appsPage").click()
    assert apps.program_edit.isVisible()
    daily = apps.category_stack.page("daily")
    assert not daily.findChildren(CollapsibleTools)
    titles = [daily.layout().itemAt(i).widget().headerLabel.text() for i in range(5)]
    assert titles == ["应用包管理", "文本输入", "Monkey", "报告与日志", "性能诊断"]


def test_screen_tools_share_screenshot_page_without_requiring_a_device(frame, tmp_path):
    """没有设备仍可查看图片，原设备动作只在全局选择存在时启用。"""
    apps = frame.left_panel._apps_tab
    tools = apps.text_screen_tools
    assert tools.parentWidget() is apps.text_screen_tools_parking
    image_path = tmp_path / "preview.png"
    pixmap = QPixmap(120, 80)
    pixmap.fill(Qt.GlobalColor.blue)
    assert pixmap.save(str(image_path))
    assert frame._open_workspace_feature("apps", "media", payload=[str(image_path)])
    page = frame._workspace_feature_hosts["apps"].stack.currentWidget()
    assert isinstance(page, ScreenshotPage)
    assert page.image_paths == (str(image_path),)
    wait_for_screenshot(page)
    assert page._copy_action.isEnabled()
    assert page.isAncestorOf(tools)
    assert tools.isVisibleTo(frame)
    assert tools.headerView.isHidden()
    assert not apps.category_stack.page("daily").isAncestorOf(tools)
    for button in (apps.btn_send_text, apps.btn_screenshot, apps.btn_screen_record):
        assert not button.isEnabled()
    assert not apps.btn_stop_record.isEnabled()


def test_text_input_stays_in_diagnostics_across_screenshot_recreation(frame, qt_application):
    """发送文本留在应用诊断页，截图库释放和重建时仍保留输入和信号。"""
    apps = frame.left_panel._apps_tab
    daily = apps.category_stack.page("daily")
    frame._on_devices_updated(["device-a"])
    frame._global_device_bar.selection_requested.emit(["device-a"])
    frame.navigationInterface.widget("appsPage").click()
    requests = QSignalSpy(apps.signals.send_text_requested)
    assert daily.isAncestorOf(apps.email_text_sender)
    assert daily.isAncestorOf(apps.btn_send_text)
    apps.email_text_sender.setText("hello input")
    apps.btn_send_text.click()
    assert requests.count() == 1
    assert requests.at(0) == [["device-a"], "hello input"]

    for _ in range(2):
        frame.navigationInterface.widget("screenshotsPage").click()
        host = frame._workspace_feature_hosts["apps"]
        page = host.stack.currentWidget()
        assert isinstance(page, ScreenshotPage)
        assert not page.isAncestorOf(apps.email_text_sender)
        assert not page.isAncestorOf(apps.btn_send_text)
        assert page.isAncestorOf(apps.btn_screenshot)
        assert host.registry.request_dispose(host.registry.current_key, "test")
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        assert not isValid(page)
        assert apps.text_screen_tools.parentWidget() is apps.text_screen_tools_parking
        assert apps.text_screen_tools.isHidden()
        assert isValid(apps.email_text_sender)
        assert apps.email_text_sender.text() == "hello input"
    frame.navigationInterface.widget("appsPage").click()
    assert apps.email_text_sender.isVisibleTo(frame)
    apps.email_text_sender.returnPressed.emit()
    assert requests.count() == 2
    frame._global_device_bar.selection_requested.emit([])
    assert not apps.btn_send_text.isEnabled()
    apps.email_text_sender.returnPressed.emit()
    assert requests.count() == 2


@pytest.fixture
def recording_frame(qt_application):
    controller = Mock()
    controller.signals = ADBControllerSignals()
    controller.action_results = ActionResults(controller.signals.action_result_changed.emit)
    window = build_main_frame(controller=controller)
    yield window
    controller.action_results.close()
    window._unbind_window_screen()
    window._close_ready = True
    window.close()


def test_recording_download_retry_keeps_original_pending_target_and_rejects_old_batch(
    recording_frame,
):
    frame = recording_frame
    frame._on_devices_updated(["device-a", "device-b"])
    frame._global_device_bar.selection_requested.emit(["device-a", "device-b"])
    apps = frame.left_panel._apps_tab
    stops = QSignalSpy(apps.signals.stop_screen_record_batch_requested)
    apps._on_record_start()
    batch = apps._recording_batch_id
    apps._on_record_stop()
    signals = frame.adb_controller.signals
    signals.record_target_finished.emit(batch, "device-a")
    signals.record_target_retryable.emit(batch, "device-b")
    frame._global_device_bar.selection_requested.emit([])
    assert apps.btn_stop_record.isEnabled()
    assert apps.btn_stop_record.text() == "重试保存"
    apps.btn_stop_record.click()
    apps.btn_stop_record.click()
    assert stops.count() == 2
    assert stops.at(1) == [["device-b"], batch]
    signals.record_target_retryable.emit(batch, "device-b")
    frame._global_device_bar.selection_requested.emit(["device-a"])
    assert apps.btn_screen_record.isEnabled()
    apps.btn_screen_record.click()
    current_batch = apps._recording_batch_id
    assert current_batch != batch
    signals.record_target_retryable.emit(batch, "device-b")
    signals.record_target_finished.emit(batch, "device-b")
    assert apps._recording_batch_id == current_batch
    assert apps.btn_stop_record.text() == "停止录屏"
    assert not apps.btn_screen_record.isEnabled()


def test_recording_partial_retry_does_not_replace_another_inflight_download(recording_frame):
    frame = recording_frame
    frame._on_devices_updated(["device-a", "device-b"])
    frame._global_device_bar.selection_requested.emit(["device-a", "device-b"])
    apps = frame.left_panel._apps_tab
    apps._on_record_start()
    batch = apps._recording_batch_id
    signals = frame.adb_controller.signals
    for device in ("device-a", "device-b"):
        signals.record_target_retryable.emit(batch, device)
    assert apps.btn_screen_record.isEnabled()
    apps.btn_stop_record.click()
    signals.record_target_retryable.emit(batch, "device-a")
    assert not apps.btn_screen_record.isEnabled()
    signals.record_target_finished.emit(batch, "device-b")
    assert apps.btn_screen_record.isEnabled()
    assert apps.btn_stop_record.text() == "重试保存"


def test_screen_tools_follow_batch_selection_and_preserve_recording_targets_after_clear(
    frame, tmp_path,
):
    """原地清空图库后仍可停止原批次录屏，并继续向新勾选的设备发送操作。"""
    frame._on_devices_updated(["device-a", "device-b"])
    frame._global_device_bar.selection_requested.emit(["device-a", "device-b"])
    frame.navigationInterface.widget("screenshotsPage").click()
    host = frame._workspace_feature_hosts["apps"]
    apps = frame.left_panel._apps_tab
    controls = (
        apps.btn_screenshot, apps.record_duration, apps.btn_screen_record, apps.btn_stop_record,
    )
    text_requests = QSignalSpy(apps.signals.send_text_requested)
    starts = QSignalSpy(apps.signals.screen_record_batch_requested)
    stops = QSignalSpy(apps.signals.stop_screen_record_batch_requested)
    screenshots = QSignalSpy(apps.signals.screenshot_requested)
    apps.email_text_sender.setText("hello screen")
    apps.record_duration.setCurrentText("60s")
    apps.btn_screen_record.click()
    batch_id = apps._recording_batch_id
    assert starts.count() == 1
    assert starts.at(0) == [["device-a", "device-b"], 60, batch_id]

    frame._global_device_bar.selection_requested.emit(["device-b"])
    apps.btn_send_text.click()
    assert text_requests.count() == 1
    assert text_requests.at(0) == [["device-b"], "hello screen"]
    assert apps.btn_stop_record.isEnabled()
    original_page = host.stack.currentWidget()
    key = host.registry.current_key
    path = tmp_path / "capture.png"
    pixmap = QPixmap(8, 8)
    pixmap.fill(Qt.GlobalColor.green)
    assert pixmap.save(str(path))
    original_page.receive_payload([str(path)])
    wait_for_screenshot(original_page)
    original_page._clear_results_action.trigger()
    assert host.stack.currentWidget() is host.registry.get(key) is original_page
    assert original_page.image_paths == () and path.is_file()
    assert all(original_page.isAncestorOf(widget) for widget in controls)
    assert apps._recording_batch_id == batch_id

    frame._global_device_bar.selection_requested.emit([])
    page = host.stack.currentWidget()
    assert page is original_page
    assert apps.category_stack.page("daily").isAncestorOf(apps.email_text_sender)
    assert not page.isAncestorOf(apps.btn_send_text)
    assert apps.text_screen_tools.headerView.isHidden()
    assert apps.email_text_sender.text() == "hello screen"
    assert apps.record_duration.currentText() == "60s"
    apps.btn_stop_record.click()
    apps.btn_stop_record.click()
    assert stops.count() == 1
    assert stops.at(0) == [["device-a", "device-b"], batch_id]
    for device in ("device-a", "device-b"):
        apps.on_recording_target_finished(batch_id, device)
    frame._global_device_bar.selection_requested.emit(["device-a"])
    apps.btn_send_text.click()
    assert text_requests.count() == 2
    assert text_requests.at(1) == [["device-a"], "hello screen"]
    apps.email_text_sender.returnPressed.emit()
    assert text_requests.count() == 3
    apps.btn_screenshot.click()
    assert screenshots.count() == 1
    assert screenshots.at(0) == [["device-a"]]


@pytest.mark.parametrize(("width", "theme"), [(1100, "Light"), (500, "Dark")])
@pytest.mark.parametrize("font_size", [8, 12, 18, 22])
def test_screen_tools_reflow_and_refresh_fonts_after_transfer(
    qt_application, monkeypatch, request, tmp_path, width, font_size, theme,
):
    """原设备控件应用共享主题和字体，录屏期间整组操作仍在画布右侧可达。"""
    from core.settings_manager import AppSettings

    settings = _MainFrameSettings()
    settings.values.update(
        ui_font_size=font_size, theme=theme, window_width=width, window_height=900,
    )
    monkeypatch.setattr(AppSettings, "instance", lambda: settings)
    frame = build_main_frame(
        settings=settings,
        screen_adapter=_FakeScreenAdapter(_FakeScreen("screen-tools", QSize(width, 900))),
    )

    def close_frame():
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()

    request.addfinalizer(close_frame)
    frame.show()
    frame.navigationInterface.widget("screenshotsPage").click()
    apps = frame.left_panel._apps_tab
    icon_updates = []
    original_set_icon = apps.btn_screenshot.setIcon

    def observe_icon(icon):
        icon_updates.append(icon)
        original_set_icon(icon)

    monkeypatch.setattr(apps.btn_screenshot, "setIcon", observe_icon)
    BaseStyles.reload_from_settings()
    BaseStyles.switch_theme("Dark" if theme == "Light" else "Light")
    BaseStyles.switch_theme(theme)
    assert icon_updates
    assert not apps.btn_screenshot.icon().isNull()
    assert apps.btn_screenshot.font() == BaseStyles.font_for_role(FontRole.UI)
    assert apps.text_screen_tools.headerLabel.font() == BaseStyles.font_for_role(FontRole.TITLE)
    host = frame._workspace_feature_hosts["apps"]
    frame.resize(width, 900)
    page = host.stack.currentWidget()
    image_path = tmp_path / "portrait.png"
    portrait = QPixmap(540, 960)
    portrait.fill(Qt.GlobalColor.blue)
    assert portrait.save(str(image_path))
    page.receive_payload([str(image_path)])
    assert apps.btn_stop_record.isHidden()
    apps._recording_running = True
    apps._update_recording_actions(False)
    assert apps.btn_stop_record.isVisibleTo(page)
    controls = (
        apps.btn_screenshot, apps.record_duration, apps.btn_screen_record, apps.btn_stop_record,
    )
    wait_for_stable_geometry(qt_application, (frame, page, apps.text_screen_tools, *controls))
    assert frame.width() == width
    assert_non_overlapping(controls, apps.text_screen_tools)
    for control in controls:
        assert_contained(control, apps.text_screen_tools)
        assert_scroll_target_reachable(host.content_scroll, control)
    for button in (
        apps.btn_screenshot, apps.btn_screen_record, apps.btn_stop_record,
    ):
        assert button.accessibleName() == button.text() and button.toolTip()
        assert button.rect().size().width() >= button.iconSize().width() + 8
        assert button.rect().size().height() >= button.iconSize().height() + 8
    duration = apps.record_duration
    assert duration.fontMetrics().horizontalAdvance("300s") < duration.width()
    assert mapped_rect(apps.text_screen_tools, page).left() > mapped_rect(page._view, page).right()
    assert page._view.height() >= 160
    assert host.content_scroll.horizontalScrollBar().maximum() == 0
    if font_size == 12:
        assert host.content_scroll.verticalScrollBar().maximum() == 0
        assert_scroll_target_reachable(host.content_scroll, page._command_bar)
        assert_scroll_target_reachable(host.content_scroll, page._details_bar)


def test_package_tools_follow_live_font_changes_and_keep_unique_history(frame, monkeypatch):
    apps = frame.left_panel._apps_tab
    for package in ("org.example.first", "org.example.second", "org.example.first"):
        apps.add_package_to_history(package)
    assert [apps.program_edit.itemText(i) for i in range(2)] == [
        "org.example.first", "org.example.second",
    ]
    assert apps.program_edit.count() == 2
    assert apps.package_text == "org.example.first"

    from core.settings_manager import AppSettings
    settings = _MainFrameSettings()
    settings.values["ui_font_size"] = 22
    monkeypatch.setattr(AppSettings, "instance", lambda: settings)
    BaseStyles.reload_from_settings()
    assert apps.program_edit.font() == BaseStyles.font_for_role(FontRole.MONO)
    assert apps.btn_batch_install.font() == BaseStyles.font_for_role(FontRole.UI)
    assert apps.package_tools_card.headerLabel.font() == BaseStyles.font_for_role(FontRole.TITLE)
    frame.navigationInterface.widget("appManagerPage").click()
    frame.navigationInterface.widget("appsPage").click()
    assert apps.program_edit.isVisible()
    assert apps.package_text == "org.example.first"


def test_large_font_package_controls_remain_reachable_on_small_screen(
    qt_application, monkeypatch
):
    from core.settings_manager import AppSettings

    settings = _MainFrameSettings()
    settings.values.update(ui_font_size=22, window_width=500, window_height=700)
    monkeypatch.setattr(AppSettings, "instance", lambda: settings)
    BaseStyles.reload_from_settings()
    window = build_main_frame(
        screen_adapter=_FakeScreenAdapter(_FakeScreen("small", QSize(500, 700))),
        settings=settings,
    )
    window.show()
    try:
        window.navigationInterface.widget("appsPage").click()
        apps = window.left_panel._apps_tab
        scroll = window.left_panel._tab_scroll_areas[0]
        wait_for_stable_geometry(qt_application, (window, scroll, apps.package_tools_card))
        assert apps.package_tools_card.isVisible()
        for target in (
            apps.program_edit,
            *(button for button in apps.package_tools_card.findChildren(QPushButton)
              if button.isVisibleTo(apps.package_tools_card)),
            apps.btn_netstats,
        ):
            assert_scroll_target_reachable(scroll, target)
    finally:
        window._unbind_window_screen()
        window._close_ready = True
        window.close()


@pytest.fixture
def localized_tools(qt_application, monkeypatch, request):
    """真实翻译器驱动业务控件，设置、设备发现与控制器均由内存替身隔离。"""
    from core.exec import CommandRunner
    from core.settings_manager import DEFAULTS, AppSettings
    from gui.i18n import install_translators
    from gui.main_frame import MainFrame
    from models.device_store import DeviceStore

    language = getattr(request, "param", "en_US")
    settings = _MainFrameSettings()
    settings.values.update(DEFAULTS, language=language, continuous_device_scan=False)
    monkeypatch.setattr(AppSettings, "instance", classmethod(lambda _cls: settings))
    monkeypatch.setattr(MainFrame, "_start_scan_thread", lambda _self: None)
    monkeypatch.setattr(DeviceStore, "get_basic_devices_info", lambda: [])
    monkeypatch.setattr(DeviceStore, "get_full_devices_info", lambda _devices: [])
    monkeypatch.setattr(
        "gui.widgets.adb_client_card.AdbClientSettingCard.start_detection", lambda _self: None,
    )

    def unexpected_command(*_args, **_kwargs):
        pytest.fail("语言控件测试不应执行外部命令")

    monkeypatch.setattr(CommandRunner, "run", unexpected_command)
    translators = install_translators(qt_application, language)
    window = None
    try:
        window = build_main_frame(settings=settings)
        window.show()
        qt_application.processEvents()
        yield window, settings
    finally:
        if window is not None:
            for host in window._workspace_feature_hosts.values():
                host.shutdown()
            window.left_panel.shutdown()
            window._task_page.shutdown()
            window._unbind_window_screen()
            window._close_ready = True
            window.close()
            window.deleteLater()
        for translator in reversed(translators):
            qt_application.removeTranslator(translator)
            translator.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


@pytest.mark.parametrize(
    ("localized_tools", "quality", "default_size", "recovery", "automatic_codec"),
    [
        ("en_US", "Quality", "Default", "Recovery", "Automatic video encoding"),
        ("zh_CN", "画质优先", "默认", "恢复模式", "自动视频编码"),
        ("zh_HK", "畫質優先", "預設", "恢復模式", "自動視訊編碼"),
    ],
    indirect=["localized_tools"],
)
def test_localized_options_preserve_remote_settings_and_system_commands(
    localized_tools, qt_application, quality, default_size, recovery, automatic_codec,
):
    from services.remote.scrcpy_args import build_scrcpy_args

    window, settings = localized_tools
    settings.values["scrcpy_codec"] = "h265"
    window._on_devices_updated(["demo-a"])
    window._global_device_bar.selection_requested.emit(["demo-a"])
    window.navigationInterface.widget("devicesPage").click()
    remote = window.left_panel._scrcpy_tab
    from tests.test_responsive_panels import _expand_remote_settings

    _expand_remote_settings(qt_application, remote)
    for preset, maximum, fps, bitrate, buffer in (
        ("Smooth", "1024", "30", "4", "50"),
        ("Balanced", "1280", "30", "8", "20"),
        ("Quality", "1920", "60", "12", "50"),
        ("Low Latency", "720", "24", "2", "0"),
    ):
        remote.preset.setCurrentIndex(remote.preset.findData(preset))
        config = remote._scrcpy_config("scrcpy", "demo-a")
        assert all(dial.options[dial.value()][0] == getattr(config, key)
                   for key, dial in remote.parameter_dials.items())
        args = build_scrcpy_args(config)
        assert args[args.index("-m") + 1] == maximum
        assert (config.fps, config.bitrate, config.codec, config.buffer) == (
            fps, bitrate, "auto", buffer,
        )
        assert remote.codec.accessibleName() == automatic_codec
        assert remote.codec.text() and automatic_codec in remote.codec.toolTip()
        assert settings.get("scrcpy_codec") == "h265"
        assert settings.get("scrcpy_preset") == preset
        assert settings.get("scrcpy_maxsize") == config.maxsize
    remote.preset.setCurrentIndex(remote.preset.findData("Quality"))
    assert remote.preset.currentText() == quality
    assert settings.get("scrcpy_preset") == "Quality"
    assert settings.get("scrcpy_maxsize") == "1920"
    size_dial = remote.parameter_dials["maxsize"]
    default_index = next(i for i, option in enumerate(size_dial.options) if option[0] == "Default")
    size_dial.setValue(default_index)
    assert size_dial.options[size_dial.value()][1] == default_size
    assert default_size in size_dial.accessibleDescription()
    assert settings.get("scrcpy_maxsize") == "Default"
    assert settings.get("scrcpy_preset") == "Custom"
    config = remote._scrcpy_config("scrcpy", "demo-a")
    assert config.maxsize == "Default"
    assert config.device == "demo-a"
    assert config.codec == "auto"
    settings.values.update(scrcpy_preset="Quality", scrcpy_maxsize="1280")
    assert remote.reload_from_settings()
    assert remote.preset.currentText() == quality
    assert size_dial.options[size_dial.value()][0] == "1280"
    settings.values["scrcpy_maxsize"] = "obsolete-size"
    assert remote.reload_from_settings()
    assert size_dial.options[size_dial.value()][0] == "1280"

    window.navigationInterface.widget("systemPage").click()
    system = window.left_panel._advanced_tab
    reboot = QSignalSpy(window.left_panel.signals.reboot_mode_requested)
    system.reboot_mode_combo.setCurrentIndex(system.reboot_mode_combo.findData("Recovery"))
    assert system.reboot_mode_combo.currentText() == recovery
    system.btn_reboot_mode.click()
    assert reboot.count() == 1
    assert reboot.at(0) == [["demo-a"], "recovery"]
    system.battery_param.setCurrentIndex(system.battery_param.findData("status"))
    assert system.battery_val.validator().bottom() == 1
    assert system.battery_val.validator().top() == 5
    battery_changes = QSignalSpy(system.signals.battery_set_requested)
    system.battery_val.setText("3")
    system.btn_battery_set.click()
    assert battery_changes.count() == 1
    assert battery_changes.at(0) == [["demo-a"], "status", "3"]
    window.navigationInterface.widget("appsPage").click()
    apps = window.left_panel._apps_tab
    recordings = QSignalSpy(apps.signals.screen_record_batch_requested)
    apps.record_duration.setCurrentIndex(apps.record_duration.findData("60s"))
    apps._on_record_start()
    assert recordings.count() == 1
    assert recordings.at(0)[:2] == [["demo-a"], 60]
    apps.on_recording_target_finished(recordings.at(0)[2], "demo-a")


def test_english_monkey_errors_keep_target_index_and_raw_diagnostics(localized_tools):
    window, _settings = localized_tools
    window._on_devices_updated(["demo-a", "demo-b"])
    window._global_device_bar.selection_requested.emit(["demo-a", "demo-b"])
    window.navigationInterface.widget("appsPage").click()
    apps = window.left_panel._apps_tab
    apps.program_edit.setText("com.example.demo")
    starts = QSignalSpy(apps.signals.start_monkey_batch_requested)
    apps.monkey_get_package_btn.click()
    assert apps.monkey_package_info.text() == "Checking package information on 2 devices…"
    pending = apps._monkey_preparation
    apps.on_monkey_preparation_finished(
        pending.request_id,
        {"success": False, "error": "第 12 台设备未安装目标应用，请先安装后重试"},
    )
    assert apps.monkey_package_info.text() == (
        "The target app is not installed on device 12. Install it and retry"
    )
    assert starts.count() == 0
    assert apps.monkey_get_package_btn.isEnabled()
    apps.monkey_get_package_btn.click()
    pending = apps._monkey_preparation
    raw_message = "vendor-output: 错误原文 [synthetic]"
    apps.on_monkey_preparation_finished(
        pending.request_id, {"success": False, "error": raw_message},
    )
    assert apps.monkey_package_info.text() == raw_message


def test_english_device_states_translate_around_original_metadata(localized_tools):
    window, _settings = localized_tools
    window.navigationInterface.widget("appsPage").click()
    bar = window._global_device_bar
    assert bar.targets_button.isVisible()
    assert bar.targets_button.text() == "Target devices · None selected"
    assert not window.left_panel._apps_tab.monkey_get_package_btn.isEnabled()
    window._on_devices_updated(["demo-a"])
    window._global_device_bar.selection_requested.emit(["demo-a"])
    assert bar.targets_button.text() == "Target devices · 1"
    window.navigationInterface.widget("devicesPage").click()
    metadata = {
        "ip": "demo-a", "name": "原始设备别名", "Battery Level": "82%",
        "Battery Status": "充电中", "Resolution": "1080x1920",
    }
    window._device_hub.set_device_metadata([metadata])
    card = window._device_hub.device_cards[0]
    assert card.isVisible()
    assert card.name_label.text() == "原始设备别名"
    assert card.battery_label.text() == "Battery 82% · Charging"
    assert card.screen_label.text() == "1080x1920"
    assert metadata["Battery Status"] == "充电中"
    window._device_hub.set_device_metadata([dict(metadata, **{"Battery Status": "厂商原值"})])
    assert card.battery_label.text() == "Battery 82% · 厂商原值"


def test_english_task_states_and_cancel_preserve_operation_identity(
    localized_tools, qt_application,
):
    from services.task_history import TaskHistoryEntry
    from services.tasks.operations import OperationManager

    window, _settings = localized_tools
    manager = OperationManager()
    operation = manager.begin("install")
    manager.mark_running(operation.operation_id)
    page = window._task_page
    page._operation_manager = manager
    page._library = None
    raw_detail = "device-output: 原始诊断"
    page._history_store.record(TaskHistoryEntry(
        "known-task", "screenshot", "screenshot", True, state="succeeded",
    ))
    page._history_store.record(TaskHistoryEntry(
        "plugin-task", "plugin_extension", "plugin_extension", False,
        detail=raw_detail, state="failed",
    ))
    window.navigationInterface.widget("tasksPage").click()
    wait_for_stable_geometry(qt_application, (window, page))
    active_row = page.table.rows[f"operation:{operation.operation_id}"]
    assert active_row.data.state == "Running"
    assert active_row.data.title == "Install app"
    assert active_row.isVisibleTo(page)
    known = next(
        row for key, row in page.table.rows.items() if key.startswith("history:known-task:")
    )
    assert known.data.title == "Screenshot"
    unknown = next(
        row for key, row in page.table.rows.items() if key.startswith("history:plugin-task:")
    )
    assert unknown.data.title == "plugin_extension"
    unknown.title.click()
    assert page.operation_output.toPlainText() == raw_detail
    assert manager.get(operation.operation_id).kind == "install"
    assert active_row.cancel.isVisible()
    active_row.cancel.click()
    assert manager.get(operation.operation_id).cancel_requested


@pytest.mark.parametrize(
    ("localized_tools", "missing_address"),
    [
        ("en_US", "Please enter IP and port, e.g. 192.168.1.10:5555"),
        ("zh_CN", "请输入 IP 地址和端口，例如 192.168.1.10:5555"),
    ],
    indirect=["localized_tools"],
)
def test_device_connection_errors_translate_and_valid_address_stays_original(
    localized_tools, missing_address,
):
    from gui.widgets.device_context_bar import DeviceConnectionForm

    window, _settings = localized_tools
    form = DeviceConnectionForm([], window)
    form.show()
    connections = QSignalSpy(form.connect_requested)
    form.connect_button.click()
    assert form.error_label.isVisible()
    assert form.error_label.text() == missing_address
    assert connections.count() == 0
    form.address.setText("192.0.2.20:5555")
    form.connect_button.click()
    assert not form.error_label.isVisible()
    assert connections.count() == 1
    assert connections.at(0) == ["192.0.2.20:5555"]


def test_registered_workspace_matches_documented_routes(frame):
    """按实际挂载的路由核对文档，不限制展示顺序或文案。"""
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    guide = (root / "docs/project-knowledge/BUSINESS_FLOW.md").read_text(encoding="utf-8")
    rows = re.findall(r"^\| `([\w-]+)/([\w-]+)` \|", guide, re.MULTILINE)
    assert len(rows) == len(set(rows))
    assert set(rows) == set(frame._workspace_navigation_keys)
    for section, feature in rows:
        host = frame._workspace_feature_hosts[section]
        assert host.has_feature(feature) and host.canonical_feature(feature) == feature
