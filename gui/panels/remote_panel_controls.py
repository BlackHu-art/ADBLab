"""提供远程控制的开放分区、会话提示和自适应画质预设。"""


from PySide6.QtCore import QEvent, QRectF, QSignalBlocker, QSize, Qt, Slot
from PySide6.QtGui import QColor, QIcon, QPainter
from PySide6.QtWidgets import (
    QApplication,
    QGridLayout,
    QSizePolicy,
    QStackedLayout,
    QStyle,
    QStyleOptionButton,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    BodyLabel,
    ComboBox,
    HorizontalSeparator,
    SegmentedWidget,
    TransparentPushButton,
    VerticalSeparator,
    themeColor,
)
from qfluentwidgets.common.icon import getIconColor

from gui.styles import BaseStyles, FontRole
from gui.styles.fluent import (
    apply_focus_indicator,
    apply_font_role,
    apply_label_role,
    font_qss,
    set_fluent_font_rule,
    set_function_tooltip,
)
from gui.styles.icon_loader import ResourceIcon
from gui.styles.material import ensure_material_observer


class RemoteDisclosureButton(TransparentPushButton):
    """在文字右侧显示开合方向，紧凑布局只保留居中的折角。"""

    _down = ResourceIcon("caret-down.svg")
    _up = ResourceIcon("caret-up.svg")

    def __init__(self, text: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setText(text)
        self.setCheckable(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

    def initStyleOption(self, option: QStyleOptionButton) -> None:
        super().initStyleOption(option)
        # 只反转当前按钮的图文排列，由 Qt 统一处理焦点、按压以及仅有图标时的居中。
        setattr(option, "direction", Qt.LayoutDirection.RightToLeft)
        setattr(option, "icon", (self._up if self.isChecked() else self._down).icon())

    def width_for_text(self, label: str) -> int:
        """按当前字体和按钮盒模型测量完整动作文案，收起或窄窗时也可直接调用。"""
        self.ensurePolished()
        option = QStyleOptionButton()
        self.initStyleOption(option)
        setattr(option, "text", label)
        size = self.fontMetrics().size(Qt.TextFlag.TextShowMnemonic, label)
        size.setWidth(size.width() + self.iconSize().width() + 4)
        return self.style().sizeFromContents(QStyle.ContentsType.CT_PushButton,
                                             option, size, self).width()

    def sizeHint(self) -> QSize:
        size = super().sizeHint()
        size.setWidth(self.width_for_text(self.text()) if self.text() else size.height())
        return size


def _option_accent() -> QColor:
    """用户可选任意强调色；只在它与未开启笔画或内容底板难以区分时采用主题备用色。"""
    def luminance(color: QColor) -> float:
        channels = [
            c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4
            for c in (color.redF(), color.greenF(), color.blueF())
        ]
        return sum(channel * weight for channel, weight in zip(channels, (0.2126, 0.7152, 0.0722)))

    accent = themeColor()
    idle = QColor(getIconColor())
    background = QColor(BaseStyles.color("CONTENT_BG"))
    dark, light = sorted((luminance(accent), luminance(background)))
    contrast = (light + 0.05) / (dark + 0.05)
    ink_difference = max(
        abs(accent.red() - idle.red()), abs(accent.green() - idle.green()),
        abs(accent.blue() - idle.blue()),
    )
    if contrast < 3 or ink_difference < 48:
        return QColor(BaseStyles.color("GROUP_TITLE_COLOR"))
    return accent


class RemoteOptionButton(TransparentPushButton):
    """独立切换一个启动选项，启用时沿用设备概览的图文强调色。"""

    def __init__(self, title: str, icon: ResourceIcon, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setText(title)
        self.setIcon(icon)
        self.setIconSize(QSize(18, 18))
        self.setCheckable(True)
        self.setAccessibleName(title)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_LayoutUsesWidgetRect)
        self.refresh_style()

    def refresh_style(self) -> None:
        """按当前字号预留稳定点击面，键盘焦点和选中态只改变颜色。"""
        apply_font_role(self)
        accent = self._accent = _option_accent()
        selector = 'RemoteOptionButton[hasIcon="true"]'
        # 会话锁定后仍允许查看配置，已开启项用减淡的强调色保留区别。
        muted = f"rgba({accent.red()}, {accent.green()}, {accent.blue()}, 110)"
        apply_focus_indicator(
            self, selector=selector, keyboard_only=True,
            content_qss=(
                f"RemoteOptionButton:checked:enabled {{ color: {accent.name()}; }}"
                f"RemoteOptionButton:checked:disabled {{ color: {muted}; }}"
                f'{selector}[adblabKeyboardFocus="true"]:focus {{ border-color: {accent.name()}; }}'
            ),
        )
        self.setFixedHeight(max(34, self.sizeHint().height(), self.fontMetrics().height() + 12))
        self.updateGeometry()

    def _drawIcon(self, icon, painter: QPainter, rect: QRectF, state=QIcon.State.Off) -> None:
        # 加载配置会临时屏蔽信号；绘制时读取实际状态，切换主题也无需更换控件图标。
        if self.isChecked() and isinstance(icon, ResourceIcon):
            icon = icon.icon(color=self._accent)
        super()._drawIcon(icon, painter, rect, state)


def _refresh_session_surface(widget: QWidget, mica: bool) -> None:
    """会话底板随实际宿主材质更新；半透明色沿用原生 Fluent 卡片。"""
    dark = BaseStyles.resolved_theme() == "Dark"
    background = (
        f"rgba(255, 255, 255, {13 if dark else 170})" if mica
        else BaseStyles.color("PANEL_BG")
    )
    border = (
        "rgba(255, 255, 255, 28)" if dark else "rgba(0, 0, 0, 24)"
    ) if mica else BaseStyles.color("BORDER_COLOR")
    widget.setStyleSheet(
        "RemoteSection[remoteSectionSurface=true] {"
        f"background: {background}; border: 1px solid {border}; border-radius: 6px; }}"
    )


class RemoteWorkspaceDivider(VerticalSeparator):
    """并排时分隔两组操作；依据实际几何跟随回流，不占布局宽度。"""

    def __init__(self, parent: QWidget, sections: tuple[QWidget, ...]) -> None:
        super().__init__(parent)
        self.setObjectName("remoteWorkspaceDivider")
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self._sections = sections
        for section in sections:
            section.installEventFilter(self)
        parent.installEventFilter(self)
        self.hide()

    def eventFilter(self, watched, event) -> bool:
        if event.type() in (QEvent.Type.Resize, QEvent.Type.Move, QEvent.Type.Show):
            left, right, *lower = (section.geometry() for section in self._sections)
            separate = right.left() > left.right() and abs(right.top() - left.top()) <= 2
            self.setVisible(separate)
            if separate:
                bottom = max(rect.bottom() for rect in (left, right, *lower))
                self.setGeometry(
                    (left.right() + right.left()) // 2 - 1, left.top(),
                    3, bottom - left.top() + 1,
                )
        return super().eventFilter(watched, event)


class RemoteSection(QWidget):
    """开放分区保留布局接口，指定分区绘制底板，主题连接随控件销毁。"""

    def __init__(
        self, title: str, parent=None, *, surface: bool = False, divider: bool = False,
    ) -> None:
        super().__init__(parent)
        self.setAccessibleName(title)
        self.setProperty("fontRole", FontRole.UI.value)
        self.setProperty("remoteSectionSurface", surface)
        self.headerView = QWidget(self)
        self.headerView.setMinimumHeight(36)
        self.headerView.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        self.headerLayout = QGridLayout(self.headerView)
        self.headerLayout.setContentsMargins(0, 0, 0, 0)
        self.headerLayout.setSpacing(12)
        self.headerLabel = BodyLabel(title, self.headerView)
        self.headerLabel.setWordWrap(True)
        apply_label_role(self.headerLabel, FontRole.UI, color_key="TITLE_COLOR", bold=True)
        self.headerLayout.addWidget(self.headerLabel, 0, 0)
        self.headerLayout.setColumnStretch(1, 1)
        self.view = QWidget(self)
        self.viewLayout = QVBoxLayout(self.view)
        self.viewLayout.setContentsMargins(0, 0, 0, 0)
        self.viewLayout.setSpacing(16)
        self.viewLayout.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.vBoxLayout = QVBoxLayout(self)
        inset = 12 if surface else 0
        self.vBoxLayout.setContentsMargins(inset, inset, inset, inset)
        self.vBoxLayout.setSpacing(0 if divider else 8)
        self.separator = HorizontalSeparator(self)
        if divider:
            self.vBoxLayout.addWidget(self.separator)
            # 标题后的间距属于可展开内容，跟随内容裁剪，动画两端不直接增删固定间距。
            self.vBoxLayout.addSpacing(16)
        else:
            self.separator.hide()
        self.vBoxLayout.addWidget(self.headerView)
        self.vBoxLayout.addWidget(self.view, 1)
        BaseStyles.fonts_changed.connect(self._refresh_header)
        if surface:
            self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
            ensure_material_observer(self, _refresh_session_surface)

    @Slot()
    def _refresh_header(self) -> None:
        # 宿主先更新所有 fontRole 字体，此处恢复分区标题的强调并使隐藏页重新度量。
        apply_label_role(self.headerLabel, FontRole.UI, color_key="TITLE_COLOR", bold=True)
        self.headerLabel.updateGeometry()
        self.headerLayout.invalidate()
        self.headerLayout.activate()
        self.updateGeometry()

class RemoteSessionHint(BodyLabel):
    """为有限会话提示预留最大换行高度，状态变化不推动参数区。"""

    def __init__(self, text: str, reserved_texts: tuple[str, ...]) -> None:
        super().__init__(None)
        self._reserved_texts = (text, *reserved_texts)
        self._minimum_row_height = 36
        self.setText(text)
        self.setWordWrap(True)
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)

    def refresh_height(self, minimum: int | None = None) -> None:
        if minimum is not None:
            self._minimum_row_height = minimum
        self.setFixedHeight(max(self._minimum_row_height, self.heightForWidth(self.width())))

    def heightForWidth(self, width: int) -> int:
        metrics = self.fontMetrics()
        return max(metrics.boundingRect(
            0, 0, max(1, width), 10000, Qt.TextFlag.TextWordWrap, text,
        ).height() for text in self._reserved_texts) + 8

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if event.size().width() != event.oldSize().width():
            self.refresh_height()


class RemoteChoiceEditor(QWidget):
    """宽度足够时展开全部选项，窄窗使用同一下拉框；配置始终只有一个来源。"""

    def __init__(
        self, combo: ComboBox, parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.combo = combo
        combo.setParent(self)
        self.pivot = SegmentedWidget(self)
        self.pivot.setAccessibleName(combo.accessibleName())
        for index in range(combo.count()):
            value = str(combo.itemData(index))
            self.pivot.addItem(value, combo.itemText(index))
        for item in self.pivot.items.values():
            item.setAccessibleName(item.text())
            set_function_tooltip(item, item.text())
            apply_focus_indicator(item, keyboard_only=True)
        # 两种显示共用同一尺寸，切换不让父布局观察到双份高度或短暂空布局。
        self._layout = QStackedLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.addWidget(self.pivot)
        self._layout.addWidget(combo)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.pivot.currentItemChanged.connect(self._select)
        combo.currentIndexChanged.connect(self.sync_selection)
        self.refresh_metrics()
        self.sync_selection()

    def _select(self, key: str) -> None:
        self.combo.setCurrentIndex(self.combo.findData(key))

    def sync_selection(self, _index: int = -1) -> None:
        """程序加载和预设联动只更新投影，不重复触发配置保存。"""
        with QSignalBlocker(self.pivot):
            self.pivot.setCurrentItem(str(self.combo.currentData()))

    def refresh_metrics(self) -> None:
        """覆盖原生选项的固定像素字体，并按当前字号重新决定展开或下拉。"""
        font = BaseStyles.font_for_role(FontRole.UI)
        for item in self.pivot.items.values():
            apply_font_role(item)
            # 原生分段底板和指示线负责选中态。固定内边距，避免切换预设或键盘焦点时重排。
            set_fluent_font_rule(item, (
                "SegmentedItem[isSelected=true], SegmentedItem[isSelected=false] {"
                f" {font_qss(font)} margin: 0; padding: 4px 14px; border: 2px solid transparent; }}"
                'SegmentedItem[adblabKeyboardFocus="true"]:focus {'
                f" border-color: {BaseStyles.color('BORDER_FOCUS')}; }}"
                f"SegmentedItem:disabled {{ color: {BaseStyles.color('TEXT_DISABLED')}; }}"
            ))
            item.setMinimumHeight(max(
                36,
                self.combo.minimumHeight(), item.fontMetrics().height() + 11,
            ))
        # 预设按文本所需宽度组成一组，表单的剩余空间留给下方参数。
        self.pivot.hBoxLayout.invalidate()
        self.setMaximumWidth(max(self.combo.minimumWidth(), self.pivot.sizeHint().width()))
        self.setMinimumWidth(self.combo.minimumWidth())
        self._update_mode()
        self.updateGeometry()

    def _update_mode(self) -> None:
        expanded = self.width() >= self.pivot.minimumSizeHint().width()
        visible = self.pivot if expanded else self.combo
        if self._layout.currentWidget() is not visible:
            focused = QApplication.focusWidget()
            carry_focus = focused is not None and self.isAncestorOf(focused)
            self._layout.setCurrentWidget(visible)
            if carry_focus:
                target = self.combo
                if expanded:
                    target = self.pivot.currentItem() or next(
                        iter(self.pivot.items.values()), self.combo,
                    )
                target.setFocus(Qt.FocusReason.OtherFocusReason)
        # 显隐发生在 resizeEvent 内，需把尺寸失效同步传到外层字段；只更新自身会让
        # 同一网格的兄弟字段保留旧尺寸，窄窗放大时甚至缓存为零高度。
        self.updateGeometry()
        if (parent := self.parentWidget()) is not None:
            parent.updateGeometry()

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._update_mode()

    def minimumSizeHint(self) -> QSize:
        return QSize(self.combo.minimumWidth(), self.combo.sizeHint().height())
