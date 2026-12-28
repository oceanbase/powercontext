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

//! Strict Ops parsing and allowlisted renderer projections.
use super::{
    trust::{is_digest, sha256},
    *,
};
use serde::{
    Deserialize,
    de::{self, DeserializeOwned, MapAccess, SeqAccess, Visitor},
};
use serde_json::{Map, Value};
type Result<T> = std::result::Result<T, OpsBridgeError>;
const INVALID: OpsBridgeError = OpsBridgeError::InvalidResponse;

pub(super) fn identifier(s: &str) -> Result<()> {
    if s.is_empty()
        || s.len() > 96
        || !s.as_bytes()[0].is_ascii_alphanumeric()
        || !s
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-')
    {
        Err(INVALID)
    } else {
        Ok(())
    }
}
fn object<'a>(
    v: &'a Value,
    required: &[&str],
    optional: &[&str],
) -> Result<&'a Map<String, Value>> {
    let o = v.as_object().ok_or(INVALID)?;
    if required.iter().any(|k| !o.contains_key(*k))
        || o.keys()
            .any(|k| !required.contains(&k.as_str()) && !optional.contains(&k.as_str()))
    {
        return Err(INVALID);
    }
    Ok(o)
}
fn parse<T: DeserializeOwned>(v: &Value) -> Result<T> {
    serde_json::from_value(v.clone()).map_err(|_| INVALID)
}
fn optional<T>(v: &Value, f: impl FnOnce(&Value) -> Result<T>) -> Result<Option<T>> {
    if v.is_null() {
        Ok(None)
    } else {
        f(v).map(Some)
    }
}
fn text(v: &Value, max: usize) -> Result<String> {
    let s = v.as_str().ok_or(INVALID)?;
    if s.is_empty() || s.len() > max || s.chars().any(char::is_control) {
        Err(INVALID)
    } else {
        Ok(s.into())
    }
}
fn id(v: &Value) -> Result<String> {
    let s = text(v, 96)?;
    identifier(&s)?;
    Ok(s)
}
fn hash(v: &Value) -> Result<String> {
    let s = text(v, 64)?;
    if !is_digest(&s) {
        return Err(INVALID);
    }
    Ok(s)
}
fn boolean(v: &Value) -> Result<bool> {
    v.as_bool().ok_or(INVALID)
}
fn attempt(v: &Value) -> Result<u32> {
    let n = v.as_u64().filter(|v| (1..=64).contains(v)).ok_or(INVALID)?;
    Ok(n as u32)
}
fn agent_endpoint(v: &Value, allow_http: bool) -> Result<String> {
    let raw = text(v, 2048)?;
    // Use the profile parser's authority and path protections. An explicit
    // insecure remote HTTP opt-in is display-only and never creates a client.
    let base = match crate::transport::Endpoint::parse(&raw) {
        Ok(endpoint) => endpoint.as_str().to_owned(),
        Err(crate::error::SafeError::InsecureTransport) if allow_http => {
            url::Url::parse(&raw).map_err(|_| INVALID)?.to_string()
        }
        _ => return Err(INVALID),
    };
    Ok(base.trim_end_matches('/').to_owned())
}

pub(super) fn agent_version(v: &Value) -> Result<String> {
    let value = text(v, 64)?;
    if !value
        .bytes()
        .all(|b| b.is_ascii_alphanumeric() || b".-_+".contains(&b))
    {
        return Err(INVALID);
    }
    Ok(value)
}

fn agent_host(v: &Value) -> Result<AgentHostStatus> {
    object(
        v,
        &[
            "host_id",
            "instance_ref",
            "display_name",
            "declared_availability",
            "install_state",
            "integration_status",
            "plugin_enabled",
            "configured_endpoint",
            "allow_insecure_http",
            "credential_status",
            "binding_scope_kind",
            "configured_scope_id",
            "capture_prompts",
            "host_version",
            "plugin_version",
            "bundled_plugin_version",
            "update_available",
            "host_guidance_code",
            "diagnostic_code",
            "supported_actions",
        ],
        &[],
    )?;
    let host_id = parse(&v["host_id"])?;
    let name = match host_id {
        AgentHostId::Codex => "Codex",
        AgentHostId::Minimax => "MiniMax Code",
    };
    let instance_ref = optional(&v["instance_ref"], hash)?;
    let supported_actions: Vec<AgentAction> = parse(&v["supported_actions"])?;
    let integration_status = parse(&v["integration_status"])?;
    let plugin_enabled = optional(&v["plugin_enabled"], boolean)?;
    let allow_insecure_http = boolean(&v["allow_insecure_http"])?;
    let configured_endpoint = optional(&v["configured_endpoint"], |v| {
        agent_endpoint(v, allow_insecure_http)
    })?;
    if v["display_name"] != name
        || !matches!(
            v["declared_availability"].as_str(),
            Some("master_only" | "experimental")
        )
        || !v["configured_scope_id"].is_null()
        || supported_actions.len() > 1
        || (!supported_actions.is_empty() && instance_ref.is_none())
        || (integration_status == AgentIntegrationStatus::Configured
            && configured_endpoint.is_none())
    {
        return Err(INVALID);
    }
    Ok(AgentHostStatus {
        host_id,
        instance_ref,
        integration_status,
        plugin_enabled,
        allow_insecure_http,
        supported_actions,
        install_state: parse(&v["install_state"])?,
        credential_status: parse(&v["credential_status"])?,
        binding_scope_kind: parse(&v["binding_scope_kind"])?,
        capture_prompts: optional(&v["capture_prompts"], boolean)?,
        host_version: optional(&v["host_version"], agent_version)?,
        plugin_version: optional(&v["plugin_version"], agent_version)?,
        bundled_plugin_version: optional(&v["bundled_plugin_version"], agent_version)?,
        update_available: boolean(&v["update_available"])?,
        host_guidance_code: optional(&v["host_guidance_code"], parse)?,
        diagnostic_code: optional(&v["diagnostic_code"], parse)?,
        service_relation: if configured_endpoint.is_some() {
            AgentServiceRelation::OtherService
        } else {
            AgentServiceRelation::None
        },
        configured_endpoint,
        // Bind the exact Ops service base, before URL parsing normalizes it for display.
        // A missing endpoint hashes as empty bytes. Empty strings fail agent_endpoint.
        endpoint_digest: sha256(
            v["configured_endpoint"]
                .as_str()
                .unwrap_or_default()
                .as_bytes(),
        ),
        matched_profile_ids: vec![],
        endpoint_match_kind: None,
    })
}

pub(super) fn agent_discovery(v: &Value, code: i32) -> Result<AgentDiscoveryReply> {
    if code == 1 && v["outcome"] == "rejected" {
        object(v, ENVELOPE, &["error"])?;
        object(&v["error"], &["code"], &[])?;
        return Err(match v["error"]["code"].as_str() {
            Some("unsupported_action" | "unsupported_protocol") => OpsBridgeError::Unavailable,
            Some(
                "invalid_request"
                | "request_too_large"
                | "invalid_input_or_binding"
                | "invalid_target_binding"
                | "instance_changed",
            ) => OpsBridgeError::ProcessFailure,
            _ => INVALID,
        });
    }
    object(
        v,
        ENVELOPE,
        &["schema_version", "hosts", "other_configurations"],
    )?;
    let records = v["hosts"].as_array().ok_or(INVALID)?;
    let notices = v["other_configurations"].as_array().ok_or(INVALID)?;
    if code != 0
        || v["outcome"] != "succeeded"
        || v["schema_version"] != 1
        || records.len() > 2
        || notices.len() > 8
    {
        return Err(INVALID);
    }
    let hosts = records.iter().map(agent_host).collect::<Result<Vec<_>>>()?;
    if hosts.len() == 2 && hosts[0].host_id == hosts[1].host_id {
        return Err(INVALID);
    }
    let mut other_configurations = Vec::new();
    for notice in notices {
        object(notice, &["host_id", "source", "location_hint"], &[])?;
        // This helper revision only emits source notices. Never forward raw paths.
        if !notice["location_hint"].is_null() {
            return Err(INVALID);
        }
        other_configurations.push(AgentConfigurationNotice {
            host_id: parse(&notice["host_id"])?,
            source: parse(&notice["source"])?,
        });
    }
    Ok(AgentDiscoveryReply {
        hosts,
        other_configurations,
    })
}

fn endpoint(v: &Value) -> Result<String> {
    let s = text(v, 2048)?;
    let u = url::Url::parse(&s).map_err(|_| INVALID)?;
    if u.scheme() != "http"
        || !u.username().is_empty()
        || u.password().is_some()
        || u.query().is_some()
        || u.fragment().is_some()
        || !matches!(u.host_str(), Some("127.0.0.1" | "localhost" | "[::1]"))
    {
        return Err(INVALID);
    }
    Ok(s)
}
pub(super) fn error(v: &Value) -> Result<OpsErrorCode> {
    object(v, &["code"], &[])?;
    parse(&v["code"])
}
fn recovery(v: &Value) -> Result<Vec<OpsRecoveryAction>> {
    if v.is_null() {
        return Ok(vec![]);
    }
    let list = v.as_array().filter(|a| a.len() <= 3).ok_or(INVALID)?;
    list.iter().map(parse).collect()
}
fn database(v: &Value) -> Result<OpsDatabaseClassification> {
    object(
        v,
        &[
            "classification",
            "allowed_to_start",
            "fingerprint",
            "reason",
        ],
        &[],
    )?;
    boolean(&v["allowed_to_start"])?;
    hash(&v["fingerprint"])?;
    identifier(v["reason"].as_str().ok_or(INVALID)?)?;
    parse(&v["classification"])
}
fn components(v: &Value) -> Result<OpsComponents> {
    object(
        v,
        &[
            "support",
            "registration",
            "definition",
            "manager_ownership",
            "manager",
            "liveness",
            "readiness",
            "endpoint",
            "maintenance",
            "resources",
            "configuration",
        ],
        &[
            "installation_id",
            "resource_id",
            "resource_digest",
            "database",
            "connection_compatibility",
            "installation_stage",
            "installation_observation",
        ],
    )?;
    Ok(OpsComponents {
        support: Some(parse(&v["support"])?),
        registration: Some(parse(&v["registration"])?),
        definition: Some(parse(&v["definition"])?),
        manager_ownership: Some(parse(&v["manager_ownership"])?),
        manager: Some(parse(&v["manager"])?),
        liveness: Some(parse(&v["liveness"])?),
        readiness: Some(parse(&v["readiness"])?),
        endpoint: optional(&v["endpoint"], endpoint)?,
        maintenance: optional(&v["maintenance"], parse)?,
        resources: Some(parse(&v["resources"])?),
        configuration: Some(parse(&v["configuration"])?),
        installation_id: optional(&v["installation_id"], id)?,
        resource_id: optional(&v["resource_id"], id)?,
        resource_digest: optional(&v["resource_digest"], hash)?,
        database: optional(&v["database"], database)?,
        connection_compatibility: optional(&v["connection_compatibility"], parse)?,
        installation_stage: optional(&v["installation_stage"], parse)?,
        installation_observation: optional(&v["installation_observation"], parse)?,
    })
}
const ENVELOPE: &[&str] = &["protocol_version", "request_id", "type", "outcome"];
fn rejected(v: &Value) -> Result<()> {
    object(v, ENVELOPE, &["error", "recovery_actions"])?;
    if v["outcome"] != "rejected" {
        return Err(INVALID);
    }
    error(&v["error"])?;
    recovery(&v["recovery_actions"])?;
    Ok(())
}
pub(super) fn inspection(v: &Value, code: i32) -> Result<OpsInspectionReply> {
    let (outcome, components, error) = if v["outcome"] == "rejected" {
        rejected(v)?;
        (OpsOutcome::Rejected, None, Some(error(&v["error"])?))
    } else {
        object(v, ENVELOPE, &["components"])?;
        if v["outcome"] != "succeeded" {
            return Err(INVALID);
        }
        (
            OpsOutcome::Succeeded,
            Some(components(&v["components"])?),
            None,
        )
    };
    Ok(OpsInspectionReply {
        outcome,
        components,
        error,
        bridge_error: None,
        exit_code: Some(code),
    })
}
pub(super) fn validation(v: &Value, code: i32) -> Result<OpsValidationReply> {
    let (outcome, configuration, error) = if v["outcome"] == "rejected" {
        rejected(v)?;
        (
            OpsOutcome::Rejected,
            OpsConfigurationState::Unknown,
            Some(error(&v["error"])?),
        )
    } else {
        object(v, ENVELOPE, &["components"])?;
        object(&v["components"], &["configuration"], &[])?;
        if v["outcome"] != "succeeded" || v["components"]["configuration"] != "valid" {
            return Err(INVALID);
        }
        (OpsOutcome::Succeeded, OpsConfigurationState::Valid, None)
    };
    Ok(OpsValidationReply {
        outcome,
        configuration,
        error,
        bridge_error: None,
        exit_code: Some(code),
    })
}
pub(super) fn plan(
    v: &Value,
    operation: OpsOperation,
    options: &OpsOptions,
) -> Result<OpsPlanApproval> {
    let install = matches!(operation, OpsOperation::Install | OpsOperation::Repair);
    object(
        v,
        &[
            "protocol_version",
            "target_id",
            "binding_id",
            "operation",
            "options",
            "before",
            "effects",
            "target_summary",
            "plan_id",
        ],
        if install { &["installation"] } else { &[] },
    )?;
    if v["protocol_version"] != 1
        || v["operation"] != operation.wire_name()
        || v["options"] != options.wire_value()
    {
        return Err(INVALID);
    }
    let plan_id = hash(&v["plan_id"])?;
    hash(&v["binding_id"])?;
    hash(&v["before"])?;
    let mut unsigned = v.clone();
    unsigned.as_object_mut().ok_or(INVALID)?.remove("plan_id");
    if sha256(&serde_json::to_vec(&unsigned).map_err(|_| INVALID)?) != plan_id {
        return Err(INVALID);
    }
    object(&v["effects"], &["may_start", "preserves_data"], &[])?;
    if !boolean(&v["effects"]["preserves_data"])? {
        return Err(INVALID);
    }
    let t = &v["target_summary"];
    object(
        t,
        &[
            "python_executable",
            "package_version",
            "env_file",
            "endpoint",
            "data_dir",
            "start_on_login",
        ],
        &[],
    )?;
    let target = OpsTargetSummary {
        target_id: id(&v["target_id"])?,
        python_executable: text(&t["python_executable"], 4096)?,
        package_version: text(&t["package_version"], 128)?,
        env_file: text(&t["env_file"], 4096)?,
        endpoint: optional(&t["endpoint"], endpoint)?,
        data_dir: optional(&t["data_dir"], |v| text(v, 4096))?,
        start_on_login: boolean(&t["start_on_login"])?,
    };
    let installation = if install {
        let i = &v["installation"];
        object(
            i,
            &[
                "catalog_sha256",
                "resource",
                "layout",
                "installation_id",
                "classification",
                "resources",
                "resource_identity",
                "configuration",
                "database",
                "service_before",
                "space_required",
                "verify_running",
                "preserve_stopped",
                "repair_owner",
                "registration_present",
            ],
            &["registration_removal"],
        )?;
        hash(&i["catalog_sha256"])?;
        hash(&i["service_before"])?;
        for field in ["installation_id", "repair_owner", "registration_removal"] {
            optional(&i[field], id)?;
        }
        for field in ["resource", "layout", "configuration"] {
            if !i[field].is_object() {
                return Err(INVALID);
            }
        }
        if !i["resource_identity"].is_null() && !i["resource_identity"].is_object() {
            return Err(INVALID);
        }
        Some(OpsInstallationSummary {
            classification: parse(&i["classification"])?,
            resources: parse(&i["resources"])?,
            database: database(&i["database"])?,
            space_required: i["space_required"]
                .as_u64()
                .filter(|n| *n <= 64 * 1024 * 1024 * 1024)
                .ok_or(INVALID)?,
            verify_running: boolean(&i["verify_running"])?,
            preserve_stopped: boolean(&i["preserve_stopped"])?,
            registration_present: boolean(&i["registration_present"])?,
        })
    } else {
        None
    };
    Ok(OpsPlanApproval {
        approval_id: String::new(),
        plan_id,
        operation,
        options: options.clone(),
        target,
        effects: OpsPlanEffects {
            may_start: boolean(&v["effects"]["may_start"])?,
            preserves_data: true,
        },
        installation,
    })
}
fn stored(v: &Value) -> Result<OpsStoredResult> {
    object(
        v,
        &["outcome"],
        &["components", "error", "recovery_actions"],
    )?;
    let outcome = parse(&v["outcome"])?;
    if !matches!(
        outcome,
        OpsOutcome::Succeeded
            | OpsOutcome::Cancelled
            | OpsOutcome::Failed
            | OpsOutcome::PartialFailure
            | OpsOutcome::Uncertain
    ) {
        return Err(INVALID);
    }
    Ok(OpsStoredResult {
        outcome,
        components: optional(&v["components"], components)?,
        error: optional(&v["error"], error)?,
        recovery_actions: recovery(&v["recovery_actions"])?,
    })
}
pub(super) fn operation(v: &Value, id: &str, code: i32) -> Result<OpsOperationReply> {
    if v["outcome"] == "rejected" {
        rejected(v)?;
        return Ok(OpsOperationReply {
            operation_id: id.into(),
            outcome: OpsOutcome::Rejected,
            attempt: None,
            exit_code: Some(code),
            error: Some(error(&v["error"])?),
            bridge_error: None,
            status: None,
        });
    }
    if v["operation_id"] != id {
        return Err(INVALID);
    }
    let number = attempt(&v["attempt"])?;
    let outcome: OpsOutcome = parse(&v["outcome"])?;
    let status = if v.get("phase").is_some() {
        let status_fields = [
            ENVELOPE,
            &[
                "operation_id",
                "attempt",
                "phase",
                "executor",
                "execution_state",
                "cancel_requested",
                "result",
                "observation",
                "history",
                "recovery_actions",
            ],
        ]
        .concat();
        object(v, &status_fields, &[])?;
        object(&v["executor"], &["pid", "observation"], &[])?;
        let executor = OpsExecutor {
            pid: optional(&v["executor"]["pid"], |v| {
                v.as_u64()
                    .filter(|n| *n > 0 && *n <= u32::MAX as u64)
                    .ok_or(INVALID)
            })?,
            observation: parse(&v["executor"]["observation"])?,
        };
        let result = optional(&v["result"], stored)?;
        if result
            .as_ref()
            .map_or(outcome != OpsOutcome::Pending, |r| r.outcome != outcome)
        {
            return Err(INVALID);
        }
        let execution_state: OpsExecutionState = parse(&v["execution_state"])?;
        let expected_execution = if result.is_some() {
            OpsExecutionState::Finished
        } else if executor.observation == OpsExecutorObservation::Exited {
            OpsExecutionState::Interrupted
        } else {
            OpsExecutionState::Unknown
        };
        if execution_state != expected_execution {
            return Err(INVALID);
        }
        let observation = if v["observation"].is_null() {
            None
        } else if v["observation"].get("state").is_some() {
            object(&v["observation"], &["state", "error"], &[])?;
            Some(OpsObservation {
                state: Some(parse(&v["observation"]["state"])?),
                components: None,
                error: Some(error(&v["observation"]["error"])?),
            })
        } else {
            Some(OpsObservation {
                state: None,
                components: Some(components(&v["observation"])?),
                error: None,
            })
        };
        let history = v["history"]
            .as_array()
            .filter(|a| !a.is_empty() && a.len() <= 64 && number as usize <= a.len())
            .ok_or(INVALID)?
            .iter()
            .enumerate()
            .map(|(index, item)| {
                object(item, &["attempt", "outcome"], &[])?;
                if attempt(&item["attempt"])? as usize != index + 1 {
                    return Err(INVALID);
                }
                let historical = optional(&item["outcome"], parse)?;
                if historical.is_some_and(|o| {
                    !matches!(
                        o,
                        OpsOutcome::Succeeded
                            | OpsOutcome::Cancelled
                            | OpsOutcome::Failed
                            | OpsOutcome::PartialFailure
                            | OpsOutcome::Uncertain
                    )
                }) {
                    return Err(INVALID);
                }
                Ok(OpsAttemptSummary {
                    attempt: (index + 1) as u32,
                    outcome: historical,
                })
            })
            .collect::<Result<Vec<_>>>()?;
        if history[number as usize - 1].outcome != result.as_ref().map(|r| r.outcome) {
            return Err(INVALID);
        }
        Some(OpsOperationStatus {
            operation_id: id.into(),
            attempt: number,
            phase: parse(&v["phase"])?,
            executor,
            execution_state,
            outcome,
            cancel_requested: optional(&v["cancel_requested"], boolean)?,
            result,
            observation,
            history,
            recovery_actions: recovery(&v["recovery_actions"])?,
        })
    } else {
        object(
            v,
            ENVELOPE,
            &["operation_id", "attempt", "error", "recovery_actions"],
        )?;
        if !matches!(outcome, OpsOutcome::Failed | OpsOutcome::Uncertain)
            || error(&v["error"])? != OpsErrorCode::CheckpointFailed
        {
            return Err(INVALID);
        }
        recovery(&v["recovery_actions"])?;
        None
    };
    Ok(OpsOperationReply {
        operation_id: id.into(),
        outcome,
        attempt: Some(number),
        exit_code: Some(code),
        error: optional(&v["error"], error)?,
        bridge_error: None,
        status,
    })
}

pub(super) struct Stream {
    request: Value,
    expected_attempt: Option<u32>,
    accepted: Option<u32>,
    sequence: u32,
    result: Option<Value>,
    messages: usize,
}
impl Stream {
    pub fn new(request: &Value) -> Result<Self> {
        let expected_attempt = match request["action"].as_str() {
            // Native apply always allocates a fresh operation ID; it never replays apply.
            Some("apply") => Some(1),
            Some("resume") => Some(
                attempt(&request["expected_attempt"])?
                    .checked_add(1)
                    .filter(|n| *n <= 64)
                    .ok_or(INVALID)?,
            ),
            Some("cancel") => Some(attempt(&request["attempt"])?),
            _ => None,
        };
        Ok(Self {
            request: request.clone(),
            expected_attempt,
            accepted: None,
            sequence: 0,
            result: None,
            messages: 0,
        })
    }
    pub fn line(&mut self, bytes: &[u8]) -> Result<Option<OpsProgress>> {
        self.messages += 1;
        if self.messages > 128 || self.result.is_some() || bytes.is_empty() {
            return Err(INVALID);
        }
        let v: Unique = serde_json::from_slice(bytes).map_err(|_| INVALID)?;
        let v = v.0;
        if v["protocol_version"] != self.request["protocol_version"]
            || v["request_id"] != self.request["request_id"]
        {
            return Err(INVALID);
        }
        match v["type"].as_str() {
            Some("accepted" | "progress") => {
                if !matches!(self.request["action"].as_str(), Some("apply" | "resume"))
                    || v["operation_id"] != self.request["operation_id"]
                {
                    return Err(INVALID);
                }
                let accepted = v["type"] == "accepted";
                object(
                    &v,
                    &[
                        "protocol_version",
                        "request_id",
                        "type",
                        "operation_id",
                        "attempt",
                    ],
                    if accepted {
                        &[]
                    } else {
                        &["sequence", "phase"]
                    },
                )?;
                let number = attempt(&v["attempt"])?;
                if Some(number) != self.expected_attempt {
                    return Err(INVALID);
                }
                let (sequence, phase) = if accepted {
                    if self.accepted.replace(number).is_some() {
                        return Err(INVALID);
                    }
                    (None, None)
                } else {
                    if self.accepted != Some(number) {
                        return Err(INVALID);
                    }
                    let sequence = v["sequence"]
                        .as_u64()
                        .filter(|n| *n > u64::from(self.sequence) && *n <= 8)
                        .ok_or(INVALID)? as u32;
                    let phase: OpsServicePhase = parse(&v["phase"])?;
                    let expected = match phase {
                        OpsServicePhase::Service | OpsServicePhase::Preparing => 1,
                        OpsServicePhase::Prepared => 2,
                        OpsServicePhase::Publishing => 3,
                        OpsServicePhase::ResourcesPublished => 4,
                        OpsServicePhase::ConfigurationPrepared => 5,
                        OpsServicePhase::Configured => 6,
                        OpsServicePhase::Registering => 7,
                        OpsServicePhase::Complete => 8,
                        _ => return Err(INVALID),
                    };
                    if sequence != expected {
                        return Err(INVALID);
                    }
                    self.sequence = sequence;
                    (Some(sequence), Some(phase))
                };
                Ok(Some(OpsProgress {
                    approval_id: None,
                    request_id: id(&v["request_id"])?,
                    operation_id: id(&v["operation_id"])?,
                    attempt: number,
                    sequence,
                    phase,
                    accepted,
                }))
            }
            Some("result") => {
                match self.request["action"].as_str() {
                    // Discovery is one terminal frame, projected with the actual exit
                    // code by agent_discovery after the child has exited.
                    Some("agent_discover" | "agent_verify") => {}
                    Some("inspect") => {
                        inspection(&v, 0)?;
                    }
                    Some("config_validate") => {
                        validation(&v, 0)?;
                    }
                    Some("model_status") => {
                        model_status(&v, 0)?;
                    }
                    Some("model_check") => {
                        model_check(&v, 0)?;
                    }
                    Some("preflight") => {
                        if v["outcome"] == "rejected" {
                            rejected(&v)?;
                        } else {
                            if v["outcome"] != "succeeded" {
                                return Err(INVALID);
                            }
                            let setup = self.request["setup"] == true;
                            if setup && v["connect"] == true {
                                object(&v, ENVELOPE, &["connect"])?;
                            } else if setup && v.get("previous").is_some() {
                                object(&v, ENVELOPE, &["previous"])?;
                                let previous = &v["previous"];
                                if previous["protocol_version"] != 1
                                    || previous["request_id"] != self.request["request_id"]
                                    || previous["type"] != "result"
                                {
                                    return Err(INVALID);
                                }
                                let previous = operation(
                                    previous,
                                    self.request["operation_id"].as_str().ok_or(INVALID)?,
                                    0,
                                )?;
                                if previous.status.is_none()
                                    || previous.outcome == OpsOutcome::Succeeded
                                {
                                    return Err(INVALID);
                                }
                            } else {
                                object(&v, ENVELOPE, &["plan"])?;
                                let (operation, options) =
                                    if setup && v["plan"]["operation"] == "start" {
                                        (OpsOperation::Start, OpsOptions::default())
                                    } else {
                                        (
                                            parse(&self.request["operation"])?,
                                            wire_options(&self.request["options"])?,
                                        )
                                    };
                                plan(&v["plan"], operation, &options)?;
                            }
                        }
                    }
                    Some("apply" | "resume" | "operation_status" | "cancel") => {
                        let result = operation(
                            &v,
                            self.request["operation_id"].as_str().ok_or(INVALID)?,
                            0,
                        )?;
                        // Duplicate resume and checkpoint failures can omit accepted.
                        // Their final result still belongs to the requested attempt.
                        if result
                            .attempt
                            .zip(self.expected_attempt)
                            .is_some_and(|(number, expected)| number != expected)
                        {
                            return Err(INVALID);
                        }
                    }
                    _ => return Err(INVALID),
                }
                self.result = Some(v);
                Ok(None)
            }
            _ => Err(INVALID),
        }
    }
    pub fn finish(self) -> Result<Value> {
        self.result.ok_or(INVALID)
    }
}
fn wire_options(v: &Value) -> Result<OpsOptions> {
    object(
        v,
        &[],
        &[
            "http_port",
            "dashboard_enabled",
            "start_on_login",
            "restart",
            "generation_model",
            "generation_base_url",
            "generation_protocol",
            "generation_use_env_credential",
            "generation_clear",
            "embedding_model",
            "embedding_base_url",
            "embedding_protocol",
            "embedding_dimension",
            "embedding_profile_id",
            "embedding_send_dimensions",
            "embedding_use_env_credential",
            "embedding_clear",
        ],
    )?;
    let options = OpsOptions {
        http_port: optional(&v["http_port"], parse)?,
        dashboard_enabled: optional(&v["dashboard_enabled"], boolean)?,
        start_on_login: optional(&v["start_on_login"], boolean)?,
        restart: optional(&v["restart"], boolean)?,
        generation_model: optional(&v["generation_model"], |x| text(x, 2048))?,
        generation_base_url: optional(&v["generation_base_url"], |x| text(x, 2048))?,
        generation_protocol: optional(&v["generation_protocol"], parse)?,
        generation_use_env_credential: optional(&v["generation_use_env_credential"], boolean)?,
        generation_clear: optional(&v["generation_clear"], boolean)?,
        embedding_model: optional(&v["embedding_model"], |x| text(x, 2048))?,
        embedding_base_url: optional(&v["embedding_base_url"], |x| text(x, 2048))?,
        embedding_protocol: optional(&v["embedding_protocol"], parse)?,
        embedding_dimension: optional(&v["embedding_dimension"], positive_u32)?,
        embedding_profile_id: optional(&v["embedding_profile_id"], |x| text(x, 2048))?,
        embedding_send_dimensions: optional(&v["embedding_send_dimensions"], boolean)?,
        embedding_use_env_credential: optional(&v["embedding_use_env_credential"], boolean)?,
        embedding_clear: optional(&v["embedding_clear"], boolean)?,
    };
    Ok(options)
}
fn positive_u32(v: &Value) -> Result<u32> {
    let n = v
        .as_u64()
        .filter(|n| (1..=u32::MAX as u64).contains(n))
        .ok_or(INVALID)?;
    Ok(n as u32)
}
fn capability_summary(v: &Value) -> Result<OpsCapabilityModelSummary> {
    object(
        v,
        &[
            "configured",
            "protocol",
            "model",
            "model_id",
            "endpoint",
            "has_credential",
            "dimension",
            "profile_id",
        ],
        &["revision"],
    )?;
    let has_env_credential = boolean(&v["has_credential"])?;
    Ok(OpsCapabilityModelSummary {
        configured: boolean(&v["configured"])?,
        protocol: optional(&v["protocol"], parse)?,
        model: optional(&v["model"], |x| text(x, 256))?,
        model_id: optional(&v["model_id"], |x| text(x, 512))?,
        endpoint: optional(&v["endpoint"], |x| text(x, 2048))?,
        has_env_credential,
        credential_state: if has_env_credential {
            crate::local_models::LocalModelCredentialState::EnvStored
        } else {
            crate::local_models::LocalModelCredentialState::Missing
        },
        dimension: optional(&v["dimension"], positive_u32)?,
        profile_id: optional(&v["profile_id"], |x| text(x, 2048))?,
        revision: optional(&v["revision"], |x| text(x, 128))?,
    })
}
fn staged_entry(v: &Value) -> Result<OpsStagedModelSummary> {
    object(v, &["protocol", "endpoint", "model", "dimension"], &[])?;
    Ok(OpsStagedModelSummary {
        protocol: parse(&v["protocol"])?,
        endpoint: text(&v["endpoint"], 2048)?,
        model: text(&v["model"], 256)?,
        dimension: optional(&v["dimension"], positive_u32)?,
    })
}
fn staging_summary(v: &Value) -> Result<OpsModelStagingSummary> {
    object(v, &["path", "generation", "embedding", "error"], &[])?;
    Ok(OpsModelStagingSummary {
        path: optional(&v["path"], |x| text(x, 4096))?,
        generation: optional(&v["generation"], staged_entry)?,
        embedding: optional(&v["embedding"], staged_entry)?,
        error: optional(&v["error"], parse)?,
    })
}
pub(super) fn model_status(v: &Value, code: i32) -> Result<OpsLocalModelStatusReply> {
    if v["outcome"] == "rejected" {
        rejected(v)?;
        return Ok(OpsLocalModelStatusReply {
            outcome: OpsOutcome::Rejected,
            generation: None,
            embedding: None,
            revision: None,
            staging: None,
            error: Some(error(&v["error"])?),
            bridge_error: None,
            exit_code: Some(code),
        });
    }
    object(v, ENVELOPE, &["models"])?;
    if v["outcome"] != "succeeded" {
        return Err(INVALID);
    }
    let models = object(
        &v["models"],
        &["generation", "embedding", "revision", "staging"],
        &[],
    )?;
    Ok(OpsLocalModelStatusReply {
        outcome: OpsOutcome::Succeeded,
        generation: Some(capability_summary(&models["generation"])?),
        embedding: Some(capability_summary(&models["embedding"])?),
        revision: Some(hash(&models["revision"])?),
        staging: Some(staging_summary(&models["staging"])?),
        error: None,
        bridge_error: None,
        exit_code: Some(code),
    })
}
pub(super) fn model_check(v: &Value, code: i32) -> Result<OpsLocalModelCheckReply> {
    if v["outcome"] == "rejected" {
        rejected(v)?;
        return Ok(OpsLocalModelCheckReply {
            outcome: OpsOutcome::Rejected,
            available_models: vec![],
            models_listing_supported: false,
            model_validated: false,
            detected_dimension: None,
            send_dimensions: None,
            error: Some(error(&v["error"])?),
            bridge_error: None,
            exit_code: Some(code),
        });
    }
    object(v, ENVELOPE, &["model_check"])?;
    if v["outcome"] != "succeeded" {
        return Err(INVALID);
    }
    let check = object(
        &v["model_check"],
        &[
            "available_models",
            "models_listing_supported",
            "model_validated",
            "detected_dimension",
            "send_dimensions",
        ],
        &[],
    )?;
    let list = check["available_models"]
        .as_array()
        .filter(|a| a.len() <= 256)
        .ok_or(INVALID)?;
    let available_models = list
        .iter()
        .map(|item| text(item, 256))
        .collect::<Result<Vec<_>>>()?;
    Ok(OpsLocalModelCheckReply {
        outcome: OpsOutcome::Succeeded,
        available_models,
        models_listing_supported: boolean(&check["models_listing_supported"])?,
        model_validated: boolean(&check["model_validated"])?,
        detected_dimension: optional(&check["detected_dimension"], positive_u32)?,
        send_dimensions: optional(&check["send_dimensions"], boolean)?,
        error: None,
        bridge_error: None,
        exit_code: Some(code),
    })
}
// serde_json::Value normally accepts duplicate object keys. Reject them at every
// nesting level before validating the protocol or retaining a plan.
struct Unique(Value);
impl<'de> Deserialize<'de> for Unique {
    fn deserialize<D: de::Deserializer<'de>>(d: D) -> std::result::Result<Self, D::Error> {
        struct V;
        impl<'de> Visitor<'de> for V {
            type Value = Unique;
            fn expecting(&self, f: &mut std::fmt::Formatter) -> std::fmt::Result {
                f.write_str("unique-key JSON")
            }
            fn visit_bool<E: de::Error>(self, v: bool) -> std::result::Result<Unique, E> {
                Ok(Unique(v.into()))
            }
            fn visit_i64<E: de::Error>(self, v: i64) -> std::result::Result<Unique, E> {
                Ok(Unique(v.into()))
            }
            fn visit_u64<E: de::Error>(self, v: u64) -> std::result::Result<Unique, E> {
                Ok(Unique(v.into()))
            }
            fn visit_f64<E: de::Error>(self, _: f64) -> std::result::Result<Unique, E> {
                Err(E::custom("non-integer protocol number"))
            }
            fn visit_str<E: de::Error>(self, v: &str) -> std::result::Result<Unique, E> {
                Ok(Unique(v.into()))
            }
            fn visit_none<E: de::Error>(self) -> std::result::Result<Unique, E> {
                Ok(Unique(Value::Null))
            }
            fn visit_unit<E: de::Error>(self) -> std::result::Result<Unique, E> {
                Ok(Unique(Value::Null))
            }
            fn visit_seq<A: SeqAccess<'de>>(
                self,
                mut a: A,
            ) -> std::result::Result<Unique, A::Error> {
                let mut v = Vec::new();
                while let Some(Unique(item)) = a.next_element()? {
                    v.push(item);
                }
                Ok(Unique(v.into()))
            }
            fn visit_map<A: MapAccess<'de>>(
                self,
                mut a: A,
            ) -> std::result::Result<Unique, A::Error> {
                let mut v = Map::new();
                while let Some((k, Unique(item))) = a.next_entry::<String, Unique>()? {
                    if v.insert(k, item).is_some() {
                        return Err(de::Error::custom("duplicate key"));
                    }
                }
                Ok(Unique(Value::Object(v)))
            }
        }
        d.deserialize_any(V)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn status(number: u32) -> Value {
        json!({
            "protocol_version": 1, "request_id": "request", "type": "result",
            "operation_id": "operation", "attempt": number, "phase": "finished",
            "executor": {"pid": null, "observation": "exited"},
            "execution_state": "finished", "outcome": "succeeded",
            "cancel_requested": false, "result": {"outcome": "succeeded"},
            "observation": {
                "support": "supported", "registration": "installed", "definition": "current",
                "manager_ownership": "owned", "manager": "active", "liveness": "live",
                "readiness": "not_probed", "endpoint": null, "maintenance": null,
                "resources": "present", "configuration": "valid"
            },
            "history": (1..=number).map(|attempt| json!({
                "attempt": attempt, "outcome": if attempt == number { "succeeded" } else { "failed" }
            })).collect::<Vec<_>>(),
            "recovery_actions": []
        })
    }

    fn parsed(request: &Value, response: &Value) -> Result<Value> {
        let mut stream = Stream::new(request)?;
        stream.line(&serde_json::to_vec(response).unwrap())?;
        stream.finish()
    }

    #[test]
    fn final_results_bind_attempt_without_accepted_and_status_can_read_latest() {
        for (action, expected) in [("apply", 1), ("resume", 3), ("cancel", 2)] {
            let mut request = json!({
                "protocol_version": 1, "request_id": "request", "action": action,
                "operation_id": "operation"
            });
            if action == "resume" {
                request["expected_attempt"] = (expected - 1).into();
            } else if action == "cancel" {
                request["attempt"] = expected.into();
            }
            // A duplicate resume or completed cancel returns status without progress.
            assert_eq!(
                parsed(&request, &status(expected)).unwrap(),
                status(expected)
            );
            let wrong = if expected == 1 { 2 } else { 1 };
            assert_eq!(parsed(&request, &status(wrong)), Err(INVALID));

            let rejected = json!({
                "protocol_version": 1, "request_id": "request", "type": "result",
                "outcome": "rejected", "error": {"code": "attempt_conflict"}
            });
            assert_eq!(parsed(&request, &rejected).unwrap(), rejected);

            if action != "cancel" {
                let mut checkpoint = json!({
                    "protocol_version": 1, "request_id": "request", "type": "result",
                    "operation_id": "operation", "attempt": expected,
                    "outcome": "uncertain", "error": {"code": "checkpoint_failed"},
                    "recovery_actions": ["operation_status"]
                });
                assert_eq!(parsed(&request, &checkpoint).unwrap(), checkpoint);
                checkpoint["attempt"] = wrong.into();
                assert_eq!(parsed(&request, &checkpoint), Err(INVALID));
            }
        }
        let request = json!({
            "protocol_version": 1, "request_id": "request", "action": "operation_status",
            "operation_id": "operation"
        });
        assert_eq!(parsed(&request, &status(4)).unwrap(), status(4));
    }

    #[test]
    fn inspection_and_operation_status_preserve_controller_maintenance_phases() {
        for (phase, expected) in [
            ("stopping", OpsMaintenancePhase::Stopping),
            ("stopped", OpsMaintenancePhase::Stopped),
            ("switching", OpsMaintenancePhase::Switching),
            ("database_ready", OpsMaintenancePhase::DatabaseReady),
        ] {
            let mut response = status(1);
            response["observation"]["maintenance"] = phase.into();
            let request = json!({
                "protocol_version": 1, "request_id": "request", "action": "operation_status",
                "operation_id": "operation"
            });
            let value = parsed(&request, &response).unwrap();
            let reply = operation(&value, "operation", 0).unwrap();
            assert_eq!(
                reply
                    .status
                    .unwrap()
                    .observation
                    .unwrap()
                    .components
                    .unwrap()
                    .maintenance,
                Some(expected)
            );
            let inspection_response = json!({
                "protocol_version": 1, "request_id": "request", "type": "result",
                "outcome": "succeeded", "components": response["observation"]
            });
            let inspection_request = json!({
                "protocol_version": 1, "request_id": "request", "action": "inspect"
            });
            let value = parsed(&inspection_request, &inspection_response).unwrap();
            assert_eq!(
                inspection(&value, 0)
                    .unwrap()
                    .components
                    .unwrap()
                    .maintenance,
                Some(expected)
            );
        }
    }
}
