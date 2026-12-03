"""远控设备列表只展示已采集的快照，目标选择和投屏操作交由宿主确认。"""

from collections import Counter
from collections.abc import Mapping, Sequence
from functools import partial

from PySide6.QtCore import QEvent, QPoint, QSignalBlocker, Qt, Signal
from PySide6.QtGui import QMouseEvent
from PySide6.QtWidgets import (
    QBoxLayout,
    QGridLayout,
    QHBoxLayout,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    BodyLabel,
    CheckBox,
    HorizontalSeparator,
    IconWidget,
    PushButton,
    TransparentPushButton,
)

from gui.i18n import tr
from gui.pages.device_hub import (
    _connection_kind,
    _device_name,
    _DeviceHeaderLabel,
    _metadata_text,
    _overview_device_name,
)
from gui.styles import BaseStyles, FontRole
from gui.styles.fluent import apply_focus_indicator, apply_font_role, apply_label_role
from gui.styles.icon_loader import DEVICE_ICON, ResourceIcon
from gui.widgets.collapsible_tools import ContentReveal
from gui.widgets.device_context_bar import DeviceRowOperation

_ROW_SPACING = 7
_INFO_ICON_SIDE = 18
_FIELD_ICON_SPACING = 4


def _battery_icon(level: str, status: str) -> str:
    if status == "充电中":
        return "battery-charging.svg"
    digits = level.rstrip("%").strip()
    power = int(digits) if digits.isascii() and digits.isdecimal() and len(digits) <= 3 else -1
    if status == "已充满" or power >= 95:
        return "battery-full.svg"
    if 0 <= power <= 15:
        return "battery-warning.svg"
    if 15 < power <= 30:
        return "battery-low.svg"
    return "battery-high.svg" if power > 65 else "battery-medium.svg"


class _DeviceFields(QWidget):
    """概览按相同字段对齐各台设备，详情只排列已采集的值。"""

    def __init__(self, specs: list[tuple[str, str]], *, detailed: bool, parent: QWidget) -> None:
        super().__init__(parent)
        self.detailed = detailed
        self.grid = QGridLayout(self)
        self.grid.setContentsMargins(0, _ROW_SPACING + (4 if detailed else 0), 0,
                                     3 if detailed else 0)
        self.grid.setHorizontalSpacing(0)
        self.grid.setVerticalSpacing(8)
        self.grid.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.cells = []
        self.captions = []
        self._arrangement = ((), 0)
        for title, resource in specs:
            cell = QWidget(self)
            block = QVBoxLayout(cell)
            block.setContentsMargins(0, 0, 8, 0)
            block.setSpacing(1)
            line = QHBoxLayout()
            line.setSpacing(_FIELD_ICON_SPACING)
            icon = IconWidget(ResourceIcon(resource), cell)
            icon.setFixedSize(_INFO_ICON_SIDE, _INFO_ICON_SIDE)
            line.addWidget(icon)
            caption = apply_label_role(
                _DeviceHeaderLabel(cell), FontRole.UI_SMALL, color_key="TEXT_SECONDARY"
            )
            caption.setText(title)
            caption.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
            self.captions.append(caption)
            line.addWidget(caption, 1)
            block.addLayout(line)
            value = apply_label_role(
                _DeviceHeaderLabel(cell), FontRole.UI, color_key="TEXT_PRIMARY",
            )
            value.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
            block.addWidget(value)
            cell.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
            self.cells.append((cell, icon, value, title))
            cell.hide()
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Maximum)
        self.refresh_fonts()

    def refresh_fonts(self) -> None:
        for caption, (_, _, value, _) in zip(self.captions, self.cells):
            apply_font_role(caption, FontRole.UI_SMALL)
            apply_font_role(value, FontRole.UI)
        # 列数按完整字段名和常见读数决定，不随单台设备上报的值或缺失字段改变。
        caption_width = max(label.sizeHint().width() for label in self.captions)
        sample = "128.0 GiB / 256.0 GiB" if self.detailed else "1080 × 2400"
        metrics = self.cells[0][2].fontMetrics()
        caption_width += _INFO_ICON_SIDE + _FIELD_ICON_SPACING
        self._column_width = max(caption_width, metrics.horizontalAdvance(sample)) + 20
        self.arrange()

    def set_values(self, values: tuple[str, ...]) -> bool:
        for (cell, _, label, title), value in zip(self.cells, values):
            if label.text() != value:
                label.setText(value)
                cell.setToolTip(f"{title} · {value}" if value else "")
                label.setAccessibleName(cell.toolTip())
            cell.setVisible(bool(value))
        self.arrange()
        return any(values)

    def arrange(self) -> None:
        shown = tuple(i for i, (cell, _, _, _) in enumerate(self.cells) if not cell.isHidden())
        capacity = self.width() // self._column_width
        modes = (3, 2, 1) if self.detailed else (4, 2, 1)
        columns = next((count for count in modes if count <= capacity), 1)
        if (shown, columns) == self._arrangement:
            return
        self._arrangement = (shown, columns)
        for cell, _, _, _ in self.cells:
            self.grid.removeWidget(cell)
        for column in range(max(columns, self.grid.columnCount())):
            self.grid.setColumnStretch(column, int(column < columns))
        for position, index in enumerate(shown):
            slot = position if self.detailed else index
            self.grid.addWidget(self.cells[index][0], slot // columns, slot % columns)
        self.updateGeometry()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if event.size().width() != event.oldSize().width():
            self.arrange()


class _RemoteDeviceRow(QWidget):
    def __init__(self, device: str, parent: QWidget, *, ios: bool = False) -> None:
        super().__init__(parent)
        self.device = device
        self.ios = ios
        self.action = ""
        self._selection_pressed = False
        self._snapshot = None
        self._meta = None
        self._status_color = "TEXT_SECONDARY"
        # 离线任务返回时仍可程序化聚焦整行；Tab 只访问行内的可操作控件。
        self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self.setMinimumWidth(1)
        grid = self.grid = QGridLayout()
        grid.setContentsMargins(0, 9, 4, 9)
        grid.setHorizontalSpacing(8)
        # 行距随各行内容一起显示，裁剪区从零开始展开时不会突然多出一行间距。
        grid.setVerticalSpacing(0)
        grid.setColumnStretch(3, 1)
        outer.addLayout(grid)
        self.check_box = CheckBox(self)
        self.check_box.setFixedWidth(self.check_box.sizeHint().height())
        grid.addWidget(self.check_box, 0, 1, Qt.AlignmentFlag.AlignVCenter)
        mobile = self.mobile = IconWidget(DEVICE_ICON, self)
        mobile.setFixedSize(32, 32)
        grid.addWidget(mobile, 0, 2, Qt.AlignmentFlag.AlignVCenter)
        identity = QHBoxLayout()
        identity.setSpacing(6)
        self.name_label = apply_label_role(
            _DeviceHeaderLabel(self), FontRole.UI, color_key="TITLE_COLOR", bold=True
        )
        self.name_label.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self.name_label.setMinimumWidth(1)
        self.number_label = BodyLabel(self)
        conn = "USB" if ios else _connection_kind(device)
        self.connection_label = BodyLabel(conn, self)
        connection = IconWidget(
            ResourceIcon(
                "wifi-high.svg"
                if conn == tr("无线")
                else "monitor.svg"
                if conn == tr("模拟器")
                else "usb.svg"
            ),
            self,
        )
        connection.setFixedSize(_INFO_ICON_SIDE, _INFO_ICON_SIDE)
        identity.addWidget(self.name_label)
        identity.addWidget(self.number_label)
        identity.addSpacing(4)
        identity.addWidget(connection)
        identity.addWidget(self.connection_label)
        identity.addStretch(1)
        grid.addLayout(identity, 0, 3)
        self.controls = QHBoxLayout()
        self.controls.setSpacing(6)
        self.status_label = BodyLabel(self)
        self.details_button = TransparentPushButton(ResourceIcon("info.svg"), tr("详情"), self)
        self.details_button.setCheckable(True)
        self.details_button.toggled.connect(self._toggle_details)
        self.controls.addWidget(self.status_label)
        self.controls.addWidget(self.details_button)
        self.stop_button = None
        if ios:
            self.stop_button = TransparentPushButton(
                ResourceIcon("stop-circle.svg"), tr("停止"), self
            )
            self.controls.addWidget(self.stop_button)
            self.stop_button.hide()
        self.operation_button = PushButton(ResourceIcon("monitor-play.svg"), tr("启动投屏"), self)
        self.row_buttons = tuple(
            btn for btn in (self.details_button, self.stop_button, self.operation_button)
            if btn is not None
        )
        for button in self.row_buttons:
            # Cocoa 的按钮布局矩形默认扣除光学边距；这里的相邻点击面必须按实际外框排列。
            button.setAttribute(Qt.WidgetAttribute.WA_LayoutUsesWidgetRect)
        self.controls.addWidget(self.operation_button)
        self.controls.setAlignment(Qt.AlignmentFlag.AlignLeft)
        self._compact = False
        grid.addLayout(self.controls, 0, 4)
        self.summary = _DeviceFields(
            [
                (tr("系统版本"), "apple-logo.svg" if ios else "android-logo.svg"),
                (tr("存储"), "hard-drive.svg") if ios else
                (tr("屏幕分辨率"), "frame-corners.svg"),
                (tr("可用存储"), "folder.svg") if ios else (tr("总内存"), "memory.svg"),
                (tr("电池"), "battery-medium.svg"),
            ],
            detailed=False,
            parent=self,
        )
        self._detail_values: tuple[str, ...] = ()
        self.details: _DeviceFields | None = None
        self.details_reveal: ContentReveal | None = None
        grid.addWidget(self.summary, 1, 3, 1, 2)
        self.separator = HorizontalSeparator(self)
        outer.addWidget(self.separator)
        self.apply_style()

    def apply_style(self) -> None:
        apply_label_role(self.name_label, FontRole.UI, color_key="TITLE_COLOR", bold=True)
        for label in (self.number_label, self.connection_label):
            apply_label_role(label, FontRole.UI_SMALL, color_key="TEXT_SECONDARY")
        apply_label_role(self.status_label, FontRole.UI_SMALL, color_key=self._status_color)
        apply_focus_indicator(self.check_box, keyboard_only=True)
        for button in self.row_buttons:
            apply_focus_indicator(button, keyboard_only=True)
            apply_font_role(button, FontRole.UI_SMALL)
        # 同台投屏在准备、就绪、停止、重试间切换，按钮的自然宽度与装饰边框
        # 不能改变目标位置；按当前字号一次预留各状态的点击面。
        for button, labels in (
            (self.details_button, (tr("详情"), tr("收起"))),
            (self.operation_button, (tr("启动投屏"), tr("停止投屏"), tr("查看窗口"), tr("重试"))),
        ):
            metrics = button.fontMetrics()
            hint = button.sizeHint()
            decoration = hint.width() - metrics.horizontalAdvance(button.text())
            disabled_border = 2 if not button.isEnabled() else 0
            width = decoration + max(metrics.horizontalAdvance(text) for text in labels)
            button.setFixedSize(
                width + disabled_border + 2,
                max(
                    BaseStyles.control_height(role=FontRole.UI_SMALL),
                    hint.height() + disabled_border,
                ),
            )
        statuses = (
            tr("待启动"),
            tr("准备中"),
            tr("连接中"),
            tr("镜像中"),
            tr("录制中"),
            tr("失败"),
            tr("已停止"),
            tr("正在停止…"),
            tr("停止失败"),
        )
        status_metrics = self.status_label.fontMetrics()
        self._status_width = max(status_metrics.horizontalAdvance(text) for text in statuses) + 2
        # 设备编号与离线标记可在不同设备上同时出现。为它们统一预留换行空间，
        # 避免同一宽度下只有部分设备把操作移到下一行，造成下方参数左右错位。
        self._compact_width = (
            self._status_width + status_metrics.horizontalAdvance(tr("离线") + " · ")
            + self.details_button.width() + self.operation_button.width()
            + 2 * self.controls.spacing()
            + self.number_label.fontMetrics().horizontalAdvance(tr("设备 {index}").format(index=99))
            + 290
        )
        self._reserve_status()
        self.summary.refresh_fonts()
        if self.details is not None:
            self.details.refresh_fonts()
        self._arrange_controls()

    def _reserve_status(self) -> None:
        current = self.status_label.fontMetrics().horizontalAdvance(self.status_label.text()) + 2
        self.status_label.setFixedWidth(max(current, self._status_width))

    def _can_click_content(self, point: QPoint) -> bool:
        # 已禁用的按钮也会向父控件传递鼠标事件，仍须保留各自独立的点击区域。
        return (
            self.check_box.isEnabled() and self.rect().contains(point)
            and not any(button.geometry().contains(point)
                        for button in (self.check_box, *self.row_buttons) if not button.isHidden())
        )

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._selection_pressed = self._can_click_content(event.position().toPoint())
            if self._selection_pressed:
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._selection_pressed:
            self._selection_pressed = False
            if self._can_click_content(event.position().toPoint()):
                self.check_box.setFocus(Qt.FocusReason.MouseFocusReason)
                self.check_box.click()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def _toggle_details(self, opened: bool) -> None:
        if self.details_reveal is None:
            if not opened:
                return
            # 首次展开时使用最新快照构建详情，避免设备上线时批量创建隐藏控件和动画。
            self.details = _DeviceFields(
                [
                    (tr("型号"), "device-mobile.svg"),
                    (tr("型号标识"), "barcode.svg"),
                    (tr("CPU 架构"), "circuitry.svg"),
                    (tr("系统构建号"), "stack.svg"),
                ] if self.ios else [
                    (tr("硬件平台"), "cpu.svg"),
                    (tr("CPU 架构"), "circuitry.svg"),
                    (tr("API 级别"), "android-logo.svg"),
                    (tr("屏幕密度"), "ruler.svg"),
                    (tr("可用内存"), "memory.svg"),
                    (tr("机身存储"), "hard-drive.svg"),
                ],
                detailed=True, parent=self,
            )
            self.details.set_values(self._detail_values)
            self.details_reveal = ContentReveal(self.details, self.details_button, self)
            self._place_details()
        self.details_reveal.set_expanded(opened)
        self.details_button.setText(tr("收起") if opened else tr("详情"))
        self.details_button.setIcon(ResourceIcon("caret-up.svg" if opened else "info.svg"))

    def _set_metadata(self, meta: Mapping[str, object]) -> None:
        def value(key: str) -> str:
            return _metadata_text(meta.get(key))

        version = value("Aversion") or value("Android Version")
        api = value("SDK Version")
        system = f"Android {version}" if version else f"API {api}" if api else ""
        ram = value("Total Memory")
        level, status = value("Battery Level"), value("Battery Status")
        battery = " ".join(
            filter(None, (level, tr(status) if status in {"充电中", "已充满"} or not level else ""))
        )
        self.summary.cells[3][1].setIcon(ResourceIcon(_battery_icon(level, status)))
        free, total = value("Storage Available"), value("Storage Total")
        summary = ((value("system"), total, free, battery) if self.ios
                   else (system, value("Resolution"), ram, battery))
        self.summary.setVisible(self.summary.set_values(summary))
        storage = " / ".join(
            filter(
                None,
                (
                    tr("{value} 可用").format(value=free) if free else "",
                    tr("{value} 总量").format(value=total) if total else "",
                ),
            )
        )
        self._detail_values = (
            value("model_name") if value("model_name") != _overview_device_name(self.device, meta)
            else "",
            value("Model"), value("CPU Architecture"), value("build_version"),
        ) if self.ios else (
            value("Hardware"),
            value("CPU Architecture"),
            api if version else "",
            value("Density"),
            value("Available Memory"),
            storage,
        )
        if self.details is not None:
            self.details.set_values(self._detail_values)
        has_details = any(self._detail_values)
        self.details_button.setEnabled(has_details)
        if not has_details:
            self.details_button.setChecked(False)

    def update_context(
        self,
        title: str,
        number: str,
        meta: Mapping[str, object],
        *,
        online: bool,
        selected: bool,
        selectable: bool,
        operation: DeviceRowOperation | None,
    ) -> None:
        snapshot = (title, number, online, selected, selectable, operation)
        if meta != self._meta:
            self._meta = dict(meta)
            self._set_metadata(meta)
        if snapshot == self._snapshot:
            return
        self._snapshot = snapshot
        self.name_label.setText(title)
        self.number_label.setText(number)
        self.number_label.setVisible(bool(number))
        human = " · ".join(filter(None, (title, number)))
        self.setAccessibleName(human)
        self.check_box.setAccessibleName(tr("选择 {device}").format(device=human))
        self.check_box.setToolTip(self.check_box.accessibleName())
        self.details_button.setAccessibleName(tr("设备详情") + " · " + human)
        self.details_button.setToolTip(self.details_button.accessibleName())
        self.check_box.setEnabled(selectable and online)
        with QSignalBlocker(self.check_box):
            self.check_box.setChecked(selected)
        self.action = operation.action if operation else "start"
        if self.stop_button is not None:
            self.stop_button.setVisible(self.action == "focus")
            self.stop_button.setEnabled(bool(operation and operation.enabled))
            self.stop_button.setAccessibleName(tr("停止投屏") + " · " + human)
            self.stop_button.setToolTip(self.stop_button.accessibleName())
        status = operation.status if operation else tr("待启动")
        if not online:
            status = tr("离线") + " · " + status
        self.status_label.setText(status)
        self._reserve_status()
        self.status_label.setToolTip(operation.detail if operation and operation.detail else status)
        self._status_color = (
            "LOG_ERROR"
            if operation and operation.status in (tr("失败"), tr("停止失败"))
            else "LOG_SUCCESS"
            if operation and operation.status in (tr("镜像中"), tr("录制中"))
            else "TEXT_SECONDARY"
        )
        apply_label_role(self.status_label, FontRole.UI_SMALL, color_key=self._status_color)
        text = operation.action_text if operation else tr("启动投屏")
        if self.action == "stop":
            text = tr("停止投屏")
        icon = {"stop": "stop-circle.svg", "retry": "arrow-clockwise.svg"}.get(
            self.action, "monitor-play.svg"
        )
        self.operation_button.setIcon(ResourceIcon(icon))
        self.operation_button.setText(text)
        self.operation_button.setAccessibleName(f"{text} · {human}")
        enabled = bool(operation.enabled if operation else True) and (
            self.action in {"stop", "focus"}
            or (self.action in {"start", "retry"} and online and selectable
                and selected)
        )
        self.operation_button.setEnabled(enabled)
        tooltip = (
            operation.detail
            if operation and operation.detail
            else tr("请先勾选这台设备")
            if online and selectable and not selected and not enabled
            else self.operation_button.accessibleName()
        )
        self.operation_button.setToolTip(tooltip)
        self._arrange_controls()

    def _arrange_controls(self) -> None:
        buttons = [button for button in self.row_buttons if not button.isHidden()]
        controls_width = self.status_label.width() + sum(
            button.sizeHint().width() for button in buttons
        ) + len(buttons) * self.controls.spacing()
        direction = (
            QBoxLayout.Direction.TopToBottom
            if controls_width > self.width() - 16
            else QBoxLayout.Direction.LeftToRight
        )
        if self.controls.direction() != direction:
            self.controls.setDirection(direction)
        extra = (self.stop_button.sizeHint().width() + self.controls.spacing()
                 if self.stop_button is not None and not self.stop_button.isHidden() else 0)
        compact = self.width() < self._compact_width + extra
        if self._compact == compact:
            return
        self._compact = compact
        self.grid.removeItem(self.controls)
        self.grid.removeWidget(self.summary)
        self.controls.setContentsMargins(0, _ROW_SPACING if compact else 0, 0, 0)
        if compact:
            self.grid.addWidget(self.summary, 1, 1, 1, 4)
            self.grid.addLayout(self.controls, 2, 1, 1, 4)
        else:
            self.grid.addLayout(self.controls, 0, 4)
            self.grid.addWidget(self.summary, 1, 3, 1, 2)
        self._place_details()

    def _place_details(self) -> None:
        if self.details_reveal is not None:
            self.grid.removeWidget(self.details_reveal)
            column, span = (1, 4) if self._compact else (3, 2)
            self.grid.addWidget(self.details_reveal, 3, column, 1, span)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._arrange_controls()


class RemoteDevicesWidget(QWidget):
    """接收宿主的完整快照，按设备身份保留行、键盘焦点与本地展开状态。"""

    selection_requested = Signal(list)
    operation_requested = Signal(str, str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.rows: dict[str, _RemoteDeviceRow] = {}
        self._connected: tuple[str, ...] = ()
        self._selected: tuple[str, ...] = ()
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(0)
        self._layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.setMinimumWidth(1)
        self._header = QGridLayout()
        self._header.setContentsMargins(0, 6, 0, 6)
        self._header.setHorizontalSpacing(10)
        self._header.setVerticalSpacing(6)
        self._header.setColumnStretch(0, 1)
        self._actions_below = False
        self._focus_signature = ()
        self.count_label = BodyLabel(self)
        self._header.addWidget(self.count_label, 0, 0, Qt.AlignmentFlag.AlignLeft)
        self._actions_line = QHBoxLayout()
        self._actions_line.setSpacing(8)
        self._batch_buttons: list[QWidget] = []
        self._header.addLayout(self._actions_line, 0, 1, Qt.AlignmentFlag.AlignRight)
        self._layout.addLayout(self._header)
        self.empty_label = BodyLabel(self)
        self.empty_label.setWordWrap(True)
        self.empty_label.setContentsMargins(4, 9, 0, 10)
        self._layout.addWidget(self.empty_label)
        BaseStyles.ui_font_changed.connect(self._apply_style)
        BaseStyles.theme_changed.connect(self._apply_style)
        BaseStyles.accent_color_changed.connect(self._apply_style)
        self._apply_style()
        self.set_context([], [], {}, {}, {}, locked=False)

    def _apply_style(self) -> None:
        for label in (self.count_label, self.empty_label):
            apply_label_role(label, FontRole.UI_SMALL, color_key="TEXT_SECONDARY")
        for row in self.rows.values():
            row.apply_style()

    def add_batch_action(self, button: QWidget) -> None:
        """登记宿主负责启停的原生按钮，列表按实际字体和可见按钮宽度分行。"""
        self._batch_buttons.append(button)
        self._actions_line.addWidget(button, 0, Qt.AlignmentFlag.AlignRight)
        self._arrange_header()

    def selection_focus_target(self) -> QWidget:
        """返回首台在线且可勾选设备的复选框，空态或选择锁定时返回列表本身。"""
        for device in self._connected:
            row = self.rows.get(device)
            if row is not None and row.check_box.isEnabled():
                return row.check_box
        return self

    def _arrange_header(self) -> None:
        actions = [button for button in self._batch_buttons if not button.isHidden()]
        controls_width = (
            sum(button.sizeHint().width() for button in actions)
            + max(0, len(actions) - 1) * self._actions_line.spacing()
        )
        width = self.contentsRect().width()
        count_width = self.count_label.fontMetrics().horizontalAdvance(self.count_label.text()) + 1
        wrap_count = count_width > width
        if self.count_label.wordWrap() != wrap_count:
            self.count_label.setWordWrap(wrap_count)
        count_height = self.count_label.heightForWidth(max(1, width)) if wrap_count else 0
        if self.count_label.minimumHeight() != count_height:
            self.count_label.setMinimumHeight(count_height)
        # QLabel.heightForWidth 会包含已有的 minimumHeight，按文案测量才能在放宽后回收。
        margins = self.empty_label.contentsMargins()
        empty_height = self.empty_label.fontMetrics().boundingRect(
            0, 0, max(1, width - margins.left() - margins.right()), 0,
            Qt.TextFlag.TextWordWrap, self.empty_label.text(),
        ).height() + margins.top() + margins.bottom()
        if self.empty_label.minimumHeight() != empty_height:
            self.empty_label.setMinimumHeight(empty_height)
        # 计数靠左，批量操作不足以同行时移至次行，保留原按钮的键盘焦点。
        actions_below = (
            bool(actions)
            and count_width + controls_width + self._header.horizontalSpacing() > width
        )
        if actions_below != self._actions_below:
            self._actions_below = actions_below
            self._header.removeItem(self._actions_line)
            if actions_below:
                self._header.addLayout(self._actions_line, 1, 0, 1, 2, Qt.AlignmentFlag.AlignRight)
            else:
                self._header.addLayout(self._actions_line, 0, 1, Qt.AlignmentFlag.AlignRight)
        direction = (
            QBoxLayout.Direction.TopToBottom
            if controls_width > width
            else QBoxLayout.Direction.LeftToRight
        )
        if self._actions_line.direction() != direction:
            self._actions_line.setDirection(direction)

    def event(self, event: QEvent) -> bool:
        if event.type() == QEvent.Type.LayoutRequest and hasattr(self, "_batch_buttons"):
            self._arrange_header()
        return super().event(event)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._arrange_header()

    def _sync_page_focus(self, devices: list[str]) -> None:
        # 成员或顺序变化时一次性安排阅读顺序。隐藏的批量按钮、离线复选和禁用动作
        # 由 Qt 自动跳过，选择更新与会话轮询不需要重写焦点链。
        signature = (len(self._batch_buttons), *devices)
        if signature == self._focus_signature:
            return
        controls = [self, *self._batch_buttons]
        for device in devices:
            row = self.rows[device]
            controls.extend((row.check_box, *row.row_buttons))
        for before, after in zip(controls, controls[1:]):
            QWidget.setTabOrder(before, after)
        self._focus_signature = signature

    def _toggle_row(self, row: _RemoteDeviceRow, _checked: bool = False) -> None:
        if self.rows.get(row.device) is row and row.check_box.isEnabled():
            selected = set(self._selected)
            checked = row.check_box.isChecked()
            with QSignalBlocker(row.check_box):
                row.check_box.setChecked(row.device in selected)
            if checked:
                selected.add(row.device)
            else:
                selected.discard(row.device)
            self.selection_requested.emit([d for d in self._connected if d in selected])

    def _stop_ios_row(self, row: _RemoteDeviceRow, _checked: bool = False) -> None:
        if self.rows.get(row.device) is row and row.action == "focus":
            self.operation_requested.emit(row.device, "stop")

    def _activate(self, row: _RemoteDeviceRow, _checked: bool = False) -> None:
        if self.rows.get(row.device) is row and row.operation_button.isEnabled():
            self.operation_requested.emit(row.device, row.action)

    def set_context(
        self,
        connected: Sequence[str],
        selected: Sequence[str],
        metadata: Mapping[str, Mapping[str, object]],
        labels: Mapping[str, str],
        operations: Mapping[str, DeviceRowOperation],
        *,
        locked: bool,
        discovery_state: str = "ready",
        unavailable: set[str] | None = None,
        ios_discovery: str = "",
    ) -> None:
        """同步已连接候选与仍持有资源的离线行，列表自身不探测设备或启动会话。"""
        self._connected = tuple(dict.fromkeys(connected))
        online = set(self._connected)
        picked = online.intersection(selected)
        self._selected = tuple(d for d in self._connected if d in picked)
        selectable = not locked and discovery_state == "ready"
        devices = [
            *self._connected,
            *(d for d, op in operations.items() if op.retain and d not in online),
        ]
        desired = set(devices)
        for device in self.rows.keys() - desired:
            row = self.rows.pop(device)
            self._layout.removeWidget(row)
            row.hide()
            row.deleteLater()
        titles = {}
        numbers = {}
        for device in devices:
            existing = self.rows.get(device)
            if device not in online and existing is not None:
                # 已拔线的窗口可能还在退出，保留启动目标的展示名直至清理完成。
                titles[device] = existing.name_label.text()
                numbers[device] = existing.number_label.text()
                continue
            meta = metadata.get(device, {})
            number, _, name = labels.get(device, "").partition(" · ")
            # 历史昵称可能是自动生成的 device_<序列号>，也可能已被上游拼接品牌。
            # 只对名称投影做脱敏，设备路由始终用原始键。
            identity = device.casefold()
            apple = meta.get("platform") == "ios"
            title = (_overview_device_name(device, meta) if apple
                     else name or _device_name(device, meta))
            brand = "" if apple else _metadata_text(meta.get("Brand"))
            if identity and identity in title.casefold():
                title = tr("Apple 设备") if apple else tr("Android 设备")
            if identity and identity in number.casefold():
                number = ""
            if (
                brand
                and brand != "ADB"
                and identity not in brand.casefold()
                and not title.casefold().startswith(brand.casefold())
            ):
                title = f"{brand} {title}"
            numbers[device] = number
            titles[device] = title
        counts = Counter(t.casefold() for t in titles.values())
        for index, device in enumerate(devices):
            row = self.rows.get(device)
            if row is None:
                row = self.rows[device] = _RemoteDeviceRow(
                    device, self, ios=metadata.get(device, {}).get("platform") == "ios",
                )
                if row.stop_button is not None:
                    row.stop_button.clicked.connect(
                        partial(self._stop_ios_row, row)
                    )
                row.check_box.clicked.connect(partial(self._toggle_row, row))
                row.operation_button.clicked.connect(partial(self._activate, row))
            row.separator.setVisible(index + 1 < len(devices))
            if self._layout.indexOf(row) != index + 1:
                self._layout.insertWidget(index + 1, row)
                row.show()
            meta = metadata.get(device, row._meta or {})
            title = titles[device]
            number = (
                numbers[device]
                if device not in online or counts[title.casefold()] > 1
                or not _metadata_text(meta.get("Model"))
                else ""
            )
            if row.ios and unavailable and device in unavailable and row._snapshot is not None:
                number = row.number_label.text()
            row.update_context(
                title,
                number,
                meta,
                online=device in online,
                selected=device in picked,
                selectable=(not locked and device not in (unavailable or ()))
                if row.ios else selectable,
                operation=operations.get(device),
            )
        self._sync_page_focus(devices)
        self.count_label.setText(
            tr("{total} 台设备 · 已选 {selected} 台").format(
                total=len(devices), selected=len(picked)
            )
        )
        state_text = (
            tr("正在扫描设备…")
            if discovery_state == "scanning"
            else tr("ADB 暂不可用")
            if discovery_state == "unavailable"
            else tr("请连接设备后刷新")
        )
        if not devices and ios_discovery == "tools_missing":
            state_text += "\n" + tr("iOS 识别需要 libimobiledevice 工具。")
        elif not devices and ios_discovery == "unavailable":
            state_text += "\n" + tr(
                "暂时无法发现 iOS 设备。请检查 USB 连接和 Apple 移动设备服务，然后刷新。"
            )
        self.empty_label.setText(state_text)
        self.empty_label.setVisible(not devices or discovery_state in {"scanning", "unavailable"})

    def locate_device(self, device: str) -> bool:
        """将已展示的设备带入可见区并聚焦，不改动全局已选目标。"""
        row = self.rows.get(device)
        if row is None:
            return False
        target = row.check_box if row.check_box.isEnabled() else row
        target.setFocus(Qt.FocusReason.OtherFocusReason)
        ancestor = self.parentWidget()
        while ancestor is not None:
            if isinstance(ancestor, QScrollArea):
                ancestor.ensureWidgetVisible(row, 0, 10)
                break
            ancestor = ancestor.parentWidget()
        return True
