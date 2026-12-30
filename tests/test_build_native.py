"""原生扩展自举、来源校验和安装前拒绝路径，测试不替换当前解释器的扩展。"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "build_native.py"


def test_help_bootstraps_without_site_packages_or_toolchain(tmp_path):
    result = subprocess.run(
        [sys.executable, "-I", "-S", str(SCRIPT), "--help"],
        cwd=tmp_path, env={**os.environ, "PATH": ""}, capture_output=True, timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert all(flag in result.stdout for flag in (b"--build", b"--install", b"--verify"))


@pytest.fixture
def builder(tmp_path, monkeypatch):
    from scripts import build_native

    shutil.copytree(ROOT / "native", tmp_path / "native", ignore=shutil.ignore_patterns("target"))
    (tmp_path / "core").mkdir()
    shutil.copyfile(ROOT / "core/native_backend.py", tmp_path / "core/native_backend.py")
    monkeypatch.setattr(build_native, "ROOT", tmp_path)
    return build_native


def test_snapshot_tracks_native_sources_lock_and_api_but_not_python_edits(builder, tmp_path):
    original = builder.identity(tmp_path)
    snapshot = tmp_path / "snapshot"
    builder.snapshot(snapshot)
    assert builder.identity(snapshot) == original
    backend = tmp_path / "core/native_backend.py"
    backend.write_text(f"API_VERSION = {original['api']}\n", encoding="utf-8")
    assert builder.identity(tmp_path) == original
    for name in ("native/Cargo.lock", "native/crates/adblab-python/src/lib.rs",
                 "native/crates/adblab-python/pyproject.toml", "core/native_backend.py"):
        path = tmp_path / name
        old = path.read_bytes()
        path.write_bytes(b"API_VERSION = 88\n" if path == backend else old + b"\n")
        assert builder.identity(tmp_path)["build_id"] != original["build_id"]
        path.write_bytes(old)
    assert builder.identity(snapshot) == original


@pytest.mark.parametrize("field", ["api", "target", "build_id", "wheel_sha256", "wheel"])
def test_stale_wheel_rejected_before_pip_or_import(builder, tmp_path, monkeypatch, field):
    wheel = tmp_path / "adblab_native-0.0.0-cp311-abi3-win_amd64.whl"
    wheel.write_bytes(b"rejected before opening")
    info = dict(builder.identity(tmp_path), wheel=wheel.name, wheel_sha256=builder.sha256(wheel),
                module_sha256="0" * 64)
    info[field] = "invalid"
    wheel.with_suffix(".whl.json").write_text(json.dumps(info), encoding="utf-8")
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("unexpected process"))
    assert builder.main(["--install", "--wheel", str(wheel)]) == 1


@pytest.mark.parametrize("argv", [
    [], ["--install"], ["--build", "--wheel", "old.whl"], ["--out", "."], ["--wheel", "x"],
])
def test_ambiguous_operations_do_not_install(builder, argv):
    with pytest.raises(SystemExit) as raised:
        builder.main(argv)
    assert raised.value.code == 2


@pytest.mark.parametrize(("host", "machine", "target"), [
    ("win32", "AMD64", "x86_64-pc-windows-msvc"),
    ("darwin", "arm64", "aarch64-apple-darwin"),
    ("darwin", "x86_64", "x86_64-apple-darwin"),
    ("linux", "x86_64", "x86_64-unknown-linux-gnu"),
])
def test_target_matches_python_and_ci(builder, monkeypatch, host, machine, target):
    monkeypatch.setattr(builder.sys, "platform", host)
    monkeypatch.setattr(builder.platform, "machine", lambda: machine)
    assert builder.rust_target() == target


def test_build_uses_snapshot_and_retains_previous_wheel(builder, monkeypatch, tmp_path):
    info = builder.identity(tmp_path)
    out = tmp_path / "out"
    checks = []

    def versions(cmd, *, cwd, env, **kw):
        checks.append((cwd, env))
        return {"rustc": f"host: {info['target']}\nrelease: {info['rust']}",
                "cargo": f"cargo {info['rust']}",
                builder.maturin_command(): f"maturin {info['maturin']}"}[cmd[0]]

    def compile_wheel(cmd, *, cwd, env, **kwargs):
        assert checks == [(cwd, env)] * 3
        checks.clear()
        assert cwd != tmp_path / builder.CRATE
        assert builder.identity(cwd.parents[2]) == info
        assert cmd[:4] == [builder.maturin_command(), "build", "--release", "--locked"]
        assert cmd[cmd.index("--target") + 1] == info["target"]
        assert cmd[cmd.index("--interpreter") + 1] == sys.executable
        assert env["PYO3_PYTHON"] == sys.executable
        assert env["ADBLAB_NATIVE_BUILD_ID"] == info["build_id"]
        wheels = Path(cmd[cmd.index("--out") + 1])
        wheels.mkdir()
        (wheels / "adblab_native-0.0.0-cp311-abi3-win_amd64.whl").write_bytes(b"artifact")

    monkeypatch.setattr(builder, "git_state", lambda: {"commit": "123", "dirty": True})
    monkeypatch.setattr(subprocess, "check_output", versions)
    monkeypatch.setattr(subprocess, "run", compile_wheel)
    monkeypatch.setattr(builder, "preflight", lambda w, i, s: {
        "wheel": w.name, "wheel_sha256": builder.sha256(w), "module_sha256": "0" * 64,
    })
    first = builder.build(out, info, tmp_path / "one")
    second = builder.build(out, info, tmp_path / "two")
    assert first.parent != second.parent
    assert first.read_bytes() == second.read_bytes() == b"artifact"
    manifest = json.loads(first.with_suffix(".whl.json").read_bytes())
    assert manifest["build_id"] == info["build_id"]
    assert manifest["git"] == {"commit": "123", "dirty": True}
    assert str(tmp_path) not in json.dumps(manifest)


def test_failed_preflight_never_installs_into_active_interpreter(builder, monkeypatch, tmp_path):
    wheel = tmp_path / "adblab_native-0.0.0-cp311-abi3-win_amd64.whl"
    wheel.write_bytes(b"artifact")
    info = dict(builder.identity(tmp_path), wheel=wheel.name, wheel_sha256=builder.sha256(wheel),
                module_sha256="0" * 64)
    wheel.with_suffix(".whl.json").write_text(json.dumps(info), encoding="utf-8")
    installs = []

    def install(copy, target=None):
        assert copy != wheel and copy.read_bytes() == wheel.read_bytes()
        installs.append(target)

    monkeypatch.setattr(builder, "pip_install", install)
    monkeypatch.setattr(builder, "probe", lambda *args: {"module_sha256": "1" * 64})
    assert builder.main(["--wheel", str(wheel), "--install"]) == 1
    assert len(installs) == 1 and installs[0].name == "site"


def test_verify_uses_new_isolated_python_without_toolchain(builder, monkeypatch, tmp_path):
    site = tmp_path / "site"
    monkeypatch.setattr(builder.sysconfig, "get_path", lambda name: str(site))
    monkeypatch.setattr(builder, "check_tools", lambda *a: pytest.fail("unexpected toolchain"))
    monkeypatch.setenv("ADBLAB_NATIVE_BACKEND", "auto")
    probes = []

    def child(command, **kwargs):
        probes.append(command)
        return b'{"module_sha256":"abc"}'

    monkeypatch.setattr(subprocess, "check_output", child)
    assert builder.main(["--verify"]) == 0
    assert len(probes) == 1
    assert probes[0][:3] == [sys.executable, "-I", "-S"]
    assert str(site) in probes[0] and builder.identity(tmp_path)["build_id"] in probes[0]


def test_missing_extension_does_not_import_project_shadow(builder, tmp_path):
    shutil.copytree(ROOT / "scripts", tmp_path / "scripts",
                    ignore=shutil.ignore_patterns("__pycache__"))
    marker = tmp_path / "unexpected"
    (tmp_path / "_adblab_native.py").write_text(
        f"from pathlib import Path\nPath({str(marker)!r}).touch()\n", encoding="utf-8",
    )
    with pytest.raises(subprocess.CalledProcessError):
        builder.probe(tmp_path / "empty", builder.identity(tmp_path))
    assert not marker.exists()


def test_windows_loaded_pyd_prevents_replacement(builder, tmp_path, monkeypatch):
    package = tmp_path / "_adblab_native"
    package.mkdir()
    (package / "_adblab_native.pyd").touch()
    monkeypatch.setattr(sys, "platform", "win32")

    def busy(*args, **kwargs):
        raise PermissionError("in use")

    monkeypatch.setattr(Path, "open", busy)
    with pytest.raises(ValueError, match="关闭"):
        builder.ensure_not_in_use(tmp_path)


@pytest.mark.parametrize("mode", ["python", "unknown"])
def test_invalid_mode_rejected_before_install_or_build(builder, monkeypatch, mode, capsys):
    monkeypatch.setenv("ADBLAB_NATIVE_BACKEND", mode)
    monkeypatch.setattr(builder, "check_tools", lambda info: pytest.fail("build started"))
    assert builder.main(["--build", "--install", "--verify"]) == 1
    assert "ADBLAB_NATIVE_BACKEND" in capsys.readouterr().err


def test_check_prefers_interpreter_maturin_without_activation(builder, monkeypatch, tmp_path):
    executable = tmp_path / ("maturin.exe" if sys.platform == "win32" else "maturin")
    executable.touch(mode=0o755)
    info = builder.identity(tmp_path)
    monkeypatch.setattr(builder.sysconfig, "get_path", lambda name: str(tmp_path))

    def tool(cmd, **kw):
        if cmd[0] == "rustc":
            return f"host: {info['target']}\nrelease: {info['rust']}"
        if cmd[0] == "cargo":
            return f"cargo {info['rust']}"
        assert Path(cmd[0]) == executable
        return f"maturin {info['maturin']}"

    monkeypatch.setattr(subprocess, "check_output", tool)
    assert builder.main(["--check"]) == 0


@pytest.mark.parametrize("options", [["--check"], ["--build"]])
def test_rustup_override_in_snapshot_rejects_compiler(builder, monkeypatch, tmp_path, options):
    info = builder.identity(tmp_path)

    def tools(cmd, **kwargs):
        if cmd[0] == "rustc":
            cwd = kwargs.get("cwd")
            version = "1.85.0" if cwd and (cwd / "Cargo.toml").is_file() else info["rust"]
            return f"host: {info['target']}\nrelease: {version}"
        if cmd[0] == "cargo":
            return f"cargo {info['rust']}"
        return f"maturin {info['maturin']}"

    monkeypatch.setattr(subprocess, "check_output", tools)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("compiler mismatch"))
    assert builder.main(options) == 1


@pytest.mark.parametrize("environment", ["global", "different-ci", "outside-prefix", "venv", "ci"])
def test_install_scoped_to_current_venv_or_setup_python(
    builder, tmp_path, monkeypatch, environment,
):
    prefix = tmp_path / "python"
    site = (tmp_path if environment == "outside-prefix" else prefix) / "site-packages"
    monkeypatch.setattr(sys, "prefix", str(prefix))
    isolated = environment in ("venv", "outside-prefix")
    monkeypatch.setattr(sys, "base_prefix", str(tmp_path / "base" if isolated else prefix))
    monkeypatch.setenv("GITHUB_ACTIONS", "true" if "ci" in environment else "false")
    monkeypatch.setenv("pythonLocation", str(tmp_path if environment == "different-ci" else prefix))
    monkeypatch.setattr(builder.sysconfig, "get_path", lambda name: str(site))
    monkeypatch.setattr(builder, "build", lambda *a: Path("own.whl"))
    monkeypatch.setattr(builder, "check_tools", lambda *a: None)
    installs = []
    monkeypatch.setattr(builder, "pip_install", installs.append)
    allowed = environment in ("venv", "ci")
    assert builder.main(["--build", "--install"]) == (0 if allowed else 1)
    assert len(installs) == int(allowed)


def test_pip_never_falls_back_to_user_site(builder, tmp_path, monkeypatch):
    commands = []
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: commands.append(cmd))
    builder.pip_install(tmp_path / "wheel.whl")
    assert "--no-user" in commands[0]


@pytest.mark.parametrize("with_wheel", [False, True])
def test_probe_supplies_resolved_site_to_validator(builder, tmp_path, monkeypatch, with_wheel):
    from importlib.machinery import EXTENSION_SUFFIXES
    from types import SimpleNamespace

    site = tmp_path / "site"
    package = site / "_adblab_native"
    package.mkdir(parents=True)
    (package / "__init__.py").touch()
    binary = package / ("_adblab_native" + EXTENSION_SUFFIXES[0])
    binary.touch()
    wheel = tmp_path / "sample.whl" if with_wheel else None
    calls = []

    def validate(*args, module_root=None):
        calls.append((args, module_root))

    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setitem(sys.modules, "check_build_artifacts", SimpleNamespace(
        check_native=validate, check_native_runtime=validate,
    ))
    monkeypatch.setitem(sys.modules, "_adblab_native._adblab_native",
                        SimpleNamespace(__file__=str(binary), BUILD_ID="test"))
    builder._probe(site / ".." / "site", "test", wheel)
    assert calls == [((wheel,) if with_wheel else (), site.resolve())]


@pytest.mark.parametrize("redirect", ["__init__.py", "binary"])
def test_probe_rejects_redirect_before_import(builder, tmp_path, monkeypatch, redirect):
    from importlib.machinery import EXTENSION_SUFFIXES
    from types import SimpleNamespace

    site = tmp_path.resolve() / "site"
    package = site / "_adblab_native"
    package.mkdir(parents=True)
    init = package / "__init__.py"
    binary = package / ("_adblab_native" + EXTENSION_SUFFIXES[0])
    init.touch()
    binary.touch()
    redirected = binary if redirect == "binary" else init
    resolve = Path.resolve
    monkeypatch.setattr(Path, "resolve",
                        lambda p: site.parent / p.name if p == redirected else resolve(p))
    monkeypatch.setitem(sys.modules, "check_build_artifacts", SimpleNamespace(
        check_native_runtime=lambda **kw: pytest.fail("unexpected import"),
    ))
    with pytest.raises(SystemExit, match="真实路径"):
        builder._probe(site, "test", None)
