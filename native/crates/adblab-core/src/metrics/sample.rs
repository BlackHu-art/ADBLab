//! 单轮采样的数值规则。设备、用户、进程判定及各次采集的基线留在采集器。

use crate::csv;

pub type Cpu = (Option<u128>, Vec<bool>, Option<f64>);

/// 整机分母允许多核，进程读数只校验有限性。调用方保留原始精度与字符串格式。
pub fn cpu(device: Option<(u128, u128)>, processes: &[impl AsRef<str>]) -> Option<Cpu> {
    let device = match device {
        Some((user, system)) => Some(user.checked_add(system)?),
        None => None,
    };
    let mut total = 0.0;
    let measured: Vec<_> = processes
        .iter()
        .map(|raw| {
            if let Some(value) = csv::number(raw.as_ref()) {
                total += value;
                true
            } else {
                false
            }
        })
        .collect();
    let sum = (total.is_finite() && measured.contains(&true)).then_some(total);
    Some((device, measured, sum))
}

fn mib(raw: &str) -> Option<f64> {
    let kb = if raw.contains(',') {
        csv::number(&raw.replace(',', ""))?
    } else {
        csv::number(raw)?
    };
    // 进程计数由整数 KiB 给出。乘 25 后仍可精确表示时，百分位恰好是该整数除以 256。
    if kb.fract() == 0.0 && kb.abs() <= ((1u64 << 53) / 25) as f64 {
        return Some((kb * 25.0 / 256.0).round_ties_even() / 100.0);
    }
    format!("{:.2}", kb / 1024.).parse().ok()
}

/// 进程 PSS 按各列先换算、舍入再累加。整机与明细列不能计入进程合计。
pub fn memory(fields: &[impl AsRef<str>], sum_from: usize) -> (Vec<Option<f64>>, Option<f64>) {
    let values: Vec<_> = fields.iter().map(|raw| mib(raw.as_ref())).collect();
    let total = values
        .iter()
        .skip(sum_from)
        .flatten()
        .copied()
        .reduce(|a, b| a + b);
    (values, total.filter(|x| x.is_finite()))
}

/// 状态中的重复或损坏字段不能重新生效。返回 PID 是否出现及其值，交由原采集器核对身份。
pub fn status(raw: &str) -> (bool, Option<u64>, Option<u64>, Option<u64>) {
    let mut fields = [None; 3];
    let mut present = [false; 3];
    for line in raw.split([
        '\n', '\r', '\u{b}', '\u{c}', '\u{1c}', '\u{1d}', '\u{1e}', '\u{85}', '\u{2028}',
        '\u{2029}',
    ]) {
        let (index, raw) = if let Some(value) = line.strip_prefix("Pid:") {
            (0, value)
        } else if let Some(value) = line.strip_prefix("FDSize:") {
            (1, value)
        } else if let Some(value) = line.strip_prefix("Threads:") {
            (2, value)
        } else {
            continue;
        };
        let value = csv::strip(raw);
        fields[index] =
            if !present[index] && value.len() <= 10 && value.bytes().all(|c| c.is_ascii_digit()) {
                value.parse().ok()
            } else {
                None
            };
        present[index] = true;
    }
    (present[0], fields[0], fields[1], fields[2])
}

/// 前四帧按固定阈值，之后须同时超过此前三个间隔均值的两倍和 83.3 ms。
pub fn frames(times: &[f64], threshold: f64) -> Option<(u64, usize)> {
    let Some((&first, rest)) = times.split_first() else {
        return Some((0, 0));
    };
    let duration = times.last()? - first;
    if !duration.is_finite() || !threshold.is_finite() || times.iter().any(|v| !v.is_finite()) {
        return None;
    }
    if duration <= 0. {
        return Some((1, 0));
    }
    let rate = (rest.len() as f64 / duration).round_ties_even();
    if rate >= u64::MAX as f64 {
        return None;
    }
    let mut jank = times
        .windows(2)
        .take(3)
        .filter(|w| w[0] != 0. && w[1] - w[0] > threshold)
        .count();
    for w in times.windows(5) {
        let recent = ((w[1] - w[0]) + (w[2] - w[1]) + (w[3] - w[2])) / 3. * 2.;
        let current = w[4] - w[3];
        if current > recent && current > 83.3 / 1000. {
            jank += 1;
        }
    }
    Some((rate as u64, jank))
}

pub fn legacy_fps(frames: i128, seconds: f64) -> Option<u8> {
    (frames >= 0 && seconds.is_finite() && seconds > 0.)
        .then(|| ((frames as f64 / seconds).round_ties_even().min(60.)) as u8)
}

/// 物理接口任一计数回拨时舍弃这对差值；新增接口在采集端只建立基线。
pub fn device_delta(pairs: &[(u128, u128, u128, u128)]) -> Option<(u128, u128, u128)> {
    let (mut rx, mut tx) = (0_u128, 0_u128);
    for &(old_rx, old_tx, new_rx, new_tx) in pairs {
        if old_rx <= new_rx && old_tx <= new_tx {
            rx = rx.checked_add(new_rx - old_rx)?;
            tx = tx.checked_add(new_tx - old_tx)?;
        }
    }
    Some((rx, tx, rx.checked_add(tx)?))
}

/// UID 累计值相对会话初始值计算，每个字段独立处理回退。
pub fn uid_delta(pairs: &[(i128, i128)]) -> Vec<u128> {
    pairs
        .iter()
        .map(|&(old, new)| if new > old { new.abs_diff(old) } else { 0 })
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn missing_zero_and_overflow_are_distinct() {
        assert_eq!(
            cpu(Some((79, 36)), &["", "0", "NaN", "10.5"]),
            Some((Some(115), vec![false, true, false, true], Some(10.5)))
        );
        assert_eq!(cpu(None, &["-inf"]), Some((None, vec![false], None)));
        assert_eq!(cpu(Some((u128::MAX, 1)), &["0"]), None);
        assert_eq!(
            memory(&["1,024", "", "0", "128", "384"], 2),
            (
                vec![Some(1.), None, Some(0.), Some(0.12), Some(0.38)],
                Some(0.5)
            )
        );
        assert_eq!(memory(&["1,024", ""], 1).1, None);
    }

    #[test]
    fn status_rejects_each_ambiguous_counter_independently() {
        assert_eq!(
            status("Pid: 13\rFDSize: 0\nThreads: 3\nThreads: 3"),
            (true, Some(13), Some(0), None)
        );
        assert_eq!(
            status("Pid: 2\nPid: 2\u{2028}Threads: 7\nFDSize: 10000000000"),
            (true, None, None, Some(7))
        );
        assert_eq!(
            status("Threads: １２\nFDSize: 9999999999"),
            (false, None, Some(9999999999), None)
        );
    }

    #[test]
    fn frame_windows_keep_small_samples_and_counter_reset_semantics() {
        assert_eq!(frames(&[], 0.1), Some((0, 0)));
        assert_eq!(frames(&[9.], 0.1), Some((1, 0)));
        assert_eq!(frames(&[0., 0.4], 0.1), Some((2, 0)));
        assert_eq!(frames(&[1., 1.01, 1.03, 1.05, 1.15], 0.1), Some((27, 1)));
        assert_eq!(frames(&[1., 1.5, 0.5], 0.1), Some((1, 0)));
        assert_eq!(frames(&[0., f64::NAN], 0.1), None);
        assert_eq!(legacy_fps(0, 1.), Some(0));
        assert_eq!(legacy_fps(60, 0.1), Some(60));
        assert_eq!(legacy_fps(-1, 1.), None);
        assert_eq!(legacy_fps(12, 0.), None);
    }

    #[test]
    fn one_reset_does_not_erase_other_interfaces() {
        assert_eq!(
            device_delta(&[(1, 3, 4, 2), (10, 11, 14, 15)]),
            Some((4, 4, 8))
        );
        assert_eq!(device_delta(&[(0, 0, u128::MAX, 1)]), None);
        assert_eq!(uid_delta(&[(2, 1), (8, 27)]), vec![0, 19]);
    }
}
