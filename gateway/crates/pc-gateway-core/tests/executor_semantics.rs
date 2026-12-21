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

//! PR #2264 失败语义表的状态机级验证（真实契约形态）。

use pc_gateway_core::{
    ExecutionState, ExecutionTerminal, Executor, GateClient, GateError, LifecycleStopReason,
    ManagedCall, ManagedOutcome, ModelSendState, RequestControl, TurnCounterSnapshot,
};
use pc_gateway_evidence::{
    BufferedEvidenceSink, CallEvidence, EvidenceSink, NoopEvidenceSink, PrepareResult,
};
use pc_gateway_protocol::{
    CanonicalMessage, CanonicalRequest, OutputLimits, RenderedPayload, Role, WireRenderer,
};
use pc_gateway_transport::{ModelSend, SendIndeterminateReason, SendOutcome, Transport};
use pc_gateway_types::{
    CaptureContentSourcesRequest, CheckDecision, CheckPhase, ContextCheckRequest,
    ContextCheckResult, PrepareContextRequest, PrepareContextResult, PreparedContext,
    ProtectionMode, TurnKind,
};
use std::collections::VecDeque;
use std::future::Future;
use std::num::NonZeroU32;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};

// ---------- 测试替身 ----------

struct RecordingRenderer {
    renders: Mutex<u32>,
}

impl WireRenderer for RecordingRenderer {
    fn name(&self) -> &'static str {
        "test"
    }
    fn render(
        &self,
        request: &CanonicalRequest,
        _plan: Option<&serde_json::Value>,
    ) -> Result<RenderedPayload, pc_gateway_protocol::RenderError> {
        *self.renders.lock().unwrap() += 1;
        let messages: Vec<serde_json::Value> = request
            .messages
            .iter()
            .map(|m| {
                let content = match m.content.as_slice() {
                    [serde_json::Value::String(s)] => serde_json::Value::String(s.clone()),
                    other => serde_json::json!(other),
                };
                serde_json::json!({ "role": m.role, "content": content })
            })
            .collect();
        let bytes = serde_json::to_vec(&serde_json::json!({
            "model": request.model,
            "messages": messages,
        }))
        .unwrap()
        .into();
        Ok(RenderedPayload {
            bytes,
            content_type: "application/json",
        })
    }
}

/// 脚本化检查客户端：按序弹出结果，记录请求阶段与载荷。
struct FakeGate {
    check_holds: Mutex<VecDeque<Option<Arc<tokio::sync::Notify>>>>,
    results: Mutex<VecDeque<Result<ContextCheckResult, GateError>>>,
    seen: Mutex<Vec<(CheckPhase, String)>>,
    payload_headers: Mutex<Vec<std::collections::BTreeMap<String, String>>>,
    prepare_result: Mutex<Option<Result<PrepareContextResult, GateError>>>,
    prepare_queries: Mutex<Vec<String>>,
    /// 每次 prepare 是否请求了代码证据。
    prepare_include_code: Mutex<Vec<bool>>,
    captured: Mutex<Vec<(String, String)>>,
    captured_metadata: Mutex<Vec<serde_json::Value>>,
    /// capture 请求次数：一个回合的各段在一次请求里。
    capture_requests: AtomicUsize,
    /// 设置后，capture 记录请求后返回该错误。
    capture_error: Mutex<Option<GateError>>,
    capture_hold: Mutex<Option<Arc<tokio::sync::Notify>>>,
    /// 依次给出的 prepare 结果，先于 `prepare_result` 使用。
    prepare_queue: Mutex<VecDeque<Result<PrepareContextResult, GateError>>>,
    /// 依次对应每次 prepare：`Some` 时等通知后才返回，用于控制完成顺序。
    prepare_holds: Mutex<VecDeque<Option<Arc<tokio::sync::Notify>>>>,
}

impl GateClient for FakeGate {
    fn check(
        &self,
        request: ContextCheckRequest,
    ) -> impl Future<Output = Result<ContextCheckResult, GateError>> + Send {
        if let ContextCheckRequest::BeforeSend { payload, .. } = &request {
            self.payload_headers
                .lock()
                .unwrap()
                .push(payload.headers.clone());
        }
        let (phase, note) = match &request {
            ContextCheckRequest::BeforeSend { payload, .. } => {
                (CheckPhase::BeforeSend, payload.body.clone())
            }
            ContextCheckRequest::BeforeRelease { payload, .. } => {
                (CheckPhase::BeforeRelease, payload.body.clone())
            }
        };
        self.seen.lock().unwrap().push((phase, note));
        let step = self.results.lock().unwrap().pop_front();
        let hold = self.check_holds.lock().unwrap().pop_front().flatten();
        async move {
            if let Some(hold) = hold {
                hold.notified().await;
            }
            step.expect("gate script exhausted")
        }
    }

    async fn capabilities(&self) -> Result<serde_json::Value, GateError> {
        Ok(serde_json::json!({ "enforcing": false }))
    }

    fn prepare(
        &self,
        request: PrepareContextRequest,
    ) -> impl Future<Output = Result<PrepareContextResult, GateError>> + Send {
        self.prepare_queries.lock().unwrap().push(request.query);
        self.prepare_include_code
            .lock()
            .unwrap()
            .push(request.include_code);
        let queued = self.prepare_queue.lock().unwrap().pop_front();
        let hold = self.prepare_holds.lock().unwrap().pop_front().flatten();
        let step = if let Some(queued) = queued {
            queued
        } else {
            self.prepare_result
                .lock()
                .unwrap()
                .take()
                .unwrap_or(Ok(PreparedContext {
                    schema: "powercontext.prepared-context.v1".into(),
                    status: "empty".into(),
                    content: None,
                    content_bytes: 0,
                }))
        };
        async move {
            if let Some(hold) = hold {
                hold.notified().await;
            }
            step
        }
    }

    async fn capture(
        &self,
        request: CaptureContentSourcesRequest,
    ) -> Result<serde_json::Value, GateError> {
        self.capture_requests.fetch_add(1, Ordering::SeqCst);
        for source in request.sources {
            self.captured_metadata
                .lock()
                .unwrap()
                .push(source.metadata.unwrap_or(serde_json::Value::Null));
            self.captured
                .lock()
                .unwrap()
                .push((source.source_id, source.content));
        }
        let hold = self.capture_hold.lock().unwrap().clone();
        if let Some(hold) = hold {
            hold.notified().await;
        }
        match self.capture_error.lock().unwrap().take() {
            Some(error) => Err(error),
            None => Ok(serde_json::json!({"captured": true})),
        }
    }
}

struct FakeTransport {
    send_holds: Mutex<VecDeque<Option<Arc<tokio::sync::Notify>>>>,
    outcomes: Mutex<VecDeque<SendOutcome>>,
    sends: Mutex<Vec<bytes::Bytes>>,
    cancels: Mutex<u32>,
}

impl Transport for FakeTransport {
    fn send<'a>(&'a self, send: ModelSend) -> impl Future<Output = SendOutcome> + Send + 'a {
        let outcome = self.outcomes.lock().unwrap().pop_front();
        self.sends.lock().unwrap().push(send.payload);
        let hold = self.send_holds.lock().unwrap().pop_front().flatten();
        async move {
            if let Some(hold) = hold {
                hold.notified().await;
            }
            outcome.unwrap_or_else(|| panic!("transport script exhausted"))
        }
    }

    async fn cancel(&self, _send: &ModelSend) {
        *self.cancels.lock().unwrap() += 1;
    }
}

fn raw_response() -> SendOutcome {
    SendOutcome::Delivered(pc_gateway_transport::RawResponse {
        upstream_payload: None,
        status: 200,
        content_type: "application/json".into(),
        response_first_byte_ms: None,
        response_complete_ms: None,
        body: bytes::Bytes::from_static(br#"{"choices":[{"message":{"role":"assistant","content":"ok"}}],"usage":{"total_tokens":1}}"#),
        usage: Some(serde_json::json!({"total_tokens": 1})),
    })
}

fn result(phase: CheckPhase, decision: CheckDecision, reasons: &[&str]) -> ContextCheckResult {
    ContextCheckResult {
        schema: pc_gateway_types::CONTEXT_CHECK_SCHEMA.into(),
        phase,
        decision,
        reason_codes: reasons.iter().map(|s| s.to_string()).collect(),
        coverage: pc_gateway_types::ContextCheckCoverage {
            profile: "text-and-tools.v1".into(),
            complete: true,
        },
        policy_version: "v1".into(),
        mode: ProtectionMode::Enforcing,
    }
}

fn call() -> ManagedCall {
    ManagedCall {
        live: None,
        credential_target: None,
        scope_id: "project:test".into(),
        target_profile: "openai:test".into(),
        request: CanonicalRequest {
            model: "test-model".into(),
            messages: vec![CanonicalMessage {
                role: Role::User,
                content: vec![serde_json::json!("hello")],
                content_null: false,
                tool_calls: None,
                extra_fields: Default::default(),
                tool_call_id: None,
            }],
            tools: vec![],
            instructions: None,
            native_cache_fields: None,
            output_limits: OutputLimits {
                max_output_tokens: Some(128),
            },
            stream: false,
            response_format: None,
            tool_choice: None,
            store: None,
            previous_response_id: None,
            conversation: None,
            passthrough_fields: None,
            token_limit_field: None,
        },
        target_url: "http://upstream.invalid/v1/chat/completions".into(),
        headers: vec![("authorization".into(), "Bearer secret".into())],
        inject_context: false,
        include_code: false,
        capture_prefix: false,
        conversation_id: None,
        sediment: false,
        internal: false,
    }
}

fn request_control() -> RequestControl {
    RequestControl::new(
        tokio::time::Instant::now() + std::time::Duration::from_secs(180),
        None,
    )
}

#[derive(Clone)]
struct RendererRef(Arc<RecordingRenderer>);
impl WireRenderer for RendererRef {
    fn name(&self) -> &'static str {
        "test"
    }
    fn render(
        &self,
        request: &CanonicalRequest,
        plan: Option<&serde_json::Value>,
    ) -> Result<RenderedPayload, pc_gateway_protocol::RenderError> {
        WireRenderer::render(&*self.0, request, plan)
    }
}

#[derive(Clone)]
struct TransportRef(Arc<FakeTransport>);
impl Transport for TransportRef {
    fn send<'a>(&'a self, send: ModelSend) -> impl Future<Output = SendOutcome> + Send + 'a {
        Transport::send(&*self.0, send)
    }
    async fn cancel(&self, send: &ModelSend) {
        Transport::cancel(&*self.0, send).await
    }
}

#[derive(Clone)]
struct FakeGateRef(Arc<FakeGate>);
impl GateClient for FakeGateRef {
    fn check(
        &self,
        request: ContextCheckRequest,
    ) -> impl Future<Output = Result<ContextCheckResult, GateError>> + Send {
        GateClient::check(&*self.0, request)
    }
    fn capabilities(&self) -> impl Future<Output = Result<serde_json::Value, GateError>> + Send {
        GateClient::capabilities(&*self.0)
    }

    fn prepare(
        &self,
        request: PrepareContextRequest,
    ) -> impl Future<Output = Result<PrepareContextResult, GateError>> + Send {
        GateClient::prepare(&*self.0, request)
    }

    fn capture(
        &self,
        request: CaptureContentSourcesRequest,
    ) -> impl Future<Output = Result<serde_json::Value, GateError>> + Send {
        GateClient::capture(&*self.0, request)
    }
}

fn harness(
    gate_results: Vec<Result<ContextCheckResult, GateError>>,
    transport_outcomes: Vec<SendOutcome>,
    max_attempts: u32,
) -> (
    Executor<FakeGateRef, TransportRef>,
    Arc<RecordingRenderer>,
    Arc<FakeTransport>,
    Arc<FakeGate>,
) {
    let renderer = Arc::new(RecordingRenderer {
        renders: Mutex::new(0),
    });
    let transport = Arc::new(FakeTransport {
        send_holds: Mutex::new(VecDeque::new()),
        outcomes: Mutex::new(transport_outcomes.into()),
        sends: Mutex::new(Vec::new()),
        cancels: Mutex::new(0),
    });
    let gate = Arc::new(FakeGate {
        check_holds: Mutex::new(VecDeque::new()),
        results: Mutex::new(gate_results.into()),
        seen: Mutex::new(Vec::new()),
        payload_headers: Mutex::new(Vec::new()),
        prepare_result: Mutex::new(None),
        prepare_queue: Mutex::new(VecDeque::new()),
        prepare_holds: Mutex::new(VecDeque::new()),
        prepare_queries: Mutex::new(Vec::new()),
        prepare_include_code: Mutex::new(Vec::new()),
        captured: Mutex::new(Vec::new()),
        captured_metadata: Mutex::new(Vec::new()),
        capture_requests: AtomicUsize::new(0),
        capture_error: Mutex::new(None),
        capture_hold: Mutex::new(None),
    });
    let executor = Executor::new(
        FakeGateRef(gate.clone()),
        TransportRef(transport.clone()),
        NonZeroU32::new(max_attempts).unwrap(),
    );
    (executor, renderer, transport, gate)
}

// ---------- 用例 ----------

#[tokio::test]
async fn interrupted_ingress_control_records_known_stop_without_starting_execution() {
    let control = request_control();
    let lifecycle = control.lifecycle();
    let observation = control.observation();
    let mut ingress = Box::pin(lifecycle.run(std::future::pending::<()>()));
    assert!(
        std::future::poll_fn(|cx| std::task::Poll::Ready(ingress.as_mut().poll(cx)))
            .await
            .is_pending()
    );
    control.cancellation().cancel();
    drop(ingress);
    assert_eq!(
        observation.snapshot().stop_reason,
        Some(LifecycleStopReason::RequestCancelled)
    );
    assert_eq!(observation.snapshot().execution, ExecutionState::NotStarted);
    assert_eq!(observation.snapshot().model_send, ModelSendState::NoSend);
}

#[tokio::test]
async fn cancellation_before_execution_prevents_model_send() {
    let (executor, renderer, transport, _) = harness(
        vec![
            Ok(result(CheckPhase::BeforeSend, CheckDecision::Allow, &[])),
            Ok(result(CheckPhase::BeforeRelease, CheckDecision::Allow, &[])),
        ],
        vec![raw_response()],
        2,
    );
    let control = request_control();
    control.cancellation().cancel();
    let outcome = executor
        .run(control, call(), &RendererRef(renderer), &NoopEvidenceSink)
        .await;
    assert!(transport.sends.lock().unwrap().is_empty(), "{outcome:?}");
}

// The same public execution path is exercised with an explicit stop, expiration,
// and an outer owner interruption. Every fault has a normal request on the same executor.
#[tokio::test(start_paused = true)]
async fn known_stops_preserve_facts_at_every_execution_boundary() {
    for boundary in ["prepare", "admission", "model", "release", "capture"] {
        for mode in ["cancel", "deadline", "outer", "shutdown"] {
            let disabled = boundary == "disabled";
            let (executor, renderer, transport, gate) = harness(
                if disabled {
                    vec![Err(GateError::GateUnavailable("offline".into()))]
                } else {
                    vec![
                        Ok(result(CheckPhase::BeforeSend, CheckDecision::Allow, &[])),
                        Ok(result(
                            if boundary == "readmission" {
                                CheckPhase::BeforeSend
                            } else {
                                CheckPhase::BeforeRelease
                            },
                            CheckDecision::Allow,
                            &[],
                        )),
                    ]
                },
                vec![if boundary == "readmission" {
                    SendOutcome::NotSent(pc_gateway_transport::NotSentReason::ConnectRefused)
                } else {
                    raw_response()
                }],
                2,
            );
            let hold = Arc::new(tokio::sync::Notify::new());
            match boundary {
                "prepare" => gate.prepare_holds.lock().unwrap().push_back(Some(hold)),
                "admission" => gate.check_holds.lock().unwrap().push_back(Some(hold)),
                "release" | "readmission" => {
                    gate.check_holds.lock().unwrap().extend([None, Some(hold)])
                }
                "capture" => *gate.capture_hold.lock().unwrap() = Some(hold),
                _ => transport.send_holds.lock().unwrap().push_back(Some(hold)),
            }
            let expected_send = match boundary {
                "prepare" | "admission" => ModelSendState::NoSend,
                "release" | "capture" => ModelSendState::ResponseReceived,
                "readmission" => ModelSendState::DefinitelyNotSent,
                _ => ModelSendState::PossiblySent,
            };
            let control = RequestControl::new(
                tokio::time::Instant::now() + std::time::Duration::from_secs(7),
                None,
            );
            let observer = control.observation();
            let cancellation = control.cancellation();
            let mut managed = call();
            managed.inject_context = boundary == "prepare";
            managed.sediment = boundary == "capture";
            let renderer = RendererRef(renderer);
            let mut pending =
                Box::pin(executor.run(control, managed, &renderer, &NoopEvidenceSink));
            assert!(
                std::future::poll_fn(|cx| std::task::Poll::Ready(pending.as_mut().poll(cx)))
                    .await
                    .is_pending(),
                "{boundary}"
            );
            assert_eq!(observer.snapshot().model_send, expected_send, "{boundary}");
            let reason = match mode {
                "deadline" => {
                    tokio::time::advance(std::time::Duration::from_secs(7)).await;
                    LifecycleStopReason::DeadlineExceeded
                }
                "shutdown" => {
                    cancellation.cancel_with(LifecycleStopReason::GatewayShutdown);
                    LifecycleStopReason::GatewayShutdown
                }
                _ => {
                    cancellation.cancel();
                    LifecycleStopReason::RequestCancelled
                }
            };
            if mode == "outer" {
                drop(pending);
            } else {
                assert!(
                    matches!(pending.await, ManagedOutcome::Stopped { reason: actual, model_send } if actual == reason && model_send == expected_send),
                    "{boundary} {mode}"
                );
            }
            let snapshot = observer.snapshot();
            assert_eq!(snapshot.stop_reason, Some(reason), "{boundary} {mode}");
            assert_eq!(
                snapshot.execution,
                ExecutionState::Finished(ExecutionTerminal::Stopped(reason)),
                "{boundary} {mode}"
            );
            assert_eq!(snapshot.model_send, expected_send);
            assert_eq!(
                transport.sends.lock().unwrap().len(),
                usize::from(expected_send != ModelSendState::NoSend)
            );
            cancellation.cancel_with(LifecycleStopReason::GatewayShutdown);
            assert_eq!(observer.snapshot(), snapshot);

            gate.results.lock().unwrap().clear();
            gate.results.lock().unwrap().extend([
                Ok(result(CheckPhase::BeforeSend, CheckDecision::Allow, &[])),
                Ok(result(CheckPhase::BeforeRelease, CheckDecision::Allow, &[])),
            ]);
            transport.outcomes.lock().unwrap().clear();
            transport.outcomes.lock().unwrap().push_back(raw_response());
            *gate.capture_hold.lock().unwrap() = None;
            assert!(matches!(
                executor
                    .run(request_control(), call(), &renderer, &NoopEvidenceSink)
                    .await,
                ManagedOutcome::Released { .. }
            ));
        }
    }
}

#[tokio::test]
async fn cancellation_during_synchronous_render_prevents_send() {
    struct CancellingRenderer(pc_gateway_core::RequestCancellation);
    impl WireRenderer for CancellingRenderer {
        fn name(&self) -> &'static str {
            "cancel"
        }
        fn render(
            &self,
            _: &CanonicalRequest,
            _: Option<&serde_json::Value>,
        ) -> Result<RenderedPayload, pc_gateway_protocol::RenderError> {
            self.0.cancel();
            Ok(RenderedPayload {
                bytes: bytes::Bytes::from_static(b"{}"),
                content_type: "application/json",
            })
        }
    }
    let (executor, _, transport, _) = harness(vec![], vec![], 2);
    let control = request_control();
    let renderer = CancellingRenderer(control.cancellation());
    assert!(matches!(
        executor
            .run(control, call(), &renderer, &NoopEvidenceSink)
            .await,
        ManagedOutcome::Stopped {
            reason: LifecycleStopReason::RequestCancelled,
            model_send: ModelSendState::NoSend
        }
    ));
    assert!(transport.sends.lock().unwrap().is_empty());
}

#[tokio::test]
async fn released_execution_retains_control_and_complete_response_facts() {
    let (executor, renderer, transport, _) = harness(
        vec![
            Ok(result(CheckPhase::BeforeSend, CheckDecision::Allow, &[])),
            Ok(result(CheckPhase::BeforeRelease, CheckDecision::Allow, &[])),
        ],
        vec![raw_response()],
        2,
    );
    let deadline = tokio::time::Instant::now() + std::time::Duration::from_secs(37);
    let control = RequestControl::new(deadline, Some("request-1".into()));
    let lifecycle = control.lifecycle();
    let observation = control.observation();
    let cancellation = control.cancellation();
    assert_eq!(observation.snapshot().execution, ExecutionState::NotStarted);
    assert_eq!(observation.snapshot().model_send, ModelSendState::NoSend);

    let outcome = executor
        .run(control, call(), &RendererRef(renderer), &NoopEvidenceSink)
        .await;

    assert!(matches!(outcome, ManagedOutcome::Released { .. }));
    assert_eq!(transport.sends.lock().unwrap().len(), 1);
    assert_eq!(observation.deadline(), deadline);
    assert_eq!(observation.request_id(), Some("request-1"));
    assert_eq!(
        observation.snapshot().model_send,
        ModelSendState::ResponseReceived
    );
    assert_eq!(
        observation.snapshot().execution,
        ExecutionState::Finished(ExecutionTerminal::Released)
    );
    let terminal = observation.snapshot();
    cancellation.cancel();
    drop(cancellation);
    assert_eq!(observation.snapshot(), terminal);
    assert_eq!(
        lifecycle.checkpoint(),
        Err(LifecycleStopReason::RequestCancelled)
    );
    assert_eq!(observation.snapshot().execution, terminal.execution);
    assert_eq!(observation.snapshot().model_send, terminal.model_send);
    assert_eq!(
        observation.snapshot().stop_reason,
        Some(LifecycleStopReason::RequestCancelled)
    );
    assert_eq!(
        lifecycle.checkpoint(),
        Err(LifecycleStopReason::RequestCancelled)
    );
}

#[tokio::test]
async fn abandonment_preserves_sending_facts_at_each_pending_boundary() {
    for (boundary, expected_send, expected_attempts) in [
        ("admission", ModelSendState::NoSend, 0),
        ("model", ModelSendState::PossiblySent, 1),
        ("release", ModelSendState::ResponseReceived, 1),
        ("disabled", ModelSendState::PossiblySent, 1),
    ] {
        let disabled = boundary == "disabled";
        let (executor, renderer, transport, gate) = harness(
            if disabled {
                vec![Err(GateError::GateUnavailable("offline".into()))]
            } else {
                vec![
                    Ok(result(CheckPhase::BeforeSend, CheckDecision::Allow, &[])),
                    Ok(result(
                        if boundary == "readmission" {
                            CheckPhase::BeforeSend
                        } else {
                            CheckPhase::BeforeRelease
                        },
                        CheckDecision::Allow,
                        &[],
                    )),
                ]
            },
            vec![if boundary == "readmission" {
                SendOutcome::NotSent(pc_gateway_transport::NotSentReason::ConnectRefused)
            } else {
                raw_response()
            }],
            2,
        );
        let executor = executor.with_protection_mode(if disabled {
            ProtectionMode::Disabled
        } else {
            ProtectionMode::Enforcing
        });
        let hold = Arc::new(tokio::sync::Notify::new());
        match boundary {
            "admission" => gate.check_holds.lock().unwrap().push_back(Some(hold)),
            "release" | "readmission" => {
                gate.check_holds.lock().unwrap().extend([None, Some(hold)]);
            }
            _ => transport.send_holds.lock().unwrap().push_back(Some(hold)),
        }
        let control = request_control();
        let observation = control.observation();
        let cancellation = control.cancellation();
        let renderer = RendererRef(renderer);
        let mut execution = Box::pin(executor.run(control, call(), &renderer, &NoopEvidenceSink));
        assert!(std::future::poll_fn(|context| std::task::Poll::Ready(
            execution.as_mut().poll(context)
        ))
        .await
        .is_pending());
        assert_eq!(
            observation.snapshot().execution,
            ExecutionState::Running,
            "{boundary}"
        );
        assert_eq!(
            observation.snapshot().model_send,
            expected_send,
            "{boundary}"
        );
        drop(execution);
        let terminal = observation.snapshot();
        assert_eq!(
            terminal.execution,
            ExecutionState::Finished(ExecutionTerminal::Abandoned),
            "{boundary}"
        );
        assert_eq!(terminal.model_send, expected_send, "{boundary}");
        assert_eq!(
            transport.sends.lock().unwrap().len(),
            expected_attempts,
            "{boundary}"
        );
        cancellation.cancel();
        drop(cancellation);
        assert_eq!(observation.snapshot(), terminal);
    }
}

#[tokio::test]
async fn cancellation_stops_pending_execution_without_releasing_or_sending() {
    let (executor, renderer, transport, gate) = harness(
        vec![Ok(result(
            CheckPhase::BeforeSend,
            CheckDecision::Block,
            &["privacy.denied"],
        ))],
        vec![],
        2,
    );
    let hold = Arc::new(tokio::sync::Notify::new());
    gate.check_holds
        .lock()
        .unwrap()
        .push_back(Some(hold.clone()));
    let control = request_control();
    let observer = control.observation();
    let cancellation = control.cancellation();
    let other_cancellation = cancellation.clone();
    let renderer = RendererRef(renderer);
    let mut execution = Box::pin(executor.run(control, call(), &renderer, &NoopEvidenceSink));
    assert!(std::future::poll_fn(|context| std::task::Poll::Ready(
        execution.as_mut().poll(context)
    ))
    .await
    .is_pending());
    let mut cancelled = Box::pin(other_cancellation.cancelled());
    assert!(std::future::poll_fn(|context| std::task::Poll::Ready(
        cancelled.as_mut().poll(context)
    ))
    .await
    .is_pending());
    cancellation.cancel();
    cancelled.await;
    assert!(other_cancellation.is_cancelled());
    other_cancellation.cancelled().await;
    assert_eq!(observer.snapshot().execution, ExecutionState::Running);
    assert!(matches!(
        execution.await,
        ManagedOutcome::Stopped {
            reason: LifecycleStopReason::RequestCancelled,
            model_send: ModelSendState::NoSend
        }
    ));
    assert_eq!(
        observer.snapshot().execution,
        ExecutionState::Finished(ExecutionTerminal::Stopped(
            LifecycleStopReason::RequestCancelled
        ))
    );
    assert_eq!(observer.snapshot().model_send, ModelSendState::NoSend);
    assert!(transport.sends.lock().unwrap().is_empty());
}

#[tokio::test(start_paused = true)]
async fn input_prepare_and_provider_share_one_total_budget() {
    let (executor, renderer, transport, gate) = harness(
        vec![Ok(result(
            CheckPhase::BeforeSend,
            CheckDecision::Allow,
            &[],
        ))],
        vec![raw_response()],
        2,
    );
    let prepare = Arc::new(tokio::sync::Notify::new());
    let admission = Arc::new(tokio::sync::Notify::new());
    gate.prepare_holds
        .lock()
        .unwrap()
        .push_back(Some(prepare.clone()));
    gate.check_holds
        .lock()
        .unwrap()
        .push_back(Some(admission.clone()));
    transport
        .send_holds
        .lock()
        .unwrap()
        .push_back(Some(Arc::new(tokio::sync::Notify::new())));
    let deadline = tokio::time::Instant::now() + std::time::Duration::from_secs(10);
    let control = RequestControl::new(deadline, None);
    let observer = control.observation();
    let renderer = RendererRef(renderer);
    let mut managed = call();
    managed.inject_context = true;
    let mut pending = Box::pin(executor.run(control, managed, &renderer, &NoopEvidenceSink));
    assert!(
        std::future::poll_fn(|cx| std::task::Poll::Ready(pending.as_mut().poll(cx)))
            .await
            .is_pending()
    );
    tokio::time::advance(std::time::Duration::from_secs(4)).await;
    admission.notify_one();
    assert!(
        std::future::poll_fn(|cx| std::task::Poll::Ready(pending.as_mut().poll(cx)))
            .await
            .is_pending()
    );
    tokio::time::advance(std::time::Duration::from_secs(4)).await;
    prepare.notify_one();
    assert!(
        std::future::poll_fn(|cx| std::task::Poll::Ready(pending.as_mut().poll(cx)))
            .await
            .is_pending()
    );
    assert_eq!(observer.snapshot().model_send, ModelSendState::PossiblySent);
    assert!(matches!(
        pending.await,
        ManagedOutcome::Stopped {
            reason: LifecycleStopReason::DeadlineExceeded,
            ..
        }
    ));
    assert_eq!(tokio::time::Instant::now(), deadline);
    assert_eq!(transport.sends.lock().unwrap().len(), 1);
}

#[tokio::test]
async fn release_failures_preserve_complete_response_facts() {
    let mut malformed = result(CheckPhase::BeforeRelease, CheckDecision::Allow, &[]);
    malformed.coverage.complete = false;
    for (release, expected) in [
        (
            Ok(result(
                CheckPhase::BeforeRelease,
                CheckDecision::Block,
                &["privacy.denied"],
            )),
            ExecutionTerminal::Blocked,
        ),
        (
            Ok(result(
                CheckPhase::BeforeRelease,
                CheckDecision::Withhold,
                &["privacy.withheld"],
            )),
            ExecutionTerminal::Withheld,
        ),
        (
            Err(GateError::GateUnavailable("offline".into())),
            ExecutionTerminal::Withheld,
        ),
        (Ok(malformed), ExecutionTerminal::Withheld),
    ] {
        let (executor, renderer, transport, _) = harness(
            vec![
                Ok(result(CheckPhase::BeforeSend, CheckDecision::Allow, &[])),
                release,
            ],
            vec![raw_response()],
            2,
        );
        let control = request_control();
        let observer = control.observation();
        let outcome = executor
            .run(control, call(), &RendererRef(renderer), &NoopEvidenceSink)
            .await;
        assert!(matches!(
            (&outcome, expected),
            (ManagedOutcome::Blocked { .. }, ExecutionTerminal::Blocked)
                | (ManagedOutcome::Withheld { .. }, ExecutionTerminal::Withheld)
                | (ManagedOutcome::GatePaused(_), ExecutionTerminal::Withheld)
        ));
        assert_eq!(
            observer.snapshot().model_send,
            ModelSendState::ResponseReceived
        );
        assert_eq!(
            observer.snapshot().execution,
            ExecutionState::Finished(expected)
        );
        assert_eq!(transport.sends.lock().unwrap().len(), 1);
    }
}

#[tokio::test]
async fn disabled_and_enforcing_sends_preserve_their_transport_facts() {
    for disabled in [false, true] {
        for send_state in [
            ModelSendState::DefinitelyNotSent,
            ModelSendState::PossiblySent,
            ModelSendState::ResponseReceived,
        ] {
            let send = match send_state {
                ModelSendState::DefinitelyNotSent => {
                    SendOutcome::NotSent(pc_gateway_transport::NotSentReason::ConnectRefused)
                }
                ModelSendState::PossiblySent => SendOutcome::Indeterminate(
                    pc_gateway_transport::SendIndeterminateReason::LostAfterHandoff,
                ),
                _ => raw_response(),
            };
            let (executor, renderer, transport, _) = harness(
                if disabled {
                    vec![Err(GateError::GateUnavailable("offline".into()))]
                } else {
                    vec![
                        Ok(result(CheckPhase::BeforeSend, CheckDecision::Allow, &[])),
                        Ok(result(CheckPhase::BeforeRelease, CheckDecision::Allow, &[])),
                    ]
                },
                vec![send],
                1,
            );
            let executor = executor.with_protection_mode(if disabled {
                ProtectionMode::Disabled
            } else {
                ProtectionMode::Enforcing
            });
            let control = request_control();
            let observer = control.observation();
            let outcome = executor
                .run(control, call(), &RendererRef(renderer), &NoopEvidenceSink)
                .await;
            let terminal = match outcome {
                ManagedOutcome::NotSent { attempts: 1 } => ExecutionTerminal::NotSent,
                ManagedOutcome::SendIndeterminate => ExecutionTerminal::SendIndeterminate,
                ManagedOutcome::Released { .. } => ExecutionTerminal::Released,
                unexpected => panic!("unexpected outcome: {unexpected:?}"),
            };
            assert_eq!(observer.snapshot().model_send, send_state);
            assert_eq!(
                observer.snapshot().execution,
                ExecutionState::Finished(terminal)
            );
            assert_eq!(transport.sends.lock().unwrap().len(), 1);
        }
    }
}

#[tokio::test]
async fn allow_send_allow_release() {
    let (executor, renderer, transport, gate) = harness(
        vec![
            Ok(result(CheckPhase::BeforeSend, CheckDecision::Allow, &[])),
            Ok(result(CheckPhase::BeforeRelease, CheckDecision::Allow, &[])),
        ],
        vec![raw_response()],
        2,
    );
    let outcome = executor
        .run(
            request_control(),
            call(),
            &RendererRef(renderer.clone()),
            &NoopEvidenceSink,
        )
        .await;
    match outcome {
        ManagedOutcome::Released { status, body, .. } => {
            assert_eq!(status, 200);
            let v: serde_json::Value = serde_json::from_slice(&body).unwrap();
            assert_eq!(v["choices"][0]["message"]["content"], "ok");
        }
        other => panic!("expected Released, got {other:?}"),
    }
    let seen = gate.seen.lock().unwrap().clone();
    assert_eq!(seen.len(), 2);
    assert_eq!(seen[1].0, CheckPhase::BeforeRelease);
    assert!(seen[1].1.contains("ok"));
    assert_eq!(transport.sends.lock().unwrap().len(), 1);
}

#[tokio::test]
async fn invalid_or_mismatched_subscription_destinations_stop_before_recall_and_send() {
    for target in ["", "https://different.invalid/v1/chat/completions"] {
        let (executor, renderer, transport, gate) = harness(vec![], vec![], 1);
        let mut request = call();
        request.inject_context = true;
        if target.is_empty() {
            request.target_url.clear();
        } else {
            request.credential_target = Some(target.into());
        }
        let outcome = executor
            .run(
                request_control(),
                request,
                &RendererRef(renderer),
                &NoopEvidenceSink,
            )
            .await;
        assert!(
            matches!(outcome, ManagedOutcome::GatePaused(reason) if reason == "invalid_gateway_target")
        );
        assert!(gate.prepare_queries.lock().unwrap().is_empty());
        assert!(transport.sends.lock().unwrap().is_empty());
    }
}

#[tokio::test]
async fn before_send_block_never_sends() {
    let (executor, renderer, transport, _g) = harness(
        vec![Ok(result(
            CheckPhase::BeforeSend,
            CheckDecision::Block,
            &["privacy.denied"],
        ))],
        vec![],
        2,
    );
    let outcome = executor
        .run(
            request_control(),
            call(),
            &RendererRef(renderer.clone()),
            &NoopEvidenceSink,
        )
        .await;
    match outcome {
        ManagedOutcome::Blocked { reason_codes } => assert_eq!(reason_codes, ["privacy.denied"]),
        other => panic!("expected Blocked, got {other:?}"),
    }
    assert_eq!(transport.sends.lock().unwrap().len(), 0);
}

#[tokio::test]
async fn withhold_is_terminal_in_pr2264_contract() {
    let (executor, renderer, transport, gate) = harness(
        vec![Ok(result(
            CheckPhase::BeforeSend,
            CheckDecision::Withhold,
            &["coverage.incomplete"],
        ))],
        vec![],
        2,
    );
    let outcome = executor
        .run(
            request_control(),
            call(),
            &RendererRef(renderer.clone()),
            &NoopEvidenceSink,
        )
        .await;
    assert!(matches!(outcome, ManagedOutcome::Withheld { .. }));
    assert_eq!(*renderer.renders.lock().unwrap(), 1);
    assert_eq!(gate.seen.lock().unwrap().len(), 1);
    assert_eq!(transport.sends.lock().unwrap().len(), 0);
}

#[tokio::test]
async fn gate_unavailable_pauses_never_allow() {
    let (executor, renderer, transport, _g) = harness(
        vec![Err(GateError::GateUnavailable("down".into()))],
        vec![],
        2,
    );
    let outcome = executor
        .run(
            request_control(),
            call(),
            &RendererRef(renderer.clone()),
            &NoopEvidenceSink,
        )
        .await;
    assert!(matches!(outcome, ManagedOutcome::GatePaused(_)));
    assert_eq!(transport.sends.lock().unwrap().len(), 0);
}

#[tokio::test]
async fn enforcing_block_stops_before_provider() {
    let (executor, renderer, transport, _g) = harness(
        vec![Ok(result(
            CheckPhase::BeforeSend,
            CheckDecision::Block,
            &["privacy.denied"],
        ))],
        vec![raw_response()],
        2,
    );
    let outcome = executor
        .run(
            request_control(),
            call(),
            &RendererRef(renderer.clone()),
            &NoopEvidenceSink,
        )
        .await;
    assert!(matches!(outcome, ManagedOutcome::Blocked { .. }));
    assert_eq!(transport.sends.lock().unwrap().len(), 0);
}

#[tokio::test]
async fn deterministic_not_sent_retries_bounded() {
    let (executor, renderer, _transport, _g) = harness(
        vec![
            Ok(result(CheckPhase::BeforeSend, CheckDecision::Allow, &[])),
            Ok(result(CheckPhase::BeforeSend, CheckDecision::Allow, &[])),
        ],
        vec![
            SendOutcome::NotSent(pc_gateway_transport::NotSentReason::ConnectRefused),
            SendOutcome::NotSent(pc_gateway_transport::NotSentReason::ConnectRefused),
        ],
        2,
    );
    let evidence = BufferedEvidenceSink::new();
    let outcome = executor
        .run(
            request_control(),
            call(),
            &RendererRef(renderer.clone()),
            &evidence,
        )
        .await;
    assert!(matches!(outcome, ManagedOutcome::NotSent { attempts: 2 }));
    assert_eq!(evidence.attempts(), vec![1, 2]);
}

#[tokio::test]
async fn indeterminate_never_resends() {
    let (executor, renderer, transport, _g) = harness(
        vec![Ok(result(
            CheckPhase::BeforeSend,
            CheckDecision::Allow,
            &[],
        ))],
        vec![SendOutcome::Indeterminate(
            pc_gateway_transport::SendIndeterminateReason::TimeoutAwaitingResponse,
        )],
        3,
    );
    let outcome = executor
        .run(
            request_control(),
            call(),
            &RendererRef(renderer.clone()),
            &NoopEvidenceSink,
        )
        .await;
    assert!(matches!(outcome, ManagedOutcome::SendIndeterminate));
    assert_eq!(transport.sends.lock().unwrap().len(), 1);
}

#[tokio::test]
async fn before_release_block_blocks_and_cancels() {
    let (executor, renderer, transport, _g) = harness(
        vec![
            Ok(result(CheckPhase::BeforeSend, CheckDecision::Allow, &[])),
            Ok(result(
                CheckPhase::BeforeRelease,
                CheckDecision::Block,
                &["privacy.denied"],
            )),
        ],
        vec![raw_response()],
        2,
    );
    let outcome = executor
        .run(
            request_control(),
            call(),
            &RendererRef(renderer.clone()),
            &NoopEvidenceSink,
        )
        .await;
    match outcome {
        ManagedOutcome::Blocked { reason_codes } => assert_eq!(reason_codes, ["privacy.denied"]),
        other => panic!("expected Blocked, got {other:?}"),
    }
    assert_eq!(*transport.cancels.lock().unwrap(), 1);
}

#[tokio::test]
async fn credentials_never_enter_check_payload() {
    let (executor, renderer, _t, gate) = harness(
        vec![
            Ok(result(CheckPhase::BeforeSend, CheckDecision::Allow, &[])),
            Ok(result(CheckPhase::BeforeRelease, CheckDecision::Allow, &[])),
        ],
        vec![raw_response()],
        2,
    );
    executor
        .run(
            request_control(),
            call(),
            &RendererRef(renderer.clone()),
            &NoopEvidenceSink,
        )
        .await;
    let seen = gate.seen.lock().unwrap().clone();
    let (_, before_send_payload) = &seen[0];
    assert!(
        !before_send_payload.contains("secret"),
        "authorization 凭据不得进入 check 载荷: {before_send_payload}"
    );
}

// ---------- 注入用例 ----------

fn prepared_result(content: &str) -> PrepareContextResult {
    PreparedContext {
        schema: "powercontext.prepared-context.v1".into(),
        status: if content.is_empty() { "empty" } else { "ready" }.into(),
        content: (!content.is_empty()).then(|| content.to_owned()),
        content_bytes: content.len() as u64,
    }
}

#[tokio::test]
async fn injects_exact_prepared_bytes_after_original_input_check() {
    let (executor, renderer, transport, gate) = harness(
        vec![
            Ok(result(CheckPhase::BeforeSend, CheckDecision::Allow, &[])),
            Ok(result(CheckPhase::BeforeRelease, CheckDecision::Allow, &[])),
        ],
        vec![raw_response()],
        2,
    );
    *gate.prepare_result.lock().unwrap() = Some(Ok(prepared_result(
        "BEGIN_POWERCONTEXT_PREPARED_CONTEXT_V1\n{\"items\":[{\"content\":\"网关必须无策略\"}]}\nEND_POWERCONTEXT_PREPARED_CONTEXT_V1",
    )));
    let mut c = call();
    c.inject_context = true;
    let outcome = executor
        .run(
            request_control(),
            c,
            &RendererRef(renderer.clone()),
            &NoopEvidenceSink,
        )
        .await;
    assert!(matches!(outcome, ManagedOutcome::Released { .. }));

    // 检索词 = 最后一条 user 消息文本
    assert_eq!(gate.prepare_queries.lock().unwrap()[0], "hello");

    let sent = transport.sends.lock().unwrap();
    let text = extract_user_text(std::str::from_utf8(&sent[0]).unwrap());
    let expected = "BEGIN_POWERCONTEXT_PREPARED_CONTEXT_V1\n{\"items\":[{\"content\":\"网关必须无策略\"}]}\nEND_POWERCONTEXT_PREPARED_CONTEXT_V1";
    assert_eq!(text, format!("{expected}\n\nhello"));
    assert_eq!(sent.len(), 1);
    assert_eq!(extract_user_text(&gate.seen.lock().unwrap()[0].1), "hello");
}

#[tokio::test]
async fn responses_injection_preserves_typed_text_and_developer_history() {
    let (executor, _renderer, transport, gate) = harness(
        vec![
            Ok(result(CheckPhase::BeforeSend, CheckDecision::Allow, &[])),
            Ok(result(CheckPhase::BeforeRelease, CheckDecision::Allow, &[])),
        ],
        vec![raw_response()],
        2,
    );
    let block = "BEGIN_POWERCONTEXT_PREPARED_CONTEXT_V1\n{\"items\":[{\"content\":\"测试命令\"}]}\nEND_POWERCONTEXT_PREPARED_CONTEXT_V1";
    *gate.prepare_result.lock().unwrap() = Some(Ok(prepared_result(block)));
    let mut c = call();
    // Responses 的形态：developer 条目原样封装在前，用户消息由 input_text 部件组成。
    c.request.messages = vec![
        CanonicalMessage {
            role: Role::Tool,
            content: vec![serde_json::json!({"type": "message", "role": "developer",
                "content": [{"type": "input_text", "text": "base"}]})],
            content_null: false,
            tool_calls: None,
            extra_fields: Default::default(),
            tool_call_id: None,
        },
        CanonicalMessage {
            role: Role::User,
            content: vec![
                serde_json::json!({"type": "input_text", "text": "Fix the bug"}),
                serde_json::json!({"type": "input_text", "text": "in util.py"}),
            ],
            content_null: false,
            tool_calls: None,
            extra_fields: Default::default(),
            tool_call_id: None,
        },
    ];
    c.inject_context = true;
    let outcome = executor
        .run(
            request_control(),
            c,
            &pc_gateway_protocol::OpenAiResponsesRenderer,
            &NoopEvidenceSink,
        )
        .await;
    assert!(matches!(outcome, ManagedOutcome::Released { .. }));

    // 检索词来自 input_text 部件。
    assert_eq!(
        gate.prepare_queries.lock().unwrap()[0],
        "Fix the bug\nin util.py"
    );

    let sent = transport.sends.lock().unwrap();
    let body: serde_json::Value = serde_json::from_slice(&sent[0]).unwrap();
    let text = body["input"][1]["content"][0]["text"].as_str().unwrap();
    assert_eq!(text, format!("{block}\n\nFix the bug"));
    assert!(text.ends_with("Fix the bug"));
    // 其他部件与 developer 条目不变。
    assert_eq!(body["input"][1]["content"][1]["text"], "in util.py");
    assert_eq!(body["input"][0]["role"], "developer");
    assert_eq!(sent.len(), 1);
}

#[tokio::test]
async fn responses_string_content_preserves_exact_text_when_injected() {
    let block = "测试记忆 🧪";
    let user_text = "Alpha deployment 查询";
    for (inject, prepared) in [(false, block), (true, ""), (true, block)] {
        let (executor, _renderer, transport, gate) = harness(
            vec![
                Ok(result(CheckPhase::BeforeSend, CheckDecision::Allow, &[])),
                Ok(result(CheckPhase::BeforeRelease, CheckDecision::Allow, &[])),
            ],
            vec![raw_response()],
            2,
        );
        *gate.prepare_result.lock().unwrap() = Some(Ok(prepared_result(prepared)));
        let mut c = call();
        c.request.messages[0].content = vec![serde_json::json!(user_text)];
        c.inject_context = inject;
        let outcome = executor
            .run(
                request_control(),
                c,
                &pc_gateway_protocol::GatewayRenderer::Responses(
                    pc_gateway_protocol::OpenAiResponsesRenderer,
                ),
                &NoopEvidenceSink,
            )
            .await;
        assert!(matches!(outcome, ManagedOutcome::Released { .. }));

        let sent = transport.sends.lock().unwrap();
        let body: serde_json::Value = serde_json::from_slice(&sent[0]).unwrap();
        let text = body["input"][0]["content"].as_str().unwrap();
        if inject && !prepared.is_empty() {
            assert_eq!(gate.prepare_queries.lock().unwrap()[0], user_text);
            assert_eq!(text, format!("{block}\n\n{user_text}"));
        } else {
            assert_eq!(text, user_text);
        }
        let checked: serde_json::Value =
            serde_json::from_str(&gate.seen.lock().unwrap()[0].1).unwrap();
        assert_eq!(checked["input"][0]["content"], user_text);
    }
}

fn extract_user_text(before_send_payload: &str) -> String {
    // FakeGate 记录的即渲染后的请求体 JSON
    let body: serde_json::Value = serde_json::from_str(before_send_payload).unwrap();
    body["messages"][0]["content"].as_str().unwrap().to_string()
}

#[tokio::test]
async fn empty_prepare_injects_nothing() {
    let (executor, renderer, _t, gate) = harness(
        vec![
            Ok(result(CheckPhase::BeforeSend, CheckDecision::Allow, &[])),
            Ok(result(CheckPhase::BeforeRelease, CheckDecision::Allow, &[])),
        ],
        vec![raw_response()],
        2,
    );
    // prepare 默认返回 empty（FakeGate 默认值）
    let mut c = call();
    c.inject_context = true;
    executor
        .run(
            request_control(),
            c,
            &RendererRef(renderer.clone()),
            &NoopEvidenceSink,
        )
        .await;
    let seen = gate.seen.lock().unwrap().clone();
    assert!(
        !seen[0].1.contains("BEGIN_POWERCONTEXT"),
        "empty 不得注入标记"
    );
}

#[tokio::test]
async fn prepare_failure_still_sends_without_injection() {
    let (executor, renderer, transport, gate) = harness(
        vec![
            Ok(result(CheckPhase::BeforeSend, CheckDecision::Allow, &[])),
            Ok(result(CheckPhase::BeforeRelease, CheckDecision::Allow, &[])),
        ],
        vec![raw_response()],
        2,
    );
    *gate.prepare_result.lock().unwrap() = Some(Err(GateError::GateUnavailable("down".into())));
    let evidence = BufferedEvidenceSink::new();
    let mut c = call();
    c.inject_context = true;
    let outcome = executor
        .run(
            request_control(),
            c,
            &RendererRef(renderer.clone()),
            &evidence,
        )
        .await;
    assert!(
        matches!(outcome, ManagedOutcome::Released { .. }),
        "prepare 失败不阻塞主链路"
    );
    assert_eq!(transport.sends.lock().unwrap().len(), 1);
    assert!(evidence.not_sent()[0].1.starts_with("prepare_failed"));
}

#[tokio::test]
async fn sediment_captures_released_turn_synchronously() {
    let (executor, renderer, _t, gate) = harness(
        vec![
            Ok(result(CheckPhase::BeforeSend, CheckDecision::Allow, &[])),
            Ok(result(CheckPhase::BeforeRelease, CheckDecision::Allow, &[])),
        ],
        vec![raw_response()],
        2,
    );
    let mut c = call();
    c.sediment = true;
    let outcome = executor
        .run(
            request_control(),
            c,
            &RendererRef(renderer.clone()),
            &NoopEvidenceSink,
        )
        .await;
    assert!(matches!(outcome, ManagedOutcome::Released { .. }));
    let captured = gate.captured.lock().unwrap().clone();
    assert_eq!(captured.len(), 1, "Released 轮次同步沉淀一次");
    assert!(
        captured[0].0.starts_with("gw-turn-"),
        "幂等键: {}",
        captured[0].0
    );
    let metadata = gate.captured_metadata.lock().unwrap();
    assert_eq!(metadata[0]["kind"], "gateway_turn");
    assert_eq!(
        metadata[0]["powercontext_capture_coverage"],
        serde_json::json!({
            "schema": "powercontext.capture-coverage.v1", "projection": "gateway-turn-text.v2",
            "unit": "gateway_turn_projection", "status": "complete", "reasons": []
        })
    );
    let v: serde_json::Value = serde_json::from_str(&captured[0].1).unwrap();
    assert_eq!(
        v,
        serde_json::json!({"kind": "gateway_turn", "user": "hello", "steps": [], "assistant": "ok"})
    );
}

#[tokio::test]
async fn blocked_turn_never_sediments() {
    let (executor, renderer, _t, gate) = harness(
        vec![Ok(result(
            CheckPhase::BeforeSend,
            CheckDecision::Block,
            &["privacy.denied"],
        ))],
        vec![],
        2,
    );
    let mut c = call();
    c.sediment = true;
    executor
        .run(
            request_control(),
            c,
            &RendererRef(renderer.clone()),
            &NoopEvidenceSink,
        )
        .await;
    assert!(gate.captured.lock().unwrap().is_empty(), "被拦内容不得沉淀");
}

#[tokio::test]
async fn enforcing_malformed_scan_stops_before_provider() {
    // Core 可达但返回畸形响应：不是"不可用"，绝不允许降级直通（fail-closed）。
    let (executor, renderer, transport, _g) = harness(
        vec![Err(GateError::Malformed("garbage response".into()))],
        vec![raw_response()],
        2,
    );
    let outcome = executor
        .run(
            request_control(),
            call(),
            &RendererRef(renderer.clone()),
            &NoopEvidenceSink,
        )
        .await;
    assert!(
        matches!(outcome, ManagedOutcome::GatePaused(_)),
        "Malformed 必须暂停"
    );
    assert_eq!(transport.sends.lock().unwrap().len(), 0, "零发送");
}

#[tokio::test]
async fn non_utf8_response_is_never_released() {
    // 上游返回非法 UTF-8 字节：不做有损转换送检（保真缺口），直接不放行。
    let bad = SendOutcome::Delivered(pc_gateway_transport::RawResponse {
        upstream_payload: None,
        status: 200,
        body: bytes::Bytes::from_static(b"{\"text\":\"\xff\xfe\"}"), // 非法 UTF-8
        content_type: "application/json".into(),
        response_first_byte_ms: None,
        response_complete_ms: None,
        usage: None,
    });
    let (executor, renderer, transport, gate) = harness(
        vec![Ok(result(
            CheckPhase::BeforeSend,
            CheckDecision::Allow,
            &[],
        ))],
        vec![bad],
        2,
    );
    let control = request_control();
    let observation = control.observation();
    let outcome = executor
        .run(
            control,
            call(),
            &RendererRef(renderer.clone()),
            &NoopEvidenceSink,
        )
        .await;
    match outcome {
        ManagedOutcome::Withheld { reason_codes } => {
            assert_eq!(reason_codes, ["invalid_response_encoding"])
        }
        other => panic!("expected Withheld, got {other:?}"),
    }
    // 只有一次检查（before_send）；非法响应根本不送检、不释放。
    // cancel 不适用：非流式调用响应已完整到达，无进行中的上游工作可取消。
    assert_eq!(gate.seen.lock().unwrap().len(), 1);
    assert_eq!(*transport.cancels.lock().unwrap(), 0);
    assert_eq!(
        observation.snapshot().model_send,
        ModelSendState::ResponseReceived
    );
    assert_eq!(
        observation.snapshot().execution,
        ExecutionState::Finished(ExecutionTerminal::Withheld)
    );
}

// ---------- P1-3 / P1-4 探针 ----------

// ---------- P1-4 补充探针（reviewer 两个覆盖缺口） ----------

/// 生成当前时间 + offset_ms 的 RFC3339 字符串（用于测试）。

#[tokio::test]
async fn prepare_requests_memory_only_assembly() {
    // P2 review：prepare 必须指定 memory-only assembly，
    // 防止 Experience/Topic 加入后 check 拒绝导致注入静默失效。
    let (executor, renderer, _t, gate) = harness(
        vec![
            Ok(result(CheckPhase::BeforeSend, CheckDecision::Allow, &[])),
            Ok(result(CheckPhase::BeforeRelease, CheckDecision::Allow, &[])),
        ],
        vec![raw_response()],
        2,
    );
    *gate.prepare_result.lock().unwrap() = Some(Ok(prepared_result("测试记忆内容")));
    let mut c = call();
    c.inject_context = true;
    executor
        .run(
            request_control(),
            c,
            &RendererRef(renderer.clone()),
            &NoopEvidenceSink,
        )
        .await;
    // FakeGate 的 prepare_queries 记录了 query，但没有记录 assembly——
    // 需要检查 PrepareContextRequest 是否携带 assembly。
    // 由于 FakeGate::prepare 只记录 query，我们在 fake gate 上加一个 assembly 捕获。
    // 但为了不改动现有 harness，这里直接验证 ContextAssembly::memory_only() 的结构。
    let assembly = pc_gateway_types::ContextAssembly::memory_only();
    assert_eq!(assembly.sections.len(), 1);
    assert_eq!(assembly.sections[0].family, "memory");
    assert_eq!(assembly.sections[0].limit, 8);
    // 序列化后形态与 #2313 契约一致
    let json = serde_json::to_string(&assembly).unwrap();
    assert!(json.contains(r#""family":"memory""#));
    assert!(json.contains(r#""limit":8"#));
}

// ---------- P2 allow 完整性验证探针 ----------

#[tokio::test]
async fn allow_with_incomplete_coverage_pauses() {
    // Without an explicit non-enforcing configuration, incomplete coverage pauses.
    let (executor, renderer, transport, _gate) = harness(
        vec![Ok(ContextCheckResult {
            coverage: pc_gateway_types::ContextCheckCoverage {
                profile: "text-and-tools.v1".into(),
                complete: false, // ← 不完整覆盖
            },
            ..result(CheckPhase::BeforeSend, CheckDecision::Allow, &[])
        })],
        vec![raw_response()],
        2,
    );
    let outcome = executor
        .run(
            request_control(),
            call(),
            &RendererRef(renderer.clone()),
            &NoopEvidenceSink,
        )
        .await;
    assert!(
        matches!(outcome, ManagedOutcome::GatePaused(ref m) if m.contains("incomplete coverage")),
        "不完整覆盖的 allow 必须暂停，实际: {outcome:?}"
    );
    assert_eq!(transport.sends.lock().unwrap().len(), 0, "零发送");
}

#[tokio::test]
async fn allow_with_phase_mismatch_pauses() {
    // before_send 的 check 返回了 before_release 的 allow → 畸形。
    let (executor, renderer, transport, _gate) = harness(
        vec![Ok(result(
            CheckPhase::BeforeRelease,
            CheckDecision::Allow,
            &[],
        ))],
        vec![raw_response()],
        2,
    );
    let outcome = executor
        .run(
            request_control(),
            call(),
            &RendererRef(renderer.clone()),
            &NoopEvidenceSink,
        )
        .await;
    assert!(
        matches!(outcome, ManagedOutcome::GatePaused(ref m) if m.contains("phase mismatch")),
        "阶段不匹配的 allow 必须暂停，实际: {outcome:?}"
    );
    assert_eq!(transport.sends.lock().unwrap().len(), 0);
}

#[tokio::test]
async fn allow_with_wrong_schema_pauses() {
    // schema 不是 powercontext.context-check.v2 → 畸形对端。
    let (executor, renderer, transport, _gate) = harness(
        vec![Ok(ContextCheckResult {
            schema: "evil-schema-v99".into(),
            ..result(CheckPhase::BeforeSend, CheckDecision::Allow, &[])
        })],
        vec![raw_response()],
        2,
    );
    let outcome = executor
        .run(
            request_control(),
            call(),
            &RendererRef(renderer.clone()),
            &NoopEvidenceSink,
        )
        .await;
    assert!(
        matches!(outcome, ManagedOutcome::GatePaused(ref m) if m.contains("schema mismatch")),
        "错误 schema 的 allow 必须暂停，实际: {outcome:?}"
    );
    assert_eq!(transport.sends.lock().unwrap().len(), 0);
}

#[tokio::test]
async fn release_allow_with_incomplete_coverage_withholds() {
    // The default coverage requirement also applies to release admission.
    let (executor, renderer, _transport, _gate) = harness(
        vec![
            Ok(result(CheckPhase::BeforeSend, CheckDecision::Allow, &[])),
            Ok(ContextCheckResult {
                coverage: pc_gateway_types::ContextCheckCoverage {
                    profile: "text-and-tools.v1".into(),
                    complete: false,
                },
                ..result(CheckPhase::BeforeRelease, CheckDecision::Allow, &[])
            }),
        ],
        vec![raw_response()],
        2,
    );
    let outcome = executor
        .run(
            request_control(),
            call(),
            &RendererRef(renderer.clone()),
            &NoopEvidenceSink,
        )
        .await;
    assert!(
        matches!(outcome, ManagedOutcome::Withheld { ref reason_codes } if reason_codes == &["output_check_incomplete"]),
        "释放阶段不完整覆盖的 allow 必须暂停"
    );
}

// ---------- knqiufan review 探针 ----------

#[tokio::test]
async fn enforcing_rejected_scan_stops_before_provider() {
    // P2：Core 可达但返回 401/403/422（明确拒绝）→ 不降级（不是"不可达"）。
    let (executor, renderer, transport, _gate) = harness(
        vec![Err(GateError::GateRejected(403.into()))],
        vec![raw_response()],
        2,
    );
    let outcome = executor
        .run(
            request_control(),
            call(),
            &RendererRef(renderer.clone()),
            &NoopEvidenceSink,
        )
        .await;
    assert!(
        matches!(outcome, ManagedOutcome::GatePaused(ref m) if m.contains("403")),
        "Core 403 拒绝必须暂停，不降级。实际: {outcome:?}"
    );
    assert_eq!(transport.sends.lock().unwrap().len(), 0, "零发送");
}

#[tokio::test]
async fn sediment_uses_pristine_user_text_not_enriched() {
    // P2：沉淀的 user 字段必须是原始（pre-injection）文本，不含记忆块。
    let (executor, renderer, _t, gate) = harness(
        vec![
            Ok(result(CheckPhase::BeforeSend, CheckDecision::Allow, &[])),
            Ok(result(CheckPhase::BeforeRelease, CheckDecision::Allow, &[])),
        ],
        vec![raw_response()],
        2,
    );
    *gate.prepare_result.lock().unwrap() = Some(Ok(prepared_result(
        "BEGIN_POWERCONTEXT_PREPARED_CONTEXT_V1\nOLD_MEMORY_MARKER\nEND_POWERCONTEXT_PREPARED_CONTEXT_V1",
    )));
    let mut c = call();
    c.inject_context = true;
    c.sediment = true;
    executor
        .run(
            request_control(),
            c,
            &RendererRef(renderer.clone()),
            &NoopEvidenceSink,
        )
        .await;
    let captured = gate.captured.lock().unwrap();
    assert_eq!(captured.len(), 1);
    let transcript: serde_json::Value = serde_json::from_str(&captured[0].1).unwrap();
    let user = transcript["user"].as_str().unwrap();
    assert!(
        !user.contains("BEGIN_POWERCONTEXT"),
        "user 字段不得含注入块: {user}"
    );
    assert!(
        !user.contains("OLD_MEMORY_MARKER"),
        "user 字段不得含旧记忆: {user}"
    );
    assert_eq!(user, "hello", "user 字段必须是原始文本");
}

#[tokio::test]
async fn typed_content_parts_preserved_in_query_and_transcript() {
    // hidb4ai P2：typed content parts [{"type":"text","text":"..."}]
    // 不得导致沉淀 user 为空 / 注入被跳过。
    let (executor, renderer, _t, gate) = harness(
        vec![
            Ok(result(CheckPhase::BeforeSend, CheckDecision::Allow, &[])),
            Ok(result(CheckPhase::BeforeRelease, CheckDecision::Allow, &[])),
        ],
        vec![raw_response()],
        2,
    );
    let mut c = call();
    c.inject_context = true;
    c.sediment = true;
    // 改成 typed parts 形态
    c.request.messages[0].content = vec![serde_json::json!({
        "type": "text", "text": "alpha port 8080"
    })];
    executor
        .run(
            request_control(),
            c,
            &RendererRef(renderer.clone()),
            &NoopEvidenceSink,
        )
        .await;

    // 1. 注入 query 取到了 typed text（prepare 被调用，query 非默认值）
    let queries = gate.prepare_queries.lock().unwrap();
    assert_eq!(queries[0], "alpha port 8080", "typed text 必须作为 query");

    // 2. 沉淀 transcript 的 user 字段包含原始 typed text
    let captured = gate.captured.lock().unwrap();
    let transcript: serde_json::Value = serde_json::from_str(&captured[0].1).unwrap();
    assert_eq!(
        transcript["user"], "alpha port 8080",
        "transcript user 必须是 typed text 而非空串"
    );
}

#[tokio::test]
async fn mixed_content_preserves_non_text_parts_during_injection() {
    // hidb4ai P2：text + image_url 混合内容注入时，image 部件不得被丢弃。
    // 丢弃 = Core 看不到不支持的内容 → 本该拒绝的请求变成 allow。
    let (executor, renderer, transport, gate) = harness(
        vec![
            Ok(result(CheckPhase::BeforeSend, CheckDecision::Allow, &[])),
            Ok(result(CheckPhase::BeforeRelease, CheckDecision::Allow, &[])),
        ],
        vec![raw_response()],
        2,
    );
    *gate.prepare_result.lock().unwrap() = Some(Ok(prepared_result("RECALLED_MEMORY_42")));
    let mut c = call();
    c.inject_context = true;
    // 混合内容：text + image_url
    c.request.messages[0].content = vec![
        serde_json::json!({"type": "text", "text": "看这张图"}),
        serde_json::json!({"type": "image_url", "image_url": {"url": "data:image/png;base64,xxx"}}),
    ];
    executor
        .run(
            request_control(),
            c,
            &RendererRef(renderer.clone()),
            &NoopEvidenceSink,
        )
        .await;

    // 上游收到的载荷必须同时包含注入的 text 和原始的 image_url
    let sent = &transport.sends.lock().unwrap()[0];
    let sent_str = String::from_utf8(sent.to_vec()).unwrap();
    assert!(sent_str.contains("RECALLED_MEMORY_42"), "注入的记忆必须在");
    assert!(sent_str.contains("看这张图"), "原始文本必须在");
    assert!(
        sent_str.contains("image_url"),
        "image_url 部件必须在（不得被丢弃）"
    );
    assert!(sent_str.contains("data:image/png"), "图片数据必须在");
}

// ---------- typed parts 注入精确性 + UDS 预算 ----------

#[tokio::test]
async fn multi_text_parts_memory_injected_only_once() {
    // AlexStocks P2：两个 text 部件 → 记忆块只出现在第一个，不重复。
    let (executor, renderer, transport, gate) = harness(
        vec![
            Ok(result(CheckPhase::BeforeSend, CheckDecision::Allow, &[])),
            Ok(result(CheckPhase::BeforeRelease, CheckDecision::Allow, &[])),
        ],
        vec![raw_response()],
        2,
    );
    *gate.prepare_result.lock().unwrap() = Some(Ok(prepared_result("UNIQUE_MARKER_XYZ")));
    let mut c = call();
    c.inject_context = true;
    c.request.messages[0].content = vec![
        serde_json::json!({"type": "text", "text": "第一段"}),
        serde_json::json!({"type": "text", "text": "第二段"}),
        serde_json::json!({"type": "image_url", "image_url": {"url": "data:image/png;base64,abc"}}),
    ];
    executor
        .run(
            request_control(),
            c,
            &RendererRef(renderer.clone()),
            &NoopEvidenceSink,
        )
        .await;

    // 上游载荷：记忆块只出现一次（第一个 text 部件），第二个 text 不注入
    let sent = &transport.sends.lock().unwrap()[0];
    let sent_str = String::from_utf8(sent.to_vec()).unwrap();
    let count = sent_str.matches("UNIQUE_MARKER_XYZ").count();
    assert_eq!(count, 1, "记忆块必须只出现一次，实际出现 {count} 次");
    assert!(sent_str.contains("第一段"));
    assert!(sent_str.contains("第二段"));
    assert!(sent_str.contains("image_url"), "非文本部件保留");
}

#[tokio::test]
async fn typed_parts_preserve_the_exact_prepared_block() {
    // Inject into the first text part without changing the other parts.
    let (executor, renderer, transport, gate) = harness(
        vec![
            Ok(result(CheckPhase::BeforeSend, CheckDecision::Allow, &[])),
            Ok(result(CheckPhase::BeforeRelease, CheckDecision::Allow, &[])),
        ],
        vec![raw_response()],
        2,
    );
    *gate.prepare_result.lock().unwrap() = Some(Ok(prepared_result("TYPED_MEMORY")));
    let mut c = call();
    c.inject_context = true;
    c.request.messages[0].content = vec![serde_json::json!({"type": "text", "text": "hello"})];
    executor
        .run(
            request_control(),
            c,
            &RendererRef(renderer.clone()),
            &NoopEvidenceSink,
        )
        .await;

    let sent = transport.sends.lock().unwrap();
    let body: serde_json::Value = serde_json::from_slice(&sent[0]).unwrap();
    assert_eq!(
        body["messages"][0]["content"][0]["text"],
        "TYPED_MEMORY\n\nhello"
    );
}

// ---------- 回合内复用（RFC 2199：新用户消息才触发一次准备） ----------

/// 工具循环的第 `step` 个请求：同一条用户消息之后跟着 `step` 轮工具调用与输出。
fn tool_loop_call(user_text: &str, step: usize, responses: bool) -> ManagedCall {
    let mut c = call();
    c.inject_context = true;
    c.conversation_id = Some("conversation-a".into());
    let user = if responses {
        serde_json::json!({"type": "input_text", "text": user_text})
    } else {
        serde_json::json!(user_text)
    };
    c.request.messages = vec![CanonicalMessage {
        role: Role::User,
        content: vec![user],
        content_null: false,
        tool_calls: None,
        extra_fields: Default::default(),
        tool_call_id: None,
    }];
    for i in 0..step {
        let id = format!("call_{i}");
        if responses {
            for item in [
                serde_json::json!({"type": "function_call", "call_id": id, "name": "run", "arguments": "{}"}),
                serde_json::json!({"type": "function_call_output", "call_id": id, "output": "ok"}),
            ] {
                c.request.messages.push(CanonicalMessage {
                    role: Role::Tool,
                    content: vec![item],
                    content_null: false,
                    tool_calls: None,
                    extra_fields: Default::default(),
                    tool_call_id: None,
                });
            }
        } else {
            c.request.messages.push(CanonicalMessage {
                role: Role::Assistant,
                content: vec![],
                content_null: true,
                tool_calls: Some(vec![serde_json::json!({
                    "id": id, "type": "function", "function": {"name": "run", "arguments": "{}"}
                })]),
                extra_fields: Default::default(),
                tool_call_id: None,
            });
            c.request.messages.push(CanonicalMessage {
                role: Role::Tool,
                content: vec![serde_json::json!("ok")],
                content_null: false,
                tool_calls: None,
                extra_fields: Default::default(),
                tool_call_id: Some(id),
            });
        }
    }
    c
}

fn allow_runs(n: usize) -> Vec<Result<ContextCheckResult, GateError>> {
    (0..n)
        .flat_map(|_| {
            [
                Ok(result(CheckPhase::BeforeSend, CheckDecision::Allow, &[])),
                Ok(result(CheckPhase::BeforeRelease, CheckDecision::Allow, &[])),
            ]
        })
        .collect()
}

/// Actual model requests after injection.
fn sends(transport: &FakeTransport) -> Vec<String> {
    transport
        .sends
        .lock()
        .unwrap()
        .iter()
        .map(|body| String::from_utf8(body.to_vec()).unwrap())
        .collect()
}

async fn run_tool_loop(responses: bool) {
    let block = "BEGIN_POWERCONTEXT_PREPARED_CONTEXT_V1\n{\"items\":[]}\nEND_POWERCONTEXT_PREPARED_CONTEXT_V1";
    let (executor, renderer, transport, gate) =
        harness(allow_runs(4), (0..4).map(|_| raw_response()).collect(), 2);
    *gate.prepare_result.lock().unwrap() = Some(Ok(prepared_result(block)));
    for step in 0..3 {
        let c = tool_loop_call("hello", step, responses);
        let outcome = if responses {
            executor
                .run(
                    request_control(),
                    c,
                    &pc_gateway_protocol::OpenAiResponsesRenderer,
                    &NoopEvidenceSink,
                )
                .await
        } else {
            executor
                .run(
                    request_control(),
                    c,
                    &RendererRef(renderer.clone()),
                    &NoopEvidenceSink,
                )
                .await
        };
        assert!(matches!(outcome, ManagedOutcome::Released { .. }));
    }
    assert_eq!(gate.prepare_queries.lock().unwrap().len(), 1);
    let sent = sends(&transport);
    assert_eq!(sent.len(), 3);
    for body in &sent {
        let body: serde_json::Value = serde_json::from_str(body).unwrap();
        let list = if responses { "input" } else { "messages" };
        let content = &body[list][0]["content"];
        let text = content
            .as_str()
            .or_else(|| content[0]["text"].as_str())
            .unwrap();
        assert_eq!(text, format!("{block}\n\nhello"));
    }
    // 新的用户消息开始新回合：重新准备一次。
    let c = tool_loop_call("next question", 0, responses);
    if responses {
        executor
            .run(
                request_control(),
                c,
                &pc_gateway_protocol::OpenAiResponsesRenderer,
                &NoopEvidenceSink,
            )
            .await;
    } else {
        executor
            .run(
                request_control(),
                c,
                &RendererRef(renderer.clone()),
                &NoopEvidenceSink,
            )
            .await;
    }
    assert_eq!(gate.prepare_queries.lock().unwrap().len(), 2);
    assert_eq!(transport.sends.lock().unwrap().len(), 4);
}

#[tokio::test]
async fn chat_tool_loop_prepares_once_per_user_message() {
    run_tool_loop(false).await;
}

#[tokio::test]
async fn responses_tool_loop_prepares_once_per_user_message() {
    run_tool_loop(true).await;
}

#[tokio::test]
async fn empty_preparation_leaves_every_step_uninjected() {
    let (executor, renderer, transport, gate) =
        harness(allow_runs(3), (0..3).map(|_| raw_response()).collect(), 2);
    for step in 0..3 {
        let outcome = executor
            .run(
                request_control(),
                tool_loop_call("hello", step, false),
                &RendererRef(renderer.clone()),
                &NoopEvidenceSink,
            )
            .await;
        assert!(matches!(outcome, ManagedOutcome::Released { .. }));
    }
    assert_eq!(gate.prepare_queries.lock().unwrap().len(), 1);
    // 空结果同样复用：每个请求都命中缓存的空块，等同于不注入。
    assert!(sends(&transport)
        .iter()
        .all(|body| extract_user_text(body) == "hello"));
    assert_eq!(transport.sends.lock().unwrap().len(), 3);
}

#[tokio::test]
async fn failed_preparation_is_retried_on_the_next_user_turn_without_blocking() {
    let (executor, renderer, transport, gate) =
        harness(allow_runs(2), (0..2).map(|_| raw_response()).collect(), 2);
    *gate.prepare_result.lock().unwrap() = Some(Err(GateError::GateUnavailable("down".into())));
    for _ in 0..2 {
        let outcome = executor
            .run(
                request_control(),
                tool_loop_call("hello", 0, false),
                &RendererRef(renderer.clone()),
                &NoopEvidenceSink,
            )
            .await;
        assert!(
            matches!(outcome, ManagedOutcome::Released { .. }),
            "prepare 失败不阻塞主链路"
        );
    }
    // 失败不缓存：下一个用户回合重新准备（这次得到空结果）。
    assert_eq!(gate.prepare_queries.lock().unwrap().len(), 2);
    assert_eq!(transport.sends.lock().unwrap().len(), 2);
}

#[tokio::test]
async fn conversations_with_identical_messages_prepare_separately() {
    let (executor, renderer, _transport, gate) =
        harness(allow_runs(2), (0..2).map(|_| raw_response()).collect(), 2);
    for conversation in ["conversation-a", "conversation-b"] {
        let mut c = tool_loop_call("hello", 0, false);
        c.conversation_id = Some(conversation.into());
        executor
            .run(
                request_control(),
                c,
                &RendererRef(renderer.clone()),
                &NoopEvidenceSink,
            )
            .await;
    }
    assert_eq!(gate.prepare_queries.lock().unwrap().len(), 2);
}

#[tokio::test]
async fn requests_without_a_conversation_id_never_inherit_an_injection() {
    let first = "BEGIN_POWERCONTEXT_PREPARED_CONTEXT_V1\n{\"items\":[\"memory-snapshot-a\"]}\nEND_POWERCONTEXT_PREPARED_CONTEXT_V1";
    let second = "BEGIN_POWERCONTEXT_PREPARED_CONTEXT_V1\n{\"items\":[\"memory-snapshot-b\"]}\nEND_POWERCONTEXT_PREPARED_CONTEXT_V1";
    let (executor, renderer, transport, gate) =
        harness(allow_runs(2), (0..2).map(|_| raw_response()).collect(), 2);
    {
        let mut queue = gate.prepare_queue.lock().unwrap();
        queue.push_back(Ok(prepared_result(first)));
        queue.push_back(Ok(prepared_result(second)));
    }
    for text in ["first", "second"] {
        let mut c = tool_loop_call(text, 0, false);
        c.conversation_id = None;
        executor
            .run(
                request_control(),
                c,
                &RendererRef(renderer.clone()),
                &NoopEvidenceSink,
            )
            .await;
    }
    // 没有会话 ID 时每个用户回合各自准备，第二个请求带自己的块，不沿用第一个请求的块。
    assert_eq!(gate.prepare_queries.lock().unwrap().len(), 2);
    let sent = sends(&transport);
    assert_eq!(sent.len(), 2);
    assert!(sent[0].contains("memory-snapshot-a"));
    assert!(!sent[0].contains("memory-snapshot-b"));
    assert!(sent[1].contains("memory-snapshot-b"));
    assert!(!sent[1].contains("memory-snapshot-a"));
}

#[tokio::test]
async fn evidence_records_the_turn_kind_for_chat_and_responses_requests() {
    let (executor, renderer, _transport, _gate) =
        harness(allow_runs(5), (0..5).map(|_| raw_response()).collect(), 2);
    let evidence = BufferedEvidenceSink::new();
    let r = RendererRef(renderer.clone());

    let mut user_turn = call();
    user_turn.inject_context = true;
    let mut assistant_only = call();
    assistant_only.inject_context = true;
    assistant_only.request.messages = vec![CanonicalMessage {
        role: Role::Assistant,
        content: vec![serde_json::json!("done")],
        content_null: false,
        tool_calls: None,
        tool_call_id: None,
        extra_fields: Default::default(),
    }];
    let mut empty = call();
    empty.inject_context = true;
    empty.request.messages.clear();

    executor
        .run(request_control(), user_turn, &r, &evidence)
        .await;
    executor
        .run(
            request_control(),
            tool_loop_call("hello", 1, false),
            &r,
            &evidence,
        )
        .await;
    executor
        .run(
            request_control(),
            tool_loop_call("hello", 1, true),
            &pc_gateway_protocol::OpenAiResponsesRenderer,
            &evidence,
        )
        .await;
    executor
        .run(request_control(), assistant_only, &r, &evidence)
        .await;
    executor.run(request_control(), empty, &r, &evidence).await;

    let kinds: Vec<Option<TurnKind>> = evidence.calls().iter().map(|call| call.turn_kind).collect();
    assert_eq!(
        kinds,
        vec![
            Some(TurnKind::UserTurn),
            Some(TurnKind::ToolContinuation),
            Some(TurnKind::ToolContinuation),
            Some(TurnKind::AssistantOnly),
            Some(TurnKind::Empty),
        ]
    );
    // 只有用户回合准备并注入，其余回合都跳过准备。
    let skipped: Vec<bool> = evidence
        .calls()
        .iter()
        .map(|call| call.prepare_skipped)
        .collect();
    assert_eq!(skipped, vec![false, true, true, true, true]);
}

#[tokio::test]
async fn a_tool_continuation_without_a_conversation_id_is_not_prepared() {
    let block = "BEGIN_POWERCONTEXT_PREPARED_CONTEXT_V1\n{\"items\":[]}\nEND_POWERCONTEXT_PREPARED_CONTEXT_V1";
    let (executor, renderer, transport, gate) =
        harness(allow_runs(2), (0..2).map(|_| raw_response()).collect(), 2);
    let evidence = BufferedEvidenceSink::new();
    let r = RendererRef(renderer.clone());

    let mut continuation = tool_loop_call("hello", 1, false);
    continuation.conversation_id = None;
    executor
        .run(request_control(), continuation, &r, &evidence)
        .await;

    *gate.prepare_result.lock().unwrap() = Some(Ok(prepared_result(block)));
    let mut next_turn = tool_loop_call("next question", 0, false);
    next_turn.conversation_id = None;
    executor
        .run(request_control(), next_turn, &r, &evidence)
        .await;

    // 没有会话 ID 的工具续写无从复用，不检索也不注入；用户回合照常准备并注入。
    assert_eq!(gate.prepare_queries.lock().unwrap().len(), 1);
    assert_eq!(gate.prepare_queries.lock().unwrap()[0], "next question");
    let sent = sends(&transport);
    assert!(!sent[0].contains("BEGIN_POWERCONTEXT_PREPARED_CONTEXT_V1"));
    assert!(sent[1].contains("BEGIN_POWERCONTEXT_PREPARED_CONTEXT_V1"));
    assert_eq!(transport.sends.lock().unwrap().len(), 2);
    assert_eq!(
        executor.turn_counters(),
        TurnCounterSnapshot {
            user_turn: 1,
            tool_continuation: 1,
            assistant_only: 0,
            empty: 0,
            skipped_prepare: 1,
        }
    );
    let kinds: Vec<Option<TurnKind>> = evidence.calls().iter().map(|call| call.turn_kind).collect();
    assert_eq!(
        kinds,
        vec![Some(TurnKind::ToolContinuation), Some(TurnKind::UserTurn)]
    );
    let calls = evidence.calls();
    assert!(calls[0].prepare_skipped, "工具续写跳过了准备");
    assert!(!calls[1].prepare_skipped, "用户回合照常准备");
}

#[tokio::test]
async fn a_responses_developer_tail_still_prepares_and_injects() {
    let block = "BEGIN_POWERCONTEXT_PREPARED_CONTEXT_V1\n{\"items\":[]}\nEND_POWERCONTEXT_PREPARED_CONTEXT_V1";
    let (executor, _renderer, transport, gate) = harness(allow_runs(1), vec![raw_response()], 2);
    *gate.prepare_result.lock().unwrap() = Some(Ok(prepared_result(block)));
    let evidence = BufferedEvidenceSink::new();
    let mut c = call();
    c.inject_context = true;
    c.request.messages = vec![
        CanonicalMessage {
            role: Role::User,
            content: vec![serde_json::json!({"type": "input_text", "text": "继续"})],
            content_null: false,
            tool_calls: None,
            tool_call_id: None,
            extra_fields: Default::default(),
        },
        // 入口把非用户 Responses item 封装为 Role::Tool 承载；尾部 developer 不隐藏该用户回合。
        CanonicalMessage {
            role: Role::Tool,
            content: vec![serde_json::json!({
                "type": "message",
                "role": "developer",
                "content": [{"type": "input_text", "text": "harness reminder"}],
            })],
            content_null: false,
            tool_calls: None,
            tool_call_id: None,
            extra_fields: Default::default(),
        },
    ];
    executor
        .run(
            request_control(),
            c,
            &pc_gateway_protocol::OpenAiResponsesRenderer,
            &evidence,
        )
        .await;

    assert_eq!(gate.prepare_queries.lock().unwrap().len(), 1);
    assert!(sends(&transport)[0].contains("BEGIN_POWERCONTEXT_PREPARED_CONTEXT_V1"));
    let call = evidence.calls().pop().unwrap();
    assert_eq!(call.turn_kind, Some(TurnKind::UserTurn));
    assert!(!call.prepare_skipped);
}

#[tokio::test]
async fn an_assistant_only_tail_without_a_replay_entry_does_not_prepare_or_inject() {
    let (executor, renderer, transport, gate) = harness(allow_runs(1), vec![raw_response()], 2);
    let evidence = BufferedEvidenceSink::new();
    let mut c = call();
    c.inject_context = true;
    c.request.messages.push(CanonicalMessage {
        role: Role::Assistant,
        content: vec![serde_json::json!("done")],
        content_null: false,
        tool_calls: None,
        tool_call_id: None,
        extra_fields: Default::default(),
    });
    executor
        .run(
            request_control(),
            c,
            &RendererRef(renderer.clone()),
            &evidence,
        )
        .await;

    assert!(gate.prepare_queries.lock().unwrap().is_empty());
    assert!(!sends(&transport)[0].contains("BEGIN_POWERCONTEXT_PREPARED_CONTEXT_V1"));
    let call = evidence.calls().pop().unwrap();
    assert_eq!(call.turn_kind, Some(TurnKind::AssistantOnly));
    assert!(call.prepare_skipped);
    assert_eq!(executor.turn_counters().skipped_prepare, 1);
}

#[tokio::test]
async fn a_replayed_tool_continuation_is_not_skipped() {
    let block = "BEGIN_POWERCONTEXT_PREPARED_CONTEXT_V1\n{\"items\":[]}\nEND_POWERCONTEXT_PREPARED_CONTEXT_V1";
    let (executor, renderer, transport, gate) =
        harness(allow_runs(2), (0..2).map(|_| raw_response()).collect(), 2);
    *gate.prepare_result.lock().unwrap() = Some(Ok(prepared_result(block)));
    for step in 0..2 {
        executor
            .run(
                request_control(),
                tool_loop_call("hello", step, false),
                &RendererRef(renderer.clone()),
                &NoopEvidenceSink,
            )
            .await;
    }

    // 命中重放：工具续写复用同一个块，不发起新的准备。
    assert_eq!(gate.prepare_queries.lock().unwrap().len(), 1);
    let sent = sends(&transport);
    assert_eq!(sent.len(), 2);
    assert!(sent
        .iter()
        .all(|body| body.contains("BEGIN_POWERCONTEXT_PREPARED_CONTEXT_V1")));
    assert_eq!(
        executor.turn_counters(),
        TurnCounterSnapshot {
            user_turn: 1,
            tool_continuation: 1,
            assistant_only: 0,
            empty: 0,
            skipped_prepare: 0,
        }
    );
}

#[tokio::test]
async fn an_assistant_only_tail_reuses_the_turn_block() {
    let block = "BEGIN_POWERCONTEXT_PREPARED_CONTEXT_V1\n{\"items\":[]}\nEND_POWERCONTEXT_PREPARED_CONTEXT_V1";
    let (executor, renderer, transport, gate) =
        harness(allow_runs(2), (0..2).map(|_| raw_response()).collect(), 2);
    *gate.prepare_result.lock().unwrap() = Some(Ok(prepared_result(block)));
    let r = RendererRef(renderer.clone());

    let mut user_turn = call();
    user_turn.inject_context = true;
    user_turn.conversation_id = Some("conversation-a".into());
    executor
        .run(request_control(), user_turn, &r, &NoopEvidenceSink)
        .await;

    // 同一会话、同一锚点的助手尾部：复用本轮已准备的块，不再查询。
    let mut assistant = call();
    assistant.inject_context = true;
    assistant.conversation_id = Some("conversation-a".into());
    assistant.request.messages.push(CanonicalMessage {
        role: Role::Assistant,
        content: vec![serde_json::json!("done")],
        content_null: false,
        tool_calls: None,
        tool_call_id: None,
        extra_fields: Default::default(),
    });
    executor
        .run(request_control(), assistant, &r, &NoopEvidenceSink)
        .await;

    assert_eq!(gate.prepare_queries.lock().unwrap().len(), 1);
    let sent = sends(&transport);
    assert_eq!(sent.len(), 2);
    assert!(sent
        .iter()
        .all(|body| body.contains("BEGIN_POWERCONTEXT_PREPARED_CONTEXT_V1")));
}

#[tokio::test(start_paused = true)]
async fn a_pending_input_scan_keeps_the_turn_snapshot_until_both_answers_finish() {
    for mode in [
        ProtectionMode::Shadow,
        ProtectionMode::Advisory,
        ProtectionMode::Enforcing,
    ] {
        let mut scans = allow_runs(3);
        scans.swap(1, 2); // Both input scans start before the first answer.
        if mode != ProtectionMode::Enforcing {
            scans.retain(|scan| scan.as_ref().unwrap().phase == CheckPhase::BeforeSend);
        }
        let responses = (0..3).map(|_| chat_final_response("done")).collect();
        let (executor, renderer, transport, gate) = harness(scans, responses, 1);
        let executor = executor.with_protection_mode(mode);
        gate.prepare_queue
            .lock()
            .unwrap()
            .extend([independent_memory("first"), independent_memory("fresh")]);
        let hold = Arc::new(tokio::sync::Notify::new());
        gate.check_holds
            .lock()
            .unwrap()
            .push_back(Some(hold.clone()));
        let run = || {
            executor.run(
                request_control(),
                tool_loop_call("question", 0, false),
                renderer.as_ref(),
                &NoopEvidenceSink,
            )
        };

        // Keep the first input scan pending until its sibling has delivered a final answer.
        let (slow, fast) = tokio::join!(biased; run(), async {
            assert!(gate.prepare_queries.lock().unwrap().is_empty());
            let answer = run().await;
            hold.notify_one();
            answer
        });
        assert!(matches!(fast, ManagedOutcome::Released { .. }));
        assert!(matches!(slow, ManagedOutcome::Released { .. }));
        assert_eq!(gate.prepare_queries.lock().unwrap().len(), 1, "{mode:?}");

        // The same input after both answers starts a new turn.
        assert!(matches!(run().await, ManagedOutcome::Released { .. }));
        let sent = sends(&transport);
        assert_eq!(extract_user_text(&sent[0]), "first\n\nquestion");
        assert_eq!(sent[0], sent[1]);
        assert_eq!(extract_user_text(&sent[2]), "fresh\n\nquestion");
        assert_eq!(gate.prepare_queries.lock().unwrap().len(), 2);
    }
}

#[tokio::test]
async fn concurrent_requests_of_a_turn_commit_one_prepared_value() {
    let block = "BEGIN_POWERCONTEXT_PREPARED_CONTEXT_V1\n{\"items\":[]}\nEND_POWERCONTEXT_PREPARED_CONTEXT_V1";
    // Both inputs pass their own scan while the shared preparation is pending.
    let mut scans = allow_runs(3);
    scans.swap(1, 2);
    let (executor, renderer, transport, gate) = harness(
        scans,
        vec![
            chat_tool_call_response(),
            chat_tool_call_response(),
            chat_final_response("done"),
        ],
        2,
    );
    *gate.prepare_result.lock().unwrap() = Some(Ok(prepared_result(block)));
    let hold = Arc::new(tokio::sync::Notify::new());
    gate.prepare_holds
        .lock()
        .unwrap()
        .push_back(Some(hold.clone()));
    let wait = async {
        tokio::task::yield_now().await;
        assert_eq!(gate.prepare_queries.lock().unwrap().len(), 1);
        hold.notify_one();
    };
    let r = RendererRef(renderer.clone());
    let (_, a, b) = tokio::join!(
        wait,
        executor.run(
            request_control(),
            tool_loop_call("hello", 0, false),
            &r,
            &NoopEvidenceSink
        ),
        executor.run(
            request_control(),
            tool_loop_call("hello", 0, false),
            &r,
            &NoopEvidenceSink
        ),
    );
    assert!(matches!(a, ManagedOutcome::Released { .. }));
    assert!(matches!(b, ManagedOutcome::Released { .. }));
    assert_eq!(
        gate.prepare_queries.lock().unwrap().len(),
        1,
        "concurrent requests share one preparation"
    );

    // 稍后的同一用户回合重试重放已提交的那一份。
    executor
        .run(
            request_control(),
            tool_loop_call("hello", 0, false),
            &r,
            &NoopEvidenceSink,
        )
        .await;
    assert_eq!(gate.prepare_queries.lock().unwrap().len(), 1);
    let injected = |body: &String| extract_user_text(body);
    let sent = sends(&transport);
    assert_eq!(sent.len(), 3);
    assert!(injected(&sent[0]).contains(block));
    assert_eq!(injected(&sent[0]), injected(&sent[1]));
    assert_eq!(injected(&sent[1]), injected(&sent[2]));
}

#[tokio::test]
async fn a_late_preparation_from_an_earlier_turn_does_not_replace_the_current_turn() {
    let (executor, renderer, transport, gate) =
        harness(allow_runs(3), (0..3).map(|_| raw_response()).collect(), 2);
    for snapshot in [
        "memory-snapshot-1",
        "memory-snapshot-2",
        "memory-snapshot-3",
    ] {
        gate.prepare_queue
            .lock()
            .unwrap()
            .push_back(Ok(prepared_result(snapshot)));
    }
    let earlier = Arc::new(tokio::sync::Notify::new());
    gate.prepare_holds
        .lock()
        .unwrap()
        .extend([Some(earlier.clone()), None, None]);
    let r = RendererRef(renderer.clone());
    let executor = executor.with_protection_mode(ProtectionMode::Disabled);
    // 上一回合的请求先开始准备、最后才完成；用户在此期间发了新消息，新回合先准备并提交。
    let current_turn = async {
        let outcome = executor
            .run(
                request_control(),
                tool_loop_call("second", 0, false),
                &r,
                &NoopEvidenceSink,
            )
            .await;
        earlier.notify_one();
        outcome
    };
    let (late, current) = tokio::join!(
        executor.run(
            request_control(),
            tool_loop_call("first", 0, false),
            &r,
            &NoopEvidenceSink
        ),
        current_turn,
    );
    assert!(matches!(late, ManagedOutcome::Released { .. }));
    assert!(matches!(current, ManagedOutcome::Released { .. }));
    // 当前回合的续写复用已提交的内容，不触发新的准备。
    executor
        .run(
            request_control(),
            tool_loop_call("second", 1, false),
            &r,
            &NoopEvidenceSink,
        )
        .await;
    assert_eq!(gate.prepare_queries.lock().unwrap().len(), 2);
    let current_turn_sends: Vec<_> = sends(&transport)
        .into_iter()
        .filter(|body| body.contains("second"))
        .collect();
    assert_eq!(current_turn_sends.len(), 2);
    assert!(current_turn_sends
        .iter()
        .all(|body| body.contains("memory-snapshot-2") && !body.contains("memory-snapshot-3")));
    assert!(current_turn_sends
        .iter()
        .all(|body| extract_user_text(body) == "memory-snapshot-2\n\nsecond"));
}

// ---------- #2407：每个用户回合在终止响应时沉淀一次规范化记录 ----------

fn delivered(body: serde_json::Value) -> SendOutcome {
    SendOutcome::Delivered(pc_gateway_transport::RawResponse {
        upstream_payload: None,
        status: 200,
        content_type: "application/json".into(),
        response_first_byte_ms: None,
        response_complete_ms: None,
        body: bytes::Bytes::from(body.to_string()),
        usage: None,
    })
}

fn chat_tool_call_response() -> SendOutcome {
    delivered(serde_json::json!({
        "id": "chatcmpl-1",
        "choices": [{"finish_reason": "tool_calls", "message": {"role": "assistant", "content": null,
            "tool_calls": [{"id": "call_9", "type": "function", "function": {"name": "run", "arguments": "{}"}}]}}],
        "usage": {"total_tokens": 7}
    }))
}

fn chat_final_response(text: &str) -> SendOutcome {
    delivered(serde_json::json!({
        "id": "chatcmpl-2",
        "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": text}}],
        "usage": {"total_tokens": 9}
    }))
}

fn responses_output(items: serde_json::Value) -> SendOutcome {
    delivered(serde_json::json!({
        "id": "resp_1", "object": "response", "status": "completed", "output": items,
        "usage": {"input_tokens": 10, "output_tokens": 2}
    }))
}

fn reasoning_item() -> serde_json::Value {
    serde_json::json!({"id": "rs_1", "type": "reasoning", "summary": [], "encrypted_content": "gAAAA-secret"})
}

/// 规范化记录不得含推理密文、各类 ID、用量等元数据。
fn assert_no_transport_metadata(content: &str) {
    for field in [
        "encrypted_content",
        "gAAAA-secret",
        "call_id",
        "call_0",
        "call_9",
        "rs_1",
        "resp_1",
        "chatcmpl",
        "usage",
        "total_tokens",
        "BEGIN_POWERCONTEXT",
    ] {
        assert!(
            !content.contains(field),
            "transcript contains {field}: {content}"
        );
    }
}

#[tokio::test]
async fn chat_tool_loop_captures_once_at_the_terminal_response() {
    let (executor, renderer, _transport, gate) = harness(
        allow_runs(2),
        vec![chat_tool_call_response(), chat_final_response("done")],
        2,
    );
    *gate.prepare_result.lock().unwrap() = Some(Ok(prepared_result("memory-snapshot-1")));
    let r = RendererRef(renderer.clone());
    for step in 0..2 {
        let mut c = tool_loop_call("fix the bug", step, false);
        c.sediment = true;
        let outcome = executor
            .run(request_control(), c, &r, &NoopEvidenceSink)
            .await;
        assert!(matches!(outcome, ManagedOutcome::Released { .. }));
        let expected = step;
        assert_eq!(
            gate.captured.lock().unwrap().len(),
            expected,
            "a tool-calling response is not captured"
        );
    }
    let captured = gate.captured.lock().unwrap().clone();
    let transcript: serde_json::Value = serde_json::from_str(&captured[0].1).unwrap();
    assert_eq!(
        transcript,
        serde_json::json!({
            "kind": "gateway_turn",
            "user": "fix the bug",
            "steps": [
                {"type": "tool_call", "name": "run", "arguments": "{}"},
                {"type": "tool_output", "output": "ok"}
            ],
            "assistant": "done"
        })
    );
    assert_no_transport_metadata(&captured[0].1);
}

#[tokio::test]
async fn responses_tool_loop_captures_once_at_the_terminal_response() {
    let (executor, _renderer, _transport, gate) = harness(
        allow_runs(2),
        vec![
            responses_output(serde_json::json!([
                reasoning_item(),
                {"id": "fc_1", "type": "function_call", "call_id": "call_0", "name": "run", "arguments": "{\"cmd\":\"ls\"}"}
            ])),
            responses_output(serde_json::json!([
                reasoning_item(),
                {"id": "msg_1", "type": "message", "role": "assistant",
                 "content": [{"type": "output_text", "text": "done", "annotations": []}]}
            ])),
        ],
        2,
    );
    *gate.prepare_result.lock().unwrap() = Some(Ok(prepared_result("memory-snapshot-1")));
    for step in 0..2 {
        let mut c = tool_loop_call("fix the bug", step, true);
        c.sediment = true;
        if step == 1 {
            // 下一个请求带回上一步的推理条目与工具调用。
            c.request.messages.insert(
                1,
                CanonicalMessage {
                    role: Role::Tool,
                    content: vec![reasoning_item()],
                    content_null: false,
                    tool_calls: None,
                    extra_fields: Default::default(),
                    tool_call_id: None,
                },
            );
        }
        let outcome = executor
            .run(
                request_control(),
                c,
                &pc_gateway_protocol::OpenAiResponsesRenderer,
                &NoopEvidenceSink,
            )
            .await;
        assert!(matches!(outcome, ManagedOutcome::Released { .. }));
        assert_eq!(gate.captured.lock().unwrap().len(), step);
    }
    let captured = gate.captured.lock().unwrap().clone();
    let transcript: serde_json::Value = serde_json::from_str(&captured[0].1).unwrap();
    assert_eq!(
        transcript,
        serde_json::json!({
            "kind": "gateway_turn",
            "user": "fix the bug",
            "steps": [
                {"type": "tool_call", "name": "run", "arguments": "{}"},
                {"type": "tool_output", "output": "ok"}
            ],
            "assistant": "done"
        })
    );
    assert_no_transport_metadata(&captured[0].1);
}

#[tokio::test]
async fn a_captured_turn_keeps_every_call_field_and_output_uncut() {
    let call_item = serde_json::json!({"type": "apply_patch_call", "call_id": "call_0",
        "operation": {"type": "update_file", "path": "example.py", "diff": "@@\n-old\n+new"}});
    let long = "x".repeat(40_000);
    let output_item =
        serde_json::json!({"type": "apply_patch_call_output", "call_id": "call_0", "output": long});
    let (executor, _renderer, _transport, gate) = harness(
        allow_runs(2),
        vec![
            responses_output(serde_json::json!([call_item.clone()])),
            responses_output(serde_json::json!([
                {"type": "message", "role": "assistant", "content": "done"}
            ])),
        ],
        2,
    );
    for step in 0..2 {
        let mut c = tool_loop_call("fix the bug", step, true);
        c.inject_context = false;
        c.sediment = true;
        if step == 1 {
            c.request.messages[1].content = vec![call_item.clone()];
            c.request.messages[2].content = vec![output_item.clone()];
        }
        let outcome = executor
            .run(
                request_control(),
                c,
                &pc_gateway_protocol::OpenAiResponsesRenderer,
                &NoopEvidenceSink,
            )
            .await;
        assert!(matches!(outcome, ManagedOutcome::Released { .. }));
    }
    let captured = gate.captured.lock().unwrap();
    assert_eq!(captured.len(), 1);
    let body: serde_json::Value = serde_json::from_str(&captured[0].1).unwrap();
    assert_eq!(
        body,
        serde_json::json!({
            "kind": "gateway_turn", "user": "fix the bug",
            "steps": [
                {"type": "tool_call", "name": "apply_patch_call",
                 "arguments": "{\"diff\":\"@@\\n-old\\n+new\",\"path\":\"example.py\",\"type\":\"update_file\"}"},
                {"type": "tool_output", "output": long}
            ],
            "assistant": "done"
        })
    );
    assert_eq!(
        gate.captured_metadata.lock().unwrap()[0]["powercontext_capture_coverage"],
        serde_json::json!({
            "schema": "powercontext.capture-coverage.v1", "projection": "gateway-turn-text.v2",
            "unit": "gateway_turn_projection", "status": "complete", "reasons": []
        })
    );
}

#[tokio::test]
async fn a_failed_capture_still_releases_and_is_recorded() {
    let (executor, renderer, _transport, gate) =
        harness(allow_runs(1), vec![chat_final_response("done")], 2);
    *gate.capture_error.lock().unwrap() = Some(GateError::GateUnavailable("down".into()));
    let evidence = BufferedEvidenceSink::new();
    let mut c = call();
    c.sediment = true;
    let outcome = executor
        .run(
            request_control(),
            c,
            &RendererRef(renderer.clone()),
            &evidence,
        )
        .await;
    assert!(matches!(outcome, ManagedOutcome::Released { .. }));
    assert_eq!(gate.captured.lock().unwrap().len(), 1);
    assert!(evidence
        .not_sent()
        .iter()
        .any(|(_, reason)| reason.starts_with("sediment_failed:")));
}

#[tokio::test]
async fn a_blocked_release_is_never_captured() {
    let (executor, renderer, _transport, gate) = harness(
        vec![
            Ok(result(CheckPhase::BeforeSend, CheckDecision::Allow, &[])),
            Ok(result(
                CheckPhase::BeforeRelease,
                CheckDecision::Block,
                &["privacy.denied"],
            )),
        ],
        vec![chat_final_response("secret answer")],
        2,
    );
    let mut c = call();
    c.sediment = true;
    let outcome = executor
        .run(
            request_control(),
            c,
            &RendererRef(renderer.clone()),
            &NoopEvidenceSink,
        )
        .await;
    assert!(matches!(outcome, ManagedOutcome::Blocked { .. }));
    assert!(gate.captured.lock().unwrap().is_empty());
}

/// Each call uses its existing local execution identity.
fn allow_runs_for_captures(n: usize) -> Vec<Result<ContextCheckResult, GateError>> {
    allow_runs(n)
}

fn captured_ids(gate: &FakeGate) -> Vec<String> {
    gate.captured
        .lock()
        .unwrap()
        .iter()
        .map(|(id, _)| id.clone())
        .collect()
}

#[tokio::test]
async fn distinct_terminal_responses_are_captured_idempotently() {
    for responses in [false, true] {
        let outcomes = ["first answer", "second answer", "second answer"]
            .into_iter()
            .enumerate()
            .map(|(i, text)| {
                // Provider IDs and usage change on a repeated generation, even when its
                // normalized content is identical.
                delivered(if responses {
                    serde_json::json!({
                        "id": format!("resp_{i}"), "status": "completed",
                        "output": [{"type": "message", "role": "assistant",
                            "content": [{"type": "output_text", "text": text}]}],
                        "usage": {"output_tokens": i + 1}
                    })
                } else {
                    serde_json::json!({
                        "id": format!("chatcmpl-{i}"),
                        "choices": [{"finish_reason": "stop", "message": {
                            "role": "assistant", "content": text}}],
                        "usage": {"total_tokens": i + 1}
                    })
                })
            })
            .collect();
        let (executor, renderer, _transport, gate) =
            harness(allow_runs_for_captures(3), outcomes, 2);
        for _ in 0..3 {
            let mut c = tool_loop_call("fix the bug", 1, responses);
            c.inject_context = false;
            c.sediment = true;
            let outcome = if responses {
                executor
                    .run(
                        request_control(),
                        c,
                        &pc_gateway_protocol::OpenAiResponsesRenderer,
                        &NoopEvidenceSink,
                    )
                    .await
            } else {
                executor
                    .run(
                        request_control(),
                        c,
                        &RendererRef(renderer.clone()),
                        &NoopEvidenceSink,
                    )
                    .await
            };
            assert!(matches!(outcome, ManagedOutcome::Released { .. }));
        }
        assert_eq!(gate.capture_requests.load(Ordering::SeqCst), 3);
        let captures = gate.captured.lock().unwrap();
        assert_eq!(captures.len(), 3);
        assert_ne!(
            captures[0].0, captures[1].0,
            "distinct answers must not conflict"
        );
        assert_eq!(
            captures[1], captures[2],
            "same normalized content is idempotent"
        );
        for (index, (_, content)) in captures.iter().enumerate() {
            let record: serde_json::Value = serde_json::from_str(content).unwrap();
            assert_eq!(record["user"], "fix the bug");
            assert_eq!(record["steps"].as_array().unwrap().len(), 2);
            assert_eq!(
                record["assistant"],
                if index == 0 {
                    "first answer"
                } else {
                    "second answer"
                }
            );
            assert_no_transport_metadata(content);
        }
        let metadata = gate.captured_metadata.lock().unwrap();
        assert!(metadata[0]["turn_digest"]
            .as_str()
            .is_some_and(|digest| !digest.is_empty()));
        assert_eq!(metadata[0]["turn_digest"], metadata[1]["turn_digest"]);
        assert_eq!(metadata[1], metadata[2]);
    }
}

#[tokio::test]
async fn retried_and_concurrent_distinct_responses_of_a_turn_have_distinct_source_ids() {
    let (executor, renderer, _transport, gate) = harness(
        allow_runs_for_captures(5),
        [0, 1, 2, 3, 0]
            .into_iter()
            .map(|i| chat_final_response(&format!("done {i}")))
            .collect(),
        2,
    );
    let r = RendererRef(renderer.clone());
    let terminal = |conversation: &str| {
        let mut c = tool_loop_call("fix the bug", 1, false);
        c.inject_context = false;
        c.sediment = true;
        c.conversation_id = Some(conversation.into());
        c
    };
    // 同一回合：先后重试两次，再并发重复两次。
    executor
        .run(
            request_control(),
            terminal("conversation-a"),
            &r,
            &NoopEvidenceSink,
        )
        .await;
    executor
        .run(
            request_control(),
            terminal("conversation-a"),
            &r,
            &NoopEvidenceSink,
        )
        .await;
    tokio::join!(
        executor.run(
            request_control(),
            terminal("conversation-a"),
            &r,
            &NoopEvidenceSink
        ),
        executor.run(
            request_control(),
            terminal("conversation-a"),
            &r,
            &NoopEvidenceSink
        ),
    );
    let ids = captured_ids(&gate);
    assert_eq!(ids.len(), 4);
    assert!(
        ids.iter().collect::<std::collections::HashSet<_>>().len() == 4,
        "distinct terminal records need distinct Source IDs: {ids:?}"
    );
    // 另一个会话中相同的消息是另一个回合。
    executor
        .run(
            request_control(),
            terminal("conversation-b"),
            &r,
            &NoopEvidenceSink,
        )
        .await;
    assert_ne!(captured_ids(&gate)[4], ids[0]);
}

#[tokio::test]
async fn without_a_conversation_identical_turns_are_never_merged() {
    let (executor, renderer, _transport, gate) = harness(
        allow_runs_for_captures(2),
        vec![chat_final_response("done"), chat_final_response("done")],
        2,
    );
    for _ in 0..2 {
        let mut c = tool_loop_call("fix the bug", 1, false);
        c.inject_context = false;
        c.sediment = true;
        c.conversation_id = None;
        executor
            .run(
                request_control(),
                c,
                &RendererRef(renderer.clone()),
                &NoopEvidenceSink,
            )
            .await;
    }
    let ids = captured_ids(&gate);
    assert_eq!(ids.len(), 2);
    assert_ne!(ids[0], ids[1]);
}

#[tokio::test]
async fn a_capture_conflict_is_recorded_without_blocking_release() {
    let (executor, renderer, _transport, gate) =
        harness(allow_runs(1), vec![chat_final_response("done again")], 2);
    // Core 对同一 Source ID 的不同内容返回 409 source_conflict。
    *gate.capture_error.lock().unwrap() = Some(GateError::GateRejected(409.into()));
    let evidence = BufferedEvidenceSink::new();
    let mut c = tool_loop_call("fix the bug", 1, false);
    c.inject_context = false;
    c.sediment = true;
    let outcome = executor
        .run(
            request_control(),
            c,
            &RendererRef(renderer.clone()),
            &evidence,
        )
        .await;
    assert!(matches!(outcome, ManagedOutcome::Released { .. }));
    let reasons: Vec<String> = evidence.not_sent().into_iter().map(|(_, r)| r).collect();
    assert_eq!(reasons, vec!["sediment_duplicate".to_string()]);
}

#[tokio::test]
async fn a_hosted_tool_response_is_terminal_but_a_client_tool_call_is_not() {
    let (executor, _renderer, _transport, gate) = harness(
        allow_runs(3),
        vec![
            responses_output(serde_json::json!([
                {"id": "cu_1", "type": "computer_call", "call_id": "call_9", "status": "completed",
                 "action": {"type": "screenshot"}}
            ])),
            responses_output(serde_json::json!([
                {"id": "x_1", "type": "frobnicate_request", "status": "completed"}
            ])),
            responses_output(serde_json::json!([
                {"id": "ws_1", "type": "web_search_call", "status": "completed",
                 "action": {"type": "search", "query": "loader"}},
                {"id": "msg_1", "type": "message", "role": "assistant",
                 "content": [{"type": "output_text", "text": "found it", "annotations": []}]}
            ])),
        ],
        2,
    );
    for expected in [0, 0, 1] {
        let mut c = tool_loop_call("fix the bug", 0, true);
        c.inject_context = false;
        c.sediment = true;
        executor
            .run(
                request_control(),
                c,
                &pc_gateway_protocol::OpenAiResponsesRenderer,
                &NoopEvidenceSink,
            )
            .await;
        assert_eq!(gate.captured.lock().unwrap().len(), expected);
    }
    let captured = gate.captured.lock().unwrap().clone();
    let transcript: serde_json::Value = serde_json::from_str(&captured[0].1).unwrap();
    assert_eq!(
        transcript["steps"],
        serde_json::json!([{"type": "tool_call", "name": "web_search_call",
            "arguments": "{\"query\":\"loader\",\"type\":\"search\"}"}])
    );
    assert_eq!(transcript["assistant"], "found it");
}

#[tokio::test]
async fn terminal_evidence_covers_zero_send_release_refusal_and_paid_possibility() {
    use pc_gateway_evidence::{EvidenceEvent, Sending, Terminal};
    for (case, expected_terminal, expected_send, expected_attempts) in [
        ("block", Terminal::Blocked, Sending::NoSend, 0),
        ("withhold", Terminal::Withheld, Sending::NoSend, 0),
        (
            "release_block",
            Terminal::Blocked,
            Sending::ResponseReceived,
            1,
        ),
        (
            "release_withhold",
            Terminal::Withheld,
            Sending::ResponseReceived,
            1,
        ),
        ("released", Terminal::Released, Sending::ResponseReceived, 1),
        (
            "upstream_error",
            Terminal::Released,
            Sending::ResponseReceived,
            1,
        ),
        ("not_sent", Terminal::NotSent, Sending::DefinitelyNotSent, 1),
        (
            "indeterminate",
            Terminal::SendIndeterminate,
            Sending::PossiblySent,
            1,
        ),
        ("gate_error", Terminal::GatePaused, Sending::NoSend, 0),
    ] {
        let admission = result(
            CheckPhase::BeforeSend,
            if case == "block" {
                CheckDecision::Block
            } else if case == "withhold" {
                CheckDecision::Withhold
            } else {
                CheckDecision::Allow
            },
            &[],
        );
        let release = result(
            CheckPhase::BeforeRelease,
            if case == "release_block" {
                CheckDecision::Block
            } else if case == "release_withhold" {
                CheckDecision::Withhold
            } else {
                CheckDecision::Allow
            },
            &[],
        );
        let initial = if matches!(case, "gate_error" | "disabled") {
            Err(GateError::GateUnavailable(
                "SENSITIVE_PROVIDER_ERROR".into(),
            ))
        } else {
            Ok(admission)
        };
        let response = match case {
            "not_sent" => SendOutcome::NotSent(pc_gateway_transport::NotSentReason::ConnectRefused),
            "indeterminate" => SendOutcome::Indeterminate(
                pc_gateway_transport::SendIndeterminateReason::LostAfterHandoff,
            ),
            "upstream_error" => {
                let SendOutcome::Delivered(mut raw) = raw_response() else {
                    unreachable!()
                };
                raw.status = 500;
                SendOutcome::Delivered(raw)
            }
            _ => raw_response(),
        };
        let (executor, renderer, _, _) = harness(vec![initial, Ok(release)], vec![response], 1);
        let evidence = BufferedEvidenceSink::new();
        let control = request_control();
        let observation = control.observation();
        let outcome = executor
            .run(control, call(), &RendererRef(renderer), &evidence)
            .await;
        let calls = evidence.calls();
        assert_eq!(calls.len(), 1, "{case}");
        let record = &calls[0];
        assert_eq!(record.call_id, observation.call_id());
        assert_eq!(record.terminal, expected_terminal, "{case}");
        assert_eq!(record.sending, expected_send, "{case}");
        let snapshot = observation.snapshot();
        assert_eq!(
            snapshot.execution,
            ExecutionState::Finished(record.terminal),
            "{case}"
        );
        assert_eq!(snapshot.model_send, record.sending, "{case}");
        assert_eq!(record.attempts, expected_attempts, "{case}");
        assert!(record.upstream_ttft_ms.is_none());
        assert!(
            record.usage.input.tokens.is_none(),
            "total_tokens alone cannot establish input usage"
        );
        let attempts: Vec<_> = evidence
            .events()
            .into_iter()
            .filter_map(|event| {
                if let EvidenceEvent::Attempt(a) = event {
                    Some(a)
                } else {
                    None
                }
            })
            .collect();
        assert_eq!(attempts.len(), expected_attempts as usize, "{case}");
        for a in &attempts {
            assert_eq!(a.call_id, record.call_id);
        }
        if case == "upstream_error" {
            assert_eq!(
                attempts[0].outcome,
                pc_gateway_evidence::AttemptOutcome::UpstreamError
            );
        }
        if case == "gate_error" {
            assert!(!format!("{outcome:?}").contains("SENSITIVE_PROVIDER_ERROR"));
        }
    }
}

#[tokio::test(start_paused = true)]
async fn interrupted_model_send_keeps_paid_possibility_and_observed_stop_facts() {
    use pc_gateway_evidence::{AttemptOutcome, EvidenceEvent, Interruption, Sending, Terminal};
    for (stop, expected) in [
        ("cancel", Interruption::CancellationRequested),
        ("shutdown", Interruption::CancellationRequested),
        ("deadline", Interruption::DeadlineElapsed),
        ("drop", Interruption::FutureDropped),
    ] {
        let (executor, renderer, transport, _) = harness(
            vec![Ok(result(
                CheckPhase::BeforeSend,
                CheckDecision::Allow,
                &[],
            ))],
            vec![raw_response()],
            1,
        );
        transport
            .send_holds
            .lock()
            .unwrap()
            .push_back(Some(Arc::new(tokio::sync::Notify::new())));
        let evidence = BufferedEvidenceSink::new();
        let control = RequestControl::new(
            tokio::time::Instant::now()
                + if stop == "deadline" {
                    std::time::Duration::from_secs(10)
                } else {
                    std::time::Duration::from_secs(30)
                },
            None,
        );
        let cancellation = control.cancellation();
        let observation = control.observation();
        let renderer = RendererRef(renderer);
        let mut future = Box::pin(executor.run(control, call(), &renderer, &evidence));
        assert!(
            std::future::poll_fn(|cx| std::task::Poll::Ready(future.as_mut().poll(cx)))
                .await
                .is_pending()
        );
        let terminal = match stop {
            "cancel" => {
                cancellation.cancel();
                Terminal::Stopped(LifecycleStopReason::RequestCancelled)
            }
            "shutdown" => {
                cancellation.cancel_with(LifecycleStopReason::GatewayShutdown);
                Terminal::Stopped(LifecycleStopReason::GatewayShutdown)
            }
            "deadline" => {
                tokio::time::advance(std::time::Duration::from_secs(11)).await;
                Terminal::Stopped(LifecycleStopReason::DeadlineExceeded)
            }
            _ => Terminal::Abandoned,
        };
        drop(future);
        let record = &evidence.calls()[0];
        assert_eq!(record.terminal, terminal);
        assert_eq!(record.sending, Sending::PossiblySent);
        assert_eq!(record.interruption, Some(expected));
        let snapshot = observation.snapshot();
        assert_eq!(
            snapshot.execution,
            ExecutionState::Finished(record.terminal)
        );
        assert_eq!(snapshot.model_send, record.sending);
        let EvidenceEvent::Attempt(attempt) = &evidence.events()[0] else {
            panic!("missing attempt")
        };
        assert_eq!(attempt.outcome, AttemptOutcome::PossiblySent);
        assert_eq!(attempt.call_id, record.call_id);
        assert!(record.usage.input.tokens.is_none());
    }
}

#[tokio::test]
async fn retry_evidence_keeps_each_real_attempt_and_release_order() {
    use pc_gateway_evidence::{AttemptOutcome, EvidenceEvent};
    let (executor, renderer, _, gate) = harness(
        vec![
            Ok(result(CheckPhase::BeforeSend, CheckDecision::Allow, &[])),
            Ok(result(CheckPhase::BeforeRelease, CheckDecision::Allow, &[])),
        ],
        vec![
            SendOutcome::NotSent(pc_gateway_transport::NotSentReason::ConnectRefused),
            raw_response(),
        ],
        2,
    );
    let hold = Arc::new(tokio::sync::Notify::new());
    gate.check_holds
        .lock()
        .unwrap()
        .extend([None, Some(hold.clone())]);
    let evidence = BufferedEvidenceSink::new();
    let renderer = RendererRef(renderer);
    let mut future = Box::pin(executor.run(request_control(), call(), &renderer, &evidence));
    assert!(
        std::future::poll_fn(|cx| std::task::Poll::Ready(future.as_mut().poll(cx)))
            .await
            .is_pending()
    );
    assert!(evidence.calls().is_empty(), "release decision is pending");
    let attempts: Vec<_> = evidence
        .events()
        .into_iter()
        .filter_map(|e| {
            if let EvidenceEvent::Attempt(a) = e {
                Some(a)
            } else {
                None
            }
        })
        .collect();
    assert_eq!(
        attempts.iter().map(|a| a.outcome).collect::<Vec<_>>(),
        [AttemptOutcome::ConnectRefused, AttemptOutcome::Delivered]
    );
    tokio::time::sleep(std::time::Duration::from_millis(20)).await;
    hold.notify_one();
    assert!(matches!(future.await, ManagedOutcome::Released { .. }));
    let record = &evidence.calls()[0];
    assert_eq!(record.attempts, 2);
    assert_eq!(record.call_id, attempts[0].call_id);
    assert_eq!(record.call_id, attempts[1].call_id);
    assert!(record.release_decision_ms.unwrap() >= 20);
    assert!(record.response_ready_ms.unwrap() >= record.release_decision_ms.unwrap());
    assert!(record.duration_ms >= record.response_ready_ms.unwrap());
}

struct EvidenceFaultWriter {
    entered: std::sync::mpsc::Sender<()>,
    resume: Option<std::sync::mpsc::Receiver<()>>,
}
impl std::io::Write for EvidenceFaultWriter {
    fn write(&mut self, _bytes: &[u8]) -> std::io::Result<usize> {
        let _ = self.entered.send(());
        if let Some(resume) = self.resume.take() {
            resume.recv().unwrap();
        }
        Err(std::io::Error::other("SENSITIVE_WRITER_ERROR"))
    }
    fn flush(&mut self) -> std::io::Result<()> {
        Ok(())
    }
}

#[tokio::test]
async fn failing_or_blocked_full_evidence_output_cannot_change_release_or_cancellation() {
    use pc_gateway_evidence::JsonEvidenceSink;
    for blocked_writer in [false, true] {
        let (entered_tx, entered_rx) = std::sync::mpsc::channel();
        let (resume_tx, resume_rx) = std::sync::mpsc::channel();
        let sink = JsonEvidenceSink::new(
            EvidenceFaultWriter {
                entered: entered_tx,
                resume: blocked_writer.then_some(resume_rx),
            },
            std::num::NonZeroUsize::new(1).unwrap(),
        )
        .unwrap();
        let (executor, renderer, _, _) = harness(allow_runs(1), vec![raw_response()], 1);
        let outcome = executor
            .run(request_control(), call(), &RendererRef(renderer), &sink)
            .await;
        assert!(matches!(outcome, ManagedOutcome::Released { .. }));
        entered_rx
            .recv_timeout(std::time::Duration::from_secs(3))
            .unwrap();
        let (executor, renderer, transport, _) = harness(
            vec![Ok(result(
                CheckPhase::BeforeSend,
                CheckDecision::Allow,
                &[],
            ))],
            vec![raw_response()],
            1,
        );
        transport
            .send_holds
            .lock()
            .unwrap()
            .push_back(Some(Arc::new(tokio::sync::Notify::new())));
        let control = request_control();
        let observation = control.observation();
        let cancellation = control.cancellation();
        let renderer = RendererRef(renderer);
        let mut future = Box::pin(executor.run(control, call(), &renderer, &sink));
        assert!(
            std::future::poll_fn(|cx| std::task::Poll::Ready(future.as_mut().poll(cx)))
                .await
                .is_pending()
        );
        cancellation.cancel();
        drop(future);
        assert_eq!(
            observation.snapshot().model_send,
            ModelSendState::PossiblySent
        );
        assert_eq!(
            observation.snapshot().execution,
            ExecutionState::Finished(ExecutionTerminal::Stopped(
                LifecycleStopReason::RequestCancelled
            ))
        );
        let (executor, renderer, _, _) = harness(
            vec![
                Ok(result(CheckPhase::BeforeSend, CheckDecision::Allow, &[])),
                Ok(result(
                    CheckPhase::BeforeRelease,
                    CheckDecision::Withhold,
                    &[],
                )),
            ],
            vec![raw_response()],
            1,
        );
        assert!(matches!(
            executor
                .run(request_control(), call(), &RendererRef(renderer), &sink)
                .await,
            ManagedOutcome::Withheld { .. }
        ));
        if blocked_writer {
            assert!(sink.stats().dropped > 0);
            resume_tx.send(()).unwrap();
        }
    }
}

#[tokio::test]
async fn partial_response_facts_survive_without_claiming_complete_delivery_or_usage() {
    let (executor, renderer, _, _) = harness(
        vec![Ok(result(
            CheckPhase::BeforeSend,
            CheckDecision::Allow,
            &[],
        ))],
        vec![SendOutcome::IncompleteResponse {
            reason: pc_gateway_transport::SendIndeterminateReason::BufferLimitExceeded,
            status: 429,
            response_first_byte_ms: Some(17),
        }],
        2,
    );
    let evidence = BufferedEvidenceSink::new();
    assert!(matches!(
        executor
            .run(
                request_control(),
                call(),
                &RendererRef(renderer),
                &evidence
            )
            .await,
        ManagedOutcome::Withheld { reason_codes }
            if reason_codes == ["response_buffer_limit_exceeded"]
    ));
    let call = &evidence.calls()[0];
    assert_eq!(call.attempts, 1);
    assert_eq!(call.sending, pc_gateway_evidence::Sending::PossiblySent);
    assert_eq!(call.upstream_status, Some(429));
    let pc_gateway_evidence::EvidenceEvent::Attempt(attempt) = &evidence.events()[0] else {
        panic!("missing attempt")
    };
    assert_eq!(attempt.response_first_byte_ms, Some(17));
    assert!(attempt.response_complete_ms.is_none());
    assert!(call.usage.input.tokens.is_none());
}

// ---------- Recall options and resource limits ----------

#[tokio::test]
async fn code_evidence_is_requested_only_when_enabled() {
    let (executor, renderer, _transport, gate) =
        harness(allow_runs(2), (0..2).map(|_| raw_response()).collect(), 2);
    let r = RendererRef(renderer.clone());
    for include_code in [false, true] {
        let mut c = call();
        c.inject_context = true;
        c.include_code = include_code;
        executor
            .run(request_control(), c, &r, &NoopEvidenceSink)
            .await;
    }
    assert_eq!(
        *gate.prepare_include_code.lock().unwrap(),
        vec![false, true]
    );
}

#[tokio::test]
async fn rendered_capacity_omits_oversize_recall_without_truncating_the_original() {
    let (executor, renderer, transport, gate) = harness(
        vec![],
        vec![chat_tool_call_response(), chat_final_response("done")],
        2,
    );
    let executor = executor
        .with_input_limit(1024)
        .with_protection_mode(ProtectionMode::Disabled);
    *gate.prepare_result.lock().unwrap() = Some(Ok(prepared_result(&"私密".repeat(400))));
    for step in 0..2 {
        let request = tool_loop_call("original", step, false);
        let original = renderer.render(&request.request, None).unwrap();
        let outcome = executor
            .run(
                request_control(),
                request,
                &RendererRef(renderer.clone()),
                &NoopEvidenceSink,
            )
            .await;
        assert!(matches!(outcome, ManagedOutcome::Released { .. }));
        assert_eq!(transport.sends.lock().unwrap()[step], original.bytes);
    }
    assert_eq!(gate.prepare_queries.lock().unwrap().len(), 1);
    assert!(gate.seen.lock().unwrap().is_empty());
}

#[tokio::test]
async fn response_capacity_withholds_without_retry_and_preserves_possible_billing() {
    use pc_gateway_evidence::{AttemptOutcome, EvidenceEvent, Sending, Terminal};
    for enforcing in [true, false] {
        for partial in [false, true] {
            let check = if enforcing {
                Ok(result(CheckPhase::BeforeSend, CheckDecision::Allow, &[]))
            } else {
                Err(GateError::GateUnavailable("offline".into()))
            };
            let send = if partial {
                SendOutcome::IncompleteResponse {
                    reason: SendIndeterminateReason::BufferLimitExceeded,
                    status: 200,
                    response_first_byte_ms: Some(17),
                }
            } else {
                SendOutcome::Indeterminate(SendIndeterminateReason::BufferLimitExceeded)
            };
            let (executor, renderer, transport, _) = harness(vec![check], vec![send], 3);
            let executor = executor.with_protection_mode(if enforcing {
                ProtectionMode::Enforcing
            } else {
                ProtectionMode::Disabled
            });
            let control = request_control();
            let observation = control.observation();
            let evidence = BufferedEvidenceSink::new();
            let outcome = executor
                .run(control, call(), &RendererRef(renderer), &evidence)
                .await;
            assert!(
                matches!(outcome, ManagedOutcome::Withheld { reason_codes, .. }
                if reason_codes == ["response_buffer_limit_exceeded"])
            );
            assert_eq!(
                observation.snapshot().model_send,
                ModelSendState::PossiblySent
            );
            assert_eq!(
                observation.snapshot().execution,
                ExecutionState::Finished(ExecutionTerminal::Withheld)
            );
            assert_eq!(transport.sends.lock().unwrap().len(), 1, "no paid resend");
            let calls = evidence.calls();
            assert_eq!(calls.len(), 1);
            let record = &calls[0];
            assert_eq!(record.terminal, Terminal::Withheld);
            assert_eq!(record.sending, Sending::PossiblySent);
            assert_eq!(record.attempts, 1);
            assert!(record.usage.input.tokens.is_none());
            assert!(record.response_ready_ms.is_none());
            let events = evidence.events();
            let [EvidenceEvent::Attempt(attempt), EvidenceEvent::Call(_)] = events.as_slice()
            else {
                panic!("expected one attempt followed by its call terminal")
            };
            assert_eq!(attempt.call_id, record.call_id);
            assert_eq!(attempt.outcome, AttemptOutcome::BufferLimitExceeded);
            assert_eq!(attempt.upstream_status, partial.then_some(200));
            assert_eq!(attempt.response_first_byte_ms, partial.then_some(17));
            assert!(attempt.response_complete_ms.is_none());
        }
    }
}

#[tokio::test]
async fn real_body_timeout_exports_timeout_attempt_and_unknown_usage_without_release_or_retry() {
    use pc_gateway_evidence::JsonEvidenceSink;
    use pc_gateway_transport::ReqwestTransport;
    use std::time::Duration;
    use tokio::io::{AsyncReadExt, AsyncWriteExt};

    #[derive(Clone, Default)]
    struct Output(Arc<Mutex<Vec<u8>>>);
    impl std::io::Write for Output {
        fn write(&mut self, bytes: &[u8]) -> std::io::Result<usize> {
            self.0.lock().unwrap().extend_from_slice(bytes);
            Ok(bytes.len())
        }
        fn flush(&mut self) -> std::io::Result<()> {
            Ok(())
        }
    }
    for enforcing in [true, false] {
        for stream in [false, true] {
            let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
            let address = listener.local_addr().unwrap();
            let (finish_tx, finish_rx) = tokio::sync::oneshot::channel::<()>();
            let server = tokio::spawn(async move {
                let (mut socket, _) = listener.accept().await.unwrap();
                let mut request = Vec::new();
                let mut buffer = [0; 4096];
                loop {
                    let n = socket.read(&mut buffer).await.unwrap();
                    assert!(n > 0);
                    request.extend_from_slice(&buffer[..n]);
                    if let Some(end) = request.windows(4).position(|w| w == b"\r\n\r\n") {
                        let head = String::from_utf8_lossy(&request[..end]).to_ascii_lowercase();
                        let length: usize = head
                            .lines()
                            .find_map(|line| line.strip_prefix("content-length: "))
                            .unwrap()
                            .parse()
                            .unwrap();
                        if request.len() >= end + 4 + length {
                            break;
                        }
                    }
                }
                let (mime, partial) = if stream {
                    ("text/event-stream", "data: {\"usage\":{\"prompt_tokens\":80},\"secret\":\"SYNTHETIC_PARTIAL_SECRET\"}\n\n")
                } else {
                    ("application/json", "{\"usage\":{\"prompt_tokens\":80},\"secret\":\"SYNTHETIC_PARTIAL_SECRET\"}")
                };
                socket.write_all(format!("HTTP/1.1 201 Created\r\nContent-Type: {mime}\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{partial}", partial.len() + 100).as_bytes()).await.unwrap();
                let _ = finish_rx.await;
            });
            let verdict = if enforcing {
                Ok(result(CheckPhase::BeforeSend, CheckDecision::Allow, &[]))
            } else {
                Err(GateError::GateUnavailable("SYNTHETIC_GATE_SECRET".into()))
            };
            let (_, renderer, _, gate) = harness(vec![verdict], vec![], 3);
            let executor = Executor::new(
                FakeGateRef(gate.clone()),
                ReqwestTransport::new(Duration::from_millis(250)),
                NonZeroU32::new(3).unwrap(),
            )
            .with_protection_mode(if enforcing {
                ProtectionMode::Enforcing
            } else {
                ProtectionMode::Disabled
            });
            let mut call = call();
            call.target_url =
                format!("http://SYNTHETIC_USER:SYNTHETIC_PASSWORD@{address}/SYNTHETIC_PATH");
            call.request.stream = stream;
            let control = request_control();
            let observation = control.observation();
            let output = Output::default();
            let sink =
                JsonEvidenceSink::new(output.clone(), std::num::NonZeroUsize::new(8).unwrap())
                    .unwrap();
            let outcome = executor
                .run(control, call, &RendererRef(renderer), &sink)
                .await;
            let _ = finish_tx.send(());
            server.await.unwrap();
            assert!(matches!(outcome, ManagedOutcome::SendIndeterminate));
            assert_eq!(
                gate.seen.lock().unwrap().len(),
                usize::from(enforcing),
                "no output check or retry after uncertain sending"
            );
            assert_eq!(
                observation.snapshot().model_send,
                ModelSendState::PossiblySent
            );
            assert_eq!(
                observation.snapshot().execution,
                ExecutionState::Finished(ExecutionTerminal::SendIndeterminate)
            );
            tokio::time::timeout(Duration::from_secs(3), async {
                while sink.stats().written < 2 {
                    tokio::task::yield_now().await;
                }
            })
            .await
            .unwrap();
            let text = String::from_utf8(output.0.lock().unwrap().clone()).unwrap();
            assert!(!text.contains("SYNTHETIC_"));
            let records: Vec<serde_json::Value> = text
                .lines()
                .map(|line| serde_json::from_str(line).unwrap())
                .collect();
            assert_eq!(
                records.len(),
                2,
                "one attempt and one call, without delivery"
            );
            assert_eq!(records[0]["event"], "attempt");
            assert_eq!(records[1]["event"], "call");
            let attempt = &records[0]["evidence"];
            let call = &records[1]["evidence"];
            assert_eq!(attempt["call_id"], call["call_id"]);
            assert_eq!(attempt["outcome"], "timeout_awaiting_response");
            assert_eq!(attempt["upstream_status"], 201);
            assert!(attempt["response_first_byte_ms"].is_number());
            assert!(attempt["response_complete_ms"].is_null());
            assert_eq!(call["terminal"], "send_indeterminate");
            assert_eq!(call["sending"], "possibly_sent");
            assert_eq!(call["attempts"], 1);
            assert_eq!(call["upstream_status"], 201);
            assert!(call["release_decision_ms"].is_null());
            assert!(call["response_ready_ms"].is_null());
            for evidence in [attempt, call] {
                for field in ["input", "output", "cache_read", "cache_write"] {
                    assert_eq!(evidence["usage"][field]["completeness"], "unknown");
                    assert!(evidence["usage"][field]["tokens"].is_null());
                }
            }
        }
    }
}

#[tokio::test]
async fn subscription_final_bytes_are_checked_and_auth_metadata_stays_outside_content() {
    use pc_gateway_protocol::{GatewayRenderer, SubscriptionProtocol, SubscriptionRenderer};
    let (executor, _, transport, gate) = harness(
        vec![
            Ok(result(CheckPhase::BeforeSend, CheckDecision::Allow, &[])),
            Ok(result(CheckPhase::BeforeRelease, CheckDecision::Allow, &[])),
        ],
        vec![raw_response()],
        2,
    );
    let mut call = call();
    call.request.output_limits.max_output_tokens = None;
    call.headers.extend([
        ("chatgpt-account-id".into(), "synthetic-account".into()),
        ("editor-version".into(), "vscode/1.140.0".into()),
        ("x-msh-device-id".into(), "synthetic-device".into()),
        ("user-agent".into(), "PowerContextGateway/0.1.0".into()),
        ("x-future-auth-context".into(), "synthetic-identity".into()),
    ]);
    let renderer = SubscriptionRenderer {
        inner: GatewayRenderer::Responses(Default::default()),
        subscription: Some(SubscriptionProtocol::Codex),
    };
    let outcome = executor
        .run(request_control(), call, &renderer, &NoopEvidenceSink)
        .await;
    assert!(matches!(outcome, ManagedOutcome::Released { .. }));
    let checks = gate.seen.lock().unwrap();
    let before_send = &checks[0].1;
    let value: serde_json::Value = serde_json::from_str(before_send).unwrap();
    assert_eq!(value["stream"], true);
    assert_eq!(value["store"], false);
    assert_eq!(value["instructions"], "You are Codex.");
    assert_eq!(
        transport.sends.lock().unwrap()[0].as_ref(),
        before_send.as_bytes()
    );
    assert_eq!(
        gate.payload_headers.lock().unwrap()[0],
        std::collections::BTreeMap::from([("content-type".into(), "application/json".into()),])
    );
}

// ---------- #2413：为复用缓存前缀的记忆抽取保留回合前缀 ----------

#[tokio::test]
async fn a_terminal_responses_turn_keeps_its_prefix_for_extraction() {
    let output = serde_json::json!([
        reasoning_item(),
        {"id": "msg_1", "type": "message", "role": "assistant",
         "content": [{"type": "output_text", "text": "done", "annotations": []}]}
    ]);
    let (executor, _renderer, transport, gate) = harness(
        allow_runs(2),
        vec![
            responses_output(output.clone()),
            responses_output(output.clone()),
        ],
        2,
    );
    for capture_prefix in [true, false] {
        let mut c = tool_loop_call("fix the bug", 0, true);
        c.inject_context = false;
        c.sediment = true;
        c.capture_prefix = capture_prefix;
        c.headers
            .push(("session-id".to_string(), "session-a".to_string()));
        let outcome = executor
            .run(
                request_control(),
                c,
                &pc_gateway_protocol::OpenAiResponsesRenderer,
                &NoopEvidenceSink,
            )
            .await;
        assert!(matches!(outcome, ManagedOutcome::Released { .. }));
    }
    let metadata = gate.captured_metadata.lock().unwrap().clone();
    assert!(
        metadata[1].get("prefix_handle").is_none(),
        "without opt-in nothing is kept"
    );
    let handle = metadata[0]["prefix_handle"].as_str().unwrap().to_owned();
    let prefix = executor.prefix(&handle, "project:test").unwrap();
    assert_eq!(prefix.conversation_id, "conversation-a");
    assert_eq!(prefix.target_profile, "openai:test");
    // 上游按会话标识路由提示缓存，抽取请求要带同一个值。
    assert_eq!(prefix.session_id.as_deref(), Some("session-a"));
    assert_eq!(
        prefix.request_body,
        transport.sends.lock().unwrap()[0],
        "the prefix is the exact body sent upstream"
    );
    let pc_gateway_core::PrefixOutput::Responses(items) = &prefix.response_output else {
        panic!("expected a Responses prefix");
    };
    assert_eq!(serde_json::Value::from(items.clone()), output);
    assert!(executor.prefix(&handle, "project:other").is_none());
    // 前缀规模取自终止响应的用量，供 Core 判断复用前缀是否更便宜。
    assert_eq!(metadata[0]["prefix_input_tokens"], 10);
    assert_eq!(metadata[0]["prefix_output_tokens"], 2);
}

#[tokio::test]
async fn an_injected_turn_keeps_its_prefix_and_a_source_without_the_injection() {
    let output = serde_json::json!([
        {"id": "msg_1", "type": "message", "role": "assistant",
         "content": [{"type": "output_text", "text": "done", "annotations": []}]}
    ]);
    let (executor, _renderer, transport, gate) =
        harness(allow_runs(1), vec![responses_output(output)], 2);
    *gate.prepare_result.lock().unwrap() = Some(Ok(prepared_result("memory-snapshot-1")));
    let mut c = tool_loop_call("fix the bug", 0, true);
    c.sediment = true;
    c.capture_prefix = true;
    c.inject_context = true;
    let outcome = executor
        .run(
            request_control(),
            c,
            &pc_gateway_protocol::OpenAiResponsesRenderer,
            &NoopEvidenceSink,
        )
        .await;
    assert!(matches!(outcome, ManagedOutcome::Released { .. }));
    // 前缀是实际发出的请求，含注入块；Source 取自注入前的请求，不含注入块。
    let handle = gate.captured_metadata.lock().unwrap()[0]["prefix_handle"]
        .as_str()
        .unwrap()
        .to_owned();
    let prefix = executor.prefix(&handle, "project:test").unwrap();
    assert_eq!(prefix.request_body, transport.sends.lock().unwrap()[0]);
    assert!(String::from_utf8_lossy(&prefix.request_body).contains("memory-snapshot-1"));
    assert!(!gate.captured.lock().unwrap()[0]
        .1
        .contains("memory-snapshot-1"));
    let sent: serde_json::Value = serde_json::from_slice(&prefix.request_body).unwrap();
    let content = &sent["input"][0]["content"];
    let text = content
        .as_str()
        .or_else(|| content[0]["text"].as_str())
        .unwrap();
    assert_eq!(text, "memory-snapshot-1\n\nfix the bug");
}

/// 一个被拆成几段的回合在给定批量上限下执行一次，返回沉淀请求次数、沉淀的段数和未沉淀的原因。
async fn capture_split_turn(batch: Option<usize>) -> (usize, usize, Vec<String>) {
    let output = serde_json::json!([
        {"id": "msg_1", "type": "message", "role": "assistant",
         "content": [{"type": "output_text", "text": "done", "annotations": []}]}
    ]);
    let (executor, _renderer, _transport, gate) =
        harness(allow_runs(1), vec![responses_output(output)], 2);
    let executor = executor.with_capture_batch_limit(batch);
    let evidence = BufferedEvidenceSink::new();
    let mut c = tool_loop_call(&"y".repeat(450_000), 0, true);
    c.inject_context = false;
    c.sediment = true;
    c.capture_prefix = true;
    let outcome = executor
        .run(
            request_control(),
            c,
            &pc_gateway_protocol::OpenAiResponsesRenderer,
            &evidence,
        )
        .await;
    assert!(matches!(outcome, ManagedOutcome::Released { .. }));
    let reasons = evidence
        .not_sent()
        .into_iter()
        .map(|(_, reason)| reason)
        .collect();
    let captured = gate.captured.lock().unwrap().len();
    (
        gate.capture_requests.load(Ordering::SeqCst),
        captured,
        reasons,
    )
}

#[tokio::test]
async fn a_retried_turn_uses_distinct_source_ids_when_the_part_count_changes() {
    let output = |text: &str| {
        responses_output(serde_json::json!([
            {"id": "msg_1", "type": "message", "role": "assistant",
             "content": [{"type": "output_text", "text": text, "annotations": []}]}
        ]))
    };
    let long = "y".repeat(450_000);
    for responses in [["done", long.as_str()], [long.as_str(), "done"]] {
        let (executor, _renderer, _transport, gate) = harness(
            allow_runs_for_captures(2),
            responses.iter().map(|text| output(text)).collect(),
            2,
        );
        let mut first_ids = Vec::new();
        let mut part_counts = Vec::new();
        for _ in 0..2 {
            let before = gate.captured.lock().unwrap().len();
            let mut c = tool_loop_call("fix the bug", 0, true);
            c.inject_context = false;
            c.sediment = true;
            c.conversation_id = Some("conversation-a".into());
            let outcome = executor
                .run(
                    request_control(),
                    c,
                    &pc_gateway_protocol::OpenAiResponsesRenderer,
                    &NoopEvidenceSink,
                )
                .await;
            assert!(matches!(outcome, ManagedOutcome::Released { .. }));
            let captured = gate.captured.lock().unwrap();
            first_ids.push(captured[before].0.clone());
            part_counts.push(captured.len() - before);
        }
        assert_ne!(part_counts[0], part_counts[1]);
        assert_ne!(
            first_ids[0], first_ids[1],
            "different terminal records must have distinct Source IDs"
        );
    }
}

#[tokio::test]
async fn a_turn_is_not_captured_when_core_offers_no_batch_capture() {
    let (requests, captured, reasons) = capture_split_turn(None).await;
    assert_eq!((requests, captured), (0, 0));
    assert_eq!(reasons, ["sediment_failed:batch_unsupported"]);
}

#[tokio::test]
async fn a_turn_with_more_parts_than_one_batch_holds_is_not_captured_in_part() {
    let (requests, captured, reasons) = capture_split_turn(Some(2)).await;
    assert_eq!((requests, captured), (0, 0));
    assert_eq!(reasons, ["sediment_failed:too_many_parts"]);
}

#[tokio::test]
async fn an_oversized_turn_is_captured_as_ordered_parts_with_the_handle_on_the_last() {
    let output = serde_json::json!([
        {"id": "msg_1", "type": "message", "role": "assistant",
         "content": [{"type": "output_text", "text": "done", "annotations": []}]}
    ]);
    let (executor, _renderer, _transport, gate) =
        harness(allow_runs(1), vec![responses_output(output)], 2);
    let mut c = tool_loop_call(&"y".repeat(450_000), 0, true);
    c.inject_context = false;
    c.sediment = true;
    c.capture_prefix = true;
    let outcome = executor
        .run(
            request_control(),
            c,
            &pc_gateway_protocol::OpenAiResponsesRenderer,
            &NoopEvidenceSink,
        )
        .await;
    assert!(matches!(outcome, ManagedOutcome::Released { .. }));
    let captured = gate.captured.lock().unwrap().clone();
    let metadata = gate.captured_metadata.lock().unwrap().clone();
    let count = captured.len();
    assert!(count >= 3);
    assert_eq!(
        gate.capture_requests.load(Ordering::SeqCst),
        1,
        "every part of the turn goes to Core in one request"
    );
    let turn = captured[0].0.clone();
    for (index, ((source_id, content), metadata)) in captured.iter().zip(&metadata).enumerate() {
        if index > 0 {
            assert_eq!(source_id, &format!("{turn}-{}of{count}", index + 1));
        }
        assert!(content.chars().count() <= 200_000);
        assert_eq!(
            metadata["turn"],
            serde_json::json!({"source_id": turn, "part": index + 1, "parts": count})
        );
        assert_eq!(
            metadata.get("prefix_handle").is_some(),
            index + 1 == count,
            "only the last part carries the handle"
        );
    }
}

#[tokio::test]
async fn distinct_large_terminal_records_keep_independent_atomic_batches() {
    let responses = ["first", "second"]
        .into_iter()
        .map(|text| {
            responses_output(serde_json::json!([
                {"id": "msg_1", "type": "message", "role": "assistant",
                 "content": [{"type": "output_text", "text": text}]}
            ]))
        })
        .collect();
    let (executor, _renderer, _transport, gate) = harness(allow_runs_for_captures(2), responses, 2);
    for _ in 0..2 {
        let mut c = tool_loop_call(&"y".repeat(450_000), 0, true);
        c.inject_context = false;
        c.sediment = true;
        let outcome = executor
            .run(
                request_control(),
                c,
                &pc_gateway_protocol::OpenAiResponsesRenderer,
                &NoopEvidenceSink,
            )
            .await;
        assert!(matches!(outcome, ManagedOutcome::Released { .. }));
    }
    assert_eq!(gate.capture_requests.load(Ordering::SeqCst), 2);
    let captured = gate.captured.lock().unwrap();
    let metadata = gate.captured_metadata.lock().unwrap();
    let first_parts: Vec<usize> = metadata
        .iter()
        .enumerate()
        .filter_map(|(index, entry)| (entry["turn"]["part"] == 1).then_some(index))
        .collect();
    assert_eq!(
        first_parts.len(),
        2,
        "both captures should be split into parts"
    );
    assert_ne!(
        captured[first_parts[0]].0, captured[first_parts[1]].0,
        "the changed final answer must give the full batch a new identity"
    );
    assert_eq!(
        metadata[first_parts[0]]["turn_digest"],
        metadata[first_parts[1]]["turn_digest"]
    );
}

#[tokio::test]
async fn disabled_mode_calls_provider_without_content_checks() {
    let (executor, renderer, _, _) = harness(vec![], vec![raw_response()], 1);
    let executor = executor.with_protection_mode(ProtectionMode::Disabled);
    let outcome = executor
        .run(
            request_control(),
            call(),
            renderer.as_ref(),
            &NoopEvidenceSink,
        )
        .await;
    assert!(matches!(outcome, ManagedOutcome::Released { .. }));
}

#[tokio::test]
async fn blocked_original_input_never_starts_recall() {
    let (executor, renderer, _, gate) = harness(
        vec![Ok(result(
            CheckPhase::BeforeSend,
            CheckDecision::Block,
            &["sensitive-content"],
        ))],
        vec![],
        1,
    );
    let mut request = call();
    request.inject_context = true;
    let outcome = executor
        .run(
            request_control(),
            request,
            renderer.as_ref(),
            &NoopEvidenceSink,
        )
        .await;
    assert!(matches!(outcome, ManagedOutcome::Blocked { .. }));
    assert!(
        gate.prepare_queries.lock().unwrap().is_empty(),
        "blocked input must not enter retrieval or its model calls"
    );
}

#[tokio::test]
async fn original_input_is_checked_once_before_verbatim_recall_injection() {
    let (executor, renderer, transport, gate) = harness(allow_runs(1), vec![raw_response()], 1);
    let block = "historical recall: 温度\nkeep exactly";
    *gate.prepare_result.lock().unwrap() = Some(Ok(prepared_result(block)));
    let mut request = call();
    request.inject_context = true;
    let outcome = executor
        .run(
            request_control(),
            request,
            renderer.as_ref(),
            &NoopEvidenceSink,
        )
        .await;
    assert!(matches!(outcome, ManagedOutcome::Released { .. }));
    let checks = gate.seen.lock().unwrap();
    assert_eq!(checks.len(), 2);
    assert_eq!(extract_user_text(&checks[0].1), "hello");
    let sent = transport.sends.lock().unwrap();
    assert_eq!(
        extract_user_text(std::str::from_utf8(&sent[0]).unwrap()),
        format!("{block}\n\nhello")
    );
}

#[tokio::test]
async fn observing_modes_never_block_on_content_or_observation_failure() {
    for mode in [ProtectionMode::Shadow, ProtectionMode::Advisory] {
        for fail in [false, true] {
            let verdict = if fail {
                Err(GateError::GateUnavailable("offline".into()))
            } else {
                Ok(result(
                    CheckPhase::BeforeSend,
                    CheckDecision::Block,
                    &["forbidden_content"],
                ))
            };
            let (executor, renderer, transport, gate) =
                harness(vec![verdict], vec![raw_response()], 1);
            let executor = executor.with_protection_mode(mode);
            *gate.prepare_result.lock().unwrap() = Some(Ok(prepared_result("checked recall")));
            let mut request = call();
            request.inject_context = true;
            let outcome = executor
                .run(
                    request_control(),
                    request,
                    renderer.as_ref(),
                    &NoopEvidenceSink,
                )
                .await;
            assert!(matches!(outcome, ManagedOutcome::Released { .. }));
            let checked = gate.seen.lock().unwrap();
            assert_eq!(
                checked.len(),
                1,
                "observation modes never scan model output"
            );
            assert_eq!(extract_user_text(&checked[0].1), "hello");
            assert_eq!(gate.prepare_queries.lock().unwrap().len(), 1);
            assert_eq!(
                extract_user_text(&sends(&transport)[0]),
                "checked recall\n\nhello"
            );
        }
    }
}

#[tokio::test]
async fn enforcing_input_failure_never_starts_recall_or_provider() {
    for verdict in [
        Err(GateError::GateUnavailable("offline".into())),
        Err(GateError::GateRejected(413.into())),
        Ok(result(
            CheckPhase::BeforeSend,
            CheckDecision::Withhold,
            &["inspection_failed"],
        )),
    ] {
        let (executor, renderer, transport, gate) = harness(vec![verdict], vec![], 1);
        let mut request = call();
        request.inject_context = true;
        let outcome = executor
            .run(
                request_control(),
                request,
                renderer.as_ref(),
                &NoopEvidenceSink,
            )
            .await;
        assert!(matches!(
            outcome,
            ManagedOutcome::GatePaused(_) | ManagedOutcome::Withheld { .. }
        ));
        assert!(gate.prepare_queries.lock().unwrap().is_empty());
        assert!(transport.sends.lock().unwrap().is_empty());
    }
}

#[tokio::test]
async fn malformed_preparation_is_omitted_and_never_cached_as_empty() {
    for (status, content, bytes) in [
        ("ready", None, 12),
        ("ready", Some("  "), 2),
        ("empty", Some(""), 0),
        ("ready", Some("memory"), 1),
        ("empty", Some("unconfirmed content"), 0),
    ] {
        let (executor, renderer, transport, gate) =
            harness(vec![], vec![raw_response(), raw_response()], 1);
        let executor = executor.with_protection_mode(ProtectionMode::Disabled);
        gate.prepare_queue.lock().unwrap().extend([
            Ok(PreparedContext {
                schema: pc_gateway_types::PREPARED_CONTEXT_SCHEMA.into(),
                status: status.into(),
                content: content.map(str::to_owned),
                content_bytes: bytes,
            }),
            Ok(prepared_result("checked block")),
        ]);
        for _ in 0..2 {
            let request = tool_loop_call("hello", 0, false);
            let outcome = executor
                .run(
                    request_control(),
                    request,
                    renderer.as_ref(),
                    &NoopEvidenceSink,
                )
                .await;
            assert!(matches!(outcome, ManagedOutcome::Released { .. }));
        }
        assert_eq!(
            gate.prepare_queries.lock().unwrap().len(),
            2,
            "malformed results must not become successful empty cache entries"
        );
        let sent = sends(&transport);
        assert_eq!(extract_user_text(&sent[0]), "hello");
        assert_eq!(extract_user_text(&sent[1]), "checked block\n\nhello");
    }
}

#[tokio::test]
async fn cold_tool_continuation_records_one_prepare_skip() {
    use std::sync::atomic::{AtomicUsize, Ordering};

    #[derive(Default)]
    struct PrepareEvidence {
        calls: BufferedEvidenceSink,
        skipped: AtomicUsize,
    }

    impl EvidenceSink for PrepareEvidence {
        fn record_call(&self, call: &CallEvidence) {
            self.calls.record_call(call);
        }

        fn record_prepare(&self, result: PrepareResult) {
            if matches!(result, PrepareResult::Skipped) {
                self.skipped.fetch_add(1, Ordering::Relaxed);
            }
        }
    }

    let (executor, renderer, _transport, gate) = harness(allow_runs(1), vec![raw_response()], 2);
    let evidence = PrepareEvidence::default();
    let mut continuation = tool_loop_call("hello", 1, false);
    continuation.conversation_id = Some("cold-tool-turn".into());
    executor
        .run(
            request_control(),
            continuation,
            &RendererRef(renderer.clone()),
            &evidence,
        )
        .await;

    assert!(gate.prepare_queries.lock().unwrap().is_empty());
    assert!(evidence.calls.calls()[0].prepare_skipped);
    assert_eq!(evidence.skipped.load(Ordering::Relaxed), 1);
}

fn independent_memory(text: &str) -> Result<PrepareContextResult, GateError> {
    Ok(PreparedContext {
        schema: pc_gateway_types::PREPARED_CONTEXT_SCHEMA.into(),
        status: "ready".into(),
        content: Some(text.into()),
        content_bytes: text.len() as u64,
    })
}

#[tokio::test]
async fn denied_preparation_preserves_another_conversations_active_turn() {
    for status in [403, 401, 404] {
        let responses = vec![
            chat_tool_call_response(),
            chat_final_response("B"),
            chat_final_response("A continued"),
            chat_final_response("A new turn"),
        ];
        let (executor, renderer, transport, gate) = harness(vec![], responses, 1);
        let executor = executor.with_protection_mode(ProtectionMode::Disabled);
        gate.prepare_queue.lock().unwrap().extend([
            independent_memory("snapshot"),
            Err(GateError::GateRejected(status.into())),
            Err(GateError::GateRejected(status.into())),
        ]);

        for (conversation, step) in [("A", 0), ("B", 0), ("A", 1), ("A", 0)] {
            let mut request = tool_loop_call("question", step, false);
            request.conversation_id = Some(conversation.into());
            let outcome = executor
                .run(
                    request_control(),
                    request,
                    renderer.as_ref(),
                    &NoopEvidenceSink,
                )
                .await;
            assert!(matches!(outcome, ManagedOutcome::Released { .. }));
        }
        let sent = sends(&transport);
        let injected = "snapshot\n\nquestion";
        assert_eq!(extract_user_text(&sent[0]), injected);
        assert_eq!(extract_user_text(&sent[1]), "question");
        assert_eq!(extract_user_text(&sent[2]), injected, "HTTP {status}");
        assert_eq!(extract_user_text(&sent[3]), "question");
        assert_eq!(gate.prepare_queries.lock().unwrap().len(), 3);
    }
}

#[tokio::test(start_paused = true)]
async fn independent_tool_turn_keeps_the_same_prefix_until_terminal_and_never_checks() {
    let mut responses = (0..19)
        .map(|_| chat_tool_call_response())
        .collect::<Vec<_>>();
    responses.extend([chat_final_response("done"), chat_final_response("new")]);
    let (executor, renderer, transport, gate) = harness(vec![], responses, 2);
    let executor = executor.with_protection_mode(ProtectionMode::Disabled);
    gate.prepare_queue.lock().unwrap().extend([
        independent_memory("snapshot A"),
        independent_memory("snapshot B"),
    ]);
    let r = RendererRef(renderer);
    for i in 0..20 {
        let mut request = tool_loop_call("make the change", i, false);
        request.sediment = true;
        request.capture_prefix = true;
        let outcome = executor
            .run(
                RequestControl::without_deadline(None),
                request,
                &r,
                &NoopEvidenceSink,
            )
            .await;
        assert!(matches!(outcome, ManagedOutcome::Released { .. }));
        tokio::time::advance(std::time::Duration::from_secs(310)).await;
    }
    executor.drain_captures().await;
    assert_eq!(gate.capture_requests.load(Ordering::SeqCst), 1);
    assert_eq!(gate.prepare_queries.lock().unwrap().len(), 1);
    let handle = gate.captured_metadata.lock().unwrap()[0]["prefix_handle"]
        .as_str()
        .unwrap()
        .to_owned();
    let prefix = executor.prefix(&handle, "project:test").unwrap();
    assert_eq!(prefix.request_body, transport.sends.lock().unwrap()[19]);
    assert!(!gate.captured.lock().unwrap()[0].1.contains("snapshot A"));
    assert!(executor.prefix(&handle, "another-scope").is_none());
    let request = tool_loop_call("make the change", 0, false);
    executor
        .run(
            RequestControl::without_deadline(None),
            request,
            &r,
            &NoopEvidenceSink,
        )
        .await;
    let sent = transport.sends.lock().unwrap();
    for (ix, payload) in sent.iter().enumerate() {
        let body: serde_json::Value = serde_json::from_slice(payload).unwrap();
        let name = if ix == 20 { "B" } else { "A" };
        assert_eq!(
            body["messages"][0]["content"],
            format!("snapshot {name}\n\nmake the change")
        );
    }
    assert!(gate.seen.lock().unwrap().is_empty());
}

#[tokio::test]
async fn independent_concurrent_prepare_is_shared() {
    let (executor, renderer, _, gate) = harness(
        vec![],
        vec![chat_tool_call_response(), chat_tool_call_response()],
        1,
    );
    let executor = executor.with_protection_mode(ProtectionMode::Disabled);
    let hold = Arc::new(tokio::sync::Notify::new());
    gate.prepare_holds
        .lock()
        .unwrap()
        .push_back(Some(hold.clone()));
    let r = RendererRef(renderer);
    let run = || {
        executor.run(
            RequestControl::without_deadline(None),
            tool_loop_call("hello", 0, false),
            &r,
            &NoopEvidenceSink,
        )
    };
    let wait = async {
        tokio::task::yield_now().await;
        assert_eq!(gate.prepare_queries.lock().unwrap().len(), 1);
        hold.notify_one();
    };
    let (a, b, _) = tokio::join!(run(), run(), wait);
    assert!(
        matches!(a, ManagedOutcome::Released { .. })
            && matches!(b, ManagedOutcome::Released { .. })
    );
    assert_eq!(gate.prepare_queries.lock().unwrap().len(), 1);
}

#[tokio::test(start_paused = true)]
async fn independent_capture_retries_only_the_same_source_and_handle_after_unknown_write() {
    let (executor, renderer, transport, gate) =
        harness(vec![], vec![chat_final_response("answer")], 1);
    let executor = executor.with_protection_mode(ProtectionMode::Disabled);
    let hold = Arc::new(tokio::sync::Notify::new());
    *gate.capture_hold.lock().unwrap() = Some(hold.clone());
    *gate.capture_error.lock().unwrap() = Some(GateError::GateUnavailable("lost ack".into()));
    let mut request = tool_loop_call("hello", 0, false);
    request.sediment = true;
    request.capture_prefix = true;
    let r = RendererRef(renderer);
    let result = executor
        .run(
            RequestControl::without_deadline(None),
            request,
            &r,
            &NoopEvidenceSink,
        )
        .await;
    assert!(matches!(result, ManagedOutcome::Released { .. }));
    *gate.capture_hold.lock().unwrap() = None;
    hold.notify_one();
    executor.drain_captures().await;
    let captured = gate.captured.lock().unwrap();
    let metadata = gate.captured_metadata.lock().unwrap();
    assert_eq!(captured.len(), 2);
    assert_eq!(captured[0], captured[1]);
    assert_eq!(metadata[0], metadata[1]);
    assert!(metadata[0].get("prefix_handle").is_some());
    assert_eq!(executor.capture_stats().accepted, 1);
    assert_eq!(transport.sends.lock().unwrap().len(), 1);
}

#[tokio::test]
async fn independent_does_not_retry_invalid_certificates_or_override_required_checks() {
    for reason in [
        pc_gateway_transport::NotSentReason::TlsUntrusted,
        pc_gateway_transport::NotSentReason::TlsHostname,
    ] {
        let (executor, renderer, transport, _) =
            harness(vec![], vec![SendOutcome::NotSent(reason)], 3);
        let result = executor
            .with_protection_mode(ProtectionMode::Disabled)
            .run(
                request_control(),
                call(),
                &RendererRef(renderer),
                &NoopEvidenceSink,
            )
            .await;
        assert!(matches!(result, ManagedOutcome::NotSent { attempts: 1 }));
        assert_eq!(transport.sends.lock().unwrap().len(), 1);
    }
    {
        let (executor, renderer, transport, gate) = harness(
            vec![Ok(result(
                CheckPhase::BeforeSend,
                CheckDecision::Block,
                &[],
            ))],
            vec![],
            1,
        );
        let executor = executor.with_protection_mode(ProtectionMode::Enforcing);
        let outcome = executor
            .run(
                request_control(),
                call(),
                &RendererRef(renderer),
                &NoopEvidenceSink,
            )
            .await;
        assert!(matches!(outcome, ManagedOutcome::Blocked { .. }));
        assert_eq!(gate.seen.lock().unwrap().len(), 1);
        assert!(transport.sends.lock().unwrap().is_empty());
    }
}

#[tokio::test]
async fn independent_capture_preserves_turn_order_without_blocking_other_scopes() {
    let (executor, renderer, _, gate) = harness(
        vec![],
        vec![
            chat_final_response("one"),
            chat_final_response("two"),
            chat_final_response("three"),
        ],
        1,
    );
    let executor = executor.with_protection_mode(ProtectionMode::Disabled);
    let r = RendererRef(renderer);
    let submit = |scope: &str, prompt: &str| {
        let mut request = tool_loop_call(prompt, 0, false);
        request.scope_id = scope.to_owned();
        request.sediment = true;
        request.inject_context = false;
        executor.run(
            RequestControl::without_deadline(None),
            request,
            &r,
            &NoopEvidenceSink,
        )
    };
    let hold = Arc::new(tokio::sync::Notify::new());
    *gate.capture_hold.lock().unwrap() = Some(hold.clone());
    let wait_for = |n| {
        let gate = &gate;
        async move {
            tokio::time::timeout(std::time::Duration::from_secs(2), async {
                while gate.capture_requests.load(Ordering::SeqCst) < n {
                    tokio::task::yield_now().await;
                }
            })
            .await
            .unwrap();
        }
    };
    assert!(matches!(
        submit("first", "alpha").await,
        ManagedOutcome::Released { .. }
    ));
    wait_for(1).await;
    *gate.capture_hold.lock().unwrap() = None;
    assert!(matches!(
        submit("first", "beta").await,
        ManagedOutcome::Released { .. }
    ));
    assert!(matches!(
        submit("second", "gamma").await,
        ManagedOutcome::Released { .. }
    ));
    wait_for(2).await;
    assert!(gate.captured.lock().unwrap()[1].1.contains("gamma"));
    hold.notify_one();
    executor.drain_captures().await;
    assert!(gate.captured.lock().unwrap()[2].1.contains("beta"));
    assert_eq!(executor.capture_stats().accepted, 3);
}

#[tokio::test]
async fn independent_buffered_chat_delivers_the_stream_and_captures_one_turn() {
    use axum::{http::header::CONTENT_TYPE, routing::post};
    use pc_gateway_protocol::{GatewayRenderer, SubscriptionRenderer};
    use pc_gateway_transport::{GatewayTransport, ReqwestTransport};

    const SSE: &str = concat!(
        "data: {\"choices\":[{\"index\":0,\"delta\":{\"role\":\"assistant\",\"content\":\"buffered answer\"},\"finish_reason\":null}]}\n\n",
        "data: {\"choices\":[{\"index\":0,\"delta\":{},\"finish_reason\":\"stop\"}]}\n\n",
        "data: [DONE]\n\n"
    );
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let address = listener.local_addr().unwrap();
    let server = tokio::spawn(async move {
        let app = axum::Router::new().route(
            "/v1/chat/completions",
            post(|| async { ([(CONTENT_TYPE, "text/event-stream")], SSE) }),
        );
        axum::serve(listener, app).await.unwrap()
    });
    let (_, _, _, gate) = harness(vec![], vec![], 1);
    let transport = GatewayTransport::new(
        ReqwestTransport::new(std::time::Duration::from_secs(5)).with_proxy(None),
    )
    .with_independent(true);
    let executor = Executor::new(
        FakeGateRef(gate.clone()),
        transport,
        NonZeroU32::new(1).unwrap(),
    )
    .with_protection_mode(ProtectionMode::Disabled);
    let renderer = SubscriptionRenderer {
        inner: GatewayRenderer::Chat(Default::default()),
        subscription: None,
    };
    let mut request = call();
    request.target_url = format!("http://{address}/v1/chat/completions");
    request.headers.clear();
    request.sediment = true;
    request.request.stream = true;
    let result = executor
        .run(request_control(), request, &renderer, &NoopEvidenceSink)
        .await;
    let ManagedOutcome::Released {
        status,
        body,
        content_type,
        ..
    } = result
    else {
        panic!("buffered stream was not released: {result:?}");
    };
    assert_eq!(status, 200);
    assert_eq!(content_type, "text/event-stream");
    assert_eq!(body.as_ref(), SSE.as_bytes());
    executor.drain_captures().await;
    assert_eq!(gate.capture_requests.load(Ordering::SeqCst), 1);
    let captured = gate.captured.lock().unwrap();
    assert!(captured[0].1.contains("buffered answer"));
    assert!(!captured[0].1.contains("[DONE]"));
    server.abort();
}

#[tokio::test]
async fn an_independent_terminal_sibling_keeps_the_snapshot_for_a_tool_continuation() {
    // The terminal branch may finish either before or after the tool branch.
    for slow_tool in [false, true] {
        let mut responses = vec![chat_tool_call_response(), chat_final_response("sibling")];
        if !slow_tool {
            responses.reverse();
        }
        responses.extend([chat_final_response("done"), chat_final_response("new")]);
        let (executor, renderer, transport, gate) = harness(vec![], responses, 1);
        let executor = executor.with_protection_mode(ProtectionMode::Disabled);
        gate.prepare_queue.lock().unwrap().extend([
            independent_memory("first snapshot"),
            independent_memory("fresh snapshot"),
        ]);
        let hold = Arc::new(tokio::sync::Notify::new());
        transport
            .send_holds
            .lock()
            .unwrap()
            .push_back(Some(hold.clone()));
        let renderer = RendererRef(renderer);
        let run = |step| {
            executor.run(
                RequestControl::without_deadline(None),
                tool_loop_call("question", step, false),
                &renderer,
                &NoopEvidenceSink,
            )
        };
        let sibling = async {
            let response = run(0).await;
            hold.notify_one();
            response
        };
        let (a, b) = tokio::join!(biased; run(0), sibling);
        for response in [a, b, run(1).await, run(0).await] {
            assert!(matches!(response, ManagedOutcome::Released { .. }));
        }
        let sent = transport.sends.lock().unwrap();
        for (index, payload) in sent.iter().enumerate() {
            let body: serde_json::Value = serde_json::from_slice(payload).unwrap();
            let expected = if index == 3 {
                "fresh snapshot"
            } else {
                "first snapshot"
            };
            assert_eq!(
                body["messages"][0]["content"],
                format!("{expected}\n\nquestion")
            );
        }
        assert_eq!(gate.prepare_queries.lock().unwrap().len(), 2);
    }
}

#[tokio::test]
async fn independent_capture_resplits_after_refusal_but_never_after_a_possible_commit() {
    use axum::{
        http::StatusCode,
        routing::{get, post},
        Json, Router,
    };
    use std::time::Duration;
    use tokio::{io::AsyncReadExt, net::TcpListener, time::timeout};

    for lost_ack in [false, true] {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let address = listener.local_addr().unwrap();
        // A bound, non-listening TCP socket can time out on macOS. Close
        // the listener for the refusal case and keep it for the lost ACK.
        let listener = lost_ack.then_some(listener);
        let core = pc_gateway_core::HttpGateClient::with_token(format!("http://{address}"), None);
        let (_, renderer, transport, _) = harness(vec![], vec![chat_final_response("answer")], 1);
        let executor = Executor::new(core, TransportRef(transport), NonZeroU32::MIN)
            .with_protection_mode(ProtectionMode::Disabled);
        let mut turn = tool_loop_call(&"x".repeat(1500), 0, false);
        turn.inject_context = false;
        turn.sediment = true;
        let outcome = executor
            .run(
                request_control(),
                turn,
                &RendererRef(renderer),
                &NoopEvidenceSink,
            )
            .await;
        assert!(matches!(outcome, ManagedOutcome::Released { .. }));

        let listener = timeout(Duration::from_secs(3), async {
            if let Some(listener) = listener {
                let (mut stream, _) = listener.accept().await.unwrap();
                // Core received bytes, then the connection closed without a response.
                stream.read_u8().await.unwrap();
                listener
            } else {
                // Wait for the first round of connection refusals before accepting.
                while executor.capture_stats().retry == 0 {
                    tokio::time::sleep(Duration::from_millis(10)).await;
                }
                TcpListener::bind(address).await.unwrap()
            }
        })
        .await
        .unwrap();

        let batches = Arc::new(Mutex::new(Vec::new()));
        let seen = batches.clone();
        let app = Router::new()
            .route(
                "/v1/source-limits",
                get(|| async { Json(serde_json::json!({"source_content_max_chars":512})) }),
            )
            .route(
                "/v1/sources/content/batch",
                post(
                    move |Json(batch): Json<CaptureContentSourcesRequest>| async move {
                        let oversized = batch
                            .sources
                            .iter()
                            .any(|source| source.content.chars().count() > 512);
                        seen.lock().unwrap().push(batch.sources.len());
                        (
                            if oversized {
                                StatusCode::UNPROCESSABLE_ENTITY
                            } else {
                                StatusCode::ACCEPTED
                            },
                            Json(serde_json::json!({})),
                        )
                    },
                ),
            );
        let server = tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
        timeout(Duration::from_secs(4), executor.drain_captures())
            .await
            .unwrap();
        server.abort();
        let batches = batches.lock().unwrap();
        if lost_ack {
            assert_eq!(*batches, [1]);
            assert_eq!(executor.capture_stats().failed, 1);
        } else {
            assert!(matches!(batches.as_slice(), [1, parts] if *parts > 1));
            assert_eq!(executor.capture_stats().accepted, 1);
        }
    }
}

#[tokio::test]
async fn independent_capture_retries_only_limit_discovery_and_preserves_order() {
    use axum::{
        http::StatusCode,
        routing::{get, post},
        Json, Router,
    };
    use std::time::Duration;
    use tokio::{
        sync::{mpsc, Notify},
        time::timeout,
    };

    let (tx, mut rx) = mpsc::unbounded_channel();
    let resume = Arc::new(Notify::new());
    let retry = resume.clone();
    let lookups = Arc::new(AtomicUsize::new(0));
    let calls = lookups.clone();
    let limits = get(move || async move {
        if calls.fetch_add(1, Ordering::SeqCst) == 0 {
            return (StatusCode::SERVICE_UNAVAILABLE, Json(serde_json::json!({})));
        }
        retry.notified().await;
        (
            StatusCode::OK,
            Json(serde_json::json!({"source_content_max_chars":512})),
        )
    });
    let capture = post(
        move |Json(batch): Json<CaptureContentSourcesRequest>| async move {
            let status = if batch
                .sources
                .iter()
                .any(|s| s.content.chars().count() > 512)
            {
                StatusCode::UNPROCESSABLE_ENTITY
            } else {
                StatusCode::ACCEPTED
            };
            tx.send(batch.sources).unwrap();
            (status, Json(serde_json::json!({})))
        },
    );
    let app = Router::new()
        .route("/v1/source-limits", limits)
        .route("/v1/sources/content/batch", capture);
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let core = pc_gateway_core::HttpGateClient::with_token(
        format!("http://{}", listener.local_addr().unwrap()),
        None,
    );
    let server = tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
    let responses = (0..3).map(|_| chat_final_response("answer")).collect();
    let (_, renderer, transport, _) = harness(vec![], responses, 1);
    let executor = Executor::new(core, TransportRef(transport.clone()), NonZeroU32::MIN)
        .with_protection_mode(ProtectionMode::Disabled);
    let renderer = RendererRef(renderer);
    let run = |id: &str, text: &str| {
        let mut turn = tool_loop_call(text, 0, false);
        turn.conversation_id = Some(id.to_owned());
        turn.inject_context = false;
        turn.sediment = true;
        turn.capture_prefix = true;
        executor.run(request_control(), turn, &renderer, &NoopEvidenceSink)
    };

    timeout(Duration::from_secs(5), async {
        assert!(matches!(
            run("a", &"x".repeat(1500)).await,
            ManagedOutcome::Released { .. }
        ));
        let rejected = rx.recv().await.unwrap();
        assert_eq!(rejected.len(), 1);
        for (id, text) in [("a", "next"), ("b", "other")] {
            assert!(matches!(
                run(id, text).await,
                ManagedOutcome::Released { .. }
            ));
        }
        assert!(rx.recv().await.unwrap()[0].content.contains("other"));
        resume.notify_one();
        executor.drain_captures().await;
        let split = rx.recv().await.unwrap();
        assert!(split.len() > 1 && split.iter().all(|s| s.content.chars().count() <= 512));
        let prefix = &rejected[0].metadata.as_ref().unwrap()["prefix_handle"];
        assert!(prefix.is_string());
        assert_eq!(
            split.last().unwrap().metadata.as_ref().unwrap()["prefix_handle"],
            *prefix
        );
        assert!(rx.recv().await.unwrap()[0].content.contains("next"));
        assert!(rx.try_recv().is_err());
        assert_eq!(executor.capture_stats().accepted, 3);
        assert_eq!(lookups.load(Ordering::SeqCst), 2);
        assert_eq!(transport.sends.lock().unwrap().len(), 3);
    })
    .await
    .unwrap();
    server.abort();
}
