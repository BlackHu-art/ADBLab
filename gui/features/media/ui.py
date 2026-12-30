"""使用官方 Fluent 图片翻页、命令栏和圆点分页构建截图页面。"""

from PySide6.QtCore import QAbstractAnimation, QRect, QSize, Qt
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    Action,
    BodyLabel,
    FluentIcon,
    InfoBadge,
    InfoLevel,
)

from gui.i18n import tr
from gui.styles import BaseStyles
from gui.styles.fluent import apply_focus_indicator, apply_label_role
from gui.styles.tokens import WORKSPACE_INSET
from gui.styles.typography import FontRole
from gui.widgets.collapsible_tools import ContentReveal
from gui.widgets.material_card import MaterialCard as CardWidget

from .command_bar import ScreenshotCommandBar
from .widgets import (
    ScreenshotDetailsBar,
    ScreenshotFlipView,
    ScreenshotPipsPager,
)


class ScreenshotViewerUI:
    """管理页内展示与命令入口；图片状态、文件操作和生命周期由页面统一协调。"""

    def __init__(self, frame):
        self._frame = frame

    def _init_page(self):
        self._frame.setObjectName("screenshotPage")
        self._frame.setFont(BaseStyles.font_for_role(FontRole.UI))
        self._frame.setMinimumSize(0, 0)
        self._frame.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

    def prepare_for_workspace(self) -> None:
        """嵌入时归还整组标题占用的空间，由主导航标识当前功能。"""

        self._frame.header_card.hide()
        layout = self._frame.layout()
        if layout is not None:
            layout.setContentsMargins(WORKSPACE_INSET, 8, WORKSPACE_INSET, 8)

    def _init_shortcuts(self):
        frame = self._frame
        for key, callback in (
            ("Esc", frame.back_requested.emit),
            ("Ctrl+O", frame._add_images),
            ("Ctrl+R", frame._rotate_image),
            ("Ctrl+C", frame.copy_to_clipboard),
            ("Ctrl+=", frame.zoom_in),
            ("Ctrl++", frame.zoom_in),
            ("Ctrl+-", frame.zoom_out),
            ("Ctrl+0", frame._reset_zoom),
            ("Ctrl+1", frame._actual_size),
            ("Alt+Left", frame.navigate_prev),
            ("Alt+Right", frame.navigate_next),
        ):
            QShortcut(QKeySequence(key), frame, callback)

    def _apply_theme(self, _value=None):
        """同步项目字体和可访问性，保留 Fluent 控件自身的主题及溢出菜单绘制。"""

        frame = self._frame
        ui_font = BaseStyles.font_for_role(FontRole.UI)
        small_font = BaseStyles.font_for_role(FontRole.UI_SMALL)
        frame.setFont(ui_font)
        frame.dialog_title.setFont(BaseStyles.font_for_role(FontRole.TITLE))
        frame.dialog_subtitle.setFont(ui_font)
        frame.status_badge.setFont(ui_font)
        count = len(frame._image_paths)
        frame.status_badge.setText(
            tr("{value0} images").format(value0=count) if count else tr("Empty")
        )
        frame.status_badge.setLevel(InfoLevel.SUCCESS if count else InfoLevel.INFOAMTION)
        frame._empty_label.setFont(ui_font)
        frame._path_label.setFont(BaseStyles.font_for_role(FontRole.MONO))
        for label in (frame._info_label, frame._nav_label, frame._zoom_label):
            label.setFont(small_font)
        bar = frame._command_bar
        bar.setFont(ui_font)
        for action, icon in frame._command_icons:
            action.setIcon(icon.icon())
        for button in (*bar.commandButtons, bar.moreButton):
            button.setFont(ui_font)
            if button is not bar.moreButton:
                button.setAccessibleName(button.action().text())
                button.setAccessibleDescription(button.action().toolTip())
            apply_focus_indicator(button, selector="QToolButton")
        bar.apply_metrics()
        apply_focus_indicator(frame._view, selector="QListWidget", keyboard_only=True)
        apply_focus_indicator(frame._pager, selector="QListWidget", keyboard_only=True)
        # 原生圆点固定高只包含内容；键盘焦点的预留边框不能裁掉分页圆点。
        frame._pager.ensurePolished()
        frame._pager.setFixedHeight(
            frame._pager.gridSize().height() + 2 * frame._pager.frameWidth()
        )
        self._refresh_metadata()

    def _init_ui(self):
        frame = self._frame
        root = QVBoxLayout(frame)
        root.setContentsMargins(10, 8, 10, 10)
        root.setSpacing(8)
        frame.header_card = CardWidget(frame)
        frame.header_card.setObjectName("dialogHeaderCard")
        frame.header_card.setBorderRadius(BaseStyles.RADIUS_LG)
        header = QVBoxLayout(frame.header_card)
        header.setContentsMargins(12, 8, 12, 8)
        header.setSpacing(2)
        title_row = QHBoxLayout()
        frame.dialog_title = apply_label_role(
            BodyLabel(tr("Screenshot Viewer")), FontRole.TITLE, color_key="TITLE_COLOR"
        )
        frame.dialog_title.setObjectName("dialogTitle")
        frame.status_badge = InfoBadge.info(tr("Empty"), frame.header_card)
        frame.status_badge.setToolTip(tr("Number of loaded screenshots"))
        frame.status_badge.setProperty("fontRole", FontRole.UI.value)
        title_row.addWidget(frame.dialog_title)
        title_row.addStretch(1)
        title_row.addWidget(frame.status_badge)
        header.addLayout(title_row)
        frame.dialog_subtitle = apply_label_role(
            BodyLabel(tr("Inspect captured device screenshots")),
            FontRole.UI,
            color_key="TEXT_SECONDARY",
        )
        frame.dialog_subtitle.setObjectName("dialogSubtitle")
        frame.dialog_subtitle.setWordWrap(True)
        header.addWidget(frame.dialog_subtitle)
        root.addWidget(frame.header_card)

        frame._canvas_frame = QFrame(frame)
        frame._canvas_frame.setObjectName("canvasFrame")
        frame._canvas_frame.installEventFilter(frame)
        canvas = QVBoxLayout(frame._canvas_frame)
        canvas.setContentsMargins(0, 0, 0, 0)
        frame._image_stack = QStackedWidget(frame._canvas_frame)
        frame._image_stack.setMinimumHeight(160)
        frame._empty_label = apply_label_role(
            BodyLabel(tr("No screenshot available")), FontRole.UI, color_key="TEXT_SECONDARY"
        )
        frame._empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        frame._empty_label.setWordWrap(True)
        frame._view = ScreenshotFlipView(frame)
        frame._view.setObjectName("imageView")
        frame._view.setAccessibleName(tr("Screenshot Viewer"))
        frame._view.currentIndexChanged.connect(frame._navigate_to)
        frame._view.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        frame._view.customContextMenuRequested.connect(frame._on_context_menu)
        frame._image_stack.addWidget(frame._empty_label)
        frame._image_stack.addWidget(frame._view)
        canvas.addWidget(frame._image_stack)
        body = QHBoxLayout()
        body.setSpacing(10)
        body.addWidget(frame._canvas_frame, 1)
        body.addWidget(self._build_command_bar())
        root.addLayout(body, 1)

        frame._pager_bar = QWidget(frame._canvas_frame)
        frame._pager_bar.setObjectName("screenshotPagerOverlay")
        pager_row = QHBoxLayout(frame._pager_bar)
        pager_row.setContentsMargins(6, 4, 8, 4)
        pager_row.setSpacing(6)
        frame._pager = ScreenshotPipsPager(frame)
        frame._pager.setAccessibleName(tr("Choose screenshot"))
        frame._pager.currentIndexChanged.connect(frame._navigate_to)
        pager_row.addWidget(frame._pager)
        frame._nav_label = apply_label_role(
            BodyLabel("0 / 0"), FontRole.UI_SMALL, color_key="TEXT_SECONDARY"
        )
        frame._nav_label.setObjectName("navLabel")
        frame._nav_label.setToolTip(tr("Current screenshot index"))
        pager_row.addWidget(frame._nav_label)
        self._build_details()

    def _build_command_bar(self) -> ScreenshotCommandBar:
        """按钮和窄屏更多菜单共享同一 Action，确保禁用、确认和图标状态一致。"""

        frame = self._frame
        bar = ScreenshotCommandBar(frame)
        frame._command_bar = bar
        bar.setObjectName("screenshotCommandBar")
        bar.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        bar.setButtonTight(True)
        bar.setIconSize(QSize(18, 18))
        frame._command_icons = []
        specifications = (
            ("add", FluentIcon.ADD, "Add images", "Add local images (Ctrl+O)", frame._add_images),
            ("rotate", FluentIcon.ROTATE, "Rotate", "Rotate preview clockwise (Ctrl+R)",
             frame._rotate_image),
            ("zoom_in", FluentIcon.ZOOM_IN, "Zoom in", "Zoom in (Ctrl+=)", frame.zoom_in),
            ("zoom_out", FluentIcon.ZOOM_OUT, "Zoom out", "Zoom out (Ctrl+-)", frame.zoom_out),
            ("fit", FluentIcon.FIT_PAGE, "Fit", "Fit to window (Ctrl+0)", frame._reset_zoom),
            ("actual", FluentIcon.FULL_SCREEN, "Actual size", "Actual size (Ctrl+1)",
             frame._actual_size),
            ("info", FluentIcon.INFO, "Info", "Show image details", frame._show_image_info),
            ("copy", FluentIcon.COPY, "Copy", "Copy image to clipboard (Ctrl+C)",
             frame.copy_to_clipboard),
            ("folder", FluentIcon.FOLDER, "Open folder", "Open file location",
             frame._open_file_location),
            ("delete_all", FluentIcon.DELETE, "Delete all", "Delete all loaded screenshots",
             frame._delete_all_files),
        )
        for name, icon, title, tooltip, callback in specifications:
            action = Action(icon.icon(), tr(title), frame)
            action.setObjectName(f"screenshot_{name}")
            action.setToolTip(tr(tooltip))
            action.setCheckable(name == "info")
            action.triggered.connect(callback)
            setattr(frame, f"_{name}_action", action)
            frame._command_icons.append((action, icon))
            if name == "delete_all":
                bar.addHiddenAction(action)
                continue
            button = bar.addAction(action)
            assert button is not None
            if name == "info":
                frame._info_button = button
            button.setToolTip(action.toolTip())
            button.setAccessibleName(action.text())
            button.setAccessibleDescription(action.toolTip())
            action.changed.connect(
                lambda action=action, button=button: self._sync_command_button(action, button)
            )
        bar.moreButton.setToolTip(tr("More image actions"))
        bar.moreButton.setAccessibleName(tr("More image actions"))
        frame._clear_results_action = Action(FluentIcon.BROOM.icon(), tr("清除截图结果"), frame)
        frame._clear_results_action.triggered.connect(frame.clear_results)
        frame._command_icons.append((frame._clear_results_action, FluentIcon.BROOM))
        bar.addHiddenAction(frame._clear_results_action)
        # 单张文件删除仅从当前图片的右键菜单进入。
        frame._delete_action = Action(FluentIcon.DELETE.icon(), tr("Delete"), frame)
        frame._delete_action.setToolTip(tr("Delete screenshot"))
        frame._delete_action.triggered.connect(frame._delete_file)
        frame._command_icons.append((frame._delete_action, FluentIcon.DELETE))
        return bar

    @staticmethod
    def _sync_command_button(action, button) -> None:
        """确认提示与禁用状态变化时，可访问描述跟随同一 Action 更新。"""

        button.setAccessibleName(action.text())
        button.setAccessibleDescription(action.toolTip())
        button.setToolTip(action.toolTip())

    def _build_details(self) -> ScreenshotDetailsBar:
        frame = self._frame
        frame._details_bar = ScreenshotDetailsBar(frame)
        frame._details_bar.setParent(frame._canvas_frame)
        frame._details_bar.setObjectName("screenshotDetails")
        layout = QVBoxLayout(frame._details_bar)
        layout.setContentsMargins(8, 5, 8, 5)
        layout.setSpacing(4)
        frame._path_label = apply_label_role(BodyLabel(), FontRole.MONO, color_key="TEXT_SECONDARY")
        frame._path_label.setObjectName("pathLabel")
        frame._path_label.setMinimumWidth(0)
        frame._path_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        frame._path_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        frame._path_label.setAccessibleName(tr("Screenshot file path"))
        frame._path_label.setProperty("screenshotFullFileName", "")
        frame._zoom_label = apply_label_role(
            BodyLabel(tr("Fit"), frame._canvas_frame), FontRole.UI_SMALL, color_key="TEXT_SECONDARY"
        )
        frame._zoom_label.setObjectName("zoomLabel")
        frame._zoom_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        frame._zoom_label.setAccessibleName(tr("Image zoom"))
        layout.addWidget(frame._path_label)
        frame._info_label = apply_label_role(
            BodyLabel(), FontRole.UI_SMALL, color_key="TEXT_SECONDARY"
        )
        frame._info_label.setObjectName("metaLabel")
        frame._info_label.setMinimumWidth(0)
        frame._info_label.setWordWrap(True)
        frame._info_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        frame._info_label.setAccessibleName(tr("Screenshot metadata"))
        frame._info_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        frame._info_reveal = ContentReveal(
            frame._info_label, frame._info_button, frame._details_bar,
        )
        frame._info_reveal.geometry_changed.connect(frame._schedule_metadata_reflow)
        layout.addWidget(frame._info_reveal)
        return frame._details_bar

    def _refresh_metadata(self) -> None:
        """将元数据与分页锚定到画布角落，不再占用图片外部的上下行。"""

        frame = self._frame
        area = frame._canvas_frame.contentsRect().adjusted(10, 10, -10, -10)
        available = max(1, area.width())
        has_image = bool(frame._image_paths and frame._display_pixmap is not None)
        frame._details_bar.setVisible(has_image)
        frame._zoom_label.setVisible(has_image)
        frame._pager_bar.setVisible(has_image)
        label = frame._path_label
        name = str(label.property("screenshotFullFileName") or "")
        width = max(0, available - 16)
        label.setText(label.fontMetrics().elidedText(name, Qt.TextElideMode.ElideMiddle, width))
        expanded = frame._info_action.isChecked()
        revealing = frame._info_reveal.animation.state() != QAbstractAnimation.State.Stopped
        details = frame._details_bar
        # 收起启动时仍用展开宽度；终帧隐藏信息后才恢复文件名宽度，避免横向闪缩。
        keep_width = expanded or revealing or frame._info_reveal.expanded
        details.setFixedWidth(available if keep_width else min(
            available, label.fontMetrics().horizontalAdvance(label.text()) + 18,
        ))
        details.layout().activate()
        if expanded != frame._info_reveal.expanded:
            frame._info_reveal.set_expanded(expanded)
        details.setFixedHeight(max(
            details.sizeHint().height(), details.heightForWidth(details.width()),
        ))
        details.move(area.topLeft())
        frame._zoom_label.adjustSize()
        frame._zoom_label.move(
            area.right() - frame._zoom_label.width() + 1,
            area.bottom() - frame._zoom_label.height() + 1,
        )
        pager_space = max(1, available - frame._zoom_label.width() - 12)
        # 窄画布先减少可见圆点，保留当前计数和前后翻页按钮。
        frame._pager.setVisibleNumber(min(
            len(frame._image_paths), 7,
            max(1, (pager_space - frame._nav_label.sizeHint().width() - 90) // 24),
        ))
        frame._pager_bar.adjustSize()
        if frame._pager.isVisibleTo(frame._pager_bar) and frame._pager_bar.width() > pager_space:
            frame._pager.hide()
            frame._pager_bar.adjustSize()
        elif len(frame._image_paths) > 1 and frame._pager.sizeHint().width() + 20 <= (
            pager_space - frame._nav_label.sizeHint().width()
        ):
            frame._pager.show()
            frame._pager_bar.adjustSize()
        frame._pager_bar.move(area.left(), area.bottom() - frame._pager_bar.height() + 1)
        self._avoid_caption_overlap(has_image, keep_width)
        for overlay in (details, frame._pager_bar, frame._zoom_label):
            overlay.raise_()

    def _avoid_caption_overlap(self, has_image: bool, expanded: bool) -> None:
        """按完整画布预测适应模式下的占位，不让已经缩小的图片反过来取消留白。"""
        frame = self._frame
        canvas = frame._canvas_frame
        pixmap = frame._display_pixmap
        top = bottom = 0
        if has_image and pixmap is not None and not pixmap.isNull():
            bounds = canvas.rect().adjusted(8, 8, -8, -8)
            factor = min(1.0, bounds.width() / pixmap.width(), bounds.height() / pixmap.height())
            target = QRect(0, 0, round(pixmap.width() * factor), round(pixmap.height() * factor))
            target.moveCenter(bounds.center())
            label = frame._path_label
            caption = QRect(10, 10, label.fontMetrics().horizontalAdvance(label.text()) + 18,
                            label.sizeHint().height() + 10)
            if target.intersects(caption):
                top = caption.bottom() + 1
            for item in (frame._pager_bar, frame._zoom_label):
                if target.intersects(item.geometry()):
                    bottom = max(bottom, canvas.height() - item.y())
        # 在很矮的窗口和手动放大时保持原平移区域，由局部底色保证标签可读。
        cramped = canvas.height() < 160 + top + bottom
        if cramped:
            top = bottom = 0
        canvas.layout().setContentsMargins(0, top, 0, bottom)
        for overlay in (frame._details_bar, frame._pager_bar, frame._zoom_label):
            opaque = (cramped or not frame._fit_to_window
                      or (expanded and overlay is frame._details_bar))
            color = BaseStyles.color("CONTENT_BG") if opaque else "transparent"
            padding = "padding: 5px 8px;" if overlay is frame._zoom_label else ""
            style = (f"#{overlay.objectName()} {{ background: {color}; border: none; "
                     f"border-radius: 6px; {padding} }}")
            if overlay.styleSheet() != style:
                overlay.setStyleSheet(style)

    def _schedule_metadata_reflow(self) -> None:
        """合并尺寸回调；页面释放后不再启动刷新计时器。"""

        if not self._frame._disposed:
            self._frame._metadata_reflow_timer.start(0)
