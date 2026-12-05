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

use crate::gate_client::Replay;
use crate::{gate_rejection, CaptureFailure, GateClient, GateError};
use bytes::Bytes;
use pc_gateway_types::{
    CaptureContentSourcesRequest, ContextCheckRequest, ContextCheckResult, PrepareContextRequest,
    PrepareContextResult,
};
use serde::de::DeserializeOwned;
use std::time::Duration;

/// Cap how much of a rejected response body is retained for diagnostics.
const MAX_GATE_ERROR_BODY: usize = 8 * 1024;
const ERROR_BODY_TIMEOUT: Duration = Duration::from_secs(2);

async fn bounded_error_body(mut response: reqwest::Response) -> Option<Vec<u8>> {
    let mut body = Vec::new();
    loop {
        let chunk = match response.chunk().await {
            Ok(Some(chunk)) => chunk,
            Ok(None) => return Some(body),
            Err(_) => return None,
        };
        if body.len() + chunk.len() > MAX_GATE_ERROR_BODY {
            return None;
        }
        body.extend_from_slice(&chunk);
    }
}

/// 独立部署形态：HTTPS/TCP 直连 PowerContext Server 的公开契约。
/// 同机组合部署用 `UdsGateClient`（HTTP over Unix Domain Socket）。
#[derive(Debug, Clone)]
pub struct HttpGateClient {
    base_url: String,
    client: reqwest::Client,
    /// Server 认证令牌（POWERCONTEXT_SERVER_AUTH_TOKEN）；None 时不带认证头。
    token: Option<String>,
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
                // A proxy could impersonate a loopback Core and forge a privacy verdict.
                // Keep every Core RPC on a direct connection, regardless of ambient proxy settings.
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
        }
    }

    /// Serialize once before entering recovery. The operation budget includes both
    /// attempts and full response consumption; the managed-call deadline may stop it earlier.
    async fn request<R: DeserializeOwned>(
        &self,
        method: reqwest::Method,
        path: &str,
        body: Option<Vec<u8>>,
        mut replay: Replay<'_>,
    ) -> Result<R, GateError> {
        // Keep one serialized body for the transport and any permitted replay.
        let body = body.map(Bytes::from);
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
                    .header("x-powercontext-scope-mode", "current");
                if let Some(token) = &self.token {
                    request = request.bearer_auth(token);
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
                        let retry = replay.transport_failure(!error.is_connect());
                        if attempt == 0 && !error.is_builder() && retry {
                            continue;
                        }
                        return Err(GateError::GateUnavailable("http request failed".into()));
                    }
                };
                if !response.status().is_success() {
                    let status = response.status().as_u16();
                    let body =
                        tokio::time::timeout(ERROR_BODY_TIMEOUT, bounded_error_body(response))
                            .await
                            .ok()
                            .flatten();
                    let rejection = match body {
                        Some(body) => gate_rejection(status, &body),
                        None => crate::GateRejection::from_status(status),
                    };
                    return Err(GateError::GateRejected(rejection));
                }
                let bytes = match response.bytes().await {
                    Ok(bytes) => bytes,
                    Err(error) if malformed_http(&error) => {
                        return Err(GateError::Malformed("invalid http response body".into()));
                    }
                    Err(_) => {
                        if replay.transport_failure(true) && attempt == 0 {
                            continue;
                        }
                        return Err(GateError::GateUnavailable(
                            "http response interrupted".into(),
                        ));
                    }
                };
                return serde_json::from_slice(&bytes)
                    .map_err(|_| GateError::Malformed(format!("decode {path}")));
            }
            unreachable!("the last attempt always returns")
        })
        .await
        .map_err(|_| {
            replay.transport_failure(true);
            GateError::GateUnavailable("http operation timeout".into())
        })?
    }
}

impl GateClient for HttpGateClient {
    async fn check(&self, request: ContextCheckRequest) -> Result<ContextCheckResult, GateError> {
        self.request(
            reqwest::Method::POST,
            "/v1/context/check",
            Some(serde_json::to_vec(&request).expect("serialize check")),
            Replay::ReadOnly,
        )
        .await
    }

    async fn capabilities(&self) -> Result<serde_json::Value, GateError> {
        self.request(
            reqwest::Method::GET,
            "/v1/capabilities",
            None,
            Replay::ReadOnly,
        )
        .await
    }

    async fn source_limits(&self) -> Result<serde_json::Value, GateError> {
        self.request(
            reqwest::Method::GET,
            "/v1/source-limits",
            None,
            Replay::ReadOnly,
        )
        .await
    }

    async fn prepare(
        &self,
        request: PrepareContextRequest,
    ) -> Result<PrepareContextResult, GateError> {
        self.request(
            reqwest::Method::POST,
            "/v1/context/prepare",
            Some(serde_json::to_vec(&request).expect("serialize prepare")),
            Replay::BeforeHandoff,
        )
        .await
    }

    async fn capture(
        &self,
        request: CaptureContentSourcesRequest,
    ) -> Result<serde_json::Value, GateError> {
        self.capture_with_delivery(request)
            .await
            .map_err(|failure| failure.error)
    }

    async fn capture_with_delivery(
        &self,
        request: CaptureContentSourcesRequest,
    ) -> Result<serde_json::Value, CaptureFailure> {
        let mut uncertain = false;
        self.request(
            reqwest::Method::POST,
            "/v1/sources/content/batch",
            Some(serde_json::to_vec(&request).expect("serialize capture")),
            Replay::Capture(&mut uncertain),
        )
        .await
        .map_err(|error| CaptureFailure::new(error, uncertain))
    }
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
