"""用应用图标预览并选择主题色系。"""

from PySide6.QtCore import QPointF, QRect, QSignalBlocker, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPaintEvent
from PySide6.QtWidgets import QButtonGroup, QHBoxLayout, QToolButton, QWidget

from gui.i18n import tr
from gui.styles import BaseStyles
from gui.styles.fluent import set_function_tooltip
from utils.app_icon import ICON_PRESETS, IconPreset, load_app_icon


class _PresetButton(QToolButton):
    """只绘制原图及状态点，避免系统工具按钮的底板或焦点框改变图标颜色。"""

    def __init__(self, preset: IconPreset, parent: QWidget) -> None:
        super().__init__(parent)
        self._accent = QColor(preset.accent)
        self.setCheckable(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_MacShowFocusRect, False)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAccessibleName(tr(preset.name))
        set_function_tooltip(self, preset.name)
        self.setIcon(load_app_icon(preset.accent))

    def paintEvent(self, event: QPaintEvent) -> None:
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            size = self.width() - 10
            if self.isDown():
                size -= 2
            elif self.underMouse() or self.hasFocus():
                size += 2
            icon_rect = QRect(0, 0, size, size)
            icon_rect.moveCenter(self.rect().adjusted(0, 0, 0, -6).center())
            self.icon().paint(painter, icon_rect)
            if self.isChecked():
                color = self._accent
                if BaseStyles.current_theme() == "Dark":
                    color = color.lighter(165)
                center = QPointF(self.width() / 2, self.height() - 4)
                painter.setBrush(color)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.drawEllipse(center, 2.5, 2.5)


class ThemePresetSelector(QWidget):
    """单选图标组。旧版自定义颜色不冒充任何预设，直到用户主动选择。"""

    colorChanged = Signal(QColor)

    def __init__(self, color: QColor, parent: QWidget) -> None:
        super().__init__(parent)
        self._group = QButtonGroup(self)
        self._row = QHBoxLayout(self)
        self._row.setContentsMargins(0, 0, 0, 0)
        self._row.setSpacing(6)
        for index, preset in enumerate(ICON_PRESETS):
            button = _PresetButton(preset, self)
            self._group.addButton(button, index)
            self._row.addWidget(button)
        self.reflow()
        self.setColor(color)
        self._group.idToggled.connect(self._on_toggled)

    def reflow(self, available: int | None = None) -> None:
        """窄窗时等比缩小图标与点击区域，保留整排六项。"""
        buttons = self._group.buttons()
        side = 44
        if available is not None:
            gaps = self._row.spacing() * (len(buttons) - 1)
            side = max(30, min(side, (available - gaps) // len(buttons)))
        for button in buttons:
            button.setFixedSize(side, side)

    def setColor(self, color: QColor) -> None:
        """初始化及重置时只同步勾选状态，不回写配置。"""
        self.color = QColor(color)
        with QSignalBlocker(self._group):
            self._group.setExclusive(False)
            for index, preset in enumerate(ICON_PRESETS):
                self._group.button(index).setChecked(self.color == QColor(preset.accent))
            self._group.setExclusive(True)

    def selected_name(self) -> str:
        button = self._group.checkedButton()
        return button.accessibleName() if button else tr("旧版自定义色")

    def _on_toggled(self, index: int, checked: bool) -> None:
        if checked:
            self.color = QColor(ICON_PRESETS[index].accent)
            self.colorChanged.emit(self.color)
