"""文件变更批次的并发、快照和取消回归。"""

import ntpath
from types import SimpleNamespace

import pytest

from gui.features.file_explorer import FileExplorerPage
from models.file_explorer_worker import ADBWorker, TransferWorker

pytestmark = pytest.mark.ui


@pytest.fixture
def mutation_page(monkeypatch, qt_application):
    starts, feedback, refreshes = [], [], []
    monkeypatch.setattr(ADBWorker, "start", lambda worker: starts.append(worker))
    monkeypatch.setattr(
        "gui.features.file_explorer.ops.report_feedback",
        lambda *a, **k: feedback.append({**k, "message": a[3]}),
    )
    page = FileExplorerPage(device_ip="synthetic-device")
    page.current_path = "/target"
    monkeypatch.setattr(page, "_refresh", lambda: refreshes.append(True))
    yield page, starts, feedback, refreshes
    page.request_dispose()
    for worker in tuple(page._workers):
        page._prune_worker(worker)
    page.close()


def _submit(page, kind, count=3):
    if kind == "delete":
        page._request_delete([f"item-{i}" for i in range(count)])
    else:
        page.clipboard = [f"/source/item-{i}" for i in range(count)]
        page.copy_mode = kind == "copy"
        page._paste_items()


def _complete(page, worker, qt_application, *, failed=False):
    worker.result_ready.emit("failed" if failed else "ok", failed)
    qt_application.processEvents()
    page._prune_worker(worker)


def test_windows_path_rules_do_not_retarget_android_names(mutation_page, monkeypatch):
    from gui.features.file_explorer import list as listing
    from gui.features.file_explorer import ops

    page, starts, _, _ = mutation_page
    host = SimpleNamespace(path=ntpath)
    monkeypatch.setattr(ops, "os", host)
    monkeypatch.setattr(listing, "os", host, raising=False)
    batches = []
    monkeypatch.setattr(page._ops_controller, "_enqueue_batch", lambda *a: batches.append(a))
    names = ["plain.txt", r"dir\plain.txt", "C:plain.txt"]
    page.clipboard = ["/source/" + name for name in names]
    page.copy_mode = True
    page._paste_items()
    assert batches == [("copy", [
        (name, "/source/" + name, "/target/" + name) for name in names
    ], "/target")]
    page.current_path = r"/target/a\b"
    paths = []
    monkeypatch.setattr(page._list_controller, "_navigate", lambda path: paths.append(path))
    page._go_parent()
    assert paths == ["/target"]
    assert not starts


@pytest.mark.parametrize("kind", ["copy", "move", "push"])
def test_conflicting_targets_refuse_whole_batch(mutation_page, monkeypatch, kind):
    page, starts, feedback, refreshes = mutation_page
    monkeypatch.setattr(TransferWorker, "start", lambda worker: starts.append(worker))
    sources = ["/one/a.txt", "/two/b.txt", "/two/a.txt"]
    if kind == "push":
        monkeypatch.setattr(
            "gui.features.file_explorer.ops.QFileDialog.getOpenFileNames",
            lambda *_args: (sources, ""),
        )
        page._push_file()
    else:
        page.clipboard = sources.copy()
        page.copy_mode = kind == "copy"
        page._paste_items()
        assert page.clipboard == sources
    assert not starts and not page._workers and not page._transfers.is_running()
    assert not refreshes and len(feedback) == 1 and feedback[0]["level"] == "error"


@pytest.mark.parametrize("direction", ["pull", "push"])
@pytest.mark.parametrize("change", ["reselect", "navigate", "root", "draft"])
def test_file_picker_cannot_cross_context(mutation_page, monkeypatch, direction, change):
    page, starts, _, _ = mutation_page
    monkeypatch.setattr(page._ops_controller, "_global_save_dir", lambda: "")
    monkeypatch.setattr(TransferWorker, "start", lambda worker: starts.append(worker))

    def choose(*_args):
        if change == "reselect":
            page.set_device_selected(False)
            page.set_device_selected(True)
        elif change == "navigate":
            page.current_path = "/other"
        elif change == "root":
            page.root_cb.setChecked(True)
            page.root_cb.setChecked(False)
        else:
            page.path_field.setText("/draft")
        return ("save.txt" if direction == "pull" else ["send.txt"]), ""

    picker = "getSaveFileName" if direction == "pull" else "getOpenFileNames"
    monkeypatch.setattr(f"gui.features.file_explorer.ops.QFileDialog.{picker}", choose)
    if direction == "pull":
        page._pull_file("file.txt")
    else:
        page._push_file()
    assert not starts and not page._workers and not page._transfers.is_running()


def test_upload_does_not_refresh_later_context(mutation_page, monkeypatch, qt_application):
    page, starts, feedback, refreshes = mutation_page
    monkeypatch.setattr(TransferWorker, "start", lambda worker: starts.append(worker))
    monkeypatch.setattr(
        "gui.features.file_explorer.ops.QFileDialog.getOpenFileNames",
        lambda *_args: (["/synthetic/upload.txt"], ""),
    )
    page._push_file()
    assert len(starts) == 1
    page.root_cb.setChecked(True)
    refreshes.clear()
    worker = starts[0]
    worker.result_ready.emit("ok", False, "/target/upload.txt")
    qt_application.processEvents()
    page._prune_worker(worker)
    assert not refreshes
    assert page._ops_controller._last_batch_results == (("upload.txt", "succeeded", "ok"),)
    assert feedback[-1]["level"] == "success"


def test_write_refresh_survives_search_change(mutation_page, qt_application):
    page, starts, _, refreshes = mutation_page
    _submit(page, "delete", 1)
    page.search_field.setText("item")
    _complete(page, starts[0], qt_application)
    assert refreshes == [True]


@pytest.mark.parametrize("change", ["sort", "draft", "reselect"])
def test_large_write_refresh_respects_directory_identity(
    mutation_page, qt_application, change,
):
    from tests.ui_geometry_helpers import wait_until

    page, starts, _, refreshes = mutation_page
    page._on_ls_result("\n".join(
        f"-rw-r--r-- 1 shell shell 23 2026-09-13 12:30 item-{i}" for i in range(129)
    ), False)
    wait_until(qt_application, lambda: not page._directory_loading)
    assert page.table.rowCount() == 130
    before = page._directory_context()
    _submit(page, "delete", 1)
    page._header_clicked(page.NAME_COL)
    wait_until(qt_application, lambda: not page._directory_loading)
    if change == "draft":
        page.path_field.setText("/other")
    elif change == "reselect":
        page.set_device_selected(False)
        page.set_device_selected(True)
    _complete(page, starts[0], qt_application)
    assert refreshes == ([True] if change == "sort" else [])
    assert page._directory_context() != before


def test_root_pull_transfer_factory_failure_cleans_staged_path(
    mutation_page, qt_application, monkeypatch,
):
    page, starts, _, _ = mutation_page
    page.root_cb.setChecked(True)
    monkeypatch.setattr(
        "gui.features.file_explorer.ops.QFileDialog.getSaveFileName",
        lambda *_args: ("unused-local", ""),
    )

    def fail(*args, **kwargs):
        raise RuntimeError("synthetic factory failure")

    monkeypatch.setattr(page, "_run_transfer", fail)
    page._pull_file("file.png")
    _complete(page, starts[0], qt_application)
    assert len(starts) == 2 and "rm " in starts[1].args[1]
    starts[1].result_ready.emit("ok", False)
    starts[1].finished.emit()
    qt_application.processEvents()
    assert not page._transfers.is_running() and not page._workers


@pytest.mark.parametrize("last_started", [True, False])
def test_overlapping_uploads_refresh_after_last_batch(
    mutation_page, monkeypatch, qt_application, last_started,
):
    from tests.ui_geometry_helpers import wait_until

    page, starts, feedback, refreshes = mutation_page

    def start(worker):
        starts.append(worker)
        if len(starts) == 2 and not last_started:
            raise RuntimeError("synthetic startup failure")

    monkeypatch.setattr(TransferWorker, "start", start)
    for name in ("a", "b"):
        page._ops_controller._enqueue_batch(
            "push", [(name, f"/local/{name}", f"/target/{name}")], "/target",
        )
    assert len(starts) == 1
    starts[0].result_ready.emit("ok", False, "/target/a")
    qt_application.processEvents()
    page._prune_worker(starts[0])
    assert len(starts) == 2 and not refreshes
    if last_started:
        starts[1].result_ready.emit("ok", False, "/target/b")
        qt_application.processEvents()
        page._prune_worker(starts[1])
    wait_until(qt_application, lambda: not page._workers)
    assert refreshes == [True]
    assert [entry["level"] for entry in feedback] == [
        "success", "success" if last_started else "error",
    ]


@pytest.mark.parametrize("reason", ["stop", "deselect"])
def test_stop_in_worker_factory_does_not_start_command(mutation_page, monkeypatch, reason):
    page, starts, _, refreshes = mutation_page
    factory = page._run_adb

    def create(*args, **kwargs):
        worker = factory(*args, **kwargs)
        if reason == "stop":
            page._transfers.request_stop()
        else:
            page.set_device_selected(False)
        return worker

    monkeypatch.setattr(page, "_run_adb", create)
    _submit(page, "delete", 3)
    assert not starts and not page._workers and not refreshes
    assert not page._transfers.is_running() and not page._ops_controller.mutating
    assert page._ops_controller._last_batch_results == tuple(
        (f"item-{i}", "cancelled", "") for i in range(3)
    )


@pytest.mark.parametrize("reason", ["pending", "never_started"])
def test_root_copy_not_launched_releases_hold_without_remote_delete(
    mutation_page, monkeypatch, qt_application, reason,
):
    from tests.ui_geometry_helpers import wait_until

    page, starts, _, _ = mutation_page
    monkeypatch.setattr(
        "gui.features.file_explorer.ops.QFileDialog.getSaveFileName",
        lambda *_args: ("unused-local", ""),
    )
    page.root_cb.setChecked(True)
    if reason == "pending":
        page._transfers.enqueue(page._run_adb("shell", "synthetic"))
    page._pull_file("file")
    assert page._transfers._holds and len(starts) == 1
    if reason == "pending":
        page.set_device_selected(False)
        page._prune_worker(starts[0])
    wait_until(qt_application, lambda: not page._workers or len(starts) > 1, timeout_ms=750)
    assert len(starts) == 1
    assert not page._workers and not page._transfers.is_running()


@pytest.mark.parametrize("owner", ["pull", "preview"])
@pytest.mark.parametrize("failure", ["factory", "silent", "running"])
def test_owned_cleanup_start_failure_does_not_block_close(
    mutation_page, qt_application, monkeypatch, owner, failure,
):
    from tests.ui_geometry_helpers import wait_until

    page, starts, _, _ = mutation_page
    running = [failure == "running"]
    if failure == "factory":
        def create(*args, **kwargs):
            raise RuntimeError("synthetic factory failure")

        monkeypatch.setattr(page, "_run_adb", create)
    if failure == "running":
        def start(worker):
            starts.append(worker)
            worker.isRunning = lambda: running[0]
            raise RuntimeError("synthetic error after launch")

        monkeypatch.setattr(ADBWorker, "start", start)
    token = page._transfers.hold_cleanup()
    path = "/data/local/tmp/adblab-synthetic"
    try:
        if owner == "pull":
            page._ops_controller._cleanup_owned_pull(path, page.device_ip, token)
        else:
            page._view_controller._finish_request(SimpleNamespace(
                finished=False, temporary_path="", remote_path=path, cleanup_token=token,
                identity=(page.device_ip,),
            ))
        if failure == "factory":
            assert not starts and page.request_dispose()
        else:
            assert len(starts) == 1 and page.request_dispose() is False
            assert token in page._transfers._holds
    finally:
        running[0] = False
    if failure == "running":
        starts[0].finished.emit()
    wait_until(qt_application, lambda: page._disposed, timeout_ms=750)
    assert not page._workers and not page._transfers.is_running()


def test_unstarted_preview_copy_does_not_schedule_delete(mutation_page, qt_application):
    from tests.ui_geometry_helpers import wait_until

    page, starts, _, _ = mutation_page
    page.root_cb.setChecked(True)
    page._view_file("test.png", True)
    assert len(starts) == 1
    _complete(page, starts[0], qt_application, failed=True)
    assert len(starts) == 2 and "adblab-preview-" in starts[1].args[1]
    wait_until(qt_application, lambda: not page._workers or len(starts) > 2, timeout_ms=750)
    assert len(starts) == 2 and not page._transfers.is_running()
    assert not page._view_controller._temporary_files


@pytest.mark.parametrize("stage", ["version", "copy", "pull"])
def test_preview_construction_failure_releases_owned_resources(
    mutation_page, qt_application, monkeypatch, stage,
):
    page, starts, _, _ = mutation_page
    page.root_cb.setChecked(True)
    create = page._run_adb

    def fail(*args, **kwargs):
        raise RuntimeError("synthetic construction failure")

    if stage == "version":
        monkeypatch.setattr(page, "_run_adb", fail)
    page._view_file("test.png", True)
    if stage != "version":
        if stage == "copy":
            monkeypatch.setattr(page, "_run_adb", fail)
        _complete(page, starts[0], qt_application, failed=True)
    if stage == "pull":
        monkeypatch.setattr(page, "_run_transfer", fail)
        _complete(page, starts[1], qt_application)
        assert len(starts) == 3 and "rm " in starts[2].args[1]
        starts[2].result_ready.emit("ok", False)
        starts[2].finished.emit()
        qt_application.processEvents()
    monkeypatch.setattr(page, "_run_adb", create)
    assert not page._workers and not page._transfers.is_running()
    assert not page._view_controller._temporary_files
    assert page._view_controller._request is None


@pytest.mark.parametrize("kind", ["copy", "move", "delete", "push"])
def test_large_batch_only_constructs_active_worker(mutation_page, monkeypatch, kind):
    page, starts, _, refreshes = mutation_page
    monkeypatch.setattr(TransferWorker, "start", lambda worker: starts.append(worker))
    if kind == "push":
        files = [f"/source/item-{i}" for i in range(2048)]
        monkeypatch.setattr(
            "gui.features.file_explorer.ops.QFileDialog.getOpenFileNames",
            lambda *_args: (files, ""),
        )
        page._push_file()
    else:
        _submit(page, kind, 2048)
    assert len(page._workers) == len(starts) == 1
    page.set_device_selected(False)
    page._prune_worker(starts[0])
    assert len(starts) == 1 and not page._workers and not refreshes
    assert page._ops_controller._last_batch_results == tuple(
        (f"item-{i}", "cancelled", "") for i in range(2048)
    )


def test_silent_mutation_start_failure_releases_batch(mutation_page, qt_application):
    from tests.ui_geometry_helpers import wait_until

    page, starts, _, refreshes = mutation_page
    _submit(page, "copy", 2)
    wait_until(qt_application, lambda: not page._workers, timeout_ms=750)
    assert len(starts) == 2
    assert [result[1] for result in page._ops_controller._last_batch_results] == [
        "failed", "failed",
    ]
    assert not page._ops_controller.mutating and not page._transfers.is_running()
    assert not refreshes


def test_start_exception_after_dispatch_does_not_overlap_mutations(
    mutation_page, qt_application, monkeypatch,
):
    from PySide6.QtTest import QTest

    page, starts, _, _ = mutation_page
    running = [True]

    def start(worker):
        starts.append(worker)
        if len(starts) == 1:
            worker.isRunning = lambda: running[0]
            raise RuntimeError("synthetic error after launch")

    monkeypatch.setattr(ADBWorker, "start", start)
    _submit(page, "move", 2)
    try:
        QTest.qWait(40)
        assert len(starts) == 1 and starts[0] in page._workers
        assert not page._transfers._start_failure_pending
    finally:
        running[0] = False
    _complete(page, starts[0], qt_application)
    assert len(starts) == 2
    _complete(page, starts[1], qt_application)
    assert [result[1] for result in page._ops_controller._last_batch_results] == [
        "succeeded", "succeeded",
    ]


def test_mutation_factory_failure_keeps_remaining_items(mutation_page, qt_application, monkeypatch):
    from tests.ui_geometry_helpers import wait_until

    page, starts, _, _ = mutation_page
    run = page._run_adb
    attempts = []

    def create(*args, **kwargs):
        attempts.append(args)
        if len(attempts) == 1:
            raise RuntimeError("synthetic construction failure")
        return run(*args, **kwargs)

    monkeypatch.setattr(page, "_run_adb", create)
    _submit(page, "move", 2)
    wait_until(qt_application, lambda: len(starts) == 1)
    assert "item-1" in starts[0].args[1]
    _complete(page, starts[0], qt_application)
    assert [item[1] for item in page._ops_controller._last_batch_results] == ["failed", "succeeded"]
    assert not page._workers and not page._ops_controller.mutating


@pytest.mark.parametrize("kind", ["delete", "copy", "move"])
def test_mutations_are_serial_and_refresh_once_after_partial_failure(
    mutation_page, qt_application, kind,
):
    page, starts, feedback, refreshes = mutation_page
    _submit(page, kind, 100)
    assert len(starts) == 1
    _submit(page, kind)
    assert len(page._workers) + len(page._transfers._queue) == 100
    for i in range(100):
        assert len(starts) == i + 1
        assert page._workers == [starts[i]]
        assert len(page._transfers._queue) == 99 - i
        assert not refreshes
        _complete(page, starts[i], qt_application, failed=i == 1)
    assert refreshes == [True]
    assert len(feedback) == 1
    assert feedback[0]["level"] == "error"
    results = page._ops_controller._last_batch_results
    assert len(results) == 100
    assert [name for name, _, _ in results] == [f"item-{i}" for i in range(100)]
    assert sum(state == "succeeded" for _, state, _ in results) == 99
    assert results[1][1] == "failed"
    assert not page._workers
    _submit(page, kind, 1)
    assert len(starts) == 101


@pytest.mark.parametrize("kind", ["delete", "copy", "move"])
@pytest.mark.parametrize("reason", ["offline", "deselected", "close"])
def test_mutation_pending_items_are_cancelled_without_replay(mutation_page, reason, kind):
    page, starts, feedback, refreshes = mutation_page
    _submit(page, kind)
    assert len(starts) == 1
    if reason == "offline":
        page.set_device_connected(False)
        page.set_device_connected(True)
    elif reason == "deselected":
        page.set_device_selected(False)
        page.set_device_selected(True)
    else:
        page.request_dispose()
    page._prune_worker(starts[0])
    assert len(starts) == 1
    assert all(state == "cancelled" for _, state, _ in page._ops_controller._last_batch_results)
    assert not page._transfers.is_running()
    assert not page._workers
    if reason == "close":
        assert not feedback
        assert not refreshes


@pytest.mark.parametrize("kind", ["delete", "copy", "move"])
def test_mutations_keep_original_device_path_and_root(mutation_page, qt_application, kind):
    page, starts, _, refreshes = mutation_page
    page.root_cb.setChecked(True)
    _submit(page, kind, 2)
    assert len(starts) == 1
    page.current_path = "/elsewhere"
    page.device_ip = "different-synthetic-device"
    page.root_cb.setChecked(False)
    _complete(page, starts[0], qt_application)
    second = starts[1]
    assert second.device_ip == "synthetic-device"
    assert "/target/item-1" in second.args[1]
    assert "su -c" in second.args[1]
    _complete(page, second, qt_application)
    assert not refreshes


def test_mutation_start_failure_settles_and_runs_next(mutation_page, monkeypatch, qt_application):
    from tests.ui_geometry_helpers import wait_until

    page, starts, feedback, refreshes = mutation_page

    def start(worker):
        starts.append(worker)
        if len(starts) == 1:
            raise RuntimeError("synthetic launch failure")

    monkeypatch.setattr(ADBWorker, "start", start)
    _submit(page, "delete", 2)
    wait_until(qt_application, lambda: len(starts) == 2)
    _complete(page, starts[1], qt_application)
    assert page._ops_controller._last_batch_results[0][1] == "failed"
    assert page._ops_controller._last_batch_results[1][1] == "succeeded"
    assert len(feedback) == len(refreshes) == 1
    assert not page._transfers.is_running()


def test_mutation_failure_summary_preserves_actionable_reason(mutation_page, qt_application):
    page, starts, feedback, _ = mutation_page
    _submit(page, "delete", 1)
    starts[0].result_ready.emit("Permission denied", True)
    qt_application.processEvents()
    page._prune_worker(starts[0])
    assert len(feedback) == 1
    assert "item-0" in feedback[0]["message"]
    assert "Permission denied" in feedback[0]["message"]
