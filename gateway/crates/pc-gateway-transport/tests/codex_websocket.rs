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

// Adapted for independent Gateway routes from experimental commit b81c01f4f.

use futures_util::{SinkExt, StreamExt};
use pc_gateway_transport::{
    AdmittedSend, Continuation, ReqwestTransport, SendOutcome, Transport, TransportObservation,
};
use serde_json::{json, Value};
use std::time::Duration;
use tokio::{
    io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader},
    net::{TcpListener, TcpStream},
};
use tokio_tungstenite::{accept_async, tungstenite::Message, WebSocketStream};

fn transport() -> ReqwestTransport {
    ReqwestTransport::new(Duration::from_secs(3))
        .with_proxy(None)
        .with_subscription_responses_sse(true)
        .with_independent(true)
        .with_codex_websocket(true)
}

fn request(listener: &TcpListener, turn: &str) -> AdmittedSend {
    AdmittedSend {
        binding: "admitted".into(),
        payload: json!({"model":"m","store":false,"stream":true,"input":[
            {"role":"user","content":"hello"}
        ]})
        .to_string()
        .into(),
        target_url: format!(
            "http://{}/backend-api/codex/responses",
            listener.local_addr().unwrap()
        ),
        headers: vec![
            ("authorization".into(), "Bearer fake".into()),
            ("chatgpt-account-id".into(), "test-account".into()),
            ("session-id".into(), "session".into()),
            ("thread-id".into(), "thread".into()),
            (
                "x-codex-turn-metadata".into(),
                json!({"turn_id":turn}).to_string(),
            ),
        ],
        stream: true,
        live: None,
    }
}

fn continuation(listener: &TcpListener, turn: &str) -> AdmittedSend {
    let mut second = request(listener, turn);
    let mut body: Value = serde_json::from_slice(&second.payload).unwrap();
    let completed: Value = serde_json::from_str(END).unwrap();
    body["input"].as_array_mut().unwrap().extend([
        completed["response"]["output"][0].clone(),
        json!({"role":"user","content":"again"}),
    ]);
    second.payload = body.to_string().into();
    second
}

async fn send(client: &ReqwestTransport, req: AdmittedSend, scope: &str) -> SendOutcome {
    observed(client, req, scope, &mut TransportObservation::default()).await
}

async fn observed(
    client: &ReqwestTransport,
    req: AdmittedSend,
    scope: &str,
    observation: &mut TransportObservation,
) -> SendOutcome {
    observation.continuation = Some(Continuation {
        scope_id: scope.into(),
        conversation_id: None,
    });
    client.send_observed(req, observation).await
}

async fn read_headers(listener: &TcpListener) -> (String, BufReader<TcpStream>) {
    let (peer, _) = listener.accept().await.unwrap();
    let mut peer = BufReader::new(peer);
    let mut h = String::new();
    while !h.ends_with("\r\n\r\n") {
        assert!(peer.read_line(&mut h).await.unwrap() > 0);
    }
    (h, peer)
}

const END: &str = r#"{"type":"response.completed","response":{"id":"resp_1","status":"completed","output":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"answer"}]}],"usage":{"input_tokens":28,"output_tokens":3,"input_tokens_details":{"cached_tokens":12}}}}"#;

#[tokio::test]
async fn broken_upgrade_recovers_before_the_only_create() {
    for stall in [true, false] {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let client = ReqwestTransport::default()
            .with_proxy(None)
            .with_subscription_responses_sse(true)
            .with_independent(true)
            .with_codex_websocket(true);
        let provider = async {
            let (head, mut peer) = read_headers(&listener).await;
            assert!(head.starts_with("GET "));
            assert!(!head.to_ascii_lowercase().contains("content-length:"));
            if stall {
                tokio::time::pause();
                tokio::time::advance(Duration::from_secs(16)).await;
                tokio::time::resume();
                assert_eq!(peer.read(&mut [0u8; 1]).await.unwrap(), 0);
            }
            drop(peer);
            // A transport break before the upgrade response must not force a
            // full POST on the new connection. Only a valid upgrade gets input.
            let (peer, _) = listener.accept().await.unwrap();
            let mut ws = accept_async(peer).await.unwrap();
            let frame = ws.next().await.unwrap().unwrap();
            let body: Value = serde_json::from_slice(&frame.into_data()).unwrap();
            assert_eq!(body["type"], "response.create");
            assert_eq!(body["input"][0]["content"], "hello");
            ws.send(Message::text(END)).await.unwrap();
        };
        let mut record = TransportObservation::default();
        let (_, result) = tokio::time::timeout(Duration::from_secs(40), async {
            tokio::join!(
                provider,
                observed(&client, request(&listener, "one"), "scope", &mut record)
            )
        })
        .await
        .unwrap();
        assert!(matches!(result, SendOutcome::Delivered(_)));
        let trace = serde_json::to_value(record.transport()).unwrap();
        assert_eq!(trace["upgrade_attempts"], 2);
        assert_eq!(trace["protocol"], "websocket");
        assert!(trace.get("fallback").is_none());
    }
}

#[tokio::test]
async fn repeated_upgrade_transport_failure_uses_one_http_post() {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let client = transport();
    let provider = async {
        for _ in 0..2 {
            let (head, peer) = read_headers(&listener).await;
            assert!(head.starts_with("GET "));
            drop(peer);
        }
        let (head, mut peer) = read_headers(&listener).await;
        assert!(head.starts_with("POST "));
        let expected = request(&listener, "one").payload;
        let mut body = vec![0; expected.len()];
        peer.read_exact(&mut body).await.unwrap();
        assert_eq!(body, expected);
        // Losing the POST after the upload must never start a new handshake.
        drop(peer);
    };
    let mut record = TransportObservation::default();
    let (_, result) = tokio::time::timeout(Duration::from_secs(5), async {
        tokio::join!(
            provider,
            observed(&client, request(&listener, "one"), "scope", &mut record)
        )
    })
    .await
    .unwrap();
    assert!(matches!(result, SendOutcome::Indeterminate(_)));
    let trace = serde_json::to_value(record.transport()).unwrap();
    assert_eq!(trace["protocol"], "http");
    assert_eq!(trace["stage"], "awaiting_headers");
    assert_eq!(trace["failure"], "http_request");
    assert_eq!(trace["fallback"], "upgrade_no_headers");
    assert_eq!(trace["upgrade_attempts"], 2);
    assert!(trace.get("write_completed_ms").is_none());
    assert!(trace.get("reused").is_none());
    assert!(
        tokio::time::timeout(Duration::from_millis(40), listener.accept())
            .await
            .is_err()
    );
}

#[tokio::test]
async fn upgrade_refusal_uses_full_http_and_routes_only_the_same_task() {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let client = transport();
    let provider = async {
        let (head, mut peer) = read_headers(&listener).await;
        assert!(head.starts_with("GET /backend-api/codex/responses HTTP/1.1"));
        assert!(head.contains("responses_websockets=2026-02-06"));
        peer.write_all(b"HTTP/1.1 426 Upgrade Required\r\nContent-Length: 0\r\n\r\n")
            .await
            .unwrap();
        drop(peer);
        for (i, expected) in [false, true, false, false].iter().enumerate() {
            let (head, mut peer) = read_headers(&listener).await;
            assert!(head.starts_with("POST "));
            assert_eq!(head.contains("x-codex-turn-state: sticky"), *expected);
            let mut body = vec![0; request(&listener, "ignored").payload.len()];
            peer.read_exact(&mut body).await.unwrap();
            assert_eq!(body, request(&listener, "ignored").payload);
            let state = if i == 0 {
                "X-Codex-Turn-State: sticky\r\n"
            } else {
                ""
            };
            let data = format!("data: {END}\n\n");
            peer.write_all(format!("HTTP/1.1 200 OK\r\n{state}Content-Type: text/event-stream\r\nContent-Length: {}\r\n\r\n{data}",data.len()).as_bytes()).await.unwrap();
        }
    };
    let calls = async {
        for (turn, scope) in [("t", "a"), ("t", "a"), ("new", "a"), ("t", "b")] {
            assert!(matches!(
                send(&client, request(&listener, turn), scope).await,
                SendOutcome::Delivered(_)
            ));
        }
    };
    tokio::join!(provider, calls);
}

#[tokio::test]
async fn after_create_disconnect_never_resends_and_error_status_is_preserved() {
    for error in [false, true] {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let client = transport();
        let provider = async {
            let (socket, _) = listener.accept().await.unwrap();
            let mut ws = accept_async(socket).await.unwrap();
            let msg = ws.next().await.unwrap().unwrap();
            assert_eq!(
                serde_json::from_slice::<Value>(&msg.into_data()).unwrap()["type"],
                "response.create"
            );
            if error {
                ws.send(Message::text(r#"{"type":"error","status":429,"headers":{"x-codex-turn-state":"private"},"error":{"code":"rate_limit_exceeded","headers":{"X-Codex-Turn-State":"secret"}}}"#)).await.unwrap();
            }
        };
        let mut record = TransportObservation::default();
        let (_, result) = tokio::join!(
            provider,
            observed(&client, request(&listener, "one"), "scope", &mut record)
        );
        let trace = serde_json::to_value(record.transport()).unwrap();
        assert!(trace["write_completed_ms"].is_u64());
        assert!(record.http_status.is_none());
        if error {
            assert!(trace["first_event_ms"].is_u64());
            assert!(trace.get("failure").is_none());
            let SendOutcome::Delivered(resp) = result else {
                panic!("missing upstream error")
            };
            assert_eq!(resp.status, 429);
            assert_eq!(
                serde_json::from_slice::<Value>(&resp.body).unwrap(),
                json!({"error":{"code":"rate_limit_exceeded"}})
            );
        } else {
            assert_eq!(trace["stage"], "awaiting_first_event");
            assert!(matches!(
                trace["failure"].as_str(),
                Some("unexpected_eof" | "read_io")
            ));
            assert!(matches!(
                result,
                SendOutcome::Indeterminate(_) | SendOutcome::IncompleteResponse { .. }
            ));
        }
        assert!(
            tokio::time::timeout(Duration::from_millis(40), listener.accept())
                .await
                .is_err()
        );
    }
}

#[tokio::test]
async fn event_routing_and_connection_are_isolated_and_closed_sockets_never_supply_an_id() {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let client = transport();
    let second = continuation(&listener, "one");
    let (ready, mut proceed) = tokio::sync::mpsc::channel(1);
    let provider = async {
        let (tcp, _) = listener.accept().await.unwrap();
        let mut ws = accept_async(tcp).await.unwrap();
        ws.next().await.unwrap().unwrap();
        ws.send(Message::text(r#"{"type":"response.metadata","headers":{"X-Codex-Turn-State":["sticky"],"other":"private"}}"#)).await.unwrap();
        ws.send(Message::text(END)).await.unwrap();
        // Providers sometimes report limits or timing just after the terminal.
        ws.send(Message::text(r#"{"type":"codex.rate_limits"}"#))
            .await
            .unwrap();
        ws.send(Message::Ping(bytes::Bytes::from_static(b"ping")))
            .await
            .unwrap();
        loop {
            let msg = ws.next().await.unwrap().unwrap();
            if msg.is_pong() {
                ready.send(()).await.unwrap();
                continue;
            }
            let frame: Value = serde_json::from_slice(&msg.into_data()).unwrap();
            assert_eq!(frame["client_metadata"]["x-codex-turn-state"], "sticky");
            assert_eq!(frame["previous_response_id"], "resp_1");
            assert_eq!(frame["input"].as_array().unwrap().len(), 1);
            break;
        }
        ws.send(Message::text(END)).await.unwrap();
        ws.close(None).await.unwrap();
        let _ = ws.next().await;
        ready.send(()).await.unwrap();
        for n in 0..4 {
            let (tcp, _) = listener.accept().await.unwrap();
            let mut clean = accept_async(tcp).await.unwrap();
            let frame: Value =
                serde_json::from_slice(&clean.next().await.unwrap().unwrap().into_data()).unwrap();
            assert_eq!(frame["input"].as_array().unwrap().len(), 3);
            assert!(frame.get("previous_response_id").is_none());
            assert_eq!(
                frame["client_metadata"]["x-codex-turn-state"].as_str(),
                (n == 0).then_some("sticky")
            );
            clean.send(Message::text(END)).await.unwrap();
            // Keep the prior socket alive during the next request.
            ws = clean;
        }
        drop(ws);
    };
    let calls = async {
        for n in 0..6 {
            let mut req = if n == 0 {
                request(&listener, "one")
            } else {
                second.clone()
            };
            let scope = if n == 3 { "other" } else { "scope" };
            if n == 4 {
                req.headers[1].1 = "other-account".into();
            }
            if n == 5 {
                req.headers[0].1 = "Bearer rotated".into();
            }
            let response = send(&client, req, scope).await;
            assert!(matches!(response, SendOutcome::Delivered(_)));
            if n <= 1 {
                proceed.recv().await.unwrap();
            }
        }
    };
    tokio::time::timeout(Duration::from_secs(6), async {
        tokio::join!(provider, calls)
    })
    .await
    .unwrap();
}

#[tokio::test]
async fn explicit_opt_out_or_missing_delegation_keeps_the_http_request() {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    for (enabled, delegated) in [(false, true), (true, false)] {
        let client = transport().with_codex_websocket(enabled);
        let provider = async {
            let (head, mut peer) = read_headers(&listener).await;
            assert!(head.starts_with("POST "));
            let mut body = vec![0; request(&listener, "t").payload.len()];
            peer.read_exact(&mut body).await.unwrap();
            assert_eq!(body, request(&listener, "t").payload);
            let data = format!("data: {END}\n\n");
            let header = format!(
                "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: {}\r\n\r\n",
                data.len()
            );
            peer.write_all(header.as_bytes()).await.unwrap();
            peer.write_all(data.as_bytes()).await.unwrap();
        };
        let mut observation = TransportObservation {
            continuation: delegated.then(|| Continuation {
                scope_id: "scope".into(),
                conversation_id: None,
            }),
            ..Default::default()
        };
        let sending = client.send_observed(request(&listener, "t"), &mut observation);
        let (_, response) = tokio::join!(provider, sending);
        assert!(matches!(response, SendOutcome::Delivered(_)));
        assert_eq!(observation.http_status, Some(200));
    }
}

#[tokio::test]
async fn ws_sse_delivers_content_before_completion_and_accounts_once() {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let client = transport();
    let (live, mut reader) = pc_gateway_transport::LiveOutput::channel();
    let mut req = request(&listener, "task");
    req.live = Some(live);
    let (observed, released) = tokio::sync::oneshot::channel();
    let provider = async {
        let (socket, _) = listener.accept().await.unwrap();
        let mut ws = accept_async(socket).await.unwrap();
        ws.next().await.unwrap().unwrap();
        ws.send(Message::text(
            r#"{"type":"response.output_text.delta","delta":"answer"}"#,
        ))
        .await
        .unwrap();
        released.await.unwrap();
        ws.send(Message::text(END)).await.unwrap();
    };
    let downstream = async {
        let first = reader.next().await.unwrap();
        assert!(!reader.protocol_end());
        assert!(String::from_utf8_lossy(&first).contains("answer"));
        assert!(!reader.complete());
        observed.send(()).unwrap();
        let terminal = reader.next().await.unwrap();
        assert!(reader.protocol_end());
        assert!(String::from_utf8_lossy(&terminal).contains("response.completed"));
        assert!(reader.next().await.is_none());
        assert!(reader.complete());
    };
    let (_, _, result) = tokio::join!(provider, downstream, send(&client, req, "scope"));
    let SendOutcome::Delivered(resp) = result else {
        panic!("lost terminal response")
    };
    let expected: Value = serde_json::from_str(END).unwrap();
    assert_eq!(resp.usage.as_ref(), expected["response"].get("usage"));
}

// Advance only while the peer is known to be waiting. Keep real time enabled
// for loopback I/O so Tokio cannot auto-advance past an unread network packet.
async fn quiet_period() {
    tokio::time::pause();
    tokio::time::advance(Duration::from_secs(35)).await;
    tokio::time::resume();
}

async fn parked_peer(
    listener: &TcpListener,
    client: &ReqwestTransport,
) -> WebSocketStream<TcpStream> {
    let provider = async {
        let (tcp, _) = listener.accept().await.unwrap();
        let mut ws = accept_async(tcp).await.unwrap();
        assert!(ws.next().await.unwrap().unwrap().is_text());
        ws.send(Message::text(
            r#"{"type":"response.metadata","headers":{"x-codex-turn-state":"sticky"}}"#,
        ))
        .await
        .unwrap();
        ws.send(Message::text(END)).await.unwrap();
        ws
    };
    let (ws, result) = tokio::join!(provider, send(client, request(listener, "t"), "scope"));
    assert!(matches!(result, SendOutcome::Delivered(_)));
    tokio::task::yield_now().await;
    ws
}

async fn idle_ping(ws: &mut WebSocketStream<TcpStream>) {
    quiet_period().await;
    let frame = tokio::time::timeout(Duration::from_secs(2), ws.next())
        .await
        .expect("no heartbeat on parked connection")
        .unwrap()
        .unwrap();
    assert!(frame.is_ping());
}

#[tokio::test]
async fn unanswered_idle_ping_forces_a_fresh_socket_with_full_input_and_same_route() {
    for expired in [false, true] {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let client = transport();
        let mut ws = parked_peer(&listener, &client).await;
        idle_ping(&mut ws).await;
        // Drop tungstenite's queued automatic Pong, but keep reading the TCP
        // stream. Exercise both checkout during the wait and after expiry.
        let mut old = ws.into_inner();
        if expired {
            quiet_period().await;
        }
        let next = continuation(&listener, "t");
        let expected: Value = serde_json::from_slice(&next.payload).unwrap();
        let provider = async {
            assert_eq!(
                old.read(&mut [0]).await.unwrap(),
                0,
                "stale socket received data"
            );
            let (tcp, _) = listener.accept().await.unwrap();
            let mut fresh = accept_async(tcp).await.unwrap();
            let frame = fresh.next().await.unwrap().unwrap();
            let create: Value = serde_json::from_slice(&frame.into_data()).unwrap();
            assert_eq!(create["type"], "response.create");
            assert_eq!(create["client_metadata"]["x-codex-turn-state"], "sticky");
            assert!(create.get("previous_response_id").is_none());
            assert_eq!(create["input"], expected["input"]);
            fresh.send(Message::text(END)).await.unwrap();
        };
        let (_, result) = tokio::time::timeout(Duration::from_secs(5), async {
            tokio::join!(provider, send(&client, next, "scope"))
        })
        .await
        .unwrap();
        assert!(matches!(result, SendOutcome::Delivered(_)));
    }
}

#[tokio::test]
async fn answered_idle_pings_preserve_incremental_continuation() {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let client = transport();
    let mut ws = parked_peer(&listener, &client).await;
    for _ in 0..4 {
        idle_ping(&mut ws).await;
        ws.flush().await.unwrap();
        // A reply to the peer's probe proves the idle reader processed the
        // preceding Pong before the next clock jump or checkout.
        ws.send(Message::Ping(bytes::Bytes::from_static(b"probe")))
            .await
            .unwrap();
        assert!(tokio::time::timeout(Duration::from_secs(2), ws.next())
            .await
            .unwrap()
            .unwrap()
            .unwrap()
            .is_pong());
    }
    let provider = async {
        let frame = ws.next().await.unwrap().unwrap();
        let create: Value = serde_json::from_slice(&frame.into_data()).unwrap();
        assert_eq!(create["previous_response_id"], "resp_1");
        assert_eq!(create["input"], json!([{"role":"user","content":"again"}]));
        ws.send(Message::text(END)).await.unwrap();
    };
    let (_, result) = tokio::time::timeout(Duration::from_secs(5), async {
        tokio::join!(
            provider,
            send(&client, continuation(&listener, "t"), "scope")
        )
    })
    .await
    .unwrap();
    assert!(matches!(result, SendOutcome::Delivered(_)));
}

#[tokio::test]
async fn quiet_codex_stream_keeps_its_tunnel_and_reuses_the_completed_response() {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let client = ReqwestTransport::default()
        .with_proxy(None)
        .with_subscription_responses_sse(true)
        .with_independent(true)
        .with_codex_websocket(true);
    let (live, mut reader) = pc_gateway_transport::LiveOutput::channel();
    let mut req = request(&listener, "t");
    req.live = Some(live);
    let next = continuation(&listener, "t");
    let end: Value = serde_json::from_str(END).unwrap();
    let provider = async {
        let (socket, _) = listener.accept().await.unwrap();
        let mut ws = accept_async(socket).await.unwrap();
        assert!(ws.next().await.unwrap().unwrap().is_text());
        ws.send(Message::text(r#"{"type":"response.created"}"#))
            .await
            .unwrap();
        let first = reader.next().await.unwrap();
        assert!(!reader.protocol_end());
        assert!(String::from_utf8_lossy(&first).contains("response.created"));
        // The stream runs for 210s. Each 70s gap is shorter than the 120s
        // model idle deadline but spans two real keepalive intervals.
        for i in 0..6 {
            quiet_period().await;
            let frame = tokio::time::timeout(Duration::from_secs(2), ws.next())
                .await
                .expect("idle tunnel expired without a keepalive")
                .unwrap()
                .unwrap();
            assert!(
                frame.is_ping(),
                "a keepalive must not resend the model request"
            );
            ws.flush().await.unwrap();
            // Synchronize with the reader before simulating another quiet interval.
            ws.send(Message::Ping(bytes::Bytes::from_static(b"probe")))
                .await
                .unwrap();
            assert!(ws.next().await.unwrap().unwrap().is_pong());
            if i == 1 || i == 3 {
                ws.send(Message::text(
                    r#"{"type":"response.output_text.delta","delta":"a"}"#,
                ))
                .await
                .unwrap();
                let delta = reader.next().await.unwrap();
                assert!(String::from_utf8_lossy(&delta).contains("response.output_text.delta"));
            }
        }
        ws.send(Message::text(END)).await.unwrap();
        let last = reader.next().await.unwrap();
        assert!(String::from_utf8_lossy(&last).contains("response.completed"));
        assert!(reader.protocol_end());
        assert!(reader.next().await.is_none());
        let follow: Value =
            serde_json::from_slice(&ws.next().await.unwrap().unwrap().into_data()).unwrap();
        assert_eq!(follow["previous_response_id"], "resp_1");
        assert_eq!(follow["input"].as_array().unwrap().len(), 1);
        ws.send(Message::text(END)).await.unwrap();
    };
    let calls = async {
        for turn in [req, next] {
            let SendOutcome::Delivered(resp) = send(&client, turn, "scope").await else {
                panic!("lost response on quiet connection")
            };
            assert_eq!(resp.usage.as_ref(), end["response"].get("usage"));
        }
    };
    tokio::join!(provider, calls);
}

#[tokio::test]
async fn websocket_control_frames_neither_extend_the_model_deadline_nor_trigger_replay() {
    use pc_gateway_transport::SendIndeterminateReason;
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let client = ReqwestTransport::new(Duration::from_secs(60))
        .with_proxy(None)
        .with_subscription_responses_sse(true)
        .with_independent(true)
        .with_codex_websocket(true);
    let (live, mut reader) = pc_gateway_transport::LiveOutput::channel();
    let mut req = request(&listener, "t");
    req.live = Some(live);
    let provider = async {
        let (socket, _) = listener.accept().await.unwrap();
        let mut ws = accept_async(socket).await.unwrap();
        assert!(ws.next().await.unwrap().unwrap().is_text());
        ws.send(Message::text(r#"{"type":"response.created"}"#))
            .await
            .unwrap();
        assert!(reader.next().await.is_some());
        quiet_period().await;
        assert!(ws.next().await.unwrap().unwrap().is_ping());
        ws.flush().await.unwrap();
        ws.send(Message::Ping(bytes::Bytes::from_static(b"probe")))
            .await
            .unwrap();
        assert!(ws.next().await.unwrap().unwrap().is_pong());
        quiet_period().await;
        ws // Keep the connection open until the response deadline fires.
    };
    let mut record = TransportObservation::default();
    let combined = async { tokio::join!(provider, observed(&client, req, "scope", &mut record)) };
    let (_ws, result) = tokio::time::timeout(Duration::from_secs(75), combined)
        .await
        .unwrap();
    assert!(
        matches!(
            result,
            SendOutcome::IncompleteResponse {
                reason: SendIndeterminateReason::TimeoutAwaitingResponse,
                response_first_byte_ms: Some(_),
                ..
            }
        ),
        "{result:?}"
    );
    let trace = serde_json::to_value(record.transport()).unwrap();
    assert_eq!(trace["stage"], "streaming");
    assert_eq!(trace["failure"], "idle_timeout");
    assert!(trace["pings_sent"].as_u64().unwrap() >= 1);
    assert!(trace["pongs_received"].as_u64().unwrap() >= 1);
    assert!(
        tokio::time::timeout(Duration::from_millis(40), listener.accept())
            .await
            .is_err()
    );
}

#[tokio::test]
async fn socket_loss_preserves_the_observed_phase_without_echoing_peer_data() {
    use tokio_tungstenite::tungstenite::protocol::{frame::coding::CloseCode, CloseFrame};
    for streaming in [false, true] {
        for (frame, cause) in [
            (
                Message::Close(Some(CloseFrame {
                    code: CloseCode::Away,
                    reason: "private-reason".into(),
                })),
                "peer_close",
            ),
            (Message::text("private-invalid-json"), "invalid_json"),
            (
                Message::text(r#"{"type":42,"data":"private-event"}"#),
                "invalid_event",
            ),
            (
                Message::binary(b"private-binary".to_vec()),
                "unexpected_frame",
            ),
        ] {
            let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
            let client = transport();
            let provider = async {
                let (socket, _) = listener.accept().await.unwrap();
                let mut ws = accept_async(socket).await.unwrap();
                assert!(ws.next().await.unwrap().unwrap().is_text());
                ws.send(Message::text(r#"{"type":"codex.rate_limits"}"#))
                    .await
                    .unwrap();
                if streaming {
                    ws.send(Message::text(r#"{"type":"response.created"}"#))
                        .await
                        .unwrap();
                }
                ws.send(frame).await.unwrap();
            };
            let mut observation = TransportObservation::default();
            let (_, outcome) = tokio::join!(
                provider,
                observed(
                    &client,
                    request(&listener, "one"),
                    "scope",
                    &mut observation
                )
            );
            if streaming {
                assert!(matches!(outcome, SendOutcome::IncompleteResponse { .. }));
            } else {
                assert!(matches!(outcome, SendOutcome::Indeterminate(_)));
            }
            let trace = serde_json::to_value(observation.transport()).unwrap();
            assert!(trace["socket_tag"].is_u64());
            assert_eq!(trace["protocol"], "websocket");
            assert_eq!(
                trace["stage"],
                if streaming {
                    "streaming"
                } else {
                    "awaiting_first_event"
                }
            );
            assert_eq!(trace["failure"], cause);
            assert_eq!(trace["reused"], false);
            assert_eq!(trace["incremental"], false);
            assert!(trace["write_completed_ms"].is_u64());
            assert_eq!(trace["first_event_ms"].is_u64(), streaming);
            assert_eq!(
                trace["close_code"].as_u64(),
                (cause == "peer_close").then_some(1001)
            );
            assert!(!trace.to_string().contains("private"));
            assert!(observation.http_status.is_none());
            assert!(observation.stream_usage.is_none());
            assert!(
                tokio::time::timeout(Duration::from_millis(30), listener.accept())
                    .await
                    .is_err()
            );
        }
    }
}

#[tokio::test]
async fn cancelling_while_waiting_for_model_keeps_write_evidence_without_inventing_a_failure() {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let client = transport();
    let mut observation = TransportObservation::default();
    let receive = async {
        let (socket, _) = listener.accept().await.unwrap();
        let mut ws = accept_async(socket).await.unwrap();
        assert!(ws.next().await.unwrap().unwrap().is_text());
        ws
    };
    let _ws = tokio::select! {
        socket = receive => socket,
        result = observed(&client, request(&listener, "one"), "scope", &mut observation) => panic!("{result:?}"),
    };
    let trace = serde_json::to_value(observation.transport()).unwrap();
    assert_eq!(trace["stage"], "awaiting_first_event");
    assert!(trace["write_completed_ms"].is_u64());
    assert!(trace.get("failure").is_none());
    assert!(trace.get("first_event_ms").is_none());
}

#[tokio::test]
async fn invalid_first_event_and_first_event_timeout_are_not_stream_progress() {
    for stall in [false, true] {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let client = transport();
        let provider = async {
            let (socket, _) = listener.accept().await.unwrap();
            let mut ws = accept_async(socket).await.unwrap();
            assert!(ws.next().await.unwrap().unwrap().is_text());
            if stall {
                tokio::time::pause();
                tokio::time::advance(Duration::from_secs(4)).await;
                tokio::time::resume();
            } else {
                ws.send(Message::text(r#"{"type":"invalid event"}"#))
                    .await
                    .unwrap();
            }
            ws
        };
        let mut observation = TransportObservation::default();
        let (_peer, outcome) = tokio::join!(
            provider,
            observed(
                &client,
                request(&listener, "one"),
                "scope",
                &mut observation
            )
        );
        let trace = serde_json::to_value(observation.transport()).unwrap();
        if stall {
            assert!(matches!(outcome, SendOutcome::Indeterminate(_)));
            assert_eq!(trace["failure"], "first_event_timeout");
        } else {
            // Rejected while constructing the SSE body, after synthetic headers.
            assert!(matches!(outcome, SendOutcome::IncompleteResponse { .. }));
            assert_eq!(trace["failure"], "invalid_event");
        }
        assert_eq!(trace["stage"], "awaiting_first_event");
        assert!(trace.get("first_event_ms").is_none());
        assert!(trace["write_completed_ms"].is_u64());
    }
}

#[tokio::test]
async fn a_large_message_crosses_a_small_write_budget_without_changing_its_content() {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let permits = std::sync::Arc::new(tokio::sync::Semaphore::new(1024));
    let client = transport().with_response_budget(permits.clone());
    let mut req = request(&listener, "a");
    let input = json!([{"role":"user","content":[
        {"type":"input_image","image_url":format!("data:image/png;base64,{}", "A".repeat(2*1024*1024))},
        {"type":"input_text","text":"你好".repeat(30000)}
    ]}]);
    req.payload = json!({"model":"m","store":false,"stream":true,"input":input})
        .to_string()
        .into();
    let provider = async {
        let (socket, _) = listener.accept().await.unwrap();
        let mut ws = accept_async(socket).await.unwrap();
        let message = ws.next().await.unwrap().unwrap();
        let body: Value = serde_json::from_str(message.to_text().unwrap()).unwrap();
        assert_eq!(body["input"], input);
        ws.send(Message::text(END)).await.unwrap();
        ws
    };
    let (socket, result) = tokio::join!(provider, send(&client, req, "scope"));
    assert!(matches!(result, SendOutcome::Delivered(_)));
    drop(result);
    // An idle socket does not retain a copy of the large, caller-owned message.
    assert!(permits.available_permits() > 512);
    drop(socket);
    drop(client);
    tokio::time::timeout(Duration::from_secs(2), permits.acquire_many(1024))
        .await
        .unwrap()
        .map(drop)
        .unwrap();
}

#[tokio::test]
async fn a_new_explicit_task_cannot_inherit_the_previous_handshake_even_on_an_exact_prefix() {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let client = transport();
    let provider = async {
        let (socket, _) = listener.accept().await.unwrap();
        let mut first = accept_async(socket).await.unwrap();
        first.next().await.unwrap().unwrap();
        first
            .send(Message::text(
                r#"{"type":"response.metadata","headers":{"x-codex-turn-state":"sticky"}}"#,
            ))
            .await
            .unwrap();
        first.send(Message::text(END)).await.unwrap();
        let (socket, _) = listener.accept().await.unwrap();
        let mut other = accept_async(socket).await.unwrap();
        let frame: Value =
            serde_json::from_slice(&other.next().await.unwrap().unwrap().into_data()).unwrap();
        assert_eq!(frame["input"].as_array().unwrap().len(), 3);
        assert!(frame.get("previous_response_id").is_none());
        assert!(frame["client_metadata"].get("x-codex-turn-state").is_none());
        other.send(Message::text(END)).await.unwrap();
        drop(first);
    };
    let calls = async {
        for req in [request(&listener, "one"), continuation(&listener, "two")] {
            assert!(matches!(
                send(&client, req, "scope").await,
                SendOutcome::Delivered(_)
            ));
        }
    };
    tokio::time::timeout(Duration::from_secs(6), async {
        tokio::join!(provider, calls)
    })
    .await
    .unwrap();
}

// Linux closes a TCP socket with unread data using a reset. Restrict its
// receive window so the sender cannot complete the entire model write first.
#[cfg(target_os = "linux")]
#[tokio::test]
async fn reset_during_write_has_no_completion_time_and_never_replays() {
    let socket = tokio::net::TcpSocket::new_v4().unwrap();
    socket.set_recv_buffer_size(4096).unwrap();
    socket.bind("127.0.0.1:0".parse().unwrap()).unwrap();
    let listener = socket.listen(1).unwrap();
    let client = transport();
    let mut req = request(&listener, "a");
    req.payload = format!(
        r#"{{"model":"m","stream":true,"input":[{{"role":"user","content":"{}"}}]}}"#,
        "x".repeat(8 * 1024 * 1024)
    )
    .into();
    let provider = async {
        let (socket, _) = listener.accept().await.unwrap();
        let mut ws = accept_async(socket).await.unwrap();
        // Observe the start of the model message, then close without draining it.
        ws.get_mut().read_u8().await.unwrap();
    };
    let mut record = TransportObservation::default();
    let (_, outcome) = tokio::join!(provider, observed(&client, req, "scope", &mut record));
    assert!(matches!(outcome, SendOutcome::Indeterminate(_)));
    let trace = serde_json::to_value(record.transport()).unwrap();
    assert_eq!(trace["stage"], "writing_request");
    assert_eq!(trace["failure"], "write_failed");
    assert!(trace.get("write_completed_ms").is_none());
    assert!(trace.get("first_event_ms").is_none());
    assert!(record.request_body_bytes.is_some());
    assert!(record.http_status.is_none());
    assert!(
        tokio::time::timeout(Duration::from_millis(40), listener.accept())
            .await
            .is_err()
    );
}
