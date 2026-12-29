"""核对可选原生扩展的读取、回退和取消契约。强制 Rust 模式下缺少扩展即失败。"""

import csv
import importlib.util
import math
import os
import sys
import xml.etree.ElementTree as ET
import zipfile
from threading import Event
from types import SimpleNamespace

import pytest

from core import native_backend
from services import perf_chart_data as charts


@pytest.fixture
def rust(monkeypatch):
    requested = os.environ.get("ADBLAB_NATIVE_BACKEND", "auto").strip().lower()
    if (importlib.util.find_spec("_adblab_native") is None
            and requested != "rust"):
        pytest.skip("当前解释器未安装可选的原生计算扩展")
    monkeypatch.setenv("ADBLAB_NATIVE_BACKEND", "rust")
    backend = native_backend.native_backend()
    assert backend is not None
    return backend


def test_incompatible_extension_falls_back_only_in_auto_mode(monkeypatch):
    monkeypatch.setitem(sys.modules, "_adblab_native", SimpleNamespace(API_VERSION=-1))
    native_backend._resolve.cache_clear()
    try:
        monkeypatch.setenv("ADBLAB_NATIVE_BACKEND", "auto")
        assert native_backend.native_backend() is None
        monkeypatch.setenv("ADBLAB_NATIVE_BACKEND", "rust")
        with pytest.raises(RuntimeError, match="Rust"):
            native_backend.native_backend()
    finally:
        native_backend._resolve.cache_clear()


def test_old_chart_algorithm_is_not_used_even_if_all_methods_exist(rust, monkeypatch):
    import _adblab_native

    monkeypatch.setattr(_adblab_native, "API_VERSION", 7)
    native_backend._resolve.cache_clear()
    try:
        monkeypatch.setenv("ADBLAB_NATIVE_BACKEND", "auto")
        assert native_backend.native_backend() is None
        monkeypatch.setenv("ADBLAB_NATIVE_BACKEND", "rust")
        with pytest.raises(RuntimeError, match="Rust"):
            native_backend.native_backend()
    finally:
        native_backend._resolve.cache_clear()


def test_result_find_returns_character_offsets_and_rejects_ambiguous_folding(rust):
    assert rust.result_find("🔋中\0AbC", "aBc") == 3
    assert rust.result_find("🔋中", "x") == -1
    for text in ("ß", "İ", "ı", "ſ", "K", "ﬃ"):
        assert rust.result_find(text + "signal", "signal") is None
    for query in ("", "中文", "x" * 257):
        assert rust.result_find("sample", query) is None


@pytest.mark.parametrize("backend", ["python", "rust"])
def test_result_search_preserves_regex_positions_at_chunk_edges(request, backend, monkeypatch):
    from services.tasks.result_search import find_result

    if backend == "rust":
        request.getfixturevalue("rust")
    monkeypatch.setenv("ADBLAB_NATIVE_BACKEND", backend)
    for query, token in [
        ("a.b", "A.B"), ("signal", "SiGNal"), ("s", "ſ"), ("i", "ı"), ("k", "K"),
        ("test", "Teſt"), ("A\0", "a\0"), (" 1", " 1"), ("汉字", "汉字"), ("A", "\ud800A"),
        ("k中", "K中"), ("S(诊断)[x]", "ſ(诊断)[X]"), ("i温度🔋", "ı温度🔋"),
    ]:
        for offset in (2047, 2048, 2048 + 131072 - 1, 2048 + 131072):
            text = "🔋" * offset + token + "中" * 5000
            start = offset + int(token.startswith("\ud800"))
            for pos in (0, start + 1):
                match = find_result(text, query, pos)
                assert match is not None and match.span() == (start, start + len(query))
    assert find_result("中" * 5000 + "ß", "ss", 0) is None


def test_mixed_result_search_keeps_overlapping_suffixes_and_wraps_at_original_start():
    from services.tasks.result_search import find_result

    prefix = "无匹配。\r\n" * 8192 + "q中"
    text = prefix + "x中x中x" + "尾部" * 3000
    # 第一个候选后缀无法与前缀组成完整词，下一候选与它重叠。
    for offset in (0, len(prefix) + 1):
        hit = find_result(text, "X中X中X", offset)
        assert hit is not None and hit.span() == (len(prefix), len(prefix) + 5)
    assert find_result(prefix + "ß中", "ss中", 0) is None
    # 高密度重复块和普通块各验证一次长词，只有补齐前缀后才能命中。
    for step in ("中a", "中abcde"):
        term = "Z" + step * (254 // len(step)) + "b"
        body = "x" * 4096 + step * (24576 // len(step))
        assert find_result(body, term, 0) is None
        hit = find_result(body + term.lower(), term, 0)
        assert hit is not None and hit.start() == len(body)


@pytest.mark.parametrize("unsupported,expected_calls", [
    ((0,), 4), ((0, 2), 4), ((0, 1), 2),
])
def test_result_search_resumes_after_one_unsupported_block(
    rust, monkeypatch, unsupported, expected_calls,
):
    from services.tasks import result_search as search

    calls = []

    def find(part, query):
        calls.append(len(part))
        return rust.result_find(part, query)

    monkeypatch.setattr(search, "native_backend", lambda: SimpleNamespace(result_find=find))
    size = search._NEAR + 4 * search._BLOCK
    text = "中" * size
    for index in unsupported:
        at = search._NEAR + index * search._BLOCK + 48
        text = text[:at] + "ß" + text[at + 1:]
    text = text[:-6] + "siGNaL"
    match = search.find_result(text, "signal", 0)
    assert match is not None and match.span() == (size - 6, size)
    assert len(calls) == expected_calls
    assert max(calls) <= search._BLOCK + 5


@pytest.mark.parametrize("offset", [True, -1.0, 0.5, "0", -2, 131072, 2])
def test_result_search_disallows_unconfirmed_native_offsets(monkeypatch, offset):
    from services.tasks import result_search as search

    backend = SimpleNamespace(result_find=lambda _part, _query: offset)
    monkeypatch.setattr(search, "native_backend", lambda: backend)
    match = search.find_result("中" * 5000 + "SiGnal", "signal", 0)
    assert match is not None and match.span() == (5000, 5006)


@pytest.mark.parametrize("descending", [False, True])
def test_native_directory_order_preserves_groups_ties_and_rejects_partial_keys(rust, descending):
    groups = bytes((2, 1, 0, 1, 2, 2))
    sizes = [2**63 - 1, 1, 0, 2, 0, 2**63 - 1]
    before, after = "0001-01-01 00:00:00", "2024-02-29 23:59:59"
    dates = "\0".join([after, before, "-", after, before, after])
    expected = [2, 3, 1, 0, 5, 4] if descending else [2, 1, 3, 4, 0, 5]
    assert rust.directory_order(groups, descending, sizes, None) == expected
    assert rust.directory_order(groups, descending, None, dates) == expected
    for invalid in ("2025-02-29 12:00:00", "Jan 02 12:30", "2024-02-29T23:59:59", "a\0b"):
        assert rust.directory_order(groups, descending, None, dates.replace(after, invalid)) is None
    assert rust.directory_order(groups, descending, sizes[:-1], None) is None
    assert rust.directory_order(groups, descending, sizes, dates) is None


def test_directory_native_matches_unicode_sort_links_and_size_limits(rust, monkeypatch):
    from services import file_explorer as files

    def record(name, size, mode="-", target=""):
        return f"{name}\0{mode}rwxr-xr-x|{size}|2026-09-29 12:00:00.7 -0800\n\0{target}\0".encode()

    raw = (files.DIRECTORY_LIST_PREFIX
           + record("A.ß", 0) + record("a.ß", 1280) + record(" 目录 ", 42, "d")
           + record("链接 -> 旧", 17, "l", "a\r\nb\n\n") + record("İ.TXT", 2**63 - 1)
           + b"".join(record(f"sample-{i}", i * 128) for i in range(1024)))
    assert rust.directory_listing(raw) is not None
    parsed = files.parse_directory_listing(raw)
    assert parsed.symlink_targets == {"链接 -> 旧": "a\r\nb\n"}
    assert parsed.entries[2].name == "A.ß" and parsed.entries[2].file_type == "SS"
    assert parsed.entries[3].size_text == "1.2 KB"
    with monkeypatch.context() as patch:
        patch.setenv("ADBLAB_NATIVE_BACKEND", "python")
        assert parsed == files.parse_directory_listing(raw)
    # 不支持的元数据交给严格兼容解析器。错误尾部不能使前面的合法行成为可操作快照。
    localized = raw + record("other", "１２")
    assert files.parse_directory_listing(localized).entries[5].size == 12
    for tail in (record("a.ß", 4), record("other", 2**63), record("..", 1), b"tail\0",
                 record("line\nbreak", 4), record("link", 4, "l"), record("file", 1, "-", "x"),
                 record("label", 1).replace(b"label", b"\xff")):
        assert rust.directory_listing(raw + tail) is None
        with pytest.raises(ValueError):
            files.parse_directory_listing(raw + tail)


def test_large_directory_labels_preserve_python_rounding_and_source_identity(rust, monkeypatch):
    from services import file_explorer as files

    def row(name, size, mode="-", target=""):
        return f"{name}\0{mode}rwxr-xr-x|{size}|2026-01-02 03:04:05 +0000\n\0{target}\0".encode()

    edges = [0, 1, 1280, 1792, 2**63 - 1]
    edges.extend(2**bits + offset for bits in (10, 20, 30, 40, 50, 53) for offset in (-1, 0, 1))
    # 覆盖中间值向偶数舍入、前后一个字节及转换为浮点数后丢失末位的超大值。
    for bits in (10, 20, 30, 40):
        for quarters in (5, 7, 4093, 4095):
            edges.extend((quarters << (bits - 2)) + offset for offset in (-1, 0, 1))
    edges.extend([2**51 + (2**40 // 20) + 1, 2**53 + 2**38 + 1, 2**53 + 3 * 2**38 - 1])
    raw = (files.DIRECTORY_LIST_PREFIX
           + row("a.ß", 1280) + row("A.ß", 1792) + row("目录.mp3", 123, "d")
           + row("链接.txt", 7, "l", "a.ß\n") + row(".env", 4) + row("name.", 5)
           + b"".join(row(f"边界{i}.tXt", size) for i, size in enumerate(edges))
           + b"".join(row(f"sample-{i}", i * 1351) for i in range(4096)))
    with monkeypatch.context() as patch:
        patch.setenv("ADBLAB_NATIVE_BACKEND", "python")
        expected = files.parse_directory_listing(raw)
    with monkeypatch.context() as patch:
        if rust.directory_with_sizes is not None:
            batch = rust.directory_with_sizes(raw)
            assert batch is not None and batch[1] is not None
            assert len(batch[1].split("\0")) == len(expected.entries)
            patch.setattr(files, "_format_bytes", lambda _: pytest.fail("应复用已算好的大小列"))
        assert files.parse_directory_listing(raw) == expected
    # 旧 API 8 只有五个原始字段，也必须保持排序、显示和链接一致。
    old = SimpleNamespace(directory_listing=rust.directory_listing, directory_with_sizes=None)
    monkeypatch.setattr(files, "native_backend", lambda: old)
    assert files.parse_directory_listing(raw) == expected


@pytest.mark.parametrize("rows", [1999, 2000, 2001, 3999, 4000, 4001, 20001])
def test_native_report_matches_python_across_reductions(rust, tmp_path, rows):
    directory = tmp_path / "图表 数据"
    directory.mkdir()
    (directory / "traffic.csv").write_text(
        "device_transport(KB),datatime,device_total(KB),device_receive(KB)\r\n"
        + "".join(f"{i % 23},{i},{i % 47},{'nan' if i % 5 else 1}\r\n" for i in range(rows)),
        encoding="utf-8", newline="",
    )
    (directory / "fps.csv").write_text("datetime,fps\n-2,59.5\n", encoding="utf-8")
    expected = charts.load_result_metrics(str(directory), cancelled=lambda: False)
    assert charts.load_result_metrics(str(directory), cancelled=Event()) == expected
    assert expected["traffic_tx"].values[0] == (2, 0)


def test_fallback_resumes_before_quoted_record_without_reopening(rust, tmp_path, monkeypatch):
    report = tmp_path / "fps.csv"
    report.write_bytes(
        b"datetime,fps,jank,extra\r\n"
        + b"2026-07-01 18-07-00,60,0,plain\r\n" * 2311
        + b'2026-07-01 18-07-01,50,"1","quoted\r\nline"\r\n'
        + b"2026-07-01T20:07:02+02:00,49,2,\xff\n"
        + b"2026-07-01 18-07-03,48,3,\n" * 3000
    )
    expected = charts.load_result_metrics(str(tmp_path), cancelled=lambda: False)
    monkeypatch.setattr(charts, "_CHUNK_CHARS", 128)
    opens = 0
    original = type(report).open

    def tracked(path, *args, **kwargs):
        nonlocal opens
        if path == report:
            opens += 1
        return original(path, *args, **kwargs)

    monkeypatch.setattr(type(report), "open", tracked)
    assert charts.load_result_metrics(str(tmp_path)) == expected
    assert opens == 1 and expected["fps"].values[-1] == (3, 48)


def test_native_cancel_after_first_batch_discards_all_series(rust, tmp_path, monkeypatch):
    event = Event()
    (tmp_path / "cpuinfo.csv").write_text(
        "datetime,device_cpu_rate%\n" + "12345,99\n" * 100, encoding="utf-8",
    )
    monkeypatch.setattr(charts, "_CHUNK_CHARS", 40)

    class StopDuringRead:
        def __init__(self, *args):
            self.reader = rust.metric_reader(*args)

        def feed(self, lines):
            consumed = self.reader.feed(lines)
            assert 0 < consumed < 100
            event.set()
            return consumed

    backend = SimpleNamespace(metric_reader=StopDuringRead)
    monkeypatch.setattr(charts, "native_backend", lambda: backend)
    assert charts.load_result_metrics(str(tmp_path), cancelled=event) == {}
    assert event.is_set()


def test_native_log_prefix_does_not_approximate_casefold_or_split_original_lines(rust):
    assert rust.log_prefix("中AAa\0\0中文🔋Aa", "aa", 3, 7) == [8, 8, 9]
    assert rust.log_prefix("电量：95％，正在充电（USB）！", "usb", 1, 0) == [1]
    for text in ("Straße", "İ", "ﬃ", "Σ", "line\0break", "ＵＳＢ"):
        assert rust.log_prefix(text, "s", 1, 0) is None


def test_native_search_handles_unit_symbols_without_expanding_case_rules(rust):
    for unit in "°±×÷℃℉":
        assert unit.casefold() == unit
        row = "a" * 17 + f"中🔋{unit}END{unit}"
        assert rust.result_find(row, "end") == 20
        assert rust.log_counts([row, "µ" + row, row + "ß"], unit) == [2, None, None]
        assert rust.log_prefix(row, unit, 1, 0) == [2]


def test_native_search_preserves_task_symbols_and_text_offsets(rust):
    import re

    # 控制器的状态标记、框线和解码替换符。逐个验证两种搜索规则及 UTF-8 块边界。
    symbols = "⏱⚠✅❌\ufe0f\ufffd" + "".join(map(chr, range(0x2500, 0x2580)))
    for i, mark in enumerate(symbols):
        assert mark.casefold() == mark and not re.search("[a-z]", mark, re.IGNORECASE)
        prefix = "a" * (i % 32) + "🔋中" + mark + "\ufe0f"
        row = prefix + "End" + mark
        assert rust.result_find(row, "end") == len(prefix)
        assert rust.log_prefix(row, "end", 1, 0) == [1]
        assert rust.log_counts([row], mark) == [row.casefold().count(mark)]
    for letter in "ßİıſKﬃµＡ":
        text = "⚠️ " + letter + " " + "═" * 40
        assert rust.result_find(text, "i") is None
        assert rust.log_prefix(text, "s", 1, 0) is None


def test_only_ambiguous_log_rows_need_python_casefold(rust):
    assert rust.log_counts(["→App: SS", "Straße", "ss\0ss", "K", "Ａ", "\ud800", "SSSS"], "ss") == [
        1, None, 2, None, None, None, 2,
    ]


def test_native_threadtime_matches_only_complete_headers(rust):
    prefix = "11-09 23:10:01.23 "
    rows = [prefix + "  101 52 E Demo: 中文", prefix + "00202\t53 A  extra",
            "E/other: msg", prefix + "13 33 WX malformed", prefix + "１３ 33 D unicode",
            prefix + "13 33 D", prefix + "4294967296 128 D too long"]
    assert rust.threadtime_headers("\0".join(rows), len(rows)) == [
        ("E", 101), ("A", 202), None, None, None, None, None,
    ]
    assert rust.threadtime_headers("log\0body", 1) is None


def test_native_reader_accepts_adjacent_quoted_windows_without_shifting_metrics(rust):
    reader = rust.metric_reader(0, [2, 3], 2000, 131072)
    assert reader.feed(
        '1,"app,preview",59,1\r\n2,"窗口 ""A"",B",58,2\n3,"",60,0\n'
    ) == 3
    assert reader.take(True) == [[(1, 59), (2, 58), (3, 60)], [(1, 1), (2, 2), (3, 0)]]


def _xlsx_contents(path):
    """共享字符串和内联字符串按实际内容对比。曲线缓存及绘图位置逐字节比对。"""
    with zipfile.ZipFile(path) as archive:
        assert archive.testzip() is None
        shared = []
        if "xl/sharedStrings.xml" in archive.namelist():
            shared = [node.text for node in ET.fromstring(
                archive.read("xl/sharedStrings.xml")
            ).iterfind(".//{*}t")]
        sheet = ET.fromstring(archive.read("xl/worksheets/sheet1.xml"))
        cells = {}
        for cell in sheet.iterfind(".//{*}c"):
            kind = cell.get("t", "n")
            value = cell.findtext("{*}v")
            if kind == "s":
                value = shared[int(value)]
            elif kind == "inlineStr":
                value = cell.findtext("{*}is/{*}t")
            cells[cell.get("r")] = (kind == "n", value, cell.findtext("{*}f"))
        return (
            cells, sheet.find("{*}dimension").attrib, ET.tostring(sheet.find("{*}cols")),
            archive.read("xl/charts/chart1.xml"), archive.read("xl/drawings/drawing1.xml"),
        )


def test_native_xlsx_preserves_cells_missing_samples_and_complete_chart_caches(
    rust, tmp_path, monkeypatch,
):
    """跨批次保留名称首行、空洞、精度、重复指标列和内联文本，不复用界面抽稀数据。"""
    from mobileperf.android.report import Report

    results = {}
    for mode in ("python", "rust"):
        directory = tmp_path / f"报告 空格 {mode}"
        directory.mkdir()
        monkeypatch.setenv("ADBLAB_NATIVE_BACKEND", mode)
        with (directory / "cpuinfo.csv").open("w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(["datetime", "package", "pid", "pid_cpu%"] + [
                "package", "pid", "pid_cpu%", "total_pid_cpu%",
            ])
            values = ["", "NaN", "inf", "未知", "1e-8", "-0.0", "1.23456789012345678"]
            for i in range(2051):
                if i == 1100:
                    writer.writerow([])
                    continue
                writer.writerow([
                    f"时刻 {i}", '进程 "<&>",一', 9, values[i % len(values)],
                    " worker " if i > 1200 else "", 10, i / 7, 2.5,
                ])
        Report(str(directory))
        path, = directory.glob("*.xlsx")
        with zipfile.ZipFile(path) as archive:
            if mode == "rust":
                assert b'inlineStr' in archive.read("xl/worksheets/sheet1.xml")
        results[mode] = _xlsx_contents(path)
        assert not list(directory.glob(".summary-*"))
    assert results["rust"] == results["python"]
    assert results["rust"][0]["G2052"] == (True, f"{2050 / 7:.16g}", None)


@pytest.mark.parametrize(("host", "arch", "frozen", "enabled"), [
    ("darwin", "arm64", False, True), ("darwin", "arm64", True, False),
    ("darwin", "x86_64", False, False), ("win32", "AMD64", False, False),
    ("linux", "x86_64", False, False),
])
def test_automatic_csv_route_requires_verified_host(rust, monkeypatch, host, arch, frozen, enabled):
    """强制模式能验收新路径，其他主机在自动模式沿用按字段编码。"""
    from io import StringIO

    from mobileperf.android.excel import _CsvTable

    monkeypatch.setattr(native_backend, "sys", SimpleNamespace(platform=host, frozen=frozen))
    monkeypatch.setattr(native_backend, "platform", SimpleNamespace(machine=lambda: arch))
    native_backend._resolve.cache_clear()
    try:
        auto = native_backend._resolve("auto")
        assert auto.use_csv_blocks == enabled and native_backend._resolve("rust").use_csv_blocks
        table = _CsvTable(StringIO("t,package,m\n1,,0\n2,app,4\n"), ["m"])
        batches = list(table.encoded_batches(auto, [0, 2]))
        assert all(batches) and table.rows == 3 and table.packages == {1: (2, "app")}
        assert "".join(batch[0] for batch in batches) == rust.report_batch(
            0, [["t", "package", "m"], ["1", "", "0"], ["2", "app", "4"]],
            table.metrics, [0, 2],
        )[0]
    finally:
        native_backend._resolve.cache_clear()


def test_csv_xml_batches_preserve_shape_budget_and_package_positions(rust):
    """只处理普通记录，空行占用逻辑行号，不跨过带引号的数据。"""
    limits = (1048576, 16384, 32767, csv.field_size_limit())
    source = [
        "\r\n", "t,package,0\r", "x,  ,,,extra\n", "中&,应用,1\n", 'y,"a,b",2\n', "z,new,3",
    ]
    result = rust.report_csv_batch(7, source, [False, False, True], [0, 2],
                                   [(1, "package")], limits)
    batch, consumed, width, names = result
    assert (consumed, width, names) == (4, 5, [(1, 10, "应用")])
    assert batch == rust.report_batch(
        7, list(csv.reader(source[:4])), [False, False, True], [0, 2],
    )
    for line, count in [("x\n", 1024), ("长" * 32767 + "\n", 8), ("," * 16383, 1)]:
        result = rust.report_csv_batch(1, [line] * 1025, [], [], [], limits)
        assert result[1] == count
    assert rust.report_csv_batch(1, ["x,1", "y,=1+2"], [], [], [], limits) is None


def test_report_numeric_blocks_match_16g_cells_and_chart_points(rust):
    """两种输入共用数字编码，重复值、不同符号和临界指数不能借用彼此的文本。"""
    values = [0.0, -0.0, 1 / 7, -1 / 7, 100.11, 100.11, 5e-324, 1.7976931348623157e308]
    for edge in (0.0001, 0.00001, 0.9999999999999999, 1e15, 1e16):
        values.extend([math.nextafter(edge, 0), edge, math.nextafter(edge, math.inf)])
    # 末位半偶、进位为整十和二进制尾差，分别核对正负数与重复命中缓存的结果。
    rounding = [
        8.04, math.nextafter(20.0, 0), 1e14 + 0.25, 1e14 + 0.75,
        1e15 + 0.5, 1e15 + 1.5, 1e15 + 9.5, math.nextafter(2.0**52, 0),
    ]
    limits = (1048576, 16384, 32767, csv.field_size_limit())
    for numbers in (
        values * 32, [i / 97 for i in range(500)] + values * 10,
        (rounding + [-x for x in rounding]) * 32,
    ):
        fields = [[str(x)] for x in numbers]
        batch = rust.report_batch(1, fields, [True], [0])
        parsed = rust.report_csv_batch(1, [str(x) + "\n" for x in numbers], [True], [0], [], limits)
        assert parsed and parsed[0] == batch and parsed[1] == len(numbers)
        assert batch
        sheet = ET.fromstring(f"<sheet>{batch[0]}</sheet>")
        chart = ET.fromstring(f'<chart xmlns:c="chart">{batch[1][0]}</chart>')
        expected = [format(x, ".16g") for x in numbers]
        assert [v.text for v in sheet.findall(".//v")] == expected
        assert [v.text for v in chart.findall(".//{*}v")] == expected


@pytest.mark.parametrize("tail", ['"跨\n行,进程"', '"中文""进程"', "普通进程"])
def test_csv_xml_prefix_is_not_reparsed_at_quoted_or_plain_tail(
    rust, tmp_path, monkeypatch, tail,
):
    """跨原始读块及批次迁移到标准解析器，字段包含换行时仍按逻辑行计算。"""
    from mobileperf.android import excel
    from mobileperf.android.report import Report

    data = (
        "datetime,package,pid,pid_cpu%\r\n" + ("t,,," + " " * 55 + "0\r\n") * 1100
        + f"22,{tail},7,1.23456789012345678\r\n" + "23,尾部,7,2\r\n" * 1200 + "24,最后,7,3"
    )
    source = tmp_path / "cpuinfo.csv"
    source.write_bytes(data.encode("utf-8-sig"))
    monkeypatch.setenv("ADBLAB_NATIVE_BACKEND", "python")
    Report(str(tmp_path))
    book, = tmp_path.glob("*.xlsx")
    reference = _xlsx_contents(book)
    book.rename(tmp_path / "reference.xlsx")
    monkeypatch.setenv("ADBLAB_NATIVE_BACKEND", "rust")
    reader, parsed = csv.reader, []

    def tracked(*args, **kwargs):
        for row in reader(*args, **kwargs):
            parsed.append(row[0])
            yield row

    monkeypatch.setattr(excel.csv, "reader", tracked)
    Report(str(tmp_path))
    assert parsed[0] == "datetime" and "t" not in parsed
    assert parsed == (["datetime", "22", *(["23"] * 1200), "24"]
                      if '"' in tail else ["datetime"])
    result, = tmp_path.glob("summary_*.xlsx")
    assert _xlsx_contents(result) == reference


def test_native_xlsx_late_special_cell_replays_only_that_sheet(rust, tmp_path, monkeypatch):
    from mobileperf.android.excel_stream import ReportWorkbook
    from mobileperf.android.report import Report

    add_sheet = ReportWorkbook.add_worksheet
    registered = []

    def check_fragments_closed(book, name, *args, **kwargs):
        registered.append(name)
        if name == "cpuinfo":
            assert not any("pid_cpu%" in part.read_text(encoding="utf-8")
                           for part in tmp_path.rglob("rows.xml"))
        return add_sheet(book, name, *args, **kwargs)

    monkeypatch.setattr(ReportWorkbook, "add_worksheet", check_fragments_closed)

    (tmp_path / "cpuinfo.csv").write_text(
        "datetime,package,pid_cpu%\n" + "now,app,5\n" * 1200 + "end,app,=1+2\n",
        encoding="utf-8",
    )
    (tmp_path / "thread_num.csv").write_text(
        "datatime,thread_num\n1,4\n2,5\n", encoding="utf-8",
    )
    Report(str(tmp_path))
    assert sorted(registered) == ["cpuinfo", "thread_num"]
    with zipfile.ZipFile(next(tmp_path.glob("*.xlsx"))) as archive:
        sheets = [archive.read(f"xl/worksheets/sheet{i}.xml") for i in (1, 2)]
        formula_sheet, = (sheet for sheet in sheets if b"<f>1+2</f>" in sheet)
        assert formula_sheet.count(b"<row ") == 1202
        assert sum(b"inlineStr" in sheet for sheet in sheets) == 1
        assert archive.testzip() is None
    assert not list(tmp_path.glob(".summary-*"))


@pytest.mark.parametrize("part", ["rows.xml", "column-1.xml"])
def test_native_xlsx_write_error_closes_xml_before_directory_cleanup(
    rust, tmp_path, monkeypatch, part,
):
    """保留对文件的引用，防止仅靠解释器析构在非 Windows 主机上碰巧清理成功。"""
    from mobileperf.android import excel_stream, report

    previous = tmp_path / "summary_before.xlsx"
    previous.write_bytes(b"complete")
    csv_path = tmp_path / "thread_num.csv"
    csv_path.write_text("datatime,thread_num\n1,4\n2,5\n", encoding="utf-8")
    monkeypatch.setattr(report.TimeUtils, "getCurrentTimeUnderline", lambda: "before")
    handles = []
    copy_xml = excel_stream._copy_xml

    def fail_one(path, target):
        if path.name == part:
            handles.append(target)
            raise OSError("synthetic disk full")
        copy_xml(path, target)

    monkeypatch.setattr(excel_stream, "_copy_xml", fail_one)
    with pytest.raises(OSError, match="disk full"):
        report.Report(str(tmp_path))
    assert len(handles) == 1 and handles[0].closed
    assert previous.read_bytes() == b"complete"
    assert set(tmp_path.iterdir()) == {csv_path, previous}


def test_repeated_multiline_records_resume_next_batch(rust, tmp_path, monkeypatch):
    path = tmp_path / "fps.csv"
    path.write_bytes(
        b"datetime,activity window,fps,jank\n"
        + b'1,"first,\nwindow",59,1\n2,"second\nwindow",58,2\n'
        + b"3,plain,60,0\n" * 4100
    )
    expected = charts.load_result_metrics(str(tmp_path), cancelled=lambda: False)
    monkeypatch.setattr(charts, "_CHUNK_CHARS", 64)
    batches = []

    def observed(*args):
        reader = rust.metric_reader(*args)

        def feed(lines):
            parsed = reader.feed(lines)
            batches.append(parsed)
            return parsed

        return SimpleNamespace(feed=feed, add_sample=reader.add_sample, take=reader.take)

    monkeypatch.setattr(charts, "native_backend", lambda: SimpleNamespace(metric_reader=observed))
    assert charts.load_result_metrics(str(tmp_path), cancelled=Event()) == expected
    assert sum(batches) >= 4096


def test_one_multiline_record_does_not_disable_remaining_native_batches(
    rust, tmp_path, monkeypatch,
):
    """单行异常或跨行字段交给标准库，下一条普通记录仍能用原生内核。"""
    report = tmp_path / "fps.csv"
    report.write_bytes(
        b"datetime,activity window,fps,jank\n"
        + b"1,plain,59,0\n" * 3999
        + b'2,"window,\nname",bad,1\n'
        + b"3,resumed,60,2\n" * 4200
    )
    expected = charts.load_result_metrics(str(tmp_path), cancelled=lambda: False)
    consumed = []

    class ObservedReader:
        def __init__(self, *args):
            self.reader = rust.metric_reader(*args)

        def feed(self, lines):
            parsed = self.reader.feed(lines)
            consumed.append(parsed)
            return parsed

        def __getattr__(self, name):
            return getattr(self.reader, name)

    monkeypatch.setattr(charts, "native_backend", lambda: SimpleNamespace(
        metric_reader=ObservedReader,
    ))
    assert charts.load_result_metrics(str(tmp_path)) == expected
    assert sum(consumed) == 8199
    assert expected["jank"].values[-1] == (2, 2)


def test_long_csv_field_stops_at_same_row_without_losing_prefix(rust, tmp_path, monkeypatch):
    import csv

    (tmp_path / "fps.csv").write_text(
        "datetime,activity window,fps,jank\n1,start,60,0\n"
        + "2," + ("a" * (csv.field_size_limit() + 1)) + ",50,2\n3,end,58,1\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(charts, "_CHUNK_CHARS", 10)
    actual = charts.load_result_metrics(str(tmp_path))
    assert actual == charts.load_result_metrics(str(tmp_path), cancelled=lambda: False)
    assert actual["fps"].values == [(0, 60)]
    assert actual["fps"].error == "Error"


def test_failed_read_preserves_completed_native_batches_with_error(rust, tmp_path, monkeypatch):
    """读取中途失败时，已确认的采样和错误状态都应保留。"""
    import io

    class InterruptedStream(io.StringIO):
        def __next__(self):
            if self.tell() == len(self.getvalue()):
                raise OSError("读取失败")
            return super().__next__()

        def readlines(self, hint=-1):
            return [next(self), next(self)]

    original = type(tmp_path).open

    def interrupted(path, *args, **kwargs):
        if path.name == "fps.csv":
            return InterruptedStream("datetime,fps\n10,60\n11,58\n")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(type(tmp_path), "open", interrupted)
    result = charts.load_result_metrics(str(tmp_path))
    assert result == charts.load_result_metrics(str(tmp_path), cancelled=lambda: False)
    assert result["fps"].values == [(0, 60), (1, 58)]
    assert result["fps"].error == "OSError"
