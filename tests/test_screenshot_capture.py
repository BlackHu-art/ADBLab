"""截图的原子发布、完整性、取消和有限兼容路径回归。"""

import os
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PySide6.QtCore import QCoreApplication
from PySide6.QtGui import QImage

from controllers.action_catalog import ACTION_SIGNALS
from core import exec as execution
from core.exec import CommandResult
from models import adb_testing as module
from models.adb_testing import ADBTesting
from services.tasks.action_results import ActionResults
from tests.test_phase2_screenshot_gate import _controller
from utils import adb_artifacts


def write_png(path):
    image = QImage(8, 6, QImage.Format.Format_RGB32)
    image.fill(0xFF123456)
    assert image.save(str(path), "PNG")


def test_screenshot_destination_created_during_capture_is_not_overwritten(tmp_path, monkeypatch):
    model = ADBTesting()
    path = tmp_path / "shot.png"

    def capture(cmd, staged, **kwargs):
        write_png(staged)
        path.write_bytes(b"other capture")
        return CommandResult(True)

    monkeypatch.setattr(module.CommandRunner, "run_to_file", capture)
    result = model.take_screenshot_async.__wrapped__(model, "mock", str(path))
    assert not result["success"] and result["error"]
    assert path.read_bytes() == b"other capture"
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        ("occupied", "保存目标已被占用，请重试或选择其他名称。"),
        ("unavailable", "无法安全写入新文件，请选择其他保存目录。"),
        ("raw", "Screenshot command failed"),
        ("spoof", "Screenshot command failed"),
        ("unknown", "Screenshot command failed"),
    ],
    ids=["occupied", "unavailable", "raw", "spoof", "unknown"],
)
def test_screenshot_task_only_displays_local_publication_errors(
    tmp_path, monkeypatch, failure, expected,
):
    """贯通采集、操作身份校验和任务卡，不能仅凭 ADB 文字猜测本机故障。"""
    tasks, results = [], []
    model = ADBTesting()
    model.long_pool = SimpleNamespace(start=tasks.append)
    controller = _controller(tmp_path)
    controller.testing_model = model
    controller._build_handler_map()
    controller.action_results = ActionResults(results.append)
    model.command_finished.connect(controller._handle_async_response)

    def capture(cmd, staged, **kwargs):
        if failure == "raw":
            return CommandResult(False, error="device output: private path")
        if failure == "spoof":
            return CommandResult(False, error="保存目标已被占用，请重试或选择其他名称。")
        write_png(staged)
        return CommandResult(True)

    monkeypatch.setattr(module.CommandRunner, "run_to_file", capture)
    denied = FileExistsError if failure == "occupied" else PermissionError
    exception = adb_artifacts.ArtifactError if failure == "unknown" else denied
    publish = Mock(side_effect=exception("private path"))
    monkeypatch.setattr(adb_artifacts, "os", SimpleNamespace(name="posix", link=publish))
    controller.action_results.run(
        ACTION_SIGNALS["screenshot_requested"],
        ("mock-target",),
        lambda: controller.take_screenshot(["mock-target"]),
    )
    task, = tasks
    task.run()
    assert controller.operation_manager.active_count == 0
    assert results[-1].state == "failed"
    item, = results[-1].items
    assert item.detail == QCoreApplication.translate("ADBLab", expected)
    assert not item.artifacts
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("platform,exception", [("nt", FileExistsError), ("posix", OSError)])
def test_unavailable_exclusive_publication_never_falls_back_to_overwrite(
    tmp_path, monkeypatch, platform, exception,
):
    model = ADBTesting()
    path = tmp_path / "shot.png"
    publish = Mock(side_effect=exception("local path"))

    def capture(cmd, staged, **kwargs):
        write_png(staged)
        return CommandResult(True)

    monkeypatch.setattr(module.CommandRunner, "run_to_file", capture)
    fake_os = SimpleNamespace(name=platform)
    setattr(fake_os, "rename" if platform == "nt" else "link", publish)
    monkeypatch.setattr(adb_artifacts, "os", fake_os)
    result = model.take_screenshot_async.__wrapped__(model, "mock", str(path))
    publish.assert_called_once()
    assert not result["success"] and "local path" not in result["error"]
    assert ("占用" if platform == "nt" else "目录") in result["error"]
    assert not list(tmp_path.iterdir())


def test_concurrent_capture_to_one_destination_publishes_one_image(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    model = ADBTesting()
    path = tmp_path / "shot.png"
    barrier = threading.Barrier(2)
    colors = {"first": 0xFF123456, "second": 0xFF876543}

    def capture(cmd, staged, **kwargs):
        image = QImage(4, 4, QImage.Format.Format_RGB32)
        image.fill(colors[cmd[2]])
        assert image.save(staged, "PNG")
        barrier.wait(5)
        return CommandResult(True)

    monkeypatch.setattr(module.CommandRunner, "run_to_file", capture)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(
            lambda name: model.take_screenshot_async.__wrapped__(model, name, str(path)), colors
        ))
    winner, = [result for result in results if result["success"]]
    assert QImage(str(path)).pixel(0, 0) == colors[winner["device_ip"]]
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("failure", ["cancelled", "shutdown", "timeout", "partial", "save"])
def test_capture_failure_preserves_previous_file_and_removes_staging(
    tmp_path, monkeypatch, failure,
):
    model = ADBTesting()
    path = tmp_path / "existing.png"
    write_png(path)
    original = path.read_bytes()
    stop = threading.Event()

    def capture(cmd, staged, *, timeout, cancelled):
        assert not cancelled()
        assert Path(staged).parent == path.parent and str(path) != staged
        write_png(staged)
        if failure == "cancelled":
            stop.set()
        elif failure == "shutdown":
            model.begin_shutdown()
        elif failure == "timeout":
            return CommandResult(False, error="Timeout(30s)")
        elif failure == "partial":
            Path(staged).write_bytes(Path(staged).read_bytes()[:-12])
        return CommandResult(True)

    monkeypatch.setattr(module.CommandRunner, "run_to_file", capture)
    native = Mock(side_effect=AssertionError("unexpected capture replay"))
    monkeypatch.setattr(module.CommandRunner, "run", native)
    if failure == "save":
        monkeypatch.setattr(module, "publish_new_file", Mock(side_effect=PermissionError))
    result = model.take_screenshot_async.__wrapped__(
        model, "test-device", str(path), cancelled=stop.is_set,
    )
    assert not result["success"]
    assert path.read_bytes() == original
    assert not list(tmp_path.glob(".adblab-shot-*"))
    native.assert_not_called()


def test_pre_cancelled_capture_never_creates_file(tmp_path, monkeypatch):
    capture = Mock(side_effect=AssertionError("unexpected command"))
    monkeypatch.setattr(module.CommandRunner, "run_to_file", capture)
    model = ADBTesting()
    result = model.take_screenshot_async.__wrapped__(
        model, "test-device", str(tmp_path / "shot.png"), cancelled=lambda: True,
    )
    assert not result["success"] and result["error"] == "Cancelled"
    assert not list(tmp_path.iterdir())


def test_locked_temporary_file_does_not_mask_capture_failure(tmp_path, monkeypatch, caplog):
    model = ADBTesting()
    path = tmp_path / "existing.png"
    write_png(path)
    original = path.read_bytes()
    monkeypatch.setattr(module.CommandRunner, "run_to_file", Mock(return_value=CommandResult(
        False, error="Cancelled",
    )))
    with monkeypatch.context() as locked:
        locked.setattr(module.os, "unlink", Mock(side_effect=PermissionError("private path")))
        result = model.take_screenshot_async.__wrapped__(model, "test-device", str(path))
    assert not result["success"] and result["error"] == "Cancelled"
    assert path.read_bytes() == original
    assert "Temporary screenshot cleanup failed (PermissionError)" in caplog.text
    assert "private path" not in caplog.text
    assert len(list(tmp_path.glob(".adblab-shot-*"))) == 1


@pytest.mark.parametrize("pull_succeeds", [True, False])
def test_legacy_capture_uses_unique_remote_file_and_cleans_on_failure(
    tmp_path, monkeypatch, pull_succeeds,
):
    model = ADBTesting()
    monkeypatch.setattr(module.CommandRunner, "run_to_file", Mock(return_value=CommandResult(
        False, error="unknown command exec-out", returncode=1,
    )))
    commands = []

    def run(cmd, *, timeout, cancelled):
        assert 0 < timeout <= 30
        commands.append(cmd)
        if "pull" in cmd:
            write_png(cmd[-1])
            return CommandResult(pull_succeeds, error="failed" if not pull_succeeds else "")
        return CommandResult(True)

    monkeypatch.setattr(module.CommandRunner, "run", run)
    remotes = []
    for index in range(2):
        output = tmp_path / f"shot-{index}.png"
        result = model.take_screenshot_async.__wrapped__(model, "test-device", str(output))
        assert result["success"] == pull_succeeds
        assert output.exists() == pull_succeeds
        capture, pull, cleanup = commands[-3:]
        remote = capture[-1]
        assert remote.startswith("/sdcard/adblab_screenshot_")
        assert pull[-2] == cleanup[-1] == remote
        assert cleanup[-3:-1] == ["rm", "-f"]
        remotes.append(remote)
    assert len(set(remotes)) == 2
    assert not list(tmp_path.glob(".adblab-shot-*"))


def test_complete_image_after_budget_does_not_publish(tmp_path, monkeypatch):
    now = [100.0]
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: now[0]))

    def capture(_cmd, staged, **kwargs):
        write_png(staged)
        now[0] += 31
        return CommandResult(True)

    monkeypatch.setattr(module.CommandRunner, "run_to_file", capture)
    model = ADBTesting()
    result = model.take_screenshot_async.__wrapped__(
        model, "test-device", str(tmp_path / "shot.png"),
    )
    assert not result["success"] and result["error"].startswith("Timeout")
    assert not list(tmp_path.iterdir())


def test_png_validation_requires_both_complete_boundaries_and_decodable_pixels(tmp_path):
    path = tmp_path / "shot.png"
    write_png(path)
    valid = path.read_bytes()
    assert ADBTesting._is_valid_png(str(path), decode=True)
    path.write_bytes(valid[:-12])
    assert not ADBTesting._is_valid_png(str(path))
    path.write_bytes(valid[:8] + b"corrupt image" + valid[-12:])
    assert not ADBTesting._is_valid_png(str(path), decode=True)


@pytest.mark.parametrize("mode", ["success", "cancelled", "timeout"])
def test_native_file_capture_preserves_bytes_and_reaps_client(tmp_path, monkeypatch, mode):
    """原生后端真实子进程写二进制；完成、取消及超时均释放本次客户端和活动计数。"""
    path = tmp_path / "native.part"
    payload = b"\x89PNG\r\n\x1a\n\x00\xff"
    monkeypatch.setattr(execution, "adb_runtime", lambda: None)
    original_popen = execution.subprocess.Popen
    clients = []

    def create(*args, **kwargs):
        proc = original_popen(*args, **kwargs)
        clients.append(proc)
        return proc

    monkeypatch.setattr(execution.subprocess, "Popen", create)
    script = (
        f"import os, time; os.write(1, {payload!r}); time.sleep({0 if mode == 'success' else 30})"
    )
    result = execution.CommandRunner.run_to_file(
        [sys.executable, "-c", script], str(path), timeout=0.3 if mode == "timeout" else 5,
        cancelled=lambda: mode == "cancelled" and path.exists() and path.stat().st_size > 0,
    )
    assert result.success == (mode == "success")
    if mode != "timeout":
        assert path.read_bytes() == payload
    if mode == "cancelled":
        assert result.error == "Cancelled"
    elif mode == "timeout":
        assert result.error.startswith("Timeout")
    else:
        assert result.output == str(path)
    assert len(clients) == 1 and clients[0].poll() is not None
    assert execution.CommandRunner.active_count() == 0


@pytest.mark.ui
@pytest.mark.parametrize("cancel_on_probe", [False, True])
def test_screenshot_defers_slow_directory_and_verification_without_switching_roots(
    qt_application, isolated_app_settings, tmp_path, monkeypatch, cancel_on_probe,
):
    """三台设备共用一次目录判定。修改全局设置或在检查中取消都不会把图片送到另一目录。"""
    import os

    from controllers.signals import ADBControllerSignals
    from tests.ui_geometry_helpers import wait_until

    original, replacement = tmp_path / "first", tmp_path / "new"
    original.mkdir()
    replacement.mkdir()
    isolated_app_settings.set("save_directory", str(original))
    controller = _controller(tmp_path)
    controller._settings = isolated_app_settings
    model = ADBTesting()
    controller.testing_model = model
    controller.signals = ADBControllerSignals()
    controller._build_handler_map()
    controller.action_results = ActionResults(controller.signals.action_result_changed.emit)
    model.command_finished.connect(controller._handle_async_response)
    gui = threading.get_ident()
    calls = []
    started = threading.Event()
    resume = threading.Event()
    check_dir, check_name, check_image = os.path.isdir, os.path.lexists, model._is_valid_png

    def isdir(path):
        if str(path) == str(original):
            calls.append(("dir", threading.get_ident()))
            started.set()
            if threading.get_ident() != gui:
                assert resume.wait(5)
        return check_dir(path)

    def lexists(path):
        if str(path).endswith(".png"):
            calls.append(("name", threading.get_ident()))
        return check_name(path)

    def validate(path, *, decode=False):
        calls.append(("decode" if decode else "check", threading.get_ident()))
        return check_image(path, decode=decode)

    def capture(cmd, staged, **kwargs):
        write_png(staged)
        return CommandResult(True)

    targets = ("demoA", "DemoA", "demoB")
    monkeypatch.setattr(os.path, "isdir", isdir)
    monkeypatch.setattr(os.path, "lexists", lexists)
    monkeypatch.setattr(ADBTesting, "_is_valid_png", staticmethod(validate))
    run = Mock(side_effect=capture)
    monkeypatch.setattr(module.CommandRunner, "run_to_file", run)
    try:
        operation = controller.action_results.run(
            ACTION_SIGNALS["screenshot_requested"], targets,
            lambda: controller.take_screenshot(list(targets)),
        )
        wait_until(qt_application, started.is_set)
        assert not [kind for kind, thread in calls if thread == gui]
        assert controller.action_results.recent()[0].state == "running"
        assert controller.operation_manager.get(operation).unit_ids
        isolated_app_settings.set("save_directory", str(replacement))
        if cancel_on_probe:
            assert controller.cancel_screenshot(operation)
        resume.set()
        wait_until(qt_application, lambda: controller.action_results.recent()[0].state != "running")
        result = controller.action_results.recent()[0]
        assert not [kind for kind, thread in calls if thread == gui]
        assert [kind for kind, _ in calls].count("dir") == 1
        assert not list(replacement.iterdir())
        assert controller.operation_manager.active_count == 0
        assert len(result.items) == 3
        if cancel_on_probe:
            assert result.state == "cancelled"
            run.assert_not_called()
            assert not list(original.iterdir())
        else:
            assert result.state == "succeeded" and run.call_count == 3
            artifacts = {Path(path) for item in result.items for path in item.artifacts}
            assert len(artifacts) == 3 and artifacts == set(original.iterdir())
            assert [kind for kind, _ in calls].count("decode") == 3
            assert [kind for kind, _ in calls].count("check") == 3
    finally:
        resume.set()
        model.begin_shutdown()
        model.wait_for_commands()
        controller.action_results.close()
        controller.signals.deleteLater()
        model.deleteLater()


def _planned_destination(root, device="demo"):
    controller = _controller(root)
    controller.take_screenshot([device])
    return controller.testing_model.take_screenshot_async.call_args.kwargs["destination"]


@pytest.mark.parametrize("replace_at", ["invalid", "another-png", "after-png-check"])
def test_published_screenshot_replaced_before_final_check_is_not_reported(
    tmp_path, monkeypatch, replace_at,
):
    """发布到复核之间文件被替换时，既不把新文件交给预览，也不清理它。"""
    plan = _planned_destination(tmp_path)
    publish = module.publish_new_file
    replacement = tmp_path / "replacement"
    if replace_at != "invalid":
        # 字节完全相同的另一张有效图片也不属于本次任务。
        write_png(replacement)
    else:
        replacement.write_bytes(b"other data")
    expected = replacement.read_bytes()

    def capture(_cmd, staged, **kwargs):
        write_png(staged)
        return CommandResult(True)

    def replace_published(staged, path):
        publish(staged, path)
        current = Path(path).stat()
        os.utime(replacement, ns=(current.st_atime_ns, current.st_mtime_ns))
        if replace_at != "after-png-check":
            replacement.replace(path)

    def validate(path, *, decode=False):
        valid = ADBTesting._is_valid_png(path, decode=decode)
        if path == plan.candidate and replace_at == "after-png-check":
            replacement.replace(path)
        return valid

    monkeypatch.setattr(module.CommandRunner, "run_to_file", capture)
    monkeypatch.setattr(module, "publish_new_file", replace_published)
    model = ADBTesting()
    monkeypatch.setattr(model, "_is_valid_png", validate)
    result = model.take_screenshot_async.__wrapped__(
        model, plan.device, plan.candidate, destination=plan,
    )
    assert result["success"] is False and not plan.verified_path
    assert not replacement.exists()
    assert Path(plan.candidate).read_bytes() == expected
    assert not list(tmp_path.glob(".adblab-shot-*"))


@pytest.mark.parametrize("exists", [True, False])
def test_slow_name_probe_respects_capture_budget_before_creating_staging(
    tmp_path, monkeypatch, exists,
):
    plan = _planned_destination(tmp_path)
    now = 0

    def probe(_path):
        nonlocal now
        now += 20 if exists else 31
        return exists and now < 120

    check = Mock(side_effect=probe)
    model = ADBTesting()
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr("services.screenshot.os.path.lexists", check)
    staging = Mock(wraps=module.tempfile.NamedTemporaryFile)
    monkeypatch.setattr(module.tempfile, "NamedTemporaryFile", staging)
    run = Mock()
    monkeypatch.setattr(module.CommandRunner, "run_to_file", run)
    result = model.take_screenshot_async.__wrapped__(
        model, plan.device, plan.candidate, destination=plan,
    )
    assert not result["success"] and result["error"] == "Timeout(30s)"
    assert check.call_count == (2 if exists else 1)
    run.assert_not_called()
    staging.assert_not_called()


@pytest.mark.parametrize("configured", ["default", "offline", "empty"])
def test_missing_default_screenshot_directory_is_created_before_capture(
    tmp_path, monkeypatch, configured,
):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    root = tmp_path / "ADBLab"
    value = {"default": root, "offline": tmp_path / "unmounted", "empty": ""}[configured]
    plan = _planned_destination(value)
    assert not root.exists()
    path = plan.prepare(lambda: False)
    assert Path(path).parent == root
    assert root.is_dir() and not (tmp_path / "unmounted").exists()


def test_cancelled_batch_releases_waiters_while_owner_is_still_on_slow_disk(
    tmp_path, monkeypatch,
):
    from concurrent.futures import ThreadPoolExecutor

    controller = _controller(tmp_path)
    controller.take_screenshot(["first", "second"])
    first, second = [
        call.kwargs["destination"]
        for call in controller.testing_model.take_screenshot_async.call_args_list
    ]
    entered = threading.Event()
    blocked = threading.Event()
    stop = threading.Event()
    release = threading.Event()

    def slow(configured):
        entered.set()
        assert release.wait(5)
        return configured

    def stopped():
        blocked.set()
        return stop.is_set()

    monkeypatch.setattr("services.media_directory.resolve_save_directory", slow)
    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            owner = pool.submit(first.prepare, stop.is_set)
            assert entered.wait(2)
            waiting = pool.submit(second.prepare, stopped)
            assert blocked.wait(1)
            stop.set()
            assert not waiting.result(timeout=1)
            assert not owner.done()
        finally:
            release.set()
        assert not owner.result(timeout=1)
