"""让原生 SettingCard 按项目字号换行，并保持操作控件可达。"""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QGridLayout, QLabel, QSizePolicy, QWidget
from qfluentwidgets import SettingCard

from gui.styles import BaseStyles, FontRole
from gui.widgets.material_card import configure_setting_card_material


def apply_setting_text_style(widget: QWidget, role: FontRole, *, bold: bool = False) -> None:
    """只覆盖卡片叶子标签的字体，保留 Fluent 自身的主题颜色和背景。"""

    font = BaseStyles.font_for_role(role)
    family = font.family().replace("'", "\\'")
    widget.setStyleSheet(
        f"font-family: '{family}'; font-size: {font.pointSizeF()}pt; "
        f"font-weight: {600 if bold else 400};"
    )


class SettingsCardPresentation:
    """复用 SettingCard 的控件和信号，按文字度量调整说明与操作的排布。"""

    def __init__(self, card: SettingCard, control: QWidget) -> None:
        self.card = card
        self.control = control
        configure_setting_card_material(card)
        # 保留原卡片和操作控件的身份，仅替换固定高度的内部排布。
        while card.vBoxLayout.count():
            card.vBoxLayout.takeAt(0)
        while card.hBoxLayout.count():
            card.hBoxLayout.takeAt(0)
        self.body = QWidget(card)
        # 正文由卡片和滚动视口裁切；macOS 窗口安全区不能再次压缩视口外的正文，
        # 否则滚入前的底部边距可能超过卡高，让标题与说明使用负高度网格。
        self.body.setAttribute(Qt.WidgetAttribute.WA_ContentsMarginsRespectsSafeArea, False)
        self.grid = QGridLayout(self.body)
        self.grid.setContentsMargins(0, 0, 0, 0)
        self.grid.setHorizontalSpacing(16)
        self.grid.setVerticalSpacing(6)
        # 高操作控件（例如二维码）跨两行时，文字仍作为紧邻的一组居中，
        # 不让多余行高把标题与说明分散到卡片上下两端。
        self.grid.addWidget(card.titleLabel, 0, 0, Qt.AlignmentFlag.AlignBottom)
        self.grid.addWidget(card.contentLabel, 1, 0, Qt.AlignmentFlag.AlignTop)
        self.grid.setColumnStretch(0, 1)
        card.hBoxLayout.setContentsMargins(16, 16, 16, 16)
        card.hBoxLayout.setSpacing(16)
        card.hBoxLayout.addWidget(card.iconLabel, 0, Qt.AlignmentFlag.AlignTop)
        card.hBoxLayout.addWidget(self.body, 1)
        for label in (card.titleLabel, card.contentLabel):
            label.setWordWrap(True)
            label.setMinimumWidth(0)
            label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        control.setAccessibleName(card.titleLabel.text())
        control.setAccessibleDescription(card.contentLabel.text())
        self.compact = False

    def _label_height(self, label: QLabel, width: int) -> int:
        """按实际文本列宽测量；特定卡片可在自然高度之上预留稳定的行高。"""
        return max(label.fontMetrics().height(), label.heightForWidth(width))

    @staticmethod
    def body_width(width: int) -> int:
        """左右内距、图标和图文间隔各占 16 像素，剩余宽度由文字和操作共享。"""
        return max(1, width - 64)

    def reflow(self, width: int) -> None:
        """窄卡片把操作移至说明下方；完整保留说明和按钮的可读尺寸。"""

        card = self.card
        body_width = self.body_width(width)
        # 操作控件的最小宽度可大于 sizeHint；按实际布局约束
        # 预留操作空间，避免较长译文按过宽的文本列测高后被裁切。
        action_width = max(
            self.control.minimumWidth(), self.control.minimumSizeHint().width(),
            self.control.sizeHint().width(),
        )
        text_minimum = max(
            card.titleLabel.fontMetrics().horizontalAdvance(card.titleLabel.text()),
            card.contentLabel.fontMetrics().averageCharWidth() * 22,
        )
        self.compact = body_width < text_minimum + action_width + 16
        card.hBoxLayout.setAlignment(
            card.iconLabel,
            Qt.AlignmentFlag.AlignTop if self.compact else Qt.AlignmentFlag.AlignVCenter,
        )
        self.grid.removeWidget(self.control)
        self.grid.addWidget(
            self.control,
            2 if self.compact else 0,
            0 if self.compact else 1,
            1 if self.compact else 2,
            1,
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
        )
        text_width = body_width if self.compact else max(1, body_width - action_width - 16)
        text_height = 0
        for label in (card.titleLabel, card.contentLabel):
            if label.isHidden():
                continue
            # 新建的路径标签可能尚未应用 QSS；先落实最终字体，避免首次卡高
            # 混入默认字号，直到后续交互重排才收缩并改变整页滚动范围。
            label.ensurePolished()
            label.setMinimumHeight(0)
            label.setMaximumHeight(16777215)
            height = self._label_height(label, text_width)
            label.setFixedHeight(height)
            # 本层已按实际列宽测高；文本更新会重新启用 QLabel 的自动测高，
            # 关闭该提示，避免布局项缓存的旧行高覆盖本次固定高度。
            policy = label.sizePolicy()
            policy.setHeightForWidth(False)
            label.setSizePolicy(policy)
            text_height += height + (6 if text_height else 0)
        action_height = max(self.control.minimumHeight(), self.control.sizeHint().height())
        height = (
            text_height + 6 + action_height
            if self.compact else max(text_height, action_height)
        )
        card.setFixedHeight(height + 32)
        card.updateGeometry()
