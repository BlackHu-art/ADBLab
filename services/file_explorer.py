"""File Explorer 的纯逻辑层：路径、命令构建和列表解析。

UI 层只负责交互和展示；这里的函数必须保持无 Qt 依赖，方便单测和后续复用。
"""

from __future__ import annotations

import posixpath
import re
from collections import OrderedDict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from functools import lru_cache
from typing import TYPE_CHECKING, overload

from core.native_backend import native_backend

if TYPE_CHECKING:
    from _adblab_native import DirectorySnapshot

SHELL_DANGER = re.compile(r'[;&|`$(){}!<>"\'\n\r]')
_VALID_MODE = re.compile(r"^[0-7]{3,4}$")


def modified_sort_key(value: str) -> tuple[int, tuple[int, ...], str]:
    """旧调用者仍取元组键，日历、缺年和未知格式与快照使用同一规则。"""
    group, parts, label = native_backend().directory_modified_key(value)
    return group, tuple(parts), label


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


class DirectoryRows(Sequence[FileEntry]):
    """只在读取可见行时构造显示对象。页缓存随本次排列一起释放。"""

    PAGE_SIZE = 128

    def __init__(self, snapshot: DirectorySnapshot):
        self._snapshot = snapshot
        self._count = snapshot.count()
        self._pages: OrderedDict[int, tuple[FileEntry, ...]] = OrderedDict()

    @classmethod
    def from_entries(cls, rows: Sequence[FileEntry]) -> DirectoryRows:
        """适配既有结构化调用者。设备 V1 字节只由 parse_directory_listing 接收。"""
        if isinstance(rows, cls):
            return rows
        return cls(native_backend().directory_snapshot.from_entries([
            (r.name, r.file_type, r.size_text, r.modified, r.size, r.is_dir, r.is_symlink)
            for r in rows
        ]))

    def __len__(self) -> int:
        return self._count

    def __eq__(self, other: object) -> bool:
        if self is other:
            return True
        if not isinstance(other, Sequence):
            return NotImplemented
        return len(self) == len(other) and all(a == b for a, b in zip(self, other))

    @overload
    def __getitem__(self, index: int) -> FileEntry: ...

    @overload
    def __getitem__(self, index: slice) -> tuple[FileEntry, ...]: ...

    def __getitem__(self, index: int | slice) -> FileEntry | tuple[FileEntry, ...]:
        if isinstance(index, slice):
            return tuple(self[i] for i in range(*index.indices(self._count)))
        if index < 0:
            index += self._count
        if not 0 <= index < self._count:
            raise IndexError(index)
        start = index - index % self.PAGE_SIZE
        page = self._pages.get(start)
        if page is None:
            count = min(self.PAGE_SIZE, self._count - start)
            raw = self._snapshot.rows(start, count)
            if (not isinstance(raw, list) or len(raw) != count
                    or any(not isinstance(row, tuple) or len(row) != 7 for row in raw)):
                raise ValueError("原生目录返回的记录数不完整。")
            page = tuple(FileEntry(*row) for row in raw)
            self._pages[start] = page
            if len(self._pages) > 3:
                self._pages.popitem(last=False)
        else:
            self._pages.move_to_end(start)
        return page[index - start]

    @property
    def folder_count(self) -> int:
        return self._snapshot.folder_count()

    def same_snapshot(self, other: DirectoryRows) -> bool:
        return self._snapshot.same_snapshot(other._snapshot)

    def with_parent(self, include: bool) -> DirectoryRows:
        return DirectoryRows(self._snapshot.with_parent(include))

    def ordered(self, column: str, descending: bool) -> DirectoryRows:
        return DirectoryRows(self._snapshot.ordered(column, descending))

    def permuted(self, positions: list[int]) -> DirectoryRows:
        return DirectoryRows(self._snapshot.permuted(positions))

    def names(self) -> list[str]:
        return self._snapshot.names()

    def names_at(self, positions: list[int]) -> list[str]:
        return self._snapshot.names_at(positions)

    def positions(self, names: Iterable[str]) -> list[int]:
        return self._snapshot.positions(list(names))

    def filtered_indices(self, query: str) -> list[int]:
        return self._snapshot.filtered_indices(query)


@dataclass(frozen=True)
class DirectoryListing:
    """完整校验后交付的目录快照，名称来自独立原始字段而非展示文本。"""

    entries: Sequence[FileEntry]
    symlink_targets: dict[str, str]


DIRECTORY_LIST_PREFIX = b"ADBLAB_LIST_V1\0"
DIRECTORY_LIST_LIMIT = 8 * 1024 * 1024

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


def parse_directory_listing(raw: bytes) -> DirectoryListing:
    """所有 V1 数据使用同一解析器。失败时整份拒绝，不重读设备或切换解析算法。"""
    snapshot = native_backend().directory_snapshot.parse(raw)
    return DirectoryListing(DirectoryRows(snapshot), dict(snapshot.links()))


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
    # stat 仅输出 ASCII 整数。异常字段不能让缓存复验抛错并悬挂清理任务。
    if (len(parts) != 4 or not output.isascii()
            or any(not 1 <= len(p) <= 20 or not p.isdecimal() or int(p) >= 1 << 64
                   for p in parts[:2])):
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
    """与图片读取一样跟随链接，按目标文件的字节数、inode 和精细时间判断版本。"""
    return f"stat -c '%s|%i|%y|%z' -L -- {shell_quote(path)}"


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
    return native_backend().directory_extension(name)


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
    return native_backend().directory_size_label(value)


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
