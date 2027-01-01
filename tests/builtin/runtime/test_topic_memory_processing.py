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
import pickle
import threading
from collections import deque
from contextlib import nullcontext
from datetime import UTC, datetime
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Generic, TypeVar, cast

import pytest
from pydantic import AnyHttpUrl, BaseModel, SecretStr
from sqlalchemy import event, select
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError

from powercontext.artifacts import ArtifactRef
from powercontext.builtin.artifacts.memory import EmbeddingProfile
from powercontext.builtin.artifacts.prompt import PromptContent, PromptRegistry, SystemPromptEntry
from powercontext.builtin.artifacts.prompt.builtin import builtin_prompt_definitions
from powercontext.builtin.artifacts.search import analyze_text
from powercontext.builtin.artifacts.skill import ExternalSkillRegistration, ExternalSkillSnapshot, SkillPackageRef
from powercontext.builtin.artifacts.topic_memory import (
    MAX_TOPIC_MEMORY_QUERY_LENGTH,
    MAX_TOPIC_MEMORY_QUERY_TERMS,
    TOPIC_MEMORY_SOURCE_WINDOW_BINDING,
    PublishedTopicMemory,
    TopicMemory,
    TopicMemoryContent,
    TopicMemoryDraft,
    TopicMemoryProjectionError,
    TopicMemorySearchHit,
    TopicMemorySearchResult,
    prepare_topic_memory_projection,
)
from powercontext.builtin.artifacts.topic_memory.generation import (
    TOPIC_MEMORY_PROBE_INSTRUCTIONS,
    TOPIC_MEMORY_RECONCILE_INSTRUCTIONS,
    TopicMemoryEvidence,
    TopicMemoryEvolveInput,
    TopicMemoryEvolveOutput,
    TopicMemoryGenerationError,
    TopicMemoryGlobalOutput,
    TopicMemoryHistoricalPreview,
    TopicMemoryHistoricalSlot,
    TopicMemoryPlanCorrectionError,
    TopicMemoryPlanItem,
    TopicMemoryPlannerInput,
    TopicMemoryPlannerOutput,
    TopicMemoryProbe,
    TopicMemoryProbeCandidates,
    TopicMemoryProbeInput,
    TopicMemoryProbeOutput,
    TopicMemoryProposal,
    TopicMemoryReconcileBindingError,
    TopicMemoryReconcileInput,
    TopicMemoryReconcileOutput,
    TopicMemoryReconcileOverflowError,
    TopicMemoryTemporaryInput,
    TopicMemoryTemporaryOutput,
    topic_memory_stage_fixed_prompt,
    validate_retryable_output,
)
from powercontext.builtin.inference import (
    EmbeddingModel,
    EmbeddingResult,
    GenerationResult,
    InferenceUsage,
    InvalidInferenceOutputError,
    TokenEstimator,
    character_token_estimator,
)
from powercontext.builtin.inference.usage import UsageReportingEmbeddingModel, UsageReportingStructuredGenerator
from powercontext.builtin.persistence.artifacts import RepositoryArtifactDraft
from powercontext.builtin.persistence.cursors import SourceCursorRepository
from powercontext.builtin.persistence.processing import ArtifactProcessingPendingRepository
from powercontext.builtin.persistence.processing_intents import ArtifactProcessingIntentRepository
from powercontext.builtin.persistence.sources import SourceRepository
from powercontext.builtin.persistence.sqlite import SQLiteConfig, SQLiteProfile
from powercontext.builtin.persistence.sqlite.topic_memory_index import (
    SQLiteTopicMemoryFTSIndex,
    SQLiteTopicMemoryVectorIndex,
)
from powercontext.builtin.persistence.tables import (
    BUILTIN_TABLES,
    TOPIC_MEMORY_RETRIEVAL_SHAPE_TABLE,
    TOPIC_MEMORY_WORK_BUDGETS_TABLE,
)
from powercontext.builtin.persistence.topic_memory import TopicMemoryRepository
from powercontext.builtin.persistence.topic_memory_budget import (
    MAX_TOPIC_MEMORY_WORK_ATTEMPTS,
    exhausted_reason,
)
from powercontext.builtin.persistence.topic_memory_index import (
    CompositeTopicMemoryIndex,
    topic_memory_embedding_profile_fingerprint,
)
from powercontext.builtin.processing_diagnostics import (
    ProcessingFailureReason,
    ProcessingStage,
    classify_processing_error,
)
from powercontext.builtin.runtime.artifact_processing import (
    ArtifactProcessingBinding,
    ArtifactProcessingSupervisor,
    ArtifactProcessingWorkerCompletion,
    ArtifactProcessingWorkerOutcome,
    SpawnArtifactProcessingWorkerLauncher,
)
from powercontext.builtin.runtime.composition import (
    BuiltinConfigurationError,
    _artifact_processing_bindings,
    open_builtin_contexts,
    open_builtin_runtime,
)
from powercontext.builtin.runtime.config import BuiltinConfig, InferenceConfig, RuntimeConfig
from powercontext.builtin.runtime.processing_contracts import ArtifactProcessingWorkAssignment as ScopeAssignment
from powercontext.builtin.runtime.processing_execution import bounded_map
from powercontext.builtin.runtime.topic_memory_processing import (
    ArtifactProcessingWaveKind,
    PreparedTopicMemoryOperation,
    TopicMemoryAtomicPublisher,
    TopicMemoryProcessor,
    TopicMemoryStageSet,
    TopicMemoryWindowSelector,
    TopicMemoryWorkerSpec,
    run_topic_memory_worker,
)
from powercontext.builtin.runtime.topic_memory_processing import (
    TopicMemoryWindowAssignment as ArtifactProcessingWorkAssignment,
)
from powercontext.builtin.runtime.topic_memory_scope import TopicMemoryScopeProcessor
from powercontext.builtin.sources import (
    CONTENT_SOURCE_ADAPTER,
    EXTERNAL_SKILL_SNAPSHOT_SOURCE_ADAPTER,
    SKILL_PACKAGE_UPLOAD_SOURCE_ADAPTER,
    SKILL_USAGE_SOURCE_ADAPTER,
    ContentCapture,
    ContentSource,
    ContentSourceInternal,
    ContentSourceTarget,
    ExternalSkillImportMode,
    ExternalSkillSnapshotCapture,
    SkillPackageUploadCapture,
    SkillUsageCapture,
    SourceCursor,
)
from powercontext.builtin.statistics import ModelUsagePurpose
from powercontext.errors import RevisionConflictError
from powercontext.sources import SourceMaterialization
from tests.builtin.persistence.contract import SOURCE_ADAPTERS, NoteSource
from tests.processing_claims import claim_intent, hold_claim

# Observe cold child imports, execution, and natural exit separately from fault deadlines.
_WORKER_LIFECYCLE_TIMEOUT_SECONDS = 60

# The model stage must be held before injecting a cursor or fence conflict.
_PROCESSING_SETUP_TIMEOUT_SECONDS = 15

OutputT = TypeVar("OutputT")


class _QueueGenerator(Generic[OutputT]):
    def __init__(self, *outputs: OutputT) -> None:
        self.outputs = deque(outputs)
        self.inputs: list[object] = []

    async def generate(self, value, /) -> GenerationResult[OutputT]:
        self.inputs.append(value)
        if not self.outputs:
            raise AssertionError("unexpected generation stage")  # noqa: TRY003
        return GenerationResult(output=self.outputs.popleft())


class _BarrierGenerator(Generic[OutputT]):
    def __init__(self, output: OutputT) -> None:
        self.output = output
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def generate(self, _value, /) -> GenerationResult[OutputT]:
        self.started.set()
        await self.release.wait()
        return GenerationResult(output=self.output)


class _RepeatingGenerator(Generic[OutputT]):
    def __init__(self, output: OutputT) -> None:
        self.output = output
        self.inputs: list[object] = []

    async def generate(self, value, /) -> GenerationResult[OutputT]:
        self.inputs.append(value)
        return GenerationResult(output=self.output)


class _UsageEmbeddingModel:
    profile = None

    async def embed(self, texts: tuple[str, ...], /) -> EmbeddingResult:
        return EmbeddingResult(
            vectors=tuple((1.0, 0.0) for _ in texts),
            usage=InferenceUsage(requests=1, input_tokens=len(texts)),
        )


class _FenceRevokingTopicRepository(TopicMemoryRepository):
    def __init__(self, delegate: TopicMemoryRepository) -> None:
        super().__init__(artifacts=delegate.artifacts, index=delegate.index)

    async def publish_creates(self, connection, scope_id, items, /, *, known_sources=()):
        published = await super().publish_creates(connection, scope_id, items, known_sources=known_sources)
        await claim_intent(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING, "replacement")
        return published


class _ProcessorLauncher:
    def __init__(self, processor: TopicMemoryScopeProcessor) -> None:
        self.processor = processor

    async def start(self, assignment: ScopeAssignment):
        return _ProcessorHandle(self.processor, assignment)


class _ProcessorHandle:
    def __init__(self, processor: TopicMemoryScopeProcessor, assignment: ScopeAssignment) -> None:
        self.processor = processor
        self.assignment = assignment

    async def wait(self) -> ArtifactProcessingWorkerCompletion:
        return await self.processor.process(self.assignment)

    async def terminate(self) -> None:
        return None


def _content(label: str, term: str = "durable") -> TopicMemoryContent:
    return TopicMemoryContent(
        title=f"{label} topic",
        summary=f"{label} state is durable",
        detail=f"# {label}\n\nEvidence contains {term} state.",
    )


def _assignment(*, generation: int | None = None, through: int = 1) -> ArtifactProcessingWorkAssignment:
    return ArtifactProcessingWorkAssignment(
        binding_name=TOPIC_MEMORY_SOURCE_WINDOW_BINDING,
        scope_id="scope-a",
        source_after=0,
        source_through=through,
        wave_target=through,
        claimed_flush_generation=1,
        cursor_generation=generation,
        wave_kind=ArtifactProcessingWaveKind.EXPLICIT,
        worker_id="worker-a",
    )


def _stages(
    *, probe, global_output, planner=None, evolve=None, temporary=None, reconcile=None, estimator=None, limit=100_000
):
    unexpected = _QueueGenerator()
    return TopicMemoryStageSet(
        probe=_QueueGenerator(probe),
        global_evolver=_QueueGenerator(global_output),
        planner=unexpected if planner is None else _QueueGenerator(planner),
        evolver=unexpected if evolve is None else _QueueGenerator(*evolve),
        temporary=unexpected if temporary is None else _QueueGenerator(*temporary),
        reconciler=unexpected if reconcile is None else _QueueGenerator(*reconcile),
        estimator=character_token_estimator() if estimator is None else estimator,
        input_tokens_limit=limit,
    )


async def _repositories(config: SQLiteConfig | None = None, *, embedding_profile: EmbeddingProfile | None = None):
    index = CompositeTopicMemoryIndex(
        SQLiteTopicMemoryFTSIndex(),
        *((SQLiteTopicMemoryVectorIndex(embedding_profile),) if embedding_profile is not None else ()),
    )
    profile = SQLiteProfile.open(
        SQLiteConfig() if config is None else config,
        tables=BUILTIN_TABLES + index.tables,
        load_vector_extension=embedding_profile is not None,
    )
    opened = await profile.__aenter__()
    topics = TopicMemoryRepository(index=index)
    async with opened.database.transaction() as connection:
        await topics.initialize(connection)
    return profile, opened, SourceRepository(SOURCE_ADAPTERS), topics


@pytest.mark.parametrize("shared_transaction", [False, True])
@pytest.mark.parametrize("reconcile", [False, True])
def test_processor_create_and_noop_advance_cursor_atomically(shared_transaction: bool, reconcile: bool) -> None:
    async def scenario() -> None:
        manager, profile, sources, topics = await _repositories()
        try:
            async with profile.database.transaction() as connection:
                stored = await sources.add(
                    connection,
                    "scope-a",
                    NoteSource(name="note-1", materialization=SourceMaterialization.CAPTURED, body="new topic"),
                )
                await hold_claim(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING, "worker-a")
            publisher = TopicMemoryAtomicPublisher(profile.database, sources, topics)
            proposals = (
                TopicMemoryProposal(
                    content=TopicMemoryContent(title="alpha", summary="bravo", detail="charlie"),
                    evidence_ids=("evidence-0001",),
                ),
                TopicMemoryProposal(
                    content=TopicMemoryContent(title="delta", summary="echo", detail="foxtrot"),
                    evidence_ids=("evidence-0001",),
                ),
            )
            artifact_ids = iter(("topic-created-a", "topic-created-b"))
            # Related drafts may be rewritten without inheriting any model-supplied proposal IDs.
            drafts = (proposals[0], proposals[0]) if reconcile else proposals
            rewritten = tuple(
                TopicMemoryProposal(content=item.content, proposal_id="repeated-placeholder") for item in proposals
            )
            stages = _stages(
                probe=TopicMemoryProbeOutput(
                    probes=(TopicMemoryProbe(query="created", evidence_ids=("evidence-0001",)),)
                ),
                global_output=TopicMemoryGlobalOutput(proposals=drafts),
                reconcile=(TopicMemoryReconcileOutput(proposals=rewritten),) if reconcile else None,
            )
            processor = TopicMemoryProcessor(
                database=profile.database,
                sources=sources,
                topics=topics,
                stages=stages,
                publisher=publisher,
                id_factory=lambda: next(artifact_ids),
                generation_concurrency=2,
            )

            async with asyncio.timeout(5), profile.database.transaction() if shared_transaction else nullcontext():
                assert (await processor.process(_assignment())).outcome.value == "succeeded"
            async with profile.database.transaction() as connection:
                page = await topics.browse_current(connection, "scope-a", limit=10)
                cursor = await SourceCursorRepository().load(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING)
            assert {item.artifact_ref.artifact_id for item in page} == {"topic-created-a", "topic-created-b"}
            assert {item.title for item in page} == {"alpha", "delta"}
            assert all(item.source_count == 1 for item in page)
            assert cursor is not None and cursor.cursor.sequence == stored.journal_position
            probe_input = stages.probe.inputs[0]
            assert "note-1" not in probe_input.model_dump_json()
        finally:
            await manager.__aexit__(None, None, None)

    asyncio.run(scenario())


@pytest.mark.parametrize("vector_status", ["absent", "running", "ready", "completes_during_embedding"])
@pytest.mark.parametrize("bound_candidate", [False, True])
def test_processor_publishes_stopword_only_content(vector_status, bound_candidate) -> None:
    from powercontext.builtin.persistence.vector_backfill import BackfillState
    from powercontext.builtin.runtime.vector_readiness import VectorReadiness

    with_vectors = vector_status != "absent"
    readiness = VectorReadiness(enabled=with_vectors)
    completes_during_embedding = vector_status == "completes_during_embedding"
    if vector_status == "running" or completes_during_embedding:
        readiness.publish(BackfillState(family="topic-memory", profile_fingerprint="fixture", status="running"))

    class Embedding:
        profile = EmbeddingProfile(profile_id="empty-lexical", model="fixture", dimension=2)

        async def embed_query(self, texts, /):
            assert vector_status == "ready"
            return await self.embed(texts)

        async def embed(self, texts, /):
            if completes_during_embedding:
                # Child searches must retain the window's snapshot even after backfill commits.
                readiness.publish(
                    BackfillState(family="topic-memory", profile_fingerprint="fixture", status="completed")
                )
            return EmbeddingResult(vectors=tuple((1.0, 0.0) for _ in texts))

    async def scenario() -> None:
        embedding = Embedding() if with_vectors else None
        manager, profile, sources, topics = await _repositories(
            embedding_profile=None if embedding is None else embedding.profile
        )
        try:
            content = TopicMemoryContent(title="New", summary="First", detail="One")
            historical = None
            async with profile.database.transaction() as connection:
                source = await sources.add(
                    connection,
                    "scope-a",
                    NoteSource(name="note", materialization=SourceMaterialization.CAPTURED, body="New First One"),
                )
                if bound_candidate or with_vectors:
                    old_content = TopicMemoryContent(
                        title="historymarker", summary="Prior evidence", detail="Prior state"
                    )
                    projection = prepare_topic_memory_projection(old_content)
                    if embedding is not None:
                        projection = prepare_topic_memory_projection(
                            old_content,
                            topic_embedding=(1.0, 0.0),
                            chunk_embeddings=((1.0, 0.0),) * len(projection.chunks),
                            embedding_profile=embedding.profile,
                        )
                    historical = await topics.publish_create(
                        connection,
                        "scope-a",
                        "history",
                        TopicMemoryDraft(content=old_content, sources=(source.ref,)),
                        projection,
                    )
                await hold_claim(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING, "worker-a")
            proposal = TopicMemoryProposal(
                content=content,
                evidence_ids=("evidence-0001",),
                candidate_id="candidate-0001" if bound_candidate else None,
            )
            stages = _stages(
                probe=TopicMemoryProbeOutput(
                    probes=(
                        TopicMemoryProbe(
                            query="historymarker" if bound_candidate else "unmatched", evidence_ids=("evidence-0001",)
                        ),
                    )
                ),
                global_output=TopicMemoryGlobalOutput(proposals=(proposal,)),
                reconcile=(
                    TopicMemoryReconcileOutput(
                        proposals=(
                            proposal.model_copy(
                                update={
                                    "candidate_id": "candidate-0001",
                                    "proposal_id": "proposal-0001",
                                }
                            ),
                        )
                    ),
                ),
            )
            processor = TopicMemoryProcessor(
                database=profile.database,
                sources=sources,
                topics=topics,
                stages=stages,
                publisher=TopicMemoryAtomicPublisher(profile.database, sources, topics),
                embedding_model=embedding,
                vector_readiness=readiness,
                search_concurrency=2 if completes_during_embedding else 1,
                id_factory=lambda: "created",
            )

            assert (await processor.process(_assignment())).outcome.value == "succeeded"
            if completes_during_embedding:
                assert readiness.snapshot.topic_memory.status == "ready"
            async with profile.database.transaction() as connection:
                current = await topics.browse_current(connection, "scope-a", limit=10)
                # A vector-only match cannot bind an unrelated old Topic during backfill.
                updated = bound_candidate or vector_status == "ready"
                expected_id = "history" if updated else "created"
                assert len(current) == (2 if historical is not None and not updated else 1)
                ref = next(item.artifact_ref for item in current if item.artifact_ref.artifact_id == expected_id)
                published = await topics.get_exact(connection, "scope-a", ref)
                if embedding is not None:
                    result = await topics.search(
                        connection,
                        "scope-a",
                        "query",
                        limit=10,
                        mode="vector",
                        query_vector=(1.0, 0.0),
                        embedding_profile=embedding.profile,
                    )
                    assert ref in [hit.artifact_ref for hit in result.hits]
            assert published.topic.content == content
            assert ref.revision == (2 if updated else 1)
        finally:
            await manager.__aexit__(None, None, None)

    asyncio.run(scenario())


@pytest.mark.parametrize("query", ['"the"', "not"])
def test_processor_updates_history_from_quoted_stopwords_and_negations(query) -> None:
    async def scenario() -> None:
        manager, profile, sources, topics = await _repositories()
        try:
            content = TopicMemoryContent(title="the not", summary="historical evidence", detail="Historical state")
            updated = TopicMemoryContent(title="Updated topic", summary="Remembered state", detail="Updated state")
            async with profile.database.transaction() as connection:
                await sources.add(
                    connection,
                    "scope-a",
                    NoteSource(
                        name="note", materialization=SourceMaterialization.CAPTURED, body="Update remembered state"
                    ),
                )
                historical = await topics.publish_create(
                    connection,
                    "scope-a",
                    "history",
                    TopicMemoryDraft(content=content),
                    prepare_topic_memory_projection(content),
                )
                await hold_claim(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING, "worker-a")
            processor = TopicMemoryProcessor(
                database=profile.database,
                sources=sources,
                topics=topics,
                stages=_stages(
                    probe=TopicMemoryProbeOutput(
                        probes=(TopicMemoryProbe(query=query, evidence_ids=("evidence-0001",)),)
                    ),
                    global_output=TopicMemoryGlobalOutput(
                        proposals=(
                            TopicMemoryProposal(
                                content=updated, candidate_id="candidate-0001", evidence_ids=("evidence-0001",)
                            ),
                        )
                    ),
                    planner=TopicMemoryPlannerOutput(items=(TopicMemoryPlanItem(probe_ids=("probe-0001",)),)),
                    evolve=(
                        TopicMemoryEvolveOutput(
                            proposal=TopicMemoryProposal(content=updated, evidence_ids=("evidence-0001",))
                        ),
                    ),
                ),
                publisher=TopicMemoryAtomicPublisher(profile.database, sources, topics),
            )

            assert (await processor.process(_assignment())).outcome.value == "succeeded"
            async with profile.database.transaction() as connection:
                current = await topics.browse_current(connection, "scope-a", limit=10)
                assert len(current) == 1
                ref = current[0].artifact_ref
                published = await topics.get_exact(connection, "scope-a", ref)
            assert ref.artifact_id == historical.topic.artifact_id
            assert ref.revision == 2
            assert published.topic.content == updated
            assert published.topic.lineage.artifacts == (historical.topic.as_ref(),)
        finally:
            await manager.__aexit__(None, None, None)

    asyncio.run(scenario())


@pytest.mark.parametrize("split_update", [False, True], ids=["global", "planner-shared-update"])
def test_processor_zero_probe_noop_and_exact_history_update(split_update) -> None:
    async def scenario() -> None:
        manager, profile, sources, topics = await _repositories()
        try:
            async with profile.database.transaction() as connection:
                first_source = await sources.add(
                    connection,
                    "scope-a",
                    NoteSource(name="note-1", materialization=SourceMaterialization.CAPTURED, body="legacy zircon"),
                )
                current = await topics.publish_create(
                    connection,
                    "scope-a",
                    "topic-history",
                    TopicMemoryDraft(content=_content("legacy", "zircon"), sources=(first_source.ref,)),
                    prepare_topic_memory_projection(_content("legacy", "zircon")),
                )
                second_source = await sources.add(
                    connection,
                    "scope-a",
                    NoteSource(name="note-2", materialization=SourceMaterialization.CAPTURED, body="updated zircon"),
                )
                await hold_claim(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING, "worker-a")
                await SourceCursorRepository().save(
                    connection,
                    "scope-a",
                    TOPIC_MEMORY_SOURCE_WINDOW_BINDING,
                    SourceCursor(sequence=1),
                    expected_generation=None,
                )
            updated = TopicMemoryProposal(
                candidate_id="candidate-0001",
                content=_content("updated", "zircon"),
                evidence_ids=("evidence-0001",),
            )
            probe = TopicMemoryProbe(query="zircon", evidence_ids=("evidence-0001",))
            if split_update:
                # Two probes over the same source selected the same history. Evolve only supplies content.
                stages = _stages(
                    probe=TopicMemoryProbeOutput(probes=(probe, probe.model_copy(update={"query": "legacy"}))),
                    global_output=TopicMemoryGlobalOutput(ambiguous=True),
                    planner=TopicMemoryPlannerOutput(
                        items=tuple(
                            TopicMemoryPlanItem(probe_ids=(pid,), candidate_id="candidate-0001")
                            for pid in ("probe-0001", "probe-0002")
                        )
                    ),
                    evolve=(TopicMemoryEvolveOutput(proposal=TopicMemoryProposal(content=updated.content)),),
                )
            else:
                stages = _stages(
                    probe=TopicMemoryProbeOutput(probes=(probe,)),
                    global_output=TopicMemoryGlobalOutput(proposals=(updated,)),
                )
            processor = TopicMemoryProcessor(
                database=profile.database,
                sources=sources,
                topics=topics,
                stages=stages,
                publisher=TopicMemoryAtomicPublisher(profile.database, sources, topics),
            )
            assignment = ArtifactProcessingWorkAssignment(
                binding_name=TOPIC_MEMORY_SOURCE_WINDOW_BINDING,
                scope_id="scope-a",
                source_after=1,
                source_through=2,
                wave_target=2,
                claimed_flush_generation=1,
                cursor_generation=1,
                wave_kind=ArtifactProcessingWaveKind.EXPLICIT,
                worker_id="worker-a",
            )

            assert (await processor.process(assignment)).outcome.value == "succeeded"
            async with profile.database.transaction() as connection:
                revised = await topics.get_exact(
                    connection,
                    "scope-a",
                    current.topic.as_ref().model_copy(update={"revision": 2}),
                )
                cursor = await SourceCursorRepository().load(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING)
            assert revised.topic.content.title == "updated topic"
            assert revised.topic.lineage.sources == (second_source.ref,)
            assert revised.topic.lineage.artifacts == (current.topic.as_ref(),)
            assert cursor is not None and cursor.cursor.sequence == 2

            async with profile.database.transaction() as connection:
                third_source = await sources.add(
                    connection,
                    "scope-a",
                    NoteSource(name="note-3", materialization=SourceMaterialization.CAPTURED, body="nothing durable"),
                )
            noop = TopicMemoryProcessor(
                database=profile.database,
                sources=sources,
                topics=topics,
                stages=_stages(
                    probe=TopicMemoryProbeOutput(probes=()),
                    global_output=TopicMemoryGlobalOutput(),
                ),
                publisher=TopicMemoryAtomicPublisher(profile.database, sources, topics),
            )
            noop_assignment = ArtifactProcessingWorkAssignment(
                binding_name=TOPIC_MEMORY_SOURCE_WINDOW_BINDING,
                scope_id="scope-a",
                source_after=2,
                source_through=third_source.journal_position,
                wave_target=third_source.journal_position,
                claimed_flush_generation=1,
                cursor_generation=2,
                wave_kind=ArtifactProcessingWaveKind.EXPLICIT,
                worker_id="worker-a",
            )
            assert (await noop.process(noop_assignment)).outcome.value == "succeeded"
            async with profile.database.transaction() as connection:
                cursor = await SourceCursorRepository().load(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING)
                revisions = await topics.artifacts.revisions(connection, "scope-a", "topic-memory", "topic-history")
            assert cursor is not None and cursor.cursor.sequence == 3
            assert len(revisions) == 2
        finally:
            await manager.__aexit__(None, None, None)

    asyncio.run(scenario())


def test_global_ambiguity_falls_back_to_planner_and_temporary_topics() -> None:
    async def scenario() -> None:
        manager, profile, sources, topics = await _repositories()
        try:
            async with profile.database.transaction() as connection:
                await sources.add(
                    connection,
                    "scope-a",
                    NoteSource(name="note-1", materialization=SourceMaterialization.CAPTURED, body="oversized"),
                )
                await hold_claim(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING, "worker-a")
            direct_too_large = TokenEstimator(
                character_token_estimator().profile,
                lambda text: 100 if '"work_id"' in text and '"temporary":[]' in text else 1,
            )
            proposal = TopicMemoryProposal(content=_content("flattened"), evidence_ids=("evidence-0001",))
            stages = _stages(
                probe=TopicMemoryProbeOutput(
                    probes=(TopicMemoryProbe(query="oversized", evidence_ids=("evidence-0001",)),)
                ),
                global_output=TopicMemoryGlobalOutput(ambiguous=True),
                planner=TopicMemoryPlannerOutput(items=(TopicMemoryPlanItem(probe_ids=("probe-0001",)),)),
                evolve=(TopicMemoryEvolveOutput(proposal=proposal),),
                temporary=(TopicMemoryTemporaryOutput(proposals=(proposal,)),),
                estimator=direct_too_large,
                limit=10,
            )
            processor = TopicMemoryProcessor(
                database=profile.database,
                sources=sources,
                topics=topics,
                stages=stages,
                publisher=TopicMemoryAtomicPublisher(profile.database, sources, topics),
                id_factory=lambda: "topic-temp",
            )

            completion = await processor.process(_assignment())

            assert completion.outcome.value == "succeeded"
            assert len(stages.temporary.inputs) == 1
            assert len(stages.evolver.inputs) == 1
        finally:
            await manager.__aexit__(None, None, None)

    asyncio.run(scenario())


def test_temporary_topics_plus_exact_history_fail_closed_when_flattened_input_is_oversized() -> None:
    async def scenario() -> None:
        manager, profile, sources, topics = await _repositories()
        try:
            async with profile.database.transaction() as connection:
                original = await sources.add(
                    connection,
                    "scope-a",
                    NoteSource(name="original", materialization=SourceMaterialization.CAPTURED, body="zircon original"),
                )
                await topics.publish_create(
                    connection,
                    "scope-a",
                    "topic-history",
                    TopicMemoryDraft(content=_content("history", "zircon"), sources=(original.ref,)),
                    prepare_topic_memory_projection(_content("history", "zircon")),
                )
                updated = await sources.add(
                    connection,
                    "scope-a",
                    NoteSource(name="updated", materialization=SourceMaterialization.CAPTURED, body="zircon update"),
                )
                await hold_claim(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING, "worker-a")
                await SourceCursorRepository().save(
                    connection,
                    "scope-a",
                    TOPIC_MEMORY_SOURCE_WINDOW_BINDING,
                    SourceCursor(sequence=original.journal_position),
                    expected_generation=None,
                )
            estimator = TokenEstimator(
                character_token_estimator().profile,
                lambda text: 100 if '"work_id"' in text and '"temporary"' in text else 1,
            )
            temporary = TopicMemoryProposal(content=_content("temporary"), evidence_ids=("evidence-0001",))
            stages = _stages(
                probe=TopicMemoryProbeOutput(
                    probes=(TopicMemoryProbe(query="zircon", evidence_ids=("evidence-0001",)),)
                ),
                global_output=TopicMemoryGlobalOutput(ambiguous=True),
                planner=TopicMemoryPlannerOutput(
                    items=(TopicMemoryPlanItem(probe_ids=("probe-0001",), candidate_id="candidate-0001"),)
                ),
                temporary=(TopicMemoryTemporaryOutput(proposals=(temporary,)),),
                estimator=estimator,
                limit=10,
            )
            processor = TopicMemoryProcessor(
                database=profile.database,
                sources=sources,
                topics=topics,
                stages=stages,
                publisher=TopicMemoryAtomicPublisher(profile.database, sources, topics),
            )
            assignment = ArtifactProcessingWorkAssignment(
                binding_name=TOPIC_MEMORY_SOURCE_WINDOW_BINDING,
                scope_id="scope-a",
                source_after=original.journal_position,
                source_through=updated.journal_position,
                wave_target=updated.journal_position,
                claimed_flush_generation=1,
                cursor_generation=1,
                wave_kind=ArtifactProcessingWaveKind.EXPLICIT,
                worker_id="worker-a",
            )

            with pytest.raises(TopicMemoryGenerationError, match="input_budget_exceeded"):
                await processor.process(assignment)
            async with profile.database.transaction() as connection:
                cursor = await SourceCursorRepository().load(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING)
                revisions = await topics.artifacts.revisions(
                    connection,
                    "scope-a",
                    "topic-memory",
                    "topic-history",
                )
            assert cursor is not None and cursor.cursor.sequence == 1
            assert len(revisions) == 1
        finally:
            await manager.__aexit__(None, None, None)

    asyncio.run(scenario())


@pytest.mark.parametrize("database_failure", [False, True])
def test_atomic_publisher_rolls_back_revisions_and_cursor_on_failure(database_failure: bool) -> None:
    async def scenario() -> None:
        manager, profile, sources, topics = await _repositories()
        try:
            async with profile.database.transaction() as connection:
                source = await sources.add(
                    connection,
                    "scope-a",
                    NoteSource(name="note-1", materialization=SourceMaterialization.CAPTURED, body="evidence"),
                )
                await hold_claim(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING, "worker-a")
                first = await topics.publish_create(
                    connection,
                    "scope-a",
                    "topic-a",
                    TopicMemoryDraft(content=_content("a"), sources=(source.ref,)),
                    prepare_topic_memory_projection(_content("a")),
                )
                second = await topics.publish_create(
                    connection,
                    "scope-a",
                    "topic-b",
                    TopicMemoryDraft(content=_content("b"), sources=(source.ref,)),
                    prepare_topic_memory_projection(_content("b")),
                )
            if not database_failure:
                async with profile.database.transaction() as connection:
                    await topics.publish_revision(
                        connection,
                        "scope-a",
                        second.topic,
                        TopicMemoryDraft(content=_content("b2"), sources=(source.ref,)),
                        prepare_topic_memory_projection(_content("b2")),
                    )
            operations = tuple(
                PreparedTopicMemoryOperation(
                    proposal_id=f"proposal-{index}",
                    artifact_id=current.topic.artifact_id,
                    current=current.topic,
                    draft=TopicMemoryDraft(
                        content=_content(label),
                        sources=(source.ref,),
                        artifacts=(current.topic.as_ref(),),
                    ),
                    projection=prepare_topic_memory_projection(_content(label)),
                )
                for index, (current, label) in enumerate(((first, "a2"), (second, "b-stale")), start=1)
            )
            publisher = TopicMemoryAtomicPublisher(profile.database, sources, topics)

            async def fail_after_writes(connection):
                await connection.exec_driver_sql("SELECT 1 FROM private_topic_publication_table")

            with pytest.raises(OperationalError if database_failure else RevisionConflictError) as caught:
                await publisher.publish(
                    _assignment(),
                    {"evidence-0001": source},
                    operations,
                    commit_hook=fail_after_writes if database_failure else None,
                )
            diagnostics = classify_processing_error(caught.value)
            if database_failure:
                assert diagnostics is not None
                assert diagnostics.stage is ProcessingStage.PERSISTENCE
                assert diagnostics.reason is ProcessingFailureReason.STORAGE_FAILURE
                assert diagnostics.failure_location == "topic-memory-publish-storage"
                assert "private_topic_publication_table" not in str(diagnostics.log_fields())
            else:
                assert diagnostics is None or diagnostics.reason is not ProcessingFailureReason.STORAGE_FAILURE
            async with profile.database.transaction() as connection:
                first_revisions = await topics.artifacts.revisions(connection, "scope-a", "topic-memory", "topic-a")
                second_revisions = await topics.artifacts.revisions(connection, "scope-a", "topic-memory", "topic-b")
                cursor = await SourceCursorRepository().load(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING)
            assert len(first_revisions) == 1
            assert len(second_revisions) == (1 if database_failure else 2)
            assert cursor is None
            if database_failure:
                await publisher.publish(_assignment(), {"evidence-0001": source}, operations)
                async with profile.database.transaction() as connection:
                    cursor = await SourceCursorRepository().load(
                        connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING
                    )
                assert cursor is not None and cursor.cursor.sequence == 1
        finally:
            await manager.__aexit__(None, None, None)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("conflict", "expected"),
    (
        ("cursor", ArtifactProcessingWorkerOutcome.CURSOR_CONFLICT),
        ("lease", ArtifactProcessingWorkerOutcome.LEADERSHIP_LOST),
    ),
)
def test_model_work_outside_transaction_cannot_cross_cursor_or_fence_conflict(
    tmp_path,
    conflict: str,
    expected: ArtifactProcessingWorkerOutcome,
) -> None:
    async def scenario() -> None:
        manager, profile, sources, topics = await _repositories(
            SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / f'{conflict}.db'}")
        )
        try:
            async with profile.database.transaction() as connection:
                await sources.add(
                    connection,
                    "scope-a",
                    NoteSource(name="note-1", materialization=SourceMaterialization.CAPTURED, body="barrier"),
                )
                await hold_claim(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING, "worker-a")
            global_stage = _BarrierGenerator(
                TopicMemoryGlobalOutput(
                    proposals=(TopicMemoryProposal(content=_content("blocked"), evidence_ids=("evidence-0001",)),)
                )
            )
            stages = _stages(
                probe=TopicMemoryProbeOutput(
                    probes=(TopicMemoryProbe(query="blocked", evidence_ids=("evidence-0001",)),)
                ),
                global_output=TopicMemoryGlobalOutput(),
            )
            stages = TopicMemoryStageSet(
                probe=stages.probe,
                global_evolver=global_stage,
                planner=stages.planner,
                evolver=stages.evolver,
                temporary=stages.temporary,
                reconciler=stages.reconciler,
                estimator=stages.estimator,
                input_tokens_limit=stages.input_tokens_limit,
            )
            processor = TopicMemoryProcessor(
                database=profile.database,
                sources=sources,
                topics=topics,
                stages=stages,
                publisher=TopicMemoryAtomicPublisher(profile.database, sources, topics),
                id_factory=lambda: "topic-blocked",
            )
            task = asyncio.create_task(processor.process(_assignment()))
            await asyncio.wait_for(global_stage.started.wait(), timeout=_PROCESSING_SETUP_TIMEOUT_SECONDS)
            async with profile.database.transaction() as connection:
                if conflict == "cursor":
                    await SourceCursorRepository().save(
                        connection,
                        "scope-a",
                        TOPIC_MEMORY_SOURCE_WINDOW_BINDING,
                        SourceCursor(sequence=0),
                        expected_generation=None,
                    )
                else:
                    await claim_intent(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING, "replacement")
            global_stage.release.set()

            assert (await task).outcome is expected
            async with profile.database.transaction() as connection:
                assert await topics.browse_current(connection, "scope-a", limit=10) == ()
                cursor = await SourceCursorRepository().load(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING)
            if conflict == "cursor":
                assert cursor is not None and cursor.cursor.sequence == 0
            else:
                assert cursor is None
        finally:
            global_stage.release.set()
            await manager.__aexit__(None, None, None)

    asyncio.run(scenario())


def test_tail_fence_recheck_rolls_back_topic_and_cursor() -> None:
    async def scenario() -> None:
        manager, profile, sources, topics = await _repositories()
        try:
            async with profile.database.transaction() as connection:
                await sources.add(
                    connection,
                    "scope-a",
                    NoteSource(name="note-1", materialization=SourceMaterialization.CAPTURED, body="tail fence"),
                )
                await hold_claim(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING, "worker-a")
            revoking = _FenceRevokingTopicRepository(topics)
            processor = TopicMemoryProcessor(
                database=profile.database,
                sources=sources,
                topics=revoking,
                stages=_stages(
                    probe=TopicMemoryProbeOutput(
                        probes=(TopicMemoryProbe(query="tail fence", evidence_ids=("evidence-0001",)),)
                    ),
                    global_output=TopicMemoryGlobalOutput(
                        proposals=(TopicMemoryProposal(content=_content("tail"), evidence_ids=("evidence-0001",)),)
                    ),
                ),
                publisher=TopicMemoryAtomicPublisher(profile.database, sources, revoking),
                id_factory=lambda: "topic-tail",
            )

            completion = await processor.process(_assignment())

            assert completion.outcome is ArtifactProcessingWorkerOutcome.LEADERSHIP_LOST
            async with profile.database.transaction() as connection:
                assert await topics.browse_current(connection, "scope-a", limit=10) == ()
                assert (
                    await SourceCursorRepository().load(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING)
                    is None
                )
                # Tail-fence rollback restores the debit row deleted earlier
                # in the same publication transaction; costs cannot be reset.
                budget = (await connection.execute(select(TOPIC_MEMORY_WORK_BUDGETS_TABLE))).mappings().one()
                assert budget["attempts"] == 1 and budget["requests"] == 4
        finally:
            await manager.__aexit__(None, None, None)

    asyncio.run(scenario())


def test_invalid_evidence_and_projection_never_advance_cursor() -> None:
    async def scenario() -> None:
        manager, profile, sources, topics = await _repositories()
        try:
            async with profile.database.transaction() as connection:
                source = await sources.add(
                    connection,
                    "scope-a",
                    NoteSource(name="in-scope", materialization=SourceMaterialization.CAPTURED, body="allowed"),
                )
                foreign = await sources.add(
                    connection,
                    "scope-b",
                    NoteSource(name="foreign", materialization=SourceMaterialization.CAPTURED, body="foreign"),
                )
                await hold_claim(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING, "worker-a")
            publisher = TopicMemoryAtomicPublisher(profile.database, sources, topics)
            assignment = _assignment()
            content = _content("valid")
            invalid_evidence = PreparedTopicMemoryOperation(
                proposal_id="proposal-a",
                artifact_id="topic-a",
                current=None,
                draft=TopicMemoryDraft(content=content, sources=(foreign.ref,)),
                projection=prepare_topic_memory_projection(content),
            )
            with pytest.raises(TopicMemoryGenerationError, match="invalid_evidence"):
                await publisher.publish(assignment, {"evidence-0001": source}, (invalid_evidence,))

            invalid_projection = PreparedTopicMemoryOperation(
                proposal_id="proposal-b",
                artifact_id="topic-b",
                current=None,
                draft=TopicMemoryDraft(content=content, sources=(source.ref,)),
                projection=prepare_topic_memory_projection(_content("different")),
            )
            with pytest.raises(TopicMemoryProjectionError):
                await publisher.publish(assignment, {"evidence-0001": source}, (invalid_projection,))

            async with profile.database.transaction() as connection:
                assert await topics.browse_current(connection, "scope-a", limit=10) == ()
                assert (
                    await SourceCursorRepository().load(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING)
                    is None
                )
        finally:
            await manager.__aexit__(None, None, None)

    asyncio.run(scenario())


def test_reconciliation_preserves_bound_updates_without_requiring_both_routing_fields() -> None:
    inputs = (
        TopicMemoryProposal(proposal_id="p1", candidate_id="c1", content=_content("first"), evidence_ids=("e1",)),
        TopicMemoryProposal(proposal_id="p2", candidate_id="c2", content=_content("second"), evidence_ids=("e2",)),
        TopicMemoryProposal(proposal_id="p3", content=_content("new"), evidence_ids=("e2",)),
    )
    group = TopicMemoryReconcileInput(component_id="group", proposals=inputs)
    updated = TopicMemoryReconcileOutput(
        proposals=(
            inputs[1].model_copy(update={"proposal_id": None}),
            inputs[0].model_copy(update={"candidate_id": None}),
        )
    )
    assert updated.normalized_proposals(group) == (inputs[1], inputs[0])

    swapped = (
        inputs[0].model_copy(update={"candidate_id": "c2"}),
        inputs[1].model_copy(update={"candidate_id": "c1"}),
    )
    swapped_drafts = (
        inputs[2].model_copy(update={"proposal_id": "p1"}),
        inputs[1],
        inputs[0].model_copy(update={"candidate_id": None, "proposal_id": "p3"}),
    )
    conflict = inputs[0].model_copy(update={"content": _content("other")})
    for invalid in (swapped, swapped_drafts, (inputs[0],), (inputs[0], conflict, inputs[1])):
        with pytest.raises(TopicMemoryGenerationError, match="identity_merge"):
            TopicMemoryReconcileOutput(proposals=invalid).normalized_proposals(group)


def test_reconciliation_can_keep_a_bound_target_only_with_an_explicit_decision_and_covered_evidence() -> None:
    update = TopicMemoryProposal(proposal_id="p1", candidate_id="c1", content=_content("dining"), evidence_ids=("e1",))
    create = TopicMemoryProposal(content=_content("travel"), evidence_ids=("e2",))
    other = TopicMemoryHistoricalSlot(candidate_id="c2", **_content("local routes").model_dump())
    group = TopicMemoryReconcileInput(component_id="group", proposals=(update, create), historical=(other,))
    combined = TopicMemoryProposal(content=_content("travel and dining"), evidence_ids=("e1", "e2"))
    # An explicit no-op on a visible secondary hit must not produce another write.
    for kept in (("c1",), ("c1", "c2")):
        output = TopicMemoryReconcileOutput(proposals=(combined,), keep_candidate_ids=kept)
        validate_retryable_output(group, output)
        assert output.normalized_proposals(group) == (combined,)

    for keep, proposals in (
        (("c1", "c1"), (combined,)),
        (("c2",), (combined,)),
        (("c2",), (update, create.model_copy(update={"candidate_id": "c2"}))),
        (("c1", "unknown"), (combined,)),
        (("c1",), (combined, update)),
        (("c1",), (combined, update.model_copy(update={"candidate_id": None}))),
        (("c1",), (create,)),
        (("c1",), ()),
    ):
        invalid = TopicMemoryReconcileOutput(proposals=proposals, keep_candidate_ids=keep)
        with pytest.raises(TopicMemoryReconcileBindingError):
            validate_retryable_output(group, invalid)
        with pytest.raises(TopicMemoryGenerationError, match="identity_merge"):
            invalid.normalized_proposals(group)


@pytest.mark.parametrize("bound", [False, True], ids=["secondary-hit", "explicit-binding"])
def test_keep_cannot_transfer_a_rejected_draft_to_another_historical_topic(bound: bool) -> None:
    kept = TopicMemoryProposal(proposal_id="p1", candidate_id="c1", content=_content("dining"), evidence_ids=("e1",))
    other = TopicMemoryProposal(
        proposal_id="p2", candidate_id="c2" if bound else None, content=_content("travel"), evidence_ids=("e1",)
    )
    create = TopicMemoryProposal(content=_content("recipes"), evidence_ids=("e1",))
    history = TopicMemoryHistoricalSlot(candidate_id="c2", **other.content.model_dump())
    group = TopicMemoryReconcileInput(component_id="group", proposals=(kept, other, create), historical=(history,))
    moved = TopicMemoryProposal(
        proposal_id="p2" if bound else None,
        candidate_id="c2",
        content=kept.content,
        evidence_ids=("e1",) if bound else (),
    )
    output = TopicMemoryReconcileOutput(proposals=(moved,), keep_candidate_ids=("c1",))
    with pytest.raises(TopicMemoryGenerationError, match="identity_merge"):
        output.normalized_proposals(group)

    # A third bound target can retain its identical draft, but cannot authorize the transfer to c2.
    third = kept.model_copy(update={"proposal_id": "p3", "candidate_id": "c3"})
    extended = group.model_copy(update={"proposals": (*group.proposals, third)})
    with pytest.raises(TopicMemoryGenerationError, match="identity_merge"):
        output.model_copy(update={"proposals": (moved, third)}).normalized_proposals(extended)

    # An independently matching draft still allows the same update, including a secondary match.
    duplicate = other.model_copy(update={"content": kept.content})
    matching = group.model_copy(update={"proposals": (kept, duplicate, create)})
    assert output.normalized_proposals(matching) == (moved.model_copy(update={"evidence_ids": ("e1",)}),)


def test_candidate_only_reconciliation_rejects_swapped_updates_but_allows_reordering() -> None:
    first = TopicMemoryProposal(
        proposal_id="p1", candidate_id="c1", content=_content("first"), evidence_ids=("e1", "e2")
    )
    second = TopicMemoryProposal(proposal_id="p2", candidate_id="c2", content=_content("second"), evidence_ids=("e3",))
    new = TopicMemoryProposal(proposal_id="p3", content=_content("third"), evidence_ids=("e4",))
    group = TopicMemoryReconcileInput(
        component_id="group",
        proposals=(first, second, new),
        historical=(TopicMemoryHistoricalSlot(candidate_id="c3", **new.content.model_dump()),),
    )
    serialized = json.loads(group.model_dump_json())["proposals"]
    assert [draft["proposal_id"] for draft in serialized[:2]] == ["p1", "p2"]
    assert "proposal_id" not in serialized[2]
    assert group.proposals[2].proposal_id == "p3"
    one = first.model_copy(update={"proposal_id": None, "evidence_ids": ("e2", "e1")})
    two = second.model_copy(update={"proposal_id": None})
    additional = new.model_copy(update={"proposal_id": None, "candidate_id": "c3"})
    valid = TopicMemoryReconcileOutput(proposals=(two, one, additional))
    assert valid.normalized_proposals(group) == (second, one.model_copy(update={"proposal_id": "p1"}), additional)

    swapped_updates = (
        one.model_copy(update={"candidate_id": "c2"}),
        two.model_copy(update={"candidate_id": "c1"}),
        additional,
    )
    swapped_with_create = (
        additional.model_copy(update={"candidate_id": "c1"}),
        two,
        one.model_copy(update={"candidate_id": None}),
    )
    for invalid in (swapped_updates, swapped_with_create):
        with pytest.raises(TopicMemoryGenerationError, match="identity_merge"):
            TopicMemoryReconcileOutput(proposals=invalid).normalized_proposals(group)


@pytest.mark.parametrize("routing", [{"proposal_id": "p1"}, {"candidate_id": "c1"}])
def test_duplicate_creates_cannot_replace_an_inferred_update(routing: dict[str, str]) -> None:
    bound = TopicMemoryProposal(proposal_id="p1", candidate_id="c1", content=_content("first"), evidence_ids=("e1",))
    create = TopicMemoryProposal(proposal_id="p2", content=_content("second"), evidence_ids=("e2", "e3"))
    duplicate = create.model_copy(update={"proposal_id": "p3", "evidence_ids": ("e3", "e2")})
    group = TopicMemoryReconcileInput(component_id="group", proposals=(bound, create, duplicate))
    result = TopicMemoryProposal(content=create.content, evidence_ids=create.evidence_ids, **routing)
    output = TopicMemoryReconcileOutput(proposals=(result,))
    with pytest.raises(TopicMemoryGenerationError, match="identity_merge"):
        output.normalized_proposals(group)

    # A duplicate of the bound draft itself can be consolidated into the update.
    same = bound.model_copy(update={"content": create.content, "evidence_ids": create.evidence_ids})
    matching = group.model_copy(update={"proposals": (same, create, duplicate)})
    assert output.normalized_proposals(matching) == (same,)


def test_reconciliation_can_restore_only_unambiguous_unchanged_evidence() -> None:
    first = TopicMemoryProposal(proposal_id="p1", content=_content("first"), evidence_ids=("e1",))
    second = TopicMemoryProposal(proposal_id="p2", content=_content("second"), evidence_ids=("e2",))
    group = TopicMemoryReconcileInput(component_id="group", proposals=(first, second))
    unchanged = TopicMemoryProposal(content=first.content)
    output = TopicMemoryReconcileOutput(
        proposals=(TopicMemoryProposal(proposal_id="p2", content=second.content), unchanged)
    )
    validate_retryable_output(group, output)
    assert [p.evidence_ids for p in output.normalized_proposals(group)] == [("e2",), ("e1",)]

    restored = TopicMemoryReconcileOutput.model_validate_json(output.model_dump_json())
    assert restored.normalized_proposals(group) == output.normalized_proposals(group)
    duplicate = TopicMemoryReconcileOutput(proposals=(unchanged, unchanged))
    assert duplicate.normalized_proposals(group) == (unchanged.model_copy(update={"evidence_ids": ("e1",)}),)

    ambiguous = group.model_copy(update={"proposals": (first, second.model_copy(update={"content": first.content}))})
    for request, result in (
        (ambiguous, unchanged),
        (group, TopicMemoryProposal(proposal_id="p2", content=first.content)),
        (group, TopicMemoryProposal(content=first.content, evidence_ids=("unknown",))),
        (group, TopicMemoryProposal(content=first.content.model_copy(update={"detail": "Edited detail."}))),
    ):
        with pytest.raises(TopicMemoryGenerationError, match="invalid_reconciliation"):
            TopicMemoryReconcileOutput(proposals=(result,)).normalized_proposals(request)


def test_reconciliation_requires_evidence_when_an_unchanged_draft_gains_a_target() -> None:
    first = TopicMemoryProposal(proposal_id="p1", content=_content("first"), evidence_ids=("e1",))
    second = TopicMemoryProposal(proposal_id="p2", content=_content("second"), evidence_ids=("e2",))
    target = TopicMemoryHistoricalSlot(candidate_id="c1", **first.content.model_dump())
    group = TopicMemoryReconcileInput(component_id="group", proposals=(first, second), historical=(target,))
    result = TopicMemoryProposal(content=first.content, candidate_id="c1")
    output = TopicMemoryReconcileOutput(proposals=(result,))
    with pytest.raises(InvalidInferenceOutputError):
        validate_retryable_output(group, output)
    with pytest.raises(TopicMemoryGenerationError, match="invalid_reconciliation"):
        output.normalized_proposals(group)


def test_reconciliation_deduplicates_creates_only_with_identical_content_and_evidence() -> None:
    first = TopicMemoryProposal(proposal_id="p1", content=_content("first"), evidence_ids=("e1",))
    second = TopicMemoryProposal(proposal_id="p2", content=_content("second"), evidence_ids=("e2",))
    group = TopicMemoryReconcileInput(component_id="group", proposals=(first, second))
    merged = TopicMemoryProposal(content=_content("merged"), evidence_ids=("e1", "e2"))
    repeated = merged.model_copy(update={"proposal_id": "p2", "evidence_ids": ("e2", "e1")})
    assert TopicMemoryReconcileOutput(proposals=(merged, repeated)).normalized_proposals(group) == (merged,)
    distinct = merged.model_copy(update={"evidence_ids": ("e1",)})
    assert TopicMemoryReconcileOutput(proposals=(merged, distinct)).normalized_proposals(group) == (merged, distinct)


def test_reconciliation_cannot_invent_proposals_or_cite_evidence_outside_its_group() -> None:
    first = TopicMemoryProposal(proposal_id="p1", content=_content("first"), evidence_ids=("e1",))
    second = TopicMemoryProposal(proposal_id="p2", content=_content("second"), evidence_ids=("e2",))
    group = TopicMemoryReconcileInput(component_id="group", proposals=(first, second))
    merged = TopicMemoryProposal(content=_content("merged"), evidence_ids=("e1", "e2"))
    assert TopicMemoryReconcileOutput(proposals=(merged,)).normalized_proposals(group) == (merged,)
    for invalid in (
        (first, second, merged),
        (merged.model_copy(update={"evidence_ids": ("e3",)}),),
        (merged.model_copy(update={"evidence_ids": ()}),),
    ):
        with pytest.raises(TopicMemoryGenerationError, match="invalid_reconciliation"):
            TopicMemoryReconcileOutput(proposals=invalid).normalized_proposals(group)


def test_planner_collapses_identical_actions_before_requesting_a_correction() -> None:
    value = TopicMemoryPlannerInput(
        probes=tuple(
            TopicMemoryProbeCandidates(probe_id=pid, query=pid, evidence_ids=("e1",), candidate_ids=("x",))
            for pid in ("hours", "fees")
        )
    )
    update = TopicMemoryPlanItem(probe_ids=("hours",), candidate_id="x")
    create = TopicMemoryPlanItem(probe_ids=("fees",), create_separately=True)
    output = TopicMemoryPlannerOutput(items=(update, create, update, create))
    validate_retryable_output(value, output)
    assert output.normalized_items(value) == (update, create)


@pytest.mark.parametrize(
    ("assignments", "feedback"),
    [
        ((("a", "x"), ("a", "y"), ("b", "x"), ("b", "y")), "probe #1 is assigned"),
        ((("a", "x"), ("a", "x"), ("a", "y"), ("b", "y")), "probe #1 is assigned"),
        ((("a", "x"), ("b", "y"), ("b", None)), "probe #2 is assigned"),
        ((("a", "x"), ("a", None), ("b", "x"), ("b", "y")), "at most one matching target"),
        ((("a", "x"), ("a", "y"), ("a", None), ("b", "x")), "at most one matching target"),
        ((("a", "x"), ("a", "y")), "probe #2 is missing"),
        ((("a", "x"), ("b", "private-target")), "candidate listed"),
        ((("a", "x"), ("private-probe", "y")), "supplied probe IDs"),
        ((("a", "x"), ("b", None)), "create_separately"),
    ],
)
def test_planner_correction_identifies_the_rule_without_echoing_model_text(assignments, feedback) -> None:
    value = TopicMemoryPlannerInput(
        probes=tuple(
            TopicMemoryProbeCandidates(
                probe_id=pid, query="private-query", evidence_ids=("e1",), candidate_ids=("x", "y")
            )
            for pid in ("a", "b")
        )
    )
    output = TopicMemoryPlannerOutput(
        items=tuple(TopicMemoryPlanItem(probe_ids=(pid,), candidate_id=target) for pid, target in assignments)
    )
    with pytest.raises(TopicMemoryPlanCorrectionError) as rejected:
        validate_retryable_output(value, output)
    assert feedback in rejected.value.detail
    assert "private-" not in rejected.value.detail
    # Stored demonstrations and non-provider outputs must still pass the strict plan contract.
    with pytest.raises(TopicMemoryGenerationError, match="invalid_plan"):
        output.normalized_items(value)


def test_reconciliation_collapses_exact_repeats_before_checking_the_group_limit() -> None:
    update = TopicMemoryProposal(proposal_id="p1", candidate_id="c1", content=_content("Port"), evidence_ids=("e1",))
    create = TopicMemoryProposal(content=_content("Startup"), evidence_ids=("e2",))
    group = TopicMemoryReconcileInput(component_id="group", proposals=(update, create))
    output = TopicMemoryReconcileOutput(proposals=(create, update, create, update))
    validate_retryable_output(group, output)
    assert output.normalized_proposals(group) == (create, update)

    for change in ({"proposal_id": "p2"}, {"content": create.content}, {"evidence_ids": ("e2",)}):
        distinct = update.model_copy(update=change)
        excess = TopicMemoryReconcileOutput(proposals=(create, update, distinct))
        with pytest.raises(TopicMemoryReconcileOverflowError):
            validate_retryable_output(group, excess)
        with pytest.raises(TopicMemoryGenerationError, match="invalid_reconciliation"):
            excess.normalized_proposals(group)


def test_reconciliation_overflow_feedback_counts_drafts_and_preserves_bindings() -> None:
    update = TopicMemoryProposal(proposal_id="p1", candidate_id="c1", content=_content("Port"), evidence_ids=("e1",))
    create = TopicMemoryProposal(content=_content("Startup"), evidence_ids=("e2",))
    history = TopicMemoryHistoricalSlot(candidate_id="c2", **_content("Cleanup").model_dump())
    group = TopicMemoryReconcileInput(component_id="group", proposals=(update, create), historical=(history,))
    echo = TopicMemoryProposal(candidate_id="c2", content=_content("Cleanup"))
    overflow = TopicMemoryReconcileOutput(proposals=(update, create, echo))
    with pytest.raises(TopicMemoryReconcileOverflowError, match="at most 2 proposals") as rejected:
        validate_retryable_output(group, overflow)
    assert "Omit unchanged history" in rejected.value.detail
    assert "Cleanup" not in rejected.value.detail
    with pytest.raises(TopicMemoryGenerationError, match="invalid_reconciliation"):
        overflow.normalized_proposals(group)

    corrected = TopicMemoryReconcileOutput(proposals=(update, create))
    validate_retryable_output(group, corrected)
    assert corrected.normalized_proposals(group) == (update, create)

    # A missing binding can be corrected within the stage, but cannot be silently dropped.
    missing = TopicMemoryReconcileOutput(proposals=(create,))
    with pytest.raises(TopicMemoryReconcileBindingError, match="keep_candidate_ids"):
        validate_retryable_output(group, missing)
    with pytest.raises(TopicMemoryGenerationError, match="identity_merge"):
        missing.normalized_proposals(group)

    wrong_target = update.model_copy(update={"candidate_id": history.candidate_id})
    output = TopicMemoryReconcileOutput(proposals=(wrong_target, create))
    validate_retryable_output(group, output)
    with pytest.raises(TopicMemoryGenerationError, match="identity_merge"):
        output.normalized_proposals(group)

    unbound = group.model_copy(update={"proposals": (create,)})
    empty = TopicMemoryReconcileOutput()
    validate_retryable_output(unbound, empty)
    assert empty.normalized_proposals(unbound) == ()


@pytest.mark.parametrize("corrected", [True, False])
def test_reconciliation_retries_excess_history_within_the_stage_request_limit(corrected: bool) -> None:
    from pydantic_ai.messages import ModelResponse, TextPart, UserPromptPart
    from pydantic_ai.models.function import FunctionModel

    from powercontext.builtin.inference.pydantic_ai import InferenceLimits, PydanticAIStructuredGenerator

    draft = TopicMemoryProposal(content=_content("Startup"), evidence_ids=("e1",))
    history = TopicMemoryHistoricalSlot(candidate_id="c1", **_content("Cleanup").model_dump())
    group = TopicMemoryReconcileInput(component_id="group", proposals=(draft,), historical=(history,))
    echo = TopicMemoryProposal(candidate_id="c1", content=_content("Cleanup"))
    prompts: list[str] = []

    async def respond(messages, info):
        prompts.append(" ".join(str(part.content) for part in messages[-1].parts if isinstance(part, UserPromptPart)))
        proposals = (draft,) if corrected and "at most 1 proposal" in prompts[-1] else (echo, draft)
        return ModelResponse(parts=[TextPart(TopicMemoryReconcileOutput(proposals=proposals).model_dump_json())])

    generator = PydanticAIStructuredGenerator(
        model=FunctionModel(respond),
        instructions=TOPIC_MEMORY_RECONCILE_INSTRUCTIONS,
        input_type=TopicMemoryReconcileInput,
        output_type=TopicMemoryReconcileOutput,
        output_check=validate_retryable_output,
        limits=InferenceLimits(max_requests=2),
    )
    if corrected:
        result = asyncio.run(generator.generate(group))
        assert result.usage.requests == 2
        assert result.output.normalized_proposals(group) == (draft,)
    else:
        with pytest.raises(TopicMemoryReconcileOverflowError, match="at most 1 proposal"):
            asyncio.run(generator.generate(group))
    assert len(prompts) == 2
    assert "at most 1 proposal" in prompts[-1]


def test_history_selection_applies_threshold_floor_cap_and_stable_exact_binding() -> None:
    async def scenario() -> None:
        manager, profile, sources, topics = await _repositories()
        try:

            def published(artifact_id: str, revision: int = 1) -> PublishedTopicMemory:
                topic = TopicMemory(artifact_id=artifact_id, revision=revision, content=_content(artifact_id))
                return PublishedTopicMemory(
                    topic=topic,
                    published_at=datetime(2026, 1, 1, tzinfo=UTC),
                    is_current=True,
                    current_artifact=topic.as_ref(),
                )

            stored = {
                name: published(name)
                for name in (
                    "alpha",
                    "zulu",
                    "low-1",
                    "low-2",
                    "low-3",
                    *(f"cap-{index:02d}" for index in range(25)),
                )
            }

            class FakeTopics:
                async def search(self, _connection, _scope_id, query, **_kwargs):
                    if query == "stable":
                        ordered = (("zulu", 80.0), ("alpha", 80.0))
                    elif query == "cap":
                        ordered = tuple((f"cap-{index:02d}", 90.0) for index in reversed(range(25)))
                    else:
                        ordered = (
                            ("alpha", 80.0),
                            ("low-1", 60.0),
                            ("low-2", 59.0),
                            ("low-3", 58.0),
                            ("zulu", 57.0),
                        )
                    return TopicMemorySearchResult(
                        mode="fts",
                        hits=tuple(
                            TopicMemorySearchHit(
                                artifact_ref=stored[name].topic.as_ref(),
                                title=name,
                                summary=name,
                                score=score,
                                matched_by=("topic_fts",),
                            )
                            for name, score in ordered
                        ),
                    )

                async def get_exact(self, _connection, _scope_id, ref):
                    return stored[ref.artifact_id]

                async def get_exact_many(self, connection, scope_id, refs):
                    return tuple([await self.get_exact(connection, scope_id, ref) for ref in refs])

            processor = TopicMemoryProcessor(
                database=profile.database,
                sources=sources,
                topics=cast(Any, FakeTopics()),
                stages=_stages(probe=TopicMemoryProbeOutput(), global_output=TopicMemoryGlobalOutput()),
                publisher=TopicMemoryAtomicPublisher(profile.database, sources, topics),
            )
            probes = (
                TopicMemoryProbe(query="stable", evidence_ids=("e1",)),
                TopicMemoryProbe(query="floor", evidence_ids=("e1",)),
            )

            projected, candidates, planner_history = await processor._history("scope-a", probes)

            assert [item.topic.artifact_id for item in candidates.values()] == [
                "alpha",
                "zulu",
                "low-1",
                "low-2",
                "low-3",
            ]
            assert projected[0].query == "stable"
            assert len(projected[1].candidate_ids) == 5
            assert len(planner_history) == 5
            assert candidates["candidate-0001"].topic.as_ref() == stored["alpha"].topic.as_ref()

            cap_projected, cap_candidates, cap_planner_history = await processor._history(
                "scope-a",
                (TopicMemoryProbe(query="cap", evidence_ids=("e1",)),),
            )
            assert len(cap_projected[0].candidate_ids) == 20
            assert len(cap_planner_history) == 20
            assert [item.topic.artifact_id for item in cap_candidates.values()] == [
                f"cap-{index:02d}" for index in range(5, 25)
            ]
        finally:
            await manager.__aexit__(None, None, None)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "global_targets",
    [
        pytest.param(("candidate-0001", "candidate-0001"), id="duplicate-target"),
        pytest.param(("candidate-missing",), id="unknown-target"),
    ],
)
def test_global_structural_ambiguity_falls_back_to_lightweight_planner(
    global_targets: tuple[str, ...],
) -> None:
    async def scenario() -> None:
        manager, profile, sources, _ = await _repositories()
        try:
            historical = TopicMemory(
                artifact_id="topic-history",
                revision=1,
                content=TopicMemoryContent(
                    title="historical title",
                    summary="historical summary",
                    detail="private-full-detail-" + "x" * 20_000,
                ),
            )
            published = PublishedTopicMemory(
                topic=historical,
                published_at=datetime(2026, 1, 1, tzinfo=UTC),
                is_current=True,
                current_artifact=historical.as_ref(),
            )

            class FakeTopics:
                async def search(self, _connection, _scope_id, _query, **_kwargs):
                    return TopicMemorySearchResult(
                        mode="fts",
                        hits=(
                            TopicMemorySearchHit(
                                artifact_ref=historical.as_ref(),
                                title="historical title",
                                summary="historical summary",
                                snippet="bounded matching snippet",
                                score=90,
                                matched_by=("topic_fts",),
                            ),
                        ),
                    )

                async def get_exact(self, _connection, _scope_id, _ref):
                    return published

                async def get_exact_many(self, connection, scope_id, refs):
                    return tuple([await self.get_exact(connection, scope_id, ref) for ref in refs])

            global_proposals = tuple(
                TopicMemoryProposal(
                    candidate_id=target,
                    content=_content(f"global-{index}"),
                    evidence_ids=("evidence-0001",),
                )
                for index, target in enumerate(global_targets)
            )
            stages = _stages(
                probe=TopicMemoryProbeOutput(
                    probes=(
                        TopicMemoryProbe(
                            query="durable history",
                            keywords=("history", "durable"),
                            evidence_ids=("evidence-0001",),
                        ),
                    )
                ),
                global_output=TopicMemoryGlobalOutput(proposals=global_proposals),
                planner=TopicMemoryPlannerOutput(items=(TopicMemoryPlanItem(probe_ids=("probe-0001",)),)),
                evolve=(TopicMemoryEvolveOutput(),),
            )
            processor = TopicMemoryProcessor(
                database=profile.database,
                sources=sources,
                topics=cast(Any, FakeTopics()),
                stages=stages,
                publisher=cast(Any, None),
            )
            evidence = (
                TopicMemoryEvidence(
                    evidence_id="evidence-0001",
                    source_type="note",
                    content="new durable evidence",
                ),
            )

            proposals, _ = await processor._generate("scope-a", evidence)

            assert proposals == ()
            assert len(stages.planner.inputs) == 1
            planner_input = cast(TopicMemoryPlannerInput, stages.planner.inputs[0])
            assert planner_input.probes[0].query == "durable history"
            assert planner_input.probes[0].keywords == ("history", "durable")
            assert planner_input.probes[0].candidate_ids == ("candidate-0001",)
            assert len(planner_input.historical) == 1
            assert planner_input.historical[0].snippet == "bounded matching snippet"
            assert "private-full-detail" not in planner_input.model_dump_json()
        finally:
            await manager.__aexit__(None, None, None)

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("probes", "plan"),
    [
        pytest.param(
            (
                TopicMemoryProbeCandidates(
                    probe_id="probe-0001",
                    query="first",
                    evidence_ids=("evidence-0001",),
                    candidate_ids=("candidate-0001",),
                ),
            ),
            TopicMemoryPlannerOutput(
                items=(
                    TopicMemoryPlanItem(
                        probe_ids=("probe-0001",),
                        candidate_id="candidate-0002",
                    ),
                )
            ),
            id="target-not-returned-for-probe",
        ),
        pytest.param(
            (
                TopicMemoryProbeCandidates(
                    probe_id="probe-0001",
                    query="first",
                    evidence_ids=("evidence-0001",),
                    candidate_ids=("candidate-0001",),
                ),
                TopicMemoryProbeCandidates(
                    probe_id="probe-0002",
                    query="second",
                    evidence_ids=("evidence-0002",),
                    candidate_ids=("candidate-0001",),
                ),
            ),
            TopicMemoryPlannerOutput(
                items=(
                    TopicMemoryPlanItem(
                        probe_ids=("probe-0001",),
                        candidate_id="candidate-0001",
                    ),
                    TopicMemoryPlanItem(probe_ids=("probe-0002",)),
                )
            ),
            id="shared-candidate-split-across-work-items",
        ),
        pytest.param(
            (
                TopicMemoryProbeCandidates(
                    probe_id="probe-0001",
                    query="first",
                    evidence_ids=("evidence-0001",),
                    candidate_ids=("candidate-0001",),
                ),
                TopicMemoryProbeCandidates(
                    probe_id="probe-0002",
                    query="second",
                    evidence_ids=("evidence-0002",),
                    candidate_ids=("candidate-0001",),
                ),
            ),
            TopicMemoryPlannerOutput(
                items=(
                    TopicMemoryPlanItem(probe_ids=("probe-0001",), candidate_id="candidate-0001"),
                    TopicMemoryPlanItem(probe_ids=("probe-0001",), candidate_id="candidate-0001"),
                )
            ),
            id="duplicate-assignment-cannot-mask-missing-probe",
        ),
    ],
)
def test_planner_rejects_unbound_or_inconsistently_split_targets(
    probes: tuple[TopicMemoryProbeCandidates, ...],
    plan: TopicMemoryPlannerOutput,
) -> None:
    async def scenario() -> None:
        stages = _stages(
            probe=TopicMemoryProbeOutput(),
            global_output=TopicMemoryGlobalOutput(),
            planner=plan,
        )
        processor = TopicMemoryProcessor(
            database=cast(Any, None),
            sources=cast(Any, None),
            topics=cast(Any, None),
            stages=stages,
            publisher=cast(Any, None),
        )
        evidence = tuple(
            TopicMemoryEvidence(
                evidence_id=f"evidence-{index:04d}",
                source_type="note",
                content=f"evidence {index}",
            )
            for index in range(1, len(probes) + 1)
        )

        with pytest.raises(TopicMemoryGenerationError, match="invalid_plan"):
            await processor._plan(
                probes,
                (),
                evidence,
                cast(Any, {"candidate-0001": object(), "candidate-0002": object()}),
            )

    asyncio.run(scenario())


def test_planner_allows_independent_candidate_components() -> None:
    from dataclasses import replace

    async def scenario() -> None:
        second_finished = asyncio.Event()

        class Evolver:
            async def generate(self, value: TopicMemoryEvolveInput, /):
                item = value.evidence[0]
                if item.content == "first":
                    await asyncio.wait_for(second_finished.wait(), timeout=5)
                else:
                    second_finished.set()
                proposal = TopicMemoryProposal(
                    content=TopicMemoryContent(title=item.content, summary="summary", detail="detail"),
                    evidence_ids=(item.evidence_id,),
                )
                return GenerationResult(output=TopicMemoryEvolveOutput(proposal=proposal))

        probes = (
            TopicMemoryProbeCandidates(
                probe_id="probe-0001",
                query="first",
                evidence_ids=("evidence-0001",),
                candidate_ids=("candidate-0001",),
            ),
            TopicMemoryProbeCandidates(
                probe_id="probe-0002",
                query="second",
                evidence_ids=("evidence-0002",),
                candidate_ids=("candidate-0002",),
            ),
        )
        stages = _stages(
            probe=TopicMemoryProbeOutput(),
            global_output=TopicMemoryGlobalOutput(),
            planner=TopicMemoryPlannerOutput(
                items=(
                    TopicMemoryPlanItem(probe_ids=("probe-0001",)),
                    TopicMemoryPlanItem(probe_ids=("probe-0002",)),
                )
            ),
        )
        evidence = (
            TopicMemoryEvidence(evidence_id="evidence-0001", source_type="note", content="first"),
            TopicMemoryEvidence(evidence_id="evidence-0002", source_type="note", content="second"),
        )

        async with SQLiteProfile.open(SQLiteConfig(), tables=()) as profile:
            processor = TopicMemoryProcessor(
                database=profile.database,
                sources=cast(Any, None),
                topics=cast(Any, None),
                stages=replace(stages, evolver=Evolver()),
                generation_concurrency=2,
                publisher=cast(Any, None),
            )
            proposals, _, _ = await processor._plan(
                probes, (), evidence, cast(Any, {"candidate-0001": object(), "candidate-0002": object()})
            )
        assert [item.content.title for item in proposals] == ["first", "second"]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("hits", "targets", "expected"),
    [
        pytest.param((("a",), ("b",)), (None, None), ((None, ("e1",)), (None, ("e2",))), id="independent"),
        pytest.param((("x",), ("x",)), (None, None), ((None, ("e1",)), (None, ("e2",))), id="shared-unused"),
        pytest.param(
            (("a",), ("a", "b"), ("b",)),
            (None, None, None),
            ((None, ("e1",)), (None, ("e2",)), (None, ("e3",))),
            id="overlapping-chain-unused",
        ),
        pytest.param((("a", "x"), ("b", "x")), ("a", "b"), (("a", ("e1",)), ("b", ("e2",))), id="distinct-updates"),
        pytest.param(
            (("a", "x", "b"), ("b", "x", "a")), ("a", "b"), (("a", ("e1",)), ("b", ("e2",))), id="cross-matches"
        ),
        pytest.param((("a", "x"), ("b", "x")), ("x", "x"), (("x", ("e1", "e2")),), id="one-shared-update"),
    ],
)
def test_planner_combines_only_updates_to_the_same_selected_target(hits, targets, expected) -> None:
    async def scenario() -> None:
        probes = tuple(
            TopicMemoryProbeCandidates(
                probe_id=f"p{index}",
                query=f"query {index}",
                evidence_ids=(f"e{index}",),
                candidate_ids=candidates,
            )
            for index, candidates in enumerate(hits, 1)
        )
        history = {}
        for key in {candidate for probe in probes for candidate in probe.candidate_ids}:
            topic = TopicMemory(artifact_id=key, revision=1, content=_content(key))
            history[key] = PublishedTopicMemory(
                topic=topic,
                published_at=datetime(2026, 1, 1, tzinfo=UTC),
                is_current=True,
                current_artifact=topic.as_ref(),
            )
        stages = _stages(
            probe=TopicMemoryProbeOutput(),
            global_output=TopicMemoryGlobalOutput(),
            planner=TopicMemoryPlannerOutput(
                items=tuple(
                    TopicMemoryPlanItem(probe_ids=(probe.probe_id,), candidate_id=target)
                    for probe, target in zip(probes, targets, strict=True)
                )
            ),
            evolve=tuple(TopicMemoryEvolveOutput() for _ in expected),
        )
        processor = TopicMemoryProcessor(
            database=cast(Any, None),
            sources=cast(Any, None),
            topics=cast(Any, None),
            stages=stages,
            publisher=cast(Any, None),
        )
        evidence = tuple(
            TopicMemoryEvidence(evidence_id=f"e{index}", source_type="note", content=f"fact {index}")
            for index in range(1, len(hits) + 1)
        )

        proposals, _, _ = await processor._plan(probes, (), evidence, history)
        assert proposals == ()
        assert (
            tuple(
                (
                    item.historical.candidate_id if item.historical else None,
                    tuple(source.evidence_id for source in item.evidence),
                )
                for item in stages.evolver.inputs
            )
            == expected
        )

    asyncio.run(scenario())


def test_planner_keeps_separate_assignments_for_an_update_and_create_from_one_source() -> None:
    probes = tuple(
        TopicMemoryProbeCandidates(
            probe_id=pid, query=query, keywords=("Museum",), evidence_ids=("e1",), candidate_ids=("c1",)
        )
        for pid, query in (("p1", "Opening hours"), ("p2", "Ticket price"))
    )
    topic = TopicMemory(artifact_id="hours", revision=1, content=_content("Opening hours"))
    history = PublishedTopicMemory(
        topic=topic, published_at=datetime(2026, 1, 1, tzinfo=UTC), is_current=True, current_artifact=topic.as_ref()
    )
    stages = _stages(
        probe=TopicMemoryProbeOutput(),
        global_output=TopicMemoryGlobalOutput(ambiguous=True),
        planner=TopicMemoryPlannerOutput(
            items=(
                TopicMemoryPlanItem(probe_ids=("p1",), candidate_id="c1"),
                TopicMemoryPlanItem(probe_ids=("p2",), create_separately=True),
            )
        ),
        evolve=tuple(TopicMemoryEvolveOutput(proposal=TopicMemoryProposal(content=_content(p.query))) for p in probes),
    )
    processor = TopicMemoryProcessor(
        database=cast(Any, None),
        sources=cast(Any, None),
        topics=cast(Any, None),
        stages=stages,
        publisher=cast(Any, None),
    )
    evidence = TopicMemoryEvidence(evidence_id="e1", source_type="note", content="Open after noon. Tickets cost 10.")
    proposals, _, _ = asyncio.run(processor._plan(probes, (), (evidence,), {"c1": history}))
    assert [(item.candidate_id, item.evidence_ids) for item in proposals] == [("c1", ("e1",)), (None, ("e1",))]
    assert [item.focus for item in stages.evolver.inputs] == [("Opening hours",), ("Ticket price",)]


@pytest.mark.parametrize("fallback", [None, ("Museum",), ()], ids=["keywords", "query-only", "no-focus"])
def test_shared_source_focus_distinguishes_identical_queries_within_budget(fallback) -> None:
    from dataclasses import replace

    source = TopicMemoryEvidence(evidence_id="e1", source_type="note", content="Parking is free. Tickets cost 10.")
    probes = tuple(
        TopicMemoryProbeCandidates(probe_id=pid, query="Museum", keywords=(term,), evidence_ids=("e1",))
        for pid, term in (("p1", "parking"), ("p2", "tickets"))
    )
    stages = _stages(
        probe=TopicMemoryProbeOutput(),
        global_output=TopicMemoryGlobalOutput(ambiguous=True),
        planner=TopicMemoryPlannerOutput(
            items=tuple(TopicMemoryPlanItem(probe_ids=(p.probe_id,)) for p in reversed(probes))
        ),
        evolve=(TopicMemoryEvolveOutput(), TopicMemoryEvolveOutput()),
    )
    if fallback is not None:
        allowed = TopicMemoryEvolveInput(work_id="work-0001", evidence=(source,), focus=fallback)
        limit = stages.estimator.estimate(f"evolve\n{allowed.model_dump_json()}")
        stages = replace(stages, stage_input_tokens_limits={"evolve": limit})
    processor = TopicMemoryProcessor(
        database=cast(Any, None),
        sources=cast(Any, None),
        topics=cast(Any, None),
        stages=stages,
        publisher=cast(Any, None),
    )
    asyncio.run(processor._plan(probes, (), (source,), {}))
    for request, probe in zip(stages.evolver.inputs, reversed(probes), strict=True):
        assert request.evidence == (source,)
        if fallback is None:
            focus = " ".join(request.focus)
            assert probe.query in focus
            assert {term for term in ("parking", "tickets") if term in focus} == set(probe.keywords)
        else:
            assert request.focus == fallback


@pytest.mark.parametrize("shared", [False, True], ids=["chain", "common-hit"])
def test_planner_uses_unbound_components_when_preview_cannot_fit(shared) -> None:
    async def scenario() -> None:
        probes = (
            TopicMemoryProbeCandidates(
                probe_id="probe-0001",
                query="甲" * 8_192,
                evidence_ids=("evidence-0001",),
                candidate_ids=("candidate-0001",),
            ),
            TopicMemoryProbeCandidates(
                probe_id="probe-0002",
                query="乙" * 8_192,
                evidence_ids=("evidence-0002",),
                candidate_ids=("candidate-0001", "candidate-0002"),
            ),
            TopicMemoryProbeCandidates(
                probe_id="probe-0003",
                query="丙" * 8_192,
                evidence_ids=("evidence-0003",),
                candidate_ids=("candidate-0001",) if shared else ("candidate-0002",),
            ),
        )
        stages = _stages(
            probe=TopicMemoryProbeOutput(),
            global_output=TopicMemoryGlobalOutput(),
            evolve=(TopicMemoryEvolveOutput(),),
            limit=1_000,
        )
        processor = TopicMemoryProcessor(
            database=cast(Any, None),
            sources=cast(Any, None),
            topics=cast(Any, None),
            stages=stages,
            publisher=cast(Any, None),
        )
        evidence = tuple(
            TopicMemoryEvidence(
                evidence_id=f"evidence-{index:04d}",
                source_type="note",
                content=f"evidence {index}",
            )
            for index in range(1, 4)
        )

        proposals, _, _ = await processor._plan(
            probes,
            (),
            evidence,
            cast(Any, {"candidate-0001": object(), "candidate-0002": object()}),
        )
        assert proposals == ()
        assert stages.planner.inputs == []
        evolve_input = cast(TopicMemoryEvolveInput, stages.evolver.inputs[0])
        assert evolve_input.historical is None
        assert tuple(item.evidence_id for item in evolve_input.evidence) == (
            "evidence-0001",
            "evidence-0002",
            "evidence-0003",
        )

    asyncio.run(scenario())


def test_planner_bounds_twenty_legal_cjk_previews_before_provider_call() -> None:
    async def scenario() -> None:
        probes = tuple(
            TopicMemoryProbeCandidates(
                probe_id=f"probe-{index:04d}",
                query="查询" * 4_096,
                keywords=("关键词" * 4_096,),
                evidence_ids=(f"evidence-{index:04d}",),
            )
            for index in range(1, 21)
        )
        history = tuple(
            TopicMemoryHistoricalPreview(
                candidate_id=f"candidate-{index:04d}",
                title="标题" * 256,
                summary="摘要" * 4_000,
                snippet="片段" * 4_000,
            )
            for index in range(1, 21)
        )
        plan = TopicMemoryPlannerOutput(
            items=tuple(TopicMemoryPlanItem(probe_ids=(f"probe-{index:04d}",)) for index in range(1, 21))
        )
        stages = _stages(
            probe=TopicMemoryProbeOutput(),
            global_output=TopicMemoryGlobalOutput(),
            planner=plan,
            evolve=tuple(TopicMemoryEvolveOutput() for _ in range(20)),
        )
        processor = TopicMemoryProcessor(
            database=cast(Any, None),
            sources=cast(Any, None),
            topics=cast(Any, None),
            stages=stages,
            publisher=cast(Any, None),
        )
        evidence = tuple(
            TopicMemoryEvidence(
                evidence_id=f"evidence-{index:04d}",
                source_type="note",
                content=f"evidence {index}",
            )
            for index in range(1, 21)
        )

        proposals, _, _ = await processor._plan(probes, history, evidence, {})
        assert proposals == ()

        planner_input = cast(TopicMemoryPlannerInput, stages.planner.inputs[0])
        assert stages.fits(planner_input, "planner")
        assert all(len(item.query) <= 512 for item in planner_input.probes)
        assert all(sum(map(len, item.keywords)) <= 512 for item in planner_input.probes)
        assert all(
            max(len(item.title), len(item.summary), len(item.snippet or "")) <= 512 for item in planner_input.historical
        )

    asyncio.run(scenario())


@pytest.mark.parametrize("shared_initial_only", [False, True])
def test_related_coordination_caps_candidate_union_by_retrieval_score(shared_initial_only: bool) -> None:
    async def scenario() -> None:
        manager, profile, sources, _ = await _repositories()
        published = {
            f"history-{index:04d}": PublishedTopicMemory(
                topic=TopicMemory(
                    artifact_id=f"history-{index:04d}",
                    revision=1,
                    content=_content(f"history-{index:04d}"),
                ),
                published_at=datetime(2026, 1, 1, tzinfo=UTC),
                is_current=True,
                current_artifact=TopicMemory(
                    artifact_id=f"history-{index:04d}",
                    revision=1,
                    content=_content(f"history-{index:04d}"),
                ).as_ref(),
            )
            for index in range(1, 22)
        }

        class FakeTopics:
            def __init__(self) -> None:
                self.calls = 0

            async def search(self, _connection, _scope_id, _query, **_kwargs):
                self.calls += 1
                # The two searches overlap on history-0005..0020. First-batch
                # scores decay with the index while second-batch scores grow, so
                # the shared candidates peak mid-range: keeping the maximum
                # per-candidate score drops history-0013, while first-score or
                # candidate-id ranking would both drop history-0021 instead.
                selected = range(1, 21) if self.calls == 1 else range(5, 22)
                if shared_initial_only:
                    selected = range(1, 12) if self.calls == 1 else range(12, 22)
                return TopicMemorySearchResult(
                    mode="fts",
                    hits=tuple(
                        TopicMemorySearchHit(
                            artifact_ref=published[f"history-{index:04d}"].topic.as_ref(),
                            title=f"history {index}",
                            summary="shared durable state",
                            score=float((81 - index) if self.calls == 1 else (55 + index)),
                            matched_by=("topic_fts",),
                        )
                        for index in selected
                    ),
                )

            async def get_exact(self, _connection, _scope_id, ref):
                return published[ref.artifact_id]

            async def get_exact_many(self, connection, scope_id, refs):
                return tuple([await self.get_exact(connection, scope_id, ref) for ref in refs])

        try:
            evidence = (
                TopicMemoryEvidence(evidence_id="evidence-0001", source_type="note", content="first"),
                TopicMemoryEvidence(evidence_id="evidence-0002", source_type="note", content="second"),
            )
            proposals = (
                TopicMemoryProposal(
                    content=TopicMemoryContent(title="Trains", summary="Rail", detail="Commute"),
                    evidence_ids=("evidence-0001",),
                ),
                TopicMemoryProposal(
                    content=TopicMemoryContent(title="Cycling", summary="Bikes", detail="Storage"),
                    evidence_ids=("evidence-0002",),
                ),
            )
            stages = _stages(
                probe=TopicMemoryProbeOutput(),
                global_output=TopicMemoryGlobalOutput(),
                reconcile=(TopicMemoryReconcileOutput(), TopicMemoryReconcileOutput()),
            )
            processor = TopicMemoryProcessor(
                database=profile.database,
                sources=sources,
                topics=cast(Any, FakeTopics()),
                stages=stages,
                publisher=cast(Any, None),
            )

            candidates: dict[str, PublishedTopicMemory] = {}
            initial_hits = (frozenset({"shared"}),) * 2 if shared_initial_only else ()
            await processor._coordinate("scope-a", proposals, candidates, evidence, initial_hits=initial_hits)

            if shared_initial_only:
                # A combined group would drop one of the two searches' 21 distinct hits.
                assert [{item.title for item in request.historical} for request in stages.reconciler.inputs] == [
                    {f"history-{index:04d} topic" for index in indices} for indices in (range(1, 12), range(12, 22))
                ]
                return

            # Every discovered related Topic stays reachable; the per-component
            # ranking keeps each reconcile input at the stage limit of 20. The two
            # overlapping searches put both proposals in one component of 21
            # related candidates; the shared ones must keep their highest score,
            # so the dropped candidate is history-0013 — different from what
            # first-score ranking or candidate-id ranking would drop (both would
            # drop history-0021 instead).
            assert len(candidates) == 21
            assert len(stages.reconciler.inputs) == 1
            history = stages.reconciler.inputs[0].historical
            assert len(history) == 20
            assert {item.title for item in history} == {
                f"history-{index:04d} topic" for index in range(1, 22) if index != 13
            }
        finally:
            await manager.__aexit__(None, None, None)

    asyncio.run(scenario())


def test_related_coordination_fails_closed_and_keeps_cursor_when_history_exceeds_budget() -> None:
    async def scenario() -> None:
        manager, profile, sources, _ = await _repositories()
        historical = TopicMemory(
            artifact_id="history-large",
            revision=1,
            content=TopicMemoryContent(
                title="large history",
                summary="shared durable state",
                detail="界" * 125_000,
            ),
        )
        published = PublishedTopicMemory(
            topic=historical,
            published_at=datetime(2026, 1, 1, tzinfo=UTC),
            is_current=True,
            current_artifact=historical.as_ref(),
        )

        try:
            async with profile.database.transaction() as connection:
                await sources.add(
                    connection,
                    "scope-a",
                    NoteSource(
                        name="new-state",
                        materialization=SourceMaterialization.CAPTURED,
                        body="new shared state",
                    ),
                )
                await hold_claim(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING, "worker-a")

            class FakeTopics:
                def __init__(self) -> None:
                    self.calls = 0

                async def search(self, _connection, _scope_id, _query, **_kwargs):
                    self.calls += 1
                    hits = ()
                    if self.calls == 2:
                        hits = (
                            TopicMemorySearchHit(
                                artifact_ref=historical.as_ref(),
                                title=historical.content.title,
                                summary=historical.content.summary,
                                score=90,
                                matched_by=("topic_fts",),
                            ),
                        )
                    return TopicMemorySearchResult(mode="fts", hits=hits)

                async def get_exact(self, _connection, _scope_id, _ref):
                    return published

                async def get_exact_many(self, connection, scope_id, refs):
                    return tuple([await self.get_exact(connection, scope_id, ref) for ref in refs])

            class UnexpectedPublisher:
                async def publish(self, *_args, **_kwargs):
                    raise AssertionError("unexpected publish")  # noqa: TRY003

            def unexpected_id() -> str:
                raise AssertionError("unexpected identity")  # noqa: TRY003

            proposal = TopicMemoryProposal(content=_content("shared"), evidence_ids=("evidence-0001",))
            stages = _stages(
                probe=TopicMemoryProbeOutput(
                    probes=(TopicMemoryProbe(query="shared durable state", evidence_ids=("evidence-0001",)),)
                ),
                global_output=TopicMemoryGlobalOutput(proposals=(proposal,)),
            )
            processor = TopicMemoryProcessor(
                database=profile.database,
                sources=sources,
                topics=cast(Any, FakeTopics()),
                stages=stages,
                publisher=cast(Any, UnexpectedPublisher()),
                id_factory=unexpected_id,
            )

            with pytest.raises(TopicMemoryGenerationError, match="input_budget_exceeded") as raised:
                await processor.process(_assignment())

            diagnostics = classify_processing_error(raised.value)
            assert diagnostics is not None
            assert diagnostics.stage is ProcessingStage.BUSINESS_VALIDATION
            assert diagnostics.reason is ProcessingFailureReason.CONTEXT_OVERFLOW
            assert diagnostics.estimated_input_tokens is not None
            assert diagnostics.effective_budget is not None
            assert diagnostics.estimated_input_tokens > diagnostics.effective_budget
            assert diagnostics.token_estimator_id is not None
            assert diagnostics.failure_location is not None

            assert stages.reconciler.inputs == []
            async with profile.database.transaction() as connection:
                cursor = await SourceCursorRepository().load(
                    connection,
                    "scope-a",
                    TOPIC_MEMORY_SOURCE_WINDOW_BINDING,
                )
            assert cursor is None
        finally:
            await manager.__aexit__(None, None, None)

    asyncio.run(scenario())


async def _union_over_stage_contract_setup():
    """Window whose coordinate phase selects 20 of 21 related historical Topics."""
    manager, profile, sources, repository = await _repositories()
    published = {
        f"history-{index:04d}": PublishedTopicMemory(
            topic=TopicMemory(
                artifact_id=f"history-{index:04d}",
                revision=1,
                content=_content(f"history-{index:04d}"),
            ),
            published_at=datetime(2026, 1, 1, tzinfo=UTC),
            is_current=True,
            current_artifact=TopicMemory(
                artifact_id=f"history-{index:04d}",
                revision=1,
                content=_content(f"history-{index:04d}"),
            ).as_ref(),
        )
        for index in range(1, 22)
    }

    class FakeTopics:
        def __init__(self) -> None:
            self.calls = 0

        async def search(self, _connection, _scope_id, _query, **_kwargs):
            self.calls += 1
            hits = ()
            if self.calls == 2:
                hits = tuple(
                    TopicMemorySearchHit(
                        artifact_ref=published[f"history-{index:04d}"].topic.as_ref(),
                        title=f"history {index}",
                        summary="shared durable state",
                        score=90,
                        matched_by=("topic_fts",),
                    )
                    for index in range(1, 22)
                )
            return TopicMemorySearchResult(mode="fts", hits=hits)

        async def get_exact(self, _connection, _scope_id, ref):
            return published[ref.artifact_id]

        async def get_exact_many(self, connection, scope_id, refs):
            return tuple([await self.get_exact(connection, scope_id, ref) for ref in refs])

    async with profile.database.transaction() as connection:
        await sources.add(
            connection,
            "scope-a",
            NoteSource(
                name="new-state",
                materialization=SourceMaterialization.CAPTURED,
                body="new shared state",
            ),
        )
        await hold_claim(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING, "worker-a")

    topics = FakeTopics()
    proposal = TopicMemoryProposal(content=_content("shared"), evidence_ids=("evidence-0001",))
    probe = TopicMemoryProbeOutput(
        probes=(TopicMemoryProbe(query="shared durable state", evidence_ids=("evidence-0001",)),)
    )
    global_output = TopicMemoryGlobalOutput(proposals=(proposal,))
    stages = TopicMemoryStageSet(
        probe=_RepeatingGenerator(probe),
        global_evolver=_RepeatingGenerator(global_output),
        planner=_QueueGenerator(),
        evolver=_QueueGenerator(),
        temporary=_QueueGenerator(),
        reconciler=_RepeatingGenerator(TopicMemoryReconcileOutput()),
        estimator=character_token_estimator(),
        input_tokens_limit=100_000,
    )
    publisher = cast(Any, TopicMemoryAtomicPublisher(profile.database, sources, repository))
    processor = TopicMemoryProcessor(
        database=profile.database,
        sources=sources,
        topics=cast(Any, topics),
        stages=stages,
        publisher=publisher,
    )
    return manager, profile, topics, processor, _assignment()


async def _budget_row(profile):
    async with profile.database.transaction() as connection:
        row = (await connection.execute(select(TOPIC_MEMORY_WORK_BUDGETS_TABLE))).mappings().one_or_none()
        return None if row is None else dict(row)


def test_full_initial_history_does_not_block_a_distinct_second_pass_match() -> None:
    """A full initial history leaves the second-retrieval safeguard intact.

    Every initial candidate is unrelated to the generated CREATE, so the probe's
    first search fills all 20 candidate slots; the CREATE's secondary search then
    finds the one existing Topic the proposal actually targets. That match must
    reach the reconcile stage and be updated in place, not skipped in favor of
    unrelated unbound candidates and re-published as a duplicate.
    """

    async def scenario() -> None:
        manager, profile, sources, repository = await _repositories()
        published: dict[str, PublishedTopicMemory] = {}
        try:
            async with profile.database.transaction() as connection:
                seed = await sources.add(
                    connection,
                    "scope-a",
                    NoteSource(name="history-seed", materialization=SourceMaterialization.CAPTURED, body="seed"),
                )
                for artifact_id in (f"history-{index:04d}" for index in range(1, 21)):
                    published[artifact_id] = await repository.publish_create(
                        connection,
                        "scope-a",
                        artifact_id,
                        TopicMemoryDraft(content=_content(artifact_id), sources=(seed.ref,)),
                        prepare_topic_memory_projection(_content(artifact_id)),
                    )
                published["retention-policy"] = await repository.publish_create(
                    connection,
                    "scope-a",
                    "retention-policy",
                    TopicMemoryDraft(content=_content("retention-policy", term="retention"), sources=(seed.ref,)),
                    prepare_topic_memory_projection(_content("retention-policy", term="retention")),
                )

            class FakeTopics:
                def __init__(self) -> None:
                    self.calls = 0

                async def search(self, _connection, _scope_id, _query, **_kwargs):
                    self.calls += 1
                    if self.calls == 1:
                        selected = tuple(f"history-{index:04d}" for index in range(1, 21))
                    else:
                        selected = ("retention-policy",)
                    return TopicMemorySearchResult(
                        mode="fts",
                        hits=tuple(
                            TopicMemorySearchHit(
                                artifact_ref=published[artifact].topic.as_ref(),
                                title=artifact,
                                summary=f"{artifact} state is durable",
                                score=100,
                                matched_by=("topic_fts",),
                            )
                            for artifact in selected
                        ),
                    )

                async def get_exact(self, connection, scope_id, ref):
                    return await repository.get_exact(connection, scope_id, ref)

                async def get_exact_many(self, connection, scope_id, refs):
                    return tuple([await self.get_exact(connection, scope_id, ref) for ref in refs])

            topics = FakeTopics()
            proposal = TopicMemoryProposal(content=_content("shared"), evidence_ids=("evidence-0001",))

            class EchoingReconciler:
                """Bind the CREATE to the single historical slot the component receives."""

                def __init__(self) -> None:
                    self.inputs: list[object] = []

                async def generate(self, value, /) -> GenerationResult[TopicMemoryReconcileOutput]:
                    self.inputs.append(value)
                    member = value.proposals[0]
                    output = member.model_copy(update={"candidate_id": value.historical[0].candidate_id})
                    return GenerationResult(output=TopicMemoryReconcileOutput(proposals=(output,)))

            reconciler = EchoingReconciler()
            stages = TopicMemoryStageSet(
                probe=_QueueGenerator(
                    TopicMemoryProbeOutput(
                        probes=(TopicMemoryProbe(query="shared durable state", evidence_ids=("evidence-0001",)),)
                    )
                ),
                global_evolver=_QueueGenerator(TopicMemoryGlobalOutput(proposals=(proposal,))),
                planner=_QueueGenerator(),
                evolver=_QueueGenerator(),
                temporary=_QueueGenerator(),
                reconciler=cast(Any, reconciler),
                estimator=character_token_estimator(),
                input_tokens_limit=100_000,
            )
            async with profile.database.transaction() as connection:
                await sources.add(
                    connection,
                    "scope-a",
                    NoteSource(
                        name="new-state",
                        materialization=SourceMaterialization.CAPTURED,
                        body="new shared state",
                    ),
                )
                await hold_claim(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING, "worker-a")
            processor = TopicMemoryProcessor(
                database=profile.database,
                sources=sources,
                topics=cast(Any, topics),
                stages=stages,
                publisher=cast(Any, TopicMemoryAtomicPublisher(profile.database, sources, repository)),
                id_factory=lambda: "created",
            )
            assert (await processor.process(_assignment())).outcome.value == "succeeded"
            assert topics.calls >= 2
            async with profile.database.transaction() as connection:
                current = await repository.browse_current(connection, "scope-a", limit=100)
            titles = {item.artifact_ref.artifact_id for item in current}
            assert titles == {f"history-{index:04d}" for index in range(1, 21)} | {"retention-policy"}
            assert "created" not in titles
            # The window updated the existing Topic in place rather than silently
            # publishing nothing; the CREATE bound to the second-pass match.
            retention = next(item for item in current if item.artifact_ref.artifact_id == "retention-policy")
            assert retention.artifact_ref.revision == 2
        finally:
            await manager.__aexit__(None, None, None)

    asyncio.run(scenario())


def test_oversized_related_history_candidate_union_publishes_the_window() -> None:
    """A bounded candidate union lets the reconcile stage and cursor advance."""

    async def scenario() -> None:
        manager, profile, topics, processor, assignment = await _union_over_stage_contract_setup()
        try:
            assert (await processor.process(assignment)).outcome.value == "succeeded"
            assert topics.calls >= 2
            assert await _budget_row(profile) is None
            async with profile.database.transaction() as connection:
                cursor = await SourceCursorRepository().load(
                    connection,
                    "scope-a",
                    TOPIC_MEMORY_SOURCE_WINDOW_BINDING,
                )
            assert cursor is not None and cursor.cursor.sequence == 1
        finally:
            await manager.__aexit__(None, None, None)

    asyncio.run(scenario())


def test_recorded_rejections_stay_bounded_by_the_attempt_ceiling() -> None:
    """A recorded cause survives diagnosis, not the ceiling that bounds its retries."""

    recorded = {"failure_code": "related_history_limit", "requests": 0, "tokens": 0}
    assert exhausted_reason({**recorded, "attempts": MAX_TOPIC_MEMORY_WORK_ATTEMPTS - 1}) == ""
    # Exhaustion names the rejection that kept recurring rather than the bare ceiling.
    assert exhausted_reason({**recorded, "attempts": MAX_TOPIC_MEMORY_WORK_ATTEMPTS}) == "related_history_limit"
    # An input-decided rejection still ends the frontier on its first attempt.
    decides = {**recorded, "failure_code": "source_complexity_limit", "attempts": 1}
    assert exhausted_reason(decides) == "source_complexity_limit"


def test_probe_query_is_bounded_before_embedding_and_repository_io() -> None:
    async def scenario() -> None:
        manager, profile, sources, _ = await _repositories()
        observed_queries: list[str] = []
        embedded_documents: list[str] = []
        embedded_queries: list[str] = []

        class FakeTopics:
            async def search(self, _connection, _scope_id, query, **_kwargs):
                observed_queries.append(query)
                return TopicMemorySearchResult(mode="fts")

        class RecordingEmbedding:
            profile = None

            async def embed(self, texts: tuple[str, ...], /) -> EmbeddingResult:
                embedded_documents.extend(texts)
                return EmbeddingResult(vectors=tuple((1.0, 0.0) for _ in texts))

            async def embed_query(self, texts: tuple[str, ...], /) -> EmbeddingResult:
                embedded_queries.extend(texts)
                return EmbeddingResult(vectors=tuple((1.0, 0.0) for _ in texts))

        try:
            processor = TopicMemoryProcessor(
                database=profile.database,
                sources=sources,
                topics=cast(Any, FakeTopics()),
                stages=_stages(probe=TopicMemoryProbeOutput(), global_output=TopicMemoryGlobalOutput()),
                publisher=cast(Any, None),
                embedding_model=cast(EmbeddingModel, RecordingEmbedding()),
            )
            query = "部署环境" * 2_048
            keywords = tuple(f"keyword-{index}" for index in range(MAX_TOPIC_MEMORY_QUERY_TERMS))

            await processor._history(
                "scope-a",
                (TopicMemoryProbe(query=query, keywords=keywords, evidence_ids=("evidence-0001",)),),
            )

            assert observed_queries != embedded_queries
            assert embedded_documents == []
            assert len(observed_queries[0]) <= MAX_TOPIC_MEMORY_QUERY_LENGTH
            assert len(embedded_queries[0]) <= MAX_TOPIC_MEMORY_QUERY_LENGTH
            assert embedded_queries[0].startswith("部署环境")
            assert "u_" not in embedded_queries[0]
            assert "b_" not in embedded_queries[0]
            terms = analyze_text(observed_queries[0]).split()
            assert len(set(terms)) <= MAX_TOPIC_MEMORY_QUERY_TERMS
        finally:
            await manager.__aexit__(None, None, None)

    asyncio.run(scenario())


def test_selector_closes_read_transaction_and_runs_estimator_off_loop() -> None:
    async def scenario() -> None:
        manager, profile, sources, _ = await _repositories()
        started = threading.Event()
        release = threading.Event()
        calls = 0

        def count(text: str) -> int:
            nonlocal calls
            calls += 1
            started.set()
            release.wait(timeout=2)
            return calls * 40

        try:
            async with profile.database.transaction() as connection:
                for index in range(3):
                    await sources.add(
                        connection,
                        "scope-a",
                        NoteSource(
                            name=f"note-{index}",
                            materialization=SourceMaterialization.CAPTURED,
                            body="evidence",
                        ),
                    )
            selector = TopicMemoryWindowSelector(
                profile.database,
                sources,
                TokenEstimator(character_token_estimator().profile, count),
                context_window_tokens=100,
            )
            task = asyncio.create_task(selector.select("scope-a", 0, 3))
            assert await asyncio.to_thread(started.wait, 2)
            await asyncio.sleep(0)
            async with profile.database.transaction() as connection:
                assert await sources.journal_position(connection, "scope-a") == 3
            release.set()
            assert await task == 2
        finally:
            release.set()
            await manager.__aexit__(None, None, None)

    asyncio.run(scenario())


@pytest.mark.parametrize("only_lineage", [False, True])
def test_topic_windows_exclude_lineage_only_sources_and_advance_the_full_journal(only_lineage: bool) -> None:
    async def scenario() -> None:
        manager, profile, _, topics = await _repositories()
        sources = SourceRepository((CONTENT_SOURCE_ADAPTER,))
        estimates: list[str] = []

        def estimate(value: str) -> int:
            estimates.append(value)
            return 1

        try:
            async with profile.database.transaction() as connection:
                for position in range(3):
                    lineage_only = only_lineage or position != 1
                    await sources.add(
                        connection,
                        "scope-a",
                        ContentSource(
                            name=f"source-{position}",
                            materialization=SourceMaterialization.CAPTURED,
                            content="private-lineage-sentinel" if lineage_only else "eligible source",
                            internal=ContentSourceInternal(
                                role="lineage_only",
                                operation="artifact_create",
                                target=ContentSourceTarget(
                                    scope_id="scope-a", family="profile", artifact_id="profile", revision=1
                                ),
                            )
                            if lineage_only
                            else None,
                        ),
                    )
                await hold_claim(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING, "worker-a")
            estimator = TokenEstimator(character_token_estimator().profile, estimate)
            selector = TopicMemoryWindowSelector(profile.database, sources, estimator, context_window_tokens=125_000)
            assert await selector.select("scope-a", 0, 3) == 3
            stages = _stages(
                probe=TopicMemoryProbeOutput(probes=(TopicMemoryProbe(query="eligible"),)),
                global_output=TopicMemoryGlobalOutput(proposals=(TopicMemoryProposal(content=_content("eligible")),)),
                estimator=estimator,
            )
            processor = TopicMemoryProcessor(
                database=profile.database,
                sources=sources,
                topics=topics,
                stages=stages,
                publisher=TopicMemoryAtomicPublisher(profile.database, sources, topics),
            )
            assert (await processor.process(_assignment(through=3))).outcome.value == "succeeded"
            assert all("private-lineage-sentinel" not in value for value in estimates)
            if only_lineage:
                assert stages.probe.inputs == []
            else:
                assert len(stages.probe.inputs) == 1
                request = cast(TopicMemoryProbeInput, stages.probe.inputs[0])
                assert [item.evidence_id for item in request.evidence] == ["evidence-0002"]
                assert "private-lineage-sentinel" not in request.model_dump_json()
            async with profile.database.transaction() as connection:
                cursor = await SourceCursorRepository().load(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING)
                assert cursor is not None and cursor.cursor.sequence == 3
                page = await topics.browse_current(connection, "scope-a", limit=10)
                if only_lineage:
                    assert not page
                else:
                    assert len(page) == 1
                    current = await topics.get_exact(connection, "scope-a", page[0].artifact_ref)
                    assert [source.source_id for source in current.topic.lineage.sources] == ["source-1"]
        finally:
            await manager.__aexit__(None, None, None)

    asyncio.run(scenario())


def test_selector_narrows_to_the_configured_probe_allowance() -> None:
    async def scenario() -> None:
        manager, profile, sources, _ = await _repositories()
        try:
            async with profile.database.transaction() as connection:
                for index in range(3):
                    await sources.add(
                        connection,
                        "scope-a",
                        NoteSource(
                            name=f"wide-{index}",
                            materialization=SourceMaterialization.CAPTURED,
                            body="x" * 1_000,
                        ),
                    )
            estimator = TokenEstimator(character_token_estimator().profile, len)

            derived = TopicMemoryWindowSelector(
                profile.database,
                sources,
                estimator,
                context_window_tokens=10_000,
                probe_fixed_prompt="P",
            )
            narrowed = TopicMemoryWindowSelector(
                profile.database,
                sources,
                estimator,
                context_window_tokens=10_000,
                input_tokens_limit=2_000,
                probe_fixed_prompt="P",
            )

            assert await derived.select("scope-a", 0, 3) == 3
            assert await narrowed.select("scope-a", 0, 3) == 1
        finally:
            await manager.__aexit__(None, None, None)

    asyncio.run(scenario())


class _EmptyProbeServer(ThreadingHTTPServer):
    """Chat Completions endpoint that records each request and answers with no probes."""

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _EmptyProbeHandler)
        self.requests: list[dict[str, Any]] = []


class _EmptyProbeHandler(BaseHTTPRequestHandler):
    server: _EmptyProbeServer

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append(body)
        payload = json.dumps({
            "id": "chatcmpl-empty-probe",
            "object": "chat.completion",
            "created": 0,
            "model": body["model"],
            "choices": [
                {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": '{"probes": []}'}}
            ],
        }).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return


@pytest.mark.parametrize("bound", [False, True])
def test_worker_sizes_windows_against_the_scope_custom_probe_prompt(tmp_path, bound: bool, monkeypatch) -> None:
    # The Scope's custom probe guidance adds about 2,000 tokens to the probe request.
    # Windows sized against the built-in Prompt would not fit one request under it.
    guidance = " ".join(["Keep only durable topics."] * 320)
    deployment_guidance = "Prioritize durable decisions and corrections."
    server = _EmptyProbeServer()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        config = BuiltinConfig(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'custom-probe-window.db'}"),
            system_prompts={
                "topic-rules": SystemPromptEntry(version=1, keys={"topic_memory.probe": deployment_guidance})
            }
            if bound
            else {},
            inference=InferenceConfig(
                generation_model="openai-chat:probe-window",
                generation_base_url=AnyHttpUrl(f"http://127.0.0.1:{server.server_address[1]}/v1"),
                generation_model_context_window_tokens=5_000,
            ),
        )

        async def prepare() -> ScopeAssignment:
            registry = PromptRegistry(
                builtin_prompt_definitions(),
                supported=frozenset({"topic_memory.probe"}),
                system_prompts=config.system_prompts,
            )
            async with open_builtin_contexts(config, prompt_registry=registry) as contexts:
                scope = await contexts.get("scope-a")
                if bound:
                    await contexts.prompts.write_assignment("scope-a", "topic-rules", 0)
                async with contexts.database.transaction() as connection:
                    await contexts.repositories.artifacts.create(
                        connection,
                        "scope-a",
                        "topic_memory.probe",
                        RepositoryArtifactDraft(
                            family="prompt",
                            content=PromptContent(
                                schema_version="powercontext.prompt.v1",
                                mode="custom",
                                instructions=guidance,
                                demonstrations=(),
                            ),
                        ),
                    )
                for index in range(12):
                    await scope.sources.capture(
                        ContentCapture(source_id=f"source-{index}", content=f"source {index:02d} " + "y" * 1_600)
                    )
                async with contexts.database.transaction() as connection:
                    await hold_claim(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING, "worker-a")
                    await ArtifactProcessingIntentRepository().request(
                        connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING
                    )
                return ScopeAssignment(
                    binding_name=TOPIC_MEMORY_SOURCE_WINDOW_BINDING,
                    scope_id="scope-a",
                    artifact_family="topic-memory",
                    claimed_request_generation=1,
                    worker_id="worker-a",
                )

        async def processed_through() -> int | None:
            async with open_builtin_contexts(config) as contexts, contexts.database.transaction() as connection:
                cursor = await SourceCursorRepository().load(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING)
            return None if cursor is None else cursor.cursor.sequence

        assignment = asyncio.run(prepare())
        from powercontext.builtin.artifacts.prompt.service import PromptService

        original_read = PromptService.read_assignment
        reads = 0

        async def count_read(service, scope_id):
            nonlocal reads
            reads += 1
            return await original_read(service, scope_id)

        monkeypatch.setattr(PromptService, "read_assignment", count_read)
        # The worker entrypoint runs in this process; it owns its own event loop.
        completion = run_topic_memory_worker(TopicMemoryWorkerSpec(config=config), assignment)
        assert completion.outcome is ArtifactProcessingWorkerOutcome.SUCCEEDED
        assert reads == 1
        assert asyncio.run(processed_through()) == 12
    finally:
        server.shutdown()
        server.server_close()
        thread.join()

    definition = next(item for item in builtin_prompt_definitions() if item.key == "topic_memory.probe")
    contents: list[str] = []
    for request in server.requests:
        messages = request["messages"]
        instructions = next(message["content"] for message in messages if message["role"] == "system")
        assert guidance in instructions
        if bound:
            assert (
                instructions.index(definition.invariant_instructions.strip())
                < instructions.index(deployment_guidance)
                < instructions.index(guidance)
            )
            assert definition.default_instructions.strip() not in instructions
        user = next(message["content"] for message in messages if message["role"] == "user")
        evidence = json.loads(user)["evidence"]
        # Evidence identifiers restart in every Window: a split Window sends a second
        # probe request whose evidence does not start at the first identifier.
        assert evidence[0]["evidence_id"] == "evidence-0001"
        contents.extend(item["content"] for item in evidence)
    assert 1 < len(server.requests) < 12
    # Every Source reaches exactly one probe request, in Journal order.
    assert [next(index for index in range(12) if f"source {index:02d} " in content) for content in contents] == list(
        range(12)
    )


def test_selector_keeps_one_oversized_source_without_skipping_or_truncating() -> None:
    async def scenario() -> None:
        manager, profile, sources, _ = await _repositories()
        try:
            async with profile.database.transaction() as connection:
                for index in range(2):
                    await sources.add(
                        connection,
                        "scope-a",
                        NoteSource(
                            name=f"oversized-{index}",
                            materialization=SourceMaterialization.CAPTURED,
                            body="x" * 1_000,
                        ),
                    )
            selector = TopicMemoryWindowSelector(
                profile.database,
                sources,
                TokenEstimator(character_token_estimator().profile, lambda _text: 10_000),
                context_window_tokens=100,
            )

            assert await selector.select("scope-a", 0, 2) == 1
        finally:
            await manager.__aexit__(None, None, None)

    asyncio.run(scenario())


@pytest.mark.parametrize("source_kind", ["external-skill", "skill-usage", "skill-package-upload"])
def test_selector_and_worker_share_adapter_canonical_skill_evidence(source_kind: str) -> None:
    async def scenario() -> None:
        manager, profile, _, topics = await _repositories()
        sources = SourceRepository((
            *SOURCE_ADAPTERS,
            EXTERNAL_SKILL_SNAPSHOT_SOURCE_ADAPTER,
            SKILL_USAGE_SOURCE_ADAPTER,
            SKILL_PACKAGE_UPLOAD_SOURCE_ADAPTER,
        ))
        selector_requests: list[str] = []
        try:
            registration = ExternalSkillRegistration(
                external_skill_id="codex:project:stable-id-sentinel/review",
                host_id="host-id-sentinel",
                installation_scope="project",
                locator="/host-path-sentinel/.agents/skills/review",
                fingerprint="abcdef0123456789" * 4,
                name="review",
                description="Review a bounded change.",
            )
            captured = ExternalSkillSnapshotCapture(
                snapshot=ExternalSkillSnapshot(
                    registration=registration,
                    package=SkillPackageRef(
                        tree_digest="1" * 64,
                        archive_digest="2" * 64,
                        file_count=1,
                        uncompressed_size=64,
                        archive_size=64,
                    ),
                    manifest="# Review\n\nUse the exact review protocol marker.",
                ),
                mode=ExternalSkillImportMode.FORK,
            )
            expected: dict[str, object] = {"manifest": captured.snapshot.manifest, "mode": "fork"}
            if source_kind == "external-skill":
                source = await EXTERNAL_SKILL_SNAPSHOT_SOURCE_ADAPTER.resolve(captured)
            elif source_kind == "skill-usage":
                source = await SKILL_USAGE_SOURCE_ADAPTER.resolve(
                    SkillUsageCapture(
                        observation_id="stable-id-sentinel",
                        skill_ref=ArtifactRef(family="skill", artifact_id="stable-id-sentinel", revision=1),
                        package_digest="sha256:" + "abcdef0123456789" * 4,
                        target_id="host-id-sentinel",
                        selected=True,
                    )
                )
                expected = {"selected": True, "invoked": "unknown", "validation": "unknown", "outcome": "unknown"}
            else:
                source = await SKILL_PACKAGE_UPLOAD_SOURCE_ADAPTER.resolve(
                    SkillPackageUploadCapture(
                        package=captured.snapshot.package,
                        name="review",
                        description="Review a bounded change.",
                    )
                )
                expected = {"name": "review", "description": "Review a bounded change."}
            async with profile.database.transaction() as connection:
                await sources.add(connection, "scope-a", source)
                await hold_claim(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING, "worker-a")

            def capture_request(value: str) -> int:
                selector_requests.append(value)
                return 1

            selector = TopicMemoryWindowSelector(
                profile.database,
                sources,
                TokenEstimator(character_token_estimator().profile, capture_request),
                context_window_tokens=125_000,
            )
            assert await selector.select("scope-a", 0, 1) == 1

            proposal = TopicMemoryProposal(
                content=_content("external-skill"),
                evidence_ids=("evidence-0001",),
            )
            stages = _stages(
                probe=TopicMemoryProbeOutput(
                    probes=(
                        TopicMemoryProbe(
                            query="review protocol",
                            evidence_ids=("evidence-0001",),
                        ),
                    )
                ),
                global_output=TopicMemoryGlobalOutput(ambiguous=True),
                planner=TopicMemoryPlannerOutput(items=(TopicMemoryPlanItem(probe_ids=("probe-0001",)),)),
                evolve=(TopicMemoryEvolveOutput(proposal=proposal),),
            )
            processor = TopicMemoryProcessor(
                database=profile.database,
                sources=sources,
                topics=topics,
                stages=stages,
                publisher=TopicMemoryAtomicPublisher(profile.database, sources, topics),
                id_factory=lambda: "topic-external-skill",
            )
            completion = await processor.process(_assignment())

            assert completion.outcome is ArtifactProcessingWorkerOutcome.SUCCEEDED
            probe_input = cast(TopicMemoryProbeInput, stages.probe.inputs[0])
            projected = probe_input.evidence[0].content
            selector_input = TopicMemoryProbeInput.model_validate_json(selector_requests[-1].rsplit("\n", 1)[1])
            assert selector_input.evidence[0].content == projected
            assert json.loads(projected) == expected
            async with profile.database.transaction() as connection:
                cursor = await SourceCursorRepository().load(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING)
                assert cursor is not None and cursor.cursor.sequence == 1
            for sentinel in (
                "stable-id-sentinel",
                "host-id-sentinel",
                "host-path-sentinel",
                "abcdef0123456789",
                "1" * 64,
                "2" * 64,
            ):
                assert sentinel not in projected
                assert sentinel not in selector_requests[-1]
                assert all(
                    sentinel not in cast(BaseModel, value).model_dump_json()
                    for generator in (
                        stages.probe,
                        stages.global_evolver,
                        stages.planner,
                        stages.evolver,
                    )
                    for value in generator.inputs
                )
            assert "Exact external Skill snapshot captured" not in projected
        finally:
            await manager.__aexit__(None, None, None)

    asyncio.run(scenario())


def test_oversized_source_preserves_all_evidence_and_reaches_tail_at_the_same_budget() -> None:
    async def scenario() -> None:
        manager, profile, _, topics = await _repositories()
        sources = SourceRepository((*SOURCE_ADAPTERS, CONTENT_SOURCE_ADAPTER))
        try:
            oversized_metadata = "界" * 200_000
            oversized_capture = ContentCapture(
                source_id="oversized-content",
                content="body",
                metadata={"unbounded": oversized_metadata},
            )
            async with profile.database.transaction() as connection:
                first = await sources.add(
                    connection,
                    "scope-a",
                    await CONTENT_SOURCE_ADAPTER.resolve(oversized_capture),
                )
                second = await sources.add(
                    connection,
                    "scope-a",
                    NoteSource(
                        name="reachable-tail",
                        materialization=SourceMaterialization.CAPTURED,
                        body="tail remains reachable",
                    ),
                )
                await hold_claim(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING, "worker-a")

            selector = TopicMemoryWindowSelector(
                profile.database,
                sources,
                character_token_estimator(),
                context_window_tokens=125_000,
            )
            assert await selector.select("scope-a", 0, second.journal_position) == first.journal_position

            small_probe = _RepeatingGenerator(TopicMemoryProbeOutput())
            unexpected = _QueueGenerator()
            small_stages = TopicMemoryStageSet(
                probe=small_probe,
                global_evolver=unexpected,
                planner=unexpected,
                evolver=unexpected,
                temporary=unexpected,
                reconciler=unexpected,
                estimator=character_token_estimator(),
                input_tokens_limit=100_000,
                fixed_prompts={
                    "probe": topic_memory_stage_fixed_prompt(
                        TOPIC_MEMORY_PROBE_INSTRUCTIONS,
                        TopicMemoryProbeInput,
                        TopicMemoryProbeOutput,
                    )
                },
            )
            processor = TopicMemoryProcessor(
                database=profile.database,
                sources=sources,
                topics=topics,
                stages=small_stages,
                publisher=TopicMemoryAtomicPublisher(profile.database, sources, topics),
            )
            first_completion = await processor.process(_assignment(through=first.journal_position))
            assert first_completion.outcome is ArtifactProcessingWorkerOutcome.SUCCEEDED
            assert len(small_probe.inputs) > 1
            assert all(small_stages.fits(cast(TopicMemoryProbeInput, value), "probe") for value in small_probe.inputs)
            projected = "".join(cast(TopicMemoryProbeInput, value).evidence[0].content for value in small_probe.inputs)
            assert json.loads(projected) == {
                "content": "body",
                "metadata": {"unbounded": oversized_metadata},
            }
            assert "oversized-content" not in projected

            async with profile.database.transaction() as connection:
                cursor = await SourceCursorRepository().load(
                    connection,
                    "scope-a",
                    TOPIC_MEMORY_SOURCE_WINDOW_BINDING,
                )
            assert cursor is not None and cursor.cursor.sequence == first.journal_position
            tail_assignment = ArtifactProcessingWorkAssignment(
                binding_name=TOPIC_MEMORY_SOURCE_WINDOW_BINDING,
                scope_id="scope-a",
                source_after=first.journal_position,
                source_through=second.journal_position,
                wave_target=second.journal_position,
                claimed_flush_generation=1,
                cursor_generation=cursor.generation,
                wave_kind=ArtifactProcessingWaveKind.EXPLICIT,
                worker_id="worker-a",
            )
            tail_completion = await processor.process(tail_assignment)

            assert tail_completion.outcome is ArtifactProcessingWorkerOutcome.SUCCEEDED
            tail_input = cast(TopicMemoryProbeInput, small_probe.inputs[-1])
            assert tail_input.evidence[0].content == "tail remains reachable"
            async with profile.database.transaction() as connection:
                cursor = await SourceCursorRepository().load(
                    connection,
                    "scope-a",
                    TOPIC_MEMORY_SOURCE_WINDOW_BINDING,
                )
            assert cursor is not None and cursor.cursor.sequence == second.journal_position
        finally:
            await manager.__aexit__(None, None, None)

    asyncio.run(scenario())


class _FrontierReducer:
    def __init__(self):
        self.calls = 0

    async def generate(self, value, /):
        from powercontext.builtin.artifacts.topic_memory.generation import TopicMemoryReductionOutput

        self.calls += 1
        return GenerationResult(
            output=TopicMemoryReductionOutput(
                covered_indices=tuple(range(len(value.probes or value.temporary))),
                probe=value.probes[0] if value.probes else None,
                temporary=value.temporary[0].model_copy(update={"proposal_id": None}) if value.temporary else None,
            )
        )


@pytest.mark.parametrize(
    ("invalid_final", "reduce_limit", "large_frontier"),
    [(False, None, False), (True, None, False), (False, 1, False), (True, 1, False), (False, None, True)],
)
def test_oversized_source_temporary_fragments_publish_atomically_with_original_lineage(
    invalid_final, reduce_limit, large_frontier
) -> None:
    class Planner:
        async def generate(self, value: TopicMemoryPlannerInput, /):
            return GenerationResult(
                output=TopicMemoryPlannerOutput(
                    items=(TopicMemoryPlanItem(probe_ids=tuple(probe.probe_id for probe in value.probes)),)
                )
            )

    class TemporaryGenerator:
        def __init__(self, proposal: TopicMemoryProposal) -> None:
            self.proposal = proposal
            self.fail_tail = True
            self.inputs: list[TopicMemoryTemporaryInput] = []

        async def generate(self, value: TopicMemoryTemporaryInput, /):
            self.inputs.append(value)
            fragment = value.evidence[0].metadata
            if self.fail_tail and fragment["fragment_end"] == fragment["source_content_length"]:
                raise RuntimeError("temporary generation unavailable")  # noqa: TRY003
            return GenerationResult(output=TopicMemoryTemporaryOutput(proposals=(self.proposal,)))

    async def scenario() -> None:
        manager, profile, sources, topics = await _repositories()
        try:
            original = '界\\"\n' * 50_000 + "END-OF-EVIDENCE"
            if large_frontier:
                original = "界" * 2_400_000
            async with profile.database.transaction() as connection:
                source = await sources.add(
                    connection,
                    "scope-a",
                    NoteSource(name="oversized", materialization=SourceMaterialization.CAPTURED, body=original),
                )
                await hold_claim(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING, "worker-a")
            proposal = TopicMemoryProposal(content=_content("segmented"), evidence_ids=("evidence-0001",))
            probe = _RepeatingGenerator(
                TopicMemoryProbeOutput(probes=(TopicMemoryProbe(query="segmented", evidence_ids=("evidence-0001",)),))
            )
            temporary = TemporaryGenerator(proposal)
            reducer = _FrontierReducer()
            evolver = _RepeatingGenerator(TopicMemoryEvolveOutput(proposal=proposal))
            stages = TopicMemoryStageSet(
                probe=probe,
                planner=Planner(),
                temporary=temporary,
                evolver=evolver,
                global_evolver=_QueueGenerator(),
                reconciler=_QueueGenerator(),
                estimator=character_token_estimator(),
                input_tokens_limit=100_000,
                stage_input_tokens_limits={"temporary": 20_000}
                if large_frontier
                else ({} if reduce_limit is None else {"reduce": reduce_limit}),
                http_envelope_safety_ratio=0.85 if large_frontier else 1.0,
                reducer=reducer if large_frontier else None,
            )
            processor = TopicMemoryProcessor(
                database=profile.database,
                sources=sources,
                topics=topics,
                stages=stages,
                publisher=TopicMemoryAtomicPublisher(profile.database, sources, topics),
            )
            assignment = _assignment()
            # A failed attempt also spends durable reservations. Exercise the large frontier in a single attempt.
            if not large_frontier:
                with pytest.raises(RuntimeError, match="temporary generation unavailable"):
                    await processor.process(assignment)
                async with profile.database.transaction() as connection:
                    assert (
                        await SourceCursorRepository().load(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING)
                        is None
                    )
                    assert await topics.browse_current(connection, "scope-a", limit=10) == ()
                reducer.calls = 0
            temporary.fail_tail = False
            temporary.inputs.clear()
            probe.inputs.clear()
            if invalid_final:
                evolver.output = TopicMemoryEvolveOutput(
                    proposal=TopicMemoryProposal(
                        content=TopicMemoryContent(
                            title="T-19",
                            summary="S-19 coordinated without merging historical identities.",
                            detail="D-19 coordinated detail preserving distinct historical identity.",
                        ),
                        evidence_ids=("evidence-0001",),
                    )
                )
                with pytest.raises(TopicMemoryGenerationError, match="invalid_topic_placeholder"):
                    await processor.process(assignment)
                async with profile.database.transaction() as connection:
                    assert await topics.browse_current(connection, "scope-a", limit=10) == ()
                    assert (
                        await SourceCursorRepository().load(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING)
                        is None
                    )
                evolver.output = TopicMemoryEvolveOutput(proposal=proposal)
                temporary.inputs.clear()
                probe.inputs.clear()
            assert (await processor.process(assignment)).outcome is ArtifactProcessingWorkerOutcome.SUCCEEDED
            # Include the Planner and Evolve reservations in the frontier budget.
            assert (len(probe.inputs) + len(temporary.inputs) + reducer.calls + 2) * stages.max_requests <= 512
            for inputs, stage in ((probe.inputs, "probe"), (temporary.inputs, "temporary")):
                assert len(inputs) > 1
                requests = cast(list[TopicMemoryProbeInput | TopicMemoryTemporaryInput], inputs)
                assert all(stages.fits(value, stage) for value in requests)
                assert "".join(value.evidence[0].content for value in requests) == original
                assert {value.evidence[0].evidence_id for value in requests} == {"evidence-0001"}
            async with profile.database.transaction() as connection:
                items = await topics.browse_current(connection, "scope-a", limit=10)
                assert len(items) == 1
                published = await topics.get_exact(connection, "scope-a", items[0].artifact_ref)
                assert published.topic.lineage.sources == (source.ref,)
                cursor = await SourceCursorRepository().load(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING)
                assert cursor is not None and cursor.cursor.sequence == source.journal_position
        finally:
            await manager.__aexit__(None, None, None)

    asyncio.run(scenario())


def test_r3_supervisor_drives_processor_and_clears_explicit_pending(tmp_path) -> None:
    async def scenario() -> None:
        manager, profile, sources, topics = await _repositories(
            SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'topic-memory.db'}")
        )
        try:
            pending = ArtifactProcessingPendingRepository()
            proposal = TopicMemoryProposal(content=_content("e2e"), evidence_ids=("evidence-0001",))
            async with profile.database.transaction() as connection:
                source = await sources.add(
                    connection,
                    "scope-a",
                    NoteSource(name="note-e2e", materialization=SourceMaterialization.CAPTURED, body="e2e"),
                )
                await pending.raise_source(
                    connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING, source.journal_position
                )
                await pending.request_flush(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING)
                await ArtifactProcessingIntentRepository().request(
                    connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING
                )
            processor = TopicMemoryProcessor(
                database=profile.database,
                sources=sources,
                topics=topics,
                stages=_stages(
                    probe=TopicMemoryProbeOutput(
                        probes=(TopicMemoryProbe(query="e2e", evidence_ids=("evidence-0001",)),)
                    ),
                    global_output=TopicMemoryGlobalOutput(proposals=(proposal,)),
                ),
                publisher=TopicMemoryAtomicPublisher(profile.database, sources, topics),
                id_factory=lambda: "topic-e2e",
            )
            binding = ArtifactProcessingBinding(
                binding_name=TOPIC_MEMORY_SOURCE_WINDOW_BINDING,
                artifact_family="topic-memory",
                max_workers=1,
                worker_timeout_seconds=5,
                launcher=_ProcessorLauncher(
                    TopicMemoryScopeProcessor(
                        profile.database,
                        processor,
                        TopicMemoryWindowSelector(
                            profile.database,
                            sources,
                            character_token_estimator(),
                            context_window_tokens=10_000,
                        ),
                    )
                ),
            )
            async with ArtifactProcessingSupervisor(
                database=profile.database,
                bindings=(binding,),
                lease_mode="single-process",
                retry_base_seconds=0.01,
                retry_cap_seconds=0.01,
                retry_jitter=lambda *_: 1.0,
            ):
                for _ in range(200):
                    async with profile.database.transaction() as connection:
                        cursor = await SourceCursorRepository().load(
                            connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING
                        )
                        row = await pending.load(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING)
                    if cursor is not None and row is None:
                        break
                    await asyncio.sleep(0.01)
                else:
                    raise AssertionError("processor did not finish")  # noqa: TRY003
            async with profile.database.transaction() as connection:
                page = await topics.browse_current(connection, "scope-a", limit=10)
            assert page[0].artifact_ref.artifact_id == "topic-e2e"
        finally:
            await manager.__aexit__(None, None, None)

    asyncio.run(scenario())


def test_worker_spec_pickle_and_repr_do_not_expose_secret() -> None:
    secret = "r5-secret-sentinel"  # noqa: S105
    spec = TopicMemoryWorkerSpec(
        config=BuiltinConfig(
            inference=InferenceConfig(
                generation_model="test",
                generation_headers={"x-key": SecretStr(secret)},
            )
        )
    )

    restored = pickle.loads(pickle.dumps(spec))  # noqa: S301

    assert restored.config.inference.generation_headers["x-key"].get_secret_value() == secret
    assert secret not in repr(spec)
    assert secret not in str(spec)
    assert secret not in repr(restored)


def _run_worker_without_general_fts_writes(spec, assignment):
    # Install inside the real spawned child: an event hook in the parent would
    # not observe the independent engine. This protects a per-Window I/O budget,
    # not a particular sequence of private bootstrap calls.
    def reject_general_fts_writes(_connection, _cursor, statement, _parameters, _context, _executemany):
        sql = statement.lstrip().lower()
        if sql.startswith(("insert", "delete", "update", "replace", "create virtual")) and any(
            table in sql for table in ("pc_memory_entry_fts", "pc_memory_entry_vec", "pc_artifact_fts")
        ):
            raise AssertionError("Topic Worker must not rebuild unrelated search indexes")  # noqa: TRY003

    event.listen(Engine, "before_cursor_execute", reject_general_fts_writes)
    try:
        return run_topic_memory_worker(spec, assignment)
    finally:
        event.remove(Engine, "before_cursor_execute", reject_general_fts_writes)


def test_topic_worker_entrypoint_runs_and_sanitizes_failure_in_real_spawn_child(tmp_path) -> None:
    async def scenario() -> None:
        config = BuiltinConfig(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'spawn-r5.db'}"),
            inference=InferenceConfig(generation_model="test"),
        )
        async with open_builtin_contexts(config) as contexts:
            scope = await contexts.get("scope-a")
            secret = "spawn-source-secret-sentinel"  # noqa: S105
            await scope.sources.capture(ContentCapture(source_id="spawn", content=secret))
            async with contexts.database.transaction() as connection:
                await hold_claim(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING, "worker-a")
                await ArtifactProcessingIntentRepository().request(
                    connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING
                )
            assignment = ScopeAssignment(
                binding_name=TOPIC_MEMORY_SOURCE_WINDOW_BINDING,
                scope_id="scope-a",
                artifact_family="topic-memory",
                claimed_request_generation=1,
                worker_id="worker-a",
            )
            launcher = SpawnArtifactProcessingWorkerLauncher(
                partial(_run_worker_without_general_fts_writes, TopicMemoryWorkerSpec(config=config))
            )

            handle = await launcher.start(assignment)
            try:
                with pytest.raises(RuntimeError) as error:
                    # Includes interpreter startup, database initialization, and inference validation.
                    await asyncio.wait_for(handle.wait(), timeout=_WORKER_LIFECYCLE_TIMEOUT_SECONDS)
            finally:
                await handle.terminate()

            failure = cast(Any, error.value).failure
            assert failure.exception_type == "InvalidInferenceOutputError"
            assert secret not in str(error.value)
            assert secret not in failure.traceback
            async with contexts.database.transaction() as connection:
                cursor = await SourceCursorRepository().load(
                    connection,
                    "scope-a",
                    TOPIC_MEMORY_SOURCE_WINDOW_BINDING,
                )
            assert cursor is None

    asyncio.run(scenario())


def test_stale_spawn_worker_cannot_reconfigure_the_current_runtime(tmp_path) -> None:
    class Embedding:
        profile = EmbeddingProfile(profile_id="current", model="test", dimension=2, distance="l2", normalization="unit")

        async def embed(self, texts: tuple[str, ...], /) -> EmbeddingResult:
            return EmbeddingResult(vectors=tuple((1.0, 0.0) for _ in texts))

    async def scenario() -> None:
        config = BuiltinConfig(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'stale-worker.db'}"),
            inference=InferenceConfig(generation_model="test"),
        )
        async with open_builtin_contexts(config) as old:
            spec = TopicMemoryWorkerSpec(config=config)
            scope = await old.get("scope-a")
            await scope.sources.capture(ContentCapture(source_id="source", content="Durable evidence"))
            async with old.database.transaction() as connection:
                await hold_claim(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING, "worker-a")
            # Keep the old deployment/spec alive while a normal Runtime
            # explicitly changes the empty Topic store from FTS to hybrid.
            embedding = Embedding()
            async with open_builtin_contexts(config, embedding_model=embedding) as current:
                expected_shape = ("hybrid", topic_memory_embedding_profile_fingerprint(embedding.profile))
                shape_query = select(
                    TOPIC_MEMORY_RETRIEVAL_SHAPE_TABLE.c.shape,
                    TOPIC_MEMORY_RETRIEVAL_SHAPE_TABLE.c.profile_fingerprint,
                )
                async with current.database.transaction() as connection:
                    assert tuple((await connection.execute(shape_query)).one()) == expected_shape
                launcher = SpawnArtifactProcessingWorkerLauncher(partial(run_topic_memory_worker, spec))
                handle = await launcher.start(
                    ScopeAssignment(
                        binding_name=TOPIC_MEMORY_SOURCE_WINDOW_BINDING,
                        scope_id="scope-a",
                        artifact_family="topic-memory",
                        claimed_request_generation=1,
                        worker_id="worker-a",
                    )
                )
                try:
                    with pytest.raises(RuntimeError) as error:
                        await asyncio.wait_for(handle.wait(), timeout=_WORKER_LIFECYCLE_TIMEOUT_SECONDS)
                finally:
                    await handle.terminate()

                async with current.database.transaction() as connection:
                    assert tuple((await connection.execute(shape_query)).one()) == expected_shape
                    assert (
                        await current.repositories.cursors.load(
                            connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING
                        )
                    ) is None
                # Reject during bootstrap, not later at model-output validation.
                assert cast(Any, error.value).failure.exception_type == "TopicMemoryCapabilityError"
                assert (await current.search_topic_memories("scope-a", "evidence", mode="fts", limit=2)).hits == ()
                assert await current.browse_topic_memories("scope-a", limit=2) == ()

                content = TopicMemoryContent(title="Current", summary="Evidence", detail="Durable evidence")
                chunks = prepare_topic_memory_projection(content).chunks
                projection = prepare_topic_memory_projection(
                    content,
                    topic_embedding=(1.0, 0.0),
                    chunk_embeddings=((1.0, 0.0),) * len(chunks),
                    embedding_profile=embedding.profile,
                )
                async with current.database.transaction() as connection:
                    published = await current.repositories.topic_memories.publish_create(
                        connection, "scope-a", "current", TopicMemoryDraft(content=content), projection
                    )
                result = await current.search_topic_memories(
                    "scope-a",
                    "evidence",
                    limit=2,
                    query_vector=(1.0, 0.0),
                    embedding_profile=embedding.profile,
                )
                assert result.mode == "hybrid"
                assert [hit.artifact_ref for hit in result.hits] == [published.topic.as_ref()]
                assert (await current.get_topic_memory("scope-a", published.topic.as_ref())).topic == published.topic
                assert [item.artifact_ref for item in await current.browse_topic_memories("scope-a", limit=2)] == [
                    published.topic.as_ref()
                ]

    asyncio.run(scenario())


def test_topic_usage_purposes_are_fail_open_and_secret_safe(caplog: pytest.LogCaptureFixture) -> None:
    async def scenario() -> None:
        observed: list[ModelUsagePurpose] = []

        async def failing_report(purpose, _operation, _usage) -> None:
            observed.append(purpose)
            raise RuntimeError("usage-secret-sentinel")

        stages = _stages(probe=TopicMemoryProbeOutput(), global_output=TopicMemoryGlobalOutput())
        processor = TopicMemoryProcessor(
            database=cast(Any, None),
            sources=cast(Any, None),
            topics=cast(Any, None),
            stages=stages,
            publisher=cast(Any, None),
            usage_reporter=failing_report,
        )
        generation = UsageReportingStructuredGenerator(_QueueGenerator(TopicMemoryProbeOutput()))
        embedding = UsageReportingEmbeddingModel(cast(EmbeddingModel, _UsageEmbeddingModel()))
        with processor._usage(ModelUsagePurpose.TOPIC_MEMORY_GENERATION):
            await generation.generate(object())
        with processor._usage(ModelUsagePurpose.TOPIC_MEMORY_RECALL, embedding=True):
            await embedding.embed(("recall",))
        with processor._usage(ModelUsagePurpose.TOPIC_MEMORY_INDEXING, embedding=True):
            await embedding.embed(("index",))

        assert observed == [
            ModelUsagePurpose.TOPIC_MEMORY_GENERATION,
            ModelUsagePurpose.TOPIC_MEMORY_RECALL,
            ModelUsagePurpose.TOPIC_MEMORY_INDEXING,
        ]

    with caplog.at_level(logging.ERROR):
        asyncio.run(scenario())
    assert "usage-secret-sentinel" not in caplog.text


def test_composition_rejects_spawn_processing_for_in_memory_sqlite() -> None:
    async def scenario() -> None:
        config = BuiltinConfig(inference=InferenceConfig(generation_model="test"))
        with pytest.raises(BuiltinConfigurationError, match="file-backed SQLite"):
            async with open_builtin_runtime(config):
                pytest.fail("in-memory SQLite must not advertise spawned Topic processing")

    asyncio.run(scenario())


def test_composition_registers_complete_binding_only_with_generation_model(tmp_path) -> None:
    async def scenario() -> None:
        config = BuiltinConfig(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'composition.db'}"),
            inference=InferenceConfig(generation_model="test"),
        )
        async with open_builtin_contexts(config) as contexts:
            bindings = _artifact_processing_bindings(config, contexts, ())
            with pytest.raises(BuiltinConfigurationError, match="child-reconstructible"):
                _artifact_processing_bindings(
                    config,
                    contexts,
                    (),
                    injected_token_estimator=character_token_estimator(),
                )
        topic_bindings = tuple(binding for binding in bindings if binding.artifact_family == "topic-memory")
        assert len(topic_bindings) == 1
        assert topic_bindings[0].binding_name == TOPIC_MEMORY_SOURCE_WINDOW_BINDING

        incomplete = BuiltinConfig(
            runtime=RuntimeConfig(topic_memory_schedule_seconds=30),
        )
        async with open_builtin_contexts(incomplete) as contexts:
            with pytest.raises(BuiltinConfigurationError, match="configured generation model"):
                _artifact_processing_bindings(incomplete, contexts, ())

        invalid_budget = config.model_copy(
            update={"inference": config.inference.model_copy(update={"generation_model_context_window_tokens": 1_000})}
        )
        async with open_builtin_contexts(invalid_budget) as contexts:
            with pytest.raises(BuiltinConfigurationError, match="budget"):
                _artifact_processing_bindings(invalid_budget, contexts, ())

    asyncio.run(scenario())


def _run_topic_worker_without_server_imports(spec, assignment):
    # Install inside the actual child; blocking imports in the parent does not
    # constrain a spawned interpreter. Intercept cached modules as well.
    import builtins

    original_import = builtins.__import__

    def reject_server_import(name, *args, **kwargs):
        if name == "powercontext.server" or name.startswith("powercontext.server."):
            raise ModuleNotFoundError("Server dependencies are unavailable in the builtin SDK", name=name)  # noqa: TRY003
        return original_import(name, *args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(builtins, "__import__", reject_server_import)
        return run_topic_memory_worker(spec, assignment)


def test_topic_worker_without_server_dependencies_acknowledges_and_replays_in_spawn_child(tmp_path) -> None:
    async def scenario() -> None:
        config = BuiltinConfig(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'builtin-worker.db'}"),
            inference=InferenceConfig(generation_model="test"),
        )
        async with open_builtin_contexts(config) as contexts:
            scope = await contexts.get("scope-a")
            intents = ArtifactProcessingIntentRepository()
            async with contexts.database.transaction() as connection:
                await hold_claim(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING, "worker-a")
                accepted = await intents.request(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING)
            assignment = ScopeAssignment(
                binding_name=TOPIC_MEMORY_SOURCE_WINDOW_BINDING,
                scope_id="scope-a",
                artifact_family="topic-memory",
                claimed_request_generation=accepted.requested_generation,
                worker_id="worker-a",
            )
            launcher = SpawnArtifactProcessingWorkerLauncher(
                partial(_run_topic_worker_without_server_imports, TopicMemoryWorkerSpec(config=config))
            )

            async def invoke() -> None:
                handle = await launcher.start(assignment)
                try:
                    completion = await asyncio.wait_for(handle.wait(), timeout=_WORKER_LIFECYCLE_TIMEOUT_SECONDS)
                finally:
                    await handle.terminate()
                assert completion.outcome is ArtifactProcessingWorkerOutcome.SUCCEEDED

            await invoke()
            async with contexts.database.transaction() as connection:
                acknowledged = await intents.load(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING)
                assert acknowledged is not None
                assert acknowledged.requested_generation == acknowledged.handled_generation == 1
                assert acknowledged.dirty_generation == acknowledged.clean_generation == 0

            # A replay of confirmed G1 must not consume newly captured input.
            await scope.sources.capture(ContentCapture(source_id="later", content="Keep for the next request"))
            await invoke()
            async with contexts.database.transaction() as connection:
                replayed = await intents.load(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING)
                cursor = await SourceCursorRepository().load(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING)
                assert replayed is not None
                assert replayed.requested_generation == replayed.handled_generation == 1
                assert replayed.dirty_generation > replayed.clean_generation
                assert cursor is None

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "narrow_stages,expected_calls",
    [
        (("global",), ["probe", "planner", "evolve"]),
        (("global", "planner"), ["probe", "evolve"]),
        (("global", "probe"), []),
        (("reduce",), ["probe", "global"]),
        (("global", "reduce"), ["probe", "planner", "evolve"]),
        (("global", "planner", "reduce"), ["probe", "evolve"]),
    ],
    ids=[
        "global-fallback",
        "deterministic-fallback",
        "probe-rejected",
        "unused-reduce-global",
        "unused-reduce-planner",
        "unused-reduce-deterministic",
    ],
)
def test_worker_routes_each_stage_with_its_own_input_allowance(
    tmp_path, monkeypatch, narrow_stages, expected_calls
) -> None:
    from pydantic_ai.messages import ModelResponse, TextPart, UserPromptPart
    from pydantic_ai.models.function import FunctionModel
    from pydantic_ai.usage import RequestUsage

    from powercontext.builtin.runtime import composition
    from powercontext.builtin.runtime.config import GenerationOperationBudgetConfig

    calls = []

    async def respond(messages, info):
        prompt = next(
            part.content for message in reversed(messages) for part in message.parts if isinstance(part, UserPromptPart)
        )
        value = json.loads(prompt)
        if "probes" in value and "evidence" in value:
            assert "global" not in narrow_stages, "the over-budget global stage must not be sent"
            stage = "global"
            output = {
                "proposals": [
                    {
                        "content": _content("durable").model_dump(),
                        "evidence_ids": [item["evidence_id"] for item in value["evidence"]],
                    }
                ]
            }
        elif "probes" in value:
            stage = "planner"
            output = {"items": [{"probe_ids": [item["probe_id"] for item in value["probes"]]}]}
        elif "work_id" in value:
            stage = "evolve"
            output = {
                "proposal": {
                    "content": _content("durable").model_dump(),
                    "evidence_ids": [item["evidence_id"] for item in value["evidence"]],
                }
            }
        else:
            stage = "probe"
            output = {
                "probes": [{"query": "durable", "evidence_ids": [item["evidence_id"] for item in value["evidence"]]}]
            }
        calls.append(stage)
        return ModelResponse(parts=[TextPart(json.dumps(output))], usage=RequestUsage(input_tokens=1, output_tokens=1))

    async def open_model(*args, **kwargs):
        model = FunctionModel(respond)
        return model, model

    monkeypatch.setattr(composition, "_open_pydantic_ai_model", open_model)
    config = BuiltinConfig(
        database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'stage-allowances.db'}"),
        inference=InferenceConfig(
            generation_model="openai-chat:stage-fixture",
            generation_operation_budgets={
                f"topic_memory.{stage}": GenerationOperationBudgetConfig(input_tokens_limit=1)
                for stage in narrow_stages
            },
        ),
    )

    async def prepare():
        async with open_builtin_contexts(config) as contexts:
            scope = await contexts.get("scope-a")
            await scope.sources.capture(ContentCapture(source_id="source", content="Durable synthetic topic evidence."))
            async with contexts.database.transaction() as connection:
                await hold_claim(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING, "worker-a")
                await ArtifactProcessingIntentRepository().request(
                    connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING
                )
            return ScopeAssignment(
                binding_name=TOPIC_MEMORY_SOURCE_WINDOW_BINDING,
                scope_id="scope-a",
                artifact_family="topic-memory",
                claimed_request_generation=1,
                worker_id="worker-a",
            )

    assignment = asyncio.run(prepare())
    if "probe" in narrow_stages:
        with pytest.raises(TopicMemoryGenerationError) as rejected:
            run_topic_memory_worker(TopicMemoryWorkerSpec(config=config), assignment)
        diagnostics = classify_processing_error(rejected.value)
        assert diagnostics is not None and diagnostics.effective_budget == 1
    else:
        completion = run_topic_memory_worker(TopicMemoryWorkerSpec(config=config), assignment)
        assert completion.outcome is ArtifactProcessingWorkerOutcome.SUCCEEDED
    assert calls == expected_calls

    async def verify():
        async with open_builtin_contexts(config) as contexts, contexts.database.transaction() as connection:
            topics = await contexts.repositories.topic_memories.browse_current(connection, "scope-a", limit=10)
            cursor = await SourceCursorRepository().load(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING)
        if "probe" in narrow_stages:
            assert len(topics) == 0 and cursor is None
        else:
            assert len(topics) == 1
            assert cursor is not None and cursor.cursor.sequence == 1

    asyncio.run(verify())


def test_probe_batches_respect_the_stage_allowance_and_preserve_every_source() -> None:
    from dataclasses import replace

    async def scenario():
        manager, profile, sources, topics = await _repositories()
        try:
            async with profile.database.transaction() as connection:
                for index in range(3):
                    await sources.add(
                        connection,
                        "scope-a",
                        NoteSource(
                            name=f"note-{index}",
                            materialization=SourceMaterialization.CAPTURED,
                            body=f"evidence-{index} " + "X" * 900,
                        ),
                    )
                await hold_claim(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING, "worker-a")
            estimator = TokenEstimator(character_token_estimator().profile, len)
            probe = _RepeatingGenerator(TopicMemoryProbeOutput(probes=()))
            stages = replace(
                _stages(probe=TopicMemoryProbeOutput(), global_output=TopicMemoryGlobalOutput(), estimator=estimator),
                probe=probe,
                stage_input_tokens_limits={"probe": 2_000},
            )
            processor = TopicMemoryProcessor(
                database=profile.database,
                sources=sources,
                topics=topics,
                stages=stages,
                publisher=TopicMemoryAtomicPublisher(profile.database, sources, topics),
            )
            completion = await processor.process(_assignment(through=3))
            assert completion.outcome is ArtifactProcessingWorkerOutcome.SUCCEEDED
            assert len(probe.inputs) > 1
            inputs = [cast(TopicMemoryProbeInput, value) for value in probe.inputs]
            assert all(
                estimator.estimate("probe\n" + value.model_dump_json(exclude_none=False)) <= 2_000 for value in inputs
            )
            evidence = [item for value in inputs for item in value.evidence]
            assert [item.evidence_id for item in evidence] == [f"evidence-{index:04d}" for index in range(1, 4)]
            assert all(
                f"evidence-{index}" in item.content and "X" * 900 in item.content for index, item in enumerate(evidence)
            )
            async with profile.database.transaction() as connection:
                cursor = await SourceCursorRepository().load(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING)
            assert cursor is not None and cursor.cursor.sequence == 3
        finally:
            await manager.__aexit__(None, None, None)

    asyncio.run(scenario())


def test_reduction_uses_its_stage_allowance_without_resetting_work_or_losing_evidence() -> None:
    from dataclasses import replace

    from powercontext.builtin.artifacts.topic_memory.generation import TopicMemoryReductionOutput

    class Reducer:
        def __init__(self):
            self.inputs = []

        async def generate(self, value, /):
            self.inputs.append(value)
            evidence_ids = tuple(sorted({item for probe in value.probes for item in probe.evidence_ids}))
            return GenerationResult(
                output=TopicMemoryReductionOutput(
                    probe=TopicMemoryProbe(query="durable", evidence_ids=evidence_ids),
                    covered_indices=tuple(range(len(value.probes))),
                )
            )

    async def scenario():
        manager, profile, sources, topics = await _repositories()
        try:
            reservations = []

            class ObservedGlobal(_QueueGenerator[TopicMemoryGlobalOutput]):
                async def generate(self, value, /):
                    async with profile.database.transaction() as connection:
                        row = (await connection.execute(select(TOPIC_MEMORY_WORK_BUDGETS_TABLE))).mappings().one()
                        reservations.append(dict(row))
                    return await super().generate(value)

            async with profile.database.transaction() as connection:
                for index in range(3):
                    await sources.add(
                        connection,
                        "scope-a",
                        NoteSource(
                            name=f"note-{index}",
                            materialization=SourceMaterialization.CAPTURED,
                            body=f"durable evidence {index}",
                        ),
                    )
                await hold_claim(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING, "worker-a")
            evidence_ids = tuple(f"evidence-{index:04d}" for index in range(1, 4))
            estimator = TokenEstimator(character_token_estimator().profile, len)
            reducer = Reducer()
            stages = replace(
                _stages(
                    probe=TopicMemoryProbeOutput(
                        probes=tuple(TopicMemoryProbe(query="X" * 600, evidence_ids=(item,)) for item in evidence_ids)
                    ),
                    global_output=TopicMemoryGlobalOutput(
                        proposals=(TopicMemoryProposal(content=_content("durable"), evidence_ids=evidence_ids),)
                    ),
                    estimator=estimator,
                    limit=1_400,
                ),
                reducer=reducer,
                stage_input_tokens_limits={"reduce": 1_200},
            )
            stages = replace(
                stages,
                global_evolver=ObservedGlobal(
                    TopicMemoryGlobalOutput(
                        proposals=(TopicMemoryProposal(content=_content("durable"), evidence_ids=evidence_ids),)
                    )
                ),
            )
            processor = TopicMemoryProcessor(
                database=profile.database,
                sources=sources,
                topics=topics,
                stages=stages,
                publisher=TopicMemoryAtomicPublisher(profile.database, sources, topics),
                id_factory=lambda: "reduced-topic",
            )
            completion = await processor.process(_assignment(through=3))
            assert completion.outcome is ArtifactProcessingWorkerOutcome.SUCCEEDED
            assert reducer.inputs
            assert all(
                estimator.estimate("reduce\n" + value.model_dump_json(exclude_none=False)) <= 1_200
                for value in reducer.inputs
            )
            async with profile.database.transaction() as connection:
                page = await topics.browse_current(connection, "scope-a", limit=10)
                cursor = await SourceCursorRepository().load(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING)
            assert len(page) == 1 and page[0].source_count == 3
            assert cursor is not None and cursor.cursor.sequence == 3
            assert len(reservations) == 1
            budget = reservations[0]
            assert budget["attempts"] == 1
            assert budget["requests"] == stages.max_requests * (2 + len(reducer.inputs))
            transcript_reserve = stages.input_tokens_limit // 4
            assert budget["tokens"] == stages.max_requests * (
                2 * (stages.input_tokens_limit + transcript_reserve)
                + len(reducer.inputs) * (1_200 + transcript_reserve)
            )
        finally:
            await manager.__aexit__(None, None, None)

    asyncio.run(scenario())


def test_bounded_map_cancels_and_awaits_siblings_on_failure() -> None:
    async def scenario() -> None:
        sibling_started = asyncio.Event()
        sibling_cancelled = False
        sibling_finished = False

        async def work(label: str) -> str:
            nonlocal sibling_cancelled, sibling_finished
            if label == "wait":
                sibling_started.set()
                try:
                    await asyncio.Future()
                except asyncio.CancelledError:
                    sibling_cancelled = True
                    await asyncio.sleep(0)
                    raise
                finally:
                    sibling_finished = True
            await sibling_started.wait()
            raise TopicMemoryGenerationError("boom")

        with pytest.raises(TopicMemoryGenerationError, match="boom"):
            await bounded_map(2, work, ("fail", "wait"))
        assert sibling_cancelled is True
        assert sibling_finished is True

    asyncio.run(scenario())


def _topic_worker_stub_reply(
    payload_input: dict[str, Any],
    overlap_barrier: threading.Barrier | None,
) -> str:
    if "work_id" in payload_input:
        if overlap_barrier is not None:
            overlap_barrier.wait()
        else:
            threading.Event().wait(0.05)
        item = payload_input["evidence"][0]
        raw_content = item["content"]
        text = json.loads(raw_content)["content"] if raw_content.startswith("{") else raw_content
        word = text.split()[0]
        return json.dumps({
            "proposal": {
                "content": {
                    "title": f"{word} title",
                    "summary": f"{word} summary",
                    "detail": item["content"],
                },
                "evidence_ids": [item["evidence_id"]],
            }
        })
    if "component_id" in payload_input:
        return json.dumps({
            "proposals": [
                {"content": proposal["content"], "evidence_ids": proposal["evidence_ids"]}
                for proposal in payload_input["proposals"]
            ]
        })
    if "probes" in payload_input and "evidence" in payload_input:
        return json.dumps({"ambiguous": True, "proposals": []})
    if "probes" in payload_input:
        return json.dumps({"items": [{"probe_ids": [probe["probe_id"]]} for probe in payload_input["probes"]]})
    return json.dumps({
        "probes": [
            {"query": item["content"], "evidence_ids": [item["evidence_id"]]} for item in payload_input["evidence"]
        ]
    })


@pytest.mark.parametrize("concurrency", [None, 2])
def test_topic_worker_generation_concurrency_defaults_to_serial_and_honors_opt_in(
    tmp_path, concurrency: int | None
) -> None:
    lock = threading.Lock()
    in_flight = 0
    max_in_flight = 0
    overlap_barrier = threading.Barrier(2, timeout=5) if concurrency == 2 else None

    class ConcurrencyServer(ThreadingHTTPServer):
        pass

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            nonlocal in_flight, max_in_flight
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            payload_input = json.loads(body["messages"][-1]["content"])

            with lock:
                in_flight += 1
                max_in_flight = max(max_in_flight, in_flight)
                overlapped = in_flight > 1
            try:
                if concurrency is None and overlapped:
                    error = json.dumps({"error": {"message": "rate limited"}}).encode()
                    self.send_response(429)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(error)))
                    self.end_headers()
                    self.wfile.write(error)
                    return
                content_json = _topic_worker_stub_reply(payload_input, overlap_barrier)
            finally:
                with lock:
                    in_flight -= 1

            response = json.dumps({
                "id": "chatcmpl-worker-concurrency",
                "object": "chat.completion",
                "created": 0,
                "model": body["model"],
                "choices": [
                    {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": content_json}}
                ],
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    server = ConcurrencyServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        runtime_config = (
            RuntimeConfig() if concurrency is None else RuntimeConfig(topic_memory_generation_concurrency=concurrency)
        )
        assert runtime_config.generation_concurrency == 4
        config = BuiltinConfig(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / f'worker-concurrency-{concurrency}.db'}"),
            runtime=runtime_config,
            inference=InferenceConfig(
                generation_model="openai-chat:topic-concurrency",
                generation_base_url=AnyHttpUrl(f"http://127.0.0.1:{server.server_address[1]}/v1"),
            ),
        )

        async def prepare() -> ScopeAssignment:
            async with open_builtin_contexts(config) as contexts:
                scope = await contexts.get("scope-a")
                await scope.sources.capture(ContentCapture(source_id="src-1", content="alpha deployment policy"))
                await scope.sources.capture(ContentCapture(source_id="src-2", content="beta billing schedule"))
                async with contexts.database.transaction() as connection:
                    await hold_claim(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING, "worker-a")
                    await ArtifactProcessingIntentRepository().request(
                        connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING
                    )
            return ScopeAssignment(
                binding_name=TOPIC_MEMORY_SOURCE_WINDOW_BINDING,
                scope_id="scope-a",
                artifact_family="topic-memory",
                claimed_request_generation=1,
                worker_id="worker-a",
            )

        assignment = asyncio.run(prepare())
        completion = run_topic_memory_worker(TopicMemoryWorkerSpec(config=config), assignment)
        assert completion == ArtifactProcessingWorkerCompletion()
        assert max_in_flight == (1 if concurrency is None else 2)

        async def published_titles() -> set[str]:
            async with open_builtin_contexts(config) as contexts, contexts.database.transaction() as connection:
                page = await contexts.repositories.topic_memories.browse_current(connection, "scope-a", limit=10)
            return {item.title for item in page}

        assert asyncio.run(published_titles()) == {"alpha title", "beta title"}
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_joint_context_window_overflow_bisects_and_reaches_tail(tmp_path) -> None:
    """An initial unsent context_tokens overflow against the default shared window bisects to the tail."""
    seen_evidence_ids: list[str] = []

    class JointWindowServer(ThreadingHTTPServer):
        pass

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers["Content-Length"])
            body = json.loads(self.rfile.read(length))
            user_message = next(msg["content"] for msg in body["messages"] if msg["role"] == "user")
            payload_input = json.loads(user_message)
            if "work_id" in payload_input and "historical" not in payload_input:
                evidence = payload_input["evidence"]
                proposal = {
                    "content": {
                        "title": "jsonl log fragment",
                        "summary": "jsonl log summary",
                        "detail": "jsonl log detail",
                    },
                    "evidence_ids": [evidence[0]["evidence_id"]],
                }
                content_json = json.dumps({"proposals": [proposal]})
            elif "work_id" in payload_input:
                evidence = payload_input.get("evidence", [])
                refs = [evidence[0]["evidence_id"]] if evidence else payload_input["temporary"][0]["evidence_ids"]
                content_json = json.dumps({
                    "proposal": {
                        "content": {
                            "title": "jsonl log fragment",
                            "summary": "jsonl log summary",
                            "detail": "jsonl log detail",
                        },
                        "evidence_ids": refs,
                    }
                })
            elif "component_id" in payload_input:
                content_json = json.dumps({
                    "proposals": [
                        {"content": proposal["content"], "evidence_ids": proposal["evidence_ids"]}
                        for proposal in payload_input["proposals"]
                    ]
                })
            elif "probes" in payload_input and "evidence" in payload_input:
                content_json = json.dumps({"ambiguous": True, "proposals": []})
            elif "probes" in payload_input:
                content_json = json.dumps({
                    "items": [{"probe_ids": [probe["probe_id"]]} for probe in payload_input["probes"]]
                })
            else:
                evidence = payload_input["evidence"]
                seen_evidence_ids.extend(item["evidence_id"] for item in evidence)
                content_json = json.dumps({
                    "probes": [
                        {
                            "query": "jsonl log decision",
                            "evidence_ids": [evidence[0]["evidence_id"]],
                        }
                    ]
                })
            response = json.dumps({
                "id": "chatcmpl-joint-window",
                "object": "chat.completion",
                "created": 0,
                "model": body["model"],
                "choices": [
                    {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": content_json}}
                ],
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    server = JointWindowServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        jsonl_log = '{"ts":1716805220,"n":10,"ok":true,"p":"log"}\n' * 6_000
        config = BuiltinConfig(
            database=SQLiteConfig(url=f"sqlite+aiosqlite:///{tmp_path / 'joint-window.db'}"),
            inference=InferenceConfig(
                generation_model="openai-chat:joint-window-fixture",
                generation_base_url=AnyHttpUrl(f"http://127.0.0.1:{server.server_address[1]}/v1"),
            ),
        )

        async def prepare() -> ScopeAssignment:
            async with open_builtin_contexts(config) as contexts:
                scope = await contexts.get("scope-a")
                await scope.sources.capture(ContentCapture(source_id="log-1", content=jsonl_log))
                await scope.sources.capture(ContentCapture(source_id="log-2", content=jsonl_log))
                await scope.sources.capture(ContentCapture(source_id="decision-3", content="Final short decision."))
                async with contexts.database.transaction() as connection:
                    await hold_claim(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING, "worker-a")
                    await ArtifactProcessingIntentRepository().request(
                        connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING
                    )
            return ScopeAssignment(
                binding_name=TOPIC_MEMORY_SOURCE_WINDOW_BINDING,
                scope_id="scope-a",
                artifact_family="topic-memory",
                claimed_request_generation=1,
                worker_id="worker-a",
            )

        assignment = asyncio.run(prepare())
        completion = run_topic_memory_worker(TopicMemoryWorkerSpec(config=config), assignment)
        assert completion.outcome is ArtifactProcessingWorkerOutcome.SUCCEEDED

        async def processed_through() -> int | None:
            async with open_builtin_contexts(config) as contexts, contexts.database.transaction() as connection:
                cursor = await SourceCursorRepository().load(connection, "scope-a", TOPIC_MEMORY_SOURCE_WINDOW_BINDING)
            return None if cursor is None else cursor.cursor.sequence

        assert asyncio.run(processed_through()) == 3
        assert seen_evidence_ids
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
