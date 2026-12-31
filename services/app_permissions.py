"""按活动包、Android 用户和缩进边界解析权限，不猜测匿名授权状态。"""

from __future__ import annotations

from typing import TYPE_CHECKING

from core.native_backend import native_backend
from services.apps.package_details import package_snapshot

if TYPE_CHECKING:
    from _adblab_native import PackageSnapshot


def is_permission_name(value: object) -> bool:
    """接受分段权限名及 Android 支持的 Unicode、美元符和连字符。

    控制字符与小节分隔仍拒绝；该校验不能替代写入端的 shell 参数引用。
    """
    return isinstance(value, str) and native_backend().package_snapshot.is_permission_name(value)


def parse_package_permissions(
    output: str | PackageSnapshot, user_id: int, *, package_name: str | None = None,
) -> tuple[list[str], list[str], list[tuple[str, bool]]]:
    """解析单个活动包的声明、请求和指定用户授权，保留转储中的顺序。

    接受完整转储或单个明确 Package 块的截取；未知结构返回空列表。
    共享 UID 仅连接到身份完全匹配的唯一 SharedUser 块。
    运行时权限必须位于指定 User 块，缺失身份时不回退用户 0 或匿名小节。
    相互矛盾的重复授权不作为已知状态返回；非法用户编号属于调用方错误。
    """
    if type(user_id) is not int or user_id < 0:
        raise ValueError("Android 用户编号必须是具体的非负整数")
    data = (package_snapshot(package_name, output, user_id=user_id, permissions=True)
            if isinstance(output, str) else output)
    if data.package != package_name or data.user != str(user_id):
        raise ValueError("权限快照与请求的包或用户不匹配")
    return data.permissions or ([], [], [])
