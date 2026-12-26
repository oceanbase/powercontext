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

use pc_gateway_core::{
    CaptureFailure, CoreDiscovery, GateClient, GateError, HttpGateClient, UdsGateClient,
};
use pc_gateway_types::{
    CaptureContentSourcesRequest, ContextCheckRequest, ContextCheckResult, ExpectedGatewayIdentity,
    PrepareContextRequest, PrepareContextResult,
};

#[derive(Clone)]
pub enum CoreLink {
    Uds(UdsGateClient),
    Http(HttpGateClient),
}

impl CoreLink {
    pub fn bind_identity(&self, identity: ExpectedGatewayIdentity) -> Self {
        match self {
            Self::Uds(client) => Self::Uds(client.clone().bind_identity(identity)),
            Self::Http(client) => Self::Http(client.clone().bind_identity(identity)),
        }
    }

    pub async fn discover(
        &self,
        operation: CoreDiscovery<'_>,
    ) -> Result<serde_json::Value, GateError> {
        match self {
            Self::Uds(client) => client.discover(operation).await,
            Self::Http(client) => client.discover(operation).await,
        }
    }
}

impl CoreLink {
    /// Startup and admission share the HTTP client's privileged transport rules.
    pub fn validate_target_resolution_transport(&self) -> Result<(), GateError> {
        match self {
            Self::Uds(_) => Ok(()),
            Self::Http(client) => client.validate_target_resolution_transport(),
        }
    }

    /// 只在 bound 部署请求 Core 解析批准目标。
    pub fn with_target_resolution(self, enabled: bool) -> Self {
        match self {
            Self::Uds(client) => Self::Uds(client.with_target_resolution(enabled)),
            Self::Http(client) => Self::Http(client.with_target_resolution(enabled)),
        }
    }
}

impl GateClient for CoreLink {
    async fn check(&self, request: ContextCheckRequest) -> Result<ContextCheckResult, GateError> {
        match self {
            CoreLink::Uds(c) => c.check(request).await,
            CoreLink::Http(c) => c.check(request).await,
        }
    }

    async fn capabilities(&self) -> Result<serde_json::Value, GateError> {
        match self {
            CoreLink::Uds(c) => c.capabilities().await,
            CoreLink::Http(c) => c.capabilities().await,
        }
    }

    async fn access_principal(&self) -> Result<serde_json::Value, GateError> {
        match self {
            CoreLink::Uds(c) => c.access_principal().await,
            CoreLink::Http(c) => c.access_principal().await,
        }
    }

    async fn prepare(
        &self,
        request: PrepareContextRequest,
    ) -> Result<PrepareContextResult, GateError> {
        match self {
            CoreLink::Uds(c) => c.prepare(request).await,
            CoreLink::Http(c) => c.prepare(request).await,
        }
    }

    async fn source_limits(&self) -> Result<serde_json::Value, GateError> {
        match self {
            CoreLink::Uds(client) => client.source_limits().await,
            CoreLink::Http(client) => client.source_limits().await,
        }
    }

    async fn capture(
        &self,
        request: CaptureContentSourcesRequest,
    ) -> Result<serde_json::Value, GateError> {
        match self {
            CoreLink::Uds(c) => c.capture(request).await,
            CoreLink::Http(c) => c.capture(request).await,
        }
    }

    async fn capture_with_delivery(
        &self,
        request: CaptureContentSourcesRequest,
    ) -> Result<serde_json::Value, CaptureFailure> {
        match self {
            CoreLink::Uds(c) => c.capture_with_delivery(request).await,
            CoreLink::Http(c) => c.capture_with_delivery(request).await,
        }
    }
}
