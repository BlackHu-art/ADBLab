"""实时日志命令栏的设备操作。页面缓存与设备日志有独立的清除和保存入口。"""

import time
import weakref
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QObject, QTimer, Slot
from PySide6.QtWidgets import QFileDialog
from qfluentwidgets import Action, FluentIcon

from core.settings_manager import AppSettings
from gui.dialogs.lifecycle import is_qobject_alive
from gui.i18n import tr
from gui.workers.log_export import DeviceLogExportWorker
from services.logs.devices import LogTarget
from services.logs.export import ExportRequest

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
            if page.ios_udid is None:
                action.setEnabled(allowed and self._dispatch is not None)
                continue
            key, icon, label, title, hint = command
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
            self._dispatch(kind, page.device_ip)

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
        page.status_bar.setText(tr("导出中"))
        stream.launch_export(DeviceLogExportWorker(request, path, page), path)

    def export_state_changed(self, busy: bool):
        """只在导出任务准入和释放时更新设备按钮，避免随每批日志反复重绘。"""
        if not busy:
            self._ios_kind = ""
        self.refresh()
