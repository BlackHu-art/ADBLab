"""应用备份与恢复完整事务；保留阶段取消、原子发布及逐写用户核验。"""

from __future__ import annotations

import os
import posixpath
import shutil
import stat
import tempfile
import threading
import zipfile
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING

from services.apps.actions import command_error
from services.apps.package_details import is_safe_package
from utils.adb_artifacts import (
    ArtifactError,
    artifact_size_command,
    check_artifact_size,
    publish_new_file,
    validate_pulled_artifact,
)
from utils.archive import safe_extract_zip, validate_zip_archive

if TYPE_CHECKING:
    from services.apps.queries import QueryExecutor


_BACKUP_CONFLICT = "备份目标已被占用或更改，请确认后重试。"
_publishing: set[tuple[int, int]] = set()
_publication_lock = threading.Lock()


def _backup_identity(path: str) -> tuple[int, ...] | None:
    """仅同名普通文件可更新。由目标卷判断是否重名，再核对目录项的原始拼写。"""
    try:
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(info.st_mode):
            raise ArtifactError(_BACKUP_CONFLICT)
        directory, name = os.path.split(path)
        with os.scandir(directory or ".") as entries:
            if not any(entry.name == name for entry in entries):
                raise ArtifactError("备份文件名与其他应用冲突，请选择其他目录。")
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns
    except OSError as exc:
        raise ArtifactError(_BACKUP_CONFLICT) from exc


def _publish_backup(
    staged: str, path: str, previous: tuple[int, ...] | None, cancelled: Callable[[], bool],
) -> bool:
    """新建时拒绝覆盖，更新时仅允许一个设备任务替换原件。仅取消返回 False。"""
    if cancelled():
        return False
    if previous is None:
        publish_new_file(staged, path)
        return True
    # 不在进程锁内执行文件系统调用，以免慢盘阻塞其他目录的发布。
    identity = previous[0], previous[1]
    with _publication_lock:
        if identity in _publishing:
            raise ArtifactError(_BACKUP_CONFLICT)
        _publishing.add(identity)
    try:
        if _backup_identity(path) != previous:
            raise ArtifactError(_BACKUP_CONFLICT)
        if cancelled():
            return False
        try:
            os.replace(staged, path)
        except OSError as exc:
            raise ArtifactError(_BACKUP_CONFLICT) from exc
        return True
    finally:
        with _publication_lock:
            _publishing.remove(identity)


def _apk_files(directory: str) -> list[str]:
    """备份和恢复使用同一扩展名规则，避免漏装大小写不同的拆分包。"""
    return [
        os.path.join(root, name)
        for root, _, files in os.walk(directory)
        for name in files
        if name.lower().endswith(".apk")
    ]


def _apk_manifest(archive: zipfile.ZipFile) -> list[tuple[str, int]]:
    """保留相对路径、长度和重复成员，不能让同名覆盖掩盖缺失的拆分包。"""
    return sorted(
        (member.filename, member.file_size) for member in archive.infolist()
        if not member.is_dir() and member.filename.lower().endswith(".apk")
    )


def backup_app(
    package: str,
    save_dir: str,
    user_id: int,
    *,
    execute: QueryExecutor,
    cancelled: Callable[[], bool],
    progress: Callable[[str, str], None],
    log: Callable[[str], None],
    feedback: Callable[[str, str], None],
    failure: Callable[[str], None],
    completed: Callable[[str], None],
    translate: Callable[[str], str] = str,
) -> None:
    """串行拉取后在目标目录暂存压缩；仅在发布前未取消时原子替换旧归档。"""
    def report_failure(exc: Exception) -> None:
        failure(translate("Backup failed for {package}: {reason}").format(
            package=package,
            reason=translate(str(exc)) if isinstance(exc, ArtifactError) else str(exc),
        ))

    if not is_safe_package(package):
        failure(f"Invalid package: {package}")
        return
    final_path = os.path.join(save_dir, f"backup_{package}.zip")
    try:
        previous = _backup_identity(final_path)
    except ArtifactError as exc:
        report_failure(exc)
        return
    progress(package, "Fetching APK paths")
    r = execute("shell", f"pm path --user {user_id} {package}")
    if not r.success:
        failure(f"Backup failed for {package}: {command_error(r, 'failed to fetch APK paths')}")
        return
    paths = [
        line.replace("package:", "").strip()
        for line in r.stdout.strip().splitlines()
        if line.strip()
    ]
    if not paths:
        failure(f"No APK for {package}")
        return
    with tempfile.TemporaryDirectory(prefix=f"bk_{package}_") as tmp:
        progress(package, f"Pulling {len(paths)} APKs")
        # 页面按设备串行调度，备份内部也串行，避免嵌套并发放大进程预算。
        pull_results = []
        for path in paths:
            if cancelled():
                return
            pull_results.append(execute("pull", path, tmp))
        failed_pulls = [
            command_error(result, f"pull failed for {path}")
            for path, result in zip(paths, pull_results)
            if not result.success
        ]
        if failed_pulls:
            failure(
                f"Backup failed for {package}: {len(failed_pulls)}/{len(paths)} "
                f"APK pulls failed; {failed_pulls[0]}"
            )
            return
        if cancelled():
            log(f"Backup aborted for {package}")
            feedback("info", f"Backup aborted: {package}")
            return

        pulled_apks = _apk_files(tmp)
        if len(pulled_apks) != len(paths):
            failure(
                f"Backup failed for {package}: expected {len(paths)} APKs, "
                f"found {len(pulled_apks)} after pull"
            )
            return

        try:
            # 按原设备路径核对每一份安装包，不能只比较整批大小或依赖目录枚举顺序。
            local_files = {os.path.basename(path): path for path in pulled_apks}
            expected = []
            for remote, result in zip(paths, pull_results):
                local = local_files.pop(posixpath.basename(remote), None)
                if local is None:
                    raise ArtifactError("下载的安装包名称与设备不符，请重新获取。")
                size = validate_pulled_artifact(local, result.stdout)
                if cancelled():
                    return
                probe = execute("shell", artifact_size_command(remote), cancellable=True)
                if cancelled():
                    log(f"Backup aborted for {package}")
                    feedback("info", f"Backup aborted: {package}")
                    return
                check_artifact_size(size, probe.success, probe.stdout)
                expected.append((os.path.relpath(local, tmp).replace(os.sep, "/"), size))
            os.makedirs(save_dir, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix=".adblab_backup_", dir=save_dir) as archive_tmp:
                archive_base = os.path.join(archive_tmp, f"backup_{package}")
                staged_path = shutil.make_archive(archive_base, "zip", tmp)
                with zipfile.ZipFile(staged_path, "r") as zf:
                    validate_zip_archive(zf, tmp)
                    if _apk_manifest(zf) != sorted(expected):
                        raise ArtifactError("备份中的 APK 名称、数量或大小与下载结果不符。")
                if not _publish_backup(staged_path, final_path, previous, cancelled):
                    log(f"Backup aborted for {package}")
                    feedback("info", f"Backup aborted: {package}")
                    return
        except Exception as exc:
            report_failure(exc)
            return
        log(f"Backup: {final_path}")
        completed("backup")


def restore_apps(
    files: Sequence[str],
    *,
    execute: QueryExecutor,
    cancelled: Callable[[], bool],
    confirm_user: Callable[[], int | None],
    log: Callable[[str], None],
    feedback: Callable[[str, str], None],
    failure: Callable[[str], None],
    completed: Callable[[str], None],
    translate: Callable[[str], str] = str,
) -> None:
    """安全解压并在每次安装前复核固定用户；取消和失败保留已完成安装与原计数时点。"""
    if not files:
        return
    succeeded = 0
    failed = 0
    installed = 0

    def report_cancelled() -> bool:
        # 安装不可回滚；停止后续写入并保留已完成数量，不能发布完整成功。
        if not cancelled():
            return False
        message = f"Restore cancelled: {installed} APKs installed, {succeeded} archives completed"
        log(message)
        feedback("warning", message)
        return True

    for i, zp in enumerate(files):
        if report_cancelled():
            return
        app = os.path.basename(zp).replace("backup_", "").replace(".zip", "")
        try:
            with tempfile.TemporaryDirectory(prefix=f"rs_{app}_") as tmp:
                with zipfile.ZipFile(zp, "r") as zf:
                    safe_extract_zip(zf, tmp)
                    sizes = sorted(size for _, size in _apk_manifest(zf))
                if report_cancelled():
                    return
                apks = _apk_files(tmp)
                if not apks:
                    raise RuntimeError("backup contains no APK files")
                if sorted(validate_pulled_artifact(path) for path in apks) != sizes:
                    raise ArtifactError("解压后的 APK 数量或大小与备份不符。")
                is_split = len(apks) > 1 and any(
                    os.path.basename(a).lower() == "base.apk" for a in apks
                )
                if report_cancelled():
                    return
                # 用户复核可能阻塞；返回有效身份后还须确认期间没有撤销这次恢复。
                if is_split:
                    user_id = confirm_user()
                    if user_id is None or report_cancelled():
                        return
                    install_result = execute(
                        "install-multiple", "--user", str(user_id), "-r", *apks, timeout=120
                    )
                    if not install_result.success:
                        raise RuntimeError(command_error(install_result, "install-multiple failed"))
                    installed += len(apks)
                else:
                    for a in apks:
                        if report_cancelled():
                            return
                        user_id = confirm_user()
                        if user_id is None or report_cancelled():
                            return
                        install_result = execute(
                            "install", "--user", str(user_id), "-r", a, timeout=120
                        )
                        if not install_result.success:
                            raise RuntimeError(command_error(install_result, "install failed"))
                        installed += 1
            succeeded += 1
            log(f"Restored ({i + 1}/{len(files)}): {os.path.basename(zp)}")
        except Exception as e:
            failed += 1
            failure(translate("Restore failed ({index}/{total}) for {name}: {reason}").format(
                index=i + 1, total=len(files), name=os.path.basename(zp),
                reason=translate(str(e)) if isinstance(e, ArtifactError) else str(e),
            ))
    if report_cancelled():
        return
    if failed:
        message = f"Restore incomplete: {succeeded} succeeded, {failed} failed"
        log(message)
        feedback("warning" if succeeded else "error", message)
        return
    log(f"Restore complete: {succeeded}/{len(files)} succeeded")
    completed("restore")
