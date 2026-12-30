"""验证 GUI 缩放启动顺序、设置诊断及 CLI 分派边界。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import main
from core import settings_manager


@pytest.mark.parametrize("entry", ["gui", "splash", "self-check"])
def test_gui_entries_choose_compatible_display_before_qt_construction(monkeypatch, entry):
    from PySide6 import QtWidgets

    from utils import gui_platform

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(sys, "argv", ["main.py"])
    monkeypatch.setenv("DISPLAY", ":77")
    for key in ("QT_QPA_PLATFORM", "SDL_VIDEO_DRIVER", "SDL_VIDEODRIVER"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(gui_platform, "_xcb_plugin_loadable", lambda: True)

    class ReachedQtBoundary(Exception):
        pass

    def application_boundary(*_args, **_kwargs):
        assert os.environ.get("QT_QPA_PLATFORM") == "xcb;wayland"
        assert "SDL_VIDEO_DRIVER" not in os.environ
        assert "SDL_VIDEODRIVER" not in os.environ
        raise ReachedQtBoundary

    monkeypatch.setattr(QtWidgets, "QApplication", application_boundary)
    monkeypatch.setattr(settings_manager.AppSettings, "instance", lambda **_kwargs: {})
    monkeypatch.setattr(settings_manager, "_error_sink", None)
    monkeypatch.setattr(main, "_configure_console_logging", lambda _settings: None)
    monkeypatch.setattr(main, "_configure_gui_scaling", lambda _value: None)
    monkeypatch.setattr("utils.adb_resolver.set_client_preference", lambda _value: None)
    monkeypatch.setitem(
        sys.modules, "gui.startup_worker", SimpleNamespace(run_startup_splash=application_boundary),
    )

    with pytest.raises(ReachedQtBoundary):
        if entry == "gui":
            main._run_gui_session(SimpleNamespace(record=lambda *_args, **_kwargs: None))
        elif entry == "splash":
            main._dispatch_cli(["--startup-splash", "synthetic-splash-server"])
        else:
            main._self_check_gui()


@pytest.mark.parametrize("entry", ["gui", "self-check"])
@pytest.mark.parametrize(
    "requested, selected, inherited",
    [
        (None, "xcb", "xcb"),
        (None, "wayland", "wayland"),
        ("wayland;xcb", "xcb", "wayland;xcb"),
        ("offscreen", "offscreen", "offscreen"),
    ],
)
def test_gui_propagates_resolved_auto_platform_before_starting_children(
    monkeypatch, entry, requested, selected, inherited,
):
    from PySide6 import QtWidgets

    from utils import gui_platform

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(sys, "argv", ["main.py"])
    monkeypatch.setenv("DISPLAY", ":77")
    for key in ("QT_QPA_PLATFORM", "SDL_VIDEO_DRIVER", "SDL_VIDEODRIVER"):
        monkeypatch.delenv(key, raising=False)
    if requested is not None:
        monkeypatch.setenv("QT_QPA_PLATFORM", requested)
    monkeypatch.setattr(gui_platform, "_xcb_plugin_loadable", lambda: True)

    class ReachedChildBoundary(Exception):
        pass

    def child_boundary(*_args):
        actual = os.environ.get("QT_QPA_PLATFORM")
        assert actual == inherited
        child = gui_platform.scrcpy_environment(os.environ)
        expected_sdl = "x11" if inherited == "xcb" else None
        assert child.get("SDL_VIDEO_DRIVER") == expected_sdl
        assert child.get("SDL_VIDEODRIVER") == expected_sdl
        raise ReachedChildBoundary

    class Application:
        def __init__(self, _argv):
            assert os.environ.get("QT_QPA_PLATFORM") == (requested or "xcb;wayland")

        def platformName(self):
            return selected

        setWindowIcon = child_boundary

    monkeypatch.setattr(QtWidgets, "QApplication", Application)
    if entry == "self-check":
        monkeypatch.setattr(QtWidgets, "QWidget", child_boundary)
    monkeypatch.setattr("utils.app_icon.load_app_icon", lambda accent: None)
    monkeypatch.setattr("PySide6.QtGui.QIcon", lambda _path: None)
    monkeypatch.setattr(settings_manager.AppSettings, "instance", lambda **_kwargs: {})
    monkeypatch.setattr(settings_manager, "_error_sink", None)
    monkeypatch.setattr(main, "_configure_console_logging", lambda _settings: None)
    monkeypatch.setattr(main, "_configure_gui_scaling", lambda _value: None)
    monkeypatch.setattr("utils.adb_resolver.set_client_preference", lambda _value: None)

    with pytest.raises(ReachedChildBoundary):
        if entry == "gui":
            main._run_gui_session(SimpleNamespace(record=lambda *_args, **_kwargs: None))
        else:
            main._self_check_gui()


@pytest.mark.parametrize("platform_plugin", ["offscreen", "adblab-invalid-platform"])
def test_gui_self_check_runs_real_qt_and_honors_platform(tmp_path, platform_plugin):
    """独立进程实际加载指定 QPA 插件；失败插件不能被静默替换成离屏模式。"""
    # Windows Qt 默认可将诊断交给调试器，显式写入 stderr 才能核对实际失败原因。
    environment = dict(
        os.environ, QT_QPA_PLATFORM=platform_plugin, QT_FORCE_STDERR_LOGGING="1",
    )
    environment["XDG_CONFIG_HOME"] = str(tmp_path / "config")
    environment["XDG_DATA_HOME"] = str(tmp_path / "data")
    code = (
        "import sys;"
        "exec('import resource;resource.setrlimit(resource.RLIMIT_CORE,(0,0))' "
        "if sys.platform != 'win32' else 'pass');"
        "import main;"
        "main.user_data_root=lambda: (_ for _ in ()).throw(AssertionError('user data accessed'));"
        "sys.exit(main._dispatch_cli(['--self-check','gui']))"
    )
    startupinfo = None
    creationflags = 0
    if sys.platform == "win32":
        # 无控制台时 Qt 会为插件加载失败弹出阻塞对话框；隐藏控制台保留真实失败路径。
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = subprocess.SW_HIDE
        creationflags = subprocess.CREATE_NEW_CONSOLE
    result = subprocess.run(
        [sys.executable, "-c", code], cwd=os.path.dirname(main.__file__),
        env=environment, capture_output=True, timeout=15,
        startupinfo=startupinfo, creationflags=creationflags,
    )
    if platform_plugin == "offscreen":
        assert result.returncode == 0, result.stderr.decode(errors="replace")
    else:
        assert result.returncode != 0
        assert b"adblab-invalid-platform" in result.stderr
    assert not (tmp_path / "config").exists()


@pytest.fixture
def isolated_packaging_tools(monkeypatch):
    """界面能力用例不依赖本机工具准备状态；工具完整性由专项测试覆盖。"""
    monkeypatch.setattr("gui.workers.ios_mirror.check_preview_worker", lambda: True)
    monkeypatch.setattr("utils.tool_check.check_bundled_tools", lambda: [])
    monkeypatch.setattr("utils.scrcpy_bridge.resolve_scrcpy_bridge", lambda: "synthetic-bridge")
    monkeypatch.setattr(
        "utils.installer_update_helper.resolve_installer_update_helper",
        lambda: "synthetic-installer-helper",
    )

    def helper_self_check(command, **kwargs):
        outputs = {
            "synthetic-bridge": b"scrcpy-adb-bridge: ready\n",
            "synthetic-installer-helper": b"installer-update-handoff: ready\n",
        }
        assert command[0] in outputs
        assert command == [command[0], "--self-check"]
        assert kwargs == {
            "capture_output": True, "timeout": 10,
            "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0), "check": False,
        }
        return subprocess.CompletedProcess(command, 0, outputs[command[0]], b"")

    monkeypatch.setattr(subprocess, "run", helper_self_check)


@pytest.mark.parametrize(
    "result", ["ready", "missing", "timeout", "wrong_output", "nonzero", "oserror"],
)
def test_packaging_checks_windows_installer_helper_offline(
    qt_application, isolated_app_settings, isolated_packaging_tools,
    tmp_path, monkeypatch, capsys, result,
):
    from PySide6.QtNetwork import QNetworkAccessManager, QSslSocket
    from qfluentwidgets.components.widgets import acrylic_label

    monkeypatch.setattr(main, "sys", SimpleNamespace(platform="win32", modules=sys.modules))
    monkeypatch.setattr(main, "user_data_root", lambda: tmp_path)
    monkeypatch.setenv("MOBILEPERF_LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setattr(QSslSocket, "supportsSsl", staticmethod(lambda: True))
    monkeypatch.setattr(acrylic_label, "isAcrylicAvailable", True)
    monkeypatch.setattr(
        QNetworkAccessManager, "get",
        lambda *_args: pytest.fail("Packaging self-check must stay offline"),
    )
    if result == "missing":
        monkeypatch.setattr(
            "utils.installer_update_helper.resolve_installer_update_helper", lambda: None,
        )
    original_run = subprocess.run
    calls = []

    def probe(command, **kwargs):
        completed = original_run(command, **kwargs)
        calls.append(command)
        if command[0] != "synthetic-installer-helper":
            return completed
        if result == "timeout":
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        if result == "oserror":
            raise OSError("synthetic executable unavailable")
        return subprocess.CompletedProcess(
            command, 5 if result == "nonzero" else 0,
            b"wrong helper" if result == "wrong_output" else b"installer-update-handoff: ready\r\n",
            b"",
        )

    monkeypatch.setattr(subprocess, "run", probe)
    assert main._self_check_packaging() == (0 if result == "ready" else 1)
    output = capsys.readouterr().out
    assert "OK runtime:scrcpy-adb-bridge" in output
    assert ["synthetic-bridge", "--self-check"] in calls
    if result == "missing":
        assert "FAIL resource:installer-update-handoff" in output
        assert ["synthetic-installer-helper", "--self-check"] not in calls
    else:
        assert "OK resource:installer-update-handoff" in output
        status = "OK" if result == "ready" else "FAIL"
        assert f"{status} runtime:installer-update-handoff" in output
        assert ["synthetic-installer-helper", "--self-check"] in calls


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_packaging_does_not_resolve_windows_installer_helper_on_other_platforms(
    qt_application, isolated_app_settings, isolated_packaging_tools,
    tmp_path, monkeypatch, capsys, platform,
):
    from PySide6.QtNetwork import QSslSocket
    from qfluentwidgets.components.widgets import acrylic_label

    monkeypatch.setattr(main, "sys", SimpleNamespace(platform=platform, modules=sys.modules))
    monkeypatch.setattr(main, "user_data_root", lambda: tmp_path)
    monkeypatch.setenv("MOBILEPERF_LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setattr(QSslSocket, "supportsSsl", staticmethod(lambda: True))
    monkeypatch.setattr(acrylic_label, "isAcrylicAvailable", True)
    monkeypatch.setattr(
        "utils.installer_update_helper.resolve_installer_update_helper",
        lambda: pytest.fail("Non-Windows packaging must not resolve Windows updater"),
    )
    sentinel = tmp_path / ".self_check"
    sentinel.write_bytes(b"keep")
    assert main._self_check_packaging() == 0
    output = capsys.readouterr().out
    assert sentinel.read_bytes() == b"keep"
    assert "OK writable:user_data_root\n" in output
    assert str(tmp_path) not in output
    assert "OK runtime:scrcpy-adb-bridge" in output
    assert "installer-update-handoff" not in output
    assert ("OK runtime:ios-frame-delegate" in output) == (platform == "darwin")


def test_concurrent_data_probes_only_remove_their_own_files(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from pathlib import Path
    from threading import Barrier

    both_created = Barrier(2, timeout=5)
    paths = set()
    unlink = Path.unlink

    def remove(probe):
        assert probe.parent == tmp_path and probe.read_bytes()
        paths.add(probe)
        both_created.wait()
        unlink(probe)

    monkeypatch.setattr(Path, "unlink", remove)
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(main._probe_user_directory, [tmp_path] * 2)) == ["", ""]
    assert len(paths) == 2 and not list(tmp_path.iterdir())


@pytest.mark.parametrize("step", ["create", "write", "close", "remove"])
def test_data_probe_reports_only_failed_step_and_exception(tmp_path, monkeypatch, step):
    import tempfile
    from pathlib import Path

    create = tempfile.NamedTemporaryFile

    def fail(*_args, **_kwargs):
        raise PermissionError(str(tmp_path))

    def opened(**kwargs):
        probe = create(**kwargs)
        if step == "write":
            probe.write = fail
        if step == "close":
            close = probe.close

            def failed_close():
                close()
                fail()

            probe.close = failed_close
        return probe

    monkeypatch.setattr(tempfile, "NamedTemporaryFile", fail if step == "create" else opened)
    if step == "remove":
        monkeypatch.setattr(Path, "unlink", fail)
    assert main._probe_user_directory(tmp_path) == f"{step}: PermissionError"
    assert len(list(tmp_path.iterdir())) == int(step == "remove")


def test_packaging_rejects_unusable_mac_frame_delegate(
    qt_application, isolated_app_settings, isolated_packaging_tools,
    tmp_path, monkeypatch, capsys,
):
    """协议注册失败必须阻止通过自检，即使所有 Python 模块都可导入。"""
    def broken_delegate():
        raise TypeError("synthetic protocol registration failure")

    monkeypatch.setattr(main, "sys", SimpleNamespace(platform="darwin", modules=sys.modules))
    monkeypatch.setattr(main, "user_data_root", lambda: tmp_path)
    monkeypatch.setenv("MOBILEPERF_LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setattr("gui.workers.ios_mirror.check_preview_worker", broken_delegate)
    assert main._self_check_packaging() == 1
    output = capsys.readouterr().out
    assert "runtime:ios-frame-delegate" in output and "TypeError" in output


@pytest.mark.parametrize("available", [False, True])
@pytest.mark.ui
def test_packaging_check_reports_acrylic_capability(
    qt_application, isolated_app_settings, isolated_packaging_tools,
    tmp_path, monkeypatch, capsys, available,
):
    """主包可导入不代表覆盖磨砂可用，自检必须报告图像依赖的实际能力。"""
    from PySide6.QtNetwork import QSslSocket
    from qfluentwidgets.components.widgets import acrylic_label

    monkeypatch.setattr(acrylic_label, "isAcrylicAvailable", available)
    monkeypatch.setattr(main, "user_data_root", lambda: tmp_path)
    monkeypatch.setenv("MOBILEPERF_LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setattr(QSslSocket, "supportsSsl", staticmethod(lambda: True))
    result = main._self_check_packaging()

    output = capsys.readouterr().out
    assert f"{'OK' if available else 'FAIL'} ui:acrylic" in output
    assert result == (0 if available else 1)


@pytest.mark.parametrize("mode", [None, "auto", "rust"])
def test_packaging_rejects_missing_required_native_extension(
    qt_application, isolated_app_settings, isolated_packaging_tools, tmp_path, monkeypatch, capsys,
    mode,
):
    """默认启动与强制模式都拒绝扩展缺失，且在进入 Qt 前停止。"""
    from core import native_backend

    monkeypatch.setattr(main, "user_data_root", lambda: tmp_path)
    monkeypatch.setenv("MOBILEPERF_LOG_DIR", str(tmp_path / "logs"))
    if mode is None:
        monkeypatch.delenv("ADBLAB_NATIVE_BACKEND", raising=False)
    else:
        monkeypatch.setenv("ADBLAB_NATIVE_BACKEND", mode)
    monkeypatch.setattr(main, "configure_gui_platform", lambda *_: pytest.fail("已开始初始化 Qt"))
    monkeypatch.setitem(sys.modules, "_adblab_native", None)
    native_backend.native_backend.cache_clear()
    try:
        assert main._self_check_packaging() == 1
        assert "FAIL runtime:compute" in capsys.readouterr().out
        with pytest.raises(RuntimeError, match="Rust"):
            main._run_gui_session(None)
    finally:
        native_backend.native_backend.cache_clear()


def test_packaging_check_detects_missing_document_renderer(
    qt_application, isolated_app_settings, isolated_packaging_tools, tmp_path, monkeypatch, capsys,
):
    """Qt 主包正常时也应能发现制品遗漏 PDF 绑定或其运行库。"""
    monkeypatch.setattr(main, "user_data_root", lambda: tmp_path)
    monkeypatch.setenv("MOBILEPERF_LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setitem(sys.modules, "PySide6.QtPdf", None)
    result = main._self_check_packaging()
    assert "FAIL import:PySide6.QtPdf" in capsys.readouterr().out
    assert result == 1


@pytest.mark.parametrize("wrong_page", [False, True])
def test_packaging_renders_both_pdf_pages_and_rejects_a_stuck_renderer(
    qt_application, isolated_app_settings, isolated_packaging_tools, tmp_path, monkeypatch,
    capsys, wrong_page,
):
    """动态库可导入但总是渲染首页时，必须拒绝制品。"""
    from PySide6.QtPdf import QPdfDocument

    from core.exec import CommandRunner

    monkeypatch.setattr(main, "user_data_root", lambda: tmp_path)
    monkeypatch.setenv("MOBILEPERF_LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setattr(CommandRunner, "run_to_file", lambda *a, **kw: pytest.fail("访问设备"))
    render = QPdfDocument.render
    pages = []

    def probe(document, page, size):
        pages.append(page)
        return render(document, 0 if wrong_page else page, size)

    monkeypatch.setattr(QPdfDocument, "render", probe)
    result = main._self_check_packaging()
    assert pages == ([0, 1] if wrong_page else [0, 1, 0])
    assert f"{'FAIL' if wrong_page else 'OK'} runtime:pdf-preview" in capsys.readouterr().out
    assert result == int(wrong_page)


def test_packaging_check_reports_missing_tls_without_network(
    qt_application, isolated_app_settings, isolated_packaging_tools, tmp_path, monkeypatch, capsys,
):
    from PySide6.QtNetwork import QNetworkAccessManager, QSslSocket

    monkeypatch.setattr(main, "user_data_root", lambda: tmp_path)
    monkeypatch.setenv("MOBILEPERF_LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setattr(QSslSocket, "supportsSsl", staticmethod(lambda: False))

    def forbidden_request(*_args):
        raise AssertionError("Packaging self-check must stay offline")

    monkeypatch.setattr(QNetworkAccessManager, "get", forbidden_request)
    assert main._self_check_packaging() == 1
    assert "FAIL network:tls_backend" in capsys.readouterr().out


@pytest.mark.parametrize("loadable", [False, True])
def test_packaging_check_reports_translation_catalog_loadability(
    qt_application, isolated_app_settings, isolated_packaging_tools,
    tmp_path, monkeypatch, capsys, loadable,
):
    """资源路径存在并不证明 Qt 能解码内嵌词库。"""

    from PySide6.QtCore import QTranslator
    from PySide6.QtNetwork import QSslSocket
    from qfluentwidgets.components.widgets import acrylic_label

    monkeypatch.setattr(main, "user_data_root", lambda: tmp_path)
    monkeypatch.setenv("MOBILEPERF_LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setattr(QSslSocket, "supportsSsl", staticmethod(lambda: True))
    monkeypatch.setattr(acrylic_label, "isAcrylicAvailable", True)
    if not loadable:
        monkeypatch.setattr(QTranslator, "load", lambda _translator, _path: False)
    result = main._self_check_packaging()
    output = capsys.readouterr().out
    for language in ("zh_CN", "en_US", "zh_HK"):
        expected = f"{'OK' if loadable else 'FAIL'} resource:i18n/{language}"
        if not loadable:
            expected += " - translation catalog cannot be loaded"
        assert expected in output.splitlines()
    if not loadable:
        assert result == 1


@pytest.mark.parametrize(
    ("missing_paths", "expected_check"),
    [
        (("resources/images/gallery_header.png",), "resource:resources/images/gallery_header.png"),
        (("resources/app-icon.png",), "resource:resources/app-icon.png"),
        (("resources/app-icon.png",), "image:startup-icon"),
        (("resources/app-icons/mint.png",), "image:resources/app-icons/mint.png"),
        (
            ("resources/images/LICENSE.gallery.txt", "licenses/gallery/LICENSE.gallery.txt"),
            "resource:gallery-license",
        ),
    ],
)
def test_packaging_check_reports_missing_visual_resource(
    qt_application, isolated_app_settings, isolated_packaging_tools, tmp_path, monkeypatch, capsys,
    missing_paths, expected_check,
):
    """首页、启动原图和许可均为发布资源，缺失时不能只检查目录存在。"""

    from PySide6.QtNetwork import QNetworkAccessManager, QSslSocket

    resolve = main.resource_path
    if expected_check == "image:startup-icon":
        (tmp_path / "missing").write_text("invalid image", encoding="utf-8")
    monkeypatch.setattr(
        main, "resource_path",
        lambda relative: (
            str(tmp_path / "missing") if relative in missing_paths else resolve(relative)
        ),
    )
    monkeypatch.setattr(main, "user_data_root", lambda: tmp_path)
    monkeypatch.setenv("MOBILEPERF_LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setattr(QSslSocket, "supportsSsl", staticmethod(lambda: True))
    def forbidden_request(*_args):
        raise AssertionError("Packaging self-check must stay offline")

    monkeypatch.setattr(QNetworkAccessManager, "get", forbidden_request)
    assert main._self_check_packaging() == 1
    assert f"FAIL {expected_check}" in capsys.readouterr().out


@pytest.mark.parametrize(
    "mode", [
        "normal", "fluent-error", "phase-error", "exit-early", "exit-partial",
        "exit-history", "history-error", "writeback", "writeback-error", "exit-writeback",
        "sigint-history", "sigint-ready",
    ],
)
def test_cold_gui_entry_paints_before_fluent_and_cleans_failed_startup(tmp_path, mode):
    """真实冷 Qt 入口验证首次绘制、失败退出和 CLI 以外的最早导入边界。"""
    script = r'''
import json, signal, sys, threading
from types import SimpleNamespace
import main
from PySide6.QtCore import QTimer, Signal
from PySide6.QtWidgets import QApplication, QWidget
from gui.widgets import startup_splash

mode = sys.argv[1]
events = []
splashes = []
def interrupt_slot():
    app = QApplication.instance()
    QTimer.singleShot(2000, app, lambda: app.exit(99))
    signal.raise_signal(signal.SIGINT)
    events.append('slot-completed')

class ObservedSplash(startup_splash.StartupSplash):
    diagnostic = Signal(str)
    def __init__(self, parent=None, *, accent):
        super().__init__(accent=accent)
        splashes.append(self)
        self.seen = False
        self.shutdown_count = 0
    def shutdown(self):
        self.shutdown_count += 1
        self.finish()
    def paintEvent(self, event):
        if not self.seen:
            assert 'qfluentwidgets' not in sys.modules
            self.seen = True
            events.append('splash-painted')
            if mode == 'exit-early':
                QTimer.singleShot(0, lambda: QApplication.instance().exit(0))
        super().paintEvent(event)
sys.modules['gui.startup_process'] = SimpleNamespace(StartupSplashProcess=ObservedSplash)
load_fluent = main._load_fluent_widgets
def fluent():
    assert events == ['splash-painted']
    events.append('fluent')
    if mode == 'fluent-error':
        raise RuntimeError('synthetic-fluent-error')
    load_fluent()
    if mode in ('exit-history', 'history-error', 'sigint-history'):
        from models.device_store import DeviceStore
        def history(stop):
            if mode == 'history-error':
                raise OSError('synthetic history failure')
            events.append('history-entered')
            app = QApplication.instance()
            if mode == 'sigint-history':
                QTimer.singleShot(0, app, interrupt_slot)
            else:
                QTimer.singleShot(0, app, lambda: app.exit(0))
            assert stop.wait(3)
            events.append('history-stopped')
        DeviceStore.load = history
main._load_fluent_widgets = fluent
class Window(QWidget):
    startup_aborted = Signal()
    def __init__(self, *, deferred_startup, device_history_loaded):
        assert deferred_startup
        assert device_history_loaded
        from models.device_store import DeviceStore
        assert DeviceStore.get_basic_devices_info() == (
            [] if mode == 'history-error' else [('Demo', 'Saved', '192.0.2.10:5555')]
        )
        super().__init__()
        self.phases = iter([40, 70, 85, 95, None])
    def advance_startup(self):
        value = next(self.phases)
        if mode == 'phase-error' and value == 70:
            raise RuntimeError('synthetic-phase-error')
        if mode == 'exit-partial' and value == 40:
            QTimer.singleShot(0, lambda: QApplication.instance().exit(0))
        return value
    def abort_startup(self):
        events.append('abort-started')
        def complete():
            events.append('abort-finished')
            self.deleteLater()
            self.startup_aborted.emit()
        QTimer.singleShot(0, complete)
    def paintEvent(self, event):
        events.append('window-painted')
        super().paintEvent(event)
        if mode != 'sigint-ready':
            QTimer.singleShot(0, lambda: QApplication.instance().exit(27))
    def closeEvent(self, event):
        if mode == 'sigint-ready' and 'close-finished' not in events:
            event.ignore()
            events.append('close-started')
            QTimer.singleShot(0, self, lambda: signal.raise_signal(signal.SIGINT))
            def finish():
                events.append('close-finished')
                self.close()
            QTimer.singleShot(10, self, finish)
        else:
            super().closeEvent(event)
sys.modules['gui.main_frame'] = SimpleNamespace(MainFrame=Window)
if mode == 'sigint-ready':
    from gui import startup
    class ObservedStartup(startup.StartupController):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.ready.connect(lambda window: QTimer.singleShot(0, window, interrupt_slot))
    startup.StartupController = ObservedStartup
if mode in ('writeback', 'writeback-error', 'exit-writeback'):
    from core.settings_manager import AppSettings
    original_save = AppSettings._save_atomic
    def save_settings(self, *args, **kwargs):
        assert 'splash-painted' in events, 'settings written before splash paint'
        assert threading.current_thread() is not threading.main_thread()
        events.append('settings-writeback')
        if mode == 'writeback-error':
            return False
        if mode == 'exit-writeback':
            release = threading.Event()
            app = QApplication.instance()
            def exit_during_writeback():
                events.append('exit-requested')
                app.exit(0)
                QTimer.singleShot(0, app, release.set)
            QTimer.singleShot(0, app, exit_during_writeback)
            assert release.wait(3), 'cleanup did not keep the Qt event loop alive'
            events.append('writeback-finished')
        return original_save(self, *args, **kwargs)
    AppSettings._save_atomic = save_settings
assert 'qfluentwidgets' not in sys.modules
try:
    code = main._run_gui()
except RuntimeError as error:
    assert mode in ('fluent-error', 'phase-error')
    assert str(error) == 'synthetic-' + mode
    code = 1
assert len(splashes) == 1
if mode.startswith('sigint-'):
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler
assert all(not splash.isVisible() for splash in splashes)
assert splashes[0].shutdown_count == 1
if mode in ('normal', 'history-error', 'writeback', 'writeback-error'):
    assert code == 27 and 'window-painted' in events
    if mode in ('writeback', 'writeback-error'):
        assert events.index('fluent') < events.index('settings-writeback')
        assert events.index('settings-writeback') < events.index('window-painted')
elif mode == 'phase-error':
    assert events[-2:] == ['abort-started', 'abort-finished']
elif mode == 'exit-partial':
    assert code == 0 and 'window-painted' not in events
    assert events[-2:] == ['abort-started', 'abort-finished']
elif mode == 'exit-early':
    assert code == 0 and 'window-painted' not in events
elif mode == 'exit-history':
    assert code == 0 and 'window-painted' not in events
    assert events[-2:] == ['history-entered', 'history-stopped']
elif mode == 'sigint-history':
    assert code == 0 and 'window-painted' not in events
    assert events[-3:] == ['history-entered', 'slot-completed', 'history-stopped']
elif mode == 'sigint-ready':
    assert code == 0 and events.count('close-started') == 1
    assert events.index('slot-completed') < events.index('close-started')
    assert events.index('close-started') < events.index('close-finished')
elif mode == 'exit-writeback':
    assert code == 0 and 'window-painted' not in events
    assert events[-2:] == ['exit-requested', 'writeback-finished']
print(json.dumps({'code': code, 'events': events}))
'''
    environment = dict(
        os.environ, LOCALAPPDATA=str(tmp_path), APPDATA=str(tmp_path),
        XDG_CONFIG_HOME=str(tmp_path), XDG_DATA_HOME=str(tmp_path),
        QT_QPA_PLATFORM="offscreen", PYTHONIOENCODING="utf-8",
    )
    history_file = tmp_path / "ADBLab" / "config" / "connected_devices.yaml"
    history_file.parent.mkdir(parents=True)
    history_file.write_text(
        "wifi:\n  ip: 192.0.2.10:5555\n  Brand: Demo\n  Model: Saved\n", encoding="utf-8",
    )
    if mode in ('writeback', 'writeback-error', 'exit-writeback'):
        (history_file.parent / "app_settings.json").write_text(
            json.dumps({"schema_version": 1, "ui_scale": 1.5}), encoding="utf-8",
        )
    result = subprocess.run(
        [sys.executable, "-c", script, mode], env=environment, capture_output=True,
        text=True, encoding="utf-8", timeout=20, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    if mode.startswith("sigint-"):
        assert "KeyboardInterrupt" not in result.stderr
    payload = json.loads(result.stdout.splitlines()[-1])
    assert payload["events"][0] == "splash-painted"
    if mode in ("fluent-error", "phase-error"):
        report = (tmp_path / "ADBLab" / "logs" / "startup-diagnostics.log").read_text("utf-8")
        assert "failed" in report and "RuntimeError" in report


@pytest.mark.parametrize("invalid_json", [False, True])
def test_gui_reads_scale_before_application_and_delivers_early_and_late_diagnostics(
    tmp_path, monkeypatch, invalid_json,
):
    settings_file = tmp_path / "settings.json"
    settings_file.write_text(
        "{" if invalid_json else json.dumps({
            "schema_version": 3, "ui_scale": 1.5, "language": "en_US",
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(settings_manager, "SETTINGS_FILE", str(settings_file))
    monkeypatch.setattr(settings_manager, "LEGACY_SETTINGS_FILE", str(tmp_path / "absent.json"))
    monkeypatch.setattr(settings_manager.AppSettings, "_instance", None)
    monkeypatch.setattr(settings_manager, "_error_sink", None)
    for key in ("QT_SCALE_FACTOR", "QT_ENABLE_HIGHDPI_SCALING", "QT_SCALE_FACTOR_ROUNDING_POLICY"):
        monkeypatch.delenv(key, raising=False)
    steps = []
    original_instance = settings_manager.AppSettings.instance

    def load_settings(**kwargs):
        steps.append("settings")
        assert kwargs == {"defer_migration_save": True}
        return original_instance(**kwargs)

    monkeypatch.setattr(settings_manager.AppSettings, "instance", staticmethod(load_settings))
    monkeypatch.setattr(main, "_load_fluent_widgets", lambda: steps.append("fluent"))

    class FakeApplication:
        def __init__(self, _argv):
            steps.append("application")
            assert os.environ.get("QT_SCALE_FACTOR") == (None if invalid_json else "1.5")

        def setWindowIcon(self, _icon):
            pass

        def exec(self):
            steps.append("event-loop")
            steps.append("splash-painted")
            from gui.startup_task import StartupTask
            for stage in startup.sequence:
                if isinstance(stage, StartupTask):
                    stage.start_work()
                    assert stage.wait(3000)
                    assert stage.error is None
            frame.show()
            startup.is_settled = True
            assert steps.index("translations") < steps.index("window")
            return 23

    class FakeStartup:
        error = None
        is_settled = False

        def handle_session_interrupts(self):
            return nullcontext()

        def __init__(self, splash, parent=None):
            nonlocal startup
            startup = self
            self.failed = Mock()
            self.cancelled = Mock()

        def start(self, sequence):
            steps.append("splash-shown")
            self.sequence = sequence

        def set_window(self, window):
            assert window is frame

    startup = None

    def install_translators(app, language):
        assert isinstance(app, FakeApplication)
        assert language == ("Auto" if invalid_json else "en_US")
        steps.append("translations")
        return ()

    logger = Mock()

    def create_logger():
        steps.append("logger")
        return logger

    def reload_fonts():
        steps.append("fonts")
        settings_manager._log_error("INFO", "late-diagnostic")

    frame = Mock()
    frame.advance_startup.side_effect = [40, 70, 85, 95, None]

    def create_frame(*, deferred_startup, device_history_loaded):
        assert deferred_startup
        assert device_history_loaded
        steps.append("window")
        return frame
    styles = SimpleNamespace(
        reload_from_settings=reload_fonts, set_accent_color=Mock(), switch_theme=Mock(),
    )
    monkeypatch.setattr("PySide6.QtWidgets.QApplication", FakeApplication)
    monkeypatch.setattr("utils.app_icon.load_app_icon", lambda accent: None)
    monkeypatch.setattr("PySide6.QtGui.QIcon", Mock())
    monkeypatch.setattr(main, "setup_qt_search_paths", Mock())
    monkeypatch.setattr("models.device_store.DeviceStore.load", lambda _cancel: None)
    monkeypatch.setitem(sys.modules, "gui.startup", SimpleNamespace(StartupController=FakeStartup))
    splash = Mock()

    def create_splash(*, parent, accent):
        assert accent == "#0F6CBD"
        assert isinstance(parent, FakeApplication)
        return splash

    monkeypatch.setitem(
        sys.modules, "gui.startup_process", SimpleNamespace(StartupSplashProcess=create_splash),
    )
    monkeypatch.setitem(
        sys.modules, "gui.widgets.startup_splash", SimpleNamespace(StartupSplash=Mock()),
    )
    monkeypatch.setitem(sys.modules, "core.log_service", SimpleNamespace(LogService=create_logger))
    monkeypatch.setitem(sys.modules, "gui.main_frame", SimpleNamespace(MainFrame=create_frame))
    monkeypatch.setitem(
        sys.modules, "gui.i18n", SimpleNamespace(install_translators=install_translators),
    )
    monkeypatch.setitem(sys.modules, "gui.styles", SimpleNamespace(BaseStyles=styles))
    if sys.platform == "win32":
        monkeypatch.setattr(
            main.ctypes.windll.shell32, "SetCurrentProcessExplicitAppUserModelID", Mock(),
        )

    assert main._run_gui() == 23
    assert steps == [
        "settings", "application", "splash-shown", "event-loop", "splash-painted",
        "fluent", "translations", "logger", "fonts", "window",
    ]
    frame.show.assert_called_once_with()
    splash.shutdown.assert_called_once_with()
    calls = [call.args for call in logger.log.call_args_list]
    if invalid_json:
        assert calls[0][0] == "WARNING"
        assert calls[0][1].startswith("Failed to load settings")
        assert len(calls) == 2
    else:
        assert len(calls) == 1
    assert calls[-1] == ("INFO", "late-diagnostic")


def test_cli_dispatch_never_applies_gui_scale_or_constructs_qt(tmp_path):
    script = """
import json, os, sys
import main
before = dict(os.environ)
calls = []
main._run_mobileperf_worker = lambda args: calls.append(['worker', args]) or 7
main._run_self_check = lambda args: calls.append(['self-check', args]) or 9
def forbidden_scale(value):
    raise AssertionError('CLI entered GUI scaling')
main._configure_gui_scaling = forbidden_scale
assert main._dispatch_cli(['--mobileperf-worker', '--config', 'synthetic.json']) == 7
assert main._dispatch_cli(['--self-check', 'packaging']) == 9
assert main._dispatch_cli([]) is None
assert dict(os.environ) == before
assert not any(name == 'PySide6' or name.startswith('PySide6.') for name in sys.modules)
print(json.dumps(calls))
"""
    environment = dict(os.environ, LOCALAPPDATA=str(tmp_path), XDG_CONFIG_HOME=str(tmp_path))
    result = subprocess.run(
        [sys.executable, "-c", script], env=environment, capture_output=True,
        text=True, timeout=15, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == [
        ["worker", ["--config", "synthetic.json"]], ["self-check", ["packaging"]],
    ]


def test_startup_splash_cli_bypasses_gui_settings_fluent_and_adb(tmp_path):
    """启动画面子模式直接进入轻量入口，不执行主应用设置、样式或设备初始化。"""
    script = """
import builtins, json, sys
from types import SimpleNamespace
import main

blocked = ('core.settings_manager', 'qfluentwidgets', 'gui.main_frame', 'controllers', 'models')
original_import = builtins.__import__
def guarded_import(name, *args, **kwargs):
    if any(name == prefix or name.startswith(prefix + '.') for prefix in blocked):
        raise AssertionError('splash CLI imported main application dependency: ' + name)
    return original_import(name, *args, **kwargs)
builtins.__import__ = guarded_import
def forbidden(*args, **kwargs):
    raise AssertionError('splash CLI entered main application initialization')
main._run_gui = forbidden
main._configure_gui_scaling = forbidden
main._load_fluent_widgets = forbidden
main.user_data_root = forbidden
calls = []
def run_splash(server_name):
    calls.append(server_name)
    return 17
sys.modules['gui.startup_worker'] = SimpleNamespace(run_startup_splash=run_splash)
assert main._dispatch_cli(['--startup-splash', 'synthetic-splash-server']) == 17
assert calls == ['synthetic-splash-server']
assert 'utils.adb_resolver' not in sys.modules
assert not any(
    name == prefix or name.startswith(prefix + '.')
    for name in sys.modules for prefix in blocked
)
print(json.dumps(calls))
"""
    environment = dict(
        os.environ, LOCALAPPDATA=str(tmp_path), APPDATA=str(tmp_path),
        XDG_CONFIG_HOME=str(tmp_path), XDG_DATA_HOME=str(tmp_path),
    )
    result = subprocess.run(
        [sys.executable, "-c", script], env=environment, capture_output=True,
        text=True, timeout=15, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(result.stdout) == ["synthetic-splash-server"]
    assert list(tmp_path.iterdir()) == []


def test_real_fluent_startup_import_omits_banner_and_preserves_later_output(tmp_path):
    """新进程首次导入真实依赖，避免 pytest 已缓存模块掩盖启动推广输出。"""

    script = """
import sys
import main
assert 'qfluentwidgets' not in sys.modules
print('before-import')
main._load_fluent_widgets()
assert 'qfluentwidgets.common.config' in sys.modules
main._load_fluent_widgets()
print('after-import')
print('stderr-marker', file=sys.stderr)
"""
    environment = dict(
        os.environ, LOCALAPPDATA=str(tmp_path), APPDATA=str(tmp_path),
        XDG_CONFIG_HOME=str(tmp_path), QT_QPA_PLATFORM="offscreen", PYTHONIOENCODING="utf-8",
    )
    result = subprocess.run(
        [sys.executable, "-c", script], env=environment, capture_output=True,
        text=True, encoding="utf-8", timeout=15, check=False,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout == "before-import\nafter-import\n"
    assert result.stderr == "stderr-marker\n"


@pytest.mark.parametrize("without_emoji", [False, True])
@pytest.mark.parametrize("import_fails", [False, True])
def test_fluent_loader_preserves_other_output_and_restores_stream_after_failure(
    monkeypatch, capsys, without_emoji, import_fails,
):
    """只移除完整广告，类似提示、stderr、部分行与导入异常均保留。"""

    alert = "\n\033[1;33m📢 Tips:\033[0m Example promotion\n"
    monkeypatch.setitem(
        sys.modules, "qfluentwidgets.common.config", SimpleNamespace(ALERT=alert),
    )
    error = ImportError("simulated missing GUI dependency")
    stderr_before = sys.stderr
    stdout_before = sys.stdout
    imports = []

    def import_fluent(name):
        imports.append(name)
        assert sys.stderr is stderr_before
        sys.stdout.write("ordinary partial output")
        print(alert.replace("📢", "") if without_emoji else alert)
        sys.stdout.write(" continues\n")
        print("Tips: normal application advice")
        print("import diagnostic", file=sys.stderr)
        if import_fails:
            raise error
        return SimpleNamespace()

    monkeypatch.setattr(main, "__import__", import_fluent, raising=False)
    if import_fails:
        with pytest.raises(ImportError) as raised:
            main._load_fluent_widgets()
        assert raised.value is error
    else:
        main._load_fluent_widgets()

    assert imports == ["qfluentwidgets"]
    assert sys.stdout is stdout_before
    assert sys.stderr is stderr_before
    captured = capsys.readouterr()
    assert captured.out == "ordinary partial output continues\nTips: normal application advice\n"
    assert captured.err == "import diagnostic\n"


def test_fluent_loader_supports_windowed_process_without_stdout(monkeypatch, capsys):
    """无控制台时正常导入，标准错误仍保留且不会制造额外的输出异常。"""

    alert = "\n📢 Tips: Example promotion\n"
    monkeypatch.setitem(
        sys.modules, "qfluentwidgets.common.config", SimpleNamespace(ALERT=alert),
    )

    def import_fluent(name):
        assert name == "qfluentwidgets"
        print(alert)
        print("ordinary stdout without console")
        print("windowed diagnostic", file=sys.stderr)
        return SimpleNamespace()

    monkeypatch.setattr(main, "__import__", import_fluent, raising=False)
    with monkeypatch.context() as context:
        context.setattr(sys, "stdout", None)
        main._load_fluent_widgets()
        assert sys.stdout is None
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "windowed diagnostic\n"


def test_gui_checks_native_capabilities_without_running_sample_batches(monkeypatch):
    """正常启动只校验接口，不执行可能随样本增长的整套构建自检。"""
    from core import native_backend

    checked = []
    monkeypatch.setattr(native_backend, "check_backend", lambda: pytest.fail("不应执行重型样本"))
    monkeypatch.setattr(native_backend, "native_backend", lambda: checked.append("loader"))

    class PlatformBoundary(Exception):
        pass

    def platform(*_args):
        assert checked == ["loader"]
        raise PlatformBoundary

    monkeypatch.setattr(main, "configure_gui_platform", platform)
    with pytest.raises(PlatformBoundary):
        main._run_gui_session(None)


@pytest.mark.parametrize("frozen", [True, False])
def test_gui_native_failure_explains_repair_without_console_or_workspace(
    tmp_path, monkeypatch, qt_application, frozen,
):
    from PySide6.QtWidgets import QMessageBox

    from core import native_backend

    monkeypatch.setattr(sys, "frozen", frozen, raising=False)
    monkeypatch.setattr(sys, "stderr", None)
    monkeypatch.setattr("utils.user_data.user_data_root", lambda: tmp_path)
    monkeypatch.setattr(
        settings_manager.AppSettings, "instance", lambda **_: pytest.fail("业务已启动"),
    )
    monkeypatch.setattr(main, "configure_gui_platform", lambda *args: False)
    monkeypatch.setattr(main.ctypes, "windll", None, raising=False)
    monkeypatch.setitem(sys.modules, "_adblab_native", None)
    monkeypatch.delenv("QT_QPA_PLATFORM", raising=False)
    monkeypatch.setenv("DISPLAY", ":77")
    shown = []
    monkeypatch.setattr(QMessageBox, "critical", lambda _, app, text: shown.append((app, text)))
    native_backend.native_backend.cache_clear()
    try:
        assert main._run_gui() == 1
    finally:
        native_backend.native_backend.cache_clear()
    assert len(shown) == 1
    title, text = shown[0]
    assert title == main.APP_NAME and "Rust" in text and f"API {native_backend.API_VERSION}" in text
    assert ("完整应用" if frozen else "scripts/build_native.py --build --install --verify") in text
    assert ("scripts/build_native.py" not in text) == frozen


def test_windowed_native_failure_uses_windows_dialog_without_qt(monkeypatch):
    from core.native_backend import API_VERSION

    box = Mock()
    monkeypatch.setattr(main.ctypes, "windll", SimpleNamespace(user32=box), raising=False)
    monkeypatch.setattr(main, "configure_gui_platform", lambda _: pytest.fail("不应依赖 Qt"))
    monkeypatch.setattr(sys, "stderr", None)
    main._report_native_failure(f"无法加载 Rust 计算模块 API {API_VERSION}。请重新安装。")
    box.MessageBoxW.assert_called_once_with(
        None, f"无法加载 Rust 计算模块 API {API_VERSION}。请重新安装。", main.APP_NAME, 0x10,
    )
