"""File Explorer 的纯逻辑层：路径、命令构建和列表解析。

UI 层只负责交互和展示；这里的函数必须保持无 Qt 依赖，方便单测和后续复用。
"""

from __future__ import annotations

import logging
import posixpath
import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache

from core.native_backend import native_backend

SHELL_DANGER = re.compile(r'[;&|`$(){}!<>"\'\n\r]')
_VALID_MODE = re.compile(r"^[0-7]{3,4}$")
_FIXED_TIMESTAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}")
_MONTH_NUMBERS = {name: month for month, name in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1,
)}


def modified_sort_key(value: str) -> tuple[int, tuple[int, ...], str]:
    """完整日期、缺年日期、未知格式分组；缺年仅比较月日，不推断当前年份。"""
    value = value.strip()
    # 设备快照通常精确到秒。限定分隔符后才可用更宽松的 ISO 解析器验证日历。
    if _FIXED_TIMESTAMP.fullmatch(value):
        try:
            dt = datetime.fromisoformat(value)
        except ValueError:
            return 2, (), value
        return 0, (dt.year, dt.month, dt.day, dt.hour, dt.minute, dt.second), value
    iso = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2}) (\d{1,2}):(\d{2})(?::(\d{2}))?", value)
    month = re.fullmatch(
        r"([A-Za-z]{3})\s+(\d{1,2})(?:\s+(\d{4}|\d{1,2}:\d{2}(?::\d{2})?))?", value,
    )
    group = 0
    if iso:
        parts = tuple(int(part or 0) for part in iso.groups())
    elif month and month[1].lower() in _MONTH_NUMBERS:
        suffix = month[3] or ""
        has_year = suffix.isdigit() and len(suffix) == 4
        group = 0 if has_year else 1
        time_parts = [int(part) for part in suffix.split(":")] if ":" in suffix else []
        time_parts += [0] * (3 - len(time_parts))
        parts = (int(suffix) if has_year else 0, _MONTH_NUMBERS[month[1].lower()],
                 int(month[2]), *time_parts)
    else:
        return 2, (), value.casefold()
    try:
        # 2000 仅用于校验未知年份的月日（允许 2 月 29 日），绝不进入排序键。
        datetime(
            parts[0] if group == 0 else 2000, parts[1], parts[2], parts[3], parts[4], parts[5],
        )
    except ValueError:
        return 2, (), value.casefold()
    return group, parts, value.casefold()


@dataclass(frozen=True)
class TextPreview:
    """保存原始正文与编码策略；未编辑时绕过 Qt 文档的换行归一。"""

    raw: bytes
    text: str
    editable: bool
    truncated: bool
    newline: str
    bom: bool

    def encode(self, text: str, *, modified: bool) -> bytes:
        """仅完整 UTF-8 正文允许保存；编辑后沿用原文首个换行风格和 BOM。"""
        if not self.editable:
            raise ValueError("Incomplete or invalid UTF-8 text cannot be saved")
        if not modified:
            return self.raw
        normalized = text.replace("\r\n", "\n").replace("\r", "\n")
        return (b"\xef\xbb\xbf" if self.bom else b"") + normalized.replace(
            "\n", self.newline,
        ).encode("utf-8")


def decode_text_preview(raw: bytes, byte_limit: int) -> TextPreview:
    """先以原始字节判断截断，解码替代字符仅用于只读展示。"""
    truncated = len(raw) > byte_limit
    visible = raw[:byte_limit]
    valid = True
    try:
        text = visible.decode("utf-8-sig")
    except UnicodeDecodeError:
        valid = False
        text = visible.decode("utf-8-sig", errors="replace")
    newline = re.search(r"\r\n|\r|\n", text)
    return TextPreview(
        raw, text, valid and not truncated, truncated,
        newline.group() if newline else "\n", raw.startswith(b"\xef\xbb\xbf"),
    )


@dataclass(frozen=True)
class FileEntry:
    name: str
    file_type: str
    size_text: str
    modified: str
    size: int
    is_dir: bool
    is_symlink: bool = False


@dataclass(frozen=True)
class DirectoryListing:
    """完整校验后交付的目录快照，名称来自独立原始字段而非展示文本。"""

    entries: tuple[FileEntry, ...]
    symlink_targets: dict[str, str]


def native_directory_order(
    rows: tuple[FileEntry, ...], *, by_size: bool, descending: bool, cancelled: Callable[[], bool],
) -> tuple[FileEntry, ...] | None:
    """只按当前快照重排。特殊日期或不完整的排列交还原分片算法，不重新读取设备。"""
    backend = native_backend()
    if backend is None or cancelled():
        return None
    # 旧式日期通常在前几行就能识别。先确认列宽，避免为整列分配无用的跨语言副本。
    if not by_size and any(len(row.modified) != 19 and row.name != ".." for row in rows):
        return None
    groups = bytes(0 if row.name == ".." else 1 if row.is_dir else 2 for row in rows)
    sizes = [row.size for row in rows] if by_size else None
    dates = None if by_size else "\0".join(row.modified for row in rows)
    if cancelled():
        return None
    try:
        order = backend.directory_order(groups, descending, sizes, dates)
    except (UnicodeEncodeError, OverflowError):
        return None
    except (TypeError, ValueError, RuntimeError) as exc:
        logging.getLogger(__name__).warning(
            "原生目录排序失败，改用分片排序（%s）", type(exc).__name__,
        )
        return None
    if order is None or cancelled():
        return None
    # 返回值是文件操作目标的索引。提交前要确认每一行都恰好出现一次。
    seen = bytearray(len(rows))
    ordered = []
    for index in order:
        if type(index) is not int or not 0 <= index < len(rows) or seen[index]:
            break
        seen[index] = 1
        ordered.append(rows[index])
    else:
        if len(ordered) == len(rows):
            return tuple(ordered)
    logging.getLogger(__name__).warning("原生目录排序返回无效行号，改用分片排序")
    return None


DIRECTORY_LIST_PREFIX = b"ADBLAB_LIST_V1\0"
DIRECTORY_LIST_LIMIT = 8 * 1024 * 1024
# 小目录扫描只需零点几毫秒，避免在首次浏览时为它加载整个原生模块。
_NATIVE_DIRECTORY_BYTES = 32 * 1024

# 正式读取后不重试。状态、尾部和完整路径都要匹配，外层 find 即使吞掉子命令失败，
# 连续空字段也会使整份 V1 数据无效。路径始终来自位置参数，不拼入脚本源码。
# 失败函数和逐项脚本合计不超过旧脚本的 176 字节，保留长路径的可用空间。
_DIRECTORY_FAIL = r'die() { printf "\0\0\0\0\0\0";exit 1;}; '
_DIRECTORY_EACH = (
    r'for p do printf "%s\0" "${p##*/}"&&stat -c "%A|%s|%y" -- "$p"&&printf "\0"'
    r'&&{ [ ! -L "$p" ]||readlink -- "$p"; }&&printf "\0"||die;done'
)

# find 按系统参数上限分组。从六项起探测固定路径。普通条目每 32 项合并输出，
# 因为部分设备的 printf 也需要启动子进程。链接目标直接输出，保留末尾换行。
_DIRECTORY_GROUP = " ".join(line.strip() for line in r"""
    record() { IFS= read -r m; };
    finish() {
        record && [ "$m" = ok ] && record && [ "$m" = end ] || return 1;
        m=; if record || [ -n "$m" ]; then return 1; fi;
        return 0;
    };
    meta() { f=$1; shift; stat -c "$f" -- "$@" && printf "%s\n" ok end || printf "failed\n"; };
    capable() { record && [ "$m" = / ] && record && [ "$m" = /. ] && finish; };
    flush() { [ "$#" -eq 0 ] || printf "%s\0%s\n\0\0" "$@"; };
    batch() {
        n=0;
        for p in "$@"; do
            record || return 1;
            case "$m" in *"|$p") m=${m%"|$p"};; *) return 1;; esac;
            if [ "$n" -eq 0 ]; then set --; fi;
            if [ -L "$p" ]; then
                flush "$@" || return 1;
                printf "%s\0%s\n\0" "${p##*/}" "$m" && readlink -- "$p" && printf "\0" || return 1;
                n=0;
            else
                set -- "$@" "${p##*/}" "$m"; n=$#;
                if [ "$n" -ge 64 ]; then flush "$@" || return 1; n=0; fi;
            fi;
        done;
        finish || return 1;
        [ "$n" -eq 0 ] || flush "$@";
    };
    if [ "$#" -ge 6 ] && meta "%n" / /. 2>/dev/null | capable; then
        meta "%A|%s|%y|%n" "$@" | batch "$@" || die;
        exit 0;
    fi;
""".splitlines() if line.strip())


def directory_list_command(path: str) -> str:
    """以 NUL 分隔名称、stat 元数据及链接目标，不用 ls 展示格式反推身份。"""
    if not path.startswith("/") or any(char in path for char in "\0\r\n"):
        raise ValueError("目录路径无效，请重新选择目录。")
    directory = shell_quote(path.rstrip("/") + "/")
    # 按 su 二次引用后的字节数预留旧版 ADB 的 4 KiB 载荷。长路径仅用短脚本，不截断路径。
    script = _DIRECTORY_FAIL
    if len(shell_quote(directory).encode("utf-8", "surrogatepass")) <= 2400:
        script += _DIRECTORY_GROUP + " "
    script += _DIRECTORY_EACH
    return (
        "printf 'ADBLAB_LIST_V1\\0' && "
        f"find {directory} -mindepth 1 -maxdepth 1 "
        f"-exec sh -c {shell_quote(script)} sh {{}} +"
    )


_DIRECTORY_STAT = re.compile(
    r"([bcdlps-][rwxSsTt-]{9})\|(\d+)\|"
    r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})(?:\.\d+)? [+-]\d{4}\n"
)


def _directory_rows(raw: bytes) -> Iterator[tuple[str, int, str, bool, str | None]]:
    """兼容路径保留原有错误分类和 Unicode 数字语义，任何一项失败都不交付快照。"""
    if not raw.endswith(b"\0") or raw.count(b"\0") % 3 != 1:
        raise ValueError("设备目录列表不完整。")
    fields = iter(raw.split(b"\0"))
    next(fields)  # 协议头已验证，末尾空字段不组成记录。
    names: set[str] = set()
    for encoded_name, encoded_stat, encoded_target in zip(fields, fields, fields):
        name = encoded_name.decode()
        metadata = encoded_stat.decode()
        target = encoded_target.decode()
        if (not name or name in {".", ".."} or name in names
                or "/" in name or "\r" in name or "\n" in name):
            raise ValueError("目录包含无法安全操作的文件名，请在设备端重命名后刷新。")
        match = _DIRECTORY_STAT.fullmatch(metadata)
        if match is None:
            raise ValueError("设备不支持所需的文件元数据格式。")
        mode, size_text, modified = match.groups()
        if len(size_text) > 19 or (size := int(size_text)) > (1 << 63) - 1:
            raise ValueError("设备返回的文件尺寸超出支持范围。")
        if mode[0] == "l":
            if not target.endswith("\n") or len(target) <= 1:
                raise ValueError("设备返回的链接信息不完整。")
        elif target:
            raise ValueError("设备返回的文件类型不一致，请刷新后重试。")
        names.add(name)
        yield name, size, modified, mode[0] == "d", target[:-1] if target else None


def parse_directory_listing(raw: bytes) -> DirectoryListing:
    """整份严格解码后才交付，名称、链接、分组和大小写比较统一遵循 Python 语义。"""
    if len(raw) > DIRECTORY_LIST_LIMIT or not raw.startswith(DIRECTORY_LIST_PREFIX):
        raise ValueError("设备目录列表格式不受支持或过大。")
    folders: list[FileEntry] = []
    files: list[FileEntry] = []
    targets: dict[str, str] = {}
    backend = native_backend() if len(raw) >= _NATIVE_DIRECTORY_BYTES else None
    size_labels = None
    if backend and backend.directory_with_sizes:
        prepared = backend.directory_with_sizes(raw)
        parsed, labels = prepared if prepared is not None else (None, None)
        if labels is not None and parsed is not None:
            # 显示列异常只撤回格式化结果，复用已校验的原始字段，不重读设备。
            values = labels.split("\0") if isinstance(labels, str) else []
            if len(values) == len(parsed[0]):
                size_labels = iter(values)
            else:
                logging.getLogger(__name__).warning("原生目录大小显示列不完整，改用本地格式化")
    else:
        parsed = backend.directory_listing(raw) if backend else None
    records = zip(*parsed, strict=True) if parsed is not None else _directory_rows(raw)
    for name, size, modified, is_dir, target in records:
        is_symlink = target is not None
        if target is not None:
            targets[name] = target
        size_text = next(size_labels) if size_labels is not None else None
        rows = folders if is_dir or is_symlink else files
        rows.append(FileEntry(
            name, "Folder" if is_dir else "Link" if is_symlink else extension_label(name),
            "-" if is_dir else size_text or _format_bytes(size), modified, size, is_dir, is_symlink,
        ))
    folders.sort(key=lambda item: item.name.lower())
    files.sort(key=lambda item: item.name.lower())
    folders.extend(files)
    return DirectoryListing(tuple(folders), targets)


@dataclass(frozen=True)
class PreviewVersion:
    """远端原始文件版本；时间保留设备提供的纳秒文本，避免展示格式丢失精度。"""

    size: int
    inode: int
    modified: str
    changed: str


def parse_preview_version(output: str) -> PreviewVersion | None:
    """只接受细粒度 stat 结果；不支持格式或仅整秒时间的设备不复用预览缓存。

    元数据用于页面会话内的新鲜度检查，不代表文件内容哈希；显式刷新始终失效。
    """
    parts = output.strip().split("|")
    if len(parts) != 4 or not parts[0].isdigit() or not parts[1].isdigit():
        return None
    timestamp = r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.(\d{9}) [+-]\d{4}"
    modified = re.fullmatch(timestamp, parts[2])
    changed = re.fullmatch(timestamp, parts[3])
    if modified is None or changed is None:
        return None
    if modified.group(1) == changed.group(1) == "000000000":
        return None
    return PreviewVersion(int(parts[0]), int(parts[1]), parts[2], parts[3])


def preview_version_command(path: str) -> str:
    """读取原始字节数、inode 和两个精细时间，不通过 ls 的展示字段判断版本。"""
    return f"stat -c '%s|%i|%y|%z' -- {shell_quote(path)}"


def safe_name(name: str) -> bool:
    """校验单个文件名，阻止路径穿越和 shell 元字符进入命令字符串。"""
    return (
        bool(name)
        and name not in {".", ".."}
        and "/" not in name
        and "\\" not in name
        and not SHELL_DANGER.search(name)
    )


def device_path(*parts: str) -> str:
    """Android 路径遵循 POSIX 规则，文件名中的冒号不能被宿主解释为盘符。"""
    return posixpath.join(*parts)


def root_command(cmd: str, use_root: bool) -> str:
    if not use_root:
        return cmd
    return f"su -c {shell_quote(cmd)}"


def shell_quote(value: str) -> str:
    """用单引号包裹远端 shell 参数，避免空格、$、双引号等字符被二次解释。"""
    return "'" + value.replace("'", "'\"'\"'") + "'"


def parse_ls_line(line: str) -> dict[str, str] | None:
    """解析 toybox、busybox 或 coreutils 产生的一行 ls -la 输出。"""
    text = line.rstrip("\r\n")
    tokens = list(re.finditer(r"\S+", text))
    parts = [token.group() for token in tokens]
    if len(parts) < 6:
        return None
    perms = parts[0]
    index = 1
    if index < len(parts) and _is_size_token(parts[index]):
        index += 1
    if index + 2 >= len(parts):
        return None
    owner = parts[index]
    group = parts[index + 1]
    index += 2

    size_index = None
    for cursor in range(index, len(parts)):
        if _is_size_token(parts[cursor]):
            size_index = cursor
            break
    if size_index is None or size_index + 1 >= len(parts):
        return None

    # 元数据按字段解析，文件名仍取原始文本，防止连续空白被折叠后指向错误路径。
    modified, name = _split_modified_name(text[tokens[size_index + 1].start() :])
    if not name:
        return None
    return {
        "perms": perms,
        "owner": owner,
        "group": group,
        "size": parts[size_index],
        "modified": modified,
        "name": name,
    }


def extension_label(name: str) -> str:
    return name.rsplit(".", 1)[-1].upper() if "." in name else "File"


def safe_int(value: str | int) -> int:
    try:
        return int(str(value).replace(",", ""))
    except (ValueError, AttributeError):
        return 0


def format_size(value: str | int) -> str:
    if not _is_size_token(str(value)):
        return "-"
    return _format_bytes(safe_int(value))


@lru_cache(maxsize=256)
def _format_bytes(value: int) -> str:
    """只复用已验证的字节数，缓存不持有路径、名称或目录快照。"""
    size = float(value)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024:
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


def _is_size_token(value: str) -> bool:
    return bool(re.fullmatch(r"\d[\d,]*", str(value)))


def _split_modified_name(value: str) -> tuple[str, str]:
    # ls 在时间和名称之间只输出一个分隔符，其后的空白属于文件身份。
    time_or_year = r"(?:\d{1,2}:\d{2}(?::\d{2})?|\d{4})"
    for pattern in (
        rf"([A-Za-z]{{3}}\s+\d{{1,2}}\s+{time_or_year})[ \t](.*)",
        rf"(\d{{4}}-\d{{2}}-\d{{2}}\s+{time_or_year})[ \t](.*)",
        r"([A-Za-z]{3}\s+\d{1,2})[ \t](.*)",
    ):
        match = re.fullmatch(pattern, value)
        if match:
            return " ".join(match[1].split()), match[2]
    return "", ""


def parse_ls_output(output: str) -> tuple[list[FileEntry], dict[str, str]]:
    """解析列表并保留链接身份；ls 的链接权限位不能证明目标是目录。"""
    rows: list[FileEntry] = []
    symlink_targets: dict[str, str] = {}
    for line in output.splitlines():
        if not line.strip() or line.startswith("total"):
            continue
        if line.lstrip().startswith(("Permission denied", "ls:")):
            continue
        entry = parse_ls_line(line)
        if not entry:
            continue

        name_part = entry["name"]
        is_symlink = entry["perms"].startswith("l")
        if is_symlink:
            # 展示协议无法区分名称/目标中的分隔串，歧义条目不得用于变更操作。
            if len(re.findall(r"(?= -> )", name_part)) != 1:
                continue
            name, target = name_part.split(" -> ", 1)
            if not target:
                continue
        else:
            name = name_part
        if not name or name in (".", "..") or "/" in name or "\0" in name:
            continue
        if is_symlink:
            symlink_targets[name] = target

        is_dir = entry["perms"].startswith("d")
        rows.append(
            FileEntry(
                name=name,
                file_type="Folder" if is_dir else "Link" if is_symlink else extension_label(name),
                size_text="-" if is_dir else format_size(entry["size"]),
                modified=entry["modified"],
                size=safe_int(entry["size"]),
                is_dir=is_dir,
                is_symlink=is_symlink,
            )
        )

    rows.sort(key=lambda item: (not (item.is_dir or item.is_symlink), item.name.lower()))
    return rows, symlink_targets


def link_target_type_command(path: str) -> str:
    """单次只读查询链接目标类型，路径始终按设备 shell 参数引用。"""
    quoted = shell_quote(path)
    return (
        f"if [ -d {quoted} ]; then printf directory; "
        f"elif [ -f {quoted} ]; then printf file; "
        f"elif [ -L {quoted} ] && [ ! -e {quoted} ]; then printf missing; "
        "else printf unavailable; fi"
    )



def parse_mode(raw_mode: str) -> str | None:
    """解析设备返回的权限模式；无法确认时不伪造默认权限。"""
    mode = (raw_mode or "").strip()
    if not _VALID_MODE.fullmatch(mode):
        return None
    # 保留可能存在的 setuid/setgid/sticky 高位，调用方只编辑后三位。
    return mode


def mode_from_permissions(states: dict[tuple[str, str], bool]) -> str:
    mode_parts: list[str] = []
    for col in ("owner", "group", "other"):
        value = (
            (4 if states.get((col, "r")) else 0)
            + (2 if states.get((col, "w")) else 0)
            + (1 if states.get((col, "x")) else 0)
        )
        mode_parts.append(str(value))
    return "".join(mode_parts)


def ls_command(path: str) -> str:
    return f"ls -la {shell_quote(path)} 2>&1"


def head_command(path: str, byte_limit: int) -> str:
    return f"head -c {int(byte_limit)} {shell_quote(path)}"


def copy_for_root_pull_command(src: str, dst: str) -> str:
    return f"dd if={shell_quote(src)} of={shell_quote(dst)} && chmod 644 {shell_quote(dst)}"


def resolve_text_target_command(path: str) -> str:
    """用标记包裹 readlink 原始输出，交由调用方剥离单个分隔换行并验证身份。"""
    quoted = shell_quote(path)
    # 不同 readlink 对已带换行的文件名可能省略分隔符，显式关闭自动换行，
    # 再由 printf 添加固定边界。命令替换同样会吞掉末尾换行，不能中转至变量。
    return (
        f"[ -f {quoted} ] && [ -w {quoted} ] && "
        f"printf 'ADBLAB_TARGET:' && readlink -f -n -- {quoted} && printf '\\n:END'"
    )


def publish_text_command(target: str, directory: str, uploaded: str) -> str:
    """复制原权限和所有权至同目录新文件，完整写入后原子替换实际目标。"""
    staged = shell_quote(f"{directory}/ready")
    return (
        f"cp -p -- {shell_quote(target)} {staged} && "
        f"cat -- {shell_quote(uploaded)} > {staged} && "
        f"mv -f -- {staged} {shell_quote(target)}"
    )


def prepare_text_directory_command(directory: str) -> str:
    """独占创建目录并留下归属标记，取消导致返回丢失时仍可安全清理。"""
    token = posixpath.basename(directory)
    return (
        f"mkdir -m 700 -- {shell_quote(directory)} && "
        f"printf %s {shell_quote(token)} > {shell_quote(f'{directory}/owner')}"
    )


def cleanup_text_directory_command(directory: str) -> str:
    """只删除本次独占目录的已知文件；拒绝递归扩展清理范围。"""
    token = posixpath.basename(directory)
    return (
        f"if [ ! -e {shell_quote(directory)} ]; then exit 0; fi; "
        f"[ ! -L {shell_quote(directory)} ] && "
        f'[ "$(cat -- {shell_quote(f"{directory}/owner")})" = {shell_quote(token)} ] && '
        f"rm -f -- {shell_quote(f'{directory}/upload')} {shell_quote(f'{directory}/ready')}"
        f" {shell_quote(f'{directory}/owner')}"
        f" && rmdir -- {shell_quote(directory)}"
    )


def mkdir_command(path: str) -> str:
    return f"mkdir -p {shell_quote(path)}"


def touch_command(path: str) -> str:
    return f"touch {shell_quote(path)}"


def move_command(src: str, dst: str) -> str:
    return f"mv {shell_quote(src)} {shell_quote(dst)}"


def rename_command(src: str, dst: str) -> str:
    """拒绝检查时已存在的目标；命令跳过或未完成移动均明确返回失败。"""
    source, target = shell_quote(src), shell_quote(dst)
    # -L 单独覆盖悬空链接；-T 禁止把执行前才出现的目录解释成目标容器。
    # -n 可能在跳过时返回零，因此还须确认源已消失且新路径确实存在。
    # 检查后的设备侧并发改写受 mv 实现约束，不承诺原子无覆盖。
    return (
        f"if [ -e {target} ] || [ -L {target} ]; then "
        "printf '%s\\n' 'Destination already exists; choose a different name.' >&2; exit 1; fi; "
        f"mv -nT -- {source} {target} || exit $?; "
        f"if [ ! -e {source} ] && [ ! -L {source} ] && "
        f"{{ [ -e {target} ] || [ -L {target} ]; }}; then :; else "
        "printf '%s\\n' 'Rename was not completed; refresh and try again.' >&2; exit 1; fi"
    )


def delete_command(path: str) -> str:
    """构造递归删除命令；path 必须由目录列表校验后拼出，不能来自原始输入。

    shell_quote 只防止 shell 重解释，不证明删除目标正确；"/"、".." 等边界由调用方排除。
    """
    return f"rm -rf {shell_quote(path)}"


def copy_command(src: str, dst: str) -> str:
    return f"cp -R {shell_quote(src)} {shell_quote(dst)}"


def stat_mode_command(path: str) -> str:
    return f"stat -c %a {shell_quote(path)}"


def chmod_command(mode: str, path: str) -> str:
    """构造权限修改命令；mode 必须是 parse_mode 或权限复选框产生的 3-4 位八进制值。

    这里不给 mode 加引号，调用方不得把任意文本拼入；路径逐参数 quote。
    """
    return f"chmod {mode} {shell_quote(path)}"


def install_apk_command(path: str) -> str:
    return f"pm install -r {shell_quote(path)}"


def script_command(path: str, use_root: bool) -> str:
    """构造设备脚本执行命令；属于显式危险操作，路径必须先经目录列表校验。

    Root 打开时先补执行位再运行，不能把用户输入直接当命令文本。
    """
    if use_root:
        return f"chmod +x {shell_quote(path)} && sh {shell_quote(path)}"
    return f"sh {shell_quote(path)}"


def folder_size_command(path: str) -> str:
    return f"du -sh {shell_quote(path)}"
