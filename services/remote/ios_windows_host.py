"""为一台 USB 预览提供独立 Windows 宿主与供应商切换工具的相邻目录。"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path

import psutil

from core.installer_update_process import locked_file
from core.windows_installation import (
    InstallationGuard,
    InstallationUnavailable,
    acquire_installation_guard,
)
from services.remote.ios_native import CaptureError
from services.remote.ios_native.windows import resolve_core_path
from utils.user_data import user_data_root

_SWITCH = "iPhoneMirror.UsbConfigurationSwitch.exe"


def _junction(source: Path, target: Path) -> None:
    """只创建指向已有安装资源的目录联接，无需复制资源或申请符号链接权限。"""
    import _winapi

    create = getattr(_winapi, "CreateJunction", None)
    if create is not None:
        try:
            create(str(source), str(target))
            return
        except OSError:
            # 某些卷不支持联接。仅处理本轮在新目录中创建的这一项。
            if target.is_dir():
                if target.samefile(source):
                    return
                target.rmdir()
    target.symlink_to(source, target_is_directory=True)


def _wait_for_helper(path: Path) -> None:
    """上游恢复时可留下独立进程；只等本会话路径，不终止正在还原 USB 的进程。"""
    target = os.path.normcase(str(path))
    owned = []
    for process in psutil.process_iter(["name"]):
        if (process.info.get("name") or "").casefold() != _SWITCH.casefold():
            continue
        try:
            if os.path.normcase(process.exe()) == target:
                owned.append(process)
        except psutil.NoSuchProcess:
            continue
    if owned:
        _, active = psutil.wait_procs(owned, timeout=65)
        if active:
            raise CaptureError("cleanup_failed")


def _layout(
    directory: Path, core: Path, created: list[Path], locks: ExitStack,
) -> tuple[list[str], dict[str, str]]:
    """仅复制固定组件；核心、解码器和 Qt 继续从其原始受信位置加载。"""
    def copy(source: Path) -> Path:
        target = directory / source.name
        created.append(target)
        shutil.copyfile(source, target)
        locks.enter_context(locked_file(target))
        return target

    helper = core.with_name(_SWITCH)
    usb = core.with_name("libusb0.dll")
    if not helper.is_file() or not usb.is_file():
        raise CaptureError("switch_helper_missing")
    # 原版切换程序使用静态 C++ 运行库；唯一随包导入是同目录 libusb0.dll。
    # 两份文件的读锁覆盖复制与间接启动，阻止同路径替换后混入不同版本。
    for original in (helper, usb):
        locks.enter_context(locked_file(original))
        copy(original)
    env = os.environ.copy()
    env["ADBLAB_IPHONE_MIRROR_CORE"] = str(core)
    if getattr(sys, "frozen", False):
        executable = Path(sys.executable)
        internal = executable.parent / "_internal"
        meipass = getattr(sys, "_MEIPASS", "")
        if not meipass or not internal.is_dir() or not internal.samefile(meipass):
            raise CaptureError("backend_incompatible")
        staged = copy(executable)
        junction = directory / "_internal"
        created.append(junction)
        _junction(internal, junction)
        if not junction.samefile(internal):
            raise CaptureError("backend_incompatible")
        env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
        return [str(staged), "--ios-mirror-worker"], env

    base = Path(sys.base_prefix)
    executable = Path(getattr(sys, "_base_executable", None) or sys.executable)
    library = f"python{sys.version_info.major}{sys.version_info.minor}.dll"
    if not executable.is_file() or not (base / library).is_file():
        raise CaptureError("backend_incompatible")
    staged = copy(executable)
    copy(base / library)
    for name in ("python3.dll", "vcruntime140.dll", "vcruntime140_1.dll"):
        runtime = base / name
        if runtime.is_file():
            copy(runtime)
    main = Path(__file__).resolve().parents[2] / "main.py"
    env["PYTHONHOME"] = str(base)
    site_packages = Path(sys.prefix, "Lib", "site-packages")
    env["PYTHONPATH"] = os.pathsep.join((str(main.parent), str(site_packages)))
    env["PYTHONNOUSERSITE"] = "1"
    return [str(staged), str(main), "--ios-mirror-worker"], env


def _remove_layout(directory: Path, created: list[Path]) -> None:
    # 只删除准备阶段登记的名称；联接永远不交给递归删除。
    for path in reversed(created):
        try:
            if path.name == "_internal" and not path.is_symlink():
                path.rmdir()
            else:
                path.unlink()
        except FileNotFoundError:
            continue
    directory.rmdir()


def _release_guard(guard: InstallationGuard) -> None:
    try:
        guard.close()
    except OSError as error:
        raise CaptureError("cleanup_failed") from error


@contextmanager
def windows_worker_launch() -> Iterator[tuple[list[str], dict[str, str]]]:
    """从准备到 worker 与其子进程退出持有布局，调用方须在 with 中等待 worker。"""
    with ExitStack() as installation:
        try:
            if getattr(sys, "frozen", False):
                guard = acquire_installation_guard(Path(sys.executable))
                if guard is not None:
                    installation.callback(_release_guard, guard)
            core = resolve_core_path()
            root = user_data_root() / "cache" / "ios-preview"
            root.mkdir(parents=True, exist_ok=True)
            directory = Path(tempfile.mkdtemp(prefix="usb-", dir=root))
        except (OSError, InstallationUnavailable) as error:
            raise CaptureError("backend_missing") from error

        files: list[Path] = []
        can_remove = True
        try:
            with ExitStack() as locks:
                try:
                    command, env = _layout(directory, core, files, locks)
                except (ImportError, OSError, ValueError) as error:
                    raise CaptureError("backend_incompatible") from error
                can_remove = False
                try:
                    yield command, env
                finally:
                    try:
                        _wait_for_helper(directory / _SWITCH)
                    except (OSError, psutil.Error) as error:
                        raise CaptureError("cleanup_failed") from error
                    can_remove = True
        finally:
            if can_remove:
                try:
                    _remove_layout(directory, files)
                except OSError as error:
                    raise CaptureError("cleanup_failed") from error
