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

use crate::link::CoreLink;
use pc_gateway_core::{CoreDiscovery, GateClient, GateError};
use pc_gateway_types::{ContextProtectionCapabilities, ExpectedGatewayIdentity, GatewayPrincipal};
use serde::Deserialize;
use std::collections::HashMap;

#[derive(Clone, Copy, Debug)]
pub enum ProbeFailure {
    Unavailable,
    IdentityRejected,
    PermissionDenied,
    ContractIncompatible,
}

impl ProbeFailure {
    pub fn code(&self) -> &'static str {
        match self {
            Self::Unavailable => "core_unavailable",
            Self::IdentityRejected => "core_identity_rejected",
            Self::PermissionDenied => "core_permission_denied",
            Self::ContractIncompatible => "core_contract_incompatible",
        }
    }
}

impl From<GateError> for ProbeFailure {
    fn from(error: GateError) -> Self {
        match error {
            GateError::GatewayIdentityMismatch => Self::IdentityRejected,
            GateError::GateRejected(rejection) => match rejection.status {
                401 => Self::IdentityRejected,
                403 => Self::PermissionDenied,
                408 | 429 | 500..=599 => Self::Unavailable,
                _ => Self::ContractIncompatible,
            },
            GateError::GateUnavailable(_) => Self::Unavailable,
            GateError::Malformed(_) => Self::ContractIncompatible,
        }
    }
}

#[derive(Clone)]
pub struct CoreSnapshot {
    /// `None` only for an independent deployment, where Core explicitly
    /// advertises `powercontext.gateway-independent.v1` and no per-request
    /// Core identity is bound.
    pub identity: Option<ExpectedGatewayIdentity>,
    pub capabilities: ContextProtectionCapabilities,
    pub capture_batch: Option<usize>,
}

#[derive(Deserialize)]
struct ConnectionIdentity {
    server_id: String,
    authentication: String,
    access_mode: String,
    principal: Option<GatewayPrincipal>,
}

#[derive(Deserialize)]
struct ServerInfo {
    server_id: String,
    feature_contracts: HashMap<String, FeatureContract>,
}

#[derive(Deserialize)]
struct FeatureContract {
    version: ContractVersion,
    operations: Vec<String>,
}

#[derive(Deserialize)]
struct ContractVersion {
    major: u64,
    #[serde(rename = "minor")]
    _minor: u64,
}

pub async fn discover(
    link: &CoreLink,
    expected: Option<&ExpectedGatewayIdentity>,
) -> Result<CoreSnapshot, ProbeFailure> {
    // Capabilities come first: independent routing is an explicit Core
    // decision, and an independent Core need not expose identity discovery.
    let mut response = link.capabilities().await?;
    let capability = response
        .get_mut("context_protection")
        .ok_or(ProbeFailure::ContractIncompatible)?;
    let capabilities: ContextProtectionCapabilities = serde_json::from_value(capability.take())
        .map_err(|_| ProbeFailure::ContractIncompatible)?;
    if capabilities.input_payload_limit().is_none()
        || capabilities.limits.binding_bytes == 0
        || capabilities.limits.prepared_contexts == 0
        || capabilities.limits.dependencies == 0
        || capabilities.limits.send_seconds == 0
        || capabilities.limits.correlate_seconds == 0
    {
        return Err(ProbeFailure::ContractIncompatible);
    }
    // A Core that advertises both independent routing and enforcement is
    // contradictory; neither mode may silently win.
    if capabilities.enforcing
        && capabilities
            .check_versions
            .iter()
            .any(|version| version == "powercontext.gateway-independent.v1")
    {
        return Err(ProbeFailure::ContractIncompatible);
    }
    if capabilities.supports_independent() {
        // A process that has already bound a Core identity may not silently
        // switch to independent routing: every executor and the fixed Server
        // ID remain tied to the original deployment generation.
        if expected.is_some() {
            return Err(ProbeFailure::IdentityRejected);
        }
        let capture_batch = capabilities
            .limits
            .capture_batch_sources
            .filter(|limit| *limit > 0)
            .and_then(|limit| usize::try_from(limit).ok());
        return Ok(CoreSnapshot {
            identity: None,
            capabilities,
            capture_batch,
        });
    }

    let connection: ConnectionIdentity =
        serde_json::from_value(link.discover(CoreDiscovery::ConnectionIdentity).await?)
            .map_err(|_| ProbeFailure::ContractIncompatible)?;
    let principal = connection
        .principal
        .filter(|value| {
            value.kind == "service" && !value.id.is_empty() && value.id.chars().count() <= 255
        })
        .ok_or(ProbeFailure::IdentityRejected)?;
    if connection.authentication != "authenticated"
        || connection.access_mode != "enforced"
        || connection.server_id.is_empty()
        || connection.server_id.chars().count() > 128
    {
        return Err(ProbeFailure::IdentityRejected);
    }
    let identity = ExpectedGatewayIdentity {
        server_id: connection.server_id,
        principal,
    };
    if expected.is_some_and(|expected| expected != &identity) {
        return Err(ProbeFailure::IdentityRejected);
    }

    let link = link.bind_identity(identity.clone());
    let server: ServerInfo =
        serde_json::from_value(link.discover(CoreDiscovery::ServerInfo).await?)
            .map_err(|_| ProbeFailure::ContractIncompatible)?;
    if server.server_id != identity.server_id {
        return Err(ProbeFailure::IdentityRejected);
    }
    let contract = server
        .feature_contracts
        .get("gateway.bound-execution")
        .ok_or(ProbeFailure::ContractIncompatible)?;
    let supports = |name: &str| {
        contract
            .operations
            .iter()
            .any(|operation| operation == name)
    };
    if contract.version.major != 1 || !supports("prepare_context") || !supports("check_context") {
        return Err(ProbeFailure::ContractIncompatible);
    }

    let capture_batch = capabilities
        .limits
        .capture_batch_sources
        .filter(|limit| *limit > 0 && supports("capture_content_sources"))
        .and_then(|limit| usize::try_from(limit).ok());
    Ok(CoreSnapshot {
        identity: Some(identity),
        capabilities,
        capture_batch,
    })
}

#[derive(Clone, Copy)]
pub enum ScopeFailure {
    NotFound,
    Core(ProbeFailure),
}

impl ScopeFailure {
    pub fn code(self) -> &'static str {
        match self {
            Self::NotFound => "scope_not_found",
            Self::Core(reason) => reason.code(),
        }
    }
}

impl From<GateError> for ScopeFailure {
    fn from(error: GateError) -> Self {
        Self::Core(error.into())
    }
}

pub async fn check_default_scope(link: &CoreLink, scope: &str) -> Result<(), ScopeFailure> {
    let resolved = match link.discover(CoreDiscovery::ResolveScope(scope)).await {
        Err(GateError::GateRejected(rejection)) if rejection.status == 404 => {
            return Err(ScopeFailure::NotFound)
        }
        result => result?,
    };
    if resolved.get("scope_id").and_then(serde_json::Value::as_str) != Some(scope) {
        return Err(ScopeFailure::Core(ProbeFailure::ContractIncompatible));
    }

    #[derive(Deserialize)]
    struct AccessCheck {
        allowed: bool,
        decisions: [AccessDecision; 2],
    }

    #[derive(Deserialize)]
    struct AccessDecision {
        allowed: bool,
        reason_code: String,
    }

    let response = link
        .discover(CoreDiscovery::CheckScopeAccess(scope))
        .await?;
    let access: AccessCheck = serde_json::from_value(response)
        .map_err(|_| ScopeFailure::Core(ProbeFailure::ContractIncompatible))?;
    if access.decisions.iter().any(|decision| {
        decision.reason_code.is_empty() || decision.reason_code.chars().count() > 64
    }) {
        return Err(ScopeFailure::Core(ProbeFailure::ContractIncompatible));
    }
    if !access.allowed || !access.decisions.iter().all(|decision| decision.allowed) {
        return Err(ScopeFailure::Core(ProbeFailure::PermissionDenied));
    }
    Ok(())
}
