//! 历史 MobilePerf 时间按 UTC 解释；数值秒优先于全数字日期，五段下划线日期除外。

use crate::csv;
use chrono::{Datelike, NaiveDate, Weekday};

const SECOND: i64 = 1_000_000;

fn seconds(micros: i64) -> f64 {
    if micros.unsigned_abs() <= 1 << 53 {
        micros as f64 / SECOND as f64
    } else {
        // 避免远离纪元时先把微秒整数舍入为浮点数、再除法引起二次舍入。
        (micros / SECOND) as f64 + (micros % SECOND) as f64 / SECOND as f64
    }
}

fn fraction(s: &str) -> Option<i64> {
    if s.is_empty() || !s.as_bytes().iter().all(u8::is_ascii_digit) {
        return None;
    }
    let mut n = 0;
    for i in 0..6 {
        n = n * 10 + s.as_bytes().get(i).map_or(0, |v| (v - b'0') as i64);
    }
    Some(n)
}

fn digits(s: &str) -> Option<u32> {
    s.as_bytes()
        .iter()
        .all(u8::is_ascii_digit)
        .then(|| s.parse().ok())?
}

fn legacy(text: &str) -> Option<f64> {
    let mut fields = text.split('_');
    let mut numbers = [0; 6];
    for (index, slot) in numbers.iter_mut().enumerate() {
        let part = fields.next()?;
        let day = if index == 2 && part.len() == 2 {
            part.strip_prefix(' ').unwrap_or(part)
        } else {
            part
        };
        let length = day.chars().count();
        if (index == 0 && length != 4) || (index != 0 && !(1..=2).contains(&length)) {
            return None;
        }
        // 旧版下划线日期的月日范围及时间的十位用 ASCII 数字约束，
        // 年、部分个位数则允许 Unicode 十进制数字。不能对整段做数字归一化。
        if !day.is_ascii() {
            let first = day.as_bytes().first()?;
            let permitted = match index {
                0 => true,
                1 => false,
                2 => length == 2 && matches!(first, b'1' | b'2'),
                3 => length == 1 || matches!(first, b'0' | b'1'),
                _ => length == 1 || matches!(first, b'0'..=b'5'),
            };
            if !permitted {
                return None;
            }
        }
        for c in day.chars() {
            *slot = *slot * 10 + crate::text::decimal(c)?;
        }
    }
    let [year, month, day, hour, min, sec] = numbers;
    if year == 0 {
        return None;
    }
    let date = NaiveDate::from_ymd_opt(year as i32, month, day)?;
    Some(date.and_hms_opt(hour, min, sec)?.and_utc().timestamp() as f64)
}

fn date(text: &str) -> Option<(NaiveDate, &str)> {
    let year = digits(text.get(..4)?)? as i32;
    if year == 0 {
        return None;
    }
    let mut tail = &text[4..];
    let extended = tail.starts_with('-');
    if extended {
        tail = &tail[1..];
    }
    if let Some(rest) = tail.strip_prefix('W') {
        let week = digits(rest.get(..2)?)?;
        let mut rest = &rest[2..];
        // 周日期可省略星期。周号后的横线也可以是时间分隔符，
        // 例如 1970-W01-00:00 中 00 是小时，星期默认为一。
        let with_day = if extended {
            rest.starts_with('-') && !rest.as_bytes().get(2).is_some_and(u8::is_ascii_digit)
        } else {
            let digits = rest.bytes().take_while(u8::is_ascii_digit).count();
            digits == 1 || (digits > 1 && digits % 2 == 0)
        };
        let weekday = if with_day {
            let day = rest.get(usize::from(extended)..)?;
            let number = digits(day.get(..1)?)?;
            rest = &day[1..];
            Weekday::try_from((number as u8).checked_sub(1)?).ok()?
        } else {
            Weekday::Mon
        };
        let d = NaiveDate::from_isoywd_opt(year, week, weekday)?;
        return (d.year() <= 9999).then_some((d, rest));
    }
    let month = digits(tail.get(..2)?)?;
    tail = &tail[2..];
    if extended {
        tail = tail.strip_prefix('-')?;
    }
    let d = NaiveDate::from_ymd_opt(year, month, digits(tail.get(..2)?)?)?;
    Some((d, &tail[2..]))
}

#[derive(PartialEq)]
enum Clock {
    Local,
    WithOffset,
    Offset,
}

fn clock(mut text: &str, kind: Clock) -> Option<i64> {
    let extended = text.as_bytes().get(2) == Some(&b':');
    let mut parts = [0; 3];
    let mut us = 0;
    for (index, slot) in parts.iter_mut().enumerate() {
        *slot = digits(text.get(..2)?)?;
        text = &text[2..];
        if text.is_empty() {
            break;
        }
        // 3.11 允许时区前只剩一个字节，例如 00:01:30.Z。无时区的残缺时间仍无效。
        if text.len() == 1 {
            if kind == Clock::WithOffset {
                break;
            }
            return None;
        }
        let decimal = text.starts_with(['.', ',']);
        if decimal {
            text = &text[1..];
        } else if extended {
            text = text.strip_prefix(':')?;
        }
        if decimal || index == 2 {
            let sub = if kind == Clock::WithOffset && text.len() > 6 {
                text.get(..6)?
            } else {
                text
            };
            us = fraction(sub)?;
            break;
        }
    }
    let [hour, min, sec] = parts;
    let zone = kind == Clock::Offset;
    if !zone && (hour >= 24 || min >= 60 || sec >= 60) {
        return None;
    }
    let total = i64::from(hour * 3600 + min * 60 + sec);
    if total >= 86400 {
        return None;
    }
    Some(if zone && total == 0 {
        0
    } else {
        total * SECOND + us
    })
}

fn iso(text: &str) -> Option<f64> {
    let (date, rest) = date(text)?;
    let base = date.and_hms_opt(0, 0, 0)?.and_utc().timestamp_micros();
    if rest.is_empty() {
        return Some(seconds(base));
    }
    // 日期和时间用一个 Unicode 字符分隔。旧版在定长的时分秒之间使用横线。
    let mut time = rest.chars();
    time.next()?;
    let normalized;
    let mut time = time.as_str();
    if text.chars().count() - rest.chars().count() == 10
        && time.as_bytes().get(2) == Some(&b'-')
        && time.as_bytes().get(5) == Some(&b'-')
        && time.len() >= 8
    {
        normalized = time.replacen('-', ":", 2);
        time = &normalized;
    }
    let offset_at = time.find(['+', '-', 'Z']);
    let offset = if let Some(at) = offset_at {
        let zone = &time[at..];
        time = &time[..at];
        match zone {
            "Z" => 0,
            _ if zone.starts_with('+') => clock(&zone[1..], Clock::Offset)?,
            _ if zone.starts_with('-') => -clock(&zone[1..], Clock::Offset)?,
            _ => return None,
        }
    } else {
        0
    };
    let kind = if offset_at.is_some() {
        Clock::WithOffset
    } else {
        Clock::Local
    };
    Some(seconds(base + clock(time, kind)? - offset))
}

pub(super) fn timestamp(raw: &str) -> Option<f64> {
    let text = csv::strip(raw);
    let b = text.as_bytes();
    // 常用的整秒和小数秒直接读取固定位置，不为每个样本分配日期对象或格式化字符串。
    if b.len() >= 19 {
        match (b[4], b[7], b[10], b[13], b[16]) {
            (b'_', b'_', b'_', b'_', b'_') if b.len() == 19 && text.is_ascii() && b[8] != b' ' => {
                return crate::calendar_seconds(b.try_into().ok()?).map(|v| v as f64);
            }
            (b'-', b'-', b' ' | b'T', b'-', b'-') | (b'-', b'-', b' ' | b'T', b':', b':') => {
                let whole = crate::calendar_seconds(b[..19].try_into().ok()?)?;
                if b.len() == 19 || &b[19..] == b"Z" {
                    return Some(whole as f64);
                }
                if matches!(b[19], b'.' | b',') {
                    if let Some(us) = fraction(text.get(20..)?) {
                        return Some(seconds(whole * SECOND + us));
                    }
                }
            }
            _ => {}
        }
    }
    if text.bytes().filter(|&c| c == b'_').count() == 5 {
        return legacy(text);
    }
    csv::number(text).or_else(|| iso(text))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn historical_week_clock_and_decimal_boundaries_match_311() {
        for (raw, expected) in [
            ("1970-W01-00:00", -259200.0),
            ("1970W01400:00Z", -259200.0),
            ("1970-01-01T00:01:30.Z", 90.0),
            ("1970-01-01T00:01:30:25", 90.25),
            ("19700101T00013025", 90.25),
            ("１９７０_1_1_０_2３_1４", 1394.0),
        ] {
            assert_eq!(timestamp(raw), Some(expected), "{raw}");
        }
        for raw in [
            "1970_０１_01_00_00_00",
            "1970_1_０３_00_00_00",
            "1970_01_01_１2_00_00",
            "1970-01-01T00:01:30.",
            "1970-01-01T00:01:30Z.",
            "1970-W01-9",
        ] {
            assert_eq!(timestamp(raw), None, "{raw}");
        }
    }

    #[test]
    fn calendar_and_seconds_have_distinct_precedence() {
        assert_eq!(timestamp("19700101"), Some(19700101.));
        assert_eq!(timestamp("1970_01_ 1_00_00_01"), Some(1.));
        assert_eq!(timestamp("1970_1_1_0_0_2"), Some(2.));
        assert_eq!(timestamp("1970-01-01 00-00-00.125"), Some(0.125));
        assert_eq!(
            timestamp("1970-01-01 01-00-01.1234567+01:00"),
            Some(1.123456)
        );
        assert_eq!(timestamp("1969-12-31🧪23:59:59.999999Z"), Some(-0.000001));
        assert_eq!(timestamp("19700101T013002+0130"), Some(2.));
        assert_eq!(timestamp("1970-W01-4T01:00:00+00:60"), Some(0.));
        for bad in [
            "0000-01-01",
            "1970_02_29_10_20_00",
            "1970-01-01T00:99",
            "1_2_3_4_5_6",
            "1__2",
            "inf",
            "NaN",
            "1970-02-30T02:00:00",
            "1970-01-01Z",
        ] {
            assert_eq!(timestamp(bad), None, "{bad}");
        }
    }
}
