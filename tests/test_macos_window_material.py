"""主窗口原生玻璃层的可选支持、几何、输入和清理契约。"""

import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtWidgets import QWidget

from gui import macos_window_material as material

pytestmark = pytest.mark.ui


def test_unavailable_native_material_keeps_window_unrealized(qt_application, monkeypatch):
    monkeypatch.setattr(material, "_native_api", lambda: None)
    window = QWidget()
    adapter = material.MacWindowMaterial(window)
    assert not adapter.sync(dark=False)
    assert not window.testAttribute(Qt.WidgetAttribute.WA_WState_Created)
    adapter.release()


def test_release_removes_preference_observer_once(qt_application, monkeypatch):
    workspace = Mock()
    appkit = SimpleNamespace(
        NSWorkspace=SimpleNamespace(sharedWorkspace=lambda: workspace),
        NSOperationQueue=SimpleNamespace(mainQueue=lambda: None),
        NSWorkspaceAccessibilityDisplayOptionsDidChangeNotification="display-changed",
    )
    bridge = SimpleNamespace(error=RuntimeError)
    monkeypatch.setattr(material, "_native_api", lambda: (appkit, bridge))
    window = QWidget()
    adapter = material.MacWindowMaterial(window)
    center = workspace.notificationCenter()
    for _ in range(2):
        assert not adapter.sync(dark=False)
    registration = center.addObserverForName_object_queue_usingBlock_
    registration.assert_called_once()
    adapter.release()
    adapter.release()
    center.removeObserver_.assert_called_once_with(registration.return_value)


@pytest.mark.skipif(sys.platform != "darwin", reason="需要 Darwin Cocoa 组合器")
def test_native_glass_lifecycle_hit_testing_and_accessibility(qt_application, monkeypatch):
    if qt_application.platformName() != "cocoa":
        pytest.skip("需要 Cocoa 原生视图层级")
    import AppKit
    import objc

    reduced = [False]
    monkeypatch.setattr(material, "_reduce_transparency", lambda _workspace: reduced[0])
    window = QWidget(None, Qt.WindowType.FramelessWindowHint)
    window.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
    window.show()
    adapter = material.MacWindowMaterial(window)
    changes = []
    adapter.enabledChanged.connect(changes.append)
    try:
        qt_application.processEvents()
        native = objc.objc_object(c_void_p=int(window.winId()))
        parent = native.superview()
        original_children = list(parent.subviews())
        original_opaque = native.window().isOpaque()
        original_color = native.window().backgroundColor()
        assert adapter.sync(dark=False)
        children = list(parent.subviews())
        added = [view for view in children if view not in original_children]
        assert len(added) == 1
        effect = added[0]
        assert effect.isKindOfClass_(AppKit.NSVisualEffectView)
        assert children.index(effect) < children.index(native)
        assert effect.blendingMode() == AppKit.NSVisualEffectBlendingModeBehindWindow
        assert effect.state() == AppKit.NSVisualEffectStateFollowsWindowActiveState
        assert effect.appearance().name() == AppKit.NSAppearanceNameAqua
        assert parent.hitTest_(AppKit.NSMakePoint(20, 20)) == native
        window.resize(450, 300)
        qt_application.processEvents()
        assert effect.frame() == native.frame()
        assert adapter.sync(dark=True)
        assert list(parent.subviews()) == children
        assert effect.appearance().name() == AppKit.NSAppearanceNameDarkAqua
        center = AppKit.NSWorkspace.sharedWorkspace().notificationCenter()

        def notify_preference():
            center.postNotificationName_object_(
                AppKit.NSWorkspaceAccessibilityDisplayOptionsDidChangeNotification, None,
            )
            qt_application.processEvents()

        reduced[0] = True
        notify_preference()
        assert list(parent.subviews()) == original_children
        reduced[0] = False
        notify_preference()
        assert len(parent.subviews()) == len(original_children) + 1
        assert not adapter.sync(dark=False, enabled=False)
        notify_preference()
        assert list(parent.subviews()) == original_children
        assert changes == [True, False, True, False]
        attach = adapter._attach

        def fail_after_native_install(view, appkit):
            assert attach(view, appkit)
            raise objc.error("模拟原生安装被中断")

        with monkeypatch.context() as failed_install:
            failed_install.setattr(adapter, "_attach", fail_after_native_install)
            assert not adapter.sync(dark=False)
        assert list(parent.subviews()) == original_children
        assert native.window().isOpaque() == original_opaque
        assert native.window().backgroundColor() == original_color
        assert adapter.sync(dark=False)
        adapter.release()
        adapter.release()
        notify_preference()
        assert not adapter.sync(dark=True)
        assert list(parent.subviews()) == original_children
        assert native.window().isOpaque() == original_opaque
        assert native.window().backgroundColor() == original_color
    finally:
        adapter.release()
        window.close()
        window.deleteLater()


@pytest.mark.skipif(sys.platform != "darwin", reason="需要 Darwin Cocoa 组合器")
def test_deleting_qt_owner_detaches_native_view(qt_application, monkeypatch):
    if qt_application.platformName() != "cocoa":
        pytest.skip("需要 Cocoa 原生视图层级")
    import objc

    monkeypatch.setattr(material, "_reduce_transparency", lambda _: False)
    window = QWidget()
    window.show()
    qt_application.processEvents()
    native = objc.objc_object(c_void_p=int(window.winId()))
    parent = native.superview()
    before = list(parent.subviews())
    adapter = material.MacWindowMaterial(window)
    assert adapter.sync(dark=True)
    effect, = [view for view in parent.subviews() if view not in before]
    window.deleteLater()
    QCoreApplication.sendPostedEvents(window, QEvent.Type.DeferredDelete)
    assert effect.superview() is None


@pytest.mark.skipif(sys.platform != "darwin", reason="需要 Darwin Cocoa 窗口")
def test_title_drag_available_across_glass_and_solid_modes(qt_application, monkeypatch):
    if qt_application.platformName() != "cocoa":
        pytest.skip("需要 Cocoa 原生窗口")
    import objc
    from qframelesswindow import FramelessWindow

    window = FramelessWindow()
    adapter = material.MacWindowMaterial(window)
    try:
        for enabled, reduced in ((True, False), (False, False), (True, True)):
            window.show()
            qt_application.processEvents()
            nswindow = objc.objc_object(c_void_p=int(window.winId())).window()
            monkeypatch.setattr(material, "_reduce_transparency", lambda _workspace: reduced)
            assert adapter.sync(dark=False, enabled=enabled) == (enabled and not reduced)
            assert nswindow.isMovable()
            assert not nswindow.isMovableByWindowBackground()
            window.hide()
    finally:
        adapter.release()
        window.close()
        window.deleteLater()
