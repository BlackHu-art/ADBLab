//! 日志按原字符折叠计数，任务正文按字面正则查找。两者只共享坐标和前缀匹配。
mod body;
use crate::text::{folded, literal};
pub use body::{Body, Line};
use std::collections::VecDeque;

/// 只对 ASCII 及明确没有大小写变化的文字区间走快速路径。
/// 例如德语 ß、连字、希腊词尾等必须沿用 Python 3.11 的 casefold 及原字符计数。
fn ascii_fold_suffices(c: char) -> bool {
    // 全角标点和数字不变。排除两段全角拉丁字母，由固定映射表处理其大小写。
    matches!(c as u32, 0..=0x7f | 0x2000..=0x206f | 0x2190..=0x21ff | 0x3000..=0x9fff
        | 0xac00..=0xd7a3 | 0xff01..=0xff20 | 0xff3b..=0xff40 | 0xff5b..=0xff65
        | 0x1f300..=0x1faff)
}

fn stable_with_units(c: char) -> bool {
    ascii_fold_suffices(c) || matches!(c, '°' | '±' | '×' | '÷' | '℃' | '℉')
}

fn status_symbol(c: char) -> bool {
    matches!(
        c,
        '⏱' | '⚠' | '✅' | '❌' | '\u{fe0f}' | '\u{fffd}' | '\u{2500}'..='\u{257f}'
    )
}

/// 普通中英文和单位先沿用短判断。若遇到状态标记，只对剩余部分启用扩展字符集。
fn supports_ascii_fold(text: &str) -> bool {
    let Some((c, tail)) = first_unsupported(text, stable_with_units) else {
        return true;
    };
    status_symbol(c)
        && first_unsupported(tail, |c| stable_with_units(c) || status_symbol(c)).is_none()
}

/// 设备日志多为时间戳和包名夹杂少量非 ASCII 文字。只跨过确认全为 ASCII 的完整块，
/// 其余按字符解码。密集非 ASCII 文本直接检查余文，避免每个字符都重新探测块边界。
fn first_unsupported(mut text: &str, allowed: impl Fn(char) -> bool) -> Option<(char, &str)> {
    const WIDTH: usize = 16;
    let mut previous_mixed = false;
    while text.len() >= WIDTH {
        let bytes = text
            .as_bytes()
            .chunks_exact(WIDTH)
            .take_while(|chunk| chunk.is_ascii())
            .count()
            * WIDTH;
        if bytes == 0 && previous_mixed {
            break;
        }
        previous_mixed = bytes == 0;
        text = &text[bytes..];
        let mut chars = text.chars();
        if !chars.by_ref().take(WIDTH).all(&allowed) {
            // 仅回看当前最多 16 个字符，进入统一的尾段处理以确定未识别字符及后文。
            break;
        }
        text = chars.as_str();
    }
    let mut tail = text.chars();
    let c = tail.find(|&c| !allowed(c))?;
    Some((c, tail.as_str()))
}

/// 流式前缀匹配只保留查找词大小的状态。反复出现的长前缀和分块边界都不会触发回扫。
#[derive(Default)]
struct Pattern {
    key: Vec<u32>,
    prefix: Vec<usize>,
}

impl Pattern {
    fn new(key: Vec<u32>) -> Self {
        let mut prefix = vec![0; key.len()];
        let mut n = 0;
        for i in 1..key.len() {
            while n > 0 && key[n] != key[i] {
                n = prefix[n - 1];
            }
            n += usize::from(key[n] == key[i]);
            prefix[i] = n;
        }
        Self { key, prefix }
    }

    fn hit(&self, n: &mut usize, c: u32) -> bool {
        while *n > 0 && self.key[*n] != c {
            *n = self.prefix[*n - 1];
        }
        *n += usize::from(self.key[*n] == c);
        *n == self.key.len()
    }
}

fn uncased(n: u32) -> bool {
    matches!(n, 0x3000..=0x9fff | 0xac00..=0xd7a3 | 0x1f300..=0x1faff)
}

/// 任务中心沿用 re.IGNORECASE 的单码点等价类，和日志不同，ß 不能匹配 SS。
pub struct Literal {
    pattern: Pattern,
    ascii: Option<String>,
    wide_anchor: Option<u8>,
}

impl Literal {
    pub fn new(query: &Body<'_>) -> Option<Self> {
        if query.bytes() == 0 {
            return None;
        }
        let key: Vec<_> = query.points().map(literal).collect();
        let ascii = key
            .iter()
            .all(|&n| n < 128)
            .then(|| key.iter().map(|&n| n as u8 as char).collect());
        // 只有等价类仅含自身的词才能直接按原码点比较。整块缺少锚点字节时仍检查接缝。
        let wide_anchor = (key.len() <= 257 && key.iter().all(|&c| uncased(c)))
            .then(|| key.iter().rev().map(|&n| n as u8).find(|&b| b != 0))
            .flatten();
        Some(Self {
            pattern: Pattern::new(key),
            ascii,
            wide_anchor,
        })
    }

    pub fn length(&self) -> usize {
        self.pattern.key.len()
    }

    /// 普通短词用连续块查找。接缝由调用者补齐，返回值仅使用原文码点坐标。
    pub fn find(&self, text: &Body<'_>) -> Option<usize> {
        if let (Some(needle), Body::Utf8(s)) = (&self.ascii, text) {
            if !needle.as_bytes().iter().any(u8::is_ascii_alphabetic) {
                return s.find(needle).map(|byte| s[..byte].chars().count());
            }
            let mut lower = s.to_ascii_lowercase();
            if !s.is_ascii() {
                // Python 3.11 只有这四个非 ASCII 字符会映射到 ASCII 等价类。
                // 替换后每个原字符仍占一个码点，所以从替换串计算字符数而非套用字节偏移。
                for (from, to) in [("İ", "i"), ("ı", "i"), ("ſ", "s"), ("K", "k")] {
                    if needle.contains(to) && lower.as_bytes().contains(&from.as_bytes()[0]) {
                        lower = lower.replace(from, to);
                    }
                }
            }
            return lower.find(needle).map(|byte| lower[..byte].chars().count());
        }
        self.feed(text, &mut 0).map(|end| end - self.length())
    }

    pub fn wide(&self, chars: usize) -> bool {
        self.wide_anchor.is_some() && chars >= 1024
    }

    /// 中文等无大小写短词直接比较定长码点，省去逐字 UTF-8 解码。
    /// 块内缺少该词必含的字节，只可能命中上个块的尾部或为下个块留下前缀。
    pub fn scan_wide(&self, raw: &[u8], matched: &mut usize) -> Option<usize> {
        let overlap = (self.length() - 1) * 4;
        let Some(anchor) = self.wide_anchor else {
            return self.scan_words(raw, matched);
        };
        if raw.len() <= 2 * overlap || raw.contains(&anchor) {
            return self.scan_words(raw, matched);
        }
        if *matched > 0 {
            if let Some(end) = self.scan_words(&raw[..overlap], matched) {
                return Some(end);
            }
        }
        *matched = 0;
        self.scan_words(&raw[raw.len() - overlap..], matched);
        None
    }

    fn scan_words(&self, raw: &[u8], matched: &mut usize) -> Option<usize> {
        if *matched >= self.length() {
            *matched = 0;
        }
        raw.chunks_exact(4)
            .position(|b| {
                let n = u32::from_le_bytes([b[0], b[1], b[2], b[3]]);
                self.pattern.hit(
                    matched,
                    if self.wide_anchor.is_some() {
                        n
                    } else {
                        literal(n)
                    },
                )
            })
            .map(|n| n + 1)
    }

    /// 普通块使用批量查找，仅接缝两侧至多一个词长的原字符需要携带匹配状态。
    /// 超长词、原始代理码或较短的块直接使用线性前缀匹配，避免大词反复复制尾段。
    pub fn scan(&self, block: &Body<'_>, chars: usize, matched: &mut usize) -> Option<usize> {
        let overlap = self.length() - 1;
        let Body::Utf8(text) = block else {
            return self.feed(block, matched);
        };
        if self.ascii.is_none() || overlap > 256 || chars <= overlap * 2 {
            return self.feed(block, matched);
        }
        if *matched > 0 && *matched < self.length() {
            if let Some(end) = text
                .chars()
                .take(overlap)
                .position(|c| self.pattern.hit(matched, literal(c as u32)))
            {
                *matched = 0;
                return Some(end + 1);
            }
        }
        *matched = 0;
        if let Some(pos) = self.find(block) {
            return Some(pos + self.length());
        }
        if overlap > 0 {
            if let Some((at, _)) = text.char_indices().rev().nth(overlap - 1) {
                self.feed(&Body::from(&text[at..]), matched);
            }
        }
        None
    }

    /// 超长词直接携带前缀长度进入下一块，返回当前块内命中的结束位置。
    pub fn feed(&self, text: &Body<'_>, matched: &mut usize) -> Option<usize> {
        if *matched >= self.length() {
            *matched = 0;
        }
        text.points()
            .position(|c| self.pattern.hit(matched, literal(c)))
            .map(|n| n + 1)
    }
}

pub type Run = (usize, usize, bool);

#[derive(Default)]
pub struct Query {
    pattern: Pattern,
    simple: Option<String>,
}

impl Query {
    pub fn new(query: &Body<'_>) -> Self {
        let key: Vec<_> = query.points().flat_map(folded).collect();
        let simple = key
            .iter()
            .copied()
            .map(char::from_u32)
            .collect::<Option<String>>();
        Self {
            pattern: Pattern::new(key),
            simple,
        }
    }

    pub fn empty(&self) -> bool {
        self.pattern.key.is_empty()
    }

    pub fn same(&self, other: &Self) -> bool {
        self.pattern.key == other.pattern.key
    }

    pub fn refines(&self, old: &Self) -> bool {
        let mut n = 0;
        !old.empty() && self.pattern.key.iter().any(|&c| old.pattern.hit(&mut n, c))
    }

    /// 先使用共享的字符表判定简单行。缓冲由批次复用，不在记录旁另存折叠后的正文。
    pub fn count(&self, line: &Body<'_>, buffer: &mut String) -> usize {
        if self.empty() {
            return 0;
        }
        if let (Some(needle), Body::Utf8(text)) = (&self.simple, line) {
            if !supports_ascii_fold(text) {
                return self.visit::<false>(line, |_, _, _| true);
            }
            if let [key] = needle.as_bytes() {
                return text
                    .bytes()
                    .filter(|b| b.to_ascii_lowercase() == *key)
                    .count();
            }
            if !needle.bytes().any(|b| b.is_ascii_alphabetic()) {
                return text.matches(needle.as_str()).count();
            }
            buffer.clear();
            buffer.push_str(text);
            buffer.make_ascii_lowercase();
            return buffer.matches(needle.as_str()).count();
        }
        self.visit::<false>(line, |_, _, _| true)
    }

    /// 匹配完成后跨过整个原字符。即使 ß 折叠成 ss，搜索 s 时同一字符也只计一次。
    /// 只在视口需要坐标时保存最近一个词的起点，不生成全行的字符映射表。
    fn visit<const POSITIONS: bool>(
        &self,
        line: &Body<'_>,
        mut on_hit: impl FnMut(usize, usize, usize) -> bool,
    ) -> usize {
        if self.empty() {
            return 0;
        }
        let mut starts = VecDeque::new();
        let mut n = 0;
        let mut count = 0;
        let mut offset = 0;
        for c in line.points() {
            let end = offset + body::width(c);
            for value in folded(c) {
                if POSITIONS {
                    if starts.len() == self.pattern.key.len() {
                        starts.pop_front();
                    }
                    starts.push_back(offset);
                }
                if self.pattern.hit(&mut n, value) {
                    if POSITIONS && !on_hit(count, starts[0], end) {
                        return count + 1;
                    }
                    count += 1;
                    n = 0;
                    break;
                }
            }
            offset = end;
        }
        count
    }

    pub fn span(&self, line: &Body<'_>, index: usize) -> Option<(usize, usize)> {
        let mut result = None;
        self.visit::<true>(line, |i, start, end| {
            if i != index {
                return true;
            }
            result = Some((start, end));
            false
        });
        result
    }

    /// 按原始序号标记当前项。相邻普通选区合并，越过右侧可见范围后停止。
    pub fn runs(
        &self,
        line: &Body<'_>,
        active: Option<usize>,
        left: usize,
        right: usize,
    ) -> Vec<Run> {
        let mut ranges: Vec<Run> = Vec::new();
        self.visit::<true>(line, |i, start, end| {
            if start > right {
                return false;
            }
            if end > left {
                let current = Some(i) == active;
                match ranges.last_mut() {
                    Some((_, last, false)) if !current && *last == start => *last = end,
                    _ => ranges.push((start, end, current)),
                }
            }
            true
        });
        ranges
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn find(text: &str, query: &str) -> Option<usize> {
        Literal::new(&query.into())?.find(&text.into())
    }

    fn counts(rows: &[&str], query: &str) -> Vec<usize> {
        let needle = Query::new(&query.into());
        let mut buffer = String::new();
        rows.iter()
            .map(|&s| needle.count(&s.into(), &mut buffer))
            .collect()
    }

    #[test]
    fn ascii_runs_never_split_utf8_or_skip_ambiguous_letters() {
        for prefix in 0..65 {
            for suffix in [0, 1, 15, 16, 32, 127] {
                let row = format!(
                    "{}温度🔋=31°C ±℃ × ℉÷{}hit",
                    "1".repeat(prefix),
                    "a".repeat(suffix)
                );
                let start = row.chars().count() - 3;
                assert_eq!(find(&row, "HiT"), Some(start));
                assert_eq!(counts(&[&row], "hit"), [1]);
                for symbol in ["İ", "ß", "K", "Ａ", "ſ", "ﬃ", "µ"] {
                    let mixed = format!("{}{}{}", "a".repeat(prefix), symbol, row);
                    assert_eq!(find(&mixed, "hit"), Some(prefix + 1 + start));
                    assert_eq!(counts(&[&mixed], "hit"), [1]);
                }
            }
        }
        let tail = format!("中文温度℃{}", "a".repeat(131_000));
        assert_eq!(find(&tail, "x"), None);
        assert_eq!(find(&format!("{tail}K"), "k"), Some(tail.chars().count()));
        assert_eq!(find(&format!("{tail}ß"), "k"), None);
        assert_eq!(
            counts(&[&format!("{tail}K"), &format!("{tail}ß")], "s"),
            [0, 1]
        );
    }

    #[test]
    fn status_marks_preserve_offsets_without_masking_case_expansions() {
        let header = "╔══ 🎯 ✅ ❌ ⏱️ ⚠️ \u{fffd} ══╗";
        let pos = header.chars().count();
        assert_eq!(find(&format!("{header}End"), "end"), Some(pos));
        assert_eq!(counts(&[header], "⚠️"), [1]);
        let short_tail = format!("⚠{}K", "a".repeat(16));
        assert_eq!(find(&short_tail, "k"), Some(17));
        assert_eq!(counts(&[&short_tail], "k"), [1]);
        for symbol in ['ß', 'İ', 'K', 'ſ', 'ﬃ', 'Ａ'] {
            let text = format!("{header}{symbol}end");
            assert_eq!(find(&text, "end"), Some(pos + 1));
            assert_eq!(counts(&[&text], "end"), [1]);
        }
    }

    #[test]
    fn literal_offsets_count_original_characters_including_special_letters() {
        assert_eq!(find("电量🔋\0aBc", "ABc"), Some(4));
        assert_eq!(find("a-b", "a.b"), None);
        assert_eq!(find("ABC", ""), None);
        assert_eq!(find("K 再查 K", "k"), Some(0));
        assert_eq!(find("字", "字"), Some(0));
        assert_eq!(find(&"a".repeat(530_000), "a"), Some(0));
        assert_eq!(find("ß", "ss"), None);
        assert_eq!(find("ıſİKZ", "isIkz"), Some(0));
        assert_eq!(find("πΣς", "Πςσ"), Some(0));
        let term = Literal::new(&"ababc".into()).unwrap();
        let mut n = 0;
        assert_eq!(term.feed(&"ABAB".into(), &mut n), None);
        assert_eq!(term.feed(&"ABC".into(), &mut n), Some(3));
    }

    #[test]
    fn uncased_queries_keep_both_edges_when_the_middle_cannot_match() {
        for c in 0..=0x10ffff {
            if uncased(c) || uncased(literal(c)) {
                assert_eq!(literal(c), c);
            }
        }
        let q = Literal::new(&"信号📱".into()).unwrap();
        let raw = |s: &str| {
            s.chars()
                .flat_map(|c| (c as u32).to_le_bytes())
                .collect::<Vec<_>>()
        };
        let mut n = 0;
        assert!(q.wide(1024));
        assert_eq!(q.scan_wide(&raw("很长的原文信号"), &mut n), None);
        assert_eq!(n, 2);
        assert_eq!(q.scan_wide(&raw("📱其余的文字"), &mut n), Some(1));
        let q = Literal::new(&"信号".into()).unwrap();
        assert_eq!(q.scan_wide(&raw("中中中中中信"), &mut n), None);
        assert_eq!(q.scan_wide(&raw("号中中中中中"), &mut n), Some(1));
        assert_eq!(q.scan_wide(&raw("中中中中信号"), &mut n), Some(6));
    }

    #[test]
    fn literal_and_single_byte_counts_keep_the_same_line_guards() {
        let rows = ["Zz🔋中中中12121", "⚠️ zZ12中", "ßZ中中12", "K12"];
        for (q, expected) in [
            ("z", [2, 2, 1, 0]),
            ("12", [2, 1, 1, 1]),
            ("中中", [1, 0, 1, 0]),
            ("z12", [0, 1, 0, 0]),
        ] {
            assert_eq!(counts(&rows, q), expected);
        }
        assert_eq!(counts(&["Z\0Z"], "\0"), [1]);
        assert_eq!(counts(&rows, ""), [0; 4]);
    }

    #[test]
    fn mixed_folding_and_embedded_nul_keep_row_identity() {
        assert_eq!(
            counts(&["→aa", "aß", "", "a\0A", "🔋a"], "a"),
            [2, 1, 0, 2, 1]
        );
        let row = Body::Points(vec![0xd800, 0x1f50b, 0x00df, 115, 115, 0, 0xdc00]);
        let q = Query::new(&"s".into());
        assert_eq!(q.count(&row, &mut String::new()), 3);
        assert_eq!(q.span(&row, 0), Some((3, 4)));
        assert_eq!(
            q.runs(&row, Some(1), 0, 9),
            [(3, 4, false), (4, 5, true), (5, 6, false)]
        );
        assert_eq!(q.runs(&row, None, 3, 9), [(3, 6, false)]);
        assert_eq!(q.runs(&row, None, 5, 5), [(5, 6, false)]);
        assert_eq!(row.document_len(), 8);
        assert_eq!(Body::from("a\r\n🔋").document_len(), 4);
    }

    #[test]
    fn distinct_original_lines_and_non_overlapping_hits() {
        assert_eq!(counts(&["", "AaA", ""], "aa"), [0, 1, 0]);
        assert_eq!(counts(&["a", "a"], "aa"), [0, 0]);
        assert_eq!(counts(&["AAa", "", "🔋中文 AA"], "aa"), [1, 0, 1]);
        assert_eq!(counts(&["电量：95％，充电（USB）！"], "usb"), [1]);
        assert_eq!(counts(&["ＵＳＢ"], "ｕｓｂ"), [1]);
        assert_eq!(counts(&["aß"], "s"), [1]);
        assert_eq!(counts(&["ﬃ"], "f"), [1]);
        assert_eq!(counts(&["ßs", "sß", "ßß", "ssßs"], "ss"), [1, 1, 2, 2]);
    }
}
