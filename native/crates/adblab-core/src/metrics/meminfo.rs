//! 整机 PSS 与进程明细分别核对各自的响应。两次独立查询允许系统复用 PID。

use super::snapshot::{Reading, Targets, pid};
use super::{LINE_BREAKS, sample};
use crate::text::{decimal, space};

/// 只接纳完整的十进制 KiB，分组时首段 1 至 3 位，其余各段恰好 3 位。
fn kilobytes(raw: &str) -> bool {
    let mut digits = 0;
    let mut grouped = false;
    for c in raw.chars() {
        if decimal(c).is_some() {
            digits += 1;
        } else if c == ',' && (1..=3).contains(&digits) && (!grouped || digits == 3) {
            grouped = true;
            digits = 0;
        } else {
            return false;
        }
    }
    digits > 0 && (!grouped || digits == 3)
}

fn number_prefix(raw: &str) -> (&str, &str) {
    let end = raw
        .find(|c| c != ',' && decimal(c).is_none())
        .unwrap_or(raw.len());
    raw.split_at(end)
}

fn ram_fields(raw: &str) -> [&str; 3] {
    let mut fields = [""; 3];
    for line in raw.lines() {
        let line = line.trim_start_matches([' ', '\t']);
        for (i, key) in ["Total RAM:", "Free RAM:", "Used RAM:"]
            .into_iter()
            .enumerate()
        {
            if fields[i].is_empty()
                && let Some(rest) = line.strip_prefix(key)
            {
                let (value, tail) = number_prefix(rest.trim_start_matches([' ', '\t']));
                if kilobytes(value)
                    && (tail.is_empty() || tail.starts_with([' ', '\t', 'k', 'K', '(']))
                {
                    fields[i] = value;
                }
            }
        }
        if fields.iter().all(|s| !s.is_empty()) {
            break;
        }
    }
    fields
}

fn pss_column(line: &str) -> Option<(&str, &str)> {
    let (field, rest) = line.split_once(':')?;
    let value = field
        .strip_suffix('K')
        .or_else(|| field.strip_suffix("kB"))?;
    rest.starts_with(space).then(|| {
        (
            value.trim_end_matches(space),
            rest.trim_start_matches(space),
        )
    })
}

/// 先定位进程名与 PID。即使 PSS 已经损坏，该行仍可能证明另一个目标身份有歧义。
fn pss_row(line: &str) -> Option<(&str, Reading<'_>)> {
    let (first, mut rest) = pss_column(line)?;
    let mut valid = kilobytes(first);
    if let Some((second, tail)) = pss_column(rest) {
        valid &= kilobytes(second);
        rest = tail;
    }
    let (name, rest) = rest.split_once(space)?;
    let suffix = rest.trim_start_matches(space).strip_prefix("(pid")?;
    if !suffix.starts_with(space) {
        return None;
    }
    let (id, _) = suffix
        .trim_start_matches(space)
        .split_once(|c| c == ')' || space(c))?;
    Some((
        name,
        Reading {
            pid: id,
            uid: "",
            value: if valid { first } else { "" },
        },
    ))
}

/// 三个整机值及目标 PSS、原始 PID 和进程合计。输出行号与请求次序一致。
pub type Device<'a> = (Vec<Option<f64>>, Vec<&'a str>, Option<f64>);

pub fn device<'a>(raw: &'a str, names: &[String]) -> Device<'a> {
    let mut targets = Targets::new(names, raw.len());
    let lines = raw.split(LINE_BREAKS).map(|s| s.trim_matches(space));
    // 旧版摘录没有标题。新版即使先给出 RSS，也不能用它填补 PSS。
    let mut active = !lines
        .clone()
        .any(|s| s.starts_with("Total RSS by ") || s.starts_with("Total PSS by "));
    for line in lines {
        if line.ends_with(':') {
            active = line == "Total PSS by process:";
        } else if active && let Some((name, reading)) = pss_row(line) {
            targets.observe(name, reading, false);
        }
    }
    let mut values = Vec::with_capacity(3 + names.len());
    values.extend(ram_fields(raw));
    let mut pids = Vec::with_capacity(names.len());
    for name in names {
        let row = targets
            .get(name)
            .filter(|v| !v.value.is_empty())
            .unwrap_or_default();
        pids.push(row.pid);
        values.push(row.value);
    }
    let (values, total) = sample::memory(&values, 3);
    (values, pids, total)
}

/// 只记录已确认的正 PID。变更列与原始列同序，缺样不能抹去其他轮的有效身份。
pub type PidChanges = (Vec<Option<u32>>, bool, Vec<usize>);

pub fn pid_changes(pids: &[&str], previous: Option<Vec<Option<u32>>>) -> Option<PidChanges> {
    let mut publish = previous.is_none();
    let mut last = previous.unwrap_or_else(|| vec![None; pids.len()]);
    if last.len() != pids.len() {
        return None;
    }
    let mut changed = Vec::new();
    for (index, (old, raw)) in last.iter_mut().zip(pids).enumerate() {
        if old.is_some_and(|value| value == 0 || value > i32::MAX as u32) {
            return None;
        }
        if !raw.is_empty() {
            let current = Some(pid(raw)?);
            if current != *old {
                publish = true;
                if old.is_some() {
                    changed.push(index);
                }
                *old = current;
            }
        }
    }
    Some((last, publish, changed))
}

fn header(line: &str) -> Option<&str> {
    let mut rest = line.trim_start_matches([' ', '\t']).strip_prefix("**")?;
    for word in ["MEMINFO", "in", "pid"] {
        if !rest.starts_with([' ', '\t']) {
            return None;
        }
        rest = rest.trim_start_matches([' ', '\t']).strip_prefix(word)?;
    }
    (!rest.starts_with(|c: char| c.is_alphanumeric() || c == '_')).then_some(rest)
}

fn identity(rest: &str) -> Option<(u32, &str, &str)> {
    if !rest.starts_with([' ', '\t']) {
        return None;
    }
    let (id, name) = rest
        .trim_start_matches([' ', '\t'])
        .split_once([' ', '\t'])?;
    let (name, _) = name
        .trim_start_matches([' ', '\t'])
        .strip_prefix('[')?
        .split_once(']')?;
    let key = pid(id)?;
    (!name.is_empty()).then_some((key, id, name))
}

/// 无标题的单进程摘录沿用全文。损坏标题仍是分隔符，不能从下一段借用指标。
fn section<'a>(raw: &'a str, process: Option<&str>) -> (&'a str, &'a str, Option<&'a str>) {
    let mut offset = 0;
    let mut sections = Vec::new();
    for line in raw.split_inclusive('\n') {
        if let Some(rest) = header(line) {
            sections.push((
                offset,
                offset + line.trim_end_matches('\n').len(),
                identity(rest),
            ));
        }
        offset += line.len();
    }
    if sections.is_empty() {
        return ("", "", None);
    }
    let rejected = ("", "", Some(""));
    let mut matches = sections.iter().enumerate().filter(|(_, (_, _, item))| {
        process.is_none() || item.is_some_and(|(_, _, name)| Some(name) == process)
    });
    let Some((index, &(_, start, Some((key, id, name))))) = matches.next() else {
        return rejected;
    };
    if matches.next().is_some()
        || sections
            .iter()
            .any(|(_, _, item)| item.is_some_and(|(k, _, other)| k == key && other != name))
    {
        return rejected;
    }
    let end = sections.get(index + 1).map_or(raw.len(), |s| s.0);
    (id, name, Some(&raw[start..end]))
}

/// 明细保留原段以兼容已有调用方，未切片时无需向解释器传回整份原文。
pub type Detail<'a> = (&'a str, &'a str, Option<&'a str>, Vec<Option<f64>>);

pub fn detail<'a>(raw: &'a str, process: Option<&str>) -> Detail<'a> {
    let (id, name, body) = section(raw, process);
    let mut fields = [""; 5];
    for line in body.unwrap_or(raw).lines() {
        let line = line.trim_start_matches([' ', '\t']);
        for (i, key) in ["TOTAL", "Java Heap:", "Native Heap:", "System:"]
            .into_iter()
            .enumerate()
        {
            if !fields[i].is_empty() {
                continue;
            }
            let Some(rest) = line.strip_prefix(key) else {
                continue;
            };
            if i == 0 && !rest.starts_with([' ', '\t']) {
                continue;
            }
            let token = rest
                .trim_start_matches([' ', '\t'])
                .split([' ', '\t'])
                .next()
                .unwrap_or_default();
            let value = token
                .strip_suffix("KB")
                .or_else(|| token.strip_suffix("kB"))
                .or_else(|| token.strip_suffix(['K', 'k']))
                .unwrap_or(token);
            if !kilobytes(value) {
                continue;
            }
            fields[i] = value;
            if i == 0 {
                // 除 TOTAL 外至少三个字段才有可独立识别的倒数第二列。
                let mut columns = rest.rsplit(space).filter(|s| !s.is_empty());
                if let Some(heap) = columns.nth(1)
                    && columns.next().is_some()
                    && kilobytes(heap)
                {
                    fields[4] = heap;
                }
            }
        }
    }
    (id, name, body, sample::memory(&fields, fields.len()).0)
}

#[cfg(test)]
mod tests {
    #[test]
    fn pid_transitions_preserve_known_targets_and_ignore_spelling() {
        let last = vec![Some(43), Some(42)];
        let (initial, publish, changed) = super::pid_changes(&["41", "42"], None).unwrap();
        assert!(publish && changed.is_empty());
        assert_eq!(
            super::pid_changes(&["43", ""], Some(initial)),
            Some((last.clone(), true, vec![0]))
        );
        assert_eq!(
            super::pid_changes(&["０４３", "042"], Some(last.clone())),
            Some((last.clone(), false, vec![]))
        );
        assert_eq!(
            super::pid_changes(&["44", "45"], Some(last)),
            Some((vec![Some(44), Some(45)], true, vec![0, 1]))
        );
        assert_eq!(
            super::pid_changes(&["42"], Some(vec![None])),
            Some((vec![Some(42)], true, vec![]))
        );
        assert_eq!(super::pid_changes(&["4"], Some(vec![])), None);
        assert_eq!(super::pid_changes(&["4"], Some(vec![Some(0)])), None);
    }

    use super::*;

    #[test]
    fn pss_has_an_independent_process_section() {
        let raw = "Total RSS by process:\n1K: foreign (pid 4)\nTotal PSS by process:\n\
                   1,024K: 2 kB: main (pid 4)\nTotal PSS by OOM adjustment:\n99K: other (pid 4)\n";
        let targets = ["main".into()];
        assert_eq!(device(raw, &targets).2, Some(1.));
        assert_eq!(
            device("Note: Total RSS by package\n０K: main (pid ４)", &targets).2,
            Some(0.)
        );
        for bad in [
            "1,,024K: other (pid ４)",
            "9K: main (pid 4)",
            "1K: main (pid 2)",
        ] {
            let input = format!("1024K: main (pid 4)\n{bad}");
            assert_eq!(device(&input, &targets).1, [""]);
        }
    }

    #[test]
    fn detail_never_crosses_a_damaged_boundary() {
        let raw =
            "** MEMINFO in pid 4 [甲] **\nTOTAL 1024 0 512 0\n** MEMINFO in pid ?\nSystem: 99";
        let (id, name, body, fields) = detail(raw, Some("甲"));
        assert_eq!(
            (id, name, body),
            ("4", "甲", Some("\nTOTAL 1024 0 512 0\n"))
        );
        assert_eq!(fields, [Some(1.), None, None, None, Some(0.5)]);
        assert_eq!(detail(&raw.replace('?', "４ [乙]"), Some("甲")).2, Some(""));
    }
}
