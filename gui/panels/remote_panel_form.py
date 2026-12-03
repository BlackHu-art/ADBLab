"""提供 Remote 面板的表单构建与 scrcpy 设置持久化。"""

import os
import re
from datetime import datetime
from typing import cast

from PySide6.QtCore import QEvent, QObject, QSignalBlocker, Qt, Slot
from PySide6.QtWidgets import (
    QApplication,
    QBoxLayout,
    QHBoxLayout,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
    QWidgetItem,
)
from qfluentwidgets import (
    BodyLabel,
    InfoBadge,
    TransparentPushButton,
)
from shiboken6 import delete

from core.settings_manager import SCRCPY_SETTING_DEFAULTS, AppSettings
from gui.feedback import report_feedback
from gui.i18n import tr
from gui.panels.remote_panel_controls import (
    RemoteChoiceEditor,
    RemoteDisclosureButton,
    RemoteOptionButton,
    RemoteSection,
    RemoteSessionHint,
)
from gui.panels.remote_panel_dock import RemotePanelDock
from gui.styles import BaseStyles, FontRole
from gui.styles.fluent import (
    apply_focus_indicator,
    apply_font_role,
    apply_label_role,
    set_fluent_font_rule,
    set_function_tooltip,
)
from gui.styles.icon_loader import ResourceIcon, get_fluent_icon
from gui.widgets.category_stack import AdaptiveCategoryStack
from gui.widgets.collapsible_tools import ContentReveal
from gui.widgets.remote_devices import RemoteDevicesWidget
from gui.widgets.remote_parameter_dial import RemoteParameterDial
from gui.widgets.responsive_layout import (
    RESPONSIVE_SIZE_HINT_MINIMUM_PROPERTY,
    GridMode,
    WidthPolicy,
)


class RemotePanelForm(QObject):
    """随表单根控件销毁的控制器，通过 ``self._frame`` 访问 Remote 面板。"""

    def __init__(self, frame):
        super().__init__()
        self._frame = frame

    def build_ui(self, *, parent: QWidget | None = None) -> QWidget:
        """构建表单；根控件失败时仍由外部所有者释放，正常挂载后归属宿主。"""
        w = QWidget(parent, Qt.WindowType.Window)
        # RemotePanel 是隐藏的协调对象，可能晚于可见表单释放；全局样式信号必须
        # 归属实际视图，Qt 才能在根控件销毁时断连，避免访问已释放的设备与徽标。
        self.setParent(w)
        self._root = w
        lo = QVBoxLayout(w)
        lo.setSpacing(20)
        lo.setContentsMargins(0, 0, 0, 0)
        lo.setAlignment(Qt.AlignmentFlag.AlignTop)
        self._frame._remote_section_groups = []
        self._toggle_buttons = []
        self._focus_order_ready = False
        self._build_header(lo)
        self._frame._feedback_received.connect(self._show_feedback)
        session = self._build_session()
        mirroring = self._frame._build_mirroring()
        self._frame._dock_controller = RemotePanelDock(self._frame, w)
        self._frame._remote_section_groups.append(mirroring)
        self._frame.category_stack = AdaptiveCategoryStack("remote", w)
        self._frame.category_stack.setObjectName("remoteCategoryStack")
        # QStackedLayout 不实际缩进页面，但其默认边距会被响应式测量重复计入。
        category_layout = self._frame.category_stack.stack.layout()
        assert category_layout is not None
        category_layout.setContentsMargins(0, 0, 0, 0)
        workspace = QWidget(w)
        workspace.setObjectName("remoteWorkspace")
        workspace_layout = QVBoxLayout(workspace)
        workspace_layout.setContentsMargins(0, 0, 0, 0)
        workspace_layout.setSpacing(16)
        workspace_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        workspace_layout.addWidget(session, 0, Qt.AlignmentFlag.AlignTop)
        self._frame._remote_workspace_binding = self._frame._add_responsive_row(
            workspace_layout, mirroring,
            spacing=24, adaptive_spacing=False, wide_columns=1, medium_columns=1,
            compact_columns=1,
            # 当前页的不可缩字段决定横向滚动下限，折叠及切换分类后重新度量。
            policies=(WidthPolicy.NATURAL,),
        )
        workspace_row = self._frame._responsive_row_owners[-1][0]
        self._frame._android_settings_row = workspace_row
        workspace_row.setObjectName("remoteWorkspaceRow")
        workspace_row.setProperty("responsiveLiveHeight", True)
        self._frame.category_stack.add_category("mirroring", tr("远程控制"), (workspace,))
        self._frame.category_stack.set_navigation_visible(False)
        self._frame.category_stack.add_alias("control", "mirroring")
        self._frame.category_stack.current_changed.connect(
            lambda _key: self._frame.apply_responsive_width(0)
        )
        self._frame._on_theme_changed_remote("")
        self._frame._set_session_state(self._frame._SESSION_IDLE)
        BaseStyles.theme_changed.connect(
            self._on_theme_changed_remote,
            Qt.ConnectionType.UniqueConnection,
        )
        # SidePanel 先响应此信号更新后代字体，再重测复合字段；ui_font_changed
        # 在它之前发出，直接订阅会把旧字号的下限保存到新布局中。
        BaseStyles.fonts_changed.connect(self._refresh_controls)
        BaseStyles.accent_color_changed.connect(self._refresh_controls)
        self._refresh_controls()
        lo.addWidget(self._frame.category_stack, 0, Qt.AlignmentFlag.AlignTop)
        self._use_live_workspace_height(workspace_row, w)
        self._focus_order_ready = True
        self._set_focus_order()
        return w

    def _set_focus_order(self) -> None:
        # 收起时隐藏的预设与参数自动退出 Tab 链，展开后按阅读顺序恢复。
        focus_order = (
            self._frame.btn_stop, self._frame.settings_toggle,
            *self._frame.preset_selector.items.values(), self._frame.preset,
            *self._frame.parameter_dials.values(), *self._option_buttons,
        )
        for before, after in zip(focus_order, focus_order[1:]):
            QWidget.setTabOrder(before, after)

    @staticmethod
    def _use_live_workspace_height(row: QWidget, root: QWidget) -> None:
        """让深层分类包装项实时委托高度，宽窄回流不保留旧滚动占位。"""
        widget = row
        while widget is not root and (parent := widget.parentWidget()) is not None:
            layout = parent.layout()
            if isinstance(layout, QBoxLayout) and widget.hasHeightForWidth():
                index = layout.indexOf(widget)
                item = layout.itemAt(index) if index >= 0 else None
                if item is not None:
                    stretch, alignment = layout.stretch(index), item.alignment()
                    removed = layout.takeAt(index)
                    delete(removed)
                    live_item = QWidgetItem(widget)
                    live_item.setAlignment(alignment)
                    layout.insertItem(index, live_item)
                    layout.setStretch(index, stretch)
            widget = parent

    # ── 页头与开放分区 ──────────────────────────────────────────────────

    def _build_header(self, lo) -> None:
        """构建页头：标题、副标题与设备可用性状态徽标。"""

        header = QWidget()
        header.setObjectName("remoteHeader")
        self._frame.panel_header = header
        hl = QVBoxLayout(header)
        hl.setContentsMargins(0, 0, 0, 4)
        hl.setSpacing(2)
        title_row = QHBoxLayout()
        title_row.setSpacing(8)
        self._frame.remote_title = apply_label_role(
            BodyLabel(tr("远程控制")), FontRole.TITLE, color_key="TITLE_COLOR"
        )
        self._frame.remote_status_badge = InfoBadge(tr("未选择"), self._frame)
        self._frame.remote_status_badge.setObjectName("remoteStatusBadge")
        self._frame.remote_status_badge.setProperty("fontRole", FontRole.UI.value)
        self._frame.remote_status_badge.setFont(self._frame._font_sm)
        # InfoBadge 默认对鼠标透明，会吞掉 tooltip 的悬停事件，这里恢复接收。
        self._frame.remote_status_badge.setAttribute(
            Qt.WidgetAttribute.WA_TransparentForMouseEvents, False
        )
        self._frame.remote_status_badge.setToolTip(tr("远程控制的设备选择状态"))
        title_row.addWidget(self._frame.remote_title)
        title_row.addStretch(1)
        title_row.addWidget(self._frame.remote_status_badge)
        self._frame.remote_subtitle = apply_label_role(
            BodyLabel(tr("屏幕镜像、设备按键与手势控制")),
            FontRole.UI,
            color_key="TEXT_SECONDARY",
        )
        # 页签字体爆发测试断言面板内不存在 UI_SMALL 角色控件（历史不变式），
        # 副标题用 UI 角色 + 次级文字色维持视觉层级。
        self._frame.remote_subtitle.setWordWrap(True)
        hl.addLayout(title_row)
        # 页面用途由分区说明承接，页头只保留标题与设备状态，避免挤占操作区。
        self._frame.remote_subtitle.setParent(header)
        self._frame.remote_subtitle.hide()
        lo.addWidget(header)
        self._frame._apply_remote_header_style()

    @Slot()
    def _on_theme_changed_remote(self) -> None:
        """主题切换时重建页头与分区卡片样式（委托给面板持有者）。"""

        self._frame._on_theme_changed_remote(BaseStyles.current_theme())
        self._refresh_controls()

    def refresh_control_metrics(self) -> None:
        """随宿主字号重测旋钮、画质预设和选项，不改动其选择。"""
        frame = self._frame
        frame._refresh_responsive_widget_minimum(frame.preset)
        self._preset_editor.refresh_metrics()
        for dial in frame.parameter_dials.values():
            dial.refresh_metrics()
        for button in self._option_buttons:
            button.refresh_style()
        # 等宽内容块在各列居中，每个按钮仍保留自然宽度，使两行的图标共用左边线。
        option_widths = [button.sizeHint().width() for button in self._option_buttons]
        block_width = max(option_widths)
        for button, width in zip(self._option_buttons, option_widths):
            button.parentWidget().layout().setContentsMargins(0, 0, block_width - width, 0)
        self._elide_record_path()
        self._sync_control_heights()
        self._layout_settings_header()

    def _sync_control_heights(self) -> None:
        """分段预设与操作按钮采用一致的自然高度。"""
        frame = self._frame
        buttons = (*self._toggle_buttons, frame.btn_stop)
        choices = tuple(frame.preset_selector.items.values())
        for button in buttons:
            apply_font_role(button)
        height = max(36, *(button.fontMetrics().height() + 14 for button in buttons),
                     *(w.minimumSizeHint().height() for w in (*buttons, *choices, frame.preset)))
        for control in (*buttons, *choices, frame.preset):
            control.setFixedHeight(height)
        frame._mirror_hint.refresh_height(height)
        toggle = frame.settings_toggle
        self._toggle_text_width = max(
            toggle.width_for_text(tr("展开")), toggle.width_for_text(tr("收起")),
        )
        self._settings_section.headerView.setFixedHeight(height)

    @Slot()
    def _refresh_controls(self) -> None:
        """字体、强调色变化时刷新原生复合控件，保持所有编辑值和会话状态。"""
        for button in (*self._toggle_buttons, self._frame.btn_stop):
            self._style_transparent_button(button)
        self.refresh_control_metrics()
        self.refresh_settings_summary()
        self._frame.apply_responsive_width(0)

    @staticmethod
    def _style_transparent_button(button: TransparentPushButton) -> None:
        """原生悬停或按压期间预留同宽焦点边框，键盘聚焦时布局保持稳定。"""
        set_fluent_font_rule(button, (
            "TransparentPushButton { padding: 3px 10px 4px; border-radius: 6px; }"
            'TransparentPushButton[adblabKeyboardFocusOnly="true"] '
            "{ border: 2px solid transparent; }"
        ))
        apply_focus_indicator(button, keyboard_only=True)
        apply_font_role(button)

    def _toggle_mirror_diagnostics(self) -> None:
        frame = self._frame
        expanded = not frame._mirror_diagnostic_reveal.expanded
        frame._mirror_diagnostic_reveal.set_expanded(expanded)
        frame.btn_mirror_diagnostics.setText(tr("收起原因") if expanded else tr("查看原因"))
        frame.apply_responsive_width(0)

    @Slot()
    def _update_mirror_hint(self) -> None:
        record_only = self._frame.chk_noplayback.isChecked()
        if record_only:
            self._frame.chk_record.setChecked(True)
        self._frame._refresh_mirror_presentation()

    def _build_session(self) -> QWidget:
        """会话状态与停止入口独立于设置区，参数锁定不会遮挡原会话资源。"""
        frame = self._frame
        g = RemoteSection(tr("屏幕镜像"))
        g.setObjectName("remoteMirrorSession")
        gl = g.viewLayout
        g.headerView.hide()
        frame.device_list = RemoteDevicesWidget(g)
        frame.device_list.selection_requested.connect(frame._select_mirror_devices)
        frame.device_list.operation_requested.connect(frame.request_device_operation)
        gl.addWidget(frame.device_list)
        frame.btn_stop = TransparentPushButton(get_fluent_icon("stop-circle.svg"), tr("停止全部"))
        frame.btn_stop.setProperty("iconName", "stop-circle.svg")
        frame.btn_stop.setProperty("fontRole", FontRole.UI.value)
        frame.device_list.add_batch_action(frame.btn_stop)
        # 会话汇总供读屏与悬停查看；普通状态在设备行直接呈现。
        frame._status_label = frame.device_list.count_label
        frame._mirror_hint = apply_label_role(
            RemoteSessionHint("", (tr("未能建立镜像连接，请重试。"),
                                   tr("部分镜像尚未停止，请再次停止。"))),
            FontRole.UI, color_key="TEXT_SECONDARY",
        )
        gl.setSpacing(0)
        frame.btn_mirror_diagnostics = TransparentPushButton(
            get_fluent_icon("info.svg"), tr("查看原因"),
        )
        frame.btn_mirror_diagnostics.setProperty("iconName", "info.svg")
        frame.btn_mirror_diagnostics.setToolTip(tr("查看原因"))
        frame.btn_mirror_diagnostics.setAccessibleName(tr("查看原因"))
        frame.btn_mirror_diagnostics.clicked.connect(self._toggle_mirror_diagnostics)
        frame.btn_mirror_diagnostics.setSizePolicy(
            QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed,
        )
        self._toggle_buttons.append(frame.btn_mirror_diagnostics)
        hint_row = QHBoxLayout()
        hint_row.setContentsMargins(0, 0, 0, 0)
        hint_row.setSpacing(8)
        hint_row.addWidget(frame._mirror_hint, 1)
        hint_row.addWidget(frame.btn_mirror_diagnostics)
        gl.addLayout(hint_row)
        frame.btn_mirror_diagnostics.hide()
        frame._mirror_diagnostic_label = apply_label_role(
            BodyLabel(""), FontRole.UI, color_key="TEXT_SECONDARY",
        )
        frame._mirror_diagnostic_label.setWordWrap(True)
        frame._mirror_diagnostic_label.setTextFormat(Qt.TextFormat.PlainText)
        frame._mirror_diagnostic_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse,
        )
        frame._mirror_diagnostic_reveal = ContentReveal(
            frame._mirror_diagnostic_label, frame.btn_mirror_diagnostics,
        )
        gl.addWidget(frame._mirror_diagnostic_reveal)
        return g

    def _build_mirroring(self) -> QWidget:
        frame = self._frame
        section = RemoteSection(tr("投屏设置"), divider=True)
        self._settings_section = section
        section.setObjectName("remoteMirroringSection")
        section.headerLabel.setWordWrap(False)
        section.headerLabel.setMinimumWidth(1)
        section.headerLabel.setAccessibleName(section.accessibleName())
        section.headerLabel.setToolTip(section.accessibleName())
        section.viewLayout.setContentsMargins(0, 8, 0, 0)
        section.viewLayout.setSpacing(12)
        frame.mirror_settings = section.view
        frame.settings_summary = apply_label_role(
            BodyLabel(section.headerView), FontRole.UI, color_key="TEXT_SECONDARY",
        )
        frame.settings_summary.setWordWrap(False)
        frame.settings_summary.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred,
        )
        frame.codec = apply_label_role(
            BodyLabel(tr("自动视频编码"), section.headerView),
            FontRole.UI, color_key="TEXT_SECONDARY",
        )
        frame.codec.setWordWrap(False)
        frame.codec.setAccessibleName(tr("自动视频编码"))
        frame.codec.setAccessibleDescription(tr("启动时按设备能力自动选择视频编码与编码器"))
        frame.codec.setToolTip(f"{frame.codec.accessibleName()}\n{frame.codec.accessibleDescription()}")
        frame.codec.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        frame.settings_toggle = RemoteDisclosureButton(tr("展开"), section.headerView)
        self._toggle_buttons.append(frame.settings_toggle)
        frame.preset = frame._combo(frame._PRESET_NAMES)
        frame.preset.addItem(tr("手动"), userData=frame._MANUAL_PRESET)
        frame.preset.setAccessibleName(tr("画质预设"))
        self._restore_preset_selection()
        frame.preset.setProperty(RESPONSIVE_SIZE_HINT_MINIMUM_PROPERTY, True)
        self._preset_editor = RemoteChoiceEditor(frame.preset)
        frame.preset_selector = self._preset_editor.pivot
        self._preset_strip = QWidget(section.headerView)
        strip = self._preset_strip_layout = QHBoxLayout(self._preset_strip)
        strip.setContentsMargins(0, 0, 0, 0)
        strip.setSpacing(8)
        self._preset_label = frame._status_text(tr("画质预设"))
        self._preset_label.setWordWrap(False)
        self._preset_label.setBuddy(frame.preset)
        strip.addWidget(self._preset_label)
        strip.addWidget(self._preset_editor)
        section.headerLayout.addWidget(frame.settings_summary, 0, 1)
        section.headerLayout.addWidget(frame.codec, 0, 1)
        section.headerLayout.addWidget(frame.settings_toggle, 0, 3, Qt.AlignmentFlag.AlignRight)
        self._header_inline = None
        self._toggle_text_width = frame.settings_toggle.sizeHint().width()
        section.headerView.installEventFilter(self)
        frame.settings_summary.installEventFilter(self)
        frame.codec.installEventFilter(self)
        self._build_parameter_dials(section.viewLayout)
        self._build_options(section.viewLayout)
        section.vBoxLayout.removeWidget(section.view)
        frame.settings_reveal = ContentReveal(section.view, frame.settings_toggle, section)
        section.vBoxLayout.addWidget(frame.settings_reveal)
        frame.settings_toggle.toggled.connect(self._set_settings_expanded)
        frame.settings_reveal.animation.finished.connect(self._sync_settings_width)
        self.refresh_settings_summary()
        return section

    def eventFilter(self, watched, event) -> bool:
        if event.type() == QEvent.Type.Resize:
            if watched is self._settings_section.headerView:
                self._layout_settings_header()
            elif watched in (self._frame.settings_summary, self._frame.codec):
                self._elide_header_label(watched)
            elif watched is getattr(self._frame, "record_path", None):
                self._elide_record_path()
        return super().eventFilter(watched, event)

    @staticmethod
    def _elide_header_label(label: BodyLabel) -> None:
        # 通用响应式布局会为长译文启用换行，页头以省略号和完整提示承担窄窗显示。
        label.setWordWrap(False)
        label.setText(label.fontMetrics().elidedText(
            label.accessibleName(), Qt.TextElideMode.ElideRight, label.contentsRect().width(),
        ))

    def _layout_settings_header(self) -> None:
        """标题、编码和开合按钮保持同行，空间不足时只把预设移到下方。"""
        frame = self._frame
        section = self._settings_section
        available = min(
            section.headerView.width(),
            frame._responsive_context(section.headerView).available_width,
        )
        spacing = section.headerLayout.horizontalSpacing()
        toggle = frame.settings_toggle
        title = section.accessibleName()
        metrics = section.headerLabel.fontMetrics()
        title_width = metrics.horizontalAdvance(title) + 1
        expanded = toggle.isChecked()
        # 两种开合状态共享同一宽度；标题和完整按钮放不下时保留箭头的键盘入口。
        compact = available < title_width + self._toggle_text_width + 2 * spacing
        toggle_width = toggle.height() if compact else self._toggle_text_width
        action = tr("收起") if expanded else tr("展开")
        toggle.setText("" if compact else action)
        toggle.setFixedWidth(toggle_width)
        title_space = max(1, available - toggle_width - 2 * spacing
                          - frame.codec.fontMetrics().horizontalAdvance("…"))
        section.headerLabel.setFixedWidth(min(title_width, title_space))
        section.headerLabel.setText(metrics.elidedText(title, Qt.TextElideMode.ElideRight,
                                                       title_space))
        strip = self._preset_strip_layout
        label_width = self._preset_label.sizeHint().width()
        preset_width = self._preset_editor.maximumWidth() + label_width + strip.spacing()
        codec_width = frame.codec.fontMetrics().horizontalAdvance(frame.codec.accessibleName()) + 1
        needed = title_width + codec_width + preset_width + toggle_width + 3 * spacing
        inline = available >= needed
        carry_focus = False
        if inline != self._header_inline:
            self._header_inline = inline
            focused = QApplication.focusWidget()
            carry_focus = focused is not None and self._preset_strip.isAncestorOf(focused)
            if inline:
                section.headerLayout.addWidget(self._preset_strip, 0, 2)
            else:
                section.viewLayout.insertWidget(
                    0, self._preset_strip, 0, Qt.AlignmentFlag.AlignLeft,
                )
            if self._focus_order_ready:
                self._set_focus_order()
        # 能放下完整分段时先让字段名换行，保留可见档位和原生按钮的完整点击区域。
        segments_width = frame.preset_selector.minimumSizeHint().width()
        stacked_label = segments_width <= available < segments_width + label_width + strip.spacing()
        strip.setDirection(QBoxLayout.Direction.TopToBottom if stacked_label
                           else QBoxLayout.Direction.LeftToRight)
        label_fits = available >= label_width + self._preset_editor.minimumWidth() + strip.spacing()
        self._preset_label.setVisible(stacked_label or label_fits)
        self._preset_strip.setVisible(not inline or expanded)
        frame.codec.setVisible(expanded)
        if expanded:
            self._elide_header_label(frame.codec)
        if carry_focus:
            target = (frame.preset if frame.preset.isVisible() else
                      frame.preset_selector.currentItem() or
                      next(iter(frame.preset_selector.items.values())))
            target.setFocus(Qt.FocusReason.OtherFocusReason)

    def _build_parameter_dials(self, layout: QVBoxLayout) -> None:
        frame = self._frame
        sizes = sorted((raw for raw in frame._SIZES if raw != "Default"),
                       key=lambda raw: int(raw.removesuffix("p"))) + ["Default"]
        frame.parameter_dials = {}
        for key, title, values, unit in (
            ("maxsize", "画面尺寸", sizes, "px"), ("fps", "帧率上限", frame._FPS, "FPS"),
            ("bitrate", "码率", frame._BITRATES, "Mbps"),
            ("buffer", "视频缓冲", frame._BUFFERS, "ms"),
            ("orientation", "画面方向", frame._ORIENTATIONS, ""),
        ):
            options = []
            for raw in values:
                if key == "orientation":
                    display = tr("自动") if raw == "0" else f"{raw}°"
                elif raw == "Default":
                    display = tr("Default")
                else:
                    display = raw.removesuffix("p")
                options.append((raw, display, "" if raw == "Default" else unit))
            dial = RemoteParameterDial(tr(title), options)
            frame.parameter_dials[key] = dial
            raw = frame._load(key)
            if key == "maxsize" and raw not in values:
                # 尺寸按数值排列，旧配置无效时仍遵循原首档回退规则。
                raw = frame._SIZES[0]
            self._set_dial_option(dial, raw)
        cells = [self._centered_cell(dial) for dial in frame.parameter_dials.values()]
        frame.parameter_binding = frame._add_responsive_row(
            layout, *cells, spacing=8, adaptive_spacing=False,
            policies=(WidthPolicy.NATURAL,) * 5, modes=self._grid_modes((5, 3, 2, 1)),
        )

    def _build_options(self, layout: QVBoxLayout) -> None:
        frame = self._frame
        self._option_buttons = []
        cells = []
        for name, title, icon, tooltip in (
            ("chk_aot", "窗口置顶", "push-pin.svg", "让镜像窗口保持在其他窗口上方"),
            ("chk_fullscreen", "全屏", "arrows-out.svg", "以全屏模式启动"),
            ("chk_showtouches", "显示触点", "hand-tap.svg",
             "显示手指在设备屏幕上的触点，不显示电脑鼠标点击"),
            ("chk_stayawake", "保持唤醒", "sun.svg", "镜像期间保持设备屏幕唤醒"),
            ("chk_turnscreenoff", "关闭屏幕", "device-mobile-slash.svg", "连接后关闭设备屏幕"),
            ("chk_noaudio", "禁用音频", "speaker-slash.svg", "不转发设备音频"),
            ("chk_record", "保存录屏", "video-camera.svg", "将镜像画面录制到文件"),
            ("chk_noplayback", "仅录制", "record.svg", "只录制文件，不显示镜像窗口"),
        ):
            button = RemoteOptionButton(tr(title), ResourceIcon(icon))
            set_function_tooltip(button, tooltip)
            setattr(frame, name, button)
            self._option_buttons.append(button)
            cells.append(self._centered_cell(button))
        frame.chk_noaudio.setChecked(True)
        frame.option_binding = frame._add_responsive_row(
            layout, *cells, spacing=6, adaptive_spacing=False,
            policies=(WidthPolicy.NATURAL,) * 8, modes=self._grid_modes((4, 2, 1)),
        )
        frame.record_path = frame._status_text("")
        frame.record_path.setAccessibleName(tr("录屏保存路径"))
        frame.record_path.setTextFormat(Qt.TextFormat.PlainText)
        frame.record_path.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        frame.record_path.setMinimumWidth(0)
        self._record_file_path = ""
        frame.record_path.installEventFilter(self)
        layout.addWidget(frame.record_path)
        frame.record_path.hide()
        self._settings_lock_hint = apply_label_role(
            BodyLabel(tr("停止全部投屏后可修改")), FontRole.UI, color_key="TEXT_SECONDARY",
        )
        self._settings_lock_hint.setWordWrap(True)
        layout.addWidget(self._settings_lock_hint)
        self._settings_lock_hint.hide()
        frame.chk_record.toggled.connect(frame._on_record_toggled)
        frame.chk_noplayback.toggled.connect(self._update_mirror_hint)

    @staticmethod
    def _set_dial_option(dial: RemoteParameterDial, raw: str) -> None:
        for index, (value, _label, _unit) in enumerate(dial.options):
            if value == raw:
                dial.setValue(index)
                return

    def _set_settings_expanded(self, expanded: bool) -> None:
        """折叠时保留参数、选项状态与录制路径。"""
        frame = self._frame
        focused = QApplication.focusWidget()
        if not expanded and focused is not None and self._preset_strip.isAncestorOf(focused):
            frame.settings_toggle.setFocus(Qt.FocusReason.OtherFocusReason)
        self.refresh_settings_summary()
        frame.settings_reveal.set_expanded(expanded)
        self._sync_settings_width()

    @Slot()
    def _sync_settings_width(self) -> None:
        """展开内容超过视口或横向溢出收回时才重算列宽，逐帧高度由裁剪控件负责。"""
        frame = self._frame
        binding = frame._remote_workspace_binding
        plan = binding.applied_plan
        if plan is None:
            return
        section, = binding.widgets()
        needed = max(plan.available_width, section.minimumSizeHint().width())
        if needed != max(plan.available_width, plan.required_width):
            frame.apply_responsive_width(0)

    def refresh_settings_summary(self) -> None:
        """收起时显示实际参数，展开后提示生效中的配置锁。"""
        frame = self._frame
        if not hasattr(frame, "settings_summary"):
            return
        expanded = frame.settings_toggle.isChecked()
        locked = frame._session_state != frame._SESSION_IDLE
        if expanded:
            text = tr("停止全部投屏后可修改") if locked else ""
        else:
            readings = [
                frame.parameter_dials[key].readout() for key in ("maxsize", "fps", "bitrate")
            ]
            text = "  ·  ".join((frame.preset.currentText(), *readings))
        frame.settings_summary.setAccessibleName(text)
        frame.settings_summary.setToolTip(text)
        self._settings_lock_hint.setVisible(locked)
        section = self._settings_section
        ios = frame._ios_mirrors
        title = tr("Android 投屏设置") if ios.records or ios.active_processes() else tr("投屏设置")
        if section.accessibleName() != title:
            section.setAccessibleName(title)
            section.headerLabel.setAccessibleName(title)
            section.headerLabel.setToolTip(title)
        self._layout_settings_header()
        frame.settings_summary.setVisible(not expanded)
        if expanded:
            frame.settings_summary.setText(text)
        else:
            self._settings_section.headerLayout.activate()
            self._elide_header_label(frame.settings_summary)
        action = tr("收起") if expanded else tr("展开")
        frame.settings_toggle.setAccessibleName(f"{title} · {action}")
        frame.settings_toggle.setAccessibleDescription(text)
        frame.settings_toggle.setToolTip(" · ".join(filter(None, (action, text))))

    @staticmethod
    def _centered_cell(control: QWidget) -> QWidget:
        """列占满可用空间，控件居中并保留自身的点击区域与键盘焦点边界。"""
        cell = QWidget()
        row = QHBoxLayout(cell)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(control, 0, Qt.AlignmentFlag.AlignCenter)
        return cell

    @staticmethod
    def _grid_modes(counts: tuple[int, ...]) -> tuple[GridMode, ...]:
        """等宽列按当前字号的真实宽度回流，保持旋钮及选项的阅读顺序。"""
        return tuple(GridMode(
            str(columns), columns, rank, column_stretches=(1,) * columns,
            equal_column_groups=(tuple(range(columns)),) if columns > 1 else (),
        ) for rank, columns in enumerate(counts))

    @Slot(str, str)  # type: ignore[reportArgumentType]  # PySide6 的 Slot 桩未包含 self。
    def _show_feedback(self, level: str, message: str) -> None:
        """表单所属线程转交任务记录；显式异常和完成使用 Toast，过程不刷屏。"""
        from gui.notifications import ToastLevel

        severity = level.lower()
        if severity not in {"info", "success", "warning", "error"}:
            severity = "error" if severity == "critical" else "info"
        host = self.parent()
        if not isinstance(host, QWidget):
            return
        report_feedback(
            host, "remote", tr("远程控制"), message,
            level=cast(ToastLevel, severity), notify=severity != "info",
            target=str(getattr(self._frame, "_active_device", "") or ""),
        )

    def _on_custom_setting_changed(self, _value):
        """手动更改任一旋钮即退出预设，保留全部五个参数的原始值。"""
        frame = self._frame
        if frame._loading:
            return
        with QSignalBlocker(frame.preset):
            frame.preset.setCurrentIndex(frame.preset.findData(frame._MANUAL_PRESET))
        self._preset_editor.sync_selection()
        self.refresh_settings_summary()
        frame._save_all()

    def _save_all(self):
        frame = self._frame
        snapshot = {f"scrcpy_{key}": dial.options[dial.value()][0]
                    for key, dial in frame.parameter_dials.items()}
        snapshot["scrcpy_preset"] = frame.preset.currentData()
        frame._settings.set_many(snapshot)

    def _load(self, key: str) -> str:
        setting_key = f"scrcpy_{key}"
        return str(
            self._frame._settings.get(
                setting_key,
                SCRCPY_SETTING_DEFAULTS[setting_key],
            )
        )

    def _restore_preset_selection(self) -> None:
        """无匹配预设的旧记录（含 -1）沿用手动参数，不改写已存配置。"""
        frame = self._frame
        index = frame.preset.findData(frame._load("preset"))
        if index < 0:
            index = frame.preset.findData(frame._MANUAL_PRESET)
        frame.preset.setCurrentIndex(index)

    def reload_from_settings(self) -> bool:
        """Idle 时幂等重载 scrcpy 设置；活动会话继续使用冻结快照。"""

        if (
            getattr(self._frame, "_session_state", self._frame._SESSION_IDLE)
            != self._frame._SESSION_IDLE
        ):
            return False
        self._frame._settings = AppSettings.instance()
        was_loading = getattr(self._frame, "_loading", False)
        self._frame._loading = True
        try:
            self._restore_preset_selection()
            for key, dial in self._frame.parameter_dials.items():
                self._set_dial_option(dial, self._frame._load(key))
        finally:
            self._frame._loading = was_loading
        self.refresh_settings_summary()
        self._frame._update_action_states()
        return True

    # ── scrcpy 预设 ─────────────────────────────────────────────────────

    def _on_preset_changed(self, idx: int):
        frame = self._frame
        if idx < 0:
            return
        # “手动”仅切换模式，旋钮沿用用户当前的五个值。
        for key, raw in frame._PRESETS.get(idx, {}).items():
            dial = frame.parameter_dials[key]
            with QSignalBlocker(dial):
                self._set_dial_option(dial, raw)
        self.refresh_settings_summary()
        if not frame._loading:
            frame._save_all()

    # ── 录制开关 ────────────────────────────────────────────────────────

    def _on_record_toggled(self, checked: bool):
        frame = self._frame
        if not checked:
            frame.chk_noplayback.setChecked(False)
        self._record_file_path = ""
        details = tr("开始镜像时创建录屏文件") if checked else ""
        frame.record_path.setWordWrap(True)
        frame.record_path.setText(details)
        frame.record_path.setToolTip(details)
        frame.record_path.setAccessibleDescription(details)
        frame.record_path.setVisible(checked)
        if frame.settings_reveal.expanded:
            # 路径显隐改变当前页的自然高度，先更新分区再绘制，避免录制开关被挤动一帧。
            frame.settings_reveal.finish()

    def _allocate_record_path(self, device: str) -> str:
        """为一次 Start 分配不会与本进程既有会话冲突的录制路径。"""

        save_dir = self._frame._settings.save_directory
        os.makedirs(save_dir, exist_ok=True)
        device_tag = re.sub(r"[^A-Za-z0-9_-]+", "_", device).strip("_") or "device"
        stem = f"scrcpy_{device_tag}_{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}"
        sequence = 1
        while True:
            suffix = "" if sequence == 1 else f"_{sequence}"
            path = os.path.normpath(os.path.join(save_dir, f"{stem}{suffix}.mp4"))
            key = os.path.normcase(os.path.abspath(path))
            if key not in self._frame._allocated_record_paths and not os.path.exists(path):
                self._frame._allocated_record_paths.add(key)
                return path
            sequence += 1

    def _display_record_path(self, path: str) -> None:
        self._record_file_path = path.replace("\\", "/")
        label = self._frame.record_path
        label.setToolTip(self._record_file_path)
        label.setAccessibleDescription(self._record_file_path)
        label.setWordWrap(False)
        self._elide_record_path()

    def _elide_record_path(self) -> None:
        if self._record_file_path:
            label = self._frame.record_path
            label.setText(label.fontMetrics().elidedText(
                self._record_file_path, Qt.TextElideMode.ElideMiddle, label.contentsRect().width(),
            ))

    def _startup_configuration_controls(self):
        if not hasattr(self, "_preset_editor"):
            return ()
        return (self._preset_editor, *self._frame.parameter_dials.values(), *self._option_buttons)
