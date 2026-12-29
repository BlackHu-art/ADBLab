//! 借用已去除本次结束标记的目录快照。不能证明完全等价时交回 Python 严格诊断。

use std::cmp::Reverse;
use std::collections::HashSet;

/// 按列返回，避免生成大批一次性 Python 元组并触发全堆回收。
#[derive(Default)]
pub struct Listing<'a> {
    pub names: Vec<&'a str>,
    pub sizes: Vec<i64>,
    pub modified: Vec<&'a str>,
    pub directories: Vec<bool>,
    pub links: Vec<Option<&'a str>>,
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
