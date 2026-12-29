//! 借用已去除本次结束标记的目录快照。不能证明完全等价时交回 Python 严格诊断。

use std::cmp::Reverse;
use std::collections::HashSet;
use std::fmt::Write;

/// 按列返回，避免生成大批一次性 Python 元组并触发全堆回收。
#[derive(Default)]
pub struct Listing<'a> {
    pub names: Vec<&'a str>,
    pub sizes: Vec<i64>,
    pub modified: Vec<&'a str>,
    pub directories: Vec<bool>,
    pub links: Vec<Option<&'a str>>,
}

impl Listing<'_> {
    /// 仅为尺寸分散的大目录准备显示列。目录、链接和大小原值始终以校验后的五列为准。
    pub fn size_labels(&self) -> Option<String> {
        const SAMPLE: usize = 512;
        let len = self.sizes.len();
        if len < 4096 || self.directories.len() != len {
            return None;
        }
        // 均匀抽样，避免少量离群值使整份快照放弃 Python 的 256 项尺寸缓存。
        let mut distinct = HashSet::with_capacity(257);
        let varied = (0..SAMPLE).any(|i| {
            let index = i * len / SAMPLE;
            !self.directories[index] && distinct.insert(self.sizes[index]) && distinct.len() > 256
        });
        if !varied {
            return None;
        }

        // 一次传递一整列，避免构造与行数相同的跨语言临时字符串。单位判定先于舍入。
        let mut labels = String::with_capacity(len * 10);
        for (i, &bytes) in self.sizes.iter().enumerate() {
            if i > 0 {
                labels.push('\0');
            }
            if self.directories[i] {
                labels.push('-');
                continue;
            }
            let mut size = bytes as f64;
            let mut unit = "TB";
            for candidate in ["B", "KB", "MB", "GB"] {
                if size < 1024.0 {
                    unit = candidate;
                    break;
                }
                size /= 1024.0;
            }
            // 不超过 2^50 字节时，十倍字节数可用 53 位二进制有效位精确表示。换算单位只移动二进制指数。
            if (0..=(1_i64 << 50)).contains(&bytes) {
                let tenths = (size * 10.0).round_ties_even() as u32;
                write!(labels, "{}", tenths / 10).ok()?;
                labels.push('.');
                labels.push(char::from(b'0' + (tenths % 10) as u8));
                labels.push(' ');
                labels.push_str(unit);
            } else {
                write!(labels, "{size:.1} {unit}").ok()?;
            }
        }
        Some(labels)
    }
}

fn timestamp(input: &str) -> Option<&str> {
    let (date, tail) = input.strip_suffix('\n')?.split_once(' ')?;
    let (clock, zone) = tail.split_once(' ')?;
    let time = if let Some((clock, fraction)) = clock.split_once('.') {
        if fraction.is_empty() || !fraction.as_bytes().iter().all(u8::is_ascii_digit) {
            return None;
        }
        clock
    } else {
        clock
    };
    // 与 Python 正则一样只校验字段形状，非 ASCII 数字交给原解析器。
    let matches = |part: &str, pattern: &[u8]| {
        part.len() == pattern.len()
            && part.bytes().zip(pattern).all(|(byte, &spec)| {
                if spec == b'0' {
                    byte.is_ascii_digit()
                } else {
                    byte == spec
                }
            })
    };
    if !matches(date, b"0000-00-00")
        || !matches(time, b"00:00:00")
        || !matches(zone.strip_prefix(['+', '-'])?, b"0000")
    {
        return None;
    }
    input.get(..19)
}

fn metadata(field: &str) -> Option<(u8, i64, &str)> {
    let (mode, rest) = field.split_once('|')?;
    let (size, date) = rest.split_once('|')?;
    let mode = mode.as_bytes();
    if mode.len() != 10
        || !b"bcdlps-".contains(&mode[0])
        || !mode[1..].iter().all(|c| b"rwxSsTt-".contains(c))
        || size.len() > 19
        || !size.as_bytes().iter().all(u8::is_ascii_digit)
    {
        return None;
    }
    Some((mode[0], size.parse().ok()?, timestamp(date)?))
}

/// 输入顺序是当前可见排序的依据。只反转组内键，保留同键次序和父项、目录、文件分组。
pub fn order(
    groups: &[u8],
    descending: bool,
    sizes: Option<Vec<i64>>,
    dates: Option<&str>,
) -> Option<Vec<usize>> {
    if groups.is_empty() || groups.iter().any(|&group| group > 2) {
        return None;
    }
    let keys = match (sizes, dates) {
        (Some(keys), None) if keys.len() == groups.len() && keys.iter().all(|&v| v >= 0) => keys,
        (None, Some(column)) => {
            let mut fields = column.split('\0');
            let mut keys = Vec::with_capacity(groups.len());
            for &group in groups {
                let field = fields.next()?;
                if group == 0 && field == "-" {
                    keys.push(0);
                    continue;
                }
                let b: &[u8; 19] = field.as_bytes().try_into().ok()?;
                if (b[4], b[7], b[10], b[13], b[16]) != (b'-', b'-', b' ', b':', b':') {
                    return None;
                }
                keys.push(crate::calendar_seconds(b)?);
            }
            if fields.next().is_some() {
                return None;
            }
            keys
        }
        _ => return None,
    };
    let mut indices: Vec<_> = (0..groups.len()).collect();
    if descending {
        indices.sort_by_key(|&i| (groups[i], Reverse(keys[i])));
    } else {
        indices.sort_by_key(|&i| (groups[i], keys[i]));
    }
    Some(indices)
}

pub fn parse(raw: &[u8]) -> Option<Listing<'_>> {
    if raw.len() > 8 * 1024 * 1024 || !raw.ends_with(&[0]) {
        return None;
    }
    let data = std::str::from_utf8(raw)
        .ok()?
        .strip_prefix("ADBLAB_LIST_V1\0")?;
    let mut fields = data.split_terminator('\0');
    let mut names = HashSet::new();
    let mut entries = Listing::default();
    while let Some(name) = fields.next() {
        if matches!(name, "" | "." | "..")
            || name.contains(['/', '\r', '\n'])
            || !names.insert(name)
        {
            return None;
        }
        let (kind, size, modified) = metadata(fields.next()?)?;
        let target = fields.next()?;
        let link = match kind {
            b'l' if target.len() > 1 => Some(target.strip_suffix('\n')?),
            b'l' => return None,
            _ if target.is_empty() => None,
            _ => return None,
        };
        // 先确认有 128 条完整记录，再按混合目录约 80 字节一项预留去重表。
        // 快照上限约束预留量，长名称与稠密小文件仍按原始记录逐项校验。
        if names.len() == 128 {
            names.reserve((data.len() / 80).saturating_sub(names.len()));
        }
        entries.names.push(name);
        entries.sizes.push(size);
        entries.modified.push(modified);
        entries.directories.push(kind == b'd');
        entries.links.push(link);
    }
    Some(entries)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn size_labels_follow_python_rounding_and_skip_repeated_values() {
        let mut listing = Listing {
            sizes: (0..4095).collect(),
            directories: vec![false; 4095],
            ..Listing::default()
        };
        assert!(listing.size_labels().is_none());
        listing.sizes.push(4095);
        listing.directories.push(false);
        listing.sizes[..6].copy_from_slice(&[1280, 1792, 0, 1, 1_i64 << 40, i64::MAX]);
        listing.directories[6] = true;
        let sizes = listing.size_labels().unwrap();
        assert_eq!(sizes.split('\0').count(), 4096);
        assert_eq!(
            sizes.split('\0').take(7).collect::<Vec<_>>(),
            [
                "1.2 KB",
                "1.8 KB",
                "0.0 B",
                "1.0 B",
                "1.0 TB",
                "8388608.0 TB",
                "-"
            ]
        );
        listing.directories[257..].fill(true);
        assert!(listing.size_labels().is_none());
        listing.directories.fill(false);
        listing.sizes[257..].fill(4096);
        assert!(listing.size_labels().is_none());
    }

    #[test]
    fn stable_groups_and_strict_dates() {
        let rows = [2, 0, 1, 2, 2];
        let dates = [
            "2024-02-29 23:59:59",
            "-",
            "1969-12-31 23:59:59",
            "1970-01-01 00:00:00",
            "2024-02-29 23:59:59",
        ]
        .join("\0");
        assert_eq!(
            order(&rows, true, None, Some(&dates)).unwrap(),
            [1, 2, 0, 4, 3]
        );
        assert_eq!(
            order(&rows, false, Some(vec![5, 0, 4, 0, 5]), None).unwrap(),
            [1, 2, 3, 0, 4]
        );
        assert!(order(&[2], true, None, Some("2026-02-29 10:10:10")).is_none());
        assert!(order(&[2], true, None, Some("2026-02-28 10:10:10\0")).is_none());
        assert!(order(&[2], true, Some(vec![-1]), None).is_none());
        assert!(order(&[3], false, Some(vec![1]), None).is_none());
    }

    #[test]
    fn reservation_keeps_names_across_long_records_and_rejects_late_duplicates() {
        let mut raw = String::from("ADBLAB_LIST_V1\0");
        for i in 0..129 {
            write!(raw, "图{i}\0-rw-r--r--|1|2026-12-15 10:01:09 +0000\n\0\0").unwrap();
        }
        let entry = format!(
            "链接\0lrwxrwxrwx|1|2026-12-15 10:01:09 +0000\n\0{}\n\0",
            "x".repeat(32_768)
        );
        raw.push_str(&entry);
        let listing = parse(raw.as_bytes()).unwrap();
        assert_eq!(listing.names.len(), 130);
        assert_eq!(listing.names.last(), Some(&"链接"));
        raw.push_str("图0\0-rw-r--r--|2|2026-12-15 10:01:09 +0000\n\0\0");
        assert!(parse(raw.as_bytes()).is_none());
    }

    #[test]
    fn only_complete_records_can_be_published() {
        let header = "ADBLAB_LIST_V1\0";
        let entry = " 目录 \0drwxr-xr-x|12|2026-12-15 10:01:09.5 -0800\n\0\0";
        let raw = format!("{header}{entry}");
        assert!(parse(header.as_bytes()).unwrap().names.is_empty());
        let listing = parse(raw.as_bytes()).unwrap();
        assert_eq!(listing.names, [" 目录 "]);
        assert_eq!(listing.sizes, [12]);
        assert_eq!(listing.modified, ["2026-12-15 10:01:09"]);
        assert_eq!(listing.directories, [true]);
        assert_eq!(listing.links, [None]);
        for end in header.len() + 1..raw.len() {
            assert!(parse(&raw.as_bytes()[..end]).is_none());
        }
        for extra in [entry, "\0", "tail\0"] {
            assert!(parse(format!("{raw}{extra}").as_bytes()).is_none());
        }
        for invalid in ["12-1a", "12/15", "12月", "12.15"] {
            assert!(parse(raw.replace("12-15", invalid).as_bytes()).is_none());
        }
    }
}
