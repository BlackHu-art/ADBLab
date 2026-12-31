"""应用管理、批量操作和系统工具共享应用回执判定。命令只执行一次。"""

from core.native_backend import native_backend

CLEAR_DATA_PERMISSION_DENIED = "clear_data_permission_denied"
CLEAR_DATA_PERMISSION_MESSAGE = (
    "系统拒绝通过 ADB 清除应用数据。请在手机的应用信息页手动清除；"
    "若入口也受限，请联系设备管理员或系统厂商。"
)


def clear_data_error_code(output: str = "", error: str = "") -> str:
    """分类已失败的清数据回执，沿用原提示，不推测手机的权限设置。"""
    denied = native_backend().installed_apps.receipt("denial", output, error)
    return CLEAR_DATA_PERMISSION_DENIED if denied == "permission" else ""


def write_failure(
    action: str, output: str, stderr: str | None, package: str | None = None,
) -> tuple[str, bool] | None:
    """在通知成功或发起下一次写入前确认业务回执，未确认的写入不可重放。"""
    status = native_backend().installed_apps.receipt(action, output, stderr, package)
    if status == "ok":
        return None
    diagnostic = "\n".join(part for text in (output, stderr or "") if (part := text.strip()))
    return diagnostic, status == "unknown"


def confirm_app_write(result: dict, action: str, package: str | None = None) -> dict:
    """模型结果公开前消费两路回执。保留原始执行状态和既有的上下文键。"""
    stderr = result.pop("_reply_stderr", None)
    if result.get("success") and (issue := write_failure(
        action, result.get("output", ""), stderr, package,
    )):
        result.update(success=False, error=issue[0], result_unknown=issue[1])
    return result
