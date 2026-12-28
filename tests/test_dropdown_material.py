"""验证项目下拉保留原生状态底板，并从真实父层接收材质。"""

import pytest
from PySide6.QtCore import QAbstractAnimation, QCoreApplication, QEvent, QPoint, Qt
from PySide6.QtGui import QColor, QCursor, QImage, QPainter, QRegion
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget
from qfluentwidgets import ComboBox, EditableComboBox
from shiboken6 import isValid

from gui.styles import BaseStyles
from gui.styles.fluent import configure_fluent_control
from gui.widgets.preset_spin_box import StrictIntComboBox
from tests.test_navigation_rendering import _navigation_background_pixel
from tests.test_navigation_rendering import controlled_mica_backend as controlled_mica_backend
from tests.test_navigation_rendering import theme_probe_frame as theme_probe_frame
from tests.ui_geometry_helpers import activate_test_window, wait_until

pytestmark = pytest.mark.ui

_BACKDROPS = (QColor("#245884"), QColor("#99522f"))


class _PaintedHost(QWidget):
    def __init__(self):
        super().__init__()
        self.backdrop = _BACKDROPS[0]
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), self.backdrop)


def _make_field(kind, parent):
    if kind == "strict":
        field = StrictIntComboBox(1, 100, 30, presets=(10, 30, 60), parent=parent)
    else:
        field = (ComboBox if kind == "combo" else EditableComboBox)(parent)
        field.addItems(["10", "30", "60"])
        field.setCurrentIndex(1)
    for index in range(3):
        field.setItemData(index, f"option-{index}")
    return field


def _pixel(owner, widget, point=None):
    # 在完整父层合成图上取样，避免单独 grab 子控件丢失祖先底色。
    point = point or QPoint(widget.width() * 2 // 3, widget.height() // 2)
    point = widget.mapTo(owner, point)
    image = owner.grab().toImage()
    scale = image.devicePixelRatio()
    return image.pixelColor(round(point.x() * scale), round(point.y() * scale))


def _distance(first, second):
    return max(abs(a - b) for a, b in zip(first.getRgb()[:3], second.getRgb()[:3]))


def _show_state(app, owner, field, state):
    def wait_for_state(predicate):
        try:
            wait_until(app, predicate)
        except AssertionError as error:
            point = field.mapToGlobal(field.rect().center())
            # 全量顺序中的 Popup/模态窗口可能接管指针；失败时保留真实目标，
            # 不靠清除弹层或伪造 underMouse 状态绕过原生交互契约。
            context = {
                "state": state,
                "field": repr(field),
                "field_visible": field.isVisible(),
                "field_under_mouse": field.underMouse(),
                "field_has_focus": field.hasFocus(),
                "target_global": point.toTuple(),
                "widget_at_target": repr(QApplication.widgetAt(point)),
                "active_window": repr(app.activeWindow()),
                "active_popup": repr(app.activePopupWidget()),
                "active_modal": repr(app.activeModalWidget()),
            }
            raise AssertionError(f"dropdown state was not reached: {context}") from error

    field.setEnabled(True)
    owner.setFocus(Qt.FocusReason.OtherFocusReason)
    # 通过同一个原生窗口投递移动，确保先离开旧目标，再由 Qt 命中真实子控件。
    window = owner.windowHandle()
    QTest.mouseMove(window, QPoint(owner.width() - 2, owner.height() - 2))
    wait_for_state(lambda: not field.underMouse())
    if state == "hover":
        target = field.mapTo(owner, field.rect().center())
        assert owner.childAt(target) is field
        QTest.mouseMove(window, target)
        wait_for_state(field.underMouse)
    elif state == "focus":
        field.setFocus(Qt.FocusReason.TabFocusReason)
        wait_for_state(field.hasFocus)
    elif state == "disabled":
        field.setEnabled(False)
    app.processEvents()
    # Windows 鼠标离开事件可能晚于 setFocus；只比较相同 hover 状态的实绘结果。
    wait_for_state(lambda: field.underMouse() == (state == "hover"))


@pytest.mark.parametrize("theme", ["Light", "Dark"])
@pytest.mark.parametrize("kind", ["combo", "editable", "strict"])
def test_project_dropdown_preserves_reference_background_in_each_state(
    qt_application, theme, kind,
):
    """项目字体/焦点配置不得把原生半透明底板改成实色或全透明。"""
    BaseStyles.switch_theme(theme)
    owner = _PaintedHost()
    layout = QVBoxLayout(owner)
    reference = _make_field(kind, owner)
    configured = configure_fluent_control(_make_field(kind, owner))
    for field in (reference, configured):
        field.setFixedSize(300, 44)
        layout.addWidget(field)
    owner.resize(340, 160)
    owner.show()
    activate_test_window(owner)
    original = (configured.currentIndex(), configured.currentText(), configured.currentData())
    index_changed = QSignalSpy(configured.currentIndexChanged)
    text_changed = QSignalSpy(configured.currentTextChanged)
    try:
        # Cocoa 切换焦点或启用状态时会按真实指针位置重算悬停。只移动测试窗口，
        # 避免桌面指针盖住取样控件，悬停仍由下方的窗口命中测试产生。
        if QApplication.platformName() == "cocoa":
            cursor = QCursor.pos()
            bounds = owner.screen().availableGeometry()
            if owner.geometry().contains(cursor) and bounds.width() > 2 * owner.width():
                left = (bounds.left() if cursor.x() > bounds.center().x()
                        else bounds.right() - owner.width() + 1)
                owner.move(left, owner.y())
                wait_until(qt_application, lambda: not owner.geometry().contains(cursor))
        # 相邻窗口可能同位，先移到另一处留白，避免首个同坐标移动被合并。
        QTest.mouseMove(owner.windowHandle(), QPoint(owner.width() - 2, 2))
        for state in ("normal", "hover", "focus", "disabled"):
            colors = []
            for field in (reference, configured):
                _show_state(qt_application, owner, field, state)
                samples = []
                for backdrop in _BACKDROPS:
                    owner.backdrop = backdrop
                    owner.update()
                    samples.append(_pixel(owner, field))
                colors.append(samples)
            for native, project in zip(*colors):
                assert _distance(native, project) <= 2, (kind, theme, state, colors)
            if state == "focus" and theme == "Light" and kind != "combo":
                assert colors[1] == [QColor("white"), QColor("white")]
            else:
                # 两种底色都应可见，同时保留控件自身的状态遮罩。
                assert _distance(*colors[1]) >= 20, (kind, theme, state, colors[1])
                assert all(
                    _distance(actual, backdrop) >= 3
                    for actual, backdrop in zip(colors[1], _BACKDROPS)
                ), (kind, theme, state, colors[1])
        assert (
            configured.currentIndex(), configured.currentText(), configured.currentData()
        ) == original
        assert index_changed.count() == text_changed.count() == 0
        if kind == "strict":
            assert configured.value() == 30
    finally:
        owner.close()
        owner.deleteLater()


@pytest.mark.parametrize("theme", ["Light", "Dark"])
@pytest.mark.parametrize("kind", ["combo", "editable", "strict"])
def test_dropdown_popup_keeps_readable_surface_and_enabled_selection(
    qt_application, theme, kind,
):
    """独立 popup 保留实色底板，禁用项不能选中，有效项仍只提交一次。"""
    BaseStyles.switch_theme(theme)
    owner = _PaintedHost()
    field = configure_fluent_control(_make_field(kind, owner))
    field.setItemEnabled(0, False)
    field.setFixedWidth(300)
    QVBoxLayout(owner).addWidget(field)
    owner.resize(340, 100)
    owner.show()
    changed = QSignalSpy(field.currentIndexChanged)
    activated = QSignalSpy(field.activated)
    try:
        button = field if kind == "combo" else field.dropButton
        QTest.mouseClick(button, Qt.MouseButton.LeftButton)
        wait_until(qt_application, lambda: field.dropMenu is not None)
        menu = field.dropMenu
        wait_until(
            qt_application,
            lambda: menu.isVisible()
            and menu.aniManager.ani.state() == QAbstractAnimation.State.Stopped,
        )
        QTest.mouseMove(owner, QPoint(2, 2))
        expected = QColor("#f9f9f9" if theme == "Light" else "#2b2b2b")
        # 列表两侧留白不包含选中/hover 高亮；透明 viewport 会在此暴露出来。
        assert _pixel(menu, menu.view.viewport(), QPoint(1, 8)) == expected
        assert menu.view.item(1).isSelected()
        disabled = menu.view.item(0)
        QTest.mouseClick(
            menu.view.viewport(), Qt.MouseButton.LeftButton,
            pos=menu.view.visualItemRect(disabled).center(),
        )
        assert field.currentIndex() == 1
        assert changed.count() == activated.count() == 0
        assert menu.isVisible()

        selected = menu.view.item(2)
        QTest.mouseClick(
            menu.view.viewport(), Qt.MouseButton.LeftButton,
            pos=menu.view.visualItemRect(selected).center(),
        )
        assert field.currentText() == "60"
        assert field.currentData() == "option-2"
        assert changed.count() == activated.count() == 1
        if kind == "strict":
            assert field.value() == 60
        destroyed = QSignalSpy(menu.destroyed)
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        assert destroyed.count() == 1
        assert not isValid(menu) and isValid(field)
    finally:
        if field.dropMenu is not None and isValid(field.dropMenu):
            field.dropMenu.close()
        owner.close()
        owner.deleteLater()


@pytest.mark.parametrize("theme", ["Light", "Dark"])
@pytest.mark.parametrize("kind", ["combo", "editable", "strict"])
@pytest.mark.parametrize("close_owner", [False, True], ids=["close-menu", "destroy-owner"])
def test_dropdown_popup_releases_focus_before_menu_or_owner_destruction(
    qt_application, theme, kind, close_owner,
):
    BaseStyles.switch_theme(theme)
    owner = _PaintedHost()
    field = configure_fluent_control(_make_field(kind, owner))
    # 重复配置仍须保留真实下拉交互和单次提交语义。
    configure_fluent_control(field)
    QVBoxLayout(owner).addWidget(field)
    owner.show()
    original = field.currentIndex()
    changed = QSignalSpy(field.currentIndexChanged)
    button = field if kind == "combo" else field.dropButton
    QTest.mouseClick(button, Qt.MouseButton.LeftButton)
    menu = field.dropMenu
    wait_until(qt_application, lambda: menu.isVisible())
    menu.view.setFocus(Qt.FocusReason.TabFocusReason)
    wait_until(qt_application, menu.view.hasFocus)
    focus_on_destruction = []
    menu.destroyed.connect(lambda: focus_on_destruction.append(menu.view.hasFocus()))

    if close_owner:
        owner.deleteLater()
    else:
        menu.close()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    assert focus_on_destruction == [False]
    assert not isValid(menu)
    assert changed.count() == 0
    if close_owner:
        assert not isValid(owner) and not isValid(field)
    else:
        assert isValid(field) and field.currentIndex() == original


@pytest.mark.parametrize("theme", ["Light", "Dark"])
def test_settings_dropdown_inherits_shell_material_without_selection_changes(
    qt_application, monkeypatch, theme_probe_frame, controlled_mica_backend, theme,
):
    """真实设置下拉透出卡片底色，窗后材质只改变外框；切换不重建下拉或提交配置值。"""
    monkeypatch.setattr(
        "gui.widgets.adb_client_card.AdbClientSettingCard.start_detection", lambda _self: None,
    )
    frame = theme_probe_frame(theme, False)

    frame._on_nav_requested("settings")
    wait_until(
        qt_application,
        lambda: frame._page_transition.animation.state() == QAbstractAnimation.State.Stopped,
    )
    card = frame._settings_page.log_lines_card
    field = card.combo_box
    frame._settings_page.ensureWidgetVisible(field)
    wait_until(qt_application, lambda: field.isVisibleTo(frame))
    QTest.mouseMove(frame.windowHandle(), frame.titleBar.mapTo(frame, QPoint(5, 5)))
    field.clearFocus()
    wait_until(qt_application, lambda: not field.underMouse() and not field.hasFocus())
    original = (field.currentIndex(), field.currentText(), field.currentData())
    changed = QSignalSpy(field.currentIndexChanged)
    text_changed = QSignalSpy(field.currentTextChanged)
    sample = QPoint(field.width() // 2, 5)
    opaque = _pixel(frame, field, sample)

    colors = []
    for backdrop in _BACKDROPS:
        frame.setMicaEffectEnabled(True)
        frame.backgroundColorAni.stop()
        frame.setBackgroundColor(backdrop)
        assert frame.isMicaEffectEnabled()
        assert _navigation_background_pixel(frame) == backdrop
        assert _pixel(frame, field, sample) == opaque
        # 正文固定为主题底色。直接合成真实设置卡片，单独验证下拉仍能透出局部底板。
        image = QImage(card.size(), QImage.Format.Format_RGB32)
        image.fill(backdrop)
        card.render(image, QPoint(), QRegion(), QWidget.RenderFlag.DrawChildren)
        colors.append(image.pixelColor(field.mapTo(card, sample)))
    assert _distance(*colors) >= 4, (theme, colors)
    assert colors[0] != opaque
    frame.setMicaEffectEnabled(False)
    frame.backgroundColorAni.stop()
    assert not frame.isMicaEffectEnabled()
    assert _distance(_pixel(frame, field, sample), opaque) <= 2
    assert card.combo_box is field
    assert (field.currentIndex(), field.currentText(), field.currentData()) == original
    assert changed.count() == text_changed.count() == 0
