"""验证媒体/ADB 模型边界与安全解压。"""

# ADR-0003 Phase 2：拆分自 tests/test_model_execution.py。

import os
import subprocess
import threading
import zipfile
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QObject, QSize, Qt, Signal
from PySide6.QtGui import QFont, QImage, QPixmap, QPixmapCache
from PySide6.QtWidgets import QApplication, QDialog, QVBoxLayout, QWidget
from qfluentwidgets import CommandBar, HorizontalFlipView, HorizontalPipsPager

from core.adb_bridge import ADBBridge, ADBInputSession
from core.exec import CommandResult
from core.log_service import LogService
from core.monkey_process import MonkeyProcessLease
from gui.dialogs.file_explorer_image import FileExplorerImagePreview
from gui.dialogs.file_explorer_view import _load_image_preview
from gui.features.file_explorer import FileExplorerPage
from gui.features.media import ScreenshotPage
from gui.i18n import tr
from gui.styles import BaseStyles
from models.adb_advanced import ADBAdvanced
from models.adb_app import ADBApp
from models.adb_system import ADBSystemMixin
from models.adb_testing import ADBTesting
from models.file_explorer_worker import ADBWorker, TransferWorker
from tests.screenshot_helpers import (
    close_screenshot_page,
    make_screenshot_page,
    wait_for_screenshot,
)
from tests.ui_geometry_helpers import wait_for_stable_geometry, wait_until


def test_screenshot_page_opens_folder_via_process_runner():
    path = os.path.abspath(__file__)
    viewer = SimpleNamespace()
    viewer._current_path = lambda: path
    runner = Mock()

    with (
        patch("gui.dialogs.screenshot_viewer_actions.ProcessRunner", return_value=runner),
        patch("gui.dialogs.screenshot_viewer_actions.os.path.exists", return_value=True),
        patch("gui.dialogs.screenshot_viewer_actions.os.name", "nt"),
    ):
        ScreenshotPage._open_file_location(viewer)

    runner.spawn.assert_called_once()
    assert runner.spawn.call_args.args[0][0] == "explorer"


def test_file_explorer_image_preview_reuses_qpixmap_cache(tmp_path):
    _app = QApplication.instance() or QApplication([])
    image_path = tmp_path / "preview.png"
    pixmap = QPixmap(40, 30)
    pixmap.fill(Qt.GlobalColor.red)
    assert pixmap.save(str(image_path))

    QPixmapCache.clear()
    try:
        first = _load_image_preview(str(image_path))
        assert not first.isNull()

        with patch(
            "gui.dialogs.file_explorer_view.QImageReader",
            side_effect=AssertionError("cache hit must not decode the image again"),
        ):
            cached = _load_image_preview(str(image_path))

        assert cached.cacheKey() == first.cacheKey()
    finally:
        QPixmapCache.clear()


def test_screenshot_main_image_reuses_page_decode_cache(tmp_path):
    _app = QApplication.instance() or QApplication([])
    image_path = tmp_path / "main-image.png"
    pixmap = QPixmap(80, 60)
    pixmap.fill(Qt.GlobalColor.blue)
    assert pixmap.save(str(image_path))

    page = make_screenshot_page([str(image_path)])
    try:
        wait_until(_app, lambda: page._display_pixmap is not None)
        first = page._display_pixmap.toImage()

        with patch(
            "gui.dialogs.screenshot_viewer_nav.QImageReader",
            side_effect=AssertionError("cache hit must not decode the image again"),
        ):
            page._navigate_to(0)
            wait_until(_app, lambda: not page._workers)
        assert page._display_pixmap.size() == QSize(80, 60)
        assert page._display_pixmap.toImage() == first
    finally:
        page.request_dispose()
        wait_until(_app, lambda: page.is_disposed)
        page.close()


def test_screenshot_page_uses_native_image_controls_and_command_tooltips(tmp_path):
    _app = QApplication.instance() or QApplication([])
    image_path = tmp_path / "shot.png"
    pixmap = QPixmap(120, 80)
    pixmap.fill(Qt.GlobalColor.red)
    assert pixmap.save(str(image_path))

    viewer = make_screenshot_page([str(image_path)])
    try:
        viewer.resize(800, 600)
        viewer.show()
        wait_for_stable_geometry(_app, (viewer, viewer._path_label))
        wait_until(_app, lambda: not viewer._metadata_reflow_timer.isActive())
        assert "120 x 80" in viewer._info_label.text()
        assert "shot.png" not in viewer._info_label.text()
        assert viewer._path_label.text().endswith("shot.png")
        assert viewer._path_label.toolTip() == str(image_path)
        assert isinstance(viewer._view, HorizontalFlipView)
        assert isinstance(viewer._pager, HorizontalPipsPager)
        assert isinstance(viewer._command_bar, CommandBar)
        assert viewer._pager.isHidden()
        expected_tips = {
            viewer._zoom_out_action: "Zoom out (Ctrl+-)",
            viewer._zoom_in_action: "Zoom in (Ctrl+=)",
            viewer._fit_action: "Fit to window (Ctrl+0)",
            viewer._actual_action: "Actual size (Ctrl+1)",
            viewer._copy_action: "Copy image to clipboard (Ctrl+C)",
            viewer._folder_action: "Open file location",
            viewer._delete_action: "Delete screenshot",
        }
        assert all(action.toolTip() == tooltip for action, tooltip in expected_tips.items())
        assert all(action.text() and action.toolTip() for action in (
            viewer._add_action, viewer._rotate_action, viewer._info_action,
        ))
        for button in viewer._command_bar.commandButtons:
            assert button.action() in viewer._command_bar.actions()
            assert button.accessibleName().strip()
    finally:
        viewer.close()


def test_screenshot_metadata_reflows_and_long_name_stays_accessible(
    tmp_path,
    monkeypatch,
):
    _app = QApplication.instance() or QApplication([])

    def large_font(_cls, _role, size=None):
        return QFont("Arial", size if size is not None else 22)

    monkeypatch.setattr(BaseStyles, "font_for_role", classmethod(large_font))
    file_name = f"{'very-long-screenshot-name-' * 5}shot.png"
    image_path = tmp_path / file_name
    pixmap = QPixmap(120, 80)
    pixmap.fill(Qt.GlobalColor.red)
    assert pixmap.save(str(image_path))

    host = QWidget()
    host.setFixedSize(760, 520)
    layout = QVBoxLayout(host)
    layout.setContentsMargins(0, 0, 0, 0)
    page = make_screenshot_page([str(image_path)], parent=host)
    layout.addWidget(page)
    try:
        page._info_action.trigger()
        host.show()
        wait_for_stable_geometry(_app, (host, page, page._path_label, page._info_label))

        wait_until(_app, lambda: not page._metadata_reflow_timer.isActive())
        assert host.size() == QSize(760, 520)
        assert page.size() == host.contentsRect().size()
        assert page._info_label.wordWrap() is True
        assert page._info_label.isVisibleTo(host)
        assert page._path_label.text() != file_name
        assert "…" in page._path_label.text()
        assert page._path_label.toolTip() == os.path.abspath(image_path)
        assert page._path_label.accessibleDescription() == os.path.abspath(image_path)
        assert page._info_label.toolTip() == page._info_label.text()
        assert page._info_label.accessibleDescription() == page._info_label.text()
        wrapped = page._info_label.fontMetrics().boundingRect(
            page._info_label.contentsRect(),
            Qt.TextFlag.TextWordWrap,
            page._info_label.text(),
        )
        assert page._info_label.contentsRect().height() >= wrapped.height()
    finally:
        host.close()


def test_file_explorer_image_name_wraps_and_keeps_full_help_text():
    _app = QApplication.instance() or QApplication([])
    dialog = FileExplorerImagePreview()
    pixmap = QPixmap(120, 80)
    pixmap.fill(Qt.GlobalColor.blue)
    name = f"{'very-long-image-name-' * 8}preview.png"
    try:
        dialog.resize(320, 240)
        dialog.set_image_source(pixmap, name)
        dialog.show()
        _app.processEvents()

        details = f"120x80  |  {name}"
        assert dialog.image_info.wordWrap() is True
        assert dialog.image_info.text() == details
        assert dialog.image_info.toolTip() == details
        assert dialog.image_info.accessibleDescription() == details
        assert dialog.image_info.accessibleName() == "Image details"
    finally:
        dialog.close()


def test_file_explorer_is_lazy_widget_with_inline_preview(qt_application):
    refresh = Mock()
    with patch.object(FileExplorerPage, "_refresh", refresh):
        page = FileExplorerPage(device_ip="device-1")
        assert isinstance(page, QWidget)
        assert not isinstance(page, QDialog)
        refresh.assert_not_called()

        page.activate()
        refresh.assert_called_once_with()
        page.deactivate("navigation")
        page.activate()
        refresh.assert_called_once_with()
    try:
        page.resize(700, 520)
        page.show()
        qt_application.processEvents()
        page._show_text_viewer("notes.txt", "hello", False, "/sdcard/notes.txt")
        qt_application.processEvents()
        assert page.preview_stack.currentWidget() is page.preview_text_page
        assert page.preview_text_edit.toPlainText() == "hello"
        assert page.preview_panel.isVisible()
        assert not page.browser_panel.isVisible()
        assert page.preview_back_btn.isVisible()

        page._show_text_preview(
            "large.txt",
            "partial content",
            "/sdcard/large.txt",
            editable=False,
        )
        assert page.preview_text_edit.isReadOnly()
        assert not page.preview_save_as_btn.isEnabled()
        assert not page.preview_save_device_btn.isEnabled()

        page._close_preview()
        qt_application.processEvents()
        assert page.browser_panel.isVisible()
        assert not page.preview_panel.isVisible()

        image = QPixmap(80, 60)
        image.fill(Qt.GlobalColor.blue)
        page._show_image_preview("preview.png", image)
        qt_application.processEvents()
        assert page.preview_stack.currentWidget() is page.preview_image
        assert not page.preview_image._source_pixmap.isNull()

        page._show_script_output("demo.sh", "done", False)
        page.resize(1000, 620)
        qt_application.processEvents()
        assert page.preview_stack.currentWidget() is page.preview_output
        assert page.preview_output.toPlainText() == "done"
        assert page.browser_panel.isVisible()
        assert page.preview_panel.isVisible()
    finally:
        page.close()
        qt_application.processEvents()


def test_file_explorer_offline_first_activation_defers_load_until_reconnect(qt_application):
    page = FileExplorerPage(device_ip="device-1")
    page._refresh = Mock()
    try:
        page.set_device_connected(False)
        page.activate()

        page._refresh.assert_not_called()
        assert page.status_badge.text() == tr("离线")

        page.set_device_connected(True)
        page._refresh.assert_called_once_with()
        assert page.status_badge.text() == tr("就绪")
    finally:
        page.close()
        qt_application.processEvents()


def test_screenshot_page_pips_and_arrows_update_current_image(tmp_path):
    _app = QApplication.instance() or QApplication([])
    paths = []
    for name, color in (
        ("first.png", Qt.GlobalColor.red),
        ("second.png", Qt.GlobalColor.green),
        ("third.png", Qt.GlobalColor.blue),
    ):
        path = tmp_path / name
        pixmap = QPixmap(80, 60)
        pixmap.fill(color)
        assert pixmap.save(str(path))
        paths.append(str(path))

    viewer = make_screenshot_page(paths)
    try:
        viewer.resize(760, 620)
        viewer.show()
        wait_for_stable_geometry(_app, (viewer, viewer._path_label))
        assert not viewer._pager.isHidden()
        assert viewer._pager.count() == viewer._view.count() == 3
        assert viewer._nav_label.text() == "1 / 3"

        viewer.navigate_next()
        wait_for_screenshot(viewer)
        assert viewer._current_idx == 1
        assert viewer._path_label.text() == "second.png"
        assert viewer._nav_label.text() == "2 / 3"
        assert viewer._pager.currentIndex() == viewer._view.currentIndex() == 1

        viewer._pager.setCurrentIndex(2)
        wait_for_screenshot(viewer)
        assert viewer._current_idx == 2
        assert viewer._path_label.text() == "third.png"
        assert viewer._nav_label.text() == "3 / 3"

        viewer.navigate_prev()
        wait_for_screenshot(viewer)
        assert viewer._current_idx == 1
        assert viewer._path_label.text() == "second.png"
    finally:
        close_screenshot_page(viewer)


def test_screenshot_page_refreshes_themed_icons(tmp_path):
    _app = QApplication.instance() or QApplication([])
    image_path = tmp_path / "shot.png"
    pixmap = QPixmap(120, 80)
    pixmap.fill(Qt.GlobalColor.green)
    assert pixmap.save(str(image_path))

    viewer = make_screenshot_page([str(image_path)])
    try:
        images = {}
        for theme in ("Light", "Dark"):
            BaseStyles.switch_theme(theme)
            _app.processEvents()
            actions = tuple(
                action for action in viewer._command_bar.actions() if not action.isSeparator()
            )
            assert actions
            assert all(not action.icon().isNull() for action in actions)
            images[theme] = tuple(action.icon().pixmap(16, 16).toImage() for action in actions)
        assert any(light != dark for light, dark in zip(images["Light"], images["Dark"]))
    finally:
        viewer.close()


def test_screenshot_page_actual_size_updates_zoom_label(tmp_path):
    _app = QApplication.instance() or QApplication([])
    image_path = tmp_path / "shot.png"
    pixmap = QPixmap(120, 80)
    pixmap.fill(Qt.GlobalColor.blue)
    assert pixmap.save(str(image_path))

    viewer = make_screenshot_page([str(image_path)])
    try:
        viewer._actual_size()

        assert viewer._fit_to_window is False
        assert viewer._zoom_label.text() == "100%"
    finally:
        viewer.close()


def test_pull_recorded_video_reports_pull_failure(tmp_path):
    model = ADBAdvanced()
    proc = SimpleNamespace(pid=11, poll=lambda: 0)
    started = _start_owned_recording(model, proc, batch="")

    with patch.object(model, "_run") as run:
        run.return_value = {"success": False, "error": "remote object does not exist"}

        result = ADBAdvanced.pull_recorded_video_async.__wrapped__(
            model,
            "device-1",
            started["remote_path"],
            str(tmp_path),
            started["filename"],
        )

    assert result["success"] is False
    assert result["device_ip"] == "device-1"
    assert "pull failed" in result["error"]
    run.assert_called_once()


def test_start_screen_record_starts_with_devnull_stderr():
    model = ADBAdvanced()
    fake_proc = SimpleNamespace(pid=4321, poll=lambda: None)

    with (
        patch.object(model, "_rec_procs") as procs,
        patch("models.adb_advanced.time.sleep"),
    ):
        procs.start.return_value = fake_proc
        result = ADBAdvanced.start_screen_record_async.__wrapped__(
            model, "device-1", "C:/tmp", duration=10, batch_id="b1"
        )

    assert result["success"] is True
    assert result["device_ip"] == "device-1"
    assert result["proc_pid"] == 4321
    assert result["filename"].startswith("record_device_1_")
    assert result["filename"].endswith(".mp4")
    assert result["remote_path"] == f"/sdcard/{result['filename']}"
    assert result["batch_id"] == "b1"
    procs.start.assert_called_once()
    assert procs.start.call_args.kwargs.get("stderr") == subprocess.DEVNULL


def test_start_screen_record_reports_immediate_exit():
    model = ADBAdvanced()
    fake_proc = SimpleNamespace(pid=123, poll=lambda: 1)

    with (
        patch.object(model, "_rec_procs") as procs,
        patch("models.adb_advanced.time.sleep"),
    ):
        procs.start.return_value = fake_proc
        result = ADBAdvanced.start_screen_record_async.__wrapped__(model, "device-1", "C:/tmp")

    assert result["success"] is False
    assert result["device_ip"] == "device-1"
    assert "exited immediately" in result["error"]


@pytest.mark.parametrize(
    "options",
    [
        {"duration": "30;echo injected"},
        {"duration": 0},
        {"duration": 3601},
        {"duration": 1.5},
        {"bitrate": "8000000;echo injected"},
        {"bitrate": "0"},
        {"width": "1080;echo injected", "height": "1920"},
        {"width": "1080", "height": "1920;echo injected"},
        {"width": "0", "height": "1920"},
        {"width": "1080"},
        {"height": "1920"},
    ],
)
def test_start_screen_record_rejects_invalid_parameters_before_process_start(options):
    model = ADBAdvanced()
    with (
        patch.object(model, "_rec_procs") as procs,
        patch("models.adb_advanced.time.sleep"),
    ):
        result = ADBAdvanced.start_screen_record_async.__wrapped__(
            model, "device-1", "C:/tmp", batch_id="record-batch", **options
        )

    assert result["success"] is False
    assert result["error"]
    assert result["device_ip"] == "device-1"
    assert result["batch_id"] == "record-batch"
    procs.start.assert_not_called()


def test_start_screen_record_normalizes_valid_numeric_parameters():
    model = ADBAdvanced()
    with (
        patch.object(model, "_rec_procs") as procs,
        patch("models.adb_advanced.time.sleep"),
    ):
        procs.start.return_value = SimpleNamespace(pid=123, poll=lambda: None)
        result = ADBAdvanced.start_screen_record_async.__wrapped__(
            model, "device-1", "C:/tmp", duration=" 0030 ",
            bitrate=" 08000000 ", width="01080", height="01920"
        )

    assert result["success"] is True
    cmd = procs.start.call_args.args[1]
    assert cmd[cmd.index("--time-limit") + 1] == "30"
    assert cmd[cmd.index("--bit-rate") + 1] == "8000000"
    assert cmd[cmd.index("--size") + 1] == "1080x1920"
    assert result["duration"] == 30


def test_settings_get_async_returns_value_alias():
    model = ADBAdvanced()

    with patch.object(model, "_run") as run:
        run.return_value = {
            "success": True,
            "output": "1",
            "device_ip": "device-1",
            "key": "show_touches",
        }

        result = ADBAdvanced.settings_get_async.__wrapped__(
            model,
            "device-1",
            "system",
            "show_touches",
        )

    assert result["value"] == "1"
    cancelled = run.call_args.kwargs["cancelled"]
    assert not cancelled()
    model.begin_shutdown()
    assert cancelled()
    run.assert_called_once_with(
        ["adb", "-s", "device-1", "shell", "settings", "get", "system", "show_touches"],
        timeout=30,
        shell=False,
        cancelled=cancelled,
        device_ip="device-1",
        key="show_touches",
    )


def test_capture_bugreport_reports_command_failure(tmp_path):
    model = ADBTesting()

    with (
        patch.object(model, "_run", return_value={"success": True, "output": "11"}),
        patch.object(model, "_run_bugreport_process", return_value={
            "success": False, "error": "bugreport crashed",
        }),
    ):
        result = ADBTesting.capture_bugreport_async.__wrapped__(
            model,
            "device-1",
            str(tmp_path),
            1,
        )

    assert result == {
        "device_ip": "device-1",
        "index": 1,
        "success": False,
        "message": "Bugreport failed: bugreport crashed",
    }


def test_safe_extract_zip_rejects_member_and_size_limits(tmp_path, monkeypatch):
    from utils import archive

    zip_path = tmp_path / "large.zip"
    target = tmp_path / "target"
    target.mkdir()
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("one.txt", "1")
        zf.writestr("two.txt", "2")

    monkeypatch.setattr(archive, "MAX_ARCHIVE_MEMBERS", 1)
    with zipfile.ZipFile(zip_path, "r") as zf:
        with pytest.raises(ValueError, match="too many members"):
            archive.safe_extract_zip(zf, target)

    monkeypatch.setattr(archive, "MAX_ARCHIVE_MEMBERS", 100)
    monkeypatch.setattr(archive, "MAX_ARCHIVE_BYTES", 1)
    with zipfile.ZipFile(zip_path, "r") as zf:
        with pytest.raises(ValueError, match="size is too large"):
            archive.safe_extract_zip(zf, target)


def test_safe_extract_zip_rejects_paths_outside_target(tmp_path):
    from utils.archive import safe_extract_zip

    zip_path = tmp_path / "bad.zip"
    target = tmp_path / "target"
    target.mkdir()
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("../evil.txt", "bad")

    with zipfile.ZipFile(zip_path, "r") as zf:
        try:
            safe_extract_zip(zf, target)
            rejected = False
        except ValueError:
            rejected = True

    assert rejected is True
    assert not (tmp_path / "evil.txt").exists()


def test_take_screenshot_prefers_exec_out_direct_path(tmp_path):
    model = ADBTesting()
    save_path = tmp_path / "shot.png"

    def write_png(_cmd, path, timeout=30, *, cancelled):
        assert not cancelled()
        assert path != str(save_path)
        image = QImage(4, 4, QImage.Format.Format_RGB32)
        image.fill(Qt.GlobalColor.red)
        assert image.save(path, "PNG")
        return CommandResult(success=True, output=path)

    with (
        patch("models.adb_testing.CommandRunner.run_to_file", side_effect=write_png),
        patch.object(model, "_run") as run,
    ):
        result = ADBTesting.take_screenshot_async.__wrapped__(
            model,
            "device-1",
            str(save_path),
        )

    assert result == {"success": True, "device_ip": "device-1", "screenshot_path": str(save_path)}
    run.assert_not_called()


def test_take_screenshot_rejects_invalid_png_without_repeating_capture(tmp_path):
    model = ADBTesting()
    save_path = tmp_path / "shot.png"

    def write_bad(_cmd, path, timeout=30, *, cancelled):
        with open(path, "wb") as image_file:
            image_file.write(b"not png")
        return CommandResult(success=True, output=path)

    with (
        patch("models.adb_testing.CommandRunner.run_to_file", side_effect=write_bad),
        patch.object(model, "_run") as run,
    ):
        result = ADBTesting.take_screenshot_async.__wrapped__(
            model,
            "device-1",
            str(save_path),
        )

    assert not result["success"]
    assert "incomplete" in result["error"]
    assert not save_path.exists()
    assert not list(tmp_path.glob(".adblab-shot-*"))
    run.assert_not_called()


def test_list_installed_packages_parses_command_output():
    model = ADBApp()

    with patch.object(model, "_run") as run:
        run.return_value = {
            "success": True,
            "output": "package:com.example.one\npackage:com.example.two\n",
            "device_ip": "device-1",
        }

        result = model.list_installed_packages("device-1", 3)

    assert result == {
        "device_ip": "device-1",
        "success": True,
        "packages": ["com.example.one", "com.example.two"],
        "index": 3,
    }


def test_file_explorer_worker_uses_command_runner_for_short_commands():
    worker = ADBWorker("device-1", ["shell", "ls", "/sdcard"])
    emitted = []
    worker.result_ready.connect(lambda output, failed: emitted.append((output, failed)))

    with patch("models.file_explorer_worker.CommandRunner.run") as run:
        run.return_value = CommandResult(success=True, output="Download\nPictures")

        worker.run()

    assert emitted == [("Download\nPictures", False)]
    run.assert_called_once_with(
        ["adb", "-s", "device-1", "shell", "ls", "/sdcard"],
        timeout=30,
        cancelled=worker._aborted.is_set,
    )
    assert not run.call_args.kwargs["cancelled"]()
    worker.abort()
    assert run.call_args.kwargs["cancelled"]()


def test_file_explorer_worker_passes_custom_timeout_to_command_runner():
    worker = ADBWorker("device-1", ["shell", "du", "-sh", "/sdcard"], timeout=120)
    emitted = []
    worker.result_ready.connect(lambda output, failed: emitted.append((output, failed)))

    with patch("models.file_explorer_worker.CommandRunner.run") as run:
        run.return_value = CommandResult(success=True, output="1G /sdcard")

        worker.run()

    assert emitted == [("1G /sdcard", False)]
    run.assert_called_once_with(
        ["adb", "-s", "device-1", "shell", "du", "-sh", "/sdcard"],
        timeout=120,
        cancelled=worker._aborted.is_set,
    )
    assert not run.call_args.kwargs["cancelled"]()
    worker.abort()
    assert run.call_args.kwargs["cancelled"]()


def test_file_explorer_worker_pre_aborted_does_not_run_dangerous_command():
    worker = ADBWorker("device-1", ["shell", "rm -rf '/sdcard/victim'"])
    emitted = []
    worker.result_ready.connect(lambda output, failed: emitted.append((output, failed)))
    worker.abort()

    with patch("models.file_explorer_worker.CommandRunner.run") as run:
        worker.run()

    run.assert_not_called()
    assert emitted == []


def test_file_explorer_worker_keeps_result_separate_from_thread_completion(qt_application):
    worker = ADBWorker("device-1", ["shell", "ls", "/sdcard"])
    results = []
    thread_completions = []
    worker.result_ready.connect(lambda output, failed: results.append((output, failed)))
    worker.finished.connect(lambda: thread_completions.append(True))

    with patch("models.file_explorer_worker.CommandRunner.run") as run:
        run.return_value = CommandResult(success=True, output="Pictures")
        worker.start()
        assert worker.wait(1000)
        qt_application.processEvents()

    assert results == [("Pictures", False)]
    assert thread_completions == [True]


class _FakeFileExplorerADBWorker(QObject):
    result_ready = Signal(str, bool)
    finished = Signal()
    instances = []

    def __init__(self, device_ip, args, timeout=30):
        super().__init__()
        self.device_ip = device_ip
        self.args = list(args)
        self.timeout = timeout
        self.running = False
        self.abort_calls = 0
        self.wait_calls = 0
        type(self).instances.append(self)

    def start(self):
        self.running = True

    def isRunning(self):
        return self.running

    def abort(self):
        self.abort_calls += 1
        self.running = False

    def wait(self, *_args):
        self.wait_calls += 1
        self.running = False
        return True

    def complete(self, output, error=False):
        self.running = False
        self.result_ready.emit(output, error)
        self.finished.emit()


class _FakeDirectoryListWorker(_FakeFileExplorerADBWorker):
    result_ready = Signal(object, bool)

    def __init__(self, device_ip, path, use_root):
        super().__init__(device_ip, ["shell", path])
        self.path = path
        self.use_root = use_root

    def complete(self, output, error=False):
        from services.file_explorer import DirectoryListing, parse_ls_output

        if not error:
            rows, targets = parse_ls_output(output)
            output = DirectoryListing(tuple(rows), targets)
        super().complete(output, error)


def test_file_explorer_refresh_carries_monotonic_request_identity(qt_application):
    _FakeFileExplorerADBWorker.instances = []
    with (
        patch.object(FileExplorerPage, "_refresh"),
        patch("gui.dialogs.file_explorer_list.DirectoryListWorker", _FakeDirectoryListWorker),
    ):
        dialog = FileExplorerPage(device_ip="device-1")

    try:
        with patch("gui.dialogs.file_explorer_list.DirectoryListWorker", _FakeDirectoryListWorker):
            FileExplorerPage._refresh(dialog)
            dialog.current_path = "/sdcard/next"
            FileExplorerPage._refresh(dialog)

        first, second = _FakeFileExplorerADBWorker.instances
        assert first.property("refreshRequestId") == 1
        assert first.property("requestedPath") == "/storage/emulated/0"
        assert second.property("refreshRequestId") == 2
        assert second.property("requestedPath") == "/sdcard/next"
        assert dialog._active_refresh == (2, "/sdcard/next")
        assert first.abort_calls == 1
    finally:
        dialog.close()
        qt_application.processEvents()


def test_file_explorer_ignores_stale_result_after_quick_navigation(qt_application):
    _FakeFileExplorerADBWorker.instances = []
    with (
        patch.object(FileExplorerPage, "_refresh"),
        patch("gui.dialogs.file_explorer_list.DirectoryListWorker", _FakeDirectoryListWorker),
    ):
        dialog = FileExplorerPage(device_ip="device-1")

    try:
        with patch("gui.dialogs.file_explorer_list.DirectoryListWorker", _FakeDirectoryListWorker):
            dialog._navigate("/sdcard/first")
            dialog._navigate("/sdcard/second")

        first, second = _FakeFileExplorerADBWorker.instances
        second.complete("-rw-r--r-- 1 shell shell 20 May 30 current.txt")
        qt_application.processEvents()
        current_status = dialog.status_bar.text()

        first.complete("-rw-r--r-- 1 shell shell 10 May 30 stale.txt")
        qt_application.processEvents()

        assert dialog.current_path == "/sdcard/second"
        assert dialog.history == ["/storage/emulated/0"]
        assert dialog.forward_stack == []
        assert dialog._file_name_at(1) == "current.txt"
        assert dialog.status_bar.text() == current_status
        assert current_status == "/sdcard/second  |  0 folders, 1 files"
        assert first not in dialog._workers
        assert second not in dialog._workers
    finally:
        dialog.close()
        qt_application.processEvents()


def test_file_explorer_failed_navigation_keeps_committed_path_and_history(qt_application):
    _FakeFileExplorerADBWorker.instances = []
    with patch("gui.dialogs.file_explorer_list.DirectoryListWorker", _FakeDirectoryListWorker):
        page = FileExplorerPage(device_ip="device-1")
        page._navigate("/data/denied")

    try:
        worker = _FakeFileExplorerADBWorker.instances[-1]
        assert page.current_path == "/storage/emulated/0"
        assert page.history == []

        worker.complete("Permission denied", True)
        qt_application.processEvents()

        assert page.current_path == "/storage/emulated/0"
        assert page.path_field.text() == "/storage/emulated/0"
        assert page.history == []
        assert page.forward_stack == []
        assert page.status_bar.text() == "Unable to open /data/denied"
        assert page.status_bar.toolTip() == "Permission denied"
    finally:
        page.close()
        qt_application.processEvents()


def test_file_explorer_back_history_commits_only_after_success(qt_application):
    with patch("gui.dialogs.file_explorer_list.DirectoryListWorker", _FakeDirectoryListWorker):
        page = FileExplorerPage(device_ip="device-1")
        page.current_path = "/sdcard/Documents"
        page.path_field.setText(page.current_path)
        page.history[:] = ["/storage/emulated/0"]
        page._sync_directory_controls()
        page._go_back()

    try:
        worker = _FakeFileExplorerADBWorker.instances[-1]
        assert page.current_path == "/sdcard/Documents"
        assert page.history == ["/storage/emulated/0"]
        assert page.forward_stack == []

        worker.complete("", False)
        qt_application.processEvents()

        assert page.current_path == "/storage/emulated/0"
        assert page.history == []
        assert page.forward_stack == ["/sdcard/Documents"]
    finally:
        page.close()
        qt_application.processEvents()


def test_file_explorer_dispose_disconnects_late_worker_ui(qt_application):
    _FakeFileExplorerADBWorker.instances = []
    with (
        patch.object(FileExplorerPage, "_refresh"),
        patch("gui.dialogs.file_explorer.ADBWorker", _FakeFileExplorerADBWorker),
    ):
        dialog = FileExplorerPage(device_ip="device-1")

    with patch("gui.dialogs.file_explorer.ADBWorker", _FakeFileExplorerADBWorker):
        worker = dialog._run_adb("shell", "ls /sdcard")
    dialog.status_bar.setText = Mock()
    queued_ui_callback = dialog._connect_worker_ui(
        worker,
        worker.result_ready,
        lambda output, error: dialog.status_bar.setText(output),
    )
    worker.start()

    assert dialog.request_dispose("test") is True

    # 模拟关闭事件发生前已排队、关闭后才被事件循环投递的界面回调。
    queued_ui_callback("queued result", False)
    worker.result_ready.emit("late result", False)
    qt_application.processEvents()

    assert dialog._closing is True
    assert dialog._disposed is True
    assert dialog._worker_ui_bindings == {}
    assert dialog._worker_lifecycle_handlers == {}
    assert worker.abort_calls == 1
    dialog.status_bar.setText.assert_not_called()
    dialog.deleteLater()
    qt_application.processEvents()


def test_file_explorer_async_dispose_emits_ready_after_worker_stops(qt_application):
    class SlowAbortWorker(_FakeFileExplorerADBWorker):
        def abort(self):
            self.abort_calls += 1

    with patch("gui.dialogs.file_explorer.ADBWorker", SlowAbortWorker):
        page = FileExplorerPage(device_ip="device-1")
        worker = page._run_adb("shell", "ls /sdcard")
    worker.start()
    emitted = []
    page.dispose_ready.connect(lambda: emitted.append(True))

    assert page.request_dispose("test") is False
    assert worker.abort_calls == 1
    assert emitted == []

    worker.running = False
    worker.finished.emit()
    qt_application.processEvents()
    qt_application.processEvents()

    assert page._disposed is True
    assert emitted == [True]
    page.deleteLater()
    qt_application.processEvents()


def test_file_explorer_deactivate_preserves_state_and_registers_shutdown_task(qt_application):
    with patch("gui.dialogs.file_explorer.ADBWorker", _FakeFileExplorerADBWorker):
        page = FileExplorerPage(device_ip="device-1")
        worker = page._run_adb("shell", "ls /sdcard")
    worker.start()
    page.current_path = "/sdcard/Documents"
    page.history[:] = ["/storage/emulated/0"]
    page._active = True

    page.deactivate("navigation")
    supervisor = Mock()
    task_ids = page.register_shutdown_tasks(
        supervisor,
        owner_id="workspace",
        task_prefix="file-session",
    )

    assert page._active is False
    assert page.current_path == "/sdcard/Documents"
    assert page.history == ["/storage/emulated/0"]
    assert task_ids == ("file-session-workers",)
    supervisor.register.assert_called_once()
    assert supervisor.register.call_args.kwargs["owner_id"] == "workspace"
    assert supervisor.register.call_args.kwargs["kind"] == "file_explorer_workers"

    assert page.request_dispose("test") is True
    page.deleteLater()
    qt_application.processEvents()


def test_file_explorer_transfer_failure_does_not_refresh():
    dialog = SimpleNamespace(device_ip="synthetic-file-device")
    dialog.status_bar = Mock()
    dialog._refresh = Mock()

    with patch("gui.dialogs.file_explorer_ops.report_feedback") as feedback:
        FileExplorerPage._on_transfer_done(dialog, "failed to copy", True, "Pulled demo.txt")

    feedback.assert_called_once()
    assert feedback.call_args.kwargs["level"] == "error"
    assert feedback.call_args.args[3] == "failed to copy"
    dialog.status_bar.setText.assert_called_once_with("Failed: failed to copy")
    dialog._refresh.assert_not_called()


def test_file_explorer_file_operation_failure_does_not_show_success():
    dialog = SimpleNamespace(device_ip="synthetic-file-device")
    dialog.status_bar = Mock()
    dialog._refresh = Mock()

    with patch("gui.dialogs.file_explorer_ops.report_feedback") as feedback:
        FileExplorerPage._on_file_op_done(dialog, "Permission denied", True, "Deleted demo.txt")

    feedback.assert_called_once()
    assert feedback.call_args.kwargs["level"] == "error"
    assert feedback.call_args.args[3] == "Permission denied"
    dialog.status_bar.setText.assert_called_once_with("Failed: Permission denied")
    dialog._refresh.assert_not_called()


@pytest.mark.ui
def test_transfer_worker_uses_process_runner_for_streaming_push(tmp_path, qt_application):
    class FakeStdout:
        def __init__(self):
            self.lines = iter(["pushed file\n", ""])

        def readline(self):
            return next(self.lines)

    proc = Mock()
    proc.stdout = FakeStdout()
    proc.poll.return_value = 0
    proc.wait.return_value = 0

    worker = TransferWorker("device-1", ["push", "demo.txt", "/sdcard/demo.txt"], cwd=str(tmp_path))
    progress = []
    finished = []
    worker.progress.connect(progress.append)
    worker.result_ready.connect(
        lambda message, failed, local: finished.append((message, failed, local))
    )

    with (
        patch.object(worker._process_runner, "start", return_value=proc) as start,
        patch.object(worker._process_runner, "stop") as stop,
    ):
        worker.run()

    start.assert_called_once_with(
        worker._process_key,
        ["adb", "-s", "device-1", "push", "demo.txt", "/sdcard/demo.txt"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        cwd=str(tmp_path),
        text=True,
        encoding="utf-8",
        errors="ignore",
        bufsize=1,
    )
    stop.assert_called_once_with(worker._process_key, timeout=0)
    assert progress == ["pushed file"]
    assert finished == [("pushed file", False, "/sdcard/demo.txt")]


def test_transfer_worker_pre_aborted_does_not_start_process(tmp_path):
    worker = TransferWorker(
        "device-1",
        ["push", "local.apk", "/sdcard/target.apk"],
        cwd=str(tmp_path),
    )
    progress = []
    finished = []
    worker.progress.connect(progress.append)
    worker.result_ready.connect(
        lambda message, failed, local: finished.append((message, failed, local))
    )
    worker.abort()

    with patch.object(worker._process_runner, "start") as start:
        worker.run()

    start.assert_not_called()
    assert progress == []
    assert finished == []


def test_file_explorer_ls_result_prefills_rows_without_insert_loop():
    from PySide6.QtTest import QSignalSpy

    _app = QApplication.instance() or QApplication([])
    dialog = FileExplorerPage(device_ip="synthetic")
    dialog.current_path = "/sdcard"
    dialog.search_field.setText("readme")
    model = dialog.table.model()
    reset = QSignalSpy(model.modelReset)
    inserts = QSignalSpy(model.rowsInserted)
    changes = QSignalSpy(model.dataChanged)
    try:
        dialog._on_ls_result("""
total 8
drwxr-xr-x 2 shell shell 4096 May 30 DCIM
-rw-r--r-- 1 shell shell 1024 May 30 readme.txt
""", False)
        assert reset.count() == 1
        assert inserts.count() == changes.count() == 0
        assert model.rowCount() == 3 and model.columnCount() == 4
        assert dialog.table.updatesEnabled() and dialog.table.isEnabled()
        assert dialog.table.horizontalHeader().isSortIndicatorShown()
        assert [model.index(0, col).data() for col in range(4)] == ["Folder", "..", "-", "-"]
        assert model.index(0, 0).data(Qt.ItemDataRole.AccessibleTextRole) == "Folder"
        assert {model.index(row, dialog.NAME_COL).data()
                for row in range(model.rowCount()) if not dialog.table.isRowHidden(row)
                } == {"..", "readme.txt"}
        assert dialog.status_bar.text() == "/sdcard  |  1 folders, 1 files"
    finally:
        dialog.close()


def test_file_explorer_table_moves_type_first_and_hides_row_numbers():
    _app = QApplication.instance() or QApplication([])
    with patch.object(FileExplorerPage, "_refresh"):
        dialog = FileExplorerPage(device_ip="device-1")

    try:
        assert dialog.table.model().headerData(0, Qt.Orientation.Horizontal) == "Type"
        assert dialog.table.model().headerData(1, Qt.Orientation.Horizontal) == "Name"
        assert dialog.table.verticalHeader().isVisible() is False
        assert dialog.NAME_COL == 1
        assert dialog._file_type_icon_name("demo.apk", "APK") == "android-logo.svg"
        assert dialog._file_type_icon_name("photo.png", "PNG") == "file-png.svg"
        assert dialog._file_type_icon_name("movie.mp4", "MP4") == "file-video.svg"
        assert dialog._file_type_icon_name("notes.txt", "TXT") == "file-txt.svg"
    finally:
        dialog.close()


def test_adb_bridge_shell_uses_command_runner():
    bridge = ADBBridge(path="adb.exe")

    with patch("core.adb_bridge.CommandRunner.run") as run:
        run.return_value = CommandResult(success=True, output="ok")

        result = bridge.shell("wm size", device_id="device-1")

    assert result.output == "ok"
    run.assert_called_once_with(["adb.exe", "-s", "device-1", "shell", "wm size"], timeout=15)


def test_adb_bridge_shell_input_falls_back_to_bounded_command():
    bridge = ADBBridge(path="adb.exe")

    with (
        patch.object(bridge, "_input_session") as input_session,
        patch("core.adb_bridge.CommandRunner.run") as run,
    ):
        run.return_value = CommandResult(success=True, output="")
        input_session.return_value.warm.return_value = False
        result = bridge.shell_input("keyevent 3", device_id="device-1")

    assert result is True
    input_session.assert_called_once_with("device-1")
    run.assert_called_once_with(
        ["adb.exe", "-s", "device-1", "shell", "input keyevent 3"], timeout=15
    )


def test_adb_bridge_shell_input_prefers_persistent_session():
    bridge = ADBBridge(path="adb.exe")
    session = Mock()
    session.send.return_value = True

    with (
        patch.object(bridge, "_input_session", return_value=session),
        patch("core.adb_bridge.CommandRunner.run") as run,
    ):
        result = bridge.shell_input("keyevent 3", device_id="device-1")

    assert result is True
    session.send.assert_called_once_with("keyevent 3")
    run.assert_not_called()


def test_adb_bridge_close_input_sessions_closes_and_removes_sessions():
    bridge = ADBBridge(path="adb.exe")
    session_1 = Mock()
    session_2 = Mock()
    bridge._input_sessions = {"device-1": session_1, "device-2": session_2}

    bridge.close_input_sessions("device-1")

    session_1.close.assert_called_once()
    session_2.close.assert_not_called()
    assert "device-1" not in bridge._input_sessions
    assert "device-2" in bridge._input_sessions

    bridge.close_input_sessions()

    session_2.close.assert_called_once()
    assert bridge._input_sessions == {}


def test_adb_advanced_input_uses_persistent_shell_bridge():
    model = ADBAdvanced()
    model._adb_bridge = Mock()
    model._adb_bridge.shell_input.return_value = True

    result = ADBAdvanced.input_tap_async.__wrapped__(model, "device-1", 10, 20)

    assert result == {"success": True, "device_ip": "device-1", "x": 10, "y": 20}
    model._adb_bridge.shell_input.assert_called_once_with("tap 10 20", device_id="device-1")


def test_adb_advanced_input_failure_is_reported():
    model = ADBAdvanced()
    model._adb_bridge = Mock()
    model._adb_bridge.shell_input.side_effect = OSError("adb died")

    result = ADBAdvanced.input_keyevent_async.__wrapped__(model, "device-1", "3")

    assert result["success"] is False
    assert result["device_ip"] == "device-1"
    assert result["keycode"] == "3"
    assert result["error"] == "adb died"


def test_adb_advanced_shutdown_stops_recording_and_input_sessions():
    model = ADBAdvanced()
    model._rec_procs = Mock()
    model._adb_bridge = Mock()

    model.shutdown()

    model._rec_procs.stop_all.assert_called_once()
    model._adb_bridge.close_input_sessions.assert_called_once_with(None)


def test_adb_advanced_reboot_mode_reports_timeout_as_unknown():
    model = ADBAdvanced()

    with patch.object(model, "_run") as run:
        run.return_value = {"success": False, "error": "Timeout(3s)", "device_ip": "device-1"}

        result = ADBAdvanced.reboot_mode_async.__wrapped__(model, "device-1", "recovery")

    assert result["success"] is False
    assert result["mode"] == "recovery"
    assert "unknown" in result["error"]
    assert result["requires_refresh"] is True
    run.assert_called_once_with(
        ["adb", "-s", "device-1", "reboot", "recovery"],
        timeout=30, device_ip="device-1", mode="recovery",
    )


def test_quick_setting_batches_animation_commands_into_one_shell():
    model = ADBAdvanced()

    with patch.object(model, "_run") as run:
        run.return_value = {"success": True, "device_ip": "device-1"}

        result = ADBSystemMixin.quick_setting_async.__wrapped__(model, "device-1", "anim_off")

    assert result == {"success": True, "device_ip": "device-1", "action": "anim_off"}
    run.assert_called_once_with(
        [
            "adb",
            "-s",
            "device-1",
            "shell",
            "settings put global animator_duration_scale 0 && "
            "settings put global transition_animation_scale 0 && "
            "settings put global window_animation_scale 0",
        ],
        device_ip="device-1",
        action="anim_off",
    )


def test_disable_package_commands_keep_global_and_user_scopes_distinct():
    model = SimpleNamespace(_run=Mock(return_value={"success": True}))

    ADBSystemMixin.disable_package_async.__wrapped__(
        model,
        "device-1",
        "com.example.app",
    )

    model._run.assert_called_once_with(
        ["adb", "-s", "device-1", "shell", "pm", "disable", "com.example.app"],
        device_ip="device-1",
        package="com.example.app",
    )

    model._run.reset_mock()
    ADBSystemMixin.disable_package_user_async.__wrapped__(
        model,
        "device-1",
        "com.example.app",
    )

    model._run.assert_called_once_with(
        ["adb", "-s", "device-1", "shell", "pm", "disable-user", "com.example.app"],
        device_ip="device-1",
        package="com.example.app",
    )


def test_emu_sms_validation_rejects_newlines_before_adb():
    model = SimpleNamespace(_run=Mock(return_value={"success": True}))

    text_result = ADBSystemMixin.emu_sms_send_async.__wrapped__(
        model, "device-1", "555-1234", "first\nsecond"
    )
    sender_result = ADBSystemMixin.emu_sms_send_async.__wrapped__(
        model, "device-1", "555\r1234", "hello"
    )

    assert text_result == {
        "success": False,
        "device_ip": "device-1",
        "error": "SMS text cannot contain line breaks",
    }
    assert sender_result == {
        "success": False,
        "device_ip": "device-1",
        "error": "Invalid sender number",
    }
    model._run.assert_not_called()


@pytest.mark.parametrize("success", [True, False])
def test_emu_call_uses_gsm_console_command_and_preserves_result(success):
    outcome = {"success": success, "output": "OK" if success else "KO: unavailable"}
    model = SimpleNamespace(_run=Mock(return_value=outcome))

    result = ADBSystemMixin.emu_call_async.__wrapped__(model, "emulator-5554", "5551234")

    model._run.assert_called_once_with(
        ["adb", "-s", "emulator-5554", "emu", "gsm", "call", "5551234"],
        device_ip="emulator-5554",
        number="5551234",
    )
    assert result == outcome


def test_emu_call_validation_rejects_newlines_before_adb():
    model = SimpleNamespace(_run=Mock(return_value={"success": True}))

    result = ADBSystemMixin.emu_call_async.__wrapped__(model, "device-1", "555\n1234")

    assert result == {
        "success": False,
        "device_ip": "device-1",
        "error": "Invalid phone number",
    }
    model._run.assert_not_called()


def test_adb_input_session_writes_input_command_to_stdin():
    proc = Mock()
    proc.stdin = Mock()
    proc.poll.return_value = None
    runner = Mock()
    runner.start.return_value = proc

    with patch("core.adb_bridge.ProcessRunner", return_value=runner):
        session = ADBInputSession("adb.exe", "device-1")
        assert session.send("keyevent 3") is True

    runner.start.assert_called_once()
    assert runner.start.call_args.args[:2] == (
        session._key,
        ["adb.exe", "-s", "device-1", "shell"],
    )
    proc.stdin.write.assert_called_once_with("input keyevent 3\n")
    proc.stdin.flush.assert_called_once()


def test_adb_input_session_returns_false_when_process_cannot_start():
    runner = Mock()
    runner.start.side_effect = OSError("boom")

    with patch("core.adb_bridge.ProcessRunner", return_value=runner):
        session = ADBInputSession("adb.exe", "device-1")
        assert session.send("keyevent 3") is False


def test_adb_bridge_devices_parses_command_runner_output():
    bridge = ADBBridge(path="adb.exe")

    with patch("core.adb_bridge.CommandRunner.run") as run:
        run.return_value = CommandResult(
            success=True,
            output="List of devices attached\ndevice-1\tdevice\ndevice-2\toffline",
        )

        devices = bridge.devices()

    assert devices == [["device-1", "device"], ["device-2", "offline"]]
    run.assert_called_once_with(["adb.exe", "devices"], timeout=15)


def test_testing_model_current_package_uses_shared_detector():
    model = ADBTesting()

    with patch("models.adb_testing.detect_current_package") as detect:
        detect.return_value = {
            "success": True,
            "device_ip": "device-1",
            "package_name": "com.example.app",
        }

        package_name = model._get_current_package("device-1")

    assert package_name == "com.example.app"
    cancelled = detect.call_args.kwargs["cancelled"]
    detect.assert_called_once_with("device-1", timeout=15, deadline=None, cancelled=cancelled)
    assert not cancelled()
    model.begin_shutdown()
    assert cancelled()


@pytest.mark.ui
def test_kill_monkey_stops_owned_process_after_remote_confirmation(qt_application):
    model = ADBTesting()
    assert model.prepare_monkey_batch("device-1", "owned-batch")
    state = model._monkey_batches["device-1"]
    state.running = state.finished = True
    lease = state.lease = MonkeyProcessLease()
    proc = Mock()
    proc.poll.return_value = None
    proc.wait.return_value = 0
    model._procs._procs["device-1_monkey"] = proc

    with patch.object(model, "_run", return_value={
        "success": True, "output": f"ADBLAB_MONKEY_STOPPED_{lease.token}\n",
    }) as run:
        try:
            result = model.kill_monkey_async.__wrapped__(model, "device-1", 1, "owned-batch")

            assert result == {
                "device_ip": "device-1", "index": 1, "batch_id": "owned-batch",
                "success": True, "message": "Monkey process stopped", "already_stopped": False,
            }
            proc.terminate.assert_called_once()
            assert model._procs._procs == {}
            assert lease.released and state.lease is None
            assert "device-1" not in model._monkey_batches
            command = run.call_args.args[0]
            assert command[:4] == ["adb", "-s", "device-1", "shell"]
            assert lease.path in command[4]
            again = model.kill_monkey_async.__wrapped__(model, "device-1", 1, "owned-batch")
            assert again["success"] and again["already_stopped"]
            assert run.call_count == 1
        finally:
            model.shutdown()
            model.deleteLater()


@pytest.mark.ui
def test_kill_monkey_without_owned_batch_is_idempotent_without_remote_commands(qt_application):
    model = ADBTesting()

    with patch.object(model, "_run") as run:
        try:
            result = model.kill_monkey_async.__wrapped__(model, "device-1", 1, "missing-batch")

            assert result == {
                "device_ip": "device-1", "index": 1, "batch_id": "missing-batch",
                "success": True, "message": "Monkey is not running", "already_stopped": True,
            }
            run.assert_not_called()
        finally:
            model.shutdown()
            model.deleteLater()


@pytest.mark.ui
@pytest.mark.parametrize("error", ["", "device offline"])
def test_kill_monkey_preserves_unconfirmed_lease_without_local_process(qt_application, error):
    model = ADBTesting()
    assert model.prepare_monkey_batch("device-1", "owned-batch")
    state = model._monkey_batches["device-1"]
    state.running = state.finished = True
    lease = state.lease = MonkeyProcessLease()
    with patch.object(model, "_run", return_value={"success": False, "error": error}) as run:
        try:
            result = model.kill_monkey_async.__wrapped__(model, "device-1", 1, "owned-batch")

            assert result == {
                "device_ip": "device-1", "index": 1, "batch_id": "owned-batch",
                "success": False, "message": "Monkey stop is not confirmed",
                "already_stopped": False,
            }
            assert model._monkey_batches["device-1"] is state
            assert state.lease is lease and not lease.released
            with pytest.raises(RuntimeError, match="cleanup is not confirmed"):
                model.assert_cleanup_complete()
        finally:
            run.return_value = {"success": True,
                                "output": f"ADBLAB_MONKEY_STOPPED_{lease.token}\n"}
            model.shutdown()
            model.assert_cleanup_complete()
            model.deleteLater()


@pytest.fixture
def isolated_log_service():
    """隔离日志服务的进程级单例，避免停止状态在测试用例之间传播。"""
    previous_instance = LogService._instance
    LogService._instance = None
    service = LogService()
    try:
        yield service
    finally:
        if service._state == service._STATE_ACCEPTING:
            service.shutdown()
        LogService._instance = previous_instance


def test_log_service_shutdown_rejects_background_thread_without_deadlock(isolated_log_service):
    _app = QApplication.instance() or QApplication([])
    service = isolated_log_service
    service.log("INFO", "shutdown sentinel")
    errors = []

    def shutdown_from_worker():
        try:
            service.shutdown()
        except Exception as exc:
            errors.append(exc)

    thread = threading.Thread(target=shutdown_from_worker, daemon=True)
    thread.start()
    thread.join(timeout=0.5)

    assert not thread.is_alive()
    assert len(errors) == 1
    assert isinstance(errors[0], RuntimeError)
    service._buffer_lock.lock()
    try:
        assert [entry[1:] for entry in service._buffer] == [("INFO", "shutdown sentinel")]
    finally:
        service._buffer_lock.unlock()


def test_log_service_worker_thread_log_flushes_on_owner_thread(isolated_log_service):
    _app = QApplication.instance() or QApplication([])
    service = isolated_log_service
    service._flush_buffer()
    sentinel = "worker-thread-flush-sentinel"
    emitted = []
    owner_thread_id = threading.get_ident()
    service.log_received.connect(
        lambda level, message: emitted.append((level, message, threading.get_ident()))
    )

    thread = threading.Thread(target=lambda: service.log("INFO", sentinel), daemon=True)
    thread.start()
    thread.join(timeout=0.5)
    service._flush_buffer()

    assert ("INFO", sentinel, owner_thread_id) in emitted


def test_log_service_emits_batch_before_compat_single_signals(isolated_log_service):
    _app = QApplication.instance() or QApplication([])
    service = isolated_log_service
    service._flush_buffer()
    batch_emitted = []
    singles = []
    service.logs_received.connect(lambda records: batch_emitted.append(records))
    service.log_received.connect(lambda level, message: singles.append((level, message)))

    service.log("INFO", "batched-1")
    service.log("WARNING", "batched-2")
    service._flush_buffer()

    assert [(level, message) for _ts, level, message in batch_emitted[-1]] == [
        ("INFO", "batched-1"),
        ("WARNING", "batched-2"),
    ]
    assert singles[-2:] == [("INFO", "batched-1"), ("WARNING", "batched-2")]


def _start_owned_recording(model, proc, batch="b1"):
    with patch.object(model._rec_procs, "start", return_value=proc):
        return ADBAdvanced.start_screen_record_async.__wrapped__(
            model, "device-1", "C:/tmp", duration=10, batch_id=batch
        )


def test_recording_pull_waits_for_owned_process_natural_exit(tmp_path):
    from pathlib import Path

    model = ADBAdvanced()
    exited = threading.Event()
    waiting = threading.Event()
    pulled = threading.Event()
    proc = SimpleNamespace(pid=11, poll=lambda: 0 if exited.is_set() else None)
    started = _start_owned_recording(model, proc)
    result = []
    def poll():
        waiting.set()
        return 0 if exited.is_set() else None
    proc.poll = poll
    def run(command, **_kwargs):
        pulled.set()
        if command[3] == "pull":
            Path(command[-1]).write_bytes(b"complete video")
        elif "stat " in command[-1]:
            return {"success": True, "output": str(len(b"complete video"))}
        return {"success": True}
    with patch.object(model, "_run", side_effect=run):
        worker = threading.Thread(target=lambda: result.append(
            ADBAdvanced.pull_recorded_video_async.__wrapped__(
                model, "device-1", started["remote_path"], str(tmp_path),
                started["filename"], batch_id="b1",
            )
        ))
        worker.start()
        try:
            assert waiting.wait(1)
            assert not pulled.is_set()
        finally:
            exited.set()
            worker.join(2)
    assert not worker.is_alive()
    assert result[0]["success"] is True


def test_recording_stop_timeout_cannot_become_success_from_local_exit():
    model = ADBAdvanced()
    proc = SimpleNamespace(pid=11, poll=lambda: None)
    _start_owned_recording(model, proc)
    with (
        patch.object(model, "_run", return_value={"success": False, "error": "Timeout(30s)"}),
        patch.object(model._rec_procs, "stop", return_value=0) as stop,
    ):
        result = ADBAdvanced.stop_screen_record_async.__wrapped__(model, "device-1", "b1")
    assert result["success"] is False
    assert "Timeout" in result["error"]
    stop.assert_called_once()


@pytest.mark.parametrize("failure", ["exit", "timeout", "shutdown"])
def test_recording_incomplete_or_cancelled_never_pulls_or_removes_remote(failure):
    model = ADBAdvanced()
    proc = SimpleNamespace(pid=11, poll=lambda: None)
    started = _start_owned_recording(model, proc)
    if failure == "exit":
        proc.poll = lambda: 1
    elif failure == "timeout":
        model._record_sessions["device-1"].deadline = 0
    else:
        model.begin_shutdown()
    with patch.object(model, "_run") as run, patch.object(model._rec_procs, "stop") as stop:
        result = ADBAdvanced.pull_recorded_video_async.__wrapped__(
            model, "device-1", started["remote_path"], "C:/tmp", started["filename"], "b1"
        )
    assert result["success"] is False
    assert bool(result.get("cancelled")) == (failure == "shutdown")
    run.assert_not_called()
    stop.assert_called_once()


def test_recording_old_batch_cannot_stop_or_pull_new_process():
    model = ADBAdvanced()
    started = _start_owned_recording(model, SimpleNamespace(pid=11, poll=lambda: None))
    with patch.object(model, "_run") as run, patch.object(model._rec_procs, "stop") as stop:
        stopped = ADBAdvanced.stop_screen_record_async.__wrapped__(model, "device-1", "old")
        pulled = ADBAdvanced.pull_recorded_video_async.__wrapped__(
            model, "device-1", started["remote_path"], "C:/tmp", started["filename"], "old"
        )
    assert stopped["success"] is pulled["success"] is False
    run.assert_not_called()
    stop.assert_not_called()


def test_recording_stop_waits_for_natural_exit_after_sigint():
    model = ADBAdvanced()
    exited = threading.Event()
    signalled = threading.Event()
    proc = SimpleNamespace(pid=11, poll=lambda: 0 if exited.is_set() else None)
    _start_owned_recording(model, proc)
    results = []
    def run(*_args, **_kwargs):
        signalled.set()
        return {"success": True}
    with (
        patch.object(model, "_run", side_effect=run),
        patch.object(model._rec_procs, "stop") as stop,
    ):
        worker = threading.Thread(target=lambda: results.append(
            ADBAdvanced.stop_screen_record_async.__wrapped__(model, "device-1", "b1")
        ))
        worker.start()
        try:
            assert signalled.wait(1)
            assert not results
            stop.assert_not_called()
        finally:
            exited.set()
            worker.join(2)
    assert not worker.is_alive()
    assert results[0]["success"] is True


def test_recording_shutdown_interrupts_completion_wait():
    model = ADBAdvanced()
    waiting = threading.Event()
    proc = SimpleNamespace(pid=11, poll=lambda: None)
    started = _start_owned_recording(model, proc)
    def poll():
        waiting.set()
        return None
    proc.poll = poll
    results = []
    with patch.object(model, "_run") as run, patch.object(model._rec_procs, "stop"):
        worker = threading.Thread(target=lambda: results.append(
            ADBAdvanced.pull_recorded_video_async.__wrapped__(
                model, "device-1", started["remote_path"], "C:/tmp", started["filename"], "b1"
            )
        ))
        worker.start()
        try:
            assert waiting.wait(1)
        finally:
            model.begin_shutdown()
            worker.join(2)
    assert not worker.is_alive()
    assert results[0]["cancelled"] is True
    run.assert_not_called()


def test_recording_start_submits_background_save_once_without_duration_timer():
    from controllers._media import ADBMediaMixin
    from services.screen_record import ScreenRecordUseCase

    records = ScreenRecordUseCase()
    records.start("device-1", "b1", "C:/tmp", 10)
    controller = SimpleNamespace(screen_records=records, _emit_operation=Mock(), _auto_pull=Mock())
    with patch("PySide6.QtCore.QTimer.singleShot") as timer:
        ADBMediaMixin._process_start_screen_record_result(controller, {
            "success": True, "device_ip": "device-1", "batch_id": "b1",
            "remote_path": "/sdcard/video.mp4", "filename": "video.mp4", "duration": 10,
        })
    timer.assert_not_called()
    controller._auto_pull.assert_called_once_with("device-1", "b1")


@pytest.mark.parametrize("success,error,refresh", [
    (True, "", True), (False, "device offline", False), (False, "timeout", True),
])
def test_reboot_mode_submission_and_failure_are_not_replayed(success, error, refresh):
    model = ADBAdvanced()
    with patch.object(model, "_run", return_value={"success": success, "error": error}) as run:
        result = ADBAdvanced.reboot_mode_async.__wrapped__(model, "device-1", "system")
    assert result["success"] is success
    assert result["requires_refresh"] is refresh
    assert run.call_count == 1
    assert run.call_args.args[0] == ["adb", "-s", "device-1", "reboot"]
    if success:
        assert "submitted" in result["output"]


@pytest.mark.parametrize("success,error,refresh", [
    (True, "", True),
    (False, "Reboot result unknown after timeout; check device status before retrying", True),
    (False, "device offline", False),
])
def test_reboot_mode_controller_reports_submission_or_unknown_and_refreshes(
    success, error, refresh,
):
    from controllers._device import ADBDeviceMixin

    controller = SimpleNamespace(
        signals=QObject(),
        _refresh_devices_background=Mock(),
        _emit_operation=Mock(),
    )
    with patch("controllers._device.QTimer.singleShot") as timer:
        ADBDeviceMixin._process_reboot_mode_result(controller, {
            "success": success, "device_ip": "device-1", "mode": "recovery",
            "error": error, "requires_refresh": refresh,
        })
    assert timer.call_count == int(refresh)
    if refresh:
        timer.assert_called_once_with(
            10_000, controller.signals, controller._refresh_devices_background,
        )
    operation, reported_success, message = controller._emit_operation.call_args.args
    assert operation == "reboot_mode" and reported_success is success
    assert ("submitted" in message) if success else (error in message)
    controller._refresh_devices_background.assert_not_called()


def test_recording_failed_stop_prevents_pull_even_after_cleanup_exit_zero():
    model = ADBAdvanced()
    exited = threading.Event()
    started = _start_owned_recording(
        model, SimpleNamespace(pid=11, poll=lambda: 0 if exited.is_set() else None),
    )
    def cleanup(*_args):
        exited.set()
        return 0
    with (
        patch.object(
            model, "_run", return_value={"success": False, "error": "signal timeout"},
        ) as run,
        patch.object(model._rec_procs, "stop", side_effect=cleanup),
    ):
        stopped = ADBAdvanced.stop_screen_record_async.__wrapped__(model, "device-1", "b1")
        saved = ADBAdvanced.pull_recorded_video_async.__wrapped__(
            model, "device-1", started["remote_path"], "C:/tmp", started["filename"], "b1"
        )
    assert stopped["success"] is saved["success"] is False
    assert saved["error"] == "signal timeout"
    assert run.call_count == 1


def test_recording_stop_before_start_registration_waits_for_same_batch():
    model = ADBAdvanced()
    waiting = threading.Event()
    exited = threading.Event()
    results = []
    original_wait = model._shutdown_started.wait
    def wait(timeout=None):
        waiting.set()
        return original_wait(timeout)
    def run(*_args, **_kwargs):
        exited.set()
        return {"success": True}
    with (
        patch.object(model._shutdown_started, "wait", side_effect=wait),
        patch.object(model, "_run", side_effect=run) as command,
    ):
        worker = threading.Thread(target=lambda: results.append(
            ADBAdvanced.stop_screen_record_async.__wrapped__(model, "device-1", "b1")
        ))
        worker.start()
        try:
            assert waiting.wait(1)
            command.assert_not_called()
            _start_owned_recording(
                model, SimpleNamespace(pid=11, poll=lambda: 0 if exited.is_set() else None),
            )
            worker.join(2)
        finally:
            model.begin_shutdown()
            worker.join(2)
    assert not worker.is_alive()
    assert results[0]["success"] is True
    assert command.call_count == 1



def test_recording_duplicate_stop_cannot_bypass_pending_device_verdict():
    model = ADBAdvanced()
    proc = SimpleNamespace(pid=11, poll=lambda: None)
    _start_owned_recording(model, proc)
    session = model._record_sessions["device-1"]
    session.stop_pending = True
    proc.poll = lambda: 0
    with patch.object(model, "_run") as run:
        result = ADBAdvanced.stop_screen_record_async.__wrapped__(model, "device-1", "b1")
    assert result["success"] is False
    assert "pending" in result["error"]
    run.assert_not_called()



def test_two_recording_waits_do_not_starve_unrelated_long_transfer():
    model = ADBAdvanced()
    model.long_pool.setMaxThreadCount(2)
    entered = {"batch-a": threading.Event(), "batch-b": threading.Event()}
    transferred = threading.Event()
    original_wait = model._wait_recording_complete

    def wait(session):
        entered[session.batch_id].set()
        return original_wait(session)

    def run(cmd, **_kwargs):
        if "push" in cmd:
            transferred.set()
        return {"success": True}

    with (
        patch.object(model, "_wait_recording_complete", side_effect=wait),
        patch.object(model, "_run", side_effect=run),
        patch.object(model._rec_procs, "stop"),
    ):
        try:
            for index, batch in enumerate(entered):
                device = f"device-{index}"
                with patch.object(model._rec_procs, "start", return_value=SimpleNamespace(
                    pid=10 + index, poll=lambda: None,
                )):
                    started = ADBAdvanced.start_screen_record_async.__wrapped__(
                        model, device, "C:/tmp", duration=30, batch_id=batch,
                    )
                model.pull_recorded_video_async(
                    device, started["remote_path"], "C:/tmp", started["filename"], batch,
                )
            assert all(event.wait(2) for event in entered.values())
            model.push_file_async("device-extra", "C:/tmp/demo.txt", "/sdcard/demo.txt")
            assert transferred.wait(2), "Recording waits starved an unrelated long transfer"
        finally:
            model.begin_shutdown()
            assert model.long_pool.waitForDone(2000)
            record_pool = getattr(model, "_record_pool", None)
            if record_pool is not None:
                assert record_pool.waitForDone(2000)



def test_recording_owned_pool_shutdown_waits_for_running_and_queued_tasks():
    model = ADBAdvanced()
    model._record_pool.setMaxThreadCount(1)
    entered = threading.Event()
    release = threading.Event()
    drained = threading.Event()
    calls = []

    def wait(session):
        calls.append(session.batch_id)
        entered.set()
        assert release.wait(2)
        return {"success": False, "cancelled": True, "error": "Model is shutting down"}

    def drain():
        model.wait_for_commands()
        drained.set()

    waiter = threading.Thread(target=drain)
    with (
        patch.object(model, "_wait_recording_complete", side_effect=wait),
        patch.object(model._rec_procs, "stop"),
        patch.object(model, "_run") as run,
    ):
        try:
            for index in range(2):
                device = f"device-{index}"
                with patch.object(model._rec_procs, "start", return_value=SimpleNamespace(
                    pid=10 + index, poll=lambda: None,
                )):
                    started = ADBAdvanced.start_screen_record_async.__wrapped__(
                        model, device, "C:/tmp", duration=30, batch_id=f"batch-{index}",
                    )
                model.pull_recorded_video_async(
                    device, started["remote_path"], "C:/tmp", started["filename"],
                    f"batch-{index}",
                )
            assert entered.wait(2)
            model.begin_shutdown()
            waiter.start()
            assert not drained.wait(0.1), "Model released before its recording task returned"
            release.set()
            waiter.join(2)
            assert drained.is_set()
            assert calls == ["batch-0"]
            assert model._record_pool.activeThreadCount() == 0
            run.assert_not_called()
        finally:
            release.set()
            model.begin_shutdown()
            if waiter.ident is not None:
                waiter.join(2)
            assert model._record_pool.waitForDone(2000)


def test_logcat_write_failure_keeps_device_identity(monkeypatch):
    model = ADBAdvanced.__new__(ADBAdvanced)
    model._run_readonly = lambda *_args, **_kwargs: {"success": True, "output": "line"}
    monkeypatch.setattr(
        "models.adb_advanced.atomic_write_text", Mock(side_effect=OSError("disk full")),
    )

    result = ADBAdvanced.logcat_filtered_async.__wrapped__(
        model, "device-1", "log.txt",
    )

    assert result["success"] is False
    assert result["device_ip"] == "device-1"
    assert result["log_path"] == "log.txt"
    assert "disk full" in result["error"]


@pytest.mark.parametrize("method, args, message", [
    ("grant_permission", ("android.permission.CAMERA",), "Error: permission denied"),
    ("revoke_permission", ("android.permission.CAMERA",), "Security exception: rejected"),
    ("disable_package", (), "Failure [protected]"),
    ("disable_package_user", (), "Error: bad user"),
    ("enable_package", (), "Package other.app new state: enabled"),
    ("force_stop", (), "Error: permission denied"),
])
def test_system_actions_reject_failed_or_wrong_target_receipts(method, args, message):
    model = SimpleNamespace(_run=Mock(return_value={"success": True, "output": message}))
    action = getattr(ADBSystemMixin, method + "_async").__wrapped__
    result = action(model, "test-device", "com.example.app", *args)
    assert not result["success"] and result["error"]
    assert "_reply_stderr" not in result
    model._run.assert_called_once()
