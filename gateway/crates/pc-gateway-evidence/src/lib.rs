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

//! Bounded, body-free execution evidence. This is best-effort telemetry, not a ledger.

mod output;
pub use output::{encode_evidence, EvidenceStats, JsonEvidenceSink};
use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum UsageCompleteness {
    Known,
    Estimated,
    #[default]
    Unknown,
    Reconciled,
}

#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct TokenUsage {
    pub tokens: Option<u64>,
    pub completeness: UsageCompleteness,
}

impl TokenUsage {
    fn observed(value: Option<&serde_json::Value>) -> Self {
        match value.and_then(serde_json::Value::as_u64) {
            Some(tokens) => Self {
                tokens: Some(tokens),
                completeness: UsageCompleteness::Known,
            },
            None => Self::default(),
        }
    }
}

/// OpenAI input counts INCLUDE cache reads. Cache counts are subsets, never added to input.
/// Evidence uses explicit provider fields and preserves unknowns.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct UsageEvidence {
    pub input: TokenUsage,
    pub output: TokenUsage,
    pub cache_read: TokenUsage,
    pub cache_write: TokenUsage,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum UsageMapping {
    OpenAiChat,
    OpenAiResponses,
    Anthropic,
}

impl UsageEvidence {
    pub fn openai(raw: Option<&serde_json::Value>, mapping: UsageMapping) -> Self {
        Self::from_provider(raw, mapping)
    }

    pub fn from_provider(raw: Option<&serde_json::Value>, mapping: UsageMapping) -> Self {
        let Some(raw) = raw else {
            return Self::default();
        };
        let (input, output, details) = match mapping {
            UsageMapping::OpenAiChat => (
                "prompt_tokens",
                "completion_tokens",
                "prompt_tokens_details",
            ),
            UsageMapping::OpenAiResponses => {
                ("input_tokens", "output_tokens", "input_tokens_details")
            }
            UsageMapping::Anthropic => return Self::anthropic(raw),
        };
        let mut cache_read =
            TokenUsage::observed(raw.get(details).and_then(|v| v.get("cached_tokens")));
        if mapping == UsageMapping::OpenAiChat && cache_read.tokens.is_none() {
            cache_read = TokenUsage::observed(
                raw.pointer("/input_tokens_details/cached_tokens")
                    .filter(|count| count.is_u64())
                    .or_else(|| raw.get("prompt_cache_hit_tokens")),
            );
        }
        Self {
            input: TokenUsage::observed(raw.get(input)),
            output: TokenUsage::observed(raw.get(output)),
            cache_read,
            // These OpenAI contracts expose no cache-write token count.
            cache_write: TokenUsage::default(),
        }
    }

    fn anthropic(raw: &serde_json::Value) -> Self {
        let cache_read = TokenUsage::observed(raw.get("cache_read_input_tokens"));
        let cache_write = TokenUsage::observed(raw.get("cache_creation_input_tokens"));
        let input = raw
            .get("input_tokens")
            .and_then(serde_json::Value::as_u64)
            .and_then(|uncached| uncached.checked_add(cache_read.tokens?))
            .and_then(|partial| partial.checked_add(cache_write.tokens?));
        Self {
            input: input.map_or_else(TokenUsage::default, |tokens| TokenUsage {
                tokens: Some(tokens),
                completeness: UsageCompleteness::Known,
            }),
            output: TokenUsage::observed(raw.get("output_tokens")),
            cache_read,
            cache_write,
        }
    }
}

// Preserve the public evidence names while sharing the authoritative lifecycle fact types.
pub use pc_gateway_types::{ExecutionTerminal as Terminal, ModelSendState as Sending};

/// Facts observed on future drop; neither intent nor elapsed deadline proves its cause.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Interruption {
    CancellationRequested,
    DeadlineElapsed,
    FutureDropped,
}

/// The bounded client-facing model route, independent of the provider adapter.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ClientRoute {
    Chat,
    Responses,
    Messages,
}

impl ClientRoute {
    pub const ALL: [Self; 3] = [Self::Chat, Self::Responses, Self::Messages];

    pub const fn metric_label(self) -> &'static str {
        match self {
            Self::Chat => "chat_completions",
            Self::Responses => "responses",
            Self::Messages => "messages",
        }
    }
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct CallEvidence {
    pub call_id: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub route: Option<ClientRoute>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub session_fingerprint: Option<String>,
    /// Process-local keyed fingerprint of the bound request ID; absent without host correlation.
    pub request_id_fingerprint: Option<String>,
    /// Fingerprint of the actual transport URL. Never a URL, profile, model or credential.
    pub target_fingerprint: String,
    pub usage_mapping: Option<UsageMapping>,
    pub terminal: Terminal,
    pub sending: Sending,
    pub interruption: Option<Interruption>,
    pub attempts: u32,
    pub usage: UsageEvidence,
    pub upstream_status: Option<u16>,
    /// Elapsed from call start (monotonic milliseconds).
    pub duration_ms: u64,
    pub release_decision_ms: Option<u64>,
    pub release_authorized_ms: Option<u64>,
    /// Unavailable with the current fully buffered transport, including non-streaming Responses.
    pub upstream_ttft_ms: Option<u64>,
    /// Canonical tail classification of the inbound request, when the executor classified it.
    pub turn_kind: Option<pc_gateway_types::TurnKind>,
    /// No preparation occurred after a non-user replay miss or a decision to skip recall.
    #[serde(default)]
    pub prepare_skipped: bool,
    /// A host-marked internal request or a Gateway disambiguation call. Neither
    /// participates in preparation, injection, replay or conversation capture.
    #[serde(default)]
    pub internal: bool,
    /// With Core's permission, the response was handed to the client while it arrived. `terminal` and the
    /// release timestamps then describe the release record made after delivery, not a gate before it.
    #[serde(default)]
    pub early_release: bool,
    /// HTTP status Core returned when it rejected the context check.
    #[serde(default)]
    pub core_status: Option<u16>,
    /// Core's stable error code for the rejected check.
    #[serde(default)]
    pub core_error_code: Option<String>,
    /// Core's bounded reason code for the rejected check.
    #[serde(default)]
    pub core_reason: Option<String>,
}

#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum AttemptOutcome {
    #[default]
    PossiblySent,
    Delivered,
    UpstreamError,
    ConnectRefused,
    ConnectFailed,
    TlsUntrusted,
    TlsExpired,
    TlsHostname,
    TlsHandshake,
    ProxyFailed,

    RejectedLocally,
    LostAfterHandoff,
    TimeoutAwaitingResponse,
    BufferLimitExceeded,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct AttemptEvidence {
    pub call_id: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub route: Option<ClientRoute>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub session_fingerprint: Option<String>,
    pub attempt: u32,
    pub outcome: AttemptOutcome,
    /// Milliseconds from request-control creation to the executor's transport handoff.
    pub started_ms: u64,
    /// Executor handoff to transport result or future destruction, in milliseconds.
    pub duration_ms: u64,
    /// Optional observations from this attempt. Absent on older records.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub transport: Option<pc_gateway_types::TransportEvidence>,
    /// Serialized model payload size, excluding transport framing and headers.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub request_body_bytes: Option<u64>,
    /// Real HTTP status, including headers from an incomplete response.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub http_status: Option<u16>,
    /// Transport send start to the first nonempty model response chunk.
    /// Its origin differs from `started_ms`; adding them does not give an exact call-relative timestamp.
    pub response_first_byte_ms: Option<u64>,
    /// Same origin as `response_first_byte_ms`, to response EOF or the final WebSocket event.
    pub response_complete_ms: Option<u64>,
    pub upstream_status: Option<u16>,
    pub usage: UsageEvidence,
}

#[derive(Debug, Clone, Copy, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum DeliveryBoundary {
    FrameworkHandoff,
    /// First nonempty HTTP data frame polled by the framework; may contain only SSE control events.
    FirstBodyFrame,
    /// Framework polls the frame containing the first encoded byte of recognized model content.
    /// This is a local body observation, not socket writing, client receipt or provider TTFT.
    FirstModelContent,
    BodyCompleted,
    BodyDropped,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DeliveryEvidence {
    pub call_id: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub session_fingerprint: Option<String>,
    pub boundary: DeliveryBoundary,
    pub elapsed_ms: u64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(tag = "event", content = "evidence", rename_all = "snake_case")]
pub enum EvidenceEvent {
    Call(CallEvidence),
    Attempt(AttemptEvidence),
    Delivery(DeliveryEvidence),
}

/// Fixed stages of a managed call. Durations use a monotonic clock.
#[derive(Clone, Copy)]
pub enum CallStage {
    Classify,
    Disambiguation,
    Enrich,
    Prepare,
    BeforeSend,
    BeforeRelease,
    Upstream(u32),
}

#[derive(Clone, Copy)]
pub enum PrepareResult {
    Replay,
    Prepared,
    Skipped,
    Failed,
    Empty,
}

#[derive(Clone, Copy)]
pub enum RecallRewriteResult {
    Rewritten,
    Unchanged,
    Skipped,
    InvalidResponse,
    Fallback,
}

#[derive(Clone, Copy)]
pub enum RecallQueryPath {
    Skip,
    Original,
    Rewritten,
    Replay,
    Bypass,
    Interrupted,
}

impl RecallQueryPath {
    pub const ALL: [Self; 6] = [
        Self::Skip,
        Self::Original,
        Self::Rewritten,
        Self::Replay,
        Self::Bypass,
        Self::Interrupted,
    ];

    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Skip => "skip",
            Self::Original => "original",
            Self::Rewritten => "rewritten",
            Self::Replay => "replay",
            Self::Bypass => "bypass",
            Self::Interrupted => "interrupted",
        }
    }
}

pub struct StageTimer<'a> {
    stage: CallStage,
    started: std::time::Instant,
    sink: &'a dyn EvidenceSink,
}

impl<'a> StageTimer<'a> {
    pub fn new(sink: &'a dyn EvidenceSink, stage: CallStage) -> Self {
        Self {
            stage,
            started: std::time::Instant::now(),
            sink,
        }
    }
}

impl Drop for StageTimer<'_> {
    fn drop(&mut self) {
        self.sink.record_stage(self.stage, self.started);
    }
}

/// Synchronous submissions MUST be bounded, nonblocking and non-I/O.
/// Use JsonEvidenceSink to isolate arbitrary I/O on a dedicated bounded worker.
pub trait EvidenceSink: Send + Sync {
    /// Whether an independent stream reached a model-level terminal event.
    fn record_protocol_completion(&self, _complete: bool) {}
    /// The model returned a final answer without an outstanding client tool call.
    fn record_turn_finished(&self) {}
    fn client_route(&self) -> Option<ClientRoute> {
        None
    }

    fn session_fingerprint(&self) -> Option<&str> {
        None
    }
    // Legacy test/demo diagnostics. Not exported by the production sink.
    fn record_attempt(&self, _attempt: u32) {}
    fn record_not_sent(&self, _attempt: u32, _reason: &str) {}
    fn record_call(&self, evidence: &CallEvidence);
    fn record_attempt_evidence(&self, _evidence: &AttemptEvidence) {}
    fn record_auxiliary_call(&self, evidence: &CallEvidence) {
        self.record_call(evidence);
    }
    fn record_auxiliary_attempt(&self, evidence: &AttemptEvidence) {
        self.record_attempt_evidence(evidence);
    }
    fn record_before_send_result(&self, _result: &'static str) {}

    fn record_transport_handoff(&self, _attempt: u32, _has_context: bool) {}

    fn record_recall_query(&self, _path: RecallQueryPath) {}
    fn record_recall_rewrite(&self, _result: RecallRewriteResult) {}
    fn record_rewritten_prepare(&self, _result: PrepareResult, _bytes: u64) {}
    fn record_delivery(&self, _evidence: &DeliveryEvidence) {}
    fn record_stage(&self, _stage: CallStage, _started: std::time::Instant) {}
    fn record_prepare(&self, _result: PrepareResult) {}
    fn record_context_refresh(&self) {}
    fn record_admission(&self, _contexts: usize, _bytes: u64) {}
    fn record_withhold(&self, _retryable: bool) {}
    fn record_core_block(&self) {}
    fn evidence_stats(&self) -> Option<EvidenceStats> {
        None
    }
}

#[derive(Debug, Default, Clone, Copy)]
pub struct NoopEvidenceSink;
impl EvidenceSink for NoopEvidenceSink {
    fn record_call(&self, _evidence: &CallEvidence) {}
}

/// Unbounded test/demo collector; never compose this into a production host.
#[derive(Debug, Default)]
pub struct BufferedEvidenceSink {
    attempts: std::sync::Mutex<Vec<u32>>,
    not_sent: std::sync::Mutex<Vec<(u32, String)>>,
    calls: std::sync::Mutex<Vec<CallEvidence>>,
    events: std::sync::Mutex<Vec<EvidenceEvent>>,
}
impl BufferedEvidenceSink {
    pub fn new() -> Self {
        Self::default()
    }
    pub fn attempts(&self) -> Vec<u32> {
        self.attempts.lock().unwrap().clone()
    }
    pub fn not_sent(&self) -> Vec<(u32, String)> {
        self.not_sent.lock().unwrap().clone()
    }
    pub fn calls(&self) -> Vec<CallEvidence> {
        self.calls.lock().unwrap().clone()
    }
    pub fn events(&self) -> Vec<EvidenceEvent> {
        self.events.lock().unwrap().clone()
    }
}
impl EvidenceSink for BufferedEvidenceSink {
    fn record_attempt(&self, attempt: u32) {
        self.attempts.lock().unwrap().push(attempt);
    }
    fn record_not_sent(&self, attempt: u32, reason: &str) {
        self.not_sent
            .lock()
            .unwrap()
            .push((attempt, reason.to_owned()));
    }
    fn record_call(&self, evidence: &CallEvidence) {
        self.calls.lock().unwrap().push(evidence.clone());
        self.events
            .lock()
            .unwrap()
            .push(EvidenceEvent::Call(evidence.clone()));
    }
    fn record_attempt_evidence(&self, evidence: &AttemptEvidence) {
        self.events
            .lock()
            .unwrap()
            .push(EvidenceEvent::Attempt(evidence.clone()));
    }
    fn record_delivery(&self, evidence: &DeliveryEvidence) {
        self.events
            .lock()
            .unwrap()
            .push(EvidenceEvent::Delivery(evidence.clone()));
    }
}

/// Keyed, process-local correlation avoids exporting arbitrary host strings or URLs.
/// Not a durable identity or cryptographic anonymization guarantee.
pub fn fingerprint(value: &str) -> String {
    use std::hash::{BuildHasher, Hasher};
    static KEY: std::sync::OnceLock<std::collections::hash_map::RandomState> =
        std::sync::OnceLock::new();
    let mut hasher = KEY.get_or_init(Default::default).build_hasher();
    hasher.write(value.as_bytes());
    format!("{:016x}", hasher.finish())
}

pub fn new_call_id() -> String {
    use std::sync::atomic::{AtomicU64, Ordering};
    static SEQUENCE: AtomicU64 = AtomicU64::new(0);
    static INSTANCE: std::sync::OnceLock<String> = std::sync::OnceLock::new();
    let instance = INSTANCE.get_or_init(|| fingerprint("gateway-evidence-instance"));
    format!(
        "{instance}-{:016x}",
        SEQUENCE.fetch_add(1, Ordering::Relaxed)
    )
}
