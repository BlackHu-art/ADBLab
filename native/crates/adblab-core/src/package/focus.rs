//! 只从系统明确标记的前台字段取组件。正等级是命中，零为缺失，负等级表示同级冲突。

use super::installed::package_name;

fn component(text: &str) -> Option<&str> {
    let (name, activity) = text.split_once('/')?;
    (name.len() <= 255
        && name.contains('.')
        && package_name(name)
        && !activity.is_empty()
        && !activity.contains(['/', '{', '}', '=']))
    .then_some(name)
}

fn user_id(value: &str) -> Option<u32> {
    (value.bytes().all(|b| b.is_ascii_digit())).then(|| value.parse().ok())?
}

/// 完整窗口限定为句柄、可选用户和组件。不能在标题或附件内再寻找第二个候选。
fn window(value: &str) -> Option<(&str, Option<u32>)> {
    let body = value.strip_prefix("Window{")?.strip_suffix('}')?;
    if body.contains(['{', '}']) {
        return None;
    }
    let mut parts = body.split_ascii_whitespace();
    let handle = parts.next()?;
    let mut name = parts.next()?;
    let user = if let Some(component) = parts.next() {
        let id = user_id(name.strip_prefix('u')?)?;
        name = component;
        Some(id)
    } else if let Some(value) = handle.strip_prefix('u') {
        Some(user_id(value)?)
    } else {
        None
    };
    let (package, activity) = name.split_once('/')?;
    (parts.next().is_none() && !package.is_empty() && !activity.is_empty()).then_some((name, user))
}

fn record(text: &str) -> Option<(&str, Option<u32>)> {
    if text.starts_with("Window{") {
        let (token, user) = window(text.split_inclusive('}').next()?)?;
        return Some((component(token)?, user));
    }
    let mut user = None;
    for key in ["ActivityRecord{", "ComponentInfo{"] {
        if let Some(payload) = text.strip_prefix(key) {
            let (body, _) = payload.split_once('}')?;
            let mut found = None;
            for token in body.split_ascii_whitespace() {
                if let Some(pkg) = component(token) {
                    if found.replace(pkg).is_some() {
                        return None;
                    }
                } else if let Some(id) = token.strip_prefix('u') {
                    if user.replace(user_id(id)?).is_some() {
                        return None;
                    }
                }
            }
            return Some((found?, user));
        }
    }
    Some((component(text.split_ascii_whitespace().next()?)?, None))
}

fn evidence(line: &str, window_only: bool) -> Option<(i8, &str, Option<u32>)> {
    let text = line.trim_start();
    if window_only {
        // MobilePerf 必须精确匹配 gfxinfo 窗口，不能用同包另一 Activity 或历史任务补位。
        let tail = text
            .strip_prefix("mCurrentFocus")?
            .trim_start()
            .strip_prefix('=')?;
        let (name, user) = window(tail.trim())?;
        return Some((6, name, user));
    }
    if text
        .split_ascii_whitespace()
        .any(|part| part == "visible=false")
    {
        return None;
    }
    for (key, rank) in [
        ("mCurrentFocus", 6),
        ("topResumedActivity", 5),
        ("mResumedActivity", 3),
        ("mFocusedApp", 2),
    ] {
        if let Some(tail) = text.strip_prefix(key)
            && tail.starts_with(['=', ':', ' ', '\t'])
        {
            let (name, user) = record(tail.trim_start_matches(['=', ':', ' ', '\t']))?;
            return Some((rank, name, user));
        }
    }
    if let Some(tail) = text.strip_prefix("ACTIVITY")
        && tail.starts_with([' ', '\t'])
    {
        let mut parts = tail.split_ascii_whitespace();
        let first = parts.next()?;
        // 旧的活动转储允许在组件前出现 Sys2038: 一类前缀，后续参数不提供包名。
        let token = if first.ends_with(':') {
            parts.next()?
        } else {
            first
        };
        return Some((1, component(token)?, None));
    }
    if !text.starts_with("taskId=") && !text.starts_with("visible=true") {
        return None;
    }
    let (mut visible, mut name, mut user) = (false, None, None);
    for token in text.split_ascii_whitespace() {
        if token == "visible=true" {
            visible = true;
        } else if let Some(value) = token.strip_prefix("topActivity=ComponentInfo{") {
            if name.replace(component(value.strip_suffix('}')?)?).is_some() {
                return None;
            }
        } else if let Some(value) = token.strip_prefix("userId=")
            && user.replace(user_id(value)?).is_some()
        {
            return None;
        }
    }
    visible.then_some((4, name?, user))
}

pub fn focus(raw: &str, window_only: bool) -> (i8, &str) {
    let mut rank = 0_i8;
    let mut selected = ("", None);
    for (level, package, user) in raw.lines().filter_map(|line| evidence(line, window_only)) {
        if level > rank.abs() {
            rank = level;
            selected = (package, user);
        } else if level == rank.abs() && selected != (package, user) {
            rank = -level;
        }
    }
    (rank, if rank > 0 { selected.0 } else { "" })
}

#[cfg(test)]
mod tests {
    fn focus(raw: &str) -> (i8, &str) {
        super::focus(raw, false)
    }

    #[test]
    fn ambiguity_requires_stronger_evidence() {
        let two = "mCurrentFocus=Window{a u10 org.app/.A}\nmCurrentFocus=Window{b u0 org.app/.A}";
        assert_eq!(focus(two), (-6, ""));
        assert_eq!(focus(&format!("{two}\nACTIVITY org.old/.A")), (-6, ""));
        assert_eq!(
            focus("mFocusedApp=org.old/.A\nmCurrentFocus=org.active/.A"),
            (6, "org.active")
        );
        assert_eq!(
            focus("visible=false topActivity=ComponentInfo{org.old/.A}"),
            (0, "")
        );
        assert_eq!(
            focus("ACTIVITY Sys2038: org.live/.A extras={org.other/.B}"),
            (1, "org.live")
        );
    }
}
