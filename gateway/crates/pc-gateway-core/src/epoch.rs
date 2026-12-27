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

use crate::{GateError, UdsGateClient};
use pc_gateway_types::ModelSendState;
use serde::{de::DeserializeOwned, Deserialize, Serialize};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;
use std::time::Duration;
use tokio::sync::mpsc::{self, OwnedPermit, Sender};
use tokio::task::JoinSet;

mod replay;
pub(crate) use replay::PendingBlock;

const PATH: &str = "/_powercontext/private/gateway-epochs";
const CLEANUP_CAPACITY: usize = 64;

#[derive(Clone)]
pub struct EpochClient {
    transport: Arc<EpochTransport>,
    generation: String,
    replay_key: Option<ring::hmac::Key>,
    cleanup: Sender<Cleanup>,
}

struct EpochTransport {
    uds: UdsGateClient,
    token: String,
    cleanup_success: AtomicU64,
    cleanup_unavailable: AtomicU64,
    cleanup_rejected: AtomicU64,
}

#[derive(Clone, Serialize)]
pub struct EpochSession {
    pub scope_id: String,
    pub conversation_id: String,
    pub generation: String,
}

#[derive(Clone, Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Epoch {
    pub handle: String,
    pub version: i64,
    pub execution_state: String,
    pub compatibility: String,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct EpochExecution {
    pub handle: String,
    pub version: i64,
    pub process_generation: String,
    pub owner: String,
}

pub struct EpochTransition {
    pub predecessor_handle: String,
    pub expected_version: i64,
    pub transition_id: String,
    pub establishment_reference: String,
    pub expires_at: u64,
    pub compatibility: String,
}

#[derive(Debug)]
pub enum EpochError {
    Conflict,
    StaleGeneration,
    Unavailable,
    Malformed,
}

impl EpochError {
    fn from_status(status: u16) -> Self {
        match status {
            409 => Self::Conflict,
            412 => Self::StaleGeneration,
            408 | 429 | 500..=599 => Self::Unavailable,
            _ => Self::Malformed,
        }
    }
}

impl EpochClient {
    pub async fn start(uds: UdsGateClient, token: String) -> Result<Self, EpochError> {
        if token
            .chars()
            .any(|character| matches!(character, '\r' | '\n'))
        {
            return Err(EpochError::Malformed);
        }
        let transport = Arc::new(EpochTransport {
            uds,
            token,
            cleanup_success: AtomicU64::new(0),
            cleanup_unavailable: AtomicU64::new(0),
            cleanup_rejected: AtomicU64::new(0),
        });
        let generation: ProcessGeneration = transport.post("/process", None).await?;
        let (cleanup, tasks) = mpsc::channel(CLEANUP_CAPACITY);
        tokio::spawn(transport.clone().run_cleanup(tasks, cleanup.downgrade()));
        let client = Self {
            transport,
            generation: generation.generation,
            replay_key: None,
            cleanup,
        };
        if let Err(error) = client.cleanup().await {
            tracing::warn!(?error, "Gateway Epoch startup reclaim failed");
        }
        Ok(client)
    }

    pub fn cleanup_attempts(&self) -> [(&'static str, u64); 3] {
        let transport = &self.transport;
        [
            ("success", transport.cleanup_success.load(Ordering::Relaxed)),
            (
                "unavailable",
                transport.cleanup_unavailable.load(Ordering::Relaxed),
            ),
            (
                "rejected",
                transport.cleanup_rejected.load(Ordering::Relaxed),
            ),
        ]
    }

    pub fn session(&self, scope_id: &str, conversation_id: &str) -> EpochSession {
        EpochSession {
            scope_id: scope_id.into(),
            conversation_id: conversation_id.into(),
            generation: self.generation.clone(),
        }
    }

    pub async fn open(
        &self,
        session: &EpochSession,
        establishment_reference: &str,
        expires_at: u64,
        compatibility: &str,
    ) -> Result<Epoch, EpochError> {
        self.transport
            .post(
                "/open",
                Some(
                    &serde_json::to_vec(&serde_json::json!({
                        "scope_id": session.scope_id,
                        "conversation_id": session.conversation_id,
                        "generation": session.generation,
                        "establishment_reference": establishment_reference,
                        "expires_at": expires_at,
                        "compatibility": compatibility,
                    }))
                    .map_err(|_| EpochError::Malformed)?,
                ),
            )
            .await
    }

    pub async fn resolve(&self, session: &EpochSession) -> Result<Epoch, EpochError> {
        self.transport
            .post(
                "/resolve",
                Some(&serde_json::to_vec(session).map_err(|_| EpochError::Malformed)?),
            )
            .await
    }

    pub async fn transition(
        &self,
        session: &EpochSession,
        transition: &EpochTransition,
    ) -> Result<Epoch, EpochError> {
        self.transport
            .post(
                "/transition",
                Some(
                    &serde_json::to_vec(&serde_json::json!({
                        "scope_id": session.scope_id,
                        "conversation_id": session.conversation_id,
                        "generation": session.generation,
                        "predecessor_handle": transition.predecessor_handle,
                        "expected_version": transition.expected_version,
                        "transition_id": transition.transition_id,
                        "establishment_reference": transition.establishment_reference,
                        "expires_at": transition.expires_at,
                        "compatibility": transition.compatibility,
                    }))
                    .map_err(|_| EpochError::Malformed)?,
                ),
            )
            .await
    }

    pub async fn transition_result(
        &self,
        session: &EpochSession,
        transition_id: &str,
    ) -> Result<Epoch, EpochError> {
        self.transport
            .post(
                "/transition-result",
                Some(
                    &serde_json::to_vec(&serde_json::json!({
                        "scope_id": session.scope_id,
                        "conversation_id": session.conversation_id,
                        "generation": session.generation,
                        "transition_id": transition_id,
                    }))
                    .map_err(|_| EpochError::Malformed)?,
                ),
            )
            .await
    }

    pub async fn acquire(
        &self,
        session: EpochSession,
        epoch: &Epoch,
        owner: &str,
    ) -> Result<EpochGuard, EpochError> {
        let body = serde_json::to_vec(&serde_json::json!({
            "scope_id": session.scope_id,
            "conversation_id": session.conversation_id,
            "generation": session.generation,
            "handle": epoch.handle,
            "version": epoch.version,
            "owner": owner,
        }))
        .map_err(|_| EpochError::Malformed)?;
        let cleanup = self
            .cleanup
            .clone()
            .reserve_owned()
            .await
            .map_err(|_| EpochError::Unavailable)?;
        let expected = EpochExecution {
            handle: epoch.handle.clone(),
            version: epoch.version + 1,
            process_generation: session.generation.clone(),
            owner: owner.into(),
        };
        let mut guard = EpochGuard {
            transport: self.transport.clone(),
            session,
            execution: expected,
            replay_key: self.replay_key.clone(),
            cleanup: Some(cleanup),
            stage: EpochStage::Preparing,
        };
        match self
            .transport
            .post::<EpochExecution>("/acquire", Some(&body))
            .await
        {
            Ok(execution) if execution == guard.execution => Ok(guard),
            Ok(_) => Err(EpochError::Conflict),
            Err(error @ (EpochError::Conflict | EpochError::StaleGeneration)) => {
                guard.cleanup.take();
                Err(error)
            }
            Err(error) => Err(error),
        }
    }

    pub async fn close(
        &self,
        session: &EpochSession,
        handle: &str,
        version: i64,
        lifecycle: &str,
    ) -> Result<(), EpochError> {
        self.transport
            .post_unit(
                "/close",
                &serde_json::to_vec(&serde_json::json!({
                    "scope_id": session.scope_id,
                    "conversation_id": session.conversation_id,
                    "generation": session.generation,
                    "handle": handle,
                    "version": version,
                    "lifecycle": lifecycle,
                }))
                .map_err(|_| EpochError::Malformed)?,
            )
            .await
    }

    pub async fn cleanup(&self) -> Result<(), EpochError> {
        self.transport
            .post_unit(
                "/cleanup",
                &serde_json::to_vec(&serde_json::json!({"generation": self.generation}))
                    .map_err(|_| EpochError::Malformed)?,
            )
            .await
    }

    pub async fn drain(&self) {
        let (reply, receive) = tokio::sync::oneshot::channel();
        if self.cleanup.send(Cleanup::Flush(reply)).await.is_ok() {
            let _ = receive.await;
        }
    }
}

impl EpochTransport {
    async fn run_cleanup(
        self: Arc<Self>,
        mut tasks: mpsc::Receiver<Cleanup>,
        clients: mpsc::WeakSender<Cleanup>,
    ) {
        let mut retries = JoinSet::new();
        while let Some(task) = tasks.recv().await {
            let (session, execution, step) = match task {
                Cleanup::Advance(session, execution, step) => (session, execution, step),
                Cleanup::Complete(session, execution) => {
                    match self.finish_owner(&session, &execution, "completed").await {
                        Err(EpochError::Unavailable) => (session, execution, "unknown"),
                        _ => continue,
                    }
                }
                Cleanup::Flush(reply) => {
                    while retries.join_next().await.is_some() {}
                    let _ = reply.send(());
                    continue;
                }
            };
            if let Err(EpochError::Unavailable) =
                self.finish_owner(&session, &execution, step).await
            {
                let transport = self.clone();
                let clients = clients.clone();
                retries.spawn(async move {
                    let mut delay = Duration::from_millis(250);
                    while clients.strong_count() > 0 {
                        tokio::time::sleep(delay).await;
                        match transport.finish_owner(&session, &execution, step).await {
                            Err(EpochError::Unavailable) => {
                                delay = (delay * 2).min(Duration::from_secs(10));
                            }
                            _ => break,
                        }
                    }
                });
                if retries.len() == CLEANUP_CAPACITY {
                    retries.join_next().await;
                }
            }
        }
    }

    async fn finish_owner(
        &self,
        session: &EpochSession,
        execution: &EpochExecution,
        step: &str,
    ) -> Result<(), EpochError> {
        let result = self.advance(session, execution, step).await;
        let counter = match &result {
            Ok(()) => &self.cleanup_success,
            Err(EpochError::Unavailable) => &self.cleanup_unavailable,
            Err(_) => &self.cleanup_rejected,
        };
        counter.fetch_add(1, Ordering::Relaxed);
        if let Err(error) = &result {
            tracing::warn!(step, ?error, "Gateway Epoch ownership cleanup failed");
        }
        result
    }

    async fn advance(
        &self,
        session: &EpochSession,
        execution: &EpochExecution,
        step: &str,
    ) -> Result<(), EpochError> {
        self.post_unit(
            "/advance",
            &serde_json::to_vec(&serde_json::json!({
                "scope_id": session.scope_id,
                "conversation_id": session.conversation_id,
                "generation": session.generation,
                "execution": execution,
                "step": step,
            }))
            .map_err(|_| EpochError::Malformed)?,
        )
        .await
    }

    async fn post<T: DeserializeOwned>(
        &self,
        path: &str,
        body: Option<&[u8]>,
    ) -> Result<T, EpochError> {
        let (status, response) = self
            .uds
            .private_request("POST", &format!("{PATH}{path}"), body, &self.token)
            .await
            .map_err(|_| EpochError::Unavailable)?;
        if !(200..300).contains(&status) {
            return Err(EpochError::from_status(status));
        }
        serde_json::from_slice(&response).map_err(|_| EpochError::Malformed)
    }

    async fn post_unit(&self, path: &str, body: &[u8]) -> Result<(), EpochError> {
        let (status, _) = self
            .uds
            .private_request("POST", &format!("{PATH}{path}"), Some(body), &self.token)
            .await
            .map_err(|_| EpochError::Unavailable)?;
        match status {
            204 => Ok(()),
            _ => Err(EpochError::from_status(status)),
        }
    }
}

pub struct EpochGuard {
    transport: Arc<EpochTransport>,
    session: EpochSession,
    execution: EpochExecution,
    replay_key: Option<ring::hmac::Key>,
    cleanup: Option<OwnedPermit<Cleanup>>,
    stage: EpochStage,
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum EpochStage {
    Preparing,
    Sending,
    Failed,
    ReleaseAuthorized,
}

enum Cleanup {
    Advance(EpochSession, EpochExecution, &'static str),
    Complete(EpochSession, EpochExecution),
    Flush(tokio::sync::oneshot::Sender<()>),
}

#[derive(Deserialize)]
struct ProcessGeneration {
    generation: String,
}

impl EpochGuard {
    pub(crate) fn handle(&self) -> &str {
        &self.execution.handle
    }

    pub async fn preparing(&self) -> Result<(), EpochError> {
        self.transport
            .advance(&self.session, &self.execution, "preparing")
            .await
    }

    pub async fn sending(&mut self) -> Result<(), EpochError> {
        self.transport
            .advance(&self.session, &self.execution, "sending")
            .await?;
        self.stage = EpochStage::Sending;
        Ok(())
    }

    pub async fn before_release(&self) -> Result<(), EpochError> {
        self.transport
            .advance(&self.session, &self.execution, "before_release")
            .await
    }

    pub(crate) fn release_refused(&mut self) {
        self.stage = EpochStage::Failed;
    }

    fn abort_step(&self) -> &'static str {
        match self.stage {
            EpochStage::Preparing | EpochStage::Failed => "failed",
            EpochStage::Sending | EpochStage::ReleaseAuthorized => "unknown",
        }
    }

    pub async fn release_authorized(&mut self) -> Result<(), EpochError> {
        self.transport
            .advance(&self.session, &self.execution, "release_authorized")
            .await?;
        self.stage = EpochStage::ReleaseAuthorized;
        Ok(())
    }

    pub async fn finish(
        mut self,
        send_state: ModelSendState,
        released: bool,
    ) -> Result<(), EpochError> {
        let step = if released {
            if self.stage != EpochStage::ReleaseAuthorized {
                self.release_authorized().await?;
            }
            "completed"
        } else {
            if matches!(
                send_state,
                ModelSendState::NoSend | ModelSendState::DefinitelyNotSent
            ) {
                self.stage = EpochStage::Failed;
            }
            self.abort_step()
        };
        let result = self
            .transport
            .finish_owner(&self.session, &self.execution, step)
            .await;
        if !matches!(result, Err(EpochError::Unavailable)) {
            self.cleanup.take();
        }
        result
    }

    pub(crate) fn complete_after_delivery(mut self) {
        if let Some(cleanup) = self.cleanup.take() {
            cleanup.send(Cleanup::Complete(
                self.session.clone(),
                self.execution.clone(),
            ));
        }
    }
}

impl Drop for EpochGuard {
    fn drop(&mut self) {
        if let Some(cleanup) = self.cleanup.take() {
            cleanup.send(Cleanup::Advance(
                self.session.clone(),
                self.execution.clone(),
                self.abort_step(),
            ));
        }
    }
}

impl From<GateError> for EpochError {
    fn from(error: GateError) -> Self {
        match error {
            GateError::GateRejected(rejection) => Self::from_status(rejection.status),
            _ => Self::Unavailable,
        }
    }
}
