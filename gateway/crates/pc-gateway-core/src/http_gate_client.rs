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

use crate::gate_client::{
    encode_gateway_rpc, read_rejection_body, require_bound_discovery, scope_resolution_rejection,
    EXPECTED_GATEWAY_IDENTITY_HEADER, GATEWAY_IDENTITY_BOUND_HEADER, MAX_SCOPE_REJECTION_BYTES,
};
use crate::{CoreDiscovery, GateClient, GateError};
use pc_gateway_types::{
    CaptureContentSourcesRequest, ContextCheckRequest, ContextCheckResult, ExpectedGatewayIdentity,
    PrepareContextRequest, PrepareContextResult,
};
use serde::de::DeserializeOwned;
use std::time::Duration;
use url::Host;

/// 独立部署形态：HTTPS/TCP 直连 PowerContext Server 的公开契约。
/// 同机组合部署用 `UdsGateClient`（HTTP over Unix Domain Socket）。
#[derive(Clone)]
pub struct HttpGateClient {
    base_url: String,
    client: reqwest::Client,
    /// Server 认证令牌（POWERCONTEXT_SERVER_AUTH_TOKEN）；None 时不带认证头。
    token: Option<String>,
    identity: Option<ExpectedGatewayIdentity>,
}

impl std::fmt::Debug for HttpGateClient {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        formatter
            .debug_struct("HttpGateClient")
            .finish_non_exhaustive()
    }
}

impl HttpGateClient {
    pub fn new(base_url: impl Into<String>) -> Self {
        Self::with_token(base_url, std::env::var("PC_GATEWAY_CORE_TOKEN").ok())
    }

    pub fn with_token(base_url: impl Into<String>, token: Option<String>) -> Self {
        Self {
            base_url: base_url.into().trim_end_matches('/').to_string(),
            client: reqwest::Client::builder()
                .redirect(reqwest::redirect::Policy::none())
                // Keep Core credentials and verdicts off ambient model-egress proxies.
                .no_proxy()
                .retry(reqwest::retry::never())
                // Avoid hyper's implicit stale pooled-connection resend as well.
                .http1_only()
                .pool_max_idle_per_host(0)
                .timeout(std::time::Duration::from_secs(10))
                .connect_timeout(std::time::Duration::from_secs(3))
                .build()
                .expect("reqwest client build"),
            token: token.filter(|t| !t.is_empty()),
            identity: None,
        }
    }

    pub fn bind_identity(mut self, identity: ExpectedGatewayIdentity) -> Self {
        self.identity = Some(identity);
        self
    }

    pub async fn discover(
        &self,
        operation: CoreDiscovery<'_>,
    ) -> Result<serde_json::Value, GateError> {
        let body = operation.body();
        let method = if body.is_some() {
            reqwest::Method::POST
        } else {
            reqwest::Method::GET
        };
        let identity = operation.identity_header(self.identity.as_ref())?;
        self.request(method, operation.path(), body, true, identity.as_deref())
            .await
    }

    /// Serialize once before entering recovery. The operation budget includes both
    /// attempts and full response consumption; the managed-call deadline may stop it earlier.
    async fn request<R: DeserializeOwned>(
        &self,
        method: reqwest::Method,
        path: &str,
        body: Option<Vec<u8>>,
        replay_safe: bool,
        discovery_identity: Option<&str>,
    ) -> Result<R, GateError> {
        let url = format!("{}{}", self.base_url, path);
        tokio::time::timeout(Duration::from_secs(10), async {
            for attempt in 0..2 {
                if attempt != 0 {
                    // Return to the enclosing lifecycle before starting recovery, even
                    // when the failed socket completed synchronously in this poll.
                    tokio::task::yield_now().await;
                }
                let mut request = self
                    .client
                    .request(method.clone(), &url)
                    .header("x-powercontext-scope-mode", "current")
                    .bearer_auth(self.token.clone().unwrap_or_default());
                if let Some(identity) = discovery_identity {
                    request = request.header(EXPECTED_GATEWAY_IDENTITY_HEADER, identity);
                }
                if let Some(body) = &body {
                    request = request
                        .header("content-type", "application/json")
                        .body(body.clone());
                }
                let response = match request.send().await {
                    Ok(response) => response,
                    Err(error) => {
                        if malformed_http(&error) {
                            return Err(GateError::Malformed("invalid http response".into()));
                        }
                        // Connect failure is the only reqwest transport proof of zero
                        // application-request handoff. EOF and timeout provide no such proof.
                        if attempt == 0
                            && !error.is_builder()
                            && (replay_safe || error.is_connect())
                        {
                            continue;
                        }
                        return Err(GateError::GateUnavailable("http request failed".into()));
                    }
                };
                let status = response.status();
                let reads_rejection = read_rejection_body(path, status.as_u16());
                if discovery_identity.is_some() {
                    let headers = response.headers().get_all(GATEWAY_IDENTITY_BOUND_HEADER);
                    let mut confirmations = headers.iter();
                    let confirmation = confirmations.next().and_then(|header| header.to_str().ok());
                    if confirmations.next().is_some() {
                        return Err(GateError::Malformed(
                            "ambiguous Core discovery identity".into(),
                        ));
                    }
                    require_bound_discovery(
                        status.as_u16(),
                        confirmation,
                        status.is_success() || reads_rejection,
                    )?;
                }
                if reads_rejection {
                    return Err(scope_resolution_rejection(
                        &read_scope_rejection(response).await?,
                    ));
                }
                if !status.is_success() {
                    return Err(GateError::GateRejected(status.as_u16()));
                }
                let bytes = match response.bytes().await {
                    Ok(bytes) => bytes,
                    Err(error) if malformed_http(&error) => {
                        return Err(GateError::Malformed("invalid http response body".into()));
                    }
                    Err(_) if attempt == 0 && replay_safe => continue,
                    Err(_) => {
                        return Err(GateError::GateUnavailable(
                            "http response interrupted".into(),
                        ))
                    }
                };
                return serde_json::from_slice(&bytes)
                    .map_err(|_| GateError::Malformed(format!("decode {path}")));
            }
            unreachable!("the last attempt always returns")
        })
        .await
        .map_err(|_| GateError::GateUnavailable("http operation timeout".into()))?
    }
}

async fn read_scope_rejection(mut response: reqwest::Response) -> Result<Vec<u8>, GateError> {
    let oversized = || GateError::Malformed("Scope resolution rejection is too large".into());
    if response
        .content_length()
        .is_some_and(|length| length > MAX_SCOPE_REJECTION_BYTES as u64)
    {
        return Err(oversized());
    }
    let mut body = Vec::new();
    while let Some(chunk) = response
        .chunk()
        .await
        .map_err(|_| GateError::Malformed("incomplete Scope resolution rejection".into()))?
    {
        if chunk.len() > MAX_SCOPE_REJECTION_BYTES - body.len() {
            return Err(oversized());
        }
        body.extend_from_slice(&chunk);
    }
    Ok(body)
}

impl GateClient for HttpGateClient {
    async fn check(&self, request: ContextCheckRequest) -> Result<ContextCheckResult, GateError> {
        self.request(
            reqwest::Method::POST,
            "/v1/context/check",
            Some(encode_gateway_rpc(&request, self.identity.as_ref())?),
            true,
            None,
        )
        .await
    }

    async fn capabilities(&self) -> Result<serde_json::Value, GateError> {
        self.discover(CoreDiscovery::Capabilities).await
    }

    async fn prepare(
        &self,
        request: PrepareContextRequest,
    ) -> Result<PrepareContextResult, GateError> {
        self.request(
            reqwest::Method::POST,
            "/v1/context/prepare",
            Some(encode_gateway_rpc(&request, self.identity.as_ref())?),
            false,
            None,
        )
        .await
    }

    async fn capture(
        &self,
        request: CaptureContentSourcesRequest,
    ) -> Result<serde_json::Value, GateError> {
        self.request(
            reqwest::Method::POST,
            "/v1/sources/content/batch",
            Some(encode_gateway_rpc(&request, self.identity.as_ref())?),
            true,
            None,
        )
        .await
    }
}

pub fn trusted_core_transport(url: &reqwest::Url) -> bool {
    url.scheme() == "https"
        || (url.scheme() == "http"
            && match url.host() {
                Some(Host::Ipv4(host)) => host.is_loopback(),
                Some(Host::Ipv6(host)) => host.is_loopback(),
                _ => false,
            })
}

// Use typed protocol evidence, never an error-string heuristic for replay decisions.
fn malformed_http(error: &reqwest::Error) -> bool {
    use std::error::Error;
    let mut cause: Option<&(dyn Error + 'static)> = Some(error);
    while let Some(error) = cause {
        if error
            .downcast_ref::<hyper::Error>()
            .is_some_and(hyper::Error::is_parse)
            || error.downcast_ref::<std::io::Error>().is_some_and(|e| {
                // Hyper's HTTP/1 chunk decoder uses both kinds for invalid framing.
                matches!(
                    e.kind(),
                    std::io::ErrorKind::InvalidData | std::io::ErrorKind::InvalidInput
                )
            })
        {
            return true;
        }
        cause = error.source();
    }
    false
}
