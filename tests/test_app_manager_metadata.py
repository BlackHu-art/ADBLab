"""应用名称优先补全、增量缓存与刷新取消的页面回归。"""

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor

from gui.features.app_manager import AppManagerPage
from tests.app_manager_helpers import MetadataWorker, png
from tests.ui_geometry_helpers import wait_until

pytestmark = pytest.mark.ui


@pytest.fixture
def metadata_page(qt_application, monkeypatch):
    workers = []

    def create(*args, **kwargs):
        worker = MetadataWorker(*args, **kwargs)
        workers.append(worker)
        return worker

    monkeypatch.setattr("gui.features.app_manager.page.AppManagerWorker", create)
    page = AppManagerPage(device_ip="test-device")
    page._accept_android_user(0)
    page._active = True
    page._activated_once = True
    page.resize(860, 620)
    page.show()
    yield page, workers
    page.request_dispose()
    for worker in workers:
        if worker in page._workers and worker.isRunning():
            worker.finish()
    qt_application.processEvents()
    page.close()


def apps(count=1):
    return [(f"App {index:03}", f"example.app{index}", "Enabled", "User")
            for index in range(count)]


def metadata(worker, *, fingerprints=None, labels=None):
    for package in worker.packages:
        worker.app_metadata_loaded.emit({
            "package": package,
            "label": (labels or {}).get(package, f"真实名称 {package}"),
            "version": "1.0 (1)",
            "installed": "2026-09-25",
            "fingerprint": (fingerprints or {}).get(package, "user0:1:100:zh"),
        })
    worker.finish()


def images(worker):
    for package in worker.packages:
        worker.app_icon_loaded.emit(package, png(), "")
    worker.finish()


def refresh(page, workers, snapshot):
    page._load_apps()
    worker = workers[-1]
    assert worker.operation == "load_apps"
    worker.user_id = 0
    worker.user_context_loaded.emit(0)
    worker.apps_loaded.emit(snapshot)
    worker.finish()


def test_duplicate_package_loads_once_and_updates_every_visible_row(metadata_page, qt_application):
    """进度和派发按包计数，原始重复行共享名称、版本、真实图标和失效提示。"""
    page, workers = metadata_page
    page._populate(apps() * 2)
    package = "example.app0"
    wait_until(qt_application, lambda: bool(workers))
    assert workers[0].operation == "load_metadata_batch"
    assert workers[0].packages == [package]
    assert page.status_bar.text() == "正在读取详情 0/1"
    metadata(workers[0], labels={package: "新版应用"})
    wait_until(qt_application, lambda: len(workers) == 2)
    assert workers[1].operation == "load_icon_batch"
    assert workers[1].packages == [package]
    images(workers[1])
    controller = page._icons_controller
    wait_until(qt_application, lambda: not controller.busy)
    assert page.status_bar.text() == "共 1 个应用 · 图标按需加载"
    assert page._loaded_detail_packages == {package}
    assert not page._has_unloaded_details()
    items = [page.icon_list.topLevelItem(i) for i in (0, 1)]
    for row, item in enumerate(items):
        assert page.model.item(row, 1).text() == item.text(1) == "新版应用"
        assert page.model.item(row, 3).text() == "1.0 (1)"
        assert "1.0 (1)" in item.toolTip(1)
        assert item.icon(0).cacheKey() == controller.cache[package].cacheKey()
    controller.validate_metadata(package, "changed")
    controller._record_failure(package)
    controller.decorate(package)
    for item in items:
        assert item.icon(0).cacheKey() == page._gen_icon("新版应用", "User").cacheKey()
        assert "图标未读取" in item.toolTip(1)
    controller.reset()
    assert all("图标未读取" not in item.toolTip(1) for item in items)


def test_duplicate_rows_added_late_keep_selection_and_name_until_user_changes(
    metadata_page, qt_application,
):
    page, workers = metadata_page
    package = "example.app0"
    page._populate([*apps(140), ("Z", package, "Enabled", "System")])
    assert page._views_controller.populating
    page.icon_list.topLevelItem(0).setSelected(True)
    page._on_detail(package, "新名称", "2.0", "")
    page.search_input.setText("新名称")
    wait_until(qt_application, lambda: not page._views_controller.populating)
    assert page.proxy.rowCount() == 2
    for row in (0, 140):
        item = page.icon_list.topLevelItem(row)
        assert item.isSelected() and not item.isHidden()
        assert item.text(1) == page.model.item(row, 1).text() == "新名称"
        assert page.model.item(row, 0).checkState() == Qt.CheckState.Checked
    page._on_detail(package, "其他名称", "3.0", "")
    page._filter()
    assert page.proxy.rowCount() == 0
    assert all(page.icon_list.topLevelItem(i).isHidden() for i in (0, 140))
    page._accept_android_user(10)
    page._populate(apps() * 2)
    assert not page.selected_packages and not page._loaded_detail_packages
    assert all(page.model.item(i, 1).text() == "App 000" for i in (0, 1))
    assert page._next_unloaded_detail_packages() == [package]


def test_visible_names_finish_before_icons_then_background_metadata(metadata_page, qt_application):
    page, workers = metadata_page
    page._populate(apps(80))
    wait_until(qt_application, lambda: bool(workers))
    assert workers[0].operation == "load_metadata_batch"
    first = workers[0]
    assert 0 < len(first.packages) < 80
    metadata(first)
    wait_until(qt_application, lambda: len(workers) == 2)
    assert workers[1].operation == "load_icon_batch"
    for package in workers[1].packages:
        assert page._detail_icon_by_pkg[package].text(1) == f"真实名称 {package}"
    images(workers[1])
    wait_until(qt_application, lambda: len(workers) == 3)
    assert workers[2].operation == "load_metadata_batch"
    assert set(workers[2].packages).isdisjoint(first.packages)
    assert sum(worker.running for worker in workers) == 1


@pytest.mark.parametrize("filtered", [False, True])
def test_adjacent_names_use_existing_background_batch(metadata_page, qt_application, filtered):
    """安装顺序与展示相反时，下一屏可复用在途文字，后台剩余名额按原顺序填充。"""
    page, workers = metadata_page
    rows = apps(160)
    if filtered:
        rows = [
            (name, f"{'drop' if index % 2 else 'keep'}.{pkg}", state, kind)
            for index, (name, pkg, state, kind) in enumerate(rows)
        ]
        page.search_input.setText("keep.")
        page._filter()
    page._populate(rows[::-1])
    wait_until(
        qt_application, lambda: len(workers) == 1 and not page._views_controller.populating,
    )
    metadata(workers[0])
    wait_until(qt_application, lambda: len(workers) == 2)
    assert workers[1].operation == "load_icon_batch"
    images(workers[1])
    wait_until(qt_application, lambda: len(workers) == 3)
    background = workers[2]
    assert background.operation == "load_metadata_batch"
    assert len(set(background.packages)) == len(background.packages) == 30
    assert background.user_id == 0
    bar = page.icon_list.verticalScrollBar()
    bar.setValue(bar.pageStep())
    visible = page._visible_detail_packages()
    assert visible and visible == background.packages[:len(visible)]
    if filtered:
        assert all(pkg.startswith("keep.") for pkg in visible)
        assert "drop.example.app159" in background.packages
    page._load_visible_details()
    assert not background.aborted and len(workers) == 3
    metadata(background)
    wait_until(qt_application, lambda: len(workers) == 4)
    assert workers[3].operation == "load_icon_batch"
    assert set(workers[3].packages) == set(visible)
    assert sum(worker.running for worker in workers) == 1


def test_summary_distinguishes_on_demand_icons_and_preserves_external_status(
    metadata_page, qt_application,
):
    from gui.i18n import tr

    page, workers = metadata_page
    page._populate(apps(2))
    wait_until(qt_application, lambda: len(workers) == 1)
    metadata(workers[0])
    wait_until(qt_application, lambda: len(workers) == 2)
    busy = tr("共 {value0} 个应用 · 正在读取图标").format(value0=2)
    idle = tr("共 {value0} 个应用 · 图标按需加载").format(value0=2)
    assert page.status_bar.text() == busy
    assert page.status_bar.accessibleDescription() == busy
    assert page.status_bar.display_text() in (busy, tr("{value0} · 正在取图").format(value0=2))
    images(workers[1])
    wait_until(qt_application, lambda: page.status_bar.text() == idle)
    assert page.status_bar.toolTip() == idle
    assert page.status_bar.display_text() in (idle, tr("{value0} · 按需取图").format(value0=2))
    page.view_toggle.click()
    assert page.status_bar.text() == tr("已加载 {value0} 个应用").format(value0=2)
    page.view_toggle.click()
    assert page.status_bar.text() == idle
    page._icons_controller._verified.clear()
    page._icons_controller.schedule(immediate=True)
    wait_until(qt_application, lambda: len(workers) == 3)
    assert page.status_bar.text() == busy
    page.status_bar.setText("批量操作结果")
    images(workers[2])
    wait_until(qt_application, lambda: not page._icons_controller.busy)
    assert page.status_bar.text() == "批量操作结果"
    assert page.status_bar.display_text() == "批量操作结果"


@pytest.mark.parametrize("succeeded", [True, False])
def test_last_metadata_and_icons_leave_action_result_visible(
    metadata_page, qt_application, succeeded,
):
    page, workers = metadata_page
    page._populate(apps(2))
    wait_until(qt_application, lambda: len(workers) == 1)
    page.status_bar.setText("批量操作完成")
    if succeeded:
        metadata(workers[0])
    else:
        workers[0].finish()
    wait_until(qt_application, lambda: len(workers) == 2)
    assert page.status_bar.text() == "批量操作完成"
    images(workers[1])
    wait_until(qt_application, lambda: not page._icons_controller.busy)
    assert page.status_bar.text() == "批量操作完成"


def test_narrow_summary_shows_pending_details_before_and_after_first_batch(
    metadata_page, qt_application,
):
    from gui.i18n import tr

    page, workers = metadata_page
    status = page.status_bar
    status.setFixedWidth(status.fontMetrics().horizontalAdvance(f'{tr("详情")} 120/120') + 4)
    seen = []

    def record(state, message):
        if state == "ready":
            seen.append((status.display_text(), status.toolTip(), status.accessibleDescription()))

    page.load_state_changed.connect(record)
    refresh(page, workers, apps(120))
    wait_until(qt_application, lambda: len(workers) == 2)
    full = tr("已加载 {value0} 个应用，正在读取详情…").format(value0=120)
    assert seen == [(f'{tr("详情")} 0/120', full, full)]
    metadata(workers[1])
    wait_until(qt_application, lambda: len(workers) == 3)
    done = len(workers[1].packages)
    assert status.display_text() == f'{tr("详情")} {done}/120'
    images(workers[2])
    wait_until(qt_application, lambda: len(workers) == 4)
    assert status.display_text() == f'{tr("详情")} {done}/120'
    assert status.text() == tr("正在读取详情 {value0}/{value1}").format(value0=done, value1=120)
    status.setFixedWidth(status.fontMetrics().horizontalAdvance(f"{done}/120") + 4)
    assert status.display_text() == f"{done}/120"
    percent = f"{done * 100 // 120}%"
    status.setFixedWidth(status.fontMetrics().horizontalAdvance(percent) + 4)
    assert status.display_text() == percent
    assert status.toolTip() == status.accessibleDescription() == status.text()
    page.set_device_connected(False)
    assert status.toolTip() == tr("设备已离线，仍可查看缓存的应用列表。")
    assert status.display_text() != percent


def test_empty_snapshot_finishes_without_requesting_details_or_icons(metadata_page, qt_application):
    from gui.i18n import tr

    page, workers = metadata_page
    refresh(page, workers, [])
    wait_until(qt_application, lambda: page.load_state == "ready" and not page._load_in_progress)
    assert page.status_bar.text() == tr("已加载 {value0} 个应用").format(value0=0)
    page._load_visible_details()
    page._icons_controller._load_visible()
    assert len(workers) == 1


def test_visible_names_can_start_while_loading_the_tail(metadata_page, qt_application):
    """图文首项对应源表末行。两种视图不按行号配对，文字返回早也不能提前开放写操作。"""
    page, workers = metadata_page
    rows = apps(800)[::-1]
    package = rows[-1][1]
    cached = rows[-2][1]
    page._detail_cache[cached] = ("已有名称", "", "")
    page.selected_packages.add(package)
    page._active_load_request = page._load_request_id = 1
    page._load_in_progress = True
    page._set_load_state("loading", "loading")
    page._populate(rows, request_id=1)
    assert not workers
    assert package in page._detail_icon_by_pkg and package not in page._detail_row_by_pkg
    page._on_load_worker_finished(1)
    assert len(workers) == 1 and workers[0].operation == "load_metadata_batch"
    first = workers[0]
    assert first.user_id == 0 and first.packages == page._visible_detail_packages()
    page._on_load_worker_finished(1)
    assert len(workers) == 1
    metadata(first, labels={cached: ""})
    assert page._load_in_progress and not page._can_modify_apps()
    assert page.load_state == "loading" and page.status_bar.text() == "loading"
    assert len(workers) == 1
    wait_until(qt_application, lambda: not page._load_in_progress)
    row = page._detail_row_by_pkg[package]
    assert row == len(rows) - 1
    assert page.model.item(row, 1).text() == f"真实名称 {package}"
    assert page.model.item(row, 3).text() == page.model.item(row, 3).toolTip() == "1.0 (1)"
    cached_name = page.model.item(row - 1, 1).text()
    assert cached_name == page._detail_icon_by_pkg[cached].text(1) == "已有名称"
    assert page._detail_icon_by_pkg[package].isSelected()
    assert page._can_modify_apps() and page.load_state == "ready"
    wait_until(qt_application, lambda: len(workers) > 1)
    assert workers[1].operation == "load_icon_batch"
    assert workers[1].packages == first.packages[:12]


def test_visible_names_wait_for_a_complete_first_screen(metadata_page, qt_application, monkeypatch):
    """首批建行超时只能显示三项，首屏名称不能拆成两次设备查询。"""
    page, workers = metadata_page
    ticks = iter((0.0, 0.001, 0.002, 0.008))
    monkeypatch.setattr("gui.features.app_manager.views.perf_counter", lambda: next(ticks, 0.009))
    page._active_load_request = page._load_request_id = 1
    page._load_in_progress = True
    page._populate(apps(800)[::-1], request_id=1)
    page._on_load_worker_finished(1)
    assert len(page._visible_detail_packages()) == 3
    assert not workers
    page._views_controller._continue_population()
    first = page._visible_detail_packages()
    assert len(first) > 3 and page._load_in_progress
    assert len(workers) == 1 and workers[0].operation == "load_metadata_batch"
    assert workers[0].packages == first
    metadata(workers[0])
    wait_until(qt_application, lambda: len(workers) > 1)
    assert workers[1].operation == "load_icon_batch" and workers[1].packages == first[:12]


def test_refresh_while_loading_names_keeps_replacement_user_isolated(metadata_page, qt_application):
    page, workers = metadata_page
    refresh(page, workers, apps(800)[::-1])
    wait_until(qt_application, lambda: len(workers) == 2)
    old = workers[-1]
    assert page._load_in_progress and old.operation == "load_metadata_batch"
    page.retry_load()
    wait_until(qt_application, lambda: len(workers) == 3)
    replacement = workers[-1]
    assert old.aborted and replacement.operation == "load_apps"
    replacement.user_context_loaded.emit(10)
    replacement.apps_loaded.emit(apps(1))
    replacement.finish()
    wait_until(qt_application, lambda: not page._load_in_progress)
    assert page._android_user_id == 10 and len(workers) == 3
    metadata(old)
    wait_until(qt_application, lambda: len(workers) >= 4)
    assert not page._detail_cache and not page._icons_controller._fingerprints
    assert page._detail_icon_by_pkg["example.app0"].text(1) == "App 000"
    assert workers[-1].operation == "load_metadata_batch" and workers[-1].user_id == 10


@pytest.mark.parametrize("state", ["refresh", "inactive", "offline", "deselected", "table", "user"])
def test_busy_or_nonvisible_population_does_not_start_visible_names(metadata_page, state):
    page, workers = metadata_page
    page._active_load_request = page._load_request_id = 1
    page._load_in_progress = True
    page._populate(apps(300), request_id=1)
    if state == "refresh":
        page._load_apps()
    elif state == "inactive":
        page.deactivate()
    elif state == "offline":
        page.set_device_connected(False)
    elif state == "deselected":
        page.set_device_selected(False)
    elif state == "table":
        page._toggle_view()
    else:
        page._android_user_ready = False
    page._on_load_worker_finished(1)
    assert page._load_in_progress and not workers


def test_deselected_list_keeps_selection_hint_and_can_resume(metadata_page, qt_application):
    page, workers = metadata_page
    page._load_apps()
    worker = workers[-1]
    worker.user_id = 0
    worker.user_context_loaded.emit(0)
    page.set_device_selected(False)
    headline = page.status_bar.text()
    worker.apps_loaded.emit(apps(2))
    worker.finish()
    wait_until(qt_application, lambda: not page._load_in_progress)
    assert page.status_bar.text() == headline
    assert page.model.rowCount() == 2
    assert len(workers) == 1
    page.set_device_selected(True)
    wait_until(qt_application, lambda: len(workers) == 2)
    assert workers[1].operation == "load_metadata_batch"
    page.set_device_selected(False)
    metadata(workers[1])
    wait_until(qt_application, lambda: not page._detail_worker_running)
    assert page.status_bar.text() == headline
    assert page._views_controller._details_complete
    page.set_device_selected(True)
    wait_until(qt_application, lambda: len(workers) == 3)
    assert workers[-1].operation == "load_icon_batch"
    images(workers[-1])
    wait_until(qt_application, lambda: not page._icons_controller.busy)
    from gui.i18n import tr
    assert page.status_bar.text() == tr("共 {value0} 个应用 · 图标按需加载").format(value0=2)


@pytest.mark.parametrize("table", [False, True])
def test_reconnect_resumes_remaining_names_once(metadata_page, qt_application, table):
    page, workers = metadata_page
    if table:
        page._toggle_view()
    page._populate(apps(80))
    wait_until(qt_application, lambda: bool(workers))
    if not table:
        metadata(workers[0])
        wait_until(qt_application, lambda: len(workers) == 2)
        images(workers[1])
        wait_until(qt_application, lambda: len(workers) == 3)
    batch = workers[-1]
    assert batch.operation == "load_metadata_batch"
    page.set_device_selected(False)
    page.set_device_connected(False)
    metadata(batch)
    wait_until(qt_application, lambda: not page._detail_worker_running)
    completed = set(page._loaded_detail_packages)
    assert 0 < len(completed) < 80 and workers[-1] is batch

    # 工作区先同步选中状态，再同步在线状态；前一个回调仍处于离线状态。
    page.set_device_selected(True)
    assert not page._detail_timer.isActive()
    page.set_device_connected(True)
    page.set_device_connected(True)
    wait_until(qt_application, lambda: workers[-1] is not batch)
    resumed = workers[-1]
    assert resumed.operation == "load_metadata_batch" and resumed.user_id == 0
    assert resumed.packages and completed.isdisjoint(resumed.packages)
    assert sum(worker.running for worker in workers) == 1


def test_scroll_into_prefetch_reuses_batch_and_reports_real_demand(metadata_page, qt_application):
    from gui.i18n import tr

    page, workers = metadata_page
    page._populate(apps(24))
    wait_until(qt_application, lambda: len(workers) == 1)
    metadata(workers[0])
    wait_until(qt_application, lambda: len(workers) == 2)
    images(workers[1])
    wait_until(qt_application, lambda: len(workers) == 3)
    metadata(workers[2])
    wait_until(qt_application, lambda: len(workers) == 4)
    idle = tr("共 {value0} 个应用 · 图标按需加载").format(value0=24)
    assert page.status_bar.text() == idle
    ahead = workers[3]
    page.icon_list.scrollToItem(page._detail_icon_by_pkg[ahead.packages[0]])
    pending = tr("共 {value0} 个应用 · 正在读取图标").format(value0=24)
    wait_until(qt_application, lambda: page.status_bar.text() == pending)
    assert len(workers) == 4 and not ahead.aborted
    images(ahead)
    wait_until(qt_application, lambda: page.status_bar.text() == idle)


def test_completed_details_do_not_rescan_apps_when_scrolling(metadata_page, qt_application):
    class CountedRows(list):
        scans = 0

        def __iter__(self):
            self.scans += 1
            return super().__iter__()

    page, workers = metadata_page
    page._populate(apps(3))
    wait_until(qt_application, lambda: len(workers) == 1)
    metadata(workers[0])
    wait_until(qt_application, lambda: len(workers) == 2)
    images(workers[1])
    wait_until(qt_application, lambda: not page._icons_controller.busy)
    rows = CountedRows(page._apps_data)
    page._apps_data = rows
    page._load_visible_details()
    page._icons_controller._load_visible()
    assert rows.scans == 0
    refresh(page, workers, apps(6))
    wait_until(qt_application, lambda: len(workers) == 4)
    assert workers[-1].operation == "load_metadata_batch"
    assert "example.app5" in workers[-1].packages


def test_icon_query_carries_verified_metadata_identity(metadata_page, qt_application):
    page, workers = metadata_page
    page._populate(apps())
    wait_until(qt_application, lambda: len(workers) == 1)
    metadata(workers[0])
    wait_until(qt_application, lambda: len(workers) == 2)
    assert workers[1].expected_fingerprints == {"example.app0": "user0:1:100:zh"}


def test_refresh_reuses_only_icons_with_unchanged_fingerprint(metadata_page, qt_application):
    page, workers = metadata_page
    page._populate(apps(2))
    wait_until(qt_application, lambda: len(workers) == 1)
    metadata(workers[0])
    wait_until(qt_application, lambda: len(workers) == 2)
    images(workers[1])
    wait_until(qt_application, lambda: page._icons_controller._worker is None)
    refresh(page, workers, apps(2))
    wait_until(qt_application, lambda: len(workers) == 4)
    assert page._detail_icon_by_pkg["example.app0"].text(1) == "真实名称 example.app0"
    assert page._detail_icon_by_pkg["example.app0"].icon(0).pixmap(48, 48).toImage().pixelColor(
        24, 24
    ) != QColor("#e61b72")
    metadata(workers[3], fingerprints={"example.app1": "user0:2:200:zh"})
    wait_until(qt_application, lambda: len(workers) == 5)
    assert workers[4].operation == "load_icon_batch"
    assert workers[4].packages == ["example.app1"]
    assert page._detail_icon_by_pkg["example.app0"].icon(0).pixmap(48, 48).toImage().pixelColor(
        24, 24
    ) == QColor("#e61b72")


@pytest.mark.parametrize("previous", ["metadata", "icons"])
def test_current_rows_resume_immediately_when_refresh_releases_old_reader(
    metadata_page, qt_application, monkeypatch, previous,
):
    page, workers = metadata_page
    page._populate(apps(16))
    page._load_visible_details()
    if previous == "icons":
        metadata(workers[0])
        wait_until(qt_application, lambda: len(workers) == 2)
    old = workers[-1]
    refresh(page, workers, apps(16))
    wait_until(qt_application, lambda: not page._load_in_progress)
    assert old.aborted and old.running and workers[-1].operation == "load_apps"
    page._load_visible_details()
    assert sum(worker.running for worker in workers) == 1
    delays = []
    schedule = page._schedule_visible_detail_load

    def track(delay_ms=120):
        delays.append(delay_ms)
        schedule(delay_ms)

    monkeypatch.setattr(page, "_schedule_visible_detail_load", track)
    old.finish()
    wait_until(qt_application, lambda: workers[-1].operation == "load_metadata_batch")
    assert 0 in delays and sum(worker.running for worker in workers) == 1
    assert workers[-1].packages == page._visible_detail_packages()


def test_refresh_cancels_old_metadata_and_waits_for_actual_finish(metadata_page, qt_application):
    page, workers = metadata_page
    page._populate(apps())
    wait_until(qt_application, lambda: len(workers) == 1)
    old = workers[0]
    refresh(page, workers, apps())
    qt_application.processEvents()
    assert old.aborted
    page._load_visible_details()
    page._icons_controller._load_visible()
    assert len(workers) == 2
    old.app_metadata_loaded.emit({"package": "example.app0", "label": "过期名称",
                                  "version": "9", "installed": "", "fingerprint": "old"})
    old.finish()
    wait_until(qt_application, lambda: len(workers) == 3)
    assert workers[2].operation == "load_metadata_batch"
    assert page.model.item(0, 1).text() == "App 000"
    assert page._detail_worker_running


@pytest.mark.parametrize("fallback", [False, True])
def test_unverified_refresh_does_not_reuse_cached_icon(metadata_page, qt_application, fallback):
    page, workers = metadata_page
    page._populate(apps())
    wait_until(qt_application, lambda: len(workers) == 1)
    metadata(workers[0])
    wait_until(qt_application, lambda: len(workers) == 2)
    images(workers[1])
    wait_until(qt_application, lambda: page._icons_controller._worker is None)
    refresh(page, workers, apps())
    wait_until(qt_application, lambda: len(workers) == 4)
    if fallback:
        workers[3].app_detail_batch.emit("example.app0", "兼容名称", "1.0", "")
    workers[3].finish()
    wait_until(qt_application, lambda: len(workers) == 5)
    assert workers[4].operation == "load_icon_batch"
    assert workers[4].packages == ["example.app0"]
    assert page._detail_icon_by_pkg["example.app0"].icon(0).pixmap(48, 48).toImage().pixelColor(
        24, 24
    ) != QColor("#e61b72")
    if not fallback:
        assert "部分" in page.status_bar.text()
        assert page.model.item(0, 1).text() == "真实名称 example.app0"
        assert not page._has_unloaded_details()


@pytest.mark.parametrize("move_again", [False, True])
def test_scroll_cancels_obsolete_icon_batch_without_starting_parallel_work(
    metadata_page, qt_application, move_again,
):
    page, workers = metadata_page
    page._populate(apps(80))
    wait_until(qt_application, lambda: len(workers) == 1)
    metadata(workers[0])
    wait_until(qt_application, lambda: len(workers) == 2)
    old = workers[1]
    page.icon_list.scrollToItem(page._detail_icon_by_pkg["example.app79"])
    wait_until(qt_application, lambda: old.aborted)
    page._load_visible_details()
    assert len(workers) == 2
    if move_again:
        page.icon_list.scrollToItem(page._detail_icon_by_pkg["example.app35"])
    assert old.isRunning() and len(workers) == 2
    old.finish()
    wait_until(qt_application, lambda: len(workers) == 3)
    assert workers[2].operation == "load_metadata_batch"
    assert workers[2].packages == page._visible_detail_packages()
    assert sum(worker.running for worker in workers) == 1
    if move_again:
        assert "example.app35" in workers[2].packages
        assert "example.app79" not in workers[2].packages
        assert page._detail_timer.interval() > 0
    else:
        assert "example.app79" in workers[2].packages
        assert page._detail_timer.interval() == 0
    assert page._icons_controller.failures == set()


@pytest.mark.parametrize("state", ["hidden", "finished", "running", "ordinary"])
def test_partial_background_does_not_block_a_larger_jump(metadata_page, qt_application, state):
    """跨屏时只有新增的相邻预读不能挡住视口，原本已命中的后台包仍可复用。"""
    page, workers = metadata_page
    rows = apps(110)
    page._populate(rows[::2] + rows[1::2] if state == "ordinary" else rows[::-1])
    wait_until(qt_application, lambda: len(workers) == 1)
    metadata(workers[0])
    wait_until(qt_application, lambda: len(workers) == 2)
    images(workers[1])
    wait_until(qt_application, lambda: len(workers) == 3)
    old = workers[2]
    bar = page.icon_list.verticalScrollBar()
    bar.setValue(round(bar.pageStep() * 1.5))
    visible = set(page._visible_detail_packages())
    assert visible.intersection(old.packages) and visible.difference(old.packages)
    if state == "ordinary":
        original = {row[1] for row in rows[::2]}
        assert visible.intersection(old.packages, original)
        page._load_visible_details()
        assert not old.aborted and len(workers) == 3
        return
    if state == "hidden":
        page._master_panel.hide()
        page._load_visible_details()
        assert not old.aborted and len(workers) == 3
        return
    if state == "finished":
        # 工作线程已结束但信号仍排队时，不能把失败改成取消并重发失败包。
        old.finish()
        page._load_visible_details()
        assert not old.aborted
        wait_until(qt_application, lambda: len(workers) == 4)
        assert page._failed_detail_packages == set(old.packages)
        assert workers[3].operation == "load_metadata_batch"
        assert set(workers[3].packages) == visible.difference(old.packages)
        return
    page._load_visible_details()
    assert old.aborted and len(workers) == 3
    old.finish()
    wait_until(qt_application, lambda: len(workers) == 4)
    assert workers[3].operation == "load_metadata_batch"
    assert set(workers[3].packages) == visible
    assert page._failed_detail_packages == set()


def test_scroll_requeues_cancelled_background_metadata_and_rejects_late_results(
    metadata_page, qt_application,
):
    page, workers = metadata_page
    page._populate(apps(80))
    wait_until(qt_application, lambda: len(workers) == 1)
    metadata(workers[0])
    wait_until(qt_application, lambda: len(workers) == 2)
    images(workers[1])
    wait_until(qt_application, lambda: len(workers) == 3)
    old = workers[2]
    old_packages = list(old.packages)
    page.icon_list.scrollToItem(page._detail_icon_by_pkg["example.app79"])
    wait_until(qt_application, lambda: old.aborted)
    assert len(workers) == 3
    old.app_metadata_loaded.emit({"package": old_packages[0], "label": "取消后的名称",
                                  "version": "9", "installed": "", "fingerprint": "old"})
    old.finish()
    wait_until(qt_application, lambda: len(workers) == 4)
    current = workers[3]
    assert "example.app79" in current.packages
    assert set(old_packages).isdisjoint(page._failed_detail_packages)
    assert old_packages[0] not in page._detail_cache
    assert old_packages[0] in page._next_unloaded_detail_packages()
    page._on_detail_worker_finished(old_packages, page._active_load_request, old)
    assert page._detail_worker_running and current.running


def test_scroll_prioritizes_icons_when_new_viewport_metadata_is_already_loaded(
    metadata_page, qt_application,
):
    page, workers = metadata_page
    page._populate(apps(80))
    wait_until(qt_application, lambda: len(workers) == 1)
    metadata(workers[0])
    wait_until(qt_application, lambda: len(workers) == 2)
    images(workers[1])
    wait_until(qt_application, lambda: len(workers) == 3)
    old = workers[2]
    for index in range(60, 80):
        package = f"example.app{index}"
        page._on_metadata({"package": package, "label": f"真实名称 {package}",
                           "version": "1", "installed": "", "fingerprint": "user0:1"})
    page.icon_list.scrollToItem(page._detail_icon_by_pkg["example.app79"])
    wait_until(qt_application, lambda: old.aborted)
    assert len(workers) == 3
    old.finish()
    wait_until(qt_application, lambda: len(workers) == 4)
    assert workers[3].operation == "load_icon_batch"
    assert "example.app79" in workers[3].packages


@pytest.mark.parametrize("query", ["", "已更新"])
def test_detail_updates_only_recheck_renamed_icons(
    qt_application, monkeypatch, query,
):
    """连续滚动时只重检本批改名的包，重复回填与单纯版本变化不应扫描全表。"""
    page = AppManagerPage()
    try:
        page._populate(apps(120))
        page.search_input.setText(query)
        views = page._views_controller
        # 隔离输入框自己的尾沿刷新，只观测后台详情交付。
        views._filter_timer.stop()
        visited = []
        original = views._filter_icon

        def record(item, *args):
            visited.append(item.text(1))
            return original(item, *args)

        monkeypatch.setattr(views, "_filter_icon", record)
        page._on_detail("example.app4", "临时名称", "1.0", "")
        page._on_detail("example.app4", "已更新 Demo", "2.0", "")
        page._on_detail("example.app8", "App 008", "2.0", "")
        qt_application.processEvents()
        assert visited == (["已更新 Demo"] if query else [])
        item = page._detail_icon_by_pkg["example.app4"]
        assert not item.isHidden()
        assert page._detail_icon_by_pkg["example.app8"].isHidden() == bool(query)
        assert page.proxy.rowCount() == (1 if query else 120)
        # 名称改变但仍匹配时，重复设置同一隐藏状态也会让 Qt 再做一次布局。
        writes = []
        with monkeypatch.context() as patch:
            patch.setattr(item, "setHidden", writes.append)
            page._on_detail("example.app4", "已更新 Demo 2", "3.0", "")
            qt_application.processEvents()
        assert writes == []
    finally:
        page.close()


def test_metadata_during_pending_search_applies_latest_query_to_both_views(qt_application):
    """连续输入还未稳定时详情先返回，未改名的应用也须跟随最新条件。"""
    page = AppManagerPage()
    try:
        page._populate(apps(12))
        page.search_input.setText("App")
        page.search_input.setText("App 003")
        assert page.proxy.rowCount() == 12
        page._on_detail("example.app0", "App 003 Demo", "1.0", "")
        qt_application.processEvents()
        visible = {pkg for pkg, item in page._detail_icon_by_pkg.items() if not item.isHidden()}
        table = {page.proxy.index(row, 2).data() for row in range(page.proxy.rowCount())}
        assert visible == table == {"example.app0", "example.app3"}
    finally:
        page.close()


def test_name_search_reveals_new_metadata_and_selection_survives_refresh(
    metadata_page, qt_application,
):
    page, workers = metadata_page
    page._populate(apps(2))
    page._detail_icon_by_pkg["example.app0"].setSelected(True)
    page.search_input.setText("真实名称")
    assert page.proxy.rowCount() == 0
    wait_until(qt_application, lambda: len(workers) == 1)
    metadata(workers[0])
    wait_until(qt_application, lambda: page.proxy.rowCount() == 2
               and not page._detail_icon_by_pkg["example.app0"].isHidden())
    refresh(page, workers, apps(2))
    wait_until(qt_application, lambda: page.load_state == "ready")
    assert page.selected_packages == {"example.app0"}
    assert page._detail_icon_by_pkg["example.app0"].isSelected()
    assert page.proxy.rowCount() == 2


def test_failed_refresh_preserves_old_text_but_does_not_resume_unverified_icon_io(
    metadata_page, qt_application,
):
    page, workers = metadata_page
    page._populate(apps(80))
    wait_until(qt_application, lambda: len(workers) == 1)
    metadata(workers[0])
    wait_until(qt_application, lambda: len(workers) == 2)
    images(workers[1])
    wait_until(qt_application, lambda: len(workers) == 3)
    old = workers[2]
    page._load_apps()
    failed_refresh = workers[3]
    failed_refresh.log_message.emit("Error: test device unavailable")
    failed_refresh.finish()
    old.finish()
    wait_until(qt_application, lambda: page.load_state == "error"
               and not page._detail_worker_running)
    page._load_visible_details()
    page._icons_controller._load_visible()
    assert len(workers) == 4
    assert page._pending_detail_packages == set()
    assert page._loaded_detail_packages == set()
    assert page._detail_icon_by_pkg["example.app0"].text(1) == "真实名称 example.app0"
    assert "Error" in page.status_bar.text()
    refresh(page, workers, apps(80))
    wait_until(qt_application, lambda: len(workers) == 6)
    assert workers[5].operation == "load_metadata_batch"
    assert "example.app0" in workers[5].packages


def test_switch_to_table_cancels_icons_and_waits_before_loading_visible_names(
    metadata_page, qt_application,
):
    page, workers = metadata_page
    page._populate(apps(80))
    wait_until(qt_application, lambda: len(workers) == 1)
    metadata(workers[0])
    wait_until(qt_application, lambda: len(workers) == 2)
    old = workers[1]
    page.view_toggle.click()
    assert not page._view_mode
    assert page._visible_detail_packages()
    assert old.aborted
    page._load_visible_details()
    assert len(workers) == 2
    old.finish()
    wait_until(qt_application, lambda: len(workers) == 3)
    assert workers[2].operation == "load_metadata_batch"
    assert set(workers[2].packages).isdisjoint(workers[0].packages)
    assert sum(worker.running for worker in workers) == 1
    assert page._icons_controller.failures == set()


@pytest.mark.parametrize("in_flight", [False, True])
def test_final_viewport_name_dispatch_keeps_in_flight_cleanup_budget(
    metadata_page, qt_application, in_flight,
):
    """首屏刚画完就松手，直接读目标屏。已有的短查询不因松手被提前取消。"""
    page, workers = metadata_page
    page._populate(apps(170))
    wait_until(qt_application, lambda: len(workers) == 1)
    metadata(workers[0])
    wait_until(qt_application, lambda: len(workers) == 2)
    images(workers[1])
    wait_until(qt_application, lambda: not page._icons_controller.busy)
    if in_flight:
        wait_until(qt_application, lambda: len(workers) == 3)
        assert workers[2]._app_background_details
    else:
        assert len(workers) == 2
        assert page._detail_timer.isActive() and page._detail_timer.interval() > 0
    bar = page.icon_list.verticalScrollBar()
    for fraction in (0.3, 0.8, 0.5, 1):
        bar.setValue(round(bar.maximum() * fraction))
    bar.sliderReleased.emit()
    qt_application.processEvents()
    if in_flight:
        assert len(workers) == 3 and not workers[2].aborted
        metadata(workers[2])
    else:
        assert page._detail_timer.interval() == 0
    wait_until(qt_application, lambda: len(workers) == 3 + int(in_flight))
    final = workers[-1]
    assert final.operation == "load_metadata_batch"
    assert final.packages == page._visible_detail_packages()
    assert not final._app_background_details and not any(worker.aborted for worker in workers)
    metadata(final)
    wait_until(qt_application, lambda: len(workers) == 4 + int(in_flight))
    assert workers[-1].operation == "load_icon_batch" and workers[-1].packages == final.packages


def test_large_jump_during_background_finish_keeps_only_the_final_viewport(
    metadata_page, qt_application,
):
    """后台详情在两次拖动之间收尾时，不为中间屏建立新请求。"""
    page, workers = metadata_page
    page._populate(apps(200))
    wait_until(qt_application, lambda: len(workers) == 1)
    metadata(workers[0])
    wait_until(qt_application, lambda: len(workers) == 2)
    images(workers[1])
    wait_until(qt_application, lambda: len(workers) == 3)
    bar = page.icon_list.verticalScrollBar()
    bar.setValue(bar.maximum() // 2)
    metadata(workers[2])
    wait_until(qt_application, lambda: page._detail_worker is not workers[2])
    assert len(workers) == 3
    assert not page._detail_timer.isActive()
    bar.setValue(bar.maximum())
    bar.sliderReleased.emit()
    wait_until(qt_application, lambda: len(workers) == 4)
    assert workers[3].packages == page._visible_detail_packages()
    assert "example.app199" in workers[3].packages
    assert not any(worker.aborted for worker in workers)
    metadata(workers[3])
    wait_until(qt_application, lambda: len(workers) == 5)
    images(workers[4])
    wait_until(qt_application, lambda: not page._icons_controller.busy)
    bar.setValue(0)
    page.icon_list.viewport().repaint()
    controller = page._icons_controller
    assert controller._verified.issuperset(controller._viewport_packages())
    assert controller._timer.isActive() and controller._timer.interval() <= 20
    wait_until(qt_application, lambda: len(workers) == 6)
    assert workers[5]._app_background_details
    assert set(workers[5].packages).isdisjoint(workers[0].packages)
    assert not any(worker.aborted for worker in workers)


@pytest.mark.parametrize("action", ["search", "end"])
def test_final_app_selection_precedes_background_names(metadata_page, qt_application, action):
    """Enter 确认搜索或 End 松键后，当前屏不排在尚未发出的后台补全之后。"""
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    page, workers = metadata_page
    page._populate(apps(200))
    wait_until(qt_application, lambda: len(workers) == 1)
    metadata(workers[0])
    wait_until(qt_application, lambda: len(workers) == 2)
    images(workers[1])
    wait_until(qt_application, lambda: not page._icons_controller.busy)
    if action == "search":
        page.search_input.setText("e")
        page.search_input.setText("example.app19")
        page._load_visible_details()
        assert len(workers) == 2
        QTest.keyClick(page.search_input, Qt.Key.Key_Return)
        assert page._detail_timer.interval() == 0
    else:
        page.icon_list.setFocus()
        QTest.keyClick(page.icon_list, Qt.Key.Key_End)
        assert page.icon_list.currentIndex().row() == 199
        assert page.icon_list.verticalScrollBar().value() > 0
        assert not page._icons_controller._jumps.isValid()
    wait_until(qt_application, lambda: len(workers) == 3)
    assert not workers[2]._app_background_details
    assert workers[2].packages == page._visible_detail_packages()
    assert all(pkg.startswith("example.app19") for pkg in workers[2].packages)


@pytest.mark.parametrize("image_first", [True, False])
def test_cold_icons_wait_for_matching_name_and_version(metadata_page, qt_application, image_first):
    """已确认用户的冷首屏可交叠读取，两种到达顺序均不得显示另一版本的图标。"""
    page, workers = metadata_page
    refresh(page, workers, apps(2))
    wait_until(qt_application, lambda: len(workers) >= 2)
    icons = page._icons_controller
    icons._load_visible()
    assert [w.operation for w in workers] == ["load_apps", "load_metadata_batch", "load_icon_batch"]
    _, names, pixels = workers
    assert names.running and pixels.running and names.user_id == pixels.user_id == 0
    assert pixels.packages == names.packages == icons._viewport_packages()
    same, changed = names.packages
    pixels.icon_identities.update({same: "a" * 64, changed: "b" * 64})
    if image_first:
        images(pixels)
        wait_until(qt_application, lambda: not icons.busy)
        assert not icons.cache and not icons.failures
    metadata(names, fingerprints={same: "a" * 64, changed: "c" * 64})
    wait_until(qt_application, lambda: not page._detail_worker_running)
    assert page._app_labels[changed] == f"真实名称 {changed}"
    if not image_first:
        assert not icons.cache
        images(pixels)
    wait_until(qt_application, lambda: not icons.busy)
    assert set(icons.cache) == icons._verified == {same}
    assert icons.failures == {changed}
    icons._load_visible()
    assert len(workers) == 3


def test_cold_icon_unconfirmed_bytes_discarded_on_user_switch(metadata_page, qt_application):
    page, workers = metadata_page
    refresh(page, workers, apps())
    wait_until(qt_application, lambda: len(workers) >= 2)
    icons = page._icons_controller
    icons._load_visible()
    assert len(workers) == 3
    _, names, pixels = workers
    package = names.packages[0]
    pixels.icon_identities[package] = "a" * 64
    images(pixels)
    wait_until(qt_application, lambda: not icons.busy)
    page._accept_android_user(10)
    icons.validate_metadata(package, "a" * 64)
    assert not icons.cache and not icons.failures and not icons._verified
