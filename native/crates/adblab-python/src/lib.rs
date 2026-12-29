//! PyO3 只传递成批文本和有界计算结果，不在计算过程中回调 Python。

use adblab_core::metrics;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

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
fn log_prefix(
    py: Python<'_>,
    text: &str,
    query: &str,
    rows: usize,
    total: usize,
) -> Option<Vec<usize>> {
    py.detach(|| adblab_core::search::prefix(text, query, rows, total))
}

#[pymodule]
fn _adblab_native(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add("API_VERSION", 2)?;
    module.add_function(wrap_pyfunction!(log_prefix, module)?)?;
    module.add_class::<MetricReader>()
}
