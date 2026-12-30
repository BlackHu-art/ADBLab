//! PyO3 只传递成批文本和有界计算结果，不在计算过程中回调 Python。

mod directory;
mod logcat;
mod text;

use adblab_core::metrics;
use adblab_core::report;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::pybacked::PyBackedStr;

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

#[pyfunction]
fn reduce_extrema(py: Python<'_>, points: Vec<(f64, f64)>, limit: usize) -> Vec<(f64, f64)> {
    py.detach(|| metrics::reduce_extrema(points, limit))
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

#[pymodule]
fn _adblab_native(module: &Bound<'_, PyModule>) -> PyResult<()> {
    let version = env!("ADBLAB_API_VERSION")
        .parse::<u32>()
        .map_err(|_| PyValueError::new_err("原生接口版本无效"))?;
    module.add("API_VERSION", version)?;
    // 裸 Cargo 构建仅供本地开发；正式构建的身份由项目脚本计算和核验。
    module.add(
        "BUILD_ID",
        option_env!("ADBLAB_NATIVE_BUILD_ID").unwrap_or("local"),
    )?;
    module.add_function(wrap_pyfunction!(reduce_extrema, module)?)?;
    module.add_class::<text::ResultQuery>()?;
    module.add_function(wrap_pyfunction!(text::result_selection, module)?)?;
    module.add_class::<directory::DirectorySnapshot>()?;
    module.add_function(wrap_pyfunction!(directory::directory_modified_key, module)?)?;
    module.add_function(wrap_pyfunction!(directory::directory_size_label, module)?)?;
    module.add_function(wrap_pyfunction!(directory::directory_extension, module)?)?;
    module.add_function(wrap_pyfunction!(logcat::android_batch, module)?)?;
    module.add_function(wrap_pyfunction!(report_batch, module)?)?;
    module.add_function(wrap_pyfunction!(report_csv_batch, module)?)?;
    module.add_function(wrap_pyfunction!(logcat::android_levels, module)?)?;
    module.add_class::<logcat::LogStore>()?;
    module.add_class::<logcat::LogSnapshot>()?;
    module.add_class::<MetricReader>()
}
