//! 无状态的单次采样计算。PyO3 边界不持有设备引用或跨采集缓存。

use adblab_core::metrics::{gfxinfo, meminfo, process, sample, top, traffic};
use pyo3::exceptions::{PyOverflowError, PyValueError};
use pyo3::prelude::*;
use pyo3::pybacked::PyBackedStr;

#[pyclass(module = "_adblab_native")]
pub struct SampleMetrics;

fn bad_process_row(line: usize) -> PyErr {
    PyValueError::new_err(format!("进程表第 {line} 行格式无效"))
}

#[pymethods]
impl SampleMetrics {
    /// 每轮只返回指定名称的候选，但完整性检查覆盖整份进程表。
    #[staticmethod]
    #[pyo3(signature = (raw, names=None))]
    fn process_rows<'a>(
        py: Python<'_>,
        raw: &'a str,
        names: Option<Vec<String>>,
    ) -> PyResult<Vec<process::Row<'a>>> {
        py.detach(|| process::rows(raw, names.as_deref()))
            .map_err(bad_process_row)
    }

    /// 采样与普通列表分开，冲突证据的生命周期只覆盖本次调用。
    #[staticmethod]
    fn process_candidates<'a>(
        py: Python<'_>,
        raw: &'a str,
        names: Vec<String>,
    ) -> PyResult<(Vec<process::Row<'a>>, Vec<u32>)> {
        py.detach(|| process::candidates(raw, &names))
            .map_err(bad_process_row)
    }

    #[staticmethod]
    fn gfxinfo_frames(py: Python<'_>, raw: &str, window: &str) -> Option<Vec<[f64; 3]>> {
        py.detach(|| gfxinfo::frames(raw, window))
    }

    #[staticmethod]
    fn top_sample<'a>(
        py: Python<'_>,
        raw: &'a str,
        names: Vec<String>,
        sdk: i32,
    ) -> PyResult<top::Sample<'a>> {
        py.detach(|| top::sample(raw, &names, sdk))
            .ok_or_else(|| PyOverflowError::new_err("整机 CPU 计数超限"))
    }

    #[staticmethod]
    fn device_meminfo<'a>(py: Python<'_>, raw: &'a str, names: Vec<String>) -> meminfo::Device<'a> {
        py.detach(|| meminfo::device(raw, &names))
    }

    #[staticmethod]
    #[pyo3(signature=(raw, process=None))]
    fn process_meminfo<'a>(
        py: Python<'_>,
        raw: &'a str,
        process: Option<&str>,
    ) -> meminfo::Detail<'a> {
        py.detach(|| meminfo::detail(raw, process))
    }

    #[staticmethod]
    fn cpu(
        py: Python<'_>,
        device: Option<(u128, u128)>,
        processes: Vec<PyBackedStr>,
    ) -> PyResult<sample::Cpu> {
        py.detach(|| sample::cpu(device, &processes))
            .ok_or_else(|| PyOverflowError::new_err("整机 CPU 计数超限"))
    }

    #[staticmethod]
    fn memory(
        py: Python<'_>,
        fields: Vec<PyBackedStr>,
        sum_from: usize,
    ) -> (Vec<Option<f64>>, Option<f64>) {
        py.detach(|| sample::memory(&fields, sum_from))
    }

    #[staticmethod]
    fn status(py: Python<'_>, raw: &str) -> (bool, Option<u64>, Option<u64>, Option<u64>) {
        py.detach(|| sample::status(raw))
    }

    #[staticmethod]
    fn frames(py: Python<'_>, times: Vec<f64>, threshold: f64) -> PyResult<(u64, usize)> {
        py.detach(|| sample::frames(&times, threshold))
            .ok_or_else(|| PyValueError::new_err("帧时间或阈值无效"))
    }

    #[staticmethod]
    fn legacy_fps(frames: i128, seconds: f64) -> Option<u8> {
        sample::legacy_fps(frames, seconds)
    }

    #[staticmethod]
    fn uid_traffic(py: Python<'_>, raw: &str, uid: &str) -> (bool, [u128; 7]) {
        py.detach(|| traffic::uid(raw, uid))
    }

    #[staticmethod]
    fn device_traffic<'a>(py: Python<'_>, raw: &'a str) -> traffic::Device<'a> {
        py.detach(|| traffic::device(raw))
    }

    #[staticmethod]
    fn device_delta(
        py: Python<'_>,
        pairs: Vec<(u128, u128, u128, u128)>,
    ) -> PyResult<(u128, u128, u128)> {
        py.detach(|| sample::device_delta(&pairs))
            .ok_or_else(|| PyOverflowError::new_err("设备流量计数超限"))
    }

    #[staticmethod]
    fn uid_delta(pairs: Vec<(i128, i128)>) -> Vec<u128> {
        sample::uid_delta(&pairs)
    }
}
