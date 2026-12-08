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

//! Core 连接形态：UDS（同机组合部署）或 TCP（独立运行）。

#[cfg(unix)]
use pc_gateway_core::UdsGateClient;
use pc_gateway_core::{GateClient, GateError, HttpGateClient};
use pc_gateway_types::{
    CaptureContentSourcesRequest, ContextCheckRequest, ContextCheckResult, PrepareContextRequest,
    PrepareContextResult,
};

#[derive(Clone)]
pub enum CoreLink {
    #[cfg(unix)]
    Uds(UdsGateClient),
    Http(HttpGateClient),
}

/// Resolve the Core base URL shared by Gate RPCs and HTTP route forwarding.
pub fn core_base() -> String {
    std::env::var("PC_GATEWAY_CORE_BASE").unwrap_or_else(|_| "http://127.0.0.1:8000".into())
}

/// UDS has always implied combined routing. HTTP forwarding is opt-in so an
/// existing standalone `PC_GATEWAY_CORE_BASE` cannot expose Core routes accidentally.
pub fn reverse_proxy_requested() -> Result<bool, String> {
    let uds = std::env::var("PC_GATEWAY_CORE_UDS").ok();
    let http_proxy = match std::env::var("PC_GATEWAY_CORE_PROXY") {
        Ok(value) if value == "on" => Some(true),
        Ok(value) if value == "off" => Some(false),
        Ok(_) => return Err("PC_GATEWAY_CORE_PROXY must be on or off".into()),
        Err(_) => None,
    };
    if uds.is_some() && http_proxy == Some(false) {
        return Err("PC_GATEWAY_CORE_PROXY=off conflicts with PC_GATEWAY_CORE_UDS".into());
    }
    if uds.is_some() && cfg!(not(unix)) {
        return Err(
            "PC_GATEWAY_CORE_UDS is unsupported on Windows; unset it and use PC_GATEWAY_CORE_PROXY=on with a loopback PC_GATEWAY_CORE_BASE"
                .into(),
        );
    }
    Ok(uds.is_some() || http_proxy == Some(true))
}

impl CoreLink {
    pub fn from_env() -> Result<Self, String> {
        if let Ok(sock) = std::env::var("PC_GATEWAY_CORE_UDS") {
            #[cfg(not(unix))]
            drop(sock);
            if cfg!(not(unix)) {
                return Err(
                    "PC_GATEWAY_CORE_UDS is unsupported on Windows; use PC_GATEWAY_CORE_BASE and PC_GATEWAY_CORE_PROXY=on"
                        .into(),
                );
            }
            #[cfg(unix)]
            {
                tracing::info!("core link: UDS (combined deployment)");
                return Ok(Self::Uds(UdsGateClient::new(sock)));
            }
        }
        let base = core_base();
        tracing::info!("core link: HTTP/TCP");
        Ok(Self::Http(HttpGateClient::new(base)))
    }
}

impl CoreLink {
    /// Startup and admission share the HTTP client's privileged transport rules.
    pub fn validate_target_resolution_transport(&self) -> Result<(), GateError> {
        match self {
            #[cfg(unix)]
            Self::Uds(_) => Ok(()),
            Self::Http(client) => client.validate_target_resolution_transport(),
        }
    }

    /// 只在 bound 部署请求 Core 解析批准目标。
    pub fn with_target_resolution(self, enabled: bool) -> Self {
        match self {
            #[cfg(unix)]
            Self::Uds(client) => Self::Uds(client.with_target_resolution(enabled)),
            Self::Http(client) => Self::Http(client.with_target_resolution(enabled)),
        }
    }
}

impl GateClient for CoreLink {
    async fn check(&self, request: ContextCheckRequest) -> Result<ContextCheckResult, GateError> {
        match self {
            #[cfg(unix)]
            CoreLink::Uds(c) => c.check(request).await,
            CoreLink::Http(c) => c.check(request).await,
        }
    }

    async fn capabilities(&self) -> Result<serde_json::Value, GateError> {
        match self {
            #[cfg(unix)]
            CoreLink::Uds(c) => c.capabilities().await,
            CoreLink::Http(c) => c.capabilities().await,
        }
    }

    async fn access_principal(&self) -> Result<serde_json::Value, GateError> {
        match self {
            #[cfg(unix)]
            CoreLink::Uds(c) => c.access_principal().await,
            CoreLink::Http(c) => c.access_principal().await,
        }
    }

    async fn prepare(
        &self,
        request: PrepareContextRequest,
    ) -> Result<PrepareContextResult, GateError> {
        match self {
            #[cfg(unix)]
            CoreLink::Uds(c) => c.prepare(request).await,
            CoreLink::Http(c) => c.prepare(request).await,
        }
    }

    async fn capture(
        &self,
        request: CaptureContentSourcesRequest,
    ) -> Result<serde_json::Value, GateError> {
        match self {
            #[cfg(unix)]
            CoreLink::Uds(c) => c.capture(request).await,
            CoreLink::Http(c) => c.capture(request).await,
        }
    }
}
