"""启动基准使用合成 Windows 目录，保留真实安装身份校验，不派生进程。"""

from __future__ import annotations

import hashlib
import json
import stat
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from core import native_process
from core import windows_installation as installation
from scripts import benchmark_hotpaths as benchmark
from utils.app_metadata import APP_RELEASE_TAG, APP_VERSION

PORTABLE = f"ADBLab-win-x64-{APP_RELEASE_TAG}.exe"


def _installed(root, state="ready"):
    executable = root / installation.MAIN_EXECUTABLE
    executable.write_bytes(b"fixture")
    manifest = root / installation.INSTALL_MANIFEST
    manifest.write_text(
        f"{hashlib.sha256(executable.read_bytes()).hexdigest()}\t{executable.name}\n",
        encoding="utf-8-sig",
    )
    (root / installation.INSTALL_MARKER).write_text(
        f"[Installation]\nFormatVersion=1\nAppId={installation.APP_ID}\n"
        f"MainExecutable={executable.name}\nState={state}\nCompletedVersion={APP_VERSION}\n"
        f"ManifestSha256={hashlib.sha256(manifest.read_bytes()).hexdigest()}\n"
        "PendingVersion=\nPendingManifestSha256=\n",
        encoding="utf-8-sig",
    )
    (root / installation.INSTALL_LOCK).touch()
    return executable


@pytest.fixture
def probe(monkeypatch, tmp_path):
    events = []
    windows = SimpleNamespace(platform="win32", executable=sys.executable, stderr=sys.stderr)
    monkeypatch.setattr(benchmark, "sys", windows)
    monkeypatch.setattr(benchmark, "os", SimpleNamespace(environ={}))
    monkeypatch.setattr(benchmark, "_peak_mib", lambda: 1)
    monkeypatch.setattr(installation, "sys", windows)

    def acquire(path):
        assert path == tmp_path / installation.INSTALL_LOCK
        events.append("acquire")
        return 42

    def close(handle):
        assert handle == 42
        events.append("close")
        return True

    monkeypatch.setattr(installation, "_open_running_lock", acquire)
    monkeypatch.setattr(installation, "_windows_api", lambda: SimpleNamespace(CloseHandle=close))

    @contextmanager
    def isolated(command, **kwargs):
        events.append(native_process._launcher_prefix())
        yield SimpleNamespace(communicate=lambda timeout: (b"ok", b"err"), returncode=7)

    def direct(command, **kwargs):
        events.append("direct")
        return SimpleNamespace(stdout=b"ok", stderr=b"err", returncode=7)

    monkeypatch.setattr(native_process, "NativeProcess", isolated)
    monkeypatch.setattr(native_process, "run_native", direct)

    def run(executable):
        monkeypatch.setattr(sys, "argv", [
            "benchmark_hotpaths", "launcher", "--app", str(executable), "--rounds", "1",
        ])
        benchmark.main()

    return run, events


@pytest.mark.parametrize("target", ["installed", "portable"])
def test_launcher_reports_target_and_keeps_guard_through_both_rounds(
    probe, tmp_path, capsys, target,
):
    run, events = probe
    (tmp_path / "_internal").mkdir()
    if target == "installed":
        app = _installed(tmp_path)
    else:
        app = tmp_path / PORTABLE
        app.write_bytes(b"fixture")
    run(app)
    report = json.loads(capsys.readouterr().out)
    assert report["launcher_target"] == target
    assert {"direct_ms", "isolated_ms", "paired_difference_ms"} <= report.keys()
    prefix = [str(app), "--adblab-native-launch"]
    calls = [prefix, "direct", "direct", prefix]
    assert events == (["acquire", *calls, "close"] if target == "installed" else calls)


@pytest.mark.parametrize("name", [
    "ADBLab.exe", "other.exe", "ADBLab-win-x64-v0.0.0.exe",
    f"ADBLab-win-x64-{APP_RELEASE_TAG}-setup.exe",
])
def test_launcher_rejects_unmanaged_or_wrong_entry_before_timing(probe, tmp_path, name):
    run, events = probe
    (tmp_path / "_internal").mkdir()
    app = tmp_path / name
    app.write_bytes(b"fixture")
    with pytest.raises(SystemExit) as error:
        run(app)
    assert error.value.code == 2
    assert not events


@pytest.mark.parametrize("invalid", ["empty", "missing_internal", "exe_link", "internal_link"])
def test_launcher_requires_plain_portable_entry_and_layout(probe, tmp_path, monkeypatch, invalid):
    run, events = probe
    app = tmp_path / PORTABLE
    app.write_bytes(b"" if invalid == "empty" else b"fixture")
    internal = tmp_path / "_internal"
    if invalid != "missing_internal":
        internal.mkdir()
    if invalid in {"exe_link", "internal_link"}:
        # 模拟 Windows 重解析属性，避免要求本机具备创建链接的权限。
        reparse = app if invalid == "exe_link" else internal
        original = Path.lstat

        def metadata(path):
            result = original(path)
            if path == reparse:
                return SimpleNamespace(
                    st_mode=result.st_mode, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT,
                )
            return result

        monkeypatch.setattr(Path, "lstat", metadata)
    with pytest.raises(SystemExit) as error:
        run(app)
    assert error.value.code == 2
    assert not events


def test_launcher_does_not_measure_windows_entry_on_other_platforms(probe, tmp_path, monkeypatch):
    run, events = probe
    monkeypatch.setattr(benchmark.sys, "platform", "darwin")
    with pytest.raises(SystemExit) as error:
        run(_installed(tmp_path))
    assert error.value.code == 2
    assert not events


@pytest.mark.parametrize("control", [installation.INSTALL_MARKER, installation.INSTALL_LOCK])
def test_launcher_never_treats_broken_installation_as_portable(probe, tmp_path, capsys, control):
    run, events = probe
    (tmp_path / "_internal").mkdir()
    app = tmp_path / PORTABLE
    app.write_bytes(b"fixture")
    (tmp_path / control).touch()
    with pytest.raises(SystemExit) as error:
        run(app)
    assert error.value.code == 2
    assert "安装信息损坏" in capsys.readouterr().err
    assert not events


@pytest.mark.parametrize("reason", ["maintenance", "installing", "removing", "damaged"])
def test_launcher_rejects_unavailable_installation_and_closes_acquired_guard(
    probe, tmp_path, monkeypatch, capsys, reason,
):
    run, events = probe
    app = _installed(tmp_path, reason if reason in {"installing", "removing"} else "ready")
    if reason == "maintenance":
        def busy(path):
            error = OSError("busy")
            error.winerror = 32
            raise error

        monkeypatch.setattr(installation, "_open_running_lock", busy)
    elif reason == "damaged":
        (tmp_path / installation.INSTALL_MANIFEST).write_bytes(b"changed")
    with pytest.raises(SystemExit) as error:
        run(app)
    assert error.value.code == 2
    kind = "incomplete" if reason in {"installing", "removing"} else reason
    assert str(installation.InstallationUnavailable(kind)) in capsys.readouterr().err
    assert events == ([] if reason == "maintenance" else ["acquire", "close"])


@pytest.mark.parametrize("failure", [KeyboardInterrupt(), TimeoutError(), RuntimeError()])
def test_launcher_failure_releases_guard_without_replaying_command(
    probe, tmp_path, monkeypatch, failure,
):
    run, events = probe
    app = _installed(tmp_path)

    def interrupted(command, **kwargs):
        events.append("interrupted")
        raise failure

    monkeypatch.setattr(native_process, "NativeProcess", interrupted)
    with pytest.raises(type(failure)) as error:
        run(app)
    assert error.value is failure
    assert events == ["acquire", "interrupted", "close"]
