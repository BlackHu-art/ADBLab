//! 应用命令的回执不是退出码。仅判定交付的原文，不决定命令、设备或重试。
use super::installed::diagnostic;

fn denied(text: &str) -> bool {
    let message = text.to_ascii_lowercase();
    [
        "securityexception",
        "java.lang.securityexception",
        "permission denial",
    ]
    .iter()
    .any(|prefix| {
        message.match_indices(prefix).any(|(i, value)| {
            (i == 0 || message[..i].ends_with(char::is_whitespace))
                && message[i + value.len()..].trim_start().starts_with(':')
        })
    }) || (message.contains("android.permission.clear_app_user_data")
        && [
            "does not have permission",
            "permission denied",
            "requires",
            "not granted",
        ]
        .iter()
        .any(|s| message.contains(s)))
}

fn starts_word(line: &str, word: &str) -> bool {
    line.get(..word.len())
        .is_some_and(|prefix| prefix.eq_ignore_ascii_case(word))
        && line[word.len()..].starts_with([' ', '\t', ':', '['])
}

pub(crate) fn failure(line: &str) -> bool {
    let line = line.trim_start_matches([' ', '\t']);
    diagnostic(line)
        || ["failed", "error", "exception", "securityexception"]
            .iter()
            .any(|word| line.eq_ignore_ascii_case(word) || starts_word(line, word))
        || [
            "adb: error:",
            "adb: failed",
            "Status: timeout",
            "Status: failed",
            "Status: error",
            "INSTALL_FAILED_",
            "DELETE_FAILED_",
            "No activities found",
            "** No activities found",
            "** Error:",
            "monkey aborted",
        ]
        .iter()
        .any(|s| line.starts_with(s))
}

/// None 表示旧调用者只交付了业务结果，没有独立的原始输出通道。
pub fn receipt(action: &str, out: &str, err: Option<&str>, target: Option<&str>) -> &'static str {
    let stderr = err.unwrap_or_default();
    if matches!(action, "clear" | "denial") && (denied(out) || denied(stderr)) {
        return "permission";
    }
    let mut confirmed = false;
    let mut payload = false;
    let mut mismatched = false;
    for line in out.lines().chain(stderr.lines()) {
        if failure(line) {
            return "failed";
        }
        if line.contains(['\r', '\0', '\u{85}', '\u{2028}', '\u{2029}']) {
            return "unknown";
        }
        let line = line.trim();
        if line.is_empty() || line.starts_with("* daemon ") {
            continue;
        }
        payload = true;
        if let Some((package, state)) = line
            .strip_prefix("Package ")
            .and_then(|s| s.split_once(" new state: "))
        {
            let matches = match action {
                "enable" => matches!(state, "enabled" | "default"),
                "disable" => matches!(state, "disabled-user" | "disabled"),
                _ => false,
            };
            mismatched |= !matches || target.is_some_and(|id| id != package);
            confirmed = true;
            continue;
        }
        confirmed |= line.eq_ignore_ascii_case("success")
            || match action {
                "force_stop" => line == "stopped",
                "launch" => {
                    line.starts_with("Starting:")
                        || line.starts_with("Warning:")
                        || line == "Status: ok"
                }
                "monkey" => line == "Events injected: 1",
                _ => false,
            };
    }
    if mismatched {
        return "unknown";
    }
    if action == "read"
        || confirmed
        || (!payload && (err.is_none() || matches!(action, "grant" | "revoke" | "force_stop")))
    {
        "ok"
    } else {
        "unknown"
    }
}

#[cfg(test)]
mod tests {
    fn receipt(action: &str, out: &str, err: Option<&str>) -> &'static str {
        super::receipt(action, out, err, None)
    }

    #[test]
    fn status_must_confirm_the_same_package() {
        let reply = "Package org.demo new state: disabled-user";
        assert_eq!(
            super::receipt("disable", reply, Some(""), Some("org.demo")),
            "ok"
        );
        assert_eq!(
            super::receipt("disable", reply, Some(""), Some("other")),
            "unknown"
        );
        assert_eq!(
            receipt("clear", "java.lang.SecurityException : denied", Some("")),
            "permission"
        );
        assert_eq!(
            receipt("launch", "Starting: Intent\nStatus: timeout", Some("")),
            "failed"
        );
    }

    #[test]
    fn a_diagnostic_wins_over_a_success_line_without_matching_inside_labels() {
        assert_eq!(receipt("clear", "Success", Some("Failed")), "failed");
        assert_eq!(
            receipt("install", "Failure [INSTALL_FAILED_INVALID_APK]", Some("")),
            "failed"
        );
        assert_eq!(
            receipt("install", "Performing Streamed Install", Some("")),
            "unknown"
        );
        assert_eq!(receipt("grant", "", Some("")), "ok");
        assert_eq!(receipt("clear", "", Some("")), "unknown");
        assert_eq!(
            receipt(
                "launch",
                "Starting: Intent { pkg=org.demo.error }",
                Some("")
            ),
            "ok"
        );
        assert_eq!(receipt("launch", "Warning: existing task", Some("")), "ok");
        assert_eq!(
            receipt("clear", "java.lang.SecurityException: denied", Some("")),
            "permission"
        );
    }
}
