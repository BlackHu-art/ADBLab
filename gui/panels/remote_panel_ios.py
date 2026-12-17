"""在远控页独立管理 USB 苹果设备的选择、预览进程和逐台任务。"""

import sys
from collections.abc import Mapping
from dataclasses import dataclass
from uuid import uuid4

from PySide6.QtCore import QObject, Signal, Slot

from gui.i18n import tr
from gui.session_tasks import SessionTaskSnapshot
from gui.widgets.device_context_bar import DeviceRowOperation
from gui.workers.ios_mirror import IOSMirrorBindings, IOSMirrorProcess
from services.devices.device_capabilities import trusted_ios_target

_USB_REENUMERATES = sys.platform == "win32"


@dataclass
class _Preview:
    device: str
    label: str
    key: str
    revision: int
    process: IOSMirrorProcess | None
    state: str = "connecting"
    error: str = ""
    restore_failed: bool = False
    first_frame_delayed: bool = False

    @property
    def detail(self) -> str:
        """等待提示只属于首帧前；停止和错误阶段分别使用原有说明。"""
        if self.state == "connecting" and self.first_frame_delayed:
            return tr("请点亮设备屏幕，画面会自动出现。")
        return self.error


class IOSMirrors(QObject):
    """GUI 线程持有每次启动的进程归属。扫描故障保留会话，确认拔线才请求停止。"""

    changed = Signal()

    def __init__(self, parent: QObject):
        super().__init__(parent)
        self.bindings = IOSMirrorBindings()
        self.records: dict[str, dict[str, str]] = {}
        self._enumerated: set[str] = set()
        self.selection: tuple[str, ...] = ()
        self.discovery = "scanning"
        self.stopping_all = False
        self.sessions: dict[str, _Preview] = {}
        self._numbers: dict[str, int] = {}
        self._next_number = 1
        self._sources: dict[QObject, _Preview] = {}

    def create_process(self, udid: str, product_type: str = "") -> IOSMirrorProcess:
        """本页设备共用 USB 绑定表，工作线程持有独立设备的进程。"""
        # 进程线程可能短暂比直接关闭的面板更长寿；会话和退出监督器保存强引用。
        return IOSMirrorProcess(udid, bindings=self.bindings, product_type=product_type)

    def set_devices(self, records: Mapping[str, Mapping[str, str]], state: str) -> None:
        if (self.discovery == state and self._enumerated == records.keys()
                and self.records == records):
            return
        self.discovery = state
        self._enumerated = set(records)
        current = {key: dict(record) for key, record in records.items()}
        if _USB_REENUMERATES:
            # Windows 切入 QuickTime USB 配置时，正常发现接口可能暂时或持续消失。
            # 该阶段保留原会话；只有采集终态、首帧超时或显式停止能判定镜像结束。
            for device, session in self.sessions.items():
                if session.process is not None and device in self.records and device not in current:
                    current[device] = self.records[device]
        self.records = current
        for key in self.records:
            if key not in self._numbers:
                self._numbers[key] = self._next_number
                self._next_number += 1
        if state == "ready":
            self.selection = self.selected_targets()
            for device in self.sessions.keys() - self.records.keys():
                self.stop(device)
        self._numbers = {key: n for key, n in self._numbers.items() if key in self.records
                         or (key in self.sessions and self.sessions[key].process is not None)}
        self.changed.emit()

    def set_selection(self, devices: list[str]) -> None:
        """失败时保留原选择，只有可信快照才可改写用户目标。"""
        if self.discovery != "ready":
            return
        selected = tuple(dict.fromkeys(device for device in devices if self.admitted(device)))
        if self.selection != selected:
            self.selection = selected
            self.changed.emit()

    def selected_targets(self) -> tuple[str, ...]:
        """批量启动和列表呈现使用相同的就绪设备。"""
        return tuple(device for device in self.selection if self.admitted(device))

    def admitted(self, device: str) -> bool:
        record = self.records.get(device)
        return bool(self.discovery == "ready" and device in self._enumerated and record
                    and trusted_ios_target(record))

    def labels(self) -> dict[str, str]:
        labels = {}
        for device, record in self.records.items():
            number = f"Apple {self._numbers[device]}"
            name = record.get("name") or record.get("Model") or tr("Apple 设备")
            labels[device] = f"{number} · {name}"
        return labels

    def request_operation(
        self, device: str, action: str, operation: DeviceRowOperation, label: str,
    ) -> None:
        """复核最新行操作，已失选的运行中窗口仍可查看和停止。"""
        if not operation.enabled:
            return
        if action == "stop" and operation.action in {"focus", "stop"}:
            self.stop(device)
        elif action == operation.action:
            if action == "focus":
                self.focus(device)
            elif action in {"start", "retry"}:
                self.start(device, label)

    def start(self, device: str, label: str) -> None:
        """按本次发现的 USB 身份启动；各代次的退出或晚到首帧只修改自己的会话。"""
        previous = self.sessions.get(device)
        if (device not in self.selection or not self.admitted(device)
                or (previous and previous.process is not None)):
            return
        record = self.records[device]
        process = self.create_process(record["udid"], record.get("Model", ""))
        session = _Preview(
            device, label, previous.key if previous else f"session:remote-device:{uuid4().hex}",
            previous.revision + 1 if previous else 1, process,
        )
        self.sessions[device] = session
        self._sources[process] = session
        process.waiting_for_frame.connect(self._waiting_for_frame)
        process.ready.connect(self._ready)
        process.failed.connect(self._failed)
        process.cleanup_failed.connect(self._cleanup_failed)
        process.finished.connect(self._finished)
        process.start()
        self.changed.emit()

    @Slot()
    def _waiting_for_frame(self) -> None:
        session = self._sources.get(self.sender())
        if (session is not None and session.state == "connecting"
                and not session.first_frame_delayed):
            session.first_frame_delayed = True
            self.changed.emit()

    @Slot()
    def _ready(self) -> None:
        session = self._sources.get(self.sender())
        if session is not None and session.state == "connecting":
            session.state = "ready"
            self.changed.emit()

    @Slot(str)
    def _failed(self, message: str) -> None:
        session = self._sources.get(self.sender())
        if session is not None and session.state not in {"stopping", "failed"}:
            session.state = "failed"
            session.error = message
            self.changed.emit()

    @Slot(str)
    def _cleanup_failed(self, message: str) -> None:
        """用户请求停止后仍保留原会话的 USB 恢复失败，晚到的首帧不覆盖它。"""
        session = self._sources.get(self.sender())
        if session is not None:
            session.restore_failed = True
            session.state = "failed"
            session.error = message
            self.changed.emit()

    @Slot()
    def _finished(self) -> None:
        source = self.sender()
        session = self._sources.pop(source, None)
        if session is None:
            return
        if session.state != "failed":
            session.state = "stopped"
        session.process = None
        source.deleteLater()
        if _USB_REENUMERATES and session.device not in self._enumerated:
            self.records.pop(session.device, None)
            self._numbers.pop(session.device, None)
        if self.stopping_all:
            self.stopping_all = bool(self.active_processes())
        self.changed.emit()

    def stop(self, device: str) -> None:
        session = self.sessions.get(device)
        if session is not None and session.process is not None and session.state != "stopping":
            if session.state != "failed":
                session.state = "stopping"
            session.process.stop()
            self.changed.emit()

    def focus(self, device: str) -> None:
        session = self.sessions.get(device)
        if session is not None and session.state == "ready" and session.process is not None:
            session.process.focus()

    def stop_all(self) -> None:
        self.stopping_all = bool(self.active_processes())
        for device in tuple(self.sessions):
            self.stop(device)

    def active_processes(self) -> tuple[IOSMirrorProcess, ...]:
        """在 GUI 线程快照资源，退出监督器只等待这批进程。"""
        return tuple(s.process for s in self.sessions.values() if s.process is not None)

    def restore_budget_seconds(self) -> float:
        """预览可并行释放触控，Windows USB 驱动的恢复时间按设备数量累加。"""
        from gui.workers.ios_mirror import IOS_PREVIEW_STOP_GRACE, windows_usb_stop_budget_seconds

        count = len(self.active_processes())
        if _USB_REENUMERATES:
            return windows_usb_stop_budget_seconds(count)
        return IOS_PREVIEW_STOP_GRACE if count else 0.0

    def operations(self, *, locked: bool, closing: bool) -> dict[str, DeviceRowOperation]:
        result = {}
        for device in self.records.keys() | self.sessions.keys():
            session = self.sessions.get(device)
            state = session.state if session else ""
            detail = session.detail if session else ""
            if session is not None and session.process is not None:
                if state == "ready":
                    result[device] = DeviceRowOperation(
                        tr("镜像中"), "focus", tr("查看窗口"), not closing, True,
                    )
                else:
                    status = {"stopping": tr("正在停止…"), "failed": tr("失败")}.get(
                        state, tr("等待画面") if session.first_frame_delayed else tr("连接中"),
                    )
                    if session.restore_failed:
                        status = tr("停止失败")
                    result[device] = DeviceRowOperation(
                        status, "stop", tr("停止投屏"), not closing and state == "connecting",
                        True, detail,
                    )
                continue
            if device not in self.records:
                continue
            status = {"failed": tr("失败"), "stopped": tr("已停止")}.get(state, tr("待启动"))
            if session is not None and session.restore_failed:
                status = tr("停止失败")
            elif not self.admitted(device):
                if self.discovery != "ready":
                    status, detail = tr("暂不可用"), tr("请检查 Apple USB 设备连接后刷新")
                else:
                    status = tr("等待授权")
                    detail = {
                        "locked": tr("请解锁设备"),
                        "untrusted": tr("请解锁设备并信任此电脑"),
                    }.get(self.records[device].get("trust", ""), tr("信任状态待确认"))
            result[device] = DeviceRowOperation(
                status, "retry" if state == "failed" else "start",
                tr("重试") if state == "failed" else tr("启动投屏"),
                not closing and not locked and device in self.selection and self.admitted(device),
                False, detail,
            )
        return result

    def snapshots(self, *, closing: bool) -> tuple[SessionTaskSnapshot, ...]:
        states = {"connecting": "starting", "ready": "running", "stopping": "stopping",
                  "failed": "failed", "stopped": "cancelled"}
        descriptions = {"connecting": tr("连接中"), "ready": tr("镜像中"),
                        "stopping": tr("正在停止…"), "stopped": tr("已停止")}
        return tuple(
            SessionTaskSnapshot(
                session.key, str(session.revision), "remote", states[session.state],
                session.process is not None,
                not closing and session.state in {"connecting", "ready"}, (session.label,),
                session.detail or descriptions.get(session.state, tr("失败")),
                busy=session.state in {"connecting", "stopping"},
            )
            for session in self.sessions.values()
        )
