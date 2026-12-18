"""验证共用头图的有界解码、原子替换、独立存储及恢复默认。"""

import os
import struct
import subprocess
import sys

import pytest
from PySide6.QtGui import QColor, QImage

from utils import banner_image
from utils.user_data import user_config_path


@pytest.fixture
def banner_root(tmp_path, monkeypatch):
    for variable in ("LOCALAPPDATA", "XDG_CONFIG_HOME"):
        monkeypatch.setenv(variable, str(tmp_path))
    monkeypatch.setattr(banner_image, "user_config_path", user_config_path)
    return tmp_path


def _write_image(path, color, *, width=12, height=7, format_name="png"):
    image = QImage(width, height, QImage.Format.Format_RGBA8888)
    image.fill(QColor(color))
    image.setText("Description", "private original location")
    assert image.save(str(path), format_name)


def test_banner_survives_source_move_and_restart_then_resets(banner_root):
    source = banner_root / "photo.dat"
    _write_image(source, "#80402010")
    assert banner_image.custom_banner_path() is None
    assert banner_image.load_custom_banner_image() is None
    result = banner_image.import_banner_image(source)
    assert result.pixelColor(0, 0) == QColor("#80402010")
    assert not result.textKeys()
    target = banner_image.custom_banner_path()
    assert target is not None and target.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
    assert list(target.parent.iterdir()) == [target]
    source.rename(banner_root / "moved-photo.dat")

    # 新解释器只有用户目录，没有原始路径、上次导入返回的 QImage 或 Qt 图片缓存。
    script = (
        "from utils.banner_image import load_custom_banner_image; "
        "print(hex(load_custom_banner_image().pixelColor(0, 0).rgba()))"
    )
    restarted = subprocess.run(
        [sys.executable, "-c", script], env=os.environ.copy(), capture_output=True, text=True,
        timeout=10, check=True,
    )
    assert restarted.stdout.strip() == "0x80402010"
    _write_image(source, "blue")
    assert banner_image.import_banner_image(source).pixelColor(0, 0) == QColor("blue")
    assert banner_image.custom_banner_path() == target
    assert list(target.parent.iterdir()) == [target]
    banner_image.restore_default_banner()
    banner_image.restore_default_banner()
    assert not target.exists() and banner_image.load_custom_banner_image() is None


@pytest.mark.parametrize("failure", ["invalid", "signature", "limit", "file-size", "commit"])
def test_failed_import_preserves_current_image(banner_root, monkeypatch, failure):
    source = banner_root / "source"
    _write_image(source, "red")
    banner_image.import_banner_image(source)
    target = banner_image.custom_banner_path()
    previous = target.read_bytes()
    _write_image(source, "blue")
    if failure == "invalid":
        source.write_bytes(b"\x89PNG\r\n\x1a\ncorrupt")
    elif failure == "signature":
        source.write_text('<svg xmlns="http://www.w3.org/2000/svg"/>', encoding="utf-8")
    elif failure == "limit":
        monkeypatch.setattr(banner_image, "_MAX_PIXELS", 50)
    elif failure == "file-size":
        monkeypatch.setattr(banner_image, "_MAX_BYTES", source.stat().st_size - 1)
    else:
        monkeypatch.setattr(banner_image.QSaveFile, "commit", lambda self: False)
    with pytest.raises(OSError):
        banner_image.import_banner_image(source)
    assert target.read_bytes() == previous
    assert list(target.parent.iterdir()) == [target]


def test_jpeg_orientation_applied_before_storing_scaled_pixels(banner_root):
    source = banner_root / "phone.jpg"
    _write_image(source, "orange", width=4000, height=2000, format_name="jpeg")
    # JPEG APP1 内写入标准 TIFF Orientation=6，等价于手机照片顺时针旋转 90°。
    exif = (b"Exif\0\0II" + struct.pack("<HIH", 42, 8, 1)
            + struct.pack("<HHIHHI", 0x112, 3, 1, 6, 0, 0))
    jpeg = source.read_bytes()
    source.write_bytes(jpeg[:2] + b"\xff\xe1" + struct.pack(">H", len(exif) + 2) + exif + jpeg[2:])
    result = banner_image.import_banner_image(source)
    saved = banner_image.load_custom_banner_image()
    assert saved is not None
    assert result.size().toTuple() == saved.size().toTuple() == (1280, 2560)


@pytest.mark.parametrize("format_name", ["bmp", "webp"])
def test_other_supported_rasters_normalize_to_png(banner_root, format_name):
    source = banner_root / "photo.bin"
    _write_image(source, "green", format_name=format_name)
    assert banner_image.import_banner_image(source).size().toTuple() == (12, 7)
    assert banner_image.custom_banner_path().read_bytes().startswith(b"\x89PNG\r\n\x1a\n")


def test_damaged_managed_file_falls_back_and_can_be_removed(banner_root):
    source = banner_root / "valid.png"
    _write_image(source, "blue")
    banner_image.import_banner_image(source)
    target = banner_image.custom_banner_path()
    target.write_bytes(b"damaged")
    assert banner_image.load_custom_banner_image() is None
    banner_image.restore_default_banner()
    assert banner_image.custom_banner_path() is None
