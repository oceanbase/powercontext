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
    extract::State,
    http::{HeaderMap, Uri},
    routing::post,
    Json, Router,
};
use serde_json::{json, Value};
use std::{
    process::{Child, Command, Stdio},
    sync::{Arc, Mutex},
    time::Duration,
};

#[derive(Default)]
struct Peers {
    sends: Mutex<Vec<(String, HeaderMap, Bytes)>>,
    checks: Mutex<Vec<Value>>,
}

async fn upstream(
    State(peers): State<Arc<Peers>>,
    uri: Uri,
    headers: HeaderMap,
    body: Bytes,
) -> Json<Value> {
    peers
        .sends
        .lock()
        .unwrap()
        .push((uri.path().to_owned(), headers, body));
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

impl Gateway {
    async fn start() -> Self {
        let peers = Arc::new(Peers::default());
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let peer_base = format!("http://{}", listener.local_addr().unwrap());
        let router = Router::new()
            .route("/v1/context/check", post(check))
            .route(
                "/v1/capabilities",
                axum::routing::get(|| async {
                    Json(json!({"context_protection": {
                        "check_versions": ["powercontext.context-check.v1"],
                        "payload_versions": ["powercontext.model-json-payload.v1"],
                        "reuse_versions": [], "reuse_families": [], "enforcing": true,
                        "limits": {"payload_bytes": 1_048_576, "binding_bytes": 8192,
                            "prepared_contexts": 16, "dependencies": 256,
                            "send_seconds": 60, "correlate_seconds": 300, "capture_batch_sources": 128}
                    }}))
                }),
            )
            .route("/alpha/v1/chat/completions", post(upstream))
            .route("/beta/v1/chat/completions", post(upstream))
            .route("/legacy/v1/chat/completions", post(upstream))
            .with_state(peers.clone());
        let server = tokio::spawn(async move { axum::serve(listener, router).await.unwrap() });
        let credentials = std::env::temp_dir().join(format!(
            "pc-gateway-multi-channel-{}.json",
            std::process::id()
        ));
        std::fs::write(
            &credentials,
            r#"{"auth_mode":"chatgpt","tokens":{"access_token":"synthetic","account_id":"acct"}}"#,
        )
        .unwrap();
        let channels = json!([
            {"id": "alpha", "profile": "alpha-profile",
             "upstream_url_chat": format!("{peer_base}/alpha/v1/chat/completions"),
             "upstream_api_key": "alpha-key",
             "models": {"shared": "alpha-upstream", "legacy/model": "legacy-upstream"}},
            {"id": "beta", "profile": "beta-profile",
             "upstream_url_chat": format!("{peer_base}/beta/v1/chat/completions"),
             "upstream_api_key": "beta-key",
             "models": {"shared": "beta-upstream", "org/model": "org-upstream"}},
            {"id": "codex", "profile": "codex-profile", "adapter": "codex",
             "subscription_credentials": credentials.to_str().unwrap(),
             "upstream_url_responses": "https://chatgpt.com/backend-api/codex/responses",
             "models": {"codex-model": "gpt-5-codex"}},
            {"id": "gemini", "profile": "gemini-profile", "adapter": "gemini",
             "subscription_credentials": "/synthetic/gemini-never-read.json",
             "upstream_url_chat": "https://cloudcode-pa.googleapis.com/v1internal:generateContent",
             "models": {"gemini-model": "gemini-3"}}
        ])
        .to_string();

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
            let mut child = Command::new(env!("CARGO_BIN_EXE_pc-gateway"))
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
                .env("PC_GATEWAY_CHANNELS", &channels)
                .env("PC_GATEWAY_DEFAULT_CHANNEL", "alpha")
                .env("PC_GATEWAY_API_KEY", "gateway-test-key")
                .env("PC_GATEWAY_INJECTION", "off")
                .env("PC_GATEWAY_SEDIMENT", "off")
                .env("PC_GATEWAY_STEERING", "off")
                .stdout(Stdio::null())
                .stderr(Stdio::null())
                .spawn()
                .unwrap();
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

    async fn chat(&self, headers: &[(&str, &str)], model: &str) -> reqwest::Response {
        let mut request = self
            .client
            .post(format!("{}/chat/completions", self.base))
            .bearer_auth("gateway-test-key")
            .json(&json!({
                "model": model,
                "messages": [{"role": "user", "content": "hello"}]
            }));
        for (name, value) in headers {
            request = request.header(*name, *value);
        }
        request.send().await.unwrap()
    }

    async fn response(&self, headers: &[(&str, &str)], model: &str) -> reqwest::Response {
        let mut request = self
            .client
            .post(format!("{}/responses", self.base))
            .bearer_auth("gateway-test-key")
            .json(&json!({
                "model": model,
                "input": [{"role": "user", "content": "hello"}]
            }));
        for (name, value) in headers {
            request = request.header(*name, *value);
        }
        request.send().await.unwrap()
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
