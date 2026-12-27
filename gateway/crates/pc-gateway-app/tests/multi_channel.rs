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

//! One process serves several API-key providers and subscription adapters.

use axum::{
    body::Bytes,
    extract::{Request, State},
    http::{HeaderMap, HeaderValue, Uri},
    middleware::{self, Next},
    response::{IntoResponse, Response},
    routing::post,
    Json, Router,
};
use serde_json::{json, Value};
use std::{
    process::{Child, Command, Stdio},
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc, Mutex,
    },
    time::Duration,
};

#[derive(Default)]
struct Peers {
    sends: Mutex<Vec<(String, HeaderMap, Bytes)>>,
    checks: Mutex<Vec<Value>>,
    prepares: Mutex<Vec<Value>>,
    captures: Mutex<Vec<Value>>,
    discovery_ready: AtomicBool,
}

async fn acknowledge_identity(request: Request, next: Next) -> Response {
    let expects_identity = request
        .headers()
        .contains_key("x-powercontext-expected-gateway-identity");
    let mut response = next.run(request).await;
    if expects_identity {
        response.headers_mut().insert(
            "x-powercontext-gateway-identity-bound",
            HeaderValue::from_static("true"),
        );
    }
    response
}

async fn upstream(
    State(peers): State<Arc<Peers>>,
    uri: Uri,
    headers: HeaderMap,
    body: Bytes,
) -> Json<Value> {
    let request: Value = serde_json::from_slice(&body).unwrap();
    peers
        .sends
        .lock()
        .unwrap()
        .push((uri.path().to_owned(), headers, body));
    let has_tool_output = request["messages"]
        .as_array()
        .is_some_and(|messages| messages.iter().any(|message| message["role"] == "tool"));
    if request["tools"]
        .as_array()
        .is_some_and(|tools| !tools.is_empty())
        && !has_tool_output
    {
        let channel = uri.path().split('/').nth(1).unwrap();
        return Json(json!({
            "id": "chatcmpl-test", "object": "chat.completion",
            "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {
                "role": "assistant", "content": null, "tool_calls": [{
                    "id": format!("call-{channel}"), "type": "function",
                    "function": {"name": "get_fixture_value", "arguments": "{}"}
                }]
            }}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}
        }));
    }
    Json(json!({
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": "ok"},
            "finish_reason": "stop"
        }],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}
    }))
}

async fn responses_upstream(
    State(peers): State<Arc<Peers>>,
    uri: Uri,
    headers: HeaderMap,
    body: Bytes,
) -> impl IntoResponse {
    let stream = serde_json::from_slice::<Value>(&body).unwrap()["stream"] == true;
    let channel = uri.path().split('/').nth(1).unwrap().to_owned();
    peers
        .sends
        .lock()
        .unwrap()
        .push((uri.path().to_owned(), headers, body));
    let response = json!({
        "id": format!("resp-{channel}"),
        "object": "response",
        "status": "completed",
        "conversation": {"id": format!("conv-{channel}")},
        "output": [{"type": "message", "role": "assistant",
            "content": [{"type": "output_text", "text": "fixture result"}]}],
        "usage": {"input_tokens": 1, "output_tokens": 1}
    });
    if stream {
        let completed = json!({"type": "response.completed", "response": response});
        (
            [(axum::http::header::CONTENT_TYPE, "text/event-stream")],
            format!("event: response.completed\ndata: {completed}\n\n"),
        )
            .into_response()
    } else {
        Json(response).into_response()
    }
}

async fn check(State(peers): State<Arc<Peers>>, Json(request): Json<Value>) -> Json<Value> {
    let phase = request["phase"].as_str().unwrap().to_owned();
    peers.checks.lock().unwrap().push(request);
    Json(json!({
        "schema": "powercontext.context-check.v1",
        "phase": phase,
        "decision": "allow",
        "reason_codes": [],
        "coverage": {"profile": "text-and-tools.v1", "complete": true},
        "policy_version": "test",
        "valid_until": "2999-01-01T00:00:00Z",
        "binding": format!("test-{phase}")
    }))
}

async fn prepare(State(peers): State<Arc<Peers>>, Json(request): Json<Value>) -> Json<Value> {
    let mut prepares = peers.prepares.lock().unwrap();
    prepares.push(request);
    let index = prepares.len();
    let content = format!("Fixture memory {index}");
    Json(json!({
        "schema": "powercontext.prepared-context-with-reuse.v1",
        "context": {"schema": "powercontext.prepared-context.v1", "status": "ready",
            "content": content, "content_bytes": content.len()},
        "reuse": {"schema": "powercontext.context-reuse.v1",
            "expires_at": "2999-01-01T00:00:00Z", "binding": format!("fixture-reuse-{index}")}
    }))
}

async fn capture(State(peers): State<Arc<Peers>>, Json(request): Json<Value>) -> Json<Value> {
    peers.captures.lock().unwrap().push(request);
    Json(json!({}))
}

struct Gateway {
    child: Child,
    server: tokio::task::JoinHandle<()>,
    peers: Arc<Peers>,
    client: reqwest::Client,
    base: String,
}

impl Drop for Gateway {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
        self.server.abort();
    }
}

enum TestChannels {
    Legacy,
    NamedDefault,
    Multi,
    MultiWithCeilings,
}

impl Gateway {
    async fn start() -> Self {
        Self::start_with_memory(false).await
    }

    async fn start_with_memory(memory: bool) -> Self {
        Self::start_with_channels(memory, TestChannels::Multi).await
    }

    async fn start_with_channels(memory: bool, channels: TestChannels) -> Self {
        Self::start_config(memory, channels, false).await
    }

    async fn start_config(
        memory: bool,
        channels: TestChannels,
        recovering_independent: bool,
    ) -> Self {
        let peers = Arc::new(Peers::default());
        peers
            .discovery_ready
            .store(!recovering_independent, Ordering::Relaxed);
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let peer_base = format!("http://{}", listener.local_addr().unwrap());
        let router = Router::new()
            .route("/v1/context/check", post(check))
            .route("/v1/context/prepare", post(prepare))
            .route("/v1/sources/content/batch", post(capture))
            .route(
                "/v1/connection/identity",
                axum::routing::get(|| async {
                    Json(json!({
                        "server_id": "synthetic-multi-channel-core",
                        "authentication": "authenticated",
                        "access_mode": "enforced",
                        "principal": {"type": "service", "id": "synthetic-multi-channel-gateway"}
                    }))
                }),
            )
            .route(
                "/v1/server-info",
                axum::routing::get(|| async {
                    Json(json!({
                        "server_id": "synthetic-multi-channel-core",
                        "feature_contracts": {"gateway.bound-execution": {
                            "version": {"major": 1, "minor": 0},
                            "operations": [
                                "prepare_context",
                                "check_context",
                                "capture_content_sources"
                            ]
                        }}
                    }))
                }),
            )
            .route(
                "/v1/scope-bindings/resolve",
                post(|| async { Json(json!({"scope_id": "gateway:default"})) }),
            )
            .route(
                "/v1/access/check",
                post(|| async {
                    Json(json!({
                        "allowed": true,
                        "decisions": [
                            {"allowed": true, "reason_code": "scope.read"},
                            {"allowed": true, "reason_code": "gateway.invoke"}
                        ]
                    }))
                }),
            )
            .route(
                "/v1/capabilities",
                axum::routing::get(move |State(peers): State<Arc<Peers>>| async move {
                    if !peers.discovery_ready.load(Ordering::Acquire) {
                        return axum::http::StatusCode::SERVICE_UNAVAILABLE.into_response();
                    }
                    let versions = if recovering_independent {
                        json!(["powercontext.context-check.v1", "powercontext.gateway-independent.v1"])
                    } else {
                        json!(["powercontext.context-check.v1"])
                    };
                    Json(json!({"context_protection": {
                        "check_versions": versions,
                        "payload_versions": ["powercontext.model-json-payload.v1"],
                        "reuse_versions": [], "reuse_families": [], "enforcing": !recovering_independent,
                        "limits": {"payload_bytes": 1_048_576, "binding_bytes": 8192,
                            "prepared_contexts": 16, "dependencies": 256,
                            "send_seconds": 60, "correlate_seconds": 300, "capture_batch_sources": 128}
                    }})).into_response()
                }),
            )
            .route("/alpha/v1/chat/completions", post(upstream))
            .route("/beta/v1/chat/completions", post(upstream))
            .route("/legacy/v1/chat/completions", post(upstream))
            .route("/alpha/v1/responses", post(responses_upstream))
            .route("/beta/v1/responses", post(responses_upstream))
            .layer(middleware::from_fn(acknowledge_identity))
            .with_state(peers.clone());
        let server = tokio::spawn(async move { axum::serve(listener, router).await.unwrap() });
        let named_channels = match channels {
            TestChannels::Legacy => None,
            TestChannels::NamedDefault => Some((
                json!([{
                    "id": "default",
                    "upstream_url_chat": format!("{peer_base}/alpha/v1/chat/completions"),
                    "upstream_api_key": "alpha-key",
                    "models": {"": "provider-default"}
                }])
                .to_string(),
                "default",
            )),
            TestChannels::Multi => Some((Self::multi_channel_config(&peer_base, false), "alpha")),
            TestChannels::MultiWithCeilings => {
                Some((Self::multi_channel_config(&peer_base, true), "alpha"))
            }
        };

        let client = reqwest::Client::builder()
            .no_proxy()
            .timeout(Duration::from_secs(10))
            .build()
            .unwrap();
        let mut attempts = 0;
        let (child, address) = loop {
            attempts += 1;
            assert!(attempts <= 5, "could not reserve a free listener port");
            let reserved = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
            let address = reserved.local_addr().unwrap();
            drop(reserved);
            let mut command = Command::new(env!("CARGO_BIN_EXE_pc-gateway"));
            command
                .env_clear()
                .env("PC_GATEWAY_LISTEN", address.to_string())
                .env("PC_GATEWAY_CORE_BASE", &peer_base)
                // A legacy single-provider configuration must not take over
                // when named channels are present.
                .env(
                    "PC_GATEWAY_UPSTREAM_URL_CHAT",
                    format!("{peer_base}/legacy/v1/chat/completions"),
                )
                .env("PC_GATEWAY_UPSTREAM_API_KEY", "legacy-key")
                .env("PC_GATEWAY_UPSTREAM_PROFILE", "legacy-profile")
                .env("PC_GATEWAY_API_KEY", "gateway-test-key")
                .env("PC_GATEWAY_CORE_TOKEN", "core-test-key")
                .env("PC_GATEWAY_INJECTION", if memory { "on" } else { "off" })
                .env("PC_GATEWAY_SEDIMENT", if memory { "on" } else { "off" })
                .env("PC_GATEWAY_STEERING", "off")
                .stdout(Stdio::null())
                .stderr(Stdio::null());
            if let Some((config, default)) = &named_channels {
                command
                    .env("PC_GATEWAY_CHANNELS", config)
                    .env("PC_GATEWAY_DEFAULT_CHANNEL", default);
            }
            let mut child = command.spawn().unwrap();
            let ready = tokio::time::timeout(Duration::from_secs(10), async {
                loop {
                    if child.try_wait().unwrap().is_some() {
                        return false;
                    }
                    if client
                        .get(format!("http://{address}/healthz"))
                        .send()
                        .await
                        .is_ok_and(|response| response.status().is_success())
                    {
                        return true;
                    }
                    tokio::time::sleep(Duration::from_millis(20)).await;
                }
            })
            .await
            .unwrap_or(false);
            if ready {
                break (child, address);
            }
            let _ = child.kill();
            let _ = child.wait();
        };
        Self {
            child,
            server,
            peers,
            client,
            base: format!("http://{address}/gateway/v1"),
        }
    }

    fn multi_channel_config(peer_base: &str, ceilings: bool) -> String {
        let credentials = std::env::temp_dir().join(format!(
            "pc-gateway-multi-channel-{}.json",
            std::process::id()
        ));
        std::fs::write(
            &credentials,
            r#"{"auth_mode":"chatgpt","tokens":{"access_token":"synthetic","account_id":"acct"}}"#,
        )
        .unwrap();
        let mut config = json!([
            {"id": "alpha", "profile": "alpha-profile",
             "upstream_url_chat": format!("{peer_base}/alpha/v1/chat/completions"),
             "upstream_url_responses": format!("{peer_base}/alpha/v1/responses"),
             "upstream_api_key": "alpha-key",
             "models": {"shared": "alpha-upstream", "legacy/model": "legacy-upstream"}},
            {"id": "beta", "profile": "beta-profile",
             "upstream_url_chat": format!("{peer_base}/beta/v1/chat/completions"),
             "upstream_url_responses": format!("{peer_base}/beta/v1/responses"),
             "upstream_api_key": "beta-key",
             "models": {"shared": "beta-upstream", "org/model": "org-upstream",
                        "alpha/special": "beta-literal-model"}},
            {"id": "codex", "profile": "codex-profile", "adapter": "codex",
             "subscription_credentials": credentials.to_str().unwrap(),
             "upstream_url_responses": "https://chatgpt.com/backend-api/codex/responses",
             "models": {"codex-model": "gpt-5-codex"}},
            {"id": "gemini", "profile": "gemini-profile", "adapter": "gemini",
             "subscription_credentials": "/synthetic/gemini-never-read.json",
             "upstream_url_chat": "https://cloudcode-pa.googleapis.com/v1internal:generateContent",
             "models": {"gemini-model": "gemini-3"}}
        ]);
        if ceilings {
            config[0]["models"]["alias"] = json!("same-upstream-model");
            config[0]["output_token_ceilings"] = json!({"same-upstream-model": 128});
            config[1]["models"]["alias"] = json!("same-upstream-model");
            config[1]["output_token_ceilings"] = json!({"same-upstream-model": 256});
        }
        config.to_string()
    }

    async fn chat(&self, headers: &[(&str, &str)], model: &str) -> reqwest::Response {
        self.chat_with_body(
            headers,
            json!({
                "model": model,
                "messages": [{"role": "user", "content": "hello"}]
            }),
        )
        .await
    }

    async fn chat_with_body(&self, headers: &[(&str, &str)], body: Value) -> reqwest::Response {
        let mut request = self
            .client
            .post(format!("{}/chat/completions", self.base))
            .bearer_auth("gateway-test-key")
            .json(&body);
        for (name, value) in headers {
            request = request.header(*name, *value);
        }
        request.send().await.unwrap()
    }

    async fn response(&self, headers: &[(&str, &str)], model: &str) -> reqwest::Response {
        self.response_with_body(
            headers,
            json!({
                "model": model,
                "input": [{"role": "user", "content": "hello"}]
            }),
        )
        .await
    }

    async fn response_with_body(&self, headers: &[(&str, &str)], body: Value) -> reqwest::Response {
        let mut request = self
            .client
            .post(format!("{}/responses", self.base))
            .bearer_auth("gateway-test-key")
            .json(&body);
        for (name, value) in headers {
            request = request.header(*name, *value);
        }
        request.send().await.unwrap()
    }

    async fn extract(&self, handle: &str) -> reqwest::Response {
        self.extract_with_limit(handle, None).await
    }

    async fn extract_with_limit(&self, handle: &str, limit: Option<u32>) -> reqwest::Response {
        let mut body = json!({"handle": handle, "instruction": "Extract fixture memory."});
        if let Some(limit) = limit {
            body["max_output_tokens"] = json!(limit);
        }
        self.client
            .post(format!("{}/extract", self.base))
            .bearer_auth("gateway-test-key")
            .json(&body)
            .send()
            .await
            .unwrap()
    }

    fn clear(&self) {
        self.peers.sends.lock().unwrap().clear();
        self.peers.checks.lock().unwrap().clear();
    }

    fn last_send(&self) -> (String, HeaderMap, Value) {
        let sends = self.peers.sends.lock().unwrap();
        let (path, headers, body) = sends.last().expect("no upstream send");
        let body = serde_json::from_slice(body).unwrap();
        (path.clone(), headers.clone(), body)
    }

    fn last_check(&self) -> Value {
        self.peers.checks.lock().unwrap().last().cloned().unwrap()
    }
}

#[tokio::test]
async fn configured_output_token_ceilings_reject_locally_without_changing_accepted_calls() {
    let gateway = Gateway::start_with_channels(false, TestChannels::MultiWithCeilings).await;
    // The alpha/beta aliases resolve to the same provider model on separate deployments.
    for (route, model, field, requested, expected_ceiling) in [
        ("chat", "alpha/alias", "max_tokens", Some(129), Some(128)),
        (
            "chat",
            "alpha/alias",
            "max_completion_tokens",
            Some(129),
            Some(128),
        ),
        (
            "responses",
            "alpha/alias",
            "max_output_tokens",
            Some(129),
            Some(128),
        ),
        ("chat", "beta/alias", "max_tokens", Some(257), Some(256)),
        ("chat", "beta/alias", "max_tokens", Some(129), None),
        ("chat", "alpha/alias", "max_tokens", Some(128), None),
        (
            "chat",
            "alpha/alias",
            "max_completion_tokens",
            Some(127),
            None,
        ),
        ("chat", "alpha/alias", "max_tokens", None, None),
        ("chat", "alpha/unconfigured", "max_tokens", Some(999), None),
        (
            "responses",
            "alpha/alias",
            "max_output_tokens",
            Some(128),
            None,
        ),
        ("responses", "alpha/alias", "max_output_tokens", None, None),
    ] {
        gateway.clear();
        let mut body = if route == "chat" {
            json!({"model": model, "messages": [{"role": "user", "content": "hello"}]})
        } else {
            json!({"model": model, "input": [{"role": "user", "content": "hello"}]})
        };
        if let Some(requested) = requested {
            body[field] = json!(requested);
        }
        let response = if route == "chat" {
            gateway.chat_with_body(&[], body).await
        } else {
            gateway.response_with_body(&[], body).await
        };
        let case = format!("{route} {model} {field}={requested:?}");
        if let Some(ceiling) = expected_ceiling {
            assert_eq!(response.status(), 400, "{case}");
            let error: Value = response.json().await.unwrap();
            assert_eq!(error["error"], "output_token_limit_exceeded", "{case}");
            assert_eq!(error["field"], field, "{case}");
            assert_eq!(error["maximum"], ceiling, "{case}");
            assert!(gateway.peers.sends.lock().unwrap().is_empty(), "{case}");
            assert!(gateway.peers.checks.lock().unwrap().is_empty(), "{case}");
        } else {
            assert_eq!(response.status(), 200, "{case}");
            let sends = gateway.peers.sends.lock().unwrap();
            assert_eq!(sends.len(), 1, "{case}");
            let (provider_path, _, sent) = &sends[0];
            let (channel, alias) = model.split_once('/').unwrap();
            assert!(provider_path.starts_with(&format!("/{channel}/")), "{case}");
            let sent_json: Value = serde_json::from_slice(sent).unwrap();
            let expected_model = if alias == "alias" {
                "same-upstream-model"
            } else {
                alias
            };
            assert_eq!(sent_json["model"], expected_model, "{case}");
            if let Some(requested) = requested {
                assert_eq!(sent_json[field], requested, "{case}");
            } else {
                assert!(sent_json.get(field).is_none(), "{case}");
            }
            let checks = gateway.peers.checks.lock().unwrap();
            assert_eq!(checks.len(), 2, "{case}");
            assert_eq!(checks[0]["phase"], "before_send", "{case}");
            assert_eq!(
                checks[0]["payload"]["body"].as_str().unwrap().as_bytes(),
                sent.as_ref(),
                "{case}"
            );
            assert_eq!(checks[1]["phase"], "before_release", "{case}");
        }
    }
}

#[tokio::test]
async fn explicit_selection_and_model_routing_stay_on_the_chosen_channel() {
    let gateway = Gateway::start().await;

    let response = gateway
        .chat(&[("X-PowerContext-Channel", "beta")], "shared")
        .await;
    assert_eq!(response.status(), 200);
    let (path, headers, body) = gateway.last_send();
    assert_eq!(path, "/beta/v1/chat/completions");
    assert_eq!(headers["authorization"], "Bearer beta-key");
    assert_eq!(body["model"], "beta-upstream");
    assert_eq!(gateway.last_check()["target_profile"], "beta-profile");

    gateway.clear();
    let response = gateway.chat(&[], "alpha/shared").await;
    assert_eq!(response.status(), 200);
    let (path, headers, body) = gateway.last_send();
    assert_eq!(path, "/alpha/v1/chat/completions");
    assert_eq!(headers["authorization"], "Bearer alpha-key");
    assert_eq!(body["model"], "alpha-upstream");
    assert_eq!(gateway.last_check()["target_profile"], "alpha-profile");

    gateway.clear();
    let response = gateway.chat(&[], "org/model").await;
    assert_eq!(response.status(), 200);
    let (path, _, body) = gateway.last_send();
    assert_eq!(path, "/beta/v1/chat/completions");
    assert_eq!(body["model"], "org-upstream");

    gateway.clear();
    let response = gateway.chat(&[], "legacy/model").await;
    assert_eq!(response.status(), 200);
    let (path, _, body) = gateway.last_send();
    assert_eq!(path, "/alpha/v1/chat/completions");
    assert_eq!(body["model"], "legacy-upstream");

    gateway.clear();
    let response = gateway
        .chat(&[("X-PowerContext-Channel", "alpha")], "shared")
        .await;
    assert_eq!(response.status(), 200);
    let (path, _, body) = gateway.last_send();
    assert_eq!(path, "/alpha/v1/chat/completions");
    assert_eq!(body["model"], "alpha-upstream");
}

#[tokio::test]
async fn named_channels_report_upstream_observations_in_one_gateway_scrape() {
    let gateway = Gateway::start().await;
    let responses = tokio::join!(
        gateway.chat(&[], "alpha/shared"),
        gateway.response(&[], "beta/shared"),
    );
    for response in [responses.0, responses.1] {
        response.error_for_status().unwrap().bytes().await.unwrap();
    }

    let metrics = gateway
        .client
        .get(format!(
            "{}/metrics",
            gateway.base.strip_suffix("/v1").unwrap()
        ))
        .send()
        .await
        .unwrap()
        .error_for_status()
        .unwrap()
        .text()
        .await
        .unwrap();
    for sample in [
        r#"powercontext_gateway_upstream_http_responses_total{route="chat_completions",status_class="2xx"} 1"#,
        r#"powercontext_gateway_upstream_http_responses_total{route="responses",status_class="2xx"} 1"#,
        "powercontext_gateway_request_body_bytes_count 2",
        "powercontext_gateway_response_complete_ms_count 2",
    ] {
        assert!(
            metrics.lines().any(|line| line == sample),
            "missing {sample}"
        );
    }
}

#[tokio::test]
async fn named_api_key_channel_routes_an_empty_model_without_advertising_it() {
    let gateway = Gateway::start_with_channels(false, TestChannels::NamedDefault).await;
    let list = gateway
        .client
        .get(format!("{}/models", gateway.base))
        .bearer_auth("gateway-test-key")
        .send()
        .await
        .unwrap();
    assert_eq!(list.status(), 200);
    assert_eq!(
        list.json::<Value>().await.unwrap(),
        json!({"object":"list","data":[]})
    );

    assert_eq!(gateway.chat(&[], "").await.status(), 200);
    let (path, headers, body) = gateway.last_send();
    assert_eq!(path, "/alpha/v1/chat/completions");
    assert_eq!(headers["authorization"], "Bearer alpha-key");
    assert_eq!(body["model"], "provider-default");
}

#[tokio::test]
async fn default_prefix_is_literal_unless_the_channel_is_explicitly_configured() {
    let legacy = Gateway::start_with_channels(false, TestChannels::Legacy).await;
    let response = legacy.chat(&[], "default/foo").await;
    assert_eq!(response.status(), 200);
    let (path, _, body) = legacy.last_send();
    assert_eq!(path, "/legacy/v1/chat/completions");
    assert_eq!(body["model"], "default/foo");

    let named = Gateway::start_with_channels(false, TestChannels::NamedDefault).await;
    let response = named.chat(&[], "default/foo").await;
    assert_eq!(response.status(), 200);
    let (path, _, body) = named.last_send();
    assert_eq!(path, "/alpha/v1/chat/completions");
    assert_eq!(body["model"], "foo");
}

#[tokio::test]
async fn overlapping_models_require_explicit_selection_and_bad_channels_fail_clearly() {
    let gateway = Gateway::start().await;

    let response = gateway.chat(&[], "shared").await;
    assert_eq!(response.status(), 400);
    assert_eq!(
        response.json::<Value>().await.unwrap()["error"],
        "ambiguous_model"
    );
    assert!(gateway.peers.sends.lock().unwrap().is_empty());

    let response = gateway
        .chat(&[("X-PowerContext-Channel", "missing")], "shared")
        .await;
    assert_eq!(response.status(), 400);
    assert_eq!(
        response.json::<Value>().await.unwrap()["error"],
        "unknown_channel"
    );

    let response = gateway
        .chat(
            &[
                ("X-PowerContext-Channel", "alpha"),
                ("X-PowerContext-Channel", "beta"),
            ],
            "shared",
        )
        .await;
    assert_eq!(response.status(), 400);
    assert_eq!(
        response.json::<Value>().await.unwrap()["error"],
        "invalid_channel"
    );
    assert!(gateway.peers.sends.lock().unwrap().is_empty());

    // A default channel still routes unlisted bare model names.
    gateway.clear();
    let response = gateway.chat(&[], "unlisted-model").await;
    assert_eq!(response.status(), 200);
    let (path, _, body) = gateway.last_send();
    assert_eq!(path, "/alpha/v1/chat/completions");
    assert_eq!(body["model"], "unlisted-model");
}

#[tokio::test]
async fn slash_alias_and_channel_qualifier_do_not_silently_choose_an_account() {
    let gateway = Gateway::start().await;
    let ambiguous = gateway.chat(&[], "alpha/special").await;
    assert_eq!(ambiguous.status(), 400);
    assert_eq!(
        ambiguous.json::<Value>().await.unwrap()["error"],
        "ambiguous_model"
    );

    let conflicting = gateway
        .chat(&[("X-PowerContext-Channel", "beta")], "alpha/shared")
        .await;
    assert_eq!(conflicting.status(), 400);
    assert_eq!(
        conflicting.json::<Value>().await.unwrap()["error"],
        "conflicting_channel"
    );
    assert!(gateway.peers.sends.lock().unwrap().is_empty());

    let literal = gateway
        .chat(&[("X-PowerContext-Channel", "beta")], "alpha/special")
        .await;
    assert_eq!(literal.status(), 200);
    let (path, _, body) = gateway.last_send();
    assert_eq!(path, "/beta/v1/chat/completions");
    assert_eq!(body["model"], "beta-literal-model");

    let qualified = gateway
        .chat(&[("X-PowerContext-Channel", "alpha")], "alpha/special")
        .await;
    assert_eq!(qualified.status(), 200);
    let (path, _, body) = gateway.last_send();
    assert_eq!(path, "/alpha/v1/chat/completions");
    assert_eq!(body["model"], "special");
}

#[tokio::test]
async fn provider_managed_continuation_uses_the_original_scope_and_channel() {
    let gateway = Gateway::start().await;
    let alpha = [("X-PowerContext-Channel", "alpha")];
    let beta = [("X-PowerContext-Channel", "beta")];
    let foreign_scope = [
        ("X-PowerContext-Channel", "alpha"),
        ("X-PowerContext-Scope-ID", "another-scope"),
    ];
    let (first_alpha, first_beta) = tokio::join!(
        gateway.response(&alpha, "shared"),
        gateway.response(&beta, "shared")
    );
    assert_eq!(first_alpha.status(), 200);
    assert_eq!(
        first_alpha.json::<Value>().await.unwrap()["id"],
        "resp-alpha"
    );
    assert_eq!(first_beta.status(), 200);
    assert_eq!(first_beta.json::<Value>().await.unwrap()["id"], "resp-beta");

    for (field, id) in [
        ("previous_response_id", "resp-alpha"),
        ("conversation", "conv-alpha"),
    ] {
        let mut next =
            json!({"model": "shared", "input": [{"role": "user", "content": "continue"}]});
        next[field] = json!(id);
        gateway.clear();
        for headers in [&beta[..], &foreign_scope[..]] {
            let rejected = gateway.response_with_body(headers, next.clone()).await;
            assert_eq!(rejected.status(), 409);
            assert_eq!(
                rejected.json::<Value>().await.unwrap()["error"],
                "continuation_channel_unverified"
            );
        }
        assert!(gateway.peers.sends.lock().unwrap().is_empty());
        assert!(gateway.peers.checks.lock().unwrap().is_empty());

        let accepted = gateway.response_with_body(&alpha, next).await;
        assert_eq!(accepted.status(), 200);
        let (path, _, body) = gateway.last_send();
        assert_eq!(path, "/alpha/v1/responses");
        assert_eq!(body[field], id);
        assert_eq!(gateway.last_check()["target_profile"], "alpha-profile");
    }
}

#[tokio::test]
async fn named_channels_keep_recall_capture_and_delayed_prefix_on_the_original_channel() {
    let gateway = Gateway::start_with_memory(true).await;
    for channel in ["alpha", "beta"] {
        let response = gateway
            .chat(
                &[
                    ("X-PowerContext-Channel", channel),
                    ("X-PowerContext-Conversation-ID", "same-host-conversation"),
                ],
                "shared",
            )
            .await;
        assert_eq!(response.status(), 200);
    }
    let (alpha_source_id, beta_source_id, alpha_handle, beta_handle) = {
        let captures = gateway.peers.captures.lock().unwrap();
        assert_eq!(captures.len(), 2);
        let source = |index: usize, field: &str| captures[index]["sources"][0][field].clone();
        let handle = |index: usize| {
            captures[index]["sources"][0]["metadata"]["prefix_handle"]
                .as_str()
                .expect("capture should include a prefix")
                .to_owned()
        };
        (
            source(0, "source_id"),
            source(1, "source_id"),
            handle(0),
            handle(1),
        )
    };
    assert!(alpha_source_id.is_string());
    assert!(beta_source_id.is_string());
    assert_ne!(alpha_source_id, beta_source_id);
    assert_eq!(gateway.peers.prepares.lock().unwrap().len(), 2);

    for (channel, handle, binding) in [
        ("beta", beta_handle, "fixture-reuse-2"),
        ("alpha", alpha_handle, "fixture-reuse-1"),
    ] {
        gateway.clear();
        let response = gateway.extract(&handle).await;
        assert_eq!(response.status(), 200);
        assert_eq!(response.json::<Value>().await.unwrap()["text"], "ok");
        assert_eq!(
            gateway.last_send().0,
            format!("/{channel}/v1/chat/completions")
        );
        let checks = gateway.peers.checks.lock().unwrap();
        assert_eq!(checks[0]["target_profile"], format!("{channel}-profile"));
        assert_eq!(checks[0]["prepared_contexts"][0]["binding"], binding);
    }
    assert_eq!(gateway.peers.prepares.lock().unwrap().len(), 2);
    assert_eq!(gateway.peers.captures.lock().unwrap().len(), 2);
}

#[tokio::test]
async fn retained_prefix_extraction_enforces_the_original_channel_and_model_ceiling() {
    let gateway = Gateway::start_with_channels(true, TestChannels::MultiWithCeilings).await;
    for (model, route, field, initial_limit, ceiling) in [
        (
            "alpha/alias",
            "chat/completions",
            "max_tokens",
            Some(64),
            Some(128),
        ),
        (
            "beta/alias",
            "responses",
            "max_output_tokens",
            Some(64),
            Some(256),
        ),
        (
            "alpha/unconfigured",
            "chat/completions",
            "max_completion_tokens",
            None,
            None,
        ),
    ] {
        let conversation = model.replace('/', "-");
        let headers = [("X-PowerContext-Conversation-ID", conversation.as_str())];
        let mut body = if route == "responses" {
            json!({"model": model, "input": [{"role": "user", "content": "hello"}], "store": false})
        } else {
            json!({"model": model, "messages": [{"role": "user", "content": "hello"}]})
        };
        if let Some(initial_limit) = initial_limit {
            body[field] = json!(initial_limit);
        }
        let captured = if route == "responses" {
            gateway.response_with_body(&headers, body).await
        } else {
            gateway.chat_with_body(&headers, body).await
        };
        assert_eq!(captured.status(), 200, "{model}");
        let (channel, _) = model.split_once('/').unwrap();
        let (n_captures, handle) = {
            let captures = gateway.peers.captures.lock().unwrap();
            let handle = captures.last().unwrap()["sources"][0]["metadata"]["prefix_handle"]
                .as_str()
                .expect("capture should include a prefix")
                .to_owned();
            (captures.len(), handle)
        };
        let cases = if let Some(ceiling) = ceiling {
            vec![
                (Some(ceiling + 1), Some(ceiling)),
                (Some(ceiling), None),
                (None, None),
            ]
        } else {
            vec![(Some(129), None), (None, None)]
        };
        for (limit, rejected_maximum) in cases {
            gateway.clear();
            let response = gateway.extract_with_limit(&handle, limit).await;
            let case = format!("{model}, extraction max_output_tokens={limit:?}");
            if let Some(maximum) = rejected_maximum {
                assert_eq!(response.status(), 400, "{case}");
                let body = response.json::<Value>().await.unwrap();
                assert_eq!(body["error"], "output_token_limit_exceeded", "{case}");
                assert_eq!(body["field"], "max_output_tokens", "{case}");
                assert_eq!(body["maximum"], maximum, "{case}");
                assert!(gateway.peers.sends.lock().unwrap().is_empty(), "{case}");
                assert!(gateway.peers.checks.lock().unwrap().is_empty(), "{case}");
            } else {
                assert_eq!(response.status(), 200, "{case}");
                assert_eq!(gateway.peers.sends.lock().unwrap().len(), 1, "{case}");
                let (path, headers, sent) = gateway.last_send();
                assert_eq!(path, format!("/{channel}/v1/{route}"), "{case}");
                assert_eq!(
                    headers["authorization"],
                    format!("Bearer {channel}-key"),
                    "{case}"
                );
                assert_eq!(
                    sent["model"],
                    if ceiling.is_some() {
                        "same-upstream-model"
                    } else {
                        "unconfigured"
                    },
                    "{case}"
                );
                assert_eq!(
                    sent.get(field).cloned(),
                    limit.or(initial_limit).map(|n| json!(n)),
                    "{case}"
                );
                let checks = gateway.peers.checks.lock().unwrap();
                assert_eq!(checks.len(), 2, "{case}");
                assert_eq!(checks[0]["phase"], "before_send", "{case}");
                assert_eq!(
                    checks[0]["target_profile"],
                    format!("{channel}-profile"),
                    "{case}"
                );
                assert_eq!(checks[1]["phase"], "before_release", "{case}");
            }
            assert_eq!(
                gateway.peers.captures.lock().unwrap().len(),
                n_captures,
                "{case}"
            );
        }
    }
}

#[tokio::test]
async fn named_channels_share_the_retained_prefix_budget() {
    const RETAINED_TURNS: usize = 64;
    let gateway = Gateway::start_with_memory(true).await;
    let mut handles = Vec::new();
    for turn in 0..=RETAINED_TURNS {
        // The last turn on beta evicts the oldest turn on alpha.
        let channel = if turn == 0 { "alpha" } else { "beta" };
        let conversation = format!("fixture-turn-{turn}");
        let response = gateway
            .chat(
                &[
                    ("X-PowerContext-Channel", channel),
                    ("X-PowerContext-Conversation-ID", &conversation),
                ],
                "shared",
            )
            .await;
        assert_eq!(response.status(), 200);
        let captures = gateway.peers.captures.lock().unwrap();
        assert_eq!(captures.len(), turn + 1);
        handles.push(
            captures[turn]["sources"][0]["metadata"]["prefix_handle"]
                .as_str()
                .expect("capture should include a prefix")
                .to_owned(),
        );
    }

    gateway.clear();
    let evicted = gateway.extract(&handles[0]).await;
    assert_eq!(evicted.status(), 404);
    assert_eq!(
        evicted.json::<Value>().await.unwrap()["error"],
        "prefix_unavailable"
    );
    assert!(gateway.peers.sends.lock().unwrap().is_empty());

    for handle in [&handles[1], &handles[RETAINED_TURNS]] {
        assert_eq!(gateway.extract(handle).await.status(), 200);
        assert_eq!(gateway.last_send().0, "/beta/v1/chat/completions");
    }
}

#[tokio::test]
async fn stateless_tool_turns_reuse_their_own_channel_binding() {
    let gateway = Gateway::start_with_memory(true).await;
    let mut turns = Vec::new();
    for channel in ["alpha", "beta"] {
        let headers = [
            ("X-PowerContext-Channel", channel),
            (
                "X-PowerContext-Conversation-ID",
                "same-host-tool-conversation",
            ),
        ];
        let first = json!({"model": "shared",
            "messages": [{"role": "user", "content": "Read the fake number."}],
            "tools": [{"type": "function", "function": {"name": "get_fixture_value",
                "description": "Get the number from the local fixture.",
                "parameters": {"type": "object", "properties": {}}}}]
        });
        let response = gateway.chat_with_body(&headers, first.clone()).await;
        assert_eq!(response.status(), 200);
        let payload = response.json::<Value>().await.unwrap();
        let assistant = payload["choices"][0]["message"].clone();
        let id = format!("call-{channel}");
        assert_eq!(assistant["tool_calls"][0]["id"], id);
        turns.push((channel, headers, first, assistant, id));
    }
    assert!(gateway.peers.captures.lock().unwrap().is_empty());
    assert_eq!(gateway.peers.prepares.lock().unwrap().len(), 2);

    for (channel, headers, mut request, assistant, id) in turns.into_iter().rev() {
        request["messages"].as_array_mut().unwrap().extend([
            assistant,
            json!({"role": "tool", "tool_call_id": id, "content": "7"}),
        ]);
        gateway.clear();
        let response = gateway.chat_with_body(&headers, request).await;
        assert_eq!(response.status(), 200);
        assert_eq!(
            response.json::<Value>().await.unwrap()["choices"][0]["message"]["content"],
            "ok"
        );
        let (path, _, body) = gateway.last_send();
        assert_eq!(path, format!("/{channel}/v1/chat/completions"));
        let last = body["messages"].as_array().unwrap().last().unwrap();
        assert_eq!(last["tool_call_id"], id);
        let checks = gateway.peers.checks.lock().unwrap();
        assert_eq!(checks[0]["target_profile"], format!("{channel}-profile"));
        assert_eq!(
            checks[0]["prepared_contexts"][0]["binding"],
            if channel == "alpha" {
                "fixture-reuse-1"
            } else {
                "fixture-reuse-2"
            }
        );
    }
    assert_eq!(gateway.peers.captures.lock().unwrap().len(), 2);
    assert_eq!(gateway.peers.prepares.lock().unwrap().len(), 2);
}

#[tokio::test]
async fn a_subscription_channel_coexists_without_affecting_api_key_channels() {
    let gateway = Gateway::start().await;

    let response = gateway
        .chat(&[("X-PowerContext-Channel", "codex")], "codex-model")
        .await;
    assert_eq!(response.status(), 501);
    assert_eq!(
        response.json::<Value>().await.unwrap()["error"],
        "chat_route_disabled"
    );
    assert!(gateway.peers.sends.lock().unwrap().is_empty());

    // A second, distinct subscription adapter is configured in the same
    // process without affecting the first one or API-key channels.
    let response = gateway
        .response(&[("X-PowerContext-Channel", "gemini")], "gemini-model")
        .await;
    assert_eq!(response.status(), 501);
    assert_eq!(
        response.json::<Value>().await.unwrap()["error"],
        "responses_route_disabled"
    );
    assert!(gateway.peers.sends.lock().unwrap().is_empty());

    let response = gateway.chat(&[], "alpha/shared").await;
    assert_eq!(response.status(), 200);
    let (path, _, body) = gateway.last_send();
    assert_eq!(path, "/alpha/v1/chat/completions");
    assert_eq!(body["model"], "alpha-upstream");
}

#[tokio::test]
async fn discovery_recovery_publishes_all_channels_without_unconfirmed_sends() {
    let gateway = Gateway::start_config(false, TestChannels::Multi, true).await;
    let models = || async {
        gateway
            .client
            .get(format!("{}/models", gateway.base))
            .bearer_auth("gateway-test-key")
            .send()
            .await
            .unwrap()
            .error_for_status()
            .unwrap()
            .json::<Value>()
            .await
            .unwrap()
    };
    assert_eq!(models().await, json!({"object":"list", "data":[]}));
    let alpha = [("X-PowerContext-Channel", "alpha")];
    let beta = [("X-PowerContext-Channel", "beta")];
    for channel in [&alpha[..], &beta[..]] {
        let before = gateway.response(channel, "shared").await;
        assert_eq!(before.status(), 503);
    }
    assert!(gateway.peers.sends.lock().unwrap().is_empty());
    gateway.peers.discovery_ready.store(true, Ordering::Release);
    let health = gateway.base.replace("/gateway/v1", "/healthz");
    wait_for_model_ready(&gateway, &health).await;
    let list = models().await;
    assert_eq!(list["data"][0]["id"], "codex-model");
    assert_eq!(list["data"][1]["id"], "gemini-model");
    let (first, second) = tokio::join!(
        gateway.response(&alpha, "shared"),
        gateway.response(&beta, "shared")
    );
    assert_eq!(first.json::<Value>().await.unwrap()["id"], "resp-alpha");
    assert_eq!(second.json::<Value>().await.unwrap()["id"], "resp-beta");
    assert_eq!(gateway.peers.sends.lock().unwrap().len(), 2);
    assert!(gateway.peers.checks.lock().unwrap().is_empty());
}

#[tokio::test]
async fn live_responses_register_continuation_on_the_original_channel_and_scope() {
    let gateway = Gateway::start_config(false, TestChannels::Multi, true).await;
    gateway.peers.discovery_ready.store(true, Ordering::Release);
    let health = gateway.base.replace("/gateway/v1", "/healthz");
    wait_for_model_ready(&gateway, &health).await;
    let alpha = [("X-PowerContext-Channel", "alpha")];
    let beta = [("X-PowerContext-Channel", "beta")];
    let wrong_scope = [
        ("X-PowerContext-Channel", "alpha"),
        ("X-PowerContext-Scope-ID", "wrong"),
    ];
    let mut stream = gateway
        .response_with_body(
            &alpha,
            json!({"model":"shared", "input":"start", "stream":true}),
        )
        .await;
    assert_eq!(stream.status(), 200);
    let chunk = stream.chunk().await.unwrap().unwrap();
    assert!(String::from_utf8_lossy(&chunk).contains("event: response.completed"));
    // Continue immediately after the terminal frame, without waiting for EOF.
    for (field, id) in [
        ("previous_response_id", "resp-alpha"),
        ("conversation", "conv-alpha"),
    ] {
        let body = json!({"model":"shared", "input":"continue", (field):id});
        for channel in [&beta[..], &wrong_scope[..]] {
            assert_eq!(
                gateway
                    .response_with_body(channel, body.clone())
                    .await
                    .status(),
                409
            );
        }
        assert_eq!(gateway.response_with_body(&alpha, body).await.status(), 200);
    }
    let sends = gateway.peers.sends.lock().unwrap();
    assert_eq!(sends.len(), 3);
    assert!(sends
        .iter()
        .all(|(path, _, _)| path == "/alpha/v1/responses"));
}

async fn wait_for_model_ready(gateway: &Gateway, health: &str) {
    tokio::time::timeout(Duration::from_secs(8), async {
        loop {
            let report: Value = gateway
                .client
                .get(health)
                .send()
                .await
                .unwrap()
                .json()
                .await
                .unwrap();
            if report["model_ready"] == true {
                break;
            }
            tokio::time::sleep(Duration::from_millis(25)).await;
        }
    })
    .await
    .unwrap();
}
