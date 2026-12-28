import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest

from core.exec import CommandResult
from models.app_manager_worker import AppManagerWorker


@pytest.fixture(autouse=True)
def known_android_user(monkeypatch):
    # 这里验证安装/取消阶段，用户查询本身由 worker 用户回归覆盖。
    monkeypatch.setattr(AppManagerWorker, "_read_current_user", lambda self: 0)


@pytest.mark.parametrize(
    ("archive_name", "members", "expected_modes"),
    [
        ("ordinary.zip", ["one.apk", "two.apk"], ["install", "install"]),
        ("base.apk-backup.zip", ["one.apk", "two.apk"], ["install", "install"]),
        ("ordinary.zip", ["base.apk-folder/one.apk", "two.apk"], ["install", "install"]),
        ("ordinary.zip", ["not-base.apk", "two.apk"], ["install", "install"]),
        ("ordinary.zip", ["base.apk", "split.apk"], ["install-multiple"]),
    ],
)
def test_restore_chooses_split_mode_only_from_exact_apk_basename(
    tmp_path, archive_name, members, expected_modes,
):
    archive = tmp_path / archive_name
    with zipfile.ZipFile(archive, "w") as zf:
        for member in members:
            zf.writestr(member, b"fake apk")
    worker = AppManagerWorker("mock-device", "restore_apps", user_id=0)
    modes, completed = [], []
    worker.operation_done.connect(completed.append)

    def install(*args, **_kwargs):
        modes.append(args[0])
        return CommandResult(success=True)

    with patch.object(worker, "_adb", side_effect=install):
        worker._restore_apps([str(archive)])

    assert modes == expected_modes
    assert completed == ["restore"]


@pytest.mark.parametrize("cancel_phase", ["extract", "first_install", "last_install"])
def test_restore_cancellation_stops_new_installs_and_success(tmp_path, cancel_phase):
    archive = tmp_path / "backup.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("one.apk", b"apk")
        zf.writestr("two.apk", b"apk")
    worker = AppManagerWorker("mock-device", "restore_apps", user_id=0)
    done, feedback, calls = [], [], []
    worker.operation_done.connect(done.append)
    worker.operation_feedback.connect(lambda level, message: feedback.append((level, message)))

    def install(*args, **kwargs):
        calls.append(args)
        if cancel_phase == "first_install" or (cancel_phase == "last_install" and len(calls) == 2):
            worker.abort()
        return CommandResult(success=True)

    from services.apps.archives import safe_extract_zip

    def extract(zf, target):
        safe_extract_zip(zf, target)
        if cancel_phase == "extract":
            worker.abort()

    with (
        patch.object(worker, "_adb", side_effect=install),
        patch("services.apps.archives.safe_extract_zip", side_effect=extract),
    ):
        worker._restore_apps([str(archive)])
    assert len(calls) == {"extract": 0, "first_install": 1, "last_install": 2}[cancel_phase]
    assert done == []
    assert feedback[-1][0] == "warning"
    assert f"{len(calls)}" in feedback[-1][1]


def test_backup_cancellation_does_not_start_remaining_pulls(tmp_path):
    worker = AppManagerWorker("mock-device", "backup_app", user_id=0)
    calls = []

    def adb(*args, **kwargs):
        calls.append(args)
        if args[0] == "shell":
            return CommandResult(
                success=True, output="package:/app/base.apk\npackage:/app/split.apk"
            )
        worker.abort()
        return CommandResult(success=True)

    with patch.object(worker, "_adb", side_effect=adb):
        worker._backup_app("org.example.app", str(tmp_path))
    assert len([args for args in calls if args[0] == "pull"]) == 1
    assert not list(tmp_path.glob("*.zip"))


def test_backup_last_pull_cancellation_preserves_old_zip_and_emits_no_success(tmp_path):
    from pathlib import Path

    worker = AppManagerWorker("mock-device", "backup_app", user_id=0)
    old = tmp_path / "backup_org.example.app.zip"
    old.write_bytes(b"previous backup")
    done, feedback = [], []
    worker.operation_done.connect(done.append)
    worker.operation_feedback.connect(lambda level, message: feedback.append((level, message)))

    def adb(*args, **kwargs):
        if args[0] == "shell":
            return CommandResult(success=True, output="package:/app/base.apk")
        (Path(args[2]) / "base.apk").write_bytes(b"new apk")
        worker.abort()
        return CommandResult(success=True)

    with (
        patch.object(worker, "_adb", side_effect=adb),
        patch("services.apps.archives.shutil.make_archive") as archive,
    ):
        worker._backup_app("org.example.app", str(tmp_path))
    archive.assert_not_called()
    assert old.read_bytes() == b"previous backup"
    assert done == []
    assert feedback and all(level != "success" for level, _ in feedback)


def test_backup_cancel_during_compression_preserves_old_zip(tmp_path):
    from pathlib import Path
    from shutil import make_archive

    worker = AppManagerWorker("mock-device", "backup_app", user_id=0)
    previous = tmp_path / "backup_org.example.app.zip"
    previous.write_bytes(b"previous backup")
    done, feedback = [], []
    worker.operation_done.connect(done.append)
    worker.operation_feedback.connect(lambda level, message: feedback.append((level, message)))

    def adb(*args, **kwargs):
        if args[0] == "shell" and "stat " in args[1]:
            return CommandResult(success=True, output=str(len(b"new apk")))
        if args[0] == "shell":
            return CommandResult(success=True, output="package:/app/base.apk")
        (Path(args[2]) / "base.apk").write_bytes(b"new apk")
        return CommandResult(success=True)

    def compress(*args):
        archive = make_archive(*args)
        worker.abort()
        return archive

    with (
        patch.object(worker, "_adb", side_effect=adb),
        patch("services.apps.archives.shutil.make_archive", side_effect=compress) as archive,
    ):
        worker._backup_app("org.example.app", str(tmp_path))

    archive.assert_called_once()
    assert previous.read_bytes() == b"previous backup"
    assert list(tmp_path.iterdir()) == [previous]
    assert done == []
    assert feedback and all(level != "success" for level, _ in feedback)


@pytest.mark.ui
@pytest.mark.parametrize("action", ["restore", "backup"])
@pytest.mark.parametrize("change", ["set_device_selected", "set_device_connected"])
def test_lost_target_stops_archive_continuations_even_after_reselection(
    qt_application, monkeypatch, tmp_path, action, change,
):
    from gui.dialogs.app_manager import AppManagerPage

    package = "org.example.app"
    archive = tmp_path / f"backup_{package}.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("one.apk", b"apk")
        zf.writestr("two.apk", b"apk")
    original = archive.read_bytes()
    started, calls, done, feedback = [], [], [], []
    monkeypatch.setattr(AppManagerWorker, "start", lambda worker: started.append(worker))
    page = AppManagerPage(device_ip="mock-device")
    page._accept_android_user(0)
    change_target = getattr(page, change)

    def adb(*args, **kwargs):
        if args[0] == "shell":
            return CommandResult(success=True, output="package:/app/a.apk\npackage:/app/b.apk")
        calls.append(args[0])
        if args[0] == "pull":
            (Path(args[2]) / Path(args[1]).name).write_bytes(b"new")
        if len(calls) == 1:
            change_target(False)
            change_target(True)
        return CommandResult(success=True)

    try:
        monkeypatch.setattr(page, "_global_save_dir", lambda: str(tmp_path))
        with (
            patch("gui.dialogs.app_manager_batch.QFileDialog.getExistingDirectory",
                  return_value=str(tmp_path)),
            patch("gui.dialogs.app_manager_batch.QFileDialog.getOpenFileNames",
                  return_value=([str(archive)], "")),
        ):
            if action == "restore":
                page._restore_apps()
            else:
                page._backup_one(package)
        worker, = started
        worker.operation_done.connect(done.append)
        worker.operation_feedback.connect(lambda *args: feedback.append(args))
        monkeypatch.setattr(worker, "_adb", adb)
        worker.run()
        assert calls == ["install" if action == "restore" else "pull"]
        assert not done
        assert archive.read_bytes() == original
        if action == "restore":
            assert feedback[-1][0] == "warning" and "1 APK" in feedback[-1][1]
    finally:
        page.request_dispose()
        page.close()
