//! 一次响应的流量快照。UID 计数与网络接口是不同口径，各自的跨轮基线留在原采集器。

use super::LINE_BREAKS;
use crate::text::space;
use std::collections::HashSet;

fn counter(raw: &str) -> Option<u64> {
    if raw.len() > 20 || !raw.as_bytes().first()?.is_ascii_digit() {
        return None;
    }
    raw.parse().ok()
}

/// 收发字节及包数、前台、后台、回环。单个字段为 u64，按接口累计用 u128 保证精度。
pub fn uid(raw: &str, target: &str) -> (bool, [u128; 7]) {
    let mut totals = [0; 7];
    if target.is_empty() {
        return (false, totals);
    }
    let mut matched = false;
    let mut complete = true;
    for line in raw.split(LINE_BREAKS) {
        let mut columns = line.split(space).filter(|s| !s.is_empty());
        let Some(index) = columns.next() else {
            continue;
        };
        if index == "idx" {
            continue;
        }
        let (Some(interface), Some(tag), Some(id)) =
            (columns.next(), columns.next(), columns.next())
        else {
            complete = false;
            continue;
        };
        if !index.bytes().all(|c| c.is_ascii_digit()) {
            complete = false;
            continue;
        }
        // 带标签的流量已包含在默认标签中。其他用户的记录无需解析计数。
        if id != target || tag != "0x0" {
            continue;
        }
        let group = match columns.next() {
            Some("1") => 4,
            Some("0") => 5,
            _ => {
                complete = false;
                continue;
            }
        };
        let mut read = || columns.next().and_then(counter).map(u128::from);
        let [Some(rx), Some(rx_packets), Some(tx), Some(tx_packets)] =
            [read(), read(), read(), read()]
        else {
            complete = false;
            continue;
        };
        matched = true;
        totals[0] += rx;
        totals[1] += rx_packets;
        totals[2] += tx;
        totals[3] += tx_packets;
        totals[group] += rx + tx;
        if interface == "lo" {
            totals[6] += rx + tx;
        }
    }
    // 保留可读计数供诊断，部分结果不能作为基线或发布。
    (matched && complete, totals)
}

fn group(interface: &str) -> Option<usize> {
    let (key, suffix) = if let Some(index) = interface.strip_prefix("wlan") {
        (0, index)
    } else {
        let index = interface.strip_prefix("rmnet")?;
        (2, index.strip_prefix("_data").unwrap_or(index))
    };
    (!suffix.is_empty() && suffix.bytes().all(|c| c.is_ascii_digit())).then_some(key)
}

pub type Device<'a> = (bool, Vec<(&'a str, (u64, u64))>, [u128; 4]);

/// 只保留支持的物理接口，按输入顺序交付。重复接口没有可靠的先后关系，整轮作废。
pub fn device(raw: &str) -> Device<'_> {
    let mut rows = Vec::new();
    let mut seen = HashSet::new();
    let mut totals = [0; 4];
    let mut complete = true;
    for line in raw.split(LINE_BREAKS) {
        let Some((key, fields)) = line.split_once(':') else {
            continue;
        };
        let name = key.trim_matches(space);
        let Some(start) = group(name) else {
            continue;
        };
        let mut values = fields.split(space).filter(|s| !s.is_empty());
        let (Some(rx), Some(tx)) = (
            values.next().and_then(counter),
            values.nth(7).and_then(counter),
        ) else {
            complete = false;
            continue;
        };
        if !seen.insert(name) {
            complete = false;
            continue;
        }
        totals[start] += u128::from(rx);
        totals[start + 1] += u128::from(tx);
        rows.push((name, (rx, tx)));
    }
    (!rows.is_empty() && complete, rows, totals)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn uid_requires_complete_counters_for_its_default_tag_only() {
        let valid = "2 lo 0x0 12 0 1024 4 8 2\n";
        let values = [1024, 4, 8, 2, 0, 1032, 1032];
        for line in ["3 wlan0 0x0 123 0", "3 lo 0x1 12 1"] {
            assert_eq!(uid(&format!("{valid}{line}"), "12"), (true, values));
        }
        for line in [
            "Permission denied",
            "3 lo 0x0 12 1 4 4 1",
            "3 lo 0x0 12 0 +1 2 3 4",
        ] {
            assert_eq!(uid(&format!("{valid}{line}"), "12"), (false, values));
        }
    }

    #[test]
    fn duplicate_or_invalid_interface_rejects_whole_response() {
        let line = "wlan0: 1 0 0 0 0 0 0 0 2\n";
        assert!(!device(&line.repeat(2)).0);
        for counter in ["-1", "+1", "1_2", "２", "18446744073709551616"] {
            assert!(!device(&format!("{line}rmnet_data1: {counter} 0 0 0 0 0 0 0 2")).0);
        }
    }
}
