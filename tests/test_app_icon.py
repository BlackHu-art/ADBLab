"""应用与主窗口图标应保留高分辨率资源，兼容普通和高 DPI 请求。"""

import sys
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QSize
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QWidget

from utils.resource_path import resource_path


@pytest.mark.ui
@pytest.mark.parametrize("logical_size,dpr", [
    (16, 1.0), (32, 2.0), (48, 1.5), (128, 2.0),
    (256, 2.0), (512, 2.0), (1024, 1.0),
])
def test_application_icon_renders_requested_pixels(qt_application, logical_size, dpr):
    from utils.app_icon import load_app_icon

    pixmap = load_app_icon().pixmap(QSize(logical_size, logical_size), dpr)

    assert not pixmap.isNull()
    physical_size = int(logical_size * dpr)
    assert pixmap.size() == QSize(physical_size, physical_size)
    assert pixmap.devicePixelRatio() == pytest.approx(dpr)


@pytest.mark.ui
@pytest.mark.parametrize("source", ["missing", "corrupt"])
def test_application_icon_falls_back_when_png_is_unavailable(
    qt_application, monkeypatch, tmp_path, source,
):
    from utils import app_icon

    png = tmp_path / "app-icon.png"
    if source == "corrupt":
        png.write_bytes(b"not a valid image")
    fallback = resource_path("icon.ico")
    monkeypatch.setattr(
        app_icon, "resource_path",
        lambda path: str(png) if path == "resources/app-icon.png" else fallback,
    )

    icon = app_icon.load_app_icon()

    assert not icon.isNull()
    assert icon.pixmap(QSize(64, 64)).toImage() == QIcon(fallback).pixmap(QSize(64, 64)).toImage()


@pytest.mark.ui
def test_gui_entry_supplies_large_application_icon(qt_application, monkeypatch):
    import main
    from core import settings_manager

    class IconAssigned(Exception):
        pass

    class Application:
        def __init__(self, _argv):
            pass

        def setWindowIcon(self, icon):  # noqa: N802
            icons.append(icon)
            raise IconAssigned

    icons = []
    monkeypatch.setattr(main, "configure_gui_platform", lambda _argv: False)
    monkeypatch.setattr(main, "_configure_console_logging", lambda _settings: None)
    monkeypatch.setattr(main, "_configure_gui_scaling", lambda _value: None)
    monkeypatch.setattr(
        settings_manager.AppSettings, "instance", lambda **_kwargs: {"accent_color": "#C94A1B"},
    )
    monkeypatch.setattr(settings_manager, "_error_sink", None)
    monkeypatch.setattr("utils.adb_resolver.set_client_preference", lambda _value: None)
    monkeypatch.setattr("PySide6.QtWidgets.QApplication", Application)

    with pytest.raises(IconAssigned):
        main._run_gui_session(SimpleNamespace(record=lambda *_args, **_kwargs: None))

    expected = QIcon(resource_path("resources/app-icons/sunset.png"))
    for dpr in (1.0, 2.0):
        pixmap = icons[0].pixmap(QSize(512, 512), dpr)
        assert pixmap.size() == QSize(512, 512) * dpr
        assert pixmap.devicePixelRatio() == dpr
        assert pixmap.toImage() == expected.pixmap(QSize(512, 512), dpr).toImage()


@pytest.mark.ui
def test_mainframe_supplies_large_window_icon(qt_application):
    from gui.main_frame import MainFrame

    class IconAssigned(Exception):
        pass

    class WindowIconProbe(QWidget):
        def setWindowIcon(self, icon):  # noqa: N802
            super().setWindowIcon(icon)
            raise IconAssigned

    # 只执行真实窗口设置入口直到图标赋值，避免启动无关页面及设备服务。
    window = WindowIconProbe()
    with pytest.raises(IconAssigned):
        MainFrame._setup_window(window)

    for dpr in (1.0, 2.0):
        pixmap = window.windowIcon().pixmap(QSize(512, 512), dpr)
        assert pixmap.size() == QSize(512, 512) * dpr
        assert pixmap.devicePixelRatio() == dpr


@pytest.mark.ui
def test_preset_click_updates_application_and_window_icons(qt_application, monkeypatch):
    from PySide6.QtWidgets import QToolButton

    from core.settings_manager import AppSettings
    from gui.styles import BaseStyles
    from tests.test_main_window_layout import _MainFrameSettings, build_main_frame
    from tests.ui_geometry_helpers import wait_until

    settings = _MainFrameSettings()
    monkeypatch.setattr(AppSettings, "instance", classmethod(lambda cls: settings))
    monkeypatch.setattr("gui.main_frame.MainFrame._start_startup_services", lambda _self: None)
    original_icon = qt_application.windowIcon()
    original_color = BaseStyles.accent_color()
    frame = build_main_frame(settings=settings)
    try:
        card = frame._settings_page.accent_card
        buttons = card.color_button.findChildren(QToolButton)
        for index, color, path in (
            (3, "#7742D6", "resources/app-icons/violet.png"),
            (0, "#0F6CBD", "resources/app-icon.png"),
        ):
            buttons[index].click()
            wait_until(qt_application, lambda: settings.get("accent_color") == color)
            expected = QIcon(resource_path(path)).pixmap(128, 128).toImage()
            assert BaseStyles.accent_color() == color
            assert qt_application.windowIcon().pixmap(128, 128).toImage() == expected
            assert frame.windowIcon().pixmap(128, 128).toImage() == expected
            assert frame.titleBar.iconLabel.isHidden()
    finally:
        BaseStyles.set_accent_color(original_color)
        qt_application.setWindowIcon(original_icon)
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()


@pytest.mark.ui
@pytest.mark.skipif(sys.platform != "darwin", reason="需要 macOS Dock")
def test_source_window_minimizes_with_current_preview_and_application_badge(
    qt_application, monkeypatch,
):
    """每次最小化都保留当前窗口内容与蓝色品牌角标，还原后解除自定义预览。"""
    if qt_application.platformName() != "cocoa":
        pytest.skip("需要 Cocoa 原生窗口")

    import AppKit
    import objc
    from PySide6.QtGui import QColor, QImage
    from PySide6.QtTest import QTest

    from tests.test_main_window_layout import build_main_frame
    from tests.ui_geometry_helpers import activate_test_window, wait_until

    monkeypatch.setattr("gui.main_frame.MainFrame._start_startup_services", lambda _self: None)
    frame = build_main_frame()
    frame.show()
    cover = QWidget(frame)
    cover.setObjectName("dockPreviewMarker")
    cover.setGeometry(frame.rect())
    cover.show()
    native = objc.objc_object(c_void_p=int(frame.winId())).window()
    tile = native.dockTile()
    try:
        for background in ("red", "green"):
            activate_test_window(frame)
            assert QTest.qWaitForWindowExposed(frame)
            cover.setStyleSheet(f"#dockPreviewMarker {{ background: {background}; }}")
            cover.setGeometry(frame.rect())
            cover.raise_()
            # 原生恢复和 Qt 曝光不同步；先验证当前内容已经绘制再触发下一次最小化。
            def marker_visible():
                image = frame.grab().toImage()
                return image.pixelColor(image.rect().center()) == QColor(background)

            wait_until(qt_application, marker_visible)
            frame.showMinimized()
            wait_until(qt_application, lambda: native.isMiniaturized() and not native.isVisible())
            view = tile.contentView()
            assert view is not None
            assert not tile.showsApplicationBadge()
            bitmap = AppKit.NSBitmapImageRep.imageRepWithData_(view.image().TIFFRepresentation())
            png = bitmap.representationUsingType_properties_(AppKit.NSBitmapImageFileTypePNG, {})
            preview = QImage.fromData(bytes(png)).scaled(48, 48)
            center = preview.pixelColor(24, 24)
            assert (center.red() > center.green()) == (background == "red")
            assert max(center.red(), center.green()) > center.blue() + 70
            corner = (preview.pixelColor(x, y) for y in range(24, 48) for x in range(24, 48))
            assert any(color.alpha() > 128 and color.blue() > color.red() + 40 for color in corner)
            frame.showNormal()
            wait_until(qt_application, lambda: native.isVisible() and not native.isMiniaturized())
            assert tile.contentView() is None
            assert tile.showsApplicationBadge()
    finally:
        frame._unbind_window_screen()
        frame._close_ready = True
        frame.close()
