"""应用列表、详情及批量标记的纯值解析；不执行命令或接触 Qt。"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import TYPE_CHECKING

from core.native_backend import native_backend
from utils.adb_values import normalize_android_package

if TYPE_CHECKING:
    from _adblab_native import PackageSnapshot

InstalledApp = tuple[str, str, str, str]
PackageDetail = tuple[str, str, str, str]
AppDetails = dict[str, str]

_PACKAGE_NAME_RE = re.compile(r"^[A-Za-z0-9_.]+$")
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


def package_snapshot(
    package: str | None, output: str, *, user_id: int | None = None, permissions: bool = False,
) -> PackageSnapshot:
    """一次响应只解析一次，权限只对明确请求的用户投影，不缓存设备状态。"""
    if user_id is not None and (type(user_id) is not int or user_id < 0):
        raise ValueError("Android 用户编号必须是具体的非负整数")
    user = str(user_id) if user_id is not None else None
    return native_backend().package_snapshot.parse(output, package, user, permissions)


def split_package_detail_sections(output: str, count: int) -> dict[int, str]:
    """只接纳首尾标记完整的详情，截断尾段留给有剩余预算的兼容查询。"""
    markers = [(_DETAIL_BEGIN.format(i), _DETAIL_END.format(i)) for i in range(count)]
    return dict(native_backend().package_snapshot.sections(output, markers))


def has_package_detail(output: str) -> bool:
    """兼容外部调用的宽松文本探测。业务准入只读已核对包归属的快照。"""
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


def parse_batch_detail(
    package: str, output: str | PackageSnapshot, *, user_id: int | None = None,
) -> PackageDetail:
    """批量载荷保留原包尾名称、空版本和安装日期默认值。"""
    data = package_snapshot(package, output, user_id=user_id) if isinstance(output, str) else output
    if data.package != package or (user_id is not None and data.user != str(user_id)):
        raise ValueError("应用摘要与请求的包或用户不匹配")
    version = f"{data.version_word} ({data.code})" if data.version_word else ""
    return package, data.label or package.rsplit(".", 1)[-1], version, data.installed


def parse_app_details(package: str, output: str | PackageSnapshot) -> AppDetails:
    """独立详情固定六个字段，路径保留设备行尾空白。"""
    data = package_snapshot(package, output) if isinstance(output, str) else output
    if data.package != package:
        raise ValueError("应用详情与请求的包不匹配")
    return {
        "App Name": data.label or package.rsplit(".", 1)[-1].capitalize(),
        "Package": package,
        "Path": data.path if data.path is not None else "?",
        "Version": f"{data.version_word or '?'} (code {data.code or '?'})",
        "Min SDK": data.min_sdk or "?",
        "Target SDK": data.target_sdk or "?",
    }
