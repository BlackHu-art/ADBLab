"""包详情纯解析的既有协议与默认值。"""

import pytest

from services.apps.package_details import (
    has_package_detail,
    is_safe_package,
    parse_app_details,
    parse_batch_detail,
    parse_installed_apps,
    split_package_detail_sections,
)


@pytest.mark.parametrize(('value', 'accepted'), [
    (None, False), ('', False), ('a/b', False), ('a b', False),
    ('android', True), ('com.Example_APP', True), ('.', True),
])
def test_package_token_preserves_legacy_acceptance(value, accepted):
    assert is_safe_package(value) is accepted


def test_sections_require_matching_end_and_keep_legacy_marker_rules():
    output = (
        ' __ADBLAB_PKG_BEGIN_0__ \n旧值\n__ADBLAB_PKG_BEGIN_0__\n'
        '  名称=应用甲  \n__ADBLAB_PKG_END_1__\nversionCode=7\n'
        '__ADBLAB_PKG_END_0__\n__ADBLAB_PKG_BEGIN_1__\n截断'
    )
    assert split_package_detail_sections(output, 2) == {0: '  名称=应用甲  \nversionCode=7'}
    assert split_package_detail_sections(
        '__ADBLAB_PKG_BEGIN_0__\na\n__ADBLAB_PKG_BEGIN_1__\nb\n'
        '__ADBLAB_PKG_END_1__\n__ADBLAB_PKG_END_0__', 2,
    ) == {1: 'b'}
    assert has_package_detail('diagnostic versionCode=7')
    assert not has_package_detail('versionCode=?')


def test_batch_markers_use_shell_line_boundaries_only():
    payload = "nonLocalizedLabel=Name\x1cversionCode=7\u2028__ADBLAB_PKG_END_0__"
    out = f"__ADBLAB_PKG_BEGIN_0__\r\n{payload}\r\n"
    assert split_package_detail_sections(out, 1) == {}
    assert split_package_detail_sections(out + "__ADBLAB_PKG_END_0__", 1) == {0: payload}
    assert parse_app_details("org.demo", payload)["Version"] == "? (code ?)"


def test_closed_empty_detail_and_unfinished_retry_are_distinct():
    """已闭合的空结果不触发补查。重复段只采用最后一次完整交付，保留空行和未知标记。"""
    raw = (
        "__ADBLAB_PKG_BEGIN_0__\n__ADBLAB_PKG_END_0__\n"
        "__ADBLAB_PKG_BEGIN_1__\nold\n__ADBLAB_PKG_END_1__\n"
        "\t__ADBLAB_PKG_BEGIN_1__\r\n新值 \r\n\r\n__ADBLAB_PKG_END_9__\r\n"
        "__ADBLAB_PKG_END_1__\r\n__ADBLAB_PKG_BEGIN_2__\npartial"
    )
    assert split_package_detail_sections(raw, 3) == {0: "", 1: "新值 \n\n__ADBLAB_PKG_END_9__"}


@pytest.mark.parametrize("indent", ["  ", "    "])
def test_field_only_excerpt_restores_indent_only_after_a_package_field(indent):
    body = f"{indent}versionName=live\n{indent}codePath=/data/base"
    assert parse_batch_detail("org.demo", "versionCode=7\n" + body)[2] == "live (7)"
    assert parse_batch_detail("org.demo", "metadata:\n" + body)[2] == ""
    assert parse_batch_detail("org.demo", "User 10:\n" + body)[2] == ""


def test_batch_and_dialog_keep_distinct_label_and_version_defaults():
    output = 'versionCode=7\ncodePath=/data/app/demo  \nnonLocalizedLabel=X\n'
    assert parse_batch_detail('com.example.myAPP', output) == (
        'com.example.myAPP', 'myAPP', '', '',
    )
    assert parse_app_details('com.example.myAPP', output) == {
        'App Name': 'Myapp', 'Package': 'com.example.myAPP',
        'Path': '/data/app/demo  ', 'Version': '? (code 7)', 'Min SDK': '?', 'Target SDK': '?',
    }
    output = ('nonLocalizedLabel：不匹配\nnonLocalizedLabel=应用 名称\nversionName=1.2\n'
              'versionCode=7\nfirstInstallTime=2026-10-24 12:30\nminSdk=23\ntargetSdk=35')
    assert parse_batch_detail('com.demo', output) == (
        'com.demo', '应用 名称', '1.2 (7)', '2026-10-24',
    )
    assert parse_app_details('com.demo', output)['Version'] == '1.2 (code 7)'


@pytest.mark.parametrize(("label", "newline", "expected"), [
    ("=", "\n", ""), (": \t ", "\r\n", ""), ("=X", "\r\n", ""),
    ("= X  ", "\n", ""), (":  应用 甲 \t", "\r\n", "应用 甲"),
])
def test_label_stays_on_its_own_line(label, newline, expected):
    package = "com.example.myAPP"
    output = newline.join([f"nonLocalizedLabel{label}", "versionName=7.8", "versionCode=42"])
    assert parse_batch_detail(package, output) == (package, expected or "myAPP", "7.8 (42)", "")
    details = parse_app_details(package, output)
    assert details["App Name"] == (expected or "Myapp")
    assert details["Version"] == "7.8 (code 42)"


@pytest.mark.parametrize("excerpt", [False, True])
def test_active_package_is_the_only_source_of_detail_fields(excerpt):
    package = "com.example.app"
    active = (
        "  Package [com.example.app] (abc):\r\n"
        "    codePath=/data/app/current  \r\n    nonLocalizedLabel=Current App\r\n"
        "    versionName=current\r\n    versionCode=7 minSdk=23 targetSdk=35\r\n"
        "    firstInstallTime=2026-09-30 12:00\r\n"
    )
    old = active.replace("Current", "Old").replace("current", "old").replace("=7", "=42")
    old = old.replace("=23", "=21").replace("=35", "=31").replace("2026-", "2020-")
    hidden = "Hidden system packages:\r\n" + old
    output = active + hidden if excerpt else hidden + "Packages:\r\n" + active
    assert parse_batch_detail(package, output) == (
        package, "Current App", "current (7)", "2026-09-30",
    )
    assert parse_app_details(package, output) == {
        "App Name": "Current App", "Package": package, "Path": "/data/app/current  ",
        "Version": "current (code 7)", "Min SDK": "23", "Target SDK": "35",
    }


def test_explicit_foreign_package_cannot_supply_even_partial_detail_fields():
    output = (
        "Packages:\n  Package [com.example.app.extra] (abc):\n"
        "    codePath=/other\n    nonLocalizedLabel=Wrong App\n"
        "    versionName=wrong\n    versionCode=42 minSdk=23 targetSdk=35\n"
        "    firstInstallTime=2026-09-30\n"
    )
    package = "com.example.app"
    assert parse_batch_detail(package, output) == parse_batch_detail(package, "")
    assert parse_app_details(package, output) == parse_app_details(package, "")


def test_package_fields_ignore_label_tokens_and_nested_lines():
    package = "com.example.app"
    output = (
        "Package [com.example.app] (a):\n"
        "    nonLocalizedLabel=Test versionName=beta versionCode=901 targetSdk=1\n"
        "    metadata:\n      versionCode=96\n      versionName=wrong\n"
        "    versionCode=7 minSdk=23 targetSdk=35\n    versionName=1.2\tbuild\n"
    )
    assert parse_batch_detail(package, output)[2] == "1.2 (7)"
    details = parse_app_details(package, output)
    assert (details["Version"], details["Target SDK"]) == ("1.2 (code 7)", "35")


@pytest.mark.parametrize("header", ["", "Package [com.example.app] (abc):\n"])
def test_field_excerpt_uses_the_bound_users_install_date(header):
    output = header + (
        "    versionCode=7\n    versionName=new\n"
        "    User 0:\n      firstInstallTime=2020-01-01\n"
        "    User 10:\n      firstInstallTime=2026-09-30\n"
    )
    package = "com.example.app"
    assert parse_batch_detail(package, output, user_id=10)[2:] == ("new (7)", "2026-09-30")
    assert parse_batch_detail(package, output, user_id=12)[2:] == ("new (7)", "")


def test_installed_rows_preserve_equals_paths_types_and_disabled_states():
    output = ('package:/data/app/a=b/base.apk=com.demo.my_APP\n'
              'package:/system/a/vendor/base=com.demo.system\n'
              'package:/vendor/base=com.demo.vendor\n'
              'package:/other/base=com.demo.other\n'
              'package:/data/app/base=com.demo.my_APP\n'
              'package:/empty=\ncom.raw\n')
    assert parse_installed_apps(output, 'package:com.demo.my_APP\n') == [
        ('My app', 'com.demo.my_APP', 'Disabled', 'User'),
        ('System', 'com.demo.system', 'Enabled', 'System'),
        ('Vendor', 'com.demo.vendor', 'Enabled', 'Vendor'),
        ('Other', 'com.demo.other', 'Enabled', 'Other'),
        ('My app', 'com.demo.my_APP', 'Disabled', 'User'),
        ('Raw', 'com.raw', 'Enabled', 'Other'),
    ]


def test_installed_rows_isolate_diagnostics_and_bad_package_names():
    output = (
        "package:/data/app/a==/base.apk=com.demo\r\nWARNING: skipped a row\n"
        "package:/vendor/base.apk=com..bad\nWARNING: skipped=com.foreign\n"
        "package:/data/app/y==/base.apk=com.demo\n"
        "android\ncom.raw\npackage:com.other\npackage:/system/base.apk=android\n"
    )
    assert parse_installed_apps(output, "package:com.demo\nandroid") == [
        ("Demo", "com.demo", "Disabled", "User"),
        ("Demo", "com.demo", "Disabled", "User"),
        ("Android", "android", "Disabled", "Other"),
        ("Raw", "com.raw", "Enabled", "Other"),
        ("Other", "com.other", "Enabled", "Other"),
        ("Android", "android", "Disabled", "System"),
    ]
