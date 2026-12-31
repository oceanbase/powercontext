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

//! One cancellable, read-only check. Only closed diagnostic values reach the renderer.
use super::{
    AgentHostId, OpsAction, OpsBridgeError as Error, OpsHost, process, request, trust, wire,
};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::{
    sync::{
        Arc, Mutex, Weak,
        atomic::{AtomicBool, Ordering},
    },
    time::{Duration, Instant},
};
use ts_rs::TS;

#[derive(Deserialize, TS)]
#[serde(deny_unknown_fields, rename_all = "camelCase")]
pub struct AgentVerifyInput {
    pub host_id: AgentHostId,
    pub instance_ref: String,
    pub endpoint_digest: String,
    pub probe_native_mcp: bool,
    pub probe_server: bool,
}

#[derive(Clone, Copy, Debug, Deserialize, PartialEq, Serialize, TS)]
#[serde(rename_all = "snake_case")]
pub enum AgentCheckCode {
    HostFound,
    PluginInstalled,
    PluginEnabled,
    PluginDisabled,
    McpConfigured,
    InvalidConfiguration,
    CredentialConfigured,
    McpAuthorized,
    McpAnonymous,
    McpUnauthorized,
    McpForbidden,
    McpUnverified,
    NoCredential,
    UrlMismatch,
    UnsafePermissions,
    Invalid,
    ToolsDiscovered,
    SnapshotVerified,
    NativeFailed,
    NativeTimeout,
    ServerLive,
    ServerUnavailable,
    ServerTimeout,
}

#[derive(Debug, Serialize, TS)]
#[serde(rename_all = "camelCase")]
pub struct AgentCheck {
    pub code: AgentCheckCode,
    pub ok: bool,
    pub count: Option<u32>,
}

#[derive(Debug, Serialize, TS)]
#[serde(rename_all = "camelCase")]
pub struct AgentVerifyReply {
    pub host_id: AgentHostId,
    pub instance_ref: String,
    pub host_version: Option<String>,
    pub plugin_version: Option<String>,
    pub checks: Vec<AgentCheck>,
    pub diagnostic_code: Option<AgentCheckCode>,
}

struct Current {
    host: AgentHostId,
    reference: String,
    endpoint_digest: String,
    cancelled: Weak<AtomicBool>,
}

#[derive(Default)]
pub(super) struct Verification(Mutex<Option<Current>>);

impl AgentVerifyInput {
    fn validate(&self) -> Result<(), Error> {
        if !trust::is_digest(&self.instance_ref)
            || !trust::is_digest(&self.endpoint_digest)
            || !self.probe_native_mcp
            || !self.probe_server
        {
            return Err(Error::InvalidInput);
        }
        Ok(())
    }
}

impl OpsHost {
    pub fn cancel_agent_verify(&self, input: AgentVerifyInput) -> Result<(), Error> {
        input.validate()?;
        let slot = self.0.verification.0.lock().map_err(|_| Error::Storage)?;
        if let Some(current) = slot.as_ref()
            && current.host == input.host_id
            && current.reference == input.instance_ref
            && current.endpoint_digest == input.endpoint_digest
            && let Some(token) = current.cancelled.upgrade()
        {
            token.store(true, Ordering::Release);
        }
        Ok(())
    }

    pub async fn agent_verify(&self, input: AgentVerifyInput) -> Result<AgentVerifyReply, Error> {
        input.validate()?;
        let started = Instant::now();
        let deadline = Duration::from_secs(20);
        #[cfg(test)]
        let deadline = self.0.deadline.unwrap_or(deadline);
        let mut guard = self.enter(OpsAction::AgentVerify)?;
        let token = Arc::new(AtomicBool::new(false));
        {
            let mut slot = self.0.verification.0.lock().map_err(|_| Error::Storage)?;
            if slot
                .as_ref()
                .is_some_and(|s| s.cancelled.strong_count() > 0)
            {
                return Err(Error::Busy);
            }
            *slot = Some(Current {
                host: input.host_id,
                reference: input.instance_ref.clone(),
                endpoint_digest: input.endpoint_digest.clone(),
                cancelled: Arc::downgrade(&token),
            });
        }
        guard.verification = Some(token.clone());
        let host = self.clone();
        let worker = tauri::async_runtime::spawn_blocking(move || {
            let launch = host.0.trust.host_launch()?;
            if guard.cancelled() {
                return Err(Error::ShuttingDown);
            }
            let body = request(
                OpsAction::AgentVerify,
                json!({
                    "host_id":input.host_id, "instance_ref":input.instance_ref,
                    "endpoint_digest":input.endpoint_digest,
                    "options":{"probe_native_mcp":input.probe_native_mcp,"probe_server":input.probe_server}
                }),
            );
            let remaining = deadline
                .checked_sub(started.elapsed())
                .ok_or(Error::Timeout)?;
            let (value, code) = process::run(launch, body, remaining, guard, |_| {})?;
            parse(&value, code, &input)
        });
        tokio::time::timeout(deadline, worker)
            .await
            .map_err(|_| {
                token.store(true, Ordering::Release);
                Error::Timeout
            })?
            .map_err(|_| Error::ProcessFailure)?
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Row {
    id: String,
    code: AgentCheckCode,
    status: String,
    count: Option<u32>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ResultFrame {
    protocol_version: u8,
    request_id: String,
    #[serde(rename = "type")]
    kind: String,
    outcome: String,
    host_id: AgentHostId,
    instance_ref: String,
    host_version: Value,
    plugin_version: Value,
    verification_status: String,
    checks: Vec<Row>,
    diagnostic_code: Option<AgentCheckCode>,
    repairable: bool,
    repair_codes: Vec<Value>,
}

fn parse(value: &Value, exit: i32, input: &AgentVerifyInput) -> Result<AgentVerifyReply, Error> {
    use AgentCheckCode::*;
    let invalid = Error::InvalidResponse;
    if exit == 1 && value["outcome"] == "rejected" && value["error"]["code"] == "instance_changed" {
        return Err(Error::InvalidInput);
    }
    let result: ResultFrame = serde_json::from_value(value.clone()).map_err(|_| invalid)?;
    if exit != 0
        || result.protocol_version != 2
        || result.request_id.is_empty()
        || result.kind != "result"
        || result.outcome != "succeeded"
        || result.host_id != input.host_id
        || result.instance_ref != input.instance_ref
        || result.repairable
        || !result.repair_codes.is_empty()
        || value.get("diagnostic_code").is_none()
    {
        return Err(invalid);
    }

    let mut checks = Vec::new();
    let mut configured = false;
    let mut live = false;
    let mut failed = None;
    let mut rows = result.checks.into_iter().peekable();
    let native = match input.host_id {
        AgentHostId::Codex => ("mcp_tools", ToolsDiscovered),
        AgentHostId::Minimax => ("native_snapshot", SnapshotVerified),
    };
    for (id, successes, failures) in [
        ("host_binary", &[HostFound][..], &[][..]),
        ("plugin", &[PluginInstalled], &[]),
        ("plugin_enabled", &[PluginEnabled], &[PluginDisabled]),
        (
            "mcp_configuration",
            &[McpConfigured],
            &[InvalidConfiguration],
        ),
        (
            "authorization",
            &[CredentialConfigured, NoCredential],
            &[UrlMismatch, UnsafePermissions, Invalid],
        ),
        (native.0, &[native.1], &[NativeFailed, NativeTimeout]),
        (
            "server_liveness",
            &[ServerLive],
            &[ServerUnavailable, ServerTimeout],
        ),
        (
            "mcp_access",
            &[McpAuthorized, McpAnonymous],
            &[McpUnauthorized, McpForbidden, McpUnverified],
        ),
    ] {
        if id == "plugin_enabled"
            && input.host_id == AgentHostId::Minimax
            && rows.peek().is_some_and(|r| r.id != id)
        {
            continue;
        }
        if (id == native.0 && failed.is_some()) || (id == "mcp_access" && !live) {
            break;
        }
        let row = rows.next().ok_or(invalid)?;
        let ok = successes.contains(&row.code);
        if row.id != id
            || (!ok && !failures.contains(&row.code))
            || row.status != if ok { "ok" } else { "failed" }
            || match row.code {
                ToolsDiscovered => !matches!(row.count, Some(2..=65536)),
                _ => row.count.is_some(),
            }
        {
            return Err(invalid);
        }
        match row.code {
            CredentialConfigured => configured = true,
            ServerLive => live = true,
            McpAuthorized if !configured => return Err(invalid),
            McpAnonymous if configured => return Err(invalid),
            _ => {}
        }
        if !ok {
            failed = Some(row.code);
        }
        checks.push(AgentCheck {
            code: row.code,
            ok,
            count: row.count,
        });
    }
    if rows.next().is_some()
        || result.diagnostic_code != failed
        || result.verification_status
            != if failed.is_none() {
                "verified"
            } else {
                "failed"
            }
    {
        return Err(invalid);
    }
    let version = |v: &Value| {
        if v.is_null() {
            Ok(None)
        } else {
            wire::agent_version(v).map(Some)
        }
    };
    Ok(AgentVerifyReply {
        host_id: result.host_id,
        instance_ref: result.instance_ref,
        host_version: version(&result.host_version)?,
        plugin_version: version(&result.plugin_version)?,
        checks,
        diagnostic_code: failed,
    })
}
