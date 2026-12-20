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

//! SSE 解析。
//!
//! RFC 约束：strict 模式在完整 output/check 之后才组帧，
//! 因此网关 v1 对上游流是全量缓冲单元，不做增量放行；
//! bounded streaming 是后续独立提案。Core 在 before_send 许可提前交付的请求是例外：
//! 传输器把原始字节边读边交给调用方，同时照常缓冲完整单元。

use bytes::Bytes;

/// 缓冲中的一个原始事件（不解释语义；语义归 output/check 与调用方）。
#[derive(Debug, Clone)]
pub struct RawSseEvent {
    pub event: Option<String>,
    pub data: Bytes,
}

/// 增量解析器：从上游字节流切出原始 SSE 事件。
/// 只做切帧，不做内容检查——检查的是完整单元。
#[derive(Default)]
pub struct SseFramer {
    buf: Vec<u8>,
    scan_from: usize,
}

impl SseFramer {
    pub fn push(&mut self, chunk: &[u8]) {
        self.buf.extend_from_slice(chunk);
    }

    /// 取出所有完整事件（以空行分隔）。
    pub fn take_events(&mut self) -> Vec<RawSseEvent> {
        let mut blocks = EventBlocks {
            rest: &self.buf,
            scan_from: self.scan_from,
        };
        let events = blocks.by_ref().collect();
        let consumed = self.buf.len() - blocks.rest.len();
        // 最长的分隔符是 CRLF CRLF，跨块时最多只需回看三个字节。
        self.scan_from = blocks.rest.len().saturating_sub(3);
        self.buf.drain(..consumed);
        events
    }

    /// 结束流时收尾（缓冲中残余的最后一个块）。
    pub fn finish(&mut self) -> Vec<RawSseEvent> {
        self.scan_from = 0;
        let rest = std::mem::take(&mut self.buf);
        match parse_block(&rest) {
            Some(ev) => vec![ev],
            None => Vec::new(),
        }
    }
}

/// 从借用的字节切片逐个解析完整事件，保留末尾未完成的块。
struct EventBlocks<'a> {
    rest: &'a [u8],
    scan_from: usize,
}

pub(crate) fn complete_events(bytes: &[u8]) -> impl Iterator<Item = RawSseEvent> + '_ {
    EventBlocks {
        rest: bytes,
        scan_from: 0,
    }
}

impl Iterator for EventBlocks<'_> {
    type Item = RawSseEvent;

    fn next(&mut self) -> Option<Self::Item> {
        // 按出现顺序匹配两种分隔符，找到第一个就停止扫描。
        while self.scan_from < self.rest.len() {
            let i = self.scan_from;
            let len = match self.rest[i] {
                b'\n' if self.rest[i..].starts_with(b"\n\n") => 2,
                b'\r' if self.rest[i..].starts_with(b"\r\n\r\n") => 4,
                _ => {
                    self.scan_from += 1;
                    continue;
                }
            };
            let block = &self.rest[..i];
            self.rest = &self.rest[i + len..];
            self.scan_from = 0;
            if let Some(event) = parse_block(block) {
                return Some(event);
            }
        }
        None
    }
}

fn parse_block(block: &[u8]) -> Option<RawSseEvent> {
    let text = String::from_utf8_lossy(block);
    let mut event = None;
    let mut data_lines = Vec::new();
    for line in text.lines() {
        if let Some(v) = line.strip_prefix("event:") {
            event = Some(v.trim().to_string());
        } else if let Some(v) = line.strip_prefix("data:") {
            data_lines.push(v.strip_prefix(' ').unwrap_or(v));
        }
    }
    if data_lines.is_empty() {
        return None;
    }
    Some(RawSseEvent {
        event,
        data: Bytes::from(data_lines.join("\n")),
    })
}
