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

//! Unit-only mixed-channel fixture. Nothing connects to a provider. The real
//! router, per-channel executor, request rendering, target checks and client
//! response framing run. Kimi uses a local SSE peer. OAuth and real Core are not exercised.

use crate::{channels::Channel, AppState, TargetPosture};
use axum::{
    body::{to_bytes, Body},
    extract::State,
    http::{header, Request, StatusCode},
    routing::post,
    Json, Router,
};
use pc_gateway_auth::Subscription;
use pc_gateway_core::{DegradePolicy, Executor, HttpGateClient};
use pc_gateway_transport::{
    AdmittedSend, GatewayTransport, RawResponse, SendOutcome, Transport, TransportObservation,
};
use serde_json::{json, Value};
use std::{
    future::IntoFuture,
    num::NonZeroU32,
    sync::{Arc, Mutex},
    time::Duration,
};
use tokio::sync::Barrier;
use tower::ServiceExt;

pub enum ChannelTransport {
    Native(GatewayTransport),
    Synthetic(FixtureTransport),
    KimiLoopback(std::net::SocketAddr),
}

impl Transport for ChannelTransport {
    async fn send(&self, send: AdmittedSend) -> SendOutcome {
        self.send_observed(send, &mut TransportObservation::default())
            .await
    }

    async fn send_observed(
        &self,
        send: AdmittedSend,
        observation: &mut TransportObservation,
    ) -> SendOutcome {
        match self {
            Self::Native(native) => native.send_observed(send, observation).await,
            Self::Synthetic(fixture) => fixture.send_observed(send, observation).await,
            Self::KimiLoopback(addr) => {
                // Only the credential-free fixture can redirect an approved Kimi target.
                assert!(addr.ip().is_loopback());
                assert!(send.headers.is_empty());
                let path = send
                    .target_url
                    .strip_prefix("https://api.kimi.com/coding/v1/")
                    .unwrap();
                let target_url = format!("http://{addr}/{path}");
                crate::channel_transport(Some(Subscription::Kimi), Some(None), false)
                    .with_independent(true)
                    .send_observed(AdmittedSend { target_url, ..send }, observation)
                    .await
            }
        }
    }

    async fn cancel(&self, send: &AdmittedSend) {
        if let Self::Native(native) = self {
            native.cancel(send).await;
        }
    }
}

struct FixtureCase {
    id: &'static str,
    subscription: Option<Subscription>,
    protocol: &'static str,
    target: &'static str,
    model: &'static str,
}

fn cases() -> [FixtureCase; 4] {
    [
        FixtureCase {
            id: "opencode-go",
            subscription: None,
            protocol: "openai-chat",
            target: "https://opencode.ai/inference/go/openai/v1/chat/completions",
            model: "deepseek-v4.1-flash",
        },
        FixtureCase {
            id: "codex",
            subscription: Some(Subscription::Codex),
            protocol: "openai-responses",
            target: Subscription::Codex.default_targets().1,
            model: "codex-fixture-model",
        },
        FixtureCase {
            id: "second-api",
            subscription: None,
            protocol: "openai-chat",
            target: "https://second-api.invalid/v1/chat/completions",
            model: "second-api-fixture-model",
        },
        FixtureCase {
            id: "gemini",
            subscription: Some(Subscription::Gemini),
            protocol: "google-codeassist-chat",
            target: Subscription::Gemini.default_targets().0,
            model: "gemini-fixture-model",
        },
    ]
}

pub struct FixtureTransport {
    case: FixtureCase,
    shared: Arc<Fixture>,
}

struct Fixture {
    barrier: Barrier,
    admissions: Mutex<Vec<String>>,
    releases: Mutex<Vec<String>>,
}

impl Transport for FixtureTransport {
    async fn send(&self, send: AdmittedSend) -> SendOutcome {
        let id = self.case.id;
        assert_eq!(send.binding, format!("fixture-{id}"));
        assert_eq!(send.target_url, self.case.target);
        let body: Value = serde_json::from_slice(&send.payload).unwrap();
        assert_eq!(body["model"], self.case.model);
        let authorization = send
            .headers
            .iter()
            .find(|(name, _)| name.eq_ignore_ascii_case("authorization"));
        match self.case.subscription {
            None => {
                assert_eq!(
                    authorization.unwrap().1,
                    format!("Bearer fixture-placeholder-{id}")
                );
                assert_eq!(body["messages"][0]["role"], "user");
            }
            Some(Subscription::Codex) => {
                assert!(authorization.is_none());
                assert_eq!(body["stream"], true);
                assert_eq!(body["store"], false);
                assert_eq!(body["instructions"], "You are Codex.");
                assert_eq!(body["input"][0]["role"], "user");
            }
            Some(Subscription::Gemini) => {
                assert!(authorization.is_none());
                assert_eq!(body["project"], "unit-fixture-project");
                assert_eq!(body["request"]["contents"][0]["role"], "user");
            }
            _ => unreachable!("unsupported adapter in this fixture"),
        }

        // All fixture sends must be in flight within the same router.
        self.shared.barrier.wait().await;
        let payload = if self.case.subscription == Some(Subscription::Codex) {
            json!({
                "id": "resp-fixture-codex", "object": "response", "status": "completed",
                "output": [{"type": "message", "role": "assistant",
                    "content": [{"type": "output_text", "text": "reply-codex"}]}],
                "usage": {"input_tokens": 1, "output_tokens": 1}
            })
        } else {
            json!({
                "id": format!("chatcmpl-fixture-{id}"), "object": "chat.completion",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": format!("reply-{id}")}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}
            })
        };
        SendOutcome::Delivered(RawResponse {
            status: 200,
            body: serde_json::to_vec(&payload).unwrap().into(),
            upstream_payload: None,
            content_type: "application/json".into(),
            response_first_byte_ms: None,
            response_complete_ms: None,
            usage: payload.get("usage").cloned(),
        })
    }

    async fn cancel(&self, _send: &AdmittedSend) {}
}

async fn check(State(fixture): State<Arc<Fixture>>, Json(request): Json<Value>) -> Json<Value> {
    let phase = request["phase"].as_str().unwrap();
    let mut verdict = json!({
        "schema": "powercontext.context-check.v1", "phase": phase, "decision": "allow",
        "reason_codes": [], "coverage": {"profile": "text-and-tools.v1", "complete": true},
        "policy_version": "fixture", "valid_until": "2999-01-01T00:00:00Z"
    });
    if phase == "before_send" {
        let profile = request["target_profile"].as_str().unwrap();
        let case = cases().into_iter().find(|case| case.id == profile).unwrap();
        let checked: Value =
            serde_json::from_str(request["payload"]["body"].as_str().unwrap()).unwrap();
        assert_eq!(checked["model"], case.model);
        assert!(request["payload"]["headers"].get("authorization").is_none());
        fixture.admissions.lock().unwrap().push(profile.to_owned());
        verdict["target_endpoint"] = json!(case.target);
        verdict["target_protocol"] = json!(case.protocol);
        verdict["binding"] = json!(format!("fixture-{profile}"));
    } else {
        assert_eq!(phase, "before_release");
        let binding = request["request_binding"].as_str().unwrap();
        assert_eq!(
            binding,
            format!("fixture-{}", request["target_profile"].as_str().unwrap())
        );
        fixture.releases.lock().unwrap().push(binding.to_owned());
        verdict["binding"] = json!(binding);
    }
    Json(verdict)
}

async fn request(app: Router, id: &str, responses: bool) -> (StatusCode, String) {
    let route = if responses {
        "responses"
    } else {
        "chat/completions"
    };
    let body = if responses {
        json!({"model": "shared", "stream": true, "input": [{"role": "user", "content": "hello"}]})
    } else {
        json!({"model": "shared", "messages": [{"role": "user", "content": "hello"}]})
    };
    let response = app
        .oneshot(
            Request::post(format!("/gateway/v1/{route}"))
                .header(header::CONTENT_TYPE, "application/json")
                .header("x-powercontext-channel", id)
                .body(Body::from(body.to_string()))
                .unwrap(),
        )
        .await
        .unwrap();
    let status = response.status();
    let body = to_bytes(response.into_body(), 1024 * 1024).await.unwrap();
    (status, String::from_utf8(body.to_vec()).unwrap())
}

async fn run_mixed_gateway_fixture(active: usize) {
    let shared = Arc::new(Fixture {
        barrier: Barrier::new(active),
        admissions: Mutex::new(Vec::new()),
        releases: Mutex::new(Vec::new()),
    });
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let core = format!("http://{}", listener.local_addr().unwrap());
    let server = tokio::spawn(
        axum::serve(
            listener,
            Router::new()
                .route("/v1/context/check", post(check))
                .with_state(shared.clone()),
        )
        .into_future(),
    );
    let channels = cases()
        .into_iter()
        .take(active)
        .map(|case| {
            let id = case.id;
            let is_responses = case.protocol == "openai-responses";
            let subscription = case.subscription;
            let upstream_chat = if is_responses { "" } else { case.target }.into();
            let upstream_responses = if is_responses { case.target } else { "" }.into();
            let models = [("shared".into(), case.model.into())].into();
            let executor = Executor::new(
                crate::link::CoreLink::Http(
                    HttpGateClient::with_token(&core, None).with_target_resolution(true),
                ),
                ChannelTransport::Synthetic(FixtureTransport {
                    case,
                    shared: shared.clone(),
                }),
                NonZeroU32::new(1).unwrap(),
            )
            .with_target_binding(true);
            Arc::new(Channel {
                id: id.into(),
                profile: id.into(),
                responses_profile: id.into(),
                namespace_conversations: true,
                upstream_chat,
                upstream_responses,
                upstream_chat_api_key: if subscription.is_none() {
                    format!("fixture-placeholder-{id}")
                } else {
                    String::new()
                },
                upstream_responses_api_key: String::new(),
                subscription: None,
                fixture_subscription: subscription,
                models,
                prefix_extraction: false,
                executor: Arc::new(executor),
            })
        })
        .collect();
    let routes = crate::ModelRoutes::for_test(
        crate::channels::ChannelRegistry::new(channels, None).unwrap(),
    );
    let gateway = fixture_router(routes, TargetPosture::Bound);
    let ids = cases()
        .into_iter()
        .take(active)
        .map(|case| case.id)
        .collect::<Vec<_>>();
    let result = tokio::time::timeout(Duration::from_secs(5), async {
        let mut requests = tokio::task::JoinSet::new();
        for &id in &ids {
            let gateway = gateway.clone();
            requests.spawn(async move { (id, request(gateway, id, id == "codex").await) });
        }
        while let Some(completion) = requests.join_next().await {
            let (id, (status, body)) = completion.unwrap();
            assert_eq!(status, StatusCode::OK, "{id}: {body}");
            assert!(body.contains(&format!("reply-{id}")), "{id}: {body}");
            if id == "codex" {
                assert!(body.contains("event: response.completed"), "{body}");
            }
        }
    })
    .await;
    server.abort();
    result.expect("the fixture dispatches did not overlap");

    let mut expected = ids;
    expected.sort_unstable();
    let mut admissions = shared.admissions.lock().unwrap().clone();
    admissions.sort_unstable();
    assert_eq!(admissions, expected);
    let mut releases = shared.releases.lock().unwrap().clone();
    releases.sort_unstable();
    assert_eq!(
        releases,
        expected
            .into_iter()
            .map(|id| format!("fixture-{id}"))
            .collect::<Vec<_>>()
    );
}

#[tokio::test]
async fn codex_and_opencode_go_complete_in_one_gateway_fixture() {
    run_mixed_gateway_fixture(2).await;
}

#[tokio::test]
async fn two_api_and_two_subscription_adapters_complete_in_one_gateway_fixture() {
    run_mixed_gateway_fixture(4).await;
}

fn fixture_router(routes: crate::ModelRoutes, target_posture: TargetPosture) -> Router {
    let evidence = Arc::new(pc_gateway_evidence::NoopEvidenceSink);
    let state = AppState {
        models_upstream: None,
        telemetry: Arc::new(crate::telemetry::Telemetry::new(
            evidence.clone(),
            None,
            None,
        )),
        models: std::sync::OnceLock::from(routes),
        evidence,
        api_key: None,
        injection: crate::Injection::Off,
        inject_responses: false,
        inject_code: false,
        sediment: false,
        steering: None,
        default_scope: "fixture-scope".into(),
        target_posture,
        degrade: DegradePolicy::Pause,
    };
    crate::router(Arc::new(state), crate::proxy::ProxyState::from_env())
}

async fn kimi_stream(route: &str, body: Value, delta: &'static str, terminal: &'static str) {
    use futures_util::{stream, StreamExt};
    use tokio::{net::TcpListener, sync::Notify};

    let upstream = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = upstream.local_addr().unwrap();
    let release = Arc::new(Notify::new());
    let peer = Router::new().route(
        &format!("/{route}"),
        post({
            let release = release.clone();
            move |Json(request): Json<Value>| async move {
                assert_eq!(request["stream"], true);
                let chunks = stream::iter([Ok::<_, std::convert::Infallible>(delta)]).chain(
                    stream::once(async move {
                        release.notified().await;
                        Ok(terminal)
                    }),
                );
                (
                    [(header::CONTENT_TYPE, "text/event-stream")],
                    Body::from_stream(chunks),
                )
            }
        }),
    );
    let upstream = tokio::spawn(axum::serve(upstream, peer).into_future());
    let executor = Executor::new(
        crate::link::CoreLink::Http(HttpGateClient::with_token("http://127.0.0.1:1", None)),
        ChannelTransport::KimiLoopback(addr),
        NonZeroU32::MIN,
    )
    .with_core_enforcement(false)
    .with_independent(true);
    let (chat, responses) = Subscription::Kimi.default_targets();
    let channel = Arc::new(Channel {
        id: "kimi".into(),
        profile: "kimi".into(),
        responses_profile: "kimi".into(),
        namespace_conversations: false,
        upstream_chat: chat.into(),
        upstream_responses: responses.into(),
        upstream_chat_api_key: String::new(),
        upstream_responses_api_key: String::new(),
        subscription: None,
        fixture_subscription: Some(Subscription::Kimi),
        models: Default::default(),
        prefix_extraction: false,
        executor: Arc::new(executor),
    });
    let mut routes =
        crate::ModelRoutes::for_test(crate::channels::ChannelRegistry::for_test(channel));
    routes.independent = true;
    let app = fixture_router(routes, TargetPosture::Compatible);
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let url = format!(
        "http://{}/gateway/v1/{route}",
        listener.local_addr().unwrap()
    );
    let gateway = tokio::spawn(crate::connection::serve(
        listener,
        app,
        std::future::pending(),
    ));
    let mut reply = reqwest::Client::builder()
        .no_proxy()
        .timeout(Duration::from_secs(5))
        .build()
        .unwrap()
        .post(url)
        .json(&body)
        .send()
        .await
        .expect("Gateway must deliver data before the upstream finishes");
    assert_eq!(reply.status(), StatusCode::OK);
    let mut bytes = Vec::new();
    while bytes.len() < delta.len() {
        bytes.extend_from_slice(&reply.chunk().await.unwrap().unwrap());
    }
    assert_eq!(bytes, delta.as_bytes());
    release.notify_one();
    assert_eq!(reply.bytes().await.unwrap().as_ref(), terminal.as_bytes());
    gateway.abort();
    upstream.abort();
}

#[tokio::test]
async fn independent_kimi_chat_delivers_text_before_completion() {
    kimi_stream(
        "chat/completions",
        json!({"model":"kimi-for-coding","stream":true,"messages":[{"role":"user","content":"hello"}]}),
        "data: {\"choices\":[{\"index\":0,\"delta\":{\"content\":\"hello\"}}]}\n\n",
        "data: {\"choices\":[{\"index\":0,\"delta\":{},\"finish_reason\":\"stop\"}]}\n\ndata: [DONE]\n\n",
    ).await;
}

#[tokio::test]
async fn independent_kimi_responses_delivers_text_before_completion() {
    kimi_stream(
        "responses",
        json!({"model":"kimi-for-coding","stream":true,"input":"hello"}),
        "data: {\"type\":\"response.output_text.delta\",\"delta\":\"hello\"}\n\n",
        "data: {\"type\":\"response.completed\",\"response\":{\"status\":\"completed\",\"output\":[]}}\n\n",
    ).await;
}
