
"""ADB 客户端设置卡：识别本地候选、单选生效、自定义路径。

参考 qfluentwidgets 强调色卡的展开结构（SimpleExpandGroupSettingCard + 单选列表 +
自定义行 + 尾部动作），只把颜色换成 ADB 客户端。识别在后台线程执行，
只运行 adb version，不连接 5037 服务。
"""

from __future__ import annotations

import os
import threading
from collections.abc import Callable

from PySide6.QtCore import (
    QAbstractAnimation,
    QObject,
    QRunnable,
    QSignalBlocker,
    QSize,
    Qt,
    QThreadPool,
    QTimer,
    Signal,
)
from PySide6.QtWidgets import (
    QAbstractButton,
    QApplication,
    QButtonGroup,
    QHBoxLayout,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)
from qfluentwidgets import (
    BodyLabel,
    CaptionLabel,
    FluentIcon,
    PrimaryPushButton,
    PushButton,
    RadioButton,
    SimpleExpandGroupSettingCard,
)

from core.exec import resolve_adb_program
from gui.i18n import tr
from gui.styles.fluent import configure_button
from gui.widgets.frame_animation import FrameAnimation
from gui.widgets.material_card import configure_setting_card_material
from services.adb_clients import (
    ERROR_CANCELLED,
    ERROR_MISSING,
    ERROR_NOT_ADB,
    ERROR_TIMEOUT,
    ERROR_UNAVAILABLE,
    ClientProbe,
    detect_clients,
)
from utils.adb_resolver import (
    CLIENT_PREFERENCE_AUTO,
    CLIENT_SOURCE_TOKENS,
    list_adb_candidates,
)
from utils.host_environment import host_system_name

DETECTION_TIMEOUT_MS = 15000
SLOW_DETECTION_MS = 3000
PROBE_TIMEOUT_MS = 10000
DETECTION_GRACE_MS = 5000

# 候选行按实际配置的来源动态生成：未配置的来源不占位（不出现"未设置"噪音行）；
# Android SDK 位置仍留在自动解析链里兜底，但不展示、不探测。

_SOURCE_LABELS = {
    "bundled": "应用自带",
    "runtime_cache": "应用工具缓存",
    "env": "环境变量 ADB_PATH",
    "sdk_home": "Android SDK（ANDROID_HOME）",
    "sdk_root": "Android SDK（ANDROID_SDK_ROOT）",
    "sdk_local": "Android SDK（%LOCALAPPDATA%）",
    "sdk_macos": "Android SDK（macOS 默认目录）",
    "homebrew_arm64": "Homebrew（Apple Silicon）",
    "homebrew_x64": "Homebrew（Intel）",
    "PATH": "系统 PATH",
    "custom": "自定义 adb",
}

_ERROR_LABELS = {
    ERROR_MISSING: "未设置或文件不存在",
    ERROR_UNAVAILABLE: "无法执行",
    ERROR_TIMEOUT: "执行超时",
    ERROR_NOT_ADB: "不是 ADB 程序",
    ERROR_CANCELLED: "识别已取消",
}

CUSTOM_KEY = "custom"


def source_label(source: str) -> str:
    """返回来源的中文标签；未知来源原样回退。"""

    return _SOURCE_LABELS.get(source, source)


def error_label(error: str) -> str:
    """返回失败原因的中文标签。"""

    return _ERROR_LABELS.get(error, error or tr("不可用"))


def shorten_path(path: str, limit: int = 48) -> str:
    """中间省略过长路径，保留盘符与文件名便于辨认。"""

    text = str(path or "")
    if len(text) <= limit:
        return text
    head = max(1, limit // 2 - 1)
    tail = max(1, limit - head - 1)
    return f"{text[:head]}…{text[-tail:]}"


class _WrappingRow(QWidget):
    """按当前宽度测量高度的行控件。

    换行标签在水平方向使用 Ignored 策略：sizeHint() 会按零宽度估算换行行数并得到
    虚高高度。这里改用 heightForWidth 在当前宽度下测量，供展开卡计算总高。
    """

    def sizeHint(self):  # noqa: N802 - Qt 风格命名
        width = max(1, self.width())
        layout = self.layout()
        if layout is None:
            return super().sizeHint()
        return QSize(width, max(layout.heightForWidth(width), layout.minimumSize().height()))


class _ProbeSignals(QObject):
    effective_path_ready = Signal(int, object)
    candidates_ready = Signal(int, list)
    progress = Signal(int, object)
    finished = Signal(int, list, list)
    failed = Signal(int, str)


class _ProbeTask(QRunnable):
    """后台识别候选客户端；结果带回代次，晚到结果由卡片丢弃。"""

    def __init__(self, generation: int, cancelled: Callable[[], bool]) -> None:
        super().__init__()
        self.signals = _ProbeSignals()
        self._generation = generation
        self._cancelled = cancelled

    def run(self) -> None:
        candidates, probes = [], []
        try:
            if not self._cancelled():
                candidates = list_adb_candidates()
            # 读取命令执行边界的冻结路径，不能用首个版本探测成功的候选推断当前客户端。
            if not self._cancelled():
                self.signals.effective_path_ready.emit(self._generation, resolve_adb_program())
            if not self._cancelled():
                self.signals.candidates_ready.emit(self._generation, candidates)
                probes = detect_clients(
                    candidates,
                    cancelled=self._cancelled,
                    on_probe=lambda probe: self.signals.progress.emit(self._generation, probe),
                )
        except Exception as exc:  # 识别失败不能影响设置页交互
            self.signals.failed.emit(self._generation, type(exc).__name__)
        else:
            self.signals.finished.emit(self._generation, candidates, probes)


class _SettingPropertyAnimation(FrameAnimation):
    """本地设置卡属性桥；先写属性再通知布局，箭头每次从当前角度续接。"""

    def __init__(
        self, target: QObject, name: str, owner: QWidget, *, implicit_start: bool = False,
    ) -> None:
        super().__init__(owner, owner=owner)
        self._target_object = target
        self._property_name = name
        self._implicit_start = implicit_start
        self.valueChanged.connect(self._write_property)
        target.destroyed.connect(self.stop)

    def _write_property(self, value: object) -> None:
        # 与 QPropertyAnimation 保持一致：停止态配置端点只计算插值，不改真实几何。
        if self.state() != QAbstractAnimation.State.Stopped:
            self._target_object.setProperty(self._property_name, value)

    def setEndValue(self, value: object) -> None:  # noqa: N802 - 沿用动画调用接口
        # 原生属性动画会把整数角度转为 float；裸 QVariantAnimation 不做属性类型转换。
        current = self._target_object.property(self._property_name)
        if isinstance(current, float) and isinstance(value, (int, float)):
            value = float(value)
        super().setEndValue(value)

    def start(self) -> None:
        """原生箭头未设置起点，保持它从现值启动的约定，不回跳到上次起点。"""
        if self.state() == QAbstractAnimation.State.Running:
            return
        if self._implicit_start:
            with QSignalBlocker(self):
                self.setStartValue(self._target_object.property(self._property_name))
        super().start()
        if (self.state() == QAbstractAnimation.State.Running
                and self._target_object.property(self._property_name) != self.currentValue()):
            # 静态插值器的起点未变化时不会再次发值，仍须落实真实属性及其依赖布局。
            self.valueChanged.emit(self.currentValue())


class _ContinuousExpandGroupSettingCard(SimpleExpandGroupSettingCard):
    """中途反向沿当前裁切位置续接，完整开合仍使用原生设置卡的布局与主题。"""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        configure_setting_card_material(self.card)
        previous = self.expandAni
        previous.stop()
        previous.valueChanged.disconnect(self._onExpandValueChanged)
        self.expandAni = _SettingPropertyAnimation(self.verticalScrollBar(), "value", self)
        self.expandAni.setDuration(previous.duration())
        self.expandAni.setEasingCurve(previous.easingCurve())
        self.expandAni.valueChanged.connect(self._onExpandValueChanged)
        previous.deleteLater()

        button = self.card.expandButton
        previous = button.rotateAni
        previous.stop()
        rotation = _SettingPropertyAnimation(button, "angle", button, implicit_start=True)
        rotation.setDuration(previous.duration())
        rotation.setEasingCurve(previous.easingCurve())
        # Fluent 在此字段上只调用有限动画方法，本地桥保留该协议并接管属性写入。
        setattr(button, "rotateAni", rotation)
        previous.deleteLater()

    def hideEvent(self, event) -> None:  # noqa: N802 - 沿用 Qt 接口
        # 离页时停止采样并落实已选终态，回来后不能留下半截卡片或中途箭头。
        self.expandAni.stop()
        self.card.expandButton.rotateAni.stop()
        self.verticalScrollBar().setValue(
            0 if self.isExpand else self.viewLayout.sizeHint().height(),
        )
        self._onExpandValueChanged()
        self.card.expandButton.setAngle(180 if self.isExpand else 0)
        super().hideEvent(event)

    def resizeEvent(self, event) -> None:  # noqa: N802 - 沿用 Qt 接口
        # 正文由 widgetResizable 按视口宽度布局。原生实现又将正文设为带边框的卡片
        # 宽度，导致高度动画每帧都先扩宽再缩回，反复测量换行；这里只同步固定表头。
        QScrollArea.resizeEvent(self, event)
        self.card.resize(self.width(), self.card.height())

    def setExpand(self, isExpand: bool) -> None:  # noqa: N802 - 沿用 Fluent 接口
        if self.isExpand == isExpand:
            return
        if self.expandAni.state() == QAbstractAnimation.State.Stopped:
            super().setExpand(isExpand)
            return

        # 原生反向入口先把卡片调至完整高度，再从固定端点开始；动画中只能沿当前
        # 可见高度重启，避免当场推移后续设置项和改变滚动范围。
        current_height = self.height()
        self.expandAni.stop()
        self.isExpand = isExpand
        self.setProperty("isExpand", isExpand)
        self.setStyle(QApplication.style())
        # 换行度量可能在上一帧后更新，旧滚动值不一定还对应当前可见高度；部分展开时
        # maximum 又含尚未露出的空白区，起终点均应从当前内容自然高换算。
        content_height = self.viewLayout.sizeHint().height()
        start = max(0, self.viewportMargins().top() + content_height - current_height)
        end = 0 if isExpand else content_height
        with QSignalBlocker(self.expandAni):
            self.expandAni.setStartValue(start)
            self.expandAni.setEndValue(end)
        self.expandAni.start()
        self.card.expandButton.setExpand(isExpand)


class AdbClientSettingCard(_ContinuousExpandGroupSettingCard):
    """ADB 客户端选择卡：自动、命名来源候选与自定义路径。"""

    client_selected = Signal(str)
    custom_requested = Signal()
    rescan_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        host_system = host_system_name()
        # 换行行使用原生布局测高变体，与展开动画共用 viewLayout 的高度；
        # 分别累加行高会在窄屏大字号下得到不同的收起终点，留下可见空白。
        super().__init__(
            FluentIcon.COMMAND_PROMPT, tr("ADB 客户端"),
            tr("{system} 下自动选择").format(system=host_system), parent,
        )
        self._host_system = host_system
        self._selection = CLIENT_PREFERENCE_AUTO
        self._custom_path = ""
        self._generation = 0
        self._shutdown_requested = threading.Event()
        # QObject 被父级直接释放时也取消后台工作；回调只持有停止标记。
        self.destroyed.connect(self._shutdown_requested.set)
        self._busy = False
        self._timed_out_generation: int | None = None
        self._probes: dict[str, ClientProbe] = {}
        self._effective_path: str | None = None
        self._effective_path_known = False
        self._candidate_sources: set[str] = set()
        self._rows: dict[str, tuple[QWidget, RadioButton, CaptionLabel]] = {}
        self._tasks: set[_ProbeTask] = set()
        self._detection_timer = QTimer(self)
        self._detection_timer.setSingleShot(True)
        self._detection_timer.timeout.connect(self._on_detection_timeout)
        self._slow_timer = QTimer(self)
        self._slow_timer.setSingleShot(True)
        self._slow_timer.timeout.connect(self._on_detection_slow)

        self._group = QButtonGroup(self)
        self._group.setExclusive(True)
        self._custom_radio = RadioButton(self.view)
        self._custom_button = PushButton(tr("选择文件…"), self.view)
        self._action_button = PrimaryPushButton(tr("重新识别本地 ADB 环境"), self.view)
        configure_button(
            self._action_button,
            text=tr("重新识别本地 ADB 环境"),
            tooltip=tr("重新检测"),
        )

        self._custom_row = self._build_custom_row()
        self._action_row = self._build_action_row()
        self._auto_row: QWidget | None = None

        self._group.buttonClicked.connect(self._on_radio_clicked)
        self._custom_button.clicked.connect(self.custom_requested.emit)
        self._action_button.clicked.connect(self.rescan_requested.emit)
        # 构造时只建立静态行；路径扫描与 onefile 工具准备由后台探测任务完成。
        self.set_candidates([])
        self.set_selection(CLIENT_PREFERENCE_AUTO)

    # ── 行构建 ────────────────────────────────────────────────────────

    def _build_radio_row(
        self, key: str, title: str, detail: str, *, enabled: bool = True,
    ) -> tuple[QWidget, RadioButton, CaptionLabel]:
        row = _WrappingRow(self.view)
        layout = QHBoxLayout(row)
        layout.setContentsMargins(48, 8, 48, 8)
        layout.setSpacing(12)
        radio = RadioButton(row)
        radio.setProperty("adbKey", key)
        radio.setEnabled(enabled)
        column = QVBoxLayout()
        column.setSpacing(1)
        title_label = BodyLabel(title, row)
        caption = CaptionLabel(detail, row)
        for label in (title_label, caption):
            # 长路径与长译文必须换行，否则行的最小宽度会撑破卡片并裁掉尾部按钮。
            label.setWordWrap(True)
            label.setMinimumWidth(0)
            label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        column.addWidget(title_label)
        column.addWidget(caption)
        layout.addWidget(radio)
        layout.addLayout(column, 1)
        row.setEnabled(enabled)
        self._group.addButton(radio)
        return row, radio, caption

    def _build_custom_row(self) -> QWidget:
        row = _WrappingRow(self.view)
        layout = QHBoxLayout(row)
        layout.setContentsMargins(48, 8, 48, 8)
        layout.setSpacing(12)
        self._custom_radio.setProperty("adbKey", CUSTOM_KEY)
        self._group.addButton(self._custom_radio)
        column = QVBoxLayout()
        column.setSpacing(1)
        title = BodyLabel(tr("自定义 adb"), row)
        column.addWidget(title)
        self._custom_detail = CaptionLabel(tr("未选择：可直接指定任意 adb 可执行文件"), row)
        # 标题与说明都允许压缩换行，避免长译文将所有候选共享的 view 撑宽。
        for label in (title, self._custom_detail):
            label.setWordWrap(True)
            label.setMinimumWidth(0)
            label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        column.addWidget(self._custom_detail)
        layout.addWidget(self._custom_radio)
        layout.addLayout(column, 1)
        layout.addWidget(self._custom_button)
        return row

    def _build_action_row(self) -> QWidget:
        row = _WrappingRow(self.view)
        layout = QHBoxLayout(row)
        layout.setContentsMargins(48, 6, 48, 14)
        layout.addStretch(1)
        layout.addWidget(self._action_button)
        return row

    def set_candidates(self, candidates=None) -> None:
        """同步实际配置来源，保留既有控件、选择与自定义路径。"""

        items = list(candidates) if candidates is not None else list_adb_candidates()
        self._sync_candidates(items)
        self.apply_probes(list(self._probes.values()))

    def _sync_candidates(self, candidates) -> None:
        """在 GUI 线程增量同步同代候选；消失的选中来源保留为不可用行。"""

        self._candidate_sources = {item.source for item in candidates}
        keys = list(dict.fromkeys(item.source for item in candidates))
        selected_key = self._key_for(self._selection)
        # 自动策略由固定推荐行承载，不能作为“已消失的客户端来源”再生成同键单选项。
        if (
            self._selection != CLIENT_PREFERENCE_AUTO
            and self._selection in CLIENT_SOURCE_TOKENS
            and selected_key not in keys
        ):
            keys.append(self._selection)
        focus = QApplication.focusWidget()
        restore_focus = focus is not None and self.isAncestorOf(focus)
        if self._auto_row is None:
            self._auto_row, self._auto_radio, _detail = self._build_radio_row(
                CLIENT_PREFERENCE_AUTO,
                tr("{system} 下自动选择（推荐）").format(system=self._host_system),
                tr(
                    "按 应用自带 → 环境变量 ADB_PATH → Android SDK → 系统 PATH 使用第一个可用项；"
                    "macOS 最后检查默认 SDK 和 Homebrew"
                ),
            )
        for key in list(self._rows):
            if key in keys:
                continue
            row, radio, _detail = self._rows.pop(key)
            if focus is row or (focus is not None and row.isAncestorOf(focus)):
                focus = self._action_button if self._action_button.isEnabled() else self._auto_radio
            self._group.removeButton(radio)
            self.removeGroupWidget(row)
            row.hide()
            row.deleteLater()
        for key in keys:
            if key not in self._rows:
                self._rows[key] = self._build_radio_row(key, tr(source_label(key)), "")
        desired = [self._auto_row, *(self._rows[key][0] for key in keys),
                   self._custom_row, self._action_row]
        if self.widgets != desired:
            # Fluent 移除布局项不会销毁行；复用存活行，只重建结构变化时的分隔线。
            for widget in list(self.widgets):
                self.removeGroupWidget(widget)
            for widget in desired:
                self.addGroupWidget(widget)
        self.set_selection(self._selection)
        if restore_focus and focus is not None:
            focus.setFocus()

    # ── 对外接口 ──────────────────────────────────────────────────────

    def selection(self) -> str:
        return self._selection

    def rescan_button(self) -> PrimaryPushButton:
        """返回「重新识别」按钮，供无障碍描述与测试核对。"""

        return self._action_button

    def choose_button(self) -> PushButton:
        """返回「选择文件…」按钮，供无障碍描述与测试核对。"""

        return self._custom_button

    def detail_text(self, key: str) -> str:
        """返回候选行说明文字，供无障碍描述与测试核对。"""

        if key == CUSTOM_KEY:
            return self._custom_detail.text()
        row = self._rows.get(key)
        return row[2].text() if row is not None else ""

    def client_button(self, key: str) -> RadioButton | None:
        """返回指定来源的单选钮；未知来源返回 None。"""

        if key == CLIENT_PREFERENCE_AUTO:
            return self._auto_radio
        if key == CUSTOM_KEY:
            return self._custom_radio
        row = self._rows.get(key)
        return row[1] if row is not None else None

    def custom_path(self) -> str:
        return self._custom_path

    def set_custom_path(self, path: str) -> None:
        self._custom_path = str(path or "")
        self._custom_detail.setText(
            self._custom_path or tr("未选择：可直接指定任意 adb 可执行文件")
        )
        self._refresh_content()

    def set_selection(self, value: str) -> None:
        """设置当前选择；绝对路径归入自定义项。"""

        text = str(value or "").strip() or CLIENT_PREFERENCE_AUTO
        self._selection = text
        if (
            text != CLIENT_PREFERENCE_AUTO
            and text in CLIENT_SOURCE_TOKENS
            and text not in self._rows
            and not self._candidate_sources
        ):
            # 后台候选尚未交付时，先显示已保存但尚不可用的来源。
            self._sync_candidates([])
            self._render_probe_rows()
            return
        key = self._key_for(text)
        for button in self._group.buttons():
            button.setChecked(str(button.property("adbKey") or "") == key)
        self._refresh_content()

    def set_busy(self, busy: bool) -> None:
        """识别期间只锁「重新识别」按钮。

        识别只影响信息展示：候选选择与自定义文件必须始终可用，否则冷启动偏慢时
        用户会被整卡锁死。
        """

        self._busy = busy
        self._action_button.setEnabled(not busy)
        for button in self._group.buttons():
            button.setEnabled(self._radio_enabled(button))
        self._refresh_content()

    def _radio_enabled(self, button: QAbstractButton) -> bool:
        key = str(button.property("adbKey") or "")
        if key in (CLIENT_PREFERENCE_AUTO, CUSTOM_KEY):
            return True
        if key not in self._candidate_sources:
            return False
        probe = self._probes.get(key)
        return bool(probe is not None and probe.executable)

    # ── 识别 ──────────────────────────────────────────────────────────

    def restart_detection(self) -> None:
        """客户端选择变更后废弃旧代回调，并重新读取清缓存后的实际执行路径。"""

        if self._shutdown_requested.is_set():
            return
        self._generation += 1
        self._cancel_detection_timeout()
        self._timed_out_generation = None
        self._effective_path = None
        self._effective_path_known = False
        self.set_busy(False)
        self.start_detection()

    def start_detection(self) -> None:
        """后台识别候选客户端；展开卡片或点击重新识别时调用。"""

        if self._busy or self._shutdown_requested.is_set():
            return
        self._generation += 1
        generation = self._generation
        self._timed_out_generation = None
        self.set_busy(True)
        task = _ProbeTask(
            generation,
            lambda: self._shutdown_requested.is_set() or generation != self._generation,
        )
        task.signals.effective_path_ready.connect(self._on_effective_path_ready)
        task.signals.candidates_ready.connect(self._on_candidates_ready)
        task.signals.progress.connect(self._on_probe_progress)
        task.signals.finished.connect(self._on_probes)
        task.signals.failed.connect(self._on_probe_failed)
        # 持有引用，避免 QRunnable 的 Python 包装在完成前被回收；结束时统一丢弃。
        self._tasks.add(task)
        task.signals.finished.connect(lambda *_args: self._tasks.discard(task))
        task.signals.failed.connect(lambda *_args: self._tasks.discard(task))
        self._detection_timer.start(DETECTION_TIMEOUT_MS)
        self._slow_timer.start(SLOW_DETECTION_MS)
        QThreadPool.globalInstance().start(task)

    def _cancel_detection_timeout(self) -> None:
        if self._detection_timer.isActive():
            self._detection_timer.stop()
        if self._slow_timer.isActive():
            self._slow_timer.stop()

    def _on_detection_slow(self) -> None:
        """探测超过三秒时说明仍在继续，不改变忙态和最终预算。"""

        if self._busy:
            self.card.contentLabel.setText(tr("识别耗时较长，仍在继续…"))

    def _on_detection_timeout(self) -> None:
        """识别超时兜底：退出忙态并允许重试，晚到结果仍会正常回填。"""

        if not self._busy:
            return
        self._cancel_detection_timeout()
        self._timed_out_generation = self._generation
        self.set_busy(False)
        self.card.contentLabel.setText(tr("识别超时，可重试"))
        self.card.contentLabel.setToolTip("")

    def _on_effective_path_ready(self, generation: int, path: str | None) -> None:
        """接收后台实际路径；旧代与超时后的结果不得覆盖当前选择或终态提示。"""

        if generation != self._generation:
            return
        self._effective_path = path
        self._effective_path_known = True
        if not self._busy and self._timed_out_generation != generation:
            self._refresh_content()

    def _on_candidates_ready(self, generation: int, candidates: list) -> None:
        if generation != self._generation:
            return
        timed_out = self._timed_out_generation == generation
        terminal_text = self.card.contentLabel.text() if timed_out else ""
        self._sync_candidates(candidates)
        paths = {candidate.source: candidate.path for candidate in candidates}
        self._probes = {
            source: probe for source, probe in self._probes.items()
            if source in paths and probe.path == paths[source]
        }
        self._render_probe_rows()
        if timed_out:
            self.card.contentLabel.setText(terminal_text)
            self.card.contentLabel.setToolTip("")
        if self._busy:
            budget = max(
                DETECTION_TIMEOUT_MS,
                len(candidates) * PROBE_TIMEOUT_MS + DETECTION_GRACE_MS,
            )
            self._detection_timer.start(budget)

    def _on_probe_progress(self, generation: int, probe: ClientProbe) -> None:
        if generation != self._generation:
            return
        self._probes[probe.source] = probe
        self._render_probe_rows()
        if self.isExpand:
            self._adjustViewSize()

    def _on_probes(self, generation: int, candidates: list, probes: list) -> None:
        if generation != self._generation:
            return
        timed_out = self._timed_out_generation == generation
        terminal_text = self.card.contentLabel.text() if timed_out else ""
        self._sync_candidates(candidates)
        self._probes = {probe.source: probe for probe in probes}
        self._render_probe_rows()
        self._cancel_detection_timeout()
        if not timed_out:
            self.set_busy(False)
        else:
            self.card.contentLabel.setText(terminal_text)
            self.card.contentLabel.setToolTip("")
        if self.isExpand:
            self._adjustViewSize()

    def _on_probe_failed(self, generation: int, reason: str) -> None:
        if generation != self._generation:
            return
        self._cancel_detection_timeout()
        if self._timed_out_generation == generation:
            return
        self.set_busy(False)
        self.card.contentLabel.setText(tr("识别失败：{reason}").format(reason=reason))
        self.card.contentLabel.setToolTip("")

    def apply_probes(self, probes: list) -> None:
        """用识别结果回填候选行；不可用与未设置的项保留并标注原因。"""

        self._cancel_detection_timeout()
        self._probes = {probe.source: probe for probe in probes}
        self._render_probe_rows()
        self.set_busy(False)
        if self.isExpand:
            self._adjustViewSize()

    def _render_probe_rows(self) -> None:
        """按当前累计结果刷新行，不改变忙态、计时器或标题终态。"""

        for source, (_row, _radio, detail) in self._rows.items():
            if source not in self._candidate_sources:
                detail.setText(tr(error_label(ERROR_MISSING)))
                continue
            probe = self._probes.get(source)
            if probe is None:
                detail.setText(tr("未检测到结果，可重新识别"))
                continue
            detail.setText(self._candidate_detail(probe))
        for button in self._group.buttons():
            button.setEnabled(self._radio_enabled(button))

    @staticmethod
    def _candidate_detail(probe: ClientProbe) -> str:
        path = shorten_path(probe.path)
        if probe.executable and probe.version:
            return tr("{version} · {path}").format(version=probe.version, path=path)
        return tr("{reason}：{path}").format(
            reason=tr(error_label(probe.error)), path=path or tr("（无路径）")
        )

    # ── 交互 ──────────────────────────────────────────────────────────

    def _on_radio_clicked(self, button) -> None:
        key = str(button.property("adbKey") or "")
        if key == CUSTOM_KEY and not self._custom_path:
            self.custom_requested.emit()
            return
        if key == CUSTOM_KEY:
            self.client_selected.emit(self._custom_path)
            return
        self.client_selected.emit(key)

    def _key_for(self, value: str) -> str:
        if value == CLIENT_PREFERENCE_AUTO:
            return CLIENT_PREFERENCE_AUTO
        if value in {"bundled", "runtime_cache"}:
            for source in ("bundled", "runtime_cache"):
                if source in self._candidate_sources:
                    return source
        if value in CLIENT_SOURCE_TOKENS:
            return value
        return CUSTOM_KEY

    def _refresh_content(self) -> None:
        self.card.contentLabel.setToolTip("")
        if self._busy:
            self.card.contentLabel.setText(tr("正在识别本地 ADB 环境…可继续选择"))
            return
        if self._selection == CLIENT_PREFERENCE_AUTO:
            summary = tr("{system} 下自动选择").format(system=self._host_system)
            if self._effective_path_known:
                summary += " · " + tr("当前：{client}").format(
                    client=self._effective_client_label(),
                )
                self.card.contentLabel.setToolTip(self._effective_path or "")
            self.card.contentLabel.setText(summary)
            return
        if self._key_for(self._selection) == CUSTOM_KEY:
            self.card.contentLabel.setText(
                tr("自定义 · {path}").format(path=self._custom_path or tr("未选择"))
            )
            return
        key = self._key_for(self._selection)
        probe = self._probes.get(key)
        label = tr(source_label(key))
        if probe is not None and probe.version:
            label = tr("{label} · {version}").format(label=label, version=probe.version)
        self.card.contentLabel.setText(label)

    def _effective_client_label(self) -> str:
        """摘要只复用同一路径的来源和版本；未展示的 SDK 或旧缓存路径直接显示路径。"""

        if not self._effective_path:
            return tr("未找到 ADB，请检查安装环境")
        effective = os.path.normcase(os.path.abspath(self._effective_path))
        for probe in self._probes.values():
            if os.path.normcase(os.path.abspath(probe.path)) != effective:
                continue
            label = tr(source_label(probe.source))
            if probe.executable and probe.version:
                label = tr("{label} · {version}").format(label=label, version=probe.version)
            return label
        return shorten_path(self._effective_path)

    def prepare_shutdown(self) -> None:
        """GUI 线程封闭探测准入并作废回调；线程池由应用关闭屏障等待。"""
        if self._shutdown_requested.is_set():
            return
        self._shutdown_requested.set()
        self._generation += 1
        self._timed_out_generation = None
        self._cancel_detection_timeout()
        self.set_busy(False)

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt 风格命名
        """直接关闭卡片与关闭主窗口共用同一探测取消边界。"""
        self.prepare_shutdown()
        super().closeEvent(event)

    def setExpand(self, isExpand: bool) -> None:  # noqa: N802 - Qt 风格命名
        """展开卡片时按需识别一次本地环境。"""

        first = isExpand and not self.isExpand
        super().setExpand(isExpand)
        if first and not self._probes:
            # 设置页可能已经预热过识别，命中缓存时不再重复探测。
            self.start_detection()

def _settings_row(
    parent: QWidget,
    group: QButtonGroup,
    key: str,
    title: str,
    detail: str,
    *,
    checked: bool = False,
    enabled: bool = True,
) -> QWidget:
    """构建一行单选设置项；标题与说明允许换行，避免长文案撑破卡片。"""

    row = _WrappingRow(parent)
    layout = QHBoxLayout(row)
    layout.setContentsMargins(48, 8, 48, 8)
    layout.setSpacing(12)
    radio = RadioButton(row)
    radio.setProperty("adbKey", key)
    radio.setChecked(checked)
    radio.setEnabled(enabled)
    column = QVBoxLayout()
    column.setSpacing(1)
    for label in (BodyLabel(title, row), CaptionLabel(detail, row)):
        label.setWordWrap(True)
        label.setMinimumWidth(0)
        label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        column.addWidget(label)
    layout.addWidget(radio)
    layout.addLayout(column, 1)
    row.setEnabled(enabled)
    group.addButton(radio)
    return row


class AdbEnvironmentSettingCard(_ContinuousExpandGroupSettingCard):
    """执行环境卡：折叠态显示检测结果并可重新检测，展开态选择执行模式。"""

    mode_requested = Signal(str)
    recheck_requested = Signal()

    MODES = (
        ("auto", "自动选择（推荐）", "按服务能力与测速结果选择设备列表与 Shell 的执行方式"),
        ("fast", "手动快速", "跳过测速偏好、优先 5037 直连，但仍需通过能力验证"),
        ("native", "手动原生", "全部启动 adb.exe 客户端，不使用直连"),
    )

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(FluentIcon.SYNC, tr("ADB 执行环境"), tr("正在检查执行环境"), parent)
        self._initial_status = self.contentLabel.text()
        self._mode = "auto"
        self._radios: dict[str, RadioButton] = {}
        self._titles: dict[str, str] = {}
        self._group = QButtonGroup(self)
        self._group.setExclusive(True)
        self._recheck_button = PushButton(tr("重新检测"), self)
        # 重新检测常驻折叠表头，窄窗移到状态下方时复用同一按钮。
        self.addWidget(self._recheck_button)
        row, column = self.card.hBoxLayout, self.card.vBoxLayout
        self._recheck_index = row.indexOf(self._recheck_button)
        # 原生表头把剩余宽度留空，改由文字列占满，避免宽窗也按窄列换行。
        for index in range(row.count()):
            if row.stretch(index):
                row.setStretch(index, 0)
        row.setStretchFactor(column, 1)
        for label in (self.titleLabel, self.contentLabel):
            label.setWordWrap(True)
            label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            column.setAlignment(label, Qt.AlignmentFlag.AlignVCenter)
        self.set_status(self.contentLabel.text())
        for key, title, detail in self.MODES:
            self._titles[key] = title
            row = _settings_row(
                self.view, self._group, key, tr(title), tr(detail), checked=key == "auto",
            )
            stored = row.findChild(RadioButton)
            if stored is not None:
                self._radios[key] = stored
            self.addGroupWidget(row)
        self._group.buttonClicked.connect(self._on_clicked)
        self._recheck_button.clicked.connect(self.recheck_requested.emit)

    @property
    def titleLabel(self):  # noqa: N802 - 沿用 SettingCard 命名
        """折叠态标题标签；沿用 SettingCard 命名，便于通用排版逻辑复用。"""

        return self.card.titleLabel

    @property
    def contentLabel(self):  # noqa: N802 - 沿用 SettingCard 命名
        """折叠态状态标签，供无障碍描述与测试读取。"""

        return self.card.contentLabel

    @property
    def button(self) -> PushButton:
        """返回尾部「重新检测」按钮。"""

        return self._recheck_button

    def set_status(self, text: str) -> None:
        """更新折叠态状态行；不改变当前执行模式。"""

        label = self.contentLabel
        label.setText(text)
        label.setToolTip(text)
        label.setAccessibleDescription(text)
        self.button.setAccessibleDescription(text)

    def reflow_header(self, width: int) -> None:
        """按设置页实际卡宽测量状态，不让状态更新打断展开动画。"""
        row, column = self.card.hBoxLayout, self.card.vBoxLayout
        button = self._recheck_button
        # 两个标签都不贡献最小宽度，扣掉图标、按钮和留白后即为同行文字宽度。
        row.invalidate()
        # 按同一行的宽度计算阈值，避免按钮换行后留白变化导致反复切换。
        reserved = row.minimumSize().width() - column.minimumSize().width()
        if column.indexOf(button) >= 0:
            reserved += button.sizeHint().width() + row.spacing()
        inline = width - reserved
        compact = inline < max(
            self.titleLabel.fontMetrics().horizontalAdvance(self.titleLabel.text()),
            self.contentLabel.fontMetrics().horizontalAdvance(self._initial_status),
        )
        if compact and row.indexOf(button) >= 0:
            row.removeWidget(button)
            column.addWidget(button, 0, Qt.AlignmentFlag.AlignRight)
        elif not compact and column.indexOf(button) >= 0:
            column.removeWidget(button)
            row.insertWidget(self._recheck_index, button, 0, Qt.AlignmentFlag.AlignRight)
        row.invalidate()
        text_width = max(1, width - row.minimumSize().width() + column.minimumSize().width())
        for label in (self.titleLabel, self.contentLabel):
            label.setMinimumHeight(0)
            label.setMaximumHeight(16_777_215)
            label.setFixedHeight(label.heightForWidth(text_width))
        column.invalidate()
        row.invalidate()
        height = max(70, row.minimumSize().height())
        header = self.card
        if height == header.height() and self.viewportMargins().top() == height:
            return
        header.setFixedHeight(height)
        self.setViewportMargins(0, height, 0, 0)
        if self.expandAni.state() != QAbstractAnimation.State.Stopped:
            self._onExpandValueChanged()
        elif self.isExpand:
            self._adjustViewSize()
        else:
            self.setFixedHeight(height)

    def set_recheck_enabled(self, enabled: bool) -> None:
        self._recheck_button.setEnabled(enabled)

    def mode(self) -> str:
        return self._mode

    def mode_button(self, mode: str) -> RadioButton | None:
        """返回指定模式的单选钮，供无障碍描述与测试定位。"""

        return self._radios.get(mode)

    def set_mode(self, mode: str) -> None:
        """同步当前模式；未知值回退自动，不覆盖状态行文案。"""

        text = mode if mode in self._radios else "auto"
        self._mode = text
        for key, radio in self._radios.items():
            radio.setChecked(key == text)

    def _on_clicked(self, button) -> None:
        key = str(button.property("adbKey") or "")
        if key and key != self._mode:
            self.mode_requested.emit(key)
