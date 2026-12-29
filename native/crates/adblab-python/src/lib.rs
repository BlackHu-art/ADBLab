//! PyO3 只传递成批文本和有界计算结果，不在计算过程中回调 Python。

use adblab_core::metrics;
use adblab_core::report;
use pyo3::exceptions::{PyUnicodeEncodeError, PyValueError};
use pyo3::prelude::*;
use pyo3::pybacked::{PyBackedBytes, PyBackedStr};
use pyo3::types::PyString;

#[pyclass(module = "_adblab_native")]
struct MetricReader(metrics::MetricReader);

#[pymethods]
impl MetricReader {
    #[new]
    fn new(
        time_index: usize,
        indices: Vec<usize>,
        limit: usize,
        field_limit: usize,
    ) -> PyResult<Self> {
        metrics::MetricReader::new(time_index, indices, limit, field_limit)
            .map(Self)
            .ok_or_else(|| PyValueError::new_err("曲线点数上限无效"))
    }

    fn feed(&mut self, py: Python<'_>, chunk: &str) -> usize {
        py.detach(|| self.0.feed(chunk))
    }

    fn add_sample(&mut self, py: Python<'_>, stamp: f64, values: Vec<Option<f64>>) -> PyResult<()> {
        if py.detach(|| self.0.add_sample(stamp, &values)) {
            Ok(())
        } else {
            Err(PyValueError::new_err("兼容采样的时间、列数或数值无效"))
        }
    }

    fn take(&mut self, py: Python<'_>, eof: bool) -> Vec<Vec<(f64, f64)>> {
        py.detach(|| self.0.take(eof))
    }
}

type Bounds = (usize, usize, usize, usize);
type ReportBatch = (String, Vec<String>, Option<Bounds>, bool, bool);
type CsvBatch = (ReportBatch, usize, usize, Vec<(usize, usize, String)>);

fn report_parts(batch: report::Batch) -> ReportBatch {
    (
        batch.rows,
        batch.points,
        batch.bounds,
        batch.has_samples,
        batch.text_axis,
    )
}

#[pyfunction]
fn report_csv_batch(
    py: Python<'_>,
    first_row: usize,
    lines: Vec<PyBackedStr>,
    metrics: Vec<bool>,
    cache_columns: Vec<usize>,
    missing: Vec<(usize, PyBackedStr)>,
    limits: (usize, usize, usize, usize),
) -> PyResult<Option<CsvBatch>> {
    let result = py
        .detach(|| {
            report::encode_csv(
                first_row,
                &lines,
                &metrics,
                &cache_columns,
                &missing,
                limits,
            )
        })
        .map_err(PyValueError::new_err)?;
    Ok(result.map(|csv| (report_parts(csv.batch), csv.consumed, csv.width, csv.names)))
}

#[pyfunction]
fn report_batch(
    py: Python<'_>,
    first_row: usize,
    rows: Vec<Vec<PyBackedStr>>,
    metrics: Vec<bool>,
    cache_columns: Vec<usize>,
) -> Option<ReportBatch> {
    // 借用当前批次的 UTF-8 字段，释放 GIL 后只生成 XML，不访问 Python 对象或磁盘。
    py.detach(|| report::encode(first_row, &rows, &metrics, &cache_columns))
        .map(report_parts)
}

#[pyfunction]
fn log_counts(
    py: Python<'_>,
    lines: Vec<Bound<'_, PyString>>,
    query: &str,
) -> PyResult<Vec<Option<usize>>> {
    // 对长期保留的日志调用 to_str 会给每个 Python 原串常驻一份 UTF-8 缓存。
    // 编码结果只在批内存活，遇到孤立代理项仍只回退该行。
    let mut encoded = Vec::with_capacity(lines.len());
    for line in &lines {
        match line.encode_utf8() {
            Ok(bytes) => encoded.push(Some(PyBackedBytes::from(bytes))),
            Err(err) if err.is_instance_of::<PyUnicodeEncodeError>(py) => encoded.push(None),
            Err(err) => return Err(err),
        }
    }
    Ok(py.detach(|| adblab_core::search::counts(&encoded, query)))
}

#[pyfunction]
fn log_prefix(
    py: Python<'_>,
    text: &str,
    query: &str,
    rows: usize,
    total: usize,
) -> Option<Vec<usize>> {
    py.detach(|| adblab_core::search::prefix(text, query, rows, total))
}

#[pyfunction]
fn result_find(py: Python<'_>, text: &str, query: &str) -> Option<isize> {
    py.detach(|| adblab_core::search::result_find(text, query))
}

type DirectoryColumns<'a> = (
    Vec<&'a str>,
    Vec<i64>,
    Vec<&'a str>,
    Vec<bool>,
    Vec<Option<&'a str>>,
);

fn directory_columns(data: adblab_core::directory::Listing<'_>) -> DirectoryColumns<'_> {
    (
        data.names,
        data.sizes,
        data.modified,
        data.directories,
        data.links,
    )
}

#[pyfunction]
fn directory_listing<'a>(py: Python<'_>, raw: &'a [u8]) -> Option<DirectoryColumns<'a>> {
    py.detach(|| adblab_core::directory::parse(raw).map(directory_columns))
}

#[pyfunction]
fn directory_with_sizes<'a>(
    py: Python<'_>,
    raw: &'a [u8],
) -> Option<(DirectoryColumns<'a>, Option<String>)> {
    py.detach(|| {
        let listing = adblab_core::directory::parse(raw)?;
        let sizes = listing.size_labels();
        Some((directory_columns(listing), sizes))
    })
}

#[pyfunction]
fn directory_order(
    py: Python<'_>,
    groups: &[u8],
    descending: bool,
    sizes: Option<Vec<i64>>,
    dates: Option<&str>,
) -> Option<Vec<usize>> {
    py.detach(|| adblab_core::directory::order(groups, descending, sizes, dates))
}

#[pyfunction]
fn threadtime_headers(
    py: Python<'_>,
    text: &str,
    rows: usize,
) -> Option<Vec<Option<adblab_core::logcat::Header>>> {
    py.detach(|| adblab_core::logcat::headers(text, rows))
}

#[pymodule]
fn _adblab_native(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add("API_VERSION", 8)?;
    module.add_function(wrap_pyfunction!(result_find, module)?)?;
    module.add_function(wrap_pyfunction!(directory_order, module)?)?;
    module.add_function(wrap_pyfunction!(directory_listing, module)?)?;
    module.add_function(wrap_pyfunction!(directory_with_sizes, module)?)?;
    module.add_function(wrap_pyfunction!(threadtime_headers, module)?)?;
    module.add_function(wrap_pyfunction!(report_batch, module)?)?;
    module.add_function(wrap_pyfunction!(report_csv_batch, module)?)?;
    module.add_function(wrap_pyfunction!(log_counts, module)?)?;
    module.add_function(wrap_pyfunction!(log_prefix, module)?)?;
    module.add_class::<MetricReader>()
}
