//! 一次 top 输出按当时的表头解读。汇总只属于表前区域，命令参数不能提供进程身份或整机数据。

use super::sample;
use super::snapshot::{Reading, Targets, unsigned};
use crate::text::{decimal, space};

type Rates<'a> = [&'a str; 6];
/// 用户、系统、nice、空闲、等待、中断，列信息，整机百分比，依请求顺序的 PID/用户/读数及合计。
pub type Sample<'a> = (
    Rates<'a>,
    (isize, isize, bool),
    Option<u128>,
    Vec<(&'a str, &'a str, &'a str)>,
    Option<f64>,
);

/// 旧终端模式可在行首带清屏、光标定位或着色指令。只消费完整的 CSI 前缀。
fn content(mut line: &str) -> &str {
    line = line.trim_start_matches(space);
    while let Some(rest) = line.strip_prefix("\x1b[") {
        let tail = rest.trim_start_matches(|c| (' '..='?').contains(&c));
        if !tail.starts_with(|c| ('@'..='~').contains(&c)) {
            break;
        }
        line = tail[1..].trim_start_matches(space);
    }
    line
}

fn rates(mut input: &str, modern: bool) -> Option<Rates<'_>> {
    let mut result = [""; 6];
    if modern {
        // 厂商会在 %idle 等列之前折行，允许字段之间存在换行。
        let mut fields = input.split(space).filter(|s| !s.is_empty());
        for (key, index) in [
            ("%cpu", None),
            ("%user", Some(0)),
            ("%nice", Some(2)),
            ("%sys", Some(1)),
            ("%idle", Some(3)),
            ("%iow", Some(4)),
            ("%irq", Some(5)),
            ("%sirq", None),
            ("%host", None),
        ] {
            let value = fields.next()?.strip_suffix(key)?;
            if value.is_empty() || !value.chars().all(|c| decimal(c).is_some()) {
                return None;
            }
            if let Some(i) = index {
                result[i] = value;
            }
        }
    } else {
        for (key, i) in [("User ", 0), (", System ", 1), (", IOW ", 4), (", IRQ ", 5)] {
            let (value, rest) = input.strip_prefix(key)?.split_once('%')?;
            if value.is_empty() || !value.chars().all(|c| decimal(c).is_some()) {
                return None;
            }
            result[i] = value;
            input = rest;
        }
    }
    Some(result)
}

struct Columns {
    cpu: Option<usize>,
    uid: Option<usize>,
    name: Option<usize>,
}

impl Columns {
    fn header(line: &str) -> Option<Self> {
        if !line.starts_with("PID") && !line.starts_with("[PID") {
            return None;
        }
        // 排序标记可能紧贴上一列，如 S[%CPU]。
        let separated = line.replace('[', " [");
        let columns: Vec<_> = separated
            .split(space)
            .filter(|s| !s.is_empty())
            .map(|x| x.trim_matches(['[', ']']))
            .collect();
        if columns.first() != Some(&"PID") {
            return None;
        }
        let index = |keys: &[&str]| {
            keys.iter()
                .find_map(|key| columns.iter().rposition(|s| s.eq_ignore_ascii_case(key)))
        };
        Some(Self {
            cpu: index(&["%CPU", "CPU%"]),
            uid: index(&["UID", "USER"]),
            name: index(&["NAME", "ARGS", "CMD", "COMMAND", "COMM", "CMDLINE"]),
        })
    }
}

pub fn sample<'a>(raw: &'a str, names: &[String], sdk: i32) -> Option<Sample<'a>> {
    let mut targets = Targets::new(names, raw.len());
    let mut columns = Columns {
        cpu: Some(2),
        uid: Some(8),
        name: None,
    };
    let mut has_header = false;
    let mut has_cpu = false;
    let mut summary = None;
    let mut fields = Vec::with_capacity(16);
    let mut offset = 0;
    let mut table = false;
    for line in raw.split_inclusive('\n') {
        let start = offset;
        offset += line.len();
        let row = content(line);
        if let Some(next) = Columns::header(row) {
            table = true;
            has_header = true;
            has_cpu |= next.cpu.is_some();
            columns = next;
            continue;
        }
        if !table
            && summary.is_none()
            && (row.contains("%cpu") || row.starts_with("User "))
            && let Some(rates) = rates(&raw[start + line.len() - row.len()..], sdk >= 26)
        {
            summary = Some(rates);
            continue;
        }
        if names.is_empty() || row.chars().next().is_none_or(|c| decimal(c).is_none()) {
            continue;
        }
        fields.clear();
        if row.is_ascii() && !row.bytes().any(|b| matches!(b, 11 | 28..=31)) {
            fields.extend(row.split_ascii_whitespace());
        } else {
            fields.extend(row.split(space).filter(|s| !s.is_empty()));
        }
        if fields.len() < 2 {
            continue;
        }
        table = true;
        let last = fields.len() - 1;
        let position = match columns.name {
            Some(pos) if pos <= last => pos,
            // 老版本的短行有时只给出 PID 和进程名。不能把仅剩的用户列当作异名证据。
            Some(_) if targets.requested(fields[last]) => last,
            None if !has_header => last,
            _ => continue,
        };
        let field = |index: Option<usize>| {
            index
                .filter(|i| *i != position)
                .and_then(|i| fields.get(i).copied())
                .unwrap_or("")
        };
        targets.observe(
            fields[position],
            Reading {
                pid: fields[0],
                uid: field(columns.uid),
                value: field(columns.cpu),
            },
            true,
        );
    }
    let mut rows = Vec::with_capacity(names.len());
    let mut values = Vec::with_capacity(names.len());
    for name in names {
        let row = targets.get(name).unwrap_or_default();
        let rate = row.value.strip_suffix('%').unwrap_or(row.value);
        rows.push((row.pid, row.uid, rate));
        values.push(rate);
    }
    let pair = if let Some(r) = summary {
        Some((unsigned(r[0])?, unsigned(r[1])?))
    } else {
        None
    };
    let (device, measured, total) = sample::cpu(pair, &values)?;
    for (row, valid) in rows.iter_mut().zip(measured) {
        if !valid {
            row.2 = "";
        }
    }
    let indices = (
        columns.cpu.map_or(-1, |i| i as isize),
        columns.uid.map_or(-1, |i| i as isize),
        has_cpu,
    );
    Some((summary.unwrap_or_default(), indices, device, rows, total))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn summary_precedes_process_table() {
        let data = "400%cpu ５６%user 1%nice 46%sys\n285%idle 0%iow 10%irq 2%sirq 0%host\n";
        for (prefix, expected) in [
            ("\x1b[H", Some(102)),
            ("warning %cpu\n", Some(102)),
            ("PID USER %CPU ARGS\n1 shell 2 echo ", None),
            ("error: ", None),
        ] {
            assert_eq!(
                sample(&format!("{prefix}{data}"), &[], 34).unwrap().2,
                expected
            );
        }
        let legacy = "User Info\nUser 31%, System 4%, IOW 0%, IRQ 0%\n";
        assert_eq!(sample(legacy, &[], 25).unwrap().2, Some(35));
        assert!(sample(&data.replace("５６", &"9".repeat(50)), &[], 34).is_none());
    }

    #[test]
    fn conflicting_owner_before_or_after_the_target() {
        for pair in [
            "41 u1 95 other\n４１ u0 5 a",
            "４１ u0 5 a\n41 u1 NaN other",
        ] {
            let raw = format!("PID USER CPU% ARGS\n{pair}\n42 u2 0 b\n42 u2 0 b\n");
            let result = sample(&raw, &["b".into(), "a".into()], 34).unwrap();
            assert_eq!(result.3, [("42", "u2", "0"), ("", "", "")]);
            assert_eq!(result.4, Some(0.));
        }
    }
}
