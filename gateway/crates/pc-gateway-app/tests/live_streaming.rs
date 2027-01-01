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

//! Forwarding a streamed Chat reply while it arrives, through the actual binary, a loopback Core
//! and a provider whose response body the test writes step by step.

use axum::{extract::State, routing::post, Json, Router};
use serde_json::{json, Value};
use std::{
    process::{Child, Command, Stdio},
    sync::{
        atomic::{AtomicUsize, Ordering},
        Arc, Mutex,
    },
    time::Duration,
};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    sync::mpsc,
};

#[path = "support/gateway_process.rs"]
mod gateway_process;
use gateway_process::GatewayFiles;

const ROLE: &str = "data: {\"choices\":[{\"index\":0,\"delta\":{\"role\":\"assistant\"}}]}\n\n";
const TEXT: &str = "data: {\"choices\":[{\"index\":0,\"delta\":{\"content\":\"forwarded\"}}]}\n\n";
const STOP: &str =
    "data: {\"choices\":[{\"index\":0,\"delta\":{},\"finish_reason\":\"stop\"}]}\n\n";
const DONE: &str = "data: [DONE]\n\n";

/// What the provider does next with the one response it is writing.
enum Step {
    Head(u16, &'static str),
    Chunk(&'static str),
    End,
    Abort,
}

/// The auxiliary model's answer to the recall question the gateway asks before a follow-up turn.
const RECALL_QUERY: &str = "what the earlier turn settled";

struct Core {
    early_release: bool,
    capture_delay: Duration,
    /// The provider endpoint this Core approves, when it is the one that names the destination.
    target: Option<String>,
    checks: Mutex<Vec<Value>>,
    prepares: Mutex<Vec<Value>>,
    captures: Mutex<Vec<Value>>,
}

async fn check(State(core): State<Arc<Core>>, Json(request): Json<Value>) -> Json<Value> {
    let phase = request["phase"].as_str().unwrap().to_owned();
    core.checks.lock().unwrap().push(request);
    let mut verdict = json!({
        "schema": "powercontext.context-check.v1", "phase": phase, "decision": "allow",
        "reason_codes": [], "coverage": {"profile": "text-and-tools.v1", "complete": true},
        "policy_version": "test", "valid_until": "2999-01-01T00:00:00Z",
        "binding": format!("test-{phase}")
    });
    if phase == "before_send" {
        if core.early_release {
            verdict["early_release"] = json!(true);
        }
        if let Some(target) = &core.target {
            verdict["target_endpoint"] = json!(target);
            verdict["target_protocol"] = json!("openai-chat");
        }
    }
    Json(verdict)
}

async fn prepare(State(core): State<Arc<Core>>, Json(request): Json<Value>) -> Json<Value> {
    core.prepares.lock().unwrap().push(request);
    let content = "Recalled for the follow-up";
    Json(json!({
        "schema": "powercontext.prepared-context-with-reuse.v1",
        "context": {"schema": "powercontext.prepared-context.v1", "status": "ready",
            "content": content, "content_bytes": content.len()},
        "reuse": {"schema": "powercontext.context-reuse.v1",
            "expires_at": "2999-01-01T00:00:00Z", "binding": "test-reuse"}
    }))
}

/// Read one HTTP request from a provider connection and return its JSON body.
async fn model_request(socket: &mut tokio::net::TcpStream) -> Value {
    let mut request = Vec::new();
    let mut buffer = [0; 8192];
    loop {
        let read = socket.read(&mut buffer).await.unwrap();
        request.extend_from_slice(&buffer[..read]);
        let text = String::from_utf8_lossy(&request);
        let Some(head) = text.find("\r\n\r\n") else {
            continue;
        };
        let length: usize = text[..head]
            .lines()
            .find_map(|line| {
                line.to_ascii_lowercase()
                    .strip_prefix("content-length:")?
                    .trim()
                    .parse()
                    .ok()
            })
            .unwrap();
        if request.len() >= head + 4 + length {
            return serde_json::from_slice(&request[head + 4..head + 4 + length]).unwrap();
        }
    }
}

async fn capture(State(core): State<Arc<Core>>, Json(request): Json<Value>) -> Json<Value> {
    tokio::time::sleep(core.capture_delay).await;
    core.captures.lock().unwrap().push(request);
    Json(json!({}))
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum Route {
    Legacy,
    Named,
    CoreBound,
}

struct Gateway {
    child: Child,
    servers: Vec<tokio::task::JoinHandle<()>>,
    core: Arc<Core>,
    provider: mpsc::UnboundedSender<Step>,
    /// The model requests the provider received, in order.
    sent: Arc<Mutex<Vec<Value>>>,
    /// Connections made to the upstream URL in the gateway's own configuration when Core names the target.
    unapproved: Arc<AtomicUsize>,
    client: reqwest::Client,
    base: String,
    files: GatewayFiles,
    route: Route,
}

impl Drop for Gateway {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
        for server in &self.servers {
            server.abort();
        }
    }
}

impl Gateway {
    async fn start(early_release: bool, enforcing: bool, capture_delay: Duration) -> Self {
        Self::start_as(early_release, enforcing, capture_delay, Route::Legacy).await
    }

    /// The named route selects a non-default channel. With a Core-bound route, Core names the
    /// provider endpoint for every send and the gateway asks the model a recall question before
    /// the turn; the locally configured URL leads elsewhere.
    async fn start_as(
        early_release: bool,
        enforcing: bool,
        capture_delay: Duration,
        route: Route,
    ) -> Self {
        Self::start_with_env(early_release, enforcing, capture_delay, route, &[]).await
    }

    async fn start_with_env(
        early_release: bool,
        enforcing: bool,
        capture_delay: Duration,
        route: Route,
        env: &[(&str, &str)],
    ) -> Self {
        let follow_up_on_bound_target = route == Route::CoreBound;
        let provider_listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let provider_url = format!(
            "http://{}/v1/chat/completions",
            provider_listener.local_addr().unwrap()
        );
        let core = Arc::new(Core {
            early_release,
            capture_delay,
            target: follow_up_on_bound_target.then(|| provider_url.clone()),
            checks: Mutex::default(),
            prepares: Mutex::default(),
            captures: Mutex::default(),
        });
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let core_base = format!("http://{}", listener.local_addr().unwrap());
        let router = Router::new()
            .route(
                "/v1/access/me",
                axum::routing::get(|| async {
                    Json(json!({"principal": {"type": "service", "id": "live-streaming-test"},
                        "mode": "enforced",
                        "resource_kinds": [], "provider_capabilities": [], "artifact_families": []}))
                }),
            )
            .route("/v1/context/check", post(check))
            .route("/v1/context/prepare", post(prepare))
            .route("/v1/sources/content/batch", post(capture))
            .route(
                "/v1/capabilities",
                axum::routing::get(move || async move {
                    Json(json!({"context_protection": {
                        "check_versions": if follow_up_on_bound_target {
                            vec!["powercontext.context-check.v1", "powercontext.context-target.v1"]
                        } else {
                            vec!["powercontext.context-check.v1"]
                        },
                        "payload_versions": ["powercontext.model-json-payload.v1"],
                        "reuse_versions": [], "reuse_families": [], "enforcing": enforcing,
                        "limits": {"payload_bytes": 1_048_576, "binding_bytes": 8192,
                            "prepared_contexts": 16, "dependencies": 256,
                            "send_seconds": 60, "correlate_seconds": 300, "capture_batch_sources": 128}
                    }}))
                }),
            )
            .with_state(core.clone());
        let core_server = tokio::spawn(async move { axum::serve(listener, router).await.unwrap() });

        // The provider answers the turn's request, writing exactly the steps the test sends, when it sends
        // them. The recall question that precedes a follow-up turn is answered at once on its own connection.
        let sent = Arc::new(Mutex::new(Vec::new()));
        let received = sent.clone();
        let (provider, mut steps) = mpsc::unbounded_channel();
        let provider_server = tokio::spawn(async move {
            if follow_up_on_bound_target {
                let (mut socket, _) = provider_listener.accept().await.unwrap();
                let request = model_request(&mut socket).await;
                received.lock().unwrap().push(request);
                let decision = json!({"recall": true, "query": RECALL_QUERY}).to_string();
                let body = json!({
                    "id": "chatcmpl-test", "object": "chat.completion",
                    "choices": [{"index": 0, "finish_reason": "stop",
                        "message": {"role": "assistant", "content": decision}}]
                })
                .to_string();
                socket
                    .write_all(
                        format!(
                            "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                            body.len()
                        )
                        .as_bytes(),
                    )
                    .await
                    .unwrap();
            }
            let (mut socket, _) = provider_listener.accept().await.unwrap();
            let request = model_request(&mut socket).await;
            received.lock().unwrap().push(request);
            while let Some(step) = steps.recv().await {
                let written = match step {
                    Step::Head(status, content_type) => socket
                        .write_all(
                            format!(
                                "HTTP/1.1 {status} OK\r\nContent-Type: {content_type}\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n"
                            )
                            .as_bytes(),
                        )
                        .await,
                    Step::Chunk(text) => socket
                        .write_all(format!("{:x}\r\n{text}\r\n", text.len()).as_bytes())
                        .await,
                    Step::End => socket.write_all(b"0\r\n\r\n").await,
                    Step::Abort => return,
                };
                // A gateway that stopped the call has closed this connection.
                if written.is_err() {
                    return;
                }
            }
        });

        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let unused_url = format!(
            "http://{}/v1/chat/completions",
            listener.local_addr().unwrap()
        );
        let unapproved = Arc::new(AtomicUsize::new(0));
        let connections = unapproved.clone();
        let unapproved_server = tokio::spawn(async move {
            while listener.accept().await.is_ok() {
                connections.fetch_add(1, Ordering::SeqCst);
            }
        });

        let client = reqwest::Client::builder()
            .no_proxy()
            .timeout(Duration::from_secs(10))
            .build()
            .unwrap();
        let files = GatewayFiles::new();
        let mut command = Command::new(env!("CARGO_BIN_EXE_pc-gateway"));
        command
            .env_clear()
            .envs(env.iter().copied())
            .env("PC_GATEWAY_CORE_BASE", &core_base)
            .env(
                "PC_GATEWAY_UPSTREAM_URL_CHAT",
                if route == Route::Legacy {
                    &provider_url
                } else {
                    &unused_url
                },
            )
            .env("PC_GATEWAY_UPSTREAM_API_KEY", "provider-test-key")
            .env("PC_GATEWAY_API_KEY", "gateway-test-key")
            .env(
                "PC_GATEWAY_INJECTION",
                if follow_up_on_bound_target {
                    "on"
                } else {
                    "off"
                },
            )
            .envs(
                follow_up_on_bound_target
                    .then_some([
                        ("PC_GATEWAY_CORE_TOKEN", "core-test-key"),
                        ("PC_GATEWAY_TARGET_BINDING", "required"),
                        ("PC_GATEWAY_CONTEXT_DISAMBIGUATION", "on"),
                    ])
                    .into_iter()
                    .flatten(),
            )
            .env("PC_GATEWAY_STEERING", "off")
            .env("PC_GATEWAY_PREFIX_EXTRACTION", "off")
            .env("PC_GATEWAY_SEDIMENT", "on");
        if route == Route::Named {
            command
                .env(
                    "PC_GATEWAY_CHANNELS",
                    json!([
                        {
                            "id": "default",
                            "profile": "default-profile",
                            "upstream_url_chat": unused_url,
                            "upstream_api_key": "default-test-key"
                        },
                        {
                            "id": "selected",
                            "profile": "selected-profile",
                            "upstream_url_chat": provider_url,
                            "upstream_api_key": "selected-test-key",
                            "models": {"test-model": "selected-model"}
                        }
                    ])
                    .to_string(),
                )
                .env("PC_GATEWAY_DEFAULT_CHANNEL", "default");
        }
        files.configure(&mut command);
        command.stdout(Stdio::from(
            std::fs::File::create(files.path().join("stdout.jsonl")).unwrap(),
        ));
        let mut gateway = Self {
            child: command.spawn().unwrap(),
            servers: vec![core_server, provider_server, unapproved_server],
            core,
            provider,
            sent,
            unapproved,
            client,
            base: String::new(),
            files,
            route,
        };
        let address = tokio::time::timeout(Duration::from_secs(10), async {
            loop {
                if let Some(address) = gateway.files.bound_address(&mut gateway.child) {
                    let probe = gateway
                        .client
                        .get(format!("http://{address}/healthz"))
                        .timeout(Duration::from_millis(250))
                        .send()
                        .await;
                    if probe.is_ok_and(|response| response.status().is_success()) {
                        break address;
                    }
                }
                tokio::time::sleep(Duration::from_millis(20)).await;
            }
        })
        .await
        .unwrap_or_else(|_| panic!("Gateway startup timed out:\n{}", gateway.files.read_log()));
        gateway.base = format!("http://{address}/gateway/v1");
        gateway
    }

    fn provide(&self, steps: impl IntoIterator<Item = Step>) {
        for step in steps {
            self.provider.send(step).unwrap();
        }
    }

    /// Send one streamed Chat turn; resolves when the gateway answers with response headers.
    fn turn(&self) -> tokio::task::JoinHandle<reqwest::Response> {
        let request = self.turn_request();
        tokio::spawn(async move { request.send().await.unwrap() })
    }

    fn turn_request(&self) -> reqwest::RequestBuilder {
        let request = self
            .client
            .post(format!("{}/chat/completions", self.base))
            .bearer_auth("gateway-test-key")
            .header("X-PowerContext-Conversation-ID", "live-streaming-test")
            .json(&json!({
                "model": "test-model", "stream": true,
                "messages": [{"role": "user", "content": "say something"}]
            }));
        if self.route == Route::Named {
            request.header("X-PowerContext-Channel", "selected")
        } else {
            request
        }
    }

    fn captures(&self) -> usize {
        self.core.captures.lock().unwrap().len()
    }

    fn release_checks(&self) -> usize {
        let checks = self.core.checks.lock().unwrap();
        checks
            .iter()
            .filter(|check| check["phase"] == "before_release")
            .count()
    }

    /// The exported record of the only call this gateway served.
    async fn call(&self) -> Value {
        self.call_within(Duration::from_secs(5)).await
    }

    async fn call_within(&self, limit: Duration) -> Value {
        within(limit, "the call record is exported", || {
            let log = std::fs::read_to_string(self.files.path().join("stdout.jsonl")).unwrap();
            log.lines()
                .filter_map(|line| serde_json::from_str::<Value>(line).ok())
                .find(|record| record["event"] == "call")
                .map(|record| record["evidence"].clone())
        })
        .await
    }
}

async fn eventually<T>(what: &str, probe: impl FnMut() -> Option<T>) -> T {
    within(Duration::from_secs(5), what, probe).await
}

async fn within<T>(limit: Duration, what: &str, mut probe: impl FnMut() -> Option<T>) -> T {
    let deadline = std::time::Instant::now() + limit;
    loop {
        if let Some(found) = probe() {
            return found;
        }
        assert!(std::time::Instant::now() < deadline, "timed out: {what}");
        tokio::time::sleep(Duration::from_millis(20)).await;
    }
}

/// Read body chunks until the text received so far ends with `end`.
async fn read_through(response: &mut reqwest::Response, received: &mut String, end: &str) {
    while !received.ends_with(end) {
        let chunk = tokio::time::timeout(Duration::from_secs(5), response.chunk())
            .await
            .unwrap_or_else(|_| panic!("no further body after {received:?}"))
            .unwrap()
            .unwrap_or_else(|| panic!("body ended after {received:?}"));
        received.push_str(std::str::from_utf8(&chunk).unwrap());
    }
}

#[tokio::test]
async fn the_selected_channel_reaches_the_client_before_the_provider_finishes() {
    let gateway = Gateway::start_as(true, false, Duration::ZERO, Route::Named).await;
    let turn = gateway.turn();
    gateway.provide([
        Step::Head(200, "text/event-stream; charset=utf-8"),
        Step::Chunk(ROLE),
        Step::Chunk(TEXT),
    ]);
    let mut response = turn.await.unwrap();
    assert_eq!(response.status(), 200);
    assert_eq!(
        response.headers()["content-type"],
        "text/event-stream; charset=utf-8"
    );
    let mut received = String::new();
    read_through(&mut response, &mut received, TEXT).await;
    // The provider has not finished: nothing can have been checked for release or captured yet.
    assert_eq!(gateway.release_checks(), 0);
    assert_eq!(gateway.captures(), 0);

    gateway.provide([Step::Chunk(STOP), Step::Chunk(DONE), Step::End]);
    read_through(&mut response, &mut received, DONE).await;
    assert!(response.chunk().await.unwrap().is_none());
    assert_eq!(received, [ROLE, TEXT, STOP, DONE].concat());

    eventually("the turn is captured", || {
        (gateway.captures() == 1).then_some(())
    })
    .await;
    assert_eq!(gateway.unapproved.load(Ordering::SeqCst), 0);
    let sent = gateway.sent.lock().unwrap().clone();
    assert_eq!(sent.len(), 1);
    assert_eq!(sent[0]["model"], "selected-model");
    {
        let checks = gateway.core.checks.lock().unwrap();
        assert_eq!(checks.len(), 2);
        assert_eq!(checks[0]["phase"], "before_send");
        assert_eq!(checks[1]["phase"], "before_release");
        assert_eq!(checks[1]["request_binding"], "test-before_send");
        for check in checks.iter() {
            assert_eq!(check["target_profile"], "selected-profile");
        }
    }
    let captured = gateway.core.captures.lock().unwrap()[0]["sources"][0].clone();
    assert_eq!(captured["metadata"]["target_profile"], "selected-profile");
    let content = captured["content"].as_str().unwrap();
    assert!(content.contains("say something") && content.contains("forwarded"));
    let call = gateway.call().await;
    assert_eq!(call["early_release"], true);
    assert_eq!(call["terminal"], "release_authorized");
}

#[tokio::test]
async fn nothing_is_released_early_without_the_permission_or_when_the_gateway_enforces_checks() {
    for (early_release, enforcing) in [(false, false), (true, true)] {
        let gateway =
            Gateway::start_as(early_release, enforcing, Duration::ZERO, Route::Named).await;
        let mut turn = gateway.turn();
        gateway.provide([
            Step::Head(200, "text/event-stream"),
            Step::Chunk(ROLE),
            Step::Chunk(TEXT),
        ]);
        assert!(
            tokio::time::timeout(Duration::from_millis(400), &mut turn)
                .await
                .is_err(),
            "response started before the reply was complete ({early_release}, {enforcing})"
        );
        gateway.provide([Step::Chunk(STOP), Step::Chunk(DONE), Step::End]);
        let response = turn.await.unwrap();
        assert_eq!(response.status(), 200);
        assert_eq!(
            response.text().await.unwrap(),
            [ROLE, TEXT, STOP, DONE].concat()
        );
        assert_eq!(gateway.release_checks(), 1);
        assert_eq!(gateway.captures(), 1);
        assert_eq!(gateway.call().await["early_release"], false);
    }
}

#[tokio::test]
async fn a_client_that_closes_at_the_end_of_the_reply_still_has_its_turn_captured() {
    // Capture is slow enough that the client is certainly gone while it runs.
    let gateway = Gateway::start(true, false, Duration::from_millis(300)).await;
    let turn = gateway.turn();
    // The provider keeps its response open after the protocol end, as providers do for a moment.
    gateway.provide([
        Step::Head(200, "text/event-stream"),
        Step::Chunk(ROLE),
        Step::Chunk(TEXT),
        Step::Chunk(STOP),
        // The last event carries a comment line, as a proxy's keep-alive would add.
        Step::Chunk(": keep-alive while the provider finishes\n"),
        Step::Chunk(DONE),
    ]);
    let mut response = turn.await.unwrap();
    let mut received = String::new();
    read_through(&mut response, &mut received, DONE).await;
    drop(response);
    tokio::time::sleep(Duration::from_millis(100)).await;
    assert_eq!(gateway.captures(), 0);

    gateway.provide([Step::End]);
    eventually("the turn is captured", || {
        (gateway.captures() == 1).then_some(())
    })
    .await;
    let call = gateway.call().await;
    assert_eq!(call["terminal"], "release_authorized");
    assert!(call["interruption"].is_null());
}

#[tokio::test]
async fn a_follow_up_turn_on_a_core_bound_target_is_forwarded_live_and_captured() {
    let gateway =
        Gateway::start_as(true, false, Duration::from_millis(300), Route::CoreBound).await;
    let turn = gateway.turn();
    gateway.provide([
        Step::Head(200, "text/event-stream"),
        Step::Chunk(ROLE),
        Step::Chunk(TEXT),
        Step::Chunk(STOP),
        Step::Chunk(DONE),
    ]);
    let mut response = turn.await.unwrap();
    assert_eq!(response.status(), 200);
    let mut received = String::new();
    read_through(&mut response, &mut received, DONE).await;
    drop(response);
    // The client received the turn's reply and nothing of the answer to the recall question.
    assert_eq!(received, [ROLE, TEXT, STOP, DONE].concat());
    tokio::time::sleep(Duration::from_millis(100)).await;
    assert_eq!(gateway.captures(), 0);

    gateway.provide([Step::End]);
    eventually("the turn is captured", || {
        (gateway.captures() == 1).then_some(())
    })
    .await;

    // Both model requests went to the endpoint Core approved; the configured upstream URL was never used.
    let sent = gateway.sent.lock().unwrap().clone();
    assert_eq!(sent.len(), 2);
    assert_eq!(sent[0]["stream"], false);
    assert!(sent[0]["messages"]
        .to_string()
        .contains("persistent memory"));
    assert_eq!(sent[1]["stream"], true);
    assert!(sent[1]["messages"]
        .to_string()
        .contains("Recalled for the follow-up"));
    assert_eq!(gateway.unapproved.load(Ordering::SeqCst), 0);
    let prepares = gateway.core.prepares.lock().unwrap().clone();
    assert_eq!(prepares.len(), 1);
    assert_eq!(prepares[0]["query"], RECALL_QUERY);

    let calls = eventually("both call records are exported", || {
        let log = std::fs::read_to_string(gateway.files.path().join("stdout.jsonl")).unwrap();
        let calls: Vec<Value> = log
            .lines()
            .filter_map(|line| serde_json::from_str::<Value>(line).ok())
            .filter(|record| record["event"] == "call")
            .map(|record| record["evidence"].clone())
            .collect();
        (calls.len() == 2).then_some(calls)
    })
    .await;
    let (question, turn): (Vec<_>, Vec<_>) =
        calls.iter().partition(|call| call["internal"] == true);
    assert_eq!((question.len(), turn.len()), (1, 1));
    assert_eq!(question[0]["early_release"], false);
    assert_eq!(turn[0]["early_release"], true);
    assert_eq!(turn[0]["terminal"], "release_authorized");
    assert!(turn[0]["interruption"].is_null());
    // The answer to the recall question was checked for release like any model reply, and never captured.
    assert_eq!(gateway.release_checks(), 2);
    assert_eq!(gateway.captures(), 1);
}

#[tokio::test]
async fn a_reply_too_large_to_capture_still_ends_at_its_protocol_end() {
    let gateway = Gateway::start(true, false, Duration::ZERO).await;
    let turn = gateway.turn();
    // One event larger than the gateway's response buffer.
    let large: &'static str = Box::leak(
        format!(
            "data: {{\"choices\":[{{\"index\":0,\"delta\":{{\"content\":\"{}\"}}}}]}}\n\n",
            "x".repeat(2 * 1024 * 1024)
        )
        .into_boxed_str(),
    );
    gateway.provide([
        Step::Head(200, "text/event-stream"),
        Step::Chunk(ROLE),
        Step::Chunk(large),
        Step::Chunk(STOP),
        Step::Chunk(DONE),
    ]);
    let mut response = turn.await.unwrap();
    let mut received = String::new();
    read_through(&mut response, &mut received, DONE).await;
    assert_eq!(received, [ROLE, large, STOP, DONE].concat());
    drop(response);
    tokio::time::sleep(Duration::from_millis(100)).await;

    // The client left after the protocol end, so the call ends as an uncaptured reply, not a cancellation.
    gateway.provide([Step::End]);
    let call = gateway.call().await;
    assert_eq!(call["terminal"], "withheld");
    assert!(call["interruption"].is_null());
    assert_eq!(gateway.captures(), 0);
}

#[tokio::test]
async fn a_capture_that_hangs_delays_neither_the_reply_nor_the_end_of_the_call() {
    // Core never finishes storing the turn.
    let gateway = Gateway::start(true, false, Duration::from_secs(120)).await;
    let turn = gateway.turn();
    gateway.provide([
        Step::Head(200, "text/event-stream"),
        Step::Chunk(ROLE),
        Step::Chunk(TEXT),
        Step::Chunk(STOP),
        Step::Chunk(DONE),
        Step::End,
    ]);
    let sent = std::time::Instant::now();
    let response = turn.await.unwrap();
    assert_eq!(
        response.text().await.unwrap(),
        [ROLE, TEXT, STOP, DONE].concat()
    );
    assert!(sent.elapsed() < Duration::from_secs(3));
    // The work left after the reply is bounded: the call ends although the capture never returned.
    let call = gateway.call_within(Duration::from_secs(20)).await;
    assert_eq!(call["sending"], "response_received");
    assert_eq!(call["early_release"], true);
    assert_eq!(gateway.captures(), 0);
}

#[tokio::test]
async fn a_client_that_leaves_during_the_reply_cancels_the_call() {
    let gateway = Gateway::start_as(true, false, Duration::ZERO, Route::Named).await;
    let turn = gateway.turn();
    gateway.provide([
        Step::Head(200, "text/event-stream"),
        Step::Chunk(ROLE),
        Step::Chunk(TEXT),
    ]);
    let mut response = turn.await.unwrap();
    let mut received = String::new();
    read_through(&mut response, &mut received, TEXT).await;
    drop(response);

    let call = gateway.call().await;
    assert_eq!(call["terminal"], json!({"stopped": "request_cancelled"}));
    assert_eq!(call["early_release"], true);
    gateway.provide([Step::Chunk(STOP), Step::Chunk(DONE), Step::End]);
    tokio::time::sleep(Duration::from_millis(200)).await;
    assert_eq!(gateway.release_checks(), 0);
    assert_eq!(gateway.captures(), 0);
}

#[tokio::test]
async fn a_provider_that_stops_during_the_reply_fails_the_client_stream() {
    let gateway = Gateway::start(true, false, Duration::ZERO).await;
    let turn = gateway.turn();
    gateway.provide([
        Step::Head(200, "text/event-stream"),
        Step::Chunk(ROLE),
        Step::Chunk(TEXT),
    ]);
    let mut response = turn.await.unwrap();
    let mut received = String::new();
    read_through(&mut response, &mut received, TEXT).await;

    gateway.provide([Step::Abort]);
    // The stream must not end cleanly: a client would take the partial reply for the whole one.
    let rest = tokio::time::timeout(Duration::from_secs(5), async {
        loop {
            match response.chunk().await {
                Ok(Some(_)) => continue,
                other => break other,
            }
        }
    })
    .await
    .unwrap();
    assert!(rest.is_err(), "partial reply ended as a complete body");
    let call = gateway.call().await;
    assert_ne!(call["terminal"], "release_authorized");
    assert_eq!(gateway.captures(), 0);
}

#[tokio::test]
async fn a_provider_error_is_returned_whole_even_when_early_release_is_permitted() {
    let gateway = Gateway::start(true, false, Duration::ZERO).await;
    let turn = gateway.turn();
    gateway.provide([
        Step::Head(429, "application/json"),
        Step::Chunk("{\"error\":{\"message\":\"slow down\"}}"),
        Step::End,
    ]);
    let response = turn.await.unwrap();
    assert_eq!(response.status(), 429);
    assert_eq!(
        response.text().await.unwrap(),
        "{\"error\":{\"message\":\"slow down\"}}"
    );
    assert_eq!(gateway.release_checks(), 1);
    assert_eq!(gateway.captures(), 0);
    assert_eq!(gateway.call().await["early_release"], false);
}

#[tokio::test]
async fn upstream_timeout_applies_to_a_stalled_body_before_managed_release() {
    let gateway = Gateway::start_with_env(
        false,
        true,
        Duration::ZERO,
        Route::Legacy,
        &[
            ("PC_GATEWAY_UPSTREAM_TIMEOUT_SECONDS", "1"),
            ("PC_GATEWAY_REQUEST_TIMEOUT_SECONDS", "30"),
        ],
    )
    .await;
    let turn = gateway.turn();
    gateway.provide([Step::Head(200, "text/event-stream"), Step::Chunk(ROLE)]);
    let response = turn.await.unwrap();
    assert_eq!(response.status(), 502);
    assert_eq!(gateway.release_checks(), 0);
    assert_eq!(gateway.captures(), 0);
    assert_eq!(gateway.sent.lock().unwrap().len(), 1);
}

#[tokio::test]
async fn managed_deadline_cancels_a_longer_upstream_wait() {
    let gateway = Gateway::start_with_env(
        false,
        true,
        Duration::ZERO,
        Route::Legacy,
        &[
            ("PC_GATEWAY_UPSTREAM_TIMEOUT_SECONDS", "30"),
            ("PC_GATEWAY_REQUEST_TIMEOUT_SECONDS", "1"),
        ],
    )
    .await;
    gateway.provide([Step::Head(200, "text/event-stream"), Step::Chunk(ROLE)]);
    let result = tokio::time::timeout(Duration::from_secs(5), gateway.turn_request().send())
        .await
        .expect("the managed deadline must interrupt the upstream wait");
    // The connection deadline can close the socket before the error response is written.
    match result {
        Ok(response) => assert_eq!(response.status(), 504),
        Err(error) => assert!(error.is_request() && !error.is_timeout(), "{error}"),
    }
    assert_eq!(gateway.release_checks(), 0);
    assert_eq!(gateway.captures(), 0);
    assert_eq!(gateway.sent.lock().unwrap().len(), 1);
}
