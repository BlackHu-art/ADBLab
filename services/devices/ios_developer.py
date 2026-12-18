"""发现设备开发工具的隔离解释器和配套 worker，供前台查询与 HID 共用。"""

import importlib.util
import os
import sys
from collections.abc import Callable
from pathlib import Path

from utils.resource_path import resource_path
from utils.user_data import user_data_root


def developer_worker_command(
    *, data_root: Callable[[], Path] = user_data_root,
) -> list[str] | None:
    """只采用明确配置、应用专用环境或当前源码解释器，避免从 PATH 启动同名程序。"""
    if sys.platform not in {"darwin", "win32"}:
        return None
    external = os.environ.get("ADBLAB_IOS_HID_PYTHON")
    if external:
        python = Path(external)
    else:
        venv = data_root() / "tools" / "ios-hid"
        python = venv / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
        if (not python.is_file() and not getattr(sys, "frozen", False)
                and importlib.util.find_spec("pymobiledevice3") is not None):
            python = Path(sys.executable)
    worker = Path(resource_path("services/remote/ios_native/hid_worker.py"))
    if not python.is_absolute() or not python.is_file() or not worker.is_file():
        return None
    return [str(python), "-I", "-u", str(worker)]
