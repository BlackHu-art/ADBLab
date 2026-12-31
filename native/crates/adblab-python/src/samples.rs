//! 无状态的单次采样计算。PyO3 边界不持有设备引用或跨采集缓存。

use adblab_core::metrics::{gfxinfo, meminfo, process, sample, top, traffic};
use pyo3::exceptions::{PyOverflowError, PyValueError};
use pyo3::prelude::*;
use pyo3::pybacked::PyBackedStr;
use pyo3::types::{PyFloat, PyList};

type MemorySample<'py> = (
    [Option<f64>; 3],
    Bound<'py, PyList>,
    Option<f64>,
    Vec<Option<u32>>,
    Option<Bound<'py, PyList>>,
    Vec<usize>,
);

#[pyclass(module = "_adblab_native")]
pub struct SampleMetrics;

#[pyclass(frozen, module = "_adblab_native")]
pub struct DeviceBaseline(traffic::DeviceBaseline);

#[pyclass(frozen, module = "_adblab_native")]
pub struct UidBaseline(traffic::UidBaseline);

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
    #[pyo3(signature=(raw, window))]
    fn gfxinfo_frames(py: Python<'_>, raw: &str, window: Option<&str>) -> Option<Vec<[f64; 3]>> {
        py.detach(|| gfxinfo::frames(raw, window))
    }

    #[staticmethod]
    #[pyo3(signature=(raw, window, previous, baseline, bridge, threshold))]
    fn frame_batch(
        py: Python<'_>,
        raw: &str,
        window: Option<&str>,
        previous: f64,
        baseline: bool,
        bridge: bool,
        threshold: f64,
    ) -> Option<gfxinfo::FrameBatch> {
        py.detach(|| gfxinfo::batch(raw, window, previous, baseline, bridge, threshold))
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

    /// 原始 PID 用于写表，数值身份只由当前采集器带到下一轮。保留 Python 浮点字符串格式。
    #[staticmethod]
    #[pyo3(signature=(raw, names, previous))]
    fn memory_sample<'py>(
        py: Python<'py>,
        raw: &str,
        names: Vec<String>,
        previous: Option<Vec<Option<u32>>>,
    ) -> PyResult<MemorySample<'py>> {
        let (values, pids, total, (next, publish, changes)) = py
            .detach(|| {
                let (values, pids, total) = meminfo::device(raw, &names);
                let state = meminfo::pid_changes(&pids, previous)?;
                Some((values, pids, total, state))
            })
            .ok_or_else(|| PyValueError::new_err("内存采样目标数量或上轮 PID 无效"))?;
        let fields = PyList::empty(py);
        let event = publish.then(|| PyList::empty(py));
        for ((name, pid), value) in names.iter().zip(pids).zip(values.iter().skip(3)) {
            fields.append(name)?;
            fields.append(pid)?;
            if let Some(pss) = value {
                fields.append(PyFloat::new(py, *pss).str()?)?;
            } else {
                fields.append("")?;
            }
            if let Some(row) = &event {
                row.append(name)?;
                row.append(pid)?;
            }
        }
        Ok((
            [values[0], values[1], values[2]],
            fields,
            total,
            next,
            event,
            changes,
        ))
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
    #[pyo3(signature=(raw, previous=None))]
    fn device_step(
        py: Python<'_>,
        raw: &str,
        previous: Option<&DeviceBaseline>,
    ) -> PyResult<(DeviceBaseline, Option<[u128; 3]>)> {
        py.detach(|| traffic::device_step(raw, previous.map(|p| &p.0)))
            .map(|(state, data)| (DeviceBaseline(state), data))
            .ok_or_else(|| PyOverflowError::new_err("设备流量计数超限"))
    }

    #[staticmethod]
    #[pyo3(signature=(raw, uid, previous=None))]
    fn uid_step(
        py: Python<'_>,
        raw: &str,
        uid: &str,
        previous: Option<&UidBaseline>,
    ) -> Option<(UidBaseline, Vec<u128>)> {
        py.detach(|| traffic::uid_step(raw, uid, previous.map(|p| &p.0)))
            .map(|(state, data)| (UidBaseline(state), data))
    }
}
