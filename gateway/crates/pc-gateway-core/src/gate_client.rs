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

use base64::{engine::general_purpose::STANDARD, Engine};
use pc_gateway_types::{
    CaptureContentSourcesRequest, ContextCheckRequest, ContextCheckResult, ExpectedGatewayIdentity,
    PrepareContextRequest, PrepareContextResult,
};
use serde::Serialize;
use serde_json::json;
use std::future::Future;

#[derive(Clone, Copy)]
pub enum CoreDiscovery<'a> {
    ConnectionIdentity,
    AccessPrincipal,
    ServerInfo,
    Capabilities,
    ResolveScope(&'a str),
    CheckScopeAccess(&'a str),
}

impl CoreDiscovery<'_> {
    pub(crate) fn identity_header(
        self,
        identity: Option<&ExpectedGatewayIdentity>,
    ) -> Result<Option<String>, GateError> {
        if matches!(self, Self::ConnectionIdentity) {
            return Ok(None);
        }
        identity
            .map(|identity| {
                serde_json::to_vec(identity)
                    .map(|bytes| STANDARD.encode(bytes))
                    .map_err(|_| GateError::Malformed("encode Core discovery identity".into()))
            })
            .transpose()
    }

    pub(crate) fn path(self) -> &'static str {
        match self {
            Self::ConnectionIdentity => "/v1/connection/identity",
            Self::AccessPrincipal => "/v1/access/me",
            Self::ServerInfo => "/v1/server-info",
            Self::Capabilities => "/v1/capabilities",
            Self::ResolveScope(_) => SCOPE_RESOLVE_PATH,
            Self::CheckScopeAccess(_) => "/v1/access/check",
        }
    }

    pub(crate) fn body(self) -> Option<Vec<u8>> {
        let body = match self {
            Self::ResolveScope(scope_id) => json!({
                "explicit_scope_id": scope_id,
                "allow_default": false,
            }),
            Self::CheckScopeAccess(scope_id) => {
                let resource = json!({"type": "scope", "scope_id": scope_id});
                json!({
                    "match": "all",
                    "requirements": [
                        {"action": "scope.read", "resource": resource},
                        {"action": "gateway.invoke", "resource": resource},
                    ],
                })
            }
            _ => return None,
        };
        Some(body.to_string().into_bytes())
    }
}

const SCOPE_RESOLVE_PATH: &str = "/v1/scope-bindings/resolve";
pub(crate) const MAX_SCOPE_REJECTION_BYTES: usize = 16 * 1024;
pub(crate) const EXPECTED_GATEWAY_IDENTITY_HEADER: &str =
    "x-powercontext-expected-gateway-identity";
pub(crate) const GATEWAY_IDENTITY_BOUND_HEADER: &str = "x-powercontext-gateway-identity-bound";

pub(crate) fn require_bound_discovery(
    status: u16,
    confirmation: Option<&str>,
    reads_body: bool,
) -> Result<(), GateError> {
    match confirmation {
        Some("mismatch") if status == 403 => Err(GateError::GatewayIdentityMismatch),
        Some("true") => Ok(()),
        _ if !reads_body => Ok(()),
        _ => Err(GateError::Malformed(
            "Core did not bind discovery to the expected identity".into(),
        )),
    }
}

pub(crate) fn read_rejection_body(path: &str, status: u16) -> bool {
    path == SCOPE_RESOLVE_PATH && status == 404
}

pub(crate) fn scope_resolution_rejection(body: &[u8]) -> GateError {
    if serde_json::from_slice::<serde_json::Value>(body)
        .ok()
        .is_some_and(|value| value["error"]["code"] == "scope_not_found")
    {
        GateError::GateRejected(404)
    } else {
        GateError::Malformed("unexpected Scope resolution rejection".into())
    }
}

/// Core 检查的客户端抽象（PR #2199：单端点两阶段契约）。
/// 实现：TCP（独立部署形态）或 UDS（同机组合部署形态）；
/// 嵌入式实现直接进程内调用等价算法。
///
/// Gate 不可用 → `GateUnavailable`；没有 Core 签发的目标时，调用方不得发送。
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
}

#[derive(Debug, thiserror::Error)]
pub enum GateError {
    #[error("gate unavailable: {0}")]
    GateUnavailable(String),
    #[error("gate rejected: HTTP {0}")]
    GateRejected(u16),
    #[error("Core discovery identity mismatch")]
    GatewayIdentityMismatch,
    #[error("gate response malformed: {0}")]
    Malformed(String),
}

pub(crate) fn encode_gateway_rpc(
    request: impl Serialize,
    identity: Option<&ExpectedGatewayIdentity>,
) -> Result<Vec<u8>, GateError> {
    #[derive(Serialize)]
    struct BoundRpc<'a, Request> {
        #[serde(flatten)]
        request: Request,
        #[serde(skip_serializing_if = "Option::is_none")]
        expected_gateway_identity: Option<&'a ExpectedGatewayIdentity>,
    }

    serde_json::to_vec(&BoundRpc {
        request,
        expected_gateway_identity: identity,
    })
    .map_err(|_| GateError::Malformed("encode Core request".into()))
}
