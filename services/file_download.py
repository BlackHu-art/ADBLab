"""将设备内容写入明确的宿主路径，不让 ADB 递归解释设备提供的文件名。"""

from __future__ import annotations

import os
import posixpath
import re
import stat
import tempfile
import threading
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from core.exec import CommandRunner
from services.file_explorer import (
    PreviewVersion,
    parse_preview_version,
    preview_version_command,
    shell_quote,
)
from utils.adb_artifacts import ArtifactError, publish_new_file

# 每个设备页面有自己的队列。同一原文件的多个名字共享发布权，只在登记时持锁。
_publishing: set[tuple[int, int]] = set()
_publication_lock = threading.Lock()


def local_child_path(
    directory: str, name: str, *, windows: bool | None = None, check_existing: bool = False,
) -> str:
    """GUI 仅做词法校验；后台落盘必须开启 check_existing，拒绝链接重定向。"""
    windows = os.name == "nt" if windows is None else windows
    if (not name or name in {".", ".."} or "/" in name or "\\" in name
            or any(char in name for char in "\0\r\n")):
        raise ArtifactError("文件名不能安全保存到本机，请先重命名。")
    if windows and (
        re.search(r'[<>:"|?*\x00-\x1f]', name)
        or name.endswith((".", " "))
        or re.fullmatch(r"(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])", name.split(".")[0], re.I)
    ):
        raise ArtifactError("文件名与 Windows 路径规则冲突，请先重命名。")
    root = Path(directory).resolve() if check_existing else Path(os.path.abspath(directory))
    child = root / name
    # 已存在的本地链接或 Windows junction 不能将下载重定向到另一位置。
    if check_existing and (child.is_symlink() or child.resolve() != child):
        raise ArtifactError("下载目标包含本地链接，请选择其他目录。")
    return str(child)


def default_save_path(directory: str, name: str) -> str:
    """非法设备名称不进入系统文件对话框；仍允许用户显式选择另存名称。"""
    try:
        return local_child_path(directory, name)
    except ValueError:
        return os.path.abspath(directory) + os.sep


def _target_identity(path: Path) -> tuple[int, ...] | None:
    """已有目录允许合并，已有文件还须核对传输期间的内容变化。"""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISDIR(info.st_mode):
        return info.st_dev, info.st_ino
    if stat.S_ISREG(info.st_mode):
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns
    raise ArtifactError("下载目标不是普通文件或目录，请选择其他位置。")


@dataclass(frozen=True)
class _DownloadTarget:
    path: Path
    previous: tuple[int, ...] | None

    def check(self) -> None:
        if _target_identity(self.path) != self.previous:
            raise ArtifactError("下载目标已变化，请确认后重新下载。")

    def publish(self, temporary: str, cancelled: Callable[[], bool]) -> None:
        """下载成功后独占提交。同一原文件只能替换一次，其他文件不等待网络卷上的操作。"""
        if self.previous is None:
            publish_new_file(temporary, self.path)
            return
        identity = self.previous[0], self.previous[1]
        with _publication_lock:
            if identity in _publishing:
                raise ArtifactError("下载目标正被其他任务占用，请确认后重试。")
            _publishing.add(identity)
        try:
            # 先取得发布权再复核。已完成发布的旧批次即使释放了登记，也无法被迟到的批次覆盖。
            self.check()
            if cancelled():
                raise InterruptedError("下载已取消")
            os.replace(temporary, self.path)
        finally:
            with _publication_lock:
                _publishing.remove(identity)


def _prepare_targets(
    directory: Path, names: Sequence[str], cancelled: Callable[[], bool],
) -> dict[str, _DownloadTarget]:
    """后台逐层预检，使用实际卷的独占创建规则判定大小写及 Unicode 等价名称。"""
    targets = {}
    for name in names:
        if cancelled():
            raise InterruptedError("下载已取消")
        local = Path(local_child_path(str(directory), name, check_existing=True))
        if name in targets:
            raise ArtifactError("下载文件重名，请分别另存为。")
        targets[name] = _DownloadTarget(local, _target_identity(local))
    if len(targets) <= 1:
        return targets
    try:
        # 新目录尚未创建时在其父目录预检，不在用户目标路径留下空占位。
        parent = directory if directory.is_dir() else directory.parent
        with tempfile.TemporaryDirectory(prefix=".adblab-names-", dir=parent) as probe:
            for name in targets:
                if cancelled():
                    raise InterruptedError("下载已取消")
                try:
                    (Path(probe) / name).touch(exist_ok=False)
                except FileExistsError as exc:
                    raise ArtifactError("目标目录无法区分所选重名文件，请分别另存为。") from exc
    except InterruptedError:
        raise
    except OSError as exc:
        raise ArtifactError("无法检查下载文件名，请选择其他保存目录。") from exc
    return targets


class DownloadBatch:
    """同一目录的多选下载共用一次后台预检；页面队列保证各传输线程串行访问。"""

    def __init__(self, names: tuple[str, ...]):
        self._names = names
        self._targets: dict[str, _DownloadTarget] | None = None
        self._error = ""

    def target(self, path: Path, cancelled: Callable[[], bool]) -> _DownloadTarget:
        """首个实际执行的下载检查全批，已发现的冲突不能被后续下载绕过。"""
        if self._error:
            raise ArtifactError(self._error)
        if self._targets is None:
            try:
                self._targets = _prepare_targets(path.parent, self._names, cancelled)
            except InterruptedError:
                raise
            except (ValueError, OSError) as exc:
                self._error = str(exc) if isinstance(exc, ArtifactError) else "下载目录检查失败。"
                raise ArtifactError(self._error) from exc
        target = self._targets.get(path.name)
        if target is None or target.path.parent != path.parent.resolve():
            raise ArtifactError("下载目标与已选目录不符，请重新选择。")
        return target


class SafeFileDownload:
    """逐层校验目录，按原始字节下载普通文件；取消/失败不发布未完成文件。

    符号链接按目标内容下载，祖先目标循环拒绝；不在本地创建符号链接。目录批次失败时
    保留已完成文件，与既有部分成功语义一致。远端必须支持 find -print0 和 readlink -f。
    """

    def __init__(self, device: str, cancelled: Callable[[], bool], progress: Callable[[str], None]):
        self.device = device
        self.cancelled = cancelled
        self.progress = progress

    def _capture(self, command: str, path: Path, *, timeout: float = 120) -> None:
        if self.cancelled():
            raise InterruptedError("下载已取消")
        marker = f"ADBLAB_PULL_END_{uuid.uuid4().hex}".encode("ascii")
        command = f"({command}) && printf %s {shell_quote(marker.decode())}"
        # 旧 adbd 的 shell -T 仍可能转换 LF，此处使用 exec-out 保留原始文件字节。
        result = CommandRunner.run_to_file(
            ["adb", "-s", self.device, "exec-out", command], str(path),
            timeout=timeout, cancelled=self.cancelled,
        )
        if self.cancelled():
            raise InterruptedError("下载已取消")
        if not result.success:
            raise OSError("设备下载失败，请检查连接和读取权限。")
        # 执行通道可能不传播远端退出码；确认完整尾标记后才允许发布正文。
        with path.open("r+b") as stream:
            size = stream.seek(0, os.SEEK_END)
            if size < len(marker):
                raise OSError("设备未返回完整文件。")
            stream.seek(-len(marker), os.SEEK_END)
            if stream.read() != marker:
                raise OSError("设备未返回完整文件。")
            stream.truncate(size - len(marker))

    def download(
        self, remote: str, destination: str, *, batch: DownloadBatch | None = None,
        file_only: bool = False, verify_preview: bool = False,
    ) -> PreviewVersion | None:
        """阻塞下载到精确目标；既有目录合并，同名文件会被原子替换。

        destination 不附加设备 basename；取消或失败不发布半成品。必须在后台线程调用，
        目录批量下载入口不会再次确认同名覆盖。仅文件的预览直接在读取时检查普通文件，
        即使目标已变成目录也不枚举其子项。
        """
        if not remote.startswith("/") or any(char in remote for char in "\0\r\n"):
            raise ArtifactError("设备路径无效，请刷新文件列表。")
        # 符号链接后的 .. 由设备文件系统解析；宿主词法归一化会下载另一个对象。
        path = Path(destination).absolute()
        # 单文件另存为可采用用户命名，但现有链接仍不能改变落盘归属。
        if batch is None:
            target = _prepare_targets(path.parent, [path.name], self.cancelled)[path.name]
        else:
            target = batch.target(path, self.cancelled)
        if file_only:
            target.check()
            stat = preview_version_command(remote) if verify_preview else ""
            return self._copy_file(shell_quote(remote), target, stat)
        with tempfile.TemporaryDirectory(prefix="adblab-pull-") as temporary:
            self._copy(remote, target, Path(temporary) / "metadata", frozenset())

    def _copy(
        self, remote: str, target: _DownloadTarget, metadata: Path, ancestors: frozenset[str],
    ) -> None:
        if self.cancelled():
            raise InterruptedError("下载已取消")
        target.check()
        quoted = shell_quote(remote)
        self._capture(
            f"if [ -d {quoted} ]; then readlink -f -- {quoted}; "
            f"elif [ -f {quoted} ]; then printf FILE; else exit 1; fi",
            metadata, timeout=30,
        )
        with metadata.open("rb") as stream:
            kind = stream.read(8193)
        if len(kind) > 8192:
            raise ArtifactError("设备目录信息过长。")
        if kind != b"FILE":
            canonical = kind.decode("utf-8", errors="strict").removesuffix("\n")
            if (not canonical.startswith("/") or "\n" in canonical or "\r" in canonical
                    or "\0" in canonical or canonical in ancestors or len(ancestors) >= 128):
                raise ArtifactError("设备目录循环或路径无效，已停止下载。")
            # NUL 分隔避免空白、换行和伪造 ls 行改变子项边界；整层先验证再落盘。
            self._capture(
                f"find {shell_quote(remote.rstrip('/') + '/')} -mindepth 1 -maxdepth 1 -print0",
                metadata, timeout=30,
            )
            with metadata.open("rb") as stream:
                raw = stream.read(8 * 1024 * 1024 + 1)
            if len(raw) > 8 * 1024 * 1024 or raw and not raw.endswith(b"\0"):
                raise ArtifactError("设备目录列表不完整或过大。")
            names = []
            prefix = remote.rstrip("/") + "/"
            for encoded in raw.split(b"\0")[:-1]:
                child = encoded.decode("utf-8", errors="strict")
                if not child.startswith(prefix):
                    raise ArtifactError("设备目录列表包含越界路径。")
                names.append(child[len(prefix):])
            children = _prepare_targets(target.path, names, self.cancelled)
            if self.cancelled():
                raise InterruptedError("下载已取消")
            target.check()
            target.path.mkdir(exist_ok=target.previous is not None)
            for name, local in children.items():
                self._copy(posixpath.join(remote, name), local, metadata, ancestors | {canonical})
            return
        self._copy_file(quoted, target)

    @staticmethod
    def _preview_version(path: Path, marker: bytes) -> PreviewVersion | None:
        """只在随机结束标记已确认后剥离元数据。版本不可用时仍可显示，禁止缓存。"""
        with path.open("r+b") as stream:
            start = max(0, stream.seek(0, os.SEEK_END) - 512)
            stream.seek(start)
            tail, found, raw = stream.read().rpartition(marker)
            if not found:
                raise OSError("设备未返回完整文件。")
            length = start + len(tail)
            stream.truncate(length)
        version = parse_preview_version(raw.decode("ascii", errors="replace"))
        return version if version and version.size == length else None

    def _copy_file(
        self, quoted: str, target: _DownloadTarget, stat_command: str = "",
    ) -> PreviewVersion | None:
        """同一条设备命令核对文件类型、读取正文和确认结束。两种入口共用发布约束。"""
        descriptor, temporary = tempfile.mkstemp(prefix=".adblab-pull-", dir=target.path.parent)
        try:
            os.close(descriptor)
            command = f"[ -f {quoted} ] && cat -- {quoted}"
            marker = ""
            if stat_command:
                # 缺少 stat 的旧设备仍能打开图片。捕获其标准输出，避免诊断混入图片字节。
                marker = f"ADBLAB_PREVIEW_{uuid.uuid4().hex}"
                stat = f"$({stat_command} 2>/dev/null)"
                command = (
                    f"before={stat} || before=; {command} && {{ after={stat} || after=; "
                    f'[ "$before" = "$after" ] || before=; printf "%s%s" {marker} "$before"; }}'
                )
            self._capture(command, Path(temporary), timeout=3600)
            version = self._preview_version(Path(temporary), marker.encode()) if marker else None
            if self.cancelled():
                raise InterruptedError("下载已取消")
            target.publish(temporary, self.cancelled)
            self.progress("文件下载完成")
            return version
        finally:
            Path(temporary).unlink(missing_ok=True)
