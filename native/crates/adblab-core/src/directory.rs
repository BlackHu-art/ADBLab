//! 一次验证设备目录，后续排序与筛选只处理同一只读快照里的记录身份。

mod date;
mod parser;
pub(crate) mod text;
mod unicode14;

pub use date::key as modified_key;
pub use parser::{Error, parse};
pub use text::extension;

use std::borrow::Cow;
use std::cmp::Ordering;
use std::collections::HashSet;
use std::ops::Range;
use std::sync::Arc;

const PARENT: usize = usize::MAX;

struct Record {
    name: Range<usize>,
    modified: Range<usize>,
    size: i64,
    is_dir: bool,
    is_link: bool,
}

#[derive(Default)]
struct Storage {
    raw: String,
    records: Vec<Record>,
    folders: usize,
    links: Vec<(usize, Range<usize>)>,
    // 独立的历史 ls 入口会传入已渲染的尺寸与类型；V1 无此列，不生成全量显示字符串。
    labels: Vec<(String, String)>,
}

/// 行号排列不会改变原始记录，多个只读视图只共享当前这份数据。
#[derive(Clone)]
pub struct View {
    storage: Arc<Storage>,
    ids: Arc<[usize]>,
}

pub type Row<'a> = (
    &'a str,
    Cow<'a, str>,
    Cow<'a, str>,
    &'a str,
    i64,
    bool,
    bool,
);
pub type LegacyRow = (String, String, String, String, i64, bool, bool);

pub fn size_label(mut size: f64) -> String {
    for unit in ["B", "KB", "MB", "GB"] {
        if size < 1024.0 {
            return format!("{size:.1} {unit}");
        }
        size /= 1024.0;
    }
    format!("{size:.1} TB")
}

impl Storage {
    fn name(&self, id: usize) -> &str {
        if id == PARENT {
            ".."
        } else {
            &self.raw[self.records[id].name.clone()]
        }
    }

    fn kind(&self, id: usize) -> Cow<'_, str> {
        if id == PARENT {
            Cow::Borrowed("Folder")
        } else if let Some((label, _)) = self.labels.get(id) {
            Cow::Borrowed(label)
        } else if self.records[id].is_dir {
            Cow::Borrowed("Folder")
        } else if self.records[id].is_link {
            Cow::Borrowed("Link")
        } else {
            extension(self.name(id))
        }
    }

    fn row(&self, id: usize) -> Row<'_> {
        if id == PARENT {
            return ("..", "Folder".into(), "-".into(), "-", 0, true, false);
        }
        let record = &self.records[id];
        let size = if let Some((_, size)) = self.labels.get(id) {
            Cow::Borrowed(size.as_str())
        } else if record.is_dir {
            Cow::Borrowed("-")
        } else {
            Cow::Owned(size_label(record.size as f64))
        };
        (
            self.name(id),
            self.kind(id),
            size,
            &self.raw[record.modified.clone()],
            record.size,
            record.is_dir,
            record.is_link,
        )
    }

    fn group(&self, id: usize) -> u8 {
        if id == PARENT {
            0
        } else if self.records[id].is_dir {
            1
        } else {
            2
        }
    }
}

impl View {
    fn new(storage: Storage, ids: Vec<usize>) -> Self {
        Self {
            storage: Arc::new(storage),
            ids: ids.into(),
        }
    }

    fn reordered(&self, ids: Vec<usize>) -> Self {
        Self {
            storage: Arc::clone(&self.storage),
            ids: ids.into(),
        }
    }

    /// 只供既有调用者交付结构化记录，不解析 V1，不访问设备。
    pub fn from_entries(rows: Vec<LegacyRow>) -> Self {
        let mut storage = Storage::default();
        let mut ids = Vec::with_capacity(rows.len());
        for (name, kind, display, modified, size, is_dir, is_link) in rows {
            if name == ".." {
                ids.push(PARENT);
                continue;
            }
            let start = storage.raw.len();
            storage.raw.push_str(&name);
            let middle = storage.raw.len();
            storage.raw.push_str(&modified);
            storage.folders += usize::from(is_dir);
            storage.labels.push((kind, display));
            ids.push(storage.records.len());
            storage.records.push(Record {
                name: start..middle,
                modified: middle..storage.raw.len(),
                size,
                is_dir,
                is_link,
            });
        }
        Self::new(storage, ids)
    }

    pub fn count(&self) -> usize {
        self.ids.len()
    }

    pub fn folders(&self) -> usize {
        self.storage.folders
    }

    pub fn same_snapshot(&self, other: &Self) -> bool {
        Arc::ptr_eq(&self.storage, &other.storage) && self.count() == other.count()
    }

    pub fn links(&self) -> Vec<(&str, &str)> {
        self.storage
            .links
            .iter()
            .map(|(id, target)| (self.storage.name(*id), &self.storage.raw[target.clone()]))
            .collect()
    }

    pub fn with_parent(&self, include: bool) -> Self {
        if (self.ids.len() > self.storage.records.len()) == include {
            return self.clone();
        }
        let mut ids = Vec::with_capacity(self.storage.records.len() + usize::from(include));
        if include {
            ids.push(PARENT);
        }
        ids.extend(self.ids.iter().copied().filter(|&id| id != PARENT));
        self.reordered(ids)
    }

    pub fn rows(&self, start: usize, count: usize) -> Option<Vec<Row<'_>>> {
        let ids = self.ids.get(start..start.checked_add(count)?)?;
        Some(ids.iter().map(|&id| self.storage.row(id)).collect())
    }

    pub fn names(&self) -> Vec<&str> {
        self.ids.iter().map(|&id| self.storage.name(id)).collect()
    }

    pub fn names_at(&self, positions: &[usize]) -> Option<Vec<&str>> {
        positions
            .iter()
            .map(|&i| Some(self.storage.name(*self.ids.get(i)?)))
            .collect()
    }

    pub fn positions(&self, names: HashSet<&str>) -> Vec<usize> {
        self.ids
            .iter()
            .enumerate()
            .filter_map(|(i, &id)| names.contains(self.storage.name(id)).then_some(i))
            .collect()
    }

    pub fn filtered_indices(&self, query: &str) -> Vec<usize> {
        let needle = text::lower(query);
        self.ids
            .iter()
            .enumerate()
            .filter_map(|(i, &id)| {
                (id == PARENT
                    || needle.is_empty()
                    || text::lower(self.storage.name(id)).contains(&needle))
                .then_some(i)
            })
            .collect()
    }

    /// 只有 Qt 区域名称比较提供外部排列，必须完整、唯一且属于本视图。
    pub fn permuted(&self, positions: &[usize]) -> Option<Self> {
        if positions.len() != self.count() {
            return None;
        }
        let mut seen = vec![false; self.count()];
        let mut ids = Vec::with_capacity(self.count());
        for &position in positions {
            let id = *self.ids.get(position)?;
            if std::mem::replace(&mut seen[position], true) {
                return None;
            }
            ids.push(id);
        }
        Some(self.reordered(ids))
    }

    pub fn ordered(&self, column: &str, descending: bool) -> Option<Self> {
        let data = &self.storage;
        let direction = |ord: Ordering| if descending { ord.reverse() } else { ord };
        let mut ids = self.ids.to_vec();
        match column {
            "size" => ids.sort_by(|&a, &b| {
                let size = |id: usize| data.records.get(id).map_or(0, |r| r.size);
                data.group(a)
                    .cmp(&data.group(b))
                    .then_with(|| direction(size(a).cmp(&size(b))))
            }),
            "type" => {
                // 类型列的历史规则包含上级行，仅按未翻译的类型名比较。
                let keys: Vec<_> = (0..data.records.len()).map(|id| data.kind(id)).collect();
                let label = |id: usize| keys.get(id).map_or("Folder", |s| s.as_ref());
                ids.sort_by(|&a, &b| direction(label(a).cmp(label(b))));
            }
            "modified" => {
                let keys: Vec<_> = data
                    .records
                    .iter()
                    .map(|r| date::key(&data.raw[r.modified.clone()]))
                    .collect();
                ids.sort_by(|&a, &b| {
                    data.group(a).cmp(&data.group(b)).then_with(|| {
                        if a == PARENT {
                            return Ordering::Equal;
                        }
                        // 完整日期、缺年、未知的组序固定，仅翻转组内值。
                        let left = &keys[a];
                        let right = &keys[b];
                        left.0.cmp(&right.0).then_with(|| {
                            direction(left.1.cmp(&right.1).then_with(|| left.2.cmp(&right.2)))
                        })
                    })
                });
            }
            _ => return None,
        }
        Some(self.reordered(ids))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fmt::Write;

    #[test]
    fn size_labels_follow_python_rounding_and_are_built_by_page() {
        let mut raw = String::from("ADBLAB_LIST_V1\0");
        let edges = [1280, 1792, 0, 1, 1_i64 << 40, i64::MAX];
        for i in 0..4096 {
            let size = edges.get(i).copied().unwrap_or(4096);
            let mode = if i == 6 { "d" } else { "-" };
            write!(
                raw,
                "n{i:04}\0{mode}rw-r--r--|{size}|2026-12-01 00:00:00 +0000\n\0\0"
            )
            .unwrap();
        }
        let view = parse(raw.as_bytes()).unwrap();
        assert_eq!(view.count(), 4096);
        assert_eq!(view.storage.labels.len(), 0);
        assert_eq!(
            view.rows(0, 7)
                .unwrap()
                .into_iter()
                .map(|r| r.2)
                .collect::<Vec<_>>(),
            [
                "-",
                "1.2 KB",
                "1.8 KB",
                "0.0 B",
                "1.0 B",
                "1.0 TB",
                "8388608.0 TB"
            ]
        );
        assert!(view.rows(4095, 2).is_none());
        assert!(view.rows(usize::MAX, 2).is_none());
        assert_eq!(view.rows(4095, 1).unwrap()[0].2, "4.0 KB");
    }

    #[test]
    fn stable_groups_and_strict_dates() {
        let rows = [
            ("a", false, 5, "2024-02-29 23:59:59"),
            ("..", true, 0, "-"),
            ("b", true, 4, "1969-12-31 23:59:59"),
            ("c", false, 0, "1970-01-01 00:00:00"),
            ("d", false, 5, "2024-02-29 23:59:59"),
        ];
        let view = View::from_entries(
            rows.into_iter()
                .map(|(name, folder, size, date)| {
                    (
                        name.into(),
                        "File".into(),
                        "-".into(),
                        date.into(),
                        size,
                        folder,
                        false,
                    )
                })
                .collect(),
        );
        assert_eq!(
            view.ordered("modified", true).unwrap().ids.as_ref(),
            [PARENT, 1, 0, 3, 2]
        );
        assert_eq!(
            view.ordered("size", false).unwrap().ids.as_ref(),
            [PARENT, 1, 2, 0, 3]
        );
        assert_eq!(date::key("2026-02-29 10:10:10").0, 2);
        assert_eq!(date::key("2026-02-28 10:10:10\0").0, 2);
        for bad in [&[0, 1, 1, 2, 4][..], &[1, 2], &[0, 1, 2, 3, 5]] {
            assert!(view.permuted(bad).is_none());
        }
    }

    #[test]
    fn reservation_keeps_names_across_long_records_and_rejects_late_duplicates() {
        let mut raw = String::from("ADBLAB_LIST_V1\0");
        for i in 0..129 {
            write!(raw, "图{i}\0-rw-r--r--|1|2026-12-15 10:01:09 +0000\n\0\0").unwrap();
        }
        let entry = format!(
            "链接\0lrwxrwxrwx|1|2026-12-15 10:01:09 +0000\n\0{}\n\0",
            "x".repeat(32_768)
        );
        raw.push_str(&entry);
        let listing = parse(raw.as_bytes()).unwrap();
        assert_eq!(listing.count(), 130);
        assert_eq!(listing.names().first(), Some(&"链接"));
        assert_eq!(listing.links()[0].1.len(), 32_768);
        assert!(listing.storage.records.capacity() <= listing.count() * 2);
        raw.push_str("图0\0-rw-r--r--|2|2026-12-15 10:01:09 +0000\n\0\0");
        assert!(matches!(parse(raw.as_bytes()), Err(Error::Name)));
    }

    #[test]
    fn only_complete_records_can_be_published() {
        let header = "ADBLAB_LIST_V1\0";
        let entry = " 目录 \0drwxr-xr-x|12|2026-12-15 10:01:09.5 -0800\n\0\0";
        let raw = format!("{header}{entry}");
        assert_eq!(parse(header.as_bytes()).unwrap().count(), 0);
        let listing = parse(raw.as_bytes()).unwrap();
        let row = &listing.rows(0, 1).unwrap()[0];
        assert_eq!(row.0, " 目录 ");
        assert_eq!(row.4, 12);
        assert_eq!(row.3, "2026-12-15 10:01:09");
        assert!(row.5);
        assert!(!row.6 && listing.links().is_empty());
        for end in header.len() + 1..raw.len() {
            assert!(parse(&raw.as_bytes()[..end]).is_err());
        }
        for extra in [entry, "\0", "tail\0"] {
            assert!(parse(format!("{raw}{extra}").as_bytes()).is_err());
        }
        for invalid in ["12-1a", "12/15", "12月", "12.15"] {
            assert!(parse(raw.replace("12-15", invalid).as_bytes()).is_err());
        }
    }
}
