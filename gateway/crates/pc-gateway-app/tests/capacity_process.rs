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

//! Spawn the actual gateway against controlled Core/provider HTTP receivers.
//! These tests establish gateway behavior, not real Core/provider acceptance.
use axum::{
    body::Body,
    extract::State,
    http::StatusCode,
    routing::{get, post},
    Json, Router,
};
use bytes::Bytes;
use pc_gateway_types::CONTEXT_CHECK_BODY_LIMIT;
use serde_json::{json, Value};
use std::{
    collections::VecDeque,
    convert::Infallible,
    io::BufRead,
    pin::Pin,
    process::{Child, Command, Stdio},
    sync::{
        atomic::{AtomicUsize, Ordering},
        Arc, Mutex,
    },
    task::{Context, Poll},
    time::Duration,
};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    net::{TcpListener, TcpStream},
};

fn capabilities(limit: Value) -> Value {
    json!({"context_protection": {
        "check_versions": ["powercontext.context-check.v1"],
        "payload_versions": ["powercontext.model-json-payload.v1"],
        "reuse_versions": [], "reuse_families": [], "enforcing": true,
        "limits": {"payload_bytes": limit, "binding_bytes": 8192, "prepared_contexts": 16,
            "dependencies": 256, "send_seconds": 60, "correlate_seconds": 300}
    }})
}

struct Receiver {
    caps: Value,
    check_limit: AtomicUsize,
    sends: AtomicUsize,
    checked: Mutex<Vec<String>>,
    response_bytes: AtomicUsize,
    response_body: Mutex<Option<Vec<u8>>>,
    send_rejection: Mutex<Option<(u16, Value)>>,
    release_rejection: Mutex<Option<(u16, Value)>>,
    release_checks: AtomicUsize,
    epoch_steps: Mutex<Vec<String>>,
    chunked_response: bool,
    fallback_seen: Mutex<Vec<(usize, bool)>>,
}

async fn check(
    State(state): State<Arc<Receiver>>,
    Json(request): Json<Value>,
) -> (StatusCode, Json<Value>) {
    let body = request["payload"]["body"].as_str().unwrap();
    if request["phase"] == "before_send" {
        state.checked.lock().unwrap().push(body.into());
        if let Some((status, error)) = state.send_rejection.lock().unwrap().clone() {
            return (StatusCode::from_u16(status).unwrap(), Json(error));
        }
        if body.len() > state.check_limit.load(Ordering::SeqCst) {
            return (
                StatusCode::PAYLOAD_TOO_LARGE,
                Json(json!({"error": "context-check-too-large"})),
            );
        }
    } else if request["phase"] == "before_release" {
        state.release_checks.fetch_add(1, Ordering::SeqCst);
        if let Some((status, error)) = state.release_rejection.lock().unwrap().clone() {
            return (StatusCode::from_u16(status).unwrap(), Json(error));
        }
    }
    (
        StatusCode::OK,
        Json(json!({
            "schema": "powercontext.context-check.v1", "phase": request["phase"],
            "decision": "allow", "reason_codes": [], "coverage": {"profile": "test", "complete": true},
            "policy_version": "test", "valid_until": "2999-01-01T00:00:00Z", "binding": "test-binding"
        })),
    )
}

async fn epoch_resolve() -> Json<Value> {
    Json(json!({
        "handle": "capacity-epoch",
        "version": 1,
        "execution_state": "idle",
        "compatibility": json!(["openai-chat", "chat", "test", "epoch-v1"]).to_string()
    }))
}

async fn epoch_acquire(Json(command): Json<Value>) -> Json<Value> {
    Json(json!({
        "handle": command["handle"],
        "version": command["version"].as_u64().unwrap() + 1,
        "process_generation": command["generation"],
        "owner": command["owner"]
    }))
}

async fn advance_epoch(
    State(state): State<Arc<Receiver>>,
    Json(request): Json<Value>,
) -> StatusCode {
    state
        .epoch_steps
        .lock()
        .unwrap()
        .push(request["step"].as_str().unwrap().to_owned());
    StatusCode::NO_CONTENT
}

struct Chunks(VecDeque<Bytes>);
impl http_body::Body for Chunks {
    type Data = Bytes;
    type Error = Infallible;
    fn poll_frame(
        mut self: Pin<&mut Self>,
        _: &mut Context<'_>,
    ) -> Poll<Option<Result<http_body::Frame<Bytes>, Infallible>>> {
        Poll::Ready(self.0.pop_front().map(|b| Ok(http_body::Frame::data(b))))
    }
}

async fn provider(State(state): State<Arc<Receiver>>, body: Bytes) -> axum::response::Response {
    state.sends.fetch_add(1, Ordering::SeqCst);
    assert!(state
        .checked
        .lock()
        .unwrap()
        .iter()
        .any(|checked| checked.as_bytes() == body));
    let size = state.response_bytes.load(Ordering::SeqCst);
    let body = if let Some(body) = state.response_body.lock().unwrap().clone() {
        body
    } else if size == 0 {
        b"{\"ok\":true}".to_vec()
    } else {
        let mut body = vec![b'x'; size];
        let marker = b"SYNTHETIC_CAPACITY_RESPONSE_SECRET";
        if body.len() >= marker.len() {
            body[..marker.len()].copy_from_slice(marker);
        }
        body
    };
    let body = if state.chunked_response {
        Body::new(Chunks(
            body.chunks(4096).map(Bytes::copy_from_slice).collect(),
        ))
    } else {
        Body::from(body)
    };
    axum::response::Response::builder()
        .header("content-type", "application/json")
        .body(body)
        .unwrap()
}

#[path = "support/gateway_process.rs"]
mod gateway_process;
use gateway_process::GatewayFiles;

struct Gateway {
    process: Child,
    files: GatewayFiles,
    evidence: Arc<Mutex<Vec<Value>>>,
    evidence_reader: Option<std::thread::JoinHandle<()>>,
    server: tokio::task::JoinHandle<()>,
    state: Arc<Receiver>,
    base: String,
    steering: Option<std::path::PathBuf>,
    uds: Option<(tokio::task::JoinHandle<()>, std::path::PathBuf)>,
}
impl Drop for Gateway {
    fn drop(&mut self) {
        let _ = self.process.kill();
        let _ = self.process.wait();
        if let Some(reader) = self.evidence_reader.take() {
            reader.join().unwrap();
        }
        self.server.abort();
        if let Some((task, path)) = &self.uds {
            task.abort();
            let _ = std::fs::remove_file(path);
        }
        if let Some(path) = &self.steering {
            let _ = std::fs::remove_file(path);
        }
    }
}
impl Gateway {
    fn take_stderr(&mut self) -> String {
        self.files.read_log()
    }

    fn assert_running(&mut self) {
        self.files.assert_running(&mut self.process);
    }

    async fn start(
        caps: Value,
        deployment_limit: usize,
        injection: bool,
        steering: bool,
        chunked_response: bool,
        combined: bool,
    ) -> Self {
        Self::start_with_injection(
            caps,
            deployment_limit,
            Some(injection),
            steering,
            chunked_response,
            combined,
        )
        .await
    }

    async fn start_with_injection(
        caps: Value,
        deployment_limit: usize,
        injection: Option<bool>,
        steering: bool,
        chunked_response: bool,
        combined: bool,
    ) -> Self {
        Self::start_with_env(
            caps,
            deployment_limit,
            injection,
            steering,
            chunked_response,
            combined,
            &[],
        )
        .await
    }

    async fn start_with_env(
        caps: Value,
        deployment_limit: usize,
        injection: Option<bool>,
        steering: bool,
        chunked_response: bool,
        combined: bool,
        extra_env: &[(&str, &str)],
    ) -> Self {
        let state = Arc::new(Receiver {
            caps,
            check_limit: AtomicUsize::new(CONTEXT_CHECK_BODY_LIMIT),
            sends: AtomicUsize::new(0),
            checked: Mutex::new(vec![]),
            response_bytes: AtomicUsize::new(0),
            response_body: Mutex::new(None),
            send_rejection: Mutex::new(None),
            release_rejection: Mutex::new(None),
            release_checks: AtomicUsize::new(0),
            epoch_steps: Mutex::new(vec![]),
            chunked_response,
            fallback_seen: Mutex::new(vec![]),
        });
        let app = Router::new()
            .route("/_powercontext/private/gateway-epochs/process", post(|| async { Json(json!({"generation": "current"})) }))
            .route("/_powercontext/private/gateway-epochs/cleanup", post(|| async { StatusCode::NO_CONTENT }))
            .route("/_powercontext/private/gateway-epochs/resolve", post(epoch_resolve))
            .route("/_powercontext/private/gateway-epochs/acquire", post(epoch_acquire))
            .route("/_powercontext/private/gateway-epochs/advance", post(advance_epoch))
            .route("/v1/capabilities", get(|State(s): State<Arc<Receiver>>| async move { (if s.caps.is_null() { StatusCode::SERVICE_UNAVAILABLE } else { StatusCode::OK }, Json(s.caps.clone())) }))
            .route("/v1/context/check", post(check))
            .route("/v1/context/prepare", post(|| async { Json(json!({
                "schema": "powercontext.prepared-context-with-reuse.v1",
                "context": {"schema": "powercontext.prepared-context.v1", "status": "ready",
                    "content": "准".repeat(128), "content_bytes": 384},
                "reuse": {"schema": "powercontext.context-reuse.v1", "expires_at": "2999-01-01T00:00:00Z", "binding": "reuse"}
            })) }))
            .route("/metrics", get(|| async { "fixture_core_metric 1\n" }))
            .route("/echo", post(echo))
            .fallback(|uri: axum::http::Uri| async move { (StatusCode::FORBIDDEN, uri.to_string()) })
            .route("/sse", get(|| async { axum::response::Response::builder()
                .header("content-type", "text/event-stream").body(Body::new(OpenSse(false))).unwrap() }))
            .route("/provider", post(provider)).with_state(state.clone());
        let receiver = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let receiver_addr = receiver.local_addr().unwrap();
        let tcp_app = app.clone();
        let server = tokio::spawn(async move {
            axum::serve(receiver, tcp_app).await.unwrap();
        });
        let files = GatewayFiles::new();
        let mut command = Command::new(env!("CARGO_BIN_EXE_pc-gateway"));
        command
            .env_clear()
            .stdout(Stdio::piped())
            .env(
                "PC_GATEWAY_UPSTREAM_API_KEY",
                "SYNTHETIC_CAPACITY_PROVIDER_KEY",
            )
            .env("PC_GATEWAY_CORE_BASE", format!("http://{receiver_addr}"))
            .env(
                "PC_GATEWAY_UPSTREAM_URL",
                format!("http://{receiver_addr}/provider"),
            )
            .env(
                "PC_GATEWAY_UPSTREAM_URL_RESPONSES",
                format!("http://{receiver_addr}/provider"),
            )
            .env("PC_GATEWAY_MAX_BODY_BYTES", deployment_limit.to_string());
        if let Some(injection) = injection {
            command.env("PC_GATEWAY_INJECTION", if injection { "on" } else { "off" });
        }
        command.env("PC_GATEWAY_MAX_CONCURRENT", "1");
        for (name, value) in extra_env {
            command.env(name, value);
        }
        let uds = combined.then(|| {
            let path = files.path().join("core.sock");
            let listener = tokio::net::UnixListener::bind(&path).unwrap();
            command.env("PC_GATEWAY_CORE_UDS", &path);
            let task = tokio::spawn(async move {
                let mut connections = tokio::task::JoinSet::new();
                loop {
                    tokio::select! {
                        accepted = listener.accept() => {
                            let (stream, _) = accepted.unwrap();
                            let app = app.clone();
                            connections.spawn(async move {
                                let service = hyper::service::service_fn(move |req: hyper::Request<hyper::body::Incoming>| {
                                    use tower::ServiceExt;
                                    app.clone().oneshot(req.map(Body::new))
                                });
                                let _ = hyper::server::conn::http1::Builder::new()
                                    .serve_connection(hyper_util::rt::TokioIo::new(stream), service).await;
                            });
                        }
                        _ = connections.join_next(), if !connections.is_empty() => {}
                    }
                }
            });
            (task, path)
        });
        command.env("PC_GATEWAY_STEERING", if steering { "on" } else { "off" });
        let steering = steering.then(|| {
            let path = files.path().join("steering.txt");
            std::fs::write(&path, "指令".repeat(100)).unwrap();
            command.env("PC_GATEWAY_STEERING_FILE", &path);
            path
        });
        files.configure(&mut command);
        let mut process = command.spawn().unwrap();
        let stdout = process.stdout.take().unwrap();
        let evidence = Arc::new(Mutex::new(Vec::new()));
        let records = evidence.clone();
        let evidence_reader = std::thread::spawn(move || {
            for line in std::io::BufReader::new(stdout).lines() {
                records
                    .lock()
                    .unwrap()
                    .push(serde_json::from_str(&line.unwrap()).unwrap());
            }
        });
        let mut gateway = Self {
            process,
            files,
            evidence,
            evidence_reader: Some(evidence_reader),
            server,
            state,
            base: String::new(),
            steering,
            uds,
        };
        let client = reqwest::Client::new();
        let address = tokio::time::timeout(Duration::from_secs(10), async {
            loop {
                gateway.assert_running();
                if let Some(address) = gateway.files.bound_address(&mut gateway.process) {
                    if let Ok(response) =
                        client.get(format!("http://{address}/healthz")).send().await
                    {
                        if response.status() == StatusCode::OK
                            && response.json::<Value>().await.unwrap_or(Value::Null)["service"]
                                == "pc-gateway"
                        {
                            gateway.assert_running();
                            break address;
                        }
                    }
                }
                tokio::time::sleep(Duration::from_millis(10)).await;
            }
        })
        .await
        .unwrap_or_else(|_| panic!("Gateway startup timed out:\n{}", gateway.files.read_log()));
        gateway.base = format!("http://{address}");
        gateway
    }

    async fn start_with_epoch(caps: Value, deployment_limit: usize) -> Self {
        Self::start_with_env(
            caps,
            deployment_limit,
            Some(false),
            false,
            false,
            true,
            &[
                ("PC_GATEWAY_STATE_TOKEN", "test-state"),
                ("PC_GATEWAY_API_KEY", "gateway-test-key"),
                ("PC_GATEWAY_UPSTREAM_PROFILE", "chat"),
            ],
        )
        .await
    }

    async fn request(&self, route: &str, body: String, chunked: bool) -> (u16, String) {
        if !chunked {
            let response = reqwest::Client::new()
                .post(format!("{}{route}", self.base))
                .header("content-type", "application/json")
                .body(body)
                .send()
                .await
                .unwrap();
            return (response.status().as_u16(), response.text().await.unwrap());
        }
        let mut socket = TcpStream::connect(self.base.trim_start_matches("http://"))
            .await
            .unwrap();
        socket.write_all(format!("POST {route} HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n").as_bytes()).await.unwrap();
        for chunk in body.as_bytes().chunks(127) {
            if socket
                .write_all(format!("{:x}\r\n", chunk.len()).as_bytes())
                .await
                .is_err()
            {
                break;
            }
            if socket.write_all(chunk).await.is_err() {
                break;
            }
            if socket.write_all(b"\r\n").await.is_err() {
                break;
            }
        }
        let _ = socket.write_all(b"0\r\n\r\n").await;
        let mut response = vec![];
        let _ = tokio::time::timeout(Duration::from_secs(5), socket.read_to_end(&mut response))
            .await
            .unwrap();
        let response = String::from_utf8(response).unwrap();
        let status = response.split_whitespace().nth(1).unwrap().parse().unwrap();
        (status, response.split_once("\r\n\r\n").unwrap().1.into())
    }

    async fn request_epoch(&self, route: &str, body: String) -> (u16, String) {
        let response = reqwest::Client::new()
            .post(format!("{}{route}", self.base))
            .bearer_auth("gateway-test-key")
            .header("X-PowerContext-Conversation-ID", "capacity-conversation")
            .header("content-type", "application/json")
            .body(body)
            .send()
            .await
            .unwrap();
        (response.status().as_u16(), response.text().await.unwrap())
    }

    async fn request_when_model_capacity_available(
        &self,
        route: &str,
        body: String,
        chunked: bool,
    ) -> (u16, String) {
        // Receiving a response, including EOF, can precede the connection owner's
        // final permit drop. Only an explicit pre-admission refusal is safe to repeat.
        let sends = self.state.sends.load(Ordering::SeqCst);
        tokio::time::timeout(Duration::from_secs(5), async {
            loop {
                let response = self.request(route, body.clone(), chunked).await;
                let at_capacity = response.0 == 503
                    && serde_json::from_str::<Value>(&response.1)
                        .is_ok_and(|body| body["error"] == "concurrency_limit");
                if !at_capacity {
                    return response;
                }
                assert_eq!(
                    self.state.sends.load(Ordering::SeqCst),
                    sends,
                    "a concurrency refusal must not reach the provider"
                );
                tokio::time::sleep(Duration::from_millis(10)).await;
            }
        })
        .await
        .expect("model capacity was not released after the completed response")
    }
}
const CHAT: &str = "/gateway/v1/chat/completions";
fn chat(text: &str) -> String {
    json!({"model": "test", "messages": [{"role": "user", "content": text}]}).to_string()
}

fn large_chat_completion() -> Vec<u8> {
    let marker = "SYNTHETIC_CAPACITY_RESPONSE_SECRET";
    let mut content = String::with_capacity(8192);
    content.push_str(marker);
    content.push_str(&"x".repeat(8192 - marker.len()));
    assert_eq!(content.len(), 8192);
    assert!(content.is_ascii());
    json!({
        "id": "chatcmpl-capacity-fixture",
        "object": "chat.completion",
        "created": 1,
        "model": "test",
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": content},
            "finish_reason": "stop"
        }],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}
    })
    .to_string()
    .into_bytes()
}

#[tokio::test]
async fn capability_contract_and_positive_integer_capacity_are_required() {
    let mut invalid = vec![
        json!(null),
        json!({}),
        capabilities(json!(0)),
        capabilities(json!(-1)),
        capabilities(json!(1.5)),
        capabilities(json!("1024")),
    ];
    let mut missing = capabilities(json!(1024));
    missing["context_protection"]["limits"]
        .as_object_mut()
        .unwrap()
        .remove("payload_bytes");
    invalid.push(missing);
    let mut wrong_version = capabilities(json!(1024));
    wrong_version["context_protection"]["check_versions"] = json!(["future.v2"]);
    invalid.push(wrong_version);
    let mut contradictory = capabilities(json!(1024));
    contradictory["context_protection"]["check_versions"] = json!([
        "powercontext.context-check.v1",
        "powercontext.gateway-independent.v1"
    ]);
    contradictory["context_protection"]["enforcing"] = json!(true);
    invalid.push(contradictory);
    let mut wrong_payload = capabilities(json!(1024));
    wrong_payload["context_protection"]["payload_versions"] = json!([]);
    invalid.push(wrong_payload);
    for caps in invalid {
        let gateway = Gateway::start(caps, 16 * 1024 * 1024, false, false, false, false).await;
        assert_eq!(gateway.request(CHAT, chat("hello"), false).await.0, 503);
        assert_eq!(gateway.state.sends.load(Ordering::SeqCst), 0);
    }
}

#[tokio::test]
async fn incomplete_capability_dto_pauses_even_when_capacity_fields_exist() {
    for (section, field) in [
        ("", "reuse_versions"),
        ("", "reuse_families"),
        ("", "enforcing"),
        ("limits", "binding_bytes"),
    ] {
        let mut caps = capabilities(json!(1024));
        let cp = &mut caps["context_protection"];
        let object = if section.is_empty() {
            cp
        } else {
            &mut cp[section]
        };
        object.as_object_mut().unwrap().remove(field);
        let gateway = Gateway::start(caps, 4096, false, false, false, false).await;
        let (status, body) = gateway.request(CHAT, chat("hello"), false).await;
        assert_eq!(status, 503, "missing {field}: {body}");
        assert!(body.contains("input_capacity_unconfirmed"));
        assert_eq!(gateway.state.sends.load(Ordering::SeqCst), 0);
    }
}

#[tokio::test]
async fn zero_deployment_capacity_reports_configuration_instead_of_core_failure() {
    let gateway = Gateway::start(capabilities(json!(1024)), 0, false, false, false, false).await;
    let (status, body) = gateway.request(CHAT, chat("hello"), false).await;
    assert_eq!(status, 503);
    assert!(body.contains("input_capacity_disabled"), "{body}");
    assert!(!body.contains("input_capacity_unconfirmed"));
    assert_eq!(gateway.state.sends.load(Ordering::SeqCst), 0);
}

#[tokio::test]
async fn ingress_and_final_wire_bytes_obey_both_limits() {
    for (core_limit, deployment_limit) in [(256, 4096), (4096, 256)] {
        let gateway = Gateway::start(
            capabilities(json!(core_limit)),
            deployment_limit,
            false,
            false,
            false,
            false,
        )
        .await;
        for chunked in [false, true] {
            assert_eq!(
                gateway
                    .request_when_model_capacity_available(CHAT, chat(&"界".repeat(100)), chunked)
                    .await
                    .0,
                413
            );
        }
        assert_eq!(gateway.state.sends.load(Ordering::SeqCst), 0);
        assert_eq!(
            gateway
                .request_when_model_capacity_available(CHAT, chat("ok"), false)
                .await
                .0,
            200
        );
    }
    // Client bytes fit; renderer-added defaults and control-character escaping make final bytes larger.
    let gateway = Gateway::start(capabilities(json!(256)), 4096, false, false, false, false).await;
    let mut body = "{\"model\":\"test\",\"messages\":[{\"role\":\"user\",\"content\":\"".to_owned();
    body.push_str(&"\\u0001".repeat(31));
    body.push_str("\"}]}");
    assert!(body.len() <= 256);
    let (status, result) = gateway.request(CHAT, body, false).await;
    assert_eq!(status, 403, "{result}");
    assert!(result.contains("request_payload_too_large"));
    assert_eq!(gateway.state.sends.load(Ordering::SeqCst), 0);
}

#[tokio::test]
async fn prepared_context_and_steering_cannot_bypass_final_capacity() {
    for (injection, steering, route, body) in [
        (true, false, CHAT, chat("hello")),
        (false, true, CHAT, chat("hello")),
        (
            false,
            true,
            "/gateway/v1/responses",
            json!({"model": "test", "input": [{"role": "user", "content": "hello"}]}).to_string(),
        ),
    ] {
        let gateway = Gateway::start(
            capabilities(json!(256)),
            4096,
            injection,
            steering,
            false,
            false,
        )
        .await;
        let (status, result) = gateway.request(route, body, false).await;
        assert_eq!(status, 403, "{result}");
        assert!(result.contains("request_payload_too_large"));
        assert_eq!(gateway.state.sends.load(Ordering::SeqCst), 0);
    }
}

#[tokio::test]
async fn combined_default_injects_headerless_history_and_diagnoses_missing_identity() {
    let mut gateway =
        Gateway::start_with_injection(capabilities(json!(8192)), 8192, None, false, false, true)
            .await;
    let responses = "/gateway/v1/responses";
    for (route, payload, injected) in [
        (CHAT, chat("hello"), true),
        (responses, json!({"model":"test", "input":"hello"}).to_string(), true),
        (CHAT, json!({"model":"test", "messages":[{"role":"system", "content":"SYNTHETIC_INSTRUCTIONS"}]}).to_string(), false),
        (responses, json!({"model":"test", "input":"hello", "previous_response_id":"resp_prior"}).to_string(), false),
        (responses, json!({"model":"test", "input":"hello", "conversation":"conv_prior"}).to_string(), false),
    ] {
        let (status, response) = gateway
            .request_when_model_capacity_available(route, payload, false)
            .await;
        assert_eq!(status, 200, "{response}");
        let checked = gateway.state.checked.lock().unwrap();
        assert_eq!(checked.last().unwrap().contains(&"准".repeat(128)), injected);
    }
    gateway.process.kill().unwrap();
    gateway.process.wait().unwrap();
    let logs = gateway.take_stderr();
    assert_eq!(
        logs.matches("context injection skipped: no conversation identity")
            .count(),
        3
    );
    for private in ["SYNTHETIC_INSTRUCTIONS", "resp_prior", "conv_prior", "准"] {
        assert!(!logs.contains(private));
    }
}

#[tokio::test]
async fn increased_configuration_cannot_bypass_compatibility_ceiling() {
    let gateway = Gateway::start(
        capabilities(json!(8 * 1024 * 1024)),
        16 * 1024 * 1024,
        false,
        false,
        false,
        false,
    )
    .await;
    // The middleware rejects Content-Length before reading a body. Read that
    // response before uploading: a racing 1 MiB reqwest write can hit BrokenPipe
    // after the server has already returned the expected 413 and closed.
    let body = chat(&"x".repeat(CONTEXT_CHECK_BODY_LIMIT));
    let mut socket = TcpStream::connect(gateway.base.trim_start_matches("http://"))
        .await
        .unwrap();
    socket.write_all(format!("POST {CHAT} HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n", body.len()).as_bytes()).await.unwrap();
    let mut response = Vec::new();
    tokio::time::timeout(Duration::from_secs(5), socket.read_to_end(&mut response))
        .await
        .unwrap()
        .unwrap();
    let response = String::from_utf8(response).unwrap();
    assert!(response.starts_with("HTTP/1.1 413 "), "{response}");
    assert_eq!(gateway.state.sends.load(Ordering::SeqCst), 0);
}

#[tokio::test]
async fn lowered_core_limit_still_requires_a_new_send_verdict() {
    let gateway = Gateway::start(capabilities(json!(4096)), 4096, false, false, false, false).await;
    assert_eq!(gateway.request(CHAT, chat("hello"), false).await.0, 200);
    gateway.state.check_limit.store(32, Ordering::SeqCst);
    let (status, body) = gateway
        .request_when_model_capacity_available(CHAT, chat("hello"), false)
        .await;
    assert_eq!(status, 503, "{body}");
    let body: Value = serde_json::from_str(&body).unwrap();
    assert_eq!(body["decision"], "gate_paused");
    assert!(body["detail"].as_str().unwrap().contains("HTTP 413"));
    assert_eq!(gateway.state.sends.load(Ordering::SeqCst), 1);
}

#[tokio::test]
async fn core_response_size_rejection_after_send_is_non_retryable_and_never_resent() {
    let mut gateway = Gateway::start_with_epoch(capabilities(json!(4096)), 4096).await;
    *gateway.state.response_body.lock().unwrap() = Some(large_chat_completion());
    *gateway.state.release_rejection.lock().unwrap() = Some((
        413,
        json!({
            "error": {
                "code": "context_payload_too_large",
                "message": "SYNTHETIC_CORE_RESPONSE_SECRET"
            }
        }),
    ));

    let (status, result) = gateway
        .request_epoch(CHAT, chat("SYNTHETIC_CAPACITY_PROMPT_SECRET"))
        .await;
    assert_eq!(status, 400, "{result}");
    let payload: Value = serde_json::from_str(&result).unwrap();
    assert_eq!(
        payload,
        json!({"decision": "withhold", "reason_codes": ["context_payload_too_large"]})
    );
    assert!(result.len() < 256, "no response body released: {result}");
    assert_eq!(gateway.state.sends.load(Ordering::SeqCst), 1);
    assert_eq!(gateway.state.release_checks.load(Ordering::SeqCst), 1);
    let steps = gateway.state.epoch_steps.lock().unwrap().clone();
    assert_eq!(
        steps.last().map(String::as_str),
        Some("failed"),
        "{steps:?}"
    );
    assert!(!steps.iter().any(|step| step == "unknown"), "{steps:?}");

    tokio::time::timeout(Duration::from_secs(5), async {
        loop {
            if gateway
                .evidence
                .lock()
                .unwrap()
                .iter()
                .any(|r| r["event"] == "call" && r["evidence"]["terminal"] == "withheld")
            {
                break;
            }
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
    })
    .await
    .unwrap();
    let records = gateway.evidence.lock().unwrap().clone();
    let calls: Vec<_> = records
        .iter()
        .filter(|r| r["event"] == "call" && r["evidence"]["terminal"] == "withheld")
        .collect();
    assert_eq!(calls.len(), 1);
    let call = &calls[0]["evidence"];
    assert_eq!(call["sending"], "response_received");
    assert_eq!(call["attempts"], 1);
    assert_eq!(call["upstream_status"], 200);
    assert_eq!(call["core_status"], 413);
    assert_eq!(call["core_error_code"], "context_payload_too_large");
    let output = serde_json::to_string(&records).unwrap();
    for marker in [
        "SYNTHETIC_CAPACITY_PROMPT_SECRET",
        "SYNTHETIC_CAPACITY_RESPONSE_SECRET",
        "SYNTHETIC_CORE_RESPONSE_SECRET",
        "SYNTHETIC_CAPACITY_PROVIDER_KEY",
    ] {
        assert!(!output.contains(marker));
    }
    let stderr = gateway.take_stderr();
    for marker in [
        "SYNTHETIC_CAPACITY_PROMPT_SECRET",
        "SYNTHETIC_CAPACITY_RESPONSE_SECRET",
        "SYNTHETIC_CORE_RESPONSE_SECRET",
        "SYNTHETIC_CAPACITY_PROVIDER_KEY",
    ] {
        assert!(!stderr.contains(marker), "stderr leaked {marker}");
    }
}

#[tokio::test]
async fn non_target_core_rejections_keep_retryable_gate_paused_behavior() {
    let standard_413 = json!({
        "error": {
            "code": "context_payload_too_large",
            "message": "SYNTHETIC_CORE_RESPONSE_SECRET"
        }
    });
    for (phase, core_status, error, expected_sends) in [
        ("before_send", 413, standard_413, 0),
        (
            "before_release",
            413,
            json!({"error": "context_payload_too_large"}),
            1,
        ),
        (
            "before_release",
            413,
            json!({"error": {"code": "other_payload_too_large", "message": "too large"}}),
            1,
        ),
        (
            "before_release",
            500,
            json!({"error": {"code": "context_payload_too_large", "message": "temporary"}}),
            1,
        ),
        (
            "before_release",
            429,
            json!({"error": {"code": "context_payload_too_large", "message": "try later"}}),
            1,
        ),
    ] {
        let gateway = Gateway::start_with_epoch(capabilities(json!(4096)), 4096).await;
        let rejection = Some((core_status, error));
        if phase == "before_send" {
            *gateway.state.send_rejection.lock().unwrap() = rejection;
        } else {
            *gateway.state.release_rejection.lock().unwrap() = rejection;
        }
        let (status, result) = gateway.request_epoch(CHAT, chat("hello")).await;
        assert_eq!(status, 503, "{phase} {core_status}: {result}");
        let payload: Value = serde_json::from_str(&result).unwrap();
        assert_eq!(payload["decision"], "gate_paused");
        assert_eq!(
            payload["detail"],
            format!("gate rejected: HTTP {core_status}")
        );
        assert_eq!(gateway.state.sends.load(Ordering::SeqCst), expected_sends);
        assert_eq!(
            gateway.state.release_checks.load(Ordering::SeqCst),
            usize::from(phase == "before_release")
        );
        let expected_step = if phase == "before_send" {
            "failed"
        } else {
            "unknown"
        };
        let steps = gateway.state.epoch_steps.lock().unwrap().clone();
        assert_eq!(
            steps.last().map(String::as_str),
            Some(expected_step),
            "{phase} {core_status}: {steps:?}"
        );
    }
}

#[tokio::test]
async fn response_ceiling_is_independent_of_input_capacity_and_never_releases_a_prefix() {
    for chunked in [false, true] {
        let gateway =
            Gateway::start(capabilities(json!(256)), 4096, false, false, chunked, false).await;
        // Input-only capacity is not an output allowance. Exactly the parser ceiling fits the buffer.
        gateway
            .state
            .response_bytes
            .store(CONTEXT_CHECK_BODY_LIMIT, Ordering::SeqCst);
        assert_eq!(gateway.request(CHAT, chat("hello"), false).await.0, 200);
        gateway
            .state
            .response_bytes
            .store(CONTEXT_CHECK_BODY_LIMIT + 1, Ordering::SeqCst);
        let (status, result) = gateway
            .request_when_model_capacity_available(
                CHAT,
                chat("SYNTHETIC_CAPACITY_PROMPT_SECRET"),
                false,
            )
            .await;
        assert_eq!(status, 400);
        assert!(result.contains("response_buffer_limit_exceeded"));
        assert!(result.len() < 256, "no response prefix released");
        // Read the real process's JSONL, not only its HTTP result or local snapshot.
        tokio::time::timeout(Duration::from_secs(5), async {
            loop {
                if gateway
                    .evidence
                    .lock()
                    .unwrap()
                    .iter()
                    .any(|r| r["event"] == "call" && r["evidence"]["terminal"] == "withheld")
                {
                    break;
                }
                tokio::time::sleep(Duration::from_millis(10)).await;
            }
        })
        .await
        .unwrap();
        let records = gateway.evidence.lock().unwrap().clone();
        let calls: Vec<_> = records
            .iter()
            .filter(|r| r["event"] == "call" && r["evidence"]["terminal"] == "withheld")
            .collect();
        assert_eq!(calls.len(), 1);
        let call = &calls[0]["evidence"];
        assert_eq!(call["sending"], "possibly_sent");
        assert_eq!(call["attempts"], 1);
        assert_eq!(call["upstream_status"], 200);
        for field in ["input", "output", "cache_read", "cache_write"] {
            assert_eq!(call["usage"][field]["completeness"], "unknown");
            assert!(call["usage"][field]["tokens"].is_null());
        }
        let attempts: Vec<_> = records
            .iter()
            .filter(|r| r["event"] == "attempt" && r["evidence"]["call_id"] == call["call_id"])
            .collect();
        assert_eq!(attempts.len(), 1);
        let attempt = &attempts[0]["evidence"];
        assert_eq!(attempt["outcome"], "buffer_limit_exceeded");
        assert_eq!(attempt["upstream_status"], 200);
        assert!(attempt["response_first_byte_ms"].is_number());
        assert!(attempt["response_complete_ms"].is_null());
        assert!(!records
            .iter()
            .any(|r| r["event"] == "delivery" && r["evidence"]["call_id"] == call["call_id"]));
        let output = serde_json::to_string(&records).unwrap();
        for marker in [
            "SYNTHETIC_CAPACITY_PROMPT_SECRET",
            "SYNTHETIC_CAPACITY_RESPONSE_SECRET",
            "SYNTHETIC_CAPACITY_PROVIDER_KEY",
        ] {
            assert!(!output.contains(marker));
        }
        assert_eq!(
            gateway.state.sends.load(Ordering::SeqCst),
            2,
            "no automatic resend"
        );
        gateway.state.response_bytes.store(0, Ordering::SeqCst);
        let (status, result) = gateway
            .request_when_model_capacity_available(CHAT, chat("hello"), false)
            .await;
        assert_eq!(status, 200, "{result}");
        assert_eq!(gateway.state.sends.load(Ordering::SeqCst), 3);
    }
}

#[tokio::test]
async fn exact_final_utf8_and_escaped_json_boundary_is_inclusive() {
    let body = chat("界\n\"\\\u{1}");
    let probe = Gateway::start(capabilities(json!(4096)), 4096, false, false, false, false).await;
    assert_eq!(probe.request(CHAT, body.clone(), false).await.0, 200);
    let wire_bytes = probe.state.checked.lock().unwrap()[0].len();
    assert!(wire_bytes > body.len());
    drop(probe);
    for (limit, status) in [(wire_bytes, 200), (wire_bytes - 1, 403)] {
        let gateway =
            Gateway::start(capabilities(json!(limit)), 4096, false, false, false, false).await;
        assert_eq!(gateway.request(CHAT, body.clone(), true).await.0, status);
        assert_eq!(
            gateway.state.sends.load(Ordering::SeqCst),
            usize::from(status == 200)
        );
    }
}

struct OpenSse(bool);
impl http_body::Body for OpenSse {
    type Data = Bytes;
    type Error = Infallible;
    fn poll_frame(
        mut self: Pin<&mut Self>,
        _: &mut Context<'_>,
    ) -> Poll<Option<Result<http_body::Frame<Bytes>, Infallible>>> {
        if self.0 {
            return Poll::Pending;
        }
        self.0 = true;
        Poll::Ready(Some(Ok(http_body::Frame::data(Bytes::from_static(
            b"data: ready\n\n",
        )))))
    }
}
async fn echo(State(state): State<Arc<Receiver>>, mut body: Body) -> (StatusCode, String) {
    use http_body_util::BodyExt;
    let mut size = 0;
    let mut complete = true;
    while let Some(frame) = body.frame().await {
        match frame {
            Ok(frame) => {
                if let Some(bytes) = frame.data_ref() {
                    size += bytes.len();
                }
            }
            Err(_) => {
                complete = false;
                break;
            }
        }
    }
    state.fallback_seen.lock().unwrap().push((size, complete));
    (
        if complete {
            StatusCode::OK
        } else {
            StatusCode::BAD_REQUEST
        },
        size.to_string(),
    )
}

#[tokio::test]
async fn combined_deployment_keeps_the_core_metrics_route() {
    let gateway = Gateway::start(capabilities(json!(256)), 4096, false, false, false, true).await;
    let client = reqwest::Client::new();
    let core_metrics = client
        .get(format!("{}/metrics", gateway.base))
        .send()
        .await
        .unwrap()
        .error_for_status()
        .unwrap()
        .text()
        .await
        .unwrap();
    assert_eq!(core_metrics, "fixture_core_metric 1\n");

    let gateway_metrics = client
        .get(format!("{}/gateway/metrics", gateway.base))
        .send()
        .await
        .unwrap()
        .error_for_status()
        .unwrap()
        .text()
        .await
        .unwrap();
    assert!(gateway_metrics.contains("powercontext_gateway_in_flight 0"));
}

#[tokio::test]
async fn fallback_isolates_private_routes_and_preserves_public_uris() {
    let gateway = Gateway::start(capabilities(json!(256)), 4096, false, false, false, true).await;
    for path in [
        "/_powercontext/private",
        "/_powercontext/private/fixture",
        "/_powercontext/priv%61te/fixture",
        "/fixture/..//_powercontext/./private/fixture",
        "/fixture/%zz",
    ] {
        let (status, _) = gateway.request(path, String::new(), true).await;
        assert_eq!(status, 404, "{path}");
    }
    let public = "/_powercontext/private-notes/a%2Fb?name=one%20two";
    assert_eq!(
        gateway.request(public, String::new(), false).await,
        (403, public.to_owned())
    );
}

#[tokio::test]
async fn fallback_keeps_its_capacity_and_active_sse_cannot_starve_models() {
    let gateway = Gateway::start(capabilities(json!(256)), 4096, false, false, false, true).await;
    // A fallback request can exceed the confirmed model capacity without being buffered as a model call.
    for chunked in [false, true] {
        let (status, body) = gateway.request("/echo", "x".repeat(1024), chunked).await;
        assert_eq!(status, 200, "{body}");
    }
    assert_eq!(
        *gateway.state.fallback_seen.lock().unwrap(),
        [(1024, true), (1024, true)]
    );
    let client = reqwest::Client::new();
    let mut sse = client
        .get(format!("{}/sse", gateway.base))
        .send()
        .await
        .unwrap();
    assert_eq!(sse.chunk().await.unwrap().unwrap(), "data: ready\n\n");
    assert_eq!(gateway.request(CHAT, chat("hello"), false).await.0, 200);
    assert_eq!(
        client
            .get(format!("{}/healthz", gateway.base))
            .send()
            .await
            .unwrap()
            .status(),
        StatusCode::OK
    );
    assert_eq!(gateway.request("/echo", "ok".into(), false).await.0, 503);
    drop(sse);
    tokio::time::timeout(Duration::from_secs(5), async {
        loop {
            if gateway.request("/echo", "ok".into(), false).await.0 == 200 {
                break;
            }
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
    })
    .await
    .unwrap();
}

#[tokio::test]
async fn fallback_unknown_length_overflow_is_an_error_and_next_request_works() {
    let gateway = Gateway::start(capabilities(json!(256)), 4096, false, false, false, true).await;
    assert_eq!(
        gateway.request("/echo", "x".repeat(5000), false).await.0,
        413
    );
    assert!(gateway.state.fallback_seen.lock().unwrap().is_empty());
    let (status, body) = gateway.request("/echo", "x".repeat(5000), true).await;
    assert_eq!(status, 502, "{body}");
    tokio::time::timeout(Duration::from_secs(5), async {
        loop {
            if !gateway.state.fallback_seen.lock().unwrap().is_empty() {
                break;
            }
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
    })
    .await
    .unwrap();
    let seen = gateway.state.fallback_seen.lock().unwrap().clone();
    assert_eq!(seen.len(), 1);
    assert!(
        !seen[0].1,
        "upstream observed an incomplete request, not successful truncation"
    );
    assert!(seen[0].0 <= 4096);
    assert_eq!(gateway.request("/echo", "ok".into(), false).await.0, 200);
    assert_eq!(
        gateway.state.fallback_seen.lock().unwrap().last(),
        Some(&(2, true))
    );
}

#[tokio::test]
async fn shutdown_bounds_an_indefinite_fallback_sse_in_the_real_gateway_process() {
    let mut gateway =
        Gateway::start(capabilities(json!(4096)), 8192, false, false, false, true).await;
    let mut response = reqwest::Client::new()
        .get(format!("{}/sse", gateway.base))
        .send()
        .await
        .unwrap();
    assert_eq!(response.status(), StatusCode::OK);
    assert_eq!(response.headers()["content-type"], "text/event-stream");
    assert!(
        response.chunk().await.unwrap().is_some(),
        "confirm active streaming before signalling"
    );
    let started = std::time::Instant::now();
    assert_eq!(
        unsafe { libc::kill(gateway.process.id() as i32, libc::SIGTERM) },
        0
    );
    tokio::time::sleep(Duration::from_millis(50)).await;
    assert_eq!(
        unsafe { libc::kill(gateway.process.id() as i32, libc::SIGINT) },
        0
    );
    let status = loop {
        if let Some(status) = gateway.process.try_wait().unwrap() {
            break status;
        }
        assert!(
            started.elapsed() < Duration::from_secs(32),
            "fixture kill cannot supply product exit evidence"
        );
        tokio::time::sleep(Duration::from_millis(5)).await;
    };
    let elapsed = started.elapsed();
    assert!(
        status.success(),
        "ordinary connection owners must join successfully: {status}; {}",
        gateway.take_stderr()
    );
    assert!(
        (Duration::from_millis(24_900)..Duration::from_secs(27)).contains(&elapsed),
        "{elapsed:?}"
    );
    assert!(
        tokio::time::timeout(Duration::from_secs(2), response.chunk())
            .await
            .unwrap()
            .is_err(),
        "an unfinished stream must not be reported as complete"
    );
    assert_eq!(gateway.state.sends.load(Ordering::SeqCst), 0);
    eprintln!("linux HTTP/1 controlled UDS SSE budget=25/30s elapsed={elapsed:?} exit={status}");
}

#[tokio::test]
async fn shutdown_bounds_an_indefinite_fallback_sse_with_minimal_exit_margin() {
    let mut gateway = Gateway::start_with_env(
        capabilities(json!(4096)),
        8192,
        Some(false),
        false,
        false,
        true,
        &[
            ("PC_GATEWAY_SHUTDOWN_DRAIN_SECONDS", "1"),
            ("PC_GATEWAY_SHUTDOWN_EXIT_SECONDS", "2"),
        ],
    )
    .await;
    let mut response = reqwest::Client::new()
        .get(format!("{}/sse", gateway.base))
        .send()
        .await
        .unwrap();
    assert_eq!(response.status(), StatusCode::OK);
    assert_eq!(response.headers()["content-type"], "text/event-stream");
    assert!(
        response.chunk().await.unwrap().is_some(),
        "confirm active streaming before signalling"
    );
    let started = std::time::Instant::now();
    assert_eq!(
        unsafe { libc::kill(gateway.process.id() as i32, libc::SIGTERM) },
        0
    );
    let status = loop {
        if let Some(status) = gateway.process.try_wait().unwrap() {
            break status;
        }
        assert!(
            started.elapsed() < Duration::from_secs(4),
            "fixture kill cannot supply product exit evidence"
        );
        tokio::time::sleep(Duration::from_millis(5)).await;
    };
    let elapsed = started.elapsed();
    assert!(
        status.success(),
        "ordinary SSE owner join must exit 0 rather than panic: {status}; {}",
        gateway.take_stderr()
    );
    assert!(
        (Duration::from_millis(900)..Duration::from_secs(3)).contains(&elapsed),
        "{elapsed:?}"
    );
    assert!(
        tokio::time::timeout(Duration::from_secs(2), response.chunk())
            .await
            .unwrap()
            .is_err(),
        "an unfinished stream must not be reported as complete"
    );
}
