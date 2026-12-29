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

use crate::response::{Budget, EventStream, GrokEvents, MemoryPool};
use crate::sender::{
    AdmittedSend, NotSentReason, RawResponse, SendIndeterminateReason, SendOutcome, Transport,
    TransportObservation,
};
use crate::TransportProgress;
use bytes::Bytes;
use pc_gateway_types::{ModelProtocol, TransportFailure, TransportStage};
use std::future::Future;
use std::sync::{Arc, OnceLock};
use std::time::{Duration, Instant};

const BUFFERED_BYTES_PER_WIRE_BYTE: usize = 4;

/// 基于 reqwest 的传输实现：裸 HTTP 直连上游，不经任何厂商 SDK。
///
/// 结果映射（对齐 RFC 失败语义）：
/// - 连接失败/请求构造失败 → 确定性 NotSent（可重试）；
/// - 发送后连接丢失、超时、解码中断 → Indeterminate（不自动重发）；
/// - 流式接收：逐块读入（计量首字节延迟、字节数受 `max_buffer_bytes` 上限），
///   strict 语义不变——完整缓冲后仍需过 before_release 才释放；
/// - 独立调用的流式响应按事件提取终态与用量，原始 SSE 只转发一次。
#[derive(Debug, Clone)]
pub struct ReqwestTransport {
    client: reqwest::Client,
    timeout: Duration,
    /// 流式/非流式响应的缓冲字节上限（容量保护）。
    max_buffer_bytes: Option<usize>,
    independent: bool,
    configured_proxy: bool,
    response_budget: Option<Arc<dyn MemoryPool>>,
    subscription_responses_sse: bool,
    codex: Option<crate::codex_socket::Codex>,
    codeassist_chat: bool,
    copilot_chat: bool,
}

impl ReqwestTransport {
    pub fn new(timeout: Duration) -> Self {
        Self::from_builder(reqwest::Client::builder(), timeout)
    }

    /// An explicitly configured proxy, or `None` to disable all proxy inheritance.
    /// Parsing deployment configuration belongs to the host, not this transport.
    pub fn with_proxy(mut self, proxy: Option<reqwest::Proxy>) -> Self {
        self.configured_proxy = proxy.is_some();
        let mut builder = reqwest::Client::builder().no_proxy();
        if let Some(proxy) = proxy {
            builder = builder.proxy(proxy);
        }
        self.client = Self::from_builder(builder, self.timeout).client;
        if let Some(codex) = &mut self.codex {
            codex.reset();
        }
        self
    }

    fn from_builder(mut builder: reqwest::ClientBuilder, timeout: Duration) -> Self {
        // Supplement the public trust store only for model HTTP. The native
        // reqwest feature is global and makes *all* clients fail to build when
        // a local bundle contains only unreadable certificates.
        static ROOTS: OnceLock<Vec<reqwest::Certificate>> = OnceLock::new();
        let roots = ROOTS.get_or_init(|| {
            let mut valid = rustls::RootCertStore::empty();
            rustls_native_certs::load_native_certs()
                .certs
                .into_iter()
                .filter_map(|cert| {
                    valid.add(cert.clone()).ok()?;
                    reqwest::Certificate::from_der(&cert).ok()
                })
                .collect()
        });
        for root in roots {
            builder = builder.add_root_certificate(root.clone());
        }
        let client = builder
            .redirect(reqwest::redirect::Policy::none())
            .retry(reqwest::retry::never())
            // Prevent hyper from replaying a stale pooled connection outside admission.
            .http1_only()
            .pool_max_idle_per_host(0)
            .connect_timeout(timeout)
            .read_timeout(timeout)
            .build()
            .expect("reqwest client build");
        Self {
            client,
            timeout,
            max_buffer_bytes: None,
            independent: false,
            configured_proxy: false,
            response_budget: None,
            subscription_responses_sse: false,
            codex: None,
            codeassist_chat: false,
            copilot_chat: false,
        }
    }

    pub fn with_buffer_limit(mut self, max_buffer_bytes: usize) -> Self {
        self.max_buffer_bytes = Some(max_buffer_bytes);
        self
    }

    /// Installed only after Core has explicitly authorized independent egress.
    pub fn with_independent(mut self, enabled: bool) -> Self {
        self.independent = enabled;
        self
    }

    /// Share the process-wide KiB budget with request intake and rendering.
    pub fn with_response_budget(mut self, budget: Arc<dyn MemoryPool>) -> Self {
        self.response_budget = Some(budget);
        self
    }

    pub fn with_subscription_responses_sse(mut self, enabled: bool) -> Self {
        self.subscription_responses_sse = enabled;
        self
    }

    /// Configure only for the pinned Codex subscription endpoint. HTTP-only
    /// deployments can still reuse provider routing within the same turn.
    pub fn with_codex_websocket(mut self, enabled: bool) -> Self {
        self.codex = Some(crate::codex_socket::Codex::new(enabled));
        self
    }

    async fn open_response(
        &self,
        mut request: reqwest::Request,
        bytes: u64,
        subscription: bool,
        stream: bool,
        observation: &mut TransportObservation,
        progress: &TransportProgress,
    ) -> Result<reqwest::Response, SendOutcome> {
        let route = self
            .codex
            .as_ref()
            .filter(|_| self.independent && subscription)
            .and_then(|codex| codex.route(&mut request, observation.continuation.as_ref()?));
        if let Some(route) = route.as_ref().filter(|_| stream) {
            // The only fallthrough is a body-free upgrade failure or ineligible
            // history. After model handoff all errors are indeterminate.
            if let Some(response) = route
                .start(
                    &self.client,
                    &request,
                    observation,
                    progress,
                    self.timeout,
                    self.response_budget.clone(),
                )
                .await
                .map_err(SendOutcome::Indeterminate)?
            {
                return Ok(response);
            }
        }
        progress.update(|facts| {
            facts.protocol = Some(ModelProtocol::Http);
            facts.stage = TransportStage::AwaitingHeaders;
        });
        observation.request_body_bytes = Some(bytes);
        let response = self.client.execute(request).await.map_err(|err| {
            if err.is_connect() {
                progress.fail(TransportFailure::HttpConnect);
                SendOutcome::NotSent(connect_failure(&err, self.configured_proxy))
            } else if err.is_builder() {
                progress.fail(TransportFailure::HttpRequest);
                SendOutcome::NotSent(NotSentReason::RejectedLocally)
            } else if err.is_timeout() {
                progress.fail(TransportFailure::HeaderTimeout);
                SendOutcome::Indeterminate(SendIndeterminateReason::TimeoutAwaitingResponse)
            } else {
                progress.fail(TransportFailure::HttpRequest);
                SendOutcome::Indeterminate(SendIndeterminateReason::LostAfterHandoff)
            }
        })?;
        observation.http_status = Some(response.status().as_u16());
        progress.update(|facts| facts.stage = TransportStage::Streaming);
        if response.status().is_success() {
            if let Some(route) = route {
                route.remember(response.headers().get("x-codex-turn-state"));
            }
        }
        Ok(response)
    }

    pub fn with_codeassist_chat(mut self, enabled: bool) -> Self {
        self.codeassist_chat = enabled;
        self
    }

    pub fn with_copilot_chat(mut self, enabled: bool) -> Self {
        self.copilot_chat = enabled;
        self
    }
}

impl Default for ReqwestTransport {
    fn default() -> Self {
        Self::new(Duration::from_secs(120))
    }
}

// Cancellation drops the send future without returning a transport error.
// Keep the buffered bytes available for usage recovery on every early exit.
struct BufferedBody<'a> {
    bytes: Vec<u8>,
    observation: &'a mut TransportObservation,
    project_sse: bool,
}

impl BufferedBody<'_> {
    fn finish(mut self) -> Vec<u8> {
        // Successful delivery projects the intact wire body exactly once below.
        self.project_sse = false;
        std::mem::take(&mut self.bytes)
    }
}

impl Drop for BufferedBody<'_> {
    fn drop(&mut self) {
        if self.project_sse {
            self.observation.stream_complete = Some(false);
            self.observation.stream_ended = Some(false);
            self.observation.stream_usage = EventStream::interrupted_usage(&mut self.bytes);
        }
    }
}

impl Transport for ReqwestTransport {
    async fn send(&self, send: AdmittedSend) -> SendOutcome {
        self.send_observed(send, &mut TransportObservation::default())
            .await
    }

    fn send_observed<'a>(
        &'a self,
        send: AdmittedSend,
        observation: &'a mut TransportObservation,
    ) -> impl Future<Output = SendOutcome> + Send + 'a {
        Box::pin(async move {
            let model = if self.codeassist_chat {
                serde_json::from_slice::<serde_json::Value>(&send.payload)
                    .ok()
                    .and_then(|v| v["model"].as_str().map(String::from))
            } else {
                None
            };
            let mut req = self.client.post(&send.target_url);
            if !self.independent {
                // Keep the existing total HTTP deadline on gated traffic only.
                req = req.timeout(self.timeout);
            }
            let mut limit = self.max_buffer_bytes.unwrap_or(usize::MAX);
            if !self.independent {
                limit = limit.min(pc_gateway_types::CONTEXT_CHECK_BODY_LIMIT);
            }
            let mut has_content_type = false;
            for (k, v) in &send.headers {
                if k.eq_ignore_ascii_case("content-type") {
                    has_content_type = true;
                }
                req = req.header(k, v);
            }
            if !has_content_type {
                req = req.header("content-type", "application/json");
            }
            let live = send.live;
            let subscription_stream = self.subscription_responses_sse
                && send
                    .target_url
                    .split('?')
                    .next()
                    .is_some_and(|url| url.trim_end_matches('/').ends_with("/responses"));
            let body_bytes = send.payload.len() as u64;
            let Ok(req) = req.body(send.payload).build() else {
                return SendOutcome::NotSent(NotSentReason::RejectedLocally);
            };
            let start = Instant::now();
            let progress = TransportProgress::new(start);
            observation.progress = Some(progress.clone());
            let resp = match self
                .open_response(
                    req,
                    body_bytes,
                    subscription_stream,
                    send.stream,
                    observation,
                    &progress,
                )
                .await
            {
                Ok(resp) => resp,
                Err(outcome) => return outcome,
            };
            let status = resp.status().as_u16();
            let declared_content_type = resp
                .headers()
                .get(reqwest::header::CONTENT_TYPE)
                .and_then(|v| v.to_str().ok())
                .map(str::to_owned);
            let mut content_type = declared_content_type
                .clone()
                .unwrap_or_else(|| "application/json".into());

            let sse = content_type
                .split(';')
                .next()
                .is_some_and(|mime| mime.trim().eq_ignore_ascii_case("text/event-stream"))
                || (subscription_stream && declared_content_type.is_none());
            if sse && declared_content_type.is_none() {
                content_type = "text/event-stream".into();
            }
            let live = live.filter(|_| {
                status == 200
                    && sse
                    && !self.codeassist_chat
                    && (self.independent || !subscription_stream)
            });
            let mut budget = Budget::new(self.response_budget.clone());
            let mut first_byte = None;
            let mut stream = resp.bytes_stream();
            let project_sse = self.independent && status == 200 && sse && !self.codeassist_chat;
            // On a live path raw SSE is passed to the client only once. For
            // non-streaming clients the same projection assembles provider SSE.
            if project_sse && (live.is_some() || subscription_stream || !send.stream) {
                let mut events = EventStream::new(budget);
                let mut grok = live
                    .as_ref()
                    .and_then(|output| output.grok_tools.as_deref())
                    .map(|names| GrokEvents::new(names, self.response_budget.clone()));
                events
                    .projection
                    .expect_chat_choices(observation.requested_chat_choices.unwrap_or(1));
                observation.stream_complete = Some(false);
                observation.stream_ended = Some(false);
                while let Some(chunk) = next_chunk(&mut stream, &progress, self.timeout).await {
                    let chunk = match chunk {
                        Ok(chunk) if chunk.is_empty() => continue,
                        Ok(chunk) => chunk,
                        Err(reason) => {
                            return SendOutcome::IncompleteResponse {
                                reason,
                                status,
                                response_first_byte_ms: first_byte,
                            }
                        }
                    };
                    if first_byte.is_none() {
                        first_byte = Some(start.elapsed().as_millis() as u64);
                        observation.response_first_byte_ms = first_byte;
                    }
                    let mut remaining = chunk;
                    while !remaining.is_empty() {
                        let chunk = if let Some(grok) = &mut grok {
                            match grok.next(&mut events, &mut remaining) {
                                Ok(bytes) if bytes.is_empty() => continue,
                                Ok(bytes) => bytes,
                                Err(failure) => {
                                    progress.fail(failure);
                                    return SendOutcome::IncompleteResponse {
                                        reason: if failure == TransportFailure::Capacity {
                                            SendIndeterminateReason::BufferLimitExceeded
                                        } else {
                                            SendIndeterminateReason::LostAfterHandoff
                                        },
                                        status,
                                        response_first_byte_ms: first_byte,
                                    };
                                }
                            }
                        } else {
                            events.push(&remaining);
                            std::mem::take(&mut remaining)
                        };
                        observation.stream_usage = events.projection.usage().cloned();
                        if let Some(output) = &live {
                            if tokio::time::timeout(
                                self.timeout,
                                output.forward_observed(
                                    &content_type,
                                    chunk,
                                    Some(&events.projection),
                                ),
                            )
                            .await
                            .is_err()
                            {
                                progress.fail(TransportFailure::ForwardTimeout);
                                return SendOutcome::IncompleteResponse {
                                    reason: SendIndeterminateReason::TimeoutAwaitingResponse,
                                    status,
                                    response_first_byte_ms: first_byte,
                                };
                            }
                        }
                    }
                }
                let complete_ms = start.elapsed().as_millis() as u64;
                observation.response_complete_ms = Some(complete_ms);
                events.finish();
                observation.stream_complete = Some(events.projection.completed());
                let ended = events.projection.ended();
                observation.stream_ended = Some(ended);
                observation.stream_terminal = events.projection.terminal();
                observation.stream_tools = events.projection.replay_tools();
                if !ended {
                    progress.fail(TransportFailure::MissingTerminal);
                }
                let forwarded = live
                    .as_ref()
                    .is_some_and(|output| output.progress().forwarded());
                if ended {
                    if let Some(output) = live {
                        output.complete();
                    }
                }
                let body = match events.into_body() {
                    Some(body) => body,
                    // No replayable copy. Never synthesize a successful response
                    // for a client that has not already received the wire bytes.
                    None if forwarded => Bytes::from_static(b"{}"),
                    None => {
                        return SendOutcome::IncompleteResponse {
                            reason: SendIndeterminateReason::LostAfterHandoff,
                            status,
                            response_first_byte_ms: first_byte,
                        }
                    }
                };
                return SendOutcome::Delivered(RawResponse {
                    status,
                    body,
                    upstream_payload: None,
                    content_type: "application/json".into(),
                    response_first_byte_ms: first_byte,
                    response_complete_ms: Some(complete_ms),
                    usage: observation.stream_usage.clone(),
                });
            }
            // Retain the original bytes for managed release and buffered Chat delivery.
            // Track only metadata alongside the bounded wire body. A managed
            // subscription converted to JSON is inspected after conversion.
            let mut managed_events = (!self.independent
                && status == 200
                && sse
                && !self.codeassist_chat
                && !subscription_stream)
                .then(|| {
                    let mut events = EventStream::new(Budget::new(self.response_budget.clone()));
                    events.projection.omit_body();
                    events
                        .projection
                        .expect_chat_choices(observation.requested_chat_choices.unwrap_or(1));
                    events
                });
            let mut buffered = BufferedBody {
                bytes: Vec::new(),
                observation,
                project_sse,
            };
            let body = &mut buffered.bytes;
            let mut overflowed = false;
            loop {
                match next_chunk(&mut stream, &progress, self.timeout).await {
                    None => break,
                    Some(Err(reason)) => {
                        return SendOutcome::IncompleteResponse {
                            reason,
                            status,
                            response_first_byte_ms: first_byte,
                        };
                    }
                    Some(Ok(chunk)) => {
                        if !chunk.is_empty() && first_byte.is_none() {
                            first_byte = Some(start.elapsed().as_millis() as u64);
                            buffered.observation.response_first_byte_ms = first_byte;
                        }
                        if !overflowed
                            && (chunk.len() > limit.saturating_sub(body.len())
                                || !budget.reserve(
                                    body.len()
                                        .saturating_add(chunk.len())
                                        .saturating_mul(BUFFERED_BYTES_PER_WIRE_BYTE),
                                ))
                        {
                            if live.is_none() {
                                if project_sse {
                                    // Let Drop recover complete usage events even when
                                    // the same chunk also contains the overflowing tail.
                                    let end = limit.min(body.len().saturating_add(chunk.len()));
                                    let charge = end.saturating_mul(BUFFERED_BYTES_PER_WIRE_BYTE);
                                    let keep =
                                        budget.reserve_up_to(charge) / BUFFERED_BYTES_PER_WIRE_BYTE;
                                    body.extend_from_slice(
                                        &chunk[..keep.saturating_sub(body.len())],
                                    );
                                }
                                // 已送达且部分计费：不重发，向上标记不确定。
                                return SendOutcome::IncompleteResponse {
                                    reason: SendIndeterminateReason::BufferLimitExceeded,
                                    status,
                                    response_first_byte_ms: first_byte,
                                };
                            }
                            // 调用方已经收到前面的内容：继续交付到上游结束，只是不再缓冲，这次发送仍按超限返回。
                            overflowed = true;
                            *body = Vec::new();
                            managed_events = None;
                        }
                        if !overflowed {
                            body.extend_from_slice(&chunk);
                            if let Some(events) = &mut managed_events {
                                events.push(&chunk);
                            }
                        }
                        if let Some(live) = &live {
                            live.forward_observed(
                                &content_type,
                                chunk,
                                managed_events.as_ref().map(|events| &events.projection),
                            )
                            .await;
                        }
                    }
                }
            }
            // 上游正文到此完整结束，接收端据此结束对调用方的响应。
            if let Some(live) = live {
                live.complete();
            }
            if overflowed {
                return SendOutcome::IncompleteResponse {
                    reason: SendIndeterminateReason::BufferLimitExceeded,
                    status,
                    response_first_byte_ms: first_byte,
                };
            }
            let complete_ms = start.elapsed().as_millis() as u64;
            let body = buffered.finish();
            observation.response_complete_ms = Some(complete_ms);
            let upstream_body = budget.body(body);
            let mut upstream_type = content_type.clone();
            let mut body = upstream_body.clone();
            if self.copilot_chat
                && send.target_url.ends_with("/chat/completions")
                && (200..300).contains(&status)
            {
                if send.stream {
                    // Copilot's SDK also consumes streamed deltas directly. Completion
                    // metadata defaults apply to JSON responses, not SSE framing.
                    content_type = "text/event-stream".into();
                } else {
                    match pc_gateway_protocol::copilot_chat_response(&body) {
                        Some(normalized) => {
                            body = normalized.into();
                            content_type = "application/json".into();
                        }
                        None => {
                            return SendOutcome::IncompleteResponse {
                                reason: SendIndeterminateReason::LostAfterHandoff,
                                status,
                                response_first_byte_ms: first_byte,
                            }
                        }
                    }
                }
            }
            if self.codeassist_chat && (200..300).contains(&status) {
                match model
                    .as_deref()
                    .and_then(|model| pc_gateway_protocol::codeassist_chat_response(&body, model))
                {
                    Some(normalized) => {
                        body = normalized.into();
                        content_type = "application/json".into();
                    }
                    None => {
                        return SendOutcome::IncompleteResponse {
                            reason: SendIndeterminateReason::LostAfterHandoff,
                            status,
                            response_first_byte_ms: first_byte,
                        }
                    }
                }
            }
            if subscription_stream && (!self.independent || sse) && (200..300).contains(&status) {
                // These subscription routes explicitly request SSE. Like the upstream SDK,
                // decode that protocol even when a peer omits Content-Type; a complete
                // terminal response is still mandatory before Core can check release.
                let terminal = pc_gateway_protocol::buffered_subscription_response(&body);
                match terminal {
                    Some(terminal) => {
                        if declared_content_type.is_none() {
                            upstream_type = "text/event-stream".into();
                        }
                        body = terminal.into();
                        content_type = "application/json".into();
                    }
                    None => {
                        return SendOutcome::IncompleteResponse {
                            reason: SendIndeterminateReason::LostAfterHandoff,
                            status,
                            response_first_byte_ms: first_byte,
                        }
                    }
                }
            }
            if body.len() > limit {
                return SendOutcome::IncompleteResponse {
                    reason: SendIndeterminateReason::BufferLimitExceeded,
                    status,
                    response_first_byte_ms: first_byte,
                };
            }
            let upstream_payload = if !self.independent && body != upstream_body {
                let Ok(original) = String::from_utf8(upstream_body.to_vec()) else {
                    return SendOutcome::Indeterminate(SendIndeterminateReason::LostAfterHandoff);
                };
                Some(pc_gateway_types::UpstreamResponsePayload {
                    content_type: upstream_type,
                    body: original,
                })
            } else {
                None
            };
            let usage = if let Some(events) = managed_events {
                observation.stream_complete = Some(events.projection.completed());
                observation.stream_tools = events.projection.replay_tools();
                events.projection.usage().cloned()
            } else if project_sse {
                // Chat subscriptions can stream without a live output. Reserve
                // the wire body first so optional capture cannot starve delivery.
                let mut events = EventStream::new(Budget::new(self.response_budget.clone()));
                events
                    .projection
                    .expect_chat_choices(observation.requested_chat_choices.unwrap_or(1));
                events.push(&body);
                events.finish();
                observation.stream_complete = Some(events.projection.completed());
                let ended = events.projection.ended();
                observation.stream_ended = Some(ended);
                observation.stream_terminal = events.projection.terminal();
                observation.stream_tools = events.projection.replay_tools();
                observation.stream_usage = events.projection.usage().cloned();
                if !ended {
                    progress.fail(TransportFailure::MissingTerminal);
                }
                if events.projection.completed() {
                    observation.stream_projection = events.into_body();
                }
                observation.stream_usage.clone()
            } else {
                extract_usage(&body, &content_type)
            };
            SendOutcome::Delivered(RawResponse {
                status,
                body,
                upstream_payload,
                content_type,
                response_first_byte_ms: first_byte,
                response_complete_ms: Some(complete_ms),
                usage,
            })
        })
    }

    fn cancel<'a>(&'a self, _send: &'a AdmittedSend) -> impl Future<Output = ()> + Send + 'a {
        // 非流式/全量缓冲调用在响应完整返回后已无进行中的上游工作；
        // 放弃响应体即断开连接（连接池按目标隔离）。
        std::future::ready(())
    }
}

/// Recover typed TLS errors without formatting or logging provider URLs.
/// Hyper can wrap rustls inside io::Error, which skips its inner error in source().
fn connect_failure(error: &reqwest::Error, proxy: bool) -> NotSentReason {
    let mut cause: Option<&(dyn std::error::Error + 'static)> = Some(error);
    let mut tunnel = proxy;
    let mut refused = false;
    let mut closed = false;
    while let Some(current) = cause {
        if let Some(error) = current.downcast_ref::<rustls::Error>() {
            use rustls::CertificateError as Certificate;
            return match error {
                rustls::Error::InvalidCertificate(reason) => match reason {
                    Certificate::UnknownIssuer => NotSentReason::TlsUntrusted,
                    Certificate::Expired | Certificate::ExpiredContext { .. } => {
                        NotSentReason::TlsExpired
                    }
                    Certificate::NotValidForName | Certificate::NotValidForNameContext { .. } => {
                        NotSentReason::TlsHostname
                    }
                    _ => NotSentReason::TlsHandshake,
                },
                _ => NotSentReason::TlsHandshake,
            };
        }
        // hyper-util keeps TunnelError private, with a stable display prefix.
        if !tunnel && !current.is::<reqwest::Error>() {
            tunnel = current.to_string().starts_with("tunnel error:");
        }
        cause = if let Some(io) = current.downcast_ref::<std::io::Error>() {
            use std::io::ErrorKind;
            refused |= io.kind() == ErrorKind::ConnectionRefused;
            closed |= matches!(
                io.kind(),
                ErrorKind::UnexpectedEof
                    | ErrorKind::ConnectionReset
                    | ErrorKind::ConnectionAborted
            );
            io.get_ref()
                .map(|inner| inner as &(dyn std::error::Error + 'static))
        } else {
            current.source()
        };
    }
    if tunnel {
        NotSentReason::ProxyFailed
    } else if refused {
        NotSentReason::ConnectRefused
    } else if closed && error.url().is_some_and(|url| url.scheme() == "https") {
        NotSentReason::TlsHandshake
    } else {
        // is_connect() also covers DNS failures and connection timeouts.
        // Only a positive refusal authorizes a retry.
        NotSentReason::ConnectFailed
    }
}

fn extract_usage(body: &[u8], content_type: &str) -> Option<serde_json::Value> {
    let media_type = content_type.split(';').next().unwrap_or("").trim();
    if !media_type.eq_ignore_ascii_case("text/event-stream") {
        return serde_json::from_slice::<serde_json::Value>(body)
            .ok()
            .and_then(|v| v.get("usage").filter(|v| v.is_object()).cloned());
    }
    // Usage-only Chat chunks and Responses terminal events. Do not infer missing usage.
    // Join multi-line SSE data, reset at blank lines, and retain only the latest usage.
    let text = std::str::from_utf8(body).ok()?;
    // SSE ignores one BOM at stream start; keep the original response bytes intact.
    let text = text.strip_prefix('\u{feff}').unwrap_or(text);
    let mut data = String::new();
    let mut usage = None;
    for line in text.lines() {
        if line.is_empty() {
            if let Ok(value) = serde_json::from_str::<serde_json::Value>(&data) {
                let found = value
                    .get("usage")
                    .or_else(|| value.get("response")?.get("usage"));
                if let Some(found) = found.filter(|v| v.is_object()) {
                    usage = Some(found.clone());
                }
            }
            data.clear();
        } else if let Some(line) = line.strip_prefix("data:") {
            if !data.is_empty() {
                data.push('\n');
            }
            data.push_str(line.strip_prefix(' ').unwrap_or(line));
        }
    }
    usage
}

// Reqwest enforces HTTP inactivity. The upgraded response uses a custom
// body stream, so also bound the wait for its next model event. WebSocket
// control frames are consumed below this boundary and cannot extend it.
async fn next_chunk<S>(
    stream: &mut S,
    progress: &TransportProgress,
    timeout: Duration,
) -> Option<Result<Bytes, SendIndeterminateReason>>
where
    S: futures_core::Stream<Item = reqwest::Result<Bytes>> + Unpin,
{
    use futures_util::StreamExt;
    match tokio::time::timeout(timeout, stream.next()).await {
        Ok(None) => {
            progress.update(|facts| facts.stage = TransportStage::Complete);
            None
        }
        Ok(Some(Ok(chunk))) => Some(Ok(chunk)),
        Ok(Some(Err(e))) if !e.is_timeout() => {
            progress.fail(TransportFailure::HttpBody);
            Some(Err(SendIndeterminateReason::LostAfterHandoff))
        }
        _ => {
            progress.fail(TransportFailure::IdleTimeout);
            Some(Err(SendIndeterminateReason::TimeoutAwaitingResponse))
        }
    }
}
