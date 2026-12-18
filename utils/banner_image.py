"""导入、读取和恢复首页与设置页共用的用户头图。"""

from pathlib import Path

from PySide6.QtCore import QFile, QIODevice, QSaveFile, QSize, Qt
from PySide6.QtGui import QImage, QImageReader, QImageWriter

from utils.raster_image import raster_image_format
from utils.user_data import user_config_path

_MAX_BYTES = 32 * 1024 * 1024
_MAX_PIXELS = 24_000_000
_MAX_EDGE = 2560
_FORMATS = (b"png", b"jpeg", b"bmp", b"webp")


def custom_banner_path() -> Path | None:
    """返回已有用户头图的位置；旧配置和恢复默认后的配置均返回 None。"""
    path = Path(user_config_path("banner.png"))
    return path if path.is_file() else None


def _read_image(path: Path, *, managed: bool) -> QImage:
    # 对同一句柄验证签名、尺寸并解码，避免路径被替换后意外换用其他解码器。
    file = QFile(str(path))
    if not path.is_file() or not file.open(QIODevice.OpenModeFlag.ReadOnly):
        raise OSError("无法读取头图文件")
    try:
        if not 0 < file.size() <= _MAX_BYTES:
            raise OSError("头图文件为空或超过大小上限")
        image_format = raster_image_format(bytes(file.peek(16).data()))
        if image_format not in _FORMATS or (managed and image_format != b"png"):
            raise OSError("不支持的头图格式")
        reader = QImageReader(file, image_format)
        reader.setAutoDetectImageFormat(False)
        reader.setAutoTransform(True)
        size = reader.size()
        if size.isEmpty() or size.width() * size.height() > _MAX_PIXELS:
            raise OSError("无效的头图尺寸或像素过多")
        if max(size.width(), size.height()) > _MAX_EDGE:
            if managed:
                raise OSError("已保存的头图尺寸异常")
            scaled = size.scaled(_MAX_EDGE, _MAX_EDGE, Qt.AspectRatioMode.KeepAspectRatio)
            reader.setScaledSize(scaled.expandedTo(QSize(1, 1)))
        image = reader.read()
        if image.isNull() or max(image.width(), image.height()) > _MAX_EDGE:
            raise OSError("头图解码失败")
        return image
    finally:
        file.close()


def load_custom_banner_image() -> QImage | None:
    """读取内存中的用户头图；文件缺失、损坏或被替换时由页面使用内置头图。"""
    try:
        return _read_image(Path(user_config_path("banner.png")), managed=True)
    except OSError:
        return None


def import_banner_image(source: str | Path) -> QImage:
    """在工作线程转正并缩放本地栅格图；原子写入成功后返回图像，失败抛出 OSError。"""
    image = _read_image(Path(source), managed=False)
    image_format = (
        QImage.Format.Format_RGBA8888 if image.hasAlphaChannel() else QImage.Format.Format_RGB32
    )
    image = image.convertToFormat(image_format)
    if image.isNull():
        raise OSError("头图转换失败")
    # 只保留像素和色彩空间，不把来源文件附带的注释、地理信息或文件名写入用户配置。
    clean = QImage(
        image.constBits(), image.width(), image.height(), image.bytesPerLine(), image.format(),
    ).copy()
    if clean.isNull():
        raise OSError("头图转换失败")
    clean.setColorSpace(image.colorSpace())
    target = Path(user_config_path("banner.png"))
    target.parent.mkdir(parents=True, exist_ok=True)
    output = QSaveFile(str(target))
    if not output.open(QIODevice.OpenModeFlag.WriteOnly):
        raise OSError("无法写入头图")
    if not QImageWriter(output, b"png").write(clean) or output.size() > _MAX_BYTES:
        output.cancelWriting()
        raise OSError("头图编码失败")
    if not output.commit():
        raise OSError("保存头图失败")
    return clean


def restore_default_banner() -> None:
    """删除用户头图以恢复内置资源；重复恢复有效，磁盘错误保留给调用方处理。"""
    Path(user_config_path("banner.png")).unlink(missing_ok=True)
