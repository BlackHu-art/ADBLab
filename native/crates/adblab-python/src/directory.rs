//! 与一份不可变目录记录共享所有权。按可见页而非按单元格创建 Python 显示值。

use adblab_core::directory::{self, LegacyRow, Row, View};
use pyo3::exceptions::{PyIndexError, PyUnicodeError, PyValueError};
use pyo3::prelude::*;
use pyo3::pybacked::PyBackedStr;

#[pyclass(frozen, module = "_adblab_native")]
pub struct DirectorySnapshot(View);

#[pymethods]
impl DirectorySnapshot {
    #[staticmethod]
    fn parse(py: Python<'_>, raw: &[u8]) -> PyResult<Self> {
        py.detach(|| directory::parse(raw))
            .map(Self)
            .map_err(|err| {
                if err == directory::Error::Encoding {
                    PyUnicodeError::new_err(err.message())
                } else {
                    PyValueError::new_err(err.message())
                }
            })
    }

    #[staticmethod]
    fn from_entries(py: Python<'_>, rows: Vec<LegacyRow>) -> PyResult<Self> {
        if rows.iter().any(|r| r.4 < 0) || rows.iter().filter(|r| r.0 == "..").count() > 1 {
            return Err(PyValueError::new_err("目录记录的大小或上级条目无效"));
        }
        Ok(Self(py.detach(|| View::from_entries(rows))))
    }

    fn count(&self) -> usize {
        self.0.count()
    }

    fn folder_count(&self) -> usize {
        self.0.folders()
    }

    fn same_snapshot(&self, other: &Self) -> bool {
        self.0.same_snapshot(&other.0)
    }

    fn links(&self, py: Python<'_>) -> Vec<(&str, &str)> {
        py.detach(|| self.0.links())
    }

    fn with_parent(&self, py: Python<'_>, include: bool) -> Self {
        Self(py.detach(|| self.0.with_parent(include)))
    }

    fn rows(&self, py: Python<'_>, start: usize, count: usize) -> PyResult<Vec<Row<'_>>> {
        py.detach(|| self.0.rows(start, count))
            .ok_or_else(|| PyIndexError::new_err("目录页超出范围"))
    }

    fn names(&self, py: Python<'_>) -> Vec<&str> {
        py.detach(|| self.0.names())
    }

    fn names_at(&self, py: Python<'_>, positions: Vec<usize>) -> PyResult<Vec<&str>> {
        py.detach(|| self.0.names_at(&positions))
            .ok_or_else(|| PyIndexError::new_err("目录行号超出范围"))
    }

    fn positions(&self, py: Python<'_>, names: Vec<PyBackedStr>) -> Vec<usize> {
        py.detach(|| self.0.positions(names.iter().map(|s| &**s).collect()))
    }

    fn filtered_indices(&self, py: Python<'_>, query: &str) -> Vec<usize> {
        py.detach(|| self.0.filtered_indices(query))
    }

    fn permuted(&self, py: Python<'_>, positions: Vec<usize>) -> PyResult<Self> {
        py.detach(|| self.0.permuted(&positions))
            .map(Self)
            .ok_or_else(|| PyValueError::new_err("目录排序行号不完整、重复或超出范围"))
    }

    fn ordered(&self, py: Python<'_>, column: &str, descending: bool) -> PyResult<Self> {
        py.detach(|| self.0.ordered(column, descending))
            .map(Self)
            .ok_or_else(|| PyValueError::new_err("不支持的目录排序列"))
    }
}

#[pyfunction]
pub fn directory_modified_key(value: &str) -> (u8, Vec<u32>, String) {
    let (group, parts, label) = directory::modified_key(value);
    (
        group,
        if group == 2 {
            Vec::new()
        } else {
            parts.to_vec()
        },
        label.into_owned(),
    )
}

#[pyfunction]
pub fn directory_size_label(value: f64) -> String {
    directory::size_label(value)
}

#[pyfunction]
pub fn directory_extension(name: &str) -> String {
    directory::extension(name).into_owned()
}
