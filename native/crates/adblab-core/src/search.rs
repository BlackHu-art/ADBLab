//! 实时日志只返回逐行累计数。折叠规则不确定时把整批交回 Python，原文坐标始终由 Qt 端计算。

/// 只对 ASCII 及明确没有大小写变化的文字区间走快速路径。
/// 例如德语 ß、连字、希腊词尾等必须沿用当前 Python 的 casefold 及原字符计数。
fn ascii_fold_suffices(c: char) -> bool {
    // 全角标点和数字不变。排除两段全角拉丁字母，由 Python 处理其大小写映射。
    matches!(c as u32, 0..=0x7f | 0x2000..=0x206f | 0x3000..=0x9fff
        | 0xac00..=0xd7a3 | 0xff01..=0xff20 | 0xff3b..=0xff40 | 0xff5b..=0xff65
        | 0x1f300..=0x1faff)
}

/// 输入以空字符分隔。行数不符说明原文含分隔符，不能使用本次结果。
pub fn prefix(text: &str, query: &str, rows: usize, mut total: usize) -> Option<Vec<usize>> {
    if query.is_empty() || !text.is_ascii() && !text.chars().all(ascii_fold_suffices) {
        return None;
    }
    let folded = text.to_ascii_lowercase();
    let mut result = Vec::with_capacity(rows.min(512));
    for line in folded.split('\0') {
        if result.len() == rows {
            return None;
        }
        total = total.checked_add(line.matches(query).count())?;
        result.push(total);
    }
    (result.len() == rows).then_some(result)
}

#[cfg(test)]
mod tests {
    use super::*;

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
