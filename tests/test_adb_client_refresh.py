"""ADB 设置重置和候选刷新回归。"""

import platform
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PySide6.QtCore import QCoreApplication, QEvent
from PySide6.QtWidgets import QLabel, QWidget

from core.exec import CommandResult
from core.settings_manager import DEFAULTS, AppSettings
from gui.pages.fluent_pages import SettingsPage
from gui.widgets import adb_client_card as cards
from services import adb_clients
from services.adb_clients import ClientProbe
from tests.ui_geometry_helpers import activate_test_window
from utils.adb_resolver import AdbCandidate

pytestmark = pytest.mark.ui


@pytest.fixture(autouse=True)
def isolate_effective_client(monkeypatch):
    # 卡片探测测试不能初始化真实执行路径缓存或读取本机客户端。
    monkeypatch.setattr(cards, "resolve_adb_program", lambda: None, raising=False)


def test_card_builds_static_choices_before_background_candidate_enumeration(
    monkeypatch, qt_application,
):
    gui_thread = threading.get_ident()
    enumerated_on = []
    candidates = [AdbCandidate("PATH", "C:/fixture/path/adb.exe")]

    def enumerate_candidates():
        enumerated_on.append(threading.get_ident())
        return candidates

    tasks = []
    monkeypatch.setattr(cards, "list_adb_candidates", enumerate_candidates)
    monkeypatch.setattr(cards, "detect_clients", lambda _items, **_kwargs: [
        ClientProbe("PATH", candidates[0].path, True, True, "1.0.41"),
    ])
    monkeypatch.setattr(
        cards.QThreadPool, "globalInstance", lambda: SimpleNamespace(start=tasks.append),
    )
    card = cards.AdbClientSettingCard()
    try:
        selected = []
        card.client_selected.connect(selected.append)
        assert enumerated_on == []
        assert card.client_button("auto").isChecked()
        assert card.client_button("PATH") is None
        assert card.client_button("custom") is not None

        card.set_selection("PATH")
        missing = card.client_button("PATH")
        assert missing.isChecked() and not missing.isEnabled()
        assert selected == []

        card.start_detection()
        assert len(tasks) == 1
        worker = threading.Thread(target=tasks[0].run)
        worker.start()
        worker.join(timeout=5)
        assert not worker.is_alive()
        deadline = time.monotonic() + 5
        while not enumerated_on or not card.client_button("PATH").isEnabled():
            qt_application.processEvents()
            assert time.monotonic() < deadline, "后台候选未交付到 GUI 线程"
        assert enumerated_on == [worker.ident]
        assert worker.ident != gui_thread
        assert card.client_button("PATH") is missing
        assert card.selection() == "PATH"
        assert selected == []
    finally:
        card.close()


def test_deferred_settings_page_keeps_saved_client_without_enumerating(
    monkeypatch, qt_application,
):
    values = dict(DEFAULTS, adb_client="PATH")
    writes = []
    settings = SimpleNamespace(get=values.get, set=lambda key, value: writes.append((key, value)))
    monkeypatch.setattr(AppSettings, "instance", classmethod(lambda cls: settings))
    monkeypatch.setattr(cards, "list_adb_candidates", lambda: pytest.fail(
        "设置页构造不应枚举本地 ADB 候选"
    ))
    frame = Mock()
    frame._always_on_top = False
    page = SettingsPage(frame, defer_startup_detection=True)
    try:
        card = page.adb_client_card
        assert card.selection() == "PATH"
        assert card.client_button("PATH").isChecked()
        assert not card.client_button("PATH").isEnabled()
        assert writes == []
    finally:
        page.close()


def test_parent_shutdown_cancels_client_probe_and_rejects_late_restart(
    monkeypatch, qt_application,
):
    from gui.close_controller import CloseController

    tasks = []
    monkeypatch.setattr(cards, "list_adb_candidates", lambda: [])
    monkeypatch.setattr(
        cards.QThreadPool, "globalInstance", lambda: SimpleNamespace(start=tasks.append),
    )

    class Host(QWidget):
        def closeEvent(self, event):  # noqa: N802
            CloseController(self)._prepare_ui_for_shutdown()
            event.accept()

    host = Host()
    card = cards.AdbClientSettingCard(host)
    host._settings_page = SimpleNamespace(adb_client_card=card)
    host._initial_refresh_timer = Mock()
    host._scan_refresh_timer = Mock()
    host._scan_thread = None
    host._workspace_feature_hosts = {}
    host.left_panel = SimpleNamespace(shutdown=lambda: None)
    host.show()
    card.start_detection()
    task = tasks[0]
    host.close()
    assert task._cancelled()
    assert not card._detection_timer.isActive()
    assert not card._slow_timer.isActive()
    card.start_detection()
    card.restart_detection()
    assert len(tasks) == 1
    original_text = card.card.contentLabel.text()
    task.signals.candidates_ready.emit(
        task._generation, [AdbCandidate("PATH", "C:/late/adb.exe")],
    )
    task.signals.effective_path_ready.emit(task._generation, "synthetic-late-client")
    task.signals.failed.emit(task._generation, "synthetic-error")
    task.signals.finished.emit(task._generation, [], [])
    qt_application.processEvents()
    assert card.card.contentLabel.text() == original_text
    assert card.client_button("PATH") is None
    assert not card._tasks


def test_cancelled_queued_probe_does_no_candidate_or_command_work(monkeypatch):
    calls, terminal = [], []
    monkeypatch.setattr(cards, "list_adb_candidates", lambda: calls.append("enumerate") or [])
    monkeypatch.setattr(cards, "resolve_adb_program", lambda: calls.append("resolve"))
    monkeypatch.setattr(cards, "detect_clients", lambda *a, **k: calls.append("detect") or [])
    task = cards._ProbeTask(1, lambda: True)
    task.signals.finished.connect(lambda *args: terminal.append(args))
    task.run()
    assert not calls
    assert len(terminal) == 1


def test_parent_destruction_cancels_probe_without_child_close_event(
    monkeypatch, qt_application,
):
    tasks, destroyed = [], []
    monkeypatch.setattr(cards, "list_adb_candidates", lambda: [])
    monkeypatch.setattr(
        cards.QThreadPool, "globalInstance", lambda: SimpleNamespace(start=tasks.append),
    )
    parent = QWidget()
    card = cards.AdbClientSettingCard(parent)
    card.destroyed.connect(lambda: destroyed.append(True))
    card.start_detection()
    parent.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert destroyed == [True]
    assert tasks[0]._cancelled()
    tasks[0].run()
    qt_application.processEvents()


def test_auto_result_uses_effective_path_instead_of_first_successful_probe(
    monkeypatch, qt_application,
):
    monkeypatch.setattr(cards, "host_system_name", lambda: "Windows")
    candidates = [
        AdbCandidate("bundled", "C:/bundle/adb.exe"),
        AdbCandidate("PATH", "C:/path/adb.exe"),
    ]
    monkeypatch.setattr(cards, "list_adb_candidates", lambda: candidates)
    card = cards.AdbClientSettingCard()
    try:
        card._on_effective_path_ready(card._generation, candidates[1].path)
        card.apply_probes([
            ClientProbe("bundled", candidates[0].path, True, True, "1.0.41 (37.0.0)"),
            ClientProbe("PATH", candidates[1].path, True, True, "1.0.41 (34.0.1)"),
        ])
        assert card.card.contentLabel.text() == (
            "Windows 下自动选择 · 当前：系统 PATH · 1.0.41 (34.0.1)"
        )
        assert card.card.contentLabel.toolTip() == candidates[1].path
        _assert_unique_selected_auto(card)
    finally:
        card.close()


@pytest.mark.parametrize("path", ["C:/Android/sdk/platform-tools/adb.exe", None])
def test_auto_result_handles_hidden_sdk_and_missing_client(monkeypatch, qt_application, path):
    monkeypatch.setattr(cards, "host_system_name", lambda: "Windows")
    monkeypatch.setattr(cards, "list_adb_candidates", lambda: [])
    card = cards.AdbClientSettingCard()
    try:
        card._on_effective_path_ready(card._generation, path)
        expected = path if path else "未找到 ADB，请检查安装环境"
        assert card.card.contentLabel.text() == f"Windows 下自动选择 · 当前：{expected}"
        assert card.card.contentLabel.toolTip() == (path or "")
        assert card.client_button("sdk_home") is None
    finally:
        card.close()


def test_auto_result_is_delivered_from_worker_and_old_generation_is_ignored(
    monkeypatch, qt_application,
):
    monkeypatch.setattr(cards, "list_adb_candidates", lambda: [])
    monkeypatch.setattr(cards, "resolve_adb_program", lambda: "C:/effective/adb.exe")
    card = cards.AdbClientSettingCard()
    tasks = []
    monkeypatch.setattr(
        cards.QThreadPool, "globalInstance", lambda: SimpleNamespace(start=tasks.append),
    )
    try:
        card.start_detection()
        old_generation = card._generation
        card.restart_detection()
        tasks[-1].run()
        assert "C:/effective/adb.exe" in card.card.contentLabel.text()
        card._on_effective_path_ready(old_generation, "C:/stale/adb.exe")
        assert "C:/stale/adb.exe" not in card.card.contentLabel.text()
        assert card.card.contentLabel.toolTip() == "C:/effective/adb.exe"
        card.set_selection("PATH")
        assert card.card.contentLabel.text() == "系统 PATH"
        assert not card.card.contentLabel.toolTip()
    finally:
        card.close()


def test_auto_result_preserves_busy_and_timeout_terminal_status(monkeypatch, qt_application):
    monkeypatch.setattr(cards, "list_adb_candidates", lambda: [])
    card = cards.AdbClientSettingCard()
    try:
        card.set_busy(True)
        card._on_effective_path_ready(card._generation, "C:/effective/adb.exe")
        assert card.card.contentLabel.text() == "正在识别本地 ADB 环境…可继续选择"
        card._on_detection_timeout()
        card._on_effective_path_ready(card._generation, "C:/late/adb.exe")
        assert card.card.contentLabel.text() == "识别超时，可重试"
        assert not card.card.contentLabel.toolTip()
        card._on_probes(card._generation, [], [])
        assert card.card.contentLabel.text() == "识别超时，可重试"
        assert not card.card.contentLabel.toolTip()
    finally:
        card.close()


def test_auto_result_keeps_frozen_execution_path_when_candidate_locations_change(
    monkeypatch, qt_application, tmp_path,
):
    from core import exec as execution

    selected = tmp_path / "selected" / "adb.exe"
    selected.parent.mkdir()
    selected.touch()
    replacement = AdbCandidate("bundled", str(tmp_path / "new" / "adb.exe"))
    monkeypatch.setattr(execution, "_adb_path", str(selected))
    monkeypatch.setattr(execution, "_adb_path_resolved", True)
    monkeypatch.setattr(cards, "resolve_adb_program", execution.resolve_adb_program)
    monkeypatch.setattr(cards, "list_adb_candidates", lambda: [replacement])
    monkeypatch.setattr(cards, "detect_clients", lambda *args, **kwargs: [
        ClientProbe("bundled", replacement.path, True, True, "1.0.99"),
    ])
    tasks = []
    monkeypatch.setattr(
        cards.QThreadPool, "globalInstance", lambda: SimpleNamespace(start=tasks.append),
    )
    card = cards.AdbClientSettingCard()
    try:
        card.start_detection()
        tasks[-1].run()
        assert card.card.contentLabel.toolTip() == str(selected)
        assert cards.shorten_path(str(selected)) in card.card.contentLabel.text()
        assert "1.0.99" not in card.card.contentLabel.text()
    finally:
        card.close()


def _assert_unique_selected_auto(card):
    buttons = card._group.buttons()
    auto_buttons = [button for button in buttons if button.property("adbKey") == "auto"]
    recommended = card.client_button("auto")
    assert auto_buttons == [recommended]
    assert [button for button in buttons if button.isChecked()] == [recommended]
    assert recommended.isEnabled()
    assert card.selection() == "auto"


@pytest.mark.parametrize("system,release,expected", [
    ("Windows", None, "Windows 下自动选择"),
    ("Darwin", None, "macOS 下自动选择"),
    ("Linux", {"ID": "ubuntu"}, "Ubuntu 下自动选择"),
    ("Linux", {"ID": "debian"}, "Linux 下自动选择"),
    ("Linux", {"ID": "linuxmint", "ID_LIKE": "ubuntu debian"}, "Linux 下自动选择"),
    ("Linux", {}, "Linux 下自动选择"),
    ("Linux", OSError("unavailable"), "Linux 下自动选择"),
    ("Linux", UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid"), "Linux 下自动选择"),
])
def test_auto_choice_shows_host_system_in_summary_and_recommended_row(
    monkeypatch, qt_application, system, release, expected,
):
    monkeypatch.setattr(platform, "system", lambda: system)

    def read_release():
        if release is None:
            pytest.fail("Windows 和 macOS 不应读取 Linux 发行版信息")
        if isinstance(release, Exception):
            raise release
        return release

    monkeypatch.setattr(platform, "freedesktop_os_release", read_release)
    monkeypatch.setattr(cards, "list_adb_candidates", lambda: [])
    monkeypatch.setattr(cards.AdbClientSettingCard, "start_detection", lambda self: None)
    card = cards.AdbClientSettingCard()
    card.resize(750, 600)
    card.show()
    try:
        assert card.card.contentLabel.isVisibleTo(card)
        assert card.card.contentLabel.text() == expected
        card.setExpand(True)
        qt_application.processEvents()
        labels = card.client_button("auto").parentWidget().findChildren(QLabel)
        assert any(
            label.isVisibleTo(card) and label.text() == f"{expected}（推荐）"
            for label in labels
        )
        _assert_unique_selected_auto(card)
    finally:
        card.close()


def test_host_label_preserves_manual_selection_and_busy_status(monkeypatch, qt_application):
    monkeypatch.setattr(platform, "system", lambda: "Linux")
    monkeypatch.setattr(platform, "freedesktop_os_release", lambda: {"ID": "ubuntu"})
    candidates = [AdbCandidate("PATH", "C:/fixture/path/adb.exe")]
    monkeypatch.setattr(cards, "list_adb_candidates", lambda: candidates)
    card = cards.AdbClientSettingCard()
    selected = []
    card.client_selected.connect(selected.append)
    try:
        card.set_candidates(candidates)
        card.apply_probes([ClientProbe("PATH", candidates[0].path, True, True, "1.0.41")])
        card.set_selection("PATH")
        assert card.card.contentLabel.text() == "系统 PATH · 1.0.41"
        assert card.selection() == "PATH"
        assert card.client_button("PATH").isChecked()

        card.set_custom_path("C:/fixture/custom/adb.exe")
        card.set_selection("C:/fixture/custom/adb.exe")
        assert card.card.contentLabel.text() == "自定义 · C:/fixture/custom/adb.exe"
        assert card.client_button("custom").isChecked()

        card.set_busy(True)
        card.set_selection("auto")
        assert card.card.contentLabel.text() == "正在识别本地 ADB 环境…可继续选择"
        assert not card.rescan_button().isEnabled()
        card.set_busy(False)
        assert card.card.contentLabel.text() == "Ubuntu 下自动选择"
        assert card.custom_path() == "C:/fixture/custom/adb.exe"
        assert selected == []
        _assert_unique_selected_auto(card)
    finally:
        card.close()


@pytest.mark.parametrize("sources", [(), ("bundled",), ("bundled", "PATH")])
def test_auto_choice_stays_unique_and_selected_through_repeated_refresh(
    monkeypatch, qt_application, sources,
):
    candidates = [AdbCandidate(source, f"C:/fixture/{source}/adb.exe") for source in sources]
    probes = [ClientProbe(item.source, item.path, True, True, "1.0.41") for item in candidates]
    monkeypatch.setattr(cards, "list_adb_candidates", lambda: candidates)
    card = cards.AdbClientSettingCard()
    try:
        _assert_unique_selected_auto(card)
        recommended = card.client_button("auto")
        for snapshot, results in ((candidates, probes), ([], []), (candidates, probes)):
            card._on_probes(card._generation, snapshot, results)
            _assert_unique_selected_auto(card)
            assert card.client_button("auto") is recommended
    finally:
        card.close()


@pytest.mark.parametrize("initial_selection", ["auto", "PATH", "C:/fixture/custom/adb.exe"])
def test_clicking_recommended_auto_survives_settings_feedback_and_rescan(
    monkeypatch, qt_application, initial_selection,
):
    monkeypatch.setattr(platform, "system", lambda: "Windows")
    values = dict(DEFAULTS, adb_client=initial_selection)
    writes = []

    def save(key, value):
        values[key] = value
        writes.append((key, value))

    monkeypatch.setattr(AppSettings, "instance", classmethod(
        lambda cls: SimpleNamespace(get=values.get, set=save),
    ))
    candidates = [AdbCandidate("PATH", "C:/fixture/path/adb.exe")]
    probes = [ClientProbe("PATH", candidates[0].path, True, True, "1.0.41")]
    monkeypatch.setattr(cards, "list_adb_candidates", lambda: candidates)
    monkeypatch.setattr(cards.AdbClientSettingCard, "start_detection", lambda self: None)
    # 偏好注入是页面对执行层的边界；在此记录真实点击产生的参数，避免污染全局解析状态。
    preferences = []
    monkeypatch.setattr("gui.pages.fluent_pages.set_client_preference", preferences.append)
    frame = Mock()
    frame._always_on_top = False
    page = SettingsPage(frame)
    try:
        card = page.adb_client_card
        card._on_probes(card._generation, candidates, probes)
        previous_generation = card._generation
        card.client_button("auto").click()
        assert card._generation > previous_generation
        card._on_effective_path_ready(previous_generation, "C:/stale/adb.exe")
        _assert_unique_selected_auto(card)
        assert card.card.contentLabel.text() == "Windows 下自动选择"
        card._on_effective_path_ready(card._generation, candidates[0].path)
        card._on_probes(card._generation, candidates, probes)
        _assert_unique_selected_auto(card)
        assert card.card.contentLabel.text() == "Windows 下自动选择 · 当前：系统 PATH · 1.0.41"
        assert values["adb_client"] == "auto"
        assert preferences == ["auto"]
        assert writes == ([] if initial_selection == "auto" else [("adb_client", "auto")])
        frame.recheck_adb_environment.assert_called_once_with()
    finally:
        page.close()


@pytest.mark.parametrize("cancel_after_run", [False, True])
def test_failed_or_cancelled_success_does_not_cache(monkeypatch, tmp_path, cancel_after_run):
    adb_clients.clear_client_probe_cache()
    path = tmp_path / "adb.exe"
    path.write_bytes(b"stub")
    state = {"cancelled": False}
    calls = []

    def run(*args, **kwargs):
        calls.append(args)
        state["cancelled"] = cancel_after_run
        return CommandResult(True, output=(
            "Android Debug Bridge version 1.0.41" if cancel_after_run else "invalid"
        ))

    monkeypatch.setattr(adb_clients.CommandRunner, "run", run)
    candidates = [AdbCandidate("PATH", str(path))]
    first = adb_clients.detect_clients(candidates, cancelled=lambda: state["cancelled"])
    assert not first[0].executable
    state["cancelled"] = False
    adb_clients.detect_clients(candidates, cancelled=lambda: state["cancelled"])
    assert len(calls) == 2
    adb_clients.clear_client_probe_cache()


def test_reset_rechecks_runtime_once(monkeypatch, qt_application):
    values = dict(DEFAULTS, adb_client="C:/custom/adb.exe")
    settings = SimpleNamespace(
        get=values.get, set=lambda k, v: values.update({k: v}),
        reset=lambda *, deferred: (values.clear(), values.update(DEFAULTS)),
    )
    monkeypatch.setattr(AppSettings, "instance", classmethod(lambda cls: settings))
    monkeypatch.setattr(cards.AdbClientSettingCard, "start_detection", lambda self: None)
    frame = Mock()
    frame._always_on_top = False
    page = SettingsPage(frame)
    page.adb_check_card.set_mode("native")
    page.adb_client_card.set_custom_path("C:/custom/adb.exe")
    page.adb_client_card.set_selection("C:/custom/adb.exe")
    frame.recheck_adb_environment.reset_mock()
    page._reset_settings()
    assert values["adb_client"] == "auto"
    assert page.adb_client_card.selection() == "auto"
    assert page.adb_check_card.mode() == "auto"
    frame.recheck_adb_environment.assert_called_once_with()
    page.close()


def test_scan_adds_and_removes_candidates_from_one_snapshot(monkeypatch, qt_application):
    monkeypatch.setattr(cards, "list_adb_candidates", lambda: [])
    card = cards.AdbClientSettingCard()
    snapshot = [AdbCandidate("PATH", "C:/new/adb.exe")]
    calls = []
    monkeypatch.setattr(cards, "list_adb_candidates", lambda: snapshot)

    def detect(candidates=None, on_probe=None, **kwargs):
        calls.append(candidates)
        probe = ClientProbe("PATH", snapshot[0].path, True, True, "1.0.41")
        on_probe(probe)
        return [probe]

    monkeypatch.setattr(cards, "detect_clients", detect)
    task = cards._ProbeTask(card._generation, lambda: False)
    task.signals.finished.connect(card._on_probes)
    task.run()
    assert calls == [snapshot]
    assert card.client_button("PATH") is not None
    assert card.client_button("PATH").isEnabled()
    card.close()


def test_homebrew_rescan_probes_each_installed_source_and_removes_missing_rows(
    monkeypatch, qt_application, tmp_path,
):
    from utils import adb_resolver

    for name in ("ADB_PATH", "ANDROID_HOME", "ANDROID_SDK_ROOT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(adb_resolver.sys, "platform", "darwin")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setattr(adb_resolver, "_bundled_candidate", lambda: None)
    monkeypatch.setattr(adb_resolver.shutil, "which", lambda _name: None)
    locations = [
        ("homebrew_arm64", str(tmp_path / "arm/adb")),
        ("homebrew_x64", str(tmp_path / "intel/adb")),
    ]
    monkeypatch.setattr(adb_resolver, "macos_tool_candidates", lambda _tool: locations)
    monkeypatch.setattr(cards.AdbClientSettingCard, "start_detection", lambda self: None)
    card = cards.AdbClientSettingCard()
    commands = []

    def version(command, **_kwargs):
        commands.append(command)
        return CommandResult(True, output="Android Debug Bridge version 1.0.41")

    monkeypatch.setattr(adb_clients.CommandRunner, "run", version)
    adb_clients.clear_client_probe_cache()
    try:
        assert card.client_button("homebrew_arm64") is None
        for _source, name in locations:
            path = Path(name)
            path.parent.mkdir()
            path.touch(mode=0o755)
        task = cards._ProbeTask(card._generation, lambda: False)
        task.signals.finished.connect(card._on_probes)
        task.run()
        assert commands == [[name, "version"] for _source, name in locations]
        for source, _name in locations:
            assert card.client_button(source).isEnabled()
            assert "1.0.41" in card.detail_text(source)
        Path(locations[0][1]).unlink()
        task.run()
        assert card.client_button("homebrew_arm64") is None
        assert card.client_button("homebrew_x64").isEnabled()
    finally:
        card.close()
        adb_clients.clear_client_probe_cache()


def test_progress_updates_first_candidate_without_finishing_detection(monkeypatch, qt_application):
    monkeypatch.setattr(cards, "list_adb_candidates", lambda: [])
    monkeypatch.setattr(cards.AdbClientSettingCard, "start_detection", lambda self: None)
    card = cards.AdbClientSettingCard()
    candidates = [
        AdbCandidate("bundled", "C:/bundle/adb.exe"),
        AdbCandidate("PATH", "C:/path/adb.exe"),
    ]
    try:
        card.set_busy(True)
        card._on_candidates_ready(card._generation, candidates)
        first = ClientProbe("bundled", candidates[0].path, True, True, "1.0.41")
        card._on_probe_progress(card._generation, first)

        assert card.client_button("bundled").isEnabled()
        assert "1.0.41" in card.detail_text("bundled")
        assert not card.client_button("PATH").isEnabled()
        assert card._busy
        assert not card.rescan_button().isEnabled()
    finally:
        card.close()


@pytest.mark.parametrize("late_candidates", [False, True])
def test_watchdog_progress_keeps_timeout_terminal_but_late_finish_fills_rows(
    monkeypatch, qt_application, late_candidates,
):
    monkeypatch.setattr(cards, "list_adb_candidates", lambda: [])
    monkeypatch.setattr(cards.AdbClientSettingCard, "start_detection", lambda self: None)
    card = cards.AdbClientSettingCard()
    generation = card._generation
    candidates = [AdbCandidate("PATH", "C:/path/adb.exe")]
    try:
        card.set_busy(True)
        if not late_candidates:
            card._on_candidates_ready(generation, candidates)
        card._on_detection_timeout()
        timeout_text = card.card.contentLabel.text()
        if late_candidates:
            card._on_candidates_ready(generation, candidates)
        probe = ClientProbe("PATH", candidates[0].path, True, True, "1.0.41")

        card._on_probe_progress(generation, probe)
        assert not card._busy
        assert not card._detection_timer.isActive()
        assert card.card.contentLabel.text() == timeout_text

        card._on_probes(generation, candidates, [probe])
        assert card.client_button("PATH").isEnabled()
        assert card.card.contentLabel.text() == timeout_text
    finally:
        card.close()


@pytest.mark.parametrize("candidate_count, expected_ms", [(2, 25000), (3, 35000)])
def test_candidate_snapshot_extends_watchdog_per_probe(
    monkeypatch, qt_application, candidate_count, expected_ms,
):
    monkeypatch.setattr(cards, "list_adb_candidates", lambda: [])
    monkeypatch.setattr(cards.AdbClientSettingCard, "start_detection", lambda self: None)
    card = cards.AdbClientSettingCard()
    starts = []
    monkeypatch.setattr(card._detection_timer, "start", starts.append)
    try:
        card.set_busy(True)
        card._on_candidates_ready(card._generation, [
            AdbCandidate(f"source-{index}", f"C:/adb{index}.exe")
            for index in range(candidate_count)
        ])
        assert starts == [expected_ms]
    finally:
        card.close()


def test_refresh_preserves_rows_selection_and_releases_removed_widgets(monkeypatch, qt_application):
    monkeypatch.setattr(cards, "list_adb_candidates", lambda: [])
    card = cards.AdbClientSettingCard()
    card.set_custom_path("C:/custom/adb.exe")
    card.set_selection("C:/custom/adb.exe")
    auto = card.client_button("auto")
    custom = card.client_button("custom")
    card.set_candidates([AdbCandidate("PATH", "C:/adb.exe")])
    card.set_candidates([])
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    base_count = len(card.findChildren(QWidget))
    for _ in range(8):
        card.set_candidates([AdbCandidate("PATH", "C:/adb.exe")])
        card.set_candidates([])
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert card.client_button("auto") is auto
    assert card.client_button("custom") is custom
    assert custom.isChecked()
    assert card.custom_path() == "C:/custom/adb.exe"
    assert len(card.findChildren(QWidget)) == base_count
    card.close()


def test_timeout_allows_same_generation_but_retry_rejects_old_snapshot(monkeypatch, qt_application):
    monkeypatch.setattr(cards, "list_adb_candidates", lambda: [])
    card = cards.AdbClientSettingCard()
    tasks = []
    monkeypatch.setattr(
        cards.QThreadPool, "globalInstance", lambda: SimpleNamespace(start=tasks.append)
    )
    card.start_detection()
    first = card._generation
    card._on_detection_timeout()
    card._on_probes(first, [AdbCandidate("PATH", "C:/adb.exe")],
                    [ClientProbe("PATH", "C:/adb.exe", True, True, "1.0.41")])
    assert card.client_button("PATH").isEnabled()
    card.start_detection()
    card._on_detection_timeout()
    card.start_detection()
    current = card._generation
    old_probe = ClientProbe("env", "C:/old.exe", True, True, "1.0.39")
    card._on_probe_progress(current - 1, old_probe)
    card._on_probes(current - 1, [AdbCandidate("env", "C:/old.exe")], [])
    assert card.client_button("env") is None
    assert not card.rescan_button().isEnabled()
    card._on_probes(current, [], [])
    assert card.client_button("PATH") is None
    assert card.rescan_button().isEnabled()
    card.close()
    card._on_probe_progress(current, ClientProbe("env", "C:/late.exe", True, True, "1.0.41"))
    card._on_probes(current, [AdbCandidate("env", "C:/late.exe")], [])
    assert card.client_button("env") is None


def test_candidate_path_change_clears_old_version_before_new_probe(monkeypatch, qt_application):
    monkeypatch.setattr(cards, "list_adb_candidates", lambda: [])
    monkeypatch.setattr(cards.AdbClientSettingCard, "start_detection", lambda self: None)
    card = cards.AdbClientSettingCard()
    generation = card._generation
    try:
        old = AdbCandidate("PATH", "C:/old/adb.exe")
        card._on_candidates_ready(generation, [old])
        card._on_probe_progress(
            generation, ClientProbe("PATH", old.path, True, True, "1.0.39"),
        )
        assert "1.0.39" in card.detail_text("PATH")

        card._on_candidates_ready(
            generation, [AdbCandidate("PATH", "C:/new/adb.exe")],
        )

        assert "1.0.39" not in card.detail_text("PATH")
        assert not card.client_button("PATH").isEnabled()
    finally:
        card.close()


def test_refresh_preserves_focus_and_moves_it_from_removed_row(monkeypatch, qt_application):
    monkeypatch.setattr(cards, "list_adb_candidates", lambda: [])
    monkeypatch.setattr(cards.AdbClientSettingCard, "start_detection", lambda self: None)
    card = cards.AdbClientSettingCard()
    card.resize(750, 600)
    card.show()
    card.setExpand(True)
    card.set_candidates([AdbCandidate("PATH", "C:/adb.exe")])
    card.apply_probes([ClientProbe("PATH", "C:/adb.exe", True, True, "1.0.41")])
    activate_test_window(card)
    card.choose_button().setFocus()
    qt_application.processEvents()
    assert card.choose_button().hasFocus()
    card.set_candidates([AdbCandidate("PATH", "C:/adb.exe"), AdbCandidate("env", "C:/env.exe")])
    assert card.choose_button().hasFocus()
    card.client_button("PATH").setFocus()
    assert card.client_button("PATH").hasFocus()
    card.set_candidates([])
    assert card.rescan_button().hasFocus()
    card.close()


@pytest.mark.parametrize("source", [
    "PATH", "sdk_home", "sdk_macos", "homebrew_arm64", "homebrew_x64",
])
def test_selected_missing_source_remains_disabled(monkeypatch, qt_application, source):
    monkeypatch.setattr(cards, "list_adb_candidates", lambda: [])
    card = cards.AdbClientSettingCard()
    card.set_candidates([AdbCandidate(source, "C:/adb.exe")])
    card.set_selection(source)
    selected = card.client_button(source)
    card.set_candidates([])
    assert card.client_button(source) is selected
    assert selected.isChecked()
    assert not selected.isEnabled()
    assert "不存在" in card.detail_text(source)
    card.close()


def test_settings_destroyed_before_deferred_detection_never_starts_probe(
    monkeypatch, qt_application,
):
    import shiboken6

    values = dict(DEFAULTS)
    settings = SimpleNamespace(get=values.get, set=lambda key, value: values.update({key: value}))
    monkeypatch.setattr(AppSettings, "instance", classmethod(lambda cls: settings))
    monkeypatch.setattr(cards, "list_adb_candidates", lambda: [])
    starts = Mock()
    monkeypatch.setattr(
        cards, "QThreadPool", SimpleNamespace(globalInstance=lambda: SimpleNamespace(start=starts)),
    )
    frame = Mock()
    frame._always_on_top = False
    page = SettingsPage(frame)
    page.start_startup_detection()
    shiboken6.delete(page)

    QCoreApplication.sendPostedEvents(None, QEvent.Type.MetaCall)
    qt_application.processEvents()

    starts.assert_not_called()
