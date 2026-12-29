"""应用管理在设备准入延后或线程启动失败时必须能恢复，不能留下空白列表。"""

from threading import Event

import pytest
from PySide6.QtCore import QEvent, QThread
from shiboken6 import isValid

from gui.features.app_manager import AppManagerPage
from gui.features.app_manager.details import AppDetailsPage
from gui.workers.app_manager import AppManagerWorker
from tests.ui_geometry_helpers import wait_until

pytestmark = pytest.mark.ui


@pytest.mark.parametrize("mode", ["silent", "exception", "running"])
def test_operation_settles_once_and_never_overlaps(qt_application, monkeypatch, mode):
    """首项无声未启动、明确被拒或已启动后报错，都不能多发第二个写操作。"""
    page = AppManagerPage(device_ip="synthetic")
    page._accept_android_user(0)
    page.selected_packages = {"org.example.one", "org.example.two"}
    refreshes, starts, feedback = [], [], []
    entered, release = Event(), Event()
    monkeypatch.setattr(page, "_load_apps", lambda: refreshes.append(True))
    monkeypatch.setattr(page, "_on_operation_feedback", lambda *args: feedback.append(args))

    def run(worker):
        if worker is starts[0]:
            entered.set()
            release.wait(2)

    def start(worker):
        starts.append(worker)
        if len(starts) > 1:
            QThread.start(worker)
        elif mode == "exception":
            raise OSError("synthetic failure")
        elif mode == "running":
            QThread.start(worker)
            assert entered.wait(1)
            raise RuntimeError("synthetic failure after launch")

    monkeypatch.setattr(AppManagerWorker, "run", run)
    monkeypatch.setattr(AppManagerWorker, "start", start)
    try:
        page._modify_selected("disable")
        if mode == "running":
            assert len(starts) == 1 and starts[0].isRunning() and not feedback
            release.set()
        wait_until(qt_application, lambda: not page._batch_workers and not page._workers,
                   timeout_ms=750)
        assert not page._batch_action_blocked() and not page._batch_pending
        assert [w.kwargs["package_name"] for w in starts] == ["org.example.one", "org.example.two"]
        assert [row[0] for row in feedback] == ([] if mode == "running" else ["error"])
        assert refreshes == [True]
    finally:
        release.set()
        for worker in starts:
            if isValid(worker):
                assert worker.wait(1000)
        page.request_dispose()
        page.close()


def test_operation_finished_waits_for_native_exit(qt_application, monkeypatch):
    """先发出 finished，再放开非阻塞等待，队列不得在实际退出前启动第二项。"""
    page = AppManagerPage(device_ip="synthetic")
    page._accept_android_user(0)
    page.selected_packages = {"org.example.one", "org.example.two"}
    monkeypatch.setattr(page, "_load_apps", lambda: None)
    starts = []
    joined = [False]

    def launch(worker):
        starts.append(worker)
        if len(starts) == 1:
            worker.wait = lambda timeout: joined[0]
        QThread.start(worker)

    monkeypatch.setattr(AppManagerWorker, "start", launch)
    monkeypatch.setattr(AppManagerWorker, "run", lambda worker: None)
    try:
        page._modify_selected("disable")
        assert QThread.wait(starts[0], 1000)
        qt_application.processEvents()
        assert len(starts) == 1 and starts[0] in page._workers
        joined[0] = True
        wait_until(qt_application, lambda: not page._workers)
        assert len(starts) == 2 and not page._batch_workers
    finally:
        joined[0] = True
        for worker in starts:
            if isValid(worker):
                assert QThread.wait(worker, 1000)
        page.request_dispose()
        page.close()


@pytest.mark.parametrize("mode", ["silent", "exception", "late", "running", "constructor"])
def test_snapshot_admission_retry_or_finish_in_original_generation(
    qt_application, monkeypatch, mode,
):
    page = AppDetailsPage(device_ip="synthetic", package_name="org.example.demo")
    errors = []
    monkeypatch.setattr(
        "gui.features.app_manager.details.report_feedback",
        lambda *_args, **kwargs: errors.append(kwargs["level"]),
    )

    def publish(worker):
        worker.user_context_loaded.emit(0)
        worker.app_details_loaded.emit({"Package": "org.example.demo"})
        worker.permissions_loaded.emit([], [], [])

    def start(worker):
        if mode == "exception":
            raise OSError("synthetic failure")
        if mode == "running":
            QThread.start(worker)
            raise RuntimeError("synthetic failure after launch")

    monkeypatch.setattr(AppManagerWorker, "run", publish)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(AppManagerWorker, "start", start)
            if mode == "constructor":
                def reject(*args, **kwargs):
                    raise RuntimeError("synthetic creation failure")

                patch.setattr("gui.features.app_manager.details.AppManagerWorker", reject)
            page._load_data()
            if mode == "late":
                page._cancel_current_generation()
            wait_until(qt_application, lambda: not page._workers, timeout_ms=750)
        if mode in ("silent", "exception", "constructor"):
            assert page.load_state == "error" and not page._pending_load_parts
            assert errors == ["error"]
            page.retry_load()
        else:
            assert not errors
        if mode != "late":
            wait_until(qt_application, lambda: not page._workers)
            assert page.load_state == "ready" and page._android_user_id == 0
    finally:
        for worker in page._workers:
            assert worker.wait(1000)
        page.request_dispose()
        page.close()


def test_closed_session_releases_both_models_on_gui_thread(qt_application):
    """保留 Python 引用模拟排队回调，原生模型仍须随视图在主线程释放。"""
    page = AppManagerPage(device_ip="activation-demo")
    page._populate([("应用", "org.example.app", "Enabled", "User")])
    models = (page.model, page.proxy)
    released = []
    for model in models:
        model.destroyed.connect(lambda: released.append(QThread.currentThread()))
    assert page.request_dispose()
    page.deleteLater()
    qt_application.sendPostedEvents(page, QEvent.Type.DeferredDelete)
    assert not isValid(page)
    assert not any(isValid(model) for model in models)
    assert released == [qt_application.thread(), qt_application.thread()]


@pytest.mark.parametrize("raises", [False, True])
def test_device_selection_can_retry_after_worker_never_started(qt_application, monkeypatch, raises):
    """系统拒绝创建线程时，设备选择不能遗留永久忙碌状态或把异常抛给 Qt。"""
    def refuse(worker):
        if raises:
            raise OSError("synthetic thread failure")

    def publish(worker):
        worker.user_context_loaded.emit(0)
        worker.apps_loaded.emit([])

    start = AppManagerWorker.start
    monkeypatch.setattr(AppManagerWorker, "start", refuse)
    monkeypatch.setattr(AppManagerWorker, "run", publish)
    page = AppManagerPage(device_ip="activation-demo")
    try:
        page.set_device_selected(False)
        page.activate()
        page.set_device_selected(True)
        qt_application.processEvents()
        assert page.load_state == "error"
        assert not page._workers and not page._load_in_progress
        monkeypatch.setattr(AppManagerWorker, "start", start)
        page.retry_load()
        wait_until(qt_application, lambda: not page._load_in_progress and not page._workers)
        assert page.load_state == "ready"
        assert page._android_user_ready
    finally:
        page.request_dispose()
        page.close()


def test_load_worker_construction_failure_can_retry(qt_application, monkeypatch):
    def refuse(*args, **kwargs):
        raise OSError("synthetic worker preparation failure")

    def publish(worker):
        worker.user_context_loaded.emit(10)
        worker.apps_loaded.emit([])

    page = AppManagerPage(device_ip="activation-demo")
    monkeypatch.setattr(AppManagerWorker, "run", publish)
    try:
        with monkeypatch.context() as patch:
            patch.setattr("gui.features.app_manager.page.AppManagerWorker", refuse)
            page.activate()
        assert page.load_state == "error" and not page._load_in_progress
        assert not page._workers and not page._can_modify_apps()
        page.retry_load()
        wait_until(qt_application, lambda: not page._load_in_progress and not page._workers)
        assert page.load_state == "ready" and page._android_user_id == 10
    finally:
        page.request_dispose()
        page.close()


@pytest.mark.parametrize("phase", ["start", "metadata", "icons"])
def test_rejected_metadata_and_icon_batches_release_device(qt_application, monkeypatch, phase):
    """详情和图标都没有线程完成信号时应结束忙碌，不能循环重试同一包。"""
    attempts = []

    def create(*args, **kwargs):
        if (phase, args[1]) in {("metadata", "load_metadata_batch"), ("icons", "load_icon_batch")}:
            attempts.append(args[1])
            raise RuntimeError("synthetic worker preparation failure")
        return AppManagerWorker(*args, **kwargs)

    monkeypatch.setattr("gui.features.app_manager.page.AppManagerWorker", create)
    monkeypatch.setattr(AppManagerWorker, "start", lambda worker: attempts.append(worker.operation))
    page = AppManagerPage(device_ip="activation-demo")
    try:
        page._accept_android_user(0)
        page._active = True
        page.resize(860, 620)
        page.show()
        page._populate([("Test", "example.test", "Enabled", "User")])
        page._load_visible_details()
        wait_until(qt_application, lambda: len(attempts) >= 2 and not page._workers)
        assert not page._detail_worker_running and not page._pending_detail_packages
        assert not page._icons_controller.busy
        assert page._failed_detail_packages == {"example.test"}
        page._load_visible_details()
        page._icons_controller._load_visible()
        assert attempts == ["load_metadata_batch", "load_icon_batch"]
    finally:
        page.request_dispose()
        page.close()


def _page(device_selected: bool, device_connected: bool):
    page = AppManagerPage(device_ip="activation-demo")
    page._device_selected = device_selected
    page._device_connected = device_connected
    page.load_state = "idle"
    page._apps_data = []
    page._load_in_progress = False
    page._load_refresh_pending = False
    loads = []

    def load_apps():
        if not page._can_operate():
            page._load_waiting_for_target = True
            return False
        page._load_waiting_for_target = False
        loads.append(True)
        return True

    page._load_apps = load_apps
    return page, loads


def test_selection_retries_load_after_activation_was_rejected(qt_application):
    page, loads = _page(device_selected=False, device_connected=True)
    try:
        page.activate()
        assert page._activated_once is True
        assert page._load_waiting_for_target is True
        assert loads == []

        page.set_device_selected(True)

        assert loads == [True]
        assert page._load_waiting_for_target is False
    finally:
        page.close()


def test_reconnect_retries_load_after_activation_was_rejected(qt_application):
    page, loads = _page(device_selected=True, device_connected=False)
    try:
        page.activate()
        assert page._activated_once is True
        assert loads == []

        page.set_device_connected(True)

        assert loads == [True]
    finally:
        page.close()


def test_activation_consumes_refresh_queued_while_inactive(qt_application):
    page, loads = _page(device_selected=True, device_connected=True)
    page._activated_once = True
    page._load_refresh_pending = True
    try:
        page.activate()

        assert loads == [True]
        assert page._load_refresh_pending is False
    finally:
        page.close()


def test_reactivation_retries_load_after_target_became_available_while_inactive(
    qt_application,
):
    page, loads = _page(device_selected=False, device_connected=True)
    try:
        page.activate()
        page.deactivate()
        page.set_device_selected(True)
        assert loads == []

        page.activate()

        assert loads == [True]
        page.set_device_selected(True)
        page.set_device_selected(True)
        page.set_device_connected(True)
        assert loads == [True]
    finally:
        page.close()
