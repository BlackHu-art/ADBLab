//! 一份响应内的进程归属。保留未选中行的身份，不跨命令保存 PID。

use crate::text::decimal;
use std::collections::HashMap;

pub(super) fn unsigned(value: &str) -> Option<u128> {
    if value.is_empty() {
        return None;
    }
    value.chars().try_fold(0u128, |v, c| {
        v.checked_mul(10)?.checked_add(u128::from(decimal(c)?))
    })
}

/// PID 的拼写用于展示，身份按正数比较，包括旧输出中合法的十进制 Unicode 数字。
pub(super) fn pid(value: &str) -> Option<u32> {
    let id = if value.is_ascii() {
        if !value.as_bytes().first()?.is_ascii_digit() {
            return None;
        }
        value.parse().ok()?
    } else {
        u32::try_from(unsigned(value)?).ok()?
    };
    (id > 0 && id <= i32::MAX as u32).then_some(id)
}

#[derive(Clone, Copy, Default, PartialEq)]
pub(super) struct Reading<'a> {
    pub pid: &'a str,
    pub uid: &'a str,
    pub value: &'a str,
}

#[derive(Clone, Copy, Default)]
enum Match<'a> {
    #[default]
    Absent,
    Unique(u32, Reading<'a>),
    Ambiguous,
}

pub(super) struct Targets<'a, 'b> {
    hits: HashMap<&'b str, Match<'a>>,
    owners: HashMap<u32, Option<(&'a str, &'a str)>>,
}

impl<'a, 'b> Targets<'a, 'b> {
    pub fn new(names: &'b [String], bytes: usize) -> Self {
        Self {
            hits: names.iter().map(|n| (n.as_str(), Match::Absent)).collect(),
            owners: HashMap::with_capacity((bytes / 48).min(4096)),
        }
    }

    pub fn requested(&self, name: &str) -> bool {
        self.hits.contains_key(name)
    }

    /// 同名和同 PID 分开判定。损坏的读数不能抹去已知身份，也不能令其他候选重新生效。
    pub fn observe(&mut self, name: &'a str, row: Reading<'a>, allow_repeat: bool) {
        let Some(id) = pid(row.pid) else { return };
        let identity = (name, row.uid);
        let owner = self.owners.entry(id).or_insert(Some(identity));
        if *owner != Some(identity) {
            *owner = None;
        }
        if let Some(hit) = self.hits.get_mut(name) {
            *hit = match *hit {
                Match::Absent => Match::Unique(id, row),
                Match::Unique(_, prev) if allow_repeat && prev == row => *hit,
                _ => Match::Ambiguous,
            };
        }
    }

    pub fn get(&self, name: &str) -> Option<Reading<'a>> {
        let &Match::Unique(id, row) = self.hits.get(name)? else {
            return None;
        };
        (self.owners.get(&id) == Some(&Some((name, row.uid)))).then_some(row)
    }
}
