"""管理 ADB 产物的独占发布；非空校验只用于录屏和安装包，不影响普通下载。"""

from __future__ import annotations

import os
import re
import shlex
import stat

PUBLISH_CONFLICT = "保存目标已被占用，请重试或选择其他名称。"
PUBLISH_UNAVAILABLE = "无法安全写入新文件，请选择其他保存目录。"


class ArtifactError(ValueError):
    """可直接翻译的本地校验提示，不夹带设备返回值或文件系统路径。"""


def publish_new_file(staged: str, destination: str | os.PathLike[str]) -> None:
    """原子发布全新文件，目标已被占用时拒绝覆盖；调用方负责清理同目录暂存路径。"""
    try:
        if os.name == "nt":
            # Windows 的 rename 拒绝替换已有目标，也适用于不支持硬链接的卷。
            os.rename(staged, destination)
        else:
            # POSIX 的 rename 会覆盖目标，同卷 link 才能在一次操作中发布并检查冲突。
            os.link(staged, destination)
    except FileExistsError as exc:
        raise ArtifactError(PUBLISH_CONFLICT) from exc
    except OSError as exc:
        raise ArtifactError(PUBLISH_UNAVAILABLE) from exc


def validate_pulled_artifact(path: str, output: str = "") -> int:
    """仅接受非空普通文件，单文件拉取报告了字节数时也要与实际长度一致。"""
    try:
        metadata = os.lstat(path)
    except OSError as exc:
        raise ArtifactError("无法检查本地文件，请检查保存目录后重试。") from exc
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_size <= 0:
        raise ArtifactError("文件为空或类型异常，请重新获取。")
    # 部分客户端在标准输出末尾附带传输统计，旧版或静默模式可能没有该字段。
    summary = re.search(r"\(([0-9]{1,20}) bytes in [0-9.]+s\)\s*$", output)
    if summary and int(summary[1]) != metadata.st_size:
        raise ArtifactError("下载文件大小与传输结果不符，请重新获取。")
    return metadata.st_size


def artifact_size_command(remote_path: str) -> str:
    """构造只读设备命令。旧设备没有兼容的 stat 时从文件本身读取字节数。"""
    if not remote_path.startswith("/") or any(char in remote_path for char in "\0\r\n"):
        raise ArtifactError("无法确认设备文件路径，请重新获取。")
    # 部分 ADB 客户端即使成功也只在标准错误中报告已收到的长度，不能据此推断源文件大小。
    return (
        f'p={shlex.quote(remote_path)}; [ -f "$p" ] || exit 1; '
        'size=$(stat -Lc %s "$p" 2>/dev/null) || size=$(wc -c < "$p") || exit 1; '
        'printf "%s" "$size"'
    )


def check_artifact_size(local_size: int, success: bool, output: str) -> None:
    """发布前核对设备端长度，查询失败或输出不完整时保留旧文件与设备源文件。"""
    value = output.strip()
    if not success or not re.fullmatch(r"[0-9]{1,20}", value):
        raise ArtifactError("无法确认设备文件大小，请检查连接和读取权限后重试。")
    if int(value) != local_size:
        raise ArtifactError("下载文件大小与设备源文件不符，请重新获取。")
