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
use base64::{engine::general_purpose::STANDARD, Engine as _};
use pc_gateway_core::HttpGateClient;
use pc_gateway_types::ExpectedGatewayIdentity;
use tokio::net::TcpListener;
use tokio::sync::{mpsc, oneshot};
use tokio::time::advance;

const CORE_SERVER_ID: &str = "synthetic-private-server";
const CORE_PRINCIPAL_ID: &str = "synthetic-private-identity";

type Reply = (StatusCode, Json<Value>, Option<&'static str>);

struct Call {
    path: String,
    reply: oneshot::Sender<Reply>,
}

impl Call {
    fn respond(self, status: StatusCode, body: Value) {
        self.respond_with(status, body, Some("true"));
    }

    fn respond_with(self, status: StatusCode, body: Value, confirmation: Option<&'static str>) {
        self.reply.send((status, Json(body), confirmation)).unwrap();
    }
}

fn expected_identity() -> ExpectedGatewayIdentity {
    ExpectedGatewayIdentity {
        server_id: CORE_SERVER_ID.into(),
        principal: pc_gateway_types::GatewayPrincipal {
            kind: "service".into(),
            id: CORE_PRINCIPAL_ID.into(),
        },
    }
}

struct Core {
    calls: mpsc::UnboundedReceiver<Call>,
    server: JoinHandle<()>,
    target_binding: bool,
}

impl Core {
    async fn listen() -> (Self, CoreLink) {
        let (send, calls) = mpsc::unbounded_channel();
        let router = Router::new()
            .fallback(
                |State(send): State<mpsc::UnboundedSender<Call>>, request: Request| async move {
                    let (reply, response) = oneshot::channel();
                    let path = request.uri().path().to_owned();
                    let header = request
                        .headers()
                        .get("x-powercontext-expected-gateway-identity");
                    if path == "/v1/connection/identity" {
                        assert!(
                            header.is_none(),
                            "identity discovery must not bind an identity"
                        );
                    } else if let Some(header) = header {
                        let encoded = header
                            .to_str()
                            .expect("expected identity header must be ASCII");
                        let decoded = STANDARD
                            .decode(encoded)
                            .expect("expected identity must be base64");
                        let identity: ExpectedGatewayIdentity = serde_json::from_slice(&decoded)
                            .expect("expected identity must be JSON");
                        assert_eq!(identity, expected_identity());
                    }
                    send.send(Call {
                        path: path.clone(),
                        reply,
                    })
                    .unwrap();
                    let (status, body, confirmation) = response.await.unwrap_or((
                        StatusCode::SERVICE_UNAVAILABLE,
                        Json(Value::Null),
                        None,
                    ));
                    let mut response = (status, body).into_response();
                    if path != "/v1/connection/identity" {
                        if let Some(confirmation) = confirmation {
                            response.headers_mut().insert(
                                "x-powercontext-gateway-identity-bound",
                                axum::http::HeaderValue::from_static(confirmation),
                            );
                        }
                    }
                    response
                },
            )
            .with_state(send);
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let url = format!("http://{}", listener.local_addr().unwrap());
        let server = tokio::spawn(async move { axum::serve(listener, router).await.unwrap() });
        (
            Self {
                calls,
                server,
                target_binding: false,
            },
            CoreLink::Http(HttpGateClient::with_token(url, None)),
        )
    }

    async fn next(&mut self) -> Call {
        settle(|| self.calls.try_recv().ok()).await
    }

    /// Capabilities are discovered first: independent routing is decided before
    /// any Core identity is bound.
    async fn start_round(&mut self) -> Call {
        let call = self.next().await;
        assert_eq!(call.path, "/v1/capabilities");
        call
    }

    async fn confirm_identity(&mut self) {
        let call = self.next().await;
        assert_eq!(call.path, "/v1/connection/identity");
        confirm_identity(call);
    }

    async fn confirm_server_info(&mut self) {
        let call = self.next().await;
        assert_eq!(call.path, "/v1/server-info");
        call.respond(StatusCode::OK, server_info());
    }

    async fn resolve_scope(&mut self) -> Call {
        let call = self.next().await;
        assert_eq!(call.path, "/v1/scope-bindings/resolve");
        call
    }
}

fn capabilities(target_binding: bool) -> Value {
    json!({
        "context_protection": {
            "enforcing": false, "reuse_families": [], "reuse_versions": [],
            "check_versions": if target_binding {
                vec!["powercontext.context-check.v1", "powercontext.context-target.v1"]
            } else {
                vec!["powercontext.context-check.v1"]
            },
            "payload_versions": ["powercontext.model-json-payload.v1"],
            "limits": {
                "payload_bytes": 1024, "binding_bytes": 1024, "prepared_contexts": 1,
                "dependencies": 1, "send_seconds": 1, "correlate_seconds": 1
            }
        }
    })
}

fn independent_capabilities() -> Value {
    json!({
        "context_protection": {
            "enforcing": false, "reuse_families": [], "reuse_versions": [],
            "check_versions": [
                "powercontext.context-check.v1",
                "powercontext.gateway-independent.v1"
            ],
            "payload_versions": ["powercontext.model-json-payload.v1"],
            "limits": {
                "payload_bytes": 1024, "binding_bytes": 1024, "prepared_contexts": 1,
                "dependencies": 1, "send_seconds": 1, "correlate_seconds": 1
            }
        }
    })
}

fn confirm_capabilities(call: Call, target_binding: bool) {
    call.respond(StatusCode::OK, capabilities(target_binding));
}

fn server_info() -> Value {
    json!({
        "server_id": "synthetic-private-server",
        "feature_contracts": { "gateway.bound-execution": {
            "version": {"major": 1, "minor": 0}, "operations": ["prepare_context", "check_context"]
        } }
    })
}

fn confirm_identity(connection: Call) {
    connection.respond_with(
        StatusCode::OK,
        json!({
            "server_id": CORE_SERVER_ID,
            "authentication": "authenticated", "access_mode": "enforced",
            "principal": {"type": "service", "id": CORE_PRINCIPAL_ID}
        }),
        None,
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
        let startup = tokio::spawn(Readiness::start(
            link,
            "synthetic-scope".into(),
            TargetPosture::Compatible,
        ));
        let initial = core.start_round().await;
        advance(Duration::from_secs(6)).await;
        confirm_capabilities(initial, core.target_binding);
        let blocked = if scope_only {
            core.confirm_identity().await;
            core.confirm_server_info().await;
            core.resolve_scope().await
        } else {
            let call = core.next().await;
            assert_eq!(call.path, "/v1/connection/identity");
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
    let startup = tokio::spawn(Readiness::start(
        link,
        "synthetic-scope".into(),
        TargetPosture::Compatible,
    ));
    confirm_capabilities(core.start_round().await, core.target_binding);
    core.confirm_identity().await;
    let call = core.next().await;
    assert_eq!(call.path, "/v1/server-info");
    call.reply
        .send((StatusCode::OK, Json(server_info()), None))
        .unwrap();
    settle(|| startup.is_finished().then_some(())).await;
    assert!(matches!(
        startup.await.unwrap(),
        Err(ProbeFailure::ContractIncompatible)
    ));
}

#[tokio::test(start_paused = true)]
async fn a_mismatched_same_request_identity_confirmation_requires_a_restart() {
    let (mut core, link) = Core::listen().await;
    let startup = tokio::spawn(Readiness::start(
        link,
        "synthetic-scope".into(),
        TargetPosture::Compatible,
    ));
    confirm_capabilities(core.start_round().await, core.target_binding);
    core.confirm_identity().await;
    let call = core.next().await;
    assert_eq!(call.path, "/v1/server-info");
    call.respond_with(
        StatusCode::FORBIDDEN,
        json!({"error": {"code": "gateway_identity_mismatch"}}),
        Some("mismatch"),
    );
    settle(|| startup.is_finished().then_some(())).await;
    assert!(matches!(
        startup.await.unwrap(),
        Err(ProbeFailure::IdentityRejected)
    ));
}

#[tokio::test(start_paused = true)]
async fn incomplete_access_decisions_do_not_make_the_default_scope_ready() {
    let (mut core, link) = Core::listen().await;
    let startup = tokio::spawn(Readiness::start(
        link,
        "synthetic-scope".into(),
        TargetPosture::Compatible,
    ));
    confirm_capabilities(core.start_round().await, core.target_binding);
    core.confirm_identity().await;
    core.confirm_server_info().await;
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
async fn empty_or_oversized_access_reason_codes_do_not_make_the_default_scope_ready() {
    for reason_code in [String::new(), "x".repeat(65)] {
        let (mut core, link) = Core::listen().await;
        let startup = tokio::spawn(Readiness::start(
            link,
            "synthetic-scope".into(),
            TargetPosture::Compatible,
        ));
        confirm_capabilities(core.start_round().await, core.target_binding);
        core.confirm_identity().await;
        core.confirm_server_info().await;
        core.resolve_scope()
            .await
            .respond(StatusCode::OK, json!({"scope_id": "synthetic-scope"}));
        let check = core.next().await;
        assert_eq!(check.path, "/v1/access/check");
        check.respond(
            StatusCode::OK,
            json!({
                "allowed": true,
                "decisions": [
                    {"allowed": true, "reason_code": reason_code},
                    {"allowed": true, "reason_code": "gateway.invoke"}
                ]
            }),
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
}

#[tokio::test(start_paused = true)]
async fn complete_access_decisions_make_the_default_scope_ready() {
    let (mut core, link) = Core::listen().await;
    let startup = tokio::spawn(Readiness::start(
        link,
        "synthetic-scope".into(),
        TargetPosture::Compatible,
    ));
    confirm_capabilities(core.start_round().await, core.target_binding);
    core.confirm_identity().await;
    core.confirm_server_info().await;
    core.resolve_scope()
        .await
        .respond(StatusCode::OK, json!({"scope_id": "synthetic-scope"}));
    let check = core.next().await;
    assert_eq!(check.path, "/v1/access/check");
    check.respond(
        StatusCode::OK,
        json!({
            "allowed": true,
            "decisions": [
                {"allowed": true, "reason_code": "scope.read"},
                {"allowed": true, "reason_code": "gateway.invoke"}
            ]
        }),
    );
    settle(|| startup.is_finished().then_some(())).await;
    let (_, readiness, refresh) = startup.await.unwrap().unwrap();
    assert_eq!(
        report(&readiness).await,
        (
            StatusCode::OK,
            json!({
                "status": "ready", "restart_required": false,
                "default_scope": {"status": "ready"}
            })
        )
    );
    refresh.abort();
}

#[tokio::test(start_paused = true)]
async fn readiness_keeps_previous_state_during_a_delayed_refresh_and_recovers_without_catchup() {
    let (mut core, link) = Core::listen().await;
    let startup = tokio::spawn(Readiness::start(
        link,
        "synthetic-scope".into(),
        TargetPosture::Compatible,
    ));
    confirm_capabilities(core.start_round().await, core.target_binding);
    core.confirm_identity().await;
    core.confirm_server_info().await;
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
    assert_eq!(report(&readiness).await, expected);

    delayed.respond(
        StatusCode::FORBIDDEN,
        json!({"error": "synthetic-private-value"}),
    );
    wait_for_report(&readiness, &(StatusCode::SERVICE_UNAVAILABLE, json!({
        "status": "not_ready", "restart_required": false, "reason": "core_permission_denied",
        "default_scope": {"status": "not_checked"}
    }))).await;

    advance(Duration::from_secs(28)).await;
    assert!(core.calls.try_recv().is_err());
    advance(Duration::from_secs(1)).await;
    confirm_capabilities(core.start_round().await, core.target_binding);
    core.confirm_identity().await;
    core.confirm_server_info().await;
    core.resolve_scope().await.respond(
        StatusCode::NOT_FOUND,
        json!({
            "error": {"code": "scope_not_found"}
        }),
    );
    wait_for_report(&readiness, &expected).await;
    refresh.abort();
}

#[tokio::test(start_paused = true)]
async fn a_bound_identity_cannot_switch_to_independent_routing_on_refresh() {
    let (mut core, link) = Core::listen().await;
    let startup = tokio::spawn(Readiness::start(
        link,
        "synthetic-scope".into(),
        TargetPosture::Compatible,
    ));
    confirm_capabilities(core.start_round().await, core.target_binding);
    core.confirm_identity().await;
    core.confirm_server_info().await;
    core.resolve_scope()
        .await
        .respond(StatusCode::OK, json!({"scope_id": "synthetic-scope"}));
    core.next().await.respond(
        StatusCode::OK,
        json!({
            "allowed": true,
            "decisions": [
                {"allowed": true, "reason_code": "scope.read"},
                {"allowed": true, "reason_code": "gateway.invoke"}
            ]
        }),
    );
    settle(|| startup.is_finished().then_some(())).await;
    let (_, readiness, refresh) = startup.await.unwrap().unwrap();

    advance(Duration::from_secs(30)).await;
    core.start_round()
        .await
        .respond(StatusCode::OK, independent_capabilities());
    wait_for_report(
        &readiness,
        &(
            StatusCode::SERVICE_UNAVAILABLE,
            json!({
                "status": "not_ready", "restart_required": false,
                "reason": "core_identity_rejected",
                "default_scope": {"status": "not_checked"}
            }),
        ),
    )
    .await;
    refresh.abort();
}

#[tokio::test(start_paused = true)]
async fn readiness_tracks_required_target_binding_across_refreshes() {
    let (mut core, link) = Core::listen().await;
    core.target_binding = true;
    let startup = tokio::spawn(Readiness::start(
        link,
        "synthetic-scope".into(),
        TargetPosture::Bound,
    ));
    confirm_capabilities(core.start_round().await, core.target_binding);
    core.confirm_identity().await;
    core.confirm_server_info().await;
    core.resolve_scope().await.respond(
        StatusCode::NOT_FOUND,
        json!({"error": {"code": "scope_not_found"}}),
    );
    settle(|| startup.is_finished().then_some(())).await;
    let (_, readiness, refresh) = startup.await.unwrap().unwrap();
    let ready = (
        StatusCode::OK,
        json!({
            "status": "ready", "restart_required": false,
            "default_scope": {"status": "not_ready", "reason": "scope_not_found"}
        }),
    );
    assert_eq!(report(&readiness).await, ready);

    core.target_binding = false;
    advance(REFRESH_INTERVAL).await;
    confirm_capabilities(core.start_round().await, core.target_binding);
    core.confirm_identity().await;
    core.confirm_server_info().await;
    wait_for_report(
        &readiness,
        &(
            StatusCode::SERVICE_UNAVAILABLE,
            json!({
                "status": "not_ready", "reason": "core_contract_incompatible",
                "restart_required": false, "default_scope": {"status": "not_checked"}
            }),
        ),
    )
    .await;

    core.target_binding = true;
    advance(REFRESH_INTERVAL).await;
    confirm_capabilities(core.start_round().await, core.target_binding);
    core.confirm_identity().await;
    core.confirm_server_info().await;
    core.resolve_scope().await.respond(
        StatusCode::NOT_FOUND,
        json!({"error": {"code": "scope_not_found"}}),
    );
    wait_for_report(&readiness, &ready).await;
    refresh.abort();
}

#[tokio::test(start_paused = true)]
async fn snapshot_ttl_includes_refresh_budget_margin() {
    let (sender, receiver) = watch::channel::<(Instant, Diagnostic)>((Instant::now(), Ok(Ok(()))));
    let (_, terminal) = watch::channel(None);
    let readiness = Readiness(ReadinessState::Monitoring {
        diagnostic: receiver,
        terminal,
    });

    advance(Duration::from_secs(40)).await;
    assert_eq!(readiness.response().status(), StatusCode::OK);

    advance(Duration::from_secs(10)).await;
    assert_eq!(
        readiness.response().status(),
        StatusCode::SERVICE_UNAVAILABLE
    );
    drop(sender);
}

#[tokio::test(start_paused = true)]
async fn a_terminal_failure_after_startup_grace_requires_restart() {
    let (mut core, link) = Core::listen().await;
    let startup = tokio::spawn(Readiness::start_recovering(
        link,
        "synthetic-scope".into(),
        TargetPosture::Compatible,
        false,
    ));
    let capabilities = core.start_round().await;
    advance(STARTUP_GRACE).await;
    settle(|| startup.is_finished().then_some(())).await;
    let (snapshot, readiness, refresh, _) = startup.await.unwrap().unwrap();
    assert!(snapshot.is_none());

    capabilities.respond(
        StatusCode::FORBIDDEN,
        json!({"error": "synthetic-private-value"}),
    );
    wait_for_report(
        &readiness,
        &(
            StatusCode::SERVICE_UNAVAILABLE,
            json!({
                "status": "not_ready", "reason": "core_permission_denied",
                "restart_required": true, "default_scope": {"status": "not_checked"}
            }),
        ),
    )
    .await;
    refresh.abort();
}

#[tokio::test(start_paused = true)]
async fn startup_recovers_from_core_timeouts_and_rate_limits() {
    for status in [StatusCode::REQUEST_TIMEOUT, StatusCode::TOO_MANY_REQUESTS] {
        let (mut core, link) = Core::listen().await;
        let startup = tokio::spawn(Readiness::start_recovering(
            link,
            "synthetic-scope".into(),
            TargetPosture::Compatible,
            false,
        ));
        core.start_round().await.respond(status, Value::Null);
        settle(|| startup.is_finished().then_some(())).await;
        let (snapshot, readiness, refresh, _) = startup
            .await
            .unwrap()
            .unwrap_or_else(|reason| panic!("HTTP {status} stopped discovery: {reason:?}"));
        assert!(snapshot.is_none());
        assert_eq!(
            report(&readiness).await,
            (
                StatusCode::SERVICE_UNAVAILABLE,
                json!({
                    "status": "not_ready", "reason": "core_unavailable",
                    "restart_required": false, "default_scope": {"status": "not_checked"}
                }),
            ),
        );

        advance(Duration::from_millis(250)).await;
        core.start_round()
            .await
            .respond(StatusCode::OK, independent_capabilities());
        wait_for_report(
            &readiness,
            &(
                StatusCode::OK,
                json!({
                    "status": "ready", "restart_required": false,
                    "default_scope": {"status": "ready"}
                }),
            ),
        )
        .await;
        refresh.abort();
    }
}

#[tokio::test(start_paused = true)]
async fn a_terminal_failure_in_recovery_remains_restart_required() {
    let (mut core, link) = Core::listen().await;
    let startup = tokio::spawn(Readiness::start_recovering(
        link,
        "synthetic-scope".into(),
        TargetPosture::Compatible,
        false,
    ));
    let initial = core.start_round().await;
    initial.respond(
        StatusCode::SERVICE_UNAVAILABLE,
        json!({"error": "synthetic-private-value"}),
    );
    settle(|| startup.is_finished().then_some(())).await;
    let (snapshot, readiness, refresh, _) = startup.await.unwrap().unwrap();
    assert!(snapshot.is_none());

    advance(Duration::from_millis(250)).await;
    core.start_round().await.respond(
        StatusCode::FORBIDDEN,
        json!({"error": "synthetic-private-value"}),
    );
    wait_for_report(
        &readiness,
        &(
            StatusCode::SERVICE_UNAVAILABLE,
            json!({
                "status": "not_ready", "reason": "core_permission_denied",
                "restart_required": true, "default_scope": {"status": "not_checked"}
            }),
        ),
    )
    .await;
    refresh.abort();
}
