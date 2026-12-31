"""纯解析 Android wm size 输出，为投屏和输入共享有效逻辑尺寸。"""

from core.native_backend import native_backend


def parse_wm_size(output: str) -> list[str] | None:
    """只接受独立的正整数尺寸行；有效 Override 优先于物理尺寸。"""
    return native_backend().devices.wm_size(output)
