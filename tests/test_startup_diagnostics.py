"""启动尚无界面日志时的有界诊断，以及失败清理的错误优先级。"""

from types import SimpleNamespace

import pytest


def test_windows_ui_trace_preserves_exception_handler_and_excludes_private_values(
    tmp_path, monkeypatch,
):
    """信号槽异常只留类型和位置，调试器的原有处理器仍可收到异常。"""
    import sys

    from core import startup_diagnostics as diagnostics

    forwarded = []

    def previous(*args):
        forwarded.append(args)

    monkeypatch.setattr(sys, "excepthook", previous)
    monkeypatch.setattr(diagnostics, "_windows_source", lambda: True)
    monkeypatch.setattr("utils.user_data.user_data_root", lambda: tmp_path)
    with diagnostics.windows_ui_diagnostics():
        diagnostics.record_ui_runtime()
        diagnostics.record_ui_phase("apps.rows", count=123)
        path, = (tmp_path / "logs").glob("windows-ui-*.log")
        snapshot = path.read_text("utf-8")
        assert "apps.rows" in snapshot and "gui.runtime" in snapshot
        try:
            raise RuntimeError("private-device-name")
        except RuntimeError:
            sys.excepthook(*sys.exc_info())
    assert sys.excepthook is previous and len(forwarded) == 1
    text = path.read_text("utf-8")
    assert "RuntimeError" in text and "test_startup_diagnostics.py" in text
    assert "private-device-name" not in text and str(tmp_path) not in text
    with diagnostics.windows_ui_diagnostics():
        diagnostics.record_ui_phase("apps.activate")
    assert list((tmp_path / "logs").iterdir()) == [path]


def test_windows_ui_trace_can_be_disabled_or_unwritable(tmp_path, monkeypatch):
    from core import startup_diagnostics as diagnostics

    monkeypatch.setattr("utils.user_data.user_data_root", lambda: tmp_path)
    monkeypatch.setattr(diagnostics, "_windows_source", lambda: False)
    with diagnostics.windows_ui_diagnostics():
        diagnostics.record_ui_phase("apps.activate")
    assert not list(tmp_path.iterdir())
    (tmp_path / "logs").write_bytes(b"occupied")
    monkeypatch.setattr(diagnostics, "_windows_source", lambda: True)
    with diagnostics.windows_ui_diagnostics():
        diagnostics.record_ui_phase("apps.activate")
    assert (tmp_path / "logs").read_bytes() == b"occupied"


def test_startup_diagnostics_replays_once_and_persists_redacted_failure(tmp_path):
    from core.startup_diagnostics import StartupDiagnostics

    trace = StartupDiagnostics()
    trace.record("settings", detail="token=hidden C:/private/config.json")
    received = []
    trace.bind(received.append)
    trace.record("splash-painted")
    assert len(received) == 2
    assert all("hidden" not in line and "private" not in line for line in received)
    with pytest.raises(RuntimeError):
        trace.bind(received.append)
    for _ in range(240):
        trace.record("stage")
    trace.record("failed", detail="RuntimeError")
    target = tmp_path / "logs" / "startup-diagnostics.log"
    trace.save_failure(target)
    lines = target.read_text("utf-8").splitlines()
    assert len(lines) == 200
    assert "failed" in lines[-1] and "RuntimeError" in lines[-1]
    assert not list(target.parent.glob("*.tmp"))


@pytest.mark.parametrize("primary", [None, ValueError("original startup error")])
def test_cleanup_failure_still_shuts_logger_and_preserves_primary(primary):
    import main
    from core.startup_diagnostics import StartupDiagnostics

    events = []
    cleanup_error = RuntimeError("splash still alive")

    def broken_shutdown():
        events.append("splash")
        raise cleanup_error

    startup = SimpleNamespace(is_settled=True, error=primary)
    splash = SimpleNamespace(shutdown=broken_shutdown)
    logger = SimpleNamespace(shutdown=lambda: events.append("logger"))
    trace = StartupDiagnostics()
    if primary is None:
        with pytest.raises(RuntimeError) as caught:
            main._finish_gui(startup, splash, logger, trace)
        assert caught.value is cleanup_error
    else:
        main._finish_gui(startup, splash, logger, trace)
        assert startup.error is primary
    assert events == ["splash", "logger"]
    assert "cleanup-failed" in trace.text()


def test_gui_failure_before_application_is_persisted(tmp_path, monkeypatch):
    import main
    from core.settings_manager import AppSettings

    failure = ValueError("token=private-error")

    def fail(*, defer_migration_save=False):
        from core.settings_manager import _log_error

        assert defer_migration_save
        _log_error("WARNING", "synthetic settings warning token=hidden")
        raise failure

    monkeypatch.setattr(AppSettings, "instance", fail)
    monkeypatch.setattr("core.settings_manager._error_sink", None)
    monkeypatch.setattr("utils.user_data.user_data_root", lambda: tmp_path)
    with pytest.raises(ValueError) as caught:
        main._run_gui()
    assert caught.value is failure
    report = (tmp_path / "logs" / "startup-diagnostics.log").read_text("utf-8")
    assert "failed" in report and "ValueError" in report
    assert "synthetic settings warning" in report
    assert "hidden" not in report
    assert "private-error" not in report


def test_failure_report_write_error_does_not_mask_startup_error(monkeypatch):
    import main
    from core.settings_manager import AppSettings
    from core.startup_diagnostics import StartupDiagnostics

    failure = ValueError("original settings failure")

    def fail_settings(*, defer_migration_save=False):
        assert defer_migration_save
        raise failure

    def fail_report(_trace):
        raise OSError("synthetic read-only destination")

    monkeypatch.setattr("core.settings_manager._error_sink", None)
    monkeypatch.setattr(AppSettings, "instance", fail_settings)
    monkeypatch.setattr(StartupDiagnostics, "save_failure", fail_report)
    with pytest.raises(ValueError) as caught:
        main._run_gui()
    assert caught.value is failure
    assert any("OSError" in note for note in caught.value.__notes__)
