from __future__ import annotations

import gc
import warnings
import weakref
from dataclasses import dataclass

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QMargins, QSize, QTimer, SignalInstance
from PySide6.QtGui import QFont, QResizeEvent, QWindow
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QGridLayout, QWidget
from shiboken6 import isValid

from gui.widgets import responsive_layout
from gui.widgets.responsive_controller import (
    ReflowReason,
    ResponsiveCoordinator,
    ResponsiveGridBinding,
)
from gui.widgets.responsive_layout import (
    GridMode,
    GridPlacement,
    ItemMetric,
    LayoutContext,
    WidthPolicy,
    choose_grid_plan,
    row_major_mode,
    span_tail_mode,
)
from tests.ui_geometry_helpers import wait_until


class FakeTarget:
    def __init__(self, candidates, conservative, *, after_apply=None):
        self.candidates = list(candidates)
        self.conservative = conservative
        self.after_apply = after_apply
        self.applied = []
        self.plan_calls = 0

    def responsive_context(self):
        return LayoutContext(320, 200, False, ("Sans", 12.0), 1)

    def responsive_plan(self, context):
        del context
        index = min(self.plan_calls, len(self.candidates) - 1)
        self.plan_calls += 1
        return self.candidates[index]

    def conservative_responsive_plan(self, context):
        del context
        return self.conservative

    def apply_responsive_plan(self, plan):
        self.applied.append(plan)
        if self.after_apply is not None:
            self.after_apply(len(self.applied))


class ResizeEchoTarget:
    """记录每代真实采用的最终宽度，模拟用户连续拖动顶层窗口。"""

    def __init__(self):
        self.width = 900
        self.applied = []

    def responsive_context(self):
        return LayoutContext(self.width, 200, False, ("Sans", 12.0), 1)

    def responsive_plan(self, context):
        return context.width

    def conservative_responsive_plan(self, context):
        return context.width

    def apply_responsive_plan(self, plan):
        self.applied.append(plan)


@dataclass(frozen=True)
class HeightFeedbackPlan:
    width: int
    height: int

    @property
    def fingerprint(self):
        return self.width, self.height

    @property
    def settling_fingerprint(self):
        return (self.width,)


class HeightFeedbackTarget(FakeTarget):
    requires_settling_barrier = True

    def __init__(self):
        super().__init__([], None)
        self.width = 320
        self.height = 200
        self.synchronized = []

    def responsive_context(self):
        return LayoutContext(self.width, self.height, False, ("Sans", 12.0), 1)

    def responsive_plan(self, context):
        self.plan_calls += 1
        return HeightFeedbackPlan(context.width, context.height)

    def conservative_responsive_plan(self, context):
        return HeightFeedbackPlan(context.width, context.height)

    def synchronize_responsive_plan(self, plan):
        self.synchronized.append(plan)


class MetricWidget(QWidget):
    def __init__(self, minimum_width: int, preferred_width: int, *, minimum: int = 0):
        super().__init__()
        self.minimum_hint_width = minimum_width
        self.preferred_hint_width = preferred_width
        self.setMinimumWidth(minimum)

    def minimumSizeHint(self):
        return QSize(self.minimum_hint_width, 20)

    def sizeHint(self):
        return QSize(self.preferred_hint_width, 24)


class RecordingBinding(ResponsiveGridBinding):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.applied_modes = []

    def apply_responsive_plan(self, plan):
        super().apply_responsive_plan(plan)
        self.applied_modes.append(plan.mode.name)


def test_span_tail_plan_uses_full_second_row_and_real_width():
    metrics = tuple(ItemMetric(80, 100, WidthPolicy.NATURAL) for _ in range(3))
    context = LayoutContext(210, 100, False, ("Sans", 12.0), 1)

    plan = choose_grid_plan(
        metrics,
        [
            span_tail_mode("three", 3, 0),
            span_tail_mode("two", 2, 1),
            row_major_mode("one", 1, 2),
        ],
        210,
        QMargins(0, 0, 0, 0),
        6,
        context.fingerprint,
    )

    assert plan.mode.name == "two"
    assert plan.placements[-1].column_span == 2
    assert plan.required_width == 166


def test_paired_modes_keep_every_label_next_to_its_field():
    """paired_mode 必须显式保证所有 label-field 在 3/2/1 组布局中相邻。"""

    paired_mode = getattr(responsive_layout, "paired_mode", None)
    assert callable(paired_mode), "paired_mode must be a public planner constructor"
    metrics = tuple(ItemMetric(30, 30, WidthPolicy.NATURAL) for _ in range(12))
    modes = (
        paired_mode("three", 3, 0),
        paired_mode("two", 2, 1),
        paired_mode("one", 1, 2),
    )

    for width, expected_name in ((220, "three"), (150, "two"), (70, "one")):
        plan = choose_grid_plan(metrics, modes, width, QMargins(), 4, (width,))
        assert plan.mode.name == expected_name
        positions = {placement.item_index: placement for placement in plan.placements}
        for label_index in range(0, len(metrics), 2):
            label = positions[label_index]
            field = positions[label_index + 1]
            assert label.row == field.row
            assert field.column == label.column + 1


def test_shrinkable_binding_does_not_use_dynamic_preferred_width(qt_application):
    """SHRINKABLE 的布局度量不得随当前文本造成的 sizeHint 漂移。"""

    container = QWidget()
    layout = QGridLayout(container)
    widget = MetricWidget(42, 80)
    coordinator = ResponsiveCoordinator()
    binding = ResponsiveGridBinding(
        container,
        layout,
        (widget,),
        (WidthPolicy.SHRINKABLE,),
        (row_major_mode("one", 1, 0),),
        coordinator,
        context_provider=lambda _container: LayoutContext(240, 80, False, ("Sans", 12.0), 1),
    )
    container.resize(240, 80)
    first = binding.responsive_plan(binding.responsive_context())

    widget.preferred_hint_width = 900
    second = binding.responsive_plan(binding.responsive_context())

    assert first.metrics == second.metrics
    assert first.required_width == second.required_width
    container.close()


def test_plan_distributes_spanning_item_deficit_across_covered_columns():
    mode = GridMode(
        name="spanning",
        columns=2,
        conservatism_rank=0,
        placements=(
            GridPlacement(0, 0, 0),
            GridPlacement(1, 1, 0, column_span=2),
        ),
        column_stretches=(1, 1),
        row_stretches=(0, 0),
    )

    plan = choose_grid_plan(
        (
            ItemMetric(50, 50, WidthPolicy.NATURAL),
            ItemMetric(130, 130, WidthPolicy.NATURAL),
        ),
        [mode],
        130,
        QMargins(),
        6,
        ("context",),
    )

    assert plan.column_widths == (87, 37)
    assert plan.required_width == 130


def test_plan_equalizes_declared_column_groups_after_span_constraints():
    mode = GridMode(
        name="aligned-pairs",
        columns=6,
        conservatism_rank=0,
        placements=(
            GridPlacement(0, 0, 0),
            GridPlacement(1, 0, 1),
            GridPlacement(2, 0, 2),
            GridPlacement(3, 0, 3),
            GridPlacement(4, 0, 4, column_span=2),
        ),
        column_stretches=(0, 1, 0, 1, 0, 1),
        equal_column_groups=((0, 2, 4), (1, 3, 5)),
    )

    plan = choose_grid_plan(
        (
            ItemMetric(68, 68, WidthPolicy.NATURAL),
            ItemMetric(102, 102, WidthPolicy.SHRINKABLE),
            ItemMetric(68, 68, WidthPolicy.NATURAL),
            ItemMetric(84, 84, WidthPolicy.SHRINKABLE),
            ItemMetric(90, 90, WidthPolicy.WRAPPING),
        ),
        (mode,),
        600,
        QMargins(),
        6,
        ("aligned",),
    )

    assert plan.column_widths == (68, 102, 68, 102, 68, 102)
    assert plan.required_width == 540


@pytest.mark.parametrize(
    ("column_stretches", "minimum_width", "expected_widths"),
    [
        ((3, 1), 40, (30, 10)),
        ((3, 1), 41, (31, 10)),
        ((3, 0, 1), 41, (31, 0, 10)),
        ((0, 0), 5, (3, 2)),
    ],
)
def test_plan_distributes_span_deficit_by_positive_column_weights(
    column_stretches,
    minimum_width,
    expected_widths,
):
    mode = GridMode(
        name="weighted",
        columns=len(column_stretches),
        conservatism_rank=0,
        placements=(GridPlacement(0, 0, 0, column_span=len(column_stretches)),),
        column_stretches=column_stretches,
        row_stretches=(0,),
    )

    plan = choose_grid_plan(
        (ItemMetric(minimum_width, minimum_width, WidthPolicy.NATURAL),),
        (mode,),
        minimum_width,
        QMargins(),
        0,
        ("weighted",),
    )

    assert plan.column_widths == expected_widths


def test_plan_orders_modes_by_strict_conservatism_rank_and_fingerprints_all_inputs():
    metrics = tuple(ItemMetric(80, 100, WidthPolicy.NATURAL) for _ in range(3))
    modes = [span_tail_mode("two", 2, 0), row_major_mode("one", 1, 1)]

    first = choose_grid_plan(metrics, modes, 210, QMargins(1, 2, 3, 4), 6, ("first",))
    second = choose_grid_plan(metrics, modes, 210, QMargins(1, 2, 3, 4), 6, ("second",))

    assert first.mode.name == "two"
    assert first.fingerprint != second.fingerprint
    assert first.fingerprint == (
        ("first",),
        210,
        (1, 2, 3, 4),
        6,
        tuple(metric.fingerprint for metric in metrics),
        first.mode.fingerprint,
        tuple(placement.fingerprint for placement in first.placements),
        first.column_widths,
        first.column_stretches,
        first.row_stretches,
        first.overflow_required,
    )


def test_plan_reports_fit_and_minimum_column_overflow():
    metrics = tuple(ItemMetric(80, 100, WidthPolicy.NATURAL) for _ in range(3))
    modes = (
        row_major_mode("three", 3, 0),
        span_tail_mode("two", 2, 1),
        row_major_mode("one", 1, 2),
    )

    fitting = choose_grid_plan(metrics, modes, 166, QMargins(), 6, ("fit",))
    overflowing = choose_grid_plan(metrics, modes, 79, QMargins(), 6, ("overflow",))

    assert fitting.mode.name == "two"
    assert fitting.conservatism_rank == 1
    assert fitting.overflow_required is False
    assert fitting.fingerprint[-1] is False
    assert overflowing.mode.name == "one"
    assert overflowing.conservatism_rank == 2
    assert overflowing.required_width == 80
    assert overflowing.overflow_required is True
    assert overflowing.fingerprint[-1] is True


@pytest.mark.parametrize(
    ("modes", "message"),
    [
        ([], "modes"),
        (
            [
                GridMode(
                    "bad-stretch",
                    2,
                    0,
                    column_stretches=(1,),
                )
            ],
            "column_stretches",
        ),
        (
            [
                GridMode(
                    "out-of-bounds",
                    2,
                    0,
                    placements=(GridPlacement(0, 0, 1, column_span=2),),
                )
            ],
            "bounds",
        ),
        (
            [
                GridMode(
                    "repeated-equal-column",
                    2,
                    0,
                    equal_column_groups=((0, 1), (1, 0)),
                )
            ],
            "equal_column_groups",
        ),
        (
            [
                GridMode(
                    "unequal-stretch-column-group",
                    2,
                    0,
                    column_stretches=(1, 2),
                    equal_column_groups=((0, 1),),
                )
            ],
            "matching column_stretches",
        ),
        (
            [row_major_mode("first", 1, 0), row_major_mode("duplicate", 1, 0)],
            "conservatism_rank",
        ),
        (
            [row_major_mode("narrow", 1, 0), row_major_mode("wide", 2, 1)],
            "wide.*narrow",
        ),
        (
            [row_major_mode("wide", 2, 0), row_major_mode("narrow", 1, 2)],
            "conservatism_rank",
        ),
    ],
)
def test_plan_rejects_invalid_mode_definitions(modes, message):
    with pytest.raises(ValueError, match=message):
        choose_grid_plan(
            (ItemMetric(20, 30, WidthPolicy.NATURAL),),
            modes,
            100,
            QMargins(),
            0,
            ("context",),
        )


def test_binding_rejects_reversed_modes_before_context_provider_runs(qt_application):
    container = QWidget()
    layout = QGridLayout(container)
    widget = MetricWidget(40, 60)
    provider_calls = []

    with pytest.raises(ValueError, match="wide.*narrow"):
        ResponsiveGridBinding(
            container,
            layout,
            (widget,),
            (WidthPolicy.NATURAL,),
            (
                row_major_mode("narrow", 1, 0),
                row_major_mode("wide", 2, 1),
            ),
            ResponsiveCoordinator(),
            context_provider=lambda current: provider_calls.append(current),
        )

    assert provider_calls == []


def test_coordinator_coalesces_external_burst_and_forces_conservative_third_plan(
    qt_application,
):
    target = FakeTarget(candidates=["A", "B", "C"], conservative="D")
    coordinator = ResponsiveCoordinator()
    coordinator.register(target)

    coordinator.request_reflow(ReflowReason.RESIZE)
    coordinator.request_reflow(ReflowReason.FONT)
    wait_until(qt_application, lambda: coordinator.diagnostics.stable)

    assert target.applied == ["A", "B", "D"]
    assert coordinator.diagnostics.generation == 1
    assert coordinator.diagnostics.rounds == 3
    assert coordinator.diagnostics.fallback_reason == "round_limit"
    assert target.plan_calls == 4
    assert coordinator.diagnostics.reasons == (
        ReflowReason.RESIZE,
        ReflowReason.FONT,
    )


def test_coordinator_fallback_only_conservatizes_targets_that_are_still_changing(
    qt_application,
):
    """一个目标达到轮次上限时，不得把同批稳定目标一起降到最保守模式。"""

    unstable = FakeTarget(candidates=["A", "B", "C"], conservative="D")
    stable = FakeTarget(candidates=["S", "S", "S"], conservative="T")
    coordinator = ResponsiveCoordinator()
    coordinator.register(unstable)
    coordinator.register(stable)

    coordinator.request_reflow(ReflowReason.EXPLICIT)
    wait_until(qt_application, lambda: coordinator.diagnostics.stable)

    assert unstable.applied == ["A", "B", "D"]
    assert stable.applied == ["S", "S", "S"]
    assert "T" not in stable.applied
    assert coordinator.diagnostics.fallback_reason == "round_limit"


def test_resize_drag_coalesces_interleaved_events_and_applies_only_final_width(
    qt_application,
):
    """真实拖动会在 resize 之间处理事件，仍只能在尾沿提交一次最终布局。"""

    target = ResizeEchoTarget()
    coordinator = ResponsiveCoordinator()
    coordinator.register(target)

    for width in (880, 840, 800, 760):
        target.width = width
        coordinator.request_reflow(ReflowReason.RESIZE)
        qt_application.processEvents()
        QTest.qWait(5)

    wait_until(
        qt_application,
        lambda: coordinator.diagnostics.stable and coordinator.diagnostics.generation >= 1,
    )

    assert coordinator.diagnostics.generation == 1
    assert target.applied == [760]


def test_coordinator_fallback_locks_a_to_b_to_a_oscillation(qt_application):
    target = FakeTarget(candidates=["A", "B", "A"], conservative="D")
    coordinator = ResponsiveCoordinator()
    coordinator.register(target)

    coordinator.request_reflow(ReflowReason.EXPLICIT)
    wait_until(qt_application, lambda: coordinator.diagnostics.stable)

    assert target.applied == ["A", "B", "D"]
    assert coordinator.diagnostics.rounds == 3
    assert coordinator.diagnostics.fallback_reason == "oscillation"
    assert target.plan_calls == 4


def test_external_reasons_during_settling_create_one_followup_generation(qt_application):
    coordinator = ResponsiveCoordinator()

    def request_burst(apply_count):
        if apply_count == 1:
            coordinator.request_reflow(ReflowReason.RESIZE)
            coordinator.request_reflow(ReflowReason.FONT)

    target = FakeTarget(candidates=["A"], conservative="D", after_apply=request_burst)
    coordinator.register(target)

    coordinator.request_reflow(ReflowReason.EXPLICIT)
    wait_until(
        qt_application,
        lambda: coordinator.diagnostics.stable and coordinator.diagnostics.generation == 2,
    )

    assert target.applied == ["A", "A"]
    assert coordinator.diagnostics.generation == 2
    assert coordinator.diagnostics.reasons == (
        ReflowReason.RESIZE,
        ReflowReason.FONT,
    )


def test_internal_layout_request_during_settling_does_not_create_generation(qt_application):
    coordinator = ResponsiveCoordinator()

    def request_layout(apply_count):
        if apply_count == 1:
            coordinator.request_reflow(ReflowReason.LAYOUT_REQUEST)

    target = FakeTarget(candidates=["A"], conservative="D", after_apply=request_layout)
    coordinator.register(target)

    coordinator.request_reflow(ReflowReason.RESIZE)
    wait_until(qt_application, lambda: coordinator.diagnostics.stable)

    assert coordinator.diagnostics.generation == 1
    assert target.applied == ["A"]


def test_settle_now_applies_pending_generation_before_timers_run(qt_application):
    """首次可见边界必须同步落实计划，不能等防抖或排定定时器。"""

    target = ResizeEchoTarget()
    coordinator = ResponsiveCoordinator()
    coordinator.register(target)

    coordinator.request_reflow(ReflowReason.RESIZE)
    assert coordinator.diagnostics.stable is False

    assert coordinator.settle_now() is True

    assert target.applied == [900]
    assert coordinator.diagnostics.generation == 1
    del qt_application


def test_settle_now_closes_finishing_window_and_keeps_coordinator_usable(qt_application):
    """收尾窗口内同步落实要主动关闭窗口，且不能让协调器永久停摆。"""

    target = ResizeEchoTarget()
    coordinator = ResponsiveCoordinator()
    coordinator.register(target)

    coordinator.request_reflow(ReflowReason.EXPLICIT)
    wait_until(qt_application, lambda: bool(target.applied))
    # 复现 1ms 收尾窗口：0ms 复核轮次与收尾定时器此时都还没有执行。
    coordinator._finish_generation(coordinator.diagnostics.generation)
    assert coordinator._finishing is True

    target.width = 700
    assert coordinator.settle_now() is True

    assert coordinator._finishing is False
    assert target.applied[-1] == 700
    assert coordinator.diagnostics.generation == 2

    wait_until(qt_application, lambda: coordinator.diagnostics.stable)
    coordinator.request_reflow(ReflowReason.EXPLICIT)
    wait_until(
        qt_application,
        lambda: coordinator.diagnostics.stable and coordinator.diagnostics.generation == 3,
    )
    assert target.applied[-1] == 700


def test_settle_now_defers_when_called_during_apply(qt_application):
    """apply 过程中重入 settle_now 只排下一批原因，不重入计划落实。"""

    coordinator = ResponsiveCoordinator()
    results = []

    def during_apply(apply_count):
        # 只在首轮 apply 内重入：真实调用点不会在每次落实计划时都请求一次。
        if apply_count == 1:
            results.append(coordinator.settle_now())

    target = FakeTarget(candidates=["A"], conservative="D", after_apply=during_apply)
    coordinator.register(target)

    coordinator.request_reflow(ReflowReason.EXPLICIT)
    wait_until(
        qt_application,
        lambda: coordinator.diagnostics.stable and coordinator.diagnostics.generation == 2,
    )

    assert results == [False]
    assert target.applied == ["A", "A"]


@pytest.mark.parametrize("queued_reason", [None, ReflowReason.EXPLICIT, ReflowReason.RESIZE])
def test_geometry_transition_defers_existing_and_new_work_until_resume(
    qt_application, queued_reason,
):
    """高度过渡必须暂停已排队及防抖中的规划，结束后一次处理全部真实变更。"""
    target = FakeTarget(candidates=["A"], conservative="D")
    coordinator = ResponsiveCoordinator()
    coordinator.register(target)
    if queued_reason is not None:
        coordinator.request_reflow(queued_reason)

    coordinator.set_geometry_transition_active(True)
    coordinator.set_geometry_transition_active(True)
    for reason in (ReflowReason.FONT, ReflowReason.THEME, ReflowReason.RESIZE):
        coordinator.request_reflow(reason)
    assert coordinator.settle_now(ReflowReason.SCREEN) is False
    # 等待超过防抖窗口，验证原先排定的回调和同步 settle 都不能绕过暂停。
    QTest.qWait(coordinator.RESIZE_DEBOUNCE_MS + 20)
    assert target.plan_calls == 0
    assert target.applied == []

    coordinator.set_geometry_transition_active(False)
    coordinator.set_geometry_transition_active(False)
    wait_until(qt_application, lambda: coordinator.diagnostics.stable and bool(target.applied))

    assert target.applied == ["A"]
    assert coordinator.diagnostics.fallback_reason is None
    expected_reasons = {ReflowReason.FONT, ReflowReason.THEME, ReflowReason.RESIZE,
                        ReflowReason.SCREEN}
    if queued_reason is not None:
        expected_reasons.add(queued_reason)
    assert expected_reasons <= set(coordinator.diagnostics.reasons)
    generation = coordinator.diagnostics.generation
    coordinator.set_geometry_transition_active(False)
    QTest.qWait(coordinator.RESIZE_DEBOUNCE_MS + 20)
    assert coordinator.diagnostics.generation == generation
    assert target.applied == ["A"]


def test_geometry_transition_preserves_finishing_and_pending_reasons(qt_application):
    """上一代的收尾定时器不能穿透暂停，已排入下一代的原因也不能丢失。"""
    target = FakeTarget(candidates=["A"], conservative="D")
    coordinator = ResponsiveCoordinator()
    coordinator.register(target)
    assert coordinator.settle_now(ReflowReason.EXPLICIT) is True
    coordinator._finish_generation(coordinator.diagnostics.generation)
    coordinator.request_reflow(ReflowReason.FONT)
    planned = target.plan_calls
    applied = tuple(target.applied)

    coordinator.set_geometry_transition_active(True)
    coordinator.request_reflow(ReflowReason.RESIZE)
    coordinator.request_reflow(ReflowReason.THEME)
    QTest.qWait(coordinator.RESIZE_DEBOUNCE_MS + 20)
    assert target.plan_calls == planned
    assert tuple(target.applied) == applied

    coordinator.set_geometry_transition_active(False)
    wait_until(qt_application, lambda: coordinator.diagnostics.stable)

    assert target.applied == [*applied, "A"]
    assert {ReflowReason.FONT, ReflowReason.RESIZE, ReflowReason.THEME} <= set(
        coordinator.diagnostics.reasons,
    )
    assert coordinator.diagnostics.fallback_reason is None
    coordinator.request_reflow(ReflowReason.EXPLICIT)
    wait_until(qt_application, lambda: coordinator.diagnostics.stable)
    assert target.applied == [*applied, "A", "A"]


def test_geometry_transition_buffers_top_level_font_theme_and_resize_events(qt_application):
    """真实顶层事件经过统一暂停入口，恢复后仍重新计算变化后的布局。"""
    window = QWidget()
    target = FakeTarget(candidates=["A"], conservative="D")
    coordinator = ResponsiveCoordinator()
    coordinator.register(target)
    coordinator.attach_top_level(window)
    coordinator.set_geometry_transition_active(True)
    for event_type in (QEvent.Type.FontChange, QEvent.Type.ThemeChange, QEvent.Type.LayoutRequest):
        QCoreApplication.sendEvent(window, QEvent(event_type))
    QCoreApplication.sendEvent(window, QResizeEvent(QSize(500, 300), QSize(400, 300)))
    QTest.qWait(coordinator.RESIZE_DEBOUNCE_MS + 20)
    assert target.plan_calls == 0
    assert target.applied == []

    coordinator.set_geometry_transition_active(False)
    wait_until(qt_application, lambda: coordinator.diagnostics.stable and bool(target.applied))

    assert target.applied == ["A"]
    assert {ReflowReason.FONT, ReflowReason.THEME, ReflowReason.LAYOUT_REQUEST,
            ReflowReason.RESIZE} <= set(coordinator.diagnostics.reasons)
    coordinator.detach_top_level(window)
    window.close()


@pytest.mark.parametrize("height_changed", [False, True])
def test_geometry_transition_unchanged_layout_resumes_with_one_probe_no_apply(
    qt_application, height_changed,
):
    """只有高度反馈时终点只复核一次，不能再落实网格或等待滚动条屏障。"""
    target = HeightFeedbackTarget()
    coordinator = ResponsiveCoordinator()
    coordinator.register(target)
    coordinator.request_reflow(ReflowReason.EXPLICIT)
    wait_until(qt_application, lambda: coordinator.diagnostics.stable)
    initial_calls = target.plan_calls

    for cycle in range(2):
        coordinator.set_geometry_transition_active(True)
        coordinator.set_geometry_transition_active(True)
        coordinator.request_reflow(ReflowReason.LAYOUT_REQUEST)
        if height_changed:
            target.height += 20
        coordinator.set_geometry_transition_active(False)
        wait_until(qt_application, lambda: coordinator.diagnostics.stable)

        assert len(target.applied) == 1
        assert target.plan_calls == initial_calls + cycle + 1
        assert len(target.synchronized) == (cycle + 1 if height_changed else 0)
        assert coordinator.diagnostics.rounds == 0
        assert coordinator.diagnostics.fallback_reason is None
    if height_changed:
        assert target.synchronized[-1].height == target.height


@pytest.mark.parametrize("reason", [
    ReflowReason.RESIZE, ReflowReason.FONT, ReflowReason.EXPLICIT,
])
def test_geometry_transition_late_layout_feedback_does_not_restart_generation(
    qt_application, monkeypatch, reason,
):
    """终点的迟到布局反馈不应重启整代规划，但真实变更不能被反馈标记过滤。"""
    window = QWidget()
    target = HeightFeedbackTarget()
    coordinator = ResponsiveCoordinator()
    coordinator.register(target)
    coordinator.attach_top_level(window)
    coordinator.request_reflow(ReflowReason.EXPLICIT)
    wait_until(qt_application, lambda: coordinator.diagnostics.stable)
    initial_calls = target.plan_calls
    coordinator.set_geometry_transition_active(True)
    coordinator.request_reflow(ReflowReason.LAYOUT_REQUEST)
    target.height += 20
    # 精确推进一次恢复轮次，避免人工提前执行后残留另一份 0ms 回调。
    with monkeypatch.context() as scheduling:
        scheduling.setattr(coordinator, "_schedule_round", lambda _generation: None)
        coordinator.set_geometry_transition_active(False)
        generation = coordinator.diagnostics.generation
        coordinator._run_round(generation)
    coordinator._finalize_generation(generation)
    assert coordinator.diagnostics.stable

    # 终点几何可在 1ms 收尾后、低优先级反馈清理前才传播到顶层。
    QCoreApplication.sendEvent(window, QEvent(QEvent.Type.LayoutRequest))
    assert coordinator.diagnostics.generation == generation
    assert coordinator.diagnostics.stable
    assert target.plan_calls == initial_calls + 1
    assert len(target.applied) == 1

    target.width = 280
    if reason is ReflowReason.RESIZE:
        QCoreApplication.sendEvent(window, QResizeEvent(QSize(280, 200), QSize(320, 200)))
    elif reason is ReflowReason.FONT:
        QCoreApplication.sendEvent(window, QEvent(QEvent.Type.FontChange))
    else:
        coordinator.request_reflow(reason)
    wait_until(qt_application, lambda: coordinator.diagnostics.stable)
    assert coordinator.diagnostics.generation == generation + 1
    assert reason in coordinator.diagnostics.reasons
    assert len(target.applied) == 2
    assert target.applied[-1].width == 280

    # 清理后新的布局请求仍是合法外部输入，不能永久被抑制。
    qt_application.processEvents()
    QCoreApplication.sendEvent(window, QEvent(QEvent.Type.LayoutRequest))
    wait_until(qt_application, lambda: coordinator.diagnostics.stable)
    assert coordinator.diagnostics.generation == generation + 2
    coordinator.detach_top_level(window)
    window.close()


@pytest.mark.parametrize("reason", [
    ReflowReason.EXPLICIT, ReflowReason.FONT, ReflowReason.THEME, ReflowReason.RESIZE,
])
@pytest.mark.parametrize("late", [False, True])
def test_geometry_transition_real_reflow_reason_keeps_normal_convergence(
    qt_application, reason, late,
):
    """真实变更在恢复前或首轮前到达，都不得被高度优化吞掉。"""
    target = HeightFeedbackTarget()
    coordinator = ResponsiveCoordinator()
    coordinator.register(target)
    coordinator.request_reflow(ReflowReason.EXPLICIT)
    wait_until(qt_application, lambda: coordinator.diagnostics.stable)
    coordinator.set_geometry_transition_active(True)
    coordinator.request_reflow(ReflowReason.LAYOUT_REQUEST)
    if not late:
        coordinator.request_reflow(reason)
    coordinator.set_geometry_transition_active(False)
    if late:
        coordinator.request_reflow(reason)
    wait_until(qt_application, lambda: coordinator.diagnostics.stable)

    assert len(target.applied) == 2
    assert reason in coordinator.diagnostics.reasons
    assert coordinator.diagnostics.rounds == 1


@pytest.mark.parametrize("change", ["width", "added", "removed", "reregistered", "cannot_sync"])
def test_geometry_transition_changed_target_or_plan_keeps_normal_convergence(
    qt_application, monkeypatch, change,
):
    """目标集合、水平输入变化或无法同步高度时，必须回到正常布局流程。"""
    target = HeightFeedbackTarget()
    companion = HeightFeedbackTarget()
    coordinator = ResponsiveCoordinator()
    coordinator.register(target)
    if change == "removed":
        coordinator.register(companion)
    coordinator.request_reflow(ReflowReason.EXPLICIT)
    wait_until(qt_application, lambda: coordinator.diagnostics.stable)
    coordinator.set_geometry_transition_active(True)
    coordinator.request_reflow(ReflowReason.LAYOUT_REQUEST)
    if change == "width":
        target.width = 280
    elif change == "added":
        coordinator.register(companion)
    elif change == "removed":
        coordinator.unregister(companion)
    elif change == "reregistered":
        coordinator.unregister(target)
        coordinator.register(target)
    else:
        target.height += 20
        monkeypatch.setattr(target, "synchronize_responsive_plan", None)
    coordinator.set_geometry_transition_active(False)
    wait_until(qt_application, lambda: coordinator.diagnostics.stable)

    assert len(target.applied) == 2
    assert target.applied[-1].width == target.width
    assert target.applied[-1].height == target.height
    if change == "added":
        assert len(companion.applied) == 1
    assert coordinator.diagnostics.rounds == 1


def test_geometry_transition_sync_settle_invalidates_height_only_resume(qt_application):
    """恢复后首轮之前的同步布局入口仍须落实计划，不继承高度专用快捷路径。"""
    target = HeightFeedbackTarget()
    coordinator = ResponsiveCoordinator()
    coordinator.register(target)
    coordinator.request_reflow(ReflowReason.EXPLICIT)
    wait_until(qt_application, lambda: coordinator.diagnostics.stable)
    coordinator.set_geometry_transition_active(True)
    coordinator.request_reflow(ReflowReason.LAYOUT_REQUEST)
    coordinator.set_geometry_transition_active(False)

    assert coordinator.settle_now(ReflowReason.EXPLICIT) is True
    assert len(target.applied) == 2
    wait_until(qt_application, lambda: coordinator.diagnostics.stable)


def test_geometry_transition_fallback_baseline_is_not_reused(qt_application):
    target = FakeTarget(["A", "B", "A"], "D")
    coordinator = ResponsiveCoordinator()
    coordinator.register(target)
    coordinator.request_reflow(ReflowReason.EXPLICIT)
    wait_until(qt_application, lambda: coordinator.diagnostics.stable)
    assert coordinator.diagnostics.fallback_reason is not None
    applied = list(target.applied)
    target.candidates = ["D"]
    coordinator.set_geometry_transition_active(True)
    coordinator.request_reflow(ReflowReason.LAYOUT_REQUEST)
    coordinator.set_geometry_transition_active(False)
    wait_until(qt_application, lambda: coordinator.diagnostics.stable)

    assert target.applied == [*applied, "D"]
    assert coordinator.diagnostics.fallback_reason is None


def test_geometry_transition_restarted_before_resume_probe_discards_stale_baseline(
    qt_application,
):
    target = HeightFeedbackTarget()
    coordinator = ResponsiveCoordinator()
    coordinator.register(target)
    coordinator.request_reflow(ReflowReason.EXPLICIT)
    wait_until(qt_application, lambda: coordinator.diagnostics.stable)
    coordinator.set_geometry_transition_active(True)
    coordinator.request_reflow(ReflowReason.LAYOUT_REQUEST)
    coordinator.set_geometry_transition_active(False)
    coordinator.set_geometry_transition_active(True)
    QTest.qWait(20)
    assert len(target.applied) == 1
    coordinator.set_geometry_transition_active(False)
    wait_until(qt_application, lambda: coordinator.diagnostics.stable)

    assert len(target.applied) == 2
    assert coordinator.diagnostics.rounds == 1



def test_real_binding_queued_layout_request_does_not_start_extra_generation(qt_application):
    container = QWidget()
    container.resize(200, 100)
    layout = QGridLayout(container)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(0)
    widgets = tuple(MetricWidget(40, 60) for _index in range(3))
    provider_calls = []
    coordinator = ResponsiveCoordinator()
    binding = RecordingBinding(
        container,
        layout,
        widgets,
        (WidthPolicy.NATURAL,) * 3,
        (span_tail_mode("two", 2, 0), row_major_mode("one", 1, 1)),
        coordinator,
        context_provider=lambda current: (
            provider_calls.append(current)
            or LayoutContext(current.width(), current.height(), False, ("Sans", 12.0), 1)
        ),
    )
    container.show()
    wait_until(qt_application, container.isVisible)
    coordinator.attach_top_level(container)
    initial_generation = coordinator.diagnostics.generation

    coordinator.request_reflow(ReflowReason.EXPLICIT)
    wait_until(qt_application, lambda: coordinator.diagnostics.stable)
    drained = []
    QTimer.singleShot(0, lambda: drained.append(True))
    wait_until(qt_application, lambda: bool(drained) and coordinator.diagnostics.stable)

    assert coordinator.diagnostics.generation == initial_generation + 1
    assert coordinator.diagnostics.rounds == 1
    assert binding.applied_modes == ["two"]
    assert len(provider_calls) == 2


def test_real_binding_forces_third_round_fallback_and_one_readonly_verify(qt_application):
    container = QWidget()
    container.resize(200, 100)
    layout = QGridLayout(container)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(0)
    widgets = tuple(MetricWidget(40, 60) for _index in range(3))
    style_generations = []

    def changing_context(current):
        style_generation = len(style_generations) + 1
        style_generations.append(style_generation)
        return LayoutContext(
            current.width(), current.height(), False, ("Sans", 12.0), style_generation
        )

    coordinator = ResponsiveCoordinator()
    binding = RecordingBinding(
        container,
        layout,
        widgets,
        (WidthPolicy.NATURAL,) * 3,
        (span_tail_mode("two", 2, 0), row_major_mode("one", 1, 1)),
        coordinator,
        context_provider=changing_context,
    )
    container.show()
    wait_until(qt_application, container.isVisible)
    coordinator.attach_top_level(container)

    coordinator.request_reflow(ReflowReason.EXPLICIT)
    wait_until(qt_application, lambda: coordinator.diagnostics.stable)
    drained = []
    QTimer.singleShot(0, lambda: drained.append(True))
    wait_until(qt_application, lambda: bool(drained) and coordinator.diagnostics.stable)

    assert coordinator.diagnostics.generation == 1
    assert coordinator.diagnostics.rounds == 3
    assert coordinator.diagnostics.fallback_reason == "round_limit"
    assert binding.applied_modes == ["two", "two", "one"]
    assert style_generations == [1, 2, 3, 4]
    assert binding.applied_plan.mode.name == "one"


def test_height_only_settling_snapshot_does_not_consume_an_apply_round(qt_application):
    """行高反馈只同步只读快照，后续真实宽度变化仍可在本代正常应用。"""

    container = QWidget()
    container.resize(200, 100)
    layout = QGridLayout(container)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(0)
    widgets = tuple(MetricWidget(40, 60) for _index in range(3))
    contexts = [(200, 100), (200, 120), (220, 120), (220, 120)]
    context_calls = []

    def settling_context(_current):
        index = min(len(context_calls), len(contexts) - 1)
        width, height = contexts[index]
        context_calls.append((width, height))
        return LayoutContext(width, height, False, ("Sans", 12.0), 1)

    coordinator = ResponsiveCoordinator()
    binding = RecordingBinding(
        container,
        layout,
        widgets,
        (WidthPolicy.NATURAL,) * 3,
        (span_tail_mode("two", 2, 0), row_major_mode("one", 1, 1)),
        coordinator,
        context_provider=settling_context,
        use_provided_geometry=True,
    )

    coordinator.request_reflow(ReflowReason.RESIZE)
    wait_until(qt_application, lambda: coordinator.diagnostics.stable)

    assert coordinator.diagnostics.rounds == 2
    assert coordinator.diagnostics.fallback_reason is None
    assert binding.applied_modes == ["two", "two"]
    assert context_calls == [*contexts, (220, 120)]
    assert binding.applied_plan is not None
    assert binding.applied_plan.available_width == 220
    assert binding.applied_plan.context_fingerprint[1] == 120


@pytest.mark.parametrize("deleted_object", ["container", "widget"])
def test_real_binding_scheduled_round_does_not_access_deleted_qobject(
    qt_application,
    deleted_object,
):
    metric_accesses = []

    class AccessRecordingWidget(MetricWidget):
        def minimumSizeHint(self):
            metric_accesses.append("minimum")
            return super().minimumSizeHint()

        def sizeHint(self):
            metric_accesses.append("preferred")
            return super().sizeHint()

    container = QWidget()
    layout = QGridLayout(container)
    widget = AccessRecordingWidget(40, 60)
    coordinator = ResponsiveCoordinator()
    binding = ResponsiveGridBinding(
        container,
        layout,
        (widget,),
        (WidthPolicy.NATURAL,),
        (row_major_mode("one", 1, 0),),
        coordinator,
        context_provider=lambda current: LayoutContext(
            current.width(), current.height(), False, ("Sans", 12.0), 1
        ),
    )
    assert binding.widgets() == (widget,)

    coordinator.request_reflow(ReflowReason.EXPLICIT)
    victim = container if deleted_object == "container" else widget
    victim.deleteLater()
    QCoreApplication.sendPostedEvents(victim, QEvent.Type.DeferredDelete)
    assert not isValid(victim)
    wait_until(qt_application, lambda: coordinator.diagnostics.stable)

    assert metric_accesses == []
    assert coordinator.target_count == 0
    assert coordinator.diagnostics.rounds == 0


def test_binding_rebuilds_context_and_remeasures_every_round(qt_application):
    container = QWidget()
    container.resize(260, 120)
    font = QFont("Arial", 13)
    font.setWeight(QFont.Weight.Bold)
    font.setItalic(True)
    font.setStretch(110)
    container.setFont(font)
    layout = QGridLayout(container)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(6)
    widgets = (
        MetricWidget(80, 100),
        MetricWidget(70, 90, minimum=15),
        MetricWidget(60, 120, minimum=10),
        MetricWidget(65, 85),
    )
    policies = (
        WidthPolicy.NATURAL,
        WidthPolicy.SHRINKABLE,
        WidthPolicy.WRAPPING,
        WidthPolicy.EXPLICIT,
    )
    dynamic = {"restricted": False, "style": 3}
    provider_containers = []

    def context_provider(current_container):
        provider_containers.append(current_container)
        return LayoutContext(
            999,
            999,
            dynamic["restricted"],
            ("provider-font-is-not-authoritative",),
            dynamic["style"],
        )

    coordinator = ResponsiveCoordinator()
    binding = ResponsiveGridBinding(
        container,
        layout,
        widgets,
        policies,
        [
            row_major_mode("four", 4, 0),
            span_tail_mode("two", 2, 1),
            row_major_mode("one", 1, 2),
        ],
        coordinator,
        context_provider=context_provider,
        explicit_minimums=(0, 0, 0, 55),
    )

    first_context = binding.responsive_context()
    first_plan = binding.responsive_plan(first_context)
    assert first_context.width == container.contentsRect().width()
    assert first_context.height == container.contentsRect().height()
    assert first_context.restricted_workspace is False
    assert first_context.style_generation == 3
    assert len(first_context.font_fingerprint) >= 6
    assert first_plan.context_fingerprint == first_context.fingerprint
    assert tuple(metric.minimum_width for metric in first_plan.metrics) == (80, 15, 10, 55)
    assert tuple(metric.width_policy for metric in first_plan.metrics) == policies

    container.resize(220, 140)
    container.setFont(QFont("Courier New", 15))
    widgets[0].minimum_hint_width = 95
    dynamic.update(restricted=True, style=4)
    second_context = binding.responsive_context()
    second_plan = binding.responsive_plan(second_context)
    assert provider_containers == [container, container]
    assert second_context.fingerprint != first_context.fingerprint
    assert second_context.restricted_workspace is True
    assert second_context.style_generation == 4
    assert second_plan.metrics[0].minimum_width == 95
    assert second_plan.fingerprint != first_plan.fingerprint


def test_binding_applies_complete_plan_and_exposes_conservative_snapshot(qt_application):
    container = QWidget()
    container.resize(240, 120)
    layout = QGridLayout(container)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(6)
    layout.setColumnStretch(4, 9)
    layout.setColumnMinimumWidth(4, 77)
    layout.setRowStretch(3, 8)
    widgets = tuple(MetricWidget(60, 80) for _index in range(3))
    coordinator = ResponsiveCoordinator()
    binding = ResponsiveGridBinding(
        container,
        layout,
        widgets,
        (WidthPolicy.NATURAL,) * 3,
        [span_tail_mode("two", 2, 0), row_major_mode("one", 1, 1)],
        coordinator,
        context_provider=lambda current: LayoutContext(
            current.width(), current.height(), False, ("ignored",), 1
        ),
    )

    context = binding.responsive_context()
    plan = binding.responsive_plan(context)
    conservative = binding.conservative_responsive_plan(context)
    binding.apply_responsive_plan(plan)

    assert binding.applied_plan == plan
    assert binding.widgets() == widgets
    assert conservative.mode.name == "one"
    assert tuple(layout.itemAt(index).widget() for index in range(layout.count())) == widgets
    assert layout.getItemPosition(2) == (1, 0, 1, 2)
    assert [layout.columnStretch(index) for index in range(5)] == [1, 1, 0, 0, 0]
    assert [layout.columnMinimumWidth(index) for index in range(5)] == [60, 60, 0, 0, 0]
    assert [layout.rowStretch(index) for index in range(4)] == [0, 0, 0, 0]
    with pytest.raises(AttributeError):
        binding.applied_plan = conservative


def test_binding_column_minimums_match_weighted_plan_geometry_and_clear_when_narrowed(
    qt_application,
):
    container = QWidget()
    container.resize(200, 100)
    layout = QGridLayout(container)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(0)
    first = MetricWidget(0, 0)
    second = MetricWidget(0, 0)
    spanning = MetricWidget(80, 80)
    binding = ResponsiveGridBinding(
        container,
        layout,
        (first, second, spanning),
        (WidthPolicy.SHRINKABLE, WidthPolicy.SHRINKABLE, WidthPolicy.NATURAL),
        (
            GridMode(
                "weighted-two",
                2,
                0,
                placements=(
                    GridPlacement(0, 0, 0),
                    GridPlacement(1, 0, 1),
                    GridPlacement(2, 1, 0, column_span=2),
                ),
                column_stretches=(3, 1),
                row_stretches=(0, 0),
            ),
            row_major_mode("one", 1, 1),
        ),
        ResponsiveCoordinator(),
        context_provider=lambda current: LayoutContext(
            current.width(), current.height(), False, ("Sans", 12.0), 1
        ),
    )

    wide_plan = binding.responsive_plan(binding.responsive_context())
    binding.apply_responsive_plan(wide_plan)
    container.show()
    wait_until(qt_application, lambda: first.width() > second.width())
    assert wide_plan.column_widths == (60, 20)
    assert [layout.columnMinimumWidth(index) for index in range(2)] == [60, 20]
    assert first.width() > second.width()

    narrow_plan = binding.conservative_responsive_plan(binding.responsive_context())
    binding.apply_responsive_plan(narrow_plan)
    assert narrow_plan.mode.name == "one"
    assert layout.columnMinimumWidth(0) == 80
    assert layout.columnMinimumWidth(1) == 0


def test_binding_updates_column_widths_without_replacing_layout_items(qt_application):
    """度量或像素宽度变化不改变网格位置时，只更新尺寸约束。"""

    class CountingGridLayout(QGridLayout):
        def __init__(self, parent):
            super().__init__(parent)
            self.taken = 0
            self.added = 0

        def takeAt(self, index):
            self.taken += 1
            return super().takeAt(index)

        def addWidget(self, *args, **kwargs):
            self.added += 1
            return super().addWidget(*args, **kwargs)

    container = QWidget()
    container.resize(200, 100)
    layout = CountingGridLayout(container)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(0)
    widgets = (MetricWidget(40, 40), MetricWidget(40, 40))
    coordinator = ResponsiveCoordinator()
    binding = ResponsiveGridBinding(
        container, layout, widgets, (WidthPolicy.NATURAL,) * 2,
        (row_major_mode("two", 2, 0), row_major_mode("one", 1, 1)),
        coordinator,
        context_provider=lambda current: LayoutContext(
            current.width(), current.height(), False, (), 0,
        ),
    )
    first = binding.responsive_plan(binding.responsive_context())
    binding.apply_responsive_plan(first)
    items = tuple(layout.itemAt(index) for index in range(layout.count()))
    writes = (layout.taken, layout.added)

    for minimum, width in ((41, 201), (52, 212), (43, 203)):
        widgets[0].minimum_hint_width = minimum
        container.resize(width, 100)
        plan = binding.responsive_plan(binding.responsive_context())
        assert plan.mode == first.mode
        assert plan.placements == first.placements
        binding.apply_responsive_plan(plan)
        assert [layout.columnMinimumWidth(index) for index in range(2)] == [minimum, 40]
        assert (layout.taken, layout.added) == writes
        assert tuple(layout.itemAt(index) for index in range(layout.count())) == items
        assert binding.applied_plan is plan

    container.show()
    qt_application.processEvents()
    assert widgets[0].width() >= 43
    assert widgets[1].width() >= 40


def test_binding_unregisters_when_container_is_destroyed(qt_application):
    container = QWidget()
    layout = QGridLayout(container)
    widget = MetricWidget(40, 60)
    binding = ResponsiveGridBinding(
        container,
        layout,
        (widget,),
        (WidthPolicy.NATURAL,),
        (row_major_mode("one", 1, 0),),
        coordinator := ResponsiveCoordinator(),
        context_provider=lambda current: LayoutContext(
            current.width(), current.height(), False, ("Sans", 12.0), 1
        ),
    )
    assert coordinator.target_count == 1
    assert binding.widgets() == (widget,)

    container.show()
    container.deleteLater()
    wait_until(qt_application, lambda: coordinator.target_count == 0)

    assert binding.widgets() == ()


def test_bound_context_provider_owner_is_weak_and_not_called_after_pending_delete(
    qt_application,
):
    provider_calls = []

    class ContextOwner(QWidget):
        def provide_context(self, current):
            provider_calls.append(current)
            self.objectName()
            return LayoutContext(current.width(), current.height(), False, ("Sans", 12.0), 1)

    owner = ContextOwner()
    owner_ref = weakref.ref(owner)
    container = QWidget()
    layout = QGridLayout(container)
    widget = MetricWidget(40, 60)
    coordinator = ResponsiveCoordinator()
    binding = ResponsiveGridBinding(
        container,
        layout,
        (widget,),
        (WidthPolicy.NATURAL,),
        (row_major_mode("one", 1, 0),),
        coordinator,
        context_provider=owner.provide_context,
    )
    assert binding.widgets() == (widget,)

    coordinator.request_reflow(ReflowReason.EXPLICIT)
    owner.deleteLater()
    QCoreApplication.sendPostedEvents(owner, QEvent.Type.DeferredDelete)
    assert not isValid(owner)
    wait_until(qt_application, lambda: coordinator.diagnostics.stable)

    assert provider_calls == []
    assert coordinator.target_count == 0
    del owner
    gc.collect()
    assert owner_ref() is None


@pytest.mark.parametrize(
    ("event_type", "reason"),
    [
        (QEvent.Type.Resize, ReflowReason.RESIZE),
        (QEvent.Type.LayoutRequest, ReflowReason.LAYOUT_REQUEST),
        (QEvent.Type.FontChange, ReflowReason.FONT),
        (QEvent.Type.ThemeChange, ReflowReason.THEME),
        (QEvent.Type.ScreenChangeInternal, ReflowReason.SCREEN),
        (QEvent.Type.DevicePixelRatioChange, ReflowReason.DPI),
    ],
)
def test_coordinator_attach_top_level_routes_responsive_events(
    qt_application,
    event_type,
    reason,
):
    window = QWidget()
    target = FakeTarget(candidates=["A"], conservative="D")
    coordinator = ResponsiveCoordinator()
    coordinator.register(target)
    coordinator.attach_top_level(window)
    expected_generation = coordinator.diagnostics.generation + 1

    QCoreApplication.sendEvent(window, QEvent(event_type))
    wait_until(
        qt_application,
        lambda: coordinator.diagnostics.stable
        and coordinator.diagnostics.generation == expected_generation,
    )

    assert coordinator.diagnostics.reasons == (reason,)
    assert coordinator.attached_top_level_count == 1
    window.show()
    window.deleteLater()
    wait_until(qt_application, lambda: coordinator.attached_top_level_count == 0)


def test_coordinator_attaches_real_window_handle_screen_signal_after_show(qt_application):
    window = QWidget()
    target = FakeTarget(candidates=["A"], conservative="D")
    coordinator = ResponsiveCoordinator()
    coordinator.register(target)
    coordinator.attach_top_level(window)

    window.show()
    wait_until(qt_application, lambda: window.windowHandle() is not None)
    wait_until(qt_application, lambda: coordinator.diagnostics.stable)
    generation = coordinator.diagnostics.generation
    handle = window.windowHandle()
    handle.screenChanged.emit(handle.screen())
    wait_until(
        qt_application,
        lambda: coordinator.diagnostics.stable
        and coordinator.diagnostics.generation == generation + 1,
    )

    assert coordinator.diagnostics.reasons == (ReflowReason.SCREEN,)


def test_coordinator_rebinds_screen_signal_when_window_handle_changes(qt_application):
    class SwappableHandleWidget(QWidget):
        def __init__(self, handle):
            self.current_handle = handle
            super().__init__()

        def windowHandle(self):
            return self.current_handle

    first_handle = QWindow()
    second_handle = QWindow()
    window = SwappableHandleWidget(first_handle)
    target = FakeTarget(candidates=["A"], conservative="D")
    coordinator = ResponsiveCoordinator()
    coordinator.register(target)
    coordinator.attach_top_level(window)

    first_handle.screenChanged.emit(first_handle.screen())
    wait_until(qt_application, lambda: coordinator.diagnostics.stable)
    generation = coordinator.diagnostics.generation
    window.current_handle = second_handle
    QCoreApplication.sendEvent(window, QEvent(QEvent.Type.WinIdChange))

    first_handle.screenChanged.emit(first_handle.screen())
    assert coordinator.diagnostics.generation == generation
    second_handle.screenChanged.emit(second_handle.screen())
    wait_until(
        qt_application,
        lambda: coordinator.diagnostics.stable
        and coordinator.diagnostics.generation == generation + 1,
    )
    assert coordinator.diagnostics.reasons == (ReflowReason.SCREEN,)


def test_coordinator_detach_reattach_keeps_one_destroyed_cleanup(qt_application):
    class RecordingCoordinator(ResponsiveCoordinator):
        def __init__(self):
            super().__init__()
            self.detach_calls = []

        def _detach_top_level_key(self, key, *, remove_filter):
            self.detach_calls.append((key, remove_filter))
            return super()._detach_top_level_key(key, remove_filter=remove_filter)

    window = QWidget()
    window.show()
    wait_until(qt_application, lambda: window.windowHandle() is not None)
    coordinator = RecordingCoordinator()
    for _index in range(3):
        coordinator.attach_top_level(window)
        coordinator.detach_top_level(window)
    coordinator.attach_top_level(window)
    coordinator.detach_calls.clear()

    window.deleteLater()
    wait_until(qt_application, lambda: coordinator.attached_top_level_count == 0)

    assert coordinator.detach_calls == [(id(window), False)]


def test_detach_after_window_connections_have_already_been_released(
    qt_application, monkeypatch,
):
    window = QWidget()
    window.show()
    handle = window.windowHandle()
    coordinator = ResponsiveCoordinator()
    callbacks = []
    connect = SignalInstance.connect

    def record_connection(signal, callback, *args, **kwargs):
        if signal in (window.destroyed, handle.screenChanged):
            callbacks.append((signal, callback))
        return connect(signal, callback, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(SignalInstance, "connect", record_connection)
        coordinator.attach_top_level(window)
    assert len(callbacks) == 2
    # 单独撤销协调器的两条连接，保留 Qt 及其他调用方的窗口销毁通知。
    for signal, callback in callbacks:
        signal.disconnect(callback)

    with warnings.catch_warnings():
        warnings.simplefilter("error", RuntimeWarning)
        coordinator.detach_top_level(window)
        coordinator.detach_top_level(window)
    assert coordinator.attached_top_level_count == 0
    coordinator.attach_top_level(window)
    handle.screenChanged.emit(handle.screen())
    wait_until(qt_application, lambda: coordinator.diagnostics.stable)
    assert coordinator.diagnostics.reasons == (ReflowReason.SCREEN,)
    window.deleteLater()
    wait_until(qt_application, lambda: coordinator.attached_top_level_count == 0)
