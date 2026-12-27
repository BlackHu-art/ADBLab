"""定义 Controller 向界面发布状态和业务结果的 Qt 信号。

位于 controllers 包内，避免 controllers → gui 的包级循环依赖（ADR 分层）。
"""

from PySide6.QtCore import QMetaObject, QObject, Signal


def disconnect_model_signal(connection: object) -> None:
    """只解绑本次接线的 Qt 句柄；注入的非 Qt 信号可能不返回句柄。"""
    if isinstance(connection, QMetaObject.Connection) and connection:
        QObject.disconnect(connection)


class ADBControllerSignals(QObject):
    """集中维护 ADB Controller 的界面输出信号契约。"""

    devices_updated = Signal(list)
    device_refresh_superseded = Signal()  # 过期刷新已结束；界面仅恢复仍等待本次结果的扫描状态。
    device_info_updated = Signal(str, dict)
    screenshot_captured = Signal(str, str)  # 兼容信号：设备、单张截图路径
    screenshot_batch_ready = Signal(list)  # 一次操作终态中的有序成功路径
    logs_retrieved = Signal(str, str)
    operation_completed = Signal(str, bool, str)
    connection_completed = Signal(str, bool)  # 参数：IP 连接请求标识、是否已确认连接。
    action_result_changed = Signal(object)  # 参数：带请求身份与来源分区的 ActionResult。
    text_input = Signal(str, str)
    current_package_received = Signal(str, str)

    record_finished = Signal()
    record_target_finished = Signal(str, str)  # 参数：批次标识、设备
    record_target_retryable = Signal(str, str)  # 录制已结束但下载失败，保留原批次供用户重试保存。
    monkey_target_finished = Signal(str, str)  # 参数：批次标识、设备
    monkey_preparation_finished = Signal(str, dict)  # 参数：准备请求标识、完整目标包信息
    run_record_ready = Signal(object)  # 参数：已结束运行的 RunRecord，由组合根持久化
