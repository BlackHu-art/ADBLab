"""MobilePerf 静态结果图表视图（PySide6.QtCharts，D1）。

契约：``set_series({名称: [(x, y), ...]})`` 全量替换曲线；重复加载不累积旧序列；
主题切换经 ``_sync_theme_state()`` 重刷配色；仅 GUI 主线程使用。
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import cast

from PySide6.QtCharts import QChart, QChartView, QLineSeries, QValueAxis
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QFontMetricsF, QPainter, QPalette
from PySide6.QtWidgets import QScrollArea, QVBoxLayout, QWidget

from gui.i18n import tr
from gui.styles import BaseStyles, FontRole
from gui.styles.fluent import use_smooth_scroll
from gui.styles.material import ensure_material_observer
from gui.styles.tokens import RAW_PALETTE
from services.perf_chart_data import METRIC_UNITS, reduce_extrema

try:
    import numpy as np
except ImportError:
    # 精简环境仍然可以使用普通 Qt Charts 写入路径。
    np = None

# 单序列点数上限：超出按峰谷抽稀，避免万点级曲线卡顿并保留异常尖峰。
MAX_POINTS_PER_SERIES = 2000


def _decimate(points: list[tuple[float, float]], limit: int) -> list[tuple[float, float]]:
    return reduce_extrema(points, limit)


def _fill_series(
    series: QLineSeries, points: list[tuple[float, float]],
) -> tuple[float, float, float, float]:
    """从同一份抽稀结果写入曲线并计算范围，避免从 Qt 再读回两组点。"""
    xs, ys = zip(*points)
    if np is not None and hasattr(series, "replaceNp"):
        # PySide 批量接口需要两个独立、连续的双精度数组。
        x = np.asarray(xs, dtype=np.float64)
        y = np.asarray(ys, dtype=np.float64)
        # 绑定声明写作 Sequence，但运行时按 NumPy 的连续数组接口读取。
        try:
            series.replaceNp(cast(Sequence[float], x), cast(Sequence[float], y))
        except (TypeError, NotImplementedError):
            # 部分绑定暴露了方法但没有可用的 NumPy 重载，清除可能的部分写入。
            series.clear()
        else:
            if series.count() == len(points):
                return float(x.min()), float(x.max()), float(y.min()), float(y.max())
            series.clear()
    for x_value, y_value in points:
        series.append(float(x_value), float(y_value))
    return min(xs), max(xs), min(ys), max(ys)


class PerfChartView(QWidget):
    """QtCharts 折线图：CPU/内存/FPS/流量多曲线 + 图例 + 空态。"""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("perfChartView")
        self._chart = QChart()
        self._chart.legend().setVisible(True)
        self._chart_view = QChartView(self._chart, self)
        self._chart_view.setRenderHint(QPainter.RenderHint.Antialiasing)
        self._chart_scroll = use_smooth_scroll(QScrollArea(self))
        self._chart_scroll.setWidgetResizable(True)
        self._chart_scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        self._chart_scroll.setWidget(self._chart_view)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self._chart_scroll)
        self._series_names: list[str] = []
        self._background_layers = (
            self._chart_view, self._chart_view.viewport(),
            self._chart_scroll, self._chart_scroll.viewport(),
        )
        self._native_auto_fill: tuple[bool, ...] = ()
        # 先完成普通背景的 QSS polish，再记录 Qt 对各层填充的最终设置。
        self._apply_material_surface(self, False)
        for layer in self._background_layers:
            layer.ensurePolished()
        self._native_auto_fill = tuple(
            layer.autoFillBackground() for layer in self._background_layers
        )
        self._sync_theme_state()

    def set_series(self, metrics: dict[str, list[tuple[float, float]]]) -> None:
        """全量替换曲线：先移除旧序列再按 metrics 添加（重复加载不累积）。"""

        self._chart.removeAllSeries()
        axes = self._chart.axes()
        for axis in axes:
            self._chart.removeAxis(axis)
            axis.deleteLater()
        self._series_names = []
        palette = RAW_PALETTE["CHART_SERIES"]
        ranges = {}
        for index, (name, points) in enumerate(metrics.items()):
            if not points:
                continue
            series = QLineSeries(self._chart)
            series.setName(name)
            ranges[name] = _fill_series(series, _decimate(points, MAX_POINTS_PER_SERIES))
            series.setColor(palette[index % len(palette)])
            self._chart.addSeries(series)
            self._series_names.append(name)
        if self._series_names:
            self._attach_axes(ranges)
        self._sync_theme_state()

    def _attach_axes(self, ranges: dict[str, tuple[float, float, float, float]]) -> None:
        """统一时间范围，按物理单位分轴并显式计算范围，防止后加曲线被裁掉。"""
        axis_x = QValueAxis(self._chart)
        axis_x.setTitleText(tr("Elapsed time (s)"))
        axis_x.setLabelFormat("%.0f")
        self._chart.addAxis(axis_x, Qt.AlignmentFlag.AlignBottom)
        unit_axes = {}
        time_values = []
        unit_values = {}
        for series in self._chart.series():
            if not isinstance(series, QLineSeries):
                continue
            unit = METRIC_UNITS.get(series.name(), series.name())
            if unit not in unit_axes:
                axis = QValueAxis(self._chart)
                axis.setTitleText(tr("Count") if unit == "count" else unit)
                axis.setLabelFormat("%.1f")
                side = Qt.AlignmentFlag.AlignLeft if not unit_axes else Qt.AlignmentFlag.AlignRight
                self._chart.addAxis(axis, side)
                unit_axes[unit] = axis
                unit_values[unit] = []
            series.attachAxis(axis_x)
            series.attachAxis(unit_axes[unit])
            start, end, low, high = ranges[series.name()]
            time_values.extend((start, end))
            unit_values[unit].extend((low, high))
        first, last = min(time_values), max(time_values)
        axis_x.setRange(first, last if last > first else first + 1)
        axis_x.applyNiceNumbers()
        for unit, values in unit_values.items():
            low, high = min(values), max(values)
            margin = max(abs(low) * 0.05, 1) if low == high else (high - low) * 0.05
            unit_axes[unit].setRange(low - margin, high + margin)
            unit_axes[unit].applyNiceNumbers()

    def clear(self) -> None:
        self.set_series({})

    def has_data(self) -> bool:
        return bool(self._series_names)

    def _sync_theme_state(self) -> None:
        """同步背景、图例与坐标轴，确保新建轴和深色主题使用相同文字语义。"""

        text = BaseStyles.color("TEXT_PRIMARY")
        self._chart.setTitleBrush(Qt.GlobalColor.transparent)
        self._chart.legend().setLabelColor(text)
        self._chart.legend().setFont(BaseStyles.font_for_role(FontRole.UI_SMALL))
        for axis in self._chart.axes():
            axis.setTitleBrush(QColor(BaseStyles.color("TEXT_SECONDARY")))
            axis.setLabelsColor(BaseStyles.color("TEXT_SECONDARY"))
            axis.setLabelsFont(BaseStyles.font_for_role(FontRole.UI_SMALL))
            axis.setTitleFont(BaseStyles.font_for_role(FontRole.UI_SMALL))
            axis.setLinePenColor(BaseStyles.color("BORDER_COLOR"))
            axis.setGridLineColor(BaseStyles.color("BORDER_COLOR"))
        self._update_readable_width()
        ensure_material_observer(self, PerfChartView._apply_material_surface)

    @staticmethod
    def _apply_material_surface(widget: QWidget, mica: bool) -> None:
        """只同步图表的背景层，不重建曲线、坐标轴或改变滚动位置。"""
        view = cast(PerfChartView, widget)
        background = "transparent" if mica else BaseStyles.color("WINDOW_BG")
        text = BaseStyles.color("TEXT_PRIMARY")
        view._chart.setBackgroundVisible(False)
        # QChartView 和外层滚动区的视口都可能独立填底，只改 QSS 无法透出宿主。
        # 普通窗口清除显式颜色以继承当前主题，不能恢复创建时的旧主题调色板。
        palette = QPalette()
        if mica:
            palette.setColor(QPalette.ColorRole.Base, QColor(0, 0, 0, 0))
            palette.setColor(QPalette.ColorRole.Window, QColor(0, 0, 0, 0))
        for layer in view._background_layers:
            layer.setPalette(palette)
        # 清理调色板必须先于 QSS，让普通态视口重新获得原生背景色与填充语义。
        view._chart_view.setStyleSheet(
            f"QChartView {{ background: {background}; color: {text}; border: none; }}"
        )
        for layer, native_auto_fill in zip(view._background_layers, view._native_auto_fill):
            layer.setAutoFillBackground(False if mica else native_auto_fill)
        view._chart_view.viewport().update()

    def _update_readable_width(self) -> None:
        """按真实字体预留轴和图例宽度，窄宿主通过滚动访问全部指标而不缩小文字。"""
        font = QFontMetricsF(self._chart.legend().font())
        axis_widths = []
        for axis in self._chart.axes(Qt.Orientation.Vertical):
            if not isinstance(axis, QValueAxis):
                continue
            labels = QFontMetricsF(axis.labelsFont())
            longest = max(labels.horizontalAdvance(f"{value:.1f}")
                          for value in (axis.min(), axis.max()))
            title = QFontMetricsF(axis.titleFont()).height() if axis.titleText() else 0
            axis_widths.append(longest + title + 32)
        legend_width = sum(font.horizontalAdvance(name) + 48 for name in self._series_names)
        # QtCharts 最多把绘图区外框宽度的 40% 分给纵轴，并按轴数分摊；
        # 只累加文字宽度仍会触发内部压缩，大字体标题需同时满足该比例预算。
        axis_budget = max(axis_widths, default=0) * len(axis_widths) / 0.4 + 64
        width = (
            max(320 + sum(axis_widths), axis_budget, legend_width + 64)
            if self._series_names else 0
        )
        self._chart_view.setMinimumWidth(int(width))


__all__ = ["PerfChartView"]
