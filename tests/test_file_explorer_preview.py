"""文件预览的版本判断、像素归属和真实请求生命周期回归。"""

import ntpath
import re
import shlex
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QSize, Qt, QThread, qInstallMessageHandler
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtTest import QTest

from gui.features.file_explorer.image import FileExplorerImagePreview
from services import file_explorer as service

pytestmark = pytest.mark.ui


def test_preview_resize_fit_is_debounced(qt_application):
    preview = FileExplorerImagePreview()
    preview.resize(400, 300)
    preview.show()
    qt_application.processEvents()
    source = QPixmap(1200, 1200)
    source.fill(Qt.GlobalColor.red)
    calls = []
    original = preview._fit_image_to_viewport

    def counted(pixmap):
        calls.append(pixmap.size())
        return original(pixmap)

    preview._fit_image_to_viewport = counted
    preview.set_image_source(source, "demo.png")
    QTest.qWait(10)
    calls.clear()

    preview.resize(390, 300)
    preview.resize(380, 300)
    QTest.qWait(30)
    assert calls == []
    QTest.qWait(80)
    assert len(calls) == 1
    preview.close()


def test_preview_uses_full_android_path_for_colon_filename(qt_application, monkeypatch):
    from gui.features.file_explorer import FileExplorerPage
    from models.file_explorer_worker import ADBWorker

    monkeypatch.setattr(ADBWorker, "start", lambda _worker: None)
    monkeypatch.setattr(service, "os", SimpleNamespace(path=ntpath), raising=False)
    page = FileExplorerPage(device_ip="device-test")
    observed = []
    monkeypatch.setattr(page._view_controller, "_view_image", lambda *args: observed.append(args))
    try:
        page.current_path = "/data/local/tmp"
        page._view_controller._view_file("C:photo.png", is_image=True)
        assert observed == [("C:photo.png", "/data/local/tmp/C:photo.png")]
    finally:
        page.close()


def test_real_decoder_completion_advances_nested_preview_stages(qt_application, monkeypatch):
    """前一线程的排队终态内创建真实解码线程，完成后必须在 GUI 收口。"""
    from gui.features.file_explorer import FileExplorerPage
    from models.file_explorer_worker import ADBWorker, TransferWorker
    from tests.ui_geometry_helpers import wait_until

    completion_threads = []

    def stat(worker):
        worker.result_ready.emit("unsupported stat", True)
        worker.finished.emit()

    def pull(worker):
        image = QImage(24, 16, QImage.Format.Format_RGB32)
        image.fill(0xFF123456)
        assert image.save(worker.args[-1])
        worker.result_ready.emit("OK", False, worker.args[-1])
        worker.finished.emit()

    monkeypatch.setattr(ADBWorker, "start", stat)
    monkeypatch.setattr(TransferWorker, "start", pull)
    page = FileExplorerPage(device_ip="device-test")
    show = page._show_image_preview

    def displayed(*args):
        completion_threads.append(QThread.currentThread())
        show(*args)

    monkeypatch.setattr(page, "_show_image_preview", displayed)
    try:
        for index in range(12):
            page._view_image(f"image{index}.png", f"/image{index}.png")
            wait_until(
                qt_application,
                lambda: page.preview_stack.currentWidget() is page.preview_image
                and not page._workers,
            )
        assert len(completion_threads) == 12
        assert all(thread == qt_application.thread() for thread in completion_threads)
        assert not page._transfers.is_running()
    finally:
        page.close()


@pytest.mark.parametrize("preview_state", ["empty", "pending", "displayed"])
def test_closing_image_preview_releases_fluent_image(qt_application, preview_state):
    preview = FileExplorerImagePreview()
    if preview_state != "empty":
        image = QImage(32, 24, QImage.Format.Format_RGB32)
        image.fill(0xFF336699)
        preview.set_image_source(QPixmap.fromImage(image), "photo.png")
        assert preview._fit_timer.isActive()
        if preview_state == "displayed":
            preview._refit_image()
            assert not preview.image_label.image.isNull()

    messages = []
    previous_handler = qInstallMessageHandler(
        lambda _kind, _context, message: messages.append(message),
    )
    try:
        for _ in range(2):
            preview.release_image_source()
            qt_application.processEvents()
            assert preview.image_label.image.isNull()
            assert preview.image_label.size() == QSize(0, 0)
            assert preview._source_pixmap.isNull()
            assert not preview._fit_timer.isActive()
        assert not [message for message in messages if "Negative sizes" in message]
    finally:
        qInstallMessageHandler(previous_handler)


def test_remote_version_retains_exact_size_and_subsecond_changes():
    first = service.parse_preview_version(
        "102401|345|2026-09-13 12:30:00.123456789 +0800|2026-09-13 12:30:00.234567891 +0800\n"
    )
    next_size = service.parse_preview_version(
        "102449|345|2026-09-13 12:30:00.123456789 +0800|2026-09-13 12:30:00.234567891 +0800\n"
    )
    next_time = service.parse_preview_version(
        "102401|345|2026-09-13 12:30:00.123456790 +0800|2026-09-13 12:30:00.234567892 +0800\n"
    )
    assert first is not None
    assert first.size == 102401
    assert first != next_size
    assert first != next_time


@pytest.mark.parametrize("output", [
    "", "stat: bad format", "102401|345|%y|%z",
    "102401|345|2026-09-13 12:30:00 +0800|2026-09-13 12:30:00 +0800",
    "102401|345|2026-09-13 12:30:00.000000000 +0800|2026-09-13 12:30:00.000000000 +0800",
    "-1|345|2026-09-13 12:30:00.123456789 +0800|2026-09-13 12:30:00.234567891 +0800",
])
def test_unverifiable_remote_version_disables_cache(output):
    assert service.parse_preview_version(output) is None


def test_remote_version_command_quotes_path_as_single_argument():
    command = service.preview_version_command("/sdcard/a 'quote'; $(touch x).png")
    args = shlex.split(command)
    assert args == ["stat", "-c", "%s|%i|%y|%z", "-L", "--", "/sdcard/a 'quote'; $(touch x).png"]


def _version(size=100):
    return service.PreviewVersion(size, 23, "mtime", "ctime")


def test_preview_cache_evicts_by_bytes_and_rejects_stale_versions():
    from gui.features.file_explorer.preview_tasks import PreviewImageCache

    cache = PreviewImageCache(max_bytes=128)
    image = QImage(4, 4, QImage.Format.Format_RGB32)
    image.fill(0xFF123456)
    keys = [("device-a", f"/{name}.png", False, 0) for name in "abc"]
    cache.add(keys[0], _version(), image)
    cache.add(keys[1], _version(), image)
    assert not cache.get(keys[0], _version()).isNull()
    cache.add(keys[2], _version(), image)
    assert cache.get(keys[1], _version()).isNull()
    assert not cache.get(keys[0], _version()).isNull()
    assert cache.get(keys[0], _version(101)).isNull()
    assert cache.size_bytes <= 128
    cache.clear()
    assert cache.size_bytes == 0
    assert cache.get(keys[2], _version()).isNull()


def test_preview_cache_does_not_own_oversized_or_unversioned_images():
    from gui.features.file_explorer.preview_tasks import PreviewImageCache

    cache = PreviewImageCache(max_bytes=63)
    key = ("device-a", "/a.png", False, 0)
    image = QImage(4, 4, QImage.Format.Format_RGB32)
    image.fill(0xFF123456)
    cache.add(key, _version(), image)
    assert cache.size_bytes == 0
    cache = PreviewImageCache(max_bytes=1024)
    cache.add(key, None, image)
    assert cache.get(key, None).isNull()
    assert cache.size_bytes == 0


def test_image_reader_decodes_on_worker_and_preserves_original_dimensions(
    qt_application, tmp_path, monkeypatch,
):
    from gui.features.file_explorer import preview_tasks as tasks

    path = tmp_path / "large.png"
    image = QImage(3000, 1000, QImage.Format.Format_RGB32)
    image.fill(0xFF123456)
    assert image.save(str(path))
    factory = tasks.QImageReader
    threads = []

    def reader(path):
        threads.append(QThread.currentThread())
        return factory(path)

    monkeypatch.setattr(tasks, "QImageReader", reader)
    worker = tasks.PreviewReadWorker(str(path))
    worker.start()
    assert worker.wait(3000)
    assert threads and all(thread != qt_application.thread() for thread in threads)
    assert worker.image.size().width() == 2048
    assert worker.native_size.width() == 3000
    assert worker.native_size.height() == 1000
    assert not worker.error


def test_cancelled_decode_discards_pixels(qt_application, monkeypatch, tmp_path):
    from gui.features.file_explorer import preview_tasks as tasks

    entered = threading.Event()
    release = threading.Event()

    class Reader(tasks.QImageReader):
        def __init__(self, path):
            super().__init__(path)

        def size(self):
            return QImage(4, 4, QImage.Format.Format_RGB32).size()

        def read(self):
            entered.set()
            assert release.wait(3)
            return QImage(4, 4, QImage.Format.Format_RGB32)

    monkeypatch.setattr(tasks, "QImageReader", Reader)
    path = tmp_path / "cancel.png"
    image = QImage(4, 4, QImage.Format.Format_RGB32)
    image.fill(0xFF123456)
    assert image.save(str(path))
    worker = tasks.PreviewReadWorker(str(path))
    worker.start()
    try:
        assert entered.wait(3)
        worker.abort()
    finally:
        release.set()
        assert worker.wait(3000)
    assert worker.image.isNull()


def _until(app, predicate, timeout=3):
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        app.processEvents()
        QThread.msleep(1)
    app.processEvents()
    assert predicate()


@pytest.fixture
def preview_io(qt_application, tmp_path, monkeypatch, request):
    from core.exec import CommandResult
    from gui.features.file_explorer import FileExplorerPage
    from gui.features.file_explorer.preview_tasks import PreviewReadWorker
    from models import file_explorer_worker as workers

    source = tmp_path / "source.png"
    width, height = getattr(request, "param", (24, 16))
    image = QImage(width, height, QImage.Format.Format_RGB32)
    image.fill(0xFF112233)
    assert image.save(str(source))
    content = source.read_bytes()
    state = SimpleNamespace(
        pulls=[], commands=[], reads=[], processes=[], decodes=[], block="",
        copy_entered=threading.Event(),
        content=content, link_version=None,
        release=threading.Event(), cleanup_error=False, version=(
            f"{len(content)}|345|2026-09-13 12:30:00.123456789 +0800|"
            "2026-09-13 12:30:00.234567891 +0800"
        ),
    )

    def run_to_file(cmd, output_path, *, cancelled, **kwargs):
        assert cmd[:4] == ["adb", "-s", "device-preview", "exec-out"]
        if "ADBLAB_LIST_END_" in cmd[-1]:
            marker = re.search(r"ADBLAB_LIST_END_[a-f0-9]+", cmd[-1])[0].encode()
            Path(output_path).write_bytes(b"ADBLAB_LIST_V1\0" + marker)
            return CommandResult(success=True)
        marker = re.search(r"ADBLAB_PULL_END_[a-f0-9]+", cmd[-1])[0].encode()
        state.reads.append(cmd[-1])
        if "cat --" not in cmd[-1]:
            assert "printf FILE" in cmd[-1]
            Path(output_path).write_bytes(b"FILE" + marker)
            return CommandResult(success=True)
        state.pulls.append(tuple(cmd))
        process = SimpleNamespace(read_entered=threading.Event(), stopped=threading.Event())
        state.processes.append(process)
        process.read_entered.set()
        if state.block == "pull":
            deadline = time.monotonic() + 3
            while not state.release.wait(0.005):
                if cancelled():
                    process.stopped.set()
                    return CommandResult(success=False, error="Cancelled")
                assert time.monotonic() < deadline
        version = re.search(r"ADBLAB_PREVIEW_[a-f0-9]+", cmd[-1])
        trailer = b""
        if version:
            assert cmd[-1].count("stat -c") == 2 and cmd[-1].count("-L --") == 2
            assert cmd[-1].index("stat -c") < cmd[-1].index("cat --") < cmd[-1].rindex("stat -c")
            trailer = version[0].encode() + state.version.encode()
        Path(output_path).write_bytes(state.content + trailer + marker)
        return CommandResult(success=True)

    def run(cmd, *, timeout=30, cancelled=None, **kwargs):
        state.commands.append(tuple(cmd))
        shell = cmd[-1]
        if "stat -c" in shell:
            if state.link_version is not None and "-L" not in shlex.split(shell):
                return CommandResult(success=True, output=state.link_version)
            return CommandResult(success=True, output=state.version)
        if "dd if=" in shell:
            state.copy_entered.set()
            if state.block == "copy":
                deadline = time.monotonic() + 3
                while not state.release.wait(0.005):
                    if cancelled and cancelled():
                        return CommandResult(success=False, error="Cancelled")
                    assert time.monotonic() < deadline
            return CommandResult(success=True, output="copied")
        if shell.startswith("ls -la"):
            return CommandResult(success=True, output="")
        assert "rm -" in shell
        if state.cleanup_error:
            return CommandResult(success=False, error="offline")
        return CommandResult(success=True, output="")

    monkeypatch.setattr(workers.CommandRunner, "run_to_file", run_to_file)
    monkeypatch.setattr(workers.CommandRunner, "run", run)
    start_decode = PreviewReadWorker.start

    def decode(worker):
        state.decodes.append(worker.path)
        start_decode(worker)

    monkeypatch.setattr(PreviewReadWorker, "start", decode)
    page = FileExplorerPage(device_ip="device-preview")
    yield page, state
    state.release.set()
    for process in state.processes:
        process.stopped.set()
    page.request_dispose()
    _until(qt_application, lambda: page._disposed)


def _image_visible(page):
    return page.preview_stack.currentWidget() is page.preview_image


@pytest.mark.parametrize("preview_io", [(1080, 2400)], indirect=True)
def test_scaled_preview_displays_native_dimensions_on_first_read_and_cache(
    preview_io, qt_application,
):
    page, state = preview_io
    for _ in range(2):
        page._view_file("photo.png", True)
        _until(qt_application, lambda: _image_visible(page) and not page._workers)
        assert page.preview_image._source_pixmap.height() == 2048
        assert page.preview_image.image_info.text() == "1080x2400  |  photo.png"
        assert page.preview_image.image_info.accessibleDescription() == "1080x2400  |  photo.png"
        page._close_preview()
    assert len(state.pulls) == 1
    assert len(state.decodes) == 1


@pytest.mark.parametrize("root", [False, True])
def test_image_preview_checks_file_type_in_the_only_content_request(
    preview_io, qt_application, root,
):
    page, state = preview_io
    page.root_cb.setChecked(root)
    page._view_file("photo.png", True)
    _until(qt_application, lambda: _image_visible(page) and not page._workers)
    [read] = state.reads
    assert "[ -f " in read and " ] && cat -- " in read and "ADBLAB_PULL_END_" in read
    assert "find " not in read and "readlink" not in read
    assert ("adblab-preview-" in read) is root
    assert sum(command[-1].count("stat -c") for command in state.commands + state.pulls) == 2
    assert sum("stat -c" in command[-1] for command in state.commands) == (2 if root else 0)
    assert len(state.pulls) == len(state.decodes) == 1


def test_reopening_same_remote_image_reuses_download_and_decode(preview_io, qt_application):
    page, state = preview_io
    page._view_file("photo.png", True)
    _until(qt_application, lambda: _image_visible(page) and not page._workers)
    page._close_preview()
    page._view_file("photo.png", True)
    _until(qt_application, lambda: _image_visible(page) and not page._workers)
    assert len(state.pulls) == 1
    assert len(state.decodes) == 1
    assert sum(command[-1].count("stat -c") for command in state.commands + state.pulls) == 3
    assert sum("stat -c" in command[-1] for command in state.commands) == 1

    state.version = state.version.replace("123456789", "123456790")
    page._close_preview()
    page._view_file("photo.png", True)
    _until(qt_application, lambda: _image_visible(page) and not page._workers)
    assert len(state.pulls) == 2
    assert len(state.decodes) == 2


def test_linked_image_cache_tracks_target_changes(preview_io, qt_application, tmp_path):
    """链接自身未变、同名目标被替换，重新打开时不能继续显示旧像素。"""
    page, state = preview_io
    state.link_version = state.version.replace("|345|", "|123|")
    page._view_file("alias.png", True)
    _until(qt_application, lambda: _image_visible(page) and not page._workers)
    assert page.preview_image._source_pixmap.toImage().pixelColor(0, 0).name() == "#112233"
    page._close_preview()
    replacement = tmp_path / "new.png"
    image = QImage(24, 16, QImage.Format.Format_RGB32)
    image.fill(0xFF445566)
    assert image.save(str(replacement))
    state.content = replacement.read_bytes()
    state.version = f"{len(state.content)}|346|" + state.version.split("|", 2)[2]
    page._view_file("alias.png", True)
    _until(qt_application, lambda: _image_visible(page) and not page._workers)
    assert page.preview_image._source_pixmap.toImage().pixelColor(0, 0).name() == "#445566"
    assert len(state.pulls) == len(state.decodes) == 2


def test_repeated_click_joins_pending_preview_and_close_cancels_pull(preview_io, qt_application):
    page, state = preview_io
    state.block = "pull"
    page._view_file("photo.png", True)
    _until(
        qt_application, lambda: bool(state.processes) and state.processes[0].read_entered.is_set(),
    )
    first_request = page._preview_request_id
    page._view_file("photo.png", True)
    assert page._preview_request_id == first_request
    page._close_preview()
    _until(qt_application, lambda: not page._workers)
    assert len(state.pulls) == 1
    assert state.processes[0].stopped.is_set()
    assert not page._preview_active
    assert not page._view_controller._temporary_files


def test_root_cancel_without_result_still_cleans_owned_original_target(preview_io, qt_application):
    page, state = preview_io
    state.block = "copy"
    page.root_cb.setChecked(True)
    page._view_file("photo.png", True)
    _until(qt_application, state.copy_entered.is_set)
    page.root_cb.setChecked(False)
    page.request_dispose()
    _until(qt_application, lambda: page._disposed)
    copies = [command for command in state.commands if "dd if=" in command[-1]]
    cleanups = [command for command in state.commands if "rm -" in command[-1]]
    assert len(copies) == len(cleanups) == 1
    assert not state.pulls
    assert cleanups[0][2] == "device-preview"
    assert cleanups[0][-1].startswith("su -c ")
    assert "/data/local/tmp/photo.png" not in copies[0][-1]
    assert "adblab-preview-" in copies[0][-1]
    assert "adblab-preview-" in cleanups[0][-1]
    assert not page._view_controller._temporary_files


@pytest.mark.parametrize("version", ["²", "3" * 21])
def test_invalid_stat_size_does_not_block_cache_recheck_or_disposal(
    preview_io, qt_application, version,
):
    page, state = preview_io
    page._view_file("photo.png", True)
    _until(qt_application, lambda: _image_visible(page) and not page._workers)
    page._close_preview()
    state.version = version + "|" + state.version.split("|", 1)[1]
    page._view_file("photo.png", True)
    _until(qt_application, lambda: bool(state.commands) and not page._workers)
    assert not page._transfers.is_running()
    assert len(state.pulls) == 2 and _image_visible(page)
    assert service.parse_preview_version(state.version) is None
    assert page.request_dispose() and page._disposed


def test_preview_terminal_error_releases_own_request(preview_io, qt_application, monkeypatch):
    page, state = preview_io

    def fail(*_args):
        raise ValueError("invalid metadata")

    monkeypatch.setattr(page._view_controller, "_pull_ready", fail)
    page._view_file("photo.png", True)
    _until(qt_application, lambda: bool(state.pulls) and not page._workers)
    assert not page._transfers.is_running()
    assert not page._view_controller._temporary_files
    assert page.request_dispose() and page._disposed


def test_unavailable_metadata_downloads_again(preview_io, qt_application):
    page, state = preview_io
    state.version = "stat: bad format"
    for _ in range(2):
        page._view_file("photo.png", True)
        _until(qt_application, lambda: _image_visible(page) and not page._workers)
        page._close_preview()
    assert len(state.pulls) == 2


def test_remote_cleanup_failure_is_recorded_as_warning(
    preview_io, qt_application, monkeypatch,
):
    page, state = preview_io
    state.cleanup_error = True
    records = []
    logger = SimpleNamespace(log=lambda level, message: records.append((level, message)))
    monkeypatch.setattr("gui.features.file_explorer.view.LogService", lambda: logger)
    page.root_cb.setChecked(True)
    page._view_file("photo.png", True)
    _until(qt_application, lambda: _image_visible(page) and not page._workers)
    assert len(records) == 1
    assert records[0][0] == "WARNING"
    assert "清理失败" in records[0][1]
    assert "device-preview" not in records[0][1]


def test_temporary_file_cleanup_failure_keeps_retry_and_warning(monkeypatch):
    from gui.features.file_explorer.view import FileExplorerView

    view = FileExplorerView(SimpleNamespace())
    view._temporary_files.add("preview.png")
    records = []
    logger = SimpleNamespace(log=lambda level, message: records.append((level, message)))
    monkeypatch.setattr("gui.features.file_explorer.view.LogService", lambda: logger)

    def locked(path):
        raise PermissionError("file in use")

    monkeypatch.setattr("gui.features.file_explorer.view.os.remove", locked)
    view._remove_temporary_file("preview.png")
    assert "preview.png" in view._temporary_files
    assert len(records) == 1 and records[0][0] == "WARNING"
    assert "重试" in records[0][1]


@pytest.mark.parametrize("boundary", ["refresh", "reconnect"])
def test_refresh_or_reconnect_invalidates_preview_cache(preview_io, qt_application, boundary):
    page, state = preview_io
    page._view_file("photo.png", True)
    _until(qt_application, lambda: _image_visible(page) and not page._workers)
    if boundary == "refresh":
        page._refresh()
        _until(qt_application, lambda: not page._workers)
    else:
        page.set_device_connected(False)
        page.set_device_connected(True)
    page._view_file("photo.png", True)
    _until(qt_application, lambda: _image_visible(page) and not page._workers)
    assert len(state.pulls) == 2
    assert len(state.decodes) == 2


def test_file_row_keeps_raw_metadata_independent_of_rounded_size(qt_application):
    from gui.features.file_explorer import FileExplorerPage

    page = FileExplorerPage(device_ip="device-preview")
    page._on_ls_result(
        "-rw-r--r-- 1 shell shell 102401 2026-09-13 12:30 photo.png", False,
    )
    row = next(i for i in range(page.table.rowCount()) if page._file_name_at(i) == "photo.png")
    assert page.table.model().index(row, page.SIZE_COL).data() == "100.0 KB"
    entry = page.table.model().index(row, page.NAME_COL).data(Qt.ItemDataRole.UserRole)
    assert entry.size == 102401


def test_single_pull_cleanup_failure_is_diagnostic_after_close(
    preview_io, qt_application, monkeypatch, tmp_path,
):
    page, state = preview_io
    state.block = "copy"
    state.cleanup_error = True
    records = []
    monkeypatch.setattr(
        "core.log_service.LogService.log",
        lambda self, level, message: records.append((level, message)),
    )
    monkeypatch.setattr("gui.features.file_explorer.ops.report_feedback", lambda *a, **k: None)
    monkeypatch.setattr(
        "gui.features.file_explorer.ops.FileExplorerOps._global_save_dir",
        staticmethod(lambda: str(tmp_path)),
    )
    monkeypatch.setattr(
        "gui.features.file_explorer.ops.QFileDialog.getSaveFileName",
        lambda *args: (str(tmp_path / "download.png"), ""),
    )
    page.root_cb.setChecked(True)
    page._pull_file("photo.png")
    _until(qt_application, state.copy_entered.is_set)
    page.request_dispose()
    _until(qt_application, lambda: page._disposed)
    assert any(level == "WARNING" and "清理失败" in message for level, message in records)
