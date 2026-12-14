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
    AdmittedSend, LiveOutput, ReqwestTransport, SendOutcome, Transport, TransportObservation,
};
use serde_json::{json, Value};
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
    release.send(()).unwrap();
    while let Some(chunk) = reply.next().await {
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
    assert_eq!(observation.stream_terminal, Some(true));
    assert_eq!(raw.usage.as_ref(), response.get("usage"));
    assert!(raw.upstream_payload.is_none());
    peer.await.unwrap();
}

#[tokio::test]
async fn giant_event_still_delivers_and_counts_usage_when_retention_is_unavailable() {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let usage = json!({"prompt_tokens":313185,"completion_tokens":107,"prompt_tokens_details":{"cached_tokens":7936}});
    let data = json!({"choices":[{"index":0,"delta":{"content":"x".repeat(1_048_577)},"finish_reason":"stop"}],"usage":usage});
    let bytes = format!("data: {data}\r\n\r\ndata: [DONE]\n\n").into_bytes();
    let len = bytes.len();
    let peer = tokio::spawn(async move {
        let (mut socket, _) = listener.accept().await.unwrap();
        let mut request = [0; 4096];
        assert!(socket.read(&mut request).await.unwrap() > 0);
        socket.write_all(format!("HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: {len}\r\n\r\n").as_bytes()).await.unwrap();
        socket.write_all(&bytes).await.unwrap();
        bytes
    });
    let budget = Arc::new(Semaphore::new(64));
    let transport = ReqwestTransport::new(Duration::from_secs(5))
        .with_proxy(None)
        .with_independent(true)
        .with_response_budget(budget.clone());
    let (live, mut reply) = LiveOutput::channel();
    let mut observation = TransportObservation::default();
    let send = transport.send_observed(
        AdmittedSend {
            binding: String::new(),
            payload: "{}".into(),
            target_url: format!("http://{addr}/v1/chat/completions"),
            headers: vec![],
            stream: true,
            live: Some(live),
        },
        &mut observation,
    );
    let read = async {
        let mut body = Vec::new();
        while let Some(chunk) = reply.next().await {
            body.extend_from_slice(&chunk);
        }
        assert!(reply.complete());
        body
    };
    let (SendOutcome::Delivered(raw), body) = tokio::join!(send, read) else {
        panic!("missing final usage")
    };
    assert_eq!(body, peer.await.unwrap());
    assert_eq!(raw.usage, Some(usage));
    assert_eq!(observation.stream_complete, Some(true));
    assert_eq!(observation.stream_terminal, Some(true));
    assert_eq!(raw.body.as_ref(), b"{}");
    drop(raw);
    assert_eq!(budget.available_permits(), 64);
}
