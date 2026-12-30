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

"""Structured output from real spawned workers, including Server-owned composition."""

from __future__ import annotations

import asyncio
import atexit
import faulthandler
import io
import json
import logging
import multiprocessing
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Never

import pytest
from fastapi.testclient import TestClient
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode
from prometheus_client import CollectorRegistry
from pymysql.err import OperationalError as MySQLError
from sqlalchemy import create_engine, event
from sqlalchemy.exc import OperationalError

from powercontext.builtin import processing_diagnostics
from powercontext.builtin.authz.errors import AccessDeniedError
from powercontext.builtin.code.telemetry import stage
from powercontext.builtin.dependency_outcomes import AdmissionDenial, DependencyFailureKind
from powercontext.builtin.inference import (
    InferenceConfigurationError,
    InferenceTimeoutError,
    InferenceUnavailableError,
    InvalidInferenceOutputError,
)
from powercontext.builtin.inference.recovery import DependencyInterrupted
from powercontext.builtin.persistence.bootstrap import DatabaseAccessError
from powercontext.builtin.persistence.migrations.deployment import server_bundle
from powercontext.builtin.persistence.migrations.models import MigrationError
from powercontext.builtin.persistence.processing_intents import ArtifactProcessingIntentRepository
from powercontext.builtin.persistence.sqlite import SQLiteConfig, SQLiteProfile
from powercontext.builtin.persistence.tables import SHARED_TABLES
from powercontext.builtin.processing_diagnostics import (
    ProcessingDiagnostics,
    ProcessingFailureReason,
    ProcessingStage,
    attach_diagnostics,
)
from powercontext.builtin.runtime.artifact_processing import (
    ArtifactProcessingBinding,
    ArtifactProcessingSupervisor,
    SpawnArtifactProcessingWorkerLauncher,
)
from powercontext.builtin.runtime.config import InferenceConfig, RuntimeConfig
from powercontext.builtin.runtime.processing_contracts import (
    ArtifactProcessingBlock,
    ArtifactProcessingBlockedError,
    ArtifactProcessingWorkAssignment,
    ArtifactProcessingWorkerCompletion,
    ArtifactProcessingWorkerFailure,
    WorkerInitializerPreparation,
)
from powercontext.server.context import bind_request_id, current_request_id, reset_request_id
from powercontext.server.factory import create_server_app
from powercontext.server.logging import JsonFormatter, OperationalContextFilter, WorkerLogging, worker_logging
from powercontext.server.operational_metrics import OperationalMetricsCollector
from powercontext.server.settings import McpConfig, ServerLoggingConfig, ServerSettings
from powercontext.server.telemetry import service_resource
from powercontext.server.tracing import ServerTracing

_PRIVATE = "private worker source/query/credential sentinel"
_MULTILINE_MESSAGE = "child record\ncontinued café"
# Completion observations include cold spawn imports and natural process exit.
_WORKER_LIFECYCLE_TIMEOUT_SECONDS = 60.0


def _file_logging_probe(initializer: WorkerLogging) -> None:
    initializer()
    logging.getLogger("powercontext.worker.probe").info(_MULTILINE_MESSAGE, extra={"source_body": lambda: None})


def _waiting_logging_worker(assignment: ArtifactProcessingWorkAssignment) -> ArtifactProcessingWorkerCompletion:
    logging.getLogger("powercontext.worker.probe").info("Ready for termination", extra={"event": "probe.ready"})
    time.sleep(60)
    return ArtifactProcessingWorkerCompletion()


def _record_log_probe_phase(path: Path, phase: str) -> None:
    with path.open("a", encoding="utf-8") as output:
        output.write(json.dumps({"phase": phase, "time_ns": time.time_ns(), "pid": os.getpid()}) + "\n")


def _arm_log_probe_stacks(path: Path) -> None:
    output = path.open("w", encoding="utf-8")
    # Retain the file through result transfer and process exit, after the probe returns.
    atexit.register(output.close)
    atexit.register(faulthandler.cancel_dump_traceback_later)
    faulthandler.dump_traceback_later(25, file=output)


def _noisy_logging_worker(assignment: ArtifactProcessingWorkAssignment) -> ArtifactProcessingWorkerCompletion:
    root = Path(assignment.scope_id)
    phases = root / "worker-phases.jsonl"
    _record_log_probe_phase(phases, "ready")
    (root / "worker-ready").touch()
    startup_deadline = time.monotonic() + 60
    while not (root / "worker-start").exists() and time.monotonic() < startup_deadline:
        time.sleep(0.01)
    assert (root / "worker-start").exists(), "Parent did not release the log burst"
    _arm_log_probe_stacks(root / "logs" / "noisy-worker.log")
    _record_log_probe_phase(phases, "burst_started")
    for index in range(2000):
        logging.getLogger("powercontext.worker.probe").info(
            "Worker observation %s %s", index, "x" * 2000, extra={"source_body": _PRIVATE}
        )
    _record_log_probe_phase(phases, "burst_finished")
    return ArtifactProcessingWorkerCompletion()


def _closing_logging_probe(initializer: WorkerLogging, *, truncate: bool) -> None:
    initializer()
    logging.getLogger("powercontext.worker.probe").info("Delivered observation")
    if truncate:
        assert initializer.channel is not None
        # Leave one incomplete envelope before the process closes its socket.
        initializer.channel.sendall(b'"' + _PRIVATE.encode("utf-8"))


@pytest.mark.parametrize("truncate", [False, True])
def test_worker_stream_close_preserves_output_and_counts_discards(tmp_path, capfd, truncate) -> None:
    registry = CollectorRegistry()
    registry.register(OperationalMetricsCollector(role="background"))
    metric = "powercontext_server_telemetry_log_records_dropped_total"
    before = registry.get_sample_value(metric)
    assert before is not None
    config = ServerLoggingConfig(file=True, directory=tmp_path, format="json")
    with worker_logging(config, role="background") as initializer:
        assert isinstance(initializer, WorkerInitializerPreparation)
        with initializer.prepare() as child_initializer:
            assert isinstance(child_initializer, WorkerLogging)
            process = multiprocessing.get_context("spawn").Process(
                target=_closing_logging_probe, args=(child_initializer,), kwargs={"truncate": truncate}
            )
            process.start()
        try:
            process.join(timeout=_WORKER_LIFECYCLE_TIMEOUT_SECONDS)
            assert process.exitcode == 0
        finally:
            if process.is_alive():
                process.kill()
                process.join(timeout=5)
            process.close()
    assert registry.get_sample_value(metric) == before + int(truncate)
    output = capfd.readouterr()
    assert ("observability.log_failed" in output.err) == truncate
    records = (tmp_path / "background.log").read_text(encoding="utf-8")
    assert [record["message"] for record in _json_records(records)] == ["Delivered observation"]
    assert output.out == ""
    assert _PRIVATE not in records + output.err


def test_worker_termination_before_log_burst_does_not_wait_for_start_gate(tmp_path) -> None:
    ready = tmp_path / "worker-ready"
    start = tmp_path / "worker-start"
    config = ServerLoggingConfig(file=True, directory=tmp_path / "logs", format="json")

    async def run(initializer) -> None:
        assignment = ArtifactProcessingWorkAssignment(
            binding_name="memory-source-window",
            scope_id=str(tmp_path),
            artifact_family="memory",
            claimed_request_generation=1,
            worker_id="cancel-before-log-burst",
        )
        handle = await SpawnArtifactProcessingWorkerLauncher(_noisy_logging_worker, initializer=initializer).start(
            assignment
        )
        waiter = asyncio.create_task(handle.wait())
        try:
            async with asyncio.timeout(60):
                while not ready.exists() and not waiter.done():  # noqa: ASYNC110 - Readiness crosses process boundaries.
                    await asyncio.sleep(0.01)
            assert ready.exists(), "Worker must announce readiness before starting its log burst"
            assert not waiter.done(), "Worker must wait for the explicit start gate"
        finally:
            waiter.cancel()
            try:
                await waiter
            except asyncio.CancelledError:
                pass
            finally:
                await handle.terminate()

    with worker_logging(config, role="background") as initializer:
        asyncio.run(run(initializer))
    assert not start.exists()
    output = (tmp_path / "logs" / "background.log").read_text(encoding="utf-8")
    assert "Worker observation" not in output


def test_worker_completion_does_not_wait_for_slow_log_consumer(tmp_path) -> None:
    script = """
import asyncio
import logging
import sys
import time
from pathlib import Path
from tests.e2e.test_worker_logging import _arm_log_probe_stacks, _noisy_logging_worker, _record_log_probe_phase
from powercontext.builtin.runtime.artifact_processing import SpawnArtifactProcessingWorkerLauncher
from powercontext.builtin.runtime.processing_contracts import (
    ArtifactProcessingWorkAssignment, ArtifactProcessingWorkerCompletion,
)
from powercontext.server.logging import configure_server_logging, shutdown_server_logging, worker_logging
from powercontext.server.settings import ServerLoggingConfig

blocked = Path(sys.argv[3])
root = blocked.parent
phases = root / "controller-phases.jsonl"
start = root / "worker-start"
release = root / "consumer-release"
_record_log_probe_phase(phases, "imports_finished")
original_emit = logging.FileHandler.emit
def slow_emit(handler, record):
    if not blocked.exists():
        blocked.write_text("blocked", encoding="utf-8")
        while not release.exists():
            time.sleep(0.01)
    original_emit(handler, record)
logging.FileHandler.emit = slow_emit

config = ServerLoggingConfig(file=True, directory=Path(sys.argv[1]), format="json")
configure_server_logging(config, role="all")
logging.getLogger("powercontext.worker.probe").info("Preparing blocked log consumer")
startup_deadline = time.monotonic() + 60
while not blocked.exists() and time.monotonic() < startup_deadline:
    time.sleep(0.01)
assert blocked.exists(), "Log consumer did not become blocked"
_record_log_probe_phase(phases, "sink_blocked")
async def run(initializer):
    assignment = ArtifactProcessingWorkAssignment(
        binding_name="memory-source-window", scope_id=str(root), artifact_family="memory",
        claimed_request_generation=1, worker_id="noisy-attempt",
    )
    handle = await SpawnArtifactProcessingWorkerLauncher(_noisy_logging_worker, initializer=initializer).start(assignment)
    waiter = asyncio.create_task(handle.wait())
    try:
        _record_log_probe_phase(phases, "worker_started")
        async with asyncio.timeout_at(startup_deadline):
            while not (root / "worker-ready").exists() and not waiter.done():
                await asyncio.sleep(0.01)
        assert (root / "worker-ready").exists(), "Worker exited before announcing readiness"
        assert not waiter.done(), "Worker completed before its log burst was released"
        _record_log_probe_phase(phases, "worker_ready")
        Path(sys.argv[4]).write_text("ready", encoding="utf-8")
        _arm_log_probe_stacks(root / "logs" / "noisy-controller.log")
        start.touch()
        _record_log_probe_phase(phases, "burst_released")
        assert await asyncio.wait_for(waiter, timeout=30) == ArtifactProcessingWorkerCompletion()
        _record_log_probe_phase(phases, "completion_received")
    finally:
        start.touch()
        waiter.cancel()
        try:
            await waiter
        except asyncio.CancelledError:
            pass
        finally:
            await handle.terminate()
            _record_log_probe_phase(phases, "worker_cleaned_up")
with worker_logging(config, role="all") as initializer:
    asyncio.run(run(initializer))
Path(sys.argv[2]).write_text("completed", encoding="utf-8")
shutdown_server_logging()
"""
    completed = tmp_path / "completed"
    blocked = tmp_path / "blocked"
    ready = tmp_path / "ready"
    release = tmp_path / "consumer-release"
    log_directory = tmp_path / "logs"
    process = subprocess.Popen(
        [sys.executable, "-c", script, str(log_directory), str(completed), str(blocked), str(ready)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        startup_deadline = time.monotonic() + 60
        while not ready.exists() and process.poll() is None and time.monotonic() < startup_deadline:
            time.sleep(0.01)
        prepared = ready.exists()
        if prepared:
            deadline = time.monotonic() + 45
            # Observe the burst after the real worker is ready, without draining file writes.
            while not completed.exists() and process.poll() is None and time.monotonic() < deadline:
                time.sleep(0.01)
        finished_without_draining = prepared and completed.exists() and blocked.exists()
        release.touch()
        stdout, stderr = process.communicate(timeout=30)
    finally:
        release.touch()
        (tmp_path / "worker-start").touch()
        if process.poll() is None:
            process.kill()
            process.communicate(timeout=10)
    assert process.returncode == 0, stderr
    assert prepared, "Worker did not become ready with the log consumer blocked"
    assert finished_without_draining
    assert completed.read_text(encoding="utf-8") == "completed"
    output = (log_directory / "all.log").read_text(encoding="utf-8")
    assert "Worker observation" in output
    assert stdout == ""
    assert _PRIVATE not in output + stderr


def test_terminated_worker_does_not_interrupt_shared_log_output(tmp_path, capfd) -> None:
    config = ServerLoggingConfig(file=True, directory=tmp_path, format="json")

    async def run(initializer: Callable[[], None] | WorkerInitializerPreparation) -> None:
        assignment = ArtifactProcessingWorkAssignment(
            binding_name="memory-source-window",
            scope_id="success",
            artifact_family="memory",
            claimed_request_generation=1,
            worker_id="terminated-attempt",
        )
        handle = await SpawnArtifactProcessingWorkerLauncher(_waiting_logging_worker, initializer=initializer).start(
            assignment
        )
        try:
            async with asyncio.timeout(_WORKER_LIFECYCLE_TIMEOUT_SECONDS):
                while True:
                    output = (tmp_path / "background.log").read_text(encoding="utf-8")
                    if any(record.get("event") == "probe.ready" for record in _json_records(output)):
                        break
                    await asyncio.sleep(0.01)
        finally:
            await handle.terminate()
        surviving = await SpawnArtifactProcessingWorkerLauncher(_logging_worker, initializer=initializer).start(
            ArtifactProcessingWorkAssignment(
                binding_name=assignment.binding_name,
                scope_id="success",
                artifact_family="memory",
                claimed_request_generation=1,
                worker_id="surviving-attempt",
            )
        )
        try:
            assert (
                await asyncio.wait_for(surviving.wait(), timeout=_WORKER_LIFECYCLE_TIMEOUT_SECONDS)
                == ArtifactProcessingWorkerCompletion()
            )
        finally:
            await surviving.terminate()

    with worker_logging(config, role="background") as initializer:
        asyncio.run(run(initializer))
    output = capfd.readouterr()
    assert output.out == "" and output.err == ""
    records = _json_records((tmp_path / "background.log").read_text(encoding="utf-8"))
    assert any(
        record.get("event") == "probe.ready" and record["worker_id"] == "terminated-attempt" for record in records
    )
    assert any(
        record.get("event") == "artifact_processing.worker.returned" and record["worker_id"] == "surviving-attempt"
        for record in records
    )


def test_configured_file_sink_remains_open_after_spawned_worker_cleanup(tmp_path) -> None:
    script = """
import logging
import multiprocessing
import sys
from pathlib import Path
from tests.e2e.test_worker_logging import _WORKER_LIFECYCLE_TIMEOUT_SECONDS, _file_logging_probe
from powercontext.server.logging import configure_server_logging, shutdown_server_logging, worker_logging
from powercontext.server.settings import ServerLoggingConfig

root = Path(sys.argv[1])
for log_format in ("json", "console"):
    directory = root / log_format
    directory.mkdir(parents=True, exist_ok=True)
    config = ServerLoggingConfig(file=True, directory=directory, format=log_format)
    configure_server_logging(config, role="all")
    logging.getLogger("powercontext.parent").info("parent before")
    with worker_logging(config, role="all") as initializer:
        with initializer.prepare() as child_initializer:
            process = multiprocessing.get_context("spawn").Process(
                target=_file_logging_probe, args=(child_initializer,)
            )
            process.start()
        try:
            process.join(timeout=_WORKER_LIFECYCLE_TIMEOUT_SECONDS)
            assert process.exitcode == 0
        finally:
            if process.is_alive():
                process.kill()
                process.join(timeout=5)
            process.close()
    logging.getLogger("powercontext.parent").info("parent after")
    shutdown_server_logging()
"""
    result = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path)],
        check=True,
        capture_output=True,
        text=True,
        timeout=_WORKER_LIFECYCLE_TIMEOUT_SECONDS * 2 + 30,
    )
    assert result.stdout == "" and result.stderr == ""

    console_output = (tmp_path / "console" / "all.log").read_text(encoding="utf-8")
    assert "source_body" not in console_output
    assert _MULTILINE_MESSAGE in console_output
    assert console_output.count("parent before") == console_output.count("parent after") == 1
    assert 'service_role="worker"' in console_output and 'service_role="all"' in console_output

    json_output = (tmp_path / "json" / "all.log").read_text(encoding="utf-8")
    assert "source_body" not in json_output
    records = _json_records(json_output)
    assert len(records) == 3
    by_message = {record["message"]: record for record in records}
    assert set(by_message) == {"parent before", _MULTILINE_MESSAGE, "parent after"}
    assert by_message["parent before"]["service_instance_id"] == by_message["parent after"]["service_instance_id"]
    assert by_message["parent before"]["service_instance_id"] != by_message[_MULTILINE_MESSAGE]["service_instance_id"]
    assert by_message["parent before"]["service_role"] == by_message["parent after"]["service_role"] == "all"
    assert by_message[_MULTILINE_MESSAGE]["service_role"] == "worker"
    assert all("source_body" not in record for record in records)


class _WorkerCancelled(asyncio.CancelledError):
    pass


class CancelledError(RuntimeError):
    """An ordinary failure whose diagnostic name resembles asyncio cancellation."""


def _raise_inference_failure(scope_id: str) -> None:
    """Raise the inference failure a probe scope names; other scopes return normally."""

    if scope_id == "failure":
        raise InferenceTimeoutError(_PRIVATE, 1.0)
    if scope_id == "configuration":
        raise InferenceConfigurationError(_PRIVATE)
    if scope_id == "dependency":
        raise InferenceUnavailableError("generation", _PRIVATE)
    if scope_id == "invalid-output":
        raise InvalidInferenceOutputError("memory-extract", _PRIVATE)
    if scope_id == "diagnosed-failure":
        raise attach_diagnostics(
            InvalidInferenceOutputError(
                "atomic-memory-input-budget", "A complete comparison input exceeds its token budget"
            ),
            ProcessingDiagnostics(
                stage=ProcessingStage.BUSINESS_VALIDATION,
                reason=ProcessingFailureReason.CONTEXT_OVERFLOW,
                input_item_count=3,
                estimated_input_tokens=120,
                token_estimator_id="character:weighted",  # noqa: S106 - estimator identity, not a secret
                effective_budget=100,
                provider_request_id="req-1",
                finish_reason="length",
                failure_location="atomic_memory.extract",
            ),
        )


_MIGRATION_FAILURES = {
    "connection": "storage_connection_unavailable",
    "session-limit": "storage_connection_unavailable",
    "identity": "target_identity_unavailable",
    "lock": "storage_lock_contention",
    "disconnect": "storage_connection_unavailable",
    "permission": "database_access_denied",
    "database-grant": "database_access_denied",
    "projection": "projection_verification_failed",
    "invalid-data": "domain_validation_failed",
}


def _fail_migration_probe(scope_id: str) -> None:
    if scope_id == "connection":
        raise OperationalError(_PRIVATE, None, MySQLError(2003, _PRIVATE))
    if scope_id == "session-limit":
        raise OperationalError(_PRIVATE, None, MySQLError(1203, _PRIVATE))
    if scope_id == "database-grant":
        raise DatabaseAccessError(_PRIVATE, _PRIVATE)
    if scope_id == "identity":
        raise MigrationError("target_identity_unavailable", _PRIVATE)
    if scope_id == "projection":
        raise MigrationError("projection_verification_failed", _PRIVATE)

    def fail_read(*_args):
        if scope_id == "invalid-data":
            raise ValueError(_PRIVATE)
        code = {"lock": 1205, "disconnect": 2013, "permission": 1142}[scope_id]
        raise OperationalError(_PRIVATE, None, MySQLError(code, _PRIVATE))

    bundle = server_bundle()
    engine = create_engine("sqlite://")
    try:
        with engine.connect() as connection:
            event.listen(connection, "before_cursor_execute", fail_read)
            bundle.domains.validate(connection, bundle.head, backend="sqlite", configuration={})
    finally:
        engine.dispose()


def _logging_worker(assignment: ArtifactProcessingWorkAssignment) -> ArtifactProcessingWorkerCompletion:
    logging.getLogger("powercontext.worker.domain").info(
        "Worker domain observation", extra={"event": "artifact_processing.domain", "source_body": _PRIVATE}
    )
    if assignment.scope_id == "code-stage":
        with stage("query") as fields:
            fields["selected_count"] = 1
    if assignment.scope_id in _MIGRATION_FAILURES:
        _fail_migration_probe(assignment.scope_id)
    interruption = {
        "5xx": DependencyFailureKind.SERVER_ERROR,
        "paused": AdmissionDenial.PAUSED,
        "control": AdmissionDenial.CONTROL_UNAVAILABLE,
    }.get(assignment.scope_id)
    if interruption is not None:
        raise DependencyInterrupted(interruption, capability="generation")
    _raise_inference_failure(assignment.scope_id)
    if assignment.scope_id == "cancellation":
        raise asyncio.CancelledError(_PRIVATE)
    if assignment.scope_id == "cancellation-subclass":
        raise _WorkerCancelled(_PRIVATE)
    if assignment.scope_id == "cancellation-name-collision":
        raise CancelledError(_PRIVATE)
    if assignment.scope_id == "unexpected":
        raise RuntimeError(_PRIVATE)
    if assignment.scope_id == "denied":
        raise AccessDeniedError()
    if assignment.scope_id == "blocked":
        blocked = ArtifactProcessingBlockedError(
            ArtifactProcessingBlock("frontier", "topic_memory", "window_attempt_limit", (("attempts", 3),))
        )
        attach_diagnostics(
            blocked,
            ProcessingDiagnostics(
                stage=ProcessingStage.GENERATION,
                reason=ProcessingFailureReason.USAGE_LIMIT,
                estimated_input_tokens=123,
                effective_budget=100,
                failure_location="window_attempt_limit",
            ),
        )
        raise blocked
    return ArtifactProcessingWorkerCompletion()


class _InProcessWorkerHandle:
    def __init__(self, assignment: ArtifactProcessingWorkAssignment) -> None:
        self._assignment = assignment

    async def wait(self) -> ArtifactProcessingWorkerCompletion:
        return _logging_worker(self._assignment)

    async def terminate(self) -> None:
        return None


class _InProcessWorkerLauncher:
    async def start(self, assignment: ArtifactProcessingWorkAssignment) -> _InProcessWorkerHandle:
        return _InProcessWorkerHandle(assignment)


def _assert_spawned_failure_case(
    *,
    scope_id: str,
    category: str,
    outcome: str,
    all_spans: list[Any],
    parent_records: list[dict[str, Any]],
    child_records: list[dict[str, Any]],
) -> None:
    spans = [span for span in all_spans if (span.attributes or {}).get("powercontext.scope.id") == scope_id]
    assert {span.name for span in spans} == {"artifact_processing.worker", "artifact_processing.worker.wait"}
    for span in spans:
        assert (span.attributes or {})["powercontext.error.category"] == category
        assert (span.attributes or {})["powercontext.operation.outcome"] == outcome
        assert span.status.status_code == (StatusCode.ERROR if outcome == "failure" else StatusCode.UNSET)

    scoped_child = [record for record in child_records if record.get("scope") == scope_id]
    terminal = [record for record in scoped_child if record.get("duration_ms") is not None]
    assert terminal and terminal[-1]["error_category"] == category

    if outcome == "blocked":
        blocked = next(
            record
            for record in parent_records
            if record.get("event") == "artifact_processing.blocked" and record.get("scope") == scope_id
        )
        worker_span = next(span for span in spans if span.name == "artifact_processing.worker")
        assert worker_span.context is not None
        assert blocked["trace_id"] == f"{worker_span.context.trace_id:032x}"
        assert blocked["estimated_input_tokens"] == 123
        assert blocked["effective_budget"] == 100
        return

    failure = next(
        record
        for record in parent_records
        if record.get("event") == "artifact_processing.failed" and record.get("scope") == scope_id
    )
    child = next(record for record in scoped_child if record.get("event") == "artifact_processing.worker.failed")
    if scope_id in _MIGRATION_FAILURES:
        assert failure["error_code"] == child["error_code"] == _MIGRATION_FAILURES[scope_id]
    assert failure["worker_id"] == child["worker_id"]
    assert failure["outcome"] == child["outcome"] == outcome
    assert failure["error_category"] == child["error_category"] == category
    assert failure["level"] == ("INFO" if outcome == "cancelled" else "ERROR")
    if outcome == "cancelled":
        assert failure["error_code"] == "worker_cancelled"
    if scope_id == "cancellation-subclass":
        assert failure["exception_type"] == child["exception_type"] == "_WorkerCancelled"
    assert "request_id" not in failure and "request_id" not in child
    if scope_id == "diagnosed-failure":
        for record in (failure, child):
            assert record["processing_stage"] == "business_validation"
            assert record["failure_reason"] == "context_overflow"
            assert record["input_item_count"] == 3
            assert record["estimated_input_tokens"] == 120
            assert record["token_estimator_id"] == "character:weighted"  # noqa: S105 - estimator identity
            assert record["effective_budget"] == 100
            assert record["provider_request_id"] == "req-1"
            assert record["finish_reason"] == "length"
            assert record["failure_location"] == "atomic_memory.extract"


@pytest.mark.parametrize(
    ("scope_id", "category", "code"),
    [
        ("5xx", "dependency", "model_unavailable"),
        ("paused", None, None),
        ("control", None, None),
        ("connection", "unavailable", _MIGRATION_FAILURES["connection"]),
        ("disconnect", "unavailable", _MIGRATION_FAILURES["disconnect"]),
    ],
)
def test_spawned_worker_defers_interrupted_work_without_reporting_failure(
    capfd, caplog, tmp_path, monkeypatch, scope_id, category, code
) -> None:
    output = io.StringIO()
    handler = logging.StreamHandler(output)
    handler.setFormatter(JsonFormatter())
    handler.addFilter(OperationalContextFilter())
    parent_logger = logging.getLogger("powercontext")
    monkeypatch.setattr(parent_logger, "handlers", [handler])
    monkeypatch.setattr(parent_logger, "propagate", False)

    async def run() -> dict[str, Any]:
        async with SQLiteProfile.open(
            SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'supervisor-logs.db'}"), tables=SHARED_TABLES
        ) as profile:
            intents = ArtifactProcessingIntentRepository()
            async with profile.database.transaction() as connection:
                await intents.request(connection, scope_id, "memory-source-window")
            binding = ArtifactProcessingBinding(
                "memory-source-window",
                "memory",
                SpawnArtifactProcessingWorkerLauncher(
                    _logging_worker, initializer=WorkerLogging(ServerLoggingConfig(format="json"))
                ),
            )
            token = bind_request_id("unrelated-parent-request")
            try:
                async with ArtifactProcessingSupervisor(
                    database=profile.database, bindings=(binding,), lease_mode="single-process"
                ) as supervisor:
                    assert current_request_id() == "unrelated-parent-request"
                    parent_logger.info("Caller observation", extra={"event": "caller.observed"})
                    record = await _wait_for_supervisor_event(output, "artifact_processing.attempt.completed")
                    status = supervisor.family_status["memory"]
                    assert status["failed"] == 0 and not status["last_error"]
                    async with profile.database.transaction() as connection:
                        pending = await intents.schedule(connection, scope_id, binding.binding_name)
                        assert pending is not None and pending.requested_generation > pending.handled_generation
                        assert pending.report is None and pending.report_generation == 0
                    return record
            finally:
                reset_request_id(token)

    with caplog.at_level(logging.INFO, logger="powercontext"):
        terminal = asyncio.run(run())
    records = _json_records(output.getvalue())
    child_output = capfd.readouterr()
    child_records = _json_records(child_output.out)
    child = next(record for record in child_records if record.get("event") == "artifact_processing.worker.returned")
    assert terminal.get("error_code") == child.get("error_code") == code
    assert not any(record.get("event") == "artifact_processing.failed" for record in records)
    assert not any(record.get("event") == "artifact_processing.worker.failed" for record in child_records)
    assert terminal["worker_id"] == child["worker_id"]
    assert terminal["outcome"] == child["outcome"] == "deferred"
    assert terminal.get("error_category") == child.get("error_category") == category
    assert terminal["level"] == "INFO"
    assert "request_id" not in terminal and "request_id" not in child
    assert _PRIVATE not in output.getvalue() + child_output.out + child_output.err


def test_supervisor_traces_and_logs_preserve_spawned_worker_failure_semantics(
    capfd, caplog, tmp_path, monkeypatch
) -> None:
    """Verify every distinct cross-process failure boundary with real spawned workers."""

    memory_cases = [
        ("failure", "timeout", "failure"),
        ("blocked", "blocked", "blocked"),
        ("diagnosed-failure", "dependency", "failure"),
        ("cancellation", "cancelled", "cancelled"),
        ("cancellation-subclass", "cancelled", "cancelled"),
        ("cancellation-name-collision", "internal", "failure"),
        ("denied", "authorization", "failure"),
    ]
    migration_case = ("lock", "conflict", "failure")
    all_cases = [*memory_cases, migration_case]
    non_blocked_scopes = {scope_id for scope_id, _, outcome in all_cases if outcome != "blocked"}

    exporter = InMemorySpanExporter()
    provider = TracerProvider(shutdown_on_exit=False)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracing = ServerTracing(provider)
    intents = ArtifactProcessingIntentRepository()

    output = io.StringIO()
    handler = logging.StreamHandler(output)
    handler.setFormatter(JsonFormatter())
    handler.addFilter(OperationalContextFilter())
    parent_logger = logging.getLogger("powercontext")
    monkeypatch.setattr(parent_logger, "handlers", [handler])
    monkeypatch.setattr(parent_logger, "propagate", False)

    log_dir = tmp_path / "worker-logs"
    worker_log_config = ServerLoggingConfig(file=True, directory=log_dir, format="json")

    async def run(initializer: Callable[[], None] | WorkerInitializerPreparation) -> None:
        config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'worker-trace.db'}")
        async with SQLiteProfile.open(config, tables=SHARED_TABLES) as profile:
            async with profile.database.transaction() as connection:
                for scope_id, _, _ in memory_cases:
                    await intents.request(connection, scope_id, "memory-source-window")
                await intents.request(connection, migration_case[0], "migration-probe")
            launcher = SpawnArtifactProcessingWorkerLauncher(_logging_worker, initializer=initializer)
            bindings = (
                ArtifactProcessingBinding("memory-source-window", "memory", launcher, max_workers=4),
                ArtifactProcessingBinding("migration-probe", "experience", launcher, max_workers=1),
            )
            token = bind_request_id("unrelated-parent-request")
            try:
                async with ArtifactProcessingSupervisor(
                    database=profile.database,
                    bindings=bindings,
                    lease_mode="single-process",
                    scan_interval_seconds=0.01,
                    pop_interval_seconds=0.01,
                    discovery_page_delay_seconds=0.0,
                    tracing=tracing,
                ) as supervisor:
                    assert current_request_id() == "unrelated-parent-request"
                    parent_logger.info("Caller observation", extra={"event": "caller.observed"})
                    expected_scopes = {scope_id for scope_id, _, _ in all_cases}
                    async with asyncio.timeout(_WORKER_LIFECYCLE_TIMEOUT_SECONDS * 2):
                        while True:
                            finished = {
                                (span.attributes or {}).get("powercontext.scope.id")
                                for span in exporter.get_finished_spans()
                                if span.name == "artifact_processing.worker"
                            }
                            logged_failures = {
                                record.get("scope")
                                for record in _json_records(output.getvalue())
                                if record.get("event") == "artifact_processing.failed"
                            }
                            if (
                                expected_scopes <= finished
                                and non_blocked_scopes <= logged_failures
                                and supervisor.family_status["memory"]["blocked"]
                                and supervisor.family_status["experience"]["last_error"]
                                == _MIGRATION_FAILURES[migration_case[0]]
                            ):
                                break
                            await asyncio.sleep(0.01)
            finally:
                reset_request_id(token)
            async with profile.database.transaction() as connection:
                for scope_id, _, _ in memory_cases:
                    intent = await intents.load(connection, scope_id, "memory-source-window")
                    assert intent is not None and intent.requested_generation > intent.handled_generation
                migration_intent = await intents.load(connection, migration_case[0], "migration-probe")
                assert (
                    migration_intent is not None
                    and migration_intent.requested_generation > migration_intent.handled_generation
                )

    try:
        with (
            caplog.at_level(logging.INFO, logger="powercontext"),
            worker_logging(worker_log_config, role="background") as initializer,
        ):
            asyncio.run(run(initializer))
        all_spans = [
            span
            for span in exporter.get_finished_spans()
            if span.name in {"artifact_processing.worker", "artifact_processing.worker.wait"}
        ]
        parent_text = output.getvalue()
        parent_records = _json_records(parent_text)
        child_text = (log_dir / "background.log").read_text(encoding="utf-8")
        child_records = _json_records(child_text)
        captured = capfd.readouterr()
        assert captured.out == "" and captured.err == ""
        assert _PRIVATE not in parent_text + child_text + repr([dict(span.attributes or {}) for span in all_spans])

        caller = next(record for record in parent_records if record.get("event") == "caller.observed")
        assert caller["request_id"] == "unrelated-parent-request"

        for scope_id, category, outcome in all_cases:
            _assert_spawned_failure_case(
                scope_id=scope_id,
                category=category,
                outcome=outcome,
                all_spans=all_spans,
                parent_records=parent_records,
                child_records=child_records,
            )
    finally:
        tracing.shutdown()


def test_supervisor_classifies_all_worker_failure_variants(caplog, tmp_path, monkeypatch) -> None:
    """Verify the full inference and migration failure classification matrix without repeated process spawns."""

    cases = [
        ("configuration", "configuration", "failure"),
        ("dependency", "dependency", "failure"),
        ("invalid-output", "dependency", "failure"),
        ("unexpected", "internal", "failure"),
        ("session-limit", "unavailable", "failure"),
        ("identity", "dependency", "failure"),
        ("lock", "conflict", "failure"),
        ("permission", "authorization", "failure"),
        ("database-grant", "authorization", "failure"),
        ("projection", "internal", "failure"),
        ("invalid-data", "internal", "failure"),
    ]
    exporter = InMemorySpanExporter()
    provider = TracerProvider(shutdown_on_exit=False)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracing = ServerTracing(provider)
    intents = ArtifactProcessingIntentRepository()

    output = io.StringIO()
    handler = logging.StreamHandler(output)
    handler.setFormatter(JsonFormatter())
    handler.addFilter(OperationalContextFilter())
    parent_logger = logging.getLogger("powercontext")
    monkeypatch.setattr(parent_logger, "handlers", [handler])
    monkeypatch.setattr(parent_logger, "propagate", False)

    async def run() -> None:
        config = SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'failure-matrix.db'}")
        async with SQLiteProfile.open(config, tables=SHARED_TABLES) as profile:
            binding = ArtifactProcessingBinding("memory-source-window", "memory", _InProcessWorkerLauncher())
            token = bind_request_id("unrelated-parent-request")
            try:
                async with ArtifactProcessingSupervisor(
                    database=profile.database,
                    bindings=(binding,),
                    lease_mode="single-process",
                    scan_interval_seconds=0.01,
                    pop_interval_seconds=0.01,
                    discovery_page_delay_seconds=0.0,
                    tracing=tracing,
                ) as supervisor:
                    for scope_id, _, _ in cases:
                        async with profile.database.transaction() as connection:
                            await intents.request(connection, scope_id, "memory-source-window")
                        async with asyncio.timeout(15):
                            while not any(  # noqa: ASYNC110 - bounded polling of supervisor output
                                record.get("event") == "artifact_processing.failed" and record.get("scope") == scope_id
                                for record in _json_records(output.getvalue())
                            ):
                                await asyncio.sleep(0.005)
                        if scope_id in _MIGRATION_FAILURES:
                            assert supervisor.family_status["memory"]["last_error"] == _MIGRATION_FAILURES[scope_id]
            finally:
                reset_request_id(token)
            async with profile.database.transaction() as connection:
                for scope_id, _, _ in cases:
                    intent = await intents.load(connection, scope_id, "memory-source-window")
                    assert intent is not None and intent.requested_generation > intent.handled_generation

    try:
        with caplog.at_level(logging.INFO, logger="powercontext"):
            asyncio.run(run())
        all_spans = [
            span
            for span in exporter.get_finished_spans()
            if span.name in {"artifact_processing.worker", "artifact_processing.worker.wait"}
        ]
        parent_text = output.getvalue()
        parent_records = _json_records(parent_text)
        assert _PRIVATE not in parent_text + repr([dict(span.attributes or {}) for span in all_spans])
        for scope_id, category, outcome in cases:
            spans = [span for span in all_spans if (span.attributes or {}).get("powercontext.scope.id") == scope_id]
            assert {span.name for span in spans} == {"artifact_processing.worker", "artifact_processing.worker.wait"}
            for span in spans:
                assert (span.attributes or {})["powercontext.error.category"] == category
                assert (span.attributes or {})["powercontext.operation.outcome"] == outcome
                assert span.status.status_code == StatusCode.ERROR
            failure = next(
                record
                for record in parent_records
                if record.get("event") == "artifact_processing.failed" and record.get("scope") == scope_id
            )
            assert failure["outcome"] == outcome
            assert failure["level"] == "ERROR"
            assert "request_id" not in failure
            if scope_id in _MIGRATION_FAILURES:
                assert failure["error_code"] == _MIGRATION_FAILURES[scope_id]
                assert failure["error_category"] == category
    finally:
        tracing.shutdown()


def test_supervisor_failure_log_limit_preserves_failed_attempt_count(caplog, monkeypatch, tmp_path) -> None:
    class UnavailableLauncher:
        async def start(self, assignment: ArtifactProcessingWorkAssignment) -> Never:
            raise InferenceTimeoutError("generate", 1.0)

    monkeypatch.setattr(processing_diagnostics, "monotonic", lambda: 1.0)
    monkeypatch.setattr(processing_diagnostics, "_failure_log_times", {})
    binding_name = "memory-source-window"

    async def run() -> None:
        async with SQLiteProfile.open(
            SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'failure-burst.db'}"), tables=SHARED_TABLES
        ) as profile:
            intents = ArtifactProcessingIntentRepository()
            async with profile.database.transaction() as connection:
                for index in range(20):
                    await intents.request(connection, f"repeat-{index}", binding_name)
            binding = ArtifactProcessingBinding(binding_name, "memory", UnavailableLauncher(), max_workers=20)
            async with ArtifactProcessingSupervisor(
                database=profile.database, bindings=(binding,), lease_mode="single-process"
            ) as supervisor:
                async with asyncio.timeout(15):
                    while int(supervisor.family_status["memory"]["failed"]) < 20:  # noqa: ASYNC110
                        await asyncio.sleep(0.01)
                assert supervisor.family_status["memory"]["completed"] == 0

    asyncio.run(run())
    failures = [item for item in caplog.records if getattr(item, "event", None) == "artifact_processing.failed"]
    assert len(failures) == 16
    assert {vars(item)["failure_reason"] for item in failures} == {"timeout"}


@dataclass(frozen=True)
class _BrokenLogging:
    def __call__(self) -> None:
        WorkerLogging(ServerLoggingConfig(format="json"))()
        raise ValueError(_PRIVATE)


async def _wait_for_supervisor_event(output: io.StringIO, event_name: str) -> dict[str, Any]:
    async with asyncio.timeout(_WORKER_LIFECYCLE_TIMEOUT_SECONDS):
        while True:
            for record in _json_records(output.getvalue()):
                if record.get("event") == event_name:
                    return record
            await asyncio.sleep(0.01)


def _json_records(output: str) -> list[dict[str, Any]]:
    return [json.loads(line) for line in output.splitlines() if line.startswith('{"timestamp":')]


def test_spawned_worker_logs_execution_identity_and_redacted_outcome(capfd) -> None:
    outcomes = ("success", "failure", "cancellation")
    assignments = [
        ArtifactProcessingWorkAssignment(
            binding_name="memory-source-window",
            scope_id=outcome,
            artifact_family="memory",
            claimed_request_generation=7,
            worker_id=f"worker-attempt-{outcome}",
        )
        for outcome in outcomes
    ]

    async def run_one(assignment: ArtifactProcessingWorkAssignment) -> None:
        handle = await SpawnArtifactProcessingWorkerLauncher(
            _logging_worker, initializer=WorkerLogging(ServerLoggingConfig(format="json"))
        ).start(assignment)
        try:
            if assignment.scope_id == "success":
                assert (
                    await asyncio.wait_for(handle.wait(), timeout=_WORKER_LIFECYCLE_TIMEOUT_SECONDS)
                    == ArtifactProcessingWorkerCompletion()
                )
            else:
                with pytest.raises(RuntimeError):
                    await asyncio.wait_for(handle.wait(), timeout=_WORKER_LIFECYCLE_TIMEOUT_SECONDS)
        finally:
            await handle.terminate()

    async def run() -> None:
        token = bind_request_id("unrelated-parent-request")
        try:
            await asyncio.gather(*(run_one(assignment) for assignment in assignments))
        finally:
            reset_request_id(token)

    asyncio.run(run())
    captured = capfd.readouterr()
    assert _PRIVATE not in captured.out + captured.err
    all_records = _json_records(captured.out)
    parent_instance_id = service_resource().attributes["service.instance.id"]
    for assignment in assignments:
        outcome = assignment.scope_id
        records = [record for record in all_records if record.get("worker_id") == assignment.worker_id]
        started = next(record for record in records if record["event"] == "artifact_processing.worker.started")
        domain = next(record for record in records if record["event"] == "artifact_processing.domain")
        terminal = next(record for record in records if record.get("duration_ms") is not None)
        for record in (started, domain, terminal):
            assert record["worker_id"] == assignment.worker_id
            assert record["family"] == "memory" and record["binding"] == assignment.binding_name
            assert record["request_generation"] == 7
            assert record["operation"] == "process_artifact_scope" and record["unit"] == "background"
            assert record["service_role"] == "worker"
            assert record["service_instance_id"] != parent_instance_id
            assert "request_id" not in record
        assert terminal["duration_ms"] >= 0
        assert terminal["outcome"] == ("cancelled" if outcome == "cancellation" else outcome)
        if outcome != "success":
            assert terminal["error_category"] == ("cancelled" if outcome == "cancellation" else "timeout")


def test_spawned_worker_preserves_blocked_diagnostics_and_control_result(capfd) -> None:
    async def run_format(log_format: Literal["console", "json"]) -> None:
        assignment = ArtifactProcessingWorkAssignment(
            binding_name="topic-memory-source-window",
            scope_id="blocked",
            artifact_family="topic-memory",
            claimed_request_generation=1,
            worker_id=f"blocked-attempt-{log_format}",
        )
        handle = await SpawnArtifactProcessingWorkerLauncher(
            _logging_worker, initializer=WorkerLogging(ServerLoggingConfig(format=log_format))
        ).start(assignment)
        try:
            with pytest.raises(RuntimeError) as raised:
                await asyncio.wait_for(handle.wait(), timeout=_WORKER_LIFECYCLE_TIMEOUT_SECONDS)
            failure = getattr(raised.value, "failure", None)
            assert isinstance(failure, ArtifactProcessingWorkerFailure)
            assert failure.stage == "topic_memory" and failure.error_code == "window_attempt_limit"
            assert failure.block == ArtifactProcessingBlock(
                "frontier", "topic_memory", "window_attempt_limit", (("attempts", 3),)
            )
            assert failure.diagnostics is not None
            assert failure.diagnostics.stage is ProcessingStage.GENERATION
            assert failure.diagnostics.reason is ProcessingFailureReason.USAGE_LIMIT
            assert failure.diagnostics.estimated_input_tokens == 123
            assert failure.diagnostics.effective_budget == 100
            assert failure.diagnostics.failure_location == "window_attempt_limit"
        finally:
            await handle.terminate()

    async def run() -> None:
        await asyncio.gather(run_format("json"), run_format("console"))

    asyncio.run(run())
    captured = capfd.readouterr()
    assert _PRIVATE not in captured.out + captured.err
    assert "artifact_processing.worker.failed" not in captured.out

    terminal = next(
        record for record in _json_records(captured.out) if record.get("event") == "artifact_processing.worker.blocked"
    )
    assert terminal["level"] == "WARNING" and terminal["outcome"] == "blocked"
    assert terminal["error_category"] == "blocked" and terminal["error_code"] == "window_attempt_limit"
    assert terminal["stage"] == "topic_memory" and terminal["worker_id"] == "blocked-attempt-json"
    assert terminal["processing_stage"] == "generation"
    assert terminal["failure_reason"] == "usage_limit"
    assert terminal["estimated_input_tokens"] == 123
    assert terminal["effective_budget"] == 100
    assert terminal["failure_location"] == "window_attempt_limit"

    terminal_line = next(
        line
        for line in captured.out.splitlines()
        if not line.startswith('{"timestamp":') and 'event="artifact_processing.worker.blocked"' in line
    )
    assert " WARNING " in terminal_line
    for field in (
        'event="artifact_processing.worker.blocked"',
        'outcome="blocked"',
        'error_category="blocked"',
        'error_code="window_attempt_limit"',
        'stage="topic_memory"',
        'worker_id="blocked-attempt-console"',
        'processing_stage="generation"',
        'failure_reason="usage_limit"',
        "estimated_input_tokens=123",
        "effective_budget=100",
        'failure_location="window_attempt_limit"',
    ):
        assert field in terminal_line


def test_spawned_code_stage_preserves_worker_correlation(capfd) -> None:
    async def run_format(log_format: Literal["console", "json"]) -> None:
        assignment = ArtifactProcessingWorkAssignment(
            binding_name="code-index",
            scope_id="code-stage",
            artifact_family="code",
            claimed_request_generation=7,
            worker_id=f"code-attempt-{log_format}",
        )
        handle = await SpawnArtifactProcessingWorkerLauncher(
            _logging_worker, initializer=WorkerLogging(ServerLoggingConfig(format=log_format, level="DEBUG"))
        ).start(assignment)
        try:
            assert (
                await asyncio.wait_for(handle.wait(), timeout=_WORKER_LIFECYCLE_TIMEOUT_SECONDS)
                == ArtifactProcessingWorkerCompletion()
            )
        finally:
            await handle.terminate()

    async def run() -> None:
        await asyncio.gather(run_format("json"), run_format("console"))

    asyncio.run(run())
    captured = capfd.readouterr()
    assert _PRIVATE not in captured.out + captured.err
    base_expected = {
        "family": "code",
        "binding": "code-index",
        "scope": "code-stage",
        "request_generation": 7,
        "operation": "code.query",
        "unit": "stage",
        "selected_count": 1,
    }
    json_record = next(record for record in _json_records(captured.out) if record.get("event") == "code.query")
    assert {**base_expected, "worker_id": "code-attempt-json"}.items() <= json_record.items()
    assert "request_id" not in json_record

    console_line = next(
        line
        for line in captured.out.splitlines()
        if not line.startswith('{"timestamp":') and 'event="code.query"' in line
    )
    for field, value in {**base_expected, "worker_id": "code-attempt-console"}.items():
        assert f" {field}={json.dumps(value)}" in console_line
    assert "request_id=" not in console_line


def test_worker_logging_bootstrap_failure_does_not_change_completion(capfd) -> None:
    async def run() -> None:
        assignment = ArtifactProcessingWorkAssignment(
            binding_name="memory-source-window",
            scope_id="success",
            artifact_family="memory",
            claimed_request_generation=1,
            worker_id="bootstrap-attempt",
        )
        handle = await SpawnArtifactProcessingWorkerLauncher(_logging_worker, initializer=_BrokenLogging()).start(
            assignment
        )
        try:
            assert (
                await asyncio.wait_for(handle.wait(), timeout=_WORKER_LIFECYCLE_TIMEOUT_SECONDS)
                == ArtifactProcessingWorkerCompletion()
            )
        finally:
            await handle.terminate()

    asyncio.run(run())
    output = capfd.readouterr()
    assert _PRIVATE not in output.out + output.err
    records = _json_records(output.out)
    assert any(record["event"] == "observability.worker_logging_failed" for record in records)
    assert records[-1]["event"] == "artifact_processing.worker.returned"


def test_unconfigured_sdk_worker_does_not_enable_global_logging(capfd) -> None:
    async def run() -> None:
        assignment = ArtifactProcessingWorkAssignment(
            binding_name="memory-source-window",
            scope_id="success",
            artifact_family="memory",
            claimed_request_generation=1,
            worker_id="sdk-attempt",
        )
        handle = await SpawnArtifactProcessingWorkerLauncher(_logging_worker).start(assignment)
        try:
            assert (
                await asyncio.wait_for(handle.wait(), timeout=_WORKER_LIFECYCLE_TIMEOUT_SECONDS)
                == ArtifactProcessingWorkerCompletion()
            )
        finally:
            await handle.terminate()

    asyncio.run(run())
    output = capfd.readouterr()
    assert output.out == "" and output.err == ""


@pytest.mark.parametrize("file_logging", [False, True])
def test_server_composition_initializes_logging_in_the_real_family_worker(
    capfd, caplog, tmp_path, monkeypatch, file_logging
) -> None:
    completed = threading.Event()
    scope_id: str | None = None
    worker_id: str | None = None

    def observe_completion(record: logging.LogRecord) -> bool:
        nonlocal worker_id
        event = getattr(record, "event", None)
        if (
            event == "artifact_processing.dispatched"
            and worker_id is None
            and getattr(record, "family", None) == "memory"
            and getattr(record, "scope", None) == scope_id
        ):
            worker_id = getattr(record, "worker_id", None)
        # Control-plane discovery/admission failures do not finish a Worker.
        # Observe the dispatched attempt before closing the Server lifecycle.
        if (
            worker_id is not None
            and getattr(record, "worker_id", None) == worker_id
            and event in {"artifact_processing.worker.acknowledged", "artifact_processing.failed"}
        ):
            completed.set()
        return True

    parent_logger = logging.getLogger("powercontext")
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    handler.addFilter(OperationalContextFilter(role="all"))
    handler.addFilter(observe_completion)
    monkeypatch.setattr(parent_logger, "handlers", [handler])
    caplog.set_level(logging.INFO, logger="powercontext")
    monkeypatch.setattr(parent_logger, "propagate", False)
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'worker-logging.db'}"),
            inference=InferenceConfig(generation_model="test"),
            runtime=RuntimeConfig(artifact_processing_families=("memory",), memory_schedule_seconds=0.05),
            logging=ServerLoggingConfig(format="json", file=file_logging, directory=tmp_path / "logs"),
            mcp=McpConfig(enabled=False),
        )
    )
    with TestClient(app) as client:
        scope_id = client.get("/v1/scopes/default").json()["scope_id"]
        response = client.post(
            "/v1/sources/content", json={"scope_id": scope_id, "source_id": "logging-source", "content": _PRIVATE}
        )
        assert response.status_code == 202
        # Do not reset/truncate fd capture while spawned processes still write
        # through inherited descriptors. Observe completion without consuming it.
        assert completed.wait(timeout=_WORKER_LIFECYCLE_TIMEOUT_SECONDS), (
            "The real family worker must report completion"
        )
    records = _json_records(capfd.readouterr().out)
    worker_records = (
        _json_records((tmp_path / "logs" / "all.log").read_text(encoding="utf-8")) if file_logging else records
    )
    child = [
        record
        for record in worker_records
        if record.get("event") == "artifact_processing.worker.started" and record.get("worker_id") == worker_id
    ]
    assert child, "Server must configure logging in its actual built-in child, not a substituted entrypoint"
    assert child[0]["service_role"] == "worker" and child[0]["family"] == "memory"
    assert "request_id" not in child[0]
    controller = [
        record
        for record in records
        if record.get("event") in {"artifact_processing.worker.acknowledged", "artifact_processing.failed"}
        and record.get("worker_id") == worker_id
    ]
    assert controller
    assert controller[0]["worker_id"] == child[0]["worker_id"]
    assert controller[0]["service_role"] == "all"
    assert controller[0]["service_instance_id"] != child[0]["service_instance_id"]
    assert _PRIVATE not in json.dumps([*records, *worker_records])


def test_concurrent_spawned_workers_share_file_output(tmp_path, capfd) -> None:
    config = ServerLoggingConfig(file=True, directory=tmp_path, format="json")

    async def run(initializer: Callable[[], None] | WorkerInitializerPreparation) -> None:
        launcher = SpawnArtifactProcessingWorkerLauncher(_logging_worker, initializer=initializer)
        assignments = [
            ArtifactProcessingWorkAssignment(
                binding_name="memory-source-window",
                scope_id="success",
                artifact_family="memory",
                claimed_request_generation=1,
                worker_id=f"file-attempt-{index}",
            )
            for index in range(3)
        ]
        handles = await asyncio.gather(*(launcher.start(assignment) for assignment in assignments))
        try:
            results = await asyncio.wait_for(
                asyncio.gather(*(handle.wait() for handle in handles)), timeout=_WORKER_LIFECYCLE_TIMEOUT_SECONDS
            )
            assert results == [ArtifactProcessingWorkerCompletion()] * 3
        finally:
            await asyncio.gather(*(handle.terminate() for handle in handles))

    with worker_logging(config, role="background") as initializer:
        asyncio.run(run(initializer))
    output = (tmp_path / "background.log").read_text(encoding="utf-8")
    assert _PRIVATE not in output
    captured = capfd.readouterr()
    assert captured.out == "" and captured.err == ""
    records = _json_records(output)
    assert len(records) == 9
    assert len({record["service_instance_id"] for record in records}) == 3
    for index in range(3):
        attempt = [record for record in records if record["worker_id"] == f"file-attempt-{index}"]
        assert {record["event"] for record in attempt} == {
            "artifact_processing.worker.started",
            "artifact_processing.domain",
            "artifact_processing.worker.returned",
        }
    assert all(record["service_role"] == "worker" and "request_id" not in record for record in records)


def _budget_logging_probe(initializer: WorkerLogging) -> None:
    initializer()
    from powercontext.builtin.inference.budget import AdmissionDecision
    from powercontext.builtin.inference.errors import InferenceBudgetExceededError
    from powercontext.server.app import _observe_inference_budget_rejection

    _observe_inference_budget_rejection(
        InferenceBudgetExceededError(
            AdmissionDecision(
                allowed=False,
                operation="profile.generate",
                dimension="input_tokens",
                estimated_value=100,
                limit_value=50,
                estimator_id="character:weighted",
                estimator_version="1",
            )
        )
    )


def test_budget_rejection_fields_survive_real_worker_logging(tmp_path) -> None:
    config = ServerLoggingConfig(file=True, directory=tmp_path, format="json")
    with worker_logging(config, role="background") as initializer:
        assert isinstance(initializer, WorkerInitializerPreparation)
        with initializer.prepare() as child_initializer:
            process = multiprocessing.get_context("spawn").Process(
                target=_budget_logging_probe, args=(child_initializer,)
            )
            process.start()
        try:
            process.join(timeout=30)
            assert process.exitcode == 0
        finally:
            if process.is_alive():
                process.kill()
                process.join(timeout=5)
            process.close()
    records = _json_records((tmp_path / "background.log").read_text(encoding="utf-8"))
    record = next(record for record in records if record.get("event") == "inference.budget.rejected")
    assert record["operation"] == "profile.generate"
    assert record["budget_dimension"] == "input_tokens"
    assert record["estimated_value"] == 100
    assert record["limit_value"] == 50
    assert record["budget_unit"] == "tokens"
    assert record["estimator_version"] == "1"
    assert "request_id" not in record
