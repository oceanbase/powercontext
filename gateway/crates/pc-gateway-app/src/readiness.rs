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

use crate::core_probe::{self, CoreSnapshot, ProbeFailure};
use crate::link::CoreLink;
use crate::TargetPosture;
use axum::http::{header, StatusCode};
use axum::response::{IntoResponse, Response};
use axum::Json;
use serde_json::{json, Value};
use std::time::Duration;
use tokio::sync::watch;
use tokio::task::JoinHandle;

#[cfg(test)]
mod tests;

const PROBE_BUDGET: Duration = Duration::from_secs(10);
const STARTUP_GRACE: Duration = Duration::from_secs(1);

#[derive(Clone)]
pub enum Readiness {
    Disabled,
    Starting,
    StartupFailed(ProbeFailure),
    Recovering(watch::Receiver<Result<CoreSnapshot, ProbeFailure>>),
}

impl Readiness {
    pub fn disabled() -> Self {
        Self::Disabled
    }

    /// Start monitoring immediately. A temporary Core outage is retried in the
    /// background until model routes are configured. Later Core failures are
    /// handled by the request checks and do not turn readiness red.
    ///
    /// Compatible deployments give Core a short grace period to publish its
    /// contract before the listener starts. A probe that is still pending stays
    /// in flight, so liveness does not inherit the network timeout and no
    /// second discovery request is issued.
    pub async fn start_recovering(
        link: CoreLink,
        target_posture: TargetPosture,
        wait_for_discovery: bool,
    ) -> Result<(Option<CoreSnapshot>, Self, Option<JoinHandle<()>>), ProbeFailure> {
        let probe_link = link.clone();
        let mut initial = Box::pin(async move { probe(&probe_link, target_posture).await });
        let first = if wait_for_discovery || target_posture == TargetPosture::Bound {
            Some(initial.as_mut().await)
        } else {
            tokio::select! {
                result = initial.as_mut() => Some(result),
                _ = tokio::time::sleep(STARTUP_GRACE) => None,
            }
        };
        let first = match first {
            Some(Ok(snapshot)) => {
                return Ok((Some(snapshot), Self::Starting, None));
            }
            Some(Err(reason)) if !matches!(reason, ProbeFailure::Unavailable) => {
                return Err(reason);
            }
            pending => pending,
        };
        let (sender, receiver) = watch::channel(Err(ProbeFailure::Unavailable));
        let task = tokio::spawn(async move {
            let mut result = match first {
                Some(result) => result,
                None => initial.await,
            };
            let mut delay = Duration::from_millis(250);
            while matches!(result, Err(ProbeFailure::Unavailable)) {
                tokio::time::sleep(delay).await;
                result = probe(&link, target_posture).await;
                delay = (delay * 2).min(Duration::from_secs(15));
            }
            let _ = sender.send(result);
        });
        Ok((None, Self::Recovering(receiver), Some(task)))
    }

    pub async fn recovered(
        mut receiver: watch::Receiver<Result<CoreSnapshot, ProbeFailure>>,
    ) -> Option<CoreSnapshot> {
        receiver
            .wait_for(|result| !matches!(result, Err(ProbeFailure::Unavailable)))
            .await
            .ok()?
            .as_ref()
            .ok()
            .cloned()
    }

    pub fn response(&self, model_ready: Option<bool>) -> Response {
        let (status, body) = match model_ready {
            Some(true) => (
                StatusCode::OK,
                json!({
                    "status": "ready", "restart_required": false,
                    "default_scope": {"status": "not_checked"}
                }),
            ),
            Some(false) => not_ready("model_disabled", true),
            None => match self {
                Self::Disabled => not_ready("model_disabled", true),
                Self::Starting => not_ready(ProbeFailure::Unavailable.code(), false),
                Self::StartupFailed(reason) => not_ready(reason.code(), true),
                Self::Recovering(discovery) => match &*discovery.borrow() {
                    Ok(_) | Err(ProbeFailure::Unavailable) => {
                        not_ready(ProbeFailure::Unavailable.code(), false)
                    }
                    Err(reason) => not_ready(reason.code(), true),
                },
            },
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
    target_posture: TargetPosture,
) -> Result<CoreSnapshot, ProbeFailure> {
    let snapshot = tokio::time::timeout(PROBE_BUDGET, core_probe::discover(link))
        .await
        .map_err(|_| ProbeFailure::Unavailable)??;
    if target_posture == TargetPosture::Bound
        && (snapshot.identity.is_none()
            || !snapshot
                .capabilities
                .check_versions
                .iter()
                .any(|version| version == "powercontext.context-target.v1"))
    {
        return Err(ProbeFailure::ContractIncompatible);
    }
    Ok(snapshot)
}
