//! 仅识别原工作簿写入器产生的文本段和字体属性。未知标记作为普通文字转义，
//! 不允许跨单元格标签、外部引用、声明或自定义实体进入工作表结构。

fn escaped(text: &str) -> bool {
    !text.contains('<')
        && !text.contains("]]>")
        && text.split('&').skip(1).all(|part| {
            ["amp;", "lt;", "gt;", "quot;", "apos;"]
                .iter()
                .any(|entity| part.starts_with(entity))
        })
}

/// 原字体属性均为无正文的单值元素，颜色可同时指定明暗度。
fn style(prop: &str) -> bool {
    let (name, rest) = prop.split_once(' ').unwrap_or((prop, ""));
    if !matches!(
        name,
        "b" | "i"
            | "strike"
            | "outline"
            | "shadow"
            | "u"
            | "vertAlign"
            | "sz"
            | "color"
            | "rFont"
            | "family"
            | "scheme"
            | "condense"
            | "extend"
            | "charset"
    ) {
        return false;
    }
    let mut tail = rest.trim_matches(' ');
    let mut used = 0u8;
    while !tail.is_empty() {
        let Some((key, remainder)) = tail.split_once("=\"") else {
            return false;
        };
        let bit = match (name, key) {
            ("color", "theme" | "rgb" | "indexed" | "auto") => 1,
            ("color", "tint") => 2,
            (_, "val") => 4,
            _ => return false,
        };
        let Some((value, remainder)) = remainder.split_once('"') else {
            return false;
        };
        if used & bit != 0
            || !escaped(value)
            || (!remainder.is_empty() && !remainder.starts_with(' '))
        {
            return false;
        }
        used |= bit;
        tail = remainder.trim_start_matches(' ');
    }
    true
}

fn run(input: &str) -> Option<&str> {
    let mut inner = input.strip_prefix("<r>")?;
    if let Some(mut props) = inner.strip_prefix("<rPr>") {
        while !props.starts_with("</rPr>") {
            let (prop, rest) = props.strip_prefix('<')?.split_once("/>")?;
            if !style(prop) {
                return None;
            }
            props = rest;
        }
        inner = props.strip_prefix("</rPr>")?;
    }
    let text = inner
        .strip_prefix("<t>")
        .or_else(|| inner.strip_prefix("<t xml:space=\"preserve\">"))?;
    let (value, rest) = text.split_once("</t></r>")?;
    escaped(value).then_some(rest)
}

pub(super) fn is_run_sequence(mut input: &str) -> bool {
    if !input.starts_with("<r>") || !input.ends_with("</r>") {
        return false;
    }
    while !input.is_empty() {
        let Some(next) = run(input) else { return false };
        input = next;
    }
    true
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_complete_text_runs_and_font_properties_remain_markup() {
        assert!(is_run_sequence(
            "<r><rPr><i/><color theme=\"2\" tint=\"0.1\"/><rFont val=\"A &amp; B\"/></rPr><t>1</t></r><r><t>二</t></r>"
        ));
        for raw in [
            "<r><t>A&B</t></r>",
            "<r><t>字</t><f>2+2</f></r>",
            "<r><rPr><sz val=\"2\" val=\"3\"/></rPr><t>b</t></r>",
            "<r><t>A</t></r><r><t>&unknown;</t></r>",
            "<r><t>]]></t></r>",
        ] {
            assert!(!is_run_sequence(raw));
        }
    }
}
