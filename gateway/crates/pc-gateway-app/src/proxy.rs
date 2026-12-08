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

//! Combined-deployment forwarding for non-Gateway Core/MCP/Dashboard routes.
//! The client's headers, including Core credentials, are forwarded unchanged.

use crate::AppState;
use axum::body::Body;
use axum::extract::{Request, State};
use axum::http::{HeaderValue, StatusCode};
use axum::response::{IntoResponse, Response};
use hyper::Uri as HyperUri;
use hyper_util::client::legacy::connect::HttpConnector;
use hyper_util::client::legacy::Client;
use hyper_util::rt::TokioExecutor;
#[cfg(unix)]
use hyper_util::rt::TokioIo;
#[cfg(unix)]
use std::future::Future;
#[cfg(unix)]
use std::path::PathBuf;
#[cfg(unix)]
use std::pin::Pin;
use std::sync::Arc;
#[cfg(unix)]
use tokio::net::UnixStream;

pub type SharedProxy = (Arc<AppState>, ProxyState);

fn default_body_limit() -> usize {
    std::env::var("PC_GATEWAY_MAX_BODY_BYTES")
        .ok()
        .and_then(|v| v.parse().ok())
        .unwrap_or(16 * 1024 * 1024)
}

#[derive(Clone)]
pub struct ProxyState {
    inner: Option<Arc<ProxyInner>>,
    /// 代理路径的 body 字节上限（与中间件/ingress 同一配置值）。
    max_body_bytes: usize,
}

struct ProxyInner {
    transport: ProxyTransport,
}

enum ProxyTransport {
    #[cfg(unix)]
    Unix {
        #[allow(dead_code)]
        socket: PathBuf,
        client: Client<UnixConnector, Body>,
    },
    Http {
        base: HyperUri,
        authority: HeaderValue,
        client: Client<HttpConnector, Body>,
    },
}

impl ProxyState {
    pub fn from_env() -> Result<Self, String> {
        let combined = crate::link::reverse_proxy_requested()?;
        if !combined {
            tracing::info!("proxy: standalone mode; Core routes are not forwarded");
            return Ok(Self {
                inner: None,
                max_body_bytes: default_body_limit(),
            });
        }

        #[cfg(unix)]
        if let Ok(socket) = std::env::var("PC_GATEWAY_CORE_UDS") {
            let client = Client::builder(TokioExecutor::new()).build(UnixConnector {
                socket: PathBuf::from(&socket),
            });
            tracing::info!("proxy: forwarding non-gateway routes to Core over UDS");
            return Ok(Self {
                inner: Some(Arc::new(ProxyInner {
                    transport: ProxyTransport::Unix {
                        socket: PathBuf::from(socket),
                        client,
                    },
                })),
                max_body_bytes: default_body_limit(),
            });
        }

        let base = loopback_http_base()?;
        let authority = base
            .authority()
            .expect("validated Core authority")
            .as_str()
            .parse()
            .map_err(|_| "PC_GATEWAY_CORE_BASE has an invalid HTTP Host authority")?;
        let client = Client::builder(TokioExecutor::new()).build(HttpConnector::new());
        tracing::info!("proxy: forwarding non-gateway routes to loopback Core over HTTP");
        Ok(Self {
            inner: Some(Arc::new(ProxyInner {
                transport: ProxyTransport::Http {
                    base,
                    authority,
                    client,
                },
            })),
            max_body_bytes: default_body_limit(),
        })
    }

    pub fn is_combined(&self) -> bool {
        self.inner.is_some()
    }
}

fn loopback_http_base() -> Result<HyperUri, String> {
    validate_loopback_http_base(&crate::link::core_base())
}

fn validate_loopback_http_base(value: &str) -> Result<HyperUri, String> {
    let base: HyperUri = value.parse().map_err(|_| {
        "PC_GATEWAY_CORE_BASE must be a valid HTTP URL for PC_GATEWAY_CORE_PROXY=on"
    })?;
    if base.scheme_str() != Some("http") {
        return Err("PC_GATEWAY_CORE_PROXY=on requires an http:// loopback Core base".into());
    }
    let host = base.host().unwrap_or_default();
    // `Uri::host` retains the brackets on IPv6 literals.
    let host = host
        .strip_prefix('[')
        .and_then(|host| host.strip_suffix(']'))
        .unwrap_or(host);
    let loopback = host.eq_ignore_ascii_case("localhost")
        || host
            .parse::<std::net::IpAddr>()
            .is_ok_and(|address| address.is_loopback());
    if !loopback {
        return Err(
            "PC_GATEWAY_CORE_PROXY=on is limited to a loopback Core base; use a private UDS on Unix or keep standalone mode"
                .into(),
        );
    }
    if base.query().is_some() || value.contains('#') {
        return Err("PC_GATEWAY_CORE_BASE must not contain a query or fragment".into());
    }
    if base
        .authority()
        .is_some_and(|authority| authority.as_str().contains('@'))
    {
        return Err("PC_GATEWAY_CORE_BASE must not contain credentials".into());
    }
    Ok(base)
}

#[cfg(unix)]
/// UDS 连接器：忽略 URI，始终连配置的 socket 路径。
/// 实现 tower Service（hyper-util legacy Client 的 Connect 约束）。
#[derive(Clone)]
struct UnixConnector {
    socket: PathBuf,
}

#[cfg(unix)]
impl tower::Service<HyperUri> for UnixConnector {
    type Response = TokioIo<UnixStream>;
    type Error = std::io::Error;
    type Future = Pin<Box<dyn Future<Output = Result<Self::Response, Self::Error>> + Send>>;

    fn poll_ready(
        &mut self,
        _cx: &mut std::task::Context<'_>,
    ) -> std::task::Poll<Result<(), Self::Error>> {
        std::task::Poll::Ready(Ok(()))
    }

    fn call(&mut self, _uri: HyperUri) -> Self::Future {
        let path = self.socket.clone();
        Box::pin(async move { UnixStream::connect(path).await.map(TokioIo::new) })
    }
}

impl ProxyTransport {
    fn uri(&self, path_q: &axum::http::uri::PathAndQuery) -> HyperUri {
        match self {
            #[cfg(unix)]
            Self::Unix { .. } => HyperUri::builder()
                .scheme("http")
                .authority("powercontext.internal")
                .path_and_query(path_q.clone())
                .build()
                .unwrap_or_else(|_| HyperUri::default()),
            Self::Http { base, .. } => {
                let prefix = base.path().trim_end_matches('/');
                let path_and_query = format!("{prefix}{path_q}");
                HyperUri::builder()
                    .scheme("http")
                    .authority(base.authority().expect("validated Core authority").clone())
                    .path_and_query(path_and_query)
                    .build()
                    .unwrap_or_else(|_| HyperUri::default())
            }
        }
    }

    fn authority(&self) -> Option<&HeaderValue> {
        match self {
            #[cfg(unix)]
            Self::Unix { .. } => None,
            Self::Http { authority, .. } => Some(authority),
        }
    }
}

pub async fn fallback(State((_, proxy)): State<SharedProxy>, req: Request) -> Response {
    let Some(inner) = proxy.inner else {
        return (
            StatusCode::NOT_FOUND,
            axum::Json(serde_json::json!({
                "error": "not_found",
                "hint": "standalone mode: only /gateway/v1 and /healthz are served",
            })),
        )
            .into_response();
    };

    let (parts, body) = req.into_parts();
    // P2 review：代理路径的 body 也受配置上限约束。
    // chunked 分帧没有 Content-Length，中间件预检无法拦截；
    // Limited 超限产生 body error；已发前缀不可收回，上游不能将它当作完整请求。
    let limited_body =
        axum::body::Body::new(http_body_util::Limited::new(body, proxy.max_body_bytes));
    let path_q = parts
        .uri
        .path_and_query()
        .cloned()
        .unwrap_or_else(|| "/".parse().expect("root uri"));
    let uri = inner.transport.uri(&path_q);

    let mut fwd = hyper::Request::builder().method(parts.method).uri(uri);
    if let Some(headers) = fwd.headers_mut() {
        *headers = parts.headers;
        if !headers.contains_key("host") {
            let host = inner
                .transport
                .authority()
                .cloned()
                .unwrap_or_else(|| HeaderValue::from_static("powercontext"));
            headers.insert("host", host);
        }
    }
    let hyper_req = match fwd.body(limited_body) {
        Ok(r) => r,
        Err(e) => {
            return (
                StatusCode::BAD_REQUEST,
                axum::Json(serde_json::json!({ "error": "bad_request", "detail": e.to_string() })),
            )
                .into_response()
        }
    };

    let result = match &inner.transport {
        #[cfg(unix)]
        ProxyTransport::Unix { client, .. } => client.request(hyper_req).await,
        ProxyTransport::Http { client, .. } => client.request(hyper_req).await,
    };
    match result {
        Ok(resp) => {
            let (rparts, rbody) = resp.into_parts();
            let mut response = Response::builder().status(rparts.status);
            if let Some(h) = response.headers_mut() {
                *h = rparts.headers;
            }
            response.body(Body::new(rbody)).unwrap_or_else(|e| {
                (StatusCode::BAD_GATEWAY, format!("proxy build: {e}")).into_response()
            })
        }
        Err(e) => (
            StatusCode::BAD_GATEWAY,
            axum::Json(serde_json::json!({
                "error": "core_unreachable",
                "detail": e.to_string(),
            })),
        )
            .into_response(),
    }
}

#[cfg(test)]
mod tests {
    use super::validate_loopback_http_base;

    #[test]
    fn http_proxy_accepts_only_explicit_loopback_origins() {
        for base in [
            "http://127.0.0.1:8000",
            "http://127.0.0.1:8000/core",
            "http://[::1]:8000",
            "http://localhost:8000",
        ] {
            assert!(
                validate_loopback_http_base(base).is_ok(),
                "{base} should be accepted"
            );
        }
        for base in [
            "https://127.0.0.1:8000",
            "http://192.168.1.2:8000",
            "http://example.com:8000",
            "http://user:secret@127.0.0.1:8000",
            "http://127.0.0.1:8000?next=/admin",
            "http://127.0.0.1:8000#fragment",
            "not a URL",
        ] {
            assert!(
                validate_loopback_http_base(base).is_err(),
                "{base} must be rejected"
            );
        }
    }
}
