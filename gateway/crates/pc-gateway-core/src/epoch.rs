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
use std::sync::Arc;
use tokio::sync::mpsc::{self, OwnedPermit, Sender};

const PATH: &str = "/_powercontext/private/gateway-epochs";

#[derive(Clone)]
pub struct EpochClient {
    transport: Arc<EpochTransport>,
    generation: String,
    cleanup: Sender<Cleanup>,
}

struct EpochTransport {
    uds: UdsGateClient,
    token: String,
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

#[derive(Clone, Debug, Serialize, Deserialize)]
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
    Unavailable,
    Malformed,
}

impl EpochClient {
    pub async fn start(uds: UdsGateClient, token: String) -> Result<Self, EpochError> {
        if token
            .chars()
            .any(|character| matches!(character, '\r' | '\n'))
        {
            return Err(EpochError::Malformed);
        }
        let transport = Arc::new(EpochTransport { uds, token });
        let generation: ProcessGeneration = transport.post("/process", None).await?;
        let (cleanup, mut tasks) = mpsc::channel(64);
        let client = Self {
            transport: transport.clone(),
            generation: generation.generation,
            cleanup,
        };
        tokio::spawn(async move {
            while let Some(task) = tasks.recv().await {
                match task {
                    Cleanup::Advance(session, execution, step) => {
                        let _ = transport.advance(&session, &execution, step).await;
                    }
                    Cleanup::Complete(session, execution) => {
                        if transport
                            .advance(&session, &execution, "completed")
                            .await
                            .is_err()
                        {
                            let _ = transport.advance(&session, &execution, "unknown").await;
                        }
                    }
                    Cleanup::Flush(reply) => {
                        let _ = reply.send(());
                    }
                }
            }
        });
        let _ = client.cleanup().await;
        Ok(client)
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
            session: session.clone(),
            execution: expected.clone(),
            cleanup: Some(cleanup),
            stage: EpochStage::Preparing,
        };
        let execution: Result<EpochExecution, EpochError> = self
            .transport
            .post(
                "/acquire",
                Some(
                    &serde_json::to_vec(&serde_json::json!({
                        "scope_id": session.scope_id,
                        "conversation_id": session.conversation_id,
                        "generation": session.generation,
                        "handle": epoch.handle,
                        "version": epoch.version,
                        "owner": owner,
                    }))
                    .map_err(|_| EpochError::Malformed)?,
                ),
            )
            .await;
        let execution = match execution {
            Ok(execution)
                if execution.handle == expected.handle
                    && execution.version == expected.version
                    && execution.process_generation == expected.process_generation
                    && execution.owner == expected.owner =>
            {
                execution
            }
            Ok(_) => {
                return Err(EpochError::Conflict);
            }
            Err(error) => {
                return Err(error);
            }
        };
        guard.execution = execution;
        Ok(guard)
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
        if status == 409 {
            return Err(EpochError::Conflict);
        }
        if !(200..300).contains(&status) {
            return Err(EpochError::Unavailable);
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
            409 => Err(EpochError::Conflict),
            _ => Err(EpochError::Unavailable),
        }
    }
}

pub struct EpochGuard {
    transport: Arc<EpochTransport>,
    session: EpochSession,
    execution: EpochExecution,
    cleanup: Option<OwnedPermit<Cleanup>>,
    stage: EpochStage,
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum EpochStage {
    Preparing,
    Sending,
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
            match send_state {
                ModelSendState::NoSend | ModelSendState::DefinitelyNotSent => "failed",
                ModelSendState::PossiblySent | ModelSendState::ResponseReceived => "unknown",
            }
        };
        self.transport
            .advance(&self.session, &self.execution, step)
            .await?;
        self.cleanup.take();
        Ok(())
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
        let step = if self.stage == EpochStage::Preparing {
            "failed"
        } else {
            "unknown"
        };
        if let Some(cleanup) = self.cleanup.take() {
            cleanup.send(Cleanup::Advance(
                self.session.clone(),
                self.execution.clone(),
                step,
            ));
        }
    }
}

impl From<GateError> for EpochError {
    fn from(error: GateError) -> Self {
        match error {
            GateError::GateRejected(rejection) if rejection.status == 409 => Self::Conflict,
            _ => Self::Unavailable,
        }
    }
}
