//! 只按 Android 和 BusyBox 的 ps 表头拆列。用户选择和候选唯一性由调用方判定。

use std::collections::{HashMap, HashSet};

/// 用户、PID、PPID、状态和完整进程名，保留输入顺序及同名的所有候选。
pub type Row<'a> = (&'a str, u32, u32, String, &'a str);

struct Columns {
    pid: usize,
    uid: usize,
    parent: Option<usize>,
    state: Option<usize>,
    name: usize,
    legacy_state: bool,
    busybox: bool,
}

impl Columns {
    fn parse(header: &str) -> Option<Self> {
        let fields: Vec<_> = header.split_ascii_whitespace().take(65).collect();
        if header.contains('\0')
            || !(3..=64).contains(&fields.len())
            || !matches!(
                *fields.last()?,
                "NAME" | "ARGS" | "COMMAND" | "CMD" | "COMM" | "CMDLINE"
            )
        {
            return None;
        }
        let mut pid = None;
        let mut uid = None;
        let mut parent = None;
        let mut state = None;
        let name = fields.len() - 1;
        for (i, field) in fields[..name].iter().enumerate() {
            let at = match *field {
                "PID" => &mut pid,
                "UID" | "USER" => &mut uid,
                "PPID" => &mut parent,
                "S" | "STAT" | "STATE" => &mut state,
                "NAME" | "ARGS" | "COMMAND" | "CMD" | "COMM" | "CMDLINE" => return None,
                _ => continue,
            };
            if at.replace(i).is_some() {
                return None;
            }
        }
        Some(Self {
            pid: pid?,
            uid: uid?,
            parent,
            state,
            name,
            legacy_state: state.is_none() && matches!(fields[name - 1], "PC" | "ADDR"),
            busybox: fields.ends_with(&["STAT", "COMMAND"]),
        })
    }
}

fn number(field: &str) -> Option<u32> {
    if !field.as_bytes().first()?.is_ascii_digit() {
        return None;
    }
    u32::try_from(field.parse::<i32>().ok()?).ok()
}

/// 不把截断或坏行丢掉再判断唯一进程。错误只返回行号，避免附带设备输出。
pub fn rows<'a>(raw: &'a str, names: Option<&[String]>) -> Result<Vec<Row<'a>>, usize> {
    parse(raw, names, |_, _, _| {})
}

/// 只将命中行和冲突 PID 交给采样方。身份借用本轮原文，不复制未选中的状态或跨轮缓存。
pub fn candidates<'a>(raw: &'a str, names: &[String]) -> Result<(Vec<Row<'a>>, Vec<u32>), usize> {
    let mut seen = Vec::with_capacity((raw.len() / 48).min(4096));
    let selected = parse(raw, Some(names), |pid, uid, name| {
        seen.push((pid, uid, name))
    })?;
    let mut conflicts = Vec::new();
    match selected.as_slice() {
        [] => {}
        [(uid, pid, _, _, name)] => {
            if seen
                .iter()
                .any(|&(id, user, cmd)| id == *pid && (user, cmd) != (*uid, *name))
            {
                conflicts.push(*pid);
            }
        }
        _ => {
            let wanted: HashMap<_, _> = selected.iter().map(|r| (r.1, (r.0, r.4))).collect();
            for (pid, uid, name) in seen {
                if wanted.get(&pid).is_some_and(|owner| *owner != (uid, name)) {
                    conflicts.push(pid);
                }
            }
            conflicts.sort_unstable();
            conflicts.dedup();
        }
    }
    Ok((selected, conflicts))
}

fn parse<'a>(
    raw: &'a str,
    names: Option<&[String]>,
    mut observe: impl FnMut(u32, &'a str, &'a str),
) -> Result<Vec<Row<'a>>, usize> {
    let mut lines = raw
        .lines()
        .enumerate()
        .filter(|(_, line)| !line.trim_ascii().is_empty());
    let (i, header) = lines.next().ok_or(1_usize)?;
    let cols = Columns::parse(header).ok_or(i + 1)?;
    let mut values = Vec::with_capacity(cols.name + 3);
    let mut matches = Vec::new();
    // 单目标和少量子进程直接比较，较大的目标集只在本轮建一次索引。
    let index: Option<HashSet<_>> = names
        .filter(|targets| targets.len() >= 16)
        .map(|targets| targets.iter().map(String::as_str).collect());
    let wanted = |name: &str| match &index {
        Some(set) => set.contains(name),
        None => names.is_none_or(|targets| targets.iter().any(|target| target == name)),
    };
    for (index, line) in lines {
        let error = index + 1;
        values.clear();
        values.extend(line.split_ascii_whitespace().take(cols.name + 3));
        if values.len() <= cols.name || line.contains('\0') {
            return Err(error);
        }
        let pid = number(values[cols.pid]).filter(|n| *n != 0).ok_or(error)?;
        let parent = match cols.parent {
            Some(pos) => number(values[pos]).ok_or(error)?,
            None => 0,
        };
        let mut command = cols.name;
        let mut status = cols.state.map_or("", |pos| values[pos]);
        // 旧版 toolbox 的表头省略了 PC 后的状态列，BusyBox 则会把优先级标记另占一格。
        if cols.legacy_state
            && values.len() > command + 1
            && values[command].len() == 1
            && "RSDTtXZIKWP".contains(values[command])
        {
            status = values[command];
            command += 1;
        }
        if status
            .as_bytes()
            .split_first()
            .is_some_and(|(code, modifiers)| {
                !b"RSDTtXZIKWPx?".contains(code)
                    || !modifiers.iter().all(|ch| b"<NLsl+W".contains(ch))
            })
        {
            return Err(error);
        }
        let extra_state =
            cols.busybox && matches!(values[command], "N" | "<") && values.len() > command + 1;
        if extra_state {
            command += 1;
        }
        let mut name = values[command];
        if cols.busybox && name.starts_with('{') && name.ends_with('}') {
            name = values.get(command + 1).ok_or(error)?;
        }
        observe(pid, values[cols.uid], name);
        if !wanted(name) {
            continue;
        }
        let mut state = status.to_owned();
        if extra_state {
            state.push(' ');
            state.push_str(values[cols.name]);
        }
        matches.push((values[cols.uid], pid, parent, state, name));
    }
    Ok(matches)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn command_arguments_are_never_process_names() {
        let data = "USER PID PPID VSZ RSS WCHAN S ARGS\r\n\
                    shell 10 1 5 2 f R cat pkg\r\n\
                    u0_a2 11 3 5 2 f S pkg\r\n\
                    u10_a2 12 4 5 2 f S pkg --other\r\n";
        assert_eq!(
            rows(data, Some(&["pkg".into()])),
            Ok(vec![
                ("u0_a2", 11, 3, "S".into(), "pkg"),
                ("u10_a2", 12, 4, "S".into(), "pkg"),
            ])
        );
        assert_eq!(rows(data, None).unwrap()[0].4, "cat");
    }

    #[test]
    fn android_and_busybox_keep_optional_columns() {
        for (header, line, ppid, status) in [
            ("PID USER TIME COMMAND", "17 me 0:01 p", 0, ""),
            (
                "PID PPID UID VSZ STAT COMMAND",
                "17 3 me 90 S< p arg",
                3,
                "S<",
            ),
            (
                "PID USER VSZ STAT COMMAND",
                "17 me 90 S N {p} p arg",
                0,
                "S N",
            ),
            (
                "USER PID PPID VSIZE RSS WCHAN PC NAME",
                "me 17 1 90 21 f 0 S p",
                1,
                "S",
            ),
        ] {
            assert_eq!(
                rows(&format!("  {header}\n{line}"), None),
                Ok(vec![("me", 17, ppid, status.into(), "p")]),
            );
        }
    }

    #[test]
    fn refuse_shifted_commands_and_malformed_status() {
        for invalid in [
            "USER PID WCHAN S ARGS\nme 11 f Shell pkg",
            "USER PID WCHAN S ARGS\nme 11 f S.xyz pkg",
            "USER PID NAME ARGS\nme 11 other pkg",
            "USER PID FIELD\0 ARGS\nme 11 other pkg",
        ] {
            assert!(rows(invalid, Some(&["pkg".into()])).is_err());
        }
        let command = "PID USER TIME COMMAND\n17 me 0:01 {other} pkg";
        assert!(rows(command, Some(&["pkg".into()])).unwrap().is_empty());
    }

    #[test]
    fn reject_unknown_headers_and_invalid_rows_even_after_a_match() {
        for bad in [
            "UID PPID NAME",
            "PID PID USER COMMAND",
            "PID USER UID NAME",
            "PID USER UNKNOWN",
            "PID NAME USER",
        ] {
            assert_eq!(rows(bad, None), Err(1));
        }
        for bad in [
            "0 me p",
            "+8 me p",
            "2147483648 me p",
            "11 me",
            "11 me p\0x",
        ] {
            assert_eq!(
                rows(
                    &format!("PID USER COMMAND\n1 me p\n{bad}"),
                    Some(&["p".into()])
                ),
                Err(3)
            );
        }
        assert!(rows("PID USER COMMAND\r\n", None).unwrap().is_empty());
    }

    #[test]
    fn sampling_checks_pid_owners_on_both_sides_of_the_projection() {
        let raw = "PID USER COMMAND\n3 u0 other\n3 u0 a\n4 u0 b\n4 u1 b\n\
                   6 u0 b\n6 u0 b\n7 u0 c\n7 u0 d\n";
        for missing in [0, 32] {
            let mut targets = vec!["a".into(), "b".into()];
            targets.extend((0..missing).map(|i| format!("missing{i}")));
            let (selected, conflicts) = candidates(raw, &targets).unwrap();
            assert_eq!(selected, rows(raw, Some(&targets)).unwrap());
            assert_eq!(conflicts, [3, 4]);
        }
        assert_eq!(candidates(raw, &[]), Ok((vec![], vec![])));
        assert_eq!(candidates(raw, &["a".into()]).unwrap().1, [3]);
        assert_eq!(candidates(&format!("{raw}bad"), &[]), Err(10));
    }
}
