"""运行构建描述以验证共享清单、平台边界与无构建预览。"""

import ast
import json
import runpy
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def x64_host(monkeypatch):
    monkeypatch.setattr("utils.tool_manifest.host_platform.machine", lambda: "x86_64")


def _spec_analysis(monkeypatch, platform):
    from PyInstaller.utils import hooks

    analysis_options = {}

    def analysis(*args, **kwargs):
        analysis_options.update(kwargs)
        return SimpleNamespace(
            pure=(), zipped_data=(), scripts=(), binaries=(), zipfiles=(), datas=(),
        )

    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(hooks, "collect_submodules", lambda package: [f"{package}.included"])
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0))
    runpy.run_path(str(ROOT / "ADBLab.spec"), init_globals={
        "SPECPATH": str(ROOT), "Analysis": analysis,
        "PYZ": lambda *a, **k: None, "EXE": lambda *a, **k: None,
        "COLLECT": lambda *a, **k: None,
    })
    return analysis_options


@pytest.mark.parametrize("platform", ["win32", "darwin", "linux"])
def test_spec_and_cli_consume_the_same_resources_and_hidden_imports(monkeypatch, platform):
    from scripts import build_app, packaging_manifest

    command = build_app.build_command(name="example", platform=platform)
    options = _spec_analysis(monkeypatch, platform)
    separator = ";" if platform == "win32" else ":"
    cli_data = [command[index + 1] for index, item in enumerate(command) if item == "--add-data"]
    cli_packages = [
        command[index + 1] for index, item in enumerate(command) if item == "--collect-submodules"
    ]
    expected_data = packaging_manifest.resource_datas(platform)
    assert options["datas"] == expected_data
    assert cli_data == [f"{ROOT / source}{separator}{target}" for source, target in expected_data]
    assert cli_packages == ["mobileperf", "qfluentwidgets"]
    assert options["hiddenimports"] == ["mobileperf.included", "qfluentwidgets.included"]
    assert (("runtime-tools/windows-x86_64", "runtime-tools/windows-x86_64")
            in expected_data) is (platform == "win32")
    assert (("runtime-tools/aapt2/windows-x86_64", "runtime-tools/aapt2/windows-x86_64")
            in expected_data) is (platform == "win32")
    assert (("runtime-tools/aapt2/linux-x86_64", "runtime-tools/aapt2/linux-x86_64")
            in expected_data) is (platform == "linux")
    assert ("build/runtime-helpers", "runtime-helpers") in expected_data


def test_macos_build_defaults_to_windowed_app_and_rejects_onefile():
    from scripts.build_app import build_command

    command = build_command(name="example", platform="darwin")
    assert "--onedir" in command
    assert "--windowed" in command
    assert Path(command[command.index("--icon") + 1]) == ROOT / "resources/app-icon.png"
    for override in ("custom.icns", "NONE"):
        command = build_command(name="example", platform="darwin", icon=override)
        expected = str(ROOT / override) if override != "NONE" else "NONE"
        assert command[command.index("--icon") + 1] == expected
    with pytest.raises(ValueError, match="onedir"):
        build_command(name="example", platform="darwin", onefile=True)


def test_macos_cli_rejects_onefile_before_preparing_tools(monkeypatch, capsys):
    from scripts import build_app

    monkeypatch.setattr(build_app.sys, "platform", "darwin")

    def unexpected_subprocess(*args, **kwargs):
        raise AssertionError("invalid mode must not prepare or build")

    monkeypatch.setattr(build_app.subprocess, "run", unexpected_subprocess)
    with pytest.raises(SystemExit) as failure:
        build_app.main(["--onefile"])
    assert failure.value.code == 2
    assert "onedir" in capsys.readouterr().err


@pytest.mark.parametrize("entry", ["cli", "spec"])
def test_build_rejects_missing_native_module_before_preparing_tools(monkeypatch, entry, capsys):
    """扩展缺失时两种构建入口都必须在准备工具及调用打包器前失败。"""
    from scripts import build_app
    from scripts.check_build_artifacts import CheckError

    def unavailable():
        raise RuntimeError("请安装 Rust 扩展")

    def unexpected(*_args, **_kwargs):
        pytest.fail("构建预检失败后仍启动了子进程")

    monkeypatch.setattr("core.native_backend.check_backend", unavailable)
    monkeypatch.setattr(subprocess, "run", unexpected)
    if entry == "cli":
        assert build_app.main(["--onedir"]) == 1
        assert "请安装 Rust 扩展" in capsys.readouterr().err
    else:
        with pytest.raises(CheckError, match="请安装 Rust 扩展"):
            runpy.run_path(str(ROOT / "ADBLab.spec"), init_globals={"SPECPATH": str(ROOT)})


def test_manifest_change_reaches_both_real_consumers(monkeypatch):
    from scripts import build_app, packaging_manifest

    monkeypatch.setattr(
        packaging_manifest, "COMMON_DATA",
        (*packaging_manifest.COMMON_DATA, ("extra/file.bin", "extra")),
    )
    monkeypatch.setattr(
        packaging_manifest, "SUBMODULE_PACKAGES",
        (*packaging_manifest.SUBMODULE_PACKAGES, "extra_package"),
    )
    command = build_app.build_command(name="example", platform="win32")
    options = _spec_analysis(monkeypatch, "win32")
    assert f"{ROOT / 'extra/file.bin'};extra" in command
    assert ("extra/file.bin", "extra") in options["datas"]
    assert "extra_package" in command
    assert "extra_package.included" in options["hiddenimports"]


def test_spec_finds_manifest_outside_repository_working_directory(tmp_path):
    code = r'''
import json, platform, runpy, sys, types, subprocess
from pathlib import Path
# 隔离解释器不继承 x64_host fixture，宿主探测也不属于构建行为。
platform.machine = lambda: "x86_64"
# -I 不继承测试运行器临时安装的原生模块，此处只验证路径与调用顺序。
sys.modules["core.native_backend"] = types.SimpleNamespace(check_backend=lambda: "rust")
hooks = types.ModuleType("PyInstaller.utils.hooks")
hooks.collect_submodules = lambda package: [package + ".included"]
sys.modules["PyInstaller.utils.hooks"] = hooks
expected_preparations = [
    [sys.executable, str(Path(sys.argv[2]) / "scripts" / script)]
    for script in ("prepare_runtime_tools.py", "build_scrcpy_adb_bridge.py")
]
if sys.platform == "win32":
    expected_preparations.append([
        sys.executable, str(Path(sys.argv[2]) / "scripts/build_installer_update_handoff.py"),
    ])
preparation_calls = []
def prepare(command, **kwargs):
    assert command in expected_preparations, command
    assert kwargs == {"check": True}, kwargs
    preparation_calls.append(command)
    return subprocess.CompletedProcess(command, 0)
subprocess.run = prepare
captured = {}
def analysis(*args, **kwargs):
    captured.update(kwargs)
    return types.SimpleNamespace(
        pure=(), zipped_data=(), scripts=(), binaries=(), zipfiles=(), datas=(),
    )
runpy.run_path(sys.argv[1], init_globals={
    "SPECPATH": sys.argv[2], "Analysis": analysis,
    "PYZ": lambda *a, **k: None, "EXE": lambda *a, **k: None, "COLLECT": lambda *a, **k: None,
})
assert preparation_calls == expected_preparations, preparation_calls
print(json.dumps(captured["hiddenimports"]))
'''
    result = subprocess.run(
        [sys.executable, "-I", "-c", code, str(ROOT / "ADBLab.spec"), str(ROOT)],
        cwd=tmp_path, capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == ["mobileperf.included", "qfluentwidgets.included"]


@pytest.mark.parametrize("platform", ["win32", "darwin", "linux"])
@pytest.mark.parametrize("failed_stage,code", [
    (None, 0), ("tools", 5), ("helper", 7), ("handoff", 8), ("app", 9),
    ("privacy", 10), ("sign", 11),
])
def test_build_cli_stops_on_helper_failure_and_preserves_build_exit_code(
    monkeypatch, failed_stage, code, platform,
):
    from scripts import build_app

    calls = []
    stages = ["tools", "helper", *(["handoff"] if platform == "win32" else []), "app"]

    if platform == "darwin":
        stages.extend(("privacy", "sign"))

    def run(command, **kwargs):
        calls.append((command, kwargs))
        stage = stages[len(calls) - 1]
        return SimpleNamespace(returncode=code if stage == failed_stage else 0)

    monkeypatch.setattr(build_app.subprocess, "run", run)
    monkeypatch.setattr(build_app.sys, "platform", platform)
    mode = "--onedir" if platform == "darwin" else "--onefile"
    result = build_app.main(["--name", "example", mode, "--windowed", "--icon", "icon.ico"])
    assert result == (code if failed_stage in stages else 0)
    expected_calls = stages.index(failed_stage) + 1 if failed_stage in stages else len(stages)
    assert len(calls) == expected_calls
    assert Path(calls[0][0][-1]).name == "prepare_runtime_tools.py"
    if len(calls) > 1:
        assert Path(calls[1][0][-1]).name == "build_scrcpy_adb_bridge.py"
    if platform == "win32" and len(calls) > 2:
        assert Path(calls[2][0][-1]).name == "build_installer_update_handoff.py"
    if len(calls) > stages.index("app"):
        command, kwargs = calls[stages.index("app")]
        assert command[:3] == [sys.executable, "-m", "PyInstaller"]
        assert mode in command and "--windowed" in command
        assert command[-1] == str(ROOT / "main.py")
        assert kwargs["cwd"] == ROOT
    if platform == "darwin" and len(calls) == len(stages):
        assert calls[-2][0][0:3] == ["/usr/bin/plutil", "-replace", "NSCameraUsageDescription"]
        assert Path(calls[-2][0][-1]) == ROOT / "dist/example.app/Contents/Info.plist"
        assert calls[-1][0] == ["/usr/bin/codesign", "--force", "--sign", "-",
                               str(ROOT / "dist/example.app")]


def test_build_dry_run_does_not_import_qt_or_invoke_packager(tmp_path):
    code = r'''
import importlib.abc, platform, runpy, subprocess, sys
# 固定与父进程 fixture 相同的宿主，避免 Windows 版本查询误入构建禁区。
platform.machine = lambda: "x86_64"
class BlockBuildImports(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split(".")[0] in {"PySide6", "PyInstaller", "_adblab_native"}:
            raise AssertionError("dry-run imported " + fullname)
sys.meta_path.insert(0, BlockBuildImports())
def no_subprocess(*args, **kwargs):
    raise AssertionError("dry-run attempted to build")
subprocess.run = no_subprocess
subprocess.Popen = no_subprocess
sys.argv = [sys.argv[1], "--dry-run", "--name", "dry run"]
runpy.run_path(sys.argv[0], run_name="__main__")
'''
    result = subprocess.run(
        [sys.executable, "-I", "-c", code, str(ROOT / "scripts/build_app.py")],
        cwd=tmp_path, capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stderr
    commands = json.loads(result.stdout)
    assert len(commands) == {"win32": 4, "darwin": 5}.get(sys.platform, 3)
    if sys.platform == "win32":
        assert Path(commands[2][-1]).name == "build_installer_update_handoff.py"
    packager = commands[-3] if sys.platform == "darwin" else commands[-1]
    assert packager[:3] == [sys.executable, "-m", "PyInstaller"]
    assert packager[packager.index("--name") + 1] == "dry run"
    assert not (tmp_path / "build").exists()


def test_cli_makespec_does_not_overwrite_controlled_spec_and_keeps_sources_resolvable(
    monkeypatch, tmp_path,
):
    from PyInstaller.__main__ import generate_parser
    from PyInstaller.building import makespec

    from scripts import build_app

    monkeypatch.setattr(build_app, "ROOT", tmp_path)
    # PyInstaller 在导入时缓存 cwd，必须显式隔离其默认目录，避免失败回归污染源码。
    monkeypatch.setattr(makespec, "DEFAULT_SPECPATH", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    original_spec = (ROOT / "ADBLab.spec").read_bytes()
    controlled = tmp_path / "ADBLab.spec"
    controlled.write_text("# controlled spec\n", encoding="utf-8")
    command = build_app.build_command(name="ADBLab", icon="icon.ico")
    arguments = vars(generate_parser().parse_args(command[3:]))
    filenames = arguments.pop("filenames")
    generated = Path(makespec.main(filenames, **arguments))

    assert controlled.read_text(encoding="utf-8") == "# controlled spec\n"
    assert (ROOT / "ADBLab.spec").read_bytes() == original_spec
    assert generated == tmp_path / "build/app-spec/ADBLab.spec"
    tree = ast.parse(generated.read_text(encoding="utf-8"))
    analysis = next(
        node.value for node in tree.body if isinstance(node, ast.Assign)
        and isinstance(node.value, ast.Call) and isinstance(node.value.func, ast.Name)
        and node.value.func.id == "Analysis"
    )
    datas = ast.literal_eval(next(
        option.value for option in analysis.keywords if option.arg == "datas"
    ))
    assert datas
    assert all(Path(source).is_absolute() for source, _destination in datas)
    entry = Path(ast.literal_eval(analysis.args[0])[0])
    assert entry.resolve() == tmp_path / "main.py"
    assert Path(command[command.index("--icon") + 1]) == tmp_path / "icon.ico"
