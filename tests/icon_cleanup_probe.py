"""在独立解释器里验证页面销毁和进程退出，避免递归运行其他测试文件。"""

import gc
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch


def assert_icon_cleanup(tmp_path: Path, scenario: str) -> None:
    """只运行指定页面的释放流程，同时检查结束标记和解释器退出码。"""
    environment = dict(os.environ)
    for name in (
        "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "LOCALAPPDATA", "APPDATA",
        "MOBILEPERF_LOG_DIR",
    ):
        directory = tmp_path / name.lower()
        directory.mkdir()
        environment[name] = str(directory)
    environment.update(QT_QPA_PLATFORM="offscreen", PYTHONUTF8="1", PYTHONFAULTHANDLER="1")
    result = subprocess.run(
        [sys.executable, "-B", "-m", "tests.icon_cleanup_probe", scenario],
        cwd=Path(__file__).resolve().parents[1],
        env=environment, capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=60,
    )
    diagnostic = f"exit={result.returncode}\n{result.stdout}\n{result.stderr}"
    assert result.returncode == 0, diagnostic
    assert f"released {scenario}" in result.stdout.splitlines(), diagnostic


def _exercise_app_page(page, app, *, table):
    from PySide6.QtGui import QColor

    from tests.app_manager_helpers import MetadataWorker, png
    from tests.ui_geometry_helpers import wait_until

    workers = []

    def create_worker(*args, **kwargs):
        worker = MetadataWorker(*args, **kwargs)
        workers.append(worker)
        return worker

    package = "example.icons"
    with patch("gui.features.app_manager.page.AppManagerWorker", create_worker):
        if not table:
            page._accept_android_user(0)
            page._active = page._activated_once = True
        page._populate([("Example", package, "Enabled", "User")])
        if table:
            page.view_toggle.click()
            app.processEvents()
            assert page.tree.isVisible()
            assert page.tree.header().sortIndicatorSection() == 1
            assert not page.view_toggle.icon().pixmap(24, 24).isNull()
            return
        wait_until(app, lambda: bool(workers))
        assert workers[0].operation == "load_metadata_batch"
        workers[0].app_metadata_loaded.emit({
            "package": package, "label": "应用", "version": "1.0", "installed": "",
            "fingerprint": "test:1",
        })
        workers[0].finish()
        wait_until(app, lambda: len(workers) == 2)
        assert workers[1].operation == "load_icon_batch"
        workers[1].app_icon_loaded.emit(package, png(), "")
        workers[1].finish()
        wait_until(app, lambda: page._icons_controller._worker is None)
        image = page.icon_list.topLevelItem(0).icon(0).pixmap(48, 48).toImage()
        assert image.pixelColor(24, 24) == QColor("#e61b72")


def _exercise_file_page(page, app):
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QPixmap

    page._on_ls_result("-rw-r--r-- 1 shell shell 2048 Sep 05 demo.png", False)
    app.processEvents()
    row = next(i for i in range(page.table.rowCount()) if page._file_name_at(i) == "demo.png")
    icon = page.table.model().index(row, page.TYPE_COL).data(Qt.ItemDataRole.DecorationRole)
    assert not icon.pixmap(page.table.iconSize()).isNull()
    preview = QPixmap(80, 60)
    preview.fill()
    page._show_image_preview("demo.png", preview)
    app.processEvents()
    assert page.preview_panel.isVisible()
    page._close_preview()
    assert page.browser_panel.isVisible()


def _run_cycle(app, scenario):
    from PySide6.QtTest import QSignalSpy
    from shiboken6 import isValid

    from tests.ui_lifecycle_helpers import cleanup_ui_windows

    if scenario == "files":
        from gui.features.file_explorer import FileExplorerPage

        page = FileExplorerPage(device_ip="synthetic")
    else:
        from gui.features.app_manager import AppManagerPage

        assert scenario in {"app-table", "app-icons"}
        page = AppManagerPage(device_ip="" if scenario == "app-table" else "synthetic")
    destroyed = QSignalSpy(page.destroyed)
    try:
        page.resize(900, 650)
        page.show()
        if scenario == "files":
            _exercise_file_page(page, app)
        else:
            _exercise_app_page(page, app, table=scenario == "app-table")
        assert page.close()
    finally:
        records = {}
        errors = cleanup_ui_windows([page], cleanup_records=records)
        assert not errors, errors
    assert destroyed.count() == 1 and not isValid(page)
    assert records[id(page)]["timer_stopped"]


if __name__ == "__main__":
    from PySide6.QtWidgets import QApplication

    application = QApplication([])
    # 第二次打开同一页可覆盖缓存复用和上一次窗口销毁后的晚到回调。
    for _ in range(2):
        _run_cycle(application, sys.argv[1])
        application.processEvents()
        gc.collect()
    print(f"released {sys.argv[1]}", flush=True)
