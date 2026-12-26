"""时间线卡片排版、行内详情和响应式布局的可观察契约。"""

from dataclasses import replace
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEvent, QObject, QPoint, Qt
from PySide6.QtGui import QColor, QFont
from PySide6.QtWidgets import QWidget

from core.settings_manager import DEFAULTS, AppSettings
from gui.styles import BaseStyles
from gui.widgets.task_table import TaskRow, TaskRowData, TaskTable


def _records():
    return (
        TaskRowData(
            "first", "批量安装", "应用", "测试手机", "部分成功", "warning", "11-07 10:10", "本次"
        ),
        TaskRowData(
            "second", "性能采集", "性能", "平板设备", "成功", "success", "11-06 18:20", "已归档"
        ),
    )


@pytest.mark.parametrize("theme", ["Light", "Dark"])
@pytest.mark.parametrize("width", [300, 540, 1000])
def test_card_fields_do_not_overlap_and_fit(qt_application, width, theme):
    BaseStyles.switch_theme(theme)
    table = TaskTable()
    table.set_rows(_records())
    table.resize(width, 500)
    table.show()
    qt_application.processEvents()
    try:
        view = table.view
        for row in table.rows.values():
            widgets = (row.title, row.target, row.status, row.time, row.scope)
            for index, widget in enumerate(widgets):
                assert widget.isVisibleTo(table)
                assert row.header.rect().contains(widget.geometry())
                for other in widgets[:index]:
                    assert not widget.geometry().intersects(other.geometry())
            if width >= 540:
                assert row.time.x() > row.title.geometry().right()
                midline = row.title.geometry().center().y()
                assert abs(row.time.geometry().center().y() - midline) <= 1
        assert view.horizontalScrollBar().maximum() == 0
    finally:
        table.close()


@pytest.mark.parametrize("theme", ["Light", "Dark"])
@pytest.mark.parametrize("size", [11, 13, 16, 22])
@pytest.mark.parametrize("reset_margins", [False, True])
def test_refresh_status_keeps_its_icon_gap_and_legible_weight(
    qt_application, monkeypatch, theme, size, reset_margins,
):
    """样式重设控件边距后，图标和文字仍应有各自的绘制区域。"""
    values = dict(DEFAULTS, ui_font_size=size, font_family="")
    monkeypatch.setattr(
        AppSettings, "instance", classmethod(lambda _cls: SimpleNamespace(get=values.get)),
    )
    BaseStyles.reload_from_settings()
    table = TaskTable()
    table.set_rows((TaskRowData(
        "refresh", "刷新设备", "设备列表", "本机", "成功", "success", "13:53:44", "",
        day="今天",
    ),))
    table.resize(778, 340)
    table.show()
    try:
        BaseStyles.switch_theme(theme)
        qt_application.processEvents()
        row = table.rows["refresh"]
        status = row.status
        if reset_margins:
            status.setContentsMargins(0, 0, 0, 0)
            table.resize(740, 340)
            qt_application.processEvents()
        assert status.text() == "成功"
        image = status.grab().toImage()
        scale = image.devicePixelRatio()
        ink = status.palette().color(status.foregroundRole())
        # 低倍率下 1px 的线条没有纯色像素，从背景到前景的实际差值识别抗锯齿覆盖。
        background = image.pixelColor(0, 0)

        def distance(color):
            return sum(abs(a - b) for a, b in zip(color.getRgb(), background.getRgb()))

        threshold = distance(ink) * 0.4
        columns = [
            x / scale for x in range(image.width())
            if any(distance(image.pixelColor(x, y)) > threshold for y in range(image.height()))
        ]
        icon = [x for x in columns if x < 16]
        text = [x for x in columns if x >= 16]
        assert icon and text
        assert 5 <= min(text) - max(icon) <= 11
        assert ink == QColor("#70d8bc" if theme == "Dark" else "#12705d")
        assert row.title.font().weight() <= QFont.Weight.DemiBold
        assert row.target.font().weight() < status.font().weight() < row.title.font().weight()
        assert abs(status.geometry().center().y() - row.header.rect().center().y()) <= 1
        assert abs(row.title.geometry().center().y() - row.time.geometry().center().y()) <= 1
        assert row.target.y() >= row.title.geometry().bottom()
    finally:
        table.close()


@pytest.mark.parametrize("theme", ["Light", "Dark"])
def test_cross_status_scroll_recolors_reused_cards_without_font_churn(qt_application, theme):
    """跨屏复用成功和失败卡片时，状态色随记录改变，标题不反复切换字体。"""
    BaseStyles.switch_theme(theme)
    table = TaskTable()
    table.resize(900, 500)
    success = replace(_records()[1], static_result=True)
    failed = replace(success, state="失败", tone="danger")
    table.set_rows(tuple(
        replace(success if i < 40 else failed, key=str(i)) for i in range(80)
    ))
    table.show()
    table.view.setFocus()
    qt_application.processEvents()
    changes = []

    class FontWatch(QObject):
        def eventFilter(self, watched, event):
            if event.type() == QEvent.Type.FontChange:
                changes.append(watched)
            return False

    watch = FontWatch(table)
    first = set(table.findChildren(TaskRow))
    for row in first:
        row.title.installEventFilter(watch)
    try:
        bar = table.view.verticalScrollBar()
        for top, color in ((bar.maximum(), "TASK_ERROR"), (0, "TASK_SUCCESS")):
            bar.setValue(top)
            qt_application.processEvents()
            visible = [row for row in first if row.isVisibleTo(table)]
            assert visible
            for row in visible:
                assert row.status.palette().color(row.status.foregroundRole()) == QColor(
                    BaseStyles.color(color)
                )
        assert not changes
    finally:
        table.close()


def test_refresh_reuses_rows_and_inline_detail_stays_below_its_task(qt_application):
    table = TaskTable()
    table.set_rows(_records())
    table.resize(900, 500)
    detail = QWidget()
    detail.setMinimumHeight(160)
    table.set_expanded("first", detail)
    table.show()
    qt_application.processEvents()
    first = table.rows["first"]
    try:
        table.set_rows(_records())
        qt_application.processEvents()
        assert table.rows["first"] is first
        assert table.isAncestorOf(detail)
        assert detail.isVisibleTo(table)
        assert first.header.mapTo(first, QPoint()).x() >= 30
        assert detail.mapTo(first, QPoint()).x() == first.target.mapTo(first, QPoint()).x()
        assert (
            detail.mapTo(table.view.viewport(), QPoint()).y()
            >= first.header.mapTo(table.view.viewport(), first.header.rect().bottomLeft()).y()
        )
        first.title.click()
        assert not detail.isVisibleTo(table)
        assert table.expanded_key == ""
        assert first.title.accessibleDescription() == "展开任务详情"
    finally:
        table.close()


def test_progress_refresh_only_measures_changed_header_until_view_resizes(
    qt_application, monkeypatch,
):
    """滚动中只更新单项进度不应重新测量全部归档，改变宽度则重新适配。"""
    table = TaskTable()
    table.resize(900, 500)
    active = replace(_records()[0], state="进行中", tone="accent", progress=0)
    archived = tuple(replace(_records()[1], key=str(i), static_result=True) for i in range(200))
    table.set_rows((active, *archived))
    table.show()
    qt_application.processEvents()
    measured = []
    measure = TaskRow.measure_header

    def track(row, data, width):
        measured.append(data.key)
        return measure(row, data, width)

    monkeypatch.setattr(TaskRow, "measure_header", track)
    try:
        bar = table.view.verticalScrollBar()
        bar.setValue(bar.maximum() // 2)
        top = bar.value()
        table.set_rows((replace(active, progress=100), *archived))
        assert measured == [active.key]
        assert bar.value() == top
        table.resize(340, 500)
        qt_application.processEvents()
        assert set(measured) == set(table.record_keys)
        bar.setValue(0)
        assert table.rows[active.key].status.text() == "进行中 100%"
    finally:
        table.close()


def test_font_round_trip_reelides_capped_target_without_replacing_row(
    qt_application,
    monkeypatch,
):
    values = dict(DEFAULTS, ui_font_size=12, font_family="Arial")
    monkeypatch.setattr(
        AppSettings,
        "instance",
        classmethod(lambda _cls: SimpleNamespace(get=values.get)),
    )
    BaseStyles.reload_from_settings()
    record = replace(
        _records()[0],
        title="批量安装并验证设备上的应用程序" * 5,
        target="长名称的测试设备与工作平板" * 8,
    )
    table = TaskTable()
    table.set_rows((record,))
    table.resize(1500, 500)
    table.show()
    row = table.rows[record.key]
    try:
        for size in (12, 22, 12):
            values["ui_font_size"] = size
            BaseStyles.reload_from_settings()
            qt_application.processEvents()
            assert table.rows[record.key] is row
            assert row.target.width() > table.width() // 2
            for widget, full_text, padding in (
                (row.title, record.title, 6),
                (row.target, f"{record.target} · {record.kind}", 0),
            ):
                expected = widget.fontMetrics().elidedText(
                    full_text,
                    Qt.TextElideMode.ElideRight,
                    max(0, widget.contentsRect().width() - padding),
                )
                assert widget.text() == expected
                assert widget.toolTip() == widget.accessibleName() == full_text
    finally:
        table.close()


@pytest.mark.parametrize("column", ["title", "target"])
def test_font_width_change_reelides_text_without_a_resize(qt_application, column):
    record = replace(_records()[0], title="应用安装与验证" * 10, target="测试设备与平板" * 15)
    table = TaskTable()
    table.set_rows((record,))
    table.resize(1500, 500)
    table.show()
    qt_application.processEvents()
    control = getattr(table.rows[record.key], column)
    before = control.size()
    try:
        font = QFont(control.font())
        font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, 3.0)
        control.setFont(font)
        qt_application.processEvents()
        assert control.size() == before
        expected = control.fontMetrics().elidedText(
            control.toolTip(),
            Qt.TextElideMode.ElideRight,
            max(0, control.contentsRect().width() - (6 if column == "title" else 0)),
        )
        assert control.text() == expected
    finally:
        table.close()
