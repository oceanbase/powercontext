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

use crate::session_observations::{OpsCallObservation, SessionObservations};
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
        self.approved(input, false, emit)
    }
    pub fn resume(
        &self,
        input: OpsApprovalInput,
        emit: impl Fn(OpsProgress) + Send + 'static,
    ) -> Result<OpsOperationReply, OpsBridgeError> {
        self.approved(input, true, emit)
    }
    fn approved(
        &self,
        input: OpsApprovalInput,
        resume: bool,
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
        } else {
            Duration::from_secs(30)
        };
        #[cfg(test)]
        let deadline = self.0.deadline.unwrap_or(deadline);
        process::run(launch, body, deadline, guard, emit)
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
