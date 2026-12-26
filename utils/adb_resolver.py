"""按内置工具、显式环境变量、Android SDK 和系统 PATH 的顺序解析 ADB 路径。"""

import hashlib
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass

from utils import adb_debug
from utils.resource_path import resource_path
from utils.runtime_tools import bundled_tool_path
from utils.tool_manifest import get_tool_bundle, macos_tool_candidates

_adb_path: str | None = None
_resolved: bool = False
_cache_lock = threading.RLock()
_cache_generation = 0

# 用户选定的客户端："auto" 表示按候选顺序自动选择，其余为命名来源或绝对路径。
CLIENT_PREFERENCE_AUTO = "auto"
CLIENT_SOURCE_TOKENS = frozenset({
    CLIENT_PREFERENCE_AUTO, "bundled", "runtime_cache", "env", "sdk_home", "sdk_root",
    "sdk_local", "PATH", "sdk_macos", "homebrew_arm64", "homebrew_x64",
})
SDK_SOURCE_TOKENS = frozenset({"sdk_home", "sdk_root", "sdk_local", "sdk_macos"})
_client_preference = CLIENT_PREFERENCE_AUTO
# 本机策略按进程文件名拦截 adb.exe，每次启动大约 6 秒且几乎不占 CPU。
# 同目录换名后 DLL 仍能加载，版本检查大约 0.1 秒。
_FAST_CLIENT_NAME = "adblab-adb.exe"
_fast_client_lock = threading.Lock()
_logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class AdbCandidate:
    """一个候选 ADB 客户端；不存在的候选也保留，供界面解释"为什么没识别到"。"""

    source: str
    path: str

    @property
    def exists(self) -> bool:
        """PATH 来源由 shutil.which 保证存在，其余按文件系统判断。"""

        if self.source in _PRE_VALIDATED_SOURCES:
            return True
        return bool(self.path) and os.path.isfile(self.path)


def _client_digest(path: str) -> bytes:
    """校验实际可执行内容，避免同大小更新或错误副本被当作当前客户端。"""

    with open(path, "rb") as source:
        return hashlib.file_digest(source, "sha256").digest()


def client_executable(path: str) -> str:
    """返回 Windows 同目录换名副本；校验内容后原子发布，失败保留原客户端。

    临时文件归本次调用所有，发布前不可被其他进程当作可执行副本；原文件及 DLL 不改写。
    """

    if sys.platform != "win32" or not path:
        return path
    if os.path.basename(path).lower() != "adb.exe":
        return path
    if not os.path.isfile(path):
        return path
    target = os.path.join(os.path.dirname(path), _FAST_CLIENT_NAME)
    with _fast_client_lock:
        temporary: str | None = None
        try:
            source_digest = _client_digest(path)
            if os.path.isfile(target) and _client_digest(target) == source_digest:
                return target
            descriptor, temporary = tempfile.mkstemp(
                prefix=f".{_FAST_CLIENT_NAME}.", suffix=".tmp", dir=os.path.dirname(path) or ".",
            )
            os.close(descriptor)
            shutil.copyfile(path, temporary)
            if _client_digest(temporary) != _client_digest(path):
                return path
            os.replace(temporary, target)
            temporary = None
        except OSError:
            return path
        finally:
            if temporary is not None:
                try:
                    os.unlink(temporary)
                except FileNotFoundError:
                    pass
                except OSError:
                    _logger.warning("无法清理 ADB 客户端临时副本。")
    return target


def set_client_preference(value: object) -> str:
    """注入用户选定的客户端来源或绝对路径，并让下一次解析重新开始。"""

    global _client_preference
    text = str(value).strip() if value is not None else ""
    with _cache_lock:
        _client_preference = text or CLIENT_PREFERENCE_AUTO
        invalidate_adb_path_cache()
        return _client_preference


def client_preference() -> str:
    """返回当前注入的客户端选择；默认自动。"""

    with _cache_lock:
        return _client_preference


# Windows 下复用无控制台窗口标志，避免每次执行 ADB 时弹出命令行窗口。
CF = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0


def invalidate_adb_path_cache() -> None:
    """清除解析缓存，使下一次解析重新扫描全部候选。

    显式「重新检测」或切换客户端路径后必须调用：否则进程内会一直复用首次解析
    结果，启动时未安装的 platform-tools 在用户安装后也不会被识别。
    """

    global _adb_path, _resolved, _cache_generation
    with _cache_lock:
        _cache_generation += 1
        _adb_path = None
        _resolved = False


@dataclass(frozen=True)
class FrozenAdbClient:
    """只冻结客户端选择，实际文件可用性仍由后台调用方检查。"""

    path: str | None
    generation: int | None = None

    def resolve(self) -> str | None:
        """冷缓存沿用统一来源筛选；提交后重新检测或切换来源不得悄悄改向。"""
        if self.generation is None:
            return self.path
        with _cache_lock:
            if self.generation != _cache_generation:
                return None
        selected = resolve_adb_path()
        with _cache_lock:
            if self.generation != _cache_generation:
                return None
        return os.path.abspath(selected) if selected else None


def freeze_adb_client() -> FrozenAdbClient:
    """不扫描磁盘；已解析结果按路径冻结，尚未解析的选择按缓存代次冻结。"""
    with _cache_lock:
        if not _resolved:
            return FrozenAdbClient(None, _cache_generation)
        path = _adb_path
    return FrozenAdbClient(os.path.abspath(path) if path else None)


def _adb_executable_name() -> str:
    """返回当前平台使用的 ADB 可执行文件名。"""

    return "adb.exe" if sys.platform == "win32" else "adb"


def _bundled_candidate() -> tuple[str, str] | None:
    """返回当前平台内置候选；来源区分随包资源与 onefile 运行时缓存副本。"""

    bundle = get_tool_bundle()
    if bundle is None:
        return None
    bundled = bundled_tool_path(bundle.directory, bundle.adb)
    source_path = resource_path(os.path.join(bundle.directory, bundle.adb))
    source = (
        "bundled" if os.path.normcase(os.path.abspath(bundled)) == os.path.normcase(
            os.path.abspath(source_path)
        ) else "runtime_cache"
    )
    return source, bundled


def _environment_candidate() -> tuple[str, str] | None:
    """读取显式 ADB_PATH 环境变量；Windows 上它排在内置客户端之后。"""

    value = os.environ.get("ADB_PATH", "").strip()
    return ("env", value) if value else None


def _sdk_candidates() -> list[tuple[str, str]]:
    """按 Android SDK 环境变量推导 platform-tools 下的候选，只读环境变量不扫盘。"""

    roots = [
        ("sdk_home", os.environ.get("ANDROID_HOME", "")),
        ("sdk_root", os.environ.get("ANDROID_SDK_ROOT", "")),
    ]
    if sys.platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA", "")
        if local_app_data:
            roots.append(("sdk_local", os.path.join(local_app_data, "Android", "Sdk")))
    candidates: list[tuple[str, str]] = []
    seen: set[str] = set()
    for source, root in roots:
        text = str(root).strip()
        if not text:
            continue
        path = os.path.join(text, "platform-tools", _adb_executable_name())
        key = os.path.normcase(os.path.abspath(path))
        if key in seen:
            continue
        seen.add(key)
        candidates.append((source, path))
    return candidates


# shutil.which 只返回已存在的可执行文件，不需要再次查询文件系统。
_PRE_VALIDATED_SOURCES = frozenset({"PATH"})


def _candidates() -> list[tuple[str, str]]:
    """保留原有候选顺序，再追加 macOS 默认 SDK 与 Homebrew 安装位置。"""

    candidates: list[tuple[str, str]] = []
    bundled = _bundled_candidate()
    if bundled is not None:
        candidates.append(bundled)
    environment = _environment_candidate()
    if environment is not None:
        candidates.append(environment)
    candidates.extend(_sdk_candidates())
    found = shutil.which("adb")
    if found:
        candidates.append(("PATH", found))
    if sys.platform == "darwin":
        candidates.append((
            "sdk_macos", os.path.expanduser("~/Library/Android/sdk/platform-tools/adb"),
        ))
        candidates.extend(
            (source, path) for source, path in macos_tool_candidates("adb")
            if os.path.isfile(path)
        )
    return candidates


def list_adb_candidates() -> list[AdbCandidate]:
    """返回设置界面展示并可探测的候选（含不可用项）。

    包含应用内置、环境变量 ADB_PATH、系统 PATH 和已安装的 Homebrew：Android SDK 位置仍留在
    自动解析链里做兜底，但不参与界面展示与版本探测，避免冷启动时逐个启动
    多个 adb 客户端拖慢识别。
    """

    return [
        AdbCandidate(source, path)
        for source, path in _candidates()
        if source not in SDK_SOURCE_TOKENS
    ]


def _preferred_candidates(
    candidates: list[tuple[str, str]], preferred: str,
) -> list[tuple[str, str]]:
    """按用户选择过滤候选；绝对路径只保留该文件，缺失时不静默换用其它 adb。"""

    if os.path.isabs(preferred):
        return [("custom", preferred)]
    if preferred in {"bundled", "runtime_cache"}:
        return [item for item in candidates if item[0] in {"bundled", "runtime_cache"}]
    return [item for item in candidates if item[0] == preferred]


def resolve_adb_path() -> str | None:
    """查找可用的 ADB 可执行文件，并在首次解析后缓存结果。

    先看当前平台内置工具，再按显式 ADB_PATH、Android SDK platform-tools、系统 PATH
    的顺序兜底，macOS 最后追加默认 SDK 和 Homebrew；未交付内置包的架构只使用外部工具。
    需要重新扫描时清除解析缓存。
    """

    global _adb_path, _resolved
    while True:
        with _cache_lock:
            generation = _cache_generation
            preference = _client_preference
            cached, selected = _resolved, _adb_path
        if cached:
            adb_debug.event("resolve_result", selected_adb=selected, cached=True)
            return selected

        if adb_debug.enabled():
            adb_debug.event(
                "resolve_start", frozen=bool(getattr(sys, "frozen", False)),
                application=sys.executable, resource_root=resource_path(""),
            )
        selected = None
        source = "missing"
        candidates = _candidates()
        if preference != CLIENT_PREFERENCE_AUTO:
            candidates = _preferred_candidates(candidates, preference)
        for name, candidate in candidates:
            exists = name in _PRE_VALIDATED_SOURCES or bool(candidate) and os.path.isfile(candidate)
            if exists and name not in _PRE_VALIDATED_SOURCES and sys.platform != "win32":
                exists = os.access(candidate, os.X_OK)
            adb_debug.event("resolve_candidate", source=name, candidate=candidate, exists=exists)
            if exists:
                selected, source = candidate, name
                break
        with _cache_lock:
            # 同代仅接纳首次发布的结果，慢查询晚到时不得改写已冻结的客户端。
            if generation != _cache_generation or _resolved:
                continue
            _adb_path = selected
            _resolved = True
        adb_debug.event("resolve_result", selected_adb=selected, source=source, cached=False)
        return selected


def adb_path() -> str:
    """返回已解析的 ADB 路径；不可用时回退为命令名 adb。"""

    path = resolve_adb_path()
    return path if path else "adb"
