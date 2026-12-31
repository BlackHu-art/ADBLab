import os
import subprocess
import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from services.apps import archives
from utils.adb_artifacts import artifact_size_command, check_artifact_size

PACKAGE = "org.example.app"


@pytest.mark.skipif(os.name == "nt", reason="Local POSIX shell required")
@pytest.mark.parametrize("source", ["stat", "wc", "failed"])
def test_size_probe_works_on_legacy_devices_and_keeps_path_literal(tmp_path, source):
    remote = tmp_path / "Quoted ' $(printf unexpected) source.APK"
    remote.write_bytes(b"abc\x00def\n")
    # 模拟设备有 stat、没有 stat、备用命令失败但仍输出部分字节数三种情况。
    commands = {
        "stat": 'stat() { [ "$3" = "$expected" ] && printf 8; }; wc() { return 1; }; ',
        "wc": 'stat() { return 1; }; ',
        "failed": 'stat() { return 1; }; wc() { printf 8; return 1; }; ',
    }
    proc = subprocess.run(
        ["sh", "-c", commands[source] + artifact_size_command(str(remote))],
        env={**os.environ, "expected": str(remote)}, text=True, capture_output=True, timeout=5,
    )
    if source == "failed":
        # 旧式 shell 可能不传播设备端退出码，失败时不得仅凭数字判断成功。
        with pytest.raises(ValueError):
            check_artifact_size(8, True, proc.stdout)
    else:
        assert proc.returncode == 0
        check_artifact_size(8, True, proc.stdout)


@pytest.mark.parametrize("paths", [
    ("/app/one.apk",), ("/app/base.apk", "/app/split.apk"),
    ("/app/ONE.APK",), ("/app/base.apk", "/app/split_en.APK"),
])
def test_backup_restore_round_trip(tmp_path, paths):
    events, pulls, installs = [], [], []
    archives.backup_app(PACKAGE, str(tmp_path), 0, **backup_options(events, puller(pulls, paths)))
    assert events[-1] == ("done", "backup")

    def execute(*args, **kwargs):
        installs.append(args)
        for path in args[4:]:
            assert Path(path).read_bytes() == f"/app/{Path(path).name}".encode()
        return response()

    archives.restore_apps(
        [str(tmp_path / f"backup_{PACKAGE}.zip")], **restore_options(events, execute)
    )
    assert [args[0] for args in installs] == [
        "install-multiple" if len(paths) > 1 else "install"
    ]
    assert sorted(Path(path).name for path in installs[0][4:]) == sorted(
        Path(path).name for path in paths
    )
    assert events[-1] == ("done", "restore")


@pytest.mark.parametrize("bad_pull", ["empty", "short", "link"])
def test_backup_invalid_pull_does_not_publish_or_replace_old_archive(tmp_path, bad_pull):
    events = []
    old = tmp_path / f"backup_{PACKAGE}.zip"
    old.write_bytes(b"previous archive")

    def on_pull(args, _calls):
        if args[1].endswith("split.apk"):
            path = Path(args[2]) / "split.apk"
            if bad_pull == "empty":
                path.write_bytes(b"")
            elif bad_pull == "short":
                return response(output="1 file pulled, 0 skipped. 1.0 MB/s (2048 bytes in 0.002s)")
            else:
                path.unlink()
                try:
                    path.symlink_to(old)
                except OSError:
                    pytest.skip("Creating symlinks requires local privileges")
        return response()

    archives.backup_app(
        PACKAGE, str(tmp_path), 0, **backup_options(events, puller([], on_pull=on_pull))
    )
    assert events[-1][0] == "failure"
    assert all(event[0] != "done" for event in events)
    assert old.read_bytes() == b"previous archive"
    assert list(tmp_path.iterdir()) == [old]


@pytest.mark.parametrize("reason", ["short", "oversized", "permission", "cancelled", "invalid"])
def test_backup_checks_each_device_size_before_publication(tmp_path, reason):
    events, calls = [], []
    previous = tmp_path / f"backup_{PACKAGE}.zip"
    previous.write_bytes(b"previous archive")
    stopped = False
    original = puller(calls)
    probes = []

    def execute(*args, **kwargs):
        nonlocal stopped
        if args[0] == "shell" and "stat " in args[1]:
            assert kwargs["cancellable"] is True
            probes.append(args[1])
            if "/app/base.apk" in args[1]:
                return response(output=str(len(b"/app/base.apk")))
            assert "/app/split.apk" in args[1]
            if reason == "cancelled":
                stopped = True
                return response(False, error="Cancelled")
            if reason == "permission":
                return response(False, error="permission denied")
            outputs = {"short": "400", "oversized": "1", "invalid": "14\nerror"}
            return response(output=outputs[reason])
        return original(*args, **kwargs)

    archives.backup_app(
        PACKAGE, str(tmp_path), 0, **backup_options(events, execute, lambda: stopped)
    )
    assert len(probes) == 2
    assert previous.read_bytes() == b"previous archive"
    assert list(tmp_path.iterdir()) == [previous]
    assert all(event[0] != "done" for event in events)
    assert events[-1][0] == ("info" if reason == "cancelled" else "failure")


@pytest.mark.parametrize("damaged", ["empty", "duplicate"])
def test_restore_invalid_split_never_installs_partial_set(tmp_path, damaged):
    events, installs = [], []
    path = tmp_path / "partial.zip"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("base.apk", b"apk")
        if damaged == "empty":
            zf.writestr("split_en.APK", b"")
        else:
            with pytest.warns(UserWarning, match="Duplicate name"):
                zf.writestr("base.apk", b"other")

    def execute(*args, **kwargs):
        installs.append(args)
        return response()

    archives.restore_apps([str(path)], **restore_options(events, execute))
    assert not installs
    assert events[0][0] == "failure"
    assert events[-1] == ("error", "Restore incomplete: 0 succeeded, 1 failed")


@pytest.mark.parametrize("damage", ["empty", "duplicate", "swapped"])
def test_backup_rechecks_staged_zip_sizes_before_publication(tmp_path, monkeypatch, damage):
    events = []
    old = tmp_path / f"backup_{PACKAGE}.zip"
    old.write_bytes(b"previous archive")
    compress = archives.shutil.make_archive

    def staged(*args):
        output = compress(*args)
        with zipfile.ZipFile(output, "w") as zf:
            base, split = b"/app/base.apk", b"/app/split.apk"
            zf.writestr("base.apk", split if damage == "swapped" else base)
            if damage == "duplicate":
                with pytest.warns(UserWarning, match="Duplicate name"):
                    zf.writestr("base.apk", split)
            else:
                zf.writestr("split.apk", base if damage == "swapped" else b"")
        return output

    monkeypatch.setattr(archives.shutil, "make_archive", staged)
    archives.backup_app(PACKAGE, str(tmp_path), 0, **backup_options(events, puller([])))
    assert events[-1][0] == "failure"
    assert old.read_bytes() == b"previous archive"
    assert list(tmp_path.iterdir()) == [old]


@pytest.mark.parametrize("reason", ["size", "members", "ratio", "path"])
def test_backup_rejects_restore_unsafe_archive_before_publish(tmp_path, monkeypatch, reason):
    from utils import archive as safety

    events, calls = [], []
    old = tmp_path / f"backup_{PACKAGE}.zip"
    old.write_bytes(b"old backup")
    compress = archives.shutil.make_archive
    if reason == "size":
        monkeypatch.setattr(safety, "MAX_ARCHIVE_BYTES", 1)
    elif reason == "members":
        monkeypatch.setattr(safety, "MAX_ARCHIVE_MEMBERS", 1)

    def staged(*args):
        output = compress(*args)
        if reason in {"ratio", "path"}:
            with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("../escape.apk" if reason == "path" else "one.apk", b"a" * 1048576)
        return output

    monkeypatch.setattr(archives.shutil, "make_archive", staged)
    archives.backup_app(PACKAGE, str(tmp_path), 0, **backup_options(events, puller(calls)))
    assert old.read_bytes() == b"old backup"
    assert events[-1][0] == "failure"
    assert not any(event[0] == "done" for event in events)
    assert list(tmp_path.iterdir()) == [old]
    assert not any(args[0].startswith("install") for args, _ in calls)


@pytest.mark.parametrize("reason", ["size", "members", "ratio", "path"])
def test_restore_unsafe_archive_never_installs(tmp_path, monkeypatch, reason):
    from utils import archive as safety

    events, installs = [], []
    if reason == "size":
        monkeypatch.setattr(safety, "MAX_ARCHIVE_BYTES", 1)
    elif reason == "members":
        monkeypatch.setattr(safety, "MAX_ARCHIVE_MEMBERS", 1)
    path = tmp_path / "unsafe.zip"
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("good.apk", b"apk")
        zf.writestr(
            "../escape.apk" if reason == "path" else "other.apk",
            b"a" * 1048576 if reason == "ratio" else b"apk",
        )

    def execute(*args, **kwargs):
        installs.append(args)
        return response()

    archives.restore_apps([str(path)], **restore_options(events, execute))
    assert installs == []
    assert events[0][0] == "failure"
    assert events[-1] == ("error", "Restore incomplete: 0 succeeded, 1 failed")
    assert list(tmp_path.iterdir()) == [path]


def test_backup_cancellation_after_validation_preserves_old_archive(tmp_path, monkeypatch):
    events, calls = [], []
    stopped = False
    old = tmp_path / f"backup_{PACKAGE}.zip"
    old.write_bytes(b"old backup")
    from utils.archive import validate_zip_archive

    def validate(zf, target):
        nonlocal stopped
        validate_zip_archive(zf, target)
        stopped = True

    monkeypatch.setattr(archives, "validate_zip_archive", validate)
    archives.backup_app(
        PACKAGE, str(tmp_path), 0, **backup_options(events, puller(calls), lambda: stopped)
    )
    assert old.read_bytes() == b"old backup"
    assert list(tmp_path.iterdir()) == [old]
    assert events[-1] == ("info", f"Backup aborted: {PACKAGE}")
    assert not any(event[0] in {"failure", "done"} for event in events)


def response(success=True, output="", error=""):
    return SimpleNamespace(success=success, output=output, stdout=output, error=error)


@pytest.fixture(autouse=True)
def temp_storage(tmp_path, monkeypatch):
    original = archives.tempfile.TemporaryDirectory

    def temporary(*args, **kwargs):
        kwargs.setdefault("dir", str(tmp_path))
        return original(*args, **kwargs)

    monkeypatch.setattr(archives.tempfile, "TemporaryDirectory", temporary)


def notifications(events):
    return dict(
        log=lambda text: events.append(("log", text)),
        failure=lambda text: events.append(("failure", text)),
        feedback=lambda *args: events.append(args),
        completed=lambda text: events.append(("done", text)),
    )


def backup_options(events, execute, cancelled=lambda: False):
    return dict(
        execute=execute,
        cancelled=cancelled,
        progress=lambda *args: events.append(("progress", *args)),
        **notifications(events),
    )


def puller(calls, paths=("/app/base.apk", "/app/split.apk"), on_pull=None):
    def execute(*args, **kwargs):
        calls.append((args, kwargs))
        if args[0] == "shell" and "stat " in args[1]:
            remote = next(path for path in paths if path in args[1])
            return response(output=str(len(remote.encode())))
        if args[0] == "shell":
            return response(output="\n".join(f"package:{path}" for path in paths))
        target = Path(args[2]) / Path(args[1]).name
        target.write_bytes(args[1].encode())
        return on_pull(args, calls) if on_pull else response()

    return execute


def archive(tmp_path, members=("one.apk", "two.apk"), name="backup_app.zip"):
    path = tmp_path / name
    with zipfile.ZipFile(path, "w") as zf:
        for member in members:
            zf.writestr(member, b"fake apk")
    return str(path)


def restore_options(events, execute=None, cancelled=lambda: False, confirm_user=lambda: 0):
    return dict(
        execute=execute or (lambda *args, **kwargs: response()),
        cancelled=cancelled,
        confirm_user=confirm_user,
        **notifications(events),
    )


def _publication_operation(existing):
    return "replace" if existing else ("rename" if os.name == "nt" else "link")


@pytest.mark.parametrize("existing", [False, True])
def test_backup_success_publishes_once_after_all_serial_pulls(tmp_path, monkeypatch, existing):
    events, calls, publishes = [], [], []
    final = tmp_path / f"backup_{PACKAGE}.zip"
    if existing:
        final.write_bytes(b"previous backup")
    operation = _publication_operation(existing)
    original = getattr(os, operation)

    def publish(source, target):
        assert Path(source).parent.parent == tmp_path
        assert Path(target).parent == tmp_path
        assert not any(event[0] in {"done", "log"} for event in events)
        publishes.append((source, target))
        original(source, target)

    monkeypatch.setattr(os, operation, publish)
    archives.backup_app(PACKAGE, str(tmp_path), 12, **backup_options(events, puller(calls)))
    with zipfile.ZipFile(final) as zf:
        assert set(zf.namelist()) == {"base.apk", "split.apk"}
        assert zf.read("base.apk") == b"/app/base.apk"
    assert len(publishes) == 1
    assert calls[0] == (("shell", f"pm path --user 12 {PACKAGE}"), {})
    assert [args[0] for args, _ in calls] == ["shell", "pull", "pull", "shell", "shell"]
    assert all(kwargs == {} for _, kwargs in calls[:3])
    for (args, kwargs), remote in zip(calls[3:], ["/app/base.apk", "/app/split.apk"]):
        assert kwargs == {"cancellable": True}
        assert "stat " in args[1] and remote in args[1]
    assert events == [
        ("progress", PACKAGE, "Fetching APK paths"),
        ("progress", PACKAGE, "Pulling 2 APKs"),
        ("log", f"Backup: {final}"),
        ("done", "backup"),
    ]
    assert list(tmp_path.iterdir()) == [final]


def test_backup_distinct_packages_respect_target_volume_case_rules(tmp_path):
    other = "org.example.App"
    previous = tmp_path / f"backup_{other}.zip"
    destination = tmp_path / f"backup_{PACKAGE}.zip"
    previous.write_bytes(b"other app")
    same_file = destination.exists()
    events = []
    archives.backup_app(PACKAGE, str(tmp_path), 0, **backup_options(events, puller([])))
    assert previous.read_bytes() == b"other app"
    if same_file:
        assert events[-1][0] == "failure"
        assert "冲突" in events[-1][1]
        assert list(tmp_path.iterdir()) == [previous]
    else:
        assert events[-1] == ("done", "backup")
        assert zipfile.is_zipfile(destination)
        assert set(tmp_path.iterdir()) == {previous, destination}


@pytest.mark.parametrize("existing", [False, True])
def test_backup_preserves_destination_taken_during_pull(tmp_path, existing):
    destination = tmp_path / f"backup_{PACKAGE}.zip"
    if existing:
        destination.write_bytes(b"previous")

    def external_write(*_):
        replacement = tmp_path / "replacement"
        replacement.write_bytes(b"new data")
        os.replace(replacement, destination)
        return response()

    events = []
    execute = puller([], paths=("/app/base.apk",), on_pull=external_write)
    archives.backup_app(PACKAGE, str(tmp_path), 0, **backup_options(events, execute))
    assert events[-1][0] == "failure"
    assert not any(event[0] == "done" for event in events)
    assert destination.read_bytes() == b"new data"
    assert list(tmp_path.iterdir()) == [destination]


def test_backup_rejects_non_file_without_starting_device_work(tmp_path):
    destination = tmp_path / f"backup_{PACKAGE}.zip"
    destination.mkdir()
    events, calls = [], []
    archives.backup_app(PACKAGE, str(tmp_path), 0, **backup_options(events, puller(calls)))
    assert not calls
    assert events[-1][0] == "failure"
    assert str(tmp_path) not in events[-1][1]
    assert destination.is_dir()


def test_backup_publish_failure_keeps_original_and_allows_retry(tmp_path, monkeypatch):
    destination = tmp_path / f"backup_{PACKAGE}.zip"
    destination.write_bytes(b"original")
    events = []

    def deny_replace(source, target):
        raise PermissionError(str(target))

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", deny_replace)
        archives.backup_app(PACKAGE, str(tmp_path), 0, **backup_options(events, puller([])))
    assert events[-1][0] == "failure"
    assert str(tmp_path) not in events[-1][1]
    assert destination.read_bytes() == b"original"
    assert list(tmp_path.iterdir()) == [destination]
    archives.backup_app(PACKAGE, str(tmp_path), 0, **backup_options(events, puller([])))
    assert events[-1] == ("done", "backup")
    assert zipfile.is_zipfile(destination)


@pytest.mark.parametrize("existing", [False, True])
def test_overlapping_backups_publish_only_one_archive(tmp_path, monkeypatch, existing):
    destination = tmp_path / f"backup_{PACKAGE}.zip"
    if existing:
        destination.write_bytes(b"old backup")
    publishing, release = threading.Event(), threading.Event()
    operation = _publication_operation(existing)
    original = getattr(os, operation)

    def pause_first(source, target):
        if not publishing.is_set():
            publishing.set()
            assert release.wait(5)
        original(source, target)

    monkeypatch.setattr(os, operation, pause_first)

    def backup(source):
        events = []
        execute = puller([], paths=(f"/{source}/base.apk",))
        archives.backup_app(PACKAGE, str(tmp_path), 0, **backup_options(events, execute))
        return events[-1]

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(backup, "first")
        try:
            assert publishing.wait(2)
            second = pool.submit(backup, "second").result(timeout=2)
        finally:
            release.set()
        outcomes = (first.result(timeout=2), second)
    assert sorted(event[0] for event in outcomes) == ["done", "failure"]
    winner = ("first", "second")[outcomes.index(("done", "backup"))]
    with zipfile.ZipFile(destination) as zf:
        assert zf.read("base.apk") == f"/{winner}/base.apk".encode()
    assert list(tmp_path.iterdir()) == [destination]
    assert backup("third") == ("done", "backup")


@pytest.mark.parametrize(
    "package,query,expected",
    [
        ("bad;pkg", response(), "Invalid package: bad;pkg"),
        (PACKAGE, response(False, error="offline"), f"Backup failed for {PACKAGE}: offline"),
        (PACKAGE, response(), f"No APK for {PACKAGE}"),
    ],
)
def test_backup_rejects_invalid_package_and_failed_or_empty_path_query(
    tmp_path, package, query, expected
):
    events, calls = [], []

    def execute(*args, **kwargs):
        calls.append(args)
        return query

    archives.backup_app(package, str(tmp_path), 0, **backup_options(events, execute))
    assert events[-1] == ("failure", expected)
    assert len(calls) == (0 if package == "bad;pkg" else 1)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("cancel_at", [None, 1, 2])
def test_backup_pull_failure_is_aggregated_after_remaining_pulls(tmp_path, cancel_at):
    events, calls = [], []
    stopped = False

    def pulled(args, _):
        nonlocal stopped
        index = len(calls) - 1
        stopped = index == cancel_at
        return response(index != 1, error="first pull failed")

    archives.backup_app(
        PACKAGE,
        str(tmp_path),
        0,
        **backup_options(events, puller(calls, on_pull=pulled), lambda: stopped),
    )
    assert len(calls) == (2 if cancel_at == 1 else 3)
    if cancel_at == 1:
        assert events == [
            ("progress", PACKAGE, "Fetching APK paths"),
            ("progress", PACKAGE, "Pulling 2 APKs"),
        ]
    else:
        assert events[-1] == (
            "failure",
            f"Backup failed for {PACKAGE}: 1/2 APK pulls failed; first pull failed",
        )
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("phase", ["progress", "between", "last", "compression"])
def test_backup_cancellation_keeps_phase_specific_feedback(tmp_path, monkeypatch, phase):
    events, calls = [], []
    stopped = False
    old = tmp_path / f"backup_{PACKAGE}.zip"
    old.write_bytes(b"old")
    real_compress = archives.shutil.make_archive

    def progress(*args):
        nonlocal stopped
        events.append(("progress", *args))
        if phase == "progress":
            stopped = True

    def pulled(args, _):
        nonlocal stopped
        if phase == "between" or (phase == "last" and len(calls) == 3):
            stopped = True
        return response()

    def compress(*args):
        nonlocal stopped
        output = real_compress(*args)
        if phase == "compression":
            stopped = True
        return output

    monkeypatch.setattr(archives.shutil, "make_archive", compress)
    options = backup_options(events, puller(calls, on_pull=pulled), lambda: stopped)
    options["progress"] = progress
    archives.backup_app(PACKAGE, str(tmp_path), 0, **options)
    assert len(calls) == {"progress": 1, "between": 2, "last": 3, "compression": 5}[phase]
    assert old.read_bytes() == b"old"
    assert list(tmp_path.iterdir()) == [old]
    assert not any(event[0] in {"done", "failure"} for event in events)
    if phase in {"last", "compression"}:
        assert events[-2:] == [
            ("log", f"Backup aborted for {PACKAGE}"),
            ("info", f"Backup aborted: {PACKAGE}"),
        ]
    else:
        assert all(event[0] == "progress" for event in events)


@pytest.mark.parametrize(
    "paths,expected",
    [
        (("/app/a.apk", "/app/other.APK"), True),
        (("/app/same.apk", "/other/same.apk"), False),
        (("/app/a.apk", "/app/a.apk"), False),
        (("/app/a.apk", "/app/missing.apk"), False),
    ],
)
def test_backup_apk_count_and_case_rules_are_preserved(tmp_path, paths, expected):
    events, calls = [], []
    original = puller(calls, paths)

    def execute(*args, **kwargs):
        outcome = original(*args, **kwargs)
        if args[0] == "pull" and args[1].endswith("missing.apk"):
            (Path(args[2]) / "missing.apk").unlink()
        if args[0] == "pull" and args[1].endswith("other.APK"):
            nested = Path(args[2]) / "nested"
            nested.mkdir()
            (Path(args[2]) / "other.APK").rename(nested / "other.APK")
        return outcome

    archives.backup_app(PACKAGE, str(tmp_path), 0, **backup_options(events, execute))
    assert (events[-1] == ("done", "backup")) == expected
    if Path(paths[0]).name == Path(paths[1]).name:
        assert events[-1] == ("failure", f"Backup failed for {PACKAGE}: APK 路径响应无效")
        assert len(calls) == 1 and calls[0][0][0] == "shell"
        assert not list(tmp_path.iterdir())
    elif not expected:
        assert events[-1] == (
            "failure",
            f"Backup failed for {PACKAGE}: expected 2 APKs, found 1 after pull",
        )


@pytest.mark.parametrize("phase", ["pull", "inner_cleanup", "outer_cleanup"])
def test_backup_exception_scope_and_cleanup_order(tmp_path, monkeypatch, phase):
    events, calls = [], []
    temporary = archives.tempfile.TemporaryDirectory

    class Temporary:
        def __init__(self, *args, **kwargs):
            self.inner = kwargs["prefix"].startswith(".adblab")
            self.context = temporary(*args, **kwargs)

        def __enter__(self):
            return self.context.__enter__()

        def __exit__(self, *args):
            self.context.__exit__(*args)
            if (self.inner and phase == "inner_cleanup") or (
                not self.inner and phase == "outer_cleanup"
            ):
                raise RuntimeError("cleanup failed")

    monkeypatch.setattr(archives.tempfile, "TemporaryDirectory", Temporary)

    def pulled(*_):
        if phase == "pull":
            raise RuntimeError("pull failed")
        return response()

    options = backup_options(events, puller(calls, on_pull=pulled))
    if phase in {"pull", "outer_cleanup"}:
        with pytest.raises(RuntimeError, match="pull failed|cleanup failed"):
            archives.backup_app(PACKAGE, str(tmp_path), 0, **options)
    else:
        archives.backup_app(PACKAGE, str(tmp_path), 0, **options)
    if phase == "inner_cleanup":
        assert events[-1] == ("failure", f"Backup failed for {PACKAGE}: cleanup failed")
        assert (tmp_path / f"backup_{PACKAGE}.zip").is_file()
    elif phase == "outer_cleanup":
        assert events[-1] == ("done", "backup")
    else:
        assert not any(event[0] == "failure" for event in events)


@pytest.mark.parametrize("phase", ["last_pull", "compression"])
def test_backup_cancel_callback_error_inside_compression_is_reported_as_failure(
    tmp_path, monkeypatch, phase
):
    events, calls = [], []
    stopped = False
    original = archives.shutil.make_archive

    def pulled(*_):
        nonlocal stopped
        if phase == "last_pull" and len(calls) == 3:
            stopped = True
        return response()

    def compress(*args):
        nonlocal stopped
        output = original(*args)
        stopped = True
        return output

    def log(_):
        raise RuntimeError("log failed")

    monkeypatch.setattr(archives.shutil, "make_archive", compress)
    options = backup_options(events, puller(calls, on_pull=pulled), lambda: stopped)
    options["log"] = log
    if phase == "last_pull":
        with pytest.raises(RuntimeError, match="log failed"):
            archives.backup_app(PACKAGE, str(tmp_path), 0, **options)
    else:
        archives.backup_app(PACKAGE, str(tmp_path), 0, **options)
        assert events[-1] == ("failure", f"Backup failed for {PACKAGE}: log failed")


@pytest.mark.parametrize(
    "members,name,modes",
    [
        (("one.apk", "two.apk"), "base.apk-backup.zip", ["install", "install"]),
        (("base.apk-folder/one.apk", "two.apk"), "ordinary.zip", ["install", "install"]),
        (("not-base.apk", "two.apk"), "ordinary.zip", ["install", "install"]),
        (("base.apk", "split.apk", "extra.APK"), "ordinary.zip", ["install-multiple"]),
        (("only.APK",), "ordinary.zip", ["install"]),
        (("only.txt",), "ordinary.zip", []),
        (("../escape.apk",), "ordinary.zip", []),
    ],
)
def test_restore_uses_safe_extraction_and_exact_split_basename(
    tmp_path, monkeypatch, members, name, modes
):
    events, calls, extracts = [], [], []
    safe_extract = archives.safe_extract_zip

    def extract(zf, target):
        extracts.append(target)
        return safe_extract(zf, target)

    def execute(*args, **kwargs):
        calls.append((args, kwargs))
        return response()

    monkeypatch.setattr(archives, "safe_extract_zip", extract)
    archives.restore_apps([archive(tmp_path, members, name)], **restore_options(events, execute))
    assert len(extracts) == 1
    assert [args[0] for args, _ in calls] == modes
    if modes:
        assert sorted(Path(path).name for args, _ in calls for path in args[4:]) == sorted(
            Path(name).name for name in members
        )
    assert all(kwargs == {"timeout": 120} for _, kwargs in calls)
    assert not (tmp_path.parent / "escape.apk").exists()
    assert events[-1] == (
        ("done", "restore") if modes else ("error", "Restore incomplete: 0 succeeded, 1 failed")
    )


@pytest.mark.parametrize("split", [False, True])
@pytest.mark.parametrize("target", [0, None])
def test_restore_confirms_user_before_every_write_and_accepts_zero(tmp_path, split, target):
    events, order = [], []

    def confirm():
        order.append("confirm")
        return target

    def execute(*args, **kwargs):
        assert args[1:4] == ("--user", "0", "-r")
        assert kwargs == {"timeout": 120}
        order.append("write")
        return response()

    files = [archive(tmp_path, ("base.apk", "split.apk") if split else ("one.apk", "two.apk"))]
    archives.restore_apps(files, **restore_options(events, execute, confirm_user=confirm))
    assert order == (["confirm"] if target is None else ["confirm", "write"] * (1 if split else 2))
    if target is None:
        assert events == []


@pytest.mark.parametrize(
    "phase,installed,completed",
    [
        ("extract", 0, 0),
        ("first", 1, 0),
        ("last", 2, 1),
        ("split", 2, 1),
        ("between", 2, 1),
    ],
)
def test_restore_cancellation_preserves_installed_and_completed_counts(
    tmp_path,
    monkeypatch,
    phase,
    installed,
    completed,
):
    events, calls = [], []
    stopped = False
    extract_original = archives.safe_extract_zip

    def extract(zf, target):
        nonlocal stopped
        extract_original(zf, target)
        if phase == "extract":
            stopped = True

    def execute(*args, **kwargs):
        nonlocal stopped
        calls.append(args)
        if phase in {"first", "split"} or (phase == "last" and len(calls) == 2):
            stopped = True
        return response()

    def log(text):
        nonlocal stopped
        events.append(("log", text))
        if phase == "between" and text.startswith("Restored"):
            stopped = True

    monkeypatch.setattr(archives, "safe_extract_zip", extract)
    options = restore_options(events, execute, lambda: stopped)
    options["log"] = log
    files = [
        archive(tmp_path, ("base.apk", "split.apk") if phase == "split" else ("one.apk", "two.apk"))
    ]
    if phase == "between":
        files.append(archive(tmp_path, name="other.zip"))
    archives.restore_apps(files, **options)
    message = f"Restore cancelled: {installed} APKs installed, {completed} archives completed"
    assert events[-2:] == [("log", message), ("warning", message)]
    assert not any(event[0] == "done" for event in events)
    assert sum(len(args) - 4 if args[0] == "install-multiple" else 1 for args in calls) == installed
    assert (
        sum(event[0] == "log" and event[1].startswith("Restored (") for event in events)
        == completed
    )


def test_restore_partial_failure_continues_next_archive_without_completion(tmp_path):
    events, calls = [], []

    def execute(*args, **kwargs):
        calls.append(args)
        return response(len(calls) != 2, error="install failed")

    archives.restore_apps(
        [archive(tmp_path), archive(tmp_path, ("one.apk",), "other.zip")],
        **restore_options(events, execute),
    )
    assert len(calls) == 3
    assert events[0][0] == "failure"
    assert events[-2:] == [
        ("log", "Restore incomplete: 1 succeeded, 1 failed"),
        ("warning", "Restore incomplete: 1 succeeded, 1 failed"),
    ]


def test_restore_user_probe_cancellation_returns_without_extra_cancel_warning(tmp_path):
    events = []
    stopped = False

    def confirm():
        nonlocal stopped
        stopped = True
        return None

    archives.restore_apps(
        [archive(tmp_path)],
        **restore_options(
            events,
            lambda *args, **kwargs: pytest.fail("unexpected write"),
            lambda: stopped,
            confirm,
        ),
    )
    assert events == []


@pytest.mark.parametrize(
    "phase", ["restored_log", "cleanup", "pre_cancel", "inner_cancel", "failure"]
)
def test_restore_callback_and_cleanup_exceptions_keep_original_try_scope(
    tmp_path, monkeypatch, phase
):
    events = []
    temporary = archives.tempfile.TemporaryDirectory
    cancelled_calls = 0

    class Temporary:
        def __init__(self, *args, **kwargs):
            self.context = temporary(*args, **kwargs)

        def __enter__(self):
            return self.context.__enter__()

        def __exit__(self, *args):
            self.context.__exit__(*args)
            if phase == "cleanup":
                raise RuntimeError("cleanup failed")

    def cancelled():
        nonlocal cancelled_calls
        cancelled_calls += 1
        if (phase == "pre_cancel" and cancelled_calls == 1) or (
            phase == "inner_cancel" and cancelled_calls == 2
        ):
            raise RuntimeError("cancel failed")
        return False

    def log(text):
        events.append(("log", text))
        if phase == "restored_log" and text.startswith("Restored ("):
            raise RuntimeError("log failed")

    def failure(text):
        events.append(("failure", text))
        if phase == "failure":
            raise RuntimeError("failure failed")

    monkeypatch.setattr(archives.tempfile, "TemporaryDirectory", Temporary)
    options = restore_options(events, cancelled=cancelled)
    options.update(log=log, failure=failure)
    files = [archive(tmp_path, ("none.txt",) if phase == "failure" else ("one.apk",))]
    if phase in {"pre_cancel", "failure"}:
        with pytest.raises(RuntimeError, match="cancel failed|failure failed"):
            archives.restore_apps(files, **options)
    else:
        archives.restore_apps(files, **options)
        succeeded = int(phase == "restored_log")
        assert events[-1] == (
            "warning" if succeeded else "error",
            f"Restore incomplete: {succeeded} succeeded, 1 failed",
        )


def test_restore_last_failure_then_cancel_prioritizes_cancel_summary(tmp_path):
    events = []
    stopped = False

    def execute(*args, **kwargs):
        nonlocal stopped
        stopped = True
        return response(False, error="install failed")

    archives.restore_apps(
        [archive(tmp_path, ("one.apk",))], **restore_options(events, execute, lambda: stopped)
    )
    assert events[0][0] == "failure"
    assert events[-1] == ("warning", "Restore cancelled: 0 APKs installed, 0 archives completed")


def test_restore_empty_and_all_failed_have_distinct_terminal_states(tmp_path):
    events = []
    archives.restore_apps([], **restore_options(events))
    assert events == []
    archives.restore_apps(
        [archive(tmp_path, ("one.txt",)), archive(tmp_path, ("two.txt",), "other.zip")],
        **restore_options(events),
    )
    assert sum(event[0] == "failure" for event in events) == 2
    assert events[-2:] == [
        ("log", "Restore incomplete: 0 succeeded, 2 failed"),
        ("error", "Restore incomplete: 0 succeeded, 2 failed"),
    ]


def test_backup_never_replaces_previous_zip_with_an_empty_apk(tmp_path):
    events, calls = [], []
    previous = Path(archive(tmp_path, ("base.apk",), f"backup_{PACKAGE}.zip"))
    original = previous.read_bytes()

    def pulled(args, _):
        if args[1].endswith("split.apk"):
            (Path(args[2]) / "split.apk").write_bytes(b"")
        return response()

    archives.backup_app(
        PACKAGE, str(tmp_path), 0, **backup_options(events, puller(calls, on_pull=pulled))
    )
    assert previous.read_bytes() == original
    assert list(tmp_path.iterdir()) == [previous]
    assert events[-1][0] == "failure"
    assert not any(event[0] == "done" for event in events)


@pytest.mark.parametrize("members", [("one.apk",), ("base.apk", "split.apk")])
def test_restore_rechecks_cancellation_after_user_confirmation(tmp_path, members):
    events, writes = [], []
    stopped = False

    def confirm():
        nonlocal stopped
        stopped = True
        return 10

    def execute(*args, **kwargs):
        writes.append(args)
        return response()

    archives.restore_apps(
        [archive(tmp_path, members)], **restore_options(events, execute, lambda: stopped, confirm)
    )
    assert not writes
    assert events[-1] == ("warning", "Restore cancelled: 0 APKs installed, 0 archives completed")


@pytest.mark.parametrize("line", [
    "Error: query failed", "package:relative.apk", "package:/other/base.apk",
    "package:/app/../other.apk", "package:/other/base.apk\u2028package:/app/ghost.apk",
])
def test_backup_validates_entire_path_reply_before_first_pull(tmp_path, line):
    events, calls = [], []

    def execute(*args):
        calls.append(args)
        return response(output=f"package:/app/base.apk\n{line}")

    archives.backup_app(PACKAGE, str(tmp_path), 10, **backup_options(events, execute))
    assert events[-1][0] == "failure"
    assert len(calls) == 1 and calls[0][0] == "shell"
    assert list(tmp_path.iterdir()) == []


def test_backup_stops_before_pull_would_overwrite_local_file(tmp_path, monkeypatch):
    events, calls = [], []
    execute = puller(calls, ("/app/split.apk", "/app/SPLIT.APK"))
    exists = os.path.lexists

    def same_local_file(name):
        if Path(name).name == "SPLIT.APK":
            return exists(Path(name).with_name("split.apk"))
        return exists(name)

    monkeypatch.setattr(os.path, "lexists", same_local_file)
    archives.backup_app(PACKAGE, str(tmp_path), 0, **backup_options(events, execute))
    assert [args[0] for args, _ in calls] == ["shell", "pull"]
    assert events[-1][0] == "failure" and not list(tmp_path.glob("*.zip"))
