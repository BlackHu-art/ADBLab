//! 采集器逐次传递不可变基线。UID 对首个完整样本求差，整机只累计连续的同名接口。

use super::{LINE_BREAKS, sample};
use crate::text::space;
use std::collections::{HashMap, HashSet};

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
    let mut indices = HashSet::new();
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
        // 其他 UID 和带标签的记录不占用目标索引，避免将正常的独立记录判成重复。
        if !counter(index).is_some_and(|id| indices.insert(id)) {
            complete = false;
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
        let line = line.trim_matches(space);
        if line.is_empty() || line.starts_with("Inter-|") || line.starts_with("face |") {
            continue;
        }
        let Some((key, fields)) = line.split_once(':') else {
            complete = false;
            continue;
        };
        let name = key.trim_matches(space);
        let Some(start) = group(name) else {
            // 回环和隧道不纳入流量。读文件失败等诊断不能冒充未知接口、悄悄留下半轮数据。
            if name.is_empty()
                || name.contains(space)
                || !fields
                    .trim_start_matches(space)
                    .as_bytes()
                    .first()
                    .is_some_and(u8::is_ascii_digit)
            {
                complete = false;
            }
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

pub struct UidBaseline {
    id: String,
    start: [u128; 9],
}

/// 未取得完整 UID 响应时不产生新基线，采集器继续持有同一次会话的起点。
pub fn uid_step(
    raw: &str,
    id: &str,
    previous: Option<&UidBaseline>,
) -> Option<(UidBaseline, Vec<u128>)> {
    if previous.is_some_and(|p| p.id != id) {
        return None;
    }
    let (valid, [rx, rp, tx, tp, fg, bg, lo]) = uid(raw, id);
    if !valid {
        return None;
    }
    let current = [
        rx.checked_add(tx)?,
        rp.checked_add(tp)?,
        rx,
        rp,
        tx,
        tp,
        fg,
        bg,
        lo,
    ];
    let start = previous.map_or(current, |p| p.start);
    let pairs: [_; 9] = std::array::from_fn(|i| (start[i], current[i]));
    Some((
        UidBaseline {
            id: id.to_owned(),
            start,
        },
        sample::uid_delta(&pairs),
    ))
}

#[derive(Default)]
pub struct DeviceBaseline {
    last: HashMap<String, (u64, u64)>,
    rx: u128,
    tx: u128,
}

/// 断续时保留累计但清空接口映射。首个恢复样本只建立新起点，不能把缺失期间的流量算入。
pub fn device_step(
    raw: &str,
    previous: Option<&DeviceBaseline>,
) -> Option<(DeviceBaseline, Option<[u128; 3]>)> {
    let (valid, rows, _) = device(raw);
    let mut state = DeviceBaseline {
        rx: previous.map_or(0, |p| p.rx),
        tx: previous.map_or(0, |p| p.tx),
        ..Default::default()
    };
    if !valid {
        return Some((state, None));
    }
    let mut pairs = Vec::with_capacity(rows.len());
    state.last.reserve(rows.len());
    for (name, (rx, tx)) in rows {
        if let Some(&(old_rx, old_tx)) = previous.and_then(|p| p.last.get(name)) {
            pairs.push((old_rx.into(), old_tx.into(), rx.into(), tx.into()));
        }
        state.last.insert(name.to_owned(), (rx, tx));
    }
    let (rx, tx, _) = sample::device_delta(&pairs)?;
    state.rx = state.rx.checked_add(rx)?;
    state.tx = state.tx.checked_add(tx)?;
    let counts = [state.rx.checked_add(state.tx)?, state.rx, state.tx];
    Some((state, Some(counts)))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn duplicate_uid_is_not_a_second_sample_or_a_new_baseline() {
        let line = "2 wlan0 0x0 12 0 1024 1 2048 2\n";
        let (first, zero) = uid_step(line, "12", None).unwrap();
        assert_eq!(zero, [0; 9]);
        assert!(uid_step(&line.repeat(2), "12", Some(&first)).is_none());
        assert!(uid_step(line, "13", Some(&first)).is_none());
        let valid = format!("{line}2 wlan0 0x1 12 0\n2 wlan0 0x0 13 0\n3 lo 0x0 12 1 50 1 10 0");
        assert_eq!(
            uid_step(&valid, "12", Some(&first)).unwrap().1,
            [60, 1, 50, 1, 10, 0, 60, 0, 60]
        );
    }

    #[test]
    fn device_gap_keeps_total_but_invalidates_continuity() {
        let mut state = None;
        let mut totals = Vec::new();
        for (rx, extra) in [
            (1, ""),
            (4, ""),
            (8, "\ncat: /proc/net/dev: Permission denied"),
            (15, ""),
            (16, ""),
        ] {
            let row = format!("wlan0: {rx} 0 0 0 0 0 0 0 0{extra}");
            let (next, counts) = device_step(&row, state.as_ref()).unwrap();
            state = Some(next);
            totals.push(counts.map(|v| v[0]));
        }
        assert_eq!(totals, [Some(0), Some(3), None, Some(3), Some(4)]);
    }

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
