"""提供 Logcat 功能页的表单构建、主题应用与响应式重排。"""

import weakref

from PySide6.QtCore import QEvent, QMimeData, QRect, QSize, Qt, QTimer
from PySide6.QtGui import QAccessible, QColor, QFont, QFontMetrics, QPainter, QTextCursor
from PySide6.QtWidgets import (
    QGridLayout,
    QHBoxLayout,
    QLayout,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    Action,
    BodyLabel,
    CaptionLabel,
    ComboBox,
    FluentIcon,
    InfoBadge,
    LineEdit,
    PlainTextEdit,
    ProgressRing,
    ScrollBarHandleDisplayMode,
    TransparentPushButton,
    themeColor,
)

from gui.i18n import tr
from gui.styles import BaseStyles
from gui.styles.combo_menu import configure_combo_menu
from gui.styles.fluent import apply_focus_indicator, apply_label_role, use_smooth_scroll
from gui.styles.icon_loader import cached_fluent_icon
from gui.styles.typography import FontRole
from gui.widgets.material_card import MaterialCard as CardWidget

from .controls import LogcatCommandBar
from .highlighter import LogcatHighlighter
from .material import LogcatMaterial
from .search import LogcatSearch
from .window import LogWindow
from .worker import LEVEL_LABELS


class _LogcatOutput(PlainTextEdit):
    """尺寸和字体重排可能压缩滚动范围，但不能替用户恢复日志跟随。"""

    def __init__(self, frame):
        self._frame_ref = weakref.ref(frame)
        self.windowed: LogWindow | None = None
        self._full_text_pending = False
        self.levels = ""
        super().__init__(frame)
        self.verticalScrollBar().valueChanged.connect(self._ensure_viewport)

    def clear(self) -> None:
        self.drop_window()
        self.levels = ""
        super().clear()

    def drop_window(self) -> None:
        if self.windowed is not None:
            self.windowed.store.sync_display(0, 0, 0, 0)
            self.windowed = None

    def _ensure_viewport(self) -> None:
        if (frame := self._frame_ref()) is not None and not frame._updating_output:
            self.ensure_rows()

    def ensure_rows(self, row: int | None = None) -> None:
        frame = self._frame_ref()
        if self.windowed is not None and frame is not None and not frame._closing:
            self.windowed.ensure(self, frame, row)

    def _restore_accessible_document(self) -> None:
        self._full_text_pending = False
        frame = self._frame_ref()
        if self.windowed is not None and frame is not None and QAccessible.isActive():
            frame._stream_controller._rebuild(force=True)

    def toPlainText(self) -> str:
        if self.windowed is not None:
            return self.windowed.text()
        return super().toPlainText()

    def createMimeDataFromSelection(self) -> QMimeData:
        if self.windowed is None:
            return super().createMimeDataFromSelection()
        # 使用 Qt 自身分配的剪贴板对象，避免平台剪贴板在 Python 退出后再析构绑定对象。
        data = super().createMimeDataFromSelection()
        data.text()  # 先兑现 Qt 延迟生成的选区，否则下次读取会覆盖完整原文。
        data.clear()
        data.setText(self.windowed.selection(self.textCursor()))
        return data

    def appendPlainText(self, text: str) -> None:
        """一次编辑提交分隔符和正文，不让 Qt 在中途滚到文档尾部并重复排版。"""
        document = self.document()
        cursor = QTextCursor(document)
        cursor.movePosition(QTextCursor.MoveOperation.End)
        # Qt 会把恰好停在末尾的选区随插入点扩展。固定两端和方向，避免复制时夹带新日志。
        selection = self.textCursor()
        tail = (selection.anchor(), selection.position()) if (
            selection.hasSelection() and selection.selectionEnd() == cursor.position()
        ) else None
        cached = []
        frame = self._frame_ref()
        following = frame is not None and frame.follow_action.isChecked()
        cursor.beginEditBlock()
        try:
            if following and self.windowed is not None:
                self.windowed.trim_before_append(selection)
            if not document.isEmpty():
                cursor.insertBlock()
            cursor.insertText(text)
            # iOS 首片预算只有 16 KiB，行边界通常会让实文略低于这一值。
            threshold = 8 * 1024 if frame is not None and frame.ios_udid is not None else 16 * 1024
            if (len(text) >= threshold and frame is not None and following
                    and self.lineWrapMode() == self.LineWrapMode.NoWrap and self.isVisible()):
                cached = frame.highlighter.prepare_tail(self)
        finally:
            cursor.endEditBlock()
            # 编辑提交可删除旧段落。只短暂保存块号，避免保留失效的 QTextLayout。
            for row in cached:
                block = document.findBlockByNumber(row)
                if block.isValid():
                    block.layout().setCacheEnabled(False)
        if tail is not None and max(tail) < document.characterCount():
            selection.setPosition(tail[0])
            selection.setPosition(tail[1], QTextCursor.MoveMode.KeepAnchor)
            self.setTextCursor(selection)

    def event(self, event):
        frame = self._frame_ref()
        if frame is None or event.type() not in (QEvent.Type.Resize, QEvent.Type.FontChange):
            return super().event(event)
        was_updating = frame._updating_output
        frame._updating_output = True
        try:
            return super().event(event)
        finally:
            frame._updating_output = was_updating

    def paintEvent(self, event) -> None:
        if self.windowed is not None and not self._full_text_pending and QAccessible.isActive():
            # 运行中启用屏幕阅读器时，等本次绘制返回后按原阅读位置恢复完整的无障碍文本。
            self._full_text_pending = True
            QTimer.singleShot(0, self, self._restore_accessible_document)
        self.ensure_rows()
        if not self.document().isEmpty() or not self.placeholderText():
            if (highlighter := getattr(self._frame_ref(), "highlighter", None)) is not None:
                highlighter.format_visible(self)
            super().paintEvent(event)
            return
        # 提示只画在视口上，不占用文档行或创建浮动控件；主题和字号每次取当前设置。
        painter = QPainter(self.viewport())
        title, _, detail = self.placeholderText().partition("\n")
        font = BaseStyles.font_for_role(FontRole.UI_SMALL)
        title_font = QFont(BaseStyles.font_for_role(FontRole.UI))
        title_font.setWeight(QFont.Weight.DemiBold)
        metrics = QFontMetrics(font)
        title_metrics = QFontMetrics(title_font)
        bounds = self.viewport().rect().adjusted(24, 12, -24, -12)
        width = max(1, min(560, bounds.width()))
        text_bounds = QRect(0, 0, width, 10000)
        flags = Qt.AlignmentFlag.AlignHCenter | Qt.TextFlag.TextWordWrap
        title_height = title_metrics.boundingRect(text_bounds, flags, title).height()
        detail_height = metrics.boundingRect(text_bounds, flags, detail).height() if detail else 0
        icon_size = 24
        gap = 8
        total_height = icon_size + gap * 2 + title_height + detail_height
        left = bounds.center().x() - width // 2
        top = max(bounds.top(), bounds.center().y() - total_height // 2)
        color = BaseStyles.get_color("TEXT_SECONDARY")
        cached_fluent_icon(FluentIcon.DOCUMENT).render(
            painter, QRect(bounds.center().x() - icon_size // 2, top, icon_size, icon_size),
            fill=color.name(),
        )
        top += icon_size + gap
        painter.setFont(title_font)
        painter.setPen(BaseStyles.get_color("TEXT_PRIMARY"))
        painter.drawText(QRect(left, top, width, title_height), flags, title)
        painter.setFont(font)
        painter.setPen(color)
        painter.drawText(
            QRect(left, top + title_height + gap, width, detail_height), flags, detail,
        )
        painter.end()


class _LogcatStatusLabel(CaptionLabel):
    """顶部状态只占一行，省略仅影响绘制，悬停和辅助描述保留完整信息。"""

    def setText(self, text: str, compact_text: str | None = None) -> None:
        self._compact_text = text if compact_text is None else compact_text
        super().setText(text)
        self.setToolTip(text)
        self.setAccessibleDescription(text)
        self.update()

    def compactText(self) -> str:
        """显示摘要与完整诊断分开，避免在窄工具栏展示整段操作说明。"""
        return getattr(self, "_compact_text", self.text())

    def minimumSizeHint(self) -> QSize:
        return QSize(8, super().minimumSizeHint().height())

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setFont(self.font())
        painter.setPen(BaseStyles.get_color("TEXT_SECONDARY"))
        painter.drawText(
            self.contentsRect(), Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
            self.fontMetrics().elidedText(
                self.compactText().replace("\n", " "), Qt.TextElideMode.ElideRight,
                self.contentsRect().width(),
            ),
        )
        painter.end()


class LiveLogcatForm:
    """组合进 LiveLogcatPage 的表单控制器，通过 ``self._frame`` 访问页面。"""

    def __init__(self, frame):
        # 控制器由页面持有，反向使用弱引用，避免 Qt 包装对象进入 Python 引用环。
        self._frame_ref = weakref.ref(frame)
        self._reading_icon_signatures: dict[Action, tuple[str, bool, int | None]] = {}
        self._inline_search: bool | None = None
        self._full_package_width = 0
        self._wide_layout_minimum: int | None = None

    @property
    def _frame(self):
        frame = self._frame_ref()
        if frame is None:
            raise RuntimeError("LiveLogcatPage has been released")
        return frame

    def _init_ui(self):
        layout = QVBoxLayout(self._frame)
        layout.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
        layout.setSpacing(10)
        layout.setContentsMargins(8, 8, 8, 8)

        # 独立页保留标题，工作区经公开嵌入钩子隐藏这张卡片。
        self._frame.header_card = CardWidget()
        self._frame.header_card.setObjectName("dialogHeaderCard")
        self._frame.header_card.setBorderRadius(BaseStyles.RADIUS_LG)
        hl = QVBoxLayout(self._frame.header_card)
        hl.setContentsMargins(12, 8, 12, 8)
        hl.setSpacing(2)
        title_row = QHBoxLayout()
        title_row.setSpacing(8)
        self._frame.dialog_title = apply_label_role(
            BodyLabel(tr("实时日志")), FontRole.TITLE, color_key="TITLE_COLOR"
        )
        self._frame.dialog_title.setObjectName("dialogTitle")
        self._frame.status_badge = InfoBadge.info(tr("未连接设备"), self._frame.header_card)
        self._frame.status_badge.setProperty("fontRole", FontRole.UI.value)
        self._frame.status_badge.setFont(BaseStyles.font_for_role(FontRole.UI))
        self._frame.status_badge.setToolTip(tr("当前日志会话设备的连接状态"))
        title_row.addWidget(self._frame.dialog_title)
        title_row.addStretch(1)
        title_row.addWidget(self._frame.status_badge)
        ios = self._frame.ios_udid is not None
        self._frame.dialog_subtitle = apply_label_role(
            BodyLabel(
                tr("按进程和等级筛选设备日志")
                if ios else tr("读取当前设备日志，按应用和等级筛选")
            ),
            FontRole.UI,
            color_key="TEXT_SECONDARY",
        )
        self._frame.dialog_subtitle.setObjectName("dialogSubtitle")
        self._frame.dialog_subtitle.setWordWrap(True)
        hl.addLayout(title_row)
        hl.addWidget(self._frame.dialog_subtitle)
        layout.addWidget(self._frame.header_card)

        self._frame._controls = QWidget(self._frame)
        controls_layout = QVBoxLayout(self._frame._controls)
        controls_layout.setContentsMargins(0, 0, 0, 0)
        controls_layout.setSpacing(10)
        layout.addWidget(self._frame._controls)
        filters = QGridLayout()
        filters.setHorizontalSpacing(8)
        filters.setVerticalSpacing(8)
        self._frame._filters_layout = filters
        # 首次重排会切换标签可见性，控件必须已归属页面，避免被 Qt 短暂显示为顶层窗口。
        self._frame._level_label = apply_label_role(
            BodyLabel(tr("等级"), self._frame._controls), FontRole.UI,
        )
        self._frame.level_combo = ComboBox(self._frame._controls)
        configure_combo_menu(self._frame.level_combo)
        self._frame.level_combo.addItem(tr("全部等级"), userData=None)
        for code in ("DIWEF" if ios else "VDIWEF"):
            self._frame.level_combo.addItem(tr(LEVEL_LABELS[code]), userData=code)
        self._frame.level_combo.currentIndexChanged.connect(self._frame._rebuild)
        self._frame.level_combo.setMinimumWidth(120)
        self._frame._level_label.setBuddy(self._frame.level_combo)
        self._frame.level_combo.setAccessibleName(tr("最低日志等级"))
        self._frame.level_combo.setToolTip(tr("显示所选等级及更严重的日志"))
        self._frame._package_label = apply_label_role(
            BodyLabel(tr("进程") if ios else tr("应用"), self._frame._controls), FontRole.UI,
        )
        self._frame.pkg_input = LineEdit(self._frame._controls)
        self._frame.pkg_input.setPlaceholderText(
            tr("选择应用或输入进程名") if ios else tr("包名；留空显示全部日志")
        )
        self._frame._package_label.setBuddy(self._frame.pkg_input)
        self._frame.pkg_input.setAccessibleName(tr("进程名过滤") if ios else tr("应用包名过滤"))
        self._frame.pkg_input.setToolTip(
            tr("输入完整进程名后按 Enter；清空后按 Enter 查看全部进程")
            if ios else tr("输入包名后按 Enter 应用；清空后按 Enter 查看全部设备日志")
        )
        self._frame.pkg_input.returnPressed.connect(self._frame._submit_package_filter)
        self._frame.btn_get_pkg = TransparentPushButton(self._frame._controls)
        self._frame.btn_get_pkg.setAutoDefault(False)
        self._frame.btn_get_pkg.setDefault(False)
        self._frame.btn_get_pkg.setText(tr("当前应用"))
        self._frame.btn_get_pkg.setIcon(FluentIcon.APPLICATION)
        self._frame.btn_get_pkg.setToolTip(
            tr("获取 iOS 前台应用的进程名并筛选日志")
            if ios else tr("获取设备前台应用的包名，并应用到日志过滤")
        )
        self._frame.btn_get_pkg.setAccessibleName(tr("当前应用"))
        self._frame.btn_get_pkg.setMinimumWidth(120)
        self._frame.btn_get_pkg.clicked.connect(self._frame._fetch_current_pkg)
        self._frame.choose_app_action = None
        if ios:
            choose = Action(FluentIcon.ARROW_DOWN, tr("选择应用"), self._frame.pkg_input)
            choose.setToolTip(tr("选择应用"))
            self._frame.pkg_input.addAction(choose)
            self._frame.pkg_input.rightButtons[-1].setAccessibleName(tr("选择应用"))
            choose.triggered.connect(self._frame._stream_controller._fetch_ios_apps)
            self._frame.choose_app_action = choose
        # 编辑时只撤销旧查询，按 Enter 时才真正切换正在采集的过滤条件。
        self._frame.pkg_input.textEdited.connect(self._frame._invalidate_package_query)
        keyword = self._frame.keyword_input = LineEdit(self._frame._controls)
        keyword.setPlaceholderText(tr("查找关键词"))
        keyword.setAccessibleName(tr("查找关键词"))
        keyword.setToolTip(tr("Enter 下一处，Shift+Enter 上一处，Esc 清除查找"))
        keyword.setClearButtonEnabled(True)
        self._frame._filter_controls = (
            self._frame._level_label,
            self._frame.level_combo,
            self._frame._package_label,
            self._frame.pkg_input,
            self._frame.btn_get_pkg,
        )
        for column, control in enumerate(self._frame._filter_controls):
            filters.addWidget(control, 0, column)
        filters.setColumnStretch(3, 1)
        self._frame.pkg_input.setMinimumWidth(80)
        self._frame.pkg_input.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        controls_layout.addLayout(filters)

        self._frame.actions = QWidget(self._frame)
        btn_row = QHBoxLayout(self._frame.actions)
        btn_row.setContentsMargins(0, 0, 0, 0)
        btn_row.setSpacing(8)
        bar = self._frame._command_bar = LogcatCommandBar(self._frame.actions)
        bar.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        bar.setButtonTight(True)
        bar.setIconSize(QSize(16, 16))
        bar.moreButton.setToolTip(tr("更多"))
        bar.moreButton.setAccessibleName(tr("更多"))
        bar.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        # 任务中心仍可单独请求停止，工具栏只有一个随真实采集状态切换的入口。
        self._frame.start_action = Action(tr("开始"), self._frame)
        self._frame.stop_action = Action(tr("停止"), self._frame)
        self._frame.start_action.triggered.connect(self._frame._start)
        self._frame.stop_action.triggered.connect(self._frame._stop)
        self._frame._command_icons = []
        for name, icon, title, short_title, tooltip, callback in (
            ("start", FluentIcon.PLAY, "开始采集", "开始", "开始读取当前设备的日志，已有内容会清空",
             self._frame.toggle_capture),
            ("follow", FluentIcon.DOWN, "跟随最新", "跟随",
             "上翻时暂停跟随；点击后回到最新日志，采集始终继续",
             self._frame._stream_controller._toggle_follow),
            ("wrap", FluentIcon.ALIGNMENT, "自动换行", "换行",
             "开启后长日志自动换行；关闭后可横向滚动查看完整行",
             self._frame._toggle_wrap),
            ("export", FluentIcon.SAVE, "导出", "导出", "保存当前日志，查找时只保存命中行",
             self._frame._export),
            ("clear", FluentIcon.DELETE, "清空", "清空",
             "清空已缓冲和显示的日志，正在运行的采集继续",
             self._frame._clear),
        ):
            if name in ("follow", "export"):
                bar.addSeparator()
            action = Action(icon.icon(), tr(short_title), self._frame)
            action.setProperty("accessibleName", tr(title))
            action.setToolTip(tr(tooltip))
            action.setCheckable(name in ("follow", "wrap"))
            action.setChecked(name == "follow")
            action.triggered.connect(callback)
            if name == "start":
                self._frame.capture_action = action
            else:
                setattr(self._frame, f"{name}_action", action)
            setattr(self._frame, f"{name}_btn", bar.addAction(action))
            self._frame._command_icons.append((action, icon))
            if action.isCheckable():
                # 手动滚动也会改变跟随状态，不能只监听鼠标触发的 triggered。
                action.toggled.connect(self._frame._refresh_reading_icons)
        bar.addSeparator()
        self._frame.report_buttons = []
        for key, icon, label, title, hint in self._frame.reports.commands:
            action = Action(icon.icon(), tr(label), self._frame)
            action.setData(key)
            action.setProperty("accessibleName", tr(title))
            action.setToolTip(tr(hint))
            action.triggered.connect(self._frame.reports.request)
            if self._frame.ios_udid is None:
                self._frame._command_icons.append((action, icon))
            button = bar.addAction(action)
            assert button is not None
            button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
            self._frame.report_buttons.append(button)
        btn_row.addWidget(bar, 1)

        self._frame._status_group = QWidget(self._frame.actions)
        status_layout = QHBoxLayout(self._frame._status_group)
        status_layout.setContentsMargins(0, 0, 0, 0)
        status_layout.setSpacing(8)
        controls_layout.addWidget(self._frame.actions)
        self._frame.status_bar = apply_label_role(
            _LogcatStatusLabel(), FontRole.UI_SMALL,
            color_key="TEXT_SECONDARY"
        )
        self._frame.status_bar.setText(tr("点击开始采集，读取当前设备日志"), tr("待采集"))
        self._frame.status_bar.setAccessibleName(tr("日志采集状态"))
        self._frame.status_bar.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred,
        )
        status_layout.addWidget(self._frame.status_bar, 1)
        # 缓存占用是确定进度；批次刷新不启动动画，也不额外占用一行。
        ring = self._frame.cache_ring = ProgressRing(self._frame._status_group, useAni=False)
        ring.setFixedSize(28, 28)
        ring.setStrokeWidth(3)
        ring.setTextVisible(False)
        ring.setRange(0, self._frame.MAX_BUFFER)
        ring.setValue(0)
        ring.setAccessibleName(tr("日志缓存"))
        status_layout.addWidget(ring, 0, Qt.AlignmentFlag.AlignVCenter)
        btn_row.addWidget(self._frame._status_group)

        self._frame.output = use_smooth_scroll(_LogcatOutput(self._frame))
        # 长行保留横向阅读能力，底部滑块仅在鼠标靠近时显示，避免常驻占据视觉边界。
        self._frame.output.scrollDelegate.hScrollBar.setHandleDisplayMode(
            ScrollBarHandleDisplayMode.ON_HOVER,
        )
        self._frame.output.setReadOnly(True)
        self._frame.output.setLineWrapMode(PlainTextEdit.LineWrapMode.NoWrap)
        self._frame.output.setUndoRedoEnabled(False)
        self._frame.output.setAccessibleName(tr("设备日志输出"))
        self._frame.output.document().setDocumentMargin(0)
        self._frame.output.setViewportMargins(14, 0, 14, 14)
        self._frame.output.document().setMaximumBlockCount(self._frame.MAX_BUFFER)
        layout.addWidget(self._frame.output, 1)

        self._material = LogcatMaterial(self._frame, self._frame.output)
        self._frame.output.verticalScrollBar().valueChanged.connect(
            self._frame._stream_controller._on_output_scroll
        )
        self._frame.output.selectionChanged.connect(
            self._frame._stream_controller._on_output_selection
        )
        self._frame.output.horizontalScrollBar().valueChanged.connect(
            self._frame._stream_controller._on_output_selection
        )

        if ios:
            from .ios_worker import IOSLogWorker
            self._frame.highlighter = LogcatHighlighter(
                self._frame.output, parse_level=IOSLogWorker._parse_level,
            )
        else:
            self._frame.highlighter = LogcatHighlighter(self._frame.output)
        self._frame.search = LogcatSearch(self._frame)
        self._set_running_actions(False)
        self._frame._update_content_actions()

    @staticmethod
    def _filter_minimum_width(widget) -> int:
        return max(widget.minimumSize().width(), widget.minimumSizeHint().width())

    def _reflow_filters(self) -> None:
        if self._frame._reflowing_filters:
            return
        self._frame._reflowing_filters = True
        try:
            self._layout_filters()
        finally:
            self._frame._reflowing_filters = False

    def _layout_filters(self) -> None:
        layout = self._frame._filters_layout
        spacing = layout.horizontalSpacing()
        root_layout = self._frame.layout()
        root_margins = root_layout.contentsMargins() if root_layout is not None else None
        available_width = self._frame.contentsRect().width()
        if root_margins is not None:
            available_width -= root_margins.left() + root_margins.right()
        controls_margins = self._frame._controls.layout().contentsMargins()
        available_width -= controls_margins.left() + controls_margins.right()
        level = self._frame.level_combo
        preferred_level = max(120, max(
            level.fontMetrics().horizontalAdvance(level.itemText(index))
            for index in range(level.count())
        ) + 48)
        package_button = self._frame.btn_get_pkg
        keyword = self._frame.keyword_input
        full_package_width = self._full_package_width
        labels = (self._frame._level_label, self._frame._package_label)
        preferred_package = 120
        required = (preferred_level + full_package_width + preferred_package + spacing * 4
                    + sum(label.sizeHint().width() for label in labels))
        # 字号较大但仍能排成一行时，先把「当前应用」收成图标，保留两个输入框的有效宽度。
        search_width = 124 + keyword.fontMetrics().horizontalAdvance("88888/88888 关键词")
        icon_width = max(32, package_button.fontMetrics().height() + 16)
        full_width = required + search_width + spacing
        # 先收起当前应用文案，再让两栏收缩。保留计数、三个按钮和至少一个完整汉字。
        minimum_search = 124 + keyword.fontMetrics().horizontalAdvance("88888/88888 关")
        room = (available_width - required - spacing + full_package_width - icon_width
                + preferred_package - self._frame.pkg_input.minimumWidth())
        inline = room >= minimum_search
        compact = available_width < required
        icon_only = compact or (inline and available_width < full_width)
        for label in labels:
            label.setVisible(not compact)
        package_button.setText("" if icon_only else tr("当前应用"))
        package_button.setFixedWidth(icon_width if icon_only else full_package_width)
        level.setFixedWidth(
            min(preferred_level, max(120, int(available_width * .45)))
            if compact else preferred_level
        )
        # 预留计数和三个行内按钮，匹配次数变化时不挤动应用输入框。
        keyword.setMinimumWidth(min(room, search_width) if inline else 0)
        if inline != self._inline_search:
            self._inline_search = inline
            layout.removeWidget(keyword)
            layout.setColumnStretch(5, int(inline))
            if inline:
                layout.addWidget(keyword, 0, 5)
            else:
                layout.addWidget(keyword, 1, 0, 1, 5)
        command_width = self._reflow_action_buttons(available_width)
        self._wide_layout_minimum = (
            self._frame.width() - available_width + max(full_width, command_width)
        )
        # 先向上同步行高，再由宿主分配正文空间，保证首次绘制即采用最终行数。
        self._frame._controls.layout().activate()
        self._frame.layout().activate()
        self._frame.actions.layout().activate()

    def _measure_command_buttons(self) -> None:
        """仅在主题或字体变化时重新测量完整命令栏，拖动窗口不反复设置按钮样式。"""
        bar = self._frame._command_bar
        for button in self._frame.report_buttons:
            button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        for button in (*bar.commandButtons, bar.moreButton):
            button.setFont(bar.font())
            hint = button.sizeHint()
            button.setFixedSize(
                hint.width(), max(hint.height(), button.fontMetrics().height() + 16),
            )
            if button is not bar.moreButton:
                button.setAccessibleName(button.action().property("accessibleName"))
                button.setAccessibleDescription(button.action().toolTip())
            apply_focus_indicator(button, selector="QToolButton", keyboard_only=True)
        bar.setFixedHeight(max(button.height() for button in (*bar.commandButtons, bar.moreButton)))
        bar.updateGeometry()
        bar.full_command_width = bar.suitableWidth()

    def _reflow_action_buttons(self, available_width: int) -> int:
        """保留原生溢出菜单，返回状态区与完整命令栏都不再随宽度变化的断点。"""
        bar = self._frame._command_bar
        if hasattr(self._frame, "_status_group"):
            status = self._frame.status_bar
            # 预留约六个全宽字符，长错误仅省略绘制，按钮不足时使用原生菜单。
            preferred = status.fontMetrics().horizontalAdvance("\u3000" * 6) + 36
            status_width = min(preferred, max(100, available_width // 4))
            # 先收起报告文案，再让原生「更多」接管极窄宽度。切换采集状态不重排。
            spacing = self._frame.actions.layout().spacing()
            room = available_width - spacing
            style = (Qt.ToolButtonStyle.ToolButtonIconOnly if bar.full_command_width + 100 > room
                     else Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
            for button in self._frame.report_buttons:
                if button.toolButtonStyle() != style:
                    button.setToolButtonStyle(style)
                    button.setFixedWidth(button.sizeHint().width())
            status_width = min(status_width, max(100, room - bar.suitableWidth()))
            self._frame._status_group.setFixedWidth(status_width)
            bar.updateGeometry()
            return max(preferred * 4, bar.full_command_width + max(100, preferred) + spacing)
        return 0

    def _refresh_reading_icons(self) -> None:
        """仅在阅读状态或有效颜色变化时刷新动作图标，不触发布局及日志重排。"""
        accent = themeColor()
        self._sync_capture_button()
        for action, icon in self._frame._command_icons:
            if not action.isCheckable():
                continue
            checked = action.isChecked()
            signature = (BaseStyles.resolved_theme(), checked, accent.rgba() if checked else None)
            if self._reading_icon_signatures.get(action) == signature:
                continue
            source = cached_fluent_icon(icon)
            action.setIcon(source.icon(color=accent) if checked else source.icon())
            self._reading_icon_signatures[action] = signature

    def _apply_theme(self, _value=None):
        BS = BaseStyles
        self._frame.setWindowIcon(FluentIcon.SCROLL.icon())
        if hasattr(self._frame, "header_card"):
            self._frame.dialog_title.setFont(BS.font_for_role(FontRole.TITLE))
            self._frame.dialog_subtitle.setFont(BS.font_for_role(FontRole.UI))
            # 徽标文案/级别由 _sync_device_actions 唯一维护；主题回调只改字体，
            # 避免离线状态在切主题后被改写成另一套措辞和级别。
            self._frame.status_badge.setFont(BS.font_for_role(FontRole.UI))
        ui_font = BS.font_for_role(FontRole.UI)
        mono_font = BS.font_for_role(FontRole.MONO)
        log_font = BS.font_for_role(FontRole.LOG)
        self._frame.setFont(ui_font)
        # qfluentwidgets ComboBox/LineEdit 默认像素字号，这里显式覆盖为点位角色字体。
        self._frame.level_combo.setFont(ui_font)
        self._frame.pkg_input.setFont(mono_font)
        self._frame.keyword_input.setFont(ui_font)
        for widget in (self._frame.level_combo, self._frame.pkg_input, self._frame.keyword_input):
            widget.setMaximumHeight(16777215)
            widget.setMinimumHeight(widget.fontMetrics().height() + 16)
        for label in (self._frame._level_label, self._frame._package_label):
            label.setFont(ui_font)
        self._frame.status_bar.setFont(BS.font_for_role(FontRole.UI_SMALL))
        self._frame.cache_ring.update()
        self._frame._command_bar.setFont(ui_font)
        for action, icon in self._frame._command_icons:
            if not action.isCheckable():
                action.setIcon(icon.icon())
        self._refresh_reading_icons()
        self._frame.reports.refresh()
        self._frame.btn_get_pkg.setIcon(FluentIcon.APPLICATION.icon())
        self._frame.output.setFont(log_font)
        self._frame.output.document().setDefaultFont(log_font)
        self._material.refresh(force=True)
        self._frame.output.setMinimumHeight(
            max(180, self._frame.output.fontMetrics().lineSpacing() * 6 + 26)
        )
        # 状态信息直接使用 qfluentwidgets CaptionLabel，并同步语义字体。
        self._apply_action_button_styles()
        self._frame.level_combo.setMinimumWidth(120)
        self._frame.level_combo.setMinimumWidth(
            max(120, self._frame.level_combo.sizeHint().width())
        )
        self._frame.btn_get_pkg.setText(tr("当前应用"))
        self._frame.btn_get_pkg.setMinimumWidth(0)
        self._frame.btn_get_pkg.setMaximumWidth(16777215)
        self._full_package_width = self._frame.btn_get_pkg.sizeHint().width()
        self._measure_command_buttons()
        self._reflow_filters()

        # Logcat 等级颜色跟随当前主题更新。
        debug_color = BS.color("TEXT_SECONDARY" if BS.resolved_theme() == "Light" else "LOG_DEBUG")
        hl_colors = {
            "V": debug_color,
            "D": debug_color,
            "I": BS.color("LOG_INFO"),
            "W": BS.color("LOG_WARNING"),
            "E": QColor(BS.color("LOG_ERROR")).darker(110).name()
            if BS.resolved_theme() == "Light" else BS.color("LOG_ERROR"),
            "F": BS.color("LOG_CRITICAL"),
            "A": BS.color("LOG_CRITICAL"),
            "S": BS.color("TEXT_SECONDARY"),
            "U": BS.color("TEXT_PRIMARY"),
        }
        self._frame.highlighter.set_theme(hl_colors)
        self._frame.search.apply_theme()
        self._frame.updateGeometry()

    def _apply_action_button_styles(self) -> None:
        """保留 Fluent 原生状态绘制，并使动作高度随真实字号增长。"""
        button = self._frame.btn_get_pkg
        button.setFont(BaseStyles.font_for_role(FontRole.UI))
        button.setIconSize(QSize(16, 16))
        button.setMaximumHeight(16777215)
        button.setMinimumHeight(button.fontMetrics().height() + 16)
        apply_focus_indicator(button, selector="QPushButton", keyboard_only=True)

    def resizeEvent(self, event):
        old, new = event.oldSize().width(), event.size().width()
        # 跨断点必须在首帧前同步换行。宽窗内只有输入框伸缩，交给网格分配。
        threshold = self._wide_layout_minimum
        if old == new or (threshold is not None and min(old, new) >= threshold):
            return
        self._reflow_filters()

    def _sync_capture_button(self) -> None:
        """按钮图标、悬停提示和窄窗菜单同时跟随采集任务，不从点击次数推断状态。"""
        page = self._frame
        action = page.capture_action
        running = page.stop_action.isEnabled() or page._logcat_stopping
        if running:
            if page._can_retry_stop():
                title = text = tr("重试停止")
                hint = tr("日志任务清理失败，请重试停止操作")
            elif page._logcat_stopping:
                title = text = tr("停止中")
                hint = tr("正在停止采集…")
            else:
                title, text = tr("停止采集"), tr("停止")
                hint = tr("停止当前日志采集，保留页面与已显示的日志")
            action.setIcon(cached_fluent_icon(FluentIcon.PAUSE).icon(color=themeColor()))
            action.setText(text)
        else:
            title = tr("开始采集")
            hint = tr("开始读取当前设备的日志，已有内容会清空")
            action.setIcon(FluentIcon.PLAY.icon())
            action.setText(tr("开始"))
        target = page.stop_action if running else page.start_action
        action.setEnabled(target.isEnabled())
        action.setToolTip(hint)
        action.setProperty("accessibleName", title)
        page.start_btn.setAccessibleName(title)
        page.start_btn.setAccessibleDescription(hint)

    def _set_running_actions(self, running: bool, *, stopping: bool = False) -> None:
        """统一维护日志采集按钮状态，避免异步路径出现状态分叉。"""

        self._frame._logcat_stopping = stopping
        has_device = self._frame._can_operate_device()
        self._frame.start_action.setEnabled(
            has_device and not running and not stopping and self._frame.worker is None
        )
        can_stop = running and (not stopping or self._frame._can_retry_stop())
        self._frame.stop_action.setEnabled(can_stop)
        self._sync_capture_button()
        self._frame.reports.refresh()
        can_query = has_device and not stopping and self._frame._pkg_worker is None
        self._frame.btn_get_pkg.setEnabled(can_query)
        if self._frame.choose_app_action is not None:
            self._frame.choose_app_action.setEnabled(can_query)
        self._apply_action_button_styles()
