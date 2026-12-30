"""目录只保留一份原始记录，视图不得改变设备命令对应的身份。"""

from __future__ import annotations

import gc
import weakref

import pytest

from services import file_explorer as files


def record(name: str, size=1, mode="-", target="", date="2026-12-15 12:00:01"):
    return f"{name}\0{mode}rwxr-xr-x|{size}|{date}.1 +0800\n\0{target}\0".encode()


def listing(*items):
    return files.parse_directory_listing(files.DIRECTORY_LIST_PREFIX + b"".join(items))


def test_snapshot_survives_reordering_without_changing_original_keys():
    data = listing(record("b", 2), record("a", 12), record("中", 800, "d"),
                   record("链接", 1, "l", " a\nb\n"))
    rows = data.entries
    assert isinstance(rows, files.DirectoryRows)
    assert rows.names() == ["中", "链接", "a", "b"] and rows.folder_count == 1
    assert data.symlink_targets == {"链接": " a\nb"}
    with_parent = rows.with_parent(True)
    assert with_parent.names()[0] == ".." and with_parent.folder_count == 1
    ordered = with_parent.ordered("size", True)
    assert ordered.names() == ["..", "中", "a", "b", "链接"]
    assert ordered.filtered_indices("B") == [0, 3]
    assert ordered.names_at([3, 2]) == ["b", "a"]
    assert ordered.positions({"a", "中", "absent"}) == [1, 2]
    assert ordered.permuted([3, 2, 4, 1, 0]).names() == ["b", "a", "链接", "中", ".."]
    assert with_parent.names() == ["..", "中", "链接", "a", "b"]
    assert ordered[3].size == 2 and ordered[-1].is_symlink
    assert ordered[-2:0:-1] == (rows[3], rows[2], rows[0])
    assert ordered.with_parent(False).names() == ["中", "a", "b", "链接"]
    for order in ([0] * 4, [0, 1, 2, 5], [0, 1, 2], [0, 1, 2, -1]):
        with pytest.raises((ValueError, OverflowError)):
            rows.permuted(order)
        assert rows.names() == ["中", "链接", "a", "b"]
    with pytest.raises(IndexError):
        _ = rows[4]
    with pytest.raises(IndexError):
        rows.names_at([0, 8])
    with pytest.raises(ValueError):
        rows.ordered("invalid", False)


def test_snapshot_case_mapping_and_localized_numbers():
    names = [
        "Ος", "ΟΣ", "AΣ\u0301", "aς\u0301", "AΣ\u0301A", "AΣ\u0301.ß", "İ.σ",
        "İ.ﬃ", "i\u0307.ı", "々.K", " 🔋\t.タ", "全角.ｋ", "\u1c8a", "\u1c89",
        "AΣ\U0001e030A", "ा.ǰ", "AΣ\u0345.", "AΣ\u0345a", ".hidden", "name.",
    ]
    rows = listing(*(record(name, "４٢", date="２０２６-１２-１５ ０１:٠٢:٣٤")
                     for name in names)).entries
    assert isinstance(rows, files.DirectoryRows)
    assert rows.names() == sorted(names, key=str.lower)
    for row in rows:
        assert row.file_type == (row.name.rsplit(".", 1)[1].upper() if "." in row.name else "File")
        assert row.size == 42 and row.size_text == "42.0 B"
        assert row.modified == "２０２６-１２-１５ ０１:٠٢:٣٤"
    for needle in ("Σ", "ΟΣ", "aΣ", "aσ", "K", "SS", "\u1c89"):
        assert rows.filtered_indices(needle) == [
            i for i, name in enumerate(rows.names()) if needle.lower() in name.lower()
        ]


def test_protocol_size_boundary_and_immutable_session_release():
    link = record("link", 1, "l", "\n")
    left = files.DIRECTORY_LIST_LIMIT - len(files.DIRECTORY_LIST_PREFIX) - len(link)
    for extra in (-1, 0, 1):
        raw = files.DIRECTORY_LIST_PREFIX + record("link", 1, "l", "x" * (left + extra) + "\n")
        if extra == 1:
            with pytest.raises(ValueError, match="过大"):
                files.parse_directory_listing(raw)
        else:
            result = files.parse_directory_listing(raw)
            assert len(result.symlink_targets["link"]) == left + extra
            assert result.entries[0].name == "link"
    rows = listing(record("A")).entries
    other = listing(record("B")).entries
    ref = weakref.ref(rows)
    del rows
    gc.collect()
    assert ref() is None and other.names() == ["B"]


def test_small_directory_is_parsed_once_and_native_errors_do_not_trigger_retries(monkeypatch):
    calls = []

    class BrokenSnapshot:
        @staticmethod
        def parse(payload):
            calls.append(payload)
            raise ValueError("目录不完整")

    class Backend:
        directory_snapshot = BrokenSnapshot

    monkeypatch.setattr(files, "native_backend", lambda: Backend())
    item = record("new")
    with pytest.raises(ValueError, match="目录不完整"):
        listing(item)
    assert calls == [files.DIRECTORY_LIST_PREFIX + item]


def test_directory_pages_are_bounded_and_never_guess_missing_link_flags():
    calls = []
    width = files.DirectoryRows.PAGE_SIZE

    class PageSource:
        truncated = False

        @staticmethod
        def count():
            return width * 6

        def rows(self, start, count):
            calls.append((start, count))
            values = [(f"r{i}", "Link", "1.0 B", "-", 1, False, True)
                      for i in range(start, start + count)]
            return [row[:-1] for row in values] if self.truncated else values

    source = PageSource()
    rows = files.DirectoryRows(source)
    for page in (0, 1, 2, 0, 3, 0, 1):
        assert rows[width * page].is_symlink
        assert rows[width * page + 1].name == f"r{width * page + 1}"
    assert calls == [(i * width, width) for i in (0, 1, 2, 3, 1)]
    source.truncated = True
    with pytest.raises(ValueError, match="不完整"):
        _ = rows[width * 5]
    source.truncated = False
    assert rows[width * 5].is_symlink
    assert calls[-2:] == [(width * 5, width)] * 2
