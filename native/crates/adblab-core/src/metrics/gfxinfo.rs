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

    fn completed(&self, row: &str) -> Option<[f64; 3]> {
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
        Some([start, vsync, end].map(|stamp| stamp as f64 / 1e9))
    }
}

/// 空表表示窗口没有新帧。重复窗口、多个数据段、截断或只有坏帧都表示本轮不可用。
pub fn frames(raw: &str, window: &str) -> Option<Vec<[f64; 3]>> {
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

#[cfg(test)]
mod tests {
    use super::*;

    const HEADER: &str = "Window: a\n---PROFILEDATA---\nFrameCompleted,Flags,Vsync,IntendedVsync\n";
    const END: &str = "---PROFILEDATA---\n";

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
