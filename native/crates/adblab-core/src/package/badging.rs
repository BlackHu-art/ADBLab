//! AAPT2 的 badging 记录按行归属。只有唯一包声明能提供版本和构建字段。

use super::installed::package_name;

pub type Badging<'a> = ([&'a str; 9], usize, Vec<&'a str>, Vec<&'a str>);

/// 只把字段边界的单引号作为终止符，允许标签或版本中出现撇号。
fn quoted(raw: &str, field: bool) -> Option<(&str, &str)> {
    let text = raw.strip_prefix('\'')?;
    let (last, _) = text.match_indices('\'').find(|(idx, _)| {
        let rest = &text[idx + 1..];
        if text[..*idx]
            .bytes()
            .rev()
            .take_while(|&b| b == b'\\')
            .count()
            % 2
            != 0
        {
            return false;
        }
        if rest.is_empty() || !rest.starts_with([' ', '\t']) {
            return rest.is_empty();
        }
        // 标签内可出现「Kids' edition」。属性值后须接下一个键，ABI 列表只要求空白。
        !field
            || rest
                .split_ascii_whitespace()
                .next()
                .is_some_and(|key| key.contains('='))
    })?;
    Some((&text[..last], text[last + 1..].trim_start()))
}

fn fields(mut rest: &str) -> impl Iterator<Item = (&str, &str)> {
    std::iter::from_fn(move || {
        let (name, value) = rest.split_once('=')?;
        let (value, tail) = quoted(value, true)?;
        rest = tail;
        Some((name, value))
    })
}

pub fn badging(raw: &str) -> Option<Badging<'_>> {
    let mut package = None;
    let mut label = None;
    let mut attrs = ["N/A"; 9];
    let mut permissions = 0;
    let mut features = Vec::new();
    let mut architectures = Vec::new();
    for line in raw.lines() {
        let Some((key, value)) = line.trim().split_once(':') else {
            continue;
        };
        let value = value.trim_start();
        match key {
            "package" => {
                if package.is_some() {
                    return None;
                }
                let mut header = fields(value);
                let ("name", name) = header.next()? else {
                    return None;
                };
                if !package_name(name) {
                    return None;
                }
                package = Some(name);
                for (k, v) in header {
                    match k {
                        "versionName" => attrs[1] = v,
                        "versionCode" => attrs[2] = v,
                        "compileSdkVersion" => attrs[5] = v,
                        "platformBuildVersionName" => attrs[6] = v,
                        _ => {}
                    }
                }
            }
            "sdkVersion" | "targetSdkVersion" => {
                if let Some((version, _)) = quoted(value, false) {
                    attrs[if key == "sdkVersion" { 3 } else { 4 }] = version;
                }
            }
            "application" => {
                if let Some((_, icon)) = fields(value).find(|&(k, _)| k == "icon") {
                    attrs[8] = icon;
                }
            }
            "uses-permission" | "uses-feature" | "uses-feature-not-required" => {
                if let Some(("name", name)) = fields(value).next() {
                    if key == "uses-permission" {
                        permissions += 1;
                    } else {
                        features.push(name);
                    }
                }
            }
            "native-code" => {
                let mut list = value;
                while let Some((abi, tail)) = quoted(list, false) {
                    if !abi.trim().is_empty() {
                        architectures.push(abi.trim());
                    }
                    list = tail;
                }
            }
            _ if (key == "application-label" || key.starts_with("application-label-"))
                && label.is_none() =>
            {
                label = value.strip_prefix('\'').and_then(|v| v.strip_suffix('\''));
            }
            _ => {}
        }
    }
    attrs[0] = package?;
    attrs[7] = label.unwrap_or("N/A");
    Some((attrs, permissions, features, architectures))
}

#[cfg(test)]
mod tests {
    use super::badging;
    #[test]
    fn warnings_cannot_supply_package_fields() {
        let valid = "warning: versionName='wrong'\npackage: name='app' versionCode='4' versionName='one two'\napplication-label-en:'D's app'";
        let (attrs, _, _, _) = badging(valid).unwrap();
        assert_eq!(&attrs[..3], ["app", "one two", "4"]);
        assert_eq!(attrs[7], "D's app");
        assert!(badging(&format!("{valid}\npackage: name='bad..id'")).is_none());
    }
}
