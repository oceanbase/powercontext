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


"""Bounded Profile generation with policy, cursor and head compare-and-swap."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager, nullcontext
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Protocol, cast
from uuid import uuid4

from pydantic import BaseModel
from sqlalchemy import bindparam, func, select
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncConnection
from typing_extensions import override

from powercontext.builtin.artifacts.generation import (
    MAX_GENERATION_EVIDENCE,
    SHARED_CONTEXT_TOKENS,
    SharedSourceGuide,
    SourceGuide,
    has_explicit_time,
    recorded_before,
    shared_context_options,
    source_chronology,
)
from powercontext.builtin.artifacts.profile.models import (
    PROFILE_ARTIFACT_ID,
    PROFILE_SOURCE_WINDOW_BINDING,
    Profile,
    ProfileActivationMode,
    ProfileCandidateProposal,
    ProfileContent,
    ProfileDraft,
    ProfileFlushResult,
    ProfileGeneration,
    ProfilePolicy,
    SourceWindow,
    normalize_profile_markdown,
)
from powercontext.builtin.inference.errors import (
    InferenceBudgetExceededError,
    InferenceTimeoutError,
    InvalidInferenceOutputError,
)
from powercontext.builtin.inference.tokens import character_token_estimator
from powercontext.builtin.persistence.artifacts import ArtifactRepository, with_artifact_content
from powercontext.builtin.persistence.candidates import CandidateRepository
from powercontext.builtin.persistence.cursors import SourceCursorRepository
from powercontext.builtin.persistence.database import SELECTION_BATCH_SIZE, AsyncDatabase, is_transaction_contention
from powercontext.builtin.persistence.errors import GenerationConflictError, RepositoryNotFoundError
from powercontext.builtin.persistence.generation_sources import guard_generation, require_processing_enabled
from powercontext.builtin.persistence.processing_intents import ArtifactProcessingIntentRepository
from powercontext.builtin.persistence.profile import ProfilePolicyRepository
from powercontext.builtin.persistence.sources import SourceRepository, StoredSource
from powercontext.builtin.persistence.tables import (
    ARTIFACT_HEADS_TABLE,
    ARTIFACT_LINEAGE_ARTIFACTS_TABLE,
    ARTIFACT_LINEAGE_SOURCES_TABLE,
    PROFILE_POLICIES_TABLE,
    SCOPES_TABLE,
)
from powercontext.builtin.processing_diagnostics import (
    ProcessingDiagnostics,
    ProcessingFailureReason,
    ProcessingStage,
    attach_diagnostics,
    observe_processing_failure,
)
from powercontext.builtin.records import BaseValueConflictError, BaseValueNotFoundError
from powercontext.builtin.runtime.errors import InvalidRuntimeRequestError
from powercontext.builtin.scope.errors import ScopeNotFoundError
from powercontext.builtin.scope.repository import ScopeRepository
from powercontext.builtin.source_eligibility import is_generation_eligible
from powercontext.builtin.sources import SourceCursor
from powercontext.builtin.sources.content import ContentSource
from powercontext.builtin.sources.origin_cursor import origin_retry
from powercontext.errors import RevisionConflictError

if TYPE_CHECKING:
    from powercontext.builtin.artifacts.prompt.service import PromptService
    from powercontext.builtin.runtime.processing_execution import ScopeInvocation


class ProfileGenerationInput(BaseModel):
    previous_content: str | None
    sources: tuple[str, ...]
    shared_sources: SourceGuide = None


class ProfileGenerationOutput(BaseModel):
    content: str | None = None


class ProfileGenerator(Protocol):
    async def generate(self, value: ProfileGenerationInput, /) -> str | None: ...


class _ProfileSourceGuide(SharedSourceGuide, frozen=True):
    @property
    @override
    def rules(self) -> str:
        return super().rules + (
            " Assess claims independently. Keep explicit personal attributes, including current possessions."
            " Keep clearly established ownership even if it is the only personal fact. A mention or possessive"
            " wording alone does not establish ownership. Omit an item's temporary location."
            " Skip individual tasks and project updates. Never infer occupation, skills or preferences from them."
        )


def _profile_prompt_refs():
    # Import locally because Prompt Definitions import the Profile generation contract.
    from powercontext.builtin.artifacts.prompt.service import current_prompt

    selection = current_prompt("profile.generate")
    return () if selection is None or selection.artifact is None else (selection.artifact,)


async def _generate_within_budget(
    generator: ProfileGenerator,
    window: tuple[Any, ...],
    previous_content: str | None,
    prepare: Callable[[tuple[Any, ...], int, bool, bool], Awaitable[tuple[Any, ...]]] | None = None,
    *,
    previous_shared: tuple[StoredSource, ...] = (),
    fully_shared: bool = False,
) -> tuple[tuple[Any, ...], int, str | None]:
    """Generate from as much of the window as the configured budget admits.

    A rejected request halves the window and retries, so the run keeps the Profile it
    already has and leaves the remaining Sources unconsumed. A single Source that
    does not fit on its own is still rejected instead of being silently skipped.
    """

    timeout = getattr(generator, "timeout_seconds", None)
    deadline = asyncio.timeout(timeout)
    try:
        async with deadline:
            return await _generate_profile_prefix(
                generator, window, previous_content, prepare, previous_shared, fully_shared
            )
    except TimeoutError as error:
        if not deadline.expired():
            raise
        raise InferenceTimeoutError("profile.generate", timeout or 0) from error


def _profile_guide(
    inputs: tuple[StoredSource, ...],
    previous: tuple[StoredSource, ...],
    primary_count: int,
    previous_content: str | None,
    fully_shared: bool,
) -> SharedSourceGuide | None:
    shared = {item.ref.source_id: source_chronology(item) for item in inputs if item.origin_ref is not None}
    if not shared:
        return None
    history = tuple(source_chronology(row) for row in previous)
    # An unrelated update cannot turn a correction into a backfill of the entire Profile.
    older = tuple(
        name for name, item in shared.items() if history and all(recorded_before(item, prior) for prior in history)
    )
    primary = inputs[:primary_count]
    comparable = all(row.origin_ref is not None and not has_explicit_time(shared[row.ref.source_id]) for row in primary)
    preserve_lines = ()
    if comparable and previous_content:
        # Free-form Profiles have no per-fact IDs. In a mixed history, protect only
        # unambiguous verbatim facts. Never replay historical Source text to the model.
        newer = {
            row.value.content.strip()
            for row, prior in zip(previous, history, strict=True)
            if isinstance(row.value, ContentSource)
            and isinstance(row.value.content, str)
            and all(recorded_before(shared[item.ref.source_id], prior) for item in primary)
        }
        # A Profile based entirely on newer shared inputs can paraphrase them.
        # In mixed histories an older or private fact may still need correcting.
        whole = fully_shared and all(row.ref.source_id in older for row in primary)
        preserve_lines = tuple(
            number
            for number, line in enumerate(previous_content.splitlines(), 1)
            if line.strip() and (whole or line.strip() in newer)
        )
    return _ProfileSourceGuide(
        ids=tuple(shared),
        previous_content_sources=history,
        older_recording_ids=older,
        preserve_lines=preserve_lines,
    )


def _preserves_newer_facts(guide: SharedSourceGuide, previous: str, proposed: str) -> bool:
    lines = previous.splitlines()
    retained = {line.strip() for line in proposed.splitlines()}
    return all(lines[number - 1].strip() in retained for number in guide.preserve_lines)


def _profile_context(
    primary: tuple[StoredSource, ...], inputs: tuple[StoredSource, ...], history: tuple[StoredSource, ...]
) -> tuple[tuple[str, ...] | None, tuple[StoredSource, ...]]:
    # Profile embeds JSON strings. Count their escaping in the outer request too.
    estimator = character_token_estimator()
    plain = tuple(row.value.model_dump_json() for row in inputs)
    base = ProfileGenerationInput(previous_content=None, sources=plain)
    limit = estimator.estimate(base.model_dump_json()) + SHARED_CONTEXT_TOKENS
    for views, used in shared_context_options(primary, inputs, history):
        sources = list(plain)
        for index, row in enumerate(primary):
            view = views.get(row.journal_position)
            if view is not None and isinstance(row.value, ContentSource):
                metadata = {**row.value.metadata, "scope_reference": view}
                sources[index] = row.value.model_copy(update={"metadata": metadata}).model_dump_json()
        request = ProfileGenerationInput(previous_content=None, sources=tuple(sources))
        if estimator.estimate(request.model_dump_json()) <= limit:
            return request.sources, used
    return None, ()


async def _generate_profile_prefix(generator, window, previous_content, prepare, previous_shared, fully_shared):
    candidates = window
    supplement = True
    enrich = True
    while True:
        eligible = tuple(item for item in candidates if is_generation_eligible(item.value))
        if not eligible:
            return (), candidates[-1].journal_position, None
        if prepare is None:
            inputs, projected, guard = eligible, None, nullcontext()
        else:
            inputs, projected, guard = await prepare(eligible, candidates[-1].journal_position, supplement, enrich)
        try:
            guide = _profile_guide(inputs, previous_shared, len(eligible), previous_content, fully_shared)
            async with guard:
                markdown = await generator.generate(
                    ProfileGenerationInput(
                        previous_content=previous_content,
                        sources=projected or tuple(item.value.model_dump_json() for item in inputs),
                        shared_sources=guide,
                    )
                )
        except InferenceBudgetExceededError as error:
            if origin_retry(error) != "shrink":
                raise
            if projected:
                enrich = False
                continue
            if len(inputs) > len(eligible):
                supplement = False
                continue
            if len(candidates) == 1:
                raise
            candidates = candidates[: max(1, len(candidates) // 2)]
            continue
        if (
            guide
            and guide.preserve_lines
            and previous_content
            and markdown
            and not _preserves_newer_facts(guide, previous_content, markdown)
        ):
            markdown = None
        return inputs, candidates[-1].journal_position, markdown


class RelationalProfileService:
    def __init__(
        self,
        database: AsyncDatabase,
        sources: SourceRepository,
        artifacts: ArtifactRepository,
        candidates: CandidateRepository,
        *,
        generator: ProfileGenerator | None = None,
        prompt_service: PromptService | None = None,
        id_factory: Callable[[str], str] | None = None,
        max_sources: int = 32,
        independent_cursors: bool = True,
    ):
        if not 1 <= max_sources <= 32:
            raise ValueError("profile window size must be between 1 and 32")  # noqa: TRY003
        self.database = database
        self.sources = sources
        self.artifacts = artifacts
        self.candidates = candidates
        self.policies = ProfilePolicyRepository()
        self.cursors = SourceCursorRepository()
        self.generator = generator
        self.generator_factory: Callable[[], Awaitable[ProfileGenerator | None]] | None = None
        self._prompt_service = prompt_service
        self.operation_context: Callable[[], AbstractAsyncContextManager[Any]] = nullcontext
        self.scheduled_runner: Callable[[str, int], Awaitable[ProfileFlushResult]] | None = None
        self.max_sources = max_sources
        self.independent_cursors = independent_cursors
        self.id_factory = id_factory or (lambda kind: f"{kind}_{uuid4().hex}")

    async def get_policy(self, scope_id: str) -> ProfilePolicy:
        async with self.database.transaction() as connection:
            policy = await self.policies.get(connection, scope_id)
            if policy is None:
                raise BaseValueNotFoundError("profile_policy", (scope_id,))
            return policy

    async def put_policy(
        self,
        scope_id: str,
        *,
        generation_enabled: bool,
        activation_mode: ProfileActivationMode = "automatic",
        expected_version: int,
    ) -> ProfilePolicy:
        try:
            async with self.database.transaction() as connection:
                if await ScopeRepository().get(connection, scope_id) is None:
                    raise ScopeNotFoundError(scope_id)
                intents = ArtifactProcessingIntentRepository()
                await intents.ensure(connection, scope_id, PROFILE_SOURCE_WINDOW_BINDING)
                await intents.load(connection, scope_id, PROFILE_SOURCE_WINDOW_BINDING, for_update=True)
                current = await self.policies.get(connection, scope_id, for_update=True)
                if current is None:
                    if expected_version != 0:
                        raise BaseValueConflictError("profile_policy", (scope_id,))
                    updated = await self.policies.create(
                        connection,
                        scope_id,
                        enabled=generation_enabled,
                        activation_mode=activation_mode,
                    )
                    await ArtifactProcessingIntentRepository().mark_dirty(
                        connection, scope_id, PROFILE_SOURCE_WINDOW_BINDING
                    )
                    return updated
                elif current.version != expected_version or expected_version == 0:
                    raise BaseValueConflictError("profile_policy", (scope_id,))
                updated = await self.policies.update(
                    connection,
                    current,
                    generation_enabled=generation_enabled,
                    activation_mode=activation_mode,
                )
                await ArtifactProcessingIntentRepository().mark_dirty(
                    connection, scope_id, PROFILE_SOURCE_WINDOW_BINDING
                )
                return updated
        except IntegrityError as error:
            raise BaseValueConflictError("profile_policy", (scope_id,)) from error

    async def context_profiles(self, scope_ids: Sequence[str]) -> dict[str, Profile]:
        """Project only the exact revision and body needed for context assembly, not lineage."""
        heads = ARTIFACT_HEADS_TABLE
        statement = with_artifact_content(
            select(heads).where(
                heads.c.scope_id.in_(bindparam("scope_ids", expanding=True)),
                heads.c.family == Profile.family,
                heads.c.artifact_id == PROFILE_ARTIFACT_ID,
            )
        )
        profiles = {}
        async with self.database.transaction(consistent_snapshot=len(scope_ids) > SELECTION_BATCH_SIZE) as connection:
            for offset in range(0, len(scope_ids), SELECTION_BATCH_SIZE):
                batch = scope_ids[offset : offset + SELECTION_BATCH_SIZE]
                rows = (await connection.execute(statement, {"scope_ids": batch})).mappings()
                for row in rows:
                    if row["content"] is not None:
                        profiles[row["scope_id"]] = Profile(
                            artifact_id=PROFILE_ARTIFACT_ID,
                            revision=row["revision"],
                            content=cast(ProfileContent, self.artifacts.decode_content(row)),
                        )
        return profiles

    async def latest(self, connection, scope_id):
        try:
            return await self.artifacts.latest(connection, scope_id, "profile", PROFILE_ARTIFACT_ID)
        except RepositoryNotFoundError:
            return None

    async def _comparison_sources(self, scope_id: str, current: Profile) -> tuple[tuple[StoredSource, ...], bool]:
        # A Profile retains facts across unrelated updates. Follow only its own
        # actual parent links, without replaying prior Markdown or a full journal.
        revisions = [current.as_ref()]
        async with self.database.transaction() as connection:
            if any(ref.family == current.family for ref in current.lineage.artifacts):
                lineage = ARTIFACT_LINEAGE_ARTIFACTS_TABLE.c
                links = select(lineage.revision, lineage.upstream_revision).where(
                    lineage.scope_id == scope_id,
                    lineage.family == current.family,
                    lineage.artifact_id == current.artifact_id,
                    lineage.revision.between(current.revision - MAX_GENERATION_EVIDENCE + 1, current.revision),
                    lineage.upstream_family == current.family,
                    lineage.upstream_artifact_id == current.artifact_id,
                )
                parents = dict((await connection.execute(links)).tuples().all())
                while len(revisions) < MAX_GENERATION_EVIDENCE:
                    ref = revisions[-1]
                    parent = parents.get(ref.revision)
                    if parent is None or parent >= ref.revision:
                        break
                    revisions.append(ref.model_copy(update={"revision": parent}))
            history = await self.sources.shared_lineage(connection, scope_id, revisions, limit=MAX_GENERATION_EVIDENCE)
            # Protect paraphrases only when every revision is represented and all its evidence is readable
            # and shared. Count citations before deduplication: several revisions can cite the same Source.
            complete = len(history) == current.revision
            expected = len(current.lineage.sources)
            if complete and current.revision > 1:
                citations = ARTIFACT_LINEAGE_SOURCES_TABLE.c
                count = select(func.count()).where(
                    citations.scope_id == scope_id,
                    citations.family == current.family,
                    citations.artifact_id == current.artifact_id,
                    citations.revision < current.revision,
                )
                expected += (await connection.execute(count)).scalar_one()
        previous = tuple({item.ref.source_id: item for group in history.values() for item in group}.values())
        return previous, complete and sum(map(len, history.values())) == expected

    async def flush(
        self,
        scope_id: str,
        *,
        high_watermark: int | None = None,
        authorize_snapshot: Callable[[Profile | None], Awaitable[None]] | None = None,
        on_commit=None,
        processing: ScopeInvocation | None = None,
        authorize_commit: Callable[[AsyncConnection, Profile | None], Awaitable[None]] | None = None,
    ) -> ProfileFlushResult:
        async with self.operation_context():
            if self._prompt_service is None:
                return await self._flush(
                    scope_id,
                    high_watermark=high_watermark,
                    authorize_snapshot=authorize_snapshot,
                    on_commit=on_commit,
                    processing=processing,
                    authorize_commit=authorize_commit,
                )
            async with self._prompt_service.bind(scope_id, "profile.generate"):
                return await self._flush(
                    scope_id,
                    high_watermark=high_watermark,
                    authorize_snapshot=authorize_snapshot,
                    on_commit=on_commit,
                    processing=processing,
                    authorize_commit=authorize_commit,
                )

    async def _flush(  # noqa: C901
        self,
        scope_id: str,
        *,
        high_watermark: int | None = None,
        authorize_snapshot: Callable[[Profile | None], Awaitable[None]] | None = None,
        on_commit=None,
        processing: ScopeInvocation | None = None,
        authorize_commit: Callable[[AsyncConnection, Profile | None], Awaitable[None]] | None = None,
    ) -> ProfileFlushResult:
        async with self.database.transaction() as connection:
            if processing is not None:
                await processing.start(connection)
            scope_version = await require_processing_enabled(connection, scope_id)
            policy = await self.policies.get(connection, scope_id)
            cursor = await self.cursors.load(connection, scope_id, PROFILE_SOURCE_WINDOW_BINDING)
            state = SourceCursor() if cursor is None else cursor.cursor
            after = state.sequence
            high = await self.sources.journal_position(connection, scope_id)
            high = high if high_watermark is None else min(high, high_watermark)
            base: dict[str, Any] = {"previous_cursor": after, "current_cursor": after, "high_watermark": high}
            if policy is None or not policy.generation_enabled:
                if processing is not None:
                    await processing.complete(connection, remaining_work=after < high)
                return ProfileFlushResult(status="disabled", **base)
            if policy.pending_candidate_id is not None:
                if processing is not None:
                    await processing.complete(connection, remaining_work=True)
                return ProfileFlushResult(status="review_pending", candidate_id=policy.pending_candidate_id, **base)
            current = await self.latest(connection, scope_id)
            prompt_refs = _profile_prompt_refs()
            reserved_artifacts = (0 if current is None else 1) + len(prompt_refs)
            limit = min(self.max_sources, 32 - reserved_artifacts)
            if high <= after:
                if processing is not None:
                    await processing.complete(connection, remaining_work=False)
                return ProfileFlushResult(status="noop", **base)
            # A concurrent flush may already have scanned beyond this scheduled run's fixed high watermark.
            if high_watermark is not None and state.through > high:
                return ProfileFlushResult(status="conflict", **base)
            selection = await self.cursors.select_window(
                connection,
                scope_id,
                state,
                sources=self.sources,
                binding_name=PROFILE_SOURCE_WINDOW_BINDING,
                head=high,
                limit=limit,
                enabled=self.independent_cursors,
                mode="worker" if processing is not None else "manual" if high_watermark is None else "scheduled",
            )

            async def checkpoint(conn, next_state):
                if next_state != state:
                    await self.cursors.save(
                        conn,
                        scope_id,
                        PROFILE_SOURCE_WINDOW_BINDING,
                        next_state,
                        expected_generation=None if cursor is None else cursor.generation,
                    )

            if selection is None:
                window = await self.sources.list_window(
                    connection, scope_id, after=after, through=min(after + limit, high)
                )
            elif not selection.positions:
                if selection.cursor != state:
                    await require_processing_enabled(
                        connection, scope_id, expected_version=scope_version, for_update=True
                    )
                    await checkpoint(connection, selection.cursor)
                if processing is not None:
                    await processing.complete(connection, remaining_work=True, cursor=selection.cursor)
                base["current_cursor"] = selection.cursor.sequence
                return ProfileFlushResult(status="noop", **base)
            else:
                window = await selection.read(connection, scope_id, self.sources)
        # Authorize the exact Head used by generation. The commit CAS below also
        # rejects a Head created or changed after this snapshot was authorized.
        if authorize_snapshot is not None:
            await authorize_snapshot(current)
        through = window[-1].journal_position
        evidence = tuple(item for item in window if is_generation_eligible(item.value))
        markdown = None
        previous_shared: tuple[StoredSource, ...] = ()
        fully_shared = False
        background: tuple[StoredSource, ...] = ()

        def model_refs(rows):
            # Previous timing and read-only background affect decisions without adding citations or cursor positions.
            prior = (*previous_shared, *background) if any(item.origin_ref is not None for item in rows) else ()
            return tuple({(item.ref.source_type, item.ref.source_id): item.ref for item in (*rows, *prior)}.values())

        if evidence:
            generator = self.generator
            if generator is None and self.generator_factory is not None:
                generator = self.generator = await self.generator_factory()
            if generator is None:
                # Import locally to avoid a cycle through the shared Review service.
                from powercontext.builtin.review.generation import GenerationCapabilityUnavailableError

                raise GenerationCapabilityUnavailableError("profile")
            previous_content = None if current is None else current.content.content
            if current is not None and any(item.origin_ref for item in evidence):
                previous_shared, fully_shared = await self._comparison_sources(scope_id, current)

            async def prepare(primary, upper, supplement, enrich):
                nonlocal background
                rows, projected, background = primary, None, ()
                if supplement:
                    history = None
                    async with self.database.transaction() as connection:
                        rows = await self.sources.with_predecessors(
                            connection, scope_id, rows, through=upper, limit=limit
                        )
                        if enrich and any(row.origin_ref is not None for row in primary):
                            history = await self.sources.recent_history(
                                connection, scope_id, primary, through=window[0].journal_position - 1
                            )
                    if history is not None:
                        projected, background = _profile_context(primary, rows, history)
                guard = guard_generation(self.database, scope_id, self.sources, model_refs(rows), scope_version)
                return rows, projected, guard

            try:
                evidence, through, markdown = await _generate_within_budget(
                    generator,
                    window,
                    previous_content,
                    prepare,
                    previous_shared=previous_shared,
                    fully_shared=fully_shared,
                )
                if markdown is not None:
                    try:
                        markdown = normalize_profile_markdown(markdown)
                    except ValueError as error:
                        raise attach_diagnostics(
                            InvalidInferenceOutputError("profile-generate", "invalid Markdown"),
                            ProcessingDiagnostics(
                                stage=ProcessingStage.BUSINESS_VALIDATION,
                                reason=ProcessingFailureReason.INVALID_OUTPUT,
                                input_item_count=len(evidence),
                                failure_location="profile-generate-markdown",
                                cause_exception_type=type(error).__name__,
                            ),
                        ) from error
                    if current is not None and current.content.content == markdown:
                        markdown = None
            except (InferenceTimeoutError, InvalidInferenceOutputError, InferenceBudgetExceededError) as error:
                decision = origin_retry(error)
                if selection is None or decision is None:
                    raise
                async with self.database.transaction() as connection:
                    if processing is not None:
                        await processing.guard(connection)
                    await require_processing_enabled(
                        connection, scope_id, expected_version=scope_version, for_update=True
                    )
                    if await self.policies.get(connection, scope_id, for_update=True) == policy:
                        deferred = await selection.defer(connection, error, shrink=decision == "shrink")
                        await checkpoint(connection, deferred)
                        if processing is not None:
                            await processing.complete(connection, remaining_work=True, cursor=deferred)
                raise
        count = len(window)
        processed = len(evidence)
        if selection is not None:
            # A budget-limited attempt can admit just a prefix of the selected origin.
            count = selection.positions.index(through) + 1
            processed = sum(is_generation_eligible(row.value) for row in window[:count])
        async with observe_processing_failure(
            "profile", "profile.commit_generated", scope_id, storage_location="profile-generation-storage"
        ):
            try:
                async with self.database.transaction() as connection:
                    refs = tuple(item.ref for item in evidence)
                    input_refs = model_refs(evidence)
                    # Purge locks the originals before Intent. Dream admission locks Intent before Scope.
                    if input_refs and not await self.sources.check_inputs(
                        connection, scope_id, input_refs, for_update=True
                    ):
                        raise InvalidRuntimeRequestError("source_input_unavailable")
                    if processing is not None:
                        await processing.guard(connection)
                    await require_processing_enabled(
                        connection, scope_id, expected_version=scope_version, for_update=True
                    )
                    locked = await self.policies.get(connection, scope_id, for_update=True)
                    actual_cursor = await self.cursors.load(
                        connection, scope_id, PROFILE_SOURCE_WINDOW_BINDING, for_update=True
                    )
                    actual = await self.latest(connection, scope_id)
                    if (
                        locked != policy
                        or actual_cursor != cursor
                        or (None if actual is None else actual.as_ref())
                        != (None if current is None else current.as_ref())
                    ):
                        raise BaseValueConflictError("profile_processing", (scope_id,))  # noqa: TRY301
                    if authorize_commit is not None:
                        await authorize_commit(connection, current)
                    # CAS also serializes SQLite, whose SELECT FOR UPDATE is a no-op.
                    updated = await self.policies.update(connection, policy)
                    parents = () if current is None else (current.as_ref(),)
                    artifacts = (*parents, *prompt_refs)
                    source_window = SourceWindow(after=window[0].journal_position - 1, through=through)
                    generator_version = "2" if selection is not None else "1"
                    candidate_id = None
                    candidate = None
                    artifact = None
                    if markdown is not None and policy.activation_mode == "review_required":
                        candidate_id = self.id_factory("candidate")
                        candidate = await self.candidates.create(
                            connection,
                            scope_id,
                            candidate_id,
                            "profile",
                            ProfileCandidateProposal(
                                content=markdown,
                                source_window=source_window,
                                generator_id=PROFILE_SOURCE_WINDOW_BINDING,
                                generator_version=generator_version,
                                created_at=datetime.now(UTC),
                            ),
                            sources=refs,
                            artifacts=artifacts,
                            target=None if current is None else current.as_ref(),
                            reason="New source evidence",
                        )
                        await self.candidates.bind_inputs(connection, scope_id, (candidate,), self.sources, input_refs)
                        await self.policies.update(connection, updated, pending_candidate_id=candidate_id)
                    elif markdown is not None:
                        draft = ProfileDraft(
                            content=ProfileContent(
                                content=markdown,
                                generation=ProfileGeneration(
                                    mode="automatic",
                                    created_at=datetime.now(UTC),
                                    generator_id=PROFILE_SOURCE_WINDOW_BINDING,
                                    generator_version=generator_version,
                                    source_window=source_window,
                                ),
                            ),
                            sources=refs,
                            artifacts=artifacts,
                        )
                        artifact = (
                            await self.artifacts.create(connection, scope_id, PROFILE_ARTIFACT_ID, draft)
                            if current is None
                            else await self.artifacts.revise(connection, scope_id, current, draft)
                        )
                    if selection is None:
                        next_state = state if candidate_id else SourceCursor(sequence=through)
                    else:
                        # Keep the registered positions untouched until the reviewer decides this candidate.
                        next_state = selection.cursor if candidate_id else selection.consume(count)
                    await checkpoint(connection, next_state)
                    if on_commit is not None:
                        await on_commit(connection, artifact, candidate)
                    if processing is not None:
                        await processing.complete(
                            connection,
                            remaining_work=next_state.sequence < high,
                            cursor=None if candidate_id else next_state,
                        )
                    return ProfileFlushResult(
                        status="review_pending" if candidate_id else ("updated" if artifact else "noop"),
                        previous_cursor=after,
                        current_cursor=next_state.sequence,
                        high_watermark=high,
                        processed_source_count=processed,
                        candidate_id=candidate_id,
                        artifact=None if artifact is None else artifact.as_ref(),
                    )
            except (
                BaseValueConflictError,
                GenerationConflictError,
                RevisionConflictError,
                IntegrityError,
                OperationalError,
            ) as error:
                if isinstance(error, OperationalError) and not is_transaction_contention(error):
                    raise
                async with self.database.transaction() as connection:
                    refreshed = await self.cursors.load(connection, scope_id, PROFILE_SOURCE_WINDOW_BINDING)
                return ProfileFlushResult(
                    status="conflict",
                    previous_cursor=after,
                    current_cursor=0 if refreshed is None else refreshed.cursor.sequence,
                    high_watermark=high,
                    processed_source_count=processed,
                )

    async def scan(self, *, max_concurrency: int = 4) -> None:
        # Page policies; each scope gets a fixed high watermark and bounded work.
        last = ""
        semaphore = asyncio.Semaphore(max_concurrency)

        async def process(scope_id):
            async with semaphore:
                async with self.database.transaction() as connection:
                    high = await self.sources.journal_position(connection, scope_id)
                for _ in range(100):
                    result = (
                        await self.flush(scope_id, high_watermark=high)
                        if self.scheduled_runner is None
                        else await self.scheduled_runner(scope_id, high)
                    )
                    if (
                        result.status in {"disabled", "review_pending", "conflict"}
                        or result.current_cursor >= high
                        or (not result.processed_source_count and result.current_cursor == result.previous_cursor)
                    ):
                        break

        while True:
            async with self.database.transaction() as connection:
                scope_ids = tuple(
                    (
                        await connection.execute(
                            select(PROFILE_POLICIES_TABLE.c.scope_id)
                            .where(
                                PROFILE_POLICIES_TABLE.c.generation_enabled.is_(True),
                                PROFILE_POLICIES_TABLE.c.scope_id > last,
                                ~select(SCOPES_TABLE.c.scope_id)
                                .where(
                                    SCOPES_TABLE.c.scope_id == PROFILE_POLICIES_TABLE.c.scope_id,
                                    SCOPES_TABLE.c.processing_enabled.is_(False),
                                )
                                .exists(),
                            )
                            .order_by(PROFILE_POLICIES_TABLE.c.scope_id)
                            .limit(100)
                        )
                    ).scalars()
                )
            if not scope_ids:
                break
            results = await asyncio.gather(*(process(scope_id) for scope_id in scope_ids), return_exceptions=True)
            for result in results:
                if isinstance(result, BaseException):
                    if isinstance(result, asyncio.CancelledError):
                        raise result
                    logging.getLogger(__name__).warning("Profile scan failed: %s", type(result).__name__)
            last = scope_ids[-1]
