"""目录身份在原始字节、界面和变更入口之间保持一致。"""

import errno
import os
import re
import shlex
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from services import file_explorer as explorer


def framed(*records):
    raw = bytearray(b"ADBLAB_LIST_V1\0")
    for name, mode, target in records:
        raw.extend(name if isinstance(name, bytes) else name.encode())
        raw.extend(b"\0" + mode.encode() + b"|12|2026-09-29 12:00:00.000000000 +0000\n\0")
        raw.extend(target.encode())
        if mode.startswith("l"):
            raw.extend(b"\n")
        raw.extend(b"\0")
    return bytes(raw)


@pytest.mark.parametrize("bad_page", [None, [], [None] * 4, 1])
def test_incomplete_display_page_never_reparses_or_replaces_directory_fields(monkeypatch, bad_page):
    raw = framed(
        ("a.txt", "-rw-r--r--", ""), ("目录", "drwxr-xr-x", ""), ("b", "lrwxrwxrwx", "a.txt"),
    )
    expected = explorer.parse_directory_listing(raw)
    assert [(r.name, r.size, r.size_text) for r in expected.entries] == [
        ("b", 12, "12.0 B"), ("目录", 12, "-"), ("a.txt", 12, "12.0 B"),
    ]
    assert expected.symlink_targets == {"b": "a.txt"}
    calls = []

    class Snapshot:
        @staticmethod
        def parse(payload):
            calls.append(payload)
            return SimpleNamespace(
                count=lambda: 3, rows=lambda start, size: bad_page, links=lambda: [("b", "a.txt")],
            )

    backend = SimpleNamespace(directory_snapshot=Snapshot)
    monkeypatch.setattr(explorer, "native_backend", lambda: backend)
    listing = explorer.parse_directory_listing(raw)
    with pytest.raises(ValueError, match="不完整"):
        _ = listing.entries[0]
    assert calls == [raw]
    assert listing.symlink_targets == expected.symlink_targets
    assert [row.name for row in expected.entries] == ["b", "目录", "a.txt"]


def test_legacy_symlink_parser_rejects_overlapping_arrow_separators():
    rows, targets = explorer.parse_ls_output(
        "lrwxrwxrwx 1 shell shell 6 May 30 12:34 config -> -> target",
    )
    assert rows == [] and targets == {}


def test_framed_names_and_link_targets_keep_exact_identity():
    names = ["config", "config->new", "config ->", " config ", "name\twith\tspace"]
    result = explorer.parse_directory_listing(framed(
        *((name, "lrwxrwxrwx", "target -> \n") for name in names),
    ))
    assert {entry.name for entry in result.entries} == set(names)
    assert result.symlink_targets == dict.fromkeys(names, "target -> \n")


@pytest.mark.parametrize("raw", [
    b"", b"ADBLAB_LIST_V1", b"ADBLAB_LIST_V1\0partial",
    framed((b"config\xff", "-rw-r--r--", "")),
    framed(("config\ncontinuation", "-rw-r--r--", "")),
    framed(("config\rcontinuation", "-rw-r--r--", "")),
    framed(("../config", "-rw-r--r--", "")),
    framed(("config", "-rw-r--r--", ""), ("config", "-rw-r--r--", "")),
    framed(("config", "invalid", "")),
    framed(("config", "-rw-r--r--", "unexpected target")),
    framed(("config", "lrwxrwxrwx", "")),
    framed(("config", "-rw-r--r--", "")).replace(b"|12|", b"|" + b"9" * 400 + b"|"),
])
def test_ambiguous_or_invalid_directory_response_never_publishes_partial_rows(raw):
    with pytest.raises(ValueError):
        explorer.parse_directory_listing(raw)


@pytest.mark.parametrize(("path", "use_root"), [
    ("/" + ("汉" * 77 + "/") * 13 + "last", False),
    ("/" + "'" * 180 + "/last", True),
    ("/" + ("a" * 250 + "/") * 14 + "b" * 249, False),
    ("/" + ("a" * 250 + "/") * 14 + "b" * 209, True),
], ids=["utf8", "root-quoting", "exact-limit", "root-exact-limit"])
def test_directory_command_fits_legacy_payload_without_shortening_path(path, use_root):
    command = explorer.directory_list_command(path)
    parts = shlex.split(command)
    assert parts[parts.index("find") + 1] == path + "/"
    marker = "ADBLAB_LIST_END_" + "a" * 32
    wrapped = explorer.root_command(f"({command}) && printf %s '{marker}'", use_root)
    assert len(f"exec:{wrapped}\0".encode()) <= 4096


@pytest.mark.ui
@pytest.mark.parametrize("legacy_shell", [False, True])
@pytest.mark.parametrize("use_root", [False, True])
def test_directory_reader_keeps_protocol_and_link_bytes_on_legacy_transport(
    monkeypatch, legacy_shell, use_root,
):
    from core import exec as execution
    from core.adb_transport import ExecutionResult
    from models.file_explorer_worker import DirectoryListWorker

    paths = []

    def capture(command, timeout, cancelled, *, stdout_sink):
        assert not cancelled()
        marker = re.search(r"ADBLAB_LIST_END_[a-f0-9]+", command[-1])[0].encode()
        raw = framed(
            ("notes.txt", "-rw-r--r--", ""), ("link", "lrwxrwxrwx", "a\r\nb\nc\r"),
        ) + marker
        if legacy_shell and command[3] == "shell":
            raw = raw.replace(b"\n", b"\r\n")
        stdout_sink.write(raw)
        paths.append(Path(stdout_sink.name))
        return ExecutionResult(returncode=0)

    monkeypatch.setattr(execution, "resolve_command", lambda command: command)
    monkeypatch.setattr(execution, "adb_runtime", lambda: None)
    monkeypatch.setattr(execution, "native_capture", capture)
    worker = DirectoryListWorker("synthetic-device", "/device", use_root)
    results = []
    worker.result_ready.connect(lambda *args: results.append(args))
    worker.run()
    assert len(results) == 1 and results[0][1] is False
    assert {entry.name for entry in results[0][0].entries} == {"notes.txt", "link"}
    assert results[0][0].symlink_targets == {"link": "a\r\nb\nc\r"}
    assert paths and all(not path.exists() for path in paths)


@pytest.mark.ui
@pytest.mark.parametrize(("failure", "category"), [
    ("timeout", "超时"), ("permission", "权限"), ("transport", "连接"),
    ("tool", "工具"), ("incomplete", "不完整"), ("metadata", "元数据"),
    ("encoding", "UTF-8"), ("local", "临时"), ("remote-output", "不完整"),
])
def test_directory_reader_reports_safe_failure_category(monkeypatch, failure, category):
    from core.exec import CommandResult
    from models.file_explorer_worker import DirectoryListWorker

    paths = []

    def unavailable_temporary(**kwargs):
        raise OSError("private-temp-path")

    if failure == "local":
        monkeypatch.setattr(
            "services.file_operations.tempfile.TemporaryDirectory", unavailable_temporary,
        )

    def capture(command, output_path, **kwargs):
        paths.append(Path(output_path))
        raw = framed(("notes.txt", "-rw-r--r--", ""))
        if failure == "metadata":
            raw = raw.replace(b"+0000\n", b"CST\n")
        if failure == "encoding":
            raw = raw.replace(b"notes.txt", b"private-name-\xff")
        if failure == "remote-output":
            raw = b"find: /private-name: Permission denied\n"
        if failure not in {"incomplete", "remote-output"}:
            raw += re.search(r"ADBLAB_LIST_END_[a-f0-9]+", command[-1])[0].encode()
        Path(output_path).write_bytes(raw)
        errors = {
            "timeout": "Timeout(30s)", "permission": "Permission denied: private-name",
            "transport": "device 'private-device' not found", "tool": "unknown command exec-out",
        }
        return CommandResult(success=failure not in errors, error=errors.get(failure, ""))

    monkeypatch.setattr("models.file_explorer_worker.CommandRunner.run_to_file", capture)
    worker = DirectoryListWorker("synthetic-device", "/device", False)
    results = []
    worker.result_ready.connect(lambda *args: results.append(args))
    worker.run()
    assert len(results) == 1 and results[0][1] is True
    assert category in results[0][0]
    assert "private-" not in results[0][0]
    assert bool(paths) == (failure != "local")
    assert all(not path.exists() for path in paths)


@pytest.fixture
def local_shell(monkeypatch):
    if os.name == "nt":
        pytest.skip("Local protocol integration requires a POSIX shell")
    wire_names = {}

    def capture(command, output_path, *, timeout, cancelled):
        assert command[:4] == ["adb", "-s", "synthetic-device", "exec-out"]
        assert not cancelled()
        with open(output_path, "wb") as output:
            process = subprocess.run(
                ["sh", "-c", command[-1]], stdout=output, stderr=subprocess.PIPE,
                timeout=timeout, check=False,
            )
        if process.returncode == 0 and wire_names:
            path = Path(output_path)
            raw = path.read_bytes()
            for stored, original in wire_names.items():
                field = b"\0" + stored + b"\0"
                assert raw.count(field) == 1
                raw = raw.replace(field, b"\0" + original + b"\0")
            path.write_bytes(raw)
        return SimpleNamespace(success=process.returncode == 0, error="synthetic failure")

    monkeypatch.setattr("models.file_explorer_worker.CommandRunner.run_to_file", capture)
    return wire_names


@pytest.mark.ui
def test_directory_worker_reads_raw_names_and_links_without_text_normalization(
    tmp_path, local_shell,
):
    from models.file_explorer_worker import DirectoryListWorker

    tmp_path = tmp_path / "directory ' ; $() "
    tmp_path.mkdir()
    for name in ("config", "config ", " config", "config->new"):
        (tmp_path / name).write_bytes(b"content")
    (tmp_path / "config ->").symlink_to("target -> \n")
    (tmp_path / " empty ").mkdir()
    worker = DirectoryListWorker("synthetic-device", str(tmp_path), False)
    result = []
    worker.result_ready.connect(lambda *args: result.append(args))
    worker.run()
    assert len(result) == 1 and result[0][1] is False
    listing = result[0][0]
    assert {entry.name for entry in listing.entries} == {
        "config", "config ", " config", "config->new", "config ->", " empty ",
    }
    assert listing.symlink_targets == {"config ->": "target -> \n"}
    assert next(entry for entry in listing.entries if entry.name == " empty ").is_dir


@pytest.mark.ui
@pytest.mark.parametrize("name", [b"config\xff", b"config\ntrailer"])
def test_worker_rejects_names_that_could_become_another_existing_file(tmp_path, local_shell, name):
    from models.file_explorer_worker import DirectoryListWorker

    (tmp_path / "config").write_text("untouched")
    try:
        descriptor = os.open(os.fsencode(tmp_path) + b"/" + name, os.O_CREAT | os.O_WRONLY, 0o600)
    except OSError as exc:
        if exc.errno != errno.EILSEQ or name != b"config\xff":
            raise
        # APFS 无法创建非法 UTF-8 名，保留真实目录命令，仅在传输结果中还原设备原始字节。
        (tmp_path / "wire-name").touch()
        local_shell[b"wire-name"] = name
    else:
        os.close(descriptor)
    result = []
    worker = DirectoryListWorker("synthetic-device", str(tmp_path), False)
    worker.result_ready.connect(lambda *args: result.append(args))
    worker.run()
    assert len(result) == 1 and result[0][1] is True
    if name == b"config\xff":
        assert "UTF-8" in result[0][0]
    assert (tmp_path / "config").read_text() == "untouched"


@pytest.mark.ui
@pytest.mark.parametrize("mode", [
    "batch", "legacy", "small", "missing", "path", "extra", "failed", "fake_end", "legacy_failed",
])
def test_grouped_directory_requires_each_identity_and_success_even_if_find_returns_zero(
    tmp_path, monkeypatch, local_shell, mode,
):
    from models.file_explorer_worker import DirectoryListWorker

    # 固定为三组，首尾各有一项。中组异常后继续交付末组，外层仍返回成功。
    tool_dir = tmp_path / "tools"
    tool_dir.mkdir()
    calls = tmp_path / "calls"
    monkeypatch.setenv("STAT_CALLS", str(calls))
    monkeypatch.setenv("STAT_CASE", mode)
    monkeypatch.setenv("PATH", str(tool_dir) + os.pathsep + os.environ["PATH"])
    for name, content in (("find", r'''
dir=$1
while [ "$#" -gt 0 ] && [ "$1" != -exec ]; do shift; done
shift
for group in a b c; do
    GROUP=$group "$1" "$2" "$3" "$4" "$dir$group"*
done
exit 0
'''), ("stat", r'''
[ "$1" = -c ] && [ "$3" = -- ] || exit 2
fmt=$2
shift 3
if [ "$GROUP" != b ]; then STAT_CASE=ok; fi
if [ "$fmt" = "%n" ]; then
    case "$STAT_CASE" in legacy*) printf "%%n\n"; exit 0;; esac
    printf "%s\n" "$@"
    exit 0
fi
printf "%s\n" "$#" >> "$STAT_CALLS"
if [ "$STAT_CASE" = missing ]; then shift; fi
for p do
    printf "%s" "-rw-r--r--|12|2026-09-29 12:00:00.000000000 +0000"
    if [ "$fmt" = "%A|%s|%y|%n" ]; then
        if [ "$STAT_CASE" = path ]; then p="/different/${p##*/}"; fi
        printf "|%s" "$p"
    fi
    printf "\n"
done
case "$STAT_CASE" in
    extra) printf "extra";;
    failed|legacy_failed) exit 1;;
    fake_end) printf "ok\nend\n"; exit 1;;
esac
''')):
        tool = tool_dir / name
        tool.write_text("#!/bin/sh\n" + content, encoding="utf-8")
        tool.chmod(0o700)

    directory = tmp_path / "dir ' | *"
    directory.mkdir()
    middle = 5 if mode == "small" else 33
    names = ["a", "c"] + [f"b {i} | [a] ? $ \\ " for i in range(middle)]
    for name in names:
        (directory / name).touch()
    result = []
    worker = DirectoryListWorker("synthetic-device", str(directory), False)
    worker.result_ready.connect(lambda *args: result.append(args))
    worker.run()
    (value, failed), = result
    counts = calls.read_text().splitlines()
    if mode in {"batch", "legacy", "small"}:
        assert not failed
        assert {row.name for row in value.entries} == set(names)
        assert counts == (["1", str(middle), "1"] if mode == "batch" else ["1"] * len(names))
    else:
        assert failed and isinstance(value, str)
        assert str(directory) not in value
        assert counts == ["1", "1" if mode == "legacy_failed" else str(middle), "1"]


@pytest.mark.ui
@pytest.mark.parametrize("failure", ["command", "truncated", "cancelled"])
def test_directory_worker_failure_or_cancel_never_delivers_usable_rows(
    tmp_path, monkeypatch, failure,
):
    from models.file_explorer_worker import DirectoryListWorker

    worker = DirectoryListWorker("synthetic-device", "/device", False)
    result, paths = [], []
    worker.result_ready.connect(lambda *args: result.append(args))

    def capture(_command, output_path, **_kwargs):
        paths.append(Path(output_path))
        Path(output_path).write_bytes(framed(("config", "-rw-r--r--", "")))
        if failure == "cancelled":
            worker.abort()
        return SimpleNamespace(success=failure != "command", error="synthetic failure")

    monkeypatch.setattr("models.file_explorer_worker.CommandRunner.run_to_file", capture)
    worker.run()
    if failure == "cancelled":
        assert result == []
    else:
        assert len(result) == 1 and result[0][1] is True
    assert paths and all(not path.exists() for path in paths)


@pytest.mark.ui
def test_refresh_preserves_directory_identity_and_rejects_legacy_text_results(
    monkeypatch, qt_application,
):
    from gui.dialogs.file_explorer import FileExplorerPage
    from models.file_explorer_worker import ADBWorker, DirectoryListWorker

    started = []
    monkeypatch.setattr(ADBWorker, "start", lambda worker: started.append(worker))
    page = FileExplorerPage(device_ip="synthetic-device")
    try:
        page._navigate("/device/folder ")
        worker = started[-1]
        assert isinstance(worker, DirectoryListWorker)
        assert worker.path == "/device/folder "
        worker.result_ready.emit("-rw-r--r-- 1 shell shell 4 May 30 12:34 guessed", False)
        qt_application.processEvents()
        assert page.current_path != "/device/folder "
        assert all(page._file_name_at(row) != "guessed" for row in range(page.table.rowCount()))
        page._navigate("/device/folder ")
        started[-1].result_ready.emit(explorer.parse_directory_listing(framed(
            ("config", "-rw-r--r--", ""), ("config ", "-rw-r--r--", ""),
            ("config ->", "lrwxrwxrwx", "target"),
        )), False)
        qt_application.processEvents()
        assert page.current_path == "/device/folder "
        assert {page._file_name_at(row) for row in range(page.table.rowCount())} == {
            "..", "config", "config ", "config ->",
        }
        opened = []
        monkeypatch.setattr(page, "_view_or_pull", opened.append)
        row = next(row for row in range(page.table.rowCount())
                   if page._file_name_at(row) == "config ")
        page._on_double_click(row, 0)
        assert opened == ["config "]
        deleted = []
        monkeypatch.setattr(
            page._ops_controller, "_enqueue_batch", lambda *args: deleted.append(args),
        )
        page._request_delete(["config ", "config ->"])
        assert deleted == [("delete", [
            ("config ", "/device/folder /config ", ""),
            ("config ->", "/device/folder /config ->", ""),
        ], "/device/folder ")]
        page._refresh()
        assert started[-1].path == "/device/folder "
    finally:
        page.close()


@pytest.mark.ui
@pytest.mark.parametrize("payload", ["/device/folder ", {"path": "/device/folder "}])
def test_programmatic_activation_preserves_directory_name(monkeypatch, qt_application, payload):
    from gui.dialogs.file_explorer import FileExplorerPage
    from models.file_explorer_worker import ADBWorker

    started = []
    monkeypatch.setattr(ADBWorker, "start", lambda worker: started.append(worker))
    page = FileExplorerPage(device_ip="synthetic-device")
    try:
        page.activate(payload)
        assert started[-1].path == "/device/folder "
    finally:
        page.close()


@pytest.mark.ui
def test_closing_directory_reader_cancels_and_waits_without_delivering_late_rows(
    monkeypatch, qt_application,
):
    from gui.dialogs.file_explorer import FileExplorerPage
    from tests.ui_geometry_helpers import wait_until

    entered, release = threading.Event(), threading.Event()
    callbacks = []

    def capture(_command, _output_path, *, cancelled, **_kwargs):
        callbacks.append(cancelled)
        entered.set()
        assert release.wait(2)
        assert cancelled()
        return SimpleNamespace(success=False)

    monkeypatch.setattr("models.file_explorer_worker.CommandRunner.run_to_file", capture)
    page = FileExplorerPage(device_ip="synthetic-device")
    try:
        page._refresh()
        wait_until(qt_application, entered.is_set)
        assert page.request_dispose() is False
        assert callbacks[0]()
        assert not page._disposed
        release.set()
        wait_until(qt_application, lambda: page._disposed)
        assert not page._workers
        assert page.table.rowCount() == 0
    finally:
        release.set()
        page.close()
