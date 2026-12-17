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

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from collections.abc import Sequence
from copy import copy
from datetime import timedelta
from functools import partial
from pathlib import Path
from time import monotonic, sleep

import httpx
import pytest
from fastapi.testclient import TestClient
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.sdk.trace.sampling import ALWAYS_ON
from pydantic_ai import Embedder
from pydantic_ai.embeddings import TestEmbeddingModel
from pydantic_ai.models import Model
from pydantic_ai.models.instrumented import InstrumentationSettings
from pydantic_ai.models.test import TestModel
from sqlalchemy.ext.asyncio import AsyncConnection

from powercontext.builtin.artifacts.atomic_memory.extraction import (
    AtomicMemoryCandidate,
    AtomicMemoryExtractionInput,
    AtomicMemoryExtractionOutput,
)
from powercontext.builtin.artifacts.memory import (
    EmbeddingProfile,
)
from powercontext.builtin.authz.worker import open_worker_security
from powercontext.builtin.inference import GenerationResult
from powercontext.builtin.inference.pydantic_ai import PydanticAIEmbeddingModel
from powercontext.builtin.persistence.atomic_memory_evidence import AtomicMemoryEvidenceRepository
from powercontext.builtin.persistence.atomic_memory_index import (
    AtomicMemoryIndexCapabilities,
    AtomicMemorySearchChannels,
    AtomicMemorySearchRequest,
)
from powercontext.builtin.persistence.atomic_memory_index_schema import (
    ATOMIC_MEMORY_EVIDENCE_PROJECTION_TABLE,
    atomic_memory_current_table,
)
from powercontext.builtin.persistence.sqlite import SQLiteConfig
from powercontext.builtin.runtime import BuiltinConfig, CaptureSource, open_builtin_runtime
from powercontext.builtin.runtime.artifact_processing import (
    ArtifactProcessingBinding,
    SpawnArtifactProcessingWorkerLauncher,
)
from powercontext.builtin.runtime.config import InferenceConfig, RuntimeConfig
from powercontext.builtin.runtime.family_processing import FamilyWorkerSpec, process_family_invocation
from powercontext.builtin.runtime.processing_contracts import (
    ArtifactProcessingWorkAssignment,
    ArtifactProcessingWorkerCompletion,
)
from powercontext.builtin.scope import ScopeDraft
from powercontext.errors import SourceConflictError
from powercontext.server.factory import create_server_app
from powercontext.server.logging import OperationalContextFilter
from powercontext.server.settings import McpConfig, ServerSettings
from powercontext.server.tracing import ServerTracing
from tests.e2e.dream_support import atomic_memory_pipeline

# Observe cold child imports, execution, and natural exit separately from fault deadlines.
_WORKER_LIFECYCLE_TIMEOUT_SECONDS = 60

_STAGE_ATTRIBUTE_KEYS = {
    "scope.context": {
        "powercontext.operation.name",
        "powercontext.operation.unit",
        "powercontext.operation.outcome",
    },
    "scope.lock": {
        "powercontext.operation.name",
        "powercontext.operation.unit",
        "powercontext.operation.outcome",
        "powercontext.scope.lock.contended",
    },
    "memory.capture": {
        "powercontext.operation.name",
        "powercontext.operation.unit",
        "powercontext.operation.outcome",
        "powercontext.memory.capture.source_count",
    },
    "memory.commit": {
        "powercontext.operation.name",
        "powercontext.operation.unit",
        "powercontext.operation.outcome",
        "powercontext.memory.commit.memory_changed",
        "powercontext.memory.commit.artifact_revision_count",
    },
    "memory.search": {
        "powercontext.operation.name",
        "powercontext.operation.unit",
        "powercontext.operation.outcome",
        "powercontext.memory.search.requested_mode",
        "powercontext.memory.search.limit",
        "powercontext.memory.search.mode",
        "powercontext.memory.search.result_count",
        "powercontext.memory.search.embedding_calls",
        "powercontext.memory.search.generation_calls",
    },
    "memory.rerank": {
        "powercontext.operation.name",
        "powercontext.operation.unit",
        "powercontext.operation.outcome",
        "powercontext.memory.rerank.candidate_count",
        "powercontext.memory.rerank.limit",
        "powercontext.memory.rerank.selected_count",
        "powercontext.memory.rerank.discarded_rank_count",
        "powercontext.memory.rerank.used_fallback",
    },
    "experience.search": {
        "powercontext.operation.name",
        "powercontext.operation.unit",
        "powercontext.operation.outcome",
        "powercontext.experience.search.configured",
        "powercontext.experience.search.limit",
        "powercontext.experience.search.result_count",
    },
    "topic_memory.search": {
        "powercontext.operation.name",
        "powercontext.operation.unit",
        "powercontext.operation.outcome",
        "powercontext.topic_memory.search.configured",
        "powercontext.topic_memory.search.limit",
        "powercontext.topic_memory.search.result_count",
    },
    "context.build": {
        "powercontext.operation.name",
        "powercontext.operation.unit",
        "powercontext.operation.outcome",
        "powercontext.context.build.scope_count",
        "powercontext.context.build.memory_candidate_count",
        "powercontext.context.build.topic_memory_candidate_count",
        "powercontext.context.build.experience_candidate_count",
        "powercontext.context.build.profile_candidate_count",
        "powercontext.context.build.code_candidate_count",
        "powercontext.context.build.selected_count",
        "powercontext.context.build.code_selected_count",
        "powercontext.context.build.code_injected_count",
        "powercontext.context.build.code_omitted_count",
        "powercontext.context.build.status",
        "powercontext.context.build.content_bytes",
    },
    "memory.flush": {
        "powercontext.operation.name",
        "powercontext.operation.unit",
        "powercontext.operation.outcome",
        "powercontext.memory.flush.source_count",
    },
    "experience.incubation": {
        "powercontext.operation.name",
        "powercontext.operation.unit",
        "powercontext.operation.outcome",
        "powercontext.experience.incubation.source_count",
        "powercontext.experience.incubation.candidate_count",
    },
    "artifact_processing.worker": {
        "powercontext.operation.name",
        "powercontext.operation.unit",
        "powercontext.operation.outcome",
        "powercontext.artifact_processing.family",
        "powercontext.artifact_processing.failure",
        "error.type",
    },
    **{
        f"artifact_processing.worker.{stage}": {
            "powercontext.operation.name",
            "powercontext.operation.unit",
            "powercontext.operation.outcome",
            "powercontext.artifact_processing.family",
            "error.type",
        }
        for stage in ("start", "wait", "acknowledge")
    },
}

_VECTOR_PROFILE = EmbeddingProfile(
    profile_id="trace-test-v1",
    model="test",
    dimension=3,
    distance="l2",
    normalization="unit",
)


class _StageTeardownError(RuntimeError):
    def __init__(self) -> None:
        super().__init__("stage teardown failed")


class _StageTeardown:
    def __init__(self, *, failing: bool) -> None:
        self._failing = failing

    def __enter__(self) -> _StageTeardown:
        return self

    def set_attributes(self, _attributes: object, /) -> None:
        pass

    def set_outcome(self, _outcome: str, /) -> None:
        pass

    def __exit__(self, *_: object) -> None:
        if self._failing:
            raise _StageTeardownError


class _ScopeLockTeardownFailingTracing:
    """Fail while closing `scope.lock`, the way a faulty injected tracing adapter would."""

    def stage(self, name: str, **_: object) -> _StageTeardown:
        return _StageTeardown(failing=name == "scope.lock")

    def background(self, name: str, **_: object) -> _StageTeardown:
        return _StageTeardown(failing=name == "scope.lock")


class _VectorMemoryIndex:
    """Expose deterministic Atomic vector capability without a platform extension."""

    capabilities = AtomicMemoryIndexCapabilities(fts=False, vector=True, embedding_profile=_VECTOR_PROFILE)
    table = atomic_memory_current_table()
    tables = (ATOMIC_MEMORY_EVIDENCE_PROJECTION_TABLE,)

    def __init__(self, profile=None):
        self._evidence = AtomicMemoryEvidenceRepository()

    async def initialize(self, connection: AsyncConnection, /):
        pass

    async def save_evidence(self, connection, scope_id, artifact_ref, sources, /):
        return await self._evidence.save(connection, scope_id, artifact_ref, sources)

    async def read_evidence(self, connection, scope_id, artifact_ref, /):
        return await self._evidence.read(connection, scope_id, artifact_ref)

    async def project_evidence(self, connection, annotation, /):
        await self._evidence.replace_projection(connection, annotation)

    async def read_evidence_projections(self, connection, scope_id, references, /):
        return await self._evidence.read_projections(connection, scope_id, references)

    async def read_evidence_projection(self, connection, scope_id, artifact_ref, /):
        return await self._evidence.read_projection(connection, scope_id, artifact_ref)

    async def validate_current(self, connection: AsyncConnection, /):
        pass

    async def replace_many(self, connection: AsyncConnection, scope_id: str, projections, /):
        pass

    async def delete(self, connection: AsyncConnection, scope_id: str, artifact_id: str, /):
        pass

    async def search(self, connection: AsyncConnection, scope_id: str, request: AtomicMemorySearchRequest, /):
        assert request.mode == "vector"
        assert request.query_vector is not None
        return AtomicMemorySearchChannels()

    async def probe_recoverable(self, connection, scope_id, request, floor, /):
        return False

    async def related_ranks(self, connection: AsyncConnection, scope_id: str, request, /):
        return ()

    async def capture_evidence_many(self, connection, scope_id, revisions, /, *, sources):
        pass

    async def related_page(self, connection: AsyncConnection, scope_id: str, request, cursor=None, /):
        return None

    async def enumerate_related_with_heads(self, connection: AsyncConnection, scope_id: str, request, /):
        return (), {}

    async def refresh_tags(self, connection: AsyncConnection, scope_id: str, artifact_id: str, tag_keys, /):
        pass


def test_observability_signals_correlate_without_counting_the_mcp_bridge(caplog, tmp_path) -> None:
    exporter = InMemorySpanExporter()
    provider = TracerProvider(shutdown_on_exit=False)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracing = ServerTracing(provider)
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'runtime.db'}"),
        ),
        tracing=tracing,
    )

    def create_http_client(
        headers: dict[str, str] | None = None,
        timeout: httpx.Timeout | None = None,
        auth: httpx.Auth | None = None,
        **_: object,
    ) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
            headers=headers,
            timeout=timeout,
            auth=auth,
            follow_redirects=True,
        )

    async def scenario() -> tuple[str, str]:
        transport = StreamableHttpTransport(
            "http://testserver/mcp/",
            httpx_client_factory=create_http_client,
        )
        async with (
            app.router.lifespan_context(app),
            create_http_client() as http_client,
            Client(transport) as mcp_client,
        ):
            direct = await http_client.get("/v1/capabilities")
            assert direct.status_code == 200
            default_scope = await http_client.get("/v1/scopes/default")
            assert default_scope.status_code == 200
            scope_id = default_scope.json()["scope_id"]
            await mcp_client.call_tool("list_memory_entries", {"scope_id": scope_id})
            return scope_id, (await http_client.get("/metrics")).text

    correlation_filter = OperationalContextFilter()
    caplog.handler.addFilter(correlation_filter)
    try:
        with caplog.at_level(logging.INFO):
            scope_id, metrics = asyncio.run(scenario())
    finally:
        caplog.handler.removeFilter(correlation_filter)

    access_records = [
        record for record in caplog.records if getattr(record, "event", None) == "transport.request.completed"
    ]
    http_record = next(record for record in access_records if record.operation == "get_capabilities")
    mcp_record = next(record for record in access_records if record.operation == "mcp.tools.call")
    http_span = next(span for span in exporter.get_finished_spans() if span.name == "HTTP get_capabilities")
    assert http_record.request_id == format(http_span.context.span_id, "016x")
    assert http_record.trace_id
    assert mcp_record.trace_id

    assert (
        'powercontext_server_transport_requests_total{operation="mcp.tools.call",outcome="success",transport="mcp"} 1.0'
        in metrics
    )
    assert (
        'powercontext_server_application_operations_total{operation="list_memory_entries",outcome="success"} 1.0'
        in metrics
    )
    assert 'operation="list_memory_entries",outcome="success",transport="http"' not in metrics

    spans = exporter.get_finished_spans()
    mcp_span = next(span for span in spans if span.name == "MCP mcp.tools.call")
    application_span = next(span for span in spans if span.name == "powercontext list_memory_entries")
    assert mcp_record.request_id == format(mcp_span.context.span_id, "016x")
    assert application_span.parent is not None
    assert application_span.parent.span_id == mcp_span.context.span_id
    assert not any(span.name == "HTTP list_memory_entries" for span in spans)

    assert scope_id not in metrics
    assert scope_id not in json.dumps([vars(record) for record in access_records], default=str)
    _assert_scope_identity_confined(spans, scope_id)
    assert (application_span.attributes or {})["powercontext.scope.id"] == scope_id


def test_database_failure_log_does_not_include_memory_content(caplog, tmp_path) -> None:
    database_path = tmp_path / "failure-log.db"
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{database_path}"),
            mcp=McpConfig(enabled=False),
        )
    )
    memory_content = "PROBE-SENSITIVE-MEMORY-1318"

    with TestClient(app, raise_server_exceptions=False) as client:
        scope_id = _get_default_scope_id(client)
        with sqlite3.connect(database_path) as connection:
            connection.executescript("""
                CREATE TRIGGER reject_memory_insert
                BEFORE INSERT ON pc_artifact_heads
                WHEN NEW.family = 'atomic-memory'
                BEGIN
                    SELECT RAISE(ABORT, 'forced persistence failure');
                END;
            """)
        caplog.clear()
        with caplog.at_level(logging.ERROR, logger="powercontext.server.app"):
            response = client.post(
                "/v1/memory/remember",
                json={
                    "scope_id": scope_id,
                    "kind": "fact",
                    "text": memory_content,
                    "description": "Explicit fixture memory",
                },
            )

    records = [
        record for record in caplog.records if getattr(record, "event", None) == "application.operation.completed"
    ]
    assert response.status_code == 500
    assert len(records) == 1
    record = records[0]
    assert record.operation == "remember_memory"
    assert record.outcome == "failure"
    assert record.error_code == "internal_error"
    assert record.exc_info is not None

    formatter = logging.Formatter()
    rendered_records = tuple(formatter.format(record) for record in caplog.records)
    assert "forced persistence failure" in formatter.format(record)
    assert all(memory_content not in rendered for rendered in rendered_records)


def test_inference_spans_join_the_operation_trace_only_when_instrumented(monkeypatch, tmp_path) -> None:
    # Pydantic AI also resolves already-constructed models through `infer_model`, so pass those through.
    monkeypatch.setattr(
        "pydantic_ai.models.infer_model",
        lambda model, **_kwargs: (
            model if isinstance(model, Model) else TestModel(custom_output_text='{"candidates":[]}')
        ),
    )

    instrumented = _flush_memory_spans(tmp_path / "instrumented.db", instrumented=True)
    uninstrumented = _flush_memory_spans(tmp_path / "uninstrumented.db", instrumented=False)

    transport = next(span for span in instrumented if span.name == "HTTP flush_memory")
    application = next(span for span in instrumented if span.name == "powercontext flush_memory")
    flush = _only_child(instrumented, application, "memory.flush")
    invoke_agent = _only_child(instrumented, flush, "invoke_agent atomic_memory_extraction")
    chat = _only_child_with_prefix(instrumented, invoke_agent, "chat ")
    commit = _only_child(instrumented, flush, "memory.commit")

    assert application.parent is not None
    assert application.parent.span_id == transport.context.span_id
    assert _pop_prompt_attributes(_operation_attributes(flush), _MEMORY_EXTRACT_PROMPT_PREFIX) == {
        "powercontext.operation.name": "memory.flush",
        "powercontext.operation.unit": "stage",
        "powercontext.memory.flush.source_count": 1,
        "powercontext.operation.outcome": "success",
    }
    assert _operation_attributes(commit) == {
        "powercontext.operation.name": "memory.commit",
        "powercontext.operation.unit": "stage",
        "powercontext.memory.commit.memory_changed": False,
        "powercontext.memory.commit.artifact_revision_count": 0,
        "powercontext.operation.outcome": "success",
    }
    assert {span.context.trace_id for span in (transport, application, flush, invoke_agent, chat, commit)} == {
        transport.context.trace_id
    }
    assert not any(_is_inference_span(span) for span in uninstrumented)


def test_memory_write_stage_spans_are_bounded_and_nested(monkeypatch, tmp_path) -> None:
    private_source_content = "Private captured source sentinel."
    private_memory_content = "Keep write-path traces bounded."
    model_output = json.dumps({
        "candidates": [
            {
                "kind": "decision",
                "text": private_memory_content,
                "evidence_ids": ["source:1"],
                "description": "Explicit fixture memory",
            }
        ]
    })

    class MemoryModel(TestModel):
        def _request(self, messages, model_settings, model_request_parameters):
            model = copy(self)
            if (
                model_request_parameters.output_object is not None
                and "action" in model_request_parameters.output_object.json_schema.get("properties", {})
            ):
                model.custom_output_text = json.dumps({
                    "action": "create",
                    "compared_ids": [],
                    "content": {
                        "kind": "decision",
                        "text": private_memory_content,
                        "description": "Explicit fixture memory",
                    },
                    "evidence_ids": ["source:1"],
                    "reason": "Preserve the exact fixture Source.",
                })
            return TestModel._request(model, messages, model_settings, model_request_parameters)

    monkeypatch.setattr(
        "pydantic_ai.models.infer_model",
        lambda model, **_kwargs: model if isinstance(model, Model) else MemoryModel(custom_output_text=model_output),
    )
    monkeypatch.setattr(
        "pydantic_ai.embeddings.infer_embedding_model",
        lambda _model, **_kwargs: TestEmbeddingModel(dimensions=3),
    )
    monkeypatch.setattr(
        "powercontext.builtin.runtime.composition.SQLiteAtomicMemoryIndex",
        lambda _profile: _VectorMemoryIndex(),
    )

    exporter = InMemorySpanExporter()
    provider = TracerProvider(shutdown_on_exit=False)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'memory-write-tracing.db'}"),
            inference=InferenceConfig(
                generation_model="test",
                embedding_model="test",
                embedding_profile_id=_VECTOR_PROFILE.profile_id,
                embedding_dimension=_VECTOR_PROFILE.dimension,
            ),
            mcp=McpConfig(enabled=False),
        ),
        tracing=ServerTracing(provider, instrumented=True),
    )
    source_id = "private-source-id"

    with TestClient(app) as client:
        scope_id = _create_scope(client, title="Memory write trace", idempotency_key="memory-write-trace")
        captured = client.post(
            "/v1/sources/content",
            json={"scope_id": scope_id, "source_id": source_id, "content": private_source_content},
        )
        flushed = client.post("/v1/memory/flush", json={"scope_id": scope_id})
        no_op = client.post("/v1/memory/flush", json={"scope_id": scope_id})

    assert captured.status_code == 202
    assert flushed.status_code == 200
    assert flushed.json()["memory"] is None
    assert flushed.json()["processed_source_count"] == 1
    assert no_op.status_code == 200
    assert no_op.json()["processed_source_count"] == 0

    spans = list(exporter.get_finished_spans())
    capture_application = next(
        span
        for span in spans
        if span.name == "powercontext capture_content_source" and _children(spans, span, "memory.capture")
    )
    assert _only_child(spans, capture_application, "scope.lock")
    capture = _only_child(spans, capture_application, "memory.capture")
    assert _operation_attributes(capture) == {
        "powercontext.operation.name": "memory.capture",
        "powercontext.operation.unit": "stage",
        "powercontext.memory.capture.source_count": 1,
        "powercontext.operation.outcome": "success",
    }

    flush_applications = [span for span in spans if span.name == "powercontext flush_memory"]
    assert len(flush_applications) == 2
    flushes = [_only_child(spans, application, "memory.flush") for application in flush_applications]
    processed_flush = next(
        span for span in flushes if (span.attributes or {})["powercontext.operation.outcome"] == "success"
    )
    no_op_flush = next(span for span in flushes if (span.attributes or {})["powercontext.operation.outcome"] == "noop")
    processed_application = next(
        application
        for application in flush_applications
        if processed_flush.parent is not None and processed_flush.parent.span_id == application.context.span_id
    )
    assert _pop_prompt_attributes(_operation_attributes(processed_flush), _MEMORY_EXTRACT_PROMPT_PREFIX) == {
        "powercontext.operation.name": "memory.flush",
        "powercontext.operation.unit": "stage",
        "powercontext.memory.flush.source_count": 1,
        "powercontext.operation.outcome": "success",
    }
    invoke_agent = _only_child(spans, processed_flush, "invoke_agent atomic_memory_extraction")
    chat = _only_child_with_prefix(spans, invoke_agent, "chat ")
    embeddings = [
        span
        for span in spans
        if span.name.startswith("embeddings ")
        and span.parent is not None
        and span.parent.span_id == processed_flush.context.span_id
    ]
    assert len(embeddings) == 2
    assert all(span.name == "embeddings test" for span in embeddings)
    commit = _only_child(spans, processed_flush, "memory.commit")
    assert _operation_attributes(commit) == {
        "powercontext.operation.name": "memory.commit",
        "powercontext.operation.unit": "stage",
        "powercontext.memory.commit.memory_changed": True,
        "powercontext.memory.commit.artifact_revision_count": 1,
        "powercontext.operation.outcome": "success",
    }
    assert {
        span.context.trace_id
        for span in (processed_application, processed_flush, invoke_agent, chat, *embeddings, commit)
    } == {processed_application.context.trace_id}

    assert _pop_prompt_attributes(_operation_attributes(no_op_flush), _MEMORY_EXTRACT_PROMPT_PREFIX) == {
        "powercontext.operation.name": "memory.flush",
        "powercontext.operation.unit": "stage",
        "powercontext.memory.flush.source_count": 0,
        "powercontext.operation.outcome": "noop",
    }
    assert not _children(spans, no_op_flush, "invoke_agent atomic_memory_extraction")
    assert not [
        span
        for span in spans
        if span.name.startswith("embeddings ")
        and span.parent is not None
        and span.parent.span_id == no_op_flush.context.span_id
    ]
    assert not _children(spans, no_op_flush, "memory.commit")

    for span in spans:
        allowed_keys = _STAGE_ATTRIBUTE_KEYS.get(span.name)
        if allowed_keys is None:
            continue
        if span.name == "memory.flush":
            allowed_keys = allowed_keys | {
                prefix + key
                for prefix in (_MEMORY_EXTRACT_PROMPT_PREFIX, _MEMORY_RECONCILE_PROMPT_PREFIX)
                for key in _PROMPT_SELECTION_ATTRIBUTES
            }
        attributes = _operation_attributes(span)
        assert attributes.keys() <= allowed_keys
        assert all(isinstance(value, str | bool | int | float) for value in attributes.values())

    exported = _exported_span_data(spans)
    _assert_scope_identity_confined(spans, scope_id)
    assert source_id not in exported
    assert private_source_content not in exported
    assert private_memory_content not in exported
    assert "private extraction reason" not in exported


def test_memory_commit_failure_is_traced_and_rolls_back(tmp_path) -> None:
    database_path = tmp_path / "memory-commit-failure.db"
    exporter = InMemorySpanExporter()
    provider = TracerProvider(shutdown_on_exit=False)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    source_content = "Private Source content for a failed commit."
    memory_content = "Private Memory content for a failed commit."
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{database_path}"),
            mcp=McpConfig(enabled=False),
        ),
        candidate_pipeline=atomic_memory_pipeline(_FixedCandidatePipeline(memory_content)),
        tracing=ServerTracing(provider),
    )

    with TestClient(app, raise_server_exceptions=False) as client:
        scope_id = _create_scope(client, title="Commit failure trace", idempotency_key="commit-failure-trace")
        captured = client.post(
            "/v1/sources/content",
            json={"scope_id": scope_id, "source_id": "failed-commit-source", "content": source_content},
        )
        assert captured.status_code == 202
        with sqlite3.connect(database_path) as connection:
            connection.executescript("""
                CREATE TRIGGER reject_memory_insert
                BEFORE INSERT ON pc_artifact_heads
                WHEN NEW.family = 'atomic-memory'
                BEGIN
                    SELECT RAISE(ABORT, 'forced Memory commit failure');
                END;
            """)
        failed = client.post("/v1/memory/flush", json={"scope_id": scope_id})
        failed_spans = list(exporter.get_finished_spans())

        with sqlite3.connect(database_path) as connection:
            connection.execute("DROP TRIGGER reject_memory_insert")
        retried = client.post("/v1/memory/flush", json={"scope_id": scope_id})

    assert failed.status_code == 500
    failed_application = next(
        span
        for span in failed_spans
        if span.name == "powercontext flush_memory"
        and (span.attributes or {}).get("powercontext.operation.outcome") == "failure"
    )
    failed_flush = _only_child(failed_spans, failed_application, "memory.flush")
    failed_commit = _only_child(failed_spans, failed_flush, "memory.commit")
    assert _operation_attributes(failed_commit) == {
        "powercontext.operation.name": "memory.commit",
        "powercontext.operation.unit": "stage",
        "powercontext.memory.commit.memory_changed": True,
        "powercontext.memory.commit.artifact_revision_count": 1,
        "powercontext.operation.outcome": "failure",
        "error.type": "IntegrityError",
        "powercontext.error.category": "internal",
    }
    exported = _exported_span_data(failed_spans)
    assert source_content not in exported
    assert memory_content not in exported
    assert "forced Memory commit failure" not in exported

    assert retried.status_code == 200
    assert retried.json()["processed_source_count"] == 1
    assert retried.json()["memory"] is None


def test_process_memory_preserves_commit_tracing(tmp_path) -> None:
    from powercontext.builtin.runtime.composition import open_builtin_contexts
    from powercontext.builtin.sources import ContentCapture

    exporter = InMemorySpanExporter()
    provider = TracerProvider(shutdown_on_exit=False)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    scope_id = "project:process-memory-tracing"

    async def scenario() -> None:
        async with open_builtin_contexts(
            BuiltinConfig(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'process-memory.db'}")),
            candidate_pipeline=atomic_memory_pipeline(_EmptyCandidatePipeline()),
            tracing=ServerTracing(provider),
        ) as contexts:
            context = await contexts.get(scope_id)
            await context.sources.capture(ContentCapture(source_id="process-source", content="process evidence"))
            result = await contexts.process_memory(scope_id, 10)
            assert result.source_count == 1
            assert result.memory_ref is None

    asyncio.run(scenario())

    commits = [span for span in exporter.get_finished_spans() if span.name == "memory.commit"]
    assert len(commits) == 1
    assert _operation_attributes(commits[0]) == {
        "powercontext.operation.name": "memory.commit",
        "powercontext.operation.unit": "stage",
        "powercontext.memory.commit.memory_changed": False,
        "powercontext.memory.commit.artifact_revision_count": 0,
        "powercontext.operation.outcome": "success",
    }


def test_memory_read_stage_spans_are_bounded_and_nested(monkeypatch, tmp_path) -> None:
    # Resolve the configured test model without consulting the environment or a real provider.
    monkeypatch.setattr(
        "pydantic_ai.models.infer_model",
        lambda model, **_kwargs: (
            model if isinstance(model, Model) else TestModel(custom_output_text='{"selected_ranks":[99,1]}')
        ),
    )

    exporter = InMemorySpanExporter()
    provider = TracerProvider(shutdown_on_exit=False)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'memory-read-tracing.db'}"),
            runtime=RuntimeConfig(memory_rerank_enabled=True),
            inference=InferenceConfig(generation_model="test"),
            mcp=McpConfig(enabled=False),
        ),
        tracing=ServerTracing(provider, instrumented=True),
    )
    memory_content = "Private trace sentinel evidence."
    query = "private trace sentinel"
    no_match_query = "unmatched giraffe phrase"

    with TestClient(app) as client:
        scope_id = _create_scope(client, title="Memory trace", idempotency_key="memory-trace")
        empty_search_scope_id = _create_scope(
            client,
            title="Empty memory search",
            idempotency_key="empty-memory-search",
        )
        empty_context_scope_id = _create_scope(
            client,
            title="Empty context",
            idempotency_key="empty-context",
        )
        remembered = client.post(
            "/v1/memory/remember",
            json={
                "scope_id": scope_id,
                "kind": "fact",
                "text": memory_content,
                "description": "Explicit fixture memory",
            },
        )
        searched = client.post(
            "/v1/memory/search",
            json={"scope_id": scope_id, "query": query, "limit": 1, "mode": "fts"},
        )
        no_match = client.post(
            "/v1/memory/search",
            json={"scope_id": scope_id, "query": no_match_query, "limit": 1, "mode": "fts"},
        )
        no_memory = client.post(
            "/v1/memory/search",
            json={
                "scope_id": empty_search_scope_id,
                "query": query,
                "limit": 1,
                "mode": "fts",
            },
        )
        prepared = client.post(
            "/v1/context/prepare",
            json={"scope_id": scope_id, "query": query},
        )
        empty = client.post(
            "/v1/context/prepare",
            json={"scope_id": empty_context_scope_id, "query": query},
        )

    assert remembered.status_code == 200
    assert searched.status_code == 200
    assert searched.json()["hits"]
    assert no_match.status_code == 200
    assert no_match.json()["hits"] == []
    assert no_memory.status_code == 200
    assert no_memory.json()["hits"] == []
    assert prepared.status_code == 200
    assert prepared.json()["status"] == "ready"
    assert empty.status_code == 200
    assert empty.json()["status"] == "empty"

    spans = list(exporter.get_finished_spans())
    search_applications = [span for span in spans if span.name == "powercontext search_memory"]
    prepare_applications = [span for span in spans if span.name == "powercontext prepare_context"]
    assert len(search_applications) == 3
    assert len(prepare_applications) == 2

    search_application, no_match_application, no_memory_application = search_applications
    # Read-only searches never serialize on the scope write lock, so they emit no wait span.
    assert not _children(spans, search_application, "scope.lock")
    search = _only_child(spans, search_application, "memory.search")
    search_attributes = _operation_attributes(search)
    prompt_prefix = "powercontext.prompt.memory.rerank."
    prompt_attributes = {
        key.removeprefix(prompt_prefix): search_attributes.pop(key)
        for key in tuple(search_attributes)
        if key.startswith(prompt_prefix)
    }
    assert set(prompt_attributes) == {
        "selection",
        "version",
        "definition_version",
        "builtin_version",
        "compiled_digest",
        "demonstration_count",
    }
    assert prompt_attributes["selection"] == "built_in"
    assert prompt_attributes["version"] == prompt_attributes["builtin_version"]
    assert prompt_attributes["demonstration_count"] == 0
    assert len(str(prompt_attributes["compiled_digest"])) == 64
    assert search_attributes == {
        "powercontext.operation.name": "memory.search",
        "powercontext.operation.unit": "stage",
        "powercontext.memory.search.requested_mode": "text",
        "powercontext.memory.search.limit": 1,
        "powercontext.memory.search.mode": "text",
        "powercontext.memory.search.result_count": 1,
        "powercontext.memory.search.embedding_calls": 0,
        "powercontext.memory.search.generation_calls": 1,
        "powercontext.operation.outcome": "success",
    }
    rerank = _only_child(spans, search, "memory.rerank")
    assert _operation_attributes(rerank) == {
        "powercontext.operation.name": "memory.rerank",
        "powercontext.operation.unit": "stage",
        "powercontext.memory.rerank.candidate_count": 1,
        "powercontext.memory.rerank.limit": 1,
        "powercontext.memory.rerank.selected_count": 1,
        "powercontext.memory.rerank.discarded_rank_count": 1,
        "powercontext.memory.rerank.used_fallback": False,
        "powercontext.operation.outcome": "success",
    }
    invoke_agent = _only_child(spans, rerank, "invoke_agent memory_rerank")
    chat = _only_child_with_prefix(spans, invoke_agent, "chat ")
    assert {span.context.trace_id for span in (search_application, search, rerank, invoke_agent, chat)} == {
        search_application.context.trace_id
    }

    no_match_search = _only_child(spans, no_match_application, "memory.search")
    assert (no_match_search.attributes or {})["powercontext.memory.search.mode"] == "text"
    assert not _children(spans, no_match_search, "memory.rerank")
    no_memory_search = _only_child(spans, no_memory_application, "memory.search")
    assert (no_memory_search.attributes or {})["powercontext.memory.search.mode"] == "text"
    assert not _children(spans, no_memory_search, "memory.rerank")

    prepared_by_result_count = {
        (_only_child(spans, application, "memory.search").attributes or {})[
            "powercontext.memory.search.result_count"
        ]: application
        for application in prepare_applications
    }
    ready_application = prepared_by_result_count[1]
    empty_application = prepared_by_result_count[0]
    ready_memory = _only_child(spans, ready_application, "memory.search")
    assert (ready_memory.attributes or {})["powercontext.memory.search.result_count"] == 1
    assert _only_child(spans, ready_memory, "memory.rerank")
    ready_experience = _only_child(spans, ready_application, "experience.search")
    assert (ready_experience.attributes or {})["powercontext.experience.search.configured"] is True
    assert (ready_experience.attributes or {})["powercontext.experience.search.result_count"] == 0
    ready_topic = _only_child(spans, ready_application, "topic_memory.search")
    assert (ready_topic.attributes or {})["powercontext.topic_memory.search.result_count"] == 0
    ready_context = _only_child(spans, ready_application, "context.build")
    assert (ready_context.attributes or {})["powercontext.context.build.memory_candidate_count"] == 1
    assert (ready_context.attributes or {})["powercontext.context.build.topic_memory_candidate_count"] == 0
    assert (ready_context.attributes or {})["powercontext.context.build.experience_candidate_count"] == 0
    assert (ready_context.attributes or {})["powercontext.context.build.profile_candidate_count"] == 0
    assert (ready_context.attributes or {})["powercontext.context.build.selected_count"] == 1
    assert (ready_context.attributes or {})["powercontext.context.build.status"] == "ready"
    ready_content_bytes = (ready_context.attributes or {})["powercontext.context.build.content_bytes"]
    assert isinstance(ready_content_bytes, int)
    assert ready_content_bytes > 0

    empty_memory = _only_child(spans, empty_application, "memory.search")
    empty_memory_attributes = _operation_attributes(empty_memory)
    assert empty_memory_attributes["powercontext.memory.search.result_count"] == 0
    assert empty_memory_attributes["powercontext.memory.search.mode"] == "text"
    assert not _children(spans, empty_memory, "memory.rerank")
    empty_experience = _only_child(spans, empty_application, "experience.search")
    assert (empty_experience.attributes or {})["powercontext.experience.search.result_count"] == 0
    empty_topic = _only_child(spans, empty_application, "topic_memory.search")
    assert (empty_topic.attributes or {})["powercontext.topic_memory.search.result_count"] == 0
    empty_context = _only_child(spans, empty_application, "context.build")
    assert (empty_context.attributes or {})["powercontext.context.build.selected_count"] == 0
    assert (empty_context.attributes or {})["powercontext.context.build.status"] == "empty"
    assert (empty_context.attributes or {})["powercontext.context.build.content_bytes"] == 0

    for context in (ready_context, empty_context):
        attributes = _operation_attributes(context)
        assert attributes["powercontext.context.build.code_candidate_count"] == 0
        assert attributes["powercontext.context.build.code_selected_count"] == 0
        assert attributes["powercontext.context.build.code_injected_count"] == 0
        assert attributes["powercontext.context.build.code_omitted_count"] == 0

    for span in spans:
        allowed_keys = _STAGE_ATTRIBUTE_KEYS.get(span.name)
        if allowed_keys is None:
            continue
        if span.name == "memory.search":
            allowed_keys = allowed_keys | {prompt_prefix + key for key in prompt_attributes}
        attributes = _operation_attributes(span)
        assert attributes.keys() <= allowed_keys
        assert all(isinstance(value, str | bool | int | float) for value in attributes.values())

    exported = _exported_span_data(spans)
    _assert_scope_identity_confined(spans, scope_id)
    _assert_scope_identity_confined(spans, empty_context_scope_id)
    _assert_scope_identity_confined(spans, empty_search_scope_id)
    assert memory_content not in exported
    assert query not in exported
    assert no_match_query not in exported


def test_scope_lock_stage_span_reports_contention_and_closes_at_acquisition(monkeypatch, tmp_path) -> None:
    exporter = InMemorySpanExporter()
    provider = TracerProvider(sampler=ALWAYS_ON, shutdown_on_exit=False)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    scope_id = ""
    memory_content = "Private lock sentinel evidence."

    async def scenario() -> None:
        nonlocal scope_id
        async with open_builtin_runtime(
            BuiltinConfig(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'scope-lock.db'}")),
            tracing=ServerTracing(provider),
        ) as runtime:
            assert runtime.scopes is not None
            scope = await runtime.scopes.create(
                ScopeDraft(title="Private lock", summary="Lock observability", idempotency_key="private-lock")
            )
            scope_id = scope.scope_id
            sources = runtime.sources.for_scope(scope_id)
            await sources.capture(CaptureSource(source_id="first", content=memory_content, metadata={}))

            async with runtime._scope_operation(scope_id):
                lock = runtime._lock(scope_id)
                await lock.acquire()
                acquisition_started = asyncio.Event()
                acquire = lock.acquire

                async def observe_acquire() -> bool:
                    acquisition_started.set()
                    return await acquire()

                with monkeypatch.context() as patch:
                    patch.setattr(lock, "acquire", observe_acquire)
                    contending = asyncio.create_task(
                        sources.capture(CaptureSource(source_id="second", content="Second fact.", metadata={}))
                    )
                    try:
                        # Scope/context preparation can await before the write reaches this lock.
                        await asyncio.wait_for(acquisition_started.wait(), timeout=10)
                        assert not contending.done()
                    finally:
                        lock.release()
                        await asyncio.wait_for(contending, timeout=10)

            with pytest.raises(SourceConflictError):
                await sources.capture(CaptureSource(source_id="first", content="Conflicting fact.", metadata={}))
            assert not lock.locked()
            await sources.capture(CaptureSource(source_id="third", content="Third fact.", metadata={}))

    asyncio.run(scenario())

    spans = list(exporter.get_finished_spans())
    assert [
        (span.attributes or {})["powercontext.scope.lock.contended"] for span in spans if span.name == "scope.lock"
    ] == [False, True, False, False]
    # Every wait span succeeds, including the conflicting write's: the span closes before the critical section runs.
    for span in spans:
        if span.name == "scope.lock":
            assert (span.attributes or {}).get("powercontext.operation.outcome") == "success"
        allowed_keys = _STAGE_ATTRIBUTE_KEYS.get(span.name)
        if (span.attributes or {}).get("powercontext.operation.outcome") == "failure":
            allowed_keys = (
                None if allowed_keys is None else allowed_keys | {"error.type", "powercontext.error.category"}
            )
        assert allowed_keys is None or _operation_attributes(span).keys() <= allowed_keys
    exported = _exported_span_data(spans)
    _assert_scope_identity_confined(spans, scope_id)
    assert memory_content not in exported


def test_scope_lock_is_released_when_stage_teardown_fails(tmp_path) -> None:
    async def scenario() -> bool:
        async with open_builtin_runtime(
            BuiltinConfig(database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'broken-tracing.db'}")),
            tracing=_ScopeLockTeardownFailingTracing(),
        ) as runtime:
            assert runtime.scopes is not None
            scope = await runtime.scopes.create(
                ScopeDraft(title="Broken tracing", summary="Lock teardown", idempotency_key="broken-tracing")
            )
            scope_id = scope.scope_id
            async with runtime._scope_operation(scope_id):
                lock = runtime._lock(scope_id)
                with pytest.raises(_StageTeardownError):
                    await runtime.sources.for_scope(scope_id).capture(
                        CaptureSource(source_id="guarded", content="Guarded fact.", metadata={})
                    )
                return lock.locked()

    assert asyncio.run(scenario()) is False


class _EmptyCandidatePipeline:
    """Advance the Source cursor without producing a memory."""

    async def generate(self, request: AtomicMemoryExtractionInput, /):
        return GenerationResult(output=AtomicMemoryExtractionOutput())


class _FixedCandidatePipeline:
    def __init__(self, text: str) -> None:
        self._text = text

    async def generate(self, request: AtomicMemoryExtractionInput, /):
        return GenerationResult(
            output=AtomicMemoryExtractionOutput(
                candidates=(
                    AtomicMemoryCandidate(
                        kind="fact",
                        text=self._text,
                        evidence_ids=tuple(item.evidence_id for item in request.evidence),
                        description="Extracted fixture fact",
                    ),
                )
            )
        )


class _EmptyExperiencePipeline:
    """Produce no Experience candidates so a scheduled incubation advances the cursor without a model."""

    async def incubate(self, sources: tuple[object, ...], /) -> tuple[()]:
        del sources
        return ()


def _traced_family_worker(
    spec: FamilyWorkerSpec, assignment: ArtifactProcessingWorkAssignment, /
) -> ArtifactProcessingWorkerCompletion:
    """Rebuild deterministic processors inside a real spawn child."""
    from powercontext.builtin.runtime.composition import open_builtin_contexts

    async def run() -> ArtifactProcessingWorkerCompletion:
        async with (
            open_builtin_contexts(
                spec.config,
                candidate_pipeline=atomic_memory_pipeline(_EmptyCandidatePipeline()),
                experience_pipeline=_EmptyExperiencePipeline(),
                _topic_memory_worker=True,
            ) as contexts,
            open_worker_security(spec.worker_security, contexts.database) as security,
        ):
            return await process_family_invocation(contexts, assignment, config=spec.config, security=security)

    return asyncio.run(run())


def _unacknowledged_worker(
    spec: FamilyWorkerSpec, assignment: ArtifactProcessingWorkAssignment, /
) -> ArtifactProcessingWorkerCompletion:
    del spec, assignment
    return ArtifactProcessingWorkerCompletion()


def _failed_worker(
    spec: FamilyWorkerSpec, assignment: ArtifactProcessingWorkAssignment, /
) -> ArtifactProcessingWorkerCompletion:
    del spec, assignment
    raise RuntimeError("private child failure evidence")  # noqa: TRY003


def _protocol_acknowledging_worker(
    config: BuiltinConfig, assignment: ArtifactProcessingWorkAssignment, /
) -> ArtifactProcessingWorkerCompletion:
    """Exercise the Family-neutral control protocol, without simulating domain work."""
    from powercontext.builtin.runtime.composition import open_builtin_contexts
    from powercontext.builtin.runtime.processing_execution import ScopeInvocation

    async def run() -> ArtifactProcessingWorkerCompletion:
        async with (
            open_builtin_contexts(config, _topic_memory_worker=True) as contexts,
            contexts.database.transaction() as connection,
        ):
            invocation = ScopeInvocation(assignment)
            await invocation.start(connection)
            await invocation.complete(connection, remaining_work=False)
        return ArtifactProcessingWorkerCompletion()

    return asyncio.run(run())


@pytest.mark.parametrize("family", ["topic-memory", "profile"])
def test_scope_worker_lifecycle_trace_is_family_neutral_and_detaches_ambient_http(tmp_path, family) -> None:
    exporter = InMemorySpanExporter()
    provider = TracerProvider(shutdown_on_exit=False)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    config = BuiltinConfig(
        database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'protocol-tracing.db'}"),
        runtime=RuntimeConfig.model_validate({"artifact_processing_families": (family,)}),
    )
    binding = ArtifactProcessingBinding(
        f"{family}-source-window",
        family,
        SpawnArtifactProcessingWorkerLauncher(partial(_protocol_acknowledging_worker, config)),
        automatic_processing_interval=timedelta(seconds=0.02),
    )
    content = "private source excluded from protocol traces"

    async def run() -> tuple[str, ReadableSpan]:
        # Starting the controller under an ambient HTTP span catches accidental
        # context inheritance by its async scheduling task and child stages.
        from powercontext._logging import log_context

        with (
            log_context({"scope": "unrelated-caller-scope"}),
            provider.get_tracer(__name__).start_as_current_span("HTTP capture"),
        ):
            async with open_builtin_runtime(
                config, artifact_processing_bindings=(binding,), tracing=ServerTracing(provider)
            ) as runtime:
                assert runtime.scopes is not None
                scope = await runtime.scopes.create(
                    ScopeDraft(title="Trace", summary="Protocol trace", idempotency_key="protocol-trace")
                )
                await runtime.records.for_scope(scope.scope_id).create_source("content", content)
                root = await asyncio.to_thread(
                    _wait_for_named_span,
                    exporter,
                    "artifact_processing.worker",
                    outcome="success",
                    timeout=_WORKER_LIFECYCLE_TIMEOUT_SECONDS,
                )
                return scope.scope_id, root

    scope_id, root = asyncio.run(run())
    spans = list(exporter.get_finished_spans())
    assert (root.attributes or {})["powercontext.artifact_processing.family"] == family
    assert (root.attributes or {})["powercontext.scope.id"] == scope_id
    for stage_name in ("start", "wait", "acknowledge"):
        stage = _only_child(spans, root, f"artifact_processing.worker.{stage_name}")
        _assert_scheduled_background_trace(root, stage, spans, scope_id=scope_id, content=content)


@pytest.mark.parametrize("family", ["memory", "experience"])
def test_scheduled_family_worker_starts_an_independent_trace_root(monkeypatch, tmp_path, family) -> None:
    monkeypatch.setattr("powercontext.builtin.runtime.composition.run_family_worker", _traced_family_worker)
    exporter = InMemorySpanExporter()
    provider = TracerProvider(shutdown_on_exit=False)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'scheduled-tracing.db'}"),
            runtime=RuntimeConfig.model_validate({
                "artifact_processing_families": (family,),
                f"{family}_schedule_seconds": 0.02,
            }),
            inference=InferenceConfig(generation_model="test"),
            mcp=McpConfig(enabled=False),
        ),
        tracing=ServerTracing(provider),
    )
    content = "private scheduled evidence"

    with TestClient(app) as client:
        scope_id = _get_default_scope_id(client)
        captured = client.post(
            "/v1/sources/content",
            json={"scope_id": scope_id, "source_id": "task-1", "content": content},
        )
        assert captured.status_code == 202
        root = _wait_for_named_span(
            exporter, "artifact_processing.worker", outcome="success", timeout=_WORKER_LIFECYCLE_TIMEOUT_SECONDS
        )
        spans = list(exporter.get_finished_spans())
        assert (root.attributes or {})["powercontext.artifact_processing.family"] == family
        for stage_name in ("start", "wait", "acknowledge"):
            stage = _only_child(spans, root, f"artifact_processing.worker.{stage_name}")
            _assert_scheduled_background_trace(root, stage, spans, scope_id=scope_id, content=content)
            assert (stage.attributes or {})["powercontext.artifact_processing.family"] == family


@pytest.mark.parametrize("failure", ["missing_durable_acknowledgement", "worker_failed", "timeout"])
def test_scheduled_worker_failure_trace_requires_acknowledgement_and_excludes_payloads(
    monkeypatch, tmp_path, failure
) -> None:
    monkeypatch.setattr(
        "powercontext.builtin.runtime.composition.run_family_worker",
        _failed_worker if failure == "worker_failed" else _unacknowledged_worker,
    )
    exporter = InMemorySpanExporter()
    provider = TracerProvider(shutdown_on_exit=False)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'failed-worker-tracing.db'}"),
            runtime=RuntimeConfig(
                artifact_processing_families=("memory",),
                memory_schedule_seconds=0.02,
                memory_worker_timeout_seconds=0.01 if failure == "timeout" else _WORKER_LIFECYCLE_TIMEOUT_SECONDS,
            ),
            inference=InferenceConfig(generation_model="test"),
            mcp=McpConfig(enabled=False),
        ),
        tracing=ServerTracing(provider),
    )
    content = "private child failure evidence"

    with TestClient(app) as client:
        scope_id = _get_default_scope_id(client)
        captured = client.post(
            "/v1/sources/content",
            json={"scope_id": scope_id, "source_id": "task-1", "content": content},
        )
        assert captured.status_code == 202
        root = _wait_for_named_span(
            exporter, "artifact_processing.worker", outcome="failure", timeout=_WORKER_LIFECYCLE_TIMEOUT_SECONDS
        )
        spans = list(exporter.get_finished_spans())
        assert root.parent is None
        assert (root.attributes or {})["powercontext.artifact_processing.failure"] == failure
        assert root.status.status_code.name == "ERROR"
        assert not any(
            span.name == "artifact_processing.worker"
            and (span.attributes or {}).get("powercontext.operation.outcome") == "success"
            for span in spans
        )
        for span in spans:
            if span.name.startswith("artifact_processing.worker"):
                _assert_stage_attribute_keys(span)
        exported = _exported_span_data(spans)
        _assert_scope_identity_confined(spans, scope_id)
        assert content not in exported


def test_vector_search_exports_embedding_under_memory_search_without_recording_text(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(
        "pydantic_ai.embeddings.infer_embedding_model",
        lambda _model, **_kwargs: TestEmbeddingModel(dimensions=3),
    )
    monkeypatch.setattr(
        "powercontext.builtin.runtime.composition.SQLiteAtomicMemoryIndex",
        lambda _profile: _VectorMemoryIndex(),
    )

    exporter = InMemorySpanExporter()
    provider = TracerProvider(shutdown_on_exit=False)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'vector-tracing.db'}"),
            inference=InferenceConfig(
                embedding_model="test",
                embedding_profile_id=_VECTOR_PROFILE.profile_id,
                embedding_dimension=_VECTOR_PROFILE.dimension,
            ),
            mcp=McpConfig(enabled=False),
        ),
        tracing=ServerTracing(provider, instrumented=True),
    )
    memory_content = "Private vector memory sentinel."
    private_text = "private embedding sentinel"

    with TestClient(app) as client:
        scope_id = _get_default_scope_id(client)
        remembered = client.post(
            "/v1/memory/remember",
            json={
                "scope_id": scope_id,
                "kind": "fact",
                "text": memory_content,
                "description": "Explicit fixture memory",
            },
        )
        searched = client.post(
            "/v1/memory/search",
            json={"scope_id": scope_id, "query": private_text, "limit": 1, "mode": "vector"},
        )

    assert remembered.status_code == 200
    assert searched.status_code == 200
    assert searched.json()["mode"] == "vector"
    assert searched.json()["hits"] == []

    spans = list(exporter.get_finished_spans())
    applications = [span for span in spans if span.name == "powercontext search_memory"]
    assert len(applications) == 1
    application = applications[0]
    search = _only_child(spans, application, "memory.search")
    embedding = _only_child_with_prefix(spans, search, "embeddings ")
    assert _operation_attributes(search) == {
        "powercontext.operation.name": "memory.search",
        "powercontext.operation.unit": "stage",
        "powercontext.memory.search.requested_mode": "vector",
        "powercontext.memory.search.limit": 1,
        "powercontext.memory.search.mode": "vector",
        "powercontext.memory.search.result_count": 0,
        "powercontext.memory.search.embedding_calls": 1,
        "powercontext.memory.search.generation_calls": 0,
        "powercontext.operation.outcome": "success",
    }
    assert embedding.context.trace_id == application.context.trace_id
    assert not any(_is_inference_span(span) and span.parent is None for span in spans)
    exported = _exported_span_data(spans)
    _assert_scope_identity_confined(spans, scope_id)
    assert memory_content not in exported
    assert private_text not in exported


def test_injected_always_on_embedding_skips_readiness_but_traces_vector_search(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(
        "powercontext.builtin.runtime.composition.SQLiteAtomicMemoryIndex",
        _VectorMemoryIndex,
    )

    exporter = InMemorySpanExporter()
    provider = TracerProvider(sampler=ALWAYS_ON, shutdown_on_exit=False)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracing = ServerTracing(provider, instrumented=True)
    embedding_model = PydanticAIEmbeddingModel(
        embedder=Embedder(
            TestEmbeddingModel(dimensions=3),
            instrument=InstrumentationSettings(tracer_provider=provider),
        ),
        profile=_VECTOR_PROFILE,
    )

    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'readiness-tracing.db'}"),
            mcp=McpConfig(enabled=False),
        ),
        embedding_model=embedding_model,
        tracing=tracing,
    )
    with TestClient(app) as client:
        readiness = client.get("/health/ready")
        readiness_spans = list(exporter.get_finished_spans())
        assert not [span for span in readiness_spans if span.parent is None]
        assert not any(_is_inference_span(span) for span in readiness_spans)

        scope_id = _get_default_scope_id(client)
        remembered = client.post(
            "/v1/memory/remember",
            json={
                "scope_id": scope_id,
                "kind": "fact",
                "text": "Private injected vector memory.",
                "description": "Explicit fixture memory",
            },
        )
        exporter.clear()
        searched = client.post(
            "/v1/memory/search",
            json={"scope_id": scope_id, "query": "private injected query", "limit": 1, "mode": "vector"},
        )

    assert readiness.status_code == 200
    assert readiness.json()["checks"]["inference.embedding"] == "ready"
    assert remembered.status_code == 200
    assert searched.status_code == 200
    assert searched.json()["mode"] == "vector"
    spans = list(exporter.get_finished_spans())
    application = next(span for span in spans if span.name == "powercontext search_memory")
    search = _only_child(spans, application, "memory.search")
    embedding = _only_child_with_prefix(spans, search, "embeddings ")
    assert [span for span in spans if _is_inference_span(span)] == [embedding]


def _flush_memory_spans(database_path: Path, *, instrumented: bool) -> list[ReadableSpan]:
    exporter = InMemorySpanExporter()
    provider = TracerProvider(shutdown_on_exit=False)
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    app = create_server_app(
        settings=ServerSettings(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{database_path}"),
            inference=InferenceConfig(generation_model="test"),
            mcp=McpConfig(enabled=False),
        ),
        tracing=ServerTracing(provider, instrumented=instrumented),
    )
    with TestClient(app) as client:
        scope_id = _get_default_scope_id(client)
        captured = client.post(
            "/v1/sources/content",
            json={"scope_id": scope_id, "source_id": "task-1", "content": "bounded evidence"},
        )
        assert captured.status_code == 202
        flushed = client.post("/v1/memory/flush", json={"scope_id": scope_id})
        assert flushed.status_code == 200

    return list(exporter.get_finished_spans())


def _get_default_scope_id(client: TestClient) -> str:
    response = client.get("/v1/scopes/default")
    assert response.status_code == 200
    return response.json()["scope_id"]


def _create_scope(client: TestClient, *, title: str, idempotency_key: str) -> str:
    response = client.post(
        "/v1/scopes",
        json={
            "title": title,
            "summary": "Observability acceptance test scope",
            "idempotency_key": idempotency_key,
        },
    )
    assert response.status_code == 201
    return response.json()["scope_id"]


_MEMORY_EXTRACT_PROMPT_PREFIX = "powercontext.prompt.atomic_memory.extract."
_MEMORY_RECONCILE_PROMPT_PREFIX = "powercontext.prompt.atomic_memory.reconcile."
_PROMPT_SELECTION_ATTRIBUTES = (
    "selection",
    "version",
    "definition_version",
    "builtin_version",
    "compiled_digest",
    "demonstration_count",
)


def _pop_prompt_attributes(attributes: dict[str, object], prefix: str, /) -> dict[str, object]:
    """Remove one span's prompt-selection attributes so the remainder compares exactly.

    The span carries either all six bounded prompt attributes or none; rejecting any other name keeps
    prompt metadata from smuggling unbounded values onto the stage span.
    """

    prefixes = (prefix, _MEMORY_RECONCILE_PROMPT_PREFIX) if prefix == _MEMORY_EXTRACT_PROMPT_PREFIX else (prefix,)
    for selected in prefixes:
        prompt_names = {key.removeprefix(selected) for key in attributes if key.startswith(selected)}
        assert prompt_names == set() or prompt_names == set(_PROMPT_SELECTION_ATTRIBUTES)
        for key in [key for key in attributes if key.startswith(selected)]:
            del attributes[key]
    return attributes


def _is_inference_span(span: ReadableSpan) -> bool:
    return span.instrumentation_scope is not None and span.instrumentation_scope.name == "pydantic-ai"


def _children(spans: list[ReadableSpan], parent: ReadableSpan, name: str) -> list[ReadableSpan]:
    return [
        span
        for span in spans
        if span.name == name and span.parent is not None and span.parent.span_id == parent.context.span_id
    ]


def _wait_for_named_span(
    exporter: InMemorySpanExporter,
    name: str,
    *,
    outcome: str,
    timeout: float = 3,
) -> ReadableSpan:
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        for span in exporter.get_finished_spans():
            if span.name == name and (span.attributes or {}).get("powercontext.operation.outcome") == outcome:
                return span
        sleep(0.02)
    raise AssertionError(f"{name} span was not exported")  # noqa: TRY003


def _assert_stage_attribute_keys(span: ReadableSpan) -> None:
    allowed_keys = _STAGE_ATTRIBUTE_KEYS[span.name]
    attributes = _operation_attributes(span)
    assert attributes.keys() <= allowed_keys | {"powercontext.error.category"}
    if "powercontext.error.category" in attributes:
        assert attributes["powercontext.error.category"] in {"internal", "timeout", "cancelled"}
    assert all(isinstance(value, str | bool | int | float) for value in attributes.values())


def _assert_scheduled_background_trace(
    root: ReadableSpan,
    stage: ReadableSpan,
    spans: list[ReadableSpan],
    *,
    scope_id: str,
    content: str,
) -> None:
    assert root.parent is None
    assert stage.parent is not None and stage.parent.span_id == root.context.span_id
    assert (root.attributes or {})["powercontext.operation.unit"] == "background"
    assert (root.attributes or {})["powercontext.operation.outcome"] == "success"
    assert (stage.attributes or {})["powercontext.operation.unit"] == "stage"
    _assert_stage_attribute_keys(root)
    _assert_stage_attribute_keys(stage)
    http_trace_ids = {span.context.trace_id for span in spans if span.name.startswith("HTTP ")}
    assert root.context.trace_id not in http_trace_ids
    exported = _exported_span_data(spans)
    _assert_scope_identity_confined(spans, scope_id)
    assert content not in exported


def _only_child(spans: list[ReadableSpan], parent: ReadableSpan, name: str) -> ReadableSpan:
    children = _children(spans, parent, name)
    assert len(children) == 1
    return children[0]


def _only_child_with_prefix(spans: list[ReadableSpan], parent: ReadableSpan, prefix: str) -> ReadableSpan:
    children = [
        span
        for span in spans
        if span.name.startswith(prefix) and span.parent is not None and span.parent.span_id == parent.context.span_id
    ]
    assert len(children) == 1
    return children[0]


def _exported_span_data(spans: list[ReadableSpan]) -> str:
    return json.dumps(
        [
            {
                "name": span.name,
                "attributes": dict(span.attributes or {}),
                "events": [{"name": event.name, "attributes": dict(event.attributes or {})} for event in span.events],
                "status": {
                    "code": str(span.status.status_code),
                    "description": span.status.description,
                },
            }
            for span in spans
        ],
        default=str,
    )


def _operation_attributes(span: ReadableSpan) -> dict[str, object]:
    """Check stage contracts separately from the explicitly supported Scope identity fields."""
    values: dict[str, object] = dict(span.attributes or {})
    scope = values.pop("powercontext.scope.id", None)
    scopes = values.pop("powercontext.scope.ids", None)
    assert scope is None or isinstance(scope, str)
    assert scopes is None or (isinstance(scopes, tuple) and all(isinstance(item, str) for item in scopes))
    return values


def _assert_scope_identity_confined(spans: Sequence[ReadableSpan], scope_id: str) -> None:
    """The requested identifier exception does not permit IDs in names, events, statuses or arbitrary attributes."""
    for span in spans:
        other = {
            "name": span.name,
            "attributes": _operation_attributes(span),
            "events": [{"name": event.name, "attributes": dict(event.attributes or {})} for event in span.events],
            "status": span.status.description,
        }
        assert scope_id not in json.dumps(other, default=str)
