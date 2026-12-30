//! 单个工作表对应一个读取器，调用方按块写出 XML，并在 EOF 后一次性领取表结构。

use adblab_core::report::{Bounds, Limits, Link, ReportReader as Reader, Series};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

type Batch = (Vec<u8>, Vec<Vec<u8>>, Vec<Link>, usize);
type Info = (
    usize,
    usize,
    Vec<usize>,
    Vec<Series>,
    Vec<Option<usize>>,
    Option<Bounds>,
    bool,
    bool,
    usize,
);

#[pyclass(module = "_adblab_native")]
pub struct ReportReader(Reader);

#[pymethods]
impl ReportReader {
    #[new]
    fn new(fields: Vec<String>, limits: Limits, link_style: usize) -> Self {
        Self(Reader::new(fields, limits, link_style))
    }

    #[pyo3(signature=(chunk, *, eof=false))]
    fn feed(&mut self, py: Python<'_>, chunk: &str, eof: bool) -> PyResult<Vec<Batch>> {
        let batches = py
            .detach(|| self.0.feed(chunk, eof))
            .map_err(PyValueError::new_err)?;
        Ok(batches
            .into_iter()
            .map(|batch| {
                (
                    batch.rows.into_bytes(),
                    batch.points.into_iter().map(String::into_bytes).collect(),
                    batch.links,
                    batch.count,
                )
            })
            .collect())
    }

    fn summary(&self) -> PyResult<Info> {
        let info = self
            .0
            .summary()
            .ok_or_else(|| PyValueError::new_err("报告工作表未完整编码"))?;
        Ok((
            info.rows,
            info.columns,
            info.widths.clone(),
            info.series.clone(),
            info.caches.clone(),
            info.bounds,
            info.has_samples,
            info.text_axis,
            info.formulas,
        ))
    }

    #[staticmethod]
    fn is_number(text: &str) -> bool {
        Reader::is_number(text)
    }
}
