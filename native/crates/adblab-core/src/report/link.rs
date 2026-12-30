//! Excel 的超链接显示文字和关系数据。只编码元数据，不解析路径或访问目标。

use super::format::control;
use std::fmt::Write;

pub type Link = (usize, usize, u8, String, Option<String>);

/// 与工作簿的链接规则相同，已经包含百分号转义的地址不再次编码。
fn escaped(value: &str) -> String {
    if value
        .as_bytes()
        .windows(3)
        .any(|w| w[0] == b'%' && w[1..].iter().all(u8::is_ascii_hexdigit))
    {
        return value.to_owned();
    }
    let mut url = String::with_capacity(value.len());
    for c in value.chars() {
        if matches!(
            c,
            '%' | '"' | ' ' | '<' | '>' | '[' | ']' | '^' | '`' | '{' | '}'
        ) {
            let _ = write!(url, "%{:02x}", c as u8);
        } else {
            url.push(c);
        }
    }
    url
}

pub(super) fn is_link(raw: &str) -> bool {
    raw.contains(':')
        && [
            "http://",
            "https://",
            "ftp://",
            "ftps://",
            "mailto:",
            "internal:",
            "external:",
        ]
        .iter()
        .any(|prefix| raw.starts_with(prefix))
}

pub(super) fn encode(raw: &str, row: usize, column: usize) -> Option<(Link, String)> {
    if raw.chars().any(control) {
        return None;
    }
    let internal = raw.starts_with("internal:");
    let external = raw.starts_with("external:");
    let mut url = if internal {
        raw.replace("internal:", "")
    } else if external {
        raw.replace("external:", "").replace('/', "\\")
    } else {
        raw.to_owned()
    };
    let display = url.replace("mailto:", "");
    let location = if internal {
        Some(display.clone())
    } else {
        let (target, anchor) = url.split_once('#').map_or((url.as_str(), None), |(s, t)| {
            (s, Some(if external { t.to_owned() } else { escaped(t) }))
        });
        url = escaped(target);
        let mut chars = url.chars();
        let drive = chars
            .next()
            .is_some_and(|c| c == '_' || c.is_alphanumeric())
            && chars.next() == Some(':');
        if drive || url.starts_with('\\') {
            url.insert_str(0, "file:///");
        } else if url.starts_with(".\\") {
            url.drain(..2);
        }
        anchor
    };
    if url.chars().count() > 255 || location.as_ref().is_some_and(|s| s.chars().count() > 255) {
        return None;
    }
    Some((
        (row, column, if internal { 2 } else { 1 }, url, location),
        display,
    ))
}
