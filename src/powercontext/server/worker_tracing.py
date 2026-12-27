# Copyright (c) 2026 OceanBase.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Picklable, failure-isolated tracing around real child-process execution."""

from __future__ import annotations

import asyncio
import atexit
import logging
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from threading import Thread
from typing import Any

from opentelemetry import propagate
from opentelemetry.trace import SpanKind
from typing_extensions import override

from powercontext._logging import error_category, log_safely
from powercontext.builtin.inference.observability import (
    ProviderObservation,
    bind_provider_observer,
    current_provider_observer,
)
from powercontext.builtin.processing_diagnostics import processing_exception_code
from powercontext.builtin.runtime.processing_contracts import (
    ArtifactProcessingBlockedError,
    ArtifactProcessingWorkAssignment,
    ArtifactProcessingWorkerCompletion,
    ReusableWorkerWrapper,
    WorkerEntrypoint,
)
from powercontext.builtin.runtime.worker_observability import WorkerObservability, worker_observability
from powercontext.server.provider_metrics import record_provider_span
from powercontext.server.settings import TracingConfig
from powercontext.server.tracing import ServerTracing, configure_server_tracing


@dataclass(frozen=True)
class WorkerTracing:
    config: TracingConfig
    target: str | None = None
    owner_role: str | None = None

    def wrap(self, entrypoint: WorkerEntrypoint) -> WorkerEntrypoint:
        if not self.config.enabled:
            return entrypoint
        carrier: dict[str, str] = {}
        propagate.inject(carrier)
        # Only execution context crosses this boundary, never arbitrary baggage.
        carrier = {key: value for key, value in carrier.items() if key in {"traceparent", "tracestate"}}
        return _TracedWorker(entrypoint, self.config, carrier, self.target, self.owner_role)


@dataclass
class _TracedWorker(ReusableWorkerWrapper):
    entrypoint: WorkerEntrypoint
    config: TracingConfig
    worker_context: dict[str, str]
    target: str | None = None
    owner_role: str | None = None

    _reusing: bool = field(default=False, init=False)
    _tracing: ServerTracing | None = field(default=None, init=False)

    @override
    @contextmanager
    def reuse_session(self) -> Iterator[None]:
        # Register before the logging initializer. Exit hooks run in reverse
        # order, so log shutdown can run while the trace exporter is draining.
        flush: Thread | None = None

        atexit.register(lambda: _wait_for_trace_shutdown(flush))
        self._reusing = True
        try:
            yield
        finally:
            self._reusing = False
            if self._tracing is not None:
                flush = _start_trace_shutdown(self._tracing)
                self._tracing = None

    def __call__(  # noqa: C901 - bootstrap owns tracing and provider-context cleanup.
        self, assignment: ArtifactProcessingWorkAssignment
    ) -> ArtifactProcessingWorkerCompletion | None:
        tracing = span = token = provider_binding = None
        try:
            tracing = self._tracing
            if tracing is None:
                tracing = configure_server_tracing(
                    self.config, role="worker", target=self.target, owner_role=self.owner_role
                )
                if self._reusing:
                    self._tracing = tracing
            span = tracing.start_span(
                "artifact_processing.worker.execute",
                kind=SpanKind.INTERNAL,
                context=propagate.extract(self.worker_context),
                attributes={
                    "powercontext.operation.name": "process_artifact_scope",
                    "powercontext.operation.unit": "background",
                    "powercontext.artifact_processing.family": assignment.artifact_family,
                    "powercontext.scope.id": assignment.scope_id,
                },
            )
            token = worker_observability.set(WorkerObservability(tracing, tracing.instrumentation))
            observer = current_provider_observer()
            if observer is not None:

                def observe_provider(observation: ProviderObservation) -> None:
                    observer(observation)
                    record_provider_span(observation)

                provider_binding = bind_provider_observer(observe_provider)
                provider_binding.__enter__()
        except Exception:
            # An unavailable exporter/adapter must not prevent the domain invocation.
            log_safely(
                logging.getLogger(__name__),
                logging.WARNING,
                "Worker tracing initialization failed",
                extra={"event": "observability.worker_tracing_failed"},
            )
        outcome = "success"
        error: BaseException | None = None
        try:
            completion = self.entrypoint(assignment)
            if completion is not None:
                outcome = completion.outcome.value
                if outcome == "succeeded":
                    outcome = "success"
        except BaseException as failure:
            error = failure
            outcome = (
                "cancelled"
                if isinstance(failure, asyncio.CancelledError)
                else "blocked"
                if isinstance(failure, ArtifactProcessingBlockedError)
                else "failure"
            )
            raise
        else:
            return completion
        finally:
            if provider_binding is not None:
                provider_binding.__exit__(None, None, None)
            if token is not None:
                worker_observability.reset(token)
            if span is not None:
                _finish_worker_span(span, outcome, error)
            if tracing is not None and not self._reusing:
                _wait_for_trace_shutdown(_start_trace_shutdown(tracing))


def _start_trace_shutdown(tracing: ServerTracing) -> Thread | None:
    # BSP/export shutdown is best-effort and cannot hold a child indefinitely.
    with suppress(Exception):
        flush = Thread(target=tracing.shutdown, daemon=True)
        flush.start()
        return flush
    return None


def _wait_for_trace_shutdown(flush: Thread | None) -> None:
    if flush is not None:
        with suppress(Exception):
            flush.join(timeout=1.0)


def _finish_worker_span(span: Any, outcome: str, error: BaseException | None) -> None:
    """Classify child failures with the supervisor's bounded vocabulary before ending the span."""

    if error is not None:
        category = (
            "blocked"
            if isinstance(error, ArtifactProcessingBlockedError)
            else error_category(processing_exception_code(error), outcome=outcome)
        )
        if category is not None:
            span.set_attributes({"powercontext.error.category": category})
    span.finish(outcome, error=error)
