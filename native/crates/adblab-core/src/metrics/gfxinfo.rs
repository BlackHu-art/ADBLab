//! 从一次 gfxinfo 输出提取完整窗口的已完成帧，不持有采样水位。

use crate::{csv, text};

const MARKER: &str = "---PROFILEDATA---";

/// 先按整数比较纳秒和未完成标记。旧记录允许前导符号、十进制 Unicode 数字和数字间下划线。
fn integer(raw: &str) -> Option<i64> {
    let value = csv::strip(raw);
    if let Ok(n) = value.parse() {
        return Some(n);
    }
    if value.is_ascii() && !value.contains('_') {
        return None;
    }
    let negative = value.starts_with('-');
    let mut total = 0_i64;
    let mut digit = false;
    for c in value.strip_prefix(['+', '-']).unwrap_or(value).chars() {
        if digit && c == '_' {
            digit = false;
            continue;
        }
        total = total
            .checked_mul(10)?
            .checked_add(i64::from(text::decimal(c)?))?;
        digit = true;
    }
    digit.then_some(if negative { -total } else { total })
}

/// 保存原列号及对应语义，按列号升序扫描一遍。额外的厂商列不参与帧判定。
struct Columns([(usize, usize); 4]);

impl Columns {
    fn parse(line: &str) -> Option<Self> {
        let mut columns = [(0, 0); 4];
        let mut seen = [false; 4];
        let mut count = 0;
        for (index, name) in line.split(',').enumerate() {
            let field = match csv::strip(name) {
                "Flags" => 0,
                "IntendedVsync" => 1,
                "Vsync" => 2,
                "FrameCompleted" => 3,
                _ => continue,
            };
            if seen[field] {
                return None;
            }
            seen[field] = true;
            columns[count] = (index, field);
            count += 1;
        }
        (count == 4).then_some(Self(columns))
    }

    fn completed(&self, row: &str) -> Option<[i64; 3]> {
        let mut values = [0; 4];
        let mut fields = row.split(',');
        let mut next = 0;
        for (col, field) in self.0 {
            values[field] = integer(fields.nth(col - next)?)?;
            next = col + 1;
        }
        let [flags, start, vsync, end] = values;
        if flags != 0 || start <= 0 || start > vsync || vsync > end || end == i64::MAX {
            return None;
        }
        Some([start, vsync, end])
    }
}

/// 空表表示窗口没有新帧。重复窗口、多个数据段、截断或只有坏帧都表示本轮不可用。
fn records(raw: &str, window: Option<&str>) -> Option<Vec<[i64; 3]>> {
    let Some(window) = window else {
        // Android 8 前的 SurfaceFlinger 已由调用方验证首行刷新周期。占位行不算完成帧。
        let mut rows = Vec::new();
        for line in raw.split(super::LINE_BREAKS) {
            let mut columns = line.split_whitespace();
            if let (Some(a), Some(b), Some(c), None) = (
                columns.next(),
                columns.next(),
                columns.next(),
                columns.next(),
            ) {
                let row = [integer(a)?, integer(b)?, integer(c)?];
                if row[1] != i64::MAX {
                    rows.push(row);
                }
            }
        }
        return Some(rows);
    };
    if window.is_empty() {
        return None;
    }
    let mut found = false;
    let mut active = false;
    let mut markers = 0;
    let mut columns: Option<Columns> = None;
    let mut has_rows = false;
    let mut frames = Vec::new();
    for line in raw.split(super::LINE_BREAKS) {
        let line = csv::strip(line);
        if let Some(name) = line.strip_prefix("Window:") {
            active = csv::strip(name) == window;
            if active && found {
                return None;
            }
            found |= active;
        } else if active && !line.is_empty() {
            if line == MARKER {
                markers += 1;
                if markers > 2 {
                    return None;
                }
            } else if markers == 1 {
                if let Some(header) = &columns {
                    has_rows = true;
                    if let Some(frame) = header.completed(line) {
                        frames.push(frame);
                    }
                } else {
                    columns = Columns::parse(line);
                }
            }
        }
    }
    (markers == 2 && columns.is_some() && (!has_rows || !frames.is_empty())).then_some(frames)
}

fn seconds(stamp: i64) -> f64 {
    stamp as f64 / 1e9
}

/// 离线查询保留设备原始行序，采集热路径只返回统计结果。
pub fn frames<'a>(raw: &str, window: impl Into<Option<&'a str>>) -> Option<Vec<[f64; 3]>> {
    Some(
        records(raw, window.into())?
            .into_iter()
            .map(|row| row.map(seconds))
            .collect(),
    )
}

/// 状态、待提交的秒数水位、新帧数、帧率和卡顿数。调用方复核窗口并决定是否提交。
pub type FrameBatch = (&'static str, f64, usize, u64, usize);

pub fn batch(
    raw: &str,
    window: Option<&str>,
    previous: f64,
    baseline: bool,
    bridge: bool,
    threshold: f64,
) -> Option<FrameBatch> {
    if !previous.is_finite() || previous < 0. || !threshold.is_finite() {
        return None;
    }
    let mut rows = records(raw, window)?;
    if baseline {
        let last = rows.iter().map(|row| row[1]).max().map_or(0., seconds);
        return Some(("baseline", last.max(previous), 0, 0, 0));
    }
    // 先用历史秒数口径排除已见帧。历史冲突和超大时间戳的舍入碰撞不能影响新样本。
    rows.retain(|row| seconds(row[1]) > previous);
    if rows.is_empty() {
        return Some(("empty", previous, 0, 0, 0));
    }
    if !rows.is_sorted_by_key(|row| row[1]) {
        rows.sort_unstable_by_key(|row| row[1]);
    }
    rows.dedup();
    if rows.windows(2).any(|pair| pair[0][1] == pair[1][1]) {
        return Some(("conflict", previous, 0, 0, 0));
    }
    let mut times = Vec::with_capacity(rows.len() + 1);
    if bridge && previous > 0. {
        times.push(previous);
    }
    times.extend(rows.iter().map(|row| seconds(row[1])));
    let (fps, jank) = super::sample::frames(&times, threshold)?;
    Some(("sample", *times.last()?, rows.len(), fps, jank))
}

#[cfg(test)]
mod tests {
    use super::*;

    const HEADER: &str = "Window: a\n---PROFILEDATA---\nFrameCompleted,Flags,Vsync,IntendedVsync\n";
    const END: &str = "---PROFILEDATA---\n";

    #[test]
    fn stale_conflicts_and_repeated_frames_do_not_change_rates() {
        let run = |rows: &str| {
            batch(
                &format!("{HEADER}{rows}{END}"),
                Some("a"),
                1.,
                false,
                true,
                0.166,
            )
        };
        let fresh = "1024000000,0,1020000000,1020000000\n";
        let next = "1044000000,0,1040000000,1040000000\n";
        assert_eq!(
            run(&format!("3,0,2,1\n4,0,2,1\n{next}{fresh}{fresh}")),
            Some(("sample", 1.04, 2, 50, 0))
        );
        assert_eq!(
            run(&format!("{fresh}1025000000,0,1020000000,1020000000\n")),
            Some(("conflict", 1., 0, 0, 0))
        );
        assert_eq!(run("3,0,2,1\n"), Some(("empty", 1., 0, 0, 0)));
        assert_eq!(run(""), Some(("empty", 1., 0, 0, 0)));
        assert_eq!(run("3,1,2,1\n"), None);
        assert_eq!(
            batch(
                &format!("{HEADER}{next}{fresh}{END}"),
                Some("a"),
                0.,
                true,
                false,
                0.166
            ),
            Some(("baseline", 1.04, 0, 0, 0))
        );
    }

    #[test]
    fn surface_placeholder_and_float_boundaries_keep_old_seconds() {
        assert_eq!(
            frames("0 0 0\n1 9223372036854775807 3\nbad", None),
            Some(vec![[0.; 3]])
        );
        assert_eq!(
            batch("1 1020000000 3", None, 1., false, false, 0.166),
            Some(("sample", 1.02, 1, 1, 0))
        );
        for (before, after, count) in [(1., 1166000000_i64, 0), (1.2, 1366000000, 1)] {
            assert_eq!(
                batch(&format!("1 {after} 3"), None, before, false, true, 0.166),
                Some(("sample", seconds(after), 1, 6, count))
            );
        }
        let large = 1_i64 << 53;
        assert_eq!(
            batch(
                &format!("1 {} 3", large + 1),
                None,
                seconds(large),
                false,
                true,
                0.166
            ),
            Some(("empty", seconds(large), 0, 0, 0))
        );
    }

    #[test]
    fn only_a_unique_closed_profile_can_be_empty() {
        let empty = format!("{HEADER}{END}");
        assert_eq!(frames(&empty, "a"), Some(vec![]));
        assert_eq!(frames(&empty, "a:dialog"), None);
        assert_eq!(frames(&format!("{empty}{empty}"), "a"), None);
        assert_eq!(frames(&format!("{empty}{END}"), "a"), None);
        assert_eq!(frames(&format!("{HEADER}3,0,2,1\n"), "a"), None);
        assert_eq!(
            frames(&format!("{HEADER}3,0,2,1\nWindow: b\n{END}"), "a"),
            None
        );
    }

    #[test]
    fn frames_keep_decimal_and_line_boundaries_without_rounding_input() {
        let row = "1_015_000_000, -０ ,1001000000, +1000000000,";
        for sep in ["\r\n", "\r", "\n", "\u{1c}", "\u{2028}"] {
            let input = format!("{HEADER}{row}\n{END}").replace('\n', sep);
            assert_eq!(frames(&input, "a"), Some(vec![[1., 1.001, 1.015]]));
        }
        for bad in [
            "3,0,2,1_",
            "3,0,2,_1",
            "3,0,2,1__0",
            "4,0,2,-1",
            "4,0,2,3",
            "3,0,2",
            "3,1,2,1",
            "9223372036854775807,0,2,1",
            "999999999999999999999,0,2,1",
        ] {
            assert_eq!(frames(&format!("{HEADER}{bad}\n{END}"), "a"), None);
            assert_eq!(
                frames(&format!("{HEADER}{bad}\n{row}\n{END}"), "a"),
                Some(vec![[1., 1.001, 1.015]])
            );
        }
    }
}
