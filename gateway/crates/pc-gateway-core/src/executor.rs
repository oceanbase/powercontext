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

//! Execute one model call with optional stateless privacy content scans.
//! Final non-recall input is inspected before preparation. Core checks its
//! rendered recall block; Gateway then injects it verbatim without another scan.
//! Only enforcing mode scans model output. No content-check result is a permit.

use crate::capture::{CaptureQueue, CaptureStats, PendingTurn};
use crate::disambiguation::{
    auxiliary_request, parse_decision, references_provider_history, RecallDecision,
};
use crate::evidence::CallRecorder;
use crate::lifecycle::Execution;
use crate::prefix_store::{PrefixBudget, PrefixEntry, PrefixStore};
use crate::replay_cache::{message_anchor, PreparedBlock, ReplayCache};
use crate::transcript::turn_transcript;
use crate::turn::{TurnCounterSnapshot, TurnCounters};
use crate::turn_message::{is_text_part, last_user_index, text_part};

use crate::{GateClient, GateError};
use crate::{LifecycleStopReason, ModelSendState, RequestControl};
use pc_gateway_evidence::{
    AttemptEvidence, CallEvidence, CallStage, ClientRoute, EvidenceSink, PrepareResult,
    RecallQueryPath, RecallRewriteResult, StageTimer, UsageMapping,
};
use pc_gateway_protocol::{turn_kind, CanonicalRequest, RenderedPayload, WireRenderer};
use pc_gateway_transport::{
    ModelSend, RawResponse, SendIndeterminateReason, SendOutcome, Transport,
};
use pc_gateway_types::{
    CheckDecision, CheckPhase, ContextCheckRequest, ContextCheckResult, ModelJsonPayload,
    PrepareContextRequest, ProtectionMode, TurnKind,
};
use std::collections::BTreeMap;
use std::num::NonZeroU32;
use std::sync::{
    atomic::{AtomicBool, Ordering},
    Arc, Mutex,
};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

/// 宿主交给执行器的完整输入。
pub struct ManagedCall {
    pub scope_id: String,
    pub target_profile: String,
    pub request: CanonicalRequest,
    /// Provider URL selected from the configured Gateway channel.
    pub target_url: String,
    /// A subscription credential may only accompany its own approved destination.
    pub credential_target: Option<String>,
    pub headers: Vec<(String, String)>,
    pub inject_context: bool,
    /// 注入时同时请求代码证据（默认关）。
    pub include_code: bool,
    /// 宿主提供的可信会话 ID，用于准备结果重放和沉淀。
    pub conversation_id: Option<String>,
    /// 沉淀时保留本回合的上游请求与响应输出，供 Core 复用前缀缓存抽取记忆（#2413，默认关）。
    pub capture_prefix: bool,
    pub sediment: bool,
    /// The host marked this request as a non-turn (`X-PowerContext-Turn: internal`).
    pub internal: bool,
    /// Optional live delivery for routes with no required output scan.
    pub live: Option<pc_gateway_transport::LiveOutput>,
}

/// 执行结果。
#[derive(Debug)]
pub enum ManagedOutcome {
    Released {
        status: u16,
        content_type: String,
        body: bytes::Bytes,
    },
    Blocked {
        reason_codes: Vec<String>,
    },
    Withheld {
        reason_codes: Vec<String>,
    },
    SendIndeterminate,
    NotSent {
        attempts: u32,
    },
    GatePaused(String),
    /// Core rejected the check with a request-level 400/422; retrying cannot succeed.
    GateRejected {
        status: u16,
        code: Option<String>,
        reason_codes: Vec<String>,
    },
    /// Local work stopped; sending facts do not imply remote rollback or permission to retry.
    Stopped {
        reason: LifecycleStopReason,
        model_send: ModelSendState,
    },
}

impl ManagedOutcome {
    fn withheld(reason_codes: Vec<String>) -> Self {
        Self::Withheld { reason_codes }
    }

    /// One terminal interpretation shared by lifecycle snapshots and evidence.
    pub(crate) fn terminal(&self) -> crate::ExecutionTerminal {
        use crate::ExecutionTerminal;
        match self {
            Self::Released { .. } => ExecutionTerminal::Released,
            Self::Blocked { .. } => ExecutionTerminal::Blocked,
            Self::Withheld { .. } => ExecutionTerminal::Withheld,
            Self::SendIndeterminate => ExecutionTerminal::SendIndeterminate,
            Self::NotSent { .. } => ExecutionTerminal::NotSent,
            Self::GatePaused(_) => ExecutionTerminal::GatePaused,
            Self::GateRejected { .. } => ExecutionTerminal::GateRejected,
            Self::Stopped { reason, .. } => ExecutionTerminal::Stopped(*reason),
        }
    }
}

struct RecallPolicy<'a> {
    kind: TurnKind,
    query_evidence: Option<&'a dyn EvidenceSink>,
}

impl Drop for RecallPolicy<'_> {
    fn drop(&mut self) {
        self.record_query(RecallQueryPath::Interrupted);
    }
}

struct AuxiliaryEvidence<'a>(&'a dyn EvidenceSink);

impl EvidenceSink for AuxiliaryEvidence<'_> {
    fn client_route(&self) -> Option<ClientRoute> {
        self.0.client_route()
    }

    fn record_call(&self, evidence: &CallEvidence) {
        self.0.record_auxiliary_call(evidence);
    }

    fn record_attempt_evidence(&self, evidence: &AttemptEvidence) {
        self.0.record_auxiliary_attempt(evidence);
    }
}

enum CallPurpose<'a> {
    Turn {
        replay_identity: Option<&'a str>,
        guidance_anchor: Option<u64>,
    },
    Disambiguation,
}

impl RecallPolicy<'_> {
    fn record_query(&mut self, path: RecallQueryPath) {
        if let Some(evidence) = self.query_evidence.take() {
            evidence.record_recall_query(path);
        }
    }

    fn allows_prepare(&self) -> bool {
        self.kind == TurnKind::UserTurn
    }
}

pub struct Executor<G, T> {
    gate: Arc<G>,
    protection_mode: ProtectionMode,
    captures: CaptureQueue,
    prepare_backoff: Mutex<Option<tokio::time::Instant>>,
    transport: T,
    max_attempts: NonZeroU32,
    model_admission: ModelAdmission,
    handoff: Mutex<()>,
    /// 会话内按消息锚点重放的准备结果（RFC 2199）。
    replays: ReplayCache,
    max_input_bytes: usize,
    source_tokens: usize,
    capture_batch: Option<usize>,
    prefixes: Arc<PrefixStore>,
    turn_counters: TurnCounters,
    context_disambiguation: bool,
}

/// One-way admission closure, also usable by a process signal handler. Closing
/// only stores an atomic flag; it does not cancel already committed attempts.
#[derive(Clone)]
pub struct ModelAdmission(Arc<AtomicBool>);

impl Default for ModelAdmission {
    fn default() -> Self {
        Self(Arc::new(AtomicBool::new(true)))
    }
}

impl ModelAdmission {
    pub fn close(&self) {
        self.0.store(false, Ordering::SeqCst);
    }

    fn is_open(&self) -> bool {
        self.0.load(Ordering::SeqCst)
    }
}

impl<G, T> Executor<G, T>
where
    G: GateClient + 'static,
    T: Transport,
{
    pub fn new(gate: G, transport: T, max_attempts: NonZeroU32) -> Self {
        Self {
            gate: Arc::new(gate),
            protection_mode: ProtectionMode::Enforcing,
            captures: CaptureQueue::default(),
            prepare_backoff: Mutex::new(None),
            transport,
            max_attempts,
            model_admission: ModelAdmission::default(),
            handoff: Mutex::new(()),
            replays: ReplayCache::default(),
            max_input_bytes: pc_gateway_types::CONTEXT_CHECK_BODY_LIMIT,
            source_tokens: crate::transcript::MAX_SOURCE_TOKENS,
            capture_batch: Some(128),
            prefixes: Arc::default(),
            turn_counters: TurnCounters::default(),
            context_disambiguation: false,
        }
    }

    /// Apply the trusted deployment mode discovered at startup. The default is enforcing.
    pub fn with_protection_mode(mut self, mode: ProtectionMode) -> Self {
        self.protection_mode = mode;
        self
    }

    pub fn independent(&self) -> bool {
        self.protection_mode == ProtectionMode::Disabled
    }

    pub fn with_prefix_budget(mut self, budget: PrefixBudget) -> Self {
        self.prefixes = Arc::new(budget.channel_prefixes());
        self
    }

    pub fn with_memory_budget(mut self, budget: Arc<crate::SharedMemoryBudget>) -> Self {
        self.prefixes = Arc::new(budget.channel_prefixes());
        self.captures.budget = Some(budget);
        self
    }

    /// Keep optional guidance omitted for the lifetime of the original turn snapshot.
    pub fn omit_turn_guidance(
        &self,
        scope: &str,
        id: &str,
        anchor: u64,
        model: &str,
        exceeds: bool,
    ) -> bool {
        self.replays
            .omit_guidance(scope, id, anchor, model, exceeds)
    }

    pub fn capture_stats(&self) -> CaptureStats {
        self.captures.snapshot()
    }

    pub async fn drain_captures(&self) {
        self.captures.drain().await;
    }

    pub fn with_model_admission(mut self, admission: ModelAdmission) -> Self {
        self.model_admission = admission;
        self
    }

    pub fn close_model_admission(&self) {
        self.model_admission.close();
        // Synchronize with any attempt already committing its handoff, before
        // the service inspects sending facts to stop unsent calls.
        drop(
            self.handoff
                .lock()
                .unwrap_or_else(|error| error.into_inner()),
        );
    }

    pub fn model_admission(&self) -> ModelAdmission {
        self.model_admission.clone()
    }

    fn attempt_checkpoint(&self, execution: &Execution) -> Result<(), ManagedOutcome> {
        execution.checkpoint()?;
        if !self.model_admission.is_open() {
            execution
                .lifecycle()
                .cancellation()
                .cancel_with(LifecycleStopReason::GatewayShutdown);
            execution.checkpoint()?;
        }
        Ok(())
    }

    fn record_before_send_result(
        evidence: &dyn EvidenceSink,
        result: &Result<pc_gateway_types::ContextCheckResult, GateError>,
    ) {
        let result = match result.as_ref().map(|response| &response.decision) {
            Ok(CheckDecision::Allow) => "allow",
            Ok(CheckDecision::Block) => "block",
            Ok(CheckDecision::Withhold) => "withhold",
            Err(_) => "error",
        };
        evidence.record_before_send_result(result);
    }

    /// Commit handoff under the same lock used to close admission. Constructing the
    /// transport future is the public transport boundary; no async wait holds the lock.
    async fn send_attempt(
        &self,
        send: ModelSend,
        has_context: bool,
        requested_chat_choices: Option<u64>,
        continuation: Option<pc_gateway_transport::Continuation>,
        execution: &mut Execution,
        recording: &mut CallRecorder<'_>,
    ) -> Result<SendOutcome, ManagedOutcome> {
        let evidence = recording.sink();
        let timer;
        let work = {
            let _handoff = self
                .handoff
                .lock()
                .unwrap_or_else(|error| error.into_inner());
            execution.checkpoint()?;
            // This atomic read commits an attempt relative to signal closure.
            if !self.model_admission.is_open() {
                execution
                    .lifecycle()
                    .cancellation()
                    .cancel_with(LifecycleStopReason::GatewayShutdown);
                execution.checkpoint()?;
            }
            recording.set_target(&send.target_url);
            let (attempt, transport_observation) = recording.begin_attempt();
            transport_observation.requested_chat_choices = requested_chat_choices;
            transport_observation.continuation = continuation;
            timer = StageTimer::new(evidence, CallStage::Upstream(attempt));
            execution.model_send(ModelSendState::PossiblySent);
            evidence.record_transport_handoff(attempt, has_context);
            self.transport.send_observed(send, transport_observation)
        };
        let result = work.await;
        drop(timer);
        Ok(result)
    }

    /// Set the deployment input budget. Managed calls also enforce the Core parser limit.
    pub fn with_input_limit(mut self, limit: usize) -> Self {
        self.max_input_bytes = limit;
        self
    }

    /// 一段沉淀 Source 的估算 token 上限，取自 Core 生效的 Atomic Memory 输入上限（见
    /// [`crate::source_token_limit`]）。
    pub fn with_source_token_limit(mut self, limit: usize) -> Self {
        self.source_tokens = limit;
        self
    }

    /// 一次批量沉淀最多接受的 Source 数，取自 Core 的能力报告。`None` 表示 Core 不提供批量沉淀：回合不沉淀，
    /// 因为逐段写入可能只存下一个回合的一部分。
    pub fn with_capture_batch_limit(mut self, limit: Option<usize>) -> Self {
        self.capture_batch = limit;
        self
    }

    /// 进程内累计的回合类型判定与跳过准备次数。
    pub fn turn_counters(&self) -> TurnCounterSnapshot {
        self.turn_counters.snapshot()
    }

    pub fn with_context_disambiguation(mut self, enabled: bool) -> Self {
        self.context_disambiguation = enabled;
        self
    }

    pub async fn run<R: WireRenderer>(
        &self,
        control: RequestControl,
        call: ManagedCall,
        renderer: &R,
        evidence: &dyn EvidenceSink,
    ) -> ManagedOutcome {
        self.run_with_replay_identity(control, call, renderer, evidence, None)
            .await
    }

    /// A fallback identity groups preparation and capture, never prefix extraction.
    pub async fn run_with_replay_identity<R: WireRenderer>(
        &self,
        control: RequestControl,
        call: ManagedCall,
        renderer: &R,
        evidence: &dyn EvidenceSink,
        replay_identity: Option<&str>,
    ) -> ManagedOutcome {
        self.run_with_turn_replay(control, call, renderer, evidence, replay_identity, None)
            .await
    }

    /// Track guidance across tool branches even when context injection is disabled or omitted.
    /// When supplied, the anchor must come from the guided request before any omission.
    pub async fn run_with_turn_replay<R: WireRenderer>(
        &self,
        control: RequestControl,
        call: ManagedCall,
        renderer: &R,
        evidence: &dyn EvidenceSink,
        replay_identity: Option<&str>,
        guidance_anchor: Option<u64>,
    ) -> ManagedOutcome {
        self.run_call(
            control,
            call,
            renderer,
            evidence,
            CallPurpose::Turn {
                replay_identity,
                guidance_anchor,
            },
        )
        .await
    }

    async fn run_call<R: WireRenderer>(
        &self,
        control: RequestControl,
        call: ManagedCall,
        renderer: &R,
        evidence: &dyn EvidenceSink,
        purpose: CallPurpose<'_>,
    ) -> ManagedOutcome {
        let mut recording = CallRecorder::new(
            evidence,
            control.observation(),
            control.cancellation(),
            "no-upstream-send",
            match renderer.message_list_key() {
                "input" => Some(UsageMapping::OpenAiResponses),
                "messages" => Some(UsageMapping::OpenAiChat),
                _ => None,
            },
            call.internal,
        );
        let mut execution = control.start();
        let lifecycle = execution.lifecycle();
        let outcome = match lifecycle
            .run(self.execute(
                call,
                renderer,
                evidence,
                &mut execution,
                &mut recording,
                purpose,
            ))
            .await
        {
            Ok(outcome) => outcome,
            Err(reason) => ManagedOutcome::Stopped {
                reason,
                model_send: lifecycle.observation().snapshot().model_send,
            },
        };
        if matches!(outcome, ManagedOutcome::Withheld { .. }) {
            evidence.record_withhold(false);
        }
        recording.finish(&outcome);
        execution.finish(&outcome);
        outcome
    }

    async fn execute<R: WireRenderer>(
        &self,
        call: ManagedCall,
        renderer: &R,
        evidence: &dyn EvidenceSink,
        execution: &mut Execution,
        recording: &mut CallRecorder<'_>,
        purpose: CallPurpose<'_>,
    ) -> ManagedOutcome {
        if let Err(stop) = self.attempt_checkpoint(execution) {
            return stop;
        }
        let mut call = call;
        // Only the original conversation belongs in a captured Source.
        let pristine_request = call.request.clone();
        // 回合类型只由原始请求尾部决定；在重放与准备之前判定一次，供证据、计数与召回决策共用。
        let kind = turn_kind(&pristine_request, renderer.message_list_key());
        let (replay_identity, guidance_anchor, max_attempts) = match purpose {
            CallPurpose::Turn {
                replay_identity,
                guidance_anchor,
            } => {
                recording.turn_kind(kind);
                self.turn_counters.record(kind);
                tracing::debug!(turn_kind = kind.as_str(), "gateway request turn classified");
                (replay_identity, guidance_anchor, self.max_attempts.get())
            }
            CallPurpose::Disambiguation => (None, None, 1),
        };

        let conversation = call.conversation_id.clone();
        let identity = conversation.as_deref().or(replay_identity);
        let turn = identity.and_then(|id| {
            let anchor = match guidance_anchor {
                Some(anchor) => anchor,
                None if call.inject_context => message_anchor(&pristine_request)?,
                None => return None,
            };
            Some((id, anchor))
        });
        let replay = turn.filter(|_| call.inject_context);

        let independent = self.independent();
        if call.target_url.is_empty()
            || call
                .credential_target
                .as_ref()
                .is_some_and(|url| url != &call.target_url)
        {
            return ManagedOutcome::GatePaused("invalid_gateway_target".into());
        }
        // All guidance and provider transformations are rendered before any recall or
        // its external model work. After checking, only fixed recall insertion occurs.
        let mut payload = match renderer.render(&call.request, None) {
            Ok(payload) => payload,
            Err(error) => {
                return ManagedOutcome::Blocked {
                    reason_codes: vec![format!("render_failed:{error}")],
                }
            }
        };
        if let Err(stop) = execution.checkpoint() {
            return stop;
        }
        if payload.bytes.len() > self.max_input_bytes
            || (self.protection_mode == ProtectionMode::Enforcing
                && payload.bytes.len() > pc_gateway_types::CONTEXT_CHECK_BODY_LIMIT)
        {
            return ManagedOutcome::Blocked {
                reason_codes: vec!["request_payload_too_large".into()],
            };
        }
        // A sibling can finish while this input is being scanned. Keep the turn
        // active without locking preparation or reading recall until after the scan.
        let mut branch = turn.map(|(id, anchor)| {
            self.replays.branch(
                &call.scope_id,
                id,
                anchor,
                (kind == TurnKind::ToolContinuation).then_some(&pristine_request),
                call.live
                    .as_ref()
                    .map(|live| (live.progress(), execution.lifecycle().observation())),
            )
        });
        if self.protection_mode != ProtectionMode::Disabled {
            let body = match String::from_utf8(payload.bytes.to_vec()) {
                Ok(body) => body,
                Err(_) => {
                    return ManagedOutcome::Blocked {
                        reason_codes: vec!["invalid_payload_encoding".into()],
                    }
                }
            };
            let checked = {
                let _timer = StageTimer::new(evidence, CallStage::BeforeSend);
                self.gate
                    .check(ContextCheckRequest::BeforeSend {
                        scope_id: call.scope_id.clone(),
                        protocol: renderer.check_protocol().into(),
                        payload: ModelJsonPayload::new(
                            content_headers(&call.headers, payload.content_type),
                            body,
                        ),
                    })
                    .await
            };
            Self::record_before_send_result(evidence, &checked);
            if let Err(stop) = execution.checkpoint() {
                return stop;
            }
            if self.protection_mode == ProtectionMode::Enforcing {
                match checked {
                    Err(error) => {
                        return check_outcome(error, recording, "before_send", &call.target_profile)
                    }
                    Ok(result) => match result.decision {
                        CheckDecision::Allow => {
                            if let Err(outcome) = validate_allow(&result, CheckPhase::BeforeSend) {
                                return outcome;
                            }
                        }
                        CheckDecision::Block => {
                            evidence.record_core_block();
                            return ManagedOutcome::Blocked {
                                reason_codes: result.reason_codes,
                            };
                        }
                        CheckDecision::Withhold => {
                            return ManagedOutcome::withheld(result.reason_codes)
                        }
                    },
                }
            } else if checked.is_err() {
                tracing::warn!("input privacy observation failed; continuing in observation mode");
            }
        }

        let mut recall = RecallPolicy {
            kind,
            query_evidence: (self.context_disambiguation
                && matches!(purpose, CallPurpose::Turn { .. })
                && kind == TurnKind::UserTurn
                && !call.internal)
                .then_some(evidence),
        };
        let list_key = renderer.message_list_key();

        let enrich = StageTimer::new(evidence, CallStage::Enrich);
        let mut has_context = false;
        if call.inject_context {
            let _preparing = match &branch {
                Some(branch) => Some(branch.preparing.lock().await),
                None => None,
            };
            if let Some(prepared) = self
                .enrich(&call, &mut recall, replay, renderer, recording, execution)
                .await
            {
                let original = payload.bytes.clone();
                if let Err(outcome) =
                    inject_payload(&mut payload, &pristine_request, list_key, &prepared.block)
                {
                    return outcome;
                }
                if payload.bytes.len() > self.max_input_bytes {
                    // Preserve every byte of the client request when optional recall will not fit.
                    payload.bytes = original;
                    if let Some((id, anchor)) = replay {
                        self.replays.omit(&call.scope_id, id, anchor);
                    }
                } else {
                    has_context = payload.bytes != original;
                    if has_context {
                        evidence.record_injection(1, prepared.block.len() as u64);
                    }
                }
            }
        } else {
            recall.record_query(RecallQueryPath::Bypass);
            evidence.record_prepare(PrepareResult::Skipped);
        }
        drop(enrich);
        if let Err(stop) = execution.checkpoint() {
            return stop;
        }
        let capture = (independent && call.sediment && !call.internal)
            .then(|| self.captures.order(&call, replay_identity));
        let live = call
            .live
            .take()
            .filter(|_| call.request.stream && self.protection_mode != ProtectionMode::Enforcing)
            .map(|live| {
                if let Some(order) = capture.clone() {
                    live.with_before_terminal(move || {
                        order.reserve();
                    })
                } else {
                    live
                }
            });
        if let Some(live) = &live {
            recording.live(live.progress());
        }
        let requested_choices = crate::transcript::requested_chat_choices(&call.request);
        let raw = {
            let mut attempt: u32 = 0;
            loop {
                if let Err(stop) = execution.checkpoint() {
                    return stop;
                }
                attempt += 1;
                evidence.record_attempt(attempt);

                let send = ModelSend {
                    live: live.clone(),
                    payload: payload.bytes.clone(),
                    target_url: call.target_url.clone(),
                    headers: call.headers.clone(),
                    stream: call.request.stream,
                };

                let outcome = match self
                    .send_attempt(
                        send,
                        has_context,
                        requested_choices,
                        (independent
                            && !call.internal
                            && list_key == "input"
                            && call.credential_target.is_some())
                        .then(|| pc_gateway_transport::Continuation {
                            scope_id: call.scope_id.clone(),
                            conversation_id: call.conversation_id.clone(),
                        }),
                        execution,
                        recording,
                    )
                    .await
                {
                    Ok(outcome) => outcome,
                    Err(stop) => return stop,
                };
                match outcome {
                    SendOutcome::Delivered(raw) => {
                        recording.received(&raw);
                        execution.model_send(ModelSendState::ResponseReceived);
                        break raw;
                    }
                    SendOutcome::IncompleteResponse {
                        reason,
                        status,
                        response_first_byte_ms,
                    } => {
                        recording.incomplete_response(&reason, status, response_first_byte_ms);
                        return indeterminate_outcome(reason);
                    }
                    SendOutcome::Indeterminate(reason) => {
                        recording.indeterminate(&reason);
                        return indeterminate_outcome(reason);
                    }
                    SendOutcome::NotSent(reason) => {
                        recording.not_sent(&reason);
                        execution.model_send(ModelSendState::DefinitelyNotSent);
                        evidence.record_not_sent(attempt, &reason.to_string());

                        if attempt >= max_attempts
                            || !matches!(
                                reason,
                                pc_gateway_transport::NotSentReason::ConnectRefused
                            )
                        {
                            return ManagedOutcome::NotSent { attempts: attempt };
                        }
                        if let Err(stop) = self.attempt_checkpoint(execution) {
                            return stop;
                        }
                    }
                }
            }
        };
        drop(live);
        // 释放阶段。
        if let Err(stop) = execution.checkpoint() {
            return stop;
        }
        let original_body = raw.body.clone();
        let raw = match restore_protocol_response(
            &call.request,
            renderer,
            raw,
            self.protection_mode != ProtectionMode::Enforcing,
        ) {
            Ok(raw) => raw,
            Err(outcome) => return outcome,
        };
        if independent {
            if (200..300).contains(&raw.status) {
                // Buffered subscription streams retain their original SSE for the client.
                let output = recording
                    .take_stream_projection()
                    .unwrap_or_else(|| raw.body.clone());
                let state = crate::transcript::response_state(
                    &output,
                    list_key,
                    requested_choices.unwrap_or(1),
                );
                if recording.stream_complete().is_none() {
                    evidence.record_protocol_completion(state.complete);
                    // A JSON fallback must be complete before ingress can synthesize [DONE].
                    // The model already received the request, so never retry it.
                    if list_key == "messages" && call.request.stream && !state.complete {
                        return ManagedOutcome::SendIndeterminate;
                    }
                }
                let terminal = recording.stream_terminal().unwrap_or(state.terminal)
                    && recording.stream_complete() != Some(false);
                if let Some(branch) = &mut branch {
                    if recording.stream_complete().unwrap_or(state.complete) {
                        let tools = recording.take_stream_tools();
                        branch.finish(terminal, if tools.is_empty() { state.tools } else { tools });
                    }
                }
                if terminal {
                    evidence.record_turn_finished();
                    if capture.is_some() && !state.terminal {
                        // A large response can have a verified terminal event without
                        // a retained transcript. End replay but never persist a fragment.
                        self.captures.skip();
                    } else if let Some(order) = capture {
                        let call_id = execution.lifecycle().observation().call_id().to_owned();
                        call.request = pristine_request;
                        // No credentials or model delivery handles in the background queue.
                        call.headers.retain(|(key, _)| {
                            key.eq_ignore_ascii_case(crate::UPSTREAM_SESSION_HEADER)
                        });
                        let pending = PendingTurn {
                            call,
                            call_id,
                            list_key,
                            sent: payload.bytes,
                            output,
                            source_tokens: self.source_tokens,
                            batch_size: self.capture_batch,
                        };
                        self.captures.submit(
                            order,
                            pending,
                            self.gate.clone(),
                            self.prefixes.clone(),
                        );
                    }
                }
            }
            recording.response_ready();
            return ManagedOutcome::Released {
                status: raw.status,
                content_type: raw.content_type,
                body: raw.body,
            };
        };
        let release_body = match std::str::from_utf8(&raw.body) {
            Ok(text) => text.to_owned(),
            Err(_) if self.protection_mode != ProtectionMode::Enforcing => {
                // Unparseable provider errors retain their original bytes and status;
                // they cannot supply a conversation transcript or extraction prefix.
                if let Err(stop) = execution.checkpoint() {
                    return stop;
                }
                recording.response_ready();
                return ManagedOutcome::Released {
                    status: raw.status,
                    content_type: raw.content_type,
                    body: raw.body,
                };
            }
            Err(_) => return ManagedOutcome::withheld(vec!["invalid_response_encoding".into()]),
        };
        if self.protection_mode == ProtectionMode::Enforcing {
            // Preserve original provider evidence when restoring client identities.
            let mut bodies = Vec::new();
            if original_body != raw.body {
                match std::str::from_utf8(&original_body) {
                    Ok(text) => bodies.push(text.to_owned()),
                    Err(_) => {
                        return ManagedOutcome::withheld(vec!["invalid_response_encoding".into()])
                    }
                }
            }
            bodies.push(release_body.clone());
            for body in bodies {
                let checked = {
                    let _timer = StageTimer::new(evidence, CallStage::BeforeRelease);
                    self.gate
                        .check(ContextCheckRequest::BeforeRelease {
                            scope_id: call.scope_id.clone(),
                            protocol: renderer.check_protocol().into(),
                            payload: ModelJsonPayload::new(
                                BTreeMap::from([("content-type".into(), raw.content_type.clone())]),
                                body,
                            ),
                            upstream_payload: raw.upstream_payload.clone(),
                            completion: pc_gateway_types::CONTEXT_CHECK_COMPLETION.into(),
                        })
                        .await
                };
                recording.release_decision();
                if let Err(stop) = execution.checkpoint() {
                    return stop;
                }
                match checked {
                    Err(error) => {
                        if let rejected @ ManagedOutcome::GateRejected { .. } =
                            check_outcome(error, recording, "before_release", &call.target_profile)
                        {
                            return rejected;
                        }
                        return ManagedOutcome::withheld(vec!["output_check_failed".into()]);
                    }
                    Ok(result) => match result.decision {
                        CheckDecision::Allow => {
                            if validate_allow(&result, CheckPhase::BeforeRelease).is_err() {
                                return ManagedOutcome::withheld(vec![
                                    "output_check_incomplete".into()
                                ]);
                            }
                        }
                        CheckDecision::Block => {
                            self.transport
                                .cancel(&ModelSend {
                                    live: None,
                                    payload: bytes::Bytes::new(),
                                    target_url: call.target_url.clone(),
                                    headers: call.headers.clone(),
                                    stream: call.request.stream,
                                })
                                .await;
                            return ManagedOutcome::Blocked {
                                reason_codes: result.reason_codes,
                            };
                        }
                        CheckDecision::Withhold => {
                            return ManagedOutcome::withheld(result.reason_codes)
                        }
                    },
                }
            }
        }

        if (200..300).contains(&raw.status) {
            let state = match recording.stream_complete() {
                Some(complete) => crate::transcript::ResponseState {
                    complete,
                    terminal: recording.stream_terminal().unwrap_or(false),
                    tools: recording.take_stream_tools(),
                },
                None => {
                    let state = crate::transcript::response_state(
                        &raw.body,
                        list_key,
                        requested_choices.unwrap_or(1),
                    );
                    evidence.record_protocol_completion(state.complete);
                    // Observation modes can receive JSON instead of the requested Chat stream.
                    if self.protection_mode != ProtectionMode::Enforcing
                        && list_key == "messages"
                        && call.request.stream
                        && !state.complete
                        && raw.content_type.split(';').next().is_some_and(|mime| {
                            mime.trim().eq_ignore_ascii_case("application/json")
                        })
                    {
                        return ManagedOutcome::SendIndeterminate;
                    }
                    state
                }
            };
            if state.complete {
                if let Some(branch) = &mut branch {
                    branch.finish(state.terminal, state.tools);
                }
                if state.terminal {
                    evidence.record_turn_finished();
                }
            }
        }
        // 同一回合的不同终止记录各自沉淀；工具循环的中间响应不沉淀。
        // 记录取自注入前的请求，不含准备结果（防止旧记忆被当成新用户证据）。
        let transcript = (call.sediment && (200..300).contains(&raw.status))
            .then(|| {
                turn_transcript(
                    &pristine_request,
                    &release_body,
                    &raw.content_type,
                    renderer.message_list_key(),
                    self.source_tokens,
                )
            })
            .flatten();
        // 一个回合的各段在一次批量请求里沉淀，Core 在一个事务内全部入库或都不入库。
        let batch = match (transcript, self.capture_batch) {
            (None, _) => None,
            (Some(_), None) => {
                evidence.record_not_sent(0, "sediment_failed:batch_unsupported");
                None
            }
            (Some(transcript), Some(limit)) if transcript.parts.len() > limit => {
                evidence.record_not_sent(0, "sediment_failed:too_many_parts");
                None
            }
            (Some(transcript), Some(_)) => Some(transcript),
        };
        if let Some(transcript) = batch {
            let digest = turn_digest(&call, &pristine_request)
                .unwrap_or_else(|| simple_digest(execution.lifecycle().observation().call_id()));
            let prefix = crate::capture::keep_prefix(
                &self.prefixes,
                &call,
                &pristine_request,
                &payload.bytes,
                &release_body,
                renderer.message_list_key(),
            );
            let capture = crate::capture::batch(&call, digest, transcript, prefix);
            if let Err(stop) = execution.checkpoint() {
                return stop;
            }
            let captured = self.gate.capture(capture).await;
            if let Err(stop) = execution.checkpoint() {
                return stop;
            }
            match captured {
                Ok(_) => {}
                // Core 拒绝不可变 Source 的真实冲突，并保持整批原子性。
                Err(GateError::GateRejected(rejection)) if rejection.status == 409 => {
                    evidence.record_not_sent(0, "sediment_duplicate")
                }
                Err(_) => evidence.record_not_sent(0, "sediment_failed:gate_error"),
            }
        }
        if let Err(stop) = execution.checkpoint() {
            return stop;
        }
        recording.response_ready();
        ManagedOutcome::Released {
            status: raw.status,
            content_type: raw.content_type,
            body: raw.body,
        }
    }

    /// Core 凭句柄取回的前缀（同一 Scope、未过期）。
    pub fn prefix(&self, handle: &str, scope_id: &str) -> Option<std::sync::Arc<PrefixEntry>> {
        let entry = self.prefixes.get(handle, scope_id, now_ms());
        self.captures.prefix_lookup(entry.is_some());
        entry
    }

    /// Reuse the first successful preparation, including an explicit empty result.
    /// Only new user messages can start a query or trigger disambiguation.
    async fn enrich<R: WireRenderer>(
        &self,
        call: &ManagedCall,
        policy: &mut RecallPolicy<'_>,
        replay: Option<(&str, u64)>,
        renderer: &R,
        recording: &mut CallRecorder<'_>,
        execution: &Execution,
    ) -> Option<PreparedBlock> {
        let cached = replay.and_then(|(conversation, anchor)| {
            self.replays.get(&call.scope_id, conversation, anchor)
        });
        if cached.is_none() && !policy.allows_prepare() {
            self.turn_counters.record_skipped_prepare();
            recording.prepare_skipped();
            recording.sink().record_prepare(PrepareResult::Skipped);
            tracing::debug!(
                turn_kind = policy.kind.as_str(),
                "skipping prepare for a non-user turn without a replay entry"
            );
            return None;
        }

        if let Some(prepared) = cached {
            policy.record_query(RecallQueryPath::Replay);
            recording.sink().record_prepare(PrepareResult::Replay);
            return prepared;
        }
        let Some(original) = last_user_text(&call.request) else {
            policy.record_query(RecallQueryPath::Bypass);
            return None;
        };
        let decision = if self.context_disambiguation
            && policy.kind == TurnKind::UserTurn
            && !call.internal
            && !original.trim().is_empty()
            && !references_provider_history(&call.request, renderer.message_list_key())
        {
            self.disambiguate(call, renderer, recording.sink(), execution, &original)
                .await
        } else {
            None
        };
        if execution.checkpoint().is_err() {
            return None;
        }

        let prepared = match decision {
            Some(RecallDecision::Skip) => {
                policy.record_query(RecallQueryPath::Skip);
                self.turn_counters.record_skipped_prepare();
                recording.prepare_skipped();
                recording.sink().record_prepare(PrepareResult::Skipped);
                None
            }
            decision => {
                let query = match decision {
                    Some(RecallDecision::Search(query)) => query,
                    _ => original.clone(),
                };
                let rewritten = query != original;
                policy.record_query(if rewritten {
                    RecallQueryPath::Rewritten
                } else {
                    RecallQueryPath::Original
                });
                self.prepare_turn(call, query, rewritten, recording, execution)
                    .await?
            }
        };
        match replay {
            Some((conversation, anchor)) => {
                self.replays
                    .put_if_absent(&call.scope_id, conversation, anchor, prepared)
            }
            None => prepared,
        }
    }

    async fn disambiguate<R: WireRenderer>(
        &self,
        call: &ManagedCall,
        renderer: &R,
        evidence: &dyn EvidenceSink,
        execution: &Execution,
        original: &str,
    ) -> Option<RecallDecision> {
        let list_key = renderer.message_list_key();
        let auxiliary = ManagedCall {
            live: None,
            scope_id: call.scope_id.clone(),
            target_profile: call.target_profile.clone(),
            request: auxiliary_request(&call.request, list_key),
            target_url: call.target_url.clone(),
            credential_target: call.credential_target.clone(),
            headers: call.headers.clone(),
            inject_context: false,
            include_code: false,
            conversation_id: None,
            capture_prefix: false,
            sediment: false,
            internal: true,
        };
        let control = execution
            .lifecycle()
            .auxiliary_control(Duration::from_secs(8));
        // Both calls use the same gate and transport. Box the nested execution
        // so that an internal call can reuse the pipeline without a recursive future.
        let timer = StageTimer::new(evidence, CallStage::Disambiguation);
        let auxiliary_evidence = AuxiliaryEvidence(evidence);
        let (decision, result) = match Box::pin(self.run_call(
            control,
            auxiliary,
            renderer,
            &auxiliary_evidence,
            CallPurpose::Disambiguation,
        ))
        .await
        {
            ManagedOutcome::Released { status, body, .. } if (200..300).contains(&status) => {
                let decision = parse_decision(&body, list_key);
                let result = match &decision {
                    Some(RecallDecision::Search(query)) if query != original => {
                        RecallRewriteResult::Rewritten
                    }
                    Some(RecallDecision::Search(_)) => RecallRewriteResult::Unchanged,
                    Some(RecallDecision::Skip) => RecallRewriteResult::Skipped,
                    None => RecallRewriteResult::InvalidResponse,
                };
                (decision, result)
            }
            _ => (None, RecallRewriteResult::Fallback),
        };
        drop(timer);
        evidence.record_recall_rewrite(result);
        decision
    }

    async fn prepare_turn(
        &self,
        call: &ManagedCall,
        query: String,
        rewritten: bool,
        recording: &mut CallRecorder<'_>,
        execution: &Execution,
    ) -> Option<Option<PreparedBlock>> {
        let evidence = recording.sink();
        if execution.checkpoint().is_err() {
            return None;
        }
        if self.independent()
            && self
                .prepare_backoff
                .lock()
                .unwrap_or_else(|e| e.into_inner())
                .is_some_and(|until| tokio::time::Instant::now() < until)
        {
            recording.prepare_skipped();
            evidence.record_prepare(PrepareResult::Skipped);
            return None;
        }
        let timer = StageTimer::new(evidence, CallStage::Prepare);
        let prepared = self
            .gate
            .prepare(PrepareContextRequest {
                scope_id: call.scope_id.clone(),
                query,
                max_bytes: 8192,
                include_code: call.include_code,
                assembly: Some(pc_gateway_types::ContextAssembly::memory_only()),
            })
            .await;
        drop(timer);
        if execution.checkpoint().is_err() {
            return None;
        }
        let prepared = match prepared {
            Ok(p) => p,
            Err(error) => {
                if self.independent() {
                    match error {
                        GateError::GateUnavailable(_) => {
                            *self
                                .prepare_backoff
                                .lock()
                                .unwrap_or_else(|e| e.into_inner()) =
                                Some(tokio::time::Instant::now() + Duration::from_secs(2));
                        }
                        GateError::GateRejected(r) if matches!(r.status, 401 | 403 | 404) => {
                            // Denied retrieval must not retract history from other active turns.
                            self.prefixes.forget_scope(&call.scope_id);
                        }
                        _ => {}
                    }
                }
                evidence.record_prepare(PrepareResult::Failed);
                if rewritten {
                    evidence.record_rewritten_prepare(PrepareResult::Failed, 0);
                }
                recording.prepare_failed();
                tracing::warn!("prepare failed; injecting nothing");
                return None;
            }
        };

        let block = match (
            prepared.schema.as_str(),
            prepared.status.as_str(),
            prepared.content,
        ) {
            (pc_gateway_types::PREPARED_CONTEXT_SCHEMA, "ready", Some(block))
                if !block.trim().is_empty() && block.len() as u64 == prepared.content_bytes =>
            {
                Some(PreparedBlock { block })
            }
            (pc_gateway_types::PREPARED_CONTEXT_SCHEMA, "empty", None)
                if prepared.content_bytes == 0 =>
            {
                None
            }
            _ => {
                evidence.record_prepare(PrepareResult::Failed);
                if rewritten {
                    evidence.record_rewritten_prepare(PrepareResult::Failed, 0);
                }
                recording.prepare_failed();
                return None;
            }
        };
        let result = if block.is_some() {
            PrepareResult::Prepared
        } else {
            PrepareResult::Empty
        };
        evidence.record_prepare(result);
        if rewritten {
            let bytes = block.as_ref().map_or(0, |block| block.block.len() as u64);
            evidence.record_rewritten_prepare(result, bytes);
        }
        Some(block)
    }
}

fn restore_protocol_response<R: WireRenderer>(
    request: &CanonicalRequest,
    renderer: &R,
    mut raw: RawResponse,
    independent: bool,
) -> Result<RawResponse, ManagedOutcome> {
    if (200..300).contains(&raw.status) {
        raw.body = renderer
            .restore_response(request, raw.body)
            .ok_or_else(|| ManagedOutcome::Withheld {
                reason_codes: vec!["response_identity_unavailable".into()],
            })?;
    }
    if !independent && raw.body.len() > pc_gateway_types::CONTEXT_CHECK_BODY_LIMIT {
        return Err(indeterminate_outcome(
            SendIndeterminateReason::BufferLimitExceeded,
        ));
    }
    Ok(raw)
}

// Capacity failure withholds the incomplete body without clearing possible billing.
// Other uncertain sends keep their existing indeterminate terminal; none is retried.
fn indeterminate_outcome(reason: SendIndeterminateReason) -> ManagedOutcome {
    match reason {
        SendIndeterminateReason::BufferLimitExceeded => ManagedOutcome::Withheld {
            reason_codes: vec!["response_buffer_limit_exceeded".into()],
        },
        _ => ManagedOutcome::SendIndeterminate,
    }
}

fn content_headers(headers: &[(String, String)], content_type: &str) -> BTreeMap<String, String> {
    let mut out = BTreeMap::new();
    out.insert("content-type".to_string(), content_type.to_string());
    for (k, v) in headers {
        let lower = k.to_ascii_lowercase();
        // Core receives only headers that describe the model carrier. New
        // subscription authentication metadata stays on the upstream request.
        if matches!(
            lower.as_str(),
            "content-type" | "anthropic-version" | "anthropic-beta"
        ) {
            out.insert(lower, v.clone());
        }
    }
    out
}

/// Complete enforcing coverage belongs only to this content scan.
fn validate_allow(
    result: &ContextCheckResult,
    expected_phase: CheckPhase,
) -> Result<(), ManagedOutcome> {
    if result.schema != pc_gateway_types::CONTEXT_CHECK_SCHEMA {
        return Err(ManagedOutcome::GatePaused(
            "malformed_verdict: schema mismatch".into(),
        ));
    }
    if result.phase != expected_phase {
        return Err(ManagedOutcome::GatePaused(
            "malformed_verdict: phase mismatch".into(),
        ));
    }
    if result.mode != ProtectionMode::Enforcing || !result.coverage.complete {
        return Err(ManagedOutcome::GatePaused(
            "malformed_verdict: incomplete coverage on enforcing scan".into(),
        ));
    }
    Ok(())
}

/// Fixed logical text insertion into the provider carrier already scanned above.
/// No provider rendering or dynamic guidance is performed after this operation.
fn inject_payload(
    payload: &mut RenderedPayload,
    pristine: &CanonicalRequest,
    list_key: &str,
    block: &str,
) -> Result<(), ManagedOutcome> {
    let invalid = || ManagedOutcome::Blocked {
        reason_codes: vec!["invalid_injection_carrier".into()],
    };
    let Some(index) = last_user_index(pristine) else {
        return Ok(());
    };
    let mut body: serde_json::Value =
        serde_json::from_slice(&payload.bytes).map_err(|_| invalid())?;
    let message = body
        .get_mut(list_key)
        .and_then(serde_json::Value::as_array_mut)
        .and_then(|messages| messages.get_mut(index))
        .ok_or_else(invalid)?;
    if message.get("role").and_then(serde_json::Value::as_str) != Some("user") {
        return Err(invalid());
    }
    let content = message.get_mut("content").ok_or_else(invalid)?;
    if let Some(text) = content.as_str() {
        *content = serde_json::json!(format!("{block}\n\n{text}"));
    } else if let Some(parts) = content.as_array_mut() {
        let Some(part) = parts.iter_mut().find(|part| is_text_part(part)) else {
            return Ok(());
        };
        let text = part
            .get("text")
            .and_then(serde_json::Value::as_str)
            .ok_or_else(invalid)?;
        part["text"] = serde_json::json!(format!("{block}\n\n{text}"));
    } else {
        return Ok(());
    }
    payload.bytes = serde_json::to_vec(&body).map_err(|_| invalid())?.into();
    Ok(())
}

fn check_outcome(
    error: GateError,
    recording: &mut CallRecorder<'_>,
    phase: &str,
    target_profile: &str,
) -> ManagedOutcome {
    if let GateError::GateRejected(rejection) = &error {
        let request_rejection = rejection.core
            && rejection.reason.is_some()
            && crate::is_request_rejection(rejection.status);
        let auth_rejection = rejection.core && matches!(rejection.status, 401 | 403);
        if request_rejection || auth_rejection {
            recording.gate_rejected(rejection);
            if request_rejection {
                recording.sink().record_core_block();
            }
            let call_id = recording.call_id().to_owned();
            tracing::warn!(
                call_id,
                phase,
                target_profile,
                core_status = rejection.status,
                error_code = rejection.code.as_deref().unwrap_or(""),
                reason = rejection.reason.as_deref().unwrap_or(""),
                "Core rejected the context check"
            );
            if request_rejection {
                return ManagedOutcome::GateRejected {
                    status: rejection.status,
                    code: rejection.code.clone(),
                    reason_codes: rejection.reason_codes(),
                };
            }
        }
    }
    ManagedOutcome::GatePaused(classify_gate_error(error))
}

fn classify_gate_error(e: GateError) -> String {
    match e {
        GateError::GateUnavailable(_) => "gate_unavailable".into(),
        GateError::Malformed(_) => "malformed_gate_response".into(),
        GateError::GateRejected(rejection) => format!("gate rejected: HTTP {}", rejection.status),
    }
}

fn last_user_text(request: &CanonicalRequest) -> Option<String> {
    let i = last_user_index(request)?;
    match request.messages[i].content.as_slice() {
        [serde_json::Value::String(s)] => Some(s.clone()),
        // typed content parts：[{"type":"text"或"input_text","text":"..."},...] → 拼接 text 字段。
        // 这是 Chat 与 Responses 的合法形态；不处理会导致沉淀 user 为空 + 注入被跳过。
        parts if !parts.is_empty() => {
            let texts: Vec<_> = parts.iter().filter_map(text_part).collect();
            if texts.is_empty() {
                None
            } else {
                Some(texts.join("\n"))
            }
        }
        _ => None,
    }
}

/// 一个用户回合的稳定标识：Scope、可信会话 ID 与截至最后一条用户消息的注入前消息。同一回合的重试、重复或并发的
/// 终止请求得到同一个回合摘要；Source ID 另含规范化记录摘要。没有可信会话时返回 `None`：调用方退回到每次放行
/// 各自的标识。
fn turn_digest(call: &ManagedCall, pristine: &CanonicalRequest) -> Option<String> {
    let conversation = call.conversation_id.as_deref()?;
    let last_user = last_user_index(pristine)?;
    let messages = serde_json::to_string(&pristine.messages[..=last_user]).ok()?;
    Some(simple_digest(&format!(
        "{}\n{}\n{}\n{messages}",
        call.scope_id.len(),
        call.scope_id,
        conversation
    )))
}

pub(crate) fn simple_digest(input: &str) -> String {
    let mut hash: u64 = 0xcbf29ce484222325;
    for b in input.as_bytes() {
        hash ^= *b as u64;
        hash = hash.wrapping_mul(0x100000001b3);
    }
    format!("{hash:016x}")
}

pub(crate) fn now_ms() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis() as u64)
        .unwrap_or(0)
}

#[cfg(test)]
mod tests {
    use super::*;
    use pc_gateway_evidence::{fingerprint, BufferedEvidenceSink};
    use pc_gateway_transport::NotSentReason;
    use std::future::Future;
    use std::sync::atomic::AtomicUsize;
    use std::time::Duration;

    struct RejectingTransport(AtomicUsize);

    impl Transport for RejectingTransport {
        fn send<'a>(&'a self, _send: ModelSend) -> impl Future<Output = SendOutcome> + Send + 'a {
            self.0.fetch_add(1, Ordering::SeqCst);
            async { SendOutcome::NotSent(NotSentReason::ConnectRefused) }
        }

        async fn cancel(&self, _send: &ModelSend) {}
    }

    #[tokio::test]
    async fn shutdown_before_retry_handoff_keeps_the_last_attempt_destination() {
        let transport = RejectingTransport(AtomicUsize::new(0));
        let executor = Executor::new(
            crate::HttpGateClient::with_token("http://127.0.0.1:1", None),
            transport,
            NonZeroU32::new(2).unwrap(),
        );
        let evidence = BufferedEvidenceSink::new();
        let control =
            RequestControl::new(tokio::time::Instant::now() + Duration::from_secs(30), None);
        let mut recording = CallRecorder::new(
            &evidence,
            control.observation(),
            control.cancellation(),
            "no-upstream-send",
            None,
            false,
        );
        let mut execution = control.start();
        let send = |target: &str| ModelSend {
            live: None,
            payload: bytes::Bytes::from_static(b"request"),
            target_url: target.into(),
            headers: vec![],
            stream: false,
        };

        let first = executor
            .send_attempt(
                send("https://first.example/model"),
                false,
                None,
                None,
                &mut execution,
                &mut recording,
            )
            .await;
        assert!(matches!(
            first,
            Ok(SendOutcome::NotSent(NotSentReason::ConnectRefused))
        ));
        recording.not_sent(&NotSentReason::ConnectRefused);
        execution.model_send(ModelSendState::DefinitelyNotSent);

        executor.close_model_admission();
        let stopped = executor
            .send_attempt(
                send("https://unattempted.example/model"),
                false,
                None,
                None,
                &mut execution,
                &mut recording,
            )
            .await
            .unwrap_err();
        assert!(matches!(stopped, ManagedOutcome::Stopped { .. }));
        recording.finish(&stopped);
        execution.finish(&stopped);
        drop(recording);

        assert_eq!(executor.transport.0.load(Ordering::SeqCst), 1);
        let calls = evidence.calls();
        assert_eq!(calls[0].attempts, 1);
        assert_eq!(
            calls[0].target_fingerprint,
            fingerprint("https://first.example/model")
        );
    }
}
