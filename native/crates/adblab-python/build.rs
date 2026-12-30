//! API 号由 Python 加载器定义。编译时读取字面量，不执行 Python 或导入未安装的扩展。

use std::{error::Error, fs};

fn main() -> Result<(), Box<dyn Error>> {
    const LOADER: &str = "../../../core/native_backend.py";
    println!("cargo:rerun-if-changed={LOADER}");
    println!("cargo:rerun-if-env-changed=ADBLAB_NATIVE_BUILD_ID");
    let source = fs::read_to_string(LOADER)?;
    let api: u32 = source
        .lines()
        .find_map(|line| line.strip_prefix("API_VERSION = "))
        .ok_or("未找到原生接口版本")?
        .trim()
        .parse()?;
    println!("cargo:rustc-env=ADBLAB_API_VERSION={api}");
    Ok(())
}
