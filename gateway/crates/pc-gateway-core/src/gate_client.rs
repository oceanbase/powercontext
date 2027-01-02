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

use pc_gateway_types::{
    CaptureContentSourcesRequest, ContextCheckRequest, ContextCheckResult, PrepareContextRequest,
    PrepareContextResult,
};
use std::future::Future;

/// Core 检查的客户端抽象（PR #2199：单端点两阶段契约）。
/// 实现：TCP（独立部署形态）或 UDS（同机组合部署形态）；
/// 嵌入式实现直接进程内调用等价算法。
///
/// Managed routes require their per-call grant. Independent routes use the
/// startup authorization and contact Core only for memory operations.
pub trait GateClient: Send + Sync {
    fn check(
        &self,
        request: ContextCheckRequest,
    ) -> impl Future<Output = Result<ContextCheckResult, GateError>> + Send;

    /// GET_CAPABILITIES 能力发现：获知支持的模式、必需规则等。
    fn capabilities(&self) -> impl Future<Output = Result<serde_json::Value, GateError>> + Send;

    /// GET_ACCESS_PRINCIPAL：读取 Core 的访问控制姿态（principal.type 与 mode），
    /// 用于启动期目标绑定姿态推导。失败不改变运行时裁决——运行时仍按每请求 fail-closed。
    fn access_principal(&self)
        -> impl Future<Output = Result<serde_json::Value, GateError>> + Send;

    /// Optional discovery used only after a deterministic capture-size rejection.
    fn source_limits(&self) -> impl Future<Output = Result<serde_json::Value, GateError>> + Send {
        // An embedded client without discovery has no new limit to advertise.
        async { Ok(serde_json::json!({})) }
    }

    /// PREPARE_CONTEXT：检索并装配注入内容（智力全在 Core；网关只放置）。
    fn prepare(
        &self,
        request: PrepareContextRequest,
    ) -> impl Future<Output = Result<PrepareContextResult, GateError>> + Send;

    /// CAPTURE_CONTENT_SOURCES：在一个事务内沉淀一轮过检对话的全部分段（同步落库；提取在 PC 后台）。
    /// best-effort：失败只记证据，不影响已过检响应的交付语义。
    fn capture(
        &self,
        request: CaptureContentSourcesRequest,
    ) -> impl Future<Output = Result<serde_json::Value, GateError>> + Send;

    /// Preserve delivery evidence across retries for the independent capture queue.
    /// Clients with hidden retries must report any earlier ambiguous handoff.
    fn capture_with_delivery(
        &self,
        request: CaptureContentSourcesRequest,
    ) -> impl Future<Output = Result<serde_json::Value, CaptureFailure>> + Send {
        async move {
            self.capture(request).await.map_err(|error| {
                let unknown = matches!(error, GateError::GateUnavailable(_));
                CaptureFailure::new(error, unknown)
            })
        }
    }
}

#[derive(Debug)]
pub struct CaptureFailure {
    pub error: GateError,
    pub may_have_committed: bool,
}

impl CaptureFailure {
    pub(crate) fn new(error: GateError, ambiguous_handoff: bool) -> Self {
        let may_have_committed = ambiguous_handoff
            || match &error {
                GateError::GateRejected(r) => r.status >= 500 || matches!(r.status, 408 | 429),
                GateError::Malformed(_) => true,
                GateError::GateUnavailable(_) => false,
            };
        Self {
            error,
            may_have_committed,
        }
    }
}

pub(crate) enum Replay<'a> {
    ReadOnly,
    BeforeHandoff,
    Capture(&'a mut bool),
}

impl Replay<'_> {
    /// A later refusal cannot rule out a commit by an earlier attempt.
    pub(crate) fn transport_failure(&mut self, handed_off: bool) -> bool {
        if let Self::Capture(uncertain) = self {
            **uncertain |= handed_off;
        }
        !handed_off || !matches!(self, Self::BeforeHandoff)
    }
}

#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct GateRejection {
    pub status: u16,
    /// Core's stable error code, for example `invalid_request`.
    pub code: Option<String>,
    /// Core's bounded reason code from `error.details.reason`, for example `context-binding-required`.
    pub reason: Option<String>,
    /// The body carried Core's standard `{"error": ...}` envelope, not a proxy page.
    pub core: bool,
}

/// Statuses that represent a deterministic request-level rejection by Core.
/// 401/403 are credential/deployment problems, 408/429 are retryable, and 409/413
/// can be transient (reuse conflict / lowered capacity), so they stay `gate_paused`.
/// The executor handles the sole before_release 413 `context_payload_too_large`
/// Core-envelope rejection separately as non-retryable `Withheld`.
pub const REQUEST_REJECTION_STATUSES: [u16; 2] = [400, 422];

pub fn is_request_rejection(status: u16) -> bool {
    REQUEST_REJECTION_STATUSES.contains(&status)
}

fn core_code(value: &str) -> bool {
    !value.is_empty()
        && value.len() <= 64
        && value.bytes().all(|byte| {
            byte.is_ascii_lowercase() || byte.is_ascii_digit() || matches!(byte, b'_' | b'-')
        })
}

impl GateRejection {
    pub fn from_status(status: u16) -> Self {
        Self {
            status,
            ..Self::default()
        }
    }

    /// Reason codes for the non-retryable gateway response. The specific Core reason wins
    /// over the generic error code; a status-only rejection still gets a stable code.
    pub fn reason_codes(&self) -> Vec<String> {
        if let Some(reason) = self.reason.as_ref().filter(|value| core_code(value)) {
            return vec![reason.clone()];
        }
        if let Some(code) = self.code.as_ref().filter(|value| core_code(value)) {
            return vec![code.clone()];
        }
        vec![format!("core_http_{}", self.status)]
    }
}

impl From<u16> for GateRejection {
    fn from(status: u16) -> Self {
        Self::from_status(status)
    }
}

impl std::fmt::Display for GateRejection {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(formatter, "{}", self.status)
    }
}

/// Parse the bounded Core error body without assuming a particular message text.
pub fn gate_rejection(status: u16, body: &[u8]) -> GateRejection {
    let Ok(value) = serde_json::from_slice::<serde_json::Value>(body) else {
        return GateRejection::from_status(status);
    };
    let text = |pointer: &str| {
        value
            .pointer(pointer)
            .and_then(serde_json::Value::as_str)
            .filter(|value| core_code(value))
            .map(str::to_owned)
    };
    let code = text("/error/code");
    GateRejection {
        status,
        reason: text("/error/details/reason"),
        // Core's standard envelope with its stable code. The executor treats only
        // before_release 413 `context_payload_too_large` as a non-retryable withhold;
        // an unrelated `{"error":{"message":...}}` object stays a retryable pause.
        core: code.is_some() && value.get("error").is_some_and(serde_json::Value::is_object),
        code,
    }
}

#[derive(Debug, thiserror::Error)]
pub enum GateError {
    #[error("gate unavailable: {0}")]
    GateUnavailable(String),
    #[error("gate rejected: HTTP {0}")]
    GateRejected(GateRejection),
    #[error("gate response malformed: {0}")]
    Malformed(String),
}

#[cfg(test)]
mod tests {
    use super::{gate_rejection, GateRejection};

    #[test]
    fn rejection_body_names_the_core_reason() {
        let rejection = gate_rejection(
            422,
            br#"{"error":{"code":"invalid_request","message":"The request is invalid.","details":{"reason":"context-binding-required"}}}"#,
        );
        assert_eq!(rejection.status, 422);
        assert!(rejection.core);
        assert_eq!(rejection.code.as_deref(), Some("invalid_request"));
        assert_eq!(
            rejection.reason.as_deref(),
            Some("context-binding-required")
        );
        assert_eq!(rejection.reason_codes(), ["context-binding-required"]);
    }

    #[test]
    fn unrelated_error_object_is_not_a_core_rejection() {
        let rejection = gate_rejection(
            422,
            br#"{"error":{"message":"upstream temporarily unavailable"}}"#,
        );
        assert!(!rejection.core);
        assert_eq!(rejection.code, None);
        assert_eq!(rejection.reason_codes(), ["core_http_422"]);
    }

    #[test]
    fn unchecked_or_oversized_values_are_ignored() {
        let rejection = gate_rejection(
            422,
            br#"{"error":{"code":"Invalid Code","details":{"reason":"\u4e2d"}}}"#,
        );
        assert_eq!(rejection.code, None);
        assert_eq!(rejection.reason, None);
        assert_eq!(rejection.reason_codes(), ["core_http_422"]);

        let oversized = format!(r#"{{"error":{{"code":"{}"}}}}"#, "a".repeat(65));
        let rejection = gate_rejection(400, oversized.as_bytes());
        assert_eq!(rejection.code, None);
        assert_eq!(rejection.reason_codes(), ["core_http_400"]);
    }

    #[test]
    fn malformed_or_empty_body_keeps_the_status() {
        for body in [b"not json".as_slice(), b"".as_slice()] {
            let rejection = gate_rejection(403, body);
            assert_eq!(rejection, GateRejection::from_status(403));
            assert_eq!(rejection.reason_codes(), ["core_http_403"]);
        }
    }
}
