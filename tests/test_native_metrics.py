"""核对必需原生扩展的计算、兼容输入和取消契约。"""

import csv
import math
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
    monkeypatch.setenv("ADBLAB_NATIVE_BACKEND", "rust")
    native_backend.native_backend.cache_clear()
    try:
        backend = native_backend.native_backend()
        assert backend is not None
        yield backend
    finally:
        native_backend.native_backend.cache_clear()


def test_native_process_rows_filter_only_after_validating_the_snapshot(rust):
    source = "PID USER COMMAND\n12 shell cat app\n17 u0_a1 app --arg\n19 u10_a1 app"
    assert rust.samples.process_rows(source, ["app"]) == [
        ("u0_a1", 17, 0, "", "app"), ("u10_a1", 19, 0, "", "app"),
    ]
    assert len(rust.samples.process_rows(source)) == 3
    assert rust.samples.process_rows(source, []) == []
    with pytest.raises(ValueError, match="5") as failure:
        rust.samples.process_rows(source + "\n-1 u0_a1 SECRET", ["app"])
    assert "SECRET" not in str(failure.value)


@pytest.mark.parametrize("count", [1, 16, 128])
def test_sample_process_candidates_keep_conflicts_without_exposing_foreign_rows(rust, count):
    source = ("PID USER COMMAND\n17 u0_a1 other\n19 u0_a1 app\n17 u0_a1 app\n"
              "19 u10_a1 app\n21 u0_a1 unrelated\n21 root another\n17 u0_a1 app\n")
    names = ["app", *(f"missing{i}" for i in range(count - 1))]
    rows, conflicts = rust.samples.process_candidates(source, names)
    assert rows == rust.samples.process_rows(source, names)
    assert [row[1] for row in rows] == [19, 17, 19, 17]
    assert conflicts == [17, 19]
    assert rust.samples.process_candidates(source, []) == ([], [])
    with pytest.raises(ValueError, match="第 9 行"):
        rust.samples.process_candidates(source + "broken\n", names)


def test_native_frame_profile_matches_only_one_closed_section(rust):
    parse = rust.samples.gfxinfo_frames
    data = ("Window: app/.Main\n---PROFILEDATA---\nVsync,Flags,FrameCompleted,IntendedVsync,\n"
            "1_001_000_000,０,1015000000,+1000000000,\n---PROFILEDATA---\n")
    assert parse(data, "app/.Main") == [[1.0, 1.001, 1.015]]
    assert parse(data + data, "app/.Main") is None
    assert parse(data.replace("Window:", "Window: other/"), "app/.Main") is None
    assert parse(data.rsplit("---PROFILEDATA---", 1)[0], "app/.Main") is None


@pytest.mark.parametrize("mode", [None, "auto", "rust"])
@pytest.mark.parametrize("broken", [
    "missing", "version", "method", "reader", "build", "store", "query", "snapshot",
    "sample", "process", "candidates", "profile", "report", "top", "pss", "detail", "package",
    "uid", "interfaces", "ios", "metadata", "sections",
    "installed", "focus", "badging", "batch", "pid_events", "levels", "step", "receipt", "devices",
])
def test_missing_or_incompatible_extension_always_rejected(monkeypatch, mode, broken):
    import _adblab_native as native

    if mode is None:
        monkeypatch.delenv("ADBLAB_NATIVE_BACKEND", raising=False)
    else:
        monkeypatch.setenv("ADBLAB_NATIVE_BACKEND", mode)
    if broken == "missing":
        monkeypatch.setitem(sys.modules, "_adblab_native", None)
    elif broken == "version":
        # 即使所有方法都存在，也不能混用旧版曲线算法与新版协议。
        monkeypatch.setattr(native, "API_VERSION", native_backend.API_VERSION - 1)
    elif broken == "build":
        monkeypatch.setattr(native, "BUILD_ID", "", raising=False)
    elif broken in (
        "store", "query", "snapshot", "sample", "process", "candidates", "profile", "report",
        "top", "pss", "detail", "package", "uid", "interfaces", "ios", "metadata", "sections",
        "installed", "focus", "badging", "batch", "pid_events", "levels", "step",
        "receipt", "devices",
    ):
        cls, method = {
            "store": (native.LogStore, "append"),
            "levels": (native.LogStore, "levels"),
            "query": (native.ResultQuery, "scan"),
            "snapshot": (native.LogSnapshot, "lines"),
            "sample": (native.SampleMetrics, "memory"),
            "step": (native.SampleMetrics, "device_step"),
            "receipt": (native.InstalledApps, "receipt"),
            "devices": (native.DeviceListing, "parse"),
            "process": (native.SampleMetrics, "process_rows"),
            "candidates": (native.SampleMetrics, "process_candidates"),
            "profile": (native.SampleMetrics, "gfxinfo_frames"),
            "batch": (native.SampleMetrics, "frame_batch"),
            "pid_events": (native.SampleMetrics, "memory_sample"),
            "top": (native.SampleMetrics, "top_sample"),
            "pss": (native.SampleMetrics, "device_meminfo"),
            "detail": (native.SampleMetrics, "process_meminfo"),
            "package": (native.PackageSnapshot, "parse"),
            "installed": (native.InstalledApps, "finish"),
            "focus": (native.PackageSnapshot, "focus"),
            "badging": (native.PackageSnapshot, "badging"),
            "metadata": (native.PackageSnapshot, "metadata"),
            "sections": (native.PackageSnapshot, "sections"),
            "uid": (native.SampleMetrics, "uid_traffic"),
            "interfaces": (native.SampleMetrics, "device_traffic"),
            "ios": (native.IOSLogDecoder, "feed"),
            "report": (native.ReportReader, "summary"),
        }[broken]
        monkeypatch.setattr(cls, method, None)
    elif broken == "method":
        monkeypatch.setattr(native, "reduce_extrema", None, raising=False)
    else:
        monkeypatch.setattr(native, "MetricReader", SimpleNamespace(feed=lambda: None))
    native_backend.native_backend.cache_clear()
    try:
        with pytest.raises(RuntimeError, match=rf"Rust.*{native_backend.API_VERSION}.*安装"):
            native_backend.native_backend()
        with pytest.raises(RuntimeError, match="Rust"):
            native_backend.check_backend()
    finally:
        native_backend.native_backend.cache_clear()


def test_backend_default_and_override_use_the_checked_extension(monkeypatch):
    for mode in ("auto", "rust"):
        monkeypatch.setenv("ADBLAB_NATIVE_BACKEND", mode)
        native_backend.native_backend.cache_clear()
        assert native_backend.check_backend() == "rust"
    native_backend.native_backend.cache_clear()
    monkeypatch.setenv("ADBLAB_NATIVE_BACKEND", "python")
    with pytest.raises(ValueError, match="ADBLAB_NATIVE_BACKEND"):
        native_backend.native_backend()


def test_result_query_returns_original_spans_for_every_character_class(rust):
    assert rust.result_query("aBc").scan("🔋中\0AbC", 0) == (3, 6)
    assert rust.result_query("x").scan("🔋中", 0) is None
    for text in ("ß", "İ", "ı", "ſ", "K", "ﬃ", "\ud800"):
        assert rust.result_query("signal").scan(text + "signal", 0) == (1, 7)
    with pytest.raises(ValueError, match="查找词不能为空"):
        rust.result_query("")
    for query in ("中文", "x" * 257):
        assert rust.result_query(query).scan("sample", 0) is None
        assert rust.result_query(query).scan("sample" + query, 0) == (6, 6 + len(query))


@pytest.mark.parametrize("backend", ["auto", "rust"])
def test_result_search_preserves_regex_positions_at_chunk_edges(backend, monkeypatch):
    from services.tasks.result_search import find_result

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


def _watch_result_scans(rust, monkeypatch):
    calls = []
    scan = rust.result_query.scan

    def observed(pattern, block, start):
        calls.append((start, len(block)))
        return scan(pattern, block, start)

    monkeypatch.setattr(rust.result_query, "scan", observed)
    return calls


def test_ascii_task_search_uses_native_blocks_and_wraps(rust, monkeypatch):
    from services.tasks import result_search as search

    calls = _watch_result_scans(rust, monkeypatch)
    edge = search._FIRST + search._BLOCK
    start = edge - 2
    text = "z" * start + "sIGnal" + "y" * 5000
    for offset in (0, start + 1):
        match = search.find_result(text, "signal", offset)
        assert match.span() == (start, start + 6)
        assert match.group() == "sIGnal"
    # 不再复制重叠尾段，跨块匹配和跨回绕起点匹配都只能出现一次。
    front = [(0, search._FIRST), (search._FIRST, search._BLOCK)]
    assert calls == [
        *front, (edge, 5004), (start+1, search._FIRST),
        (start+1+search._FIRST, 5005-search._FIRST), *front, (edge, 4),
    ]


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


@pytest.mark.parametrize("markers", [(0,), (0, 2), (0, 1)])
def test_result_search_scans_every_special_block_once(rust, monkeypatch, markers):
    from services.tasks import result_search as search

    calls = _watch_result_scans(rust, monkeypatch)
    size = search._FIRST + 4 * search._BLOCK
    text = "中" * size
    for index in markers:
        at = search._FIRST + index * search._BLOCK + 48
        text = text[:at] + "ßK" + text[at + 2:]
    text = text[:-6] + "siGNaL"
    match = search.find_result(text, "signal", 0)
    assert match is not None and match.span() == (size - 6, size)
    assert calls == [(0, search._FIRST), *[
        (search._FIRST + i * search._BLOCK, search._BLOCK) for i in range(4)
    ]]
    assert sum(length for _, length in calls) == size


@pytest.mark.parametrize("offset", [
    True, -1.0, 0.5, "0", -2, 131072, 2, (-1, 5), (4092, 4098), (0, 7), (True, 7),
])
def test_result_search_disallows_unconfirmed_native_offsets(monkeypatch, offset):
    from services.tasks import result_search as search

    text = "中" * 5000 + "SiGnal"
    backend = SimpleNamespace(result_query=lambda _: SimpleNamespace(scan=lambda *_: offset))
    with monkeypatch.context() as patch:
        patch.setattr(search, "native_backend", lambda: backend)
        with pytest.raises(RuntimeError, match="无效区间"):
            search.find_result(text, "signal", 0)
    assert search.find_result(text, "signal", 0).span() == (5000, 5006)


@pytest.mark.parametrize("token", ["信号", "📱信号", "信号仪📱", "信号ﬃ", "信号Σ"])
def test_result_query_preserves_offsets_at_wide_block_edges(token):
    from services.tasks.result_search import find_result

    for start in (4095, 4096, 135167):
        text = "中" * (start - 2) + "📱\ud800" + token + "余" * 2048
        match = find_result(text, token, 0)
        assert match.span() == (start, start + len(token))
        assert match.group() == token
        assert match.selection(0) == (start + 1, start + 1 + len(token) + token.count("📱"))
    assert find_result("中" * 5000 + "\ud83d\udcf1", "📱", 0) is None

@pytest.mark.parametrize("size", [1, 255, 256, 257, 258, 4097, 131075])
def test_result_search_crosses_arbitrary_keyword_and_surrogate_boundaries(size):
    from services.tasks.result_search import find_result

    start = 4095
    token = "a" * (size - 1) + "K"
    text = "\ud800" + "a" * (start - 1) + token + "end"
    hit = find_result(text, "A" * (size - 1) + "k", start + 1)
    assert hit.span() == (start, start + size)
    assert hit.group() == token
    assert hit.selection(0) == hit.span()
    assert find_result("\ud800\udc00", "𐀀", 0) is None
    assert find_result("𐀀\ud800\udc00", "\ud800\udc00", 0).span() == (1, 3)


def _directory_digest(listing):
    """逐字段验证 0fe3450a 的独立快照。包括原始名称、排序、显示列和完整链接。"""
    import hashlib
    import json
    from dataclasses import astuple

    rows = [astuple(row) for row in listing.entries]
    payload = json.dumps([rows, listing.symlink_targets], ensure_ascii=False,
                         sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(payload).hexdigest()


@pytest.mark.parametrize("descending", [False, True])
def test_native_directory_order_preserves_groups_ties_and_rejects_partial_keys(rust, descending):
    names = ["a", "b", "..", "d", "e", "f"]
    groups = bytes((2, 1, 0, 1, 2, 2))
    sizes = [2**63 - 1, 1, 0, 2, 0, 2**63 - 1]
    before, after = "0001-01-01 00:00:00", "2024-02-29 23:59:59"
    dates = [after, before, "-", after, before, after]
    expected = [2, 3, 1, 0, 5, 4] if descending else [2, 1, 3, 4, 0, 5]
    rows = [(name, "File", "-", dates[i], sizes[i], groups[i] != 2, False)
            for i, name in enumerate(names)]
    view = rust.directory_snapshot.from_entries(rows)
    for column in ("size", "modified"):
        assert view.ordered(column, descending).names() == [names[i] for i in expected]
    # 旧的定长日期列拒绝混合格式。新接口完整保留每个字段，缺年和未知值固定放在组尾。
    for invalid in ("2025-02-29 12:00:00", "Jan 02 12:30", "2024-02-29T23:59:59", "a\0b"):
        record = (*rows[0][:3], invalid, *rows[0][4:])
        mixed = rust.directory_snapshot.from_entries([record, *rows[1:]])
        assert mixed.ordered("modified", descending).names()[-1] == "a"
        assert mixed.rows(0, 1) == [record]
    for bad in (expected[:-1], [*expected, 6], [0] * len(rows)):
        with pytest.raises(ValueError):
            view.permuted(bad)
    with pytest.raises(ValueError):
        rust.directory_snapshot.from_entries([("a", "File", "-", after, -1, False, False)])


def test_directory_native_matches_unicode_sort_links_and_size_limits(rust):
    from services import file_explorer as files

    def record(name, size, mode="-", target=""):
        return f"{name}\0{mode}rwxr-xr-x|{size}|2026-09-29 12:00:00.7 -0800\n\0{target}\0".encode()

    raw = (files.DIRECTORY_LIST_PREFIX
           + record("A.ß", 0) + record("a.ß", 1280) + record(" 目录 ", 42, "d")
           + record("链接 -> 旧", 17, "l", "a\r\nb\n\n") + record("İ.TXT", 2**63 - 1)
           + b"".join(record(f"sample-{i}", i * 128) for i in range(1024)))
    assert rust.directory_snapshot.parse(raw).count() == 1029
    parsed = files.parse_directory_listing(raw)
    assert parsed.symlink_targets == {"链接 -> 旧": "a\r\nb\n"}
    assert parsed.entries[2].name == "A.ß" and parsed.entries[2].file_type == "SS"
    assert parsed.entries[3].size_text == "1.2 KB"
    assert _directory_digest(parsed) == (
        "c18efd2af6fd6e85ac7a1793d6a7447095c32b1eee233bf17fa81c40aadb9e9c"
    )
    # 与旧协议相同，完整接收 Unicode 十进制数，错误尾部整份拒绝。
    localized = raw + record("other", "１２")
    assert files.parse_directory_listing(localized).entries[5].size == 12
    for tail in (record("a.ß", 4), record("other", 2**63), record("..", 1), b"tail\0",
                 record("line\nbreak", 4), record("link", 4, "l"), record("file", 1, "-", "x"),
                 record("label", 1).replace(b"label", b"\xff")):
        with pytest.raises(ValueError):
            rust.directory_snapshot.parse(raw + tail)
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
    view = rust.directory_snapshot.parse(raw)
    assert view.count() == 4176
    assert len(view.rows(0, 128)) == 128
    with pytest.raises(IndexError):
        view.rows(view.count() - 1, 2)
    monkeypatch.setattr(files, "_format_bytes", lambda _: pytest.fail("大小列应由原生快照提供"))
    assert _directory_digest(files.parse_directory_listing(raw)) == (
        "e984e2f61bb6a9a8f1d3878053bf83d4d18a91751363b63eff00b0419fe7c69b"
    )
    monkeypatch.setattr(files, "native_backend", lambda: SimpleNamespace(directory_snapshot=None))
    with pytest.raises(AttributeError):
        files.parse_directory_listing(raw)


@pytest.mark.parametrize("rows", [1999, 2000, 2001, 3999, 4000, 4001, 20001])
def test_native_report_matches_python_across_reductions(rust, tmp_path, rows):
    from tests.metric_reference import stream_reference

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
    # 逐行和整块共享一个原生累积器，再由独立标尺从原始有效样本计算每一列。
    assert set(expected) == {"traffic_total", "traffic_rx", "traffic_tx", "fps"}
    assert expected["fps"].values == [(0, 59.5)]
    for key, samples in {
        "traffic_total": [(i + 2, i % 47) for i in range(rows)],
        "traffic_tx": [(i + 2, i % 23) for i in range(rows)],
        "traffic_rx": [(i + 2, 1) for i in range(0, rows, 5)],
    }.items():
        assert expected[key].values == stream_reference(samples, charts.MAX_METRIC_POINTS)


def test_native_quoted_and_offset_dates_do_not_reopen_source(rust, tmp_path, monkeypatch):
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

        def missing_time(self):
            return self.reader.missing_time()

        def feed(self, lines, **options):
            consumed = self.reader.feed(lines, **options)
            assert 0 < consumed < 100
            event.set()
            return consumed

    backend = SimpleNamespace(metric_reader=StopDuringRead)
    monkeypatch.setattr(charts, "native_backend", lambda: backend)
    assert charts.load_result_metrics(str(tmp_path), cancelled=event) == {}
    assert event.is_set()


def _log_counts(rust, lines, query):
    """同一原生索引验证累计数、按序定位、导出与空行，不在测试里复制计数算法。"""
    store = rust.log_store(len(lines))
    store.append([(s, "I", 1) for s in lines], ())
    store.set_query(query)
    assert store.index_block(len(lines), 1 << 20) == (len(lines), sum(map(len, lines)), len(lines))
    counts = [0] * len(lines)
    for n in range(1, store.total() + 1):
        row, which = store.select(n)
        assert counts[row] == which
        assert store.occurrence(store.visible_id(row), which) == n
        counts[row] += 1
    assert store.export_snapshot().lines(0, len(lines)) == [
        line for line, count in zip(lines, counts, strict=True) if count
    ]
    return counts


def test_native_display_uses_qt_units_without_a_second_python_slice(rust):
    """整行拼接一次完成。文档末尾段落符占一位，孤立代理项不做替换。"""
    store = rust.log_store(8)
    lines = ["a", "🌐🌐", "\ud800中", "🌐\n"]
    store.append([(s, "I", 1) for s in lines], ())
    for budget, count in [(1, 0), (2, 1), (6, 1), (7, 2), (9, 2), (10, 3), (13, 3), (14, 4)]:
        expected = "\n".join(lines[:count]).removesuffix("\n")
        if count == 4:
            expected += "\u2028"
        assert store.display(0, 4, budget, False) == (count, expected)
    assert store.display(1, 2, 1, True) == (1, "🌐🌐")
    assert store.export_snapshot().lines(0, 4) == lines


def test_native_log_prefix_does_not_approximate_casefold_or_split_original_lines(rust):
    from itertools import accumulate

    rows = ["中AAa", "", "中文🔋Aa"]
    assert list(accumulate(_log_counts(rust, rows, "aa"), initial=7)) == [7, 8, 8, 9]
    assert _log_counts(rust, ["电量：95％，正在充电（USB）！"], "usb") == [1]
    assert _log_counts(rust, ["Straße", "İ", "ﬃ", "Σ", "line\0break", "ＵＳＢ"], "s") == [
        2, 0, 0, 0, 0, 0,
    ]


def test_native_search_handles_unit_symbols_without_expanding_case_rules(rust):
    for unit in "°±×÷℃℉":
        assert unit.casefold() == unit
        row = "a" * 17 + f"中🔋{unit}END{unit}"
        assert rust.result_query("end").scan(row, 0) == (20, 23)
        assert _log_counts(rust, [row, "µ" + row, row + "ß"], unit) == [2, 2, 2]
        assert _log_counts(rust, [row], unit) == [2]


def test_native_search_preserves_task_symbols_and_text_offsets(rust):
    import re

    symbols = "⏱⚠✅❌\ufe0f\ufffd" + "".join(map(chr, range(0x2500, 0x2580)))
    for i, mark in enumerate(symbols):
        assert mark.casefold() == mark and not re.search("[a-z]", mark, re.IGNORECASE)
        prefix = "a" * (i % 32) + "🔋中" + mark + "\ufe0f"
        row = prefix + "End" + mark
        assert rust.result_query("end").scan(row, 0) == (len(prefix), len(prefix) + 3)
        assert _log_counts(rust, [row], "end") == [1]
        assert _log_counts(rust, [row], mark) == [row.casefold().count(mark)]
    for letter in "ßİıſKﬃµＡ":
        text = "⚠️ " + letter + " " + "═" * 40
        assert rust.result_query("i").scan(text, 0) == ((3, 4) if letter in "İı" else None)
        assert _log_counts(rust, [text], "s") == [int(letter in "ßſ")]


def test_all_log_rows_use_the_same_native_casefold(rust):
    rows = ["→App: SS", "Straße", "ss\0ss", "K", "Ａ", "\ud800", "SSSS"]
    assert _log_counts(rust, rows, "ss") == [
        1, 1, 2, 0, 0, 0, 2,
    ]
    rows = ["ı", "İ", "i", "I", "ς", "İ\u0307", "K"]
    assert _log_counts(rust, rows, "i") == [0, 1, 1, 1, 0, 1, 0]
    assert _log_counts(rust, ["ABC\0", "\ud800\0S", "\ud800\udc00"], "\ud800") == [0, 1, 1]


def test_native_threadtime_matches_only_complete_headers(rust):
    prefix = "11-09 23:10:01.23 "
    rows = [prefix + "  101 52 E Demo: 中文", prefix + "00202\t53 A  extra",
            "E/other: msg", prefix + "13 33 WX malformed", prefix + "１３ 33 D unicode",
            prefix + "13 33 D", prefix + "4294967296 128 D too long"]
    lines, first = rust.android_batch([(0, s) for s in rows], 0, None, 4300)
    assert first == 0
    assert [text for text, _, _ in lines] == rows
    assert [(level, pid) for _, level, pid in lines] == [
        ("E", 101), ("A", 202), ("E", 0), ("U", 0), ("D", 13), ("U", 0), ("D", 4294967296),
    ]
    assert rust.android_batch([(0, "log\0body")], 0, None, 4300) == ([("log\0body", "U", 0)], None)
    assert rust.android_batch([(0, s) for s in rows], 0, [0, 13], 4300) == ([(rows[4], "D", 13)], 0)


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


def _check_api10_sheet(path, fixture):
    """旧提交 c599cbd4 的实际工作簿。整份单元格、使用区域、列宽、缓存及绘图锚点分别核对。"""
    import hashlib
    import json
    from pathlib import Path

    def digest(value):
        if isinstance(value, bytes):
            raw = value.replace(b"\r\n", b"\n")
        else:
            raw = json.dumps(value, sort_keys=True, ensure_ascii=False).encode()
        return hashlib.sha256(raw).hexdigest()

    golden = Path(__file__).parent / "fixtures" / "mobileperf-api10.json"
    reference = json.loads(golden.read_text(encoding="utf-8"))[fixture]
    cells, bounds, widths, chart, drawing = _xlsx_contents(path)
    assert len(cells) == reference["count"]
    assert digest(cells) == reference["cells"]
    assert digest(bounds) == reference["bounds"]
    assert digest([column.attrib for column in ET.fromstring(widths)]) == reference["widths"]
    assert digest(chart) == reference["chart"]
    assert digest(drawing) == reference["drawing"]
    return cells


def test_native_xlsx_preserves_cells_missing_samples_and_complete_chart_caches(rust, tmp_path):
    """跨批次保留名称首行、空洞、精度、重复指标列和内联文本，不复用界面抽稀数据。"""
    from mobileperf.android.report import Report

    directory = tmp_path / "报告 空格"
    directory.mkdir()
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
        assert b'inlineStr' in archive.read("xl/worksheets/sheet1.xml")
    cells = _check_api10_sheet(path, "normal")
    assert not list(directory.glob(".summary-*"))
    assert cells["G2052"] == (True, f"{2050 / 7:.16g}", None)


_LIMITS = (1048576, 16384, 32767, csv.field_size_limit())


@pytest.mark.parametrize(("host", "arch", "frozen"), [
    ("darwin", "arm64", False), ("darwin", "arm64", True), ("darwin", "x86_64", False),
    ("win32", "AMD64", False), ("linux", "x86_64", False),
])
def test_csv_route_is_identical_for_all_hosts(rust, monkeypatch, host, arch, frozen):
    """模拟平台只核对分派约束，不能替代目标系统编译和冻结程序验收。"""
    import platform

    monkeypatch.setattr(native_backend, "sys", SimpleNamespace(platform=host, frozen=frozen))
    monkeypatch.setattr(platform, "machine", lambda: arch)
    auto = native_backend._resolve("auto")
    assert not hasattr(auto, "use_csv_blocks")
    assert auto.report_reader is rust.report_reader is native_backend._resolve("rust").report_reader
    table = auto.report_reader(["pid_cpu%"], _LIMITS, 1)
    batches = table.feed("t,package,pid_cpu%\n1,,0\n2,app,4\n", eof=True)
    assert len(batches) == 1 and batches[0][3] == 3
    assert table.summary() == (
        3, 3, [21, 14, 10], [(2, (2, 1), "app")], [0, 2], (0, 0, 2, 2), True, False, 0,
    )
    assert b'<c r="C2"><v>0</v></c>' in batches[0][0]


def test_csv_xml_batches_preserve_shape_budget_and_package_positions(rust):
    """空行占逻辑行号。带引号及跨块记录与普通行使用相同分批预算。"""
    table = rust.report_reader(["pid_cpu%"], _LIMITS, 1)
    table.feed("t,package,pid_cpu%\n" + "\n" * 6)
    source = "\r\nt,package,0\rx,  ,,,extra\n中&,应用,1\n" + 'y,"a,b",2\nz,new,3'
    batch, = table.feed(source, eof=True)
    info = table.summary()
    assert (batch[3], info[1], info[3]) == (6, 5, [(2, (10, 1), "应用")])
    assert b'r="B12" t="inlineStr"><is><t>a,b</t>' in batch[0]
    assert b'<c r="C13"><v>3</v></c>' in batch[0]
    for line, count in [("x\n", 1024), ("长" * 32767 + "\n", 8), ("," * 16383 + "\n", 1)]:
        table = rust.report_reader([], _LIMITS, 1)
        table.feed("first\n")
        # 逐块送完 1,025 条记录。超宽样本不在测试进程中同时保留整份 XML。
        consumed = []
        for i in range(0, 1025, count + 1):
            size = min(count + 1, 1025 - i)
            consumed.extend(part[3] for part in table.feed(line * size, eof=i + size == 1025))
        assert consumed[0] == count
        assert sum(consumed) == 1025
    table = rust.report_reader([], _LIMITS, 1)
    encoded, = table.feed("x,1\ny,=1+2", eof=True)
    assert b"<f>1+2</f><v>0</v>" in encoded[0]
    assert encoded[3] == 2


def test_report_numeric_blocks_match_16g_cells_and_chart_points(rust):
    """单块和跨块的重复值、不同符号和临界指数不能借用彼此的文本。"""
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
        source = "".join(f"{value}\n" for value in numbers)
        reader = rust.report_reader(["value"], limits, 1)
        reader.feed("value\n")
        blocks = reader.feed(source, eof=True)
        assert sum(batch[3] for batch in blocks) == len(numbers)
        xml = b"".join(batch[0] for batch in blocks).decode()
        cache = b"".join(batch[1][0] for batch in blocks).decode()
        split = rust.report_reader(["value"], limits, 1)
        split.feed("value\n")
        parts = [part for i in range(0, len(source), 37)
                 for part in split.feed(source[i:i + 37], eof=i + 37 >= len(source))]
        assert b"".join(part[0] for part in parts).decode() == xml
        assert b"".join(part[1][0] for part in parts).decode() == cache
        sheet = ET.fromstring(f"<sheet>{xml}</sheet>")
        chart = ET.fromstring(f'<chart xmlns:c="chart">{cache}</chart>')
        expected = [format(x, ".16g") for x in numbers]
        assert [v.text for v in sheet.findall(".//v")] == expected
        assert [v.text for v in chart.findall(".//{*}v")] == expected


@pytest.mark.parametrize("tail", ['"跨\n行,进程"', '"中文""进程"', "普通进程"])
def test_csv_xml_prefix_is_not_reparsed_at_quoted_or_plain_tail(
    rust, tmp_path, monkeypatch, tail,
):
    """字段跨越读取块后仍只编码一次，不能从记录中途重读。"""
    from mobileperf.android import excel
    from mobileperf.android.report import Report

    data = (
        "datetime,package,pid,pid_cpu%\r\n" + ("t,,," + " " * 55 + "0\r\n") * 1100
        + f"22,{tail},7,1.23456789012345678\r\n" + "23,尾部,7,2\r\n" * 1200 + "24,最后,7,3"
    )
    source = tmp_path / "cpuinfo.csv"
    source.write_bytes(data.encode("utf-8-sig"))
    from mobileperf.android import excel_stream

    monkeypatch.setattr(excel_stream, "_CHUNK_CHARS", 127)
    monkeypatch.setattr(excel.csv, "reader", lambda *_: pytest.fail("不应使用 Python 接续 CSV"))
    Report(str(tmp_path))
    result, = tmp_path.glob("summary_*.xlsx")
    fixture = "multi" if "\n" in tail else ("quote" if '"' in tail else "plain")
    cells = _check_api10_sheet(result, fixture)
    assert cells["A1102"] == (True, "22", None)
    assert cells["A2303"] == (True, "24", None)


def test_native_xlsx_late_special_cell_never_replays_sheet(rust, tmp_path, monkeypatch):
    from mobileperf.android.excel_stream import ReportWorkbook
    from mobileperf.android.report import Report

    add_sheet = ReportWorkbook.add_worksheet
    registered = []

    def check_fragments_closed(book, name, *args, **kwargs):
        registered.append(name)
        if name == "cpuinfo":
            complete, = (xml for path in tmp_path.rglob("rows.xml")
                         if "pid_cpu%" in (xml := path.read_text(encoding="utf-8")))
            assert complete.count("<row ") == 1202
            assert "<f>1+2</f>" in complete
        return add_sheet(book, name, *args, **kwargs)

    from mobileperf.android import excel
    from mobileperf.extlib.xlsxwriter.worksheet import Worksheet

    opened = []

    def open_once(path, *args, **kwargs):
        assert path not in opened
        opened.append(path)
        stream = open(path, *args, **kwargs)
        stream.seek = lambda *_: pytest.fail("不得从头重写工作表")
        return stream

    monkeypatch.setattr(excel, "open", open_once, raising=False)
    monkeypatch.setattr(Worksheet, "write", lambda *_: pytest.fail("禁止逐格回写"))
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
    assert len(opened) == 2
    with zipfile.ZipFile(next(tmp_path.glob("*.xlsx"))) as archive:
        sheets = [archive.read(f"xl/worksheets/sheet{i}.xml") for i in (1, 2)]
        formula_sheet, = (sheet for sheet in sheets if b"<f>1+2</f>" in sheet)
        assert formula_sheet.count(b"<row ") == 1202
        assert sum(b"inlineStr" in sheet for sheet in sheets) == 2
        assert archive.testzip() is None
    assert not list(tmp_path.glob(".summary-*"))


def test_report_cell_types_and_links_survive_chunk_boundaries(tmp_path, monkeypatch):
    from mobileperf.android import excel_stream
    from mobileperf.android.excel import Excel

    rich = ('<r><rPr><b/><color rgb="FF00AA00"/></rPr><t>A &amp; B</t></r>'
            '<r><t xml:space="preserve"> 中文</t></r>')
    literal = "<r><t>text</t></r><r><extra/></r>"
    url = "https://example.org/a b?q=x&k=1#new here"
    source = tmp_path / "summary.csv"
    with source.open("w", encoding="utf-8-sig", newline="") as stream:
        csv.writer(stream).writerows([
            ("time", "value", "note"), ("a", "０", url), ("b", "{=MAX(B2:B2)}", rich),
            ("c", "=2+2", "_x000D_\r\x0b\0"), ("d", "1_234", literal),
        ])
    monkeypatch.setattr(excel_stream, "_CHUNK_CHARS", 3)
    path = tmp_path / "summary.xlsx"
    writer = Excel(str(path), temp_directory=str(tmp_path))
    writer.csv_to_xlsx(source, "单元格", "t", "y", ["value"])
    writer.save()
    cells, *_ = _xlsx_contents(path)
    assert cells["B2"] == (True, "0", None)
    assert cells["B3"] == (True, "0", "MAX(B2:B2)")
    assert cells["B4"] == (True, "0", "2+2")
    assert cells["B5"] == (True, "1234", None)
    assert cells["C2"] == (False, url, None)
    assert cells["C4"][1] == "_x005F_x000D__x000D__x000B__x0000_"
    assert cells["C5"][1] == literal
    with zipfile.ZipFile(path) as archive:
        sheet = ET.fromstring(archive.read("xl/worksheets/sheet1.xml"))
        rels = ET.fromstring(archive.read("xl/worksheets/_rels/sheet1.xml.rels"))
    assert sheet.find('.//{*}c[@r="B3"]/{*}f').attrib == {"t": "array", "ref": "B3"}
    assert sheet.find('.//{*}hyperlink[@ref="C2"]').get("location") == "new%20here"
    assert rels[0].get("Target") == "https://example.org/a%20b?q=x&k=1"
    assert rels[0].get("TargetMode") == "External"
    runs = sheet.findall('.//{*}c[@r="C3"]/{*}is/{*}r')
    assert [r.findtext("{*}t") for r in runs] == ["A & B", " 中文"]
    assert runs[0].find("{*}rPr/{*}b") is not None
    assert set(tmp_path.iterdir()) == {source, path}


def test_many_series_include_first_column_and_sparse_caches(tmp_path, monkeypatch):
    from mobileperf.android import excel_stream
    from mobileperf.android.excel import Excel

    source = tmp_path / "wide.csv"
    with source.open("w", encoding="utf-8", newline="") as stream:
        csv.writer(stream).writerows([
            ["m"] * 70, [*range(70)], ["word"] + [None] * 69, [*range(100, 170)],
        ])
    monkeypatch.setattr(excel_stream, "_CHUNK_CHARS", 31)
    monkeypatch.setattr(excel_stream, "_OPEN_COLUMN_LIMIT", 2)
    path = tmp_path / "wide.xlsx"
    writer = Excel(str(path), temp_directory=str(tmp_path))
    writer.csv_to_xlsx(source, "wide", "t", "y", ["m"])
    writer.save()
    with zipfile.ZipFile(path) as archive:
        assert archive.testzip() is None
        chart = ET.fromstring(archive.read("xl/charts/chart1.xml"))
    series = chart.findall(".//{*}ser")
    assert len(series) == 70
    for index, line in enumerate(series):
        points = line.find("{*}val/{*}numRef/{*}numCache")
        assert points.find("{*}ptCount").get("val") == "3"
        expected = {"0": str(index), "2": str(index + 100)}
        if index == 0:
            expected["1"] = "0"
        assert {pt.get("idx"): pt.findtext("{*}v") for pt in points.findall("{*}pt")} == expected
        assert line.findtext('{*}cat/{*}strRef/{*}strCache/{*}pt[@idx="1"]/{*}v') == "word"
    assert set(tmp_path.iterdir()) == {source, path}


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

        def feed(lines, **options):
            parsed = reader.feed(lines, **options)
            batches.append(parsed)
            return parsed

        return SimpleNamespace(feed=feed, missing_time=reader.missing_time,
                               summary=reader.summary, take=reader.take)

    monkeypatch.setattr(charts, "native_backend", lambda: SimpleNamespace(metric_reader=observed))
    assert charts.load_result_metrics(str(tmp_path), cancelled=Event()) == expected
    assert sum(batches) == 4102


def test_one_multiline_record_does_not_disable_remaining_native_batches(
    rust, tmp_path, monkeypatch,
):
    """含跨行字段和无效指标的记录也由同一内核一次解析。"""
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

        def feed(self, lines, **options):
            parsed = self.reader.feed(lines, **options)
            consumed.append(parsed)
            return parsed

        def __getattr__(self, name):
            return getattr(self.reader, name)

    monkeypatch.setattr(charts, "native_backend", lambda: SimpleNamespace(
        metric_reader=ObservedReader,
    ))
    assert charts.load_result_metrics(str(tmp_path)) == expected
    assert sum(consumed) == 8199 + 1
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
        def read(self, size=-1):
            if self.tell() == len(self.getvalue()):
                raise OSError("读取失败")
            assert 0 < size <= charts._CHUNK_CHARS
            return super().read(size)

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


def test_native_loader_only_resolves_once_per_process(monkeypatch):
    monkeypatch.setenv("ADBLAB_NATIVE_BACKEND", "auto")
    native_backend.native_backend.cache_clear()
    try:
        backend = native_backend.native_backend()
        monkeypatch.setattr(native_backend, "_resolve", lambda *_: pytest.fail("重复加载"))
        assert native_backend.native_backend() is backend
    finally:
        native_backend.native_backend.cache_clear()


def test_frozen_loader_requires_its_own_binary(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    native_backend.native_backend.cache_clear()
    try:
        with pytest.raises(RuntimeError, match="完整应用"):
            native_backend.native_backend()
    finally:
        native_backend.native_backend.cache_clear()


def test_source_loader_rejects_foreign_same_api_binary(tmp_path, monkeypatch):
    """自检和 PyCharm 只能加载当前解释器对应的动态库。"""
    from pathlib import Path

    import _adblab_native

    module = sys.modules["_adblab_native._adblab_native"]
    monkeypatch.setattr(module, "__file__", str(tmp_path / "another" / Path(module.__file__).name))
    native_backend.native_backend.cache_clear()
    try:
        with pytest.raises(RuntimeError, match="当前解释器"):
            native_backend.native_backend()
    finally:
        native_backend.native_backend.cache_clear()
    assert _adblab_native.API_VERSION == native_backend.API_VERSION


def test_native_loader_explains_linker_errors(monkeypatch):
    import builtins

    import_module = builtins.__import__

    def fail(name, *args, **kwargs):
        if name == "_adblab_native":
            raise OSError("synthetic library load failure")
        return import_module(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fail)
    native_backend.native_backend.cache_clear()
    try:
        with pytest.raises(RuntimeError, match="动态库") as error:
            native_backend.native_backend()
        assert isinstance(error.value.__cause__, OSError)
    finally:
        native_backend.native_backend.cache_clear()


def test_pyo3_registration_and_stub_signatures_match():
    """类型桩中的函数、构造器和快照操作必须由实际加载的扩展提供。"""
    import ast
    import inspect
    from pathlib import Path

    import _adblab_native as native

    root = Path(__file__).resolve().parents[1]
    nodes = ast.parse((root / "typings/_adblab_native.pyi").read_text(encoding="utf-8")).body
    expected: set[str] = set()
    for node in nodes:
        if isinstance(node, ast.FunctionDef):
            expected.add(node.name)
            assert list(inspect.signature(getattr(native, node.name)).parameters) == [
                a.arg for a in node.args.args
            ]
        elif isinstance(node, ast.ClassDef):
            expected.add(node.name)
            cls = getattr(native, node.name)
            methods = [item for item in node.body if isinstance(item, ast.FunctionDef)]
            fields = {item.target.id for item in node.body
                      if isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name)}
            assert all(inspect.isgetsetdescriptor(vars(cls)[field]) for field in fields)
            assert {item.name for item in methods if item.name != "__init__"} | fields == {
                key for key in vars(cls)
                if not key.startswith("_") or key in ("__len__", "__getitem__")
            }
            for method in methods:
                args = [a.arg for a in (*method.args.args, *method.args.kwonlyargs)]
                if method.args.kwonlyargs:
                    params = inspect.signature(getattr(cls, method.name)).parameters
                    for param in method.args.kwonlyargs:
                        assert params[param.arg].kind == inspect.Parameter.KEYWORD_ONLY
                if method.name == "__init__":
                    assert list(inspect.signature(cls).parameters) == args[1:]
                else:
                    assert list(inspect.signature(getattr(cls, method.name)).parameters) == args
    assert expected == {k for k, v in vars(native).items() if not k.startswith("_") and callable(v)}
    assert native.API_VERSION == native_backend.API_VERSION
    assert isinstance(native.BUILD_ID, str) and native.BUILD_ID
