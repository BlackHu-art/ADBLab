"""应用管理在设备准入延后满足时必须补加载，不能留下空白列表。"""

import pytest
from PySide6.QtCore import QEvent, QThread
from shiboken6 import isValid

from gui.features.app_manager import AppManagerPage
from gui.workers.app_manager import AppManagerWorker
from tests.ui_geometry_helpers import wait_until

pytestmark = pytest.mark.ui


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


def test_rejected_metadata_and_icon_batches_release_device(qt_application, monkeypatch):
    """详情和图标都没有线程完成信号时应结束忙碌，不能循环重试同一包。"""
    attempts = []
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
