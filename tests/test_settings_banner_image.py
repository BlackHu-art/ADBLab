"""设置页选图、恢复、异步失败与关闭的用户操作回归。"""

from threading import Event
from unittest.mock import Mock

import pytest
from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtTest import QTest

from gui.widgets import banner_image_setting as settings_image
from tests.test_settings_expand_animation import make_page as make_page
from tests.test_settings_typography import settings_page as settings_page
from tests.ui_geometry_helpers import mapped_rect, wait_until

pytestmark = pytest.mark.ui


@pytest.mark.parametrize("portrait", [False, True])
def test_selected_photo_covers_settings_viewport_up_to_all_four_edges(
    qt_application, make_page, monkeypatch, tmp_path, portrait,
):
    page = make_page(width=780)
    card = page.banner_image_card
    wait_until(qt_application, card.choose_button.isEnabled)
    width, height = page.viewport().width(), page.viewport().height()
    original = page.banner.grab().toImage()
    # 仅原图正中央一个视口大小的区域包含绿/蓝，红边可辨别拉伸、偏置取景和留白。
    source = QImage(
        width if portrait else width * 3, height * 3 if portrait else height,
        QImage.Format.Format_RGB32,
    )
    source.fill(Qt.GlobalColor.red)
    painter = QPainter(source)
    if portrait:
        painter.fillRect(0, height, width, height // 2, QColor("lime"))
        painter.fillRect(0, height + height // 2, width, height - height // 2, QColor("blue"))
    else:
        painter.fillRect(width, 0, width // 2, height, QColor("lime"))
        painter.fillRect(width + width // 2, 0, width - width // 2, height, QColor("blue"))
    painter.end()
    path = tmp_path / "photo.png"
    assert source.save(str(path))
    monkeypatch.setattr(settings_image.QFileDialog, "getOpenFileName", lambda *_: (str(path), ""))
    card.choose_button.click()
    wait_until(qt_application, card.reset_button.isEnabled)
    rendered = page.banner.grab().toImage().scaled(page.viewport().size())
    for x in (8, width - 9):
        for y in (8, height - 9):
            r, g, b, _ = rendered.pixelColor(x, y).getRgb()
            green_half = y < height // 2 if portrait else x < width // 2
            assert g > max(r, b) + 10 if green_half else b > max(r, g) + 10
    card.reset_button.click()
    wait_until(qt_application, lambda: (
        card.choose_button.isEnabled() and not card.reset_button.isEnabled()
    ))
    assert page.banner.grab().toImage() == original


def test_banner_picker_cancel_import_error_and_reset(
    qt_application, make_page, monkeypatch, tmp_path,
):
    page = make_page()
    card = page.banner_image_card
    wait_until(qt_application, card.choose_button.isEnabled)
    assert page.banner.custom_image.isNull() and not card.reset_button.isEnabled()
    image = QImage(19, 11, QImage.Format.Format_RGB32)
    image.fill(QColor("#35a248"))
    source = tmp_path / "test.png"
    assert image.save(str(source))
    error = Mock()
    monkeypatch.setattr(settings_image, "show_toast", error)
    webp = tmp_path / "white.webp"
    webp.write_bytes(bytes.fromhex(
        "524946461e000000574542505650384c110000002f0000000007d0fffef7bfff8188e87f0000"
    ))
    dialog = Mock(side_effect=[("", ""), (str(source), ""), (str(webp), "")])
    monkeypatch.setattr(settings_image.QFileDialog, "getOpenFileName", dialog)
    page.ensureWidgetVisible(card)
    QTest.mouseClick(card.choose_button, Qt.MouseButton.LeftButton)
    assert page.banner.custom_image.isNull() and card.choose_button.isEnabled()
    QTest.mouseClick(card.choose_button, Qt.MouseButton.LeftButton)
    wait_until(qt_application, card.reset_button.isEnabled)
    assert page.banner.custom_image.toImage().pixelColor(0, 0) == QColor("#35a248")
    source.unlink()
    restored = make_page()
    wait_until(qt_application, restored.banner_image_card.reset_button.isEnabled)
    assert restored.banner.custom_image.toImage().pixelColor(0, 0) == QColor("#35a248")
    # 缺少 WebP 图像插件的机器上，Qt 读取同一张有效图片时返回无效尺寸。
    with monkeypatch.context() as missing_reader:
        missing_reader.setattr(settings_image.banner_image.QImageReader, "size", lambda _: QSize())
        QTest.mouseClick(card.choose_button, Qt.MouseButton.LeftButton)
        wait_until(qt_application, lambda: error.call_count == 1)
    assert page.banner.custom_image.toImage().pixelColor(0, 0) == QColor("#35a248")
    with monkeypatch.context() as restore_failure:
        restore_failure.setattr(
            settings_image.banner_image, "restore_default_banner",
            Mock(side_effect=PermissionError),
        )
        QTest.mouseClick(card.reset_button, Qt.MouseButton.LeftButton)
        wait_until(qt_application, lambda: error.call_count == 2)
        assert card.reset_button.isEnabled()
        assert page.banner.custom_image.toImage().pixelColor(0, 0) == QColor("#35a248")
    QTest.mouseClick(card.reset_button, Qt.MouseButton.LeftButton)
    wait_until(qt_application, lambda: (
        card.choose_button.isEnabled() and page.banner.custom_image.isNull()
    ))
    assert not card.reset_button.isEnabled()


def test_restore_all_settings_restores_the_managed_image(
    qt_application, settings_page, monkeypatch, tmp_path,
):
    page, _values, writes, _frame = settings_page
    card = page.banner_image_card
    wait_until(qt_application, card.choose_button.isEnabled)
    source = tmp_path / "choice.png"
    image = QImage(28, 12, QImage.Format.Format_RGB32)
    image.fill(Qt.GlobalColor.green)
    assert image.save(str(source))
    monkeypatch.setattr(settings_image.QFileDialog, "getOpenFileName", lambda *_: (str(source), ""))
    card.choose_button.click()
    wait_until(qt_application, card.reset_button.isEnabled)
    page.reset_card.button.click()
    wait_until(qt_application, lambda: card.choose_button.isEnabled())
    assert any(change.get("reset") for change in writes)
    assert page.banner.custom_image.isNull() and not card.reset_button.isEnabled()
    assert settings_image.banner_image.custom_banner_path() is None
    assert source.is_file()


def test_closing_during_image_import_ignores_late_success(qt_application, make_page, monkeypatch):
    page = make_page()
    card = page.banner_image_card
    wait_until(qt_application, card.choose_button.isEnabled)
    entered, release, returned = Event(), Event(), Event()

    def delayed_import(_path):
        entered.set()
        release.wait(5)
        image = QImage(20, 20, QImage.Format.Format_RGB32)
        image.fill(Qt.GlobalColor.red)
        returned.set()
        return image

    monkeypatch.setattr(settings_image.banner_image, "import_banner_image", delayed_import)
    monkeypatch.setattr(settings_image.QFileDialog, "getOpenFileName", lambda *_: ("test.png", ""))
    changed = Mock()
    page.bannerImageChanged.connect(changed)
    try:
        card.choose_button.click()
        wait_until(qt_application, entered.is_set)
        assert not card.choose_button.isEnabled()
        assert not page.reset_card.button.isEnabled()
        card.choose_button.click()
        page.reset_card.button.click()
        page.close()
    finally:
        release.set()
    wait_until(qt_application, returned.is_set)
    assert settings_image.QThreadPool.globalInstance().waitForDone(2000)
    qt_application.processEvents()
    assert page.banner.custom_image.isNull()
    changed.assert_not_called()


@pytest.mark.parametrize("width", [420, 980])
def test_background_image_buttons_fit_in_english_at_large_font(qt_application, make_page, width):
    page = make_page(width=width, font_size=22, language="en_US")
    card = page.banner_image_card
    page.ensureWidgetVisible(card)
    qt_application.processEvents()
    buttons = (card.choose_button, card.reset_button)
    for control in buttons:
        assert card.rect().contains(mapped_rect(control, card))
        assert control.accessibleName() == control.text()
        assert control.width() >= control.sizeHint().width()
    assert not mapped_rect(buttons[0], card).intersects(mapped_rect(buttons[1], card))
