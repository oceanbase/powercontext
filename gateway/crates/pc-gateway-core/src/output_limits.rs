// Copyright (c) 2026 OceanBase.
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

//! 上游明确拒绝输出上限时的确定性恢复。
//!
//! 只识别携带输出上限字段名和支持上限的错误正文，不根据超时、截断或普通错误推断。
//! 学到的上限按实际部署（目标 URL）和模型隔离，并在进程内保留有限时间。

use std::collections::{BTreeSet, HashMap};
use std::sync::Mutex;
use std::time::{Duration, Instant};

pub(crate) const MAX_OUTPUT_LIMIT_RECOVERIES: u32 = 2;
const LEARNED_LIMIT_TTL: Duration = Duration::from_secs(30 * 60);

const OUTPUT_LIMIT_FIELDS: &[&str] = &["max_tokens", "max_output_tokens", "max_completion_tokens"];

// Longest, most specific phrases first so an explicit maximum is not truncated by a
// shorter phrase that starts inside it.
const MAXIMUM_PATTERNS: &[&str] = &[
    "expected a value less than or equal to",
    "expected a value <=",
    "must be less than or equal to",
    "must be <=",
    "less than or equal to",
    "supports at most",
    "maximum value is",
    "maximum allowed is",
    "maximum is",
];

#[derive(Debug, Clone, PartialEq, Eq, Hash)]
struct LimitScope {
    target_url: String,
    model: String,
}

#[derive(Debug, Clone, Copy)]
struct LearnedLimit {
    max: u32,
    learned_at: Instant,
}

#[derive(Default)]
pub(crate) struct OutputLimitState {
    learned: Mutex<HashMap<LimitScope, LearnedLimit>>,
}

impl OutputLimitState {
    pub(crate) fn known(&self, target_url: &str, model: &str) -> Option<u32> {
        let key = LimitScope {
            target_url: target_url.to_owned(),
            model: model.to_owned(),
        };
        let mut learned = self
            .learned
            .lock()
            .unwrap_or_else(|error| error.into_inner());
        match learned.get(&key) {
            Some(entry) if entry.learned_at.elapsed() < LEARNED_LIMIT_TTL => Some(entry.max),
            Some(_) => {
                learned.remove(&key);
                None
            }
            None => None,
        }
    }

    pub(crate) fn remember(&self, target_url: &str, model: &str, max: u32) {
        let key = LimitScope {
            target_url: target_url.to_owned(),
            model: model.to_owned(),
        };
        self.learned
            .lock()
            .unwrap_or_else(|error| error.into_inner())
            .insert(
                key,
                LearnedLimit {
                    max,
                    learned_at: Instant::now(),
                },
            );
    }
}

/// Return the unambiguous supported maximum from an explicit upstream limit rejection.
///
/// The response must be a client-error status, mention a known output-limit field, and
/// state exactly one maximum. Anything else stays an ordinary upstream error.
pub(crate) fn supported_limit_from_rejection(status: u16, body: &[u8]) -> Option<u32> {
    if !matches!(status, 400 | 422) {
        return None;
    }
    let text = rejection_message(std::str::from_utf8(body).ok()?)?;
    let lower = text.to_ascii_lowercase();
    if !OUTPUT_LIMIT_FIELDS
        .iter()
        .any(|field| lower.contains(field))
    {
        return None;
    }

    let mut candidates = BTreeSet::new();
    for pattern in MAXIMUM_PATTERNS {
        let mut from = 0;
        while let Some(relative) = lower[from..].find(pattern) {
            let after = from + relative + pattern.len();
            if let Some(max) = first_u32(&text[after..]) {
                candidates.insert(max);
            }
            from = after;
        }
    }
    (candidates.len() == 1)
        .then(|| candidates.into_iter().next())
        .flatten()
}

/// Prefer the provider's error message when the body is structured, so an echoed
/// request cannot supply the field name or a number from an unrelated validation.
fn rejection_message(body: &str) -> Option<String> {
    if let Ok(value) = serde_json::from_str::<serde_json::Value>(body) {
        for pointer in ["/error/message", "/message", "/detail", "/error"] {
            if let Some(message) = value.pointer(pointer).and_then(|value| value.as_str()) {
                return Some(message.to_owned());
            }
        }
    }
    Some(body.to_owned())
}

fn first_u32(text: &str) -> Option<u32> {
    let start = text.find(|c: char| c.is_ascii_digit())?;
    let digits: String = text[start..]
        .chars()
        .take_while(|c| c.is_ascii_digit() || *c == ',')
        .filter(|c| *c != ',')
        .collect();
    digits.parse().ok().filter(|max| *max > 0)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_openai_output_limit_rejections() {
        assert_eq!(
            supported_limit_from_rejection(
                400,
                br#"{"error":{"message":"Invalid 'max_output_tokens': integer above maximum value. Expected a value <= 32768, but got 128000 instead."}}"#,
            ),
            Some(32768)
        );
        assert_eq!(
            supported_limit_from_rejection(
                400,
                br#"{"error":{"message":"max_tokens is too large: 128000. This model supports at most 32768 completion tokens."}}"#,
            ),
            Some(32768)
        );
    }

    #[test]
    fn ignores_ambiguous_or_unrelated_errors() {
        assert_eq!(
            supported_limit_from_rejection(400, br#"{"error":{"message":"invalid request"}}"#),
            None
        );
        assert_eq!(
            supported_limit_from_rejection(
                500,
                br#"{"error":{"message":"max_tokens supports at most 32768"}}"#,
            ),
            None
        );
        assert_eq!(
            supported_limit_from_rejection(
                400,
                br#"{"error":{"message":"max_tokens supports at most 32768 and must be <= 16384"}}"#,
            ),
            None
        );
        assert_eq!(
            supported_limit_from_rejection(
                400,
                br#"{"max_output_tokens":128000,"error":{"message":"Invalid 'temperature': expected a value <= 2"}}"#,
            ),
            None
        );
    }

    #[test]
    fn learned_limits_are_scoped_to_target_and_model() {
        let state = OutputLimitState::default();
        state.remember("https://provider.example/v1", "model-a", 32768);
        assert_eq!(
            state.known("https://provider.example/v1", "model-a"),
            Some(32768)
        );
        assert_eq!(state.known("https://provider.example/v1", "model-b"), None);
        assert_eq!(state.known("https://other.example/v1", "model-a"), None);
    }
}
