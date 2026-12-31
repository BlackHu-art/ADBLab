"""验证 APK 分析沿真实结果路由仅保留一次错误，并保留成功字段。"""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from controllers._app import ADBAppMixin
from controllers._base import _ADBControllerBase
from controllers.action_catalog import ACTION_SIGNALS
from services.tasks.action_results import (
    ActionEnvelope,
    ActionResults,
    capture_action_job,
)


class _APKResultController(ADBAppMixin, _ADBControllerBase):
    def __init__(self, publish):
        self._shutting_down = False
        self.signals = SimpleNamespace(operation_completed=Mock())
        self.log_service = Mock()
        self.action_results = ActionResults(publish)
        self._handler_map = {"parse_apk_info": self._process_parse_apk_info_result}


def _deliver_apk_result(payload):
    events = []
    controller = _APKResultController(events.append)
    job = controller.action_results.run(
        ACTION_SIGNALS["parse_apk_info_requested"], (),
        lambda: capture_action_job("parse_apk_info_async", "fixture.apk"),
    )
    assert job is not None
    envelope = ActionEnvelope({"apk_path": "fixture.apk", **payload}, job)
    controller._handle_async_response("parse_apk_info_async", envelope)
    return controller, events, envelope


@pytest.mark.parametrize("error", [
    "aapt executable not found in PATH",
    "Android resource packaging tool failed\nerror: invalid APK format",
])
def test_apk_analysis_failure_preserves_original_error_once(error):
    controller, events, envelope = _deliver_apk_result({"success": False, "error": error})

    result = events[-1]
    assert result.state == "failed"
    assert len(result.items) == 1
    assert result.items[0].detail == error
    assert result.message == error
    assert len([event for event in events if event.state != "running"]) == 1
    controller.signals.operation_completed.emit.assert_called_once_with("apk_info", False, error)
    controller.log_service.log.assert_not_called()

    previous_count = len(events)
    controller._handle_async_response("parse_apk_info_async", envelope)
    assert len(events) == previous_count
    assert controller.signals.operation_completed.emit.call_count == 1


def test_apk_analysis_failure_without_error_retains_fallback():
    _, events, _ = _deliver_apk_result({"success": False})

    result = events[-1]
    assert result.state == "failed"
    assert result.items[0].detail == "Unknown error"
    assert len([event for event in events if event.state != "running"]) == 1


@pytest.mark.parametrize("output", [
    "", "warning: no manifest", "warning: package: name='org.foreign'",
    "package: name=''", "package: name='bad name'", "package: name='org..bad'",
    "package: name='app'\npackage: name='other'",
    "package: name='com..bad' versionCode='7'\npackage: name='com.demo' versionCode='42'",
])
def test_zero_exit_without_unambiguous_package_fails_once(output):
    controller, events, envelope = _deliver_apk_result({
        "success": True, "output": output, "stderr": "warning",
    })
    controller._handle_async_response("parse_apk_info_async", envelope)
    result, = [event for event in events if event.state != "running"]
    assert result.state == "failed"
    assert "package" in result.message.lower()
    controller.signals.operation_completed.emit.assert_called_once_with(
        "apk_info", False, result.message,
    )


def test_apk_analysis_accepts_package_without_optional_fields():
    output = "warning: optional field unavailable\r\n  package: name='android'\r\n"
    _, events, _ = _deliver_apk_result({"success": True, "output": output})
    assert events[-1].state == "succeeded"
    assert "Package: android" in events[-1].message


@pytest.mark.parametrize(("lines", "expected"), [
    ("native-code: 'arm64-v8a' 'armeabi-v7a' 'x86_64'", "arm64-v8a, armeabi-v7a, x86_64"),
    ("native-code:\t'future-abi' ''\r\n native-code: 'x86'", "future-abi, x86"),
    ("native-code: '' '   '", "None"),
    ("alt-native-code: 'other'", "None"),
])
def test_apk_architectures_keep_order_and_one_completion(lines, expected):
    output = f"package: name='org.example.app'\r\n{lines}\r\nuses-feature: name='feature'"
    controller, events, envelope = _deliver_apk_result({"success": True, "output": output})
    result = events[-1]
    assert result.state == "succeeded" and result.items[0].detail == output
    assert result.message.split("Architectures: ")[1].strip() == expected
    controller._handle_async_response("parse_apk_info_async", envelope)
    assert [event for event in events if event.state != "running"] == [result]
    controller.signals.operation_completed.emit.assert_called_once_with(
        "apk_info", True, result.message,
    )


def test_apk_fields_are_bound_to_real_badging_records():
    raw = "\r\n".join([
        "warning: versionCode='5' versionName='test' sdkVersion:'3'",
        "package: name='org.example.demo' versionCode='42' versionName='1.0'",
        "warning: uses-permission: name='not.real'",
        "warning: uses-feature: name='not.real'",
        "application-label:'Demo's App'",
    ])
    _, events, _ = _deliver_apk_result({"success": True, "output": raw})
    result = events[-1]
    assert result.state == "succeeded" and result.items[0].detail == raw
    for field in ("Version: 1.0 (Code: 42)", "min=N/A", "Permissions: 0 items",
                  "Features: None", "App: Demo's App"):
        assert field in result.message


def test_apk_label_apostrophe_before_space_preserves_following_fields():
    raw = "\n".join([
        "package: name='org.demo' versionName='Kids' edition' versionCode='43'",
        "application-label:'Kids' edition'",
        "application: label='Kids' edition' icon='res/mipmap/app.png'",
    ])
    _, events, _ = _deliver_apk_result({"success": True, "output": raw})
    result = events[-1]
    assert result.state == "succeeded" and result.items[0].detail == raw
    assert "App: Kids' edition" in result.message
    assert "Version: Kids' edition (Code: 43)" in result.message
    assert "Icon: res/mipmap/app.png" in result.message


def test_apk_analysis_success_preserves_fields_and_raw_output():
    output = "\n".join([
        "package: name='org.example.fixture' versionCode='42' versionName='1.2.3' "
        "compileSdkVersion='35' platformBuildVersionName='15'",
        "sdkVersion:'23'",
        "targetSdkVersion:'35'",
        "application-label:'Fixture App'",
        "application: label='Fixture App' icon='res/mipmap/icon.png'",
        "uses-permission: name='android.permission.INTERNET'",
        "uses-permission: name='android.permission.CAMERA'",
        "uses-feature: name='android.hardware.camera'",
        "uses-feature-not-required: name='android.hardware.bluetooth'",
        "native-code: 'arm64-v8a'",
    ])
    controller, events, _ = _deliver_apk_result({"success": True, "output": output})

    result = events[-1]
    assert result.state == "succeeded"
    assert len(result.items) == 1
    assert result.items[0].detail == output
    for field in (
        "App: Fixture App", "Package: org.example.fixture", "Version: 1.2.3 (Code: 42)",
        "SDK: min=23, target=35, compile=35", "Build: 15", "Icon: res/mipmap/icon.png",
        "Permissions: 2 items", "Features: android.hardware.camera, android.hardware.bluetooth",
        "Architectures: arm64-v8a",
    ):
        assert field in result.message
    assert len([event for event in events if event.state != "running"]) == 1
    controller.signals.operation_completed.emit.assert_called_once_with(
        "apk_info", True, result.message,
    )
    controller.log_service.log.assert_not_called()
