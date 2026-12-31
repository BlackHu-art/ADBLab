//! 主机 ADB 的设备列表与连接确认。只处理一次响应，目标选择和连接代次归调用方。
use std::collections::HashMap;
use std::net::{IpAddr, SocketAddr};

pub mod overview;

const HEADER: &str = "List of devices attached";

fn banner(line: &str) -> bool {
    let line = line.trim_matches([' ', '*']);
    line == "daemon started successfully" || line.starts_with("daemon not running; starting")
}

fn valid_line(line: &str) -> bool {
    if line.is_ascii() {
        return !line.bytes().any(|c| c != b'\t' && c.is_ascii_control());
    }
    !line
        .chars()
        .any(|c| c != '\t' && (c.is_control() || matches!(c, '\u{2028}' | '\u{2029}')))
}

struct Device {
    original: Box<str>,
    name_len: usize,
    online: bool,
    settled: bool,
    transport: Box<str>,
}

impl Device {
    fn name(&self) -> &str {
        // 名称是去除空白后原行的首个词，直接借用 UTF-8 边界，避免每台设备复制两次。
        &self.original[..self.name_len]
    }
}

pub struct Listing(Vec<Device>);

impl Listing {
    /// 只允许显式观察接口省略标题。任何一行有歧义都不能提交半张设备表。
    pub fn parse(raw: &str, require_header: bool) -> Option<Self> {
        let mut header = false;
        let capacity = (raw.len() / 32).min(64);
        let mut seen = HashMap::with_capacity(capacity);
        let mut devices = Vec::with_capacity(capacity);
        for line in raw.lines() {
            if !valid_line(line) {
                return None;
            }
            let line = line.trim_matches([' ', '\t']);
            if line.is_empty() || (!header && devices.is_empty() && banner(line)) {
                continue;
            }
            if line == HEADER && !header && devices.is_empty() {
                header = true;
                continue;
            }
            if require_header && !header {
                return None;
            }
            let mut fields = line.split_ascii_whitespace();
            let name = fields.next()?;
            let state = fields.next()?;
            if name.ends_with(':') || (!name.is_ascii() && name.chars().any(char::is_whitespace)) {
                return None;
            }
            match state {
                "device" | "offline" | "unauthorized" | "recovery" | "bootloader" | "sideload"
                | "host" | "rescue" | "connecting" | "authorizing" | "detached" | "unknown" => (),
                "no" if fields.next()? == "permissions" => (),
                _ => return None,
            }
            let mut transport = "";
            for field in fields {
                if let Some(id) = field.strip_prefix("transport_id:") {
                    if !transport.is_empty()
                        || id.is_empty()
                        || !id.bytes().all(|b| b.is_ascii_digit())
                    {
                        return None;
                    }
                    transport = field;
                }
            }
            if let Some(old) = seen.insert(name, (state, transport)) {
                if old != (state, transport) {
                    return None;
                }
                continue;
            }
            devices.push(Device {
                name_len: name.len(),
                online: state == "device",
                settled: matches!(state, "device" | "unauthorized"),
                transport: transport.into(),
                original: line.into(),
            });
        }
        (header || !require_header).then_some(Self(devices))
    }

    pub fn online(&self) -> Vec<&str> {
        self.0
            .iter()
            .filter(|r| r.online)
            .map(Device::name)
            .collect()
    }

    pub fn topology(&self, serial: Option<&str>) -> Vec<(&str, &str)> {
        self.0
            .iter()
            .filter(|r| r.online && serial.is_none_or(|s| s == r.name()))
            .map(|r| (r.name(), r.transport.as_ref()))
            .collect()
    }

    pub fn rows(&self) -> Vec<Vec<&str>> {
        self.0
            .iter()
            .map(|r| r.original.split('\t').collect())
            .collect()
    }

    /// 初查先剔除已有 transport。补注册后只对在线及待授权状态结束等待。
    pub fn ports(&self, settled: bool) -> Vec<u16> {
        self.0
            .iter()
            .filter(|r| !settled || r.settled)
            .filter_map(|r| {
                let (port, offset) = if let Some(port) = r.name().strip_prefix("emulator-") {
                    (port, 1)
                } else {
                    let (host, port) = r.name().rsplit_once(':')?;
                    if !matches!(host, "127.0.0.1" | "localhost" | "[::1]") {
                        return None;
                    }
                    (port, 0)
                };
                if !port.bytes().all(|c| c.is_ascii_digit()) {
                    return None;
                }
                port.parse::<u16>().ok()?.checked_add(offset)
            })
            .collect()
    }
}

fn endpoint(input: &str) -> Option<SocketAddr> {
    input.parse().ok().or_else(|| {
        let host = input
            .strip_prefix('[')
            .and_then(|s| s.strip_suffix(']'))
            .unwrap_or(input);
        host.parse::<IpAddr>()
            .ok()
            .map(|ip| SocketAddr::new(ip, 5555))
    })
}

/// 不做 DNS 查询。非 IP 名称只接受相同原文，避免把另一个端点的成功归到当前请求。
pub fn connection(action: &str, target: &str, raw: &str) -> Option<&'static str> {
    if target.is_empty() || target.chars().any(char::is_whitespace) {
        return None;
    }
    let mut result = None;
    for line in raw.lines() {
        if !valid_line(line) {
            return None;
        }
        let line = line.trim();
        if line.is_empty() || (result.is_none() && banner(line)) {
            continue;
        }
        let (kind, echoed) = match action {
            "connect" => line
                .strip_prefix("connected to ")
                .map(|s| ("connected", s))
                .or_else(|| {
                    line.strip_prefix("already connected to ")
                        .map(|s| ("already", s))
                })?,
            "disconnect" => ("disconnected", line.strip_prefix("disconnected ")?),
            _ => return None,
        };
        if result.is_some() || (target != echoed && endpoint(target)? != endpoint(echoed)?) {
            return None;
        }
        result = Some(kind);
    }
    result
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn distinct_consumers_see_one_verified_inventory() {
        let listing = Listing::parse(
            "* daemon started successfully\nList of devices attached\r\n\
            emulator-5554\toffline\n[::1]:5557\tunauthorized\n\
            error-phone\tdevice transport_id:4\nerror-phone\tdevice transport_id:4\n\
            usb\tno permissions (user is not in the plugdev group)\nrecovery-1\trecovery\n",
            true,
        )
        .unwrap();
        assert_eq!(listing.rows().len(), 5);
        assert_eq!(listing.online(), ["error-phone"]);
        assert_eq!(listing.topology(None), [("error-phone", "transport_id:4")]);
        assert!(listing.topology(Some("different")).is_empty());
        assert_eq!(listing.ports(false), [5555, 5557]);
        assert_eq!(listing.ports(true), [5557]);
        assert!(Listing::parse(HEADER, true).unwrap().online().is_empty());
        assert!(Listing::parse("ok device", true).is_none());
        assert!(Listing::parse("ok device", false).is_some());
        let sample = Listing::parse("  示例-device\tdevice", false).unwrap();
        assert_eq!(sample.online(), ["示例-device"]);
    }

    #[test]
    fn invalid_rows_invalidate_the_whole_snapshot() {
        for invalid in [
            "error: device offline",
            "bad\tstate",
            "ok\toffline",
            "x\tdevice transport_id:",
            "bad\rname\tdevice",
            "bad\u{85}name\tdevice",
            "x\tdevice transport_id:3 transport_id:4",
        ] {
            let raw = format!("{HEADER}\nok\tdevice\n{invalid}");
            assert!(Listing::parse(&raw, true).is_none(), "{invalid}");
        }
    }

    #[test]
    fn connection_receipts_require_one_matching_target() {
        assert_eq!(
            connection(
                "connect",
                "192.0.2.1",
                "already connected to 192.0.2.1:5555"
            ),
            Some("already")
        );
        assert!(connection("connect", "example.local", "connected to other.local").is_none());
        assert!(connection("disconnect", "x", "not disconnected x").is_none());
        assert!(connection("connect", "x", "connected to x\nfailed").is_none());
    }
}
