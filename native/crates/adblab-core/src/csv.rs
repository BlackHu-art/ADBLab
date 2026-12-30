//! 两种报告共用的 CSV 逻辑记录边界。输入已解码，跨块保留原始 CR/LF 与字段状态。

pub(crate) type Error = (&'static str, usize);

/// 普通记录借用当前输入块，带引号或被分块的记录复用各列的解码缓冲区。
pub(crate) enum Row<'a> {
    Plain(&'a str),
    Decoded(&'a [String]),
}

impl Row<'_> {
    pub fn fields(&self) -> impl Iterator<Item = &str> {
        let (plain, decoded) = match self {
            Row::Plain(line) => (Some(*line), &[][..]),
            Row::Decoded(fields) => (None, *fields),
        };
        plain
            .into_iter()
            .flat_map(|line| line.split(','))
            .chain(decoded.iter().map(String::as_str))
    }
}

#[derive(Default, PartialEq)]
enum State {
    #[default]
    Start,
    Text,
    Quoted,
    EndQuote,
}

#[derive(Default)]
pub(crate) struct Reader {
    field_limit: usize,
    column_limit: usize,
    retained: usize,
    rows: usize,
    skip_lf: bool,
    state: State,
    cells: Vec<String>,
    column: usize,
    chars: usize,
}

impl Reader {
    pub fn new(field_limit: usize, column_limit: usize) -> Self {
        Self {
            field_limit,
            column_limit,
            retained: column_limit,
            ..Self::default()
        }
    }

    /// 表头解析完只缩小后续记录的解码范围。尾列仍要参与 CSV 状态和超限检查。
    pub fn keep_first(&mut self, count: usize) {
        if count < self.retained {
            self.retained = count;
            self.cells.truncate(count);
            self.cells.shrink_to_fit();
        }
    }

    #[cfg(test)]
    pub fn rows(&self) -> usize {
        self.rows
    }

    /// 回调只接收完整记录，行号从零开始。失败时已交付的前缀有效，调用者停止使用本读取器。
    pub fn feed(
        &mut self,
        chunk: &str,
        eof: bool,
        mut accept: impl FnMut(usize, Row<'_>) -> Result<(), Error>,
    ) -> Result<(), Error> {
        for part in chunk.split_inclusive('\n') {
            let part = if std::mem::take(&mut self.skip_lf) {
                part.strip_prefix('\n').unwrap_or(part)
            } else {
                part
            };
            if part.is_empty() {
                continue;
            }
            if let Some(line) = part
                .strip_suffix('\n')
                .filter(|_| self.column == 0 && self.state == State::Start)
            {
                let line = line.strip_suffix('\r').unwrap_or(line);
                if !line.contains('"') && !line.contains('\r') {
                    if line.is_empty() {
                        accept(self.rows, Row::Decoded(&[]))?;
                    } else {
                        if line.len() >= self.column_limit
                            && line.bytes().filter(|&c| c == b',').count() >= self.column_limit
                        {
                            return Err(("columns", self.rows + 1));
                        }
                        if line.len() > self.field_limit
                            && line
                                .split(',')
                                .any(|s| s.chars().count() > self.field_limit)
                        {
                            return Err(("csv", self.rows + 1));
                        }
                        accept(self.rows, Row::Plain(line))?;
                    }
                    self.rows += 1;
                    continue;
                }
            }
            for c in part.chars() {
                if std::mem::take(&mut self.skip_lf) && c == '\n' {
                    continue;
                }
                if self.state == State::Quoted {
                    if c == '"' {
                        self.state = State::EndQuote;
                    } else {
                        self.append(c)?;
                    }
                    continue;
                }
                match c {
                    '"' if matches!(self.state, State::Start | State::EndQuote) => {
                        if self.state == State::EndQuote {
                            self.append(c)?;
                        }
                        self.state = State::Quoted;
                    }
                    ',' => self.end_field()?,
                    '\r' | '\n' => {
                        self.finish(&mut accept)?;
                        self.skip_lf = c == '\r';
                    }
                    _ => {
                        // 和非严格 CSV 方言一致，闭引号后的普通字符仍属当前字段。
                        self.state = State::Text;
                        self.append(c)?;
                    }
                }
            }
        }
        if eof && (self.column != 0 || self.state != State::Start) {
            self.finish(&mut accept)?;
        }
        Ok(())
    }

    fn append(&mut self, c: char) -> Result<(), Error> {
        if self.chars == self.field_limit {
            return Err(("csv", self.rows + 1));
        }
        if self.column < self.retained {
            if self.cells.len() == self.column {
                self.cells.push(String::new());
            }
            self.cells[self.column].push(c);
        }
        self.chars += 1;
        Ok(())
    }

    fn end_field(&mut self) -> Result<(), Error> {
        if self.column >= self.column_limit {
            return Err(("columns", self.rows + 1));
        }
        if self.column < self.retained && self.cells.len() == self.column {
            self.cells.push(String::new());
        }
        self.column += 1;
        self.chars = 0;
        self.state = State::Start;
        Ok(())
    }

    fn finish(
        &mut self,
        accept: &mut impl FnMut(usize, Row<'_>) -> Result<(), Error>,
    ) -> Result<(), Error> {
        if self.column != 0 || self.state != State::Start {
            self.end_field()?;
        }
        let row = &mut self.cells[..self.column.min(self.retained)];
        accept(self.rows, Row::Decoded(row))?;
        for cell in row {
            cell.clear();
            if cell.capacity() > 16 * 1024 {
                // 一次超长进程名不能把整列的分配高水位保留至文件末尾。
                *cell = String::new();
            }
        }
        self.column = 0;
        self.rows += 1;
        Ok(())
    }
}

/// Python 3.11 的 str.strip 还包括四种信息分隔符。数值转换自身不接受这四个字符。
pub(crate) fn strip(s: &str) -> &str {
    s.trim_matches(|c: char| c.is_whitespace() || matches!(c, '\u{1c}'..='\u{1f}'))
}

/// 接受十进制 Unicode 数字和数字间的下划线，缺失与非有限值均不构成有效采样。
pub(crate) fn number(s: &str) -> Option<f64> {
    parsed_number(s).filter(|value| value.is_finite())
}

/// 图表中的历史文本 NaN 和 inf 参与缓存类型判定，但不算有效样本。
pub(crate) fn parsed_number(s: &str) -> Option<f64> {
    let s = s.trim();
    if let Ok(value) = s.parse::<f64>() {
        return Some(value);
    }
    if s.is_ascii() && !s.contains('_') {
        return None;
    }
    let mut token = String::with_capacity(s.len());
    let mut separator = false;
    for c in s.chars() {
        if let Some(d) = crate::text::decimal(c) {
            token.push((b'0' + d as u8) as char);
            separator = false;
        } else if !separator && c == '_' && token.as_bytes().last().is_some_and(u8::is_ascii_digit)
        {
            separator = true;
        } else if !separator && c.is_ascii() {
            token.push(c);
        } else {
            return None;
        }
    }
    if separator {
        return None;
    }
    token.parse().ok()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn every_character_boundary_preserves_fields_and_row_numbers() {
        let input = "\n\"\",\"甲\r\n🧪\"\"c\",,\r\nx,\"r\"t,y\rend,\"\0";
        for (split, _) in input.char_indices() {
            let mut reader = Reader::new(30, 4);
            let mut rows = Vec::new();
            let mut receive = |i: usize, row: Row<'_>| {
                assert_eq!(i, rows.len());
                rows.push(row.fields().map(str::to_owned).collect::<Vec<_>>());
                Ok(())
            };
            reader.feed(&input[..split], false, &mut receive).unwrap();
            reader.feed(&input[split..], true, &mut receive).unwrap();
            assert_eq!(
                rows,
                [
                    vec![],
                    vec!["", "甲\r\n🧪\"c", "", ""],
                    vec!["x", "rt", "y"],
                    vec!["end", "\0"]
                ]
            );
        }
    }

    #[test]
    fn field_limit_is_in_characters_and_applies_to_unused_fields() {
        for input in ["a,🧪🧪\n2,xxy\n", "a,\"🧪🧪\"\n2,\"xxy\""] {
            let mut reader = Reader::new(2, 3);
            assert_eq!(reader.feed(input, true, |_, _| Ok(())), Err(("csv", 2)));
            assert_eq!(reader.rows(), 1);
        }
        for input in ["a,b,\n", "a,\"b\","] {
            assert_eq!(
                Reader::new(10, 2).feed(input, true, |_, _| Ok(())),
                Err(("columns", 1))
            );
        }
    }

    #[test]
    fn ignored_tail_still_obeys_field_limits_and_decoding_storage_is_released() {
        let mut reader = Reader::new(32_768, 1024);
        reader
            .feed(
                &format!("1,\"{}\",\"tail", "文".repeat(15_000)),
                false,
                |_, _| Ok(()),
            )
            .unwrap();
        reader.keep_first(2);
        let mut rows = 0;
        reader
            .feed("\nline\",4\n", false, |_, row| {
                assert_eq!(row.fields().map(str::len).collect::<Vec<_>>(), [1, 45_000]);
                rows += 1;
                Ok(())
            })
            .unwrap();
        assert_eq!(rows, 1);
        assert_eq!(reader.cells.len(), 2);
        assert!(reader.cells[1].capacity() < 45_000);
        assert_eq!(
            reader.feed(&format!("2,3,\"{}\"", "a".repeat(32_769)), true, |_, _| Ok(
                ()
            )),
            Err(("csv", 2)),
        );
    }
}
