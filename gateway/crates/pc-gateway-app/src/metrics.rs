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

use pc_gateway_evidence::{ClientRoute, EvidenceSink, UsageCompleteness, UsageEvidence};
use prometheus_client::{
    collector::Collector,
    encoding::{
        text::{encode, encode_registry},
        DescriptorEncoder, EncodeMetric, MetricEncoder,
    },
    metrics::{
        counter::{Atomic, ConstCounter, Counter},
        exemplar::HistogramWithExemplars,
        family::Family,
        gauge::{ConstGauge, Gauge},
        histogram::Histogram,
    },
    registry::Registry,
};
use std::{
    fmt,
    sync::{
        atomic::{AtomicU64, Ordering},
        Arc, Mutex,
    },
};

const BOUNDS: [u64; 17] = [
    1, 5, 10, 25, 50, 100, 250, 500, 1000, 2500, 5000, 15000, 30000, 60000, 90000, 120000, 180000,
];

pub(crate) const HTTP_STATUS_CLASSES: [&str; 6] = ["1xx", "2xx", "3xx", "4xx", "5xx", "other"];
const TOKEN_DIRECTIONS: [&str; 4] = ["input", "output", "cache_read", "cache_write"];

type Labels<const N: usize> = [(&'static str, &'static str); N];
type Counters<const N: usize> = Family<Labels<N>, Counter>;
type RouteHistograms = Family<Labels<1>, Histogram, fn() -> Histogram>;
type TraceLabels = [(&'static str, String); 1];

/// The Gateway only records fixed metric names and locally classified labels.
pub(crate) struct Metrics {
    registry: Registry,
    pub(crate) in_flight: Gauge,
    pub(crate) admitted: Gauge,
    pub(crate) calls: Counters<4>,
    pub(crate) attempts: Counters<2>,
    pub(crate) upstream_events: Counters<1>,
    pub(crate) upstream_http_responses: Counters<2>,
    pub(crate) upstream_http_rate_limited: Counters<1>,
    pub(crate) attempt_tokens: Arc<AttemptTokens>,
    pub(crate) delivery_events: Counters<1>,
    pub(crate) cache_responses: Counters<1>,
    pub(crate) protocol_responses: Counters<2>,
    pub(crate) delivered_cache_responses: Counters<1>,
    pub(crate) delivered_cache_tokens: Family<Labels<1>, Counter<u64, SaturatingAtomic>>,
    pub(crate) provider_tokens: Family<Labels<2>, Counter<u64, SaturatingAtomic>>,
    pub(crate) provider_token_observations: Counters<3>,
    pub(crate) provider_cache_responses: Counters<2>,
    pub(crate) provider_cache_tokens: Family<Labels<2>, Counter<u64, SaturatingAtomic>>,
    pub(crate) cache_reuse_tokens: Family<Labels<1>, Counter<u64, SaturatingAtomic>>,
    pub(crate) blocked: Counters<1>,
    pub(crate) degraded: Counter,
    pub(crate) send_indeterminate: Counter,
    pub(crate) prepare: Counters<1>,
    pub(crate) recall_enabled: Gauge,
    pub(crate) main_call_duration: RouteHistograms,
    pub(crate) recall_queries: Counters<2>,
    pub(crate) recall_rewrite: Counters<2>,
    pub(crate) recall_aux_termination: Counters<2>,
    pub(crate) recall_aux_status: Family<[(&'static str, String); 2], Counter>,
    pub(crate) recall_aux_duration: RouteHistograms,
    pub(crate) recall_aux_attempt_duration: RouteHistograms,
    pub(crate) recall_aux_cache_tokens: Family<Labels<2>, Counter<u64, SaturatingAtomic>>,
    pub(crate) recall_aux_cache_coverage: Counters<2>,
    pub(crate) rewritten_prepare: Counters<2>,
    pub(crate) rewritten_context_bytes: RouteHistograms,
    pub(crate) context_refresh: Counter,
    pub(crate) injected_contexts: Counter,
    pub(crate) injected_bytes: Counter,
    pub(crate) withheld: Counters<1>,
    pub(crate) tokens: Family<Labels<2>, Counter<u64, SaturatingAtomic>>,
    pub(crate) tokens_missing: Counters<1>,
    pub(crate) call_duration: HistogramWithExemplars<TraceLabels>,
    pub(crate) attempt_duration: Histogram,
    pub(crate) request_body_bytes: Histogram,
    pub(crate) response_first_byte: Histogram,
    pub(crate) response_complete: Histogram,
    pub(crate) release_decision: Histogram,
    pub(crate) release_authorized: Histogram,
    pub(crate) prepare_duration: Histogram,
    pub(crate) check_before_send_duration: Histogram,
    pub(crate) check_before_release_duration: Histogram,
}

impl Metrics {
    pub(crate) fn new(
        evidence: Arc<dyn EvidenceSink>,
        traces: Option<Arc<OtlpMetrics>>,
        logs: Option<Arc<OtlpMetrics>>,
    ) -> Self {
        let mut registry = Registry::with_prefix("powercontext_gateway");
        let attempt_tokens = Arc::new(AttemptTokens::default());
        registry.register_collector(Box::new(AttemptTokenCollector(attempt_tokens.clone())));
        registry.register_collector(Box::new(EvidenceCounters(evidence)));
        registry.register_collector(Box::new(OtlpCollector([
            ("traces", traces),
            ("logs", logs),
        ])));
        let buckets = || BOUNDS.into_iter().map(|bound| bound as f64);
        let route_durations = || {
            RouteHistograms::new_with_constructor(|| {
                Histogram::new(BOUNDS.map(|bound| bound as f64))
            })
        };
        macro_rules! metric {
            ($name:literal, $help:literal, $metric:expr $(,)?) => {{
                let metric = $metric;
                registry.register($name, $help, metric.clone());
                metric
            }};
        }
        let metrics = Self {
            recall_enabled: metric!(
                "context_disambiguation_enabled",
                "Effective Gateway context disambiguation configuration",
                Gauge::default(),
            ),
            main_call_duration: metric!(
                "main_call_duration_ms",
                "Completed main pipeline duration in milliseconds by public route",
                route_durations(),
            ),
            recall_queries: metric!(
                "recall_queries",
                "User turns by first recall path with context disambiguation enabled",
                Family::default(),
            ),
            recall_rewrite: metric!(
                "recall_rewrite",
                "Auxiliary recall decisions",
                Family::default(),
            ),
            recall_aux_termination: metric!(
                "recall_aux_calls",
                "Auxiliary pipeline calls by terminal outcome",
                Family::default(),
            ),
            recall_aux_status: metric!(
                "recall_aux_attempts",
                "Auxiliary transport attempts by HTTP status or no_response",
                Family::default(),
            ),
            recall_aux_duration: metric!(
                "recall_aux_duration_ms",
                "Auxiliary pipeline duration in milliseconds by public route",
                route_durations(),
            ),
            recall_aux_attempt_duration: metric!(
                "recall_aux_attempt_duration_ms",
                "Auxiliary model attempt duration in milliseconds by public route",
                route_durations(),
            ),
            recall_aux_cache_tokens: metric!(
                "recall_aux_cache_tokens",
                "Auxiliary cache read and input tokens from paired usage",
                Family::default(),
            ),
            recall_aux_cache_coverage: metric!(
                "recall_aux_cache_responses",
                "Complete auxiliary responses with and without paired cache usage",
                Family::default(),
            ),
            rewritten_prepare: metric!(
                "rewritten_prepare",
                "Core prepare outcomes for changed queries",
                Family::default(),
            ),
            rewritten_context_bytes: metric!(
                "rewritten_context_bytes",
                "Reusable context size in bytes after a rewrite by public route",
                RouteHistograms::new_with_constructor(|| {
                    Histogram::new([64., 256., 512., 1024., 2048., 4096., 8192., 16384.])
                }),
            ),
            in_flight: metric!("in_flight", "Model calls in flight", Gauge::default()),
            admitted: metric!(
                "admitted_in_flight",
                "Admitted model calls in flight",
                Gauge::default(),
            ),
            calls: metric!("calls", "Completed model calls", Counters::default()),
            attempts: metric!("attempts", "Model delivery attempts", Counters::default()),
            upstream_events: metric!(
                "upstream_events",
                "Observed retry attempts, HTTP responses and pre-send blocks",
                Counters::default(),
            ),
            upstream_http_responses: metric!(
                "upstream_http_responses",
                "Attempts with observed upstream HTTP response headers by status class",
                Counters::default(),
            ),
            upstream_http_rate_limited: metric!(
                "upstream_http_rate_limited",
                "Attempts with upstream HTTP status 429",
                Counters::default(),
            ),
            attempt_tokens,
            delivery_events: metric!(
                "delivery_events",
                "Observed local response delivery boundaries",
                Counters::default(),
            ),
            protocol_responses: metric!(
                "protocol_responses",
                "Independent model responses classified by protocol termination",
                Counters::default(),
            ),
            delivered_cache_responses: metric!(
                "delivered_cache_responses",
                "Protocol-complete, locally delivered independent model replies by cache population",
                Counters::default(),
            ),
            delivered_cache_tokens: metric!(
                "delivered_cache_tokens",
                "Paired token counts for protocol-complete, locally delivered independent model replies",
                Family::default(),
            ),
            provider_tokens: metric!(
                "provider_tokens",
                "Provider-reported tokens by operation including interrupted attempts with known usage",
                Family::default(),
            ),
            provider_token_observations: metric!(
                "provider_token_observations",
                "Known or missing provider token measurements by operation for potentially sent attempts",
                Counters::default(),
            ),
            provider_cache_responses: metric!(
                "provider_cache_responses",
                "Adapter-complete responses by operation and cache population",
                Counters::default(),
            ),
            provider_cache_tokens: metric!(
                "provider_cache_tokens",
                "Paired input, cache-read and uncached tokens on adapter-complete responses by operation",
                Family::default(),
            ),
            cache_responses: metric!(
                "cache_responses",
                "Complete adapter responses and cache observation populations",
                Counters::default(),
            ),
            cache_reuse_tokens: metric!(
                "cache_reuse_tokens",
                "Input and cache-read token counts paired on the same response",
                Family::default(),
            ),
            blocked: metric!("blocked", "Blocked model calls", Counters::default()),
            degraded: metric!("degraded", "Degraded model calls", Counter::default()),
            send_indeterminate: metric!(
                "send_indeterminate",
                "Model calls with indeterminate send",
                Counter::default(),
            ),
            prepare: metric!(
                "prepare",
                "Context preparation results",
                Counters::default(),
            ),
            context_refresh: metric!("context_refresh", "Context refreshes", Counter::default()),
            injected_contexts: metric!(
                "injected_contexts",
                "Admitted injected contexts",
                Counter::default(),
            ),
            injected_bytes: metric!(
                "injected_bytes",
                "Admitted injected context bytes",
                Counter::default(),
            ),
            withheld: metric!("withheld", "Withheld model calls", Counters::default()),
            tokens: metric!("tokens", "Provider-reported tokens", Family::default()),
            tokens_missing: metric!(
                "tokens_missing",
                "Unavailable provider token measurements",
                Counters::default(),
            ),
            call_duration: metric!(
                "call_duration_ms",
                "Model call duration in milliseconds",
                HistogramWithExemplars::new(buckets()),
            ),
            attempt_duration: metric!(
                "attempt_duration_ms",
                "Attempt duration in milliseconds",
                Histogram::new(buckets()),
            ),
            request_body_bytes: metric!(
                "request_body_bytes",
                "Serialized HTTP or WebSocket model request bytes, excluding headers and framing",
                Histogram::new(
                    (8..=24)
                        .step_by(2)
                        .map(|exponent| (1_u64 << exponent) as f64),
                ),
            ),
            response_first_byte: metric!(
                "response_first_byte_ms",
                "Time to first upstream response byte in milliseconds",
                Histogram::new(buckets()),
            ),
            response_complete: metric!(
                "response_complete_ms",
                "Time to complete the upstream HTTP body in milliseconds",
                Histogram::new(buckets()),
            ),
            release_decision: metric!(
                "release_decision_ms",
                "Time to release decision in milliseconds",
                Histogram::new(buckets()),
            ),
            release_authorized: metric!(
                "release_authorized_ms",
                "Time to release authorization in milliseconds",
                Histogram::new(buckets()),
            ),
            prepare_duration: metric!(
                "prepare_duration_ms",
                "Context preparation duration in milliseconds",
                Histogram::new(buckets()),
            ),
            check_before_send_duration: metric!(
                "check_before_send_duration_ms",
                "Before-send check duration in milliseconds",
                Histogram::new(buckets()),
            ),
            check_before_release_duration: metric!(
                "check_before_release_duration_ms",
                "Before-release check duration in milliseconds",
                Histogram::new(buckets()),
            ),
            registry,
        };

        // Seed bounded series so a scrape can establish a baseline before the first event.
        for route in ClientRoute::ALL.map(ClientRoute::metric_label) {
            for histogram in [
                &metrics.main_call_duration,
                &metrics.recall_aux_duration,
                &metrics.recall_aux_attempt_duration,
                &metrics.rewritten_context_bytes,
            ] {
                drop(histogram.get_or_create(&[("route", route)]));
            }
            for result in ["prepared", "empty", "failed"] {
                drop(
                    metrics
                        .rewritten_prepare
                        .get_or_create(&[("route", route), ("result", result)]),
                );
            }
            for path in pc_gateway_evidence::RecallQueryPath::ALL {
                drop(
                    metrics
                        .recall_queries
                        .get_or_create(&[("route", route), ("path", path.as_str())]),
                );
            }
            for result in [
                "rewritten",
                "unchanged",
                "skipped",
                "invalid_response",
                "fallback",
            ] {
                drop(
                    metrics
                        .recall_rewrite
                        .get_or_create(&[("route", route), ("result", result)]),
                );
            }
            for terminal in crate::telemetry::TERMINAL_LABELS {
                drop(
                    metrics
                        .recall_aux_termination
                        .get_or_create(&[("route", route), ("terminal", terminal)]),
                );
            }
            // An attempt without observed response headers is the only status that is not an
            // HTTP code; the observed codes appear with the first auxiliary attempt.
            drop(metrics.recall_aux_status.get_or_create(&[
                ("route", route.to_owned()),
                ("status", "no_response".to_owned()),
            ]));
            for direction in ["input", "cache_read"] {
                drop(
                    metrics
                        .recall_aux_cache_tokens
                        .get_or_create(&[("route", route), ("direction", direction)]),
                );
            }
            for usage in ["paired", "missing"] {
                drop(
                    metrics
                        .recall_aux_cache_coverage
                        .get_or_create(&[("route", route), ("usage", usage)]),
                );
            }
            for turn_kind in ["user_turn", "tool_continuation", "assistant_only", "empty"] {
                for terminal in crate::telemetry::TERMINAL_LABELS {
                    for outcome in [
                        "no_send",
                        "definitely_not_sent",
                        "possibly_sent",
                        "upstream_error",
                        "response_received",
                    ] {
                        drop(metrics.calls.get_or_create(&[
                            ("route", route),
                            ("turn_kind", turn_kind),
                            ("terminal", terminal),
                            ("outcome", outcome),
                        ]));
                    }
                }
            }
            for outcome in [
                "possibly_sent",
                "delivered",
                "upstream_error",
                "connect_refused",
                "connect_failed",
                "rejected_locally",
                "lost_after_handoff",
                "timeout_awaiting_response",
                "buffer_limit_exceeded",
            ] {
                drop(
                    metrics
                        .attempts
                        .get_or_create(&[("route", route), ("attempt_outcome", outcome)]),
                );
            }
            for status_class in HTTP_STATUS_CLASSES {
                drop(
                    metrics
                        .upstream_http_responses
                        .get_or_create(&[("route", route), ("status_class", status_class)]),
                );
            }
            drop(
                metrics
                    .upstream_http_rate_limited
                    .get_or_create(&[("route", route)]),
            );
        }
        for direction in TOKEN_DIRECTIONS {
            drop(
                metrics
                    .tokens_missing
                    .get_or_create(&[("direction", direction)]),
            );
            for completeness in ["known", "reconciled"] {
                drop(
                    metrics
                        .tokens
                        .get_or_create(&[("direction", direction), ("completeness", completeness)]),
                );
            }
        }
        for result in ["hit_replay", "prepared", "skipped", "failed", "empty"] {
            drop(metrics.prepare.get_or_create(&[("result", result)]));
        }
        for reason_class in ["local", "core_send", "core_release"] {
            drop(
                metrics
                    .blocked
                    .get_or_create(&[("reason_class", reason_class)]),
            );
        }
        for retryable in ["false", "true"] {
            drop(metrics.withheld.get_or_create(&[("retryable", retryable)]));
        }
        for event in ["retry", "http_response", "pre_send_block"] {
            drop(metrics.upstream_events.get_or_create(&[("event", event)]));
        }
        for boundary in [
            "framework_handoff",
            "first_body_frame",
            "first_model_content",
            "body_completed",
            "body_dropped",
        ] {
            drop(
                metrics
                    .delivery_events
                    .get_or_create(&[("boundary", boundary)]),
            );
        }
        for route in [ClientRoute::Chat, ClientRoute::Responses] {
            for result in ["complete", "incomplete"] {
                drop(
                    metrics
                        .protocol_responses
                        .get_or_create(&[("route", route.metric_label()), ("result", result)]),
                );
            }
        }
        for direction in ["input", "cache_read", "uncached"] {
            drop(
                metrics
                    .delivered_cache_tokens
                    .get_or_create(&[("direction", direction)]),
            );
        }
        for population in ["complete", "paired", "read_known", "hit"] {
            drop(
                metrics
                    .delivered_cache_responses
                    .get_or_create(&[("population", population)]),
            );
            drop(
                metrics
                    .cache_responses
                    .get_or_create(&[("population", population)]),
            );
        }
        for direction in ["input", "cache_read"] {
            drop(
                metrics
                    .cache_reuse_tokens
                    .get_or_create(&[("direction", direction)]),
            );
        }
        metrics
    }

    #[cfg(test)]
    pub(crate) fn render(&self) -> Result<String, fmt::Error> {
        self.render_snapshot(Default::default(), None)
    }

    pub(crate) fn render_snapshot(
        &self,
        stats: pc_gateway_core::CaptureStats,
        epochs: Option<&pc_gateway_core::EpochClient>,
    ) -> Result<String, fmt::Error> {
        // A fresh, content-free snapshot avoids retaining the executor in a
        // registry collector and counts a queued capture only where it ran.
        let mut extra = Registry::with_prefix("powercontext_gateway");
        extra.register_collector(Box::new(CaptureEvents(stats)));
        if let Some(client) = epochs {
            extra.register_collector(Box::new(EpochCleanup(client.cleanup_attempts())));
        }
        let mut text = String::new();
        encode_registry(&mut text, &self.registry)?;
        encode(&mut text, &extra)?;
        Ok(text)
    }
}

#[derive(Debug)]
struct EpochCleanup([(&'static str, u64); 3]);

impl Collector for EpochCleanup {
    fn encode(&self, mut encoder: DescriptorEncoder<'_>) -> Result<(), fmt::Error> {
        let mut attempts = encoder.encode_descriptor(
            "epoch_cleanup_attempts",
            "Epoch ownership cleanup attempts including retries",
            None,
            ConstCounter::<u64>::new(0).metric_type(),
        )?;
        for (outcome, value) in self.0 {
            encode_counter(&mut attempts, &[("outcome", outcome)], value)?;
        }
        Ok(())
    }
}

#[derive(Debug)]
struct CaptureEvents(pc_gateway_core::CaptureStats);

impl Collector for CaptureEvents {
    fn encode(&self, mut encoder: DescriptorEncoder<'_>) -> Result<(), fmt::Error> {
        let mut totals = encoder.encode_descriptor(
            "capture_events",
            "Asynchronous turn capture and extraction prefix events",
            None,
            ConstCounter::<u64>::new(0).metric_type(),
        )?;
        for (event, value) in [
            ("queued", self.0.queued),
            ("started", self.0.started),
            ("retry", self.0.retry),
            ("accepted", self.0.accepted),
            ("skipped", self.0.skipped),
            ("failed", self.0.failed),
            ("prefix_saved", self.0.prefixes),
            ("prefix_found", self.0.prefix_found),
            ("prefix_missing", self.0.prefix_missing),
        ] {
            encode_counter(&mut totals, &[("event", event)], value)?;
        }
        let wait = ConstCounter::new(self.0.queue_wait_ms);
        wait.encode(encoder.encode_descriptor(
            "capture_queue_wait_ms",
            "Cumulative time in milliseconds spent waiting for asynchronous turn capture to start",
            None,
            wait.metric_type(),
        )?)
    }
}

#[derive(Clone, Copy, Debug, Default)]
struct TokenObservation {
    tokens: u64,
    known: u64,
    missing: u64,
}

#[derive(Debug, Default)]
pub(crate) struct AttemptTokens(Mutex<[TokenObservation; TOKEN_DIRECTIONS.len()]>);

impl AttemptTokens {
    pub(crate) fn record(&self, usage: &UsageEvidence) {
        let fields = [
            &usage.input,
            &usage.output,
            &usage.cache_read,
            &usage.cache_write,
        ];
        let mut observations = self.0.lock().unwrap_or_else(|error| error.into_inner());
        for (observation, field) in observations.iter_mut().zip(fields) {
            match (field.tokens, field.completeness) {
                (Some(tokens), UsageCompleteness::Known) => {
                    observation.tokens = observation.tokens.saturating_add(tokens);
                    observation.known = observation.known.saturating_add(1);
                }
                _ => observation.missing = observation.missing.saturating_add(1),
            }
        }
    }
}

#[derive(Debug)]
struct AttemptTokenCollector(Arc<AttemptTokens>);

impl Collector for AttemptTokenCollector {
    fn encode(&self, mut encoder: DescriptorEncoder<'_>) -> Result<(), fmt::Error> {
        // A scrape must read token values and coverage from the same set of attempts.
        let AttemptTokens(observations) = self.0.as_ref();
        let snapshot = *observations
            .lock()
            .unwrap_or_else(|error| error.into_inner());
        let mut totals = encoder.encode_descriptor(
            "attempt_tokens",
            "Provider-reported tokens on completed adapter responses and interrupted attempts with known usage",
            None,
            ConstCounter::<u64>::new(0).metric_type(),
        )?;
        for (direction, observation) in TOKEN_DIRECTIONS.into_iter().zip(snapshot) {
            encode_counter(&mut totals, &[("direction", direction)], observation.tokens)?;
        }
        let mut observations = encoder.encode_descriptor(
            "attempt_token_observations",
            "Known and missing token measurements on completed adapter responses and interrupted attempts with known usage",
            None,
            ConstCounter::<u64>::new(0).metric_type(),
        )?;
        for (direction, observation) in TOKEN_DIRECTIONS.into_iter().zip(snapshot) {
            for (kind, value) in [
                ("known", observation.known),
                ("missing", observation.missing),
            ] {
                encode_counter(
                    &mut observations,
                    &[("direction", direction), ("observation", kind)],
                    value,
                )?;
            }
        }
        Ok(())
    }
}

fn encode_counter<const N: usize>(
    encoder: &mut MetricEncoder<'_>,
    labels: &Labels<N>,
    value: u64,
) -> Result<(), fmt::Error> {
    ConstCounter::new(value).encode(encoder.encode_family(labels)?)
}

#[derive(Debug, Default)]
pub(crate) struct OtlpMetrics {
    pub(crate) queued: Gauge,
    pub(crate) dropped: Counter,
    pub(crate) exported: Counter,
    pub(crate) export_failed: Counter,
}

#[derive(Debug)]
struct OtlpCollector([(&'static str, Option<Arc<OtlpMetrics>>); 2]);

impl Collector for OtlpCollector {
    fn encode(&self, mut encoder: DescriptorEncoder<'_>) -> Result<(), fmt::Error> {
        let mut enabled = encoder.encode_descriptor(
            "otlp_enabled",
            "Gateway OTLP signals with a configured exporter",
            None,
            ConstGauge::<i64>::new(0).metric_type(),
        )?;
        for (signal, stats) in &self.0 {
            ConstGauge::new(i64::from(stats.is_some()))
                .encode(enabled.encode_family(&[("signal", *signal)])?)?;
        }
        let mut queued = encoder.encode_descriptor(
            "otlp_queued_events",
            "Gateway OTLP logs or spans waiting for export",
            None,
            ConstGauge::<i64>::new(0).metric_type(),
        )?;
        for (signal, stats) in &self.0 {
            ConstGauge::new(stats.as_ref().map_or(0, |stats| stats.queued.get()))
                .encode(queued.encode_family(&[("signal", *signal)])?)?;
        }
        let mut dropped = encoder.encode_descriptor(
            "otlp_queue_dropped",
            "Gateway OTLP logs or spans dropped by bounded queue admission",
            None,
            ConstCounter::<u64>::new(0).metric_type(),
        )?;
        for (signal, stats) in &self.0 {
            encode_counter(
                &mut dropped,
                &[("signal", *signal)],
                stats.as_ref().map_or(0, |stats| stats.dropped.get()),
            )?;
        }
        let mut exported = encoder.encode_descriptor(
            "otlp_exported_events",
            "Gateway OTLP logs or spans in export batches by exporter result",
            None,
            ConstCounter::<u64>::new(0).metric_type(),
        )?;
        for (signal, stats) in &self.0 {
            for (result, value) in [
                (
                    "success",
                    stats.as_ref().map_or(0, |stats| stats.exported.get()),
                ),
                (
                    "failed",
                    stats.as_ref().map_or(0, |stats| stats.export_failed.get()),
                ),
            ] {
                encode_counter(
                    &mut exported,
                    &[("signal", *signal), ("result", result)],
                    value,
                )?;
            }
        }
        Ok(())
    }
}

struct EvidenceCounters(Arc<dyn EvidenceSink>);

impl fmt::Debug for EvidenceCounters {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter
            .debug_struct("EvidenceCounters")
            .finish_non_exhaustive()
    }
}

impl Collector for EvidenceCounters {
    fn encode(&self, mut encoder: DescriptorEncoder<'_>) -> Result<(), fmt::Error> {
        let stats = self.0.evidence_stats().unwrap_or_default();
        for (name, help, value) in [
            (
                "evidence_dropped",
                "Evidence records dropped by the stdout sink",
                stats.dropped,
            ),
            (
                "evidence_write_failed",
                "Evidence write failures in the stdout sink",
                stats.write_failed,
            ),
        ] {
            let counter = ConstCounter::new(value);
            counter.encode(encoder.encode_descriptor(
                name,
                help,
                None,
                counter.metric_type(),
            )?)?;
        }
        Ok(())
    }
}

/// Provider totals can be arbitrarily large. Keep the counter monotonic on overflow.
#[derive(Debug, Default)]
pub(crate) struct SaturatingAtomic(AtomicU64);

impl Atomic<u64> for SaturatingAtomic {
    fn inc(&self) -> u64 {
        self.inc_by(1)
    }

    fn inc_by(&self, value: u64) -> u64 {
        self.0
            .fetch_update(Ordering::Relaxed, Ordering::Relaxed, |count| {
                Some(count.saturating_add(value))
            })
            .unwrap_or_else(std::convert::identity)
    }

    fn get(&self) -> u64 {
        self.0.load(Ordering::Relaxed)
    }
}
