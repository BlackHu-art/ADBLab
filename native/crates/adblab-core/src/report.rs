//! 分批生成 Excel 工作表数据和完整曲线缓存。文件及工作簿生命周期由调用方管理。

use std::collections::HashMap;
use std::fmt::Write;

const MAX_ROWS: usize = 1_048_576;
const MAX_COLUMNS: usize = 16_384;
const ROWS_PER_BATCH: usize = 1024;
const BATCH_BUDGET: usize = 256 * 1024;

/// 坐标从零开始，空行计入曲线范围，但不扩展工作表的实际使用区域。
#[derive(Default)]
pub struct Batch {
    pub rows: String,
    pub points: Vec<String>,
    pub bounds: Option<(usize, usize, usize, usize)>,
    pub has_samples: bool,
    pub text_axis: bool,
}

/// 只返回本批实际消费的普通记录。行号和进程名位置都从零开始。
pub struct CsvBatch {
    pub batch: Batch,
    pub consumed: usize,
    pub width: usize,
    pub names: Vec<(usize, usize, String)>,
}

/// 物理行由解码器切分。遇见引号时在该行之前停下，交由标准 CSV 解析器接续。
pub fn encode_csv<T: AsRef<str>>(
    first_row: usize,
    lines: &[T],
    metrics: &[bool],
    cache_columns: &[usize],
    missing: &[(usize, T)],
    limits: (usize, usize, usize, usize),
) -> Result<Option<CsvBatch>, (&'static str, usize)> {
    let (max_rows, max_columns, max_chars, field_limit) = limits;
    let max_columns = max_columns.min(MAX_COLUMNS);
    let mut rows = Vec::with_capacity(lines.len().min(ROWS_PER_BATCH));
    let (mut size, mut width) = (0, 0);
    for line in lines.iter().take(ROWS_PER_BATCH) {
        let text = line.as_ref();
        let text = text.strip_suffix('\n').unwrap_or(text);
        let text = text.strip_suffix('\r').unwrap_or(text);
        if text.contains('"') {
            break;
        }
        let row = first_row.saturating_add(rows.len() + 1);
        if row > max_rows.min(MAX_ROWS) {
            return Err(("rows", row));
        }
        if text.is_empty() {
            rows.push(Vec::new());
            continue;
        }
        // 常规短行无需预扫；超宽行在分配字段向量之前拒绝。
        if text.len() >= max_columns && text.bytes().filter(|&c| c == b',').count() >= max_columns {
            return Err(("columns", row));
        }
        let mut cells = Vec::with_capacity(metrics.len().min(64));
        cells.extend(text.split(','));
        if text.len() > max_chars.min(field_limit) {
            let longest = cells.iter().map(|s| s.chars().count()).max().unwrap_or(0);
            if longest > field_limit {
                return Err(("csv", row));
            }
            if longest > max_chars {
                return Err(("cell", row));
            }
        }
        // 扣除逗号，每个字段再计 16。只以完整记录为边界。
        let weight = text.chars().count() + 1 + 15 * cells.len();
        if weight >= BATCH_BUDGET && !rows.is_empty() {
            break;
        }
        width = width.max(cells.len());
        size += weight;
        rows.push(cells);
        if size >= BATCH_BUDGET {
            break;
        }
    }
    let Some(batch) = encode(first_row, &rows, metrics, cache_columns) else {
        return Ok(None);
    };
    let mut names = Vec::new();
    for (column, heading) in missing {
        for (offset, row) in rows.iter().enumerate() {
            let Some(&name) = row.get(*column) else {
                continue;
            };
            if !name.trim().is_empty() && name != heading.as_ref() {
                names.push((*column, first_row + offset, name.to_owned()));
                break;
            }
        }
    }
    Ok(Some(CsvBatch {
        batch,
        consumed: rows.len(),
        width,
        names,
    }))
}

/// 同一行块内的低波动 MB 指标会重复出现，缓存已舍入的最终文本，不保留输入切片。
#[derive(Default)]
struct DecimalCache {
    values: HashMap<u64, String>,
    hits: usize,
}

impl DecimalCache {
    fn format(&mut self, value: f64, output: &mut String) {
        const LIMIT: usize = 128;
        // 两种输入路径都经过这里。未实测的目标沿用原编码，整数不查询字典。
        if !cfg!(all(target_os = "macos", target_arch = "aarch64"))
            || value.fract() == 0.0
            || (self.values.len() == LIMIT && self.hits < 8)
        {
            format_number(value, output);
            return;
        }
        let key = value.to_bits();
        if let Some(text) = self.values.get(&key) {
            self.hits += 1;
            output.clear();
            output.push_str(text);
            return;
        }
        format_number(value, output);
        if self.values.len() < LIMIT {
            self.values.insert(key, output.clone());
        }
    }
}

/// 与工作簿的 %.16g 一致。先按 16 位有效数字舍入，再按舍入后的指数选择表示法。
fn format_number(value: f64, output: &mut String) {
    output.clear();
    if value.is_sign_negative() {
        output.push('-');
    }
    let value = value.abs();
    if value < 1e16 && value.fract() == 0.0 {
        write!(output, "{}", value as u64).unwrap();
        return;
    }
    if (1.0..1e16).contains(&value) {
        // 非整数必小于 2^52，进位也不会触及 1e16 的科学计数阈值。
        // 从整数部分精确取得十进制位数，直接在复用缓冲区内舍入到 16 位有效数字。
        let precision = 15 - (value as u64).ilog10() as usize;
        write!(output, "{value:.precision$}").unwrap();
        if precision != 0 {
            let end = output.trim_end_matches('0').trim_end_matches('.').len();
            output.truncate(end);
        }
        return;
    }
    let scientific = format!("{value:.15e}");
    let (mantissa, exponent) = scientific.split_once('e').unwrap();
    let exponent: i32 = exponent.parse().unwrap();
    let mantissa = mantissa.trim_end_matches('0').trim_end_matches('.');
    if !(-4..16).contains(&exponent) {
        write!(output, "{mantissa}e{exponent:+03}").unwrap();
        return;
    }
    let digits = mantissa.replace('.', "");
    if exponent < 0 {
        output.push_str("0.");
        output.extend(std::iter::repeat_n('0', (-1 - exponent) as usize));
        output.push_str(&digits);
    } else {
        let pos = exponent as usize + 1;
        if pos >= digits.len() {
            output.push_str(&digits);
            output.extend(std::iter::repeat_n('0', pos - digits.len()));
        } else {
            output.push_str(&digits[..pos]);
            output.push('.');
            output.push_str(&digits[pos..]);
        }
    }
}

fn column_name(mut column: usize) -> String {
    let mut letters = String::with_capacity(3);
    loop {
        letters.insert(0, (b'A' + (column % 26) as u8) as char);
        if column < 26 {
            return letters;
        }
        column = column / 26 - 1;
    }
}

/// 公式、链接、Excel 特殊转义、超长文本和 Python 特有的数字转换由旧写入器处理。
fn needs_compatibility(text: &str) -> bool {
    if text.starts_with('=')
        || (text.starts_with("{=") && text.ends_with('}'))
        || (text.starts_with("<r>") && text.ends_with("</r>"))
        || text.match_indices("_x").any(|(offset, _)| {
            let digits = &text.as_bytes()[offset + 2..];
            digits.get(4) == Some(&b'_') && digits[..4].iter().all(u8::is_ascii_hexdigit)
        })
        || (text.contains(':')
            && [
                "http://",
                "https://",
                "ftp://",
                "ftps://",
                "mailto:",
                "internal:",
                "external:",
            ]
            .iter()
            .any(|prefix| text.starts_with(prefix)))
        || text
            .chars()
            .any(|c| matches!(c, '\0'..='\u{8}' | '\u{b}'..='\u{1f}' | '\u{fffe}' | '\u{ffff}'))
        || (text.len() > 32_767 && text.chars().count() > 32_767)
    {
        return true;
    }
    let token = text.trim();
    (token.contains('_') || !token.is_ascii())
        && token
            .chars()
            .all(|c| c.is_numeric() || matches!(c, '_' | '+' | '-' | '.' | 'e' | 'E'))
}

fn escape(text: &str, output: &mut String) {
    let mut start = 0;
    for (index, byte) in text.bytes().enumerate() {
        let replacement = match byte {
            b'&' => "&amp;",
            b'<' => "&lt;",
            b'>' => "&gt;",
            _ => continue,
        };
        output.push_str(&text[start..index]);
        output.push_str(replacement);
        start = index + 1;
    }
    output.push_str(&text[start..]);
}

/// 表头在第 0 行，时间在第 0 列。返回空值要求丢弃本表的暂存片段，不能发布半张表。
pub fn encode<T: AsRef<str>>(
    first_row: usize,
    rows: &[Vec<T>],
    metrics: &[bool],
    cache_columns: &[usize],
) -> Option<Batch> {
    let width = rows.iter().map(Vec::len).max().unwrap_or(0);
    if first_row.checked_add(rows.len())? > MAX_ROWS || width > MAX_COLUMNS {
        return None;
    }
    let columns: Vec<_> = (0..width).map(column_name).collect();
    let mut caches = vec![None; width];
    for (index, &col) in cache_columns.iter().enumerate() {
        if let Some(slot) = caches.get_mut(col) {
            *slot = Some(index);
        }
    }
    let mut batch = Batch {
        points: vec![String::new(); cache_columns.len()],
        ..Batch::default()
    };
    let mut number = String::new();
    let mut decimals = DecimalCache::default();
    // 一行共用相同的坐标和图表索引，避免每个单元格都重新格式化行号。
    let mut coordinate = String::new();
    let mut point = String::new();
    for (offset, cells) in rows.iter().enumerate() {
        let row = first_row + offset;
        let mut started = false;
        for (col, raw) in cells.iter().enumerate() {
            let raw = raw.as_ref();
            if raw.is_empty() {
                continue;
            }
            if !started {
                coordinate.clear();
                write!(coordinate, "{}", row + 1).unwrap();
                if row > 0 {
                    point.clear();
                    write!(point, "<c:pt idx=\"{}\"><c:v>", row - 1).unwrap();
                }
                batch.rows.push_str("<row r=\"");
                batch.rows.push_str(&coordinate);
                batch.rows.push_str("\">");
                started = true;
            }
            let bounds = batch.bounds.get_or_insert((row, col, row, col));
            bounds.1 = bounds.1.min(col);
            bounds.2 = row;
            bounds.3 = bounds.3.max(col);
            batch.rows.push_str("<c r=\"");
            batch.rows.push_str(&columns[col]);
            batch.rows.push_str(&coordinate);
            batch.rows.push('"');
            let parsed = raw.trim().parse::<f64>().ok();
            let token = if let Some(value) = parsed.filter(|n| n.is_finite()) {
                decimals.format(value, &mut number);
                batch.rows.push_str("><v>");
                batch.rows.push_str(&number);
                batch.rows.push_str("</v></c>");
                batch.has_samples |= row > 0 && metrics.get(col) == Some(&true);
                number.as_str()
            } else {
                if needs_compatibility(raw) {
                    return None;
                }
                batch.rows.push_str(" t=\"inlineStr\"><is><t");
                if raw.trim() != raw {
                    batch.rows.push_str(" xml:space=\"preserve\"");
                }
                batch.rows.push('>');
                escape(raw, &mut batch.rows);
                batch.rows.push_str("</t></is></c>");
                raw
            };
            if row == 0 {
                continue;
            }
            if let Some(index) = caches[col] {
                let data = &mut batch.points[index];
                data.push_str(&point);
                if col == 0 {
                    batch.text_axis |= parsed.is_none();
                    escape(token, data);
                } else {
                    // 与旧图表一致，空白不生成点，非数字文本占原位置且显示为零。
                    data.push_str(if parsed.is_some() { token } else { "0" });
                }
                data.push_str("</c:v></c:pt>");
            }
        }
        if started {
            batch.rows.push_str("</row>");
        }
    }
    Some(batch)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn csv_boundaries_use_characters_and_keep_large_records_separate() {
        let limits = (20, MAX_COLUMNS, 32767, 131072);
        let wide = ",".repeat(MAX_COLUMNS - 1);
        let input = ["\r\n", "x,值,1\r", &wide, "n,4,5"];
        let encode_lines = |lines: &[&str]| {
            encode_csv(7, lines, &[false, false, true], &[2], &[(1, "列")], limits)
                .unwrap()
                .unwrap()
        };
        let prefix = encode_lines(&input);
        assert_eq!((prefix.consumed, prefix.width), (2, 3));
        assert_eq!(prefix.names, [(1, 8, "值".to_owned())]);
        let single = encode_lines(&input[2..]);
        assert_eq!((single.consumed, single.width), (1, MAX_COLUMNS));
        let too_wide = ",".repeat(MAX_COLUMNS);
        assert_eq!(
            encode_csv(7, &[too_wide], &[], &[], &[], limits).err(),
            Some(("columns", 8))
        );
        for (limit, expected) in [(2, "csv"), (10, "cell")] {
            assert_eq!(
                encode_csv(7, &["\n", "三字符"], &[], &[], &[], (20, 3, 2, limit)).err(),
                Some((expected, 9))
            );
        }
    }

    #[test]
    fn precision_matches_workbook_and_uses_rounded_exponent() {
        let mut text = String::new();
        for (value, expected) in [
            (-0.0, "-0"),
            (-0.00001, "-1e-05"),
            (0.0001, "0.0001"),
            (1e16, "1e+16"),
            (1.0 / 7.0, "0.1428571428571428"),
            (1.2345678901234567, "1.234567890123457"),
            (8.04, "8.039999999999999"),
            (19.999999999999996, "20"),
            (100_000_000_000_000.25, "100000000000000.2"),
            (100_000_000_000_000.75, "100000000000000.8"),
            (-1_000_000_000_000_000.5, "-1000000000000000"),
            (1_000_000_000_000_001.5, "1000000000000002"),
        ] {
            format_number(value, &mut text);
            assert_eq!(text, expected);
        }
    }

    #[test]
    fn chart_holes_do_not_shift_cells_or_count_pid_as_a_sample() {
        let rows = [vec!["a&b", "42", ""], vec![], vec!["ts", "43", "未知"]];
        let batch = encode(12, &rows, &[false, false, true], &[0, 2]).unwrap();
        assert_eq!(batch.bounds, Some((12, 0, 14, 2)));
        assert!(!batch.has_samples && batch.text_axis);
        assert!(batch.points[0].contains("a&amp;b"));
        assert_eq!(batch.points[1], "<c:pt idx=\"13\"><c:v>0</c:v></c:pt>");
        assert_eq!(column_name(26), "AA");
        assert_eq!(column_name(MAX_COLUMNS - 1), "XFD");
        assert!(!needs_compatibility("org.example_xr:worker"));
        for cell in [
            "=1",
            "_x00FE_",
            "123_456",
            "４",
            "a\rb",
            "https://example.org",
        ] {
            assert!(encode(1, &[vec![cell]], &[], &[]).is_none());
        }
    }
}
