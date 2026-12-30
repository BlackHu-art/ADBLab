"""回放离线设备快照，经原有线程和视图计时，不启动 ADB、设备日志或应用查询。"""

from __future__ import annotations

import re
from contextlib import ExitStack
from pathlib import Path
from time import perf_counter, process_time, sleep
from unittest.mock import patch

from PySide6.QtCore import QEvent, QEventLoop, QObject, Qt, QTimer, Slot

from scripts.benchmark_hotpaths import _samples


def _no_device(*args, **kwargs):
    raise AssertionError("离线回放不应启动设备操作")


def _wait_ready(start, ready):
    """用原生事件循环等待，避免按一次处理事件睡眠一次而放大分批计时。"""
    loop = QEventLoop()
    tick = QTimer()
    tick.setTimerType(Qt.TimerType.PreciseTimer)
    gap, previous = 0., start

    def probe():
        nonlocal previous, gap
        now = perf_counter()
        gap, previous = max(gap, now - previous), now
        if ready() or now - start > 30:
            loop.quit()

    tick.timeout.connect(probe)
    tick.start(1)
    loop.exec()
    tick.stop()
    if not ready():
        raise TimeoutError("离线回放未完成")
    return 1000 * gap


def _directory_record(prefix, index):
    return (f"{prefix}-{index:06d}.txt\0-rw-r--r--|1024|2026-10-15 12:00:00.123456789 +0800\n\0\0"
            .encode())


def max_directory_rows() -> int:
    """按当前协议和定长样本计算最大行数，超限在分配样本前拒绝。"""
    from services import file_explorer as files

    capacity = files.DIRECTORY_LIST_LIMIT - len(files.DIRECTORY_LIST_PREFIX)
    return capacity // len(_directory_record("目录A", 0))


def directory(app, rows, rounds, *, from_rows=None) -> dict[str, object]:
    """只替换设备向临时文件的写入，交替返回不同文件名，防止旧画面误计为新首屏。"""
    from PySide6.QtTest import QTest

    from core.exec import CommandResult, CommandRunner
    from gui.features.file_explorer import FileExplorerPage
    from gui.workers.file_explorer import ADBWorker, TransferWorker
    from services import file_explorer as files

    prefixes = ("目录A", "目录B")
    navigating = from_rows is not None
    counts = (from_rows if navigating else rows, rows)
    paths = ("/test/a", "/test/b")
    inputs = [
        files.DIRECTORY_LIST_PREFIX + b"".join(
            _directory_record(prefix, i) for i in reversed(range(n))
        ) for prefix, n in zip(prefixes, counts, strict=True)
    ]
    parse, paint, ready, gap, complete = [], [], [], [], []
    original = files.parse_directory_listing

    def capture(command, output_path, **kwargs):
        assert command[1:4] == ["-s", "synthetic", "exec-out"]
        if navigating:
            assert target in command[-1]
        marker = re.search(r"ADBLAB_LIST_END_[a-f0-9]+", command[-1])[0].encode()
        Path(output_path).write_bytes(payload + marker)
        return CommandResult(success=True)

    def measured(raw):
        before = perf_counter()
        snapshot = original(raw)
        parse.append(1000 * (perf_counter() - before))
        return snapshot

    class PaintProbe(QObject):
        def eventFilter(self, obj, event):
            if (event.type() == QEvent.Type.Paint and len(paint) == turn
                    and page._file_name_at(1) == first):
                paint.append(1000 * (perf_counter() - start))
            return False

    def settled():
        matched = not navigating or page.current_path == page.path_field.text() == target
        if len(ready) == turn and matched and page._can_use_directory_snapshot():
            ready.append(1000 * (perf_counter() - start))
        return len(ready) > turn and len(paint) > turn

    with ExitStack() as stack:
        stack.enter_context(patch.object(CommandRunner, "run_to_file", capture))
        stack.enter_context(patch.object(files, "parse_directory_listing", measured))
        # DirectoryListWorker 继承 ADBWorker.start，目录从原线程正常投递。
        stack.enter_context(patch.object(ADBWorker, "run", _no_device))
        stack.enter_context(patch.object(TransferWorker, "start", _no_device))
        page = FileExplorerPage(device_ip="synthetic")
        page._loaded_once = True
        page.resize(1080, 640)
        page.show()
        app.processEvents()
        probe = PaintProbe()
        page.table.viewport().installEventFilter(probe)
        try:
            for turn in range((rounds + 1) * (2 if navigating else 1)):
                prefix, payload = prefixes[turn % 2], inputs[turn % 2]
                target = paths[turn % 2]
                count = counts[turn % 2]
                first = f"{prefix}-000000.txt"
                if navigating:
                    page.path_field.setFocus()
                    page.path_field.setText(target)
                    app.processEvents()
                start = perf_counter()
                if navigating:
                    QTest.keyClick(page.path_field, Qt.Key.Key_Return)
                else:
                    page._refresh()
                gap.append(_wait_ready(start, settled))
                assert len(parse) == turn + 1 and page._file_name_at(1) == first
                assert page._file_name_at(count) == f"{prefix}-{count - 1:06d}.txt"
                assert not page.grab().isNull()
                complete.append(1000 * (perf_counter() - start))
                if navigating:
                    assert not page._ops_controller._selected_names()
                    page.table.selectRow(1)
                    assert page._ops_controller._selected_names() == [first]
                    assert page._dpath(page.current_path, first) == f"{target}/{first}"
        finally:
            page.table.viewport().removeEventFilter(probe)
            page.request_dispose("benchmark")
            page.close()
            app.processEvents()
    def summary(direction):
        values = {"parse_ms": parse, "paint_ms": paint, "ready_ms": ready,
                  "complete_ms": complete, "gap_ms": gap}
        return {"bytes": len(inputs[direction]),
                **{k: _samples(v[direction::2] if navigating else v) for k, v in values.items()}}

    # 首轮单列。起始目录的第一轮是冷进入，反向稳态只取已选过目标目录的轮次。
    if navigating:
        return {"from_rows": from_rows, "forward": summary(1), "reverse": summary(0)}
    return summary(0)


def directory_filter(app, rows, rounds) -> dict[str, object]:
    """计到文件命令可用，逐轮核对隐藏选区、视口首行和清空后的滚动范围。"""
    import random

    from PySide6.QtCore import QItemSelectionModel

    from gui.features.file_explorer import FileExplorerPage
    from gui.workers.file_explorer import ADBWorker, DirectoryListWorker, TransferWorker
    from services.file_explorer import DirectoryListing, FileEntry

    order = list(range(rows))
    random.Random(20261229).shuffle(order)
    snapshot = DirectoryListing(tuple(
        FileEntry(f"第{i:05}.txt", "TXT", "1 KB", "2026-10-15 12:00:00", i, False)
        for i in order
    ), {})
    queries = {"filter": "第00001.txt", "switch": "第00002.txt", "clear": ""}
    times = {key: [] for key in queries}
    gaps = {key: [] for key in queries}
    with ExitStack() as stack:
        for worker in (ADBWorker, DirectoryListWorker, TransferWorker):
            stack.enter_context(patch.object(worker, "start", _no_device))
        page = FileExplorerPage(device_ip="synthetic")
        page._loaded_once = True
        table = page.table
        try:
            page.resize(1080, 640)
            page.show()
            app.processEvents()
            table.horizontalHeader().setSortIndicator(-1, Qt.SortOrder.AscendingOrder)
            page._on_ls_result(snapshot, False)
            if not page._can_use_directory_snapshot():
                _wait_ready(perf_counter(), page._can_use_directory_snapshot)
            target = next(i for i in range(1, rows + 1) if page._file_name_at(i) == "第00001.txt")
            flags = QItemSelectionModel.SelectionFlag
            table.setCurrentCell(target, page.NAME_COL, flags.ClearAndSelect | flags.Rows)
            app.processEvents()
            header = table.verticalHeader()
            bar = table.verticalScrollBar()
            maximum = bar.maximum()
            for _ in range(rounds + 1):
                for key, text in queries.items():
                    table.scrollToTop()
                    app.processEvents()
                    start = perf_counter()
                    page.search_field.setText(text)
                    if not page._can_use_directory_snapshot():
                        assert not page.delete_action.isEnabled()
                        assert not page.pull_action.isEnabled()
                        gap = _wait_ready(start, page._can_use_directory_snapshot)
                    else:
                        gap = 1000 * (perf_counter() - start)
                    times[key].append(1000 * (perf_counter() - start))
                    gaps[key].append(gap)
                    app.processEvents()
                    assert header.updatesEnabled() and not table.isRowHidden(0)
                    assert header.hiddenSectionCount() == (rows - 1 if text else 0)
                    assert table.currentRow() == target and page._file_name_at(0) == ".."
                    assert {i.row() for i in table.selectionModel().selectedIndexes()} == {target}
                    assert table.isRowHidden(target) == (key == "switch")
                    assert bar.maximum() == (0 if text else maximum)
                    if text:
                        first = table.rowAt(table.rowHeight(0) + 1)
                        assert page._file_name_at(first) == text
        finally:
            page.request_dispose("benchmark")
            page.close()
            app.processEvents()
    return {k: {"ready_ms": _samples(times[k]), "gap_ms": _samples(gaps[k])} for k in queries}


def directory_order(app, rows, rounds, kind) -> dict[str, object]:
    """在同一目录快照上交替升降序，包含文件选择恢复和操作重新开放的时间。"""
    import random
    from datetime import datetime, timedelta

    from PySide6.QtCore import QItemSelectionModel

    from gui.features.file_explorer import FileExplorerPage
    from gui.features.file_explorer.list import FileExplorerItemDelegate
    from gui.workers.file_explorer import ADBWorker, TransferWorker
    from services.file_explorer import DirectoryListing, DirectoryRows, FileEntry, modified_sort_key

    indices = list(range(rows))
    random.Random(20261229).shuffle(indices)
    base = datetime(2026, 10, 1, 10, 15)
    special = ("2026-02-29 01:02:03", "Jan 01 10:05", "unknown", "2026-10-15 6:02",
               "2026-02-28 01:02:03")

    def stamp(i):
        if kind == "mixed" and i % 10 == 0:
            return special[i // 10 % len(special)]
        return (base + timedelta(seconds=i % 60 if kind == "repeated" else i)).isoformat(" ")

    suffixes = ("jpg", "png", "mp4", "xml", "中文", "apk", "txt", "7z")

    def row(i, value):
        suffix = suffixes[value % len(suffixes)] if kind == "type" else "txt"
        return FileEntry(f"第{i:05}.{suffix}", "Folder" if i % 29 == 0 else suffix.upper(),
                         "1 KB", stamp(value), value, i % 29 == 0)

    data = tuple(row(i, value) for i, value in enumerate(indices))
    parent = FileEntry("..", "Folder", "-", "-", 0, True)

    def expected(descending):
        if kind == "type":
            # 类型按原始字段比较，上级目录也参与稳定排序。
            result = sorted((parent, *data), key=lambda entry: entry.file_type, reverse=descending)
            return [entry.name for entry in result]

        def key(entry):
            group = int(entry.is_dir) * (1 if descending else -1)
            if kind in ("size", "size-all"):
                return group, entry.size
            category, date, text = modified_sort_key(entry.modified)
            return group, -category if descending else category, date, text

        return ["..", *(entry.name for entry in sorted(data, key=key, reverse=descending))]

    names = {direction: expected(direction) for direction in (False, True)}
    snapshot = DirectoryListing(DirectoryRows.from_entries(data), {})
    ready, gaps = [], []
    with ExitStack() as stack:
        for worker in (ADBWorker, TransferWorker):
            stack.enter_context(patch.object(worker, "start", _no_device))
        page = FileExplorerPage(device_ip="synthetic")
        page._loaded_once = True
        table = page.table
        column = page.SIZE_COL if kind in ("size", "size-all") else page.MODIFIED_COL
        if kind == "type":
            column = page.TYPE_COL
        try:
            page.resize(1080, 640)
            page.show()
            app.processEvents()
            for turn in range(rounds + 1):
                # 每次从相同的乱序输入开始，避免只测已经排好序的反转。
                table.horizontalHeader().setSortIndicator(-1, Qt.SortOrder.AscendingOrder)
                page._on_ls_result(snapshot, False)
                if not page._can_use_directory_snapshot():
                    _wait_ready(perf_counter(), page._can_use_directory_snapshot)
                chosen = min(9, rows)
                flags = QItemSelectionModel.SelectionFlag
                table.setCurrentCell(chosen, column, flags.ClearAndSelect | flags.Rows)
                if kind == "size-all":
                    table.selectAll()
                table.scrollToTop()
                descending = turn % 2 == 0
                page._sort_col = column
                page._sort_order = (Qt.SortOrder.AscendingOrder if descending
                                    else Qt.SortOrder.DescendingOrder)
                app.processEvents()
                start = perf_counter()
                page._header_clicked(column)
                if not page._can_use_directory_snapshot():
                    gaps.append(_wait_ready(start, page._can_use_directory_snapshot))
                else:
                    gaps.append(1000 * (perf_counter() - start))
                ready.append(1000 * (perf_counter() - start))

                assert [page._file_name_at(i) for i in range(rows + 1)] == names[descending]
                assert page._file_name_at(table.currentRow()) == data[chosen - 1].name
                if kind == "size-all":
                    span, = table.selectionModel().selection().toList()
                    assert (span.top(), span.bottom()) == (0, rows)
                    assert (span.left(), span.right()) == (0, table.columnCount() - 1)
                    delegate = table.itemDelegate()
                    assert isinstance(delegate, FileExplorerItemDelegate)
                    assert delegate.selectedRows == set(range(rows + 1))
                else:
                    assert {i.row() for i in table.selectedIndexes()} == {table.currentRow()}
        finally:
            page.request_dispose("benchmark")
            page.close()
            app.processEvents()
    return {"order": kind, "ready_ms": _samples(ready), "gap_ms": _samples(gaps)}


def ios_filter(app, rows, rounds, every) -> dict[str, object]:
    """交替按回车切换两个进程。计时覆盖首片提交和最后一片，不把正文中的名字当作命中。"""
    from PySide6.QtTest import QTest

    from gui.features.logcat import LiveLogcatPage
    from gui.features.logcat.ios_worker import IOSAppQueryWorker, IOSLogWorker

    names = ("Target App", "MusicPlayer")
    hits = {name: [] for name in names}
    first, ready, gap = [], [], []
    with patch.object(IOSLogWorker, "start", _no_device), patch.object(
        IOSAppQueryWorker, "start", _no_device,
    ):
        page = LiveLogcatPage(device_ip="ios:test", ios_udid="a" * 40)
        try:
            page.resize(1080, 640)
            page.set_workspace_embedded(True)
            page.show()
            page.activate()
            page.set_logcat_max_lines(rows)
            field, stream = page.pkg_input, page._stream_controller
            stream._apply_ios_process_filter("no matches")
            for i in range(rows):
                sender = names[i % every] if i % every < 2 else "Other"
                line = (f"Dec 07 10:00:{i % 60:02d}.523 {sender}(lib)[{30 + i % every}]"
                        f" <Notice>: 日志 line {i} Target App")
                if sender in hits:
                    hits[sender].append(line)
                page._on_line(line, "I", 30 + i % every)
            assert len(page.entries) == rows and not page.worker
            field.setFocus()
            app.processEvents()
            for turn in range(rounds + 1):
                name = names[turn % 2]
                field.setText(name)
                start = perf_counter()
                QTest.keyClick(field, Qt.Key.Key_Return)
                first.append(1000 * (perf_counter() - start))
                assert page._rendered_count
                assert page.output.document().firstBlock().text() == hits[name][0]
                gap.append(_wait_ready(start, lambda: not page._pending_count))
                ready.append(1000 * (perf_counter() - start))
                assert tuple(hits[name]) == stream.visible_lines()
                assert page.output.document().blockCount() == len(hits[name])
        finally:
            page.close()
            app.processEvents()
    return {"matches": len(hits[names[0]]), "first_batch_ms": _samples(first),
            "ready_ms": _samples(ready), "gap_ms": _samples(gap)}


def log_filter(app, rows, rounds, pattern, reverse) -> dict[str, object]:
    """切换实际等级控件，分别统计同步文档写入和就绪时间，计时外按记录身份校验。"""
    from PySide6.QtWidgets import QPlainTextEdit

    from gui.features.logcat import LiveLogcatPage

    page = LiveLogcatPage(device_ip="synthetic")
    stream, output = page._stream_controller, page.output
    results = {"filter": [], "restore": []}
    elapsed = []
    append = output.appendPlainText

    def timed_append(text):
        before = perf_counter()
        append(text)
        elapsed.append(1000 * (perf_counter() - before))

    def ready():
        return not (
            page.search.indexing or page._pending_count or page._line_flush_timer.isActive()
        )

    try:
        page.resize(1080, 640)
        page.set_workspace_embedded(True)
        page.set_logcat_max_lines(50000)
        page.show()
        page.activate()
        if pattern == "wrap":
            output.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        app.processEvents()
        matches = {9, rows // 2 + 1, rows - 11, rows - 1}
        keep = []
        batch = []
        for i in range(rows):
            skip = (pattern in ("mixed", "wrap") and i % 8 == 0) or (
                pattern == "last" and i == rows - 1
            )
            level = "I" if skip else "W"
            token = " Render ping render" if i in matches else ""
            text = (f"12-30 09:10:11.123 444 5432 {level} Life: 调试消息 Device.current{token} "
                    f"{i:05d} battery state ok").ljust(230, ".")
            batch.append((text, level, 444))
            if not skip:
                keep.append(i)
            if len(batch) == 100 or i == rows - 1:
                stream._append_lines(batch)
                batch = []
        _wait_ready(perf_counter(), ready)
        page.keyword_input.setText("render")
        _wait_ready(perf_counter(), ready)
        ids = [page.entries.visible_id(i) for i in range(rows)]
        combo = page.level_combo
        warning = combo.findData("W")
        assert warning > 0
        if reverse:
            combo.setCurrentIndex(warning)
            _wait_ready(perf_counter(), ready)
        with patch.object(output, "appendPlainText", timed_append), \
                patch.object(output, "clear", wraps=output.clear) as clear, \
                patch.object(page.search, "reindex", wraps=page.search.reindex) as index:
            for _ in range(rounds + 1):
                for name in (("restore", "filter") if reverse else ("filter", "restore")):
                    expected = keep if name == "filter" else range(rows)
                    elapsed.clear()
                    clear.reset_mock()
                    index.reset_mock()
                    start = perf_counter()
                    combo.setCurrentIndex(warning if name == "filter" else 0)
                    gap = _wait_ready(start, ready)
                    app.processEvents()
                    duration = 1000 * (perf_counter() - start)
                    assert page._rendered_count == output.blockCount() == len(expected)
                    assert all(page.entries.visible_id(j) == ids[i] for j, i in enumerate(expected))
                    assert page.search.total == 2 * len(matches.intersection(expected))
                    if pattern == "same":
                        assert not (elapsed or clear.called or index.called)
                    results[name].append((duration, sum(elapsed), gap))
        return {"pattern": pattern, "reverse": reverse, **{
            name: {k: _samples(list(v)) for k, v in zip(
                ("ready_ms", "append_ms", "gap_ms"), zip(*samples), strict=True,
            )} for name, samples in results.items()
        }}
    finally:
        page.close()
        app.processEvents()


def android_intake(app, rows, rounds, keyword_case=None) -> dict[str, object]:
    """分开计时头部解析及隐藏页面接收。跨线程及背压另由定速回放测量。"""
    from gui.features.logcat import LiveLogcatPage
    from gui.features.logcat.worker import LogcatBatch, LogcatWorker

    page = LiveLogcatPage(device_ip="synthetic")
    page.set_logcat_max_lines(rows)
    page.deactivate()
    worker = LogcatWorker("synthetic")
    stream = page._stream_controller
    if keyword_case:
        page.keyword_input.setText("render")
    lines = _android_lines(rows * 3 if keyword_case else rows, keyword_case)
    parsed, received, cpu, longest = [], [], [], []
    # 旧版逐行处理，同样预先准备好已解码、已去换行符的记录。
    queued = [(0, line) for line in lines]
    groups = [queued[i:i + worker.BATCH_SIZE] for i in range(0, len(queued), worker.BATCH_SIZE)]
    try:
        page.worker = worker
        for _ in range(rounds + 1):
            stream._clear()
            start = perf_counter()
            if hasattr(worker, "_filtered_batch"):
                batches = [worker._filtered_batch(group) for group in groups]
            else:
                batches = [LogcatBatch(tuple(
                    entry for g, s in group if (entry := worker._filtered_line(s, g)) is not None
                )) for group in groups]
            parsed.append(1000 * (perf_counter() - start))
            assert batches[0].lines[0] == (lines[0], "I", 201)
            assert batches[-1].lines[-1] == (lines[-1], "I", 201)
            cpu_start = process_time()
            start = previous = perf_counter()
            maximum = 0.0
            for batch in batches:
                stream._on_lines(worker, batch)
                now = perf_counter()
                maximum = max(maximum, now - previous)
                previous = now
            received.append(1000 * (previous - start))
            cpu.append(1000 * (process_time() - cpu_start))
            longest.append(1000 * maximum)
            retained = lines[-rows:]
            assert len(page.entries) == rows == page._pending_count
            assert [r[1][0] for r in page.entries.records(0, rows)] == retained
            assert [page.entries.visible_id(i) for i in range(rows)] == [
                r[0] for r in page.entries.records(0, rows)
            ]
            _check_keyword(page, retained, keyword_case)
    finally:
        page.worker = None
        page.close()
        app.processEvents()
    return {"parsed_ms": _samples(parsed), "received_ms": _samples(received),
            "cpu_ms": _samples(cpu), "max_batch_ms": _samples(longest), "input_rows": len(lines)}


def _android_lines(rows, keyword_case):
    if keyword_case:
        pad = "x" * (80 if keyword_case in ("ascii", "short") else 1024)
        lines = []
        for i in range(rows):
            hit = i % 10 == 0
            tag = "Render: render" if hit else "Other:"
            body = "plain" if keyword_case == "ascii" else "日志"
            if keyword_case == "fold" or (hit and keyword_case == "mixed"):
                body = "Straße"
            lines.append(f"12-29 05:07:13.002  201  202 I {tag} {body} {i:05d} {pad}")
        return lines
    return [f"12-29 05:07:13.002  201  202 I Render: 合成日志 {i:05d} " + "x" * 80
            for i in range(rows)]


def _check_keyword(page, retained, keyword_case):
    expected = tuple(line for line in retained if not keyword_case or "Render:" in line)
    assert page._stream_controller.visible_lines() == expected
    if keyword_case:
        assert not page.search.indexing and page.search.total == 2 * len(expected)
        assert page.search.current == int(bool(expected))


def android_replay(
    app, rows, rounds, rate, *, render=False, keyword_case=None,
) -> dict[str, object]:
    return _replay(app, _android_lines(rows, keyword_case), rounds, rate,
                   render=render, keyword_case=keyword_case)


def ios_replay(app, rows, rounds, rate, *, sample="short", render=False) -> dict[str, object]:
    """生成交错进程、续行和待脱敏文本，按合成源逐行核对内容、等级、PID 与进程。"""
    target = "e" * 40 if sample.endswith("-legacy") else "01234567-abcdef1234567890"
    payload = "行" * 960 if sample.startswith("long") else "短行"
    raw, expected = [], []
    for i in range(rows):
        continuation = i % 10 == 9
        source = i - 1 if continuation else i
        sender = "测试 App" if source % 2 else "Other"
        pid = 301 + source % 2
        prefix = f"Dec 08 12:13:00.125 {sender}(Image)[{pid}] <Notice>: "
        if continuation:
            line = f"  at frame {i}"
            visible = prefix + line
        else:
            visible = line = f"{prefix}显示 render 数据 {payload}{i}"
            if i % 200 == 8:
                line += target
                visible += "[UDID]"
        raw.append(line)
        expected.append(((visible, "I", pid), sender))
    result = _replay(app, raw, rounds, rate, render=render, ios_udid=target, expected=expected)
    return {"ios_sample": sample, **result}


def _replay(app, raw, rounds, rate, *, render, keyword_case=None, ios_udid=None, expected=None):
    """经真实读取线程、协调线程、Qt 信号与回执逐轮核账，可选等待首屏绘制和全部行就绪。"""
    from gui.features.logcat import LiveLogcatPage
    from gui.features.logcat.ios_worker import IOSLogWorker
    from gui.features.logcat.worker import LogcatWorker

    rows = len(raw)

    class Replay:
        def __init__(self):
            self.position = 0
            self.start = None
            self.closed = False
            self.stdout = self
            self.last_read = None

        def readline(self):
            if self.position >= rows:
                return ""
            if self.start is None:
                self.start = perf_counter()
            if rate and self.position and (ios_udid or not self.position % 20):
                delay = self.start + self.position / rate - perf_counter()
                if delay > 0:
                    sleep(delay)
            line = raw[self.position]
            self.position += 1
            if self.position == rows:
                self.last_read = perf_counter()
            return line + "\r\n"

        def close(self):
            self.closed = True

        def poll(self):
            return 0 if self.position == rows else None

    class Receiver(QObject):
        first = 0.
        paint = 0.
        dropped = 0
        ended = False
        batches = 0
        acknowledged = 0
        peak_pending = 0

        def acknowledge(self):
            acknowledge_batch()
            self.acknowledged += 1

        def eventFilter(self, obj, event):
            if (not self.paint and event.type() == QEvent.Type.Paint
                    and page._rendered_count):
                self.paint = perf_counter()
            return False

        @Slot(object)
        def receive(self, batch):
            if not self.first:
                self.first = perf_counter()
            self.batches += 1
            self.dropped += batch.dropped_before
            page._on_lines(worker, batch)
            self.peak_pending = max(self.peak_pending, page._pending_count)

        @Slot(int)
        def drop(self, count):
            self.dropped += count

        @Slot(object)
        def terminate(self, result):
            page._on_worker_terminated(worker, result)
            self.ended = True

    def settled():
        if not receiver.ended or not worker.isFinished():
            return False
        return not render or (receiver.paint and not page._pending_count)

    page = LiveLogcatPage(device_ip="ios:test" if ios_udid else "synthetic", ios_udid=ios_udid)
    page.set_logcat_max_lines(rows)
    if render:
        page.resize(1080, 640)
        page.set_workspace_embedded(True)
        page.activate()
        app.processEvents()
    else:
        page.deactivate()
    if keyword_case:
        page.keyword_input.setText("render")
    first, paint, elapsed, gap, dropped, cpu = [], [], [], [], [], []
    drain, pending, batches, rendered = [], [], 0, 0
    try:
        for _ in range(rounds + 1):
            page._stream_controller._clear()
            pipe = Replay()
            worker = IOSLogWorker(ios_udid) if ios_udid else LogcatWorker("synthetic")
            acknowledge_batch = worker.acknowledge_batch
            receiver = Receiver()
            page.worker = worker
            page._capture_terminated = False
            if render:
                page.output.viewport().installEventFilter(receiver)
            worker.lines_ready.connect(receiver.receive)
            worker.dropped_ready.connect(receiver.drop)
            worker.terminated.connect(receiver.terminate)
            with patch.object(worker._process_runner, "start", lambda *a, **kw: pipe), \
                 patch.object(worker, "_capture_command", lambda: ["synthetic"]), \
                 patch.object(worker, "acknowledge_batch", receiver.acknowledge), \
                 patch.object(worker, "_refresh_filter_pids", _no_device):
                cpu_start = process_time()
                start = perf_counter()
                worker.start()
                gap.append(_wait_ready(start, settled))
                end = perf_counter()
                elapsed.append(1000 * (end - start))
                cpu.append(1000 * (process_time() - cpu_start))
                assert worker.wait(1000) and pipe.closed and not worker._inflight_batches
            assert pipe.position == rows and receiver.first and pipe.last_read is not None
            assert receiver.batches == receiver.acknowledged
            batches += receiver.acknowledged
            pending.append(receiver.peak_pending)
            # 主动暂停的页面保留待绘队列。此时只计到采集结束，不能视为前台绘制已完成。
            drain.append(1000 * (end - pipe.last_read))
            rendered += page._rendered_count
            assert len(page.entries) + receiver.dropped == rows
            # 被丢弃的区间不一定在队尾，验证幸存记录仍按完整原文顺序到达。
            records = page.entries.records(0, rows)
            received = tuple(entry[0] for _, entry, _ in records)
            if expected is not None:
                source = iter(expected)
                cache = ((entry, sender) for _, entry, sender in records)
                assert all(item in source for item in cache)
            else:
                source = iter(raw)
                assert all(line in source for line in received)
            _check_keyword(page, received, keyword_case)
            if render:
                page.output.viewport().removeEventFilter(receiver)
                paint.append(1000 * (receiver.paint - start))
                # 按块核对完整原文，避免为长行压力测试再创建两份整页文本，抬高进程峰值。
                # 就绪计时结束后逐屏滚过原生控件，未物化的屏外块也必须还原成原文。
                document = page.output.document()
                assert document.blockCount() == max(1, len(received))
                bar = page.output.verticalScrollBar()
                for number, line in enumerate(received):
                    if page.output.windowed is not None and number % 16 == 0:
                        bar.setValue(number)
                        page.output.ensure_rows()
                    block = document.findBlockByNumber(number)
                    assert block.isValid() and block.text() == line, number
                assert not document.findBlockByNumber(len(received)).isValid()
            dropped.append(receiver.dropped)
            first.append(1000 * (receiver.first - start))
            page.worker = None
    finally:
        if page.worker is not None and page.worker.isRunning():
            page.worker.request_stop()
            page.worker.wait(2000)
        page.worker = None
        page.close()
        app.processEvents()
    submitted = rows * (rounds + 1)
    return {"rate": rate, "render": render, **({"paint_ms": _samples(paint)} if render else {}),
            "first_batch_ms": _samples(first), "ready_ms": _samples(elapsed),
            "gap_ms": _samples(gap), "cpu_ms": _samples(cpu), "submitted": submitted,
            "after_last_read_ms": _samples(drain), "pending_peak": max(pending),
            "acknowledged_batches": batches, "rendered": rendered,
            "received": submitted - sum(dropped), "dropped": sum(dropped),
            "first_dropped": dropped[0], "max_dropped": max(dropped)}
