"""应用列表、详情及批量标记的纯值解析；不执行命令或接触 Qt。"""

import re
from collections.abc import Iterable

from utils.adb_values import normalize_android_package

InstalledApp = tuple[str, str, str, str]
PackageDetail = tuple[str, str, str, str]
AppDetails = dict[str, str]

_PACKAGE_NAME_RE = re.compile(r"^[A-Za-z0-9_.]+$")
_PACKAGE_HEADER = re.compile(r"Package \[([A-Za-z0-9_.]+)\] \([^()\r\n]+\):")
_USER_HEADER = re.compile(r"User (0|[1-9][0-9]*):(?: .*)?")
_DUMP_HEADER = re.compile(
    r"^[ \t]*(?:Packages[ \t]*:|Package[ \t]*\[|Hidden system packages:|Shared users:)",
    re.MULTILINE,
)
# 仅在当前行提取首尾非空白的多字名称；单字与空值继续沿用各入口的包尾默认值。
_PACKAGE_LABEL_RE = re.compile(r"nonLocalizedLabel[=:][^\S\r\n]*(\S[^\r\n]*\S)")
_DETAIL_BEGIN = "__ADBLAB_PKG_BEGIN_{}__"
_DETAIL_END = "__ADBLAB_PKG_END_{}__"


def is_safe_package(package: object) -> bool:
    """校验包名为安全 token，拒绝 shell 元字符与路径分隔符。"""
    return bool(_PACKAGE_NAME_RE.fullmatch(str(package or "")))


def is_installed_package(package: str) -> bool:
    """列表与助手共用包身份规则；框架包 android 允许没有分隔点。"""
    try:
        return package == "android" or normalize_android_package(package) == package
    except ValueError:
        return False


def metadata_packages(packages: Iterable[str]) -> list[str]:
    """仅向助手及其兼容查询交付可识别的包，按首次出现顺序去重。"""
    return list(dict.fromkeys(pkg for pkg in packages if is_installed_package(pkg)))


class InvalidDisabledPackages(ValueError):
    """停用列表损坏时不能据此判定其他应用已启用。"""


def package_dump_lines(output: str) -> list[tuple[int, str]]:
    """保留转储层级，仅按设备协议的 LF 和 CRLF 分行，避免控制字符拆出新权限。"""
    raw_lines = (line.removesuffix("\r") for line in output.split("\n"))
    return [(len(line) - len(line.lstrip(" ")), line.lstrip(" "))
            for line in raw_lines if line.strip()]


def active_package_lines(
    lines: list[tuple[int, str]], package: str | None = None,
) -> list[tuple[int, str]]:
    """详情与权限只接受唯一活动包或独立包摘录，不按位置猜测冲突包的身份。"""
    sections = [index for index, line in enumerate(lines) if line == (0, "Packages:")]
    if sections:
        if len(sections) != 1:
            return []
        start = sections[0] + 1
        end = next((index for index in range(start, len(lines)) if lines[index][0] == 0),
                   len(lines))
        lines = lines[start:end]
    if not lines or (header := _PACKAGE_HEADER.fullmatch(lines[0][1])) is None:
        return []
    if package is not None and header.group(1) != package:
        return []
    for index, (indent, text) in enumerate(lines[1:], 1):
        if text.startswith("Package ["):
            return []
        if indent <= lines[0][0]:
            return lines[:index]
    return lines


def is_package_user(text: str, user_id: int | None) -> bool:
    """仅匹配显式绑定的 Android 用户，未绑定时不猜测用户 0。"""
    match = _USER_HEADER.fullmatch(text)
    return match is not None and match.group(1) == str(user_id)


def package_detail_fields(package: str, output: str, *, user_id: int | None = None) -> str:
    """限定包级字段和当前用户的安装日期，保留旧设备无段头的单包字段摘录。"""
    if _DUMP_HEADER.search(output):
        lines = active_package_lines(package_dump_lines(output), package)[1:]
    elif re.search(r"^[ \t]*User [0-9]+:", output, re.MULTILINE):
        lines = package_dump_lines(output)
    else:
        return output
    if not lines:
        return ""
    # 单包摘录可能只去掉了包头缩进，以正文的实际层级为准。
    field_indent = min(indent for indent, _ in lines)
    fields = []
    selected_user = False
    for indent, text in lines:
        if indent == field_indent:
            selected_user = is_package_user(text, user_id)
            if not text.startswith("User "):
                fields.append(text)
        elif selected_user and indent == field_indent + 2 and text.startswith("firstInstallTime="):
            # 新版系统按用户输出安装日期；旧版的包级时间仅在缺少用户字段时兼容。
            fields.insert(0, text)
    return "\n".join(fields)


def split_package_detail_sections(output: str, count: int) -> dict[int, str]:
    """只接纳首尾标记完整的详情，截断尾段留给有剩余预算的兼容查询。"""
    sections: dict[int, list[str]] = {}
    complete: dict[int, str] = {}
    current: int | None = None
    begin_markers = {_DETAIL_BEGIN.format(i): i for i in range(count)}
    end_markers = {_DETAIL_END.format(i): i for i in range(count)}
    for line in output.splitlines():
        stripped = line.strip()
        if stripped in begin_markers:
            current = begin_markers[stripped]
            sections[current] = []
            continue
        if stripped in end_markers:
            if current is not None and current == end_markers[stripped]:
                complete[current] = "\n".join(sections[current])
                current = None
            continue
        if current is not None:
            sections.setdefault(current, []).append(line)
    return complete


def has_package_detail(output: str) -> bool:
    """仅版本字段能区分包详情与返回零退出码的设备诊断。"""
    return re.search(r"\bversionCode=\d+", output) is not None


def parse_installed_apps(package_output: str, disabled_output: str) -> list[InstalledApp]:
    """保留设备原顺序、重复项及路径分类，禁用状态属于同一用户快照。"""
    disabled = set()
    for line in disabled_output.splitlines():
        if not line.strip():
            continue
        pkg = line.strip().removeprefix("package:").strip()
        if not is_installed_package(pkg):
            raise InvalidDisabledPackages
        disabled.add(pkg)
    apps = []
    for line in package_output.splitlines():
        # 路径可含等号。诊断行即使以合法包名结尾，也不是设备返回的安装路径。
        fp, separator, value = line.strip().removeprefix("package:").strip().rpartition("=")
        pkg = value.strip()
        if (separator and not fp.startswith("/")) or not is_installed_package(pkg):
            continue
        if "/data/app/" in fp:
            atype = "User"
        elif "/system/" in fp:
            atype = "System"
        elif "/vendor/" in fp:
            atype = "Vendor"
        else:
            atype = "Other"
        name = pkg.split(".")[-1].replace("_", " ").capitalize()
        st = "Disabled" if pkg in disabled else "Enabled"
        apps.append((name, pkg, st, atype))
    return apps


def parse_batch_detail(package: str, output: str, *, user_id: int | None = None) -> PackageDetail:
    """批量载荷保留原包尾名称、空版本和安装日期默认值。"""
    output = package_detail_fields(package, output, user_id=user_id)
    m_label = _PACKAGE_LABEL_RE.search(output)
    label = m_label.group(1) if m_label else ""
    m_vn = re.search(r"versionName=([\S]+)", output)
    m_vc = re.search(r"versionCode=(\d+)", output)
    vn = m_vn.group(1) if m_vn else ""
    vc = m_vc.group(1) if m_vc else ""
    m_it = re.search(r"firstInstallTime=(\d{4}-\d{2}-\d{2})", output)
    itime = m_it.group(1) if m_it else ""
    return (package, label or package.split(".")[-1], f"{vn} ({vc})" if vn else "", itime)


def parse_app_details(package: str, output: str) -> AppDetails:
    """独立详情固定六个字段；路径保留设备行尾空白。"""
    output = package_detail_fields(package, output)
    m_cp = re.search(r"codePath=(.*)", output)
    m_label = _PACKAGE_LABEL_RE.search(output)
    m_vn = re.search(r"versionName=([\S]+)", output)
    m_vc = re.search(r"versionCode=(\d+)", output)
    m_ms = re.search(r"minSdk=(\d+)", output)
    m_ts = re.search(r"targetSdk=(\d+)", output)
    label = m_label.group(1) if m_label else package.split(".")[-1].capitalize()
    return (
        {
            "App Name": label,
            "Package": package,
            "Path": m_cp.group(1) if m_cp else "?",
            "Version": (
                f"{m_vn.group(1) if m_vn else '?'} (code "
                f"{m_vc.group(1) if m_vc else '?'})"
            ),
            "Min SDK": m_ms.group(1) if m_ms else "?",
            "Target SDK": m_ts.group(1) if m_ts else "?",
        }
    )
