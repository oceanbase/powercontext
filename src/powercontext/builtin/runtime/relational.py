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

"""Scope-bound built-in contexts over one SQLAlchemy async database."""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, AbstractContextManager, nullcontext
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal, cast
from uuid import uuid4

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from powercontext.artifacts import ArtifactRef
from powercontext.artifacts.search import ArtifactSearchExecutionContext
from powercontext.builtin.artifacts.atomic_memory import AtomicMemory
from powercontext.builtin.artifacts.atomic_memory.extraction import AtomicMemoryGenerationPipeline
from powercontext.builtin.artifacts.atomic_memory.models import AtomicMemoryContent
from powercontext.builtin.artifacts.atomic_memory.service import AtomicMemoryService
from powercontext.builtin.artifacts.experience import (
    EXPERIENCE_INCUBATION_CURSOR_NAME,
    MAX_EXPERIENCE_INCUBATION_SOURCES,
    Experience,
    ExperienceCandidateInput,
    ExperienceCandidatePipeline,
    ExperienceContent,
    ExperienceGenerator,
    ExperienceSearchHit,
    ExperienceSearchOutcome,
)
from powercontext.builtin.artifacts.experience.incubation import (
    TASK_OUTCOME_SOURCE_KIND,
    LLMExperienceCandidatePipeline,
)
from powercontext.builtin.artifacts.handoff import (
    ActivateHandoff,
    Handoff,
    HandoffActivation,
    HandoffContent,
    HandoffEvidenceUnavailableError,
    HandoffGenerationPipeline,
    HandoffService,
    HandoffSourceCitation,
)
from powercontext.builtin.artifacts.handoff.generation_metadata import HandoffGenerationReceipts
from powercontext.builtin.artifacts.memory import (
    CandidatePipeline,
    EmbeddingProfile,
    MemoryQueryEmbedding,
    MemoryReranker,
)
from powercontext.builtin.artifacts.memory.protocols import MemoryWriteGate
from powercontext.builtin.artifacts.profile import Profile
from powercontext.builtin.artifacts.profile.management import ProfileManagementWriter
from powercontext.builtin.artifacts.profile.models import ProfileCandidateProposal
from powercontext.builtin.artifacts.profile.service import RelationalProfileService
from powercontext.builtin.artifacts.prompt import Prompt, PromptContent, PromptError, PromptRegistry
from powercontext.builtin.artifacts.prompt.builtin import builtin_prompt_definitions
from powercontext.builtin.artifacts.prompt.models import PromptAssignment, PromptAssignmentContent
from powercontext.builtin.artifacts.prompt.service import (
    DemonstrationGenerator,
    PromptService,
    ScopedPrompts,
    current_prompt,
    prompt_operation,
)
from powercontext.builtin.artifacts.search import (
    DEFAULT_RECALL_CHANNEL_WEIGHTS,
    AdmissionFloor,
    RecallChannelWeights,
)
from powercontext.builtin.artifacts.skill import (
    ExternalSkillProvider,
    ExternalSkillRegistryUnavailableError,
    Skill,
    SkillContent,
    SkillGenerator,
    SkillOrigin,
    SkillOriginKind,
    SkillPackageRef,
    SkillPackageSnapshot,
    SkillSearchHit,
    capture_skill_archive,
)
from powercontext.builtin.artifacts.skill.distribution import RemoteSkillDistributionService
from powercontext.builtin.artifacts.skill.publication import ManagedSkillPublicationService
from powercontext.builtin.artifacts.skill.registry import ExternalSkillRegistryService
from powercontext.builtin.artifacts.topic_memory import (
    TOPIC_MEMORY_SOURCE_WINDOW_BINDING,
    PublishedTopicMemory,
    TopicArtifactSearchRequest,
    TopicMemory,
    TopicMemoryBrowseCursor,
    TopicMemoryContent,
    TopicMemoryCurrentItem,
    TopicMemorySearchMode,
    TopicMemorySearchResult,
)
from powercontext.builtin.context import BuiltinArtifacts, BuiltinSources
from powercontext.builtin.dream.generation import DreamGenerator
from powercontext.builtin.dream.models import DreamBudget, DreamOperation
from powercontext.builtin.dream.service import CandidateAttester, DreamAuthorizer, DreamService
from powercontext.builtin.evidence.resolver import AuthorizationContext, EvidenceAuthorizer, EvidenceResolver
from powercontext.builtin.inference import (
    EmbeddingModel,
    InferenceBudgetExceededError,
    InferenceTimeoutError,
    InferenceUsage,
    InvalidInferenceOutputError,
    TokenEstimator,
)
from powercontext.builtin.persistence.agent_skill_targets import RemoteAgentSkillTargetRepository
from powercontext.builtin.persistence.artifact_governance import (
    ArtifactGovernance,
    ArtifactGovernanceRepository,
    ArtifactLifecycleState,
)
from powercontext.builtin.persistence.artifact_readers import TopicMemoryArtifactListReader
from powercontext.builtin.persistence.artifacts import (
    ArtifactRepository,
    RepositoryArtifactDraft,
    with_artifact_content,
)
from powercontext.builtin.persistence.atomic_memory_index import AtomicMemoryIndex
from powercontext.builtin.persistence.candidates import CandidateRepository
from powercontext.builtin.persistence.connectors import ConnectorCheckpointRepository
from powercontext.builtin.persistence.cursors import SourceCursorRepository
from powercontext.builtin.persistence.database import AsyncDatabase
from powercontext.builtin.persistence.decision_observations import DecisionObservationRepository
from powercontext.builtin.persistence.errors import RepositoryNotFoundError, StoredPayloadConflictError
from powercontext.builtin.persistence.experience_index import (
    ExperienceIndex,
    NoExperienceIndex,
    experience_search_hits,
    skill_search_hits,
)
from powercontext.builtin.persistence.external_skills import ExternalSkillRepository
from powercontext.builtin.persistence.family_management import (
    AtomicMemoryManagementWriter,
    ExperienceManagementWriter,
    FamilyManagementWriterRegistry,
    HandoffManagementWriter,
    PromptManagementWriter,
    SkillManagementWriter,
)
from powercontext.builtin.persistence.generation_sources import (
    GenerationSourceAccess,
    check_processing_inputs,
    guard_generation,
    require_processing_enabled,
)
from powercontext.builtin.persistence.handoff import (
    RelationalHandoffBackend,
    RelationalHandoffEvidenceResolver,
)
from powercontext.builtin.persistence.processing import ArtifactProcessingPendingRepository
from powercontext.builtin.persistence.processing_intents import ArtifactProcessingIntentRepository
from powercontext.builtin.persistence.records import RelationalRecordService
from powercontext.builtin.persistence.recurrence import RecurrenceRepository
from powercontext.builtin.persistence.skill_packages import SkillPackageRepository
from powercontext.builtin.persistence.skill_publications import SkillPublicationRepository
from powercontext.builtin.persistence.source_definitions import SourceDefinitionManifestRepository
from powercontext.builtin.persistence.sources import SourceRepository, StoredSource
from powercontext.builtin.persistence.statistics import StatisticsRepository
from powercontext.builtin.persistence.supervision import (
    ArtifactProcessingBindingStateRepository,
    ArtifactProcessingLeaseRepository,
)
from powercontext.builtin.persistence.tables import ARTIFACT_HEADS_TABLE, SCOPES_TABLE
from powercontext.builtin.persistence.tags import RelationalTagService
from powercontext.builtin.persistence.topic_memory import TopicMemoryRepository
from powercontext.builtin.persistence.topic_memory_index import NoTopicMemoryIndex, TopicMemoryIndex
from powercontext.builtin.persistence.topic_memory_management import TopicMemoryManagementWriter
from powercontext.builtin.portability import PortableBundleService
from powercontext.builtin.processing_diagnostics import (
    ProcessingDiagnostics,
    ProcessingFailureReason,
    ProcessingStage,
    attach_diagnostics,
)
from powercontext.builtin.publication import ArtifactPublicationApplication
from powercontext.builtin.review.generation import (
    GeneratedCandidateResult,
    GenerationCapabilityUnavailableError,
    ReviewedGenerationService,
    SkillGenerationOrigin,
)
from powercontext.builtin.review.models import Candidate
from powercontext.builtin.review.service import CandidateCommitHook, ReviewService
from powercontext.builtin.runtime._model_usage import _ModelUsageRecorder
from powercontext.builtin.runtime.atomic_memory import AtomicMemoryApplication
from powercontext.builtin.runtime.atomic_memory_processing import (
    AtomicMemoryProcessingConfig,
    AtomicMemorySourceWindowProcessor,
)
from powercontext.builtin.runtime.decision_model import DecisionModel
from powercontext.builtin.runtime.errors import InvalidRuntimeRequestError
from powercontext.builtin.runtime.models import (
    CommitConnectorCheckpoint,
    ConnectorCheckpointState,
    ExperienceIncubationResult,
    MemoryFlushResult,
    SourceReceipt,
    SubmitSourceObservation,
)
from powercontext.builtin.runtime.prepared_context import PreparedContextBuild
from powercontext.builtin.runtime.protocols import (
    BuiltinTriggers,
    RuntimeSpan,
    RuntimeTracing,
    TraceAttribute,
)
from powercontext.builtin.runtime.recall import (
    RecallEstimate,
    RecallTokenRecorder,
    RelationalRecallTokenEstimator,
)
from powercontext.builtin.runtime.recurrence import RelationalRecurrenceLedger
from powercontext.builtin.runtime.skill_search import SkillArtifactSearcher
from powercontext.builtin.runtime.statistics import RelationalScopedStatistics
from powercontext.builtin.scope import ScopeApplication
from powercontext.builtin.scope.subject_sources import SubjectSourceService
from powercontext.builtin.source_eligibility import is_generation_eligible, require_source_eligible
from powercontext.builtin.source_sharing import SourceSharingService
from powercontext.builtin.sources import (
    BUILTIN_SOURCE_REGISTRY,
    EXTERNAL_SKILL_SNAPSHOT_SOURCE_ADAPTER,
    SKILL_PACKAGE_UPLOAD_SOURCE_ADAPTER,
    SKILL_USAGE_SOURCE_ADAPTER,
    ContentSource,
    ExternalSkillImportMode,
    ExternalSkillSnapshotCapture,
    ExternalSkillSnapshotSource,
    SkillPackageUploadCapture,
    SkillUsageCapture,
    SourceCursor,
    SourceJournalEntry,
    validate_scope_id,
)
from powercontext.builtin.sources.observation_validation import (
    validate_source_definition_manifest,
    validate_source_observation,
)
from powercontext.builtin.sources.origin_cursor import origin_retry
from powercontext.builtin.statistics import ModelUsageOperation, ModelUsagePurpose
from powercontext.builtin.triggers import (
    HANDOFF_BOUNDARY_TRIGGER_NAME,
    SOURCE_WINDOW_TRIGGER_NAME,
    HandoffBoundary,
    HandoffTrigger,
    SourceHighWatermark,
    SourceWindowTrigger,
)
from powercontext.context import PowerContext
from powercontext.errors import (
    ArtifactNotFoundError,
    InvalidSourceDefinitionError,
    SourceConflictError,
    SourceDefinitionNotFoundError,
    SourceNotFoundError,
)
from powercontext.limits import MAX_QUERY_TAG_LABELS, MAX_TARGET_TAGS
from powercontext.sources import (
    TEXT_EVIDENCE_PROJECTION_KEY,
    ConnectorBinding,
    Source,
    SourceCatalog,
    SourceDefinitionManifest,
    SourceDefinitionRegistry,
    SourceObservation,
    SourceRef,
)

IdFactory = Callable[[str], str]
logger = logging.getLogger(__name__)


if TYPE_CHECKING:
    from powercontext.builtin.authz.worker import WorkerSecurity
    from powercontext.builtin.runtime.processing_execution import ScopeInvocation


ExperienceCommitHook = Callable[[AsyncConnection, tuple[Candidate[ExperienceContent], ...]], Awaitable[None]]


def _artifact_identity(ref: ArtifactRef) -> tuple[str, str, int]:
    return ref.family, ref.artifact_id, ref.revision


BUILTIN_ARTIFACT_TYPES = (Handoff, AtomicMemory, Experience, Skill, Profile, Prompt, TopicMemory, PromptAssignment)
_PROMPT_ASSIGNMENT_ID = "deployment"
BUILTIN_CANDIDATE_PROPOSAL_TYPES = {
    Experience.family: ExperienceContent,
    Skill.family: SkillContent,
    Profile.family: ProfileCandidateProposal,
    AtomicMemory.family: AtomicMemoryContent,
    TopicMemory.family: TopicMemoryContent,
    Handoff.family: HandoffContent,
    Prompt.family: PromptContent,
}


@dataclass(frozen=True, slots=True)
class _Repositories:
    """Repositories shared by every scoped context."""

    sources: SourceRepository
    artifacts: ArtifactRepository
    governance: ArtifactGovernanceRepository
    candidates: CandidateRepository
    connector_checkpoints: ConnectorCheckpointRepository
    source_definitions: SourceDefinitionManifestRepository
    cursors: SourceCursorRepository
    external_skills: ExternalSkillRepository
    skill_packages: SkillPackageRepository
    agent_skill_targets: RemoteAgentSkillTargetRepository
    skill_publications: SkillPublicationRepository
    statistics: StatisticsRepository
    recurrence: RecurrenceRepository
    processing_pending: ArtifactProcessingPendingRepository
    processing_leases: ArtifactProcessingLeaseRepository
    processing_binding_states: ArtifactProcessingBindingStateRepository
    topic_memories: TopicMemoryRepository
    decision_observations: DecisionObservationRepository


@dataclass(frozen=True, slots=True)
class _ScopedServices:
    """Centralize relational service wiring for one scope."""

    database: AsyncDatabase
    scope_id: str
    repositories: _Repositories
    experience_index: ExperienceIndex
    candidate_pipeline: CandidatePipeline | AtomicMemoryGenerationPipeline | None
    experience_pipeline: ExperienceCandidatePipeline | None
    experience_generator: ExperienceGenerator | None
    skill_generator: SkillGenerator | None
    handoff_pipeline: HandoffGenerationPipeline | None
    embedding_model: EmbeddingModel | None
    memory_reranker: MemoryReranker | None
    memory_rerank_candidate_limit: int
    decision_model: DecisionModel | None
    id_factory: IdFactory
    handoff_artifact_id: str
    source_lock: asyncio.Lock
    token_estimator: TokenEstimator | None
    source_registry: SourceDefinitionRegistry
    prompts: PromptService
    generation_receipts: HandoffGenerationReceipts
    topic_writer: TopicMemoryManagementWriter
    handoff_writer: HandoffManagementWriter
    model_usage: _ModelUsageRecorder
    recall_accounting: RecallTokenRecorder
    atomic_memory_processor: AtomicMemorySourceWindowProcessor
    atomic_memory_service: AtomicMemoryService
    statistics_write_timeout_seconds: float
    auto_approve_experience: bool
    auto_approve_skill: bool
    approval_security: WorkerSecurity | None

    def generation_sources(self) -> GenerationSourceAccess:
        return GenerationSourceAccess(self.repositories.sources)

    def sources(
        self,
        connection: AsyncConnection | None = None,
    ) -> tuple[_RelationalSources, SourceCatalog]:
        backend = _RelationalSources(
            database=self.database,
            scope_id=self.scope_id,
            registry=self.source_registry,
            repository=self.repositories.sources,
            processing_pending=self.repositories.processing_pending,
            write_lock=self.source_lock,
            connection=connection,
        )
        return backend, SourceCatalog(backend=backend, registry=self.source_registry)

    def evidence(self, authorize: EvidenceAuthorizer | None = None) -> EvidenceResolver:
        return EvidenceResolver(
            scope_id=self.scope_id,
            sources=self.repositories.sources,
            artifacts=self.repositories.artifacts,
            authorize=authorize,
            source_projector=lambda source: json.dumps(
                self.source_registry.project(source, TEXT_EVIDENCE_PROJECTION_KEY),
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ),
        )

    def review(self, connection: AsyncConnection | None = None) -> ReviewService:
        return ReviewService(
            database=self.database,
            scope_id=self.scope_id,
            candidates=self.repositories.candidates,
            artifacts=self.repositories.artifacts,
            experience_index=self.experience_index,
            skill_packages=self.repositories.skill_packages,
            sources=self.generation_sources(),
            id_factory=self.id_factory,
            evidence=self.evidence(),
            connection=connection,
            memory=self.atomic_memory_service,
            topic_writer=self.topic_writer,
            handoff_writer=self.handoff_writer,
            prompt_registry=self.prompts.registry,
        )

    def recurrence_ledger(self) -> RelationalRecurrenceLedger:
        """Return the only writer of the recurrence ledger."""

        return RelationalRecurrenceLedger(
            database=self.database,
            scope_id=self.scope_id,
            sources=self.repositories.sources,
            artifacts=self.repositories.artifacts,
            recurrence=self.repositories.recurrence,
            evidence=self.evidence(),
        )

    async def approve_generated(self, connection: AsyncConnection, candidate: Candidate[Any]) -> Candidate[Any]:
        from powercontext.builtin.authz.errors import AccessDeniedError, AccessUnavailableError
        from powercontext.builtin.evidence.models import EvidenceResolutionError
        from powercontext.builtin.persistence.candidates import store_candidate_provenance
        from powercontext.builtin.review.errors import InvalidCandidateError

        eligible = (
            self.auto_approve_experience
            if candidate.family == "experience"
            else (
                candidate.family == "skill"
                and self.auto_approve_skill
                and any(ref.family == "experience" for ref in candidate.artifacts)
            )
        )
        if not eligible or candidate.target is not None:
            return candidate
        security = self.approval_security
        audit_context = nullcontext()
        if security is not None:
            if not security.access.supports_write_transaction(connection.engine):
                return candidate
            # Flush the decision on the current transaction after the approval savepoint closes.
            audit_context = security.access.with_connection(connection).defer_decision_audit()
        async with audit_context:
            try:
                async with connection.begin_nested():
                    review = self.review(connection)
                    actor = "runtime"
                    owner = None
                    if security is not None:
                        owner, authorize = await security.automatic_reviewer(connection, self.scope_id, candidate)
                        review.configure_authorization(authorize, nullcontext)
                        actor = f"{security.principal.type}:{security.principal.id}"
                    approved = await review.approve(candidate.candidate_id, candidate.version)
                    if security is not None and owner is not None:
                        await security.record_approved_owner(connection, self.scope_id, approved, owner)
                    approved = approved.model_copy(update={"auto_approved_by": actor})
                    await store_candidate_provenance(connection, self.scope_id, approved)
                    return approved
            except (AccessDeniedError, AccessUnavailableError, InvalidCandidateError, EvidenceResolutionError):
                return candidate

    def generation(self) -> ReviewedGenerationService:
        review = self.review()
        if self.auto_approve_experience or self.auto_approve_skill:
            review.approve_generated = self.approve_generated
        return ReviewedGenerationService(
            prompt_context=ScopedPrompts(self.prompts, self.scope_id),
            database=self.database,
            scope_id=self.scope_id,
            sources=self.generation_sources(),
            artifacts=self.repositories.artifacts,
            review=review,
            experience_generator=self.experience_generator,
            skill_generator=self.skill_generator,
        )

    def handoff(self, *, on_commit=None) -> HandoffService:
        def evidence_resolver(scope_id: str) -> RelationalHandoffEvidenceResolver:
            services = self if scope_id == self.scope_id else replace(self, scope_id=scope_id)
            return RelationalHandoffEvidenceResolver(
                database=services.database,
                scope_id=scope_id,
                sources=services.generation_sources(),
                artifacts=services.repositories.artifacts,
            )

        return HandoffService(
            generation_receipts=self.generation_receipts,
            prompt_context=ScopedPrompts(self.prompts, self.scope_id),
            scope_id=self.scope_id,
            artifact_id=self.handoff_artifact_id,
            backend=RelationalHandoffBackend(
                database=self.database,
                scope_id=self.scope_id,
                artifacts=self.repositories.artifacts,
                on_commit=on_commit,
            ),
            evidence_resolver=RelationalHandoffEvidenceResolver(
                database=self.database,
                scope_id=self.scope_id,
                sources=self.generation_sources(),
                artifacts=self.repositories.artifacts,
            ),
            evidence_resolver_for_scope=evidence_resolver,
            generation_pipeline=self.handoff_pipeline,
        )

    def statistics(self) -> RelationalScopedStatistics:
        """Return the scoped statistics service over shared repositories."""

        return RelationalScopedStatistics(
            database=self.database,
            scope_id=self.scope_id,
            cursors=self.repositories.cursors,
            repository=self.repositories.statistics,
            recurrence=self.repositories.recurrence,
            artifacts=self.repositories.artifacts,
            token_estimator=None if self.token_estimator is None else self.token_estimator.profile,
            model_usage=self.model_usage,
            recall_accounting=self.recall_accounting,
            write_timeout_seconds=self.statistics_write_timeout_seconds,
        )


@dataclass(slots=True)
class _ScopeState:
    """Keep every evictable composition and lock under one scope lifecycle."""

    context: PowerContext[BuiltinSources, BuiltinArtifacts, BuiltinTriggers] | None = None
    scope_locks: dict[Literal["source", "activation", "experience"], asyncio.Lock] = field(default_factory=dict)
    skill_publication_locks: dict[tuple[str, str], asyncio.Lock] = field(default_factory=dict)


class RelationalContexts:
    """Compose typed, scope-bound contexts without owning the database lifecycle."""

    def __init__(
        self,
        *,
        database: AsyncDatabase,
        topic_memory_index: TopicMemoryIndex | None = None,
        atomic_memory_index: AtomicMemoryIndex | None = None,
        atomic_memory_preview_signing_secret: bytes | None = None,
        atomic_memory_preview_signing_key_id: str = "atomic-memory-v1",
        atomic_memory_preview_ttl_seconds: int = 300,
        atomic_memory_restore_retry_budget: int = 3,
        atomic_memory_processing_config: AtomicMemoryProcessingConfig | None = None,
        source_independent_cursors: bool = True,
        experience_index: ExperienceIndex | None = None,
        candidate_pipeline: CandidatePipeline | AtomicMemoryGenerationPipeline | None = None,
        experience_pipeline: ExperienceCandidatePipeline | None = None,
        experience_generator: ExperienceGenerator | None = None,
        skill_generator: SkillGenerator | None = None,
        external_skill_provider: ExternalSkillProvider | None = None,
        handoff_pipeline: HandoffGenerationPipeline | None = None,
        embedding_model: EmbeddingModel | None = None,
        token_estimator: TokenEstimator | None = None,
        memory_reranker: MemoryReranker | None = None,
        decision_model: DecisionModel | None = None,
        memory_write_gate: MemoryWriteGate | None = None,
        decision_observation_retention_days: int | None = None,
        memory_rerank_candidate_limit: int = 30,
        tag_max_per_artifact: int = MAX_TARGET_TAGS,
        tag_max_query_labels: int = MAX_QUERY_TAG_LABELS,
        recall_channel_weights: RecallChannelWeights = DEFAULT_RECALL_CHANNEL_WEIGHTS,
        id_factory: IdFactory | None = None,
        handoff_artifact_id: str = "handoff",
        source_registry: SourceDefinitionRegistry | None = None,
        cursor_secret: bytes | None = None,
        tracing: RuntimeTracing | None = None,
        prompt_registry: PromptRegistry | None = None,
        prompt_demonstrators: dict[str, DemonstrationGenerator] | None = None,
        handoff_verification_keys: tuple[bytes, ...] = (),
        topic_memory_write_timeout_seconds: float = 30.0,
        topic_memory_write_concurrency: int = 4,
        model_usage_observer: Callable[[int, int, int, int], None] | None = None,
        model_usage_queue_capacity: int = 256,
        model_usage_write_timeout_seconds: float = 1.0,
        model_usage_flush_timeout_seconds: float = 0.5,
        recall_token_queue_capacity: int = 256,
        recall_token_write_timeout_seconds: float = 1.0,
        recall_token_flush_timeout_seconds: float = 0.5,
    ) -> None:
        self.database = database
        self.source_independent_cursors = source_independent_cursors
        self._tag_max_per_artifact = tag_max_per_artifact
        self._tag_max_query_labels = tag_max_query_labels
        self.scopes = ScopeApplication(database, cursor_secret=cursor_secret)
        self.source_registry = source_registry or BUILTIN_SOURCE_REGISTRY
        self.topic_memory_index = NoTopicMemoryIndex() if topic_memory_index is None else topic_memory_index
        self.experience_index = NoExperienceIndex() if experience_index is None else experience_index
        source_repository = SourceRepository(self.source_registry)
        artifact_repository = ArtifactRepository(
            BUILTIN_ARTIFACT_TYPES,
            sources=source_repository,
        )
        if atomic_memory_index is None:
            if database.engine.dialect.name == "sqlite":
                from powercontext.builtin.persistence.sqlite.atomic_memory_index import SQLiteAtomicMemoryIndex

                atomic_memory_index = SQLiteAtomicMemoryIndex(
                    None if embedding_model is None else embedding_model.profile
                )
            else:
                from powercontext.builtin.persistence.oceanbase.atomic_memory_index import OceanBaseAtomicMemoryIndex

                atomic_memory_index = OceanBaseAtomicMemoryIndex(
                    None if embedding_model is None else embedding_model.profile
                )
        self.atomic_memory_index = atomic_memory_index
        from .vector_readiness import VectorReadiness

        self.vector_readiness = VectorReadiness(enabled=embedding_model is not None)
        from powercontext.builtin.artifacts.atomic_memory.restoration import AtomicMemoryPreviewSigner

        preview_signer = (
            None
            if atomic_memory_preview_signing_secret is None
            else AtomicMemoryPreviewSigner(
                keys={atomic_memory_preview_signing_key_id: atomic_memory_preview_signing_secret},
                active_key_id=atomic_memory_preview_signing_key_id,
                ttl_seconds=atomic_memory_preview_ttl_seconds,
            )
        )
        self.atomic_memory = AtomicMemoryApplication(
            database,
            artifact_repository,
            atomic_memory_index,
            embedding_model=embedding_model,
            reranker=memory_reranker,
            rerank_candidate_limit=memory_rerank_candidate_limit,
            recall_channel_weights=recall_channel_weights,
            prompt_context_factory=lambda scope_id: ScopedPrompts(self.prompts, scope_id),
            cursor_secret=cursor_secret,
            id_factory=id_factory,
            preview_signer=preview_signer,
            restore_retry_budget=atomic_memory_restore_retry_budget,
            tag_limit=tag_max_per_artifact,
            tag_query_limit=tag_max_query_labels,
        )
        topic_memory_repository = TopicMemoryRepository(
            artifacts=artifact_repository,
            index=self.topic_memory_index,
            recall_channel_weights=recall_channel_weights,
        )
        self.repositories = _Repositories(
            sources=source_repository,
            artifacts=artifact_repository,
            governance=ArtifactGovernanceRepository(),
            candidates=CandidateRepository(BUILTIN_CANDIDATE_PROPOSAL_TYPES),
            connector_checkpoints=ConnectorCheckpointRepository(),
            source_definitions=SourceDefinitionManifestRepository(),
            cursors=SourceCursorRepository(),
            external_skills=ExternalSkillRepository(),
            skill_packages=SkillPackageRepository(),
            agent_skill_targets=RemoteAgentSkillTargetRepository(),
            skill_publications=SkillPublicationRepository(),
            statistics=StatisticsRepository(),
            recurrence=RecurrenceRepository(),
            processing_pending=ArtifactProcessingPendingRepository(),
            processing_leases=ArtifactProcessingLeaseRepository(),
            processing_binding_states=ArtifactProcessingBindingStateRepository(),
            topic_memories=topic_memory_repository,
            decision_observations=DecisionObservationRepository(),
        )
        self.portability = PortableBundleService(
            database,
            projection_rebuilder=self.rebuild_portable_projections,
            supported_source_types=tuple(definition.name for definition in self.source_registry.definitions),
            supported_artifact_families=artifact_repository.families,
            artifact_content_decoder=artifact_repository.decode_content,
            candidate_decoder=self.repositories.candidates.decode_candidate,
            source_decoder=source_repository.decode_source,
            tag_limit=self._tag_max_per_artifact,
        )
        self.list_skills = SkillArtifactSearcher(database, self.repositories.artifacts, self.experience_index)
        self._model_usage = _ModelUsageRecorder(
            database,
            self.repositories.statistics,
            observer=model_usage_observer,
            queue_capacity=model_usage_queue_capacity,
            write_timeout_seconds=model_usage_write_timeout_seconds,
            flush_timeout_seconds=model_usage_flush_timeout_seconds,
        )
        self.recall_accounting = RecallTokenRecorder(
            database,
            self.repositories.statistics,
            self.estimate_recall_tokens,
            queue_capacity=recall_token_queue_capacity,
            write_timeout_seconds=recall_token_write_timeout_seconds,
            flush_timeout_seconds=recall_token_flush_timeout_seconds,
        )
        self.experience_auto_approve_scopes: tuple[str, ...] = ()
        self.skill_auto_approve_scopes: tuple[str, ...] = ()
        self.approval_security: WorkerSecurity | None = None
        self.unsecured_experience_worker_auto_approval = False
        self._statistics_write_timeout_seconds = model_usage_write_timeout_seconds
        self._recall_token_read_timeout_seconds = recall_token_write_timeout_seconds
        self._id_factory = _scoped_id_factory(id_factory)
        self.prompt_registry = prompt_registry or PromptRegistry(
            builtin_prompt_definitions(),
            injected=frozenset(
                key
                for key, component in (
                    ("atomic_memory.extract", candidate_pipeline),
                    ("atomic_memory.reconcile", candidate_pipeline),
                    ("memory.rerank", memory_reranker),
                    ("experience.incubate", experience_pipeline),
                    ("experience.generate", experience_generator),
                    ("skill.generate", skill_generator),
                    ("handoff.generate", handoff_pipeline),
                )
                if component is not None
            ),
        )
        self.prompts = PromptService(
            self.prompt_registry,
            self._prompt_heads,
            prompt_demonstrators,
            assignment_reader=self._read_prompt_assignment,
            assignment_writer=self._write_prompt_assignment,
        )
        self.atomic_memory_processor = AtomicMemorySourceWindowProcessor(
            self.atomic_memory,
            self.repositories.sources,
            self.repositories.cursors,
            pipeline=candidate_pipeline,
            prompts=self.prompts,
            config=atomic_memory_processing_config,
            memory_write_gate=memory_write_gate,
            decision_observations=self.repositories.decision_observations,
            decision_observation_retention_days=decision_observation_retention_days,
            tracing=tracing,
        )
        self._generation_receipts = HandoffGenerationReceipts(
            cursor_secret if cursor_secret is not None else secrets.token_bytes(32),
            verification_keys=handoff_verification_keys,
        )
        topic_memory_writer = TopicMemoryManagementWriter(
            topic_memory_repository,
            embedding_model,
            timeout_seconds=topic_memory_write_timeout_seconds,
            max_concurrency=topic_memory_write_concurrency,
            usage_reporter=self.model_usage_reporter,
        )
        self._topic_memory_writer = topic_memory_writer
        handoff_writer = HandoffManagementWriter(
            database=database,
            artifacts=self.repositories.artifacts,
            sources=self.repositories.sources,
            handoff_artifact_id=handoff_artifact_id,
        )
        self._handoff_writer = handoff_writer
        family_writers = FamilyManagementWriterRegistry((
            AtomicMemoryManagementWriter(self.atomic_memory),
            topic_memory_writer,
            PromptManagementWriter(self.repositories.artifacts, self.prompt_registry),
            ProfileManagementWriter(self.repositories.artifacts),
            ExperienceManagementWriter(self.repositories.artifacts, self.experience_index),
            SkillManagementWriter(
                self.repositories.artifacts,
                self.experience_index,
                self.repositories.skill_packages,
            ),
            handoff_writer,
        ))
        self.profiles = RelationalProfileService(
            database,
            self.repositories.sources,
            self.repositories.artifacts,
            self.repositories.candidates,
            id_factory=id_factory,
            prompt_service=self.prompts,
            independent_cursors=source_independent_cursors,
        )
        self.subject_sources = SubjectSourceService(database, self.repositories.sources)
        self.source_sharing = SourceSharingService(database, self.repositories.sources)
        self.tags = RelationalTagService(
            database,
            self.repositories.artifacts,
            cursor_secret=cursor_secret,
            projection_hook=atomic_memory_index.refresh_tags,
            atomic_write_authorizer=self._authorize_atomic_tag_write,
            tag_limit=self._tag_max_per_artifact,
            tag_query_limit=self._tag_max_query_labels,
        )
        self.records = RelationalRecordService(
            database,
            self.repositories.sources,
            self.repositories.artifacts,
            family_writers,
            id_factory=id_factory,
            cursor_secret=cursor_secret,
            processing_pending=self.repositories.processing_pending,
            source_processing_bindings=(TOPIC_MEMORY_SOURCE_WINDOW_BINDING,),
            tags=self.tags,
            tag_query_limit=self._tag_max_query_labels,
            topic_memory_list_reader=TopicMemoryArtifactListReader(
                database=database,
                artifacts=artifact_repository,
                topics=topic_memory_repository,
            ),
        )
        self.publications = ArtifactPublicationApplication(
            database,
            self.repositories.artifacts,
            self.scopes,
            experience_index=self.experience_index,
            topic_memory_writer=topic_memory_writer,
        )
        self._candidate_pipeline = candidate_pipeline
        self.memory_extraction = candidate_pipeline is not None
        self._experience_pipeline = experience_pipeline
        self.experience_incubation = experience_pipeline is not None
        self._experience_generator = experience_generator
        self.experience_generation = experience_generator is not None
        self._skill_generator = skill_generator
        self.managed_skill_generation = skill_generator is not None
        self._external_skill_provider = external_skill_provider
        self.external_skill_registry = external_skill_provider is not None
        self._handoff_pipeline = handoff_pipeline
        self.handoff_generation = handoff_pipeline is not None
        self.atomic_memory.vector_readiness = self.vector_readiness
        self._embedding_model = embedding_model
        self._token_estimator = token_estimator
        self._memory_reranker = memory_reranker
        self._decision_model = decision_model
        self._memory_rerank_candidate_limit = memory_rerank_candidate_limit
        self._tag_max_per_artifact = tag_max_per_artifact
        self._handoff_artifact_id = handoff_artifact_id
        self._tracing = tracing
        self._scope_states: dict[str, _ScopeState] = {}

    @property
    def handoff_artifact_id(self) -> str:
        return self._handoff_artifact_id

    @property
    def token_estimator(self) -> TokenEstimator:
        """Return the deployment-fixed estimator used by internal processors."""

        if self._token_estimator is None:
            raise RuntimeError("Token estimator is unavailable")  # noqa: TRY003
        return self._token_estimator

    def evict(self, scope_id: str, /) -> None:
        """Discard cached compositions and serialization locks for an inactive scope.

        The scope state includes every publication lock keyed by
        (target_id, artifact_id). Other scopes retain their state and locks.
        Previously returned contexts and services may still hold references;
        callers must only evict after the scope's operations have drained.
        Evicting an uncached scope is a no-op.
        """

        scope = validate_scope_id(scope_id)
        self._scope_states.pop(scope, None)

    def _state_for(self, scope: str) -> _ScopeState:
        state = self._scope_states.get(scope)
        if state is None:
            state = _ScopeState()
            self._scope_states[scope] = state
        return state

    def review(self, scope_id: str, /) -> ReviewService:
        """Return Candidate and reviewed Artifact operations bound to one scope."""

        return self._services_for(scope_id).review()

    def catalog_changes(self, scope_id: str, connection: AsyncConnection | None = None):
        from powercontext.builtin.catalog_changes.service import CatalogChangeService

        services = self._services_for(scope_id)
        return CatalogChangeService(
            database=self.database,
            scope_id=scope_id,
            artifacts=self.repositories.artifacts,
            evidence=services.evidence(),
            id_factory=services.id_factory,
            tags=self.tags,
            connection=connection,
            tag_limit=self._tag_max_per_artifact,
        )

    def dream(
        self,
        generator: DreamGenerator | None,
        *,
        budget: DreamBudget,
        max_pending_per_scope: int,
        authorize: DreamAuthorizer | None = None,
        authorization_context: AuthorizationContext = nullcontext,
        attest_candidate: CandidateAttester | None = None,
        authorize_candidate: CandidateAttester | None = None,
        operations: tuple[DreamOperation, ...] = (),
        processing: ScopeInvocation | None = None,
    ) -> DreamService:
        return DreamService(
            database=self.database,
            artifacts=self.repositories.artifacts,
            evidence=lambda scope_id, authorizer: self._services_for(scope_id).evidence(authorizer),
            review=lambda scope_id, connection: self._services_for(scope_id).review(connection),
            generator=generator,
            budget=budget,
            max_pending_per_scope=max_pending_per_scope,
            authorize=authorize,
            authorization_context=authorization_context,
            attest_candidate=attest_candidate,
            authorize_candidate=authorize_candidate,
            catalog_changes=self.catalog_changes,
            operations=operations,
            processing=processing,
        )

    def generation(self, scope_id: str, /) -> ReviewedGenerationService:
        """Return model-backed reviewed generation bound to one scope."""

        return self._services_for(scope_id).generation()

    def statistics(self, scope_id: str, /) -> RelationalScopedStatistics:
        """Return product statistics bound to one scope."""

        return self._services_for(scope_id).statistics()

    def model_usage_reporter(
        self, scope_id: str, /
    ) -> Callable[[ModelUsagePurpose, ModelUsageOperation, InferenceUsage], Awaitable[None]]:
        """Return a best-effort usage callback for one operational Scope.

        The callback only freezes and enqueues the record. The runtime-owned
        recorder performs the independent short write; it never joins the
        caller's transaction and never consumes the caller's model deadline.
        """

        async def report(
            purpose: ModelUsagePurpose,
            operation: ModelUsageOperation,
            usage: InferenceUsage,
        ) -> None:
            self._model_usage.offer(scope_id, purpose, operation, usage, datetime.now(UTC).date())

        return report

    async def aclose_usage_recorder(self) -> None:
        """Drain the statistics recorders after their producers and before the database.

        Ordering is load-bearing: closing the database first would reject the
        recorder's own write, and closing this before producers stop would drop
        records that were already accepted.
        """

        await asyncio.gather(self._model_usage.close(), self.recall_accounting.close())

    async def flush_model_usage(self) -> None:
        """Make usage accepted so far visible at an operation's completion boundary.

        The wait is bounded and covers only the records already accepted, so a
        continuously producing runtime cannot stall a completing operation.
        """

        await self._model_usage.flush()

    async def register_source_definition(
        self,
        manifest: SourceDefinitionManifest,
        /,
    ) -> SourceDefinitionManifest:
        """Register one immutable declarative Definition supplied by a worker."""

        validate_source_definition_manifest(manifest)
        try:
            self.source_registry.definition_for_name(manifest.name)
        except SourceDefinitionNotFoundError:
            pass
        else:
            raise InvalidSourceDefinitionError(type(manifest), "name", "must not replace an active Source Definition")
        try:
            async with self.database.transaction() as connection:
                stored = await self.repositories.source_definitions.register(connection, manifest)
        except StoredPayloadConflictError as error:
            raise SourceConflictError("definition-manifest", error.identity) from None
        return stored

    async def connector_checkpoint(self, binding: ConnectorBinding, /) -> ConnectorCheckpointState:
        """Read the checkpoint owned by one remote Connector binding."""

        async with self.database.transaction() as connection:
            checkpoint = await self.repositories.connector_checkpoints.load(connection, binding)
        return ConnectorCheckpointState(binding=binding, checkpoint=checkpoint)

    async def submit_source_observation(
        self,
        request: SubmitSourceObservation,
        /,
    ) -> SourceReceipt:
        """Validate and durably append one worker-materialized Source observation."""

        observation = request.observation
        try:
            async with self.database.transaction() as connection:
                manifest = await self.repositories.source_definitions.get(
                    connection,
                    observation.source_type,
                    observation.definition_version,
                )
        except RepositoryNotFoundError:
            raise SourceDefinitionNotFoundError(observation.source_type, observation.definition_version) from None
        validate_source_observation(observation, manifest)
        services = self._services_for(request.scope_id)
        source_store, source_catalog = services.sources()
        stored = await source_store.add(observation)
        return SourceReceipt(
            source_ref=source_catalog.as_ref(stored),
            sequence=await source_store.position(stored),
        )

    async def commit_connector_checkpoint(
        self,
        request: CommitConnectorCheckpoint,
        /,
    ) -> ConnectorCheckpointState:
        """Commit one worker checkpoint only when its starting value still matches.

        A binding that is a collection target is committed only by the target's runner, for the
        configuration version it collected under. That check, the checkpoint, and the reported
        status share this transaction, so a target that was changed, transferred, disabled, or
        deleted meanwhile keeps its checkpoint, and a deleted target's checkpoint is not recreated.
        """

        from powercontext.builtin.persistence.source_collection import (
            TARGET_CHECKPOINT_VERSION,
            SourceCollectionRepository,
        )

        binding = request.binding
        targets = SourceCollectionRepository()
        async with self.database.transaction() as connection:
            target = None
            commit = request.collection
            # A commit also counts as a target's when it claims to be one, so that a deleted target's
            # checkpoint is refused instead of being stored as an ordinary Connector checkpoint.
            claimed = binding.connector_version == TARGET_CHECKPOINT_VERSION or (
                commit is not None and commit.config_version is not None
            )
            if claimed or await targets.is_target(connection, binding.scope_id, binding.binding_id):
                target = await targets.committable_by(connection, binding, commit)
            if target is not None and commit is not None and commit.succeeded is not None:
                # Written before the checkpoint: a first checkpoint is inserted under a savepoint, and on
                # SQLite releasing a savepoint that opened the transaction would commit the insert alone.
                await targets.record_status(
                    connection,
                    target.scope_id,
                    target.target_id,
                    target.runner,
                    error_code=None if commit.succeeded else commit.error_code or "collection_failed",
                    error_message=None if commit.succeeded else commit.error_message,
                )
            await self.repositories.connector_checkpoints.save(
                connection,
                binding,
                request.checkpoint,
                expected=request.expected,
            )
        return ConnectorCheckpointState(binding=binding, checkpoint=request.checkpoint)

    async def estimate_recall_tokens(
        self,
        builds: Sequence[tuple[str, PreparedContextBuild]],
        /,
    ) -> tuple[RecallEstimate, ...] | None:
        for scope_id, _ in builds:
            validate_scope_id(scope_id)
        if self._token_estimator is None:
            return None
        # Queued accounting can outlive the request's scope lease. It needs no cached services or locks.
        estimator = RelationalRecallTokenEstimator(
            database=self.database,
            sources=self.repositories.sources,
            artifacts=self.repositories.artifacts,
            estimator=self._token_estimator,
            read_timeout_seconds=self._recall_token_read_timeout_seconds,
        )
        return await estimator.estimate(builds)

    async def _read_prompt_assignment(
        self, scope_id: str, connection: AsyncConnection | None = None
    ) -> PromptAssignment | None:
        async with self.database.connection(connection) as bound:
            try:
                artifact = await self.repositories.artifacts.latest(
                    bound, scope_id, PromptAssignment.family, _PROMPT_ASSIGNMENT_ID
                )
            except RepositoryNotFoundError:
                return None
        return cast(PromptAssignment, artifact)

    async def _write_prompt_assignment(
        self, scope_id: str, entry_id: str | None, expected_revision: int
    ) -> PromptAssignment | None:
        async with self.database.transaction() as connection:
            # Serialize an initial assignment too, before there is an Artifact head to lock.
            await connection.execute(
                update(SCOPES_TABLE).where(SCOPES_TABLE.c.scope_id == scope_id).values(version=SCOPES_TABLE.c.version)
            )
            current = await self._read_prompt_assignment(scope_id, connection)
            revision = 0 if current is None else current.revision
            if revision != expected_revision:
                raise PromptError("system_prompt_assignment_conflict")
            if entry_id == (None if current is None else current.content.entry_id):
                return current
            draft = RepositoryArtifactDraft(
                family=PromptAssignment.family, content=PromptAssignmentContent(entry_id=entry_id)
            )
            artifacts = self.repositories.artifacts
            if current is None:
                saved = await artifacts.create(connection, scope_id, _PROMPT_ASSIGNMENT_ID, draft)
            else:
                saved = await artifacts.revise(connection, scope_id, current, draft)
            return cast(PromptAssignment, saved)

    async def _prompt_heads(self, scope_id: str, keys: tuple[str, ...]) -> dict[str, Prompt]:
        statement = select(ARTIFACT_HEADS_TABLE).where(
            ARTIFACT_HEADS_TABLE.c.scope_id == scope_id,
            ARTIFACT_HEADS_TABLE.c.family == "prompt",
            ARTIFACT_HEADS_TABLE.c.artifact_id.in_(keys),
        )
        async with self.database.connection() as connection:
            rows = (await connection.execute(with_artifact_content(statement))).mappings().all()
            # A missing exact body has the same absent-head meaning as the scalar reader.
            values = await self.repositories.artifacts.decode_many(
                connection, scope_id, tuple(row for row in rows if row["content"] is not None)
            )
        return {value.artifact_id: cast(Prompt, value) for value in values}

    async def search_experience(
        self,
        scope_id: str,
        query: str,
        limit: int,
        /,
    ) -> tuple[ExperienceSearchHit, ...]:
        """Recall relevant approved Experience heads in one scope."""

        return (await self.search_experience_outcome(scope_id, query, limit)).hits

    async def search_experience_outcome(
        self,
        scope_id: str,
        query: str,
        limit: int,
        /,
        *,
        admission: AdmissionFloor | None = None,
    ) -> ExperienceSearchOutcome:
        """Recall Experience heads and include internal admission accounting.

        The outcome carries the admission counts alongside the hits so the recall gate can
        report retrieved-versus-admitted without a second pass.
        """

        if limit < 1:
            raise ValueError("Experience search limit must be positive")  # noqa: TRY003
        scope = validate_scope_id(scope_id)
        async with self.database.transaction() as connection:
            rows = await self.experience_index.search(
                connection, scope, "experience", query, limit, admission=admission
            )
            return experience_search_hits(rows, query, limit, scope, admission=admission)

    async def get_topic_memory(
        self,
        scope_id: str,
        artifact_ref: ArtifactRef,
        /,
    ) -> PublishedTopicMemory:
        """Return one exact published Topic Revision in a single scope."""

        scope = validate_scope_id(scope_id)
        async with self.database.transaction() as connection:
            try:
                return await self.repositories.topic_memories.get_exact(connection, scope, artifact_ref)
            except RepositoryNotFoundError as error:
                raise ArtifactNotFoundError(artifact_ref) from error

    async def request_topic_memory_flush(self, scope_id: str, /) -> bool:
        """Persist one flush generation and return only after its transaction commits."""

        scope = validate_scope_id(scope_id)
        async with self.database.transaction() as connection:
            pending = await self.repositories.processing_pending.request_flush(
                connection,
                scope,
                TOPIC_MEMORY_SOURCE_WINDOW_BINDING,
            )
            if pending is not None:
                await ArtifactProcessingIntentRepository().request(
                    connection, scope, TOPIC_MEMORY_SOURCE_WINDOW_BINDING
                )
            # Match the worker's head, intent, Scope order. A pause rolls back both requests.
            await require_processing_enabled(connection, scope, for_update=True)
        return pending is not None

    async def browse_topic_memories(
        self,
        scope_id: str,
        /,
        *,
        limit: int,
        after: TopicMemoryBrowseCursor | None = None,
    ) -> tuple[TopicMemoryCurrentItem, ...]:
        """Browse only current complete Topic heads with a stable keyset boundary."""

        scope = validate_scope_id(scope_id)
        async with self.database.transaction() as connection:
            return await self.repositories.topic_memories.browse_current(
                connection,
                scope,
                limit=limit,
                after=after,
            )

    async def search_topic_memories(
        self,
        scope_id: str,
        query: str,
        /,
        *,
        limit: int,
        mode: TopicMemorySearchMode = "auto",
        query_vector: tuple[float, ...] | None = None,
        embedding_profile: EmbeddingProfile | None = None,
        admission: AdmissionFloor | None = None,
        query_embedding: MemoryQueryEmbedding | None = None,
        artifact_request: TopicArtifactSearchRequest | None = None,
        execution_context: ArtifactSearchExecutionContext | None = None,
    ) -> TopicMemorySearchResult:
        """Search current active Topic projections in this deployment."""

        if query_embedding is not None:
            query_vector = query_embedding.query_vector
            embedding_profile = query_embedding.embedding_profile
        from .vector_readiness import VectorNotReadyError

        pending = self.vector_readiness.snapshot.topic_memory.pending
        requested_mode = mode if artifact_request is None else artifact_request.mode
        if pending and requested_mode in {"vector", "hybrid"}:
            raise VectorNotReadyError("topic-memory")
        if pending:
            mode, query_vector, embedding_profile, query_embedding = "fts", None, None, None
            if artifact_request is not None:
                artifact_request = artifact_request.model_copy(update={"mode": "text"})
        scope = validate_scope_id(scope_id)
        access = None if execution_context is None else execution_context.access
        if execution_context is not None and access is None and not execution_context.trusted_local:
            from powercontext.builtin.authz import AccessDeniedError

            raise AccessDeniedError
        audit = nullcontext() if access is None else access.defer_decision_audit()
        async with audit, self.database.transaction(consistent_snapshot=True) as connection:
            if execution_context is not None and access is not None:
                # Establish the data snapshot before a remote PDP can suspend.
                # Local providers then read their policy through this same connection.
                await connection.execute(
                    select(ARTIFACT_HEADS_TABLE.c.revision)
                    .where(
                        ARTIFACT_HEADS_TABLE.c.scope_id == scope, ARTIFACT_HEADS_TABLE.c.family == TopicMemory.family
                    )
                    .limit(1)
                )
                await access.require_scope_read(
                    execution_context.principal,
                    scope,
                    connection=connection,
                    context=execution_context.audit,
                )
            return await self.repositories.topic_memories.search(
                connection,
                scope,
                query,
                limit=limit,
                mode=mode,
                query_vector=query_vector,
                embedding_profile=embedding_profile,
                admission=admission,
                **({} if artifact_request is None else {"artifact_request": artifact_request}),
            )

    async def search_skills(
        self,
        scope_id: str,
        query: str,
        limit: int,
        /,
    ) -> tuple[SkillSearchHit, ...]:
        """Recall relevant active managed Skill heads in one scope."""

        if limit < 1:
            raise ValueError("Skill search limit must be positive")  # noqa: TRY003
        scope = validate_scope_id(scope_id)
        async with self.database.transaction() as connection:
            rows = await self.experience_index.search(connection, scope, "skill", query, limit)
            return skill_search_hits(rows, query, limit)

    async def get_skill_governance(
        self,
        scope_id: str,
        artifact_id: str,
        /,
    ) -> ArtifactGovernance:
        scope = validate_scope_id(scope_id)
        async with self.database.transaction() as connection:
            return await self.repositories.governance.get(connection, scope, Skill.family, artifact_id)

    async def get_skill_origins(self, scope_id: str, skills: tuple[Skill, ...], /) -> tuple[SkillOrigin, ...]:
        """Project exact external takeover evidence through later Skill revisions."""

        scope = validate_scope_id(scope_id)
        async with self.database.transaction() as connection:
            origins: list[SkillOrigin] = []
            for skill in skills:
                origins.append(
                    await self._skill_origin(
                        connection,
                        scope,
                        skill,
                        visited={_artifact_identity(skill.as_ref())},
                    )
                )
            return tuple(origins)

    async def _skill_origin(
        self,
        connection: AsyncConnection,
        scope_id: str,
        skill: Skill,
        *,
        visited: set[tuple[str, str, int]],
    ) -> SkillOrigin:
        for source_ref in skill.lineage.sources:
            if source_ref.source_type != EXTERNAL_SKILL_SNAPSHOT_SOURCE_ADAPTER.name:
                continue
            stored = await self.repositories.sources.get(connection, scope_id, source_ref)
            if isinstance(stored.value, ExternalSkillSnapshotSource):
                kind = (
                    SkillOriginKind.EXTERNAL_IMPORT
                    if stored.value.mode is ExternalSkillImportMode.IMPORT
                    else SkillOriginKind.EXTERNAL_FORK
                )
                return SkillOrigin(kind=kind, registration=stored.value.snapshot.registration, source=source_ref)

        for artifact_ref in skill.lineage.artifacts:
            identity = _artifact_identity(artifact_ref)
            if artifact_ref.family != Skill.family or identity in visited:
                continue
            visited.add(identity)
            upstream = await self.repositories.artifacts.get(connection, scope_id, artifact_ref)
            if isinstance(upstream, Skill):
                origin = await self._skill_origin(connection, scope_id, upstream, visited=visited)
                if origin.kind is not SkillOriginKind.POWERCONTEXT:
                    return origin
        return SkillOrigin(kind=SkillOriginKind.POWERCONTEXT)

    async def update_skill_lifecycle(
        self,
        scope_id: str,
        artifact_id: str,
        expected_generation: int,
        lifecycle_state: ArtifactLifecycleState,
        replacement_artifact_id: str | None,
        /,
    ) -> ArtifactGovernance:
        scope = validate_scope_id(scope_id)
        async with self.database.transaction() as connection:
            return await self.repositories.governance.transition(
                connection,
                scope,
                Skill.family,
                artifact_id,
                expected_generation,
                lifecycle_state,
                replacement_artifact_id,
            )

    async def skill_package(
        self,
        scope_id: str,
        artifact: ArtifactRef,
        /,
    ) -> SkillPackageSnapshot:
        """Resolve and verify the exact package owned by an approved Skill Revision."""

        scope = validate_scope_id(scope_id)
        async with self.database.transaction() as connection:
            value = await self.repositories.artifacts.get(connection, scope, artifact)
            if not isinstance(value, Skill) or value.content.package is None:
                raise ValueError("the Skill Revision is not package-backed")  # noqa: TRY003
            return await self.repositories.skill_packages.get(connection, scope, value.content.package)

    async def package_snapshot(
        self,
        scope_id: str,
        package: SkillPackageRef,
        /,
    ) -> SkillPackageSnapshot:
        """Resolve one exact package reference for inert Review inspection."""

        scope = validate_scope_id(scope_id)
        async with self.database.transaction() as connection:
            return await self.repositories.skill_packages.get(connection, scope, package)

    async def upload_skill_package(
        self,
        scope_id: str,
        archive_bytes: bytes,
        reason: str | None,
        target: ArtifactRef | None,
        /,
        *,
        on_commit: CandidateCommitHook | None = None,
    ) -> Candidate[SkillContent]:
        """Canonicalize an explicit upload and create a pending exact-import Candidate."""

        scope = validate_scope_id(scope_id)
        package = await asyncio.to_thread(capture_skill_archive, archive_bytes)
        source = await SKILL_PACKAGE_UPLOAD_SOURCE_ADAPTER.resolve(
            SkillPackageUploadCapture(
                package=package.reference,
                name=package.metadata.name,
                description=package.metadata.description,
            )
        )
        async with self.database.transaction() as connection:
            await self.repositories.skill_packages.add(connection, scope, package)
            stored = await self.repositories.sources.add(connection, scope, source)
            artifacts = () if target is None else (target,)
            return (
                await self
                ._services_for(scope)
                .review(connection)
                .propose_skill(
                    package.as_skill_content(),
                    sources=(stored.ref,),
                    artifacts=artifacts,
                    target=target,
                    reason=reason,
                    on_commit=on_commit,
                )
            )

    async def record_skill_usage(
        self,
        scope_id: str,
        observation: SkillUsageCapture,
        /,
    ) -> SourceReceipt:
        """Validate and capture one exact, bounded Skill usage observation."""

        scope = validate_scope_id(scope_id)
        source = await SKILL_USAGE_SOURCE_ADAPTER.resolve(observation)
        async with self.database.transaction() as connection:
            value = await self.repositories.artifacts.get(connection, scope, observation.skill_ref)
            if not isinstance(value, Skill) or value.content.package is None:
                raise ValueError("usage must reference a package-backed Skill Revision")  # noqa: TRY003
            expected_digest = f"sha256:{value.content.package.tree_digest}"
            if observation.package_digest != expected_digest:
                raise ValueError("usage package digest does not match the Skill Revision")  # noqa: TRY003
            if observation.task_source is not None:
                await self.repositories.sources.get(connection, scope, observation.task_source)
            stored = await self.repositories.sources.add(connection, scope, source)
            return SourceReceipt(source_ref=stored.ref, sequence=stored.journal_position)

    def external_skills(self, scope_id: str, /) -> ExternalSkillRegistryService:
        """Return the host-local external Skill Registry bound to one scope."""

        if self._external_skill_provider is None:
            raise ExternalSkillRegistryUnavailableError
        return ExternalSkillRegistryService(
            database=self.database,
            scope_id=validate_scope_id(scope_id),
            repository=self.repositories.external_skills,
            provider=self._external_skill_provider,
        )

    def skill_publications(
        self,
        scope_id: str,
        target_id: str,
        artifact_id: str,
        /,
    ) -> ManagedSkillPublicationService:
        """Return safe package publication operations serialized for one target binding."""

        scope = validate_scope_id(scope_id)
        state = self._state_for(scope)
        return ManagedSkillPublicationService(
            database=self.database,
            scope_id=scope,
            artifacts=self.repositories.artifacts,
            governance=self.repositories.governance,
            packages=self.repositories.skill_packages,
            publications=self.repositories.skill_publications,
            lock=state.skill_publication_locks.setdefault((target_id, artifact_id), asyncio.Lock()),
        )

    def remote_skill_distribution(self) -> RemoteSkillDistributionService:
        """Return credential-bound remote target desired-state operations."""

        return RemoteSkillDistributionService(
            database=self.database,
            targets=self.repositories.agent_skill_targets,
            artifacts=self.repositories.artifacts,
            governance=self.repositories.governance,
            packages=self.repositories.skill_packages,
            publications=self.repositories.skill_publications,
        )

    async def import_external_skill(
        self,
        scope_id: str,
        external_skill_id: str,
        fingerprint: str,
        mode: ExternalSkillImportMode,
        reason: str | None,
        /,
        *,
        on_commit: CandidateCommitHook | None = None,
        scope_lock: Callable[[], AbstractAsyncContextManager[None]] | None = None,
    ) -> GeneratedCandidateResult:
        """Snapshot an exact package, preserving import bytes or using LLM only for a fork."""

        if mode is ExternalSkillImportMode.FORK and self._skill_generator is None:
            raise GenerationCapabilityUnavailableError(Skill.family)
        scope_lock = nullcontext if scope_lock is None else scope_lock
        scope = validate_scope_id(scope_id)
        capture = await self.external_skills(scope).snapshot(external_skill_id, fingerprint)
        source = await EXTERNAL_SKILL_SNAPSHOT_SOURCE_ADAPTER.resolve(
            ExternalSkillSnapshotCapture(snapshot=capture.as_source_snapshot(), mode=mode)
        )
        async with scope_lock(), self.database.transaction() as connection:
            await self.repositories.skill_packages.add(connection, scope, capture.package)
            stored, created = await self.repositories.sources.add_with_status(connection, scope, source)
            if created:
                await self.repositories.processing_pending.note_source(
                    connection,
                    scope,
                    TOPIC_MEMORY_SOURCE_WINDOW_BINDING,
                    stored.journal_position,
                )
            if mode is ExternalSkillImportMode.IMPORT:
                candidate = (
                    await self
                    ._services_for(scope)
                    .review(connection)
                    .propose_skill(
                        capture.package.as_skill_content(),
                        sources=(stored.ref,),
                        artifacts=(),
                        target=None,
                        reason=reason,
                        on_commit=on_commit,
                    )
                )
                return GeneratedCandidateResult(candidate=candidate)
        return await self.generation(scope).skill(
            origin=SkillGenerationOrigin.SOURCE,
            sources=(stored.ref,),
            artifacts=(),
            target=None,
            reason=reason,
            on_commit=on_commit,
            commit_lock=scope_lock(),
        )

    async def handoff_scope_ids(self) -> tuple[str, ...]:
        """Return scopes with a committed Handoff head, in deterministic order."""

        async with self.database.transaction() as connection:
            values = (
                await connection.execute(
                    select(ARTIFACT_HEADS_TABLE.c.scope_id)
                    .where(ARTIFACT_HEADS_TABLE.c.family == Handoff.family)
                    .distinct()
                    .order_by(ARTIFACT_HEADS_TABLE.c.scope_id)
                )
            ).scalars()
            return tuple(str(value) for value in values)

    async def rebuild_portable_projections(self, scope_ids: tuple[str, ...], /) -> None:
        """Rebuild target-local search projections after a logical restore."""

        from powercontext.builtin.runtime.atomic_memory_rebuild import rebuild_atomic_memory_evidence

        for scope_id in scope_ids:
            async with self.database.transaction() as connection:
                await self.atomic_memory_index.initialize(connection)
                await connection.execute(
                    self.atomic_memory_index.table.delete().where(self.atomic_memory_index.table.c.scope_id == scope_id)
                )
            after = ""
            rebuilt = 0
            while True:
                async with self.database.transaction() as connection:
                    heads = ARTIFACT_HEADS_TABLE
                    statement = with_artifact_content(
                        select(heads)
                        .where(
                            heads.c.scope_id == scope_id,
                            heads.c.family == AtomicMemory.family,
                            heads.c.lifecycle_state == "active",
                            heads.c.merged_into_id.is_(None),
                            heads.c.artifact_id > after,
                        )
                        .order_by(heads.c.artifact_id)
                        .limit(100),
                        heads,
                    )
                    rows = (await connection.execute(statement)).mappings().all()
                    records = await self.atomic_memory.service.read_many(connection, scope_id, rows)
                if not records:
                    break
                for record in records:
                    prepared = await self.atomic_memory.publisher.prepare(record.artifact.content)
                    async with self.database.transaction() as connection:
                        await self.atomic_memory.publisher.publish(connection, scope_id, record, prepared)
                    rebuilt += 1
                after = records[-1].artifact.artifact_id
            async with self.database.transaction() as connection:
                projected = int(
                    await connection.scalar(
                        select(func.count())
                        .select_from(self.atomic_memory_index.table)
                        .where(self.atomic_memory_index.table.c.scope_id == scope_id)
                    )
                    or 0
                )
                if projected != rebuilt:
                    raise RuntimeError("restored Atomic Memory projection is incomplete")  # noqa: TRY003
                await rebuild_atomic_memory_evidence(
                    connection, self.atomic_memory_index, sources=self.repositories.sources, scope_id=scope_id
                )
                topic_heads = tuple(
                    (
                        await connection.execute(
                            select(ARTIFACT_HEADS_TABLE.c.artifact_id, ARTIFACT_HEADS_TABLE.c.revision)
                            .where(
                                ARTIFACT_HEADS_TABLE.c.scope_id == scope_id,
                                ARTIFACT_HEADS_TABLE.c.family == TopicMemory.family,
                            )
                            .order_by(ARTIFACT_HEADS_TABLE.c.artifact_id)
                        )
                    ).all()
                )
            for artifact_id, revision in topic_heads:
                ref = ArtifactRef(
                    family=TopicMemory.family,
                    artifact_id=str(artifact_id),
                    revision=int(revision),
                )
                async with self.database.transaction() as connection:
                    topic = await self.repositories.artifacts.get(connection, scope_id, ref)
                if not isinstance(topic, TopicMemory):
                    raise TypeError("restored Topic Memory decoded to the wrong Artifact type")  # noqa: TRY003
                projection = await self._topic_memory_writer.prepare(topic.content, usage_scope_id=scope_id)
                async with self.database.transaction() as connection:
                    await self.repositories.topic_memories.rebuild_current(connection, scope_id, topic, projection)
        async with self.database.transaction() as connection:
            await self.topic_memory_index.validate_current(connection, scope_ids=scope_ids)
        async with self.database.transaction() as connection:
            await self.experience_index.rebuild(connection)
            if self.experience_index.families:
                missing = await connection.scalar(
                    select(ARTIFACT_HEADS_TABLE.c.artifact_id)
                    .where(
                        ARTIFACT_HEADS_TABLE.c.scope_id.in_(scope_ids),
                        ARTIFACT_HEADS_TABLE.c.family.in_(tuple(self.experience_index.families)),
                        ARTIFACT_HEADS_TABLE.c.searchable_text.is_(None),
                    )
                    .limit(1)
                )
                if missing is not None:
                    message = "restored approved Artifact projection is incomplete"
                    raise RuntimeError(message)

    async def commit_handoff(self, scope_id: str, prepared, *, on_commit) -> Handoff:
        return await self._services_for(scope_id).handoff(on_commit=on_commit).commit(prepared)

    async def _authorize_atomic_tag_write(self, connection, scope_id: str, artifact_id: str, context=None) -> None:
        await self.atomic_memory.security.authorize(
            connection,
            scope_id,
            context,
            "write",
            ArtifactRef(family="atomic-memory", artifact_id=artifact_id, revision=1),
        )

    async def process_memory(
        self,
        scope_id: str,
        limit: int,
        /,
        *,
        processing: ScopeInvocation | None = None,
        atomic_context: ArtifactSearchExecutionContext | None = None,
    ) -> MemoryFlushResult:
        services = self._services_for(scope_id)
        return await _RelationalTriggers(
            services=services,
            lock=self._state_for(services.scope_id).scope_locks.setdefault("activation", asyncio.Lock()),
            tracing=self._tracing,
        ).flush(
            limit=limit,
            processing=processing,
            atomic_context=atomic_context,
        )

    async def incubate_experience(
        self,
        scope_id: str,
        limit: int,
        /,
        *,
        processing: ScopeInvocation | None = None,
        on_commit: ExperienceCommitHook | None = None,
        automatic_approval: bool | None = None,
        approval_security: WorkerSecurity | None = None,
        commit_lock: AbstractAsyncContextManager[None] | None = None,
    ) -> ExperienceIncubationResult:
        """Process one independent Task Outcome Source window for Review."""

        services = self._services_for(scope_id)
        if automatic_approval is not None:
            services = replace(
                services, auto_approve_experience=automatic_approval, approval_security=approval_security
            )
        if services.experience_pipeline is None:
            raise RuntimeError("Experience incubation pipeline is not configured")  # noqa: TRY003
        return await _RelationalExperienceIncubator(
            services=services,
            independent_cursors=self.source_independent_cursors,
            lock=self._state_for(services.scope_id).scope_locks.setdefault("experience", asyncio.Lock()),
        ).flush(limit=limit, processing=processing, on_commit=on_commit, commit_lock=commit_lock)

    async def get(
        self,
        scope_id: str,
        /,
    ) -> PowerContext[BuiltinSources, BuiltinArtifacts, BuiltinTriggers]:
        """Return the first cached composition until its scope is evicted."""

        scope = validate_scope_id(scope_id)
        state = self._state_for(scope)
        if state.context is not None:
            return state.context

        services = self._services_for(scope)
        sources_backend, source_catalog = services.sources()
        triggers: BuiltinTriggers = _RelationalTriggers(
            services=services,
            lock=state.scope_locks.setdefault("activation", asyncio.Lock()),
            tracing=self._tracing,
        )
        context: PowerContext[BuiltinSources, BuiltinArtifacts, BuiltinTriggers] = PowerContext(
            sources=BuiltinSources(
                catalog=source_catalog,
                store=sources_backend,
                journal=sources_backend,
            ),
            artifacts=BuiltinArtifacts(
                handoff=services.handoff(),
                handoff_artifact_id=self._handoff_artifact_id,
            ),
            triggers=triggers,
        )
        if state.context is None:
            state.context = context
        return state.context

    def _services_for(self, scope_id: str) -> _ScopedServices:
        scope = validate_scope_id(scope_id)
        return _ScopedServices(
            database=self.database,
            scope_id=scope,
            repositories=self.repositories,
            experience_index=self.experience_index,
            candidate_pipeline=self._candidate_pipeline,
            experience_pipeline=self._experience_pipeline,
            experience_generator=self._experience_generator,
            skill_generator=self._skill_generator,
            handoff_pipeline=self._handoff_pipeline,
            embedding_model=self._embedding_model,
            memory_reranker=self._memory_reranker,
            memory_rerank_candidate_limit=self._memory_rerank_candidate_limit,
            decision_model=self._decision_model,
            id_factory=self._id_factory,
            handoff_artifact_id=self._handoff_artifact_id,
            source_lock=self._state_for(scope).scope_locks.setdefault("source", asyncio.Lock()),
            prompts=self.prompts,
            generation_receipts=self._generation_receipts,
            token_estimator=self._token_estimator,
            source_registry=self.source_registry,
            topic_writer=self._topic_memory_writer,
            handoff_writer=self._handoff_writer,
            model_usage=self._model_usage,
            recall_accounting=self.recall_accounting,
            atomic_memory_processor=self.atomic_memory_processor,
            atomic_memory_service=self.atomic_memory.service,
            statistics_write_timeout_seconds=self._statistics_write_timeout_seconds,
            auto_approve_experience=scope_id in self.experience_auto_approve_scopes,
            auto_approve_skill=scope_id in self.skill_auto_approve_scopes,
            approval_security=self.approval_security,
        )


class _RelationalSources:
    def __init__(
        self,
        *,
        database: AsyncDatabase,
        scope_id: str,
        registry: SourceDefinitionRegistry,
        repository: SourceRepository,
        processing_pending: ArtifactProcessingPendingRepository,
        write_lock: asyncio.Lock,
        connection: AsyncConnection | None = None,
    ) -> None:
        self._database = database
        self._scope_id = scope_id
        self._registry = registry
        self._repository = repository
        self._processing_pending = processing_pending
        self._write_lock = write_lock
        self._bound_connection = connection

    async def add(self, source: Source, /) -> Source:
        async with self._write_lock:
            try:
                async with self._database.connection(self._bound_connection) as connection:
                    stored, created = await self._repository.add_with_status(connection, self._scope_id, source)
                    if created:
                        await self._processing_pending.note_source(
                            connection,
                            self._scope_id,
                            TOPIC_MEMORY_SOURCE_WINDOW_BINDING,
                            stored.journal_position,
                        )
                    return stored.value
            except StoredPayloadConflictError as error:
                raise SourceConflictError("identity", error.identity) from None

    async def get(self, source: Source, /) -> Source:
        ref = self._as_ref(source)
        try:
            async with self._database.connection(self._bound_connection) as connection:
                return (await self._repository.get(connection, self._scope_id, ref)).value
        except RepositoryNotFoundError:
            raise SourceNotFoundError(source) from None

    async def list(self) -> tuple[Source, ...]:
        async with self._database.connection(self._bound_connection) as connection:
            rows = await self._repository.list(connection, self._scope_id)
        return tuple(row.value for row in rows)

    async def position(self, source: Source, /) -> int:
        ref = self._as_ref(source)
        try:
            async with self._database.connection(self._bound_connection) as connection:
                return (await self._repository.get(connection, self._scope_id, ref)).journal_position
        except RepositoryNotFoundError:
            raise SourceNotFoundError(source) from None

    async def entry(self, ref: SourceRef, /) -> SourceJournalEntry | None:
        try:
            async with self._database.connection(self._bound_connection) as connection:
                row = await self._repository.get(connection, self._scope_id, ref)
        except RepositoryNotFoundError:
            return None
        return SourceJournalEntry(source_ref=row.ref, source=row.value, position=row.journal_position)

    async def entries(self) -> tuple[SourceJournalEntry, ...]:
        async with self._database.connection(self._bound_connection) as connection:
            rows = await self._repository.list(connection, self._scope_id)
        return tuple(
            SourceJournalEntry(
                source_ref=row.ref,
                source=row.value,
                position=row.journal_position,
            )
            for row in rows
        )

    def _as_ref(self, source: Source) -> SourceRef:
        if isinstance(source, SourceObservation):
            return SourceRef(source_type=source.source_type, source_id=source.name)
        definition = self._registry.definition_for_source(source)
        return SourceRef(source_type=definition.name, source_id=source.name)


class _RelationalTriggers:
    def __init__(
        self,
        *,
        services: _ScopedServices,
        lock: asyncio.Lock,
        tracing: RuntimeTracing | None = None,
    ) -> None:
        self._services = services
        self._lock = lock
        self._tracing = tracing
        self._handoff_trigger = HandoffTrigger()
        self._prompt_context = ScopedPrompts(services.prompts, services.scope_id)
        self._trigger = SourceWindowTrigger()

    async def activate_handoff(self, request: ActivateHandoff, /) -> HandoffActivation:
        async with self._lock:
            async with self._services.database.transaction() as connection:
                scope_version = await require_processing_enabled(connection, self._services.scope_id)
                try:
                    (source,) = await self._services.generation_sources().require_for_generation(
                        connection,
                        self._services.scope_id,
                        (request.boundary_source,),
                        allow_working_notes=True,
                    )
                except RepositoryNotFoundError:
                    raise HandoffEvidenceUnavailableError(
                        HandoffSourceCitation(source_ref=request.boundary_source)
                    ) from None
                require_source_eligible(request.boundary_source, source.value, allow_working_notes=True)
                state_row = await self._services.repositories.cursors.load(
                    connection,
                    self._services.scope_id,
                    HANDOFF_BOUNDARY_TRIGGER_NAME,
                )
                state = self._handoff_trigger.initial_state() if state_row is None else state_row.cursor
                transition = self._handoff_trigger.activate(
                    HandoffBoundary(
                        position=source.journal_position,
                        activation=request,
                    ),
                    state,
                )
            if not transition.actions:
                return HandoffActivation(
                    status="ignored",
                    boundary_source=request.boundary_source,
                    previous_position=state.sequence,
                    current_position=state.sequence,
                    draft=None,
                )

            action = transition.actions[0]
            draft = await self._services.handoff().prepare(action)
            async with self._services.database.transaction() as connection:
                inputs = tuple(c.source_ref for c in action.evidence if isinstance(c, HandoffSourceCitation))
                await check_processing_inputs(
                    connection,
                    self._services.scope_id,
                    self._services.repositories.sources,
                    (request.boundary_source, *inputs),
                    expected_version=scope_version,
                    for_update=True,
                )
                await self._services.repositories.cursors.save(
                    connection,
                    self._services.scope_id,
                    HANDOFF_BOUNDARY_TRIGGER_NAME,
                    transition.state,
                    expected_generation=None if state_row is None else state_row.generation,
                )
            return HandoffActivation(
                status="generated",
                boundary_source=request.boundary_source,
                previous_position=state.sequence,
                current_position=transition.state.sequence,
                draft=draft,
            )

    async def cursor(self) -> SourceCursor:
        async with self._services.database.transaction() as connection:
            state = await self._services.repositories.cursors.load(
                connection,
                self._services.scope_id,
                SOURCE_WINDOW_TRIGGER_NAME,
            )
        return self._trigger.initial_state() if state is None else SourceCursor(sequence=state.cursor.sequence)

    async def flush(
        self,
        *,
        limit: int,
        processing: ScopeInvocation | None = None,
        atomic_context: ArtifactSearchExecutionContext | None = None,
    ) -> MemoryFlushResult:
        async with self._lock:
            return await self._services.atomic_memory_processor.flush(
                self._services.scope_id,
                limit,
                processing=processing,
                context=atomic_context,
            )

    def _stage(
        self,
        name: str,
        *,
        attributes: Mapping[str, TraceAttribute],
    ) -> AbstractContextManager[RuntimeSpan | None]:
        """Open one optional Runtime tracing stage around relational work."""

        if self._tracing is None:
            return nullcontext(None)
        return self._tracing.stage(name, attributes=attributes)


class _RelationalExperienceIncubator:
    """Advance one independent Source cursor with atomic Candidate writes."""

    def __init__(
        self,
        *,
        services: _ScopedServices,
        independent_cursors: bool,
        lock: asyncio.Lock,
    ) -> None:
        self._services = services
        self._independent_cursors = independent_cursors
        self._prompt_context = ScopedPrompts(services.prompts, services.scope_id)
        self._lock = lock
        self._trigger = SourceWindowTrigger()

    @prompt_operation("experience.incubate")
    async def flush(  # noqa: C901
        self,
        *,
        limit: int,
        processing: ScopeInvocation | None = None,
        on_commit: ExperienceCommitHook | None = None,
        commit_lock: AbstractAsyncContextManager[None] | None = None,
    ) -> ExperienceIncubationResult:
        limit = min(limit, MAX_EXPERIENCE_INCUBATION_SOURCES)
        commit_lock = nullcontext() if commit_lock is None else commit_lock
        scope_id = self._services.scope_id
        source_repo = self._services.repositories.sources
        cursors = self._services.repositories.cursors
        binding = EXPERIENCE_INCUBATION_CURSOR_NAME
        async with self._lock:
            async with self._services.database.transaction() as connection:
                if processing is not None:
                    await processing.start(connection)
                version = await require_processing_enabled(connection, scope_id)
                stored = await cursors.load(connection, scope_id, binding)
                state = self._trigger.initial_state() if stored is None else stored.cursor
                generation = None if stored is None else stored.generation
                high = await source_repo.journal_position(connection, scope_id)
                window = await cursors.select_window(
                    connection,
                    scope_id,
                    state,
                    sources=source_repo,
                    binding_name=binding,
                    head=high,
                    limit=limit,
                    enabled=self._independent_cursors,
                    mode="manual" if processing is None else "worker",
                )
                if window is None:
                    next_state = self._trigger.activate(SourceHighWatermark(sequence=high, limit=limit), state).state
                    through = next_state.sequence
                    rows = (
                        await self._services.generation_sources().list_window_for_generation(
                            connection, scope_id, after=state.sequence, through=through
                        )
                        if through > state.sequence
                        else ()
                    )
                elif window.positions:
                    selected = await window.read(connection, scope_id, source_repo)
                    rows = tuple(row for row in selected if is_generation_eligible(row.value))
                    through = window.positions[-1]
                    next_state = window.consume()
                else:
                    rows = ()
                    through = state.sequence
                    next_state = window.cursor

                context = ()
                if rows and type(self._services.experience_pipeline) is not LLMExperienceCandidatePipeline:
                    expanded = await source_repo.with_predecessors(
                        connection, scope_id, rows, through=through, limit=limit
                    )
                    context = expanded[len(rows) :]
                if next_state == state:
                    if processing is not None:
                        await processing.complete(connection, remaining_work=state.sequence < high, cursor=state)
                    return self._result(state, state, high)

            plans = ()
            input_refs = ()
            if rows:
                try:
                    consumed, input_refs, plans = await _incubate_prefix(self._services, rows, context, version)
                except (InferenceBudgetExceededError, InferenceTimeoutError, InvalidInferenceOutputError) as error:
                    retry = origin_retry(error)
                    if window is not None and retry is not None:
                        async with commit_lock, self._services.database.transaction() as connection:
                            await self._guard_commit(connection, processing, version, ())
                            deferred = await window.defer(connection, error, shrink=retry == "shrink")
                            await cursors.save(connection, scope_id, binding, deferred, expected_generation=generation)
                            if processing is not None:
                                await processing.complete(connection, remaining_work=True, cursor=deferred)
                    raise
                if len(consumed) < len(rows):
                    # Stop before the first deferred input, settling any earlier tombstones.
                    first_deferred = rows[len(consumed)].journal_position
                    next_state = (
                        SourceCursor(sequence=first_deferred - 1)
                        if window is None
                        else window.consume(window.positions.index(first_deferred))
                    )
                rows = consumed

            candidates: tuple[Candidate[ExperienceContent], ...] = ()
            async with commit_lock, self._services.database.transaction() as connection:
                await self._guard_commit(connection, processing, version, input_refs)
                if rows:
                    candidates = await self._propose(connection, rows, input_refs, plans)
                await cursors.save(connection, scope_id, binding, next_state, expected_generation=generation)
                if rows and on_commit is not None:
                    await on_commit(connection, candidates)
                if self._services.auto_approve_experience:
                    for candidate in candidates:
                        await self._services.approve_generated(connection, candidate)
                if processing is not None:
                    await processing.complete(connection, remaining_work=next_state.sequence < high, cursor=next_state)
            return self._result(state, next_state, high, len(rows), tuple(c.candidate_id for c in candidates))

    async def _guard_commit(
        self, connection: AsyncConnection, processing: ScopeInvocation | None, version: int, refs: tuple[SourceRef, ...]
    ) -> None:
        # Lock the exact model inputs, then the intent, then the receiving Scope.
        scope_id = self._services.scope_id
        sources = self._services.repositories.sources
        if refs and not await sources.check_inputs(connection, scope_id, refs, for_update=True):
            raise InvalidRuntimeRequestError("source_input_unavailable")
        if processing is not None:
            await processing.guard(connection)
        await require_processing_enabled(connection, scope_id, expected_version=version, for_update=True)

    async def _propose(
        self,
        connection: AsyncConnection,
        rows: tuple[StoredSource, ...],
        input_refs: tuple[SourceRef, ...],
        plans: tuple[ExperienceCandidateInput, ...],
    ) -> tuple[Candidate[ExperienceContent], ...]:
        selection = current_prompt("experience.incubate")
        prompt_refs = () if selection is None or selection.artifact is None else (selection.artifact,)
        review = self._services.review(connection)
        generated = await review.propose_experience_batch(plans, artifacts=prompt_refs)
        await self._services.repositories.candidates.bind_inputs(
            connection, self._services.scope_id, generated, self._services.repositories.sources, input_refs
        )
        candidates = list(generated)
        for proposal in await self._services.recurrence_ledger().record_window(connection, rows):
            target_content = await self._services.repositories.artifacts.get(
                connection, self._services.scope_id, proposal.target
            )
            candidate = await review.propose_experience(
                proposal.proposal,
                sources=proposal.sources,
                artifacts=(target_content.as_ref(),),
                target=proposal.target,
                reason=proposal.reason,
            )
            candidates.append(candidate)
        return tuple(candidates)

    @staticmethod
    def _result(
        state: SourceCursor,
        next_state: SourceCursor,
        high: int,
        count: int = 0,
        candidate_ids: tuple[str, ...] = (),
    ) -> ExperienceIncubationResult:
        result = ExperienceIncubationResult(
            previous_cursor=state.sequence,
            current_cursor=next_state.sequence,
            high_watermark=high,
            source_count=count,
            candidate_count=len(candidate_ids),
            candidate_ids=candidate_ids,
        )
        result._settled = next_state.processed_count > state.processed_count
        return result


async def _incubate_prefix(
    services: _ScopedServices,
    rows: tuple[StoredSource, ...],
    context: tuple[StoredSource, ...],
    version: int,
) -> tuple[tuple[StoredSource, ...], tuple[SourceRef, ...], tuple[ExperienceCandidateInput, ...]]:
    """Guard each attempt and return its consumed journal prefix separately from its model inputs.

    On a pre-dispatch budget rejection, drop optional predecessors before halving
    the journal window. A single oversized Task Outcome must still fail.
    """
    pipeline = services.experience_pipeline
    if pipeline is None:
        raise RuntimeError("Experience incubation pipeline is not configured")  # noqa: TRY003
    while True:
        # Only the built-in pipeline projects its input down to Task Outcomes.
        model_rows = rows + context
        if type(pipeline) is LLMExperienceCandidatePipeline:
            model_rows = tuple(
                row
                for row in rows
                if isinstance(row.value, ContentSource) and row.value.metadata.get("kind") == TASK_OUTCOME_SOURCE_KIND
            )
        input_refs = tuple(row.ref for row in model_rows)
        try:
            async with guard_generation(
                services.database, services.scope_id, services.repositories.sources, input_refs, version
            ):
                plans = await pipeline.incubate(tuple(row.value for row in model_rows))
        except InferenceBudgetExceededError as error:
            if (
                (len(rows) == 1 and not context)
                or error.requests_sent
                or error.decision.phase not in {"selection", "initial_dispatch"}
                or error.decision.dimension not in {"input_tokens", "context_tokens", "input_bytes"}
            ):
                raise
            if context:
                context = ()
            else:
                rows = rows[: len(rows) // 2]
        else:
            _validate_experience_plans(plans, model_rows)
            return rows, input_refs, plans


def _validate_experience_plans(
    plans: tuple[ExperienceCandidateInput, ...],
    rows: tuple[StoredSource, ...],
) -> None:
    available = {(row.ref.source_type, row.ref.source_id) for row in rows}
    if any((source.source_type, source.source_id) not in available for plan in plans for source in plan.sources):
        raise attach_diagnostics(
            InvalidInferenceOutputError(
                "experience-incubate",
                "pipeline cited a Source outside the current incubation window",
            ),
            ProcessingDiagnostics(
                stage=ProcessingStage.BUSINESS_VALIDATION,
                reason=ProcessingFailureReason.INVALID_OUTPUT,
                input_item_count=len(rows),
                failure_location="experience-incubate-evidence",
            ),
        )


def _scoped_id_factory(delegate: IdFactory | None) -> IdFactory:
    def new_id(kind: str) -> str:
        if delegate is not None:
            return delegate(kind)
        prefixes = {
            "candidate": "cand",
            "entry": "mem_ent",
            "experience": "exp",
            "skill": "skill",
            "version": "mem_ver",
        }
        return f"{prefixes[kind]}_{uuid4().hex}"

    return new_id
