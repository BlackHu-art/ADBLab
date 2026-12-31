//! 页面独占的有界日志缓存。可见队列只存原始行号，导出只延长点击时命中正文的寿命。

use super::Pid;
use crate::search::{Body, Line, Query, Run};
use std::collections::VecDeque;
use std::sync::Arc;

pub struct Input {
    pub text: Line,
    pub level: char,
    pub pid: Pid,
    pub sender: String,
}

pub struct Record {
    pub id: u64,
    pub text: Arc<Line>,
    pub level: char,
    pub pid: Pid,
    pub sender: String,
    chars: usize,
    epoch: u64,
    hits: usize,
}

impl Record {
    fn new(id: u64, input: Input) -> Self {
        Self {
            id,
            chars: input.text.chars(),
            text: Arc::new(input.text),
            level: input.level,
            pid: input.pid,
            sender: input.sender,
            epoch: 0,
            hits: 0,
        }
    }

    fn visible(&self, levels: &str, process: &str) -> bool {
        (levels.is_empty() || levels.contains(self.level))
            && (process.is_empty() || process == self.sender)
    }
}

pub struct Export(Vec<Arc<Line>>);

impl Export {
    pub fn lines(&self) -> &[Arc<Line>] {
        &self.0
    }
}

pub struct Store {
    limit: usize,
    next_id: u64,
    // 排版可晚于采集。只为仍能被选中和复制的 Qt 行保留引用，随显示提交释放。
    displayed: VecDeque<Arc<Line>>,
    rows: VecDeque<Record>,
    // 队首淘汰只移动基址。撤回尚未绘制的尾行时才压紧序号，稳定记录 ID 不变。
    base: usize,
    visible: VecDeque<usize>,
    levels: String,
    process: String,
    query: Query,
    epoch: u64,
    // 首项是已淘汰的累计数，后续相邻差值对应一条可见记录。未完成的后缀允许分片续算。
    prefix: VecDeque<usize>,
}

impl Store {
    pub fn new(limit: usize) -> Option<Self> {
        (limit > 0).then(|| Self {
            limit,
            next_id: 0,
            displayed: VecDeque::new(),
            rows: VecDeque::new(),
            base: 0,
            visible: VecDeque::new(),
            levels: String::new(),
            process: String::new(),
            query: Query::default(),
            epoch: 1,
            prefix: VecDeque::from([0]),
        })
    }

    pub fn clear(&mut self) {
        self.rows.clear();
        self.displayed.clear();
        self.base = 0;
        self.visible.clear();
        self.reset_prefix();
    }

    pub fn limit(&self) -> usize {
        self.limit
    }

    pub fn rows(&self) -> &VecDeque<Record> {
        &self.rows
    }

    pub fn size(&self) -> usize {
        self.visible.len()
    }

    pub fn row(&self, pos: usize) -> Option<&Record> {
        self.rows.get(self.visible.get(pos)? - self.base)
    }

    pub fn position(&self, id: u64) -> Option<usize> {
        self.visible
            .binary_search_by_key(&id, |&i| self.rows[i - self.base].id)
            .ok()
    }

    /// 返回本次移除的可见行数及已计入的命中数。隐藏记录不移动 Qt 阅读位置。
    fn trim(&mut self) -> (usize, usize) {
        let removed = self.rows.len().saturating_sub(self.limit);
        if removed == 0 {
            return (0, 0);
        }
        self.base += removed;
        self.rows.drain(..removed);
        let shift = self.visible.partition_point(|&i| i < self.base);
        self.visible.drain(..shift);
        let first = self.prefix[0];
        self.prefix.drain(..shift.min(self.indexed()));
        (shift, self.prefix[0] - first)
    }

    pub fn resize(&mut self, limit: usize) -> Option<(usize, usize)> {
        if limit == 0 {
            return None;
        }
        self.limit = limit;
        Some(self.trim())
    }

    pub fn append(&mut self, batch: Vec<Input>) -> Option<(usize, usize)> {
        self.next_id.checked_add(batch.len() as u64)?;
        // 超过默认档才按实际容量预留，避免大队列反复搬迁。先追加再淘汰，需要一个临时槽。
        // 5 万只限定预留量，不能把外部传入的任意容量直接当作分配请求。
        let target = self.limit.min(50_000) + 1;
        if target > 8192
            && self.rows.capacity() < target
            && self.rows.len().saturating_add(batch.len()) > 8192
        {
            self.rows.reserve_exact(target - self.rows.len());
        }
        let ready = !self.indexing();
        let mut removed = (0, 0);
        for input in batch {
            self.next_id += 1;
            let row = Record::new(self.next_id, input);
            if row.visible(&self.levels, &self.process) {
                self.visible.push_back(self.base + self.rows.len());
            }
            self.rows.push_back(row);
            let (shift, hits) = self.trim();
            removed.0 += shift;
            removed.1 += hits;
        }
        if ready && !self.query.empty() {
            self.index(usize::MAX, usize::MAX);
        }
        Some(removed)
    }

    /// 仅撤回当前可见序列的未绘制后缀。夹在其中的隐藏行仍归历史所有。
    pub fn discard_from(&mut self, keep: usize) -> bool {
        if keep >= self.size() {
            return false;
        }
        let first = self.visible[keep] - self.base;
        let mut index = 0;
        self.rows.retain(|r| {
            index += 1;
            index <= first || !r.visible(&self.levels, &self.process)
        });
        self.visible.truncate(keep);
        self.prefix.truncate(keep + 1);
        true
    }

    /// 行号在两次写入之间稳定，因此按行号比较等价于按记录 ID 比较，重复文本也能区分。
    /// 返回是否仅改变尾部。即使结果完全一致也要提交新条件，以便处理下一批日志。
    pub fn filter(&mut self, levels: String, process: String) -> bool {
        if self.levels == levels && self.process == process {
            return true;
        }
        self.levels = levels;
        self.process = process;
        let visible: VecDeque<_> = self
            .rows
            .iter()
            .enumerate()
            .filter_map(|(i, r)| {
                r.visible(&self.levels, &self.process)
                    .then_some(self.base + i)
            })
            .collect();
        let common = self
            .visible
            .iter()
            .zip(&visible)
            .take_while(|(a, b)| a == b)
            .count();
        let tail = common == self.size().min(visible.len());
        if self.size() != visible.len() || !tail {
            self.prefix.truncate(common + 1);
            self.visible = visible;
        }
        tail
    }

    fn reset_prefix(&mut self) {
        self.prefix.clear();
        self.prefix.push_back(0);
    }

    /// 已命中行很少且新词包含旧词时，只重查这些完整原行。旧视图之外的缓存按代次失效。
    pub fn set_query(&mut self, query: Query) -> bool {
        if self.query.same(&query) {
            return false;
        }
        let refine = !self.indexing()
            && self.total() <= 64
            && query.refines(&self.query)
            && self
                .visible
                .iter()
                .filter_map(|&i| {
                    let row = &self.rows[i - self.base];
                    (row.hits > 0).then_some(row.chars)
                })
                .sum::<usize>()
                <= 16 * 1024;
        self.epoch += 1;
        self.query = query;
        self.reset_prefix();
        if refine {
            for &idx in &self.visible {
                let row = &mut self.rows[idx - self.base];
                if row.hits == 0 {
                    row.epoch = self.epoch;
                }
            }
            self.index(usize::MAX, usize::MAX);
        }
        true
    }

    pub fn indexed(&self) -> usize {
        self.prefix.len() - 1
    }

    pub fn indexing(&self) -> bool {
        !self.query.empty() && self.indexed() < self.size()
    }

    pub fn total(&self) -> usize {
        self.prefix[self.indexed()] - self.prefix[0]
    }

    /// 一次只提交一个完整行区间。极长单行独占一块，绝不截断后接到下一条记录。
    pub fn index(&mut self, rows: usize, chars: usize) -> (usize, usize, usize) {
        let mut buffer = String::new();
        let (mut count, mut used, mut scanned) = (0, 0, 0);
        while count < rows && self.indexing() {
            let pos = self.indexed();
            let row = &mut self.rows[self.visible[pos] - self.base];
            if count > 0 && used + row.chars > chars {
                break;
            }
            if row.epoch != self.epoch {
                scanned += 1;
                row.hits = self.query.count(&row.text, &mut buffer);
                row.epoch = self.epoch;
            }
            self.prefix.push_back(self.prefix[pos] + row.hits);
            count += 1;
            used += row.chars;
        }
        (count, used, scanned)
    }

    pub fn select(&self, index: usize) -> Option<(usize, usize)> {
        if index == 0 || index > self.total() {
            return None;
        }
        let target = self.prefix[0] + index;
        let row = self.prefix.partition_point(|&n| n < target) - 1;
        Some((row, target - self.prefix[row] - 1))
    }

    pub fn occurrence(&self, id: u64, which: usize) -> Option<usize> {
        let row = self.position(id)?;
        if row < self.indexed() && which < self.prefix[row + 1] - self.prefix[row] {
            return Some(self.prefix[row] - self.prefix[0] + which + 1);
        }
        None
    }

    pub fn span(&self, row: usize, which: usize) -> Option<(usize, usize)> {
        self.query.span(&self.row(row)?.text, which)
    }

    pub fn hit_rows(&self, start: usize, end: usize) -> Vec<usize> {
        (start..end.min(self.indexed()))
            .filter(|&i| self.prefix[i + 1] > self.prefix[i])
            .collect()
    }

    pub fn runs(
        &self,
        row: usize,
        active: Option<usize>,
        left: usize,
        right: usize,
    ) -> Option<Vec<Run>> {
        Some(self.query.runs(&self.row(row)?.text, active, left, right))
    }

    pub fn export(&self) -> Export {
        let mut buffer = String::new();
        Export(
            self.visible
                .iter()
                .filter_map(|&idx| {
                    let row = &self.rows[idx - self.base];
                    let matches = self.query.empty()
                        || if row.epoch == self.epoch {
                            row.hits > 0
                        } else {
                            self.query.count(&row.text, &mut buffer) != 0
                        };
                    matches.then(|| Arc::clone(&row.text))
                })
                .collect(),
        )
    }

    /// 只交付本次绘制范围的原始等级。脱敏、续行和分窗显示均不能从正文重新推断等级。
    pub fn levels(&self, start: usize, count: usize) -> String {
        self.visible
            .iter()
            .skip(start)
            .take(count)
            .map(|&id| self.rows[id - self.base].level)
            .collect()
    }

    pub fn char_count(&self, start: usize, count: usize) -> usize {
        self.visible
            .iter()
            .skip(start)
            .take(count)
            .map(|&i| self.rows[i - self.base].chars + 1)
            .sum()
    }

    /// Qt 把段落符与内部框架分隔符拆成多个块。仅显示用等长的软换行替换，导出读取原文。
    pub fn display(
        &self,
        start: usize,
        limit: usize,
        budget: usize,
        allow_first: bool,
    ) -> (usize, Line) {
        let (mut count, mut size, mut bytes) = (0, 0, 0);
        let mut raw = false;
        for &i in self.visible.iter().skip(start).take(limit) {
            let row = &self.rows[i - self.base];
            if (count > 0 || !allow_first) && size + row.chars + 1 > budget {
                break;
            }
            raw |= matches!(*row.text, Body::Points(_));
            bytes += row.text.bytes() + 1;
            size += row.chars + 1;
            count += 1;
        }
        // 通常一次就能确定行界。仅在非 ASCII 批次可能超出预算时，按 UTF-16
        // 复核原始记录，避免先建大字符串再跨语言编码、回退行数和重复拼接。
        if bytes != size && size > budget / 2 && count > usize::from(allow_first) {
            let mut units = 0;
            for (n, &i) in self.visible.iter().skip(start).take(count).enumerate() {
                let row = &self.rows[i - self.base];
                // 合法 UTF-8 只有四字节序列的首字节不小于 0xf0。
                let extra = match row.text.as_ref() {
                    Body::Utf8(s) => s.as_bytes().iter().filter(|&&b| b >= 0xf0).count(),
                    Body::Points(p) => p.iter().filter(|&&c| c > 0xffff).count(),
                };
                units += row.chars + extra + 1;
                if units > budget && (n != 0 || !allow_first) {
                    count = n;
                    break;
                }
            }
        }
        // 全文只含一条空行时，appendPlainText 不会自动分段。
        let blank = start == 1 && self.row(0).is_some_and(|r| r.chars == 0);
        let rows = self
            .visible
            .iter()
            .skip(start)
            .take(count)
            .map(|&i| self.rows[i - self.base].text.as_ref());
        (
            count,
            join_display(rows, raw, if raw { size } else { bytes }, blank),
        )
    }

    /// 一次提交视图头部淘汰、尾部保留范围及新增记录。非法区间不改变上一帧。
    pub fn sync_display(
        &mut self,
        drop: usize,
        keep: usize,
        start: usize,
        count: usize,
    ) -> Option<()> {
        if drop.checked_add(keep)? > self.displayed.len()
            || start.checked_add(count)? > self.size()
            || keep.checked_add(count)? > self.limit
        {
            return None;
        }
        self.displayed.drain(..drop);
        self.displayed.truncate(keep);
        self.displayed.extend(
            self.visible
                .iter()
                .skip(start)
                .take(count)
                .map(|&i| Arc::clone(&self.rows[i - self.base].text)),
        );
        Some(())
    }

    /// 不按查找关键词删行。剪贴板读取屏幕上已提交的原文，导出另按点击时的命中记录取样。
    pub fn display_text(&self, start: usize, count: usize) -> Option<Line> {
        let rows = self.displayed.range(
            start
                ..start
                    .checked_add(count)
                    .filter(|&n| n <= self.displayed.len())?,
        );
        let raw = rows.clone().any(|s| matches!(**s, Body::Points(_)));
        let capacity = rows
            .clone()
            .map(|s| if raw { s.chars() + 1 } else { s.bytes() + 1 })
            .sum();
        Some(join_display(rows.map(Arc::as_ref), raw, capacity, false))
    }
}

fn join_display<'a>(
    rows: impl Iterator<Item = &'a Line>,
    raw: bool,
    capacity: usize,
    blank: bool,
) -> Line {
    if raw {
        let mut out = Vec::with_capacity(capacity);
        for (j, line) in rows.enumerate() {
            if j != 0 || blank {
                out.push(10);
            }
            out.extend(line.points().map(soft_break));
        }
        return Body::Points(out);
    }
    let mut out = String::with_capacity(capacity);
    for (j, line) in rows.enumerate() {
        if j != 0 || blank {
            out.push('\n');
        }
        if let Body::Utf8(text) = line {
            let mut start = 0;
            for (index, c) in text.match_indices(['\r', '\n', '\u{2029}', '\u{fdd0}', '\u{fdd1}']) {
                out.push_str(&text[start..index]);
                out.push('\u{2028}');
                start = index + c.len();
            }
            out.push_str(&text[start..]);
        }
    }
    out.into()
}

fn soft_break(n: u32) -> u32 {
    match n {
        13 | 10 | 0x2029 | 0xfdd0 | 0xfdd1 => 0x2028,
        _ => n,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn sample(text: &str, level: char, sender: &str) -> Input {
        Input {
            text: text.to_owned().into(),
            level,
            sender: sender.into(),
            pid: Pid::Small(7),
        }
    }

    fn terms(q: &str) -> Query {
        Query::new(&Body::from(q))
    }

    #[test]
    fn screen_pins_only_rendered_rows_until_the_next_paint() {
        let mut view = Store::new(2).unwrap();
        view.append(vec![sample("a\rb", 'I', ""), sample("🌏", 'W', "")])
            .unwrap();
        view.sync_display(0, 0, 0, 2).unwrap();
        let old = Arc::downgrade(&view.row(0).unwrap().text);
        view.append(vec![sample("new", 'W', "")]).unwrap();
        assert!(view.sync_display(1, 1, 2, 1).is_none());
        assert!(view.display_text(usize::MAX, 4).is_none());
        assert!(matches!(view.display_text(0, 2), Some(Body::Utf8(t)) if t == "a\u{2028}b\n🌏"));
        view.sync_display(1, 1, 1, 1).unwrap();
        assert!(old.upgrade().is_none());
        assert!(matches!(view.display_text(0, 2), Some(Body::Utf8(t)) if t == "🌏\nnew"));
        view.clear();
        assert!(view.display_text(0, 1).is_none());
    }

    #[test]
    fn large_buffer_reserves_only_after_growth_and_does_not_grow_on_eviction() {
        let mut store = Store::new(50_000).unwrap();
        let batch = |n| (0..n).map(|_| sample("line", 'I', "")).collect();
        assert_eq!(store.rows.capacity(), 0);
        store.append(batch(8_000)).unwrap();
        assert!(store.rows.capacity() < store.limit());
        store.append(batch(1_000)).unwrap();
        let capacity = store.rows.capacity();
        assert!(capacity > store.limit());
        assert_eq!(store.append(batch(41_001)), Some((1, 0)));
        assert_eq!(store.rows.capacity(), capacity);
        assert_eq!(store.row(0).unwrap().id, 2);
        assert_eq!(store.row(49_999).unwrap().id, 50_001);
    }

    #[test]
    fn sessions_isolate_same_pid_equal_text_and_active_exports() {
        let mut a = Store::new(3).unwrap();
        let mut b = Store::new(3).unwrap();
        for store in [&mut a, &mut b] {
            store
                .append(vec![
                    sample("ß", 'E', "one"),
                    sample("ß", 'I', "two"),
                    sample("ok", 'W', "two"),
                ])
                .unwrap();
            assert!(store.set_query(terms("s")));
            assert_eq!(store.index(1, 3), (1, 1, 1));
            assert_eq!(store.total(), 1);
        }
        let export = a.export();
        assert_eq!(export.lines().len(), 2);
        let first = a.row(0).unwrap().id;
        let second = a.row(1).unwrap().id;
        assert!(!a.filter(String::new(), "two".into()));
        assert_eq!(a.position(first), None);
        assert_eq!(a.position(second), Some(0));
        assert_eq!(a.index(2, 3), (2, 3, 2));
        assert_eq!(a.occurrence(second, 0), Some(1));
        assert_eq!(a.export().lines().len(), 1);
        assert_eq!(a.resize(1), Some((1, 1)));
        assert_eq!(a.total(), 0);
        assert_eq!(a.resize(0), None);
        a.clear();
        a.append(vec![sample("ß", 'W', "two")]).unwrap();
        assert!(a.row(0).unwrap().id > second);
        assert_eq!(b.size(), 3);
        assert_eq!(b.index(10, 10), (2, 3, 2));
        assert_eq!(b.total(), 2);
        assert_eq!(export.lines()[0].as_ref(), &Body::from("ß"));
        assert_eq!(Arc::strong_count(&export.lines()[0]), 1);
        let weak = Arc::downgrade(&export.lines()[0]);
        drop(export);
        assert!(weak.upgrade().is_none());
    }

    #[test]
    fn partial_index_eviction_discard_and_hidden_rows_stay_aligned() {
        let mut s = Store::new(4).unwrap();
        s.filter("E".into(), String::new());
        s.append(vec![
            sample("ss", 'E', ""),
            sample("hide", 'I', ""),
            sample("ß", 'E', ""),
            sample("x", 'I', ""),
        ])
        .unwrap();
        s.set_query(terms("s"));
        assert_eq!(s.index(1, 1), (1, 2, 1));
        assert_eq!(s.append(vec![sample("s", 'E', "")]), Some((1, 2)));
        assert_eq!(s.total(), 0);
        assert_eq!(s.size(), 2);
        assert!(s.discard_from(1));
        assert!(!s.discard_from(1));
        assert_eq!(s.rows().len(), 3);
        assert_eq!(s.index(4, 100), (1, 1, 1));
        assert_eq!(s.total(), 1);
        assert_eq!(s.select(0), None);
        assert_eq!(s.select(1), Some((0, 0)));
        assert_eq!(s.select(2), None);
        assert!(!s.filter(String::new(), String::new()));
        assert_eq!(s.index(4, 100), (3, 6, 2));
        assert_eq!(s.select(1), Some((1, 0)));
        assert_eq!(
            s.append(vec![sample("sss", 'E', ""), sample("end", 'E', "")]),
            Some((1, 0))
        );
        assert_eq!(*s.row(0).unwrap().text, Body::from("ß"));
        assert_eq!(s.total(), 4);
        assert_eq!(s.hit_rows(0, 100), [0, 2]);
        assert_eq!(s.select(4), Some((2, 2)));
        assert_eq!(s.span(2, 2), Some((2, 3)));
    }

    #[test]
    fn refinement_and_tail_changes_invalidate_only_the_right_counts() {
        let mut s = Store::new(5).unwrap();
        s.append(vec![
            sample("abc abc", 'E', ""),
            sample("aba", 'I', ""),
            sample("ab", 'W', ""),
        ])
        .unwrap();
        s.set_query(terms("ab"));
        assert_eq!(s.index(5, 80), (3, 12, 3));
        assert_eq!(s.total(), 4);
        assert!(s.filter("EI".into(), String::new()));
        assert_eq!(s.total(), 3);
        assert!(s.set_query(terms("ABC")));
        assert!(!s.indexing());
        assert_eq!(s.total(), 2);
        assert!(!s.set_query(terms("abc")));
        assert!(s.filter(String::new(), String::new()));
        assert_eq!(s.index(5, 20), (1, 2, 1));
        assert_eq!(s.total(), 2);
        assert!(s.filter("EIW".into(), String::new()));
        assert_eq!(s.append(vec![sample("abc", 'D', "")]), Some((0, 0)));
        assert_eq!(s.size(), 3);
        assert_eq!(s.total(), 2);
        assert!(s.set_query(terms("")));
        assert_eq!(s.export().lines().len(), 3);
    }

    #[test]
    fn displayed_soft_breaks_never_change_original_lines_or_split_source_records() {
        let mut s = Store::new(8).unwrap();
        s.append(vec![
            sample("", 'I', ""),
            sample("\n\r\u{2029}\u{fdd0}\u{fdd1}x", 'W', ""),
        ])
        .unwrap();
        assert_eq!(s.display(1, 1, 3, false).0, 0);
        assert_eq!(
            s.display(1, 1, 3, true),
            (1, Body::from("\n\u{2028}\u{2028}\u{2028}\u{2028}\u{2028}x"))
        );
        let mut raw = sample("", 'E', "");
        raw.text = Body::Points(vec![0xdc00, 10, 0xd800, 0]);
        s.append(vec![raw]).unwrap();
        assert_eq!(
            s.display(2, 4, 88, true),
            (1, Body::Points(vec![0xdc00, 0x2028, 0xd800, 0]))
        );
        assert_eq!(
            *s.export().lines()[2],
            Body::Points(vec![0xdc00, 10, 0xd800, 0])
        );
        assert_eq!(s.char_count(0, 3), 13);
        assert_eq!(s.display(usize::MAX, 1, 0, true).0, 0);
    }
}
