//! 日志只按原行计数。折叠规则不确定的行单独交回 Python，原文坐标始终由 Qt 端计算。

/// 只对 ASCII 及明确没有大小写变化的文字区间走快速路径。
/// 例如德语 ß、连字、希腊词尾等必须沿用当前 Python 的 casefold 及原字符计数。
fn ascii_fold_suffices(c: char) -> bool {
    // 全角标点和数字不变。排除两段全角拉丁字母，由 Python 处理其大小写映射。
    matches!(c as u32, 0..=0x7f | 0x2000..=0x206f | 0x2190..=0x21ff | 0x3000..=0x9fff
        | 0xac00..=0xd7a3 | 0xff01..=0xff20 | 0xff3b..=0xff40 | 0xff5b..=0xff65
        | 0x1f300..=0x1faff)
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
