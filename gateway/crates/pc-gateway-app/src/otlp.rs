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

use crate::metrics::OtlpMetrics;
use axum::http::{HeaderMap, Request, Response};
use bytes::Bytes;
use opentelemetry::{
    logs::{LogRecord as _, Logger as _, LoggerProvider as _},
    propagation::{Extractor, TextMapPropagator},
    trace::{Span as _, TraceContextExt, TraceId, Tracer as _, TracerProvider as _},
    Context, InstrumentationScope, KeyValue,
};
use opentelemetry_http::{HttpClient, HttpError};
use opentelemetry_otlp::{Protocol, WithExportConfig, WithHttpConfig};
use opentelemetry_sdk::{
    error::OTelSdkResult,
    logs::{
        BatchConfigBuilder as LogBatchConfig, BatchLogProcessor, LogBatch,
        LogExporter as SdkLogExporter, LogProcessor, SdkLogRecord, SdkLogger, SdkLoggerProvider,
    },
    propagation::TraceContextPropagator,
    trace::{
        BatchConfigBuilder, BatchSpanProcessor, Sampler, SdkTracer, SdkTracerProvider, SpanData,
        SpanExporter, SpanProcessor,
    },
    Resource,
};
use pc_gateway_evidence::{encode_evidence, EvidenceEvent, EvidenceStats};
use std::{
    collections::HashMap,
    sync::{atomic::Ordering, Arc, RwLock},
    time::{Duration, Instant, SystemTime},
};
use tracing::{dispatcher, Dispatch, Span};
use tracing_opentelemetry::OpenTelemetrySpanExt;
use tracing_subscriber::prelude::*;

const EXPORT_TIMEOUT: Duration = Duration::from_secs(2);
pub(crate) const SHUTDOWN_TIMEOUT: Duration = Duration::from_secs(3);
const MAX_QUEUED_EVENTS: u16 = 128;
const CALL_SPAN: &str = "gateway.model_call";
const SERVICE_NAME: &str = "powercontext-gateway";

#[derive(Clone)]
pub(crate) struct Exporter {
    provider: SdkTracerProvider,
    tracer: SdkTracer,
    dispatch: Dispatch,
    queue: Arc<OtlpQueue>,
}

impl Exporter {
    pub(crate) async fn from_env() -> Option<Self> {
        if std::env::var("PC_GATEWAY_OTLP").as_deref() != Ok("on") {
            return None;
        }
        let endpoint = std::env::var("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT")
            .or_else(|_| {
                std::env::var("OTEL_EXPORTER_OTLP_ENDPOINT")
                    .map(|base| format!("{}/v1/traces", base.trim_end_matches('/')))
            })
            .ok()?;
        Self::new(&endpoint, HashMap::new()).await
    }

    pub(crate) async fn new(endpoint: &str, headers: HashMap<String, String>) -> Option<Self> {
        let endpoint = reqwest::Url::parse(endpoint).ok()?;
        if !matches!(endpoint.scheme(), "http" | "https") {
            return None;
        }

        tokio::task::spawn_blocking(move || {
            let exporter = opentelemetry_otlp::SpanExporter::builder()
                .with_http()
                .with_protocol(Protocol::HttpJson)
                .with_endpoint(endpoint.as_str())
                .with_timeout(EXPORT_TIMEOUT)
                .with_http_client(private_http_client()?)
                .with_headers(headers)
                .build()
                .ok()?;
            let queue = Arc::new(OtlpQueue::default());
            let batch = BatchSpanProcessor::builder(TrackedExporter(exporter, queue.clone()))
                .with_batch_config(
                    BatchConfigBuilder::default()
                        .with_max_queue_size(MAX_QUEUED_EVENTS.into())
                        .with_max_export_batch_size(MAX_QUEUED_EVENTS.into())
                        .with_scheduled_delay(Duration::from_millis(200))
                        .build(),
                )
                .build();
            let provider = SdkTracerProvider::builder()
                .with_sampler(Sampler::ParentBased(Box::new(Sampler::AlwaysOn)))
                .with_resource(gateway_resource())
                .with_span_processor(CompletedCalls {
                    batch,
                    queue: queue.clone(),
                })
                .build();
            let tracer = provider.tracer("pc-gateway");
            // Scope the OTLP layer to the allowlisted call span. Gateway and dependency
            // log events continue to use the process subscriber and never enter OTLP.
            let dispatch = Dispatch::new(
                tracing_subscriber::registry().with(
                    tracing_opentelemetry::layer()
                        .with_tracer(tracer.clone())
                        .with_location(false)
                        .with_level(false)
                        .with_target(false)
                        .with_threads(false)
                        .with_tracked_inactivity(false)
                        .with_context_activation(false),
                ),
            );
            Some(Self {
                provider,
                tracer,
                dispatch,
                queue,
            })
        })
        .await
        .ok()?
    }

    pub(crate) fn start(
        &self,
        headers: &HeaderMap,
        route: &'static str,
        call_id: &str,
    ) -> Option<Trace> {
        let parent = TraceContextPropagator::new()
            .extract_with_context(&Context::new(), &TraceParent(headers));
        let span = dispatcher::with_default(&self.dispatch, || {
            tracing::info_span!(
                parent: None,
                CALL_SPAN,
                otel.kind = "server",
                call_id,
                route,
                turn_kind = tracing::field::Empty,
                terminal = tracing::field::Empty,
                attempt_count = tracing::field::Empty,
                duration_ms = tracing::field::Empty,
                recall_path = tracing::field::Empty,
                recall_rewrite = tracing::field::Empty,
                prepare_prepared = tracing::field::Empty,
                prepare_empty = tracing::field::Empty,
                prepare_failed = tracing::field::Empty,
                rewritten_prepare_empty = tracing::field::Empty,
                rewritten_prepare_failed = tracing::field::Empty,
                context_handoff = tracing::field::Empty,
                model_send_outcome = tracing::field::Empty,
                before_send_result = tracing::field::Empty,
                phases_truncated = tracing::field::Empty,
                session_fingerprint = tracing::field::Empty
            )
        });
        span.set_parent(parent).ok()?;
        let context = span.context();
        let started = Instant::now();
        let wall_start = SystemTime::now();
        context.span().span_context().is_sampled().then_some(Trace {
            span,
            context,
            started,
            wall_start,
        })
    }

    pub(crate) fn metrics(&self) -> Arc<OtlpMetrics> {
        self.queue.metrics.clone()
    }

    #[cfg(test)]
    pub(crate) async fn shutdown(&self) {
        self.shutdown_with_timeout(SHUTDOWN_TIMEOUT).await;
    }

    pub(crate) async fn shutdown_with_timeout(&self, timeout: Duration) {
        self.queue.close();
        let provider = self.provider.clone();
        // SDK shutdown flushes the queue. Wait off the async worker and within the
        // process watchdog's remaining budget after model connections have drained.
        let _ = tokio::task::spawn_blocking(move || provider.shutdown_with_timeout(timeout)).await;
    }

    pub(crate) fn finish(
        &self,
        trace: Trace,
        phases: &[Phase],
        terminal: &'static str,
        attempts: u32,
        duration_ms: u64,
        turn_kind: &'static str,
    ) {
        let timestamp =
            |instant: Instant| trace.wall_start + instant.saturating_duration_since(trace.started);
        trace.span.record("terminal", terminal);
        trace.span.record("attempt_count", attempts.to_string());
        trace.span.record("duration_ms", duration_ms.to_string());
        trace.span.record("turn_kind", turn_kind);
        drop(trace.span);

        for phase in phases {
            let mut span = self
                .tracer
                .span_builder(phase.name)
                .with_start_time(timestamp(phase.start))
                .with_end_time(timestamp(phase.end))
                .with_attributes(
                    phase
                        .result
                        .map(|result| KeyValue::new("result", result))
                        .into_iter()
                        .chain(
                            phase
                                .attempt
                                .map(|attempt| KeyValue::new("attempt", i64::from(attempt))),
                        ),
                )
                .start_with_context(&self.tracer, &trace.context);
            span.end_with_timestamp(timestamp(phase.end));
        }
    }
}

fn gateway_resource() -> Resource {
    Resource::builder_empty()
        .with_service_name(SERVICE_NAME)
        .build()
}

#[derive(Clone)]
pub(crate) struct LogExporter {
    provider: SdkLoggerProvider,
    logger: SdkLogger,
    queue: Arc<OtlpQueue>,
}

impl LogExporter {
    pub(crate) async fn from_env() -> Option<Self> {
        if std::env::var("PC_GATEWAY_OTLP_LOGS").as_deref() != Ok("on") {
            return None;
        }
        let endpoint = std::env::var("OTEL_EXPORTER_OTLP_LOGS_ENDPOINT")
            .or_else(|_| {
                std::env::var("OTEL_EXPORTER_OTLP_ENDPOINT")
                    .map(|base| format!("{}/v1/logs", base.trim_end_matches('/')))
            })
            .ok()?;
        Self::new(&endpoint, HashMap::new()).await
    }

    pub(crate) async fn new(endpoint: &str, headers: HashMap<String, String>) -> Option<Self> {
        let endpoint = reqwest::Url::parse(endpoint).ok()?;
        if !matches!(endpoint.scheme(), "http" | "https") {
            return None;
        }
        tokio::task::spawn_blocking(move || {
            let exporter = opentelemetry_otlp::LogExporter::builder()
                .with_http()
                .with_protocol(Protocol::HttpJson)
                .with_endpoint(endpoint.as_str())
                .with_timeout(EXPORT_TIMEOUT)
                .with_http_client(private_http_client()?)
                .with_headers(headers)
                .build()
                .ok()?;
            let queue = Arc::new(OtlpQueue::default());
            let batch = BatchLogProcessor::builder(TrackedExporter(exporter, queue.clone()))
                .with_batch_config(
                    LogBatchConfig::default()
                        .with_max_queue_size(MAX_QUEUED_EVENTS.into())
                        .with_max_export_batch_size(MAX_QUEUED_EVENTS.into())
                        .with_scheduled_delay(Duration::from_millis(200))
                        .build(),
                )
                .build();
            let provider = SdkLoggerProvider::builder()
                .with_resource(gateway_resource())
                .with_log_processor(EvidenceLogs {
                    batch,
                    queue: queue.clone(),
                })
                .build();
            let logger = provider.logger("pc-gateway-evidence");
            Some(Self {
                provider,
                logger,
                queue,
            })
        })
        .await
        .ok()?
    }

    pub(crate) fn record(&self, event: EvidenceEvent, loss: EvidenceStats, trace: Option<&Trace>) {
        let trace_id = trace.map(|trace| trace.id().to_string());
        if let Some(body) = encode_evidence(&event, loss, trace_id.as_deref()) {
            let mut record = self.logger.create_log_record();
            record.set_timestamp(SystemTime::now());
            record.set_body(body.into());
            self.logger.emit(record);
        }
    }

    pub(crate) fn metrics(&self) -> Arc<OtlpMetrics> {
        self.queue.metrics.clone()
    }

    #[cfg(test)]
    pub(crate) async fn shutdown(&self) {
        self.shutdown_with_timeout(SHUTDOWN_TIMEOUT).await;
    }

    pub(crate) async fn shutdown_with_timeout(&self, timeout: Duration) {
        self.queue.close();
        let provider = self.provider.clone();
        let _ = tokio::task::spawn_blocking(move || provider.shutdown_with_timeout(timeout)).await;
    }
}

/// The OpenTelemetry SDK's batch processors do not return their admission
/// result. Keep admission within the SDK queue capacity and measure it here.
/// Release capacity when a batch leaves the queue and starts exporting.
#[derive(Debug, Default)]
struct OtlpQueue {
    metrics: Arc<OtlpMetrics>,
    closed: RwLock<bool>,
}

impl OtlpQueue {
    fn submit(&self, send: impl FnOnce()) {
        // Synchronize with close so all accepted records reach the SDK before
        // it starts its shutdown flush. No exporter I/O holds this lock.
        let closed = self
            .closed
            .read()
            .unwrap_or_else(|error| error.into_inner());
        if *closed
            || self
                .metrics
                .queued
                .inner()
                .fetch_update(Ordering::Relaxed, Ordering::Relaxed, |queued| {
                    (queued < i64::from(MAX_QUEUED_EVENTS)).then_some(queued + 1)
                })
                .is_err()
        {
            self.metrics.dropped.inc();
        } else {
            send();
        }
    }

    fn close(&self) {
        *self
            .closed
            .write()
            .unwrap_or_else(|error| error.into_inner()) = true;
    }

    fn complete_export(&self, count: usize, result: &OTelSdkResult) {
        if result.is_ok() {
            self.metrics.exported.inc_by(count as u64);
        } else {
            self.metrics.export_failed.inc_by(count as u64);
        }
    }
}

#[derive(Debug)]
struct TrackedExporter<E>(E, Arc<OtlpQueue>);

impl<E: SdkLogExporter> SdkLogExporter for TrackedExporter<E> {
    async fn export(&self, batch: LogBatch<'_>) -> OTelSdkResult {
        let count = batch.iter().count();
        self.1.metrics.queued.dec_by(count as i64);
        let result = self.0.export(batch).await;
        self.1.complete_export(count, &result);
        result
    }

    fn shutdown_with_timeout(&self, timeout: Duration) -> OTelSdkResult {
        self.0.shutdown_with_timeout(timeout)
    }

    fn set_resource(&mut self, resource: &Resource) {
        self.0.set_resource(resource);
    }
}

impl<E: SpanExporter> SpanExporter for TrackedExporter<E> {
    async fn export(&self, batch: Vec<SpanData>) -> OTelSdkResult {
        let count = batch.len();
        self.1.metrics.queued.dec_by(count as i64);
        let result = self.0.export(batch).await;
        self.1.complete_export(count, &result);
        result
    }

    fn shutdown_with_timeout(&mut self, timeout: Duration) -> OTelSdkResult {
        self.0.shutdown_with_timeout(timeout)
    }

    fn set_resource(&mut self, resource: &Resource) {
        self.0.set_resource(resource);
    }
}

#[derive(Debug)]
struct EvidenceLogs {
    batch: BatchLogProcessor,
    queue: Arc<OtlpQueue>,
}

impl LogProcessor for EvidenceLogs {
    fn emit(&self, record: &mut SdkLogRecord, instrumentation: &InstrumentationScope) {
        self.queue
            .submit(|| self.batch.emit(record, instrumentation));
    }

    fn force_flush(&self) -> OTelSdkResult {
        self.batch.force_flush()
    }

    fn shutdown_with_timeout(&self, timeout: Duration) -> OTelSdkResult {
        self.batch.shutdown_with_timeout(timeout)
    }

    fn set_resource(&mut self, resource: &Resource) {
        self.batch.set_resource(resource);
    }
}

fn private_http_client() -> Option<PrivateHttpClient> {
    reqwest::blocking::Client::builder()
        .timeout(EXPORT_TIMEOUT)
        .redirect(reqwest::redirect::Policy::none())
        .build()
        .ok()
        .map(PrivateHttpClient)
}

#[derive(Debug)]
struct PrivateHttpClient(reqwest::blocking::Client);

impl PrivateHttpClient {
    fn send(&self, mut request: Request<Bytes>) -> Result<Response<Bytes>, HttpError> {
        // The SDK resolves configured OTLP headers. Keep their values out of any
        // HTTP client diagnostics while preserving them on the wire.
        for value in request.headers_mut().values_mut() {
            value.set_sensitive(true);
        }
        let request = request
            .try_into()
            .map_err(|_| std::io::Error::other("invalid OTLP HTTP request"))?;
        let status = self
            .0
            .execute(request)
            .map_err(|_| std::io::Error::other("OTLP HTTP request failed"))?
            .status();
        if !status.is_success() {
            return Err(
                std::io::Error::other(format!("OTLP endpoint returned HTTP {status}")).into(),
            );
        }
        // The SDK uses the status alone. Do not buffer or expose the receiver's response.
        Ok(Response::builder().status(status).body(Bytes::new())?)
    }
}

#[async_trait::async_trait]
impl HttpClient for PrivateHttpClient {
    async fn send_bytes(&self, request: Request<Bytes>) -> Result<Response<Bytes>, HttpError> {
        self.send(request)
    }
}

// Only the W3C trace identity crosses this boundary. Caller-supplied vendor
// tracestate and baggage can contain opaque values and are not forwarded.
struct TraceParent<'a>(&'a HeaderMap);

impl Extractor for TraceParent<'_> {
    fn get(&self, key: &str) -> Option<&str> {
        if key != "traceparent" {
            return None;
        }
        self.0.get(key)?.to_str().ok()
    }

    fn keys(&self) -> Vec<&str> {
        vec!["traceparent"]
    }
}

/// Ingress can stop before the executor records a terminal call. Such requests
/// have no model-call evidence and have never been included in exported traces.
#[derive(Debug)]
struct CompletedCalls {
    batch: BatchSpanProcessor,
    queue: Arc<OtlpQueue>,
}

impl SpanProcessor for CompletedCalls {
    fn on_start(&self, span: &mut opentelemetry_sdk::trace::Span, context: &Context) {
        self.batch.on_start(span, context);
    }

    fn on_end(&self, span: SpanData) {
        if span.name != CALL_SPAN
            || span
                .attributes
                .iter()
                .any(|entry| entry.key.as_str() == "terminal")
        {
            self.queue.submit(|| self.batch.on_end(span));
        }
    }

    fn force_flush(&self) -> OTelSdkResult {
        self.batch.force_flush()
    }

    fn shutdown_with_timeout(&self, timeout: Duration) -> OTelSdkResult {
        self.batch.shutdown_with_timeout(timeout)
    }

    fn set_resource(&mut self, resource: &Resource) {
        self.batch.set_resource(resource);
    }
}

#[derive(Clone, Copy)]
pub(crate) struct Phase {
    pub(crate) name: &'static str,
    pub(crate) start: Instant,
    pub(crate) end: Instant,
    pub(crate) result: Option<&'static str>,
    pub(crate) attempt: Option<u32>,
}

pub(crate) struct Trace {
    span: Span,
    context: Context,
    started: Instant,
    wall_start: SystemTime,
}

impl Trace {
    pub(crate) fn record(&self, field: &str, value: &str) {
        self.span.record(field, value);
    }

    pub(crate) fn record_session(&self, fingerprint: &str) {
        self.span.record("session_fingerprint", fingerprint);
    }

    pub(crate) fn id(&self) -> TraceId {
        self.context.span().span_context().trace_id()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn otlp_logs_report_queue_overflow_and_receiver_acceptance() {
        use pc_gateway_evidence::{new_call_id, CallEvidence};

        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let entered = Arc::new(tokio::sync::Notify::new());
        let release = Arc::new(tokio::sync::Semaphore::new(0));
        let router = axum::Router::new().route(
            "/v1/logs",
            axum::routing::post({
                let entered = entered.clone();
                let release = release.clone();
                move |_: Bytes| {
                    let entered = entered.clone();
                    let release = release.clone();
                    async move {
                        entered.notify_one();
                        release.acquire().await.unwrap().forget();
                        axum::http::StatusCode::OK
                    }
                }
            }),
        );
        let receiver = tokio::spawn(async move { axum::serve(listener, router).await.unwrap() });
        let exporter = LogExporter::new(&format!("http://{addr}/v1/logs"), HashMap::new())
            .await
            .unwrap();
        let stats = exporter.metrics();
        let record = || {
            exporter.record(
                EvidenceEvent::Call(CallEvidence {
                    call_id: new_call_id(),
                    ..Default::default()
                }),
                EvidenceStats::default(),
                None,
            );
        };
        record();
        tokio::time::timeout(Duration::from_secs(3), entered.notified())
            .await
            .unwrap();
        assert_eq!(stats.queued.get(), 0);
        for _ in 0..=MAX_QUEUED_EVENTS {
            record();
        }
        assert_eq!(stats.queued.get(), i64::from(MAX_QUEUED_EVENTS));
        assert_eq!(stats.dropped.get(), 1);
        release.add_permits(2);
        exporter.shutdown().await;
        assert_eq!(stats.queued.get(), 0);
        assert_eq!(stats.exported.get(), u64::from(MAX_QUEUED_EVENTS) + 1);
        assert_eq!(stats.export_failed.get(), 0);
        receiver.abort();
    }

    #[tokio::test]
    async fn otlp_http_rejects_redirects_without_exposing_the_endpoint_or_body() {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let receiver = tokio::spawn(async move {
            let router = axum::Router::new().route(
                "/private-endpoint",
                axum::routing::post(|| async {
                    (
                        axum::http::StatusCode::FOUND,
                        [("location", "/private-location")],
                        "private-backend-response",
                    )
                }),
            );
            axum::serve(listener, router).await.unwrap();
        });
        let error = tokio::task::spawn_blocking(move || {
            let client = private_http_client().unwrap();
            let request = Request::post(format!("http://{addr}/private-endpoint"))
                .body(Bytes::new())
                .unwrap();
            client.send(request).unwrap_err()
        })
        .await
        .unwrap();
        assert!(error.to_string().contains("302"));
        assert!(!format!("{error:?}").contains("private-"));
        receiver.abort();
    }
}
