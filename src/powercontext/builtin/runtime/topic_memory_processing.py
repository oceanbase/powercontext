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

"""Topic Memory Source-window orchestration and fenced atomic publication."""

from __future__ import annotations

import asyncio
import json
import logging
from collections import Counter, deque
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping, Sequence
from contextlib import AsyncExitStack, asynccontextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from enum import StrEnum
from itertools import islice
from typing import TYPE_CHECKING, Any, Generic, TypeVar, cast
from uuid import uuid4

from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncConnection
from typing_extensions import override

from powercontext.artifacts import ArtifactRef
from powercontext.builtin.artifacts.generation import (
    SHARED_CONTEXT_TOKENS,
    has_explicit_time,
    recorded_before,
    shared_context_options,
    source_chronology,
)
from powercontext.builtin.artifacts.prompt.service import current_prompt
from powercontext.builtin.artifacts.topic_memory import (
    MAX_TOPIC_MEMORY_DETAIL_LENGTH,
    MAX_TOPIC_MEMORY_QUERY_LENGTH,
    TOPIC_MEMORY_SOURCE_WINDOW_BINDING,
    PublishedTopicMemory,
    TopicMemory,
    TopicMemoryContent,
    TopicMemoryDraft,
    TopicMemoryProjection,
    TopicMemorySearchHit,
    TopicMemorySearchMode,
    chunk_topic_memory_detail,
    prepare_topic_memory_projection,
)
from powercontext.builtin.artifacts.topic_memory.admission import TopicMemoryContentAdmission
from powercontext.builtin.artifacts.topic_memory.generation import (
    MAX_TOPIC_MEMORY_STAGE_ITEMS,
    TOPIC_MEMORY_PROBE_INSTRUCTIONS,
    TopicMemoryAssignmentConflict,
    TopicMemoryEvidence,
    TopicMemoryEvolveInput,
    TopicMemoryEvolveOutput,
    TopicMemoryGenerationError,
    TopicMemoryGlobalInput,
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
    TopicMemoryReductionInput,
    TopicMemoryReductionOutput,
    TopicMemoryTemporaryInput,
    TopicMemoryTemporaryOutput,
    bind_evidence,
    replacement_creates,
    topic_memory_stage_fixed_prompt,
    validate_retryable_output,
)
from powercontext.builtin.artifacts.topic_memory.relatedness import (
    topic_memory_lexical_signature,
    topic_memory_related_components,
    topic_memory_vector_centroid,
)
from powercontext.builtin.artifacts.topic_memory.search import bounded_topic_memory_query
from powercontext.builtin.inference import (
    EmbeddingModel,
    EmbeddingVector,
    GenerationResult,
    InvalidInferenceOutputError,
    StructuredGenerator,
    TokenEstimator,
    character_token_estimator,
    embed_unique,
)
from powercontext.builtin.inference.errors import InferenceBudgetExceededError
from powercontext.builtin.inference.input_guard import recheck_model_retries
from powercontext.builtin.inference.usage import bind_usage_reporter
from powercontext.builtin.persistence.cursors import SourceCursorRepository
from powercontext.builtin.persistence.database import AsyncDatabase
from powercontext.builtin.persistence.errors import ArtifactProcessingClaimLostError, GenerationConflictError
from powercontext.builtin.persistence.generation_sources import check_processing_inputs, require_processing_enabled
from powercontext.builtin.persistence.processing import lock_source_head
from powercontext.builtin.persistence.processing_intents import ArtifactProcessingIntentRepository
from powercontext.builtin.persistence.sources import SourceRepository, StoredSource
from powercontext.builtin.persistence.topic_memory import TopicMemoryRepository
from powercontext.builtin.persistence.topic_memory_budget import (
    MAX_TOPIC_MEMORY_WORK_REQUESTS,
    MAX_TOPIC_MEMORY_WORK_TOKENS,
    RECOVERABLE_TOPIC_MEMORY_REJECTIONS,
    TOPIC_MEMORY_HEAD_CONFLICT,
    TopicMemoryWorkBudget,
    require_topic_memory_work_available,
)
from powercontext.builtin.processing_diagnostics import (
    ProcessingDiagnostics,
    ProcessingFailureReason,
    ProcessingStage,
    attach_diagnostics,
    classify_processing_storage_failure,
)
from powercontext.builtin.runtime.config import BuiltinConfig, InferenceConfig
from powercontext.builtin.runtime.errors import InvalidRuntimeRequestError
from powercontext.builtin.runtime.processing_contracts import (
    ArtifactProcessingWorkAssignment,
    ArtifactProcessingWorkerCompletion,
    ArtifactProcessingWorkerOutcome,
)
from powercontext.builtin.runtime.processing_execution import bounded_map
from powercontext.builtin.runtime.worker_observability import worker_observability
from powercontext.builtin.source_eligibility import is_generation_eligible
from powercontext.builtin.sources import (
    CONTENT_SOURCE_NAME,
    EXTERNAL_SKILL_SNAPSHOT_SOURCE_NAME,
    SKILL_PACKAGE_UPLOAD_SOURCE_NAME,
    SKILL_USAGE_SOURCE_NAME,
    ContentCapture,
    ExternalSkillSnapshotCapture,
    SkillPackageUploadCapture,
    SkillUsageCapture,
    SourceCursor,
)
from powercontext.builtin.sources.origin_cursor import OriginWindow
from powercontext.builtin.statistics import ModelUsageOperation, ModelUsagePurpose
from powercontext.errors import RevisionConflictError
from powercontext.sources import TEXT_EVIDENCE_PROJECTION_KEY, SourceObservation, SourceRef, TextEvidence

if TYPE_CHECKING:
    from powercontext.builtin.artifacts.topic_memory.generation import TopicMemoryStageBudget
    from powercontext.builtin.runtime.protocols import RuntimeTracing
    from powercontext.builtin.runtime.relational import RelationalContexts


logger = logging.getLogger(__name__)

_PLANNER_TEXT_PREVIEW_LENGTH = 512
MAX_TOPIC_MEMORY_SOURCE_CHARACTERS = 4 * 1024 * 1024
MAX_TOPIC_MEMORY_SOURCE_NODES = 65_536
MAX_TOPIC_MEMORY_SOURCE_DEPTH = 32
MAX_TOPIC_MEMORY_WINDOW_SOURCES = 100

# Rejections worth recording on the frontier. ``source_complexity_limit`` is decided
# by this window's own input, so a retry replays the same rejection. Generated
# rejections can be cleared by a later bounded attempt; the attempt ceiling bounds
# how many retries they may spend.
RECORDED_TOPIC_MEMORY_REJECTIONS = frozenset({"source_complexity_limit"}) | RECOVERABLE_TOPIC_MEMORY_REJECTIONS

InputT = TypeVar("InputT", bound=BaseModel)
OutputT = TypeVar("OutputT")


class _ReservedTopicMemoryGenerator(Generic[InputT, OutputT]):
    def __init__(
        self,
        delegate: StructuredGenerator[InputT, OutputT],
        reserve: Callable[[BaseModel, str], Awaitable[None]],
        stage: str,
    ) -> None:
        self.delegate = delegate
        self.reserve = reserve
        self.stage = stage

    async def generate(self, value: InputT, /) -> GenerationResult[OutputT]:
        await self.reserve(value, self.stage)
        return await self.delegate.generate(value)


UsageReporter = Callable[[ModelUsagePurpose, ModelUsageOperation, Any], Awaitable[None]]


class ArtifactProcessingWaveKind(StrEnum):
    """Legacy Topic window metadata; generic supervision has no waves."""

    EXPLICIT = "explicit"
    AUTOMATIC = "automatic"


@dataclass(frozen=True, slots=True)
class TopicMemoryWindowAssignment:
    """A private finite window used only by the Topic domain pipeline."""

    binding_name: str
    scope_id: str
    source_after: int
    source_through: int
    wave_target: int
    claimed_flush_generation: int
    cursor_generation: int | None
    wave_kind: ArtifactProcessingWaveKind
    # The claim token of the invocation on its intent row.
    worker_id: str
    origin: OriginWindow | None = None

    @property
    def count(self) -> int:
        return len(self.origin.positions) if self.origin else self.source_through - self.source_after

    @property
    def budget_after(self) -> int:
        # Charge retries to the first actual position, even if another origin is still pending before it.
        return self.origin.positions[0] - 1 if self.origin else self.source_after

    @property
    def next_cursor(self) -> SourceCursor:
        return self.origin.consume() if self.origin else SourceCursor(sequence=self.source_through)

    async def read(self, connection: AsyncConnection, sources: SourceRepository) -> tuple[StoredSource, ...]:
        if self.origin:
            return await self.origin.read(connection, self.scope_id, sources)
        stored = await sources.list_window(
            connection, self.scope_id, after=self.source_after, through=self.source_through
        )
        if tuple(row.journal_position for row in stored) != tuple(
            range(self.source_after + 1, self.source_through + 1)
        ):
            raise TopicMemoryGenerationError("source_window_changed")
        return stored


TopicMemoryCommitAuthorizer = Callable[
    [AsyncConnection, str, Sequence["PreparedTopicMemoryOperation"]], Awaitable[None]
]
TopicMemoryCommitHook = Callable[[AsyncConnection], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class TopicMemoryStageSet:
    """Injected stage ports; arbitrary generator instances remain process-local."""

    probe: StructuredGenerator[TopicMemoryProbeInput, TopicMemoryProbeOutput]
    global_evolver: StructuredGenerator[TopicMemoryGlobalInput, TopicMemoryGlobalOutput]
    planner: StructuredGenerator[TopicMemoryPlannerInput, TopicMemoryPlannerOutput]
    evolver: StructuredGenerator[TopicMemoryEvolveInput, TopicMemoryEvolveOutput]
    temporary: StructuredGenerator[TopicMemoryTemporaryInput, TopicMemoryTemporaryOutput]
    reconciler: StructuredGenerator[TopicMemoryReconcileInput, TopicMemoryReconcileOutput]
    estimator: TokenEstimator
    input_tokens_limit: int
    fixed_prompts: Mapping[str, str] = field(default_factory=dict)
    reducer: StructuredGenerator[TopicMemoryReductionInput, TopicMemoryReductionOutput] | None = None
    max_requests: int = 2
    transcript_reserve: int | None = None
    stage_input_tokens_limits: Mapping[str, int] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if (
            self.input_tokens_limit < 1
            or self.max_requests < 1
            or (self.transcript_reserve is not None and self.transcript_reserve < 1)
            or any(limit < 1 for limit in self.stage_input_tokens_limits.values())
        ):
            raise ValueError("Topic Memory input token limit must be positive")  # noqa: TRY003

    def input_limit(self, stage: str) -> int:
        """Intersect the shared selection ceiling with the executing stage's allowance."""

        return min(self.input_tokens_limit, self.stage_input_tokens_limits.get(stage, self.input_tokens_limit))

    def fits(self, value: BaseModel, stage: str = "") -> bool:
        fixed = self.fixed_prompts.get(stage, stage)
        estimated = self.estimator.estimate(f"{fixed}\n{value.model_dump_json(exclude_none=False)}")
        return estimated <= self.input_limit(stage)


class TopicMemoryWorkerSpec(BaseModel):
    """Picklable child bootstrap configuration with a permanently redacted repr."""

    config: BuiltinConfig = Field(repr=False)
    worker_security: dict[str, Any] | None = Field(default=None, repr=False)

    @override
    def __repr__(self) -> str:
        return "TopicMemoryWorkerSpec(config=**********)"


@dataclass(frozen=True, slots=True)
class PreparedTopicMemoryOperation:
    """One fully projected CREATE or exact-head UPDATE ready for a short transaction."""

    proposal_id: str
    artifact_id: str
    current: TopicMemory | None
    draft: TopicMemoryDraft
    projection: TopicMemoryProjection


class TopicMemoryWindowSelector:
    """Choose the largest prefix of a journal or origin window that fits the Topic budgets."""

    def __init__(
        self,
        database: AsyncDatabase,
        sources: SourceRepository,
        estimator: TokenEstimator,
        *,
        context_window_tokens: int,
        input_tokens_limit: int | None = None,
        probe_fixed_prompt: str | None = None,
    ) -> None:
        self._database = database
        self.sources = sources
        self._estimator = estimator
        # The derived share of the context window is an estimate of the Probe
        # allowance; a configured operation allowance may only narrow it.
        derived_limit = max(1, int(context_window_tokens * 0.80))
        self._input_limit = (
            derived_limit if input_tokens_limit is None else max(1, min(derived_limit, input_tokens_limit))
        )
        self._probe_fixed_prompt = (
            topic_memory_stage_fixed_prompt(
                TOPIC_MEMORY_PROBE_INSTRUCTIONS,
                TopicMemoryProbeInput,
                TopicMemoryProbeOutput,
            )
            if probe_fixed_prompt is None
            else probe_fixed_prompt
        )

    async def select(self, scope_id: str, source_after: int, source_ceiling: int, /) -> int:
        source_ceiling = min(source_ceiling, source_after + MAX_TOPIC_MEMORY_WINDOW_SOURCES)
        limit = source_ceiling - source_after
        async with self._database.transaction() as connection:
            await require_topic_memory_work_available(
                connection, scope_id, TOPIC_MEMORY_SOURCE_WINDOW_BINDING, source_after
            )
            await require_processing_enabled(connection, scope_id)
            stored = await self.sources.list_window(connection, scope_id, after=source_after, through=source_ceiling)
        if len(stored) != limit or tuple(item.journal_position for item in stored) != tuple(
            range(source_after + 1, source_ceiling + 1)
        ):
            raise TopicMemoryGenerationError("source_window_changed")
        return source_after + await self._fit(stored)

    async def select_origin(self, scope_id: str, origin: OriginWindow) -> OriginWindow:
        async with self._database.transaction() as connection:
            await require_topic_memory_work_available(
                connection, scope_id, TOPIC_MEMORY_SOURCE_WINDOW_BINDING, origin.positions[0] - 1
            )
            await require_processing_enabled(connection, scope_id)
            stored = await origin.read(connection, scope_id, self.sources)
        size = await self._fit(stored)
        return replace(origin, positions=origin.positions[:size])

    async def _fit(self, stored: tuple[StoredSource, ...]) -> int:
        # End the Window before the first Source it cannot take, without projecting
        # later ones: a failing or oversized Source must not shrink the prefix before it.
        evidence: list[TopicMemoryEvidence] = []
        characters = 0
        for index, item in enumerate(stored, start=1):
            # Lineage-only entries still belong to the contiguous Journal window.
            if not is_generation_eligible(item.value):
                continue
            try:
                projected = await _project_evidence(index, item, self.sources)
            except TopicMemoryGenerationError:
                # End before it; at the frontier, a singleton Worker persists its rejection.
                return max(index - 1, 1)
            characters += len(projected.content)
            evidence.append(projected)
            # The first eligible Source forms a Window even when it alone exceeds the budget.
            if (
                characters > MAX_TOPIC_MEMORY_SOURCE_CHARACTERS
                or not await asyncio.to_thread(self._probe_fits, evidence)
            ) and len(evidence) > 1:
                return index - 1
        return len(stored)

    def _probe_fits(self, evidence: Sequence[TopicMemoryEvidence]) -> bool:
        request = f"{self._probe_fixed_prompt}\n{TopicMemoryProbeInput(evidence=tuple(evidence)).model_dump_json()}"
        return self._estimator.estimate(request) <= self._input_limit


class TopicMemoryAtomicPublisher:
    """Publish a complete Window with one Cursor CAS and one database transaction."""

    def __init__(
        self,
        database: AsyncDatabase,
        sources: SourceRepository,
        topics: TopicMemoryRepository,
        *,
        cursors: SourceCursorRepository | None = None,
        intents: ArtifactProcessingIntentRepository | None = None,
        commit_authorizer: TopicMemoryCommitAuthorizer | None = None,
    ) -> None:
        self._database = database
        self._sources = sources
        self._topics = topics
        self._cursors = SourceCursorRepository() if cursors is None else cursors
        self._intents = ArtifactProcessingIntentRepository() if intents is None else intents
        self._commit_authorizer = commit_authorizer

    async def publish(  # noqa: C901
        self,
        assignment: TopicMemoryWindowAssignment,
        evidence: Mapping[str, StoredSource],
        operations: Sequence[PreparedTopicMemoryOperation],
        /,
        *,
        work_budget: TopicMemoryWorkBudget | None = None,
        scope_version: int | None = None,
        context_refs: tuple[SourceRef, ...] = (),
        commit_hook: TopicMemoryCommitHook | None = None,
    ) -> None:
        if (
            assignment.binding_name != TOPIC_MEMORY_SOURCE_WINDOW_BINDING
            or not 0 <= assignment.source_after < assignment.source_through <= assignment.wave_target
            or len(operations) > MAX_TOPIC_MEMORY_STAGE_ITEMS
        ):
            raise TopicMemoryGenerationError("invalid_window")
        artifact_ids = [operation.artifact_id for operation in operations]
        proposal_ids = [operation.proposal_id for operation in operations]
        if (
            len(artifact_ids) != len(set(artifact_ids))
            or len(proposal_ids) != len(set(proposal_ids))
            or any(
                operation.current is not None
                and (
                    operation.current.artifact_id != operation.artifact_id
                    or operation.current.as_ref() not in operation.draft.artifacts
                )
                for operation in operations
            )
        ):
            raise TopicMemoryGenerationError("duplicate_operation")
        async with (
            classify_processing_storage_failure("topic-memory-publish-storage"),
            self._database.transaction() as connection,
        ):
            # Make SQLite acquire the outer write transaction before the Cursor
            # repository's insert-CAS savepoint. It also freezes Source capture
            # for this scope while the exact Window is revalidated.
            await lock_source_head(connection, assignment.scope_id)
            cursor = await self._cursors.load(
                connection,
                assignment.scope_id,
                assignment.binding_name,
                for_update=True,
            )
            actual_position = 0 if cursor is None else cursor.cursor.sequence
            actual_generation = None if cursor is None else cursor.generation
            if actual_position != assignment.source_after or actual_generation != assignment.cursor_generation:
                raise GenerationConflictError(
                    assignment.binding_name,
                    assignment.cursor_generation,
                    actual_generation,
                )
            count = assignment.count
            stored = await assignment.read(connection, self._sources)
            ordered_evidence = tuple(sorted(evidence, key=_opaque_ordinal))
            if not count <= len(evidence) <= MAX_TOPIC_MEMORY_WINDOW_SOURCES or ordered_evidence != tuple(
                _evidence_id(index) for index in range(1, len(evidence) + 1)
            ):
                raise TopicMemoryGenerationError("invalid_evidence")
            expected = tuple(evidence[key] for key in ordered_evidence)
            stored = await self._sources.with_predecessors(
                connection, assignment.scope_id, stored, through=assignment.source_through, limit=len(expected)
            )
            if tuple((item.ref, item.value) for item in stored) != tuple((item.ref, item.value) for item in expected):
                raise TopicMemoryGenerationError("source_window_changed")
            inputs = tuple(item.ref for item in stored if is_generation_eligible(item.value))
            # Match purge and the other Source publishers: original rows, then intent, then Scope.
            refs = inputs + context_refs
            if refs and not await self._sources.check_inputs(connection, assignment.scope_id, refs, for_update=True):
                raise InvalidRuntimeRequestError("source_input_unavailable")
            await self._intents.require_claim(
                connection, assignment.scope_id, assignment.binding_name, assignment.worker_id
            )
            await require_processing_enabled(
                connection, assignment.scope_id, expected_version=scope_version, for_update=True
            )
            allowed_sources = {(ref.source_type, ref.source_id) for ref in inputs}
            for operation in operations:
                cited_sources = {(item.source_type, item.source_id) for item in operation.draft.sources}
                if not cited_sources or not cited_sources <= allowed_sources:
                    raise TopicMemoryGenerationError("invalid_evidence")
            if self._commit_authorizer is not None:
                await self._commit_authorizer(connection, assignment.scope_id, operations)
            if work_budget is not None:
                await work_budget.complete(connection)
            await self._cursors.save(
                connection,
                assignment.scope_id,
                assignment.binding_name,
                assignment.next_cursor,
                expected_generation=assignment.cursor_generation,
            )
            ordered = sorted(operations, key=_operation_order)
            position = 0
            while position < len(ordered):
                operation = ordered[position]
                if operation.current is not None:
                    await self._topics.publish_revision(
                        connection,
                        assignment.scope_id,
                        operation.current,
                        operation.draft,
                        operation.projection,
                    )
                    position += 1
                    continue
                next_position = position + 1
                while next_position < len(ordered) and ordered[next_position].current is None:
                    next_position += 1
                creates = ordered[position:next_position]
                await self._topics.publish_creates(
                    connection,
                    assignment.scope_id,
                    tuple((item.artifact_id, item.draft, item.projection) for item in creates),
                    known_sources=stored,
                )
                position = next_position
            # The row is already locked, so this takes no new lock. It still rejects a claim changed
            # within this transaction, before the final hook ends it.
            await self._intents.require_claim(
                connection, assignment.scope_id, assignment.binding_name, assignment.worker_id
            )
            if commit_hook is not None:
                await commit_hook(connection)


class _OriginBoundTopic(PublishedTopicMemory):
    """A transient match against this window. An update must cite at least one matching source."""

    matching_ids: tuple[str, ...]


def _matches(publication: PublishedTopicMemory, ids: tuple[str, ...]) -> bool:
    return not isinstance(publication, _OriginBoundTopic) or not set(ids).isdisjoint(publication.matching_ids)


def _only_older_evidence(incoming: tuple[StoredSource, ...], previous: tuple[StoredSource, ...]) -> bool:
    """An undated backfill alone cannot replace a newer fact from the same origin."""
    if not previous:
        return False
    for item in incoming:
        if item.origin_ref is None:
            return False
        timing = source_chronology(item)
        same = [row for row in previous if row.origin_scope_id == item.origin_scope_id]
        if (
            not same
            or has_explicit_time(timing)
            or not all(recorded_before(timing, source_chronology(row)) for row in same)
        ):
            return False
    return True


def _topic_comparison_refs(topic: TopicMemory) -> tuple[ArtifactRef, ...]:
    """Check at most one previous revision, even after a run of supplements."""
    current = topic.as_ref()
    earlier = (
        ref
        for ref in topic.lineage.artifacts
        if ref.family == current.family and ref.artifact_id == current.artifact_id and ref.revision < current.revision
    )
    prior = min(earlier, key=lambda ref: ref.revision, default=None)
    return (current,) if prior is None else (current, prior)


def _newer_topic_revision(
    cited: tuple[StoredSource, ...],
    refs: tuple[ArtifactRef, ...],
    history: Mapping[tuple[str, str, int], tuple[StoredSource, ...]],
) -> ArtifactRef | None:
    # An earlier supplement cites older material directly. Keep comparing against the newer fact
    # so a message recorded between the two cannot replace that fact on its next delivery.
    current = refs[0]
    previous = history.get((current.family, current.artifact_id, current.revision), ())
    if len(refs) > 1:
        prior = refs[1]
        earlier = history.get((prior.family, prior.artifact_id, prior.revision), ())
        # A purged supplement can lose its direct timing while the protected evidence is still readable.
        if not previous or _only_older_evidence(previous, earlier):
            current, previous = prior, earlier
    return current if _only_older_evidence(cited, previous) else None


def _topic_supplement(previous: TopicMemoryContent, proposed: TopicMemoryContent) -> TopicMemoryContent | None:
    """Treat only literal extensions as earlier context. Never promote them to the current summary."""
    if proposed.title != previous.title:
        return None
    additions = []
    for current, updated in ((previous.detail, proposed.detail), (previous.summary, proposed.summary)):
        if not updated.startswith(current):
            return None
        suffix = updated[len(current) :]
        if suffix and current[-1].isalnum() and suffix[0].isalnum():
            # Extending a word or a number can change the fact itself.
            return None
        extra = suffix.strip()
        if extra and extra not in previous.detail and extra not in previous.summary and extra not in additions:
            additions.append(extra)
    if not additions:
        return None
    detail = previous.detail + "\n\n[Earlier context]\n" + "\n".join(additions)
    if len(detail) > MAX_TOPIC_MEMORY_DETAIL_LENGTH:
        return None
    return TopicMemoryContent(title=previous.title, summary=previous.summary, detail=detail)


class TopicMemoryProcessor:
    """Connect the R3 Worker contract to R4 retrieval and atomic publication."""

    def __init__(
        self,
        *,
        database: AsyncDatabase,
        sources: SourceRepository,
        topics: TopicMemoryRepository,
        stages: TopicMemoryStageSet,
        publisher: TopicMemoryAtomicPublisher,
        embedding_model: EmbeddingModel | None = None,
        usage_reporter: UsageReporter | None = None,
        generation_concurrency: int = 1,
        search_concurrency: int | None = None,
        history_max_candidates: int = 20,
        history_rrf_threshold: int = 70,
        history_min_candidates: int = 5,
        vector_readiness=None,
        id_factory: Callable[[], str] | None = None,
        prompt_refs: Mapping[str, ArtifactRef] | None = None,
        tracing: RuntimeTracing | None = None,
    ) -> None:
        self._tracing = tracing
        self._database = database
        self._sources = sources
        self._topics = topics
        self._work_budget: ContextVar[TopicMemoryWorkBudget | None] = ContextVar(
            "topic_memory_work_budget", default=None
        )
        self._window_inputs: ContextVar[tuple[int, tuple[SourceRef, ...]] | None] = ContextVar(
            "topic_memory_window_inputs", default=None
        )
        self._local_requests = 0
        self._local_tokens = 0
        self._stages = replace(
            stages,
            probe=_ReservedTopicMemoryGenerator(stages.probe, self._reserve_stage, "probe"),
            global_evolver=_ReservedTopicMemoryGenerator(stages.global_evolver, self._reserve_stage, "global"),
            planner=_ReservedTopicMemoryGenerator(stages.planner, self._reserve_stage, "planner"),
            evolver=_ReservedTopicMemoryGenerator(stages.evolver, self._reserve_stage, "evolve"),
            temporary=_ReservedTopicMemoryGenerator(stages.temporary, self._reserve_stage, "temporary"),
            reconciler=_ReservedTopicMemoryGenerator(stages.reconciler, self._reserve_stage, "reconcile"),
            reducer=None
            if stages.reducer is None
            else _ReservedTopicMemoryGenerator(stages.reducer, self._reserve_stage, "reduce"),
        )
        self._publisher = publisher
        self._embedding_model = embedding_model
        self._document_vectors: ContextVar[dict[str, EmbeddingVector] | None] = ContextVar(
            "topic_memory_document_vectors", default=None
        )
        self._usage_reporter = usage_reporter
        if generation_concurrency < 1:
            raise ValueError("generation_concurrency must be positive")  # noqa: TRY003
        resolved_search_concurrency = generation_concurrency if search_concurrency is None else search_concurrency
        if resolved_search_concurrency < 1:
            raise ValueError("search_concurrency must be positive")  # noqa: TRY003
        self._generation_concurrency = generation_concurrency
        self._search_concurrency_limit = resolved_search_concurrency
        self._history_max = history_max_candidates
        self._history_threshold = history_rrf_threshold
        self._history_min = history_min_candidates
        self._vector_readiness = vector_readiness
        self._id_factory = (lambda: str(uuid4())) if id_factory is None else id_factory
        self._prompt_refs: Mapping[str, ArtifactRef] = prompt_refs or {}
        self._used_stages: set[str] = set()

    @property
    def _concurrency(self) -> int:
        # Budget reservations before each generation use nested transactions.
        if self._generation_concurrency > 1 and self._database is not None and self._database.owns_shared_transaction():
            return 1
        return self._generation_concurrency

    @property
    def _search_concurrency(self) -> int:
        # Searches open read transactions and stay inline inside an active shared transaction.
        if (
            self._search_concurrency_limit > 1
            and self._database is not None
            and self._database.owns_shared_transaction()
        ):
            return 1
        return self._search_concurrency_limit

    def _used_prompt_refs(self) -> tuple[ArtifactRef, ...]:
        """Custom Prompt revisions of the stages this run actually invoked, in a stable order."""

        refs: list[ArtifactRef] = []
        for stage in ("probe", "global", "planner", "evolve", "temporary", "reduce", "reconcile"):
            if (
                stage in self._used_stages
                and (reference := self._prompt_refs.get(stage)) is not None
                and all(reference != existing for existing in refs)
            ):
                refs.append(reference)
        return tuple(refs)

    async def process(
        self,
        assignment: TopicMemoryWindowAssignment,
        /,
        *,
        commit_hook: TopicMemoryCommitHook | None = None,
    ) -> ArtifactProcessingWorkerCompletion:
        if (
            assignment.binding_name != TOPIC_MEMORY_SOURCE_WINDOW_BINDING
            or not 0 <= assignment.source_after < assignment.source_through <= assignment.wave_target
        ):
            raise TopicMemoryGenerationError("invalid_window")
        budget = TopicMemoryWorkBudget(
            self._database,
            scope_id=assignment.scope_id,
            binding_name=assignment.binding_name,
            source_after=assignment.budget_after,
            cursor_position=assignment.source_after,
            source_through=assignment.source_through,
            cursor_generation=assignment.cursor_generation,
            claim_token=assignment.worker_id,
        )
        token = self._work_budget.set(budget)
        vector_token = self._document_vectors.set({})
        window_token = self._window_inputs.set(None)
        self._used_stages.clear()
        with nullcontext() if self._vector_readiness is None else self._vector_readiness.capture():
            try:
                await budget.begin()
                try:
                    with (
                        nullcontext()
                        if self._tracing is None
                        else self._tracing.stage("topic_memory.prepare", attributes={})
                    ):
                        stored, scope_version, history = await self._read_window(assignment)
                        primary_count = assignment.count
                        projected = await _project_window(stored[:primary_count], self._sources)
                        projected, stored = await self._supplement(projected, stored, primary_count)
                        projected, context_refs = self._with_context(projected, stored, primary_count, history)
                        evidence = {_evidence_id(index): item for index, item in enumerate(stored, start=1)}
                        self._window_inputs.set((
                            scope_version,
                            tuple(item.ref for item in stored if is_generation_eligible(item.value)) + context_refs,
                        ))
                        with recheck_model_retries(self._check_window_inputs):
                            proposals, candidates = (
                                await self._generate(assignment.scope_id, projected) if projected else ((), {})
                            )
                        operations = await self._prepare_operations(
                            assignment.scope_id, proposals, candidates, evidence
                        )
                    try:
                        with (
                            nullcontext()
                            if self._tracing is None
                            else self._tracing.stage("topic_memory.commit", attributes={})
                        ):
                            await self._publisher.publish(
                                assignment,
                                evidence,
                                operations,
                                work_budget=budget,
                                scope_version=scope_version,
                                context_refs=context_refs,
                                commit_hook=commit_hook,
                            )
                    except RevisionConflictError:
                        # A concurrent replace or Dream moved a Topic head after this attempt read it.
                        # Recording the cause hands the attempt back; its reservations stay charged. Only a
                        # generated proposal can target an existing head, and every stage reserves before its
                        # call, so each recomputation spends from the frontier's request and token ceilings.
                        await budget.record_failure(TOPIC_MEMORY_HEAD_CONFLICT)
                        return ArtifactProcessingWorkerCompletion(ArtifactProcessingWorkerOutcome.HEAD_CONFLICT)
                except InferenceBudgetExceededError:
                    await budget.record_failure("input_budget_exceeded")
                    raise
                except TopicMemoryGenerationError as error:
                    if error.code in RECORDED_TOPIC_MEMORY_REJECTIONS:
                        await budget.fail(error.code)
                    else:
                        await budget.record_failure(error.code)
                    raise
            except ArtifactProcessingClaimLostError:
                return ArtifactProcessingWorkerCompletion(ArtifactProcessingWorkerOutcome.LEADERSHIP_LOST)
            except GenerationConflictError:
                return ArtifactProcessingWorkerCompletion(ArtifactProcessingWorkerOutcome.CURSOR_CONFLICT)
            except RevisionConflictError:
                # Not raised by publication, so this attempt keeps counting toward the ceiling.
                return ArtifactProcessingWorkerCompletion(ArtifactProcessingWorkerOutcome.HEAD_CONFLICT)
            finally:
                self._window_inputs.reset(window_token)
                self._document_vectors.reset(vector_token)
                self._work_budget.reset(token)
        return ArtifactProcessingWorkerCompletion()

    async def _reserve_stage(self, value: BaseModel, stage: str) -> None:
        self._used_stages.add(stage)
        if not self._stages.fits(value, stage):
            raise self._input_budget_error(value, stage, input_item_count=_topic_memory_item_count(value))
        # Reserve every structured retry's entire input + output/transcript
        # capacity, even if the provider returns no usage or fails mid-call.
        reserve = self._stages.transcript_reserve
        if reserve is None:
            reserve = max(1, self._stages.input_tokens_limit // 4)
        limit = self._stages.input_limit(stage)
        capacity = limit + reserve
        await self._reserve(requests=self._stages.max_requests, tokens=self._stages.max_requests * capacity)

    def _estimate_stage_input(self, value: BaseModel, stage: str) -> int:
        fixed = self._stages.fixed_prompts.get(stage, stage)
        return self._stages.estimator.estimate(f"{fixed}\n{value.model_dump_json(exclude_none=False)}")

    def _token_estimator_id(self) -> str | None:
        try:
            return self._stages.estimator.profile.estimator_id
        except Exception:
            return None

    def _input_budget_error(
        self,
        value: BaseModel,
        stage: str,
        *,
        input_item_count: int | None = None,
        code: str = "input_budget_exceeded",
    ) -> TopicMemoryGenerationError:
        try:
            estimate = self._estimate_stage_input(value, stage)
        except Exception:
            estimate = None
        return attach_diagnostics(
            TopicMemoryGenerationError(code),
            ProcessingDiagnostics(
                stage=ProcessingStage.BUSINESS_VALIDATION,
                reason=ProcessingFailureReason.CONTEXT_OVERFLOW,
                input_item_count=input_item_count,
                estimated_input_tokens=estimate,
                token_estimator_id=self._token_estimator_id(),
                effective_budget=self._stages.input_limit(stage),
                failure_location=stage,
            ),
        )

    async def _check_window_inputs(self) -> None:
        budget = self._work_budget.get()
        inputs = self._window_inputs.get()
        if budget is not None and inputs is not None:
            version, refs = inputs
            async with self._database.transaction() as connection:
                await check_processing_inputs(
                    connection, budget.scope_id, self._sources, refs, expected_version=version
                )

    async def _reserve(self, *, requests: int, tokens: int) -> None:
        budget = self._work_budget.get()
        if budget is not None:
            await self._check_window_inputs()
            await budget.reserve(requests=requests, tokens=tokens)
            return
        # Private stage helpers also have a finite allowance when used alone.
        # The public process entrypoint ALWAYS uses the durable reservation.
        requests_after = self._local_requests + requests
        tokens_after = self._local_tokens + tokens
        if requests_after > MAX_TOPIC_MEMORY_WORK_REQUESTS or tokens_after > MAX_TOPIC_MEMORY_WORK_TOKENS:
            token_ceiling = requests_after <= MAX_TOPIC_MEMORY_WORK_REQUESTS
            raise attach_diagnostics(
                TopicMemoryGenerationError("window_provider_budget_exceeded"),
                ProcessingDiagnostics(
                    stage=ProcessingStage.GENERATION,
                    reason=ProcessingFailureReason.USAGE_LIMIT,
                    estimated_input_tokens=tokens_after if token_ceiling else None,
                    effective_budget=MAX_TOPIC_MEMORY_WORK_TOKENS if token_ceiling else None,
                    failure_location="window_provider_budget_exceeded",
                ),
            )
        self._local_requests = requests_after
        self._local_tokens = tokens_after

    async def _embed_documents(
        self, model: EmbeddingModel, groups: Sequence[tuple[str, ...]], purpose: ModelUsagePurpose
    ) -> tuple[tuple[EmbeddingVector, ...], ...]:
        cache = self._document_vectors.get()
        seen = set() if cache is None else set(cache)
        requests = tokens = 0
        for texts in groups:
            pending = set(texts).difference(seen)
            if pending:
                # Preserve the per-topic token floor and the per-text request ceiling.
                requests += len(pending)
                tokens += max(1, sum(self._stages.estimator.estimate(text) for text in pending))
                seen.update(pending)
        with self._usage(purpose, embedding=True):
            if requests:
                await self._reserve(requests=requests, tokens=tokens)
            try:
                result = await embed_unique(model, tuple(text for texts in groups for text in texts), cache=cache)
            except InvalidInferenceOutputError as error:
                attach_diagnostics(
                    error,
                    ProcessingDiagnostics(
                        stage=ProcessingStage.EMBEDDING,
                        reason=ProcessingFailureReason.INVALID_OUTPUT,
                        failure_location="topic-memory-index",
                    ),
                )
                raise
        vectors = iter(result.vectors)
        return tuple(tuple(islice(vectors, len(texts))) for texts in groups)

    async def _supplement(
        self,
        projected: tuple[TopicMemoryEvidence, ...],
        stored: tuple[StoredSource, ...],
        count: int,
    ) -> tuple[tuple[TopicMemoryEvidence, ...], tuple[StoredSource, ...]]:
        """Use spare budget for one-hop context without shrinking a selected primary window."""
        characters = sum(len(item.content) for item in projected)
        for index, item in enumerate(stored[count:], start=count + 1):
            try:
                extra = await _project_evidence(index, item, self._sources)
            except TopicMemoryGenerationError as error:
                if error.code == "source_complexity_limit":
                    break
                raise
            characters += len(extra.content)
            if characters > MAX_TOPIC_MEMORY_SOURCE_CHARACTERS or not self._stages.fits(
                TopicMemoryProbeInput(evidence=(*projected, extra)), "probe"
            ):
                break
            projected = (*projected, extra)
            count = index
        return projected, stored[:count]

    def _with_context(
        self,
        evidence: tuple[TopicMemoryEvidence, ...],
        stored: tuple[StoredSource, ...],
        primary_count: int,
        history: tuple[StoredSource, ...],
    ) -> tuple[tuple[TopicMemoryEvidence, ...], tuple[SourceRef, ...]]:
        # Select the actual window and explicit references first. Background has no citable identity.
        ceiling = None
        for views, used in shared_context_options(stored[:primary_count], stored, history):
            if ceiling is None:
                baseline = self._estimate_stage_input(TopicMemoryProbeInput(evidence=evidence), "probe")
                ceiling = min(self._stages.input_limit("probe"), baseline + SHARED_CONTEXT_TOKENS)
                if baseline >= ceiling:
                    break
            enhanced = []
            for item in evidence:
                row = stored[_opaque_ordinal(item.evidence_id) - 1]
                view = views.get(row.journal_position)
                if view is not None:
                    payload = json.loads(item.content)
                    payload["metadata"]["scope_reference"] = view
                    content = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                    item = item.model_copy(update={"content": content, "scope_reference": view})
                enhanced.append(item)
            if sum(len(item.content) for item in enhanced) > MAX_TOPIC_MEMORY_SOURCE_CHARACTERS:
                continue
            request = TopicMemoryProbeInput(evidence=tuple(enhanced))
            # The fallback stage can have a lower limit and repeats reference metadata on every fragment.
            if self._estimate_stage_input(request, "probe") <= ceiling and self._evidence_batch_fits(
                request.evidence, "temporary"
            ):
                return request.evidence, tuple(item.ref for item in used)
        return evidence, ()

    async def _read_window(
        self, assignment: TopicMemoryWindowAssignment
    ) -> tuple[tuple[StoredSource, ...], int, tuple[StoredSource, ...]]:
        count = assignment.count
        if count > MAX_TOPIC_MEMORY_WINDOW_SOURCES:
            raise TopicMemoryGenerationError("source_complexity_limit")
        async with self._database.transaction() as connection:
            version = await require_processing_enabled(connection, assignment.scope_id)
            stored = await assignment.read(connection, self._sources)
            stored = await self._sources.with_predecessors(
                connection,
                assignment.scope_id,
                stored,
                through=assignment.source_through,
                limit=MAX_TOPIC_MEMORY_WINDOW_SOURCES,
            )
            history = await self._sources.recent_history(
                connection, assignment.scope_id, stored[:count], through=assignment.budget_after
            )
        return stored, version, history

    async def _generate(
        self,
        scope_id: str,
        evidence: tuple[TopicMemoryEvidence, ...],
    ) -> tuple[tuple[TopicMemoryProposal, ...], dict[str, PublishedTopicMemory]]:
        probes = await self._probe(evidence)
        if not probes:
            return (), {}
        probe_candidates, candidates, planner_history = await self._history(scope_id, probes, evidence)
        # Keep stage identities local to this generation, including inputs later compacted away.
        internal_ids = {item.probe_id for item in probe_candidates}
        global_input = TopicMemoryGlobalInput(
            evidence=evidence,
            probes=probe_candidates,
            historical=tuple(_historical_slot(key, value) for key, value in candidates.items()),
        )
        if self._stages.fits(global_input, "global"):
            with self._usage(ModelUsagePurpose.TOPIC_MEMORY_GENERATION):
                global_output = (await self._stages.global_evolver.generate(global_input)).output
            if not global_output.ambiguous and self._global_targets_bind(global_output.proposals, candidates):
                eligible = {item.evidence_id for item in evidence}
                drafts = tuple(bind_evidence(item, eligible) for item in global_output.proposals)
                proposals = self._validate_proposals(drafts, evidence, candidates, internal_ids=internal_ids)
                return await self._coordinate(scope_id, proposals, candidates, evidence, internal_ids=internal_ids)
        proposals, initial_hits, coverage = await self._plan(
            probe_candidates, planner_history, evidence, candidates, internal_ids=internal_ids
        )
        coordinated, candidates = await self._coordinate(
            scope_id,
            proposals,
            candidates,
            evidence,
            initial_hits=initial_hits,
            coverage=coverage,
            internal_ids=internal_ids,
        )
        if coverage is not None:
            coverage.validate(coordinated)
        return coordinated, candidates

    async def _probe(self, evidence: tuple[TopicMemoryEvidence, ...]) -> tuple[TopicMemoryProbe, ...]:
        async def probe_batch(batch: tuple[TopicMemoryEvidence, ...]) -> tuple[TopicMemoryProbe, ...]:
            with self._usage(ModelUsagePurpose.TOPIC_MEMORY_GENERATION):
                output = (await self._stages.probe.generate(TopicMemoryProbeInput(evidence=batch))).output
            eligible = {item.evidence_id for item in batch}
            grounded = tuple(bind_evidence(item, eligible) for item in output.probes)
            self._validate_probes(grounded, batch)
            return grounded

        # Compact in evidence order without retaining every fragment's output at once.
        batches = iter(self._evidence_batches(evidence, "probe"))
        probes: list[TopicMemoryProbe] = []
        while group := tuple(islice(batches, self._concurrency)):
            for batch_probes in await bounded_map(self._concurrency, probe_batch, group):
                for probe in batch_probes:
                    if probe in probes:
                        continue
                    probes = list(
                        cast(tuple[TopicMemoryProbe, ...], await self._compact_intermediates((*probes, probe)))
                    )
        result = tuple(probes)
        self._validate_probes(result, evidence)
        return result

    def _reduction_input(
        self, items: Sequence[TopicMemoryProbe | TopicMemoryProposal], *, temporary: bool
    ) -> TopicMemoryReductionInput:
        limit = self._stages.input_limit("reduce")
        if temporary:
            limit = min(limit, self._stages.input_limit("evolve"))
        return TopicMemoryReductionInput(
            probes=() if temporary else cast(tuple[TopicMemoryProbe, ...], tuple(items)),
            temporary=cast(tuple[TopicMemoryProposal, ...], tuple(items)) if temporary else (),
            max_result_tokens=max(1, limit // 8),
        )

    def _reduction_input_error(
        self, items: Sequence[TopicMemoryProbe | TopicMemoryProposal], *, temporary: bool
    ) -> TopicMemoryGenerationError:
        if self._stages.reducer is None:
            return attach_diagnostics(
                TopicMemoryGenerationError("reduction_input_budget_exceeded"),
                ProcessingDiagnostics(reason=ProcessingFailureReason.CONFIGURATION, failure_location="reduce"),
            )
        return self._input_budget_error(
            self._reduction_input(items[:1], temporary=temporary),
            "reduce",
            input_item_count=1,
            code="reduction_input_budget_exceeded",
        )

    async def _compact_intermediates(
        self,
        values: Sequence[TopicMemoryProbe | TopicMemoryProposal],
        *,
        temporary: bool = False,
        historical: TopicMemoryHistoricalSlot | None = None,
    ) -> tuple[TopicMemoryProbe | TopicMemoryProposal, ...]:
        """Bound live results by count AND tokens without dropping an input.

        Each reduction consumes a prefix and returns one summary. A singleton
        must shrink; every other reduction decreases cardinality. The fixed
        attempt bound prevents model output from causing a compression loop.
        """

        items = list(values)
        for _ in range(2 * len(items) + 1):
            if len(items) <= MAX_TOPIC_MEMORY_STAGE_ITEMS:
                # Keep live intermediates within the shared working ceiling. The
                # optional reducer's allowance only bounds requests we need to send.
                fits = (
                    self._estimate_stage_input(self._reduction_input(items, temporary=temporary), "reduce")
                    <= self._stages.input_tokens_limit
                )
                if temporary:
                    fits = fits and self._stages.fits(
                        TopicMemoryEvolveInput(
                            work_id="work-0001",
                            temporary=cast(tuple[TopicMemoryProposal, ...], tuple(items)),
                            historical=historical,
                        ),
                        "evolve",
                    )
                if fits:
                    return tuple(items)
            size = min(len(items), MAX_TOPIC_MEMORY_STAGE_ITEMS)
            while size and not self._stages.fits(self._reduction_input(items[:size], temporary=temporary), "reduce"):
                size -= 1
            if not size or self._stages.reducer is None:
                raise self._reduction_input_error(items, temporary=temporary)
            request = self._reduction_input(items[:size], temporary=temporary)
            with self._usage(ModelUsagePurpose.TOPIC_MEMORY_GENERATION):
                output = (await self._stages.reducer.generate(request)).output
            result = output.normalized_result(request)
            result_tokens = self._stages.estimator.estimate(result.model_dump_json())
            if result_tokens > request.max_result_tokens:
                raise attach_diagnostics(
                    TopicMemoryGenerationError("reduction_output_budget_exceeded"),
                    ProcessingDiagnostics(
                        stage=ProcessingStage.GENERATION,
                        reason=ProcessingFailureReason.USAGE_LIMIT,
                        input_item_count=len(items[:size]),
                        token_estimator_id=self._token_estimator_id(),
                        effective_budget=request.max_result_tokens,
                        failure_location="reduce",
                    ),
                )
            if size == 1 and result_tokens >= self._stages.estimator.estimate(items[0].model_dump_json()):
                raise TopicMemoryGenerationError("reduction_did_not_progress")
            items[:size] = [result]
        raise TopicMemoryGenerationError("reduction_did_not_progress")

    def _evidence_batches(
        self,
        evidence: tuple[TopicMemoryEvidence, ...],
        stage: str,
    ) -> Iterable[tuple[TopicMemoryEvidence, ...]]:
        batch: list[TopicMemoryEvidence] = []
        for item in evidence:
            candidate = (*batch, item)
            if self._evidence_batch_fits(candidate, stage):
                batch.append(item)
                continue
            if batch:
                yield tuple(batch)
                batch = []
            if self._evidence_batch_fits((item,), stage):
                batch.append(item)
            else:
                for fragment in self._evidence_fragments(item, stage):
                    yield (fragment,)
        if batch:
            yield tuple(batch)

    def _evidence_fragments(self, item: TopicMemoryEvidence, stage: str) -> Iterable[TopicMemoryEvidence]:
        """Keep every character and the original evidence identity across bounded requests."""

        metadata = dict(item.metadata)
        if item.is_reference:
            metadata["scope_reference"] = item.scope_reference
        offset = 0
        fragment_size = len(item.content)
        while offset < len(item.content):
            size = min(fragment_size, len(item.content) - offset)
            while size:
                fragment = item.model_copy(
                    update={
                        "content": item.content[offset : offset + size],
                        "metadata": {
                            **metadata,
                            "fragment_start": offset,
                            "fragment_end": offset + size,
                            "source_content_length": len(item.content),
                        },
                    }
                )
                if self._evidence_batch_fits((fragment,), stage):
                    yield fragment
                    offset += size
                    fragment_size = size
                    break
                size //= 2
            else:
                value = (
                    TopicMemoryProbeInput(evidence=(item,))
                    if stage == "probe"
                    else TopicMemoryTemporaryInput(work_id="work-batch", evidence=(item,))
                )
                raise self._input_budget_error(value, stage, input_item_count=1)

    def _evidence_batch_fits(
        self,
        evidence: tuple[TopicMemoryEvidence, ...],
        stage: str,
    ) -> bool:
        value: BaseModel = (
            TopicMemoryProbeInput(evidence=evidence)
            if stage == "probe"
            else TopicMemoryTemporaryInput(work_id="work-batch", evidence=evidence)
        )
        return self._stages.fits(value, stage)

    @staticmethod
    def _global_targets_bind(
        proposals: tuple[TopicMemoryProposal, ...],
        candidates: Mapping[str, PublishedTopicMemory],
    ) -> bool:
        targets = [proposal.candidate_id for proposal in proposals if proposal.candidate_id is not None]
        return len(targets) == len(set(targets)) and all(target in candidates for target in targets)

    async def _matching_history(
        self, scope_id: str, refs: tuple[ArtifactRef, ...], evidence: tuple[TopicMemoryEvidence, ...]
    ) -> dict[tuple[str, int], PublishedTopicMemory]:
        """Bind exact revisions in both retrieval passes to evidence from a matching origin."""
        async with self._database.transaction(consistent_snapshot=True) as connection:
            publications = await self._topics.get_exact_many(connection, scope_id, refs)
            origins, _ = await self._sources.comparison_lineage(connection, scope_id, refs, include_chronology=False)
        # Only the server projection sets scope_reference. Never trust a private Source's metadata.
        incoming = {
            item.evidence_id: item.scope_reference.get("origin_scope_id")
            if isinstance(item.scope_reference, dict)
            else None
            for item in evidence
        }
        matched = {}
        for ref, publication in zip(refs, publications, strict=True):
            previous = origins.get((ref.family, ref.artifact_id, ref.revision), {None})
            ids = tuple(key for key, origin in incoming.items() if origin in previous)
            if incoming and not ids:
                continue
            if len(ids) < len(incoming):
                publication = _OriginBoundTopic(
                    topic=publication.topic,
                    published_at=publication.published_at,
                    is_current=publication.is_current,
                    current_artifact=publication.current_artifact,
                    matching_ids=ids,
                )
            matched[_artifact_key(ref)] = publication
        return matched

    async def _history(
        self,
        scope_id: str,
        probes: tuple[TopicMemoryProbe, ...],
        evidence: tuple[TopicMemoryEvidence, ...] = (),
    ) -> tuple[
        tuple[TopicMemoryProbeCandidates, ...],
        dict[str, PublishedTopicMemory],
        tuple[TopicMemoryHistoricalPreview, ...],
    ]:
        ranked: dict[tuple[str, int], tuple[float, int, TopicMemorySearchHit]] = {}
        hits_by_probe: list[tuple[TopicMemorySearchHit, ...]] = []
        raw_queries = tuple(
            " ".join(value.strip() for value in (probe.query, *probe.keywords) if value.strip()) for probe in probes
        )
        semantic_queries = tuple(raw[:MAX_TOPIC_MEMORY_QUERY_LENGTH].strip() for raw in raw_queries if raw)
        vectors: dict[str, EmbeddingVector] = {}
        pending = self._vector_readiness is not None and self._vector_readiness.snapshot.topic_memory.pending
        if self._embedding_model is not None and semantic_queries and not pending:
            with self._usage(ModelUsagePurpose.TOPIC_MEMORY_RECALL, embedding=True):
                # Charge every probe conservatively, including duplicates and unused provider slots.
                await self._reserve(
                    requests=len(semantic_queries),
                    tokens=sum(max(1, self._stages.estimator.estimate(query)) for query in semantic_queries),
                )
                embedded = await embed_unique(self._embedding_model, semantic_queries, query=True)
            vectors = dict(zip(semantic_queries, embedded.vectors, strict=True))

        async def search(raw: str) -> tuple[TopicMemorySearchHit, ...]:
            return (
                await self._search(
                    scope_id,
                    bounded_topic_memory_query(raw),
                    query_vector=vectors.get(raw[:MAX_TOPIC_MEMORY_QUERY_LENGTH].strip()),
                )
                if raw
                else ()
            )

        for probe_index, result in enumerate(await bounded_map(self._search_concurrency, search, raw_queries)):
            selected = _distinct_hits(hit for hit in result if hit.score >= self._history_threshold)
            if len(selected) < self._history_min:
                selected = _distinct_hits(result)[: self._history_min]
            selected = selected[: self._history_max]
            hits_by_probe.append(selected)
            for hit in selected:
                key = _artifact_key(hit.artifact_ref)
                current = ranked.get(key)
                candidate = (hit.score, probe_index, hit)
                if current is None or (-candidate[0], candidate[1]) < (-current[0], current[1]):
                    ranked[key] = candidate
        ordered_keys = sorted(
            ranked,
            key=lambda key: (-ranked[key][0], ranked[key][1], key[0].encode(), -key[1]),
        )[: self._history_max]
        id_by_key = {key: f"candidate-{index:04d}" for index, key in enumerate(ordered_keys, start=1)}
        candidates: dict[str, PublishedTopicMemory] = {}
        if ordered_keys:
            publications = await self._matching_history(
                scope_id, tuple(ranked[key][2].artifact_ref for key in ordered_keys), evidence
            )
            candidates = {id_by_key[key]: value for key, value in publications.items()}
        projected = tuple(
            TopicMemoryProbeCandidates(
                probe_id=f"probe-{index:04d}",
                query=probe.query,
                keywords=probe.keywords,
                evidence_ids=probe.evidence_ids,
                candidate_ids=tuple(
                    cid
                    for hit in hits
                    if (cid := id_by_key.get(_artifact_key(hit.artifact_ref))) in candidates
                    and _matches(candidates[cid], probe.evidence_ids)
                ),
            )
            for index, (probe, hits) in enumerate(zip(probes, hits_by_probe, strict=True), start=1)
        )
        planner_history = tuple(
            TopicMemoryHistoricalPreview(
                candidate_id=id_by_key[key],
                title=ranked[key][2].title,
                summary=ranked[key][2].summary,
                snippet=ranked[key][2].snippet,
                update_requires_any_of=publication.matching_ids if isinstance(publication, _OriginBoundTopic) else (),
            )
            for key in ordered_keys
            if (publication := candidates.get(id_by_key[key])) is not None
        )
        return projected, candidates, planner_history

    async def _search(
        self,
        scope_id: str,
        query: str,
        *,
        query_vector: EmbeddingVector | None = None,
    ) -> tuple[TopicMemorySearchHit, ...]:
        pending = self._vector_readiness is not None and self._vector_readiness.snapshot.topic_memory.pending
        profile = None if pending or self._embedding_model is None else self._embedding_model.profile
        async with self._database.transaction(consistent_snapshot=True) as connection:
            result = await self._topics.search(
                connection,
                scope_id,
                query,
                limit=self._history_max,
                mode="hybrid" if query_vector is not None else "fts",
                query_vector=query_vector,
                embedding_profile=profile,
            )
        return result.hits

    async def _plan(  # noqa: C901
        self,
        probes: tuple[TopicMemoryProbeCandidates, ...],
        planner_history: tuple[TopicMemoryHistoricalPreview, ...],
        evidence: tuple[TopicMemoryEvidence, ...],
        candidates: Mapping[str, PublishedTopicMemory],
        *,
        internal_ids: set[str] | None = None,
    ) -> tuple[tuple[TopicMemoryProposal, ...], tuple[frozenset[str], ...], _FallbackCoverage | None]:
        coverage = None
        known_ids = set() if internal_ids is None else internal_ids
        known_ids.update(item.probe_id for item in probes)
        planner_input = _bounded_planner_input(probes, planner_history)
        if self._stages.fits(planner_input, "planner"):
            with self._usage(ModelUsagePurpose.TOPIC_MEMORY_GENERATION):
                try:
                    plan = (await self._stages.planner.generate(planner_input)).output
                except TopicMemoryAssignmentConflict as conflict:
                    plan, coverage = _recover_conflicting_plan(probes, conflict.update_targets)
                except TopicMemoryPlanCorrectionError as error:
                    raise TopicMemoryGenerationError("invalid_plan") from error
        else:
            plan = _deterministic_plan(probes)
        items = plan.normalized_items(planner_input)
        if any(item.candidate_id is not None and item.candidate_id not in candidates for item in items):
            raise TopicMemoryGenerationError("invalid_plan")
        probe_map = {probe.probe_id: probe for probe in planner_input.probes}
        work_evidence_ids = [
            tuple(dict.fromkeys(eid for pid in item.probe_ids for eid in probe_map[pid].evidence_ids)) for item in items
        ]
        usage = Counter(eid for ids in work_evidence_ids for eid in ids)
        query_usage = Counter(query for item in items for query in {probe_map[pid].query for pid in item.probe_ids})
        evidence_map = {item.evidence_id: item for item in evidence}

        async def evolve(
            indexed: tuple[int, TopicMemoryPlanItem],
        ) -> tuple[TopicMemoryProposal, frozenset[str]] | None:
            index, item = indexed
            ids = work_evidence_ids[index - 1]
            work_evidence = tuple(evidence_map[eid] for eid in ids)
            historical = (
                None
                if item.candidate_id is None
                else _historical_slot(item.candidate_id, candidates[item.candidate_id])
            )
            evolve_input = TopicMemoryEvolveInput(
                work_id=f"work-{index:04d}",
                evidence=work_evidence,
                historical=historical,
            )
            known_ids.add(evolve_input.work_id)
            if not self._stages.fits(evolve_input, "evolve"):
                evolve_input = await self._compact_evolve_input(
                    index,
                    evolve_input.work_id,
                    work_evidence,
                    historical,
                    known_ids=known_ids,
                )
            # Two items can cite the same message. Distinguish their assignments
            # without making an otherwise fitting request require compaction.
            if any(usage[eid] > 1 for eid in ids):
                assigned = tuple(probe_map[pid] for pid in item.probe_ids)
                queries = tuple(probe.query for probe in assigned)
                detailed = tuple(
                    f"{probe.query} ({', '.join(probe.keywords)})"
                    if probe.keywords and query_usage[probe.query] > 1
                    else probe.query
                    for probe in assigned
                )
                for focus in dict.fromkeys((detailed, queries)):
                    focused = evolve_input.model_copy(update={"focus": focus})
                    if self._stages.fits(focused, "evolve"):
                        evolve_input = focused
                        break
            with self._usage(ModelUsagePurpose.TOPIC_MEMORY_GENERATION):
                output = (await self._stages.evolver.generate(evolve_input)).output
            proposal = output.normalized_proposal(evolve_input)
            if proposal is None:
                return None
            # A source can support different work items. Only the item's probes identify its search hits.
            hits = frozenset(cid for pid in item.probe_ids for cid in probe_map[pid].candidate_ids)
            return proposal, hits

        results = await bounded_map(self._concurrency, evolve, enumerate(items, start=1))
        proposals = tuple(result[0] for result in results if result is not None)
        initial_hits = tuple(result[1] for result in results if result is not None)
        drafts = self._validate_proposals(proposals, evidence, candidates, internal_ids=known_ids)
        return drafts, initial_hits, coverage

    async def _compact_evolve_input(
        self,
        index: int,
        work_id: str,
        work_evidence: tuple[TopicMemoryEvidence, ...],
        historical: TopicMemoryHistoricalSlot | None,
        *,
        known_ids: set[str],
    ) -> TopicMemoryEvolveInput:
        temporary: list[TopicMemoryProposal] = []
        for batch_index, batch in enumerate(self._evidence_batches(work_evidence, "temporary"), start=1):
            temporary_input = TopicMemoryTemporaryInput(work_id=work_id, evidence=batch)
            with self._usage(ModelUsagePurpose.TOPIC_MEMORY_GENERATION):
                output = (await self._stages.temporary.generate(temporary_input)).output
            allowed_evidence = {source.evidence_id for source in batch}
            for draft in output.proposals:
                temp = bind_evidence(draft, allowed_evidence)
                if temp.proposal_id is not None:
                    known_ids.add(temp.proposal_id)
                if (
                    temp.candidate_id is not None
                    or not temp.evidence_ids
                    or not allowed_evidence.issuperset(temp.evidence_ids)
                ):
                    raise TopicMemoryGenerationError("invalid_temporary")
                temporary_id = f"temp-{index:04d}-{batch_index:04d}-{len(temporary):04d}"
                known_ids.add(temporary_id)
                temporary.append(temp.model_copy(update={"proposal_id": temporary_id}))
                temporary = list(
                    cast(
                        tuple[TopicMemoryProposal, ...],
                        await self._compact_intermediates(temporary, temporary=True),
                    )
                )
        temporary = list(
            cast(
                tuple[TopicMemoryProposal, ...],
                await self._compact_intermediates(temporary, temporary=True, historical=historical),
            )
        )
        evolve_input = TopicMemoryEvolveInput(
            work_id=work_id,
            temporary=tuple(temporary),
            historical=historical,
        )
        if not self._stages.fits(evolve_input, "evolve"):
            raise self._input_budget_error(
                evolve_input,
                "evolve",
                input_item_count=len(temporary) + (1 if historical is not None else 0),
            )
        return evolve_input

    async def _coordinate(  # noqa: C901
        self,
        scope_id: str,
        proposals: tuple[TopicMemoryProposal, ...],
        candidates: dict[str, PublishedTopicMemory],
        evidence: tuple[TopicMemoryEvidence, ...],
        *,
        initial_hits: tuple[frozenset[str], ...] = (),
        coverage: _FallbackCoverage | None = None,
        internal_ids: Iterable[str] = (),
    ) -> tuple[tuple[TopicMemoryProposal, ...], dict[str, PublishedTopicMemory]]:
        known_ids = set(internal_ids)
        known_ids.update(item.proposal_id for item in proposals if item.proposal_id is not None)
        proposals = tuple(
            proposal.model_copy(update={"proposal_id": f"proposal-{index:04d}"})
            for index, proposal in enumerate(proposals, start=1)
        )
        known_ids.update(item.proposal_id for item in proposals if item.proposal_id is not None)
        if all(item.candidate_id is not None for item in proposals):
            return self._validate_proposals(proposals, evidence, candidates, internal_ids=known_ids), candidates
        related_scores: dict[str, float] = {}
        discovered: dict[tuple[str, int], tuple[float, ArtifactRef]] = {}
        signatures = tuple(topic_memory_lexical_signature(proposal.content) for proposal in proposals)
        create_vectors = iter(
            await self._signature_vectors(
                tuple(proposal.content for proposal in proposals if proposal.candidate_id is None)
            )
        )
        vectors = tuple(next(create_vectors) if item.candidate_id is None else None for item in proposals)

        async def search(index: int) -> tuple[TopicMemorySearchHit, ...]:
            proposal = proposals[index]
            if proposal.candidate_id is not None:
                return ()
            return await self._related_candidates(scope_id, proposal.content, signatures[index], vectors[index])

        searches = await bounded_map(self._search_concurrency, search, range(len(proposals)))
        for hits in searches:
            for hit in hits:
                key = _artifact_key(hit.artifact_ref)
                current = discovered.get(key)
                if current is None or hit.score > current[0]:
                    discovered[key] = (hit.score, hit.artifact_ref)
        known = {_artifact_key(publication.topic.as_ref()): key for key, publication in candidates.items()}
        # Every newly discovered related Topic stays reachable: unrelated unbound initial
        # candidates must not consume the capacity a distinct second-pass match needs.
        # The per-component ranking below keeps each reconcile stage input within its limit.
        added = sorted(
            (key for key in discovered if key not in known),
            key=lambda key: (-discovered[key][0], key[0].encode(), -key[1]),
        )
        reserved = set(candidates)
        next_index = 1
        for key in added:
            candidate_id = f"candidate-{next_index:04d}"
            while candidate_id in reserved:
                next_index += 1
                candidate_id = f"candidate-{next_index:04d}"
            reserved.add(candidate_id)
            next_index += 1
            known[key] = candidate_id
        if added:
            publications = await self._matching_history(scope_id, tuple(discovered[key][1] for key in added), evidence)
            for key, publication in publications.items():
                candidates[known[key]] = publication
        known_ids.update(candidates)
        secondary_candidates: list[frozenset[str]] = []
        for hits, proposal in zip(searches, proposals, strict=True):
            scored = {
                cid: hit.score
                for hit in hits
                if (cid := known[_artifact_key(hit.artifact_ref)]) in candidates
                and _matches(candidates[cid], proposal.evidence_ids)
            }
            for candidate_id, score in scored.items():
                related_scores[candidate_id] = max(related_scores.get(candidate_id, 0.0), score)
            if proposal.candidate_id is not None:
                scored[proposal.candidate_id] = float("inf")
            secondary_candidates.append(frozenset(scored))
        components = topic_memory_related_components(
            proposals,
            secondary_candidates=tuple(secondary_candidates),
            vectors=vectors,
            signatures=signatures,
        )
        # Only group for comparison. Initial hits must never add eligible historical targets.
        if initial_hits:
            hits_by_component = [
                frozenset(cid for index in component for cid in initial_hits[index]) for component in components
            ]
            pending = deque(_overlapping_groups(hits_by_component))
        else:
            pending = deque((index,) for index in range(len(components)))
        work: list[tuple[TopicMemoryProposal, ...] | TopicMemoryReconcileInput] = []
        while pending:
            group = pending.popleft()
            component = sorted(index for part in group for index in components[part])
            members = tuple(proposals[index] for index in component)
            creates = tuple(member for member in members if member.candidate_id is None)
            bound_candidates = {member.candidate_id for member in members if member.candidate_id is not None}
            related_candidates = {cid for index in component for cid in secondary_candidates[index]} - bound_candidates
            ranked_candidates = sorted(
                related_candidates,
                key=lambda candidate_id: (-related_scores.get(candidate_id, 0.0), candidate_id),
            )[: MAX_TOPIC_MEMORY_STAGE_ITEMS - len(bound_candidates)]
            history_ids = sorted(bound_candidates | set(ranked_candidates))
            if not creates or (len(component) == 1 and not history_ids):
                work.append(members)
                continue
            reconcile_input = TopicMemoryReconcileInput(
                component_id=f"component-{group[0] + 1:04d}",
                proposals=members,
                independent_targets=frozenset()
                if coverage is None
                else frozenset(coverage.updates).intersection(history_ids),
                historical=tuple(
                    _historical_slot(candidate_id, candidates[candidate_id]) for candidate_id in history_ids
                ),
            )
            # Comparing extra drafts must not displace second-pass matches or exceed the token budget.
            fits = self._stages.fits(reconcile_input, "reconcile")
            if len(group) > 1 and (len(ranked_candidates) < len(related_candidates) or not fits):
                pending.extendleft((part,) for part in reversed(group))
                continue
            if not fits:
                raise self._input_budget_error(reconcile_input, "reconcile", input_item_count=len(members))
            known_ids.add(reconcile_input.component_id)
            work.append(reconcile_input)

        async def reconcile(
            item: tuple[TopicMemoryProposal, ...] | TopicMemoryReconcileInput,
        ) -> tuple[tuple[TopicMemoryProposal, ...], tuple[str, ...] | None]:
            if not isinstance(item, TopicMemoryReconcileInput):
                return item, None
            with self._usage(ModelUsagePurpose.TOPIC_MEMORY_GENERATION):
                try:
                    output = (await self._stages.reconciler.generate(item)).output
                except TopicMemoryPlanCorrectionError as error:
                    raise TopicMemoryGenerationError("invalid_plan") from error
                except TopicMemoryReconcileBindingError as error:
                    raise TopicMemoryGenerationError("identity_merge") from error
                except TopicMemoryReconcileOverflowError as error:
                    # Keep the Window's original failure code when structured retries run out.
                    raise TopicMemoryGenerationError("invalid_reconciliation") from error
            known_ids.update(proposal.proposal_id for proposal in output.proposals if proposal.proposal_id is not None)
            return output.normalized_proposals(item), output.keep_candidate_ids

        coordinated: list[TopicMemoryProposal] = []
        for results, kept in await bounded_map(self._concurrency, reconcile, work):
            if kept is not None and coverage is not None:
                coverage.record_kept_updates(results, kept)
            for item in results:
                if kept is not None and item.proposal_id is None:
                    # Allocate outside the original range, including IDs of other components.
                    proposal_id = f"proposal-{len(proposals) + len(coordinated) + 1:04d}"
                    item = item.model_copy(update={"proposal_id": proposal_id})
                coordinated.append(item)
        validated = self._validate_proposals(
            tuple(coordinated),
            evidence,
            candidates,
            internal_ids=known_ids,
        )
        return validated, candidates

    async def _related_candidates(
        self,
        scope_id: str,
        content: TopicMemoryContent,
        signature: str,
        vector: EmbeddingVector | None,
    ) -> tuple[TopicMemorySearchHit, ...]:
        if not signature and vector is None:
            return ()
        profile = None if self._embedding_model is None else self._embedding_model.profile
        query = signature or f"{content.title}\n{content.summary}"[:MAX_TOPIC_MEMORY_QUERY_LENGTH].strip()
        mode: TopicMemorySearchMode = "fts" if vector is None else "hybrid" if signature else "vector"
        pending = self._vector_readiness is not None and self._vector_readiness.snapshot.topic_memory.pending
        if pending:
            mode = "fts"
        async with self._database.transaction(consistent_snapshot=True) as connection:
            result = await self._topics.search(
                connection,
                scope_id,
                query,
                limit=self._history_max,
                mode=mode,
                query_vector=None if pending else vector,
                embedding_profile=None if pending else profile,
            )
        return result.hits

    async def _signature_vectors(self, contents: tuple[TopicMemoryContent, ...]) -> tuple[EmbeddingVector | None, ...]:
        model = self._embedding_model
        if model is None:
            return (None,) * len(contents)
        groups = tuple(_topic_embedding_texts(content) for content in contents)
        embeddings = await self._embed_documents(model, groups, ModelUsagePurpose.TOPIC_MEMORY_RECALL)
        return tuple(
            topic_memory_vector_centroid(
                vectors[0],
                tuple((len(text), vector) for text, vector in zip(texts[1:], vectors[1:], strict=True)),
                topic_length=len(texts[0]),
            )
            for texts, vectors in zip(groups, embeddings, strict=True)
        )

    async def _prepare_operations(
        self,
        scope_id: str,
        proposals: tuple[TopicMemoryProposal, ...],
        candidates: Mapping[str, PublishedTopicMemory],
        evidence: Mapping[str, StoredSource],
    ) -> tuple[PreparedTopicMemoryOperation, ...]:
        # Only resolve timing for actual shared updates, never for every retrieval hit.
        updates = {
            item.candidate_id: _topic_comparison_refs(candidates[item.candidate_id].topic)
            for item in proposals
            if item.candidate_id is not None and all(evidence[i].origin_ref is not None for i in item.evidence_ids)
        }
        history = {}
        if updates:
            refs = tuple(ref for lineage in updates.values() for ref in lineage)
            async with self._database.transaction(consistent_snapshot=True) as connection:
                _, history = await self._sources.comparison_lineage(connection, scope_id, refs, include_chronology=True)
        drafts: list[tuple[str, str, TopicMemory | None, TopicMemoryDraft]] = []
        used_targets: set[str] = set()
        for proposal in proposals:
            proposal_id = proposal.proposal_id
            if proposal_id is None:
                raise TopicMemoryGenerationError("invalid_proposal")
            cited = tuple(evidence[i] for i in proposal.evidence_ids)
            content = TopicMemoryContent.model_validate(proposal.content.model_dump())
            current = None
            artifact_id = ""
            artifact_lineage: tuple[ArtifactRef, ...] = ()
            if proposal.candidate_id is not None:
                if proposal.candidate_id in used_targets:
                    raise TopicMemoryGenerationError("duplicate_target")
                used_targets.add(proposal.candidate_id)
                published = candidates[proposal.candidate_id]
                current = published.topic
                artifact_id = current.artifact_id
                ref = current.as_ref()
                artifact_lineage = (ref,)
                anchor = _newer_topic_revision(cited, updates.get(proposal.candidate_id, (ref,)), history)
                if anchor is not None:
                    extended = _topic_supplement(current.content, content)
                    if extended is None:
                        continue
                    content = extended
                    if anchor != ref:
                        artifact_lineage = (ref, anchor)
            else:
                artifact_id = self._id_factory()
            source_refs = tuple(item.ref for item in cited)
            draft = TopicMemoryDraft(
                content=content,
                sources=source_refs,
                artifacts=artifact_lineage + self._used_prompt_refs(),
            )
            drafts.append((proposal_id, artifact_id, current, draft))
        projections = await self._projections(tuple(draft.content for _, _, _, draft in drafts))
        return tuple(
            PreparedTopicMemoryOperation(
                proposal_id=proposal_id,
                artifact_id=artifact_id,
                current=current,
                draft=draft,
                projection=projection,
            )
            for (proposal_id, artifact_id, current, draft), projection in zip(drafts, projections, strict=True)
        )

    async def _projections(self, contents: tuple[TopicMemoryContent, ...]) -> tuple[TopicMemoryProjection, ...]:
        model = self._embedding_model
        if model is None:
            return tuple(prepare_topic_memory_projection(content) for content in contents)
        groups = tuple(_topic_embedding_texts(content) for content in contents)
        embeddings = await self._embed_documents(model, groups, ModelUsagePurpose.TOPIC_MEMORY_INDEXING)
        return tuple(
            prepare_topic_memory_projection(
                content,
                topic_embedding=vectors[0],
                chunk_embeddings=vectors[1:],
                embedding_profile=model.profile,
            )
            for content, vectors in zip(contents, embeddings, strict=True)
        )

    def _validate_probes(
        self,
        probes: tuple[TopicMemoryProbe, ...],
        evidence: tuple[TopicMemoryEvidence, ...],
    ) -> None:
        allowed = {item.evidence_id for item in evidence}
        if any(not probe.evidence_ids or not set(probe.evidence_ids) <= allowed for probe in probes):
            raise TopicMemoryGenerationError("invalid_evidence")

    def _validate_proposals(
        self,
        proposals: tuple[TopicMemoryProposal, ...],
        evidence: tuple[TopicMemoryEvidence, ...],
        candidates: Mapping[str, PublishedTopicMemory],
        *,
        internal_ids: Iterable[str] = (),
    ) -> tuple[TopicMemoryProposal, ...]:
        if len(proposals) > MAX_TOPIC_MEMORY_STAGE_ITEMS:
            raise TopicMemoryGenerationError("proposal_limit")
        if not proposals:
            return ()
        allowed = {item.evidence_id for item in evidence}
        selected = {item.candidate_id for item in proposals}
        admission = TopicMemoryContentAdmission(
            {item.evidence_id: item.content for item in evidence},
            {key: value.topic.content for key, value in candidates.items() if key in selected},
            internal_ids=(
                *internal_ids,
                *candidates,
                *(item.proposal_id for item in proposals if item.proposal_id is not None),
            ),
        )
        targets: set[str] = set()
        for proposal in proposals:
            if not proposal.evidence_ids or not set(proposal.evidence_ids) <= allowed:
                raise TopicMemoryGenerationError("invalid_evidence")
            if proposal.candidate_id is not None:
                if (
                    proposal.candidate_id not in candidates
                    or proposal.candidate_id in targets
                    or not _matches(candidates[proposal.candidate_id], proposal.evidence_ids)
                ):
                    raise TopicMemoryGenerationError("invalid_target")
                targets.add(proposal.candidate_id)
            rejection = admission.rejection(proposal.content, proposal.evidence_ids, proposal.candidate_id)
            if rejection is not None:
                raise TopicMemoryGenerationError(rejection)
        return proposals

    def _usage(self, purpose: ModelUsagePurpose, *, embedding: bool = False):
        reporter = self._usage_reporter
        if reporter is None:
            return nullcontext()

        return bind_usage_reporter(
            reporter,
            generation_purpose=None if embedding else purpose,
            embedding_purpose=purpose if embedding else None,
        )


async def _project_window(
    stored: tuple[StoredSource, ...],
    sources: SourceRepository,
) -> tuple[TopicMemoryEvidence, ...]:
    result: list[TopicMemoryEvidence] = []
    characters = 0
    for index, item in enumerate(stored, start=1):
        if is_generation_eligible(item.value):
            projected = await _project_evidence(index, item, sources)
            characters += len(projected.content)
            if characters > MAX_TOPIC_MEMORY_SOURCE_CHARACTERS:
                raise TopicMemoryGenerationError("source_complexity_limit")
            result.append(projected)
    return tuple(result)


async def _project_evidence(
    index: int,
    stored: StoredSource,
    sources: SourceRepository,
) -> TopicMemoryEvidence:
    materialized = (
        stored.value if isinstance(stored.value, SourceObservation) else await sources.read_value(stored.value)
    )
    content = await asyncio.to_thread(
        _canonical_source_content,
        stored.ref.source_type,
        materialized,
    )
    return TopicMemoryEvidence(
        evidence_id=_evidence_id(index),
        source_type=stored.ref.source_type,
        content=content,
        scope_reference=(
            materialized.metadata["scope_reference"]
            if stored.origin_ref is not None and isinstance(materialized, ContentCapture)
            else None
        ),
    )


def _canonical_source_content(source_type: str, materialized: object) -> str:
    if isinstance(materialized, str):
        if len(materialized) > MAX_TOPIC_MEMORY_SOURCE_CHARACTERS:
            raise TopicMemoryGenerationError("source_complexity_limit")
        if not materialized.strip():
            raise TopicMemoryGenerationError("unsupported_evidence")
        return materialized
    payload = _source_evidence_payload(source_type, materialized)
    _require_bounded_source_payload(payload)
    content = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    if len(content) > MAX_TOPIC_MEMORY_SOURCE_CHARACTERS:
        raise TopicMemoryGenerationError("source_complexity_limit")
    if not content.strip():
        raise TopicMemoryGenerationError("unsupported_evidence")
    return content


def _source_evidence_payload(source_type: str, materialized: object) -> dict[str, object]:
    payload: dict[str, object]
    if source_type == CONTENT_SOURCE_NAME and isinstance(materialized, ContentCapture):
        payload = {
            "content": materialized.content,
            "metadata": materialized.metadata,
        }
    elif source_type == EXTERNAL_SKILL_SNAPSHOT_SOURCE_NAME and isinstance(
        materialized,
        ExternalSkillSnapshotCapture,
    ):
        payload = {
            "manifest": materialized.snapshot.manifest,
            "mode": materialized.mode.value,
        }
    elif source_type == SKILL_USAGE_SOURCE_NAME and isinstance(materialized, SkillUsageCapture):
        # Stable identities, package digests and host/target locators remain
        # server-owned lineage, not model input. Preserve unknown observations.
        payload = {
            "selected": materialized.selected,
            "invoked": materialized.invoked.value,
            "validation": materialized.validation.value,
            "outcome": materialized.outcome.value,
        }
    elif source_type == SKILL_PACKAGE_UPLOAD_SOURCE_NAME and isinstance(materialized, SkillPackageUploadCapture):
        payload = {"name": materialized.name, "description": materialized.description}
    elif isinstance(materialized, SourceObservation):
        payload = _observation_evidence_payload(materialized)
    else:
        raise TopicMemoryGenerationError("unsupported_evidence")
    return payload


def _observation_evidence_payload(source: SourceObservation) -> dict[str, object]:
    for projection in source.projections:
        if projection.key == TEXT_EVIDENCE_PROJECTION_KEY:
            evidence = TextEvidence.model_validate(projection.value)
            return {"content": evidence.content, "metadata": evidence.metadata}
    # Legacy adapters can submit captured payloads without a named projection.
    # Keep the envelope identity in lineage, as for native Source evidence.
    return {
        key: value
        for key, value in source.payload.items()
        if key not in {"name", "definition_version", "materialization"}
    }


def _require_bounded_source_payload(payload: object) -> None:
    # Traverse lazily: do not copy a huge container or serialize deep metadata
    # before enforcing node/depth/text limits. Cycles hit the depth bound.
    pending = [(iter((payload,)), 0)]
    nodes = characters = 0
    while pending:
        values, depth = pending[-1]
        try:
            value = next(values)
        except StopIteration:
            pending.pop()
            continue
        nodes += 1
        if nodes > MAX_TOPIC_MEMORY_SOURCE_NODES or depth > MAX_TOPIC_MEMORY_SOURCE_DEPTH:
            raise TopicMemoryGenerationError("source_complexity_limit")
        if isinstance(value, str):
            characters += len(value)
        elif isinstance(value, dict):
            pending.append((iter(value), depth + 1))
            pending.append((iter(value.values()), depth + 1))
        elif isinstance(value, (list, tuple)):
            pending.append((iter(value), depth + 1))
        if characters > MAX_TOPIC_MEMORY_SOURCE_CHARACTERS:
            raise TopicMemoryGenerationError("source_complexity_limit")


def _topic_embedding_texts(content: TopicMemoryContent) -> tuple[str, ...]:
    return (f"{content.title}\n{content.summary}", *(chunk.text for chunk in chunk_topic_memory_detail(content.detail)))


def _evidence_id(index: int) -> str:
    return f"evidence-{index:04d}"


def _opaque_ordinal(value: str) -> int:
    try:
        return int(value.rsplit("-", maxsplit=1)[1])
    except (IndexError, ValueError):
        raise TopicMemoryGenerationError("invalid_evidence") from None


def _historical_slot(candidate_id: str, published: PublishedTopicMemory) -> TopicMemoryHistoricalSlot:
    return TopicMemoryHistoricalSlot(
        candidate_id=candidate_id,
        update_requires_any_of=published.matching_ids if isinstance(published, _OriginBoundTopic) else (),
        **published.topic.content.model_dump(),
    )


def _bounded_planner_input(
    probes: tuple[TopicMemoryProbeCandidates, ...],
    historical: tuple[TopicMemoryHistoricalPreview, ...],
) -> TopicMemoryPlannerInput:
    bounded_probes = tuple(
        probe.model_copy(
            update={
                "query": probe.query.strip()[:_PLANNER_TEXT_PREVIEW_LENGTH] or "_",
                "keywords": _bounded_planner_keywords(probe.keywords),
            }
        )
        for probe in probes
    )
    bounded_history = tuple(
        item.model_copy(
            update={
                "title": item.title[:_PLANNER_TEXT_PREVIEW_LENGTH],
                "summary": item.summary[:_PLANNER_TEXT_PREVIEW_LENGTH],
                "snippet": (None if item.snippet is None else item.snippet[:_PLANNER_TEXT_PREVIEW_LENGTH]),
            }
        )
        for item in historical
    )
    return TopicMemoryPlannerInput(probes=bounded_probes, historical=bounded_history)


def _bounded_planner_keywords(values: tuple[str, ...]) -> tuple[str, ...]:
    selected: list[str] = []
    remaining = _PLANNER_TEXT_PREVIEW_LENGTH
    for value in values:
        keyword = value.strip()
        if not keyword or remaining < 1:
            continue
        selected.append(keyword[:remaining])
        remaining -= min(len(keyword), remaining)
    return tuple(selected)


def _overlapping_groups(hits: Sequence[frozenset[str]]) -> list[tuple[int, ...]]:
    """Group transitive overlaps in input order, keeping empty searches independent."""
    pending = set(range(len(hits)))
    groups: list[tuple[int, ...]] = []
    while pending:
        first = min(pending)
        component = {first}
        candidates = set(hits[first])
        while connected := {index for index in pending - component if candidates.intersection(hits[index])}:
            component.update(connected)
            for index in connected:
                candidates.update(hits[index])
        pending.difference_update(component)
        groups.append(tuple(sorted(component)))
    return groups


@dataclass(frozen=True, slots=True)
class _FallbackCoverage:
    evidence: frozenset[str]
    updates: dict[str, set[str]] = field(default_factory=dict)
    kept: set[str] = field(default_factory=set)

    def record_kept_updates(self, results: tuple[TopicMemoryProposal, ...], kept: tuple[str, ...]) -> None:
        # A create can replace only one explicitly rejected match with the same evidence.
        rejected = self.updates.keys() & set(kept)
        if not rejected or not any(item.candidate_id in self.updates for item in results if item.candidate_id):
            return
        creates = Counter(frozenset(item.evidence_ids) for item in replacement_creates(results))
        required = Counter(frozenset(self.updates[target]) for target in rejected)
        if required <= creates:
            self.kept.update(rejected)

    def validate(self, proposals: tuple[TopicMemoryProposal, ...]) -> None:
        if not self.evidence.issubset(eid for proposal in proposals for eid in proposal.evidence_ids):
            raise TopicMemoryGenerationError("invalid_plan")
        # Several corrections can cite one Source. Evidence alone cannot distinguish the updates.
        actual = {item.candidate_id: item.evidence_ids for item in proposals}
        if any(not self.updates[key].issubset(actual.get(key, ())) for key in self.updates.keys() - self.kept):
            raise TopicMemoryGenerationError("invalid_plan")


def _recover_conflicting_plan(
    probes: tuple[TopicMemoryProbeCandidates, ...], update_targets: Mapping[str, frozenset[str]]
) -> tuple[TopicMemoryPlannerOutput, _FallbackCoverage]:
    evidence = frozenset(eid for probe in probes for eid in probe.evidence_ids)
    targets = {target for choices in update_targets.values() for target in choices}
    if len(update_targets) < 2 or len(targets) < 2:
        return _deterministic_plan(probes), _FallbackCoverage(evidence)

    # Keep a competing probe separate so a shared hit cannot absorb an independent correction.
    groups: dict[str, list[str]] = {}
    updates: dict[str, set[str]] = {}
    competing: list[TopicMemoryProbeCandidates] = []
    remaining: list[TopicMemoryProbeCandidates] = []
    for probe in probes:
        choices = update_targets.get(probe.probe_id)
        if not choices:
            remaining.append(probe)
        elif len(choices) > 1:
            competing.append(probe)
        else:
            (target,) = choices
            groups.setdefault(target, []).append(probe.probe_id)
            updates.setdefault(target, set()).update(probe.evidence_ids)

    # A rejected plan cannot bind a draft. Require coverage only when the supporting
    # evidence is unambiguous, and never ask a single draft to cover multiple updates.
    if len(targets) > len(groups) + len(competing):
        raise TopicMemoryGenerationError("invalid_plan")
    for target in targets - updates.keys():
        supports = {frozenset(p.evidence_ids) for p in competing if target in update_targets[p.probe_id]}
        if len(supports) != 1:
            raise TopicMemoryGenerationError("invalid_plan")
        updates[target] = set(supports.pop())

    items = tuple(TopicMemoryPlanItem(probe_ids=tuple(ids)) for ids in groups.values())
    items += tuple(TopicMemoryPlanItem(probe_ids=(probe.probe_id,)) for probe in competing)
    if remaining:
        items += _deterministic_plan(tuple(remaining)).items
    return TopicMemoryPlannerOutput(items=items), _FallbackCoverage(evidence, updates)


def _deterministic_plan(probes: tuple[TopicMemoryProbeCandidates, ...]) -> TopicMemoryPlannerOutput:
    # A search hit alone cannot bind an update. Leave each group unbound for secondary retrieval.
    groups = _overlapping_groups([frozenset(probe.candidate_ids) for probe in probes])
    return TopicMemoryPlannerOutput(
        items=tuple(TopicMemoryPlanItem(probe_ids=tuple(probes[index].probe_id for index in group)) for group in groups)
    )


def _distinct_hits(values: Iterable[TopicMemorySearchHit]) -> tuple[TopicMemorySearchHit, ...]:
    observed: set[tuple[str, int]] = set()
    result: list[TopicMemorySearchHit] = []
    for hit in values:
        key = _artifact_key(hit.artifact_ref)
        if key not in observed:
            observed.add(key)
            result.append(hit)
    return tuple(result)


def _artifact_key(ref: ArtifactRef) -> tuple[str, int]:
    return ref.artifact_id, ref.revision


def _operation_order(operation: PreparedTopicMemoryOperation) -> tuple[bytes, bytes]:
    return operation.artifact_id.encode(), operation.proposal_id.encode()


def validate_topic_memory_provider_settings(inference: InferenceConfig) -> None:
    """Keep worker requests stateless and limited to known bounded SDK paths."""
    from powercontext.builtin.runtime.composition import BuiltinConfigurationError

    generation = {
        "max_tokens",
        "temperature",
        "top_p",
        "top_k",
        "seed",
        "presence_penalty",
        "frequency_penalty",
        "timeout",
        "openai_reasoning_effort",
        "openai_text_verbosity",
        "service_tier",
        "openai_service_tier",
        "anthropic_service_tier",
        "anthropic_effort",
    }
    providers = {
        "openai",
        "openai-chat",
        "openai-responses",
        "anthropic",
        "azure",
        "azure-responses",
        "deepseek",
        "openrouter",
    }
    embedding_providers = providers | {"minimax"}
    generation_settings = dict(inference.generation_model_settings)
    if "extra_body" in generation_settings:
        body = generation_settings.pop("extra_body")
        template = body.get("chat_template_kwargs") if isinstance(body, dict) else None
        # Only this Chat Completions flag is allowed; extra_body can otherwise
        # override SDK output limits, messages, or tools after budget validation.
        if not (
            inference.generation_model is not None
            and inference.generation_model.startswith("openai-chat:")
            and isinstance(body, dict)
            and set(body) == {"chat_template_kwargs"}
            and isinstance(template, dict)
            and set(template) == {"enable_thinking"}
            and template["enable_thinking"] is False
        ):
            raise BuiltinConfigurationError("topic-memory-provider-budget")
    for name, settings, allowed, provider_names in (
        (inference.generation_model, generation_settings, generation, providers),
        (
            inference.embedding_model,
            inference.embedding_model_settings,
            {"dimensions", "truncate"},
            embedding_providers,
        ),
    ):
        # The built-in test model has no external I/O; retain hermetic workers.
        if name is not None and name != "test" and name.split(":", 1)[0] not in provider_names:
            raise BuiltinConfigurationError("topic-memory-provider-budget")
        if set(settings) - allowed or any(
            value is not None
            and (not isinstance(value, (str, int, float, bool)) or (isinstance(value, str) and len(value) > 128))
            for value in settings.values()
        ):
            raise BuiltinConfigurationError("topic-memory-provider-budget")


def run_topic_memory_worker(
    spec: TopicMemoryWorkerSpec,
    assignment: ArtifactProcessingWorkAssignment,
    /,
) -> ArtifactProcessingWorkerCompletion:
    """Module-level spawn entrypoint that owns one narrow child lifecycle."""

    return asyncio.run(_run_topic_memory_worker(spec, assignment))


async def _run_topic_memory_worker(
    spec: TopicMemoryWorkerSpec,
    assignment: ArtifactProcessingWorkAssignment,
) -> ArtifactProcessingWorkerCompletion:
    from powercontext.builtin.dream.bindings import operations_for_binding

    operations = operations_for_binding(assignment.binding_name) if spec.config.runtime.dream_enabled else ()
    if not operations:
        async with _open_topic_memory_processor(spec, assignment.scope_id) as processor:
            return await processor.process(assignment)

    async with _open_topic_memory_contexts(spec.config) as (contexts, embedding):
        if await _process_topic_dream_if_pending(spec, assignment, operations, contexts):
            return ArtifactProcessingWorkerCompletion()
        budget = _topic_memory_worker_budget(spec.config.inference)
        async with _topic_memory_processor(spec, assignment.scope_id, contexts, embedding, budget) as processor:
            return await processor.process(assignment)


async def _process_topic_dream_if_pending(
    spec: TopicMemoryWorkerSpec,
    assignment: ArtifactProcessingWorkAssignment,
    operations: tuple[str, ...],
    contexts: RelationalContexts,
) -> bool:
    """Dispatch explicit Dream work without consuming the Topic Source cursor."""

    from powercontext.builtin.persistence.dream import DreamRepository

    async with contexts.database.transaction() as connection:
        record = await DreamRepository().next_pending(
            connection,
            assignment.scope_id,
            operations,
            through_generation=assignment.claimed_request_generation,
            binding=assignment.binding_name,
        )
    if record is None:
        return False

    from powercontext.builtin.runtime.composition import _dream_generator
    from powercontext.builtin.runtime.dream_processing import process_dream_invocation

    observation = worker_observability.get()
    instrumentation = None if observation is None else observation.instrumentation
    async with AsyncExitStack() as resources:
        generator = await _dream_generator(spec.config.inference, record.run.budget, resources, instrumentation)
        security = None
        if spec.worker_security is not None:
            from powercontext.builtin.authz.worker import open_worker_security

            security = await resources.enter_async_context(
                open_worker_security(spec.worker_security, contexts.database)
            )
        with bind_usage_reporter(
            contexts.model_usage_reporter(assignment.scope_id),
            generation_purpose=ModelUsagePurpose.TOPIC_MEMORY_GENERATION,
        ):
            try:
                return await process_dream_invocation(
                    contexts,
                    assignment,
                    config=spec.config,
                    generator=generator,
                    security=security,
                )
            finally:
                await contexts.flush_model_usage()


def _topic_memory_worker_budget(inference: InferenceConfig) -> TopicMemoryStageBudget:
    from powercontext.builtin.artifacts.topic_memory.generation import (
        topic_memory_stage_budget,
        validate_topic_memory_stage_capacity,
    )
    from powercontext.builtin.runtime.composition import BuiltinConfigurationError

    if inference.generation_model is None:
        raise BuiltinConfigurationError("topic-memory-generation")
    validate_topic_memory_provider_settings(inference)
    budget = topic_memory_stage_budget(
        context_window_tokens=inference.generation_model_context_window_tokens,
        max_requests=inference.generation_max_requests,
        model_settings=inference.generation_model_settings,
    )
    validate_topic_memory_stage_capacity(budget, character_token_estimator())
    return budget


_TOPIC_STAGES = ("probe", "global", "planner", "evolve", "temporary", "reduce", "reconcile")


@asynccontextmanager
async def _open_topic_memory_contexts(
    config: BuiltinConfig,
) -> AsyncIterator[tuple[RelationalContexts, EmbeddingModel | None]]:
    from powercontext.builtin.artifacts.prompt import PromptRegistry
    from powercontext.builtin.artifacts.prompt.builtin import builtin_prompt_definitions
    from powercontext.builtin.inference.usage import UsageReportingEmbeddingModel
    from powercontext.builtin.runtime.composition import _embedding_models, open_builtin_contexts

    observation = worker_observability.get()
    instrumentation = None if observation is None else observation.instrumentation
    tracing = None if observation is None else observation.tracing
    async with AsyncExitStack() as resources:
        raw_embedding, _ = await _embedding_models(
            config.inference, resources, instrumentation, disable_provider_retries=True
        )
        embedding = None if raw_embedding is None else UsageReportingEmbeddingModel(raw_embedding)
        async with open_builtin_contexts(
            config,
            embedding_model=embedding,
            tracing=tracing,
            _topic_memory_worker=True,
            prompt_registry=PromptRegistry(
                builtin_prompt_definitions(config.runtime.memory_extraction_profile),
                supported=frozenset(f"topic_memory.{stage}" for stage in _TOPIC_STAGES),
                system_prompts=config.system_prompts,
            ),
        ) as contexts:
            yield contexts, embedding


@asynccontextmanager
async def _open_topic_memory_processor(spec: TopicMemoryWorkerSpec, scope_id: str):
    """Open the Source-only child lifecycle after budget validation."""

    budget = _topic_memory_worker_budget(spec.config.inference)
    async with (
        _open_topic_memory_contexts(spec.config) as (contexts, embedding),
        _topic_memory_processor(spec, scope_id, contexts, embedding, budget) as processor,
    ):
        yield processor


@asynccontextmanager
async def _topic_memory_processor(
    spec: TopicMemoryWorkerSpec,
    scope_id: str,
    contexts: RelationalContexts,
    embedding: EmbeddingModel | None,
    budget: TopicMemoryStageBudget,
):
    """Bind Source processing to the contexts shared with Dream admission."""

    from pydantic_ai.settings import ModelSettings

    from powercontext.builtin.artifacts.topic_memory.generation import (
        TOPIC_MEMORY_EVOLVE_INSTRUCTIONS,
        TOPIC_MEMORY_GLOBAL_INSTRUCTIONS,
        TOPIC_MEMORY_PLANNER_INSTRUCTIONS,
        TOPIC_MEMORY_PROBE_INSTRUCTIONS,
        TOPIC_MEMORY_RECONCILE_INSTRUCTIONS,
        TOPIC_MEMORY_REDUCTION_INSTRUCTIONS,
        TOPIC_MEMORY_TEMPORARY_INSTRUCTIONS,
        BudgetedTopicMemoryGenerator,
        narrow_stage_budget,
        topic_memory_stage_fixed_prompt,
    )
    from powercontext.builtin.inference.pydantic_ai import InferenceLimits, PydanticAIStructuredGenerator
    from powercontext.builtin.inference.usage import UsageReportingStructuredGenerator
    from powercontext.builtin.runtime.composition import (
        BuiltinConfigurationError,
        _open_pydantic_ai_model,
    )

    observation = worker_observability.get()
    instrumentation = None if observation is None else observation.instrumentation
    tracing = None if observation is None else observation.tracing
    config = spec.config
    inference = config.inference
    if inference.generation_model is None:
        raise BuiltinConfigurationError("topic-memory-generation")
    settings = cast(ModelSettings, dict(inference.generation_model_settings))
    async with AsyncExitStack() as resources:
        _, model = await _open_pydantic_ai_model(
            inference.generation_model,
            base_url=inference.generation_base_url,
            headers=inference.generation_headers,
            resources=resources,
            instrumentation=instrumentation,
            disable_provider_retries=True,
            streaming=inference.generation_streaming,
            stream_idle_timeout_seconds=inference.generation_stream_idle_timeout_seconds,
            protection=inference.protection,
        )
        prompt_keys = tuple(f"topic_memory.{stage_name}" for stage_name in _TOPIC_STAGES)
        await resources.enter_async_context(contexts.prompts.snapshot(scope_id, prompt_keys))
        for key in prompt_keys:
            await resources.enter_async_context(contexts.prompts.bind(scope_id, key))

        fixed_prompts: dict[str, str] = {}
        stage_input_tokens_limits: dict[str, int] = {}
        prompt_refs: dict[str, ArtifactRef] = {}

        def stage(
            input_type: type[BaseModel],
            output_type: type[BaseModel],
            instructions: str,
            name: str,
            stage_name: str,
        ):
            prompt_key = f"topic_memory.{stage_name}"
            stage_allowance = inference.generation_budget(prompt_key)
            try:
                stage_budget = narrow_stage_budget(budget, stage_allowance)
            except TopicMemoryGenerationError as error:
                raise BuiltinConfigurationError(f"topic-memory-{stage_name}-budget") from error
            stage_input_tokens_limits[stage_name] = stage_budget.input_tokens_limit
            operation_limits = inference.generation_limits(prompt_key)
            stage_limits = InferenceLimits(
                timeout_seconds=operation_limits.timeout_seconds,
                max_requests=operation_limits.max_requests,
                max_output_tokens_per_request=stage_budget.max_output_tokens_per_request,
                output_tokens_limit=stage_budget.output_tokens_limit,
                allow_continuations=False,
            )
            selection = current_prompt(prompt_key)
            if selection is not None and selection.artifact is not None:
                prompt_refs[stage_name] = selection.artifact
            selected_instructions = instructions if selection is None else selection.compiled_instructions
            fixed_prompt = topic_memory_stage_fixed_prompt(selected_instructions, input_type, output_type)
            fixed_prompts[stage_name] = fixed_prompt
            raw = PydanticAIStructuredGenerator(
                model=model,
                instructions=selected_instructions,
                input_type=input_type,
                output_type=output_type,
                limits=stage_limits,
                model_settings=settings,
                name=name,
                prompt_key=prompt_key,
                budget=stage_allowance,
                operation=prompt_key,
                stage=stage_name,
                output_check=validate_retryable_output if stage_name != "reduce" else None,
            )
            bounded = BudgetedTopicMemoryGenerator(
                raw,
                estimator=contexts.token_estimator,
                budget=stage_budget,
                fixed_prompt=fixed_prompt,
            )
            return UsageReportingStructuredGenerator(bounded)

        stages = TopicMemoryStageSet(
            probe=stage(
                TopicMemoryProbeInput,
                TopicMemoryProbeOutput,
                TOPIC_MEMORY_PROBE_INSTRUCTIONS,
                "topic_probe",
                "probe",
            ),
            global_evolver=stage(
                TopicMemoryGlobalInput,
                TopicMemoryGlobalOutput,
                TOPIC_MEMORY_GLOBAL_INSTRUCTIONS,
                "topic_global",
                "global",
            ),
            planner=stage(
                TopicMemoryPlannerInput,
                TopicMemoryPlannerOutput,
                TOPIC_MEMORY_PLANNER_INSTRUCTIONS,
                "topic_planner",
                "planner",
            ),
            evolver=stage(
                TopicMemoryEvolveInput,
                TopicMemoryEvolveOutput,
                TOPIC_MEMORY_EVOLVE_INSTRUCTIONS,
                "topic_evolver",
                "evolve",
            ),
            temporary=stage(
                TopicMemoryTemporaryInput,
                TopicMemoryTemporaryOutput,
                TOPIC_MEMORY_TEMPORARY_INSTRUCTIONS,
                "topic_temporary",
                "temporary",
            ),
            reconciler=stage(
                TopicMemoryReconcileInput,
                TopicMemoryReconcileOutput,
                TOPIC_MEMORY_RECONCILE_INSTRUCTIONS,
                "topic_reconciler",
                "reconcile",
            ),
            reducer=stage(
                TopicMemoryReductionInput,
                TopicMemoryReductionOutput,
                TOPIC_MEMORY_REDUCTION_INSTRUCTIONS,
                "topic_reducer",
                "reduce",
            ),
            estimator=contexts.token_estimator,
            input_tokens_limit=budget.input_tokens_limit,
            fixed_prompts=fixed_prompts,
            max_requests=budget.max_requests,
            transcript_reserve=budget.transcript_reserve,
            stage_input_tokens_limits=stage_input_tokens_limits,
        )

        from powercontext.builtin.runtime.topic_memory_scope import TopicMemoryScopeProcessor

        security = None
        if spec.worker_security is not None:
            # Runtime-only SDK workers do not require the optional Server adapter.
            from powercontext.builtin.authz.worker import open_worker_security

            security = await resources.enter_async_context(
                open_worker_security(spec.worker_security, contexts.database)
            )
        if security is not None:
            await security.authorize_scope(scope_id)
        commit_authorizer = None if security is None else security.topic_commit
        publisher = TopicMemoryAtomicPublisher(
            contexts.database,
            contexts.repositories.sources,
            contexts.repositories.topic_memories,
            cursors=contexts.repositories.cursors,
            commit_authorizer=commit_authorizer,
        )
        processor = TopicMemoryProcessor(
            database=contexts.database,
            sources=contexts.repositories.sources,
            topics=contexts.repositories.topic_memories,
            stages=stages,
            publisher=publisher,
            embedding_model=embedding,
            vector_readiness=contexts.vector_readiness,
            # The runtime-owned recorder writes this window's usage, so the
            # worker's own deadline never covers a statistics transaction.
            usage_reporter=contexts.model_usage_reporter(scope_id),
            generation_concurrency=config.runtime.topic_memory_generation_concurrency,
            search_concurrency=config.runtime.generation_concurrency,
            history_max_candidates=config.runtime.topic_memory_history_max_candidates,
            history_rrf_threshold=config.runtime.topic_memory_history_rrf_threshold,
            history_min_candidates=config.runtime.topic_memory_history_min_candidates,
            prompt_refs=prompt_refs,
            tracing=tracing,
        )
        try:
            yield TopicMemoryScopeProcessor(
                contexts.database,
                processor,
                TopicMemoryWindowSelector(
                    contexts.database,
                    contexts.repositories.sources,
                    contexts.token_estimator,
                    context_window_tokens=inference.generation_model_context_window_tokens,
                    input_tokens_limit=narrow_stage_budget(
                        budget, inference.generation_budget("topic_memory.probe")
                    ).input_tokens_limit,
                    # Size windows against the Scope's selected probe Prompt, not the built-in one.
                    probe_fixed_prompt=fixed_prompts["probe"],
                ),
                cursors=contexts.repositories.cursors,
                commit_authorizer=commit_authorizer,
                source_window_limit=config.runtime.topic_memory_source_window_limit,
                independent_cursors=config.runtime.source_independent_cursors,
            )
        finally:
            # A completed window leaves its own usage readable, matching the
            # family worker's completion boundary.
            await contexts.flush_model_usage()


def _topic_memory_item_count(value: BaseModel) -> int | None:
    for name in ("evidence", "items", "proposals", "candidates", "temporary"):
        items = getattr(value, name, None)
        if isinstance(items, (tuple, list)):
            return len(items)
    return None


__all__ = [
    "PreparedTopicMemoryOperation",
    "TopicMemoryAtomicPublisher",
    "TopicMemoryProcessor",
    "TopicMemoryStageSet",
    "TopicMemoryWindowAssignment",
    "TopicMemoryWindowSelector",
    "TopicMemoryWorkerSpec",
    "run_topic_memory_worker",
]
