"""规范化 Apple USB 标识供同一台设备的发现、采集和窗口绑定使用。"""

import re

_USB_ID = re.compile(r"(?:[0-9A-Fa-f]{40}|[0-9A-Fa-f]{8}-?[0-9A-Fa-f]{16})")


def is_ios_device_key(value: str) -> bool:
    """识别发现层生成的会话键，避免将名为 ios 的 ADB 网络主机判成 Apple 设备。"""
    return re.fullmatch(r"ios:[0-9a-f]{24}", value) is not None


def normalize_udid(value: object) -> str:
    """返回用于精确匹配的身份；不接受附加字符或畸形分隔符。"""
    if not isinstance(value, str) or not _USB_ID.fullmatch(value):
        return ""
    return value.replace("-", "").lower()


def contains_udid(text: str) -> bool:
    """阻止设备自定义名称或属性将完整标识带到任务和诊断文案。"""
    return bool(_USB_ID.search(text))
