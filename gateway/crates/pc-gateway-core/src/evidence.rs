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

//! Execution-owned evidence, including destruction of a pending future.
use crate::{ExecutionObservation, ExecutionState, ManagedOutcome, RequestCancellation};
use pc_gateway_evidence::{
    fingerprint, AttemptEvidence, AttemptOutcome, CallEvidence, EvidenceSink, Interruption,
    Sending, Terminal, UsageEvidence, UsageMapping,
};
use pc_gateway_transport::{
    LiveProgress, NotSentReason, RawResponse, SendIndeterminateReason, TransportObservation,
};
use std::time::Instant;

pub(crate) struct CallRecorder<'a> {
    sink: &'a dyn EvidenceSink,
    observation: ExecutionObservation,
    cancellation: RequestCancellation,
    call: CallEvidence,
    attempt: Option<(AttemptEvidence, Instant)>,
    live: Option<LiveProgress>,
    transport: TransportObservation,
}

impl<'a> CallRecorder<'a> {
    pub(crate) fn new(
        sink: &'a dyn EvidenceSink,
        observation: ExecutionObservation,
        cancellation: RequestCancellation,
        target: &str,
        mapping: Option<UsageMapping>,
        internal: bool,
    ) -> Self {
        let call = CallEvidence {
            call_id: observation.call_id().to_owned(),
            route: sink.client_route(),
            session_fingerprint: sink.session_fingerprint().map(str::to_owned),
            request_id_fingerprint: observation.request_id().map(fingerprint),
            target_fingerprint: fingerprint(target),
            usage_mapping: mapping,
            internal,
            ..Default::default()
        };
        Self {
            sink,
            observation,
            cancellation,
            call,
            attempt: None,
            live: None,
            transport: TransportObservation::default(),
        }
    }

    /// The authoritative endpoint is not known until Core admission. Record only the
    /// destination selected for the latest transport attempt, never a client claim.
    pub(crate) fn set_target(&mut self, endpoint: &str) {
        self.call.target_fingerprint = fingerprint(endpoint);
    }

    pub(crate) fn call_id(&self) -> &str {
        &self.call.call_id
    }

    pub(crate) fn gate_rejected(&mut self, rejection: &crate::GateRejection) {
        self.call.core_status = Some(rejection.status);
        self.call.core_error_code = rejection.code.clone();
        self.call.core_reason = rejection.reason.clone();
    }

    pub(crate) fn begin_attempt(&mut self) -> (u32, &mut TransportObservation) {
        self.call.attempts += 1;
        self.call.sending = Sending::PossiblySent;
        self.attempt = Some((
            AttemptEvidence {
                call_id: self.call.call_id.clone(),
                route: self.call.route,
                session_fingerprint: self.call.session_fingerprint.clone(),
                attempt: self.call.attempts,
                started_ms: self.observation.elapsed_ms(),
                ..Default::default()
            },
            Instant::now(),
        ));
        self.transport = TransportObservation::default();
        (self.call.attempts, &mut self.transport)
    }

    pub(crate) fn stream_complete(&self) -> Option<bool> {
        self.transport.stream_complete
    }

    pub(crate) fn stream_ended(&self) -> Option<bool> {
        self.transport.stream_ended
    }

    pub(crate) fn take_stream_projection(&mut self) -> Option<bytes::Bytes> {
        self.transport.stream_projection.take()
    }

    pub(crate) fn take_stream_tools(&mut self) -> Vec<Option<u64>> {
        std::mem::take(&mut self.transport.stream_tools)
    }

    pub(crate) fn stream_terminal(&self) -> Option<bool> {
        self.transport.stream_terminal
    }

    pub(crate) fn received(&mut self, raw: &RawResponse) {
        self.call.sending = Sending::ResponseReceived;
        self.call.upstream_status = Some(raw.status);
        let usage = if let Some(native) = &self.transport.anthropic_usage {
            self.call.usage_mapping = Some(UsageMapping::Anthropic);
            Some(native)
        } else {
            raw.usage.as_ref().or(self.transport.stream_usage.as_ref())
        };
        self.call.usage = self
            .call
            .usage_mapping
            .map(|mapping| UsageEvidence::from_provider(usage, mapping))
            .unwrap_or_default();
        if let Some((attempt, _)) = &mut self.attempt {
            attempt.outcome = if raw.status >= 400 {
                AttemptOutcome::UpstreamError
            } else {
                AttemptOutcome::Delivered
            };
            attempt.upstream_status = Some(raw.status);
            attempt.response_first_byte_ms = raw.response_first_byte_ms;
            attempt.response_complete_ms = raw.response_complete_ms;
            attempt.usage = self.call.usage.clone();
        }
        self.finish_attempt();
    }

    pub(crate) fn not_sent(&mut self, reason: &NotSentReason) {
        self.call.sending = Sending::DefinitelyNotSent;
        if let Some((attempt, _)) = &mut self.attempt {
            attempt.outcome = match reason {
                NotSentReason::TlsUntrusted => AttemptOutcome::TlsUntrusted,
                NotSentReason::TlsExpired => AttemptOutcome::TlsExpired,
                NotSentReason::TlsHostname => AttemptOutcome::TlsHostname,
                NotSentReason::TlsHandshake => AttemptOutcome::TlsHandshake,
                NotSentReason::ProxyFailed => AttemptOutcome::ProxyFailed,
                NotSentReason::ConnectRefused => AttemptOutcome::ConnectRefused,
                NotSentReason::ConnectFailed => AttemptOutcome::ConnectFailed,
                NotSentReason::RejectedLocally => AttemptOutcome::RejectedLocally,
            };
        }
        self.finish_attempt();
    }

    pub(crate) fn incomplete_response(
        &mut self,
        reason: &SendIndeterminateReason,
        status: u16,
        first_byte: Option<u64>,
    ) {
        self.call.upstream_status = Some(status);
        if let Some((attempt, _)) = &mut self.attempt {
            attempt.upstream_status = Some(status);
            attempt.response_first_byte_ms = first_byte;
        }
        self.indeterminate(reason);
    }

    pub(crate) fn indeterminate(&mut self, reason: &SendIndeterminateReason) {
        if let Some((attempt, _)) = &mut self.attempt {
            attempt.outcome = match reason {
                SendIndeterminateReason::LostAfterHandoff => AttemptOutcome::LostAfterHandoff,
                SendIndeterminateReason::TimeoutAwaitingResponse => {
                    AttemptOutcome::TimeoutAwaitingResponse
                }
                SendIndeterminateReason::BufferLimitExceeded => AttemptOutcome::BufferLimitExceeded,
            };
        }
        self.finish_attempt();
    }

    fn finish_attempt(&mut self) {
        if let Some((mut attempt, start)) = self.attempt.take() {
            if let Some(complete) = self.transport.stream_complete {
                self.sink.record_protocol_completion(complete);
            }
            if let (Some(usage), Some(mapping)) =
                (&self.transport.stream_usage, self.call.usage_mapping)
            {
                self.call.usage = UsageEvidence::from_provider(Some(usage), mapping);
                attempt.usage = self.call.usage.clone();
            }
            attempt.transport = self.transport.transport();
            attempt.request_body_bytes = self.transport.request_body_bytes;
            attempt.http_status = self.transport.http_status;
            attempt.response_first_byte_ms = self
                .transport
                .response_first_byte_ms
                .or(attempt.response_first_byte_ms);
            attempt.response_complete_ms = self
                .transport
                .response_complete_ms
                .or(attempt.response_complete_ms);
            attempt.duration_ms = start.elapsed().as_millis() as u64;
            self.sink.record_attempt_evidence(&attempt);
        }
    }

    pub(crate) fn release_decision(&mut self) {
        self.call.release_decision_ms = Some(self.observation.elapsed_ms());
    }
    pub(crate) fn turn_kind(&mut self, kind: pc_gateway_types::TurnKind) {
        self.call.turn_kind = Some(kind);
    }
    pub(crate) fn sink(&self) -> &'a dyn EvidenceSink {
        self.sink
    }
    pub(crate) fn prepare_skipped(&mut self) {
        self.call.prepare_skipped = true;
    }
    /// 准备失败不进入导出证据；沿用本地诊断通道。
    pub(crate) fn prepare_failed(&mut self) {
        self.sink.record_not_sent(0, "prepare_failed");
    }
    /// 这次调用的响应出口；销毁时据此记录是否提前交付过内容，执行中途被丢弃时也一样。
    pub(crate) fn live(&mut self, progress: LiveProgress) {
        self.live = Some(progress);
    }
    pub(crate) fn authorized(&mut self) {
        self.call.release_authorized_ms = Some(self.observation.elapsed_ms());
    }

    pub(crate) fn finish(&mut self, outcome: &ManagedOutcome) {
        self.call.terminal = outcome.terminal();
    }
}

impl Drop for CallRecorder<'_> {
    fn drop(&mut self) {
        self.finish_attempt();
        if self.call.terminal == Terminal::Abandoned {
            // Execution drops before its recorder and owns the actual stop cause.
            // Keep exported facts identical to the retained lifecycle snapshot.
            let snapshot = self.observation.snapshot();
            if let ExecutionState::Finished(terminal) = snapshot.execution {
                self.call.terminal = terminal;
            }
            self.call.sending = snapshot.model_send;
            self.call.interruption = Some(if self.cancellation.is_cancelled() {
                Interruption::CancellationRequested
            } else if self
                .observation
                .absolute_deadline()
                .is_some_and(|deadline| tokio::time::Instant::now() >= deadline)
            {
                Interruption::DeadlineElapsed
            } else {
                Interruption::FutureDropped
            });
        }
        self.call.early_release = self.live.as_ref().is_some_and(LiveProgress::forwarded);
        self.call.duration_ms = self.observation.elapsed_ms();
        self.sink.record_call(&self.call);
    }
}
