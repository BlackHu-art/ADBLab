//! 采集线程交付有界原文批次。页面独占 LogStore，后台导出只读独立的 LogSnapshot。

use crate::text::{body, python};
use adblab_core::logcat::{self, Export, Input, Pid, Record, Store};
use adblab_core::search::{Query, Run};
use pyo3::exceptions::{PyIndexError, PyOverflowError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyInt, PyString};

type Entry = (Py<PyString>, char, Py<PyInt>);
type Batch = (Vec<Entry>, Option<usize>);
type Window = (usize, Option<usize>, usize, usize);

fn pid(value: &Bound<'_, PyInt>) -> PyResult<Pid> {
    match value.extract::<u64>() {
        Ok(n) => Ok(Pid::Small(n)),
        Err(e) if e.is_instance_of::<PyOverflowError>(value.py()) => {
            Ok(Pid::Wide(value.str()?.to_str()?.to_owned()))
        }
        Err(e) => Err(e),
    }
}

fn number(py: Python<'_>, value: &Pid) -> PyResult<Py<PyInt>> {
    match value {
        Pid::Small(n) => Ok(n.into_pyobject(py)?.unbind()),
        Pid::Wide(decimal) => Ok(py
            .get_type::<PyInt>()
            .call1((decimal,))?
            .cast_into::<PyInt>()?
            .unbind()),
    }
}

#[pyfunction]
pub fn android_batch(
    py: Python<'_>,
    queued: Vec<(i64, Bound<'_, PyString>)>,
    generation: i64,
    pids: Option<Vec<Bound<'_, PyInt>>>,
    digit_limit: usize,
) -> PyResult<Batch> {
    let rows = queued
        .iter()
        .map(|(version, text)| Ok((*version, body(text)?)))
        .collect::<PyResult<Vec<_>>>()?;
    let allowed = pids
        .as_ref()
        .map(|values| values.iter().map(pid).collect::<PyResult<_>>())
        .transpose()?;
    let accepted = py.detach(|| logcat::accepted(&rows, generation, allowed.as_ref(), digit_limit));
    let first = accepted.iter().position(|(_, h)| h.first);
    let entries = accepted
        .into_iter()
        .map(|(i, h)| Ok((queued[i].1.clone().unbind(), h.level, number(py, &h.pid)?)))
        .collect::<PyResult<_>>()?;
    Ok((entries, first))
}

#[pyfunction]
pub fn android_levels(py: Python<'_>, lines: Vec<Bound<'_, PyString>>) -> PyResult<Vec<char>> {
    let text = lines.iter().map(body).collect::<PyResult<Vec<_>>>()?;
    Ok(py.detach(|| text.iter().map(|s| logcat::parse(s, 20).level).collect()))
}

#[pyclass(frozen, module = "_adblab_native")]
pub struct LogSnapshot(Export);

#[pymethods]
impl LogSnapshot {
    fn count(&self) -> usize {
        self.0.lines().len()
    }

    fn lines(&self, py: Python<'_>, start: usize, count: usize) -> PyResult<Vec<Py<PyString>>> {
        self.0
            .lines()
            .iter()
            .skip(start)
            .take(count)
            .map(|s| python(py, s))
            .collect()
    }
}

#[pyclass(module = "_adblab_native")]
pub struct LogStore(Store);

fn index_error() -> PyErr {
    PyIndexError::new_err("日志记录不存在")
}

fn limit_error() -> PyErr {
    PyValueError::new_err("日志容量必须为正数")
}

fn entry(py: Python<'_>, record: &Record) -> PyResult<Entry> {
    Ok((
        python(py, &record.text)?,
        record.level,
        number(py, &record.pid)?,
    ))
}

#[pymethods]
impl LogStore {
    #[new]
    fn new(limit: usize) -> PyResult<Self> {
        Store::new(limit).map(Self).ok_or_else(limit_error)
    }

    fn __len__(&self) -> usize {
        self.0.rows().len()
    }

    fn __getitem__(&self, py: Python<'_>, index: isize) -> PyResult<Entry> {
        let pos = if index < 0 {
            self.0
                .rows()
                .len()
                .checked_add_signed(index)
                .ok_or_else(index_error)?
        } else {
            index as usize
        };
        entry(py, self.0.rows().get(pos).ok_or_else(index_error)?)
    }

    fn limit(&self) -> usize {
        self.0.limit()
    }

    fn records(
        &self,
        py: Python<'_>,
        start: usize,
        count: usize,
    ) -> PyResult<Vec<(u64, Entry, String)>> {
        self.0
            .rows()
            .iter()
            .skip(start)
            .take(count)
            .map(|r| Ok((r.id, entry(py, r)?, r.sender.clone())))
            .collect()
    }

    fn visible_count(&self) -> usize {
        self.0.size()
    }

    fn visible_id(&self, row: usize) -> PyResult<u64> {
        Ok(self.0.row(row).ok_or_else(index_error)?.id)
    }

    fn position(&self, record_id: u64) -> Option<usize> {
        self.0.position(record_id)
    }

    fn append(
        &mut self,
        py: Python<'_>,
        lines: Vec<(Bound<'_, PyString>, char, Bound<'_, PyInt>)>,
        senders: Vec<String>,
    ) -> PyResult<(usize, usize)> {
        if !senders.is_empty() && senders.len() != lines.len() {
            return Err(PyValueError::new_err("进程与日志行数不一致"));
        }
        let mut sender = senders.into_iter();
        let batch = lines
            .iter()
            .map(|(s, level, value)| {
                Ok(Input {
                    text: body(s)?.owned(),
                    level: *level,
                    pid: pid(value)?,
                    sender: sender.next().unwrap_or_default(),
                })
            })
            .collect::<PyResult<Vec<_>>>()?;
        py.detach(|| self.0.append(batch))
            .ok_or_else(|| PyOverflowError::new_err("日志记录编号超限"))
    }

    fn clear(&mut self, py: Python<'_>) {
        py.detach(|| self.0.clear());
    }

    fn resize(&mut self, py: Python<'_>, limit: usize) -> PyResult<(usize, usize)> {
        py.detach(|| self.0.resize(limit)).ok_or_else(limit_error)
    }

    fn discard_from(&mut self, py: Python<'_>, keep: usize) -> bool {
        py.detach(|| self.0.discard_from(keep))
    }

    fn filter(&mut self, py: Python<'_>, levels: String, process: String) -> bool {
        py.detach(|| self.0.filter(levels, process))
    }

    fn set_query(&mut self, py: Python<'_>, query: &Bound<'_, PyString>) -> PyResult<bool> {
        let text = body(query)?;
        Ok(py.detach(|| self.0.set_query(Query::new(&text))))
    }

    fn indexing(&self) -> bool {
        self.0.indexing()
    }

    fn total(&self) -> usize {
        self.0.total()
    }

    fn index_block(
        &mut self,
        py: Python<'_>,
        rows: usize,
        chars: usize,
    ) -> PyResult<(usize, usize, usize)> {
        if rows == 0 || chars == 0 {
            return Err(PyValueError::new_err("日志分片大小必须为正数"));
        }
        Ok(py.detach(|| self.0.index(rows, chars)))
    }

    fn select(&self, index: usize) -> PyResult<(usize, usize)> {
        self.0.select(index).ok_or_else(index_error)
    }

    fn occurrence(&self, record_id: u64, which: usize) -> Option<usize> {
        self.0.occurrence(record_id, which)
    }

    fn span(&self, py: Python<'_>, row: usize, which: usize) -> Option<(usize, usize)> {
        py.detach(|| self.0.span(row, which))
    }

    fn hit_rows(&self, start: usize, end: usize) -> Vec<usize> {
        self.0.hit_rows(start, end)
    }

    fn highlights(&self, py: Python<'_>, windows: Vec<Window>) -> PyResult<Vec<Vec<Run>>> {
        py.detach(|| {
            windows
                .into_iter()
                .map(|(row, which, left, right)| self.0.runs(row, which, left, right))
                .collect::<Option<_>>()
        })
        .ok_or_else(index_error)
    }

    fn export_snapshot(&self, py: Python<'_>) -> LogSnapshot {
        LogSnapshot(py.detach(|| self.0.export()))
    }

    fn levels(&self, start: usize, count: usize) -> String {
        self.0.levels(start, count)
    }

    fn char_count(&self, start: usize, count: usize) -> usize {
        self.0.char_count(start, count)
    }

    fn sync_display(
        &mut self,
        drop: usize,
        keep: usize,
        start: usize,
        count: usize,
    ) -> PyResult<()> {
        self.0
            .sync_display(drop, keep, start, count)
            .ok_or_else(index_error)
    }

    fn display_text(&self, py: Python<'_>, start: usize, count: usize) -> PyResult<Py<PyString>> {
        let line = py
            .detach(|| self.0.display_text(start, count))
            .ok_or_else(index_error)?;
        python(py, &line)
    }

    fn display(
        &self,
        py: Python<'_>,
        start: usize,
        limit: usize,
        budget: usize,
        allow_first: bool,
    ) -> PyResult<(usize, Py<PyString>)> {
        let (count, text) = py.detach(|| self.0.display(start, limit, budget, allow_first));
        Ok((count, python(py, &text)?))
    }
}
