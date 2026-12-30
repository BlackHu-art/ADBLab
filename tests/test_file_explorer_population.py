"""大目录在事件循环分批提交，未完成的行不能成为文件操作目标。"""

from threading import Event, get_ident
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PySide6.QtCore import QItemSelectionModel, QObject, QPersistentModelIndex, Qt, QTimer, Signal
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QStyleOptionViewItem

from gui.features.file_explorer import FileExplorerPage
from gui.i18n import tr
from models.file_explorer_worker import ADBWorker, DirectoryListWorker, TransferWorker
from services.file_explorer import DirectoryListing, DirectoryRows, FileEntry
from tests.ui_geometry_helpers import wait_until

pytestmark = pytest.mark.ui


def test_selecting_device_on_active_unloaded_page_starts_first_browse(
    qt_application, monkeypatch,
):
    page = FileExplorerPage(device_ip="demo-a")
    page._active = True
    page._device_selected = False
    page._device_connected = True
    page._loaded_once = False
    calls = []
    monkeypatch.setattr(page, "_refresh", lambda *args, **kwargs: calls.append((args, kwargs)))
    try:
        page.set_device_selected(True)
        assert page._loaded_once is True
        assert calls
    finally:
        page.request_dispose("test")
        page.close()
        qt_application.processEvents()


@pytest.fixture
def page(qt_application, monkeypatch):
    monkeypatch.setattr(DirectoryListWorker, "start", lambda worker: None)
    for worker_type in (ADBWorker, TransferWorker):
        monkeypatch.setattr(worker_type, "start", lambda worker: pytest.fail("device task"))
    widget = FileExplorerPage(device_ip="population-test")
    widget._loaded_once = True
    try:
        yield widget
    finally:
        widget.request_dispose("test")
        widget.close()
        qt_application.processEvents()


def listing(count, prefix="file"):
    return DirectoryListing(tuple(
        FileEntry(f"{prefix}-{index:05}.txt", "TXT", "1 KB", "2026-10-15 12:00:00", 1024, False)
        for index in range(count)
    ), {})


def respond(page, result, *, path=None):
    page._refresh(requested_path=path, navigation_action="push" if path else "refresh")
    request_id, requested_path = page._active_refresh
    page._on_ls_result(result, False, request_id=request_id, requested_path=requested_path)


def drain(app, predicate):
    for _ in range(2000):
        if predicate():
            return
        app.processEvents()
    pytest.fail("directory work did not settle")


def select(page, *names):
    for row in range(page.table.rowCount()):
        if page._file_name_at(row) in names:
            index = page.table.model().index(row, page.SIZE_COL)
            page.table.selectionModel().select(
                index,
                QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows,
            )
            page.table.selectionModel().setCurrentIndex(
                index, QItemSelectionModel.SelectionFlag.NoUpdate,
            )


def selected(page):
    return {
        page._file_name_at(index.row()) for index in page.table.selectionModel().selectedIndexes()
    }


def visible(page):
    return {
        page._file_name_at(row) for row in range(page.table.rowCount())
        if not page.table.isRowHidden(row)
    }


@pytest.mark.parametrize("count", [128, 129, 2048])
def test_copy_uses_only_visible_selected_files_in_current_order(
    page, qt_application, monkeypatch, count,
):
    respond(page, listing(count), path="/folder")
    drain(qt_application, lambda: page._can_use_directory_snapshot())
    page.set_device_connected(False)
    drain(qt_application, lambda: not page._list_controller.populating)
    table = page.table
    table.selectAll()
    expected = [page._file_name_at(row) for row in range(table.rowCount())]
    assert expected[0] == ".."
    table.setRowHidden(2, True)
    page._copy_items(False)
    assert page.clipboard == [
        f"/folder/{name}" for row, name in enumerate(expected) if row not in (0, 2)
    ]
    table.setRowHidden(2, False)
    if table.entries:
        monkeypatch.setattr(
            table, "selectedIndexes", lambda: pytest.fail("unexpected per-cell expansion"),
        )
    page._copy_items(True)
    assert page.clipboard == [f"/folder/{name}" for name in expected[1:]]


def test_pull_picker_rejects_replaced_directory_context(
    page, qt_application, monkeypatch, tmp_path,
):
    respond(page, listing(129))
    drain(qt_application, lambda: page._can_use_directory_snapshot())
    select(page, "file-00001.txt")
    queued = Mock()

    def choose(*_args):
        page.set_device_selected(False)
        page.set_device_selected(True)
        return str(tmp_path)

    monkeypatch.setattr(page._ops_controller, "_global_save_dir", lambda: "")
    monkeypatch.setattr(page._ops_controller, "_enqueue_batch", queued)
    monkeypatch.setattr("gui.features.file_explorer.ops.QFileDialog.getExistingDirectory", choose)
    page._pull_selected()
    queued.assert_not_called()


def test_large_directory_icon_style_reads_each_role_once(page, qt_application, monkeypatch):
    """大目录滚动每格只需一次样式数据，类型列保留图标与辅助文本。"""
    respond(page, listing(256))
    drain(qt_application, lambda: not page._directory_loading)
    model = page.table.model()
    index = model.index(201, page.TYPE_COL)
    roles = []
    original = type(model).data

    def record(self, cell, role):
        roles.append(role)
        return original(self, cell, role)

    option = QStyleOptionViewItem()
    with monkeypatch.context() as patch:
        patch.setattr(type(model), "data", record)
        page.table.itemDelegate().initStyleOption(option, index)
    assert option.text == "" and not option.icon.isNull()
    assert index.data(Qt.ItemDataRole.AccessibleTextRole) == "TXT"
    assert roles.count(Qt.ItemDataRole.FontRole) <= 1
    assert roles.count(Qt.ItemDataRole.ForegroundRole) <= 1


def test_large_directory_paints_before_actions_open_and_reuses_rows(page, qt_application):
    page.resize(1000, 700)
    page.show()
    qt_application.processEvents()
    respond(page, listing(4096))
    assert page._directory_loading and not page._can_use_directory_snapshot()
    assert page.table.updatesEnabled()
    assert page.table.model().index(1, page.NAME_COL).data() == "file-00000.txt"
    assert page.table.model().index(1, page.TYPE_COL).data(Qt.ItemDataRole.AccessibleTextRole)
    first = QPersistentModelIndex(page.table.model().index(1, page.NAME_COL))
    drain(qt_application, lambda: not page._directory_loading)
    assert page._file_name_at(4096) == "file-04095.txt"
    icon = page.table.model().index(4096, page.TYPE_COL).data(Qt.ItemDataRole.DecorationRole)
    assert not icon.isNull()
    assert page.table.model().index(4096, page.NAME_COL).data(Qt.ItemDataRole.UserRole).size == 1024
    respond(page, listing(4096, "new"))
    assert page.table.updatesEnabled() and page._directory_loading
    drain(qt_application, lambda: not page._directory_loading)
    assert not first.isValid()
    assert page._file_name_at(1) == "new-00000.txt"


def test_large_directory_publishes_complete_ranges_and_returns_to_small_table(page, qt_application):
    """交付新行时按完整区间通知视图，不能每个单元格触发一次刷新或跨事件阻塞模型。"""
    model = page.table.model()
    resets = []
    model.modelReset.connect(lambda: resets.append(model.rowCount()))
    changes = []
    model.dataChanged.connect(lambda first, last, *_: changes.append((first.row(), last.row())))
    respond(page, listing(129))
    assert not model.signalsBlocked()
    drain(qt_application, lambda: not page._directory_loading)
    assert resets == [130] and not changes
    assert model.index(129, page.NAME_COL).data() == "file-00128.txt"
    respond(page, listing(128, "small"))
    drain(qt_application, lambda: not page._directory_loading)
    assert not model.signalsBlocked()
    assert model.index(128, page.NAME_COL).data() == "small-00127.txt"
    assert resets == [130, 129] and not changes


def test_large_sort_yields_and_selection_follows_new_order_and_actions(
    page, qt_application, monkeypatch, tmp_path,
):
    rows = tuple(
        FileEntry(f"note-{index:04}.txt", "TXT", "1 KB", f"2026-09-10 08:{index % 60:02}",
                  2048 - index, False)
        for index in range(2048)
    )
    respond(page, DirectoryListing(rows, {}))
    drain(qt_application, lambda: not page._directory_loading)
    select(page, "note-0005.txt")
    previous = page.table.currentRow()
    page._header_clicked(page.SIZE_COL)
    assert not page._can_use_directory_snapshot()
    assert page.table.updatesEnabled()
    drain(qt_application, lambda: not page._directory_loading)
    assert page._file_name_at(0) == ".."
    assert page._file_name_at(1) == "note-2047.txt"
    assert page.table.currentRow() != previous
    assert page._file_name_at(page.table.currentRow()) == "note-0005.txt"
    assert selected(page) == {"note-0005.txt"}
    queued = []
    monkeypatch.setattr(page._ops_controller, "_global_save_dir", lambda: "")
    monkeypatch.setattr(
        "gui.features.file_explorer.ops.QFileDialog.getExistingDirectory",
        lambda *_: str(tmp_path),
    )
    monkeypatch.setattr(page._ops_controller, "_enqueue_batch", lambda *args: queued.append(args))
    page._pull_selected()
    assert queued == [("pull", [
        ("note-0005.txt", "/storage/emulated/0/note-0005.txt", str(tmp_path / "note-0005.txt"))
    ], page.current_path)]


@pytest.mark.parametrize("column", [
    FileExplorerPage.NAME_COL, FileExplorerPage.SIZE_COL,
    FileExplorerPage.TYPE_COL, FileExplorerPage.MODIFIED_COL,
])
@pytest.mark.parametrize("order", [Qt.SortOrder.AscendingOrder, Qt.SortOrder.DescendingOrder])
def test_large_order_matches_native_small_directory_groups(page, qt_application, column, order):
    sample = (
        FileEntry("中文", "Folder", "-", "Jan 08 12:15", 0, True),
        FileEntry("Apple.txt", "TXT", "2 KB", "2025-01-04 12:22", 2048, False),
        FileEntry("apple.txt", "TXT", "1 KB", "Sep 10 12:16", 1024, False),
        FileEntry("_file.zip", "ZIP", "0 B", "unknown", 0, False),
        FileEntry("á.png", "PNG", "4 KB", "2025-01-03 12:23", 4096, False),
        FileEntry("日本", "Link", "-", "Nov 03 11:08", 1, False, True),
    )
    respond(page, DirectoryListing(sample, {}))
    page.table.sortByColumn(column, order)
    expected = [page._file_name_at(i) for i in range(page.table.rowCount())]
    respond(page, DirectoryListing((*sample, *listing(1500).entries), {}))
    drain(qt_application, lambda: not page._directory_loading)
    assert [page._file_name_at(i) for i in range(page.table.rowCount())
            if page._file_name_at(i) in expected] == expected


def test_large_sort_replacement_then_navigation_keeps_only_current_actions(page, qt_application):
    respond(page, listing(2048))
    drain(qt_application, lambda: not page._directory_loading)
    select(page, "file-00009.txt")
    page._header_clicked(page.SIZE_COL)
    page._header_clicked(page.NAME_COL)
    page._header_clicked(page.NAME_COL)
    page.search_field.setText("00009")
    drain(qt_application, lambda: not page._directory_loading)
    assert selected(page) == {"file-00009.txt"}
    assert visible(page) == {"..", "file-00009.txt"}
    assert page._file_name_at(0) == "file-02047.txt"
    page._header_clicked(page.MODIFIED_COL)
    respond(page, listing(3, "new"), path="/new")
    drain(qt_application, lambda: not page._directory_loading)
    assert page.current_path == "/new"
    assert not selected(page)
    assert visible(page) == {"..", "new-00000.txt", "new-00001.txt", "new-00002.txt"}


@pytest.mark.parametrize("action", ["replace", "restart", "close", "invalid", "error"])
def test_background_order_is_scoped_to_current_snapshot(
    page, qt_application, monkeypatch, caplog, action,
):
    """真实后台线程延迟交付时，失效行号不能写入新目录，错误排列须回到原排序。"""
    entered, release = Event(), Event()
    thread_ids = []

    def order(rows, column, descending):
        assert column == "size"
        thread_ids.append(get_ident())
        if action == "restart" and len(thread_ids) == 2:
            assert descending
            return rows.permuted(list(range(len(rows))))
        entered.set()
        release.wait(10)
        if action == "error":
            raise RuntimeError("synthetic order failure")
        if action == "invalid":
            return rows.permuted([0] * len(rows))
        return rows.permuted(list(reversed(range(len(rows)))))

    monkeypatch.setattr(DirectoryRows, "ordered", order)
    respond(page, listing(4096))
    drain(qt_application, page._can_use_directory_snapshot)
    select(page, "file-00004.txt")
    page._header_clicked(page.SIZE_COL)
    try:
        wait_until(qt_application, entered.is_set)
        assert len(thread_ids) == 1 and thread_ids[0] != get_ident()
        assert not page._can_use_directory_snapshot()
        if action == "replace":
            respond(page, listing(3, "new"), path="/new")
            # 新目录按原先已提交的表头交付，不等待旧排序线程。
            drain(qt_application, page._can_use_directory_snapshot)
            assert page.current_path == "/new"
        elif action == "restart":
            page._header_clicked(page.SIZE_COL)
            wait_until(qt_application, page._can_use_directory_snapshot)
            assert len(thread_ids) == 2 and not release.is_set()
        elif action == "close":
            assert not page.request_dispose("test")
        else:
            page.search_field.setText("00004")
    finally:
        release.set()
    wait_until(qt_application, lambda: not page._transfers.is_running())
    if action == "close":
        wait_until(qt_application, lambda: page._disposed)
        return
    wait_until(qt_application, page._can_use_directory_snapshot)
    if action in ("invalid", "error"):
        assert page._file_name_at(1) == "file-00000.txt"
        assert visible(page) == {"..", "file-00004.txt"} and selected(page) == {"file-00004.txt"}
        assert "保留原快照" in caplog.text and "synthetic order failure" not in caplog.text
        assert page.table.horizontalHeader().sortIndicatorSection() == -1
        assert page.status_bar.toolTip() == tr("Directory loading failed")
    elif action == "restart":
        assert page._file_name_at(0) == ".." and selected(page) == {"file-00004.txt"}
        assert page._sort_order == Qt.SortOrder.DescendingOrder
    else:
        assert page.table.rowCount() == 4 and page._file_name_at(1) == "new-00000.txt"


def test_sort_start_failure_releases_worker_and_uses_snapshot(page, qt_application, monkeypatch):
    from gui.workers.file_explorer import DirectoryOrderWorker

    start = Mock(side_effect=RuntimeError("synthetic thread start failure"))
    monkeypatch.setattr(DirectoryOrderWorker, "start", start)
    respond(page, listing(4096))
    drain(qt_application, page._can_use_directory_snapshot)
    page._header_clicked(page.MODIFIED_COL)
    drain(qt_application, page._can_use_directory_snapshot)
    start.assert_called_once()
    assert page._file_name_at(1) == "file-00000.txt"
    assert not any(isinstance(worker, DirectoryOrderWorker) for worker in page._workers)


def test_sort_start_exception_after_dispatch_waits_for_worker(page, qt_application, monkeypatch):
    from gui.workers.file_explorer import DirectoryOrderWorker

    starts = []
    running = [True]

    def start(worker):
        starts.append(worker)
        worker.isRunning = lambda: running[0]
        raise RuntimeError("synthetic error after launch")

    monkeypatch.setattr(DirectoryOrderWorker, "start", start)
    respond(page, listing(4096))
    drain(qt_application, page._can_use_directory_snapshot)
    try:
        page._header_clicked(page.MODIFIED_COL)
        wait_until(qt_application, lambda: bool(starts))
        assert page._list_controller._order_worker is starts[0]
        assert not page._can_use_directory_snapshot()
    finally:
        running[0] = False
        starts[0].finished.emit()
    wait_until(qt_application, page._can_use_directory_snapshot)
    assert len(starts) == 1 and starts[0] not in page._workers
    assert page._file_name_at(1) == "file-00000.txt"


def test_large_population_yields_and_commits_latest_filter_and_selection(page, qt_application):
    page._on_ls_result(listing(3), False)
    select(page, "file-00001.txt", "file-00002.txt")
    page.table.sortByColumn(page.NAME_COL, Qt.SortOrder.DescendingOrder)
    heartbeats = []
    QTimer.singleShot(0, lambda: heartbeats.append(page._directory_loading))

    respond(page, listing(2048))

    assert page._directory_loading
    assert not page.table.isEnabled()
    page.search_field.setText("00001")
    page.search_field.setText("00002")
    drain(qt_application, lambda: not page._directory_loading)
    assert heartbeats == [True]
    assert visible(page) == {"..", "file-00002.txt"}
    assert selected(page) == {"file-00001.txt", "file-00002.txt"}
    assert page._file_name_at(page.table.currentRow()) == "file-00002.txt"
    assert page.table.currentColumn() == page.SIZE_COL
    assert page.table.rowCount() == 2049
    assert page.table.isEnabled()


def test_new_navigation_discards_partial_rows_and_only_commits_latest_path(page, qt_application):
    original = page.current_path
    page._on_ls_result(listing(2, "old"), False)
    respond(page, listing(2048, "stale"), path="/stale")
    assert page._directory_loading
    assert page.current_path == original and page.history == []

    respond(page, listing(2, "new"), path="/latest")
    drain(qt_application, lambda: not page._directory_loading)
    for _ in range(4):
        qt_application.processEvents()

    assert page.current_path == "/latest"
    assert page.history == [original]
    assert visible(page) == {"..", "new-00000.txt", "new-00001.txt"}
    assert selected(page) == set()


def test_failed_replacement_restores_large_committed_snapshot_in_batches(page, qt_application):
    respond(page, listing(2048, "old"))
    drain(qt_application, lambda: not page._directory_loading)
    select(page, "old-00007.txt")
    respond(page, listing(2048, "partial"), path="/partial")
    assert page._directory_loading
    page._refresh(requested_path="/denied", navigation_action="push")
    request_id, path = page._active_refresh

    page._on_ls_result("denied", True, request_id=request_id, requested_path=path)

    assert page._directory_loading
    assert not page._can_use_directory_snapshot()
    drain(qt_application, lambda: not page._directory_loading)
    assert page.current_path == "/storage/emulated/0"
    assert page.history == []
    assert page.table.rowCount() == 2049
    assert selected(page) == {"old-00007.txt"}
    assert "denied" in page.status_bar.toolTip()
    assert all(name == ".." or name.startswith("old-") for name in visible(page))


@pytest.mark.parametrize("change", ["offline", "deselect", "close"])
def test_context_loss_cancels_partial_rows_without_exposing_them(page, qt_application, change):
    page._on_ls_result(listing(2, "old"), False)
    select(page, "old-00001.txt")
    page.path_field.setText("/partial")
    respond(page, listing(2048, "partial"), path="/partial")
    assert page._directory_loading
    if change == "offline":
        page.set_device_connected(False)
    elif change == "deselect":
        page.set_device_selected(False)
    else:
        page.request_dispose("test")
    for _ in range(50):
        qt_application.processEvents()
    assert page.current_path == "/storage/emulated/0"
    assert page.history == [] and page._active_refresh is None
    assert not page._can_use_directory_snapshot()
    if change != "close":
        assert page.path_field.text() == page.current_path
        assert visible(page) == {"..", "old-00000.txt", "old-00001.txt"}
        assert selected(page) == {"old-00001.txt"}
        assert page.table.isEnabled()


def test_inactive_page_pauses_population_and_resumes_same_request(page, qt_application):
    respond(page, listing(2048))
    assert page._directory_loading
    page.deactivate()
    pending = page.table.entries
    pages = tuple(pending._pages)
    for _ in range(50):
        qt_application.processEvents()
    assert page.table.entries is pending and tuple(pending._pages) == pages
    assert not page._can_use_directory_snapshot()
    assert page._directory_loading
    page.activate()
    drain(qt_application, lambda: not page._directory_loading)
    assert page.table.rowCount() == 2049


def test_shrinking_rows_releases_paint_on_pause_replace_and_close(page, qt_application):
    table = page.table
    respond(page, listing(6200))
    drain(qt_application, lambda: not page._directory_loading)
    respond(page, listing(6), path="/small")
    assert page._directory_loading and table.rowCount() == 6201
    assert table.updatesEnabled()
    page.deactivate()
    assert table.updatesEnabled() and table.viewport().updatesEnabled()
    old_count = table.rowCount()
    page.resize(720, 520)
    qt_application.processEvents()
    assert table.rowCount() == old_count
    page.activate()
    respond(page, listing(1600, "latest"), path="/latest")
    drain(qt_application, lambda: not page._directory_loading)
    assert table.updatesEnabled() and table.viewport().updatesEnabled()
    assert page.current_path == "/latest"
    assert page._file_name_at(1) == "latest-00000.txt"
    respond(page, listing(3), path="/cancel")
    assert table.updatesEnabled() and table.rowCount() == 1601
    page.request_dispose("test")
    assert table.updatesEnabled() and table.viewport().updatesEnabled()


def test_shrinking_rows_restores_only_own_paint_lock(page, qt_application, monkeypatch):
    table = page.table
    respond(page, listing(4096))
    drain(qt_application, lambda: not page._directory_loading)
    old_rows = table.entries
    original = table.directory_model.replace
    with monkeypatch.context() as patch:
        fail = Mock(side_effect=ValueError("synthetic shrink failure"))
        patch.setattr(table.directory_model, "replace", fail)
        work = page._list_controller._populate(
            listing(3), "/small", None, restoring=False, reordering=False,
        )
        next(work)
        with pytest.raises(ValueError, match="synthetic shrink failure"):
            next(work)
        fail.assert_called_once()
    assert table.entries is old_rows and table.directory_model.replace == original
    assert table.updatesEnabled() and table.viewport().updatesEnabled()
    table.setUpdatesEnabled(False)
    try:
        respond(page, listing(8))
        drain(qt_application, lambda: not page._directory_loading)
        assert not table.updatesEnabled()
    finally:
        table.setUpdatesEnabled(True)


@pytest.mark.parametrize("descending", [False, True])
def test_type_order_groups_are_stable_and_bounded(page, qt_application, descending):
    """类型数跨过旧分组上限时同样按原名稳定排列，始终保持有界页缓存。"""
    order = Qt.SortOrder.DescendingOrder if descending else Qt.SortOrder.AscendingOrder

    def check(rows):
        respond(page, DirectoryListing(rows[1:], {}))
        wait_until(qt_application, page._can_use_directory_snapshot)
        page.table.sortByColumn(page.TYPE_COL, order)
        wait_until(qt_application, page._can_use_directory_snapshot)
        expected = sorted(rows, key=lambda entry: entry.file_type, reverse=descending)
        assert page.table.entries == tuple(expected)
        assert len(page.table.entries._pages) <= 3

    kinds = ["Folder", "Link", "APk", "APK", "é", "e\u0301", ""]
    kinds.extend(str(i) for i in range(256 - len(kinds)))
    rows = [FileEntry("..", "Folder", "-", "-", 0, True)]
    for index in range(9000):
        kind = kinds[index % len(kinds)]
        rows.append(FileEntry(
            f"row-{9000 - index}", kind, "-", "-", 0, kind == "Folder", kind == "Link",
        ))
    check(tuple(rows))
    rows.append(FileEntry("last", "NEW", "-", "-", 0, False))
    check(tuple(rows))


def test_reordered_type_filter_keeps_original_copy_target(page, qt_application):
    respond(page, listing(4500), path="/mixed")
    drain(qt_application, page._can_use_directory_snapshot)
    select(page, "file-00002.txt", "file-00009.txt")
    page.table.sortByColumn(page.NAME_COL, Qt.SortOrder.DescendingOrder)
    drain(qt_application, page._can_use_directory_snapshot)
    page.table.sortByColumn(page.TYPE_COL, Qt.SortOrder.DescendingOrder)
    drain(qt_application, page._can_use_directory_snapshot)
    assert selected(page) == {"file-00002.txt", "file-00009.txt"}
    page._copy_items(True)
    assert page.clipboard == ["/mixed/file-00009.txt", "/mixed/file-00002.txt"]
    page._filter("00002")
    drain(qt_application, page._can_use_directory_snapshot)
    page._copy_items(True)
    assert page.clipboard == ["/mixed/file-00002.txt"]


@pytest.mark.parametrize("descending", [False, True])
def test_ordered_name_runs_skip_merge_only_at_strict_boundaries(page, monkeypatch, descending):
    from PySide6.QtWidgets import QTableWidgetItem

    from gui.features.file_explorer import name_order as directory

    def ordered(entries):
        work = directory.sorted_names([entry.name for entry in entries], descending)
        with pytest.raises(StopIteration) as result:
            while True:
                next(work)
        return tuple(entries[i] for i in result.value.value)

    merge = Mock(wraps=directory.heapq.merge)
    monkeypatch.setattr(directory.heapq, "merge", merge)
    rows = list(listing(1300).entries)
    if descending:
        rows.reverse()
    assert ordered(rows) == tuple(rows)
    merge.assert_not_called()
    rows[512] = FileEntry(rows[511].name, "TXT", "2 KB", "-", 2048, False)
    assert ordered(rows) == tuple(rows)
    merge.assert_called_once()
    rows[0], rows[-1] = rows[-1], rows[0]
    expected = sorted(rows, key=lambda row: QTableWidgetItem(row.name), reverse=descending)
    assert ordered(rows) == tuple(expected)
    assert merge.call_count == 2
    # 同一个重音字符的两种原始编码仍是两个远端路径。按平台自身 Qt 比较规则保序。
    rows[0], rows[-1] = rows[-1], rows[0]
    prefix = rows[511].name
    for i, suffix in enumerate(("é", "e\u0301"), 511):
        rows[i] = FileEntry(prefix + suffix, "TXT", "2 KB", "-", i, False)
    expected = sorted(rows, key=lambda row: QTableWidgetItem(row.name), reverse=descending)
    assert ordered(rows) == tuple(expected)


def _ordered_names(page, rows, descending):
    order = Qt.SortOrder.DescendingOrder if descending else Qt.SortOrder.AscendingOrder
    with pytest.raises(StopIteration) as result:
        work = page._list_controller._sorted_entries(
            DirectoryRows.from_entries(rows), page.NAME_COL, order,
        )
        while True:
            next(work)
    return result.value.value


@pytest.mark.parametrize("descending", [False, True])
@pytest.mark.parametrize("wrong_hint", [False, True])
def test_equal_qt_names_across_runs_keep_each_original_path(
    page, descending, wrong_hint, monkeypatch,
):
    """预排可能混淆名称。即便错误分组，也要与本机表格的稳定顺序逐行一致。"""
    from PySide6.QtCore import QLocale
    from PySide6.QtWidgets import QTableWidgetItem

    from gui.features.file_explorer import name_order

    rows = list(listing(4096 if wrong_hint else 2049).entries)
    if wrong_hint:
        rows = [rows[(i * 2017) % len(rows)] for i in range(len(rows))]
        collator = Mock()
        collator.locale.return_value = QLocale("en_US")
        collator.sortKey.side_effect = lambda name: name[-5:]
        monkeypatch.setattr(name_order, "QCollator", lambda: collator)
    for i, name in zip((0, 511, 512, 1024, 2048), (
        "a", "\ufeffa", "a\u200b", "a\u200d", "a\u00ad",
    ), strict=True):
        rows[i] = FileEntry(name, "TXT", "1 KB", "-", i, False)
    expected = sorted(rows, key=lambda row: QTableWidgetItem(row.name), reverse=descending)
    assert _ordered_names(page, rows, descending) == tuple(expected)
    if wrong_hint:
        collator.sortKey.assert_called()


@pytest.mark.parametrize("descending", [False, True])
def test_partial_name_order_coalesces_nonoverlapping_runs(page, descending, monkeypatch):
    """文件夹与文件各自按名称排列。只需归并两个范围，另一方向也应复用已有顺序。"""
    from gui.features.file_explorer import name_order

    merge = Mock(wraps=name_order.heapq.merge)
    monkeypatch.setattr(name_order.heapq, "merge", merge)
    rows = listing(4096).entries
    grouped = rows[::2] + rows[1::2]
    expected = rows[::-1] if descending else rows
    assert _ordered_names(page, grouped, descending) == expected
    merge.assert_called_once()
    assert len(merge.call_args.args) == 2
    # 第三段虽在第二段之前，却落在整组中间，不能直接插到第一段之前。
    folded = rows[:512] + rows[-512:] + rows[512:-512]
    assert _ordered_names(page, folded, descending) == expected


@pytest.mark.parametrize("mode", ["C", "error", "replace"])
def test_name_hint_cannot_publish_partial_order(page, qt_application, monkeypatch, mode):
    """无区域排序键、候选归并到一半失败或暂停切换，都不发布半份顺序。"""
    from PySide6.QtCore import QLocale

    from gui.features.file_explorer import name_order

    ordered = listing(4096).entries
    rows = tuple(ordered[(i * 2017) % len(ordered)] for i in range(len(ordered)))
    calls = 0

    def key(name):
        nonlocal calls
        calls += 1
        if mode == "error" and calls == len(rows) + 600:
            raise RuntimeError("模拟归并时排序键不可用")
        return name

    collator = SimpleNamespace(locale=lambda: QLocale("C" if mode == "C" else "en_US"), sortKey=key)
    monkeypatch.setattr(name_order, "QCollator", lambda: collator)
    if mode != "replace":
        assert _ordered_names(page, rows, False) == ordered
        assert calls == (0 if mode == "C" else len(rows) + 600)
        return

    respond(page, DirectoryListing(rows, {}))
    drain(qt_application, page._can_use_directory_snapshot)
    page._header_clicked(page.NAME_COL)
    drain(qt_application, lambda: calls > len(rows) + 512)
    page.deactivate()
    checkpoint = calls
    qt_application.processEvents()
    assert calls == checkpoint and not page._can_use_directory_snapshot()
    respond(page, listing(3, "new"), path="/new")
    page.activate()
    drain(qt_application, page._can_use_directory_snapshot)
    assert calls == checkpoint and page.current_path == "/new"
    assert visible(page) == {"..", "new-00000.txt", "new-00001.txt", "new-00002.txt"}


def test_filter_releases_header_before_yield_interruption_and_error(
    page, qt_application, monkeypatch,
):
    respond(page, listing(2048))
    drain(qt_application, page._can_use_directory_snapshot)
    table = page.table
    header = table.verticalHeader()
    change = table.setRowHidden
    states = set()

    def record(row, hidden):
        states.add((header.updatesEnabled(), table.viewport().updatesEnabled()))
        change(row, hidden)

    monkeypatch.setattr(table, "setRowHidden", record)
    page.search_field.setText("00009")
    assert states == {(False, True)}
    assert header.updatesEnabled() and not page._can_use_directory_snapshot()
    page.deactivate()
    assert header.updatesEnabled()
    page.search_field.setText("00010")
    page.activate()
    drain(qt_application, page._can_use_directory_snapshot)
    assert header.updatesEnabled() and visible(page) == {"..", "file-00010.txt"}

    controller = page._list_controller
    monkeypatch.setattr(table, "setRowHidden", Mock(side_effect=RuntimeError("synthetic")))
    for enabled in (False, True):
        header.setUpdatesEnabled(enabled)
        with pytest.raises(RuntimeError, match="synthetic"):
            controller._filter("")
        assert header.updatesEnabled() is enabled and table.viewport().updatesEnabled()


def test_repeat_search_keeps_current_scan_and_ready_actions(page, qt_application):
    respond(page, listing(2048))
    drain(qt_application, page._can_use_directory_snapshot)
    select(page, "file-00007.txt")
    page.search_field.setText(" FILE-00007 ")
    revision = page._list_controller.revision
    assert not page.pull_action.isEnabled()
    page.search_field.search()
    assert page._list_controller.revision == revision
    drain(qt_application, page._can_use_directory_snapshot)
    page.search_field.search()
    assert page.pull_action.isEnabled()
    assert visible(page) == {"..", "file-00007.txt"}
    assert selected(page) == {"file-00007.txt"}


def test_narrow_file_search_reuses_only_complete_results_in_the_same_order(page, qt_application):
    respond(page, listing(4096))
    drain(qt_application, page._can_use_directory_snapshot)
    select(page, "file-00017.txt", "file-00019.txt")
    field = page.search_field
    field.setText(" FILE-0001 ")
    drain(qt_application, page._can_use_directory_snapshot)
    assert len(visible(page)) == 11
    field.setText("file-00017")
    assert page._can_use_directory_snapshot() and page.pull_action.isEnabled()
    assert visible(page) == {"..", "file-00017.txt"}
    page._copy_items(False)
    assert page.clipboard == [f"{page.current_path}/file-00017.txt"]

    field.setText("file-0001")
    assert not page._can_use_directory_snapshot()
    drain(qt_application, page._can_use_directory_snapshot)
    assert len(visible(page)) == 11
    page._header_clicked(page.NAME_COL)
    field.setText("file-00019")
    drain(qt_application, page._can_use_directory_snapshot)
    assert visible(page) == {"..", "file-00019.txt"}
    page._copy_items(False)
    assert page.clipboard == [f"{page.current_path}/file-00019.txt"]


def test_filter_rechecks_visibility_between_slices_and_after_external_swaps(
    page, qt_application, monkeypatch,
):
    respond(page, listing(4096), path="/folder")
    drain(qt_application, page._can_use_directory_snapshot)
    page.search_field.setText("04095")
    assert not page._can_use_directory_snapshot()
    page.table.setRowHidden(4096, True)
    drain(qt_application, page._can_use_directory_snapshot)
    assert visible(page) == {"..", "file-04095.txt"}

    page.table.setRowHidden(4096, True)
    page.table.setRowHidden(1, False)
    page.search_field.setText("04095.txt")
    drain(qt_application, page._can_use_directory_snapshot)
    assert visible(page) == {"..", "file-04095.txt"}

    page.search_field.setText("file-000")
    drain(qt_application, page._can_use_directory_snapshot)
    with monkeypatch.context() as clock:
        clock.setattr("gui.features.file_explorer.list.perf_counter", Mock(side_effect=[0, 1]))
        page.search_field.setText("file-00019")
    assert not page._can_use_directory_snapshot()
    page.table.setRowHidden(4096, False)
    drain(qt_application, page._can_use_directory_snapshot)
    assert visible(page) == {"..", "file-00019.txt"}


def test_large_filter_yields_and_latest_query_wins_after_sort(page, qt_application):
    respond(page, listing(2048))
    drain(qt_application, lambda: not page._directory_loading)
    select(page, "file-00007.txt")
    page.search_field.setText("00001")
    assert len(visible(page)) > 2
    page._header_clicked(page.NAME_COL)
    page.search_field.setText("00007")
    drain(qt_application, lambda: visible(page) == {"..", "file-00007.txt"})
    assert selected(page) == {"file-00007.txt"}


def test_filter_blocks_partial_selection_then_uses_only_visible_files(
    page, qt_application, monkeypatch, tmp_path,
):
    respond(page, listing(2048))
    drain(qt_application, lambda: not page._directory_loading)
    select(page, "file-00002.txt", "file-02047.txt")
    page.clipboard = ["/keep.txt"]
    queued = []
    monkeypatch.setattr(page._ops_controller, "_enqueue_batch", lambda *args: queued.append(args))
    monkeypatch.setattr(page._ops_controller, "_global_save_dir", lambda: "")
    picker = Mock(return_value=str(tmp_path))
    monkeypatch.setattr("gui.features.file_explorer.ops.QFileDialog.getExistingDirectory", picker)
    create_menu = Mock()
    monkeypatch.setattr(page, "_create_context_menu", create_menu)

    page.search_field.setText("02047")
    page.search_field.setText("00002")
    assert len(visible(page)) > 2
    page._delete_selected()
    page._pull_selected()
    page._copy_items(False)
    page._context_menu(page.table.visualRect(page.table.model().index(3, page.NAME_COL)).center())
    assert not queued and page.clipboard == ["/keep.txt"]
    picker.assert_not_called()
    create_menu.assert_not_called()
    assert not page.delete_action.isEnabled() and not page.pull_action.isEnabled()
    assert page.table.isEnabled() and page.refresh_action.isEnabled()
    assert page.search_field.isEnabled()

    page._header_clicked(page.NAME_COL)
    page._header_clicked(page.NAME_COL)
    drain(qt_application, lambda: page.delete_action.isEnabled())
    assert visible(page) == {"..", "file-00002.txt"}
    assert selected(page) == {"file-00002.txt", "file-02047.txt"}
    page.delete_action.trigger()
    page.pull_action.trigger()
    page._copy_items(True)
    origin = page.current_path
    path = f"{origin}/file-00002.txt"
    assert queued == [
        ("delete", [("file-00002.txt", path, "")], origin),
        ("pull", [("file-00002.txt", path, str(tmp_path / "file-00002.txt"))], origin),
    ]
    assert page.clipboard == [path]


def test_pending_navigation_rejects_old_selection_until_failure_restores_cache(
    page, qt_application, monkeypatch,
):
    respond(page, listing(2048))
    drain(qt_application, lambda: not page._directory_loading)
    select(page, "file-00002.txt")
    queued = []
    monkeypatch.setattr(page._ops_controller, "_enqueue_batch", lambda *args: queued.append(args))
    page._navigate("/other")
    request_id, path = page._active_refresh
    page._delete_selected()
    page._copy_items(True)
    assert not queued and not page.clipboard
    page._on_ls_result("denied", True, request_id=request_id, requested_path=path)
    drain(qt_application, lambda: page.delete_action.isEnabled())
    page._delete_selected()
    assert queued == [
        ("delete", [("file-00002.txt", f"{page.current_path}/file-00002.txt", "")],
         page.current_path)
    ]


@pytest.mark.parametrize("count", [12, 128, 129, 2048])
def test_sort_and_clear_filter_keep_highlight_on_actual_operation_target(
    page, qt_application, count,
):
    respond(page, listing(count))
    drain(qt_application, lambda: not page._directory_loading)
    table = page.table
    table.setCurrentCell(4, page.NAME_COL)
    name = page._file_name_at(4)
    page.search_field.setText("00001")
    drain(qt_application, lambda: page._can_use_directory_snapshot())
    page._header_clicked(page.NAME_COL)
    page._header_clicked(page.NAME_COL)
    page._apply_theme()
    drain(qt_application, lambda: page._can_use_directory_snapshot())
    page.search_field.clear()
    drain(qt_application, lambda: page._can_use_directory_snapshot())
    page._copy_items(True)
    assert page.clipboard == [f"{page.current_path}/{name}"]
    assert page._file_name_at(table.currentRow()) == name
    assert table.itemDelegate().selectedRows == {table.currentRow()}


def test_large_highlight_uses_visible_ranges_without_materializing_cells(
    page, qt_application, monkeypatch,
):
    respond(page, listing(2048))
    drain(qt_application, page._can_use_directory_snapshot)
    table = page.table
    delegate = table.itemDelegate()
    table.selectAll()
    table.setRowHidden(2, True)
    delegate.setPressedRow(2)
    monkeypatch.setattr(table, "selectedIndexes", Mock(side_effect=AssertionError("all cells")))
    table.updateSelectedRows()
    assert delegate.selectedRows == set(range(table.rowCount())) - {2}
    assert delegate.pressedRow == 2 and table.selectionModel().isRowSelected(2)
    table.setRowHidden(2, False)
    table.updateSelectedRows()
    assert delegate.pressedRow == -1 and 2 in delegate.selectedRows
    table.setSelectionMode(table.SelectionMode.NoSelection)
    delegate.setPressedRow(1)
    table.updateSelectedRows()
    assert delegate.pressedRow == 1


def test_whole_directory_selection_stays_contiguous_across_repeated_sort(
    page, qt_application,
):
    respond(page, listing(2048))
    drain(qt_application, lambda: not page._directory_loading)
    page.table.selectAll()
    for col in (page.SIZE_COL, page.NAME_COL):
        page._header_clicked(col)
        drain(qt_application, lambda: page._can_use_directory_snapshot())
        assert selected(page) == visible(page)
        # 逐行分片会令 Qt 下次查询 selectedRows() 退化成平方级别的逐区间匹配。
        assert len(page.table.selectionModel().selection()) == 1


@pytest.mark.parametrize("change", [
    "none", "refresh", "navigate", "filter", "filter-visible", "sort", "root", "selection",
])
def test_context_menu_uses_only_the_original_visible_file(
    page, qt_application, monkeypatch, change,
):
    page.resize(960, 640)
    page.show()
    respond(page, listing(2048))
    drain(qt_application, lambda: not page._directory_loading)
    queued = []
    menu = page._create_context_menu()
    monkeypatch.setattr(page, "_create_context_menu", lambda: menu)
    monkeypatch.setattr(menu, "exec", Mock())
    monkeypatch.setattr(page._ops_controller, "_enqueue_batch", lambda *args: queued.append(args))
    page.table.setCurrentCell(2, page.NAME_COL)
    page._context_menu(page.table.visualRect(page.table.model().index(1, page.NAME_COL)).center())
    origin = page.current_path
    if change == "navigate":
        respond(page, listing(2048), path="/other")
    elif change == "refresh":
        respond(page, listing(2048))
    elif change == "sort":
        page.table.sortByColumn(page.NAME_COL, Qt.SortOrder.DescendingOrder)
    elif change == "filter":
        page.search_field.setText("02047")
    elif change == "filter-visible":
        page.search_field.setText("00000")
    elif change == "root":
        page.root_cb.setChecked(True)
    elif change == "selection":
        page.table.setCurrentCell(2, page.NAME_COL)
    drain(qt_application, lambda: page._can_use_directory_snapshot())
    actions = {action.text(): action for action in menu.actions()}
    actions[tr("Copy")].trigger()
    actions[tr("Delete")].trigger()
    if change == "none":
        path = f"{origin}/file-00000.txt"
        assert page.clipboard == [path]
        assert queued == [("delete", [("file-00000.txt", path, "")], origin)]
    else:
        assert not queued and not page.clipboard


@pytest.mark.parametrize("change", ["refresh", "navigate", "filter", "root"])
def test_context_menu_rechecks_directory_before_both_commands(
    page, qt_application, monkeypatch, change,
):
    respond(page, listing(2048))
    drain(qt_application, lambda: not page._directory_loading)
    menu = page._create_context_menu()
    monkeypatch.setattr(page, "_create_context_menu", lambda: menu)
    monkeypatch.setattr(menu, "exec", Mock())
    pull, view = Mock(), Mock()
    monkeypatch.setattr(page, "_pull_file", pull)
    monkeypatch.setattr(page, "_view_file", view)
    page.table.setCurrentCell(3, page.NAME_COL)
    page._context_menu(page.table.visualRect(page.table.currentIndex()).center())
    actions = [a for a in menu.actions() if a.text() in (tr("View"), tr("Pull"))]
    assert len(actions) == 2
    assert {a.text() for a in actions} == {tr("View"), tr("Pull")}
    if change == "filter":
        page.search_field.setText("00002")
    elif change == "root":
        page.root_cb.setChecked(True)
    else:
        respond(page, listing(2048), path="/other" if change == "navigate" else None)
    drain(qt_application, lambda: page._can_use_directory_snapshot())
    for action in actions:
        action.trigger()
    pull.assert_not_called()
    view.assert_not_called()


@pytest.mark.parametrize("action,args", [
    ("_mkdir", ()), ("_touch", ()), ("_rename_item", ("file-00002.txt",)),
])
def test_file_prompt_cannot_retarget_a_new_directory(page, monkeypatch, action, args):
    respond(page, listing(6))

    def change_directory(*_args, **_kwargs):
        respond(page, listing(6), path="/other")
        return "new-name.txt", True

    monkeypatch.setattr(
        "gui.features.file_explorer.ops.FluentInputDialog.getText", change_directory,
    )
    command = Mock(return_value=None)
    monkeypatch.setattr(page, "_run_adb", command)
    getattr(page, action)(*args)
    assert page.current_path == "/other"
    command.assert_not_called()


def test_filtered_cached_directory_skips_hidden_rows_on_keyboard_jumps(
    page, qt_application, monkeypatch,
):
    monkeypatch.setattr("gui.features.file_explorer.list.sys", Mock(platform="darwin"))
    page.resize(960, 640)
    page.show()
    directory = listing(2048)
    respond(page, directory, path="/")
    drain(qt_application, lambda: not page._directory_loading)
    page.set_device_selected(False)
    page.search_field.setText("001")
    matches = {entry.name for entry in directory.entries if "001" in entry.name}
    drain(qt_application, lambda: visible(page) == matches)
    table = page.table
    table.setCurrentCell(1, page.SIZE_COL)
    for key, expected in [
        (Qt.Key.Key_End, "file-02001.txt"), (Qt.Key.Key_Home, "file-00001.txt"),
        (Qt.Key.Key_Down, "file-02001.txt"), (Qt.Key.Key_Up, "file-00001.txt"),
    ]:
        QTest.keyClick(table, key, Qt.KeyboardModifier.ControlModifier)
        qt_application.processEvents()
        assert not table.isRowHidden(table.currentRow())
        assert page._file_name_at(table.currentRow()) == expected
        assert selected(page) == {expected}
        assert table.currentColumn() == page.SIZE_COL
        assert table.viewport().rect().intersects(table.visualRect(table.currentIndex()))
    assert table.isEnabled() and not page._can_use_directory_snapshot()


def test_partial_rows_cannot_be_used_for_device_actions_or_clipboard(page, monkeypatch):
    page.clipboard = ["/previous/kept.txt"]
    respond(page, listing(2048))
    assert page._directory_loading
    select(page, "file-00001.txt")
    assert not page._can_use_directory_snapshot()
    monkeypatch.setattr(
        "gui.features.file_explorer.ops.QFileDialog.getExistingDirectory",
        lambda *args: pytest.fail("partial snapshot opened download picker"),
    )
    page._copy_items(True)
    page._delete_selected()
    page._pull_selected()
    page._on_double_click(1, page.NAME_COL)
    assert page.clipboard == ["/previous/kept.txt"]
    assert not page._transfers.is_running()


def test_population_does_not_cancel_previously_accepted_transfer_queue(page):
    starts = []

    class Worker(QObject):
        finished = Signal()

        def __init__(self, name):
            super().__init__()
            self.name = name
            self.running = False

        def start(self):
            starts.append(self.name)
            self.running = True

        def isRunning(self):
            return self.running

        def abort(self):
            self.running = False

        def wait(self, timeout):
            return not self.running

    first, second = Worker("first"), Worker("second")
    page._transfers.enqueue(first)
    page._transfers.enqueue(second)
    assert starts == ["first"]
    respond(page, listing(2048))
    assert page._directory_loading

    first.running = False
    page._transfers.worker_finished(first)

    assert starts == ["first", "second"]
    second.running = False
    page._transfers.worker_finished(second)


@pytest.mark.parametrize("action,args", [
    ("_view_file", ("file-00001.txt",)),
    ("_pull_file", ("file-00001.txt",)),
    ("_push_file", ()),
    ("_mkdir", ()),
    ("_touch", ()),
    ("_rename_item", ("file-00001.txt",)),
    ("_show_chmod", ("file-00001.txt", False)),
    ("_install_apk", ("file-00001.apk",)),
    ("_exec_script", ("file-00001.sh",)),
    ("_show_props", ("file-00001.txt", False)),
])
def test_partial_snapshot_rejects_new_directory_entry_points(page, monkeypatch, action, args):
    respond(page, listing(2048))
    assert not page._can_use_directory_snapshot()
    monkeypatch.setattr(
        "gui.features.file_explorer.ops.FluentInputDialog.getText",
        lambda *args, **kwargs: pytest.fail("partial snapshot opened input dialog"),
    )
    for method in ("getOpenFileNames", "getSaveFileName"):
        monkeypatch.setattr(
            f"gui.features.file_explorer.ops.QFileDialog.{method}",
            lambda *args, **kwargs: pytest.fail("partial snapshot opened file picker"),
        )
    monkeypatch.setattr(
        page, "_run_adb", lambda *args, **kwargs: pytest.fail("partial snapshot started command"),
    )

    getattr(page, action)(*args)

    assert page._preview_request_id == 0
    assert not page._transfers.is_running()


def test_latest_filter_survives_device_loss_without_reloading(page, qt_application):
    respond(page, listing(2048))
    drain(qt_application, lambda: not page._directory_loading)
    page.search_field.setText("02047")
    assert len(visible(page)) > 2

    page.set_device_connected(False)

    drain(qt_application, lambda: visible(page) == {"..", "file-02047.txt"})
    assert page.table.isEnabled()


def test_same_directory_replacement_keeps_original_selection_across_partial_build(
    page, qt_application,
):
    page._on_ls_result(listing(3), False)
    select(page, "file-00001.txt")
    respond(page, listing(2048))
    assert page._directory_loading
    respond(page, listing(4))

    drain(qt_application, lambda: not page._directory_loading)

    assert selected(page) == {"file-00001.txt"}
    assert page._file_name_at(page.table.currentRow()) == "file-00001.txt"
    assert page.table.rowCount() == 5


def test_failed_refresh_finishes_interrupted_empty_query_on_cached_snapshot(page, qt_application):
    respond(page, listing(2048))
    drain(qt_application, lambda: not page._directory_loading)
    select(page, "file-00007.txt")
    page.search_field.setText("00007")
    drain(qt_application, lambda: visible(page) == {"..", "file-00007.txt"})
    page.search_field.clear()
    assert len(visible(page)) < 2049
    page._refresh()
    request_id, path = page._active_refresh

    page._on_ls_result("denied", True, request_id=request_id, requested_path=path)

    drain(qt_application, lambda: len(visible(page)) == 2049)
    assert page.search_field.text() == ""
    assert selected(page) == {"file-00007.txt"}
    assert "denied" in page.status_bar.toolTip()


def test_snapshot_model_reads_only_visible_pages_and_releases_old_view(page, qt_application):
    """按需取数和替换快照都不能展开整份文件对象。"""
    import weakref

    from PySide6.QtCore import QAbstractTableModel
    from qfluentwidgets import TableView

    assert isinstance(page.table, TableView)
    model = page.table.model()
    assert isinstance(model, QAbstractTableModel)
    respond(page, listing(4096))
    drain(qt_application, page._can_use_directory_snapshot)
    rows = page.table.entries
    assert isinstance(rows, DirectoryRows)
    assert len(rows._pages) <= 1
    first = QPersistentModelIndex(model.index(1, page.NAME_COL))
    for row in (1, 1800, 3500, 4096):
        assert model.index(row, page.NAME_COL).data() == f"file-{row - 1:05}.txt"
    assert len(rows._pages) == 3
    assert all(len(records) <= rows.PAGE_SIZE for records in rows._pages.values())
    previous = weakref.ref(rows)
    del rows
    respond(page, listing(8, "other"), path="/other")
    drain(qt_application, page._can_use_directory_snapshot)
    assert not first.isValid() and previous() is None
    assert page.table.model() is model


@pytest.mark.parametrize("broken", [[0, 1], [1, 1, 2], [0, 1, 3]])
def test_invalid_name_permutation_keeps_snapshot_header_and_target(page, monkeypatch, broken):
    def invalid(names, descending):
        assert names == ["..", "file-00001.txt", "file-00000.txt"]
        yield from ()
        return broken

    respond(page, listing(2))
    page.table.sortByColumn(page.NAME_COL, Qt.SortOrder.DescendingOrder)
    page.table.sortByColumn(page.SIZE_COL, Qt.SortOrder.AscendingOrder)
    select(page, "file-00001.txt")
    before = page.table.entries
    header = page.table.horizontalHeader()
    monkeypatch.setattr("gui.features.file_explorer.list.sorted_names", invalid)
    page.table.sortByColumn(page.NAME_COL, Qt.SortOrder.AscendingOrder)
    assert page._can_use_directory_snapshot()
    assert page.table.entries is before
    assert header.sortIndicatorSection() == page.SIZE_COL
    assert header.sortIndicatorOrder() == Qt.SortOrder.AscendingOrder
    assert selected(page) == {"file-00001.txt"}
    assert page.status_bar.toolTip()
    page._copy_items(False)
    assert page.clipboard == [f"{page.current_path}/file-00001.txt"]


def test_painting_header_after_select_all_does_not_walk_every_cell(
    page, qt_application, monkeypatch,
):
    page.show()
    respond(page, listing(2048))
    drain(qt_application, page._can_use_directory_snapshot)
    table = page.table
    model = table.model()
    count = 0
    row_count = type(model).rowCount

    def counting(self, *args):
        nonlocal count
        count += 1
        return row_count(self, *args)

    header = table.horizontalHeader().viewport()
    original = header.grab().toImage()
    table.selectAll()
    with monkeypatch.context() as patch:
        patch.setattr(type(model), "rowCount", counting)
        selected_header = header.grab().toImage()
    assert not original.isNull() and selected_header == original
    assert count < table.rowCount()
    assert list(table.visible_selected_rows()) == list(range(2049))
    page._copy_items(False)
    assert len(page.clipboard) == 2048
    assert page.clipboard[-1] == f"{page.current_path}/file-02047.txt"


def test_sort_failure_keeps_unsubmitted_path_and_blocks_old_selection(page, monkeypatch):
    def invalid(names, descending):
        yield from ()
        return [1, 1, 2]

    respond(page, listing(2), path="/current")
    select(page, "file-00001.txt")
    page.clipboard = ["/keep.txt"]
    queued = Mock()
    monkeypatch.setattr(page._ops_controller, "_enqueue_batch", queued)
    monkeypatch.setattr("gui.features.file_explorer.list.sorted_names", invalid)
    page.path_field.setText("/unsubmitted")
    page.table.sortByColumn(page.NAME_COL, Qt.SortOrder.AscendingOrder)
    assert page.status_bar.toolTip()
    assert page.current_path == "/current" and page.path_field.text() == "/unsubmitted"
    assert selected(page) == {"file-00001.txt"}
    assert not page._can_use_directory_snapshot()
    page._copy_items(False)
    page._delete_selected()
    assert page.clipboard == ["/keep.txt"]
    queued.assert_not_called()


@pytest.mark.parametrize("redirect", [False, True])
def test_header_click_keeps_keyboard_selection_without_stealing_search_focus(
    page, qt_application, redirect,
):
    from PySide6.QtCore import QPoint

    page.resize(960, 640)
    page.show()
    respond(page, listing(2048))
    drain(qt_application, page._can_use_directory_snapshot)
    table = page.table
    table.setFocus()
    qt_application.processEvents()
    assert table.hasFocus()

    def click(row, modifier=Qt.KeyboardModifier.NoModifier):
        point = table.visualRect(table.model().index(row, page.NAME_COL)).center()
        QTest.mouseClick(table.viewport(), Qt.MouseButton.LeftButton, modifier, point)

    click(1)
    click(3, Qt.KeyboardModifier.ShiftModifier)
    click(2, Qt.KeyboardModifier.ControlModifier)
    assert selected(page) == {"file-00000.txt", "file-00002.txt"}
    header = table.horizontalHeader()
    point = QPoint(header.sectionViewportPosition(page.NAME_COL) + 16, header.height() // 2)
    QTest.mouseClick(header.viewport(), Qt.MouseButton.LeftButton, pos=point)
    assert not page._can_use_directory_snapshot()
    if redirect:
        page.search_field.setFocus()
    drain(qt_application, page._can_use_directory_snapshot)
    assert selected(page) == {"file-00000.txt", "file-00002.txt"}
    assert page.search_field.hasFocus() if redirect else table.hasFocus()
    assert header.sortIndicatorSection() == page.NAME_COL
    assert header.sortIndicatorOrder() == Qt.SortOrder.AscendingOrder
    page._copy_items(True)
    assert page.clipboard == [
        f"{page.current_path}/file-00000.txt", f"{page.current_path}/file-00002.txt",
    ]
