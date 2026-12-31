//! 对一份 dumpsys package 只定界一次。摘要借用本轮响应，不保存设备、用户选择或原文。

mod permissions;

use crate::text::{decimal, space};
pub use permissions::{Permissions, permission_name};

type Line<'a> = (usize, &'a str);

#[derive(Default)]
pub struct Snapshot<'a> {
    pub status: &'static str,
    pub label: &'a str,
    pub path: Option<&'a str>,
    pub version: &'a str,
    pub code: &'a str,
    // 性能采样要求字段只出现一次。应用详情仍可显示一致的重复值。
    pub metadata: (&'a str, Option<u128>),
    pub min_sdk: &'a str,
    pub target_sdk: &'a str,
    pub installed: &'a str,
    pub uid: &'a str,
    pub user_present: bool,
    pub permissions: Option<Permissions<'a>>,
}

impl<'a> Snapshot<'a> {
    /// 应用详情及 Monkey 沿用首词，性能元数据保留完整的版本文本。
    pub fn version_word(&self) -> &'a str {
        self.version.split(space).next().unwrap_or_default()
    }
}

struct Block<'a, 'b> {
    lines: &'b [Line<'a>],
    depth: usize,
    explicit: bool,
}

fn object_header<'a>(text: &'a str, prefix: &str) -> Option<(&'a str, &'a str)> {
    let (name, suffix) = text.strip_prefix(prefix)?.split_once("] (")?;
    let id = suffix.strip_suffix("):")?;
    (!name.is_empty()
        && name
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"._".contains(&b))
        && !id.is_empty()
        && !id.contains(['(', ')', '\r']))
    .then_some((name, id))
}

fn looks_like_package(text: &str) -> bool {
    text.trim_start_matches('\t')
        .strip_prefix("Package")
        .is_some_and(|tail| tail.trim_start().starts_with('['))
}

fn package_field(text: &str) -> bool {
    [
        "userId=",
        "appId=",
        "versionCode=",
        "versionName=",
        "codePath=",
        "sharedUser=",
    ]
    .iter()
    .any(|prefix| text.starts_with(prefix))
}

/// 按调用者实际发送的标记拆分响应。仅返回闭合片段；错序结束标记不能关闭别的包。
pub fn sections(raw: &str, markers: &[(String, String)]) -> Vec<(usize, String)> {
    let mut tokens = std::collections::HashMap::with_capacity(markers.len() * 2);
    for (index, (begin, end)) in markers.iter().enumerate() {
        tokens.insert(begin.as_str(), (index, true));
        tokens.insert(end.as_str(), (index, false));
    }
    let mut complete = Vec::with_capacity(markers.len());
    let mut index = None;
    let mut body = String::new();
    for line in raw.split('\n') {
        let line = line.strip_suffix('\r').unwrap_or(line);
        match tokens.get(line.trim_matches(space)) {
            Some(&(i, true)) => {
                index = Some(i);
                body.clear();
            }
            Some(&(i, false)) if index == Some(i) => {
                body.pop();
                complete.push((i, std::mem::take(&mut body)));
                index = None;
            }
            None if index.is_some() => {
                body.push_str(line);
                body.push('\n');
            }
            _ => {}
        }
    }
    complete
}

fn collect_lines(raw: &str) -> Result<Vec<Line<'_>>, &'static str> {
    let mut lines = Vec::with_capacity((raw.len() / 64).min(2048));
    // 不用通用 splitlines。权限名中的控制字符不能产生另一条合法权限。
    for raw_line in raw.split('\n') {
        let line = raw_line.strip_suffix('\r').unwrap_or(raw_line);
        let text = line.trim_start_matches(' ');
        if text.trim().is_empty() {
            continue;
        }
        let check = text.trim_start_matches('\t');
        if check.starts_with("Unable to find package:")
            || check.starts_with("Permission denied")
            || check.starts_with("Permission Denial:")
            || check.starts_with("Error:")
            || check.starts_with("SecurityException:")
            || check.starts_with("Exception occurred while executing")
        {
            return Err("diagnostic");
        }
        lines.push((line.len() - text.len(), text));
    }
    // 裸字段摘录也可能被命令层去掉开头缩进。两侧都须有包级字段证明，
    // User、metadata 等父节点下的值不得提升为包字段。
    if let [first, body @ ..] = &mut lines[..]
        && first.0 == 0
        && package_field(first.1)
        && let Some(depth @ (2 | 4)) = body.iter().map(|r| r.0).min()
        && body.iter().any(|&(d, t)| d == depth && package_field(t))
    {
        first.0 = depth;
    }
    Ok(lines)
}

fn active<'a, 'b>(
    lines: &'b [Line<'a>],
    expected: Option<&str>,
) -> Result<Block<'a, 'b>, &'static str> {
    let mut sections = lines
        .iter()
        .enumerate()
        .filter(|(_, line)| **line == (0, "Packages:"));
    let start = sections.next().map(|(i, _)| i + 1);
    if sections.next().is_some() {
        return Err("conflict");
    }
    let rows = &lines[start.unwrap_or(0)..];
    let &(indent, first) = rows.first().ok_or("incomplete")?;
    if start.is_none() && !looks_like_package(first) {
        // 旧设备的无头摘录只提供字段。结构损坏、异包或隐藏区不能降级为裸摘录。
        if rows.iter().any(|(_, t)| {
            let t = t.trim_start_matches('\t');
            looks_like_package(t)
                || t.starts_with("Hidden system packages:")
                || t.starts_with("Shared users:")
                || t.strip_prefix("Packages")
                    .is_some_and(|s| s.trim_start().starts_with(':'))
        }) {
            return Err("incomplete");
        }
        let depth = rows.iter().map(|r| r.0).min().unwrap_or_default();
        return Ok(Block {
            lines: rows,
            depth,
            explicit: false,
        });
    }
    // 有完整 Packages 标题时，命令层不会剥掉下一行的缩进。同级行已离开活动列表。
    if start.is_some() && indent == 0 {
        return Err("incomplete");
    }
    let (name, _) = object_header(first, "Package [").ok_or("incomplete")?;
    if expected.is_some_and(|pkg| name != pkg) {
        return Err("foreign");
    }
    let mut body = &rows[1..];
    let mut depth = usize::MAX;
    for (i, &(level, text)) in body.iter().enumerate() {
        if looks_like_package(text) {
            return Err("conflict");
        }
        if level <= indent {
            // 不采纳同级小节的字段，仍要拒绝本活动列表内稍后出现的第二个包。
            if start.is_some()
                && body[i..]
                    .iter()
                    .take_while(|(d, _)| *d > 0)
                    .any(|(_, t)| looks_like_package(t))
            {
                return Err("conflict");
            }
            body = &body[..i];
            break;
        }
        depth = depth.min(level);
    }
    // 命令层可移除整个摘录首行的两个空格。只能由明确的包字段恢复正文层级。
    let trimmed = start.is_none()
        && indent == 0
        && depth == 4
        && body.iter().any(|&(d, t)| d == 4 && package_field(t));
    if !body.is_empty() && depth != indent + 2 && !trimmed {
        return Err("incomplete");
    }
    Ok(Block {
        lines: body,
        depth: if trimmed { 4 } else { indent + 2 },
        explicit: true,
    })
}

fn is_user(line: &str, user: Option<&str>) -> bool {
    let Some((id, tail)) = line.strip_prefix("User ").and_then(|s| s.split_once(':')) else {
        return false;
    };
    Some(id) == user && (tail.is_empty() || tail.starts_with(' '))
}

fn digits(raw: &str) -> bool {
    !raw.is_empty() && raw.chars().all(|c| decimal(c).is_some())
}

fn date(input: &str) -> &str {
    let mut chars = input.char_indices();
    for i in 0..10 {
        let Some((_, c)) = chars.next() else {
            return "";
        };
        if if i == 4 || i == 7 {
            c != '-'
        } else {
            decimal(c).is_none()
        } {
            return "";
        }
    }
    &input[..chars.next().map_or(input.len(), |(offset, _)| offset)]
}

/// 同一数值重复打印仍然唯一；不同或损坏的值不能由后一行覆盖。
fn record<'a>(field: &mut Option<&'a str>, value: &'a str) {
    *field = Some(if field.is_none_or(|seen| seen == value) {
        value
    } else {
        ""
    });
}

pub fn parse<'a>(
    raw: &'a str,
    expected: Option<&str>,
    user: Option<&str>,
    include_permissions: bool,
) -> Snapshot<'a> {
    let mut result = Snapshot::default();
    let lines = match collect_lines(raw) {
        Ok(lines) => lines,
        Err(status) => return Snapshot { status, ..result },
    };
    let block = match active(&lines, expected) {
        Ok(block) => block,
        Err(status) => return Snapshot { status, ..result },
    };
    result.status = if block.explicit { "active" } else { "excerpt" };
    let mut uid = None;
    let mut app_id = None;
    let mut version = None;
    let mut code = None;
    let mut selected = false;
    let mut count = 0;
    let mut user_date = None;
    let mut shared = None;
    for &(depth, text) in block.lines {
        if depth != block.depth {
            if selected
                && depth == block.depth + 2
                && let Some(v) = text.strip_prefix("firstInstallTime=")
            {
                record(&mut user_date, date(v));
            }
            continue;
        }
        selected = is_user(text, user);
        if selected {
            count += 1;
        } else if let Some(v) = text.strip_prefix("versionName=") {
            result.metadata.0 = if version.is_none() { v } else { "" };
            record(&mut version, v);
        } else if let Some(v) = text.strip_prefix("codePath=") {
            result.path.get_or_insert(v);
        } else if let Some(v) = text.strip_prefix("firstInstallTime=") {
            if result.installed.is_empty() {
                result.installed = date(v);
            }
        } else if let Some(v) = text
            .strip_prefix("nonLocalizedLabel=")
            .or_else(|| text.strip_prefix("nonLocalizedLabel:"))
        {
            let label = v.trim_matches(space);
            if result.label.is_empty() && label.chars().nth(1).is_some() && !label.contains('\r') {
                result.label = label;
            }
        } else if text.starts_with("userId=") || text.starts_with("appId=") {
            let (key, rest) = text.split_once('=').unwrap_or_default();
            let token = rest.split(space).next().unwrap_or_default();
            let value = if token.is_ascii() && digits(token) {
                token
            } else {
                ""
            };
            record(
                if key == "userId" {
                    &mut uid
                } else {
                    &mut app_id
                },
                value,
            );
        } else if text.starts_with("sharedUser=") {
            shared = Some(if shared.is_some() { "" } else { text });
        } else if text.starts_with("versionCode=")
            || text.starts_with("targetSdk=")
            || text.starts_with("minSdk=")
        {
            for token in text.split(space) {
                let Some((key, value)) = token.split_once('=') else {
                    continue;
                };
                match key {
                    "versionCode" => {
                        let valid = digits(value);
                        result.metadata.1 =
                            (valid && code.is_none() && value.chars().count() <= 20).then(|| {
                                value.chars().fold(0u128, |n, c| {
                                    n * 10 + u128::from(decimal(c).unwrap_or_default())
                                })
                            });
                        record(&mut code, if valid { value } else { "" });
                    }
                    "minSdk" if digits(value) && result.min_sdk.is_empty() => {
                        result.min_sdk = value
                    }
                    "targetSdk" if digits(value) && result.target_sdk.is_empty() => {
                        result.target_sdk = value
                    }
                    _ => {}
                }
            }
        }
    }
    result.code = code.unwrap_or_default();
    result.version = version.unwrap_or_default();
    result.user_present = count == 1;
    if result.user_present
        && let Some(value) = user_date.filter(|s| !s.is_empty())
    {
        result.installed = value;
    }
    // appId 只能佐证，不能推导工作资料的 UID。
    result.uid = uid
        .filter(|&id| app_id.is_none_or(|value| id == value))
        .filter(|_| !raw.contains("Permission denied") && !raw.contains("Unable to find package:"))
        .unwrap_or_default();
    if include_permissions && block.explicit {
        let bound = user.filter(|_| result.user_present);
        result.permissions = Some(permissions::parse(
            &block,
            &lines,
            bound,
            shared,
            [uid, app_id],
        ));
    }
    result
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sections_require_a_closing_marker_for_the_current_package() {
        let markers = [("A".into(), "a".into()), ("B".into(), "b".into())];
        let raw = "A\nold\nA\nfirst \r\nb\n\nlast\na\nB\nb\nA\nmissing";
        assert_eq!(
            sections(raw, &markers),
            [(0, "first \n\nlast".into()), (1, String::new())]
        );
    }

    #[test]
    fn hidden_duplicate_and_damaged_headers_never_supply_fields() {
        let pkg = "org.example";
        let header = "  Package [org.example] (a):\n    userId=123 gids=[5]\n    versionCode=7\n";
        for raw in [
            format!("Hidden system packages:\n{header}"),
            format!("Packages:\n{header}{header}"),
            format!("Packages:\n{header}").replace("org.example", "org.other"),
            "Package  [org.other] (a):\nuserId=123\nversionCode=7".to_owned(),
            "Permission denied\nuserId=123\nversionCode=7".to_owned(),
        ] {
            let result = parse(&raw, Some(pkg), None, true);
            assert_eq!((result.code, result.uid), ("", ""));
            assert!(result.permissions.is_none());
        }
        let raw = format!("Hidden system packages:\n{header}Packages:\n{header}");
        let result = parse(&raw, Some(pkg), None, false);
        assert_eq!(
            (result.status, result.code, result.uid),
            ("active", "7", "123")
        );
    }

    #[test]
    fn user_and_application_ids_are_not_interchangeable() {
        for (raw, expected) in [
            ("userId=123\nuserId=123", "123"),
            ("appId=123", ""),
            ("userId=123\nappId=7", ""),
            ("userId=123\nuserId=123bad", ""),
            ("User 10:\n  userId=123", ""),
        ] {
            assert_eq!(parse(raw, None, None, false).uid, expected);
        }
    }
}
