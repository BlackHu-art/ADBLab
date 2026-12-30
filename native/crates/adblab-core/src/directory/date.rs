//! 文件时间只对已有字段排序，缺年时不补当前年份，非法日历值保留在未知组。

use super::text;
use chrono::NaiveDate;
use std::borrow::Cow;

pub type DateParts = [u32; 6];
pub type DateKey<'a> = (u8, DateParts, Cow<'a, str>);

fn whitespace(c: char) -> bool {
    c.is_whitespace() || matches!(c, '\u{1c}'..='\u{1f}')
}

fn number(s: &str, min: usize, max: usize) -> Option<u32> {
    if s.is_ascii() {
        return ((min..=max).contains(&s.len()) && s.as_bytes().iter().all(u8::is_ascii_digit))
            .then(|| s.parse().ok())?;
    }
    let mut value = 0;
    let mut count = 0;
    for c in s.chars() {
        count += 1;
        if count > max {
            return None;
        }
        value = value * 10 + text::decimal(c)?;
    }
    (count >= min).then_some(value)
}

fn clock(value: &str, fixed: bool) -> Option<[u32; 3]> {
    let mut parts = value.split(':');
    let hour = number(parts.next()?, if fixed { 2 } else { 1 }, 2)?;
    let minute = number(parts.next()?, 2, 2)?;
    let second = match parts.next() {
        Some(part) => number(part, 2, 2)?,
        None if !fixed => 0,
        None => return None,
    };
    parts.next().is_none().then_some([hour, minute, second])
}

/// V1 协议只限制时间形状。日期合法性在排序时验证，不能因此丢弃整个已有目录。
pub fn iso(value: &str, fixed: bool) -> Option<DateParts> {
    let (date, time) = value.split_once(' ')?;
    let (year, date) = date.split_once('-')?;
    let (month, day) = date.split_once('-')?;
    let [h, m, s] = clock(time, fixed)?;
    Some([
        number(year, 4, 4)?,
        number(month, 2, 2)?,
        number(day, 2, 2)?,
        h,
        m,
        s,
    ])
}

fn month_date(value: &str) -> Option<(u8, DateParts)> {
    const MONTHS: [&str; 12] = [
        "jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec",
    ];
    let mut words = value.split(whitespace).filter(|s| !s.is_empty());
    let name = words.next()?;
    let month = MONTHS.iter().position(|m| m.eq_ignore_ascii_case(name))? as u32 + 1;
    let day = number(words.next()?, 1, 2)?;
    let row = match words.next() {
        None => (1, [0, month, day, 0, 0, 0]),
        Some(t) if t.contains(':') => {
            let [h, m, s] = clock(t, false)?;
            (1, [0, month, day, h, m, s])
        }
        Some(y) => (0, [number(y, 4, 4)?, month, day, 0, 0, 0]),
    };
    words.next().is_none().then_some(row)
}

pub fn key(value: &str) -> DateKey<'_> {
    let value = value.trim_matches(whitespace);
    let parts = iso(value, false)
        .map(|d| (0, d))
        .or_else(|| month_date(value));
    let label = if parts.is_some()
        && value.as_bytes().first().is_some_and(u8::is_ascii_digit)
        && value.is_ascii()
    {
        Cow::Borrowed(value)
    } else {
        Cow::Owned(text::fold(value))
    };
    if let Some((kind, fields @ [y, m, d, h, min, s])) = parts {
        let year = if kind == 1 { 2000 } else { y as i32 };
        if year != 0
            && NaiveDate::from_ymd_opt(year, m, d)
                .and_then(|date| date.and_hms_opt(h, min, s))
                .is_some()
        {
            return (kind, fields, label);
        }
    }
    (2, [0; 6], label)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn unknown_and_partial_dates_have_stable_group_order() {
        assert_eq!(key("Feb 29 1:02").1, [0, 2, 29, 1, 2, 0]);
        assert_eq!(key("Feb 29 1:02").0, 1);
        assert_eq!(key("Feb 29 2024").0, 0);
        assert_eq!(key("2026-02-29 00:00:00").0, 2);
        assert_eq!(key("0000-01-01 00:00:00").0, 2);
        assert_eq!(key("２０２４-０２-２９ １:٢٣").1, [2024, 2, 29, 1, 23, 0]);
        assert_eq!(key("unknown-ßΣ").2, "unknown-ssσ");
        assert_eq!(key("Sep\u{1e}1 0000").0, 2);
    }
}
