"""应用管理器批量控制器 — 单项/批量应用操作、备份恢复与预设管理。"""

import json

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QFileDialog,
    QHBoxLayout,
    QVBoxLayout,
)
from qfluentwidgets import BodyLabel, LineEdit, PrimaryPushButton, PushButton, TextEdit

from core.settings_manager import AppSettings
from gui.adapters.thread_lifecycle import start_checked
from gui.dialogs.fluent_dialog import FluentDialog, FluentMessageBox
from gui.dialogs.lifecycle import (
    alive_callback,
    alive_forwarding_callback,
    defer_worker_release,
    fit_secondary_window_to_owner_screen,
    is_qobject_alive,
)
from gui.i18n import tr
from gui.styles import BaseStyles
from gui.styles.fluent import add_menu_action, apply_label_role, configure_button, use_smooth_scroll
from gui.styles.typography import FontRole
from utils.atomic_text import atomic_write_text


class AppManagerBatch:
    """组合进 AppManagerPage 的批量控制器，通过 ``self._frame`` 访问页面。"""

    def __init__(self, frame):
        self._frame = frame
        self._archive_stop_requested = False

    @staticmethod
    def _action_label(action: str) -> str:
        """仅翻译展示名称，worker 继续接收原有动作键。"""
        return {"uninstall": tr("卸载"), "disable": tr("停用"), "enable": tr("启用")}.get(
            action, action
        )

    def _context_menu(self, pos):
        idx = self._frame.tree.indexAt(pos)
        if not idx.isValid():
            return
        src = self._frame.proxy.mapToSource(idx)
        row = src.row()
        pkg_item = self._frame.model.item(row, 2)
        atype_item = self._frame.model.item(row, 5)
        if pkg_item is None or atype_item is None:
            return
        pkg = pkg_item.text()
        atype = atype_item.text()
        menu = self._frame._create_context_menu()
        bind = self._frame._user_bound_action
        add_menu_action(menu, tr("应用详情"), callback=bind("_show_details_for", pkg))
        menu.addSeparator()
        add_menu_action(menu, tr("启动应用"), callback=bind("_launch", pkg))
        add_menu_action(
            menu, tr("强制停止"), callback=bind("_modify_one", "force_stop", pkg)
        )
        add_menu_action(
            menu, tr("清除数据"), callback=bind("_modify_one", "clear", pkg)
        )
        menu.addSeparator()
        add_menu_action(
            menu, tr("卸载"), callback=bind("_modify_one", "uninstall", pkg)
        )
        if atype in ("System", "Vendor"):
            add_menu_action(
                menu, tr("停用"), callback=bind("_modify_one", "disable", pkg)
            )
            add_menu_action(
                menu, tr("启用"), callback=bind("_modify_one", "enable", pkg)
            )
        menu.addSeparator()
        add_menu_action(menu, tr("备份"), callback=bind("_backup_one", pkg))
        if self._frame._batch_workers or not self._frame._can_modify_apps():
            for action in menu.actions():
                if not action.isSeparator():
                    action.setEnabled(False)
        menu.exec(self._frame.tree.mapToGlobal(pos))

    def _show_details_for(self, pkg):
        return self._frame.open_details(pkg)

    def _batch_action_blocked(self) -> bool:
        if not self._frame._can_operate():
            self._frame.status_bar.setText(
                tr("请在顶部设备栏勾选当前在线设备后执行应用操作。")
            )
            return True
        if not self._frame._can_modify_apps():
            self._frame.status_bar.setText(tr("无法加载应用，请检查设备后重试。"))
            return True
        if not self._frame._batch_workers:
            return False
        self._frame.status_bar.setText(tr("正在执行批量操作，请等待完成。"))
        return True

    def _launch(self, pkg):
        from . import page as _app_manager

        if self._batch_action_blocked():
            return
        worker = _app_manager.AppManagerWorker(
            self._frame.device_ip, "launch_app", package_name=pkg,
            user_id=self._frame._android_user_id,
        )
        self._submit_batch([worker], "launch", refresh=False)

    def _modify_one(self, action, pkg):
        from . import page as _app_manager

        if self._batch_action_blocked():
            return
        operation = "clear_app" if action == "clear" else "modify_app"
        kwargs = {"package_name": pkg}
        if operation == "modify_app":
            kwargs["action"] = action
        worker = _app_manager.AppManagerWorker(
            self._frame.device_ip, operation, user_id=self._frame._android_user_id, **kwargs,
        )
        self._submit_batch([worker], action, refresh=action != "force_stop")

    @staticmethod
    def _global_save_dir() -> str:

        return AppSettings.instance().save_directory

    def _backup_one(self, pkg):
        from . import page as _app_manager

        if self._batch_action_blocked():
            return
        user_id = self._frame._android_user_id
        sd = QFileDialog.getExistingDirectory(
            self._frame, tr("选择备份目录"), self._frame._global_save_dir()
        )
        if (
            not sd or self._batch_action_blocked()
            or user_id != self._frame._android_user_id
        ):
            return
        w = _app_manager.AppManagerWorker(
            self._frame.device_ip, "backup_app", package_name=pkg, save_dir=sd,
            user_id=user_id,
        )
        self._submit_batch([w], "backup", refresh=False)

    def _deselect_all(self):
        self._frame.selected_packages.clear()
        self._frame._sync_selection_views()
        self._frame.log(tr("已取消全部应用选择。"))

    def _log_backup_progress(self, progress, message) -> None:
        self._frame.log(f"[{progress}] {message}")

    def _get_selected_pkgs(self):
        return sorted(self._frame.selected_packages)

    def _modify_selected(self, action):
        from . import page as _app_manager

        if self._batch_action_blocked():
            return
        pkgs = self._frame._get_selected_pkgs()
        if not pkgs:
            FluentMessageBox.warning(
                self._frame,
                tr("未选择应用"),
                tr("请先选择应用。"),
            )
            return
        workers = [
            _app_manager.AppManagerWorker(
                self._frame.device_ip, "modify_app", action=action, package_name=pkg,
                user_id=self._frame._android_user_id,
            )
            for pkg in pkgs
        ]
        self._submit_batch(workers, action, refresh=True)

    def _submit_batch(self, workers, action: str, *, refresh: bool) -> None:
        """一个固定设备会话只运行一个业务 worker；待启动项不占线程或进程。"""
        frame = self._frame
        self._archive_stop_requested = False
        frame._batch_pending = list(workers)
        frame._batch_user_id = frame._android_user_id
        frame._batch_workers.update(workers)
        frame._batch_total = len(workers)
        frame._batch_action = action
        frame._batch_refresh = refresh
        for worker in workers:
            worker.log_message.connect(
                alive_forwarding_callback(frame, "log"), Qt.ConnectionType.QueuedConnection
            )
            worker.backup_progress.connect(
                alive_forwarding_callback(frame, "_log_backup_progress"),
                Qt.ConnectionType.QueuedConnection,
            )
            frame._track_worker(worker)
        frame.status_bar.setText(tr("正在执行批量操作，请等待完成。"))
        frame._update_selection_ui()
        self._start_next_worker()
        if not frame._batch_workers:
            self._finish_batch()

    def cancel_pending(self) -> None:
        """撤销排队任务和归档内未发出的命令；在途写操作仍由原设备的线程收尾。"""
        frame = self._frame
        pending = getattr(frame, "_batch_pending", [])
        frame._batch_pending = []
        for worker in pending:
            worker.abort()
            frame._batch_workers.discard(worker)
            frame._prune_worker(worker)
        # 一个归档线程可串行执行多次安装或拉取。失选后即使立即重选，也不续发旧请求。
        if (frame._batch_workers and frame._batch_action in {"backup", "restore"}
                and not self._archive_stop_requested):
            self._archive_stop_requested = True
            for worker in frame._batch_workers:
                worker.abort()
            if not frame._closing:
                label = tr("备份") if frame._batch_action == "backup" else tr("恢复")
                frame.log(f"{label}：{tr('正在取消')}")

    def _start_next_worker(self) -> None:
        """仅在上一 worker 完成且原设备仍可操作时消耗下一项。"""
        frame = self._frame
        while getattr(frame, "_batch_pending", None):
            if not frame._can_modify_apps() or frame._batch_user_id != frame._android_user_id:
                self.cancel_pending()
                return
            if self._start_one(frame._batch_pending.pop(0)):
                return

    def _start_one(self, worker) -> bool:
        """同步拒绝交给外层循环推进，异步拒绝按普通终态推进，避免重复派发。"""
        frame = self._frame
        starting = True

        def not_started():
            if worker not in frame._batch_workers:
                return
            if not frame._closing:
                frame._on_operation_feedback("error", tr("无法启动应用任务，请重试。"))
            if starting:
                frame._batch_workers.discard(worker)
            frame._prune_worker(worker)

        start_checked(frame, worker, not_started)
        starting = False
        return worker in frame._batch_workers

    def _on_batch_worker_finished(self, worker):
        """串行推进批次；所有终态（包括失败）汇合后至多刷新一次。"""
        frame = self._frame
        if worker not in frame._batch_workers:
            return
        frame._batch_workers.discard(worker)
        if frame._closing or not frame._can_operate():
            self.cancel_pending()
        else:
            self._start_next_worker()
        if frame._batch_workers:
            completed = frame._batch_total - len(frame._batch_workers)
            frame.status_bar.setText(tr("{value0}：已完成 {value1}/{value2}").format(
                value0=self._action_label(frame._batch_action), value1=completed,
                value2=frame._batch_total,
            ))
            frame._update_selection_ui()
            return
        self._finish_batch()

    def _finish_batch(self) -> None:
        """汇合已完成或启动失败的批次，只恢复准入，不合成业务成功。"""
        frame = self._frame
        refresh = getattr(frame, "_batch_refresh", True)
        frame._batch_action = ""
        frame._batch_total = 0
        frame._update_selection_ui()
        if frame._can_operate():
            frame.status_bar.setText(tr("就绪"))
            if refresh:
                frame._load_apps()

    def _backup_selected(self):
        from . import page as _app_manager

        if self._batch_action_blocked():
            return
        user_id = self._frame._android_user_id
        pkgs = self._frame._get_selected_pkgs()
        if not pkgs:
            FluentMessageBox.warning(
                self._frame,
                tr("未选择应用"),
                tr("请先选择应用。"),
            )
            return
        sd = QFileDialog.getExistingDirectory(
            self._frame, tr("备份目录"), self._frame._global_save_dir()
        )
        if (
            not sd or self._batch_action_blocked()
            or user_id != self._frame._android_user_id
        ):
            return
        workers = [
            _app_manager.AppManagerWorker(
                self._frame.device_ip, "backup_app", package_name=pkg, save_dir=sd,
                user_id=user_id,
            )
            for pkg in pkgs
        ]
        self._submit_batch(workers, "backup", refresh=False)

    def _restore_apps(self):
        from . import page as _app_manager

        if self._batch_action_blocked():
            return
        user_id = self._frame._android_user_id
        files, _ = QFileDialog.getOpenFileNames(
            self._frame, tr("选择备份 ZIP 文件"), "", tr("ZIP 文件 (*.zip)")
        )
        if (
            not files or self._batch_action_blocked()
            or user_id != self._frame._android_user_id
        ):
            return
        w = _app_manager.AppManagerWorker(
            self._frame.device_ip, "restore_apps", file_paths=files,
            user_id=user_id,
        )
        self._submit_batch([w], "restore", refresh=True)

    def _show_details(self):
        packages = self._frame._get_selected_pkgs()
        if not packages:
            FluentMessageBox.warning(
                self._frame,
                tr("未选择应用"),
                tr("请先选择一个应用。"),
            )
            return
        pkg = packages[0]
        if pkg:
            self._frame._show_details_for(pkg)

    def _create_preset(self):
        if not self._frame.selected_packages:
            FluentMessageBox.warning(
                self._frame,
                tr("未选择应用"),
                tr("请先选择应用。"),
            )
            return
        dlg = FluentDialog(self._frame)
        dlg.setWindowTitle(tr("创建预设"))
        dlg.setMinimumSize(380, 280 + dlg.TITLE_BAR_HEIGHT)
        dlg.resize(380, 280 + dlg.TITLE_BAR_HEIGHT)
        dlg.setFont(BaseStyles.font_for_role(FontRole.UI))
        lo = QVBoxLayout(dlg)
        lo.addWidget(apply_label_role(BodyLabel(tr("预设名称")), FontRole.UI))
        ni = LineEdit()
        lo.addWidget(ni)
        lo.addWidget(apply_label_role(BodyLabel(tr("作者（可选）")), FontRole.UI))
        ai = LineEdit()
        lo.addWidget(ai)
        lo.addWidget(apply_label_role(BodyLabel(tr("说明（可选）")), FontRole.UI))
        di = use_smooth_scroll(TextEdit())
        di.setMaximumHeight(60)
        lo.addWidget(di)
        button_row = QHBoxLayout()
        button_row.addStretch(1)
        cancel_button = PushButton()
        configure_button(
            cancel_button,
            text=tr("取消"),
            tooltip=tr("关闭并取消创建预设"),
        )
        create_button = PrimaryPushButton()
        configure_button(
            create_button,
            text=tr("创建"),
            tooltip=tr("创建此应用预设"),
        )
        create_button.setDefault(True)
        cancel_button.clicked.connect(dlg.reject)
        create_button.clicked.connect(dlg.accept)
        button_row.addWidget(cancel_button)
        button_row.addWidget(create_button)
        lo.addLayout(button_row)
        dlg.finalize_fluent_layout(lo)
        fit_secondary_window_to_owner_screen(
            dlg,
            self._frame,
            minimum_floor=dlg.minimumSize(),
        )
        accepted = False
        preset_fields: tuple[str, str, str] | None = None
        try:
            accepted = bool(dlg.exec())
            if accepted:
                preset_fields = (
                    ni.text().strip(),
                    ai.text().strip(),
                    di.toPlainText().strip(),
                )
        finally:
            # 模态 exec 返回后先复制控件值，再显式排队释放，避免关闭即销毁导致悬空访问。
            dlg.deleteLater()
        if not accepted or preset_fields is None:
            return
        name, author, description = preset_fields
        name = name or tr("新建预设")
        data = {
            "name": name,
            "author": author,
            "description": description,
            "selected_packages": sorted(list(self._frame.selected_packages)),
        }
        fp, _ = QFileDialog.getSaveFileName(
            self._frame, tr("保存预设"), name + ".json", "JSON (*.json)"
        )
        if fp:
            try:
                atomic_write_text(fp, json.dumps(data, indent=4, ensure_ascii=False))
            except (OSError, TypeError, ValueError) as exc:
                self._frame._report_preset_error("save", exc)
                return
            self._frame.log(
                tr("已保存预设“{value0}”，包含 {value1} 个应用。").format(
                    value0=name, value1=len(data["selected_packages"])
                )
            )

    def _load_preset(self):
        fp, _ = QFileDialog.getOpenFileName(self._frame, tr("加载预设"), "", "JSON (*.json)")
        if not fp:
            return
        try:
            with open(fp, encoding="utf-8") as f:
                data = json.load(f)
            self._frame._validate_preset(data)
        except (OSError, json.JSONDecodeError, ValueError, TypeError) as exc:
            self._frame._report_preset_error("load", exc)
            return
        pkgs = set(data.get("selected_packages", []))
        if not pkgs:
            self._frame.log(tr("预设没有包含应用。"))
            return
        available_packages = set()
        for r in range(self._frame.model.rowCount()):
            pkg_item = self._frame.model.item(r, 2)
            if pkg_item is None:
                continue
            p = pkg_item.text()
            if p:
                available_packages.add(p)
        self._frame.selected_packages.clear()
        self._frame.selected_packages.update(pkgs & available_packages)
        self._frame._sync_selection_views()
        self._frame.log(
            tr("已加载预设“{value0}”，选中 {value1} 个应用。").format(
                value0=data.get("name", "?"), value1=len(self._frame.selected_packages)
            )
        )

    @staticmethod
    def _validate_preset(data) -> None:
        if not isinstance(data, dict):
            raise ValueError(tr("预设根节点必须是 JSON 对象。"))
        packages = data.get("selected_packages")
        if not isinstance(packages, list) or any(
            not isinstance(package, str) or not package.strip() for package in packages
        ):
            raise ValueError(tr("预设 selected_packages 必须是有效包名列表。"))
        for field in ("name", "author", "description"):
            if field in data and not isinstance(data[field], str):
                raise ValueError(tr('预设字段 {value0} 必须是文本。').format(value0=field))

    def _report_preset_error(self, action: str, error: Exception) -> None:
        action_text = tr("保存") if action == "save" else tr("加载")
        message = tr('无法{value0}预设：{value1}').format(value0=action_text, value1=error)
        FluentMessageBox.critical(
            self._frame,
            tr("预设错误"),
            message,
        )
        self._frame.status_bar.setText(message)
        self._frame.log(message)

    def _track_worker(self, w):
        w.setParent(self._frame)
        if hasattr(w, "operation_feedback"):
            w.operation_feedback.connect(
                alive_forwarding_callback(self._frame, "_on_operation_feedback"),
                Qt.ConnectionType.QueuedConnection,
            )
        w.finished.connect(
            alive_callback(self._frame, "_prune_worker", w), Qt.ConnectionType.QueuedConnection
        )
        self._frame._workers.append(w)

    def _prune_worker(self, w):
        if defer_worker_release(self._frame, w):
            return
        if w in self._frame._workers:
            self._frame._workers.remove(w)
        # finished 可能早于原生线程退出。等现有退出检查允许回收，再放行下一项。
        if w in self._frame._batch_workers:
            self._frame._on_batch_worker_finished(w)
        if is_qobject_alive(w) and hasattr(w, "deleteLater"):
            w.deleteLater()
        maybe_finish = getattr(self._frame, "_maybe_finish_dispose", None)
        if callable(maybe_finish):
            maybe_finish()
