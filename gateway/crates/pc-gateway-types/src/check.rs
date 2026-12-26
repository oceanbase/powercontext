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

//! PR #2264 定义的 `POST /v1/context/check` 真实契约。
//!
//! 关键语义（openapi/powercontext.yaml 原文）：
//! - HTTP success alone is not approval——只有完整覆盖的 allow 才许可对应阶段；
//! - 执行器必须在 deadline（valid_until / limits.send_seconds）前
//!   发送/释放**恰好获批的字节**；
//! - binding 是不透明字符串，绑定 phase、身份、目标、策略与精确载荷；
//! - correlate_until 只是关联窗口，绝不许可新的发送。

use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;

pub const MODEL_JSON_PAYLOAD_SCHEMA: &str = "powercontext.model-json-payload.v1";
pub const CONTEXT_CHECK_SCHEMA: &str = "powercontext.context-check.v1";
pub const CONTEXT_CHECK_COMPLETION: &str = "complete";
/// Upper bound for a negotiated before_send model payload, in UTF-8 bytes.
pub const CONTEXT_CHECK_INPUT_LIMIT: usize = 8 * 1024 * 1024;
/// Buffered before_release ceiling. Input capacity never grants more output space.
pub const CONTEXT_CHECK_BODY_LIMIT: usize = 1_048_576;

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

/// 完整载荷信封：仅内容与协议头（凭据、传输覆盖头被禁止），body 为完整原始 JSON 文本。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ModelJsonPayload {
    pub schema: String,
    pub headers: BTreeMap<String, String>,
    pub body: String,
}

/// Provider response before conversion to the final client protocol.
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

/// prepare 复用信封的定位（binding + 文本位置；位置语义归 Core）。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct PreparedContextLocation {
    pub binding: String,
    pub location: ModelJsonTextLocation,
}

/// 线格式 JSON 指针 + 解码后 UTF-8 文本的半开字节区间。
/// 指针形如 /messages/{i}/content 或 /messages/{i}/content/{j}/text，
/// 必须指向 user 消息（PC 的 _message_text 强制校验）。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ModelJsonTextLocation {
    pub schema: String,
    pub pointer: String,
    pub start_byte: u64,
    pub end_byte: u64,
}

pub const MODEL_JSON_TEXT_LOCATION_SCHEMA: &str = "powercontext.model-json-text-location.v1";

/// `check_context` 请求：按 phase 二选一（内部标签即 phase 字段）。
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(tag = "phase", rename_all = "snake_case")]
pub enum ContextCheckRequest {
    BeforeSend {
        scope_id: String,
        target_profile: String,
        payload: ModelJsonPayload,
        /// 线格式必填：无复用块时也必须显式携带空数组。
        prepared_contexts: Vec<PreparedContextLocation>,
    },
    BeforeRelease {
        scope_id: String,
        target_profile: String,
        /// 对应 before_send allow 返回的 binding。
        request_binding: String,
        payload: ModelJsonPayload,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        upstream_payload: Option<UpstreamResponsePayload>,
        completion: String,
    },
}

/// `check_context` 响应。两阶段共用 allow/block/withhold：
/// before_release 的 allow 即放行决定，block 即拒绝释放。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ContextCheckResult {
    pub schema: String,
    pub phase: CheckPhase,
    pub decision: CheckDecision,
    /// 无正文原因类别。
    pub reason_codes: Vec<String>,
    pub coverage: ContextCheckCoverage,
    pub policy_version: String,
    /// RFC3339 时间；发送/释放必须在此之前完成。
    pub valid_until: String,
    /// 仅 before_send allow 有；绝不许可新发送。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub correlate_until: Option<String>,
    /// 仅 allow 有：不透明绑定字符串。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub binding: Option<String>,
    /// 仅保护模式为 disabled 时的 before_send allow 为 true：许可执行器在这次请求的响应到达时就把它转发给
    /// 调用方。完整响应仍要用这次请求的 binding 过 before_release。
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub early_release: bool,
    /// Present only for an authorized Gateway before_send allow. Never supplied by the caller.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub target_endpoint: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub target_protocol: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ContextCheckCoverage {
    pub profile: String,
    pub complete: bool,
}

/// ContextProtectionCapabilities（能力发现；目标解析仍须单次 before_send 准入）。
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ContextProtectionCapabilities {
    pub check_versions: Vec<String>,
    pub payload_versions: Vec<String>,
    pub reuse_versions: Vec<String>,
    pub reuse_families: Vec<String>,
    pub enforcing: bool,
    pub limits: ContextProtectionLimits,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ContextProtectionLimits {
    pub payload_bytes: u64,
    /// HTTP request budget for the whole serialized check, including JSON escaping.
    /// Older Core versions advertise only the inner payload budget.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub check_request_bytes: Option<u64>,
    pub binding_bytes: u64,
    pub prepared_contexts: u64,
    pub dependencies: u64,
    pub send_seconds: u64,
    pub correlate_seconds: u64,
    /// Core 生效的 Atomic Memory 输入上限（估算 token）；Core 没有报告时为 `None`。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub atomic_memory_input_tokens: Option<u64>,
    /// 一次批量沉淀最多接受的 Source 数；Core 不提供批量沉淀时为 `None`。
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub capture_batch_sources: Option<u64>,
}

impl ContextProtectionCapabilities {
    /// An explicit deployment decision, distinct from an advisory/non-enforcing check.
    pub fn supports_independent(&self) -> bool {
        !self.enforcing
            && !self
                .check_versions
                .iter()
                .any(|v| v == "powercontext.context-target.v1")
            && self.input_payload_limit().is_some()
            && self
                .check_versions
                .iter()
                .any(|v| v == "powercontext.gateway-independent.v1")
    }

    /// Confirm the v1 contracts and intersect the advertised input capacity with
    /// the current parser ceiling. An absent/invalid advertisement is not usable.
    pub fn input_payload_limit(&self) -> Option<usize> {
        if !self
            .check_versions
            .iter()
            .any(|v| v == CONTEXT_CHECK_SCHEMA)
            || !self
                .payload_versions
                .iter()
                .any(|v| v == MODEL_JSON_PAYLOAD_SCHEMA)
            || self.limits.payload_bytes == 0
            || self.limits.check_request_bytes == Some(0)
        {
            return None;
        }
        Some(
            self.limits
                .payload_bytes
                .min(CONTEXT_CHECK_INPUT_LIMIT as u64) as usize,
        )
    }
}
