//! Android 日志识别与批次准入。只处理调用方给出的代次及 PID 快照，不访问设备。

pub mod ios;
mod store;
use crate::search::Body;
use crate::text::{decimal, word};
use std::collections::HashSet;
use std::iter::Peekable;
pub use store::{Export, Input, Record, Store};

#[derive(Debug, Clone, Eq, Hash, PartialEq)]
pub enum Pid {
    Small(u64),
    // Python 的十进制整数可以超过 u64。罕见长 PID 仍须按精确值匹配，不能截断到别的进程。
    Wide(String),
}

#[derive(Debug, PartialEq)]
pub struct Header {
    pub level: char,
    pub pid: Pid,
    pub first: bool,
}

fn digit(c: u32) -> Option<u32> {
    if c < 128 {
        return (48..=57).contains(&c).then(|| c - 48);
    }
    decimal(char::from_u32(c)?)
}

fn space(c: u32) -> bool {
    // Python 3.11 的 \s 包含四个文件/记录分隔符。
    matches!(c, 9..=13 | 28..=32 | 0x85 | 0xa0 | 0x1680 | 0x2000..=0x200a |
        0x2028 | 0x2029 | 0x202f | 0x205f | 0x3000)
}

fn level(c: u32) -> Option<char> {
    char::from_u32(c).filter(|c| matches!(c, 'V' | 'D' | 'I' | 'W' | 'E' | 'A' | 'F' | 'S'))
}

fn skip(it: &mut Peekable<impl Iterator<Item = u32>>, predicate: fn(u32) -> bool) -> bool {
    if it.next_if(|c| predicate(*c)).is_none() {
        return false;
    }
    while it.next_if(|c| predicate(*c)).is_some() {}
    true
}

fn numeric(c: u32) -> bool {
    digit(c).is_some()
}

fn pid(it: &mut Peekable<impl Iterator<Item = u32>>, limit: usize) -> Option<Pid> {
    let mut count = 0;
    let mut value = 0u64;
    let mut wide = None::<String>;
    while let Some(n) = it.peek().copied().and_then(digit) {
        it.next();
        count += 1;
        if limit != 0 && count > limit {
            skip(it, numeric);
            return Some(Pid::Small(0));
        }
        if let Some(s) = &mut wide {
            s.push((48 + n as u8) as char);
        } else if let Some(v) = value.checked_mul(10).and_then(|v| v.checked_add(n.into())) {
            value = v;
        } else {
            wide = Some(format!("{value}{n}"));
        }
    }
    (count > 0).then(|| wide.map_or(Pid::Small(value), Pid::Wide))
}

fn threadtime(line: &Body<'_>, limit: usize) -> Option<Header> {
    let mut it = line.points().peekable();
    for separator in [b'-', b' ', b':', b':', b'.'] {
        digit(it.next()?)?;
        digit(it.next()?)?;
        if separator == b' ' {
            skip(&mut it, space).then_some(())?;
        } else if it.next()? != u32::from(separator) {
            return None;
        }
    }
    if !skip(&mut it, numeric) || !skip(&mut it, space) {
        return None;
    }
    let pid = pid(&mut it, limit)?;
    if !skip(&mut it, space) || !skip(&mut it, numeric) || !skip(&mut it, space) {
        return None;
    }
    let level = level(it.next()?)?;
    space(it.next()?).then_some(Header {
        level,
        pid,
        first: true,
    })
}

/// 行内的 W/Tag 可以提示颜色，只有行首完整的 W/Tag( 123): 才可确认首条日志。
fn brief(mut it: Peekable<impl Iterator<Item = u32> + Clone>) -> bool {
    let mut tag = false;
    while let Some(&c) = it.peek() {
        if c == 58 {
            return tag;
        }
        if tag && (c == 40 || space(c)) {
            let mut suffix = it.clone();
            skip(&mut suffix, space);
            if suffix.next() == Some(40) {
                skip(&mut suffix, space);
                if skip(&mut suffix, numeric)
                    && suffix.next() == Some(41)
                    && suffix.next() == Some(58)
                {
                    return true;
                }
            }
        }
        if space(c) {
            return false;
        }
        tag = true;
        it.next();
    }
    false
}

fn other(line: &Body<'_>) -> Header {
    let mut it = line.points().peekable();
    let mut prev = None;
    while let Some(c) = it.next() {
        if let Some(level) = level(c)
            .filter(|_| it.peek() == Some(&47) && !prev.and_then(char::from_u32).is_some_and(word))
        {
            it.next();
            if it.peek().is_some_and(|&n| !space(n) && n != 58) {
                return Header {
                    level,
                    pid: Pid::Small(0),
                    first: prev.is_none() && brief(it),
                };
            }
            prev = Some(47);
        } else {
            prev = Some(c);
        }
    }
    Header {
        level: 'U',
        pid: Pid::Small(0),
        first: false,
    }
}

pub fn parse(line: &Body<'_>, limit: usize) -> Header {
    threadtime(line, limit).unwrap_or_else(|| other(line))
}

/// 结果保留输入下标。无过滤条件与“已选应用，PID 尚未查到”有意使用不同的状态。
pub fn accepted(
    queued: &[(i64, Body<'_>)],
    generation: i64,
    pids: Option<&HashSet<Pid>>,
    limit: usize,
) -> Vec<(usize, Header)> {
    queued
        .iter()
        .enumerate()
        .filter_map(|(index, (version, line))| {
            if *version != generation {
                return None;
            }
            let header = if let Some(allowed) = pids {
                let header = threadtime(line, limit)?;
                if header.pid == Pid::Small(0) || !allowed.contains(&header.pid) {
                    return None;
                }
                header
            } else {
                parse(line, limit)
            };
            Some((index, header))
        })
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn unrecognized_fields_keep_their_slot() {
        let line = "12-07 10:16:23.123  0012  13\tE 内容";
        let expected = Header {
            level: 'E',
            pid: Pid::Small(12),
            first: true,
        };
        assert_eq!(parse(&line.into(), 4300), expected);
        for bad in [
            "",
            "E/App",
            "12-07 10:16:23.123 +12 13 E tag",
            "12-07 10:16:23.123 12 13 E",
        ] {
            let queued = [(0, bad.into()), (0, line.into())];
            let rows = accepted(&queued, 0, None, 4300);
            assert_eq!(rows.len(), 2);
            assert!(!rows[0].1.first);
            assert_eq!(rows[1].1, expected);
            assert_eq!(rows[1].0, 1);
            assert!(accepted(&queued, 0, Some(&HashSet::new()), 4300).is_empty());
        }
    }

    #[test]
    fn brief_and_message_levels_have_different_first_record_rules() {
        for (s, level, first) in [
            ("W/app( ４): text", 'W', true),
            ("A/tag (１):", 'A', true),
            ("D/app(a):", 'D', true),
            ("I/app：", 'I', false),
            ("aF/Tag: E/xx", 'E', false),
            ("中W/Tag:", 'U', false),
            ("⚠W/tag:", 'W', false),
            ("--- beginning of main", 'U', false),
            (" D/Test( 1): message", 'D', false),
            ("E/ tag: body", 'U', false),
        ] {
            assert_eq!(
                parse(&s.into(), 4300),
                Header {
                    level,
                    pid: Pid::Small(0),
                    first
                }
            );
        }
    }

    #[test]
    fn unicode_digits_and_oversized_pid_never_acquire_another_process() {
        let good = "０１-０２\u{1c}０１:１２:３４.００\u{a0}００１３\t４ A x\0y";
        let zero = "01-02 12:34:56.9 12345 4 E x";
        let queued = [
            (0, good.into()),
            (1, zero.into()),
            (1, good.into()),
            (1, "I/App:".into()),
        ];
        let allowed = HashSet::from([Pid::Small(13), Pid::Small(0)]);
        assert_eq!(
            accepted(&queued, 1, Some(&allowed), 4),
            [(
                2,
                Header {
                    level: 'A',
                    pid: Pid::Small(13),
                    first: true
                }
            )]
        );
        assert_eq!(parse(&zero.into(), 4).pid, Pid::Small(0));
        let wide = "01-02 12:34:56.9 00018446744073709551616 4 E x";
        assert_eq!(
            parse(&wide.into(), 4300).pid,
            Pid::Wide("18446744073709551616".into())
        );
    }
}
