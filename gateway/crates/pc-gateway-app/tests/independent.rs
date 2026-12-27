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

//! Real Gateway process with controlled Core and upstream HTTP peers.

#[path = "support/gateway_process.rs"]
mod gateway_process;

use axum::{
    body::{Body, Bytes},
    extract::{DefaultBodyLimit, State},
    http::{header, StatusCode},
    response::{IntoResponse, Response},
    routing::{get, post},
    Json, Router,
};
use gateway_process::GatewayFiles;
use serde_json::{json, Value};
use std::{
    convert::Infallible,
    pin::Pin,
    process::{Child, Command, Stdio},
    sync::{
        atomic::{AtomicBool, AtomicUsize, Ordering},
        Arc, Mutex,
    },
    task::{Context, Poll},
    time::Duration,
};
use tokio::{
    sync::{mpsc, Notify},
    time::{sleep, timeout},
};

#[derive(Default)]
struct Peer {
    mode: &'static str,
    ready: AtomicBool,
    discoveries: AtomicUsize,
    wait_for_discovery: Option<Notify>,
    checks: AtomicUsize,
    input_checks: AtomicUsize,
    prepares: AtomicUsize,
    reject_next: AtomicBool,
    empty_next: AtomicBool,
    next_tool: Mutex<Option<&'static str>>,
    chat_stream: Mutex<Option<String>>,
    truncate_chat: AtomicBool,
    chat_json: Mutex<Option<Value>>,
    requests: Mutex<Vec<Value>>,
    writes: Mutex<Vec<Value>>,
    finish: Notify,
    cancelled: Notify,
    hold_eof: AtomicBool,
    eof: Notify,
    accept: Notify,
}

async fn capabilities(State(peer): State<Arc<Peer>>) -> Response {
    peer.discoveries.fetch_add(1, Ordering::SeqCst);
    if let Some(wait) = &peer.wait_for_discovery {
        wait.notified().await;
    }
    if !peer.ready.load(Ordering::SeqCst) {
        return StatusCode::SERVICE_UNAVAILABLE.into_response();
    }
    Json(json!({"context_protection":{
        "check_versions":["powercontext.context-check.v2"],
        "payload_versions":["powercontext.model-json-payload.v1"],
        "mode":peer.mode, "enforcing":false,
        "limits":{"payload_bytes":1024,"capture_batch_sources":128}
    }}))
    .into_response()
}

struct Frames(mpsc::Receiver<Bytes>);

impl http_body::Body for Frames {
    type Data = Bytes;
    type Error = Infallible;
    fn poll_frame(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
    ) -> Poll<Option<Result<http_body::Frame<Bytes>, Infallible>>> {
        self.0
            .poll_recv(cx)
            .map(|data| data.map(|bytes| Ok(http_body::Frame::data(bytes))))
    }
}

fn chat_tool(id: &str) -> Value {
    json!({"role":"assistant","content":null,"tool_calls":[
        {"id":id,"type":"function","function":{"name":"read","arguments":"{}"}}
    ]})
}

async fn chat_provider(State(peer): State<Arc<Peer>>, Json(body): Json<Value>) -> Response {
    let stream = body["stream"] == true;
    peer.requests.lock().unwrap().push(body);
    if let Some(stream) = peer.chat_stream.lock().unwrap().take() {
        let len = stream.len();
        let mut response = chat_stream(peer.clone(), stream);
        if peer.truncate_chat.load(Ordering::SeqCst) {
            // Close the HTTP body short of its advertised length after [DONE].
            response
                .headers_mut()
                .insert(header::CONTENT_LENGTH, (len + 1).into());
        }
        return response;
    }
    if let Some(reply) = peer.chat_json.lock().unwrap().take() {
        return Json(reply).into_response();
    }
    let tool = peer.next_tool.lock().unwrap().take();
    let (mut message, finish) = match tool {
        Some(id) => (chat_tool(id), "tool_calls"),
        None => (json!({"role":"assistant","content":"done"}), "stop"),
    };
    if !stream {
        return Json(json!({"id":"chat-1","model":"x","choices":[{
            "index":0, "message":message, "finish_reason":finish
        }]}))
        .into_response();
    }
    if tool.is_some() {
        message["tool_calls"][0]["index"] = json!(0);
    }
    let event = json!({"id":"chat-1","object":"chat.completion.chunk","model":"x",
        "choices":[{"index":0,"delta":message,"finish_reason":finish}]});
    chat_stream(peer, format!("data: {event}\n\ndata: [DONE]\n\n"))
}

fn chat_stream(peer: Arc<Peer>, wire: String) -> Response {
    let (tx, rx) = mpsc::channel(1);
    tokio::spawn(async move {
        tx.send(Bytes::from(wire)).await.unwrap();
        peer.eof.notified().await;
    });
    (
        [(header::CONTENT_TYPE, "text/event-stream")],
        Body::new(Frames(rx)),
    )
        .into_response()
}

async fn provider(State(peer): State<Arc<Peer>>, Json(body): Json<Value>) -> Response {
    let streaming = body["stream"] == true;
    peer.requests.lock().unwrap().push(body);
    let completed = json!({
        "id":"response-1","status":"completed","model":"test-model",
        "output":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"first"}]}],
        "usage":{"input_tokens":2100,"output_tokens":4,"input_tokens_details":{"cached_tokens":2048}}
    });
    if let Some(id) = peer.next_tool.lock().unwrap().take() {
        return Json(json!({
            "id":"response-1","status":"completed","model":"test-model",
            "output":[{"type":"function_call","name":"read","call_id":id,"arguments":"{}"}]
        }))
        .into_response();
    }
    if !streaming {
        return Json(completed).into_response();
    }
    let (tx, rx) = mpsc::channel(2);
    tokio::spawn(async move {
        tx.send(Bytes::from_static(b"event: response.output_text.delta\ndata: {\"type\":\"response.output_text.delta\",\"delta\":\"first\",\"output_index\":0,\"content_index\":0}\n\n")).await.unwrap();
        tokio::select! {
            _ = tx.closed() => {
                peer.cancelled.notify_one();
                return;
            }
            _ = peer.finish.notified() => {}
        }
        let event = json!({"type":"response.completed","response":completed});
        tx.send(Bytes::from(format!(
            "event: response.completed\ndata: {event}\n\n"
        )))
        .await
        .unwrap();
        if peer.hold_eof.load(Ordering::SeqCst) {
            peer.eof.notified().await;
        }
    });
    (
        [(header::CONTENT_TYPE, "text/event-stream")],
        Body::new(Frames(rx)),
    )
        .into_response()
}

struct Gateway {
    child: Child,
    _files: GatewayFiles,
    base: String,
    peer: Arc<Peer>,
    service: tokio::task::JoinHandle<()>,
    client: reqwest::Client,
}

impl Drop for Gateway {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
        self.service.abort();
    }
}

impl Gateway {
    async fn start(limit: Option<usize>) -> Self {
        Self::configured(limit, "direct", "off", "off", false).await
    }

    async fn configured(
        limit: Option<usize>,
        proxy: &str,
        steering: &str,
        injection: &str,
        pending: bool,
    ) -> Self {
        Self::with_mode(limit, proxy, steering, injection, pending, "disabled").await
    }

    async fn with_mode(
        limit: Option<usize>,
        proxy: &str,
        steering: &str,
        injection: &str,
        pending: bool,
        mode: &'static str,
    ) -> Self {
        let peer = Arc::new(Peer {
            mode,
            wait_for_discovery: pending.then(Notify::new),
            ..Default::default()
        });
        peer.ready.store(limit.is_some(), Ordering::SeqCst);
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let url = format!("http://{}", listener.local_addr().unwrap());
        let app = Router::new()
            .route("/v1/capabilities", get(capabilities))
            .route("/responses", post(provider))
            .route("/chat", post(chat_provider))
            .route(
                "/v1/context/check",
                post(
                    |State(s): State<Arc<Peer>>, Json(request): Json<Value>| async move {
                        s.checks.fetch_add(1, Ordering::SeqCst);
                        if request["phase"] == "before_send" {
                            s.input_checks.fetch_add(1, Ordering::SeqCst);
                        }
                        Json(json!({
                            "schema":"powercontext.context-check.v2", "phase":request["phase"],
                            "decision":"allow", "reason_codes":[], "mode":s.mode,
                            "coverage":{"profile":"text-and-tools.v1","complete":true},
                            "policy_version":"test"
                        }))
                    },
                ),
            )
            .route(
                "/v1/context/prepare",
                post(|State(s): State<Arc<Peer>>| async move {
                    let content = format!("memo-{}", s.prepares.fetch_add(1, Ordering::SeqCst) + 1);
                    if s.reject_next.swap(false, Ordering::SeqCst) {
                        return StatusCode::FORBIDDEN.into_response();
                    }
                    if s.empty_next.swap(false, Ordering::SeqCst) {
                        return Json(json!({
                            "schema":"powercontext.prepared-context.v1", "status":"empty",
                            "content":null, "content_bytes":0
                        }))
                        .into_response();
                    }
                    Json(json!({
                        "schema":"powercontext.prepared-context.v1", "status":"ready",
                        "content":content, "content_bytes":content.len()
                    }))
                    .into_response()
                }),
            )
            .route(
                "/v1/sources/content/batch",
                post(
                    |State(s): State<Arc<Peer>>, Json(value): Json<Value>| async move {
                        s.writes.lock().unwrap().push(value);
                        s.accept.notified().await;
                        (StatusCode::ACCEPTED, Json(json!({})))
                    },
                ),
            )
            .fallback(|State(s): State<Arc<Peer>>| async move {
                s.checks.fetch_add(1, Ordering::SeqCst);
                StatusCode::FORBIDDEN
            })
            .layer(DefaultBodyLimit::max(4 * 1024 * 1024))
            .with_state(peer.clone());
        let service = tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
        let files = GatewayFiles::new();
        let mut command = Command::new(env!("CARGO_BIN_EXE_pc-gateway"));
        command
            .env_clear()
            .env("PC_GATEWAY_CORE_BASE", &url)
            .env("PC_GATEWAY_UPSTREAM_PROXY", proxy)
            .env("PC_GATEWAY_UPSTREAM_URL_CHAT", format!("{url}/chat"))
            .env(
                "PC_GATEWAY_UPSTREAM_URL_RESPONSES",
                format!("{url}/responses"),
            )
            .env("PC_GATEWAY_EVIDENCE", "off")
            .env("PC_GATEWAY_INJECTION", injection)
            .env(
                "PC_GATEWAY_SEDIMENT",
                if mode == "disabled" { "on" } else { "off" },
            )
            .env("PC_GATEWAY_STEERING", steering)
            .stdout(Stdio::null());
        if let Some(limit) = limit {
            command.env("PC_GATEWAY_MAX_BODY_BYTES", limit.to_string());
        }
        files.configure(&mut command);
        let mut child = command.spawn().unwrap();
        let address = timeout(Duration::from_secs(10), async {
            loop {
                if let Some(address) = files.bound_address(&mut child) {
                    break address;
                }
                sleep(Duration::from_millis(10)).await;
            }
        })
        .await
        .unwrap();
        let client = reqwest::Client::builder()
            .no_proxy()
            .timeout(Duration::from_secs(8))
            .build()
            .unwrap();
        Self {
            child,
            _files: files,
            base: format!("http://{address}"),
            peer,
            service,
            client,
        }
    }

    fn request(&self, path: &str) -> reqwest::RequestBuilder {
        self.client
            .post(format!("{}/gateway/v1/{path}", self.base))
            .header("thread-id", "main")
    }

    async fn ready(&self) -> bool {
        self.client
            .get(format!("{}/healthz", self.base))
            .send()
            .await
            .unwrap()
            .json::<Value>()
            .await
            .unwrap()["model_ready"]
            .as_bool()
            .unwrap()
    }
}

#[tokio::test]
async fn recovers_once_streams_before_completion_and_reuses_the_exact_prefix() {
    let gw = Gateway::start(None).await;
    assert!(!gw.ready().await);
    assert_eq!(
        gw.request("responses")
            .json(&json!({}))
            .send()
            .await
            .unwrap()
            .status(),
        503
    );
    gw.peer.ready.store(true, Ordering::SeqCst);
    timeout(Duration::from_secs(5), async {
        while !gw.ready().await {
            sleep(Duration::from_millis(30)).await;
        }
    })
    .await
    .unwrap();
    let probes = gw.peer.discoveries.load(Ordering::SeqCst);
    // Core no longer grants the startup capability. An active process must not poll it.
    gw.peer.ready.store(false, Ordering::SeqCst);
    let image = format!("data:image/png;base64,{}", "a".repeat(1_200_000));
    let request = json!({
        "model":"test-model","prompt_cache_key":"stable","stream":true,
        "stream_options":{"include_obfuscation":false},
        "tools":[{"type":"function","name":"read_file","parameters":{"type":"object"}}],
        "input":[{"role":"user","content":[{"type":"input_text","text":"describe"},{"type":"input_image","image_url":image}]}]
    });
    let mut response = gw.request("responses").json(&request).send().await.unwrap();
    assert_eq!(response.status(), 200);
    let mut first = Vec::new();
    while !first.ends_with(b"\n\n") {
        first.extend_from_slice(&response.chunk().await.unwrap().unwrap());
    }
    assert!(std::str::from_utf8(&first).unwrap().contains("first"));
    gw.peer.finish.notify_one();
    assert!(response
        .text()
        .await
        .unwrap()
        .contains("response.completed"));
    // The batch is intentionally still waiting for an acknowledgment.
    let batch = timeout(Duration::from_secs(5), async {
        loop {
            if let Some(batch) = gw.peer.writes.lock().unwrap().first().cloned() {
                break batch;
            }
            sleep(Duration::from_millis(10)).await;
        }
    })
    .await
    .unwrap();
    gw.peer.accept.notify_one();
    let metadata = &batch["sources"][0]["metadata"];
    assert_eq!(metadata["prefix_input_tokens"], 2100);
    assert_eq!(metadata["prefix_output_tokens"], 4);
    assert!(metadata["prefix_handle"].is_string());
    assert!(!batch.to_string().contains("data:image/png;base64,"));
    let result = gw
        .request("extract")
        .json(&json!({"handle":metadata["prefix_handle"],"instruction":"summarize"}))
        .send()
        .await
        .unwrap();
    assert_eq!(result.status(), 200);
    assert_eq!(result.json::<Value>().await.unwrap()["text"], "first");
    {
        let sent = gw.peer.requests.lock().unwrap();
        assert_eq!(sent.len(), 2);
        assert_eq!(sent[0]["stream"], true);
        assert_eq!(sent[0]["stream_options"], request["stream_options"]);
        assert_eq!(sent[1]["stream"], false);
        assert!(sent[1].get("stream_options").is_none());
        assert!(sent[0]["input"][0]["content"][1]["image_url"] == image);
        assert!(sent[1]["input"][0] == sent[0]["input"][0]);
        assert_eq!(sent[1]["prompt_cache_key"], "stable");
        assert_eq!(sent[1]["tools"], request["tools"]);
        assert_eq!(sent[1]["input"].as_array().unwrap().len(), 3);
    }
    let metrics = gw
        .client
        .get(format!("{}/gateway/metrics", gw.base))
        .send()
        .await
        .unwrap()
        .text()
        .await
        .unwrap();
    for expected in [
        r#"delivered_cache_tokens_total{direction="input"} 2100"#,
        r#"delivered_cache_tokens_total{direction="uncached"} 52"#,
        r#"delivered_cache_responses_total{population="hit"} 1"#,
        r#"capture_events_total{event="prefix_found"} 1"#,
        r#"capture_events_total{event="started"} 1"#,
        r#"capture_events_total{event="retry"} 0"#,
        "powercontext_gateway_capture_queue_wait_ms_total ",
        r#"provider_tokens_total{purpose="prefix_extract",direction="input"} 2100"#,
        r#"provider_cache_responses_total{purpose="prefix_extract",population="hit"} 1"#,
        r#"provider_cache_tokens_total{purpose="prefix_extract",direction="uncached"} 52"#,
        r#"provider_cache_tokens_total{purpose="main",direction="uncached"} 52"#,
    ] {
        assert!(
            metrics.contains(expected),
            "missing {expected}: {}",
            metrics
                .lines()
                .filter(|s| s.contains("cache")
                    || s.contains("capture_events")
                    || s.contains("provider_token"))
                .collect::<Vec<_>>()
                .join("\n")
        );
    }
    assert_eq!(gw.peer.checks.load(Ordering::SeqCst), 0);
    assert_eq!(gw.peer.prepares.load(Ordering::SeqCst), 0);
    assert_eq!(gw.peer.discoveries.load(Ordering::SeqCst), probes);
}

#[tokio::test]
async fn an_independent_deployment_limit_is_visible_to_both_upload_styles() {
    use tokio::io::{AsyncReadExt, AsyncWriteExt};
    let gw = Gateway::start(Some(1024)).await;
    let mut socket = tokio::net::TcpStream::connect(gw.base.trim_start_matches("http://"))
        .await
        .unwrap();
    socket.write_all(b"POST /gateway/v1/responses HTTP/1.1\r\nHost: localhost\r\nExpect: 100-continue\r\nContent-Length: 4000000\r\nConnection: close\r\n\r\n").await.unwrap();
    let mut result = String::new();
    timeout(Duration::from_secs(5), socket.read_to_string(&mut result))
        .await
        .unwrap()
        .unwrap();
    assert!(result.starts_with("HTTP/1.1 413 "), "{result}");
    let reply = gw
        .request("responses")
        .body(vec![b'x'; 4_000_000])
        .send()
        .await
        .unwrap();
    assert_eq!(reply.status(), 413);
    assert!(reply
        .text()
        .await
        .unwrap()
        .contains("request_body_too_large"));
    assert!(gw.peer.requests.lock().unwrap().is_empty());
}

#[tokio::test]
async fn closing_at_the_flushed_responses_marker_preserves_capture_and_usage() {
    let gw = Gateway::start(Some(4096)).await;
    read_terminal_before_eof(&gw).await;
    // Models may send their HTTP EOF later than the last protocol event.
    // Let the client disconnect first, then complete the upstream response.
    sleep(Duration::from_millis(100)).await;
    gw.peer.eof.notify_one();
    gw.peer.accept.notify_one();
    timeout(Duration::from_secs(5), async {
        loop {
            let metrics = gw
                .client
                .get(format!("{}/gateway/metrics", gw.base))
                .send()
                .await
                .unwrap()
                .text()
                .await
                .unwrap();
            if metrics.contains(r#"delivered_cache_responses_total{population="hit"} 1"#)
                && metrics.contains(r#"delivery_events_total{boundary="body_completed"} 1"#)
                && metrics.contains(r#"delivery_events_total{boundary="body_dropped"} 0"#)
                && gw.peer.writes.lock().unwrap().len() == 1
            {
                break;
            }
            sleep(Duration::from_millis(30)).await;
        }
    })
    .await
    .unwrap();
}

#[tokio::test]
async fn closing_before_the_responses_marker_cancels_the_upstream() {
    let gw = Gateway::start(Some(4096)).await;
    let mut response = gw
        .request("responses")
        .json(&json!({"model":"test-model", "input":"hello", "stream":true}))
        .send()
        .await
        .unwrap();
    assert_eq!(response.status(), 200);
    assert!(response.chunk().await.unwrap().is_some());
    drop(response);
    timeout(Duration::from_secs(5), gw.peer.cancelled.notified())
        .await
        .unwrap();
    let metrics = gw
        .client
        .get(format!("{}/gateway/metrics", gw.base))
        .send()
        .await
        .unwrap()
        .text()
        .await
        .unwrap();
    assert!(metrics.contains(r#"delivery_events_total{boundary="body_dropped"} 1"#));
    assert!(metrics.contains(r#"delivered_cache_responses_total{population="complete"} 0"#));
    assert!(gw.peer.writes.lock().unwrap().is_empty());
}

#[tokio::test]
async fn an_unreachable_explicit_proxy_names_the_problem_without_exposing_its_url() {
    let address = std::net::TcpListener::bind("127.0.0.1:0")
        .unwrap()
        .local_addr()
        .unwrap();
    let gw = Gateway::configured(
        Some(4096),
        &format!("http://{address}"),
        "off",
        "off",
        false,
    )
    .await;
    let response = gw
        .request("responses")
        .json(&json!({"model":"test-model", "input":"hello", "stream":true}))
        .send()
        .await
        .unwrap();
    assert_eq!(response.status(), 502);
    let body = response.json::<Value>().await.unwrap();
    assert_eq!(body["decision"], "not_sent");
    assert_eq!(body["reason"], "proxy_failed");
    assert!(!body.to_string().contains("127.0.0.1"));
    assert!(gw.peer.requests.lock().unwrap().is_empty());
}

#[tokio::test]
async fn observed_chat_json_fallback_requires_all_choices_without_resending() {
    for mode in ["shadow", "advisory"] {
        let gw = Gateway::with_mode(Some(4096), "direct", "off", "off", false, mode).await;
        let first = json!({"index":0,"message":{"role":"assistant","content":"one"},"finish_reason":"stop"});
        let second = json!({"index":1,"message":{"role":"assistant","content":"two"},"finish_reason":"stop"});
        let ask = |choices: Value| {
            *gw.peer.chat_json.lock().unwrap() = Some(json!({"choices":choices}));
            gw.request("chat/completions")
                .json(&json!({"model":"x","stream":true,"n":2,
                    "messages":[{"role":"user","content":"question"}]}))
                .send()
        };
        let incomplete = ask(json!([first])).await.unwrap();
        assert_eq!(incomplete.status(), 502, "{mode}");
        assert_eq!(
            incomplete.json::<Value>().await.unwrap()["decision"],
            "send_indeterminate"
        );
        assert_eq!(gw.peer.requests.lock().unwrap().len(), 1);

        let complete = ask(json!([first, second])).await.unwrap();
        assert_eq!(complete.status(), 200);
        assert_eq!(
            complete.json::<Value>().await.unwrap()["choices"],
            json!([first, second])
        );
    }
}

#[tokio::test]
async fn chat_json_requires_all_requested_finishes_and_captures_index_zero() {
    let gw = Gateway::start(Some(4096)).await;
    let send = |n: u64, stream: bool, choices: Value| {
        *gw.peer.chat_json.lock().unwrap() = Some(json!({"choices":choices}));
        gw.request("chat/completions")
            .header("x-powercontext-conversation-id", "choices")
            .json(
                &json!({"model":"x", "messages":[{"role":"user","content":"question"}],
                "stream":stream, "n":n, "prompt_cache_key":"stable"}),
            )
            .send()
    };
    let first = json!({"index":0,"message":{"role":"assistant","content":"primary"},"finish_reason":"stop"});
    let second =
        json!({"index":1,"message":{"role":"assistant","content":"other"},"finish_reason":"stop"});
    let mut unfinished = second.clone();
    unfinished["finish_reason"] = Value::Null;
    let incomplete = [
        (2, json!([first])),
        (2, json!([first, unfinished])),
        (2, json!([first, first])),
        (u64::MAX, json!([first])),
    ];
    let requests = incomplete.len() + 3;
    for (n, choices) in incomplete {
        let response = send(n, true, choices).await.unwrap();
        assert_eq!(response.status(), 502);
        assert_eq!(
            response.json::<Value>().await.unwrap()["decision"],
            "send_indeterminate"
        );
    }
    // Preserve ordinary JSON on the wire, but never persist an incomplete result.
    let plain = send(2, false, json!([first])).await.unwrap();
    assert_eq!(plain.status(), 200);
    assert_eq!(
        plain.json::<Value>().await.unwrap()["choices"],
        json!([first])
    );
    let reverse = send(2, true, json!([second, first])).await.unwrap();
    assert_eq!(reverse.status(), 200);
    let wire = reverse.text().await.unwrap();
    assert!(wire.ends_with("data: [DONE]\n\n"));
    let chunk: Value =
        serde_json::from_str(wire.lines().next().unwrap().strip_prefix("data: ").unwrap()).unwrap();
    assert_eq!(chunk["choices"][0]["index"], 1);
    wait_for_writes(&gw.peer, 1).await;
    gw.peer.accept.notify_one();

    // Single-choice compatible providers may omit the index.
    let mut single = first.clone();
    single.as_object_mut().unwrap().remove("index");
    let response = send(1, true, json!([single])).await.unwrap();
    assert_eq!(response.status(), 200);
    assert!(response.text().await.unwrap().ends_with("data: [DONE]\n\n"));
    wait_for_writes(&gw.peer, 2).await;
    gw.peer.accept.notify_one();
    let writes = gw.peer.writes.lock().unwrap();
    let primary = &writes[0]["sources"][0];
    let transcript: Value = serde_json::from_str(primary["content"].as_str().unwrap()).unwrap();
    assert_eq!(transcript["assistant"], "primary");
    assert!(primary["metadata"].get("prefix_handle").is_none());
    assert!(writes[1]["sources"][0]["metadata"]["prefix_handle"].is_string());
    let sent = gw.peer.requests.lock().unwrap();
    assert_eq!(sent.len(), requests);
    assert!(sent.iter().all(|r| r["prompt_cache_key"] == "stable"));
    assert_eq!(gw.peer.checks.load(Ordering::SeqCst), 0);
}

#[tokio::test]
async fn chat_guidance_yields_to_the_rendered_size_of_a_tool_history() {
    let gw = Gateway::configured(Some(65_536), "direct", "on", "off", false).await;
    let mut messages = vec![json!({"role":"user","content":"q".repeat(2386)})];
    for i in 0..350 {
        let id = i.to_string();
        messages.push(json!({"role":"assistant","content":null,"tool_calls":[{
            "id":id,"type":"function","function":{"name":"read","arguments":"{}"}
        }]}));
        messages.push(json!({"role":"tool","tool_call_id":id,"content":"done"}));
    }
    let expected = json!({"model":"x","messages":messages,"stream":false});
    let mut compact = expected.clone();
    for message in compact["messages"].as_array_mut().unwrap() {
        if message["role"] == "assistant" {
            message.as_object_mut().unwrap().remove("content");
        }
    }
    // Both bodies render to 65,236 bytes before guidance. The compact form
    // leaves 5,550 bytes of apparent headroom on ingress.
    for body in [&expected, &compact] {
        let response = gw
            .request("chat/completions")
            .json(body)
            .send()
            .await
            .unwrap();
        assert_eq!(response.status(), 200);
    }
    // Even without guidance this would exceed the hard limit by one byte.
    compact["messages"][0]["content"] = json!("q".repeat(2687));
    let response = gw
        .request("chat/completions")
        .json(&compact)
        .send()
        .await
        .unwrap();
    assert_eq!(response.status(), 413);
    let requests = gw.peer.requests.lock().unwrap();
    assert_eq!(requests.len(), 2);
    assert_eq!(requests[0], expected);
    assert_eq!(requests[1], expected);
}

#[tokio::test]
async fn guidance_yields_when_rendering_expands_numbers_in_a_tool_schema() {
    let gw = Gateway::configured(Some(65_536), "direct", "on", "off", false).await;
    let messages = json!([{"role":"user","content":"q".repeat(55_500)}]);
    let parameters = json!({"type":"object","properties":{
        "amount":{"type":"number","enum":["values"]}
    }});
    let chat = json!({"model":"x","messages":messages,"tools":[{
        "type":"function","function":{"name":"lookup","parameters":parameters}
    }]});
    let responses = json!({"model":"x","input":messages,"tools":[{
        "type":"function","name":"lookup","parameters":parameters
    }]});
    // Preserve exponent notation on the client wire. Rendering expands these
    // values by 6,000 bytes, leaving room for the tool but not for guidance.
    let numbers = (1..=500)
        .map(|n| format!("{n}e13"))
        .collect::<Vec<_>>()
        .join(",");
    for (route, template) in [("chat/completions", chat), ("responses", responses)] {
        let compact = template.to_string().replace(r#""values""#, &numbers);
        let mut expected: Value = serde_json::from_str(&compact).unwrap();
        for body in [expected.to_string(), compact] {
            let response = gw
                .request(route)
                .header(header::CONTENT_TYPE, "application/json")
                .body(body)
                .send()
                .await
                .unwrap();
            assert_eq!(response.status(), 200, "{route}");
        }
        expected["stream"] = json!(false);
        let mut sent = gw.peer.requests.lock().unwrap();
        assert_eq!(sent.len(), 2);
        assert_eq!(sent[0], expected);
        assert_eq!(sent[1], expected);
        sent.clear();
    }
}

impl Gateway {
    async fn chat_step(
        &self,
        results: &[(&str, usize)],
        next: Option<&'static str>,
        stream: bool,
    ) -> reqwest::Response {
        let mut messages = vec![json!({"role":"user","content":"question"})];
        for (id, size) in results {
            messages.push(chat_tool(id));
            messages.push(json!({"role":"tool","tool_call_id":id,"content":"x".repeat(*size)}));
        }
        *self.peer.next_tool.lock().unwrap() = next;
        self.send_chat(json!({"model":"x","stream":stream,"messages":messages}))
            .await
    }

    async fn send_chat(&self, body: Value) -> reqwest::Response {
        let mut response = self
            .request("chat/completions")
            .header("x-powercontext-conversation-id", "fork")
            .json(&body)
            .send()
            .await
            .unwrap();
        assert_eq!(response.status(), 200);
        if body["stream"] == true {
            // The provider keeps the HTTP body open after the client can act on [DONE].
            let mut bytes = Vec::new();
            while !bytes.ends_with(b"data: [DONE]\n\n") {
                bytes.extend_from_slice(&response.chunk().await.unwrap().unwrap());
            }
        }
        response
    }
}

#[tokio::test]
async fn a_secondary_chat_tool_replays_the_prefix_and_captures_only_the_completed_branch() {
    for (sse, stream) in [(true, true), (false, true), (false, false)] {
        let gw = Gateway::configured(Some(4096), "direct", "off", "on", false).await;
        if sse {
            *gw.peer.chat_stream.lock().unwrap() = Some(concat!(
                "data: {\"choices\":[{\"index\":0,\"delta\":{\"content\":\"primary\"},\"finish_reason\":\"stop\"}]}\n\n",
                "data: {\"choices\":[{\"index\":1,\"delta\":{\"tool_calls\":[{\"index\":0,\"id\":\"b\",\"type\":\"function\",",
                "\"function\":{\"name\":\"read\",\"arguments\":\"{}\"}}]}}]}\n\n",
                "data: {\"choices\":[{\"index\":1,\"delta\":{},\"finish_reason\":\"tool_calls\"}]}\n\ndata: [DONE]\n\n"
            ).to_owned());
        } else {
            *gw.peer.chat_json.lock().unwrap() = Some(json!({"choices":[
                {"index":1,"message":chat_tool("b"),"finish_reason":"tool_calls"},
                {"index":0,"message":{"role":"assistant","content":"primary"},"finish_reason":"stop"}
            ]}));
        }
        let response = gw
            .send_chat(json!({"model":"x","stream":stream,"n":2,
            "messages":[{"role":"user","content":"question"}]}))
            .await;
        gw.chat_step(&[("b", 4)], None, false).await;
        // A text alternative must not reserve the capture queue while the
        // upstream keeps the initial HTTP response open after [DONE].
        wait_for_writes(&gw.peer, 1).await;
        gw.peer.accept.notify_one();
        gw.peer.eof.notify_one();
        response.bytes().await.unwrap();
        // The next completed turn is a barrier for the ordered capture queue.
        gw.chat_step(&[], None, false).await;
        wait_for_writes(&gw.peer, 2).await;
        gw.peer.accept.notify_one();
        let requests = gw.peer.requests.lock().unwrap();
        assert_eq!(requests[0]["messages"][0]["content"], "memo-1\n\nquestion");
        assert_eq!(requests[1]["messages"][0], requests[0]["messages"][0]);
        assert_eq!(requests[2]["messages"][0]["content"], "memo-2\n\nquestion");
        assert_eq!(gw.peer.prepares.load(Ordering::SeqCst), 2);
        assert_eq!(gw.peer.checks.load(Ordering::SeqCst), 0);
        let writes = gw.peer.writes.lock().unwrap();
        assert_eq!(writes.len(), 2);
        let source = &writes[0]["sources"][0];
        let transcript: Value = serde_json::from_str(source["content"].as_str().unwrap()).unwrap();
        assert_eq!(transcript["assistant"], "done");
        assert_eq!(transcript["steps"][0]["name"], "read");
        assert_eq!(transcript["steps"][1]["output"], "xxxx");
        assert!(source["metadata"]["prefix_handle"].is_string());
        let next: Value =
            serde_json::from_str(writes[1]["sources"][0]["content"].as_str().unwrap()).unwrap();
        assert_eq!(next["steps"], json!([]));
    }
}

async fn two_chat_tools(gw: &Gateway) -> reqwest::Response {
    *gw.peer.chat_stream.lock().unwrap() = Some(concat!(
        "data: {\"choices\":[",
        "{\"index\":1,\"delta\":{\"tool_calls\":[{\"index\":0,\"id\":\"b\"}]},\"finish_reason\":\"tool_calls\"},",
        "{\"index\":0,\"delta\":{\"tool_calls\":[{\"index\":0,\"id\":\"a\"}]},\"finish_reason\":\"tool_calls\"}",
        "]}\n\ndata: [DONE]\n\n"
    ).to_owned());
    gw.send_chat(json!({"model":"x","stream":true,"n":2,
        "messages":[{"role":"user","content":"question"}]}))
        .await
}

#[tokio::test]
async fn pending_chat_forks_keep_failed_preparation_retryable_but_replay_empty_results() {
    for mode in ["shadow", "advisory", "disabled"] {
        for rejected in [true, false] {
            let gw = Gateway::with_mode(Some(4096), "direct", "off", "on", false, mode).await;
            gw.peer.reject_next.store(rejected, Ordering::SeqCst);
            gw.peer.empty_next.store(!rejected, Ordering::SeqCst);
            let ask = json!({"model":"x","n":2,"messages":[{"role":"user","content":"question"}]});
            for _ in 0..2 {
                *gw.peer.chat_json.lock().unwrap() = Some(json!({"choices":[
                    {"index":0,"message":chat_tool("a"),"finish_reason":"tool_calls"},
                    {"index":1,"message":chat_tool("b"),"finish_reason":"tool_calls"}
                ]}));
                gw.send_chat(ask.clone()).await;
            }
            gw.chat_step(&[("a", 4)], None, false).await;
            gw.chat_step(&[("b", 4)], None, false).await;
            let requests = gw.peer.requests.lock().unwrap();
            assert_eq!(requests[0]["messages"][0]["content"], "question");
            let expected = if rejected {
                "memo-2\n\nquestion"
            } else {
                "question"
            };
            for request in &requests[1..] {
                assert_eq!(request["messages"][0]["content"], expected, "{mode}");
            }
            assert_eq!(
                gw.peer.prepares.load(Ordering::SeqCst),
                if rejected { 2 } else { 1 }
            );
        }
    }
}

#[tokio::test]
async fn each_tool_choice_can_finish_while_the_parent_stream_is_still_open() {
    for order in [["a", "b"], ["b", "a"]] {
        let gw = Gateway::configured(Some(4096), "direct", "off", "on", false).await;
        let parent = two_chat_tools(&gw).await;
        for id in order {
            gw.chat_step(&[(id, 4)], None, false).await;
        }
        gw.chat_step(&[], None, false).await;
        gw.peer.eof.notify_one();
        parent.bytes().await.unwrap();
        let requests = gw.peer.requests.lock().unwrap();
        for request in &requests[..3] {
            assert_eq!(request["messages"][0]["content"], "memo-1\n\nquestion");
        }
        assert_eq!(requests[3]["messages"][0]["content"], "memo-2\n\nquestion");
        assert_eq!(gw.peer.prepares.load(Ordering::SeqCst), 2);
        assert_eq!(gw.peer.checks.load(Ordering::SeqCst), 0);
    }
}

#[tokio::test]
async fn a_disconnect_after_done_keeps_both_delivered_tool_choices_replayable() {
    let gw = Gateway::configured(Some(4096), "direct", "off", "on", false).await;
    gw.peer.truncate_chat.store(true, Ordering::SeqCst);
    let parent = two_chat_tools(&gw).await;
    gw.peer.eof.notify_one();
    let _ = parent.bytes().await;
    gw.chat_step(&[("b", 4)], None, false).await;
    gw.chat_step(&[("a", 4)], None, false).await;
    gw.chat_step(&[], None, false).await;
    let requests = gw.peer.requests.lock().unwrap();
    for (request, generation) in requests.iter().zip([1, 1, 1, 2]) {
        assert_eq!(
            request["messages"][0]["content"],
            format!("memo-{generation}\n\nquestion")
        );
    }
    assert_eq!(requests.len(), 4);
}

#[tokio::test]
async fn observation_modes_retire_chat_sse_recall_after_the_last_tool_result() {
    for mode in ["shadow", "advisory"] {
        for (order, empty) in [
            (&["a"][..], false),
            (&["a", "b"][..], false),
            (&["b", "a"][..], false),
            (&["a"][..], true),
        ] {
            let gw = Gateway::with_mode(Some(4096), "direct", "off", "on", false, mode).await;
            gw.peer.empty_next.store(empty, Ordering::SeqCst);
            let ask = || async {
                if order.len() == 1 {
                    gw.chat_step(&[], Some("a"), true).await
                } else {
                    two_chat_tools(&gw).await
                }
            };
            let parent = ask().await;
            gw.peer.eof.notify_one();
            parent.bytes().await.unwrap();
            for id in order {
                let answer = gw.chat_step(&[(id, 4)], None, true).await;
                gw.peer.eof.notify_one();
                answer.bytes().await.unwrap();
            }
            // Same conversation and identical input, now starting a new user turn.
            let next = ask().await;
            gw.peer.eof.notify_one();
            next.bytes().await.unwrap();

            let requests = gw.peer.requests.lock().unwrap();
            assert_eq!(requests.len(), order.len() + 2);
            let (next, previous) = requests.split_last().unwrap();
            let first = if empty {
                "question"
            } else {
                "memo-1\n\nquestion"
            };
            for request in previous {
                assert_eq!(request["messages"][0]["content"], first, "{mode} {order:?}");
            }
            assert_eq!(
                next["messages"][0]["content"], "memo-2\n\nquestion",
                "{mode} {order:?}, empty={empty}"
            );
            assert_eq!(gw.peer.prepares.load(Ordering::SeqCst), 2);
            assert_eq!(gw.peer.input_checks.load(Ordering::SeqCst), requests.len());
            assert_eq!(gw.peer.checks.load(Ordering::SeqCst), requests.len());
        }
    }
}

#[tokio::test]
async fn a_delivered_observation_stream_retires_recall_even_when_capture_overflows() {
    let gw = Gateway::with_mode(Some(4096), "direct", "off", "on", false, "shadow").await;
    gw.chat_step(&[], Some("a"), false).await;
    let delta = json!({"choices":[{"index":0,"delta":{"content":"x".repeat(1024)}}]});
    let mut wire = format!("data: {delta}\n\n").repeat(1024);
    wire.push_str("data: {\"choices\":[{\"index\":0,\"delta\":{},\"finish_reason\":\"stop\"}]}\n\ndata: [DONE]\n\n");
    *gw.peer.chat_stream.lock().unwrap() = Some(wire);
    let answer = gw.chat_step(&[("a", 4)], None, true).await;
    // The client received the final answer, but the provider has not closed HTTP.
    gw.chat_step(&[], None, false).await;
    gw.peer.eof.notify_one();
    answer.bytes().await.unwrap();
    let requests = gw.peer.requests.lock().unwrap();
    assert_eq!(requests[1]["messages"][0]["content"], "memo-1\n\nquestion");
    assert_eq!(requests[2]["messages"][0]["content"], "memo-2\n\nquestion");
}

#[tokio::test]
async fn independent_tool_branches_replay_across_gaps_in_either_order() {
    for order in [["a", "b"], ["b", "a"]] {
        let gw = Gateway::configured(Some(4096), "direct", "off", "on", false).await;
        let parent = gw.chat_step(&[], Some("a"), true).await;
        gw.chat_step(&[], Some("b"), false).await;
        gw.peer.eof.notify_one();
        parent.bytes().await.unwrap();
        for id in order {
            gw.chat_step(&[(id, 4)], None, false).await;
        }
        gw.chat_step(&[], None, false).await;
        let requests = gw.peer.requests.lock().unwrap();
        assert_eq!(requests.len(), 5);
        for request in &requests[..4] {
            assert_eq!(request["messages"][0]["content"], "memo-1\n\nquestion");
        }
        assert_eq!(requests[4]["messages"][0]["content"], "memo-2\n\nquestion");
        assert_eq!(gw.peer.prepares.load(Ordering::SeqCst), 2);
        assert_eq!(gw.peer.checks.load(Ordering::SeqCst), 0);
    }
}

#[tokio::test]
async fn a_standalone_host_reminder_does_not_hide_the_completed_tool_branch() {
    let gw = Gateway::configured(Some(4096), "direct", "off", "on", false).await;
    let parent = gw.chat_step(&[], Some("a"), true).await;
    gw.chat_step(&[], Some("b"), false).await;
    gw.peer.eof.notify_one();
    parent.bytes().await.unwrap();
    let reminder = json!({"role":"user","content":"<system-reminder>proceed</system-reminder>"});
    let with_reminder = gw
        .request("chat/completions")
        .header("x-powercontext-conversation-id", "fork")
        .json(&json!({"model":"x","stream":false,"messages":[
            {"role":"user","content":"question"}, chat_tool("a"),
            {"role":"tool","tool_call_id":"a","content":"done"}, reminder
        ]}))
        .send();
    let (a, _) = tokio::join!(with_reminder, gw.chat_step(&[("b", 4)], None, false));
    assert_eq!(a.unwrap().status(), 200);
    gw.chat_step(&[], None, false).await;
    let requests = gw.peer.requests.lock().unwrap();
    assert!(requests[2..4]
        .iter()
        .any(|body| body["messages"][3] == reminder));
    for request in &requests[..4] {
        assert_eq!(request["messages"][0]["content"], "memo-1\n\nquestion");
    }
    assert_eq!(requests[4]["messages"][0]["content"], "memo-2\n\nquestion");
    assert_eq!(gw.peer.prepares.load(Ordering::SeqCst), 2);
}

#[tokio::test]
async fn consumed_tool_streams_do_not_hold_the_next_turn_open_until_http_eof() {
    for shape in ["single", "siblings", "chain"] {
        let gw = Gateway::configured(Some(4096), "direct", "off", "on", false).await;
        let old_parent = gw.chat_step(&[], Some("a"), true).await;
        let mut child = None;
        let next = match shape {
            "chain" => {
                child = Some(gw.chat_step(&[("a", 4)], Some("b"), true).await);
                gw.chat_step(&[("a", 4), ("b", 4)], None, false).await;
                3
            }
            "siblings" => {
                gw.chat_step(&[], Some("b"), false).await;
                gw.chat_step(&[("a", 4)], None, false).await;
                gw.chat_step(&[("b", 4)], None, false).await;
                4
            }
            _ => {
                gw.chat_step(&[("a", 4)], None, false).await;
                2
            }
        };
        // The old HTTP streams end after a new turn with the same anchor starts.
        gw.chat_step(&[], Some("next"), false).await;
        gw.peer.eof.notify_waiters();
        old_parent.bytes().await.unwrap();
        if let Some(child) = child {
            child.bytes().await.unwrap();
        }
        gw.chat_step(&[("next", 4)], None, false).await;
        gw.chat_step(&[], None, false).await;
        let requests = gw.peer.requests.lock().unwrap();
        for body in &requests[..next] {
            assert_eq!(body["messages"][0]["content"], "memo-1\n\nquestion");
        }
        for body in &requests[next..next + 2] {
            assert_eq!(body["messages"][0]["content"], "memo-2\n\nquestion");
        }
        assert_eq!(
            requests[next + 2]["messages"][0]["content"],
            "memo-3\n\nquestion"
        );
        assert_eq!(gw.peer.checks.load(Ordering::SeqCst), 0);
    }
}

#[tokio::test]
async fn delivered_answers_retire_replay_before_http_eof() {
    let gw = Gateway::configured(Some(4096), "direct", "off", "on", false).await;
    let answer = gw.chat_step(&[], None, true).await;
    // The next question and tool result straddle the old response's HTTP EOF.
    gw.chat_step(&[], Some("next"), false).await;
    gw.peer.eof.notify_one();
    answer.bytes().await.unwrap();
    gw.chat_step(&[("next", 4)], None, false).await;
    gw.chat_step(&[], None, false).await;
    let requests = gw.peer.requests.lock().unwrap();
    for (request, generation) in requests.iter().zip([1, 2, 2, 3]) {
        assert_eq!(
            request["messages"][0]["content"],
            format!("memo-{generation}\n\nquestion")
        );
    }
}

#[tokio::test]
async fn a_flushed_chat_error_after_stop_does_not_retire_replay() {
    for mode in ["disabled", "shadow", "advisory"] {
        let gw = Gateway::with_mode(Some(4096), "direct", "off", "on", false, mode).await;
        *gw.peer.chat_stream.lock().unwrap() = Some(concat!(
        "data: {\"choices\":[{\"index\":0,\"delta\":{\"content\":\"draft\"},\"finish_reason\":\"stop\"}]}\n\n",
        "event: error\ndata: failed\n\ndata: [DONE]\n\n"
    ).to_owned());
        let failed = gw.chat_step(&[], None, true).await;
        gw.chat_step(&[], None, false).await;
        gw.peer.eof.notify_one();
        failed.bytes().await.unwrap();
        let requests = gw.peer.requests.lock().unwrap();
        assert_eq!(requests[1]["messages"][0]["content"], "memo-1\n\nquestion");
    }
}

#[tokio::test]
async fn delivered_tool_answers_retire_omissions_before_http_eof() {
    let gw = Gateway::configured(Some(1024), "direct", "on", "on", false).await;
    gw.chat_step(&[], Some("a"), false).await;
    let answer = gw.chat_step(&[("a", 640)], None, true).await;
    gw.chat_step(&[], None, false).await;
    gw.peer.eof.notify_one();
    answer.bytes().await.unwrap();
    let requests = gw.peer.requests.lock().unwrap();
    assert_eq!(requests[1]["messages"][0]["role"], "user");
    assert_eq!(requests[2]["messages"][0]["role"], "system");
    assert!(requests[2].to_string().contains("memo-2"));
}

#[tokio::test]
async fn late_tool_stream_eof_does_not_revive_a_completed_turn() {
    let gw = Gateway::configured(Some(4096), "direct", "off", "on", false).await;
    let parent = gw.chat_step(&[], Some("a"), true).await;
    gw.chat_step(&[("a", 4)], None, false).await;
    gw.peer.eof.notify_one();
    parent.bytes().await.unwrap();
    gw.chat_step(&[], None, false).await;
    let requests = gw.peer.requests.lock().unwrap();
    assert_eq!(requests[1]["messages"][0]["content"], "memo-1\n\nquestion");
    assert_eq!(requests[2]["messages"][0]["content"], "memo-2\n\nquestion");
}

#[tokio::test]
async fn guidance_only_forks_survive_until_both_tool_results_finish() {
    for [large, small] in [["a", "b"], ["b", "a"]] {
        let gw = Gateway::configured(Some(1024), "direct", "on", "off", false).await;
        let first = gw.chat_step(&[], Some("a"), true).await;
        gw.chat_step(&[], Some("b"), false).await;
        gw.peer.eof.notify_one();
        first.bytes().await.unwrap();
        gw.chat_step(&[(large, 640)], None, false).await;
        gw.chat_step(&[(small, 4)], None, false).await;
        gw.chat_step(&[], None, false).await;
        let requests = gw.peer.requests.lock().unwrap();
        let roles = requests
            .iter()
            .map(|r| r["messages"][0]["role"].as_str().unwrap())
            .collect::<Vec<_>>();
        assert_eq!(roles, ["system", "system", "user", "user", "system"]);
        assert_eq!(gw.peer.prepares.load(Ordering::SeqCst), 0);
        assert_eq!(gw.peer.checks.load(Ordering::SeqCst), 0);
    }
}

#[tokio::test]
async fn a_terminal_sibling_does_not_restore_guidance_on_a_compacted_tool_branch() {
    for injection in ["on", "off"] {
        let gw = Gateway::configured(Some(1024), "direct", "on", injection, false).await;
        gw.chat_step(&[], Some("a"), false).await;
        let branch = gw.chat_step(&[("a", 640)], Some("b"), true).await;
        gw.chat_step(&[("a", 640)], None, false).await;
        gw.peer.eof.notify_one();
        branch.bytes().await.unwrap();
        gw.chat_step(&[("a", 4), ("b", 4)], None, false).await;
        gw.chat_step(&[], None, false).await;
        let requests = gw.peer.requests.lock().unwrap();
        for request in &requests[1..4] {
            assert_eq!(
                request["messages"][0],
                json!({"role":"user","content":"question"})
            );
        }
        assert_eq!(requests[4]["messages"][0]["role"], "system");
        if injection == "on" {
            assert!(requests[4].to_string().contains("memo-2"));
        }
    }
}

#[tokio::test]
async fn guidance_omitted_at_a_hard_limit_stays_out_until_the_turn_ends() {
    let gw = Gateway::configured(Some(1024), "direct", "on", "off", false).await;
    *gw.peer.next_tool.lock().unwrap() = Some("two");
    let step = |size, call_id| {
        json!({"model":"test-model","stream":false, "input":[
            {"role":"user","content":"question"},
            {"type":"function_call","name":"read","call_id":call_id,"arguments":"{}"},
            {"type":"function_call_output","call_id":call_id,"output":"x".repeat(size)}
        ]})
    };
    for (scope, size, call_id) in [
        ("a", 550, "one"),
        ("b", 4, "two"),
        ("a", 4, "two"),
        ("a", 4, "two"),
    ] {
        let response = gw
            .request("responses")
            .header("x-powercontext-scope-id", scope)
            .json(&step(size, call_id))
            .send()
            .await
            .unwrap();
        assert_eq!(response.status(), 200);
    }
    let requests = gw.peer.requests.lock().unwrap();
    let roles = requests
        .iter()
        .map(|r| r["input"][0]["role"].as_str().unwrap())
        .collect::<Vec<_>>();
    assert_eq!(roles, ["user", "developer", "user", "developer"]);
}

#[tokio::test]
async fn terminal_omission_retires_only_the_original_turn_snapshot() {
    let gw = Gateway::configured(Some(1024), "direct", "on", "on", false).await;
    // Two conversations ask the same question. Only the first tool result forces
    // the Gateway to remove guidance and memory from the request.
    for (conversation, size, next_tool) in [
        ("large", 0, Some("one")),
        ("small", 0, Some("one")),
        ("large", 640, None),
        ("small", 5, None),
        ("large", 0, None),
        ("small", 0, None),
    ] {
        *gw.peer.next_tool.lock().unwrap() = next_tool;
        let mut input = vec![json!({"role":"user","content":"question"})];
        if size != 0 {
            input.push(
                json!({"type":"function_call","name":"read","call_id":"one","arguments":"{}"}),
            );
            input.push(
                json!({"type":"function_call_output","call_id":"one","output":"x".repeat(size)}),
            );
        }
        let response = gw
            .request("responses")
            .header("x-powercontext-conversation-id", conversation)
            .json(&json!({"model":"test-model","stream":false,"input":input}))
            .send()
            .await
            .unwrap();
        assert_eq!(response.status(), 200);
    }
    let requests = gw.peer.requests.lock().unwrap();
    assert!(requests[0].to_string().contains("memo-1"));
    assert!(requests[1].to_string().contains("memo-2"));
    assert_eq!(requests[2]["input"][0]["role"], "user");
    assert!(!requests[2].to_string().contains("memo-"));
    assert!(requests[3].to_string().contains("memo-2"));
    assert!(requests[4].to_string().contains("memo-3"));
    assert!(requests[5].to_string().contains("memo-4"));
    assert_eq!(gw.peer.prepares.load(Ordering::SeqCst), 4);
    assert_eq!(gw.peer.checks.load(Ordering::SeqCst), 0);
}

#[tokio::test]
async fn a_slow_startup_probe_keeps_the_listener_live_without_a_second_probe() {
    let gateway = Gateway::configured(Some(4096), "direct", "off", "off", true).await;
    assert!(!gateway.ready().await);
    assert_eq!(
        gateway
            .request("responses")
            .json(&json!({}))
            .send()
            .await
            .unwrap()
            .status(),
        503
    );
    assert!(gateway.peer.requests.lock().unwrap().is_empty());
    gateway
        .peer
        .wait_for_discovery
        .as_ref()
        .unwrap()
        .notify_one();
    timeout(Duration::from_secs(5), async {
        while !gateway.ready().await {
            sleep(Duration::from_millis(10)).await;
        }
    })
    .await
    .unwrap();
    assert_eq!(gateway.peer.discoveries.load(Ordering::SeqCst), 1);
    assert_eq!(gateway.peer.checks.load(Ordering::SeqCst), 0);
}

async fn read_terminal_before_eof(gw: &Gateway) {
    gw.peer.hold_eof.store(true, Ordering::SeqCst);
    let mut response = gw
        .request("responses")
        .json(&json!({"model":"test-model","input":"hello","stream":true}))
        .send()
        .await
        .unwrap();
    assert_eq!(response.status(), 200);
    gw.peer.finish.notify_one();
    let mut body = Vec::new();
    while !(body.ends_with(b"\n\n")
        && body
            .windows(b"response.completed".len())
            .any(|w| w == b"response.completed"))
    {
        body.extend_from_slice(&response.chunk().await.unwrap().unwrap());
    }
    drop(response);
}

async fn wait_for_writes(peer: &Peer, count: usize) {
    timeout(Duration::from_secs(5), async {
        while peer.writes.lock().unwrap().len() < count {
            sleep(Duration::from_millis(10)).await;
        }
    })
    .await
    .unwrap();
}

#[tokio::test]
async fn a_late_upstream_eof_cannot_reverse_two_delivered_turns() {
    let gw = Gateway::start(Some(4096)).await;
    read_terminal_before_eof(&gw).await;
    let second = gw
        .request("responses")
        .json(&json!({"model":"test-model", "input":[
            {"role":"user","content":"hello"},
            {"role":"assistant","content":"first"},
            {"role":"user","content":"second question"}
        ]}))
        .send()
        .await
        .unwrap();
    assert_eq!(second.status(), 200);
    assert_eq!(second.json::<Value>().await.unwrap()["status"], "completed");
    // The second reply is already available, even though Q1 has not reached EOF.
    assert!(gw.peer.writes.lock().unwrap().is_empty());
    gw.peer.eof.notify_one();
    wait_for_writes(&gw.peer, 1).await;
    gw.peer.accept.notify_one();
    wait_for_writes(&gw.peer, 2).await;
    gw.peer.accept.notify_one();
    let writes = gw.peer.writes.lock().unwrap();
    let first = &writes[0]["sources"][0]["content"];
    assert!(first.as_str().unwrap().contains("hello"));
    assert!(!first.as_str().unwrap().contains("second question"));
    assert!(writes[1]["sources"][0]["content"]
        .as_str()
        .unwrap()
        .contains("second question"));
}

#[tokio::test]
async fn distinct_headerless_histories_do_not_wait_for_each_others_capture() {
    for injection in ["on", "off"] {
        let gw = Gateway::configured(Some(4096), "direct", "off", injection, false).await;
        let submit = |input: Value| {
            gw.client
                .post(format!("{}/gateway/v1/responses", gw.base))
                .json(&json!({"model":"test-model","input":input}))
                .send()
        };
        let first = json!({"role":"user","content":"first question"});
        let response = submit(json!([first])).await.unwrap();
        assert_eq!(response.status(), 200);
        wait_for_writes(&gw.peer, 1).await;
        let continuation = submit(json!([
            first,
            {"role":"assistant","content":"first"},
            {"role":"user","content":"follow-up"}
        ]))
        .await
        .unwrap();
        assert_eq!(continuation.status(), 200);
        let other = submit(json!([{"role":"user","content":"separate question"}]))
            .await
            .unwrap();
        assert_eq!(other.status(), 200);
        // The follow-up waits for the first write. The other history can proceed.
        wait_for_writes(&gw.peer, 2).await;
        gw.peer.accept.notify_waiters();
        wait_for_writes(&gw.peer, 3).await;
        gw.peer.accept.notify_one();
        let writes = gw.peer.writes.lock().unwrap();
        for (index, expected) in ["first question", "separate question", "follow-up"]
            .into_iter()
            .enumerate()
        {
            let source = &writes[index]["sources"][0];
            assert!(source["content"].as_str().unwrap().contains(expected));
            assert!(source["metadata"].get("prefix_handle").is_none());
        }
    }
}

#[tokio::test]
async fn clean_http_eof_without_a_chat_terminal_keeps_usage_out_of_cache_hit_rates() {
    let gw = Gateway::start(Some(4096)).await;
    let wire = concat!(
        "data: {\"choices\":[{\"index\":0,\"delta\":{\"content\":\"partial\"}}]}\n\n",
        "data: {\"choices\":[],\"usage\":{\"prompt_tokens\":120,\"completion_tokens\":5,",
        "\"prompt_tokens_details\":{\"cached_tokens\":40}}}\n\n",
        "data: {\"choices\":[{\"index\":0,\"delta\":{},\"finish_reason\":\"stop\"}]}\n"
    );
    *gw.peer.chat_stream.lock().unwrap() = Some(wire.to_owned());
    let mut response = gw
        .request("chat/completions")
        .json(&json!({"model":"x","messages":[{"role":"user","content":"question"}],"stream":true}))
        .send()
        .await
        .unwrap();
    assert_eq!(response.status(), 200);
    let mut seen = 0;
    while seen < wire.len() {
        seen += response.chunk().await.unwrap().unwrap().len();
    }
    gw.peer.eof.notify_one();
    assert!(response.chunk().await.is_err());
    let metrics = gw
        .client
        .get(format!("{}/gateway/metrics", gw.base))
        .send()
        .await
        .unwrap()
        .text()
        .await
        .unwrap();
    assert!(metrics.contains(r#"provider_tokens_total{purpose="main",direction="cache_read"} 40"#));
    for name in [
        "cache_responses",
        "delivered_cache_responses",
        "provider_cache_responses",
    ] {
        for population in ["complete", "hit"] {
            assert!(
                !metrics.lines().any(|line| {
                    line.starts_with(&format!("powercontext_gateway_{name}_total{{"))
                        && line.contains(&format!(r#"population="{population}""#))
                        && line.ends_with(" 1")
                }),
                "{name}: {population}"
            );
        }
    }
    assert!(gw.peer.writes.lock().unwrap().is_empty());
}

#[tokio::test]
async fn a_missing_requested_chat_choice_is_incomplete_even_after_done() {
    let gw = Gateway::start(Some(4096)).await;
    let stream = concat!(
        "data: {\"choices\":[{\"index\":0,\"delta\":{\"content\":\"first\"},\"finish_reason\":\"stop\"}]}\n\n",
        "data: [DONE]\n\n"
    );
    for n in [2, 1] {
        *gw.peer.chat_stream.lock().unwrap() = Some(stream.to_owned());
        let mut response = gw.request("chat/completions")
            .json(&json!({"model":"x", "messages":[{"role":"user","content":"question"}], "stream":true,"n":n}))
            .send().await.unwrap();
        assert_eq!(response.status(), 200);
        let mut body = Vec::new();
        while body.len() < stream.len() {
            body.extend_from_slice(&response.chunk().await.unwrap().unwrap());
        }
        assert_eq!(body, stream.as_bytes());
        gw.peer.eof.notify_one();
        let result = response.chunk().await;
        if n == 2 {
            assert!(result.is_err());
            assert!(gw.peer.writes.lock().unwrap().is_empty());
        } else {
            assert!(result.unwrap().is_none());
        }
    }
    let requests = gw.peer.requests.lock().unwrap();
    assert_eq!(requests.len(), 2);
    assert_eq!(requests[0]["n"], 2);
    assert_eq!(requests[1]["n"], 1);
}

#[tokio::test]
async fn chat_capture_preserves_spoken_text_without_replaying_a_partial_answer() {
    let gw = Gateway::start(Some(4096)).await;
    let missing = concat!(
        r#"data: {"choices":[{"index":0,"delta":{"content":"partial","audio":{"data":"YWJj"}},"finish_reason":"stop"}]}"#,
        "\n\ndata: [DONE]\n\n"
    );
    let spoken = concat!(
        r#"data: {"choices":[{"index":0,"delta":{"content":"intro","audio":{"id":"a","transcript":"hello "}}}]}"#,
        "\n\n",
        r#"data: {"choices":[{"index":0,"delta":{"audio":{"data":"YWJj","transcript":"world"}},"finish_reason":"stop"}]}"#,
        "\n\n",
        r#"data: {"choices":[{"index":0,"delta":{"audio":{"expires_at":1924567890}}}]}"#,
        "\n\ndata: [DONE]\n\n"
    );
    let refusal = concat!(
        r#"data: {"choices":[{"index":0,"delta":{"content":"sorry","refusal":"cannot "}}]}"#,
        "\n\n",
        r#"data: {"choices":[{"index":0,"delta":{"refusal":"comply"},"finish_reason":"stop"}]}"#,
        "\n\ndata: [DONE]\n\n"
    );
    // Writes for this conversation are ordered. A partial write would appear
    // before the complete answer and block it until explicitly acknowledged.
    for (question, stream) in [("first", missing), ("second", spoken), ("third", refusal)] {
        *gw.peer.chat_stream.lock().unwrap() = Some(stream.to_owned());
        let response = gw
            .request("chat/completions")
            .header("x-powercontext-conversation-id", "audio")
            .json(
                &json!({"model":"x","messages":[{"role":"user","content":question}],"stream":true}),
            )
            .send()
            .await
            .unwrap();
        assert_eq!(response.status(), 200);
        gw.peer.eof.notify_one();
        assert_eq!(response.bytes().await.unwrap().as_ref(), stream.as_bytes());
    }
    for (index, expected) in ["intro\nhello world", "sorry\ncannot comply"]
        .iter()
        .enumerate()
    {
        wait_for_writes(&gw.peer, index + 1).await;
        let writes = gw.peer.writes.lock().unwrap();
        let source = &writes[index]["sources"][0];
        let content: Value = serde_json::from_str(source["content"].as_str().unwrap()).unwrap();
        assert_eq!(content["assistant"], *expected);
        assert_eq!(
            source["metadata"]["powercontext_capture_coverage"]["status"],
            "complete"
        );
        assert!(source["metadata"].get("prefix_handle").is_none());
        gw.peer.accept.notify_one();
    }
}
