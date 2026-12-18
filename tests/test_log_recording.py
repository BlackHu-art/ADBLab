"""实时日志分卷、缓存范围和停止边界。"""

from pathlib import Path

import pytest

from services.logs.recording import Recorder, recorded_lines, redact


def test_rotation_drain_and_restart(tmp_path):
    recorder = Recorder()
    assert recorder.start(tmp_path, "android", max_bytes=45)
    assert not recorder.start(tmp_path, "android")
    recorder.offer(100.25, ("first message", "next message"))
    recorder.stop()
    recorder.offer(101, ("ignored",))
    recorder.join()
    assert len(recorder.files) == 2
    assert list(recorded_lines(recorder.files, 100, 101)) == ["first message", "next message"]
    assert not list(recorded_lines(recorder.files, 101, 102))
    assert recorder.start(tmp_path, "android", seconds=30)
    recorder.offer(110, ("next",))
    recorder.offer(141, ("last",))
    recorder.close()
    assert len(recorder.files) == 4
    assert not recorder.start(tmp_path, "android")
    assert not recorder.error
    assert recorder.written == sum(p.stat().st_size for p in recorder.files)


def test_recording_write_error_is_reported(tmp_path):
    recorder = Recorder()
    invalid = tmp_path / "file"
    invalid.touch()
    recorder.start(invalid, "ios")
    recorder.offer(100, ("text",))
    recorder.close()
    assert recorder.error and not recorder.active
    assert not recorder.files


def test_redaction_is_opt_in_and_preserves_other_text():
    source = 'token=test123 Authorization: Bearer secret456 email=t@example.org "password":"pwd"'
    result = redact(source)
    for value in ("test123", "secret456", "t@example.org", "pwd"):
        assert value not in result
    assert "token" in result and "Authorization" in result


def test_redaction_covers_complete_quoted_fields_without_crossing_lines():
    source = (
        r'''{"password":"one two\"three", "cookie":"a=b; other=second", "status":"ok"}'''
        "\nsecret='part,extra'\ntoken=\"unfinished\nnext line"
    )
    result = redact(source)
    assert result == (
        '{"password":"[隐藏]", "cookie":"[隐藏]", "status":"ok"}'
        "\nsecret='[隐藏]'\ntoken=\"[隐藏]\nnext line"
    )


def test_damaged_record_is_not_silently_ignored(tmp_path: Path):
    path = tmp_path / "log"
    path.write_text("broken", encoding="utf-8")
    with pytest.raises(ValueError):
        list(recorded_lines((path,), 0, 100))
