//! 不依赖 Qt、Python 或文件路径的原生计算内核。

#![forbid(unsafe_code)]

pub mod adb;
mod csv;
pub mod directory;
pub mod logcat;
pub mod metrics;
pub mod package;
pub mod report;
pub mod search;

// 目录和两种查找共享固定版本的字符表，避免随宿主 Rust 的 Unicode 版本改变行为。
use directory::text;

/// 解析已由调用方核对分隔符的定长时间，目录与曲线使用同一日历范围。
fn calendar_seconds(bytes: &[u8; 19]) -> Option<i64> {
    let pair = |i: usize| {
        let a = bytes[i].wrapping_sub(b'0');
        let b = bytes[i + 1].wrapping_sub(b'0');
        (a < 10 && b < 10).then_some(u32::from(a) * 10 + u32::from(b))
    };
    let year = pair(0)? * 100 + pair(2)?;
    if year == 0 {
        return None;
    }
    let date = chrono::NaiveDate::from_ymd_opt(year as i32, pair(5)?, pair(8)?)?;
    let stamp = date.and_hms_opt(pair(11)?, pair(14)?, pair(17)?)?;
    Some(stamp.and_utc().timestamp())
}
