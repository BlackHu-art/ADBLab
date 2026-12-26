"""验证按钮禁用底板跟随真实宿主，样式刷新保留页面字体。"""

import pytest
from PySide6.QtCore import QPoint, QRectF
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtWidgets import QHBoxLayout, QWidget
from qfluentwidgets import (
    FluentIcon,
    LineEdit,
    PrimaryPushButton,
    PushButton,
    SearchLineEdit,
    SettingCard,
)

from gui.features.about import AboutPanel
from gui.styles import BaseStyles
from gui.styles.fluent import (
    configure_button,
    configure_fluent_control,
    refresh_fluent_widget_style,
)

pytestmark = pytest.mark.ui


class MaterialHost(QWidget):
    def __init__(self, mica=False):
        super().__init__()
        self.mica = mica
        self.backdrop = QColor("#245884")

    def isMicaEffectEnabled(self):
        return self.mica

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), self.backdrop)


def _control_fill(host, control, x):
    """按控件逻辑坐标定位，读取与宿主合成后的实际像素。"""
    point = control.mapTo(host, QPoint(x, control.height() // 2))
    image = host.grab().toImage()
    scale = image.devicePixelRatio()
    return image.pixelColor(round(point.x() * scale), round(point.y() * scale))


def samples(app, host, button):
    colors = []
    for value in ("#245884", "#99522f"):
        host.backdrop = QColor(value)
        host.update()
        app.processEvents()
        colors.append(_control_fill(host, button, button.width() - 25))
    return colors


@pytest.mark.parametrize("control", [PushButton, LineEdit, SearchLineEdit])
def test_light_neutral_control_fill_survives_theme_round_trip(qt_application, control):
    """只取控件留白，验证明暗切换后普通按钮和输入框的实际底色。"""
    host = MaterialHost()
    widget = control(host)
    if control is PushButton:
        configure_button(widget, text="查看", tooltip="查看内容")
        token = "BUTTON_BG"
    else:
        configure_fluent_control(widget)
        token = "INPUT_BG"
    widget.setFixedSize(240, 44)
    widget.move(12, 12)
    host.setFixedSize(widget.width() + 24, widget.height() + 24)
    try:
        for theme in ("Light", "Dark", "Light"):
            BaseStyles.switch_theme(theme)
            refresh_fluent_widget_style(widget)
            # 深色 Fluent 底板为半透明白色。单独抓取控件会把前景误当成最终颜色。
            host.backdrop = QColor(BaseStyles.color_for(theme, "WINDOW_BG"))
            pixel = _control_fill(host, widget, 18)
            expected = QColor(BaseStyles.color_for("Light", token))
            assert pixel.alpha() == 255
            if theme == "Light":
                assert pixel == expected
            else:
                assert host.backdrop.lightness() < pixel.lightness() < expected.lightness()
    finally:
        host.close()
        host.deleteLater()


@pytest.mark.parametrize("theme", ["Light", "Dark"])
@pytest.mark.parametrize("danger", [False, True])
def test_disabled_button_material_tracks_host_and_restores_plain_mode(
    qt_application, theme, danger,
):
    BaseStyles.switch_theme(theme)
    host = MaterialHost()
    layout = QHBoxLayout(host)
    button = configure_button(PrimaryPushButton(), text="执行", tooltip="执行操作", danger=danger)
    button.setFixedSize(240, 44)
    button.setEnabled(False)
    layout.addWidget(button)
    host.show()
    try:
        original = samples(qt_application, host, button)
        assert original[0] == original[1]
        host.mica = True
        colors = samples(qt_application, host, button)
        assert colors[0] != colors[1]
        host.mica = False
        assert samples(qt_application, host, button) == original
        host.mica = True
        assert samples(qt_application, host, button)[0] != original[0]
        # 主窗口只在标题栏和导航显示材质，正文中的禁用按钮应与普通底板一致。
        host.mica_chrome_only = True
        assert samples(qt_application, host, button) == original
        host.mica_chrome_only = False
        assert samples(qt_application, host, button) == colors
        plain = MaterialHost()
        plain_layout = QHBoxLayout(plain)
        plain_layout.addWidget(button)
        plain.show()
        try:
            assert samples(qt_application, plain, button) == original
        finally:
            plain.close()
            plain.deleteLater()
    finally:
        host.close()
        host.deleteLater()


def test_about_button_refresh_preserves_rendered_font(qt_application, monkeypatch):
    monkeypatch.setattr(BaseStyles, "DEFAULT_FONT_SIZE", 22)
    card = SettingCard(FluentIcon.INFO, "关于")
    button = configure_button(PrimaryPushButton(card), text="下载", tooltip="打开下载")
    card.hBoxLayout.addWidget(button)
    AboutPanel._style_action_button(button)
    card.show()
    qt_application.processEvents()
    expected = button.font()
    try:
        refresh_fluent_widget_style(button)
        qt_application.processEvents()
        assert button.font() == expected
    finally:
        card.close()
        card.deleteLater()


@pytest.mark.parametrize("theme", ["Light", "Dark"])
def test_mica_disabled_primary_icon_matches_native_neutral_icon(qt_application, theme):
    BaseStyles.switch_theme(theme)
    host = MaterialHost(True)
    button = configure_button(PrimaryPushButton(host), text="执行", tooltip="执行操作")
    reference = PushButton(host)
    primary_reference = PrimaryPushButton(host)

    def icon_image(control):
        image = QImage(24, 24, QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(QColor("#808080"))
        painter = QPainter(image)
        painter.setOpacity(0.3628)
        control._drawIcon(FluentIcon.ADD, painter, QRectF(2, 2, 20, 20))
        painter.end()
        return image

    for control in (button, reference, primary_reference):
        control.setEnabled(False)
    try:
        assert icon_image(button) == icon_image(reference)
        host.mica = False
        assert icon_image(button) == icon_image(primary_reference)
        button.setEnabled(True)
        primary_reference.setEnabled(True)
        host.mica = True
        assert icon_image(button) == icon_image(primary_reference)
    finally:
        host.deleteLater()
