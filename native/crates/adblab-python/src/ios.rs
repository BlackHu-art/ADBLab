//! 每次传入读取线程已有的批次。没有续行拼接和脱敏时复用 Python 原文。
use crate::text::{body, python};
use adblab_core::logcat::ios;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::PyString;

type Output = (
    Vec<(Py<PyString>, char, u64)>,
    Vec<Py<PyString>>,
    bool,
    ios::Control,
);

#[pyclass(module = "_adblab_native")]
pub struct IOSLogDecoder(ios::Decoder);

#[pymethods]
impl IOSLogDecoder {
    #[new]
    fn new(mask: &str) -> PyResult<Self> {
        ios::Decoder::new(mask)
            .map(Self)
            .ok_or_else(|| PyValueError::new_err("无效的日志脱敏标识"))
    }
    #[staticmethod]
    fn header(py: Python<'_>, line: &Bound<'_, PyString>) -> PyResult<(Py<PyString>, char)> {
        match ios::header(&body(line)?) {
            Some((process, level)) => Ok((python(py, &process)?, level)),
            None => Ok((PyString::new(py, "").unbind(), 'U')),
        }
    }

    fn feed(
        &mut self,
        py: Python<'_>,
        queued: Vec<(i64, Bound<'_, PyString>)>,
        generation: i64,
        requested: &str,
        connected: bool,
    ) -> PyResult<Output> {
        let raw = queued
            .iter()
            .map(|(epoch, s)| Ok((*epoch, body(s)?)))
            .collect::<PyResult<Vec<_>>>()?;
        let (entries, connected, control) =
            py.detach(|| self.0.feed(&raw, generation, requested, connected));
        let mut lines = Vec::with_capacity(entries.len());
        let mut senders = Vec::with_capacity(entries.len());
        for row in entries {
            let line = match row.replacement {
                Some(s) => python(py, &s)?,
                None => queued[row.index].1.clone().unbind(),
            };
            lines.push((line, row.level, row.pid));
            senders.push(python(py, &row.process)?);
        }
        Ok((lines, senders, connected, control))
    }
}
