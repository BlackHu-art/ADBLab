"""以缓存设备快照组织工作台，所有选择与设备动作交回主窗口协调。"""

from collections import Counter
from collections.abc import Iterable, Mapping
from math import ceil

from PySide6.QtCore import (
    QEasingCurve,
    QEvent,
    QPoint,
    QSignalBlocker,
    Qt,
    QTimer,
    Signal,
    Slot,
)
from PySide6.QtGui import QColor, QFocusEvent, QFontMetricsF, QImage, QMouseEvent, QPainter, QPixmap
from PySide6.QtWidgets import (
    QAbstractButton,
    QApplication,
    QBoxLayout,
    QGraphicsEffect,
    QGridLayout,
    QHBoxLayout,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    BodyLabel,
    CaptionLabel,
    CheckBox,
    FlowLayout,
    FluentIcon,
    IconWidget,
    StrongBodyLabel,
    TransparentPushButton,
    TransparentToolButton,
    setCustomStyleSheet,
    themeColor,
)

from gui.i18n import tr
from gui.styles import BaseStyles, FontRole
from gui.styles.fluent import apply_focus_indicator, apply_label_role
from gui.styles.icon_loader import DEVICE_ICON, ResourceIcon, cached_fluent_icon
from gui.widgets.device_context_bar import DeviceRowOperation
from gui.widgets.frame_animation import FrameAnimation
from services.devices.device_capabilities import ios_selectable


def _metadata_text(value: object) -> str:
    """过滤缓存中的占位值，不能把尚未取得的属性当作设备名称。"""
    text = value.strip() if isinstance(value, str) else ""
    return "" if text.casefold() in {"unknown", "n/a", "-", "detecting"} else text


def _connection_kind(device_id: str) -> str:
    if device_id.startswith("emulator-"):
        return tr("模拟器")
    # 扫码配对的在线标识是 mDNS 服务名，不含 IP 端口分隔符；末尾可带本地域名。
    wireless = ":" in device_id or device_id.endswith((
        "._adb-tls-connect._tcp", "._adb-tls-connect._tcp.",
        "._adb-tls-connect._tcp.local", "._adb-tls-connect._tcp.local.",
    ))
    return tr("无线") if wireless else "USB"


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


def _device_name(device_id: str, metadata: Mapping[str, object]) -> str:
    name = _metadata_text(metadata.get("name")) or _metadata_text(metadata.get("alias"))
    if name and name not in {device_id, f"device_{device_id}"}:
        return name
    brand = _metadata_text(metadata.get("Brand"))
    model = _metadata_text(metadata.get("Model"))
    if brand == "ADB":
        brand = ""
    if model:
        if brand and not model.casefold().startswith(brand.casefold()):
            return f"{brand} {model}"
        return model
    return (
        tr("{brand} Android 设备").format(brand=brand) if brand
        else tr("Android {value}设备").format(value=_connection_kind(device_id))
    )


def _overview_device_name(device_id: str, metadata: Mapping[str, object]) -> str:
    """设备卡独立展示品牌；Apple 保留自定义名称，系统默认名称优先换成具体机型。"""
    def label(key: str) -> str:
        value = _metadata_text(metadata.get(key))
        return value if device_id.casefold() not in value.casefold() else ""

    model = label("Model")
    name = label("name")
    if metadata.get("platform") == "ios":
        if name and name.casefold() not in {"iphone", "ipad", "iphone / ipad", "ipod touch"}:
            return name
        return label("model_name") or model or name or "iPhone / iPad"
    return (name or label("alias") or model
            or tr("Android {value}设备").format(value=_connection_kind(device_id)))


class _DeviceIdentifier(CaptionLabel):
    """只省略标识的展示文本，提示和无障碍描述始终保留完整值。"""

    def __init__(self, device_id: str, parent: QWidget) -> None:
        self._device_id = device_id
        super().__init__(parent)
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setMinimumWidth(0)
        self.setToolTip(device_id)
        self.setAccessibleName(tr("设备标识"))
        self.setAccessibleDescription(device_id)
        self._refresh_text()

    def _refresh_text(self) -> None:
        self.setText(self.fontMetrics().elidedText(
            self._device_id, Qt.TextElideMode.ElideMiddle, max(1, self.width())
        ))

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._refresh_text()

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        if event.type() == QEvent.Type.FontChange:
            self._refresh_text()


class _DeviceHeaderLabel(BodyLabel):
    """头部始终单行绘制，省略不改原文，保证详情复制和辅助读取完整。"""

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.compact_text = ""
        self.width_sample = ""
        self._display_key: tuple | None = None
        self._display_text = ""
        self.setWordWrap(False)
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)

    def setText(self, text: str) -> None:
        super().setText(text)
        self.setToolTip(text)
        self.setAccessibleDescription(text)

    def display_text(self) -> str:
        """空间不足时优先显示状态或数值，原文继续用于提示和复制。"""
        text = self.text()
        width = self.contentsRect().width()
        # 跨屏再回到同一台设备时，位置变了，单行能放下的内容没有变。
        key = (text, self.compact_text, self.width(), width, self.font())
        if self._display_key == key:
            return self._display_text
        metrics = self.fontMetrics()
        if self.compact_text and metrics.horizontalAdvance(text) > self.width():
            text = self.compact_text
        self._display_key = key
        self._display_text = metrics.elidedText(text, Qt.TextElideMode.ElideRight, width)
        return self._display_text

    def heightForWidth(self, width: int) -> int:
        """头部只绘一行；原文长度影响省略位置，不能使行高随宽度变化。"""
        return ceil(QFontMetricsF(self.font()).height())

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setPen(self.palette().color(self.foregroundRole()))
        painter.setFont(self.font())
        painter.drawText(
            self.contentsRect(),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter | Qt.TextFlag.TextSingleLine,
            self.display_text(),
        )


class _DeviceField(QWidget):
    """单行键值对只省略显示文本，完整快照用于提示、辅助读取与复制。"""

    def __init__(self, title: str, parent: QWidget, value=None, *, icon=None) -> None:
        super().__init__(parent)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Maximum)
        self.caption = CaptionLabel(title, self)
        self.caption.setTextColor(
            QColor(BaseStyles.color_for("Light", "TEXT_SECONDARY")),
            QColor(BaseStyles.color_for("Dark", "TEXT_SECONDARY")),
        )
        self.icon = IconWidget(icon, self) if icon is not None else None
        self.value = value if value is not None else _DeviceHeaderLabel(self)
        self._full_value = self.value.toolTip() if value is not None else ""
        self.value.setTextFormat(Qt.TextFormat.PlainText)
        self.value.setMinimumWidth(0)
        self.value.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.value.setAccessibleName(title)
        if not isinstance(self.value, _DeviceIdentifier):
            self.value.setWordWrap(False)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        if self.icon is not None:
            layout.addWidget(self.icon)
        layout.addWidget(self.caption)
        layout.addWidget(self.value, 1)
        self.value.installEventFilter(self)
        self.apply_fonts()

    def apply_fonts(self) -> None:
        self.caption.setFont(BaseStyles.font_for_role(FontRole.UI_SMALL))
        role = FontRole.MONO if isinstance(self.value, _DeviceIdentifier) else FontRole.UI
        self.value.setFont(BaseStyles.font_for_role(role))
        self.caption.setFixedHeight(ceil(QFontMetricsF(self.caption.font()).height()))
        if self.icon is not None:
            edge = max(18, min(24, self.caption.fontMetrics().height() - 3))
            self.icon.setFixedSize(edge, edge)
        self._sync_height()

    def set_value(self, text: str) -> None:
        self._full_value = text
        self.value.setToolTip(text)
        self.value.setAccessibleDescription(text)
        self.setVisible(bool(text))
        self._sync_height()

    def full_value(self) -> str:
        """返回当前快照中的原值，不能从已经省略的 QLabel 文本导出详情。"""
        return self._full_value

    def _sync_height(self) -> None:
        # 分数缩放下整数度量可能少算一像素，行高向上取整以保留完整字形。
        height = ceil(QFontMetricsF(self.value.font()).height())
        self.value.setFixedHeight(height)
        self.setFixedHeight(max(
            height, self.caption.height(),
            self.icon.height() if self.icon is not None else 0,
        ))
        if not isinstance(self.value, _DeviceIdentifier):
            text = self.value.fontMetrics().elidedText(
                self._full_value, Qt.TextElideMode.ElideMiddle, max(1, self.value.width()),
            ) if self.isVisible() else self._full_value
            self.value.setText(text)
            self.value.setToolTip(self._full_value)
            self.value.setAccessibleDescription(self._full_value)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._sync_height()

    def eventFilter(self, watched, event) -> bool:
        if watched is self.value and event.type() == QEvent.Type.Resize:
            self._sync_height()
        return super().eventFilter(watched, event)


_SharedImages = dict[tuple, tuple[QPoint, QPixmap]]


class _SharedDeviceImage(QGraphicsEffect):
    """同类图形只保留最近一种尺寸，页面释放时一并归还。"""

    def __init__(self, widget: QWidget, shared: _SharedImages) -> None:
        super().__init__(widget)
        self._shared = shared

    def _draw_live(self, painter: QPainter) -> None:
        # 父层淡入时，嵌套 drawSource 会重复偏移。此时按控件自身坐标取当帧
        # 图像，其他时刻仍由原控件直接绘制，保留交互时的亚像素抗锯齿。
        if isinstance(painter.device(), QPixmap):
            parent = self.parent()
            while isinstance(parent, QWidget):
                parent = parent.parentWidget()
                effect = parent.graphicsEffect() if parent is not None else None
                if effect is not None and effect.isEnabled():
                    self._draw_cached(painter, None)
                    return
        self.drawSource(painter)

    def _draw_cached(self, painter: QPainter, key: tuple | None) -> None:
        cached = self._shared.get(key) if key is not None else None
        if cached is None:
            offset = QPoint()
            image = self.sourcePixmap(
                Qt.CoordinateSystem.LogicalCoordinates, offset, self.PixmapPadMode.NoPad,
            )
            if image.isNull():
                self.drawSource(painter)
                return
            cached = (offset, image)
            if key is not None:
                self._shared.clear()
                self._shared[key] = cached
        painter.drawPixmap(*cached)


class _HeaderGlyph(_SharedDeviceImage):
    """每种固定图形在设备页仅保留当前尺寸的一份。交互态始终交给原复选框。"""

    def __init__(self, widget: QWidget, name: str, images: dict[str, _SharedImages]) -> None:
        super().__init__(widget, images.setdefault(name, {}))
        self._widget = widget
        widget.setGraphicsEffect(self)

    def draw(self, painter: QPainter) -> None:
        widget = self._widget
        if isinstance(widget, CheckBox) and (
            widget.isChecked() or not widget.isEnabled() or widget.hasFocus()
            or widget.isDown() or widget.isPressed or widget.isHover or widget.text()
        ):
            self._draw_live(painter)
            return
        # 单独导出图标时，窗口的缩放比例和亚像素起点不一定适用于目标画布。
        # 这些绘制不能写入整页共享缓存，否则小图形会丢失细节或在悬停时跳动。
        transform = painter.deviceTransform()
        device = painter.device()
        ratio = device.devicePixelRatioF()
        if (
            ratio != widget.devicePixelRatioF()
            or (
                isinstance(device, QImage)
                and device.deviceIndependentSize().toSize() == widget.size()
            )
            or not transform.dx().is_integer() or not transform.dy().is_integer()
        ):
            self._draw_live(painter)
            return
        self._draw_cached(painter, (
            BaseStyles.resolved_theme(), ratio,
            widget.size(), widget.layoutDirection(), widget.font().key(),
        ))


class _InactiveActions(_SharedDeviceImage):
    """同一页只留一份禁用按钮行。设备专属内容和可操作按钮始终由原控件绘制。"""

    def __init__(self, card: "_DeviceCard", shared: _SharedImages) -> None:
        super().__init__(card.action_container, shared)
        self._buttons = (card.files_button, card.apps_button, card.remote_button)
        self.setEnabled(False)

    def draw(self, painter: QPainter) -> None:
        if any(b.isEnabled() or b.isHidden() for b in self._buttons):
            self._draw_live(painter)
            return
        # 按钮字体和图标由设备页统一提供，宽度变化可能让同样的文案换行。
        self._draw_cached(painter, (
            BaseStyles.resolved_theme(), painter.device().devicePixelRatioF(),
            self.sourceBoundingRect().getRect(),
            self._buttons[0].layoutDirection(), self._buttons[0].font().key(),
            tuple((b.text(), b.geometry().getRect()) for b in self._buttons),
        ))


class _DeviceCard(QWidget):
    """复用设备行，以外部快照驱动选择；双击非操作区只提交一次切换意图。"""

    selection_toggled = Signal(str, bool)
    action_requested = Signal(str, str, str)
    mirror_requested = Signal(str, str)
    details_transition_changed = Signal(bool)
    details_geometry_changed = Signal()

    def __init__(
        self, device_id: str, parent: QWidget, *, ios: bool = False,
        glyphs: dict[str, _SharedImages],
    ) -> None:
        super().__init__(parent)
        self.device_id = device_id
        self._ios = ios
        self._selected = False
        self._mirror_action = "start"
        self._device_name = ""
        self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.setObjectName("deviceWorkCard")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        self.selection = CheckBox(self)
        # Cocoa 会扣除原生复选框的外边距，按 Fluent 实际控件边界预留图标间距。
        self.selection.setAttribute(Qt.WidgetAttribute.WA_LayoutUsesWidgetRect)
        self.selection.setToolTip(tr("勾选为批量操作目标，不切换已打开的设备会话"))
        self.selection.clicked.connect(
            lambda checked: self.selection_toggled.emit(self.device_id, checked)
        )
        self.icon = IconWidget(DEVICE_ICON, self)
        self.icon.setFixedSize(32, 32)
        self.number_label = _DeviceHeaderLabel(self)
        self.number_label.hide()
        self.name_label = _DeviceHeaderLabel(self)
        self.brand_label = _DeviceHeaderLabel(self)
        self.brand_label.setAccessibleName(tr("品牌"))
        for label in (self.number_label, self.brand_label):
            label.setTextColor(
                QColor(BaseStyles.color_for("Light", "TEXT_SECONDARY")),
                QColor(BaseStyles.color_for("Dark", "TEXT_SECONDARY")),
            )
        connection = "usb.svg" if ios else {
            tr("无线"): "wifi-high.svg", tr("模拟器"): "desktop.svg",
        }.get(_connection_kind(device_id), "usb.svg")
        self.connection_icon = IconWidget(ResourceIcon(connection), self)
        _HeaderGlyph(self.icon, "device", glyphs)
        _HeaderGlyph(self.connection_icon, connection, glyphs)
        _HeaderGlyph(self.selection, "selection", glyphs)
        self.battery_icon = IconWidget(self)
        for icon in (self.connection_icon, self.battery_icon):
            icon.setFixedSize(18, 18)
        self.status_label = _DeviceHeaderLabel(self)
        self.battery_label = _DeviceHeaderLabel(self)
        self.brand_separator = CaptionLabel("·", self)
        self.battery_separator = CaptionLabel("·", self)
        self.identity = QWidget(self)
        self.identity.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        identity_layout = QHBoxLayout(self.identity)
        identity_layout.setContentsMargins(0, 0, 0, 0)
        identity_layout.setSpacing(8)
        for widget in (
            self.selection, self.icon, self.number_label, self.brand_label, self.brand_separator,
            self.name_label,
        ):
            identity_layout.addWidget(widget, 0, Qt.AlignmentFlag.AlignVCenter)
        identity_layout.addStretch(1)
        self.status_container = QWidget(self)
        status_layout = QHBoxLayout(self.status_container)
        status_layout.setContentsMargins(0, 0, 0, 0)
        status_layout.setSpacing(8)
        for widget in (self.connection_icon, self.status_label, self.battery_separator,
                       self.battery_icon, self.battery_label):
            status_layout.addWidget(widget, 0, Qt.AlignmentFlag.AlignVCenter)
        self._header_layout = QHBoxLayout()
        self._header_layout.setSpacing(16)
        self._header_layout.addWidget(self.identity, 1)
        self._header_layout.addWidget(self.status_container)
        self.summary_container = QWidget(self)
        self._summary_layout = QGridLayout(self.summary_container)
        self._summary_layout.setContentsMargins(0, 0, 0, 0)
        self._summary_layout.setHorizontalSpacing(0)
        self._summary_layout.setVerticalSpacing(8)
        device_summary = (
            (("model_name", tr("型号"), "device-mobile.svg"),) if ios else (
                ("screen", tr("屏幕"), "frame-corners.svg"),
                ("memory", tr("内存"), "memory.svg"),
            )
        )
        self.summary_fields = {
            key: _DeviceField(title, self.summary_container, icon=ResourceIcon(icon))
            for key, title, icon in (
                ("system", tr("系统"), "apple-logo.svg" if ios else "android-logo.svg"),
                *device_summary,
                ("storage", tr("存储"), "hard-drive.svg"),
            )
        }
        self.details_label = self.summary_fields["system"].value
        if not ios:
            self.screen_label = self.summary_fields["screen"].value
            self.memory_label = self.summary_fields["memory"].value
        self._details_expanded = False
        self._details_transition_active = False
        self._details_release_pending = False
        self._details_preparing = False
        self._details_shutdown = False
        self._details_content_height = 0
        self._main_height = 0
        self._details_clip = QWidget(self)
        self._details_clip.setFixedHeight(0)
        self.details_container = QWidget(self._details_clip)
        self.detail_parameters = QWidget(self.details_container)
        self._details_layout = QGridLayout(self.detail_parameters)
        self._details_layout.setContentsMargins(0, 0, 0, 0)
        self._details_layout.setHorizontalSpacing(0)
        self._details_layout.setVerticalSpacing(8)
        device_details = (
            (("build_version", tr("系统构建号")),) if ios else (
                ("Hardware", tr("硬件平台")), ("Density", tr("屏幕密度")),
                ("Available Memory", tr("可用内存")),
            )
        )
        self.detail_fields = {
            key: _DeviceField(title, self.detail_parameters)
            for key, title in (
                ("Brand", tr("品牌")), ("Model", tr("型号标识") if ios else tr("型号")),
                ("CPU Architecture", tr("CPU 架构")), *device_details,
                ("Storage Available", tr("可用存储")),
            )
        }
        self.identifier = _DeviceIdentifier(device_id, self.detail_parameters)
        self.identifier_field = _DeviceField(
            tr("设备标识"), self.detail_parameters, self.identifier
        )
        self.copy_details_button = TransparentPushButton(
            FluentIcon.COPY, tr("复制详情"), self.details_container
        )
        self.copy_details_button.setToolTip(tr("复制此设备当前已获取的全部详情"))
        self.copy_details_button.setAccessibleName(tr("复制此设备当前已获取的全部详情"))
        self.copy_details_button.clicked.connect(self._copy_details)
        self._copy_focus_policy = self.copy_details_button.focusPolicy()
        self.copy_details_button.installEventFilter(self)
        self._copy_feedback_timer = QTimer(self)
        self._copy_feedback_timer.setSingleShot(True)
        self._copy_feedback_timer.timeout.connect(
            lambda: self.copy_details_button.setText(tr("复制详情"))
        )
        details_layout = self._details_content_layout = QVBoxLayout(self.details_container)
        details_layout.setContentsMargins(0, 0, 0, 0)
        details_layout.setSpacing(8)
        details_layout.addWidget(self.detail_parameters)
        details_layout.addWidget(self.copy_details_button, 0, Qt.AlignmentFlag.AlignRight)
        self.properties_label = self.detail_fields["CPU Architecture"].value
        self.details_container.hide()
        self.details_button = TransparentPushButton(tr("详细信息"), self)
        self.details_button.setCheckable(True)
        self.details_button.setAccessibleName(tr("展开或收起此设备的详细信息"))
        self.details_button.toggled.connect(self._set_details_expanded)
        self.action_container = QWidget(self)
        self._action_layout = FlowLayout(self.action_container, isTight=not ios)
        self._action_layout.setContentsMargins(0, 0, 0, 0)
        self._action_layout.setHorizontalSpacing(8)
        self._action_layout.setVerticalSpacing(8)
        self.files_button = self._action_button(FluentIcon.FOLDER, tr("文件"), "devices", "files")
        self.apps_button = self._action_button(
            FluentIcon.APPLICATION, tr("应用管理"), "apps", "manager"
        )
        self.stop_button = TransparentPushButton(
            ResourceIcon("stop-circle.svg"), tr("停止投屏"), self.action_container
        )
        self.stop_button.clicked.connect(lambda: self.mirror_requested.emit(self.device_id, "stop"))
        self.stop_button.hide()
        self.remote_button = TransparentPushButton(
            ResourceIcon("monitor-play.svg"), tr("启动投屏"), self.action_container
        )
        self.remote_button.clicked.connect(
            lambda: self.mirror_requested.emit(self.device_id, self._mirror_action)
        )
        self._buttons = (self.files_button, self.apps_button, self.stop_button, self.remote_button)
        # iOS 首帧到达后才允许同时查看窗口和停止。为附加按钮保留位置，避免挤动原入口。
        if ios:
            policy = self.stop_button.sizePolicy()
            policy.setRetainSizeWhenHidden(True)
            self.stop_button.setSizePolicy(policy)
            self._row_actions = (self.remote_button, self.stop_button)
            QWidget.setTabOrder(self.remote_button, self.stop_button)
        else:
            self._row_actions = (self.files_button, self.apps_button, self.remote_button)
        for button in self._row_actions:
            self._action_layout.addWidget(button)
        self.mirror_status = CaptionLabel(self)
        self.mirror_status.setTextFormat(Qt.TextFormat.PlainText)
        self.mirror_status.hide()
        self._detail_actions = QHBoxLayout()
        self._detail_actions.setSpacing(10)
        self._detail_actions.addWidget(self.details_button)
        self._detail_actions.addWidget(self.mirror_status)
        self._detail_actions.addStretch(1)
        self._footer_layout = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        self._footer_layout.setSpacing(14)
        self._footer_layout.addLayout(self._detail_actions, 1)
        self._footer_layout.addWidget(self.action_container, 0)
        # 上半部保持自然高度；详情和顶部间距只由透明外壳裁切，不参与剩余高度分配。
        self._main_content = QWidget(self)
        self._main_layout = QVBoxLayout(self._main_content)
        self._main_layout.setContentsMargins(0, 0, 0, 0)
        self._main_layout.setSpacing(12)
        self._main_layout.addLayout(self._header_layout)
        self._main_layout.addWidget(self.summary_container)
        self._main_layout.addLayout(self._footer_layout)
        self._body_layout = QVBoxLayout(self)
        self._body_layout.setContentsMargins(0, 12, 0, 12)
        self._body_layout.setSpacing(0)
        self._body_layout.addWidget(self._main_content)
        self._body_layout.addWidget(self._details_clip)
        self._details_animation = FrameAnimation(self)
        self._details_animation.setEasingCurve(QEasingCurve.Type.InOutSine)
        self._details_animation.valueChanged.connect(self._apply_details_frame)
        self._details_animation.finished.connect(self._finish_details_reveal)
        for widget in self.findChildren(QWidget):
            if not isinstance(widget, QAbstractButton):
                widget.installEventFilter(self)
        self.setAccessibleDescription(tr("双击设备名称或空白处选择、取消操作目标"))
        self.apply_fonts()

    def _action_button(self, icon, text: str, section: str, feature: str) -> TransparentPushButton:
        button = TransparentPushButton(cached_fluent_icon(icon), text, self.action_container)
        button.clicked.connect(
            lambda: self.action_requested.emit(section, feature, self.device_id)
        )
        return button

    def set_snapshot(
        self, metadata: Mapping[str, object], selected: bool, state: str, *,
        selection_locked: bool = False, operation: DeviceRowOperation | None = None,
        number: str = "",
    ) -> None:
        """接收状态源回传的快照，不在卡片内持久化第二份选中集合。"""
        available = state == "ready"
        ios = self._ios
        self._selected = selected
        name = _overview_device_name(self.device_id, metadata)
        self._device_name = name
        self._set_display_name(number)
        brand = _metadata_text(metadata.get("Brand"))
        if brand == "ADB" or self.device_id.casefold() in brand.casefold():
            brand = ""
        self.brand_label.setText(brand)
        self.brand_label.setToolTip(brand)
        self.brand_label.setVisible(bool(brand))
        self.brand_separator.setVisible(bool(brand))
        if ios:
            system = _metadata_text(metadata.get("system"))
            model_name = _metadata_text(metadata.get("model_name"))
            self.summary_fields["model_name"].set_value(model_name if model_name != name else "")
        else:
            version = (
                _metadata_text(metadata.get("Aversion"))
                or _metadata_text(metadata.get("Android Version"))
            )
            sdk = _metadata_text(metadata.get("SDK Version"))
            system = " · ".join(filter(None, (
                f"Android {version}" if version else "", f"API {sdk}" if sdk else "",
            )))
            self.summary_fields["screen"].set_value(_metadata_text(metadata.get("Resolution")))
            self.summary_fields["memory"].set_value(_metadata_text(metadata.get("Total Memory")))
        self.summary_fields["system"].set_value(system)
        self.summary_fields["storage"].set_value(_metadata_text(metadata.get("Storage Total")))
        for key, field in self.detail_fields.items():
            field.set_value(_metadata_text(metadata.get(key)))
        battery = _metadata_text(metadata.get("Battery Level"))
        charging = _metadata_text(metadata.get("Battery Status"))
        self.battery_icon.setIcon(ResourceIcon(_battery_icon(battery, charging)))
        self.battery_icon.setVisible(bool(battery or charging))
        if charging in {"充电中", "使用电池", "未充电", "已充满"}:
            charging = tr(charging)
        self.battery_label.setText(" · ".join(filter(None, (
            tr("电量 {battery}").format(battery=battery) if battery else "", charging,
        ))))
        self.battery_label.setVisible(bool(battery or charging))
        self.battery_separator.setVisible(bool(battery or charging))
        self.battery_label.compact_text = battery or charging
        connection_state = {
            "ready": tr("在线"), "scanning": tr("扫描中"), "unavailable": tr("连接待确认"),
            "tools_missing": tr("连接待确认"),
        }.get(state, tr("已离线"))
        if ios and available:
            connection_state = {
                "trusted": tr("已信任"), "locked": tr("请解锁设备"),
                "untrusted": tr("请解锁设备并信任此电脑"),
            }.get(str(metadata.get("trust")), tr("信任状态待确认"))
        connection = "USB" if ios else _connection_kind(self.device_id)
        status = f"{connection} · {connection_state}"
        selected_status = f"{status} · {tr('已选')}"
        selectable = available and (not ios or ios_selectable(state, metadata))
        # 同一设备的两种勾选态共用较长文案的预算，防止图标平移和设备名称反复省略。
        self.status_label.width_sample = selected_status if selectable else ""
        self.status_label.setText(selected_status if selected else status)
        self.status_label.compact_text = connection_state
        status_color = {
            "ready": "LOG_SUCCESS", "scanning": "LOG_INFO", "unavailable": "LOG_WARNING",
        }.get(state, "TEXT_SECONDARY")
        self.status_label.setTextColor(
            QColor(BaseStyles.color_for("Light", status_color)),
            QColor(BaseStyles.color_for("Dark", status_color)),
        )
        blocker = QSignalBlocker(self.selection)
        self.selection.setChecked(selected)
        del blocker
        self.selection.setEnabled(selectable and not selection_locked)
        self.identifier_field.setVisible(not ios)
        for button in (self.files_button, self.apps_button):
            button.setVisible(not ios)
            button.setEnabled(not ios and available and selected)
        self._set_mirror_operation(operation, selected and self.selection.isEnabled())
        self._reflow()
        self.update()

    def _set_display_name(self, number: str) -> None:
        # 同名编号是会话内的定位信息，独立显示才能在长型号省略后仍分辨设备。
        self.number_label.setText(number)
        suffix = number.rpartition(" ")[-1]
        self.number_label.compact_text = f"#{suffix}" if suffix.isdecimal() else ""
        self.number_label.setVisible(bool(number))
        self.name_label.setText(self._device_name)
        name = f"{number} · {self._device_name}" if number else self._device_name
        self.setAccessibleName(name)
        self.selection.setAccessibleName(tr("将 {name} 设为操作目标").format(name=name))
        for button, action in (
            (self.files_button, tr("管理文件")), (self.apps_button, tr("管理应用")),
        ):
            description = (
                tr("为 {name} {action}；保留其他已选设备").format(name=name, action=action)
                if self._selected
                else tr("请先选中 {name}，再{action}").format(name=name, action=action)
            )
            button.setToolTip(description)
            button.setAccessibleName(f"{name}：{action}")

    def update_number(self, number: str, operation: DeviceRowOperation | None) -> None:
        """其他设备更名引起同名编号变化时，仅同步标题及关联的辅助文案。"""
        self._set_display_name(number)
        self._sync_mirror_descriptions(operation.detail if operation else "")
        self._reflow()

    def _sync_mirror_descriptions(self, detail: str) -> None:
        self.remote_button.setAccessibleName(
            f"{self.remote_button.text()} · {self.accessibleName()}"
        )
        self.remote_button.setToolTip(detail or (
            tr("请先勾选这台设备") if self.selection.isEnabled() and not self._selected
            and self._mirror_action in {"start", "retry"} else self.remote_button.accessibleName()
        ))
        self.stop_button.setAccessibleName(f"{tr('停止投屏')} · {self.accessibleName()}")
        self.stop_button.setToolTip(self.stop_button.accessibleName())

    def _set_mirror_operation(
        self, operation: DeviceRowOperation | None, can_start: bool,
    ) -> None:
        """逐台启停使用当前投影。即使设备已离线，仍可操作由本窗口持有的镜像。"""
        self._mirror_action = operation.action if operation else "start"
        action = self._mirror_action
        enabled = operation.enabled if operation else True
        self.remote_button.setEnabled(enabled and (
            action in {"stop", "focus"} or (can_start and action in {"start", "retry"})
        ))
        text = (tr("停止投屏") if action == "stop"
                else operation.action_text if operation else tr("启动投屏"))
        icon = {"stop": "stop-circle.svg", "retry": "arrow-clockwise.svg"}.get(
            action, "monitor-play.svg"
        )
        self.remote_button.setIcon(ResourceIcon(icon))
        self.remote_button.setText(text)
        detail = operation.detail if operation else ""
        self._sync_mirror_descriptions(detail)
        self.stop_button.setVisible(self._ios and action == "focus")
        self.stop_button.setEnabled(self._ios and action == "focus" and enabled)
        effect = self.action_container.graphicsEffect()
        if isinstance(effect, _InactiveActions):
            # 投屏期间即使取消设备勾选，停止、查看和重试入口仍按该会话的实际状态绘制。
            effect.setEnabled(not self._selected and operation is None)
        status = operation.status if operation else ""
        self.mirror_status.setText(status)
        self.mirror_status.setVisible(bool(status and status != tr("待启动")))
        self.mirror_status.setToolTip(detail or status)
        color = ("LOG_SUCCESS" if status in (tr("镜像中"), tr("录制中")) else "LOG_ERROR"
                 if status in (tr("失败"), tr("停止失败")) else "TEXT_SECONDARY")
        self.mirror_status.setTextColor(QColor(BaseStyles.color_for("Light", color)),
                                        QColor(BaseStyles.color_for("Dark", color)))

    def _set_details_expanded(self, expanded: bool) -> None:
        """先同步交互意图，再从当前可见高度续接；复制焦点不能留在裁掉的区域。"""
        if self._details_shutdown:
            with QSignalBlocker(self.details_button):
                self.details_button.setChecked(self._details_expanded)
            return
        self._details_expanded = expanded
        self.details_button.setText(tr("收起详情") if expanded else tr("详细信息"))
        self.details_container.setAttribute(
            Qt.WidgetAttribute.WA_TransparentForMouseEvents, not expanded,
        )
        self.copy_details_button.setFocusPolicy(
            self._copy_focus_policy if expanded else Qt.FocusPolicy.NoFocus,
        )
        focus = QApplication.focusWidget()
        if not expanded and focus is not None and self.details_container.isAncestorOf(focus):
            self.details_button.setFocus(Qt.FocusReason.OtherFocusReason)
        if expanded:
            self.details_container.show()
        self._details_preparing = True
        try:
            self._reflow()
        finally:
            self._details_preparing = False
        self._animate_details()

    def _details_target_height(self) -> int:
        return self._details_content_height + 12 if self._details_expanded else 0

    def _animate_details(self) -> None:
        """只保留一条时钟；反向和内容重测均从现有裁切位置出发。"""
        self._details_release_pending = False
        self._details_animation.stop()
        self._details_start = self._details_clip.height()
        self._details_end = self._details_target_height()
        distance = abs(self._details_end - self._details_start)
        if self._details_shutdown or not self.isVisible() or not distance:
            self._finish_details_reveal(wait_for_paint=False)
            return
        if not self._details_transition_active:
            self._details_transition_active = True
            self.details_transition_changed.emit(True)
        with QSignalBlocker(self._details_animation):
            self._details_animation.setDuration(max(
                1, round(200 * min(1.0, distance / max(1, self._details_content_height + 12))),
            ))
            self._details_animation.setStartValue(0.0)
            self._details_animation.setEndValue(1.0)
        self._details_animation.start()

    def _apply_details_frame(self, progress: float) -> None:
        height = self._details_start + (self._details_end - self._details_start) * progress
        self._commit_details_height(round(height))

    def _commit_details_height(self, height: int) -> None:
        """逐帧同步卡片和下一张设备卡，真实详情始终位于固定顶部且保持自然尺寸。"""
        self._details_clip.setFixedHeight(height)
        self.details_container.setGeometry(
            0, 12, max(1, self.width()), self._details_content_height,
        )
        self.setFixedHeight(self._main_height + height + 24)
        self._body_layout.activate()
        self.updateGeometry()
        parent = self.parentWidget()
        layout = parent.layout() if parent is not None else None
        if layout is not None:
            layout.activate()
        self.details_geometry_changed.emit()

    def _finish_details_reveal(self, *, wait_for_paint: bool = True) -> None:
        """先提交终点，再释放页面门禁；不可见卡片不等待永远不会到来的 Paint。"""
        self._details_animation.stop()
        self._commit_details_height(self._details_target_height())
        self.details_container.setVisible(self._details_expanded)
        window = self.window()
        if (wait_for_paint and self._details_transition_active and self.isVisible()
                and self.updatesEnabled() and not self.visibleRegion().isEmpty()
                and window is not None and not window.isMinimized()):
            self._details_release_pending = True
            self.update()
        else:
            self._release_details_transition()

    def _release_details_transition(self) -> None:
        self._details_release_pending = False
        if self._details_transition_active:
            self._details_transition_active = False
            self.details_transition_changed.emit(False)

    def prepare_shutdown(self) -> None:
        """异步关闭可能保留可见窗口；提前封闭动画准入并在停布局协调器前收口。"""
        if self._details_shutdown:
            return
        self._details_shutdown = True
        self._finish_details_reveal(wait_for_paint=False)
        self._copy_feedback_timer.stop()

    def _copy_details(self) -> None:
        """只在用户点击时复制当前卡片快照，不查询设备或导出未经筛选的原始属性。"""
        if self._details_shutdown:
            return
        entries = [
            (tr("设备名称"), self._device_name),
            (tr("设备标识"), self.device_id if not self.identifier_field.isHidden() else ""),
            (tr("连接状态"), self.status_label.text()),
            (tr("电池"), self.battery_label.text()),
        ]
        entries.extend(
            (field.caption.text(), field.full_value())
            for field in (*self.summary_fields.values(), *self.detail_fields.values())
        )
        QApplication.clipboard().setText("\n".join(
            f"{title}：{value}" for title, value in entries if value
        ))
        self.copy_details_button.setText(tr("已复制"))
        self._copy_feedback_timer.start(1800)

    def _toggle_from_double_click(self, event: QMouseEvent) -> None:
        # 禁用按钮上的鼠标事件可能落到父容器；仍按命中区域排除操作控件。
        target = self.childAt(self.mapFromGlobal(event.globalPosition().toPoint()))
        while target is not None and target is not self:
            if isinstance(target, QAbstractButton):
                event.accept()
                return
            target = target.parentWidget()
        if event.button() == Qt.MouseButton.LeftButton and self.selection.isEnabled():
            self.selection.click()
        event.accept()

    def eventFilter(self, watched, event) -> bool:
        if (watched is self.copy_details_button and event.type() == QEvent.Type.FocusIn
                and self._details_expanded and self._details_transition_active):
            self._finish_details_reveal()
        if event.type() == QEvent.Type.MouseButtonDblClick and isinstance(event, QMouseEvent):
            self._toggle_from_double_click(event)
            return True
        return super().eventFilter(watched, event)

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        self._toggle_from_double_click(event)

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setPen(QColor(BaseStyles.color("BORDER_COLOR")))
        painter.drawLine(self.rect().bottomLeft(), self.rect().bottomRight())
        if self._details_release_pending:
            self._release_details_transition()

    def apply_fonts(self) -> None:
        font = BaseStyles.font_for_role(FontRole.UI)
        title_font = BaseStyles.font_for_role(FontRole.UI)
        title_font.setBold(True)
        self.name_label.setFont(title_font)
        self.number_label.setFont(BaseStyles.font_for_role(FontRole.UI_SMALL))
        self.brand_label.setFont(BaseStyles.font_for_role(FontRole.UI_SMALL))
        self.mirror_status.setFont(BaseStyles.font_for_role(FontRole.UI_SMALL))
        self.status_label.setFont(BaseStyles.font_for_role(FontRole.UI_SMALL))
        self.battery_label.setFont(BaseStyles.font_for_role(FontRole.UI_SMALL))
        for label in (self.name_label, self.number_label, self.brand_label,
                      self.status_label, self.battery_label):
            label.setFixedHeight(ceil(QFontMetricsF(label.font()).height()))
        for separator in (self.brand_separator, self.battery_separator):
            separator.setFont(BaseStyles.font_for_role(FontRole.UI_SMALL))
            separator.setFixedSize(
                ceil(QFontMetricsF(separator.font()).horizontalAdvance(separator.text())),
                ceil(QFontMetricsF(separator.font()).height()),
            )
        self.selection.setFont(font)
        self.selection.setFixedWidth(self.selection.sizeHint().height())
        for field in (
            *self.summary_fields.values(), *self.detail_fields.values(), self.identifier_field,
        ):
            field.apply_fonts()
        for button in (*self._buttons, self.details_button, self.copy_details_button):
            button.setFont(font)
            button.setMinimumHeight(
                max(32, button.sizeHint().height(), button.fontMetrics().height() + 16)
            )
        # 以当前语言和字号为切换文案留出位置；首次失败、重试和停止都不能改变按钮落点。
        for button, texts in (
            (self.details_button, (tr("详细信息"), tr("收起详情"))),
            (self.remote_button, (tr("启动投屏"), tr("停止投屏"), tr("重试"), tr("查看窗口"))),
        ):
            metrics = button.fontMetrics()
            chrome = button.sizeHint().width() - metrics.horizontalAdvance(button.text())
            button.setFixedWidth(chrome + max(metrics.horizontalAdvance(text) for text in texts))
        statuses = (
            tr("准备中"), tr("连接中"), tr("镜像中"), tr("录制中"), tr("正在停止…"),
            tr("已停止"), tr("停止失败"), tr("失败"),
        )
        if self._ios:
            statuses += (tr("暂不可用"), tr("等待画面"), tr("等待授权"))
        metrics = QFontMetricsF(self.mirror_status.font())
        self._mirror_status_width = ceil(max(metrics.horizontalAdvance(text) for text in statuses))
        self._reflow()

    def _reflow(self) -> None:
        available = max(1, self.width())
        action_width = (
            sum(max(button.minimumWidth(), button.sizeHint().width())
                for button in self._row_actions)
            + (len(self._row_actions) - 1) * self._action_layout.horizontalSpacing() + 2
        )
        # 待启动时状态标签隐藏，布局的 sizeHint 不含它，按最长状态预判是否需要换行。
        detail_width = (self.details_button.width() + self._detail_actions.spacing()
                        + self._mirror_status_width)
        compact = available < detail_width + action_width + self._footer_layout.spacing()
        self._footer_layout.setDirection(
            QBoxLayout.Direction.TopToBottom if compact else QBoxLayout.Direction.LeftToRight
        )
        self.action_container.setMinimumWidth(0 if compact else action_width)
        self.action_container.setMaximumWidth(16777215 if compact else action_width)
        width = available if compact else action_width
        self.action_container.setMinimumHeight(self._action_layout.heightForWidth(width))
        self._fit_header(available)
        summary_fields = tuple(self.summary_fields.values())
        detail_fields = (*self.detail_fields.values(), self.identifier_field)
        # 摘要图标也占据标签区；两组字段共享数值起点和列宽，避免展开后列线错开。
        summary_offset = max(
            field.caption.fontMetrics().horizontalAdvance(field.caption.text())
            + (field.icon.width() + 8 if field.icon is not None else 0) + 8
            for field in summary_fields
        )
        value_offset = max(summary_offset, max(
            field.caption.fontMetrics().horizontalAdvance(field.caption.text())
            + 8 for field in detail_fields
        ))
        detail_metrics = self.detail_fields["CPU Architecture"].value.fontMetrics()
        metric_width = max(
            160,
            summary_offset + self.summary_fields["system"].value.fontMetrics().horizontalAdvance(
                "Android 14 · API 34"
            ),
            value_offset + detail_metrics.horizontalAdvance("arm64-v8a"),
        )
        columns = max(1, min(4, (available + 16) // (metric_width + 16)))
        # 四项摘要在大字号下成对换行，避免三项之后只剩一个孤立指标。
        if columns == 3:
            columns = 2
        self._place_fields(self._summary_layout, summary_fields, columns, value_offset)
        self.summary_container.setVisible(any(
            not field.isHidden() for field in self.summary_fields.values()
        ))
        self._place_fields(self._details_layout, detail_fields, columns, value_offset)
        # 显隐与字号变化先落实子布局约束，不能用上一帧的 QWidgetItem 尺寸测量。
        for layout in (
            self.identity.layout(), self.status_container.layout(),
            self._summary_layout, self._details_layout, self._details_content_layout,
            self._main_layout,
        ):
            assert layout is not None
            layout.invalidate()
            layout.activate()
        content_height = max(
            self._details_content_layout.minimumSize().height(),
            self._details_content_layout.totalHeightForWidth(available),
            self._details_content_layout.sizeHint().height(),
        )
        changed = content_height != self._details_content_height
        self._details_content_height = content_height
        self._main_height = max(
            self._main_layout.minimumSize().height(),
            self._main_layout.totalHeightForWidth(available),
        )
        self._main_content.setFixedHeight(self._main_height)
        if self._details_preparing:
            self._commit_details_height(self._details_clip.height())
        elif self._details_transition_active:
            self._commit_details_height(self._details_clip.height())
            if changed:
                self._animate_details()
        else:
            self._commit_details_height(self._details_target_height())

    def _fit_header(self, available: int) -> None:
        """宽度足够时两端按自然宽度展示，不足时各组共享省略预算，不挤成第二行。"""
        labels = (self.brand_label, self.name_label, self.status_label, self.battery_label)
        natural = [
            0 if label.isHidden() else ceil(
                QFontMetricsF(label.font()).horizontalAdvance(label.width_sample or label.text()),
            )
            for label in labels
        ]
        identity_fixed = self.icon.width() + 8
        if not self.selection.isHidden():
            identity_fixed += self.selection.width() + 8
        if not self.brand_separator.isHidden():
            identity_fixed += self.brand_separator.width() + 16
        status_fixed = self.connection_icon.width() + 8
        if not self.battery_separator.isHidden():
            status_fixed += self.battery_separator.width() + self.battery_icon.width() + 24
        text_budget = max(
            0, available - identity_fixed - status_fixed - self._header_layout.spacing(),
        )
        if not self.number_label.isHidden():
            number = self.number_label
            metrics = QFontMetricsF(number.font())
            width = ceil(metrics.horizontalAdvance(number.text()))
            if number.compact_text and text_budget < width + 8 + sum(natural):
                width = ceil(metrics.horizontalAdvance(number.compact_text))
            number.setFixedWidth(width)
            text_budget = max(0, text_budget - width - 8)
        status_budget = min(sum(natural[2:]), max(text_budget // 2, text_budget - sum(natural[:2])))
        status_widths = natural[2:]
        if sum(status_widths) > status_budget:
            # 前缀不能挤掉关键状态和百分比；简写节省的空间交回品牌、型号。
            status_widths = [
                0 if label.isHidden() else ceil(
                    QFontMetricsF(label.font()).horizontalAdvance(label.compact_text),
                )
                for label in labels[2:]
            ]
            status_budget = min(text_budget, sum(status_widths))
        widths = []
        for (first, second), budget in (
            (natural[:2], text_budget - status_budget), (status_widths, status_budget),
        ):
            second_width = min(second, max(budget // 2, budget - first))
            widths.extend((min(first, max(0, budget - second_width)), second_width))
        for label, width in zip(labels, widths):
            label.setFixedWidth(width)
        self.status_container.setFixedWidth(sum(widths[2:]) + status_fixed)

    @staticmethod
    def _place_fields(
        layout: QGridLayout, fields: tuple[_DeviceField, ...], columns: int, value_offset: int,
    ) -> None:
        visible = tuple(field for field in fields if not field.isHidden())
        for field in fields:
            layout.removeWidget(field)
        # 用独立间隔列保留空字段旁的留白，避免 Qt 合并空列间距后两组列线漂移。
        for column in range(7):
            active = column < columns * 2 - 1
            layout.setColumnStretch(column, 1 if active and column % 2 == 0 else 0)
            layout.setColumnMinimumWidth(column, 16 if active and column % 2 else 0)
        for index, field in enumerate(visible):
            field.caption.setFixedWidth(
                value_offset - 8 - (field.icon.width() + 8 if field.icon is not None else 0)
            )
            layout.addWidget(
                field, index // columns, (index % columns) * 2, Qt.AlignmentFlag.AlignTop,
            )

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if event.size().width() != event.oldSize().width():
            self._reflow()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._reflow()

    def hideEvent(self, event) -> None:
        """离页、删除及关闭保持展开意图但立即收敛几何，不遗留动画或复制反馈计时。"""
        self._finish_details_reveal(wait_for_paint=False)
        self._copy_feedback_timer.stop()
        self.copy_details_button.setText(tr("复制详情"))
        super().hideEvent(event)

    def closeEvent(self, event) -> None:
        self._finish_details_reveal(wait_for_paint=False)
        self._copy_feedback_timer.stop()
        super().closeEvent(event)


class DeviceHubPage(QWidget):
    """投影发现与元数据缓存；选择、导航和设备执行的所有权仍在主窗口。"""

    choose_requested = Signal()
    connect_requested = Signal()
    refresh_requested = Signal()
    disconnect_requested = Signal()
    selection_requested = Signal(list)
    ios_selection_requested = Signal(list)
    device_action_requested = Signal(str, str, str)
    mirror_operation_requested = Signal(str, str)
    details_transition_changed = Signal(bool)
    details_geometry_changed = Signal()

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setObjectName("deviceHubPage")
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._selected: tuple[str, ...] = ()
        self._connected: tuple[str, ...] = ()
        self._state = "empty"
        self._metadata: dict[str, dict[str, object]] = {}
        self._ios_metadata: dict[str, dict[str, object]] = {}
        self._device_labels: dict[str, str] = {}
        self._ios_state = ""
        self._ios_selected: tuple[str, ...] = ()
        self._ios_selection_locked = False
        self._mirror_operations: dict[str, DeviceRowOperation] = {}
        self._mirror_selection_locked = False
        self._mirror_controls: QWidget | None = None
        self._mirror_toggle: QAbstractButton | None = None
        self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self._cards: dict[str, _DeviceCard] = {}
        self._inactive_actions: _SharedImages = {}
        self._header_glyphs: dict[str, _SharedImages] = {}
        self._card_signatures: dict[str, tuple] = {}
        self._active_detail_cards: set[_DeviceCard] = set()
        self._shutdown_prepared = False
        self._connection_panel: QWidget | None = None
        layout = QVBoxLayout(self)
        self._page_layout = layout
        # 工作区已经提供标题和正文的统一边距，设备行和空态只保留内部纵向留白。
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.toolbar = QWidget(self)
        self.title_label = StrongBodyLabel(tr("设备列表"), self.toolbar)
        self.toolbar.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self._toolbar_layout = QBoxLayout(QBoxLayout.Direction.LeftToRight, self.toolbar)
        self._toolbar_layout.setContentsMargins(0, 0, 0, 0)
        self._toolbar_layout.setSpacing(12)
        self._toolbar_layout.addWidget(self.title_label, 1)
        self._toolbar_actions = QWidget(self.toolbar)
        action_layout = FlowLayout(self._toolbar_actions, isTight=True)
        self._toolbar_action_layout = action_layout
        action_layout.setContentsMargins(0, 0, 0, 0)
        action_layout.setHorizontalSpacing(8)
        action_layout.setVerticalSpacing(8)
        self.connect_button = TransparentPushButton(
            FluentIcon.CONNECT, tr("连接设备"), self._toolbar_actions,
        )
        self.connect_button.setCheckable(True)
        self.connect_button.setProperty("keyboardFocus", False)
        self.connect_button.installEventFilter(self)
        self.connect_button.setAccessibleName(tr("连接设备"))
        self.connect_button.setToolTip(tr("展开或收起设备连接区"))
        self.connect_button.clicked.connect(self.connect_requested)
        self.disconnect_button = TransparentPushButton(
            FluentIcon.CANCEL, tr("断开"), self._toolbar_actions,
        )
        self.disconnect_button.setToolTip(tr("断开已勾选设备的 ADB 连接"))
        self.disconnect_button.setAccessibleName(tr("断开已勾选设备的 ADB 连接"))
        self.disconnect_button.clicked.connect(self.disconnect_requested)
        self.refresh_button = TransparentToolButton(FluentIcon.SYNC, self._toolbar_actions)
        self.refresh_button.setAccessibleName(tr("刷新设备"))
        self.refresh_button.clicked.connect(self.refresh_requested)
        action_layout.addWidget(self.connect_button)
        action_layout.addWidget(self.disconnect_button)
        action_layout.addWidget(self.refresh_button)
        self._toolbar_layout.addWidget(self._toolbar_actions, 0, Qt.AlignmentFlag.AlignRight)
        layout.addWidget(self.toolbar)
        # 工具栏后的基础间距常驻；连接区的额外间距随裁剪高度展开，避免显隐瞬跳。
        layout.addSpacing(4)
        self.cards_container = QWidget(self)
        self._cards_layout = QVBoxLayout(self.cards_container)
        self._cards_layout.setContentsMargins(0, 0, 0, 0)
        self._cards_layout.setSpacing(10)
        self._cards_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.ios_hint = CaptionLabel(self)
        self.ios_hint.setWordWrap(True)
        layout.addWidget(self.ios_hint)
        layout.addWidget(self.cards_container)
        self.empty_card = QWidget(self)
        empty_layout = QVBoxLayout(self.empty_card)
        empty_layout.setContentsMargins(0, 24, 0, 24)
        empty_layout.setSpacing(12)
        self.empty_title = BodyLabel(self.empty_card)
        self.empty_description = BodyLabel(self.empty_card)
        self.empty_description.setWordWrap(True)
        empty_layout.addWidget(self.empty_title)
        empty_layout.addWidget(self.empty_description)
        layout.addWidget(self.empty_card)
        BaseStyles.ui_font_changed.connect(self._apply_fonts)
        BaseStyles.theme_changed.connect(self._apply_theme)
        BaseStyles.accent_color_changed.connect(self._apply_theme)
        self._apply_theme()
        self._apply_fonts()
        self.set_device_context([], [], "empty")

    @property
    def device_cards(self) -> tuple[_DeviceCard, ...]:
        """按当前发现顺序返回可见设备卡，不包含仅存在于历史缓存的设备。"""
        return tuple(self._cards[device] for device in self._listed_devices())

    def _listed_devices(self) -> tuple[str, ...]:
        return (*self._connected, *self._ios_metadata, *(
            device for device, operation in self._mirror_operations.items()
            if operation.retain and device not in self._connected
            and device not in self._ios_metadata
        ))

    def set_mirror_controls(self, controls: QWidget, toggle: QAbstractButton) -> None:
        """同一工具栏承接连接和投屏设置，两项展开内容均在设备列表之前。"""
        if self._mirror_controls is controls and self._mirror_toggle is toggle:
            return
        if self._mirror_controls is not None:
            raise ValueError("mirror controls are already attached")
        self._mirror_controls, self._mirror_toggle = controls, toggle
        self._toolbar_action_layout.insertWidget(1, toggle)
        toggle.setFont(BaseStyles.font_for_role(FontRole.UI))
        toggle.setMinimumHeight(self.connect_button.minimumHeight())
        QWidget.setTabOrder(self.connect_button, toggle)
        QWidget.setTabOrder(toggle, self.disconnect_button)
        QWidget.setTabOrder(self.disconnect_button, self.refresh_button)
        toggle.installEventFilter(self)
        toggle.toggled.connect(self._reflow_toolbar)
        self._page_layout.insertWidget(self._page_layout.indexOf(self.ios_hint), controls)
        self._reflow_toolbar()

    def set_mirror_operations(
        self, operations: Mapping[str, DeviceRowOperation], selection_locked: bool = False,
    ) -> None:
        """同步镜像拥有者的只读快照，仍在清理的离线目标保留在原列表。"""
        if (self._mirror_operations == operations
                and self._mirror_selection_locked == selection_locked):
            return
        self._mirror_operations = dict(operations)
        self._mirror_selection_locked = selection_locked
        self._sync_card_list()

    def selection_focus_target(self) -> QWidget:
        """返回可勾选的第一个设备，空列表则返回设备连接入口。"""
        for card in self.device_cards:
            if card.selection.isEnabled():
                return card.selection
        return self.connect_button if self.connect_button.isEnabled() else self

    def focus_device_selection(self) -> None:
        """让键盘操作回到设备选择。"""
        self._focus_control(self.selection_focus_target(), Qt.FocusReason.ShortcutFocusReason)

    def locate_device(self, device: str) -> bool:
        """任务中心可定位运行或清理中的设备，定位不会改变勾选。"""
        card = self._cards.get(device)
        if card is None:
            return False
        target = card.selection if card.selection.isEnabled() else card.remote_button
        if not target.isEnabled():
            target = card.details_button
        self._focus_control(target, Qt.FocusReason.OtherFocusReason)
        return True

    def _focus_control(self, target: QWidget, reason: Qt.FocusReason) -> None:
        target.setFocus(reason)
        parent = self.parentWidget()
        while parent is not None:
            if isinstance(parent, QScrollArea):
                parent.ensureWidgetVisible(target, 0, 10)
                break
            parent = parent.parentWidget()

    def prepare_shutdown(self) -> None:
        """保持详情展开意图，先同步结束所有卡片，再允许宿主停止布局与后台协调器。"""
        if self._shutdown_prepared:
            return
        self._shutdown_prepared = True
        for card in tuple(self._cards.values()):
            card.prepare_shutdown()
        if self._active_detail_cards:
            self._active_detail_cards.clear()
            self.details_transition_changed.emit(False)

    def set_connection_panel(self, panel: QWidget) -> None:
        """挂载唯一连接区，尾部间距由面板一并裁剪，隐藏时不留下占位。"""
        if self._connection_panel is panel:
            return
        if self._connection_panel is not None:
            raise ValueError("device connection panel is already attached")
        self._connection_panel = panel
        panel.setContentsMargins(0, 0, 0, 14)
        self._page_layout.insertWidget(2, panel)

    def set_connection_expanded(self, expanded: bool) -> None:
        """以连接区的展开意图同步入口，动画中的残留画面不延迟按钮反馈。"""
        self.connect_button.setChecked(expanded)
        text = tr("收起连接") if expanded else tr("连接设备")
        self.connect_button.setText(text)
        self.connect_button.setAccessibleName(text)
        self._sync_connection_icon()
        self._reflow_toolbar()

    def _sync_connection_icon(self) -> None:
        """展开图标跟随当前 Fluent 强调色，普通状态沿用默认图标颜色。"""
        if self.connect_button.isChecked():
            color = themeColor()
            self.connect_button.setIcon(FluentIcon.UP.colored(color, color))
        else:
            self.connect_button.setIcon(FluentIcon.CONNECT)

    def eventFilter(self, watched, event) -> bool:
        if watched is self._mirror_toggle and event.type() in {
            QEvent.Type.Show, QEvent.Type.Hide, QEvent.Type.FontChange,
        }:
            self._reflow_toolbar()
        if watched is self.connect_button:
            keyboard_focus = None
            if event.type() == QEvent.Type.FocusIn and isinstance(event, QFocusEvent):
                keyboard_focus = event.reason() in (
                    Qt.FocusReason.TabFocusReason, Qt.FocusReason.BacktabFocusReason,
                    Qt.FocusReason.ShortcutFocusReason,
                )
            elif event.type() == QEvent.Type.MouseButtonPress:
                keyboard_focus = False
            elif event.type() == QEvent.Type.KeyPress:
                keyboard_focus = True
            if keyboard_focus is not None and watched.property("keyboardFocus") != keyboard_focus:
                # 鼠标点击仅切换展开状态；键盘导航仍需要明确的焦点提示。
                button = self.connect_button
                button.setProperty("keyboardFocus", keyboard_focus)
                button.style().unpolish(button)
                button.style().polish(button)
                button.update()
        return super().eventFilter(watched, event)

    def set_device_labels(self, labels: Mapping[str, str]) -> None:
        """接收宿主分配的稳定标签，同名设备按编号区分，不对外展示路由标识。"""
        if self._device_labels != labels:
            self._device_labels = dict(labels)
            self._refresh_cards()

    def set_device_metadata(self, records: Iterable[Mapping[str, object]]) -> None:
        """只接收主窗口提供的内存元数据副本，不加载存储或执行设备查询。"""
        self._metadata = {
            str(record["ip"]): dict(record) for record in records if record.get("ip")
        }
        self._refresh_cards()
        self._refresh_discovery_controls()

    def update_device_metadata(self, record: Mapping[str, object]) -> None:
        """原位替换单设备展示快照；不重排卡片或触碰其他设备的选择和布局。"""
        device_id = str(record.get("ip", ""))
        if device_id not in self._connected:
            return
        snapshot = dict(record)
        if self._metadata.get(device_id) == snapshot:
            return
        self._metadata[device_id] = snapshot
        self._refresh_cards()

    def set_device_context(self, selected, connected, state) -> None:
        """保持原三参数接口；同设备刷新原位更新，移除卡片延迟释放以避开信号栈。"""
        self._selected = tuple(dict.fromkeys(str(device) for device in selected if device))
        self._connected = tuple(dict.fromkeys(str(device) for device in connected if device))
        self._state = str(state)
        self._sync_card_list()

    def set_ios_devices(self, records: Mapping, discovery_state: str) -> None:
        """Apple 设备仅接入可见卡片和投屏入口，操作目标仍由 ADB 上下文持有。"""
        self._ios_state = discovery_state
        self._ios_metadata = {
            device: {key: value for key, value in record.items() if key != "udid"}
            for device, record in records.items()
        }
        self._sync_card_list()

    def set_ios_selection(self, selected: tuple[str, ...], locked: bool) -> None:
        """投影远控已确认的苹果选择，保持 ADB 操作与断开按钮的目标独立。"""
        if self._ios_selected == selected and self._ios_selection_locked == locked:
            return
        self._ios_selected = selected
        self._ios_selection_locked = locked
        self._refresh_cards()

    def _sync_card_list(self) -> None:
        connected = self._listed_devices()
        for device_id in tuple(self._cards):
            if device_id not in connected:
                card = self._cards.pop(device_id)
                self._card_signatures.pop(device_id, None)
                card.set_snapshot(self._metadata.get(device_id, {}), False, "offline")
                self._cards_layout.removeWidget(card)
                card.hide()
                card.deleteLater()
        for index, device_id in enumerate(connected):
            if device_id not in self._cards:
                card = _DeviceCard(
                    device_id, self.cards_container, glyphs=self._header_glyphs,
                    ios=device_id in self._ios_metadata or device_id.startswith("ios:"),
                )
                if not card._ios:
                    card.action_container.setGraphicsEffect(
                        _InactiveActions(card, self._inactive_actions)
                    )
                if self._shutdown_prepared:
                    card.prepare_shutdown()
                card.selection_toggled.connect(self._request_selection)
                card.action_requested.connect(self._request_device_action)
                card.mirror_requested.connect(self._request_mirror_operation)
                card.details_transition_changed.connect(
                    lambda active, target=card: self._on_details_transition_changed(target, active)
                )
                card.details_geometry_changed.connect(self.details_geometry_changed)
                self._cards[device_id] = card
            if self._cards_layout.indexOf(self._cards[device_id]) != index:
                self._cards_layout.insertWidget(index, self._cards[device_id])
        self._refresh_cards()
        self._refresh_discovery_controls()

    def _on_details_transition_changed(self, card: _DeviceCard, active: bool) -> None:
        """多张设备卡可以同时开合；最后一张完成或隐藏后才释放概览布局门禁。"""
        was_active = bool(self._active_detail_cards)
        if active:
            self._active_detail_cards.add(card)
        else:
            self._active_detail_cards.discard(card)
        is_active = bool(self._active_detail_cards)
        if was_active != is_active:
            self.details_transition_changed.emit(is_active)

    def _card_metadata(self, device: str) -> Mapping[str, object]:
        if device in self._ios_metadata:
            return self._ios_metadata[device]
        if device in self._connected:
            return self._metadata.get(device, {})
        previous = self._card_signatures.get(device)
        return previous[0] if previous else {}

    def _refresh_cards(self) -> None:
        """同设备只在投影变化时刷新；拔线后保留原有显示名称、序号和已取得的参数。"""
        names = {}
        if self._device_labels:
            for key in self._cards:
                metadata = self._card_metadata(key)
                # Android 的品牌和型号分栏显示，判断重名时要合看，避免不同品牌误加编号。
                name = _overview_device_name if metadata.get("platform") == "ios" else _device_name
                names[key] = name(key, metadata).casefold()
        counts = Counter(names.values())
        for device, card in self._cards.items():
            meta = self._card_metadata(device)
            previous = self._card_signatures.get(device)
            number = (self._device_labels.get(device, "").partition(" · ")[0]
                      if counts[names.get(device, "")] > 1 else "")
            if device in self._ios_metadata:
                state, selected = self._ios_state, device in self._ios_selected
                locked = self._mirror_selection_locked or self._ios_selection_locked
            elif device in self._connected:
                state, selected = self._state, device in self._selected
                locked = self._mirror_selection_locked
            else:
                state, selected, locked = "offline", False, True
                number = previous[-1] if previous else number
            if device.casefold() in number.casefold():
                number = ""
            operation = self._mirror_operations.get(device)
            signature = (meta, selected, state, locked, operation, number)
            if previous != signature:
                self._card_signatures[device] = signature
                if previous is not None and previous[:-1] == signature[:-1]:
                    card.update_number(number, operation)
                    continue
                card.set_snapshot(meta, selected, state, selection_locked=locked,
                                  operation=operation, number=number)

    def _refresh_discovery_controls(self) -> None:
        self.empty_card.setVisible(not self._cards)
        self.cards_container.setVisible(bool(self._cards))
        self.empty_title.setText({
            "scanning": tr("正在查找 Android 设备"),
            "unavailable": tr("暂时无法连接 ADB"),
        }.get(self._state, tr("连接第一台 Android 设备")))
        self.empty_description.setText({
            "scanning": tr("请稍候。使用 USB 连接时，请在设备上允许 USB 调试。"),
            "unavailable": tr(
                "点击设备列表旁的刷新按钮重试；若仍无法发现设备，可在设置中重启 ADB。"
            ),
        }.get(self._state, tr("使用 USB 连接并允许设备上的调试授权，或输入无线调试地址。")))
        if self._ios_state == "ready" and self._state == "empty":
            self.empty_title.setText(tr("连接第一台设备"))
            self.empty_description.setText(
                tr("Android 设备请允许 USB 调试，iPhone 或 iPad 请解锁并信任此电脑。")
            )
        # 工具检查早于 USB 枚举。没有已识别的 Apple 设备时，安装说明只放在刷新入口。
        missing_tools = self._ios_state == "tools_missing"
        self.ios_hint.setText(
            tr("iOS 识别需要 libimobiledevice 工具。") if missing_tools
            else tr("暂时无法发现 iOS 设备。请检查 USB 连接和 Apple 移动设备服务，然后刷新。")
        )
        self.ios_hint.setVisible(
            self._ios_state == "unavailable" or (missing_tools and bool(self._ios_metadata))
        )
        refresh_tip = tr("重新扫描 USB 与无线设备的在线状态")
        if missing_tools and not self._ios_metadata:
            refresh_tip += f"\n{self.ios_hint.text()}"
        self.refresh_button.setToolTip(refresh_tip)
        self.refresh_button.setAccessibleDescription(refresh_tip)
        self.connect_button.setEnabled(self._state != "scanning")
        self.refresh_button.setEnabled(self._state != "scanning")
        # 批量管理沿用已选目标，主窗口提交时再读取当前选择，不缓存旧目标。
        self.disconnect_button.setEnabled(bool(self._selected))
        self._reflow_toolbar()
        self.updateGeometry()

    def _request_selection(self, device_id: str, checked: bool) -> None:
        if self._mirror_selection_locked:
            return
        if device_id in self._ios_metadata:
            if (self._ios_selection_locked
                    or not ios_selectable(self._ios_state, self._ios_metadata[device_id])):
                return
            selected = [device for device in self._ios_selected if device != device_id]
            if checked:
                selected.append(device_id)
            self.ios_selection_requested.emit(selected)
            return
        if device_id not in self._connected or self._state != "ready":
            return
        selected = [
            device for device in self._selected if device != device_id and device in self._connected
        ]
        if checked:
            selected.append(device_id)
        self.selection_requested.emit(selected)

    def _request_device_action(self, section: str, feature: str, device_id: str) -> None:
        if ((section, feature) in {("devices", "files"), ("apps", "manager")}
                and device_id in self._connected and device_id in self._selected
                and self._state == "ready"):
            self.device_action_requested.emit(section, feature, device_id)

    def _request_mirror_operation(self, device: str, action: str) -> None:
        card = self._cards.get(device)
        if card is not self.sender() or card is None:
            return
        if ((action == card._mirror_action and card.remote_button.isEnabled())
                or (action == "stop" and card.stop_button.isEnabled())):
            self.mirror_operation_requested.emit(device, action)

    @Slot()
    def _apply_theme(self) -> None:
        self._inactive_actions.clear()
        for images in self._header_glyphs.values():
            images.clear()
        # 仅连接入口的选中态强调文字，保留 Fluent 透明底色和悬停、按下反馈。
        selected = "TransparentPushButton:checked:enabled { color: --ThemeColorPrimary; }"
        focus = (
            'TransparentPushButton[keyboardFocus="true"]:focus '
            "{ border: 2px solid %s; border-radius: 6px; }"
        )
        setCustomStyleSheet(
            self.connect_button,
            selected + focus % BaseStyles.color_for("Light", "BORDER_FOCUS"),
            selected + focus % BaseStyles.color_for("Dark", "BORDER_FOCUS"),
        )
        self._sync_connection_icon()
        for button in (self.disconnect_button, self.refresh_button):
            apply_focus_indicator(button)
        for card in self._cards.values():
            card.update()

    @Slot()
    def _apply_fonts(self) -> None:
        font = BaseStyles.font_for_role(FontRole.UI)
        apply_label_role(self.title_label, FontRole.TITLE, bold=True)
        for widget in (
            self.empty_description, self.connect_button, self.refresh_button,
            self.disconnect_button,
        ):
            widget.setFont(font)
        title_font = BaseStyles.font_for_role(FontRole.UI)
        title_font.setBold(True)
        self.empty_title.setFont(title_font)
        self.connect_button.setMinimumHeight(max(
            32, self.connect_button.sizeHint().height(),
            self.connect_button.fontMetrics().height() + 16,
        ))
        self.refresh_button.setFixedSize(
            self.connect_button.minimumHeight(), self.connect_button.minimumHeight()
        )
        self.disconnect_button.setMinimumHeight(self.connect_button.minimumHeight())
        if self._mirror_toggle is not None:
            self._mirror_toggle.setFont(font)
            self._mirror_toggle.setMinimumHeight(self.connect_button.minimumHeight())
        # 两种状态共用宽度，英文文案变化时也不推动相邻按钮。
        metrics = self.connect_button.fontMetrics()
        chrome = self.connect_button.sizeHint().width() - metrics.horizontalAdvance(
            self.connect_button.text()
        )
        self.connect_button.setFixedWidth(chrome + max(
            metrics.horizontalAdvance(tr("连接设备")), metrics.horizontalAdvance(tr("收起连接")),
        ))
        for card in self._cards.values():
            card.apply_fonts()
        self._reflow_toolbar()

    def _reflow_toolbar(self) -> None:
        """优先保留同行页头，在字号或宽度不足时顺序换行显示设备操作。"""
        actions = [button for button in (
            self.connect_button, self._mirror_toggle, self.disconnect_button, self.refresh_button,
        ) if button is not None and not button.isHidden()]
        action_width = (sum(max(button.minimumWidth(), button.sizeHint().width())
                            for button in actions)
                        + self._toolbar_action_layout.horizontalSpacing() * (len(actions) - 1) + 2)
        available = max(1, self.width())
        width = min(available, action_width)
        self._toolbar_actions.setFixedWidth(width)
        self._toolbar_actions.setFixedHeight(self._toolbar_action_layout.heightForWidth(width))
        required = (
            self.title_label.sizeHint().width()
            + action_width + 12
        )
        vertical = self.width() < required
        self._toolbar_layout.setDirection(
            QBoxLayout.Direction.TopToBottom if vertical else QBoxLayout.Direction.LeftToRight
        )
        # 纵排标题保持自然高度，不能随下面的展开动画变化。
        self._toolbar_layout.setStretch(0, 0 if vertical else 1)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._reflow_toolbar()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        # 连接区和投屏设置只改变页面高度，工具栏按宽度和按钮状态重排。
        if event.size().width() != event.oldSize().width():
            self._reflow_toolbar()
