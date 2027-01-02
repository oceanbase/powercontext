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
use pc_gateway_protocol::{GrokToolNames, StreamProjection};
use pc_gateway_types::TransportFailure;
use std::io::{BufReader, Seek, Write};
use std::sync::Arc;
use tempfile::tempfile;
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

    fn has_headroom(&self) -> bool {
        match (&self.pool, &self.permits) {
            (None, _) => true,
            (Some(_), Some(held)) => held.semaphore().available_permits() >= 64,
            (Some(_), None) => false,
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

    /// Keep a small KiB slack when the shared pool has ample headroom so per-delta
    /// framing does not ping-pong the global semaphore on every SSE token. Under
    /// tight budgets (< 64 KiB free) release excess permits immediately.
    fn release_excess_slack(&mut self, bytes: usize, slack_kib: usize) {
        if let Some(held) = self.permits.as_mut() {
            let target = bytes.div_ceil(1024);
            let slack = if held.semaphore().available_permits() >= 64 {
                slack_kib
            } else {
                0
            };
            let ceiling = target.saturating_add(slack);
            if held.num_permits() > ceiling {
                let extra = held.num_permits() - target;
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
    prefix: [u8; 8],
    prefix_len: u8,
    field: Field,
    skip_space: bool,
}

impl Line {
    fn prefix(&self) -> &[u8] {
        &self.prefix[..self.prefix_len as usize]
    }

    fn push_prefix(&mut self, byte: u8) {
        let len = self.prefix_len as usize;
        if len < self.prefix.len() {
            self.prefix[len] = byte;
            self.prefix_len += 1;
        }
    }

    fn reset(&mut self) {
        self.prefix_len = 0;
        self.field = Field::Prefix;
        self.skip_space = false;
    }
}

/// Reusable single-event buffer: keeps one in-memory `Vec<u8>` across SSE events
/// and spills to an unnamed temporary file only when the shared memory budget cannot
/// hold a large event.
enum EventBuffer {
    InMemory(Vec<u8>),
    OnDisk(std::fs::File),
}

const MAX_RETAINED_EVENT_CAPACITY: usize = 8 * 1024;
const EVENT_STREAM_SLACK_KIB: usize = 8;

impl EventBuffer {
    fn new() -> Self {
        Self::InMemory(Vec::new())
    }

    fn is_on_disk(&self) -> bool {
        matches!(self, Self::OnDisk(_))
    }

    fn retained_capacity(&self) -> usize {
        match self {
            Self::InMemory(buf) => buf.capacity(),
            Self::OnDisk(_) => 0,
        }
    }

    fn drop_idle(&mut self) {
        if let Self::InMemory(buf) = self {
            *buf = Vec::new();
        }
    }

    fn spill(&mut self) -> std::io::Result<()> {
        let Self::InMemory(buf) = self else {
            return Ok(());
        };
        let mut file = tempfile()?;
        file.write_all(buf)?;
        *self = Self::OnDisk(file);
        Ok(())
    }

    fn write_all(&mut self, data: &[u8]) -> std::io::Result<()> {
        match self {
            Self::InMemory(buf) => {
                buf.extend_from_slice(data);
                Ok(())
            }
            Self::OnDisk(file) => file.write_all(data),
        }
    }
}

/// Only Grok Responses with namespaced tools require event-level rewriting.
/// The regular SSE decoder supplies the event boundaries and joined data.
/// Hold back an incomplete event so a split name never reaches the client.
pub(crate) struct GrokEvents<'a> {
    names: &'a GrokToolNames,
    pending: Vec<u8>,
    budget: Budget,
}

impl<'a> GrokEvents<'a> {
    pub fn new(names: &'a GrokToolNames, pool: Option<Arc<dyn MemoryPool>>) -> Self {
        Self {
            names,
            pending: Vec::new(),
            budget: Budget::new(pool),
        }
    }

    /// Yield at most one event. Never reserve a whole network read or publish
    /// terminal state before earlier events in that read reach the client.
    pub fn next(
        &mut self,
        events: &mut EventStream,
        chunk: &mut Bytes,
    ) -> Result<Bytes, TransportFailure> {
        let mut read = 0;
        for part in chunk.split_inclusive(|b| matches!(b, b'\r' | b'\n')) {
            read += part.len();
            if events.skip_lf && self.pending.is_empty() && part == b"\n" {
                events.skip_lf = false;
                return Ok(chunk.split_to(read));
            }
            // Reserve the raw frame and the decoded data. Discard optional
            // capture before giving up on delivery of a mandatory tool event.
            let size = self
                .pending
                .len()
                .saturating_add(part.len())
                .saturating_add(1);
            let mut reserve = |events: &mut EventStream| {
                self.budget.reserve(size.saturating_mul(2))
                    && events.budget.reserve(
                        events
                            .projection
                            .retained_bytes()
                            .saturating_mul(4)
                            .saturating_add(
                                size.saturating_mul(8).max(events.data.retained_capacity()),
                            ),
                    )
            };
            if !reserve(events) {
                events.projection.omit_body();
                if !events.has_data {
                    events.data.drop_idle();
                }
                events.budget.release_excess(
                    events
                        .bytes
                        .saturating_mul(8)
                        .max(events.data.retained_capacity()),
                );
                if !reserve(events) {
                    return Err(TransportFailure::Capacity);
                }
            }
            self.pending.extend_from_slice(part);
            if !events.line_part(part) {
                continue;
            }
            // CR alone dispatches an SSE event. Include any already available LF.
            if events.skip_lf && chunk.get(read) == Some(&b'\n') {
                self.pending.push(b'\n');
                read += 1;
                events.skip_lf = false;
            }
            let _ = chunk.split_to(read);
            let replacement = events.dispatch(|name, data| {
                self.names
                    .restore_event(name, data.ok_or(TransportFailure::Capacity)?)
                    .map_err(|_| TransportFailure::InvalidEvent)
            })?;
            let pool = self.budget.pool.clone();
            let mut budget = std::mem::replace(&mut self.budget, Budget::new(pool));
            let frame = std::mem::take(&mut self.pending);
            let Some(json) = replacement else {
                return Ok(budget.body(frame));
            };
            let size = frame.len().saturating_add(json.len());
            if !budget.reserve(size.saturating_mul(2)) {
                return Err(TransportFailure::Capacity);
            }
            let mut output = Vec::with_capacity(size);
            replace_event_data(&frame, &json, &mut output);
            return Ok(budget.body(output));
        }
        *chunk = Bytes::new();
        Ok(Bytes::new())
    }
}

/// Keep event, id, comments, BOM and line endings intact. Extra data lines
/// become whitespace after the rewritten JSON rather than duplicate payloads.
fn replace_event_data(frame: &[u8], json: &[u8], output: &mut Vec<u8>) {
    let mut replacement = Some(json);
    let mut start = 0;
    for (i, &byte) in frame.iter().enumerate() {
        if matches!(byte, b'\r' | b'\n') {
            let mut line = &frame[start..i];
            if start == 0 && line.starts_with(b"\xef\xbb\xbf") {
                output.extend_from_slice(&line[..3]);
                line = &line[3..];
            }
            if line.starts_with(b"data:") {
                output.extend_from_slice(b"data: ");
                if let Some(json) = replacement.take() {
                    output.extend_from_slice(json);
                }
            } else {
                output.extend_from_slice(line);
            }
            output.push(byte);
            start = i + 1;
        }
    }
}

pub fn buffered_sse_ended(body: &[u8], expected: u64) -> bool {
    let mut events = EventStream::new(Budget::new(None));
    events.projection.expect_chat_choices(expected);
    events.push(body);
    events.finish();
    events.projection.ended()
}

pub(crate) struct EventStream {
    pub projection: StreamProjection,
    budget: Budget,
    data: EventBuffer,
    bytes: usize,
    name: [u8; 128],
    name_len: u8,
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
            data: EventBuffer::new(),
            bytes: 0,
            name: [0; 128],
            name_len: 0,
            has_data: false,
            first_line: true,
            skip_lf: false,
            line: Line::default(),
        }
    }

    /// Split on CR, LF or CRLF even if a network chunk ends in the middle
    /// of the delimiter. EOF never supplies an implicit blank line.
    pub fn push(&mut self, chunk: &[u8]) {
        for part in chunk.split_inclusive(|b| matches!(b, b'\r' | b'\n')) {
            if self.line_part(part) {
                self.dispatch(|_, _| ());
            }
        }
    }

    pub fn finish(&mut self) {
        if self.has_data {
            self.projection.invalidate();
        }
    }

    /// Feed exactly one line fragment and report a complete event boundary.
    fn line_part(&mut self, mut part: &[u8]) -> bool {
        if std::mem::take(&mut self.skip_lf) && part == b"\n" {
            return false;
        }
        let end = matches!(part.last(), Some(b'\r' | b'\n'));
        if end {
            self.skip_lf = part.last() == Some(&b'\r');
            part = &part[..part.len() - 1];
        }
        if matches!(self.line.field, Field::Prefix) {
            while let Some((&byte, rest)) = part.split_first() {
                part = rest;
                if byte == b':' || self.line.prefix_len as usize >= self.line.prefix.len() {
                    let prefix = self.line.prefix();
                    let field = if self.first_line {
                        prefix.strip_prefix(b"\xef\xbb\xbf").unwrap_or(prefix)
                    } else {
                        prefix
                    };
                    self.line.field = match field {
                        b"event" if byte == b':' => {
                            self.name_len = 0;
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
                self.line.push_prefix(byte);
            }
        }
        if !part.is_empty() && std::mem::take(&mut self.line.skip_space) {
            part = part.strip_prefix(b" ").unwrap_or(part);
        }
        match self.line.field {
            Field::Data if !part.is_empty() => self.append(part),
            Field::Name => {
                let len = self.name_len as usize;
                let take = part.len().min(self.name.len() - len);
                self.name[len..len + take].copy_from_slice(&part[..take]);
                self.name_len = (len + take) as u8;
            }
            _ => {}
        }
        if end {
            self.first_line = false;
            let is_blank = matches!(self.line.field, Field::Prefix) && self.line.prefix_len == 0;
            self.line.reset();
            return is_blank;
        }
        false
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
            .saturating_add(
                self.bytes
                    .saturating_mul(8)
                    .max(self.data.retained_capacity()),
            );
        if (!self.data.is_on_disk()
            && !self.budget.reserve(required)
            && self.bytes > 128
            && self.data.spill().is_err())
            || self.data.write_all(data).is_err()
        {
            self.projection.invalidate();
        }
    }

    /// Inspect the joined event data before the projection consumes it. A
    /// metadata-only event has no in-memory bytes available for rewriting.
    fn dispatch<T>(&mut self, on_event: impl FnOnce(&str, Option<&[u8]>) -> T) -> T {
        let result;
        if self.has_data {
            let name = std::str::from_utf8(&self.name[..self.name_len as usize]).unwrap_or("");
            match &mut self.data {
                EventBuffer::InMemory(buf) => {
                    let bytes = buf.as_slice();
                    let required = self
                        .projection
                        .retained_bytes()
                        .saturating_mul(4)
                        .saturating_add(bytes.len().saturating_mul(8).max(buf.capacity()));
                    if bytes != b"[DONE]" && !self.budget.reserve(required) {
                        result = on_event(name, None);
                        // A stream of tiny deltas can also exceed the budget.
                        self.projection.metadata_only(name, bytes);
                    } else {
                        result = on_event(name, Some(bytes));
                        self.projection.event(name, bytes);
                    }
                    buf.clear();
                    // Keep small buffers for reuse only while the pool has headroom and
                    // permits cover the live retained capacity; drop oversized or unbudgeted
                    // buffers immediately so idle streams cannot retain heap outside the pool.
                    let retained_target = self
                        .projection
                        .retained_bytes()
                        .saturating_mul(4)
                        .saturating_add(buf.capacity());
                    if buf.capacity() > MAX_RETAINED_EVENT_CAPACITY
                        || !self.budget.has_headroom()
                        || !self.budget.reserve(retained_target)
                    {
                        *buf = Vec::new();
                    }
                }
                EventBuffer::OnDisk(_) => {
                    let EventBuffer::OnDisk(mut file) =
                        std::mem::replace(&mut self.data, EventBuffer::new())
                    else {
                        unreachable!()
                    };
                    result = on_event(name, None);
                    if file.rewind().is_ok() {
                        self.projection.metadata_only(name, BufReader::new(file));
                    } else {
                        self.projection.invalidate();
                    }
                }
            }
            self.bytes = 0;
            self.has_data = false;
            self.budget.release_excess_slack(
                self.projection
                    .retained_bytes()
                    .saturating_mul(4)
                    .saturating_add(self.data.retained_capacity()),
                EVENT_STREAM_SLACK_KIB,
            );
        } else {
            result = on_event("", Some(&[]));
        }
        self.name_len = 0;
        result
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

    impl GrokEvents<'_> {
        fn push(
            &mut self,
            events: &mut EventStream,
            chunk: &[u8],
        ) -> Result<Bytes, TransportFailure> {
            let mut chunk = Bytes::copy_from_slice(chunk);
            let mut output = Vec::new();
            while !chunk.is_empty() {
                output.extend_from_slice(&self.next(events, &mut chunk)?);
            }
            Ok(output.into())
        }
    }

    fn namespaced_tools() -> GrokToolNames {
        let request = serde_json::from_value(serde_json::json!({
            "model": "test", "messages": [], "output_limits": {},
            "tools": [{"type":"namespace","name":"fs","tools":[{"type":"function","name":"read"}]}]
        }))
        .unwrap();
        GrokToolNames::from_request(&request).unwrap().unwrap()
    }

    #[test]
    fn grok_preserves_event_boundaries_and_only_rewrites_tool_identities() {
        let names = namespaced_tools();
        let unchanged = concat!(
            "\u{feff}: keep-alive\r\n\r\n",
            "event: response.output_text.delta\r\n",
            "data: {\"delta\":\"fs__read\"}\r\n\r\n",
            "data: {\"type\":\"response.output_item.added\",\"item\":",
            "{\"type\":\"function_call\",\"name\":\"other__read\"}}\n\n"
        );
        let tool = concat!("id: 7\r\nevent: response.output_item.done\r\n",
            "data: {\"item\":{\"type\":\"function_call\",\r\n",
            "data: \"name\":\"fs__read\",\"call_id\":\"id\",\"encrypted_function_args\":[1]}}\r\n\r\n");
        let terminal = "data: {\"type\":\"response.completed\",\"response\":{\"status\":\"completed\",\"output\":[]}}\r\n\r\n";
        for size in [1, 7, usize::MAX] {
            let mut events = EventStream::new(Budget::new(None));
            let mut grok = GrokEvents::new(&names, None);
            let mut feed = |wire: &str| {
                let mut out = Vec::new();
                for chunk in wire.as_bytes().chunks(size) {
                    out.extend_from_slice(&grok.push(&mut events, chunk).unwrap());
                }
                String::from_utf8(out).unwrap()
            };
            assert_eq!(feed(unchanged), unchanged);
            let rewritten = feed(tool);
            assert!(rewritten.starts_with("id: 7\r\nevent: response.output_item.done\r\n"));
            assert!(rewritten.ends_with("\r\n\r\n"));
            let data = rewritten
                .lines()
                .filter_map(|s| s.strip_prefix("data:"))
                .collect::<Vec<_>>()
                .join("\n");
            let item = &serde_json::from_str::<Value>(&data).unwrap()["item"];
            assert_eq!(item["name"], "read");
            assert_eq!(item["namespace"], "fs");
            assert_eq!(item["call_id"], "id");
            assert_eq!(item["encrypted_function_args"], serde_json::json!([1]));
            assert_eq!(feed(terminal), terminal);
        }
    }

    #[test]
    fn grok_keeps_delivering_events_after_optional_capture_exhausts_the_pool() {
        let names = namespaced_tools();
        let pool = Arc::new(Semaphore::new(16));
        let mut grok = GrokEvents::new(&names, Some(pool.clone()));
        let mut events = EventStream::new(Budget::new(Some(pool)));
        let delta = format!(
            "data: {{\"type\":\"response.output_text.delta\",\"delta\":\"{}\"}}\n\n",
            "x".repeat(300)
        );
        let coalesced = delta.repeat(32);
        assert_eq!(
            grok.push(&mut events, coalesced.as_bytes()).unwrap(),
            coalesced
        );
        assert_eq!(events.projection.retained_bytes(), 0);
        let error = "event: error\ndata: provider failure\n\n";
        assert_eq!(grok.push(&mut events, error.as_bytes()).unwrap(), error);
        assert!(events.projection.ended());
        assert!(!events.projection.completed());
        assert!(events.into_body().is_none());
    }

    #[test]
    fn grok_does_not_forward_ambiguous_or_unaffordable_events() {
        let names = namespaced_tools();
        let mut events = EventStream::new(Budget::new(None));
        let mut grok = GrokEvents::new(&names, None);
        assert!(grok
            .push(&mut events, b"data: {\"item\":{\"name\":\"fs__re")
            .unwrap()
            .is_empty());
        assert_eq!(
            grok.push(&mut events, b"ad\",\"name\":\"other\"}}\n\n"),
            Err(TransportFailure::InvalidEvent)
        );
        let mut grok = GrokEvents::new(&names, Some(Arc::new(Semaphore::new(0))));
        assert_eq!(
            grok.push(&mut events, b"data: {"),
            Err(TransportFailure::Capacity)
        );
    }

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

    #[test]
    fn event_stream_reuses_buffer_handles_long_prefixes_and_releases_permits() {
        let pool = Arc::new(Semaphore::new(1024));
        {
            let mut events = EventStream::new(Budget::new(Some(pool.clone())));
            // Prefix longer than 8 bytes is ignored cleanly with stack prefix buffer.
            events.push(b"x-very-long-ignored-field: 123\r\n");
            events.push(b"data: {\"id\":\"cmpl\",\"service_tier\":\"default\",\"choices\":[{\"index\":0,\"delta\":{\"role\":\"assistant\",\"content\":\"a\"}}]}\n\n");
            // Huge event (> 64 KiB) grows buffer then shrinks capacity cleanly on dispatch.
            let big = format!(
                "data: {{\"id\":\"cmpl\",\"service_tier\":\"default\",\"choices\":[{{\"index\":0,\"delta\":{{\"content\":\"{}\"}}}}]}}\n\n",
                "z".repeat(70_000)
            );
            events.push(big.as_bytes());
            events.push(b"data: {\"id\":\"cmpl\",\"choices\":[{\"index\":0,\"delta\":{},\"finish_reason\":\"stop\"}]}\n\ndata: [DONE]\n\n");
            let body = events.into_body().unwrap();
            let parsed: Value = serde_json::from_slice(&body).unwrap();
            assert_eq!(
                parsed["choices"][0]["message"]["content"]
                    .as_str()
                    .unwrap()
                    .len(),
                70_001
            );
            drop(body);
        }
        assert_eq!(pool.available_permits(), 1024);

        // Disk spill followed by subsequent event when permits recover.
        let tight = Arc::new(Semaphore::new(0));
        let mut spilled = EventStream::new(Budget::new(Some(tight.clone())));
        let large = format!(
            "data: {{\"choices\":[{{\"index\":0,\"delta\":{{\"content\":\"{}\"}}}}]}}\n\n",
            "y".repeat(512)
        );
        spilled.push(large.as_bytes());
        tight.add_permits(64);
        spilled.push(b"data: {\"choices\":[{\"index\":0,\"delta\":{},\"finish_reason\":\"stop\"}],\"usage\":{\"total_tokens\":9}}\n\ndata: [DONE]\n\n");
        assert!(spilled.projection.completed());
        assert_eq!(spilled.projection.usage().unwrap()["total_tokens"], 9);
        assert!(spilled.into_body().is_none());
        assert_eq!(tight.available_permits(), 64);
    }

    #[test]
    fn event_stream_never_retains_unbudgeted_buffer_capacity_across_open_streams() {
        let pool = Arc::new(Semaphore::new(1024));

        // Large single event (48 KiB response.created) must free its oversized buffer
        // on dispatch instead of leaving uncharged capacity behind.
        let large_created = format!(
            "event: response.created\ndata: {{\"type\":\"response.created\",\"response\":{{\"instructions\":\"{}\"}}}}\n",
            "x".repeat(48 * 1024)
        );
        let mut single = EventStream::new(Budget::new(Some(pool.clone())));
        single.push(large_created.as_bytes());
        assert!(pool.available_permits() < 1024);
        single.push(b"\n");
        assert_eq!(single.data.retained_capacity(), 0);
        assert_eq!(pool.available_permits(), 1024);
        drop(single);

        // 28 concurrent open Responses streams each dispatching a 40 KiB response.created
        // event against a shared 1 MiB pool must not retain unbudgeted buffer capacity.
        let medium_created = format!(
            "event: response.created\ndata: {{\"type\":\"response.created\",\"response\":{{\"instructions\":\"{}\"}}}}\n\n",
            "a".repeat(40 * 1024)
        );
        let mut large_streams: Vec<_> = (0..28)
            .map(|_| EventStream::new(Budget::new(Some(pool.clone()))))
            .collect();
        for stream in &mut large_streams {
            stream.push(medium_created.as_bytes());
        }
        let retained_large: usize = large_streams
            .iter()
            .map(|s| s.data.retained_capacity())
            .sum();
        let charged_large = (1024 - pool.available_permits()) * 1024;
        assert_eq!(retained_large, 0);
        assert!(retained_large <= charged_large);
        drop(large_streams);
        assert_eq!(pool.available_permits(), 1024);

        // Small retained buffers (<= 8 KiB) remain charged in permits while open, and
        // drop immediately once pool headroom tightens so aggregate live capacity never
        // exceeds the charged permits or the 1 MiB shared pool.
        let small_created = format!(
            "event: response.created\ndata: {{\"type\":\"response.created\",\"response\":{{\"instructions\":\"{}\"}}}}\n\n",
            "b".repeat(4 * 1024)
        );
        let mut small_streams: Vec<_> = (0..300)
            .map(|_| EventStream::new(Budget::new(Some(pool.clone()))))
            .collect();
        for stream in &mut small_streams {
            stream.push(small_created.as_bytes());
        }
        let retained_small: usize = small_streams
            .iter()
            .map(|s| s.data.retained_capacity())
            .sum();
        let charged_small = (1024 - pool.available_permits()) * 1024;
        assert!(
            retained_small > 0,
            "small buffers should be reused while headroom exists"
        );
        assert!(
            retained_small <= charged_small,
            "retained buffer bytes ({retained_small}) exceeded charged permits ({charged_small})"
        );
        assert!(
            retained_small <= 1024 * 1024,
            "retained buffer bytes ({retained_small}) exceeded 1 MiB shared pool"
        );
        drop(small_streams);
        assert_eq!(pool.available_permits(), 1024);
    }
}
