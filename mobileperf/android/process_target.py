"""统一性能采集进程名的安全边界与跨平台文件身份。"""

import re
from collections.abc import Iterable, Mapping

_SAFE_COMPONENT = re.compile(r"[A-Za-z0-9_.]+")


def unique_process_pids(
    packages: Iterable[str], rows: Iterable[Mapping[str, object]],
    *, conflicts: Iterable[int] = (),
) -> dict[str, int]:
    """只返回本轮完整名称和身份唯一的正 PID，不根据行序或不同 ps 方言的列猜测用户。"""
    targets = set(packages)
    matches: dict[str, tuple[int, object] | None] = {}
    # 受限快照显式携带筛选前的冲突。旧适配器返回全表，也要核对未选中的名称。
    owners: dict[int, str | None] = dict.fromkeys(conflicts)
    for row in rows:
        name = row.get("proc_name")
        pid = row.get("pid")
        if type(pid) is not int or pid <= 0 or not isinstance(name, str):
            continue
        if owners.setdefault(pid, name) != name:
            owners[pid] = None
        if name not in targets:
            continue
        candidate = (pid, row.get("uid"))
        if matches.setdefault(name, candidate) != candidate:
            matches[name] = None
    return {
        name: row[0] for name, row in matches.items()
        if row is not None and owners[row[0]] == name
    }


def is_safe_process_name(value: str) -> bool:
    """允许包名及单个冒号分隔的子进程名，拒绝路径和 shell 元字符。"""
    parts = value.split(":")
    return len(parts) <= 2 and all(
        _SAFE_COMPONENT.fullmatch(part) is not None
        and not part.startswith(".") and ".." not in part
        for part in parts
    )


def process_file_segment(process: str) -> str:
    """保留主进程旧文件名；编码子进程的冒号和大写字母以兼容大小写不敏感文件系统。

    百分号不在合法输入内，编码可逆且不会与普通主进程名或其他子进程混淆。
    """
    if not is_safe_process_name(process):
        raise ValueError("无效的性能采集进程名。")
    if ":" not in process:
        return process
    return "".join(f"%{ord(char):02X}" if char == ":" or char.isupper() else char
                   for char in process)
