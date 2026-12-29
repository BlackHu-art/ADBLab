"""诊断新结果只纵向定位，不横移页面，也不滚动已经隐藏的结果。"""

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtWidgets import QScrollArea, QVBoxLayout, QWidget

from controllers.signals import ADBControllerSignals
from gui.action_feedback import ActionFeedbackPresenter
from gui.widgets.action_result_view import ActionResultView
from services.tasks.action_results import ActionItem, ActionResult, ActionResults, ActionSpec
from tests.ui_geometry_helpers import wait_for_stable_geometry, wait_until

pytestmark = pytest.mark.ui


def test_visible_diagnostic_can_exit_without_a_close_event(tmp_path):
    """事件循环提前结束时，未收起的按钮布局仍须能处理窗口失活与测高。"""
    script = """
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication
from gui.widgets.action_result_view import ActionResultView

app = QApplication([])
view = ActionResultView(diagnostic=True, card=False)
view.show()
app.processEvents()
QTimer.singleShot(0, lambda: app.exit(7))
code = app.exec()
assert code == 7 and view.isVisible()
assert view.copy_button.isVisible() and view.export_button.isVisible()
"""
    result = subprocess.run(
        [sys.executable, "-B", "-X", "faulthandler", "-c", script],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, timeout=30,
        env=dict(os.environ, QT_QPA_PLATFORM="offscreen",
                 XDG_CONFIG_HOME=str(tmp_path), LOCALAPPDATA=str(tmp_path)),
    )
    assert result.returncode == 0, result.stderr.decode(errors="replace")


@pytest.fixture
def reveal_host(qt_application, monkeypatch):
    """保留真实呈现器、结果信号与滚动容器，仅替换业务及文件服务。"""
    frame = QWidget()
    frame.resize(480, 480)
    scroll = QScrollArea(frame)
    scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    layout = QVBoxLayout(frame)
    layout.addWidget(scroll)
    content = QWidget()
    content.setFixedSize(1000, 1600)
    scroll.setWidget(content)
    view = ActionResultView(content, diagnostic=True)
    view.setGeometry(16, 1100, 950, 360)
    task_view = ActionResultView(frame)
    frame._closing = False
    frame.left_panel = SimpleNamespace(
        _apps_tab=SimpleNamespace(diagnostic_results=view, report_artifacts=Mock()),
    )
    frame._task_page = SimpleNamespace(
        action_results=task_view, present_action_result=Mock(),
    )
    signals = ADBControllerSignals()
    frame.adb_controller = SimpleNamespace(
        signals=signals, action_results=ActionResults(signals.action_result_changed.emit),
    )
    frame.run_library = Mock()
    frame.log_service = Mock(diagnostics=SimpleNamespace(entries=[]))
    frame._settings_page = Mock()
    monkeypatch.setattr("gui.action_feedback.show_toast", lambda *_args, **_kwargs: None)
    presenter = ActionFeedbackPresenter(frame)
    frame.show()
    wait_for_stable_geometry(qt_application, (frame, scroll, content))
    yield SimpleNamespace(frame=frame, scroll=scroll, content=content, view=view,
                          presenter=presenter)
    frame.close()


def _publish_diagnostic(host):
    result = ActionResult(
        "cpu-query", ActionSpec("cpuinfo", "apps.diagnostics", "CPU 负载", "text"),
        ("fixture-device",), 1, "succeeded",
        items=(ActionItem("cpu-job", "fixture-device", "设备 1", "succeeded",
                          "CPU fixture\n3%"),),
        finished_at=2,
    )
    host.frame.adb_controller.signals.action_result_changed.emit(result)


@pytest.mark.parametrize("horizontal_position", [0, 80])
def test_new_diagnostic_reveals_vertically_without_moving_page_sideways(
    reveal_host, qt_application, horizontal_position,
):
    host = reveal_host
    bar = host.scroll.horizontalScrollBar()
    assert bar.maximum() > horizontal_position
    bar.setValue(horizontal_position)
    before_x = host.content.mapTo(host.scroll.viewport(), QPoint()).x()
    moved = []
    bar.valueChanged.connect(moved.append)

    _publish_diagnostic(host)
    wait_until(qt_application, lambda: host.scroll.verticalScrollBar().value() > 0)

    assert host.view.output.toPlainText() == "CPU fixture\n3%"
    assert bar.value() == horizontal_position
    assert moved == [], "结果定位不能短暂横移再复位"
    assert host.content.mapTo(host.scroll.viewport(), QPoint()).x() == before_x
    center = host.view.mapTo(host.scroll.viewport(), host.view.rect().center())
    assert 0 <= center.y() < host.scroll.viewport().height()


def test_hidden_diagnostic_does_not_scroll_when_queued_reveal_runs(reveal_host, qt_application):
    host = reveal_host
    _publish_diagnostic(host)
    host.view.hide()
    qt_application.processEvents()

    assert host.scroll.horizontalScrollBar().value() == 0
    assert host.scroll.verticalScrollBar().value() == 0
