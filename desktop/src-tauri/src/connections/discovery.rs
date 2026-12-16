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

//! Operation availability is discovered from the Server's protocol and capability contracts.
//! A failed discovery observation gates operations until a successful recheck; health is not proof.
use crate::{
    error::SafeError,
    transport::{
        ApiFailure, DiscoveryDocument,
        wire::{Capabilities, ContractVersion, MemorySearchMode, ServerInfo},
    },
};
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;
use ts_rs::TS;

#[derive(Clone, Copy, Debug, PartialEq, Serialize, TS)]
#[serde(rename_all = "snake_case")]
pub enum DiscoveryStatus {
    Supported,
    Missing,
    Denied,
    Unavailable,
    Invalid,
    Incompatible,
}

#[derive(Clone, Copy, Debug, PartialEq, Serialize, TS)]
#[serde(rename_all = "snake_case")]
pub enum CompatibilityReason {
    ProductMismatch,
    SchemaVersion,
    ApiVersion,
    DiscoveryMissing,
    DiscoveryDenied,
    DiscoveryUnavailable,
    InvalidDiscovery,
    DiscoveredContract,
    VerifiedIdentity,
    CapabilitiesUnavailable,
    FeatureMissing,
    FeatureVersion,
    OperationMissing,
}

#[derive(Clone, Copy, Debug, PartialEq, Serialize, TS)]
#[serde(rename_all = "snake_case")]
pub enum CompatibilityStatus {
    Supported,
    Attemptable,
    Unsupported,
    Unverified,
}

#[derive(Clone, Serialize, TS)]
#[serde(rename_all = "camelCase")]
pub struct OperationCompatibility {
    pub status: CompatibilityStatus,
    pub reason: CompatibilityReason,
}

#[derive(Clone, Serialize, TS)]
#[serde(rename_all = "camelCase")]
pub struct DiscoveryResult {
    pub status: DiscoveryStatus,
    pub server: Option<ServerInfo>,
    pub error: Option<ApiFailure>,
    pub reason: Option<CompatibilityReason>,
    pub operations: BTreeMap<String, OperationCompatibility>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
struct Requirements {
    api_major: i64,
    features: BTreeMap<String, ContractVersion>,
    operation_features: BTreeMap<String, Vec<String>>,
}

fn capability_restriction(
    operation: &str,
    capabilities: Result<&Capabilities, SafeError>,
) -> Option<(CompatibilityStatus, CompatibilityReason)> {
    let available = match operation {
        "get_artifact_revision"
        | "list_atomic_memories"
        | "replace_artifact"
        | "get_atomic_memory_state"
        | "change_atomic_memory_lifecycle" => capabilities.map(|value| {
            value
                .artifact_families
                .iter()
                .any(|family| family == "atomic-memory")
        }),
        "search_memory" => {
            capabilities.map(|value| value.search_modes.contains(&MemorySearchMode::Fts))
        }
        _ => return None,
    };
    match available {
        Ok(true) => None,
        Ok(false) => Some((
            CompatibilityStatus::Unsupported,
            CompatibilityReason::FeatureMissing,
        )),
        Err(SafeError::Forbidden) => Some((
            CompatibilityStatus::Attemptable,
            CompatibilityReason::DiscoveryDenied,
        )),
        Err(_) => Some((
            CompatibilityStatus::Unverified,
            CompatibilityReason::CapabilitiesUnavailable,
        )),
    }
}

impl DiscoveryResult {
    /// Assess Server protocol and operation compatibility from discovery and capabilities.
    pub fn assess(
        response: Result<DiscoveryDocument, ApiFailure>,
        capabilities: Result<&Capabilities, SafeError>,
        verified_denied_identity: bool,
    ) -> Self {
        let manifest: serde_json::Value =
            serde_json::from_str(include_str!("../transport/operations.json"))
                .expect("generated operation manifest");
        let requirements: Requirements = serde_json::from_value(manifest["discovery"].clone())
            .expect("generated discovery requirements");
        let (status, server, error, reason) = match response {
            Ok(DiscoveryDocument::UnsupportedProduct) => (
                DiscoveryStatus::Incompatible,
                None,
                None,
                Some(CompatibilityReason::ProductMismatch),
            ),
            Ok(DiscoveryDocument::Server(server)) => {
                let reason = if server.schema_version.major != 1 {
                    Some(CompatibilityReason::SchemaVersion)
                } else if server.api_contract_version.major != requirements.api_major {
                    Some(CompatibilityReason::ApiVersion)
                } else {
                    None
                };
                (
                    if reason.is_some() {
                        DiscoveryStatus::Incompatible
                    } else {
                        DiscoveryStatus::Supported
                    },
                    Some(server),
                    None,
                    reason,
                )
            }
            Err(error) => {
                let (status, reason) = match error.code {
                    SafeError::NotFound => (
                        DiscoveryStatus::Missing,
                        CompatibilityReason::DiscoveryMissing,
                    ),
                    SafeError::Unauthorized | SafeError::Forbidden => (
                        DiscoveryStatus::Denied,
                        CompatibilityReason::DiscoveryDenied,
                    ),
                    SafeError::Network
                    | SafeError::Tls
                    | SafeError::Redirect
                    | SafeError::Busy
                    | SafeError::Timeout
                    | SafeError::Server
                    | SafeError::RuntimeNotReady
                    | SafeError::AuthenticationUnavailable => (
                        DiscoveryStatus::Unavailable,
                        CompatibilityReason::DiscoveryUnavailable,
                    ),
                    _ => (
                        DiscoveryStatus::Invalid,
                        CompatibilityReason::InvalidDiscovery,
                    ),
                };
                (status, None, Some(error), Some(reason))
            }
        };
        let verified_observation_denial = verified_denied_identity
            && status == DiscoveryStatus::Denied
            && error
                .as_ref()
                .is_some_and(|error| error.code == SafeError::Forbidden);
        let operations = requirements
            .operation_features
            .iter()
            .map(|(operation, features)| {
                let (op_status, op_reason) = if status == DiscoveryStatus::Supported {
                    let server = server.as_ref().expect("supported discovery");
                    let restriction = features
                        .iter()
                        .find_map(|feature| {
                            let minimum = &requirements.features[feature];
                            match server.feature_contracts.get(feature) {
                                None => Some(CompatibilityReason::FeatureMissing),
                                Some(actual)
                                    if actual.version.major != minimum.major
                                        || actual.version.minor < minimum.minor =>
                                {
                                    Some(CompatibilityReason::FeatureVersion)
                                }
                                Some(actual) if !actual.operations.contains(operation) => {
                                    Some(CompatibilityReason::OperationMissing)
                                }
                                _ => None,
                            }
                        })
                        .map(|reason| (CompatibilityStatus::Unsupported, reason))
                        .or_else(|| capability_restriction(operation, capabilities));
                    restriction.unwrap_or((
                        CompatibilityStatus::Supported,
                        CompatibilityReason::DiscoveredContract,
                    ))
                } else if verified_observation_denial {
                    match operation.as_str() {
                        "get_server_info" => (
                            CompatibilityStatus::Unverified,
                            CompatibilityReason::DiscoveryDenied,
                        ),
                        "get_connection_identity" => (
                            CompatibilityStatus::Supported,
                            CompatibilityReason::VerifiedIdentity,
                        ),
                        _ => capability_restriction(operation, capabilities).unwrap_or((
                            CompatibilityStatus::Attemptable,
                            CompatibilityReason::DiscoveryDenied,
                        )),
                    }
                } else {
                    let op_status = if matches!(
                        status,
                        DiscoveryStatus::Missing | DiscoveryStatus::Incompatible
                    ) {
                        CompatibilityStatus::Unsupported
                    } else {
                        CompatibilityStatus::Unverified
                    };
                    (
                        op_status,
                        reason.unwrap_or(CompatibilityReason::InvalidDiscovery),
                    )
                };
                (
                    operation.clone(),
                    OperationCompatibility {
                        status: op_status,
                        reason: op_reason,
                    },
                )
            })
            .collect();
        Self {
            status,
            server,
            error,
            reason,
            operations,
        }
    }
    pub fn mark_unverified(&mut self, reason: CompatibilityReason) {
        for operation in self.operations.values_mut() {
            if matches!(
                operation.status,
                CompatibilityStatus::Supported | CompatibilityStatus::Attemptable
            ) {
                operation.status = CompatibilityStatus::Unverified;
                operation.reason = reason;
            }
        }
    }
    pub fn supported_operations(&self) -> Vec<String> {
        self.operations
            .iter()
            .filter(|(_, result)| result.status == CompatibilityStatus::Supported)
            .map(|(operation, _)| operation.clone())
            .collect()
    }
}
