"""首页全宽横幅在主题、字体和滚动状态下的可观察布局契约。"""

from hashlib import sha256
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest
from PySide6.QtCore import (
    QAbstractAnimation,
    QCoreApplication,
    QEvent,
    QObject,
    QPoint,
    QPointF,
    QSize,
    Qt,
)
from PySide6.QtGui import QColor, QEnterEvent, QImage, QPainter, QPixmap, QRegion
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QLabel, QLayout, QWidget
from shiboken6 import isValid

from core.settings_manager import AppSettings
from gui.pages.fluent_pages import ActionCard, ActionCardView, HomePage
from gui.styles import BaseStyles
from gui.widgets.home_banner import HomeBanner
from models.device_store import DeviceStore
from tests.test_accessibility_contract import _contrast_ratio
from tests.test_main_window_layout import (
    _FakeScreen,
    _FakeScreenAdapter,
    _MainFrameSettings,
    build_main_frame,
)
from tests.test_navigation_rendering import _mica_content_color
from tests.test_navigation_rendering import theme_probe_frame as theme_probe_frame
from tests.ui_geometry_helpers import (
    activate_test_window,
    assert_scroll_target_reachable,
    mapped_rect,
    wait_for_stable_geometry,
    wait_until,
)
from utils.resource_path import resource_path


@pytest.fixture
def home_settings(monkeypatch, qt_application):
    values = {"font_family": "Microsoft YaHei", "ui_font_size": 12, "log_font_size": 9}
    monkeypatch.setattr(
        AppSettings, "instance", classmethod(lambda cls: SimpleNamespace(get=values.get))
    )
    BaseStyles.reload_from_settings()
    return values


def _frame(*, standalone=False):
    frame = SimpleNamespace(
        _on_nav_requested=Mock(),
        _request_device_refresh=Mock(),
        _open_workspace_feature=Mock(),
        _open_cmd=Mock(),
        _on_save_path_clicked=Mock(),
    )
    if not standalone:
        frame._global_device_bar = object()
    return frame


class _PaintObserver(QObject):
    def __init__(self, parent):
        super().__init__(parent)
        self.count = 0

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.Paint:
            self.count += 1
        return super().eventFilter(watched, event)


def test_home_banner_asset_preserves_reference_original():
    path = Path(resource_path("resources/images/gallery_header.png"))
    assert sha256(path.read_bytes()).hexdigest() == (
        "f372b0da602d18b8d8ed3c1c824eafc5522d80504842c31523836cb67867d0b9"
    )
    source = QImage(str(path))
    assert source.size() == QSize(1921, 1203)
    assert source.hasAlphaChannel()


@pytest.mark.parametrize("portrait", [False, True])
def test_custom_photo_uses_center_crop_and_restores_builtin_image(
    qt_application, home_settings, portrait,
):
    """宽图和竖图都保留正中央的取景比例；复原后同一位置恢复原始图案。"""
    source = QImage(60 if portrait else 180, 180 if portrait else 60, QImage.Format.Format_RGB32)
    source.fill(QColor("red"))
    painter = QPainter(source)
    if portrait:
        painter.fillRect(0, 60, 60, 30, QColor("lime"))
        painter.fillRect(0, 90, 60, 30, QColor("blue"))
    else:
        painter.fillRect(60, 0, 30, 60, QColor("lime"))
        painter.fillRect(90, 0, 30, 60, QColor("blue"))
    painter.end()
    content = QWidget()
    banner = HomeBanner(content)
    content.hide()
    banner.resize(96, 96)
    try:
        original = banner.grab().toImage()
        banner.set_custom_image(QPixmap.fromImage(source))
        custom = banner.grab().toImage()
        x, y = custom.width() // 2, custom.height() // 2
        start = custom.pixelColor(x, y // 3) if portrait else custom.pixelColor(x // 3, y)
        end = custom.pixelColor(x, y * 5 // 3) if portrait else custom.pixelColor(x * 5 // 3, y)
        assert start.green() > max(start.red(), start.blue())
        assert end.blue() > max(end.red(), end.green())
        assert banner.custom_image.size() == source.size()
        banner.set_custom_image(QPixmap())
        assert banner.custom_image.isNull()
        assert banner.grab().toImage() == original
    finally:
        banner.close()
        banner.deleteLater()


@pytest.mark.parametrize("theme", ["Light", "Dark"])
def test_home_banner_preserves_original_pixels_in_both_material_modes(
    qt_application, home_settings, monkeypatch, tmp_path, theme,
):
    """云母只改变透明区域的底色，不能冲淡原图中不透明的图案。"""
    BaseStyles.switch_theme(theme)
    source = QImage(16, 16, QImage.Format.Format_RGB32)
    source.fill(QColor("#5130A5"))
    image_path = tmp_path / "resources" / "images" / "gallery_header.png"
    image_path.parent.mkdir(parents=True)
    assert source.save(str(image_path))
    monkeypatch.setattr(import_module("utils.resource_path"), "_base_dir", lambda: str(tmp_path))
    host = QWidget()
    active = [False]
    host.isMicaEffectEnabled = lambda: active[0]
    host.setAutoFillBackground(True)
    content = QWidget()
    banner = HomeBanner(content, host)
    banner.setGeometry(0, 0, 180, 120)
    content.hide()
    host.resize(180, 120)
    host.show()
    try:
        for mica in (False, True, False, True):
            active[0] = mica
            colors = []
            for backdrop in (QColor("#DCE5EF"), QColor("#E8E2DC")):
                palette = host.palette()
                palette.setColor(host.backgroundRole(), backdrop)
                host.setPalette(palette)
                host.update()
                qt_application.processEvents()
                image = host.grab().toImage()
                scale = image.devicePixelRatio()
                colors.append(image.pixelColor(round(90 * scale), round(10 * scale)))
            assert colors == [QColor("#5130A5"), QColor("#5130A5")]
    finally:
        host.close()
        host.deleteLater()


@pytest.mark.parametrize("theme", ["Light", "Dark"])
def test_home_cards_follow_host_mica_without_losing_input_state(
    qt_application, home_settings, theme,
):
    """卡片按实际宿主低覆盖着色；开关材质不触发动作，鼠标和键盘入口保持。"""
    BaseStyles.switch_theme(theme)
    host = QWidget()
    active = [False]
    host.isMicaEffectEnabled = lambda: active[0]
    host.setAutoFillBackground(True)
    backdrop = QColor("#DCE5EF" if theme == "Light" else "#252B32")
    palette = host.palette()
    palette.setColor(host.backgroundRole(), backdrop)
    host.setPalette(palette)
    activated = Mock()
    card = ActionCard("", "示例", "输入和导航保持原状", activated, host)
    card.setGeometry(10, 10, 330, 100)
    host.resize(360, 150)
    host.show()
    try:
        activate_test_window(host)
        QTest.mouseMove(host.windowHandle(), QPoint(350, 140))
        for mica in (True, False, True):
            active[0] = mica
            host.update()
            qt_application.processEvents()
            wait_until(qt_application, lambda: (
                card.backgroundColorAni.state() == QAbstractAnimation.State.Stopped
            ))
            image = host.grab().toImage()
            scale = image.devicePixelRatio()
            actual = image.pixelColor(round(20 * scale), round(100 * scale))
            if mica and theme == "Light":
                assert actual == _mica_content_color(backdrop, "Light")
            elif not mica:
                native = QColor(255, 255, 255, 170 if theme == "Light" else 13)
                assert card.backgroundColor == native
            activated.assert_not_called()
        for switched_theme in ("Dark" if theme == "Light" else "Light", theme):
            BaseStyles.switch_theme(switched_theme)
            host.update()
            qt_application.processEvents()
            expected = QColor(255, 255, 255, 64 if switched_theme == "Light" else 13)
            wait_until(qt_application, lambda: (
                card.backgroundColorAni.state() == QAbstractAnimation.State.Stopped
                and card.backgroundColor == expected
            ))
            activated.assert_not_called()
        normal = card.backgroundColor
        QTest.mouseMove(host.windowHandle(), card.mapTo(host, QPoint(200, 80)))
        wait_until(qt_application, lambda: (
            card.backgroundColorAni.state() == QAbstractAnimation.State.Stopped and card.isHover
        ))
        hovered = card.backgroundColor
        assert hovered != normal
        QTest.mousePress(card, Qt.MouseButton.LeftButton, pos=QPoint(200, 80))
        wait_until(qt_application, lambda: (
            card.backgroundColorAni.state() == QAbstractAnimation.State.Stopped and card.isPressed
        ))
        assert card.backgroundColor != hovered
        QTest.mouseRelease(card, Qt.MouseButton.LeftButton, pos=QPoint(-1, -1))
        activated.assert_not_called()
        card.setFocus()
        QTest.keyClick(card, Qt.Key.Key_Return)
        activated.assert_called_once_with()
    finally:
        host.close()
        host.deleteLater()


@pytest.mark.parametrize("theme", ["Light", "Dark"])
@pytest.mark.parametrize("mica", [True, False])
def test_banner_cards_match_plain_cards_in_every_interaction_state(
    qt_application, home_settings, theme, mica,
):
    """横幅原图不改变卡片材质；明暗、交互及非云母回退均与下方卡片一致。"""
    BaseStyles.switch_theme(theme)
    host = QWidget()
    host.isMicaEffectEnabled = lambda: mica
    content = QWidget()
    banner = HomeBanner(content, host)
    content.hide()
    activated = Mock()
    cards = (
        ActionCard("", "标题", "说明", activated, banner),
        ActionCard("", "标题", "说明", activated, host),
    )
    cards[0].setGeometry(30, 30, 300, 100)
    cards[1].setGeometry(30, 210, 300, 100)
    banner.resize(360, 180)
    host.resize(400, 350)
    # 只采样卡片像素，隔离宿主系统在真实鼠标位置追加的 Enter 和 Leave。
    host.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
    host.show()
    qt_application.processEvents()
    alphas = (13, 21, 8) if theme == "Dark" else ((64, 40, 24) if mica else (170, 64, 64))
    surfaces = []
    try:
        point = QPoint(200, 80)
        for card in cards:
            # 按材质测试的方式投递真实进入和离开事件，避免 Cocoa 异步移动指针跨过采样点。
            QCoreApplication.sendEvent(card, QEvent(QEvent.Type.Leave))
            pixels = []
            for index, state in enumerate(("normal", "hover", "pressed")):
                if state == "hover":
                    QCoreApplication.sendEvent(card, QEnterEvent(
                        QPointF(point), QPointF(card.mapTo(host, point)),
                        QPointF(card.mapToGlobal(point)),
                    ))
                elif state == "pressed":
                    QTest.mousePress(card, Qt.MouseButton.LeftButton, pos=point)
                wait_until(qt_application, lambda: (
                    card.isHover == (state != "normal")
                    and card.backgroundColorAni.state() == QAbstractAnimation.State.Stopped
                ))
                assert card.isHover == (state != "normal"), (theme, mica, state)
                assert card.isPressed == (state == "pressed"), (theme, mica, state)
                expected = QColor(255, 255, 255, alphas[index])
                assert card.backgroundColor == expected, (theme, mica, state)
                image = QImage(card.size(), QImage.Format.Format_RGB32)
                image.fill(QColor("#425970"))
                card.render(image, QPoint(), QRegion(), QWidget.RenderFlag.DrawChildren)
                pixel = image.pixelColor(20, card.height() - 10)
                expected_image = QImage(1, 1, QImage.Format.Format_RGB32)
                expected_image.fill(QColor("#425970"))
                painter = QPainter(expected_image)
                painter.fillRect(expected_image.rect(), expected)
                painter.end()
                assert pixel == expected_image.pixelColor(0, 0)
                pixels.append(pixel)
            surfaces.append(pixels)
            QTest.mouseRelease(card, Qt.MouseButton.LeftButton, pos=QPoint(-1, -1))
        assert surfaces[0] == surfaces[1]
        activated.assert_not_called()
    finally:
        host.close()
        host.deleteLater()


@pytest.mark.parametrize("theme", ["Light", "Dark"])
@pytest.mark.parametrize("move_group", [False, True])
def test_action_card_keeps_shared_surface_when_reparented_in_same_window(
    qt_application, home_settings, theme, move_group,
):
    """同窗移入或移出横幅时，卡片及分组均保留共用轻透明底色。"""
    BaseStyles.switch_theme(theme)
    host = QWidget()
    host.isMicaEffectEnabled = lambda: True
    host.resize(800, 500)
    plain = QWidget(host)
    plain.setGeometry(0, 0, 360, 300)
    banner = HomeBanner(QWidget(), host)
    banner.setGeometry(380, 0, 360, 300)
    host.show()
    QTest.mouseMove(host, QPoint(790, 490))
    group = QWidget(plain)
    card = ActionCard("", "标题", "说明", lambda: None, group)
    card.resize(300, 100)
    group.resize(320, 120)
    group.show()
    card.show()
    moving = group if move_group else card
    generic = QColor(255, 255, 255, 64 if theme == "Light" else 13)
    try:
        assert not card.isHover
        assert card.backgroundColor == generic
        for parent in (banner, plain, banner):
            moving.setParent(parent)
            moving.show()
            qt_application.processEvents()
            assert not card.isHover
            assert card.backgroundColor == generic, (theme, move_group, parent)
    finally:
        host.close()
        host.deleteLater()


@pytest.mark.parametrize("theme", ["Light", "Dark"])
def test_home_initial_show_keeps_banner_and_workflow_cards_consistent(
    qt_application, home_settings, theme,
):
    """首页首显即保持上下卡片一致，不依赖 MainFrame 后续全局刷新。"""
    BaseStyles.switch_theme(theme)
    host = QWidget()
    host.isMicaEffectEnabled = lambda: True
    host.resize(1200, 800)
    host.show()
    QTest.mouseMove(host, QPoint(1190, 790))
    page = HomePage(_frame(), host)
    page.resize(900, 700)
    page.show()
    try:
        wait_for_stable_geometry(qt_application, (page, page.banner, *page.tool_cards.values()))
        expected = QColor(255, 255, 255, 64 if theme == "Light" else 13)
        banner_cards = page.banner.findChildren(ActionCard)
        assert set(banner_cards) == {
            page.tool_cards[key]
            for key in ("app_mgr", "file_explorer", "logcat", "performance", "cmd")
        }
        for card in banner_cards:
            assert not card.isHover
            assert card.backgroundColor == expected
        outside_card = page.tool_cards["save_path"]
        assert not outside_card.isHover
        assert outside_card.backgroundColor == QColor(255, 255, 255, 64 if theme == "Light" else 13)
    finally:
        host.close()
        host.deleteLater()


@pytest.mark.parametrize("scale", [1.0, 1.5, 2.0])
@pytest.mark.parametrize("height", [40, 120])
def test_home_banner_renders_original_pixels_at_device_resolution(
    qt_application, home_settings, monkeypatch, tmp_path, scale, height,
):
    """原图恰好覆盖设备像素时应保留逐列细节，不能先缩到逻辑像素再放大。"""
    source = QImage(round(128 * scale), round(height * scale), QImage.Format.Format_RGB32)
    for x in range(source.width()):
        for y in range(source.height()):
            source.setPixelColor(x, y, QColor("white" if (x + y) % 2 else "black"))
    image_path = tmp_path / "resources" / "images" / "gallery_header.png"
    image_path.parent.mkdir(parents=True)
    assert source.save(str(image_path))
    monkeypatch.setattr(import_module("utils.resource_path"), "_base_dir", lambda: str(tmp_path))
    content = QWidget()
    banner = HomeBanner(content)
    # 此处单独验证绘制，避免布局留白把 40px 测试画布撑到 64px。
    banner.layout().setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
    content.hide()
    banner.resize(128, height)
    rendered = QImage(
        source.width(), round(height * scale), QImage.Format.Format_ARGB32_Premultiplied,
    )
    rendered.setDevicePixelRatio(scale)
    rendered.fill(Qt.GlobalColor.transparent)
    banner.render(rendered, QPoint(), QRegion(), QWidget.RenderFlag.DrawWindowBackground)
    assert banner.size() == QSize(128, height)
    assert rendered.convertToFormat(QImage.Format.Format_RGB32) == source
    banner.deleteLater()


@pytest.mark.parametrize("scale", [1.0, 1.5, 2.0])
@pytest.mark.parametrize("height", [40, 120])
def test_home_banner_keeps_all_image_landmarks_when_aspect_ratio_changes(
    qt_application, home_settings, monkeypatch, tmp_path, scale, height,
):
    """参考横幅完整映射原图；不同长宽比下四个象限都不能被裁掉或留空。"""
    source = QImage(256, 160, QImage.Format.Format_RGB32)
    colors = (QColor("red"), QColor("green"), QColor("blue"), QColor("yellow"))
    for y in range(source.height()):
        for x in range(source.width()):
            source.setPixelColor(x, y, colors[(y >= 80) * 2 + (x >= 128)])
    image_path = tmp_path / "resources" / "images" / "gallery_header.png"
    image_path.parent.mkdir(parents=True)
    assert source.save(str(image_path))
    monkeypatch.setattr(import_module("utils.resource_path"), "_base_dir", lambda: str(tmp_path))
    content = QWidget()
    banner = HomeBanner(content)
    banner.layout().setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
    content.hide()
    banner.resize(128, height)
    rendered = QImage(
        round(128 * scale), round(height * scale), QImage.Format.Format_ARGB32_Premultiplied,
    )
    rendered.setDevicePixelRatio(scale)
    rendered.fill(Qt.GlobalColor.transparent)
    banner.render(rendered, QPoint(), QRegion(), QWidget.RenderFlag.DrawWindowBackground)
    assert banner.size() == QSize(128, height)
    for index, (x, y) in enumerate(((.1, .1), (.9, .1), (.1, .9), (.9, .9))):
        assert rendered.pixelColor(
            round(rendered.width() * x), round(rendered.height() * y),
        ) == colors[index]
    banner.deleteLater()


@pytest.mark.parametrize("width,font_size", [(1220, 12), (640, 12), (420, 22), (300, 22)])
def test_home_banner_spans_page_and_keeps_wrapped_cards_inside(
    qt_application, home_settings, width, font_size,
):
    home_settings["ui_font_size"] = font_size
    BaseStyles.reload_from_settings()
    page = HomePage(_frame())
    page.resize(width, 650)
    page.show()
    banner = page.banner
    cards = page.banner.findChildren(ActionCard)
    wait_for_stable_geometry(qt_application, (page, banner, *cards))

    assert mapped_rect(banner, page.viewport()).topLeft() == QPoint(0, 0)
    assert banner.width() == page.viewport().width()
    assert page.horizontalScrollBar().maximum() == 0
    tools = banner.findChild(ActionCardView)
    assert mapped_rect(tools, banner).topLeft() == QPoint(20, 16)
    assert not any(label.text() == "ADBLab" for label in page.findChildren(QLabel))
    first_row = [card for card in cards if card.y() == cards[0].y()]
    assert min(mapped_rect(card, banner).left() for card in cards) == 20
    row_right = max(mapped_rect(card, banner).right() for card in first_row)
    assert 20 <= banner.width() - row_right - 1 <= 24
    for card in cards:
        assert banner.rect().contains(mapped_rect(card, banner))
        for label in (card.title_label, card.content_label):
            assert label.height() >= label.heightForWidth(label.width())
            assert card.rect().contains(mapped_rect(label, card))
        assert_scroll_target_reachable(page, card)

    workspace = next(
        group for group in page.findChildren(ActionCardView)
        if not banner.isAncestorOf(group)
    )
    workspace_cards = workspace.findChildren(ActionCard)
    assert page.tool_cards["save_path"] in workspace_cards
    assert workspace_cards[-1] is page.tool_cards["save_path"]
    assert not banner.isAncestorOf(page.tool_cards["save_path"])
    assert min(mapped_rect(card, page.widget()).left() for card in workspace_cards) == 20
    assert_scroll_target_reachable(page, workspace_cards[-1])


def test_home_banner_height_follows_width_and_scrolls_with_page(
    qt_application, home_settings,
):
    page = HomePage(_frame())
    page.resize(1220, 920)
    page.show()
    cards = list(page.tool_cards.values())
    wait_for_stable_geometry(qt_application, (page, page.banner, *cards))
    wide_height = page.banner.height()
    assert page.verticalScrollBar().maximum() == 0

    page.resize(420, 550)
    wait_until(qt_application, lambda: page.banner.height() > wide_height)
    assert page.verticalScrollBar().maximum() > 100
    page.verticalScrollBar().setValue(100)
    assert page.banner.mapTo(page.viewport(), QPoint()).y() == -100
    assert_scroll_target_reachable(page, cards[-1])

    page.resize(1220, 920)
    wait_until(qt_application, lambda: page.verticalScrollBar().maximum() == 0)
    assert page.banner.height() == wide_height


def test_home_banner_font_change_preserves_shortcut_focus_and_routes(
    qt_application, home_settings,
):
    frame = _frame()
    page = HomePage(frame)
    page.resize(420, 650)
    page.show()
    cards = dict(page.tool_cards)
    activate_test_window(page)
    page.tool_cards["file_explorer"].setFocus()
    wait_until(qt_application, cards["file_explorer"].hasFocus)
    previous_height = page.banner.height()
    home_settings["ui_font_size"] = 22
    BaseStyles.reload_from_settings()
    wait_until(qt_application, lambda: page.banner.height() > previous_height)
    assert page.tool_cards == cards
    assert cards["file_explorer"].hasFocus()
    tools = page.banner.findChild(ActionCardView)
    assert tools.title_label.font().pointSizeF() == 22
    for card in cards.values():
        assert_scroll_target_reachable(page, card)
        card.setFocus()
        QTest.keyClick(card, Qt.Key.Key_Return)
    assert frame._open_workspace_feature.call_args_list == [
        call("apps", "manager"),
        call("devices", "files"),
        call("system", "logcat"),
        call("system", "performance"),
    ]
    frame._open_cmd.assert_called_once_with()
    frame._on_save_path_clicked.assert_called_once_with()


def test_home_standalone_device_context_retains_inner_spacing_and_actions(
    qt_application, home_settings,
):
    frame = _frame(standalone=True)
    page = HomePage(frame)
    page.set_device_context([], [], "empty")
    page.resize(820, 700)
    page.show()
    wait_for_stable_geometry(qt_application, (page, page.device_context))
    assert page.device_context.isVisibleTo(page)
    assert mapped_rect(page.device_context, page.widget()).left() == 20
    assert page.widget().width() - mapped_rect(page.device_context, page.widget()).right() - 1 == 20
    page.device_context.manage_button.click()
    frame._on_nav_requested.assert_called_once_with("devices")


def test_light_home_banner_softens_dark_images_and_restores_dark_theme(
    qt_application, home_settings, tmp_path, monkeypatch,
):
    """用全黑背景覆盖极端情况，浅色时仍能阅读，深色时保留原图。"""
    image = QImage(32, 32, QImage.Format.Format_RGB32)
    image.fill(Qt.GlobalColor.black)
    path = tmp_path / "background.png"
    assert image.save(str(path))
    monkeypatch.setattr("gui.widgets.home_banner.resource_path", lambda _: str(path))
    page = HomePage(_frame())
    page.resize(860, 700)
    page.show()
    try:
        wait_for_stable_geometry(qt_application, (page, page.banner))
        for theme in ("Light", "Dark", "Light"):
            BaseStyles.switch_theme(theme)
            qt_application.processEvents()
            rendered = page.banner.grab().toImage()
            # 左边距没有卡片覆盖，文字只依赖背景本身也须清晰。
            background = rendered.pixelColor(round(10 * rendered.devicePixelRatio()), 2)
            if theme == "Dark":
                assert background == QColor("black")
            else:
                text = BaseStyles.color("TEXT_SECONDARY")
                assert _contrast_ratio(text, background.name()) >= 4.5
                assert background.lightness() < BaseStyles.get_color("CONTENT_BG").lightness()
    finally:
        page.close()
        page.deleteLater()


def test_home_banner_repaints_for_theme_preserves_image_colors_and_survives_destruction(
    qt_application, home_settings,
):
    original_accent = BaseStyles.accent_color()
    page = HomePage(_frame())
    page.resize(900, 700)
    page.show()
    banner = page.banner
    wait_for_stable_geometry(qt_application, (page, banner))
    observer = _PaintObserver(banner)
    banner.installEventFilter(observer)
    try:
        BaseStyles.switch_theme("Light")
        light_pixel = banner.grab().toImage().pixelColor(banner.width() - 20, 12)
        paint_count = observer.count
        BaseStyles.switch_theme("Dark")
        wait_until(qt_application, lambda: observer.count > paint_count)
        dark_pixel = banner.grab().toImage().pixelColor(banner.width() - 20, 12)
        assert light_pixel != dark_pixel
        BaseStyles.set_accent_color("#bd3068")
        qt_application.processEvents()
        accent_pixel = banner.grab().toImage().pixelColor(banner.width() - 20, 12)
        assert accent_pixel == dark_pixel
        banner.set_top_left_radius(10)
        rounded = banner.grab().toImage()
        banner.set_top_left_radius(0)
        square = banner.grab().toImage()
        assert rounded.pixelColor(0, 0) != square.pixelColor(0, 0)
        assert rounded.pixelColor(banner.width() - 1, 0) == square.pixelColor(banner.width() - 1, 0)
        page.close()
        page.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        assert not isValid(banner)
        BaseStyles.switch_theme("Light")
        BaseStyles.set_accent_color(original_accent)
        BaseStyles.ui_font_changed.emit(BaseStyles.current_font_config())
        qt_application.processEvents()
    finally:
        BaseStyles.set_accent_color(original_accent)


def test_home_banner_uses_resolved_dark_palette_when_following_system(
    qt_application, home_settings, monkeypatch,
):
    BaseStyles.switch_theme("Dark")
    page = HomePage(_frame())
    page.resize(900, 700)
    page.show()
    wait_for_stable_geometry(qt_application, (page, page.banner))
    explicit_dark = page.banner.grab().toImage().pixelColor(20, 12)
    monkeypatch.setattr("gui.styles.theme._theme_mode", "System")
    assert BaseStyles.resolved_theme() == "Dark"
    system_dark = page.banner.grab().toImage().pixelColor(20, 12)
    assert system_dark == explicit_dark


@pytest.mark.usefixtures("isolated_settings_client_detection")
def test_main_window_settings_default_pattern_follows_home_banner_after_resize(
    qt_application, theme_probe_frame, tmp_path, monkeypatch,
):
    """同窗下比较真实首页与设置页的图案边界，包括停留在设置页时的缩放。"""
    source = QImage(120, 90, QImage.Format.Format_RGB32)
    source.fill(Qt.GlobalColor.red)
    painter = QPainter(source)
    painter.fillRect(0, 30, 120, 30, QColor("lime"))
    painter.fillRect(0, 60, 120, 30, QColor("blue"))
    painter.end()
    marker = tmp_path / "landmarks.png"
    assert source.save(str(marker))
    monkeypatch.setattr("gui.widgets.home_banner.resource_path", lambda _: str(marker))
    frame = theme_probe_frame("Dark", False, width=1120)
    settings, home = frame._settings_page, frame._home_page

    def open_page(name):
        frame._on_nav_requested(name)
        wait_until(qt_application, lambda: (
            frame._page_transition.animation.state() == QAbstractAnimation.State.Stopped
        ))

    for width, height, font_size in ((1320, 800, 12), (860, 840, 22), (860, 500, 22)):
        open_page("settings")
        frame.resize(width, height)
        settings.ui_size_card.combo_box.setCurrentText(str(font_size))
        assert settings.save_card.titleLabel.font().pointSizeF() == font_size
        # 跨过导航断点时，动画开始前也会处于停止态。等宽度决策和最终布局提交后再取样。
        wait_until(qt_application, lambda: (
            not frame._navigation_layout_timer.isActive()
            and frame.navigationInterface.panel.expandAni.state()
            == QAbstractAnimation.State.Stopped
            and not frame._navigation_reflow_timer.isActive()
            and not frame._workspace_constraint_refresh_timer.isActive()
        ))
        wait_for_stable_geometry(qt_application, (frame, settings, settings.viewport()))
        viewport = settings.viewport()
        actual = viewport.grab().toImage().scaled(viewport.size())
        open_page("home")
        wait_for_stable_geometry(qt_application, (home, home.viewport(), home.banner))
        expected = home.viewport().grab().toImage().scaled(home.viewport().size())
        assert expected.width() == actual.width()
        # 两侧留白没有卡片遮挡；单独比颜色通道可容许设置页沿用阅读用透明度。
        visible_bands = set()
        for y in range(10, min(home.banner.height(), expected.height(), actual.height()), 5):
            reference = expected.pixelColor(16, y).getRgb()[:3]
            if max(reference) - sorted(reference)[1] < 40:
                continue
            sample = actual.pixelColor(16, y).getRgb()[:3]
            assert max(sample) - sorted(sample)[1] > 8, (width, height, y, sample)
            band = reference.index(max(reference))
            visible_bands.add(band)
            assert sample.index(max(sample)) == band, (
                width, height, home.banner.height(), y, sample, reference,
            )
        assert len(visible_bands) >= 2
        if actual.height() > home.banner.height() + 10:
            below = actual.pixelColor(16, home.banner.height() + 8).getRgb()[:3]
            assert max(below) - min(below) < 8


def test_main_window_home_retains_all_shortcuts_after_hidden_resize_and_theme_change(
    qt_application, monkeypatch,
):
    settings = _MainFrameSettings()
    settings.values.update(theme="Light", mica_enabled=False)
    monkeypatch.setattr(AppSettings, "instance", classmethod(lambda cls: settings))
    monkeypatch.setattr(DeviceStore, "get_basic_devices_info", lambda: [])
    monkeypatch.setattr(DeviceStore, "get_full_devices_info", lambda devices: [])
    frame = build_main_frame(
        settings=settings,
        screen_adapter=_FakeScreenAdapter(_FakeScreen("test", QSize(1920, 1080))),
    )
    try:
        frame.show()
        for theme in ("Light", "Dark"):
            BaseStyles.switch_theme(theme)
            for width in (1120, 860, 1120):
                frame._on_nav_requested("settings")
                frame.resize(width, 720)
                wait_until(
                    qt_application,
                    lambda: frame._page_transition.animation.state()
                    == QAbstractAnimation.State.Stopped,
                )
                frame._on_nav_requested("home")
                wait_until(
                    qt_application,
                    lambda: frame._page_transition.animation.state()
                    == QAbstractAnimation.State.Stopped
                    and frame.navigationInterface.panel.expandAni.state()
                    == QAbstractAnimation.State.Stopped,
                )
                page = frame._home_page
                cards = page.banner.findChildren(ActionCard)
                wait_for_stable_geometry(qt_application, (frame, page, page.banner, *cards))
                for card in cards:
                    assert page.banner.rect().contains(mapped_rect(card, page.banner)), (
                        theme, width, card.accessibleName(), page.banner.geometry(),
                        mapped_rect(card, page.banner),
                    )
                    assert_scroll_target_reachable(page, card)
    finally:
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()


@pytest.mark.parametrize("theme", ["Light", "Dark"])
def test_home_viewport_keeps_mica_corner_clear_while_content_scrolls_and_resizes(
    qt_application, monkeypatch, theme,
):
    settings = _MainFrameSettings()
    settings.values.update(
        theme=theme, mica_enabled=True, window_width=860, window_height=500,
    )
    monkeypatch.setattr(AppSettings, "instance", classmethod(lambda cls: settings))
    monkeypatch.setattr(DeviceStore, "get_basic_devices_info", lambda: [])
    monkeypatch.setattr(DeviceStore, "get_full_devices_info", lambda devices: [])
    frame = build_main_frame(
        settings=settings,
        screen_adapter=_FakeScreenAdapter(_FakeScreen("test", QSize(1920, 1080))),
    )
    backdrop = QColor("#315879")
    original_background = frame._normalBackgroundColor
    monkeypatch.setattr(
        frame, "_normalBackgroundColor",
        lambda: backdrop if frame._has_translucent_chrome() else original_background(),
    )
    try:
        frame.show()
        frame._on_nav_requested("home")
        BaseStyles.switch_theme(theme)
        page = frame._home_page
        for width in (860, 1120, 860):
            frame.resize(width, 500)
            wait_until(
                qt_application,
                lambda: frame.navigationInterface.panel.expandAni.state()
                == QAbstractAnimation.State.Stopped,
            )
            wait_for_stable_geometry(
                qt_application, (frame, page, page.banner, *page.tool_cards.values()),
            )
            assert page.viewport().mask().boundingRect() == page.viewport().rect()
            assert page.viewport().mask().contains(QPoint(page.viewport().width() - 1, 0))
            frame.backgroundColorAni.stop()
            frame.setBackgroundColor(backdrop)
            for scroll in (0, 50, page.verticalScrollBar().maximum()):
                page.verticalScrollBar().setValue(scroll)
                qt_application.processEvents()
                image = frame.grab().toImage()
                point = page.viewport().mapTo(frame, QPoint(0, 0))
                scale = image.devicePixelRatio()
                corner = image.pixelColor(round(point.x() * scale), round(point.y() * scale))
                assert corner == backdrop, (theme, width, scroll, corner.name())

        frame.setMicaEffectEnabled(False)
        qt_application.processEvents()
        assert page.viewport().mask().boundingRect() == page.viewport().rect()
        assert not page.viewport().mask().contains(QPoint(0, 0))
        page.verticalScrollBar().setValue(50)
        point = page.viewport().mapTo(frame, QPoint())
        image = frame.grab().toImage()
        scale = image.devicePixelRatio()
        corner = image.pixelColor(round(point.x() * scale), round(point.y() * scale))
        assert corner != backdrop

        frame.setMicaEffectEnabled(True)
        frame.backgroundColorAni.stop()
        frame.setBackgroundColor(backdrop)
        qt_application.processEvents()
        point = page.viewport().mapTo(frame, QPoint())
        image = frame.grab().toImage()
        scale = image.devicePixelRatio()
        corner = image.pixelColor(round(point.x() * scale), round(point.y() * scale))
        assert corner == backdrop
    finally:
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()
