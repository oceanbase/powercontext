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

use pc_gateway_transport::{
    AdmittedSend, LiveOutput, ReqwestTransport, SendIndeterminateReason, SendOutcome, Transport,
    TransportObservation,
};
use serde_json::{json, Value};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::time::Duration;
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::TcpListener;
use tokio::sync::Semaphore;

#[tokio::test]
async fn codex_delivers_content_before_terminal_and_retains_replayable_output_once() {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let (release, hold) = tokio::sync::oneshot::channel::<()>();
    let delta = b"data: {\"type\":\"response.output_text.delta\",\"delta\":\"hello\"}\r\n\r\n";
    let response = json!({
        "status":"completed",
        "output":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"hello"}]}],
        "usage":{"input_tokens":100,"output_tokens":5,"input_tokens_details":{"cached_tokens":70}}
    });
    let terminal = format!(
        "data: {}\n\n",
        json!({"type":"response.completed","response":response})
    );
    let expected = [delta.as_slice(), terminal.as_bytes()].concat();
    let length = expected.len();
    let peer = tokio::spawn(async move {
        let (mut socket, _) = listener.accept().await.unwrap();
        let mut request = [0; 4096];
        assert!(socket.read(&mut request).await.unwrap() > 0);
        socket.write_all(format!("HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: {length}\r\n\r\n").as_bytes()).await.unwrap();
        socket.write_all(delta).await.unwrap();
        hold.await.unwrap();
        socket.write_all(terminal.as_bytes()).await.unwrap();
    });
    let (live, mut reply) = LiveOutput::channel();
    let reserved = Arc::new(AtomicBool::new(false));
    let reservation = reserved.clone();
    let live = live.with_before_terminal(move || reservation.store(true, Ordering::Release));
    let task = tokio::spawn(async move {
        let mut observation = TransportObservation::default();
        let result = ReqwestTransport::new(Duration::from_secs(5))
            .with_independent(true)
            .with_proxy(None)
            .with_subscription_responses_sse(true)
            .send_observed(
                AdmittedSend {
                    binding: String::new(),
                    payload: "{}".into(),
                    target_url: format!("http://{addr}/v1/responses"),
                    headers: vec![],
                    stream: true,
                    live: Some(live),
                },
                &mut observation,
            )
            .await;
        (result, observation)
    });
    let mut bytes = Vec::new();
    while bytes.len() < delta.len() {
        bytes.extend_from_slice(&reply.next().await.unwrap());
    }
    assert!(!reply.protocol_end());
    assert!(!reserved.load(Ordering::Acquire));
    release.send(()).unwrap();
    while let Some(chunk) = reply.next().await {
        if reply.protocol_end() {
            assert!(reserved.load(Ordering::Acquire));
        }
        bytes.extend_from_slice(&chunk);
    }
    assert!(reply.complete() && reply.protocol_end());
    assert_eq!(bytes, expected);
    let (SendOutcome::Delivered(raw), observation) = task.await.unwrap() else {
        panic!("missing projection")
    };
    assert_eq!(
        serde_json::from_slice::<Value>(&raw.body).unwrap(),
        response
    );
    assert_eq!(observation.stream_complete, Some(true));
    assert_eq!(observation.stream_ended, Some(true));
    assert_eq!(observation.stream_terminal, Some(true));
    assert_eq!(raw.usage.as_ref(), response.get("usage"));
    assert!(raw.upstream_payload.is_none());
    peer.await.unwrap();
}

#[tokio::test]
async fn giant_event_still_delivers_and_counts_usage_when_retention_is_unavailable() {
    let usage = json!({"prompt_tokens":313185,"completion_tokens":107,"prompt_tokens_details":{"cached_tokens":7936}});
    let data = json!({"choices":[{"index":0,"delta":{"content":"x".repeat(1_048_577)},"finish_reason":"stop"}],"usage":usage});
    let wire = format!("data: {data}\r\n\r\ndata: [DONE]\n\n");
    let budget = Arc::new(Semaphore::new(64));
    let (live, mut reply) = LiveOutput::channel();
    let send = independent_stream(
        ReqwestTransport::new(Duration::from_secs(5)).with_response_budget(budget.clone()),
        "chat/completions",
        &wire,
        Some(live),
        false,
    );
    let read = async {
        let mut body = Vec::new();
        while let Some(chunk) = reply.next().await {
            body.extend_from_slice(&chunk);
        }
        assert!(reply.complete());
        body
    };
    let ((SendOutcome::Delivered(raw), observation), body) = tokio::join!(send, read) else {
        panic!("missing final usage")
    };
    assert_eq!(body, wire.as_bytes());
    assert_eq!(raw.usage, Some(usage));
    assert_eq!(observation.stream_complete, Some(true));
    assert_eq!(observation.stream_ended, Some(true));
    assert_eq!(observation.stream_terminal, Some(true));
    assert_eq!(raw.body.as_ref(), b"{}");
    drop(raw);
    assert_eq!(budget.available_permits(), 64);
}

async fn independent_stream(
    transport: ReqwestTransport,
    path: &str,
    wire: &str,
    live: Option<LiveOutput>,
    interrupted: bool,
) -> (SendOutcome, TransportObservation) {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let peer = async {
        let (mut socket, _) = listener.accept().await.unwrap();
        let mut request = Vec::new();
        while !request.ends_with(b"{}") {
            assert!(socket.read_buf(&mut request).await.unwrap() > 0);
        }
        let head = format!(
            "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: {}\r\n\r\n",
            wire.len() + usize::from(interrupted)
        );
        socket.write_all(head.as_bytes()).await.unwrap();
        socket.write_all(wire.as_bytes()).await.unwrap();
    };
    let mut observation = TransportObservation::default();
    let transport = transport.with_proxy(None).with_independent(true);
    let send = transport.send_observed(
        AdmittedSend {
            binding: String::new(),
            payload: "{}".into(),
            target_url: format!("http://{addr}/v1/{path}"),
            headers: vec![],
            stream: true,
            live,
        },
        &mut observation,
    );
    let (outcome, ()) = tokio::join!(send, peer);
    (outcome, observation)
}

#[tokio::test]
async fn explicit_errors_finish_live_delivery_without_completing_the_model_step() {
    for (path, wire, ended) in [
        (
            "responses",
            "event: error\ndata: {\"type\":\"error\",\"code\":\"rate_limit_exceeded\"}\n\n",
            true,
        ),
        ("responses", "event: error\ndata: slow down\n\n", true),
        (
            "responses",
            "data: {\"type\":\"error\",\"message\":\"slow down\"}\r\n\r\n",
            true,
        ),
        (
            "chat/completions",
            "data: {\"error\":{\"message\":\"slow down\"}}\n\ndata: [DONE]\n\n",
            true,
        ),
        (
            "chat/completions",
            concat!(
                "data: {\"choices\":[{\"delta\":{\"content\":\"partial\"},\"finish_reason\":\"stop\"}]}\n\n",
                "data: {\"error\":{\"message\":\"late error\"}}\n\ndata: [DONE]\n\n",
            ),
            true,
        ),
        (
            "responses",
            "event: error\ndata: {\"type\":\"error\"}\n",
            false,
        ),
        (
            "chat/completions",
            "data: {\"choices\":[{\"delta\":{\"content\":\"unfinished\"}}]}\n\n",
            false,
        ),
    ] {
        for kib in [0, 16] {
            let (live, mut reply) = LiveOutput::channel();
            let (outcome, observation) = independent_stream(
                ReqwestTransport::default().with_response_budget(Arc::new(Semaphore::new(kib))),
                path,
                wire,
                Some(live),
                false,
            )
            .await;
            let mut bytes = Vec::new();
            while let Some(chunk) = reply.next().await {
                bytes.extend_from_slice(&chunk);
            }
            assert_eq!(bytes, wire.as_bytes());
            assert_eq!(reply.complete(), ended, "{path} {wire}");
            assert_eq!(reply.protocol_end(), ended);
            assert_eq!(observation.stream_complete, Some(false));
            assert_eq!(observation.stream_ended, Some(ended), "{path} {wire}");
            assert_eq!(observation.stream_terminal, None);
            let SendOutcome::Delivered(raw) = outcome else {
                panic!("missing streamed reply")
            };
            assert_eq!(raw.body.as_ref(), b"{}");
        }
    }
}

#[tokio::test]
async fn buffered_chat_rejects_a_partial_usage_frame_after_the_last_choice() {
    for ending in ["", "\r\n"] {
        let wire = format!(
            "data: {{\"choices\":[{{\"delta\":{{}},\"finish_reason\":\"stop\"}}]}}\r\n\r\n\
             data: {{\"choices\":[],\"usage\":{{\"prompt_tokens\":4}}}}{ending}"
        );
        let (outcome, observation) = independent_stream(
            ReqwestTransport::default(),
            "chat/completions",
            &wire,
            None,
            false,
        )
        .await;
        assert!(matches!(outcome, SendOutcome::Delivered(_)));
        assert_eq!(observation.stream_ended, Some(false));
        assert_eq!(observation.stream_complete, Some(false));
        assert!(observation.stream_usage.is_none());
        assert!(observation.stream_projection.is_none());
    }
}

#[tokio::test]
async fn buffered_chat_keeps_the_original_sse_and_projects_one_completion() {
    const WIRE: &str = concat!(
        "data: {\"choices\":[{\"delta\":{\"content\":\"hello\"}}]}\r\n\r\n",
        "data: {\"choices\":[{\"delta\":{},\"finish_reason\":\"stop\"}]}\r\n\r\n",
        "data: {\"choices\":[],\"usage\":{\"prompt_tokens\":100,\"completion_tokens\":2}}\r\n\r\n",
        "data: [DONE]\r\n\r\n",
    );
    for (copilot, kib) in [(false, 16), (true, 16), (false, 1)] {
        let budget = Arc::new(Semaphore::new(kib));
        let (outcome, observation) = independent_stream(
            ReqwestTransport::default()
                .with_copilot_chat(copilot)
                .with_response_budget(budget.clone()),
            "chat/completions",
            WIRE,
            None,
            false,
        )
        .await;
        let SendOutcome::Delivered(raw) = outcome else {
            panic!("missing buffered reply")
        };
        assert_eq!(raw.body.as_ref(), WIRE.as_bytes());
        assert_eq!(raw.content_type, "text/event-stream");
        assert_eq!(
            raw.usage,
            Some(json!({"prompt_tokens": 100, "completion_tokens": 2}))
        );
        assert_eq!(observation.stream_complete, Some(true));
        assert_eq!(observation.stream_ended, Some(true));
        assert_eq!(observation.stream_terminal, Some(true));
        assert_eq!(observation.stream_usage, raw.usage);
        if kib == 1 {
            assert!(observation.stream_projection.is_none());
        } else {
            let completion: Value =
                serde_json::from_slice(observation.stream_projection.as_ref().unwrap()).unwrap();
            assert_eq!(completion["choices"][0]["message"]["content"], "hello");
            assert_eq!(completion["choices"][0]["finish_reason"], "stop");
            assert_eq!(completion.get("usage"), raw.usage.as_ref());
        }
        drop((raw, observation));
        assert_eq!(budget.available_permits(), kib);
    }
}

#[tokio::test]
async fn interrupted_buffered_chat_preserves_only_the_last_complete_usage_event() {
    let wire = concat!(
        "\u{feff}data: {\"choices\":[],\"usage\":{\"prompt_tokens\":10}}\n\n",
        "data: {\"choices\":[{\"delta\":{\"content\":\"answer\"},\"finish_reason\":\"stop\"}]}\n\n",
        "data: {\"choices\":[],\"usage\":{\"prompt_tokens\":17,\r\n",
        "data: \"completion_tokens\":5,\"prompt_tokens_details\":{\"cached_tokens\":8}}}\r\n\r\n",
        "data: {\"usage\":{\"prompt_tokens\":99}}\n"
    );
    let (outcome, observation) = independent_stream(
        ReqwestTransport::default(),
        "chat/completions",
        wire,
        None,
        true,
    )
    .await;
    assert!(matches!(
        outcome,
        SendOutcome::IncompleteResponse {
            reason: SendIndeterminateReason::LostAfterHandoff,
            status: 200,
            ..
        }
    ));
    assert_eq!(
        observation.stream_usage,
        Some(json!({
            "prompt_tokens":17,"completion_tokens":5,"prompt_tokens_details":{"cached_tokens":8}
        }))
    );
    assert_eq!(observation.stream_complete, Some(false));
    assert_eq!(observation.stream_ended, Some(false));
    assert!(observation.stream_terminal.is_none());
    assert!(observation.stream_projection.is_none());
}

#[tokio::test]
async fn buffered_chat_counts_complete_usage_in_the_chunk_that_exceeds_either_limit() {
    let early = json!({"prompt_tokens":10,"completion_tokens":1});
    let latest = json!({"prompt_tokens":17,"completion_tokens":5});
    let events = format!(
        "data: {{\"choices\":[],\"usage\":{early}}}\n\ndata: {{\"choices\":[],\"usage\":{latest}}}\n\n"
    );
    // Both events fit in one KiB of charged memory. A third event lies beyond it.
    let wire = format!(
        "{events}: {}\n\ndata: {{\"usage\":{{\"prompt_tokens\":99}}}}\n\ndata: [DONE]\n\n",
        "x".repeat(256)
    );
    for (kib, limit, expected) in [
        (2, events.len(), Some(&latest)),
        (2, events.len() - 1, Some(&early)),
        (1, usize::MAX, Some(&latest)),
        (0, usize::MAX, None),
    ] {
        let budget = Arc::new(Semaphore::new(kib));
        let (outcome, observation) = independent_stream(
            ReqwestTransport::default()
                .with_buffer_limit(limit)
                .with_response_budget(budget.clone()),
            "chat/completions",
            &wire,
            None,
            false,
        )
        .await;
        assert!(matches!(
            outcome,
            SendOutcome::IncompleteResponse {
                reason: SendIndeterminateReason::BufferLimitExceeded,
                ..
            }
        ));
        assert_eq!(observation.stream_usage.as_ref(), expected);
        assert_eq!(observation.stream_complete, Some(false));
        assert_eq!(observation.stream_ended, Some(false));
        assert!(observation.stream_projection.is_none());
        assert!(observation.stream_terminal.is_none());
        assert_eq!(budget.available_permits(), kib);
    }
}

#[tokio::test]
async fn buffered_chat_keeps_reported_usage_on_cancellation_and_budget_exhaustion() {
    for cancel in [true, false] {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let budget = Arc::new(Semaphore::new(1));
        let transport = ReqwestTransport::default()
            .with_proxy(None)
            .with_independent(true)
            .with_response_budget(budget.clone());
        let mut observation = TransportObservation::default();
        let send = transport.send_observed(
            AdmittedSend {
                binding: String::new(),
                payload: "{}".into(),
                target_url: format!("http://{addr}/v1/chat/completions"),
                headers: vec![],
                stream: true,
                live: None,
            },
            &mut observation,
        );
        let usage = json!({"prompt_tokens":17,"completion_tokens":5});
        let prefix = format!("data: {{\"choices\":[],\"usage\":{usage}}}\n\n");
        let tail = format!(": {}\n\ndata: [DONE]\n\n", "x".repeat(2048));
        let peer = async {
            let (mut socket, _) = listener.accept().await.unwrap();
            let mut request = Vec::new();
            while !request.ends_with(b"{}") {
                assert!(socket.read_buf(&mut request).await.unwrap() > 0);
            }
            let length = prefix.len() + tail.len();
            let wire = format!(
                "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: {length}\r\n\r\n{prefix}"
            );
            socket.write_all(wire.as_bytes()).await.unwrap();
            // Wait until the transport has actually buffered the first event.
            while budget.available_permits() != 0 {
                tokio::task::yield_now().await;
            }
            socket
        };
        let outcome = tokio::time::timeout(Duration::from_secs(5), async {
            tokio::pin!(send);
            let mut socket = tokio::select! {
                socket = peer => socket,
                _ = &mut send => panic!("response ended before the peer sent the tail"),
            };
            if cancel {
                return None;
            }
            socket.write_all(tail.as_bytes()).await.unwrap();
            Some(send.await)
        })
        .await
        .unwrap();
        if !cancel {
            assert!(matches!(
                outcome,
                Some(SendOutcome::IncompleteResponse {
                    reason: SendIndeterminateReason::BufferLimitExceeded,
                    ..
                })
            ));
        }
        assert_eq!(observation.stream_usage, Some(usage));
        assert_eq!(observation.stream_complete, Some(false));
        assert_eq!(observation.stream_ended, Some(false));
        assert!(observation.stream_projection.is_none());
        assert!(observation.stream_terminal.is_none());
        assert_eq!(budget.available_permits(), 1);
    }
}
