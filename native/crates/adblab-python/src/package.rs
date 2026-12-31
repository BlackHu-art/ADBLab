//! 仅保存一次查询的不可变投影。原始转储、设备和工作线程不由快照持有。

use adblab_core::package;
use pyo3::prelude::*;
use pyo3::types::PyString;

/// 快照仅持有首条响应的包名、分类，不持有权限或设备引用。
#[pyclass(frozen, module = "_adblab_native")]
pub struct InstalledApps(package::Installed);

#[pymethods]
impl InstalledApps {
    #[staticmethod]
    fn names<'a>(py: Python<'_>, raw: &'a str) -> PyResult<Vec<&'a str>> {
        py.detach(|| package::Installed::names(raw))
            .ok_or_else(|| pyo3::exceptions::PyValueError::new_err("应用包名清单无法确认"))
    }

    #[staticmethod]
    fn paths<'a>(py: Python<'_>, raw: &'a str) -> PyResult<Vec<&'a str>> {
        py.detach(|| package::Installed::paths(raw))
            .ok_or_else(|| pyo3::exceptions::PyValueError::new_err("APK 路径响应无效"))
    }

    #[staticmethod]
    #[pyo3(signature=(action, output, stderr=None, target=None))]
    fn receipt(
        py: Python<'_>,
        action: &str,
        output: &str,
        stderr: Option<&str>,
        target: Option<&str>,
    ) -> &'static str {
        py.detach(|| package::receipt(action, output, stderr, target))
    }

    #[staticmethod]
    fn scan(py: Python<'_>, raw: &str) -> PyResult<Self> {
        py.detach(|| package::Installed::scan(raw))
            .map(Self)
            .ok_or_else(|| pyo3::exceptions::PyValueError::new_err("应用列表响应不完整"))
    }

    fn finish(&self, py: Python<'_>, raw: &str) -> PyResult<Vec<package::Row<'_>>> {
        py.detach(|| self.0.finish(raw))
            .ok_or_else(|| pyo3::exceptions::PyValueError::new_err("停用应用列表无效"))
    }
}

type Permissions = (Vec<String>, Vec<String>, Vec<(String, bool)>);

#[pyclass(frozen, get_all, module = "_adblab_native")]
pub struct PackageSnapshot {
    status: &'static str,
    package: Option<String>,
    user: Option<String>,
    label: String,
    path: Option<String>,
    metadata: (String, Option<u128>),
    version_word: String,
    code: String,
    min_sdk: String,
    target_sdk: String,
    installed: String,
    uid: String,
    user_present: bool,
    permissions: Option<Permissions>,
}

#[pymethods]
impl PackageSnapshot {
    #[staticmethod]
    #[pyo3(signature=(raw, *, window_only=false))]
    fn focus<'a>(py: Python<'_>, raw: &'a str, window_only: bool) -> (i8, &'a str) {
        py.detach(|| package::focus(raw, window_only))
    }

    #[staticmethod]
    fn badging<'a>(py: Python<'_>, raw: &'a str) -> PyResult<package::Badging<'a>> {
        py.detach(|| package::badging(raw)).ok_or_else(|| {
            pyo3::exceptions::PyValueError::new_err(
                "Expected one valid package name in APK metadata",
            )
        })
    }

    #[staticmethod]
    #[pyo3(signature=(raw, package=None, user=None, permissions=false))]
    fn parse(
        py: Python<'_>,
        raw: &str,
        package: Option<String>,
        user: Option<String>,
        permissions: bool,
    ) -> Self {
        py.detach(|| {
            let data = package::parse(raw, package.as_deref(), user.as_deref(), permissions);
            Self {
                status: data.status,
                package,
                user,
                label: data.label.into(),
                path: data.path.map(String::from),
                metadata: (data.metadata.0.into(), data.metadata.1),
                version_word: data.version_word().into(),
                code: data.code.into(),
                min_sdk: data.min_sdk.into(),
                target_sdk: data.target_sdk.into(),
                installed: data.installed.into(),
                uid: data.uid.into(),
                user_present: data.user_present,
                permissions: data.permissions.map(|(declared, requested, runtime)| {
                    (
                        declared.into_iter().map(String::from).collect(),
                        requested.into_iter().map(String::from).collect(),
                        runtime
                            .into_iter()
                            .map(|(name, state)| (name.into(), state))
                            .collect(),
                    )
                }),
            }
        })
    }

    #[staticmethod]
    fn sections(py: Python<'_>, raw: &str, markers: Vec<(String, String)>) -> Vec<(usize, String)> {
        py.detach(|| package::sections(raw, &markers))
    }

    #[staticmethod]
    fn is_permission_name(value: &Bound<'_, PyString>) -> bool {
        // 孤立代理项不能出现在有效权限名中，不用替代字符拼出新的命令目标。
        value.to_str().is_ok_and(package::permission_name)
    }
}
