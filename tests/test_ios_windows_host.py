"""在任意平台以合成安装目录验证 Windows 私有宿主准备和回收。"""

import os
from pathlib import Path

import pytest


def _write(path: Path, data: bytes = b"fixture") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _portable_test_junction(monkeypatch, host):
    if os.name != "nt":
        monkeypatch.setattr(
            host, "_junction", lambda source, target: target.symlink_to(source, True),
        )


@pytest.fixture
def host(monkeypatch, tmp_path):
    from services.remote import ios_windows_host as host

    core = _write(tmp_path / "provider" / "iPhoneMirror.Core.dll")
    _write(core.with_name("iPhoneMirror.UsbConfigurationSwitch.exe"), b"switch")
    _write(core.with_name("libusb0.dll"), b"usb")
    _write(core.parent / "Wireless" / "avcodec-58.dll", b"codec")
    monkeypatch.setattr(host, "resolve_core_path", lambda: core)
    monkeypatch.setattr(host, "user_data_root", lambda: tmp_path / "profile")
    monkeypatch.setattr(host, "_wait_for_helper", lambda _path: None)
    monkeypatch.setattr(host, "locked_file", lambda path: path.open("rb"))
    return host, core


def test_source_uses_base_interpreter_and_only_known_sibling_binaries(host, tmp_path, monkeypatch):
    host, core = host
    exe = _write(tmp_path / "Python" / "python.exe")
    runtime = f"python{host.sys.version_info.major}{host.sys.version_info.minor}.dll"
    _write(exe.with_name(runtime))
    venv = tmp_path / "project" / ".venv"
    (venv / "Lib" / "site-packages").mkdir(parents=True)
    monkeypatch.setattr(host.sys, "_base_executable", str(exe), raising=False)
    monkeypatch.setattr(host.sys, "base_prefix", str(exe.parent))
    monkeypatch.setattr(host.sys, "prefix", str(venv))
    monkeypatch.setenv("PYTHONPATH", "outside-site")
    with host.windows_worker_launch() as (command, env):
        staged = Path(command[0])
        assert staged.name == "python.exe" and staged.parent != exe.parent
        assert command[-1] == "--ios-mirror-worker" and Path(command[-2]).name == "main.py"
        assert staged.with_name("iPhoneMirror.UsbConfigurationSwitch.exe").read_bytes() == b"switch"
        assert staged.with_name("libusb0.dll").read_bytes() == b"usb"
        assert staged.with_name(runtime).is_file()
        assert not staged.with_name("Wireless").exists()
        assert env["ADBLAB_IPHONE_MIRROR_CORE"] == str(core)
        assert env["PYTHONHOME"] == str(exe.parent)
        assert str(venv / "Lib" / "site-packages") in env["PYTHONPATH"]
        assert "outside-site" not in env["PYTHONPATH"]
    assert not staged.parent.exists()
    assert exe.is_file() and core.is_file()


def test_frozen_junction_is_removed_without_deleting_installation(host, tmp_path, monkeypatch):
    host, core = host
    program = _write(tmp_path / "installed" / "ADBLab.exe")
    payload = _write(program.parent / "_internal" / "python311.dll")
    monkeypatch.setattr(host.sys, "frozen", True, raising=False)
    monkeypatch.setattr(host.sys, "_MEIPASS", str(payload.parent), raising=False)
    monkeypatch.setattr(host.sys, "executable", str(program))
    _portable_test_junction(monkeypatch, host)
    guarded = []
    class Guard:
        def close(self):
            guarded.append("released")

    monkeypatch.setattr(
        host, "acquire_installation_guard", lambda exe: guarded.append(exe) or Guard(),
    )
    with host.windows_worker_launch() as (command, env):
        staged = Path(command[0])
        assert command == [str(staged), "--ios-mirror-worker"]
        assert (staged.parent / "_internal" / payload.name).samefile(payload)
        assert env["PYINSTALLER_RESET_ENVIRONMENT"] == "1"
        assert guarded == [program]
    assert guarded == [program, "released"]
    assert payload.is_file() and not staged.parent.exists()
    assert core.with_name("libusb0.dll").is_file()


def test_missing_provider_helper_fails_without_writing_original(host):
    host, core = host
    core.with_name("iPhoneMirror.UsbConfigurationSwitch.exe").unlink()
    with pytest.raises(host.CaptureError, match="^switch_helper_missing$"):
        with host.windows_worker_launch():
            pytest.fail("missing helper")


def test_nested_contexts_have_distinct_file_ownership(host, tmp_path, monkeypatch):
    host, _ = host
    exe = _write(tmp_path / "base" / "python.exe")
    _write(exe.with_name(f"python{host.sys.version_info.major}{host.sys.version_info.minor}.dll"))
    monkeypatch.setattr(host.sys, "_base_executable", str(exe), raising=False)
    monkeypatch.setattr(host.sys, "base_prefix", str(exe.parent))
    with host.windows_worker_launch() as (first, _):
        with host.windows_worker_launch() as (second, _):
            assert first[0] != second[0]
        assert Path(first[0]).exists() and not Path(second[0]).exists()


def test_existing_helper_process_blocks_layout_disposal(host, tmp_path, monkeypatch):
    host, _ = host
    exe = _write(tmp_path / "base" / "python.exe")
    _write(exe.with_name(f"python{host.sys.version_info.major}{host.sys.version_info.minor}.dll"))
    monkeypatch.setattr(host.sys, "_base_executable", str(exe), raising=False)
    monkeypatch.setattr(host.sys, "base_prefix", str(exe.parent))

    def occupied(_path):
        raise OSError("private OS detail")

    monkeypatch.setattr(host, "_wait_for_helper", occupied)
    with pytest.raises(host.CaptureError, match="^cleanup_failed$"):
        with host.windows_worker_launch() as (command, _):
            host_directory = Path(command[0]).parent
    assert (host_directory / "iPhoneMirror.UsbConfigurationSwitch.exe").exists()


def test_wait_only_observes_the_exact_helper_image(monkeypatch, tmp_path):
    from unittest.mock import Mock

    from services.remote import ios_windows_host as host

    path = tmp_path / "private" / host._SWITCH
    own = Mock(info={"name": host._SWITCH}, exe=lambda: str(path))
    other = Mock(info={"name": host._SWITCH}, exe=lambda: str(tmp_path / "other" / host._SWITCH))
    app = Mock(info={"name": "ADBLab.exe"})
    monkeypatch.setattr(host.psutil, "process_iter", lambda _columns: [app, other, own])
    wait = Mock(return_value=([own], []))
    monkeypatch.setattr(host.psutil, "wait_procs", wait)
    host._wait_for_helper(path)
    assert wait.call_args.args[0] == [own]
    app.exe.assert_not_called()


def test_partial_junction_failure_only_removes_owned_files(host, tmp_path, monkeypatch):
    host, _ = host
    program = _write(tmp_path / "installed" / "ADBLab.exe")
    payload = _write(program.parent / "_internal" / "python311.dll")
    monkeypatch.setattr(host.sys, "frozen", True, raising=False)
    monkeypatch.setattr(host.sys, "_MEIPASS", str(payload.parent), raising=False)
    monkeypatch.setattr(host.sys, "executable", str(program))
    monkeypatch.setattr(host, "acquire_installation_guard", lambda _exe: None)

    def invalid_volume(_source, target):
        target.mkdir()
        raise OSError("cannot create mount point")

    monkeypatch.setattr(host, "_junction", invalid_volume)
    with pytest.raises(host.CaptureError, match="^backend_incompatible$"):
        with host.windows_worker_launch():
            pytest.fail("invalid junction")
    assert not list((host.user_data_root() / "cache" / "ios-preview").iterdir())
    assert payload.is_file()


def test_original_install_guard_release_error_is_a_cleanup_failure(host, tmp_path, monkeypatch):
    from unittest.mock import Mock

    host, _ = host
    program = _write(tmp_path / "installed" / "ADBLab.exe")
    payload = _write(program.parent / "_internal" / "python311.dll")
    monkeypatch.setattr(host.sys, "frozen", True, raising=False)
    monkeypatch.setattr(host.sys, "_MEIPASS", str(payload.parent), raising=False)
    monkeypatch.setattr(host.sys, "executable", str(program))
    _portable_test_junction(monkeypatch, host)
    guard = Mock()
    guard.close.side_effect = OSError("private OS detail")
    monkeypatch.setattr(host, "acquire_installation_guard", lambda _exe: guard)
    with pytest.raises(host.CaptureError, match="^cleanup_failed$"):
        with host.windows_worker_launch():
            pass
    assert payload.is_file()
