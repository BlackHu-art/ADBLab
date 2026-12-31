//! 一次用户清单的两段只读投影。查询、取消和用户绑定均由调用者负责。

use std::collections::HashSet;

pub(super) fn package_name(text: &str) -> bool {
    !text.is_empty()
        && text
            .split('.')
            .all(|s| !s.is_empty() && s.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_'))
}

fn installed_name(text: &str) -> bool {
    text == "android" || (text.len() <= 255 && text.contains('.') && package_name(text))
}

fn after<'a>(text: &'a str, key: &str) -> Option<&'a str> {
    let (head, tail) = text.split_at_checked(key.len())?;
    head.eq_ignore_ascii_case(key).then_some(tail)
}

/// 部分旧 shell 在退出码为零时仍夹带失败行。只识别行首，保留路径及标签中的同名文字。
pub(super) fn diagnostic(raw: &str) -> bool {
    let s = raw.trim_start_matches([' ', '\t']);
    let boundary = |key| {
        after(s, key).is_some_and(|tail| tail.is_empty() || tail.starts_with([' ', '\t', ':', '[']))
    };
    let colon = |tail: &str| tail.trim_start_matches([' ', '\t']).starts_with(':');
    match s.as_bytes().first().map(u8::to_ascii_lowercase) {
        Some(b'p') => {
            boundary("permission denied")
                || after(s, "permission denial").is_some_and(colon)
                || after(s, "pm:").is_some()
        }
        Some(b'e') => {
            after(s, "error:").is_some() || after(s, "exception occurred while executing").is_some()
        }
        Some(b'f') => boundary("failure"),
        Some(b's') => after(s, "security")
            .and_then(|t| after(t.trim_start_matches([' ', '\t']), "exception"))
            .is_some_and(colon),
        Some(b'j') => after(s, "java.")
            .and_then(|v| v.split_once(':'))
            .is_some_and(|(name, _)| {
                name.len() > 9
                    && name
                        .get(name.len() - 9..)
                        .is_some_and(|tail| tail.eq_ignore_ascii_case("Exception"))
                    && name
                        .bytes()
                        .all(|b| b.is_ascii_alphanumeric() || b"._".contains(&b))
            }),
        Some(b'u') => after(s, "unable to find package:").is_some(),
        Some(b'c') => after(s, "cmd:").is_some(),
        Some(b'/') => after(s, "/system/bin/sh:").is_some(),
        _ => false,
    }
}

fn field(line: &str) -> Option<&str> {
    // 只允许 LF 与 CRLF 分行，禁止诊断正文中意外的分隔字符生成另一条可操作记录。
    if super::reply::failure(line)
        || line.bytes().any(|b| b < 32 && b != b'\t')
        || (!line.is_ascii() && line.contains(['\u{85}', '\u{2028}', '\u{2029}']))
    {
        return None;
    }
    let text = line.trim();
    Some(text.strip_prefix("package:").unwrap_or(text).trim())
}

pub struct Installed(Vec<(String, &'static str)>);
pub type Row<'a> = (String, &'a str, &'static str, &'static str);

impl Installed {
    /// 普通包名清单保留单段名称及顺序。普通坏记录可忽略，诊断行不能变成安装证据。
    pub fn names(raw: &str) -> Option<Vec<&str>> {
        let mut names = Vec::with_capacity((raw.len() / 32).min(4096));
        for line in raw.lines() {
            field(line)?;
            if let Some(name) = line
                .strip_prefix("package:")
                .filter(|name| package_name(name))
            {
                names.push(name);
            }
        }
        Some(names)
    }

    /// 全部路径通过后才能开始拉取。前缀只消耗一次，保留文件名里的冒号、等号和空格。
    pub fn paths(raw: &str) -> Option<Vec<&str>> {
        let mut paths = Vec::new();
        let mut files = HashSet::new();
        for line in raw.lines().filter(|s| !s.is_empty()) {
            field(line)?;
            let path = line.strip_prefix("package:")?;
            let relative = path.strip_prefix('/')?;
            let file = relative.rsplit('/').next()?;
            if relative.split('/').any(|p| matches!(p, "" | "." | ".."))
                || path.contains(['\\', '\t'])
                || !file
                    .get(file.len().checked_sub(4)?..)?
                    .eq_ignore_ascii_case(".apk")
                || !files.insert(file.to_owned())
            {
                return None;
            }
            paths.push(path);
        }
        Some(paths)
    }

    pub fn scan(raw: &str) -> Option<Self> {
        let mut rows = Vec::with_capacity((raw.len() / 64).min(4096));
        for line in raw.lines() {
            let text = field(line)?;
            let (path, name) = match text.rsplit_once('=') {
                Some((p, name)) if p.starts_with('/') => (p, name.trim()),
                Some(_) => continue,
                None => ("", text),
            };
            if !installed_name(name) {
                continue;
            }
            let kind = if path.contains("/data/app/") {
                "User"
            } else if path.contains("/system/") {
                "System"
            } else if path.contains("/vendor/") {
                "Vendor"
            } else {
                "Other"
            };
            rows.push((name.to_owned(), kind));
        }
        (!rows.is_empty() || raw.trim().is_empty()).then_some(Self(rows))
    }

    pub fn finish(&self, raw: &str) -> Option<Vec<Row<'_>>> {
        let mut disabled = HashSet::new();
        for line in raw.lines() {
            let name = field(line)?;
            if line.trim().is_empty() {
                continue;
            }
            if !installed_name(name) {
                return None;
            }
            disabled.insert(name);
        }
        Some(
            self.0
                .iter()
                .map(|(name, kind)| {
                    let mut label = name
                        .rsplit('.')
                        .next()
                        .unwrap_or_default()
                        .replace('_', " ");
                    label.make_ascii_lowercase();
                    if let Some(first) = label.get_mut(..1) {
                        first.make_ascii_uppercase();
                    }
                    let state = if disabled.contains(name.as_str()) {
                        "Disabled"
                    } else {
                        "Enabled"
                    };
                    (label, name.as_str(), state, *kind)
                })
                .collect(),
        )
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn both_replies_must_be_complete() {
        let main = "package:/data/app/Error: a==/base.apk=com.My_APP\r\nandroid";
        let pending = Installed::scan(main).unwrap();
        let rows = pending.finish("package:com.My_APP").unwrap();
        assert_eq!(rows[0], ("My app".into(), "com.My_APP", "Disabled", "User"));
        assert_eq!(rows[1].0, "Android");
        for notice in [
            "Permission denied",
            "java.lang.SecurityException: failed",
            "FAILURE [x]",
            "/system/bin/sh: denied",
            "\u{b}",
        ] {
            assert!(Installed::scan(&format!("{main}\n{notice}")).is_none());
            assert!(pending.finish(notice).is_none());
        }
        assert!(pending.finish("package:").is_none());
        assert!(Installed::scan("").unwrap().finish("").unwrap().is_empty());
    }
}
