//! Python 字符串的无损边界。正常文本仅借用当前批次，孤立代理码不经过 UTF-8 替换。

use adblab_core::search::{Body, Literal};
use pyo3::exceptions::{PyOverflowError, PyUnicodeEncodeError, PyValueError};
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyString};

pub fn body<'a>(s: &'a Bound<'_, PyString>) -> PyResult<Body<'a>> {
    match s.to_str() {
        Ok(text) => Ok(Body::from(text)),
        Err(e) if e.is_instance_of::<PyUnicodeEncodeError>(s.py()) => {
            let bytes = s.call_method1("encode", ("utf-32-le", "surrogatepass"))?;
            let raw = bytes.cast::<PyBytes>()?.as_bytes();
            let points = raw
                .chunks_exact(4)
                .map(|b| u32::from_le_bytes([b[0], b[1], b[2], b[3]]))
                .collect();
            Ok(Body::Points(points))
        }
        Err(e) => Err(e),
    }
}

pub fn python(py: Python<'_>, s: &Body<'_>) -> PyResult<Py<PyString>> {
    match s {
        Body::Utf8(text) => Ok(PyString::new(py, text).unbind()),
        Body::Points(points) => {
            let raw: Vec<_> = points.iter().flat_map(|n| n.to_le_bytes()).collect();
            let string =
                PyBytes::new(py, &raw).call_method1("decode", ("utf-32-le", "surrogatepass"))?;
            Ok(string.cast_into::<PyString>()?.unbind())
        }
    }
}

/// 一次查找只保留关键词和跨块前缀长度，不持有正文或 Qt 对象。
#[pyclass(module = "_adblab_native")]
pub struct ResultQuery {
    pattern: Literal,
    next: usize,
    matched: usize,
}

#[pymethods]
impl ResultQuery {
    #[new]
    fn new(py: Python<'_>, query: &Bound<'_, PyString>) -> PyResult<Self> {
        let word = body(query)?;
        let pattern = py
            .detach(|| Literal::new(&word))
            .ok_or_else(|| PyValueError::new_err("查找词不能为空"))?;
        Ok(Self {
            pattern,
            next: 0,
            matched: 0,
        })
    }

    fn scan(
        &mut self,
        py: Python<'_>,
        block: &Bound<'_, PyString>,
        start: usize,
    ) -> PyResult<Option<(usize, usize)>> {
        let chars = block.len()?;
        let next = start
            .checked_add(chars)
            .ok_or_else(|| PyOverflowError::new_err("正文位置超限"))?;
        let mut matched = if self.next == start { self.matched } else { 0 };
        let result = if self.pattern.wide(chars) {
            let bytes = block.call_method1("encode", ("utf-32-le", "surrogatepass"))?;
            let raw = bytes.cast::<PyBytes>()?.as_bytes();
            if chars.checked_mul(4) != Some(raw.len()) {
                return Err(PyValueError::new_err("正文编码长度不一致"));
            }
            py.detach(|| self.pattern.scan_wide(raw, &mut matched))
        } else {
            let text = body(block)?;
            py.detach(|| self.pattern.scan(&text, chars, &mut matched))
        };
        self.matched = matched;
        self.next = next;
        if let Some(end) = result {
            self.matched = 0;
            let right = start + end;
            let left = right
                .checked_sub(self.pattern.length())
                .ok_or_else(|| PyValueError::new_err("正文查找位置无效"))?;
            return Ok(Some((left, right)));
        }
        Ok(None)
    }
}

#[pyfunction]
pub fn result_selection(
    py: Python<'_>,
    prefix: &Bound<'_, PyString>,
    hit: &Bound<'_, PyString>,
) -> PyResult<(usize, usize)> {
    let prefix = body(prefix)?;
    let hit = body(hit)?;
    Ok(py.detach(|| {
        let split = hit.points().next() == Some(10) && prefix.points().last() == Some(13);
        let start = prefix.document_len() - usize::from(split);
        (start, start + hit.document_len())
    }))
}
