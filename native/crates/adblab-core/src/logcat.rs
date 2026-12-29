//! 仅识别标准 threadtime 头。设备、筛选代次、允许的 PID 和原文均由调用方持有。

pub type Header = (char, u32);

/// 最后一个等级也必须有空白分隔符，不能把截断的行首判为完整日志头。
fn field(input: &[u8]) -> Option<(&[u8], &[u8])> {
    let end = input.iter().position(u8::is_ascii_whitespace)?;
    let (token, rest) = input.split_at(end);
    Some((token, rest.trim_ascii_start()))
}

fn digits(token: &[u8]) -> bool {
    !token.is_empty() && token.iter().all(u8::is_ascii_digit)
}

fn parse(text: &str) -> Option<Header> {
    let (date, rest) = field(text.as_bytes())?;
    if date.len() != 5 || date[2] != b'-' || !digits(&date[..2]) || !digits(&date[3..]) {
        return None;
    }
    let (time, rest) = field(rest)?;
    if time.len() < 10
        || time[2] != b':'
        || time[5] != b':'
        || time[8] != b'.'
        || !digits(&time[..2])
        || !digits(&time[3..5])
        || !digits(&time[6..8])
        || !digits(&time[9..])
    {
        return None;
    }
    let (pid, rest) = field(rest)?;
    let (tid, rest) = field(rest)?;
    let (level, _) = field(rest)?;
    if !digits(pid) || !digits(tid) || level.len() != 1 || !b"VDIWEAFS".contains(&level[0]) {
        return None;
    }
    Some((
        level[0] as char,
        std::str::from_utf8(pid).ok()?.parse().ok()?,
    ))
}

/// 分隔符出现在原文中时整批回退，不允许将解析结果错配给下一行。
pub fn headers(text: &str, count: usize) -> Option<Vec<Option<Header>>> {
    let mut result = Vec::with_capacity(count.min(100));
    for line in text.split('\0') {
        if result.len() == count {
            return None;
        }
        result.push(parse(line));
    }
    (result.len() == count).then_some(result)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn unrecognized_fields_keep_their_slot() {
        let line = "12-07 10:16:23.123  0012  13\tE 内容";
        assert_eq!(parse(line), Some(('E', 12)));
        for bad in [
            "",
            "E/App",
            "12-07 10:16:23.123 +12 13 E tag",
            "12-07 10:16:23.123 12 13 E",
        ] {
            let text = format!("{bad}\0{line}");
            assert_eq!(headers(&text, 2), Some(vec![None, Some(('E', 12))]));
            assert_eq!(headers(&text, 1), None);
        }
    }
}
