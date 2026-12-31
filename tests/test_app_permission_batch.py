"""权限写入批次的去重、串行、取消和完成刷新契约。"""

import pytest
from PySide6.QtCore import QObject, Signal
from PySide6.QtTest import QSignalSpy

from gui.dialogs.app_manager_details import AppDetailsPage

pytestmark = pytest.mark.ui


class PermissionWorker(QObject):
    user_context_loaded = Signal(int)
    app_details_loaded = Signal(dict)
    permissions_loaded = Signal(list, list, list)
    operation_done = Signal(str)
    operation_feedback = Signal(str, str)
    log_message = Signal(str)
    finished = Signal()

    def __init__(self, device, operation, **kwargs):
        super().__init__()
        self.device = device
        self.operation = operation
        self.kwargs = kwargs
        self.running = False
        self.aborted = False

    def start(self):
        self.running = True

    def isRunning(self):
        return self.running

    def abort(self):
        self.aborted = True

    def finish(self, success=True):
        if success and not self.aborted and self.operation == "modify_permission":
            self.operation_done.emit("permissions_changed")
        elif not success:
            self.operation_feedback.emit("error", "Permission denied")
        self.running = False
        self.finished.emit()


@pytest.fixture
def permission_page(qt_application, monkeypatch):
    workers = []

    def create_worker(*args, **kwargs):
        worker = PermissionWorker(*args, **kwargs)
        workers.append(worker)
        return worker

    monkeypatch.setattr("gui.dialogs.app_manager_details.AppManagerWorker", create_worker)
    monkeypatch.setattr("gui.dialogs.app_manager_details.report_feedback", lambda *a, **kw: None)
    page = AppDetailsPage(device_ip="permission-test", package_name="com.example.app")
    page.set_android_user(0)
    page._loaded_package = page.package_name
    page._set_load_state("ready", "loaded snapshot")
    page._op([], ["android.permission.CAMERA", "android.permission.RECORD_AUDIO"], [
        ("android.permission.CAMERA", False),
    ])
    page._ta(page.requested_list)
    page._ta(page.runtime_list)
    yield page, workers
    page.request_dispose("test")
    for worker in workers:
        if worker.running:
            worker.finish()
    qt_application.processEvents()
    page.close()


@pytest.mark.parametrize("first_success", [True, False])
def test_permissions_are_deduplicated_serial_and_refresh_once(
    permission_page, qt_application, first_success,
):
    page, workers = permission_page
    page._mp("grant")
    page._mp("revoke")
    page.retry_load()
    assert len(workers) == 1
    assert workers[0].kwargs == {
        "package_name": "com.example.app", "permission": "android.permission.CAMERA",
        "action": "grant", "user_id": 0,
    }
    assert not page.grant_btn.isEnabled() and not page.revoke_btn.isEnabled()
    assert not page.retry_btn.isEnabled()
    workers[0].finish(first_success)
    qt_application.processEvents()
    assert [worker.operation for worker in workers] == ["modify_permission"] * 2
    assert workers[1].kwargs["permission"] == "android.permission.RECORD_AUDIO"
    assert workers[1].kwargs["action"] == "grant"
    workers[1].finish()
    qt_application.processEvents()
    assert [worker.operation for worker in workers] == [
        "modify_permission", "modify_permission", "permissions",
    ]
    assert page.grant_btn.isEnabled() and page.revoke_btn.isEnabled()


@pytest.mark.parametrize("cancel", ["deselect", "disconnect", "close", "switch_package"])
def test_permission_batch_drops_pending_work_at_lifecycle_boundary(
    permission_page, qt_application, cancel,
):
    page, workers = permission_page
    ready = QSignalSpy(page.dispose_ready)
    page._mp("grant")
    assert len(workers) == 1
    if cancel == "deselect":
        page.set_device_selected(False)
        page.set_device_selected(True)
    elif cancel == "disconnect":
        page.set_device_connected(False)
        page.set_device_connected(True)
    elif cancel == "switch_package":
        page.activate({"package_name": "com.example.other"})
        assert workers[0].aborted
    else:
        assert page.request_dispose("close") is False
        assert workers[0].aborted
        assert ready.count() == 0
    workers[0].finish()
    qt_application.processEvents()
    assert [worker.operation for worker in workers].count("modify_permission") == 1
    assert not any(worker.operation == "permissions" for worker in workers)
    if cancel == "close":
        assert ready.count() == 1
    elif cancel == "switch_package":
        assert workers[-1].kwargs["package_name"] == "com.example.other"
    else:
        assert page.grant_btn.isEnabled()


def test_silent_permission_refusal_releases_queue_and_refreshes_once(
    permission_page, qt_application, monkeypatch,
):
    from gui.workers.app_manager import AppManagerWorker
    from tests.ui_geometry_helpers import wait_until

    page, _ = permission_page
    starts = []
    monkeypatch.setattr("gui.features.app_manager.details.AppManagerWorker", AppManagerWorker)
    monkeypatch.setattr(
        AppManagerWorker, "start", lambda worker: starts.append(worker.operation),
    )
    page._mp("grant")
    wait_until(qt_application, lambda: not page._workers, timeout_ms=750)
    assert starts == ["modify_permission", "modify_permission", "permissions"]
    assert page.grant_btn.isEnabled() and page._permission_worker is None
    assert not page._permission_pending and page._permission_batch is None


def test_permission_start_failure_does_not_leave_batch_busy(
    permission_page, qt_application, monkeypatch,
):
    page, workers = permission_page
    original = PermissionWorker.start
    errors = []
    monkeypatch.setattr(
        "gui.dialogs.app_manager_details.report_feedback",
        lambda _page, _feature, _title, message, **_kw: errors.append(message),
    )

    def start(worker):
        if worker.kwargs.get("permission") == "android.permission.CAMERA":
            raise RuntimeError("thread unavailable")
        original(worker)

    monkeypatch.setattr(PermissionWorker, "start", start)
    page._mp("grant")
    assert len(workers) == 2 and workers[1].isRunning()
    assert workers[0] not in page._workers
    assert errors == ["无法启动应用任务，请重试。"]
    workers[1].finish()
    qt_application.processEvents()
    assert workers[-1].operation == "permissions"
    assert page.grant_btn.isEnabled()


@pytest.mark.parametrize("after_write", [False, True])
def test_foreign_snapshot_blocks_permission_writes_until_valid_retry(
    qt_application, monkeypatch, after_write,
):
    """真实线程走首载、授权回执和单独重读，设备执行器仅记录命令。"""
    from core.exec import CommandResult, CommandRunner
    from tests.test_app_permissions import _PACKAGE
    from tests.ui_geometry_helpers import wait_until

    target = "com.example.app"
    foreign = _PACKAGE.replace(target, "org.other").replace("CAMERA", "FOREIGN")
    replies = iter(([_PACKAGE] if after_write else []) + [foreign, _PACKAGE])
    calls = []

    def execute(command, **kwargs):
        args = command[3:]
        calls.append(args)
        if args == ["shell", "am", "get-current-user"]:
            return CommandResult(True, "10")
        if args == ["shell", "dumpsys package " + target]:
            return CommandResult(True, next(replies))
        return CommandResult(True, "Success")

    monkeypatch.setattr(CommandRunner, "run", execute)
    monkeypatch.setattr("gui.features.app_manager.details.report_feedback", lambda *a, **kw: None)
    page = AppDetailsPage(device_ip="permission-test", package_name=target)
    page.set_android_user(10)
    try:
        page.activate()
        wait_until(qt_application, lambda: not page._workers)
        if after_write:
            assert page.load_state == "ready" and page.runtime_list.count() == 1
            page._ta(page.runtime_list)
            page._mp("revoke")
            wait_until(qt_application, lambda: not page._workers)
        assert page.load_state == "error" and not page.retry_btn.isHidden()
        assert not page.grant_btn.isEnabled() and not page.revoke_btn.isEnabled()
        assert not any("FOREIGN" in page.runtime_list.item(i).text()
                       for i in range(page.runtime_list.count()))
        page._mp("grant")
        assert not page._workers
        page.retry_load()
        wait_until(qt_application, lambda: not page._workers)
        assert page.load_state == "ready" and page.grant_btn.isEnabled()
        assert [args for args in calls if args[:2] == ["shell", "pm"]] == (
            [["shell", "pm", "revoke", "--user", "10", target, "android.permission.CAMERA"]]
            if after_write else []
        )
    finally:
        page.request_dispose("test")
        wait_until(qt_application, lambda: not page._workers)
        page.close()


@pytest.mark.parametrize("old_error", [False, True])
def test_previous_permission_refresh_cannot_overwrite_a_newer_reply(
    permission_page, qt_application, old_error,
):
    page, workers = permission_page
    page._rp()
    page._rp()
    older, newer = workers
    newer.permissions_loaded.emit([], ["permission.NEW"], [])
    newer.finish()
    if not old_error:
        older.permissions_loaded.emit([], ["permission.OLD"], [])
    older.finish(success=not old_error)
    qt_application.processEvents()
    assert page.requested_list.item(0).text() == "permission.NEW"
    assert page.load_state == "ready" and page.grant_btn.isEnabled()


@pytest.mark.parametrize("failure", ["start", "no-result"])
def test_permission_change_requires_fresh_snapshot_after_refresh_failure(
    permission_page, qt_application, monkeypatch, failure,
):
    """写入已成功，权限重读没有发出结果时不可复用旧授权状态。"""
    page, workers = permission_page
    start = PermissionWorker.start

    def launch(worker):
        if worker.operation == "permissions" and failure == "start":
            raise RuntimeError("refresh unavailable")
        start(worker)

    monkeypatch.setattr(PermissionWorker, "start", launch)
    page._mp("grant")
    for index in (0, 1):
        workers[index].finish()
        qt_application.processEvents()
    assert workers[-1].operation == "permissions"
    if failure == "no-result":
        workers[-1].finish()
    qt_application.processEvents()
    assert page.load_state == "error" and not page.retry_btn.isHidden()
    assert not page.grant_btn.isEnabled() and not page.revoke_btn.isEnabled()
    assert page.runtime_list.count() == 1
    page._mp("revoke")
    assert len(workers) == 3 and not page._workers
