//! 设备概览与输入尺寸共用整行解析。单位显示、翻译和旋转后的视口仍归调用方。

fn number(text: &str) -> Option<u64> {
    text.as_bytes()
        .first()?
        .is_ascii_digit()
        .then(|| text.parse().ok())?
}

fn positive(text: &str) -> bool {
    number(text).is_some_and(|n| n > 0)
}

#[derive(Default)]
struct Screen<'a> {
    physical: Option<[&'a str; 2]>,
    logical: Option<[&'a str; 2]>,
    dpi: Option<&'a str>,
    logical_dpi: Option<&'a str>,
}

impl<'a> Screen<'a> {
    fn read(&mut self, line: &'a str) {
        let Some((field, value)) = line.split_once(':') else {
            return;
        };
        let value = value.trim();
        match field {
            "Physical size" | "Override size" => {
                if let Some((w, h)) = value.split_once('x')
                    && positive(w)
                    && positive(h)
                {
                    if field == "Physical size" {
                        self.physical = Some([w, h]);
                    } else {
                        self.logical.get_or_insert([w, h]);
                    }
                }
            }
            "Physical density" if positive(value) => self.dpi = Some(value),
            "Override density" if positive(value) => {
                self.logical_dpi.get_or_insert(value);
            }
            _ => (),
        }
    }
}

pub fn wm_size(raw: &str) -> Option<[&str; 2]> {
    let mut screen = Screen::default();
    for line in raw.split(['\r', '\n']) {
        screen.read(line.trim());
        if screen.logical.is_some() {
            break;
        }
    }
    screen.logical.or(screen.physical)
}

fn storage(line: &str) -> Option<(u64, u64)> {
    let mut cols = line.split_whitespace();
    cols.next()?;
    let total = number(cols.next()?)?;
    let used = number(cols.next()?)?;
    let available = number(cols.next()?)?;
    number(cols.next()?.strip_suffix('%')?)?;
    cols.next()?;
    (total > 0 && used <= total && available <= total).then_some((total, available))
}

pub type Overview<'a> = (
    [&'a str; 6],
    [Option<u64>; 4],
    Option<[&'a str; 2]>,
    Option<&'a str>,
    Option<(u64, u64)>,
    Option<&'a str>,
);

/// 读取整份带标记的输出。基本属性按槽位交付，其余字段须在所属行内同时满足名称、单位和范围。
pub fn parse<'a>(raw: &'a str, markers: [&str; 5]) -> Overview<'a> {
    let mut basic = [""; 6];
    let mut slots = basic.iter_mut();
    let mut sizes = [None; 4];
    let mut screen = Screen::default();
    let (mut level, mut scale, mut status) = (None, None, None);
    let mut section = None;
    for line in raw.lines().map(str::trim) {
        if let Some(i) = markers.iter().position(|s| *s == line) {
            section = Some(i);
            continue;
        }
        match section {
            Some(0) => {
                if let Some(slot) = slots.next() {
                    *slot = line;
                }
            }
            Some(1) => {
                let Some((key, value)) = line.split_once(':') else {
                    continue;
                };
                let index = match key {
                    "MemTotal" => 0,
                    "MemAvailable" => 1,
                    _ => continue,
                };
                let mut fields = value.split_whitespace();
                let count = fields.next().and_then(number);
                if fields.next() == Some("kB") && fields.next().is_none() && sizes[index].is_none()
                {
                    sizes[index] = count;
                }
            }
            Some(2) => {
                if let Some((total, available)) = storage(line) {
                    sizes[2] = Some(total);
                    sizes[3] = Some(available);
                }
            }
            Some(3) => screen.read(line),
            Some(4) => {
                let Some((key, value)) = line.split_once(':') else {
                    continue;
                };
                let value = value.trim();
                if let Some(n) = number(value) {
                    match key {
                        "level" => level = Some(n),
                        "scale" => scale = Some(n),
                        "status" => status = Some(value),
                        _ => (),
                    }
                }
            }
            _ => (),
        }
    }
    let battery = level.zip(scale).filter(|&(l, s)| s > 0 && l <= s);
    (
        basic,
        sizes,
        screen.logical.or(screen.physical),
        screen.logical_dpi.or(screen.dpi),
        battery,
        status,
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_first_valid_override_wins_in_any_order() {
        for line in [
            "Override size: 720x1280\nPhysical size: 1440x2560",
            "Physical size: 1440x2560\r\nOverride size: 720x1280",
        ] {
            assert_eq!(wm_size(line), Some(["720", "1280"]));
            let response = format!("BASIC\n\nBrand\nMEM\nMemTotal:\n10 kB\nSCREEN\n{line}");
            let result = parse(&response, ["BASIC", "MEM", "DISK", "SCREEN", "BATTERY"]);
            assert_eq!(result.0[0..2], ["", "Brand"]);
            assert_eq!(result.1[0], None);
            assert_eq!(result.2, wm_size(line));
        }
    }
}
