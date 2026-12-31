"""提供 Logcat 过滤、内容更新、采集与日志摄入的流式控制器。"""

from __future__ import annotations

import logging
import os
import re
import uuid
import weakref
from datetime import datetime
from math import ceil
from time import perf_counter
from typing import TYPE_CHECKING

from PySide6.QtCore import QObject, Qt, QTimer, Slot
from PySide6.QtGui import QTextCursor
from PySide6.QtWidgets import QFileDialog, QPlainTextEdit
from qfluentwidgets import Flyout, FlyoutAnimationType

from gui.adapters.thread_lifecycle import start_checked
from gui.dialogs.fluent_dialog import FluentMessageBox
from gui.dialogs.lifecycle import is_qobject_alive, safe_disconnect
from gui.i18n import tr
from gui.workers.log_export import DeviceLogExportWorker
from services.logs.export import ExportRequest
from utils.adb_values import normalize_android_package

from .ios_app_picker import IOSAppPicker
from .ios_worker import IOSAppQueryWorker, IOSLogWorker, ios_log_process
from .window import LogWindow
from .worker import (
    LEVEL_ORDER,
    CurrentPackageWorker,
    LogcatBatch,
    LogcatTermination,
    LogcatTerminationKind,
    LogcatWorker,
)

if TYPE_CHECKING:
    from _adblab_native import LogSnapshot


class LogcatExportWorker(DeviceLogExportWorker):
    """筛选文本与设备报告共用取消及原子写入协议。"""

    def __init__(self, text: str | tuple[str, ...] | LogSnapshot, path: str, parent=None):
        # 兼容既有整段文本调用；空结果交给导出服务拒绝，避免把空串误算为一条日志。
        if isinstance(text, str):
            text = (text,) if text else ()
        request = (
            ExportRequest("visible", visible=text) if isinstance(text, tuple)
            else ExportRequest("visible", snapshot=text)
        )
        super().__init__(request, path, parent)

    def run(self) -> None:
        try:
            super().run()
        finally:
            # 即使 Qt 延迟删除线程包装对象，导出结束也不得继续占用会话外的原文。
            self.request = ExportRequest("visible")


class _WorkerDelivery(QObject):
    """每个任务独享一个 GUI 接收者。旧线程销毁会同时移除尚未投递的事件。

    断开连接不能撤回已排队的调用。旧线程地址被复用时，页面的 sender() 甚至可能
    返回新线程，所以这里只认创建时绑定的父对象，并在交付前检查页面的当前归属。
    """

    def __init__(self, worker, frame):
        super().__init__(worker)
        self._frame_ref = weakref.ref(frame)

    def _current(self, *, query=False):
        frame = self._frame_ref()
        if frame is None or not is_qobject_alive(frame):
            return None
        worker = frame._pkg_worker if query else frame.worker
        return frame if worker is not None and worker is self.parent() else None

    @Slot(object)
    def lines(self, batch):
        if (frame := self._current()) is not None:
            frame._on_lines(frame.worker, batch)

    @Slot(int)
    def dropped(self, count):
        if (frame := self._current()) is not None:
            frame._on_dropped(frame.worker, count)

    @Slot(str)
    def status(self, message):
        if (frame := self._current()) is not None:
            frame._on_worker_status(frame.worker, message)

    @Slot(object)
    def terminated(self, result):
        if (frame := self._current()) is not None:
            frame._on_worker_terminated(frame.worker, result)

    @Slot()
    def finished(self):
        if (frame := self._current()) is not None:
            frame._on_worker_finished(frame.worker)

    @Slot()
    def query_finished(self):
        if (frame := self._current(query=True)) is not None:
            frame._on_pkg_worker_finished(frame._pkg_worker)

    def _query_target(self):
        frame = self._current(query=True)
        if (frame is not None and frame._can_operate_device()
                and frame._pkg_worker._package_filter_revision == frame._package_filter_revision):
            return frame
        return None

    @Slot(str)
    def package(self, package):
        if (frame := self._query_target()) is not None:
            frame._on_current_pkg(package)

    @Slot(str)
    def query_status(self, message):
        if (frame := self._query_target()) is not None:
            frame._stream_controller._on_app_query_status(message)

    @Slot(object)
    def apps(self, apps):
        if (frame := self._query_target()) is not None:
            frame._stream_controller._show_ios_apps(apps)


class LiveLogcatStream(QObject):
    """组合进 LiveLogcatPage 的流式控制器，通过 ``self._frame`` 访问页面。"""

    RENDER_BATCH_LINES = 256
    RENDER_BATCH_CHARS = 256 * 1024
    _HISTORY_FAST_SECONDS = .004
    # 提交用掉约半帧后，为下一批长行的字形绘制和输入事件留出时间。
    _LIVE_SLOW_SECONDS = .008
    _TAIL_FIT_LIMIT = 3

    def __init__(self, frame):
        # 将筛选和阅读控件的信号绑定到页面拥有的 Qt 接收者，销毁时由 Qt 断开。
        super().__init__(frame)
        self._frame_ref = weakref.ref(frame)
        # 空态独立于会被清空、换行及应用查询覆盖的状态栏，仅消费本会话的采集事件。
        self._empty_capture_state = "idle"
        self._startup_hint = ""
        self._ios_process = ""
        # None 表示尚未启动或已切换。等待新流首条日志期间，保留原缓存和它的进程筛选。
        self._pending_capture: str | None = None
        self._empty_filter_wait = ""
        self._empty_cleared = False
        self._render_generation = 0
        self._render_paused = False
        self._rebuild_reading = None
        self._wrapped_line: tuple[int, int] | None = None
        self._tail_generation: int | None = None
        self._tail_attempts = 0
        self._tail_timer = QTimer(self)
        self._tail_timer.setSingleShot(True)
        self._tail_timer.timeout.connect(self._fit_wrapped_tail)
        self._rebuild_remaining = 0
        self._fast_history = False
        self._slow_live = False
        self._export_worker: DeviceLogExportWorker | None = None
        self._export_in_progress = False
        self._export_path = ""
        self._export_registrations = []

    @property
    def _frame(self):
        frame = self._frame_ref()
        if frame is None:
            raise RuntimeError("LiveLogcatPage has been released")
        return frame

    # ── 筛选 ────────────────────────────────────────────────────────────

    def _min_level(self):
        code = self._frame.level_combo.currentData()
        return LEVEL_ORDER.get(code, -1) if code else None

    def _apply_store_filter(self) -> bool:
        minimum = self._min_level()
        levels = "" if minimum is None else "".join(
            key for key, rank in LEVEL_ORDER.items() if rank >= minimum
        )
        return self._frame.entries.filter(levels, self._ios_process)

    def _rebuild(self, *, force: bool = False):
        frame = self._frame
        if frame._closing:
            return
        store = frame.entries
        rendered = frame._rendered_count
        # 先记录旧视图的身份。新视图提交后，旧逻辑行号不能再用来查找记录。
        reading = self._rebuild_reading or self._capture_rebuild_reading()
        keep = frame.search.bookmark()
        stable = (
            not self._render_paused and not frame._updating_output and not frame.search.indexing
            and not self._rebuild_remaining and self._rebuild_reading is None
            and not frame._pending_count and not frame._pending_evicted_visible
            and not frame._line_flush_timer.isActive()
            and frame.output.blockCount() == max(1, rendered)
        )
        same_prefix = self._apply_store_filter()
        visible = store.visible_count()
        delta = visible - rendered
        reuse = not force and stable and same_prefix and abs(delta) <= self.RENDER_BATCH_LINES
        if reuse and delta == 0:
            self._update_content_actions()
            return
        if reuse and self._patch_tail(visible, delta, reading):
            return
        # 换行和辅助阅读只改变排版，已计数的新行与尚待提交的新行不能都算作历史。
        history = min(visible, rendered + self._rebuild_remaining) if force else visible
        self._cancel_render()
        frame._pending_evicted_visible = frame._rendered_count = 0
        frame.search.reindex(filtered=True, keep=keep)
        self._rebuild_remaining = history
        self._rebuild_reading = reading
        output = self._frame.output
        self._frame._updating_output = True
        try:
            output.clear()
        finally:
            self._frame._updating_output = False
        if not force:
            frame._unseen_lines = 0
        self._flush_pending_lines()
        if self._render_paused:
            self._update_content_actions()

    def _patch_tail(self, visible, delta: int, reading) -> bool:
        """同一非空前缀仅修改一小片尾行。丢失阅读点、选区或当前命中时仍走完整重建。"""
        frame = self._frame
        output = frame.output
        if (not visible or not frame._rendered_count
                or output.lineWrapMode() != QPlainTextEdit.LineWrapMode.NoWrap
                or output.verticalScrollBar().isSliderDown()
                or output.horizontalScrollBar().isSliderDown()):
            return False
        search = frame.search
        if delta > 0:
            # 长尾交给可中断索引。短尾仅补算原前缀后新增的记录。
            if frame.entries.char_count(frame._rendered_count, delta) > 16 * 1024:
                return False
            frame.entries.index_block(delta, 16 * 1024)
            search.changed()
            self._rebuild_remaining = delta
            self._rebuild_reading = reading
            frame._unseen_lines = 0
            self._flush_pending_lines()
            return True

        cursor = output.textCursor()
        top = reading["top"]
        if not frame.follow_btn.isChecked() and (
            top is None or frame.entries.position(top[0]) is None
        ):
            return False
        if search.current and search._row >= visible:
            return False
        document = output.document()
        start = document.findBlockByNumber(visible).position() - 1
        if (cursor.selectionEnd() > start and (cursor.hasSelection() or not cursor.atEnd())
                or document.characterCount() - start > self.RENDER_BATCH_CHARS):
            return False
        if output.windowed is not None:
            output.windowed.sync(0, visible, 0, 0)
        output.levels = output.levels[:visible]
        frame._rendered_count = visible
        search.changed(trimmed=True)
        frame._unseen_lines = 0
        self._rebuild_reading = reading
        frame._updating_output = True
        try:
            trim = QTextCursor(document)
            trim.setPosition(start)
            trim.movePosition(QTextCursor.MoveOperation.End, QTextCursor.MoveMode.KeepAnchor)
            trim.removeSelectedText()
            self._restore_rebuild_reading()
        finally:
            frame._updating_output = False
            self._rebuild_reading = None
        self._update_content_actions()
        return True

    def _discard_pending_capture(self) -> None:
        """切换应用时丢弃旧采集批次的未显示记录，保留队首正在重绘的历史。"""
        frame = self._frame
        if frame.entries.discard_from(frame._rendered_count + self._rebuild_remaining):
            frame.search.changed(trimmed=True)
        if not self._rebuild_remaining:
            self._cancel_render()
            if frame._pending_evicted_visible and frame._view_active:
                self._schedule_line_flush()
        self._update_content_actions()

    def _cancel_render(self) -> None:
        """取消旧代次的待绘制内容；采集原始缓存由调用方按操作语义处理。"""
        self._render_generation += 1
        self._cancel_tail_fit()
        self._frame._line_flush_timer.stop()
        self._rebuild_reading = None
        self._rebuild_remaining = 0
        self._fast_history = False
        self._slow_live = False

    def _cancel_tail_fit(self) -> None:
        """撤销尚未完成的末屏对齐，避免延迟排版覆盖后来的阅读操作。"""
        if self._tail_generation is not None:
            self._tail_generation = None
            self._tail_timer.stop()

    def _can_fit_tail(self) -> bool:
        frame = self._frame
        return (
            not frame._closing and frame._view_active and frame._rendered_count > 0
            and not frame._pending_count and not frame._pending_evicted_visible
            and frame.wrap_action.isChecked() and frame.follow_action.isChecked()
            and frame.output.isVisible() and not frame.output.verticalScrollBar().isSliderDown()
            and not frame.search.query and not frame.output.textCursor().hasSelection()
        )

    def _request_tail_fit(self) -> None:
        """只为排空后的最新一批保留一个请求，换行和恢复跟随也复用同一计时器。"""
        if self._can_fit_tail():
            self._tail_generation = self._render_generation
            self._tail_attempts = 0
            self._tail_timer.start(0)

    @Slot()
    def _fit_wrapped_tail(self) -> None:
        """Qt 按需排版，滚到旧上限后还可能露出未排版的长段。每轮只校准一次。"""
        frame = self._frame
        if self._tail_generation != self._render_generation or not self._can_fit_tail():
            self._cancel_tail_fit()
            return
        output = frame.output
        bar = output.verticalScrollBar()
        self._tail_attempts += 1
        frame._updating_output = True
        try:
            bar.setValue(bar.maximum())
            # 只读取末字符矩形，不移动用户光标。读取本身也可能改变滚动上限。
            cursor = QTextCursor(output.document())
            cursor.movePosition(QTextCursor.MoveOperation.End)
            rect = output.cursorRect(cursor)
            visible = rect.top() >= 0 and rect.bottom() < output.viewport().height()
        finally:
            frame._updating_output = False
        if (self._tail_generation == self._render_generation
                and self._tail_attempts < self._TAIL_FIT_LIMIT
                and (not visible or bar.value() != bar.maximum())):
            self._tail_timer.start(0)
        else:
            self._cancel_tail_fit()

    def _take_over_reading(self) -> None:
        """手动滚动、选择和查找均以当前操作为准，不再恢复旧视口。"""
        self._cancel_tail_fit()
        self._rebuild_reading = None
        self._wrapped_line = None

    def _capture_rebuild_reading(self):
        """以记录身份保存筛选前的阅读点；相同文本的日志仍是不同记录。"""
        output = self._frame.output
        frame = self._frame
        evicted = self._frame._pending_evicted_visible

        def endpoint(cursor):
            index = cursor.blockNumber() - evicted
            if 0 <= index < frame._rendered_count:
                return frame.entries.visible_id(index), cursor.positionInBlock()
            return None

        cursor = output.textCursor()
        anchor = QTextCursor(cursor)
        anchor.setPosition(cursor.anchor())
        block = output.firstVisibleBlock()
        return {
            "top": endpoint(QTextCursor(block)),
            "line_offset": max(0, output.verticalScrollBar().value() - block.firstLineNumber()),
            "vertical": output.verticalScrollBar().value(),
            "horizontal": output.horizontalScrollBar().value(),
            "cursor": endpoint(cursor),
            "anchor": endpoint(anchor),
        }

    def _restore_rebuild_reading(self) -> None:
        """分片重建尚未到达阅读点时保留目标，用户主动滚动或选择后停止恢复。"""
        reading = self._rebuild_reading
        if reading is None:
            return
        output = self._frame.output

        def mapped(endpoint):
            if endpoint is None:
                return None
            row = self._frame.entries.position(endpoint[0])
            if row is None or row >= self._frame._rendered_count:
                return None
            return row + self._frame._pending_evicted_visible, endpoint[1]

        def position(point):
            if point is None:
                return None
            block = output.document().findBlockByNumber(point[0])
            return block.position() + min(point[1], block.length() - 1)

        # 先准备全部端点再计算绝对位置。载入较早的行会移动后面光标的 UTF-16 偏移。
        current, anchor = mapped(reading["cursor"]), mapped(reading["anchor"])
        following = self._frame.follow_btn.isChecked()
        top = None if following else mapped(reading["top"])
        if output.windowed is not None:
            for endpoint in (anchor, current, top):
                if endpoint is not None:
                    output.ensure_rows(endpoint[0])
        cursor_position, anchor_position = position(current), position(anchor)
        if cursor_position is not None and anchor_position is not None:
            cursor = QTextCursor(output.document())
            cursor.setPosition(anchor_position)
            cursor.setPosition(cursor_position, QTextCursor.MoveMode.KeepAnchor)
            output.setTextCursor(cursor)
        vertical = output.verticalScrollBar()
        if self._frame.follow_btn.isChecked():
            vertical.setValue(vertical.maximum())
        else:
            if top is None:
                vertical.setValue(reading["vertical"])
            else:
                block = output.document().findBlockByNumber(top[0])
                self._show_reading_line(block, reading["line_offset"])
        output.horizontalScrollBar().setValue(reading["horizontal"])

    def _show_reading_line(self, block, offset: int) -> None:
        """字号或窗口宽度改变后，段内偏移最多落在原记录的最后一行。"""
        output = self._frame.output
        if offset:
            output.document().documentLayout().blockBoundingRect(block)
            offset = min(offset, max(0, block.lineCount() - 1))
        output.verticalScrollBar().setValue(block.firstLineNumber() + offset)

    @Slot()
    def _on_output_selection(self) -> None:
        """分片间的用户选择优先于筛选开始时保存的旧选区。"""
        if not self._frame._updating_output:
            self._frame.search.manual_scroll()
            self._take_over_reading()

    def _update_content_actions(self, has_visible_content: bool | None = None):
        """按已知可见状态更新动作，避免复制整份日志文档。"""

        if has_visible_content is None:
            has_visible_content = bool(self._frame.entries.visible_count())
        self._frame.clear_action.setEnabled(bool(self._frame.entries) or has_visible_content)
        search = self._frame.search
        search.refresh()
        self._frame.export_action.setEnabled(
            has_visible_content and not self._export_in_progress and not search.indexing
            and (not search.query or search.total > 0)
        )
        self._refresh_empty_hint()
        self._refresh_reading_status()

    def _set_empty_capture_state(self, state: str) -> None:
        """只更新正文空态，不改变按钮准入、后台采集或停止屏障。"""
        self._empty_capture_state = state
        self._refresh_empty_hint()

    def _capture_released(self) -> None:
        """资源释放后收口等待提示，失败原因保留到下一次启动。"""
        self._pending_capture = None
        if self._empty_capture_state not in ("idle", "start_failed", "failed"):
            self._empty_capture_state = "stopped"
        self._refresh_empty_hint()

    def _empty_hint(self) -> tuple[str, str]:
        state = self._empty_capture_state
        if state == "cleanup_pending":
            return tr("仍在等待采集结束"), tr("后台任务尚未完成清理，请稍候。")
        if state == "stopping":
            return tr("正在停止采集"), tr("完成后可以重新开始采集。")
        if state in ("start_failed", "failed"):
            title = tr("日志采集启动失败") if state == "start_failed" else tr("日志采集意外结束")
            if self._startup_hint:
                return title, self._startup_hint
            detail = (
                tr("正在清理本次采集，请稍候。") if self._frame.worker is not None
                else tr("请检查设备连接，再点击上方「开始」重试。")
            )
            return title, detail
        if not self._frame._device_connected:
            detail = (
                tr("请检查设备连接，可点击上方「停止」结束本次采集。")
                if state in ("starting", "running") else tr("请连接当前设备后再开始采集。")
            )
            return tr("设备未连接"), detail
        if state == "starting":
            return tr("正在启动日志采集"), tr("正在准备日志流，请稍候。")
        if state == "running":
            if self._empty_filter_wait == "waiting":
                return (
                    tr("正在等待目标应用启动"),
                    tr("请在设备上打开目标应用，随后会自动显示日志。"),
                )
            if self._empty_filter_wait == "retrying":
                return (
                    tr("正在重试应用查询"),
                    tr("暂时无法获取应用进程，重试期间仅等待该应用的日志。"),
                )
            if self._empty_filter_wait == "switching":
                return tr("正在切换应用过滤"), tr("正在等待当前过滤条件下的新日志。")
        if self._ios_process and (self._frame.entries or state == "running"):
            return tr("当前条件下暂无日志"), tr("可调整进程名或日志等级。")
        if self._frame.entries:
            detail = (
                tr("可调整日志等级，或等待符合条件的新日志。") if state == "running"
                else tr("可调整日志等级查看已有记录。")
            )
            return tr("当前条件下暂无日志"), detail
        if state == "running":
            detail = (
                tr("已清空显示，采集仍在继续。") if self._empty_cleared
                else tr("采集正在运行，新日志到达后会显示在这里。")
            )
            return tr("正在等待新日志"), detail
        if not self._frame._device_selected:
            return tr("尚未选择操作设备"), tr("请在顶部设备列表中勾选当前设备。")
        if state == "stopped":
            return tr("采集已停止"), tr("点击上方「开始」启动新的采集。")
        if self._frame.ios_udid is not None:
            return tr("准备采集设备日志"), tr("点击开始采集，读取当前设备日志")
        return tr("准备采集设备日志"), tr("点击上方「开始」，应用可留空以查看全部日志。")

    def _refresh_empty_hint(self) -> None:
        """提示不写入日志文档；有正文时隐藏，不影响导出、选区和阅读位置。"""
        if self._frame._closing:
            return
        output = self._frame.output
        # 头部淘汰可能独占一片；已有待绘制记录时不能短暂显示“暂无日志”。
        empty = output.document().isEmpty() and not self._frame._pending_count
        text = "\n".join(self._empty_hint()) if empty else ""
        if output.placeholderText() != text:
            output.setPlaceholderText(text)
            output.setAccessibleDescription(text)

    def _refresh_reading_status(self):
        """阅读状态与采集状态分开，计数按批次更新而不复制日志正文。"""
        message = tr("缓存 {count} / {limit} 行").format(
            count=len(self._frame.entries), limit=self._frame.MAX_BUFFER
        )
        if not self._frame.follow_btn.isChecked():
            message += tr(" · 已暂停跟随（{count} 行新日志）").format(
                count=self._frame._unseen_lines
            )
        hint = tr("仅保留最近 {limit} 行原始日志，超出后移除最旧记录；导出保存当前筛选结果").format(
            limit=self._frame.MAX_BUFFER,
        )
        ring = self._frame.cache_ring
        ring.setRange(0, self._frame.MAX_BUFFER)
        count = len(self._frame.entries)
        if ring.value() != count:
            # QProgressBar 跨过像素阈值时会同步刷新整个窗口的脏区，连带正文在本批中途
            # 排版。只让圆环延后绘制，数值与信号仍立即交付，恢复更新时小批次也会重绘。
            enabled = ring.updatesEnabled()
            if enabled:
                ring.setUpdatesEnabled(False)
            try:
                ring.setValue(count)
            finally:
                if enabled:
                    ring.setUpdatesEnabled(True)
        ring.setToolTip(f"{message}\n{hint}")
        ring.setAccessibleDescription(ring.toolTip())

    @Slot(int)
    def _on_output_scroll(self, _value):
        """手动上翻暂停跟随；程序追加和重排不改变用户的阅读选择。"""
        if self._frame._updating_output or self._frame._closing:
            return
        self._take_over_reading()
        bar = self._frame.output.verticalScrollBar()
        follow = bar.value() == bar.maximum()
        self._frame.search.manual_scroll(follow=follow)
        self._frame.follow_action.setChecked(follow)
        if follow:
            self._frame._unseen_lines = 0
        self._refresh_reading_status()

    @Slot()
    def _toggle_follow(self):
        """跟随只控制阅读位置，不停止设备采集或日志缓冲。"""
        self._take_over_reading()
        follow = self._frame.follow_btn.isChecked()
        self._frame.search.manual_scroll(follow=follow)
        if follow:
            self._frame._unseen_lines = 0
            bar = self._frame.output.verticalScrollBar()
            self._frame._updating_output = True
            try:
                bar.setValue(bar.maximum())
            finally:
                self._frame._updating_output = False
            self._request_tail_fit()
        self._refresh_reading_status()

    def _submit_package_filter(self):
        """只在用户按 Enter 后提交输入框内容，并使手动输入覆盖未完成的自动查询。"""

        self._frame._package_filter_revision += 1
        package_worker = self._frame._pkg_worker
        if package_worker is not None and package_worker.isRunning():
            package_worker.requestInterruption()
            # 断开后仍用提交代次拒绝已排队的结果，finished 必须保留到线程真正退出。
            if isinstance(package_worker, CurrentPackageWorker):
                self._frame._disconnect_pkg_worker(package_worker, keep_finished=True)
            else:
                safe_disconnect(package_worker.package_ready, self._frame._on_current_pkg)
        self._apply_package_filter(self._frame.pkg_input.text())

    def _apply_package_filter(self, package: str):
        """把已提交的包名应用到当前 worker，或记录为下次启动配置。"""

        if self._frame._closing:
            return
        if self._frame.ios_udid is not None:
            self._apply_ios_process_filter(package)
            return
        requested = package.strip()
        if requested:
            try:
                requested = normalize_android_package(requested)
            except ValueError:
                self._frame.status_bar.setText(
                    tr("包名格式无效，请输入有效包名后按 Enter"), tr("包名无效"),
                )
                return
        if self._frame._logcat_stopping:
            message = (
                tr('应用过滤将在下次采集时生效：{value0}').format(value0=requested)
                if requested
                else tr("下次采集将显示全部设备日志")
            )
            self._frame.status_bar.setText(message, tr("下次生效"))
            return
        worker = self._frame.worker
        if worker is not None and worker.is_active():
            if not self._frame._can_operate_device():
                self._frame.status_bar.setText(
                    tr("请在顶部勾选并连接当前设备后切换应用过滤"), tr("请连接设备"),
                )
                return
            if worker.update_package(requested):
                self._empty_filter_wait = "switching"
                if self._pending_capture is None:
                    self._discard_pending_capture()
                else:
                    self._pending_capture = requested
                message = (
                    tr('正在切换应用过滤：{value0}').format(value0=requested)
                    if requested
                    else tr("正在显示全部设备日志")
                )
                self._frame.status_bar.setText(
                    message, tr("切换过滤") if requested else tr("全部日志"),
                )
            return
        message = (
            tr("应用过滤已就绪：{value0}").format(value0=requested)
            if requested
            else tr("将显示全部设备日志")
        )
        self._frame.status_bar.setText(message, tr("过滤已就绪"))

    def _valid_ios_process(self, text: str) -> str | None:
        try:
            return IOSLogWorker.normalize_filter(text)
        except ValueError:
            self._frame.status_bar.setText(tr("请输入有效的进程名"), tr("进程名无效"))
            return None

    def _apply_ios_process_filter(self, text: str) -> None:
        """同步实时流和历史显示的进程条件；已停止时仍可筛选和导出缓存。"""
        process = self._valid_ios_process(text)
        if process is None:
            return
        worker = self._frame.worker
        if worker is not None and worker.is_active() and not self._frame._logcat_stopping:
            if not self._frame._can_operate_device():
                self._frame.status_bar.setText(tr("请先勾选并连接当前设备"), tr("请连接设备"))
                return
            worker.update_package(process)
        if self._pending_capture is not None:
            self._pending_capture = process
        else:
            self._ios_process = process
            self._rebuild()
        self._frame.status_bar.setText(
            tr("正在筛选进程：{value0}").format(value0=process)
            if process else tr("正在显示全部设备日志"),
            tr("过滤生效") if process else tr("全部日志"),
        )

    # ── 操作 ────────────────────────────────────────────────────────────

    def _fetch_current_pkg(self):
        self._query_apps(list_apps=False)

    @Slot()
    def _fetch_ios_apps(self):
        self._query_apps(list_apps=True)

    def _query_apps(self, *, list_apps: bool):
        if self._frame._closing or self._frame._logcat_stopping:
            return
        if not self._frame._can_operate_device():
            self._frame.status_bar.setText(
                tr("请先勾选并连接当前设备，再获取当前应用"), tr("请连接设备"),
            )
            self._frame._sync_device_actions()
            return
        if self._frame._pkg_worker is not None or self._frame._app_picker is not None:
            return
        self._frame.status_bar.setText(
            tr("正在读取已安装应用…") if list_apps else tr("正在获取设备前台应用…"),
            tr("查询应用"),
        )
        self._frame.btn_get_pkg.setEnabled(False)
        if self._frame.ios_udid is not None:
            worker = IOSAppQueryWorker(self._frame.ios_udid, list_apps=list_apps)
            self._frame.choose_app_action.setEnabled(False)
        else:
            worker = CurrentPackageWorker(self._frame.device_ip)
        delivery = _WorkerDelivery(worker, self._frame)
        if isinstance(worker, IOSAppQueryWorker):
            worker.apps_ready.connect(delivery.apps)
            worker._dialog_apps_handler = delivery.apps
        worker._package_filter_revision = self._frame._package_filter_revision
        worker._dialog_package_handler = delivery.package
        worker._dialog_status_handler = delivery.query_status
        worker._dialog_finished_handler = delivery.query_finished
        worker.package_ready.connect(delivery.package)
        worker.status_changed.connect(delivery.query_status)
        worker.finished.connect(delivery.query_finished, Qt.ConnectionType.QueuedConnection)
        task_id = f"current-package-{uuid.uuid4()}"
        worker._supervisor_task_id = task_id
        try:
            self._frame._task_supervisor.supervisor.register(
                task_id,
                owner_id=self._frame._supervisor_owner_id,
                kind="current_package_probe",
                request_stop=worker.requestInterruption,
                wait=lambda timeout, _worker=worker: _worker.wait(max(0, ceil(timeout * 1000))),
                is_running=worker.isRunning,
            )
        except (RuntimeError, OSError, ValueError, TypeError) as error:
            logging.getLogger(__name__).warning("应用查询登记失败 error=%s", type(error).__name__)
            self._frame._disconnect_pkg_worker(worker)
            worker.deleteLater()
            self._frame._sync_device_actions()
            self._frame.status_bar.setText(tr("无法启动应用查询，请稍后重试"), tr("查询失败"))
            return
        self._frame._pkg_worker = worker
        start_checked(self, worker, lambda: self._query_not_started(worker))

    def _query_not_started(self, worker) -> None:
        frame = self._frame
        if frame._pkg_worker is not worker:
            return
        if not frame._closing and worker._package_filter_revision == frame._package_filter_revision:
            frame.status_bar.setText(tr("无法启动应用查询，请稍后重试"), tr("查询失败"))
        frame._on_pkg_worker_finished(worker)

    def _on_app_query_status(self, message: str) -> None:
        if self._frame.ios_udid is None:
            self._on_status(message)
            return
        detail = {
            "tools_missing": tr("缺少 ideviceinstaller，请安装后重试。"),
            "no_foreground": tr("请先在设备上打开目标应用，再获取当前应用。"),
            "frontmost_unavailable": tr("前台查询不可用，请检查 iOS 开发工具或从列表选择应用。"),
        }.get(message, tr("未能读取设备应用，请检查 USB 连接及设备信任状态。"))
        self._frame.status_bar.setText(detail, tr("查询失败"))

    def _show_ios_apps(self, apps) -> None:
        frame = self._frame
        if not frame.isVisible():
            return
        if not apps:
            frame.status_bar.setText(tr("未找到可筛选的应用"), tr("未找到应用"))
            return
        field = frame.pkg_input
        width = min(max(300, field.width()), max(220, frame.window().width() - 40), 530)
        picker = IOSAppPicker(apps, width=width, height=min(360, max(200, frame.height() - 80)))
        popup = Flyout.make(picker, field, frame, FlyoutAnimationType.DROP_DOWN,
                            isMacInputMethodEnabled=True)
        frame._app_picker = popup
        picker.chosen.connect(frame._on_ios_app_chosen)
        picker.dismissed.connect(popup.close)
        popup.closed.connect(frame._on_app_picker_closed)
        picker.search.setFocus()
        frame.status_bar.setText(tr("选择应用后按其进程名筛选日志"), tr("选择应用"))

    def _start(self):
        from . import page as _live_logcat

        # 线程报告结束后仍可能在等待原生收尾，不能覆盖旧会话的归属。
        if self._frame.worker is not None:
            return
        if not self._frame._can_operate_device():
            self._frame.status_bar.setText(
                tr("请先勾选并连接当前设备，再开始采集"), tr("请连接设备"),
            )
            self._frame._set_running_actions(False)
            self._refresh_empty_hint()
            return
        pkg = self._frame.pkg_input.text().strip()
        self._startup_hint = ""
        if self._frame.ios_udid is not None:
            process = self._valid_ios_process(pkg)
            if process is None:
                self._startup_hint = tr("请输入有效的进程名")
                self._set_empty_capture_state("start_failed")
                return
            pkg = process
            worker = IOSLogWorker(self._frame.ios_udid, package=process)
        else:
            if pkg:
                try:
                    pkg = normalize_android_package(pkg)
                except ValueError:
                    self._startup_hint = tr("包名格式无效，请输入有效包名后按 Enter")
                    self._frame.status_bar.setText(self._startup_hint, tr("包名无效"))
                    self._set_empty_capture_state("start_failed")
                    return
            worker = _live_logcat.LogcatWorker(self._frame.device_ip, package=pkg)
        task_id = f"live-logcat-{uuid.uuid4()}"
        delivery = _WorkerDelivery(worker, self._frame)
        lines_handler = delivery.lines
        dropped_handler = delivery.dropped
        status_handler = delivery.status
        ended_handler = delivery.terminated
        finished_handler = delivery.finished
        worker._dialog_lines_handler = lines_handler
        worker._dialog_dropped_handler = dropped_handler
        worker._dialog_status_handler = status_handler
        worker._dialog_ended_handler = ended_handler
        worker._dialog_finished_handler = finished_handler
        worker._supervisor_task_id = task_id
        connection_type = Qt.ConnectionType.QueuedConnection
        worker.lines_ready.connect(lines_handler, connection_type)
        worker.dropped_ready.connect(dropped_handler, connection_type)
        worker.status_changed.connect(status_handler, connection_type)
        worker.terminated.connect(ended_handler, connection_type)
        worker.finished.connect(finished_handler, connection_type)
        try:
            self._frame._task_supervisor.supervisor.register(
                task_id,
                owner_id=self._frame._supervisor_owner_id,
                kind="live_logcat",
                request_stop=worker.request_stop,
                wait=worker.wait_for_stop,
                is_running=worker.is_active,
                force_stop=worker.force_stop,
            )
        except Exception:
            self._frame.status_bar.setText(tr("无法启动日志任务，请稍后重试"), tr("启动失败"))
            self._set_empty_capture_state("start_failed")
            self._frame._disconnect_worker(worker)
            worker.deleteLater()
            return
        self._pending_capture = pkg
        self._empty_filter_wait = ""
        self._empty_cleared = False
        self._set_empty_capture_state("starting")
        self._frame.worker = worker
        self._frame._supervisor_task_id = task_id
        self._frame._logcat_stop_result = None
        self._frame._capture_terminated = False
        self._frame._set_running_actions(True)
        self._frame.status_bar.setText(tr("正在启动日志采集…"), tr("启动中"))
        try:
            worker.start()
        except (RuntimeError, OSError) as exc:
            self._abort_start(worker, type(exc).__name__)
        else:
            if not worker.isRunning() and not worker.isFinished():
                # 在下一轮复核原对象，避免把已经快速结束且终态排队中的线程当作未启动。
                QTimer.singleShot(0, self, lambda: self._abort_start(worker))

    def _abort_start(self, worker: LogcatWorker, error_type: str = "") -> None:
        """撤销未启动的采集。若抛错前线程已启动，则仍由监督器异步停止并等待释放。"""
        frame = self._frame
        if frame.worker is not worker:
            return
        if not error_type and (worker.isRunning() or worker.isFinished()):
            return
        worker.abandon_unstarted()
        frame._on_worker_terminated(
            worker, LogcatTermination(LogcatTerminationKind.START_FAILED, error_type=error_type),
        )
        if worker.is_active():
            frame._set_running_actions(True, stopping=True)
            frame._task_supervisor.stop_async(frame._supervisor_task_id)
        if not worker.isRunning():
            frame._on_worker_finished(worker)

    def _stop(self):
        if self._frame._logcat_stopping and not self._frame._can_retry_stop():
            return
        if self._frame.worker and self._frame._supervisor_task_id:
            self._frame._logcat_stop_result = None
            self._frame.status_bar.setText(tr("正在停止采集…"), tr("停止中"))
            self._frame._set_running_actions(True, stopping=True)
            self._set_empty_capture_state("stopping")
            self._frame._task_supervisor.stop_async(self._frame._supervisor_task_id)

    def _reset_content(self):
        self._cancel_render()
        self._wrapped_line = None
        self._frame.entries.clear()
        self._apply_store_filter()
        self._frame._rendered_count = 0
        self._frame._pending_evicted_visible = 0
        self._frame.output.clear()
        self._frame.search.reindex()
        self._frame.follow_action.setChecked(True)
        self._frame._unseen_lines = 0

    def _clear(self):
        self._reset_content()
        self._empty_cleared = True
        self._frame.status_bar.setText(tr("已清空日志；运行中的采集会继续"), tr("已清空"))
        self._update_content_actions(False)

    def _toggle_wrap(self):
        output = self._frame.output
        reading_block = output.firstVisibleBlock()
        follow_tail = self._frame.follow_btn.isChecked()
        # 切换模式时 Qt 会先把尾部光标滚入视口。必须在此之前保存记录、反向选区及段内行。
        self._cancel_tail_fit()
        reading = self._rebuild_reading or self._capture_rebuild_reading()
        top = reading["top"]
        wrapped = self._frame.wrap_action.isChecked()
        offset = 0
        if wrapped:
            if top and self._wrapped_line and self._wrapped_line[0] == top[0]:
                offset = self._wrapped_line[1]
            self._wrapped_line = None
        elif top and not follow_tail:
            self._wrapped_line = (top[0], reading["line_offset"])
        reading["horizontal"] = 0
        reading["line_offset"] = offset
        self._frame._updating_output = True
        try:
            self._apply_wrap()
            if (output.windowed is not None or (
                not wrapped and output.document().characterCount() >= LogWindow.CHAR_LIMIT
            )):
                self._rebuild_reading = reading
                self._rebuild(force=True)
                return
            bar = output.verticalScrollBar()
            if follow_tail:
                bar.setValue(bar.maximum())
                self._request_tail_fit()
            elif reading_block.isValid():
                self._show_reading_line(reading_block, offset)
            # Qt 重排会自动显露追加日志留下的尾部光标；完成重排后恢复阅读位置，保留选区。
            output.horizontalScrollBar().setValue(0)
        finally:
            self._frame._updating_output = False

    def _apply_wrap(self):
        if self._frame.wrap_btn.isChecked():
            # 无文档边距时长串排版可能残留数像素范围；换行模式不显示横向滚动条。
            self._frame.output.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            self._frame.output.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
            self._frame.status_bar.setText(tr("已开启自动换行"), tr("换行已开"))
        else:
            self._frame.output.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
            self._frame.output.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
            # 关闭换行后 Qt 可能只重排可见块，文档已变宽但横向滚动范围仍为零。
            # 同步实际宽度，让后续查找能把长行中间的命中滚入视口。
            output = self._frame.output
            layout = output.document().documentLayout()
            size = layout.documentSize()
            known_width = output.viewport().width() + output.horizontalScrollBar().maximum()
            if size.width() > known_width + 1:
                layout.documentSizeChanged.emit(size)
            self._frame.status_bar.setText(
                tr("已关闭自动换行，可横向滚动查看完整日志"), tr("换行已关"),
            )

    def visible_lines(self) -> tuple[str, ...]:
        """冻结导出范围，含待绘制记录。查找时每个命中行只保存一次。"""
        return self._frame.search.matching_lines()

    def _export(self):
        from core.settings_manager import AppSettings

        if not self._can_export() or self._frame.search.indexing:
            return
        # 文件选择期间仍会收到采集批次，先冻结匹配行，避免旧记录被挤出缓存。
        lines = self._frame.entries.export_snapshot()
        save_dir = AppSettings.instance().save_directory
        source = "ios_syslog" if self._frame.ios_udid is not None else "logcat"
        name = f"{source}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.txt"
        fp, _ = QFileDialog.getSaveFileName(
            self._frame,
            tr("导出日志"),
            os.path.join(save_dir, name),
            tr("文本文件 (*.txt);;所有文件 (*)"),
        )
        if not fp or not self._can_export():
            return
        self.launch_export(LogcatExportWorker(lines, fp, self._frame), fp)

    def launch_export(self, worker, fp: str) -> None:
        """所有文件写入共用单任务准入、线程回收和应用关闭屏障。"""
        if not self._can_export():
            worker.deleteLater()
            return
        worker.completed.connect(self._frame._on_export_completed)
        worker.finished.connect(self._frame._on_export_finished)
        self._export_worker = worker
        self._export_path = fp
        self._export_in_progress = True
        self._frame.status_bar.setText(tr("导出中"))
        self._frame.reports.export_state_changed(True)
        self._update_content_actions()
        try:
            self.register_shutdown_tasks(
                self._frame._task_supervisor.supervisor,
                owner_id=self._frame._supervisor_owner_id,
                task_prefix=f"{self._frame._supervisor_owner_id}-{uuid.uuid4()}",
            )
        except (RuntimeError, OSError, ValueError, TypeError) as error:
            logging.getLogger(__name__).warning("日志导出登记失败 error=%s", type(error).__name__)
            self._export_not_started(worker)
        else:
            start_checked(self, worker, lambda: self._export_not_started(worker))

    def _export_not_started(self, worker) -> None:
        if self._export_worker is not worker:
            return
        self._on_export_finished()
        self._on_export_completed(False, tr("无法启动日志任务，请稍后重试"))

    def _can_export(self) -> bool:
        """模态文件框前后均复核页面生命期，关闭后禁止新增本地任务。"""
        frame = self._frame_ref()
        return bool(
            frame is not None and is_qobject_alive(frame)
            and not frame._closing and not frame._close_pending and not frame._close_ready
            and not self._export_in_progress
        )

    @staticmethod
    def _export_joined(worker, timeout: float = 0.0) -> bool:
        """仅以原生线程 join 成功作为导出资源完成条件。"""
        if not is_qobject_alive(worker):
            return True
        return bool(worker.wait(max(0, ceil(timeout * 1000))))

    def register_shutdown_tasks(self, supervisor, *, owner_id: str, task_prefix: str):
        """将当前导出纳入现有关闭监督；同一监督器只登记一次。"""
        worker = self._export_worker
        if worker is None:
            return ()
        for registered, task_id in self._export_registrations:
            if registered is supervisor:
                return (task_id,)
        task_id = f"{task_prefix}-logcat-export"
        supervisor.register(
            task_id, owner_id=owner_id, kind="logcat_export",
            request_stop=worker.requestInterruption,
            wait=lambda timeout: LiveLogcatStream._export_joined(worker, timeout),
            is_running=lambda: not LiveLogcatStream._export_joined(worker),
        )
        self._export_registrations.append((supervisor, task_id))
        return (task_id,)

    def _release_export_worker(self) -> bool:
        """保留线程和监督归属直到 join 成功，不能以 finished 信号提前销毁。"""
        worker = self._export_worker
        if worker is None:
            return True
        if not self._export_joined(worker):
            return False
        for supervisor, task_id in self._export_registrations:
            supervisor.unregister(task_id)
        self._export_registrations.clear()
        self._export_worker = None
        self._export_in_progress = False
        self._frame.reports.export_state_changed(False)
        if hasattr(worker, "completed"):
            safe_disconnect(worker.completed, self._frame._on_export_completed)
        safe_disconnect(worker.finished, self._frame._on_export_finished)
        worker.deleteLater()
        return True

    def _on_export_completed(self, success: bool, message: str) -> None:
        try:
            frame = self._frame
        except RuntimeError:
            return
        if not is_qobject_alive(frame) or frame._closing:
            return
        if success:
            if message:
                title = tr("部分导出完成")
                frame.status_bar.setText(title)
                FluentMessageBox.warning(frame, title, message)
                return
            frame.status_bar.setText(
                tr('日志已导出：{value0}').format(
                    value0=os.path.basename(self._export_path),
                ),
                tr("已导出"),
            )
            frame.reports.notify_success(tr("导出完成"), self._export_path)
            return
        if message == "已取消导出":
            frame.status_bar.setText(tr("已取消导出"), tr("已取消"))
            return
        title = tr("日志导出失败")
        frame.status_bar.setText(title)
        FluentMessageBox.critical(frame, title, message)

    def _on_export_finished(self, expected=None) -> None:
        frame = self._frame_ref()
        if frame is None or not is_qobject_alive(frame):
            return
        worker = self._export_worker
        if worker is None or (expected is not None and worker is not expected):
            return
        if not self._release_export_worker():
            QTimer.singleShot(
                frame.CLEANUP_RECHECK_MS, frame, lambda: self._on_export_finished(worker),
            )
            return
        try:
            self._update_content_actions()
        except RuntimeError:
            pass
        try:
            frame = self._frame
        except RuntimeError:
            return
        if getattr(frame, "_closing", False) and getattr(frame, "_close_pending", False):
            frame._try_finalize_close("logcat_export_finished")

    def _sync_rows(self, removed: int, hits: int) -> None:
        """只有已经绘制的淘汰行需要从 Qt 文档移除，未绘制历史只扣除剩余行数。"""
        frame = self._frame
        if removed:
            self._cancel_tail_fit()
            drawn = min(frame._rendered_count, removed)
            frame._rendered_count -= drawn
            frame._pending_evicted_visible += drawn
            self._rebuild_remaining = max(0, self._rebuild_remaining - (removed - drawn))
        frame.search.changed(removed, hits)

    def resize_buffer(self, lines: int) -> None:
        """复用批量淘汰规则，保留仍在范围内的查找位置、选区和待绘制批次。"""
        frame = self._frame
        self._sync_rows(*frame.entries.resize(lines))
        frame.MAX_BUFFER = lines
        frame._unseen_lines = min(frame._unseen_lines, lines)
        output = frame.output
        document = output.document()
        previous = document.blockCount()
        bar = output.verticalScrollBar()
        block = output.firstVisibleBlock()
        offset = max(0, bar.value() - block.firstLineNumber())
        anchor = QTextCursor(block)
        frame._updating_output = True
        try:
            # 直接调低上限时 Qt 会逐块清理，数万行会阻塞设置页。先一次移除连续旧前缀。
            if previous > lines:
                trim = QTextCursor(document)
                trim.setPosition(
                    document.findBlockByNumber(previous - lines).position(),
                    QTextCursor.MoveMode.KeepAnchor,
                )
                trim.removeSelectedText()
            document.setMaximumBlockCount(lines)
            # 等级筛选或待绘制记录造成的剩余差额仍分批处理。
            removed = previous - document.blockCount()
            if removed:
                if output.windowed is not None:
                    output.windowed.sync(removed, previous - removed, 0, 0)
                output.levels = output.levels[removed:]
                frame._pending_evicted_visible = max(0, frame._pending_evicted_visible - removed)
                if frame.follow_action.isChecked():
                    bar.setValue(bar.maximum())
                else:
                    top = anchor.block().firstLineNumber() + offset if block.isValid() else 0
                    bar.setValue(top)
        finally:
            frame._updating_output = False
        if frame._pending_evicted_visible and not self._render_paused:
            self._schedule_line_flush()
        elif removed:
            self._request_tail_fit()
        self._update_content_actions()

    def _on_line(self, text: str, level: str, pid: int = 0):
        self._append_lines(((text, level, pid),))

    def _append_lines(self, lines, senders=()):
        """同一信号批次共用等级与动作状态，逐条保留淘汰、查找和选区所需的记录身份。"""
        frame = self._frame
        if frame._closing or not lines:
            return
        if frame.ios_udid is not None and not senders:
            senders = [ios_log_process(text) for text, _, _ in lines]
        self._empty_cleared = False
        self._sync_rows(*frame.entries.append(lines, senders))
        search = frame.search
        # 隐藏页面也必须在回执前反映最后一次淘汰，不能依靠下一次绘制修正导出状态。
        frame.export_action.setEnabled(
            bool(frame.entries.visible_count()) and not self._export_in_progress
            and not search.indexing and (not search.query or search.total > 0)
        )
        if frame._view_active:
            self._schedule_line_flush()
        frame.clear_action.setEnabled(True)

    def _on_lines(self, worker: LogcatWorker, batch: LogcatBatch):
        try:
            if (self._frame._closing or self._frame.worker is not worker
                    or self._frame._capture_terminated):
                return
            if batch.generation != worker.filter_generation:
                return
            lines, senders = batch.lines, batch.ios_processes
            if self._pending_capture is not None:
                first = batch.first_record
                if (self._frame._logcat_stopping or worker.cancel_requested
                        or first is None or not 0 <= first < len(lines)):
                    return
                # 不缓存无法确认归属的前缀。当前筛选代次的第一条真日志与随后的续行同时入页。
                if self._frame.ios_udid is not None:
                    self._ios_process = self._pending_capture
                self._pending_capture = None
                self._reset_content()
                lines, senders = lines[first:], senders[first:]
            if batch.dropped_before and not self._frame._logcat_stopping:
                self._frame.status_bar.setText(
                    tr("正在采集；高负载下已丢弃 {value0} 行日志").format(
                        value0=batch.dropped_before
                    ),
                    tr("已丢弃 {value0} 行").format(value0=batch.dropped_before),
                )
            self._append_lines(lines, senders)
        finally:
            worker.acknowledge_batch()

    def _on_dropped(self, worker: LogcatWorker, count: int):
        if (not self._frame._closing and self._frame.worker is worker
                and not self._frame._logcat_stopping and not self._frame._capture_terminated):
            self._frame.status_bar.setText(
                tr("正在采集；高负载下已丢弃 {value0} 行日志").format(value0=count),
                tr("已丢弃 {value0} 行").format(value0=count),
            )

    def _schedule_line_flush(self):
        frame = self._frame
        timer = frame._line_flush_timer
        pending = frame._pending_count
        # 首屏或已攒够一片时不再等完整合批周期。保留异步绘制，先让采集线程收到回执。
        if pending and (not frame._rendered_count or pending >= self.RENDER_BATCH_LINES):
            if timer.remainingTime() != 0:
                timer.start(0)
        elif not timer.isActive():
            timer.start(75)

    def _flush_pending_lines(self):
        self._frame._line_flush_timer.stop()
        if self._frame._closing or self._render_paused:
            return
        if not self._frame._pending_count and not self._frame._pending_evicted_visible:
            self._rebuild_reading = None
            self._update_content_actions()
            return
        generation = self._render_generation
        started = perf_counter()
        # 长行先让出首屏，后续恢复常规批量，避免反复排版拖慢整页。历史重绘另按耗时调节。
        budget = self.RENDER_BATCH_CHARS
        pending = self._frame._pending_count
        first_slice = not self._frame._rendered_count and not self._rebuild_remaining
        if self._frame.ios_udid is not None and self._frame._rendered_count < 100:
            # 长汉字首次越过屏高时 Qt 会同步测量整屏，拆开起始几片避免同帧反复排版。
            budget = 16 * 1024
        elif first_slice and pending:
            budget = 32 * 1024
        output = self._frame.output
        window = output.windowed
        limit = self.RENDER_BATCH_LINES
        if self._fast_history and self._rebuild_remaining >= 2 * limit:
            limit *= 2
        text = ""
        count = new_lines = 0
        char_count = 0
        # 淘汰也分片，先移除旧头部，避免 QTextDocument 的容量上限提前删除仍在阅读的记录。
        evicted = 0
        block = self._frame.output.document().firstBlock()
        while evicted < min(self._frame._pending_evicted_visible, self.RENDER_BATCH_LINES):
            size = block.length()
            if evicted and char_count + size > budget:
                break
            char_count += size
            evicted += 1
            block = block.next()
        self._frame._pending_evicted_visible -= evicted
        if window is not None and evicted:
            window.sync(evicted, window.size - evicted, 0, 0)
        if not self._frame._pending_evicted_visible:
            # 满容量时每片都可能淘汰旧记录。只在保留前缀已对齐后按新视图建立显示快照。
            if window is None:
                window = LogWindow.begin_if_needed(
                    output, self._frame, char_count, self.RENDER_BATCH_CHARS,
                    slow_live=self._slow_live,
                )
                if window is not None:
                    output.windowed = window
            remaining = max(0, budget - char_count)
            if window is not None and pending:
                # 未排版行只提交段落。已有淘汰或刚开页时仍限制首片大小。
                rows = min(pending, 2048 if window.size and not evicted else limit - evicted)
                count, text = window.append(rows, remaining, not evicted)
            else:
                count, text = self._frame.entries.display(
                    self._frame._rendered_count, limit - evicted, remaining, not evicted,
                )
            self._frame._rendered_count += count
            history = min(self._rebuild_remaining, count)
            self._rebuild_remaining -= history
            new_lines = count - history
        # 每片按行数和字符预算收口；超长单行独占一片而不截断，下一片经事件循环续排。
        horizontal_scroll = output.horizontalScrollBar()
        horizontal_position = horizontal_scroll.value()
        vertical_scroll = output.verticalScrollBar()
        vertical_position = vertical_scroll.value()
        follow_tail = self._frame.follow_btn.isChecked()
        if not follow_tail:
            reading_block = output.firstVisibleBlock()
            reading_anchor = QTextCursor(reading_block)
            reading_line_offset = max(0, vertical_position - reading_block.firstLineNumber())
        self._frame._updating_output = True
        try:
            if evicted:
                output.levels = output.levels[evicted:]
                cursor = QTextCursor(output.document())
                cursor.movePosition(QTextCursor.MoveOperation.Start)
                if evicted >= output.document().blockCount():
                    cursor.select(QTextCursor.SelectionType.Document)
                else:
                    cursor.movePosition(QTextCursor.MoveOperation.NextBlock,
                                        QTextCursor.MoveMode.KeepAnchor, evicted)
                cursor.removeSelectedText()
            if count:
                # 编辑块结束前可能预排末屏。只追加本次显示的等级，待淘汰行仍用旧快照。
                start = self._frame._rendered_count - count
                output.levels += self._frame.entries.levels(start, count)
                output.appendPlainText(text)
            if generation != self._render_generation:
                return
            # 不换行的历史片可直接恢复筛选锚点。换行时须先稳定当前片的可见行布局，
            # 否则延迟排版可能再次移动滚动条，打断尚未恢复的选区。
            if (self._rebuild_reading is None
                    or output.lineWrapMode() != QPlainTextEdit.LineWrapMode.NoWrap):
                if follow_tail:
                    if not self._frame.search.jump_ready:
                        vertical_scroll.setValue(vertical_scroll.maximum())
                else:
                    # 光标跟踪头部删除后的记录位置，不能只沿用淘汰前的滚动值。
                    vertical_scroll.setValue(
                        reading_anchor.block().firstLineNumber() + reading_line_offset
                        if reading_block.isValid() else 0
                    )
                horizontal_scroll.setValue(horizontal_position)
            self._restore_rebuild_reading()
            output.ensure_rows()
        finally:
            self._frame._updating_output = False
        if not follow_tail:
            self._frame._unseen_lines = min(
                self._frame.MAX_BUFFER, self._frame._unseen_lines + new_lines
            )
        self._update_content_actions()
        elapsed = perf_counter() - started
        self._fast_history = self._rebuild_remaining > 0 and elapsed < self._HISTORY_FAST_SECONDS
        self._slow_live = (
            window is None and follow_tail and new_lines > 0 and elapsed >= self._LIVE_SLOW_SECONDS
        )
        if self._frame._pending_count or self._frame._pending_evicted_visible:
            self._frame._line_flush_timer.start(0 if self._rebuild_remaining or first_slice else 1)
        else:
            self._rebuild_reading = None
            if generation == self._render_generation and follow_tail:
                self._request_tail_fit()

    def _on_status(self, msg: str):
        if self._frame._closing:
            return
        # 兼容 worker 现有的原始字符串信号，只为已知状态提供摘要；未知诊断保留原文。
        compact = {
            "正在启动日志采集…": tr("启动中"),
            "正在采集": tr("采集中"),
            "正在采集，显示全部设备日志": tr("采集中"),
            "应用进程查询失败，正在重试；过滤期间不会显示其他应用日志": tr("查询重试"),
            "正在等待目标应用启动；过滤期间不会显示其他应用日志": tr("等待应用"),
            "未找到前台应用，请在设备上打开应用后重试": tr("未找到应用"),
            "日志采集无法继续，请检查设备连接后重试": tr("采集异常"),
            "包名格式无效，请输入有效包名后按 Enter": tr("包名无效"),
        }.get(msg)
        if re.fullmatch(r"正在采集 · 应用过滤生效（\d+ 个进程）", msg):
            compact = tr("过滤生效")
        elif msg.startswith("查询前台应用失败："):
            compact = tr("查询失败")
        self._frame.status_bar.setText(tr(msg), compact)

    def _on_worker_status(self, worker: LogcatWorker, msg: str):
        if (not self._frame._closing and self._frame.worker is worker
                and not self._frame._logcat_stopping and not self._frame._capture_terminated):
            if msg == "正在启动日志采集…":
                self._empty_capture_state = "starting"
            elif msg == "日志采集无法继续，请检查设备连接后重试":
                self._empty_capture_state = "failed"
            elif msg == "正在等待目标应用启动；过滤期间不会显示其他应用日志":
                self._empty_capture_state = "running"
                self._empty_filter_wait = "waiting"
            elif msg == "应用进程查询失败，正在重试；过滤期间不会显示其他应用日志":
                self._empty_capture_state = "running"
                self._empty_filter_wait = "retrying"
            elif msg.startswith("正在采集"):
                self._empty_capture_state = "running"
                self._empty_filter_wait = ""
            self._refresh_empty_hint()
            self._on_status(msg)

    def _on_worker_terminated(self, worker: LogcatWorker, result: LogcatTermination):
        if (self._frame._closing or self._frame.worker is not worker
                or self._frame._capture_terminated):
            return
        # 已收到采集结束通知时只等线程释放，不能再向它提交停止请求。
        retry_enabled = self._frame._can_retry_stop()
        self._frame._capture_terminated = True
        # 终态后不会再有新批次。只提前已有的合批定时器，隐藏页仍在切回时绘制。
        timer = self._frame._line_flush_timer
        if not self._render_paused and timer.remainingTime() > 0:
            timer.start(0)
        if retry_enabled:
            self._frame._set_running_actions(True, stopping=True)
        # 监督器已报告停止结果后，晚到的线程终止信号不能倒退为“停止中”。
        if self._frame._logcat_stop_result is not None:
            return
        if result.kind is LogcatTerminationKind.CANCELLED:
            self._set_empty_capture_state("stopping")
            self._frame.status_bar.setText(tr("已请求停止采集"), tr("停止中"))
        elif result.kind is LogcatTerminationKind.START_FAILED:
            if self._frame.ios_udid is not None:
                self._startup_hint = (
                    tr("请安装 idevicesyslog，并确认 ADBLab 能找到该工具。")
                    if result.error_type == "FileNotFoundError"
                    else tr("请检查 USB 连接，在 iPhone 上解锁并信任此电脑后重试。")
                )
            self._set_empty_capture_state("start_failed")
            self._frame.status_bar.setText(
                self._startup_hint or tr("日志采集启动失败，请检查设备连接后重试"), tr("启动失败"),
            )
        else:
            self._set_empty_capture_state("failed")
            self._frame.status_bar.setText(
                tr("日志采集意外结束，请检查设备连接后重新开始"), tr("采集异常"),
            )
