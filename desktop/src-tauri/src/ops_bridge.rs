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

//! Native-only approvals and durable references for independent Ops v1 invocations.

use crate::{
    credentials::StorageChoice,
    local_models::{
        LocalModelCapability, LocalModelStore, ModelProtocol, PreparedModelCredential,
        normalize_model_endpoint,
    },
    session_observations::{OpsCallObservation, SessionObservations},
};
use serde_json::{Value, json};
use std::{
    collections::HashMap,
    path::PathBuf,
    sync::{
        Arc, Condvar, Mutex,
        atomic::{AtomicBool, Ordering},
    },
    time::{Duration, Instant},
};
use uuid::Uuid;

mod process;
mod trust;
mod types;
mod wire;
pub use types::*;

#[cfg(windows)]
pub use trust::install_windows_ops;

const APPROVAL_TTL: Duration = Duration::from_secs(600);
const STARTUP_HANDOFF_TTL: Duration = Duration::from_secs(30);
const MAX_APPROVALS: usize = 32;
pub const PROGRESS_EVENT: &str = "ops-progress";

pub(crate) fn resolve_local_data_dir(
    local_data: Option<PathBuf>,
    home: Option<&std::path::Path>,
) -> Option<PathBuf> {
    #[cfg(target_os = "linux")]
    {
        resolve_local_data_dir_from(
            local_data,
            home,
            std::env::var_os("XDG_DATA_HOME").map(PathBuf::from),
        )
    }
    #[cfg(not(target_os = "linux"))]
    {
        let _ = home;
        local_data
    }
}

#[cfg(target_os = "linux")]
fn resolve_local_data_dir_from(
    local_data: Option<PathBuf>,
    home: Option<&std::path::Path>,
    configured_data_home: Option<PathBuf>,
) -> Option<PathBuf> {
    let _ = local_data;
    trust::trusted_linux_data_home_from(home, configured_data_home)
}

#[derive(Clone)]
pub struct OpsHost(Arc<Host>, Option<SessionObservations>);
struct Host {
    trust: trust::Trust,
    approvals: Mutex<HashMap<String, Approval>>,
    startup_handoff: Mutex<Option<StartupHandoff>>,
    references: Mutex<trust::References>,
    active: Arc<Active>,
    #[cfg(test)]
    deadline: Option<Duration>,
}
struct StartupHandoff {
    approval_id: String,
    verified: Option<VerifiedStartup>,
}
struct VerifiedStartup {
    operation_id: String,
    confirmed_at: Instant,
    components: OpsComponents,
}
struct Approval {
    plan: Value,
    operation: OpsOperation,
    options: OpsOptions,
    binding: String,
    resume: Option<OpsResumeReference>,
    created: Instant,
}
#[derive(Default)]
struct Active {
    counts: Mutex<[usize; 2]>,
    ready: Condvar,
    closing: AtomicBool,
}
struct CallGuard {
    active: Arc<Active>,
    lane: usize,
}
impl Drop for CallGuard {
    fn drop(&mut self) {
        if let Ok(mut counts) = self.active.counts.lock() {
            counts[self.lane] -= 1;
            self.active.ready.notify_all();
        }
    }
}

impl OpsHost {
    pub fn new(
        resources: Option<PathBuf>,
        local_data: Option<PathBuf>,
        home: Option<PathBuf>,
    ) -> Self {
        let trust = trust::Trust::new(resources, local_data, home);
        Self(
            Arc::new(Host {
                references: Mutex::new(trust::References::new(trust.support.clone())),
                trust,
                approvals: Mutex::new(HashMap::new()),
                startup_handoff: Mutex::new(None),
                active: Arc::new(Active::default()),
                #[cfg(test)]
                deadline: None,
            }),
            None,
        )
    }
    pub fn with_observations(mut self, observations: SessionObservations) -> Self {
        observations.enable_ops();
        self.1 = Some(observations);
        self
    }
    pub fn shutdown(&self) {
        self.0.active.closing.store(true, Ordering::Release);
        if let Ok(counts) = self.0.active.counts.lock() {
            let _ = self
                .0
                .active
                .ready
                .wait_timeout_while(counts, Duration::from_secs(2), |c| {
                    c.iter().sum::<usize>() > 0
                });
        }
    }
    fn enter(&self, action: OpsAction) -> Result<CallGuard, OpsBridgeError> {
        let lane = usize::from(matches!(
            action,
            OpsAction::OperationStatus | OpsAction::Cancel
        ));
        let mut counts = self
            .0
            .active
            .counts
            .lock()
            .map_err(|_| OpsBridgeError::Storage)?;
        if self.0.active.closing.load(Ordering::Acquire) {
            return Err(OpsBridgeError::ShuttingDown);
        }
        // Two reserved control slots stay available while ordinary requests are running.
        if counts[lane] >= [4, 2][lane] {
            return Err(OpsBridgeError::Busy);
        }
        counts[lane] += 1;
        Ok(CallGuard {
            active: self.0.active.clone(),
            lane,
        })
    }
    pub fn references(&self) -> Result<OpsReferences, OpsBridgeError> {
        let binding = self.0.trust.binding().ok();
        let items = self
            .0
            .references
            .lock()
            .map_err(|_| OpsBridgeError::Storage)?
            .read()?;
        Ok(OpsReferences {
            binding_available: binding.is_some(),
            login_start_choice: cfg!(windows),
            operations: items
                .into_iter()
                .map(|item| OpsOperationReference {
                    operation_id: item.operation_id,
                    operation: item.operation,
                    options: item.options,
                    binding_status: match &binding {
                        Some(b) if b.fingerprint == item.binding_id => {
                            OpsReferenceBindingStatus::Current
                        }
                        Some(_) => OpsReferenceBindingStatus::Different,
                        None => OpsReferenceBindingStatus::Unavailable,
                    },
                })
                .collect(),
        })
    }
    fn require_reference(&self, id: &str, binding: &str) -> Result<(), OpsBridgeError> {
        wire::identifier(id).map_err(|_| OpsBridgeError::InvalidInput)?;
        self.0
            .references
            .lock()
            .map_err(|_| OpsBridgeError::Storage)?
            .require(id, binding)
    }
    pub fn inspect(&self) -> OpsInspectionReply {
        let result = self.read(OpsAction::Inspect);
        match result.and_then(|(v, code)| wire::inspection(&v, code)) {
            Ok(reply) => reply,
            Err(error) => OpsInspectionReply {
                outcome: OpsOutcome::Unknown,
                components: None,
                error: None,
                bridge_error: Some(error),
                exit_code: None,
            },
        }
    }
    pub fn connection_target(
        &self,
        qualifications: &[crate::connections::session::CompatibilityProfile],
        startup_operation_id: Option<&str>,
    ) -> Result<(String, String, String), OpsBridgeError> {
        let components = match self.take_verified_startup(startup_operation_id)? {
            Some(components) => components,
            None => {
                let reply = self.inspect();
                if reply.outcome != OpsOutcome::Succeeded {
                    return Err(reply.bridge_error.unwrap_or(OpsBridgeError::ProcessFailure));
                }
                reply.components.ok_or(OpsBridgeError::InvalidResponse)?
            }
        };
        let endpoint = Self::owned_endpoint(&components)?;
        let (qualification, version) = self
            .0
            .trust
            .connection_qualification(&components, qualifications)?;
        Ok((endpoint, qualification, version))
    }
    fn take_verified_startup(
        &self,
        operation_id: Option<&str>,
    ) -> Result<Option<OpsComponents>, OpsBridgeError> {
        let Some(operation_id) = operation_id else {
            return Ok(None);
        };
        Uuid::parse_str(operation_id).map_err(|_| OpsBridgeError::InvalidInput)?;
        let mut slot = self
            .0
            .startup_handoff
            .lock()
            .map_err(|_| OpsBridgeError::Storage)?;
        let Some(handoff) = slot.as_mut() else {
            return Ok(None);
        };
        if handoff.verified.as_ref().is_some_and(|verified| {
            verified.operation_id == operation_id
                && verified.confirmed_at.elapsed() < STARTUP_HANDOFF_TTL
        }) {
            return Ok(handoff.verified.take().map(|verified| verified.components));
        }
        Ok(None)
    }
    fn owned_endpoint(components: &OpsComponents) -> Result<String, OpsBridgeError> {
        if components.manager_ownership != Some(OpsManagerOwnership::Owned)
            || components.manager != Some(OpsManagerState::Active)
            || components.registration != Some(OpsRegistrationState::Installed)
            || components.definition != Some(OpsDefinitionState::Current)
            || components.configuration != Some(OpsConfigurationState::Valid)
            || components.liveness != Some(OpsLivenessState::Live)
            || components.resources != Some(OpsRuntimeResources::Present)
            || components.installation_id.is_none()
        {
            return Err(OpsBridgeError::Unavailable);
        }
        components
            .endpoint
            .clone()
            .ok_or(OpsBridgeError::Unavailable)
    }
    pub fn config_validate(&self) -> OpsValidationReply {
        match self
            .read(OpsAction::ConfigValidate)
            .and_then(|(v, code)| wire::validation(&v, code))
        {
            Ok(reply) => reply,
            Err(error) => OpsValidationReply {
                outcome: OpsOutcome::Unknown,
                configuration: OpsConfigurationState::Unknown,
                error: None,
                bridge_error: Some(error),
                exit_code: None,
            },
        }
    }
    fn read(&self, action: OpsAction) -> Result<(Value, i32), OpsBridgeError> {
        let guard = self.enter(action)?;
        let binding = self.0.trust.binding()?;
        self.invoke(&binding, action, request(action, json!({})), guard, |_| {})
    }
    pub fn preflight(&self, input: OpsPreflightInput) -> Result<OpsPreflightReply, OpsBridgeError> {
        input.options.validate(input.operation)?;
        let setup = input.setup.unwrap_or_default();
        if setup && (input.operation != OpsOperation::Install || input.resume.is_some()) {
            return Err(OpsBridgeError::InvalidInput);
        }
        let guard = self.enter(OpsAction::Preflight)?;
        let binding = self.0.trust.binding()?;
        if let Some(previous) = input.previous_operation_id.as_deref() {
            if !setup {
                return Err(OpsBridgeError::InvalidInput);
            }
            self.require_reference(previous, &binding.fingerprint)?;
        }
        if let Some(resume) = &input.resume {
            if !(1..64).contains(&resume.expected_attempt) {
                return Err(OpsBridgeError::InvalidInput);
            }
            let references = self
                .0
                .references
                .lock()
                .map_err(|_| OpsBridgeError::Storage)?
                .read()?;
            let reference = references
                .iter()
                .find(|r| r.operation_id == resume.operation_id)
                .ok_or(OpsBridgeError::UnknownOperation)?;
            if reference.binding_id != binding.fingerprint {
                return Err(OpsBridgeError::ForeignBinding);
            }
            let (Some(operation), Some(options)) =
                (reference.operation, reference.options.as_ref())
            else {
                return Err(OpsBridgeError::UnknownOperation);
            };
            if operation != input.operation || options.wire_value() != input.options.wire_value() {
                return Err(OpsBridgeError::InvalidInput);
            }
        }
        let mut fields =
            json!({"operation":input.operation.wire_name(), "options":input.options.wire_value()});
        if setup {
            fields["setup"] = true.into();
            if let Some(previous) = input.previous_operation_id.as_deref() {
                fields["operation_id"] = previous.into();
            }
        }
        let body = request(OpsAction::Preflight, fields);
        let response = self.invoke(&binding, OpsAction::Preflight, body, guard, |_| {});
        let (message, code) = match response {
            Ok(value) => value,
            Err(error) => {
                return Ok(OpsPreflightReply {
                    outcome: OpsOutcome::Unknown,
                    approval: None,
                    connect: None,
                    previous: None,
                    error: None,
                    bridge_error: Some(error),
                    exit_code: None,
                });
            }
        };
        if message["outcome"] == "rejected" {
            return Ok(OpsPreflightReply {
                outcome: OpsOutcome::Rejected,
                approval: None,
                connect: None,
                previous: None,
                error: Some(wire::error(&message["error"])?),
                bridge_error: None,
                exit_code: Some(code),
            });
        }
        if setup && (message["connect"] == true || message.get("previous").is_some()) {
            let previous = match message.get("previous") {
                Some(value) => Some(wire::operation(
                    value,
                    input
                        .previous_operation_id
                        .as_deref()
                        .ok_or(OpsBridgeError::InvalidResponse)?,
                    code,
                )?),
                None => None,
            };
            return Ok(OpsPreflightReply {
                outcome: OpsOutcome::Succeeded,
                approval: None,
                connect: message["connect"].as_bool(),
                previous,
                error: None,
                bridge_error: None,
                exit_code: Some(code),
            });
        }
        let plan = &message["plan"];
        let (operation, options) = if setup && plan["operation"] == "start" {
            (OpsOperation::Start, OpsOptions::default())
        } else {
            (input.operation, input.options)
        };
        let mut summary = wire::plan(plan, operation, &options)?;
        if binding
            .target_digest
            .as_ref()
            .is_some_and(|digest| plan["binding_id"] != *digest)
        {
            return Err(OpsBridgeError::InvalidResponse);
        }
        if binding
            .target_id
            .as_ref()
            .is_some_and(|id| id != &summary.target.target_id)
        {
            return Err(OpsBridgeError::InvalidResponse);
        }
        if let Some(digest) = binding.catalog_digest.as_ref()
            && plan
                .get("installation")
                .is_some_and(|v| v["catalog_sha256"] != *digest)
        {
            return Err(OpsBridgeError::InvalidResponse);
        }
        let mut approvals = self
            .0
            .approvals
            .lock()
            .map_err(|_| OpsBridgeError::Storage)?;
        approvals.retain(|_, a| a.created.elapsed() < APPROVAL_TTL);
        if approvals.len() >= MAX_APPROVALS {
            return Err(OpsBridgeError::Busy);
        }
        let id = Uuid::new_v4().to_string();
        summary.approval_id = id.clone();
        approvals.insert(
            id,
            Approval {
                plan: plan.clone(),
                operation,
                options,
                binding: binding.fingerprint,
                resume: input.resume,
                created: Instant::now(),
            },
        );
        Ok(OpsPreflightReply {
            outcome: OpsOutcome::Succeeded,
            approval: Some(summary),
            connect: None,
            previous: None,
            error: None,
            bridge_error: None,
            exit_code: Some(code),
        })
    }
    pub fn apply(
        &self,
        input: OpsApprovalInput,
        emit: impl Fn(OpsProgress) + Send + 'static,
    ) -> Result<OpsOperationReply, OpsBridgeError> {
        self.approved(input, false, None, emit)
    }
    pub fn resume(
        &self,
        input: OpsApprovalInput,
        emit: impl Fn(OpsProgress) + Send + 'static,
    ) -> Result<OpsOperationReply, OpsBridgeError> {
        self.approved(input, true, None, emit)
    }
    fn approved(
        &self,
        input: OpsApprovalInput,
        resume: bool,
        secrets: Option<Value>,
        emit: impl Fn(OpsProgress) + Send + 'static,
    ) -> Result<OpsOperationReply, OpsBridgeError> {
        if Uuid::parse_str(&input.approval_id).is_err() || !trust::is_digest(&input.plan_id) {
            return Err(OpsBridgeError::InvalidInput);
        }
        let approval_id = input.approval_id.clone();
        let action = if resume {
            OpsAction::Resume
        } else {
            OpsAction::Apply
        };
        let guard = self.enter(action)?;
        let binding = self.0.trust.binding()?;
        let approval = self
            .0
            .approvals
            .lock()
            .map_err(|_| OpsBridgeError::Storage)?
            .remove(&input.approval_id)
            .ok_or(OpsBridgeError::StaleApproval)?;
        if approval.created.elapsed() >= APPROVAL_TTL
            || approval.binding != binding.fingerprint
            || approval.plan["plan_id"] != input.plan_id
            || approval.resume.is_some() != resume
        {
            return Err(OpsBridgeError::StaleApproval);
        }
        let id = approval
            .resume
            .as_ref()
            .map(|r| r.operation_id.clone())
            .unwrap_or_else(|| Uuid::new_v4().to_string());
        if resume {
            self.require_reference(&id, &binding.fingerprint)?;
        }
        // Metadata identifies the approved action for recovery; only Ops owns its outcome.
        self.0
            .references
            .lock()
            .map_err(|_| OpsBridgeError::Storage)?
            .add(
                &id,
                &binding.fingerprint,
                approval.operation,
                approval.options,
            )?;
        let startup = matches!(
            approval.operation,
            OpsOperation::Install | OpsOperation::Start
        );
        // Any subsequent approved mutation supersedes an unconsumed startup handoff.
        *self
            .0
            .startup_handoff
            .lock()
            .map_err(|_| OpsBridgeError::Storage)? = startup.then(|| StartupHandoff {
            approval_id: approval_id.clone(),
            verified: None,
        });
        let mut fields = json!({"operation_id":id, "plan":approval.plan, "authorization":{"plan_id":input.plan_id,"approved":true}});
        if let Some(reference) = approval.resume {
            fields["expected_attempt"] = reference.expected_attempt.into();
        }
        if let Some(secrets) = secrets {
            fields["secrets"] = secrets;
        }
        let progress_approval_id = approval_id.clone();
        let reply = self.operation(&binding, action, id, fields, guard, move |mut progress| {
            progress.approval_id = Some(progress_approval_id.clone());
            emit(progress);
        })?;
        if startup && reply.outcome == OpsOutcome::Succeeded {
            let components = reply
                .status
                .as_ref()
                .and_then(|status| status.result.as_ref())
                .and_then(|result| result.components.as_ref());
            if let Some(components) = components.filter(|components| {
                components.readiness == Some(OpsReadinessState::VerifiedDuringOperation)
                    && Self::owned_endpoint(components).is_ok()
            }) {
                let mut slot = self
                    .0
                    .startup_handoff
                    .lock()
                    .map_err(|_| OpsBridgeError::Storage)?;
                if let Some(handoff) = slot.as_mut().filter(|slot| slot.approval_id == approval_id)
                {
                    handoff.verified = Some(VerifiedStartup {
                        operation_id: reply.operation_id.clone(),
                        confirmed_at: Instant::now(),
                        components: components.clone(),
                    });
                }
            }
        }
        Ok(reply)
    }
    pub fn operation_status(
        &self,
        input: OpsStatusInput,
    ) -> Result<OpsOperationReply, OpsBridgeError> {
        let guard = self.enter(OpsAction::OperationStatus)?;
        let binding = self.0.trust.binding()?;
        self.require_reference(&input.operation_id, &binding.fingerprint)?;
        self.operation(
            &binding,
            OpsAction::OperationStatus,
            input.operation_id.clone(),
            json!({"operation_id":input.operation_id, "observe":false}),
            guard,
            |_| {},
        )
    }
    pub fn cancel(&self, input: OpsCancelInput) -> Result<OpsOperationReply, OpsBridgeError> {
        if !(1..=64).contains(&input.attempt) {
            return Err(OpsBridgeError::InvalidInput);
        }
        let guard = self.enter(OpsAction::Cancel)?;
        let binding = self.0.trust.binding()?;
        self.require_reference(&input.operation_id, &binding.fingerprint)?;
        self.operation(
            &binding,
            OpsAction::Cancel,
            input.operation_id.clone(),
            json!({"operation_id":input.operation_id,"attempt":input.attempt}),
            guard,
            |_| {},
        )
    }
    fn operation(
        &self,
        binding: &trust::Binding,
        action: OpsAction,
        id: String,
        fields: Value,
        guard: CallGuard,
        emit: impl Fn(OpsProgress) + Send + 'static,
    ) -> Result<OpsOperationReply, OpsBridgeError> {
        let observation = self
            .1
            .as_ref()
            .map(|state| Arc::new(OpsCallObservation::new(state.clone())));
        let progress_observation = observation.clone();
        let reply = match self
            .invoke(
                binding,
                action,
                request(action, fields),
                guard,
                move |progress| {
                    if let Some(observation) = &progress_observation {
                        observation.progress(&progress);
                    }
                    emit(progress);
                },
            )
            .and_then(|(v, c)| wire::operation(&v, &id, c))
        {
            Ok(reply) => reply,
            Err(error) => OpsOperationReply {
                operation_id: id,
                outcome: OpsOutcome::Unknown,
                attempt: None,
                exit_code: None,
                error: None,
                bridge_error: Some(error),
                status: None,
            },
        };
        if let Some(observation) = observation {
            observation.finish(action, &reply);
        }
        Ok(reply)
    }
    fn invoke(
        &self,
        binding: &trust::Binding,
        action: OpsAction,
        body: Value,
        guard: CallGuard,
        emit: impl Fn(OpsProgress) + Send + 'static,
    ) -> Result<(Value, i32), OpsBridgeError> {
        let launch = self.0.trust.launch(binding)?;
        let deadline = if matches!(action, OpsAction::Apply | OpsAction::Resume) {
            Duration::from_secs(1800)
        } else if action == OpsAction::Preflight {
            Duration::from_secs(180)
        } else if action == OpsAction::ModelCheck {
            Duration::from_secs(90)
        } else {
            Duration::from_secs(30)
        };
        #[cfg(test)]
        let deadline = self.0.deadline.unwrap_or(deadline);
        process::run(launch, body, deadline, guard, emit)
    }

    pub fn model_status(&self, store: Option<&LocalModelStore>) -> OpsLocalModelStatusReply {
        let mut reply = match self
            .read(OpsAction::ModelStatus)
            .and_then(|(v, code)| wire::model_status(&v, code))
        {
            Ok(reply) => reply,
            Err(error) => OpsLocalModelStatusReply {
                outcome: OpsOutcome::Unknown,
                generation: None,
                embedding: None,
                revision: None,
                staging: None,
                error: None,
                bridge_error: Some(error),
                exit_code: None,
            },
        };
        if let Some(store) = store {
            if let Some(generation) = reply.generation.as_mut()
                && let Ok(state) = store.credential_state(
                    LocalModelCapability::Generation,
                    generation.endpoint.as_deref(),
                    generation.has_env_credential,
                )
            {
                generation.credential_state = state;
            }
            if let Some(embedding) = reply.embedding.as_mut()
                && let Ok(state) = store.credential_state(
                    LocalModelCapability::Embedding,
                    embedding.endpoint.as_deref(),
                    embedding.has_env_credential,
                )
            {
                embedding.credential_state = state;
            }
        }
        reply
    }

    pub fn check_local_model(
        &self,
        store: Option<&LocalModelStore>,
        input: OpsLocalModelCheckInput,
    ) -> OpsLocalModelCheckReply {
        let Ok(endpoint) = normalize_model_endpoint(&input.endpoint) else {
            return rejected_model_check(OpsErrorCode::EndpointInvalid, None);
        };
        if input.capability == LocalModelCapability::Embedding
            && input.protocol == ModelProtocol::Anthropic
        {
            return rejected_model_check(OpsErrorCode::CapabilityUnsupported, None);
        }
        let prepared = if let Some(store) = store {
            store.resolve_for_check(
                input.capability,
                &endpoint,
                input.api_key,
                input.use_stored_credential,
            )
        } else if let Some(secret) = input.api_key {
            Ok(PreparedModelCredential::Secret(secret))
        } else if input.use_stored_credential {
            Ok(PreparedModelCredential::UseOpsEnv)
        } else {
            Err(crate::error::SafeError::CredentialMissing)
        };
        let prepared = match prepared {
            Ok(value) => value,
            Err(err) => return map_credential_error_to_check_reply(err),
        };
        self.run_model_check(
            input.capability,
            input.protocol,
            &endpoint,
            input.model.as_deref(),
            input.dimension,
            &prepared,
        )
    }

    fn run_model_check(
        &self,
        capability: LocalModelCapability,
        protocol: ModelProtocol,
        endpoint: &str,
        model: Option<&str>,
        dimension: Option<u32>,
        credential: &PreparedModelCredential,
    ) -> OpsLocalModelCheckReply {
        let guard = match self.enter(OpsAction::ModelCheck) {
            Ok(guard) => guard,
            Err(err) => return failed_model_check_bridge(err),
        };
        let binding = match self.0.trust.binding() {
            Ok(binding) => binding,
            Err(err) => return failed_model_check_bridge(err),
        };
        let mut fields = json!({
            "capability": match capability {
                LocalModelCapability::Generation => "generation",
                LocalModelCapability::Embedding => "embedding",
            },
            "protocol": protocol.wire_name(),
            "endpoint": endpoint,
        });
        if let Some(model_name) = model {
            let trimmed = model_name.trim();
            if trimmed.is_empty()
                || trimmed.len() > 256
                || trimmed.chars().any(|c| c.is_whitespace() || c.is_control())
            {
                return failed_model_check_bridge(OpsBridgeError::InvalidInput);
            }
            fields["model"] = trimmed.into();
        }
        if let Some(dim) = dimension {
            fields["dimension"] = dim.into();
        }
        match credential {
            PreparedModelCredential::Secret(secret) => {
                fields["secrets"] = json!({"api_key": secret.expose()});
            }
            PreparedModelCredential::UseOpsEnv => {
                fields["use_env_credential"] = true.into();
            }
        }
        match self
            .invoke(
                &binding,
                OpsAction::ModelCheck,
                request(OpsAction::ModelCheck, fields),
                guard,
                |_| {},
            )
            .and_then(|(v, code)| wire::model_check(&v, code))
        {
            Ok(reply) => reply,
            Err(err) => failed_model_check_bridge(err),
        }
    }

    pub fn save_local_model_config(
        &self,
        store: &LocalModelStore,
        input: OpsLocalModelSaveInput,
        emit: impl Fn(OpsProgress) + Send + 'static,
    ) -> OpsLocalModelSaveReply {
        let Ok(endpoint) = normalize_model_endpoint(&input.endpoint) else {
            return OpsLocalModelSaveReply {
                outcome: OpsOutcome::Rejected,
                model_status: None,
                operation: None,
                error: Some(OpsErrorCode::EndpointInvalid),
                bridge_error: None,
                exit_code: None,
            };
        };
        if input.capability == LocalModelCapability::Embedding
            && input.protocol == ModelProtocol::Anthropic
        {
            return OpsLocalModelSaveReply {
                outcome: OpsOutcome::Rejected,
                model_status: None,
                operation: None,
                error: Some(OpsErrorCode::CapabilityUnsupported),
                bridge_error: None,
                exit_code: None,
            };
        }
        let model_name = input.model.trim().to_owned();
        if model_name.is_empty()
            || model_name.len() > 256
            || model_name
                .chars()
                .any(|c| c.is_whitespace() || c.is_control())
        {
            return OpsLocalModelSaveReply {
                outcome: OpsOutcome::Rejected,
                model_status: None,
                operation: None,
                error: None,
                bridge_error: Some(OpsBridgeError::InvalidInput),
                exit_code: None,
            };
        }

        let (prepared, staged) = match store.prepare_write(
            input.capability,
            &endpoint,
            input.api_key,
            input.use_stored_credential,
            input.storage,
        ) {
            Ok(pair) => pair,
            Err(err) => {
                let code = match err {
                    crate::error::SafeError::CredentialMissing => {
                        Some(OpsErrorCode::CredentialMissing)
                    }
                    _ => None,
                };
                let bridge = if code.is_some() {
                    None
                } else {
                    Some(match err {
                        crate::error::SafeError::InvalidCredential => OpsBridgeError::InvalidInput,
                        crate::error::SafeError::CredentialUnavailable => OpsBridgeError::Storage,
                        _ => OpsBridgeError::Storage,
                    })
                };
                return OpsLocalModelSaveReply {
                    outcome: if code.is_some() {
                        OpsOutcome::Rejected
                    } else {
                        OpsOutcome::Unknown
                    },
                    model_status: Some(self.model_status(Some(store))),
                    operation: None,
                    error: code,
                    bridge_error: bridge,
                    exit_code: None,
                };
            }
        };

        let check = self.run_model_check(
            input.capability,
            input.protocol,
            &endpoint,
            Some(&model_name),
            input.dimension,
            &prepared,
        );
        if check.outcome != OpsOutcome::Succeeded || !check.model_validated {
            store.rollback(staged);
            let (outcome, error) = if check.outcome == OpsOutcome::Succeeded {
                (
                    OpsOutcome::Rejected,
                    check.error.or(Some(OpsErrorCode::ModelUnsupported)),
                )
            } else {
                (check.outcome, check.error)
            };
            return OpsLocalModelSaveReply {
                outcome,
                model_status: Some(self.model_status(Some(store))),
                operation: None,
                error,
                bridge_error: check.bridge_error,
                exit_code: check.exit_code,
            };
        }

        let mut options = OpsOptions {
            restart: Some(input.restart),
            ..OpsOptions::default()
        };
        let use_env = matches!(&prepared, PreparedModelCredential::UseOpsEnv);
        match input.capability {
            LocalModelCapability::Generation => {
                options.generation_model = Some(model_name);
                options.generation_base_url = Some(endpoint);
                options.generation_protocol = Some(input.protocol);
                if use_env {
                    options.generation_use_env_credential = Some(true);
                }
            }
            LocalModelCapability::Embedding => {
                let Some(dimension) = input.dimension.or(check.detected_dimension) else {
                    store.rollback(staged);
                    return OpsLocalModelSaveReply {
                        outcome: OpsOutcome::Rejected,
                        model_status: Some(self.model_status(Some(store))),
                        operation: None,
                        error: Some(OpsErrorCode::EmbeddingDimensionMismatch),
                        bridge_error: None,
                        exit_code: None,
                    };
                };
                options.embedding_model = Some(model_name);
                options.embedding_base_url = Some(endpoint);
                options.embedding_protocol = Some(input.protocol);
                options.embedding_dimension = Some(dimension);
                options.embedding_send_dimensions = check.send_dimensions;
                if use_env {
                    options.embedding_use_env_credential = Some(true);
                }
            }
        }

        let preflight = match self.preflight(OpsPreflightInput {
            operation: OpsOperation::ConfigApply,
            options,
            resume: None,
            setup: None,
            previous_operation_id: None,
        }) {
            Ok(reply) => reply,
            Err(err) => {
                store.rollback(staged);
                return OpsLocalModelSaveReply {
                    outcome: OpsOutcome::Unknown,
                    model_status: Some(self.model_status(Some(store))),
                    operation: None,
                    error: None,
                    bridge_error: Some(err),
                    exit_code: None,
                };
            }
        };
        let Some(approval) = preflight.approval else {
            store.rollback(staged);
            return OpsLocalModelSaveReply {
                outcome: preflight.outcome,
                model_status: Some(self.model_status(Some(store))),
                operation: None,
                error: preflight.error,
                bridge_error: preflight.bridge_error,
                exit_code: preflight.exit_code,
            };
        };

        let secrets_value = match &prepared {
            PreparedModelCredential::Secret(secret) => match input.capability {
                LocalModelCapability::Generation => {
                    Some(json!({"generation_api_key": secret.expose()}))
                }
                LocalModelCapability::Embedding => {
                    Some(json!({"embedding_api_key": secret.expose()}))
                }
            },
            PreparedModelCredential::UseOpsEnv => None,
        };
        let op_reply = match self.approved(
            OpsApprovalInput {
                approval_id: approval.approval_id,
                plan_id: approval.plan_id,
            },
            false,
            secrets_value,
            emit,
        ) {
            Ok(reply) => reply,
            Err(err) => {
                store.rollback(staged);
                return OpsLocalModelSaveReply {
                    outcome: OpsOutcome::Unknown,
                    model_status: Some(self.model_status(Some(store))),
                    operation: None,
                    error: None,
                    bridge_error: Some(err),
                    exit_code: None,
                };
            }
        };

        if op_reply.outcome != OpsOutcome::Succeeded {
            store.rollback(staged);
            let error = op_reply.error.or_else(|| {
                op_reply
                    .status
                    .as_ref()
                    .and_then(|s| s.result.as_ref().and_then(|r| r.error))
            });
            return OpsLocalModelSaveReply {
                outcome: op_reply.outcome,
                model_status: Some(self.model_status(Some(store))),
                error,
                bridge_error: op_reply.bridge_error,
                exit_code: op_reply.exit_code,
                operation: Some(op_reply),
            };
        }

        if let Err(_commit_err) = store.commit(staged) {
            return OpsLocalModelSaveReply {
                outcome: OpsOutcome::PartialFailure,
                model_status: Some(self.model_status(Some(store))),
                operation: Some(op_reply),
                error: None,
                bridge_error: Some(OpsBridgeError::Storage),
                exit_code: None,
            };
        }

        OpsLocalModelSaveReply {
            outcome: OpsOutcome::Succeeded,
            model_status: Some(self.model_status(Some(store))),
            operation: Some(op_reply),
            error: None,
            bridge_error: None,
            exit_code: None,
        }
    }

    pub fn check_agent_model_config(
        &self,
        store: &LocalModelStore,
        input: OpsAgentModelCheckInput,
        emit: impl Fn(OpsProgress) + Send + 'static,
    ) -> OpsAgentModelCheckReply {
        let status = self.model_status(Some(store));
        if status.outcome != OpsOutcome::Succeeded {
            return OpsAgentModelCheckReply {
                status: OpsAgentModelCheckStatus::Rejected,
                error: status.error,
                bridge_error: status.bridge_error,
                model_status: Some(status),
                staged: None,
            };
        }
        if let Some(staging_err) = status.staging.as_ref().and_then(|s| s.error) {
            return OpsAgentModelCheckReply {
                status: OpsAgentModelCheckStatus::Rejected,
                model_status: Some(status),
                staged: None,
                error: Some(staging_err),
                bridge_error: None,
            };
        }

        let current_cap = match input.capability {
            LocalModelCapability::Generation => status.generation.clone(),
            LocalModelCapability::Embedding => status.embedding.clone(),
        };
        let staged_cap = status
            .staging
            .as_ref()
            .and_then(|s| match input.capability {
                LocalModelCapability::Generation => s.generation.clone(),
                LocalModelCapability::Embedding => s.embedding.clone(),
            });
        let target_revision = current_cap
            .as_ref()
            .and_then(|cap| cap.revision.as_deref())
            .or(status.revision.as_deref());
        let revision_changed = input
            .baseline_revision
            .as_deref()
            .is_none_or(|base| target_revision != Some(base));
        let cap_matches_staged = |staged: &OpsStagedModelSummary| {
            current_cap.as_ref().is_some_and(|cap| {
                cap.configured
                    && cap.endpoint.as_deref() == Some(staged.endpoint.as_str())
                    && cap.model.as_deref() == Some(staged.model.as_str())
                    && cap.protocol == Some(staged.protocol)
                    && (input.capability != LocalModelCapability::Embedding
                        || cap.dimension == staged.dimension)
            })
        };

        if let Some(staged) = staged_cap
            && !cap_matches_staged(&staged)
        {
            let vault_has = store
                .has_vault_or_session_credential(input.capability, &staged.endpoint)
                .unwrap_or(false);
            let env_matches = current_cap.as_ref().is_some_and(|cap| {
                cap.has_env_credential && cap.endpoint.as_deref() == Some(staged.endpoint.as_str())
            });
            if !vault_has && !env_matches {
                return OpsAgentModelCheckReply {
                    status: OpsAgentModelCheckStatus::StagedNeedsCredential,
                    model_status: Some(status),
                    staged: Some(staged),
                    error: None,
                    bridge_error: None,
                };
            }
            let saved = self.save_local_model_config(
                store,
                OpsLocalModelSaveInput {
                    capability: input.capability,
                    protocol: staged.protocol,
                    endpoint: staged.endpoint.clone(),
                    model: staged.model.clone(),
                    dimension: staged.dimension,
                    api_key: None,
                    use_stored_credential: true,
                    storage: StorageChoice::Persistent,
                    restart: true,
                },
                emit,
            );
            if saved.outcome == OpsOutcome::Succeeded {
                return OpsAgentModelCheckReply {
                    status: OpsAgentModelCheckStatus::Applied,
                    model_status: saved.model_status,
                    staged: None,
                    error: None,
                    bridge_error: None,
                };
            }
            return OpsAgentModelCheckReply {
                status: OpsAgentModelCheckStatus::Rejected,
                model_status: saved.model_status,
                staged: Some(staged),
                error: saved.error,
                bridge_error: saved.bridge_error,
            };
        }

        if revision_changed
            && let Some(ref cap) = current_cap
            && cap.configured
            && let (Some(endpoint), Some(model)) = (cap.endpoint.as_deref(), cap.model.as_deref())
        {
            let protocol = cap.protocol.unwrap_or(ModelProtocol::OpenaiChat);
            let check = self.check_local_model(
                Some(store),
                OpsLocalModelCheckInput {
                    capability: input.capability,
                    protocol,
                    endpoint: endpoint.to_owned(),
                    model: Some(model.to_owned()),
                    dimension: cap.dimension,
                    api_key: None,
                    use_stored_credential: true,
                },
            );
            if check.outcome == OpsOutcome::Succeeded && check.model_validated {
                return OpsAgentModelCheckReply {
                    status: OpsAgentModelCheckStatus::Applied,
                    model_status: Some(self.model_status(Some(store))),
                    staged: None,
                    error: None,
                    bridge_error: None,
                };
            }
            return OpsAgentModelCheckReply {
                status: OpsAgentModelCheckStatus::Rejected,
                model_status: Some(status),
                staged: None,
                error: check.error,
                bridge_error: check.bridge_error,
            };
        }

        OpsAgentModelCheckReply {
            status: OpsAgentModelCheckStatus::Unchanged,
            model_status: Some(status),
            staged: None,
            error: None,
            bridge_error: None,
        }
    }
}

fn rejected_model_check(
    error: OpsErrorCode,
    bridge_error: Option<OpsBridgeError>,
) -> OpsLocalModelCheckReply {
    OpsLocalModelCheckReply {
        outcome: OpsOutcome::Rejected,
        available_models: vec![],
        models_listing_supported: false,
        model_validated: false,
        detected_dimension: None,
        send_dimensions: None,
        error: Some(error),
        bridge_error,
        exit_code: None,
    }
}

fn failed_model_check_bridge(error: OpsBridgeError) -> OpsLocalModelCheckReply {
    OpsLocalModelCheckReply {
        outcome: OpsOutcome::Unknown,
        available_models: vec![],
        models_listing_supported: false,
        model_validated: false,
        detected_dimension: None,
        send_dimensions: None,
        error: None,
        bridge_error: Some(error),
        exit_code: None,
    }
}

fn map_credential_error_to_check_reply(error: crate::error::SafeError) -> OpsLocalModelCheckReply {
    match error {
        crate::error::SafeError::InvalidEndpoint => {
            rejected_model_check(OpsErrorCode::EndpointInvalid, None)
        }
        crate::error::SafeError::CredentialMissing => {
            rejected_model_check(OpsErrorCode::CredentialMissing, None)
        }
        crate::error::SafeError::InvalidCredential => {
            failed_model_check_bridge(OpsBridgeError::InvalidInput)
        }
        crate::error::SafeError::CredentialUnavailable | crate::error::SafeError::Storage => {
            failed_model_check_bridge(OpsBridgeError::Storage)
        }
        _ => failed_model_check_bridge(OpsBridgeError::InvalidInput),
    }
}
fn request(action: OpsAction, mut fields: Value) -> Value {
    fields["protocol_version"] = 1.into();
    fields["request_id"] = Uuid::new_v4().to_string().into();
    fields["action"] = action.wire_name().into();
    fields
}
#[cfg(all(test, any(target_os = "macos", target_os = "linux")))]
mod tests;
