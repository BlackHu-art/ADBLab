"""设备目标、诊断附件、范围和原子发布契约，全部使用合成数据。"""

from pathlib import Path
from zipfile import ZipFile

import pytest

from core.exec import CommandResult
from services.logs import devices
from services.logs.devices import CollectionError, LogTarget
from services.logs.export import ExportRequest, export


def _never():
    return False


def test_native_visible_snapshot_is_frozen_across_chunks_and_replaced_only_on_success(tmp_path):
    from core.native_backend import native_backend

    store = native_backend().log_store(600)
    lines = [f"保存 {i} 🔋" for i in range(517)]
    store.append([(s, "I", 3) for s in lines] + [("忽略", "W", 4)], ())
    store.set_query("保存")
    store.index_block(2, 100)
    assert store.indexing()
    request = ExportRequest("visible", snapshot=store.export_snapshot())
    store.clear()
    store.append([("保存 \ud800", "I", 3)], ())
    output = tmp_path / "history.log"
    output.write_text("原文件", encoding="utf-8")
    with pytest.raises(UnicodeEncodeError):
        export(ExportRequest("visible", snapshot=store.export_snapshot()), output, _never)
    calls = 0

    def cancel_second_chunk():
        nonlocal calls
        calls += 1
        return calls > 260

    with pytest.raises(InterruptedError):
        export(request, output, cancel_second_chunk)
    assert list(tmp_path.iterdir()) == [output]
    assert output.read_text(encoding="utf-8") == "原文件"
    export(request, output, _never)
    assert output.read_text(encoding="utf-8") == "\n".join(lines)

def test_diagnostic_masks_generated_content_and_omits_raw_by_default(tmp_path):
    path = tmp_path / "result.zip"
    req = ExportRequest(
        "diagnostic", (LogTarget("private-device", model="Test"),),
        cache=((100, "hidden row"),), visible=("token=sample",),
        application="app.demo user@example.org", mask=True,
    )
    assert not export(req, path, _never)
    with ZipFile(path) as z:
        assert set(z.namelist()) == {
            "设备信息.txt", "应用信息.txt", "采集信息.txt", "筛选日志.txt",
        }
        content = "\n".join(z.read(f).decode() for f in z.namelist())
    assert "app.demo" in content and "Test" in content
    for secret in ("sample", "private-device", "user@example.org", "hidden row"):
        assert secret not in content


@pytest.mark.parametrize("kind", ["history", "crash", "bugreport", "anr", "screenshot"])
def test_android_targets_are_read_only_and_isolated(tmp_path, monkeypatch, kind):
    calls = []

    def run(args, output, cancelled, timeout):
        calls.append(args)
        if output is not None:
            output.write_bytes(b"\x89PNG\r\n\x1a\npayload")
        else:
            (Path(args[-1]) / "report.txt").write_text("ok", encoding="utf-8")

    monkeypatch.setattr(devices, "_run", run)
    paths = devices.collect(LogTarget("demo"), kind, tmp_path / kind, 0, _never)
    assert len(paths) == 1 and paths[0].stat().st_size
    assert calls[0][:3] == ["adb", "-s", "demo"] and "-c" not in calls[0]
    if kind == "crash":
        assert calls[0][3:7] == ["logcat", "-b", "crash", "-d"]


@pytest.mark.parametrize("suffix", ["", ".exe"])
def test_ios_explicit_target_keep_and_archive(monkeypatch, tmp_path, suffix):
    target = LogTarget("ios:demo", "a" * 40)
    monkeypatch.setattr(devices, "resolve_ios_tool", lambda name: name + suffix)
    monkeypatch.setattr(devices.CommandRunner, "run", lambda *args, **kw: CommandResult(
        True, output="--keep archive --start-time",
    ))
    calls = []

    def run(args, *_args):
        calls.append(args)
        path = Path(args[-1])
        if path.is_dir():
            path = path / "test.ips"
        path.write_bytes(b"demo")

    monkeypatch.setattr(devices, "_run", run)
    for kind in ("crash", "history"):
        devices.collect(target, kind, tmp_path / kind, 123, _never)
    assert calls[0][:4] == ["idevicecrashreport" + suffix, "-u", "a" * 40, "--keep"]
    assert calls[1][:6] == [
        "idevicesyslog" + suffix, "-u", "a" * 40, "--start-time", "123", "archive",
    ]


@pytest.mark.parametrize("kind", ["crash", "history"])
def test_missing_ios_capability_does_not_run_or_fallback(monkeypatch, tmp_path, kind):
    monkeypatch.setattr(devices, "resolve_ios_tool", lambda name: name)
    monkeypatch.setattr(devices.CommandRunner, "run", lambda *args, **kw: CommandResult(True))
    monkeypatch.setattr(devices, "_run", lambda *_: pytest.fail("unsafe fallback"))
    with pytest.raises(CollectionError):
        devices.collect(LogTarget("ios:test", "a" * 40), kind, tmp_path / kind, 0, _never)


def test_batch_retains_success_explains_partial_failure(tmp_path, monkeypatch):
    def run(args, output, *_):
        if args[2] == "unavailable":
            raise CollectionError("设备不可用")
        output.write_bytes(b"result")

    monkeypatch.setattr(devices, "_run", run)
    targets = (LogTarget("first"), LogTarget("unavailable"))
    destination = tmp_path / "batch.zip"
    req = ExportRequest("device", targets, attachments=("history",))
    assert "1 项失败" in export(req, destination, _never)
    with ZipFile(destination) as z:
        assert z.read("采集失败.txt").decode().endswith("设备不可用")
        assert z.read(f"01_{targets[0].tag}/系统日志/logcat.txt") == b"result"
        assert len(z.namelist()) == 2
    prior = destination.read_bytes()
    with pytest.raises(CollectionError):
        export(ExportRequest("device", targets[1:], attachments=("history",)), destination, _never)
    assert destination.read_bytes() == prior


def test_cancel_during_archive_preserves_existing_file(tmp_path, monkeypatch):
    destination = tmp_path / "prior.zip"
    destination.write_bytes(b"prior")
    stopped = []

    def run(args, output, *_):
        output.write_bytes(b"interrupted")
        stopped.append(True)

    monkeypatch.setattr(devices, "_run", run)
    req = ExportRequest("device", (LogTarget("demo"),), attachments=("history",))
    with pytest.raises(InterruptedError):
        export(req, destination, lambda: bool(stopped))
    assert list(tmp_path.iterdir()) == [destination]
    assert destination.read_bytes() == b"prior"


def test_cancel_joins_process_and_closes_stream(monkeypatch, tmp_path):
    class Running:
        active_keys = ["diagnostic"]

        def start(self, key, cmd, stdout, native_tool):
            self.output = stdout
            return self

        def poll(self):
            return None

        def stop(self, key, timeout):
            self.active_keys.clear()

    runner = Running()
    monkeypatch.setattr(devices, "ProcessRunner", lambda: runner)
    with pytest.raises(InterruptedError):
        devices._run(["tool"], tmp_path / "tmp", lambda: hasattr(runner, "output"), 5)
    assert not runner.active_keys and runner.output.closed


def test_range_boundaries_no_match_and_duplicates(tmp_path):
    dest = tmp_path / "窗口.txt"
    rows = ((3, "one"), (4, "two"), (5, "two"), (6, "three"))
    export(ExportRequest("cache", cache=rows, start=4, end=5), dest, _never)
    assert dest.read_text(encoding="utf-8") == "two\ntwo"
    with pytest.raises(CollectionError):
        export(ExportRequest("cache", cache=rows, start=7), dest, _never)
    assert dest.read_text(encoding="utf-8") == "two\ntwo"
