"""首页与设置页共用的全宽横幅、材质及滚动视口圆角。"""

from __future__ import annotations

from PySide6.QtCore import QEvent, QRect, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QLinearGradient, QPainter, QPainterPath, QPixmap, QRegion
from PySide6.QtWidgets import QLayout, QSizePolicy, QVBoxLayout, QWidget
from qfluentwidgets import ScrollArea

from gui.styles import BaseStyles
from gui.styles.material import ensure_material_observer, is_mica_active
from gui.styles.tokens import WORKSPACE_INSET
from utils.resource_path import resource_path

GALLERY_CARD_SPACING = 12
GALLERY_CARD_ICON_SIZE = 36
GALLERY_CARD_ICON_GAP = 14
GALLERY_CARD_MIN_HEIGHT = 92
# 卡片悬停时底板更透明，浅色主题降低图案的反差，避免遮住说明文字。
LIGHT_BANNER_OPACITY = 0.20


class BannerBackground(QWidget):
    """按所在区域绘制首页与设置页共用的背景。

    内置图与用户图都保留原始像素，页面间通过 QPixmap 共享用户图，不缓存窗口缩放版本。
    主题使用 QObject 绑定槽，销毁后自动断连；字体由内容控件同步。
    左上角半径由主窗口材质策略设置，其余边缘始终贴合页面滚动区。
    """

    def __init__(
        self, parent: QWidget | None = None, *, image_opacity: float = 1.0,
        light_image_opacity: float | None = None,
    ) -> None:
        super().__init__(parent)
        self._top_left_radius = 0
        self._background = QPixmap(resource_path("resources/images/gallery_header.png"))
        self._custom_image = QPixmap()
        self._image_opacity = image_opacity
        self._light_image_opacity = (
            image_opacity if light_image_opacity is None else light_image_opacity
        )
        self._builtin_layout: QLayout | None = None
        BaseStyles.theme_changed.connect(self._refresh_background)
        ensure_material_observer(self, lambda widget, _mica: widget.update())

    @property
    def custom_image(self) -> QPixmap:
        """返回当前用户图的隐式共享副本，空图表示使用应用内置背景。"""
        return QPixmap(self._custom_image)

    def set_custom_image(self, pixmap: QPixmap) -> None:
        """在 GUI 线程切换已解码的背景，保留控件布局、焦点与滚动位置。"""
        if pixmap.cacheKey() != self._custom_image.cacheKey():
            self._custom_image = QPixmap(pixmap)
            self.update()

    def set_top_left_radius(self, radius: int) -> None:
        """与主窗口的内容壳同步左上圆角；独立使用时默认为直角。"""

        radius = max(0, radius)
        if radius != self._top_left_radius:
            self._top_left_radius = radius
            self.update()

    def _refresh_background(self, _value: str) -> None:
        self.update()

    def set_builtin_banner_layout(self, layout: QLayout | None) -> None:
        """按首页横幅布局测量默认图；设置页本身仍由滚动视口决定大小。"""
        if layout is self._builtin_layout:
            return
        if self._builtin_layout is not None:
            self._builtin_layout.destroyed.disconnect(self._clear_builtin_layout)
        self._builtin_layout = layout
        if layout is not None:
            layout.destroyed.connect(self._clear_builtin_layout)
        self.update()

    def _clear_builtin_layout(self) -> None:
        self._builtin_layout = None
        self.update()

    def _builtin_height(self) -> float:
        if self._builtin_layout is not None:
            return self._builtin_layout.heightForWidth(self.width())
        # 独立打开设置页时没有首页布局，仍按素材比例贴顶显示。
        if not self._background.isNull():
            return self.width() * self._background.height() / self._background.width()
        return self.height()

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHints(
            QPainter.RenderHint.Antialiasing | QPainter.RenderHint.SmoothPixmapTransform,
        )
        painter.setPen(Qt.PenStyle.NoPen)
        width, height = float(self.width()), float(self.height())
        radius = min(float(self._top_left_radius), width / 2, height / 2)
        clip = QPainterPath()
        clip.moveTo(radius, 0)
        clip.lineTo(width, 0)
        clip.lineTo(width, height)
        clip.lineTo(0, height)
        clip.lineTo(0, radius)
        clip.quadTo(0, 0, radius, 0)
        clip.closeSubpath()
        painter.setClipPath(clip)

        target = QRectF(self.rect())
        image = self._custom_image
        if image.isNull():
            target.setHeight(self._builtin_height())
        if target.isEmpty():
            return
        dark = BaseStyles.resolved_theme() == "Dark"
        opacity = self._image_opacity if dark else self._light_image_opacity
        if not is_mica_active(self):
            wash = QLinearGradient(0, 0, 0, target.height())
            # 实色宿主沿用 Gallery 渐变；云母宿主直接透出共用内容面，避免重复盖底。
            top_color = (
                QColor(0, 0, 0) if dark
                else QColor(BaseStyles.color_for("Light", "CONTENT_BG"))
            )
            clear_color = QColor(top_color)
            clear_color.setAlpha(0)
            wash.setColorAt(0, top_color)
            wash.setColorAt(1, clear_color)
            painter.fillRect(target, wash)

        if image.isNull():
            # 内置图与渐变共享顶部横幅范围。窄窗下横幅可高过视口，由视口自然裁切。
            painter.setOpacity(opacity)
            painter.drawPixmap(target, self._background, QRectF(self._background.rect()))
        else:
            # 用源图坐标居中取景。仅做一次设备像素采样，任意比例的照片均不拉伸。
            full = QRectF(image.rect())
            crop = QRectF(full)
            crop.setSize(target.size().scaled(full.size(), Qt.AspectRatioMode.KeepAspectRatio))
            crop.moveCenter(full.center())
            # 用户照片可能纯白或纯黑，与当前主题底色混合后仍能阅读其上的卡片。
            painter.setOpacity(min(opacity, 0.28 if dark else 0.40))
            painter.drawPixmap(target, image, crop)


class HomeBanner(BannerBackground):
    """首页横幅随首组卡片的宽度和换行高度伸缩。"""

    def __init__(
        self, content: QWidget, parent: QWidget | None = None, *, image_opacity: float = 1.0,
        light_image_opacity: float | None = None,
    ) -> None:
        super().__init__(
            parent, image_opacity=image_opacity, light_image_opacity=light_image_opacity,
        )
        self.setObjectName("homeBanner")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(WORKSPACE_INSET, 16, WORKSPACE_INSET, 24)
        layout.setSpacing(24)
        layout.addWidget(content)

    def _builtin_height(self) -> float:
        return self.height()

    def sizeHint(self) -> QSize:
        """按实际宽度测量内容，避免滚动区沿用创建时的单列高度。"""
        layout = self.layout()
        if layout is None:
            return super().sizeHint()
        width = max(1, self.width())
        return QSize(width, layout.heightForWidth(width))


class BannerScrollArea(ScrollArea):
    """让背景与滚动视口共用主窗口的左上圆角。"""

    banner: BannerBackground

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._top_left_radius = 0

    def set_top_left_radius(self, radius: int) -> None:
        """把材质圆角固定在视口边界，避免滚动中的横幅或卡片覆盖主窗口圆角。"""

        self._top_left_radius = max(0, radius)
        self.banner.set_top_left_radius(self._top_left_radius)
        self._update_viewport_mask()

    def _update_viewport_mask(self) -> None:
        viewport = self.viewport()
        radius = min(self._top_left_radius, viewport.width() // 2, viewport.height() // 2)
        if radius == 0:
            viewport.clearMask()
            return
        # 视口只排除完全在圆角之外的区域，留出曲线的覆盖像素给内容壳统一抗锯齿。
        corner = QRegion(QRect(0, 0, radius, radius))
        arc_bounds = QRect(0, 0, radius * 2, radius * 2).adjusted(-2, -2, 2, 2)
        circle = QRegion(arc_bounds, QRegion.RegionType.Ellipse)
        viewport.setMask(QRegion(viewport.rect()).subtracted(corner.subtracted(circle)))

    def viewportEvent(self, event: QEvent) -> bool:
        result = super().viewportEvent(event)
        if event.type() == QEvent.Type.Resize and hasattr(self, "_top_left_radius"):
            self._update_viewport_mask()
        return result
