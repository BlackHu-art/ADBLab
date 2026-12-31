//! 权限展示和写入前的名称检查共享同一条规则；写操作本身仍由设备服务授权。

use super::{Block, Line, is_user, object_header};
use crate::text::{decimal, space, word};
use std::collections::{HashMap, HashSet};

pub type Permissions<'a> = (Vec<&'a str>, Vec<&'a str>, Vec<(&'a str, bool)>);

pub fn permission_name(name: &str) -> bool {
    name.contains('.')
        && name.split('.').all(|part| {
            let mut chars = part.chars();
            chars
                .next()
                .is_some_and(|c| word(c) && decimal(c).is_none())
                && chars.all(|c| word(c) || matches!(c, '$' | '-'))
        })
}

fn runtime_permission(row: &str) -> Option<(&str, bool)> {
    let (name, state) = row.split_once(": granted=")?;
    let value = if let Some((value, rest)) = state.split_once(", flags=[") {
        if rest.strip_suffix(']')?.contains([']', '\r', '\n']) {
            return None;
        }
        value
    } else {
        state
    };
    let granted = match value {
        "true" => true,
        "false" => false,
        _ => return None,
    };
    permission_name(name).then_some((name, granted))
}

/// 共享授权需要唯一的引用、同名对象、应用 ID 和目标用户。不按段落出现的先后选择对象。
fn shared_block<'a, 'b>(
    lines: &'b [Line<'a>],
    reference: &str,
    ids: [Option<&str>; 2],
    user: &str,
) -> Option<Block<'a, 'b>> {
    let (identity, rest) = reference
        .strip_prefix("sharedUser=SharedUserSetting{")?
        .strip_suffix('}')?
        .split_once(' ')?;
    let (name, app_id) = rest.split_once('/')?;
    if identity.is_empty()
        || !identity.bytes().all(|b| b.is_ascii_hexdigit())
        || app_id.is_empty()
        || !app_id.bytes().all(|b| b.is_ascii_digit())
        || ids.iter().flatten().any(|&id| id != app_id)
    {
        return None;
    }
    let mut starts = lines
        .iter()
        .enumerate()
        .filter(|(_, line)| **line == (0, "Shared users:"));
    let rest = &lines[starts.next()?.0 + 1..];
    if starts.next().is_some() {
        return None;
    }
    let entries = &rest[..rest
        .iter()
        .position(|line| line.0 == 0)
        .unwrap_or(rest.len())];
    let mut matched = None;
    for (index, &(depth, text)) in entries.iter().enumerate() {
        if depth != 2 {
            continue;
        }
        if let Some((object, id)) = object_header(text, "SharedUser [")
            && object == name
        {
            if id != identity || matched.is_some() {
                return None;
            }
            matched = Some(index + 1);
        }
    }
    let body = &entries[matched?..];
    let body = &body[..body.iter().position(|row| row.0 <= 2).unwrap_or(body.len())];
    let mut users = 0;
    let mut found_id = false;
    for &(depth, text) in body {
        if depth != 4 {
            continue;
        }
        if is_user(text, Some(user)) {
            users += 1;
        }
        if let Some(id) = text
            .strip_prefix("userId=")
            .or_else(|| text.strip_prefix("appId="))
        {
            if found_id || id != app_id {
                return None;
            }
            found_id = true;
        }
    }
    (users == 1 && found_id).then_some(Block {
        lines: body,
        depth: 4,
        explicit: true,
    })
}

fn sections<'a>(block: &Block<'a, '_>, user: Option<&str>) -> Permissions<'a> {
    let mut declared = Vec::new();
    let mut requested = Vec::new();
    let mut states = HashMap::new();
    let mut runtime = Vec::new();
    let mut seen = HashSet::new();
    let mut selected = false;
    let mut section = "";
    let mut level = 0;
    for &(depth, text) in block.lines {
        if depth <= level {
            section = "";
        }
        if depth == block.depth {
            selected = is_user(text, user);
            if matches!(text, "declared permissions:" | "requested permissions:") {
                section = text;
                level = depth;
            }
        } else if selected && depth == block.depth + 2 && text == "runtime permissions:" {
            section = text;
            level = depth;
        } else if depth == level + 2 {
            match section {
                "requested permissions:"
                    if permission_name(text) && seen.insert((section, text)) =>
                {
                    requested.push(text);
                }
                "declared permissions:" => {
                    if let Some((name, prot)) = text.split_once(": prot=")
                        && !prot.is_empty()
                        && !prot.starts_with(space)
                        && permission_name(name)
                        && seen.insert((section, name))
                    {
                        declared.push(name);
                    }
                }
                "runtime permissions:" => {
                    if let Some((name, value)) = runtime_permission(text) {
                        let state = states.entry(name).or_insert_with(|| {
                            runtime.push((name, value));
                            Some(value)
                        });
                        if *state != Some(value) {
                            *state = None;
                        }
                    }
                }
                _ => {}
            }
        }
    }
    // 按首次出现顺序发布；之后即使再次报出原状态，也不能挽救矛盾的授权记录。
    runtime.retain(|(name, _)| states[name].is_some());
    (declared, requested, runtime)
}

pub(super) fn parse<'a>(
    block: &Block<'a, '_>,
    lines: &[Line<'a>],
    user: Option<&str>,
    reference: Option<&str>,
    ids: [Option<&str>; 2],
) -> Permissions<'a> {
    let mut result = sections(block, user);
    if let Some(reference) = reference {
        result.2 = user
            .and_then(|id| shared_block(lines, reference, ids, id))
            .map(|shared| sections(&shared, user).2)
            .unwrap_or_default();
    }
    result
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_unambiguous_states_are_published() {
        let raw = "Package [a.b] (a):\n    userId=12\n    User 10:\n      runtime permissions:\n        a.b: granted=true\n        a.b: granted=false\n        a.b: granted=true\n        a.读取: granted=false, flags=[ OK ]";
        let result = super::super::parse(raw, Some("a.b"), Some("10"), true);
        assert!(result.user_present);
        assert_eq!(result.permissions.unwrap().2, [("a.读取", false)]);
        assert!(!permission_name("app.９wrong"));
    }
}
