//! 单次解码 NUL 分帧，原始字节只在核对长度和 UTF-8 后成为不可变快照。

use super::{Record, Storage, View, date, text};
use std::{collections::HashSet, ops::Range};

const PREFIX: &[u8] = b"ADBLAB_LIST_V1\0";
const LIMIT: usize = 8 * 1024 * 1024;

#[derive(Debug, PartialEq)]
pub enum Error {
    Limit,
    Truncated,
    Encoding,
    Name,
    Metadata,
    Size,
    Link,
    Type,
}

impl Error {
    pub fn message(&self) -> &'static str {
        match self {
            Self::Limit => "设备目录列表格式不受支持或过大。",
            Self::Truncated => "设备目录列表不完整。",
            Self::Encoding => "目录包含非 UTF-8 名称，请在设备端重命名后刷新。",
            Self::Name => "目录包含无法安全操作的文件名，请在设备端重命名后刷新。",
            Self::Metadata => "设备不支持所需的文件元数据格式。",
            Self::Size => "设备返回的文件尺寸超出支持范围。",
            Self::Link => "设备返回的链接信息不完整。",
            Self::Type => "设备返回的文件类型不一致，请刷新后重试。",
        }
    }
}

fn digits(s: &str) -> bool {
    !s.is_empty()
        && if s.is_ascii() {
            s.as_bytes().iter().all(u8::is_ascii_digit)
        } else {
            s.chars().all(|c| text::decimal(c).is_some())
        }
}

fn shape(input: &[u8], pattern: &[u8]) -> bool {
    input.len() == pattern.len()
        && input.iter().zip(pattern).all(|(&c, &p)| {
            if p == b'0' {
                c.is_ascii_digit()
            } else {
                c == p
            }
        })
}

fn timestamp(field: &str) -> Option<&str> {
    let (value, zone) = field.strip_suffix('\n')?.rsplit_once(' ')?;
    let zone = zone.strip_prefix(['+', '-'])?;
    let stamp = match value.split_once('.') {
        Some((s, fraction)) if digits(fraction) => s,
        Some(_) => return None,
        None => value,
    };
    if field.is_ascii() {
        if !shape(stamp.as_bytes(), b"0000-00-00 00:00:00") || !shape(zone.as_bytes(), b"0000") {
            return None;
        }
    } else if !digits(zone) || zone.chars().count() != 4 || date::iso(stamp, true).is_none() {
        return None;
    }
    Some(stamp)
}

fn metadata(field: &str) -> Result<(u8, i64, &str), Error> {
    let (mode, rest) = field.split_once('|').ok_or(Error::Metadata)?;
    let (size, date) = rest.split_once('|').ok_or(Error::Metadata)?;
    let mode = mode.as_bytes();
    if mode.len() != 10
        || !b"bcdlps-".contains(&mode[0])
        || !mode[1..].iter().all(|c| b"rwxSsTt-".contains(c))
        || !digits(size)
    {
        return Err(Error::Metadata);
    }
    let date = timestamp(date).ok_or(Error::Metadata)?;
    if size.chars().count() > 19 {
        return Err(Error::Size);
    }
    let size = if size.is_ascii() {
        size.parse().map_err(|_| Error::Size)?
    } else {
        size.chars()
            .try_fold(0_i64, |n, c| {
                n.checked_mul(10)?.checked_add(i64::from(text::decimal(c)?))
            })
            .ok_or(Error::Size)?
    };
    Ok((mode[0], size, date))
}

fn span(data: &str, part: &str) -> Range<usize> {
    // part 只来自上面的切片，范围必定落在同一段已校验 UTF-8 的字符边界上。
    let start = part.as_ptr() as usize - data.as_ptr() as usize;
    start..start + part.len()
}

pub fn parse(raw: &[u8]) -> Result<View, Error> {
    if raw.len() > LIMIT || !raw.starts_with(PREFIX) {
        return Err(Error::Limit);
    }
    if !raw.ends_with(&[0]) {
        return Err(Error::Truncated);
    }
    let data = std::str::from_utf8(&raw[PREFIX.len()..]).map_err(|_| Error::Encoding)?;
    let mut fields = data.split_terminator('\0');
    let mut names = HashSet::new();
    let mut storage = Storage::default();
    let mut keys = Vec::new();
    while let Some(name) = fields.next() {
        let stat = fields.next().ok_or(Error::Truncated)?;
        let target = fields.next().ok_or(Error::Truncated)?;
        if matches!(name, "" | "." | "..")
            || name.contains(['/', '\r', '\n'])
            || !names.insert(name)
        {
            return Err(Error::Name);
        }
        let (kind, size, modified) = metadata(stat)?;
        if kind == b'l' {
            let link = target
                .strip_suffix('\n')
                .filter(|s| !s.is_empty())
                .ok_or(Error::Link)?;
            storage
                .links
                .push((storage.records.len(), span(data, link)));
        } else if !target.is_empty() {
            return Err(Error::Type);
        }
        if names.len() == 128 {
            let reserve = (data.len() / 80).saturating_sub(names.len());
            names.reserve(reserve);
            storage.records.reserve(reserve);
            keys.reserve(reserve);
        }
        storage.folders += usize::from(kind == b'd');
        storage.records.push(Record {
            name: span(data, name),
            modified: span(data, modified),
            size,
            is_dir: kind == b'd',
            is_link: kind == b'l',
        });
        keys.push((!matches!(kind, b'd' | b'l'), text::lower(name)));
    }
    drop(names);
    // 少数超长链接会抬高按字节数估计的行数，不让一次性预留量跟随快照常驻。
    if storage.records.capacity() > storage.records.len() * 2 {
        storage.records.shrink_to_fit();
    }
    // 仅此处复制一次。原始字段保留范围，临时排序键在构建完成后释放。
    storage.raw = data.to_owned();
    let mut ids: Vec<_> = (0..keys.len()).collect();
    ids.sort_by(|&a, &b| keys[a].cmp(&keys[b]));
    Ok(View::new(storage, ids))
}
