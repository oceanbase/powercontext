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

use crate::{
    metrics::{Metrics, HTTP_STATUS_CLASSES},
    otlp,
    proxy::SharedProxy,
};
use axum::{
    extract::State,
    http::{header, HeaderMap, StatusCode},
    response::IntoResponse,
};
use pc_gateway_evidence::{
    AttemptEvidence, AttemptOutcome, CallEvidence, CallStage, ClientRoute, DeliveryBoundary,
    DeliveryEvidence, EvidenceEvent, EvidenceSink, PrepareResult, RecallQueryPath,
    RecallRewriteResult, Sending, Terminal, TokenUsage, UsageCompleteness,
};
use pc_gateway_types::TurnKind;
use std::{
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc, Mutex, MutexGuard, OnceLock,
    },
    time::Instant,
};

pub(crate) struct Telemetry {
    metrics: Metrics,
    exporter: Option<otlp::Exporter>,
    logs: Option<otlp::LogExporter>,
    session_evidence: bool,
    last_recall: Mutex<Option<bool>>,
}

fn lock<T>(mutex: &Mutex<T>) -> MutexGuard<'_, T> {
    mutex.lock().unwrap_or_else(|error| error.into_inner())
}

impl Telemetry {
    pub(crate) fn new(
        evidence: Arc<dyn EvidenceSink>,
        exporter: Option<otlp::Exporter>,
        logs: Option<otlp::LogExporter>,
    ) -> Self {
        let metrics = Metrics::new(
            evidence,
            exporter.as_ref().map(otlp::Exporter::metrics),
            logs.as_ref().map(otlp::LogExporter::metrics),
        );
        Self {
            metrics,
            exporter,
            logs,
            session_evidence: false,
            last_recall: Mutex::new(None),
        }
    }

    pub(crate) fn last_recall_succeeded(&self) -> Option<bool> {
        *lock(&self.last_recall)
    }

    fn provider_usage(&self, purpose: &'static str, attempt: &AttemptEvidence) {
        let complete = match attempt.outcome {
            AttemptOutcome::Delivered | AttemptOutcome::UpstreamError => has_terminal(attempt),
            AttemptOutcome::PossiblySent
            | AttemptOutcome::LostAfterHandoff
            | AttemptOutcome::TimeoutAwaitingResponse
            | AttemptOutcome::BufferLimitExceeded => false,
            // No provider usage was expected on a definite pre-send failure.
            AttemptOutcome::ConnectRefused
            | AttemptOutcome::ConnectFailed
            | AttemptOutcome::TlsUntrusted
            | AttemptOutcome::TlsExpired
            | AttemptOutcome::TlsHostname
            | AttemptOutcome::TlsHandshake
            | AttemptOutcome::ProxyFailed
            | AttemptOutcome::RejectedLocally => return,
        };
        for (direction, value) in [
            ("input", &attempt.usage.input),
            ("output", &attempt.usage.output),
            ("cache_read", &attempt.usage.cache_read),
            ("cache_write", &attempt.usage.cache_write),
        ] {
            let tokens = known_tokens(value);
            self.metrics
                .provider_token_observations
                .get_or_create(&[
                    ("purpose", purpose),
                    ("direction", direction),
                    (
                        "observation",
                        if tokens.is_some() { "known" } else { "missing" },
                    ),
                ])
                .inc();
            if let Some(tokens) = tokens {
                self.metrics
                    .provider_tokens
                    .get_or_create(&[("purpose", purpose), ("direction", direction)])
                    .inc_by(tokens);
            }
        }
        if complete {
            record_cache(
                known_tokens(&attempt.usage.input),
                known_tokens(&attempt.usage.cache_read),
                |population| {
                    self.metrics
                        .provider_cache_responses
                        .get_or_create(&[("purpose", purpose), ("population", population)])
                        .inc();
                },
                |direction, count| {
                    self.metrics
                        .provider_cache_tokens
                        .get_or_create(&[("purpose", purpose), ("direction", direction)])
                        .inc_by(count);
                },
            );
        }
    }

    pub(crate) fn with_context_disambiguation(self, enabled: bool) -> Self {
        self.metrics.recall_enabled.set(i64::from(enabled));
        self
    }

    pub(crate) fn with_session_evidence(mut self, enabled: bool) -> Self {
        self.session_evidence = enabled;
        self
    }

    pub(crate) fn call(
        self: &Arc<Self>,
        evidence: Arc<dyn EvidenceSink>,
        headers: &HeaderMap,
        route: ClientRoute,
        call_id: &str,
    ) -> Arc<ModelCall> {
        self.metrics.in_flight.inc();
        let trace = self
            .exporter
            .as_ref()
            .and_then(|exporter| exporter.start(headers, route.metric_label(), call_id));
        Arc::new(ModelCall {
            telemetry: self.clone(),
            evidence,
            route,
            trace,
            internal: headers
                .get("x-powercontext-turn")
                .is_some_and(|h| h.as_bytes().eq_ignore_ascii_case(b"internal")),
            protocol: OnceLock::new(),
            connection: OnceLock::new(),
            cache_usage: OnceLock::new(),
            connection_failure: Mutex::new(None),
            admitted: AtomicBool::new(false),
            blocked_by_core: AtomicBool::new(false),
            completed: OnceLock::new(),
            phases: Mutex::new(Vec::new()),
            prepare_result: Mutex::new(None),
            delivery: OnceLock::new(),
            session_fingerprint: OnceLock::new(),
        })
    }
}

pub(crate) async fn scrape(State((state, _)): State<SharedProxy>) -> impl IntoResponse {
    let text = state
        .telemetry
        .metrics
        .render_snapshot(
            state
                .models
                .get()
                .map(|routes| {
                    routes.channels.iter().fold(
                        pc_gateway_core::CaptureStats::default(),
                        |mut total, channel| {
                            let next = channel.executor.capture_stats();
                            total.queued += next.queued;
                            total.started += next.started;
                            total.queue_wait_ms += next.queue_wait_ms;
                            total.retry += next.retry;
                            total.accepted += next.accepted;
                            total.skipped += next.skipped;
                            total.failed += next.failed;
                            total.prefixes += next.prefixes;
                            total.prefix_found += next.prefix_found;
                            total.prefix_missing += next.prefix_missing;
                            total
                        },
                    )
                })
                .unwrap_or_default(),
            state.epochs.as_ref(),
        )
        .map_err(|_| StatusCode::INTERNAL_SERVER_ERROR)?;
    Ok::<_, StatusCode>((
        [(
            header::CONTENT_TYPE,
            "application/openmetrics-text; version=1.0.0; charset=utf-8",
        )],
        text,
    ))
}

// A prefix callback is a model attempt, but is not an end-user request or an
// implicit recall. Keep it outside the main cache and delivery populations.
pub(crate) struct Extraction<'a>(pub &'a crate::AppState);

impl EvidenceSink for Extraction<'_> {
    fn record_call(&self, call: &CallEvidence) {
        self.0.evidence.record_call(call);
    }

    fn record_attempt_evidence(&self, attempt: &AttemptEvidence) {
        self.0.evidence.record_attempt_evidence(attempt);
        self.0.telemetry.provider_usage("prefix_extract", attempt);
    }
}

pub(crate) struct ModelCall {
    telemetry: Arc<Telemetry>,
    evidence: Arc<dyn EvidenceSink>,
    route: ClientRoute,
    trace: Option<otlp::Trace>,
    internal: bool,
    protocol: OnceLock<bool>,
    connection: OnceLock<pc_gateway_core::ExecutionObservation>,
    cache_usage: OnceLock<(Option<u64>, Option<u64>)>,
    connection_failure: Mutex<Option<&'static str>>,
    admitted: AtomicBool,
    blocked_by_core: AtomicBool,
    completed: OnceLock<(&'static str, u32, u64, &'static str)>,
    phases: Mutex<Vec<otlp::Phase>>,
    prepare_result: Mutex<Option<&'static str>>,
    delivery: OnceLock<Instant>,
    session_fingerprint: OnceLock<String>,
}

impl ModelCall {
    pub(crate) fn observe_connection(&self, observation: pc_gateway_core::ExecutionObservation) {
        let _ = self.connection.set(observation);
    }

    pub(crate) fn connection_failure(&self) -> Option<&'static str> {
        *lock(&self.connection_failure)
    }

    fn delivered_cache_usage(&self) {
        if self.internal
            || self.protocol.get() != Some(&true)
            || !self.connection.get().is_some_and(|connection| {
                connection.snapshot().local_delivery
                    == pc_gateway_core::LocalDeliveryState::Completed
            })
        {
            return;
        }
        let metrics = &self.telemetry.metrics;
        if let Some(&(input, cached)) = self.cache_usage.get() {
            record_cache(
                input,
                cached,
                |population| {
                    metrics
                        .delivered_cache_responses
                        .get_or_create(&[("population", population)])
                        .inc();
                },
                |direction, count| {
                    metrics
                        .delivered_cache_tokens
                        .get_or_create(&[("direction", direction)])
                        .inc_by(count);
                },
            );
        }
    }

    pub(crate) fn bind_session(&self, scope_id: &str, conversation_id: &str) {
        if self.telemetry.session_evidence {
            use std::collections::hash_map::RandomState;
            use std::hash::BuildHasher;
            static SESSION_KEY: std::sync::LazyLock<RandomState> =
                std::sync::LazyLock::new(RandomState::new);
            let fingerprint = SESSION_KEY.hash_one((scope_id, conversation_id));
            let _ = self.session_fingerprint.set(format!("{fingerprint:016x}"));
        }
    }

    fn export_log(&self, event: impl FnOnce() -> EvidenceEvent) {
        if let Some(logs) = &self.telemetry.logs {
            logs.record(
                event(),
                self.evidence.evidence_stats().unwrap_or_default(),
                self.trace.as_ref(),
            );
        }
    }

    fn phase(
        &self,
        name: &'static str,
        start: Instant,
        end: Instant,
        result: Option<&'static str>,
        attempt: Option<u32>,
    ) {
        if self.trace.is_some() {
            // Keep memory bounded even with many configured deterministic retries.
            let mut phases = lock(&self.phases);
            if phases.len() < 64 {
                phases.push(otlp::Phase {
                    name,
                    start,
                    end,
                    result,
                    attempt,
                });
            } else if let Some(trace) = &self.trace {
                trace.record("phases_truncated", "true");
            }
        }
    }
}

impl Drop for ModelCall {
    fn drop(&mut self) {
        self.delivered_cache_usage();
        self.telemetry.metrics.in_flight.dec();
        if self.admitted.load(Ordering::Relaxed) {
            self.telemetry.metrics.admitted.dec();
        }
        if let (Some(exporter), Some(trace), Some(&(terminal, attempts, duration, turn_kind))) = (
            &self.telemetry.exporter,
            self.trace.take(),
            self.completed.get(),
        ) {
            trace.record_session(
                self.session_fingerprint
                    .get()
                    .map_or("unbound", String::as_str),
            );
            exporter.finish(
                trace,
                &lock(&self.phases),
                terminal,
                attempts,
                duration,
                turn_kind,
            );
        }
    }
}

// An HTTP body may reach EOF without a complete protocol event. Report any
// known usage, but keep a truncated stream out of both cache populations.
fn has_terminal(attempt: &AttemptEvidence) -> bool {
    attempt.transport.and_then(|facts| facts.failure)
        != Some(pc_gateway_types::TransportFailure::MissingTerminal)
}

/// HTTP/adapter completion and local protocol delivery have distinct
/// denominators. Both pair input and cache only within a single response.
fn record_cache(
    input: Option<u64>,
    cached: Option<u64>,
    population: impl Fn(&'static str),
    tokens: impl Fn(&'static str, u64),
) {
    population("complete");
    if let Some(cached) = cached {
        population("read_known");
        if cached > 0 {
            population("hit");
        }
        if let Some(input) = input.filter(|input| *input >= cached) {
            population("paired");
            tokens("input", input);
            tokens("cache_read", cached);
            tokens("uncached", input - cached);
        }
    }
}

fn known_tokens(usage: &TokenUsage) -> Option<u64> {
    (usage.completeness == UsageCompleteness::Known)
        .then_some(usage.tokens)
        .flatten()
}

fn has_reported_usage(usage: &pc_gateway_evidence::UsageEvidence) -> bool {
    [
        &usage.input,
        &usage.output,
        &usage.cache_read,
        &usage.cache_write,
    ]
    .into_iter()
    .any(|value| known_tokens(value).is_some())
}

fn terminal_label(terminal: Terminal) -> &'static str {
    match terminal {
        Terminal::ReleaseAuthorized => "release_authorized",
        Terminal::Blocked => "blocked",
        Terminal::Withheld => "withheld",
        Terminal::SendIndeterminate => "send_indeterminate",
        Terminal::NotSent => "not_sent",
        Terminal::GatePaused => "gate_paused",
        Terminal::GateRejected => "gate_rejected",
        Terminal::Degraded => "degraded",
        Terminal::AdmissionExpired => "admission_expired",
        Terminal::Stopped(_) => "stopped",
        Terminal::Abandoned => "abandoned",
    }
}

/// Every label `terminal_label` can produce, used to seed bounded series.
pub(crate) const TERMINAL_LABELS: [&str; 11] = [
    "release_authorized",
    "blocked",
    "withheld",
    "send_indeterminate",
    "not_sent",
    "gate_paused",
    "gate_rejected",
    "degraded",
    "admission_expired",
    "stopped",
    "abandoned",
];

impl EvidenceSink for ModelCall {
    fn record_protocol_completion(&self, complete: bool) {
        if self.protocol.set(complete).is_ok() {
            let result = if complete { "complete" } else { "incomplete" };
            self.telemetry
                .metrics
                .protocol_responses
                .get_or_create(&[("route", self.route.metric_label()), ("result", result)])
                .inc();
        }
    }
    fn client_route(&self) -> Option<ClientRoute> {
        Some(self.route)
    }

    fn session_fingerprint(&self) -> Option<&str> {
        self.session_fingerprint.get().map(String::as_str)
    }

    fn record_attempt(&self, attempt: u32) {
        self.evidence.record_attempt(attempt);
    }

    fn record_not_sent(&self, attempt: u32, reason: &str) {
        self.evidence.record_not_sent(attempt, reason);
    }

    fn record_call(&self, call: &CallEvidence) {
        self.evidence.record_call(call);
        self.export_log(|| EvidenceEvent::Call(call.clone()));
        let terminal = terminal_label(call.terminal);
        let outcome = match call.sending {
            Sending::NoSend => "no_send",
            Sending::DefinitelyNotSent => "definitely_not_sent",
            Sending::PossiblySent => "possibly_sent",
            Sending::ResponseReceived
                if call.upstream_status.is_some_and(|status| status >= 400) =>
            {
                "upstream_error"
            }
            Sending::ResponseReceived => "response_received",
        };
        let turn_kind = call.turn_kind.map(TurnKind::as_str).unwrap_or("empty");
        let _ = self
            .completed
            .set((terminal, call.attempts, call.duration_ms, turn_kind));

        let metrics = &self.telemetry.metrics;
        if call.attempts == 0
            && matches!(
                call.terminal,
                Terminal::Blocked
                    | Terminal::Withheld
                    | Terminal::AdmissionExpired
                    | Terminal::GateRejected
            )
        {
            metrics
                .upstream_events
                .get_or_create(&[("event", "pre_send_block")])
                .inc();
        }
        metrics
            .calls
            .get_or_create(&[
                ("route", self.route.metric_label()),
                ("turn_kind", turn_kind),
                ("terminal", terminal),
                ("outcome", outcome),
            ])
            .inc();
        metrics
            .main_call_duration
            .get_or_create(&[("route", self.route.metric_label())])
            .observe(call.duration_ms as f64);
        if let Some(trace) = &self.trace {
            trace.record("model_send_outcome", outcome);
        }
        let exemplar = self
            .trace
            .as_ref()
            .map(|trace| [("trace_id", trace.id().to_string())]);
        metrics
            .call_duration
            .observe(call.duration_ms as f64, exemplar, None);
        if let Some(value) = call.release_decision_ms {
            metrics.release_decision.observe(value as f64);
        }
        if let Some(value) = call.release_authorized_ms {
            metrics.release_authorized.observe(value as f64);
        }
        match call.terminal {
            Terminal::Blocked | Terminal::GateRejected => {
                let class = if call.release_decision_ms.is_some() {
                    "core_release"
                } else if self.blocked_by_core.load(Ordering::Relaxed) {
                    "core_send"
                } else {
                    "local"
                };
                metrics
                    .blocked
                    .get_or_create(&[("reason_class", class)])
                    .inc();
            }
            Terminal::Degraded => {
                metrics.degraded.inc();
            }
            _ => {}
        }
        if call.sending == Sending::PossiblySent {
            metrics.send_indeterminate.inc();
        }
        // A call stopped before sending has no provider usage to report as missing.
        if call.sending != Sending::ResponseReceived && !has_reported_usage(&call.usage) {
            return;
        }
        for (direction, usage) in [
            ("input", &call.usage.input),
            ("output", &call.usage.output),
            ("cache_read", &call.usage.cache_read),
            ("cache_write", &call.usage.cache_write),
        ] {
            let completeness = match usage.completeness {
                UsageCompleteness::Known => Some("known"),
                UsageCompleteness::Reconciled => Some("reconciled"),
                UsageCompleteness::Unknown | UsageCompleteness::Estimated => None,
            };
            match (usage.tokens, completeness) {
                (Some(tokens), Some(completeness)) => {
                    metrics
                        .tokens
                        .get_or_create(&[("direction", direction), ("completeness", completeness)])
                        .inc_by(tokens);
                }
                _ => {
                    metrics
                        .tokens_missing
                        .get_or_create(&[("direction", direction)])
                        .inc();
                }
            }
        }
    }

    fn record_auxiliary_call(&self, call: &CallEvidence) {
        self.evidence.record_call(call);
        self.export_log(|| EvidenceEvent::Call(call.clone()));
        let metrics = &self.telemetry.metrics;
        let terminal = terminal_label(call.terminal);
        metrics
            .recall_aux_termination
            .get_or_create(&[("route", self.route.metric_label()), ("terminal", terminal)])
            .inc();
        metrics
            .recall_aux_duration
            .get_or_create(&[("route", self.route.metric_label())])
            .observe(call.duration_ms as f64);
    }

    fn record_auxiliary_attempt(&self, attempt: &AttemptEvidence) {
        self.telemetry.provider_usage("recall_aux", attempt);
        self.evidence.record_attempt_evidence(attempt);
        self.export_log(|| EvidenceEvent::Attempt(attempt.clone()));
        let metrics = &self.telemetry.metrics;
        let route = self.route.metric_label();
        let status = attempt
            .http_status
            .filter(|status| (100..=599).contains(status))
            .map_or_else(|| "no_response".to_owned(), |status| status.to_string());
        metrics
            .recall_aux_status
            .get_or_create(&[("route", route.to_owned()), ("status", status)])
            .inc();
        metrics
            .recall_aux_attempt_duration
            .get_or_create(&[("route", route)])
            .observe(attempt.duration_ms as f64);
        if !matches!(
            attempt.outcome,
            AttemptOutcome::Delivered | AttemptOutcome::UpstreamError
        ) {
            return;
        }
        let paired = known_tokens(&attempt.usage.input)
            .zip(known_tokens(&attempt.usage.cache_read))
            .filter(|(input, cached)| *input > 0 && cached <= input);
        let usage = if let Some((input, cached)) = paired {
            for (direction, count) in [("input", input), ("cache_read", cached)] {
                metrics
                    .recall_aux_cache_tokens
                    .get_or_create(&[("route", route), ("direction", direction)])
                    .inc_by(count);
            }
            "paired"
        } else {
            "missing"
        };
        metrics
            .recall_aux_cache_coverage
            .get_or_create(&[("route", route), ("usage", usage)])
            .inc();
    }

    fn record_before_send_result(&self, result: &'static str) {
        if let Some(trace) = &self.trace {
            trace.record("before_send_result", result);
            let now = Instant::now();
            self.phase("check.before_send.result", now, now, Some(result), None);
        }
    }

    fn record_transport_handoff(&self, attempt: u32, has_context: bool) {
        let result = if has_context {
            "with_context"
        } else {
            "without_context"
        };
        if let Some(trace) = &self.trace {
            trace.record("context_handoff", result);
            let now = Instant::now();
            self.phase("upstream.handoff", now, now, Some(result), Some(attempt));
        }
    }

    fn record_recall_query(&self, path: RecallQueryPath) {
        if let Some(trace) = &self.trace {
            trace.record("recall_path", path.as_str());
        }
        self.telemetry
            .metrics
            .recall_queries
            .get_or_create(&[
                ("route", self.route.metric_label()),
                ("path", path.as_str()),
            ])
            .inc();
    }

    fn record_recall_rewrite(&self, result: RecallRewriteResult) {
        let result = match result {
            RecallRewriteResult::Rewritten => "rewritten",
            RecallRewriteResult::Unchanged => "unchanged",
            RecallRewriteResult::Skipped => "skipped",
            RecallRewriteResult::InvalidResponse => "invalid_response",
            RecallRewriteResult::Fallback => "fallback",
        };
        if let Some(trace) = &self.trace {
            trace.record("recall_rewrite", result);
            let now = Instant::now();
            self.phase("recall.decision", now, now, Some(result), None);
        }
        self.telemetry
            .metrics
            .recall_rewrite
            .get_or_create(&[("route", self.route.metric_label()), ("result", result)])
            .inc();
    }

    fn record_rewritten_prepare(&self, result: PrepareResult, bytes: u64) {
        let result = match result {
            PrepareResult::Prepared => "prepared",
            PrepareResult::Empty => "empty",
            PrepareResult::Failed => "failed",
            PrepareResult::Replay | PrepareResult::Skipped => return,
        };
        if let Some(trace) = &self.trace {
            match result {
                "empty" => trace.record("rewritten_prepare_empty", "true"),
                "failed" => trace.record("rewritten_prepare_failed", "true"),
                _ => {}
            }
        }
        let metrics = &self.telemetry.metrics;
        metrics
            .rewritten_prepare
            .get_or_create(&[("route", self.route.metric_label()), ("result", result)])
            .inc();
        if bytes > 0 {
            metrics
                .rewritten_context_bytes
                .get_or_create(&[("route", self.route.metric_label())])
                .observe(bytes as f64);
        }
    }

    fn record_attempt_evidence(&self, attempt: &AttemptEvidence) {
        self.telemetry
            .provider_usage(if self.internal { "internal" } else { "main" }, attempt);
        if attempt.outcome == AttemptOutcome::Delivered {
            let _ = self.cache_usage.set((
                known_tokens(&attempt.usage.input),
                known_tokens(&attempt.usage.cache_read),
            ));
        }
        self.evidence.record_attempt_evidence(attempt);
        self.export_log(|| EvidenceEvent::Attempt(attempt.clone()));
        let outcome = match attempt.outcome {
            AttemptOutcome::PossiblySent => "possibly_sent",
            AttemptOutcome::Delivered => "delivered",
            AttemptOutcome::UpstreamError => "upstream_error",
            AttemptOutcome::ConnectRefused => "connect_refused",
            AttemptOutcome::ConnectFailed => "connect_failed",
            AttemptOutcome::TlsUntrusted => "tls_untrusted",
            AttemptOutcome::TlsExpired => "tls_expired",
            AttemptOutcome::TlsHostname => "tls_hostname",
            AttemptOutcome::TlsHandshake => "tls_handshake",
            AttemptOutcome::ProxyFailed => "proxy_failed",
            AttemptOutcome::RejectedLocally => "rejected_locally",
            AttemptOutcome::LostAfterHandoff => "lost_after_handoff",
            AttemptOutcome::TimeoutAwaitingResponse => "timeout_awaiting_response",
            AttemptOutcome::BufferLimitExceeded => "buffer_limit_exceeded",
        };
        // Expose only a fixed category from the last main attempt. A prior
        // retry, proxy address or raw TLS diagnostic cannot reach the client.
        *lock(&self.connection_failure) = matches!(
            attempt.outcome,
            AttemptOutcome::TlsUntrusted
                | AttemptOutcome::TlsExpired
                | AttemptOutcome::TlsHostname
                | AttemptOutcome::TlsHandshake
                | AttemptOutcome::ProxyFailed
        )
        .then_some(outcome);
        if self.trace.is_some() {
            let now = Instant::now();
            self.phase(
                "upstream.result",
                now,
                now,
                Some(outcome),
                Some(attempt.attempt),
            );
        }
        let metrics = &self.telemetry.metrics;
        metrics
            .attempts
            .get_or_create(&[
                ("route", self.route.metric_label()),
                ("attempt_outcome", outcome),
            ])
            .inc();
        if attempt.attempt > 1 {
            metrics
                .upstream_events
                .get_or_create(&[("event", "retry")])
                .inc();
        }
        if let Some(status) = attempt.http_status {
            metrics
                .upstream_events
                .get_or_create(&[("event", "http_response")])
                .inc();
            let status_class = match status {
                100..=599 => HTTP_STATUS_CLASSES[(status / 100 - 1) as usize],
                _ => "other",
            };
            metrics
                .upstream_http_responses
                .get_or_create(&[
                    ("route", self.route.metric_label()),
                    ("status_class", status_class),
                ])
                .inc();
            if status == 429 {
                metrics
                    .upstream_http_rate_limited
                    .get_or_create(&[("route", self.route.metric_label())])
                    .inc();
            }
        }
        let complete = matches!(
            attempt.outcome,
            AttemptOutcome::Delivered | AttemptOutcome::UpstreamError
        ) && has_terminal(attempt);
        // A valid usage frame may precede a truncated HTTP body. It still
        // belongs to this attempt, outside the complete-response population.
        if complete || has_reported_usage(&attempt.usage) {
            metrics.attempt_tokens.record(&attempt.usage);
        }
        if complete {
            let population = |name| {
                metrics
                    .cache_responses
                    .get_or_create(&[("population", name)])
                    .inc()
            };
            population("complete");
            if let Some(cache_read) = known_tokens(&attempt.usage.cache_read) {
                population("read_known");
                if cache_read > 0 {
                    population("hit");
                }
                if let Some(input) = known_tokens(&attempt.usage.input) {
                    population("paired");
                    metrics
                        .cache_reuse_tokens
                        .get_or_create(&[("direction", "input")])
                        .inc_by(input);
                    metrics
                        .cache_reuse_tokens
                        .get_or_create(&[("direction", "cache_read")])
                        .inc_by(cache_read);
                }
            }
        }
        metrics.attempt_duration.observe(attempt.duration_ms as f64);
        if let Some(value) = attempt.request_body_bytes {
            metrics.request_body_bytes.observe(value as f64);
        }
        if let Some(value) = attempt.response_first_byte_ms {
            metrics.response_first_byte.observe(value as f64);
        }
        if let (Some(_), Some(value)) = (attempt.http_status, attempt.response_complete_ms) {
            metrics.response_complete.observe(value as f64);
        }
    }

    fn record_delivery(&self, delivery: &DeliveryEvidence) {
        self.evidence.record_delivery(delivery);
        self.export_log(|| EvidenceEvent::Delivery(delivery.clone()));
        let boundary = match delivery.boundary {
            DeliveryBoundary::FrameworkHandoff => "framework_handoff",
            DeliveryBoundary::FirstBodyFrame => "first_body_frame",
            DeliveryBoundary::FirstModelContent => "first_model_content",
            DeliveryBoundary::BodyCompleted => "body_completed",
            DeliveryBoundary::BodyDropped => "body_dropped",
        };
        self.telemetry
            .metrics
            .delivery_events
            .get_or_create(&[("boundary", boundary)])
            .inc();
        match delivery.boundary {
            DeliveryBoundary::FrameworkHandoff => {
                let _ = self.delivery.set(Instant::now());
            }
            DeliveryBoundary::BodyCompleted | DeliveryBoundary::BodyDropped => {
                if let Some(start) = self.delivery.get() {
                    let result = if matches!(delivery.boundary, DeliveryBoundary::BodyCompleted) {
                        "body_completed"
                    } else {
                        "body_dropped"
                    };
                    self.phase("delivery", *start, Instant::now(), Some(result), None);
                }
            }
            _ => {}
        }
    }

    fn record_stage(&self, stage: CallStage, started: Instant) {
        let metrics = &self.telemetry.metrics;
        let (name, histogram) = match stage {
            CallStage::Classify => ("classify", None),
            CallStage::Disambiguation => ("recall.disambiguation", None),
            CallStage::Enrich => ("enrich", None),
            CallStage::Prepare => ("prepare", Some(&metrics.prepare_duration)),
            CallStage::BeforeSend => (
                "check.before_send",
                Some(&metrics.check_before_send_duration),
            ),
            CallStage::BeforeRelease => (
                "check.before_release",
                Some(&metrics.check_before_release_duration),
            ),
            CallStage::Upstream(_) => ("upstream.send", None),
        };
        let end = Instant::now();
        if let Some(histogram) = histogram {
            histogram.observe(end.duration_since(started).as_millis() as f64);
        }
        let result = (self.trace.is_some() && matches!(stage, CallStage::Enrich))
            .then(|| lock(&self.prepare_result).take())
            .flatten();
        let attempt = match stage {
            CallStage::Upstream(attempt) => Some(attempt),
            _ => None,
        };
        self.phase(name, started, end, result, attempt);
    }

    fn record_prepare(&self, result: PrepareResult) {
        match result {
            PrepareResult::Prepared | PrepareResult::Empty => {
                *lock(&self.telemetry.last_recall) = Some(true)
            }
            PrepareResult::Failed => *lock(&self.telemetry.last_recall) = Some(false),
            _ => {}
        }
        let result = match result {
            PrepareResult::Replay => "hit_replay",
            PrepareResult::Prepared => "prepared",
            PrepareResult::Skipped => "skipped",
            PrepareResult::Failed => "failed",
            PrepareResult::Empty => "empty",
        };
        if let Some(trace) = &self.trace {
            match result {
                "prepared" => trace.record("prepare_prepared", "true"),
                "empty" => trace.record("prepare_empty", "true"),
                "failed" => trace.record("prepare_failed", "true"),
                _ => {}
            }
            let now = Instant::now();
            self.phase("recall.prepare_result", now, now, Some(result), None);
            *lock(&self.prepare_result) = Some(result);
        }
        self.telemetry
            .metrics
            .prepare
            .get_or_create(&[("result", result)])
            .inc();
    }

    fn record_context_refresh(&self) {
        self.telemetry.metrics.context_refresh.inc();
    }

    fn record_admission(&self, contexts: usize, bytes: u64) {
        if !self.admitted.swap(true, Ordering::Relaxed) {
            let metrics = &self.telemetry.metrics;
            metrics.admitted.inc();
            metrics.injected_contexts.inc_by(contexts as u64);
            metrics.injected_bytes.inc_by(bytes);
        }
    }

    fn record_core_block(&self) {
        self.blocked_by_core.store(true, Ordering::Relaxed);
    }

    fn record_withhold(&self, retryable: bool) {
        let label = if retryable { "true" } else { "false" };
        self.telemetry
            .metrics
            .withheld
            .get_or_create(&[("retryable", label)])
            .inc();
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use pc_gateway_evidence::{NoopEvidenceSink, TokenUsage, UsageEvidence};

    #[test]
    fn a_fresh_scrape_establishes_terminal_and_recall_baselines() {
        let telemetry = Telemetry::new(Arc::new(NoopEvidenceSink), None, None);
        let text = telemetry.metrics.render().unwrap();
        for sample in [
            r#"powercontext_gateway_calls_total{route="chat_completions",turn_kind="user_turn",terminal="gate_rejected",outcome="no_send"} 0"#,
            r#"powercontext_gateway_recall_rewrite_total{route="chat_completions",result="rewritten"} 0"#,
            r#"powercontext_gateway_recall_aux_calls_total{route="chat_completions",terminal="gate_rejected"} 0"#,
            r#"powercontext_gateway_recall_aux_attempts_total{route="chat_completions",status="no_response"} 0"#,
            r#"powercontext_gateway_recall_aux_cache_tokens_total{route="chat_completions",direction="cache_read"} 0"#,
            r#"powercontext_gateway_recall_aux_cache_responses_total{route="chat_completions",usage="paired"} 0"#,
        ] {
            assert!(text.lines().any(|line| line == sample), "missing {sample}");
        }
    }

    #[test]
    fn first_rare_terminal_events_increment_existing_series_and_keep_tail_buckets() {
        use pc_gateway_types::LifecycleStopReason;

        let evidence = Arc::new(NoopEvidenceSink);
        let telemetry = Arc::new(Telemetry::new(evidence.clone(), None, None));
        let before = telemetry.metrics.render().unwrap();
        for (terminal, sending, duration_ms, labels) in [
            (
                Terminal::Blocked,
                Sending::NoSend,
                20,
                r#"terminal="blocked",outcome="no_send""#,
            ),
            (
                Terminal::Withheld,
                Sending::NoSend,
                50,
                r#"terminal="withheld",outcome="no_send""#,
            ),
            (
                Terminal::Stopped(LifecycleStopReason::DeadlineExceeded),
                Sending::PossiblySent,
                179_000,
                r#"terminal="stopped",outcome="possibly_sent""#,
            ),
        ] {
            let call = telemetry.call(
                evidence.clone(),
                &HeaderMap::new(),
                ClientRoute::Responses,
                "fixture",
            );
            call.record_call(&CallEvidence {
                terminal,
                sending,
                duration_ms,
                ..Default::default()
            });
            let series = format!(
                r#"powercontext_gateway_calls_total{{route="responses",turn_kind="empty",{labels}}}"#,
            );
            let after = telemetry.metrics.render().unwrap();
            assert!(before.lines().any(|line| line == format!("{series} 0")));
            assert!(after.lines().any(|line| line == format!("{series} 1")));
        }
        let text = telemetry.metrics.render().unwrap();
        for sample in [
            r#"powercontext_gateway_call_duration_ms_bucket{le="120000.0"} 2"#,
            r#"powercontext_gateway_call_duration_ms_bucket{le="180000.0"} 3"#,
        ] {
            assert!(text.lines().any(|line| line == sample), "missing {sample}");
        }
    }

    #[test]
    fn per_purpose_coverage_distinguishes_missing_zero_and_unsent() {
        let telemetry = Telemetry::new(Arc::new(NoopEvidenceSink), None, None);
        for outcome in [
            AttemptOutcome::Delivered,
            AttemptOutcome::LostAfterHandoff,
            AttemptOutcome::TlsUntrusted,
        ] {
            let usage = if outcome == AttemptOutcome::Delivered {
                let known = |tokens| TokenUsage {
                    tokens: Some(tokens),
                    completeness: UsageCompleteness::Known,
                };
                UsageEvidence {
                    input: known(8),
                    cache_read: known(0),
                    ..Default::default()
                }
            } else {
                UsageEvidence::default()
            };
            telemetry.provider_usage(
                "internal",
                &AttemptEvidence {
                    outcome,
                    usage,
                    ..Default::default()
                },
            );
        }
        let metrics = telemetry.metrics.render().unwrap();
        for expected in [
            r#"provider_token_observations_total{purpose="internal",direction="cache_read",observation="known"} 1"#,
            r#"provider_token_observations_total{purpose="internal",direction="cache_read",observation="missing"} 1"#,
            r#"provider_cache_responses_total{purpose="internal",population="complete"} 1"#,
            r#"provider_cache_responses_total{purpose="internal",population="paired"} 1"#,
            r#"provider_cache_tokens_total{purpose="internal",direction="uncached"} 8"#,
        ] {
            assert!(metrics.contains(expected), "missing {expected}");
        }
        assert!(!metrics
            .contains(r#"provider_cache_responses_total{purpose="internal",population="hit"} 1"#));
    }

    #[test]
    fn a_truncated_response_can_have_usage_but_is_not_a_completed_cache_hit() {
        let evidence = Arc::new(NoopEvidenceSink);
        let telemetry = Arc::new(Telemetry::new(evidence.clone(), None, None));
        let call = telemetry.call(evidence, &HeaderMap::new(), ClientRoute::Chat, "fixture");
        let known = |n| TokenUsage {
            tokens: Some(n),
            completeness: UsageCompleteness::Known,
        };
        call.record_protocol_completion(false);
        call.record_attempt_evidence(&AttemptEvidence {
            attempt: 1,
            http_status: Some(200),
            outcome: AttemptOutcome::LostAfterHandoff,
            usage: UsageEvidence {
                input: known(8),
                cache_read: known(6),
                output: known(1),
                ..Default::default()
            },
            ..Default::default()
        });
        drop(call);
        let metrics = telemetry.metrics.render().unwrap();
        for expected in [
            r#"powercontext_gateway_attempt_tokens_total{direction="input"} 8"#,
            r#"powercontext_gateway_attempt_tokens_total{direction="output"} 1"#,
            r#"powercontext_gateway_attempt_tokens_total{direction="cache_read"} 6"#,
            r#"powercontext_gateway_cache_responses_total{population="complete"} 0"#,
            r#"powercontext_gateway_delivered_cache_responses_total{population="hit"} 0"#,
        ] {
            assert!(
                metrics.lines().any(|line| line == expected),
                "missing {expected}"
            );
        }
    }

    #[test]
    fn attempt_results_separate_http_headers_and_complete_usage() {
        let evidence = Arc::new(NoopEvidenceSink);
        let telemetry = Arc::new(Telemetry::new(evidence.clone(), None, None));
        let call = telemetry.call(evidence, &HeaderMap::new(), ClientRoute::Chat, "fixture");
        for attempt in [
            AttemptEvidence {
                attempt: 1,
                http_status: Some(429),
                outcome: AttemptOutcome::UpstreamError,
                ..Default::default()
            },
            AttemptEvidence {
                attempt: 1,
                http_status: Some(503),
                outcome: AttemptOutcome::LostAfterHandoff,
                ..Default::default()
            },
            AttemptEvidence {
                attempt: 1,
                outcome: AttemptOutcome::Delivered,
                usage: UsageEvidence {
                    input: TokenUsage {
                        tokens: Some(0),
                        completeness: UsageCompleteness::Known,
                    },
                    output: TokenUsage {
                        tokens: Some(42),
                        completeness: UsageCompleteness::Reconciled,
                    },
                    ..Default::default()
                },
                ..Default::default()
            },
        ] {
            call.record_attempt_evidence(&attempt);
        }
        let text = telemetry.metrics.render().unwrap();
        for sample in [
            r#"powercontext_gateway_upstream_events_total{event="http_response"} 2"#,
            r#"powercontext_gateway_upstream_http_responses_total{route="chat_completions",status_class="4xx"} 1"#,
            r#"powercontext_gateway_upstream_http_responses_total{route="chat_completions",status_class="5xx"} 1"#,
            r#"powercontext_gateway_upstream_http_rate_limited_total{route="chat_completions"} 1"#,
            r#"powercontext_gateway_attempt_tokens_total{direction="input"} 0"#,
            r#"powercontext_gateway_attempt_token_observations_total{direction="input",observation="known"} 1"#,
            r#"powercontext_gateway_attempt_token_observations_total{direction="input",observation="missing"} 1"#,
            r#"powercontext_gateway_attempt_tokens_total{direction="output"} 0"#,
            r#"powercontext_gateway_attempt_token_observations_total{direction="output",observation="missing"} 2"#,
            r#"powercontext_gateway_cache_responses_total{population="complete"} 2"#,
        ] {
            assert!(text.lines().any(|line| line == sample), "missing {sample}");
        }
    }
}
