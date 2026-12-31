//! PyO3 只传递成批文本和有界计算结果。旧逐行取消回调不跨调用持有。

mod adb;
mod directory;
mod ios;
mod logcat;
mod package;
mod report;
mod samples;
mod text;

use adblab_core::metrics;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

#[pyclass(module = "_adblab_native")]
struct MetricReader(metrics::MetricReader);

#[pymethods]
impl MetricReader {
    #[new]
    #[pyo3(signature=(time_index, indices, limit, field_limit))]
    fn new(
        time_index: Option<usize>,
        indices: &Bound<'_, PyAny>,
        limit: usize,
        field_limit: usize,
    ) -> PyResult<Self> {
        let reader = if let Some(time) = time_index {
            metrics::MetricReader::new(time, indices.extract()?, limit, field_limit)
        } else {
            metrics::MetricReader::for_columns(indices.extract()?, limit, field_limit)
        };
        reader
            .map(Self)
            .ok_or_else(|| PyValueError::new_err("曲线点数上限无效"))
    }

    /// 正常批量加载释放 GIL。仅旧的逐条取消协议在本次调用期间借用回调。
    #[pyo3(signature=(chunk, *, eof=false, cancelled=None))]
    fn feed(
        &mut self,
        py: Python<'_>,
        chunk: &str,
        eof: bool,
        cancelled: Option<&Bound<'_, PyAny>>,
    ) -> PyResult<Option<usize>> {
        let result = if let Some(check) = cancelled {
            let mut error = None;
            let result = self.0.read(chunk, eof, || {
                match check.call0().and_then(|v| v.is_truthy()) {
                    Ok(stop) => stop,
                    Err(err) => {
                        error = Some(err);
                        true
                    }
                }
            });
            if let Some(err) = error {
                return Err(err);
            }
            result
        } else {
            py.detach(|| self.0.read(chunk, eof, || false))
        };
        result.map_err(PyValueError::new_err)
    }

    fn missing_time(&self) -> bool {
        self.0.missing_time()
    }

    fn summary(&mut self, py: Python<'_>) -> (bool, Vec<bool>, Option<f64>) {
        py.detach(|| self.0.summary())
    }

    fn add_sample(&mut self, py: Python<'_>, stamp: f64, values: Vec<Option<f64>>) -> PyResult<()> {
        if py.detach(|| self.0.add_sample(stamp, &values)) {
            Ok(())
        } else {
            Err(PyValueError::new_err("采样时间、列数或数值无效"))
        }
    }

    #[pyo3(signature=(eof, origin=0.0))]
    fn take(&mut self, py: Python<'_>, eof: bool, origin: f64) -> Vec<Vec<(f64, f64)>> {
        py.detach(|| self.0.take_relative(eof, origin))
    }
}

#[pyfunction]
fn reduce_extrema(py: Python<'_>, mut points: Vec<(f64, f64)>, limit: isize) -> Vec<(f64, f64)> {
    py.detach(|| {
        if limit < 0 {
            // 公共绘图入口曾接受负切片，保持相同的尾部截断语义。
            points.truncate(points.len().saturating_sub(limit.unsigned_abs()));
            points
        } else {
            metrics::reduce_extrema(points, limit as usize)
        }
    })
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
    module.add_class::<report::ReportReader>()?;
    module.add_function(wrap_pyfunction!(logcat::android_levels, module)?)?;
    module.add_class::<ios::IOSLogDecoder>()?;
    module.add_class::<logcat::LogStore>()?;
    module.add_class::<logcat::LogSnapshot>()?;
    module.add_class::<adb::DeviceListing>()?;
    module.add_class::<samples::UidBaseline>()?;
    module.add_class::<samples::DeviceBaseline>()?;
    module.add_class::<samples::SampleMetrics>()?;
    module.add_class::<package::InstalledApps>()?;
    module.add_class::<package::PackageSnapshot>()?;
    module.add_class::<MetricReader>()
}
