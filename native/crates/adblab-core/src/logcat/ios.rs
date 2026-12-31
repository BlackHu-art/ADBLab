//! iOS USB 日志。每个读取线程独占最近一条头，不持有设备、连接控制权或整批正文。
use crate::search::{Body, Line};
use crate::text::{decimal, space};
use std::borrow::Cow;
use std::ops::Range;

struct Header {
    level: char,
    pid: u64,
    process: Range<usize>,
    end: usize,
}

fn after_space(s: &str) -> Option<&str> {
    let rest = s.trim_start_matches(space);
    (rest.len() < s.len()).then_some(rest)
}

fn digits(mut s: &str, min: usize, max: usize) -> Option<(&str, u64)> {
    let mut value = 0;
    let mut count = 0;
    for c in s.chars() {
        let Some(n) = decimal(c) else { break };
        if count == max {
            return None;
        }
        value = value * 10 + u64::from(n);
        count += 1;
        s = &s[c.len_utf8()..];
    }
    (count >= min).then_some((s, value))
}

fn parse(text: &str) -> Option<Header> {
    let month = text.find(space)?;
    if month == 0 {
        return None;
    }
    let (s, _) = digits(after_space(&text[month..])?, 1, 2)?;
    let (s, _) = digits(after_space(s)?, 2, 2)?;
    let (s, _) = digits(s.strip_prefix(':')?, 2, 2)?;
    let (s, _) = digits(s.strip_prefix(':')?, 2, 2)?;
    let s = if let Some(fraction) = s.strip_prefix('.') {
        let rest = fraction.trim_start_matches(|c| decimal(c).is_some());
        if rest.len() == fraction.len() {
            return None;
        }
        rest
    } else {
        s
    };
    let mut sender = after_space(s)?;
    // 旧格式在两个空格后直接跟 PID 时，最后一个空白充当发送者。
    if sender.starts_with('[') {
        let (index, c) = s[..s.len() - sender.len()].char_indices().next_back()?;
        if index == 0 || matches!(c, '\r' | '\n') {
            return None;
        }
        sender = &s[index..];
    }
    let start = text.len() - sender.len();
    let end = sender.find(['[', '\r', '\n'])?;
    let name = &sender[..end];
    let process = start..start + name.find('(').unwrap_or(name.len());
    let (s, pid) = digits(sender[end..].strip_prefix('[')?, 1, 10)?;
    let s = after_space(s.strip_prefix(']')?)?.strip_prefix('<')?;
    let rest = s.trim_start_matches(|c: char| c.is_ascii_alphabetic());
    if rest.len() == s.len() {
        return None;
    }
    let level = match &s[..s.len() - rest.len()] {
        "Debug" => 'D',
        "Info" | "Notice" => 'I',
        "Warning" => 'W',
        "Error" => 'E',
        "Fault" | "Critical" | "Alert" | "Emergency" => 'F',
        _ => 'U',
    };
    let end = text.len() - rest.strip_prefix(">:")?.len();
    Some(Header {
        level,
        pid,
        process,
        end,
    })
}

// 仅在孤立代理项无法编码为 UTF-8 时，用非分隔符建立位置映射。所有返回值切自原文。
fn view<'a>(raw: &'a Body<'_>) -> Cow<'a, str> {
    match raw {
        Body::Utf8(s) => Cow::Borrowed(s),
        Body::Points(_) => Cow::Owned(
            raw.points()
                .map(|n| char::from_u32(n).unwrap_or('?'))
                .collect(),
        ),
    }
}

fn slice(raw: &Body<'_>, text: &str, range: Range<usize>) -> Line {
    if let Body::Points(values) = raw {
        let start = text[..range.start].chars().count();
        let count = text[range.clone()].chars().count();
        let copy = &values[start..start + count];
        if copy.iter().any(|n| char::from_u32(*n).is_none()) {
            return Body::Points(copy.to_vec());
        }
    }
    text[range].to_owned().into()
}

pub fn header(raw: &Body<'_>) -> Option<(Line, char)> {
    let text = view(raw);
    let h = parse(&text)?;
    Some((slice(raw, &text, h.process), h.level))
}

fn continuation(prefix: &Line, raw: &Body<'_>) -> Line {
    match (prefix, raw) {
        (Body::Utf8(a), Body::Utf8(b)) => format!("{a} {b}").into(),
        _ => Body::Points(prefix.points().chain([32]).chain(raw.points()).collect()),
    }
}

fn boundary(s: &str, connected: bool) -> Option<&'static str> {
    if s == "Exiting..." {
        Some("exit")
    } else if s.starts_with("[connected:") {
        Some("connected")
    } else if s.starts_with("[disconnected:") {
        Some("disconnected")
    } else if !connected
        && [
            "ERROR:",
            "Could not start logger",
            "Waiting for device",
            "*** Device is passcode",
        ]
        .iter()
        .any(|key| s.starts_with(key))
    {
        Some("error")
    } else {
        None
    }
}

pub type Control = Option<(usize, &'static str)>;

struct Source {
    generation: i64,
    process: Line,
    level: char,
    pid: u64,
    prefix: Line,
}

pub struct Decoder {
    mask: String,
    source: Option<Source>,
}

pub struct Accepted {
    pub index: usize,
    pub replacement: Option<Line>,
    pub level: char,
    pub pid: u64,
    pub process: Line,
}

impl Decoder {
    pub fn new(mask: &str) -> Option<Self> {
        // 设备归属始终在 Python 核验。这里只接收规范化的 ASCII 脱敏模式。
        (matches!(mask.len(), 24 | 40) && mask.bytes().all(|b| b.is_ascii_hexdigit())).then(|| {
            Self {
                mask: mask.to_ascii_lowercase(),
                source: None,
            }
        })
    }

    fn masked(&self, raw: &Body<'_>) -> Option<Line> {
        let text = view(raw);
        let bytes = text.as_bytes();
        let pattern = self.mask.as_bytes();
        let last = pattern[pattern.len() - 1];
        // 时间戳常含标识尾数。全数字前八位不受大小写或可选连字符影响，
        // 缺少这段前缀即可排除整行，命中后仍须按原规则核对完整标识。
        if bytes.len() < pattern.len()
            || (pattern[..8].iter().all(u8::is_ascii_digit) && !text.contains(&self.mask[..8]))
            || (!bytes.contains(&last) && !bytes.contains(&last.to_ascii_uppercase()))
        {
            return None;
        }
        let mut out = String::new();
        let mut start = 0;
        let mut index = 0;
        while let Some(part) = bytes.get(index..index + pattern.len()) {
            let len = if part.eq_ignore_ascii_case(pattern) {
                pattern.len()
            } else if pattern.len() == 24
                && part[8] == b'-'
                && part[..8].eq_ignore_ascii_case(&pattern[..8])
                && bytes
                    .get(index + 9..index + 25)
                    .is_some_and(|tail| tail.eq_ignore_ascii_case(&pattern[8..]))
            {
                25
            } else {
                index += 1;
                continue;
            };
            out.push_str(&text[start..index]);
            out.push_str("[UDID]");
            index += len;
            start = index;
        }
        if start == 0 {
            return None;
        }
        out.push_str(&text[start..]);
        if let Body::Points(points) = raw {
            // 脱敏模式及替换串都不含问号，映射中的问号能按原有顺序还原。
            let mut marked = points
                .iter()
                .copied()
                .filter(|&n| n == 63 || char::from_u32(n).is_none());
            return Some(Body::Points(
                out.chars()
                    .map(|c| {
                        if c == '?' {
                            marked.next().unwrap_or(63)
                        } else {
                            u32::from(c)
                        }
                    })
                    .collect(),
            ));
        }
        Some(out.into())
    }

    /// 返回控制行之前核对通过的记录。调用者先投递前缀，再决定能否继续消费后缀。
    pub fn feed(
        &mut self,
        queued: &[(i64, Body<'_>)],
        generation: i64,
        requested: &str,
        mut connected: bool,
    ) -> (Vec<Accepted>, bool, Control) {
        let mut entries = Vec::with_capacity(queued.len());
        for (index, (version, raw)) in queued.iter().enumerate() {
            let text = view(raw);
            if let Some(kind) = boundary(&text, connected) {
                self.source = None;
                return (entries, connected, Some((index, kind)));
            }
            let head = parse(&text);
            let is_header = head.is_some();
            if let Some(h) = head {
                connected = true;
                self.source = Some(Source {
                    generation: *version,
                    process: slice(raw, &text, h.process),
                    level: h.level,
                    pid: h.pid,
                    prefix: slice(raw, &text, 0..h.end),
                });
            }
            let Some(source) = self.source.as_ref() else {
                continue;
            };
            if *version != generation
                || source.generation != generation
                || (!requested.is_empty() && source.process != Body::from(requested))
            {
                continue;
            }
            let mut replacement = (!is_header).then(|| continuation(&source.prefix, raw));
            let masked = self.masked(replacement.as_ref().unwrap_or(raw));
            let process = match masked {
                Some(line) => {
                    let process = header(&line)
                        .map(|(p, _)| p)
                        .unwrap_or_else(|| String::new().into());
                    replacement = Some(line);
                    process
                }
                None => source.process.clone(),
            };
            entries.push(Accepted {
                index,
                replacement,
                level: source.level,
                pid: source.pid,
                process,
            });
        }
        (entries, connected, None)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn usb_head_accepts_decimal_digits_and_preserves_unknown_levels() {
        let line = Body::from("Dec\u{1c}７ 10:00:00 App 名(Kit)[９９９９９９９９９９] <Odd>: msg");
        assert_eq!(header(&line), Some(("App 名".to_owned().into(), 'U')));
        for text in [
            "Dec 7 10:00:00 App[99999999999] <Error>: msg",
            "Dec 7 10:00:00. App[7] <Info>: msg",
            "Dec 7 10:00:00 App[3] <I1>: msg",
        ] {
            assert_eq!(header(&Body::from(text)), None);
        }
    }

    #[test]
    fn numeric_prefix_never_replaces_a_partial_identity() {
        for (mask, separated) in [
            ("01234567abcdef1234567890", "01234567-ABCDEF1234567890"),
            (
                "01234567abcdef1234567890abcdef1234567890",
                "01234567ABCDEF1234567890ABCDEF1234567890",
            ),
        ] {
            let decoder = Decoder::new(mask).unwrap();
            let decoy = format!("🌐01234566{}", &mask[8..]);
            assert_eq!(decoder.masked(&Body::from(decoy.as_str())), None);
            let text = format!("{decoy}01234567?{separated}{mask}");
            assert_eq!(
                decoder.masked(&Body::from(text.as_str())),
                Some(format!("{decoy}01234567?[UDID][UDID]").into())
            );
        }
    }

    #[test]
    fn usb_control_clears_source_without_processing_the_suffix() {
        let mask = "a".repeat(24);
        let mut decoder = Decoder::new(&mask).unwrap();
        let prefix = "Dec 7 10:00:00 test[9] <Fault>: ";
        let entries = [
            (
                1,
                format!("{prefix}{}{mask}", "A".repeat(8) + "-" + &"a".repeat(16)).into(),
            ),
            (1, Body::from("more")),
            (1, Body::from("[disconnected:other]")),
            (1, Body::from("orphan")),
        ];
        let (rows, connected, event) = decoder.feed(&entries, 1, "test", false);
        assert!(connected);
        assert_eq!(event, Some((2, "disconnected")));
        assert_eq!(rows.len(), 2);
        assert_eq!(
            rows[0].replacement,
            Some(format!("{prefix}[UDID][UDID]").into())
        );
        assert_eq!(rows[1].replacement, Some(format!("{prefix}more").into()));
        assert_eq!(rows[1].level, 'F');
        assert!(decoder.feed(&entries[3..], 1, "", true).0.is_empty());
        assert_eq!(boundary("ERROR: unavailable", false), Some("error"));
        assert_eq!(boundary("ERROR: unavailable", true), None);
        assert!(Decoder::new("invalid").is_none());
    }
}
