//! 日志按原行计数，正文按字符块查找。折叠规则不确定时交回 Python，Qt 位置由界面换算。

/// 只对 ASCII 及明确没有大小写变化的文字区间走快速路径。
/// 例如德语 ß、连字、希腊词尾等必须沿用当前 Python 的 casefold 及原字符计数。
fn ascii_fold_suffices(c: char) -> bool {
    // 全角标点和数字不变。排除两段全角拉丁字母，由 Python 处理其大小写映射。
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

/// 正文采用正则忽略大小写的字面匹配。仅在安全字符集内返回原文字符起点，未命中返回 -1。
/// 不能假定 UTF-8 字节位置就是原文位置，也不能略过可能匹配 ASCII 的特殊大小写字符。
pub fn result_find(text: &str, query: &str) -> Option<isize> {
    if query.is_empty()
        || query.len() > 256
        || !query.is_ascii()
        || text.len() > (131_072 + 255) * 4
        || !supports_ascii_fold(text)
    {
        return None;
    }
    let folded = text.to_ascii_lowercase();
    let pos = folded.find(&query.to_ascii_lowercase());
    Some(pos.map_or(-1, |byte| text[..byte].chars().count() as isize))
}

/// 输入已通过字符集检查。只有含 ASCII 字母的多字节关键词需要折叠缓冲。
fn log_counter(query: &str) -> impl FnMut(&str) -> usize + '_ {
    let fold = query.bytes().any(|b| b.is_ascii_alphabetic());
    let mut folded = String::new();
    move |line| {
        // 单字节只可能是 ASCII。UTF-8 多字节中的任一字节都不会被误算成命中。
        if let [key] = query.as_bytes() {
            return line
                .bytes()
                .filter(|b| b.to_ascii_lowercase() == *key)
                .count();
        }
        if !fold {
            return line.matches(query).count();
        }
        folded.clear();
        folded.push_str(line);
        folded.make_ascii_lowercase();
        folded.matches(query).count()
    }
}

/// 输入的查找词已经由 Python 折叠。空值代表无法无损转换的字符串或需标准库复核的行。
pub fn counts<T: AsRef<[u8]>>(lines: &[Option<T>], query: &str) -> Vec<Option<usize>> {
    let mut count = log_counter(query);
    lines
        .iter()
        .map(|line| {
            let text = std::str::from_utf8(line.as_ref()?.as_ref()).ok()?;
            (!query.is_empty() && supports_ascii_fold(text)).then(|| count(text))
        })
        .collect()
}

/// 输入以空字符分隔。行数不符说明原文含分隔符，不能使用本次结果。
pub fn prefix(text: &str, query: &str, rows: usize, mut total: usize) -> Option<Vec<usize>> {
    if query.is_empty() {
        return None;
    }
    // 整段 ASCII 只需查验一次。混排时逐行检查，以免一行密集中文拖慢后续的纯 ASCII 行。
    let ascii = text.is_ascii();
    let mut count = log_counter(query);
    let mut result = Vec::with_capacity(rows.min(512));
    for line in text.split('\0') {
        if result.len() == rows || (!ascii && !supports_ascii_fold(line)) {
            return None;
        }
        total = total.checked_add(count(line))?;
        result.push(total);
    }
    (result.len() == rows).then_some(result)
}

#[cfg(test)]
mod tests {
    use super::*;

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
                assert_eq!(result_find(&row, "HiT"), Some(start as isize));
                assert_eq!(super::prefix(&row, "hit", 1, 0), Some(vec![1]));
                for symbol in ["İ", "ß", "K", "Ａ", "ſ", "ﬃ", "µ"] {
                    let bad = format!("{}{}{}", "a".repeat(prefix), symbol, row);
                    assert_eq!(result_find(&bad, "hit"), None);
                    assert_eq!(super::prefix(&bad, "hit", 1, 0), None);
                }
            }
        }
        let tail = format!("中文温度℃{}", "a".repeat(131_000));
        assert_eq!(result_find(&tail, "x"), Some(-1));
        for letter in ["K", "ß"] {
            let line = format!("{tail}{letter}");
            assert_eq!(result_find(&line, "k"), None);
            assert_eq!(super::prefix(&line, "s", 1, 0), None);
        }
    }

    #[test]
    fn status_marks_preserve_offsets_without_masking_case_expansions() {
        let header = "╔══ 🎯 ✅ ❌ ⏱️ ⚠️ \u{fffd} ══╗";
        let pos = header.chars().count() as isize;
        assert_eq!(result_find(&format!("{header}End"), "end"), Some(pos));
        assert_eq!(prefix(header, "⚠️", 1, 2), Some(vec![3]));
        let short_tail = format!("⚠{}K", "a".repeat(16));
        assert_eq!(result_find(&short_tail, "k"), None);
        assert_eq!(prefix(&short_tail, "k", 1, 0), None);
        for symbol in ['ß', 'İ', 'K', 'ſ', 'ﬃ', 'Ａ'] {
            let text = format!("{header}{symbol}end");
            assert_eq!(result_find(&text, "end"), None);
            assert_eq!(prefix(&text, "end", 1, 0), None);
        }
    }

    #[test]
    fn literal_result_offsets_count_characters_and_reject_ambiguous_blocks() {
        assert_eq!(result_find("电量🔋\0aBc", "ABc"), Some(4));
        assert_eq!(result_find("a-b", "a.b"), Some(-1));
        assert_eq!(result_find("ABC", ""), None);
        assert_eq!(result_find("K 再查 K", "k"), None);
        assert_eq!(result_find("字", "字"), None);
        assert_eq!(result_find(&"a".repeat(530_000), "a"), None);
    }

    #[test]
    fn literal_and_single_byte_counts_keep_the_same_line_guards() {
        let rows = ["Zz🔋中中中12121", "⚠️ zZ12中", "ßZ中中12", "K12"];
        let bytes = rows.map(|row| Some(row.as_bytes()));
        for (query, a, b) in [("z", 2, 2), ("12", 2, 1), ("中中", 1, 0), ("z12", 0, 1)] {
            assert_eq!(counts(&bytes, query), [Some(a), Some(b), None, None]);
            assert_eq!(
                prefix(&rows[..2].join("\0"), query, 2, 7),
                Some(vec![7 + a, 7 + a + b])
            );
            assert_eq!(prefix(&rows.join("\0"), query, 4, 0), None);
        }
        assert_eq!(counts(&[Some(b"Z\0Z")], "\0"), [Some(1)]);
        assert_eq!(counts(&bytes, ""), [None; 4]);
    }

    #[test]
    fn mixed_folding_and_embedded_nul_keep_row_identity() {
        let rows = [Some("→aa"), Some("aß"), None, Some("a\0A"), Some("🔋a")];
        let bytes = rows.map(|line| line.map(str::as_bytes));
        assert_eq!(counts(&bytes, "a"), [Some(2), None, None, Some(2), Some(1)]);
    }

    #[test]
    fn distinct_original_lines_and_non_overlapping_hits() {
        assert_eq!(prefix("A\0", "", 2, 7), None);
        assert_eq!(prefix("\0AaA\0", "aa", 3, 7), Some(vec![7, 8, 8]));
        assert_eq!(prefix("a\0a", "aa", 2, 7), Some(vec![7, 7]));
        assert_eq!(prefix("a\0a", "a", 3, 7), None);
        assert_eq!(prefix("a\0a", "a", 2, usize::MAX - 1), None);
        assert_eq!(prefix("AAa\0\0🔋中文 AA", "aa", 3, 4), Some(vec![5, 5, 6]));
        assert_eq!(
            prefix("电量：95％，充电（USB）！", "usb", 1, 0),
            Some(vec![1])
        );
        assert_eq!(prefix("ＵＳＢ", "ｕｓｂ", 1, 0), None);
        assert_eq!(prefix("A\0B", "a", 1, 0), None);
        assert_eq!(prefix("aß", "s", 1, 0), None);
        assert_eq!(prefix("ﬃ", "f", 1, 0), None);
        assert_eq!(prefix("a", "a", 1, usize::MAX), None);
    }
}
