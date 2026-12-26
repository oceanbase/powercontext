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
    identity_bound: bool,
    reply: oneshot::Sender<Reply>,
}

impl Call {
    fn respond(self, status: StatusCode, body: Value) {
        self.reply.send((status, Json(body), Some("true"))).unwrap();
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
}

impl Core {
    async fn listen() -> (Self, CoreLink) {
        let (send, calls) = mpsc::unbounded_channel();
        let router = Router::new()
            .fallback(
                |State(send): State<mpsc::UnboundedSender<Call>>, request: Request| async move {
                    let (reply, response) = oneshot::channel();
                    let path = request.uri().path().to_owned();
                    let identity_bound = request
                        .headers()
                        .contains_key("x-powercontext-expected-gateway-identity");
                    if path == "/v1/connection/identity" {
                        assert!(!identity_bound);
                    } else if identity_bound {
                        let encoded = request.headers()["x-powercontext-expected-gateway-identity"]
                            .to_str()
                            .unwrap();
                        let decoded = STANDARD.decode(encoded).unwrap();
                        let identity: ExpectedGatewayIdentity =
                            serde_json::from_slice(&decoded).unwrap();
                        assert_eq!(identity, expected_identity());
                    }
                    send.send(Call {
                        path: path.clone(),
                        identity_bound,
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
            Self { calls, server },
            CoreLink::Http(HttpGateClient::with_token(url, None)),
        )
    }

    async fn next(&mut self) -> Call {
        settle(|| self.calls.try_recv().ok()).await
    }

    async fn capabilities(&mut self, expected_binding: bool) -> Call {
        let call = self.next().await;
        assert_eq!(call.path, "/v1/capabilities");
        assert_eq!(call.identity_bound, expected_binding);
        call
    }

    async fn confirm_identity(&mut self) {
        let call = self.next().await;
        assert_eq!(call.path, "/v1/connection/identity");
        call.respond(
            StatusCode::OK,
            json!({
                "server_id": CORE_SERVER_ID,
                "authentication": "authenticated",
                "access_mode": "enforced",
                "principal": {"type": "service", "id": CORE_PRINCIPAL_ID}
            }),
        );
    }

    async fn confirm_server_info(&mut self) {
        let call = self.next().await;
        assert_eq!(call.path, "/v1/server-info");
        assert!(call.identity_bound);
        call.respond(
            StatusCode::OK,
            json!({
                "server_id": CORE_SERVER_ID,
                "feature_contracts": { "gateway.bound-execution": {
                    "version": {"major": 1, "minor": 0},
                    "operations": ["prepare_context", "check_context"]
                } }
            }),
        );
    }
}

impl Drop for Core {
    fn drop(&mut self) {
        self.server.abort();
    }
}

fn capabilities(independent: bool, target_binding: bool) -> Value {
    let mut versions = vec!["powercontext.context-check.v1"];
    if independent {
        versions.push("powercontext.gateway-independent.v1");
    }
    if target_binding {
        versions.push("powercontext.context-target.v1");
    }
    json!({
        "context_protection": {
            "enforcing": false,
            "reuse_families": [],
            "reuse_versions": [],
            "check_versions": versions,
            "payload_versions": ["powercontext.model-json-payload.v1"],
            "limits": {
                "payload_bytes": 1024,
                "binding_bytes": 1024,
                "prepared_contexts": 1,
                "dependencies": 1,
                "send_seconds": 1,
                "correlate_seconds": 1
            }
        }
    })
}

fn independent_capabilities() -> Value {
    capabilities(true, false)
}

async fn settle<T>(mut ready: impl FnMut() -> Option<T>) -> T {
    let deadline = std::time::Instant::now() + Duration::from_secs(5);
    loop {
        if let Some(result) = ready() {
            return result;
        }
        assert!(
            std::time::Instant::now() < deadline,
            "discovery operation did not settle"
        );
        tokio::task::yield_now().await;
    }
}

async fn report(readiness: &Readiness, model_ready: Option<bool>) -> (StatusCode, Value) {
    let response = readiness.response(model_ready);
    let status = response.status();
    let bytes = to_bytes(response.into_body(), 1024).await.unwrap();
    (status, serde_json::from_slice(&bytes).unwrap())
}

#[tokio::test(start_paused = true)]
async fn startup_retries_temporary_timeouts_and_rate_limits() {
    for (status, posture) in [
        (StatusCode::REQUEST_TIMEOUT, TargetPosture::Compatible),
        (StatusCode::TOO_MANY_REQUESTS, TargetPosture::Bound),
    ] {
        let (mut core, link) = Core::listen().await;
        let startup = tokio::spawn(Readiness::start_recovering(link, posture, false));
        core.capabilities(false).await.respond(status, Value::Null);
        settle(|| startup.is_finished().then_some(())).await;
        let (snapshot, readiness, recovery) = startup.await.unwrap().unwrap();
        assert!(snapshot.is_none());
        let recovery = recovery.expect("temporary discovery failure starts recovery");
        assert_eq!(
            report(&readiness, None).await.0,
            StatusCode::SERVICE_UNAVAILABLE
        );

        advance(Duration::from_millis(250)).await;
        if posture == TargetPosture::Bound {
            core.capabilities(false)
                .await
                .respond(StatusCode::OK, capabilities(false, true));
            core.confirm_identity().await;
            core.capabilities(true)
                .await
                .respond(StatusCode::OK, capabilities(false, true));
            core.confirm_server_info().await;
        } else {
            core.capabilities(false)
                .await
                .respond(StatusCode::OK, independent_capabilities());
        }
        settle(|| recovery.is_finished().then_some(())).await;
        let Readiness::Recovering(receiver) = readiness.clone() else {
            panic!("expected a recovery task");
        };
        assert!(Readiness::recovered(receiver).await.is_some());
        assert_eq!(
            report(&readiness, None).await.0,
            StatusCode::SERVICE_UNAVAILABLE
        );
        assert_eq!(report(&readiness, Some(true)).await.0, StatusCode::OK);
        advance(Duration::from_secs(60)).await;
        assert!(core.calls.try_recv().is_err());
    }
}

#[tokio::test(start_paused = true)]
async fn managed_discovery_binds_capabilities_and_does_not_check_the_default_scope() {
    let (mut core, link) = Core::listen().await;
    let startup = tokio::spawn(Readiness::start_recovering(
        link,
        TargetPosture::Compatible,
        false,
    ));
    core.capabilities(false)
        .await
        .respond(StatusCode::OK, capabilities(false, false));
    core.confirm_identity().await;
    core.capabilities(true)
        .await
        .respond(StatusCode::OK, capabilities(false, false));
    core.confirm_server_info().await;

    settle(|| startup.is_finished().then_some(())).await;
    let (snapshot, readiness, recovery) = startup.await.unwrap().unwrap();
    assert_eq!(snapshot.unwrap().identity, Some(expected_identity()));
    assert!(recovery.is_none());
    assert_eq!(
        report(&readiness, Some(true)).await,
        (
            StatusCode::OK,
            json!({
                "status": "ready", "restart_required": false,
                "default_scope": {"status": "not_checked"}
            }),
        ),
    );
    advance(Duration::from_secs(60)).await;
    assert!(core.calls.try_recv().is_err());
}

#[tokio::test(start_paused = true)]
async fn a_slow_initial_discovery_keeps_the_listener_ready_to_accept_requests() {
    let (mut core, link) = Core::listen().await;
    let startup = tokio::spawn(Readiness::start_recovering(
        link,
        TargetPosture::Compatible,
        false,
    ));
    let initial = core.capabilities(false).await;
    advance(STARTUP_GRACE).await;
    settle(|| startup.is_finished().then_some(())).await;
    let (snapshot, readiness, recovery) = startup.await.unwrap().unwrap();
    assert!(snapshot.is_none());
    let recovery = recovery.expect("the initial probe continues in the background");

    initial.respond(StatusCode::OK, independent_capabilities());
    settle(|| recovery.is_finished().then_some(())).await;
    let Readiness::Recovering(receiver) = readiness else {
        panic!("expected a recovery task");
    };
    assert!(Readiness::recovered(receiver).await.is_some());
    assert!(core.calls.try_recv().is_err());
}

#[tokio::test(start_paused = true)]
async fn a_required_target_binding_needs_its_capability() {
    let (mut core, link) = Core::listen().await;
    let startup = tokio::spawn(Readiness::start_recovering(
        link,
        TargetPosture::Bound,
        false,
    ));
    core.capabilities(false)
        .await
        .respond(StatusCode::OK, capabilities(false, true));
    core.confirm_identity().await;
    core.capabilities(true)
        .await
        .respond(StatusCode::OK, capabilities(false, true));
    core.confirm_server_info().await;
    settle(|| startup.is_finished().then_some(())).await;
    assert!(startup.await.unwrap().is_ok());

    let (mut core, link) = Core::listen().await;
    let startup = tokio::spawn(Readiness::start_recovering(
        link,
        TargetPosture::Bound,
        false,
    ));
    core.capabilities(false)
        .await
        .respond(StatusCode::OK, capabilities(false, false));
    core.confirm_identity().await;
    core.capabilities(true)
        .await
        .respond(StatusCode::OK, capabilities(false, false));
    core.confirm_server_info().await;
    settle(|| startup.is_finished().then_some(())).await;
    assert!(matches!(
        startup.await.unwrap(),
        Err(ProbeFailure::ContractIncompatible)
    ));
}
