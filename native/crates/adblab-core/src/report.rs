//! 逐块读取 MobilePerf 报告。只保留表头、首个有效进程名、列信息和当前块，不回放 CSV。

mod format;
mod link;
mod rich;

pub use link::Link;

use crate::csv::{self, Error, Row};
use format::{DecimalCache, capture_time, column_name, escape, excel_text};
use std::fmt::Write;

const MAX_ROWS: usize = 1_048_576;
const MAX_COLUMNS: usize = 16_384;
const MAX_CHARS: usize = 32_767;
const ROWS_PER_BATCH: usize = 1024;
const BATCH_BUDGET: usize = 256 * 1024;

pub type Limits = (usize, usize, usize, usize);
pub type Bounds = (usize, usize, usize, usize);
/// 指标列、可选名称来源（行和列）、名称缓存。坐标全部从零开始。
pub type Series = (usize, Option<(usize, usize)>, String);

#[derive(Default)]
pub struct Batch {
    pub rows: String,
    pub points: Vec<String>,
    pub links: Vec<Link>,
    pub count: usize,
    weight: usize,
}

#[derive(Default)]
pub struct Summary {
    pub rows: usize,
    pub columns: usize,
    pub widths: Vec<usize>,
    pub series: Vec<Series>,
    /// 若首列同时作为指标，额外的 None 表示首列的数值缓存，不与文本横轴混用。
    pub caches: Vec<Option<usize>>,
    pub bounds: Option<Bounds>,
    pub has_samples: bool,
    pub text_axis: bool,
    pub formulas: usize,
}

struct Package {
    row: usize,
    label: String,
}

#[derive(Default)]
struct Sheet {
    fields: Vec<String>,
    headings: Vec<String>,
    metrics: Vec<bool>,
    indices: Vec<usize>,
    cache: Vec<Option<usize>>,
    packages: Vec<Option<Package>>,
    names: Vec<String>,
    summary: Summary,
    max_rows: usize,
    max_chars: usize,
    link_style: usize,
    links: usize,
}

#[derive(Default)]
struct Scratch {
    coordinate: String,
    point: String,
    number: String,
    decimals: DecimalCache,
    plain: Vec<String>,
}

pub struct ReportReader {
    csv: csv::Reader,
    sheet: Sheet,
    scratch: Scratch,
    finished: bool,
    failed: bool,
}

impl ReportReader {
    pub fn is_number(text: &str) -> bool {
        csv::number(text).is_some()
    }

    pub fn new(fields: Vec<String>, limits: Limits, link_style: usize) -> Self {
        let (rows, columns, chars, field_limit) = limits;
        Self {
            csv: csv::Reader::new(field_limit, columns.min(MAX_COLUMNS)),
            sheet: Sheet {
                fields,
                max_rows: rows.min(MAX_ROWS),
                max_chars: chars.min(MAX_CHARS),
                link_style,
                ..Sheet::default()
            },
            scratch: Scratch::default(),
            finished: false,
            failed: false,
        }
    }

    /// 调用者按固定字符预算读入，编码后按完整记录分批交付。出错的表不能再取摘要或发布。
    pub fn feed(&mut self, chunk: &str, eof: bool) -> Result<Vec<Batch>, Error> {
        if self.finished || self.failed {
            return Err(("closed", self.sheet.summary.rows));
        }
        self.failed = true;
        let mut batches = Vec::new();
        let mut batch = Batch::default();
        let sheet = &mut self.sheet;
        self.csv.feed(chunk, eof, |row, fields| {
            if row >= sheet.max_rows {
                return Err(("rows", row + 1));
            }
            if row == 0 {
                sheet.header(fields.fields())?;
            }
            // 仅极宽行有可能独自用完预算。让这种记录单独交付，不能把前缀重复送入编码器。
            if batch.count > 0 && large_record(&fields) {
                batches.push(std::mem::take(&mut batch));
            }
            if batch.count == 0 {
                batch
                    .points
                    .resize_with(sheet.summary.caches.len(), String::new);
            }
            match fields {
                Row::Plain(line) => sheet.row(line.split(','), &mut batch, &mut self.scratch)?,
                Row::Decoded(cells) => sheet.row(
                    cells.iter().map(String::as_str),
                    &mut batch,
                    &mut self.scratch,
                )?,
            }
            if batch.count == ROWS_PER_BATCH || batch.weight >= BATCH_BUDGET {
                batches.push(std::mem::take(&mut batch));
            }
            Ok(())
        })?;
        if batch.count != 0 {
            batches.push(batch);
        }
        if eof {
            sheet.finish();
            self.finished = true;
        }
        self.failed = false;
        Ok(batches)
    }

    pub fn summary(&self) -> Option<&Summary> {
        (self.finished && !self.failed).then_some(&self.sheet.summary)
    }
}

fn large_record(row: &Row<'_>) -> bool {
    if matches!(row,Row::Plain(line) if line.len() < BATCH_BUDGET / 16 - 1) {
        return false;
    }
    row.fields().map(|s| s.chars().count() + 16).sum::<usize>() >= BATCH_BUDGET
}

impl Sheet {
    fn header<'a>(&mut self, fields: impl Iterator<Item = &'a str>) -> Result<(), Error> {
        for raw in fields {
            let width = raw.chars().count();
            if width > self.max_chars {
                return Err(("cell", 1));
            }
            let first = self.headings.is_empty();
            self.summary
                .widths
                .push((width + 2).clamp(if first { 21 } else { 10 }, 60));
            self.metrics.push(
                !first
                    && (!matches!(raw, "package" | "packagename" | "pid")
                        || self.fields.iter().any(|k| k == raw)),
            );
            self.headings.push(raw.to_owned());
        }
        self.packages.resize_with(self.headings.len(), || None);
        self.cache.resize(self.headings.len(), None);
        for key in &self.fields {
            for (i, name) in self.headings.iter().enumerate() {
                if key != name {
                    continue;
                }
                self.indices.push(i);
                if self.summary.caches.is_empty() {
                    self.summary.caches.push(Some(0));
                    self.cache[0] = Some(0);
                }
                if self.cache[i].is_none() {
                    self.cache[i] = Some(self.summary.caches.len());
                    self.summary.caches.push(Some(i));
                }
            }
        }
        if self.indices.contains(&0) {
            self.summary.caches.push(None);
        }
        Ok(())
    }

    fn finish(&mut self) {
        for (n, &col) in self.indices.iter().enumerate() {
            let heading = &self.headings[col];
            let (location, label) =
                if matches!(heading.as_str(), "pid" | "pid_cpu%" | "pid_pss(MB)") {
                    let mut package = col.checked_sub(1);
                    if let Some(i) = package.filter(|&i| i > 0 && self.headings[i] == "pid") {
                        package = Some(i - 1);
                    }
                    match package.and_then(|i| self.packages[i].as_ref().map(|p| (i, p))) {
                        Some((index, p)) => (Some((p.row, index)), p.label.clone()),
                        None => (None, format!("{heading} #{}", n + 1)),
                    }
                } else {
                    (Some((0, col)), self.headings[col].clone())
                };
            self.summary.series.push((col, location, label));
        }
    }

    fn row<'a>(
        &mut self,
        fields: impl Iterator<Item = &'a str>,
        batch: &mut Batch,
        tmp: &mut Scratch,
    ) -> Result<(), Error> {
        let row = self.summary.rows;
        let mut started = false;
        for (col, raw) in fields.enumerate() {
            if col == self.names.len() {
                self.names.push(column_name(col));
                if col < 64 {
                    tmp.plain.push(String::new());
                }
            }
            let length = raw.chars().count();
            if length > self.max_chars {
                return Err(("cell", row + 1));
            }
            batch.weight += length + 16;
            if raw.is_empty() {
                continue;
            }
            if !started {
                tmp.coordinate.clear();
                let _ = write!(tmp.coordinate, "{}", row + 1);
                if row != 0 {
                    tmp.point.clear();
                    let _ = write!(tmp.point, "<c:pt idx=\"{}\"><c:v>", row - 1);
                }
                batch.rows.push_str("<row r=\"");
                batch.rows.push_str(&tmp.coordinate);
                batch.rows.push_str("\">");
                started = true;
            }
            let bounds = self.summary.bounds.get_or_insert((row, col, row, col));
            bounds.1 = bounds.1.min(col);
            bounds.2 = row;
            bounds.3 = bounds.3.max(col);
            self.cell(col, raw, length, batch, tmp)?;
        }
        if started {
            batch.rows.push_str("</row>");
        }
        batch.count += 1;
        self.summary.rows += 1;
        self.summary.columns = self.names.len();
        Ok(())
    }

    /// 生成一份单元格和值缓存。空字段由行迭代器跳过，其原始列号仍保留。
    fn cell(
        &mut self,
        col: usize,
        raw: &str,
        length: usize,
        batch: &mut Batch,
        tmp: &mut Scratch,
    ) -> Result<(), Error> {
        let row = self.summary.rows;
        let xml = &mut batch.rows;
        xml.push_str("<c r=\"");
        xml.push_str(&self.names[col]);
        xml.push_str(&tmp.coordinate);
        xml.push('"');
        let plain = if col == 0 {
            row > 0 && capture_time(raw)
        } else {
            tmp.plain.get(col).is_some_and(|v| v == raw)
        };
        let parsed = if plain { None } else { csv::parsed_number(raw) };
        let mut numeric = parsed.is_some();
        let escaped;
        let token = if let Some(value) = parsed.filter(|n| n.is_finite()) {
            tmp.decimals.format(value, &mut tmp.number);
            xml.push_str("><v>");
            xml.push_str(&tmp.number);
            xml.push_str("</v></c>");
            self.summary.has_samples |= row > 0 && self.metrics.get(col) == Some(&true);
            tmp.number.as_str()
        } else if raw.starts_with('=') || (raw.starts_with("{=") && raw.ends_with('}')) {
            // 只保留原公式及工作簿初始缓存值，不执行任何表达式。
            let formula = if raw.starts_with('{') {
                xml.push_str("><f t=\"array\" ref=\"");
                xml.push_str(&self.names[col]);
                xml.push_str(&tmp.coordinate);
                xml.push_str("\">");
                &raw[2..raw.len() - 1]
            } else {
                xml.push_str("><f>");
                raw.trim_start_matches('=')
            };
            self.summary.formulas += 1;
            if formula.chars().any(format::control) {
                escape(&excel_text(formula), xml);
            } else {
                escape(formula, xml);
            }
            xml.push_str("</f><v>0</v></c>");
            numeric = true;
            "0"
        } else if raw.starts_with("<r>") && rich::is_run_sequence(raw) {
            escaped = excel_text(raw);
            xml.push_str(" t=\"inlineStr\"><is>");
            xml.push_str(&escaped);
            xml.push_str("</is></c>");
            escaped.as_ref()
        } else if plain {
            xml.push_str(" t=\"inlineStr\"><is><t>");
            xml.push_str(raw);
            xml.push_str("</t></is></c>");
            raw
        } else {
            escaped = self.text(col, raw, xml, &mut batch.links)?;
            let token = escaped.as_ref();
            let padded = csv::strip(token) != token;
            xml.push_str(" t=\"inlineStr\"><is><t");
            if padded {
                xml.push_str(" xml:space=\"preserve\"");
            }
            xml.push('>');
            let start = xml.len();
            escape(token, xml);
            if col > 0
                && col < tmp.plain.len()
                && !link::is_link(raw)
                && !numeric
                && !padded
                && xml.len() - start == raw.len()
                && raw == token
                && raw.len() <= 256
            {
                tmp.plain[col].clear();
                tmp.plain[col].push_str(raw);
            }
            xml.push_str("</t></is></c>");
            token
        };
        if row == 0 {
            if token != raw {
                self.headings[col] = token.to_owned();
            }
            return Ok(());
        }
        if col < self.packages.len()
            && self.packages[col].is_none()
            && matches!(self.headings[col].as_str(), "package" | "packagename")
            && raw != self.headings[col]
            && !csv::strip(raw).is_empty()
        {
            self.packages[col] = Some(Package {
                row,
                label: token.to_owned(),
            });
            self.summary.widths[col] = (length + 2).clamp(14, 60);
        }
        if let Some(&Some(index)) = self.cache.get(col) {
            let data = &mut batch.points[index];
            data.push_str(&tmp.point);
            if col == 0 {
                self.summary.text_axis |= !numeric;
                if plain {
                    data.push_str(token);
                } else {
                    escape(token, data);
                }
            } else {
                data.push_str(if numeric { token } else { "0" });
            }
            data.push_str("</c:v></c:pt>");
            if col == 0 && self.summary.caches.last() == Some(&None) {
                let values = batch.points.last_mut().ok_or(("cache", row + 1))?;
                values.push_str(&tmp.point);
                values.push_str(if numeric { token } else { "0" });
                values.push_str("</c:v></c:pt>");
            }
        }
        Ok(())
    }

    fn text<'a>(
        &mut self,
        col: usize,
        raw: &'a str,
        xml: &mut String,
        links: &mut Vec<Link>,
    ) -> Result<std::borrow::Cow<'a, str>, Error> {
        if !link::is_link(raw) {
            return Ok(excel_text(raw));
        }
        let row = self.summary.rows;
        self.links += 1;
        if self.links > 65530 {
            return Err(("url", row + 1));
        }
        let (data, label) = link::encode(raw, row, col).ok_or(("url", row + 1))?;
        links.push(data);
        let _ = write!(xml, " s=\"{}\"", self.link_style);
        Ok(std::borrow::Cow::Owned(excel_text(&label).into_owned()))
    }
}

#[cfg(test)]
mod tests;
