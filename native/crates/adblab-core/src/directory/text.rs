//! 共享字符规则固定到 Python 3.11，独立于宿主系统和编译器的 Unicode 升级。

use super::unicode14::*;
use std::borrow::Cow;

/// Python 的空白还包含四种信息分隔符。按行读取协议时另行限定换行字符。
pub fn space(c: char) -> bool {
    c.is_whitespace() || matches!(c, '\u{1c}'..='\u{1f}')
}

pub fn decimal(c: char) -> Option<u32> {
    if c.is_ascii() {
        return c.to_digit(10);
    }
    let n = c as u32;
    let pos = ZEROES.partition_point(|&zero| zero <= n);
    let digit = n - ZEROES[pos.checked_sub(1)?];
    (digit < 10).then_some(digit)
}

fn contains(ranges: &[(u32, u32)], c: char) -> bool {
    let n = c as u32;
    let i = ranges.partition_point(|&(_, last)| last < n);
    ranges.get(i).is_some_and(|&(first, _)| first <= n)
}

#[derive(Clone, Copy, PartialEq)]
enum Case {
    Lower,
    Upper,
    Fold,
}

fn cased_neighbor(mut chars: impl Iterator<Item = char>) -> bool {
    chars
        .find(|&c| !contains(IGNORED, c))
        .is_some_and(|c| contains(CASED, c))
}

fn single(spans: &[(u32, u32, u32, i32)], n: u32) -> Option<u32> {
    let index = spans.partition_point(|&(_, end, _, _)| end < n);
    let &(start, _, step, delta) = spans.get(index)?;
    (n >= start && (n - start) % step == 0).then(|| n.wrapping_add_signed(delta))
}

pub(crate) fn word(c: char) -> bool {
    if c.is_ascii() {
        c == '_' || c.is_ascii_alphanumeric()
    } else {
        contains(ALNUM, c)
    }
}

/// 对应 Python 3.11 的 re.IGNORECASE。代理码点保持自身，不能转换为替换字符。
pub(crate) fn literal(n: u32) -> u32 {
    if n <= 127 {
        (n as u8).to_ascii_lowercase() as u32
    } else {
        single(LITERAL, n).unwrap_or(n)
    }
}

/// 每个原字符最多展开为三个码点。多码点展开仍然属于同一原文范围。
pub(crate) fn folded(n: u32) -> impl Iterator<Item = u32> {
    let mut out = [n, 0, 0];
    let mut len = 1;
    if n <= 127 {
        out[0] = (n as u8).to_ascii_lowercase() as u32;
    } else if let Some(mapped) = single(FOLD, n) {
        out[0] = mapped;
    } else if let Ok(i) = FOLD_MULTI.binary_search_by_key(&n, |&(key, _)| key) {
        len = 0;
        for c in FOLD_MULTI[i].1.chars() {
            out[len] = c as u32;
            len += 1;
        }
    }
    out.into_iter().take(len)
}

fn mapped(input: &str, case: Case) -> String {
    let (spans, multi) = match case {
        Case::Lower => (LOWER, LOWER_MULTI),
        Case::Upper => (UPPER, UPPER_MULTI),
        Case::Fold => (FOLD, FOLD_MULTI),
    };
    let mut out = String::with_capacity(input.len());
    for (offset, c) in input.char_indices() {
        if c.is_ascii() {
            out.push(if case == Case::Upper {
                c.to_ascii_uppercase()
            } else {
                c.to_ascii_lowercase()
            });
            continue;
        }
        // 只有小写 Σ 需要上下文。忽略字符区间只会被相邻的两处 Σ 各经过一次。
        if c == 'Σ'
            && case == Case::Lower
            && cased_neighbor(input[..offset].chars().rev())
            && !cased_neighbor(input[offset + c.len_utf8()..].chars())
        {
            out.push('ς');
            continue;
        }
        let n = c as u32;
        if let Some(mapped) = single(spans, n).and_then(char::from_u32) {
            out.push(mapped);
        } else if let Ok(i) = multi.binary_search_by_key(&n, |&(key, _)| key) {
            out.push_str(multi[i].1);
        } else {
            out.push(c);
        }
    }
    out
}

pub fn lower(value: &str) -> String {
    if value.is_ascii() {
        value.to_ascii_lowercase()
    } else {
        mapped(value, Case::Lower)
    }
}

pub fn extension(name: &str) -> Cow<'_, str> {
    match name.rsplit_once('.') {
        Some((_, suffix)) => Cow::Owned(mapped(suffix, Case::Upper)),
        None => Cow::Borrowed("File"),
    }
}

pub fn fold(value: &str) -> String {
    mapped(value, Case::Fold)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn python_311_semantics_are_independent_of_host_tables() {
        assert_eq!(
            lower("İ.ΟΣ. ΣΣ\u{301}A AΣ\u{301}"),
            "i\u{307}.ος. σσ\u{301}a aς\u{301}"
        );
        assert_eq!(lower("\u{1c89}ΣA"), "\u{1c89}σa");
        assert_eq!(extension(".ıﬃß"), "IFFISS");
        assert_eq!(fold("KİaßΣς"), "ki\u{307}assσσ");
        assert_eq!(decimal('٧'), Some(7));
        assert_eq!(decimal('３'), Some(3));
        assert_eq!(decimal('²'), None);
    }

    #[test]
    fn final_sigma_skips_combining_marks_on_both_sides() {
        assert_eq!(
            lower("A\u{301}Σ\u{345}\u{200d}B.C\u{301}Σ\u{345}!"),
            "a\u{301}σ\u{345}\u{200d}b.c\u{301}ς\u{345}!"
        );
        assert_eq!(lower("中Σ.ＡΣ.1 ΣΣΣ"), "中σ.ａς.1 σσς");
        assert_eq!(lower("😀AΣ\u{200d}.\u{301}ΣB"), "😀aσ\u{200d}.\u{301}σb");
    }
}
