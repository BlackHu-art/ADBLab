"""截图的原子发布、完整性、取消和有限兼容路径回归。"""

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
    controller._settings = Mock()
    controller._settings.get.return_value = 100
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
