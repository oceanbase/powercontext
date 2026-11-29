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

use super::*;
use axum::body::to_bytes;
use axum::extract::{Request, State};
use axum::response::IntoResponse;
use axum::Router;
use pc_gateway_core::HttpGateClient;
use tokio::net::TcpListener;
use tokio::sync::{mpsc, oneshot};
use tokio::time::advance;

type Reply = (StatusCode, Json<Value>, bool);

struct Call {
    path: String,
    reply: oneshot::Sender<Reply>,
}

impl Call {
    fn respond(self, status: StatusCode, body: Value) {
        self.reply.send((status, Json(body), true)).unwrap();
    }
}

struct Core {
    calls: mpsc::UnboundedReceiver<Call>,
    server: JoinHandle<()>,
}

impl Core {
    async fn listen() -> (Self, CoreLink) {
        let (send, calls) = mpsc::unbounded_channel();
        let router = Router::new()
            .fallback(
                |State(send): State<mpsc::UnboundedSender<Call>>, request: Request| async move {
                    let (reply, response) = oneshot::channel();
                    assert_eq!(
                        request
                            .headers()
                            .contains_key("x-powercontext-expected-gateway-identity"),
                        request.uri().path() != "/v1/connection/identity",
                    );
                    send.send(Call {
                        path: request.uri().path().to_owned(),
                        reply,
                    })
                    .unwrap();
                    let (status, body, acknowledge) = response.await.unwrap_or((
                        StatusCode::SERVICE_UNAVAILABLE,
                        Json(Value::Null),
                        false,
                    ));
                    let mut response = (status, body).into_response();
                    if acknowledge && request.uri().path() != "/v1/connection/identity" {
                        response.headers_mut().insert(
                            "x-powercontext-gateway-identity-bound",
                            axum::http::HeaderValue::from_static("true"),
                        );
                    }
                    response
                },
            )
            .with_state(send);
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let url = format!("http://{}", listener.local_addr().unwrap());
        let server = tokio::spawn(async move { axum::serve(listener, router).await.unwrap() });
        (
            Self { calls, server },
            CoreLink::Http(HttpGateClient::with_token(url, None)),
        )
    }

    async fn next(&mut self) -> Call {
        settle(|| self.calls.try_recv().ok()).await
    }

    async fn start_round(&mut self) -> Call {
        let call = self.next().await;
        assert_eq!(call.path, "/v1/connection/identity");
        call
    }

    async fn check_instance(&mut self, capabilities_status: StatusCode) {
        for _ in 0..2 {
            let call = self.next().await;
            match call.path.as_str() {
                "/v1/server-info" => call.respond(StatusCode::OK, json!({
                    "server_id": "synthetic-private-server",
                    "feature_contracts": { "gateway.bound-execution": {
                        "version": {"major": 1, "minor": 0}, "operations": ["prepare_context", "check_context"]
                    } }
                })),
                "/v1/capabilities" if capabilities_status == StatusCode::FORBIDDEN => {
                    call.respond(capabilities_status, json!({"error": "synthetic-private-value"}));
                    return;
                }
                "/v1/capabilities" => call.respond(StatusCode::OK, json!({
                    "context_protection": {
                        "enforcing": false, "reuse_families": [], "reuse_versions": [],
                        "check_versions": ["powercontext.context-check.v1"],
                        "payload_versions": ["powercontext.model-json-payload.v1"],
                        "limits": {
                            "payload_bytes": 1024, "binding_bytes": 1024, "prepared_contexts": 1,
                            "dependencies": 1, "send_seconds": 1, "correlate_seconds": 1
                        }
                    }
                })),
                _ => panic!("unexpected discovery request: {}", call.path),
            }
        }
    }

    async fn resolve_scope(&mut self) -> Call {
        let call = self.next().await;
        assert_eq!(call.path, "/v1/scope-bindings/resolve");
        call
    }
}

fn confirm_identity(connection: Call) {
    connection.respond(
        StatusCode::OK,
        json!({
            "server_id": "synthetic-private-server",
            "authentication": "authenticated", "access_mode": "enforced",
            "principal": {"type": "service", "id": "synthetic-private-identity"}
        }),
    );
}

impl Drop for Core {
    fn drop(&mut self) {
        self.server.abort();
    }
}

async fn settle<T>(mut ready: impl FnMut() -> Option<T>) -> T {
    let deadline = std::time::Instant::now() + Duration::from_secs(5);
    loop {
        if let Some(result) = ready() {
            return result;
        }
        assert!(
            std::time::Instant::now() < deadline,
            "scripted readiness operation did not settle"
        );
        tokio::task::yield_now().await;
    }
}

async fn report(readiness: &Readiness) -> (StatusCode, Value) {
    let response = readiness.response();
    let status = response.status();
    let bytes = to_bytes(response.into_body(), 1024).await.unwrap();
    (status, serde_json::from_slice(&bytes).unwrap())
}

async fn wait_for_report(readiness: &Readiness, expected: &(StatusCode, Value)) {
    let deadline = std::time::Instant::now() + Duration::from_secs(5);
    loop {
        let actual = report(readiness).await;
        if &actual == expected {
            return;
        }
        assert!(
            std::time::Instant::now() < deadline,
            "unexpected readiness report: {actual:?}"
        );
        tokio::task::yield_now().await;
    }
}

#[tokio::test(start_paused = true)]
async fn startup_timeout_is_shared_by_required_and_optional_core_operations() {
    for scope_only in [false, true] {
        let (mut core, link) = Core::listen().await;
        let startup = tokio::spawn(Readiness::start(link, "synthetic-scope".into()));
        let initial = core.start_round().await;
        advance(Duration::from_secs(6)).await;
        confirm_identity(initial);
        let blocked = if scope_only {
            core.check_instance(StatusCode::OK).await;
            core.resolve_scope().await
        } else {
            let call = core.next().await;
            assert!(matches!(
                call.path.as_str(),
                "/v1/capabilities" | "/v1/server-info"
            ));
            call
        };
        advance(Duration::from_secs(3)).await;
        assert!(!startup.is_finished());
        advance(Duration::from_secs(1)).await;
        settle(|| startup.is_finished().then_some(())).await;
        let result = startup.await.unwrap();
        if scope_only {
            let (_, readiness, refresh) = result.unwrap();
            assert_eq!(
                report(&readiness).await,
                (
                    StatusCode::OK,
                    json!({
                        "status": "ready", "restart_required": false,
                        "default_scope": {"status": "not_ready", "reason": "core_unavailable"}
                    })
                )
            );
            refresh.abort();
        } else {
            assert!(matches!(result, Err(ProbeFailure::Unavailable)));
        }
        drop(blocked);
    }
}

#[tokio::test(start_paused = true)]
async fn a_success_without_same_request_identity_confirmation_is_incompatible() {
    let (mut core, link) = Core::listen().await;
    let startup = tokio::spawn(Readiness::start(link, "synthetic-scope".into()));
    confirm_identity(core.start_round().await);
    let call = core.next().await;
    assert_eq!(call.path, "/v1/server-info");
    call.reply
        .send((
            StatusCode::OK,
            Json(json!({
                "server_id": "synthetic-private-server",
                "feature_contracts": {"gateway.bound-execution": {
                    "version": {"major": 1, "minor": 0}, "operations": ["prepare_context", "check_context"]
                }}
            })),
            false,
        ))
        .unwrap();
    settle(|| startup.is_finished().then_some(())).await;
    assert!(matches!(
        startup.await.unwrap(),
        Err(ProbeFailure::ContractIncompatible)
    ));
}

#[tokio::test(start_paused = true)]
async fn incomplete_access_decisions_do_not_make_the_default_scope_ready() {
    let (mut core, link) = Core::listen().await;
    let startup = tokio::spawn(Readiness::start(link, "synthetic-scope".into()));
    confirm_identity(core.start_round().await);
    core.check_instance(StatusCode::OK).await;
    core.resolve_scope()
        .await
        .respond(StatusCode::OK, json!({"scope_id": "synthetic-scope"}));
    let check = core.next().await;
    assert_eq!(check.path, "/v1/access/check");
    check.respond(
        StatusCode::OK,
        json!({"allowed": true, "decisions": [{"allowed": true}, {"allowed": true}]}),
    );
    settle(|| startup.is_finished().then_some(())).await;
    let (_, readiness, refresh) = startup.await.unwrap().unwrap();
    assert_eq!(
        report(&readiness).await,
        (
            StatusCode::OK,
            json!({
                "status": "ready", "restart_required": false,
                "default_scope": {"status": "not_ready", "reason": "core_contract_incompatible"}
            })
        )
    );
    refresh.abort();
}

#[tokio::test(start_paused = true)]
async fn readiness_expires_during_a_delayed_refresh_and_recovers_without_catchup() {
    let (mut core, link) = Core::listen().await;
    let startup = tokio::spawn(Readiness::start(link, "synthetic-scope".into()));
    confirm_identity(core.start_round().await);
    core.check_instance(StatusCode::OK).await;
    core.resolve_scope().await.respond(
        StatusCode::NOT_FOUND,
        json!({
            "error": {"code": "scope_not_found", "message": "synthetic-private-value"}
        }),
    );
    settle(|| startup.is_finished().then_some(())).await;
    let (_, readiness, refresh) = startup.await.unwrap().unwrap();
    let expected = (
        StatusCode::OK,
        json!({
            "status": "ready", "restart_required": false,
            "default_scope": {"status": "not_ready", "reason": "scope_not_found"}
        }),
    );
    assert_eq!(report(&readiness).await, expected);
    for _ in 0..5 {
        assert_eq!(report(&readiness).await, expected);
        tokio::task::yield_now().await;
    }

    advance(Duration::from_secs(29)).await;
    assert!(core.calls.try_recv().is_err());
    advance(Duration::from_secs(10)).await;
    let delayed = core.start_round().await;
    assert_eq!(report(&readiness).await, expected);
    advance(Duration::from_secs(1)).await;
    assert_eq!(
        report(&readiness).await,
        (
            StatusCode::SERVICE_UNAVAILABLE,
            json!({
                "status": "not_ready", "restart_required": false, "reason": "core_unavailable",
                "default_scope": {"status": "not_checked"}
            })
        )
    );

    confirm_identity(delayed);
    core.check_instance(StatusCode::FORBIDDEN).await;
    wait_for_report(&readiness, &(StatusCode::SERVICE_UNAVAILABLE, json!({
        "status": "not_ready", "restart_required": false, "reason": "core_permission_denied",
        "default_scope": {"status": "not_checked"}
    }))).await;

    advance(Duration::from_secs(28)).await;
    assert!(core.calls.try_recv().is_err());
    advance(Duration::from_secs(1)).await;
    confirm_identity(core.start_round().await);
    core.check_instance(StatusCode::OK).await;
    core.resolve_scope().await.respond(
        StatusCode::NOT_FOUND,
        json!({
            "error": {"code": "scope_not_found"}
        }),
    );
    wait_for_report(&readiness, &expected).await;
    refresh.abort();
}
