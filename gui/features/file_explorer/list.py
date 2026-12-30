"""提供文件浏览器页的导航、列表解析与渲染控制器。"""

import logging
import os as os  # 兼容旧模块的公开导入，设备路径仍按 POSIX 规则解析。
import posixpath
import sys
from collections.abc import Generator
from itertools import groupby
from time import perf_counter
from typing import cast as cast

from PySide6.QtCore import (
    QAbstractTableModel,
    QItemSelection,
    QItemSelectionModel,
    QModelIndex,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtGui import QFontMetrics as QFontMetrics
from PySide6.QtGui import QIcon, QKeyEvent
from PySide6.QtWidgets import QTableWidgetItem
from PySide6.QtWidgets import QWidget as QWidget
from qfluentwidgets import TableItemDelegate, TableView

from core.log_service import LogService
from gui.adapters.thread_lifecycle import start_checked
from gui.dialogs.lifecycle import QThreadGroupShutdownTask
from gui.i18n import tr
from gui.styles.fluent import init_view_item_style
from gui.styles.icon_loader import get_fluent_icon
from gui.workers.file_explorer import ADBWorker, DirectoryListWorker, DirectoryOrderWorker
from services import file_explorer as explorer_service

from .name_order import sorted_names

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


class _DirectoryModel(QAbstractTableModel):
    """同一份不可变排列同时提供显示、辅助文本与文件操作身份。"""

    def __init__(self, table: "DirectoryTable"):
        super().__init__(table)
        self.entries = explorer_service.DirectoryRows.from_entries(())
        self._labels = (tr("Type"), tr("Name"), tr("Size"), tr("Modified"))

    def replace(self, entries: explorer_service.DirectoryRows) -> None:
        """整份替换使旧持久索引失效，不为每个单元格单独发送变更。"""
        self.beginResetModel()
        self.entries = entries
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.entries)

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self._labels)

    def headerData(self, section, orientation, role=_DISPLAY):
        if orientation == Qt.Orientation.Horizontal and role == _DISPLAY:
            return self._labels[section] if 0 <= section < len(self._labels) else None
        return super().headerData(section, orientation, role)

    def data(self, index, role=_DISPLAY):
        if role not in _CELL_ROLES or not index.isValid() or index.row() >= len(self.entries):
            return None
        col = index.column()
        if col and role == _ICON:
            return None
        entry = self.entries[index.row()]
        if role == _USER:
            if col == 0:
                return entry.file_type
            return entry if col == 1 and entry.name != ".." else None
        if role == _ICON:
            return cast(DirectoryTable, self.parent()).icon_for(entry)
        if col == 0:
            kind = entry.file_type
            return tr(kind) if kind in {"Folder", "File", "Link"} else kind
        return (entry.name, entry.size_text, entry.modified)[col - 1]


class DirectoryTable(TableView):
    """由模型按需读取目录页，Qt 负责选区、焦点、滚动与绘制。"""

    order_requested = Signal(int, Qt.SortOrder)

    def __init__(self, parent, icon_name):
        super().__init__(parent)
        self._icon_name = icon_name
        self._icons: dict[str, QIcon] = {}
        self.directory_model = _DirectoryModel(self)
        self.setModel(self.directory_model)
        header = self.horizontalHeader()
        # 文件页只选整行，Fluent 表头也不绘制选中态。独立的空选区避免 Qt 重绘
        # 四列表头时逐格查询所有选中行，正文和文件操作仍共用表格的真实选区。
        header.setSelectionModel(QItemSelectionModel(self.directory_model, header))
        header.setSectionsClickable(True)
        header.setSortIndicator(-1, Qt.SortOrder.DescendingOrder)

    @property
    def entries(self) -> explorer_service.DirectoryRows:
        return self.directory_model.entries

    def rowCount(self) -> int:
        return len(self.entries)

    def columnCount(self) -> int:
        return self.directory_model.columnCount()

    def currentRow(self) -> int:
        return self.currentIndex().row()

    def currentColumn(self) -> int:
        return self.currentIndex().column()

    def setCurrentCell(self, row, column, command=None):
        index = self.directory_model.index(row, column)
        if command is None:
            self.setCurrentIndex(index)
        else:
            self.selectionModel().setCurrentIndex(index, command)
            self.updateSelectedRows()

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
        spans = self.selectionModel().selection().toList()
        if not spans:
            return []
        if any(s.left() != 0 or s.right() != self.columnCount() - 1 for s in spans):
            return sorted({index.row() for index in self.selectedIndexes()})
        if len(spans) == 1:
            rows = range(spans[0].top(), spans[0].bottom() + 1)
        else:
            rows = sorted({row for s in spans for row in range(s.top(), s.bottom() + 1)})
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
        """程序化排序和鼠标点击共用同一个提交边界。"""
        if 0 <= column < self.columnCount():
            self.order_requested.emit(column, order)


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
        self._uncommitted = False
        self._reordering = False
        self._restore_table_focus = False
        self._committed_listing = explorer_service.DirectoryListing((), {})
        self._committed_sort = (-1, Qt.SortOrder.DescendingOrder)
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
        self._restore_table_focus = False
        if self._work_timer is not None:
            self._work_timer.stop()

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
                restore_focus, self._restore_table_focus = self._restore_table_focus, False
                self._set_loading(False)
                table = self._frame.table
                if (restore_focus and table.isEnabled() and table.isVisible()
                        and table.isActiveWindow() and table.window().focusWidget() is None):
                    table.setFocus(Qt.FocusReason.OtherFocusReason)
            else:
                self._frame._sync_directory_actions()
        self._schedule_work()

    def cancel_refresh(self, *, restore: bool = True) -> None:
        """撤销请求与后续 GUI 批次；失去操作资格后仅恢复已提交的缓存。"""
        self._stop_work()
        if restore and self._frame._pending_navigation is not None:
            self._frame._finish_preview_navigation(committed=False)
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
        if ((navigation_action != "refresh" or requested_path != self._frame.current_path)
                and self._frame._protect_text_preview()):
            self._frame.path_field.setText(self._frame.current_path)
            return
        # 替换请求可以中断半成品；直到新结果或旧快照恢复完成都不开放命令准入。
        if self._reordering:
            self._restore_sort()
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
            self._frame._suspend_preview()
        else:
            self._frame._finish_preview_navigation(committed=False)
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
                self._frame._finish_preview_navigation(committed=False)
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
            positions = [
                row for span in table.selectionModel().selection()
                for row in range(span.top(), span.bottom() + 1)
            ]
            names = set(table.entries.names_at(positions)) if positions else set()
            current = None if not table.currentIndex().isValid() else (
                self._file_name_at(table.currentRow()), table.currentColumn(),
            )
            self._saved_selection = (names, current)
        self._uncommitted = True
        self._reordering = reordering
        self._restore_table_focus = reordering and (
            self._restore_table_focus or table.hasFocus()
        )
        self._filter_subset = None
        self._revision += 1
        self._frame._view_controller.cancel_pending_view()
        self._set_loading(True)
        self._filter_text = self._frame.search_field.text().strip().lower()
        self._work = self._populate(
            listing, path, request_id, restoring=restoring, reordering=reordering,
        )
        self._continue_work()

    def _order_in_worker(self, rows, column, descending):
        """等待本次后台排序，不用零间隔计时器轮询，也不阻塞导航或下一次点击。"""
        worker = DirectoryOrderWorker(rows, column=column, descending=descending)
        self._order_worker = worker
        result = None
        error = None

        def resume():
            nonlocal result, error
            if self._order_worker is worker:
                result = worker.ordered
                error = worker.error
                self._order_worker = None
                self._schedule_work()

        self._frame._connect_worker_ui(worker, worker.finished, resume)
        self._frame._track_worker(worker)

        def not_started():
            resume()
            self._frame._prune_worker(worker)

        start_checked(self._frame, worker, not_started)
        if self._order_worker is worker:
            yield
        if error:
            raise RuntimeError(error)
        if result is None:
            raise RuntimeError("目录排序未交付")
        return result

    def _sorted_entries(self, rows: explorer_service.DirectoryRows, col, order):
        """Qt 只比较本地化名称，所有排列均由原快照校验和应用。"""
        descending = order == Qt.SortOrder.DescendingOrder
        if col == self._frame.NAME_COL:
            positions = yield from sorted_names(rows.names(), descending)
            result = rows.permuted(positions)
        else:
            column = {
                self._frame.TYPE_COL: "type",
                self._frame.SIZE_COL: "size",
                self._frame.MODIFIED_COL: "modified",
            }[col]
            if len(rows) >= 4096:
                result = yield from self._order_in_worker(rows, column, descending)
            else:
                result = rows.ordered(column, descending)
        if not isinstance(result, explorer_service.DirectoryRows) or not rows.same_snapshot(result):
            raise ValueError("目录排序结果不属于当前快照")
        return result

    def _restore_sort(self):
        col, order = self._committed_sort
        self._frame.table.horizontalHeader().setSortIndicator(col, order)
        if col < 0:
            col, order = self._frame.TYPE_COL, Qt.SortOrder.AscendingOrder
        self._frame._sort_col, self._frame._sort_order = col, order

    def _populate(self, listing, path, request_id, *, restoring, reordering):
        """替换前先校验完整排列。失败保留上次已提交的视图、表头、当前行和选区。"""
        table = self._frame.table
        header = table.horizontalHeader()
        col, order = header.sortIndicatorSection(), header.sortIndicatorOrder()
        if restoring:
            self._restore_sort()
        try:
            rows = explorer_service.DirectoryRows.from_entries(listing.entries)
            if not restoring and not reordering:
                rows = rows.with_parent(path != "/")
            # 连续导航先保留原画面，让更新的请求有机会撤销尚未提交的快照。
            large = len(rows) > 129 or table.rowCount() > 129
            if large and (table.rowCount() or col >= 0):
                yield
            if not restoring and col in range(table.columnCount()):
                rows = yield from self._sorted_entries(rows, col, order)
        except (
            OSError, RuntimeError, TypeError, ValueError, OverflowError, MemoryError, IndexError,
        ) as exc:
            logging.getLogger(__name__).warning(
                "目录计算失败，保留原快照（%s）", type(exc).__name__,
            )
            self._restore_sort()
            # 排序只拥有表格排列。清除用户尚未提交的路径会错误地放行旧选区操作。
            if not reordering and request_id is not None:
                self._frame._active_refresh = None
                self._frame._finish_preview_navigation(committed=False)
                self._frame._pending_navigation = None
                self._frame.path_field.setText(self._frame.current_path)
            self._frame.status_bar.setText(tr("Unable to open {value0}").format(value0=path))
            self._frame.status_bar.setToolTip(tr("Directory loading failed"))
            listing = self._committed_listing
            path = self._frame.current_path
            rows = explorer_service.DirectoryRows.from_entries(listing.entries)
            restoring = True
            large = False
        if rows is not table.entries:
            table.directory_model.replace(rows)
            header.setSortIndicatorShown(True)
            if large and not self._committed_listing.entries:
                # 首屏可绘制后再提交，事件循环可响应取消、切页及新查询。
                yield
            if path == self._frame.current_path:
                yield from self._restore_selection(*self._saved_selection)
        yield from self._filter_rows()
        if not restoring:
            if not reordering:
                pending = getattr(self._frame, "_pending_navigation", None)
                if request_id is not None and pending is not None and pending[0] == request_id:
                    self._frame._finish_preview_navigation(committed=True)
                    self._commit_navigation(pending[1], path)
                    self._frame._pending_navigation = None
                if request_id is not None:
                    self._frame._active_refresh = None
                folders = rows.folder_count
                self._frame.status_bar.setText(
                    tr("{value0}  |  {value1} folders, {value2} files").format(
                        value0=path, value1=folders, value2=len(listing.entries) - folders,
                    )
                )
            self._committed_listing = explorer_service.DirectoryListing(
                rows, listing.symlink_targets,
            )
            self._committed_sort = (col, order)
        self._frame.symlink_targets = listing.symlink_targets
        self._saved_selection = (set(), None)
        self._uncommitted = False
        self._reordering = False

    def _restore_selection(
        self, selected_names: set[str], current_cell: tuple[str, int] | None,
    ) -> Generator[None, None, None]:
        """批量定位原始名称，合并连续选区。当前项独立恢复，不强制选中。"""
        table = self._frame.table
        model = table.model()
        selection = QItemSelection()
        current_index = QModelIndex()
        if current_cell is not None:
            current = table.entries.positions([current_cell[0]])
            if current:
                current_index = model.index(current[0], current_cell[1])
        if selected_names:
            positions = table.entries.positions(selected_names)
            runs = groupby(enumerate(positions), key=lambda pair: pair[1] - pair[0])
            for count, (_, run) in enumerate(runs, 1):
                _, start = next(run)
                end = start
                for _, end in run:
                    pass
                selection.select(model.index(start, 0), model.index(end, table.columnCount() - 1))
                if count % 512 == 0:
                    yield
        selection_model = table.selectionModel()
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

    def _file_name_at(self, row: int) -> str:
        entries = self._frame.table.entries
        return entries[row].name if 0 <= row < len(entries) else ""

    def _file_type_at(self, row: int) -> str:
        entries = self._frame.table.entries
        return entries[row].file_type if 0 <= row < len(entries) else ""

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
        self._frame._view_controller.cancel_pending_view()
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
        entries = table.entries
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
            hits = set(entries.filtered_indices(text)) if text else set()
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
                            hidden = row not in hits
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
            reordering=True,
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
