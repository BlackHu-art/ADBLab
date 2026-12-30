"""在真实截图工具栏中验证录屏停止、排队取消和保存重试的任务归属。"""

from types import MethodType, SimpleNamespace
from unittest.mock import Mock

import pytest
from PySide6.QtCore import Qt

from controllers.media.recording import ADBRecordingMixin
from controllers.signals import ADBControllerSignals
from gui.action_feedback import ActionFeedbackPresenter
from gui.features.media import ScreenshotPage
from gui.panels.side_panel import SidePanel
from services.screen_record import ScreenRecordUseCase
from services.tasks.action_results import ActionResults, capture_action_job


@pytest.fixture
def recording_actions(qt_application, isolated_app_settings, request):
    """保留实际信号路由、控制器和结果准入，只替换外部设备执行。"""
    panel = SidePanel()
    panel.update_device_list(["demo-a", "demo-b"])
    panel._devices_tab.set_selected_devices(["demo-a", "demo-b"])
    apps = panel._ensure_tab_loaded(0)
    page = ScreenshotPage()
    page.set_device_tools(apps.text_screen_tools, apps.text_screen_tools_parking)
    page.resize(980, 600)
    page.show()
    qt_application.processEvents()
    controller = ADBRecordingMixin.__new__(ADBRecordingMixin)
    controller.screen_records = ScreenRecordUseCase()
    controller.signals = ADBControllerSignals(panel)
    controller.signals.record_target_retryable.connect(panel.on_recording_target_retryable)
    controller.signals.record_target_finished.connect(panel.on_recording_target_finished)
    controller.log_service = Mock()
    jobs = []

    def stop(device, *, batch_id, **kwargs):
        jobs.append((batch_id, capture_action_job("stop_screen_record", device)))

    def pull(device, *args, batch_id, **kwargs):
        jobs.append((batch_id, capture_action_job("pull_recorded_video", device)))

    controller.advanced_model = SimpleNamespace(
        stop_screen_record_async=stop, pull_recorded_video_async=pull,
    )
    frame = SimpleNamespace(
        _closing=False, adb_controller=controller, left_panel=panel,
        log_service=SimpleNamespace(diagnostics=SimpleNamespace(private_values=())),
        _device_metadata={}, _global_device_bar=SimpleNamespace(device_label=str),
    )
    frame._task_page = Mock()
    frame._task_page.allows_automatic_details.return_value = False
    presenter = SimpleNamespace(frame=frame, _ended=set())
    presenter.pending_request = MethodType(ActionFeedbackPresenter.pending_request, presenter)
    presenter.dispatch = MethodType(ActionFeedbackPresenter.dispatch, presenter)
    store = controller.action_results = ActionResults(
        MethodType(ActionFeedbackPresenter.present, presenter),
    )
    signal = panel.signals.stop_screen_record_batch_requested
    dispatch = ActionFeedbackPresenter.bind(
        presenter, panel.signals, signal, controller.stop_screen_record,
    )
    signal.connect(dispatch, request.param)
    try:
        assert apps.btn_screen_record.isVisible() and apps.btn_stop_record.isHidden()
        apps.btn_screen_record.click()
        assert apps.btn_screen_record.isVisible() and apps.btn_stop_record.isVisible()
        batch = apps._recording_batch_id
        for device in panel.selected_devices:
            assert controller.screen_records.start(device, batch, "", 30)
            assert controller.screen_records.mark_started(device, batch, "/video.mp4", "video.mp4")
            assert controller.screen_records.mark_pull_submitted(device, batch)

        def saved(device, success):
            controller._process_pull_recorded_video_result({
                "device_ip": device, "batch_id": batch, "success": success,
                "retryable": not success,
            })

        def stopped(job):
            result = {"device_ip": job.target, "batch_id": batch, "success": True}
            controller._process_stop_screen_record_result(result)
            store.complete(job, result)

        yield apps, store, jobs, dispatch, saved, stopped
    finally:
        store.close()
        assert page.request_dispose()
        page.close()
        panel.shutdown()
        panel.deleteLater()


@pytest.mark.parametrize(
    "recording_actions", [Qt.ConnectionType.AutoConnection, Qt.ConnectionType.QueuedConnection],
    indirect=True,
)
def test_busy_recording_stop_preserves_only_the_original_retry(recording_actions, qt_application):
    """保存失败先于另一台设备撤销，重复点击未提交，剩余失败项仍应可重试。"""
    apps, store, jobs, dispatch, saved, _stopped = recording_actions
    apps.btn_stop_record.click()
    qt_application.processEvents()
    (batch, first), (_, second) = jobs
    dispatch([first.target], "old-batch")
    assert not apps.btn_stop_record.isEnabled()
    store.complete(first, {"success": True})
    saved(first.target, False)
    apps.panel._devices_tab.set_selected_devices([])
    assert apps.btn_stop_record.isEnabled()
    apps.btn_stop_record.click()
    qt_application.processEvents()
    assert len(jobs) == 2
    saved(second.target, True)
    store.complete(second, {"success": True})
    assert apps.btn_stop_record.isEnabled()
    assert apps.btn_stop_record.text() == "重试保存"
    apps.btn_stop_record.click()
    apps.btn_stop_record.click()
    qt_application.processEvents()
    assert len(jobs) == 3
    retry_batch, retry = jobs[-1]
    assert (retry_batch, retry.target, retry.method) == (batch, first.target, "pull_recorded_video")
    saved(retry.target, True)
    store.complete(retry, {"success": True})
    assert not apps.btn_stop_record.isEnabled()
    apps.panel._devices_tab.set_selected_devices(["demo-b"])
    assert apps.btn_screen_record.isEnabled()
    assert [r.state for r in store.recent()] == ["succeeded", "succeeded"]


@pytest.mark.parametrize("recording_actions", [Qt.ConnectionType.QueuedConnection], indirect=True)
def test_accepted_recording_retry_waits_for_all_pending_downloads(
    recording_actions, qt_application,
):
    """受理后仅一台再次失败，另一台的保存仍在途，不能放行替换批次。"""
    apps, store, jobs, _dispatch, saved, _stopped = recording_actions
    for target in ("demo-a", "demo-b"):
        saved(target, False)
    assert apps.btn_screen_record.isEnabled()
    apps.btn_stop_record.click()
    assert not apps.btn_screen_record.isEnabled()
    qt_application.processEvents()
    (_, first), (_, second) = jobs
    assert all(r.spec.key.startswith("save_recording:") for r in store.recent())
    saved(first.target, False)
    store.complete(first, {"success": False})
    assert not apps.btn_screen_record.isEnabled()
    saved(second.target, True)
    store.complete(second, {"success": True})
    assert apps.btn_screen_record.isEnabled()
    assert apps.btn_stop_record.text() == "重试保存"


@pytest.mark.parametrize(
    "recording_actions", [Qt.ConnectionType.AutoConnection, Qt.ConnectionType.QueuedConnection],
    indirect=True,
)
def test_retry_while_other_device_is_saving_only_repeats_failed_download(
    recording_actions, qt_application,
):
    """两台保存重试中，仅失败的那一台允许再次提交，不能误报停止其他设备。"""
    apps, store, jobs, _dispatch, saved, _stopped = recording_actions
    for target in ("demo-a", "demo-b"):
        saved(target, False)
    apps.btn_stop_record.click()
    qt_application.processEvents()
    (batch, first), (_, second) = jobs
    saved(first.target, False)
    store.complete(first, {"success": False})
    assert not apps.btn_screen_record.isEnabled()
    assert apps.btn_stop_record.isEnabled()
    assert apps.btn_stop_record.text() == "重试保存"
    assert apps.btn_stop_record.accessibleName() == "重试保存"
    assert apps.btn_stop_record.accessibleDescription() == "重新下载并保存原批次录屏"
    apps.btn_stop_record.click()
    apps.btn_stop_record.click()
    qt_application.processEvents()
    assert len(jobs) == 3
    retry_batch, retry = jobs[-1]
    assert (retry_batch, retry.target, retry.method) == (batch, first.target, "pull_recorded_video")
    assert len(store.recent()) == 3
    assert all(r.spec.key.startswith("save_recording:") for r in store.recent())
    saved(retry.target, True)
    store.complete(retry, {"success": True})
    assert not apps.btn_stop_record.isEnabled()
    assert apps.btn_stop_record.text() == "保存录屏"
    assert apps.btn_stop_record.accessibleName() == "保存录屏"
    assert "停止" not in apps.btn_stop_record.accessibleDescription()
    assert not apps.btn_screen_record.isEnabled()
    saved(second.target, True)
    store.complete(second, {"success": True})
    assert apps.btn_screen_record.isEnabled()
    assert apps.btn_stop_record.text() == "停止录屏"
    assert apps.btn_stop_record.accessibleName() == "停止录屏"


@pytest.mark.parametrize(
    "recording_actions", [Qt.ConnectionType.AutoConnection, Qt.ConnectionType.QueuedConnection],
    indirect=True,
)
def test_mixed_recording_retry_keeps_the_real_stop_request(recording_actions, qt_application):
    """重试仅拉取原设备的失败视频，另一台活跃设备仍有独立停止请求。"""
    apps, store, jobs, _dispatch, saved, _stopped = recording_actions
    saved("demo-a", False)
    assert apps.btn_stop_record.text() == "停止录屏"
    apps.btn_stop_record.click()
    qt_application.processEvents()
    assert [(job.target, job.method) for _, job in jobs] == [
        ("demo-a", "pull_recorded_video"), ("demo-b", "stop_screen_record"),
    ]
    for _, job in jobs:
        saved(job.target, True)
        store.complete(job, {"success": True})
    assert [r.spec.key.split(":")[0] for r in store.recent()] == [
        "stop_screen_record", "save_recording",
    ]
    assert all(r.state == "succeeded" for r in store.recent())
    stop, download = store.recent()
    assert stop.targets == ("demo-b",) and download.targets == ("demo-a",)
    assert ActionResults.target_outcomes(stop) == {"succeeded": 1, "failed": 0, "cancelled": 0}
    assert not apps.btn_stop_record.isEnabled()


@pytest.mark.parametrize(
    "recording_actions", [Qt.ConnectionType.AutoConnection, Qt.ConnectionType.QueuedConnection],
    indirect=True,
)
def test_recording_retry_skips_stopped_device_awaiting_first_save(
    recording_actions, qt_application,
):
    """已确认停止的设备仍在等首次保存，不能因相邻设备失败而再次向它发送停止。"""
    apps, store, jobs, _dispatch, saved, stopped = recording_actions
    apps.btn_stop_record.click()
    qt_application.processEvents()
    (_, first), (_, second) = jobs
    stopped(first)
    stopped(second)
    saved(first.target, False)
    assert apps.btn_stop_record.isEnabled()
    assert apps.btn_stop_record.text() == "重试保存"
    apps.btn_stop_record.click()
    qt_application.processEvents()
    assert len(jobs) == 3
    _, retry = jobs[-1]
    assert (retry.target, retry.method) == (first.target, "pull_recorded_video")
    assert len(store.recent()) == 2
    saved(retry.target, True)
    store.complete(retry, {"success": True})
    assert not apps.btn_stop_record.isEnabled()
    assert not apps.btn_screen_record.isEnabled()
    saved(second.target, True)
    assert apps.btn_screen_record.isEnabled()


@pytest.mark.parametrize("recording_actions", [Qt.ConnectionType.QueuedConnection], indirect=True)
def test_new_failure_while_another_retry_is_queued_keeps_its_own_button(
    recording_actions, qt_application,
):
    """点击只绑定当时失败的设备，排队时新增的失败在该次重试成功后仍可独立重试。"""
    apps, store, jobs, _dispatch, saved, _stopped = recording_actions
    for target in ("demo-a", "demo-b"):
        saved(target, False)
    apps.btn_stop_record.click()
    qt_application.processEvents()
    (_, first), (_, second) = jobs
    saved(first.target, False)
    store.complete(first, {"success": False})
    apps.btn_stop_record.click()
    saved(second.target, False)
    store.complete(second, {"success": False})
    qt_application.processEvents()
    assert [job.target for _, job in jobs] == [first.target, second.target, first.target]
    _, retry = jobs[-1]
    saved(retry.target, True)
    store.complete(retry, {"success": True})
    assert apps.btn_stop_record.isEnabled() and apps.btn_screen_record.isEnabled()
    assert apps.btn_stop_record.text() == "重试保存"
    apps.btn_stop_record.click()
    qt_application.processEvents()
    assert len(jobs) == 4 and jobs[-1][1].target == second.target


@pytest.mark.parametrize("recording_actions", [Qt.ConnectionType.QueuedConnection], indirect=True)
def test_queued_stop_expires_when_all_original_devices_finish(recording_actions, qt_application):
    """排队期间原设备全部结束，晚到的点击不能在新批次创建空任务。"""
    apps, store, jobs, _dispatch, saved, _stopped = recording_actions
    apps.btn_stop_record.click()
    saved("demo-a", True)
    saved("demo-b", True)
    apps.btn_screen_record.click()
    qt_application.processEvents()
    assert not jobs and not store.recent()
    assert apps.btn_stop_record.isEnabled()
