//! 按调用方需要一次返回完整投影，避免把设备列表逐条送回 Python 再拆分。
use adblab_core::adb;
use pyo3::prelude::*;

#[pyclass(frozen, module = "_adblab_native")]
pub struct DeviceListing(adb::Listing);

#[pymethods]
impl DeviceListing {
    #[staticmethod]
    #[pyo3(signature=(raw, *, require_header=true))]
    fn parse(py: Python<'_>, raw: &str, require_header: bool) -> Option<Self> {
        py.detach(|| adb::Listing::parse(raw, require_header))
            .map(Self)
    }

    #[staticmethod]
    fn connection(action: &str, target: &str, output: &str) -> Option<&'static str> {
        adb::connection(action, target, output)
    }

    #[staticmethod]
    fn overview<'a>(
        py: Python<'_>,
        raw: &'a str,
        markers: [String; 5],
    ) -> adb::overview::Overview<'a> {
        py.detach(|| adb::overview::parse(raw, markers.each_ref().map(String::as_str)))
    }

    #[staticmethod]
    fn wm_size(raw: &str) -> Option<[&str; 2]> {
        adb::overview::wm_size(raw)
    }

    fn online(&self) -> Vec<&str> {
        self.0.online()
    }

    #[pyo3(signature=(serial=None))]
    fn topology(&self, serial: Option<&str>) -> Vec<(&str, &str)> {
        self.0.topology(serial)
    }

    fn rows(&self) -> Vec<Vec<&str>> {
        self.0.rows()
    }

    fn ports(&self, settled: bool) -> Vec<u16> {
        self.0.ports(settled)
    }
}
