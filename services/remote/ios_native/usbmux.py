"""兼容原投屏导入，日志和触控共用设备层的有线通道。"""

import sys
from typing import TYPE_CHECKING

from services.devices import ios_usbmux as _implementation

if TYPE_CHECKING:
    from services.devices.ios_usbmux import TouchError as TouchError
    from services.devices.ios_usbmux import wda_port_open as wda_port_open
    from services.devices.ios_usbmux import wda_request as wda_request

sys.modules[__name__] = _implementation
