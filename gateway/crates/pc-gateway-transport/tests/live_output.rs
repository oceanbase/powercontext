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

//! A send that carries a live output hands over a streamed reply while buffering it as usual.

use pc_gateway_transport::{
    AdmittedSend, LiveOutput, LiveResponse, ReqwestTransport, SendIndeterminateReason, SendOutcome,
    Transport,
};
use std::time::Duration;
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::TcpListener;

const REPLY: &str =
    "data: {\"choices\":[{\"index\":0,\"delta\":{\"content\":\"one\"}}]}\n\ndata: [DONE]\n\n";

/// Send to a provider that answers with `status`, `content_type` and `body`, under a buffer limit.
async fn send(
    status: u16,
    content_type: &'static str,
    body: &'static str,
    limit: usize,
) -> (SendOutcome, LiveResponse) {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    tokio::spawn(async move {
        let (mut socket, _) = listener.accept().await.unwrap();
        let mut buffer = [0; 4096];
        assert!(socket.read(&mut buffer).await.unwrap() > 0);
        let head = format!(
            "HTTP/1.1 {status} OK\r\nContent-Type: {content_type}\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
            body.len()
        );
        socket.write_all(head.as_bytes()).await.unwrap();
        for part in body.as_bytes().chunks(24) {
            socket.write_all(part).await.unwrap();
            tokio::time::sleep(Duration::from_millis(5)).await;
        }
    });
    let (live, reply) = LiveOutput::channel();
    let outcome = ReqwestTransport::new(Duration::from_secs(5))
        .with_buffer_limit(limit)
        .send(AdmittedSend {
            binding: "test".into(),
            payload: bytes::Bytes::from_static(b"{}"),
            target_url: format!("http://{addr}/v1/chat/completions"),
            headers: vec![],
            stream: true,
            live: Some(live),
        })
        .await;
    (outcome, reply)
}

async fn forwarded(mut reply: LiveResponse) -> String {
    let mut text = String::new();
    while let Some(chunk) = reply.next().await {
        text.push_str(std::str::from_utf8(&chunk).unwrap());
    }
    text
}

#[tokio::test]
async fn a_streamed_reply_is_handed_over_and_still_returned_whole() {
    let (outcome, reply) = send(200, "text/event-stream; charset=utf-8", REPLY, 4096).await;
    let SendOutcome::Delivered(raw) = outcome else {
        panic!("reply not delivered: {outcome:?}")
    };
    assert_eq!(raw.body.as_ref(), REPLY.as_bytes());
    assert_eq!(
        reply.content_type(),
        Some("text/event-stream; charset=utf-8")
    );
    assert!(reply.complete());
    assert_eq!(forwarded(reply).await, REPLY);
}

#[tokio::test]
async fn a_reply_over_the_buffer_limit_is_handed_over_to_its_end_and_reported_over_limit() {
    let (outcome, reply) = send(200, "text/event-stream", REPLY, 32).await;
    assert!(
        matches!(
            outcome,
            SendOutcome::IncompleteResponse {
                reason: SendIndeterminateReason::BufferLimitExceeded,
                status: 200,
                ..
            }
        ),
        "{outcome:?}"
    );
    assert!(reply.complete());
    assert_eq!(forwarded(reply).await, REPLY);
}

#[tokio::test]
async fn errors_and_replies_that_are_not_event_streams_are_only_returned_whole() {
    for (status, content_type) in [
        (200, "application/json"),
        (429, "text/event-stream"),
        (201, "text/event-stream"),
    ] {
        let (outcome, reply) = send(status, content_type, REPLY, 4096).await;
        let SendOutcome::Delivered(raw) = outcome else {
            panic!("reply not delivered: {outcome:?}")
        };
        assert_eq!((raw.status, raw.body.as_ref()), (status, REPLY.as_bytes()));
        assert!(!reply.complete());
        assert_eq!(forwarded(reply).await, "");
    }
}
