"""提供文件浏览器页的文件操作与传输控制器。"""

import os
import posixpath
import uuid

from PySide6.QtCore import QSize, Qt
from PySide6.QtWidgets import (
    QFileDialog,
    QGridLayout,
    QHBoxLayout,
    QVBoxLayout,
)
from qfluentwidgets import BodyLabel, CheckBox, PushButton

from core.log_service import LogService
from gui.adapters.thread_lifecycle import start_checked
from gui.dialogs.fluent_dialog import FluentDialog, FluentInputDialog, FluentMessageBox
from gui.dialogs.lifecycle import fit_secondary_window_to_owner_screen, safe_disconnect
from gui.feedback import report_feedback
from gui.i18n import tr
from gui.styles import FontRole
from gui.styles.fluent import apply_label_role
from gui.styles.icon_loader import get_themed_icon
from gui.workers.file_explorer import LocalTextSaveWorker, TextSaveWorker
from services import file_explorer as explorer_service
from services.file_download import DownloadBatch, default_save_path, local_child_path

from .list import DirectoryTable
from .transfers import start_owned_cleanup


class FileExplorerOps:
    """组合进 FileExplorerPage 的文件操作控制器，通过 ``self._frame`` 访问页面。"""

    def __init__(self, frame):
        self._frame = frame
        self._last_batch_results = ()
        self._pending_writes: dict[tuple, tuple[int, bool]] = {}
        self._mutation_batch_active = False
        self._save_worker: TextSaveWorker | None = None
        self._local_save_worker: LocalTextSaveWorker | None = None
        self._choosing_local_path = False
        self._local_request_id: int | None = None
        self._device_request_id: int | None = None

    @property
    def saving(self) -> bool:
        """整个上传、发布和清理期间拒绝重复保存。"""
        return self._save_worker is not None

    @property
    def saving_preview(self) -> bool:
        """设备写回和本地另存都要防止误切换正在保存的预览。"""
        return self._frame._preview_request_id in (self._device_request_id, self._local_request_id)

    @property
    def saving_local(self) -> bool:
        return self._local_save_worker is not None

    @property
    def mutating(self) -> bool:
        """文件变更批次从提交到全部终态期间拒绝重复提交。"""
        return self._mutation_batch_active

    def cancel_save(self) -> None:
        """设备失选或离线后停止原请求，保留后台清理与页面监督。"""
        if self._save_worker is not None:
            self._save_worker.abort()

    # ── 查看与编辑文件 ──────────────────────────────────────────────────

    @staticmethod
    def _global_save_dir() -> str:
        from core.settings_manager import AppSettings

        return AppSettings.instance().save_directory

    def _save_as(self, name, content):
        frame = self._frame
        if self.saving_local or self._choosing_local_path or frame._closing:
            return
        request_id = frame._preview_request_id
        full_path = frame._preview_full_path
        revision = frame.preview_text_edit.document().revision()
        self._choosing_local_path = True
        try:
            fp, _ = QFileDialog.getSaveFileName(
                frame, tr("Save As"), default_save_path(self._global_save_dir(), name)
            )
        finally:
            self._choosing_local_path = False
        # 系统对话框运行嵌套事件循环，同一预览也可能被继续编辑或撤销。
        if (not fp or frame._closing or not frame._preview_request_is_current(request_id)
                or not frame._preview_active or frame._preview_text_source is None
                or frame._preview_name != name or frame._preview_full_path != full_path
                or frame.preview_text_edit.document().revision() != revision):
            return
        payload = content.encode("utf-8") if isinstance(content, str) else content

        status_revision = frame.status_bar.revision

        def completed(output, failed):
            # 另存不改变设备版本。后续编辑仍需获知失败，但不能被提示为已保存。
            if (frame._preview_request_is_current(request_id)
                    and frame.status_bar.revision in (status_revision, frame._preview_hint_revision)
                    and (failed or frame.preview_text_edit.document().revision() == revision)):
                frame.status_bar.setText(
                    tr('Failed: {value0}').format(value0=output) if failed
                    else tr('Saved {value0}').format(value0=name),
                )
            elif failed:
                # 新状态保留在页面；本机写入失败仅记录原文件名，不附设备或系统路径。
                report_feedback(
                    frame, "devices.files", tr("Save As"),
                    tr("Failed: {value0}").format(value0=name),
                    level="error", notify=False,
                )

        try:
            worker = frame._track_worker(LocalTextSaveWorker(fp, payload))
        except (OSError, RuntimeError, TypeError, ValueError, MemoryError) as exc:
            LogService().log("ERROR", f"本地保存准备失败：{type(exc).__name__}")
            completed(tr("无法启动文件传输，请重试。"), True)
            return
        self._local_save_worker = worker
        self._local_request_id = request_id
        frame.preview_save_as_btn.setEnabled(False)

        def not_started():
            if self._local_save_worker is worker:
                completed(tr("无法启动文件传输，请重试。"), True)
                frame._prune_worker(worker)

        frame._connect_worker_ui(worker, worker.result_ready, completed)
        start_checked(frame, worker, not_started)

    def finish_local_save(self, worker) -> None:
        """与页面共用线程退出屏障，启动失败和关闭也只结算一次。"""
        if self._local_save_worker is not worker:
            return
        request_id = self._local_request_id
        self._local_save_worker = None
        self._local_request_id = None
        frame = self._frame
        if not frame._closing and request_id is not None:
            frame._finish_text_save_hint(request_id)
            frame.preview_save_as_btn.setEnabled(
                frame._preview_text_source is not None and not frame.preview_text_edit.isReadOnly(),
            )

    def _save_to_device(self, name, content, full_path):
        frame = self._frame
        source = frame._preview_text_source
        if (not frame._can_save_preview() or frame._preview_full_path != full_path
                or frame._preview_name != name):
            return
        payload = content.encode("utf-8") if isinstance(content, str) else content
        request_id = frame._preview_request_id
        generation = frame._preview_device_generation
        revision = frame.preview_text_edit.document().revision()
        length = frame.preview_text_edit.document().characterCount()
        text = frame.preview_text_edit.preview_text()
        directory = self._write_context()
        try:
            w = frame._track_worker(TextSaveWorker(
                frame.device_ip, full_path, payload, frame.root_cb.isChecked(),
            ))
        except (OSError, RuntimeError, TypeError, ValueError, MemoryError) as exc:
            LogService().log("ERROR", f"设备保存准备失败：{type(exc).__name__}")
            self._on_save_result(tr("无法启动文件传输，请重试。"), True, name)
            return
        frame.preview_text_edit.mark_submission(revision)
        self._save_worker = w
        self._device_request_id = request_id
        frame._sync_directory_controls()

        def completed(output, failed):
            current = (
                frame._preview_request_is_current(request_id)
                and frame._preview_device_generation == generation
                and frame.device_ip == w.device_ip and frame._can_operate()
                and frame.root_cb.isChecked() == w.use_root
                and frame._preview_full_path == full_path and frame._preview_text_source is source
            )
            if current and not failed:
                # 正文和目录各自确认，不能用刷新目录覆盖用户刚输入的路径。
                unchanged = frame._confirm_text_save(text, payload, revision, length)
                current = (unchanged and directory == self._write_context()
                           and frame.path_field.text() == frame.current_path)
            if current:
                self._on_save_result(output, failed, name)
                return
            # 任务记录仍归提交时的设备。旧回执不能刷新新页面或提示新稿已经保存。
            report_feedback(
                frame, "devices.files", tr("文件管理"),
                str(output) if failed else tr('Saved {value0}').format(value0=name),
                level="error" if failed else "success", notify=False, target=w.device_ip,
            )

        def finished():
            if self._save_worker is w:
                self._save_worker = None
                self._device_request_id = None
                if not frame._closing:
                    frame._finish_text_save_hint(request_id)
                    frame._sync_directory_controls()

        self._frame._connect_worker_ui(
            w, w.result_ready, completed,
        )
        self._frame._transfers.enqueue(w, on_terminal=finished)

    def _on_save_result(self, output, error, name):
        self._on_file_op_done(output, error, tr('Saved {value0}').format(value0=name))

    # ── 拉取与推送 ──────────────────────────────────────────────────────

    def _transfer_context(self):
        """文件选择框会运行嵌套事件循环，返回后复核设备、目录、权限及会话代次。"""
        if not self._frame._can_operate():
            return None
        context = getattr(self._frame, "_directory_context", None)
        if callable(context):
            return context()
        # 兼容独立的文件操作适配器，没有页面代次时仍校验固定的设备、目录与权限。
        return (self._frame.device_ip, self._frame.current_path, self._frame.root_cb.isChecked())

    def _pull_file(self, name: str):
        """单文件下载冻结设备与 Root 模式，独占中转资源直到清理完成。"""
        snapshot = self._transfer_context()
        if snapshot is None:
            return
        full = self._frame._dpath(self._frame.current_path, name)
        device = self._frame.device_ip
        use_root = self._frame.root_cb.isChecked()
        save_path, _ = QFileDialog.getSaveFileName(
            self._frame, tr("Save As"), default_save_path(self._global_save_dir(), name)
        )
        if not save_path or snapshot != self._transfer_context():
            return
        self._frame.status_bar.setText(tr('Pulling {value0}...').format(value0=name))
        if not use_root:
            self._queue_single_pull(name, full, save_path, device)
            return
        remote = f"/data/local/tmp/adblab-pull-{uuid.uuid4().hex}"
        command = explorer_service.root_command(
            explorer_service.copy_for_root_pull_command(full, remote), True
        )
        try:
            worker = self._frame._run_adb("shell", command, timeout=120, _device_ip=device)
        except (OSError, RuntimeError, TypeError, ValueError, MemoryError) as exc:
            self._report_pull_start_error(exc)
            return
        if worker is None:
            return
        token = self._frame._transfers.hold_cleanup()
        result = []
        worker.result_ready.connect(
            lambda output, failed: result.append((output, failed)),
            Qt.ConnectionType.QueuedConnection,
        )

        def prepared():
            if (not result or worker._aborted.is_set() or not self._frame._can_operate()
                    or result[-1][1]):
                if getattr(worker, "_transfer_dispatched", False):
                    self._cleanup_owned_pull(remote, device, token)
                else:
                    self._frame._transfers.release_cleanup(token)
                if result and result[-1][1] and not self._frame._closing:
                    self._on_transfer_done(result[-1][0], True, "")
                return
            self._queue_single_pull(
                name, remote, save_path, device,
                cleanup=lambda: self._cleanup_owned_pull(remote, device, token),
            )

        self._frame._transfers.enqueue(worker, on_terminal=prepared)

    def _cleanup_owned_pull(self, remote, device, token):
        """清理既有请求的精确中转路径；页面关闭和 Root 切换不改变归属。"""
        command = explorer_service.root_command(explorer_service.delete_command(remote), True)

        def cleaned(failed):
            if failed:
                LogService().log("WARNING", "文件下载的远端临时文件清理失败，设备可能已离线。")
            self._frame._transfers.release_cleanup(token)

        def handle_result(output, failed):
            if failed:
                self._on_transfer_done(output, True, "")

        start_owned_cleanup(
            self._frame, command, device=device, timeout=15, complete=cleaned,
            ui_result=handle_result,
        )

    def _report_pull_start_error(self, error):
        LogService().log("ERROR", f"下载任务准备失败：{type(error).__name__}")
        if not self._frame._closing:
            self._on_transfer_done(tr("无法启动文件传输，请重试。"), True, "")

    def _queue_single_pull(self, name, remote, destination, device, cleanup=None):
        """普通下载与中转下载共用 FIFO，清理回调不依赖界面存活守卫。"""
        try:
            worker = self._frame._run_transfer("pull", remote, destination, _device_ip=device)
        except (OSError, RuntimeError, TypeError, ValueError, MemoryError) as exc:
            if cleanup is not None:
                cleanup()
            self._report_pull_start_error(exc)
            return
        if worker is None:
            if cleanup is not None:
                cleanup()
            return
        self._frame._connect_worker_ui(
            worker, worker.progress, lambda message: self._frame.status_bar.setText(message)
        )
        self._frame._connect_worker_ui(
            worker, worker.result_ready,
            lambda output, failed, _local: self._on_transfer_done(
                output, failed, tr("Pulled {value0}").format(value0=name)
            ),
        )
        self._frame._transfers.enqueue(worker, cleanup=cleanup)

    def _finish_root_pull(self, o, e, name, dev_tmp, save_path):
        """兼容已准备中转文件的续发入口，下载失败或取消也履行清理义务。"""
        device = self._frame.device_ip
        token = self._frame._transfers.hold_cleanup()
        def cleanup():
            self._cleanup_owned_pull(dev_tmp, device, token)

        if e or not self._frame._can_operate():
            cleanup()
            if e and not self._frame._closing:
                self._on_transfer_done(o, True, "")
            return
        self._queue_single_pull(name, dev_tmp, save_path, device, cleanup)

    def _selected_names(self) -> list[str]:
        """从已提交视图取名，保留原名与当前顺序，排除父项和空行。"""
        table = self._frame.table
        if isinstance(table, DirectoryTable) and table.entries:
            names = table.entries.names_at(list(table.visible_selected_rows()))
        else:
            rows = sorted({index.row() for index in table.selectedIndexes()})
            names = (self._frame._file_name_at(row) for row in rows)
        return [name for name in names if name and name != ".."]

    def _pull_selected(self):
        snapshot = self._transfer_context()
        if snapshot is None:
            return
        origin = self._frame.current_path
        names = self._selected_names()
        if not names:
            return
        dest = QFileDialog.getExistingDirectory(
            self._frame, tr("Destination"), self._global_save_dir()
        )
        if dest and snapshot == self._transfer_context():
            try:
                items = [(name, self._frame._dpath(origin, name), local_child_path(dest, name))
                         for name in names]
                # 界面仅拒绝完全重复的名称，实际卷的等价规则交给传输线程。
                if len(set(names)) != len(names):
                    raise ValueError("所选文件在本机存在重名冲突，请分别另存为。")
            except ValueError as exc:
                self._on_file_op_done(str(exc), True, "")
                return
            self._enqueue_batch("pull", items, origin)

    def _push_file(self):
        snapshot = self._transfer_context()
        if snapshot is None:
            return
        origin = self._frame.current_path
        files, _ = QFileDialog.getOpenFileNames(self._frame, tr("Select Files to Push"))
        if files and snapshot == self._transfer_context():
            items = self._remote_targets(files, origin, local=True)
            if items:
                self._enqueue_batch("push", items, origin)

    def _remote_targets(self, sources, origin, *, local: bool):
        """只对本地来源使用宿主分隔符。全部目标确认无冲突后才允许派发第一项。"""
        basename = os.path.basename if local else posixpath.basename
        items = []
        targets = set()
        for source in sources:
            name = basename(source)
            if not name or name in {".", ".."} or "\0" in source:
                self._on_file_op_done(tr("Invalid file name"), True, "")
                return None
            target = self._frame._dpath(origin, name)
            if target in targets:
                self._on_file_op_done(
                    tr("目标目录无法区分所选重名文件，请分别另存为。"), True, "",
                )
                return None
            targets.add(target)
            if local or source != target:
                items.append((name, source, target))
        return items

    def _write_context(self):
        """已接收的写入只关心原设备与目录。筛选和排序会改行号，但不会改变写入目标。"""
        frame = self._frame
        return (
            frame.device_ip, frame.current_path, frame.root_cb.isChecked(),
            getattr(frame, "_directory_generation", 0),
        )

    def _finish_write(self, context, dispatched: bool) -> bool:
        """同一目录有重叠批次时合并刷新，末批取消或启动失败也不能丢掉前批的变更。"""
        count, dirty = self._pending_writes[context]
        if count > 1:
            self._pending_writes[context] = count - 1, dirty or dispatched
            return False
        del self._pending_writes[context]
        return dirty or dispatched

    def _enqueue_batch(self, direction, items, origin):
        """冻结路径后串行调度整批，保留每项结果，终态只刷新一次原目标。"""
        mutation = direction in {"delete", "copy", "move"}
        if (not self._frame._can_operate() or not items
                or mutation and self._mutation_batch_active):
            return
        items = tuple(items)
        snapshot = self._transfer_context()
        if snapshot is None or self._frame.current_path != origin:
            return
        records = [{"name": name, "worker": None, "result": None} for name, _, _ in items]
        download_batch = (
            DownloadBatch(tuple(item[0] for item in items)) if direction == "pull" else None
        )
        remaining = [len(items)]
        dispatched = False
        device = self._frame.device_ip
        use_root = self._frame.root_cb.isChecked()
        write_context = self._write_context() if direction == "push" or mutation else None
        if write_context is not None:
            count, dirty = self._pending_writes.get(write_context, (0, False))
            self._pending_writes[write_context] = count + 1, dirty
        if mutation:
            self._mutation_batch_active = True
            self._frame._sync_directory_controls()

        def finish_item(record):
            nonlocal dispatched
            worker = record.pop("worker", None)
            dispatched = dispatched or bool(getattr(worker, "_transfer_dispatched", False))
            if record["result"] is None:
                record["result"] = ("cancelled", "")
            remaining[0] -= 1
            if remaining[0]:
                return
            self._last_batch_results = tuple(
                (item["name"], *item["result"]) for item in records
            )
            if mutation:
                self._mutation_batch_active = False
            refresh = write_context is not None and self._finish_write(write_context, dispatched)
            if self._frame._closing:
                return
            if mutation:
                self._frame._sync_directory_controls()
            success = sum(item["result"][0] == "succeeded" for item in records)
            failed = sum(item["result"][0] == "failed" for item in records)
            cancelled = len(records) - success - failed
            labels = {
                "succeeded": tr("成功"), "failed": tr("失败"), "cancelled": tr("已取消")
            }
            summary = (
                f"{labels['succeeded']}: {success} | {labels['failed']}: {failed} | "
                f"{labels['cancelled']}: {cancelled}"
            )
            details = "\n".join(
                f"{name}: {labels[state]}" + (f"\n{output}" if state == "failed" and output else "")
                for name, state, output in self._last_batch_results
            )
            if snapshot == self._transfer_context():
                self._frame.status_bar.setText(summary)
            report_feedback(
                self._frame, "devices.files", tr("文件管理"), f"{summary}\n{details}",
                level="error" if failed else "info" if cancelled else "success",
                notify=not cancelled, target=device,
            )
            if (refresh and self._frame._can_operate() and write_context == self._write_context()
                    and self._frame.path_field.text() == origin):
                self._frame._refresh()

        def progress(message):
            if snapshot == self._transfer_context():
                self._frame.status_bar.setText(message)

        def bind(worker, record):
            def remember(output, error, *_local):
                record["result"] = ("failed" if error else "succeeded", output)

            worker.result_ready.connect(remember, Qt.ConnectionType.QueuedConnection)
            if not mutation:
                self._frame._connect_worker_ui(worker, worker.progress, progress)

        def create(index):
            """排到队首才创建线程，设备、权限和完整路径仍来自提交时的快照。"""
            _name, source, target = items[index]
            record = records[index]
            worker = None
            try:
                if mutation:
                    if direction == "delete":
                        command = explorer_service.delete_command(source)
                    elif direction == "copy":
                        command = explorer_service.copy_command(source, target)
                    else:
                        command = explorer_service.move_command(source, target)
                    worker = self._frame._run_adb(
                        "shell", explorer_service.root_command(command, use_root),
                        timeout=30 if direction == "delete" else 120, _device_ip=device,
                    )
                else:
                    worker = self._frame._run_transfer(direction, source, target, _device_ip=device)
                if worker is None:
                    raise RuntimeError("文件操作线程创建失败")
                if download_batch is not None:
                    worker.download_batch = download_batch
                bind(worker, record)
                record["worker"] = worker
                return worker
            except (OSError, RuntimeError, TypeError, ValueError, MemoryError):
                record["result"] = ("failed", tr("无法启动文件传输，请重试。"))
                if worker is not None:
                    self._frame._prune_worker(worker)
                raise

        self._frame._transfers.enqueue_batch(
            len(items), create, lambda index: finish_item(records[index]),
        )

    def _on_transfer_done(self, o, e, msg):
        """下载终态只更新反馈；本地写入不改变远端目录。"""
        report_feedback(
            self._frame, "devices.files", tr("文件管理"), str(o) if e else msg,
            level="error" if e else "success", notify=True, target=self._frame.device_ip,
        )
        self._frame.status_bar.setText(tr('Failed: {value0}').format(value0=o) if e else msg)

    def _on_file_op_done(self, output: str, error: bool, success_msg: str):
        """文件终态进入任务记录并分级通知；列表刷新和传输状态仍归当前页面管理。"""
        report_feedback(
            self._frame, "devices.files", tr("文件管理"),
            str(output) if error else success_msg,
            level="error" if error else "success", notify=True,
            target=self._frame.device_ip,
        )
        if error:
            self._frame.status_bar.setText(tr('Failed: {value0}').format(value0=output))
            return
        self._frame.status_bar.setText(success_msg)
        self._frame._refresh()

    # ── 文件操作 ────────────────────────────────────────────────────────

    def _mkdir(self):
        context = self._frame._directory_context()
        if context is None:
            return
        name, ok = FluentInputDialog.getText(self._frame, tr("New Folder"), tr("Name:"))
        if not ok or not name or "/" in name or context != self._frame._directory_context():
            return
        if not self._frame._safe_name(name):
            FluentMessageBox.warning(
                self._frame,
                tr("Invalid Name"),
                tr("Folder name contains invalid characters"),
            )
            return
        full = self._frame._dpath(self._frame.current_path, name)
        w = self._frame._run_adb("shell", self._frame._root(explorer_service.mkdir_command(full)))
        if w is None:
            return
        self._frame._connect_worker_ui(
            w,
            w.result_ready,
            lambda o, e, n=name: self._on_file_op_done(
                o, e, tr("Created {value0}").format(value0=n)
            ),
        )
        w.start()

    def _touch(self):
        context = self._frame._directory_context()
        if context is None:
            return
        name, ok = FluentInputDialog.getText(self._frame, tr("New File"), tr("Name:"))
        if not ok or not name or "/" in name or context != self._frame._directory_context():
            return
        if not self._frame._safe_name(name):
            FluentMessageBox.warning(
                self._frame,
                tr("Invalid Name"),
                tr("Filename contains invalid characters"),
            )
            return
        full = self._frame._dpath(self._frame.current_path, name)
        w = self._frame._run_adb("shell", self._frame._root(explorer_service.touch_command(full)))
        if w is None:
            return
        self._frame._connect_worker_ui(
            w,
            w.result_ready,
            lambda o, e, n=name: self._on_file_op_done(
                o, e, tr("Created {value0}").format(value0=n)
            ),
        )
        w.start()

    def _rename_item(self, name: str):
        context = self._frame._directory_context()
        if context is None:
            return
        new, ok = FluentInputDialog.getText(self._frame, tr("Rename"), tr("New name:"), text=name)
        if not ok or not new or new == name or context != self._frame._directory_context():
            return
        if not self._frame._safe_name(new):
            FluentMessageBox.warning(
                self._frame,
                tr("Invalid Name"),
                tr("New name contains invalid characters"),
            )
            return
        old = self._frame._dpath(self._frame.current_path, name)
        new_p = self._frame._dpath(self._frame.current_path, new)
        w = self._frame._run_adb(
            "shell", self._frame._root(explorer_service.rename_command(old, new_p))
        )
        if w is None:
            return
        self._frame._connect_worker_ui(
            w,
            w.result_ready,
            lambda o, e, old_name=name, new_name=new: self._on_file_op_done(
                o, e, tr('Renamed {value0} -> {value1}').format(value0=old_name, value1=new_name)
            ),
        )
        w.start()

    def _delete_item(self, name: str):
        self._request_delete(name)

    def _request_delete(self, names: str | list[str]):
        """删除选中条目；不再弹窗确认，删除前仍校验目标并排除 ".."。"""

        items = [names] if isinstance(names, str) else list(names)
        items = list(dict.fromkeys(name for name in items if name and name != ".."))
        if not items:
            return
        origin = self._frame.current_path
        self._enqueue_batch(
            "delete", [(name, self._frame._dpath(origin, name), "") for name in items], origin,
        )

    def _delete_selected(self):
        self._request_delete(self._selected_names())

    # ── 复制、剪切与粘贴 ────────────────────────────────────────────────

    def _copy_items(self, copy_mode: bool):
        origin = self._frame.current_path
        self._frame.clipboard = [
            explorer_service.device_path(origin, name) for name in self._selected_names()
        ]
        self._frame.copy_mode = copy_mode
        self._frame.status_bar.setText(
            tr("{value0} {value1} item(s)").format(
                value0=tr("Copied") if copy_mode else tr("Cut"), value1=len(self._frame.clipboard)
            )
        )

    def _paste_items(self):
        if not self._frame._can_operate() or self.mutating:
            return
        if not self._frame.clipboard:
            return
        origin = self._frame.current_path
        items = self._remote_targets(dict.fromkeys(self._frame.clipboard), origin, local=False)
        if items is None:
            return
        self._frame.status_bar.setText(
            tr("Paste submitted: {value0} item(s)").format(value0=len(items))
        )
        self._frame.clipboard = []
        self._enqueue_batch("copy" if self._frame.copy_mode else "move", items, origin)

    # ── 文件权限（chmod）────────────────────────────────────────────────

    def _show_chmod(self, name: str, is_dir: bool):
        if not self._frame._can_operate():
            return
        full = self._frame._dpath(self._frame.current_path, name)
        dlg = FluentDialog(self._frame)
        dlg.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        dlg.setWindowTitle(tr('Permissions - {value0}').format(value0=name))
        dlg.setModal(True)
        lo = QVBoxLayout(dlg)

        grid = QGridLayout()
        grid.addWidget(apply_label_role(BodyLabel(""), FontRole.UI), 0, 0)
        for c, col in enumerate([tr("Owner"), tr("Group"), tr("Other")], 1):
            grid.addWidget(
                apply_label_role(BodyLabel(col), FontRole.UI, bold=True),
                0,
                c,
                alignment=Qt.AlignmentFlag.AlignCenter,
            )
        cbs = {}
        for r, (label, key) in enumerate(
            [(tr("Read"), "r"), (tr("Write"), "w"), (tr("Execute"), "x")], 1
        ):
            grid.addWidget(apply_label_role(BodyLabel(label), FontRole.UI), r, 0)
            for c, col in enumerate(["owner", "group", "other"], 1):
                cb = CheckBox()
                grid.addWidget(cb, r, c, alignment=Qt.AlignmentFlag.AlignCenter)
                cbs[(col, key)] = cb
        lo.addLayout(grid)

        preview = apply_label_role(BodyLabel("chmod: "), FontRole.MONO, color_key="TEXT_SECONDARY")
        lo.addWidget(preview)
        btn_row = QHBoxLayout()
        apply_btn = PushButton()
        apply_btn.setText(tr("Apply"))
        apply_btn.setToolTip(tr("Apply the selected file permissions"))
        apply_btn.setIcon(get_themed_icon("check-circle.svg"))
        apply_btn.setIconSize(QSize(14, 14))
        apply_btn.setEnabled(False)
        revert_btn = PushButton()
        revert_btn.setText(tr("Revert"))
        revert_btn.setToolTip(tr("Restore the original file permissions"))
        revert_btn.setIcon(get_themed_icon("arrow-u-up-left.svg"))
        revert_btn.setIconSize(QSize(14, 14))
        revert_btn.setEnabled(False)
        close_btn = PushButton()
        close_btn.setText(tr("Close"))
        close_btn.setToolTip(tr("Close the permissions window"))
        close_btn.setIcon(get_themed_icon("x.svg"))
        close_btn.setIconSize(QSize(14, 14))
        btn_row.addStretch()
        for b in (revert_btn, apply_btn, close_btn):
            btn_row.addWidget(b)
        lo.addLayout(btn_row)
        dlg.finalize_fluent_layout()
        close_btn.clicked.connect(dlg.reject)

        def to_mode():
            mode = explorer_service.mode_from_permissions(
                {key: cb.isChecked() for key, cb in cbs.items()}
            )
            # 原模式含 setuid/setgid/sticky 时保留高位；编辑器只允许改 rwx 三组。
            prefix = orig[0][:-3] if len(orig[0]) == 4 else ""
            return prefix + mode

        def set_from_mode(m):
            try:
                for i, col in enumerate(["owner", "group", "other"]):
                    v = int(m[-3 + i])
                    cbs[(col, "r")].setChecked(bool(v & 4))
                    cbs[(col, "w")].setChecked(bool(v & 2))
                    cbs[(col, "x")].setChecked(bool(v & 1))
            except Exception:
                pass

        orig = [""]
        applying = [False]

        def _sync_apply_access(*_args):
            apply_btn.setEnabled(
                bool(orig[0]) and not applying[0] and self._frame._can_operate()
            )

        w = self._frame._run_adb(
            "shell", self._frame._root(explorer_service.stat_mode_command(full)),
        )
        if w is None:
            return

        def _on_stat(o, e):
            if e:
                preview.setText(tr("Unable to read current permissions"))
                FluentMessageBox.critical(
                    dlg,
                    tr("Permissions Error"),
                    o or tr("Permission read failed"),
                )
                return
            mode = explorer_service.parse_mode(o)
            if mode is None:
                preview.setText(tr("Unable to read current permissions"))
                FluentMessageBox.critical(
                    dlg,
                    tr("Permissions Error"),
                    tr("The device returned an invalid permission mode."),
                )
                return
            orig[0] = mode
            set_from_mode(orig[0])
            preview.setText(f"chmod {to_mode()}  {full}")
            _sync_apply_access()
            revert_btn.setEnabled(True)

        self._frame._connect_worker_ui(w, w.result_ready, _on_stat, guard_objects=(dlg,))
        w.start()

        for cb in cbs.values():
            cb.stateChanged.connect(lambda: preview.setText(f"chmod {to_mode()}  {full}"))
        revert_btn.clicked.connect(
            lambda: (set_from_mode(orig[0]), preview.setText(f"chmod {to_mode()}  {full}"))
        )

        def _apply_permissions():
            if not self._frame._can_operate() or not orig[0] or applying[0]:
                return
            applying[0] = True
            apply_btn.setEnabled(False)
            revert_btn.setEnabled(False)
            mode = to_mode()
            preview.setText(
                tr("Applying chmod {value0}  {value1}...").format(value0=mode, value1=full)
            )
            chmod_worker = self._frame._run_adb(
                "shell",
                self._frame._root(explorer_service.chmod_command(mode, full)),
            )
            if chmod_worker is None:
                applying[0] = False
                _sync_apply_access()
                return

            def _on_chmod(output, error):
                if error:
                    applying[0] = False
                    _sync_apply_access()
                    revert_btn.setEnabled(True)
                    preview.setText(tr('chmod failed for {value0}').format(value0=full))
                    FluentMessageBox.critical(
                        dlg,
                        tr("Permissions Error"),
                        output or tr("Permission update failed"),
                    )
                    return
                self._frame.status_bar.setText(
                    tr("Permissions updated for {value0}").format(value0=name)
                )
                self._frame._refresh()
                dlg.accept()

            self._frame._connect_worker_ui(
                chmod_worker,
                chmod_worker.result_ready,
                _on_chmod,
                guard_objects=(dlg,),
            )
            chmod_worker.start()

        apply_btn.clicked.connect(_apply_permissions)
        dlg.resize(420, 240 + dlg.TITLE_BAR_HEIGHT)
        fit_secondary_window_to_owner_screen(
            dlg,
            self._frame,
            minimum_floor=QSize(420, 240 + dlg.TITLE_BAR_HEIGHT),
        )
        self._frame.operation_availability_changed.connect(_sync_apply_access)
        try:
            dlg.exec()
        finally:
            safe_disconnect(self._frame.operation_availability_changed, _sync_apply_access)
