//! 按物理行接收 MobilePerf 的常规 CSV。遇到复杂语法时不提交该行，由调用方从原行续读。

type Point = (f64, f64);

/// 绘图时已持有完整点列，只按最终样本数分桶一次。逐点送入流式读取器会改变桶宽和峰谷位置。
pub fn reduce_extrema(mut points: Vec<Point>, limit: usize) -> Vec<Point> {
    if points.len() <= limit {
        return points;
    }
    if limit < 4 {
        if limit >= 2 {
            points.drain(1..points.len() - 1);
        } else {
            points.truncate(limit);
        }
        return points;
    }
    let mut series = Series {
        points,
        ..Series::default()
    };
    series.compact(limit);
    series.points
}

/// 单个文件的有界曲线，列顺序来自调用方已经解析的表头。
pub struct MetricReader {
    time_index: usize,
    indices: Vec<usize>,
    last_column: usize,
    limit: usize,
    field_limit: usize,
    samples: Vec<Series>,
    pending: Vec<Option<f64>>,
}

impl MetricReader {
    pub fn new(
        time_index: usize,
        indices: Vec<usize>,
        limit: usize,
        field_limit: usize,
    ) -> Option<Self> {
        if !(4..=usize::MAX / 2).contains(&limit) {
            return None;
        }
        Some(Self {
            time_index,
            last_column: indices.iter().copied().fold(time_index, usize::max),
            limit,
            field_limit,
            samples: vec![Series::default(); indices.len()],
            pending: vec![None; indices.len()],
            indices,
        })
    }

    /// 输入必须在物理行边界结束。返回已消费的行数，包括空行。
    pub fn feed(&mut self, chunk: &str) -> usize {
        let mut consumed = 0;
        for line in chunk.split_terminator('\n') {
            let line = line.strip_suffix('\r').unwrap_or(line);
            if line.len() > self.field_limit || line.contains('\r') || !self.accept(line) {
                break;
            }
            consumed += 1;
        }
        consumed
    }

    fn accept(&mut self, line: &str) -> bool {
        if line.is_empty() {
            return true;
        }
        if line.contains('"') {
            // 窗口名等非指标列只需识别边界。带引号的时间、指标或跨行记录由标准库解码。
            return quoted_fields(line)
                .is_some_and(|fields| self.accept_fields(fields.into_iter()));
        }
        self.accept_fields(line.split(','))
    }

    fn accept_fields<'a>(&mut self, fields: impl Iterator<Item = &'a str>) -> bool {
        let mut stamp = None;
        self.pending.fill(None);
        for (i, cell) in fields.enumerate() {
            let value = cell.trim();
            if i == self.time_index && !value.is_empty() {
                let Some(ts) = timestamp(value) else {
                    return false;
                };
                stamp = Some(ts);
            }
            for (slot, &index) in self.indices.iter().enumerate() {
                if i != index || value.is_empty() {
                    continue;
                }
                let Ok(number) = value.parse::<f64>() else {
                    return false;
                };
                if number.is_finite() {
                    self.pending[slot] = Some(number);
                }
            }
            // 已检查整行长度、换行和引号边界，不再拆分曲线未用的尾部进程明细。
            if i == self.last_column {
                break;
            }
        }
        // 必须整行可解析后才能更新曲线，否则兼容读取会重复追加前几列。
        if let Some(x) = stamp.filter(|x| x.is_finite()) {
            self.commit(x);
        }
        true
    }

    /// 接纳标准 CSV 读取器解出的单条特殊记录，与前后批次共享抽稀状态。
    pub fn add_sample(&mut self, x: f64, values: &[Option<f64>]) -> bool {
        if !x.is_finite()
            || values.len() != self.pending.len()
            || values.iter().flatten().any(|y| !y.is_finite())
        {
            return false;
        }
        self.pending.copy_from_slice(values);
        self.commit(x);
        true
    }

    fn commit(&mut self, x: f64) {
        for (series, y) in self.samples.iter_mut().zip(&self.pending) {
            if let Some(y) = y {
                series.points.push((x, *y));
                if series.points.len() == self.limit * 2 {
                    series.compact(self.limit);
                }
            }
        }
    }

    /// 两种交付都会取走并重置当前列。只有到达文件末尾时才归并最后的原始尾段。
    pub fn take(&mut self, eof: bool) -> Vec<Vec<Point>> {
        self.samples
            .iter_mut()
            .map(|series| {
                if eof {
                    series.compact(self.limit);
                }
                std::mem::take(series).points
            })
            .collect()
    }
}

/// 识别物理行内的完整字段，保留引号本身，避免把含逗号的窗口名拆成多个指标列。
fn quoted_fields(mut rest: &str) -> Option<Vec<&str>> {
    let mut fields = Vec::new();
    loop {
        let width = if rest.starts_with('"') {
            let mut offset = 1;
            loop {
                offset += rest[offset..].find('"')? + 1;
                if !rest[offset..].starts_with('"') {
                    break offset;
                }
                offset += 1;
            }
        } else {
            rest.find(',').unwrap_or(rest.len())
        };
        fields.push(&rest[..width]);
        if width == rest.len() {
            return Some(fields);
        }
        rest = rest[width..].strip_prefix(',')?;
    }
}

/// 常用格式精确到整秒，沿用按 UTC 解释无时区时间的约定。其他格式交回 Python。
fn timestamp(text: &str) -> Option<f64> {
    let bytes = text.as_bytes();
    if bytes.len() != 19 || !matches!(bytes[4], b'_' | b'-') {
        return text.parse().ok();
    }
    match (bytes[4], bytes[7], bytes[10], bytes[13], bytes[16]) {
        (b'_', b'_', b'_', b'_', b'_')
        | (b'-', b'-', b' ' | b'T', b'-', b'-')
        | (b'-', b'-', b' ' | b'T', b':', b':') => {}
        _ => return None,
    }
    crate::calendar_seconds(bytes.try_into().ok()?).map(|seconds| seconds as f64)
}

/// 首点和当前末点始终独立保留。每列只按本列有效样本计数，不按时间戳重排。
#[derive(Default, Clone)]
struct Series {
    points: Vec<Point>,
    /// 已归并的原始内部点数，不包括两端。
    packed: usize,
    width: usize,
    /// 每个已归并桶在 points 中的右开边界。尾段仍按原样存放。
    ends: Vec<usize>,
}

impl Series {
    fn compact(&mut self, limit: usize) {
        if self.packed == 0 && self.points.len() <= limit {
            return;
        }
        let first_raw = self.ends.last().copied().unwrap_or(1);
        let last = self.points.len() - 1;
        if first_raw == last {
            return;
        }
        let total = self.packed + (last - first_raw);
        let needed = total.div_ceil((limit - 2) / 2);
        let mut width = if self.width == 0 { needed } else { self.width };
        while width < needed {
            width = width.saturating_mul(2);
        }
        let buckets = total.div_ceil(width);
        if self.ends.len() < buckets {
            self.ends.resize(buckets, 0);
        }
        let (mut start, mut write) = (1, 1);
        for bucket in 0..buckets {
            let stop = (bucket + 1).saturating_mul(width).min(total);
            // 只倍增桶宽，历史边界恰好对齐。先读后写，不覆盖尚未读取的旧桶。
            let end = if stop < self.packed {
                self.ends[stop / self.width - 1]
            } else {
                first_raw + (stop - self.packed)
            };
            let (mut low, mut high) = (start, start);
            for i in start + 1..end {
                if self.points[i].1 < self.points[low].1 {
                    low = i;
                } else if self.points[i].1 > self.points[high].1 {
                    high = i;
                }
            }
            self.points[write] = self.points[low.min(high)];
            write += 1;
            if low != high {
                self.points[write] = self.points[low.max(high)];
                write += 1;
            }
            self.ends[bucket] = write;
            start = end;
        }
        self.points[write] = self.points[last];
        self.points.truncate(write + 1);
        self.ends.truncate(buckets);
        self.width = width;
        self.packed = total;
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn plot_reduces_once_even_if_the_input_exceeds_two_budgets() {
        let points: Vec<_> = (0..18).map(|i| (i as f64, 4.)).collect();
        assert_eq!(reduce_extrema(points.clone(), 18), points);
        assert_eq!(reduce_extrema(points.clone(), 0), []);
        assert_eq!(reduce_extrema(points.clone(), 1), [points[0]]);
        assert_eq!(reduce_extrema(points.clone(), 3), [points[0], points[17]]);
        assert_eq!(
            reduce_extrema(points, 8),
            [(0., 4.), (1., 4.), (7., 4.), (13., 4.), (17., 4.)]
        );
        let ties: Vec<_> = [9., 4., 4., 2., 2., 7., 7., 7., 7., 0.]
            .into_iter()
            .enumerate()
            .map(|(i, y)| (i as f64, y))
            .collect();
        assert_eq!(
            reduce_extrema(ties, 6),
            [(0., 9.), (1., 4.), (3., 2.), (5., 7.), (9., 0.)]
        );
    }

    #[test]
    fn compatible_samples_use_the_same_bounded_storage_as_batches() {
        let limit = 2000;
        let mut reader = MetricReader::new(0, vec![1, 2, 3], limit, 131072).unwrap();
        let mut reaches_limit = [false; 3];
        for i in 0..20000 {
            let x = i as f64;
            assert!(reader.add_sample(x, &[Some(x), Some(1.), Some(2.)]));
            for (series, reached) in reader.samples.iter().zip(&mut reaches_limit) {
                if i + 1 == limit * 2 {
                    assert_eq!(series.packed, limit * 2 - 2);
                    *reached = true;
                }
                assert!(series.points.len() < limit * 2);
                assert!(series.ends.len() <= (limit - 2) / 2);
                if series
                    .ends
                    .last()
                    .is_some_and(|end| *end + 1 == series.points.len())
                {
                    assert!(series.points.len() <= limit);
                }
            }
        }
        assert_eq!(reaches_limit, [true; 3]);
        assert!(reader.take(true).iter().all(|series| series.len() <= limit));
    }

    #[test]
    fn dates_are_utc_and_unhandled_forms_stop_at_the_original_row() {
        let mut reader = MetricReader::new(1, vec![2, 0], 2000, 131072).unwrap();
        let rows = "7,1969-12-31 23-59-59,8\r\n\n,1970_01_01_00_00_00,9\n\
                    10,1970-01-01T00:00:02,inf\n3,1970-02-29 00:00:00,4\n";
        assert_eq!(reader.feed(rows), 4);
        assert_eq!(reader.feed("9,123,1_234\n"), 0);
        assert_eq!(reader.feed("9,124,\"5\"\n"), 0);
        assert_eq!(
            reader.take(false),
            [vec![(-1., 8.), (0., 9.)], vec![(-1., 7.), (2., 10.)]]
        );
    }

    #[test]
    fn stop_at_last_requested_column_but_validate_the_whole_physical_line() {
        let mut reader = MetricReader::new(2, vec![1, 0, 1], 20, 32).unwrap();
        let mut fields = "4,5,1,package,pid,user".split(',');
        assert!(reader.accept_fields(&mut fields));
        assert_eq!(fields.next(), Some("package"));
        assert_eq!(reader.feed("6,,2,\"a,b\"\r\n"), 1);
        assert_eq!(reader.feed("7,8,3,\"split\n"), 0);
        assert_eq!(reader.feed("7,8,3,tail\rvalue\n"), 0);
        assert_eq!(reader.feed("7,8,3,abcdefghijklmnopqrstuvwxyz0\n"), 0);
        assert_eq!(
            reader.take(true),
            [vec![(1., 5.)], vec![(1., 4.), (2., 6.)], vec![(1., 5.)]]
        );
        let mut sparse = MetricReader::new(0, vec![usize::MAX, 1], 20, 32).unwrap();
        assert_eq!(sparse.feed("1,2\n"), 1);
        assert_eq!(sparse.take(true), [vec![], vec![(1., 2.)]]);
    }

    #[test]
    fn rejected_compatibility_row_does_not_change_either_series() {
        let mut reader = MetricReader::new(0, vec![1, 2], 4, 100).unwrap();
        assert!(!reader.add_sample(1., &[Some(7.)]));
        assert!(!reader.add_sample(1., &[Some(7.), Some(f64::NAN)]));
        assert!(reader.add_sample(2., &[None, Some(4.)]));
        assert_eq!(reader.feed("3,6,7\n"), 1);
        assert_eq!(
            reader.take(true),
            [vec![(3., 6.)], vec![(2., 4.), (3., 7.)]]
        );
    }

    #[test]
    fn adjacent_window_names_do_not_change_the_column_numbers() {
        let mut reader = MetricReader::new(0, vec![2, 3], 2000, 256).unwrap();
        assert_eq!(reader.feed("1,\"a,b\",55,2\r\n2,\"a\"\"b,c\",60,0\n"), 2);
        assert_eq!(reader.feed("3,\"unterminated,3,4\n"), 0);
        assert_eq!(reader.feed("4,\"end\"trailing,3,4\n"), 0);
        assert_eq!(
            reader.take(true),
            [vec![(1., 55.), (2., 60.)], vec![(1., 2.), (2., 0.)]]
        );
    }

    #[test]
    fn flat_tail_is_merged_by_raw_position_and_take_resets_both_columns() {
        let mut reader = MetricReader::new(0, vec![1, 2], 8, 256).unwrap();
        for eof in [false, true, true] {
            for i in 0..18 {
                if i % 5 == 0 {
                    assert!(reader.add_sample(i as f64, &[Some(4.), Some(0.)]));
                } else {
                    assert_eq!(reader.feed(&format!("{i},4,\n")), 1);
                }
            }
            let data = reader.take(eof);
            let times: Vec<_> = data[0].iter().map(|p| p.0 as usize).collect();
            if eof {
                assert_eq!(times, [0, 1, 11, 17]);
            } else {
                assert_eq!(times, [0, 1, 6, 11, 15, 16, 17]);
            }
            assert_eq!(data[1], [(0., 0.), (5., 0.), (10., 0.), (15., 0.)]);
        }
    }

    #[test]
    fn summary_is_bounded_even_across_partial_batches() {
        let mut reader = MetricReader::new(0, vec![1], 2000, 131072).unwrap();
        for i in 0..20001 {
            let value = if i == 17 { 500 } else { i % 100 };
            assert_eq!(reader.feed(&format!("{i},{value}\n")), 1);
            assert!(reader.samples[0].points.len() < 4000);
            assert!(reader.samples[0].ends.len() <= 999);
        }
        let series = reader.take(true);
        assert!(series[0].len() <= 2000);
        assert_eq!(series[0][0], (0., 0.));
        assert!(series[0].contains(&(17., 500.)));
        assert_eq!(series[0].last(), Some(&(20000., 0.)));
    }
}
