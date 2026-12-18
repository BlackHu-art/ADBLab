"""在现有日志导出监督范围内运行文本、设备采集和诊断包任务。"""

from pathlib import Path

from PySide6.QtCore import QThread, Signal

from services.logs.devices import CollectionError
from services.logs.export import ExportRequest, export


class DeviceLogExportWorker(QThread):
    """关闭及取消都通过中断请求停止，临时文件由服务清理。"""

    completed = Signal(bool, str)

    def __init__(self, request: ExportRequest, destination: str, parent):
        super().__init__(parent)
        self.request = request
        self.destination = Path(destination)

    def run(self) -> None:
        try:
            notice = export(self.request, self.destination, self.isInterruptionRequested)
        except InterruptedError:
            self.completed.emit(False, "已取消导出")
        except CollectionError as exc:
            self.completed.emit(False, str(exc))
        except (OSError, ValueError, RuntimeError, OverflowError) as exc:
            self.completed.emit(False, f"请检查工具、保存位置和日志文件（{type(exc).__name__}）")
        else:
            self.completed.emit(True, notice)
