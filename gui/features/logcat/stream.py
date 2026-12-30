"""提供 Logcat 过滤、内容更新、采集与日志摄入的流式控制器。"""

import logging
import os
import re
import uuid
import weakref
from collections import deque
from datetime import datetime
from math import ceil
from time import perf_counter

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
from .worker import (
    LEVEL_ORDER,
    CurrentPackageWorker,
    LogcatBatch,
    LogcatTermination,
    LogcatTerminationKind,
    LogcatWorker,
)


class LogcatExportWorker(DeviceLogExportWorker):
    """筛选文本与设备报告共用取消及原子写入协议。"""

    def __init__(self, text: str | tuple[str, ...], path: str, parent=None):
        # 兼容既有整段文本调用；空结果交给导出服务拒绝，避免把空串误算为一条日志。
        if isinstance(text, str):
            text = (text,) if text else ()
        super().__init__(ExportRequest("visible", visible=text), path, parent)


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
        # 与本页 iOS 原始记录严格同进同出，不按正文做键，重复日志仍有独立身份。
        self._ios_senders: deque[str] = deque()
        self._empty_filter_wait = ""
        self._empty_cleared = False
        self._render_generation = 0
        self._render_paused = False
        self._rebuild_reading = None
        self._rebuild_remaining = 0
        self._fast_history = False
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

    def _passes(self, level: str, text: str = "") -> bool:
        return self._matches(level, text, self._min_level())

    def _matches(self, level: str, text: str, minimum: int | None) -> bool:
        if minimum is not None and LEVEL_ORDER.get(level, -1) < minimum:
            return False
        if self._ios_process:
            return ios_log_process(text) == self._ios_process
        return True

    def _rebuild(self):
        if self._frame._closing:
            return
        minimum = self._min_level()
        entries = self._frame.entries
        process = self._ios_process
        if process:
            visible_entries = [
                entry for entry, sender in zip(entries, self._ios_senders, strict=True)
                if sender == process
                and (minimum is None or LEVEL_ORDER.get(entry[1], -1) >= minimum)
            ]
        elif minimum is None:
            visible_entries = list(entries)
        else:
            visible_entries = [
                entry for entry in entries if LEVEL_ORDER.get(entry[1], -1) >= minimum
            ]
        frame = self._frame
        rendered = frame._rendered_visible_entries
        delta = len(visible_entries) - len(rendered)
        # 只比较已稳定的文档。内容相同的两条日志仍可能属于不同进程或采集代次。
        reuse = (
            not self._render_paused and not frame._updating_output and not frame.search.indexing
            and not self._rebuild_remaining and self._rebuild_reading is None
            and not frame._pending_visible_entries and not frame._pending_visible_lines
            and not frame._pending_evicted_visible and not frame._line_flush_timer.isActive()
            and frame.output.blockCount() == max(1, len(rendered))
            and abs(delta) <= self.RENDER_BATCH_LINES
            and all(old is new for old, new in zip(rendered, visible_entries))
        )
        if reuse and delta == 0:
            self._update_content_actions()
            return
        reading = self._rebuild_reading or self._capture_rebuild_reading()
        # 仅保存阅读点和选区两端的位置，避免每绘制一片就重新扫描此前的全部记录。
        targets = {
            id(reading[key][0]) for key in ("top", "cursor", "anchor") if reading[key] is not None
        }
        reading["rows"] = {
            id(entry): row for row, entry in enumerate(visible_entries) if id(entry) in targets
        }
        reading["evicted"] = 0
        if reuse and self._patch_tail(visible_entries, delta, reading):
            return
        # 换掉旧队列前，查找器仍可按原记录身份换算新编号。
        self._frame.search.reindex(filtered=visible_entries)
        self._cancel_render()
        self._frame._pending_evicted_visible = 0
        self._frame._rendered_visible_entries.clear()
        self._frame._pending_visible_entries.extend(visible_entries)
        self._frame._pending_visible_lines.extend(entry[0] for entry in visible_entries)
        self._rebuild_remaining = len(visible_entries)
        self._rebuild_reading = reading
        output = self._frame.output
        self._frame._updating_output = True
        try:
            output.clear()
        finally:
            self._frame._updating_output = False
        self._frame._unseen_lines = 0
        self._flush_pending_lines()
        if self._render_paused:
            self._update_content_actions()

    def _patch_tail(self, visible, delta: int, reading) -> bool:
        """同一非空前缀仅修改一小片尾行。丢失阅读点、选区或当前命中时仍走完整重建。"""
        frame = self._frame
        output = frame.output
        rendered = frame._rendered_visible_entries
        if (not visible or not rendered
                or output.lineWrapMode() != QPlainTextEdit.LineWrapMode.NoWrap
                or output.verticalScrollBar().isSliderDown()
                or output.horizontalScrollBar().isSliderDown()):
            return False
        search = frame.search
        if delta > 0:
            tail = visible[-delta:]
            # 新行也要计算命中，长文本仍由可中断的分片索引负责。
            if sum(len(entry[0]) + 1 for entry in tail) > 16 * 1024:
                return False
            for entry in tail:
                search.append(entry)
                frame._pending_visible_entries.append(entry)
                frame._pending_visible_lines.append(entry[0])
            self._rebuild_remaining = delta
            self._rebuild_reading = reading
            frame._unseen_lines = 0
            self._flush_pending_lines()
            return True

        cursor = output.textCursor()
        top = reading["top"]
        if (not frame.follow_btn.isChecked() and (top is None or id(top[0]) not in reading["rows"])
                or search.current and search._row >= len(visible)):
            return False
        document = output.document()
        start = document.findBlockByNumber(len(visible)).position() - 1
        if (cursor.selectionEnd() > start and (cursor.hasSelection() or not cursor.atEnd())
                or document.characterCount() - start > self.RENDER_BATCH_CHARS):
            return False
        search.discard_tail(-delta)
        for _ in range(-delta):
            rendered.pop()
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
        discarded = set()
        while len(frame._pending_visible_entries) > self._rebuild_remaining:
            discarded.add(id(frame._pending_visible_entries.pop()))
            frame._pending_visible_lines.pop()
        if discarded:
            # 同一行文本可以多次出现，按记录身份同步清理原始缓存，防止筛选时复现。
            if self._ios_senders:
                self._ios_senders = deque(
                    sender for row, sender in zip(frame.entries, self._ios_senders, strict=True)
                    if id(row) not in discarded
                )
            frame.entries = deque(
                (entry for entry in frame.entries if id(entry) not in discarded),
                maxlen=frame.MAX_BUFFER,
            )
            frame.search.discard_tail(len(discarded))
        if not self._rebuild_remaining:
            self._cancel_render()
            if frame._pending_evicted_visible and frame._view_active:
                self._schedule_line_flush()
        self._update_content_actions()

    def _cancel_render(self) -> None:
        """取消旧代次的待绘制内容；采集原始缓存由调用方按操作语义处理。"""
        self._render_generation += 1
        self._frame._line_flush_timer.stop()
        self._frame._pending_visible_lines.clear()
        self._frame._pending_visible_entries.clear()
        self._rebuild_reading = None
        self._rebuild_remaining = 0
        self._fast_history = False

    def _capture_rebuild_reading(self):
        """以记录身份保存筛选前的阅读点；相同文本的日志仍是不同记录。"""
        output = self._frame.output
        entries = self._frame._rendered_visible_entries
        evicted = self._frame._pending_evicted_visible

        def endpoint(cursor):
            index = cursor.blockNumber() - evicted
            return (entries[index], cursor.positionInBlock()) if 0 <= index < len(entries) else None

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

        def position(endpoint):
            if endpoint is None:
                return None
            row = reading["rows"].get(id(endpoint[0]), -1) - reading["evicted"]
            if not 0 <= row < len(self._frame._rendered_visible_entries):
                return None
            block = output.document().findBlockByNumber(row + self._frame._pending_evicted_visible)
            return block.position() + min(endpoint[1], block.length() - 1)

        cursor_position = position(reading["cursor"])
        anchor_position = position(reading["anchor"])
        if cursor_position is not None and anchor_position is not None:
            cursor = QTextCursor(output.document())
            cursor.setPosition(anchor_position)
            cursor.setPosition(cursor_position, QTextCursor.MoveMode.KeepAnchor)
            output.setTextCursor(cursor)
        vertical = output.verticalScrollBar()
        if self._frame.follow_btn.isChecked():
            vertical.setValue(vertical.maximum())
        else:
            top_position = position(reading["top"])
            if top_position is None:
                vertical.setValue(reading["vertical"])
            else:
                cursor = QTextCursor(output.document())
                cursor.setPosition(top_position)
                vertical.setValue(cursor.block().firstLineNumber() + reading["line_offset"])
        output.horizontalScrollBar().setValue(reading["horizontal"])

    @Slot()
    def _on_output_selection(self) -> None:
        """分片间的用户选择优先于筛选开始时保存的旧选区。"""
        if not self._frame._updating_output:
            self._frame.search.manual_scroll()
            self._rebuild_reading = None

    def _update_content_actions(self, has_visible_content: bool | None = None):
        """按已知可见状态更新动作，避免复制整份日志文档。"""

        if has_visible_content is None:
            has_visible_content = bool(
                self._frame._rendered_visible_entries or self._frame._pending_visible_entries
            )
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
        empty = output.document().isEmpty() and not self._frame._pending_visible_entries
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
            ring.setValue(count)
            # 无动画 Fluent 圆环只写入数值；显式排队重绘避免原生进度阈值漏掉小批更新。
            ring.update()
        ring.setToolTip(f"{message}\n{hint}")
        ring.setAccessibleDescription(ring.toolTip())

    @Slot(int)
    def _on_output_scroll(self, _value):
        """手动上翻暂停跟随；程序追加和重排不改变用户的阅读选择。"""
        if self._frame._updating_output or self._frame._closing:
            return
        self._rebuild_reading = None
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
        follow = self._frame.follow_btn.isChecked()
        self._frame.search.manual_scroll(follow=follow)
        if follow:
            self._frame._unseen_lines = 0
            self._frame.output.verticalScrollBar().setValue(
                self._frame.output.verticalScrollBar().maximum()
            )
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
        self._frame.entries.clear()
        self._ios_senders.clear()
        self._frame._rendered_visible_entries.clear()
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
        self._frame._updating_output = True
        try:
            self._apply_wrap()
            bar = output.verticalScrollBar()
            if follow_tail:
                bar.setValue(bar.maximum())
            elif reading_block.isValid():
                bar.setValue(reading_block.firstLineNumber())
            # Qt 重排会自动显露追加日志留下的尾部光标；完成重排后恢复阅读位置，保留选区。
            output.horizontalScrollBar().setValue(0)
            if self._rebuild_reading is not None:
                self._rebuild_reading["horizontal"] = 0
                self._rebuild_reading["line_offset"] = 0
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
        lines = self.visible_lines()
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

    def _evict_oldest(self):
        """按记录身份同步移除缓存、可见队列和查找索引中的同一条记录。"""
        frame = self._frame
        oldest = frame.entries.popleft()
        if self._ios_senders:
            self._ios_senders.popleft()
        rendered = frame._rendered_visible_entries
        pending = frame._pending_visible_entries
        if rendered and rendered[0] is oldest:
            rendered.popleft()
            frame._pending_evicted_visible += 1
        elif pending and pending[0] is oldest:
            pending.popleft()
            frame._pending_visible_lines.popleft()
            self._rebuild_remaining = max(0, self._rebuild_remaining - 1)
        else:
            return
        if self._rebuild_reading is not None:
            # 已绘制和待绘制的记录共用同一份筛选快照，只有可见记录淘汰才改变行号。
            self._rebuild_reading["evicted"] += 1
        frame.search.evict()

    def resize_buffer(self, lines: int) -> None:
        """复用逐行淘汰规则，保留仍在范围内的查找位置、选区和待绘制批次。"""
        frame = self._frame
        while len(frame.entries) > lines:
            self._evict_oldest()
        frame.MAX_BUFFER = lines
        frame.entries = deque(frame.entries, maxlen=lines)
        frame._pending_visible_lines = deque(frame._pending_visible_lines, maxlen=lines)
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
        self._update_content_actions()

    def _on_line(self, text: str, level: str, pid: int = 0):
        self._append_lines(((text, level, pid),))

    def _append_lines(self, lines, senders=()):
        """同一信号批次共用等级与动作状态，逐条保留淘汰、查找和选区所需的记录身份。"""
        frame = self._frame
        if frame._closing or not lines:
            return
        if not isinstance(frame.entries, deque):
            frame.entries = deque(frame.entries, maxlen=frame.MAX_BUFFER)
        entries, limit = frame.entries, frame.MAX_BUFFER
        pending, texts = frame._pending_visible_entries, frame._pending_visible_lines
        search = frame.search
        minimum, process = self._min_level(), self._ios_process
        ios = frame.ios_udid is not None
        active = getattr(frame, "_view_active", True)
        # 一批不超过缓存上限时，只可能淘汰批次开始前的旧行，故可在淘汰后一次追加索引。
        backend = (search.batch_backend(len(lines))
                   if search.query and not active and len(lines) <= limit else None)
        batch = deque() if backend is not None else None
        append_match = search.append if search.query else None
        if batch is not None:
            append_match = batch.append
        self._empty_cleared = False
        for index, (text, level, pid) in enumerate(lines):
            if len(entries) == limit:
                self._evict_oldest()
            entry = (text, level, pid)
            entries.append(entry)
            if ios:
                sender = senders[index] if senders else ios_log_process(text)
                self._ios_senders.append(sender)
                if process and sender != process:
                    continue
            if minimum is not None and LEVEL_ORDER.get(level, -1) < minimum:
                continue
            pending.append(entry)
            texts.append(text)
            if append_match is not None:
                append_match(entry)
        if batch and backend is not None:
            search.append_batch(batch, backend)
        # 隐藏页面也必须在回执前反映最后一次淘汰，不能依靠下一次绘制修正导出状态。
        frame.export_action.setEnabled(
            bool(pending or frame._rendered_visible_entries) and not self._export_in_progress
            and not search.indexing and (not search.query or search.total > 0)
        )
        if active:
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
        pending = len(frame._pending_visible_entries)
        # 首屏或已攒够一片时不再等完整合批周期。保留异步绘制，先让采集线程收到回执。
        if pending and (not frame._rendered_visible_entries or pending >= self.RENDER_BATCH_LINES):
            if timer.remainingTime() != 0:
                timer.start(0)
        elif not timer.isActive():
            timer.start(75)

    def _flush_pending_lines(self):
        self._frame._line_flush_timer.stop()
        if self._frame._closing or self._render_paused:
            return
        if not self._frame._pending_visible_lines and not self._frame._pending_evicted_visible:
            self._rebuild_reading = None
            self._update_content_actions()
            return
        generation = self._render_generation
        started = perf_counter()
        # 长行先让出首屏，后续恢复常规批量，避免反复排版拖慢整页。历史重绘另按耗时调节。
        budget = self.RENDER_BATCH_CHARS
        pending = self._frame._pending_visible_lines
        if not self._frame._rendered_visible_entries and not self._rebuild_remaining:
            if self._frame.ios_udid is not None:
                budget = 16 * 1024
            elif pending and len(pending[0]) > 512:
                budget = 32 * 1024
        limit = self.RENDER_BATCH_LINES
        if self._fast_history and self._rebuild_remaining >= 2 * limit:
            limit *= 2
        lines = []
        new_lines = 0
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
        if not self._frame._pending_evicted_visible:
            while pending and len(lines) + evicted < limit:
                size = len(pending[0]) + 1
                if (lines or evicted) and char_count + size > budget:
                    break
                char_count += size
                # Qt 会把段落符与内部框架分隔符拆成多个文本块，导致后续查找和淘汰错行。
                # 仅显示层用等长的软换行，保留缓存中的原文供导出。
                text = pending.popleft()
                lines.append(
                    text.replace("\r", "\u2028").replace("\n", "\u2028").replace("\u2029", "\u2028")
                    .replace("\ufdd0", "\u2028").replace("\ufdd1", "\u2028")
                )
                self._frame._rendered_visible_entries.append(
                    self._frame._pending_visible_entries.popleft()
                )
                # 取消阅读位置恢复不等于新增记录，历史重绘不能计入暂停跟随的新日志数。
                if self._rebuild_remaining:
                    self._rebuild_remaining -= 1
                else:
                    new_lines += 1
        # 每片按行数和字符预算收口；超长单行独占一片而不截断，下一片经事件循环续排。
        output = self._frame.output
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
                cursor = QTextCursor(output.document())
                cursor.movePosition(QTextCursor.MoveOperation.Start)
                if evicted >= output.document().blockCount():
                    cursor.select(QTextCursor.SelectionType.Document)
                else:
                    cursor.movePosition(QTextCursor.MoveOperation.NextBlock,
                                        QTextCursor.MoveMode.KeepAnchor, evicted)
                cursor.removeSelectedText()
            if lines:
                # 只剩一条空日志时 Qt 把文档视为空，追加不会自动分段。补回该记录的分隔符。
                rendered = self._frame._rendered_visible_entries
                if len(rendered) == len(lines) + 1 and not rendered[0][0]:
                    lines.insert(0, "")
                output.appendPlainText("\n".join(lines))
            if generation != self._render_generation:
                return
            # 不换行的历史片可直接恢复筛选锚点。换行时须先稳定当前片的可见行布局，
            # 否则延迟排版可能再次移动滚动条，打断尚未恢复的选区。
            if (self._rebuild_reading is None
                    or output.lineWrapMode() != QPlainTextEdit.LineWrapMode.NoWrap):
                if follow_tail:
                    vertical_scroll.setValue(vertical_scroll.maximum())
                else:
                    # 光标跟踪头部删除后的记录位置，不能只沿用淘汰前的滚动值。
                    vertical_scroll.setValue(
                        reading_anchor.block().firstLineNumber() + reading_line_offset
                        if reading_block.isValid() else 0
                    )
                horizontal_scroll.setValue(horizontal_position)
            self._restore_rebuild_reading()
        finally:
            self._frame._updating_output = False
        if not follow_tail:
            self._frame._unseen_lines = min(
                self._frame.MAX_BUFFER, self._frame._unseen_lines + new_lines
            )
        self._update_content_actions()
        self._fast_history = (
            self._rebuild_remaining > 0 and perf_counter() - started < self._HISTORY_FAST_SECONDS
        )
        if self._frame._pending_visible_lines or self._frame._pending_evicted_visible:
            self._frame._line_flush_timer.start(0 if self._rebuild_remaining else 1)
        else:
            self._rebuild_reading = None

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
