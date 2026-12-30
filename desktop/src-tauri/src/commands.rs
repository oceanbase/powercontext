/*
 * Copyright (c) 2026 OceanBase.
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 * http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */

use crate::{
    connections::{
        profiles::ProfileInput,
        session::{ConnectionManager, DesktopState, ScopeMutationResult},
    },
    error::SafeError,
    ipc::authorize_window,
    session_observations::{SessionObservations, SessionSummary},
    transport::{
        ApiFailure,
        wire::{ScopeDescriptor, ScopeExternalReference, ScopePage},
    },
};
pub struct HostState {
    pub manager: Result<ConnectionManager, SafeError>,
}

pub struct LocalModelState(pub Result<crate::local_models::LocalModelStore, SafeError>);

impl LocalModelState {
    fn store(
        &self,
    ) -> Result<&crate::local_models::LocalModelStore, crate::ops_bridge::OpsBridgeError> {
        self.0
            .as_ref()
            .map_err(|_| crate::ops_bridge::OpsBridgeError::Storage)
    }
}

#[tauri::command]
pub fn session_summary<R: tauri::Runtime>(
    window: tauri::WebviewWindow<R>,
    state: tauri::State<'_, SessionObservations>,
) -> Result<SessionSummary, SafeError> {
    authorize_window(window.label())?;
    state.summary()
}

#[tauri::command]
pub fn reset_session_observations<R: tauri::Runtime>(
    window: tauri::WebviewWindow<R>,
    state: tauri::State<'_, SessionObservations>,
) -> Result<(), SafeError> {
    authorize_window(window.label())?;
    state.reset()
}

#[tauri::command]
pub fn preview_session_diagnostics<R: tauri::Runtime>(
    window: tauri::WebviewWindow<R>,
    state: tauri::State<'_, SessionObservations>,
) -> Result<String, SafeError> {
    authorize_window(window.label())?;
    state.diagnostic_text()
}
fn manager<'a, R: tauri::Runtime>(
    window: &tauri::WebviewWindow<R>,
    state: &'a HostState,
) -> Result<&'a ConnectionManager, ApiFailure> {
    authorize_window(window.label())?;
    state.manager.as_ref().map_err(|e| ApiFailure::before(*e))
}

#[tauri::command]
pub fn desktop_state<R: tauri::Runtime>(
    window: tauri::WebviewWindow<R>,
    state: tauri::State<'_, HostState>,
) -> Result<DesktopState, ApiFailure> {
    manager(&window, &state)?.state().map_err(Into::into)
}

#[tauri::command]
pub fn save_profile<R: tauri::Runtime>(
    window: tauri::WebviewWindow<R>,
    state: tauri::State<'_, HostState>,
    input: ProfileInput,
) -> Result<DesktopState, ApiFailure> {
    manager(&window, &state)?
        .save_profile(input)
        .map_err(Into::into)
}

#[tauri::command]
pub fn remove_profile<R: tauri::Runtime>(
    window: tauri::WebviewWindow<R>,
    state: tauri::State<'_, HostState>,
    id: String,
    revision: u32,
) -> Result<DesktopState, ApiFailure> {
    manager(&window, &state)?
        .remove_profile(&id, revision)
        .map_err(Into::into)
}

#[tauri::command]
pub async fn check_connection<R: tauri::Runtime>(
    window: tauri::WebviewWindow<R>,
    state: tauri::State<'_, HostState>,
    id: String,
    activate: bool,
) -> Result<DesktopState, ApiFailure> {
    manager(&window, &state)?.check(&id, activate).await
}

#[tauri::command]
pub async fn retry_connection<R: tauri::Runtime>(
    window: tauri::WebviewWindow<R>,
    state: tauri::State<'_, HostState>,
    generation: u32,
    recheck_active: Option<bool>,
) -> Result<DesktopState, ApiFailure> {
    manager(&window, &state)?
        .retry_connection(generation, recheck_active.unwrap_or(false))
        .await
}

#[tauri::command]
pub async fn probe_readiness<R: tauri::Runtime>(
    window: tauri::WebviewWindow<R>,
    state: tauri::State<'_, HostState>,
    id: String,
    revision: u32,
) -> Result<DesktopState, ApiFailure> {
    manager(&window, &state)?
        .probe_readiness(&id, revision)
        .await
}

#[tauri::command]
pub fn disconnect<R: tauri::Runtime>(
    window: tauri::WebviewWindow<R>,
    state: tauri::State<'_, HostState>,
) -> Result<DesktopState, ApiFailure> {
    manager(&window, &state)?.disconnect().map_err(Into::into)
}

#[tauri::command]
pub fn invalidate_profile<R: tauri::Runtime>(
    window: tauri::WebviewWindow<R>,
    state: tauri::State<'_, HostState>,
    id: String,
) -> Result<DesktopState, ApiFailure> {
    manager(&window, &state)?
        .invalidate_profile(&id)
        .map_err(Into::into)
}

#[tauri::command]
pub async fn list_scopes<R: tauri::Runtime>(
    window: tauri::WebviewWindow<R>,
    state: tauri::State<'_, HostState>,
    generation: u32,
    query: String,
    cursor: Option<String>,
) -> Result<ScopePage, ApiFailure> {
    manager(&window, &state)?
        .scopes(generation, &query, cursor.as_deref())
        .await
}

#[tauri::command]
pub async fn default_scope<R: tauri::Runtime>(
    window: tauri::WebviewWindow<R>,
    state: tauri::State<'_, HostState>,
    generation: u32,
) -> Result<ScopeDescriptor, ApiFailure> {
    manager(&window, &state)?.default_scope(generation).await
}

#[tauri::command]
pub async fn select_scope<R: tauri::Runtime>(
    window: tauri::WebviewWindow<R>,
    state: tauri::State<'_, HostState>,
    generation: u32,
    id: String,
) -> Result<DesktopState, ApiFailure> {
    manager(&window, &state)?
        .select_scope(generation, &id)
        .await
}

#[allow(clippy::too_many_arguments)]
#[tauri::command]
pub async fn create_scope<R: tauri::Runtime>(
    window: tauri::WebviewWindow<R>,
    state: tauri::State<'_, HostState>,
    generation: u32,
    title: String,
    summary: String,
    idempotency_key: String,
    parent_scope_id: Option<String>,
    context_references: Option<Vec<String>>,
) -> Result<ScopeMutationResult, ApiFailure> {
    manager(&window, &state)?
        .create_scope(
            generation,
            &title,
            &summary,
            &idempotency_key,
            parent_scope_id.as_deref(),
            context_references.as_deref(),
        )
        .await
}

#[allow(clippy::too_many_arguments)]
#[tauri::command]
pub async fn update_scope<R: tauri::Runtime>(
    window: tauri::WebviewWindow<R>,
    state: tauri::State<'_, HostState>,
    generation: u32,
    scope_id: String,
    expected_version: i64,
    title: String,
    summary: String,
    parent_scope_id: Option<String>,
    context_references: Option<Vec<String>>,
    external_references: Option<Vec<ScopeExternalReference>>,
) -> Result<ScopeMutationResult, ApiFailure> {
    manager(&window, &state)?
        .update_scope(
            generation,
            &scope_id,
            expected_version,
            &title,
            &summary,
            parent_scope_id.as_deref(),
            context_references.as_deref(),
            external_references.as_deref(),
        )
        .await
}

#[tauri::command]
pub fn cancel_scope_reads<R: tauri::Runtime>(
    window: tauri::WebviewWindow<R>,
    state: tauri::State<'_, HostState>,
    generation: u32,
) -> Result<(), ApiFailure> {
    manager(&window, &state)?
        .cancel_scope_reads(generation)
        .map_err(Into::into)
}

#[tauri::command]
pub async fn observe_runtime_liveness<R: tauri::Runtime>(
    window: tauri::WebviewWindow<R>,
    state: tauri::State<'_, HostState>,
    generation: u32,
) -> Result<
    crate::connections::session::RuntimeFact<crate::transport::wire::HealthResponse>,
    ApiFailure,
> {
    manager(&window, &state)?
        .observe_runtime_liveness(generation)
        .await
}
#[tauri::command]
pub async fn observe_runtime_capabilities<R: tauri::Runtime>(
    window: tauri::WebviewWindow<R>,
    state: tauri::State<'_, HostState>,
    generation: u32,
) -> Result<
    crate::connections::session::RuntimeFact<crate::connections::session::RuntimeCapabilities>,
    ApiFailure,
> {
    manager(&window, &state)?
        .observe_runtime_capabilities(generation)
        .await
}
#[tauri::command]
pub async fn read_server_configuration<R: tauri::Runtime>(
    window: tauri::WebviewWindow<R>,
    state: tauri::State<'_, HostState>,
    generation: u32,
) -> Result<crate::transport::wire::ServerConfigurationResponse, ApiFailure> {
    manager(&window, &state)?.configuration(generation).await
}
#[tauri::command]
pub async fn update_server_configuration<R: tauri::Runtime>(
    window: tauri::WebviewWindow<R>,
    state: tauri::State<'_, HostState>,
    generation: u32,
    request: crate::transport::wire::UpdateConfigRequest,
) -> Result<crate::transport::wire::UpdateConfigResponse, ApiFailure> {
    manager(&window, &state)?
        .update_configuration(generation, request)
        .await
}
#[tauri::command]
pub async fn probe_runtime_readiness<R: tauri::Runtime>(
    window: tauri::WebviewWindow<R>,
    state: tauri::State<'_, HostState>,
    generation: u32,
) -> Result<
    crate::connections::session::RuntimeFact<crate::transport::wire::ReadinessStatus>,
    ApiFailure,
> {
    manager(&window, &state)?
        .probe_runtime_readiness(generation)
        .await
}
#[tauri::command]
pub fn cancel_runtime_reads<R: tauri::Runtime>(
    window: tauri::WebviewWindow<R>,
    state: tauri::State<'_, HostState>,
    generation: u32,
) -> Result<(), ApiFailure> {
    manager(&window, &state)?
        .cancel_runtime_reads(generation)
        .map_err(Into::into)
}
#[tauri::command]
pub async fn get_stats<R: tauri::Runtime>(
    window: tauri::WebviewWindow<R>,
    state: tauri::State<'_, HostState>,
    generation: u32,
    period: crate::transport::wire::StatsPeriod,
) -> Result<crate::transport::ExactScopeStatistics, ApiFailure> {
    manager(&window, &state)?.stats(generation, period).await
}
#[tauri::command]
pub fn cancel_stats_reads<R: tauri::Runtime>(
    window: tauri::WebviewWindow<R>,
    state: tauri::State<'_, HostState>,
    generation: u32,
) -> Result<(), ApiFailure> {
    manager(&window, &state)?
        .cancel_stats_reads(generation)
        .map_err(Into::into)
}
#[tauri::command]
pub async fn remember_memory<R: tauri::Runtime>(
    window: tauri::WebviewWindow<R>,
    state: tauri::State<'_, HostState>,
    generation: u32,
    text: String,
) -> Result<crate::connections::session::WriteOutcome, ApiFailure> {
    manager(&window, &state)?.remember(generation, &text).await
}
#[tauri::command]
pub async fn list_atomic_memories<R: tauri::Runtime>(
    window: tauri::WebviewWindow<R>,
    state: tauri::State<'_, HostState>,
    generation: u32,
    lifecycle: Option<crate::transport::wire::AtomicMemoryState>,
    cursor: Option<String>,
) -> Result<crate::transport::wire::ListAtomicMemoryResponse, ApiFailure> {
    manager(&window, &state)?
        .list_atomic_memories(generation, lifecycle, cursor.as_deref())
        .await
}
#[tauri::command]
pub async fn search_memory<R: tauri::Runtime>(
    window: tauri::WebviewWindow<R>,
    state: tauri::State<'_, HostState>,
    generation: u32,
    query: String,
) -> Result<crate::transport::MemorySearchResponse, ApiFailure> {
    manager(&window, &state)?
        .search_memory(generation, &query)
        .await
}
#[tauri::command]
pub async fn atomic_memory_entry<R: tauri::Runtime>(
    window: tauri::WebviewWindow<R>,
    state: tauri::State<'_, HostState>,
    generation: u32,
    artifact: crate::transport::wire::ArtifactReference,
) -> Result<crate::transport::AtomicMemoryDetail, ApiFailure> {
    manager(&window, &state)?
        .atomic_memory_entry(generation, &artifact)
        .await
}
#[tauri::command]
pub async fn atomic_memory_state<R: tauri::Runtime>(
    window: tauri::WebviewWindow<R>,
    state: tauri::State<'_, HostState>,
    generation: u32,
    artifact_id: String,
) -> Result<crate::transport::wire::AtomicMemoryStateResponse, ApiFailure> {
    manager(&window, &state)?
        .atomic_memory_state(generation, &artifact_id)
        .await
}
#[tauri::command]
pub async fn replace_atomic_memory<R: tauri::Runtime>(
    window: tauri::WebviewWindow<R>,
    state: tauri::State<'_, HostState>,
    generation: u32,
    artifact: crate::transport::wire::ArtifactReference,
    kind: String,
    text: String,
    description: Option<String>,
) -> Result<crate::connections::session::AtomicMemoryEditOutcome, ApiFailure> {
    manager(&window, &state)?
        .replace_atomic_memory(generation, &artifact, &kind, &text, description.as_deref())
        .await
}
#[tauri::command]
pub async fn forget_atomic_memory<R: tauri::Runtime>(
    window: tauri::WebviewWindow<R>,
    state: tauri::State<'_, HostState>,
    generation: u32,
    artifact: crate::transport::wire::ArtifactReference,
    state_version: i64,
) -> Result<crate::connections::session::WriteOutcome, ApiFailure> {
    manager(&window, &state)?
        .forget_atomic_memory(generation, &artifact, state_version)
        .await
}
#[tauri::command]
pub fn cancel_memory_reads<R: tauri::Runtime>(
    window: tauri::WebviewWindow<R>,
    state: tauri::State<'_, HostState>,
    generation: u32,
) -> Result<(), ApiFailure> {
    manager(&window, &state)?
        .cancel_memory_reads(generation)
        .map_err(Into::into)
}

#[tauri::command]
pub async fn ops_references<R: tauri::Runtime>(
    window: tauri::WebviewWindow<R>,
    state: tauri::State<'_, crate::ops_bridge::OpsHost>,
) -> Result<crate::ops_bridge::OpsReferences, crate::ops_bridge::OpsBridgeError> {
    authorize_window(window.label()).map_err(|_| crate::ops_bridge::OpsBridgeError::Forbidden)?;
    let host = state.inner().clone();
    tauri::async_runtime::spawn_blocking(move || host.references())
        .await
        .map_err(|_| crate::ops_bridge::OpsBridgeError::ProcessFailure)?
}
#[tauri::command]
pub async fn ops_agent_verify<R: tauri::Runtime>(
    window: tauri::WebviewWindow<R>,
    state: tauri::State<'_, crate::ops_bridge::OpsHost>,
    input: crate::ops_bridge::AgentVerifyInput,
) -> Result<crate::ops_bridge::AgentVerifyReply, crate::ops_bridge::OpsBridgeError> {
    authorize_window(window.label()).map_err(|_| crate::ops_bridge::OpsBridgeError::Forbidden)?;
    state.agent_verify(input).await
}

#[tauri::command]
pub fn ops_cancel_agent_verify<R: tauri::Runtime>(
    window: tauri::WebviewWindow<R>,
    state: tauri::State<'_, crate::ops_bridge::OpsHost>,
    input: crate::ops_bridge::AgentVerifyInput,
) -> Result<(), crate::ops_bridge::OpsBridgeError> {
    authorize_window(window.label()).map_err(|_| crate::ops_bridge::OpsBridgeError::Forbidden)?;
    state.cancel_agent_verify(input)
}

#[tauri::command]
pub async fn ops_agent_discover<R: tauri::Runtime>(
    window: tauri::WebviewWindow<R>,
    state: tauri::State<'_, crate::ops_bridge::OpsHost>,
    connections: tauri::State<'_, HostState>,
    input: crate::ops_bridge::AgentDiscoverInput,
) -> Result<crate::ops_bridge::AgentDiscoveryReply, crate::ops_bridge::OpsBridgeError> {
    authorize_window(window.label()).map_err(|_| crate::ops_bridge::OpsBridgeError::Forbidden)?;
    let mut reply = state.agent_discover(input).await?;
    // Each subscriber projects against its current profiles, even for a shared read.
    if let Ok(manager) = &connections.manager
        && let Ok(snapshot) = manager.state()
    {
        reply.correlate(
            &snapshot.profiles,
            snapshot.active.as_ref().map(|a| a.connection_id.as_str()),
        );
    }
    Ok(reply)
}
#[tauri::command]
pub async fn ops_inspect<R: tauri::Runtime>(
    window: tauri::WebviewWindow<R>,
    state: tauri::State<'_, crate::ops_bridge::OpsHost>,
) -> Result<crate::ops_bridge::OpsInspectionReply, crate::ops_bridge::OpsBridgeError> {
    authorize_window(window.label()).map_err(|_| crate::ops_bridge::OpsBridgeError::Forbidden)?;
    let host = state.inner().clone();
    tauri::async_runtime::spawn_blocking(move || host.inspect())
        .await
        .map_err(|_| crate::ops_bridge::OpsBridgeError::ProcessFailure)
}
#[tauri::command]
pub async fn ops_config_validate<R: tauri::Runtime>(
    window: tauri::WebviewWindow<R>,
    state: tauri::State<'_, crate::ops_bridge::OpsHost>,
) -> Result<crate::ops_bridge::OpsValidationReply, crate::ops_bridge::OpsBridgeError> {
    authorize_window(window.label()).map_err(|_| crate::ops_bridge::OpsBridgeError::Forbidden)?;
    let host = state.inner().clone();
    tauri::async_runtime::spawn_blocking(move || host.config_validate())
        .await
        .map_err(|_| crate::ops_bridge::OpsBridgeError::ProcessFailure)
}
#[tauri::command]
pub async fn ops_preflight<R: tauri::Runtime>(
    window: tauri::WebviewWindow<R>,
    state: tauri::State<'_, crate::ops_bridge::OpsHost>,
    input: crate::ops_bridge::OpsPreflightInput,
) -> Result<crate::ops_bridge::OpsPreflightReply, crate::ops_bridge::OpsBridgeError> {
    authorize_window(window.label()).map_err(|_| crate::ops_bridge::OpsBridgeError::Forbidden)?;
    let host = state.inner().clone();
    tauri::async_runtime::spawn_blocking(move || host.preflight(input))
        .await
        .map_err(|_| crate::ops_bridge::OpsBridgeError::ProcessFailure)?
}
#[tauri::command]
pub async fn ops_apply<R: tauri::Runtime>(
    window: tauri::WebviewWindow<R>,
    state: tauri::State<'_, crate::ops_bridge::OpsHost>,
    input: crate::ops_bridge::OpsApprovalInput,
) -> Result<crate::ops_bridge::OpsOperationReply, crate::ops_bridge::OpsBridgeError> {
    use tauri::Emitter;
    authorize_window(window.label()).map_err(|_| crate::ops_bridge::OpsBridgeError::Forbidden)?;
    let host = state.inner().clone();
    tauri::async_runtime::spawn_blocking(move || {
        host.apply(input, move |event| {
            let _ = window.emit_to(
                tauri::EventTarget::webview_window("main"),
                crate::ops_bridge::PROGRESS_EVENT,
                event,
            );
        })
    })
    .await
    .map_err(|_| crate::ops_bridge::OpsBridgeError::ProcessFailure)?
}
#[tauri::command]
pub async fn ops_resume<R: tauri::Runtime>(
    window: tauri::WebviewWindow<R>,
    state: tauri::State<'_, crate::ops_bridge::OpsHost>,
    input: crate::ops_bridge::OpsApprovalInput,
) -> Result<crate::ops_bridge::OpsOperationReply, crate::ops_bridge::OpsBridgeError> {
    use tauri::Emitter;
    authorize_window(window.label()).map_err(|_| crate::ops_bridge::OpsBridgeError::Forbidden)?;
    let host = state.inner().clone();
    tauri::async_runtime::spawn_blocking(move || {
        host.resume(input, move |event| {
            let _ = window.emit_to(
                tauri::EventTarget::webview_window("main"),
                crate::ops_bridge::PROGRESS_EVENT,
                event,
            );
        })
    })
    .await
    .map_err(|_| crate::ops_bridge::OpsBridgeError::ProcessFailure)?
}
#[tauri::command]
pub async fn ops_operation_status<R: tauri::Runtime>(
    window: tauri::WebviewWindow<R>,
    state: tauri::State<'_, crate::ops_bridge::OpsHost>,
    input: crate::ops_bridge::OpsStatusInput,
) -> Result<crate::ops_bridge::OpsOperationReply, crate::ops_bridge::OpsBridgeError> {
    authorize_window(window.label()).map_err(|_| crate::ops_bridge::OpsBridgeError::Forbidden)?;
    let host = state.inner().clone();
    tauri::async_runtime::spawn_blocking(move || host.operation_status(input))
        .await
        .map_err(|_| crate::ops_bridge::OpsBridgeError::ProcessFailure)?
}
#[tauri::command]
pub async fn ops_cancel<R: tauri::Runtime>(
    window: tauri::WebviewWindow<R>,
    state: tauri::State<'_, crate::ops_bridge::OpsHost>,
    input: crate::ops_bridge::OpsCancelInput,
) -> Result<crate::ops_bridge::OpsOperationReply, crate::ops_bridge::OpsBridgeError> {
    authorize_window(window.label()).map_err(|_| crate::ops_bridge::OpsBridgeError::Forbidden)?;
    let host = state.inner().clone();
    tauri::async_runtime::spawn_blocking(move || host.cancel(input))
        .await
        .map_err(|_| crate::ops_bridge::OpsBridgeError::ProcessFailure)?
}

/// An explicit setup action may probe readiness and select the public default Scope.
#[tauri::command]
pub async fn connect_local_server<R: tauri::Runtime>(
    window: tauri::WebviewWindow<R>,
    state: tauri::State<'_, HostState>,
    ops: tauri::State<'_, crate::ops_bridge::OpsHost>,
    generation: u32,
) -> Result<DesktopState, ApiFailure> {
    let manager = manager(&window, &state)?;
    if manager.state()?.generation != generation {
        return Err(SafeError::StaleContext.into());
    }
    let host = ops.inner().clone();
    let (endpoint, version) =
        tauri::async_runtime::spawn_blocking(move || host.connection_target())
            .await
            .map_err(|_| SafeError::ProcessFailure)?
            .map_err(|error| match error {
                crate::ops_bridge::OpsBridgeError::IntegrityFailure => SafeError::IntegrityFailure,
                crate::ops_bridge::OpsBridgeError::InvalidInput => SafeError::InvalidInput,
                crate::ops_bridge::OpsBridgeError::Storage => SafeError::Storage,
                crate::ops_bridge::OpsBridgeError::Busy => SafeError::Busy,
                crate::ops_bridge::OpsBridgeError::Timeout => SafeError::Timeout,
                crate::ops_bridge::OpsBridgeError::ForeignBinding => SafeError::Conflict,
                crate::ops_bridge::OpsBridgeError::InvalidResponse => SafeError::InvalidResponse,
                crate::ops_bridge::OpsBridgeError::Unavailable
                | crate::ops_bridge::OpsBridgeError::UnsupportedPlatform => {
                    SafeError::RuntimeNotReady
                }
                _ => SafeError::ProcessFailure,
            })?;
    manager.connect_local(generation, endpoint, version).await
}

#[tauri::command]
pub async fn ops_local_model_status<R: tauri::Runtime>(
    window: tauri::WebviewWindow<R>,
    ops: tauri::State<'_, crate::ops_bridge::OpsHost>,
    models: tauri::State<'_, LocalModelState>,
) -> Result<crate::ops_bridge::OpsLocalModelStatusReply, crate::ops_bridge::OpsBridgeError> {
    authorize_window(window.label()).map_err(|_| crate::ops_bridge::OpsBridgeError::Forbidden)?;
    let host = ops.inner().clone();
    let store = models.store()?.clone();
    tauri::async_runtime::spawn_blocking(move || host.model_status(Some(&store)))
        .await
        .map_err(|_| crate::ops_bridge::OpsBridgeError::ProcessFailure)
}

#[tauri::command]
pub async fn ops_check_local_model<R: tauri::Runtime>(
    window: tauri::WebviewWindow<R>,
    ops: tauri::State<'_, crate::ops_bridge::OpsHost>,
    models: tauri::State<'_, LocalModelState>,
    input: crate::ops_bridge::OpsLocalModelCheckInput,
) -> Result<crate::ops_bridge::OpsLocalModelCheckReply, crate::ops_bridge::OpsBridgeError> {
    authorize_window(window.label()).map_err(|_| crate::ops_bridge::OpsBridgeError::Forbidden)?;
    let host = ops.inner().clone();
    let store = models.store()?.clone();
    tauri::async_runtime::spawn_blocking(move || host.check_local_model(Some(&store), input))
        .await
        .map_err(|_| crate::ops_bridge::OpsBridgeError::ProcessFailure)
}

#[tauri::command]
pub async fn ops_save_local_model_config<R: tauri::Runtime>(
    window: tauri::WebviewWindow<R>,
    ops: tauri::State<'_, crate::ops_bridge::OpsHost>,
    models: tauri::State<'_, LocalModelState>,
    input: crate::ops_bridge::OpsLocalModelSaveInput,
) -> Result<crate::ops_bridge::OpsLocalModelSaveReply, crate::ops_bridge::OpsBridgeError> {
    use tauri::Emitter;
    authorize_window(window.label()).map_err(|_| crate::ops_bridge::OpsBridgeError::Forbidden)?;
    let host = ops.inner().clone();
    let store = models.store()?.clone();
    tauri::async_runtime::spawn_blocking(move || {
        host.save_local_model_config(&store, input, move |event| {
            let _ = window.emit_to(
                tauri::EventTarget::webview_window("main"),
                crate::ops_bridge::PROGRESS_EVENT,
                event,
            );
        })
    })
    .await
    .map_err(|_| crate::ops_bridge::OpsBridgeError::ProcessFailure)
}

#[tauri::command]
pub async fn ops_check_agent_model_config<R: tauri::Runtime>(
    window: tauri::WebviewWindow<R>,
    ops: tauri::State<'_, crate::ops_bridge::OpsHost>,
    models: tauri::State<'_, LocalModelState>,
    input: crate::ops_bridge::OpsAgentModelCheckInput,
) -> Result<crate::ops_bridge::OpsAgentModelCheckReply, crate::ops_bridge::OpsBridgeError> {
    use tauri::Emitter;
    authorize_window(window.label()).map_err(|_| crate::ops_bridge::OpsBridgeError::Forbidden)?;
    let host = ops.inner().clone();
    let store = models.store()?.clone();
    tauri::async_runtime::spawn_blocking(move || {
        host.check_agent_model_config(&store, input, move |event| {
            let _ = window.emit_to(
                tauri::EventTarget::webview_window("main"),
                crate::ops_bridge::PROGRESS_EVENT,
                event,
            );
        })
    })
    .await
    .map_err(|_| crate::ops_bridge::OpsBridgeError::ProcessFailure)
}
