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

use crate::core_probe::{self, CoreSnapshot, ProbeFailure, ScopeFailure};
use crate::link::CoreLink;
use crate::TargetPosture;
use axum::http::{header, StatusCode};
use axum::response::{IntoResponse, Response};
use axum::Json;
use pc_gateway_types::ExpectedGatewayIdentity;
use serde_json::{json, Value};
use std::future::Future;
use std::time::Duration;
use tokio::sync::watch;
use tokio::task::JoinHandle;
use tokio::time::{sleep_until, Instant};

#[cfg(test)]
mod tests;

const PROBE_BUDGET: Duration = Duration::from_secs(10);
const REFRESH_INTERVAL: Duration = Duration::from_secs(30);
const SNAPSHOT_TTL: Duration = Duration::from_secs(50);

type Diagnostic = Result<Result<(), ScopeFailure>, ProbeFailure>;

#[derive(Clone)]
pub struct Readiness(ReadinessState);

#[derive(Clone)]
enum ReadinessState {
    Disabled,
    StartupFailed(ProbeFailure),
    Monitoring(watch::Receiver<(Instant, Diagnostic)>),
}

impl Readiness {
    pub fn disabled() -> Self {
        Self(ReadinessState::Disabled)
    }

    pub async fn start(
        link: CoreLink,
        scope: String,
        target_posture: TargetPosture,
    ) -> Result<(CoreSnapshot, Self, JoinHandle<()>), ProbeFailure> {
        let started = Instant::now();
        match probe(&link, &scope, None, target_posture, started).await {
            Ok((startup, default_scope)) => {
                let (sender, receiver) = watch::channel((Instant::now(), Ok(default_scope)));
                let identity = startup.identity.clone();
                let task = tokio::spawn(async move {
                    let mut started = started;
                    loop {
                        sleep_until(started + REFRESH_INTERVAL).await;
                        started = Instant::now();
                        let diagnostic =
                            probe(&link, &scope, Some(&identity), target_posture, started)
                                .await
                                .map(|(_, scope)| scope);
                        if sender.send((Instant::now(), diagnostic)).is_err() {
                            break;
                        }
                    }
                });
                Ok((startup, Self(ReadinessState::Monitoring(receiver)), task))
            }
            Err(reason) => Err(reason),
        }
    }

    pub fn startup_failed(reason: ProbeFailure) -> Self {
        Self(ReadinessState::StartupFailed(reason))
    }

    pub fn response(&self) -> Response {
        let (status, body) = match &self.0 {
            ReadinessState::Disabled => not_ready("model_disabled", true),
            ReadinessState::StartupFailed(reason) => not_ready(reason.code(), true),
            ReadinessState::Monitoring(receiver) => {
                let (completed, diagnostic) = *receiver.borrow();
                match diagnostic {
                    _ if completed.elapsed() >= SNAPSHOT_TTL => {
                        not_ready(ProbeFailure::Unavailable.code(), false)
                    }
                    Err(reason) => not_ready(reason.code(), false),
                    Ok(default_scope) => {
                        let scope = match default_scope {
                            Ok(()) => json!({"status": "ready"}),
                            Err(reason) => json!({"status": "not_ready", "reason": reason.code()}),
                        };
                        (
                            StatusCode::OK,
                            json!({"status": "ready", "restart_required": false, "default_scope": scope}),
                        )
                    }
                }
            }
        };
        (status, [(header::CACHE_CONTROL, "no-store")], Json(body)).into_response()
    }
}

fn not_ready(reason: &'static str, restart_required: bool) -> (StatusCode, Value) {
    (
        StatusCode::SERVICE_UNAVAILABLE,
        json!({
            "status": "not_ready",
            "reason": reason,
            "restart_required": restart_required,
            "default_scope": {"status": "not_checked"},
        }),
    )
}

async fn probe(
    link: &CoreLink,
    scope: &str,
    expected: Option<&ExpectedGatewayIdentity>,
    target_posture: TargetPosture,
    started: Instant,
) -> Result<(CoreSnapshot, Result<(), ScopeFailure>), ProbeFailure> {
    let deadline = started + PROBE_BUDGET;
    let snapshot = within_budget(deadline, core_probe::discover(link, expected)).await??;
    if target_posture == TargetPosture::Bound
        && !snapshot
            .capabilities
            .check_versions
            .iter()
            .any(|version| version == "powercontext.context-target.v1")
    {
        return Err(ProbeFailure::ContractIncompatible);
    }
    let bound_link = link.bind_identity(snapshot.identity.clone());
    let scope = within_budget(
        deadline,
        core_probe::check_default_scope(&bound_link, scope),
    )
    .await
    .unwrap_or_else(|failure| Err(ScopeFailure::Core(failure)));
    Ok((snapshot, scope))
}

async fn within_budget<T>(
    deadline: Instant,
    operation: impl Future<Output = T>,
) -> Result<T, ProbeFailure> {
    if Instant::now() >= deadline {
        return Err(ProbeFailure::Unavailable);
    }
    tokio::select! {
        biased;
        _ = sleep_until(deadline) => Err(ProbeFailure::Unavailable),
        result = operation => {
            if Instant::now() < deadline { Ok(result) } else { Err(ProbeFailure::Unavailable) }
        }
    }
}
