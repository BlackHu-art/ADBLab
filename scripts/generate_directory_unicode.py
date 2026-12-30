"""用项目解释器生成目录、日志和正文查找使用的 Unicode 14.0 表，仅开发期更新，不参与日常启动。"""

import argparse
import sys
import textwrap
import unicodedata
from itertools import groupby
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "native/crates/adblab-core/src/directory/unicode14.rs"


def _table(name, kind, values):
    body = textwrap.fill(
        " ".join(f"{value}," for value in values),
        width=100, initial_indent="    ", subsequent_indent="    ", break_on_hyphens=False,
    )
    return f"#[rustfmt::skip]\npub(super) const {name}: &[{kind}] = &[\n{body}\n];\n"


def _ranges(values):
    for _, group in groupby(enumerate(values), key=lambda pair: pair[1] - pair[0]):
        items = [n for _, n in group]
        yield items[0], items[-1]


def _case_map(name, convert):
    # 行内存起点、终点、步长和偏移，连续大小写对通常每隔两个码点使用相同偏移。
    spans, expansions = [], []
    for n in range(128, sys.maxunicode + 1):
        char = chr(n)
        converted = convert(char)
        if converted == char:
            continue
        if len(converted) > 1:
            value = "".join(f"\\u{{{ord(c):x}}}" for c in converted)
            expansions.append(f'({n}, "{value}")')
            continue
        offset = ord(converted) - n
        if spans and spans[-1][3] == offset:
            start, end, step, _ = spans[-1]
            if n - end == step or (start == end and n - end == 2):
                spans[-1] = (start, n, n - end, offset)
                continue
        spans.append((n, n, 1, offset))
    if name == "LITERAL":
        if expansions:
            raise RuntimeError("正则字面匹配必须保持单个原字符")
        return _table(name, "(u32, u32, u32, i32)", spans)
    return _table(name, "(u32, u32, u32, i32)", spans) + _table(
        name + "_MULTI", "(u32, &str)", expansions,
    )


def generate():
    if sys.version_info[:2] != (3, 11) or unicodedata.unidata_version != "14.0.0":
        raise RuntimeError("请使用项目 Python 3.11 和 Unicode 14.0.0 生成固定字符表")
    # 只在生成期读取与项目解释器同版的正则等价类。字面忽略大小写不会展开 ß。
    from _sre import unicode_tolower
    from re._casefix import _EXTRA_CASES

    def literal(ch):
        lower = unicode_tolower(ord(ch))
        if lower in _EXTRA_CASES:
            lower = min(lower, *_EXTRA_CASES[lower])
        return chr(lower)

    # Python 的条件小写规则跳过 Case_Ignorable 后才判断 Cased。用 Σ 的两个上下文
    # 直接观测两者，避免用 isalpha 等不等价的分类近似，或引入另一套 Unicode 库。
    cased, ignored, zeroes = [], [], []
    for n in range(sys.maxunicode + 1):
        char = chr(n)
        if ("AΣ" + char).lower()[1] == "σ":
            cased.append(n)
        elif ("AΣ" + char + "A").lower()[1] == "σ":
            ignored.append(n)
        if unicodedata.decimal(char, None) == 0:
            zeroes.append(n)
    return "\n".join((
        "//! 由 scripts/generate_directory_unicode.py 生成，"
        "固定 Python 3.11 的字符语义。请勿手改。\n",
        _table("CASED", "(u32, u32)", _ranges(cased)),
        _table("IGNORED", "(u32, u32)", _ranges(ignored)),
        _table("ZEROES", "u32", zeroes),
        _case_map("LOWER", str.lower),
        _case_map("UPPER", str.upper),
        _case_map("FOLD", str.casefold),
        _case_map("LITERAL", literal),
        _table("ALNUM", "(u32, u32)", _ranges(
            n for n in range(128, sys.maxunicode + 1) if chr(n).isalnum()
        )),
    ))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    data = generate()
    if args.check:
        if OUTPUT.read_text(encoding="utf-8") != data:
            raise SystemExit("原生字符表与 Python 3.11 不一致")
        return
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text(data, encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()
