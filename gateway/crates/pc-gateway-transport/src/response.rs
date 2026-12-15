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

//! Incremental SSE framing and response memory charged to the host's shared budget.

use bytes::Bytes;
use pc_gateway_protocol::StreamProjection;
use std::io::{BufReader, Seek, Write};
use std::sync::Arc;
use tempfile::{spooled_tempfile, SpooledData, SpooledTempFile};
use tokio::sync::{OwnedSemaphorePermit, Semaphore, TryAcquireError};

/// Request, response and background reservations use the same nonblocking KiB pool.
/// The host can reclaim expired cache entries without exposing them to the transport.
pub trait MemoryPool: std::fmt::Debug + Send + Sync {
    /// Return permits from the same semaphore so incremental reservations can merge.
    fn try_reserve(self: Arc<Self>, kib: u32) -> Result<OwnedSemaphorePermit, TryAcquireError>;
}

impl MemoryPool for Semaphore {
    fn try_reserve(self: Arc<Self>, kib: u32) -> Result<OwnedSemaphorePermit, TryAcquireError> {
        self.try_acquire_many_owned(kib)
    }
}

/// The shared semaphore is measured in KiB. Keep the permits attached to the
/// bytes until the last clone (including a pending socket write) is dropped.
pub(crate) struct Budget {
    pool: Option<Arc<dyn MemoryPool>>,
    permits: Option<OwnedSemaphorePermit>,
}

impl Budget {
    pub fn new(pool: Option<Arc<dyn MemoryPool>>) -> Self {
        Self {
            pool,
            permits: None,
        }
    }

    pub fn reserve(&mut self, bytes: usize) -> bool {
        let Some(pool) = &self.pool else { return true };
        let held = self
            .permits
            .as_ref()
            .map_or(0, OwnedSemaphorePermit::num_permits);
        let wanted = bytes.div_ceil(1024);
        if wanted <= held {
            return true;
        }
        let Ok(count) = u32::try_from(wanted - held) else {
            return false;
        };
        let Ok(extra) = pool.clone().try_reserve(count) else {
            return false;
        };
        match &mut self.permits {
            Some(current) => current.merge(extra),
            None => self.permits = Some(extra),
        }
        true
    }

    /// Charge only the recoverable prefix of a response that already overflowed.
    pub fn reserve_up_to(&mut self, bytes: usize) -> usize {
        // A coalesced first chunk may have failed before we held any permits.
        if bytes == 0 || !self.reserve(1) {
            return 0;
        }
        let Some(held) = &self.permits else {
            return bytes; // No shared pool configured.
        };
        let current = held.num_permits().saturating_mul(1024);
        let free = held.semaphore().available_permits().saturating_mul(1024);
        let target = bytes.min(current.saturating_add(free));
        // Availability is a hint. Another request may acquire those permits first.
        if self.reserve(target) {
            target
        } else {
            current.min(bytes)
        }
    }

    fn release_excess(&mut self, bytes: usize) {
        if let Some(held) = self.permits.as_mut() {
            let extra = held.num_permits().saturating_sub(bytes.div_ceil(1024));
            if extra != 0 {
                drop(held.split(extra));
            }
        }
    }

    pub fn body(mut self, data: Vec<u8>) -> Bytes {
        self.release_excess(data.capacity());
        match self.permits {
            Some(permit) => Bytes::from_owner(BufferedBytes {
                data,
                _permit: permit,
            }),
            None => Bytes::from(data),
        }
    }
}

struct BufferedBytes {
    data: Vec<u8>,
    _permit: OwnedSemaphorePermit,
}

impl AsRef<[u8]> for BufferedBytes {
    fn as_ref(&self) -> &[u8] {
        &self.data
    }
}

#[derive(Default)]
enum Field {
    #[default]
    Prefix,
    Name,
    Data,
    Ignore,
}

#[derive(Default)]
struct Line {
    prefix: Vec<u8>,
    field: Field,
    skip_space: bool,
}

pub(crate) struct EventStream {
    pub projection: StreamProjection,
    budget: Budget,
    data: SpooledTempFile,
    bytes: usize,
    name: Vec<u8>,
    has_data: bool,
    first_line: bool,
    skip_lf: bool,
    line: Line,
}

impl EventStream {
    /// The buffered reply has already failed. Reuse its storage to join data
    /// lines, retaining neither a second body nor a transcript of partial output.
    pub fn interrupted_usage(body: &mut [u8]) -> Option<serde_json::Value> {
        let mut start = if body.starts_with(b"\xef\xbb\xbf") {
            3
        } else {
            0
        };
        let mut written = 0;
        let mut latest = None;
        while let Some(len) = body[start..]
            .iter()
            .position(|b| matches!(b, b'\r' | b'\n'))
        {
            let end = start + len;
            if start == end {
                // EOF and a partial data line never dispatch an event.
                if let Some(usage) = StreamProjection::event_usage(&body[..written]) {
                    latest = Some(usage);
                }
                written = 0;
            } else if let Some(data) = body[start..end].strip_prefix(b"data:") {
                let size = data.strip_prefix(b" ").unwrap_or(data).len();
                if written != 0 {
                    body[written] = b'\n';
                    written += 1;
                }
                body.copy_within(end - size..end, written);
                written += size;
            }
            start = end + 1;
            if body[end] == b'\r' && body.get(start) == Some(&b'\n') {
                start += 1;
            }
        }
        latest
    }

    pub fn new(budget: Budget) -> Self {
        Self {
            projection: StreamProjection::default(),
            budget,
            data: spooled_tempfile(usize::MAX),
            bytes: 0,
            name: Vec::new(),
            has_data: false,
            first_line: true,
            skip_lf: false,
            line: Line::default(),
        }
    }

    /// Split on CR, LF or CRLF even if a network chunk ends in the middle
    /// of the delimiter. EOF never supplies an implicit blank line.
    pub fn push(&mut self, chunk: &[u8]) {
        for mut part in chunk.split_inclusive(|b| matches!(b, b'\r' | b'\n')) {
            if std::mem::take(&mut self.skip_lf) && part == b"\n" {
                continue;
            }
            let end = matches!(part.last(), Some(b'\r' | b'\n'));
            if end {
                self.skip_lf = part.last() == Some(&b'\r');
                part = &part[..part.len() - 1];
            }
            if matches!(self.line.field, Field::Prefix) {
                let prefix = &mut self.line.prefix;
                while let Some((&byte, rest)) = part.split_first() {
                    part = rest;
                    if byte == b':' || prefix.len() >= 8 {
                        let field = if self.first_line {
                            prefix.strip_prefix(b"\xef\xbb\xbf").unwrap_or(prefix)
                        } else {
                            prefix
                        };
                        self.line.field = match field {
                            b"event" if byte == b':' => {
                                self.name.clear();
                                Field::Name
                            }
                            b"data" if byte == b':' => {
                                if self.has_data {
                                    self.append(b"\n");
                                }
                                self.has_data = true;
                                Field::Data
                            }
                            _ => Field::Ignore,
                        };
                        self.line.skip_space = true;
                        break;
                    }
                    prefix.push(byte);
                }
            }
            if !part.is_empty() && std::mem::take(&mut self.line.skip_space) {
                part = part.strip_prefix(b" ").unwrap_or(part);
            }
            match self.line.field {
                Field::Data if !part.is_empty() => self.append(part),
                Field::Name if self.name.len() < 128 => self
                    .name
                    .extend_from_slice(&part[..part.len().min(128 - self.name.len())]),
                _ => {}
            }
            if end {
                self.first_line = false;
                let line = std::mem::take(&mut self.line);
                if matches!(line.field, Field::Prefix) && line.prefix.is_empty() {
                    self.dispatch();
                }
            }
        }
    }

    fn append(&mut self, data: &[u8]) {
        self.bytes = self.bytes.saturating_add(data.len());
        // Include decoded fields, output assembly and serialization in the reservation.
        // Under memory pressure stream one event to an unnamed file for metadata-only
        // decoding. A large event must not prevent the next usage event being read.
        let required = self
            .projection
            .retained_bytes()
            .saturating_mul(4)
            .saturating_add(self.bytes.saturating_mul(8));
        if (!self.data.is_rolled()
            && !self.budget.reserve(required)
            && self.bytes > 128
            && self.data.roll().is_err())
            || self.data.write_all(data).is_err()
        {
            self.projection.invalidate();
        }
    }

    fn dispatch(&mut self) {
        if self.has_data {
            let event = std::mem::replace(&mut self.data, spooled_tempfile(usize::MAX));
            let name = std::str::from_utf8(&self.name).unwrap_or("");
            match event.into_inner() {
                SpooledData::InMemory(bytes) => {
                    let bytes = bytes.get_ref().as_slice();
                    let required = self
                        .projection
                        .retained_bytes()
                        .saturating_mul(4)
                        .saturating_add(bytes.len().saturating_mul(8));
                    if bytes != b"[DONE]" && !self.budget.reserve(required) {
                        // A stream of tiny deltas can also exceed the budget.
                        self.projection.metadata_only(name, bytes);
                    } else {
                        self.projection.event(name, bytes);
                    }
                }
                SpooledData::OnDisk(mut file) => {
                    if file.rewind().is_ok() {
                        self.projection.metadata_only(name, BufReader::new(file));
                    } else {
                        self.projection.invalidate();
                    }
                }
            }
            self.bytes = 0;
            self.has_data = false;
            self.budget
                .release_excess(self.projection.retained_bytes().saturating_mul(4));
        }
        self.name.clear();
    }

    pub fn into_body(self) -> Option<Bytes> {
        let body = self.projection.into_response()?;
        Some(self.budget.body(body))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::Value;

    #[test]
    fn split_delimiters_and_multiline_data_have_one_shared_terminal() {
        let bytes =
            concat!("\u{feff}data: {\"choices\":[{\"index\":0,\r\n",
            "data: \"delta\":{\"content\":\"hello\"}}],\"usage\":{\"prompt_tokens\":1}}\r\n\r\n",
            ": comment\n\n",
            "data: {\"choices\":[{\"index\":0,\"delta\":{},\"finish_reason\":\"stop\"}]}\r\n\n",
            "data: {\"choices\":[],\"usage\":{\"prompt_tokens\":7}}\n\n");
        let mut events = EventStream::new(Budget::new(None));
        for byte in bytes.as_bytes().chunks(1) {
            events.push(byte);
        }
        assert!(events.projection.completed());
        let json: Value = serde_json::from_slice(&events.into_body().unwrap()).unwrap();
        assert_eq!(json["choices"][0]["message"]["content"], "hello");
        assert_eq!(json["usage"]["prompt_tokens"], 7);
    }

    #[test]
    fn eof_neither_completes_missing_finish_nor_dispatches_partial_events() {
        for tail in ["", "data: [DONE]\n\n", "data: {\"choices\":[{\"delta\":{},\"finish_reason\":\"stop\"}],\"usage\":{\"prompt_tokens\":9}}\n"] {
            let mut events=EventStream::new(Budget::new(None));
            events.push(b"data: {\"choices\":[{\"delta\":{\"content\":\"hello\"}}],\"usage\":{\"prompt_tokens\":8}}\n\n");
            events.push(tail.as_bytes());
            assert!(!events.projection.ended());
            assert_eq!(events.projection.terminal(), None);
            assert_eq!(events.projection.usage().unwrap()["prompt_tokens"],8);
            assert!(events.into_body().is_none());
        }
    }

    #[test]
    fn responses_turn_requires_an_assistant_and_no_pending_tools_even_without_a_copy() {
        use serde_json::json;
        let assistant = json!({"type":"message","role":"assistant","content":"x".repeat(512)});
        for (output, expected) in [
            (json!([]), None),
            (json!([{"type":"function_call"}]), Some(false)),
            (json!([assistant, {"type":"function_call"}]), Some(false)),
            (
                json!([assistant, {"type":"mcp_approval_request"}]),
                Some(false),
            ),
            (json!([assistant, {"type":"unrecognized"}]), None),
            (json!([{"type":"web_search_call"}]), None),
            (json!([{"type":"web_search_call"}, assistant]), Some(true)),
        ] {
            let data = json!({"response":{"status":"completed","output":output,"usage":{"input_tokens":6}}});
            let event = format!("event: response.completed\ndata: {data}\n\n");
            let empty: Arc<dyn MemoryPool> = Arc::new(Semaphore::new(0));
            for budget in [None, Some(empty)] {
                let mut events = EventStream::new(Budget::new(budget));
                events.push(event.as_bytes());
                assert!(events.projection.completed());
                assert_eq!(events.projection.terminal(), expected);
                assert_eq!(events.projection.usage().unwrap()["input_tokens"], 6);
            }
        }
    }

    #[test]
    fn named_errors_keep_the_latest_usage_and_never_complete_the_turn() {
        use serde_json::json;
        let before = json!({"input_tokens":10,"output_tokens":1});
        let after = json!({"input_tokens":43,"output_tokens":21});
        for (data, expected) in [
            (json!({"usage":after}).to_string(), &after),
            (
                json!({"type":"error","response":{"usage":after},"message":"x".repeat(512)})
                    .to_string(),
                &after,
            ),
            ("plain text".into(), &before),
            ("{\"usage\":".into(), &before),
        ] {
            for kib in [0, 16] {
                let mut events = EventStream::new(Budget::new(Some(Arc::new(Semaphore::new(kib)))));
                events.push(format!("data: {{\"type\":\"response.in_progress\",\"response\":{{\"usage\":{before}}}}}\n\n").as_bytes());
                events.push(format!("event: error\ndata: {data}\n\n").as_bytes());
                assert_eq!(events.projection.usage(), Some(expected));
                assert!(events.projection.ended());
                assert!(!events.projection.completed());
                assert_eq!(events.projection.terminal(), None);
                assert!(events.into_body().is_none());
            }
        }
    }

    #[test]
    fn sparse_tool_replay_uses_the_last_call_in_output_order() {
        use pc_gateway_protocol::tool_fingerprint;
        use serde_json::json;
        for kib in [0, 16] {
            for explicit in [false, true] {
                let mut events = EventStream::new(Budget::new(Some(Arc::new(Semaphore::new(kib)))));
                for (index, id) in [(1, "last"), (0, "first")] {
                    let event = json!({"type":"response.output_item.added","output_index":index,
                        "item":{"type":"function_call","id":"item","call_id":id,"name":"run"}});
                    events.push(format!("data: {event}\n\n").as_bytes());
                }
                events.push(b"data: {\"type\":\"response.function_call_arguments.done\",\"output_index\":1,\"arguments\":\"{}\"}\n\n");
                assert_eq!(events.projection.tool_fingerprint(), None);
                let output = if explicit {
                    json!([{"type":"function_call","call_id":"final"}])
                } else {
                    json!([])
                };
                let end = json!({"type":"response.completed","response":{"status":"completed","output":output}});
                events.push(format!("data: {end}\n\n").as_bytes());
                assert_eq!(events.projection.terminal(), Some(false));
                assert_eq!(
                    events.projection.tool_fingerprint(),
                    Some(tool_fingerprint(if explicit { "final" } else { "last" }))
                );
            }
        }
    }

    #[test]
    fn chat_allows_only_expiry_metadata_after_a_choice_finishes() {
        use serde_json::json;
        for kib in [0, 16] {
            for (delta, valid) in [
                (json!({"audio":{"expires_at":123}}), true),
                (json!({"audio":{"expires_at":123, "data":"YQ=="}}), false),
                (
                    json!({"audio":{"expires_at":123}, "content":"extra"}),
                    false,
                ),
                (json!({"tool_calls":[{"index":0,"id":"late"}]}), false),
            ] {
                let mut events = EventStream::new(Budget::new(Some(Arc::new(Semaphore::new(kib)))));
                events.push(b"data: {\"choices\":[{\"delta\":{\"audio\":{\"data\":\"YQ==\"}},\"finish_reason\":\"stop\"}]}\n\n");
                let update = json!({"choices":[{"index":0,"delta":delta,"finish_reason":null}]});
                events.push(format!("data: {update}\n\n").as_bytes());
                events.push(
                    b"data: {\"choices\":[],\"usage\":{\"prompt_tokens\":17}}\n\ndata: [DONE]\n\n",
                );
                assert_eq!(events.projection.completed(), valid);
                assert_eq!(
                    events.projection.usage(),
                    Some(&json!({"prompt_tokens":17}))
                );
            }
        }
    }

    #[test]
    fn chat_delivery_requires_distinct_finishes_for_all_requested_choices() {
        use serde_json::json;
        for kib in [0, 16] {
            for (indices, complete) in [
                (vec![0, 1], true),
                (vec![1, 0], true),
                (vec![0], false),
                (vec![0, 0], false),
                (vec![0, 2], false),
            ] {
                let mut events = EventStream::new(Budget::new(Some(Arc::new(Semaphore::new(kib)))));
                events.projection.expect_chat_choices(2);
                for index in indices {
                    assert!(!events.projection.ended());
                    let event = json!({"choices":[{"index":index,"delta":{"content":"ok"},"finish_reason":"stop"}]});
                    events.push(format!("data: {event}\n\n").as_bytes());
                }
                events.push(b"data: [DONE]\n\n");
                assert_eq!(events.projection.completed(), complete);
                assert_eq!(events.projection.terminal(), complete.then_some(true));
            }
        }
    }

    #[test]
    fn chat_replay_tracks_the_last_call_per_choice_even_without_a_capture_copy() {
        use pc_gateway_protocol::tool_fingerprint;
        use serde_json::json;
        for kib in [0, 16] {
            let mut events = EventStream::new(Budget::new(Some(Arc::new(Semaphore::new(kib)))));
            events.projection.expect_chat_choices(3);
            for (choice, index, id) in [(2, 1, "last"), (1, 0, "only"), (2, 0, "first")] {
                let delta = json!({"choices":[{"index":choice,"delta":{"tool_calls":[{"index":index,"id":id}]}}]});
                events.push(format!("data: {delta}\n\n").as_bytes());
            }
            for (index, reason) in [(0, "stop"), (2, "tool_calls"), (1, "tool_calls")] {
                assert!(events.projection.replay_tools().is_empty());
                let end = json!({"choices":[{"index":index,"delta":{},"finish_reason":reason}]});
                events.push(format!("data: {end}\n\n").as_bytes());
            }
            assert!(events.projection.completed());
            assert_eq!(events.projection.terminal(), Some(false));
            assert_eq!(
                events.projection.replay_tools(),
                [
                    Some(tool_fingerprint("only")),
                    Some(tool_fingerprint("last"))
                ]
            );
            assert_eq!(events.into_body().is_some(), kib > 0);
        }
    }

    #[test]
    fn sparse_responses_keep_pending_tools_even_when_text_was_reconstructed() {
        use serde_json::json;
        let added = json!({"type":"response.output_item.added","output_index":1,"item":{"type":"function_call"}});
        let arguments = json!({"type":"response.function_call_arguments.done","output_index":1,"arguments":"{}"});
        let custom =
            json!({"type":"response.custom_tool_call_input.done","output_index":1,"input":"read"});
        for pending in [
            vec![],
            vec![&added],
            vec![&added, &arguments],
            vec![&arguments],
            vec![&custom],
        ] {
            for kib in [0, 16] {
                for output in [json!([]), json!([{"type":"message","role":"assistant"}])] {
                    let mut events =
                        EventStream::new(Budget::new(Some(Arc::new(Semaphore::new(kib)))));
                    events.push(b"data: {\"type\":\"response.output_text.delta\",\"delta\":\"working\"}\n\n");
                    for event in &pending {
                        events.push(format!("data: {event}\n\n").as_bytes());
                    }
                    let end = json!({"type":"response.completed","response":{"status":"completed","output":output}});
                    events.push(format!("data: {end}\n\n").as_bytes());
                    assert!(events.projection.completed());
                    let terminal = pending.is_empty() || !output.as_array().unwrap().is_empty();
                    assert_eq!(
                        events.projection.terminal(),
                        Some(terminal),
                        "{kib} {pending:?}"
                    );
                }
            }
        }
    }

    #[test]
    fn metadata_only_keeps_chat_and_sparse_responses_tool_state_across_events() {
        use serde_json::json;
        for (first, last, expected) in [
            (
                json!({"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"name":"lookup"}}]}}]}),
                json!({"choices":[{"delta":{},"finish_reason":"stop"}]}),
                Some(false),
            ),
            (
                json!({"choices":[{"delta":{"content":"partial"}}]}),
                json!({"choices":[{"delta":{},"finish_reason":"length"}]}),
                Some(false),
            ),
            (
                json!({"type":"response.output_item.done","item":{"type":"function_call"}}),
                json!({"type":"response.completed","response":{"output":[]}}),
                Some(false),
            ),
            (
                json!({"type":"response.output_text.delta","delta":"hello"}),
                json!({"type":"response.completed","response":{"output":[]}}),
                Some(true),
            ),
        ] {
            for omit_first in [true, false] {
                let pool = Arc::new(Semaphore::new(if omit_first { 0 } else { 8 }));
                let mut events = EventStream::new(Budget::new(Some(pool.clone())));
                events.push(format!("data: {first}\n\n").as_bytes());
                assert_eq!(events.projection.terminal(), None);
                let mut last = last.clone();
                if omit_first {
                    pool.add_permits(8);
                } else {
                    last["padding"] = "x".repeat(2048).into();
                }
                events.push(format!("data: {last}\n\n").as_bytes());
                assert!(events.projection.completed());
                assert_eq!(events.projection.terminal(), expected);
                assert!(events.into_body().is_none());
            }
        }
    }
}
