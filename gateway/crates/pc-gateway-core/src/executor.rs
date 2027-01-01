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

//! 执行器核心：一次托管调用的状态机。
//!
//! Required mode binds Core approval to each actual destination and final payload.
//! Compatible mode retains explicitly configured URLs and the host-requested,
//! non-enforcing-only memory-free degradation path. Uncertain sends never retry.

use crate::capture::{CaptureQueue, CaptureStats, PendingTurn};
use crate::disambiguation::{
    auxiliary_request, parse_decision, references_provider_history, RecallDecision,
};
use crate::evidence::CallRecorder;
use crate::lifecycle::Execution;
use crate::prefix_store::{PrefixBudget, PrefixEntry, PrefixStore};
use crate::replay_cache::{
    fingerprint, message_anchor, ConstrainedRecovery, ManagedKey, ManagedPrepare, PreparedBlock,
    ReplayCache, TurnKey, MAX_REPLAY_MS,
};
use crate::transcript::turn_transcript;
use crate::turn::{TurnCounterSnapshot, TurnCounters};
use crate::turn_message::{is_text_part, last_user_index, text_part};

/// Core 的 before_send 在复用证明的依赖已变化或证明已失效时给出的 withhold 原因。
const CONTEXT_REFRESH_REQUIRED: &str = "context-refresh-required";
use crate::{GateClient, GateError};
use crate::{LifecycleStopReason, ModelSendState, RequestControl};
use pc_gateway_evidence::{
    AttemptEvidence, CallEvidence, CallStage, ClientRoute, EvidenceSink, PrepareResult,
    RecallQueryPath, RecallRewriteResult, StageTimer, UsageMapping,
};
use pc_gateway_protocol::{
    turn_kind, CanonicalRequest, RenderError, RenderedPayload, WireRenderer,
};
use pc_gateway_transport::{
    AdmittedSend, RawResponse, SendIndeterminateReason, SendOutcome, Transport,
};
use pc_gateway_types::{
    parse_rfc3339_ms, CheckDecision, CheckPhase, ContextCheckRequest, ContextCheckResult,
    ModelJsonPayload, ModelJsonTextLocation, PrepareContextRequest, PreparedContextLocation,
    TurnKind,
};
use std::collections::BTreeMap;
use std::num::NonZeroU32;
use std::sync::{
    atomic::{AtomicBool, Ordering},
    Arc, Mutex,
};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum DegradePolicy {
    #[default]
    Pause,
    PassthroughWithoutMemory,
}

/// 宿主交给执行器的完整输入。
pub struct ManagedCall {
    pub scope_id: String,
    pub target_profile: String,
    pub request: CanonicalRequest,
    pub target_protocol: String,
    /// The configured local target for independent execution and compatible
    /// unbound calls. A managed Core-approved endpoint always takes precedence.
    pub target_url: String,
    /// A subscription credential may only accompany its own approved destination.
    pub credential_target: Option<String>,
    pub headers: Vec<(String, String)>,
    pub degrade_policy: DegradePolicy,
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
    pub prepared_contexts: Vec<PreparedContextLocation>,
    pub epoch: Option<crate::EpochGuard>,
    /// 调用方能在响应到达时接收它的出口。只有 Core 对这次请求许可提前交付时才会用到；用到时，返回的
    /// [`ManagedOutcome`] 说明放行记录与沉淀的结果，响应正文已经从这个出口交付。
    pub live: Option<pc_gateway_transport::LiveOutput>,
}

/// 执行结果。
#[derive(Debug)]
pub enum ManagedOutcome {
    Released {
        binding: Option<String>,
        status: u16,
        content_type: String,
        body: bytes::Bytes,
    },
    Blocked {
        reason_codes: Vec<String>,
    },
    Withheld {
        reason_codes: Vec<String>,
        /// Whether refreshing context can recover this outcome.
        retryable: bool,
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
    Degraded {
        status: u16,
        content_type: String,
        body: bytes::Bytes,
    },
    /// 准入已过期（valid_until 超窗）：零发送或零释放，可安全重走完整流程。
    AdmissionExpired,
    /// Local work stopped; sending facts do not imply remote rollback or permission to retry.
    Stopped {
        reason: LifecycleStopReason,
        model_send: ModelSendState,
    },
}

impl ManagedOutcome {
    // Keep recovery classification beside the executor's context refresh handling.
    fn withheld(reason_codes: Vec<String>) -> Self {
        let retryable = !reason_codes.is_empty()
            && reason_codes
                .iter()
                .all(|reason| reason == CONTEXT_REFRESH_REQUIRED);
        Self::Withheld {
            reason_codes,
            retryable,
        }
    }

    /// One terminal interpretation shared by lifecycle snapshots and evidence.
    pub(crate) fn terminal(&self) -> crate::ExecutionTerminal {
        use crate::ExecutionTerminal;
        match self {
            Self::Released { .. } => ExecutionTerminal::ReleaseAuthorized,
            Self::Blocked { .. } => ExecutionTerminal::Blocked,
            Self::Withheld { .. } => ExecutionTerminal::Withheld,
            Self::SendIndeterminate => ExecutionTerminal::SendIndeterminate,
            Self::NotSent { .. } => ExecutionTerminal::NotSent,
            Self::GatePaused(_) => ExecutionTerminal::GatePaused,
            Self::GateRejected { .. } => ExecutionTerminal::GateRejected,
            Self::Degraded { .. } => ExecutionTerminal::Degraded,
            Self::AdmissionExpired => ExecutionTerminal::AdmissionExpired,
            Self::Stopped { reason, .. } => ExecutionTerminal::Stopped(*reason),
        }
    }
}

/// 召回策略：用户回合总是准备；复用证明失效后的重试额外放行一次非用户回合的准备。
struct RecallPolicy<'a> {
    // Reuse the original rendering if preparation is skipped or yields no context.
    original: Option<Result<RenderedPayload, RenderError>>,
    turn_budget: u32,
    constrained: Option<ConstrainedRecovery>,
    kind: TurnKind,
    reprepare: bool,
    rewritten_query: Option<String>,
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
        self.kind == TurnKind::UserTurn || self.reprepare
    }
}

pub struct Executor<G, T> {
    gate: Arc<G>,
    independent: bool,
    captures: CaptureQueue,
    prepare_backoff: Mutex<Option<tokio::time::Instant>>,
    transport: T,
    max_attempts: NonZeroU32,
    model_admission: ModelAdmission,
    handoff: Mutex<()>,
    /// 会话内按消息锚点重放的准备结果（RFC 2199）。
    replays: ReplayCache,
    max_input_bytes: usize,
    check_request_bytes: usize,
    source_tokens: usize,
    capture_batch: Option<usize>,
    require_privacy_coverage: bool,
    require_target_binding: bool,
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

/// 单次发送尝试的准入凭证。
struct Admission {
    binding: String,
    /// `None` when the Core verdict predates target binding: the send falls back
    /// to `ManagedCall::target_url` (an explicitly configured local target).
    target_endpoint: Option<String>,
    /// 截止时间（Unix 毫秒）。解析失败 = 0 = 立即过期（fail-closed，
    /// 不能因无法解析就当作没有截止时间照常发送）。
    valid_until_ms: u64,
    /// Core 许可在响应到达时就把它交给调用方。
    early_release: bool,
}

impl Admission {
    /// 首发和确定未发送后的重试，必须采用同一组完整性与目标检查。
    fn from_allowed(
        result: &ContextCheckResult,
        protocol: &str,
        credential_target: Option<&str>,
        target_url: &str,
        require_privacy_coverage: bool,
        require_target_binding: bool,
    ) -> Result<Self, ManagedOutcome> {
        let (binding, valid_until_ms) =
            validate_allow(result, CheckPhase::BeforeSend, require_privacy_coverage)?;
        let target_endpoint = match approved_target(result, protocol)? {
            Some(endpoint) => {
                // A subscription credential may only accompany its declared
                // destination, so it is asserted against the Core-approved
                // endpoint. Plain routes pass no credential target: in `bound`
                // posture Core is the only destination source.
                if let Some(credential_target) = credential_target {
                    let credential_url = reqwest::Url::parse(credential_target).map_err(|_| {
                        ManagedOutcome::GatePaused("credential_target_mismatch".into())
                    })?;
                    if credential_url != endpoint {
                        return Err(ManagedOutcome::GatePaused(
                            "credential_target_mismatch".into(),
                        ));
                    }
                }
                Some(endpoint.to_string())
            }
            None => {
                // Core predates target binding: send only to an explicitly
                // configured local target. Never to a generic placeholder.
                if require_target_binding || target_url.is_empty() {
                    return Err(ManagedOutcome::GatePaused(
                        "unbound_send_without_local_target".into(),
                    ));
                }
                None
            }
        };
        Ok(Self {
            binding,
            target_endpoint,
            valid_until_ms,
            early_release: false,
        })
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
            independent: false,
            captures: CaptureQueue::default(),
            prepare_backoff: Mutex::new(None),
            transport,
            max_attempts,
            model_admission: ModelAdmission::default(),
            handoff: Mutex::new(()),
            replays: ReplayCache::default(),
            max_input_bytes: pc_gateway_types::CONTEXT_CHECK_BODY_LIMIT,
            check_request_bytes: usize::MAX,
            source_tokens: crate::transcript::MAX_SOURCE_TOKENS,
            capture_batch: Some(128),
            require_privacy_coverage: true,
            require_target_binding: false,
            prefixes: Arc::default(),
            turn_counters: TurnCounters::default(),
            context_disambiguation: false,
        }
    }

    /// Enable only after verifying independent execution in the configured Core's capabilities.
    /// Binding and enforcement always take precedence, regardless of builder order.
    pub fn with_independent(mut self, enabled: bool) -> Self {
        self.independent = enabled;
        self
    }

    pub fn independent(&self) -> bool {
        self.independent && !self.require_target_binding && !self.require_privacy_coverage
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
        self.omit_turn_guidance_with_epoch(scope, id, anchor, model, exceeds, None)
    }

    pub fn omit_turn_guidance_with_epoch(
        &self,
        scope: &str,
        id: &str,
        anchor: u64,
        model: &str,
        exceeds: bool,
        epoch: Option<&crate::EpochGuard>,
    ) -> bool {
        self.replays
            .omit_guidance(|| TurnKey::new(scope, id, anchor, epoch), model, exceeds)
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

    /// Enforce Core target resolution on initial and retry admission, independently
    /// of the host's local URL. Required mode never permits degraded sends.
    pub fn with_target_binding(mut self, required: bool) -> Self {
        self.require_target_binding = required;
        self
    }

    /// Permanently prevent new model attempts, including retries and degraded sends.
    /// Already handed-off work may finish under its original lifecycle. Service draining
    /// can close this boundary without introducing another retry algorithm.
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
    #[allow(clippy::too_many_arguments)]
    async fn send_attempt(
        &self,
        send: AdmittedSend,
        has_context: bool,
        requested_chat_choices: Option<u64>,
        continuation: Option<pc_gateway_transport::Continuation>,
        valid_until_ms: Option<u64>,
        execution: &mut Execution,
        recording: &mut CallRecorder<'_>,
    ) -> Result<SendOutcome, ManagedOutcome> {
        if valid_until_ms.is_some_and(|deadline| now_ms() >= deadline) {
            return Err(ManagedOutcome::AdmissionExpired);
        }
        if let Some(epoch) = &mut execution.epoch {
            epoch.sending().await.map_err(epoch_outcome)?;
        }
        if valid_until_ms.is_some_and(|deadline| now_ms() >= deadline) {
            return Err(ManagedOutcome::AdmissionExpired);
        }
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

    /// Limit the HTTP body of a Core check, including escaped payload and bindings.
    pub fn with_check_request_limit(mut self, limit: usize) -> Self {
        self.check_request_bytes = limit;
        self
    }

    fn managed_input_limit(&self) -> usize {
        self.max_input_bytes
            .min(pc_gateway_types::CONTEXT_CHECK_INPUT_LIMIT)
    }

    // The two separating newlines cost four bytes after JSON escaping. The
    // complete request and check envelope are still measured after injection.
    fn prepare_budget(&self, rendered: &RenderedPayload) -> u32 {
        self.managed_input_limit()
            .min(self.check_request_bytes)
            .saturating_sub(rendered.bytes.len())
            .saturating_sub(4)
            .min(8192) as u32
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

    /// Apply enforcement discovered from the trusted Core. Non-enforcing
    /// admission still requires Core's allow verdict, binding, and deadline.
    pub fn with_core_enforcement(mut self, enforcing: bool) -> Self {
        self.require_privacy_coverage = enforcing;
        self
    }

    /// Core 的许可只在本进程确认 Core 不强制检查响应时生效：强制模式下任何内容都要先过 before_release。
    fn early_release(&self, result: &ContextCheckResult) -> bool {
        result.early_release && !self.require_privacy_coverage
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
        let mut call = call;
        let mut execution = control.start();
        execution.epoch = call.epoch.take();
        let lifecycle = execution.lifecycle();
        let mut outcome = match lifecycle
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
        if let ManagedOutcome::Withheld { retryable, .. } = &outcome {
            evidence.record_withhold(*retryable);
        }
        if let Some(epoch) = execution.epoch.take() {
            let send_state = lifecycle.observation().snapshot().model_send;
            if matches!(outcome, ManagedOutcome::Released { .. }) {
                let expired = || {
                    execution
                        .release_deadline_ms
                        .is_some_and(|deadline| now_ms() >= deadline)
                };
                if expired() {
                    let _ = epoch.finish(send_state, false).await;
                    outcome = ManagedOutcome::AdmissionExpired;
                } else {
                    lifecycle.retain_epoch_until_delivery(epoch);
                }
            } else if let Err(error) = epoch.finish(send_state, false).await {
                outcome = epoch_outcome(error);
            }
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
        if let Some(epoch) = &execution.epoch {
            if let Err(error) = epoch.preparing().await {
                return epoch_outcome(error);
            }
            if let Err(stop) = execution.checkpoint() {
                return stop;
            }
        }
        let mut call = call;
        // 回合类型只由原始请求尾部决定；在重放与准备之前判定一次，供证据、计数与召回决策共用。
        let kind = turn_kind(&call.request, renderer.message_list_key());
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

        let identity = call.conversation_id.as_deref().or(replay_identity);
        let turn = identity.and_then(|id| {
            let anchor = match guidance_anchor {
                Some(anchor) => anchor,
                None if call.inject_context => message_anchor(&call.request)?,
                None => return None,
            };
            Some(TurnKey::new(
                &call.scope_id,
                id,
                anchor,
                execution.epoch.as_ref(),
            ))
        });
        let independent = self.independent();
        let mut original = None;
        let mut managed_key = None;
        let mut parent_tool = None;
        let turn = match turn {
            Some(turn) if call.inject_context && !independent => {
                let user = fingerprint((
                    turn.anchor,
                    call.include_code,
                    call.conversation_id.is_some(),
                ));
                let key = if kind == TurnKind::UserTurn {
                    // Only initial requests share by rendered budget. A tool result can
                    // legitimately change or omit the original tool definitions.
                    let rendered = renderer.render(&call.request, None);
                    let budget = rendered.as_ref().map_or(0, |p| self.prepare_budget(p));
                    original = Some(rendered);
                    Some(ManagedKey::initial(user, budget))
                } else {
                    parent_tool = crate::transcript::parent_tool(&call.request);
                    self.replays
                        .continuation_key(&turn, user, parent_tool)
                        .await
                };
                managed_key = key;
                key.map(|key| turn.for_branch(key))
            }
            other => other,
        };
        let replay = turn.as_ref().filter(|_| call.inject_context);
        let managed_key = replay.zip(managed_key);
        let mut refreshed = false;
        let optional_recall =
            !independent && call.inject_context && call.prepared_contexts.is_empty();
        let mut without_recall = false;
        // Core 使已重放的块失效后，本请求需要重新准备一次；`refreshed` 保证每个请求至多刷新一次。
        let mut recall = RecallPolicy {
            original,
            turn_budget: managed_key.map_or(8192, |(_, key)| key.budget),
            constrained: None,
            kind,
            reprepare: false,
            rewritten_query: None,
            query_evidence: (self.context_disambiguation
                && execution.epoch.is_none()
                && matches!(purpose, CallPurpose::Turn { .. })
                && kind == TurnKind::UserTurn
                && !call.internal)
                .then_some(evidence),
        };
        let mut branch = turn.as_ref().filter(|_| independent).map(|key| {
            self.replays.branch(
                key,
                (kind == TurnKind::ToolContinuation).then_some(&call.request),
                call.live
                    .as_ref()
                    .map(|live| (live.progress(), execution.lifecycle().observation())),
            )
        });
        let list_key = renderer.message_list_key();
        // Only enrichment can rewrite the request. Without it, the call itself
        // retains the original input for fallback, replay and capture.
        let original_request = call.inject_context.then(|| call.request.clone());
        let (payload, mut managed, sent_block) = loop {
            if let Err(stop) = execution.checkpoint() {
                return stop;
            }
            let enrich = StageTimer::new(evidence, CallStage::Enrich);
            recall.constrained = None;
            let mut injected_block = None;
            if without_recall {
                // A new candidate always starts with the complete client request,
                // including steering. It still needs its own before_send allow.
                if let Some(original) = &original_request {
                    call.request.clone_from(original);
                }
                call.prepared_contexts.clear();
            } else if call.inject_context {
                let _preparing = match &branch {
                    Some(branch) => Some(branch.preparing.lock().await),
                    None => None,
                };
                if let Some(prepared) = self
                    .select_context(&call, &mut recall, replay, renderer, recording, execution)
                    .await
                {
                    recall.rewritten_query = prepared.rewritten_query;
                    self.inject(&mut call, &prepared.block, &prepared.binding, list_key);
                    if !call.prepared_contexts.is_empty() {
                        injected_block = Some(prepared.block);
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
            let injected = optional_recall && !call.prepared_contexts.is_empty();
            let rendered = if call.prepared_contexts.is_empty() {
                recall
                    .original
                    .take()
                    .unwrap_or_else(|| renderer.render(&call.request, None))
            } else {
                renderer.render(&call.request, None)
            };
            let mut payload = match rendered {
                Ok(p) => p,
                Err(e) => {
                    return ManagedOutcome::Blocked {
                        reason_codes: vec![format!("render_failed:{e}")],
                    }
                }
            };
            if let Err(stop) = execution.checkpoint() {
                return stop;
            }
            // Measure every rendered body, including a refreshed prepare result.
            if independent
                && payload.bytes.len() > self.max_input_bytes
                && !call.prepared_contexts.is_empty()
            {
                // Never truncate an image, user text or tool output to fit optional recall.
                if let Some(original) = &original_request {
                    call.request.clone_from(original);
                }
                call.prepared_contexts.clear();
                if let Some(key) = replay {
                    self.replays.omit(key);
                }
                if let Ok(original) = renderer.render(&call.request, None) {
                    payload = original;
                }
            }
            if payload.bytes.len() > self.max_input_bytes
                || (!independent
                    && payload.bytes.len() > pc_gateway_types::CONTEXT_CHECK_INPUT_LIMIT)
            {
                if injected {
                    without_recall = true;
                    continue;
                }
                return input_too_large();
            }
            if independent {
                if call.target_url.is_empty()
                    || call
                        .credential_target
                        .as_ref()
                        .is_some_and(|url| url != &call.target_url)
                {
                    return ManagedOutcome::GatePaused("invalid_independent_target".into());
                }
                break (payload, None, None);
            }
            let payload_body = match String::from_utf8(payload.bytes.clone().to_vec()) {
                Ok(text) => text,
                Err(_) => {
                    return ManagedOutcome::Blocked {
                        reason_codes: vec!["invalid_payload_encoding".into()],
                    }
                }
            };
            let model_payload = ModelJsonPayload::new(
                content_headers(&call.headers, payload.content_type),
                payload_body,
            );
            let check = ContextCheckRequest::BeforeSend {
                scope_id: call.scope_id.clone(),
                target_profile: call.target_profile.clone(),
                payload: model_payload.clone(),
                prepared_contexts: call.prepared_contexts.clone(),
            };

            if !check_fits(&check, self.check_request_bytes) {
                if injected {
                    without_recall = true;
                    continue;
                }
                return input_too_large();
            }
            if let Err(stop) = execution.checkpoint() {
                return stop;
            }
            let checked = {
                let _timer = StageTimer::new(evidence, CallStage::BeforeSend);
                self.gate.check(check).await
            };
            Self::record_before_send_result(evidence, &checked);
            if let Err(stop) = execution.checkpoint() {
                return stop;
            }
            let admission = match checked {
                Err(GateError::GateUnavailable(_))
                    if !without_recall
                        && !self.require_target_binding
                        && !self.require_privacy_coverage
                        && !call.target_url.is_empty()
                        && call.degrade_policy == DegradePolicy::PassthroughWithoutMemory =>
                {
                    if let Some(original) = &original_request {
                        call.request.clone_from(original);
                    }
                    call.prepared_contexts.clear();
                    return self
                        .degraded_send(&call, renderer, evidence, execution, recording)
                        .await;
                }
                Err(e) => return check_outcome(e, recording, "before_send", &call.target_profile),
                Ok(result) => match result.decision {
                    CheckDecision::Allow => match Admission::from_allowed(
                        &result,
                        &call.target_protocol,
                        call.credential_target.as_deref(),
                        &call.target_url,
                        self.require_privacy_coverage,
                        self.require_target_binding,
                    ) {
                        Ok(admission) => Admission {
                            early_release: self.early_release(&result),
                            ..admission
                        },
                        Err(outcome) => return outcome,
                    },
                    CheckDecision::Block => {
                        evidence.record_core_block();
                        return ManagedOutcome::Blocked {
                            reason_codes: result.reason_codes,
                        };
                    }
                    // Only Core can say that this target permits a candidate
                    // without memory. Do not retry a generic window/policy denial.
                    CheckDecision::Withhold
                        if injected
                            && result.schema == pc_gateway_types::CONTEXT_CHECK_SCHEMA
                            && result.phase == CheckPhase::BeforeSend
                            && result.binding.is_none()
                            && result.target_endpoint.is_none()
                            && result.target_protocol.is_none()
                            && !result.early_release
                            && result.reason_codes
                                == ["context_window_exceeded", "optional-context-does-not-fit"] =>
                    {
                        without_recall = true;
                        continue;
                    }
                    // 复用证明的依赖已变化（例如 Agent 改了被引用的代码文件）：丢弃该会话的重放，从注入前的
                    // 请求重新准备一次再送检，不把可恢复的过期交给客户端。每个请求最多刷新一次。
                    CheckDecision::Withhold
                        if !refreshed
                            && !call.prepared_contexts.is_empty()
                            && result
                                .reason_codes
                                .iter()
                                .any(|reason| reason == CONTEXT_REFRESH_REQUIRED) =>
                    {
                        refreshed = true;
                        recall.reprepare = true;
                        evidence.record_context_refresh();
                        if let (Some(key), Some(context)) = (replay, call.prepared_contexts.last())
                        {
                            self.replays.forget(key, Some(&context.binding));
                        }
                        if let Some(original) = &original_request {
                            call.request.clone_from(original);
                        }
                        call.prepared_contexts.clear();
                        continue;
                    }
                    CheckDecision::Withhold => {
                        return ManagedOutcome::withheld(result.reason_codes)
                    }
                },
            };
            if let (Some(key), Some(context)) = (replay, call.prepared_contexts.last()) {
                self.replays.admit(key, &context.binding);
            }
            evidence.record_admission(
                call.prepared_contexts.len(),
                call.prepared_contexts
                    .iter()
                    .map(|context| {
                        context
                            .location
                            .end_byte
                            .saturating_sub(context.location.start_byte)
                    })
                    .fold(0, u64::saturating_add),
            );
            break (payload, Some((admission, model_payload)), injected_block);
        };
        // The original rendering is only needed until one candidate is admitted.
        let constrained = recall.constrained.take();
        drop(recall);

        // P1-4：发送阶段。每次尝试前验有效期；确定性失败后重新走 check 拿新准入。
        // 响应出口只活到发送阶段结束：它销毁后调用方的响应随即结束，放行记录与沉淀在那之后完成。
        let capture = (independent && call.sediment && !call.internal)
            .then(|| self.captures.order(&call, replay_identity));
        let live = call
            .live
            .take()
            .filter(|_| call.request.stream)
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
        let (raw, pending_release) = {
            let mut attempt: u32 = 0;
            loop {
                if let Err(stop) = execution.checkpoint() {
                    return stop;
                }
                attempt += 1;
                evidence.record_attempt(attempt);
                // P1-4：发送前验 valid_until（解析失败=0=立即过期，fail-closed）。
                let current = managed.as_ref().map(|(admission, _)| admission);
                if current.is_some_and(|a| now_ms() >= a.valid_until_ms) {
                    return ManagedOutcome::AdmissionExpired;
                }
                // 提前交付的许可属于这一次准入；重试拿到的新准入各自决定。
                let send = AdmittedSend {
                    live: live
                        .clone()
                        .filter(|_| current.is_none_or(|a| a.early_release)),
                    binding: current.map(|a| a.binding.clone()).unwrap_or_default(),
                    payload: payload.bytes.clone(),
                    target_url: current
                        .and_then(|a| a.target_endpoint.clone())
                        .unwrap_or_else(|| call.target_url.clone()),
                    headers: call.headers.clone(),
                    stream: call.request.stream,
                };
                let pending = managed_key
                    .filter(|_| !without_recall)
                    .zip(send.live.as_ref())
                    .map(|((turn, mut key), live)| {
                        if let Some(recovery) = &constrained {
                            key.budget = recovery.budget;
                        }
                        self.replays.pending_release(turn, key, live.progress())
                    });

                let outcome = match self
                    .send_attempt(
                        send,
                        !call.prepared_contexts.is_empty(),
                        requested_choices,
                        (independent
                            && !call.internal
                            && list_key == "input"
                            && call.credential_target.is_some())
                        .then(|| pc_gateway_transport::Continuation {
                            scope_id: call.scope_id.clone(),
                            conversation_id: call.conversation_id.clone(),
                        }),
                        current.map(|admission| admission.valid_until_ms),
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
                        break (raw, pending);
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
                        let retryable = match reason {
                            pc_gateway_transport::NotSentReason::ConnectRefused => true,
                            // A managed re-admission may supply a different destination.
                            pc_gateway_transport::NotSentReason::RejectedLocally => !independent,
                            _ => false,
                        };
                        if attempt >= max_attempts || !retryable {
                            return ManagedOutcome::NotSent { attempts: attempt };
                        }
                        if let Err(stop) = self.attempt_checkpoint(execution) {
                            return stop;
                        }
                        let Some((current, model_payload)) = managed.as_mut() else {
                            continue;
                        };
                        // P1-4：重试前重新准入——撤销在这里被看见。
                        let recheck = ContextCheckRequest::BeforeSend {
                            scope_id: call.scope_id.clone(),
                            target_profile: call.target_profile.clone(),
                            payload: model_payload.clone(),
                            prepared_contexts: call.prepared_contexts.clone(),
                        };
                        let checked = {
                            let _timer = StageTimer::new(evidence, CallStage::BeforeSend);
                            self.gate.check(recheck).await
                        };
                        Self::record_before_send_result(evidence, &checked);
                        if let Err(stop) = execution.checkpoint() {
                            return stop;
                        }
                        match checked {
                            Ok(r) if r.decision == CheckDecision::Allow => {
                                *current = match Admission::from_allowed(
                                    &r,
                                    &call.target_protocol,
                                    call.credential_target.as_deref(),
                                    &call.target_url,
                                    self.require_privacy_coverage,
                                    self.require_target_binding,
                                ) {
                                    Ok(admission) => Admission {
                                        early_release: self.early_release(&r),
                                        ..admission
                                    },
                                    Err(outcome) => return outcome,
                                };
                            }
                            Ok(r) if r.decision == CheckDecision::Block => {
                                evidence.record_core_block();
                                return ManagedOutcome::Blocked {
                                    reason_codes: r.reason_codes,
                                };
                            }
                            Ok(r) => return ManagedOutcome::withheld(r.reason_codes),
                            Err(e) => {
                                return check_outcome(e, recording, "recheck", &call.target_profile)
                            }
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
        if let Some(epoch) = &execution.epoch {
            if let Err(error) = epoch.before_release().await {
                return epoch_outcome(error);
            }
        }
        let original_body = raw.body.clone();
        let raw = match restore_protocol_response(&call.request, renderer, raw, independent) {
            Ok(raw) => raw,
            Err(outcome) => return outcome,
        };
        let Some((admission, _)) = managed else {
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
                // An SSE EOF without the protocol terminal event is uncertain even
                // though the HTTP exchange succeeded. Never authorize its release.
                if execution.epoch.is_some()
                    && call.request.stream
                    && recording.stream_ended() == Some(false)
                {
                    return ManagedOutcome::SendIndeterminate;
                }
                if let Some(epoch) = &mut execution.epoch {
                    if let Err(error) = epoch.release_authorized().await {
                        return epoch_outcome(error);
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
                        if let Some(original) = original_request {
                            call.request = original;
                        }
                        // No credentials or model delivery handles in the background queue.
                        call.headers.retain(|(key, _)| {
                            key.eq_ignore_ascii_case(crate::UPSTREAM_SESSION_HEADER)
                        });
                        call.prepared_contexts.clear();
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
            } else if let Some(epoch) = &mut execution.epoch {
                if let Err(error) = epoch.release_authorized().await {
                    return epoch_outcome(error);
                }
            }
            return ManagedOutcome::Released {
                binding: None,
                status: raw.status,
                content_type: raw.content_type,
                body: raw.body,
            };
        };
        let send_binding_for_release = admission.binding;
        let incomplete_epoch_stream = execution.epoch.is_some()
            && (200..300).contains(&raw.status)
            && call.request.stream
            && !crate::transcript::stream_protocol_complete(
                &raw.body,
                &raw.content_type,
                list_key,
                requested_choices.unwrap_or(1),
            );
        let release_body = match String::from_utf8(raw.body.clone().to_vec()) {
            Ok(text) => text,
            Err(_) => {
                return ManagedOutcome::Withheld {
                    reason_codes: vec!["invalid_response_encoding".into()],
                    retryable: false,
                }
            }
        };
        // Preserve raw evidence as well as the exact caller-facing response.
        let original_text = match std::str::from_utf8(&original_body) {
            Ok(text) => text,
            Err(_) => {
                return ManagedOutcome::Withheld {
                    reason_codes: vec!["invalid_response_encoding".into()],
                    retryable: false,
                }
            }
        };
        let mut inspect_original = original_body != raw.body;
        let mut release_deadline = u64::MAX;
        loop {
            let release_check = ContextCheckRequest::BeforeRelease {
                scope_id: call.scope_id.clone(),
                target_profile: call.target_profile.clone(),
                request_binding: send_binding_for_release.clone(),
                payload: ModelJsonPayload::new(
                    BTreeMap::from([("content-type".to_string(), raw.content_type.clone())]),
                    if inspect_original {
                        original_text.to_owned()
                    } else {
                        release_body.clone()
                    },
                ),
                upstream_payload: raw.upstream_payload.clone(),
                completion: pc_gateway_types::CONTEXT_CHECK_COMPLETION.into(),
            };
            if let Err(stop) = execution.checkpoint() {
                return stop;
            }
            let verdict = {
                let _timer = StageTimer::new(evidence, CallStage::BeforeRelease);
                self.gate.check(release_check).await
            };
            recording.release_decision();
            let verdict = verdict.map_err(|error| {
                check_outcome(error, recording, "before_release", &call.target_profile)
            });
            if let Some(epoch) = &mut execution.epoch {
                let refused = match &verdict {
                    Ok(result) => {
                        result.phase == CheckPhase::BeforeRelease
                            && result.schema == pc_gateway_types::CONTEXT_CHECK_SCHEMA
                            && matches!(
                                result.decision,
                                CheckDecision::Block | CheckDecision::Withhold
                            )
                    }
                    Err(outcome) => matches!(outcome, ManagedOutcome::GateRejected { .. }),
                };
                if refused && !incomplete_epoch_stream {
                    epoch.release_refused();
                }
            }
            if let Err(stop) = execution.checkpoint() {
                return stop;
            }
            return match verdict {
                Err(outcome) => outcome,
                Ok(result) => match result.decision {
                    CheckDecision::Allow => {
                        // Release requires its own valid admission under the configured mode.
                        let (_release_binding_used, _release_deadline_used) = match validate_allow(
                            &result,
                            CheckPhase::BeforeRelease,
                            self.require_privacy_coverage,
                        ) {
                            Ok(v) => v,
                            Err(outcome) => return outcome,
                        };
                        // P1-4：释放前验 release verdict 的 valid_until（fail-closed）。
                        release_deadline = release_deadline
                            .min(parse_rfc3339_ms(&result.valid_until).unwrap_or(0));
                        if now_ms() >= release_deadline {
                            return ManagedOutcome::AdmissionExpired;
                        }
                        execution.release_deadline_ms = Some(release_deadline);
                        if inspect_original {
                            inspect_original = false;
                            continue;
                        }
                        if let Some(epoch) = &mut execution.epoch {
                            if incomplete_epoch_stream {
                                return ManagedOutcome::SendIndeterminate;
                            }
                            if let Err(error) = epoch.release_authorized().await {
                                return epoch_outcome(error);
                            }
                        }
                        if now_ms() >= release_deadline {
                            return ManagedOutcome::AdmissionExpired;
                        }
                        // 同一回合的不同终止记录各自沉淀；工具循环的中间响应不沉淀。
                        // 记录取自注入前的请求，不含准备结果（防止旧记忆被当成新用户证据）。
                        let pristine_request = original_request.as_ref().unwrap_or(&call.request);
                        let transcript = (call.sediment && (200..300).contains(&raw.status))
                            .then(|| {
                                turn_transcript(
                                    pristine_request,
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
                            let digest =
                                turn_digest(&call, pristine_request).unwrap_or_else(|| {
                                    result
                                        .binding
                                        .as_deref()
                                        .map(simple_digest)
                                        .unwrap_or_else(|| simple_digest(&release_body))
                                });
                            let prefix = crate::capture::keep_prefix(
                                &self.prefixes,
                                &call,
                                pristine_request,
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
                                Err(GateError::GateRejected(rejection))
                                    if rejection.status == 409 =>
                                {
                                    evidence.record_not_sent(0, "sediment_duplicate")
                                }
                                Err(_) => evidence.record_not_sent(0, "sediment_failed:gate_error"),
                            }
                            // P1-4 残留：capture 完成后复核——沉淀耗时可能跨越截止时间。
                            if now_ms() >= release_deadline {
                                return ManagedOutcome::AdmissionExpired;
                            }
                        }
                        if let Err(stop) = execution.checkpoint() {
                            return stop;
                        }
                        if let Some((turn, key)) = managed_key.filter(|_| {
                            !without_recall
                                && (200..300).contains(&raw.status)
                                && recording.stream_complete() != Some(false)
                        }) {
                            // Only a release can grant reuse of the sent block.
                            let tools = if recording.stream_complete().is_some() {
                                recording.take_stream_tools()
                            } else {
                                crate::transcript::response_state(
                                    &raw.body,
                                    list_key,
                                    requested_choices.unwrap_or(1),
                                )
                                .tools
                            };
                            self.replays.record_release(
                                turn,
                                key,
                                parent_tool,
                                sent_block.as_ref(),
                                constrained,
                                &tools,
                            );
                            if let Some(pending) = pending_release {
                                pending.released();
                            }
                        }
                        recording.authorized();
                        ManagedOutcome::Released {
                            binding: result.binding,
                            status: raw.status,
                            content_type: raw.content_type.clone(),
                            body: raw.body,
                        }
                    }
                    CheckDecision::Block => {
                        self.transport
                            .cancel(&AdmittedSend {
                                live: None,
                                binding: String::new(),
                                payload: bytes::Bytes::new(),
                                target_url: String::new(),
                                headers: call.headers.clone(),
                                stream: call.request.stream,
                            })
                            .await;
                        ManagedOutcome::Blocked {
                            reason_codes: result.reason_codes,
                        }
                    }
                    CheckDecision::Withhold => ManagedOutcome::withheld(result.reason_codes),
                },
            };
        }
    }

    /// Core 凭句柄取回的前缀（同一 Scope、未过期）。
    pub fn prefix(&self, handle: &str, scope_id: &str) -> Option<std::sync::Arc<PrefixEntry>> {
        let entry = self.prefixes.get(handle, scope_id, now_ms());
        self.captures.prefix_lookup(entry.is_some());
        entry
    }

    /// 用户回合准备上下文；受管工具续写只在本轮已获准注入且证明即将或已经过期时重新准备。
    /// 有重放会话 ID 时：同一消息锚点（工具续写、重试）精确重放已准备的内容与绑定，不再检索；
    /// 新锚点（新的用户消息）准备一次。没有重放身份时每个用户回合各自准备，不继承任何旧注入，
    /// 因此没有重放身份的工具续写既不准备也不注入。
    /// 复用证明失效后的重试由 `RecallPolicy::reprepare` 放行一次：非用户回合也重新准备，
    /// 不把可恢复的失效直接交给客户端；调用方保证每个请求至多放行一次。
    /// 准备失败不写入，下一次请求重试，且不阻塞本次请求；空结果同样重放。
    async fn select_context<R: WireRenderer>(
        &self,
        call: &ManagedCall,
        policy: &mut RecallPolicy<'_>,
        replay: Option<&TurnKey>,
        renderer: &R,
        recording: &mut CallRecorder<'_>,
        execution: &Execution,
    ) -> Option<PreparedBlock> {
        let mut leader = None;
        let managed_prepare = !self.independent()
            && replay.is_some()
            && (policy.allows_prepare()
                || (policy.kind == TurnKind::ToolContinuation
                    && !call.internal
                    && !references_provider_history(&call.request, renderer.message_list_key())));
        let continuation_only = !policy.allows_prepare();
        // Both the leader and waiters must recheck validity after the await.
        // A failed renewal never extends a binding or revives a rejected one.
        let renewal_fallback = || {
            let key = replay.filter(|_| continuation_only)?;
            self.replays.get(key, now_ms()).flatten()
        };
        let cached = match replay {
            Some(key) if managed_prepare => {
                match self.replays.managed_prepare(key, continuation_only).await {
                    ManagedPrepare::Replay(value) => Some(value),
                    ManagedPrepare::Miss => None,
                    ManagedPrepare::Leader(guard, rewrite) => {
                        if rewrite.is_some() {
                            policy.rewritten_query = rewrite;
                        }
                        leader = Some(guard);
                        None
                    }
                    ManagedPrepare::Fallback => {
                        if let Some(old) = renewal_fallback() {
                            policy.record_query(RecallQueryPath::Replay);
                            recording.sink().record_prepare(PrepareResult::Replay);
                            return Some(old);
                        }
                        policy.record_query(RecallQueryPath::Bypass);
                        recording.prepare_failed();
                        recording.sink().record_prepare(PrepareResult::Failed);
                        return None;
                    }
                }
            }
            Some(key) => self.replays.get(key, now_ms()),
            None => None,
        };
        if cached.is_none() && leader.is_none() && continuation_only {
            self.turn_counters.record_skipped_prepare();
            recording.prepare_skipped();
            recording.sink().record_prepare(PrepareResult::Skipped);
            tracing::debug!(
                turn_kind = policy.kind.as_str(),
                "skipping prepare for a non-user turn without a replay entry"
            );
            return None;
        }
        match cached {
            Some(prepared) => {
                policy.record_query(RecallQueryPath::Replay);
                recording.sink().record_prepare(PrepareResult::Replay);
                prepared
            }
            None => {
                // Measure the actual protocol rendering on a cold prepare. A
                // replay is checked against the current tool output after injection.
                let mut max_bytes = 8192;
                if !self.independent() {
                    let Ok(base) = policy
                        .original
                        .get_or_insert_with(|| renderer.render(&call.request, None))
                    else {
                        return None;
                    };
                    // A wider continuation must not publish a larger result under
                    // the original budget. A smaller result belongs to its own branch.
                    max_bytes = self.prepare_budget(base).min(policy.turn_budget);
                    if max_bytes < 512 {
                        // The minimum applies only to a fresh prepare. A live block
                        // still goes through the rendered size and admission checks.
                        if let Some(old) = renewal_fallback() {
                            policy.record_query(RecallQueryPath::Replay);
                            recording.sink().record_prepare(PrepareResult::Replay);
                            return Some(old);
                        }
                        policy.record_query(RecallQueryPath::Bypass);
                        self.turn_counters.record_skipped_prepare();
                        recording.prepare_skipped();
                        recording.sink().record_prepare(PrepareResult::Skipped);
                        return None;
                    }
                }
                let Some(original) = last_user_text(&call.request) else {
                    policy.record_query(RecallQueryPath::Bypass);
                    return None;
                };
                let decision = if self.context_disambiguation
                    && execution.epoch.is_none()
                    && !policy.reprepare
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
                let mut renewed = false;
                let (prepared, expires_at) = match decision {
                    Some(RecallDecision::Skip) => {
                        policy.record_query(RecallQueryPath::Skip);
                        self.turn_counters.record_skipped_prepare();
                        recording.prepare_skipped();
                        recording.sink().record_prepare(PrepareResult::Skipped);
                        (None, None)
                    }
                    decision => {
                        if let Some(RecallDecision::Search(query)) = decision {
                            policy.rewritten_query = Some(query);
                        }
                        let rewritten = policy
                            .rewritten_query
                            .as_ref()
                            .is_some_and(|query| query != &original);
                        policy.record_query(if rewritten {
                            RecallQueryPath::Rewritten
                        } else {
                            RecallQueryPath::Original
                        });
                        let query = policy.rewritten_query.clone().unwrap_or(original);
                        let (mut prepared, expires_at) = match self
                            .prepare_turn(call, query, max_bytes, rewritten, recording, execution)
                            .await
                        {
                            Some(result) => result,
                            None if self.independent() => (None, None),
                            None => {
                                if let Some(guard) = &mut leader {
                                    guard.fallback = execution.checkpoint().is_ok();
                                    if guard.fallback {
                                        return renewal_fallback();
                                    }
                                }
                                return None;
                            }
                        };
                        if let Some(guard) = &mut leader {
                            if continuation_only {
                                // An empty result can be a degraded search. A different
                                // block cannot renew the bytes already seen by the model.
                                let previous = renewal_fallback();
                                match (&mut prepared, previous) {
                                    (Some(new), Some(old)) if new.block == old.block => {
                                        // Preserve the identity of in-flight tool calls
                                        // while replacing only the proof and its expiry.
                                        new.block = old.block;
                                        renewed = true;
                                    }
                                    (Some(_), None) => {} // Recovery after expiry.
                                    (_, previous) => {
                                        guard.fallback = true;
                                        return previous;
                                    }
                                }
                            }
                        }
                        if let Some(block) = &mut prepared {
                            block.rewritten_query = policy.rewritten_query.clone();
                        }
                        (prepared, expires_at)
                    }
                };
                match replay {
                    Some(key) => {
                        let now = now_ms();
                        let expires = if self.independent() {
                            // A deployment-authorized turn snapshot ends with the user turn.
                            // This does not extend any expiry on a managed reuse binding.
                            u64::MAX
                        } else {
                            expires_at.map_or(now + MAX_REPLAY_MS, |at| at.min(now + MAX_REPLAY_MS))
                        };
                        // Only byte-identical renewals can update the original
                        // proof on a tighter budget. Keep fresh results private
                        // until their tool calls are released.
                        if max_bytes < policy.turn_budget && !renewed {
                            policy.constrained =
                                prepared.as_ref().map(|block| ConstrainedRecovery {
                                    prepared: block.clone(),
                                    budget: max_bytes,
                                    expires_ms: expires,
                                    stored_at: tokio::time::Instant::now(),
                                });
                            return prepared;
                        }
                        self.replays.put_if_absent(key, prepared, expires)
                    }
                    None => prepared,
                }
            }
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
            epoch: None,
            scope_id: call.scope_id.clone(),
            target_profile: call.target_profile.clone(),
            request: auxiliary_request(&call.request, list_key),
            target_protocol: call.target_protocol.clone(),
            target_url: call.target_url.clone(),
            credential_target: call.credential_target.clone(),
            headers: call.headers.clone(),
            degrade_policy: DegradePolicy::Pause,
            inject_context: false,
            include_code: false,
            conversation_id: None,
            capture_prefix: false,
            sediment: false,
            internal: true,
            prepared_contexts: Vec::new(),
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

    /// 调用 prepare：失败返回 None（不缓存、不阻塞主请求）；
    /// 成功返回（可注入的块，复用绑定到期时间）。
    async fn prepare_turn(
        &self,
        call: &ManagedCall,
        query: String,
        max_bytes: u32,
        rewritten: bool,
        recording: &mut CallRecorder<'_>,
        execution: &Execution,
    ) -> Option<(Option<PreparedBlock>, Option<u64>)> {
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
                query: bounded_prepare_query(query),
                max_bytes,
                include_reuse: !self.independent(),
                include_code: call.include_code,
                // P2 review：限定 memory-only（#2313 reuse 只支持 atomic-memory），
                // 防止 Experience/Topic 加入后 check 拒绝导致注入静默失效。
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
                            self.replays.forget_scope(&call.scope_id);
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
                tracing::warn!("context preparation failed");
                return None;
            }
        };
        let expires_at = prepared.expires_at().and_then(parse_rfc3339_ms);
        let block = if self.independent() {
            match &prepared {
                pc_gateway_types::PrepareContextResult::Plain(context)
                    if context.schema == pc_gateway_types::PREPARED_CONTEXT_SCHEMA
                        && context.status == "ready" =>
                {
                    context
                        .content
                        .as_ref()
                        .filter(|text| {
                            !text.is_empty() && text.len() as u64 == context.content_bytes
                        })
                        .map(|text| PreparedBlock {
                            block: Arc::from(text.as_str()),
                            binding: String::new(),
                            rewritten_query: None,
                        })
                }
                _ => None,
            }
        } else {
            match (prepared.content(), prepared.binding()) {
                (Some(content), Some(binding)) if !content.is_empty() => Some(PreparedBlock {
                    block: Arc::from(content),
                    binding: binding.to_owned(),
                    rewritten_query: None,
                }),
                _ => None,
            }
        };
        if !self.independent() && block.is_some() && expires_at.is_none_or(|at| at <= now_ms()) {
            evidence.record_prepare(PrepareResult::Failed);
            if rewritten {
                evidence.record_rewritten_prepare(PrepareResult::Failed, 0);
            }
            recording.prepare_failed();
            return None;
        }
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
        Some((block, expires_at))
    }

    /// 把准备好的块注入最后一条用户消息，并声明它在渲染后请求体中的位置。
    fn inject(&self, call: &mut ManagedCall, block: &str, binding: &str, list_key: &str) {
        let Some(index) = last_user_index(&call.request) else {
            return;
        };
        let Some(message) = call.request.messages.get_mut(index) else {
            return;
        };
        // Core accepts Responses prepared-context locations only in input_text parts.
        // Normalize only when injecting, preserving uninjected payloads.
        if list_key == "input" {
            if let [serde_json::Value::String(text)] = message.content.as_slice() {
                message.content = vec![serde_json::json!({"type": "input_text", "text": text})];
            }
        }
        // On managed routes, keep the user's original text as the stable prefix.
        // A later turn can reuse that prefix even if it recalls different memory.
        let append = !self.independent();
        let mut pointer = format!("/{list_key}/{index}/content");
        let text = match message.content.as_mut_slice() {
            [serde_json::Value::String(text)] => text,
            parts => {
                // Preserve images, opaque parts and metadata. Never inject twice.
                let position = if append {
                    parts.iter().rposition(is_text_part)
                } else {
                    parts.iter().position(is_text_part)
                };
                let Some(i) = position else {
                    return;
                };
                let Some(serde_json::Value::String(text)) = parts[i].get_mut("text") else {
                    return;
                };
                pointer.push_str(&format!("/{i}/text"));
                text
            }
        };
        let start_byte = if append {
            text.push_str("\n\n");
            let start = text.len() as u64;
            text.push_str(block);
            start
        } else {
            *text = format!("{block}\n\n{text}");
            0
        };
        call.prepared_contexts.push(PreparedContextLocation {
            binding: binding.to_string(),
            location: ModelJsonTextLocation {
                schema: pc_gateway_types::MODEL_JSON_TEXT_LOCATION_SCHEMA.to_string(),
                pointer,
                start_byte,
                end_byte: start_byte + block.len() as u64,
            },
        });
    }

    /// P1-3：降级直通用 pristine 请求（不含注入）重新渲染再发送。
    async fn degraded_send<R: WireRenderer>(
        &self,
        call: &ManagedCall,
        renderer: &R,
        evidence: &dyn EvidenceSink,
        execution: &mut Execution,
        recording: &mut CallRecorder<'_>,
    ) -> ManagedOutcome {
        if let Err(stop) = execution.checkpoint() {
            return stop;
        }
        evidence.record_not_sent(0, "degraded_passthrough");
        let payload = match renderer.render(&call.request, None) {
            Ok(p) => p,
            Err(e) => {
                return ManagedOutcome::Blocked {
                    reason_codes: vec![format!("render_failed:{e}")],
                }
            }
        };
        if payload.bytes.len() > self.managed_input_limit() {
            return input_too_large();
        }
        let send = AdmittedSend {
            live: None,
            binding: "degraded-passthrough".into(),
            payload: payload.bytes,
            target_url: call.target_url.clone(),
            headers: call.headers.clone(),
            stream: call.request.stream,
        };
        let outcome = match self
            .send_attempt(send, false, None, None, None, execution, recording)
            .await
        {
            Ok(outcome) => outcome,
            Err(stop) => return stop,
        };
        match outcome {
            SendOutcome::Delivered(raw) => {
                recording.received(&raw);
                execution.model_send(ModelSendState::ResponseReceived);
                let raw = match restore_protocol_response(&call.request, renderer, raw, false) {
                    Ok(raw) => raw,
                    Err(outcome) => return outcome,
                };
                ManagedOutcome::Degraded {
                    status: raw.status,
                    content_type: raw.content_type,
                    body: raw.body,
                }
            }
            SendOutcome::IncompleteResponse {
                reason,
                status,
                response_first_byte_ms,
            } => {
                recording.incomplete_response(&reason, status, response_first_byte_ms);
                indeterminate_outcome(reason)
            }
            SendOutcome::Indeterminate(reason) => {
                recording.indeterminate(&reason);
                indeterminate_outcome(reason)
            }
            SendOutcome::NotSent(reason) => {
                recording.not_sent(&reason);
                execution.model_send(ModelSendState::DefinitelyNotSent);
                evidence.record_not_sent(1, &reason.to_string());
                ManagedOutcome::NotSent { attempts: 1 }
            }
        }
    }
}

fn input_too_large() -> ManagedOutcome {
    ManagedOutcome::Blocked {
        reason_codes: vec!["request_payload_too_large".into()],
    }
}

// The checked JSON is itself a string inside another JSON document. Count
// exactly what the HTTP and UDS clients serialize without allocating a second body.
fn check_fits(check: &ContextCheckRequest, limit: usize) -> bool {
    if limit == usize::MAX {
        return true;
    }
    struct Remaining(usize);
    impl std::io::Write for Remaining {
        fn write(&mut self, data: &[u8]) -> std::io::Result<usize> {
            self.0 = self
                .0
                .checked_sub(data.len())
                .ok_or(std::io::ErrorKind::WriteZero)?;
            Ok(data.len())
        }
        fn flush(&mut self) -> std::io::Result<()> {
            Ok(())
        }
    }
    serde_json::to_writer(Remaining(limit), check).is_ok()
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
                retryable: false,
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
pub fn epoch_outcome(error: crate::EpochError) -> ManagedOutcome {
    match error {
        crate::EpochError::Conflict => ManagedOutcome::GateRejected {
            status: 409,
            code: Some("epoch_conflict".into()),
            reason_codes: vec!["epoch_conflict".into()],
        },
        crate::EpochError::StaleGeneration => {
            ManagedOutcome::GatePaused("gateway_restart_required".into())
        }
        crate::EpochError::Unavailable | crate::EpochError::Malformed => {
            ManagedOutcome::GatePaused("epoch_state_unavailable".into())
        }
    }
}

fn indeterminate_outcome(reason: SendIndeterminateReason) -> ManagedOutcome {
    match reason {
        SendIndeterminateReason::BufferLimitExceeded => ManagedOutcome::Withheld {
            reason_codes: vec!["response_buffer_limit_exceeded".into()],
            retryable: false,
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

/// Validate phase, binding and deadline independently of privacy enforcement.
/// Complete privacy coverage is required unless the trusted Core explicitly
/// advertises non-enforcing operation.
fn validate_allow(
    result: &ContextCheckResult,
    expected_phase: CheckPhase,
    require_privacy_coverage: bool,
) -> Result<(String, u64), ManagedOutcome> {
    // 1. schema 必须匹配
    if result.schema != pc_gateway_types::CONTEXT_CHECK_SCHEMA {
        return Err(ManagedOutcome::GatePaused(
            "malformed_verdict: schema mismatch".into(),
        ));
    }
    // 2. phase 必须与请求阶段一致
    if result.phase != expected_phase {
        return Err(ManagedOutcome::GatePaused(format!(
            "malformed_verdict: phase mismatch: expected {expected_phase:?}, got {:?}",
            result.phase
        )));
    }
    // 3. Enforcing admission requires complete privacy coverage.
    if require_privacy_coverage && !result.coverage.complete {
        return Err(ManagedOutcome::GatePaused(
            "malformed_verdict: incomplete coverage on allow".into(),
        ));
    }
    // 4. binding 必须非空（不得用 missing-binding 替代）
    let binding = result
        .binding
        .as_deref()
        .filter(|b| !b.is_empty())
        .ok_or_else(|| {
            ManagedOutcome::GatePaused("malformed_verdict: allow without binding".into())
        })?;
    // 5. valid_until 必须可解析（fail-closed 在 unwrap_or(0) 已处理）
    let deadline = parse_rfc3339_ms(&result.valid_until).unwrap_or(0);
    Ok((binding.to_string(), deadline))
}

/// An allow with the Core-derived endpoint must also carry the matching renderer
/// protocol. A verdict with neither endpoint nor protocol predates target binding
/// and is sent only to the explicitly configured local target (checked by caller).
fn approved_target(
    result: &ContextCheckResult,
    protocol: &str,
) -> Result<Option<reqwest::Url>, ManagedOutcome> {
    let Some(url) = result.target_endpoint.as_deref() else {
        if result.target_protocol.is_some() {
            return Err(ManagedOutcome::GatePaused(
                "malformed_verdict: missing approved target".into(),
            ));
        }
        return Ok(None);
    };
    if result.target_protocol.as_deref() != Some(protocol) {
        return Err(ManagedOutcome::GatePaused(
            "malformed_verdict: target protocol mismatch".into(),
        ));
    }
    let parsed = reqwest::Url::parse(url).map_err(|_| {
        ManagedOutcome::GatePaused("malformed_verdict: invalid approved target".into())
    })?;
    if !matches!(parsed.scheme(), "http" | "https")
        || parsed.host_str().is_none()
        || !parsed.username().is_empty()
        || parsed.password().is_some()
        || parsed.query().is_some()
        || parsed.fragment().is_some()
    {
        return Err(ManagedOutcome::GatePaused(
            "malformed_verdict: unsafe approved target".into(),
        ));
    }
    Ok(Some(parsed))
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

// The Core prepare query is limited to 8192 Unicode characters, independently
// of its output byte budget. Keep both the task introduction and the question
// following a long paste. The model request and its replay anchor stay intact.
fn bounded_prepare_query(mut query: String) -> String {
    const LIMIT: usize = 8192;
    const HEAD: usize = LIMIT / 2;
    const TAIL: usize = LIMIT - HEAD - 1; // one newline between segments
    if query.len() > LIMIT && query.chars().nth(LIMIT).is_some() {
        let head = query.char_indices().nth(HEAD);
        let tail = query.char_indices().rev().nth(TAIL - 1);
        if let (Some((start, _)), Some((end, _))) = (head, tail) {
            query.replace_range(start..end, "\n");
        }
    }
    query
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
        fn send<'a>(
            &'a self,
            _send: AdmittedSend,
        ) -> impl Future<Output = SendOutcome> + Send + 'a {
            self.0.fetch_add(1, Ordering::SeqCst);
            async { SendOutcome::NotSent(NotSentReason::ConnectRefused) }
        }

        async fn cancel(&self, _send: &AdmittedSend) {}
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
        let send = |target: &str| AdmittedSend {
            live: None,
            binding: "approved-binding".into(),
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
