"""提供文件浏览器页的导航、列表解析与渲染控制器。"""

import heapq
import posixpath
import sys
from collections.abc import Generator
from itertools import chain, islice
from time import perf_counter
from typing import cast as cast
from unicodedata import normalize

from PySide6.QtCore import (
    QItemSelection,
    QItemSelectionModel,
    QModelIndex,
    QSignalBlocker,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import QFontMetrics as QFontMetrics
from PySide6.QtGui import QIcon, QKeyEvent
from PySide6.QtWidgets import QTableWidgetItem
from PySide6.QtWidgets import QWidget as QWidget
from qfluentwidgets import TableItemDelegate, TableWidget

from core.log_service import LogService
from core.native_backend import native_backend
from gui.adapters.thread_lifecycle import start_checked
from gui.dialogs.lifecycle import QThreadGroupShutdownTask
from gui.i18n import tr
from gui.styles.fluent import init_view_item_style
from gui.styles.icon_loader import get_fluent_icon
from gui.workers.file_explorer import ADBWorker, DirectoryListWorker, DirectoryOrderWorker
from services import file_explorer as explorer_service

_DISPLAY = Qt.ItemDataRole.DisplayRole
_ICON = Qt.ItemDataRole.DecorationRole
_USER = Qt.ItemDataRole.UserRole
_ACCESSIBLE = Qt.ItemDataRole.AccessibleTextRole
_CELL_ROLES = frozenset((_DISPLAY, _ICON, _USER, _ACCESSIBLE))


def file_explorer_icon(name: str) -> QIcon:
    """使用 Qt 原生 SVG 引擎，由页面主题回调重新绑定颜色。

    文件页反复创建和释放表格及工具按钮时，Fluent 的 Python QIconEngine
    在 Windows 退出阶段可触发堆损坏；此边界交给 Qt 管理图标拷贝及释放。
    """
    return get_fluent_icon(name).icon()


class FileExplorerItemDelegate(TableItemDelegate):
    """按页面字号绘制并隐藏类型文字，保留 Qt 排序和 Fluent 行状态。"""

    def sync_selected_rows(self, table: "DirectoryTable") -> None:
        """按选区更新可见行高亮，不改变选择模型中被筛选隐藏的文件。"""
        self.selectedRows.clear()
        self.selectedRows.update(table.visible_selected_rows())
        if self.pressedRow in self.selectedRows:
            self.setPressedRow(-1)

    def initStyleOption(self, option, index):
        init_view_item_style(self, option, index)
        if index.column() == 0:
            # PySide6 的类型桩未列出此公开结构字段，实际 Qt 委托使用 text 绘制。
            setattr(option, "text", "")


class FileSizeItem(QTableWidgetItem):
    """大小显示保留单位，比较原始字节数；两种方向都保留父目录和目录在前。"""

    def __init__(self, text: str, size: int, group: int):
        super().__init__(text)
        self._size = size
        self._group = group

    def __lt__(self, other: QTableWidgetItem) -> bool:
        if not isinstance(other, FileSizeItem):
            return super().__lt__(other)
        if self._group != other._group:
            table = self.tableWidget()
            descending = (
                table is not None
                and table.horizontalHeader().sortIndicatorOrder() == Qt.SortOrder.DescendingOrder
            )
            return self._group > other._group if descending else self._group < other._group
        return self._size < other._size


class FileTypeItem(QTableWidgetItem):
    """类型列显示本地化文本，排序使用稳定的原始业务类型。"""

    def __init__(self, text: str, file_type: str):
        super().__init__(text)
        self._type_key = str(file_type)

    def __lt__(self, other: QTableWidgetItem) -> bool:
        if not isinstance(other, FileTypeItem):
            return super().__lt__(other)
        return self._type_key < other._type_key


class FileModifiedItem(QTableWidgetItem):
    """日期显示保留原文；无年份与不可解析项独立置后，不伪造准确时间。"""

    def __init__(self, text: str, group: int):
        super().__init__(text)
        self._group = group
        self._key = explorer_service.modified_sort_key(text)

    def __lt__(self, other: QTableWidgetItem) -> bool:
        if not isinstance(other, FileModifiedItem):
            return super().__lt__(other)
        left_group = self._group, self._key[0]
        right_group = other._group, other._key[0]
        if left_group != right_group:
            table = self.tableWidget()
            descending = (
                table is not None
                and table.horizontalHeader().sortIndicatorOrder() == Qt.SortOrder.DescendingOrder
            )
            return left_group > right_group if descending else left_group < right_group
        return self._key[1:] < other._key[1:]


class _DirectoryCell(QTableWidgetItem):
    """大目录行号固定，滚动、排序及主题切换时按当前快照读取单元格。"""

    def data(self, role):
        if role not in _CELL_ROLES:
            return None
        table = self.tableWidget()
        if not isinstance(table, DirectoryTable) or not 0 <= self.row() < len(table.entries):
            return None
        entry = table.entries[self.row()]
        col = self.column()
        if role == _USER:
            if col == 0:
                return entry.file_type
            if col == 1 and entry.name != "..":
                return entry
        elif role == _ICON:
            if col == 0:
                return table.icon_for(entry)
        elif col == 0:
            kind = entry.file_type
            return tr(kind) if kind in {"Folder", "File", "Link"} else kind
        elif role == _DISPLAY:
            return (entry.name, entry.size_text, entry.modified)[col - 1]
        return None


class DirectoryTable(TableWidget):
    """保留原生表格的选择、辅助功能和小目录行为；大目录只替换一次展示顺序。"""

    order_requested = Signal(int, Qt.SortOrder)
    BATCH_ROWS = 256

    def __init__(self, parent, icon_name):
        super().__init__(parent)
        # 一个批次最多四列。允许 Qt 判断区间是否在视口内，避免每批都触发全表重绘。
        self.setUpdateThreshold(self.BATCH_ROWS * 4)
        self.entries: tuple[explorer_service.FileEntry, ...] = ()
        self.allocated_rows = 0
        self._icon_name = icon_name
        self._icons: dict[str, QIcon] = {}

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802
        # Cocoa 的默认表格不响应 Command+方向键跳至首末行。保留当前列，沿用
        # Qt 原有选择和滚动逻辑，浏览缓存也不依赖设备的在线状态。
        if (sys.platform == "darwin" and self.rowCount()
                and event.modifiers() == Qt.KeyboardModifier.ControlModifier):
            if event.key() in (Qt.Key.Key_Up, Qt.Key.Key_Home, Qt.Key.Key_Down, Qt.Key.Key_End):
                start = event.key() in (Qt.Key.Key_Up, Qt.Key.Key_Home)
                # 筛选仅隐藏原始行。用表头的可见区间定位，避免逐行查找或落在隐藏项上。
                header = self.verticalHeader()
                edge = 0 if start else header.length() - 1
                row = header.logicalIndexAt(edge - header.offset())
                if row >= 0:
                    self.setCurrentCell(
                        row, max(0, self.currentColumn()),
                        QItemSelectionModel.SelectionFlag.ClearAndSelect
                        | QItemSelectionModel.SelectionFlag.Rows,
                    )
                event.accept()
                return
        super().keyPressEvent(event)

    def icon_for(self, entry: explorer_service.FileEntry) -> QIcon:
        """图标仅按当前主题和实际可见的图标种类缓存，不为每个文件各自创建。"""
        name = self._icon_name(entry.name, entry.file_type)
        if name not in self._icons:
            self._icons[name] = file_explorer_icon(name)
        return self._icons[name]

    def refresh_icons(self):
        self._icons.clear()
        self.viewport().update()

    def visible_selected_rows(self) -> range | list[int]:
        """按当前表格顺序返回可见行，整行全选避免把每列展开成 Qt 索引。"""
        hidden = self.verticalHeader().hiddenSectionCount()
        if (hidden * 2 > self.rowCount() or self.horizontalHeader().hiddenSectionCount()
                or self.selectionBehavior() != self.SelectionBehavior.SelectRows):
            return sorted({index.row() for index in self.selectedIndexes()})
        spans = self.selectedRanges()
        if not spans:
            return []
        if any(s.leftColumn() != 0 or s.rightColumn() != self.columnCount() - 1 for s in spans):
            return sorted({index.row() for index in self.selectedIndexes()})
        if len(spans) == 1:
            rows = range(spans[0].topRow(), spans[0].bottomRow() + 1)
        else:
            rows = sorted({row for s in spans for row in range(s.topRow(), s.bottomRow() + 1)})
        if hidden:
            return [row for row in rows if not self.isRowHidden(row)]
        return rows

    def updateSelectedRows(self) -> None:  # noqa: N802
        """大目录按行同步委托状态，避免全选时为四列分别创建索引。"""
        if self.selectionMode() == self.SelectionMode.NoSelection:
            return
        delegate = self.itemDelegate()
        if (not isinstance(delegate, FileExplorerItemDelegate) or not self.entries
                or self.horizontalHeader().hiddenSectionCount()):
            super().updateSelectedRows()
            return
        delegate.sync_selected_rows(self)
        self.viewport().update()

    def sortByColumn(self, column, order):
        """大目录禁用控件内部逐单元格比较，程序化排序也须经过目录提交边界。"""
        if self.entries:
            self.order_requested.emit(column, order)
        else:
            super().sortByColumn(column, order)
            self.updateSelectedRows()


class FileExplorerList:
    """组合进 FileExplorerPage 的列表控制器，通过 ``self._frame`` 访问页面。"""

    _FIRST_FILTER_ROWS = 512

    def __init__(self, frame):
        self._frame = frame
        self._link_requests: dict[tuple[int, str, bool], ADBWorker] = {}
        self._work: Generator[None, None, None] | None = None
        self._work_timer: QTimer | None = None
        self._order_worker: DirectoryOrderWorker | None = None
        self._paused = False
        self._suspended_updates = False
        self._uncommitted = False
        self._reordering = False
        self._committed_listing = explorer_service.DirectoryListing((), {})
        self._saved_selection: tuple[set[str], tuple[str, int] | None] = (set(), None)
        self._filter_text = ""
        self._filter_subset: tuple[str, list[int]] | None = None
        self._revision = 0

    @property
    def populating(self) -> bool:
        """目录读取、重排或筛选期间，可见行和选择都不能作为新的命令目标。"""
        return self._uncommitted or self._frame._directory_loading or self._work is not None

    @property
    def revision(self) -> int:
        """快照、排序和搜索的任一变化都会使已打开的行菜单失效。"""
        return self._revision

    @property
    def reordering(self) -> bool:
        """只重排行时目录未改变，已经提交的写入仍可请求刷新。"""
        return self._reordering

    def pause_population(self) -> None:
        """离开页面只暂停 GUI 构建，保留后台读取与原请求身份。"""
        self._paused = True
        if self._work_timer is not None:
            self._work_timer.stop()
        self._resume_table_updates()

    def _suspend_table_updates(self) -> None:
        """仅记录本次主动挂起的重绘，保留外层布局已有的暂停状态。"""
        if self._frame.table.updatesEnabled():
            self._frame.table.setUpdatesEnabled(False)
            self._suspended_updates = True

    def _resume_table_updates(self) -> None:
        if self._suspended_updates:
            self._suspended_updates = False
            self._frame.table.setUpdatesEnabled(True)

    def resume_population(self) -> None:
        """返回页面后继续未完成的构建或筛选，不重复读取设备。"""
        self._paused = False
        self._schedule_work()

    def _stop_work(self) -> None:
        self._reordering = False
        if self._order_worker is not None:
            self._order_worker.abort()
            self._order_worker = None
        if self._work_timer is not None:
            self._work_timer.stop()
        if self._work is not None:
            self._work.close()
            self._work = None

    def _schedule_work(self) -> None:
        if (self._work is None or self._paused or self._order_worker is not None
                or getattr(self._frame, "_closing", False)):
            return
        if self._work_timer is None:
            self._work_timer = QTimer(self._frame)
            self._work_timer.setSingleShot(True)
            self._work_timer.timeout.connect(self._continue_work)
        self._work_timer.start(0)

    def _continue_work(self) -> None:
        if (self._paused or self._work is None or self._order_worker is not None
                or getattr(self._frame, "_closing", False)):
            return
        populating = self._uncommitted
        try:
            next(self._work)
        except StopIteration:
            self._work = None
            # 排序会改变行号，筛选会改变可见选区。同步高亮后再开放文件命令。
            self._frame.table.updateSelectedRows()
            if populating:
                self._set_loading(False)
            else:
                self._frame._sync_directory_actions()
        self._schedule_work()

    def cancel_refresh(self, *, restore: bool = True) -> None:
        """撤销请求与后续 GUI 批次；失去操作资格后仅恢复已提交的缓存。"""
        self._stop_work()
        if restore and self._frame._pending_navigation is not None:
            self._frame.path_field.setText(self._frame.current_path)
        self._frame._active_refresh = None
        self._frame._pending_navigation = None
        worker = getattr(self._frame, "_active_refresh_worker", None)
        if worker is not None and QThreadGroupShutdownTask._running(worker):
            try:
                worker.abort()
            except RuntimeError:
                pass
        if restore and self._uncommitted:
            self._start_population(
                self._committed_listing, self._frame.current_path, None, restoring=True,
            )
        elif restore:
            self._set_loading(False)
            self._filter(self._frame.search_field.text())
        else:
            self._resume_table_updates()

    # ── ADB 辅助方法 ────────────────────────────────────────────────────

    def _root(self, cmd: str) -> str:
        return explorer_service.root_command(cmd, self._frame.root_cb.isChecked())

    def _safe_name(self, name: str) -> bool:
        return explorer_service.safe_name(name)

    def _dpath(self, *parts) -> str:
        return explorer_service.device_path(*parts)

    def _set_loading(self, loading: bool) -> None:
        callback = getattr(self._frame, "_set_directory_loading", None)
        if callable(callback):
            callback(loading)
        else:
            self._frame.table.setEnabled(not loading)

    # ── 路径导航 ────────────────────────────────────────────────────────

    def _navigate(self, path: str, push: bool = True):
        path = str(path or "")
        if not path or (path == self._frame.current_path and self._frame._active_refresh is None):
            return
        self._refresh(
            requested_path=path,
            navigation_action="push" if push else "replace",
        )

    def _go_back(self):
        if not self._frame.history:
            return
        self._refresh(
            requested_path=self._frame.history[-1],
            navigation_action="back",
        )

    def _go_forward(self):
        if not self._frame.forward_stack:
            return
        self._refresh(
            requested_path=self._frame.forward_stack[-1],
            navigation_action="forward",
        )

    def _go_parent(self):
        parent = posixpath.dirname(self._frame.current_path.rstrip("/")) or "/"
        if parent == self._frame.current_path:
            # 根目录没有上级；不要先写下“正在打开”再被 _navigate 直接返回。
            return
        self._frame.status_bar.setText(tr("Opening parent folder..."))
        self._navigate(parent)

    # ── 目录列表 ────────────────────────────────────────────────────────

    def _refresh(
        self,
        *,
        requested_path: str | None = None,
        navigation_action: str = "refresh",
    ):
        if self._frame._closing:
            return
        if not self._frame._can_operate():
            self._frame.status_bar.setText(tr("Select an online device before browsing files"))
            return
        requested_path = str(requested_path or self._frame.current_path)
        if not requested_path:
            return
        # 替换请求可以中断半成品；直到新结果或旧快照恢复完成都不开放命令准入。
        self._stop_work()
        self.cancel_link_requests()
        if navigation_action == "refresh":
            if requested_path != self._frame.current_path:
                # 兼容只传路径的刷新入口，成功时连同列表提交目标，不增加历史记录。
                navigation_action = "replace"
            self._frame._view_controller.invalidate_cache()
        self._frame._refresh_request_id += 1
        request_id = self._frame._refresh_request_id
        self._frame._active_refresh = (request_id, requested_path)
        if navigation_action != "refresh":
            close_preview = getattr(self._frame, "_close_preview", None)
            if callable(close_preview):
                close_preview()
        self._frame._pending_navigation = (
            (request_id, navigation_action, requested_path)
            if navigation_action != "refresh"
            else None
        )
        previous_worker = getattr(self._frame, "_active_refresh_worker", None)
        if previous_worker is not None and QThreadGroupShutdownTask._running(previous_worker):
            try:
                previous_worker.abort()
            except RuntimeError:
                pass
        self._frame.search_field.clear()
        self._frame.status_bar.setText(tr('Opening {value0}…').format(value0=requested_path))
        self._set_loading(True)
        if navigation_action == "refresh" and self._frame.path_field.text() != requested_path:
            # 先锁定快照再撤销路径草稿，避免 textChanged 在刷新期间短暂开放旧选区。
            self._frame.path_field.setText(requested_path)

        def deliver(output, error):
            self._on_directory_result(
                output, error, request_id=request_id, requested_path=requested_path,
            )

        try:
            worker = DirectoryListWorker(
                self._frame.device_ip, requested_path, self._frame.root_cb.isChecked(),
            )
        except (OSError, RuntimeError, TypeError, ValueError, MemoryError) as exc:
            LogService().log("ERROR", f"目录读取准备失败：{type(exc).__name__}")
            deliver(tr("Directory loading failed"), True)
            return
        self._frame._active_refresh_worker = worker
        worker.setProperty("refreshRequestId", request_id)
        worker.setProperty("requestedPath", requested_path)

        def check_delivery():
            # 排队结果先于 finished。已经开始分片建表时不能把正常退出误当读取失败。
            if self._frame._active_refresh_worker is worker:
                deliver(tr("Directory loading failed"), True)

        def not_started():
            check_delivery()
            self._frame._prune_worker(worker)

        self._frame._connect_worker_ui(worker, worker.result_ready, deliver)
        self._frame._connect_worker_ui(worker, worker.finished, check_delivery)
        self._frame._track_worker(worker)
        start_checked(self._frame, worker, not_started, check_delay_ms=25)

    def _on_directory_result(self, output, error, **context):
        """真实刷新只接受经过后台原始协议校验的快照，文本兼容解析不可回退。"""
        if not error and not isinstance(output, explorer_service.DirectoryListing):
            output, error = tr("Directory loading failed"), True
        self._on_ls_result(output, error, **context)

    def _on_ls_result(
        self,
        output,
        error,
        *,
        request_id: int | None = None,
        requested_path: str | None = None,
    ):
        requested_path = requested_path or self._frame.current_path
        if request_id is not None and (
            getattr(self._frame, "_closing", False)
            or getattr(self._frame, "_active_refresh", None) != (request_id, requested_path)
        ):
            return
        if request_id is not None:
            # 请求到达后只撤销等待标记。页面仍持有线程，直至真正退出。
            self._frame._active_refresh_worker = None
        if error:
            if request_id is not None:
                self._frame._active_refresh = None
                self._frame._pending_navigation = None
            self._frame.path_field.setText(self._frame.current_path)
            if self._uncommitted:
                self._start_population(
                    self._committed_listing, self._frame.current_path, None, restoring=True,
                )
            else:
                self._set_loading(False)
                # 刷新可能中断了空查询的分批取消隐藏，失败后仍需完成缓存筛选。
                self._filter(self._frame.search_field.text())
            self._frame.status_bar.setText(
                tr("Unable to open {value0}").format(value0=requested_path)
            )
            self._frame.status_bar.setToolTip(str(output or tr("Directory loading failed")))
            return
        if not isinstance(output, explorer_service.DirectoryListing):
            # 旧调用方的展示适配保留；真实设备刷新只连接上面的严格快照入口。
            rows, targets = explorer_service.parse_ls_output(output)
            output = explorer_service.DirectoryListing(tuple(rows), targets)
        self._start_population(output, requested_path, request_id)

    def _start_population(
        self, listing, path, request_id, *, restoring=False, reordering=False,
    ) -> None:
        self._stop_work()
        table = self._frame.table
        if not self._uncommitted:
            # 保留筛选隐藏的选中项。Qt 对大量分散选区调用 selectedRows() 会反复查找区间。
            names = {
                self._file_name_at(row)
                for span in table.selectedRanges()
                for row in range(span.topRow(), span.bottomRow() + 1)
            }
            current = None if table.currentItem() is None else (
                self._file_name_at(table.currentRow()), table.currentColumn(),
            )
            self._saved_selection = (names, current)
        self._uncommitted = True
        self._reordering = reordering
        self._filter_subset = None
        self._revision += 1
        self._set_loading(True)
        self._filter_text = self._frame.search_field.text().strip().lower()
        self._work = self._populate(
            listing, path, request_id, restoring=restoring, reordering=reordering,
        )
        self._continue_work()

    def _order_in_worker(self, rows, col, descending):
        """等待本次后台排序，不用零间隔计时器轮询，也不阻塞导航或下一次点击。"""
        try:
            worker = DirectoryOrderWorker(
                rows, by_size=col == self._frame.SIZE_COL, descending=descending,
            )
        except (OSError, RuntimeError, TypeError, ValueError, MemoryError) as exc:
            LogService().log("WARNING", f"排序准备失败，改用分片排序：{type(exc).__name__}")
            return None
        self._order_worker = worker
        result = None

        def resume():
            nonlocal result
            if self._order_worker is worker:
                result = worker.ordered
                self._order_worker = None
                self._schedule_work()

        # 先交付结果再由页面释放线程。替换请求已关闭旧生成器，迟到的 finished 不可唤醒新任务。
        self._frame._connect_worker_ui(worker, worker.finished, resume)
        self._frame._track_worker(worker)

        def not_started():
            LogService().log("WARNING", "排序线程未启动，改用分片排序。")
            resume()
            self._frame._prune_worker(worker)

        start_checked(self._frame, worker, not_started)
        if self._order_worker is worker:
            yield
        return result

    @staticmethod
    def _group_by_type(rows, descending):
        """原始类型相同时沿用当前行序。类型过多则交还整份快照给通用分片排序。"""
        groups: dict[str, list[explorer_service.FileEntry]] = {}
        for index, entry in enumerate(rows, 1):
            key = entry.file_type
            if key not in groups:
                if len(groups) >= 256:
                    return None
                groups[key] = []
            groups[key].append(entry)
            if index % 512 == 0:
                yield
        keys = sorted(groups, reverse=descending)
        entries = chain.from_iterable(groups[key] for key in keys)
        ordered = []
        for offset in range(0, len(rows), 4096):
            ordered.extend(islice(entries, 4096))
            if offset + 4096 < len(rows):
                yield
        return tuple(ordered)

    def _sorted_entries(self, rows, col, order):
        """先分段计算纯数据键，再稳定排序；目录和未知日期分组不随方向颠倒。"""
        descending = order == Qt.SortOrder.DescendingOrder
        if col == self._frame.TYPE_COL and len(rows) >= 4096:
            result = yield from self._group_by_type(rows, descending)
            if result is not None:
                return result
        if (len(rows) >= 4096 and col in (self._frame.SIZE_COL, self._frame.MODIFIED_COL)
                and native_backend() is not None):
            result = yield from self._order_in_worker(rows, col, descending)
            if result is not None:
                return result
        sign = -1 if descending else 1
        # 文件名沿用 Qt 本地化比较。批量合并前只创建不挂到控件上的名称键。
        block = 512 if col == self._frame.NAME_COL else 8192
        runs = []
        keys = []
        dates = {}
        name_keys = {}
        for index, entry in enumerate(rows):
            group = 0 if entry.name == ".." else 1 if entry.is_dir else 2
            if col == self._frame.TYPE_COL:
                keys.append(entry.file_type)
            elif col == self._frame.NAME_COL:
                # 只用标准化结果寻找候选键，设备文件名始终保留原始值。Qt 在不同平台
                # 可能区分两种写法，只有其比较也相等时才共用键，保证跨段归并的次序。
                candidate = normalize("NFC", entry.name)
                key = QTableWidgetItem(entry.name)
                previous = name_keys.get(candidate)
                if previous is None:
                    name_keys[candidate] = key
                elif not (key < previous or previous < key):
                    key = previous
                keys.append(key)
            elif col == self._frame.SIZE_COL:
                keys.append((sign * group, entry.size))
            else:
                if entry.modified not in dates:
                    dates[entry.modified] = explorer_service.modified_sort_key(entry.modified)
                kind, date, text = dates[entry.modified]
                keys.append((sign * group, sign * kind, date, text))
            end = index + 1
            if end % block == 0 or end == len(rows):
                start = len(runs) * block
                runs.append(sorted(range(start, end), key=keys.__getitem__, reverse=descending))
                yield
            elif end % 512 == 0:
                yield
        if len(runs) == 1:
            return tuple(rows[i] for i in runs[0])
        ordered = []
        # Qt 的名称比较与设备端顺序可能不同。只有各段边界严格有序时才省去逐项归并。
        if col == self._frame.NAME_COL and all(
            (keys[right[0]] < keys[left[-1]] if descending else keys[left[-1]] < keys[right[0]])
            for left, right in zip(runs, runs[1:])
        ):
            positions = chain.from_iterable(runs)
        else:
            positions = heapq.merge(*runs, key=keys.__getitem__, reverse=descending)
        for position in positions:
            ordered.append(rows[position])
            if len(ordered) % 512 == 0:
                yield
        return tuple(ordered)

    def _show_large_directory(self, table: DirectoryTable, rows, path, reordering):
        """先绘制可见内容，后续只补新行；刷新与排序复用已分配的单元格。"""
        header = table.horizontalHeader()
        if reordering:
            entries = table.entries
        else:
            parent = explorer_service.FileEntry("..", "Folder", "-", "-", 0, True)
            entries = (parent, *rows) if path != "/" else rows
        sort_column = header.sortIndicatorSection()
        if table.entries or sort_column in range(table.columnCount()):
            # 保留上一个稳定画面，让连续刷新的新请求有机会取代本次尚未提交的快照。
            yield
        if sort_column in range(table.columnCount()):
            entries = yield from self._sorted_entries(
                entries, sort_column, header.sortIndicatorOrder(),
            )
        table.setSortingEnabled(False)
        header.setSortIndicatorShown(True)
        header.setSectionsClickable(True)
        table.selectionModel().clear()
        if not table.entries:
            table.clearContents()
        table.allocated_rows = min(table.allocated_rows, len(entries))
        table.setRowCount(len(entries))
        table.entries = entries
        table.viewport().update()
        model = table.model()
        # 同一张表的每个新单元格都走此绑定，避免反复查找 PySide 方法。
        set_item = table.setItem
        while table.allocated_rows < len(entries):
            start = table.allocated_rows
            end = min(len(entries), 64 if start < 64 else start + table.BATCH_ROWS)
            deadline = perf_counter() + .004
            # 只压缩同一批新单元格的通知。退出作用域后再投递区间，不能跨事件阻塞模型。
            with QSignalBlocker(model):
                for row in range(start, end):
                    for col in range(4):
                        set_item(row, col, _DirectoryCell())
                    table.allocated_rows = row + 1
                    if perf_counter() >= deadline:
                        break
            model.dataChanged.emit(
                model.index(start, 0), model.index(table.allocated_rows - 1, 3), [],
            )
            if table.allocated_rows < len(entries):
                yield

    def _populate(self, listing, path, request_id, *, restoring, reordering):
        """重复导航会关闭未完成的生成器，异常或取消时也要恢复表格更新。"""
        try:
            yield from self._populate_rows(
                listing, path, request_id, restoring=restoring, reordering=reordering,
            )
        finally:
            self._resume_table_updates()

    def _populate_rows(self, listing, path, request_id, *, restoring, reordering):
        """大目录保留首屏绘制，完整排序、选择与筛选均就绪后才允许设备动作。"""
        table = self._frame.table
        rows = listing.entries
        if isinstance(table, DirectoryTable) and table.entries:
            # 逐段释放多余行，避免从大目录进入小目录时在一次 Qt 调用中析构全部单元格。
            desired = len(rows) + int(path != "/")
            while table.rowCount() - desired > 1024:
                # 释放阶段只保留上次稳定画面。暂停或取消会恢复更新，继续时重新判断。
                self._suspend_table_updates()
                table.setRowCount(table.rowCount() - 1024)
                table.allocated_rows = min(table.allocated_rows, table.rowCount())
                yield
        if len(rows) > 128 and isinstance(table, DirectoryTable):
            self._resume_table_updates()
            yield from self._show_large_directory(table, rows, path, reordering)
        else:
            self._suspend_table_updates()
            table.setSortingEnabled(False)
            table.selectionModel().clear()
            table.clearContents()
            if isinstance(table, DirectoryTable):
                table.entries = ()
                table.allocated_rows = 0
            parent_offset = int(path != "/")
            table.setRowCount(len(rows) + parent_offset)
            if parent_offset:
                self._set_file_row(0, "..", "Folder", "-", "-")
            for index, entry in enumerate(rows, parent_offset):
                self._set_file_row(
                    index, entry.name, entry.file_type, entry.size_text, entry.modified,
                    size_bytes=entry.size, entry=entry,
                )
            table.setSortingEnabled(True)
        names, current = (
            self._saved_selection if path == self._frame.current_path else (set(), None)
        )
        yield from self._restore_selection(names, current)
        # 隐藏状态属于行位置，必须在最终排序后重算；筛选变化会重新开始这一分批扫描。
        yield from self._filter_rows()
        if not restoring:
            folders = sum(entry.is_dir for entry in rows)
            pending = getattr(self._frame, "_pending_navigation", None)
            if request_id is not None and pending is not None and pending[0] == request_id:
                self._commit_navigation(pending[1], path)
                self._frame._pending_navigation = None
            self._committed_listing = listing
            if request_id is not None:
                self._frame._active_refresh = None
            self._frame.status_bar.setText(
                tr("{value0}  |  {value1} folders, {value2} files").format(
                    value0=path, value1=folders, value2=len(rows) - folders,
                )
            )
        self._frame.symlink_targets = listing.symlink_targets
        self._uncommitted = False
        self._reordering = False

    def _restore_selection(
        self, selected_names: set[str], current_cell: tuple[str, int] | None,
    ) -> Generator[None, None, None]:
        """排序完成后按原始文件名恢复行选择；已消失项及跨目录的当前项保持为空。"""
        table = self._frame.table
        model = table.model()
        selection = QItemSelection()
        current_index = QModelIndex()
        started = perf_counter()
        count = table.rowCount() if selected_names or current_cell is not None else 0
        entries = table.entries if isinstance(table, DirectoryTable) else ()
        last_column = table.columnCount() - 1
        start = None
        for row in range(count):
            name = entries[row].name if entries else self._file_name_at(row)
            if name in selected_names:
                if start is None:
                    start = row
            elif start is not None:
                selection.select(model.index(start, 0), model.index(row - 1, last_column))
                start = None
            if current_cell is not None and name == current_cell[0]:
                current_index = model.index(row, current_cell[1])
            if count > 128 and (row % 512 == 511 or perf_counter() - started >= .004):
                yield
                started = perf_counter()
        if start is not None:
            selection.select(model.index(start, 0), model.index(count - 1, last_column))
        selection_model = table.selectionModel()
        # 当前单元格可以不属于多选集合，直接使用 Qt 选择模型避免控件隐式选中当前行。
        selection_model.setCurrentIndex(current_index, QItemSelectionModel.SelectionFlag.NoUpdate)
        selection_model.select(selection, QItemSelectionModel.SelectionFlag.ClearAndSelect)

    def _commit_navigation(self, action: str, target: str) -> None:
        """仅在目录读取成功后原子提交路径和前进/后退历史。"""

        current = self._frame.current_path
        if action == "push" and target != current:
            self._frame.history.append(current)
            self._frame.forward_stack.clear()
        elif action == "back" and self._frame.history and self._frame.history[-1] == target:
            self._frame.history.pop()
            self._frame.forward_stack.append(current)
        elif (
            action == "forward"
            and self._frame.forward_stack
            and self._frame.forward_stack[-1] == target
        ):
            self._frame.forward_stack.pop()
            self._frame.history.append(current)
        self._frame.current_path = target
        sync_controls = getattr(self._frame, "_sync_directory_controls", None)
        if callable(sync_controls):
            sync_controls()

    def _set_file_row(
        self, row: int, name: str, file_type: str, size: str, modified: str,
        *, size_bytes: int = 0, entry: explorer_service.FileEntry | None = None,
    ):
        display_type = tr(file_type) if file_type in {"Folder", "File", "Link"} else file_type
        type_item = FileTypeItem(display_type, file_type)
        # 类型文字可随语言变化；目录导航和图标选择始终读取原始业务类型。
        type_item.setData(Qt.ItemDataRole.UserRole, file_type)
        type_item.setIcon(self._file_type_icon(name, file_type))
        type_item.setData(Qt.ItemDataRole.AccessibleTextRole, display_type)
        name_item = QTableWidgetItem(name)
        if entry is not None:
            name_item.setData(Qt.ItemDataRole.UserRole, entry)
        self._frame.table.setItem(row, self._frame.TYPE_COL, type_item)
        self._frame.table.setItem(row, self._frame.NAME_COL, name_item)
        group = 0 if name == ".." else 1 if file_type == "Folder" else 2
        self._frame.table.setItem(row, self._frame.SIZE_COL, FileSizeItem(size, size_bytes, group))
        self._frame.table.setItem(row, self._frame.MODIFIED_COL, FileModifiedItem(modified, group))

    def _file_name_at(self, row: int) -> str:
        table = self._frame.table
        if isinstance(table, DirectoryTable) and table.entries:
            return table.entries[row].name if 0 <= row < len(table.entries) else ""
        item = self._frame.table.item(row, self._frame.NAME_COL)
        return item.text() if item else ""

    def _file_type_at(self, row: int) -> str:
        table = self._frame.table
        if isinstance(table, DirectoryTable) and table.entries:
            return table.entries[row].file_type if 0 <= row < len(table.entries) else ""
        item = self._frame.table.item(row, self._frame.TYPE_COL)
        return str(item.data(Qt.ItemDataRole.UserRole) or item.text()) if item else ""

    def _file_type_icon(self, name: str, file_type: str):
        return file_explorer_icon(self._file_type_icon_name(name, file_type))

    def _file_type_icon_name(self, name: str, file_type: str) -> str:
        if name == "..":
            return "arrow-u-up-left.svg"
        if file_type == "Folder":
            return "folder.svg"
        if file_type == "Link":
            return "link.svg"
        ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
        explicit = {
            "apk": "android-logo.svg",
            "csv": "file-csv.svg",
            "css": "file-css.svg",
            "html": "file-html.svg",
            "ini": "file-ini.svg",
            "jpg": "file-jpg.svg",
            "jpeg": "file-jpg.svg",
            "js": "file-js.svg",
            "json": "file-code.svg",
            "md": "file-md.svg",
            "pdf": "file-pdf.svg",
            "png": "file-png.svg",
            "py": "file-py.svg",
            "sh": "terminal.svg",
            "sql": "file-sql.svg",
            "svg": "file-svg.svg",
            "txt": "file-txt.svg",
            "xml": "file-code.svg",
            "xls": "file-xls.svg",
            "xlsx": "file-xls.svg",
            "zip": "file-zip.svg",
        }
        if ext in explicit:
            return explicit[ext]
        if ext in self._frame.IMAGE_EXTS:
            return "file-image.svg"
        if ext in self._frame.ARCHIVE_EXTS:
            return "file-archive.svg"
        if ext in self._frame.AUDIO_EXTS:
            return "file-audio.svg"
        if ext in self._frame.VIDEO_EXTS:
            return "file-video.svg"
        if ext in self._frame.TEXT_EXTS:
            return "file-text.svg"
        return "file.svg"

    def _parse_ls(self, line: str) -> dict | None:
        return explorer_service.parse_ls_line(line)

    def _ext(self, name: str) -> str:
        return explorer_service.extension_label(name)

    def _safe_int(self, s: str) -> int:
        return explorer_service.safe_int(s)

    def _fmt_size(self, s: str) -> str:
        return explorer_service.format_size(s)

    # ── 双击操作 ────────────────────────────────────────────────────────

    def _on_double_click(self, row, col):
        if (not self._frame._can_use_directory_snapshot()
                or not 0 <= row < self._frame.table.rowCount()
                or self._frame.table.isRowHidden(row)):
            return
        name = self._file_name_at(row)
        ftype = self._file_type_at(row)
        if name == "..":
            self._go_parent()
        elif ftype == "Link":
            self._open_symlink(name)
        elif ftype == "Folder":
            target = self._frame.symlink_targets.get(name)
            new_path = (
                target
                if target and target.startswith("/")
                else self._dpath(self._frame.current_path, name)
            )
            self._navigate(new_path)
        else:
            self._frame._view_or_pull(name)

    def _open_symlink(self, name: str) -> None:
        """按需查询一次链接目标；同目录重复打开合并，过期或失选结果不启动操作。"""
        frame = self._frame
        if not frame._can_operate():
            return
        full_path = self._dpath(frame.current_path, name)
        root = frame.root_cb.isChecked()
        request = (frame._refresh_request_id, full_path, root)
        if request in self._link_requests:
            return
        self.cancel_link_requests()
        worker = frame._run_adb("shell", self._root(
            explorer_service.link_target_type_command(full_path),
        ))
        if worker is None:
            return
        self._link_requests[request] = worker
        directory = frame.current_path

        def forget() -> bool:
            if self._link_requests.get(request) is not worker:
                return False
            self._link_requests.pop(request)
            return True

        def finish(output: str, failed: bool) -> None:
            if not forget():
                return
            if (
                not frame._can_operate() or frame.current_path != directory
                or frame._refresh_request_id != request[0] or frame.root_cb.isChecked() != root
            ):
                return
            kind = output.strip()
            if not failed and kind == "directory":
                # ls -l 会显示链接本身；尾斜杠明确要求跟随到目录内容。
                self._navigate(full_path.rstrip("/") + "/")
            elif not failed and kind == "file":
                frame._view_or_pull(name)
            else:
                frame.status_bar.setText(tr("Unable to open {value0}").format(value0=name))
                frame.status_bar.setToolTip(tr("Directory loading failed") if failed else tr(
                    "链接目标不存在或无法访问，请刷新后重试。",
                ))

        def not_started():
            finish("", True)
            frame._prune_worker(worker)

        frame._connect_worker_ui(worker, worker.result_ready, finish)
        frame._connect_worker_ui(worker, worker.finished, lambda: finish("", True))
        start_checked(frame, worker, not_started, check_delay_ms=25)

    def cancel_link_requests(self, *_args) -> None:
        """导航、选择或 Root 上下文改变即失效旧查询；只请求取消，不等待线程。"""
        workers = tuple(self._link_requests.values())
        self._link_requests.clear()
        for worker in workers:
            try:
                worker.abort()
            except RuntimeError:
                # 页面终态清理可能已经销毁 QObject，无需再次请求停止。
                continue

    # ── 排序与筛选 ──────────────────────────────────────────────────────

    def submit_search(self, text: str) -> None:
        """回车和按钮只补交尚未触发即时筛选的词，刷新与排序仍须重新应用筛选。"""
        if text.strip().lower() != self._filter_text:
            self._filter(text)

    def _filter(self, text):
        self._filter_text = text.strip().lower()
        self._revision += 1
        if self._uncommitted or getattr(self._frame, "_closing", False):
            return
        self._stop_work()
        self._work = self._filter_rows()
        self._continue_work()
        if self._work is not None:
            self._frame._sync_directory_actions()

    def _filter_rows(self) -> Generator[None, None, None]:
        table = self._frame.table
        header = table.verticalHeader()
        count = table.rowCount()
        is_hidden, set_hidden = table.isRowHidden, table.setRowHidden
        entries = table.entries if isinstance(table, DirectoryTable) else ()
        while True:
            revision = self._revision
            text = self._filter_text
            previous, self._filter_subset = self._filter_subset, None
            hidden_count = header.hiddenSectionCount()
            if not text and not hidden_count:
                return
            # 只有完整的上一轮命中可用于收窄。核对数量和行号，防止外部等量交换隐藏行。
            subset = None
            if previous is not None:
                keyword, rows = previous
                if (keyword in text and len(rows) + hidden_count == count
                        and not any(map(is_hidden, rows))):
                    subset = rows
            limit = len(subset) if subset is not None else count
            matches: list[int] | None = [] if text and entries else None
            index = 0
            while index < limit and revision == self._revision:
                # 竖表头本身隐藏，逐行变更仍会不断安排更新。仅合并本片通知，视口始终可绘制。
                suspend = count > 128 and header.isHidden() and header.updatesEnabled()
                end = min(limit, index + (self._FIRST_FILTER_ROWS if index == 0 else 4096))
                # 匹配行在每片开始时重新核对可见性，避免遗漏分片期间的外部变更。
                may_have_hidden = bool(header.hiddenSectionCount())
                deadline = perf_counter() + .004
                if suspend:
                    header.setUpdatesEnabled(False)
                try:
                    while index < end:
                        row = subset[index] if subset is not None else index
                        if text:
                            name = entries[row].name if entries else self._file_name_at(row)
                            hidden = name != ".." and text not in name.lower()
                            if matches is not None and not hidden:
                                matches.append(row)
                                if len(matches) > self._FIRST_FILTER_ROWS:
                                    matches = None
                        else:
                            hidden = False
                        if hidden:
                            if not hidden_count or not is_hidden(row):
                                set_hidden(row, True)
                                may_have_hidden = True
                        elif may_have_hidden and is_hidden(row):
                            set_hidden(row, False)
                        index += 1
                        # 保留每片的时间和行数上限，按小组检查时钟，避免逐行调用计时器。
                        if index % 16 == 0 and count > 128 and perf_counter() >= deadline:
                            break
                finally:
                    if suspend:
                        header.setUpdatesEnabled(True)
                if index < limit:
                    yield
                    if subset is not None:
                        # 子集跨片后无法证明其他行仍隐藏，恢复完整扫描。
                        break
            if index == limit and revision == self._revision:
                if matches is not None:
                    self._filter_subset = (text, matches)
                return

    def reorder(self, col, order):
        """排序期间保留目录身份、选择及当前单元格，旧顺序不再用于发起设备命令。"""
        if ((self._uncommitted and not self._reordering)
                or self._frame._closing or self._frame._active_refresh is not None):
            return
        self._frame._sort_col, self._frame._sort_order = col, order
        self._frame.table.horizontalHeader().setSortIndicator(col, order)
        self._start_population(
            self._committed_listing, self._frame.current_path, None,
            restoring=True, reordering=True,
        )

    def _header_clicked(self, col):
        if self._uncommitted and not self._reordering:
            return
        if col == self._frame._sort_col:
            self._frame._sort_order = (
                Qt.SortOrder.DescendingOrder
                if self._frame._sort_order == Qt.SortOrder.AscendingOrder
                else Qt.SortOrder.AscendingOrder
            )
        else:
            self._frame._sort_col = col
            self._frame._sort_order = Qt.SortOrder.AscendingOrder
        self._frame.table.sortByColumn(col, self._frame._sort_order)
        if not self._uncommitted:
            self._filter(self._frame.search_field.text())
