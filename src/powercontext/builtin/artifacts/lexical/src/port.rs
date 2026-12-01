// Copyright (c) 2026 OceanBase.
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
// http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

//! Jieba 0.42.1-compatible terms backed by Unicode 16 library semantics.

#![forbid(unsafe_code)]

use std::fmt::Write;
use std::sync::OnceLock;

use caseless::default_case_fold_str;
use jieba_rs::Jieba;
use sha2::{Digest, Sha256};
use unicode_normalization::UnicodeNormalization;
use unicode_normalization::char::canonical_combining_class;
use unicode_properties::{GeneralCategoryGroup, UnicodeGeneralCategory};

const FREQUENCY_CORRECTION: usize = 3;

pub struct Analyzer {
    tokenizer: OnceLock<Jieba>,
}

static ANALYZER: OnceLock<Analyzer> = OnceLock::new();

fn analyzer() -> &'static Analyzer {
    ANALYZER.get_or_init(|| Analyzer {
        tokenizer: OnceLock::new(),
    })
}

fn is_han(c: char) -> bool {
    matches!(c as u32, 0x3400..=0x4dbf | 0x4e00..=0x9fff | 0xf900..=0xfaff | 0x20000..=0x2fa1f)
}

fn word(c: char) -> bool {
    if c.is_ascii() {
        return c.is_ascii_alphanumeric() || c == '_';
    }
    matches!(
        c.general_category_group(),
        GeneralCategoryGroup::Letter | GeneralCategoryGroup::Number
    ) || c == '_'
}

/// Normalize with the same NFC-then-casefold contract as the stored projections.
pub fn normalize(value: &str) -> String {
    if value.is_ascii() {
        return value.to_ascii_lowercase();
    }
    let composed: String = value.nfc().collect();
    default_case_fold_str(&composed)
}

/// Map each normalized code point back to the source code-point range that produced it.
pub fn normalize_with_spans(value: &str) -> (String, Vec<(usize, usize)>) {
    let source: Vec<char> = value.chars().collect();
    let normalized = normalize(value);
    if value.is_ascii() {
        return (
            normalized,
            (0..source.len()).map(|index| (index, index + 1)).collect(),
        );
    }

    let mut parts = String::new();
    let mut spans = Vec::new();
    let mut start = 0;
    for end in 1..=source.len() {
        if end < source.len() && canonical_combining_class(source[end]) != 0 {
            continue;
        }
        let chunk: String = source[start..end].iter().collect();
        let part = normalize(&chunk);
        parts.push_str(&part);
        spans.extend(std::iter::repeat_n((start, end), part.chars().count()));
        start = end;
    }
    if parts == normalized {
        return (normalized, spans);
    }

    // NFC may compose across code points whose combining class is zero, for
    // example Hangul Jamo. Prefix lengths provide the same bounded fallback
    // used by the reference Python span mapping.
    let prefix_lengths: Vec<usize> = (0..=source.len())
        .map(|end| {
            let prefix: String = source[..end].iter().collect();
            normalize(&prefix).chars().count()
        })
        .collect();
    let mut spans = Vec::with_capacity(normalized.chars().count());
    for position in 0..normalized.chars().count() {
        let source_start = prefix_lengths
            .iter()
            .rposition(|length| *length <= position)
            .unwrap_or(0);
        let source_end = prefix_lengths
            .iter()
            .rposition(|length| *length <= position + 1)
            .unwrap_or(source_start + 1);
        spans.push((
            source_start,
            source_start.max(source_end).max(source_start + 1),
        ));
    }
    (normalized, spans)
}

impl Analyzer {
    fn terms(&self, normalized: &str, output: &mut Vec<(String, usize, usize)>) {
        let mut start = 0;
        let mut start_char = 0;
        let mut han = normalized.chars().next().is_some_and(is_han);
        for (char_index, (index, c)) in normalized.char_indices().enumerate() {
            if is_han(c) != han {
                self.run(&normalized[start..index], han, start_char, output);
                start = index;
                start_char = char_index;
                han = !han;
            }
        }
        self.run(&normalized[start..], han, start_char, output);
    }

    fn run(&self, value: &str, han: bool, base: usize, output: &mut Vec<(String, usize, usize)>) {
        if han {
            self.han_terms(value, base, output);
            return;
        }
        let characters: Vec<char> = value.chars().collect();
        let mut index = 0;
        while index < characters.len() {
            if !word(characters[index]) {
                index += 1;
                continue;
            }
            let start = index;
            index += 1;
            while index < characters.len() {
                if word(characters[index]) {
                    index += 1;
                } else if matches!(characters[index], '\'' | '’')
                    && characters.get(index + 1).is_some_and(|c| word(*c))
                {
                    index += 2;
                } else {
                    break;
                }
            }
            let term: String = characters[start..index]
                .iter()
                .map(|&c| if c == '’' { '\'' } else { c })
                .collect();
            output.push((term, base + start, base + index));
        }
    }

    fn han_terms(&self, value: &str, base: usize, output: &mut Vec<(String, usize, usize)>) {
        self.tokenizer.get_or_init(|| {
            let mut tokenizer = Jieba::new();
            // Python counts a duplicate B超 row in its total. NUL cannot be in
            // these Han-only runs, so this restores weight without a new match.
            tokenizer.add_word("\0", Some(FREQUENCY_CORRECTION), None);
            tokenizer
        });
        // Python Jieba scores only U+4E00..U+9FD5 within these Han runs.
        // Other Han characters are emitted individually, outside the DAG;
        // including them changes floating-point route ties in adjacent words.
        let mut start_byte = 0;
        let mut start_char = 0;
        for (char_index, (byte, c)) in value.char_indices().enumerate() {
            if !('\u{4e00}'..='\u{9fd5}').contains(&c) {
                self.cut(&value[start_byte..byte], base + start_char, output);
                output.push((c.to_string(), base + char_index, base + char_index + 1));
                start_byte = byte + c.len_utf8();
                start_char = char_index + 1;
            }
        }
        self.cut(&value[start_byte..], base + start_char, output);
    }

    fn cut(&self, value: &str, base: usize, output: &mut Vec<(String, usize, usize)>) {
        if value.is_empty() {
            return;
        }
        let tokenizer = self
            .tokenizer
            .get()
            .expect("Han terms initialize the tokenizer before cutting");
        for token in tokenizer.cut(value, false) {
            // jieba-rs reports Unicode code-point offsets; the normalized text
            // and its spans are in the same coordinate space.
            output.push((token.word.to_owned(), base + token.start, base + token.end));
        }
    }
}

fn hex(bytes: &[u8]) -> String {
    let mut result = String::with_capacity(bytes.len() * 2);
    for byte in bytes {
        // Writing into String cannot fail; keep a fallible formatting API out of callers.
        let _ = write!(result, "{byte:02x}");
    }
    result
}

fn encode(term: &str) -> String {
    if (3..=80).contains(&term.len())
        && term.bytes().all(|b| b.is_ascii_alphanumeric())
        && !term.starts_with("pcu")
        && !term.starts_with("pch")
    {
        return term.to_owned();
    }
    if term.len() <= 40 {
        format!("pcu{}", hex(term.as_bytes()))
    } else {
        format!("pch{}", hex(&Sha256::digest(term.as_bytes())))
    }
}

/// Analyze terms with spans in the normalized text.
pub fn analyze_terms(value: &str) -> Vec<(String, usize, usize)> {
    let normalized = normalize(value);
    let mut terms = Vec::new();
    analyzer().terms(&normalized, &mut terms);
    terms
}

/// Preserve document word order, frequency and backend-safe term encoding.
pub fn analyze_text(value: &str) -> String {
    analyze_terms(value)
        .into_iter()
        .map(|(term, _, _)| encode(&term))
        .collect::<Vec<_>>()
        .join(" ")
}

#[cfg(test)]
mod tests {
    #[test]
    fn preserves_python_jieba_scoring_boundaries() {
        assert_eq!(
            super::analyze_text("丁丁丁㐀"),
            "pcue4b881e4b881 pcue4b881 pcue39080".to_owned()
        );
    }

    #[test]
    fn preserves_word_encoding_and_frequency() {
        assert_eq!(super::analyze_text(""), "");
        assert_eq!(super::analyze_text("ABC ab ABC"), "abc pcu6162 abc");
        assert_eq!(
            super::analyze_text("pcu pch _"),
            "pcu706375 pcu706368 pcu5f"
        );
    }

    #[test]
    fn applies_nfc_before_casefold_and_python_word_boundaries() {
        assert_eq!(super::analyze_text("ǰ a\u{200d}b"), "pcu6a pcu61 pcu62");
        assert_eq!(
            super::analyze_text("don't can’t"),
            "pcu646f6e2774 pcu63616e2774"
        );
    }

    #[test]
    fn library_unicode16_assigns_later_combining_marks() {
        // U+1E4EC is a Unicode 16 combining mark with ccc=232, so NFC reorders
        // it after U+0300 and composes ``a`` with the latter.
        assert_eq!(
            super::analyze_text("a\u{1e4ec}\u{0300}"),
            "pcuc3a0".to_owned()
        );
        // U+1E5EE has ccc=230, which blocks that composition.
        assert_eq!(
            super::analyze_text("a\u{1e5ee}\u{0300}"),
            "pcu61".to_owned()
        );
    }

    #[test]
    fn spans_cover_source_code_points() {
        assert_eq!(
            super::analyze_terms("ABC ab"),
            vec![("abc".to_owned(), 0, 3), ("ab".to_owned(), 4, 6)]
        );
    }
}
