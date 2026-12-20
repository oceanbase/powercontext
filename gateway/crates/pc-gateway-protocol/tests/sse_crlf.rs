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

//! P2 review：CRLF 分隔的 SSE 事件不得被拆成多个碎片。

use pc_gateway_protocol::{buffered_subscription_response, SseFramer};

#[test]
fn crlf_events_not_split_into_fragments() {
    let mut framer = SseFramer::default();
    // 一个命名事件，CRLF 行终止，以 \r\n\r\n 结束
    framer.push(b"event: delta\r\ndata: first\r\ndata: second\r\n\r\n");
    let events = framer.take_events();
    assert_eq!(
        events.len(),
        1,
        "CRLF 事件应保持为一个事件，实际被拆成 {} 个",
        events.len()
    );
    assert_eq!(events[0].event.as_deref(), Some("delta"));
    assert_eq!(
        events[0].data.as_ref(),
        &bytes::Bytes::from_static(b"first\nsecond")
    );
}

#[test]
fn lf_events_still_work() {
    let mut framer = SseFramer::default();
    framer.push(b"event: delta\ndata: first\ndata: second\n\n");
    let events = framer.take_events();
    assert_eq!(events.len(), 1);
    assert_eq!(events[0].event.as_deref(), Some("delta"));
    assert_eq!(
        events[0].data.as_ref(),
        &bytes::Bytes::from_static(b"first\nsecond")
    );
}

#[test]
fn mixed_crlf_events() {
    let mut framer = SseFramer::default();
    framer.push(b"event: a\r\ndata: one\r\n\r\nevent: b\r\ndata: two\r\n\r\n");
    let events = framer.take_events();
    assert_eq!(events.len(), 2, "两个 CRLF 事件");
    assert_eq!(events[0].event.as_deref(), Some("a"));
    assert_eq!(events[1].event.as_deref(), Some("b"));
}

#[test]
fn mixed_lf_then_crlf_events_not_merged() {
    // P2 review：一个 LF 事件 + 一个 CRLF 事件不得合并为一个。
    // 修复前：搜索先找 CRLF 再找 LF → LF 分隔符被跳过 → 两个事件合并。
    let mut framer = SseFramer::default();
    framer.push(b"event: a\ndata: one\n\nevent: b\r\ndata: two\r\n\r\n");
    let events = framer.take_events();
    assert_eq!(
        events.len(),
        2,
        "混合行尾应得到两个事件，实际: {} 个",
        events.len()
    );
    assert_eq!(events[0].event.as_deref(), Some("a"));
    assert_eq!(events[0].data.as_ref(), &bytes::Bytes::from_static(b"one"));
    assert_eq!(events[1].event.as_deref(), Some("b"));
    assert_eq!(events[1].data.as_ref(), &bytes::Bytes::from_static(b"two"));
}

#[test]
fn split_delimiters_preserve_partial_events_and_skip_comments() {
    let wire =
        b": ping\n\nevent: a\r\ndata: one\r\ndata: two\r\n\r\ndata: three\n\ndata: unfinished";
    for size in 1..=wire.len() {
        let mut framer = SseFramer::default();
        let mut events = Vec::new();
        for chunk in wire.chunks(size) {
            framer.push(chunk);
            events.extend(framer.take_events());
            assert!(framer.take_events().is_empty());
        }
        assert_eq!(events.len(), 2);
        assert_eq!(events[0].event.as_deref(), Some("a"));
        assert_eq!(events[0].data, "one\ntwo");
        assert_eq!(events[1].data, "three");
        let tail = framer.finish();
        assert_eq!(tail.len(), 1);
        assert_eq!(tail[0].data, "unfinished");
        framer.push(b"data: x\n\n");
        assert_eq!(framer.take_events()[0].data, "x");
    }
}

#[test]
fn buffered_responses_reconstruct_text_in_wire_order_across_mixed_delimiters() {
    let wire = concat!(
        "\u{feff}: keep-alive\r\n\r\n",
        "data: {\"type\":\"response.output_text.delta\",\r\n",
        "data: \"delta\":\"one \"}\r\n\r\n",
        ": ping\n\n",
        "data: {\"type\":\"response.output_text.delta\",\"delta\":\"two\"}\n\n",
        "data: {\"type\":\"response.completed\",\"response\":{\"output\":[]}}\r\n\r\n",
        "data: [DONE]\n\n",
    );
    let body = buffered_subscription_response(wire.as_bytes()).unwrap();
    let response: serde_json::Value = serde_json::from_slice(&body).unwrap();
    assert_eq!(response["output"][0]["content"][0]["text"], "one two");
}
