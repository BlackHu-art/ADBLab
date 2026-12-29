import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from models.file_explorer_worker import TransferWorker

pytestmark = pytest.mark.ui


def test_download_only_creates_active_worker_and_keeps_batch_snapshot(monkeypatch, qt_application):
    from gui.features.file_explorer import FileExplorerPage

    starts = []
    monkeypatch.setattr(TransferWorker, "start", lambda w: starts.append(w))
    monkeypatch.setattr("gui.features.file_explorer.ops.report_feedback", lambda *a, **k: None)
    page = FileExplorerPage(device_ip="device-test")
    items = [(str(i), f"/remote/{i}", f"local-{i}") for i in range(2048)]
    try:
        page._ops_controller._enqueue_batch("pull", items, page.current_path)
        assert len(starts) == len(page._workers) == 1
        assert page._transfers.is_running()
        items.clear()
        page.current_path = "/other"
        first = starts[0]
        first.result_ready.emit("ok", False, "local-0")
        qt_application.processEvents()
        page._prune_worker(first)
        assert len(starts) == 2 and page._workers == [starts[1]]
        assert starts[1].download_batch is first.download_batch
        page.set_device_connected(False)
        page._prune_worker(starts[1])
        results = page._ops_controller._last_batch_results
        assert len(results) == 2048 and results[0] == ("0", "succeeded", "ok")
        assert all(row == (str(i), "cancelled", "") for i, row in enumerate(results[1:], 1))
        assert not page._transfers.is_running() and not page._workers
    finally:
        page.close()


@pytest.mark.parametrize("failure", ["create", "bind", "silent"])
def test_download_preparation_failure_advances_once_and_releases_page(
    qt_application, monkeypatch, failure,
):
    from gui.features.file_explorer import FileExplorerPage
    from tests.ui_geometry_helpers import wait_until

    page = FileExplorerPage(device_ip="device-test")
    feedback = []
    attempts = []
    create, connect = page._run_transfer, page._connect_worker_ui

    def make(*args, **kwargs):
        attempts.append(args[1])
        if failure == "create" and len(attempts) == 1:
            raise OSError("private path")
        return create(*args, **kwargs)

    def bind(*args, **kwargs):
        if failure == "bind" and len(attempts) == 1:
            raise RuntimeError("private path")
        return connect(*args, **kwargs)

    def start(worker):
        if failure != "silent" or len(attempts) == 2:
            worker.result_ready.emit("ok", False, "b")
            worker.finished.emit()

    monkeypatch.setattr(page, "_run_transfer", make)
    monkeypatch.setattr(page, "_connect_worker_ui", bind)
    monkeypatch.setattr(TransferWorker, "start", start)
    monkeypatch.setattr(
        "gui.features.file_explorer.ops.report_feedback", lambda *a, **k: feedback.append(a),
    )
    try:
        page._ops_controller._enqueue_batch(
            "pull", [("a", "/a", "a"), ("b", "/b", "b")], page.current_path,
        )
        wait_until(qt_application, lambda: not page._transfers.is_running() and not page._workers)
        assert attempts == ["/a", "/b"]
        first, second = page._ops_controller._last_batch_results
        assert first[:2] == ("a", "failed") and "private" not in first[2]
        assert second == ("b", "succeeded", "ok")
        assert len(feedback) == 1 and "private" not in str(feedback[0])
    finally:
        page.close()


@pytest.mark.parametrize("names", [
    ("Test.txt", "test.txt"), ("é.txt", "e\u0301.txt"), ("one.txt", "two.txt"),
])
def test_batch_checks_all_names_on_destination_volume_before_transfer(
    qt_application, monkeypatch, tmp_path, names,
):
    from gui.features.file_explorer import FileExplorerPage
    from services.file_download import SafeFileDownload
    from tests.ui_geometry_helpers import wait_until

    root = tmp_path / "destination"
    root.mkdir()
    first, second = (root / name for name in names)
    first.write_bytes(b"old")
    same_file = second.exists()
    starts = []

    def capture(self, command, path, **kwargs):
        assert threading.current_thread() is not threading.main_thread()
        starts.append(command)
        if "cat --" in command:
            name = next(name for name in names if name in command)
            Path(path).write_bytes(name.encode())
        else:
            Path(path).write_bytes(b"FILE")

    monkeypatch.setattr(SafeFileDownload, "_capture", capture)
    monkeypatch.setattr("gui.features.file_explorer.ops.report_feedback", lambda *a, **k: None)
    page = FileExplorerPage(device_ip="device-test")
    try:
        page._ops_controller._enqueue_batch(
            "pull", [(name, f"/{name}", str(root / name)) for name in names], page.current_path,
        )
        wait_until(qt_application, lambda: not page._workers)
        results = page._ops_controller._last_batch_results
        assert [name for name, *_ in results] == list(names)
        if same_file:
            assert not starts
            assert all(state == "failed" and "重名" in detail for _, state, detail in results)
            assert list(root.iterdir()) == [first]
            assert first.read_bytes() == b"old"
        else:
            assert [state for _, state, _ in results] == ["succeeded", "succeeded"]
            assert [first.read_bytes(), second.read_bytes()] == [name.encode() for name in names]
            assert len(list(root.iterdir())) == 2
    finally:
        page.close()


def test_cancel_only_requests_stop(monkeypatch):
    worker = TransferWorker("device-test", ["pull", "/a", "a"])
    requests = []
    monkeypatch.setattr(worker._process_runner, "request_stop", lambda key: requests.append(key))
    monkeypatch.setattr(
        worker._process_runner, "stop", lambda *a, **k: pytest.fail("blocking stop")
    )
    worker.abort()
    worker.abort()
    assert worker._aborted.is_set()
    assert requests


def test_cancel_before_run_never_launches(monkeypatch):
    worker = TransferWorker("device-test", ["pull", "/a", "a"])
    monkeypatch.setattr(
        worker._process_runner, "start", lambda *a, **k: pytest.fail("cancelled launch")
    )
    worker.request_stop()
    worker.run()
    assert not worker.is_active()


def test_preview_cleanup_releases_token_when_start_fails(qt_application, monkeypatch):
    from gui.features.file_explorer import view as view

    worker = Mock()
    worker.start.side_effect = RuntimeError("pool exhausted")
    frame = SimpleNamespace(
        _run_adb=Mock(return_value=worker),
        _transfers=SimpleNamespace(release_cleanup=Mock()),
        _closing=False,
    )
    controller = view.FileExplorerView.__new__(view.FileExplorerView)
    controller._frame = frame
    controller._request = None
    request = SimpleNamespace(
        finished=False,
        temporary_path="",
        remote_path="/sdcard/photo.jpg",
        cleanup_token="token",
        identity=("device-1",),
    )
    monkeypatch.setattr(view, "LogService", lambda: SimpleNamespace(log=Mock()))

    controller._finish_request(request)

    frame._transfers.release_cleanup.assert_called_once_with("token")


def test_root_pull_cleanup_releases_token_when_start_fails(qt_application, monkeypatch):
    from gui.features.file_explorer import ops as ops

    worker = Mock()
    worker.start.side_effect = RuntimeError("pool exhausted")
    frame = SimpleNamespace(
        _run_adb=Mock(return_value=worker),
        _transfers=SimpleNamespace(release_cleanup=Mock()),
        _connect_worker_ui=Mock(),
        _closing=False,
    )
    fake = SimpleNamespace(_frame=frame)
    monkeypatch.setattr(ops, "LogService", lambda: SimpleNamespace(log=Mock()))

    ops.FileExplorerOps._cleanup_owned_pull(
        fake, "/data/local/tmp/x", "device-1", "token",
    )

    frame._transfers.release_cleanup.assert_called_once_with("token")


def test_force_stop_keeps_residual_until_actual_process_exit(monkeypatch):
    worker = TransferWorker("device-test", ["pull", "/a", "a"])
    alive = [True]
    worker._proc = SimpleNamespace(poll=lambda: None if alive[0] else 0)
    monkeypatch.setattr(worker._process_runner, "request_stop", lambda key: True)
    monkeypatch.setattr(worker._process_runner, "force_stop", lambda *a, **k: True)
    assert not worker.force_stop(0)
    assert worker.is_active()
    alive[0] = False
    assert worker.wait_stopped(0)


def test_cancel_during_start_reissues_stop_and_preserves_live_process(monkeypatch):
    worker = TransferWorker("device-test", ["push", "a", "/a"])
    requests = []
    proc = SimpleNamespace(poll=lambda: None, stdout=None)

    def launch(*args, **kwargs):
        worker.request_stop()
        return proc

    monkeypatch.setattr(worker._process_runner, "start", launch)
    monkeypatch.setattr(worker._process_runner, "request_stop", lambda key: requests.append(key))
    monkeypatch.setattr(
        worker._process_runner, "stop", lambda *a, **k: pytest.fail("live process forgotten")
    )
    worker.run()
    assert len(requests) >= 2
    assert worker.is_active()


def test_cancel_unblocks_stdout_reader(monkeypatch):
    worker = TransferWorker("device-test", ["push", "a", "/a"])
    reading = threading.Event()
    stopped = threading.Event()

    def readline():
        reading.set()
        assert stopped.wait(2)
        return ""

    proc = SimpleNamespace(
        stdout=SimpleNamespace(readline=readline), poll=lambda: 0 if stopped.is_set() else None
    )
    monkeypatch.setattr(worker._process_runner, "start", lambda *a, **k: proc)
    monkeypatch.setattr(worker._process_runner, "request_stop", lambda key: stopped.set())
    monkeypatch.setattr(worker._process_runner, "stop", lambda *a, **k: 0)
    worker.start()
    try:
        assert reading.wait(2)
        worker.abort()
        assert worker.wait(2000)
        assert not worker.is_active()
    finally:
        stopped.set()
        worker.wait(2000)


def test_queue_serial_preview_priority_and_cancelled_terminal(qt_application):
    from PySide6.QtCore import QObject, Signal

    from gui.features.file_explorer.transfers import FileTransferCoordinator

    starts = []
    terminals = []

    class Worker(QObject):
        finished = Signal()

        def __init__(self, name):
            super().__init__()
            self.name = name
            self.running = False

        def start(self):
            self.running = True
            starts.append(self.name)

        def isRunning(self):
            return self.running

        def abort(self):
            self.running = False

    frame = SimpleNamespace(
        _can_operate=lambda: True, _workers=[], _finish_async_dispose=lambda: None
    )
    coordinator = FileTransferCoordinator(frame)
    first, second, preview = (Worker(name) for name in ("first", "second", "preview"))
    for worker in (first, second):
        coordinator.enqueue(worker, on_terminal=lambda w=worker: terminals.append(w.name))
    coordinator.enqueue(preview, preview=True, on_terminal=lambda: terminals.append("preview"))
    assert starts == ["first"]
    first.running = False
    coordinator.worker_finished(first)
    assert starts == ["first", "preview"]
    coordinator.cancel_pending()
    assert terminals == ["first", "second"]
    preview.running = False
    coordinator.worker_finished(preview)
    assert terminals == ["first", "second", "preview"]
    assert starts == ["first", "preview"]


def test_cleanup_obligation_keeps_dynamic_shutdown_active():
    from gui.features.file_explorer.transfers import FileTransferCoordinator

    frame = SimpleNamespace(
        _can_operate=lambda: True, _workers=[], _finish_async_dispose=lambda: None
    )
    coordinator = FileTransferCoordinator(frame)
    token = coordinator.hold_cleanup()
    coordinator.request_stop()
    assert coordinator.is_running()
    assert not coordinator.wait(0)
    coordinator.release_cleanup(token)
    assert not coordinator.is_running()


@pytest.mark.parametrize("checking", [[True, False], [True, True, False]])
def test_natural_completion_join_race_retries_terminal_without_abort(monkeypatch, checking):
    from gui.features.file_explorer import FileExplorerPage
    from models.file_explorer_worker import ADBWorker

    monkeypatch.setattr(ADBWorker, "start", lambda worker: None)
    page = FileExplorerPage(device_ip="device-test")
    worker = page._run_adb("shell", "unused")
    terminal = []
    coordinator = page._transfers
    coordinator.enqueue(worker, on_terminal=lambda: terminal.append(True))
    checks = list(checking)

    def active(candidate):
        return checks.pop(0) if checks else False

    monkeypatch.setattr(coordinator, "worker_active", active)
    page._prune_worker(worker)
    assert worker in page._workers
    coordinator._poll()
    coordinator._poll()
    assert terminal == [True]
    assert worker not in page._workers
    assert not worker._aborted.is_set()
    assert not coordinator.is_running()
    page.close()


@pytest.mark.parametrize(
    "direction,origin_changed,refreshes",
    [("pull", False, 0), ("push", False, 1), ("push", True, 0)],
)
def test_batch_serial_partial_failure_and_refresh(
    monkeypatch, direction, origin_changed, refreshes
):
    from gui.features.file_explorer import FileExplorerPage

    starts = []
    feedback = []
    monkeypatch.setattr(TransferWorker, "start", lambda worker: starts.append(worker))
    monkeypatch.setattr(
        "gui.features.file_explorer.ops.report_feedback", lambda *a, **k: feedback.append(k)
    )
    page = FileExplorerPage(device_ip="device-test")
    refreshed = []
    monkeypatch.setattr(page, "_refresh", lambda: refreshed.append(True))
    page._ops_controller._enqueue_batch(
        direction, [("a", "/a", "a"), ("b", "/b", "b")], page.current_path
    )
    assert len(starts) == 1
    first = starts[0]
    first.result_ready.emit("first failed", True, "a")
    from PySide6.QtWidgets import QApplication

    QApplication.processEvents()
    page._prune_worker(first)
    assert len(starts) == 2
    if origin_changed:
        page.current_path = "/other"
    second = starts[1]
    second.result_ready.emit("second OK", False, "b")
    QApplication.processEvents()
    page._prune_worker(second)
    assert len(refreshed) == refreshes
    assert len(feedback) == 1
    assert page._ops_controller._last_batch_results == (
        ("a", "failed", "first failed"),
        ("b", "succeeded", "second OK"),
    )
    page.close()


@pytest.mark.parametrize("stop_reason", ["deselected", "offline", "close"])
def test_batch_drops_pending_without_reconnect_replay(monkeypatch, stop_reason):
    from gui.features.file_explorer import FileExplorerPage

    starts = []
    monkeypatch.setattr(TransferWorker, "start", lambda worker: starts.append(worker))
    monkeypatch.setattr("gui.features.file_explorer.ops.report_feedback", lambda *a, **k: None)
    page = FileExplorerPage(device_ip="device-test")
    page._ops_controller._enqueue_batch(
        "pull", [("a", "/a", "a"), ("b", "/b", "b")], page.current_path
    )
    if stop_reason == "deselected":
        page.set_device_selected(False)
        page.set_device_selected(True)
    elif stop_reason == "offline":
        page.set_device_connected(False)
        page.set_device_connected(True)
    else:
        page.request_dispose()
    page._prune_worker(starts[0])
    assert len(starts) == 1
    assert page._ops_controller._last_batch_results[1] == ("b", "cancelled", "")
    assert not page._workers
    page.close()


def test_root_pull_cancelled_copy_cleans_owned_path_on_fixed_device(monkeypatch):
    from PySide6.QtWidgets import QApplication

    from gui.features.file_explorer import FileExplorerPage
    from models.file_explorer_worker import ADBWorker

    starts = []
    monkeypatch.setattr(ADBWorker, "start", lambda worker: starts.append(worker))
    monkeypatch.setattr(TransferWorker, "start", lambda worker: starts.append(worker))
    monkeypatch.setattr(
        "gui.features.file_explorer.ops.QFileDialog.getSaveFileName",
        lambda *a, **k: ("unused-local", ""),
    )
    page = FileExplorerPage(device_ip="device-test")
    page.root_cb.setChecked(True)
    page._pull_file("same.png")
    prepare = starts[0]
    assert "/data/local/tmp/same.png" not in prepare.args[1]
    assert "adblab-pull-" in prepare.args[1]
    page.root_cb.setChecked(False)
    assert page.request_dispose() is False
    assert len(starts) == 2
    cleanup = starts[1]
    assert cleanup.device_ip == "device-test"
    assert "su -c" in cleanup.args[1]
    assert "rm " in cleanup.args[1]
    assert not cleanup._aborted.is_set()
    cleanup.finished.emit()
    QApplication.processEvents()
    assert not page._transfers.is_running()
    assert page._disposed


def test_batch_thread_start_failure_is_failed_and_next_item_still_runs(monkeypatch, qt_application):
    from gui.features.file_explorer import FileExplorerPage
    from tests.ui_geometry_helpers import wait_until

    starts = []
    feedback = []

    def start(worker):
        starts.append(worker)
        if len(starts) == 1:
            raise RuntimeError("private path must not be disclosed")

    monkeypatch.setattr(TransferWorker, "start", start)
    monkeypatch.setattr(
        "gui.features.file_explorer.ops.report_feedback", lambda *a, **k: feedback.append(k)
    )
    page = FileExplorerPage(device_ip="device-test")
    page._ops_controller._enqueue_batch(
        "pull", [("a", "/a", "a"), ("b", "/b", "b")], page.current_path
    )
    wait_until(qt_application, lambda: len(starts) == 2)
    second = starts[1]
    second.result_ready.emit("second OK", False, "b")
    second.finished.emit()
    wait_until(qt_application, lambda: not page._workers)

    results = page._ops_controller._last_batch_results
    assert results[0][0:2] == ("a", "failed")
    assert "private path" not in results[0][2]
    assert results[1] == ("b", "succeeded", "second OK")
    assert len(feedback) == 1
    assert feedback[0]["level"] == "error"
    assert not page._transfers.is_running()
    page.close()


@pytest.mark.parametrize("callback_failure", [None, "terminal", "cleanup"])
def test_start_failure_delivers_terminal_and_cleanup_once_despite_callback_failure(
    monkeypatch, qt_application, callback_failure,
):
    from PySide6.QtCore import Qt

    from gui.features.file_explorer import FileExplorerPage
    from models.file_explorer_worker import ADBWorker
    from tests.ui_geometry_helpers import wait_until

    starts = []
    results = []
    calls = []
    logs = []

    def start(worker):
        starts.append(worker)
        if len(starts) == 1:
            raise RuntimeError("failed to start")

    def callback(name):
        calls.append(name)
        if callback_failure == name:
            raise ValueError("private cleanup details")

    monkeypatch.setattr(ADBWorker, "start", start)
    monkeypatch.setattr("core.log_service.LogService.log", lambda *a, **k: logs.append(a))
    page = FileExplorerPage(device_ip="device-test")
    cleanup_token = page._transfers.hold_cleanup() if callback_failure == "cleanup" else None
    first = page._run_adb("shell", "unused-first")
    first.result_ready.connect(
        lambda output, failed: results.append((output, failed)), Qt.ConnectionType.QueuedConnection,
    )

    def terminal():
        assert results and results[-1][1] is True
        callback("terminal")

    page._transfers.enqueue(first, on_terminal=terminal, cleanup=lambda: callback("cleanup"))
    second = page._run_adb("shell", "unused-second")
    page._transfers.enqueue(second)
    wait_until(qt_application, lambda: len(starts) == 2)
    assert calls == ["terminal", "cleanup"]
    page._prune_worker(first)
    assert calls == ["terminal", "cleanup"]
    page._prune_worker(second)
    assert page._transfers.is_running() is (cleanup_token is not None)
    if cleanup_token is not None:
        page._transfers.release_cleanup(cleanup_token)
    assert not page._transfers.is_running()
    if callback_failure:
        assert any("ValueError" in str(message) for message in logs)
    assert all("private cleanup details" not in str(message) for message in logs)
    page.close()
