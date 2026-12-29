//! 日志按原行计数，正文按字符块查找。折叠规则不确定时交回 Python，Qt 位置由界面换算。

/// 只对 ASCII 及明确没有大小写变化的文字区间走快速路径。
/// 例如德语 ß、连字、希腊词尾等必须沿用当前 Python 的 casefold 及原字符计数。
fn ascii_fold_suffices(c: char) -> bool {
    // 全角标点和数字不变。排除两段全角拉丁字母，由 Python 处理其大小写映射。
    matches!(c as u32, 0..=0x7f | 0x2000..=0x206f | 0x2190..=0x21ff | 0x3000..=0x9fff
        | 0xac00..=0xd7a3 | 0xff01..=0xff20 | 0xff3b..=0xff40 | 0xff5b..=0xff65
        | 0x1f300..=0x1faff)
}

/// 正文采用正则忽略大小写的字面匹配。仅在安全字符集内返回原文字符起点，未命中返回 -1。
/// 不能假定 UTF-8 字节位置就是原文位置，也不能略过可能匹配 ASCII 的特殊大小写字符。
pub fn result_find(text: &str, query: &str) -> Option<isize> {
    if query.is_empty()
        || query.len() > 256
        || !query.is_ascii()
        || text.len() > (131_072 + 255) * 4
        || (!text.is_ascii() && !text.chars().all(ascii_fold_suffices))
    {
        return None;
    }
    let folded = text.to_ascii_lowercase();
    let pos = folded.find(&query.to_ascii_lowercase());
    Some(pos.map_or(-1, |byte| text[..byte].chars().count() as isize))
}

fn count(line: &str, query: &str, folded: &mut String) -> Option<usize> {
    if query.is_empty() || !line.is_ascii() && !line.chars().all(ascii_fold_suffices) {
        return None;
    }
    folded.clear();
    folded.push_str(line);
    folded.make_ascii_lowercase();
    Some(folded.matches(query).count())
}

/// 输入的查找词已经由 Python 折叠。空值代表无法无损转换的字符串或需标准库复核的行。
pub fn counts<T: AsRef<[u8]>>(lines: &[Option<T>], query: &str) -> Vec<Option<usize>> {
    let mut folded = String::new();
    lines
        .iter()
        .map(|line| {
            let text = std::str::from_utf8(line.as_ref()?.as_ref()).ok()?;
            count(text, query, &mut folded)
        })
        .collect()
}

/// 输入以空字符分隔。行数不符说明原文含分隔符，不能使用本次结果。
pub fn prefix(text: &str, query: &str, rows: usize, mut total: usize) -> Option<Vec<usize>> {
    let mut folded = String::new();
    let mut result = Vec::with_capacity(rows.min(512));
    for line in text.split('\0') {
        if result.len() == rows {
            return None;
        }
        total = total.checked_add(count(line, query, &mut folded)?)?;
        result.push(total);
    }
    (result.len() == rows).then_some(result)
}

#[cfg(test)]
mod tests {
    use super::*;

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
    fn mixed_folding_and_embedded_nul_keep_row_identity() {
        let rows = [Some("→aa"), Some("aß"), None, Some("a\0A"), Some("🔋a")];
        let bytes = rows.map(|line| line.map(str::as_bytes));
        assert_eq!(counts(&bytes, "a"), [Some(2), None, None, Some(2), Some(1)]);
    }

    #[test]
    fn distinct_original_lines_and_non_overlapping_hits() {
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
