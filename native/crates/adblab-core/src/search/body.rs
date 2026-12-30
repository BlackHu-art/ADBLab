//! Unicode 正常输入直接借用 UTF-8。含孤立代理项的 Python 原文按码点保留，不做替换或拼合。

use std::borrow::Cow;

#[derive(Clone, Debug, Eq, PartialEq)]
pub enum Body<'a> {
    Utf8(Cow<'a, str>),
    Points(Vec<u32>),
}

pub type Line = Body<'static>;

impl<'a> From<&'a str> for Body<'a> {
    fn from(value: &'a str) -> Self {
        Self::Utf8(Cow::Borrowed(value))
    }
}

impl From<String> for Line {
    fn from(value: String) -> Self {
        Self::Utf8(Cow::Owned(value))
    }
}

pub(super) fn width(n: u32) -> usize {
    1 + usize::from(n > 0xffff)
}

impl Body<'_> {
    pub fn owned(self) -> Line {
        match self {
            Self::Utf8(s) => s.into_owned().into(),
            Self::Points(p) => Body::Points(p),
        }
    }

    pub fn points(&self) -> impl Iterator<Item = u32> + Clone + '_ {
        let (text, raw): (&str, &[u32]) = match self {
            Self::Utf8(text) => (text, &[]),
            Self::Points(raw) => ("", raw),
        };
        text.chars().map(u32::from).chain(raw.iter().copied())
    }

    pub fn chars(&self) -> usize {
        match self {
            Self::Utf8(s) => s.chars().count(),
            Self::Points(p) => p.len(),
        }
    }

    pub fn bytes(&self) -> usize {
        match self {
            Self::Utf8(s) => s.len(),
            Self::Points(p) => p.len() * 4,
        }
    }

    /// QTextDocument 把 CRLF 作为一个段落分隔，代理对在 UTF-16 中占两个位置。
    pub fn document_len(&self) -> usize {
        let mut cr = false;
        let mut offset = 0;
        for n in self.points() {
            offset += width(n) - usize::from(cr && n == 10);
            cr = n == 13;
        }
        offset
    }
}
