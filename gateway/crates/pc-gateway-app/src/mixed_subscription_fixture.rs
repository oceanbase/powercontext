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
//! response framing run. Streaming tests use a local SSE peer. OAuth and real
//! Core are not exercised.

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
    SubscriptionLoopback(Subscription, std::net::SocketAddr),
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
            Self::SubscriptionLoopback(kind, addr) => {
                // Only the credential-free fixture can redirect an approved subscription target.
                assert!(addr.ip().is_loopback());
                assert!(send.headers.is_empty());
                let (chat, responses) = kind.default_targets();
                let path = if send.target_url == chat {
                    "chat/completions"
                } else {
                    assert_eq!(send.target_url, responses);
                    "responses"
                };
                let target_url = format!("http://{addr}/{path}");
                crate::channel_transport(
                    Some(*kind),
                    Some(None),
                    false,
                    std::time::Duration::from_secs(120),
                )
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

fn cases() -> [FixtureCase; 5] {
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
        FixtureCase {
            id: "kimi",
            subscription: Some(Subscription::Kimi),
            protocol: "openai-chat",
            target: Subscription::Kimi.default_targets().0,
            model: "kimi-fixture-model",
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
            Some(Subscription::Kimi) => {
                assert!(authorization.is_none());
                assert_eq!(body["messages"][0]["role"], "user");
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
    let mut body = if responses {
        json!({"model": "shared", "stream": true, "input": [{"role": "user", "content": "hello"}]})
    } else {
        json!({"model": "shared", "messages": [{"role": "user", "content": "hello"}]})
    };
    let mut req = Request::post(format!("/gateway/v1/{route}"))
        .header(header::CONTENT_TYPE, "application/json");
    if id == "kimi" {
        // A picker sends the discovered ID without an explicit channel header.
        let list = app
            .clone()
            .oneshot(
                Request::get("/gateway/v1/models")
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(list.status(), StatusCode::OK);
        let data: Value =
            serde_json::from_slice(&to_bytes(list.into_body(), 1024 * 1024).await.unwrap())
                .unwrap();
        let model = data["data"]
            .as_array()
            .unwrap()
            .iter()
            .find(|model| model["id"] == "kimi/shared")
            .unwrap();
        body["model"] = model["id"].clone();
    } else {
        req = req.header("x-powercontext-channel", id);
    }
    let response = app
        .oneshot(req.body(Body::from(body.to_string())).unwrap())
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
                output_token_ceilings: Default::default(),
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
async fn discovered_kimi_model_completes_alongside_other_channels() {
    run_mixed_gateway_fixture(cases().len()).await;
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
        epochs: None,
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

async fn subscription_stream(
    kind: Subscription,
    route: &str,
    body: Value,
    delta: &'static str,
    terminal: &'static str,
) -> (Vec<u8>, bytes::Bytes) {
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
                assert_eq!(request["stream"], true, "{kind:?}");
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
        ChannelTransport::SubscriptionLoopback(kind, addr),
        NonZeroU32::MIN,
    )
    .with_core_enforcement(false)
    .with_independent(true);
    let (chat, responses) = kind.default_targets();
    let channel = Arc::new(Channel {
        id: "fixture".into(),
        profile: "fixture".into(),
        responses_profile: "fixture".into(),
        namespace_conversations: false,
        upstream_chat: chat.into(),
        upstream_responses: responses.into(),
        upstream_chat_api_key: String::new(),
        upstream_responses_api_key: String::new(),
        subscription: None,
        fixture_subscription: Some(kind),
        models: Default::default(),
        output_token_ceilings: Default::default(),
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
        .unwrap_or_else(|e| panic!("{kind:?} must deliver data before the upstream finishes: {e}"));
    assert_eq!(reply.status(), StatusCode::OK, "{kind:?}");
    assert_eq!(reply.headers()[header::CONTENT_TYPE], "text/event-stream");
    let mut bytes = Vec::new();
    while !bytes.ends_with(b"\n\n") {
        bytes.extend_from_slice(&reply.chunk().await.unwrap().unwrap());
    }
    release.notify_one();
    let tail = reply.bytes().await.unwrap();
    gateway.abort();
    upstream.abort();
    (bytes, tail)
}

#[tokio::test]
async fn independent_subscription_chat_delivers_text_before_completion() {
    for kind in [
        Subscription::Kimi,
        Subscription::Copilot,
        Subscription::Grok,
        Subscription::Qwen,
    ] {
        let delta = "data: {\"choices\":[{\"index\":0,\"delta\":{\"content\":\"hello\"}}]}\n\n";
        let terminal = "data: {\"choices\":[{\"index\":0,\"delta\":{},\"finish_reason\":\"stop\"}]}\n\ndata: [DONE]\n\n";
        let (first, tail) = subscription_stream(
            kind,
            "chat/completions",
            json!({"model":"fixture-model","stream":true,"messages":[{"role":"user","content":"hello"}]}),
            delta,
            terminal,
        )
        .await;
        assert_eq!(first, delta.as_bytes(), "{kind:?}");
        assert_eq!(tail.as_ref(), terminal.as_bytes(), "{kind:?}");
    }
}

#[tokio::test]
async fn independent_subscription_responses_delivers_text_before_completion() {
    for kind in [
        Subscription::Kimi,
        Subscription::Copilot,
        Subscription::Grok,
    ] {
        let delta = "data: {\"type\":\"response.output_text.delta\",\"delta\":\"hello\"}\n\n";
        let terminal = "data: {\"type\":\"response.completed\",\"response\":{\"status\":\"completed\",\"output\":[]}}\n\n";
        let (first, tail) = subscription_stream(
            kind,
            "responses",
            json!({"model":"fixture-model","stream":true,"input":"hello"}),
            delta,
            terminal,
        )
        .await;
        assert_eq!(first, delta.as_bytes(), "{kind:?}");
        assert_eq!(tail.as_ref(), terminal.as_bytes(), "{kind:?}");
    }
}

#[tokio::test]
async fn grok_restores_namespaced_tools_before_the_client_can_call_them() {
    let (first, tail) = subscription_stream(
        Subscription::Grok,
        "responses",
        json!({"model":"test","stream":true,"input":"hello","tools":[
            {"type":"namespace","name":"fs","tools":[{"type":"function","name":"read"}]}
        ]}),
        "data: {\"type\":\"response.output_item.added\",\"output_index\":0,\"item\":{\"type\":\"function_call\",\"name\":\"fs__read\",\"call_id\":\"call1\"}}\n\n",
        concat!(
            "data: {\"type\":\"response.function_call_arguments.done\",\"name\":\"fs__read\",\"arguments\":\"{}\"}\n\n",
            "data: {\"type\":\"response.completed\",\"response\":{\"status\":\"completed\",\"output\":[{\"type\":\"function_call\",\"name\":\"fs__read\",\"call_id\":\"call1\",\"arguments\":\"{}\"}]}}\n\n"
        ),
    ).await;
    let events = [first.as_slice(), tail.as_ref()]
        .into_iter()
        .flat_map(|bytes| {
            std::str::from_utf8(bytes)
                .unwrap()
                .lines()
                .filter_map(|line| line.strip_prefix("data: "))
        })
        .map(|line| serde_json::from_str::<Value>(line).unwrap())
        .collect::<Vec<_>>();
    assert_eq!(events.len(), 3);
    for item in [&events[0]["item"], &events[2]["response"]["output"][0]] {
        assert_eq!(item["name"], "read");
        assert_eq!(item["namespace"], "fs");
        assert_eq!(item["call_id"], "call1");
        assert_eq!(item["encrypted_function_args"], json!([]));
    }
    assert_eq!(events[1]["name"], "read");
    assert_eq!(events[1]["namespace"], "fs");
    assert_eq!(events[1]["arguments"], "{}");
}
