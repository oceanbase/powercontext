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

//! Stateless privacy content scans; model routing and execution remain in Gateway.

use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;

pub const MODEL_JSON_PAYLOAD_SCHEMA: &str = "powercontext.model-json-payload.v1";
pub const CONTEXT_CHECK_SCHEMA: &str = "powercontext.context-check.v2";
pub const CONTEXT_CHECK_COMPLETION: &str = "complete";
/// Complete-body parser ceiling in UTF-8 bytes. Input capacity may lower it.
pub const CONTEXT_CHECK_BODY_LIMIT: usize = 1_048_576;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ProtectionMode {
    Disabled,
    Shadow,
    Advisory,
    Enforcing,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum CheckPhase {
    BeforeSend,
    BeforeRelease,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum CheckDecision {
    Allow,
    Block,
    Withhold,
}

/// Complete content carrier. Authentication and transport credentials never enter it.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ModelJsonPayload {
    pub schema: String,
    pub headers: BTreeMap<String, String>,
    pub body: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct UpstreamResponsePayload {
    pub content_type: String,
    pub body: String,
}

impl ModelJsonPayload {
    pub fn new(headers: BTreeMap<String, String>, body: String) -> Self {
        Self {
            schema: MODEL_JSON_PAYLOAD_SCHEMA.into(),
            headers,
            body,
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(tag = "phase", rename_all = "snake_case")]
pub enum ContextCheckRequest {
    BeforeSend {
        scope_id: String,
        protocol: String,
        payload: ModelJsonPayload,
    },
    BeforeRelease {
        scope_id: String,
        protocol: String,
        payload: ModelJsonPayload,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        upstream_payload: Option<UpstreamResponsePayload>,
        completion: String,
    },
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ContextCheckResult {
    pub schema: String,
    pub phase: CheckPhase,
    pub decision: CheckDecision,
    pub reason_codes: Vec<String>,
    pub coverage: ContextCheckCoverage,
    pub policy_version: String,
    /// Diagnostic mode; never an execution credential or a client override.
    pub mode: ProtectionMode,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ContextCheckCoverage {
    pub profile: String,
    pub complete: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ContextProtectionCapabilities {
    pub check_versions: Vec<String>,
    pub payload_versions: Vec<String>,
    /// Required trusted deployment mode. Missing or unknown values are invalid.
    pub mode: ProtectionMode,
    pub enforcing: bool,
    pub limits: ContextProtectionLimits,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ContextProtectionLimits {
    pub payload_bytes: u64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub atomic_memory_input_tokens: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub capture_batch_sources: Option<u64>,
}

impl ContextProtectionCapabilities {
    /// Ordinary capacity is independent of any check contract. Enforcing mode
    /// additionally needs the complete content-scan contract before serving calls.
    pub fn input_payload_limit(&self) -> Option<usize> {
        if self.limits.payload_bytes == 0
            || (self.mode == ProtectionMode::Enforcing
                && (!self
                    .check_versions
                    .iter()
                    .any(|v| v == CONTEXT_CHECK_SCHEMA)
                    || !self
                        .payload_versions
                        .iter()
                        .any(|v| v == MODEL_JSON_PAYLOAD_SCHEMA)))
        {
            return None;
        }
        Some(
            self.limits
                .payload_bytes
                .min(CONTEXT_CHECK_BODY_LIMIT as u64) as usize,
        )
    }
}
