use super::*;

const LIMITS: Limits = (MAX_ROWS, MAX_COLUMNS, MAX_CHARS, 131072);

#[test]
fn csv_boundaries_use_characters_and_keep_large_records_separate() {
    let mut reader = ReportReader::new(vec!["pid_cpu%".into()], LIMITS, 1);
    reader
        .feed("t,package,pid_cpu%\n\n\n\n\n\n\n", false)
        .unwrap();
    let prefix = reader.feed("\r\nx,值,1\r", false).unwrap();
    assert_eq!((prefix[0].count, reader.sheet.summary.columns), (2, 3));
    let info = reader.sheet.packages[1].as_ref().unwrap();
    assert_eq!((info.row, info.label.as_str()), (8, "值"));
    let wide = ",".repeat(MAX_COLUMNS - 1);
    let single = reader.feed(&format!("{wide}\nn,4,5"), true).unwrap();
    assert_eq!(
        (single[0].count, reader.summary().unwrap().columns),
        (1, MAX_COLUMNS)
    );
    assert_eq!(single[1].count, 1);
    let mut reader = ReportReader::new(vec![], LIMITS, 1);
    reader.feed(&"\n".repeat(7), false).unwrap();
    assert_eq!(
        reader.feed(&",".repeat(MAX_COLUMNS), true).err(),
        Some(("columns", 8))
    );
    assert!(reader.summary().is_none());
    for (limit, expected) in [(2, "csv"), (10, "cell")] {
        let mut reader = ReportReader::new(vec![], (20, 3, 2, limit), 1);
        reader.feed(&"\n".repeat(7), false).unwrap();
        assert_eq!(reader.feed("\n三字符", true).err(), Some((expected, 9)));
        assert!(reader.summary().is_none());
        assert!(reader.feed("t,1", true).is_err());
    }
}

struct Encoded {
    rows: String,
    points: Vec<String>,
    bounds: Option<Bounds>,
    has_samples: bool,
    text_axis: bool,
}

/// 固定原始行号和缓存列，直接验证生产编码器的单行输出，不受外层 CSV 分块影响。
fn encode<T: AsRef<str>>(
    start: usize,
    rows: &[Vec<T>],
    metrics: &[bool],
    columns: &[usize],
) -> Result<Encoded, Error> {
    let width = rows.iter().map(Vec::len).max().unwrap_or_default();
    let mut sheet = Sheet {
        metrics: metrics.to_vec(),
        max_chars: MAX_CHARS,
        link_style: 1,
        headings: vec![String::new(); width],
        cache: (0..width)
            .map(|i| columns.iter().position(|&n| n == i))
            .collect(),
        summary: Summary {
            rows: start,
            caches: columns.iter().copied().map(Some).collect(),
            ..Summary::default()
        },
        ..Sheet::default()
    };
    let mut scratch = Scratch::default();
    let mut output = Batch {
        points: vec![String::new(); columns.len()],
        ..Batch::default()
    };
    for row in rows {
        sheet.row(row.iter().map(AsRef::as_ref), &mut output, &mut scratch)?;
    }
    let info = sheet.summary;
    Ok(Encoded {
        rows: output.rows,
        points: output.points,
        bounds: info.bounds,
        has_samples: info.has_samples,
        text_axis: info.text_axis,
    })
}

#[test]
fn capture_times_keep_text_axis_and_require_exact_ascii_layout() {
    let stamp = "2026-12-31 23-59-58";
    let batch = encode(4, &[vec![stamp], vec![], vec!["a&b"]], &[true], &[0]).unwrap();
    assert_eq!(batch.bounds, Some((4, 0, 6, 0)));
    assert!(!batch.has_samples && batch.text_axis);
    assert_eq!(
        batch.rows,
        concat!(
            "<row r=\"5\"><c r=\"A5\" t=\"inlineStr\"><is><t>2026-12-31 23-59-58</t></is></c></row>",
            "<row r=\"7\"><c r=\"A7\" t=\"inlineStr\"><is><t>a&amp;b</t></is></c></row>"
        )
    );
    assert_eq!(
        batch.points[0],
        concat!(
            "<c:pt idx=\"3\"><c:v>2026-12-31 23-59-58</c:v></c:pt>",
            "<c:pt idx=\"5\"><c:v>a&amp;b</c:v></c:pt>"
        )
    );
    let no_cache = encode(1, &[vec![stamp]], &[true], &[]).unwrap();
    assert!(!no_cache.has_samples && !no_cache.text_axis);
    let header = encode(0, &[vec![stamp]], &[], &[0]).unwrap();
    assert!(!header.text_axis && header.points[0].is_empty());
    for i in 0..stamp.len() {
        let mut changed = stamp.to_string();
        changed.replace_range(i..i + 1, "&");
        let batch = encode(1, &[vec![changed]], &[], &[0]).unwrap();
        assert!(batch.rows.contains("&amp;") && batch.points[0].contains("&amp;"));
    }
}

#[test]
fn repeated_text_preserves_the_uncached_cell_and_chart_encodings() {
    let values = [
        "org.example:child",
        "org.example:child",
        "a&b",
        "a&b",
        " 空格 ",
        " 空格 ",
        "12.50",
        "12.50",
        "NaN",
        "NaN",
        "",
        "org.example:child",
        "新进程",
        "新进程",
    ];
    let mut rows: Vec<_> = values
        .iter()
        .map(|&name| vec!["2026-12-31 23-59-58", name])
        .collect();
    let batch = encode(1, &rows, &[false, true], &[1]).unwrap();
    let mut xml = String::new();
    let mut points = String::new();
    for (i, row) in rows.iter().enumerate() {
        let one = encode(i + 1, std::slice::from_ref(row), &[false, true], &[1]).unwrap();
        xml.push_str(&one.rows);
        points.push_str(&one.points[0]);
    }
    assert_eq!(batch.rows, xml);
    assert_eq!(batch.points[0], points);
    assert!(batch.has_samples);
    rows.push(vec!["2026-12-31 23-59-59", "=1+2"]);
    let result = encode(1, &rows, &[false, true], &[1]).unwrap();
    assert!(result.rows.contains("<f>1+2</f><v>0</v>"));
    assert!(result.points[0].ends_with("<c:v>0</c:v></c:pt>"));
}

#[test]
fn chart_holes_do_not_shift_cells_or_count_pid_as_a_sample() {
    let rows = [vec!["a&b", "42", ""], vec![], vec!["ts", "43", "未知"]];
    let batch = encode(12, &rows, &[false, false, true], &[0, 2]).unwrap();
    assert_eq!(batch.bounds, Some((12, 0, 14, 2)));
    assert!(!batch.has_samples && batch.text_axis);
    assert!(batch.points[0].contains("a&amp;b"));
    assert_eq!(batch.points[1], "<c:pt idx=\"13\"><c:v>0</c:v></c:pt>");
    assert_eq!(column_name(26), "AA");
    assert_eq!(column_name(MAX_COLUMNS - 1), "XFD");
    for (cell, expected) in [
        ("org.example_xr:worker", "org.example_xr:worker"),
        ("=1", "<f>1</f>"),
        ("_x00FE_", "_x005F_x00FE_"),
        ("123_456", "<v>123456</v>"),
        ("４", "<v>4</v>"),
        ("a\rb", "a_x000D_b"),
        ("https://example.org", "s=\"1\" t=\"inlineStr\""),
    ] {
        assert!(
            encode(1, &[vec![cell]], &[], &[])
                .unwrap()
                .rows
                .contains(expected)
        );
    }
}
