"""应用图标的后台加载、视图缓存和会话生命周期回归。"""

import pytest
from PySide6.QtCore import QBuffer, QIODevice, QPoint, Qt, QTimer
from PySide6.QtGui import QColor, QImage
from PySide6.QtTest import QSignalSpy, QTest

from gui.features.app_manager import AppManagerPage
from gui.features.app_manager.icons import _decode_icon_png
from services.app_icons import MAX_PNG_BYTES
from tests.app_manager_helpers import MetadataWorker, png
from tests.ui_geometry_helpers import wait_for_stable_geometry, wait_until


@pytest.fixture
def page(qt_application, monkeypatch):
    workers = []

    def worker_factory(*args, **kwargs):
        worker = MetadataWorker(*args, **kwargs)
        workers.append(worker)
        return worker

    monkeypatch.setattr("gui.features.app_manager.page.AppManagerWorker", worker_factory)
    window = AppManagerPage(device_ip="demo-device")
    window._accept_android_user(0)
    monkeypatch.setattr(window, "_schedule_visible_detail_load", lambda *a, **kw: None)
    window._active = True
    window._activated_once = True
    window.resize(860, 720)
    window.show()
    yield window, workers
    window.request_dispose()
    for worker in list(workers):
        if worker in window._workers and worker.isRunning():
            worker.finish()
    qt_application.processEvents()
    window.close()


def populate(window, count=1, prefix="example.app", *, metadata_ready=True):
    window._populate([(f"应用 {i}", f"{prefix}{i}", "Enabled", "User") for i in range(count)])
    if metadata_ready:
        for index in range(count):
            window._on_metadata({
                "package": f"{prefix}{index}", "label": f"应用 {index}",
                "version": "1.0", "installed": "", "fingerprint": "user0:1:100:zh",
            })


def test_offscreen_placeholder_is_painted_on_demand_with_latest_label(
    page, qt_application, monkeypatch,
):
    """建行和后台补名不绘制屏外图标，Qt 直接读取图标时仍有完整像素。"""
    from gui.features.app_manager import views

    window, workers = page
    original = views._painted_icon
    requests = []

    def paint(label, kind, size):
        requests.append((label, kind, size))
        return original(label, kind, size)

    monkeypatch.setattr(views, "_painted_icon", paint)
    window._populate([
        (f"{i:02d} App", f"example.app{i}", "Enabled", "User") for i in range(80)
    ])
    window.icon_list.viewport().repaint()
    qt_application.processEvents()
    item = window._detail_icon_by_pkg["example.app79"]
    assert not window.icon_list.viewport().rect().intersects(window.icon_list.visualItemRect(item))
    assert ("79", "User", 48) not in requests
    window._on_metadata({
        "package": "example.app79", "label": "末屏应用", "version": "1", "installed": "",
        "fingerprint": "v1",
    })
    assert ("末屏", "User", 48) not in requests
    icon = item.icon(0)
    assert not icon.isNull()
    assert icon.pixmap(48).toImage() == original("末屏", "User", 48).pixmap(48).toImage()
    assert not workers


def test_icon_view_fetches_real_image_and_keeps_selection_and_cache(page, qt_application):
    window, workers = page
    assert window.stack.currentWidget() is window.icon_list
    assert window.icon_list.isVisible()
    populate(window)
    item = window.icon_list.topLevelItem(0)
    package = item.data(0, Qt.ItemDataRole.UserRole)
    window.model.item(0, 0).setCheckState(Qt.CheckState.Checked)
    wait_until(qt_application, lambda: bool(workers), timeout_ms=1000)
    worker = workers[0]
    assert worker.operation == "load_icon_batch"
    assert worker.device == "demo-device"
    assert worker.packages == [package]
    worker.app_icon_loaded.emit(package, png(), "")
    worker.finish()
    wait_until(qt_application, lambda: item.icon(0).pixmap(48, 48).toImage().pixelColor(24, 24)
               == QColor("#e61b72"))
    assert window.selected_packages == {package}
    for _ in range(2):
        window.view_toggle.click()
    wait_for_stable_geometry(qt_application, window.icon_list)
    assert item.isSelected()
    assert len(workers) == 1


def test_icon_requests_follow_viewport_and_filter_instead_of_loading_all_apps(page, qt_application):
    window, workers = page
    populate(window, 120)
    wait_until(qt_application, lambda: bool(workers))
    first = workers[0]
    visible = {
        window.icon_list.topLevelItem(i).data(0, Qt.ItemDataRole.UserRole)
        for i in range(window.icon_list.topLevelItemCount())
        if window.icon_list.viewport().rect().intersects(
            window.icon_list.visualItemRect(window.icon_list.topLevelItem(i))
        )
    }
    assert set(first.packages) <= visible
    assert 0 < len(first.packages) <= 12 < window.icon_list.topLevelItemCount()
    window.search_input.setText("example.app119")
    for package in first.packages:
        first.app_icon_loaded.emit(package, png(), "")
    first.finish()
    wait_until(qt_application, lambda: len(workers) == 2)
    assert workers[1].packages == ["example.app119"]


def test_continuous_scroll_starts_icons_for_latest_viewport(page, qt_application, monkeypatch):
    window, workers = page
    monkeypatch.setattr(
        window, "_schedule_visible_detail_load",
        AppManagerPage._schedule_visible_detail_load.__get__(window),
    )
    populate(window, 120)
    qt_application.processEvents()
    scrollbar = window.icon_list.verticalScrollBar()
    assert scrollbar.maximum() > 1
    tail_packages = set()
    for offset in (1, 0):
        scrollbar.setValue(scrollbar.maximum() - offset)
        tail_packages.update(
            item.data(0, Qt.ItemDataRole.UserRole)
            for index in range(window.icon_list.topLevelItemCount())
            if (item := window.icon_list.topLevelItem(index)) is not None
            and window.icon_list.viewport().rect().intersects(window.icon_list.visualItemRect(item))
        )
    scroll_timer = QTimer(window)
    scroll_timer.setInterval(20)
    scroll_timer.timeout.connect(
        lambda: scrollbar.setValue(
            scrollbar.maximum() - (scrollbar.value() == scrollbar.maximum())
        )
    )
    scroll_timer.start()
    try:
        wait_until(qt_application, lambda: bool(workers), timeout_ms=1000)
        assert scroll_timer.isActive()
        assert [worker.operation for worker in workers] == ["load_icon_batch"]
        assert workers[0].packages
        assert set(workers[0].packages) <= tail_packages
    finally:
        scroll_timer.stop()


def test_releasing_fluent_handle_dispatches_final_screen_without_jump_delay(page, qt_application):
    """拖动的是可见的 Fluent 手柄，松手后在下一轮事件循环读取最终视口。"""
    window, workers = page
    populate(window, 240)
    icons = window._icons_controller
    wait_until(qt_application, lambda: bool(workers))
    _complete_icons(workers[0])
    wait_until(qt_application, lambda: not icons.busy)
    bar = window.icon_list.scrollDelagate.vScrollBar
    point = bar.handle.rect().center()
    QTest.mousePress(bar.handle, Qt.MouseButton.LeftButton, pos=point)
    QTest.mouseMove(bar.handle, point + QPoint(0, 128))
    assert icons._jumps.isValid()
    assert len(workers) == 1
    QTest.mouseRelease(bar.handle, Qt.MouseButton.LeftButton, pos=point)
    assert icons._timer.isActive() and icons._timer.interval() == 0
    assert not icons._jumps.isValid()
    target = icons._viewport_packages()
    assert target and set(target).isdisjoint(workers[0].packages)
    wait_until(qt_application, lambda: len(workers) == 2)
    assert workers[1].operation == "load_icon_batch"
    assert workers[1].packages == target[:icons.BATCH_SIZE]


def _complete_icons(worker):
    image = png()
    for package in worker.packages:
        worker.app_icon_loaded.emit(package, image, "")
    worker.finish()


def test_idle_icons_prefetch_one_filtered_screen_and_retry_only_on_demand(page, qt_application):
    window, workers = page
    populate(window, 160)
    view = window.icon_list
    for i in range(view.topLevelItemCount()):
        view.topLevelItem(i).setHidden(i % 2 == 1)
    wait_until(qt_application, lambda: bool(workers))
    first = workers[0]
    assert first.packages == window._icons_controller._viewport_packages()
    _complete_icons(first)
    wait_until(qt_application, lambda: len(workers) == 2, timeout_ms=900)
    ahead = workers[1]
    n = len(first.packages)
    expected = [view.topLevelItem(i * 2).data(0, Qt.ItemDataRole.UserRole) for i in range(n, n * 2)]
    assert ahead.packages == expected
    assert set(ahead.expected_fingerprints) == set(expected)
    assert ahead.user_id == 0
    missed = expected[0]
    ahead.app_icon_loaded.emit(missed, b"", "应用图标渲染失败")
    for package in expected[1:]:
        ahead.app_icon_loaded.emit(package, png(), "")
    ahead.finish()
    wait_until(qt_application, lambda: not window._icons_controller.busy)
    assert missed not in window._icons_controller.failures
    window._icons_controller.schedule(immediate=True)
    QTest.qWait(260)
    assert len(workers) == 2
    view.scrollToItem(window._detail_icon_by_pkg[missed])
    wait_until(qt_application, lambda: len(workers) == 3)
    assert workers[-1].packages == [missed]
    _complete_icons(workers[-1])
    wait_until(qt_application, lambda: missed in window._icons_controller._verified)


def test_failed_prefetch_stays_dormant_across_overlapping_windows(page, qt_application):
    window, workers = page
    populate(window, 120)
    wait_until(qt_application, lambda: bool(workers))
    _complete_icons(workers[0])
    wait_until(qt_application, lambda: len(workers) == 2)
    ahead = workers[1]
    missing = ahead.packages[-1]
    for package in ahead.packages[:-1]:
        ahead.app_icon_loaded.emit(package, png(), "")
    ahead.finish()
    wait_until(qt_application, lambda: not window._icons_controller.busy)
    view = window.icon_list
    view.scrollToItem(view.topLevelItem(1), view.ScrollHint.PositionAtTop)
    wait_until(qt_application, lambda: len(workers) == 3)
    assert missing not in window._icons_controller._viewport_packages()
    assert missing not in workers[-1].packages
    _complete_icons(workers[-1])
    wait_until(qt_application, lambda: not window._icons_controller.busy)
    view.scrollToItem(window._detail_icon_by_pkg[missing])
    wait_until(qt_application, lambda: len(workers) == 4)
    assert missing in workers[-1].packages


def test_visible_demand_preempts_idle_icons_without_parallel_or_late_results(page, qt_application):
    window, workers = page
    populate(window, 100)
    wait_until(qt_application, lambda: bool(workers))
    _complete_icons(workers[0])
    wait_until(qt_application, lambda: len(workers) == 2, timeout_ms=900)
    ahead = workers[1]
    window._icons_controller._load_visible()
    assert not ahead.aborted
    window.icon_list.verticalScrollBar().setValue(window.icon_list.verticalScrollBar().maximum())
    wait_until(qt_application, lambda: ahead.aborted)
    assert len(workers) == 2
    _complete_icons(ahead)
    wait_until(qt_application, lambda: len(workers) == 3)
    assert workers[-1].packages == window._icons_controller._viewport_packages()
    assert set(ahead.packages).isdisjoint(window._icons_controller.cache)
    assert not window._icons_controller.failures
    assert sum(w.running for w in workers) == 1


def test_hidden_master_pauses_idle_icons_until_list_reappears(page, qt_application):
    window, workers = page
    populate(window, 80)
    wait_until(qt_application, lambda: bool(workers))
    _complete_icons(workers[0])
    wait_until(qt_application, lambda: not window._icons_controller.busy)
    window._master_panel.hide()
    QTest.qWait(230)
    assert len(workers) == 1
    window._master_panel.show()
    wait_until(qt_application, lambda: len(workers) == 2)
    assert set(workers[1].packages).isdisjoint(workers[0].packages)


def test_hidden_page_does_not_restart_cancelled_icons_from_finished(page, qt_application):
    window, workers = page
    populate(window, 2)
    wait_until(qt_application, lambda: bool(workers))
    window.hide()
    assert workers[0].aborted
    _complete_icons(workers[0])
    QTest.qWait(150)
    assert len(workers) == 1 and not window._icons_controller.busy
    window.show()
    wait_until(qt_application, lambda: len(workers) == 2)
    assert workers[1].packages == workers[0].packages


def test_refresh_discards_old_icon_results_and_requests_new_generation(page, qt_application):
    window, workers = page
    populate(window)
    wait_until(qt_application, lambda: bool(workers))
    old = workers[0]
    populate(window)
    assert old.aborted
    old.app_icon_loaded.emit("example.app0", png(), "")
    old.finish()
    wait_until(qt_application, lambda: len(workers) == 2)
    item = window.icon_list.topLevelItem(0)
    assert item.icon(0).pixmap(48, 48).toImage().pixelColor(24, 24) != QColor("#e61b72")
    workers[1].app_icon_loaded.emit("example.app0", png("#36a960"), "")
    wait_until(qt_application, lambda: item.icon(0).pixmap(48, 48).toImage().pixelColor(24, 24)
               == QColor("#36a960"))


@pytest.mark.parametrize("width,height", [(96, 96), (256, 256), (257, 96), (96, 257)])
def test_icon_png_preserves_pixels_and_enforces_bounds(width, height):
    original = QImage(width, height, QImage.Format.Format_ARGB32)
    original.fill(QColor(11, 22, 33, 123))
    original.setPixelColor(width - 1, height - 1, QColor("#36a960"))
    buffer = QBuffer()
    assert buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    assert original.save(buffer, "PNG")
    data = bytes(buffer.data())
    result = _decode_icon_png(data)
    if width > 256 or height > 256:
        assert result.isNull()
    else:
        assert result == QImage.fromData(data) == original
        assert _decode_icon_png(data[:len(data) // 2]).isNull()
        assert _decode_icon_png(data.ljust(MAX_PNG_BYTES + 1, b"\0")).isNull()


def test_non_png_icon_preserves_label_and_placeholder(page, qt_application):
    """即使 Qt 能解码其他格式，也只接收约定的 PNG 图标。"""
    window, workers = page
    populate(window)
    wait_until(qt_application, lambda: bool(workers))
    item = window.icon_list.topLevelItem(0)
    original = item.icon(0).cacheKey()
    assert item.text(1) == "应用 0"
    workers[0].app_icon_loaded.emit("example.app0", b"P6\n1 1\n255\n\xff\x00\x00", "")
    workers[0].finish()
    wait_until(qt_application, lambda: window._icons_controller._worker is None)
    assert item.text(1) == "应用 0"
    assert item.icon(0).cacheKey() == original
    assert "重试" in item.toolTip(0)
    assert "example.app0" not in window._icons_controller.cache


def test_failed_icon_keeps_placeholder_and_refresh_allows_retry(page, qt_application):
    window, workers = page
    populate(window)
    wait_until(qt_application, lambda: bool(workers))
    item = window.icon_list.topLevelItem(0)
    original = item.icon(0).cacheKey()
    workers[0].app_icon_loaded.emit("example.app0", b"broken image", "")
    workers[0].finish()
    wait_until(qt_application, lambda: "重试" in item.toolTip(0))
    assert item.icon(0).cacheKey() == original
    populate(window)
    wait_until(qt_application, lambda: len(workers) == 2)


def test_offline_pauses_requests_and_reconnect_retries_unfinished_icons(page, qt_application):
    window, workers = page
    populate(window)
    wait_until(qt_application, lambda: bool(workers))
    worker = workers[0]
    window.set_device_connected(False)
    assert worker.aborted
    worker.finish()
    qt_application.processEvents()
    assert len(workers) == 1
    window.set_device_connected(True)
    wait_until(qt_application, lambda: len(workers) == 2)


def test_closing_waits_for_icon_worker_and_rejects_late_image(page, qt_application):
    window, workers = page
    populate(window)
    wait_until(qt_application, lambda: bool(workers))
    item = window.icon_list.topLevelItem(0)
    original = item.icon(0).cacheKey()
    ready = QSignalSpy(window.dispose_ready)
    assert not window.request_dispose()
    worker = workers[0]
    assert worker.aborted
    worker.app_icon_loaded.emit("example.app0", png(), "")
    worker.finish()
    wait_until(qt_application, lambda: ready.count() == 1)
    assert item.icon(0).cacheKey() == original


def test_visible_icons_finish_before_background_metadata_queries(page, qt_application):
    window, workers = page
    populate(window, 80, metadata_ready=False)
    qt_application.processEvents()
    for package in window._visible_detail_packages():
        window._on_metadata({
            "package": package, "label": package, "version": "1.0", "installed": "",
            "fingerprint": "user0:1:100:zh",
        })
    wait_until(qt_application, lambda: bool(workers))
    window._load_visible_details()
    assert [worker.operation for worker in workers] == ["load_icon_batch"]
    for package in workers[0].packages:
        workers[0].app_icon_loaded.emit(package, png(), "")
    workers[0].finish()
    wait_until(qt_application, lambda: window._icons_controller._worker is None)
    window._load_visible_details()
    assert [worker.operation for worker in workers] == ["load_icon_batch", "load_metadata_batch"]


def test_icon_view_detail_queries_follow_scrolled_viewport(page, qt_application):
    window, _workers = page
    populate(window, 120, metadata_ready=False)
    wait_for_stable_geometry(qt_application, window.icon_list)
    window.icon_list.scrollToItem(window.icon_list.topLevelItem(119))
    wait_for_stable_geometry(qt_application, window.icon_list)
    visible = {
        item.data(0, Qt.ItemDataRole.UserRole)
        for index in range(window.icon_list.topLevelItemCount())
        if (item := window.icon_list.topLevelItem(index)) is not None
        and window.icon_list.viewport().rect().intersects(window.icon_list.visualItemRect(item))
    }
    packages = window._visible_detail_packages()
    assert packages and set(packages) <= visible


@pytest.mark.parametrize(("error", "reason"), [
    ("应用图标组件缺失", "应用图标组件缺失"),
    ("应用图标组件传输失败", "应用图标组件传输失败"),
    ("应用或设备配置已变化，请刷新应用列表", "应用或设备配置已变化，请刷新应用列表"),
    ("设备用户已切换，请刷新应用列表", "设备用户已切换，请刷新应用列表"),
    ("设备不支持读取应用图标", "设备不支持读取应用图标"),
    ("应用图标渲染失败", "应用图标渲染失败"),
    ("应用图标渲染失败 [LOAD/SECURITY]", "应用图标渲染失败 [LOAD/SECURITY]"),
    ("应用图标渲染失败 [DRAW/ARGUMENT]", "应用图标渲染失败 [DRAW/ARGUMENT]"),
    ("应用图标渲染失败 [LOAD/private-device]", "查询失败"),
    ("应用图标渲染失败 [LOAD/SECURITY] /private/path", "查询失败"),
    ("应用图标超过大小限制", "应用图标超过大小限制"),
    ("当前用户未安装此应用", "当前用户未安装此应用"),
    ("应用图标临时文件清理失败", "清理失败"),
    ("设备图标响应无效", "应用图标数据无效"),
    ("应用缓存身份无效，请刷新应用列表", "应用图标数据无效"),
    ("包名格式无效", "包名无效"),
    ("adb: private-device /private/local/path 192.0.2.23", "查询失败"),
    ("", "应用图标数据无效"),
])
def test_failed_icon_exposes_only_safe_reason_in_tooltip_and_accessibility(
    page, qt_application, error, reason,
):
    window, workers = page
    populate(window)
    wait_until(qt_application, lambda: bool(workers))
    worker = workers[0]
    worker.app_icon_loaded.emit("example.app0", b"invalid-png", error)
    worker.finish()
    wait_until(qt_application, lambda: window._icons_controller._worker is None)
    item = window._detail_icon_by_pkg["example.app0"]
    # 名称补全也会重建提示，失败原因应保留一次，并保持完整包名可读。
    window._on_detail("example.app0", "新名称", "2.0", "")
    for _ in range(2):
        window._icons_controller.decorate("example.app0")
    for column in range(4):
        for text in (item.toolTip(column),
                     item.data(column, Qt.ItemDataRole.AccessibleDescriptionRole)):
            assert reason in text
            assert text.count(reason) == 1
            assert "example.app0" in text and "刷新重试" in text
            assert "private-device" not in text and "/private/" not in text
            assert "192.0.2.23" not in text
    window._icons_controller._load_visible()
    assert len(workers) == 1


@pytest.mark.parametrize("reset", ["refresh", "uninstall", "close"])
def test_refresh_uninstall_and_close_clear_icon_failure_descriptions(page, qt_application, reset):
    window, workers = page
    populate(window)
    wait_until(qt_application, lambda: bool(workers))
    worker = workers[0]
    reason = "应用图标组件缺失"
    worker.app_icon_loaded.emit("example.app0", b"", reason)
    worker.finish()
    wait_until(qt_application, lambda: window._icons_controller._worker is None)
    item = window._detail_icon_by_pkg["example.app0"]
    assert reason in item.toolTip(0)
    if reset == "refresh":
        window._icons_controller.reset(preserve_cache=True)
    elif reset == "uninstall":
        window._icons_controller.retain_packages(set())
    else:
        window.request_dispose()
    assert not window._icons_controller.failures
    for column in range(4):
        assert reason not in item.toolTip(column)
        assert "图标未读取" not in item.toolTip(column)
        assert reason not in item.data(column, Qt.ItemDataRole.AccessibleDescriptionRole)


@pytest.mark.parametrize("closing", [False, True])
def test_late_icon_failure_cannot_reappear_after_refresh_or_close(page, qt_application, closing):
    window, workers = page
    populate(window)
    wait_until(qt_application, lambda: bool(workers))
    worker = workers[0]
    item = window._detail_icon_by_pkg["example.app0"]
    if closing:
        window.request_dispose()
    else:
        window._icons_controller.reset(preserve_cache=True)
    worker.app_icon_loaded.emit("example.app0", b"", "应用图标组件缺失")
    worker.finish()
    wait_until(qt_application, lambda: window._icons_controller._worker is None)
    assert not window._icons_controller.failures
    assert "图标未读取" not in item.toolTip(0)
    assert "组件缺失" not in item.data(0, Qt.ItemDataRole.AccessibleDescriptionRole)
