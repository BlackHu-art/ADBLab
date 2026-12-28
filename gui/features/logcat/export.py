"""实时日志命令栏的设备操作。页面缓存与设备日志有独立的清除和保存入口。"""

import time
import weakref
from collections.abc import Callable
from datetime import datetime
from functools import partial
from pathlib import Path

from PySide6.QtCore import QObject, QTimer, Signal, Slot
from PySide6.QtWidgets import QFileDialog
from qfluentwidgets import Action, FluentIcon

from core.settings_manager import AppSettings
from gui.dialogs.lifecycle import is_qobject_alive
from gui.i18n import tr
from gui.notifications import show_toast
from gui.workers.log_export import DeviceLogExportWorker
from services.logs.devices import LogTarget
from services.logs.export import ExportRequest
from services.tasks.action_results import ActionResult

_ANDROID = (
    ("bugreport", FluentIcon.DEVELOPER_TOOLS, "Bugreport", "生成 Bugreport",
     "收集 Android bugreport"),
    ("anr", FluentIcon.INFO, "ANR", "提取 ANR", "提取应用无响应报告"),
    ("history", FluentIcon.SAVE_AS, "提取日志", "提取日志", "从当前设备提取日志到保存目录"),
    ("cleanup", FluentIcon.BROOM, "清理日志", "清理设备日志", "清除当前设备日志，保留页面内容"),
)
_IOS = (
    ("history", FluentIcon.SAVE_AS, "提取日志", "系统日志归档", "提取最近 10 分钟的系统日志原件"),
    ("crash", FluentIcon.DOCUMENT, "崩溃报告", "崩溃报告", "复制崩溃报告，保留设备原件"),
)


class LogReports(QObject):
    """Android 复用主窗已有任务，iOS 使用日志页原有的受监督导出线程。"""

    _dismiss_notices = Signal()

    def __init__(self, page, dispatch, available):
        super().__init__(page)
        self._page = weakref.ref(page)
        self.commands = _IOS if page.ios_udid is not None else _ANDROID
        self._dispatch = dispatch
        self._available = available
        self._confirm = QTimer(self)
        self._confirm.setSingleShot(True)
        self._confirm.timeout.connect(self.reset_cleanup)
        self._armed: Action | None = None
        self._previous_status = ("", "")
        self._ios_kind = ""
        self.open_artifact: Callable[[str, bool], None] | None = None
        self.report_kinds: dict[str, str] = {}
        self._submitting = ""
        self._running: dict[str, str] = {}

    def _allowed(self) -> bool:
        page = self._page()
        return bool(
            page is not None and is_qobject_alive(page) and page._can_operate_device()
            and (self._available is None or self._available(page.device_ip, page.ios_udid))
        )

    def refresh(self):
        page = self._page()
        if page is None or not is_qobject_alive(page):
            return
        allowed = self._allowed()
        if not allowed:
            self.reset_cleanup()
        for button, command in zip(page.report_buttons, self.commands, strict=True):
            action = button.action()
            key, icon, label, title, hint = command
            if page.ios_udid is None:
                busy = key in self._running
                action.setEnabled(allowed and self._dispatch is not None and not busy)
                if self._armed is action:
                    continue
                if busy:
                    # 保持各按钮的原始名称和宽度，多个报告并行时仍能区分任务。
                    icon = FluentIcon.HISTORY
                    hint = "正在执行，可在任务中心查看进度。"
            else:
                busy = self._ios_kind == key
                action.setEnabled(busy or (allowed and page._stream_controller._can_export()))
                if busy:
                    icon = FluentIcon.CANCEL
                    label = title = hint = "取消导出"
            action.setIcon(icon.icon())
            action.setText(tr(label))
            action.setToolTip(tr(hint))
            action.setProperty("accessibleName", tr(title))
            button.setAccessibleName(tr(title))
            button.setAccessibleDescription(tr(hint))

    def deactivate(self) -> None:
        """提示属于主窗口，离开本设备时撤下文件入口，后台任务继续。"""
        self.reset_cleanup()
        self._dismiss_notices.emit()

    @Slot()
    def reset_cleanup(self):
        """切页、失选和超时均撤销待确认的设备清理。"""
        self._confirm.stop()
        if self._armed is not None:
            self._armed.setText(tr("清理日志"))
            self._armed = None
            page = self._page()
            if page is not None and is_qobject_alive(page):
                status = page.status_bar
                if status.compactText() == tr("请确认清理"):
                    status.setText(*self._previous_status)

    @Slot()
    def request(self):
        action = self.sender()
        if not isinstance(action, Action) or not action.isEnabled():
            return
        page = self._page()
        if page is None or not is_qobject_alive(page):
            return
        kind = action.data()
        if self._ios_kind == kind:
            worker = page._stream_controller._export_worker
            if worker is not None:
                worker.requestInterruption()
            return
        confirmed = self._armed is action and self._confirm.isActive()
        self.reset_cleanup()
        if not self._allowed():
            self.refresh()
            return
        if page.ios_udid is not None:
            self._ios_export(page, kind)
        elif kind == "cleanup" and not confirmed:
            # 清空页面可随时再次采集，设备缓冲一旦删除无法恢复。就地确认，不弹窗。
            self._armed = action
            action.setText(tr("确认清理"))
            self._confirm.start(4000)
            status = page.status_bar
            self._previous_status = status.text(), status.compactText()
            status.setText(
                tr("再次点击清理当前设备日志，此操作不可撤销"), tr("请确认清理"),
            )
        elif self._dispatch is not None:
            # ActionResults 在提交设备命令前同步发布首个运行态，仅在本次点击内接收新编号。
            self._submitting = kind
            try:
                self._dispatch(kind, page.device_ip)
            finally:
                self._submitting = ""

    @Slot(object)
    def present(self, result: ActionResult) -> None:
        """同一命令也可从应用页发起，后续回执只按当前日志页已接收的请求编号处理。"""
        page = self._page()
        kind = self.report_kinds.get(result.spec.key)
        if (not kind or page is None or not is_qobject_alive(page) or page._closing
                or result.targets != (page.device_ip,)):
            return
        if result.state == "running":
            if self._submitting != kind or kind in self._running:
                return
            self._running[kind] = result.request_id
        elif self._running.get(kind) == result.request_id:
            del self._running[kind]
        else:
            return
        self.refresh()
        title = tr(result.spec.title)
        state = {
            "running": tr("执行中"), "succeeded": tr("已完成"), "failed": tr("失败"),
            "partial": tr("部分成功"), "cancelled": tr("已取消"),
        }[result.state]
        # 已经进入二次确认时不覆盖清理提示；确认到期后恢复最新任务状态。
        feedback = f"{title} · {state}", state
        if self._armed is not None:
            self._previous_status = feedback
        else:
            page.status_bar.setText(*feedback)
        if result.state == "succeeded":
            path = next((p for item in result.items for p in item.artifacts), "")
            self.notify_success(title, path)

    def notify_success(self, title: str, path: str) -> None:
        """只给当前可见页面提示；文件夹入口沿用主窗口的后台附件队列。"""
        page = self._page()
        if (page is None or not is_qobject_alive(page) or page._closing
                or not page._view_active or not page.isVisible()):
            return
        open_folder = (
            partial(self.open_artifact, path, True) if path and self.open_artifact else None
        )
        # 同名提示默认只延长显示时间，连续导出时必须一并换掉旧文件夹的回调。
        notice = show_toast(
            page, title, tr("结果文件已保存。") if path else tr("操作已完成"),
            level="success", action_text=tr("打开文件夹") if open_folder else None,
            on_action=open_folder, key=f"{page._supervisor_owner_id}:{title}",
        )
        if notice is not None:
            self._dismiss_notices.connect(notice.close)

    def _ios_export(self, page, kind: str):
        stream = page._stream_controller
        if not stream._can_export() or kind not in ("history", "crash"):
            return
        target = LogTarget(page.device_ip, page.ios_udid)
        name = f"{target.tag}_{kind}_{datetime.now():%Y%m%d_%H%M%S}.zip"
        path, _ = QFileDialog.getSaveFileName(
            page, tr("系统日志归档") if kind == "history" else tr("崩溃报告"),
            str(Path(AppSettings.instance().save_directory) / name), tr("压缩包 (*.zip)"),
        )
        if not path or not stream._can_export() or not self._allowed():
            return
        request = ExportRequest(
            "device", (target,), attachments=(kind,),
            since=int(time.time() - 600) if kind == "history" else 0,
        )
        self._ios_kind = kind
        stream.launch_export(DeviceLogExportWorker(request, path, page), path)

    def export_state_changed(self, busy: bool):
        """只在导出任务准入和释放时更新设备按钮，避免随每批日志反复重绘。"""
        if not busy:
            self._ios_kind = ""
        self.refresh()
