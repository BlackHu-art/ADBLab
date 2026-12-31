//! 按 CSV 逻辑记录解析 MobilePerf 历史，按原始采样区间作有界峰谷归并。

pub mod gfxinfo;
pub mod meminfo;
pub mod process;
pub mod sample;
mod snapshot;
mod time;
pub mod top;
pub mod traffic;

use crate::csv;

// 对齐 Python splitlines 的分隔符，状态与帧采样均忽略空行。
const LINE_BREAKS: [char; 10] = [
    '\n', '\r', '\u{b}', '\u{c}', '\u{1c}', '\u{1d}', '\u{1e}', '\u{85}', '\u{2028}', '\u{2029}',
];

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

/// 单文件读取器。列号模式用于已知布局，按列名请求时由首条完整 CSV 记录确定位置。
pub struct MetricReader {
    csv: csv::Reader,
    curves: Curves,
}

struct Curves {
    requested: Option<Vec<String>>,
    time_index: Option<usize>,
    indices: Vec<usize>,
    last_column: usize,
    limit: usize,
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
            csv: csv::Reader::new(field_limit, usize::MAX),
            curves: Curves {
                requested: None,
                time_index: Some(time_index),
                last_column: indices.iter().copied().fold(time_index, usize::max),
                limit,
                samples: vec![Series::default(); indices.len()],
                pending: vec![None; indices.len()],
                indices,
            },
        })
    }

    pub fn for_columns(columns: Vec<String>, limit: usize, field_limit: usize) -> Option<Self> {
        let mut result = Self::new(0, vec![usize::MAX; columns.len()], limit, field_limit)?;
        result.curves.requested = Some(columns);
        result.curves.time_index = None;
        Some(result)
    }

    /// 只有显式请求逐行取消时才检查回调，且在一个完整数据行生效前检查一次。
    pub fn read(
        &mut self,
        chunk: &str,
        eof: bool,
        mut stopped: impl FnMut() -> bool,
    ) -> Result<Option<usize>, csv::Error> {
        let mut count = 0;
        let curves = &mut self.curves;
        if curves.requested.is_none() {
            self.csv.keep_first(curves.last_column.saturating_add(1));
        }
        let result = self.csv.feed(chunk, eof, |i, row| {
            if let Some(keys) = curves.requested.take() {
                curves.header(&keys, row);
                if curves.time_index.is_none() {
                    return Err(("time", i));
                }
            } else {
                if stopped() {
                    return Err(("cancelled", i));
                }
                match row {
                    csv::Row::Plain(text) => curves.accept_fields(text.split(',')),
                    csv::Row::Decoded(fields) => {
                        curves.accept_fields(fields.iter().map(String::as_str))
                    }
                }
                count += 1;
            }
            Ok(())
        });
        match result {
            Err(("cancelled", _)) => Ok(None),
            Err(("time", _)) | Ok(()) => Ok(Some(count)),
            Err(err) => Err(err),
        }
    }

    pub fn missing_time(&self) -> bool {
        self.curves.requested.is_none() && self.curves.time_index.is_none()
    }

    /// 原生采样入口与 CSV 共用峰谷状态，拒绝不完整或非有限的数值行。
    pub fn add_sample(&mut self, x: f64, values: &[Option<f64>]) -> bool {
        let curves = &mut self.curves;
        if !x.is_finite()
            || values.len() != curves.pending.len()
            || values.iter().flatten().any(|y| !y.is_finite())
        {
            return false;
        }
        curves.pending.copy_from_slice(values);
        curves.commit(x);
        true
    }

    /// 只在最终保留点中取共同原点。时钟可能回拨，不能假定首点最早。
    pub fn summary(&mut self) -> (bool, Vec<bool>, Option<f64>) {
        let curves = &mut self.curves;
        for series in &mut curves.samples {
            series.compact(curves.limit);
        }
        let start = curves
            .samples
            .iter()
            .flat_map(|s| &s.points)
            .map(|p| p.0)
            .reduce(f64::min);
        (
            curves.time_index.is_some(),
            curves.indices.iter().map(|&i| i != usize::MAX).collect(),
            start,
        )
    }

    /// 归并尾段并在交付前一次性换算相对秒数，不在 Python 构造绝对时间点副本。
    pub fn take_relative(&mut self, eof: bool, origin: f64) -> Vec<Vec<Point>> {
        let curves = &mut self.curves;
        curves
            .samples
            .iter_mut()
            .map(|series| {
                if eof {
                    series.compact(curves.limit);
                }
                let mut points = std::mem::take(series).points;
                if origin != 0.0 {
                    for (x, _) in &mut points {
                        *x -= origin;
                    }
                }
                points
            })
            .collect()
    }

    #[cfg(test)]
    fn feed(&mut self, chunk: &str) -> usize {
        self.read(chunk, false, || false).unwrap().unwrap()
    }

    #[cfg(test)]
    fn take(&mut self, eof: bool) -> Vec<Vec<Point>> {
        self.take_relative(eof, 0.0)
    }
}

impl Curves {
    fn header(&mut self, keys: &[String], row: csv::Row<'_>) {
        let mut historical = None;
        for (i, column) in row.fields().map(csv::strip).enumerate() {
            if column == "datetime" && self.time_index.is_none() {
                self.time_index = Some(i);
            } else if column == "datatime" && historical.is_none() {
                historical = Some(i);
            }
            for (key, index) in keys.iter().zip(&mut self.indices) {
                if *index == usize::MAX && key == column {
                    *index = i;
                }
            }
        }
        self.time_index = self.time_index.or(historical);
        self.last_column = self
            .indices
            .iter()
            .copied()
            .filter(|&i| i != usize::MAX)
            .fold(self.time_index.unwrap_or(0), usize::max);
    }

    fn accept_fields<'a>(&mut self, fields: impl Iterator<Item = &'a str>) {
        let mut stamp = None;
        self.pending.fill(None);
        for (i, value) in fields.enumerate() {
            if Some(i) == self.time_index {
                stamp = time::timestamp(value);
                if stamp.is_none() {
                    return;
                }
            }
            for (slot, &index) in self.indices.iter().enumerate() {
                if i == index {
                    self.pending[slot] = csv::number(value);
                }
            }
            if i == self.last_column {
                break;
            }
        }
        if let Some(x) = stamp {
            self.commit(x);
        }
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
    fn samples_use_the_same_bounded_storage_as_batches() {
        let limit = 2000;
        let mut reader = MetricReader::new(0, vec![1, 2, 3], limit, 131072).unwrap();
        let mut reaches_limit = [false; 3];
        for i in 0..20000 {
            let x = i as f64;
            assert!(reader.add_sample(x, &[Some(x), Some(1.), Some(2.)]));
            for (series, reached) in reader.curves.samples.iter().zip(&mut reaches_limit) {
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
    fn dates_are_utc_and_bad_rows_do_not_hide_later_samples() {
        let mut reader = MetricReader::new(1, vec![2, 0], 2000, 131072).unwrap();
        let rows = "7,1969-12-31 23-59-59,8\r\n\n,1970_01_01_00_00_00,9\n\
                    10,1970-01-01T00:00:02,inf\n3,1970-02-29 00:00:00,4\n";
        assert_eq!(reader.feed(rows), 5);
        assert_eq!(reader.feed("9,123,1_234\n"), 1);
        assert_eq!(reader.feed("9,124,\"5\"\n"), 1);
        assert_eq!(
            reader.take(false),
            [
                vec![(-1., 8.), (0., 9.), (123., 1234.), (124., 5.)],
                vec![(-1., 7.), (2., 10.), (123., 9.), (124., 9.)]
            ]
        );
    }

    #[test]
    fn stop_at_last_requested_column_but_validate_the_whole_physical_line() {
        let mut reader = MetricReader::new(2, vec![1, 0, 1], 20, 32).unwrap();
        let mut fields = "4,5,1,package,pid,user".split(',');
        reader.curves.accept_fields(&mut fields);
        assert_eq!(fields.next(), Some("package"));
        assert_eq!(reader.feed("6,,2,\"a,b\"\r\n"), 1);
        assert_eq!(reader.feed("7,8,3,\"split\n"), 0);
        assert_eq!(reader.feed("across\nlines\"\rvalue\n"), 2);
        assert_eq!(reader.feed("7,8,4,abcdefghijklmnopqrstuvwxyz0\n"), 1);
        assert_eq!(
            reader.read("7,8,5,abcdefghijklmnopqrstuvwxyz0123456\n", true, || false),
            Err(("csv", 5))
        );
        assert_eq!(
            reader.take(true),
            [
                vec![(1., 5.), (3., 8.), (4., 8.)],
                vec![(1., 4.), (2., 6.), (3., 7.), (4., 7.)],
                vec![(1., 5.), (3., 8.), (4., 8.)]
            ]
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
        assert_eq!(reader.feed("4,\"end\"trailing,3,4\n"), 1);
        assert_eq!(
            reader.take(true),
            [
                vec![(1., 55.), (2., 60.), (3., 3.)],
                vec![(1., 2.), (2., 0.), (3., 4.)]
            ]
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
            assert!(reader.curves.samples[0].points.len() < 4000);
            assert!(reader.curves.samples[0].ends.len() <= 999);
        }
        let series = reader.take(true);
        assert!(series[0].len() <= 2000);
        assert_eq!(series[0][0], (0., 0.));
        assert!(series[0].contains(&(17., 500.)));
        assert_eq!(series[0].last(), Some(&(20000., 0.)));
    }
}
