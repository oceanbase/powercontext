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

use bytes::Bytes;
use pc_gateway_types::{TransportEvidence, TransportFailure, TransportStage};
use std::future::Future;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex, OnceLock};
use std::task::{Context, Poll};
use std::time::Instant;
use tokio::sync::mpsc;

/// 一次发送里最多有这么多块响应正文在等调用方取走；取走之前传输器不再读上游。
const LIVE_CHUNKS: usize = 16;

type ResponseIdentityObserver = dyn Fn(Option<&str>, Option<&str>) + Send + Sync;

/// 允许实时输出的路由将此出口放进 [`ModelSend`]。
/// 传输器只实时交付 200 SSE 响应。Grok 的命名空间工具在交付前恢复原名，其他事件保持原样。
#[derive(Clone)]
pub struct LiveOutput {
    chunks: mpsc::Sender<(Bytes, bool)>,
    shared: Arc<LiveShared>,
    before_terminal: Option<Arc<dyn Fn() + Send + Sync>>,
    response_identity: Option<Arc<ResponseIdentityObserver>>,
    pub(crate) grok_tools: Option<Arc<pc_gateway_protocol::GrokToolNames>>,
}

impl std::fmt::Debug for LiveOutput {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("LiveOutput")
            .field("shared", &self.shared)
            .finish_non_exhaustive()
    }
}

/// [`LiveOutput`] 的接收端。所有出口都销毁后，取完剩余的块即结束；[`LiveResponse::complete`] 区分上游正文
/// 完整结束与中途停止。
#[derive(Debug)]
pub struct LiveResponse {
    chunks: mpsc::Receiver<(Bytes, bool)>,
    shared: Arc<LiveShared>,
    protocol_end: bool,
}

#[derive(Debug, Default)]
struct LiveShared {
    content_type: OnceLock<String>,
    tools: OnceLock<Vec<Option<u64>>>,
    terminal_answer: AtomicBool,
    identity_observed: OnceLock<()>,
    complete: AtomicBool,
}

impl LiveOutput {
    pub fn channel() -> (Self, LiveResponse) {
        let (sender, receiver) = mpsc::channel(LIVE_CHUNKS);
        let shared = Arc::new(LiveShared::default());
        (
            Self {
                chunks: sender,
                shared: shared.clone(),
                before_terminal: None,
                response_identity: None,
                grok_tools: None,
            },
            LiveResponse {
                chunks: receiver,
                shared,
                protocol_end: false,
            },
        )
    }

    /// Restore request-scoped Grok tool names before the first client-visible item.
    pub fn with_grok_tools(mut self, names: pc_gateway_protocol::GrokToolNames) -> Self {
        self.grok_tools = Some(Arc::new(names));
        self
    }

    /// Register ordering work before a successful turn-ending event becomes visible.
    /// The callback must be nonblocking and may run again for trailing chunks.
    pub fn with_before_terminal(mut self, callback: impl Fn() + Send + Sync + 'static) -> Self {
        self.before_terminal = Some(Arc::new(callback));
        self
    }

    /// Observe verified provider IDs before their completed SSE event is forwarded.
    pub fn with_response_identity(
        mut self,
        observer: impl Fn(Option<&str>, Option<&str>) + Send + Sync + 'static,
    ) -> Self {
        self.response_identity = Some(Arc::new(observer));
        self
    }

    /// 不占用出口的观察句柄：出口都销毁后仍能回答是否交出过内容。
    pub fn progress(&self) -> LiveProgress {
        LiveProgress(self.shared.clone())
    }

    /// 上游正文已经完整读完，交出的块就是全部响应。
    pub fn complete(self) {
        self.shared.complete.store(true, Ordering::Release);
    }

    /// 交出一块响应正文，等到调用方有位置接收。调用方已经不再接收时直接返回，不算传输失败。
    pub async fn forward(&self, content_type: &str, chunk: Bytes) {
        self.forward_observed(content_type, chunk, None).await;
    }

    pub(crate) async fn forward_observed(
        &self,
        content_type: &str,
        chunk: Bytes,
        projection: Option<&pc_gateway_protocol::StreamProjection>,
    ) {
        self.shared
            .content_type
            .get_or_init(|| content_type.to_owned());
        let end = projection.is_some_and(|stream| stream.ended());
        // Publish every continuable choice before the client can submit a result.
        if let Some(stream) = projection.filter(|stream| stream.completed()) {
            self.shared.tools.get_or_init(|| stream.replay_tools());
        }
        // A later error or malformed event can invalidate an earlier stop.
        let terminal_answer = projection.is_some_and(|stream| stream.terminal() == Some(true));
        self.shared
            .terminal_answer
            .store(terminal_answer, Ordering::Release);
        if terminal_answer {
            if let Some(callback) = &self.before_terminal {
                callback();
            }
        }
        if let (Some(observer), Some(stream)) = (&self.response_identity, projection) {
            let (response, conversation) = stream.response_ids();
            if response.is_some() || conversation.is_some() {
                self.shared
                    .identity_observed
                    .get_or_init(|| observer(response, conversation));
            }
        }
        let _ = self.chunks.send((chunk, end)).await;
    }
}

/// 一个 [`LiveOutput`] 的交付进度。
#[derive(Debug, Clone)]
pub struct LiveProgress(Arc<LiveShared>);

impl LiveProgress {
    pub fn same_stream(&self, other: &Self) -> bool {
        Arc::ptr_eq(&self.0, &other.0)
    }

    pub fn replay_tools(&self) -> &[Option<u64>] {
        self.0.tools.get().map_or(&[], Vec::as_slice)
    }

    /// The provider ended the turn. Local delivery still requires a successful flush.
    pub fn terminal_answer(&self) -> bool {
        self.0.terminal_answer.load(Ordering::Acquire)
    }

    /// 已经有响应正文从出口交给调用方。
    pub fn forwarded(&self) -> bool {
        self.0.content_type.get().is_some()
    }
}

impl LiveResponse {
    pub async fn next(&mut self) -> Option<Bytes> {
        std::future::poll_fn(|cx| self.poll_next(cx)).await
    }

    pub fn poll_next(&mut self, cx: &mut Context<'_>) -> Poll<Option<Bytes>> {
        self.chunks.poll_recv(cx).map(|result| {
            result.map(|(chunk, end)| {
                self.protocol_end |= end;
                chunk
            })
        })
    }

    /// A terminal event has reached the receiver, including its terminating blank line.
    pub fn protocol_end(&self) -> bool {
        self.protocol_end
    }

    /// 上游响应的 Content-Type；第一块到达之前为 `None`。
    pub fn content_type(&self) -> Option<&str> {
        self.shared.content_type.get().map(String::as_str)
    }

    /// 接收结束后调用：`false` 表示上游正文没有读完，已经取到的块不是完整响应。
    pub fn complete(&self) -> bool {
        self.shared.complete.load(Ordering::Acquire)
    }
}

/// One model transport attempt owned by Gateway.
#[derive(Debug, Clone)]
pub struct ModelSend {
    /// Final rendered bytes with any verbatim prepared block.
    pub payload: Bytes,
    /// Provider URL selected by Gateway.
    pub target_url: String,
    /// 目标协议要求的头部（凭据由受控配置解析，不经请求字段）。
    pub headers: Vec<(String, String)>,
    /// 上游流式（SSE）接收：逐块读入并计量，strict 语义不变。
    pub stream: bool,
    /// 实时响应出口；`None` 时响应只整体返回。
    pub live: Option<LiveOutput>,
}

/// 受管路由和缓冲 Chat 流保留原始响应。独立实时流已经交付原始字节，
/// body 仅携带抽取所需的终态 JSON，无法留存时为空对象。
#[derive(Debug)]
pub struct RawResponse {
    pub status: u16,
    pub body: Bytes,
    /// Exact provider response retained when transport conversion changes bytes.
    pub upstream_payload: Option<pc_gateway_types::UpstreamResponsePayload>,
    /// 响应的 Content-Type（SSE 为 text/event-stream），释放时原样使用。
    pub content_type: String,
    /// Send handoff to first nonempty HTTP body chunk, including response-header wait. Not model TTFT.
    pub response_first_byte_ms: Option<u64>,
    /// Send handoff to complete buffered response, in monotonic milliseconds.
    pub response_complete_ms: Option<u64>,
    /// usage 证据（不可用时为 None，标记 unknown，不记零）。
    pub usage: Option<serde_json::Value>,
}

/// 发送结果：确定性状态优先；不确定即不确定。
#[derive(Debug)]
pub enum SendOutcome {
    /// 成功取得完整原始响应（尚未过 output/check，不得释放）。
    Delivered(RawResponse),
    /// 确定尚未送达：可在有界次数内由唯一所有者重试。
    NotSent(NotSentReason),
    /// 可能已到达上游：返回不确定，不自动付费重发，不假设退费。
    Indeterminate(SendIndeterminateReason),
    /// Headers/partial body observed, but no complete response. Still never retry.
    IncompleteResponse {
        reason: SendIndeterminateReason,
        status: u16,
        response_first_byte_ms: Option<u64>,
    },
}

#[derive(Debug, thiserror::Error)]
pub enum NotSentReason {
    #[error("connection refused before request sent")]
    ConnectRefused,
    #[error("connection failed before request sent")]
    ConnectFailed,
    #[error("upstream certificate issuer not trusted")]
    TlsUntrusted,
    #[error("upstream certificate expired")]
    TlsExpired,
    #[error("upstream certificate hostname mismatch")]
    TlsHostname,
    #[error("upstream TLS handshake failed")]
    TlsHandshake,
    #[error("upstream proxy connection failed")]
    ProxyFailed,
    #[error("request rejected before body accepted")]
    RejectedLocally,
}

#[derive(Debug, thiserror::Error)]
pub enum SendIndeterminateReason {
    #[error("connection lost after request handed to transport")]
    LostAfterHandoff,
    /// Timeout waiting for response headers or reading the response body.
    #[error("timeout awaiting response")]
    TimeoutAwaitingResponse,
    /// 流式接收超过缓冲上限：请求已送达且部分计费，不重发。
    #[error("streaming buffer limit exceeded")]
    BufferLimitExceeded,
}

/// The WebSocket adapter outlives response headers inside a streaming HTTP body.
/// Preserve the first specific failure before the body wrapper erases its cause.
#[derive(Clone)]
pub struct TransportProgress {
    start: Instant,
    facts: Arc<Mutex<TransportEvidence>>,
}

impl TransportProgress {
    pub(crate) fn new(start: Instant) -> Self {
        Self {
            start,
            facts: Arc::new(Mutex::new(TransportEvidence {
                stage: TransportStage::Upgrade,
                protocol: None,
                failure: None,
                fallback: None,
                upgrade_attempts: 0,
                reused: None,
                incremental: None,
                socket_tag: None,
                write_completed_ms: None,
                first_event_ms: None,
                pings_sent: 0,
                pongs_received: 0,
                close_code: None,
            })),
        }
    }

    fn snapshot(&self) -> TransportEvidence {
        *self.facts.lock().unwrap_or_else(|e| e.into_inner())
    }

    pub(crate) fn update(&self, f: impl FnOnce(&mut TransportEvidence)) {
        f(&mut self.facts.lock().unwrap_or_else(|e| e.into_inner()));
    }

    pub(crate) fn elapsed_ms(&self) -> u64 {
        self.start.elapsed().as_millis() as u64
    }

    pub(crate) fn fail(&self, failure: TransportFailure) {
        self.update(|info| {
            info.failure.get_or_insert(failure);
        });
    }
}

/// Identifies the independent user request locally. Never forwarded or logged.
pub struct Continuation {
    pub scope_id: String,
    pub conversation_id: Option<String>,
}

impl TransportObservation {
    pub(crate) fn record_stream_state(&mut self, stream: &pc_gateway_protocol::StreamProjection) {
        self.stream_complete = Some(stream.completed());
        self.stream_terminal = stream.terminal();
        self.stream_tools = stream.replay_tools();
    }

    pub fn transport(&self) -> Option<TransportEvidence> {
        self.progress.as_ref().map(TransportProgress::snapshot)
    }
}

/// Facts from the actual transport, retained even when its future is cancelled.
#[derive(Default)]
pub struct TransportObservation {
    /// Set before handoff for ordinary independent Responses requests only.
    pub continuation: Option<Continuation>,
    /// Retains evidence when an in-flight send is dropped.
    pub progress: Option<TransportProgress>,
    /// Original Chat choice count, supplied before handoff to avoid reparsing the request body.
    pub requested_chat_choices: Option<u64>,
    pub request_body_bytes: Option<u64>,
    pub http_status: Option<u16>,
    pub response_first_byte_ms: Option<u64>,
    pub response_complete_ms: Option<u64>,
    pub anthropic_usage: Option<serde_json::Value>,
    /// Protocol completion, independent of downstream delivery and capture.
    pub stream_complete: Option<bool>,
    /// Whether the answer is final for capture, with no pending tool choice.
    pub stream_terminal: Option<bool>,
    /// In-memory branch identities for replay, including sparse Responses streams.
    pub stream_tools: Vec<Option<u64>>,
    /// Last valid cumulative usage parsed before interruption or EOF.
    pub stream_usage: Option<serde_json::Value>,
    /// Completed JSON for capture when the buffered SSE itself is still the
    /// client response. This may contain model output and must never be logged.
    pub stream_projection: Option<Bytes>,
}

/// The executor owns retries across transport attempts.
pub trait Transport: Send + Sync {
    fn send<'a>(&'a self, send: ModelSend) -> impl Future<Output = SendOutcome> + Send + 'a;

    fn send_observed<'a>(
        &'a self,
        send: ModelSend,
        _observation: &'a mut TransportObservation,
    ) -> impl Future<Output = SendOutcome> + Send + 'a {
        self.send(send)
    }

    /// 尽力取消上游（strict 检查失败/缓冲超限时必需）。
    /// RPITIT 声明以固化 Send 约束（trait 是公开 API）。
    fn cancel<'a>(&'a self, send: &'a ModelSend) -> impl Future<Output = ()> + Send + 'a;
}
