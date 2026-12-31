"""验证设备文件下载的路径约束、内容完整性和失败清理。"""

import os
import re
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.exec import CommandResult
from services.file_download import (
    DownloadBatch,
    SafeFileDownload,
    default_save_path,
    local_child_path,
)


@pytest.mark.parametrize("name", [
    "../escape", "/absolute", "..\\escape", "C:escape", "C:\\escape", "\\\\server\\share",
    "file:stream", "CON", "NUL.txt", "COM1.log", "LPT¹", "name.", "name ", "a\x00b", "a\nb",
])
def test_windows_device_names_cannot_escape_or_alias_host_files(tmp_path, name):
    with pytest.raises(ValueError):
        local_child_path(str(tmp_path), name, windows=True)


@pytest.mark.parametrize("name", [" leading.txt", "draft  final.txt", "资料.txt", "report-old.txt"])
def test_valid_download_names_are_not_silently_renamed(tmp_path, name):
    assert local_child_path(str(tmp_path), name, windows=True) == str(tmp_path / name)


def test_unsafe_dialog_default_stays_inside_selected_directory(tmp_path):
    assert default_save_path(str(tmp_path), "../escape") == str(tmp_path) + os.sep


@pytest.mark.parametrize("case_sensitive", [True, False])
def test_batch_probe_uses_volume_rules_and_is_shared_across_transfers(
    tmp_path, monkeypatch, case_sensitive,
):
    """模拟两类 Windows 目录的独占创建规则，不依赖测试机本身的大小写设置。"""
    names = ("A.txt", "a.txt")
    paths = [tmp_path / name for name in names]
    created = []

    def touch(path, *, exist_ok):
        assert not exist_ok and path.parent.parent == tmp_path
        key = path.name if case_sensitive else path.name.lower()
        if key in created:
            raise FileExistsError
        created.append(key)

    monkeypatch.setattr(Path, "touch", touch)
    batch = DownloadBatch(names)
    if case_sensitive:
        assert [batch.target(path, lambda: False).path.name for path in paths] == list(names)
        assert created == list(names)
    else:
        for path in paths:
            with pytest.raises(ValueError, match="重名"):
                batch.target(path, lambda: False)
        assert created == ["a.txt"]
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("cause", ["cancel", "denied"])
def test_batch_preflight_cleans_probe_and_never_transfers(tmp_path, monkeypatch, cause):
    names = ("first", "second")
    stopped = threading.Event()
    original = Path.touch
    batch = DownloadBatch(names)

    def touch(path, *, exist_ok):
        original(path, exist_ok=exist_ok)
        if cause == "cancel":
            stopped.set()
        else:
            raise PermissionError("private path")

    monkeypatch.setattr(Path, "touch", touch)
    monkeypatch.setattr(SafeFileDownload, "_capture", lambda *_a, **_k: pytest.fail("ADB called"))
    download = SafeFileDownload("mock", stopped.is_set, lambda _: None)
    for name in names:
        with pytest.raises(InterruptedError if cause == "cancel" else ValueError) as error:
            download.download(f"/{name}", str(tmp_path / name), batch=batch)
        assert "private path" not in str(error.value)
    assert not list(tmp_path.iterdir())


def test_batch_preflight_rejects_newly_created_later_target(tmp_path, monkeypatch):
    names = ("first", "second")
    batch = DownloadBatch(names)
    first, second = [tmp_path / name for name in names]

    def capture(self, command, path, **kwargs):
        assert "second" not in command
        path.write_bytes(b"" if "cat --" in command else b"FILE")

    monkeypatch.setattr(SafeFileDownload, "_capture", capture)
    download = SafeFileDownload("mock", lambda: False, lambda _: None)
    download.download("/first", str(first), batch=batch)
    second.write_bytes(b"external")
    with pytest.raises(ValueError, match="变化"):
        download.download("/second", str(second), batch=batch)
    assert first.read_bytes() == b"" and second.read_bytes() == b"external"
    assert set(tmp_path.iterdir()) == {first, second}


@pytest.mark.parametrize("before", [None, b"old file"])
def test_download_rejects_an_external_target_change_during_transfer(tmp_path, monkeypatch, before):
    destination = tmp_path / "saved"
    if before:
        destination.write_bytes(before)

    def capture(self, command, path, **kwargs):
        if "cat --" not in command:
            path.write_bytes(b"FILE")
            return
        path.write_bytes(b"downloaded")
        external = tmp_path / "external"
        external.write_bytes(b"external content")
        os.replace(external, destination)

    monkeypatch.setattr(SafeFileDownload, "_capture", capture)
    with pytest.raises((ValueError, OSError)):
        SafeFileDownload("mock", lambda: False, lambda _: None).download("/file", str(destination))
    assert destination.read_bytes() == b"external content"
    assert list(tmp_path.iterdir()) == [destination]


def test_download_detects_same_size_replacement_with_original_time(tmp_path, monkeypatch):
    destination = tmp_path / "saved.bin"
    destination.write_bytes(b"old data")
    original = destination.stat()

    def capture(self, command, path, **kwargs):
        if "cat --" not in command:
            path.write_bytes(b"FILE")
            return
        path.write_bytes(b"downloaded")
        external = tmp_path / "external"
        external.write_bytes(b"new data")
        os.utime(external, ns=(original.st_atime_ns, original.st_mtime_ns))
        os.replace(external, destination)

    monkeypatch.setattr(SafeFileDownload, "_capture", capture)
    with pytest.raises(ValueError, match="变化"):
        SafeFileDownload("mock", lambda: False, lambda _: None).download("/file", str(destination))
    assert destination.read_bytes() == b"new data"
    assert list(tmp_path.iterdir()) == [destination]


def test_two_downloads_cannot_both_replace_the_same_original(tmp_path, monkeypatch):
    """两个设备页面独立调度，提交同一已有文件时仅允许一个成功，不阻塞其他目录。"""
    destination = tmp_path / "saved.bin"
    destination.write_bytes(b"previous")
    other = tmp_path / "other" / "saved.bin"
    other.parent.mkdir()
    other.write_bytes(b"previous")
    original_replace = os.replace
    publishing, release = threading.Event(), threading.Event()

    def capture(self, command, path, **kwargs):
        path.write_bytes(self.device.encode() if "cat --" in command else b"FILE")

    def delayed_replace(source, target):
        if Path(source).read_bytes() == b"first":
            publishing.set()
            assert release.wait(5)
        original_replace(source, target)

    def download(device, target):
        SafeFileDownload(device, lambda: False, lambda _: None).download("/file", str(target))

    monkeypatch.setattr(SafeFileDownload, "_capture", capture)
    monkeypatch.setattr(os, "replace", delayed_replace)
    with ThreadPoolExecutor(max_workers=3) as pool:
        first = pool.submit(download, "first", destination)
        try:
            assert publishing.wait(2)
            second = pool.submit(download, "second", destination)
            pool.submit(download, "third", other).result(timeout=2)
            with pytest.raises(ValueError, match="占用|变化"):
                second.result(timeout=2)
        finally:
            release.set()
        first.result(timeout=2)
    assert destination.read_bytes() == b"first"
    assert other.read_bytes() == b"third"
    assert not list(tmp_path.rglob(".adblab-pull-*"))


def test_failed_download_publication_releases_original_for_retry(tmp_path, monkeypatch):
    destination = tmp_path / "saved.bin"
    destination.write_bytes(b"previous")

    def capture(self, command, path, **kwargs):
        path.write_bytes(b"retried" if "cat --" in command else b"FILE")

    def fail(*_args):
        raise PermissionError("destination busy")

    monkeypatch.setattr(SafeFileDownload, "_capture", capture)
    attempt = SafeFileDownload("mock", lambda: False, lambda _: None)
    with monkeypatch.context() as blocked:
        blocked.setattr(os, "replace", fail)
        with pytest.raises(PermissionError):
            attempt.download("/file", str(destination))
    assert destination.read_bytes() == b"previous"
    attempt.download("/file", str(destination))
    assert destination.read_bytes() == b"retried"
    assert list(tmp_path.iterdir()) == [destination]


@pytest.mark.parametrize("names", [("Name.txt", "name.txt"), ("é.txt", "e\u0301.txt")])
def test_directory_download_honors_destination_volume_aliases(tmp_path, monkeypatch, names):
    destination = tmp_path / "download"
    destination.mkdir()
    first = destination / names[0]
    second = destination / names[1]
    first.write_bytes(b"old")
    aliases = second.exists()
    progress = []

    def capture(self, command, path, **kwargs):
        if command.startswith("find "):
            payload = b"".join(f"/device/{name}\0".encode() for name in names)
        elif "cat --" in command:
            payload = next(name for name in names if name in command).encode()
        else:
            payload = b"FILE" if ".txt" in command else b"/device\n"
        path.write_bytes(payload)

    monkeypatch.setattr(SafeFileDownload, "_capture", capture)
    transfer = SafeFileDownload("mock", lambda: False, progress.append)
    if aliases:
        with pytest.raises(ValueError, match="重名"):
            transfer.download("/device", str(destination))
        assert not progress and first.read_bytes() == b"old"
        assert list(destination.iterdir()) == [first]
    else:
        transfer.download("/device", str(destination))
        assert len(progress) == 2
        assert [first.read_bytes(), second.read_bytes()] == [name.encode() for name in names]
        assert len(list(destination.iterdir())) == 2


def test_download_preserves_binary_bytes_when_legacy_shell_expands_linefeeds(tmp_path, monkeypatch):
    content = bytes(range(256)) + b"\x00first\nsecond\r\nthird\rfourth\n\x00"
    destination = tmp_path / "saved.bin"
    destination.write_bytes(b"original")
    progress = []

    def run(cmd, output_path, *, timeout, cancelled):
        assert cmd[:3] == ["adb", "-s", "synthetic-device"]
        assert not cancelled()
        marker = re.search(r"ADBLAB_PULL_END_[a-f0-9]+", cmd[-1])[0].encode()
        if "cat --" in cmd[-1]:
            payload = content + marker
        else:
            assert "printf FILE" in cmd[-1]
            payload = b"FILE" + marker
        # 旧 shell 通道即使带 -T 也可能转换 LF；exec-out 保留原始字节。
        if cmd[3:-1] == ["shell", "-T"]:
            payload = payload.replace(b"\n", b"\r\n")
        else:
            assert cmd[3:-1] == ["exec-out"]
        Path(output_path).write_bytes(payload)
        return CommandResult(success=True)

    monkeypatch.setattr("services.file_download.CommandRunner.run_to_file", run)

    SafeFileDownload("synthetic-device", lambda: False, progress.append).download(
        "/device/file", str(destination),
    )

    assert destination.read_bytes() == content
    assert progress == ["文件下载完成"]
    assert not list(tmp_path.glob(".adblab-pull-*"))


@pytest.fixture
def shell_device(monkeypatch):
    if os.name == "nt":
        pytest.skip("Local POSIX shell probe requires a POSIX host")
    calls = []

    def run(cmd, output_path, timeout, cancelled):
        assert cmd[:4] == ["adb", "-s", "synthetic-device", "exec-out"]
        assert not cancelled()
        calls.append(cmd[-1])
        with open(output_path, "wb") as stream:
            completed = subprocess.run(
                ["sh", "-c", cmd[-1]], stdout=stream, stderr=subprocess.PIPE,
                timeout=timeout, check=False,
            )
        return SimpleNamespace(success=completed.returncode == 0)

    monkeypatch.setattr("services.file_download.CommandRunner.run_to_file", run)
    return calls


def test_regular_only_preview_rejects_a_directory_without_listing_it(tmp_path, shell_device):
    remote = tmp_path / "now a directory.png"
    remote.mkdir()
    (remote / "child").write_bytes(b"data")
    destination = tmp_path / "preview"
    destination.write_bytes(b"existing")
    download = SafeFileDownload("synthetic-device", lambda: False, lambda _: pytest.fail("发布"))
    with pytest.raises(OSError, match="设备下载失败"):
        download.download(str(remote), str(destination), file_only=True)
    assert len(shell_device) == 1 and "find " not in shell_device[0]
    assert destination.read_bytes() == b"existing"
    assert not list(tmp_path.glob(".adblab-pull-*"))


def test_regular_only_preview_requires_completion_before_publication(tmp_path, monkeypatch):
    destination = tmp_path / "preview"
    destination.write_bytes(b"old")

    def truncated(cmd, output_path, **kwargs):
        assert "[ -f " in cmd[-1] and "ADBLAB_PULL_END_" in cmd[-1]
        Path(output_path).write_bytes(b"incomplete" * 50)
        return CommandResult(success=True)

    monkeypatch.setattr("services.file_download.CommandRunner.run_to_file", truncated)
    download = SafeFileDownload("synthetic-device", lambda: False, lambda _: pytest.fail("发布"))
    with pytest.raises(OSError, match="完整文件"):
        download.download("/photo.png", str(destination), file_only=True)
    assert destination.read_bytes() == b"old"
    assert not list(tmp_path.glob(".adblab-pull-*"))


def test_download_tree_keeps_binary_empty_and_quoted_files(tmp_path, shell_device):
    remote = tmp_path / "device"
    remote.mkdir()
    (remote / "empty").mkdir()
    (remote / " sub").mkdir()
    content = bytes(range(256)) * 20
    (remote / " sub" / "a'$();.bin").write_bytes(content)
    (remote / "zero").write_bytes(b"")
    destination = tmp_path / "download"
    SafeFileDownload("synthetic-device", lambda: False, lambda _: None).download(
        str(remote), str(destination),
    )
    assert (destination / " sub" / "a'$();.bin").read_bytes() == content
    assert (destination / "zero").read_bytes() == b""
    assert (destination / "empty").is_dir()
    assert not list(destination.rglob(".adblab-pull-*"))


@pytest.mark.parametrize("directory", [False, True], ids=["file", "directory"])
def test_download_keeps_symlink_parent_semantics(tmp_path, shell_device, directory):
    logical = tmp_path / "logical"
    logical.mkdir()
    physical = tmp_path / "physical"
    (physical / "nested").mkdir(parents=True)
    (logical / "alias").symlink_to(physical / "nested", target_is_directory=True)
    if directory:
        (logical / "files").mkdir()
        (physical / "files").mkdir()
        name = "files/note.txt"
        remote = f"{logical}/alias/../files/"
    else:
        name = "note.txt"
        remote = f"{logical}/alias/../note.txt"
    (logical / name).write_bytes(b"wrong logical target")
    (physical / name).write_bytes(b"expected physical target")
    destination = tmp_path / "download"

    SafeFileDownload("synthetic-device", lambda: False, lambda _: None).download(
        remote, str(destination),
    )

    saved = destination / "note.txt" if directory else destination
    assert saved.read_bytes() == b"expected physical target"
    assert (logical / name).read_bytes() == b"wrong logical target"


def test_download_does_not_remove_missing_parent_component(tmp_path, shell_device):
    remote = tmp_path / "device"
    remote.mkdir()
    (remote / "note.txt").write_bytes(b"must not be downloaded")
    destination = tmp_path / "saved.txt"
    destination.write_bytes(b"original local content")

    with pytest.raises(OSError):
        SafeFileDownload("synthetic-device", lambda: False, lambda _: None).download(
            f"{remote}/missing/../note.txt", str(destination),
        )

    assert destination.read_bytes() == b"original local content"
    assert not list(tmp_path.glob(".adblab-pull-*"))


def test_local_symlink_cannot_redirect_recursive_download(tmp_path, shell_device):
    remote = tmp_path / "device"
    remote.mkdir()
    (remote / "redirect").mkdir()
    (remote / "redirect" / "victim").write_text("new")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "victim").write_text("old")
    destination = tmp_path / "download"
    destination.mkdir()
    (destination / "redirect").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match="链接"):
        SafeFileDownload("synthetic-device", lambda: False, lambda _: None).download(
            str(remote), str(destination),
        )
    assert (outside / "victim").read_text() == "old"


def test_remote_symlink_cycle_fails_without_unbounded_directory_growth(tmp_path, shell_device):
    remote = tmp_path / "device"
    remote.mkdir()
    (remote / "loop").symlink_to(remote, target_is_directory=True)
    destination = tmp_path / "download"
    with pytest.raises(ValueError, match="循环"):
        SafeFileDownload("synthetic-device", lambda: False, lambda _: None).download(
            str(remote), str(destination),
        )
    assert not (destination / "loop").exists()


@pytest.mark.parametrize("child", [b"../escape", b"C:escape", b"a\\..\\escape", b"bad\xff"])
def test_untrusted_recursive_child_is_checked_before_any_file_write(tmp_path, monkeypatch, child):
    import services.file_download as download_module

    def capture(self, command, path, **_kwargs):
        path.write_bytes(b"/device/" + child + b"\0" if "find " in command else b"/device\n")

    native_validator = local_child_path
    monkeypatch.setattr(
        download_module, "local_child_path",
        lambda directory, name, **kwargs: native_validator(directory, name, windows=True, **kwargs),
    )
    monkeypatch.setattr(SafeFileDownload, "_capture", capture)
    destination = tmp_path / "download"
    with pytest.raises((ValueError, UnicodeDecodeError)):
        SafeFileDownload("synthetic-device", lambda: False, lambda _: None).download(
            "/device", str(destination),
        )
    assert not destination.exists()


@pytest.mark.parametrize("failure", ["cancel", "missing-marker", "command-error"])
def test_partial_content_never_replaces_original_file(tmp_path, monkeypatch, failure):
    original = tmp_path / "saved"
    original.write_bytes(b"original")
    aborted = threading.Event()

    def run(cmd, output_path, **_kwargs):
        marker = re.search(r"ADBLAB_PULL_END_[a-f0-9]+", cmd[-1])[0].encode()
        if "cat --" not in cmd[-1]:
            Path(output_path).write_bytes(b"FILE" + marker)
            return SimpleNamespace(success=True)
        Path(output_path).write_bytes(b"partial")
        if failure == "cancel":
            aborted.set()
        return SimpleNamespace(success=failure != "command-error")

    monkeypatch.setattr("services.file_download.CommandRunner.run_to_file", run)
    with pytest.raises(OSError):
        SafeFileDownload("synthetic-device", aborted.is_set, lambda _: None).download(
            "/device/file", str(original),
        )
    assert original.read_bytes() == b"original"
    assert not list(tmp_path.glob(".adblab-pull-*"))


@pytest.mark.ui
def test_pull_worker_cancel_unblocks_raw_download_without_publishing(monkeypatch, tmp_path):
    from models.file_explorer_worker import TransferWorker

    reading = threading.Event()
    terminal = []
    worker = TransferWorker("synthetic-device", ["pull", "/file", str(tmp_path / "file")])

    def run(cmd, output_path, *, cancelled, **kwargs):
        reading.set()
        assert worker._aborted.wait(2)
        assert cancelled()
        return SimpleNamespace(success=False)

    monkeypatch.setattr("services.file_download.CommandRunner.run_to_file", run)
    worker.result_ready.connect(lambda *args: terminal.append(args))
    worker.start()
    try:
        assert reading.wait(2)
        worker.abort()
        assert worker.wait(2000)
        assert not worker.is_active()
        assert not terminal
        assert not (tmp_path / "file").exists()
    finally:
        worker.abort()
        worker.wait(2000)


@pytest.mark.ui
@pytest.mark.parametrize("operation", ["pull", "save-as", "batch", "batch-collision"])
def test_gui_download_entries_never_submit_untrusted_default_paths(
    monkeypatch, tmp_path, qt_application, operation,
):
    from unittest.mock import Mock

    from gui.dialogs.file_explorer_ops import FileExplorerOps

    root = str(tmp_path)
    names = ["a.txt", "a.txt"] if operation == "batch-collision" else ["normal.txt", "../outside"]
    frame = SimpleNamespace(
        _closing=False, _can_operate=lambda: True, device_ip="synthetic-device",
        current_path="/device", _dpath=lambda *parts: "/".join(parts),
        root_cb=SimpleNamespace(isChecked=lambda: False),
        table=SimpleNamespace(),
        _file_name_at=lambda index: names[index],
    )
    frame.table.selectedIndexes = lambda: [SimpleNamespace(row=lambda i=i: i) for i in range(2)]
    ops = FileExplorerOps(frame)
    monkeypatch.setattr(ops, "_global_save_dir", lambda: root)
    batch = Mock()
    monkeypatch.setattr(ops, "_enqueue_batch", batch)
    failure = Mock()
    monkeypatch.setattr(ops, "_on_file_op_done", failure)
    defaults = []

    def save_dialog(_frame, _title, default):
        defaults.append(default)
        return "", ""

    monkeypatch.setattr("gui.dialogs.file_explorer_ops.QFileDialog.getSaveFileName", save_dialog)
    monkeypatch.setattr(
        "gui.dialogs.file_explorer_ops.QFileDialog.getExistingDirectory", lambda *args: root,
    )
    monkeypatch.setattr(
        Path, "resolve", lambda *args, **kwargs: pytest.fail("GUI must not probe filesystem"),
    )
    if operation == "pull":
        ops._pull_file("../outside")
    elif operation == "save-as":
        # 对话框打开前按真实页面保存预览身份和文档修订号，取消选择仍不得发起写入。
        frame._preview_request_id = 1
        frame._preview_full_path = "/device/note.txt"
        frame.preview_text_edit = Mock()
        frame.preview_text_edit.document.return_value.revision.return_value = 3
        ops._save_as("../outside", b"content")
    else:
        ops._pull_selected()
        failure.assert_called_once()
        assert failure.call_args.args[1] is True
    batch.assert_not_called()
    assert defaults == ([] if operation.startswith("batch") else [root + os.sep])


@pytest.mark.parametrize("names", [("A.txt", "a.txt"), ("café.txt", "cafe\u0301.txt")])
def test_macos_recursive_download_rejects_aliases_before_replacing_files(
    tmp_path, monkeypatch, names,
):
    def capture(self, command, path, **_kwargs):
        if command.startswith("find "):
            path.write_bytes(b"".join(f"/device/{name}\0".encode() for name in names))
        elif command.startswith("if "):
            path.write_bytes(b"FILE" if ".txt" in command else b"/device\n")
        else:
            path.write_bytes(b"new")

    # 探测目录按不区分大小写且规范化 Unicode 的卷模拟，与测试宿主所在卷无关。
    def touch(path, *, exist_ok):
        assert not exist_ok
        if path.name == names[1]:
            raise FileExistsError

    monkeypatch.setattr(Path, "touch", touch)
    monkeypatch.setattr("sys.platform", "darwin")
    monkeypatch.setattr(SafeFileDownload, "_capture", capture)
    original = tmp_path / names[0]
    original.write_bytes(b"original")
    progress = []
    with pytest.raises(ValueError, match="重名"):
        SafeFileDownload("synthetic-device", lambda: False, progress.append).download(
            "/device", str(tmp_path),
        )
    assert original.read_bytes() == b"original"
    assert progress == []


@pytest.mark.parametrize("metadata", ["stable", "changed", "wrong_size", "missing"])
def test_preview_captures_original_bytes_and_file_version_together(
    tmp_path, shell_device, monkeypatch, metadata,
):
    from services import file_download

    payload = b"binary\0ADBLAB_PREVIEW_fake|not-a-version\xff\r\n"
    remote = tmp_path / "sample ' \u03a9.dat"
    remote.write_bytes(payload)
    destination = tmp_path / "preview"
    version = (f"{len(payload)}|3|2026-09-13 12:30:00.123456789 +0800|"
               "2026-09-13 12:30:00.234567891 +0800")
    # 同一 shell 中先后两次获取版本，第二次可观察到不同的结果。
    if metadata == "missing":
        command = "false"
    elif metadata == "changed":
        command = f"if [ -n \"$before\" ]; then echo 'changed'; else echo '{version}'; fi"
    else:
        reported = version if metadata == "stable" else "123|" + version.split("|", 1)[1]
        command = f"echo '{reported}'"
    monkeypatch.setattr(file_download, "preview_version_command", lambda _: command)
    download = SafeFileDownload("synthetic-device", lambda: False, lambda _: None)
    result = download.download(str(remote), str(destination), file_only=True, verify_preview=True)
    assert len(shell_device) == 1
    expected = file_download.parse_preview_version(version) if metadata == "stable" else None
    assert result == expected
    assert destination.read_bytes() == payload
    assert not list(tmp_path.glob(".adblab-pull-*"))


def test_preview_incomplete_version_trailer_never_overwrites_previous_file(tmp_path, monkeypatch):
    destination = tmp_path / "preview"
    destination.write_bytes(b"old")

    def truncated(cmd, output_path, **kwargs):
        marker = re.search(r"ADBLAB_PULL_END_[a-f0-9]+", cmd[-1])[0].encode()
        Path(output_path).write_bytes(b"no-version-field" + marker)
        return CommandResult(success=True)

    monkeypatch.setattr("services.file_download.CommandRunner.run_to_file", truncated)
    download = SafeFileDownload("synthetic-device", lambda: False, lambda _: pytest.fail("发布"))
    with pytest.raises(OSError, match="完整文件"):
        download.download("/photo.png", str(destination), file_only=True, verify_preview=True)
    assert destination.read_bytes() == b"old"
    assert not list(tmp_path.glob(".adblab-pull-*"))
