"""文本预览字节完整性、后台保存及资源归属回归。"""

import errno
import os
import shlex
import shutil
import stat
import subprocess
import threading
from pathlib import Path

import pytest

from core.exec import CommandResult
from services import file_explorer as service


@pytest.fixture
def resolved_text_target(monkeypatch):
    """生命周期测试只替换设备字节响应，仍经生产目标身份解析与验证。"""
    from models import file_explorer_worker as workers

    def install(target):
        def capture(argv, output_path, **kwargs):
            assert argv[3:-1] == ["exec-out"]
            assert "readlink -f" in argv[-1]
            Path(output_path).write_bytes(b"ADBLAB_TARGET:" + target.encode() + b"\n:END")
            return CommandResult(success=True)

        monkeypatch.setattr(workers.CommandRunner, "run_to_file", capture)

    return install


@pytest.mark.parametrize("payload", [
    b"    line one\r\nline two \r\n", b"\xef\xbb\xbf text\r\n", b"first\rsecond\r",
    b"mixed\r\nline\nend\r", b"", "a\u2029b".encode(),
])
def test_unedited_text_round_trip_preserves_every_byte(payload):
    preview = service.decode_text_preview(payload, 2 * 1024 * 1024)
    assert preview.editable
    qt_text = preview.text.replace("\r\n", "\n").replace("\r", "\n")
    assert preview.encode(qt_text, modified=False) == payload


@pytest.mark.parametrize("payload", [b"x" + b" " * 32, b"x" * 32 + b"\n", b"x" * 31 + b"\xe4\xb8"])
def test_raw_byte_overflow_disables_editing_even_when_decode_shrinks(payload):
    preview = service.decode_text_preview(payload, 32)
    assert not preview.editable
    with pytest.raises(ValueError):
        preview.encode("replacement", modified=True)


def test_invalid_utf8_preview_cannot_be_saved():
    preview = service.decode_text_preview(b"abc\xffdef", 32)
    assert not preview.editable
    assert "abc" in preview.text and "def" in preview.text


@pytest.mark.parametrize(("original", "expected"), [
    (b"\xef\xbb\xbfa\r\nb\r\n", b"\xef\xbb\xbfchanged\r\nb\r\n"),
    (b"a\rb\r", b"changed\rb\r"),
    (b"a\nb\n", b"changed\nb\n"),
])
def test_edited_text_retains_bom_and_original_newline_style(original, expected):
    preview = service.decode_text_preview(original, 1024)
    assert preview.encode("changed\nb\n", modified=True) == expected


def test_text_reader_preserves_raw_bytes_and_removes_local_temporary_file(monkeypatch):
    from models import file_explorer_worker as workers

    payload = b"    line\r\nend \r\n"
    paths = []

    def capture(command, output_path, **kwargs):
        assert command[:4] == ["adb", "-s", "test-device", "exec-out"]
        assert "head -c 33" in command[-1]
        assert not kwargs["cancelled"]()
        paths.append(Path(output_path))
        Path(output_path).write_bytes(payload + shlex.split(command[-1])[-1].encode())
        return CommandResult(success=True)

    monkeypatch.setattr(workers.CommandRunner, "run_to_file", capture)
    worker = workers.TextReadWorker("test-device", "/notes.txt", False, 32)
    results = []
    decoded = []
    worker.result_ready.connect(lambda value, error: results.append((value, error)))
    worker.decoded_ready.connect(decoded.append)
    worker.run()
    assert results == [(payload, False)]
    assert decoded and "line" in decoded[0].text
    assert paths and all(not path.exists() for path in paths)


@pytest.mark.ui
@pytest.mark.parametrize("use_root", [False, True])
def test_text_reader_preserves_mixed_newlines_on_legacy_shell(monkeypatch, use_root):
    from core import exec as execution
    from core.adb_transport import ExecutionResult
    from models.file_explorer_worker import TextReadWorker

    payload = b"\xef\xbb\xbf  LF\nCRLF\r\nCR\rNUL\0end\xff"
    paths = []
    worker = TextReadWorker("synthetic-device", "/notes.txt", use_root, 128)

    def capture(command, timeout, cancelled, *, stdout_sink):
        assert not cancelled()
        raw = payload + worker._completion_marker
        if command[3] == "shell":
            raw = raw.replace(b"\n", b"\r\n")
        stdout_sink.write(raw)
        paths.append(Path(stdout_sink.name))
        return ExecutionResult(returncode=0)

    monkeypatch.setattr(execution, "resolve_command", lambda command: command)
    monkeypatch.setattr(execution, "adb_runtime", lambda: None)
    monkeypatch.setattr(execution, "native_capture", capture)
    results = []
    worker.result_ready.connect(lambda *args: results.append(args))
    worker.run()
    assert results == [(payload, False)]
    assert paths and all(not path.exists() for path in paths)


@pytest.mark.parametrize("use_root", [False, True])
@pytest.mark.parametrize("outcome", ["success", "push_failed", "cancelled", "publish_failed"])
def test_save_uses_bounded_arguments_and_cleans_only_owned_staging(
    monkeypatch, resolved_text_target, use_root, outcome,
):
    from models import file_explorer_worker as workers

    payload = b"  content\r\n" * 12000
    calls = []
    uploads = []
    worker = workers.TextSaveWorker("original-device", "/link.txt", payload, use_root)
    resolved_text_target("/actual/file.txt")

    def command(argv, **kwargs):
        calls.append((argv, kwargs))
        assert argv[:3] == ["adb", "-s", "original-device"]
        assert len(" ".join(argv)) < 4096
        if argv[3] == "push":
            uploads.append(Path(argv[4]))
            assert uploads[-1].read_bytes() == payload
            if outcome == "cancelled":
                worker.abort()
            return CommandResult(success=outcome != "push_failed", error="push failure")
        shell = argv[-1]
        if "mv " in shell:
            assert "cp -p " in shell
            assert "/actual/file.txt" in shell
            assert "/link.txt" not in shell
            return CommandResult(success=outcome != "publish_failed", error="publish failure")
        return CommandResult(success=True)

    monkeypatch.setattr(workers.CommandRunner, "run", command)
    results = []
    worker.result_ready.connect(lambda output, failed: results.append((output, failed)))
    worker.run()

    assert uploads and all(not path.exists() for path in uploads)
    cleanup = [(args[-1], kw) for args, kw in calls if "rm -f " in args[-1]]
    assert cleanup and all("adblab-save-" in shell for shell, _ in cleanup)
    assert all(kw.get("cancelled") is None for _, kw in cleanup)
    assert all("rm -rf" not in shell for shell, _ in cleanup)
    published = any("mv " in args[-1] for args, _ in calls)
    assert published == (outcome in {"success", "publish_failed"})
    if outcome == "cancelled":
        assert not results
    else:
        assert results and results[-1][1] == (outcome != "success")


@pytest.mark.ui
@pytest.mark.parametrize("payload", [
    b"    first\r\nlast \r\n", b"\xef\xbb\xbfhello\r\n", b"mixed\r\nsecond\nthird\r",
])
def test_page_unedited_save_sends_original_bytes(qt_application, monkeypatch, payload):
    from gui.features.file_explorer import FileExplorerPage

    page = FileExplorerPage(device_ip="original-device")
    saved = []
    monkeypatch.setattr(page, "_save_to_device", lambda name, content, path: saved.append(content))
    try:
        page._view_controller._show_text_viewer("text.txt", payload, False, "/text.txt")
        page._save_preview_to_device()
        assert saved == [payload]
    finally:
        page.close()


@pytest.mark.ui
@pytest.mark.parametrize(
    "payload", [b"x" + b" " * (2 * 1024 * 1024), b"invalid\xff"], ids=["truncated", "invalid"],
)
def test_page_incomplete_or_invalid_preview_refuses_programmatic_save(
    qt_application, monkeypatch, payload,
):
    from gui.features.file_explorer import FileExplorerPage

    page = FileExplorerPage(device_ip="original-device")
    saved = []
    monkeypatch.setattr(page, "_save_to_device", lambda *args: saved.append(args))
    try:
        page._view_controller._show_text_viewer("text.txt", payload, False, "/text.txt")
        page._save_preview_to_device()
        assert page.preview_text_edit.isReadOnly()
        assert not page.preview_save_device_btn.isEnabled()
        assert not saved
    finally:
        page.close()


def test_cancel_during_remote_reservation_still_attempts_owned_cleanup(
    monkeypatch, resolved_text_target,
):
    from models import file_explorer_worker as workers

    worker = workers.TextSaveWorker("original-device", "/text.txt", b"text", False)
    cleanup = []
    resolved_text_target("/text.txt")

    def run(argv, **kwargs):
        command = argv[-1]
        if "mkdir " in command:
            worker.abort()
            return CommandResult(success=False, outcome="cancelled")
        cleanup.append(command)
        assert kwargs.get("cancelled") is None
        return CommandResult(success=True)

    monkeypatch.setattr(workers.CommandRunner, "run", run)
    worker.run()
    assert cleanup and "rm -f " in cleanup[0]


@pytest.mark.parametrize("outcome", [
    "failed", "cancelled", "missing-end", "missing-output", "oversized",
])
def test_target_resolution_failure_stops_before_staging_and_cleans_capture(
    monkeypatch, outcome,
):
    from models import file_explorer_worker as workers

    worker = workers.TextSaveWorker("synthetic-device", "/alias.txt", b"edited", False)
    captures, commands, results = [], [], []
    worker.result_ready.connect(lambda *args: results.append(args))

    def capture(argv, output_path, **kwargs):
        captures.append(Path(output_path))
        if outcome == "oversized":
            payload = b"ADBLAB_TARGET:/" + b"x" * 8192 + b"\n:END"
        else:
            payload = b"ADBLAB_TARGET:/file\n"
        if outcome != "missing-output":
            Path(output_path).write_bytes(payload)
        if outcome == "cancelled":
            worker.abort()
        return CommandResult(success=outcome != "failed")

    def command(*args, **kwargs):
        commands.append(args)
        return CommandResult(success=False, error="unexpected staging")

    monkeypatch.setattr(workers.CommandRunner, "run_to_file", capture)
    monkeypatch.setattr(workers.CommandRunner, "run", command)

    worker.run()

    assert captures and all(not path.exists() for path in captures)
    assert not commands
    if outcome == "cancelled":
        assert not results
    else:
        assert len(results) == 1 and results[0][1] is True
        assert "adblab-text-target-" not in results[0][0]


@pytest.mark.parametrize("outcome", ["failed", "cancelled"])
def test_text_reader_failed_or_cancelled_capture_discards_output_and_cleans(monkeypatch, outcome):
    from models import file_explorer_worker as workers

    paths = []
    worker = workers.TextReadWorker("original-device", "/text.txt", False, 32)
    results = []
    worker.result_ready.connect(lambda *args: results.append(args))

    def capture(command, output_path, **kwargs):
        paths.append(Path(output_path))
        paths[-1].write_bytes(b"partial")
        if outcome == "cancelled":
            worker.abort()
        return CommandResult(success=False, error="Read failed", outcome=outcome)

    monkeypatch.setattr(workers.CommandRunner, "run_to_file", capture)
    worker.run()
    assert paths and all(not path.exists() for path in paths)
    assert results == ([] if outcome == "cancelled" else [("Read failed", True)])


def test_text_reader_rejects_success_status_without_remote_completion(monkeypatch):
    from models import file_explorer_worker as workers

    def capture(argv, output_path, **kwargs):
        Path(output_path).write_bytes(b"head: Permission denied\n")
        return CommandResult(success=True)

    monkeypatch.setattr(workers.CommandRunner, "run_to_file", capture)
    worker = workers.TextReadWorker("original-device", "/text.txt", False, 32)
    results = []
    worker.result_ready.connect(lambda *args: results.append(args))
    worker.run()
    assert results and results[-1][1] is True


def test_local_save_preserves_bytes_and_cancellation_preserves_old_file(monkeypatch, tmp_path):
    from models import file_explorer_worker as workers

    path = tmp_path / "local.txt"
    path.write_bytes(b"old")
    payload = b"\xef\xbb\xbf text \r\n"
    worker = workers.LocalTextSaveWorker(str(path), payload)
    worker.abort()
    worker.run()
    assert path.read_bytes() == b"old"
    worker = workers.LocalTextSaveWorker(str(path), payload)
    worker.run()
    assert path.read_bytes() == payload
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.ui
def test_page_reads_raw_text_on_worker_and_discards_late_preview(qt_application, monkeypatch):
    from gui.features.file_explorer import FileExplorerPage
    from models import file_explorer_worker as workers
    from tests.ui_geometry_helpers import wait_until

    entered = threading.Event()
    release = threading.Event()
    threads = []

    def capture(argv, output_path, **kwargs):
        threads.append(threading.get_ident())
        entered.set()
        assert release.wait(3)
        Path(output_path).write_bytes(b"  raw\r\n" + shlex.split(argv[-1])[-1].encode())
        return CommandResult(success=True)

    monkeypatch.setattr(workers.CommandRunner, "run_to_file", capture)
    page = FileExplorerPage(device_ip="original-device")
    try:
        page._view_file("text.txt")
        wait_until(qt_application, entered.is_set)
        page._close_preview()
        release.set()
        wait_until(qt_application, lambda: not page._workers)
        assert page.preview_stack.currentWidget() is page.preview_empty_page
        assert threads == [threads[0]] and threads[0] != threading.get_ident()
        page._view_file("text.txt")
        wait_until(qt_application, lambda: not page._workers)
        assert page._preview_bytes() == b"  raw\r\n"
    finally:
        release.set()
        page.close()


@pytest.mark.ui
@pytest.mark.parametrize("boundary", ["offline", "deselected", "root"])
def test_context_change_cancels_loading_text_without_stuck_spinner(
    qt_application, monkeypatch, boundary,
):
    from gui.features.file_explorer import FileExplorerPage
    from models import file_explorer_worker as workers
    from tests.ui_geometry_helpers import wait_until

    entered = threading.Event()
    release = threading.Event()

    def capture(argv, output_path, **kwargs):
        entered.set()
        assert release.wait(3)
        Path(output_path).write_bytes(b"late" + shlex.split(argv[-1])[-1].encode())
        return CommandResult(success=True)

    monkeypatch.setattr(workers.CommandRunner, "run_to_file", capture)
    page = FileExplorerPage(device_ip="original-device")
    try:
        page._view_file("text.txt")
        wait_until(qt_application, entered.is_set)
        assert page.preview_stack.currentWidget() is page.preview_loading_page
        if boundary == "offline":
            page.set_device_connected(False)
        elif boundary == "deselected":
            page.set_device_selected(False)
        else:
            page.root_cb.setChecked(True)
        release.set()
        wait_until(qt_application, lambda: not page._workers)
        assert page.preview_stack.currentWidget() is page.preview_empty_page
        assert not page._preview_active
    finally:
        release.set()
        page.close()


@pytest.mark.ui
def test_refresh_and_root_change_preserve_displayed_text_edits(qt_application):
    from gui.features.file_explorer import FileExplorerPage

    page = FileExplorerPage(device_ip="original-device")
    try:
        page._show_text_viewer("text.txt", b"original\r\n", False, "/text.txt")
        page.preview_text_edit.insertPlainText("edited ")
        edited = page._preview_bytes()
        assert edited == b"edited original\r\n"
        page._view_controller.invalidate_cache()
        page.root_cb.setChecked(True)
        assert page.preview_stack.currentWidget() is page.preview_text_page
        assert page._preview_bytes() == edited
    finally:
        page.close()


@pytest.fixture
def text_page(qt_application, monkeypatch):
    """保留页面、队列和线程回执，禁止目录、预览和脚本真的访问设备。"""
    from gui.features.file_explorer import FileExplorerPage, ops
    from gui.workers.file_explorer import DirectoryListWorker, TextReadWorker, TextSaveWorker

    starts, writes, reports = [], [], []
    replies = []

    def save(worker):
        writes.append((worker.device_ip, worker.path, worker.use_root, worker.content))
        worker.result_ready.emit(*replies.pop(0))

    monkeypatch.setattr(DirectoryListWorker, "start", lambda worker: starts.append(worker.path))
    monkeypatch.setattr(TextReadWorker, "start", lambda worker: starts.append(worker.args))
    monkeypatch.setattr(TextSaveWorker, "run", save)
    monkeypatch.setattr(ops, "report_feedback", lambda *a, **kw: reports.append(kw))
    page = FileExplorerPage(device_ip="original-device")
    page._loaded_once = True
    page._run_adb = lambda *_a, **_kw: starts.append("shell")
    page.resize(1060, 640)
    page.show()
    qt_application.processEvents()
    page.history = ["/older"]
    page.forward_stack = ["/newer"]
    page._show_text_viewer("note.txt", b"\xef\xbb\xbforiginal\r\n", False, "/folder/note.txt")
    try:
        yield page, starts, writes, replies, reports
    finally:
        page.request_dispose("test")
        page.close()
        qt_application.processEvents()


@pytest.mark.ui
@pytest.mark.parametrize("route", [
    "path", "parent", "back", "forward", "replace", "activate", "text", "image", "script",
])
def test_dirty_text_blocks_navigation_and_preview_replacement(text_page, route):
    from gui.i18n import tr

    page, starts, writes, _, _ = text_page
    page.search_field.setText("note")
    page.preview_text_edit.insertPlainText("edited ")
    before = page._preview_request_id
    if route == "path":
        page.path_field.setText("/denied")
        page.path_field.returnPressed.emit()
    elif route == "replace":
        page._refresh(requested_path="/denied")
    elif route == "activate":
        page.activate({"path": "/denied"})
    elif route in {"text", "image"}:
        page._view_file("next.png" if route == "image" else "next.txt", route == "image")
    elif route == "script":
        page._exec_script("run.sh")
    else:
        getattr(page, f"_go_{route}")()
    assert starts == writes == []
    assert page.path_field.text() == page.current_path == "/storage/emulated/0"
    assert page.history == ["/older"] and page.forward_stack == ["/newer"]
    assert page.search_field.text() == "note" and page._active_refresh is None
    assert page._preview_request_id == before
    assert page._preview_bytes() == b"\xef\xbb\xbfedited original\r\n"
    assert page.preview_save_device_btn.isEnabled() and page.preview_text_edit.hasFocus()
    assert tr("未保存") in page.status_bar.text()


@pytest.mark.ui
def test_narrow_dirty_preview_has_visible_hint_and_explicit_exit(text_page, qt_application):
    from gui.i18n import tr

    page, starts, _, _, _ = text_page
    page.resize(640, 540)
    page.preview_text_edit.insertPlainText("edited ")
    page._navigate("/other")
    qt_application.processEvents()
    assert not starts and not page.status_bar.isVisible()
    assert page.preview_title.isVisible() and tr("未保存") in page.preview_title.text()
    assert page.preview_back_btn.isVisible()
    page.preview_back_btn.click()
    assert not page._preview_active and page.table.isVisible()
    page._navigate("/other")
    assert starts == ["/other"]


@pytest.mark.ui
def test_failed_save_keeps_original_target_for_retry_and_clean_save_updates_bytes(
    text_page, qt_application,
):
    from tests.ui_geometry_helpers import wait_until

    page, starts, writes, replies, reports = text_page
    page.root_cb.setChecked(True)
    page.preview_text_edit.insertPlainText("edited ")
    replies.extend([("denied", True), ("OK", False)])
    page._save_preview_to_device()
    page._navigate("/blocked")
    assert not starts
    wait_until(qt_application, lambda: not page._workers)
    assert page.preview_text_edit.document().isModified()
    assert "denied" in page.status_bar.text() and page.preview_save_device_btn.isEnabled()
    page._navigate("/still-blocked")
    assert not starts
    page._save_preview_to_device()
    wait_until(qt_application, lambda: not page._ops_controller.saving)
    expected = b"\xef\xbb\xbfedited original\r\n"
    assert writes == [("original-device", "/folder/note.txt", True, expected)] * 2
    assert [report["level"] for report in reports] == ["error", "success"]
    assert not page.preview_text_edit.document().isModified()
    assert page.preview_title.text() == "note.txt"
    assert page._preview_bytes() == expected
    assert starts == [page.current_path]
    page._navigate("/allowed")
    assert starts[-1] == "/allowed" and not page._preview_active


@pytest.mark.ui
@pytest.mark.parametrize("edit", ["continued", "undo-before", "undo-after"])
def test_successful_save_preserves_new_edits_and_undo_against_confirmed_bytes(
    text_page, qt_application, edit,
):
    from tests.ui_geometry_helpers import wait_until

    page, starts, writes, replies, reports = text_page
    editor = page.preview_text_edit
    editor.insertPlainText("first ")
    replies.append(("OK", False))
    page._save_preview_to_device()
    if edit == "undo-before":
        editor.undo()
    else:
        editor.appendPlainText("later")
    wait_until(qt_application, lambda: not page._ops_controller.saving)
    if edit == "undo-after":
        editor.undo()
        editor.undo()
    assert len(writes) == 1 and writes[0][-1] == b"\xef\xbb\xbffirst original\r\n"
    assert len(reports) == 1 and reports[0]["target"] == "original-device"
    expected = b"first original\r\n\r\nlater" if edit == "continued" else b"original\r\n"
    assert page._preview_bytes() == b"\xef\xbb\xbf" + expected
    page._navigate("/blocked")
    assert "/blocked" not in starts
    assert page._preview_bytes() == b"\xef\xbb\xbf" + expected
    if edit == "continued":
        editor.undo()
    else:
        editor.redo()
    assert page._preview_bytes() == writes[0][-1]
    page._navigate("/allowed")
    assert starts[-1] == "/allowed"


@pytest.mark.ui
def test_unedited_save_in_flight_blocks_navigation_and_rejects_old_root_receipt(
    text_page, qt_application,
):
    from tests.ui_geometry_helpers import wait_until

    page, starts, writes, replies, reports = text_page
    replies.append(("OK", False))
    page._save_preview_to_device()
    page._go_back()
    assert not starts and page._preview_active
    page.root_cb.setChecked(True)
    page.root_cb.setChecked(False)
    page.status_bar.setText("latest")
    wait_until(qt_application, lambda: not page._ops_controller.saving)
    assert not starts and page.status_bar.text() == "latest"
    assert len(writes) == 1 and writes[0][:3] == ("original-device", "/folder/note.txt", False)
    assert len(reports) == 1 and reports[0]["target"] == "original-device"


@pytest.mark.ui
@pytest.mark.parametrize("change", ["preview", "path", "device"])
def test_save_receipt_cannot_retarget_editor_or_replace_typed_path(
    text_page, qt_application, change,
):
    from tests.ui_geometry_helpers import wait_until

    page, starts, writes, replies, reports = text_page
    replies.append(("OK", False))
    page._save_preview_to_device()
    if change == "preview":
        page._show_text_viewer("other.txt", b"new", False, "/folder/other.txt")
    elif change == "path":
        page.path_field.setText("/new-path")
    else:
        page.device_ip = "different-device"
    wait_until(qt_application, lambda: not page._ops_controller.saving)
    assert not starts
    assert len(reports) == 1 and reports[0]["target"] == "original-device"
    if change == "preview":
        assert page.preview_title.text() == "other.txt" and page._preview_bytes() == b"new"
    elif change == "path":
        assert page.path_field.text() == "/new-path" and not page._can_use_directory_snapshot()
    else:
        assert not page.preview_save_device_btn.isEnabled()
        page._save_preview_to_device()
        assert len(writes) == 1 and not page._ops_controller.saving


@pytest.mark.ui
def test_save_as_blocks_navigation_until_local_write_and_keeps_device_draft(
    text_page, qt_application, monkeypatch, tmp_path,
):
    from gui.features.file_explorer import ops
    from tests.ui_geometry_helpers import wait_until

    page, starts, writes, _, _ = text_page
    target = tmp_path / "copy.txt"
    monkeypatch.setattr(
        ops.FileExplorerOps, "_global_save_dir", staticmethod(lambda: str(tmp_path)),
    )
    monkeypatch.setattr(ops.QFileDialog, "getSaveFileName", lambda *_: (str(target), ""))
    page._save_preview_as()
    page._go_back()
    assert not starts and page._preview_active
    wait_until(qt_application, lambda: not page._workers)
    assert target.read_bytes() == b"\xef\xbb\xbforiginal\r\n"
    page.preview_text_edit.insertPlainText("edited ")
    page._save_preview_as()
    wait_until(qt_application, lambda: not page._workers)
    page._navigate("/other")
    assert target.read_bytes() == page._preview_bytes() == b"\xef\xbb\xbfedited original\r\n"
    assert not writes and not starts


@pytest.fixture
def blocked_save(monkeypatch, resolved_text_target):
    from models import file_explorer_worker as workers

    entered = threading.Event()
    release = threading.Event()
    cleanup_entered = threading.Event()
    cleanup_release = threading.Event()
    cleanup_release.set()
    calls = []
    resolved_text_target("/original.txt")

    def run(argv, **kwargs):
        calls.append(argv)
        if argv[3] == "push":
            assert Path(argv[4]).read_bytes() == b" original\r\n"
            entered.set()
            assert release.wait(3)
            return CommandResult(success=not kwargs["cancelled"](), error="cancelled")
        command = argv[-1]
        if "rm -f " in command:
            cleanup_entered.set()
            assert cleanup_release.wait(3)
            assert kwargs["cancelled"] is None
        return CommandResult(success=True)

    monkeypatch.setattr(workers.CommandRunner, "run", run)
    try:
        yield entered, release, cleanup_entered, cleanup_release, calls
    finally:
        release.set()
        cleanup_release.set()


@pytest.mark.ui
def test_save_deduplicates_clicks_and_does_not_change_new_preview(
    qt_application, monkeypatch, blocked_save,
):
    from gui.features.file_explorer import FileExplorerPage
    from tests.ui_geometry_helpers import wait_until

    entered, release, _, _, calls = blocked_save
    reported = []
    page = FileExplorerPage(device_ip="original-device")
    monkeypatch.setattr(
        page._ops_controller, "_on_save_result", lambda *args: reported.append(args),
    )
    try:
        page._show_text_viewer("original.txt", b" original\r\n", False, "/original.txt")
        page._save_preview_to_device()
        wait_until(qt_application, entered.is_set)
        page._save_preview_to_device()
        page._begin_preview_request("new.txt")
        page._show_text_viewer("new.txt", b"new\n", False, "/new.txt")
        release.set()
        wait_until(qt_application, lambda: not page._workers)
        assert len([call for call in calls if call[3] == "push"]) == 1
        assert not reported
        assert page.preview_title.text() == "new.txt"
        assert page._preview_bytes() == b"new\n"
        assert page.preview_save_device_btn.isEnabled()
        assert not page._ops_controller.saving
    finally:
        release.set()
        page.close()


@pytest.mark.ui
@pytest.mark.parametrize("reason", ["close", "offline", "deselected"])
def test_cancelled_save_waits_for_cleanup_without_publishing(qt_application, blocked_save, reason):
    from gui.features.file_explorer import FileExplorerPage
    from tests.ui_geometry_helpers import wait_until

    entered, release, cleanup_entered, cleanup_release, calls = blocked_save
    page = FileExplorerPage(device_ip="original-device")
    try:
        page._show_text_viewer("original.txt", b" original\r\n", False, "/original.txt")
        page._save_preview_to_device()
        wait_until(qt_application, entered.is_set)
        cleanup_release.clear()
        if reason == "close":
            assert not page.request_dispose("test")
        elif reason == "offline":
            page.set_device_connected(False)
        else:
            page.set_device_selected(False)
        release.set()
        wait_until(qt_application, cleanup_entered.is_set)
        assert not page._disposed
        assert page._transfers.is_running()
        cleanup_release.set()
        wait_until(qt_application, lambda: not page._workers)
        assert not any("mv " in command[-1] for command in calls)
        assert all(command[2] == "original-device" for command in calls)
        if reason == "close":
            wait_until(qt_application, lambda: page._disposed)
        else:
            assert not page.preview_save_device_btn.isEnabled()
    finally:
        release.set()
        cleanup_release.set()
        page.close()


@pytest.mark.ui
def test_local_save_runs_off_gui_and_preserves_preview_bytes(qt_application, monkeypatch, tmp_path):
    from gui.features.file_explorer import FileExplorerPage
    from gui.features.file_explorer import ops as ops
    from services import file_operations
    from tests.ui_geometry_helpers import wait_until

    target = tmp_path / "copy.txt"
    monkeypatch.setattr(
        ops.FileExplorerOps, "_global_save_dir", staticmethod(lambda: str(tmp_path)),
    )
    monkeypatch.setattr(ops.QFileDialog, "getSaveFileName", lambda *args: (str(target), ""))
    threads = []
    replace = file_operations.os.replace

    def publish(source, destination):
        threads.append(threading.get_ident())
        replace(source, destination)

    monkeypatch.setattr(file_operations.os, "replace", publish)
    page = FileExplorerPage(device_ip="original-device")
    try:
        page._show_text_viewer(
            "original.txt", b"\xef\xbb\xbf original \r\n", False, "/original.txt",
        )
        page._save_preview_as()
        wait_until(qt_application, lambda: not page._workers)
        assert target.read_bytes() == b"\xef\xbb\xbf original \r\n"
        assert threads and all(thread != threading.get_ident() for thread in threads)
    finally:
        page.close()


@pytest.fixture
def local_shell():
    shell = shutil.which("bash")
    if os.name == "nt":
        git = shutil.which("git")
        candidate = Path(git).parent.parent / "bin/bash.exe" if git else None
        if candidate is not None and candidate.is_file():
            shell = str(candidate)
    if shell is None:
        pytest.skip("Local shell contract probe requires Bash or Git Bash")

    def run(command):
        return subprocess.run(
            [shell, "-c", command], capture_output=True, text=True, encoding="utf-8", timeout=10,
            env={**os.environ, "MSYS": "winsymlinks:nativestrict"},
        )

    return run


@pytest.fixture(params=[False, True], ids=["shell-v2", "legacy-shell"])
def text_save_device(tmp_path, monkeypatch, request):
    """在合成目录执行真实设备脚本；模拟 su 和 push，不调用 ADB 或提升权限。"""
    from models import file_explorer_worker as workers

    if os.name == "nt":
        pytest.skip("Byte-valued POSIX filenames require a POSIX filesystem")
    staging = tmp_path / "staging"
    staging.mkdir()
    calls, captures = [], []
    device_paths = {}

    def script(argv):
        assert argv[:3] == ["adb", "-s", "synthetic-device"]
        assert argv[3] in {"shell", "exec-out"}
        command = argv[-1]
        words = shlex.split(command)
        if words[:2] == ["su", "-c"]:
            assert len(words) == 3
            command = words[2]
        return command.replace("/data/local/tmp", str(staging))

    def run(argv, **kwargs):
        calls.append(argv)
        if argv[3] == "push":
            destination = argv[5].replace("/data/local/tmp", str(staging))
            shutil.copyfile(argv[4], destination)
            return CommandResult(success=True)
        completed = subprocess.run(
            ["sh", "-c", script(argv)], capture_output=True, timeout=5, check=False,
        )
        # 与现有通用命令返回保持一致，避免替身替生产代码保住已丢失的身份字节。
        output = completed.stdout.decode("utf-8", errors="ignore")
        output = output.replace("\r\n", "\n").replace("\r", "\n").strip()
        return CommandResult(
            success=completed.returncode == 0, output=output,
            error=completed.stderr.decode("utf-8", errors="replace"),
        )

    def capture(argv, output_path, **kwargs):
        calls.append(argv)
        captures.append(Path(output_path))
        completed = subprocess.run(
            ["sh", "-c", script(argv)], capture_output=True, timeout=5, check=False,
        )
        raw = completed.stdout
        # 宿主卷若不能创建设备原始字节名，保留真实命令的边界，只替换目标名。
        for local, remote in device_paths.items():
            assert completed.returncode == 0
            assert raw == b"ADBLAB_TARGET:" + local + b"\n:END"
            raw = raw.replace(local, remote)
        # 旧 shell 通道会改写 readlink 的分隔符，exec-out 必须绕开该转换。
        if request.param and argv[3] == "shell":
            raw = raw.replace(b"\n", b"\r\n")
        Path(output_path).write_bytes(raw)
        return CommandResult(success=completed.returncode == 0)

    monkeypatch.setattr(workers.CommandRunner, "run", run)
    monkeypatch.setattr(workers.CommandRunner, "run_to_file", capture)
    return calls, captures, device_paths


@pytest.mark.parametrize("use_root", [False, True])
@pytest.mark.parametrize("suffix", [b"\n", b"\n\n", b"\r\n", b"\xff"])
def test_text_save_rejects_unrepresentable_target_without_touching_similar_file(
    tmp_path, text_save_device, use_root, suffix,
):
    from models.file_explorer_worker import TextSaveWorker

    neighbor = tmp_path / "report"
    neighbor.write_bytes(b"neighbor original")
    calls, captures, device_paths = text_save_device
    target = os.fsencode(neighbor) + suffix
    try:
        stream = open(target, "wb")
    except OSError as exc:
        if exc.errno != errno.EILSEQ or suffix != b"\xff":
            raise
        # APFS 拒绝非 UTF-8 文件名。代理文件和相似文件都真实落盘，只有
        # 设备端返回的原始路径字节由替身提供，仍由生产解析器决定能否保存。
        target = os.fsencode(tmp_path / "device-report")
        device_paths[os.path.realpath(target)] = os.fsencode(neighbor.resolve()) + suffix
        stream = open(target, "wb")
    with stream:
        stream.write(b"target original")
    alias = tmp_path / "alias.txt"
    os.symlink(target, alias)
    results = []
    worker = TextSaveWorker("synthetic-device", str(alias), b"edited", use_root)
    worker.result_ready.connect(lambda *args: results.append(args))

    worker.run()

    assert results and results[-1][1] is True
    assert results[-1][0] == "Invalid text file target"
    assert neighbor.read_bytes() == b"neighbor original"
    with open(target, "rb") as stream:
        assert stream.read() == b"target original"
    assert alias.is_symlink()
    assert not any(argv[3] == "push" for argv in calls)
    assert not list(tmp_path.rglob("*adblab-save-*"))
    assert captures and all(not path.exists() for path in captures)


def test_text_save_cleanup_failure_keeps_success_result(monkeypatch):
    from models import file_explorer_worker as workers
    from services import file_operations

    worker = workers.TextSaveWorker("synthetic-device", "/target.txt", b"edited", False)
    results = []
    calls = []
    worker.result_ready.connect(lambda *args: results.append(args))
    monkeypatch.setattr(
        file_operations, "_resolve_text_target", lambda *args, **kwargs: "/target.txt",
    )

    def shell(_device, _command, *, root=False, cleanup=False, run, cancelled):
        calls.append(cleanup)
        return CommandResult(success=not cleanup)

    monkeypatch.setattr(file_operations, "_text_shell", shell)
    monkeypatch.setattr(
        workers.CommandRunner, "run", lambda *args, **kwargs: CommandResult(success=True),
    )

    worker.run()

    assert results == [("OK", False)]
    assert calls.count(True) == 1


@pytest.mark.parametrize("use_root", [False, True])
def test_text_save_preserves_unicode_and_trailing_spaces_in_link_target(
    tmp_path, text_save_device, use_root,
):
    from models.file_explorer_worker import TextSaveWorker

    target = tmp_path / "资料 ' $(literal)  "
    target.write_bytes(b"old")
    target.chmod(0o640)
    alias = tmp_path / "alias.txt"
    alias.symlink_to(target)
    results = []
    worker = TextSaveWorker("synthetic-device", str(alias), b"new\r\n", use_root)
    worker.result_ready.connect(lambda *args: results.append(args))

    worker.run()

    assert results == [("OK", False)]
    assert target.read_bytes() == b"new\r\n"
    assert target.stat().st_mode & 0o777 == 0o640
    assert alias.is_symlink()
    assert not list(tmp_path.rglob("*adblab-save-*"))
    assert all(not path.exists() for path in text_save_device[1])


@pytest.mark.parametrize("linked", [False, True], ids=["regular", "symlink"])
@pytest.mark.skipif(
    os.name == "nt", reason="POSIX mode and symlink probe requires a POSIX filesystem",
)
def test_real_shell_publish_preserves_link_and_target_permissions(local_shell, tmp_path, linked):
    target = tmp_path / "actual file.txt"
    target.write_bytes(b"old")
    link = tmp_path / "link.txt"
    directory = tmp_path / ".adblab-save-controlled"
    quote = service.shell_quote
    if linked:
        created = local_shell(f"ln -s {quote(target.as_posix())} {quote(link.as_posix())}")
        if os.name == "nt" and "Operation not permitted" in created.stderr:
            pytest.skip("Windows account lacks native symlink creation privilege")
        assert created.returncode == 0, created.stderr
    assert local_shell(f"chmod 640 {quote(target.as_posix())}").returncode == 0
    # macOS 的 stat 不支持 GNU 的 -c。直接核对权限位，避免命令两次失败后空值相等。
    original_mode = stat.S_IMODE(target.stat().st_mode)
    assert original_mode == 0o640
    resolved = local_shell(service.resolve_text_target_command(
        (link if linked else target).as_posix(),
    ))
    assert resolved.returncode == 0, resolved.stderr
    actual = resolved.stdout[len("ADBLAB_TARGET:"):-len("\n:END")]
    prepared = local_shell(service.prepare_text_directory_command(directory.as_posix()))
    assert prepared.returncode == 0, prepared.stderr
    (directory / "upload").write_bytes(b"  new\r\n")
    published = local_shell(service.publish_text_command(
        actual, directory.as_posix(), (directory / "upload").as_posix(),
    ))
    assert published.returncode == 0, published.stderr
    assert target.read_bytes() == b"  new\r\n"
    if linked:
        assert link.is_symlink()
        assert link.read_bytes() == b"  new\r\n"
    assert stat.S_IMODE(target.stat().st_mode) == original_mode
    cleaned = local_shell(service.cleanup_text_directory_command(directory.as_posix()))
    assert cleaned.returncode == 0, cleaned.stderr
    assert not directory.exists()


def test_real_shell_cleanup_refuses_unowned_directory(local_shell, tmp_path):
    directory = tmp_path / ".adblab-save-controlled"
    directory.mkdir()
    (directory / "upload").write_bytes(b"belongs to someone else")
    (directory / "owner").write_text("wrong owner")
    cleaned = local_shell(service.cleanup_text_directory_command(directory.as_posix()))
    assert cleaned.returncode != 0
    assert (directory / "upload").read_bytes() == b"belongs to someone else"


@pytest.mark.ui
@pytest.mark.parametrize("boundary", ["failed", "offline", "deselected", "refresh", "closed"])
def test_clean_preview_survives_failed_navigation_without_reopening_closed_preview(
    text_page, qt_application, boundary,
):
    page, starts, writes, _, _ = text_page
    origin = page.current_path
    editor = page.preview_text_edit
    editor.insertPlainText("can redo ")
    editor.undo()
    page._go_back()
    worker = page._active_refresh_worker
    assert starts == ["/older"] and not page._preview_active
    page._save_preview_to_device()
    assert not page._ops_controller.saving and not writes
    if boundary == "offline":
        page.set_device_connected(False)
        page.set_device_connected(True)
    elif boundary == "deselected":
        page.set_device_selected(False)
        page.set_device_selected(True)
    elif boundary == "refresh":
        page._refresh()
    elif boundary == "closed":
        page._close_preview()
    worker.result_ready.emit("failure", True)
    worker.finished.emit()
    qt_application.processEvents()
    assert page.current_path == page.path_field.text() == origin
    assert page.history == ["/older"] and page.forward_stack == ["/newer"]
    if boundary == "closed":
        assert not page._preview_active and page._preview_bytes() is None
        return
    assert page._preview_active and editor.isVisible()
    assert page._preview_bytes() == b"\xef\xbb\xbforiginal\r\n"
    editor.redo()
    assert page._preview_bytes() == b"\xef\xbb\xbfcan redo original\r\n"


@pytest.mark.ui
def test_intercepted_save_updates_hint_and_undo_without_reading_translations(
    text_page, qt_application, monkeypatch,
):
    from gui.features.file_explorer import page as module
    from gui.i18n import tr
    from tests.ui_geometry_helpers import wait_until

    page, starts, writes, replies, _ = text_page
    editor = page.preview_text_edit
    editor.insertPlainText("submitted ")
    replies.append(("OK", False))
    page._save_preview_to_device()
    page._go_forward()
    assert tr("进行中") in page.preview_title.text()
    editor.appendPlainText("later")
    monkeypatch.setattr(module, "tr", lambda text: "translated " + tr(text))
    wait_until(qt_application, lambda: not page._ops_controller.saving)
    assert not starts and len(writes) == 1
    assert module.tr("未保存") in page.preview_title.text()
    assert module.tr("未保存") in page.status_bar.text()
    assert editor.document().isModified() and editor.hasFocus()
    editor.undo()
    assert page._preview_bytes() == writes[0][-1]
    assert not editor.document().isModified() and page.preview_title.text() == "note.txt"
    assert module.tr("未保存") not in page.status_bar.text()
    editor.undo()
    assert editor.document().isModified() and module.tr("未保存") in page.preview_title.text()
    page._go_back()
    assert not starts and page._preview_bytes() == b"\xef\xbb\xbforiginal\r\n"


@pytest.mark.ui
@pytest.mark.parametrize("boundary", ["root", "offline", "deselected"])
def test_stale_save_after_context_round_trip_preserves_dirty_baseline(
    text_page, qt_application, boundary,
):
    from gui.i18n import tr
    from tests.ui_geometry_helpers import wait_until

    page, starts, writes, replies, reports = text_page
    page.preview_text_edit.insertPlainText("draft ")
    replies.append(("OK", False))
    page.preview_save_device_btn.click()
    page._go_forward()
    setter = {"root": page.root_cb.setChecked, "offline": page.set_device_connected,
              "deselected": page.set_device_selected}[boundary]
    setter(boundary == "root")
    setter(boundary != "root")
    page.status_bar.setText("latest")
    wait_until(qt_application, lambda: not page._ops_controller.saving)
    assert not starts and len(writes) == len(reports) == 1
    assert reports[0]["notify"] is False
    assert page.status_bar.text() == "latest"
    assert tr("未保存") in page.preview_title.text() and page.preview_save_device_btn.isEnabled()
    assert page._preview_bytes() == writes[0][-1]
    page.preview_text_edit.undo()
    page._go_back()
    assert starts == ["/older"]


@pytest.fixture
def local_copy(tmp_path, monkeypatch):
    from gui.features.file_explorer import ops

    target = tmp_path / "copy.txt"
    target.write_bytes(b"unchanged")
    monkeypatch.setattr(
        ops.FileExplorerOps, "_global_save_dir", staticmethod(lambda: str(tmp_path)),
    )
    monkeypatch.setattr(ops.QFileDialog, "getSaveFileName", lambda *_: (str(target), ""))
    return target


@pytest.mark.ui
@pytest.mark.parametrize("change", ["edit", "replace", "close", "undo", "repeat"])
def test_save_as_rechecks_revision_after_nested_dialog(
    text_page, local_copy, qt_application, monkeypatch, change,
):
    from gui.features.file_explorer import ops
    from tests.ui_geometry_helpers import wait_until

    page, _, writes, _, _ = text_page
    dialogs = []

    def choose(*_):
        dialogs.append(True)
        if change == "replace":
            page._show_text_viewer("other.txt", b"replacement", False, "/other.txt")
        elif change == "close":
            page._close_preview()
        elif change == "repeat":
            if len(dialogs) == 1:
                page._save_preview_as()
        else:
            page.preview_text_edit.insertPlainText("new ")
            if change == "undo":
                page.preview_text_edit.undo()
        return str(local_copy), ""

    monkeypatch.setattr(ops.QFileDialog, "getSaveFileName", choose)
    page._save_preview_as()
    wait_until(qt_application, lambda: not page._workers)
    assert len(dialogs) == 1 and not writes
    expected = page._preview_bytes() if change == "repeat" else b"unchanged"
    assert local_copy.read_bytes() == expected
    assert not page._ops_controller.saving_preview


@pytest.mark.ui
@pytest.mark.parametrize("failure", ["constructor", "exception", "silent", "publish"])
def test_local_save_failure_releases_worker_and_allows_retry(
    text_page, local_copy, qt_application, monkeypatch, failure,
):
    from gui.features.file_explorer import ops
    from gui.i18n import tr
    from services import file_operations
    from tests.ui_geometry_helpers import wait_until

    page, starts, writes, _, _ = text_page
    page.preview_text_edit.insertPlainText("draft ")

    def fail(*_):
        raise OSError("synthetic failure")

    with monkeypatch.context() as patch:
        if failure == "constructor":
            patch.setattr(ops, "LocalTextSaveWorker", fail)
        elif failure == "publish":
            patch.setattr(file_operations.os, "replace", fail)
        else:
            start = fail if failure == "exception" else lambda _: None
            patch.setattr(ops.LocalTextSaveWorker, "start", start)
        page._save_preview_as()
        wait_until(qt_application, lambda: not page._workers, timeout_ms=500)
    assert not page._worker_ui_bindings and not page._worker_lifecycle_handlers
    assert not page._ops_controller.saving_preview and page.preview_save_as_btn.isEnabled()
    assert local_copy.read_bytes() == b"unchanged"
    assert page.status_bar.text().startswith(tr("Failed: {value0}").split("{value0}")[0])
    page._save_preview_as()
    wait_until(qt_application, lambda: not page._workers)
    assert local_copy.read_bytes() == page._preview_bytes() == b"\xef\xbb\xbfdraft original\r\n"
    page._go_back()
    assert not starts and not writes


@pytest.mark.ui
def test_local_save_dispose_waits_for_cancelled_write(
    text_page, local_copy, qt_application, monkeypatch,
):
    from services import file_operations
    from tests.ui_geometry_helpers import wait_until

    page, _, _, _, _ = text_page
    entered, release = threading.Event(), threading.Event()
    original = file_operations.save_local_text

    def delayed(*args, **kwargs):
        entered.set()
        assert release.wait(3)
        original(*args, **kwargs)

    monkeypatch.setattr(file_operations, "save_local_text", delayed)
    try:
        page._save_preview_as()
        wait_until(qt_application, entered.is_set)
        assert not page.request_dispose("test")
    finally:
        release.set()
    wait_until(qt_application, lambda: page._disposed and not page._workers)
    assert not page._ops_controller.saving_preview and not page._worker_ui_bindings
    assert local_copy.read_bytes() == b"unchanged"


@pytest.mark.ui
def test_device_save_construction_failure_keeps_draft_for_retry(
    text_page, qt_application, monkeypatch,
):
    from gui.features.file_explorer import ops
    from tests.ui_geometry_helpers import wait_until

    page, starts, writes, replies, reports = text_page
    page.preview_text_edit.insertPlainText("draft ")

    def fail(*_):
        raise OSError("synthetic failure")

    with monkeypatch.context() as patch:
        patch.setattr(ops, "TextSaveWorker", fail)
        page._save_preview_to_device()
    assert not page._workers and not page._ops_controller.saving
    assert page.preview_save_device_btn.isEnabled() and reports[0]["level"] == "error"
    page._go_forward()
    assert not starts and not writes
    replies.append(("OK", False))
    page._save_preview_to_device()
    wait_until(qt_application, lambda: not page._ops_controller.saving)
    assert len(writes) == 1 and writes[0][-1] == b"\xef\xbb\xbfdraft original\r\n"


@pytest.mark.ui
def test_local_dialog_matching_device_receipt_keeps_unchanged_copy(
    text_page, qt_application, local_copy, monkeypatch,
):
    from gui.features.file_explorer import ops
    from tests.ui_geometry_helpers import wait_until

    page, _, writes, replies, _ = text_page
    page.preview_text_edit.insertPlainText("copy ")
    replies.append(("OK", False))
    page._save_preview_to_device()

    def choose(*_):
        wait_until(qt_application, lambda: not page._ops_controller.saving)
        return str(local_copy), ""

    monkeypatch.setattr(ops.QFileDialog, "getSaveFileName", choose)
    page._save_preview_as()
    wait_until(qt_application, lambda: not page._ops_controller.saving_local)
    assert local_copy.read_bytes() == writes[0][-1] == b"\xef\xbb\xbfcopy original\r\n"


@pytest.mark.ui
def test_stale_local_receipt_keeps_disconnect_message_and_draft(
    text_page, qt_application, local_copy,
):
    from tests.ui_geometry_helpers import wait_until

    page, _, _, _, _ = text_page
    page.preview_text_edit.insertPlainText("copy ")
    page._save_preview_as()
    page.set_device_connected(False)
    offline_status = page.status_bar.text()
    wait_until(qt_application, lambda: not page._workers)
    assert page.status_bar.text() == offline_status
    assert local_copy.read_bytes() == page._preview_bytes() == b"\xef\xbb\xbfcopy original\r\n"
    assert page.preview_text_edit.document().isModified()
    assert page.preview_save_as_btn.isEnabled() and not page.preview_save_device_btn.isEnabled()


@pytest.mark.ui
def test_local_save_failure_after_disconnect_records_local_receipt(
    text_page, qt_application, local_copy, monkeypatch,
):
    from gui.features.file_explorer import ops
    from gui.i18n import tr
    from services import file_operations
    from tests.ui_geometry_helpers import wait_until

    page, starts, writes, _, _ = text_page
    entered, release = threading.Event(), threading.Event()
    notices = []

    def fail(source, target):
        entered.set()
        if not release.wait(5):
            raise TimeoutError("test did not release the local writer")
        raise PermissionError(errno.EACCES, "denied", source, None, target)

    monkeypatch.setattr(file_operations.os, "replace", fail)
    monkeypatch.setattr(ops, "report_feedback", lambda *args, **kw: notices.append((args, kw)))
    page.preview_text_edit.insertPlainText("copy ")
    try:
        page._save_preview_as()
        wait_until(qt_application, entered.is_set)
        page.set_device_connected(False)
        offline_status = page.status_bar.text()
    finally:
        release.set()
    wait_until(qt_application, lambda: not page._workers)
    assert notices == [(
        (page, "devices.files", tr("Save As"), tr("Failed: {value0}").format(value0="note.txt")),
        {"level": "error", "notify": False},
    )]
    assert page.status_bar.text() == offline_status
    assert local_copy.read_bytes() == b"unchanged"
    assert not list(local_copy.parent.glob(".adblab-save-*"))
    assert page._preview_bytes() == b"\xef\xbb\xbfcopy original\r\n"
    assert page.preview_text_edit.document().isModified() and page.preview_save_as_btn.isEnabled()
    assert not page.preview_save_device_btn.isEnabled() and not starts and not writes


@pytest.mark.ui
def test_identical_status_from_newer_operation_survives_local_receipt(
    text_page, qt_application, local_copy,
):
    from tests.ui_geometry_helpers import wait_until

    page, _, _, _, _ = text_page
    page._save_preview_as()
    page._go_back()
    message = page.status_bar.text()
    page.status_bar.setText(message)
    wait_until(qt_application, lambda: not page._workers)
    assert page.preview_title.text() == "note.txt" and page.status_bar.text() == message
    assert local_copy.read_bytes() == b"\xef\xbb\xbforiginal\r\n"


@pytest.mark.ui
def test_local_save_failure_after_edit_still_reports_error(
    text_page, qt_application, local_copy, monkeypatch,
):
    from services import file_operations
    from tests.ui_geometry_helpers import wait_until

    page, _, _, _, _ = text_page

    def fail(*_):
        raise OSError("synthetic publish failure")

    with monkeypatch.context() as patch:
        patch.setattr(file_operations.os, "replace", fail)
        page._save_preview_as()
        page.preview_text_edit.insertPlainText("continued ")
        wait_until(qt_application, lambda: not page._workers)
    assert "synthetic publish failure" in page.status_bar.text()
    assert local_copy.read_bytes() == b"unchanged"
    assert page._preview_bytes() == b"\xef\xbb\xbfcontinued original\r\n"


@pytest.mark.ui
def test_device_save_rejects_draft_path_until_intercept_restores_directory(
    text_page, qt_application,
):
    from tests.ui_geometry_helpers import wait_until

    page, starts, writes, replies, _ = text_page
    page.preview_text_edit.insertPlainText("draft ")
    page.path_field.setText("/another")
    assert not page.preview_save_device_btn.isEnabled() and page.preview_save_as_btn.isEnabled()
    page._save_preview_to_device()
    assert not page._ops_controller.saving and not writes
    page.path_field.returnPressed.emit()
    assert page.current_path == page.path_field.text() and not starts
    assert page.preview_save_device_btn.isEnabled() and page.preview_text_edit.hasFocus()
    replies.append(("OK", False))
    page.preview_save_device_btn.click()
    wait_until(qt_application, lambda: not page._ops_controller.saving)
    assert [write[1] for write in writes] == ["/folder/note.txt"]


@pytest.mark.ui
@pytest.mark.parametrize("newer", [False, True])
def test_manual_close_clears_only_owned_hint(text_page, newer):
    from gui.i18n import tr

    page, _, _, _, _ = text_page
    page.preview_text_edit.insertPlainText("draft ")
    page._go_forward()
    assert tr("未保存") in page.status_bar.text()
    if newer:
        page.status_bar.setText("latest")
    page.preview_close_btn.click()
    assert page.status_bar.text() == ("latest" if newer else tr("Ready"))
    assert not page._preview_active and page._preview_bytes() is None


@pytest.mark.ui
@pytest.mark.parametrize("original,edited", [(" ", "\u00a0"), ("\u00a0", " ")])
def test_nonbreaking_space_edit_round_trips_save_as_device_and_undo(
    text_page, local_copy, qt_application, original, edited,
):
    from PySide6.QtGui import QTextCursor

    from tests.ui_geometry_helpers import wait_until

    page, starts, writes, replies, _ = text_page

    def payload(space):
        return f"\ufeffa{space}b\r\nc\u00a0d\r\n".encode()

    page._show_text_viewer("note.txt", payload(original), False, "/folder/note.txt")
    editor = page.preview_text_edit
    cursor = editor.textCursor()
    cursor.setPosition(1)
    cursor.setPosition(2, QTextCursor.MoveMode.KeepAnchor)
    editor.setTextCursor(cursor)
    editor.insertPlainText(edited)
    assert editor.document().isModified() and page._preview_bytes() == payload(edited)
    page._go_back()
    assert not starts and page._preview_active
    page._save_preview_as()
    wait_until(qt_application, lambda: not page._workers)
    assert local_copy.read_bytes() == payload(edited) and editor.document().isModified()
    replies.append(("OK", False))
    page._save_preview_to_device()
    wait_until(qt_application, lambda: not page._ops_controller.saving)
    assert writes == [("original-device", "/folder/note.txt", False, payload(edited))]
    assert not editor.document().isModified() and page._preview_bytes() == payload(edited)
    editor.undo()
    assert editor.document().isModified() and page._preview_bytes() == payload(original)
    editor.redo()
    assert not editor.document().isModified() and page._preview_bytes() == payload(edited)


@pytest.mark.ui
@pytest.mark.parametrize("failed", [False, True])
def test_same_line_typing_can_undo_to_submitted_text_then_original(
    text_page, qt_application, failed,
):
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QTextCursor
    from PySide6.QtTest import QTest

    from tests.ui_geometry_helpers import wait_until

    page, starts, writes, replies, _ = text_page
    page._show_text_viewer("note.txt", b"A", False, "/folder/note.txt")
    editor = page.preview_text_edit
    editor.moveCursor(QTextCursor.MoveOperation.End)
    QTest.keyClicks(editor, "B")
    replies.append(("denied", True) if failed else ("OK", False))
    page.preview_save_device_btn.click()
    assert editor.document().isModified() and page._ops_controller.saving
    QTest.keyClicks(editor, "C")
    wait_until(qt_application, lambda: not page._ops_controller.saving)
    assert not starts and len(writes) == 1 and writes[0][-1] == b"AB"
    assert editor.document().isModified() and page._preview_bytes() == b"ABC"
    QTest.keyClick(editor, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
    assert page._preview_bytes() == b"AB" and editor.document().isModified() is failed
    QTest.keyClick(editor, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
    assert page._preview_bytes() == b"A" and editor.document().isModified() is not failed


@pytest.mark.ui
@pytest.mark.parametrize("edit", ["backspace", "insert", "ime", "nbsp"])
def test_first_input_after_submission_keeps_undo_boundary(text_page, qt_application, edit):
    from PySide6.QtCore import QEvent, Qt
    from PySide6.QtGui import QInputMethodEvent, QKeyEvent, QTextCursor
    from PySide6.QtTest import QTest

    from tests.ui_geometry_helpers import wait_until

    page, _, writes, replies, _ = text_page
    initial = b"ABCD" if edit == "backspace" else b"A"
    page._show_text_viewer("note.txt", initial, False, "/folder/note.txt")
    editor = page.preview_text_edit
    editor.moveCursor(QTextCursor.MoveOperation.End)
    if edit == "backspace":
        QTest.keyClick(editor, Qt.Key.Key_Backspace)
    else:
        QTest.keyClicks(editor, "B")
    submitted = page._preview_bytes()
    replies.append(("OK", False))
    page._save_preview_to_device()
    if edit == "backspace":
        QTest.keyClick(editor, Qt.Key.Key_Backspace)
    elif edit == "insert":
        editor.insertPlainText("C")
    elif edit == "ime":
        event = QInputMethodEvent()
        event.setCommitString("中")
        qt_application.sendEvent(editor, event)
    else:
        qt_application.sendEvent(editor, QKeyEvent(
            QEvent.Type.KeyPress, Qt.Key.Key_Space, Qt.KeyboardModifier.NoModifier, "\u00a0",
        ))
    wait_until(qt_application, lambda: not page._ops_controller.saving)
    assert writes[0][-1] == submitted and page._preview_bytes() != submitted
    editor.undo()
    assert page._preview_bytes() == submitted and not editor.document().isModified()
    editor.undo()
    assert page._preview_bytes() == initial and editor.document().isModified()


@pytest.mark.ui
@pytest.mark.parametrize("action", ["enter", "paste", "ime", "mixed", "complex"])
def test_ascii_preview_paragraph_breaks_preserve_layout_until_complex_input(
    text_page, qt_application, action,
):
    """Qt 段落符不需要整形，真实非 ASCII 输入仍恢复原字体。"""
    from PySide6.QtCore import QMimeData, Qt
    from PySide6.QtGui import QFont, QFontDatabase, QFontInfo, QInputMethodEvent
    from PySide6.QtTest import QTest

    from tests.ui_geometry_helpers import wait_until

    page, _, writes, *_ = text_page
    edit = page.preview_text_edit
    if not QFontInfo(edit.document().defaultFont()).fixedPitch():
        # 某些离屏平台会把通用 monospace 别名解析成比例字体。
        family = next(name for name in QFontDatabase.families() if QFontDatabase.isFixedPitch(name))
        edit.set_preview_font(QFont(family))
    normal = edit.document().defaultFont()
    bom = b"\xef\xbb\xbf"
    body = b"x" * (24 * 1024) + b"\r\nend"
    page._begin_preview_request("single.txt")
    page._show_text_viewer("single.txt", bom + body, False, "/single.txt")
    wait_until(qt_application, lambda: not edit.isReadOnly())
    simple = edit.document().defaultFont()
    assert simple.styleStrategy() & QFont.StyleStrategy.PreferNoShaping
    if action == "enter":
        inserted = "\n"
        QTest.keyClick(edit, Qt.Key.Key_Return)
    elif action == "ime":
        inserted = "中文"
        event = QInputMethodEvent()
        event.setCommitString(inserted)
        qt_application.sendEvent(edit, event)
    else:
        inserted = {"paste": "a\nb", "mixed": "a\n🌐", "complex": "e\u0301العربية"}[action]
        source = QMimeData()
        source.setText(inserted)
        edit.insertFromMimeData(source)
    assert edit.document().defaultFont() == (simple if inserted.isascii() else normal)
    assert edit.blockCount() == 2 + inserted.count("\n")
    assert page._preview_bytes() == bom + inserted.replace("\n", "\r\n").encode() + body
    edit.undo()
    assert page._preview_bytes() == bom + body and not edit.document().isModified()
    assert not writes


@pytest.mark.ui
@pytest.mark.parametrize("unit", ["abc123", "中文e\u0301🌐"])
def test_long_paragraph_shows_a_read_only_prefix_before_full_editing(qt_application, unit):
    """极长首段提前显示，后续输入复杂文字不能沿用简单字形或改变正文。"""
    from gui.features.file_explorer import FileExplorerPage
    from tests.ui_geometry_helpers import wait_until

    page = FileExplorerPage(device_ip="synthetic")
    page.resize(1050, 640)
    page.show()
    edit = page.preview_text_edit
    normal = edit.document().defaultFont()
    text = unit * 16_384
    payload = b"\xef\xbb\xbf" + text.encode() + b"\r\nend"
    try:
        page._begin_preview_request("single.txt")
        page._show_text_viewer("single.txt", payload, False, "/single.txt")
        prefix = edit.preview_text()
        assert 0 < len(prefix) < len(text) and text.startswith(prefix)
        assert edit.isReadOnly() and page._preview_bytes() is None
        assert not page.preview_save_as_btn.isEnabled()
        assert not page.preview_save_device_btn.isEnabled()
        wait_until(qt_application, lambda: not edit.isReadOnly())
        assert edit.preview_text() == text + "\nend" and edit.blockCount() == 2
        assert edit.document().firstBlock().layout().cacheEnabled()
        assert page._preview_bytes() == payload and not edit.document().isUndoAvailable()
        if not text.isascii():
            assert edit.document().defaultFont() == normal
        edit.insertPlainText("中文e\u0301🌐")
        assert edit.document().defaultFont() == normal
        assert edit.preview_text() == "中文e\u0301🌐" + text + "\nend"
        edit.undo()
        assert page._preview_bytes() == payload
        page._close_preview()
        assert edit.document().isEmpty() and not edit.document().isUndoAvailable()
    finally:
        page.close()


@pytest.mark.ui
def test_large_text_preview_only_saves_complete_original_and_cancels_old_slices(qt_application):
    """长正文先读后编，连续切换时旧片段不能追加到新文件。"""
    from gui.features.file_explorer import FileExplorerPage
    from tests.ui_geometry_helpers import wait_until

    page = FileExplorerPage(device_ip="synthetic")
    page.resize(1050, 640)
    page.show()
    payload = b"\xef\xbb\xbf" + ("中🌐\xa0  " * 19 + "\r\n").encode() * 4200
    try:
        page._begin_preview_request("long.log")
        page._show_text_viewer("long.log", payload, False, "/long.log")
        edit = page.preview_text_edit
        assert edit.isReadOnly() and 0 < edit.document().blockCount() < 4201
        assert page._preview_bytes() is None and not page.preview_save_as_btn.isEnabled()
        assert not page.preview_save_device_btn.isEnabled()
        wait_until(qt_application, lambda: not edit.isReadOnly())
        assert edit.document().blockCount() == 4201
        assert page._preview_bytes() == payload and not edit.document().isUndoAvailable()
        edit.insertPlainText("new ")
        assert page._preview_bytes() == b"\xef\xbb\xbfnew " + payload[3:]
        edit.undo()
        assert page._preview_bytes() == payload
        page._begin_preview_request("again.txt")
        page._show_text_viewer("again.txt", payload, False, "/again.txt")
        page._close_preview()
        page._begin_preview_request("latest.txt")
        page._show_text_viewer("latest.txt", b"latest\r\n", False, "/latest.txt")
        qt_application.processEvents()
        assert edit.preview_text() == "latest\n"
        assert page._preview_bytes() == b"latest\r\n"
    finally:
        page.close()


@pytest.mark.ui
@pytest.mark.parametrize("marker", ["\ufdd0", "\ufdd1"])
def test_preview_frame_characters_preserve_selection_save_receipt_and_undo(
    text_page, local_copy, qt_application, marker,
):
    from PySide6.QtGui import QTextCursor

    from tests.ui_geometry_helpers import wait_until

    page, _, writes, replies, _ = text_page
    payload = f"\ufeff🌐a{marker}b\u2028c\u00a0\r\n".encode()
    page._show_text_viewer("note.txt", payload, False, "/folder/note.txt")
    editor = page.preview_text_edit
    cursor = editor.textCursor()
    cursor.setPosition(2)
    cursor.setPosition(5, QTextCursor.MoveMode.KeepAnchor)
    editor.setTextCursor(cursor)
    assert editor.createMimeDataFromSelection().text() == f"a{marker}b"
    cursor.setPosition(0)
    editor.setTextCursor(cursor)
    editor.insertPlainText("X")
    expected = payload[:3] + b"X" + payload[3:]
    assert page._preview_bytes() == expected
    page._save_preview_as()
    wait_until(qt_application, lambda: not page._workers)
    assert local_copy.read_bytes() == expected
    replies.append(("OK", False))
    page._save_preview_to_device()
    wait_until(qt_application, lambda: not page._ops_controller.saving)
    assert writes == [("original-device", "/folder/note.txt", False, expected)]
    editor.undo()
    assert editor.document().isModified() and page._preview_bytes() == payload
    editor.redo()
    assert not editor.document().isModified() and page._preview_bytes() == expected


@pytest.mark.ui
def test_paste_and_keyboard_do_not_duplicate_or_reassign_frame_markers(text_page, qt_application):
    from PySide6.QtCore import QMimeData, Qt
    from PySide6.QtGui import QInputMethodEvent, QTextCursor
    from PySide6.QtTest import QTest

    page, _, _, _, _ = text_page
    editor = page.preview_text_edit
    page._show_text_viewer("note.txt", b"a", False, "/folder/note.txt")
    mime = QMimeData()
    mime.setText("\ufdd0\ufdd1")
    editor.moveCursor(QTextCursor.MoveOperation.End)
    editor.insertFromMimeData(mime)
    assert page._preview_bytes() == "a\ufdd0\ufdd1".encode()
    QTest.keyClick(editor, Qt.Key.Key_Home)
    QTest.keyClick(editor, Qt.Key.Key_End)
    QTest.keyClick(editor, Qt.Key.Key_Return, Qt.KeyboardModifier.ShiftModifier)
    QTest.keyClick(editor, Qt.Key.Key_Return)
    event = QInputMethodEvent()
    event.setCommitString("汉🌐")
    qt_application.sendEvent(editor, event)
    expected = "a\ufdd0\ufdd1\u2028\n汉🌐"
    assert editor.preview_text() == expected
    cursor = editor.textCursor()
    cursor.setPosition(1)
    cursor.setPosition(2, QTextCursor.MoveMode.KeepAnchor)
    editor.setTextCursor(cursor)
    editor.insertPlainText("\n")
    assert editor.preview_text() == expected.replace("\ufdd0", "\n")
    editor.undo()
    assert editor.preview_text() == expected
    editor.moveCursor(QTextCursor.MoveOperation.End)
    event = QInputMethodEvent()
    event.setCommitString("甲\ufdd1乙\n丙")
    qt_application.sendEvent(editor, event)
    assert editor.preview_text() == expected + "甲\ufdd1乙\n丙"
    editor.undo()
    assert page._preview_bytes() == expected.encode()


@pytest.mark.ui
@pytest.mark.parametrize("sep", ["\ufdd0", "\ufdd1", "\u2029"])
def test_preview_dense_separators_obey_inclusive_first_block_budget(text_page, qt_application, sep):
    from tests.ui_geometry_helpers import wait_until

    page, _, _, _, _ = text_page
    content = (sep * 8192).encode()
    page._show_text_viewer("note.txt", content, False, "/folder/note.txt")
    edit = page.preview_text_edit
    assert 1 < edit.blockCount() <= 2048
    assert edit.isReadOnly() and page._preview_bytes() is None
    wait_until(qt_application, lambda: not edit.isReadOnly())
    assert edit.blockCount() == 8193 and page._preview_bytes() == content
    edit.insertPlainText("X")
    normalized = "\n" if sep == "\u2029" else sep
    assert page._preview_bytes() == ("X" + normalized * 8192).encode()
