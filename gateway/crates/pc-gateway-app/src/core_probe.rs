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
use std::time::Duration;

#[derive(Debug)]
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
            GateError::GateRejected(401) => Self::IdentityRejected,
            GateError::GateRejected(403) => Self::PermissionDenied,
            GateError::GateUnavailable(_) | GateError::GateRejected(500..=599) => Self::Unavailable,
            GateError::Malformed(_) | GateError::GateRejected(_) => Self::ContractIncompatible,
        }
    }
}

pub struct CoreSnapshot {
    pub identity: ExpectedGatewayIdentity,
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

pub async fn discover(link: &CoreLink) -> Result<CoreSnapshot, ProbeFailure> {
    tokio::time::timeout(Duration::from_secs(10), probe(link))
        .await
        .map_err(|_| ProbeFailure::Unavailable)?
}

async fn probe(link: &CoreLink) -> Result<CoreSnapshot, ProbeFailure> {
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

    let server: ServerInfo =
        serde_json::from_value(link.discover(CoreDiscovery::ServerInfo).await?)
            .map_err(|_| ProbeFailure::ContractIncompatible)?;
    if server.server_id != connection.server_id {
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
    let capture_batch = capabilities
        .limits
        .capture_batch_sources
        .filter(|limit| *limit > 0 && supports("capture_content_sources"))
        .and_then(|limit| usize::try_from(limit).ok());
    Ok(CoreSnapshot {
        identity: ExpectedGatewayIdentity {
            server_id: connection.server_id,
            principal,
        },
        capabilities,
        capture_batch,
    })
}
