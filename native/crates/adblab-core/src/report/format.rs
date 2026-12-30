//! Excel 的数字精度、地址和 XML 文本编码。

use std::collections::HashMap;
use std::fmt::Write;

/// 同一行块内的低波动 MB 指标会重复出现，缓存已舍入的最终文本，不保留输入切片。
#[derive(Default)]
pub(super) struct DecimalCache {
    values: HashMap<u64, String>,
    hits: usize,
}

impl DecimalCache {
    pub(super) fn format(&mut self, value: f64, output: &mut String) {
        const LIMIT: usize = 128;
        // 整数不查询字典。低命中率时停止扩展，所有目标使用相同舍入规则。
        if value.fract() == 0.0 || (self.values.len() == LIMIT && self.hits < 8) {
            format_number(value, output);
            return;
        }
        let key = value.to_bits();
        if let Some(text) = self.values.get(&key) {
            self.hits += 1;
            output.clear();
            output.push_str(text);
            return;
        }
        format_number(value, output);
        if self.values.len() < LIMIT {
            self.values.insert(key, output.clone());
        }
    }
}

/// 与工作簿的 %.16g 一致。先按 16 位有效数字舍入，再按舍入后的指数选择表示法。
fn format_number(value: f64, output: &mut String) {
    output.clear();
    if value.is_sign_negative() {
        output.push('-');
    }
    let value = value.abs();
    if value < 1e16 && value.fract() == 0.0 {
        write!(output, "{}", value as u64).unwrap();
        return;
    }
    if (1.0..1e16).contains(&value) {
        // 非整数必小于 2^52，进位也不会触及 1e16 的科学计数阈值。
        // 从整数部分精确取得十进制位数，直接在复用缓冲区内舍入到 16 位有效数字。
        let precision = 15 - (value as u64).ilog10() as usize;
        write!(output, "{value:.precision$}").unwrap();
        if precision != 0 {
            let end = output.trim_end_matches('0').trim_end_matches('.').len();
            output.truncate(end);
        }
        return;
    }
    let scientific = format!("{value:.15e}");
    let (mantissa, exponent) = scientific.split_once('e').unwrap();
    let exponent: i32 = exponent.parse().unwrap();
    let mantissa = mantissa.trim_end_matches('0').trim_end_matches('.');
    if !(-4..16).contains(&exponent) {
        write!(output, "{mantissa}e{exponent:+03}").unwrap();
        return;
    }
    let digits = mantissa.replace('.', "");
    if exponent < 0 {
        output.push_str("0.");
        output.extend(std::iter::repeat_n('0', (-1 - exponent) as usize));
        output.push_str(&digits);
    } else {
        let pos = exponent as usize + 1;
        if pos >= digits.len() {
            output.push_str(&digits);
            output.extend(std::iter::repeat_n('0', pos - digits.len()));
        } else {
            output.push_str(&digits[..pos]);
            output.push('.');
            output.push_str(&digits[pos..]);
        }
    }
}

pub(super) fn column_name(mut column: usize) -> String {
    let mut letters = String::with_capacity(3);
    loop {
        letters.insert(0, (b'A' + (column % 26) as u8) as char);
        if column < 26 {
            return letters;
        }
        column = column / 26 - 1;
    }
}

pub(super) fn escape(text: &str, output: &mut String) {
    let mut start = 0;
    for (index, byte) in text.bytes().enumerate() {
        let replacement = match byte {
            b'&' => "&amp;",
            b'<' => "&lt;",
            b'>' => "&gt;",
            _ => continue,
        };
        output.push_str(&text[start..index]);
        output.push_str(replacement);
        start = index + 1;
    }
    output.push_str(&text[start..]);
}

/// 采集器首列的固定文本只含数字、连字符与空格。只确认能直接写入，不解释日期。
pub(super) fn capture_time(text: &str) -> bool {
    let Ok(b) = <&[u8; 19]>::try_from(text.as_bytes()) else {
        return false;
    };
    [b[4], b[7], b[10], b[13], b[16]] == *b"-- --"
        && [0, 1, 2, 3, 5, 6, 8, 9, 11, 12, 14, 15, 17, 18]
            .into_iter()
            .all(|i| b[i].is_ascii_digit())
}

pub(super) fn control(c: char) -> bool {
    matches!(c, '\0'..='\u{8}' | '\u{b}'..='\u{1f}' | '\u{fffe}' | '\u{ffff}')
}

/// 先保护字面量 _xHHHH_，再编码 XML 禁止字符，避免重复转义新生成的标记。
pub(super) fn excel_text(raw: &str) -> std::borrow::Cow<'_, str> {
    let has_marker = raw.contains("_x");
    if !has_marker && !raw.chars().any(control) {
        return std::borrow::Cow::Borrowed(raw);
    }
    let mut replaced = String::with_capacity(raw.len());
    let mut end = 0;
    for (i, c) in raw.char_indices() {
        if control(c) {
            let _ = write!(replaced, "_x{:04X}_", c as u32);
        } else {
            if has_marker
                && c == '_'
                && i >= end
                && raw.as_bytes().get(i..i + 7).is_some_and(|pattern| {
                    pattern[1] == b'x'
                        && pattern[6] == b'_'
                        && pattern[2..6].iter().all(u8::is_ascii_hexdigit)
                })
            {
                replaced.push_str("_x005F");
                end = i + 7;
            }
            replaced.push(c);
        }
    }
    std::borrow::Cow::Owned(replaced)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn precision_matches_workbook_and_uses_rounded_exponent() {
        let mut text = String::new();
        for (value, expected) in [
            (-0.0, "-0"),
            (-0.00001, "-1e-05"),
            (0.0001, "0.0001"),
            (1e16, "1e+16"),
            (1.0 / 7.0, "0.1428571428571428"),
            (1.2345678901234567, "1.234567890123457"),
            (8.04, "8.039999999999999"),
            (19.999999999999996, "20"),
            (100_000_000_000_000.25, "100000000000000.2"),
            (100_000_000_000_000.75, "100000000000000.8"),
            (-1_000_000_000_000_000.5, "-1000000000000000"),
            (1_000_000_000_000_001.5, "1000000000000002"),
        ] {
            format_number(value, &mut text);
            assert_eq!(text, expected);
        }
    }
}
