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
const STARTUP_GRACE: Duration = Duration::from_secs(1);
const REFRESH_INTERVAL: Duration = Duration::from_secs(30);
const SNAPSHOT_TTL: Duration = Duration::from_secs(50);

type Diagnostic = Result<Result<(), ScopeFailure>, ProbeFailure>;

#[derive(Clone)]
pub struct Readiness(ReadinessState);

#[derive(Clone)]
enum ReadinessState {
    Disabled,
    StartupFailed(ProbeFailure),
    Monitoring {
        diagnostic: watch::Receiver<(Instant, Diagnostic)>,
        terminal: watch::Receiver<Option<ProbeFailure>>,
    },
}

impl Readiness {
    pub fn disabled() -> Self {
        Self(ReadinessState::Disabled)
    }

    #[cfg(test)]
    pub async fn start(
        link: CoreLink,
        scope: String,
        target_posture: TargetPosture,
    ) -> Result<(CoreSnapshot, Self, JoinHandle<()>), ProbeFailure> {
        let started = Instant::now();
        match probe(&link, &scope, None, target_posture, started).await {
            Ok((startup, default_scope)) => {
                let (sender, receiver) = watch::channel((Instant::now(), Ok(default_scope)));
                let (_, terminal_receiver) = watch::channel(None);
                let identity = startup.identity.clone();
                let task = tokio::spawn(async move {
                    let mut started = started;
                    loop {
                        sleep_until(started + REFRESH_INTERVAL).await;
                        started = Instant::now();
                        let diagnostic =
                            probe(&link, &scope, identity.as_ref(), target_posture, started)
                                .await
                                .map(|(_, scope)| scope);
                        if sender.send((Instant::now(), diagnostic)).is_err() {
                            break;
                        }
                    }
                });
                Ok((
                    startup,
                    Self(ReadinessState::Monitoring {
                        diagnostic: receiver,
                        terminal: terminal_receiver,
                    }),
                    task,
                ))
            }
            Err(reason) => Err(reason),
        }
    }

    /// Start monitoring immediately. A temporary Core outage is retried in the
    /// background; identity and contract failures still require a restart.
    ///
    /// Compatible deployments give Core a short grace period to publish its
    /// contract before the listener starts. A probe that is still pending stays
    /// in flight, so liveness does not inherit the network timeout and no
    /// second discovery request is issued.
    pub async fn start_recovering(
        link: CoreLink,
        scope: String,
        target_posture: TargetPosture,
        wait_for_discovery: bool,
    ) -> Result<
        (
            Option<CoreSnapshot>,
            Self,
            JoinHandle<()>,
            watch::Receiver<Option<CoreSnapshot>>,
        ),
        ProbeFailure,
    > {
        let started = Instant::now();
        let probe_link = link.clone();
        let probe_scope = scope.clone();
        let mut initial = Box::pin(async move {
            probe(&probe_link, &probe_scope, None, target_posture, started).await
        });
        let first = if wait_for_discovery || target_posture == TargetPosture::Bound {
            Some(initial.as_mut().await)
        } else {
            tokio::select! {
                result = initial.as_mut() => Some(result),
                _ = tokio::time::sleep(STARTUP_GRACE) => None,
            }
        };
        match first {
            Some(Ok((snapshot, default_scope))) => {
                let (snapshot_sender, snapshot_receiver) = watch::channel(Some(snapshot.clone()));
                let (sender, receiver) = watch::channel((Instant::now(), Ok(default_scope)));
                let (_, terminal_receiver) = watch::channel(None);
                let identity = snapshot.identity.clone();
                let task = tokio::spawn(refresh_loop(
                    link,
                    scope,
                    target_posture,
                    identity,
                    sender,
                    snapshot_sender,
                    started,
                ));
                Ok((
                    Some(snapshot),
                    Self(ReadinessState::Monitoring {
                        diagnostic: receiver,
                        terminal: terminal_receiver,
                    }),
                    task,
                    snapshot_receiver,
                ))
            }
            Some(Err(ProbeFailure::Unavailable)) => {
                let (snapshot_sender, snapshot_receiver) = watch::channel(None);
                let (sender, receiver) =
                    watch::channel((Instant::now(), Err(ProbeFailure::Unavailable)));
                let (terminal_sender, terminal_receiver) = watch::channel(None);
                let task = tokio::spawn(recovery_loop(
                    link,
                    scope,
                    target_posture,
                    sender,
                    terminal_sender,
                    snapshot_sender,
                ));
                Ok((
                    None,
                    Self(ReadinessState::Monitoring {
                        diagnostic: receiver,
                        terminal: terminal_receiver,
                    }),
                    task,
                    snapshot_receiver,
                ))
            }
            Some(Err(reason)) => Err(reason),
            None => {
                let (snapshot_sender, snapshot_receiver) = watch::channel(None);
                let (sender, receiver) =
                    watch::channel((Instant::now(), Err(ProbeFailure::Unavailable)));
                let (terminal_sender, terminal_receiver) = watch::channel(None);
                let task = tokio::spawn(async move {
                    match initial.await {
                        Ok((snapshot, default_scope)) => {
                            let identity = snapshot.identity.clone();
                            let _ = snapshot_sender.send(Some(snapshot));
                            if sender.send((Instant::now(), Ok(default_scope))).is_err() {
                                return;
                            }
                            refresh_loop(
                                link,
                                scope,
                                target_posture,
                                identity,
                                sender,
                                snapshot_sender,
                                started,
                            )
                            .await;
                        }
                        Err(ProbeFailure::Unavailable) => {
                            recovery_loop(
                                link,
                                scope,
                                target_posture,
                                sender,
                                terminal_sender,
                                snapshot_sender,
                            )
                            .await;
                        }
                        Err(reason) => {
                            let _ = terminal_sender.send(Some(reason));
                            let _ = sender.send((Instant::now(), Err(reason)));
                        }
                    }
                });
                Ok((
                    None,
                    Self(ReadinessState::Monitoring {
                        diagnostic: receiver,
                        terminal: terminal_receiver,
                    }),
                    task,
                    snapshot_receiver,
                ))
            }
        }
    }

    pub fn startup_failed(reason: ProbeFailure) -> Self {
        Self(ReadinessState::StartupFailed(reason))
    }

    pub fn response(&self) -> Response {
        let (status, body) = match &self.0 {
            ReadinessState::Disabled => not_ready("model_disabled", true),
            ReadinessState::StartupFailed(reason) => not_ready(reason.code(), true),
            ReadinessState::Monitoring {
                diagnostic,
                terminal,
            } => {
                if let Some(reason) = *terminal.borrow() {
                    not_ready(reason.code(), true)
                } else {
                    let (completed, diagnostic) = *diagnostic.borrow();
                    match diagnostic {
                        _ if completed.elapsed() >= SNAPSHOT_TTL => {
                            not_ready(ProbeFailure::Unavailable.code(), false)
                        }
                        Err(reason) => not_ready(reason.code(), false),
                        Ok(default_scope) => {
                            let scope = match default_scope {
                                Ok(()) => json!({"status": "ready"}),
                                Err(reason) => {
                                    json!({"status": "not_ready", "reason": reason.code()})
                                }
                            };
                            (
                                StatusCode::OK,
                                json!({"status": "ready", "restart_required": false, "default_scope": scope}),
                            )
                        }
                    }
                }
            }
        };
        (status, [(header::CACHE_CONTROL, "no-store")], Json(body)).into_response()
    }
}

async fn refresh_loop(
    link: CoreLink,
    scope: String,
    target_posture: TargetPosture,
    identity: Option<ExpectedGatewayIdentity>,
    sender: watch::Sender<(Instant, Diagnostic)>,
    snapshot_sender: watch::Sender<Option<CoreSnapshot>>,
    mut started: Instant,
) {
    loop {
        sleep_until(started + REFRESH_INTERVAL).await;
        started = Instant::now();
        let diagnostic = probe(&link, &scope, identity.as_ref(), target_posture, started)
            .await
            .map(|(snapshot, scope)| {
                let _ = snapshot_sender.send(Some(snapshot));
                scope
            });
        if sender.send((Instant::now(), diagnostic)).is_err() {
            break;
        }
    }
}

async fn recovery_loop(
    link: CoreLink,
    scope: String,
    target_posture: TargetPosture,
    sender: watch::Sender<(Instant, Diagnostic)>,
    terminal_sender: watch::Sender<Option<ProbeFailure>>,
    snapshot_sender: watch::Sender<Option<CoreSnapshot>>,
) {
    let mut delay = Duration::from_millis(250);
    loop {
        tokio::time::sleep(delay).await;
        let started = Instant::now();
        match probe(&link, &scope, None, target_posture, started).await {
            Ok((snapshot, default_scope)) => {
                let identity = snapshot.identity.clone();
                let _ = snapshot_sender.send(Some(snapshot));
                if sender.send((Instant::now(), Ok(default_scope))).is_err() {
                    return;
                }
                refresh_loop(
                    link,
                    scope,
                    target_posture,
                    identity,
                    sender,
                    snapshot_sender,
                    started,
                )
                .await;
                return;
            }
            Err(reason) => {
                let terminal = terminal_failure(&Err(reason));
                if let Some(reason) = terminal {
                    let _ = terminal_sender.send(Some(reason));
                }
                if sender.send((Instant::now(), Err(reason))).is_err() {
                    return;
                }
                if terminal.is_some() || !matches!(reason, ProbeFailure::Unavailable) {
                    return;
                }
                delay = (delay * 2).min(Duration::from_secs(15));
            }
        }
    }
}

fn terminal_failure(diagnostic: &Diagnostic) -> Option<ProbeFailure> {
    match diagnostic {
        Err(reason) if !matches!(reason, ProbeFailure::Unavailable) => Some(*reason),
        _ => None,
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
    if target_posture == TargetPosture::Bound && snapshot.identity.is_none() {
        return Err(ProbeFailure::ContractIncompatible);
    }
    if target_posture == TargetPosture::Bound
        && !snapshot
            .capabilities
            .check_versions
            .iter()
            .any(|version| version == "powercontext.context-target.v1")
    {
        return Err(ProbeFailure::ContractIncompatible);
    }
    let scope = match &snapshot.identity {
        Some(identity) => {
            let bound_link = link.bind_identity(identity.clone());
            within_budget(
                deadline,
                core_probe::check_default_scope(&bound_link, scope),
            )
            .await
            .unwrap_or_else(|failure| Err(ScopeFailure::Core(failure)))
        }
        // Independent routing has no bound Core identity and therefore no
        // default-scope diagnostic to resolve.
        None => Ok(()),
    };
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
