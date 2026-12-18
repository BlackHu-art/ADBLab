import ast
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
import yaml

WORKFLOW_DIR = Path(".github/workflows")
BUILD_WORKFLOW = WORKFLOW_DIR / "Build-exe.yaml"
RETENTION_WORKFLOW = WORKFLOW_DIR / "Auto-Clean.yaml"
PYINSTALLER_SPEC = Path("ADBLab.spec")
ICON_DIR = Path("resources/icons")
FIRST_PARTY_PYTHON_PATHS = (
    Path("controllers"),
    Path("core"),
    Path("gui"),
    Path("models"),
    Path("services"),
    Path("utils"),
)
RUNTIME_RESOURCE_DATA = (
    ("services/remote/ios_native/hid_worker.py", "services/remote/ios_native"),
    ("resources/icons", "resources/icons"),
    ("resources/images/gallery_header.png", "resources/images"),
    ("resources/images/LICENSE.gallery.txt", "licenses/gallery"),
    ("resources/licenses/LICENSE.segno.txt", "licenses/segno"),
    ("resources/app_settings.json", "resources"),
    ("resources/connected_devices.yaml", "resources"),
    ("resources/chkbugreport-0.5-215.jar", "resources"),
    ("resources/app-icon-helper.jar", "resources"),
    ("resources/app-icon.png", "resources"),
    ("resources/app-icons", "resources/app-icons"),
    ("resources/ZFB.jpg", "resources"),
    ("THIRD_PARTY_NOTICES.md", "licenses"),
    ("mobileperf/LICENSE", "licenses/mobileperf"),
    ("mobileperf/extlib/xlsxwriter/LICENSE.txt", "licenses/xlsxwriter"),
)

PINNED_ACTIONS = {
    "actions/checkout": ("fbc6f3992d24b796d5a048ff273f7fcc4a7b6c09", "v5"),
    "actions/setup-python": ("ece7cb06caefa5fff74198d8649806c4678c61a1", "v6"),
    "actions/cache": ("caa296126883cff596d87d8935842f9db880ef25", "v5"),
    "actions/upload-artifact": ("330a01c490aca151604b8cf639adc76d48f6c5d4", "v5"),
    "actions/download-artifact": ("634f93cb2916e3fdff6788551b99b062d0335ce0", "v5"),
}


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _declared_svg_names() -> set[str]:
    """提取一方生产源码声明的 SVG 资源名及图标别名。"""

    paths = [Path("main.py")]
    for root in FIRST_PARTY_PYTHON_PATHS:
        paths.extend(root.rglob("*.py"))

    names: set[str] = set()
    for path in paths:
        tree = ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and node.value.endswith(".svg")
            ):
                names.add(Path(node.value).name)
    return names


def _missing_svg_references(declared: set[str], icon_directory: Path) -> set[str]:
    """语义别名交给实际注册表解析，仓库资源仍按目录记录的精确大小写校验。"""
    from gui.styles.icon_loader import ResourceIcon, get_fluent_icon

    available = {path.name for path in icon_directory.iterdir() if path.is_file()}
    missing = set()
    for name in declared:
        try:
            icon = get_fluent_icon(name)
        except KeyError:
            if name not in available:
                missing.add(name)
            continue
        if isinstance(icon, ResourceIcon):
            resource = Path(icon.path())
            if (resource.parent.resolve() != icon_directory.resolve()
                    or resource.name not in available):
                missing.add(f"{name} -> {resource.name}")
    return missing


def _workflow_mapping(node, location):
    """保留标量的源码位置，并拒绝会掩盖引用的重复键。"""
    assert isinstance(node, yaml.MappingNode), f"Expected mapping: {location}"
    result = {}
    for key, value in node.value:
        assert isinstance(key, yaml.ScalarNode), f"Expected scalar key: {location}"
        assert key.value not in result, f"Duplicate key {key.value}: {location}"
        result[key.value] = value
    return result


def _workflow_action_references(path):
    """按工作流结构枚举 job/step uses，不依赖注释、缩进或 flow/block 写法。"""
    source = _read(path)
    workflow = _workflow_mapping(yaml.compose(source), str(path))
    jobs = _workflow_mapping(workflow.get("jobs"), f"{path}:jobs")
    references = []
    for name, node in jobs.items():
        location = f"{path}:jobs.{name}"
        job = _workflow_mapping(node, location)
        if "uses" in job:
            references.append(("reusable workflow", location, job["uses"], source))
        if "steps" in job:
            assert isinstance(job["steps"], yaml.SequenceNode), f"Expected steps: {location}"
            for index, step_node in enumerate(job["steps"].value):
                step_location = f"{location}.steps[{index}]"
                step = _workflow_mapping(step_node, step_location)
                if "uses" in step:
                    references.append(("action", step_location, step["uses"], source))
    return references


def test_all_actions_are_pinned_to_verified_commit_shas():
    references = []
    for path in sorted(WORKFLOW_DIR.iterdir()):
        if path.is_file() and path.suffix in {".yaml", ".yml"}:
            references.extend(_workflow_action_references(path))

    assert references, "Expected at least one GitHub Action reference"
    for kind, location, node, source in references:
        assert isinstance(node, yaml.ScalarNode) and node.tag == "tag:yaml.org,2002:str", (
            f"Expected string uses: {location}"
        )
        reference = node.value
        assert kind != "reusable workflow", f"Unsupported reusable workflow: {location}"
        assert not reference.startswith("./"), f"Unsupported local action: {location}"
        assert not reference.startswith("docker://"), f"Unsupported container action: {location}"
        assert "/.github/workflows/" not in reference, (
            f"Unsupported reusable workflow in steps: {location}"
        )
        action, separator, ref = reference.partition("@")
        assert action in PINNED_ACTIONS, f"Unreviewed action: {action} ({location})"
        expected_sha, expected_version = PINNED_ACTIONS[action]
        assert separator and re.fullmatch(r"[0-9a-f]{40}", ref), (
            f"Expected full commit SHA: {reference} ({location})"
        )
        assert ref == expected_sha, f"Unverified commit: {reference} ({location})"
        # 注释不是引用存在的前提；若保留版本注释，仍校验其与审核记录一致。
        lines = source.splitlines()
        tail = lines[node.end_mark.line][node.end_mark.column:] if (
            node.end_mark.line < len(lines)
        ) else ""
        version_comment = re.fullmatch(r"\s*#\s*(v\d+)\s*", tail)
        if version_comment:
            assert version_comment.group(1) == expected_version, location


@pytest.mark.parametrize("extension", [".yaml", ".yml"])
@pytest.mark.parametrize("reference", [
    "actions/setup-python@main",
    "actions/setup-python@" + "a" * 40,
    "unknown/action@" + "a" * 40,
    "./local-action",
    "docker://alpine:latest",
    "owner/repo/.github/workflows/shared.yml@" + "a" * 40,
])
@pytest.mark.parametrize("style", ["named", "list", "flow", "job"])
def test_action_pin_gate_rejects_every_unreviewed_reference(
    monkeypatch, tmp_path, extension, reference, style,
):
    """混合有效引用不能掩盖另一文件或语法中的未审核引用。"""
    sha, version = PINNED_ACTIONS["actions/checkout"]
    (tmp_path / "valid.yaml").write_text(
        f"jobs:\n  valid:\n    steps:\n      - name: checkout\n"
        f"        uses: actions/checkout@{sha} # {version}\n", encoding="utf-8",
    )
    declarations = {
        "named": f"    steps:\n      - name: unchecked\n        uses: {reference}\n",
        "list": f"    steps:\n      - uses: {reference}\n",
        "flow": f"    steps: [{{uses: '{reference}'}}]\n",
        "job": f"    uses: {reference}\n",
    }
    (tmp_path / f"unchecked{extension}").write_text(
        "jobs:\n  unchecked:\n" + declarations[style], encoding="utf-8",
    )
    monkeypatch.setattr(sys.modules[__name__], "WORKFLOW_DIR", tmp_path)

    with pytest.raises(AssertionError):
        test_all_actions_are_pinned_to_verified_commit_shas()


@pytest.mark.parametrize("extension", [".yaml", ".yml"])
def test_action_pin_gate_accepts_verified_refs_without_comments(monkeypatch, tmp_path, extension):
    sha = PINNED_ACTIONS["actions/checkout"][0]
    (tmp_path / f"verified{extension}").write_text(
        f"jobs:\n  verified:\n    steps:\n      - uses: actions/checkout@{sha}\n"
        f"      - {{uses: 'actions/checkout@{sha}'}}\n", encoding="utf-8",
    )
    monkeypatch.setattr(sys.modules[__name__], "WORKFLOW_DIR", tmp_path)

    test_all_actions_are_pinned_to_verified_commit_shas()


@pytest.mark.parametrize("steps,reason", [
    ("      - uses: null\n", "Expected string uses"),
    ("      - uses: 123\n", "Expected string uses"),
    ("      - uses: actions/checkout\n", "Expected full commit SHA"),
    ("      - uses: actions/checkout@v5\n", "Expected full commit SHA"),
    ("      - uses: unknown/action@main\n        uses: actions/checkout@main\n", "Duplicate key"),
    ("      - run: echo no-actions\n", "Expected at least one"),
])
def test_action_pin_gate_rejects_malformed_or_absent_refs(monkeypatch, tmp_path, steps, reason):
    (tmp_path / "invalid.yml").write_text(
        "jobs:\n  invalid:\n    steps:\n" + steps, encoding="utf-8",
    )
    monkeypatch.setattr(sys.modules[__name__], "WORKFLOW_DIR", tmp_path)

    with pytest.raises(AssertionError, match=reason):
        test_all_actions_are_pinned_to_verified_commit_shas()


def test_action_pin_gate_preserves_version_comment_validation(monkeypatch, tmp_path):
    sha = PINNED_ACTIONS["actions/checkout"][0]
    (tmp_path / "wrong-version.yaml").write_text(
        f"jobs:\n  wrong:\n    steps:\n      - uses: actions/checkout@{sha} # v99\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(sys.modules[__name__], "WORKFLOW_DIR", tmp_path)

    with pytest.raises(AssertionError, match="jobs.wrong.steps"):
        test_all_actions_are_pinned_to_verified_commit_shas()


def test_build_uses_read_only_default_permissions_and_scoped_release_write():
    workflow = _read(BUILD_WORKFLOW)

    assert "\npermissions:\n  contents: read\n" in workflow
    assert "  release:\n" in workflow
    assert "    permissions:\n      contents: write\n" in workflow
    assert "write-all" not in workflow
    assert "actions: write" not in workflow


def test_build_workflow_forces_utf8_for_all_python_processes():
    """Windows runner 的 Python 输出不能回退到系统代码页。"""

    workflow = yaml.safe_load(_read(BUILD_WORKFLOW))

    assert workflow["env"]["PYTHONUTF8"] == "1"
    assert workflow["env"]["PYTHONIOENCODING"] == "utf-8"


def test_windows_test_failure_blocks_build_and_release(tmp_path):
    """运行工作流的测试步骤，失败必须传回构建作业并阻断依赖该作业的发布。"""
    workflow = yaml.safe_load(_read(BUILD_WORKFLOW))
    build = workflow["jobs"]["build"]
    steps = build["steps"]
    test_steps = [(index, step) for index, step in enumerate(steps)
                  if "python -m pytest" in step.get("run", "")]
    assert len(test_steps) == 1
    index, step = test_steps[0]
    assert step.get("if") == "runner.os == 'Windows'"
    assert step.get("env", {}).get("QT_QPA_PLATFORM") == "offscreen"
    assert not step.get("continue-on-error", False)
    assert not build.get("continue-on-error", False)
    assert step["shell"] == "bash"
    assert index < next(index for index, item in enumerate(steps)
                        if "python scripts/build_app.py" in item.get("run", ""))
    release = workflow["jobs"]["release"]
    assert "build" in release["needs"]
    assert "needs.build.result == 'success'" in release["if"]
    bash = shutil.which("bash")
    assert bash, "The workflow contract requires a bash interpreter"
    # 只替换测试进程，执行工作流原始脚本，检查没有吞掉其非零退出码。
    result = subprocess.run(
        [bash, "--noprofile", "--norc", "-e", "-o", "pipefail", "-c",
         'python() { printf "%s\\n" "$@"; return 7; }\n' + step["run"]],
        cwd=tmp_path, text=True, capture_output=True, check=False,
    )
    assert result.returncode == 7
    assert result.stdout.splitlines() == ["-m", "pytest", "-q", "-m", "not ui"]


def test_manual_build_defaults_to_build_only_and_main_push_still_triggers():
    """手动重建同版本默认不发布，main 推送继续进入自动构建发布流程。"""
    workflow = yaml.safe_load(_read(BUILD_WORKFLOW))
    events = workflow.get("on", workflow.get(True))
    manual = events["workflow_dispatch"]
    assert isinstance(manual, dict), "Manual builds need an explicit publish input"
    publish = manual["inputs"]["publish"]
    assert publish["type"] == "boolean"
    assert publish["default"] is False
    assert events["push"]["branches"] == ["main", "codex/installer-acceptance-*"]


@pytest.mark.parametrize("event,ref,requested,expected", [
    ("workflow_dispatch", "refs/heads/main", "false", "false"),
    ("workflow_dispatch", "refs/heads/dev", "false", "false"),
    ("workflow_dispatch", "refs/heads/dev", "", "false"),
    ("workflow_dispatch", "refs/heads/main", "true", "true"),
    ("workflow_dispatch", "refs/heads/dev", "true", None),
    ("workflow_dispatch", "refs/tags/v3.2.18", "true", None),
    ("push", "refs/heads/main", "", "true"),
    ("push", "refs/heads/main", "false", "true"),
    ("push", "refs/heads/codex/installer-acceptance-20261024", "", "false"),
    ("push", "refs/heads/codex/installer-acceptance-20261024", "true", "false"),
])
def test_version_job_computes_publish_mode_and_rejects_non_main(
    monkeypatch, tmp_path, event, ref, requested, expected,
):
    """实际执行模式选择代码，非 main 发布必须失败，不能静默降级为构建。"""
    job = yaml.safe_load(_read(BUILD_WORKFLOW))["jobs"]["version"]
    assert job["outputs"].get("publish") == "${{ steps.version.outputs.publish }}"
    step = next(step for step in job["steps"] if step.get("id") == "version")
    assert "if" not in step
    assert step["env"]["REQUESTED_PUBLISH"] == "${{ inputs.publish }}"
    output = tmp_path / "github_output"
    monkeypatch.setenv("GITHUB_EVENT_NAME", event)
    monkeypatch.setenv("GITHUB_REF", ref)
    monkeypatch.setenv("REQUESTED_PUBLISH", requested)
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    if expected == "true":
        from utils.app_metadata import APP_RELEASE_TAG

        notes = tmp_path / ".github" / "release-notes" / f"{APP_RELEASE_TAG}.md"
        notes.parent.mkdir(parents=True)
        notes.write_text(
            f"# ADBLab {APP_RELEASE_TAG}\n\n有效发布说明。\n",
            encoding="utf-8",
        )
        monkeypatch.chdir(tmp_path)
    code = step["run"].split("<<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]
    if expected is None:
        with pytest.raises(SystemExit) as failure:
            exec(code, {})
        assert failure.value.code not in (None, 0)
        assert "main" in str(failure.value)
        assert not output.exists() or "publish=true" not in _read(output)
    else:
        exec(code, {})
        outputs = dict(line.split("=", 1) for line in _read(output).splitlines())
        assert outputs["publish"] == expected
        assert outputs["version"].startswith("v")


@pytest.mark.parametrize(
    ("event", "ref", "requested", "note_kind", "allowed"),
    [
        ("workflow_dispatch", "refs/heads/main", "false", "missing", True),
        ("push", "refs/heads/main", "", "missing", False),
        ("push", "refs/heads/main", "", "invalid-utf8", False),
        ("push", "refs/heads/main", "", "blank", False),
        ("push", "refs/heads/main", "", "wrong-title", False),
        ("push", "refs/heads/main", "", "title-only", False),
        ("push", "refs/heads/main", "", "valid", True),
    ],
    ids=[
        "build-only-without-notes", "publish-missing", "publish-invalid-utf8",
        "publish-blank", "publish-wrong-title", "publish-title-only", "publish-chinese",
    ],
)
def test_version_job_requires_nonempty_release_notes_only_for_publishing(
    monkeypatch, tmp_path, event, ref, requested, note_kind, allowed,
):
    """发布前校验版本标题和正文；普通构建不读取或要求该文件。"""

    from utils.app_metadata import APP_RELEASE_TAG

    job = yaml.safe_load(_read(BUILD_WORKFLOW))["jobs"]["version"]
    step = next(step for step in job["steps"] if step.get("id") == "version")
    output = tmp_path / "github_output"
    note_text = {
        "blank": "   \n",
        "wrong-title": "# ADBLab v0.0.0\n\n旧版本说明。\n",
        "title-only": f"# ADBLab {APP_RELEASE_TAG}\n",
        "valid": f"# ADBLab {APP_RELEASE_TAG}\n\n修复发布说明。\n",
    }.get(note_kind)
    note_path = tmp_path / ".github" / "release-notes" / f"{APP_RELEASE_TAG}.md"
    if note_text is not None:
        note_path.parent.mkdir(parents=True)
        note_path.write_text(note_text, encoding="utf-8")
    elif note_kind == "invalid-utf8":
        note_path.parent.mkdir(parents=True)
        note_path.write_bytes(b"\xff\xfe")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GITHUB_EVENT_NAME", event)
    monkeypatch.setenv("GITHUB_REF", ref)
    monkeypatch.setenv("REQUESTED_PUBLISH", requested)
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    code = step["run"].split("<<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]

    if allowed:
        exec(code, {})
        outputs = dict(line.split("=", 1) for line in _read(output).splitlines())
        assert outputs["publish"] == ("true" if event == "push" else "false")
    else:
        with pytest.raises(SystemExit) as failure:
            exec(code, {})
        assert "release notes" in str(failure.value).lower()


def test_duplicate_version_guard_applies_only_to_publishing():
    """已发布版本仍可重新构建，发布模式则在构建前拒绝重复 tag。"""
    workflow = yaml.safe_load(_read(BUILD_WORKFLOW))
    steps = workflow["jobs"]["version"]["steps"]
    version_index = next(index for index, step in enumerate(steps)
                         if step.get("id") == "version")
    guards = [(index, step) for index, step in enumerate(steps)
              if "git ls-remote" in step.get("run", "")]
    assert len(guards) == 1
    index, guard = guards[0]
    assert version_index < index
    assert guard.get("if") == "steps.version.outputs.publish == 'true'"
    assert workflow["jobs"]["build"]["needs"] == "version"


def test_release_requires_publish_mode_and_successful_builds():
    """下载、创建发布和保留期清理仅在明确发布且四平台构建成功后执行。"""
    release = yaml.safe_load(_read(BUILD_WORKFLOW))["jobs"]["release"]
    assert set(release["needs"]) == {"version", "build"}
    assert release["if"] == (
        "needs.version.outputs.publish == 'true' && needs.build.result == 'success'"
    )
    download = next(step for step in release["steps"]
                    if step.get("uses", "").startswith("actions/download-artifact@"))
    assert download.get("continue-on-error", False) is False
    assert download["with"]["path"] == "release_artifacts"


def test_build_uploads_only_the_exact_artifacts_for_each_platform():
    """上传路径不能包含同目录中残留的主程序、app、内部工具或额外档案。"""
    job = yaml.safe_load(_read(BUILD_WORKFLOW))["jobs"]["build"]
    uploads = [step for step in job["steps"]
               if step.get("uses", "").startswith("actions/upload-artifact@")]
    assert len(uploads) == 2
    for upload in uploads:
        assert upload["with"]["name"] == "${{ matrix.artifact }}"
        assert upload["with"]["if-no-files-found"] == "error"
        assert "*" not in upload["with"]["path"] and "?" not in upload["with"]["path"]
    by_condition = {step["if"]: step["with"]["path"] for step in uploads}
    assert set(by_condition) == {"runner.os == 'Windows'", "runner.os != 'Windows'"}
    expected = {
        "ADBLab-win-x64": ["dist/ADBLab-win-x64-v9.8.7.zip",
                           "dist/ADBLab-win-x64-v9.8.7-setup.exe"],
        "ADBLab-macos-x64": ["dist/ADBLab-macos-x64-v9.8.7.zip"],
        "ADBLab-macos-arm64": ["dist/ADBLab-macos-arm64-v9.8.7.zip"],
        "ADBLab-linux-x64": ["dist/ADBLab-linux-x64-v9.8.7.tar.gz"],
    }
    for row in job["strategy"]["matrix"]["include"]:
        condition = "runner.os == 'Windows'" if row["artifact"] == "ADBLab-win-x64" else (
            "runner.os != 'Windows'"
        )
        template = by_condition[condition]
        resolved = template.replace("${{ needs.version.outputs.version }}", "v9.8.7")
        for key, value in row.items():
            resolved = resolved.replace("${{ matrix." + key + " }}", value)
        assert resolved.splitlines() == expected[row["artifact"]]


def test_windows_installer_handoff_verification_runs_after_build_before_publication():
    """交接验收仅使用 Windows 临时夹具，失败必须阻断后续包验收与上传。"""
    steps = yaml.safe_load(_read(BUILD_WORKFLOW))["jobs"]["build"]["steps"]
    index, step = next((i, item) for i, item in enumerate(steps)
                       if item.get("name") == "Verify installer update handoff")
    assert step["if"] == "runner.os == 'Windows'"
    assert step["shell"] == "bash"
    assert not step.get("continue-on-error", False)
    assert shlex.split(step["run"].replace("\\\n", " ")) == [
        "python", "scripts/check_installer_update_handoff.py",
        "--helper", "build/runtime-helpers/adblab-update-handoff/adblab-update-handoff.exe",
        "--workspace", "$RUNNER_TEMP/adblab-update-handoff",
    ]
    build = next(i for i, item in enumerate(steps)
                 if item.get("name") == "Build with PyInstaller")
    frozen = next(i for i, item in enumerate(steps)
                  if item.get("name") == "Smoke test Windows package")
    upload = min(i for i, item in enumerate(steps)
                 if item.get("uses", "").startswith("actions/upload-artifact@"))
    assert build < index < frozen < upload
    assert "publish" not in step["run"]


def test_windows_installer_build_and_smoke_gate_precede_zip_and_upload(tmp_path):
    """安装构建和真实验收的非零退出必须阻断随后的 ZIP 与上传。"""
    steps = yaml.safe_load(_read(BUILD_WORKFLOW))["jobs"]["build"]["steps"]
    commands = [step.get("run", "") for step in steps]
    frozen = next(i for i, command in enumerate(commands)
                  if 'frozen --executable "dist/$name/$name.exe"' in command)
    archive = next(i for i, command in enumerate(commands) if "Compress-Archive" in command)
    indices = []
    expected = (
        ("prepare_inno_setup.py", ["--destination", "$RUNNER_TEMP/inno-6.7.3"]),
        ("build_windows_installer.py", ["--source-dir", "dist/$name", "--entry-name", "$name.exe",
                                        "--output-dir", "dist", "--iscc",
                                        "$RUNNER_TEMP/inno-6.7.3/ISCC.exe"]),
        ("check_windows_installer.py", ["--installer", "dist/$name-setup.exe", "--version",
                                        "${{ needs.version.outputs.version }}", "--workspace",
                                        "$RUNNER_TEMP/adblab-installer-smoke", "--iscc",
                                        "$RUNNER_TEMP/inno-6.7.3/ISCC.exe", "--disposable"]),
    )
    bash = shutil.which("bash")
    assert bash
    for script, arguments in expected:
        index, step = next((i, step) for i, step in enumerate(steps)
                           if f"scripts/{script}" in step.get("run", ""))
        indices.append(index)
        assert step["if"] == "runner.os == 'Windows'"
        assert step["shell"] == "bash"
        assert not step.get("continue-on-error", False)
        assert "set -euo pipefail" in step["run"]
        line = next(line for line in step["run"].replace("\\\n", " ").splitlines()
                    if f"scripts/{script}" in line)
        assert shlex.split(line) == ["python", f"scripts/{script}", *arguments]
        # 替换 GitHub 表达式后执行原 shell 逻辑，失败不能被后续命令覆盖。
        command = re.sub(r"\$\{\{.*?\}\}", "fixture", step["run"])
        result = subprocess.run(
            [bash, "--noprofile", "--norc", "-e", "-o", "pipefail", "-c",
             'export RUNNER_TEMP="/tmp/fixture"\npython() { return 7; }\n' + command],
            cwd=tmp_path, text=True, capture_output=True, check=False,
        )
        assert result.returncode == 7, result.stderr
    assert frozen < indices[0] < indices[1] < indices[2] < archive
    assert archive < min(i for i, step in enumerate(steps)
                         if step.get("uses", "").startswith("actions/upload-artifact@"))


@pytest.mark.skipif(sys.platform != "win32", reason="原生 PowerShell 步骤只在 Windows 执行")
def test_standard_user_acceptance_blocks_archive_on_failure(tmp_path):
    """标准账户验收必须在归档前执行，PowerShell 子脚本失败不能继续上传。"""
    steps = yaml.safe_load(_read(BUILD_WORKFLOW))["jobs"]["build"]["steps"]
    index, step = next((i, item) for i, item in enumerate(steps)
                       if "run_windows_installer_standard_user.ps1" in item.get("run", ""))
    assert step["if"] == "runner.os == 'Windows'"
    assert step["shell"] == "pwsh"
    assert not step.get("continue-on-error", False)
    archive = next(i for i, item in enumerate(steps) if "Compress-Archive" in item.get("run", ""))
    assert index < archive
    script = tmp_path / "scripts/run_windows_installer_standard_user.ps1"
    script.parent.mkdir()
    script.write_text("exit 7\n", encoding="utf-8")
    command = re.sub(r"\$\{\{.*?\}\}", "fixture", step["run"])
    runner = tmp_path / "step.ps1"
    runner.write_text(command, encoding="utf-8")
    result = subprocess.run(
        [shutil.which("pwsh") or "powershell.exe", "-NoProfile", "-NonInteractive",
         "-File", str(runner)],
        cwd=tmp_path, capture_output=True, text=True, check=False,
        env=dict(os.environ, RUNNER_TEMP=str(tmp_path)),
    )
    assert result.returncode == 7, result.stderr


def _installer_diagnostics_step():
    steps = yaml.safe_load(_read(BUILD_WORKFLOW))["jobs"]["build"]["steps"]
    diagnostics = [step for step in steps if step.get("id") == "installer_diagnostics"]
    assert len(diagnostics) == 1, "Windows installer failures must expose their diagnostic logs"
    return diagnostics[0]


def _run_installer_diagnostics(tmp_path):
    code = _installer_diagnostics_step()["run"].split("<<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]
    return subprocess.run(
        [sys.executable, "-c", code], cwd=tmp_path, capture_output=True,
        text=True, encoding="utf-8", check=False,
        env={**os.environ, "RUNNER_TEMP": str(tmp_path / "runner-temp"), "PYTHONUTF8": "1"},
    )


def test_installer_diagnostics_only_run_after_windows_failure():
    """失败诊断不放宽原步骤门禁，也不增加发布集合中的 artifact。"""
    step = _installer_diagnostics_step()
    assert step["if"] == "failure() && runner.os == 'Windows'"
    assert step["shell"] == "bash"
    build = yaml.safe_load(_read(BUILD_WORKFLOW))["jobs"]["build"]
    assert not build.get("continue-on-error", False)
    assert all(not item.get("continue-on-error", False) for item in build["steps"])
    assert len([item for item in build["steps"]
                if item.get("uses", "").startswith("actions/upload-artifact@")]) == 2


def test_installer_diagnostics_print_only_owned_log_tails_without_writes(tmp_path):
    """实际执行工作流 Python，编译与安装错误必须进入 stdout，其他文件不得泄露。"""
    contents = {
        "build/windows-installer/compiler.log": b"compiler failed: exit 7\n",
        "runner-temp/inno-prepare.log": "准备失败：签名校验\n".encode("utf-16"),
        "runner-temp/adblab-installer-smoke/upgrade-fixture/compile-1.0.0.log": (
            "\n".join(f"fixture line {i:03}" for i in range(100))
            + "\nFAIL upgrade fixture: expected ready\n"
        ).encode(),
        "runner-temp/adblab-installer-smoke/product-smoke/first-install.log": (
            b"installation failed: exit 1\ninvalid byte: \xff\n"
        ),
        "runner-temp/adblab-installer-standard/bootstrap.log": (
            b"standard user failed: no fallback\n"
        ),
        "build/windows-installer/unrelated.log": b"PRIVATE unrelated build log\n",
        "runner-temp/unrelated.log": b"PRIVATE unrelated runner log\n",
        "runner-temp/adblab-installer-smoke/product-smoke/user-data.txt": b"PRIVATE user data\n",
        "dist/setup.exe": b"PRIVATE binary\n",
    }
    for name, data in contents.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    result = _run_installer_diagnostics(tmp_path)
    assert result.returncode == 0, result.stderr
    assert "compiler failed: exit 7" in result.stdout
    assert "准备失败：签名校验" in result.stdout
    assert "FAIL upgrade fixture: expected ready" in result.stdout
    assert "installation failed: exit 1" in result.stdout
    assert "standard user failed: no fallback" in result.stdout
    assert "fixture line 020" not in result.stdout
    assert "fixture line 021" in result.stdout
    assert "truncated" in result.stdout.lower()
    assert "PRIVATE" not in result.stdout
    assert {path.relative_to(tmp_path).as_posix(): path.read_bytes()
            for path in tmp_path.rglob("*") if path.is_file()} == contents


def test_installer_diagnostics_bound_file_count_and_single_line_bytes(tmp_path):
    """异常长行与过多日志都须截断，仍保留最后的失败原因。"""
    directory = tmp_path / "runner-temp/adblab-installer-smoke/fixture"
    directory.mkdir(parents=True)
    for index in range(41):
        data = f"failure detail {index:02}\n".encode()
        if index == 40:
            data = b"A" * 100_000 + b"\n" + data
        path = directory / f"{index:02}.log"
        path.write_bytes(data)
        os.utime(path, (1_700_000_000 + index, 1_700_000_000 + index))
    result = _run_installer_diagnostics(tmp_path)
    assert result.returncode == 0, result.stderr
    assert "failure detail 01" in result.stdout
    assert "failure detail 39" in result.stdout
    assert "failure detail 40" in result.stdout
    assert "failure detail 00" not in result.stdout
    assert result.stdout.lower().count("truncated") >= 2
    assert len(result.stdout) < 70_000


def test_installer_diagnostics_missing_logs_do_not_create_directories(tmp_path):
    result = _run_installer_diagnostics(tmp_path)
    assert result.returncode == 0, result.stderr
    assert "no installer diagnostic logs" in result.stdout.lower()
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("platform,executable,archive", [
    ("Windows", "dist/$name/$name.exe", "Compress-Archive"),
    ("macOS", "$executable", "ditto -c"),
    ("Linux", "dist/$name", "tar -C dist"),
])
def test_frozen_checks_use_waiting_validator_before_compression(platform, executable, archive):
    """三平台统一等待产物检查进程，超时或非零退出必须阻止压缩与上传。"""
    steps = yaml.safe_load(_read(BUILD_WORKFLOW))["jobs"]["build"]["steps"]
    checks = [(index, step) for index, step in enumerate(steps)
              if "scripts/check_build_artifacts.py frozen" in step.get("run", "")
              and step.get("if") == f"runner.os == '{platform}'"]
    assert len(checks) == 1, f"{platform} must use the bounded frozen artifact validator"
    index, step = checks[0]
    build_index = next(index for index, step in enumerate(steps)
                       if "scripts/build_app.py" in step.get("run", ""))
    archive_index = next(index for index, step in enumerate(steps)
                         if archive in step.get("run", ""))
    assert build_index < index < archive_index
    assert step["shell"] == "bash"
    assert "set -euo pipefail" in step["run"]
    command = next(shlex.split(line) for line in step["run"].splitlines()
                   if "scripts/check_build_artifacts.py frozen" in line)
    interpreter = "$(command -v python)" if platform == "macOS" else "python"
    assert command == [
        interpreter, "scripts/check_build_artifacts.py", "frozen", "--executable", executable,
        "--timeout", "60",
    ]
    assert "--self-check packaging" not in step["run"]


def test_release_validates_all_five_artifacts_before_creating_release():
    """下载成功仍须校验五产物，失败时不得创建 Release。"""
    steps = yaml.safe_load(_read(BUILD_WORKFLOW))["jobs"]["release"]["steps"]
    create = next(step for step in steps if "gh release create" in step.get("run", ""))
    command = create["run"]
    check = 'python3 scripts/check_build_artifacts.py release --directory release_artifacts '
    check += '--version "$TAG"'
    assert "set -euo pipefail" in command
    assert check in command
    assert command.index(check) < command.index("gh release create")


def test_release_uses_the_validated_versioned_notes_file():
    """创建 Release 必须附带 version job 校验过的同版本说明文件。"""

    steps = yaml.safe_load(_read(BUILD_WORKFLOW))["jobs"]["release"]["steps"]
    create = next(step for step in steps if "gh release create" in step.get("run", ""))
    command = create["run"]

    assert 'NOTES_FILE=".github/release-notes/$TAG.md"' in command
    assert 'if [ ! -s "$NOTES_FILE" ]; then' in command
    assert '--notes-file "$NOTES_FILE"' in command
    assert command.index('if [ ! -s "$NOTES_FILE" ]; then') < command.index("gh release create")


def test_linux_build_installs_egl_before_qt_self_check():
    """Linux 构建必须先补齐 Qt 导入所需的 EGL，且安装步骤只作用于 Linux。"""

    steps = yaml.safe_load(_read(BUILD_WORKFLOW))["jobs"]["build"]["steps"]
    egl_steps = [
        (index, step) for index, step in enumerate(steps)
        if "libegl1" in step.get("run", "")
    ]
    assert len(egl_steps) == 1, "Linux build is missing its EGL system dependency"
    install_index, install_step = egl_steps[0]
    assert install_step.get("if") == "runner.os == 'Linux'"
    assert install_step.get("shell") == "bash"
    commands = [
        shlex.split(line)
        for line in install_step["run"].replace("\\\n", " ").splitlines()
        if line.strip()
    ]
    assert ["sudo", "apt-get", "update"] in commands
    assert any(
        command[:3] == ["sudo", "apt-get", "install"]
        and "-y" in command and "libegl1" in command
        for command in commands
    )
    qt_import_index = next(
        index for index, step in enumerate(steps)
        if "python main.py --self-check packaging" in step.get("run", "")
    )
    assert install_index < qt_import_index


def test_build_matrix_uses_native_python_and_preserves_platform_package_modes():
    """产物名称与宿主、Python 架构必须一致，Windows/Linux 继续沿用既有打包模式。"""
    job = yaml.safe_load(_read(BUILD_WORKFLOW))["jobs"]["build"]
    rows = job["strategy"]["matrix"]["include"]
    expected = {
        "ADBLab-win-x64": ("windows-latest", "x64", "AMD64", "--onedir", "--windowed"),
        "ADBLab-macos-x64": ("macos-15-intel", "x64", "x86_64", "--onedir", "--windowed"),
        "ADBLab-macos-arm64": ("macos-15", "arm64", "arm64", "--onedir", "--windowed"),
        "ADBLab-linux-x64": ("ubuntu-latest", "x64", "x86_64", "--onefile", ""),
    }
    assert {row["artifact"] for row in rows} == set(expected)
    for row in rows:
        assert tuple(row.get(key) for key in (
            "os", "python_architecture", "machine", "package_mode", "windowed",
        )) == expected[row["artifact"]]
    setup = next(step for step in job["steps"]
                 if step.get("uses", "").startswith("actions/setup-python@"))
    assert setup["with"]["architecture"] == "${{ matrix.python_architecture }}"


@pytest.mark.parametrize("actual,expected", [
    ("x86_64", "x86_64"), ("arm64", "arm64"), ("AMD64", "AMD64"),
    ("arm64", "x86_64"), ("x86_64", "arm64"),
])
def test_build_checks_python_machine_before_installing_or_building(monkeypatch, actual, expected):
    """runner 或 Python 架构漂移必须在使用缓存和开始构建之前失败。"""
    steps = yaml.safe_load(_read(BUILD_WORKFLOW))["jobs"]["build"]["steps"]
    checks = [(index, step) for index, step in enumerate(steps)
              if "platform.machine()" in step.get("run", "")]
    assert len(checks) == 1, "Build must verify the selected Python architecture"
    index, step = checks[0]
    assert "if" not in step
    assert step["env"]["EXPECTED_MACHINE"] == "${{ matrix.machine }}"
    setup_index = next(index for index, step in enumerate(steps)
                       if step.get("uses", "").startswith("actions/setup-python@"))
    cache_index = next(index for index, step in enumerate(steps)
                       if step.get("uses", "").startswith("actions/cache@"))
    assert setup_index < index < cache_index
    code = step["run"].split("<<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]
    monkeypatch.setattr("platform.machine", lambda: actual)
    monkeypatch.setenv("EXPECTED_MACHINE", expected)
    if actual == expected:
        exec(code, {})
    else:
        with pytest.raises(SystemExit) as failure:
            exec(code, {})
        assert failure.value.code != 0


def test_pip_cache_restore_is_isolated_by_runner_architecture():
    """Apple Silicon 不得命中 Intel 缓存，包括宽松恢复前缀。"""
    steps = yaml.safe_load(_read(BUILD_WORKFLOW))["jobs"]["build"]["steps"]
    cache = next(step for step in steps if step.get("uses", "").startswith("actions/cache@"))
    assert "${{ runner.arch }}" in cache["with"]["key"]
    prefixes = cache["with"]["restore-keys"].splitlines()
    assert prefixes
    assert all("${{ runner.arch }}" in prefix for prefix in prefixes)


def test_macos_checks_helper_and_app_architecture_before_archiving():
    """helper 与最终主程序都须核对实际 Mach-O 架构，再运行冻结产物自检。"""
    steps = yaml.safe_load(_read(BUILD_WORKFLOW))["jobs"]["build"]["steps"]
    commands = [step.get("run", "") for step in steps]
    helper_build = next(index for index, command in enumerate(commands)
                        if command == "python scripts/build_scrcpy_adb_bridge.py")
    app_build = next(index for index, command in enumerate(commands)
                     if "python scripts/build_app.py" in command)
    archive = next(index for index, command in enumerate(commands) if "ditto -c" in command)
    checks = [(index, step) for index, step in enumerate(steps)
              if "lipo -archs" in step.get("run", "")]
    assert len(checks) == 2, "macOS helper and main executable both need architecture checks"
    (helper_index, helper), (app_index, app) = checks
    assert helper_build < helper_index < app_build < app_index < archive
    for _index, step in checks:
        assert step["if"] == "runner.os == 'macOS'"
        assert step["shell"] == "bash"
        assert "set -euo pipefail" in step["run"]
        assert 'file "$executable"' in step["run"]
        assert 'test "$(lipo -archs "$executable")" = "${{ matrix.machine }}"' in step["run"]
    assert "build/runtime-helpers/adblab-adb-bridge/adblab-adb-bridge" in helper["run"]
    assert 'name="${{ matrix.artifact }}-${{ needs.version.outputs.version }}"' in app["run"]
    assert 'dist/$name.app/Contents/MacOS/$name' in app["run"]
    assert ('scripts/check_build_artifacts.py frozen --executable "$executable" '
            '--timeout 60') in app["run"]
    assert ('python scripts/check_macos_package.py --app "dist/$name.app" '
            '--machine "${{ matrix.machine }}"') in app["run"]
    assert 'env -u ADB_PATH -u ADB -u SCRCPY_PATH PATH=/usr/bin:/bin:/usr/sbin:/sbin' in app["run"]
    archive_command = commands[archive]
    assert 'ditto -c -k --sequesterRsrc --keepParent "dist/$name.app"' in archive_command
    assert 'elif [ -f "dist/$name" ]' not in archive_command


@pytest.mark.parametrize("frozen", [False, True], ids=["source", "frozen"])
def test_linux_runs_bounded_xcb_gui_probe_before_archiving(frozen):
    """源码与产物各自启动真实 xcb 探针，系统依赖就绪且卡住时限时失败。"""
    steps = yaml.safe_load(_read(BUILD_WORKFLOW))["jobs"]["build"]["steps"]
    install_index, install = next((index, step) for index, step in enumerate(steps)
                                 if "apt-get install" in step.get("run", ""))
    assert install["if"] == "runner.os == 'Linux'"
    for package in (
        "libegl1", "libudev1", "libsm6", "libice6", "libx11-xcb1", "libxcb-cursor0",
        "libxcb-icccm4", "libxcb-image0", "libxcb-keysyms1", "libxcb-randr0", "libxcb-render0",
        "libxcb-render-util0", "libxcb-shape0", "libxcb-shm0", "libxcb-sync1",
        "libxcb-util1", "libxcb-xfixes0", "libxcb-xkb1", "libxkbcommon0",
        "libxkbcommon-x11-0", "xvfb", "xauth",
    ):
        assert package in shlex.split(install["run"].replace("\\\n", " "))
    dependency_index, dependencies = next(
        (index, step) for index, step in enumerate(steps)
        if step["name"] == "Verify Linux Qt plugin dependencies"
    )
    assert dependencies["if"] == "runner.os == 'Linux'"
    assert "QLibraryInfo" in dependencies["run"]
    assert 'ldd "$plugin"' in dependencies["run"]
    assert "not found" in dependencies["run"]
    assert "exit 1" in dependencies["run"]
    probes = [(index, step) for index, step in enumerate(steps)
              if "--self-check gui" in step.get("run", "")]
    assert len(probes) == 2, "Source and frozen Linux builds need separate GUI probes"
    index, probe = probes[int(frozen)]
    assert probe["if"] == "runner.os == 'Linux'"
    assert probe["env"]["QT_QPA_PLATFORM"] == "xcb"
    assert probe["env"]["QT_DEBUG_PLUGINS"] == "1"
    command = next(shlex.split(line) for line in probe["run"].splitlines()
                   if "--self-check gui" in line)
    executable = ["dist/$name"] if frozen else ["python", "main.py"]
    assert command == ["timeout", "15s", "xvfb-run", "-a", *executable, "--self-check", "gui"]
    build_index = next(index for index, step in enumerate(steps)
                       if "python scripts/build_app.py" in step.get("run", ""))
    archive_index = next(index for index, step in enumerate(steps)
                         if "tar -C dist" in step.get("run", ""))
    assert install_index < dependency_index < index < archive_index
    assert (index > build_index) is frozen
    assert "--self-check packaging" not in probe["run"]


def test_windows_build_collects_current_scrcpy_bundle(monkeypatch):
    """本地 spec 与 CI 必须收集同一个无版本号的 Windows 工具目录。"""
    from scripts.packaging_manifest import resource_datas

    monkeypatch.setattr("utils.tool_manifest.host_platform.machine", lambda: "x86_64")
    assert (
        "runtime-tools/windows-x86_64", "runtime-tools/windows-x86_64",
    ) in resource_datas("win32")
    for platform in ("win32", "darwin", "linux"):
        assert all("scrcpy-win64-v" not in source for source, _ in resource_datas(platform))


def test_packaging_uses_explicit_resource_allowlist_and_keeps_licenses(monkeypatch):
    """本地 spec 与 CI 不得重新整目录打包文档、截图或 MobilePerf 源码。"""
    from scripts.packaging_manifest import SUBMODULE_PACKAGES, resource_datas

    monkeypatch.setattr("utils.tool_manifest.host_platform.machine", lambda: "x86_64")
    common = {
        *RUNTIME_RESOURCE_DATA, ("icon.ico", "."), ("build/runtime-helpers", "runtime-helpers"),
    }
    for platform in ("win32", "darwin", "linux"):
        tools = {
            "win32": {
                ("runtime-tools/windows-x86_64", "runtime-tools/windows-x86_64"),
                ("runtime-tools/aapt2/windows-x86_64", "runtime-tools/aapt2/windows-x86_64"),
            },
            "linux": {
                ("runtime-tools/linux-x86_64", "runtime-tools/linux-x86_64"),
                ("runtime-tools/aapt2/linux-x86_64", "runtime-tools/aapt2/linux-x86_64"),
            },
            "darwin": {("runtime-tools/macos-x86_64", "runtime-tools/macos-x86_64")},
        }
        expected = common | tools[platform]
        assert set(resource_datas(platform)) == expected
        assert len(resource_datas(platform)) == len(expected)
    for source, _destination in RUNTIME_RESOURCE_DATA:
        assert Path(source).exists(), f"Missing packaging source: {source}"
    assert SUBMODULE_PACKAGES == ("mobileperf", "qfluentwidgets")


@pytest.mark.parametrize("missing", ["", "writer", "license"])
def test_pairing_packaging_checks_png_writer_and_license_without_adb(
    qt_application, tmp_path, monkeypatch, capsys, missing,
):
    """实际编码二维码并检查许可；外部工具探针隔离，绝不执行 ADB。"""
    import subprocess
    from types import SimpleNamespace

    import segno
    from PySide6.QtNetwork import QSslSocket
    from qfluentwidgets.components.widgets import acrylic_label

    import main

    monkeypatch.setattr(main, "user_data_root", lambda: tmp_path)
    monkeypatch.setenv("MOBILEPERF_LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setattr("utils.tool_check.check_bundled_tools", lambda: [])
    monkeypatch.setattr("utils.scrcpy_bridge.resolve_scrcpy_bridge", lambda: "synthetic-bridge")
    monkeypatch.setattr(
        "utils.installer_update_helper.resolve_installer_update_helper",
        lambda: "synthetic-installer-helper",
    )

    def helper_self_check(command, **kwargs):
        outputs = {
            "synthetic-bridge": b"scrcpy-adb-bridge: ready\n",
            "synthetic-installer-helper": b"installer-update-handoff: ready\n",
        }
        assert command[0] in outputs
        assert command == [command[0], "--self-check"]
        assert kwargs == {
            "capture_output": True, "timeout": 10,
            "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0), "check": False,
        }
        return SimpleNamespace(returncode=0, stdout=outputs[command[0]])

    monkeypatch.setattr(subprocess, "run", helper_self_check)
    monkeypatch.setattr(QSslSocket, "supportsSsl", staticmethod(lambda: True))
    monkeypatch.setattr(acrylic_label, "isAcrylicAvailable", True)
    if missing == "writer":
        def unavailable_writer(*args, **kwargs):
            raise ValueError("missing writer")

        monkeypatch.setattr(segno, "make_qr", unavailable_writer)
    if missing == "license":
        resolve = main.resource_path
        monkeypatch.setattr(
            main, "resource_path",
            lambda relative: (
                str(tmp_path / "missing-license")
                if relative in {
                    "licenses/segno/LICENSE.segno.txt", "resources/licenses/LICENSE.segno.txt",
                }
                else resolve(relative)
            ),
        )
    assert main._self_check_packaging() == (1 if missing else 0)
    output = capsys.readouterr().out
    assert f"{'FAIL' if missing == 'writer' else 'OK'} image:pairing-qr" in output
    assert f"{'FAIL' if missing == 'license' else 'OK'} resource:segno-license" in output


def test_declared_svg_icons_exist_with_exact_case():
    """已注册别名无需同名文件，但其实际资源与直接引用都必须存在且大小写一致。"""

    declared = _declared_svg_names()

    assert declared
    assert sorted(_missing_svg_references(declared, ICON_DIR)) == []


@pytest.mark.parametrize(("name", "filename", "mapped_to", "missing"), [
    ("audit-asset.svg", "audit-asset.svg", None, set()),
    ("Audit-asset.svg", "audit-asset.svg", None, {"Audit-asset.svg"}),
    ("audit-missing.svg", "audit-asset.svg", None, {"audit-missing.svg"}),
    ("audit-action.svg", "audit-asset.svg", "audit-asset.svg", set()),
    ("audit-action.svg", "Audit-asset.svg", "audit-asset.svg",
     {"audit-action.svg -> audit-asset.svg"}),
    ("audit-action.svg", "audit-action.svg", "audit-missing.svg",
     {"audit-action.svg -> audit-missing.svg"}),
])
def test_svg_reference_check_rejects_missing_assets_and_case_mismatches(
    monkeypatch, tmp_path, name, filename, mapped_to, missing,
):
    """别名不会掩盖实际资源缺失，同名占位文件也不能替代别名真正指向的资源。"""
    from gui.styles import icon_loader

    (tmp_path / filename).write_text("<svg/>", encoding="utf-8")
    if mapped_to is not None:
        monkeypatch.setitem(icon_loader._FLUENT_ICONS, name, icon_loader.ResourceIcon(mapped_to))
        monkeypatch.setattr(
            icon_loader, "resource_path", lambda relative: str(tmp_path / Path(relative).name),
        )

    assert _missing_svg_references({name}, tmp_path) == missing


def test_same_version_remains_immutable_and_old_tags_are_pruned_to_five():
    workflow = _read(BUILD_WORKFLOW)

    # 同版本发布仍不可变：存在 Release/tag 即失败，查询本身失败也必须阻断。
    assert 'RELEASE_TAGS="$(gh release list' in workflow
    assert 'git ls-remote --tags origin "refs/tags/$TAG"' in workflow
    assert workflow.count("published versions are immutable.") == 2
    assert 'gh release create "$TAG"' in workflow
    assert "gh run delete" not in workflow
    assert "--cleanup-tag" not in workflow
    # 版本 tag 保留策略：发布完成后自动删除最旧的 tag，仅保留最新 5 个。
    assert "name: Retain latest 5 version tags" in workflow
    assert "KEEP=5" in workflow
    assert 'gh release delete "$TAG"' in workflow
    assert 'git push origin --delete "refs/tags/$TAG"' in workflow


def _run_tag_retention(tmp_path, refs, *, releases=(), failure=""):
    """执行工作流原始 bash；git/gh 只能访问离线状态和命令日志。"""
    workflow = yaml.safe_load(_read(BUILD_WORKFLOW))
    step = next(step for step in workflow["jobs"]["release"]["steps"]
                if step.get("name") == "Retain latest 5 version tags")
    script = tmp_path / "retention.sh"
    scenario = tmp_path / "scenario.json"
    scenario.write_text(json.dumps({
        "refs": refs, "releases": releases, "failure": failure,
    }), encoding="utf-8")
    calls = tmp_path / "calls.jsonl"
    fake = tmp_path / "fake_cli.py"
    fake.write_text(textwrap.dedent("""
        import json
        import os
        from pathlib import Path
        import sys

        state = json.loads(Path(os.environ["FAKE_SCENARIO"]).read_text())
        tool, *args = sys.argv[1:]
        with Path(os.environ["FAKE_CALLS"]).open("a") as output:
            output.write(json.dumps([tool, *args]) + "\\n")
        if tool == "git" and args[0] == "ls-remote":
            if state["failure"] == "list-tags":
                raise SystemExit(7)
            for ref in state["refs"]:
                if "--refs" not in args or not ref.endswith("^{}"):
                    print("0" * 40, ref)
        elif tool == "gh" and args[0] == "api":
            if state["failure"] == "list-releases":
                raise SystemExit(8)
            print("\\n".join(state["releases"]))
        elif tool == "gh" and args[:2] == ["release", "delete"]:
            if state["failure"] == "delete-release":
                raise SystemExit(9)
            if args[2] not in state["releases"]:
                raise SystemExit(10)
        elif tool == "git" and args[:3] == ["push", "origin", "--delete"]:
            if state["failure"] == "delete-tag":
                raise SystemExit(11)
        else:
            raise AssertionError("Unexpected offline CLI call: " + repr([tool, *args]))
    """), encoding="utf-8")
    # Git Bash 启动时会重排 PATH；函数替身确保工作流无法误用真实 git/gh。
    command = shlex.quote(sys.executable) + " -B " + shlex.quote(str(fake))
    offline_commands = "\n".join(
        f'{tool}() {{ {command} {tool} "$@"; }}' for tool in ("git", "gh")
    )
    script.write_text(offline_commands + "\n" + step["run"], encoding="utf-8", newline="\n")
    bash = shutil.which("bash")
    assert bash, "The workflow contract requires a bash interpreter"
    result = subprocess.run(
        [bash, "--noprofile", "--norc", str(script)], cwd=tmp_path,
        env={**os.environ, "FAKE_SCENARIO": str(scenario), "FAKE_CALLS": str(calls),
             "GITHUB_REPOSITORY": "example/offline", "GH_TOKEN": "offline-test-only"},
        capture_output=True, text=True, timeout=10,
    )
    assert calls.is_file(), result.stderr
    commands = [json.loads(line) for line in calls.read_text().splitlines()]
    deleted_releases = [args[3] for args in commands if args[:3] == ["gh", "release", "delete"]]
    deleted_tags = [
        args[4] for args in commands if args[:4] == ["git", "push", "origin", "--delete"]
    ]
    return result, deleted_releases, deleted_tags


@pytest.mark.parametrize("annotated", [False, True])
def test_tag_retention_counts_only_unique_stable_version_refs(tmp_path, annotated):
    tags = [f"v1.0.{index}" for index in range(1, 8)]
    refs = [f"refs/tags/{tag}" for tag in tags]
    if annotated:
        refs += [ref + "^{}" for ref in refs]
    refs += ["refs/tags/vpreview", "refs/tags/v1.0.0-rc1", "refs/tags/v1.0", refs[0]]
    result, releases, deleted = _run_tag_retention(tmp_path, refs, releases=["v1.0.2"])
    assert result.returncode == 0, result.stdout + result.stderr
    assert deleted == ["refs/tags/v1.0.1", "refs/tags/v1.0.2"]
    assert releases == ["v1.0.2"]


@pytest.mark.parametrize("patches", [[], [1, 2, 3, 4, 10], [1, 2, 3, 4, 5, 10]])
def test_tag_retention_preserves_five_newest_numeric_versions(tmp_path, patches):
    refs = [f"refs/tags/v1.0.{patch}" for patch in reversed(patches)]
    result, releases, deleted = _run_tag_retention(tmp_path, refs)
    assert result.returncode == 0, result.stdout + result.stderr
    assert deleted == (["refs/tags/v1.0.1"] if len(patches) == 6 else [])
    assert releases == []


@pytest.mark.parametrize("failure", ["list-tags", "list-releases", "delete-release", "delete-tag"])
def test_tag_retention_stops_on_listing_or_deletion_failure(tmp_path, failure):
    tags = [f"v1.0.{index}" for index in range(1, 8)]
    result, releases, deleted = _run_tag_retention(
        tmp_path, [f"refs/tags/{tag}" for tag in tags], releases=tags, failure=failure,
    )
    assert result.returncode != 0, "Retention must not report success after a failed CLI command"
    assert releases == (["v1.0.1"] if failure.startswith("delete-") else [])
    assert deleted == (["refs/tags/v1.0.1"] if failure == "delete-tag" else [])


def test_build_prunes_tags_but_not_workflow_runs_or_artifacts():
    workflow = _read(BUILD_WORKFLOW)

    # 工作流运行与制品仍无自动清理（Auto-Clean 保持手动只读审计）。
    assert "Prune old workflow runs" not in workflow
    assert "Prune old releases" not in workflow
    assert "Deleting run" not in workflow
    assert "Deleting release" not in workflow
    # tag 保留只删除超出最新 5 个的旧版本 tag 及其 Release。
    assert "Retain latest 5 version tags" in workflow
    assert "${#TAGS[@]} - KEEP" in workflow


def test_retention_workflow_is_manual_and_read_only():
    workflow = _read(RETENTION_WORKFLOW)

    assert workflow.startswith("name: Retention Audit\n")
    assert "\n  workflow_dispatch:\n" in workflow
    assert "\n  schedule:" not in workflow
    assert "\n  workflow_call:" not in workflow
    assert "\npermissions:\n  actions: read\n  contents: read\n" in workflow
    assert "write-all" not in workflow
    assert ": write" not in workflow


def test_retention_workflow_only_reports_candidates():
    workflow = _read(RETENTION_WORKFLOW)

    assert "gh run list" in workflow
    assert "gh release list" in workflow
    assert "audit only" in workflow
    for forbidden in (
        "gh run delete",
        "gh release delete",
        "delete-workflow-runs",
        "delete-older-releases",
        "delete_tags:",
        "--cleanup-tag",
    ):
        assert forbidden not in workflow


def test_build_workflow_delegates_resources_to_shared_cli_and_keys_constraints():
    workflow = yaml.safe_load(_read(BUILD_WORKFLOW))
    job = workflow["jobs"]["build"]
    commands = "\n".join(step.get("run", "") for step in job["steps"])
    assert "python scripts/build_app.py" in commands
    assert "--add-data" not in commands
    assert "--collect-submodules" not in commands
    assert all("datas" not in row for row in job["strategy"]["matrix"]["include"])
    cache = next(step for step in job["steps"] if step.get("uses", "").startswith("actions/cache@"))
    assert "constraints.txt" in cache["with"]["key"]


def test_source_integrity_guard_runs_before_build_and_other_local_hooks():
    steps = yaml.safe_load(_read(BUILD_WORKFLOW))["jobs"]["build"]["steps"]
    commands = [step.get("run", "") for step in steps]
    guard = commands.index("python scripts/check_source_text.py")
    assert guard < next(index for index, command in enumerate(commands) if "PyInstaller" in command
                        or "scripts/build_app.py" in command)
    config = yaml.safe_load(_read(Path(".pre-commit-config.yaml")))
    hooks = config["repos"][0]["hooks"]
    assert hooks[0]["id"] == "source-text"
    assert hooks[0]["entry"].endswith("scripts/check_source_text.py")
    assert hooks[0]["pass_filenames"] is False
    assert [hook["id"] for hook in hooks[1:]] == ["ruff-check", "comment-language", "doc-links"]


def test_version_tag_lookup_failure_blocks_before_build(tmp_path):
    """远端 tag 查询失败不能被 grep 的“未命中”状态掩盖。"""
    bash = shutil.which("bash")
    assert bash is not None
    workflow = yaml.safe_load(_read(BUILD_WORKFLOW))
    guard = next(
        step for step in workflow["jobs"]["version"]["steps"]
        if step.get("name") == "Verify version not already published"
    )
    script = re.sub(r"\$\{\{.*?\}\}", "v9.9.9", guard["run"])
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    git = fake_bin / "git"
    git.write_text("#!/usr/bin/env bash\nexit 7\n", encoding="utf-8")
    git.chmod(0o755)
    result = subprocess.run(
        [bash, "--noprofile", "--norc", "-c", script],
        cwd=tmp_path,
        env={**os.environ, "PATH": str(fake_bin) + os.pathsep + os.environ["PATH"]},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
